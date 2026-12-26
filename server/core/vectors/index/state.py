"""Every statement on an index's state table, and the state of an org's indexes, one
statement per org, cached. Each function takes the plane's `IndexSpec`.

Every state row is written by an `INSERT ... SELECT` that names its version: the later
of `now64(3)`, the clock of the replica that runs the statement, and one millisecond
after the slot's newest row, which the statement reads with sequential consistency. A
slot's rows therefore order as they were written, whichever replica wrote each, and the
statement's block differs from the last one's. The order holds where that read sees
every acknowledged insert: on a self-hosted replicated cluster it can miss a row another
replica wrote, and `loom doctor`'s `replica_consistency` line warns. A row left to the
column's default is dropped as a duplicate when the same fact is written twice (the
table deduplicates identical inserted blocks), and a second reset must land.

A write asks which of its namespaces take an index row, on every batch, so the answer
is the org's state rows read once and kept `STATE_CACHE_SECONDS`, with the set of
namespaces whose index takes rows computed at that read: those whose graph is asked for
(`domain.asks_graph`: a `method` row that says `hnsw`, or a graph's build with no
override), and those whose `build` row keeps a graph serving, as a move to another
method does until its check passes (`domain.graphs_of`). An org that has such a
namespace also keeps the width the table's index is declared for: only vectors of that
width get an index row. Fail closed: an org whose state cannot be read has no index,
so a writer writes no index row. The state is rows in ClickHouse; a process that loses
its cache reads them again.

Two processes whose caches differ in age disagree for at most one cache period about a
namespace whose method changed. A row written inside that period plus a write's time
limit can lack its index row, so an index is whole only once the rows of that window
have been copied into it; an index row written after the method was turned off is
dropped with the partition.

A search asks more of an org that has such a namespace: each namespace's state with
its ages by ClickHouse's clock, and the age of the newest beat of a process below the
state table's migration, and of one below `DEFAULT_GRAPH_MIGRATION` too, which writes no
index row of a graph asked for with no `hnsw` method row (`verified_states`), kept as
long. The beats are the deployment's, so one read of them serves every org. Fail closed
here too: a search that cannot read them reads no index.

`request_reset`, `request_reset_every_index` and `request_restore_reset` are the writers
of the `reset` slot, `request_purge` of the `purge` slot and `request_purge_within` of the
`purge_due` slot.

With the vector index memory budget at 0 every index is turned off for the deployment:
every org reads as having no indexed namespace (`budget.switched_off`), and no state
statement is sent for a write or a search.

Under the Postgres authority the state of a spec that says `state_in_postgres` (the
document index's) is Postgres's alone: each function here sends `pg_state`'s statement
in place of ClickHouse's, and Postgres decides each write under the held row's lock, so
the order above holds on every cluster shape. An org's state read there holds each row's
namespace, slot and value alone, which is all its callers read. The memory index's state
stays in ClickHouse in both modes.
"""

from __future__ import annotations

import functools
import json
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from server.core import instances, naming, pg
from server.core.ch import decision_reads, own_write_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.error_summary import error_summary
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client
from server.core.schema import vector_index_ddl
from server.core.vectors.index import pg_state
from server.core.vectors.index.budget import switched_off
from server.core.vectors.index.domain import (
    BUILD,
    BUILD_TIMES,
    DEFAULT,
    DEFAULT_GRAPH_MIGRATION,
    DROP_PENDING,
    FILL_STARTED_AT,
    FILL_TIME_LIMIT_SECONDS,
    GRAPH,
    GRAPH_BUILDS,
    GRAPH_BYTES,
    HNSW,
    METHOD,
    MOVE_HOLDING,
    PURGE,
    PURGE_DUE,
    PURGE_WINDOW_SECONDS,
    READY,
    READY_AT,
    RESET,
    RESET_ERASURE,
    RESET_RESTORE,
    SERVING,
    STATE_CACHE_SECONDS,
    HeldBytes,
    IndexSpec,
    IndexState,
    Move,
    build_targets,
    by_upgrade,
    detail_of,
    discovery_lists,
    graphs_of,
    index_state,
    keeps_old_graph,
    row_move,
    slot_value,
    writable_slot,
)

log = logging.getLogger(__name__)

# The statement's read of the slot's newest row sees a row another replica wrote.
STATE_WRITE_SETTINGS: dict[str, Any] = {"select_sequential_consistency": 1}

_STATE_COLUMNS = "(org, namespace, slot, value, detail, actor, written_at)"
# An erasure's reset whose partition drop is still to come, by its `detail`.
_PENDING_DETAIL = (
    f"JSONExtractString(detail, 'reason') = '{RESET_ERASURE}' "
    f"AND JSONExtractString(detail, 'drop') = '{DROP_PENDING}'"
)
# A reset whose newest row is an erasure's with its partition drop to come.
_DROP_PENDING = f"slot = '{RESET}' AND {_PENDING_DETAIL}"
# A `build` row, not `ready`, of a build that keeps the graph it replaces serving
# (`domain.keeps_old_graph`): its graph's figures are under `GRAPH`.
_KEEPS_OLD_GRAPH = (
    f"(value != '{READY}' AND JSONExtractString(detail, '{SERVING}') = '{HNSW}' "
    f"AND JSONType(detail, '{GRAPH}') = 'Object')"
)
# A `build` row of a graph's build (`domain.builds_graph`).
_GRAPH_BUILD_VALUES = ", ".join(f"'{v}'" for v in sorted(GRAPH_BUILDS))
_GRAPH_BUILD = (
    f"(value IN ({_GRAPH_BUILD_VALUES}) AND JSONExtractString(detail, 'method') = '{HNSW}')"
)
# The close of a purge window opened now.
_WINDOW_END = "now64(3, 'UTC') + toIntervalSecond({window:UInt32})"
# A reset's version, never older than the slot's newest row: `newest` is that row's
# time, and the epoch for a namespace that holds no reset. A reset run on a replica
# whose clock is behind the one that wrote the row before it still replaces that row.
NEXT_VERSION = "greatest(now64(3), newest + toIntervalMillisecond(1))"


def age_ms_sql(key: str) -> str:
    """Milliseconds since the time a row's `detail` holds under `key`, on ClickHouse's
    clock."""
    return (
        "dateDiff('millisecond', parseDateTime64BestEffortOrNull("
        f"JSONExtractString(detail, '{key}'), 3, 'UTC'), now64(3, 'UTC'))"
    )


def asked_sql(t: str, build: str = BUILD) -> str:
    """The org and namespace of every namespace of the state table `t` whose graph is
    asked for (`domain.asks_graph`): a `method` row that says `hnsw`, or no override, a
    reset and a graph's build in the slot `build` names (`IndexSpec.slot`)."""
    return (
        f"SELECT org, namespace FROM {t} FINAL "
        f"WHERE slot IN ('{METHOD}', '{RESET}', '{build}') GROUP BY org, namespace "
        f"HAVING countIf(slot = '{METHOD}' AND value = '{HNSW}') > 0 "
        f"OR (countIf(slot = '{METHOD}' AND value NOT IN ('', '{DEFAULT}')) = 0 "
        f"AND countIf(slot = '{RESET}') > 0 AND countIf(slot = '{build}' AND {_GRAPH_BUILD}) > 0)"
    )


def write_layered_sql(t: str, slot: str) -> str:
    """The namespace's `slot` row in the state table `t`, newer than the one it holds.
    Its `detail` is three layers, the later over the earlier: the times named in `keep`
    as the row it replaces holds them, the writer's `detail`, and ClickHouse's own clock
    under each key of `stamp`. So the start of a fill statement is the time of the
    replica that runs the insert, and no writer loses a time another writer stamped: the
    statement reads the held row itself, with sequential consistency."""
    return (
        f"INSERT INTO {t} {_STATE_COLUMNS} "
        f"SELECT {{org:String}}, {{ns:String}}, '{slot}', {{value:String}}, "
        "JSONMergePatch(toJSONString(mapFilter((k, v) -> v != '', mapFromArrays("
        "{keep:Array(String)}, arrayMap(k -> JSONExtractString(held, k), "
        "{keep:Array(String)})))), "
        "{detail:String}, toJSONString(mapFromArrays({stamp:Array(String)}, "
        "arrayMap(k -> toString(now64(3, 'UTC')), {stamp:Array(String)})))), "
        f"{{actor:String}}, {NEXT_VERSION} "
        "FROM (SELECT max(written_at) AS newest, argMax(detail, written_at) AS held "
        f"FROM {t} FINAL "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND slot = '{slot}')"
    )


def read_slots_sql(t: str, *, detail: bool = True) -> str:
    """The rows of the bound slots of the state table `t` (`<of>` stands for a narrower
    scope), with their age on ClickHouse's clock; without their detail for
    `detail=False`."""
    return (
        f"SELECT org, namespace, slot, value, {'detail, ' if detail else ''}"
        "dateDiff('millisecond', written_at, now64(3)) AS age_ms "
        f"FROM {t} FINAL WHERE slot IN {{slots:Array(String)}}<of>"
    )


def models_holding_sql(t: str) -> str:
    """The org, namespace and detail's `model` of every row of the bound slot of the
    state table `t` that holds the bound value."""
    return (
        "SELECT org, namespace, JSONExtractString(detail, 'model') AS model "
        f"FROM {t} FINAL WHERE slot = {{slot:String}} AND value = {{value:String}}"
    )


@functools.cache
def _write_slot_sql(t: str, slot: str) -> str:
    return write_layered_sql(t, writable_slot(slot))


def fill_wait_sql(table: str, *, slot: str, limit_s: int) -> str:
    """What is left of `limit_s` since the newest fill start the `slot` rows of an org
    hold under `FILL_STARTED_AT`, in milliseconds, on ClickHouse's clock; `<of>` stands
    for a narrower scope. A row with no fill start waits nothing, and a fill start that
    cannot be read waits the whole limit."""
    limit_ms = limit_s * 1000
    return (
        "WITH parseDateTime64BestEffortOrNull("
        f"JSONExtractString(detail, '{FILL_STARTED_AT}'), 3, 'UTC') AS started "
        f"SELECT max(multiIf(NOT JSONHas(detail, '{FILL_STARTED_AT}'), 0, "
        f"started IS NULL, {limit_ms}, least({limit_ms}, greatest(0, {limit_ms} - "
        "dateDiff('millisecond', assumeNotNull(started), now64(3, 'UTC')))))) AS wait_ms "
        f"FROM {table} FINAL WHERE org = {{org:String}}<of> AND slot = '{slot}'"
    )


class StateSql(NamedTuple):
    """The statements on one state table."""

    # The newest row of every slot of the org's namespaces: at most three per namespace
    # whose method was ever set. Each with its detail's `model` and `total`, which a
    # search reads of a coded copy (`slot_vectors`).
    state: str
    # The namespace's `method` row, newer than the one it holds. Its writer writes a
    # `reset` of the namespace before a row that says `hnsw`.
    write_method: str
    # One `method` row for each listed namespace of the org that holds none, with the
    # bound value and detail.
    write_unset_methods: str
    # One row for each namespace. Only an erasure's own request (it carries `drop`) is
    # written over a drop that is still to come: that erasure writes a later reset, and
    # its resume finds the namespace by the row left here.
    write_reset: str
    # Every namespace of the deployment whose graph is asked for (`asked_sql`): an
    # embedding rebuild replaces every index at once. Not over a drop that is still to
    # come, as above.
    write_reset_every_index: str
    # The namespaces of the org whose newest reset is an erasure's with its drop to come.
    pending_drops: str
    # What is left of a fill statement's time limit since the newest fill start a
    # `build` row of these namespaces recorded, in milliseconds, on ClickHouse's clock.
    # A fill start that cannot be read waits the whole limit.
    fill_wait: str
    # The same over every namespace of the org: a fill statement of a namespace that
    # holds no row of an erased user yet may have read that user's rows.
    fill_wait_org: str
    # One row per namespace that holds a state row: the newest row of each slot, and
    # every age the build decides on, computed from ClickHouse's own clock. Of every
    # namespace of the deployment (the build is one worker for every org), of one, and
    # of every namespace of one org (what a search reads before it trusts an index).
    build_states: str
    build_state: str
    org_build_states: str
    # The graph bytes the builds recorded for the indexes a search may load (of a
    # namespace whose graph is asked for, ready, or ready once and catching up, and the
    # graph a build or a move to another method keeps serving), summed
    # over the deployment, over the org `{org}` and over its namespace `{ns}`: a caller
    # that weighs the memory budget reads three sums and no namespace's row.
    graph_bytes_held: str
    # A `build` row, in the layers of `write_layered_sql`.
    write_build: str
    # A `purge` row of the namespace, newer than the one it holds: the slot has one row
    # a namespace, so the request is the newest one.
    write_purge: str
    # A `purge_due` row of the namespace, newer than the one it holds, whose `detail`
    # holds `due_at`: the window's length from now, or `due_by` or the held row's
    # `due_at` still to come when sooner, on ClickHouse's clock, so a writer that read
    # the state before another wrote a sooner close never pushes that window later.
    write_purge_due: str


@functools.cache
def sql(spec: IndexSpec) -> StateSql:
    """The statements on the spec's state table."""
    t = spec.state_table
    build, purge, purge_due = spec.slot(BUILD), spec.slot(PURGE), spec.slot(PURGE_DUE)
    fill_wait = fill_wait_sql(t, slot=build, limit_s=FILL_TIME_LIMIT_SECONDS)
    build_state = (
        "SELECT org, namespace, "
        f"anyIf(value, slot = '{METHOD}') AS method, "
        f"anyIf(age_ms, slot = '{METHOD}') AS method_age_ms, "
        f"anyIf(toUnixTimestamp64Milli(written_at), slot = '{RESET}') AS reset, "
        f"anyIf({_PENDING_DETAIL}, slot = '{RESET}') AS reset_pending, "
        f"anyIf(value, slot = '{build}') AS build, "
        f"anyIf(detail, slot = '{build}') AS build_detail, "
        f"anyIf(age_ms, slot = '{build}') AS build_age_ms, "
        f"anyIf(written_at, slot = '{build}') AS build_written_at, "
        f"anyIf(JSONExtractString(detail, 'reason'), slot = '{RESET}') AS reset_reason, "
        f"if(countIf(slot = '{purge}') > 0, anyIf(age_ms, slot = '{purge}'), NULL) "
        "AS purge_age_ms, "
        f"if(countIf(slot = '{purge_due}') > 0, anyIf(age_ms, slot = '{purge_due}'), NULL) "
        "AS purge_due_age_ms, "
        f"anyIf({age_ms_sql('due_at')}, slot = '{purge_due}') AS purge_due_past_ms, "
        + ", ".join(
            f"anyIf({age_ms_sql(key)}, slot = '{build}') AS {key}_age_ms" for key in BUILD_TIMES
        )
        + " FROM (SELECT org, namespace, slot, value, detail, written_at, "
        "dateDiff('millisecond', written_at, now64(3)) AS age_ms "
        f"FROM {t} FINAL<where>) GROUP BY org, namespace ORDER BY org, namespace"
    )
    newest = (
        f"FROM (SELECT max(written_at) AS newest FROM {t} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND slot = '<slot>')"
    )
    return StateSql(
        state=(
            "SELECT namespace, slot, value, detail, JSONExtractString(detail, 'model') AS model, "
            f"JSONExtractUInt(detail, 'total') AS total, written_at FROM {t} FINAL "
            "WHERE org = {org:String}"
        ),
        write_method=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, {{ns:String}}, '{METHOD}', {{value:String}}, '{{}}', "
            f"{{actor:String}}, {NEXT_VERSION} "
            f"FROM (SELECT max(written_at) AS newest FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND slot = '{METHOD}')"
        ),
        write_unset_methods=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, ns, '{METHOD}', {{value:String}}, {{detail:String}}, "
            "{actor:String}, now64(3) FROM (SELECT arrayJoin({ns:Array(String)}) AS ns) "
            f"WHERE ns NOT IN (SELECT namespace FROM {t} FINAL WHERE org = {{org:String}} "
            f"AND namespace IN {{ns:Array(String)}} AND slot = '{METHOD}')"
        ),
        write_reset=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, ns, '{RESET}', '', {{detail:String}}, {{actor:String}}, "
            f"{NEXT_VERSION} "
            "FROM (SELECT arrayJoin({ns:Array(String)}) AS ns) AS asked LEFT JOIN ("
            f"SELECT namespace, written_at AS newest, {_PENDING_DETAIL} AS pending "
            f"FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}} AND slot = '{RESET}'"
            ") AS held ON held.namespace = asked.ns "
            "WHERE JSONHas({detail:String}, 'drop') OR NOT pending"
        ),
        write_reset_every_index=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT indexed.org, indexed.namespace, '{RESET}', '', {{detail:String}}, "
            f"{{actor:String}}, {NEXT_VERSION} "
            f"FROM ({asked_sql(t, build)}) AS indexed LEFT JOIN ("
            f"SELECT org, namespace, written_at AS newest, {_PENDING_DETAIL} AS pending "
            f"FROM {t} FINAL WHERE slot = '{RESET}'"
            ") AS held ON held.org = indexed.org AND held.namespace = indexed.namespace "
            "WHERE NOT pending"
        ),
        pending_drops=(
            f"SELECT namespace FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND {_DROP_PENDING} ORDER BY namespace"
        ),
        fill_wait=fill_wait.replace("<of>", " AND namespace IN {ns:Array(String)}"),
        fill_wait_org=fill_wait.replace("<of>", ""),
        build_states=build_state.replace("<where>", ""),
        build_state=build_state.replace(
            "<where>", " WHERE org = {org:String} AND namespace = {ns:String}"
        ),
        org_build_states=build_state.replace("<where>", " WHERE org = {org:String}"),
        graph_bytes_held=(
            "SELECT sum(bytes) AS deployment, sumIf(bytes, org = {org:String}) AS org_bytes, "
            "sumIf(bytes, org = {org:String} AND namespace = {ns:String}) AS namespace_bytes "
            f"FROM (SELECT org, namespace, if({_KEEPS_OLD_GRAPH}, "
            f"JSONExtractUInt(detail, '{GRAPH}', '{GRAPH_BYTES}'), "
            f"JSONExtractUInt(detail, '{GRAPH_BYTES}')) AS bytes "
            f"FROM {t} FINAL "
            f"WHERE slot = '{build}' AND (value = '{READY}' OR JSONHas(detail, '{READY_AT}') "
            f"OR {_KEEPS_OLD_GRAPH}) "
            f"AND ({_KEEPS_OLD_GRAPH} OR (org, namespace) IN ({asked_sql(t, build)})))"
        ),
        write_build=write_layered_sql(t, build),
        write_purge=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, {{ns:String}}, '{purge}', '', {{detail:String}}, "
            f"{{actor:String}}, {NEXT_VERSION} " + newest.replace("<slot>", purge)
        ),
        write_purge_due=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, {{ns:String}}, '{purge_due}', '', "
            f"toJSONString(map('due_at', toString(least({_WINDOW_END}, "
            f"ifNull({{due_by:Nullable(DateTime64(3, 'UTC'))}}, {_WINDOW_END}), "
            f"if(held_due > now64(3, 'UTC'), assumeNotNull(held_due), {_WINDOW_END}))))), "
            f"{{actor:String}}, {NEXT_VERSION} "
            "FROM (SELECT max(written_at) AS newest, parseDateTime64BestEffortOrNull("
            "JSONExtractString(argMax(detail, written_at), 'due_at'), 3, 'UTC') AS held_due "
            f"FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND slot = '{purge_due}')"
        ),
    )


def in_postgres(spec: IndexSpec) -> bool:
    """Whether the spec's state is Postgres's: the document index's under the Postgres
    authority. Decided in the process, before any statement."""
    return spec.state_in_postgres and pg.enabled()


# --- The statements ---


async def read_state(
    spec: IndexSpec, org: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The newest row of every slot of the org's namespaces, each with the `model` and
    `total` of its detail; from Postgres, each one's namespace, slot, value, the `reason`,
    `model` and `total` of its detail, whether it serves a graph beside a build
    (`keeps_old_graph`), the `target` and `serving` of a move (`row_move`), whether it is
    a graph's build (`graph_build`) and the discovery's `waiting` and `over_budget`
    lists."""
    if in_postgres(spec):
        return await pg_state.read_state(org)
    return await (ch or _default_client()).query_all(sql(spec).state, params={"org": org})


async def declared_width(spec: IndexSpec, *, ch: _CHClient | None = None) -> int:
    """The vector width the index of the spec's index table is declared for; 0 when the
    table holds no such index."""
    row = await (ch or _default_client()).query_one(
        vector_index_ddl.DECLARED,
        {"table": spec.index_name, "name": vector_index_ddl.INDEX_NAME},
    )
    return vector_index_ddl.declared_width(str(row["type_full"])) if row else 0


async def write_reset(
    spec: IndexSpec,
    org: str,
    namespaces: Sequence[str],
    *,
    detail: str,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """One `reset` row for each namespace, newer than the reset the namespace holds."""
    if not namespaces:
        return
    if in_postgres(spec):
        await pg_state.write_reset(org, namespaces, detail=detail, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_reset,
        params={"org": org, "ns": list(namespaces), "detail": detail, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def write_reset_every_index(
    spec: IndexSpec, *, detail: str, actor: str, ch: _CHClient | None = None
) -> None:
    """One `reset` row for every namespace of the deployment whose graph is asked for
    (`asked_sql`)."""
    if in_postgres(spec):
        await pg_state.write_reset_every_index(detail=detail, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_reset_every_index,
        params={"detail": detail, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def read_pending_drops(
    spec: IndexSpec, org: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The org's namespaces whose newest reset is an erasure's with its drop to come."""
    if in_postgres(spec):
        return await pg_state.pending_drops(org)
    rows = await (ch or _default_client()).query_all(sql(spec).pending_drops, params={"org": org})
    return [str(r["namespace"]) for r in rows]


async def read_fill_wait(
    spec: IndexSpec, org: str, namespaces: Sequence[str] | None, *, ch: _CHClient | None = None
) -> float:
    """How long until no fill statement of these namespaces' builds can still commit,
    or of every namespace of the org for None; 0.0 with no `build` row or none that
    filled inside the limit."""
    if in_postgres(spec):
        return await pg_state.fill_wait_seconds(
            org, namespaces, slot=spec.slot(BUILD), limit_s=FILL_TIME_LIMIT_SECONDS
        )
    client = ch or _default_client()
    if namespaces is None:
        row = await client.query_one(sql(spec).fill_wait_org, params={"org": org})
    elif namespaces:
        row = await client.query_one(
            sql(spec).fill_wait, params={"org": org, "ns": list(namespaces)}
        )
    else:
        return 0.0
    return int((row or {}).get("wait_ms") or 0) / 1000


async def build_states(spec: IndexSpec, *, ch: _CHClient | None = None) -> list[IndexState]:
    """What the state table holds for every namespace of the deployment. Postgres
    gives no state for a namespace that holds only postings rows, where ClickHouse gives
    one with every slot empty: nothing acts on such a state."""
    if in_postgres(spec):
        return await pg_state.build_states()
    rows = await (ch or _default_client()).query_all(sql(spec).build_states)
    return [index_state(row) for row in rows]


async def build_state(
    spec: IndexSpec, org: str, namespace: str, *, ch: _CHClient | None = None
) -> IndexState:
    """What the state table holds for one namespace now; every slot empty when it
    holds no row of it."""
    if in_postgres(spec):
        return await pg_state.build_state(org, namespace)
    rows = await (ch or _default_client()).query_all(
        sql(spec).build_state, params={"org": org, "ns": namespace}
    )
    return index_state(rows[0] if rows else {"org": org, "namespace": namespace})


async def org_build_states(
    spec: IndexSpec, org: str, *, ch: _CHClient | None = None
) -> list[IndexState]:
    """What the state table holds for every namespace of the org."""
    if in_postgres(spec):
        return await pg_state.org_build_states(org)
    rows = await (ch or _default_client()).query_all(
        sql(spec).org_build_states, params={"org": org}
    )
    return [index_state(row) for row in rows]


async def graph_bytes_held(
    spec: IndexSpec, org: str, namespace: str, *, ch: _CHClient | None = None
) -> HeldBytes:
    """The graph bytes the builds recorded for the spec's indexes that a search may
    load (of a namespace whose graph is asked for, ready, or ready once and catching up,
    and the graph a build or a move to another method keeps serving):
    of the deployment, whose graphs of every org share ClickHouse's index cache, of
    `org`, and of its `namespace`."""
    if in_postgres(spec):
        return await pg_state.graph_bytes_held(org, namespace)
    row = (
        await (ch or _default_client()).query_one(
            sql(spec).graph_bytes_held, {"org": org, "ns": namespace}
        )
        or {}
    )
    return HeldBytes(
        int(row.get("deployment") or 0),
        int(row.get("org_bytes") or 0),
        int(row.get("namespace_bytes") or 0),
    )


async def write_build(
    spec: IndexSpec,
    org: str,
    namespace: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """The namespace's `build` row, newer than the one it holds: `detail`, over the
    times of the held row named in `keep`, with ClickHouse's clock under each key of
    `stamp`. A derived shadow keeps no index state (`_refuse_shadow`)."""
    _refuse_shadow(namespace)
    if in_postgres(spec):
        await pg_state.write_build(
            org, namespace, value, detail=detail, keep=keep, stamp=stamp, actor=actor
        )
        return
    await (ch or _default_client()).execute(
        sql(spec).write_build,
        params={
            "org": org,
            "ns": namespace,
            "value": value,
            "detail": detail,
            "keep": list(keep),
            "stamp": list(stamp),
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )


async def write_method(
    spec: IndexSpec,
    org: str,
    namespace: str,
    value: str,
    *,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """The namespace's `method` row, newer than the one it holds; none for a derived
    shadow (`_refuse_shadow`)."""
    _refuse_shadow(namespace)
    if in_postgres(spec):
        await pg_state.write_method(org, namespace, value, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_method,
        params={"org": org, "ns": namespace, "value": value, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def write_unset_methods(
    spec: IndexSpec,
    org: str,
    namespaces: Sequence[str],
    value: str,
    *,
    detail: str,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """A `method` row saying `value` with `detail` for each of `namespaces` that holds
    none: a namespace whose method was ever set keeps it, a set that lands first
    included. The statement reads the held rows itself, with sequential consistency. None
    for a derived shadow (`_refuse_shadow`)."""
    for namespace in namespaces:
        _refuse_shadow(namespace)
    if not namespaces:
        return
    if in_postgres(spec):
        await pg_state.write_unset_methods(org, namespaces, value, detail=detail, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_unset_methods,
        params={
            "org": org,
            "ns": list(namespaces),
            "value": value,
            "detail": detail,
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )


async def read_slots(
    spec: IndexSpec,
    slots: Sequence[str],
    *,
    org: str | None = None,
    namespace: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows of `slots`, of the deployment, of one org or of one of its namespaces,
    read now: each one's org, namespace, slot, value, detail (a dict) and age in
    milliseconds on the store's clock."""
    if in_postgres(spec):
        held, now_ms = await pg_state.read_slots(slots, org=org, namespace=namespace)
        return [
            {**r, "detail": detail_of(r["detail"]) or {}, "age_ms": now_ms - int(r["written_ms"])}
            for r in held
        ]
    read = read_slots_sql(spec.state_table)
    params: dict[str, Any] = {"slots": list(slots)}
    of = ""
    if org is not None:
        of, params["org"] = " AND org = {org:String}", org
    if namespace is not None:
        of, params["ns"] = of + " AND namespace = {ns:String}", namespace
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(read.replace("<of>", of), params=params)
    return [{**r, "detail": detail_of(r["detail"]) or {}, "age_ms": int(r["age_ms"])} for r in rows]


async def models_holding(
    spec: IndexSpec, slot: str, value: str, *, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """The org, namespace and detail's `model` ('' with none) of every `slot` row of the
    deployment that holds `value`, read now: rows in one state, with nothing else of
    their detail."""
    if in_postgres(spec):
        rows = await pg_state.models_holding(slot, value)
    else:
        with own_write_reads():
            rows = await (ch or _default_client()).query_all(
                models_holding_sql(spec.state_table), params={"slot": slot, "value": value}
            )
    return [(str(r["org"]), str(r["namespace"]), str(r["model"] or "")) for r in rows]


async def slot_ages(
    spec: IndexSpec, slots: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The rows of `slots` across the deployment, read now, as `read_slots` reads them
    but with no detail: each one's org, namespace, slot, value and age in milliseconds
    on the store's clock, for a caller that asks only when each was written."""
    if in_postgres(spec):
        held, now_ms = await pg_state.slot_ages(slots)
        return [{**r, "age_ms": now_ms - int(r["written_ms"])} for r in held]
    read = read_slots_sql(spec.state_table, detail=False).replace("<of>", "")
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(read, params={"slots": list(slots)})
    return [{**r, "age_ms": int(r["age_ms"])} for r in rows]


async def write_slot(
    spec: IndexSpec,
    org: str,
    namespace: str,
    slot: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """The namespace's `slot` row, newer than the one it holds, in the layers of
    `write_build`: an `ivf` build's `generation`, `copy` and `table` rows. A slot of
    the index's own (`vi.SLOTS`) has its own writer, and is refused here, and so is a
    derived shadow's row (`_refuse_shadow`) unless the write empties it, keeping and
    stamping nothing, as `clear_slots` does: a build that does not know shadows may have
    written one."""
    if value or detail != "{}" or keep or stamp:
        _refuse_shadow(namespace)
    if in_postgres(spec):
        await pg_state.write_slot(
            org, namespace, slot, value, detail=detail, keep=keep, stamp=stamp, actor=actor
        )
        return
    await (ch or _default_client()).execute(
        _write_slot_sql(spec.state_table, slot),
        params={
            "org": org,
            "ns": namespace,
            "value": value,
            "detail": detail,
            "keep": list(keep),
            "stamp": list(stamp),
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )


async def clear_slots(
    spec: IndexSpec, slots: Sequence[str], *, actor: str, ch: _CHClient | None = None
) -> None:
    """Empty every row of `slots` across the deployment, one newer row each (value ''
    and detail `{}`): each reads as no row."""
    held = await read_slots(spec, slots, ch=ch)
    for row in held:
        if row["value"] or row["detail"]:
            await write_slot(
                spec,
                str(row["org"]),
                str(row["namespace"]),
                str(row["slot"]),
                "",
                detail="{}",
                actor=actor,
                ch=ch,
            )


def _refuse_shadow(namespace: str) -> None:
    """A derived shadow is searched by scan and never indexed, clustered or copied: with no
    state, no index, cluster or copy holds one of its rows, so none mixes into its
    target's."""
    if naming.is_shadow(namespace):
        raise ValueError(f"no index state for a derived shadow: {quoted_name(namespace)}")


# --- The cached state of an org ---


class SlotVectors(NamedTuple):
    """What a state row's detail says of the vectors it covers: their model, and the
    `total` of their rows it records (a coded copy's; 0 for a row that records none)."""

    model: str
    total: int


class SlotValues(dict[tuple[str, str], str]):
    """The value of each `(namespace, slot)` of an org's state as this release reads it
    (`slot_value`), the `(namespace, slot)` of each `build` row whose build keeps the
    graph it replaces serving (`serving_graphs`, `domain.keeps_old_graph`), of each
    `method` row the upgrade wrote (`by_upgrade`, `domain.by_upgrade`), and the move each
    `build` row checks while the method it moves from serves (`moves`,
    `domain.row_move`); the namespaces whose graph is asked for (`graphs`,
    `domain.graphs_of`), and those past the graph minimum the discovery's row lists with
    their back-fill unsettled (`waiting`) or their graph past the memory budget
    (`over_budget`, `domain.discovery_lists`). None parses the detail of another slot's
    row."""

    def __init__(
        self,
        values: Mapping[tuple[str, str], str] | None = None,
        serving_graphs: Iterable[tuple[str, str]] = (),
        by_upgrade: Iterable[tuple[str, str]] = (),
        moves: Mapping[tuple[str, str], Move] | None = None,
        *,
        graphs: Iterable[str] = (),
        waiting: Iterable[str] = (),
        over_budget: Iterable[str] = (),
    ) -> None:
        super().__init__(values or {})
        self.serving_graphs = frozenset(serving_graphs)
        self.by_upgrade = frozenset(by_upgrade)
        self.moves: Mapping[tuple[str, str], Move] = moves or {}
        self.graphs = frozenset(graphs)
        self.waiting = frozenset(waiting)
        self.over_budget = frozenset(over_budget)

    @classmethod
    def of_rows(
        cls,
        rows: Sequence[Mapping[str, Any]],
        build: str = BUILD,
        *,
        graphs: frozenset[str] | None = None,
    ) -> SlotValues:
        """The values of an org's state rows, as `read_state` returns them, of the index
        whose `build` row is the slot `build` names (`IndexSpec.slot`); `graphs` is
        `graphs_of(rows, build).asked` when the caller holds it already."""
        keys = [(str(r.get("namespace") or ""), str(r.get("slot") or "")) for r in rows]
        keyed = list(zip(keys, rows, strict=True))
        moves = {
            key: move
            for key, row in keyed
            if row.get("value") in MOVE_HOLDING and (move := row_move(row)) is not None
        }
        listed = discovery_lists(rows)
        return cls(
            dict(zip(keys, map(slot_value, rows), strict=True)),
            (key for key, row in keyed if keeps_old_graph(row, build)),
            (key for key, row in keyed if by_upgrade(row)),
            moves,
            graphs=graphs_of(rows, build).asked if graphs is None else graphs,
            waiting=listed.waiting,
            over_budget=listed.over_budget,
        )


@dataclass(frozen=True)
class _State:
    """What one read of an org's state holds."""

    rows: list[dict[str, Any]]
    indexed: frozenset[str]  # the namespaces whose index takes rows (`Graphs.indexed`)
    width: int  # the declared index's vector width; 0 with no such namespace or index
    # The namespaces whose graph is asked for (`Graphs.asked`), as the read found them;
    # None has `values` find them in `rows`.
    asked: frozenset[str] | None = None
    build: str = BUILD  # the slot of the index's `build` rows (`IndexSpec.slot`)

    @functools.cached_property
    def values(self) -> SlotValues:
        """The value of each `(namespace, slot)` as this release reads it
        (`SlotValues`), built at the first lookup of this read: a caller on a request's
        path asks for its own namespaces and walks no row of the org."""
        return SlotValues.of_rows(self.rows, self.build, graphs=self.asked)

    @functools.cached_property
    def by_namespace(self) -> dict[str, dict[str, str]]:
        """`values` by namespace, then slot, built at the first lookup of this read: a
        caller that walks one namespace's slots walks no other's."""
        out: dict[str, dict[str, str]] = {}
        for (namespace, slot), value in self.values.items():
            out.setdefault(namespace, {})[slot] = value
        return out

    @functools.cached_property
    def vectors(self) -> dict[tuple[str, str], SlotVectors]:
        """What each `(namespace, slot)` row's detail says of its vectors, where it names
        their model, built at the first lookup of this read: both stores' reads select
        it beside the value."""
        return {
            (str(r.get("namespace") or ""), str(r.get("slot") or "")): SlotVectors(
                str(model), int(r.get("total") or 0)
            )
            for r in self.rows
            if (model := r.get("model"))
        }


class Verified(NamedTuple):
    """What a search reads of an org's indexes, as one read found them."""

    states: dict[str, IndexState]  # by namespace
    # Milliseconds since the newest beat of a process below the migration, and of one
    # below it or `DEFAULT_GRAPH_MIGRATION`, as the read of the fleet before this one
    # found them.
    below_age_ms: int
    default_age_ms: int
    read_at: float  # this process's monotonic clock, before the read began

    def indexed(self, namespace: str) -> bool:
        """Whether the namespace's graph is asked for (`IndexState.asks_graph`)."""
        state = self.states.get(namespace)
        return state is not None and state.asks_graph()

    def below_ms(self, state: IndexState) -> int:
        """The age of the newest beat of a process that writes no index row of the
        namespace's graph (`IndexState.below_ms`)."""
        return state.below_ms(self.below_age_ms, self.default_age_ms)

    def refusal(self, namespace: str, *, model: str, width: int) -> str:
        """Why a search of `model` at `width` may not read the index of a namespace
        whose graph is asked for now, or whose move to another method keeps its graph
        serving; '' when it may (`IndexState.refusal`)."""
        state = self.states[namespace]
        return state.refusal(
            model=model,
            width=width,
            below_age_ms=self.below_ms(state),
            later_ms=int((time.monotonic() - self.read_at) * 1000),
        )


_cache: dict[tuple[IndexSpec, str], tuple[float, _State]] = {}
# How many times this process forgot each org's state. A read begun before a `forget`
# keeps nothing, so it cannot cache rows from before a method set over newer ones.
_forgets: dict[tuple[IndexSpec, str], int] = {}
# The fleet's newest beat below each spec's migration and below it or
# `DEFAULT_GRAPH_MIGRATION` (`instances.Below`), with when this process read them, and
# the state of each org read beside them.
_fleet: dict[IndexSpec, tuple[float, instances.Below]] = {}
_verified: dict[tuple[IndexSpec, str], Verified] = {}


def reset_cache() -> None:
    """Tests only."""
    _cache.clear()
    _forgets.clear()
    _fleet.clear()
    _verified.clear()


def forget(spec: IndexSpec, org: str) -> None:
    """Drop what this process holds of the org's state: the process that changed a
    namespace's method reads the change at its next write and search, every other one
    within the cache period."""
    _forgets[(spec, org)] = _forgets.get((spec, org), 0) + 1
    _cache.pop((spec, org), None)
    _verified.pop((spec, org), None)


async def _read(spec: IndexSpec, org: str, *, fresh: bool) -> _State:
    """One read of the org's state, kept for the cache period unless the process forgot
    the org's state meanwhile; the store's error when it cannot be read."""
    now = time.monotonic()
    forgets = _forgets.get((spec, org))
    # A fresh read is of rows another replica may just have written or deleted.
    with own_write_reads() if fresh else nullcontext():
        rows = await read_state(spec, org)
    build = spec.slot(BUILD)
    graphs = graphs_of(rows, build)
    width = await declared_width(spec) if graphs.indexed else 0
    state = _State(rows, graphs.indexed, width, graphs.asked, build)
    if _forgets.get((spec, org)) == forgets:
        _cache[(spec, org)] = (now + STATE_CACHE_SECONDS, state)
    return state


async def _state(spec: IndexSpec, org: str, *, fresh: bool = False) -> _State | None:
    """The org's state, from the cache unless `fresh`; None when it cannot be read."""
    hit = _cache.get((spec, org))
    if not fresh and hit is not None and hit[0] > time.monotonic():
        return hit[1]
    from server.core.ch import get_client

    if getattr(get_client(), "_client", "absent") is None:
        return None  # no connection yet: as unreadable as a failed read
    try:
        return await _read(spec, org, fresh=fresh)
    except Exception as e:  # noqa: BLE001 — an unreadable state is "no index", never an error
        log.warning(
            "vector index state unreadable for org %s; no index: %s",
            log_value(org),
            error_summary(e),
        )
        return None


async def state_rows(
    spec: IndexSpec, org: str, *, fresh: bool = False
) -> list[dict[str, Any]] | None:
    """The newest row of every slot of `org`'s namespaces; None when they cannot be
    read, which no caller may take for a state that turns an index on. `fresh` reads
    them now, for a caller that acts on a namespace having no index."""
    state = await _state(spec, org, fresh=fresh)
    return None if state is None else state.rows


async def slot_values(spec: IndexSpec, org: str) -> SlotValues | None:
    """The value of each `(namespace, slot)` of `org`'s state, built once for the read
    that is kept; None when the state cannot be read, which no caller may take for a
    state that turns anything on."""
    state = await _state(spec, org)
    return None if state is None else state.values


async def fresh_slot_values(spec: IndexSpec, org: str) -> SlotValues:
    """`slot_values` read now, with sequential consistency, for a caller that writes what
    it read next. A state that cannot be read raises the store's error, so a Postgres
    that did not answer is 503 POSTGRES_UNAVAILABLE."""
    return (await _read(spec, org, fresh=True)).values


async def namespace_slots(spec: IndexSpec, org: str, namespace: str) -> dict[str, str] | None:
    """The value of each slot of one namespace of `org`'s state, from the read
    `slot_values` keeps; None when the state cannot be read."""
    state = await _state(spec, org)
    return None if state is None else state.by_namespace.get(namespace, {})


async def slot_vectors(spec: IndexSpec, org: str) -> dict[tuple[str, str], SlotVectors] | None:
    """What the detail of each `(namespace, slot)` row of `org`'s state says of its
    vectors, where it names their model, from the read `slot_values` keeps; None when
    the state cannot be read."""
    state = await _state(spec, org)
    return None if state is None else state.vectors


async def indexed_namespaces(spec: IndexSpec, org: str) -> frozenset[str]:
    """The namespaces of `org` whose index takes rows: a graph asked for, or a `build`
    row that keeps a graph serving (`domain.graphs_of`); none when the state is
    unreadable or the index is turned off for the deployment."""
    if switched_off():
        return frozenset()
    state = await _state(spec, org)
    return frozenset() if state is None else state.indexed


async def index_targets(spec: IndexSpec, org: str) -> dict[str, tuple[str, int]]:
    """The model and width each namespace of `org` takes index rows of, from its build
    row (`build_targets`); none when the state is unreadable or the index is turned off
    for the deployment, and no statement at all in that last case."""
    if switched_off():
        return {}
    state = await _state(spec, org)
    return {} if state is None else build_targets(state.rows, spec.slot(BUILD))


async def index_width(spec: IndexSpec, org: str) -> int:
    """The vector width an index row of `org` must have: the width the table's index
    is declared for. 0, which no vector has, when the state is unreadable, the table
    holds no index, no namespace of the org has one or the index is turned off for the
    deployment."""
    if switched_off():
        return 0
    state = await _state(spec, org)
    return 0 if state is None else state.width


async def verified_states(spec: IndexSpec, org: str) -> Verified | None:
    """The state of the org's indexes for a search; None when the state or the fleet
    cannot be read, which no caller may take for an index it may read. The fleet's
    beats are the deployment's, below the spec's migration and below it or
    `DEFAULT_GRAPH_MIGRATION`: one read of them serves every org and is kept
    `STATE_CACHE_SECONDS`, and each org's state is read once beside it and dropped with
    it, so no search decides on a state or a beat older than that period. The beats are
    read first and passed as they were read: their age is then the smaller beside a
    row's by the time between the two reads, so that time never makes a row look newer
    than a beat. Each read is timed from before it began, and the state is read with
    sequential consistency: a row written on another replica before the read is in it,
    which is what a drop that waits `SEARCH_HOLD_SECONDS` after such a row relies on."""
    from server.core.ch import get_client

    try:
        now = time.monotonic()
        fleet = _fleet.get(spec)
        if fleet is None or now - fleet[0] >= STATE_CACHE_SECONDS:
            later = max(spec.migration, DEFAULT_GRAPH_MIGRATION)
            below = await instances.read_below_both(get_client(), spec.migration, later)
            fleet = _fleet[spec] = (now, below)
            for key in [key for key in _verified if key[0] == spec]:
                del _verified[key]
        hit = _verified.get((spec, org))
        if hit is not None:
            return hit
        now, forgets = time.monotonic(), _forgets.get((spec, org))
        with own_write_reads():
            states = await org_build_states(spec, org)
    except Exception as e:  # noqa: BLE001 — an unreadable state or fleet is "no index to read", never an error
        log.warning(
            "vector index state unreadable for org %s; searches scan: %s",
            log_value(org),
            error_summary(e),
        )
        return None
    beats = fleet[1]
    found = Verified({s.namespace: s for s in states}, beats.age_ms, beats.later_age_ms, now)
    # A search that read the fleet again meanwhile keeps its own; a forget meanwhile, none.
    if _fleet.get(spec) is fleet and _forgets.get((spec, org)) == forgets:
        _verified[(spec, org)] = found
    return found


async def request_reset(
    spec: IndexSpec,
    org: str,
    namespaces: Sequence[str],
    reason: str,
    *,
    actor: str,
    drop: str = "",
    ch: _CHClient | None = None,
) -> None:
    """Ask for the index of each namespace to be built again from an empty partition.
    `drop` is an erasure's: whether its partition drop is still to come. A namespace
    with no index gets a row all the same: it counts only where a `method` row is, or
    beside the build row of a graph's build in a namespace with no override
    (`domain.asks_graph`), whose graph it then asks for again."""
    detail: dict[str, str] = {"reason": reason}
    if drop:
        detail["drop"] = drop
    await write_reset(
        spec, org, namespaces, detail=json.dumps(detail, sort_keys=True), actor=actor, ch=ch
    )


async def pending_drops(spec: IndexSpec, org: str) -> list[str]:
    """The org's namespaces whose newest reset is an erasure's with its drop to come:
    what a saga that stopped before its second reset left. An erasure drops the index
    of each, so the read is a decision read: a short answer would keep a graph."""
    with own_write_reads(), decision_reads():
        return await read_pending_drops(spec, org)


async def fill_wait_seconds(spec: IndexSpec, org: str, namespaces: Sequence[str] | None) -> float:
    """How long a partition drop of these namespaces waits, or an erasure's read of
    the org's whole index for None: what is left of a fill statement's time limit
    since the newest fill start their `build` rows hold, by ClickHouse's clock. 0.0
    when no build filled inside the limit."""
    with own_write_reads():
        return await read_fill_wait(spec, org, namespaces)


async def request_reset_every_index(
    spec: IndexSpec, reason: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for every index of the deployment to be built again."""
    await write_reset_every_index(spec, detail=json.dumps({"reason": reason}), actor=actor, ch=ch)


async def _has_method(spec: IndexSpec, org: str, namespace: str) -> bool:
    """Whether a purge request of the namespace is written: the index is on for the
    deployment and the org's state gives the namespace a `method` row or a graph that is
    asked for (`indexed_namespaces`), or cannot be read. Any other namespace has no
    writer copying a row into an index, and a set or the build's discovery that later
    asks for its graph first writes a reset and a `queued` build row, whose build drops
    the partitions once every writer reads them."""
    if switched_off():
        return False
    state = await _state(spec, org)
    return (
        state is None
        or namespace in state.indexed
        or any(r.get("namespace") == namespace and r.get("slot") == METHOD for r in state.rows)
    )


async def request_restore_reset(spec: IndexSpec, *, actor: str) -> None:
    """Ask for every index of the deployment to be built again after a restore, over an
    erasure's pending drop too (`pg_state.WRITE_RESTORE_RESET`). Only a state Postgres holds
    is reset so: a ClickHouse-only restore rewinds the state with the partitions."""
    if not in_postgres(spec):
        raise ValueError("only a state Postgres holds is reset after a restore")
    await pg_state.write_restore_reset(detail=json.dumps({"reason": RESET_RESTORE}), actor=actor)


async def request_purge(
    spec: IndexSpec, org: str, namespace: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for the namespace's index to be built again at its next audit: a writer
    deleted source rows whose vector copies the index still holds. Nothing while the
    index is turned off for the deployment: the build then drops every partition. Nor
    for a namespace the org's state gives no `method` row and no graph asked for: no
    writer copies a row into it (`_has_method`). An unreadable state writes the
    request. A failed write raises, so the caller's delete is not answered as done."""
    if not await _has_method(spec, org, namespace):
        return
    await _write_purge(spec, org, namespace, actor=actor, ch=ch)


async def _write_purge(
    spec: IndexSpec, org: str, namespace: str, *, actor: str, ch: _CHClient | None
) -> None:
    if in_postgres(spec):
        await pg_state.write_purge(org, namespace, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_purge,
        params={"org": org, "ns": namespace, "detail": "{}", "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def request_purge_within(
    spec: IndexSpec,
    org: str,
    namespace: str,
    *,
    actor: str,
    due_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Join the namespace's purge window: the next audit after the window closes builds
    the index again, once for every automatic purge of the window. Nothing where
    `request_purge` writes nothing; nothing when a `purge` request newer than the build's
    start is pending, or a `purge_due` one newer than it closes no later than `due_by` (any,
    with None). Else one `purge_due` row whose window closes `PURGE_WINDOW_SECONDS` from
    now, or at `due_by` or the pending row's close when that is sooner: a window is only
    ever pulled in. `due_by` may be naive UTC, as a ClickHouse time reads. A state that
    cannot be read writes a `purge` row, which the next audit answers: a window it could
    not read may have closed with its rebuild still owed. A failed write raises."""
    if not await _has_method(spec, org, namespace):
        return
    try:
        with own_write_reads():
            held = await build_state(spec, org, namespace, ch=ch)
    except Exception as e:  # noqa: BLE001 — an unread state asks for the rebuild now
        log.warning("purge window of %s/%s not read: %s", log_value(org), log_value(namespace), e)
        await _write_purge(spec, org, namespace, actor=actor, ch=ch)
        return
    if due_by is None:
        if held.purge_pending():
            return
    elif held.purged_since_start() or held.purge_due_by(
        # a time read from ClickHouse is naive UTC
        int((as_aware_utc(due_by) - utc_now()).total_seconds() * 1000)
    ):
        return
    if in_postgres(spec):
        await pg_state.write_purge_due(
            org, namespace, window_s=PURGE_WINDOW_SECONDS, due_by=due_by, actor=actor
        )
        return
    await (ch or _default_client()).execute(
        sql(spec).write_purge_due,
        params={
            "org": org,
            "ns": namespace,
            "window": PURGE_WINDOW_SECONDS,
            "due_by": due_by,
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )
