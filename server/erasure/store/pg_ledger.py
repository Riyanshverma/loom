"""loom.erasure_ledger: Postgres's record of the erasures requested of this deployment,
beside ClickHouse's own (`loom.erasure_requests`, `ledger.py`). After a restore of
either store, the erasures the other records as completed past the restore point run
again (`loom reconcile`, docs/operations/backup-and-recovery.md). Under the Postgres
authority the readers' erasure fences read it too (`ledger_reads`).

A saga's row is written before its first ClickHouse checkpoint, and gets `completed_at`
or `abandoned_at` with its terminal one. `backfill` copies in the erasures only
ClickHouse records (an earlier build's, or one a process of the previous build ran), a
user erasure's pin a row here lacks, and the terminal states this ledger missed.
Completed rows are swept after LOOM_ERASURE_LEDGER_DAYS, unfinished ones once ClickHouse's
ledger TTL would drop them (`sweep`). How the row follows a saga that runs again:
docs/architecture/storage-authority.md, on the erasure fences."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from server.core import election_fence, pg
from server.core.ch import sequential_reads
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
from server.erasure.domain.ledger_sql import (
    LEDGER_TTL_DAYS,
    LIVE_LEDGER_DAYS,
    PG_FENCE_SCOPE_VALUE,
    SESSION_ROW_LIVE_DAYS,
)
from server.erasure.domain.owner_notices import without_notices
from server.erasure.domain.receipts import pinned_person_hashes
from server.erasure.store.ledger import LIVE_LEDGER
from server.settings import settings

_COLUMNS = (
    "org",
    "id",
    "scope_type",
    "scope_value",
    "purge",
    "requester",
    "urgency",
    "requested_at",
    "completed_at",
    "abandoned_at",
    "mirror_marked",
)
# The scope types whose request row's `detail` this ledger keeps: a namespace erasure's
# reach plan, which its `label_reached.erase` step erases by. Another saga's detail is its
# run's progress, which ClickHouse's ledger alone keeps.
_PLANNED_SCOPES: Final = frozenset({"namespace", "namespace_list"})
# ClickHouse's ledger rows in this ledger's shape: a terminal state only when it is one.
# `abandoned_at` names the column by its table: a bare `completed_at` there reads the
# alias before it, which is NULL for a failed row.
_CH_ROWS = (
    "SELECT org, id, scope_type, scope_value, purge, requester, toString(urgency) AS urgency, "
    "requested_at, mirror_marked, detail, "
    "if(status = 'completed', completed_at, NULL) AS completed_at, "
    "if(status = 'failed' AND startsWith(failure_reason, {abandoned:String}), "
    "erasure_requests.completed_at, NULL) AS abandoned_at FROM loom.erasure_requests FINAL "
)
# A row still open here this long is checked against ClickHouse's ledger by `backfill`:
# a terminal state this ledger failed to record.
_OPEN_CHECK_AFTER = timedelta(minutes=10)


def _kept_detail(row: Mapping[str, Any]) -> str:
    """The `detail` of `row` this ledger keeps: a namespace erasure's ('' for none),
    without the owner notices its run records, which are progress too."""
    if row["scope_type"] not in _PLANNED_SCOPES:
        return ""
    return without_notices(str(row.get("detail") or ""))


def _kept_pin(row: Mapping[str, Any]) -> list[str] | None:
    """The person hashes a user erasure's `row` pins in its `detail`, which this ledger
    keeps in `person_hashes`; None while it pins none, and for another scope's row."""
    return pinned_person_hashes(row) if row["scope_type"] == "user_id" else None


# On a conflict a privacy mark is promoted, and an empty `detail` and a missing pin take
# the ones given (a row copied or restored without them); a stored pin is kept, as
# `pin_person_hashes` keeps the first.
_CONFLICT_SET = (
    "mirror_marked = l.mirror_marked OR EXCLUDED.mirror_marked, "
    "detail = CASE WHEN l.detail = '' THEN EXCLUDED.detail ELSE l.detail END, "
    "person_hashes = COALESCE(l.person_hashes, EXCLUDED.person_hashes)"
)
_CONFLICT_WHEN = (
    "(NOT l.mirror_marked AND EXCLUDED.mirror_marked) OR (l.detail = '' AND EXCLUDED.detail <> '') "
    "OR (l.person_hashes IS NULL AND EXCLUDED.person_hashes IS NOT NULL)"
)


async def record(row: Mapping[str, Any]) -> None:
    """The ledger row of a saga being registered (`saga.begin_erasure`), with a namespace
    erasure's `detail`, its reach plan, which a replay after a ClickHouse restore runs its
    `label_reached.erase` step by, and a user erasure's pin, which that replay keys the
    user's entity rows by; a second registration keeps its fields but can promote its
    privacy mark, fill an empty `detail` and a missing pin (`_CONFLICT_SET`)."""
    await pg.execute(
        "INSERT INTO loom.erasure_ledger AS l (org, id, scope_type, scope_value, purge, requester, "
        "urgency, requested_at, mirror_marked, detail, person_hashes) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) "
        f"ON CONFLICT (org, id) DO UPDATE SET {_CONFLICT_SET} WHERE {_CONFLICT_WHEN}",
        row["org"],
        UUID(str(row["id"])),
        row["scope_type"],
        row["scope_value"],
        bool(row.get("purge")),
        str(row.get("requester") or ""),
        str(row.get("urgency") or "normal"),
        as_aware_utc(row["requested_at"]),
        bool(row.get("mirror_marked")),
        _kept_detail(row),
        _kept_pin(row),
    )


async def mark_step(conn: Any, org: str, erasure_id: str, step: str) -> None:
    """Record on `conn`, in the transaction a Postgres step commits, that `step` of saga
    `erasure_id` ran: a copy restored from before that commit lacks it, so a replay runs
    it again, and one from after has it, so a replay leaves later writes alone."""
    await conn.execute(
        "UPDATE loom.erasure_ledger SET pg_steps = array_append(pg_steps, $3) "
        "WHERE org = $1 AND id = $2 AND NOT $3 = ANY(pg_steps)",
        org,
        UUID(erasure_id),
        step,
    )


# Whether saga $2's deletes in org $1 are out of Postgres's files: every content key it
# deleted sits under a wrap its org has retired and rewritten out of the wraps table
# (`cleared_through`), every answer key its fence deleted is out of a rewrite of their table
# (`covered`), and `pg_statistic` owes no rewrite where it deleted either or was requested
# before migration 154 marked the catalog owed (`owed_since`, kept until the one rewrite),
# whose keys were stored plain. NULL without a ledger row, and for keys of an org whose
# deletion deleted its retirement row, wraps and all.
_KEYS_RETIRED = """
SELECT CASE WHEN l.key_generation IS NOT NULL AND r.org IS NULL THEN NULL ELSE
       (l.key_generation IS NULL OR l.key_generation <= r.cleared_through)
   AND (l.answer_key_seq IS NULL OR l.answer_key_seq <= coalesce(a.covered, 0))
   AND (s.relation IS NULL OR s.deletes <= s.covered
        OR l.key_generation IS NULL AND l.answer_key_seq IS NULL
           AND l.requested_at >= s.owed_since)
END
FROM loom.erasure_ledger l
LEFT JOIN loom.content_key_retirements r ON r.org = l.org
LEFT JOIN loom.content_key_rewrites a ON a.relation = 'loom.answer_keys'
LEFT JOIN loom.content_key_rewrites s ON s.relation = 'pg_catalog.pg_statistic'
WHERE l.org = $1 AND l.id = $2
"""


async def keys_retired(org: str, erasure_id: str) -> bool | None:
    """Whether the keys saga `erasure_id` deleted can no longer be read from Postgres's
    files (`erasure.status`'s `keys_retired`); None when it has no ledger row, or its org's
    deletion took the retirement row of the keys it deleted."""
    retired = await pg.fetchval(_KEYS_RETIRED, org, UUID(erasure_id))
    return None if retired is None else bool(retired)


async def pin_person_hashes(org: str, erasure_id: str, hashes: Sequence[str]) -> None:
    """Record the person hashes user saga `erasure_id` pins (`saga_steps.pin_person_hashes`),
    keeping the first ones recorded: a replay after a ClickHouse restore keys the user's
    entity rows by them, once the directory no longer ties the user's emails."""
    await pg.execute(
        "UPDATE loom.erasure_ledger SET person_hashes = $3 "
        "WHERE org = $1 AND id = $2 AND person_hashes IS NULL",
        org,
        UUID(erasure_id),
        list(hashes),
    )


async def unmark_steps(org: str, erasure_id: str, steps: Sequence[str]) -> None:
    """Drop `steps` from the row's `pg_steps`: a census reopened them, so until they
    commit again a replay after a restore runs them."""
    await pg.execute(
        "UPDATE loom.erasure_ledger SET pg_steps = ARRAY(SELECT unnest(pg_steps) "
        "EXCEPT SELECT unnest($3::text[])) WHERE org = $1 AND id = $2",
        org,
        UUID(erasure_id),
        list(steps),
    )


async def pg_steps(org: str, erasure_id: str) -> set[str]:
    """The Postgres steps saga `erasure_id`'s row records as committed (`mark_step`)."""
    steps = await pg.fetchval(
        "SELECT pg_steps FROM loom.erasure_ledger WHERE org = $1 AND id = $2",
        org,
        UUID(erasure_id),
    )
    return set(steps or [])


async def forget(org: str, erasure_id: str) -> None:
    """Delete the open row of a request that failed before its first checkpoint."""
    await pg.execute(
        "DELETE FROM loom.erasure_ledger WHERE org = $1 AND id = $2 "
        "AND completed_at IS NULL AND abandoned_at IS NULL",
        org,
        UUID(erasure_id),
    )


async def complete(org: str, erasure_id: str, at: datetime) -> None:
    """Mark a saga completed, at its terminal checkpoint's time, over an abandonment too,
    and empty its list of the shared heads it removed, so no ledger row keeps their keys."""
    await pg.execute(
        "UPDATE loom.erasure_ledger SET completed_at = $3, abandoned_at = NULL, "
        "shared_erased = '{}' WHERE org = $1 AND id = $2 AND completed_at IS NULL",
        org,
        UUID(erasure_id),
        as_aware_utc(at),
    )


async def shared_erased(org: str, erasure_id: str) -> tuple[list[tuple[str, str, int]], list[str]]:
    """What saga `erasure_id`'s Postgres pages removed of the shared copies: each head as
    (namespace, memory_key, version), and the `promoted_from` entries of the summaries
    they deleted, until the saga completes or is abandoned."""
    listed = await pg.fetchval(
        "SELECT shared_erased FROM loom.erasure_ledger WHERE org = $1 AND id = $2",
        org,
        UUID(erasure_id),
    )
    listed = listed or {}
    heads = [(str(ns), str(key), int(v)) for ns, key, v in listed.get("heads") or []]
    return heads, sorted({str(e) for e in listed.get("entries") or []})


async def reopen(org: str, erasure_id: str) -> None:
    """Clear a saga's abandonment: a run of it checkpointed `in_progress` after it."""
    await pg.execute(
        "UPDATE loom.erasure_ledger SET abandoned_at = NULL "
        "WHERE org = $1 AND id = $2 AND abandoned_at IS NOT NULL",
        org,
        UUID(erasure_id),
    )


async def abandon(org: str, erasure_id: str, at: datetime) -> None:
    """Mark a saga abandoned (out of attempts): no reconcile runs it, and one of ClickHouse
    restored to before the abandonment leaves it to the recovery worker (`still_open`), or
    names it for a new request once it was requested before the days the worker resumes
    (`past_recovery`). Its list of the shared heads it removed is emptied, as a completion
    empties it."""
    await pg.execute(
        "UPDATE loom.erasure_ledger SET abandoned_at = $3, shared_erased = '{}' "
        "WHERE org = $1 AND id = $2 AND completed_at IS NULL AND abandoned_at IS NULL",
        org,
        UUID(erasure_id),
        as_aware_utc(at),
    )


# Where `backfill` reads ClickHouse's ledger from next: (requested_at, id). It lives in
# this process, not in the store as worker cursors do, because losing it costs only a
# re-read: every copy is an idempotent upsert, so a restart, a lease handover or two
# copies at once walk the ledger again from its start and write the same rows.
_cursor: tuple[datetime, str] | None = None


def _move_cursor(rows: Sequence[Mapping[str, Any]], limit: int) -> None:
    """On past a full page; back to the start after a short one."""
    global _cursor
    _cursor = (rows[-1]["requested_at"], str(rows[-1]["id"])) if len(rows) == limit else None


async def backfill(limit: int, *, ch: _CHClient | None = None) -> int:
    """The next `limit` of ClickHouse's ledger rows (within LOOM_ERASURE_LEDGER_DAYS)
    copied in, with their terminal state and a user erasure's pin: the erasures only
    ClickHouse records (an earlier build's, or one a process of the previous build ran
    during a rolling upgrade), and a pin a row here lacks after a Postgres restore, or a
    commit lost, between the saga's record and its pin; then the terminal state of up to
    `limit` rows still open here after `_OPEN_CHECK_AFTER`, where ClickHouse records one.
    Returns how many rows it wrote.
    Leader-only: its writes are fenced by the workers election's term."""
    # Sequential: an abandonment a lagging replica still reads, copied here, would undo
    # the `reopen` of a saga that runs again.
    with sequential_reads():
        return await _copy(limit, ch or _default_client())


async def _copy(limit: int, ch: _CHClient) -> int:
    after_at, after_id = _cursor or (datetime(1970, 1, 1), "00000000-0000-0000-0000-000000000000")
    rows = await ch.query_all(
        _CH_ROWS
        + "WHERE requested_at > now() - toIntervalDay({days:UInt32}) AND "
        + LIVE_LEDGER
        + " AND (requested_at, id) > ({at:DateTime}, {id:UUID}) "
        "ORDER BY requested_at, id LIMIT {limit:UInt32}",
        params={
            "abandoned": ABANDONED_REASON_PREFIX,
            "days": settings.erasure_ledger_days,
            "at": to_naive_utc(after_at),
            "id": after_id,
            "limit": limit,
        },
    )
    _move_cursor(rows, limit)
    written = await _upsert(rows)
    open_ids = await pg.fetch(
        "SELECT id FROM loom.erasure_ledger WHERE completed_at IS NULL AND abandoned_at IS NULL "
        "AND requested_at < now() - $1::interval ORDER BY requested_at LIMIT $2",
        _OPEN_CHECK_AFTER,
        limit,
    )
    if open_ids:
        ended = await ch.query_all(
            _CH_ROWS
            + "WHERE id IN {ids:Array(UUID)} AND status IN ('completed', 'failed') AND "
            + LIVE_LEDGER,
            params={"abandoned": ABANDONED_REASON_PREFIX, "ids": [r["id"] for r in open_ids]},
        )
        written += await _upsert(ended)
    return written


def _pin_json(row: Mapping[str, Any]) -> str | None:
    """`_kept_pin` as one JSON array, which `_upsert` and the offline switch's ledger copy
    decode in order: an array of arrays of different lengths is no Postgres array."""
    pin = _kept_pin(row)
    return None if pin is None else json.dumps(pin)


# The columns `_upsert` copies as they are, in the order of its arrays; the pin follows
# them as `pin`, decoded into `person_hashes`.
_COPIED = ", ".join((*_COLUMNS, "detail"))


async def _upsert(rows: Sequence[Mapping[str, Any]]) -> int:
    """ClickHouse's `rows` written here: a terminal state fills an open row, a completion
    replaces an abandonment, a privacy mark is promoted, a namespace erasure's `detail`
    fills an empty one, so a row copied before its saga recorded it keeps the plan a
    replay after a ClickHouse restore runs by, and a user erasure's pin fills a row that
    has none, so that replay keys the person hashes its saga pinned."""
    if not rows:
        return 0
    cols = [[r[c] for r in rows] for c in _COLUMNS]
    done = await pg.execute(
        f"INSERT INTO loom.erasure_ledger AS l ({_COPIED}, person_hashes) "
        f"SELECT {_COPIED}, "
        "CASE WHEN pin IS NOT NULL THEN ARRAY(SELECT h FROM jsonb_array_elements_text(pin::jsonb) "
        "WITH ORDINALITY AS e(h, n) ORDER BY n) END "
        "FROM unnest($1::text[], $2::uuid[], $3::text[], $4::text[], $5::bool[], "
        "$6::text[], $7::text[], $8::timestamptz[], $9::timestamptz[], $10::timestamptz[], "
        f"$11::bool[], $12::text[], $13::text[]) AS c({_COPIED}, pin) "
        f"WHERE {election_fence.fence(14, 15)} "
        "ON CONFLICT (org, id) DO UPDATE SET "
        "completed_at = COALESCE(l.completed_at, EXCLUDED.completed_at), "
        "abandoned_at = CASE WHEN COALESCE(l.completed_at, EXCLUDED.completed_at) IS NULL "
        "THEN COALESCE(l.abandoned_at, EXCLUDED.abandoned_at) END, "
        f"{_CONFLICT_SET} WHERE {_CONFLICT_WHEN} OR "
        "(l.completed_at IS NULL AND (EXCLUDED.completed_at IS NOT NULL "
        "OR (l.abandoned_at IS NULL AND EXCLUDED.abandoned_at IS NOT NULL)))",
        cols[0],
        [UUID(str(v)) for v in cols[1]],
        cols[2],
        cols[3],
        [bool(v) for v in cols[4]],
        [str(v or "") for v in cols[5]],
        [str(v or "normal") for v in cols[6]],
        [as_aware_utc(v) for v in cols[7]],
        [as_aware_utc(v) for v in cols[8]],
        [as_aware_utc(v) for v in cols[9]],
        [bool(v) for v in cols[10]],
        [_kept_detail(r) for r in rows],
        [_pin_json(r) for r in rows],
        *election_fence.fence_args(),
    )
    return int(done.split()[-1])


async def completed_since(point: datetime) -> list[dict[str, Any]]:
    """The erasures that completed after `point`, oldest request first: those a restore
    of ClickHouse to `point` undid. From the point's whole second: a row copied from
    ClickHouse's ledger keeps whole seconds, and running again one that completed just
    before the point changes nothing its steps did not."""
    return await _rows("completed_at >= date_trunc('second', $1::timestamptz)", point)


# The day between a reconcile and the first pass of the recovery worker over what the
# reconcile left to it: an erasure is left to the worker only while the worker's reads
# (`ledger.LIVE_LEDGER`) still take its request that day later.
_RECOVERY_MARGIN_DAYS = 1  # not a setting: the two bounds of `_RESUMED` are derived from it
# An erasure a restore of ClickHouse to $1 left unended: with no terminal state, or
# abandoned from the whole second of $1 on, the margin `completed_since` gives a completion.
_UNENDED_SINCE = (
    "completed_at IS NULL AND (abandoned_at IS NULL "
    "OR abandoned_at >= date_trunc('second', $1::timestamptz))"
)
# One requested within the days the recovery worker resumes, a session erasure's being
# fewer, less the margin, as elapsed hours: each bound then sits a day inside the worker's
# whatever the time zone of the session. The hours are in the text: `_rows` binds times
# alone.
_RESUMED = (
    f"requested_at > now() - interval '{(LIVE_LEDGER_DAYS - _RECOVERY_MARGIN_DAYS) * 24} hours' "
    "AND (scope_type <> 'session' OR requested_at > now() - "
    f"interval '{(SESSION_ROW_LIVE_DAYS - _RECOVERY_MARGIN_DAYS) * 24} hours')"
)


async def still_open(point: datetime) -> list[dict[str, Any]]:
    """The erasures a reconcile of ClickHouse restored to `point` leaves to the recovery
    worker, oldest request first: those with no terminal state (a saga running, or
    awaiting its recovery) and those abandoned from the point's whole second on, of
    either kind the ones requested within the days the worker still resumes (`_RESUMED`)."""
    return await _rows(f"{_UNENDED_SINCE} AND {_RESUMED}", point)


async def past_recovery(point: datetime) -> list[dict[str, Any]]:
    """The rest of the erasures with no terminal state or abandoned from the whole second
    of `point` on, oldest request first: those requested before the days the recovery
    worker resumes, which a reconcile of ClickHouse restored to `point` names for a new
    request. Read after `still_open`, and each bound moves with the store's clock alone, so
    one whose request crosses a bound between the two reads is in both lists and never in
    neither."""
    return await _rows(f"{_UNENDED_SINCE} AND NOT ({_RESUMED})", point)


async def uncompleted_scopes() -> list[Any]:
    """The scope of every erasure not completed, an abandoned one included: what a
    one-time step of the first Postgres-mode boot leaves out (`scopes.unfinished`)."""
    return await pg.fetch(
        "SELECT org, scope_type, scope_value FROM loom.erasure_ledger WHERE completed_at IS NULL"
    )


async def open_namespace_scopes_on(conn: Any, org: str, namespace: str, limit: int) -> list[Any]:
    """Up to `limit` of the org's unfinished erasures, on the caller's transaction, whose
    scope is not a user's, a session's or a speaker's (none deletes a collection-owned row:
    a speaker saga's later writes go through the suppressor) and may
    name `namespace`: a namespace list is judged by the caller, and an unknown scope type
    is returned."""
    return list(
        await conn.fetch(
            "SELECT scope_type, scope_value FROM loom.erasure_ledger "
            "WHERE org = $1 AND completed_at IS NULL AND abandoned_at IS NULL "
            "AND scope_type NOT IN ('user_id', 'session', 'speaker') "
            "AND (scope_type <> 'namespace' OR scope_value = $2) "
            "LIMIT $3",
            org,
            namespace,
            limit,
        )
    )


# The org's erasures a reader that started at $2 is fenced by: every row with no completion
# (an abandoned one too) and each completed since, the two ranges the index
# `erasure_ledger_unfinished` holds them in. A session saga deletes only raw turns, which no
# fenced reader serves.
_UNFINISHED = (
    "org = $1 AND scope_type <> 'session' AND (completed_at IS NULL OR completed_at >= $2)"
)


# The erasures of `_UNFINISHED` ($1, $2) that may reach a row of the namespace $4: its own,
# the user scopes of $5 (of every user for NULL), and every other scope; an abandoned one
# left out when $3.
_REACHING = (
    f"SELECT id::text AS erasure_id, scope_type, {PG_FENCE_SCOPE_VALUE} AS scope_value "
    f"FROM loom.erasure_ledger WHERE {_UNFINISHED} "
    "AND NOT ($3 AND abandoned_at IS NOT NULL) "
    "AND ((scope_type = 'namespace' AND scope_value = $4) "
    "OR (scope_type = 'user_id' AND ($5::text IS NULL OR scope_value = $5)) "
    "OR scope_type NOT IN ('namespace', 'user_id'))"
)


def _since(since_s: int, margin_s: int) -> datetime:
    """The instant a fence reads from: `since_s` (seconds) less the clock margin."""
    return datetime.fromtimestamp(since_s - margin_s, UTC)


async def unfinished_since(
    org: str, since_s: int, margin_s: int, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """The org's erasures, a session's aside, that had not finished by `since_s`:
    running, abandoned, or completed after `since_s - margin_s`, at most `limit` of them
    (every one for None). Each row has `erasure_id`, `scope_type`, `scope_value` and
    `state`: `completed`, `failed` for an abandoned one, else `in_progress`."""
    rows = await pg.fetch(
        f"SELECT id::text AS erasure_id, scope_type, {PG_FENCE_SCOPE_VALUE} AS scope_value, CASE "
        "WHEN completed_at IS NOT NULL THEN 'completed' "
        "WHEN abandoned_at IS NOT NULL THEN 'failed' ELSE 'in_progress' END AS state "
        f"FROM loom.erasure_ledger WHERE {_UNFINISHED} LIMIT $3",
        org,
        _since(since_s, margin_s),
        limit,
    )
    return [dict(r) for r in rows]


async def unfinished_reaching(
    org: str,
    namespace: str,
    user_id: str | None,
    since_s: int,
    margin_s: int,
    *,
    skip_abandoned: bool = False,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """The erasures `unfinished_since` reads that may reach a row of `namespace`: its own,
    the user scopes of `user_id` (of every user for None), and every other scope, which
    the caller parses (namespace lists). `skip_abandoned` leaves out an abandoned one.
    Each row has `erasure_id`, `scope_type` and `scope_value`. A caller inside a transaction
    passes its connection (`conn`), so it waits for no second one."""
    fetch = conn.fetch if conn is not None else pg.fetch
    rows = await fetch(
        _REACHING,
        org,
        _since(since_s, margin_s),
        skip_abandoned,
        namespace,
        user_id,
    )
    return [dict(r) for r in rows]


async def unfinished_reaching_on(
    conn: Any,
    org: str,
    namespace: str,
    user_id: str | None,
    since_s: int,
    margin_s: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Up to `limit` of the erasures `unfinished_reaching` reads, an abandoned one
    included, on the caller's transaction."""
    rows = await conn.fetch(
        f"{_REACHING} LIMIT $6",
        org,
        _since(since_s, margin_s),
        False,
        namespace,
        user_id,
        limit,
    )
    return [dict(r) for r in rows]


async def open_namespace_erasures(org: str) -> list[dict[str, Any]]:
    """The org's namespace and namespace-list erasures with no terminal state: running, or
    awaiting the recovery worker or a restore's replay, which the deployment does not
    start before. Within the days the recovery worker resumes (`ledger.LIVE_LEDGER`), as
    ClickHouse's read. Each row has `scope_type` and `scope_value`."""
    rows = await pg.fetch(
        "SELECT scope_type, scope_value FROM loom.erasure_ledger "
        "WHERE org = $1 AND completed_at IS NULL AND abandoned_at IS NULL "
        "AND scope_type IN ('namespace', 'namespace_list') "
        "AND requested_at > now() - make_interval(days => $2)",
        org,
        LIVE_LEDGER_DAYS,
    )
    return [dict(r) for r in rows]


async def _rows(where: str, *args: Any) -> list[dict[str, Any]]:
    rows = await pg.fetch(
        f"SELECT {', '.join(_COLUMNS)}, pg_steps, person_hashes, detail FROM loom.erasure_ledger "
        f"WHERE {where} "
        "ORDER BY requested_at, org, id",
        *[as_aware_utc(a) for a in args],
    )
    return [dict(r) for r in rows]


async def sweep(limit: int) -> int:
    """Delete up to `limit` rows requested more than LOOM_ERASURE_LEDGER_DAYS ago, an
    unfinished one (running or abandoned) only once ClickHouse's ledger TTL would drop it:
    ClickHouse's fences hold on such a row until then. Leader-only: fenced by the workers
    election's term."""
    n = await pg.fetchval(
        "WITH gone AS (DELETE FROM loom.erasure_ledger WHERE ctid IN ("
        "  SELECT ctid FROM loom.erasure_ledger "
        "  WHERE requested_at < now() - make_interval(days => $1) "
        "  AND (completed_at IS NOT NULL OR requested_at < now() - make_interval(days => $3)) "
        f"  AND {election_fence.fence(4, 5)} "
        "  ORDER BY requested_at LIMIT $2 FOR UPDATE SKIP LOCKED) RETURNING 1) "
        "SELECT count(*) FROM gone",
        settings.erasure_ledger_days,
        limit,
        LEDGER_TTL_DAYS,
        *election_fence.fence_args(),
    )
    return int(n)
