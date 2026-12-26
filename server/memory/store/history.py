"""Version history of loom.memory, read from the append-only mirror
loom.memory_versions: one key's history, rollback diffs and historical rows.
The in-place redaction of a version lives in `redaction`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import label_scope, pg
from server.core.ch import decision_reads, own_write_reads, sequential_reads
from server.core.datetimes import to_naive_utc_second
from server.core.hashing import clickhouse_row_value, hash_text, served_content_sha256
from server.core.naming import named
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_and
from server.memory.domain.protection import protected_sql
from server.memory.store import pg_memory
from server.memory.store.past_time import fenced_and
from server.memory.store.rows import (
    MEMORY_PERSISTED_COLS,
    Identity,
    IdentityKey,
    MemoryRow,
    _hydrate,
    identity_key,
)
from server.memory.store.sql import _SEQUENTIAL, read_your_writes_enabled


@dataclass(frozen=True, slots=True)
class HistoryVersion:
    """One version of a key as `list_history` reads it; `value` is the stored
    text ('' when the value read found none) and `value_json` the version's JSON
    column as ClickHouse holds it, which with the text gives the value a ClickHouse
    head serves (`clickhouse_row_value`)."""

    memory_id: str
    version: int
    value: Any
    confidence: Any
    source_trace: Any
    pinned: Any
    created_at: Any
    updated_at: Any
    expires_at: Any
    tombstoned_at: Any
    redacted_at: Any
    redaction_reason: Any
    actor: str
    source_class: str
    agent: str
    user_id: str
    session_id: str
    status: str
    conflict_with: tuple[str, ...]
    tags: tuple[str, ...]
    sensitivity: str
    verified_at: Any
    verified_by: str
    verified_sha256: str
    confirmed_at: Any
    lock_mode: str
    lock_reason: str
    lock_until: Any
    # The world span the version states, the time its text anchors to, and when a
    # judged retirement took effect.
    valid_at: Any = None
    valid_to: Any = None
    temporal_anchor: Any = None
    invalid_at: Any = None
    # The reason `memory.reject` or a rejected proposal stored; '' when none.
    rejection_reason: str = ""
    # The next version of the key the history lists; None for the newest.
    next_version: int | None = None
    value_json: str = ""
    # Where the version is stored (its target, or the target's derived shadow) and its
    # label columns, each None when the read did not select it: what the run's record of
    # the read takes (`request_work.note_served_row`).
    namespace: str = ""
    label_set_id: int | None = None
    reach_removed: tuple[str, ...] | None = None

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> HistoryVersion:
        return cls(
            memory_id=str(r.get("memory_id") or ""),
            version=int(r.get("version") or 0),
            value=r.get("value", ""),
            confidence=r.get("confidence"),
            source_trace=r.get("source_trace"),
            pinned=r.get("pinned"),
            created_at=r.get("created_at"),
            updated_at=r.get("updated_at"),
            expires_at=r.get("expires_at"),
            tombstoned_at=r.get("tombstoned_at"),
            redacted_at=r.get("redacted_at"),
            redaction_reason=r.get("redaction_reason"),
            actor=str(r.get("actor") or ""),
            # Required: a statement that left the column out would read as trusted.
            source_class=str(r["source_class"]),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or "-"),
            session_id=str(r.get("session_id") or "-"),
            status=str(r.get("status") or "active"),
            conflict_with=tuple(str(c) for c in r.get("conflict_with") or ()),
            tags=tuple(r.get("tags") or ()),
            sensitivity=str(r.get("sensitivity") or ""),
            verified_at=r.get("verified_at"),
            verified_by=str(r.get("verified_by") or ""),
            verified_sha256=str(r.get("verified_sha256") or ""),
            confirmed_at=r.get("confirmed_at"),
            lock_mode=str(r.get("lock_mode") or ""),
            lock_reason=str(r.get("lock_reason") or ""),
            lock_until=r.get("lock_until"),
            valid_at=r.get("valid_at"),
            valid_to=r.get("valid_to"),
            temporal_anchor=r.get("temporal_anchor"),
            invalid_at=r.get("invalid_at"),
            rejection_reason=str(r.get("rejection_reason") or ""),
            # leadInFrame answers 0 past the last row
            next_version=int(r.get("_next") or 0) or None,
            value_json=str(r.get("value_json") or ""),
            namespace=str(r.get("namespace") or ""),
            label_set_id=int(r["label_set_id"] or 0) if "label_set_id" in r else None,
            reach_removed=(
                tuple(str(e) for e in r["reach_removed"] or ()) if "reach_removed" in r else None
            ),
        )


@dataclass(frozen=True, slots=True)
class HistoryTarget:
    """The identity of one version of a memory: the key a redaction of it acts on."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    version: int
    org: str
    memory_id: str
    content_sha256: str  # the hash of the version's text, which its search rows carry too
    # The hash of the value ClickHouse serves for the version, which a promotion copies: an
    # object without its null members. '' for a redacted version, whose value is gone, and
    # when the read had no value (the journal's).
    served_sha256: str = ""
    tags: tuple[str, ...] = ()
    redacted_at: str | None = None
    expires_at: str | None = None
    source_trace: str = ""  # names the review candidate an accepted draft came from
    # None when the store does not hold it: a journal revision whose payload was cleared
    # names neither its type nor its tags.
    memory_type: str | None = ""
    # The version's label columns, which decide who may read it (`label_scope.admits`).
    input_namespaces: tuple[str, ...] = ()
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> HistoryTarget:
        return cls(
            org=str(r.get("org") or ""),
            memory_id=str(r.get("memory_id") or ""),
            namespace=str(r.get("namespace") or ""),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or ""),
            session_id=str(r.get("session_id") or ""),
            memory_key=str(r.get("memory_key") or ""),
            version=int(r.get("version") or 0),
            content_sha256=str(r.get("content_sha256") or ""),
            served_sha256=""
            if r.get("redacted_at")
            else served_content_sha256(clickhouse_row_value(r)),
            tags=tuple(r.get("tags") or ()),
            redacted_at=str(r["redacted_at"]) if r.get("redacted_at") else None,
            expires_at=str(r["expires_at"]) if r.get("expires_at") is not None else None,
            source_trace=str(r.get("source_trace") or ""),
            memory_type=r.get("memory_type", ""),
            input_namespaces=tuple(r.get("input_namespaces") or ()),
            label_set_id=int(r.get("label_set_id") or 0),
            reach_removed=tuple(r.get("reach_removed") or ()),
        )


# Every persisted column but the version stamp, `entities` and the idempotency key, which
# only the keyed version holds; `content_sha256` stands in for the value, which the version
# list does not read.
_SAME_STATE_COLS = tuple(
    c
    for c in MEMORY_PERSISTED_COLS
    if c not in ("version", "entities", "value", "value_json", "client_op_id")
)
_STATE_HASH = f"cityHash64(tuple({', '.join(_SAME_STATE_COLS)}))"


# The columns of a version `HistoryVersion` reads, its value aside: its label columns too,
# since the key's versions in the target's derived shadow are listed beside its own.
_HISTORY_COLS = """memory_id, version, confidence, source_trace, pinned,
               created_at, updated_at, expires_at, tombstoned_at, redacted_at, redaction_reason,
               actor, source_class, agent, user_id, session_id, status, conflict_with, tags,
               sensitivity, verified_at, verified_by, verified_sha256, confirmed_at,
               lock_mode, lock_reason, lock_until,
               valid_at, valid_to, temporal_anchor, invalid_at, rejection_reason,
               namespace, label_set_id, reach_removed"""


async def list_history(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    limit: int = 100,
    after_ns: int | None = None,
    through_ns: int | None = None,
    below: int | None = None,
    without: Sequence[tuple[str, int]] = (),
    ch: _CHClient | None = None,
) -> list[HistoryVersion]:
    """Version history of one memory_key, newest-first, including
    tombstoned + redacted rows; entity-only re-emits are left out, and so is each
    version the namespace's label scope leaves out.

    `without` names (memory_id, version) pairs read as if they were never stored: no
    version is compared with one, and none is another's `next_version`.

    `after_ns` and `through_ns` keep the versions above the one and at or below the
    other, and `below` those under a version a page before ended at. The three apply
    after the re-emits are left out and each version is given the next one listed
    (`next_version`), so the first version of a period is still compared with the
    version before it, and its period ends at the next listed version whatever the
    page holds.

    Reads loom.memory_versions — the append-only mirror a materialized view
    fills on every INSERT into loom.memory — UNIONed with the
    live table's still-unmerged rows, deduplicated on (memory_id, version).
    loom.memory alone is ReplacingMergeTree(version): a background merge
    keeps only the head, so it cannot serve as the history."""
    ch = ch or _default_client()
    # Agent "*" reads the key's history under every writer, of a named user and
    # session, as get_by_key's wildcard does ('-' and '*' name none): a key another
    # client wrote has a history too; each row names its writer.
    # Each version is judged by its own label columns: both tables hold one row a version
    # (`LIMIT 1 BY` drops the repeat), so a version the request may not read is absent.
    params: dict[str, Any] = {}
    in_label = await label_scope.where(params, org=identity.org, targets=[identity.namespace])
    if identity.agent == "*":
        ident_where = f"""org = {{org:String}} AND {in_label}
          AND memory_key = {{k:String}}"""
        for column, param, value in (
            ("user_id", "u", identity.user_id),
            ("session_id", "s", identity.session_id),
        ):
            if named(value, wildcard=True):
                ident_where += f" AND {column} = {{{param}:String}}"
    else:
        ident_where = f"""org = {{org:String}} AND {in_label}
          AND agent = {{a:String}} AND user_id = {{u:String}}
          AND session_id = {{s:String}}
          AND memory_key = {{k:String}}"""
    # The version list is read without the value column (the union scans the
    # identity's whole history), then the values
    # of the listed versions alone — 13.6 MB → under 1 MB for eight versions.
    cols = _HISTORY_COLS
    params |= {
        "org": identity.org,
        "a": identity.agent,
        "u": identity.user_id,
        "s": identity.session_id,
        "k": memory_key,
        "limit": limit,
    }
    # A wildcard-agent history spans writers, never users outside the read scope.
    ident_where += scope_and(scope, params)
    if without:
        ident_where += " AND (memory_id, version) NOT IN {without:Array(Tuple(UUID, UInt64))}"
        params["without"] = [(m, int(v)) for m, v in without]
    page = ""
    for name, test, bound in (
        ("after_ns", "version > {after_ns:UInt64}", after_ns),
        ("through_ns", "version <= {through_ns:UInt64}", through_ns),
        ("below", "version < {below:UInt64}", below),
    ):
        if bound is not None:
            page += f" AND {test}"
            params[name] = int(bound)
    # A version that reads like the one before it, `entities` aside, is the entity
    # tagger's re-emit: a caller's write stamps `updated_at`, a re-emit carries it
    # forward. It is left out before the limit, so a run of them cannot hide an
    # older edit. Every other persisted column counts (_SAME_STATE_COLS).
    rows = await ch.query_all(
        f"""
        SELECT {cols}, _next
        FROM (
        SELECT {cols},
               leadInFrame(version) OVER (
                   PARTITION BY agent, user_id, session_id ORDER BY version
                   ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS _next
        FROM (
            SELECT *,
                   lagInFrame(_state) OVER w AS _prev_state,
                   row_number() OVER w AS _n
            FROM (
                SELECT * FROM (
                    SELECT {cols}, content_sha256, {_STATE_HASH} AS _state
                    FROM loom.memory_versions WHERE {ident_where}
                    UNION ALL
                    SELECT {cols}, content_sha256, {_STATE_HASH} AS _state
                    FROM loom.memory WHERE {ident_where}
                )
                LIMIT 1 BY memory_id, version
            )
            WINDOW w AS (PARTITION BY memory_id ORDER BY version
                         ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
        )
        WHERE NOT (_n > 1 AND content_sha256 != '' AND _state = _prev_state)
        )
        WHERE true{page}
        ORDER BY version DESC
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )
    if not rows:
        return []
    values = await ch.query_all(
        f"""
        SELECT memory_id, version, value, value_json
        FROM (
            SELECT memory_id, version, value, toString(value_json) AS value_json
            FROM loom.memory_versions
            WHERE {ident_where} AND version IN {{vs:Array(UInt64)}}
            UNION ALL
            SELECT memory_id, version, value, toString(value_json) AS value_json
            FROM loom.memory
            WHERE {ident_where} AND version IN {{vs:Array(UInt64)}}
        )
        LIMIT 1 BY memory_id, version
        """,
        params={**params, "vs": [int(r["version"]) for r in rows]},
    )
    # Keyed on (memory_id, version): a namespace-wide read spans
    # several writers' rows of the key.
    by_row = {(str(v["memory_id"]), int(v["version"])): v for v in values}
    out = []
    for r in rows:
        v = by_row.get((str(r["memory_id"]), int(r["version"]))) or {}
        out.append(
            HistoryVersion.from_row(
                {**r, "value": v.get("value", ""), "value_json": v.get("value_json", "")}
            )
        )
    return out


async def versions_by_hashes(
    identity: Identity, memory_key: str, hashes: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, HistoryVersion]:
    """content hash -> the newest version of the key holding it, with its value: the texts
    a decision's review records name by hash. A hash no version holds any longer
    (deleted by a purge, an erasure or a mutation), or only versions the namespace's label
    scope leaves out, is absent."""
    wanted = sorted({h for h in hashes if h})
    if not wanted:
        return {}
    params: dict[str, Any] = {
        "org": identity.org,
        "a": identity.agent,
        "u": identity.user_id,
        "s": identity.session_id,
        "k": memory_key,
        "hashes": wanted,
    }
    in_label = await label_scope.where(params, org=identity.org, targets=[identity.namespace])
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT {_HISTORY_COLS}, value, toString(value_json) AS value_json, content_sha256
        FROM loom.memory_versions FINAL
        WHERE org = {{org:String}} AND {in_label} AND agent = {{a:String}}
          AND user_id = {{u:String}} AND session_id = {{s:String}} AND memory_key = {{k:String}}
          AND content_sha256 IN {{hashes:Array(String)}}
        ORDER BY version DESC
        LIMIT 1 BY content_sha256
        """,
        params=params,
    )
    return {hash_text(r["content_sha256"]): HistoryVersion.from_row(r) for r in rows}


async def key_versions(
    org: str, namespace: str, memory_key: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The newest `limit` versions of `memory_key` under every identity, newest first: each
    one's version, status and creation time (`memory.backlinks`). Each version is judged by
    its own label columns, as `list_history` judges them, so one the namespace's label scope
    leaves out is absent."""
    params: dict[str, Any] = {"org": org, "k": memory_key, "lim": limit}
    in_label = await label_scope.where(params, org=org, targets=[namespace])
    return await (ch or _default_client()).query_all(
        "SELECT version, status, toString(created_at) AS created_at FROM loom.memory_versions "
        f"WHERE org = {{org:String}} AND {in_label} AND memory_key = {{k:String}} "
        "ORDER BY version DESC LIMIT {lim:UInt32}",
        params,
    )


async def find_history_target(
    org: str,
    memory_id: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> HistoryTarget | None:
    """The row of `(memory_id, version)`, or None when there is none (a version that does
    not exist scrubs nothing): the key a redaction of it acts on, and its label columns,
    read with no label condition. A namespace restored from another, or into itself under
    another agent, keeps the id under other keys and fresh versions, so the version names
    one row. Under the Postgres authority it is read from the journal, so a version not yet
    delivered to ClickHouse is redacted too, then from ClickHouse, which holds every
    version past the journal's horizon, without a sequential read."""
    ch = ch or _default_client()
    if pg.enabled():
        row = await pg_memory.history_target(org, memory_id, version)
        if row is not None:
            return HistoryTarget.from_row(row)
        return await _delivered_target(org, memory_id, version, ch)
    with sequential_reads():
        return await _delivered_target(org, memory_id, version, ch)


async def copy_traces(
    key: IdentityKey, memory_id: str, first: int, last: int, *, ch: _CHClient | None = None
) -> set[str]:
    """The source traces of the versions of `memory_id` on `key` from `first` to `last`: a
    redaction's later copies (`redaction_lineage.later_copies`), a contiguous run of the
    key's versions, in one read per store whatever their number. Read as
    `find_history_target` reads a version: under the Postgres authority from the journal and
    from ClickHouse."""
    ch = ch or _default_client()
    if pg.enabled():
        journal = await pg_memory.copy_traces(key, memory_id, first, last)
        return journal | await _delivered_traces(key, memory_id, first, last, ch)
    with sequential_reads():
        return await _delivered_traces(key, memory_id, first, last, ch)


async def _delivered_traces(
    key: IdentityKey, memory_id: str, first: int, last: int, ch: _CHClient
) -> set[str]:
    """`copy_traces` over ClickHouse's rows."""
    org, namespace, agent, user_id, session_id, memory_key = key
    at = (
        "org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}"
        " AND user_id = {u:String} AND session_id = {sid:String}"
        " AND memory_key = {key:String} AND memory_id = {mid:UUID}"
        " AND version BETWEEN {first:UInt64} AND {last:UInt64}"
    )
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT source_trace FROM (
            SELECT source_trace FROM loom.memory_versions WHERE {at}
            UNION ALL
            SELECT source_trace FROM loom.memory WHERE {at}
        )
        """,
        params={
            "org": org,
            "ns": namespace,
            "agent": agent,
            "u": user_id,
            "sid": session_id,
            "key": memory_key,
            "mid": memory_id,
            "first": first,
            "last": last,
        },
    )
    return {str(r["source_trace"] or "") for r in rows}


async def _delivered_target(
    org: str, memory_id: str, version: int, ch: _CHClient
) -> HistoryTarget | None:
    """`find_history_target` over ClickHouse's rows."""
    cols = (
        "org, memory_id, namespace, agent, user_id, session_id, memory_key, version, "
        "toStringCutToZero(content_sha256) AS content_sha256, tags, redacted_at, expires_at, "
        "source_trace, memory_type, input_namespaces, label_set_id, reach_removed, "
        "value, toString(value_json) AS value_json"
    )
    at = "org = {org:String} AND memory_id = {mid:UUID} AND version = {v:UInt64}"
    r = await ch.query_one(
        f"""
        SELECT org, toString(memory_id) AS memory_id, namespace, agent, user_id, session_id,
               memory_key, version, content_sha256, tags, redacted_at, expires_at,
               source_trace, memory_type, input_namespaces, label_set_id, reach_removed,
               value, value_json
        FROM (
            SELECT {cols} FROM loom.memory_versions WHERE {at}
            UNION ALL
            SELECT {cols} FROM loom.memory WHERE {at}
        )
        ORDER BY isNotNull(redacted_at) DESC
        LIMIT 1
        """,
        params={"org": org, "mid": memory_id, "v": version},
    )
    return None if r is None else HistoryTarget.from_row(r)


# The end of a row's retention window of `{days:UInt32}` days, and the epoch second
# `{now_s:UInt32}` it is tested at. Both are bound: every statement of a request tests
# the same instant, the one its handler refused an earlier `as_of` against.
_WINDOW_END = "created_at + INTERVAL {days:UInt32} DAY"
_WINDOW_NOW = "toDateTime({now_s:UInt32}, 'UTC')"
RETAINED_SQL = f" AND {_WINDOW_END} > {_WINDOW_NOW}"


async def rollback_change_rows(
    org: str,
    namespace: str,
    version_at: int,
    *,
    memory_keys: list[str] | None = None,
    limit: int = 5000,
    retention_days: int | None = None,
    now_s: int = 0,
    keep_protected: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Keys whose head now differs from their head as of `version_at`.

    FULL OUTER JOIN of the live heads (loom.memory FINAL) with the highest
    version ≤ version_at per key (loom.memory_versions). A side with no row
    reads as version 0 (join_use_nulls=0). Returns up to `limit + 1` rows so
    the caller can tell truncation from an exact fit. Rows where both
    versions agree are excluded in SQL. `retention_days` is the retention
    window in force on the namespace's memory, tested at the epoch second
    `now_s`: a version past it is not read, whether or not a merge has
    removed its row. A head first written longer ago than the window is
    excluded when the history holds no version of its key at or before
    `version_at`, or when the head's own version is at or before it: the
    window removed the versions that would say whether the head changed.
    With `keep_protected`, a head only a person may change is marked
    (`protected_now`), comes after every other key, so that no page is full of
    keys the caller leaves, and is counted on each row over all of them
    (`protected`)."""
    ch = ch or _default_client()
    key_filter = " AND memory_key IN {keys:Array(String)}" if memory_keys else ""
    params: dict[str, Any] = {"org": org, "ns": namespace, "v": version_at, "lim": limit + 1}
    if memory_keys:
        params["keys"] = list(memory_keys)
    kept = retained = ""
    if retention_days:
        # The history may hold a later life of the head's key and not the head's own
        # version. A key with no head reads as `version_now` 0 and stays in the plan.
        kept = f""" AND NOT ({_WINDOW_END} <= {_WINDOW_NOW}
              AND (version_at = 0 OR version_now BETWEEN 1 AND {{v:UInt64}}))"""
        retained = RETAINED_SQL
        params |= {"days": int(retention_days), "now_s": int(now_s)}
    protected_now, protected = "0", "0"
    if keep_protected:
        protected_now, protected = protected_sql(), "sum(protected_now) OVER ()"
    return await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key,
               version_now, tombstoned_now, version_at,
               protected_now, {protected} AS protected
        FROM (
            SELECT agent, user_id, session_id, memory_key,
                   version AS version_now,
                   toUInt8(tombstoned_at IS NOT NULL) AS tombstoned_now,
                   toUInt8({protected_now}) AS protected_now,
                   created_at
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}{key_filter}
        ) AS now
        FULL OUTER JOIN (
            SELECT agent, user_id, session_id, memory_key,
                   max(version) AS version_at
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND version <= {{v:UInt64}}{key_filter}{retained}
            GROUP BY agent, user_id, session_id, memory_key
        ) AS at USING (agent, user_id, session_id, memory_key)
        WHERE version_now != version_at{kept}
        ORDER BY protected_now, memory_key, agent, user_id, session_id
        LIMIT {{lim:UInt32}}
        SETTINGS join_use_nulls = 0
        """,
        params=params,
    )


async def fetch_version_rows(
    org: str,
    namespace: str,
    pairs: list[tuple[str, int]],
    *,
    sequential: bool = False,
    ch: _CHClient | None = None,
) -> list[MemoryRow]:
    """The exact historical rows for (memory_key, version) pairs, hydrated
    so build_memory_version_row can re-emit them as new heads. `sequential` reads with
    sequential consistency, for a row another read just saw committed."""
    if not pairs:
        return []
    ch = ch or _default_client()
    settings = _SEQUENTIAL if sequential and read_your_writes_enabled() else ""
    # Bound a slice at a time: one parameter holds as many pairs as a form field does.
    # `value_json` as JSON text, the form the insert of a re-emitted row parses: the
    # client decodes the bare JSON column into a dict.
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT * REPLACE (toString(value_json) AS value_json) FROM loom.memory_versions FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (memory_key, version) IN {{pairs:Array(Tuple(String, UInt64))}}
        {settings}
        """,
        {"org": org, "ns": namespace, "pairs": [(k, int(v)) for k, v in pairs]},
        "pairs",
    )
    return [_hydrate(r) for r in rows]


async def status_before(
    row: MemoryRow, *, skipping: tuple[str, ...], ch: _CHClient | None = None
) -> str:
    """The status of `row`'s key before `row.version`, skipping versions whose status is in
    `skipping`: an Undo of a retirement passes over `superseded` and a by-id tombstone's
    `tombstoned`, a restore of a by-id tombstone over `tombstoned` alone; empty when none.
    The key is matched with the memory id: a namespace restored into itself under another
    agent holds the id under another key. Under Postgres it is read from the journal, since
    ClickHouse's history may still lack a revision whose publication is owed, and from
    ClickHouse's history without a sequential read when the journal's answer may have older
    revisions dropped above it (`pg_memory.status_before`): the newer of the two answers."""
    key = identity_key(row)
    ch = ch or _default_client()
    if not pg.enabled():
        found = await _status_before(key, row, skipping, _SEQUENTIAL, ch)
        return found[1] if found else ""
    journal = await pg_memory.status_before(
        key, str(row.memory_id), int(row.version), skipping=skipping
    )
    if journal is not None and journal[2]:
        return journal[1]
    delivered = await _status_before(key, row, skipping, "", ch)
    newest = max((f[:2] for f in (journal, delivered) if f), default=None)
    return newest[1] if newest else ""


async def _status_before(
    key: IdentityKey, row: MemoryRow, skipping: tuple[str, ...], settings: str, ch: _CHClient
) -> tuple[int, str] | None:
    """`status_before` over ClickHouse's history: the version and status found."""
    org, namespace, agent, user_id, session_id, memory_key = key
    found = await ch.query_one(
        f"""
        SELECT version, status AS was FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND agent = {{a:String}}
          AND user_id = {{u:String}} AND session_id = {{s:String}}
          AND memory_key = {{k:String}} AND memory_id = {{id:UUID}}
          AND version < {{version:UInt64}} AND status NOT IN {{skipping:Array(String)}}
        ORDER BY version DESC LIMIT 1
        {settings}
        """,
        params={
            "org": org,
            "ns": namespace,
            "a": agent,
            "u": user_id,
            "s": session_id,
            "k": memory_key,
            "id": str(row.memory_id),
            "version": int(row.version),
            "skipping": list(skipping),
        },
    )
    return (int(found["version"]), str(found["was"])) if found else None


async def revision_by_client_op(
    head: MemoryRow, key: str, *, since: int, ch: _CHClient | None = None
) -> tuple[int, str, str, dict[str, datetime | None]] | None:
    """The first revision of `head`'s memory from version `since` on that a keyed write
    recorded under idempotency key `key` (`client_op_id` "<key>.<body hash>",
    `idempotency.client_op_id`): its version, content hash, the body hash it recorded and
    its `valid_at` and `valid_to`; None when there is none. A decision statement read with
    sequential consistency: missing the revision would apply the write twice."""
    org, namespace, agent, user_id, session_id, memory_key = identity_key(head)
    prefix = f"{key}."
    ch = ch or _default_client()
    with own_write_reads(), decision_reads():
        found = await ch.query_one(
            """
            SELECT version, content_sha256, client_op_id, valid_at, valid_to
            FROM loom.memory_versions
            WHERE org = {org:String} AND namespace = {ns:String} AND agent = {a:String}
              AND user_id = {u:String} AND session_id = {s:String}
              AND memory_key = {k:String} AND memory_id = {id:UUID}
              AND version >= {since:UInt64} AND startsWith(client_op_id, {prefix:String})
            ORDER BY version LIMIT 1
            """,
            params={
                "org": org,
                "ns": namespace,
                "a": agent,
                "u": user_id,
                "s": session_id,
                "k": memory_key,
                "id": str(head.memory_id),
                "since": since,
                "prefix": prefix,
            },
        )
    if not found:
        return None
    recorded_hash = str(found["client_op_id"])[len(prefix) :]
    bounds = {
        name: None if found[name] is None else to_naive_utc_second(found[name])
        for name in ("valid_at", "valid_to")
    }
    return int(found["version"]), hash_text(found["content_sha256"]), recorded_hash, bounds


async def earliest_version_in_namespace(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters = WHOLE_NAMESPACE,
    fenced_users: Sequence[str] = (),
    retention_days: int | None = None,
    now_s: int = 0,
    ch: _CHClient | None = None,
) -> int:
    """Oldest version stamp the history holds for a namespace, inside `scope`; 0 when
    none. A rollback earlier than this would tombstone every key, so the handler
    refuses it, and passes the retention window in force (`retention_days`, tested at
    the epoch second `now_s`): a version past it is not read, as the plan reads none,
    so the answer is the same before and after a merge removes the row. A read of the
    past reports the stamp as the start of retained history, and leaves out what the
    fence of `fenced_users` drops (`fenced_and`): the users an erasure's fence holds,
    lowercased. A fact of the namespace's whole history, which a rollback acts on: it is
    read by the namespace's names alone, whatever version a reader may see."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    where = scope_and(scope, params) + fenced_and(fenced_users, params)
    if retention_days:
        where += RETAINED_SQL
        params |= {"days": int(retention_days), "now_s": int(now_s)}
    sql = f"""
        SELECT min(version) AS v FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/{where}
        """
    sql = await label_scope.filled(sql, params, org=org, targets=[namespace])
    row = await ch.query_one(sql, params=params)
    return int((row or {}).get("v") or 0)
