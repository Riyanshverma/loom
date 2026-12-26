"""The content directory under the Postgres authority (docs/architecture/content-directory.md).

With the creation hook registered (`content_placement.place_on_creation`,
server/core/namespace_creation.py), every content namespace, mirrors included, has one row
in `loom.content_namespaces`, made in the transaction that creates it (`place`): its numeric
`ns_id`, the content shards that hold its writer buckets, its state and its generation. Its
org has one row in `loom.content_orgs`, made with its first namespace, holding the numeric
`org_id` every shard key leads with. The shard registry names each content shard's kind,
warehouse and database (`register_shard`) and each warehouse's members
(`register_warehouse`); a shard's statements go to its database on the member that takes the
inserts (`route`, `client`). This module is the only writer of those tables
(tests/unit/test_content_directory.py checks it).

Ids are unique in the fleet: the cell's number (`LOOM_CELL_NUMBER`) in the high bits and the
cell's sequence in the low 48, never reused. A row changes only with its namespace's
placement: creation, a move, a split, a change of writer buckets, a drop or a restore; never
with a write. Each change of an existing row bumps the org's `content_directory` cache
generation in its own transaction (`Writing`), announced once it commits; a creation bumps
nothing, since no process caches a name that has no row. A registry change bumps the
`content_registry` generation of org ''.

Each process caches the rows it found, per org, and the registry whole, kept as the grant
cache keeps its rows: a web process hears a generation's change on its listen session and
still reads the generation itself once `acl_watermark_max_stale_seconds` passed, since a
notice can be lost; a process with no listener, the workers child or the CLI, reads it at
most every `acl_watermark_poll_seconds`. With no good read within the stale bound, nothing
cached is served and each call reads Postgres. A failed read refuses the call (503
POSTGRES_UNAVAILABLE).

ClickHouse-only and Loom Lite never call this module: the server registers no creation hook,
so no namespace gets a row until a deployment's switch to content shards registers
`place_on_creation`, and every other caller branches on `pg.enabled()`.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from server.core import ch, grant_cache, leases, naming, pg, pg_generations
from server.core.errors import BackendUnavailableError, ErasureRunningError
from server.core.logging_config import log_value
from server.core.read_envelope import LegCoverage
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# The cache generations: an org's directory rows, and the registry (on org '').
KIND = "content_directory"
REGISTRY_KIND = "content_registry"
# The leases this module takes (the fault gate's census reads it): none. It inserts and
# deletes the released writer lease rows that a namespace's writers take.
LEASE_KINDS: tuple[str, ...] = ()

STATES = ("active", "moving", "restoring", "dropping")
# Left out of every read and named in `coverage`: rows on the shard may be masked or partly
# copied back.
LEFT_OUT_STATES = frozenset({"restoring", "dropping"})
SHARD_KINDS = ("pooled", "dedicated")

# The low bits of an id hold the cell's sequence; the cell's number sits above them.
ID_BITS = 48
_ORG_IDS = "loom.content_org_ids"
_NS_IDS = "loom.content_ns_ids"
# Writer buckets: at most 16 on one shard, at most 64 for a namespace spread over shards.
ONE_SHARD_BUCKETS = 16
SPREAD_BUCKETS = 64
WRITER_LEASE = "content-writer"
_DATABASE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


class ShardRefused(ValueError):
    """A shard a placement, a move or a restore names is not one it may use, or a
    registration the registry refuses."""


class NamespaceNotPlaced(RuntimeError):
    """A created content namespace has no directory row, or its shard no placement row past
    its first generation: only a bug causes it."""


@dataclass(frozen=True)
class ShardRange:
    """Writer buckets `first` to `last` of a namespace, held by `shard`."""

    first: int
    last: int
    shard: int


@dataclass(frozen=True)
class Entry:
    """One directory row."""

    org: str
    namespace: str
    org_id: int
    ns_id: int
    shards: tuple[ShardRange, ...]
    state: str
    generation: int
    writer_buckets: int
    target: tuple[ShardRange, ...] = ()

    def shard_of_bucket(self, bucket: int) -> int:
        for r in self.shards:
            if r.first <= bucket <= r.last:
                return r.shard
        raise NamespaceNotPlaced("a writer bucket is in no shard entry of its namespace")

    def shard_of(self, doc_key: int) -> int:
        """The shard that holds document key `doc_key` (64 bits)."""
        return self.shard_of_bucket(bucket_of(doc_key, self.writer_buckets))

    def shard_ids(self) -> tuple[int, ...]:
        return tuple(dict.fromkeys(r.shard for r in self.shards))

    def lease_names(self) -> list[str]:
        return writer_leases(self.org_id, self.ns_id, self.writer_buckets)


@dataclass(frozen=True)
class Member:
    """A warehouse's member: its endpoint (`host:port`), whether it takes the inserts,
    whether it is the spare, and the start time (epoch seconds) at which it was last found
    warm, None for none."""

    name: str
    inserts: bool
    spare: bool = False
    started_at: float | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "inserts": self.inserts,
            "spare": self.spare,
            "started_at": self.started_at,
        }


@dataclass(frozen=True)
class Warehouse:
    name: str
    members: tuple[Member, ...]

    def inserting(self) -> Member:
        """The member that takes every insert, merge and statement of its shards."""
        for member in self.members:
            if member.inserts:
                return member
        raise BackendUnavailableError("a content warehouse has no inserting member; retry")


@dataclass(frozen=True)
class Shard:
    shard: int
    kind: str
    org: str  # '' for a pooled shard
    warehouse: str
    database: str
    state: str
    target_bytes: int


def left_out_coverage(names: Sequence[str], leg: str = "knowledge") -> LegCoverage | None:
    """The read's coverage entry for the namespaces `names` left out, or None for none.
    Their names only: the caller reads each of them (`resolve`)."""
    if not names:
        return None
    return LegCoverage(
        leg=leg, state="partial", reason="namespace_unavailable", namespaces=list(names)
    )


@dataclass(frozen=True)
class Resolution:
    """What `resolve` found: the readable namespaces' rows by name, and the namespaces left
    out of the read, by name."""

    placed: Mapping[str, Entry]
    left_out: tuple[str, ...] = ()

    def coverage(self, leg: str = "knowledge") -> LegCoverage | None:
        return left_out_coverage(self.left_out, leg)


def bucket_of(doc_key: int, writer_buckets: int) -> int:
    """The writer bucket of a 64-bit document key: buckets are equal ranges of the key, so
    doubling the count splits each range in two."""
    return (doc_key % (1 << 64)) * writer_buckets >> 64


def writer_leases(org_id: int, ns_id: int, writer_buckets: int) -> list[str]:
    return [f"{WRITER_LEASE}:{org_id}:{ns_id}:{b}" for b in range(writer_buckets)]


def one_entry(shard: int, writer_buckets: int) -> tuple[ShardRange, ...]:
    return (ShardRange(0, writer_buckets - 1, shard),)


def check_ranges(ranges: Sequence[ShardRange], writer_buckets: int) -> None:
    """Refuse a shard list that does not cover buckets 0 to `writer_buckets - 1` once, in
    order, or a bucket count past its bound (16 on one shard, 64 spread)."""
    shards = len({r.shard for r in ranges})
    bound = ONE_SHARD_BUCKETS if shards == 1 else SPREAD_BUCKETS
    if not 1 <= writer_buckets <= bound:
        raise ShardRefused(f"a namespace on {shards} shard(s) takes 1 to {bound} buckets")
    following = 0
    for r in ranges:
        if r.first != following or r.last < r.first:
            raise ShardRefused("the shard entries must cover the writer buckets once, in order")
        following = r.last + 1
    if following != writer_buckets:
        raise ShardRefused("the shard entries must cover every writer bucket")


def _ranges_json(ranges: Iterable[ShardRange]) -> list[dict[str, int]]:
    return [{"first": r.first, "last": r.last, "shard": r.shard} for r in ranges]


def _ranges(value: Any) -> tuple[ShardRange, ...]:
    return tuple(ShardRange(int(r["first"]), int(r["last"]), int(r["shard"])) for r in value)


# -- routing to a shard -------------------------------------------------------------------


def statement_settings() -> dict[str, Any]:
    """What every content-shard statement here and in `content_placement` sends: the
    condition cache off and sequential consistency, since what it reads decides what a read
    may serve."""
    return {**ch.decision_settings(), "select_sequential_consistency": 1}


def _endpoint(name: str) -> tuple[str, int] | None:
    host, sep, port = name.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return host, int(port)


def route(shard: Shard, warehouse: Warehouse) -> tuple[str, int, str]:
    """Where a shard's statements and inserts go: its database on its warehouse's inserting
    member, as (host, port, database)."""
    found = _endpoint(warehouse.inserting().name)
    if found is None:
        raise BackendUnavailableError("a content warehouse member has no host:port endpoint")
    host, port = found
    return host, port, shard.database


async def client(shard_id: int) -> ch.ContentShardClient:
    """The connected client of shard `shard_id`."""
    shard = await get_shard(shard_id)
    warehouse = await get_warehouse(shard.warehouse)
    return await ch.content_shard_client(*route(shard, warehouse))


# Any `placement` row, whatever its state or org, of ids a placement would issue: a rewound
# sequence draws ids a shard already holds, `dropped` ones included.
_HELD = (
    "SELECT count() AS n FROM placement "
    "WHERE ns_id IN {ns_ids:Array(UInt64)} OR org_id = {org_id:UInt64}"
)


async def held(c: Any, org_id: int, ns_ids: Sequence[int]) -> bool:
    """Whether the shard behind client `c` holds a `placement` row of any of `ns_ids`, or of
    `org_id` (0 for none)."""
    found = await c.query_all(
        _HELD, {"org_id": org_id, "ns_ids": list(ns_ids)}, settings=statement_settings()
    )
    return bool(found and int(found[0]["n"]))


# -- writes -------------------------------------------------------------------------------


@dataclass
class Writing:
    """One transaction's directory writes: its connection, and the notices to send once it
    commits."""

    conn: Any
    notices: list[str] = field(default_factory=list)

    async def bump(self, org: str, kind: str = KIND) -> None:
        self.notices += await pg_generations.bump(self.conn, org, [kind])


@asynccontextmanager
async def writing() -> AsyncIterator[Writing]:
    """A Postgres transaction for directory writes, whose notices go out once it commits."""
    async with pg.transaction() as conn:
        w = Writing(conn)
        yield w
    await pg_generations.notify(w.notices)


async def register_warehouse(w: Writing, name: str, member: str) -> Warehouse:
    """Register warehouse `name` with its one member, `member` (its endpoint, `host:port`),
    which takes the inserts."""
    if not name or not _endpoint(member):
        raise ShardRefused("a warehouse needs a name and a member endpoint host:port")
    row = Warehouse(name, (Member(member, inserts=True),))
    await w.conn.execute(
        "INSERT INTO loom.content_warehouses (warehouse, services) VALUES ($1, $2)",
        name,
        [m.as_json() for m in row.members],
    )
    await w.bump("", REGISTRY_KIND)
    return row


async def register_shard(
    w: Writing, kind: str, org: str, warehouse: str, database: str, target_bytes: int
) -> int:
    """Register a content shard, database `database` of registered warehouse `warehouse`:
    `pooled` with no org, or `dedicated` to its one `org`. A warehouse holds pooled shards or
    one org's dedicated shards, never both, and each of its shards has a database of its own.
    The new shard's id."""
    if kind not in SHARD_KINDS:
        raise ShardRefused(f"a shard is one of {', '.join(SHARD_KINDS)}")
    if (kind == "dedicated") != bool(org):
        raise ShardRefused("a dedicated shard names its one org, and a pooled one names none")
    if not _DATABASE.match(database) or target_bytes <= 0:
        raise ShardRefused("a shard needs a database name of a-z, 0-9, '_' and a target size")
    registered = await w.conn.fetchval(
        "SELECT true FROM loom.content_warehouses WHERE warehouse = $1 FOR UPDATE", warehouse
    )
    if not registered:
        raise ShardRefused("the warehouse is not registered")
    for other in await w.conn.fetch(
        "SELECT kind, org, database FROM loom.content_shards WHERE warehouse = $1", warehouse
    ):
        if other["database"] == database:
            raise ShardRefused("the warehouse already holds a shard in that database")
        if other["kind"] != kind:
            raise ShardRefused("a warehouse holds pooled or dedicated shards, never both")
        if kind == "dedicated" and other["org"] != org:
            raise ShardRefused("the warehouse holds another org's dedicated shards")
    shard_id = await w.conn.fetchval(
        "INSERT INTO loom.content_shards (org, shard, kind, warehouse, database, target_bytes) "
        "VALUES ($1, nextval('loom.content_shard_ids'), $2, $3, $4, $5) RETURNING shard",
        org,
        kind,
        warehouse,
        database,
        target_bytes,
    )
    await w.bump("", REGISTRY_KIND)
    return int(shard_id)


_SHARD_COLUMNS = "shard, kind, org, warehouse, database, state, target_bytes"


def _shard(row: Mapping[str, Any]) -> Shard:
    return Shard(
        int(row["shard"]),
        str(row["kind"]),
        str(row["org"]),
        str(row["warehouse"]),
        str(row["database"]),
        str(row["state"]),
        int(row["target_bytes"]),
    )


async def _registered_shard(conn: Any, shard_id: int) -> Shard:
    row = await conn.fetchrow(
        f"SELECT {_SHARD_COLUMNS} FROM loom.content_shards WHERE shard = $1", shard_id
    )
    if row is None:
        raise ShardRefused("the shard is not registered")
    return _shard(row)


def check_shard_for(shard: Shard, org: str) -> None:
    """Refuse `shard` as a placement or a move target for a namespace of `org`: another
    org's dedicated shard, or one that takes no new namespace."""
    if shard.kind == "dedicated" and shard.org != org:
        raise ShardRefused("the shard is dedicated to another org")
    if shard.state != "active":
        raise ShardRefused("the shard takes no new namespace")


async def _pick(conn: Any, org: str, named: int | None) -> Shard:
    """The shard a new namespace of `org` goes to: `named` when given, else the org's first
    dedicated shard, else the first pooled one. Never another org's dedicated shard. The
    choice by free capacity needs the shards' metering rows, which no shard has yet, and
    with none the design takes the first."""
    if named is not None:
        shard = await _registered_shard(conn, named)
        check_shard_for(shard, org)
        return shard
    rows = await conn.fetch(
        f"SELECT {_SHARD_COLUMNS} FROM loom.content_shards "
        "WHERE state = 'active' AND (org = $1 OR kind = 'pooled') ORDER BY shard",
        org,
    )
    shards = [_shard(r) for r in rows]
    candidates = [s for s in shards if s.kind == "dedicated"] or shards
    if not candidates:
        raise ShardRefused("no active content shard is registered")
    return candidates[0]


async def _draw(conn: Any, sequence: str, count: int) -> list[int]:
    """`count` fresh ids from `sequence`, each with this cell's number above the sequence's
    value. A cell behind a router (LOOM_CELL) issues none with number 0: two cells left at 0
    would issue the same ids."""
    if settings.cell and not settings.cell_number:
        raise RuntimeError(
            "LOOM_CELL is set and LOOM_CELL_NUMBER is not: a cell issues content ids only "
            "under its own number, unique among the fleet's cells"
        )
    drawn = await conn.fetchval(
        f"SELECT array_agg(($1::bigint << {ID_BITS}) | nextval('{sequence}')) "
        "FROM generate_series(1, $2)",
        settings.cell_number,
        count,
    )
    return [int(i) for i in drawn]


async def _org_id(conn: Any, org: str) -> tuple[int, bool]:
    """`org`'s numeric id, drawn for an org with none; and whether it was drawn now."""
    found = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    if found is not None:
        return int(found), False
    [drawn] = await _draw(conn, _ORG_IDS, 1)
    inserted = await conn.fetchval(
        "INSERT INTO loom.content_orgs (org, org_id) VALUES ($1, $2) "
        "ON CONFLICT (org) DO NOTHING RETURNING org_id",
        org,
        drawn,
    )
    if inserted is not None:
        return drawn, True
    # Another transaction drew it first and has committed: its row stands.
    return int(
        await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    ), False


async def _refuse_held(conn: Any, shard: Shard, org_id: int, ns_ids: Sequence[int]) -> None:
    """Refuse ids `shard`'s `placement` already holds, which a rewound sequence would issue
    again. The warehouse's row is read in the caller's transaction `conn`."""
    row = await conn.fetchrow(
        "SELECT warehouse, services FROM loom.content_warehouses WHERE warehouse = $1",
        shard.warehouse,
    )
    if row is None:
        raise NamespaceNotPlaced("a content shard names a warehouse not registered")
    c = await ch.content_shard_client(*route(shard, _warehouse(row)))
    if await held(c, org_id, ns_ids):
        raise ShardRefused("the shard already holds an id this cell issued again")


_INSERT_ROW = (
    "INSERT INTO loom.content_namespaces (org, namespace, ns_id, shard, writer_buckets) "
    "VALUES ($1, $2, $3, $4, 1) ON CONFLICT (org, namespace) DO NOTHING RETURNING ns_id"
)


async def place(
    conn: Any, org: str, namespaces: Sequence[str], *, shard: int | None = None
) -> list[Entry]:
    """Make the directory row of each of `namespaces` of `org` that has none, in the
    transaction `conn` that creates them: a fresh `ns_id` (and `org_id` for an org with
    none), on `shard` or the shard `_pick` chooses, one writer bucket, and each bucket's
    lease row, released. The rows made; their `placement` rows go in once the transaction
    commits (`content_placement.insert_placement`).

    It refuses ids the chosen shard's `placement` already holds, which a rewound sequence
    would issue again. That check reads the shard inside the creating transaction, so while
    the shard does not answer a creation answers 503 and writes nothing."""
    names = sorted(set(namespaces))
    have = {
        str(r["namespace"])
        for r in await conn.fetch(
            "SELECT namespace FROM loom.content_namespaces "
            "WHERE org = $1 AND namespace = ANY($2::text[])",
            org,
            names,
        )
    }
    new = [n for n in names if n not in have]
    if not new:
        return []
    org_id, drawn = await _org_id(conn, org)
    target = await _pick(conn, org, shard)
    ns_ids = await _draw(conn, _NS_IDS, len(new))
    await _refuse_held(conn, target, org_id if drawn else 0, ns_ids)
    ranges = one_entry(target.shard, 1)
    made: list[Entry] = []
    for namespace, ns_id in zip(new, ns_ids, strict=True):
        if await conn.fetchval(_INSERT_ROW, org, namespace, ns_id, _ranges_json(ranges)):
            made.append(Entry(org, namespace, org_id, ns_id, ranges, "active", 1, 1))
    if made:
        await leases.insert_released(conn, [n for e in made for n in e.lease_names()])
    return made


_ENTRY_COLUMNS = "namespace, ns_id, shard, target, state, generation, writer_buckets"


async def _row_for_update(conn: Any, org: str, namespace: str) -> Mapping[str, Any]:
    row: Mapping[str, Any] | None = await conn.fetchrow(
        f"SELECT {_ENTRY_COLUMNS} FROM loom.content_namespaces "
        "WHERE org = $1 AND namespace = $2 FOR UPDATE",
        org,
        namespace,
    )
    if row is None:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    return row


async def set_state(
    w: Writing,
    org: str,
    namespace: str,
    state: str,
    *,
    target: Sequence[ShardRange] = (),
) -> Entry:
    """Set a namespace's state: `moving` with its move's `target` entries, or `active`,
    `restoring` or `dropping`, which clear them. A target covers the namespace's writer
    buckets within their bound, on shards that may take it (`check_shard_for`). The row as
    written."""
    if state not in STATES or (state == "moving") != bool(target):
        raise ShardRefused("a moving row names its target entries, and no other row does")
    row = await _row_for_update(w.conn, org, namespace)
    if target:
        check_ranges(target, int(row["writer_buckets"]))
        for shard_id in dict.fromkeys(r.shard for r in target):
            check_shard_for(await _registered_shard(w.conn, shard_id), org)
    row = await w.conn.fetchrow(
        f"UPDATE loom.content_namespaces SET state = $3, target = $4, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        org,
        namespace,
        state,
        _ranges_json(target),
    )
    await w.bump(org)
    return await _entry_of(w.conn, org, row)


async def renumber(w: Writing, org: str, namespace: str) -> tuple[Entry, Entry]:
    """A namespace erasure's Postgres step: the namespace takes a fresh `ns_id`, `active`,
    at its first generation, on the shards it had, with its buckets' lease rows released, so
    it is writable and empty at once. The fresh id is refused where a shard's `placement`
    already holds it, as `place` refuses one. The old row and the new one; the old id's
    lease rows stay until its rows on the shards are gone (`forget_leases`)."""
    old = await _entry_of(w.conn, org, await _row_for_update(w.conn, org, namespace))
    [ns_id] = await _draw(w.conn, _NS_IDS, 1)
    for shard_id in old.shard_ids():
        await _refuse_held(w.conn, await _registered_shard(w.conn, shard_id), 0, [ns_id])
    fresh = await w.conn.fetchrow(
        "UPDATE loom.content_namespaces SET ns_id = $3, state = 'active', target = '[]', "
        "generation = 1, version = version + 1 "
        f"WHERE org = $1 AND namespace = $2 RETURNING {_ENTRY_COLUMNS}",
        org,
        namespace,
        ns_id,
    )
    new = await _entry_of(w.conn, org, fresh)
    await leases.insert_released(w.conn, new.lease_names())
    await w.bump(org)
    return old, new


async def forget_leases(w: Writing, org_id: int, ns_id: int) -> None:
    """Delete every writer lease row of an `ns_id` whose rows on the shards are gone."""
    await leases.delete_rows(w.conn, f"{WRITER_LEASE}:{org_id}:{ns_id}:")


# -- reads --------------------------------------------------------------------------------

# One snapshot: the org's cache generation and id beside each name of `$2`, with its row
# when it has one and, when it has none, whether it was created (a registry or mirror row).
# `loom.knowledge_mirrors` has no index by mirror name, so only a name of a mirror's form
# (`$4`) looks one up: every mirror is named so (`naming.new_mirror_name`).
_READ_ORG = (
    "SELECT (SELECT generation FROM loom.cache_generations WHERE org = $1 AND kind = $3) AS g, "
    "(SELECT org_id FROM loom.content_orgs WHERE org = $1) AS org_id, "
    "w.name AS namespace, n.ns_id, n.shard, n.target, n.state, n.generation, "
    "n.writer_buckets, CASE WHEN n.ns_id IS NULL THEN "
    "EXISTS (SELECT 1 FROM loom.namespaces WHERE org = $1 AND namespace = w.name) "
    "OR EXISTS (SELECT 1 FROM loom.knowledge_mirrors "
    "WHERE org = $1 AND mirror = w.name AND w.name = ANY($4::text[])) "
    "END AS created "
    "FROM unnest($2::text[]) AS w(name) "
    "LEFT JOIN loom.content_namespaces AS n ON n.org = $1 AND n.namespace = w.name"
)


def _entry(org: str, org_id: int, row: Mapping[str, Any]) -> Entry:
    return Entry(
        org,
        str(row["namespace"]),
        org_id,
        int(row["ns_id"]),
        _ranges(row["shard"]),
        str(row["state"]),
        int(row["generation"]),
        int(row["writer_buckets"]),
        _ranges(row["target"]),
    )


async def _entry_of(conn: Any, org: str, row: Mapping[str, Any]) -> Entry:
    org_id = await conn.fetchval("SELECT org_id FROM loom.content_orgs WHERE org = $1", org)
    return _entry(org, int(org_id), row)


@dataclass
class _Org:
    """What this process found of an org: the cache generation the read began at, when that
    generation was last found current, and the rows it found."""

    generation: int
    checked_at: float
    org_id: int | None
    rows: dict[str, Entry]


# An org's entry holds only the namespaces found, so its size follows use. The rows hold no
# content: names and ids. A change is a generation's move, which `current` checks at least
# every `acl_watermark_max_stale_seconds`, so nothing expires.
_orgs: TtlCache[str, _Org] = TtlCache(math.inf, name="content.directory", maxsize=4096)


async def _read_org(org: str, names: Sequence[str]) -> tuple[_Org, list[str]]:
    """The rows `names` of `org` have, at the org's cache generation, and the names that
    were created yet have no row (only a bug leaves one)."""
    mirrors = [n for n in names if naming.is_mirror_name(n)]
    rows = await pg.fetch(_READ_ORG, org, list(names), KIND, mirrors)
    first = rows[0]
    org_id = None if first["org_id"] is None else int(first["org_id"])
    entries: dict[str, Entry] = {}
    unplaced: list[str] = []
    for r in rows:
        if r["ns_id"] is not None and org_id is not None:
            entries[str(r["namespace"])] = _entry(org, org_id, r)
        elif r["created"]:
            unplaced.append(str(r["namespace"]))
    return _Org(int(first["g"] or 0), time.monotonic(), org_id, entries), unplaced


async def current(org: str, kind: str, generation: int, checked_at: float) -> float | None:
    """Whether what was read of (`org`, `kind`) at `generation`, last found current at
    `checked_at`, may still be served: the time it was last found current, or None.

    A process whose listener was heard within the stale bound drops it on a notice of a
    newer generation, and reads the generation itself once `acl_watermark_max_stale_seconds`
    passed, since a notice can be lost (it is sent best effort, and never by a process that
    dies at its commit). Any other process reads it once `acl_watermark_poll_seconds`
    passed. Nothing is served past the stale bound without a good read."""
    now = time.monotonic()
    listening = grant_cache.fresh()
    if listening and grant_cache.seen_generation(org, kind) > generation:
        return None
    stale_after = settings.acl_watermark_max_stale_seconds
    if now - checked_at < (stale_after if listening else settings.acl_watermark_poll_seconds):
        return checked_at
    try:
        found = await pg_generations.current(kind, org)
    except Exception as e:  # noqa: BLE001 — a failed read keeps the entry until the stale bound
        log.warning("content directory: cannot read a cache generation: %s", log_value(e))
        return checked_at if now - checked_at < stale_after else None
    return now if found == generation else None


async def _entries(org: str, names: Sequence[str]) -> tuple[_Org, list[str]]:
    """The org's entry holding a row for each of `names` that has one, and the names that
    were created yet have no row."""
    cached = _orgs.get(org)
    if cached is not None:
        checked = await current(org, KIND, cached.generation, cached.checked_at)
        if checked is None:
            cached = None
        else:
            cached.checked_at = checked
    if cached is not None and all(n in cached.rows for n in names):
        return cached, []
    started = _orgs.generation
    # Every name, not only the missing ones: when the org's generation moved since the
    # cached read, this read replaces those rows too.
    read, unplaced = await _read_org(org, names)
    if cached is not None and read.generation == cached.generation:
        read.rows = {**cached.rows, **read.rows}
    _orgs.put(org, read, generation=started)
    return read, unplaced


def forget(org: str) -> None:
    """Drop what this process read of `org` (a `moved` answer)."""
    _orgs.pop(org)


def clear() -> None:
    _orgs.clear()
    _registry.clear()


async def resolve(org: str, namespaces: Sequence[str]) -> Resolution:
    """The directory rows of `namespaces` of `org`, the token's org, each a namespace the
    caller reads. A `restoring` or `dropping` namespace is left out and named; a name never
    created has no row and is left out unnamed, as an empty namespace answers. A created
    namespace with no row raises NamespaceNotPlaced. A name with no row is read from
    Postgres each time, so a creation needs no notice."""
    names = sorted(set(namespaces))
    if not names:
        return Resolution({})
    entry, unplaced = await _entries(org, names)
    if unplaced:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    placed: dict[str, Entry] = {}
    left_out: list[str] = []
    for name in names:
        row = entry.rows.get(name)
        if row is None:
            continue
        if row.state in LEFT_OUT_STATES:
            left_out.append(name)
        else:
            placed[name] = row
    return Resolution(placed, tuple(left_out))


async def read_for_write(org: str, namespace: str) -> Entry:
    """A writer's read of its namespace's row, from Postgres and not the cache, at a lease
    take and at a `moved` answer: a `dropping` namespace refuses with ERASURE_RUNNING (409)
    until its erasure is acknowledged, a `restoring` one with 503 until its restore ends."""
    read, _ = await _read_org(org, [namespace])
    row = read.rows.get(namespace)
    if row is None:
        raise NamespaceNotPlaced("a content namespace has no directory row")
    if row.state == "dropping":
        raise ErasureRunningError(
            "an erasure of this namespace is running: retry once it finishes (erasure.status)"
        )
    if row.state == "restoring":
        raise BackendUnavailableError(
            "this namespace is being restored: retry once the restore ends",
            reason="namespace_restoring",
            retry_after_s=30,
        )
    return row


# -- the shard registry, cached whole -----------------------------------------------------


@dataclass
class _Registry:
    generation: int
    checked_at: float
    shards: dict[int, Shard]
    warehouses: dict[str, Warehouse]


_registry: TtlCache[str, _Registry] = TtlCache(math.inf, name="content.registry", maxsize=1)

_READ_REGISTRY = (
    "SELECT (SELECT generation FROM loom.cache_generations WHERE org = '' AND kind = $1) AS g, "
    "(SELECT coalesce(json_agg(s), '[]') FROM "
    f"(SELECT {_SHARD_COLUMNS} FROM loom.content_shards) AS s) AS shards, "
    "(SELECT coalesce(json_agg(w), '[]') FROM "
    "(SELECT warehouse, services FROM loom.content_warehouses) AS w) AS warehouses"
)


def _warehouse(row: Mapping[str, Any]) -> Warehouse:
    members = tuple(
        Member(
            str(m["name"]),
            bool(m["inserts"]),
            bool(m.get("spare", False)),
            None if m.get("started_at") is None else float(m["started_at"]),
        )
        for m in row["services"]
    )
    return Warehouse(str(row["warehouse"]), members)


async def registry() -> _Registry:
    """Every shard and warehouse row, as this process last read them while still current."""
    cached = _registry.get("")
    if cached is not None:
        checked = await current("", REGISTRY_KIND, cached.generation, cached.checked_at)
        if checked is not None:
            cached.checked_at = checked
            return cached
    started = _registry.generation
    row = await pg.fetchrow(_READ_REGISTRY, REGISTRY_KIND)
    read = _Registry(
        int(row["g"] or 0),
        time.monotonic(),
        {s.shard: s for s in map(_shard, row["shards"])},
        {w.name: w for w in map(_warehouse, row["warehouses"])},
    )
    _registry.put("", read, generation=started)
    return read


async def _registered[T](find: Callable[[_Registry], T | None], missing: str) -> T:
    """What `find` finds in the registry; a miss reads it again once, since a row
    registered since this process's read may not have been heard of yet."""
    found = find(await registry())
    if found is None:
        _registry.clear()
        found = find(await registry())
    if found is None:
        raise NamespaceNotPlaced(missing)
    return found


async def get_shard(shard_id: int) -> Shard:
    return await _registered(
        lambda r: r.shards.get(shard_id), "a directory row names a content shard not registered"
    )


async def get_warehouse(name: str) -> Warehouse:
    return await _registered(
        lambda r: r.warehouses.get(name), "a content shard names a warehouse not registered"
    )
