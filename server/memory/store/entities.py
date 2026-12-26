"""The entity extractor's reads and writes: memories whose `entities` is
still empty, the version re-emits that set it on both tables, and the heal
for a mirror that missed one.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core import label_scope, naming, org_registry
from server.core.error_summary import error_summary
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.repair_walk import KeySlice
from server.memory.domain.temporal_sql import HOLDS_VALUE_SQL
from server.memory.store import entity_type_rows
from server.memory.store.embeddings import retire_copies_under_unembedded_heads
from server.memory.store.inserts import insert_embedding_rows
from server.memory.store.key_slices import slice_where
from server.memory.store.lifecycle import insert_versions_over_heads
from server.memory.store.pg_memory import AdmissionContendedError, MemoryErased
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import (
    EMBEDDING_PERSISTED_COLS,
    IdentityKey,
    MemoryRow,
    build_embedding_row,
    build_memory_version_row,
    identity_key,
    next_version,
    reemit_version,
    version_over,
)
from server.memory.store.sql import _IDENTITY_KEY_TUPLE
from server.settings import settings

_log = logging.getLogger(__name__)


async def find_unentitied_keys(
    *,
    batch_size: int,
    org_filter: str | None = None,
    namespace_filter: str | None = None,
    since_seconds: int | None = None,
    key_slice: KeySlice | None = None,
    exclude_orgs: frozenset[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Phase one of the entity extractor's candidate read: the identity keys of live
    memories whose entities[] is still empty, by the same argMax aggregate the worker
    runs, without the `value` column (70% of a whole-table read that returned keys).
    `since_seconds` narrows it to memories created in that window, newest first (the
    worker's every pass). `key_slice` narrows it to one slice of an org's keys, in key
    order (a step of the worker's walk over the older memories). A row of a derived
    shadow, or one whose newest version carries removals, is never a candidate
    (`labels.derive_from`)."""
    ch = ch or _default_client()
    extra_where = ""
    params: dict[str, Any] = {"lim": int(batch_size)}
    if org_filter is not None:
        extra_where += " AND org = {org_filter:String}"
        params["org_filter"] = org_filter
    if namespace_filter is not None:
        extra_where += " AND namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
    # Orgs whose model calls are switched off, or that are not active, keep their rows.
    extra_where += org_registry.ch_refused_sql("org", sorted(exclude_orgs), params, "exclude_orgs")
    # A derived shadow holds labelled rows only, and no entity comes from one: its rows
    # are never candidates, so they cannot hold the fresh read's slots pass after pass.
    extra_where += " AND NOT endsWith(m.namespace, {shadow_suffix:String})"
    params["shadow_suffix"] = naming.SHADOW_SUFFIX
    if since_seconds is not None and since_seconds > 0:
        extra_where += " AND m.created_at > now() - toIntervalSecond({since_s:UInt32})"
        params["since_s"] = int(since_seconds)
    # A slice is read whole, in key order, with no share per namespace: the walk moves
    # past every key of the slice once the queue has drained, so a cap would drop keys.
    order = "argMax(m.created_at, version) DESC"
    if key_slice is not None:
        extra_where += slice_where(key_slice, params, alias="m.")
        order = "org, namespace, agent, user_id, session_id, memory_key"
    # No FINAL: argMax(..., version) gives the latest-version state without a
    # pre-merge; the worker is idempotent on races. WHERE columns are
    # alias-qualified (m.memory_type) so CH doesn't bind them to the SELECT
    # aggregate alias of the same name — that raises ILLEGAL_AGGREGATION.
    # A decision with no name is read here: one an agent recorded, one whose read named
    # none, or one a later write left with none. A mined decision carries the names its
    # read found.
    return await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key
        FROM loom.memory AS m
        WHERE m.memory_type IN ('semantic', 'procedural', 'preference', 'decision')
          {extra_where}
        GROUP BY org, namespace, agent, user_id, session_id, memory_key
        HAVING argMax(empty(m.entities), version) = 1
           AND argMax(m.redacted_at IS NULL, version) = 1
           -- a value it still holds: no model call on a retired row, nor on a high one
           AND argMax({HOLDS_VALUE_SQL}, version) = 1
           -- nor a row that carries removals: no graph read hides what it derives
           AND argMax(empty(m.reach_removed), version) = 1
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def read_unentitied_rows(
    keys: list[dict[str, Any]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Phase two: type, value, label columns, writer (`actor`, whom the extraction's model
    call is for), run (which the call's spend books to) and row id (which a type row the
    extraction writes names) for the keys phase one found, under FINAL with the sort key in
    PREWHERE, the emptiness and liveness re-checked after the merge so a row entitied or
    tombstoned since the keys were read is not extracted again."""
    if not keys:
        return []
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key,
               memory_type, value, actor, run_id, version, toString(memory_id) AS memory_id,
               toStringCutToZero(content_sha256) AS content_sha256,
               redacted_at, created_at, label_set_id, reach_removed
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:Array(Tuple(String, String, String, String, String, String))}}
        WHERE {HOLDS_VALUE_SQL}
          AND redacted_at IS NULL
          AND empty(entities)
          AND memory_type IN ('semantic', 'procedural', 'preference', 'decision')
        ORDER BY created_at DESC
        """,
        params={"keys": [identity_key(k) for k in keys]},
    )
    return [{k: v for k, v in r.items() if k != "created_at"} for r in rows]


async def find_unentitied_memories(
    *,
    batch_size: int,
    org_filter: str | None = None,
    namespace_filter: str | None = None,
    since_seconds: int | None = None,
    exclude_orgs: frozenset[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Memories whose entities[] array is still empty: phase one then phase
    two. The worker drives the phases itself so it can keep
    a queue of keys between passes; this is the one-shot form for callers
    that want the rows now."""
    keys = await find_unentitied_keys(
        batch_size=batch_size,
        org_filter=org_filter,
        namespace_filter=namespace_filter,
        since_seconds=since_seconds,
        exclude_orgs=exclude_orgs,
        ch=ch,
    )
    return await read_unentitied_rows(keys, ch=ch)


# Visibility retry for the mirror row after an async dual write.
ENTITY_MIRROR_RETRY_DELAY_S = 0.3


_MIRROR_KEY_TUPLE = "Array(Tuple(String, String, String, String, String, String, String, String))"


async def _mirror_rows_for_keys(ch: _CHClient, keys: Sequence[IdentityKey]) -> list[dict[str, Any]]:
    """Every live `memory_embeddings` row of the given identity keys in two
    statements whatever N is: discover the `(scope, embedding_model)`
    siblings without FINAL — narrow
    columns, a superset — then read the full rows under FINAL by the full
    sort key, so no identity's whole range is read with its vectors."""
    if not keys:
        return []
    sib = await ch.query_all(
        f"""
        SELECT DISTINCT org, namespace, agent, user_id, session_id, memory_key,
                        scope, embedding_model
        FROM loom.memory_embeddings
        WHERE (org, namespace, agent, user_id, session_id, memory_key)
              IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        """,
        params={"keys": list(keys)},
    )
    if not sib:
        return []
    full = [
        (
            str(r["org"]),
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["scope"]),
            str(r["embedding_model"]),
            str(r["memory_key"]),
        )
        for r in sib
    ]
    return await ch.query_all(
        f"""
        SELECT * FROM loom.memory_embeddings FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, scope,
                  embedding_model, memory_key)
                 IN {{keys:{_MIRROR_KEY_TUPLE}}}
        WHERE tombstoned_at IS NULL
        """,
        params={"keys": full},
    )


def _embedded(row: Any) -> bool:
    """A head that may keep vectors: anything but 'high' (profile rows keep theirs)."""
    return str(row.sensitivity) != "high"


class Extracted(NamedTuple):
    """The entities extracted from a key's head, and that head's version and content hash."""

    version: int
    content_sha256: str
    entities: list[str]


def _still_extracted(row: MemoryRow, read: Extracted) -> bool:
    """Whether a head still holds the text its entities were extracted from, and no
    entities of its own: the version read, or a later copy of the same content (a lock, a
    touch), unredacted and not 'high'."""
    same = row.version == read.version or (
        is_content_hash(read.content_sha256) and row.content_sha256 == read.content_sha256
    )
    return same and not row.entities and row.redacted_at is None and _embedded(row)


async def apply_entities_batch(
    items: Sequence[Mapping[str, Any]],
    *,
    type_rows: Sequence[Mapping[str, Any]] = (),
    types_failed: Callable[[Exception], None] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Set `entities` on both tables by re-emitting version rows, never a mutation (a
    two-table mutation loop is non-atomic). Each item carries the identity columns and
    the `version` and `content_sha256` of the head its `entities` were extracted from.

    Each head that still holds that text takes them (`_still_extracted`), at the version
    drawn before the read or above the head when that is newer, and its search documents
    and the `type_rows` (`loom.entity_type_rows`) of its id and value follow under the
    commit's lease (`_after_versions`), so a type goes only to a head that still holds the
    value it was read from. A failed write of the type rows is logged and handed to
    `types_failed`, never raised: the entities stand. Under Postgres a head written or
    erased since the read refuses the commit, which is read again without it. Returns the
    rows written per table."""
    wanted = {
        identity_key(it): Extracted(int(it["version"]), it["content_sha256"], list(it["entities"]))
        for it in items
    }
    ch = ch or _default_client()
    # A Postgres commit refuses a moved head. ClickHouse refuses one deleted since, or moved
    # while it has a capture timer.
    for attempt in range(1, settings.pg_admission_rounds + 1):
        # Drawn before the read, then lifted above the head read (`version_over`).
        version = next_version()
        heads = await memory_rows_by_identity_keys(list(wanted), ch=ch, sequential=True)
        existing = {k: row for k, row in heads.items() if _still_extracted(row, wanted[k])}
        if not existing:
            break
        rows = [
            build_memory_version_row(
                row, entities=wanted[k].entities, version=version_over(row, version)
            )
            for k, row in existing.items()
        ]
        typed = [t for t in type_rows if _holds(existing.get(identity_key(t)), t)]
        written = {"memory": len(rows)}
        try:
            written["memory_embeddings"] = await insert_versions_over_heads(
                rows,
                list(existing.values()),
                ch=ch,
                then=functools.partial(
                    _after_versions, wanted, existing, typed, written, types_failed, ch
                ),
            )
            return written
        except (AdmissionContendedError, MemoryErased):
            # The next read leaves out the heads written or erased since this one.
            if attempt == settings.pg_admission_rounds:
                raise
    return {"memory": 0, "memory_embeddings": 0}


def _holds(head: MemoryRow | None, type_row: Mapping[str, Any]) -> bool:
    """Whether the head written holds the row id and value a type row names."""
    return head is not None and (head.memory_id, head.content_sha256) == (
        type_row["memory_id"],
        type_row["content_sha256"],
    )


async def _after_versions(
    wanted: Mapping[IdentityKey, Extracted],
    existing: Mapping[IdentityKey, MemoryRow],
    type_rows: Sequence[Mapping[str, Any]],
    written: dict[str, int],
    types_failed: Callable[[Exception], None] | None,
    ch: _CHClient,
) -> int:
    """What follows the heads' new versions: their search documents (`_copy_mirrors`),
    whose count it returns, then the type rows of their values, counted on `written` once
    they are in. A failed write of those goes to `types_failed`: raised, it would fail the
    commit's caller for versions and documents that landed, and the heads, which now hold
    entities, are not extracted again to retry it."""
    copied = await _copy_mirrors(wanted, existing, ch)
    if type_rows:
        try:
            await entity_type_rows.insert_rows(ch, [dict(t) for t in type_rows])
            written["entity_type_rows"] = len(type_rows)
        except Exception as e:  # noqa: BLE001 — a type only labels; the entities stand
            _log.warning("%d entity type rows unwritten: %s", len(type_rows), error_summary(e))
            if types_failed is not None:
                types_failed(e)
    return copied


async def _copy_mirrors(
    wanted: Mapping[IdentityKey, Extracted],
    existing: Mapping[IdentityKey, MemoryRow],
    ch: _CHClient,
) -> int:
    """Copy the entities onto the search documents of the heads written that show their
    content (`_shows`); a mirror not yet visible (the dual write lands it asynchronously)
    gets one retry, and `heal_divergent_entities` closes the rest, copying the head's
    entities onto every document of the key. Returns the rows written."""
    keys = list(existing)
    emb_rows = await _mirror_rows_for_keys(ch, keys)
    seen = {identity_key(r) for r in emb_rows}
    if missing := [k for k in keys if k not in seen]:
        await asyncio.sleep(ENTITY_MIRROR_RETRY_DELAY_S)
        emb_rows += await _mirror_rows_for_keys(ch, missing)
    emb_rows = [r for r in emb_rows if _shows(r, existing[identity_key(r)].content_sha256)]
    if not emb_rows:
        return 0
    copies = [
        build_embedding_row(
            **(
                {k: v for k, v in r.items() if k in EMBEDDING_PERSISTED_COLS}
                | {"entities": wanted[identity_key(r)].entities, "version": reemit_version(r)}
            )
        )
        for r in emb_rows
    ]
    acknowledged = await insert_embedding_rows(copies, ch=ch)
    await retire_copies_under_unembedded_heads(acknowledged, ch=ch)
    return len(acknowledged)


def _shows(mirror: Mapping[str, Any], head_sha256: str) -> bool:
    """Whether a search document shows the head's content: its hash is the head's, or it
    was stored without one. Not its version: a fill or a metadata copy sits above it. A
    newer write's document keeps its own entities."""
    sha = hash_text(mirror.get("content_sha256"))
    return not is_content_hash(sha) or sha == head_sha256


async def heal_divergent_entities(*, limit: int = 200, ch: _CHClient | None = None) -> int:
    """Re-emit embedding rows whose `entities` disagree with loom.memory.

    loom.memory is the source of truth for entities; loom.memory_embeddings
    is the mirror search reads. The `loom.integrity.divergent_entities`
    gauge counts pairs that disagree and should read 0; a mirror can miss the
    entity update when it is not yet visible to apply_entities_batch (see there).
    This is the self-heal: find the divergent pairs, re-emit
    each mirror row with memory's entities at its version + 1. Bounded per
    pass; idempotent; returns rows re-emitted."""
    ch = ch or _default_client()
    pairs = await ch.query_all(
        """
        SELECT m.org AS org, m.namespace AS namespace, m.agent AS agent,
               m.user_id AS user_id, m.session_id AS session_id,
               m.memory_key AS memory_key, m.entities AS entities
        FROM (SELECT org, namespace, agent, user_id, session_id, memory_key,
                     entities, arraySort(entities) AS ents
              FROM loom.memory FINAL
              WHERE tombstoned_at IS NULL AND sensitivity != 'high') AS m
        INNER JOIN (SELECT org, namespace, agent, user_id, session_id,
                           memory_key, arraySort(entities) AS ents
                    FROM loom.memory_embeddings FINAL
                    WHERE tombstoned_at IS NULL) AS e
          ON m.org = e.org AND m.namespace = e.namespace AND m.agent = e.agent
             AND m.user_id = e.user_id AND m.session_id = e.session_id
             AND m.memory_key = e.memory_key
        WHERE m.ents != e.ents
        LIMIT {lim:UInt32}
        """,
        params={"lim": int(limit)},
    )
    if not pairs:
        return 0
    # One keyed FINAL read for every pair and one insert, not a read and an
    # insert per pair.
    entities_by_key = {identity_key(pr): list(pr["entities"] or []) for pr in pairs}
    emb_rows = await ch.query_all(
        f"""
        SELECT * FROM loom.memory_embeddings FINAL
        WHERE (org, namespace, agent, user_id, session_id, memory_key)
              IN {{keys:{_IDENTITY_KEY_TUPLE}}}
          AND tombstoned_at IS NULL
        """,
        params={"keys": list(entities_by_key)},
    )
    emb_rows = [r for r in emb_rows if identity_key(r) in entities_by_key]
    if not emb_rows:
        return 0
    copies = [
        build_embedding_row(
            **(
                {k: v for k, v in r.items() if k in EMBEDDING_PERSISTED_COLS}
                | {"entities": entities_by_key[identity_key(r)], "version": reemit_version(r)}
            )
        )
        for r in emb_rows
    ]
    acknowledged = await insert_embedding_rows(copies, ch=ch)
    await retire_copies_under_unembedded_heads(acknowledged, ch=ch)
    return len(acknowledged)


async def held_entity_spellings(
    ch: _CHClient, *, org: str, namespaces: Sequence[str], spellings: Sequence[str]
) -> set[str]:
    """Which of `spellings` a searchable row of the namespaces names in `entities`.

    Reads every version, not only the latest: a spelling only a replaced version holds
    joins the entity filter and matches no row, which costs a share of the entity boost
    and never a result, and the read stays on the `entities` skip index without a merge.
    For the same reason it reads the namespaces by their names alone: a spelling only a
    row the request may not read holds matches no row the search serves."""
    if not spellings:
        return set()
    params: dict[str, Any] = {"org": org, "spellings": list(spellings), "n": len(spellings)}
    sql = await label_scope.filled(
        """
        SELECT DISTINCT arrayJoin(arrayIntersect(entities, {spellings:Array(String)})) AS entity
        FROM loom.memory_embeddings
        WHERE org = {org:String}
          AND /*key*/
          AND hasAny(entities, {spellings:Array(String)})
        LIMIT {n:UInt32}
        """,
        params,
        org=org,
        targets=namespaces,
    )
    rows = await ch.query_all(sql, params=params)
    return {str(r["entity"]) for r in rows}


# The entities of each live row of a key, by namespace and key, then by writer
# (agent, user_id, session_id).
RowEntities = dict[tuple[str, str], dict[tuple[str, str, str], list[str]]]


async def row_entities(
    ch: _CHClient,
    *,
    org: str,
    namespaces: Sequence[str],
    keys: Sequence[str],
    scope: ReadFilters,
) -> RowEntities:
    """The entities of each live row of `keys` in the namespaces that `scope` reaches, by
    writer, so a narrowed token never reads another user's row, and only of the rows the
    request's label condition admits. One keyed statement per form field's worth of keys,
    up to four at once (`query_all_sliced`): a search's pool of long keys passes one field."""
    params: dict[str, Any] = {"org": org, "keys": sorted(set(keys))}
    scoped = scope_and(scope, params)
    names = await label_scope.where(params, org=org, targets=namespaces)
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, any(entities) AS entities
        FROM loom.memory_embeddings FINAL
        WHERE org = {{org:String}} AND {names}
          AND memory_key IN {{keys:Array(String)}} AND tombstoned_at IS NULL{scoped}
        GROUP BY namespace, agent, user_id, session_id, memory_key
        """,
        params,
        "keys",
        concurrency=4,
    )
    found: RowEntities = {}
    for r in rows:
        writers = found.setdefault((str(r["namespace"]), str(r["memory_key"])), {})
        writer = (str(r["agent"]), str(r["user_id"]), str(r["session_id"]))
        writers[writer] = [str(e) for e in r["entities"] or [] if e]
    return found
