"""Row builder and statements for `loom.entity_records`, the records of a namespace's
entity kinds (docs/architecture/entity-identity.md#entity-kinds-and-records).

Every read is keyed by `(org, namespace, kind, key)`, the table's sort key, or by its
match-key bloom index, and takes FINAL. A read that serves records applies the history
window through `LIVE_WINDOW`, the one text every such read splices, bound from
`knowledge_entity_catalog_history_days`. The builder takes the time and version from its
caller: no builder reads the clock.

A record leaves in two steps: a retirement writes a new version of its row with state
`retired`, and once past the window a lightweight delete removes every version of the key
up to the retired one, so no older live version comes back under FINAL.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import batched
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.background import bounded_gather
from server.core.ch import decision_reads, decision_settings, sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.item_links import passing
from server.memory.domain.entity_kinds import (
    PERSON_KEYS_SQL,
    REACH_SQL,
    USER_RECORD_SQL,
    EntityRecord,
    RecordInput,
    RecordRef,
    address_of,
    record_key,
)
from server.memory.domain.person_identity import Holder

TABLE: Final = "loom.entity_records"
# Every column a write sets, in schema order.
COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "kind",
    "key",
    "origin",
    "partition",
    "names",
    "name_keys",
    "aliases",
    "match_keys",
    "person_keys",
    "attributes",
    "state",
    "retired_at",
    "first_seen",
    "last_seen",
    "digest",
    "version",
)
# A record a read serves: live, or retired within the history window.
LIVE_WINDOW: Final = (
    "(state = 'live' OR retired_at > now64(3) - toIntervalDay({history_days:UInt16}))"
)
_RECORD: Final = (
    "namespace, kind, key, origin, partition, names, name_keys, aliases, match_keys, "
    "person_keys, attributes, toString(state) AS state, retired_at, first_seen, last_seen, "
    "version, source_class"
)
# What a suggestion pool reads of a record: the planners (`entity_suggest.plan_mention`,
# `plan_record`) score its names and compare its origin, match keys and person keys, so its
# name keys, aliases and attributes, the widest columns, and its source class stay unread
# (`_pool_record`).
_POOL_RECORD: Final = (
    "namespace, kind, key, origin, partition, names, match_keys, person_keys, "
    "toString(state) AS state, retired_at, first_seen, last_seen, version"
)
_OWNERS: Final = (
    "SELECT key, origin, toString(state) AS state, digest, first_seen, version "
    f"FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND key IN {keys:Array(String)}"
)
# (namespace, kind, key) completes the sort key, so FINAL serves at most one row per
# namespace and key: the limit, bound to the namespaces times a chunk's keys, never cuts a
# record asked for.
_BY_KEYS: Final = (
    f"SELECT {_RECORD} FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND kind = {kind:String} "
    "AND key IN {keys:Array(String)} "
    f"AND {LIVE_WINDOW} LIMIT {{limit:UInt32}}"
)
# A row per held match key, at most `limit` holders of each in each namespace, so one key's
# many holders never crowd out another key's, nor one namespace's another's.
_BY_MATCH_KEYS: Final = (
    f"SELECT mk, {_RECORD} FROM {TABLE} FINAL "
    "ARRAY JOIN arrayIntersect(match_keys, {mks:Array(String)}) AS mk "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND kind = {kind:String} "
    "AND hasAny(match_keys, {mks:Array(String)}) "
    f"AND {LIVE_WINDOW} ORDER BY mk, namespace, key LIMIT {{limit:UInt32}} BY mk, namespace"
)
# A page of the live rows of one origin of a kind, past a key in key order: what a
# snapshot's write retires from, a range of `(org, namespace, kind, key)` read in its order.
# Retired rows stay out: they wait out the history window, and no write retires them again.
_LIVE_OF_ORIGIN: Final = (
    f"SELECT key, partition FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND key > {after:String} AND origin = {origin:String} AND state = 'live' "
    "ORDER BY key LIMIT {limit:UInt32}"
)
# Every column of a live row of one origin but its state, retirement time and version: what
# its retired version copies; the version is read for the retired one to pass. Point reads
# on the sort key.
_RETIRED_COPIES: Final = tuple(c for c in COLUMNS if c not in ("state", "retired_at", "version"))
_RETIRING: Final = (
    f"SELECT {', '.join(_RETIRED_COPIES)}, version FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND key IN {keys:Array(String)} AND origin = {origin:String} AND state = 'live' "
    "LIMIT {limit:UInt32}"
)
# The keys of one origin retired before the history window, each with its retired version:
# the cut its delete removes versions up to.
_EXPIRED: Final = (
    f"SELECT key, version FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND origin = {origin:String} AND state = 'retired' "
    f"AND NOT {LIVE_WINDOW} ORDER BY key LIMIT {{n:UInt32}}"
)
# Whether one origin holds any retired record of a kind, inside the history window or past
# it: a removed catalogue is done only once none is left, whatever the window says on
# either clock.
_RETIRED_LEFT: Final = (
    f"SELECT key FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND origin = {origin:String} AND state = 'retired' LIMIT 1"
)
# Every version of each key up to its own cut, whatever its state: an older live version
# that has not merged cannot come back under FINAL, and a version written after the cut, by
# the origin or another taking the key over, stays.
_DELETE_UP_TO_CUTS: Final = (
    f"DELETE FROM {TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND key IN {keys:Array(String)} "
    "AND version <= transform(key, {keys:Array(String)}, {cuts:Array(UInt64)}, toUInt64(0)) "
    "SETTINGS lightweight_deletes_sync = 2"
)
# The suggestion pass's window: the namespace's rows past its position `(version, kind,
# key)` up to a version, in that order, retired ones too. One write gives a chunk of rows
# one version, so the position names the last row read and not its version alone; the
# version is bound apart too, so `idx_version` prunes.
_CHANGED_SINCE: Final = (
    f"SELECT {_RECORD} FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND version >= {v:UInt64} AND version <= {upto:UInt64} "
    "AND (version, kind, key) > ({v:UInt64}, {kind:String}, {key:String}) "
    "ORDER BY version, kind, key LIMIT {limit:UInt32}"
)
# The blocking read of many names in one statement: each query `(index, keys)` keeps its
# `pool` records with the most keys in common, the union of every query's keys on
# `idx_name_keys`.
_BY_NAME_KEYS: Final = (
    f"SELECT q.1 AS qi, {_POOL_RECORD}, length(arrayIntersect(name_keys, q.2)) AS overlap "
    f"FROM {TABLE} FINAL "
    "ARRAY JOIN {queries:Array(Tuple(UInt32, Array(String)))} AS q "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND hasAny(name_keys, {qk:Array(String)}) AND hasAny(name_keys, q.2) "
    f"AND {LIVE_WINDOW} ORDER BY qi, overlap DESC, key "
    "LIMIT {pool:UInt32} BY qi LIMIT {limit:UInt32}"
)
# The holders of many match keys in one namespace, at most `pool` of each.
_HOLDERS_BY_MATCH_KEY: Final = (
    f"SELECT mk, {_POOL_RECORD} FROM {TABLE} FINAL "
    "ARRAY JOIN arrayIntersect(match_keys, {mks:Array(String)}) AS mk "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String} "
    "AND hasAny(match_keys, {mks:Array(String)}) "
    f"AND {LIVE_WINDOW} ORDER BY mk, key LIMIT {{pool:UInt32}} BY mk LIMIT {{limit:UInt32}}"
)
# The records one origin keyed by upstream account ids: (namespace, kind, key) completes
# the sort key, so these are point reads and FINAL serves at most one row per kind and key.
_BY_STORE_IDS: Final = (
    f"SELECT kind, key, person_keys FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND kind IN {kinds:Array(String)} "
    "AND key IN {keys:Array(String)} AND origin = {origin:String} "
    f"AND {LIVE_WINDOW} LIMIT {{limit:UInt32}}"
)
# The served records of person kinds that hold one of the person keys, a row per held key
# and at most `pool` of each: `pk` is one of the bound keys, so `LIMIT BY` bounds the rows
# at `pool` a key. `(namespace, kind)` is a sort-key prefix and `idx_person_keys` skips the
# granules that hold none of the keys.
_PERSON_HOLDERS: Final = (
    "SELECT pk, namespace, kind, key, origin, first_seen, person_keys "
    f"FROM {TABLE} FINAL "
    "ARRAY JOIN arrayIntersect(person_keys, {keys:Array(String)}) AS pk "
    "WHERE org = {org:String} AND (namespace, kind) IN {pairs:Array(Tuple(String, String))} "
    "AND hasAny(person_keys, {keys:Array(String)}) "
    f"AND {LIVE_WINDOW} LIMIT {{pool:UInt32}} BY pk"
)
# not a setting: the person holders statements one read runs at once
PERSON_HOLDERS_AT_ONCE: Final = 4
NAME_QUERIES_MAX: Final = 200  # not a setting: the names one blocking read scores
HOLDER_KEYS_MAX: Final = 1_000  # not a setting: the match keys one holders read binds
# The point reads of a person erasure's records by key, newest version each.
_BY_REFS: Final = (
    f"SELECT {_RECORD} FROM {TABLE} FINAL "
    "WHERE org = {org:String} "
    "AND (namespace, kind, key) IN {refs:Array(Tuple(String, String, String))}"
)


def person_refs_sql(*, user: bool, reach: bool) -> str:
    """The records a person erasure finds the person by, in any version and so without
    FINAL: those that held one of `{contact_keys}`, the person keys of their emails, and
    (`user`) those written under `{uid}`, with the declared aliases of each such version;
    in `{reach}` alone with `reach`; at most `{limit}`. Each column is read in a branch of
    its own, through `idx_person_keys` and `idx_user`, which an `OR` of the two would
    serve neither, under the outer `SELECT`'s `LIMIT`: one written after `UNION ALL`
    binds its last branch alone."""
    scope = f" AND {REACH_SQL}" if reach else ""
    branches = " UNION ALL ".join(
        f"SELECT namespace, kind, key, aliases FROM {TABLE} "
        f"WHERE org = {{org:String}} AND {who}{scope}"
        for who in (PERSON_KEYS_SQL, *((USER_RECORD_SQL,) if user else ()))
    )
    return (
        "SELECT namespace, kind, key, groupUniqArrayArray(aliases) AS aliases "
        f"FROM ({branches}) GROUP BY namespace, kind, key LIMIT {{limit:UInt32}}"
    )


# The records under some keys of one kind in some namespaces that a read serves, on the
# sort key's `(org, namespace, kind, key)` prefix: whom a person erasure's address may name
# by its key besides the person. At most `{per_key}` of each key.
_HOLDING: Final = (
    f"SELECT namespace, key FROM {TABLE} FINAL WHERE org = {{org:String}} AND {REACH_SQL} "
    "AND kind = {kind:String} AND key IN {keys:Array(String)} "
    f"AND {LIVE_WINDOW} ORDER BY key, namespace LIMIT {{per_key:UInt32}} BY key"
)


class LiveRow(NamedTuple):
    """A live row of an origin, as a snapshot's write reads it."""

    key: str
    partition: str


class PersonRow(NamedTuple):
    """A record a person erasure finds the person by, and the aliases any version of it
    declared."""

    namespace: str
    kind: str
    key: str
    aliases: tuple[str, ...]


class Owner(NamedTuple):
    """The newest row of a key, as a write reads it to decide who owns the key."""

    origin: str
    state: str
    digest: str
    first_seen: datetime
    version: int


def record_row(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    r: RecordInput,
    *,
    actor: str,
    source_class: str,
    first_seen: datetime,
    now: datetime,
    version: int,
    digest: str,
) -> dict[str, Any]:
    """One live version of a record, written at `now` and keeping `first_seen`."""
    return {
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "source_class": source_class,
        "kind": kind,
        "key": r.key,
        "origin": origin,
        "partition": r.partition,
        "names": list(r.names),
        "name_keys": list(r.name_keys),
        "aliases": list(r.aliases),
        "match_keys": list(r.match_keys),
        "person_keys": list(r.person_keys),
        "attributes": dict(r.attributes),
        "state": "live",
        "retired_at": None,
        "first_seen": first_seen,
        "last_seen": now,
        "digest": digest,
        "version": version,
    }


def _record(row: dict[str, Any]) -> EntityRecord:
    retired = row.get("retired_at")
    return EntityRecord(
        namespace=str(row["namespace"]),
        kind=str(row["kind"]),
        key=str(row["key"]),
        origin=str(row["origin"]),
        partition=str(row["partition"]),
        names=tuple(row["names"]),
        name_keys=tuple(row["name_keys"]),
        aliases=tuple(row["aliases"]),
        match_keys=tuple(row["match_keys"]),
        person_keys=tuple(row["person_keys"]),
        attributes=dict(row["attributes"]),
        state=str(row["state"]),
        retired_at=to_naive_utc(retired) if retired else None,
        first_seen=to_naive_utc(row["first_seen"]),
        last_seen=to_naive_utc(row["last_seen"]),
        version=int(row["version"]),
        source_class=str(row["source_class"]),
    )


def _pool_record(row: dict[str, Any]) -> EntityRecord:
    """A record as a pool read serves it (`_POOL_RECORD`): no name keys, aliases,
    attributes or source class."""
    return _record(row | {"name_keys": (), "aliases": (), "attributes": {}, "source_class": ""})


def _pool_records(rows: Sequence[dict[str, Any]]) -> list[EntityRecord]:
    """The records of one pool statement's `rows`, each built once however many pools
    hold it: a statement reads one namespace and kind, so its key names it."""
    built: dict[str, EntityRecord] = {}
    out = []
    for r in rows:
        k = str(r["key"])
        if (record := built.get(k)) is None:
            record = built[k] = _pool_record(r)
        out.append(record)
    return out


async def owners(
    org: str, namespace: str, kind: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Owner]:
    """The newest row of each of `keys` that has one: its origin, state, digest, first
    sighting and version. Decision statements, read in order: they decide whether a write
    may take a key."""
    client = ch or _default_client()
    out: dict[str, Owner] = {}
    with decision_reads(), sequential_reads():
        for part in ch_params.chunks(sorted(set(keys))):
            rows = await client.query_all(
                _OWNERS, params={"org": org, "ns": namespace, "kind": kind, "keys": part}
            )
            for r in rows:
                out[str(r["key"])] = Owner(
                    str(r["origin"]),
                    str(r["state"]),
                    str(r["digest"]),
                    to_naive_utc(r["first_seen"]),
                    int(r["version"]),
                )
    return out


async def insert(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of record rows built by `record_row`."""
    if rows:
        await (ch or _default_client()).insert(TABLE, list(rows))


async def live_of_origin(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    *,
    after: str = "",
    limit: int,
    ch: _CHClient | None = None,
) -> list[LiveRow]:
    """The live rows of `origin`'s records of `kind` whose key sorts past `after`, at most
    `limit` in key order: a decision statement, which decides what is retired."""
    rows = await (ch or _default_client()).query_all(
        _LIVE_OF_ORIGIN,
        params={
            "org": org,
            "ns": namespace,
            "kind": kind,
            "origin": origin,
            "after": after,
            "limit": limit,
        },
        settings=decision_settings(),
    )
    return [LiveRow(str(r["key"]), str(r["partition"])) for r in rows]


def retired_row(row: Mapping[str, Any], at: datetime, now_ns: int) -> dict[str, Any]:
    """The retired version of a live row `_RETIRING` read: every column kept, the state
    `retired`, the retirement time `at`, and a version past the live row's at `now_ns`.
    Live versions come from the application's clock too, so the retirement replaces the
    row under FINAL whatever ClickHouse's clock says."""
    out = {c: row[c] for c in _RETIRED_COPIES}
    for c in ("names", "name_keys", "aliases", "match_keys", "person_keys"):
        out[c] = list(out[c])
    out["attributes"] = dict(out["attributes"])
    out["first_seen"] = to_naive_utc(out["first_seen"])
    out["last_seen"] = to_naive_utc(out["last_seen"])
    version = passing(now_ns, int(row["version"]))
    return {**out, "state": "retired", "retired_at": to_naive_utc(at), "version": version}


async def retire(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    keys: Sequence[str],
    at: datetime,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Write the retired version of each of `keys` that `origin` holds live: point reads
    of the whole rows, decision statements read in order, then one insert per chunk of
    keys. Answers the records retired."""
    client = ch or _default_client()
    params = {"org": org, "ns": namespace, "kind": kind, "origin": origin}
    retired = 0
    for part in ch_params.chunks(sorted(set(keys))):
        with decision_reads(), sequential_reads():
            rows = await client.query_all(
                _RETIRING, params={**params, "keys": part, "limit": len(part)}
            )
        now_ns = time.time_ns()
        await insert([retired_row(r, at, now_ns) for r in rows], ch=client)
        retired += len(rows)
    return retired


async def expired(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    *,
    history_days: int,
    limit: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Key -> its retired version, for `origin`'s records of `kind` retired before the
    history window, at most `limit` by key: a decision statement, which decides what is
    deleted."""
    rows = await (ch or _default_client()).query_all(
        _EXPIRED,
        params={
            "org": org,
            "ns": namespace,
            "kind": kind,
            "origin": origin,
            "history_days": history_days,
            "n": limit,
        },
        settings=decision_settings(),
    )
    return {str(r["key"]): int(r["version"]) for r in rows}


async def retired_left(
    org: str, namespace: str, kind: str, origin: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether `origin` holds any retired record of `kind`, in or past the history window:
    a decision statement, which decides that a removed catalogue is done."""
    rows = await (ch or _default_client()).query_all(
        _RETIRED_LEFT,
        params={"org": org, "ns": namespace, "kind": kind, "origin": origin},
        settings=decision_settings(),
    )
    return bool(rows)


async def delete_up_to(
    org: str,
    namespace: str,
    kind: str,
    cuts: Mapping[str, int],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Every version of each key of `cuts` up to its cut, in any state: one lightweight
    delete per form field's worth of keys."""
    client = ch or _default_client()
    for part in ch_params.chunks_multi(sorted(cuts.items()), widths=ch_params.pair_widths):
        await client.execute(
            _DELETE_UP_TO_CUTS,
            {
                "org": org,
                "ns": namespace,
                "kind": kind,
                "keys": [k for k, _ in part],
                "cuts": [v for _, v in part],
            },
        )


async def by_keys(
    org: str,
    namespaces: Sequence[str],
    kind: str,
    keys: Sequence[str],
    *,
    history_days: int,
    ch: _CHClient | None = None,
) -> list[EntityRecord]:
    """The served records of `kind` in `namespaces` whose key is one of `keys`, all of
    them: point reads on the sort key, one per chunk of keys."""
    if not namespaces or not keys:
        return []
    client = ch or _default_client()
    nss = sorted(set(namespaces))
    out: list[EntityRecord] = []
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(
            _BY_KEYS,
            params={
                "org": org,
                "nss": nss,
                "kind": kind,
                "keys": part,
                "history_days": history_days,
                "limit": len(nss) * len(part),
            },
        )
        out += (_record(r) for r in rows)
    return out


async def store_id_records(
    org: str,
    namespace: str,
    kinds: Sequence[str],
    store_ids: Sequence[str],
    *,
    origin: str,
    history_days: int,
    ch: _CHClient | None = None,
) -> dict[str, tuple[str, ...]]:
    """Store id -> the person keys of the served records of `kinds` in the namespace that
    `origin` keyed by it, the union over the kinds, sorted. An id whose records hold no
    person key is absent: a record with names only links nothing. Point reads on the sort
    key, one per chunk of keys."""
    wanted: dict[tuple[str, str], list[str]] = {}
    for kind in kinds:
        for store_id in dict.fromkeys(store_ids):
            key = record_key(kind, store_id)
            if key is not None:
                wanted.setdefault((kind, key), []).append(store_id)
    if not wanted:
        return {}
    client = ch or _default_client()
    bound = sorted({kind for kind, _ in wanted})
    params = {"org": org, "ns": namespace, "kinds": bound, "origin": origin}
    found: dict[str, set[str]] = {}
    for part in ch_params.chunks(sorted({key for _, key in wanted})):
        rows = await client.query_all(
            _BY_STORE_IDS,
            params={
                **params,
                "keys": part,
                "history_days": history_days,
                "limit": len(bound) * len(part),
            },
        )
        for r in rows:
            if r["person_keys"]:
                for store_id in wanted.get((str(r["kind"]), str(r["key"])), ()):
                    found.setdefault(store_id, set()).update(r["person_keys"])
    return {store_id: tuple(sorted(keys)) for store_id, keys in found.items()}


async def person_holders(
    org: str,
    pairs: Sequence[tuple[str, str]],
    keys: Sequence[str],
    *,
    history_days: int,
    pool: int,
    ch: _CHClient | None = None,
) -> dict[str, list[Holder]]:
    """Person key -> the served records of the `(namespace, kind)` pairs that hold it, at
    most `pool` of each; a key no record holds is absent. One statement per chunk of keys
    that fits one form field, at most PERSON_HOLDERS_AT_ONCE at once, each serving `pool`
    rows of every key it binds, so no statement is read again."""
    if not pairs or not keys:
        return {}
    client = ch or _default_client()
    params = {"org": org, "pairs": sorted(set(pairs)), "history_days": history_days, "pool": pool}

    async def statement(part: Sequence[str]) -> list[dict[str, Any]]:
        return await client.query_all(_PERSON_HOLDERS, params={**params, "keys": list(part)})

    pages = await bounded_gather(
        PERSON_HOLDERS_AT_ONCE, map(statement, ch_params.chunks(sorted(set(keys))))
    )
    found: dict[str, list[Holder]] = {}
    for r in (r for page in pages for r in page):
        kind, key = str(r["kind"]), str(r["key"])
        found.setdefault(str(r["pk"]), []).append(
            Holder(
                address=address_of(kind, key),
                namespace=str(r["namespace"]),
                kind=kind,
                origin=str(r["origin"]),
                first_seen=to_naive_utc(r["first_seen"]),
                person_keys=tuple(r["person_keys"]),
            )
        )
    return found


async def by_match_keys(
    org: str,
    namespaces: Sequence[str],
    kind: str,
    match_keys: Sequence[str],
    *,
    history_days: int,
    limit: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[EntityRecord]]:
    """(namespace, match key) for each of `namespaces` and `match_keys` -> the served
    records of `kind` in that namespace that hold that key, by key, at most `limit` of
    each; a pair no record holds is absent. Each statement binds every namespace and a
    chunk of keys."""
    if not namespaces or not match_keys:
        return {}
    client = ch or _default_client()
    out: dict[tuple[str, str], list[EntityRecord]] = {}
    for part in ch_params.chunks(sorted(set(match_keys))):
        rows = await client.query_all(
            _BY_MATCH_KEYS,
            params={
                "org": org,
                "nss": sorted(set(namespaces)),
                "kind": kind,
                "mks": part,
                "history_days": history_days,
                "limit": limit,
            },
        )
        for r in rows:
            out.setdefault((str(r["namespace"]), str(r["mk"])), []).append(_record(r))
    return out


async def changed_since(
    org: str,
    namespace: str,
    after: tuple[int, str, str],
    *,
    upto: int,
    limit: int,
    ch: _CHClient | None = None,
) -> list[EntityRecord]:
    """The namespace's records past `after`, a `(version, kind, key)` position, with a
    version of at most `upto`, by position, at most `limit`, retired ones too."""
    v, kind, key = after
    rows = await (ch or _default_client()).query_all(
        _CHANGED_SINCE,
        params={
            "org": org,
            "ns": namespace,
            "v": v,
            "kind": kind,
            "key": key,
            "upto": upto,
            "limit": limit,
        },
    )
    return [_record(r) for r in rows]


def _query_widths(query: tuple[int, list[str]]) -> tuple[int, int]:
    """What one query adds to `queries` and, at most, to their key union `qk`."""
    return ch_params.rendered_width(query), sum(map(ch_params.rendered_width, query[1]))


async def by_name_keys(
    org: str,
    namespace: str,
    kind: str,
    queries: Sequence[Sequence[str]],
    *,
    history_days: int,
    pool: int,
    ch: _CHClient | None = None,
) -> list[list[EntityRecord]]:
    """For each of `queries`, a name's blocking keys, the served records of `kind` in the
    namespace filed under one of them, the `pool` with most keys in common first and then
    by key: one statement per NAME_QUERIES_MAX queries, or fewer where their keys outgrow
    a form field, none for a query with no key. Each record is a pool record
    (`_pool_record`): its name keys, aliases and attributes are empty and its source class
    is ''."""
    client = ch or _default_client()
    out: list[list[EntityRecord]] = [[] for _ in queries]
    asked = [(i, sorted(set(q))) for i, q in enumerate(queries) if q]
    for batch in batched(asked, NAME_QUERIES_MAX):
        for part in ch_params.chunks_multi(batch, widths=_query_widths):
            rows = await client.query_all(
                _BY_NAME_KEYS,
                params={
                    "org": org,
                    "ns": namespace,
                    "kind": kind,
                    "queries": part,
                    "qk": sorted({k for _, keys in part for k in keys}),
                    "history_days": history_days,
                    "pool": pool,
                    "limit": pool * len(part),
                },
            )
            for r, record in zip(rows, _pool_records(rows), strict=True):
                out[int(r["qi"])].append(record)
    return out


async def holders_by_match_key(
    org: str,
    namespace: str,
    kind: str,
    match_keys: Sequence[str],
    *,
    history_days: int,
    pool: int,
    ch: _CHClient | None = None,
) -> dict[str, list[EntityRecord]]:
    """Match key -> the served records of `kind` in the namespace that hold it, by key, at
    most `pool` of each; a key no record holds is absent. One statement per
    HOLDER_KEYS_MAX keys, or fewer where they outgrow a form field. Each record is a pool
    record (`_pool_record`): its name keys, aliases and attributes are empty and its
    source class is ''."""
    client = ch or _default_client()
    out: dict[str, list[EntityRecord]] = {}
    for batch in batched(sorted(set(match_keys)), HOLDER_KEYS_MAX):
        for part in ch_params.chunks(batch):
            rows = await client.query_all(
                _HOLDERS_BY_MATCH_KEY,
                params={
                    "org": org,
                    "ns": namespace,
                    "kind": kind,
                    "mks": part,
                    "history_days": history_days,
                    "pool": pool,
                    "limit": pool * len(part),
                },
            )
            for r, record in zip(rows, _pool_records(rows), strict=True):
                out.setdefault(str(r["mk"]), []).append(record)
    return out


async def person_refs(
    org: str,
    contact_keys: Sequence[str],
    user_id: str | None,
    namespaces: Sequence[str] | None,
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[PersonRow]:
    """The records that held one of `contact_keys` in any version, or were written under
    `user_id`, in `namespaces` (None: every namespace of the org); past `limit` records,
    `limit + 1` of them, so the caller can tell the bound was passed. One read; none when
    there is nothing to find them by."""
    if not contact_keys and not user_id:
        return []
    params: dict[str, Any] = {
        "org": org,
        "contact_keys": sorted(set(contact_keys)),
        "limit": limit + 1,
    }
    if user_id:
        params["uid"] = user_id
    if namespaces is not None:
        params["reach"] = sorted(set(namespaces))
    rows = await (ch or _default_client()).query_all(
        person_refs_sql(user=bool(user_id), reach=namespaces is not None), params=params
    )
    return [
        PersonRow(str(r["namespace"]), str(r["kind"]), str(r["key"]), tuple(sorted(r["aliases"])))
        for r in rows
    ]


async def rows_of_refs(
    org: str,
    refs: Sequence[RecordRef],
    *,
    history_days: int | None = None,
    ch: _CHClient | None = None,
) -> list[EntityRecord]:
    """The newest version of each record `(namespace, kind, key)` of `refs`, with
    `history_days` only those a read serves (`LIVE_WINDOW`): point reads on the sort key,
    one per chunk of refs."""
    client = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    sql = _BY_REFS
    if history_days is not None:
        sql += f" AND {LIVE_WINDOW}"
        params["history_days"] = history_days
    out: list[EntityRecord] = []
    for part in ch_params.chunks(sorted(set(refs))):
        rows = await client.query_all(sql, params={**params, "refs": part})
        out += (_record(r) for r in rows)
    return out


async def refs_holding(
    org: str,
    namespaces: Sequence[str],
    kind: str,
    keys: Sequence[str],
    *,
    per_key: int,
    history_days: int,
    ch: _CHClient | None = None,
) -> set[RecordRef]:
    """The records `(namespace, kind, key)` under each of `keys` of `kind` in
    `namespaces` that a read serves (`LIVE_WINDOW`), at most `per_key` of each key. One
    read per chunk of keys; none when there is no key or namespace."""
    if not keys or not namespaces:
        return set()
    client = ch or _default_client()
    params = {
        "org": org,
        "reach": sorted(set(namespaces)),
        "kind": kind,
        "per_key": per_key,
        "history_days": history_days,
    }
    out: set[RecordRef] = set()
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(_HOLDING, params={**params, "keys": part})
        out.update((str(r["namespace"]), kind, str(r["key"])) for r in rows)
    return out
