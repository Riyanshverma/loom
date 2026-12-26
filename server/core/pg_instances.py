"""loom.instances under the Postgres authority: one row per process in a Postgres table
(`server.core.instances` branches on `pg.enabled()`), judged on Postgres's clock. The
upgrade's one-time step copies ClickHouse's KeeperMap table of the same name, which then
stays as it was.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import election_fence, pg
from server.core.datetimes import as_aware_utc

# Each column with its type, in the table's order.
_COLUMNS = (
    ("instance_id", "text"),
    ("deployment", "smallint"),
    ("label", "text"),
    ("host", "text"),
    ("pid", "integer"),
    ("build_commit", "text"),
    ("schema_version", "integer"),
    ("serving", "boolean"),
    ("workers_lease", "text"),
    ("settings_fp", "text"),
    ("keys_fp", "text"),
    ("config_fp", "text"),
    ("started_at", "timestamptz"),
    ("heartbeat_at", "timestamptz"),
    ("stopped", "boolean"),
)
COLUMNS = tuple(name for name, _ in _COLUMNS)
# The beat writes every column but `heartbeat_at`, which is Postgres's clock at the beat.
_BEAT_COLUMNS = tuple(c for c in _COLUMNS if c[0] != "heartbeat_at")
# How a row's value becomes the parameter of its column. ClickHouse returns its times
# naive, in UTC.
_CAST: dict[str, Callable[[Any], Any]] = {
    "text": str,
    "smallint": int,
    "integer": int,
    "boolean": bool,
    "timestamptz": as_aware_utc,
}

_UPSERT = (
    f"INSERT INTO loom.instances ({', '.join(c for c, _ in _BEAT_COLUMNS)}, heartbeat_at) "
    f"VALUES ({', '.join(f'${n}' for n in range(1, len(_BEAT_COLUMNS) + 1))}, "
    "clock_timestamp()) ON CONFLICT (instance_id) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in COLUMNS[1:])
)
_LIVE = (
    "SELECT instance_id, host, pid, label, build_commit, schema_version, serving, "
    "workers_lease, settings_fp, keys_fp, config_fp, stopped AS last_stopped, started_at, "
    "heartbeat_at AS last_beat FROM loom.instances "
    "WHERE ($1::boolean OR deployment = $2) "
    "AND heartbeat_at > clock_timestamp() - make_interval(secs => $3) AND NOT stopped"
)
# `$4` is a time read on Postgres's clock, or null for now.
_RECENT = (
    "SELECT instance_id, keys_fp, stopped, heartbeat_at AS last_beat, started_at AS started, "
    "heartbeat_at > clock_timestamp() - make_interval(secs => $1) AND NOT stopped AS live, "
    "started_at < clock_timestamp() - make_interval(secs => $2) AS booted "
    "FROM loom.instances WHERE heartbeat_at + make_interval(secs => $3) "
    "> coalesce($4::timestamptz, clock_timestamp())"
)
_BEATING = "heartbeat_at > clock_timestamp() - make_interval(secs => $1) AND NOT stopped"
# With no such row the newest beat is the epoch, as ClickHouse's max over no row is.
_BELOW = (
    "SELECT (extract(epoch FROM clock_timestamp() - coalesce(max(heartbeat_at) "
    "FILTER (WHERE schema_version < $2), 'epoch')) * 1000)::bigint AS newest_age_ms, "
    "(extract(epoch FROM clock_timestamp() - coalesce(max(heartbeat_at), 'epoch')) "
    "* 1000)::bigint AS later_age_ms, "
    f"min(schema_version) FILTER (WHERE {_BEATING}) AS lowest_live "
    "FROM loom.instances WHERE schema_version < $3"
)
_PRUNE = (
    "DELETE FROM loom.instances "
    "WHERE heartbeat_at < clock_timestamp() - make_interval(secs => $1) "
    "AND (schema_version, heartbeat_at) NOT IN "
    "(SELECT schema_version, max(heartbeat_at) FROM loom.instances GROUP BY schema_version) "
    f"AND {election_fence.fence(2, 3)}"
)
_COPY = (
    f"INSERT INTO loom.instances ({', '.join(COLUMNS)}) SELECT * FROM unnest("
    + ", ".join(f"${n}::{t}[]" for n, (_, t) in enumerate(_COLUMNS, start=1))
    + ") ON CONFLICT (instance_id) DO NOTHING"
)


def _values(row: Mapping[str, Any], columns: Sequence[tuple[str, str]]) -> list[Any]:
    """`row`'s values of `columns`, in their order, as their parameters."""
    return [_CAST[kind](row[name]) for name, kind in columns]


async def upsert(conn: Any, row: Mapping[str, Any]) -> None:
    """Write this process's row (`instances.row`) on `conn`, inside the beat's transaction."""
    await conn.execute(_UPSERT, *_values(row, _BEAT_COLUMNS))


async def live(*, all_deployments: bool, deployment: int, window_s: float) -> list[dict[str, Any]]:
    """Each process's row beating inside `window_s` and not stopped, of `deployment` or of
    every deployment sharing this Postgres."""
    rows = await pg.fetch(_LIVE, all_deployments, deployment, window_s)
    return [dict(r) for r in rows]


async def recent(
    *, live_s: float, boot_s: float, window_s: float, since: datetime | None
) -> list[dict[str, Any]]:
    """Each process whose last beat plus `window_s` reaches past `since` (or now), stopped
    ones included: `live` inside `live_s` and not stopped, `booted` started more than
    `boot_s` ago."""
    rows = await pg.fetch(_RECENT, live_s, boot_s, window_s, since)
    return [dict(r) for r in rows]


async def below(migration: int, later: int, *, live_s: float) -> tuple[int, int, int | None]:
    """The milliseconds since the newest beat of a process below `migration`, and below
    `later`, a migration no earlier than `migration`, stopped ones included, and the
    lowest schema version of a process below `later` that beats inside `live_s` and is
    not stopped, None with none: the read keeps only the processes below `later`, and
    `instances.read_below_both`, its caller, refuses a `later` before `migration`."""
    row = await pg.fetchrow(_BELOW, live_s, migration, later)
    lowest = row["lowest_live"]
    return (
        int(row["newest_age_ms"]),
        int(row["later_age_ms"]),
        None if lowest is None else int(lowest),
    )


async def prune(after_s: int) -> None:
    """Drop the rows that last beat more than `after_s` ago, but the newest of each schema
    version, in the current term of the workers election. Leader only."""
    await pg.execute(_PRUNE, after_s, *election_fence.fence_args())


async def copy_rows(conn: Any, found: Sequence[Mapping[str, Any]]) -> int:
    """Insert a page of the upgrade's copy (`instances.copy_step`), each process not stored
    yet; the rows it inserted."""
    if not found:
        return 0
    rows = [_values(r, _COLUMNS) for r in found]
    status = await conn.execute(_COPY, *(list(c) for c in zip(*rows, strict=True)))
    return int(status.split()[-1])
