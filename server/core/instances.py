"""loom.instances: one heartbeat row per running Loom process.

Every process writes its row at boot and every `LOOM_INSTANCE_HEARTBEAT_SECONDS`:
its build and schema version (the build's last migration number), the
fingerprints of what must match across the deployment
(`deployment_config.fingerprints`), whether it serves traffic, the workers
lease it contends for right now and its start time. `heartbeat_at` is the server's
clock. A row not renewed for three intervals, or one its process marked
stopped at shutdown, is not live.

The live rows give the rate limiter its replica count (the hosts of serving
rows), the workers lease the newer builds contending for it
(`leader.newer_build`) and the leader the configurations still in service
(`deployment_config.publish`). Each beat also compares this process with the
published snapshot (`deployment_config.check`) and runs the `on_beat` read (the
workers lease, `leader.read_holder`).

Under ClickHouse-only the table is KeeperMap, one key per process, and the beat and its
live read take the ClickHouse heartbeat slot, which no request takes. The leader sweeps a
key an hour after its process stops beating, except the newest key of each schema version,
kept for good so `read_below` can tell when an older build last ran.

Under the Postgres authority the row is in the Postgres table of the same name
(`server.core.pg_instances`), judged on Postgres's clock, which the upgrade's one-time step
filled from the KeeperMap (`copy_step`). Each beat is one transaction that upserts it and
the process's row of `loom.cell_heartbeats` (its `LOOM_CELL`, tenancy mode, fingerprint and
the keys beside it, `cell_row`), the values the `loom cell` commands (prepare, attach,
update) compare across a cell's live processes (docs/architecture/cells.md), committed after
the local flush, so a stalled synchronous standby holds no beat; the next beat rewrites a
row a failover lost. The transaction, the live read and the stop write take the process's
heartbeat connection (`pg.heartbeat_place`), which no request takes, so a pool full of
requests never ages a row out of the live window. The leader deletes both tables' rows an
hour past their last beat, but the newest instance row of each schema version. Under the
ClickHouse authority no cell can run and no process writes a cell row. A workers child,
which writes no instance row, runs only that cell heartbeat, pooled, in its own loop
(`start_cell_heartbeat`), under the Postgres authority whatever `LOOM_CELL` says: the
commands judge heartbeats by instance row, and read a child's row only for the provider
participant id it carries (`read_carried_participants`), which counts the child as writing
from this Postgres.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any, NamedTuple

from server.core import (
    cell,
    cell_router,
    deployment_config,
    election_fence,
    mode_steps,
    org_registry,
    pg,
    pg_instances,
    readiness,
)
from server.core.background import create_deferred_task
from server.core.cell_ch import WHOLE_SQL
from server.core.ch import get_client, heartbeat_slot, query_tag, set_query_tag
from server.core.datetimes import as_aware_utc, parse_iso_dt
from server.core.election_fence import Term
from server.core.ttl_cache import MISS, TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

TABLE = "loom.instances"
CELL_TABLE = "loom.cell_heartbeats"
QUERY_TAG = "instances.heartbeat"

# A row is live while its last beat is younger than this many intervals.
_LIVE_INTERVALS = 3
# How often the leader drops the instance rows of processes gone an hour, all but the
# newest of each schema version, and under the Postgres authority their cell rows.
_PRUNE_EVERY_S = 600.0
# How old a row's last beat is before the leader drops it. A contract across builds,
# not a tunable: attach reads stopped rows back that far (`read_recent`) while the leader
# that sweeps them may run another build, so a change is a design change of its own.
PRUNE_AFTER_S = 3600  # not a setting: a contract across builds

# The cell row's upsert (`cell_row()`), stamped on the Postgres clock.
_UPSERT_CELL = (
    f"INSERT INTO {CELL_TABLE} (instance_id, cell, tenancy_mode, fingerprint, heartbeat_at) "
    "VALUES ($1, $2, $3, $4, now()) ON CONFLICT (instance_id) DO UPDATE SET "
    "cell = excluded.cell, tenancy_mode = excluded.tenancy_mode, "
    "fingerprint = excluded.fingerprint, heartbeat_at = excluded.heartbeat_at"
)
_SWEEP_CELL_ROWS = (
    f"DELETE FROM {CELL_TABLE} WHERE heartbeat_at < now() - make_interval(secs => $1) "
    f"AND {election_fence.fence(2, 3)}"
)
_CELL_ROWS = (
    f"SELECT instance_id, cell, tenancy_mode, fingerprint FROM {CELL_TABLE} "
    "WHERE instance_id = ANY($1::text[])"
)
# `$2` is a time read on Postgres's clock, or null for now.
_RECENT_FINGERPRINTS = (
    f"SELECT fingerprint FROM {CELL_TABLE} "
    "WHERE heartbeat_at + make_interval(secs => $1) > coalesce($2::timestamptz, clock_timestamp())"
)

# (pid, instance id, start time) of this process.
_process: tuple[int, str, datetime] | None = None
_label = ""


def _no_lease() -> str:
    return ""


async def _no_read(_ch: Any) -> None:
    pass


_workers_lease: Callable[[], str] = _no_lease
_on_beat: Callable[[Any], Awaitable[None]] = _no_read
_pruned_at = -math.inf  # monotonic counts from boot: a fresh host prunes at once
# (monotonic read time, the live rows of this deployment); None = never read.
_live: tuple[float, list[dict[str, Any]]] | None = None
_live_seq = 0
_live_cached_seq = 0
# Until when (monotonic) `live_replicas_at` answers None without a read: a read that failed
# or named no live replica is kept one heartbeat, so a gate asked on every request adds no
# read a request while the heartbeats cannot be read.
_unread_until = -math.inf


def _this_process() -> tuple[int, str, datetime]:
    """Fresh per process, a forked worker included."""
    global _process
    if _process is None or _process[0] != os.getpid():
        _process = (os.getpid(), uuid.uuid4().hex, datetime.now(UTC))
    return _process


def instance_id() -> str:
    return _this_process()[1]


def _host() -> str:
    try:
        return socket.gethostname() or "unknown"
    except OSError:
        return "unknown"


@cache
def schema_version() -> int:
    """This build's last migration number."""
    from server.core.paths import MIGRATIONS_DIR
    from server.core.schema.journal import migration_number

    return max((migration_number(f.name) or 0 for f in MIGRATIONS_DIR.glob("*.sql")), default=0)


def row(*, stopped: bool = False) -> dict[str, Any]:
    return {
        "instance_id": instance_id(),
        "deployment": int(bool(settings.deployment)),
        "label": _label,
        "host": _host(),
        "pid": os.getpid(),
        "build_commit": settings.build_commit,
        "schema_version": schema_version(),
        # A draining or drifted process, or one the cell gate refuses, answers no traffic:
        # the live replicas' rate-limit shares leave it out.
        "serving": int(
            bool(settings.serves_traffic)
            and not readiness.draining()
            and not deployment_config.drifted()
            and not cell.gate_reason()
        ),
        "workers_lease": _workers_lease(),
        **deployment_config.fingerprints(settings),
        "started_at": _this_process()[2],
        "stopped": int(stopped),
    }


def live_window_s() -> float:
    return _LIVE_INTERVALS * float(settings.instance_heartbeat_seconds)


def boot_allowance_s() -> float:
    """How long a booting process takes to report its first cell row and its first router
    answer: two beats and one router read."""
    return 2 * float(settings.instance_heartbeat_seconds) + float(settings.cell_router_timeout_s)


async def beat(ch: Any, *, stopped: bool = False) -> None:
    """Write this process's row. A KeeperMap insert replaces the key. Under the Postgres
    authority one transaction upserts it and, unless it marks the row stopped, the cell
    row, committed after the local flush as `cell_beat` is."""
    if not pg.enabled():
        await ch.insert(TABLE, [row(stopped=stopped)])
        return
    async with pg.transaction() as conn:
        await conn.execute(org_registry.LOCAL_COMMIT)
        await pg_instances.upsert(conn, row(stopped=stopped))
        if not stopped:
            await conn.execute(_UPSERT_CELL, *_cell_values())


def _attach_observation(participant_id: str) -> dict[str, Any] | None:
    """Unsupported lifecycle or sub-millisecond cadence reports no attach capability."""
    from server.core.provider_process import participant_proof
    from server.core.retirement import get_gate

    role = get_gate().role
    if role not in ("server", "worker"):
        return None
    try:
        proof = participant_proof()
    except ValueError:
        return None
    period = Decimal(str(settings.instance_heartbeat_seconds))
    # A role is installed, so the proof is certified or empty (/proc unreadable).
    if not proof or not period.is_finite():
        return None
    numerator, denominator = period.as_integer_ratio()
    period_ms, remainder = divmod(numerator * 1000, denominator)
    if remainder:
        return None
    return {
        "protocol": 1,
        "role": role,
        "participant_id": participant_id,
        "host_proof": proof,
        "keys_fp": deployment_config.fingerprints(settings)["keys_fp"],
        "accepting": not cell.gate_reason(),
        "period_ms": period_ms,
    }


def cell_row() -> dict[str, Any]:
    """What this process reports about its cell (`loom.cell_heartbeats`). Beside the
    fingerprint's version and fields, its JSON carries keys no fingerprint compares
    (docs/architecture/cells.md, "The heartbeat's keys"): `serves` (LOOM_SERVES_TRAFFIC
    on a server, false on a worker), `attach_observation` (this process's guarded birth),
    `participant_id` (this process's registered provider identity), `marked`
    (whether this process's pooled sessions keep the tenancy marker, null until a
    cell-state read lands), and with LOOM_CELL set, until the `first` row is read and then
    on a first cell only, `router` and `router_why` (`cell_router.router_key`)."""
    from server.core.provider_process import process_identity
    from server.core.retirement import get_gate

    participant_id = str(process_identity())
    reported = {
        **cell.as_value(cell.mine()),
        "serves": bool(settings.serves_traffic) and get_gate().role != "worker",
        "participant_id": participant_id,
        "attach_observation": _attach_observation(participant_id),
        "marked": cell.marked(),
        **cell_router.router_key(),
    }
    return {
        "instance_id": instance_id(),
        "cell": settings.cell,
        "tenancy_mode": cell.reported_mode(),
        "fingerprint": json.dumps(reported, sort_keys=True),
    }


def _cell_values() -> tuple[str, str, str, str]:
    row = cell_row()
    return row["instance_id"], row["cell"], row["tenancy_mode"], row["fingerprint"]


async def cell_beat() -> None:
    """Upsert the workers child's cell row, pooled. It commits after the local flush, as
    the cell's reader acknowledgements do: a stalled synchronous standby holds no beat, and
    a beat a failover loses costs what a missed one does, since the next one rewrites the
    row."""
    async with pg.transaction() as conn:
        await conn.execute(org_registry.LOCAL_COMMIT)
        await conn.execute(_UPSERT_CELL, *_cell_values())


async def _logged_cell_beat() -> None:
    try:
        await cell_beat()
    except Exception as e:  # noqa: BLE001 — the next beat rewrites the row
        log.warning("cell heartbeat failed: %s: %s", type(e).__name__, e)


async def _cell_loop() -> None:
    set_query_tag(QUERY_TAG)
    while True:
        await asyncio.sleep(float(settings.instance_heartbeat_seconds))
        await _logged_cell_beat()


async def start_cell_heartbeat(*, required: bool) -> asyncio.Task[None]:
    """Write the workers child's first cell heartbeat, then refresh it every interval
    in the returned task. With `required` (`LOOM_CELL` set) a failed first write raises, so
    the child does not boot; without, it is logged as a later one is."""
    if required:
        await cell_beat()
    else:
        await _logged_cell_beat()
    return asyncio.create_task(_cell_loop(), name="loom-worker-cell-heartbeat")


async def read_cell_rows(ids: list[str], conn: Any = None) -> dict[str, dict[str, Any]]:
    """The cell rows of these processes by instance id (`cell`, `tenancy_mode`,
    `fingerprint`), on `conn` or else the pool."""
    rows = await (pg.fetch if conn is None else conn.fetch)(_CELL_ROWS, ids)
    return {str(r["instance_id"]): dict(r) for r in rows}


async def read_carried_participants(
    *, window_s: float, since: datetime | None = None, conn: Any = None
) -> set[str]:
    """The participant ids carried by the cell rows whose last beat plus `window_s`
    reaches past `since` (a time read on Postgres's clock), or past now without one, on
    `conn` or else the pool. A row whose process stopped beating before that, such as one a
    restored Postgres holds from before its recovery point, carries none."""
    rows = await (pg.fetch if conn is None else conn.fetch)(_RECENT_FINGERPRINTS, window_s, since)
    out = set()
    for r in rows:
        try:
            out.add(str(uuid.UUID(json.loads(r["fingerprint"])["participant_id"])))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue  # a row that names no participant carries none
    return out


async def read_live(
    ch: Any, *, all_deployments: bool = False, cache: bool = True
) -> list[dict[str, Any]]:
    """Newest live beat per process. A read of this process's kind is cached
    (`live_rows`) unless `cache` is off, for a caller that keeps its own read; security
    checks can include every process sharing the database."""
    global _live, _live_seq, _live_cached_seq
    _live_seq += 1
    seq = _live_seq
    if pg.enabled():
        out = await pg_instances.live(
            all_deployments=all_deployments,
            deployment=int(bool(settings.deployment)),
            window_s=live_window_s(),
        )
    else:
        out = await _read_live_keeper(ch, all_deployments)
    if cache and not all_deployments and seq >= _live_cached_seq:
        _live_cached_seq = seq
        _live = (time.monotonic(), out)
    return out


async def _read_live_keeper(ch: Any, all_deployments: bool) -> list[dict[str, Any]]:
    """No setting of the user's profile cuts the list short (`WHOLE_SQL`)."""
    rows = await ch.query_all(
        f"""
        SELECT instance_id,
               argMax(host, heartbeat_at) AS host,
               argMax(pid, heartbeat_at) AS pid,
               argMax(label, heartbeat_at) AS label,
               argMax(build_commit, heartbeat_at) AS build_commit,
               argMax(schema_version, heartbeat_at) AS schema_version,
               argMax(serving, heartbeat_at) AS serving,
               argMax(workers_lease, heartbeat_at) AS workers_lease,
               argMax(settings_fp, heartbeat_at) AS settings_fp,
               argMax(keys_fp, heartbeat_at) AS keys_fp,
               argMax(config_fp, heartbeat_at) AS config_fp,
               argMax(stopped, heartbeat_at) AS last_stopped,
               toString(min(started_at)) AS started_at,
               toString(max(heartbeat_at)) AS last_beat
        FROM {TABLE}
        WHERE ({{all_deployments:Bool}} OR deployment = {{dep:UInt8}})
          AND heartbeat_at > now64(3) - toIntervalMillisecond({{ms:UInt32}})
        GROUP BY instance_id
        HAVING last_stopped = 0
        {WHOLE_SQL}
        """,
        params={
            "all_deployments": all_deployments,
            "dep": int(bool(settings.deployment)),
            "ms": int(live_window_s() * 1000),
        },
    )
    return [dict(r) for r in rows]


async def read_recent(*, window_s: float, since: datetime | None = None) -> list[dict[str, Any]]:
    """Every process of every deployment beating into this Postgres whose last beat plus
    `window_s` reaches past `since` (a time read on Postgres's clock), or past now without
    one: stopped rows included, which `read_live` drops. `stopped` is its row's flag,
    `started` its start time, `live` whether that row is inside the live window and not
    stopped, and `booted` whether the process started more than `boot_allowance_s()` ago,
    all judged on Postgres's clock. Attach reads it, which runs only under the Postgres
    authority."""
    return await pg_instances.recent(
        live_s=live_window_s(), boot_s=boot_allowance_s(), window_s=window_s, since=since
    )


async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
    """The processes of every deployment sharing this ClickHouse, or under the Postgres
    authority this Postgres, that run a schema below `migration`, stopped ones included:
    the milliseconds since the newest of their beats, kept for good (`_prune`), and whether
    one of them is live, both judged on that store's clock. With no such process the age is
    the time since the epoch."""
    below = await read_below_both(ch, migration, migration)
    return below.age_ms, below.live(migration)


class Below(NamedTuple):
    """The processes below two migrations, from one read of their beats on the store's
    clock (`read_below_both`)."""

    # The milliseconds since the newest beat of a process below the first migration, and
    # below the second, stopped ones included: since the epoch with none.
    age_ms: int
    later_age_ms: int
    # The lowest schema version a live process below the second migration runs; None
    # with none.
    lowest_live: int | None

    def live(self, migration: int) -> bool:
        """Whether a process below `migration`, one no later than the second, is live."""
        return self.lowest_live is not None and self.lowest_live < migration


async def read_below_both(ch: Any, migration: int, later: int) -> Below:
    """`read_below(ch, migration)`, the newest beat of a process below `later`, a
    migration no earlier than `migration`, and the lowest schema version a live one of
    those runs, from one read of the processes: whether a process below any migration up
    to `later` is live (`Below.live`). Raises on a `later` before `migration`: the read
    keeps only the processes below `later`."""
    if later < migration:
        raise ValueError(f"migration {later} comes before {migration}")
    if pg.enabled():
        return Below(*await pg_instances.below(migration, later, live_s=live_window_s()))
    row = await ch.query_one(
        f"""
        SELECT dateDiff('millisecond', maxIf(heartbeat_at, schema_version < {{migration:UInt32}}),
                        now64(3)) AS newest_age_ms,
               dateDiff('millisecond', max(heartbeat_at), now64(3)) AS later_age_ms,
               minIfOrNull(schema_version, heartbeat_at > now64(3)
                   - toIntervalMillisecond({{live:UInt32}}) AND stopped = 0) AS lowest_live
        FROM {TABLE}
        WHERE schema_version < {{later:UInt32}}
        """,
        {"live": int(live_window_s() * 1000), "migration": migration, "later": later},
    )
    if row is None:
        raise ValueError(f"{TABLE} returned no row")
    lowest = row["lowest_live"]
    return Below(
        int(row["newest_age_ms"]),
        int(row["later_age_ms"]),
        None if lowest is None else int(lowest),
    )


async def fleet_state(ch: Any, migration: int) -> bool | None:
    """Whether every live replica, in every deployment, runs `migration` or later; None
    when the heartbeats cannot be read or name no live replica. For a caller that must
    tell a fleet that cannot be read from one that is behind: one that decides what to
    retire."""
    try:
        live = await read_live(ch, all_deployments=True)
        return every_row_at(live, migration) if live else None
    except Exception as e:  # noqa: BLE001 — an unread fleet is an answer, never a failure
        log.warning("fleet check for migration %d failed: %s", migration, type(e).__name__)
        return None


# How long a process keeps the fleet's answer for one migration: a gate asked on every
# request reads the heartbeats once per period.
FLEET_CACHE_S = 30.0  # not a setting: how long a process may lag the end of a rollout
_fleet: TtlCache[int, bool] = TtlCache(FLEET_CACHE_S, name="core.fleet_at", maxsize=64)


async def fleet_state_cached(migration: int) -> bool | None:
    """`fleet_state`, a True or False answer kept `FLEET_CACHE_S` per migration in this
    process; None, a fleet that cannot be read, is kept for no later call."""
    ready = _fleet.get(migration, MISS)
    if ready is MISS:
        ready = await fleet_state(get_client(), migration)
        if ready is not None:
            _fleet.put(migration, ready)
    return ready


async def fleet_at_cached(migration: int) -> bool:
    """Whether every live replica runs `migration` or later (`fleet_state`), kept
    `FLEET_CACHE_S` per migration in this process. A fleet that cannot be read answers
    False and is kept for no later call."""
    return await fleet_state_cached(migration) is True


def live_rows() -> list[dict[str, Any]]:
    """The live rows as of the last read; none before the first read or once
    that read is older than the live window (its store unreachable)."""
    if _live is None or time.monotonic() - _live[0] > live_window_s():
        return []
    return _live[1]


def every_row_at(rows: Iterable[Mapping[str, Any]], migration: int) -> bool:
    """Whether the process of each live row runs `migration` or later."""
    return not any(_below(r, migration) for r in rows)


def rows_below(rows: Iterable[Mapping[str, Any]], migration: int) -> list[Mapping[str, Any]]:
    """The live rows whose process runs a migration before `migration`."""
    return [r for r in rows if _below(r, migration)]


def _below(row: Mapping[str, Any], migration: int) -> bool:
    return int(row["schema_version"] or 0) < migration


def build_started_s() -> float | None:
    """Unix seconds of the first start of this build (`settings.build_commit`) among the
    live processes of this deployment as of the last read. It moves later when the build's
    oldest live process leaves, so a restart can read as a build change. None without such
    a read: a process that writes no instance row (the workers child), one before its first
    beat, or one whose read is older than the live window, whose own start is no change.
    Reads no store."""
    starts = [_started_s(r) for r in live_rows() if r.get("build_commit") == settings.build_commit]
    return min((s for s in starts if s is not None), default=None)


def _started_s(row: dict[str, Any]) -> float | None:
    """A live row's start in Unix seconds: Postgres reads it as a datetime, ClickHouse as
    a UTC string (the client's session time zone)."""
    started = row.get("started_at")
    at = started if isinstance(started, datetime) else parse_iso_dt(started)
    return None if at is None else as_aware_utc(at).timestamp()


def every_live_replica_at(migration: int, live: Sequence[Mapping[str, Any]] | None = None) -> bool:
    """Whether every live replica of this deployment runs `migration` or later, as of
    the last read, or of `live`, a caller's own read. A table that migration adds is
    written only then: an older replica's erasure has no step for it, so a row written
    while one serves could outlive an erasure it runs. Unknown (no recent heartbeat
    read) counts as no."""
    live = live_rows() if live is None else live
    return bool(live) and every_row_at(live, migration)


async def live_replicas_at(ch: Any, migration: int) -> bool | None:
    """`every_live_replica_at` for a caller that tells a fleet behind from one it cannot
    read: as of the last read, or of one made now when that one is stale; None when
    neither names a live replica, which is kept one heartbeat."""
    global _unread_until
    live = live_rows()
    if live:
        return every_row_at(live, migration)
    if time.monotonic() < _unread_until:
        return None
    try:
        live = await read_live(ch)
    except Exception as e:  # noqa: BLE001 — an unread fleet is an answer, None
        log.debug("live replicas not read: %s", type(e).__name__)
        live = []
    if not live:
        _unread_until = time.monotonic() + float(settings.instance_heartbeat_seconds)
        return None
    return every_row_at(live, migration)


def live_hosts() -> int | None:
    """Distinct hosts with a live serving row in this deployment, as of the
    last read: a workers-only process (LOOM_SERVES_TRAFFIC=false) shares no
    load. None outside the deployment, or when no such row was read."""
    if not settings.deployment:
        return None
    hosts = len({r.get("host") for r in live_rows() if r.get("serving")})
    return hosts or None


async def _prune(ch: Any, term: Term) -> None:
    """Drop the rows of processes gone an hour, but the newest of each schema version:
    `read_below` tells from it when an older build last ran, however long ago that was.
    Under the Postgres authority the cell rows an hour old go too, and both sweeps are
    fenced by the leader's `term`. Leader only."""
    global _pruned_at
    if time.monotonic() - _pruned_at < _PRUNE_EVERY_S:
        return
    _pruned_at = time.monotonic()
    if pg.enabled():
        # In a task of its own, as the reader sweep: a pool wait holds no beat.
        create_deferred_task(_sweep_postgres(term), name="instance-row-sweep")
        return
    try:
        await ch.execute(
            "ALTER TABLE loom.instances DELETE "
            f"WHERE heartbeat_at < now64(3) - toIntervalSecond({PRUNE_AFTER_S}) "
            "AND (schema_version, heartbeat_at) NOT IN "
            "(SELECT schema_version, max(heartbeat_at) FROM loom.instances "
            "GROUP BY schema_version)"
        )
    except Exception as e:  # noqa: BLE001 — a later sweep retries
        log.warning("instance row sweep failed: %s", e)


async def _sweep_postgres(term: Term) -> None:
    # Each table's sweep stands alone: one failing leaves the other to run.
    with election_fence.bound(term):
        try:
            await pg_instances.prune(PRUNE_AFTER_S)
        except Exception as e:  # noqa: BLE001 — a later sweep retries
            log.warning("instance row sweep failed: %s", e)
        try:
            await pg.execute(_SWEEP_CELL_ROWS, PRUNE_AFTER_S, *election_fence.fence_args())
        except Exception as e:  # noqa: BLE001 — a later sweep retries
            log.warning("cell heartbeat sweep failed: %s", e)


@asynccontextmanager
async def _beat_place() -> AsyncIterator[None]:
    """The beat's own connection, which no request takes: under the Postgres authority the
    heartbeat connection (`pg.heartbeat_place`), else the ClickHouse heartbeat slot. Only the
    beat's own statements run in it; a task started inside takes a request place
    (`pg.leave_request`)."""
    if pg.enabled():
        async with pg.heartbeat_place():
            yield
    else:
        with heartbeat_slot():
            yield


async def tick(ch: Any, *, term: Term | None) -> None:
    """One beat: write the row (and its cell row under the Postgres authority), read the
    live ones, read what `on_beat` reads (the workers lease), compare this process with the
    published configuration and, on the leader, publish this one when the deployment has
    moved to it and sweep old rows. `term` is the workers election's term when this process
    leads (`leader.leading_term()`, read once at the beat's start), else None: the leader's
    sweeps run in it, so a beat that outlives its term writes nothing to Postgres. Never
    raises."""
    live: list[dict[str, Any]] | None = None
    try:
        async with _beat_place():
            await beat(ch)
            live = await read_live(ch)
    except Exception as e:  # noqa: BLE001 — a missed beat must not stop the loop
        log.warning("instance heartbeat failed: %s: %s", type(e).__name__, e)
    if live is not None:  # the beat reached its store
        try:
            await _on_beat(ch)
        except Exception as e:  # noqa: BLE001 — a missed read must not stop the loop
            log.warning("instance beat read failed: %s: %s", type(e).__name__, e)
    await deployment_config.check(ch)
    if term is None:
        return
    if live is not None:
        await deployment_config.publish(ch, live=live, published_by=_label)
        await _prune(ch, term)  # each table's sweep catches its own failure
    org_registry.sweep_readers(term)  # Postgres, in a task of its own


async def publish_config(ch: Any) -> None:
    """The leader's publish at boot or on winning the lease (`tick` retries it)."""
    with query_tag(QUERY_TAG):
        try:
            live = await read_live(ch)
        except Exception as e:  # noqa: BLE001 — the next beat retries
            log.warning(
                "deployment config not published: live instances unread: %s: %s",
                type(e).__name__,
                e,
            )
            return
        await deployment_config.publish(ch, live=live, published_by=_label)


async def _loop(ch: Any, leading: Callable[[], Term | None]) -> None:
    set_query_tag(QUERY_TAG)
    while True:
        await asyncio.sleep(float(settings.instance_heartbeat_seconds))
        await tick(ch, term=leading())


async def start(
    ch: Any,
    leading: Callable[[], Term | None],
    *,
    label: str,
    workers_lease: Callable[[], str] = _no_lease,
    on_beat: Callable[[Any], Awaitable[None]] = _no_read,
) -> asyncio.Task[None]:
    """Beat and check once before the process serves, then on a timer. `leading` gives,
    at each beat, the term this process leads the deployment in (None when it does not);
    `label` is the process's LOOM_INSTANCE_LABEL; `workers_lease` says, at each beat,
    the lease it contends for ('' when none); `on_beat` is a read each beat runs."""
    global _label, _workers_lease, _on_beat
    _label = label
    _workers_lease = workers_lease
    _on_beat = on_beat
    with query_tag(QUERY_TAG):
        await tick(ch, term=leading())
    return asyncio.create_task(_loop(ch, leading), name="loom-instance-heartbeat")


# A shutdown's stop write gets this long: past it the row ages out instead.
STOP_S = 5.0
# The lifespan's shutdown drains (supervisor, write drains, judge, scores,
# emitter, HTTP pool) together get at most this, counted from before the stop
# write; participant retirement and the client close run after it whatever
# happened. With the ready delay and uvicorn's graceful timeout it sizes
# `stop_grace_period` (docs/operations/deployment.md).
SHUTDOWN_DRAIN_BUDGET_S = 40.0


async def stop(ch: Any) -> None:
    """Mark this process's row stopped, so it stops counting at once; best effort,
    within `STOP_S`."""
    from server.core.ch import statement_timeout

    try:
        async with asyncio.timeout(STOP_S):
            with query_tag(QUERY_TAG), statement_timeout(STOP_S):
                async with _beat_place():
                    await beat(ch, stopped=True)
    except Exception as e:  # noqa: BLE001 — shutdown goes on; the row ages out
        log.warning("instance row not marked stopped: %s: %s", type(e).__name__, e)


# Rows a page of the upgrade's copy reads and inserts.
_COPY_PAGE = 1000  # not a setting: the table holds a row a process


def copy_step(ch: Any) -> mode_steps.Step:
    """Under the Postgres authority, the upgrade's one-time step: it copies every KeeperMap
    row, stopped and old ones too (`read_below` reads them), a page at a time in key order,
    leaving a row already copied as it is. No FINAL: a KeeperMap refuses it and holds one
    row a key. The rows have no org, so no erasure reaches them and no saga's scope is left
    out; the KeeperMap stays as it was, read by nothing under Postgres."""

    async def page(after: str | None) -> mode_steps.Page:
        found = await ch.query_all(
            f"SELECT {', '.join(pg_instances.COLUMNS)} FROM {TABLE} "
            "WHERE instance_id > {after:String} ORDER BY instance_id LIMIT {n:UInt32}",
            params={"after": after or "", "n": _COPY_PAGE},
        )
        if not found:
            return mode_steps.Page(None, None)

        async def insert(conn: Any) -> int:
            return await pg_instances.copy_rows(conn, found)

        last = str(found[-1]["instance_id"]) if len(found) == _COPY_PAGE else None
        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


def _reset_for_tests() -> None:
    global _live, _live_seq, _live_cached_seq, _pruned_at, _on_beat, _unread_until
    _live = None
    _live_seq = 0
    _live_cached_seq = 0
    _unread_until = -math.inf
    _pruned_at = -math.inf
    _on_beat = _no_read


__all__ = [
    "CELL_TABLE",
    "PRUNE_AFTER_S",
    "TABLE",
    "beat",
    "boot_allowance_s",
    "build_started_s",
    "cell_beat",
    "cell_row",
    "copy_step",
    "instance_id",
    "live_hosts",
    "live_rows",
    "live_window_s",
    "publish_config",
    "read_carried_participants",
    "read_cell_rows",
    "read_live",
    "read_recent",
    "schema_version",
    "start",
    "start_cell_heartbeat",
    "stop",
    "tick",
]
