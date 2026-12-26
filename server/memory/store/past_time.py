"""The statements of a read of memory at a past record time or about a world time.

Content comes from `loom.memory_versions` alone: the versions of a key at or below a
record bound (`versions_at`) and one aggregate row over the key's whole range. The head
of the key is read only to decide whether its history may be served, in the statement
that reads the aggregate (`bounds_and_heads`), which also reads the namespace's
directory row for the retention window. One more statement reads the erasure ledger and
the sizes of the refusal probe (`ledger_and_sizes`). Every statement is bounded to the
caller's read scope and binds every value, and takes its namespace condition from
`label_scope` where the version it serves is decided. A key's versions are read by the
namespace's names alone, with their label columns, and the version that decides at the
bound is judged by them (`app.past_time.judge`): one the request may not read hides the
key, and the version below it does not answer in its place. A head, a holder's version
at the bound and the two versions a change compares are judged where the statement
resolves them, and a version read whole after the caller decided it on its own row. A
statement that only names keys or versions, or reads a fact of a key's whole history
(its newest version, whether any version is `high`), reads the names alone.

A list names its keys with one more statement (`scope_reduction`): one row a key of the
scope, in key order after a cursor, holding the head the history had at the record
bound. It reads without `FINAL` (measured at an eighth more time with it over 2,500,000
version rows and half again over 50,000: `tests/integration/test_past_time_list_scale.py`),
so it flags a key whose head version holds rows that differ and leaves that key to the
statements above, which do read with `FINAL`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import label_scope, pg
from server.core.ch import sequential_reads
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.label_scope import LabelScope
from server.core.past_time import settle_seconds
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.tag_sql import TagFilter, tag_where
from server.erasure.domain.ledger_sql import (
    FENCE_SCOPE_VALUE,
    UNFINISHED_REACHING,
    UNFINISHED_SINCE,
    unfinished_reaching_params,
)
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope, scope_and
from server.memory.domain.delete_marks import TRACE_BODY_SQL
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.past_time import CHANGE_LIVE_STATUSES
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import pg_memory
from server.memory.store import refusals as refusal_store
from server.memory.store.reads import SERVED_ROWS, WILDCARD_KEY_ORDER
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import _MEMORY_FINAL_PROJECTION, INDEX_SET_CAP, SERVED_VALUE

# not a setting: the most versions of one key the rule walks; a key with more is reported
# as cut when the walk runs off them
VERSIONS_PER_KEY = 256

# not a setting: the most namespaces one id's history is looked up in. The caller's reach
# is checked on each after the statement, so an id held by this many or more answers as
# one held by none: a cut list could leave out the namespace the caller reaches, or a
# second one it reaches
NAMESPACES_PER_ID = 16

# (agent, user_id, session_id, memory_key): one key of a namespace.
KeyId = tuple[str, str, str, str]
_KEY_COLS = "agent, user_id, session_id, memory_key"
# Where a statement takes the caller's read scope.
_SCOPE = "/*scope*/"
# One head a key, the one a read by key serves: a key may hold a head in the namespace
# and one in each shadow the request reads, as its history holds the versions of all.
_HEAD_BY_KEY = f"ORDER BY {_KEY_COLS}, {WILDCARD_KEY_ORDER} LIMIT 1 BY {_KEY_COLS}"

# The projection names the stored text by its table (`memory.value`), so the history's
# names it by its own.
_STORED_TEXT = "memory_versions.value"
_VERSION_PROJECTION = _MEMORY_FINAL_PROJECTION.replace(
    "FROM loom.memory FINAL", "FROM loom.memory_versions FINAL"
).replace("memory.value AS value_text", f"{_STORED_TEXT} AS value_text")

# The versions at or below the record bound, newest first: a primary-key range per key.
# Every predicate is on the sort key, so PREWHERE reads the value columns of the
# matching rows only. The namespace is read by its names alone, so a version the
# request may not read is held too, with its label columns: the caller judges the
# version that decides at the bound (`app.past_time.judge`), and a hidden one hides the
# key rather than give its place to the version below it.
_VERSIONS_SQL = (
    _VERSION_PROJECTION
    + """
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
          AND version <= {k:UInt64}
        ORDER BY version DESC
        LIMIT {per_key:UInt32} BY agent, user_id, session_id, memory_key
        """
)

# The same versions with the three value columns empty: the rule, the fence and the
# item fields read no text, so a walk of many keys leaves every version's text unread.
_TEXT_COLUMNS = _VERSION_PROJECTION[
    _VERSION_PROJECTION.index(SERVED_VALUE) : _VERSION_PROJECTION.index("confidence,")
]
_VERSIONS_NO_TEXT_SQL = _VERSIONS_SQL.replace(
    _TEXT_COLUMNS, "'' AS value, '' AS value_text, '' AS value_json,\n            "
)

# The same versions in one read for a caller that names the versions it serves: a row
# of `named` keeps its text and every other row's three value columns are empty.
_NAMED = (
    "(agent, user_id, session_id, memory_key, version)"
    " IN {named:Array(Tuple(String, String, String, String, UInt64))}"
)
_VERSIONS_NAMED_TEXT_SQL = _VERSIONS_SQL.replace(
    _TEXT_COLUMNS,
    f"""if({_NAMED}, {SERVED_VALUE}, '') AS value,
            if({_NAMED}, {_STORED_TEXT}, '') AS value_text,
            if({_NAMED}, toString(value_json), '') AS value_json,
            """,
)

# Whole versions by key and version: the text of the versions a page serves, which the
# caller decided and judged by their label columns, so the condition on each keeps them.
_VERSION_ROWS_SQL = (
    _VERSION_PROJECTION
    + """
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key, version)
              IN {ids:Array(Tuple(String, String, String, String, UInt64))}/*scope*/
        WHERE /*label*/
        """
)

# One row per key over its whole range, with no value column, read by the namespace's
# names: a fact of the key's whole history, so a hidden version still counts as
# `high`. `first_write` is the first write of the key's earliest retained life: a key
# deleted and written again carries a later `created_at` on its later versions. The
# two NULL columns are the head leg's, under names of their own: a select alias
# shadows the column of its name, and `tombstoned_at` here would make `last_delete`
# count nothing.
_BOUNDS_SQL = """
        SELECT 0 AS head, agent, user_id, session_id, memory_key,
               max(version) AS newest,
               maxIf(version, tombstoned_at IS NOT NULL) AS last_delete,
               minIf(version, version > {k:UInt64}) AS next_above,
               max(sensitivity = 'high') AS high,
               maxIf(version, startsWith(redaction_reason, {anonymized:String}))
                   AS anonymized_through,
               argMaxIf(redacted_at, version,
                        startsWith(redaction_reason, {anonymized:String})) AS anonymized_at,
               min(created_at) AS first_write,
               argMax((toStringCutToZero(content_sha256), status), version) AS newest_state,
               NULL AS head_tombstoned_at, NULL AS head_expires_at
        FROM loom.memory_versions
        WHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
        GROUP BY agent, user_id, session_id, memory_key
        """

# The head of each key, which decides whether its history may be served, in the columns
# of the bounds leg: `newest` is the head's version and `first_write` its `created_at`. A
# head the request may not read is absent, so its key is dropped, and of a key's heads in
# the namespace and the shadows the request reads the leg keeps one (`_HEAD_BY_KEY`).
_HEADS_LEG_SQL = f"""
        UNION ALL
        SELECT 1 AS head, agent, user_id, session_id, memory_key,
               version AS newest, 0 AS last_delete, 0 AS next_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, created_at AS first_write,
               ('', '') AS newest_state, tombstoned_at, expires_at
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {{ids:Array(Tuple(String, String, String, String))}}/*scope*/
        WHERE /*label*/
        {_HEAD_BY_KEY}
        """

# The namespace's directory row, which sets the retention window, in the columns of the
# bounds leg: `newest` is its `retention_days`, else its org's default, and `first_write`
# its `created_at`. The row is read by its whole sort key. The LIMIT is this leg's alone.
_DIRECTORY_LEG_SQL = """
        SELECT 2 AS head, '' AS agent, '' AS user_id, '' AS session_id, '' AS memory_key,
               if(retention_days > 0, retention_days,
                  (SELECT any(retention_days) FROM loom.org_retention FINAL
                   WHERE org = {org:String})) AS newest,
               0 AS last_delete, 0 AS next_above, 0 AS high,
               0 AS anonymized_through, NULL AS anonymized_at, created_at AS first_write,
               ('', '') AS newest_state, NULL AS head_tombstoned_at, NULL AS head_expires_at
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        LIMIT 1
        """

# The erasures that may reach the namespace, in the four columns of the refusal store's
# sizes leg (`refusal_store.read_sizes_leg`): an empty `kind` marks a row of this leg.
_LEDGER_LEG_SQL = f"""
        SELECT toInt64(-1) AS units, scope_type, {FENCE_SCOPE_VALUE} AS scope_value, '' AS kind
        FROM loom.erasure_requests FINAL
        WHERE {UNFINISHED_REACHING}
        """


@dataclass(frozen=True, slots=True)
class Registration:
    """The namespace's directory row, as the retention window reads it."""

    retention_days: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class KeyBounds:
    """What the history holds for one key over its whole range."""

    newest: int
    # The newest delete of the key, the newest version an expiry anonymized, and the
    # first version above the record bound; None when there is none.
    last_delete: int | None
    next_above: int | None
    anonymized_through: int | None
    # Any version of the key is labelled `high`.
    high: bool
    first_write: datetime
    # The content hash and status of the key's newest version.
    newest_sha256: str
    newest_status: str
    # When the expiry anonymized `anonymized_through`; None when there is none.
    anonymized_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Head:
    """The head of one key, as the head check reads it."""

    version: int
    tombstoned_at: datetime | None
    expires_at: datetime | None
    created_at: datetime


def _key_id(row: Any) -> KeyId:
    return (
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


def _base(org: str, ids: Sequence[KeyId]) -> dict[str, Any]:
    return {"org": org, "ids": [tuple(i) for i in ids]}


async def scope_filled(
    sql: str, scope: ReadFilters, params: dict[str, Any], *, org: str, namespace: str
) -> str:
    """`sql` with the caller's read scope at `/*scope*/` and the request's label condition
    of `namespace` at its places (`label_scope.filled`)."""
    sql = sql.replace(_SCOPE, scope_and(scope, params))
    return await label_scope.filled(sql, params, org=org, targets=[namespace])


async def versions_at(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    text: bool = True,
    ch: _CHClient | None = None,
) -> dict[KeyId, list[MemoryRow]]:
    """Each key's versions at or below `record_ns`, newest first, at most
    `VERSIONS_PER_KEY` of them, those the request may not read too; a key with none is
    absent. With `text` off every row has an empty value: the caller reads the text of
    the versions it serves with `version_rows`."""
    if not ids:
        return {}
    ch = ch or _default_client()
    params = {**_base(org, ids), "k": int(record_ns), "per_key": VERSIONS_PER_KEY}
    sql = await scope_filled(
        _VERSIONS_SQL if text else _VERSIONS_NO_TEXT_SQL,
        scope,
        params,
        org=org,
        namespace=namespace,
    )
    out: dict[KeyId, list[MemoryRow]] = {}
    for r in await query_all_sliced(ch, sql, params, "ids"):
        out.setdefault(_key_id(r), []).append(_hydrate(r))
    return out


async def versions_naming(
    org: str,
    namespace: str,
    named: Sequence[tuple[KeyId, int]],
    record_ns: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[KeyId, list[MemoryRow]]:
    """The versions at or below `record_ns` of each key `named` names a version of,
    newest first, at most `VERSIONS_PER_KEY` a key, those the request may not read too,
    in one read: a version of `named` is whole, with its text, and every other has an
    empty value. A key named at version 0 alone has no version read whole. A key with
    none is absent, and a named version the list does not reach is not in it."""
    of_key: dict[KeyId, list[int]] = {}
    for key, version in named:
        of_key.setdefault(key, []).append(int(version))
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "k": int(record_ns), "per_key": VERSIONS_PER_KEY}
    sql = await scope_filled(_VERSIONS_NAMED_TEXT_SQL, scope, params, org=org, namespace=namespace)
    out: dict[KeyId, list[MemoryRow]] = {}
    # A key travels with the versions named of it, so no slice names a key twice.
    for keys in chunks_multi(
        list(of_key),
        widths=lambda key: (
            rendered_width(key),
            sum(rendered_width((*key, v)) for v in of_key[key]),
        ),
    ):
        named_here = [(*key, v) for key in keys for v in of_key[key]]
        for r in await ch.query_all(sql, params | {"ids": keys, "named": named_here}):
            out.setdefault(_key_id(r), []).append(_hydrate(r))
    return out


async def version_rows(
    org: str,
    namespace: str,
    versions: Sequence[tuple[KeyId, int]],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[tuple[KeyId, int], MemoryRow]:
    """Each of `versions`, a key and a version of it, whole and with its text; one the
    history no longer holds, or the request may not read, is absent."""
    if not versions:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ids": [(*key, int(version)) for key, version in versions],
    }
    sql = await scope_filled(_VERSION_ROWS_SQL, scope, params, org=org, namespace=namespace)
    return {
        (_key_id(r), int(r["version"])): _hydrate(r)
        for r in await query_all_sliced(ch, sql, params, "ids")
    }


# not a setting: the most versions of one key under one identity a ladder names; a key
# with more is reported as cut
LADDER_VERSIONS = 512

# Every version of each key, under every identity that holds it, with no value column.
# A receipt names a key and no identity, so the inner read names the identities that
# hold each key from the table's `by_key` projection, which is sorted by the key: it
# reads each key's range. It runs without FINAL, which no projection serves, and only
# names identities: every version comes from the outer read, a primary-key range an
# identity and key, as every other read of the history reads it. Both read the
# namespace by its names alone: the ladder only names versions, and each one a receipt
# matches is read again and judged by its own label columns (`app.past_time.
# read_versions`), so a hidden version is never stood in for by the one below it.
_LADDER_SQL = """
        SELECT agent, user_id, session_id, memory_key, version,
               toStringCutToZero(content_sha256) AS sha256
        FROM loom.memory_versions FINAL
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory_versions
              WHERE org = {org:String} AND /*key*/
                AND memory_key IN {keys:Array(String)}/*scope*/
          )/*scope*/
        ORDER BY memory_key, version DESC
        LIMIT {per:UInt32} BY agent, user_id, session_id, memory_key
        """

# Today's row of each key, a live one, whole: a primary-key range a key.
_TODAY_SQL = (
    _MEMORY_FINAL_PROJECTION
    + """
        PREWHERE org = {org:String} AND /*key*/
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
        WHERE tombstoned_at IS NULL AND /*label*/
        """
)


async def ladder(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> tuple[dict[str, list[tuple[KeyId, int, str]]], dict[str, int]]:
    """The versions the history holds of each of `memory_keys`, newest first, each as
    its identity, its version stamp and its stored content hash, with no text; and, for
    each key an identity holds more than `LADDER_VERSIONS` versions of, the lowest
    version its list names (the highest such, when several identities' lists of the key
    are cut): a version below it may be held and not listed. A key the history holds no
    version of is absent. A version the request may not read is listed too: the caller
    reads the versions it serves under the label condition."""
    if not memory_keys:
        return {}, {}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "keys": list(memory_keys),
        "per": LADDER_VERSIONS + 1,
    }
    sql = await scope_filled(_LADDER_SQL, scope, params, org=org, namespace=namespace)
    out: dict[str, list[tuple[KeyId, int, str]]] = {}
    listed: dict[KeyId, list[int]] = {}
    cut: dict[str, int] = {}
    for r in await query_all_sliced(ch, sql, params, "keys"):
        key_id = _key_id(r)
        versions = listed.setdefault(key_id, [])
        if len(versions) >= LADDER_VERSIONS:
            cut[key_id[3]] = max(cut.get(key_id[3], 0), versions[-1])
            continue
        versions.append(int(r["version"]))
        out.setdefault(key_id[3], []).append((key_id, versions[-1], str(r["sha256"])))
    return out, cut


async def rows_today(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[KeyId, MemoryRow]:
    """Today's row of each of `ids` inside `scope`, whole and with its text; a key that
    is deleted or holds no row is absent. Under the Postgres authority the rows are the
    authority's heads."""
    if not ids:
        return {}
    if pg.enabled():
        label = await label_scope.scope(org, [namespace])
        found = await pg_memory.heads_by_keys([(org, namespace, *i) for i in ids])
        rows = [_hydrate(raw) for raw in found.values()]
        return {
            (r.agent, r.user_id, r.session_id, r.memory_key): r
            for r in rows
            if row_in_read_scope(scope, r.user_id, r.session_id) and label_scope.admits(r, label)
        }
    ch = ch or _default_client()
    params = _base(org, ids)
    sql = await scope_filled(_TODAY_SQL, scope, params, org=org, namespace=namespace)
    return {_key_id(r): _hydrate(r) for r in await query_all_sliced(ch, sql, params, "ids")}


def _key_bounds(r: Any) -> KeyBounds:
    sha, status = r["newest_state"]
    return KeyBounds(
        newest=int(r["newest"]),
        # maxIf and minIf answer 0 when no row matched
        last_delete=int(r["last_delete"]) or None,
        next_above=int(r["next_above"]) or None,
        anonymized_through=int(r["anonymized_through"]) or None,
        high=bool(r["high"]),
        first_write=r["first_write"],
        newest_sha256=str(sha),
        newest_status=str(status),
        anonymized_at=r["anonymized_at"],
    )


def _head(r: Any) -> Head:
    return Head(
        version=int(r["newest"]),
        tombstoned_at=r["head_tombstoned_at"],
        expires_at=r["head_expires_at"],
        created_at=r["first_write"],
    )


async def _bounds(
    ch: _CHClient,
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    scope: ReadFilters,
) -> dict[KeyId, KeyBounds]:
    params = {**_base(org, ids), "k": int(record_ns), "anonymized": ANONYMIZED_REASON}
    sql = await scope_filled(_BOUNDS_SQL, scope, params, org=org, namespace=namespace)
    return {_key_id(r): _key_bounds(r) for r in await query_all_sliced(ch, sql, params, "ids")}


async def _authority_heads(
    org: str, namespace: str, ids: Sequence[KeyId], scope: ReadFilters
) -> dict[KeyId, Head]:
    """The Postgres authority's heads: of each key's heads in the namespace and the
    shadows the request reads, inside `scope`, the one a read by key serves, as the heads
    leg keeps it (`_HEAD_BY_KEY`)."""
    label = await label_scope.scope(org, [namespace])
    found = await pg_memory.served_key_heads(
        org, ids, label=label, scope=scope, include_tombstoned=True
    )
    out: dict[KeyId, Head] = {}
    for key, raw in found.items():
        row = _hydrate(raw)
        out[key] = Head(int(row.version), row.tombstoned_at, row.expires_at, row.created_at)
    return out


async def bounds_and_heads(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> tuple[dict[KeyId, KeyBounds], dict[KeyId, Head], Registration | None]:
    """`KeyBounds` of each key the history holds a version of, the head of each key, a
    deleted one too, and the namespace's directory row; a key with no head row has no
    head, and a namespace that was never registered no row. One statement reads the
    three, each leg by its own key; with no key asked it is the directory leg alone.
    Under the Postgres authority the heads are the authority's, read apart, and the
    directory is not read: no memory window applies there."""
    ch = ch or _default_client()
    if pg.enabled():
        if not ids:
            return {}, {}, None
        return (
            await _bounds(ch, org, namespace, ids, record_ns, scope),
            await _authority_heads(org, namespace, ids, scope),
            None,
        )
    if not ids:
        rows = await ch.query_all(_DIRECTORY_LEG_SQL, {"org": org, "ns": namespace})
    else:
        params = {
            **_base(org, ids),
            "ns": namespace,
            "k": int(record_ns),
            "anonymized": ANONYMIZED_REASON,
        }
        sql = await scope_filled(
            _BOUNDS_SQL + _HEADS_LEG_SQL + "UNION ALL" + _DIRECTORY_LEG_SQL,
            scope,
            params,
            org=org,
            namespace=namespace,
        )
        rows = await query_all_sliced(ch, sql, params, "ids")
    bounds: dict[KeyId, KeyBounds] = {}
    heads: dict[KeyId, Head] = {}
    registration: Registration | None = None
    for r in rows:
        leg = int(r["head"])
        if leg == 2:
            registration = Registration(int(r["newest"]), r["first_write"])
        elif leg:
            heads[_key_id(r)] = _head(r)
        else:
            bounds[_key_id(r)] = _key_bounds(r)
    return bounds, heads, registration


@dataclass(frozen=True, slots=True)
class HeadFilters:
    """What a list about the record alone tests on each key's head at the record bound,
    as the list with no time field tests it on the head of now."""

    # The statuses the list serves (`domain.past_time.list_served_statuses`).
    served: tuple[str, ...]
    memory_type: str | None = None
    tag_filter: TagFilter | None = None
    source_trace: str | None = None
    pinned_only: bool = False
    conflicted_only: bool = False


@dataclass(frozen=True, slots=True)
class ScopeQuery:
    """The keys of a namespace a list at a record bound reduces."""

    org: str
    namespace: str
    # `*` on an axis drops it, as in the list with no time field.
    agent: str
    user_id: str
    session_id: str
    prefix: str | None = None
    # None for a list about a world time: every key whose head at the bound is not a
    # delete is a candidate, and the rule judges each over its versions.
    head: HeadFilters | None = None


# The rule's test of a version at the record bound (`domain.past_time._counts`): stamped
# at or below it, and a judged retirement only once its `invalid_at` second had come.
_COUNTED = (
    "version <= {k:UInt64} AND (invalid_at IS NULL"
    " OR toUInt64(toUnixTimestamp(assumeNotNull(invalid_at))) * 1000000000 <= {k:UInt64})"
)

# The keys after a position, in the mirror's sort order. Written out column by column:
# a tuple comparison does not narrow the primary-key range, and this form does.
_AFTER = """
          AND (agent > {c_agent:String} OR (agent = {c_agent:String}
           AND (user_id > {c_user:String} OR (user_id = {c_user:String}
            AND (session_id > {c_session:String} OR (session_id = {c_session:String}
             AND memory_key > {c_key:String}))))))"""


# The keys of a user whose erasure the read's fence holds, left out before they are
# reduced: the fence drops every key of such a user (`app.past_time.Fence.drops`), and a
# key it drops takes no place on a page. The ledger predicate is the fence's own. The
# match is on the id as the erasure names it; another spelling of it is the fence's to
# drop, after the reduction.
_UNFENCED = f"""
          AND user_id NOT IN (
              SELECT scope_value FROM loom.erasure_requests FINAL
              WHERE org = {{org:String}} AND scope_type = 'user_id' AND {UNFINISHED_SINCE})"""


# The keys up to a position, the position's own key among them: `_AFTER` turned round.
_UP_TO = """
          AND (agent < {e_agent:String} OR (agent = {e_agent:String}
           AND (user_id < {e_user:String} OR (user_id = {e_user:String}
            AND (session_id < {e_session:String} OR (session_id = {e_session:String}
             AND memory_key <= {e_key:String}))))))"""


def fenced_and(users: Sequence[str], params: dict[str, Any]) -> str:
    """The predicate that leaves out what the fence of a user erasure drops
    (`app.past_time.Fence.drops`): the versions of `users`, lowercased, and every key
    of the namespace that holds a version a consolidation wrote, which may hold any
    user's text, whatever version a reader may see. Its parameter is set in `params`,
    which name the org; the namespace is the caller's `/*key*/`, the names alone of its
    label condition (`label_scope.fill`). Empty for no user."""
    if not users:
        return ""
    params["fenced"] = list(users)
    return f"""
          AND lower(user_id) NOT IN {{fenced:Array(String)}}
          AND ({_KEY_COLS}) NOT IN (
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE org = {{org:String}} AND /*key*/
                AND has(tags, 'consolidated'))"""


def extractor_fenced_and(fenced: bool, params: dict[str, Any]) -> str:
    """The predicate that leaves out what the fence of a speaker erasure drops
    (`app.past_time.Fence.drops`): the keys the decision extractor writes, under its agent
    with no user and no session. Its parameter is set in `params`. Empty when `fenced` is
    false."""
    if not fenced:
        return ""
    params["fenced_agent"] = EXTRACTOR_AGENT
    return """
          AND NOT (agent = {fenced_agent:String} AND user_id = '-' AND session_id = '-')"""


def _state(tested: Iterable[str]) -> str:
    """A row's state, as one number: rows that share a key and a version and differ in
    status, delete stamp, content hash or any of `tested`, the columns a list's head
    filters test, differ in it. A row's state then covers every column the statement
    judges a head by, at the cost of no column it does not read already. The delete
    stamp goes in as two values that are never NULL: the hash of a NULL argument is
    NULL, which compares as nothing."""
    columns = "".join(f", {column}" for column in tested)
    return (
        "cityHash64(toString(status), isNull(tombstoned_at),"
        f" ifNull(toUnixTimestamp(tombstoned_at), 0), content_sha256{columns})"
    )


def _head_of(column: str, order: str) -> str:
    """`column` of the key's newest counted version. Where rows share that version, the
    one with the highest `order`, so every column is read from one row."""
    return f"argMaxIf({column}, (version, {order}), {_COUNTED})"


def _reduction_params(
    query: ScopeQuery, record_ns: int, since_s: int, margin_s: int
) -> dict[str, Any]:
    """The parameters every reduction of a scope binds."""
    return {
        "org": query.org,
        "k": int(record_ns),
        "k_settle": int(record_ns) // 1_000_000_000 + int(settle_seconds()) + 1,
        "since": int(since_s),
        "margin": int(margin_s),
    }


def _key_filters(query: ScopeQuery, scope: ReadFilters, params: dict[str, Any]) -> str:
    """The identity and prefix of `query` and the caller's read scope, as `AND` clauses
    on the key columns; their values are set in `params`."""
    where = ""
    for column, name, value in (
        ("agent", "agent", query.agent),
        ("user_id", "uid", query.user_id),
        ("session_id", "sid", query.session_id),
    ):
        if value != "*":
            where += f" AND {column} = {{{name}:String}}"
            params[name] = value
    if query.prefix:
        where += " AND startsWith(memory_key, {prefix:String})"
        params["prefix"] = query.prefix
    return where + scope_and(scope, params)


def scope_reduction(
    query: ScopeQuery,
    record_ns: int,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    limit: int,
    since_s: int,
    margin_s: int,
) -> tuple[str, dict[str, Any]]:
    """The statement that reduces a namespace's versions to the keys held at
    `record_ns`, in key order after `after`, with each key's head version then, and its
    parameters. It is the rule about the record alone (`domain.past_time.decide` with no
    world time) written in SQL: a key is returned when its newest counted version is not
    a delete and passes `query.head`. One aggregation over the namespace's range of the
    mirror after the position, which no setting stops early; `created_at` prunes the
    monthly partitions written after the bound, since a key's first write is never
    later than the settle window after its first stamp. The keys of a user under an
    erasure unfinished since `since_s`, less `margin_s`, are left out (`_UNFENCED`).

    The mirror is read without `FINAL`, which costs the statement an eighth to a half
    more time by the scope's size. Two rows may share a key and a version with different
    state, so a key whose head version holds rows that differ in a column the statement
    judges a head by (`head_differs`, over `_state` of the columns `query.head` tests)
    is returned whatever its head passes: the caller judges it over the versions it
    reads with `FINAL`. The namespace is read by the names of `label` alone: the
    versions of a key it names are read again under the whole condition."""
    params = _reduction_params(query, record_ns, since_s, margin_s)
    params["page"] = int(limit)
    where = _key_filters(query, scope, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    where += _UNFENCED
    heads = {"head_version": "version", "head_deleted": "isNotNull(tombstoned_at)"}
    having = ["counted_rows > 0", "NOT head_deleted"]
    # The columns a head filter tests, beside the status and the delete stamp.
    tested: dict[str, str] = {}
    head = query.head
    if head is not None:
        heads["head_status"] = "toString(status)"
        having.append("head_status IN {served:Array(String)}")
        params["served"] = list(head.served)
        if head.conflicted_only:
            having.append("head_status = 'conflicted'")
        if head.memory_type is not None:
            tested["head_type"] = "toString(memory_type)"
            having.append("head_type = {mt:String}")
            params["mt"] = head.memory_type
        if head.source_trace is not None:
            # A moved row matches its trace as written, without the move marker.
            tested["head_trace"] = TRACE_BODY_SQL
            having.append("head_trace = {st:String}")
            params["st"] = head.source_trace
        if head.pinned_only:
            tested["head_pinned"] = "pinned"
            having.append("head_pinned = 1")
        if head.tag_filter is not None:
            tested["head_tags"] = "tags"
            having.append(tag_where(head.tag_filter, params, "head_tags"))
    state = _state(tested.values())
    columns = ",\n               ".join(
        f"{_head_of(c, state)} AS {name}" for name, c in (heads | tested).items()
    )
    passes = " AND ".join(having[1:])
    sql = f"""
        SELECT {_KEY_COLS},
               {columns},
               {_head_of(state, state)} != {_head_of(state, f"bitNot({state})")} AS head_differs,
               countIf({_COUNTED}) AS counted_rows
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/{where}
          AND created_at <= toDateTime({{k_settle:UInt32}}, 'UTC')
        GROUP BY {_KEY_COLS}
        HAVING counted_rows > 0 AND (head_differs OR ({passes}))
        ORDER BY {_KEY_COLS}
        LIMIT {{page:UInt32}}
        """
    return label_scope.fill(sql, label, params), params


@dataclass(frozen=True, slots=True)
class ReducedKey:
    """One key the reduction returned."""

    key: KeyId
    # The key's newest counted version at the bound.
    head_version: int
    # Rows of that version differ in state: the reduction did not test the key's head.
    head_differs: bool


async def keys_at(
    query: ScopeQuery,
    record_ns: int,
    *,
    scope: ReadFilters,
    after: KeyId | None,
    limit: int,
    since_s: int,
    margin_s: int,
    ch: _CHClient | None = None,
) -> list[ReducedKey]:
    """The first `limit` keys `scope_reduction` returns after `after`."""
    ch = ch or _default_client()
    sql, params = scope_reduction(
        query,
        record_ns,
        scope=scope,
        label=await label_scope.scope(query.org, [query.namespace]),
        after=after,
        limit=limit,
        since_s=since_s,
        margin_s=margin_s,
    )
    return [
        ReducedKey(_key_id(r), int(r["head_version"]), bool(r["head_differs"]))
        for r in await ch.query_all(sql, params)
    ]


# The most heads with no history one read names; a scope that holds more counts this
# many keys in its `pending` gap.
# not a setting: bounds what one request holds of the heads the history lacks
HEADS_BEHIND_MAX = 1000


async def heads_behind(
    query: ScopeQuery,
    record_ns: int,
    *,
    scope: ReadFilters,
    after: KeyId | None,
    up_to: KeyId | None,
    since_s: int,
    margin_s: int,
    ch: _CHClient | None = None,
) -> dict[KeyId, Head]:
    """The heads of `query`'s scope whose key the history holds no row of, in key order
    after `after` and up to `up_to`, at most `HEADS_BEHIND_MAX` of them: what a write
    cut off between the head and its history row leaves. `scope_reduction` names keys
    from the history alone, so it names none of these.

    A deleted head is left out, and so are a head first written later than the settle
    window after the bound, as the reduction leaves its partition out, and the keys of
    a user under an unfinished erasure (`_UNFENCED`). One statement, over the scope's
    range of the heads and of the history. The heads are ClickHouse's under either
    authority: the question is which key of its head table its history lacks.

    The key columns are the sort key's, so ClickHouse would build the set of the
    history's keys as a key condition, which `NOT IN` cannot narrow a read by: on a
    scope of 150,000 keys that costs thirty times the statement's time and seventeen
    times its memory. The setting leaves the set a plain hash set. A head the request
    may not read is left out."""
    ch = ch or _default_client()
    params = _reduction_params(query, record_ns, since_s, margin_s)
    params["page"] = HEADS_BEHIND_MAX
    where = _key_filters(query, scope, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    if up_to is not None:
        where += _UP_TO
        params |= dict(zip(("e_agent", "e_user", "e_session", "e_key"), up_to, strict=True))
    sql = f"""
        SELECT {_KEY_COLS}, version AS newest, created_at AS first_write,
               tombstoned_at AS head_tombstoned_at, expires_at AS head_expires_at
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND /*key*/
        WHERE tombstoned_at IS NULL AND /*label*/{where}{_UNFENCED}
          AND created_at <= toDateTime({{k_settle:UInt32}}, 'UTC')
          AND ({_KEY_COLS}) NOT IN (
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE org = {{org:String}} AND /*key*/{where})
        ORDER BY {_KEY_COLS}
        LIMIT {{page:UInt32}}
        SETTINGS use_index_for_in_with_subqueries = 0
        """
    sql = await label_scope.filled(sql, params, org=query.org, targets=[query.namespace])
    return {_key_id(r): _head(r) for r in await ch.query_all(sql, params)}


async def ledger_and_sizes(
    org: str,
    namespace: str,
    since_s: int,
    margin_s: int,
    probes: Sequence[refusal_store.ReadProbe],
    *,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, str]], list[list[int]]]:
    """The erasures unfinished since `since_s` that may reach `namespace`, as
    `(scope_type, scope_value)`, and the sizes the refusal scope of each of `probes`
    holds (`refusal_store.refused_sized` takes them), in one statement for any number
    of probes: the ledger leg is the erasure fence's own predicate, and one leg reads
    the refusal scopes of the probes' users, each probe then taking the rows of its
    own scope. User ids past one parameter's size ride a further statement. Read with
    sequential consistency, as the fence and the probe each are when read apart; a
    leg that fails fails the statement."""
    ch = ch or _default_client()
    ledger = unfinished_reaching_params(org, namespace, None, since_s, margin_s)
    erasures: set[tuple[str, str]] = set()
    held: list[tuple[str, str, str, int]] = []
    # With no probe the one statement is the ledger alone.
    for uids in list(chunks(sorted({probe.key[2] for probe in probes}))) or [[]]:
        sql, params = _LEDGER_LEG_SQL, ledger
        if uids:
            leg, binds = refusal_store.read_sizes_leg(probes, uids)
            if (binds["org"], binds["ns"]) != (org, namespace):
                raise ValueError("a read's refusal probes are of the namespace it reads")
            sql, params = f"{sql} UNION ALL {leg}", ledger | binds
        with sequential_reads():
            rows = await ch.query_all(sql, params)
        for r in rows:
            scope, kind = (str(r["scope_type"]), str(r["scope_value"])), str(r["kind"])
            if kind:
                held.append((*scope, kind, int(r["units"])))
            else:
                erasures.add(scope)
    return sorted(erasures), refusal_store.sizes_of(probes, held)


async def holders_at(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    record_ns: int,
    *,
    user_id: str | None,
    session_id: str | None = None,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, KeyId]:
    """For each key, the identity in the namespace whose version at or below `record_ns`
    a read by key serves: the lookup a read by key widens to when the exact identity holds
    none. Each identity counts its newest version by the bound: one served then (undeleted,
    `active` or `conflicted`, and not past its `expires_at`) answers first, then one not
    deleted, then a deleted one, the newest first within each, as a read with no time
    field drops deleted and expired rows before it ranks (`reads.WILDCARD_KEY_ORDER`).
    `user_id` and `session_id` keep it to one user's and one session's rows; None reads
    every one in scope. An identity whose version at the bound the request may not read
    holds nothing to it: the label condition is tested on that version's label columns,
    so another identity answers in its place."""
    if not memory_keys:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "keys": list(memory_keys), "k": int(record_ns)}
    identity_clause = ""
    if user_id is not None:
        identity_clause = " AND user_id = {uid:String}"
        params["uid"] = user_id
    if session_id is not None:
        identity_clause += " AND session_id = {sid:String}"
        params["sid"] = session_id
    sql = f"""
        SELECT memory_key, argMax(identity, (served, kept, newest)) AS holder
        FROM (
            SELECT memory_key, (agent, user_id, session_id) AS identity,
                   max(version) AS newest,
                   argMax({SERVED_ROWS} AND (expires_at IS NULL
                          OR toUInt64(toUnixTimestamp(expires_at)) * 1000000000 > {{k:UInt64}}),
                          version) AS served,
                   argMax(tombstoned_at IS NULL, version) AS kept/*newest_label*/
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND /*key*/
              AND memory_key IN {{keys:Array(String)}}{identity_clause}{scope_and(scope, params)}
              AND version <= {{k:UInt64}}
            GROUP BY namespace, memory_key, agent, user_id, session_id
            HAVING /*label*/
        )
        GROUP BY memory_key
        """
    sql = await label_scope.filled(sql, params, org=org, targets=[namespace])
    rows = await query_all_sliced(ch, sql, params, "keys")
    out: dict[str, KeyId] = {}
    for r in rows:
        agent, user, session = (str(p) for p in r["holder"])
        out[str(r["memory_key"])] = (agent, user, session, str(r["memory_key"]))
    return out


async def before_retained_history(
    org: str,
    namespace: str,
    record_ns: int,
    *,
    scope: ReadFilters,
    fenced_users: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> bool:
    """Whether `record_ns` is before every version the namespace's history holds inside
    `scope`, what the fence of `fenced_users` drops aside (`fenced_and`); False for a
    history that holds none. The first statement reads in key order
    up to the first key that held a version by the bound: one granule for a recent time,
    and up to the namespace's whole version range for a time near the start of its
    history or before it. One thread and one granule per block, so the statement stops
    after the block that holds the first match. Under a fence each statement first reads
    `tags` over the namespace's whole version range, for the keys `fenced_and` leaves
    out. A caller that has read a version at or below the bound inside `scope` knows
    the answer is False and does not call this. A fact of the namespace's whole history:
    it is read by the namespace's names alone."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "k": int(record_ns)}
    held = f"""
        SELECT 1 AS held
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/{scope_and(scope, params)}"""
    held += fenced_and(fenced_users, params)
    held = await label_scope.filled(held, params, org=org, targets=[namespace])
    first = " LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8192"
    if await ch.query_one(held + " AND version <= {k:UInt64}" + first, params=params):
        return False
    del params["k"]
    return await ch.query_one(held + first, params=params) is not None


async def key_of_id(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> KeyId | None:
    """The key in `namespace` whose newest version under `memory_id` is the newest of
    the id there, found by the id's skip index; None when the history holds none in
    scope. The namespace is read by its names alone: the key's versions are read again
    under the whole label condition."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "mid": memory_id}
    sql = f"""
        SELECT {_KEY_COLS}
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*key*/
          AND memory_id = {{mid:UUID}}{scope_and(scope, params)}
        ORDER BY version DESC
        LIMIT 1
        """
    sql = await label_scope.filled(sql, params, org=org, targets=[namespace])
    row = await ch.query_one(sql, params=params)
    return None if row is None else _key_id(row)


async def namespaces_of_id(org: str, memory_id: str, *, ch: _CHClient | None = None) -> list[str]:
    """The namespaces of `org` whose history holds a version under `memory_id`: where a
    read of the past looks for an id that has no live head. Empty when the id is held
    by `NAMESPACES_PER_ID` namespaces or more: the list would be cut, and the read
    answers as for an id held by none. A reserved namespace is not named: the caller
    reads each namespace named under its label condition."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "mid": memory_id, "cap": NAMESPACES_PER_ID}
    sql = await label_scope.filled(
        """
        SELECT DISTINCT namespace
        FROM loom.memory_versions
        WHERE org = {org:String} AND memory_id = {mid:UUID} AND /*key*/
        ORDER BY namespace
        LIMIT {cap:UInt32}
        """,
        params,
        org=org,
        targets=None,
    )
    rows = await ch.query_all(sql, params=params)
    if len(rows) >= NAMESPACES_PER_ID:
        return []
    return [str(r["namespace"]) for r in rows]


@dataclass(frozen=True, slots=True)
class ChangeQuery:
    """The keys of a namespace whose newest counted version differs between two record
    bounds."""

    org: str
    namespace: str
    # None on an axis reads every value of it the read scope allows.
    agent: str | None
    user_id: str | None
    session_id: str | None
    # A version is in the window when it counts at `until_ns` and not at `since_ns`.
    since_ns: int
    until_ns: int
    # The epoch second the statement judges a head's expiry and the retention window at.
    now_s: int
    # The retention window in force, in days; None for no window.
    retention_days: int | None = None
    # The users an erasure's fence holds, lowercased: none of their keys is read, nor
    # any key that holds a version a consolidation wrote (`fenced_and`).
    fenced_users: tuple[str, ...] = ()
    # A speaker erasure's fence covers the namespace: none of the extractor's keys is
    # read (`extractor_fenced_and`).
    fenced_extractor: bool = False


@dataclass(frozen=True, slots=True)
class ChangedKey:
    """One key the change statement returned."""

    key: KeyId
    # `domain.past_time.change_kind` of the key, as the statement computed it.
    kind: str
    # The key's newest counted version at each bound; None for none at the earlier one.
    version_before: int | None
    version_after: int
    # The `invalid_at` of the after version: when a judged retirement took effect, or
    # the time of an earlier one that a later write of the key carried forward.
    retired_at: datetime | None
    actor: str
    source_class: str
    source_trace: str
    # The content hashes of the two versions differ.
    text_changed: bool
    versions_in_window: int


@dataclass(frozen=True, slots=True)
class ChangedPage:
    """One page of changed keys, as the statement that names them cut it."""

    # In key order, at most as many as the page asked.
    keys: list[ChangedKey]
    # The statement named a key after the last of `keys`.
    more: bool


# A version in the window of a change read: it counts at the later bound and not at the
# earlier one.
_AT_SINCE = _COUNTED.replace("{k:UInt64}", "{since:UInt64}")
_AT_UNTIL = _COUNTED.replace("{k:UInt64}", "{until:UInt64}")
_IN_WINDOW = f"{_AT_UNTIL} AND NOT ({_AT_SINCE})"
# The lives of a key begun by the later bound of a change read, which hold every version
# that counts at it: the partitions written by then (`created_at`, as in
# `scope_reduction`).
_BEGUN_BY_UNTIL = "\n          AND created_at <= toDateTime({k_settle:UInt32}, 'UTC')"
# Whether the request may read a version, tested on its own label columns inside the
# aggregate (`label_scope.fill`), so each bound's version is judged once it is resolved.
_READ = "/*label*/"
# The keys a page statement reads, as a number of keys the window touches: the keys of
# the page, and at least this many, so a short page is not read in many small steps.
_SPAN_FLOOR = 512
# How much further the next statement of a page reads when the keys read so far did
# not fill it: a page of one rare kind then ends in a few statements.
_SPAN_GROWTH = 4
# Ends the change statement, whose `IN` sets hold the keys the window touches: a few
# prune the aggregate's and the heads' reads to their granules, and past the cap they
# filter those reads unpruned, as a lookup of many keys in the index outlasts the read
# (`_changes`).
_KEYS_CAP = f"\n        {INDEX_SET_CAP}"


def _change_range(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    up_to: KeyId | None,
) -> tuple[str, dict[str, Any]]:
    """The predicate of the versions a change read may read, and its parameters: the
    namespace's names (the statement judges the versions it compares by their label
    columns), the axes sent, the read scope, the keys after `after` and up to `up_to`
    and what an erasure's fence leaves. It names key columns alone, so the statement
    reads the heads of those keys under it too. `_BEGUN_BY_UNTIL` narrows a read that is
    not `FINAL` to the partitions written by the later bound."""
    params: dict[str, Any] = {
        "org": query.org,
        "since": int(query.since_ns),
        "until": int(query.until_ns),
        "k_settle": int(query.until_ns) // 1_000_000_000 + int(settle_seconds()) + 1,
    }
    where = ""
    for column, name, value in (
        ("agent", "agent", query.agent),
        ("user_id", "uid", query.user_id),
        ("session_id", "sid", query.session_id),
    ):
        if value is not None:
            where += f" AND {column} = {{{name}:String}}"
            params[name] = value
    where += scope_and(scope, params)
    if after is not None:
        where += _AFTER
        params |= dict(zip(("c_agent", "c_user", "c_session", "c_key"), after, strict=True))
    if up_to is not None:
        where += _UP_TO
        params |= dict(zip(("e_agent", "e_user", "e_session", "e_key"), up_to, strict=True))
    where += fenced_and(query.fenced_users, params)
    where += extractor_fenced_and(query.fenced_extractor, params)
    return label_scope.fill(f"org = {{org:String}} AND /*key*/{where}", label, params), params


def _changes(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    up_to: KeyId | None = None,
) -> tuple[str, dict[str, Any]]:
    """The statement that reduces the versions of the keys a window touches, after
    `after` and up to `up_to`, to one row a changed key, with its kind, and its
    parameters.

    A key is returned when a version of it counts at `until_ns` and not at `since_ns`
    and its newest counted version differs between the two. The counted test is the
    rule's (`_COUNTED`), so a judged retirement is dated by its `invalid_at`. The kind
    is `domain.past_time.change_kind` written as a `multiIf` over the two versions.

    The aggregate reads the mirror with `FINAL`, so rows that share a key and a version
    are reduced to the one the mirror keeps, and it reads only the keys a narrow pass
    over the same range found a version of in the window. The narrow pass reads the
    partitions written by `until_ns` (`_BEGUN_BY_UNTIL`). The aggregate reads every life
    of those keys: a bound on `created_at` narrows no partition of a `FINAL` read, and a
    later life holds the key's head. With a retention window in force, a key is not
    returned when a read by key at `until_ns` would not serve it: the head that read
    serves is due (`app.past_time.window_due`: the head's own expiry or the window, and
    the day the versions of its life leave together), or the window has removed the life
    of the version that counts at `until_ns` (`app.past_time.aged_out`), an earlier life
    of a key deleted and written again.

    The two versions carry only what the kind is decided from, and whether the request
    may read them: the label condition is tested on each version's label columns inside
    the aggregate, so it judges the version each bound resolves to. A key whose version
    at `until_ns` the request may not read is not returned, and one whose version at
    `since_ns` it may not read compares as one with no version then; a delete and a
    version in the window count only where the request may read them. The content hash
    and the writer the after version stores are read apart, for the keys of one page alone
    (`_change_details`). The aggregate's time is that of the keys in its range, so a
    page bounds the range (`changed_keys`) and only the counts read the whole window.

    A key is returned only when its head passes the head check a read by key applies
    (`app.past_time.head_verdict`), written over each key's row in `loom.memory` with
    `FINAL` and the bounds the aggregate reads of its whole history: the head is there
    and the request may read it (the label condition, inside the read scope), it is not
    deleted unless the history's newest delete is its version (else an erasure stamped
    it), it is not above the history's newest version (the history is behind), and it
    is not past its own expiry where any version of the key is `high`. A window in force
    is judged by the head's own expiry and first write, and by the first write of the
    version that counts at `until_ns`, which the aggregate reads. The heads are read for
    the keys the window touches alone: those the narrow pass names. A key may hold a
    head in the namespace and one in a shadow the request reads, as its history holds
    the versions of both: the check judges the one a read by key serves
    (`_HEAD_BY_KEY`), so the join holds one row a key, and that head can be below a
    newer version of the other namespace that no read serves. So a page and the counts
    hold the same keys, which are those a read by key serves. The heads are ClickHouse's
    under either authority; the Postgres authority's can be ahead of them.

    The heads are read under the range the history is (`_change_range`). The `IN` sets
    of touched keys go to the index up to `sql.INDEX_SET_CAP` keys: a few prune the reads
    to their granules, and many take longer to look up than to read unpruned. Measured
    on 2,500,000 version rows and 250,000 heads, the median of three runs: with 100,000
    keys touched, a page of 500 reads 16,128 rows in 70 ms and the counts 7,753,968 rows
    in 335 ms with 151 MiB, where looking the whole set up took 4,022 ms and 445 MiB;
    with 50 keys touched, the page and the counts each read 5,001,162 rows in 162 ms
    (the narrow pass twice, and the granules of those keys), where reading unpruned read
    7,754,362 rows in 236 ms."""
    in_range, params = _change_range(query, scope=scope, label=label, after=after, up_to=up_to)
    params |= {"live": list(CHANGE_LIVE_STATUSES), "now_s": int(query.now_s)}
    judged_at = "toDateTime({now_s:UInt32}, 'UTC')"
    born = having = head_due = ""
    if query.retention_days is not None:
        born = f",\n               argMaxIf(created_at, version, {_AT_UNTIL}) AS after_born"
        window = "toIntervalDay({n:UInt32})"
        having = f"\n           AND after_born + {window} > {judged_at}"
        # Tested on the head a read by key serves, as `app.past_time.window_due` tests
        # it: the history's newest version can be another namespace's, above that head.
        head_due = f"""
          AND (head_expires_at IS NULL OR head_expires_at > {judged_at})
          AND head_created_at + {window} > {judged_at}"""
        params["n"] = int(query.retention_days)
    before_live = "(NOT before.3 AND has({live:Array(String)}, before.2))"
    after_live = "has({live:Array(String)}, after.2)"
    touched = f"""
              SELECT {_KEY_COLS}
              FROM loom.memory_versions
              WHERE {in_range}{_BEGUN_BY_UNTIL}
                AND {_IN_WINDOW}"""
    sql = f"""
        SELECT {_KEY_COLS}, before, rows_before, after, versions_in_window,
               multiIf(after.3, 'deleted',
                       rows_before = 0, 'added',
                       {after_live} AND (before.3 OR last_delete > before.1), 'restored',
                       {after_live} AND NOT {before_live}, 'added',
                       {before_live} AND NOT {after_live}, 'retired',
                       'revised') AS kind
        FROM (
        SELECT {_KEY_COLS},
               argMaxIf((version, toString(status), isNotNull(tombstoned_at), {_READ}),
                        version, {_AT_SINCE}) AS before,
               if(before.4, countIf({_AT_SINCE}), 0) AS rows_before,
               argMaxIf((version, toString(status), isNotNull(tombstoned_at), {_READ}),
                        version, {_AT_UNTIL}) AS after,
               maxIf(version, {_AT_UNTIL} AND tombstoned_at IS NOT NULL AND {_READ})
                   AS last_delete,
               countIf({_IN_WINDOW} AND {_READ}) AS versions_in_window,
               max(version) AS held_newest,
               maxIf(version, tombstoned_at IS NOT NULL) AS held_delete,
               max(sensitivity = 'high') AS held_high{born}
        FROM loom.memory_versions FINAL
        WHERE {in_range}
          AND ({_KEY_COLS}) IN ({touched})
        GROUP BY {_KEY_COLS}
        HAVING versions_in_window > 0 AND after.4
           AND (rows_before = 0 OR before.1 != after.1){having}
        ) AS changed
        INNER JOIN (
        SELECT {_KEY_COLS}, version AS head_version,
               isNotNull(tombstoned_at) AS head_deleted, expires_at AS head_expires_at,
               created_at AS head_created_at
        FROM loom.memory FINAL
        WHERE {in_range} AND /*label*/
          AND ({_KEY_COLS}) IN ({touched})
        {_HEAD_BY_KEY}
        ) AS heads USING ({_KEY_COLS})
        WHERE head_version <= held_newest
          AND (NOT head_deleted OR head_version = held_delete)
          AND (NOT held_high OR head_expires_at IS NULL
               OR head_expires_at > {judged_at}){head_due}"""
    return label_scope.fill(sql, label, params), params


async def _span_end(
    ch: _CHClient,
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    label: LabelScope,
    after: KeyId | None,
    span: int,
) -> KeyId | None:
    """The key that ends the next `span` keys after `after` the window touches, in key
    order; None when fewer follow. The statement groups in the mirror's sort order, so
    it reads in key order and stops at that key: its time is that of the keys up to it,
    and of the range that is left when the window touches few of them. Measured on
    2,500,000 version rows for the 512th of 100,000 touched keys: 49,920 rows read in
    key order, 1,344,913 as a `DISTINCT`, which reads the whole range and sorts it."""
    in_range, params = _change_range(query, scope=scope, label=label, after=after, up_to=None)
    row = await ch.query_one(
        f"""
        SELECT {_KEY_COLS}
        FROM loom.memory_versions
        WHERE {in_range}{_BEGUN_BY_UNTIL}
          AND {_IN_WINDOW}
        GROUP BY {_KEY_COLS}
        ORDER BY {_KEY_COLS}
        LIMIT 1 OFFSET {{skip:UInt64}}
        SETTINGS optimize_aggregation_in_order = 1
        """,
        params=params | {"skip": int(span) - 1},
    )
    return None if row is None else _key_id(row)


# What an entry says of its two versions beyond the kind, read by key and version.
_CHANGE_DETAILS_SQL = f"""
        SELECT {_KEY_COLS}, version, toStringCutToZero(content_sha256) AS sha256, invalid_at,
               actor, toString(source_class) AS source_class, source_trace
        FROM loom.memory_versions FINAL
        PREWHERE org = {{org:String}} AND /*key*/
          AND ({_KEY_COLS}, version)
              IN {{ids:Array(Tuple(String, String, String, String, UInt64))}}
        WHERE /*label*/
        """


async def _change_details(
    ch: _CHClient, query: ChangeQuery, label: LabelScope, versions: Sequence[tuple[KeyId, int]]
) -> dict[tuple[KeyId, int], Any]:
    """The detail row of each of `versions`, a key and a version of it the change
    statement returned, so inside the read scope and the label condition that statement
    applied."""
    params: dict[str, Any] = {
        "org": query.org,
        "ids": [(*key, int(version)) for key, version in versions],
    }
    sql = label_scope.fill(_CHANGE_DETAILS_SQL, label, params)
    rows = await query_all_sliced(ch, sql, params, "ids")
    return {(_key_id(r), int(r["version"])): r for r in rows}


async def changed_keys(
    query: ChangeQuery,
    *,
    scope: ReadFilters,
    kinds: Sequence[str],
    after: KeyId | None,
    limit: int,
    ch: _CHClient | None = None,
) -> ChangedPage | None:
    """The first `limit` keys that changed in the window of `query`, of `kinds` (every
    kind when empty), in key order after `after`, and whether another follows. One
    statement names the keys, with their kinds and versions, and one key more than the
    page holds: the page and its cut are what that statement returned. A second reads
    what else an entry says, for the page's keys alone. None when a version the first
    named was gone when the second read it: the history changed between the two, and
    no key of that reading is returned.

    The statement that names the keys reads up to the key that ends the next keys the
    window touches (`_span_end`), as many as the page asks, so a page's time follows
    the page and not the keys that follow it. Where those keys did not fill the page
    (some did not change, or are not of `kinds`), the next statement reads on from
    there, `_SPAN_GROWTH` times as far, and the last one to the end of the scope."""
    ch = ch or _default_client()
    label = await label_scope.scope(query.org, [query.namespace])
    reach = int(limit) + 1
    named: list[Any] = []
    span = max(reach, _SPAN_FLOOR)
    while len(named) < reach:
        end = await _span_end(ch, query, scope=scope, label=label, after=after, span=span)
        sql, params = _changes(query, scope=scope, label=label, after=after, up_to=end)
        if kinds:
            sql += "\n          AND kind IN {kinds:Array(String)}"
            params["kinds"] = list(kinds)
        sql += f"\n        ORDER BY {_KEY_COLS}\n        LIMIT {{page:UInt32}}{_KEYS_CAP}"
        params["page"] = reach - len(named)
        named += await ch.query_all(sql, params)
        if end is None:
            break
        after, span = end, span * _SPAN_GROWTH
    more, page = len(named) > limit, named[:limit]
    asked: list[tuple[KeyId, int]] = []
    for r in page:
        asked.append((_key_id(r), int(r["after"][0])))
        if int(r["rows_before"]):
            asked.append((_key_id(r), int(r["before"][0])))
    details = await _change_details(ch, query, label, asked)
    out: list[ChangedKey] = []
    for r in page:
        key = _key_id(r)
        version_before = int(r["before"][0]) if int(r["rows_before"]) else None
        version_after = int(r["after"][0])
        written = details.get((key, version_after))
        before = None if version_before is None else details.get((key, version_before))
        if written is None or (version_before is not None and before is None):
            return None
        out.append(
            ChangedKey(
                key=key,
                kind=str(r["kind"]),
                version_before=version_before,
                version_after=version_after,
                retired_at=written["invalid_at"],
                actor=str(written["actor"]),
                source_class=str(written["source_class"]),
                source_trace=str(written["source_trace"]),
                # A key with no version at the earlier bound compares with no text.
                text_changed=("" if before is None else before["sha256"]) != written["sha256"],
                versions_in_window=int(r["versions_in_window"]),
            )
        )
    return ChangedPage(out, more)


async def change_counts(
    query: ChangeQuery, *, scope: ReadFilters, ch: _CHClient | None = None
) -> dict[str, int]:
    """How many keys changed in the window of `query`, by kind; a kind with none is
    absent."""
    ch = ch or _default_client()
    label = await label_scope.scope(query.org, [query.namespace])
    sql, params = _changes(query, scope=scope, label=label, after=None)
    rows = await ch.query_all(
        f"SELECT kind, count() AS n FROM ({sql}\n        ) GROUP BY kind{_KEYS_CAP}", params
    )
    return {str(r["kind"]): int(r["n"]) for r in rows}


# -- shared copies ------------------------------------------------------------------
# `loom.shared` holds one current row a key; `loom.shared_versions` keeps every row
# committed to it (`loom.shared_versions_mv`). A read at a record bound takes the text of
# a shared copy from the history alone, and the head only to decide whether the copy may
# still be served.

_SHARED_KEYS_SQL = """
        SELECT memory_key,
               maxIf(version, version <= {k:UInt64}) AS at_k,
               argMaxIf(tombstoned_at IS NOT NULL, version, version <= {k:UInt64})
                   AS retired_at_k,
               max(version) AS newest,
               argMax(tombstoned_at IS NOT NULL, version) AS retired_now,
               minIf(version, version > {k:UInt64}) AS next_after,
               min(version) AS first
        FROM loom.shared_versions
        WHERE org = {org:String} AND namespace = {ns:String}/*prefix*/
        GROUP BY memory_key
        """

_SHARED_HEADS_SQL = """
        SELECT memory_key, version, tombstoned_at IS NOT NULL AS retired
        FROM loom.shared FINAL
        WHERE org = {org:String} AND namespace = {ns:String}/*prefix*/
        """

# Where the two statements above take a key prefix, which is a prefix of the sort key of
# both tables.
_SHARED_PREFIX = "/*prefix*/"


def _under_prefix(sql: str, prefix: str, params: dict[str, Any]) -> str:
    """`sql` narrowed to the shared keys that start with `prefix`, bound into `params`;
    every key of the namespace for an empty one."""
    if not prefix:
        return sql.replace(_SHARED_PREFIX, "")
    params["prefix"] = prefix
    return sql.replace(_SHARED_PREFIX, " AND startsWith(memory_key, {prefix:String})")


# The versions of named keys, newest first, with no text: a primary-key range a key.
_SHARED_LADDER_SQL = """
        SELECT memory_key, version, tombstoned_at IS NOT NULL AS retired
        FROM loom.shared_versions FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)}
        ORDER BY memory_key, version DESC
        LIMIT {per:UInt32} BY memory_key
        """

_SHARED_HEADS_OF_SQL = (
    _SHARED_HEADS_SQL.replace(_SHARED_PREFIX, "")
    + "  AND memory_key IN {keys:Array(String)}\n        "
)

# Every column of a shared row, as `loom.shared` and its history hold them.
_SHARED_COLUMNS = (
    "org, namespace, memory_key, value, memory_type, confidence, promoted_from, "
    "promotion_event, promoted_from_candidate_id, promoted_by, rationale, promoted_at, "
    "reversible_until, superseded_by, tombstoned_at, version"
)

# The first `limit` of `pairs`, in their order, that a read may serve: a pair the history
# no longer holds, and one whose value a redaction scrubbed, takes no place.
_SHARED_ROWS_SQL = f"""
        SELECT {_SHARED_COLUMNS}
        FROM loom.shared_versions FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (memory_key, version) IN {{pairs:Array(Tuple(String, UInt64))}}
          AND value != {{redacted:String}}
        ORDER BY indexOf({{pairs:Array(Tuple(String, UInt64))}}, (memory_key, version))
        LIMIT {{limit:UInt32}}
        """


@dataclass(frozen=True, slots=True)
class SharedKey:
    """One key of the history of shared copies, against a record bound. A version of 0
    is none."""

    memory_key: str
    # The newest version at or below the bound, and whether it is a demote's row.
    at_k: int
    retired_at_k: bool
    # The newest version held, and whether it is a demote's row.
    newest: int
    retired_now: bool
    # The lowest version above the bound.
    next_after: int
    # The oldest version held.
    first: int


async def shared_keys(
    org: str, namespace: str, record_ns: int, prefix: str = "", *, ch: _CHClient | None = None
) -> list[SharedKey]:
    """Every key under `prefix` that the namespace's history of shared copies holds,
    against `record_ns`. One aggregate statement over that range of the history; no text
    is read."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "k": int(record_ns)}
    rows = await ch.query_all(_under_prefix(_SHARED_KEYS_SQL, prefix, params), params)
    return [
        SharedKey(
            str(r["memory_key"]),
            int(r["at_k"]),
            bool(r["retired_at_k"]),
            int(r["newest"]),
            bool(r["retired_now"]),
            int(r["next_after"]),
            int(r["first"]),
        )
        for r in rows
    ]


async def shared_heads(
    org: str,
    namespace: str,
    prefix: str = "",
    *,
    keys: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, tuple[int, bool]]:
    """The current row of each shared key of the namespace under `prefix`, or of `keys`
    alone: its version, and whether it is retired (a demote's row, or one an erasure
    stamped in place). No text is read."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if keys is None:
        rows = await ch.query_all(_under_prefix(_SHARED_HEADS_SQL, prefix, params), params)
    else:
        rows = await query_all_sliced(
            ch, _SHARED_HEADS_OF_SQL, params | {"keys": list(keys)}, "keys"
        )
    return {str(r["memory_key"]): (int(r["version"]), bool(r["retired"])) for r in rows}


async def shared_ladder(
    org: str, namespace: str, memory_keys: Sequence[str], *, ch: _CHClient | None = None
) -> tuple[dict[str, list[tuple[int, bool]]], dict[str, int]]:
    """The versions the history of shared copies holds of each of `memory_keys`, newest
    first, each with whether it is a demote's row, with no text; and, for each key that
    holds more than `LADDER_VERSIONS` versions, the lowest version its list names: a
    version below it may be held and not listed. A key the history holds no version of
    is absent."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": list(memory_keys),
        "per": LADDER_VERSIONS + 1,
    }
    out: dict[str, list[tuple[int, bool]]] = {}
    cut: dict[str, int] = {}
    for r in await query_all_sliced(ch, _SHARED_LADDER_SQL, params, "keys"):
        held = out.setdefault(str(r["memory_key"]), [])
        if len(held) >= LADDER_VERSIONS:
            cut[str(r["memory_key"])] = held[-1][0]
            continue
        held.append((int(r["version"]), bool(r["retired"])))
    return out, cut


def shared_key_at(memory_key: str, held: Sequence[tuple[int, bool]], bound: int) -> SharedKey:
    """`memory_key` against `bound`, from its versions newest first (`shared_ladder`),
    as `shared_keys` reads it from the whole history."""
    at_or_below = [(version, retired) for version, retired in held if version <= bound]
    above = [version for version, _ in held if version > bound]
    at_k, retired_at_k = at_or_below[0] if at_or_below else (0, False)
    newest, retired_now = held[0]
    return SharedKey(
        memory_key,
        at_k,
        retired_at_k,
        newest,
        retired_now,
        min(above, default=0),
        held[-1][0],
    )


async def shared_rows(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, int]],
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int], dict[str, Any]]:
    """The first `limit` of `pairs`, each a shared key and a version of it, that the
    history of shared copies holds with a value no redaction scrubbed: whole and with
    its text, in the order of `pairs`. The statement skips a pair the history no longer
    holds and a scrubbed one, so the pair after it takes its place. The pairs are bound
    a slice at a time, in order, until `limit` rows are read."""
    ch = ch or _default_client()
    params = {"org": org, "ns": namespace, "redacted": REDACTED_VALUE}
    rows: list[dict[str, Any]] = []
    for part in chunks([(key, int(version)) for key, version in pairs]):
        if len(rows) >= limit:
            break
        rows += await ch.query_all(
            _SHARED_ROWS_SQL, params | {"pairs": part, "limit": limit - len(rows)}
        )
    return {(str(r["memory_key"]), int(r["version"])): dict(r) for r in rows}


# The shared definitions among `pairs`, as `store.shared.definition_rows` lists the
# current ones: the most recently promoted first, the count of them all, at most twice
# `ceiling`, the value '' past the first `ceiling`. A pair the history no longer holds,
# and one whose value a redaction scrubbed, is not listed and not counted.
_DEFINITIONS_AT_SQL = f"""
        SELECT memory_key, version, if(rn <= {{ceiling:UInt32}}, value, '') AS value,
               promoted_from, promoted_at, promotion_event, total
        FROM (
            SELECT {_SHARED_COLUMNS},
                   row_number() OVER (
                       ORDER BY promoted_at DESC, toString(promotion_event) DESC
                   ) AS rn,
                   count() OVER () AS total
            FROM loom.shared_versions FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (memory_key, version) IN {{pairs:Array(Tuple(String, UInt64))}}
              AND memory_type = {{type:String}} AND value != {{redacted:String}}
        )
        ORDER BY rn
        LIMIT {{lim:UInt32}}
        """


async def definition_rows_at(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, int]],
    ceiling: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The shared definitions among `pairs`, each a shared key and the version of it a
    read at a record bound serves, read from the history of shared copies in the order
    and with the count `store.shared.definition_rows` gives the current ones. The pairs
    are bound whole: the order and the count are of them all, so a list too long for
    one parameter is refused by ClickHouse and nothing is listed."""
    if not pairs:
        return []
    ch = ch or _default_client()
    rows = await ch.query_all(
        _DEFINITIONS_AT_SQL,
        {
            "org": org,
            "ns": namespace,
            "pairs": [(key, int(version)) for key, version in pairs],
            "type": DEFINITION,
            "redacted": REDACTED_VALUE,
            "ceiling": ceiling,
            "lim": 2 * ceiling,
        },
    )
    return [dict(r) for r in rows]
