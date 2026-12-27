"""The document vector index's state under the Postgres authority: the statements on
`loom.chunk_vector_state` in Postgres (schemas/pg_migrations/064_chunk_vector_state.sql),
for the index's slots and the postings' slots, but for an erasure's delete of a
namespace's rows (`server/erasure/store/steps_pg.py`). The memory index's state stays in
ClickHouse in both modes.

A slot of a namespace is one row, updated in place. Each write is one
`INSERT ... ON CONFLICT DO UPDATE`: Postgres locks the held row and decides the version,
a reset's condition, the times a layered write keeps and a purge window's close on the
row's latest committed version, so no concurrent writer's fact is lost. ClickHouse's
`INSERT ... SELECT` reads the held row without a lock instead. A version is a whole
millisecond of Postgres's clock, and at least one millisecond after the held row's, so a
slot's versions strictly increase whatever the clock did: a build row names its reset by
that millisecond, and a terms row its terms_reset. A reset of several namespaces locks
their rows in the byte order of the key, as a reset of every index does, so two resets
that share rows queue instead of deadlocking. The method's write commits in a transaction
of its own, so a commit whose answer was lost is reported `outcome_unknown`; a reset, a
purge and a build's or a sweep's progress are sent alone, and their writers send them again.

A detail keeps each value exactly. A string Postgres cannot store (a NUL character, a
lone surrogate) is written as `pg.keep_text` writes it and read back: a build's cursor
and sampled keys and a postings sweep's cursor copy a chunk's key, which chunks written
under the ClickHouse authority may hold. A key Postgres cannot store is refused,
and no writer builds one. No row holds a name Postgres cannot store: a read of one finds
no state, a reset leaves it out and a write of one writes nothing.

The reads return the rows and Postgres's clock; `domain`'s functions compute from them
what ClickHouse's statements compute in SQL, so every decision on the state is shared.

Last, the module holds the Postgres side of the boot's copy of the ClickHouse table
(`server/knowledge/app/vector_state_boot.py`): the insert of the copied rows.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.vectors.index.domain import (
    BUILD,
    DEFAULT,
    DISCOVERY,
    DROPPED_AT,
    FILL_STARTED_AT,
    GRAPH,
    GRAPH_BUILDS,
    GRAPH_BYTES,
    HNSW,
    IVF,
    METHOD,
    OVER_BUDGET,
    PENDING_DETAIL,
    PURGE,
    PURGE_DUE,
    READY,
    READY_AT,
    RESET,
    SERVING,
    SOURCE,
    UPGRADE,
    WAITING,
    HeldBytes,
    IndexState,
    build_rows,
    fill_wait_ms,
    index_state,
    writable_slot,
)

_INSERT = (
    "INSERT INTO loom.chunk_vector_state AS t "
    "(org, namespace, slot, value, detail, actor, written_at) "
)
# A new row's version, and the version of one that replaces `t`.
_NOW = "date_trunc('milliseconds', clock_timestamp())"
_VERSION = "greatest(EXCLUDED.written_at, t.written_at + interval '1 millisecond')"
_REPLACE = (
    "ON CONFLICT (org, namespace, slot) DO UPDATE SET value = EXCLUDED.value, "
    f"detail = EXCLUDED.detail, actor = EXCLUDED.actor, written_at = {_VERSION}"
)
# Only an erasure's own reset (it carries `drop`) and the restore reset
# (`WRITE_RESTORE_RESET`, which says why) are written over an erasure's reset whose
# partition drop is still to come: the erasure's resume finds the namespace by that row.
# Neither side is ever NULL: a missing key is simply not contained.
_PENDING = f"'{json.dumps(PENDING_DETAIL, sort_keys=True)}'::jsonb"
_UNLESS_PENDING = f" WHERE EXCLUDED.detail ? 'drop' OR NOT t.detail @> {_PENDING}"

WRITE_METHOD = _INSERT + f"VALUES ($1, $2, '{METHOD}', $3, '{{}}', $4, {_NOW}) " + _REPLACE
# A `method` row for each namespace that holds none, the rows locked in the key's byte
# order; a held row stays as it is.
WRITE_UNSET_METHODS = (
    _INSERT
    + f"SELECT $1, ns, '{METHOD}', $3, $4::jsonb, $5, {_NOW} "
    + 'FROM unnest($2::text[]) AS ns ORDER BY ns COLLATE "C" '
    + "ON CONFLICT (org, namespace, slot) DO NOTHING"
)
WRITE_PURGE = _INSERT + f"VALUES ($1, $2, '{PURGE}', '', '{{}}', $3, {_NOW}) " + _REPLACE
# The namespaces sorted in the key's byte order, whatever the database's collation.
WRITE_RESET = (
    _INSERT
    + f"SELECT $1, ns, '{RESET}', '', $3::jsonb, $4, {_NOW} "
    + 'FROM unnest($2::text[]) AS ns ORDER BY ns COLLATE "C" '
    + _REPLACE
    + _UNLESS_PENDING
)


def _holds(term: str) -> str:
    """Whether the namespace of the row aliased `b` holds a row (aliased `m`) of `term`."""
    return (
        "EXISTS (SELECT 1 FROM loom.chunk_vector_state m "
        f"WHERE m.org = b.org AND m.namespace = b.namespace AND {term})"
    )


# A `build` row of a graph's build (`domain.builds_graph`), of the table aliased `b`.
_GRAPH_BUILD_VALUES = ", ".join(f"'{v}'" for v in sorted(GRAPH_BUILDS))
_GRAPH_BUILD = (
    f"COALESCE(b.slot = '{BUILD}' AND b.value IN ({_GRAPH_BUILD_VALUES}) "
    f"AND b.detail ->> 'method' = '{HNSW}', false)"
)
# A `build` row aliased `b` whose graph is asked for with no `method` override
# (`domain.asks_graph`): a graph's build, no row that names a method and a reset.
_OVERRIDE = f"m.slot = '{METHOD}' AND m.value NOT IN ('', '{DEFAULT}')"
_DEFAULT_GRAPH = f"({_GRAPH_BUILD} AND NOT {_holds(_OVERRIDE)} AND {_holds(f"m.slot = '{RESET}'")})"


def _reset_every(*methods: str) -> str:
    """One `reset` row for every namespace whose method is one of `methods` or whose
    graph is asked for with no override (`_DEFAULT_GRAPH`), the rows locked in the key's
    byte order. A namespace is one of the two: a method row that names one is an
    override."""
    listed = ", ".join(f"'{m}'" for m in methods)
    return (
        _INSERT
        + f"SELECT b.org, b.namespace, '{RESET}', '', $1::jsonb, $2, {_NOW} "
        + f"FROM loom.chunk_vector_state b WHERE (b.slot = '{METHOD}' AND b.value IN ({listed})) "
        + f"OR {_DEFAULT_GRAPH} "
        + 'ORDER BY b.org COLLATE "C", b.namespace COLLATE "C" '
        + _REPLACE
    )


WRITE_RESET_EVERY_INDEX = _reset_every(HNSW) + _UNLESS_PENDING
# `loom reconcile`'s reset after a restore is written over a pending drop too. Every server
# and worker is stopped. An `hnsw` build it begins drops every partition of the namespace
# before it copies the chunks again, which is what that drop was to do; an `ivf` build,
# which waits while a drop is to come, trains again on the copy rows the erasure left.
WRITE_RESTORE_RESET = _reset_every(HNSW, IVF)


# A UTC time as text, in the form ClickHouse's `toString` gives a DateTime64(3), which
# ClickHouse and `domain.stamp_ms` parse.
_STAMP = "to_char({}, 'YYYY-MM-DD HH24:MI:SS.MS')"


def _layered(slot: str) -> str:
    """The namespace's `slot` row in three layers, the later over the earlier: the held
    row's non-empty times named in `keep` ($5), read under its lock, the writer's detail
    ($4), and Postgres's clock under each key of `stamp` ($6), as `_STAMP`. One clock read
    gives the stamps and a new row's version."""
    return (
        _INSERT
        + f"SELECT $1, $2, '{slot}', $3, $4::jsonb || coalesce((SELECT jsonb_object_agg(k, "
        + _STAMP.format("c.at AT TIME ZONE 'UTC'")
        + ") FROM unnest($6::text[]) AS k), '{}'), $7, date_trunc('milliseconds', c.at) "
        + "FROM (SELECT clock_timestamp() AS at) AS c "
        + "ON CONFLICT (org, namespace, slot) DO UPDATE SET value = EXCLUDED.value, "
        + "detail = coalesce((SELECT jsonb_object_agg(k, t.detail -> k) "
        + "FROM unnest($5::text[]) AS k "
        + "WHERE jsonb_typeof(t.detail -> k) = 'string' AND t.detail ->> k <> ''), '{}') "
        + f"|| EXCLUDED.detail, actor = EXCLUDED.actor, written_at = {_VERSION}"
    )


# Each layered slot has its own statement, with the slot a literal of it. The postings'
# slots are named in server.knowledge.domain.chunk_terms, which core does not import.
WRITE_BUILD = _layered(BUILD)
WRITE_TERMS = _layered("terms")
WRITE_TERMS_RESET = _layered("terms_reset")

# The close the held row names (UTC), when it reads as a time.
_HELD_DUE = (
    "CASE WHEN pg_input_is_valid(t.detail ->> 'due_at', 'timestamp') "
    "THEN (t.detail ->> 'due_at')::timestamp END"
)
# The namespace's `purge_due` row: a window that closes `$3` seconds from now, or at `$4` or
# at the held row's close still to come when that is sooner, so a window is only ever
# pulled in. LEAST skips a NULL. EXCLUDED.written_at is the statement's clock.
WRITE_PURGE_DUE = (
    _INSERT
    + f"SELECT $1, $2, '{PURGE_DUE}', '', jsonb_build_object('due_at', "
    + _STAMP.format(
        "least(c.at + make_interval(secs => $3::int), $4::timestamptz) AT TIME ZONE 'UTC'"
    )
    + "), $5, date_trunc('milliseconds', c.at) FROM (SELECT clock_timestamp() AS at) AS c "
    + "ON CONFLICT (org, namespace, slot) DO UPDATE SET value = EXCLUDED.value, "
    + "detail = jsonb_build_object('due_at', "
    + _STAMP.format(
        "least((EXCLUDED.detail ->> 'due_at')::timestamp, "
        f"CASE WHEN {_HELD_DUE} > EXCLUDED.written_at AT TIME ZONE 'UTC' THEN {_HELD_DUE} END)"
    )
    + f"), actor = EXCLUDED.actor, written_at = {_VERSION}"
)

# A `build` row, not `ready`, of a build that keeps the graph it replaces serving
# (`domain.keeps_old_graph`), of the table aliased `b`.
_KEEPS_OLD_GRAPH = (
    f"COALESCE(b.slot = '{BUILD}' AND b.value <> '{READY}' "
    f"AND b.detail ->> '{SERVING}' = '{HNSW}' "
    f"AND jsonb_typeof(b.detail -> '{GRAPH}') = 'object', false)"
)
# A `method` row, of any scope, that the upgrade wrote (`domain.by_upgrade`), of the
# table aliased `b`.
_BY_UPGRADE = (
    f"COALESCE((b.slot = '{METHOD}' OR b.slot LIKE '{METHOD}/%') "
    f"AND b.detail ->> '{SOURCE}' = '{UPGRADE}', false)"
)
# The value of every slot of the org's namespaces, the reason, model and total its detail
# holds, whether it serves a graph beside a build, whether the upgrade wrote it, the
# method a move moves to, the one serving meanwhile and whether its partitions were
# dropped (`domain.row_move`, `domain.move_dropped`), whether it is a graph's build and,
# of the discovery's row, its `waiting` and `over_budget` lists: what the cached state
# holds. A `failed` build row of the release before this one, which gave the reason
# `cache_too_small`, reads as held (`domain.slot_value`).
STATE = (
    "SELECT namespace, slot, value, detail ->> 'reason' AS reason, "
    "detail ->> 'model' AS model, (detail ->> 'total')::bigint AS total, "
    f"{_KEEPS_OLD_GRAPH} AS keeps_old_graph, {_BY_UPGRADE} AS by_upgrade, "
    f"detail ->> 'method' AS target, detail ->> '{SERVING}' AS serving, "
    f"detail ? '{DROPPED_AT}' AS dropped, {_GRAPH_BUILD} AS graph_build, "
    + ", ".join(
        f"CASE WHEN b.slot = '{DISCOVERY}' THEN b.detail -> '{key}' END AS {key}"
        for key in (WAITING, OVER_BUDGET)
    )
    + " FROM loom.chunk_vector_state b WHERE org = $1"
)
# Postgres's clock in epoch milliseconds, read once for the statement.
_NOW_MS = "(SELECT floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint) AS now_ms"
_WRITTEN_MS = "floor(extract(epoch FROM written_at) * 1000)::bigint AS written_ms"
# A raw row.
_ROW = f"org, namespace, slot, value, detail, {_WRITTEN_MS}, {_NOW_MS}"
# The index's slots, through the partial index that holds no postings row: the list is the
# index's predicate, in its order.
_INDEX_SLOTS = ", ".join(f"'{slot}'" for slot in (METHOD, RESET, BUILD, PURGE, PURGE_DUE))
_BUILD_ROWS = (
    f"SELECT {_ROW} FROM loom.chunk_vector_state "
    f"WHERE slot IN ({_INDEX_SLOTS})<of> ORDER BY org, namespace"
)
BUILD_STATES = _BUILD_ROWS.replace("<of>", "")
ORG_BUILD_STATES = _BUILD_ROWS.replace("<of>", " AND org = $1")
BUILD_STATE = _BUILD_ROWS.replace("<of>", " AND org = $1 AND namespace = $2")
PENDING_DROPS = (
    "SELECT namespace FROM loom.chunk_vector_state "
    f"WHERE org = $1 AND slot = '{RESET}' AND detail @> {_PENDING} ORDER BY namespace"
)
# The fill start of each `$2` row of the org that holds one: a row without it waits nothing.
_FILL_STARTS = (
    f"SELECT detail -> '{FILL_STARTED_AT}' AS started, {_NOW_MS} "
    "FROM loom.chunk_vector_state "
    f"WHERE org = $1 AND slot = $2 AND detail ? '{FILL_STARTED_AT}'<of>"
)
FILL_STARTS_ORG = _FILL_STARTS.replace("<of>", "")
FILL_STARTS = _FILL_STARTS.replace("<of>", " AND namespace = ANY($3::text[])")
# A build row's recorded graph bytes, of the graph that serves beside a build where one
# does; a figure that is not a whole number counts 0.
_FACTS = f"(CASE WHEN {_KEEPS_OLD_GRAPH} THEN b.detail -> '{GRAPH}' ELSE b.detail END)"
_RECORDED = (
    f"CASE WHEN jsonb_typeof({_FACTS} -> '{GRAPH_BYTES}') = 'number' "
    f"AND ({_FACTS} ->> '{GRAPH_BYTES}') ~ '^[0-9]+$' "
    f"THEN ({_FACTS} ->> '{GRAPH_BYTES}')::numeric ELSE 0 END"
)
# The graph bytes of every build row that is ready, or has been and is catching up, of a
# namespace whose graph is asked for (`domain.asks_graph`), and of every build row that
# serves a graph beside a build or a move to another method, summed over the
# deployment, the org $1 and its namespace $2.
GRAPH_BYTES_HELD = (
    f"SELECT COALESCE(SUM({_RECORDED}), 0) AS deployment, "
    f"COALESCE(SUM({_RECORDED}) FILTER (WHERE b.org = $1), 0) AS org_bytes, "
    f"COALESCE(SUM({_RECORDED}) FILTER (WHERE b.org = $1 AND b.namespace = $2), 0) "
    "AS namespace_bytes FROM loom.chunk_vector_state b "
    f"WHERE b.slot = '{BUILD}' AND (b.value = '{READY}' OR b.detail ? '{READY_AT}' "
    f"OR {_KEEPS_OLD_GRAPH}) "
    f"AND ({_KEEPS_OLD_GRAPH} OR {_holds(f"m.slot = '{METHOD}' AND m.value = '{HNSW}'")} "
    f"OR {_DEFAULT_GRAPH})"
)
# A namespace's `build` row alone: a `method` or a `reset` row written meanwhile stays.
DELETE_BUILD = (
    f"DELETE FROM loom.chunk_vector_state WHERE org = $1 AND namespace = $2 AND slot = '{BUILD}'"
)
# Raw rows of the slots `$1`, a list in each detail under the key `$2` cut to its first
# element: whether it is empty is read, not its length in bytes.
_SAMPLED = (
    "CASE WHEN jsonb_typeof(detail -> $2::text) = 'array' "
    "AND jsonb_array_length(detail -> $2::text) > 1 "
    "THEN jsonb_set(detail, ARRAY[$2::text], jsonb_build_array(detail -> $2::text -> 0)) "
    "ELSE detail END"
)
_SLOT_ROWS = (
    f"SELECT org, namespace, slot, value, {_SAMPLED} AS detail, {_WRITTEN_MS}, {_NOW_MS} "
    "FROM loom.chunk_vector_state WHERE slot = ANY($1::text[])<of>"
)
SLOT_ROWS = _SLOT_ROWS.replace("<of>", "")
ORG_SLOT_ROWS = _SLOT_ROWS.replace("<of>", " AND org = $3")
NAMESPACE_SLOT_ROWS = _SLOT_ROWS.replace("<of>", " AND org = $3 AND namespace = $4")
# The rows of the slots `$1` with no detail.
SLOT_AGES = (
    f"SELECT org, namespace, slot, value, {_WRITTEN_MS}, {_NOW_MS} "
    "FROM loom.chunk_vector_state WHERE slot = ANY($1::text[])"
)
# The org, namespace and detail's `model` of every row of slot $1 that holds value $2.
MODELS_HOLDING = (
    "SELECT org, namespace, detail ->> 'model' AS model "
    "FROM loom.chunk_vector_state WHERE slot = $1 AND value = $2"
)


# --- What a detail holds ---


def _unstorable_key(val: Any) -> bool:
    if isinstance(val, dict):
        return any(pg.unstorable(k) or _unstorable_key(v) for k, v in val.items())
    if isinstance(val, list):
        return any(_unstorable_key(v) for v in val)
    return False


def encoded(detail: str) -> dict[str, Any]:
    """A writer's detail (JSON text) as the column keeps it. ValueError for one that is
    not a JSON object, or has a key Postgres cannot store."""
    parsed = json.loads(detail)
    if not isinstance(parsed, dict):
        raise ValueError("a vector index state detail is a JSON object")
    if _unstorable_key(parsed):
        raise ValueError("a vector index state detail has a key Postgres cannot store")
    kept: dict[str, Any] = pg.keep_text(parsed)
    return kept


def _actor(actor: str) -> str:
    # No decision reads the actor.
    return "" if pg.unstorable(actor) else actor


def _raw(records: Sequence[Any]) -> tuple[list[dict[str, Any]], int]:
    rows = [
        {
            "org": r["org"],
            "namespace": r["namespace"],
            "slot": r["slot"],
            "value": r["value"],
            "detail": pg.restore_text(r["detail"]),
            "written_ms": int(r["written_ms"]),
        }
        for r in records
    ]
    return rows, int(records[0]["now_ms"]) if records else 0


# --- The statements ---


async def read_state(org: str) -> list[dict[str, Any]]:
    """The value of every slot of the org's namespaces (`namespace`, `slot`, `value`,
    the `reason`, `model` and `total` of its detail, whether it keeps a graph serving,
    the `by_upgrade` and `graph_build` flags, a move's `target` and `serving`, and the
    discovery's `waiting` and `over_budget` lists): what a write and a search plan read
    of an org, with no other detail."""
    if pg.unstorable(org):
        return []
    return [dict(r) for r in await pg.fetch(STATE, org)]


async def build_states_at() -> tuple[list[IndexState], int]:
    """Every namespace of the deployment that holds a row of the index's slots, as the
    index build reads it, and Postgres's clock when it read them in epoch milliseconds
    (0 with no row)."""
    rows, now_ms = _raw(await pg.fetch(BUILD_STATES))
    return [index_state(row) for row in build_rows(rows, now_ms)], now_ms


async def build_states() -> list[IndexState]:
    """The states of `build_states_at`."""
    return (await build_states_at())[0]


async def org_build_states(org: str) -> list[IndexState]:
    """The same of one org's namespaces."""
    if pg.unstorable(org):
        return []
    rows, now_ms = _raw(await pg.fetch(ORG_BUILD_STATES, org))
    return [index_state(row) for row in build_rows(rows, now_ms)]


async def build_state(org: str, namespace: str) -> IndexState:
    """One namespace now; every slot empty when it holds none of those rows."""
    rows: list[dict[str, Any]] = []
    if not pg.unstorable(org) and not pg.unstorable(namespace):
        rows = build_rows(*_raw(await pg.fetch(BUILD_STATE, org, namespace)))
    return index_state(rows[0] if rows else {"org": org, "namespace": namespace})


async def pending_drops(org: str) -> list[str]:
    """The org's namespaces whose reset is an erasure's with its drop still to come."""
    if pg.unstorable(org):
        return []
    return [str(r["namespace"]) for r in await pg.fetch(PENDING_DROPS, org)]


async def fill_wait_seconds(
    org: str, namespaces: Sequence[str] | None, *, slot: str, limit_s: int
) -> float:
    """What is left of `limit_s` since the newest fill start (`FILL_STARTED_AT`) the
    `slot` rows of these namespaces hold, or of every namespace of the org for None, by
    Postgres's clock; 0.0 with none inside the limit. A fill start that is no time
    waits the whole limit."""
    if pg.unstorable(org):
        return 0.0
    if namespaces is None:
        records = await pg.fetch(FILL_STARTS_ORG, org, slot)
    else:
        names = [n for n in set(namespaces) if not pg.unstorable(n)]
        if not names:
            return 0.0
        records = await pg.fetch(FILL_STARTS, org, slot, names)
    if not records:
        return 0.0
    now_ms = int(records[0]["now_ms"])
    return fill_wait_ms((pg.restore_text(r["started"]) for r in records), now_ms, limit_s) / 1000


async def graph_bytes_held(org: str, namespace: str) -> HeldBytes:
    """The graph bytes the builds recorded for every index a search may load (ready, or
    ready once and catching up, of a namespace whose graph is asked for): of the
    deployment, of `org` and of its `namespace`."""
    row = await pg.fetchrow(GRAPH_BYTES_HELD, org, namespace)
    return HeldBytes(int(row["deployment"]), int(row["org_bytes"]), int(row["namespace_bytes"]))


async def read_slots(
    slots: Sequence[str],
    *,
    org: str | None = None,
    namespace: str | None = None,
    sample: str = "",
) -> tuple[list[dict[str, Any]], int]:
    """Raw rows of these slots, of the deployment, of one org or of one of its
    namespaces, in no order, and Postgres's clock. A list a detail holds under `sample`
    comes back cut to its first element, so a read of many rows says whether it is
    empty without reading it."""
    if org is None:
        if namespace is not None:
            raise ValueError("a namespace is read within its org")
        return _raw(await pg.fetch(SLOT_ROWS, list(slots), sample))
    if pg.unstorable(org) or (namespace is not None and pg.unstorable(namespace)):
        return [], 0
    if namespace is None:
        return _raw(await pg.fetch(ORG_SLOT_ROWS, list(slots), sample, org))
    return _raw(await pg.fetch(NAMESPACE_SLOT_ROWS, list(slots), sample, org, namespace))


async def slot_ages(slots: Sequence[str]) -> tuple[list[dict[str, Any]], int]:
    """The rows of these slots across the deployment as `read_slots` gives them but with
    no detail, in no order, and Postgres's clock."""
    records = await pg.fetch(SLOT_AGES, list(slots))
    rows = [
        {
            "org": r["org"],
            "namespace": r["namespace"],
            "slot": r["slot"],
            "value": r["value"],
            "written_ms": int(r["written_ms"]),
        }
        for r in records
    ]
    return rows, int(records[0]["now_ms"]) if records else 0


async def models_holding(slot: str, value: str) -> list[dict[str, Any]]:
    """The org, namespace and detail's `model` of every `slot` row of the deployment
    that holds `value`."""
    return [dict(r) for r in await pg.fetch(MODELS_HOLDING, slot, value)]


async def write_method(org: str, namespace: str, value: str, *, actor: str) -> None:
    """The namespace's `method` row."""
    if pg.unstorable(org) or pg.unstorable(namespace):
        return
    await pg.execute_in_transaction(WRITE_METHOD, org, namespace, value, _actor(actor))


async def write_unset_methods(
    org: str, namespaces: Sequence[str], value: str, *, detail: str, actor: str
) -> None:
    """A `method` row saying `value` with `detail` for each of `namespaces` that holds
    none; a name Postgres cannot store is left out."""
    names = [n for n in set(namespaces) if not pg.unstorable(n)]
    if not names or pg.unstorable(org):
        return
    await pg.execute(WRITE_UNSET_METHODS, org, names, value, encoded(detail), _actor(actor))


async def write_purge(org: str, namespace: str, *, actor: str) -> None:
    """The namespace's `purge` row: a request that the next audit builds the index again."""
    if pg.unstorable(org) or pg.unstorable(namespace):
        return
    await pg.execute(WRITE_PURGE, org, namespace, _actor(actor))


async def write_purge_due(
    org: str, namespace: str, *, window_s: int, due_by: datetime | None, actor: str
) -> None:
    """The namespace's `purge_due` row, whose `due_at` is `window_s` from now, or `due_by`
    (naive UTC, as a ClickHouse time reads, or aware) or the held row's `due_at` still to
    come when that is sooner."""
    if pg.unstorable(org) or pg.unstorable(namespace):
        return
    due = as_aware_utc(due_by)
    await pg.execute(WRITE_PURGE_DUE, org, namespace, window_s, due, _actor(actor))


async def write_reset(org: str, namespaces: Sequence[str], *, detail: str, actor: str) -> None:
    """One `reset` row for each namespace, unless the one it holds is an erasure's
    with its drop still to come and this one carries no `drop`."""
    names = [n for n in set(namespaces) if not pg.unstorable(n)]
    if not names or pg.unstorable(org):
        return
    await pg.execute(WRITE_RESET, org, names, encoded(detail), _actor(actor))


async def write_reset_every_index(*, detail: str, actor: str) -> None:
    """One `reset` row for every namespace of the deployment whose method is `hnsw`,
    under the same condition."""
    await pg.execute(WRITE_RESET_EVERY_INDEX, encoded(detail), _actor(actor))


async def write_restore_reset(*, detail: str, actor: str) -> None:
    """One `reset` row for every namespace of the deployment whose method is `hnsw` or
    `ivf`, over an erasure's pending drop too."""
    await pg.execute(WRITE_RESTORE_RESET, encoded(detail), _actor(actor))


async def _write_layered(
    statement: str,
    org: str,
    namespace: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str],
    stamp: Sequence[str],
    actor: str,
) -> None:
    if pg.unstorable(org) or pg.unstorable(namespace):
        return
    await pg.execute(
        statement, org, namespace, value, encoded(detail), list(keep), list(stamp), _actor(actor)
    )


async def write_build(
    org: str,
    namespace: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
) -> None:
    """The namespace's `build` row: `detail`, over the times of the held row named in
    `keep`, with Postgres's clock under each key of `stamp`."""
    await _write_layered(
        WRITE_BUILD, org, namespace, value, detail=detail, keep=keep, stamp=stamp, actor=actor
    )


@functools.cache
def _write_slot_sql(slot: str) -> str:
    return _layered(writable_slot(slot))


async def write_slot(
    org: str,
    namespace: str,
    slot: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
) -> None:
    """The namespace's `slot` row, in the layers of `write_build`; a slot of the index's
    own (`vi.SLOTS`) has its own writer."""
    statement = _write_slot_sql(slot)
    if pg.unstorable(org) or pg.unstorable(namespace):
        return
    await pg.execute(
        statement, org, namespace, value, encoded(detail), list(keep), list(stamp), _actor(actor)
    )


async def write_terms(
    org: str,
    namespace: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
) -> None:
    """The namespace's `terms` row, in the same layers."""
    await _write_layered(
        WRITE_TERMS, org, namespace, value, detail=detail, keep=keep, stamp=stamp, actor=actor
    )


async def write_terms_reset(org: str, namespace: str, *, actor: str) -> None:
    """The namespace's `terms_reset` row: a request to write its postings again."""
    await _write_layered(
        WRITE_TERMS_RESET, org, namespace, "", detail="{}", keep=(), stamp=(), actor=actor
    )


async def delete_build_row(org: str, namespace: str) -> None:
    """The namespace's `build` row, which a build wrote after an erasure deleted the
    namespace's state."""
    if pg.unstorable(org) or pg.unstorable(namespace):
        return
    await pg.execute(DELETE_BUILD, org, namespace)


# --- The boot copy of the ClickHouse table ---

# A page's rows, each version exactly the millisecond ClickHouse held, each with its
# vector class. A row a stopped walk committed before is not inserted twice.
COPY_ROWS = (
    "INSERT INTO loom.chunk_vector_state AS t "
    "(org, namespace, slot, value, detail, actor, written_at, vector_class) "
    "SELECT org, namespace, slot, value, detail::jsonb, actor, "
    "'epoch'::timestamptz + written_ms * interval '1 millisecond', vector_class "
    "FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[], "
    "$7::bigint[], $8::text[]) "
    "AS r(org, namespace, slot, value, detail, actor, written_ms, vector_class) "
    "ON CONFLICT (org, namespace, slot) DO NOTHING"
)
# The class of a row that names none: every row a build without the column wrote.
_DEFAULT_CLASS = "documents"


def copied_row(row: dict[str, Any]) -> tuple[str, str, str, str, str, str, int, str] | None:
    """A ClickHouse row as the copy writes it, or None for one whose org, namespace or
    slot Postgres cannot store. A detail is kept exactly (`encoded`); one that is not a
    JSON object, or has a key Postgres cannot store, becomes `{}`, which reads as a bad
    detail does. A value or an actor Postgres cannot store becomes '', and a vector class
    that is empty or cannot be stored the documents class."""
    org, namespace, slot = str(row["org"]), str(row["namespace"]), str(row["slot"])
    if pg.unstorable(org) or pg.unstorable(namespace) or pg.unstorable(slot):
        return None
    try:
        detail = json.dumps(encoded(str(row["detail"] or "{}")))
    except ValueError:
        detail = "{}"
    value = str(row["value"])
    cls = str(row["vector_class"] or "")
    return (
        org,
        namespace,
        slot,
        "" if pg.unstorable(value) else value,
        detail,
        _actor(str(row["actor"])),
        int(row["written_ms"]),
        _DEFAULT_CLASS if not cls or pg.unstorable(cls) else cls,
    )


async def copy_rows(conn: Any, rows: Sequence[tuple[Any, ...]]) -> int:
    """Insert `copied_row`'s rows in the caller's transaction; the rows new."""
    if not rows:
        return 0
    status = await conn.execute(COPY_ROWS, *(list(col) for col in zip(*rows, strict=True)))
    return int(str(status).split()[-1])
