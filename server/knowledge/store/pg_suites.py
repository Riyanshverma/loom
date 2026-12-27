"""The Postgres statements of a namespace's regression suites under the Postgres
authority, which keeps them in Postgres alone: `loom.suite_revisions`,
`loom.suite_result_sets` and `loom.suite_drafts`, and `loom.suites_backfill`, how far the
copy of the rows a ClickHouse-only deployment left has gone
(schemas/pg_migrations/037_suites.sql). Every suite write is one transaction holding the
namespace's lock (`writing`). Only `pending` selects a draft's text."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, NamedTuple

import asyncpg

from server.core import pg, rmt_carry
from server.core.errors import OverloadedError
from server.knowledge.domain.suites import MAX_SUITES, PG_TABLES

# How long a suite write waits for its namespace's lock before it answers 503.
SUITES_LOCK_WAIT_MS = 2000  # not a setting: a request's wait, as a busy claim's
# Every statement of a suite write's transaction has this server bound, and the client
# waits a second past it.
_STATEMENT_MS = SUITES_LOCK_WAIT_MS + 1000
_CLIENT_S = _STATEMENT_MS / 1000 + 1


async def _fetch(conn: Any | None, sql: str, *args: Any) -> list[Any]:
    """On `conn` (a write's transaction) with its client bound, else on the pool."""
    if conn is None:
        return await pg.fetch(sql, *args)
    return list(await conn.fetch(sql, *args, timeout=_CLIENT_S))


# --- revisions ------------------------------------------------------------------------


def _stated(name: str, columns: str, condition: str) -> str:
    """The newest revision at or below the head that states what `condition` tests,
    with `columns` of it, as the lateral join `name`."""
    scope = "r.org = $1 AND r.namespace = $2 AND r.suite = n.suite"
    return (
        f"LEFT JOIN LATERAL (SELECT r.revision, {columns} FROM loom.suite_revisions r "
        f"WHERE {scope} AND r.revision <= h.revision AND {condition} "
        f"ORDER BY r.revision DESC LIMIT 1) {name} ON true "
    )


def _heads_sql(columns: Sequence[str], *, one_suite: bool, at_revision: bool) -> str:
    """Each suite's highest revision, with `columns` of that row, the requirement in
    force at it (`required`: the newest revision at or below it that states one, 0 for
    none) and the document selection in force at it (`source_uris` and
    `source_uri_prefixes` of the newest that states one). The suites are found by a skip
    over the key, and each head by one index probe: no read covers every revision of a
    suite."""
    picked = ", ".join(f"r.{c}" for c in columns)
    taken = ", ".join(f"h.{c}" for c in columns)
    scope = "r.org = $1 AND r.namespace = $2 AND r.suite = n.suite"
    if one_suite:
        names = "names(suite) AS (SELECT $3::text)"
    else:
        names = (
            "RECURSIVE names(suite) AS ((SELECT suite FROM loom.suite_revisions "
            "WHERE org = $1 AND namespace = $2 ORDER BY suite LIMIT 1) UNION ALL "
            "SELECT (SELECT r.suite FROM loom.suite_revisions r WHERE r.org = $1 "
            "AND r.namespace = $2 AND r.suite > n.suite ORDER BY r.suite LIMIT 1) "
            "FROM names n WHERE n.suite IS NOT NULL)"
        )
    upto = " AND r.revision <= $4" if at_revision else ""
    return (
        f"WITH {names} "
        f"SELECT h.suite, h.revision, {taken}, coalesce(q.required, 0) AS required, "
        "coalesce(d.source_uris, '{}') AS source_uris, "
        "coalesce(d.source_uri_prefixes, '{}') AS source_uri_prefixes FROM names n "
        f"CROSS JOIN LATERAL (SELECT r.suite, r.revision, {picked} FROM loom.suite_revisions r "
        f"WHERE {scope}{upto} ORDER BY r.revision DESC LIMIT 1) h "
        + _stated("q", "r.required", "r.required >= 0")
        + _stated("d", "r.source_uris, r.source_uri_prefixes", "r.documents_stated >= 0")
        + f"ORDER BY h.suite LIMIT {MAX_SUITES}"
    )


async def heads(
    org: str,
    namespace: str,
    columns: Sequence[str],
    *,
    suite: str = "",
    revision: int = 0,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The head of every suite of the namespace, or of `suite` alone, at or below
    `revision` when one is named, with `columns`."""
    args: list[Any] = [org, namespace]
    if suite:
        args.append(suite)
        if revision:
            args.append(revision)
    sql = _heads_sql(columns, one_suite=bool(suite), at_revision=bool(suite and revision))
    return [dict(r) for r in await _fetch(conn, sql, *args)]


async def pinned_cases(
    org: str, namespace: str, revisions: dict[str, int], *, conn: Any | None = None
) -> dict[str, list[str]]:
    """`suites.pinned_cases` from `loom.suite_revisions`: each named revision's cases that
    hold a pin, as the JSON of their `case_id` and `pins` alone, by suite."""
    sql = (
        "SELECT r.suite, coalesce((SELECT array_agg(jsonb_build_object("
        "'case_id', c->'case_id', 'pins', c->'pins')::text) "
        "FROM jsonb_array_elements(r.cases::jsonb) c WHERE c ? 'pins'), '{}') AS pinned "
        "FROM loom.suite_revisions r WHERE r.org = $1 AND r.namespace = $2 "
        "AND (r.suite, r.revision) IN (SELECT * FROM unnest($3::text[], $4::int[]))"
    )
    names = list(revisions)
    rows = await _fetch(conn, sql, org, namespace, names, [revisions[n] for n in names])
    return {str(r["suite"]): list(r["pinned"]) for r in rows if r["pinned"]}


# --- result sets ----------------------------------------------------------------------

# The deciding set's order among one group's, as `suite_results._DECIDES`.
_DECIDES = "recorded_at DESC, ('fail' = ANY(candidate)) DESC, ('unavailable' = ANY(candidate)) DESC"


async def newest_counts(
    org: str,
    namespace: str,
    keys: list[str],
    target_kind: str,
    lim: int,
    *,
    cases: bool = False,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """Per group of the sets of kind `target_kind` that name one of `keys` (memory key or
    address, suite, content hash, revision): how many sets it holds and its deciding
    set's outcomes, at most `lim` groups; with `cases`, that set's `case_ids` and
    `candidate` too."""
    picked = "case_ids, candidate" if cases else "candidate"
    sql = (
        f"SELECT memory_key, suite, content_sha256, suite_revision, sets, {picked} "
        "FROM (SELECT DISTINCT ON (memory_key, suite, content_sha256, suite_revision) "
        "memory_key, suite, content_sha256, suite_revision, count(*) OVER w AS sets, "
        f"{picked}, recorded_at FROM loom.suite_result_sets r "
        "WHERE r.org = $1 AND r.namespace = $2 "
        "AND r.memory_key = ANY($3::text[]) AND r.target_kind = $4 "
        "WINDOW w AS (PARTITION BY memory_key, suite, content_sha256, suite_revision) "
        f"ORDER BY memory_key, suite, content_sha256, suite_revision, {_DECIDES}) g LIMIT $5"
    )
    rows = await _fetch(conn, sql, org, namespace, keys, target_kind, lim)
    return [_with_counts(dict(r), "candidate" if cases else "") for r in rows]


async def sets_for(
    org: str,
    namespace: str,
    memory_key: str,
    suite: str,
    content_sha256: str,
    revision: int,
    target_kind: str,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The groups of the sets of kind `target_kind` that name one key or address under
    one suite, as `suite_results.sets_for` reads them: the asked group first, then at
    most one other."""
    sql = (
        "SELECT * FROM (SELECT DISTINCT ON (content_sha256, suite_revision) content_sha256, "
        "suite_revision, count(*) OVER w AS sets, "
        "count(*) FILTER (WHERE 'fail' = ANY(candidate)) OVER w AS failed_sets, "
        "case_ids, candidate, baseline, config, runner, recorded_at "
        "FROM loom.suite_result_sets r WHERE r.org = $1 AND r.namespace = $2 "
        "AND r.memory_key = $3 AND r.target_kind = $7 AND r.suite = $4 "
        "WINDOW w AS (PARTITION BY content_sha256, suite_revision) "
        f"ORDER BY content_sha256, suite_revision, {_DECIDES}) g "
        "ORDER BY (content_sha256 = $5 AND suite_revision = $6) DESC LIMIT 2"
    )
    args = (org, namespace, memory_key, suite, content_sha256, revision, target_kind)
    return [_with_counts(dict(r), "candidate") for r in await _fetch(conn, sql, *args)]


def _with_counts(row: dict[str, Any], keep: str = "") -> dict[str, Any]:
    """`row` with its deciding set's cases by outcome; its `candidate` kept by `keep`."""
    candidate = list(row["candidate"]) if keep else list(row.pop("candidate"))
    for outcome, name in (("pass", "passed"), ("fail", "failed"), ("unavailable", "unavailable")):
        row[name] = candidate.count(outcome)
    return row


# --- drafts ---------------------------------------------------------------------------


# A new namespace can look like a single row to the planner. Group once by case
# so it cannot scan every revision again for each draft. A dismissal and a case
# in any published revision both disqualify the id, regardless of write order.
_PENDING_IN_NAMESPACE = """
    SELECT suite, case_id, min(drafted_at) AS drafted_at
    FROM (
        SELECT suite, case_id, drafted_at, true AS pending
        FROM loom.suite_drafts WHERE org = $1 AND namespace = $2 AND content <> ''
        UNION ALL
        SELECT suite, case_id, NULL, false
        FROM loom.suite_drafts WHERE org = $1 AND namespace = $2 AND content = ''
        UNION ALL
        SELECT suite, unnest(case_ids) COLLATE "C", NULL, false
        FROM loom.suite_revisions WHERE org = $1 AND namespace = $2
    ) cases
    GROUP BY suite, case_id HAVING bool_and(pending)
"""


def _pending_sql(*, narrowed: bool, columns: str) -> str:
    """The drafts no row dismisses and no revision holds: `$3` the suite, `$4` the ids
    asked."""
    where = "d.org = $1 AND d.namespace = $2 AND d.suite = $3"
    if narrowed:
        where += " AND d.case_id = ANY($4::text[])"
    return (
        f"SELECT d.suite, d.case_id{columns} FROM loom.suite_drafts d WHERE {where} "
        "AND d.content <> '' AND NOT EXISTS ("
        "SELECT 1 FROM loom.suite_drafts x WHERE x.org = $1 AND x.namespace = $2 "
        "AND x.suite = d.suite AND x.case_id = d.case_id AND x.content = '') "
        "AND NOT EXISTS (SELECT 1 FROM loom.suite_revisions r "
        "WHERE r.case_ids @> ARRAY[d.case_id::text] AND r.org = $1 AND r.namespace = $2 "
        "AND r.suite = d.suite)"
    )


async def pending(
    org: str,
    namespace: str,
    suite: str,
    lim: int,
    case_ids: Sequence[str] | None = None,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The suite's pending drafts, or those of them `case_ids` names, oldest first, at
    most `lim`: each with its case as stored, who filed it and when."""
    sql = _pending_sql(
        narrowed=case_ids is not None,
        columns=", d.content, d.drafted_by, d.drafted_at",
    )
    args: list[Any] = [org, namespace, suite]
    if case_ids is not None:
        args.append(list(case_ids))
    rows = await _fetch(conn, f"{sql} ORDER BY d.drafted_at, d.case_id LIMIT {int(lim)}", *args)
    return [dict(r) for r in rows]


async def pending_ids(
    org: str, namespace: str, suite: str, case_ids: Sequence[str], *, conn: Any | None = None
) -> list[str]:
    """The ids of `case_ids` that name a pending draft of the suite, in order; no text."""
    sql = _pending_sql(narrowed=True, columns="")
    rows = await _fetch(conn, f"{sql} ORDER BY d.case_id", org, namespace, suite, list(case_ids))
    return [str(r["case_id"]) for r in rows]


async def pending_counts(
    org: str, namespace: str, suite: str, *, conn: Any | None = None
) -> dict[str, int]:
    """How many drafts of each suite (or `suite` alone) are pending."""
    inner = _pending_sql(narrowed=False, columns="") if suite else _PENDING_IN_NAMESPACE
    sql = f"SELECT suite, count(*) AS pending FROM ({inner}) p GROUP BY suite"
    args = [org, namespace, suite] if suite else [org, namespace]
    rows = await _fetch(conn, sql, *args)
    return {str(r["suite"]): int(r["pending"]) for r in rows}


async def pending_suites(
    org: str, namespace: str, lim: int, *, conn: Any | None = None
) -> list[dict[str, Any]]:
    """The suites that hold a pending draft, at most `lim`, the one whose oldest pending
    draft was filed first leading, then by name: each with how many it holds (`pending`),
    when the oldest was filed (`oldest_at`) and how many such suites there are (`total`)."""
    sql = (
        "SELECT s.suite, s.pending, s.oldest_at, count(*) OVER () AS total FROM ("
        "SELECT p.suite, count(*) AS pending, min(p.drafted_at) AS oldest_at "
        f"FROM ({_PENDING_IN_NAMESPACE}) p GROUP BY p.suite) s "
        f"ORDER BY s.oldest_at, s.suite LIMIT {int(lim)}"
    )
    return [dict(r) for r in await _fetch(conn, sql, org, namespace)]


# --- writes ---------------------------------------------------------------------------


def _idle_ms() -> int:
    """How long a suite write's transaction may sit idle between two of its statements:
    a publish that changes the requirement waits there on its audit row, one ClickHouse
    insert (`audit.emit_strict`, `server/knowledge/app/suites.py`). The insert's send
    bound and 10 s for its reconnects, never below the session's own limit."""
    insert_ms = int((rmt_carry.send_bound_s() + 10) * 1000)
    return max(int(pg.idle_timeout_ms()), insert_ms)


@asynccontextmanager
async def writing(org: str, namespace: str, *, exclusive: bool) -> AsyncIterator[Any]:
    """One transaction on a short dedicated session holding the namespace's lock
    (`pg.lock_suites`), waited for `SUITES_LOCK_WAIT_MS` (503 past it), committed when the
    block ends and rolled back by closing the session when it raises. The transaction
    may sit idle across a publish's audit insert (`_idle_ms`); every statement has a
    server bound and a client one past it. A Postgres error in the block or the commit
    that a retry may clear answers 503 POSTGRES_UNAVAILABLE, `outcome_unknown` when it
    was the commit's."""
    async with pg.dedicated(session_class="short") as conn:
        committing = False
        try:
            await conn.execute("BEGIN", timeout=_CLIENT_S)
            await conn.execute(
                "SELECT set_config('idle_in_transaction_session_timeout', $1, true), "
                "set_config('lock_timeout', $2, true), set_config('statement_timeout', $3, true)",
                f"{_idle_ms()}ms",
                f"{SUITES_LOCK_WAIT_MS}ms",
                f"{_STATEMENT_MS}ms",
                timeout=_CLIENT_S,
            )
            await pg.lock_suites(conn, org, [namespace], exclusive=exclusive, client_s=_CLIENT_S)
            yield conn
            committing = True
            await conn.execute("COMMIT", timeout=_CLIENT_S)
        except asyncpg.LockNotAvailableError:
            raise OverloadedError(
                f"another write to the regression suites of {namespace!r} is being saved; "
                "retry shortly"
            ) from None
        except Exception as e:
            # A lost or failed Postgres answer is 503, as pg.transaction's; a lost COMMIT
            # answer may have committed.
            pg.raise_if_unavailable_on(conn, e, committing=committing)
            raise


REVISION_COLUMNS = (
    "org",
    "namespace",
    "suite",
    "revision",
    "memory_keys",
    "memory_key_prefixes",
    "case_ids",
    "case_kinds",
    "cases",
    "required",
    "source_uris",
    "source_uri_prefixes",
    "documents_stated",
    "written_by",
    "written_at",
)
RESULT_COLUMNS = (
    "org",
    "namespace",
    "suite",
    "memory_key",
    "content_sha256",
    "suite_revision",
    "case_ids",
    "candidate",
    "baseline",
    "config",
    "runner",
    "recorded_at",
    "target_kind",
)
DRAFT_COLUMNS = ("org", "namespace", "suite", "case_id", "content", "drafted_by", "drafted_at")
# The columns of each Postgres table, as its ClickHouse twin names them.
TABLES = {
    PG_TABLES["loom.knowledge_suites"]: REVISION_COLUMNS,
    PG_TABLES["loom.knowledge_suite_results"]: RESULT_COLUMNS,
    PG_TABLES["loom.knowledge_suite_drafts"]: DRAFT_COLUMNS,
}


def _stored(value: Any) -> Any:
    """A ClickHouse row's value as Postgres stores it: a naive time is UTC."""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    if isinstance(value, tuple):
        return list(value)
    return value


def _insert_sql(table: str) -> str:
    columns = (*TABLES[table], "id", "copied")
    marks = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})"


def _values(table: str, row: dict[str, Any], *, copied: bool) -> list[Any]:
    return [*(_stored(row[c]) for c in TABLES[table]), uuid.UUID(str(row["id"])), copied]


async def insert(conn: Any, table: str, rows: Sequence[dict[str, Any]]) -> None:
    """Insert a write's `rows`, each with its `id`, into `table`, each statement bounded."""
    sql = _insert_sql(table)
    for row in rows:
        await conn.execute(sql, *_values(table, row, copied=False), timeout=_CLIENT_S)


async def copy(conn: Any, table: str, org: str, namespace: str, rows: list[dict[str, Any]]) -> int:
    """Insert into `table` the copies of one namespace's `rows` (one page of the boot
    copy, each with its derived `id`), marked `copied`, skipping the ids the namespace
    already holds. How many were new."""
    if not rows:
        return 0
    values = [_values(table, row, copied=True) for row in rows]
    held = await conn.fetch(
        f"SELECT id FROM {table} WHERE org = $1 AND namespace = $2 AND id = ANY($3::uuid[])",
        org,
        namespace,
        [v[-2] for v in values],
    )
    stored = {r["id"] for r in held}
    fresh = [v for v in values if v[-2] not in stored]
    if fresh:
        await conn.executemany(_insert_sql(table) + " ON CONFLICT DO NOTHING", fresh)
    return len(fresh)


# --- the copy at boot ------------------------------------------------------------------


class Walk(NamedTuple):
    """The copy's walk over the namespaces: when it started and the last namespace it
    copied."""

    started: datetime
    after: tuple[str, str]


async def open_walk(conn: Any) -> Walk | None:
    """The walk in progress, or a new one started at the Postgres clock; None once a
    copy has ended, so no boot copies after another process ended the walk."""
    row = await conn.fetchrow(
        "INSERT INTO loom.suites_backfill (id, walk_started) VALUES (true, clock_timestamp()) "
        "ON CONFLICT (id) DO UPDATE SET walk_started = "
        "coalesce(loom.suites_backfill.walk_started, EXCLUDED.walk_started) "
        "WHERE loom.suites_backfill.copied_through IS NULL "
        "RETURNING walk_started, walk_org, walk_namespace"
    )
    if row is None:
        return None
    return Walk(row["walk_started"], (row["walk_org"], row["walk_namespace"]))


async def advance_walk(conn: Any, walk: Walk, org: str, namespace: str) -> bool:
    """Record that the walk copied every namespace up to `(org, namespace)`; never moves
    it back. False once the walk has ended: another process copied every namespace."""
    # Both sides of SET read the row as it was.
    status: str = await conn.execute(
        "UPDATE loom.suites_backfill SET "
        "walk_org = CASE WHEN (walk_org, walk_namespace) < ($2, $3) THEN $2 ELSE walk_org END, "
        "walk_namespace = CASE WHEN (walk_org, walk_namespace) < ($2, $3) THEN $3 "
        "ELSE walk_namespace END WHERE walk_started = $1",
        walk.started,
        org,
        namespace,
    )
    return status.split()[-1] != "0"


async def end_walk(conn: Any, walk: Walk) -> None:
    """Record the copy's end at the walk's start and close the walk; a walk another
    process ended stays as that one left it."""
    await conn.execute(
        "UPDATE loom.suites_backfill SET copied_through = walk_started, "
        "walk_started = NULL, walk_org = '', walk_namespace = '' WHERE walk_started = $1",
        walk.started,
    )
