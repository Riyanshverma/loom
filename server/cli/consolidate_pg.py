"""`loom instance absorb`'s Postgres copy, between two deployments under the Postgres
memory authority: every Postgres row the absorbed orgs hold, copied in the last pass with
the source stopped (docs/architecture/deployment-moves.md#absorbing-an-installation).

Postgres holds the live state, ClickHouse the bulk, so the copy is one transaction on this
deployment's Postgres: it copies each table's rows of the orgs, the tables a foreign key
references first, checks each table by its row count and a sum of row hashes on both
sides, copies again the originals the blob GC may have taken, and raises each sequence to
the source's value, never lowering one, and copies the orgs' token revocations
(`absorb_revocations`) before it commits. Nothing of the orgs is visible
here until then, and once it is, the orgs' bots and accounts can act here. So nothing of
the orgs is ever deleted here. The transaction also writes the absorb's row in
`loom.absorb_copies`: the source's rows of the orgs in each carried table by count and
row-hash sum. A later run of the absorb compares the source with that row alone, as the
orgs' rows here change once they are served, and takes the copy as done while the source
matches it, or refuses, naming the tables, once the source wrote since. A run that finds
rows of the orgs here with no such row refuses: no absorb copy wrote them. This
deployment's own workers write the orgs' vector state from the chunks the ClickHouse
passes landed, before the copy and after it (`WORKER_STATE`): the copy writes the source's
rows over theirs, and the finding of rows here does not read them. The triggers stay on:
the task counts are derived from the copied tasks.

A source that still owes its ClickHouse a revision, a document, an audit row, a task
event or a record write refuses the copy (`OWED`): the row it would send names the
source's ClickHouse, whose copy this deployment already holds. The hourly partitions the
rows of the journal and of the published document copies need are added first, under each
table's partition lock, which the copy's session holds so no drop takes one before the
copy commits (`HOURLY`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.cli import absorb_objects, absorb_revocations_pg, move_pg
from server.cli.consolidate_ch import BOTS, CLEARED, Diverged
from server.cli.move_ch import MoveRefused
from server.cli.move_pg import PgTable
from server.core import hourly_partitions

# The tables of the orgs' rows the copy brings.
CARRIED: frozenset[str] = frozenset(
    {
        "budget_warning_claims",
        "chunk_vector_state",
        "code_coverage_watches",
        "code_repos",
        "collections",
        "conflict_allowlist",
        "content_key_retirements",
        "content_key_wraps",
        "content_keys",
        "context_offloads",
        "conversation_states",
        "conversation_threads",
        "corrections",
        "cursor_entries",
        "cursors",
        "document_catalog",
        "document_uploaders",
        "erased_documents",
        "erased_memories",
        "erased_messages",
        "erasure_ledger",
        "graph_writes",
        "job_headers",
        "job_memories",
        "job_part_hashes",
        "job_users",
        "jobs",
        "knowledge_datasets",
        "knowledge_heads",
        "knowledge_jobs",
        "knowledge_mirrors",
        "knowledge_published",
        "knowledge_reports",
        "knowledge_schema_checks",
        "knowledge_source_exclusions",
        "knowledge_source_push",
        "knowledge_source_retirements",
        "knowledge_sources",
        "knowledge_uploads",
        "label_item_sets",
        "label_removals",
        "label_sets",
        "learning_candidates",
        "learning_supporters",
        "legal_holds",
        "machine_identities",
        "memory_current",
        "memory_journal",
        "memory_journal_floor",
        "memory_redactions",
        "memory_refusals",
        "memory_usage_counters",
        "namespace_calibration",
        "namespace_grants",
        "namespace_invites",
        "namespace_types",
        "namespaces",
        "org_admins",
        "org_model_calls",
        "org_oidc_connections",
        "org_retention",
        "org_scim_tokens",
        "org_token_issuers",
        "org_usage_counts",
        "person_aliases",
        "principal_group_members",
        "principal_groups",
        "record_fields",
        "record_schemas",
        "records",
        "run_read_items",
        "run_reads",
        "scim_users",
        "scope_generations",
        "service_accounts",
        "shared_current",
        "shared_sources",
        "speaker_erasure_items",
        "sso_links",
        "suite_drafts",
        "suite_result_sets",
        "suite_revisions",
        "tasks",
        "working_memory",
    }
)
# Queues to the source's ClickHouse, which must hold none of the orgs' work (`OWED`).
DRAINED: Mapping[str, str] = {
    "memory_deliveries": "revisions owed to the source's ClickHouse; settled ones are swept",
    "knowledge_deliveries": "documents owed to the source's ClickHouse; settled ones are swept",
    "audit_outbox": "audit rows owed to the source's ClickHouse",
    "task_outbox": "task events owed to the source's ClickHouse",
    "mirror_deliveries": "security mirror rows owed to the source's ClickHouse, whose copy lands",
}
# The orgs' tables the copy leaves behind, each with why.
LEFT_BEHIND: Mapping[str, str] = {
    "memory_unconfirmed": "markers of the source's ClickHouse replicas, which no read here asks",
    "memory_vector_stage": "vectors staged for deliveries, which the source owes none of",
    "summary_deliveries": "sends of the source's processes, none in flight once they stopped",
    "content_deliveries": "sends of the source's processes, none in flight once they stopped",
    "suite_sends": "sends of the source's processes, none in flight once they stopped",
    "graph_inflight": "graph projections of the source's processes, none once they stopped",
    "run_claims": "claims of the source's processes on runs",
    "org_scan_slots": "the source's scan slots, taken again here as its scans run",
    "idempotency": "request replays, as in the ClickHouse copy: a retry runs again here",
    "idempotency_fences": "when an erasure last removed replays, which are not carried",
    "answer_keys": "the keys of the source's replays, which are not carried",
    "mcp_worker_accounts": "source workers enrolled with the source's keys enroll here again",
    "mcp_worker_approvals": "the approvals of the source's enrolled workers, given again here",
    "mcp_worker_source_readers": "the links of the source's enrolled workers, made again here",
    "mcp_worker_enrollment_challenges": "enrollments under way at the source",
    "authority_mover_scopes": "the source's own authority migration",
    "cache_generations": "this deployment's caches move by its own counters, raised after",
    "org_deletions": "an org deletion, which refuses the absorb (`OWED`)",
    "orgs": "a cell's registry; an absorb refuses cells",
    "tenancy": "a cell's placement; an absorb refuses cells",
    "oauth_state": "the source's sign-in sessions and refresh grants: people sign in again",
    "upstream_budgets": "the source's budgets of upstream calls, fenced by its processes",
    "conversation_marks": "when the source's publications landed, for its own reads",
    "governance_outbox": "the source's removal records, in its commit order, for restores of "
    "its own backups: a restore here holds none of the orgs from before the absorb",
    "sql_access": "grants to the source's SQL users, as in the ClickHouse copy",
    "content_namespaces": "the ids and shards that place the orgs' names on the source's "
    "content shards, which the copy does not read",
    "content_orgs": "the orgs' ids on the source's content shards, which the copy does not read",
    "content_shards": "the source's content shards, which the copy does not read",
}
# Derived here from the copied rows.
REBUILT: Mapping[str, str] = {
    "task_counts": "the triggers on loom.tasks count the copied tasks; a copy would count twice",
    "code_repos_changes": "each org's mark takes this deployment's sequence, read past its cursor",
}
# Rows of the orgs that refuse the last pass, with what each is: the source owes them to
# its ClickHouse or has them under way.
OWED: Mapping[str, tuple[str, str]] = {
    "memory_deliveries": ("NOT settled", "revisions not yet in its ClickHouse"),
    "knowledge_deliveries": ("NOT settled", "documents not yet in its ClickHouse"),
    "audit_outbox": ("true", "audit rows not yet in its ClickHouse"),
    "task_outbox": ("true", "task events not yet in its ClickHouse"),
    "mirror_deliveries": ("true", "security mirror rows not yet in its ClickHouse"),
    "knowledge_jobs": ("state IN ('pending', 'processing')", "document ingestions under way"),
    "erasure_ledger": ("completed_at IS NULL AND abandoned_at IS NULL", "erasures under way"),
    "org_deletions": ("true", "org deletions"),
    "jobs": (
        "kind = 'record.publish' AND state IN ('ready', 'running')",
        "record writes not yet in its ClickHouse",
    ),
}
WHOLE_SOURCE_OWED = frozenset({"mirror_deliveries"})
# Carried tables this deployment's own workers write rows of the orgs into from the
# ClickHouse rows the passes landed, before any Postgres copy and after it, each with its
# key: a namespace's vector index and postings state. The copy writes the source's row over
# this deployment's where both hold its key, as it matches the ClickHouse rows the passes
# copied, and keeps the rest; neither whether an earlier copy committed nor whether a copy
# matches its source reads them.
WORKER_STATE: Mapping[str, tuple[str, ...]] = {
    "chunk_vector_state": ("org", "namespace", "slot"),
}
# Jobs of these kinds stay behind with their rows: a transfer's bytes and the parts of a
# compiler-tier upload or a shipped index sit in the source's stores.
LEFT_JOB_KINDS = ("instance_transfer", "code_scip", "code_paths")
_JOB_CHILDREN = ("job_headers", "job_memories", "job_part_hashes", "job_users")
# The user triggers on carried tables, each with why it stays on during the copy.
KNOWN_TRIGGERS: Mapping[str, str] = {
    "task_counts_insert": "counts the copied tasks into loom.task_counts",
    "task_counts_update": "no copy updates a task",
    "task_counts_delete": "uncounts the rows an earlier run that stopped had committed",
}
# A sealed column the copy cannot open without the source's sealing root, and what else of
# its row changes then: an enabled sign-in connection whose secret is gone would close the
# org's other ways in.
_UNSEALED_ALSO = {"org_oidc_connections": {"enabled": False}}
# Carried columns that count against one of the source's own counters, each restated, read
# on the source, as this deployment's files hold it. No answer key is carried, so none an
# erasure deleted waits on a rewrite here (`answer_key_seq`, null where it deleted none).
# No wrap of the orgs was deleted here, so every generation below the oldest wrap carried is
# out of this deployment's files (`cleared_through`), and the orgs' last wrap delete waits
# on no rewrite here (`wrap_deleted_seq`). A retirement owed or under way goes on here.
RESTATED: Mapping[str, Mapping[str, str]] = {
    "erasure_ledger": {"answer_key_seq": "CASE WHEN answer_key_seq IS NOT NULL THEN 0::bigint END"},
    "content_key_retirements": {
        "wrap_deleted_seq": "CASE WHEN wrap_deleted_seq IS NOT NULL THEN 0::bigint END",
        "cleared_through": (
            "greatest(cleared_through, (SELECT min(w.generation) - 1 "
            "FROM loom.content_key_wraps w WHERE w.org = content_key_retirements.org))"
        ),
    },
}
# The carried tables partitioned by the hour, each with the column its rows' hour is
# taken from: the memory journal and the published document copies.
HOURLY: Mapping[str, str] = {
    "memory_journal": "committed_at",
    "knowledge_published": "published_at",
}


@dataclass
class PgAbsorbReport:
    tables: dict[str, int] = field(default_factory=dict)
    partitions_added: int = 0
    sequences: int = 0
    objects: int = 0  # originals copied into this deployment's bucket
    revocations: int = 0  # token revocations of the orgs (`absorb_revocations_pg.carry`)
    copied_before: bool = False  # an earlier run's copy, which the source still matches

    @property
    def rows(self) -> int:
        return sum(self.tables.values())


def where(table: str) -> str:
    """The rows of `table` the copy brings, for orgs `$1` (and the left job kinds, or the
    bot names other orgs hold here, `$2`). A bot lands as in the ClickHouse copy
    (`consolidate_ch.BOTS`): under a name no other org's bot holds here, and never one that
    wields platform_admin, which reaches every org."""
    if table == BOTS:
        return "org = ANY($1) AND NOT platform_admin AND name <> ALL($2)"
    if table == "jobs":
        return "org = ANY($1) AND kind <> ALL($2)"
    if table in _JOB_CHILDREN:
        return (
            "org = ANY($1) AND (org, job_id) IN "
            "(SELECT org, id FROM loom.jobs WHERE org = ANY($1) AND kind <> ALL($2))"
        )
    return "org = ANY($1)"


def _args(table: str, orgs: list[str], bots: Sequence[str] = ()) -> tuple[Any, ...]:
    if table == BOTS:
        return (orgs, list(bots))
    return (orgs, list(LEFT_JOB_KINDS)) if table == "jobs" or table in _JOB_CHILDREN else (orgs,)


async def held_bots(conn: Any, orgs: list[str]) -> list[str]:
    """The bot names other orgs than `orgs` hold on this Postgres."""
    rows = await conn.fetch(
        f"SELECT DISTINCT name FROM {move_pg._qualified(BOTS)} WHERE org <> ALL($1)", orgs
    )
    return [str(r["name"]) for r in rows]


async def _hold_bot_saves(conn: Any, orgs: list[str]) -> None:
    """Hold off bot saves on this Postgres until the copy commits, and refuse a name both
    `orgs` and another org now hold: another org may have saved a name this copy brought
    since `held_bots` read. A save waiting on this lock reads the bots the copy landed once
    it commits, and refuses a name another org holds then (`pg_machines.save`), so a name is
    one org's at a time. Reads go on: the lock holds off only writes of the table."""
    table = move_pg._qualified(BOTS)
    await conn.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
    rows = await conn.fetch(
        f"SELECT DISTINCT a.name FROM {table} a JOIN {table} b ON b.name = a.name "
        "WHERE a.org = ANY($1) AND b.org <> ALL($1) ORDER BY a.name",
        orgs,
    )
    if rows:
        raise MoveRefused(
            "another org saved bots here under names this copy brought while it ran ("
            + ", ".join(str(r["name"]) for r in rows[:5])
            + "): run the absorb again, which leaves those names out"
        )


def sealed_columns() -> dict[str, dict[str, str]]:
    """Carried table -> {sealed column: purpose}: the Postgres columns `loom secrets reseal`
    seals again (STORED_PG), and those of the tables the ClickHouse registry lists that the
    Postgres authority holds in Postgres (the repository registry, the document-source
    registry and its push setup), whose columns there keep their names."""
    from server.core.sealed_columns import STORED, STORED_PG

    out: dict[str, dict[str, str]] = {}
    for c in (*STORED_PG, *STORED):
        name = c.table.removeprefix("loom.")
        if name in CARRIED and not c.path:
            out.setdefault(name, {})[c.column] = c.purpose
    return out


async def source_orgs(conn: Any) -> list[str]:
    """Every org this Postgres holds namespaces of, the authority's list."""
    rows = await conn.fetch(
        "SELECT DISTINCT org FROM loom.namespaces WHERE org <> ALL($1) ORDER BY org",
        ["", "-", "*"],
    )
    return [str(r["org"]) for r in rows]


async def own_retention(conn: Any, orgs: list[str]) -> list[str]:
    """The orgs, and the namespaces as `org/namespace`, of `orgs` that set retention of their
    own in this Postgres, the authority for both."""
    rows = await conn.fetch(
        "SELECT org, '' AS namespace FROM loom.org_retention WHERE org = ANY($1::text[]) "
        "AND retention_days > 0 UNION ALL SELECT org, namespace FROM loom.namespaces "
        "WHERE org = ANY($1::text[]) AND (retention_days > 0 OR warm_days > 0)",
        orgs,
    )
    return [f"{r['org']}/{r['namespace']}" if r["namespace"] else str(r["org"]) for r in rows]


async def owed(conn: Any, orgs: list[str]) -> dict[str, int]:
    """What the source holds of the orgs that refuses the last pass: description -> rows.
    Its security mirror's deliveries count whatever org they name: an org whose first
    namespace its ClickHouse has not received yet is one the absorb has not listed."""
    out = {}
    for table, (cond, what) in OWED.items():
        whole = table in WHOLE_SOURCE_OWED
        scope = "true" if whole else "org = ANY($1)"
        n = int(
            await conn.fetchval(
                f"SELECT count(*) FROM {move_pg._qualified(table)} WHERE {scope} AND {cond}",
                *(() if whole else (orgs,)),
            )
        )
        if n:
            out[f"{what} ({table})"] = n
    return out


async def bucket_objects(conn: Any, orgs: list[str]) -> tuple[int, dict[str, str]]:
    """How many rows of the orgs name an object, and the deployment roots
    (`s3://<bucket>/<prefix>`) those objects sit at or beside, each with one object a pass
    copies ('' for none): an upload record can name an object the source deleted since
    (`absorb_objects.PG_COPIED`)."""
    total, roots = 0, dict[str, str]()
    for table, kind in absorb_objects.PG_TABLES.items():
        copied = table in absorb_objects.PG_COPIED
        for r in await conn.fetch(
            f"SELECT {absorb_objects.PG_ROOT} AS root, count(*) AS n, min(location) AS sample "
            f"FROM {move_pg._qualified(table)} WHERE org = ANY($1) AND {absorb_objects.OBJECT} "
            "GROUP BY 1",
            orgs,
        ):
            total += int(r["n"])
            root = str(r["root"]).removesuffix(kind)
            absorb_objects.sampled(roots, root, str(r["sample"]) if copied else "")
    return total, roots


async def _located(conn: Any, orgs: list[str]) -> list[tuple[str, str]]:
    """Each object a row of the catalog or the offloads names for the orgs, once, with what
    its root adds to the deployment's (`absorb_objects.PG_COPIED`)."""
    union = " UNION ".join(
        f"SELECT location, '{absorb_objects.PG_TABLES[t]}' AS kind "
        f"FROM {move_pg._qualified(t)} WHERE org = ANY($1) AND {absorb_objects.OBJECT}"
        for t in absorb_objects.PG_COPIED
    )
    return sorted((str(r["location"]), str(r["kind"])) for r in await conn.fetch(union, orgs))


async def drop_worker_state(conn: Any, orgs: list[str]) -> int:
    """Delete the state this deployment's workers wrote of `orgs` (`WORKER_STATE`) from the
    chunks an absorb's earlier passes landed, once those chunks are deleted: the orgs left
    the source before any Postgres copy. How many rows."""
    n = 0
    for table in WORKER_STATE:
        done = await conn.execute(
            f"DELETE FROM {move_pg._qualified(table)} WHERE org = ANY($1)", orgs
        )
        n += int(done.split()[-1])
    return n


async def held(conn: Any, orgs: list[str]) -> dict[str, int]:
    """Carried tables of this Postgres holding rows of the orgs, but for the state its own
    workers write (`WORKER_STATE`): table -> rows."""
    out = {}
    for table in sorted(CARRIED - WORKER_STATE.keys()):
        n = int(
            await conn.fetchval(
                f"SELECT count(*) FROM {move_pg._qualified(table)} WHERE {where(table)}",
                *_args(table, orgs),
            )
        )
        if n:
            out[table] = n
    return out


@dataclass(frozen=True)
class Copied:
    """An absorb's row in `loom.absorb_copies`: the orgs its copy brought, the bot names
    other orgs held here, which it left out, and the source's rows of the orgs it brought
    in each carried table when it copied, as (count, row-hash sum)."""

    orgs: list[str]
    held_bots: list[str]
    tallies: dict[str, tuple[int, int]]


async def copied(conn: Any, absorb_id: str) -> Copied | None:
    """The row the absorb's committed Postgres copy wrote on this Postgres, if any."""
    row = await conn.fetchrow(
        "SELECT orgs, held_bots, tallies::text AS tallies FROM loom.absorb_copies "
        "WHERE absorb_id = $1",
        absorb_id,
    )
    if row is None:
        return None
    tallies = {t: (int(n), int(h)) for t, (n, h) in json.loads(row["tallies"]).items()}
    return Copied(sorted(row["orgs"]), list(row["held_bots"]), tallies)


async def source_tallies(
    conn: Any,
    tables: Mapping[str, PgTable],
    names: Sequence[str],
    orgs: list[str],
    bots: Sequence[str],
) -> dict[str, tuple[int, int]]:
    """Each carried table's rows of the orgs on the source that the copy brings (of the
    bots, those under none of the names `bots` other orgs hold here), every column counted:
    what `loom.absorb_copies` keeps, and a later run reads again."""
    return {name: await _tally(conn, tables[name], orgs, set(), bots) for name in names}


def _tally_sql(table: PgTable, skip: set[str]) -> str:
    cols = ", ".join(move_pg._ident(c) for c in table.columns if c not in skip)
    return (
        "SELECT count(*) AS n, "
        f"coalesce(sum(hashtextextended(ROW({cols})::text, 0)::numeric), 0) AS h "
        f"FROM {move_pg._qualified(table.name)} WHERE {where(table.name)}"
    )


async def _tally(
    conn: Any, table: PgTable, orgs: list[str], skip: set[str], bots: Sequence[str] = ()
) -> tuple[int, int]:
    row = await conn.fetchrow(_tally_sql(table, skip), *_args(table.name, orgs, bots))
    return int(row["n"]), int(row["h"])


async def _check_triggers(conn: Any, names: list[str]) -> None:
    rows = await conn.fetch(
        "SELECT c.relname AS tbl, t.tgname AS name FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = $1 AND c.relname = ANY($2) AND NOT t.tgisinternal",
        move_pg.SCHEMA,
        names,
    )
    unknown = sorted(f"{r['tbl']}.{r['name']}" for r in rows if r["name"] not in KNOWN_TRIGGERS)
    if unknown:
        raise MoveRefused(
            "triggers this absorb does not know are on: " + ", ".join(unknown) + ". A cell's "
            "Postgres places orgs with `loom cell`"
        )


async def _lock_partitions(dst: Any) -> None:
    """Take each `HOURLY` table's partition lock on `dst`'s session, which holds it until
    it closes, as the copy's connection pair does once the absorb returns or fails: no drop
    of their partitions starts meanwhile, and an add of the partition workers waits its
    lock timeout and is refused. No unlock, which on a connection that went would replace
    the copy's error with the connection's (`authority_mover.pass_lock` frees its own
    lock the same way)."""
    for table in HOURLY:
        await dst.execute(f"SELECT pg_advisory_lock({hourly_partitions.lock_key(table)})")


async def _add_partitions(src: Any, dst: Any, orgs: list[str]) -> int:
    """The partitions of each table of `HOURLY` for the hours of the orgs' rows, on `dst`,
    whose session holds the tables' partition locks. The hours are UTC ones, as the
    partitions' are, whatever the session's time zone."""
    added = 0
    for table, column in HOURLY.items():
        hours = await src.fetch(
            f"SELECT DISTINCT date_trunc('hour', {column}, 'UTC') AS h FROM loom.{table} "
            "WHERE org = ANY($1)",
            orgs,
        )
        for r in hours:
            hour: datetime = r["h"]
            async with dst.transaction():
                added += int(await hourly_partitions.add_partition_in(dst, table, hour))
    return added


async def _copy(
    src: Any,
    dst: Any,
    table: PgTable,
    orgs: list[str],
    fmt: str,
    relocation: absorb_objects.Relocation | None = None,
    bots: Sequence[str] = (),
    into: str = "",
) -> int:
    """`table`'s rows of the orgs from `src` into `dst`, in `dst`'s open transaction, or
    into the temporary table `into`; a row naming an original's object names its copy here
    (`relocation`), and a column `RESTATED` names takes its value here."""
    pipe = move_pg._Pipe()
    args = _args(table.name, orgs, bots)
    relocated = relocation is not None and table.name in absorb_objects.PG_TABLES
    restated = RESTATED.get(table.name, {})
    exprs = []
    for c in table.columns:
        if relocated and c == "location":
            exprs.append(f"{absorb_objects.pg_target(f'${len(args) + 1}')} AS location")
        elif c in restated:
            exprs.append(f"{restated[c]} AS {move_pg._ident(c)}")
        else:
            exprs.append(move_pg._ident(c))
    if relocated:
        assert relocation is not None
        args = (*args, relocation.root + absorb_objects.PG_TABLES[table.name])
    query = (
        f"SELECT {', '.join(exprs)} FROM {move_pg._qualified(table.name)} WHERE {where(table.name)}"
    )
    reader = asyncio.create_task(pipe.read_from(src, query, fmt, *args))
    try:
        status = await dst.copy_to_table(
            into or table.name,
            schema_name=None if into else move_pg.SCHEMA,
            columns=list(table.columns),
            source=pipe.chunks(),
            format=fmt,
        )
    finally:
        if not reader.done():
            reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader
    return int(str(status).rsplit(" ", 1)[-1] or 0)


async def _copy_over(src: Any, dst: Any, table: PgTable, orgs: list[str], fmt: str) -> int:
    """`table`'s rows of the orgs, each written over this deployment's row of its key
    (`WORKER_STATE`), through a temporary table the transaction drops."""
    key = WORKER_STATE[table.name]
    into = f"absorb_{table.name}"
    await dst.execute(
        f"CREATE TEMPORARY TABLE {into} (LIKE {move_pg._qualified(table.name)}) ON COMMIT DROP"
    )
    n = await _copy(src, dst, table, orgs, fmt, into=into)
    cols = ", ".join(move_pg._ident(c) for c in table.columns)
    status = await dst.execute(
        f"INSERT INTO {move_pg._qualified(table.name)} ({cols}) SELECT {cols} FROM {into} "
        f"ON CONFLICT ({', '.join(move_pg._ident(c) for c in key)}) DO UPDATE SET "
        + ", ".join(
            f"{move_pg._ident(c)} = EXCLUDED.{move_pg._ident(c)}"
            for c in table.columns
            if c not in key
        )
    )
    if (written := int(str(status).rsplit(" ", 1)[-1] or 0)) != n:
        raise MoveRefused(f"the Postgres copy of {table.name} wrote {written:,} of {n:,} rows")
    return n


async def _copy_resealed(
    src: Any,
    dst: Any,
    table: PgTable,
    orgs: list[str],
    sealed: Mapping[str, str],
    reseal: Callable[[str, str], str | None] | None,
    bots: Sequence[str] = (),
) -> int:
    """`table`'s rows of the orgs with each sealed column (column: purpose) sealed again
    under this deployment's root, and a `CLEARED` one written empty. Without the source's
    root a value is emptied, and what else `_UNSEALED_ALSO` names changes with it."""
    cols = list(table.columns)
    rows = await src.fetch(
        f"SELECT {', '.join(move_pg._ident(c) for c in cols)} "
        f"FROM {move_pg._qualified(table.name)} WHERE {where(table.name)}",
        *_args(table.name, orgs, bots),
    )
    out = []
    for r in rows:
        row = dict(r)
        lost = False
        for column, purpose in sealed.items():
            enc = str(row[column] or "")
            if not enc:
                continue
            if (table.name, column) in CLEARED:
                row[column] = ""
                continue
            got = reseal(purpose, enc) if reseal is not None else None
            if reseal is not None and got is None:
                raise MoveRefused(
                    f"{table.name}.{column}: a value the source's sealing root does not open: "
                    "give the root it seals under, once a reseal there left none under its "
                    "previous one"
                )
            row[column] = got or ""
            lost = lost or got is None
        if lost:
            row.update(_UNSEALED_ALSO.get(table.name, {}))
        out.append(tuple(row[c] for c in cols))
    if out:
        await dst.copy_records_to_table(
            table.name, schema_name=move_pg.SCHEMA, columns=cols, records=out
        )
    return len(out)


async def _rebuild(dst: Any, orgs: list[str]) -> None:
    """`REBUILT`'s rows of the orgs, in the copy's transaction on `dst`: each org whose
    repositories landed is marked changed under this deployment's sequence, so every process
    reads them at its next read of the registry (`pg_code_repos.mark_orgs`). `task_counts`
    is the triggers'."""
    from server.core import pg_code_repos

    rows = await dst.fetch("SELECT DISTINCT org FROM loom.code_repos WHERE org = ANY($1)", orgs)
    if landed := [str(r["org"]) for r in rows]:
        await pg_code_repos.mark_orgs(dst, landed)


async def _raise_sequences(src: Any, dst: Any) -> int:
    rows = await src.fetch(
        "SELECT sequencename AS name, last_value FROM pg_sequences "
        "WHERE schemaname = $1 AND last_value IS NOT NULL",
        move_pg.SCHEMA,
    )
    for r in rows:
        await dst.execute(
            "SELECT setval($1::regclass, greatest($2::bigint, coalesce((SELECT last_value FROM "
            "pg_sequences WHERE schemaname = $3 AND sequencename = $4), 0)), true)",
            move_pg._qualified(r["name"]),
            r["last_value"],
            move_pg.SCHEMA,
            r["name"],
        )
    return len(rows)


async def absorb_postgres(
    source_dsn: str,
    target_dsn: str,
    orgs: list[str],
    *,
    absorb_id: str,
    reseal: Callable[[str, str], str | None] | None,
    progress: Callable[[str], None] = print,
    source_password: str | None = None,
    relocation: absorb_objects.Relocation | None = None,
) -> PgAbsorbReport:
    report = PgAbsorbReport()
    pair = move_pg.connected_pair(source_dsn, target_dsn, password=source_password)
    async with pair as (src, dst):
        source, target = await move_pg.inventory(src), await move_pg.inventory(dst)
        names = sorted(n for n in CARRIED if n in source)
        sealed = sealed_columns()
        bots = await held_bots(dst, orgs)
        rewritten = {
            name: set(_UNSEALED_ALSO.get(name, {}))
            | set(sealed.get(name, {}))
            | set(RESTATED.get(name, {}))
            | ({"location"} if relocation and name in absorb_objects.PG_TABLES else set())
            for name in names
            if name not in WORKER_STATE
        }
        sides = (src, source), (dst, target)
        if (before := await copied(dst, absorb_id)) is not None:
            return await _copied_before(src, source, names, orgs, before)
        if here := await held(dst, orgs):
            raise MoveRefused(
                "this deployment's Postgres holds rows of these orgs that no absorb copy "
                "wrote ("
                + ", ".join(f"{t} {n:,}" for t, n in sorted(here.items())[:5])
                + "): an absorb lands orgs that are new here"
            )
        report.objects = await _preflight(src, source, target, names, orgs, relocation)
        await _check_triggers(dst, names)
        rounds = move_pg.levels(names, await move_pg.references(src))
        same_major = src.get_server_version().major == dst.get_server_version().major
        fmt = "binary" if same_major else "text"
        await _lock_partitions(dst)
        report.partitions_added = await _add_partitions(src, dst, orgs)
        async with dst.transaction():
            for level in rounds:
                for name in level:
                    if name in sealed:
                        n = await _copy_resealed(
                            src, dst, target[name], orgs, sealed[name], reseal, bots
                        )
                    elif name in WORKER_STATE:
                        n = await _copy_over(src, dst, target[name], orgs, fmt)
                    else:
                        n = await _copy(src, dst, target[name], orgs, fmt, relocation, bots)
                    report.tables[name] = n
                    if n:
                        progress(f"  ✓ postgres {name}: {n:,} rows")
            await _rebuild(dst, orgs)
            if mismatched := await _mismatched(*sides, orgs, rewritten, bots):
                raise MoveRefused(
                    "the Postgres copy does not match its source: " + ", ".join(mismatched)
                )
            await dst.execute(
                "INSERT INTO loom.absorb_copies (absorb_id, orgs, held_bots, tallies) "
                "VALUES ($1, $2, $3, $4::jsonb)",
                absorb_id,
                sorted(orgs),
                sorted(bots),
                json.dumps(await source_tallies(src, source, names, orgs, bots)),
            )
            if relocation is not None:
                await asyncio.to_thread(relocation.landed)
            report.sequences = await _raise_sequences(src, dst)
            if BOTS in names:  # late, as bot saves wait on it to the commit
                await _hold_bot_saves(dst, orgs)
            # Last, as it holds the revocation counter until the commit.
            report.revocations = await absorb_revocations_pg.carry(src, dst, orgs, bots)
    return report


async def _copied_before(
    src: Any, source: dict[str, PgTable], names: Sequence[str], orgs: list[str], before: Copied
) -> PgAbsorbReport:
    """The report of the copy an earlier run of the absorb committed here, while the
    source's rows of its orgs match what it recorded; else a refusal naming the tables: the
    orgs have been served here since, and what either side wrote since is kept. This
    deployment's rows are not read, as serving the orgs changes them."""
    stopped = ". The orgs have been served here since that copy, so neither side is "
    stopped += "overwritten: keep the source stopped from the last pass on"
    if sorted(orgs) != before.orgs:
        raise Diverged(
            f"this absorb's Postgres copy brought {', '.join(before.orgs)}, and the source "
            f"holds {', '.join(sorted(orgs))} now" + stopped
        )
    now = await source_tallies(src, source, names, orgs, before.held_bots)
    changed = sorted(
        t for t in now.keys() | before.tallies.keys() if now.get(t) != before.tallies.get(t)
    )
    if changed:
        raise Diverged(
            "the source's Postgres rows of these orgs changed since this absorb's copy "
            "committed here: " + ", ".join(changed) + stopped
        )
    return PgAbsorbReport(
        tables={t: n for t, (n, _) in before.tallies.items() if n}, copied_before=True
    )


async def _preflight(
    src: Any,
    source: dict[str, PgTable],
    target: dict[str, PgTable],
    names: list[str],
    orgs: list[str],
    relocation: absorb_objects.Relocation | None,
) -> int:
    """Refuse schemas that differ, work the source owes and objects this deployment cannot
    hold; then copy the objects the catalog and the offloads name here, before the rows that
    name them, so no reader finds a row whose object is not in this deployment's bucket.
    How many."""
    problems = move_pg.check_columns({n: source[n] for n in names}, target)
    if problems:
        raise MoveRefused(
            "the Postgres schemas differ (" + "; ".join(problems[:5]) + "): run the same "
            "release on both, upgrading the older first"
        )
    if left := await owed(src, orgs):
        raise MoveRefused(owed_text(left))
    count, roots = await bucket_objects(src, orgs)
    if refused := absorb_objects.refusal(count, roots, relocation):
        raise MoveRefused(refused)
    located = await _located(src, orgs)
    for uri, kind in located:
        assert relocation is not None
        await asyncio.to_thread(relocation.copy, uri, kind)
    return len(located)


async def _mismatched(
    there: tuple[Any, dict[str, PgTable]],
    here: tuple[Any, dict[str, PgTable]],
    orgs: list[str],
    rewritten: Mapping[str, set[str]],
    bots: Sequence[str],
) -> list[str]:
    """Each carried table whose rows of the orgs differ between the sides, by count and
    row-hash sum over the columns the copy keeps (`rewritten`: table -> those it does not)."""
    (src, source), (dst, target) = there, here
    out = []
    for name, skip in rewritten.items():
        want = await _tally(src, source[name], orgs, skip, bots)
        got = await _tally(dst, target[name], orgs, skip, bots)
        if want != got:
            out.append(f"{name} (source {want[0]} rows, here {got[0]})")
    return out


def owed_text(left: Mapping[str, int]) -> str:
    return (
        "the source holds work for these orgs it has not finished: "
        + ", ".join(f"{n:,} {what}" for what, n in sorted(left.items()))
        + ". Start its workers alone, with no web process taking requests, until "
        "`loom instance absorb` (a dry run) shows none, then stop them and run again"
    )
