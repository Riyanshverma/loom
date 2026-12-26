"""Reads of loom.memory heads: point lookups by key and by id, bulk reads by
key, the namespace list and count, the change watermark and the
entity-overlap neighbours. Outputs are `MemoryRow`s or plain row dicts.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from itertools import groupby, islice
from operator import itemgetter
from typing import Any, NamedTuple
from uuid import UUID

from server.core import audit_label, label_scope, pg, usage_counters
from server.core.ch import decision_reads, query_step_tag, sequential_reads_active
from server.core.datetimes import as_aware_utc, naive_utc_now
from server.core.hashing import hash_text, served_content_sha256
from server.core.ifc import UNTRUSTED_CLASSES
from server.core.label_scope import LabelScope
from server.core.naming import is_shadow, key_names, named, target_of
from server.core.repo_base import _CHClient, _default_client, _Reads, query_all_sliced
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.tag_sql import TagFilter, tag_where
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    scope_and,
    scope_where,
)
from server.memory.domain import fact_scope, memory_stage, record_kinds
from server.memory.domain.capture_review import SIBLING_SUFFIX
from server.memory.domain.delete_marks import (
    DELETE_VERSION_TRACE,
    TRACE_BODY_SQL,
    WITHDRAW_VERSION_TRACE,
)
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    MOVED_TO_TEAM,
    SWEEP_REASON_PREFIX,
)
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.identity_columns import IdentityColumn
from server.memory.domain.lock import locked_predicate
from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES
from server.memory.domain.provenance import SOURCE_CLASSES
from server.memory.domain.session_memory import Head
from server.memory.domain.temporal_sql import (
    LIVE_STATUSES,
    SERVED_STATUSES,
    VALUE_STATUSES,
    served_status_sql,
    served_statuses,
)
from server.memory.domain.transcript_rows import TRANSCRIPT_ROW_SQL
from server.memory.domain.upstream import claim_text
from server.memory.store import pg_memory
from server.memory.store.instructions import REF_STATE_IDS_SQL
from server.memory.store.relocate import fetch_located
from server.memory.store.rows import (
    LIVE_HEADS_IDS_MAX,
    Identity,
    IdentityKey,
    IdHead,
    MemoryRow,
    _hydrate,
    identity_key,
    parse_memory_value,
)
from server.memory.store.sql import (
    _IDENTITY_KEY_TUPLE,
    _MEMORY_FINAL_PROJECTION,
    _SEQUENTIAL,
    INDEX_SET_CAP,
    PROCEDURE_GUIDANCE_FIELDS,
    SERVED_VALUE,
    _is_full_row,
    attested_sql,
    read_your_writes_enabled,
)
from server.observability import degradations

# A row a read serves: undeleted, and `active` or `conflicted`.
SERVED_ROWS = f"tombstoned_at IS NULL AND {served_status_sql()}"

# A row inside its time, as memory.search's fact leg reads it (`search.sql._live_window_where`):
# not past its expiry (a TTL the sweep has not applied yet), even with `on_expire = 'demote'`,
# nor its stated validity. `_CURRENT_SQL` differs: it serves a kind's demoted head past expiry.
CURRENT_ROWS = (
    "(expires_at IS NULL OR expires_at > now()) AND (valid_to IS NULL OR valid_to > now())"
)

# The order a read under the wildcard agent picks a key's row by (`get_by_key`,
# `get_many_by_keys`; Postgres: `pg_memory.WILDCARD_KEY_ORDER`): a served row before
# any other, then the newest.
WILDCARD_KEY_ORDER = f"({SERVED_ROWS}) DESC, version DESC, created_at DESC"

# The key columns a bulk read locates its heads by before fetching the rows
# without FINAL.
_LOCATE_COLUMNS = "memory_id, version, agent, user_id, session_id, memory_key"


# The strong bulk read's fetch — the whole row by its exact (memory_id,
# version), without FINAL, for a caller that writes from it. The namespace names alone
# (`/*key*/`): the versions passed the whole condition when they were located, and a
# fetch without FINAL holds no resolved version to test.
_BULK_FETCH_WHOLE_SQL = (
    _MEMORY_FINAL_PROJECTION.replace("FROM loom.memory FINAL", "FROM loom.memory")
    + """
        WHERE org = {org:String}
          AND /*key*/
          AND (memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))}
        LIMIT 1 BY memory_id, version"""
)


def _reads_a_miss_again() -> bool:
    """A miss is read again with sequential consistency, unless the read already had it:
    inside a `sequential_reads()` scope every statement carries the setting, so the second
    read would be the same statement."""
    return read_your_writes_enabled() and not sequential_reads_active()


async def _point_lookup(
    ch: _CHClient, sql: str, params: dict[str, Any], *, fresh: bool, strong: bool = False
) -> dict[str, Any] | None:
    """One point lookup; on a miss, one more with sequential consistency when
    `fresh` says the row may have been written moments ago and the first read did
    not already have it (`_reads_a_miss_again`).

    `strong` reads with sequential consistency FIRST. A miss is not the only
    way a lagging replica lies: a row that was just re-versioned can come
    back as its previous version — a hit, so the fresh-on-miss retry never
    fires. A read-modify-write that trusts that hit re-applies work already
    folded into the newer version, and the content-hash precondition that
    should catch it is checked with the same lagging read and passes. Pay
    the metadata round-trip where the answer feeds a write."""
    if strong and read_your_writes_enabled():
        return await ch.query_one(sql.rstrip() + "\n        " + _SEQUENTIAL + "\n", params=params)
    row = await ch.query_one(sql, params=params)
    if row is None and fresh and _reads_a_miss_again():
        row = await ch.query_one(sql.rstrip() + "\n        " + _SEQUENTIAL + "\n", params=params)
    return row


async def get_by_key(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
    include_tombstoned: bool = False,
    fresh: bool = False,
    strong: bool = False,
    include_expired: bool = True,
) -> MemoryRow | None:
    """Return the active memory at this identity + key, or None.

    Under the wildcard agent several agents may hold the key: a live served row
    (`active`, `conflicted`) answers before a retired, proposed, duplicate or deleted
    one, the newest first within each, so an op that names a key and no agent acts on
    the row a read serves, not on a namesake a resolve retired after it. The key is read
    over the namespace and the shadow rows the request may read, picked in the same order.

    `include_expired=False` hides a row whose `expires_at` has passed, the
    way search does; the default keeps expired rows visible because most
    callers are write paths that must carry the row's columns
    forward (set, touch, lock, delete) or decide about its expiry
    (update_by_id's EXPIRED).

    FINAL because loom.memory is ReplacingMergeTree(version).

    `include_tombstoned=True` keeps tombstoned rows so callers
    (memory.restore) can rebuild a full version row via
    build_memory_version_row.

    `scope`: the request's read scope (`identity.domain.read_scope`); a
    write path that reads the row it replaces passes `WHOLE_NAMESPACE`.

    A head the request's label scope leaves out reads as None. A write that goes above
    the key's head, or refuses or scrubs by it, calls `get_by_key_for_write`. The head
    served is noted for the request's audit rows that name it (`audit_label.note`).
    """
    row = await _get_by_key(
        identity,
        memory_key,
        for_write=False,
        scope=scope,
        ch=ch,
        include_tombstoned=include_tombstoned,
        fresh=fresh,
        strong=strong,
        include_expired=include_expired,
    )
    if row is not None:
        audit_label.note(row)
    return row


async def get_by_key_for_write(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
    include_tombstoned: bool = False,
    fresh: bool = False,
    strong: bool = False,
) -> MemoryRow | None:
    """The head `get_by_key` reads inside `scope`, none left out by the request's label
    scope: a write that goes above the key's head (`memory.set`), or whose refusals guard
    live data (a redaction's live version and lock, the key a summary may take), must see
    the head whatever its caller may read, so it keeps the head's memory_id and label
    columns and answers to its lock and pin. A read that serves the row calls
    `get_by_key`."""
    return await _get_by_key(
        identity,
        memory_key,
        for_write=True,
        scope=scope,
        ch=ch,
        include_tombstoned=include_tombstoned,
        fresh=fresh,
        strong=strong,
    )


async def _get_by_key(
    identity: Identity,
    memory_key: str,
    *,
    for_write: bool,
    scope: ReadFilters,
    ch: _CHClient | None,
    include_tombstoned: bool,
    fresh: bool,
    strong: bool,
    include_expired: bool = True,
) -> MemoryRow | None:
    """`get_by_key`'s read; `for_write` leaves out no row (`get_by_key_for_write`)."""
    ch = ch or _default_client()
    if pg.enabled():
        head = await pg_memory.head_by_key(
            (
                identity.org,
                identity.namespace,
                identity.agent,
                identity.user_id,
                identity.session_id,
                memory_key,
            ),
            scope=scope,
            for_write=for_write,
            include_tombstoned=include_tombstoned,
            include_expired=include_expired,
        )
        if head is None:
            return None
        return _hydrate(head)
    if for_write:
        label = label_scope.every_row(identity.namespace)
    else:
        label = await label_scope.scope(identity.org, [identity.namespace])
    tomb_clause = "" if include_tombstoned else " AND tombstoned_at IS NULL"
    if not include_expired:
        tomb_clause += " AND (expires_at IS NULL OR expires_at > now())"
    params: dict[str, Any] = {
        "org": identity.org,
        "agent": identity.agent,
        "uid": identity.user_id,
        "sid": identity.session_id,
        "key": memory_key,
    }
    # Wildcard agent ⇒ the key under any agent: a served row first, then the most
    # recently written (`WILDCARD_KEY_ORDER`). A named user or session still filters,
    # as `get_many_by_keys` reads them; '-' and '*' open the axis.
    if identity.agent == "*":
        identity_clause = "".join(
            f" AND {column} = {{{param}:String}}"
            for column, param, value in (
                ("user_id", "uid", identity.user_id),
                ("session_id", "sid", identity.session_id),
            )
            if named(value, wildcard=True)
        )
        order_clause = f"ORDER BY {WILDCARD_KEY_ORDER}"
    else:
        identity_clause = (
            "AND agent = {agent:String} AND user_id = {uid:String} AND session_id = {sid:String}"
        )
        # A key may hold a head under the namespace and one under a shadow it reads: one
        # is picked as the wildcard read picks it, and as the Postgres authority does.
        shadowed = label_scope.reads_shadows(label, [identity.namespace])
        order_clause = f"ORDER BY {WILDCARD_KEY_ORDER}" if shadowed else ""
    identity_clause += scope_and(scope, params)
    # The sort key goes in PREWHERE, applied per
    # part before the FINAL merge, so only the granules that hold the key
    # read their remaining ~60 columns. Sort-key columns are identical across
    # a row's versions, so the filter cannot drop a newer version or
    # resurrect an older one: the namespace names alone go there. The label
    # condition, `tombstoned_at` and `expires_at` are not key columns and
    # stay in WHERE, after the merge, so a hidden head hides its key.
    # A point read's cost is the value column of the granule that holds the
    # row, whatever the statement shape (the same row read with or without
    # FINAL, located first or not, costs one granule); the table's granule is
    # small. One statement.
    row = await _point_lookup(
        ch,
        f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE org = {{org:String}}
          AND {label_scope.key_sql(label, params)}
          AND memory_key = {{key:String}}
          {identity_clause}
        WHERE {label_scope.namespaces_sql(label, params)}{tomb_clause}
        {order_clause}
        LIMIT 1
        """,
        params,
        fresh=fresh,
        strong=strong,
    )
    if row is None:
        return None
    return _hydrate(row)


async def live_heads_of_key(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    strong: bool,
    include_tombstoned: bool = False,
    own_actor: str = "",
    ch: _CHClient | None = None,
) -> list[MemoryRow]:
    """The key's live head under its target and under the target's derived shadow, each
    the one `get_by_key` would read under that name (an expired one included), whatever
    the request's label scope admits: the pair a keyed write supersedes across both names
    (`server.memory.domain.labels.pair_of` splits it). The caller serves, compares and
    counts only the head the scope admits. Under the wildcard agent a name holds a head
    per identity, and the one taken there is a live head before a deleted one, then one the
    scope admits (with `own_actor`, a write's writer, its own shadow heads too) before any
    other, then as `get_by_key` orders them, so a head the caller cannot read never hides
    one it can. `strong`: read with sequential consistency, as a write's read of the head it
    replaces is. `include_tombstoned`: a name's deleted head too, which a write goes above.
    Under the Postgres authority, from the authority, which orders a name's heads by the
    scope, then as `get_by_key` does: there a deleted head can come before a live proposal."""
    target = target_of(identity.namespace)
    if pg.enabled():
        heads = await pg_memory.live_heads_of_key(
            (
                identity.org,
                target,
                identity.agent,
                identity.user_id,
                identity.session_id,
                memory_key,
            ),
            scope=scope,
            include_tombstoned=include_tombstoned,
            own_actor=own_actor,
        )
        return [_hydrate(h) for h in heads]
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": identity.org,
        "names": key_names(target),
        "key": memory_key,
    }
    axes = [
        ("agent", "agent", identity.agent),
        ("user_id", "uid", identity.user_id),
        ("session_id", "sid", identity.session_id),
    ]
    if identity.agent == "*":
        # A named user or session still filters; '-' and '*' open the axis.
        axes = [axis for axis in axes[1:] if named(axis[2], wildcard=True)]
        label = await label_scope.scope(identity.org, [target])
        admitted = label_scope.namespaces_sql(
            label, params, own_actor=own_actor, table="loom.memory"
        )
        order = f"(tombstoned_at IS NULL) DESC, {admitted} DESC, {WILDCARD_KEY_ORDER}"
    else:
        order = "version DESC"
    identity_clause = "".join(f" AND {column} = {{{param}:String}}" for column, param, _ in axes)
    params.update({param: value for _, param, value in axes})
    identity_clause += scope_and(scope, params)
    live = "" if include_tombstoned else "WHERE tombstoned_at IS NULL"
    # The newest head under each name, as `get_by_key` picks one under one name.
    sql = f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE org = {{org:String}}
          AND namespace IN {{names:Array(String)}}
          AND memory_key = {{key:String}}
          {identity_clause}
        {live}
        ORDER BY namespace, {order}
        LIMIT 1 BY namespace
        """
    if strong and read_your_writes_enabled():
        sql = sql.rstrip() + "\n        " + _SEQUENTIAL + "\n"
    return [_hydrate(r) for r in await ch.query_all(sql, params=params)]


# Each id's newest version, without FINAL: memory_id is found by its bloom-filter skip
# index, which FINAL re-expands to every granule of the key range. The namespace names
# (`/*key*/`) prune before the versions are resolved; the label condition (`/*label*/`)
# is tested after, on the newest version's label columns while it reads them.
_STATUSES_SQL = """
        SELECT toString(memory_id) AS id,
               argMax(status, version) AS status,
               argMax(superseded_by, version) AS superseded_by,
               -- argMax skips NULLs: take it over the flag, or a restored row reads deleted.
               argMax(tombstoned_at IS NOT NULL, version) AS deleted,
               argMax(ifNull(expires_at <= now(), 0), version) AS expired/*newest_label*/
        FROM loom.memory
        PREWHERE org = {org:String} AND /*key*/
        WHERE memory_id IN {ids:Array(UUID)}/*scope*/
        GROUP BY namespace, memory_id
        HAVING /*label*/
        SETTINGS select_sequential_consistency = 1
        """


def _newest_by_ids_sql(
    sql: str, label: LabelScope, scope: ReadFilters, params: dict[str, Any]
) -> str:
    """`sql`, a read of each id's newest version, with its namespace names, read scope,
    label condition and the label columns it tests bound in `params` (`label_scope.fill`)."""
    return label_scope.fill(sql, label, params).replace("/*scope*/", scope_and(scope, params))


async def statuses_by_ids(
    org: str, namespace: str, ids: list[str], *, scope: ReadFilters, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """[{memory_id, status, superseded_by, expired}] for the ids among `ids` the namespace
    holds inside `scope`, read strongly; a tombstoned row's status is `deleted`, a row past
    its expiry the sweep has not reached is `expired`, and an id whose newest version the
    request's label scope leaves out is absent. An id whose row a write of the same key
    replaced under another id (two first writes of a key racing each mint one) drops out
    once the table's parts merge, as a read by id answers found=false."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": ids}
    label = await label_scope.scope(org, [namespace])
    sql = _newest_by_ids_sql(_STATUSES_SQL, label, scope, params)
    return [
        {
            "memory_id": str(r["id"]),
            "status": "deleted" if r["deleted"] else str(r["status"]),
            "superseded_by": str(r["superseded_by"] or ""),
            "expired": bool(r["expired"] and not r["deleted"]),
        }
        for r in await query_all_sliced(ch, sql, params, "ids")
    ]


# `_STATUSES_SQL`'s shape for the newest version alone. `lapsed` is a `high` row past
# its retention, which a read by id serves to nobody.
_LIVE_VERSIONS_SQL = """
        SELECT toString(memory_id) AS id,
               max(version) AS newest,
               argMax(tombstoned_at IS NOT NULL, version) AS deleted,
               argMax(sensitivity = 'high' AND ifNull(expires_at <= now(), 0), version)
                   AS lapsed/*newest_label*/
        FROM loom.memory
        PREWHERE org = {org:String} AND /*key*/
        WHERE memory_id IN {ids:Array(UUID)}/*scope*/
        GROUP BY namespace, memory_id
        HAVING /*label*/
        SETTINGS select_sequential_consistency = 1
        """


async def versions_by_ids(
    org: str, namespace: str, ids: list[str], *, scope: ReadFilters, ch: _CHClient | None = None
) -> dict[str, int]:
    """The newest version of each id among `ids` whose row the namespace holds live
    inside `scope`, read strongly: a tombstoned id, one outside the scope or the request's
    label scope and a `high` row past its retention are absent, as a read by id finds none
    of them. Each mode reads the store `get_by_id` reads, so a version compares with one
    read by id."""
    if pg.enabled():
        return await pg_memory.live_versions_by_ids(org, namespace, ids, scope=scope)
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": ids}
    label = await label_scope.scope(org, [namespace])
    sql = _newest_by_ids_sql(_LIVE_VERSIONS_SQL, label, scope, params)
    return {
        str(r["id"]): int(r["newest"])
        for r in await query_all_sliced(ch, sql, params, "ids")
        if not r["deleted"] and not r["lapsed"]
    }


# The rows a memory was derived from: the `derived_from` links under its key that name
# it. A tombstoned link counts too: a source an erasure removed is a source not known.
# Read-your-writes, as the history below: the row may have been written a moment ago.
_DERIVED_LINKS_SQL = """
        SELECT toString(evidence_id) AS source_id
        FROM loom.memory_belief_sources
        WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}
        GROUP BY evidence_id
        HAVING argMax(memory_id, created_at) = {mid:UUID}
           AND argMax(support_type, created_at) = 'derived_from'
        ORDER BY evidence_id
        LIMIT {limit:UInt32}
        SETTINGS select_sequential_consistency = 1
        """

# Every class each id's versions held, from the history: a merged-away source is
# tombstoned, and a row rewritten as `derived` held another class before. `AS id`, not
# `AS memory_id`: a same-name alias shadows the column the filter reads.
_VERSION_CLASSES_SQL = """
        SELECT toString(memory_id) AS id,
               argMax(memory_key, version) AS key,
               source_class
        FROM loom.memory_versions
        PREWHERE org = {org:String} AND namespace = {ns:String}
        WHERE memory_id IN {ids:Array(UUID)}
        GROUP BY memory_id, source_class
        ORDER BY id, source_class
        LIMIT {cap:UInt32}
        SETTINGS select_sequential_consistency = 1
        """
# The classes one id's versions can hold: more than the six there are.
_CLASSES_PER_ID = 8  # not a setting: the bound of the statement above


async def derived_sources(
    org: str,
    namespace: str,
    memory_id: str,
    memory_key: str,
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """What a `derived` row was derived from, as [{memory_id, memory_key, source_class}]:
    one entry per class each of its `derived_from` rows ever held, and per class its own
    versions held (under its own id). A linked row the history does not hold comes with
    an empty class; the derived row itself comes with the classes the history shows,
    none while its first version is not there yet. At most `limit` linked rows are
    read."""
    ch = ch or _default_client()
    scope: dict[str, Any] = {"org": org, "ns": namespace}
    links = await ch.query_all(
        _DERIVED_LINKS_SQL, params=scope | {"key": memory_key, "mid": memory_id, "limit": limit}
    )
    ids = [memory_id, *(str(r["source_id"]) for r in links)]
    rows = await ch.query_all(
        _VERSION_CLASSES_SQL, params=scope | {"ids": ids, "cap": len(ids) * _CLASSES_PER_ID}
    )
    out = [
        {
            "memory_id": str(r["id"]),
            "memory_key": str(r["key"]),
            "source_class": str(r["source_class"] or ""),
        }
        for r in rows
    ]
    held = {r["memory_id"] for r in out}
    out += [
        {"memory_id": mid, "memory_key": "", "source_class": ""}
        for mid in ids
        if mid != memory_id and mid not in held
    ]
    return out


def _live_heads_sql(label: LabelScope, params: dict[str, Any], own_actor: str = "") -> str:
    """One row for each key whose newest row carries one of the ids, in `label`'s names
    (`key_sql`), or in every namespace of the org for an org-wide `label`, each with the
    newest version's label columns while `label`'s condition reads them: an org-wide
    scope reads them while it leaves out rows of some namespace, and each head is then
    judged by its own namespace's scope (`_readable`). With `own_actor`, a write's writer,
    the names are every target's shadow too, and each head carries its label columns and
    its writer, which the own-writer clause tests (`label_scope.admits`).

    Judged per key: a namespace restored into itself under another agent holds an id
    under two keys, one deleted leaves the other live, and a restore over a key replaces
    its id without a delete. An alias named as its column would shadow the column the
    expression reads, and argMax skips a null argument, so the nullable time is read
    through a tuple; the label columns keep their names, since no other expression reads
    them. The answer is bounded by the ids asked and the keys that hold them."""
    names = (
        ""
        if label.targets is None
        else " AND " + label_scope.key_sql(label, params, own_actor=own_actor, table="loom.memory")
    )
    columns = ""
    if label.reads_labels or own_actor:
        # A capped shadow's head is judged by its entries too (`label_scope.admits`).
        entries = "argMax(input_namespaces, version) AS input_namespaces"
        columns = f", {label_scope.NEWEST_LABEL}, {entries}"
    if own_actor:
        columns += ", argMax(actor, version) AS actor"
    return f"""
        SELECT namespace,
               toString(argMax(memory_id, version)) AS id,
               argMax(tuple(tombstoned_at), version).1 AS deleted_at,
               toString(argMax(status, version)) AS head_status,
               argMax(redacted_at IS NOT NULL, version) AS redacted{columns}
        FROM loom.memory
        WHERE org = {{org:String}}
          AND (namespace, agent, user_id, session_id, memory_key) IN (
              SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory
              WHERE org = {{org:String}} AND memory_id IN {{ids:Array(UUID)}}{names})
        GROUP BY namespace, agent, user_id, session_id, memory_key
        HAVING argMax(memory_id, version) IN {{ids:Array(UUID)}}
        ORDER BY namespace, id
        """


async def live_heads(
    org: str,
    ids: Sequence[str],
    namespaces: Sequence[str] | None = None,
    *,
    strong: bool,
    ch: _CHClient | None = None,
    own_actor: str = "",
) -> list[IdHead]:
    """The head of each key of `org` whose newest row carries one of `ids`, deleted,
    rejected and redacted heads included: a namespace that holds an id under two keys
    answers two. An id that is no UUID holds no head. `strong`: read with sequential
    consistency. More than `LIVE_HEADS_IDS_MAX` ids is a ValueError.

    A head the request's label scope leaves out is absent, unless `own_actor`, a write's
    writer, wrote it in a derived shadow (`label_scope.OWN_ACTOR_COLUMNS`):
    - `namespaces` given: the heads in these and their readable shadows, the same names
      under either authority, judged by the request's scope of them; an empty list reads
      none. On ClickHouse the namespaces go a form field a statement, and each head is
      judged after its version is resolved (`label_scope.admits`).
    - None: the heads of every namespace of `org` under the request's org-wide scope.
      While that scope leaves rows out, the heads carry their label columns and each is
      judged by its own namespace's scope (`_readable`). An org-wide read serves no shadow
      row, so an id held in a shadow is read again under its target's names
      (`_org_wide`)."""
    if len(ids) > LIVE_HEADS_IDS_MAX:
        raise ValueError(f"live_heads reads at most {LIVE_HEADS_IDS_MAX} ids a call")
    wanted: set[str] = set()
    for memory_id in ids:
        try:
            wanted.add(str(UUID(memory_id)))
        except ValueError:
            continue
    if not wanted or (namespaces is not None and not namespaces):
        return []
    label = await label_scope.scope(org, namespaces)
    if pg.enabled():
        heads = await pg_memory.live_heads(org, sorted(wanted), label, own_actor=own_actor)
        if label.targets is not None:
            return heads
        return await _org_wide(org, heads, label, strong=strong, ch=ch, own_actor=own_actor)
    ch = ch or _default_client()
    sequential = strong and read_your_writes_enabled()
    params: dict[str, Any] = {"org": org, "ids": sorted(wanted)}
    sql = _live_heads_sql(label, params, own_actor) + (_SEQUENTIAL if sequential else "")
    if label.targets is None:
        rows = await ch.query_all(sql, params=params)
    else:
        rows = await query_all_sliced(ch, sql, params, label_scope.names_param())
    heads = [
        IdHead(
            namespace=str(r["namespace"]),
            memory_id=str(r["id"]),
            tombstoned_at=r["deleted_at"],
            status=str(r["head_status"]),
            redacted=bool(r["redacted"]),
            reach_removed=tuple(r.get("reach_removed") or ()),
            label_set_id=int(r.get("label_set_id") or 0),
            actor=str(r.get("actor") or ""),
            input_namespaces=tuple(r.get("input_namespaces") or ()),
        )
        for r in rows
    ]
    if label.targets is None:
        return await _org_wide(org, heads, label, strong=strong, ch=ch, own_actor=own_actor)
    return [
        h for h in heads if label_scope.admits(h, label, own_actor=own_actor, table="loom.memory")
    ]


async def _org_wide(
    org: str,
    heads: list[IdHead],
    label: LabelScope,
    *,
    strong: bool,
    ch: _CHClient | None,
    own_actor: str,
) -> list[IdHead]:
    """The heads of an org-wide read of ids the request may read (`_readable`), and the
    shadow heads among them read again under their targets' names: an org-wide read
    serves no shadow row, but an id held in a shadow is its target's, so it is judged as
    a read naming the target judges it, by the target's label scope. No second statement
    runs when no head is a shadow's."""
    kept = await _readable(org, heads, label)
    shadowed = [h for h in heads if is_shadow(h.namespace)]
    if not shadowed:
        return kept
    again = await live_heads(
        org,
        sorted({h.memory_id for h in shadowed}),
        sorted({target_of(h.namespace) for h in shadowed}),
        strong=strong,
        ch=ch,
        own_actor=own_actor,
    )
    return [*kept, *(h for h in again if is_shadow(h.namespace))]


async def _readable(org: str, heads: list[IdHead], label: LabelScope) -> list[IdHead]:
    """The heads the request may read under the org-wide `label` they were read under.
    An org-wide read serves no shadow row, so a shadow's head is left out whatever its
    label set. While `label` leaves rows out, each other head is judged by its namespace's
    label scope (`label_scope.admits`), as a read by id of that namespace judges its row;
    otherwise the heads carry no label column and that one scope keeps them all."""
    heads = [h for h in heads if not is_shadow(h.namespace)]
    if not label.reads_labels:
        return heads
    scopes = {ns: await label_scope.scope(org, [ns]) for ns in {h.namespace for h in heads}}
    return [h for h in heads if label_scope.admits(h, scopes[h.namespace])]


async def namespaces_of_id(
    org: str, memory_id: str, *, strong: bool, ch: _CHClient | None = None, own_actor: str = ""
) -> list[str]:
    """The namespaces of `org` whose head of `memory_id` is live (a namespace restored
    from another's snapshot keeps its memory ids), a head in a derived shadow counted as
    its target's, which a read by id authorizes and fetches through its label scope
    (`id_namespace.namespace_for_id`). A miss is read again with sequential
    consistency, as a point read's is: the id may have been handed out moments ago.
    `strong`: read with sequential consistency at once, for a write that acts on the
    answer. `own_actor`: a write's writer, whose own derived shadow heads count too."""
    if pg.enabled():
        heads = await live_heads(org, [memory_id], strong=strong, own_actor=own_actor)
        return _live_namespaces(heads)
    live = _live_namespaces(
        await live_heads(org, [memory_id], strong=strong, ch=ch, own_actor=own_actor)
    )
    if not live and not strong and _reads_a_miss_again():
        live = _live_namespaces(
            await live_heads(org, [memory_id], strong=True, ch=ch, own_actor=own_actor)
        )
    return live


def _live_namespaces(heads: Sequence[IdHead]) -> list[str]:
    """The namespaces whose head is live, a derived shadow's counted as its target's."""
    return sorted({target_of(h.namespace) for h in heads if h.tombstoned_at is None})


async def get_by_id(
    memory_id: str,
    *,
    scope: ReadFilters,
    org: str,
    namespace: str,
    ch: _CHClient | None = None,
    include_usage_totals: bool = False,
    fresh: bool = False,
    strong: bool = False,
    include_tombstoned: bool = False,
    own_actor: str = "",
) -> MemoryRow | None:
    """Lookup by surrogate ID within `org`. Used by ops that address memories by their
    UUID rather than the (identity, key) tuple — `memory.update_by_id`,
    conflict-resolution flows, audit-log replays.

    `namespace`: the row of that namespace. A namespace restored from another's snapshot
    keeps its memory ids, so every lookup names the namespace; an op addressed by the id
    alone finds it first (`id_namespace.namespace_for_id`).

    `fresh`: the row may have been written moments ago — on a miss, read once more
    with sequential consistency (see `_point_lookup`).

    `scope`: a row outside the read scope is not found (None), never refused.
    `include_tombstoned`: a deleted row is returned too, as get_by_key's.
    `own_actor`: a write's writer, whose own rows in the namespace's derived shadow are
    found too (`label_scope.OWN_ACTOR_COLUMNS`); a read never passes it.

    The row found is noted for the request's audit rows that name it (`audit_label.note`),
    a writer's own shadow row too, as the row builders note it when it is written.
    """
    ch = ch or _default_client()
    row = await _row_by_id(
        memory_id,
        scope=scope,
        org=org,
        namespace=namespace,
        ch=ch,
        fresh=fresh,
        strong=strong,
        include_tombstoned=include_tombstoned,
        own_actor=own_actor,
    )
    if row is None:
        return None
    audit_label.note(row)
    return await _overlay_usage_totals(row, ch) if include_usage_totals else row


async def _row_by_id(
    memory_id: str,
    *,
    scope: ReadFilters,
    org: str,
    namespace: str,
    ch: _CHClient,
    fresh: bool,
    strong: bool,
    include_tombstoned: bool,
    own_actor: str,
) -> MemoryRow | None:
    """`get_by_id`'s read, under either authority, without the usage totals."""
    if pg.enabled():
        head = await pg_memory.head_by_id(
            memory_id,
            scope=scope,
            org=org,
            namespace=namespace,
            include_tombstoned=include_tombstoned,
            own_actor=own_actor,
        )
        return None if head is None else _hydrate(head)
    try:
        mid = str(UUID(memory_id))
    except ValueError:
        return None  # a text that is no id names no row, as under the other authority
    params: dict[str, Any] = {"mid": mid, "org": org}
    label = await label_scope.scope(org, [namespace])
    # the namespace names alone
    names = label_scope.key_sql(label, params, own_actor=own_actor, table="loom.memory")
    org_pred = f"AND org = {{org:String}} AND {names}" + scope_and(scope, params)
    # Discover the row's created_at and memory_key without FINAL, then read by them.
    # loom.memory is sorted by (org, namespace, agent, user_id, session_id, memory_key);
    # memory_id is not in the sort key and is found by its bloom-filter skip index, but
    # under FINAL the skip-index selection is re-expanded to every granule that shares
    # the primary-key range (PrimaryKeyExpand): every column of most granules, ~300 MiB
    # for one row. The key columns never change across a memory's versions, so any
    # version answers phase 1 (an id under two keys of the namespace comes from a restore,
    # which keeps `created_at`); phase 2 reads under FINAL where the key leaves nothing
    # to expand (2 granules).
    key = await _point_lookup(
        ch,
        f"""
        SELECT created_at, memory_key
        FROM loom.memory
        WHERE memory_id = {{mid:UUID}} {org_pred}
        LIMIT 1
        """,
        params,
        fresh=fresh,
        strong=strong,
    )
    if key is None:
        return None
    # The sort-key columns go in PREWHERE (per part, before the FINAL merge), the read
    # scope's and the namespace names among them: phase 2 picks the newest of the id's
    # rows on the key, in scope as phase 1 was. The label condition, created_at,
    # memory_id and the tombstone are not key columns and stay in WHERE.
    prewhere = [
        "org = {org:String}",
        names,
        "memory_key = {k:String}",
        *scope_where(scope, params),
    ]
    where = [
        label_scope.namespaces_sql(label, params, own_actor=own_actor, table="loom.memory"),
        "created_at = {ca:DateTime}",
        "memory_id = {mid:UUID}",
    ]
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    params = {**params, "ca": key["created_at"], "k": str(key["memory_key"])}

    row = await _point_lookup(
        ch,
        f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE {" AND ".join(prewhere)}
        WHERE {" AND ".join(where)}
        ORDER BY version DESC
        LIMIT 1
        """,
        params,
        fresh=fresh,
        strong=strong,
    )
    return None if row is None else _hydrate(row)


# The identity keys any version of each id was written under, read without FINAL for
# the reason `get_by_id` gives.
_LOCATE_IDS_SQL = """
        SELECT DISTINCT agent, user_id, session_id, memory_key
        FROM loom.memory
        WHERE memory_id IN {ids:Array(UUID)}
          AND org = {org:String} AND namespace = {ns:String}
        """


async def heads_by_ids(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
) -> dict[str, MemoryRow]:
    """`heads_by_ids_for_write`, less the heads the namespace's label scope leaves out
    (`label_scope.admits`). Each head served is noted for the request's audit rows that
    name it (`audit_label.note`)."""
    heads = await heads_by_ids_for_write(org, namespace, memory_ids, ch=ch, strong=strong)
    label = await label_scope.scope(org, [namespace])
    served = {given: head for given, head in heads.items() if label_scope.admits(head, label)}
    for head in served.values():
        audit_label.note(head)
    return served


async def heads_by_ids_for_write(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
) -> dict[str, MemoryRow]:
    """`get_by_id` over the whole namespace for many ids: each live id's head, keyed by each
    spelling of the id given. An id that is not a UUID, deleted, or no longer the head of
    its key is absent. `strong` reads with sequential consistency, as
    `get_by_id(strong=True)` does.

    No head is left out by the request's label scope: a write path rewrites every head it
    names, each carrying its label columns into the version written. A read that serves
    rows calls `heads_by_ids`. A person erasure's added rows read through it too
    (`id_namespace.heads_with_admission`), which judges each head's admission itself. On
    ClickHouse, a statement per slice of ids locates their keys and one per slice of keys
    reads those keys' heads under FINAL, instead of two per id."""
    canonical: dict[str, str] = {}  # each spelling given -> the id
    for mid in map(str, memory_ids):
        try:
            canonical[mid] = str(UUID(mid))
        except ValueError:
            continue
    ids = sorted(set(canonical.values()))
    if not ids:
        return {}
    if pg.enabled():
        heads = {
            mid: _hydrate(row)
            for mid, row in (await pg_memory.heads_by_ids(org, namespace, ids)).items()
        }
    else:
        heads = await _clickhouse_heads_by_ids(org, namespace, ids, ch=ch, strong=strong)
    return {given: heads[mid] for given, mid in canonical.items() if mid in heads}


async def _clickhouse_heads_by_ids(
    org: str, namespace: str, ids: list[str], *, ch: _CHClient | None, strong: bool
) -> dict[str, MemoryRow]:
    ch = ch or _default_client()
    sequential = strong and read_your_writes_enabled()
    located = await query_all_sliced(
        ch,
        _LOCATE_IDS_SQL + (_SEQUENTIAL if sequential else ""),
        {"ids": ids, "org": org, "ns": namespace},
        "ids",
    )
    keys = sorted(
        {
            (org, namespace, r["agent"], r["user_id"], r["session_id"], r["memory_key"])
            for r in located
        }
    )
    rows = await memory_rows_by_identity_keys(keys, ch=ch, sequential=sequential)
    # An id found under two keys (a restore) answers with its newer head. A key whose head
    # is another id's row is that id's head; `heads_by_ids` keeps only the ids asked.
    heads: dict[str, MemoryRow] = {}
    for row in rows.values():
        mid = str(row.memory_id)
        if mid not in heads or row.version > heads[mid].version:
            heads[mid] = row
    return heads


async def memory_rows_by_identity_keys(
    keys: Sequence[IdentityKey],
    *,
    ch: _CHClient | None = None,
    sequential: bool = False,
    include_tombstoned: bool = False,
    max_value_chars: int | None = None,
) -> dict[IdentityKey, MemoryRow]:
    """`get_by_key` for N exact identity keys, in statements whose keys each fit one form
    field (`query_all_sliced`): the same projection under FINAL, the full sort key in
    PREWHERE, tombstones filtered after the merge (kept with `include_tombstoned`). Keyed
    by the six-tuple; a key with no such row is absent. `sequential` reads with
    sequential consistency (a write decides on the answer). Under Postgres, the
    authority's heads (`pg_memory.heads_by_keys`)."""
    if not keys:
        return {}
    if pg.enabled():
        heads = await pg_memory.heads_by_keys(
            keys, include_tombstoned=include_tombstoned, max_value_chars=max_value_chars
        )
        return {k: _hydrate(h) for k, h in heads.items()}
    ch = ch or _default_client()
    # Bound a slice at a time: one parameter holds as many keys as a form field does.
    where = []
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    if max_value_chars is not None:
        # The stored text, named by its table: a bare `value` here reads the served alias.
        where.append(
            "length(memory.value) <= {value_cap:UInt64} AND "
            "length(toString(value_json)) <= {value_cap:UInt64}"
        )
    rows = await query_all_sliced(
        ch,
        f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        {("WHERE " + " AND ".join(where)) if where else ""}
        {_SEQUENTIAL if sequential else ""}
        """,
        {"keys": list(keys), "value_cap": max_value_chars},
        "keys",
    )
    return {identity_key(r): _hydrate(r) for r in rows}


# What a write's label is decided by of a key's head (`label_heads_by_identity_keys`).
_IDENTITY_LABEL_HEAD_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, version, input_namespaces, "
    "label_set_id, reach_removed"
)


async def label_heads_by_identity_keys(
    keys: Sequence[IdentityKey], *, include_tombstoned: bool = False, ch: _CHClient | None = None
) -> dict[IdentityKey, dict[str, Any]]:
    """The live head of each of N exact identity keys, as `memory_rows_by_identity_keys`
    reads it with sequential consistency, with only what a write's label is decided by:
    the identity, `version`, `input_namespaces`, `label_set_id` and `reach_removed`, no
    value. With `include_tombstoned` the head is the newest row, a deleted one included,
    and carries `tombstoned_at` too: a datetime under ClickHouse and the stored text under
    Postgres, which also returns an expiry flag for the publication check.
    A caller tests only whether the deletion time is None. Keyed by the six-tuple; a key
    with no such head is absent. Under Postgres, the authority's heads. The heads pick
    the version a write revises and the label it keeps, so each statement is a decision
    statement."""
    if not keys:
        return {}
    with query_step_tag("label_heads"), decision_reads():
        if pg.enabled():
            return await pg_memory.label_heads_by_identity_keys(
                keys, include_tombstoned=include_tombstoned
            )
        columns = _IDENTITY_LABEL_HEAD_COLUMNS + (", tombstoned_at" if include_tombstoned else "")
        rows = await query_all_sliced(
            ch or _default_client(),
            f"""SELECT {columns}
            FROM loom.memory FINAL
            PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                     IN {{keys:{_IDENTITY_KEY_TUPLE}}}
            {"" if include_tombstoned else "WHERE tombstoned_at IS NULL"}
            {_SEQUENTIAL}
            """,
            {"keys": list(keys)},
            "keys",
        )
    return {identity_key(r): r for r in rows}


async def live_ids_by_identity_keys(
    keys: Sequence[IdentityKey], *, ch: _CHClient | None = None
) -> dict[IdentityKey, str]:
    """The memory id of the live head of each of N exact identity keys, read as
    `label_heads_by_identity_keys` reads the head, and nothing else of it. Keyed by the
    six-tuple; a key with no live head is absent. Under Postgres, the authority's heads."""
    if not keys:
        return {}
    if pg.enabled():
        return await pg_memory.live_ids_by_keys(keys)
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT org, namespace, agent, user_id, session_id, memory_key,
               toString(memory_id) AS mid
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        WHERE tombstoned_at IS NULL
        {_SEQUENTIAL}
        """,
        {"keys": list(keys)},
        "keys",
    )
    return {identity_key(r): str(r["mid"]) for r in rows}


_GUIDANCE_COLUMNS = (
    "memory_id",
    "memory_type",
    "version",
    "source_class",
    "status",
    "requires_review",
    "content_sha256",
    "verified_by",
    "verified_at",
    "verified_sha256",
    "confirmed_at",
    "sensitivity",
    "tombstoned_at",
    "redacted_at",
    "expires_at",
    "valid_to",
    "tags",
    "files",
    "source_resource_id",
    "source_trace",
    # The recorded writer, which a taken-up search hit names as its `author`.
    "actor",
    # A pin decides an undecided row (`memory_stage.row_stage`).
    "pinned",
    # Who made the pin and the attestation (`protection.is_protected`).
    "pinned_by",
    "verified_via",
    # What the caller's label condition tests on a parked page's row (`label_scope.admits`).
    "label_set_id",
    "reach_removed",
    "input_namespaces",
)


async def count_belief_support(ch: _CHClient, org: str, keys: list[tuple[str, str]]) -> int:
    """Count live belief sources for the given namespace and memory key pairs."""
    rows = await ch.query_all(
        """
        SELECT count() AS n
        FROM (
            SELECT namespace, memory_key, evidence_id,
                   argMax(tombstoned_at, created_at) AS tomb_latest
            FROM loom.memory_belief_sources
            WHERE org = {org:String}
              AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))}
            GROUP BY namespace, memory_key, evidence_id
            HAVING tomb_latest IS NULL
        )
        """,
        params={"org": org, "keys": keys},
    )
    return int(rows[0]["n"]) if rows else 0


async def evidence_turn_rows(
    ch: _CHClient, org: str, namespace: str, ids: list[str], scope: ReadFilters
) -> list[dict[str, Any]]:
    """The live `loom.memory_evidence` rows of `ids` in the caller's read `scope`, each
    with the session (`ev_session`) and the metadata `msg_id` (`turn_id`) of the turn it
    copies. Versioned, not FINAL: the latest row per id."""
    params: dict[str, Any] = {"o": org, "n": namespace, "ids": ids}
    return await ch.query_all(
        "SELECT toString(evidence_id) AS eid, argMax(role, created_at) AS role, "
        "argMax(observed_at, created_at) AS observed_at, "
        "argMax(content, created_at) AS content, "
        # Not aliased `session_id`: a narrowed scope filters that column in WHERE.
        "argMax(session_id, created_at) AS ev_session, "
        "JSONExtractString(argMax(metadata, created_at), 'msg_id') AS turn_id, "
        "argMax(tombstoned_at, created_at) AS tomb_latest "
        "FROM loom.memory_evidence "
        "WHERE org = {o:String} AND namespace = {n:String} "
        "AND evidence_id IN {ids:Array(UUID)}"
        + scope_and(scope, params)
        + " GROUP BY evidence_id HAVING tomb_latest IS NULL",
        params,
    )


async def _head_columns(keys: Sequence[IdentityKey], columns: str) -> list[dict[str, Any]]:
    """`columns` of each key's head in ClickHouse, the identity tuple first."""
    return await query_all_sliced(
        _default_client(),
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key,
               {columns}
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        {"keys": sorted(set(keys))},
        "keys",
    )


async def guidance_heads(keys: Sequence[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
    """Current guidance metadata. The heads Postgres serves also carry the procedure
    lifecycle fields; from ClickHouse a reader that decides a procedure's guidance reads
    them apart (`procedure_fields`)."""
    if not keys:
        return {}
    if pg.enabled():
        return await pg_memory.guidance_heads(keys, _GUIDANCE_COLUMNS)
    rows = await _head_columns(keys, ", ".join(_GUIDANCE_COLUMNS))
    return {identity_key(r): r for r in rows}


async def procedure_fields(versions: Mapping[IdentityKey, int]) -> dict[IdentityKey, str]:
    """Each key's `procedure_fields` (`sql.PROCEDURE_GUIDANCE_FIELDS`, '' for a head that is
    no procedure) from ClickHouse, read only for the keys a caller found procedural: the
    expression reads `value_json`, and reading that JSON column reads every dynamic path
    stored in each granule it touches, whatever the row holds. A key whose head is no longer
    the version `versions` names is left out: its fields are another revision's. Postgres
    serves them with the head (`pg_memory.guidance_heads`)."""
    if not versions:
        return {}
    rows = await _head_columns(list(versions), f"version, {PROCEDURE_GUIDANCE_FIELDS}")
    fields: dict[IdentityKey, str] = {}
    for r in rows:
        key = identity_key(r)
        if int(r["version"]) == versions.get(key):
            fields[key] = r["procedure_fields"]
    return fields


# What a row is dated by: when it happened, as its writer stated it, else its write time.
_DATE_COLUMNS = ("valid_at", "created_at")


async def row_dates(
    keys: Sequence[IdentityKey],
) -> dict[IdentityKey, tuple[datetime | None, datetime | None]]:
    """Each head's (valid_at, created_at) by identity key, read as `guidance_heads` reads
    the head; a key with no row is absent."""
    if not keys:
        return {}
    if pg.enabled():
        heads = await pg_memory.guidance_heads(keys, _DATE_COLUMNS)
        return {k: (h.get("valid_at"), h.get("created_at")) for k, h in heads.items()}
    rows = await _head_columns(keys, ", ".join(_DATE_COLUMNS))
    return {identity_key(r): (r["valid_at"], r["created_at"]) for r in rows}


async def clickhouse_head_versions(
    keys: Sequence[IdentityKey], *, ch: _CHClient | None = None
) -> dict[IdentityKey, int]:
    """ClickHouse's head version per identity key, a tombstone included, read with
    sequential consistency: what the projections derived from `loom.memory` judge from,
    whichever store is the authority. A key with no row is absent."""
    if not keys:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key, version
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        {_SEQUENTIAL}
        """,
        {"keys": list(keys)},
        "keys",
    )
    return {identity_key(r): int(r["version"]) for r in rows}


async def served_key_rows(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    besides: tuple[str, str, str],
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The distinct values of `memory_key` in the namespace that search serves, under every
    user, agent and session `scope` may read other than `besides` (agent, user_id,
    session_id); a key's memory.set chunks are shared by all of them, and a caller bounded
    to one user learns nothing of another's rows from them. A row counts when it is live,
    not expired, inside its validity, of a served status and embedded (a searchable type,
    not `sensitivity: high`). `memory_type` and `value` (the stored JSON), once per distinct
    pair. Sequentially consistent, since a delete decides on the answer. Under Postgres,
    from the authority's heads, `besides` included: its head is the delete's tombstone
    unless a write landed above it, which ClickHouse may not hold yet."""
    if pg.enabled():
        now = naive_utc_now()
        served = set(served_statuses())
        heads = await pg_memory.live_key_heads(org, namespace, [memory_key], scope=scope)
        pairs = {
            (str(h["memory_type"]), str(h["value"]))
            for h in heads
            if (h.get("expires_at") is None or h["expires_at"] > now)
            and (h.get("valid_to") is None or h["valid_to"] > now)
            and h.get("status") in served
            and h.get("sensitivity") != "high"
            and h["memory_type"] not in NON_SEARCHABLE_TYPES
        }
        return [{"memory_type": t, "value": v} for t, v in sorted(pairs)]
    ch = ch or _default_client()
    agent, user_id, session_id = besides
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "key": memory_key,
        "agent": agent,
        "uid": user_id,
        "sid": session_id,
        "unsearchable": sorted(NON_SEARCHABLE_TYPES),
    }
    in_scope = scope_and(scope, params)
    return await ch.query_all(
        f"""
        SELECT DISTINCT memory_type, value
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
             AND memory_key = {{key:String}}
        WHERE tombstoned_at IS NULL
          AND {CURRENT_ROWS}
          AND {served_status_sql()}
          AND sensitivity != 'high'
          AND memory_type NOT IN {{unsearchable:Array(String)}}
          AND (agent, user_id, session_id)
              != ({{agent:String}}, {{uid:String}}, {{sid:String}}){in_scope}
        {_SEQUENTIAL}
        """,
        params=params,
    )


# (agent, user_id, session_id, memory_key) of a memory in the namespaces read.
HoldKey = tuple[str, str, str, str]


class Hold(NamedTuple):
    """What keeps a memory's rank from moving with its use or its age."""

    pinned: bool
    held: bool  # under a lock in force, or attested at its current text


def hold_key(row: Mapping[str, Any]) -> HoldKey:
    agent, user_id, session_id, memory_key = (
        str(row.get(c) or "") for c in ("agent", "user_id", "session_id", "memory_key")
    )
    return agent, user_id, session_id, memory_key


async def fetch_holds(
    org: str,
    label: LabelScope,
    idents: Iterable[HoldKey],
    *,
    ch: _Reads,
) -> dict[HoldKey, Hold]:
    """The hold of the newest version at each of `idents` in `label`'s namespaces, read by
    the table's sort key without FINAL."""
    params: dict[str, Any] = {"org": org, "idents": sorted(set(idents))}
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT agent, user_id, session_id, memory_key,
               argMax((pinned, {locked_predicate()} OR {attested_sql()}), version) AS hold
        FROM loom.memory
        WHERE org = {{org:String}} AND {label_scope.key_sql(label, params)}
          AND (agent, user_id, session_id, memory_key)
              IN {{idents:Array(Tuple(String, String, String, String))}}
        GROUP BY agent, user_id, session_id, memory_key
        """,
        params,
        "idents",
    )
    return {hold_key(r): Hold(*map(bool, r["hold"])) for r in rows}


async def key_heads_across_sessions(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    memory_keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest version of each of `memory_keys` across the sessions of the identity
    `(org, namespace, agent, user_id)` that `scope` may read, tombstones and every status
    included: `memory_key`, `deleted`, `head_status`, `head_sha256`, `head_sensitivity`,
    `head_valid_to`, and `head_version`, `head_input_namespaces`, `head_label_set_id` and
    `head_reach_removed`, which a caller judges under the request's label scope.
    Sequentially consistent, since a write decides on the answer; under Postgres, the
    authority's heads."""
    if not memory_keys:
        return []
    if pg.enabled():
        return await pg_memory.key_heads_across_sessions(
            org, namespace, agent, user_id, memory_keys, scope=scope
        )
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "uid": user_id,
        "keys": sorted(set(memory_keys)),
    }
    in_scope = scope_and(scope, params)
    return await ch.query_all(
        f"""
        SELECT memory_key,
               argMax(tombstoned_at IS NOT NULL, version) AS deleted,
               argMax(status, version) AS head_status,
               argMax(content_sha256, version) AS head_sha256,
               argMax(sensitivity, version) AS head_sensitivity,
               argMax(tuple(valid_to), version).1 AS head_valid_to,
               max(version) AS head_version,
               argMax(input_namespaces, version) AS head_input_namespaces,
               argMax(label_set_id, version) AS head_label_set_id,
               argMax(reach_removed, version) AS head_reach_removed
        FROM loom.memory
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND agent = {{agent:String}}
          AND user_id = {{uid:String}}
          AND memory_key IN {{keys:Array(String)}}{in_scope}
        GROUP BY memory_key
        {_SEQUENTIAL}
        """,
        params=params,
    )


async def key_holds_established_fact(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether any identity of the namespace holds `memory_key` as a live, accepted fact
    (active, conflicted or duplicate) in a row the request reads under either name — the
    guard a proposal write takes. A row the request's label scope leaves out refuses
    nothing: the refusal would say it exists. One statement that stops at the first such
    row, read with sequential consistency: it gates a write; under Postgres, from the
    authority's heads."""
    if pg.enabled():
        return await pg_memory.holds_readable_fact(org, namespace, memory_key)
    params: dict[str, Any] = {"org": org, "key": memory_key}
    names = await label_scope.where(params, org=org, targets=[namespace])
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT 1 FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names} AND memory_key = {{key:String}}
          AND tombstoned_at IS NULL AND status IN ('active', 'conflicted', 'duplicate')
        LIMIT 1
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params=params,
    )
    return row is not None


async def keys_holding_facts(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The keys of `keys` that any identity of the namespace holds as a live, accepted
    fact (active, conflicted or duplicate), as `fact_ids_by_keys` reads them."""
    return set(await fact_ids_by_keys(org, namespace, keys, ch=ch))


# The sibling keys of one base key `fact_ids_by_keys` returns at most: a keep replaces
# its writer's siblings, so a base key holds few live ones.
_SIBLINGS_READ = 32
# `fact_ids_by_keys`' leg for the sibling keys of the base keys it is given.
_SIBLING_LEG = (
    " OR (match(memory_key, {sibling:String})"
    " AND replaceRegexpOne(memory_key, {sibling:String}, '') IN {bases:Array(String)})"
)


async def fact_ids_by_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    bases: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """Each key of `keys`, and each sibling key of a base key of `bases` (the base, `_r`
    and 6 hex digits, `capture_review.is_sibling`), that any identity of the namespace
    holds as a live, accepted fact (active, conflicted or duplicate), with the ids of the
    rows that hold it. Read with sequential consistency: it gates a write; under
    Postgres, from the authority's heads. No key and no base issues no statement."""
    wanted, families = sorted(set(keys)), sorted(set(bases))
    if not wanted and not families:
        return {}
    if pg.enabled():
        heads = [
            *await pg_memory.live_key_heads(org, namespace, wanted, scope=WHOLE_NAMESPACE),
            *await pg_memory.live_sibling_heads(org, namespace, families, SIBLING_SUFFIX),
        ]
        held: dict[str, list[str]] = {}
        for h in heads:
            if h.get("status") in LIVE_STATUSES:
                ids = held.setdefault(str(h["memory_key"]), [])
                if str(h["memory_id"]) not in ids:
                    ids.append(str(h["memory_id"]))
        return held
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT memory_key, groupArray(toString(memory_id)) AS ids
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (memory_key IN {{keys:Array(String)}}{_SIBLING_LEG if families else ""})
          AND tombstoned_at IS NULL AND status IN ('active', 'conflicted', 'duplicate')
        GROUP BY memory_key
        LIMIT {{n:UInt32}}
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params={
            "org": org,
            "ns": namespace,
            "keys": wanted,
            "n": len(wanted) + _SIBLINGS_READ * len(families),
            **({"sibling": SIBLING_SUFFIX, "bases": families} if families else {}),
        },
    )
    return {str(r["memory_key"]): [str(i) for i in r["ids"]] for r in rows}


# Live rows a key at most: one per identity that holds it.
KIND_HEADS_PER_KEY = 100  # not a setting: the scale bound of one key's identities
# The decoded value's characters a kind head carries, and the stored characters read for
# them: a JSON-encoded value spends escapes on its text.
KIND_HEAD_TEXT_CHARS = 400
_KIND_HEADS_SQL = """
SELECT agent, user_id, session_id, memory_key, toString(memory_id) AS memory_id,
       memory_type, tags, actor, created_at, version, toString(sensitivity) AS sensitivity,
       substringUTF8(value, 1, {chars:UInt32}) AS head_value, reach_removed, source_class,
       namespace, input_namespaces, label_set_id
FROM loom.memory FINAL
WHERE org = {org:String} AND /*label*/
  AND memory_key IN {keys:Array(String)}
  AND tombstoned_at IS NULL
  AND status IN {statuses:Array(String)}/*current*//*scope*/
ORDER BY memory_key, /*first*/agent, user_id, session_id
LIMIT {per:UInt32} BY memory_key
LIMIT {lim:UInt32}"""
# A served row has neither expired (a demoted one still serves) nor passed its validity.
_CURRENT_SQL = """
  AND (expires_at IS NULL OR expires_at > now() OR on_expire = 'demote')
  AND (valid_to IS NULL OR valid_to > now())"""
# The identity whose row leads its key, before the cut.
_FIRST_SQL = "(agent, user_id, session_id) != {first:Tuple(String, String, String)}, "


def _current(r: dict[str, Any], now: datetime) -> bool:
    """The Python twin of `_CURRENT_SQL`, over a Postgres head; `now` is naive UTC."""
    end, until = r.get("expires_at"), r.get("valid_to")
    return (end is None or end > now or r.get("on_expire") == "demote") and (
        until is None or until > now
    )


def _kind_head(namespace: str, r: dict[str, Any]) -> record_kinds.KindHead:
    return record_kinds.KindHead(
        namespace=namespace,
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        memory_key=str(r["memory_key"]),
        memory_id=str(r["memory_id"]),
        memory_type=str(r["memory_type"]),
        tags=tuple(r["tags"]),
        actor=str(r["actor"] or ""),
        created_at=as_aware_utc(r["created_at"]),
        version=int(r["version"]),
        sensitivity=str(r["sensitivity"] or ""),
        # A value cut mid-escape is no JSON: claim_text keeps its raw text.
        text=claim_text(str(r["head_value"]))[:KIND_HEAD_TEXT_CHARS],
        reach_removed=tuple(r.get("reach_removed") or ()),
        source_class=str(r["source_class"]),
    )


async def kind_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    held: bool = False,
    first: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[record_kinds.KindHead]:
    """The live, served rows at `keys` inside `scope`, of every identity, with their type,
    tags, writer, creation time, removal entries, class and the first 400 characters of
    their value. With `held`, every row there that holds its value instead (`VALUE_STATUSES`: a
    duplicate or a proposal too), expired or past its validity or not, as a worklist
    ranking lists them.
    At most `KIND_HEADS_PER_KEY` rows a key, by (agent, user_id, session_id); the row of
    the identity `first` names leads its key, so the cut never drops it. A row the
    namespace's label scope leaves out is not read; a write that derives what it sets from
    the rows it reads calls `kind_heads_for_write`.
    Under the Postgres authority, the heads it holds (`pg_memory.live_key_heads`), filtered
    the same way. A caller that writes after reading wraps it in `sequential_reads()`.
    Each row served is noted for the request's audit rows that name it
    (`audit_label.note`)."""
    return await _kind_heads(
        org,
        namespace,
        keys,
        label=await label_scope.scope(org, [namespace]),
        scope=scope,
        held=held,
        first=first,
        ch=ch,
        served=True,
    )


async def kind_heads_for_write(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    first: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[record_kinds.KindHead]:
    """The rows `kind_heads` reads over the whole namespace, none left out by the
    request's label scope: a hypothesis's status is the namespace's, so its recompute
    (`kind_status`) reads every row it sets and every experiment that may assess it,
    whoever asked, and counts an experiment for a row by the removal entries both carry
    (`record_kinds.assesses`). A read that serves rows calls `kind_heads`."""
    return await _kind_heads(
        org,
        namespace,
        keys,
        label=label_scope.every_row(namespace),
        scope=WHOLE_NAMESPACE,
        held=False,
        first=first,
        ch=ch,
        served=False,
    )


async def _kind_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    label: LabelScope,
    scope: ReadFilters,
    held: bool,
    first: tuple[str, str, str] | None,
    ch: _CHClient | None,
    served: bool,
) -> list[record_kinds.KindHead]:
    """`kind_heads`' read under `label`; `served` notes each row (`audit_label.note`), for a
    read whose rows the request is served."""
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return []
    statuses = VALUE_STATUSES if held else SERVED_STATUSES
    chars = KIND_HEAD_TEXT_CHARS * 3
    if pg.enabled():
        now = naive_utc_now()
        identity = itemgetter("agent", "user_id", "session_id")
        kept = sorted(
            (
                {**r, "head_value": str(r["value"])[:chars]}
                for r in await pg_memory.live_key_heads(org, namespace, wanted, scope=scope)
                if r.get("status") in statuses
                and (held or _current(r, now))
                and label_scope.admits(r, label)
            ),
            key=lambda r: (r["memory_key"], identity(r) != first, identity(r)),
        )
        rows = [
            r
            for _, at_key in groupby(kept, key=itemgetter("memory_key"))
            for r in islice(at_key, KIND_HEADS_PER_KEY)
        ]
    else:
        params: dict[str, Any] = {
            "org": org,
            "keys": wanted,
            "statuses": sorted(statuses),
            "chars": chars,
            "per": KIND_HEADS_PER_KEY,
            "lim": KIND_HEADS_PER_KEY * len(wanted),
            **({"first": first} if first else {}),
        }
        sql = (
            label_scope.fill(_KIND_HEADS_SQL, label, params)
            .replace("/*current*/", "" if held else _CURRENT_SQL)
            .replace("/*scope*/", scope_and(scope, params))
            .replace("/*first*/", _FIRST_SQL if first else "")
        )
        rows = await query_all_sliced(ch or _default_client(), sql, params, "keys")
    if served:
        for r in rows:
            audit_label.note({**r, "org": org})
    return [_kind_head(namespace, r) for r in rows]


# not settings: a user's experiment keys read in one namespace, and the namespaces read
EXPERIMENT_KEYS_PER_NAMESPACE = 10_000
EXPERIMENT_NAMESPACES = 10_000
# The keys of a user's experiment rows, by namespace, for the erasure step that sets again
# the status of the hypotheses they assessed. No FINAL: any version the user wrote names a
# key, a deleted one included, since its edges may still have assessed. The memory
# tombstone's predicate (`user_id` as stored), so it finds the rows that step deleted.
_EXPERIMENT_KEYS_OF_USER_SQL = f"""
        SELECT namespace, groupUniqArray({EXPERIMENT_KEYS_PER_NAMESPACE})(memory_key) AS keys
        FROM loom.memory
        WHERE org = {{org:String}} AND user_id = {{uid:String}} AND memory_type = 'experiment'
        GROUP BY namespace
        LIMIT {EXPERIMENT_NAMESPACES}
        """


async def experiment_keys_of_user(
    org: str, user_id: str, *, ch: _CHClient | None = None
) -> list[tuple[str, list[str]]]:
    """Each namespace of `org` where `user_id` wrote an experiment row, with the keys of
    those rows (at most EXPERIMENT_KEYS_PER_NAMESPACE)."""
    rows = await (ch or _default_client()).query_all(
        _EXPERIMENT_KEYS_OF_USER_SQL, {"org": org, "uid": user_id}
    )
    return [(str(r["namespace"]), sorted(map(str, r["keys"]))) for r in rows]


async def rows_at_keys(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    *,
    label: LabelScope,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """What the namespace holds at each of `memory_keys`, in at most one row a key per
    name `label` reads and one more: the namespace's own rows (no agent, user or
    session) first, live ones before deleted ones, then rows of other identities, live
    ones before deleted ones. Tombstones and every status are included, with no value:
    the identity, `memory_id`, `status`, `duplicate_of`, `tombstoned_at`, the stored
    `content_sha256` and the copy lineage. ClickHouse's rows under either authority:
    under the Postgres authority the caller reads inside the barrier
    (`pg_validation.published_reads`), which reads sequentially when a write is recent.
    The own row under each name and one row of another identity tell whether the key is
    free, whatever number of agents, users and sessions hold it, so the answer never
    exceeds that many rows a key. Only rows `label` admits: a write that asks whether a
    key is free passes the plain scope of the names it decides on, which leaves no row
    out, and a read that serves a key passes the request's."""
    keys = sorted({k for k in memory_keys if k})
    if not keys:
        return []
    sequential = read_your_writes_enabled() and not pg.enabled()
    params: dict[str, Any] = {"org": org, "keys": keys}
    per_key = len(label_scope.read_names(label)) + 1
    sql = f"""
        SELECT memory_id, agent, user_id, session_id, memory_key, status, duplicate_of,
               tombstoned_at, content_sha256, cross_promoted_from_memory_id,
               cross_promoted_from_namespace
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND /*label*/
          AND memory_key IN {{keys:Array(String)}}
        ORDER BY memory_key, (agent, user_id, session_id) = ('-', '-', '-') DESC,
                 tombstoned_at IS NULL DESC
        LIMIT {per_key} BY memory_key
        {_SEQUENTIAL if sequential else ""}
        """
    sql = label_scope.fill(sql, label, params)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    for r in rows:
        r["content_sha256"] = hash_text(r.get("content_sha256"))
    return rows


# The heads read for one slice of keys: every session can write one at a shared key. More
# than these raise, since a head left out would read as a deleted memory.
_HEADS_MAX = 20_000  # not a setting: a scale bound
# Each writer's newest row at some keys, whatever its status, in one namespace or more.
_HEADS_AT_KEYS_SQL = f"""
        SELECT namespace, memory_key,
               argMax(toString(memory_id), version) AS mid,
               max(version) AS head_version,
               argMax(toString(status), version) AS head_status,
               argMax(content_sha256, version) AS head_sha,
               -- argMax skips NULLs: take it over the flag, or a restored row reads deleted.
               argMax(tombstoned_at IS NOT NULL OR ifNull(expires_at <= now(), 0), version)
                   AS gone,
               argMax(pinned, version) AS head_pinned,
               argMax({attested_sql()}, version) AS head_verified/*newest_label*/
        FROM loom.memory
        WHERE org = {{org:String}} AND /*key*/ AND memory_key IN {{keys:Array(String)}}
        GROUP BY namespace, memory_key, agent, user_id, session_id
        HAVING /*label*/
        LIMIT {{lim:UInt32}}
        """


async def heads_at_keys(
    org: str, namespaces: Sequence[str], keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[Head]]:
    """{(namespace, key): every writer's head} of `keys` in `namespaces`. ClickHouse's rows
    under either authority: under the Postgres authority the caller reads inside
    `pg_validation.published_reads`. Raises past `_HEADS_MAX`."""
    params: dict[str, Any] = {"org": org, "keys": sorted(set(keys))}
    sql = await label_scope.filled(_HEADS_AT_KEYS_SQL, params, org=org, targets=namespaces)
    heads: dict[tuple[str, str], list[Head]] = {}
    rows = await query_all_sliced(ch or _default_client(), sql, params, "keys", ceiling=_HEADS_MAX)
    for r in rows:
        heads.setdefault((str(r["namespace"]), str(r["memory_key"])), []).append(
            Head(
                memory_id=str(r["mid"]),
                version=int(r["head_version"]),
                status=str(r["head_status"]),
                content_sha256=hash_text(r["head_sha"]),
                gone=bool(r["gone"]),
                pinned=bool(r["head_pinned"]),
                verified=bool(r["head_verified"]),
            )
        )
    return heads


async def served_heads_holding(
    org: str,
    namespace: str,
    said: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live, served row of each `(memory_key, content_sha256)` pair of `said` that some
    identity of the namespace holds, and of each key of `said` a row that stores no hash
    (`content_sha256` '' or the column's '0', read as ''), one row each (the namespace's
    own row first): its key, stored hash, `agent`, `memory_id` and `version`, with no
    value, inside the namespace's label scope. ClickHouse's rows under either authority."""
    pairs = sorted(set(said))
    if not pairs:
        return []
    keys = sorted({key for key, _ in pairs})
    params: dict[str, Any] = {
        "org": org,
        "keys": keys,
        "pairs": pairs,
        "n": len(pairs) + len(keys),
    }
    in_label = await label_scope.where(params, org=org, targets=[namespace])
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT memory_key, if(content_sha256 IN ('', '0'), '', toString(content_sha256)) AS sha,
               agent, memory_id, version
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {in_label}
          AND memory_key IN {{keys:Array(String)}}
          AND ((memory_key, content_sha256) IN {{pairs:Array(Tuple(String, String))}}
               OR content_sha256 IN ('', '0'))
          AND {served_status_sql()} AND tombstoned_at IS NULL
        ORDER BY memory_key, sha, (agent, user_id, session_id) = ('-', '-', '-') DESC
        LIMIT 1 BY memory_key, sha
        LIMIT {{n:UInt32}}
        """,
        params=params,
    )
    for r in rows:
        r["content_sha256"] = hash_text(r.pop("sha"))
    return rows


async def pending_heads_by_keys(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    *,
    cap: int,
    status: str = "proposed",
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every live row in `status` (pending proposals by default; `rejected` for a reopen)
    under `memory_keys`, of every identity of the namespace: the key columns, the stored
    `content_sha256`, the writer's `actor` and the row's `source_class`, with no value. At
    most `cap + 1` rows, so the caller can tell that the keys hold more than `cap`.
    Sequentially consistent, since a decision is written from the answer; under Postgres,
    the authority's heads, which are whole rows."""
    keys = sorted({k for k in memory_keys if k})
    if not keys:
        return []
    if pg.enabled():
        rows = await pg_memory.live_key_heads(
            org, namespace, keys, scope=WHOLE_NAMESPACE, status=status
        )
    else:
        ch = ch or _default_client()
        rows = await ch.query_all(
            f"""
            SELECT {_LOCATE_COLUMNS}, content_sha256, actor, source_class
            FROM loom.memory FINAL
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND memory_key IN {{keys:Array(String)}}
              AND tombstoned_at IS NULL
              AND status = {{status:String}}
            LIMIT {{cap:UInt32}}
            {_SEQUENTIAL if read_your_writes_enabled() else ""}
            """,
            params={"org": org, "ns": namespace, "keys": keys, "status": status, "cap": cap + 1},
        )
    for r in rows:
        r["content_sha256"] = hash_text(r.get("content_sha256"))
    return rows


async def whole_rows(
    org: str,
    namespace: str,
    heads: Sequence[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, MemoryRow]:
    """The whole row of each located head, by memory id, for a caller that writes a
    version from it: read by its exact (memory_id, version) without FINAL, sequentially
    consistent. A head that is whole already (the Postgres authority's) is not read
    again."""
    if not heads:
        return {}
    if all(_is_full_row(h) for h in heads):
        return {str(h["memory_id"]): _hydrate(h) for h in heads}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "pairs": [(str(h["memory_id"]), int(h["version"])) for h in heads],
    }
    label = await label_scope.scope(org, [namespace])
    fetched = await ch.query_all(
        label_scope.fill(_BULK_FETCH_WHOLE_SQL, label, params) + f"\n        {_SEQUENTIAL}",
        params=params,
    )
    return {str(r["memory_id"]): _hydrate(r) for r in fetched}


async def actors_by_key(
    org: str,
    keys: Sequence[tuple[str, str]],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[dict[str, str]]]:
    """The live rows under each (namespace, memory_key), read inside `scope`, as
    `{agent, user_id, session_id, actor}`: one entry per row, so a caller labels a recalled
    item with the writer of the row it came from, not every writer of the key. Rows with
    no recorded actor are left out, and so are the rows the label scope leaves out."""
    if not keys:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "keys": sorted({(str(n), str(k)) for n, k in keys})}
    in_label = await label_scope.where(
        params, org=org, targets=sorted({target_of(str(n)) for n, _ in keys})
    )
    where = [
        "org = {org:String}",
        in_label,
        "(namespace, memory_key) IN {keys:Array(Tuple(String, String))}",
        "tombstoned_at IS NULL",
        "actor != ''",
        *scope_where(scope, params),
    ]
    rows = await ch.query_all(
        f"""
        SELECT namespace, memory_key, agent, user_id, session_id, actor
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        """,
        params=params,
    )
    out: dict[tuple[str, str], list[dict[str, str]]] = {}
    for r in rows:
        row = {c: str(r[c]) for c in ("agent", "user_id", "session_id", "actor")}
        out.setdefault((str(r["namespace"]), str(r["memory_key"])), []).append(row)
    return out


async def session_writers(
    keys: Sequence[tuple[str, str, str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str, str, str], str]:
    """The principal writer (`actor`) of each session's newest live memory version, by
    (org, namespace, agent, user_id, session_id): whom a job's model call over the
    session is for. FINAL, so a deleted memory or a replaced version names no one, and
    by `version`, which every write stamps (an update keeps `created_at`). A pipeline's
    own actor names no principal and is passed over; a session whose memories record
    none is absent."""
    from server.core.ch_params import chunks
    from server.memory.domain.provenance import CLI_ACTOR_PREFIX, PIPELINE_ACTORS

    if not keys:
        return {}
    ch = ch or _default_client()
    out: dict[tuple[str, str, str, str, str], str] = {}
    for part in chunks(sorted({tuple(str(x) for x in k) for k in keys})):
        out.update(await _session_writers(ch, part, PIPELINE_ACTORS, CLI_ACTOR_PREFIX))
    return out


async def _session_writers(
    ch: _CHClient, keys: list[tuple[str, ...]], pipeline: frozenset[str], cli: str
) -> dict[tuple[str, str, str, str, str], str]:
    rows = await ch.query_all(
        """
        SELECT org, namespace, agent, user_id, session_id,
               argMaxIf(actor, version,
                        actor != '' AND NOT has({pipeline:Array(String)}, actor)
                        AND NOT startsWith(actor, {cli:String})) AS writer
        FROM loom.memory FINAL
        WHERE (org, namespace, agent, user_id, session_id)
              IN {keys:Array(Tuple(String, String, String, String, String))}
          AND tombstoned_at IS NULL
        GROUP BY org, namespace, agent, user_id, session_id
        """,
        params={"keys": keys, "pipeline": sorted(pipeline), "cli": cli},
    )
    out: dict[tuple[str, str, str, str, str], str] = {}
    for r in rows:
        if writer := str(r.get("writer") or ""):
            out[(r["org"], r["namespace"], r["agent"], r["user_id"], r["session_id"])] = writer
    return out


async def get_many_by_keys(
    identity: Identity,
    memory_keys: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
    strong: bool = False,
    exclude_high_sensitivity: bool = False,
    max_value_chars: int | None = None,
) -> list[MemoryRow]:
    """Bulk read under one identity tuple: locates N keys in one statement, then fetches the
    located rows by `(memory_id, version)`. Under Postgres the authority's heads
    (`pg_memory.heads_for_identity`), so a write ClickHouse has not published reads as
    memory.get reads it.

    Used by memory.bulk_get, by procedure.match and procedure.list for their
    candidate bodies, by a search's `bodies="unit"` read, by the extraction
    prompt's and by memory.proposals'. Tombstoned rows are filtered out. Empty
    `memory_keys` → empty result, no CH call. `exclude_high_sensitivity`
    (the procedure, search-body and extraction-prompt reads) leaves 'high'
    rows out of the locate, so under an open axis the newest other row of
    the key answers instead. `max_value_chars` bounds the aggregate stored body
    length before hydration; exceeding it raises TimeoutError for optional reads.

    A key written again while the read runs is returned at the version the read last
    located (`fetch_located`), and a deleted one is left out; a key written again
    before every fetch raises BackendUnavailableError.
    """
    if not memory_keys:
        return []
    if pg.enabled():
        heads = await pg_memory.heads_for_identity(
            (
                identity.org,
                identity.namespace,
                identity.agent,
                identity.user_id,
                identity.session_id,
            ),
            memory_keys,
            scope=scope,
            exclude_high_sensitivity=exclude_high_sensitivity,
            # A strong read feeds a write (memory.touch may extend the window) and sees it.
            retained_only=not strong,
        )
        return _hydrate_bulk(list(heads.values()), max_value_chars)
    ch = ch or _default_client()
    label = await label_scope.scope(identity.org, [identity.namespace])
    # Locate the heads (key columns only) under
    # FINAL, then fetch the rows by their exact (memory_id, version) without
    # FINAL — 19 MB → about 1 MB for twenty keys on a namespace of 5 KB values.
    body, params = _keys_locate(
        identity,
        memory_keys,
        label=label,
        scope=scope,
        strong=strong,
        exclude_high_sensitivity=exclude_high_sensitivity,
        columns=f"{_LOCATE_COLUMNS}, created_at",
    )
    rows = await _located(ch, body, params, memory_keys, strong=strong)
    if not rows:
        return []
    # `strong`: the heads feed a write — memory.touch writes
    # a version row from each — so the fetch takes whole rows (every column
    # the builder carries forward), never bulk_get's subset: a missing column
    # is zeroed or refused. Same pairs, no FINAL.
    whole = _BULK_FETCH_WHOLE_SQL + (
        f"\n        {_SEQUENTIAL}" if read_your_writes_enabled() else ""
    )
    fetch_sql = whole if strong else _BULK_FETCH_SQL

    async def fetch(heads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pairs = [(str(r["memory_id"]), int(r["version"])) for r in heads]
        fetch_params: dict[str, Any] = {"org": identity.org, "pairs": pairs}
        return await ch.query_all(
            label_scope.fill(fetch_sql, label, fetch_params), params=fetch_params
        )

    async def relocate(keys: list[str]) -> list[dict[str, Any]]:
        # The locate itself, for the keys the fetch left out, sequentially consistent as
        # for any miss of this read: a replica that trails names no head for a live key.
        sql = _sequential(body) if read_your_writes_enabled() else body
        return await ch.query_all(sql, params=params | {"keys": keys})

    # A key written again between the two statements is fetched at its newer head.
    fetched = await fetch_located(rows, fetch=fetch, relocate=relocate)
    order = {r["memory_key"]: i for i, r in enumerate(rows)}
    fetched.sort(key=lambda r: order.get(r["memory_key"], len(order)))
    return _hydrate_bulk(fetched, max_value_chars)


async def head_versions_by_keys(
    identity: Identity,
    memory_keys: list[str],
    *,
    scope: ReadFilters,
    exclude_high_sensitivity: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]] | None:
    """The head `get_many_by_keys` answers for each of `memory_keys` under ClickHouse, by
    its key columns alone: `memory_key`, `version`, `redacted` (whether a redaction
    rewrote it at that version) and `status`. A version row changes in place only by a
    redaction, so a head at a version read before, and not redacted, holds the value it
    held then. None under the Postgres authority, whose heads a ClickHouse copy can
    trail: the caller reads them whole with `get_many_by_keys`."""
    if pg.enabled():
        return None
    if not memory_keys:
        return []
    ch = ch or _default_client()
    body, params = _keys_locate(
        identity,
        memory_keys,
        label=await label_scope.scope(identity.org, [identity.namespace]),
        scope=scope,
        strong=False,
        exclude_high_sensitivity=exclude_high_sensitivity,
        columns="memory_key, version, redacted_at IS NOT NULL AS redacted, status",
    )
    return await _located(ch, body, params, memory_keys, strong=False)


# What a write's label reads of a memory it cites: the head's namespace and label columns.
_LABEL_HEAD_COLUMNS = ("memory_key", "namespace", "input_namespaces", "reach_removed")


async def label_heads_by_keys(
    identity: Identity,
    memory_keys: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The head `get_many_by_keys` answers for each of `memory_keys`, by its namespace and
    label columns alone (`_LABEL_HEAD_COLUMNS`), located with sequential consistency as for
    a read that feeds a write: a write's label reads the memories it cites, so each
    statement is a decision statement. Under the Postgres authority from the authority's
    heads."""
    if not memory_keys:
        return []
    with query_step_tag("label_heads"), decision_reads():
        if pg.enabled():
            rows = await get_many_by_keys(identity, memory_keys, scope=scope, strong=True)
            return [{c: getattr(r, c) for c in _LABEL_HEAD_COLUMNS} for r in rows]
        body, params = _keys_locate(
            identity,
            memory_keys,
            label=await label_scope.scope(identity.org, [identity.namespace]),
            scope=scope,
            strong=True,
            exclude_high_sensitivity=False,
            columns=", ".join(_LABEL_HEAD_COLUMNS),
        )
        return await _located(ch or _default_client(), body, params, memory_keys, strong=True)


def _keys_locate(
    identity: Identity,
    memory_keys: list[str],
    *,
    label: LabelScope,
    scope: ReadFilters,
    strong: bool,
    exclude_high_sensitivity: bool,
    columns: str,
) -> tuple[str, dict[str, Any]]:
    """The statement that locates the head `get_many_by_keys` answers for each of
    `memory_keys` under `label` (a head it leaves out answers no key), selecting
    `columns`, and its parameters. Every read that must pick the row that read serves
    builds from it, so the two cannot pick apart."""
    # agent="*" is the documented wildcard — fan out across agents (mirrors
    # search_sql.py); procedure.match relies on it. The "-" sentinel stays a
    # literal match (it's a real stored agent value, not a wildcard).
    params: dict[str, Any] = {"org": identity.org, "keys": memory_keys}
    agent_clause = ""
    wildcard_agent = identity.agent == "*"
    if not wildcard_agent:
        agent_clause = "AND agent = {agent:String}"
        params["agent"] = identity.agent
    # user_id="*" opens the user axis the same way: memory.demonstrate
    # resolves examples written by every user. Under the wildcard agent the
    # unset ("-") user and session
    # axes open too, as `get_by_key` reads them — agent="*" is the
    # namespace-wide lookup, so a row written under a real user_id or
    # session_id is found by bulk_get as it is by memory.get. A pinned
    # (non-sentinel) user_id or session_id still filters.
    user_clause = ""
    if identity.user_id != "*" and not (wildcard_agent and identity.user_id == "-"):
        user_clause = "AND user_id = {uid:String}"
        params["uid"] = identity.user_id
    # session_id="*" is the same wildcard on the session axis:
    # the extraction pipeline resolves the rows its vector hits name across
    # every earlier session of the identity, not only the one being written.
    session_clause = ""
    if identity.session_id != "*" and not (wildcard_agent and identity.session_id == "-"):
        session_clause = "AND session_id = {sid:String}"
        params["sid"] = identity.session_id
    # With any axis open, several identities may hold the same key, and a key may hold a
    # head under the namespace and one under a shadow the request reads: one row per key
    # answers, picked as `get_by_key` picks it (`WILDCARD_KEY_ORDER`), so memory.bulk_get
    # answers each key as memory.get does.
    one_per_key = (
        f"ORDER BY memory_key ASC, {WILDCARD_KEY_ORDER} LIMIT 1 BY memory_key"
        if not (agent_clause and user_clause and session_clause)
        or label_scope.reads_shadows(label, [identity.namespace])
        else ""
    )
    session_clause += scope_and(scope, params)
    if exclude_high_sensitivity:
        session_clause += " AND sensitivity != 'high'"
    if not strong:
        # This read leaves out a 'high' row past its retention window, before one row
        # per key is picked, so it hides no other identity's live row of the key. A
        # strong read feeds a write (memory.touch may extend that window) and still sees
        # it.
        session_clause += (
            " AND NOT (sensitivity = 'high' AND expires_at IS NOT NULL AND expires_at <= now())"
        )
    body = f"""
        SELECT {columns}
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {label_scope.namespaces_sql(label, params)}
          AND memory_key IN {{keys:Array(String)}}
          AND tombstoned_at IS NULL
          {agent_clause}
          {user_clause}
          {session_clause}
        {one_per_key}
    """
    return body, params


async def _located(
    ch: _CHClient,
    body: str,
    params: dict[str, Any],
    memory_keys: list[str],
    *,
    strong: bool,
) -> list[dict[str, Any]]:
    """The rows the locate `body` answers. `strong`: the heads feed a write, so locate
    them with sequential consistency first, as `_point_lookup` does for one key."""
    sequential_sql = _sequential(body)
    locate_sql = sequential_sql if strong and read_your_writes_enabled() else body
    rows = await ch.query_all(locate_sql, params=params)
    # A bulk read that follows bulk writes (the OKF exporter, set_from_messages
    # → bulk_get) can miss SOME keys on a lagging replica. Same rule as
    # _point_lookup: when fewer distinct keys came back than were asked for,
    # read once more with sequential consistency. Keys the caller never wrote
    # cost that one extra read; correctness of the ones it did wins.
    wanted = {k for k in memory_keys if k}
    # A strong read located them sequentially already: its miss is final.
    if len({r["memory_key"] for r in rows}) < len(wanted) and not strong and _reads_a_miss_again():
        again = await ch.query_all(sequential_sql, params=params)
        # A consistent read can only add rows; never let it shrink the answer.
        if len(again) >= len(rows):
            rows = again
    return rows


def _sequential(locate: str) -> str:
    """The locate `locate` read with sequential consistency."""
    return f"{locate}\n            {_SEQUENTIAL}"


def _hydrate_bulk(rows: list[dict[str, Any]], max_value_chars: int | None) -> list[MemoryRow]:
    """An optional read's body budget is checked before JSON decoding and hashing."""
    if max_value_chars is not None:
        remaining = max_value_chars
        for row in rows:
            raw = row.get("value")
            if not isinstance(raw, (str, bytes)):
                # The budget applies to stored bytes, never to a serialization we just made.
                raise TimeoutError
            remaining -= len(raw)
            if remaining < 0:
                raise TimeoutError
    return [_hydrate(r) for r in rows]


# The bulk read's second statement — the located
# (memory_id, version) pairs, read without FINAL. (memory_key, version) is
# not unique in a namespace: the same key lives under several identities, and
# one write can stamp one version on rows of several identities
# (apply_entities_batch). memory_id names one identity's key, so a pair names
# one write and `LIMIT 1 BY` only guards an insert that was retried. The namespace
# names alone (`/*key*/`), as `_BULK_FETCH_WHOLE_SQL` takes them.
_BULK_FETCH_SQL = """
        SELECT
            memory_id,
            org, namespace, agent, user_id, session_id,
            memory_key, memory_type, value, confidence, version, pinned, pinned_by,
            created_at, updated_at, expires_at, on_expire, expire_reason,
            valid_at, valid_to, temporal_anchor, temporal_confidence,
            status, requires_review, run_id, source_trace, source_resource_id, char_limit,
            tags, entities, files,
            content_sha256, duplicate_of, superseded_by, recall_count, last_recalled_at,
            verified_by, verified_at, verified_sha256, verified_via, confirmed_at, sensitivity,
            actor, source_class, lock_mode, lock_reason, lock_until, locked_by, locked_at
        FROM loom.memory
        WHERE org = {org:String}
          AND /*key*/
          AND (memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))}
        LIMIT 1 BY memory_id, version
    """


class EvidenceMarks(NamedTuple):
    """What the rows behind a namespace's raw chunks and digests say of them."""

    high: set[str]  # the keys with any version labelled 'high'
    own: set[str]  # the keys every version of which holds one of Loom's own classes


async def evidence_marks(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> EvidenceMarks:
    """Of `keys`, live or deleted, under any memory id (a key deleted and written again
    gets a new one): those with any version labelled 'high', and those every version of
    which holds one of Loom's own classes (a class of `SOURCE_CLASSES` outside
    `UNTRUSTED_CLASSES`; an empty one is none). The raw chunks and digests behind a key
    may hold the text of any of its versions. memory_key follows the identity columns in
    loom.memory_versions' sort key, so this reads the namespace's memory_key, sensitivity
    and source_class columns. A guard: every version of the namespace's names counts, one
    the request may not read too."""
    if not keys:
        return EvidenceMarks(set(), set())
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "keys": sorted(set(keys)),
        "own": sorted(SOURCE_CLASSES - UNTRUSTED_CLASSES),
    }
    sql = await label_scope.filled(
        """
        SELECT memory_key,
               max(sensitivity = 'high') AS high,
               min(source_class IN {own:Array(String)}) AS own
        FROM loom.memory_versions
        WHERE org = {org:String}
          AND /*key*/
          AND memory_key IN {keys:Array(String)}
        GROUP BY memory_key
        """,
        params,
        org=org,
        targets=[namespace],
    )
    rows = await ch.query_all(sql, params=params)
    return EvidenceMarks(
        {str(r["memory_key"]) for r in rows if int(r["high"])},
        {str(r["memory_key"]) for r in rows if int(r["own"])},
    )


async def high_memory_ids(
    org: str,
    namespace: str,
    memory_key: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> set[str]:
    """The ids among `memory_ids` of rows of `memory_key` with any version labelled 'high'.
    The id filter is on the UUID column itself, so the memory_id_skip index applies; the
    output is aliased `mid`, since `AS memory_id` would compare the String alias against
    the UUIDs and match nothing. A guard: every version of the namespace's names counts,
    one the request may not read too."""
    if not memory_ids:
        return set()
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "key": memory_key, "ids": sorted(set(memory_ids))}
    sql = await label_scope.filled(
        """
        SELECT DISTINCT toString(memory_id) AS mid
        FROM loom.memory_versions
        WHERE org = {org:String}
          AND /*key*/
          AND memory_key = {key:String}
          AND memory_id IN {ids:Array(UUID)}
          AND sensitivity = 'high'
        """,
        params,
        org=org,
        targets=[namespace],
    )
    rows = await ch.query_all(sql, params=params)
    return {str(r["mid"]) for r in rows}


async def find_related_by_entities(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    top_k: int = 10,
    min_overlap: int = 1,
    groups: Callable[[list[str]], Awaitable[list[list[str]]]] | None = None,
    ch: _CHClient | None = None,
) -> tuple[list[str], list[dict[str, Any]], str]:
    """Return (source_entities, related_rows, source_class) for `memory.related`.

    Two-step query: first fetch the source row's entities, then scan the namespace for
    the rows that intersect them, ranked by overlap count desc. The scan leaves out what
    memory.search leaves out by default on status and time (`SERVED_ROWS`,
    `CURRENT_ROWS`): a superseded, rejected, proposed or duplicate row, and one past its
    `expires_at` or `valid_to`. `groups` maps the source entities to the stored names a
    row may share, one group per entity (its cluster in the namespace's identity): a row
    shares a group once, whichever of its names it holds. Without it each source entity
    is its own group.

    Returns:
      - source_entities: the entity list on the source row (may be []
        if the extractor hasn't processed it or is disabled).
      - related_rows: list of {memory_id, memory_key, memory_type, version, agent,
        user_id, session_id, source_class, content_excerpt, overlap_count,
        shared_entities} for matches. Self is excluded.
      - source_class: the source row's class as stored ('' when it is missing).

    If source_entities is empty, related_rows is also empty (no query).
    Both statements stay inside `scope`. The scan and the excerpt fetch are not one
    snapshot: a match whose scanned version is gone before the fetch is left out. A row
    the request may not read (`label_scope`) is neither the source nor a match.
    """
    ch = ch or _default_client()
    label = await label_scope.scope(identity.org, [identity.namespace])
    source_params: dict[str, Any] = {
        "org": identity.org,
        "agent": identity.agent,
        "uid": identity.user_id,
        "sid": identity.session_id,
        "key": memory_key,
    }
    source_scope = scope_and(scope, source_params)
    source = await ch.query_one(
        f"""
        SELECT entities, sensitivity, source_class
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {label_scope.namespaces_sql(label, source_params)}
          AND agent = {{agent:String}}
          AND user_id = {{uid:String}}
          AND session_id = {{sid:String}}
          AND memory_key = {{key:String}}
          AND tombstoned_at IS NULL
          {source_scope}
        LIMIT 1
        """,
        params=source_params,
    )
    # A row labelled high after the extractor ran keeps entities mined from its value.
    if source is None or source.get("sensitivity") == "high":
        return ([], [], "")
    source_entities: list[str] = list(source.get("entities") or [])
    source_class = str(source.get("source_class") or "")
    if not source_entities:
        return ([], [], source_class)
    shared = await groups(source_entities) if groups else [[e] for e in source_entities]
    if not shared:
        return (source_entities, [], source_class)

    # Rank on the columns that rank. The namespace scan reads `entities` (and
    # the key columns) for every candidate (about 1.4 MB), and the excerpts of
    # the top_k winners alone are read afterwards by their exact (memory_id,
    # version), from the stored 2 KB preview, never the
    # value column of every candidate (66 MB for four hits).
    related_params: dict[str, Any] = {
        "org": identity.org,
        "ents": list(dict.fromkeys(n for g in shared for n in g)),
        "groups": shared,
        "key": memory_key,
        "min_overlap": int(min_overlap),
        "top_k": int(top_k),
    }
    related_scope = scope_and(scope, related_params)
    rows = await ch.query_all(
        f"""
        SELECT
            memory_id,
            memory_key,
            memory_type,
            version,
            agent,
            user_id,
            session_id,
            source_class,
            arrayIntersect(entities, {{ents:Array(String)}}) AS shared_entities,
            arrayCount(g -> hasAny(entities, g), {{groups:Array(Array(String))}}) AS overlap_count
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {label_scope.namespaces_sql(label, related_params)}
          AND {SERVED_ROWS}
          AND {CURRENT_ROWS}
          -- A 'high' row is readable by key only, not as a neighbour's excerpt.
          AND sensitivity != 'high'
          AND memory_key != {{key:String}}
          AND hasAny(entities, {{ents:Array(String)}})
          AND arrayCount(g -> hasAny(entities, g), {{groups:Array(Array(String))}})
              >= {{min_overlap:UInt32}}
          {related_scope}
        ORDER BY overlap_count DESC, created_at DESC
        LIMIT {{top_k:UInt32}}
        """,
        params=related_params,
    )
    if not rows:
        return (source_entities, rows, source_class)
    # The scanned versions passed the whole condition; their excerpts need the names alone.
    excerpt_params: dict[str, Any] = {
        "org": identity.org,
        "pairs": [(str(r["memory_id"]), int(r["version"])) for r in rows],
    }
    excerpts = await ch.query_all(
        f"""
        SELECT memory_id, version, value_preview
        FROM loom.memory
        WHERE org = {{org:String}}
          AND {label_scope.key_sql(label, excerpt_params)}
          AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}}
        LIMIT 1 BY memory_id, version
        """,
        params=excerpt_params,
    )
    # Cut as a search excerpt is (`build_excerpt`), after the preview's escapes are read back.
    by_pair = {
        (str(e["memory_id"]), int(e["version"])): build_excerpt(str(e["value_preview"] or ""))
        for e in excerpts
    }
    # A hit whose version the fetch did not return was merged away under a newer version
    # of its key, or erased, after the scan: it is left out, and the rest keep their order.
    hits: list[dict[str, Any]] = []
    for r in rows:
        pair = (str(r["memory_id"]), int(r["version"]))
        if pair in by_pair:
            hits.append({**r, "content_excerpt": by_pair[pair]})
    return (source_entities, hits, source_class)


# OFFSET pages need a total order: created_at is whole-second (a bulk write
# lands many rows in one second) and memory_key repeats across identities under
# a `*` axis. (memory_key, agent, user_id, session_id) is unique under FINAL with
# org + namespace fixed, so it breaks every tie.
_LIST_TIE = "memory_key, agent, user_id, session_id"
_LIST_ORDER = {
    "memory_key_asc": f"ORDER BY {_LIST_TIE}",
    "created_at_desc": f"ORDER BY created_at DESC, {_LIST_TIE}",
    "created_at_asc": f"ORDER BY created_at ASC, {_LIST_TIE}",  # anchor_first tier
}


# The keyword filter of a list: the value or the key holds the text, any case. A scan of
# the namespace's values (no text index on `value`), so it is offered on the namespace-scoped
# list only, where the primary key bounds the read to one namespace.
# The value of a 'high' row is not searched: it is readable by key only.
CONTAINS_PREDICATE = (
    "(positionCaseInsensitiveUTF8(memory_key, {contains:String}) > 0"
    " OR (sensitivity != 'high' AND positionCaseInsensitiveUTF8(value, {contains:String}) > 0))"
)


def memory_id_where(
    where: list[str],
    params: dict[str, Any],
    *,
    ref_states: Sequence[str] | None = None,
    id_prefix: str = "",
    applies: str = "",
    ended_lineages: Sequence[str] = (),
    merged: Sequence[tuple[str, str, datetime]] = (),
    private_tag: str | None = None,
) -> None:
    """memory.list's id filters: only memories whose newest instruction-file ref is in one of
    `ref_states` (None = no such filter), read in ClickHouse (`REF_STATE_IDS_SQL`, which takes
    the statement's `org` and `ns`), only ids whose text starts with `id_prefix` ('' = no
    filter), only memories kept for the scope `applies` names ('' = any,
    `fact_scope.applies_sql`); `ended` takes the lineages that ended and the merged
    branches as (repo tag, branch tag, merged at); and the private notes `private_tag` asks
    for (`record_kinds.private_where`), less the ones the team was given."""
    if ref_states is not None:
        where.append(f"memory_id IN ({REF_STATE_IDS_SQL})")
        params["ref_states"] = list(ref_states)
    if id_prefix:
        where.append("startsWith(toString(memory_id), {id_prefix:String})")
        params["id_prefix"] = id_prefix
    if applies:
        where.append(fact_scope.applies_sql(applies))
    if applies == "ended":
        params["fs_ended_lineages"] = list(ended_lineages)
        params["fs_merged"] = list(merged)
    where.extend(record_kinds.private_where(private_tag, params))
    if private_tag:
        where.append(f"expire_reason != '{MOVED_TO_TEAM}'")


def _identity_where(identity: Identity, where: list[str], params: dict[str, Any]) -> None:
    """The identity axes `list_by_namespace` and `count_by_namespace` share: `*` on an axis
    drops it from WHERE."""
    if identity.agent != "*":
        where.append("agent = {agent:String}")
        params["agent"] = identity.agent
    if identity.user_id != "*":
        where.append("user_id = {uid:String}")
        params["uid"] = identity.user_id
    if identity.session_id != "*":
        where.append("session_id = {sid:String}")
        params["sid"] = identity.session_id


# A deleted row, or one past an expiry that deletes it, which the sweep has not reached yet:
# `expiry.awaits_delete` over the row.
_DELETED_SQL = (
    "(tombstoned_at IS NOT NULL"
    " OR (ifNull(expires_at <= now(), 0) AND on_expire IN ('', 'tombstone')))"
)


def _content_where(
    where: list[str],
    params: dict[str, Any],
    label: LabelScope,
    *,
    memory_type: str | None,
    pinned_only: bool,
    conflicted_only: bool,
    undecided_only: bool,
    deleted_only: bool,
    key_prefix: str | None,
    source_trace: str | None,
    tag_filter: TagFilter | None,
    contains: str | None,
) -> None:
    """The content filters `list_by_namespace` and `count_by_namespace` share, added to
    `where` and `params`, so a page and its count match the same rows. `pinned_only` reads
    the statement's `org` parameter and the names of `label`, and its statement ends with
    `INDEX_SET_CAP`."""
    if memory_type is not None:
        where.append("memory_type = {mt:String}")
        params["mt"] = memory_type
    if pinned_only:
        where.append("pinned = 1")
        # The keys with a pinned version, found without FINAL (whose exact mode widens the
        # pinned index to every key range a kept granule overlaps), so by the names alone:
        # a key whose newest version is pinned has one, and FINAL over these keys keeps the
        # same rows.
        where.append(
            "(agent, user_id, session_id, memory_key) IN ("
            " SELECT agent, user_id, session_id, memory_key FROM loom.memory"
            f" WHERE org = {{org:String}} AND {label_scope.key_sql(label, params)}"
            " AND pinned = 1)"
        )
    if conflicted_only:
        where.append("status = 'conflicted'")
    if undecided_only:
        where.append(memory_stage.UNDECIDED_SQL)
    if deleted_only:
        where.append(_DELETED_SQL)
    if key_prefix is not None:
        where.append("startsWith(memory_key, {prefix:String})")
        params["prefix"] = key_prefix
    if source_trace is not None:
        where.append(f"{TRACE_BODY_SQL} = {{st:String}}")
        params["st"] = source_trace
    if tag_filter is not None:
        where.append(tag_where(tag_filter, params))
    if contains:
        where.append(CONTAINS_PREDICATE)
        params["contains"] = contains


async def list_by_namespace(
    identity: Identity,
    *,
    scope: ReadFilters,
    memory_type: str | None = None,
    pinned_only: bool = False,
    conflicted_only: bool = False,
    undecided_only: bool = False,
    deleted_only: bool = False,
    key_prefix: str | None = None,
    source_trace: str | None = None,
    tag_filter: TagFilter | None = None,
    contains: str | None = None,
    ref_states: Sequence[str] | None = None,
    id_prefix: str = "",
    applies: str = "",
    ended_lineages: Sequence[str] = (),
    merged: Sequence[tuple[str, str, datetime]] = (),
    private_tag: str | None = None,
    order_by: str = "created_at_desc",
    limit: int = 200,
    offset: int = 0,
    include_tombstoned: bool = False,
    ch: _CHClient | None = None,
    preview: bool = False,
    exclude_high_sensitivity: bool = False,
    include_duplicates: bool = True,
    include_superseded: bool = True,
    include_proposed: bool = True,
    include_lapsed: bool = True,
    exclude_transcripts: bool = False,
    exclude_memory_types: Sequence[str] = (),
    standing_only: bool = False,
    line: ServeLine | None = None,
    repo_tags: Collection[str] | None = None,
) -> list[MemoryRow]:
    """List active memories under (org, namespace, agent, user, session).

    Filters:
      - memory_type: exact match (e.g. "preference", "procedural")
      - pinned_only: only rows where pinned=1
      - conflicted_only: only rows whose status is 'conflicted'
      - undecided_only: only rows that read undecided (`memory_stage.UNDECIDED_SQL`)
      - deleted_only: only deleted rows and rows past an expiry that deletes them; asked
                     with `include_tombstoned`
      - key_prefix:  startsWith(memory_key, prefix) — for hierarchical key spaces
      - tag_filter:  its tags matched as its `match` says: any one or every one, in
                     any case or exactly as memory.search matches, and none of its
                     excluded tags
      - contains:    case-insensitive substring of the value or the key — the
                     keyword filter a browse page's search box applies; a
                     'high' row matches by its key only
      - ref_states, id_prefix, applies, ended_lineages, merged, private_tag:
                     memory.list's id filters (`memory_id_where`)
      - include_lapsed: False leaves out a row past its `expires_at` or its
                     `valid_to`, and the shell an `anonymize` expiry left, none of
                     which search serves
      - exclude_transcripts: no trajectory transcript rows (`TRANSCRIPT_ROW_SQL`)
      - exclude_memory_types: none of these types
      - standing_only: no undecided, refuted or set-aside row (`memory_stage.UNDECIDED_SQL`,
                     `record_kinds.NOT_CURRENT_SQL`), as session start lists
      - line: only rows an automatic surface serves on that line of work
                     (`fact_scope.in_line_sql`); None = every row
      - repo_tags: no row tagged only with other repositories than these `repo:` tags
                     (`fact_scope.SAME_REPOSITORY_SQL`); none = every row

    Ordering:
      - "created_at_desc" (default) — recent-first feed shape
      - "memory_key_asc"             — stable alphabetical listing shape

    Bounded by `limit` (default 200) — not unbounded. Every order ends in
    (memory_key, agent, user_id, session_id), so OFFSET pages neither skip
    nor repeat a row.
    """
    ch = ch or _default_client()
    # Wildcard `"*"` on any identity-tuple axis drops that axis from WHERE
    # (the dashboard's "everything in this namespace" view); exact-match
    # is the default so agent reads stay isolated to their own slice.
    params: dict[str, Any] = {
        "org": identity.org,
        "ns": identity.namespace,
        "limit": int(limit),
        "offset": int(offset),
    }
    label = await label_scope.scope(identity.org, [identity.namespace])
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params),
        "status != 'rejected'",
    ]
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    if exclude_high_sensitivity:
        # Recency reads (startup pack) are casual retrieval; a 'high' row is
        # reachable by key only.
        where.append("sensitivity != 'high'")
    if not include_duplicates:
        # A duplicate's canonical is in the same scan.
        where.append("status != 'duplicate'")
    if not include_superseded:
        # A retired row is served only when asked.
        where.append("status != 'superseded'")
    if not include_proposed:
        # A fact on trial is served only when asked.
        where.append("status != 'proposed'")
    if not include_lapsed:
        where.append(CURRENT_ROWS)
        where.append("NOT startsWith(redaction_reason, {anonymized:String})")
        params["anonymized"] = ANONYMIZED_REASON
    if standing_only:
        where.append("NOT " + memory_stage.UNDECIDED_SQL)
        where.append("NOT " + record_kinds.NOT_CURRENT_SQL)
    if line is not None:
        where.append(fact_scope.in_line_sql())
        params.update(fact_scope.in_line_params(line))
    if repo_tags:
        where.append(fact_scope.SAME_REPOSITORY_SQL)
        params["repo_tags"] = list(repo_tags)
    _identity_where(identity, where, params)
    where.extend(scope_where(scope, params))
    _content_where(
        where,
        params,
        label,
        memory_type=memory_type,
        pinned_only=pinned_only,
        conflicted_only=conflicted_only,
        undecided_only=undecided_only,
        deleted_only=deleted_only,
        key_prefix=key_prefix,
        source_trace=source_trace,
        tag_filter=tag_filter,
        contains=contains,
    )
    memory_id_where(
        where,
        params,
        ref_states=ref_states,
        id_prefix=id_prefix,
        applies=applies,
        ended_lineages=ended_lineages,
        merged=merged,
        private_tag=private_tag,
    )
    if exclude_transcripts:
        where.append("NOT " + TRANSCRIPT_ROW_SQL)
    if exclude_memory_types:
        where.append("memory_type NOT IN {xmt:Array(String)}")
        params["xmt"] = list(exclude_memory_types)

    tail = INDEX_SET_CAP if pinned_only else ""
    order_clause = _LIST_ORDER.get(order_by)
    if order_clause is None:
        raise ValueError(
            f"unknown order_by: {order_by!r}; use 'created_at_desc', 'created_at_asc' "
            "or 'memory_key_asc'",
        )

    # A list reads the stored 2 KB preview and the
    # value's length, never the value column (54 MB per page of 100 on a
    # namespace of large values); a caller that needs the whole value asks
    # for it.
    if preview:
        # Locate, then read — see _locate_then_preview.
        return await _locate_then_preview(
            ch, label, where=where, order_clause=order_clause, params=params, tail=tail
        )
    rows = await ch.query_all(
        f"""
        SELECT
            memory_id,
            org, namespace, agent, user_id, session_id,
            memory_key, memory_type, value, 0 AS value_truncated, confidence, version, pinned,
            pinned_by, char_limit,
            created_at, updated_at, expires_at, on_expire, valid_at, tombstoned_at, redacted_at,
            status, requires_review, run_id, source_trace, tags, entities, files,
            evidence_count, recall_count, last_recalled_at, sensitivity,
            content_sha256, verified_by, verified_at, verified_sha256, verified_via, confirmed_at,
            actor, source_class
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        {order_clause}
        LIMIT {{limit:UInt32}} OFFSET {{offset:UInt32}}
        {tail}
        """,
        params=params,
    )
    return [_hydrate(r) for r in rows]


async def _locate_then_preview(
    ch: _CHClient,
    label: LabelScope,
    *,
    where: list[str],
    order_clause: str,
    params: dict[str, Any],
    tail: str,
) -> list[MemoryRow]:
    """The preview page in two statements. The page's ORDER BY is not the
    sort key, so under FINAL one statement sees every version of every key
    before it keeps a page — and `value_preview` would be most of what it
    reads (3.8 MB of 4.7 MB, 2,962 rows for 101). The key and card columns
    locate the page (0.7 MB); the previews come by (memory_id, version)
    pairs without FINAL, from the page's own granules.

    The two statements are not one snapshot. Every located row is returned, so a
    caller that pages by the rows read stays on the located page; a row whose version
    the fetch did not return (merged away under a newer version of its key, or erased,
    after the locate) carries no value and `value_unread`."""
    located = await ch.query_all(
        f"""
        SELECT
            memory_id,
            org, namespace, agent, user_id, session_id,
            memory_key, memory_type, value_len > 2048 AS value_truncated,
            confidence, version, pinned, pinned_by, char_limit,
            created_at, updated_at, expires_at, on_expire, valid_at, tombstoned_at, redacted_at,
            status, requires_review, run_id, source_trace, tags, entities, files,
            evidence_count, recall_count, last_recalled_at, sensitivity,
            content_sha256, verified_by, verified_at, verified_sha256, verified_via, confirmed_at,
            actor, source_class
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        {order_clause}
        LIMIT {{limit:UInt32}} OFFSET {{offset:UInt32}}
        {tail}
        """,
        params=params,
    )
    if not located:
        return []
    pairs = [(str(r["memory_id"]), int(r["version"])) for r in located]
    # The located versions passed the whole condition; their previews need the names alone.
    fetch_params: dict[str, Any] = {"org": params["org"], "pairs": pairs}
    previews = await ch.query_all(
        f"""
        SELECT memory_id, version, value_preview
        FROM loom.memory
        WHERE org = {{org:String}}
          AND {label_scope.key_sql(label, fetch_params)}
          AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}}
        LIMIT 1 BY memory_id, version
        """,
        params=fetch_params,
    )
    by_pair = {(str(p["memory_id"]), int(p["version"])): p["value_preview"] for p in previews}
    out: list[MemoryRow] = []
    for r in located:
        pair = (str(r["memory_id"]), int(r["version"]))
        out.append(_hydrate({**r, "value": by_pair.get(pair), "value_unread": pair not in by_pair}))
    return out


async def versions_above(
    org: str,
    namespace: str,
    rows: list[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str, str], list[tuple[int, bool, int, str, bool]]]:
    """Every committed version of each row's key (agent, user_id, session_id, memory_key)
    above the lowest version among `rows`, newest first, with whether it is a delete's
    tombstone (a blacklist sweep's is not one), for memory.delete_version's tombstone the
    version it removed (0 otherwise), the content_sha256 of a live version ('' for any
    tombstone), and whether that tombstone of memory.delete_version is a withdrawal's.
    From loom.memory_versions, which keeps every version (a merge of loom.memory keeps
    only the newest). Read with sequential consistency, since the answer feeds the
    write."""
    if not rows:
        return {}
    ch = ch or _default_client()
    keys = sorted({(r["agent"], r["user_id"], r["session_id"], r["memory_key"]) for r in rows})
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": keys,
        "v": min(int(r["version"]) for r in rows),
        "sweep": SWEEP_REASON_PREFIX,
        "dv": DELETE_VERSION_TRACE,
        "wv": WITHDRAW_VERSION_TRACE,
    }
    found = await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key,
               arrayReverseSort(
                   groupArray((version, deleted, target, live_sha, withdrawn))
               ) AS versions
        FROM (
            SELECT agent, user_id, session_id, memory_key, version,
                   tombstoned_at IS NOT NULL
                       AND NOT startsWith(expire_reason, {{sweep:String}}) AS deleted,
                   tombstoned_at IS NOT NULL
                       AND startsWith(source_trace, {{wv:String}}) AS withdrawn,
                   multiIf(
                       withdrawn,
                       toUInt64OrZero(substring(source_trace, length({{wv:String}}) + 1)),
                       tombstoned_at IS NOT NULL AND startsWith(source_trace, {{dv:String}}),
                       toUInt64OrZero(substring(source_trace, length({{dv:String}}) + 1)),
                       0
                   ) AS target,
                   if(tombstoned_at IS NULL, toString(content_sha256), '') AS live_sha
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (agent, user_id, session_id, memory_key)
                  IN {{keys:Array(Tuple(String, String, String, String))}}
              AND version > {{v:UInt64}}
        )
        GROUP BY agent, user_id, session_id, memory_key
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params=params,
    )
    return {
        (f["agent"], f["user_id"], f["session_id"], f["memory_key"]): [
            (int(v), bool(d), int(t), hash_text(sha), bool(w)) for v, d, t, sha, w in f["versions"]
        ]
        for f in found
    }


# The columns a copy of a row may change that a write of a new value replaces from its own
# input or its insert, whatever the row it read held: the tags and confidence a label or
# demotion changes, the entities the entity worker adds (a write of new text takes its
# own, or none), the value (a copy keeps its hash) and the retention `ch.insert` stamps.
# A status, a redaction and the other verdicts a revision resets stay compared: the
# write's own checks read them.
COPY_FREE_COLUMNS = (
    "version",
    "updated_at",
    "tags",
    "confidence",
    "entities",
    "value",
    "value_json",
    *STAMP_COLUMNS,
)


async def copy_hashes(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, str, str, str, int]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str, str, int], int]:
    """A hash of every column but COPY_FREE_COLUMNS of each version named by (agent,
    user_id, session_id, memory_key, version), from loom.memory_versions: two versions with
    one hash differ only in what a write of a new value replaces. Read with sequential
    consistency, since the answer feeds the write."""
    if not versions:
        return {}
    ch = ch or _default_client()
    found = await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key, version,
               cityHash64(tuple(* EXCEPT ({", ".join(COPY_FREE_COLUMNS)}))) AS kept
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (agent, user_id, session_id, memory_key, version)
              IN {{versions:Array(Tuple(String, String, String, String, UInt64))}}
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params={"org": org, "ns": namespace, "versions": list(versions)},
    )
    return {
        (f["agent"], f["user_id"], f["session_id"], f["memory_key"], int(f["version"])): int(
            f["kept"]
        )
        for f in found
    }


async def live_keys(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The identity and key of every row memory.list serves with every identity at "*" and
    superseded and duplicate rows included, as one statement reads them, under the same
    label scope: no deleted row, no rejected row and no proposed row, which is on trial.
    At most `limit` + 1, so a caller can tell it was cut."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "limit": int(limit) + 1}
    where = [
        "org = {org:String}",
        await label_scope.where(params, org=org, targets=[namespace]),
        # list_by_namespace's predicates: an exporter reads a key outside its listing as
        # a row its pages skipped.
        "status != 'rejected'",
        "tombstoned_at IS NULL",
        "status != 'proposed'",
        *scope_where(scope, params),
    ]
    return await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        ORDER BY agent, user_id, session_id, memory_key
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )


async def namespace_version(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """The namespace's newest memory version — the change watermark for
    pollers. Every write path inserts a row with a
    higher `version`, so `max(version)` moves on any set, update, delete,
    pin or restore. No FINAL: the maximum over every version row IS the
    newest. 0 for an empty namespace."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT max(version) AS v
        FROM loom.memory
        WHERE org = {org:String} AND namespace = {ns:String}
        """,
        params={"org": org, "ns": namespace},
    )
    return int((rows[0] if rows else {}).get("v") or 0)


async def count_by_namespace(
    identity: Identity,
    *,
    scope: ReadFilters,
    memory_type: str | None = None,
    pinned_only: bool = False,
    conflicted_only: bool = False,
    undecided_only: bool = False,
    deleted_only: bool = False,
    key_prefix: str | None = None,
    source_trace: str | None = None,
    tag_filter: TagFilter | None = None,
    contains: str | None = None,
    ref_states: Sequence[str] | None = None,
    id_prefix: str = "",
    applies: str = "",
    ended_lineages: Sequence[str] = (),
    merged: Sequence[tuple[str, str, datetime]] = (),
    private_tag: str | None = None,
    include_tombstoned: bool = False,
    created_since: datetime | None = None,
    ch: _CHClient | None = None,
    include_duplicates: bool = True,
    include_superseded: bool = True,
    include_proposed: bool = True,
) -> int:
    """Total rows matching the same scope as `list_by_namespace` — the true
    count behind a (possibly truncated) list page, so the UI can show
    "N of TOTAL" rather than "N of <page cap>". WHERE mirrors
    `list_by_namespace` exactly; keep the two in sync.
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": identity.org,
        "ns": identity.namespace,
    }
    label = await label_scope.scope(identity.org, [identity.namespace])
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params),
        "status != 'rejected'",
    ]
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    if not include_duplicates:
        where.append("status != 'duplicate'")  # as list_by_namespace
    if not include_superseded:
        where.append("status != 'superseded'")  # as list_by_namespace
    if not include_proposed:
        where.append("status != 'proposed'")  # as list_by_namespace
    _identity_where(identity, where, params)
    where.extend(scope_where(scope, params))
    _content_where(
        where,
        params,
        label,
        memory_type=memory_type,
        pinned_only=pinned_only,
        conflicted_only=conflicted_only,
        undecided_only=undecided_only,
        deleted_only=deleted_only,
        key_prefix=key_prefix,
        source_trace=source_trace,
        tag_filter=tag_filter,
        contains=contains,
    )
    memory_id_where(
        where,
        params,
        ref_states=ref_states,
        id_prefix=id_prefix,
        applies=applies,
        ended_lineages=ended_lineages,
        merged=merged,
        private_tag=private_tag,
    )
    if created_since is not None:
        where.append("created_at >= {since:DateTime}")
        params["since"] = created_since
    tail = INDEX_SET_CAP if pinned_only else ""
    row = await ch.query_one(
        f"SELECT count() AS n FROM loom.memory FINAL WHERE {' AND '.join(where)} {tail}",
        params=params,
    )
    return int(row["n"]) if row else 0


async def _overlay_usage_totals(row: MemoryRow, ch: _CHClient) -> MemoryRow:
    """The row with its usage counters raised to its usage totals (`usage_counters`). A
    failed read keeps the row's own counters and is noted (`memory: usage_totals_unread`)."""
    [raised] = await overlay_usage_totals_many([row], ch=ch)
    return raised


async def overlay_usage_totals_many(
    rows: list[MemoryRow], *, ch: _CHClient | None = None
) -> list[MemoryRow]:
    """`_overlay_usage_totals` for rows of one namespace, in one statement."""
    if not rows:
        return rows
    by_id = await usage_totals_by_id(
        rows[0].org, rows[0].namespace, [str(r.memory_id) for r in rows], ch=ch
    )
    return [
        r.model_copy(update=usage_counters.raised(dict(r), by_id.get(str(r.memory_id))))
        for r in rows
    ]


async def usage_totals_by_id(
    org: str, namespace: str, memory_ids: list[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """The summed usage totals of the namespace's `memory_ids`, by memory_id, as
    `usage_counters.raised` takes them; none when the read fails (noted as
    `memory: usage_totals_unread`)."""
    if not memory_ids:
        return {}
    try:
        totals = await (ch or _default_client()).query_all(
            usage_counters.TOTALS_BY_ID, params={"org": org, "ns": namespace, "ids": memory_ids}
        )
    except Exception as e:  # noqa: BLE001 — usage totals are optional; keep the rows
        degradations.partial("memory", "usage_totals_unread", e)
        return {}
    return {str(t["memory_id"]): t for t in totals}


# The memory rows the inventory counts: not tombstoned and in a served status
# (`served_status_sql`, as the search legs read it: not a duplicate, superseded,
# proposed or rejected row). Expiry and validity follow `memory.list` and `memory.get`:
# a row past `expires_at` or `valid_to` is served until the sweep, so it counts.
async def live_tally(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    stored_only: bool = False,
    ch: _CHClient | None = None,
) -> tuple[int, datetime | None]:
    """The namespace's memory rows inside `scope` (`SERVED_ROWS`), and the newest write
    among them; `stored_only`, its own rows without the shadow rows the request reads."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await label_scope.scope(org, [namespace])
    if stored_only:
        label = label_scope.without_shadows(label)
    names = label_scope.namespaces_sql(label, params)
    row = await ch.query_one(
        "SELECT count() AS n, if(n = 0, NULL, max(updated_at)) AS latest FROM loom.memory FINAL "
        f"WHERE org = {{org:String}} AND {names} AND {SERVED_ROWS}" + scope_and(scope, params),
        params,
    )
    return (int(row["n"]), row["latest"]) if row else (0, None)


async def _live_rows_where(org: str, namespace: str, params: dict[str, Any]) -> str:
    """The condition of the rows `live_row_count` counts, under the request's label scope,
    its values bound into `params`."""
    params["org"] = org
    names = await label_scope.where(params, org=org, targets=[namespace])
    return f"org = {{org:String}} AND {names} AND tombstoned_at IS NULL"


async def shadow_set_rows(
    org: str,
    shadow: str,
    *,
    scope: ReadFilters,
    label: LabelScope,
    limit: int,
    ch: _CHClient | None = None,
) -> dict[int, int]:
    """The served memory rows inside `scope` and the current documents, which carry no
    read scope, of the derived shadow `shadow`, by label set id, for the `limit` lowest ids
    that hold one, less the rows the removal entries of `label` leave out
    (`label_scope.removals_and`): one read of the shadow, whose caller sums the sets
    `label` admits."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "shadow": shadow, "cap": limit}
    removals = label_scope.removals_and(label, target_of(shadow), params)
    rows = await ch.query_all(
        "SELECT label_set_id, count() AS n FROM ("
        "SELECT label_set_id FROM loom.memory FINAL WHERE org = {org:String} "
        f"AND namespace = {{shadow:String}} AND {SERVED_ROWS}{removals}{scope_and(scope, params)} "
        "UNION ALL SELECT label_set_id FROM loom.documents FINAL WHERE org = {org:String} "
        f"AND namespace = {{shadow:String}} AND superseded_at IS NULL{removals}"
        ") GROUP BY label_set_id ORDER BY label_set_id LIMIT {cap:UInt64}",
        params,
    )
    return {int(r["label_set_id"]): int(r["n"]) for r in rows}


async def live_row_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """How many memory rows of the namespace are not tombstoned, served or not (unlike
    `live_tally`), with no read scope."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    where = await _live_rows_where(org, namespace, params)
    row = await ch.query_one(f"SELECT count() AS n FROM loom.memory FINAL WHERE {where}", params)
    return int((row or {}).get("n") or 0)


async def live_row_counts_by_writer(
    org: str, namespace: str, *, not_by: Sequence[str], ch: _CHClient | None = None
) -> tuple[int, int]:
    """`live_row_count`, and how many of those rows no actor in `not_by` wrote, in one
    statement."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"not_by": list(not_by)}
    where = await _live_rows_where(org, namespace, params)
    row = await ch.query_one(
        "SELECT count() AS n, countIf(actor NOT IN {not_by:Array(String)}) AS others "
        f"FROM loom.memory FINAL WHERE {where}",
        params,
    )
    return (int(row["n"]), int(row["others"])) if row else (0, 0)


# Identity column → the rows that name one. `user_id` '-' is the unset identity, never
# a user; `actor` '' is a row written before it was stamped.
_NAMED: dict[IdentityColumn, str] = {
    "agent": "agent != ''",
    "actor": "actor != ''",
    "user_id": "user_id NOT IN ('', '-')",
}


async def identity_tally(
    org: str,
    namespace: str,
    column: IdentityColumn,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[int, list[tuple[str, int]]]:
    """Distinct values of `column` (agent, actor or user_id) on the rows `live_tally`
    counts, and the `limit` that carry the most rows."""
    ch = ch or _default_client()
    # The total rides on the listed rows, so at least one is read.
    params: dict[str, Any] = {"org": org, "lim": max(1, limit)}
    names = await label_scope.where(params, org=org, targets=[namespace])
    rows = await ch.query_all(
        f"SELECT {column} AS name, count() AS n, count() OVER () AS total "
        "FROM loom.memory FINAL "
        f"WHERE org = {{org:String}} AND {names} AND {SERVED_ROWS} "
        f"AND {_NAMED[column]}{scope_and(scope, params)} "
        f"GROUP BY {column} ORDER BY n DESC, name LIMIT {{lim:UInt32}}",
        params,
    )
    total = int(rows[0]["total"]) if rows else 0
    return total, [(str(r["name"]), int(r["n"])) for r in rows][:limit]


# A memory row within its namespace: (agent, user_id, session_id, memory_key).
RowKey = tuple[str, str, str, str]
# Copies can share the same key and version.
RevisionKey = tuple[RowKey, str, str, int, bool]


_REVISION_LABELS = ("input_namespaces", "label_set_id", "reach_removed")


def _revision_expiry(include_expired: bool) -> str:
    return "" if include_expired else " AND (expires_at IS NULL OR expires_at > now())"


def _revision_order(label: LabelScope) -> str:
    """After an interrupted write both names of a key can hold a live row.
    Select one as a read by key would, before limiting the whole batch."""
    if len(label_scope.read_names(label)) < 2:
        return ""
    return f"ORDER BY {WILDCARD_KEY_ORDER} LIMIT 1 BY agent, user_id, session_id, memory_key"


async def live_revisions(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    memory_ids: Sequence[str],
    identities: Sequence[RowKey],
    hash_max_bytes: int,
    ch: _CHClient | None = None,
    noted: bool = False,
    include_expired: bool = True,
) -> list[dict[str, Any]]:
    """The live heads of the rows named by `memory_ids` or by full identity
    (agent, user_id, session_id, memory_key), with the identifiers a citation needs
    (memory_id, version, status, content hash) and no content, inside the caller's read
    `scope` and the namespace's label scope. The hash is the one memory.get serves
    (`_served_hashes`), for a row whose value is at most `hash_max_bytes`. A
    high-sensitivity row gets none: a short secret's hash can be guessed, and these
    reports are unaudited reads, so it is left out as
    memory.list leaves it out. `hash_withheld` says which rule left a hash out: 'high',
    'size', or '' for a row that is hashed. A citation must match
    the live head a read by key selects within both scopes, including a row in a
    readable shadow. Its id, version and redaction state must still agree.
    Review excludes expired rows before choosing the head. Findings can cite them.
    With `noted`, note the served head's label for an audit that names this key."""
    if not memory_ids and not identities:
        return []
    ch = ch or _default_client()
    label = await label_scope.scope(org, [namespace])
    # Under Postgres the authority picks the winner after this read.
    # Allow a candidate under each readable name until then.
    names = len(label_scope.read_names(label))
    copies = names if pg.enabled() else 1
    params: dict[str, Any] = {"org": org, "cap": (len(memory_ids) + len(identities)) * copies}
    labels = ", " + ", ".join(_REVISION_LABELS) if noted and not pg.enabled() else ""
    in_label = label_scope.namespaces_sql(label, params)
    # A branch is sent only for a list that names a row. Beside an `IN` over an empty
    # list, a server that does not fold it away cannot prune the other branch by the
    # sorting key or the memory_id index, and reads the whole namespace.
    named: list[str] = []
    visible = f"org = {{org:String}} AND {in_label} AND tombstoned_at IS NULL"
    visible += _revision_expiry(include_expired) + scope_and(scope, params)
    by_copy = memory_ids and names > 1 and not pg.enabled()
    if memory_ids:
        params["ids"] = list(memory_ids)
        by_id = "memory_id IN {ids:Array(UUID)}"
        if by_copy:
            # Locate the keys before selecting the winner. A requested id
            # alone could otherwise force a losing copy to win.
            by_id = (
                "(agent, user_id, session_id, memory_key) IN ("
                "SELECT agent, user_id, session_id, memory_key FROM loom.memory FINAL "
                f"WHERE {visible} AND {by_id})"
            )
        named.append(by_id)
    if identities:
        params["identities"] = list(identities)
        named.append(
            "(agent, user_id, session_id, memory_key)"
            " IN {identities:Array(Tuple(String, String, String, String))}"
        )
    # The id is selected under another name: an alias named memory_id would shadow the
    # column in WHERE.
    rows = await ch.query_all(
        f"""
        SELECT namespace, memory_key, toString(memory_id) AS id, version, sensitivity, value_len,
               redacted_at IS NOT NULL AS redacted,
               agent, user_id, session_id, memory_type, source_class, updated_at, status{labels}
        FROM loom.memory FINAL
        WHERE {visible} AND ({" OR ".join(named)})
        {"" if pg.enabled() else _revision_order(label)}
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )
    if by_copy:
        ids, keys = set(memory_ids), set(identities)
        rows = [r for r in rows if r["id"] in ids or _row_key(r) in keys]
    heads = None
    if pg.enabled() and rows:
        heads = await pg_memory.served_key_heads(
            org,
            list(dict.fromkeys(_row_key(r) for r in rows)),
            label=label,
            scope=scope,
            include_tombstoned=False,
            include_expired=include_expired,
        )
        rows = [r for r in rows if _served(r, heads.get(_row_key(r)))]
    # 0 cites no hash; otherwise every row but a high one or one over the bound.
    for r in rows:
        r["hash_withheld"] = _hash_withheld(r, hash_max_bytes)
    hashable = [r for r in rows if not r["hash_withheld"]]
    hashes = await _served_hashes(org, label, hashable, hash_max_bytes, ch, heads, include_expired)
    for r in rows:
        r["content_sha256"] = hashes.get(_revision_key(r), "")
        r["memory_id"] = r.pop("id")
        if noted:
            if heads is not None:
                audit_label.note(heads[_row_key(r)])
            else:
                audit_label.note({**r, "org": org})
                for column in _REVISION_LABELS:
                    del r[column]
        del r["namespace"], r["sensitivity"], r["value_len"], r["redacted"]
    return rows


def _hash_withheld(r: dict[str, Any], hash_max_bytes: int) -> str:
    """Why `live_revisions` reads no hash for the row: 'high' for a high-sensitivity
    row, 'size' for a value over the bound (every value when the bound is 0), else ''."""
    if r["sensitivity"] == "high":
        return "high"
    return "size" if hash_max_bytes <= 0 or int(r["value_len"]) > hash_max_bytes else ""


def _row_key(r: dict[str, Any]) -> RowKey:
    return (r["agent"], r["user_id"], r["session_id"], r["memory_key"])


def _revision_key(r: dict[str, Any]) -> RevisionKey:
    return (_row_key(r), r["namespace"], str(r["id"]), int(r["version"]), bool(r["redacted"]))


def _served(r: dict[str, Any], head: dict[str, Any] | None) -> bool:
    """The two names of a key can hold different rows at the same version."""
    return (
        head is not None
        and head.get("tombstoned_at") is None
        and head["namespace"] == r["namespace"]
        and str(head["memory_id"]) == str(r["id"])
        and int(head["version"]) == int(r["version"])
        and (head.get("redacted_at") is not None) == bool(r["redacted"])
    )


async def _served_hashes(
    org: str,
    label: LabelScope,
    revisions: list[dict[str, Any]],
    max_bytes: int,
    ch: _CHClient,
    heads: dict[RowKey, dict[str, Any]] | None,
    include_expired: bool,
) -> dict[RevisionKey, str]:
    """The hash memory.get serves for each exact copy of a revision: the hash
    of the value it serves, not the stored column, which can differ for an object (the
    JSON column drops a null field). The value is read by each row's whole sorting key
    (the primary index prunes to their granules), hashed here and never returned. Under
    Postgres (`heads`) the value is the authority's head's, which `live_revisions` kept
    only at the version ClickHouse selected. On ClickHouse, a row revised between the two
    reads gets none rather than another revision's."""
    if not revisions:
        return {}
    if heads is not None:
        # memory.get serves the authority's head, whose value keeps a null field; every
        # revision here is its head's version (`_served`).
        return {
            _revision_key(r): served_content_sha256(
                parse_memory_value(heads[_row_key(r)].get("value"))
            )
            for r in revisions
        }
    keys = [_row_key(r) for r in revisions]
    params: dict[str, Any] = {"org": org, "keys": keys, "cap": len(keys), "max": max_bytes}
    in_label = label_scope.namespaces_sql(label, params)
    rows = await ch.query_all(
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, version, id, redacted, value
        FROM (
            SELECT namespace, agent, user_id, session_id, memory_key, version,
                   toString(memory_id) AS id, redacted_at IS NOT NULL AS redacted,
                   sensitivity, value_len, {SERVED_VALUE} AS value
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND {in_label} AND tombstoned_at IS NULL
              {_revision_expiry(include_expired)}
              AND (agent, user_id, session_id, memory_key)
                  IN {{keys:Array(Tuple(String, String, String, String))}}
            {_revision_order(label)}
        )
        WHERE sensitivity != 'high' AND value_len <= {{max:UInt32}}
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )
    # Decoded as memory.get decodes it: a string value is stored raw, not as JSON.
    return {_revision_key(r): served_content_sha256(parse_memory_value(r["value"])) for r in rows}
