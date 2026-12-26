"""Retiring a repository index.

`namespace.delete` alone soft-deletes a directory row and nothing else; a retired index must
leave no readable rows.

Retiring, in order: the namespace's tracker links are emptied and its document sources turned
off; the registry row goes `active = false` (the worker stops on its next refresh), or an operator
entry gets a removed page row; the directory row goes `active = false` (the page and tokens stop
listing it); an erasure saga runs over the namespaces retired (the index's code_* rows, which
`code_tables_keyed_by_namespace` below scans for both the saga step and the handler's count, and
the memories and documents, through the saga's count-then-mutate, checkpointed, resumed by
erasure_recovery, proven by the residue census; the registry keeps its inactive row); and then the
bare mirror on disk goes when no other active entry of the same repository still uses it.
Reads for the namespace are refused the moment the directory row is inactive; the saga runs in the
background.
"""

from __future__ import annotations

import logging
import os
import shutil
from typing import Any

from server.code.domain.index.repos import externally_indexed

logger = logging.getLogger("loom.code_index.retire")

# Not purged here: search and hook telemetry and the answer cache (`code_answers`) are
# deleted by their own saga steps, and so are run links (`code_run_links`), whose
# `namespace` is the run's, not a code namespace (`run_ledger.delete`), and the code
# class's vector index (`code_hnsw`, its staging table and its state), whose partitions
# `class_vectors.drop` drops: a row delete would stop ClickHouse searching a part's graph.
KEEP_TABLES: frozenset[str] = frozenset(
    {
        "loom.code_search_trace",
        "loom.code_search_outcome",
        "loom.code_hook_events",
        "loom.code_answers",
        "loom.code_run_links",
        "loom.code_hnsw",
        "loom.code_hnsw_staging",
        "loom.code_vector_state",
    }
)


async def code_tables_keyed_by_namespace(ch: Any) -> list[str]:
    """Every loom.code_* table that carries both org and namespace — read from
    the live schema so a table added tomorrow is purged without a code change —
    plus every table configured in LOOM_CODE_VECTOR_TABLES (even outside the
    code_ prefix) verified against its database's live metadata.

    Views are left out: a mutation on a `TO` view is forwarded to its target. So is a
    table a refreshable view replaces whole: a mutation on it never finishes (the
    refresh exchanges the table under it), and its rows are derived from tables purged
    here, so `refresh_code_views` rebuilds it without them."""
    from server.core import ch_names
    from server.core.vectors.code_tables import (
        eligible_mapped_tables,
        mapping,
        refresh_targets_sql,
    )

    refresh_subquery = refresh_targets_sql("currentDatabase()")
    rows = await ch.query_all(
        f"""
        SELECT table, groupUniqArray(name) AS cols
        FROM system.columns
        WHERE database = currentDatabase() AND table LIKE 'code\\_%'
          AND table IN (
            SELECT name FROM system.tables
            WHERE database = currentDatabase() AND engine NOT LIKE '%View%'
          )
          AND table NOT IN ({refresh_subquery})
        GROUP BY table
        ORDER BY table
        """
    )
    excluded = {ch_names.split_table(t) for t in (KEEP_TABLES | {"loom.code_repos"})}
    out: list[str] = []
    seen: set[tuple[str, str]] = set()
    for r in rows:
        name = str(r.get("table") or "")
        cols = set(r.get("cols") or [])
        full = f"loom.{name}"
        key = ch_names.split_table(full)
        if (
            name.startswith("code_")
            and {"org", "namespace"} <= cols
            and key not in excluded
            and key not in seen
        ):
            seen.add(key)
            out.append(full)
    mapped_by_key: dict[tuple[str, str], str] = {}
    for t, _dim in sorted(mapping().values()):
        key = ch_names.split_table(t)
        if key not in excluded and key not in mapped_by_key:
            mapped_by_key[key] = t
    mapped = sorted(mapped_by_key.values())
    if mapped:
        eligible, ineligible = await eligible_mapped_tables(ch, mapped)
        if ineligible:
            ineligible_keys = {ch_names.split_table(t) for t in ineligible}
            out = [t for t in out if ch_names.split_table(t) not in ineligible_keys]
            seen -= ineligible_keys
        for table in eligible:
            key = ch_names.split_table(table)
            if key not in seen:
                seen.add(key)
                out.append(table)
    return out


async def refresh_code_views(ch: Any) -> list[str]:
    """Start a refresh of every view that replaces a loom.code_* table whole, after a
    purge: the rebuilt table holds nothing of the purged namespaces. A refused refresh
    is logged, never raised — the view's own schedule removes the rows within its period."""
    from server.core.vectors.code_tables import (
        _REFRESH_APPEND,
        _REFRESH_TARGET_DB,
        _REFRESH_TARGET_TABLE,
    )

    rows = await ch.query_all(
        f"""
        SELECT name AS view
        FROM system.tables
        WHERE database = currentDatabase() AND engine = 'MaterializedView'
          AND startsWith(extract(create_table_query, '{_REFRESH_TARGET_TABLE}'), 'code_')
          AND NOT match(create_table_query, '{_REFRESH_APPEND}')
          AND if(
            match(create_table_query, '{_REFRESH_TARGET_DB}'),
            extract(create_table_query, '{_REFRESH_TARGET_DB}'),
            database
          ) = currentDatabase()
        ORDER BY name
        """
    )
    started: list[str] = []
    for r in rows:
        view = str(r.get("view") or "")
        if not view:
            continue
        try:
            await ch.execute(f"SYSTEM REFRESH VIEW loom.`{view}`")
            started.append(view)
        except Exception as e:  # noqa: BLE001 — the scheduled refresh removes the rows anyway
            logger.warning("code purge: refresh of loom.%s refused (%s)", view, e)
    return started


async def deactivate_registry_row(ch: Any, org: str, namespace: str) -> bool:
    """code_repos row → active = false, every column but the fetch token mirrored (RMT)."""
    from server.code.store.index import CodeRepo

    return await CodeRepo(ch).deactivate_code_repo(org, namespace)


def mirror_still_used(git_dir: str, org: str, namespace: str, repos: list[Any]) -> bool:
    """True when another active entry (config or registry) shares the mirror. An entry
    another Loom instance indexes has no mirror here, so it keeps none."""
    return any(
        c.git_dir == git_dir
        and not (c.org == org and c.namespace == namespace)
        and not externally_indexed(c)
        for c in repos
    )


def _under_self_service_root(git_dir: str) -> bool:
    from server.settings import settings

    root = os.path.abspath(settings.code_repos_root)
    return bool(git_dir) and os.path.abspath(git_dir).startswith(root + os.sep)


async def remove_mirror_if_orphaned(cfg: Any, repos: list[Any]) -> bool:
    """Delete the bare mirror when this was the last entry using it and it
    lives under the self-service root (an operator's mirror is theirs). An entry
    another Loom instance indexes had no mirror here: nothing is removed for it."""
    import asyncio

    if externally_indexed(cfg):
        return False
    git_dir = cfg.git_dir
    if not await asyncio.to_thread(_under_self_service_root, git_dir):
        return False
    if mirror_still_used(git_dir, cfg.org, cfg.namespace, repos):
        return False
    if not await asyncio.to_thread(os.path.isdir, git_dir):
        return False
    await asyncio.to_thread(shutil.rmtree, git_dir, True)
    logger.info("retire %s: removed mirror %s", cfg.label, git_dir)
    return True
