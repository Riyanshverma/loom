"""The content directory (server/core/content_directory.py) and its shards' `placement` rows
(server/core/content_placement.py), without stores: the cache's fence, the shard choice and
the registry's refusals, the ids and writer buckets, the reader's rule on a `placement` row,
a move's or a restore's target check, the routing to a warehouse's inserting member, and
the censuses that keep the directory's tables classified and written by one module.
tests/integration/test_content_directory_pg.py runs the same rules on Postgres and
ClickHouse."""

from __future__ import annotations

import re
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from server.core import content_directory, content_placement, grant_cache, naming
from server.core.content_directory import (
    KIND,
    Entry,
    Member,
    NamespaceNotPlaced,
    Shard,
    ShardRange,
    ShardRefused,
    Warehouse,
)
from server.core.content_placement import Placed
from server.erasure.store import org_scope
from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
TABLES = (
    "loom.content_namespaces",
    "loom.content_orgs",
    "loom.content_shards",
    "loom.content_warehouses",
)


def _entry(org: str = "acme", namespace: str = "team", **kw: Any) -> Entry:
    values: dict[str, Any] = {
        "org_id": 7,
        "ns_id": 11,
        "shards": content_directory.one_entry(1, 1),
        "state": "active",
        "generation": 1,
        "writer_buckets": 1,
        **kw,
    }
    return Entry(org, namespace, **values)


# -- the cache -----------------------------------------------------------------------------


class _Directory:
    """The directory's rows and cache generations, read as `_READ_ORG` and the poll read
    them, counting the reads per org and the names each read asked for."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.generations: dict[str, int] = {}
        self.reads: list[str] = []
        self.asked: list[list[str]] = []
        self.poll_fails = False
        # Names with a registry or mirror row.
        self.created: set[tuple[str, str]] = set()

    def place(self, org: str, namespace: str, generation: int = 1) -> None:
        self.rows[(org, namespace)] = {
            "namespace": namespace,
            "ns_id": len(self.rows) + 1,
            "shard": [{"first": 0, "last": 0, "shard": 1}],
            "target": [],
            "state": "active",
            "generation": generation,
            "writer_buckets": 1,
        }

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == content_directory._READ_ORG
        org, names, kind, mirrors = args
        assert kind == KIND
        assert mirrors == [n for n in names if naming.is_mirror_name(n)]
        self.reads.append(org)
        self.asked.append(list(names))
        head = {"g": self.generations.get(org, 0), "org_id": 7}
        found = []
        for name in names:
            row = self.rows.get((org, name))
            if row is None:
                row = {"ns_id": None, "created": (org, name) in self.created}
            found.append({**head, **row, "namespace": name})
        return found

    async def current(self, kind: str, org: str = "") -> int:
        assert kind == KIND
        if self.poll_fails:
            raise OSError("postgres is gone")
        return self.generations.get(org, 0)


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Directory]:
    found = _Directory()
    monkeypatch.setattr(content_directory.pg, "fetch", found.fetch)
    monkeypatch.setattr(content_directory.pg_generations, "current", found.current)
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 5.0)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 10.0)
    grant_cache.clear()
    content_directory.clear()
    yield found
    grant_cache.clear()
    content_directory.clear()


def _age(org: str, seconds: float) -> None:
    """Make what this process read of `org` last found current `seconds` ago."""
    entry = content_directory._orgs.get(org)
    assert entry is not None
    entry.checked_at = time.monotonic() - seconds


async def test_past_the_stale_bound_with_no_notice_and_no_poll_the_directory_is_read(
    directory: _Directory,
) -> None:
    directory.place("acme", "team")
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme"]
    # No listener, and the poll fails: within the stale bound the entry still serves...
    directory.poll_fails = True
    _age("acme", 8)
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme"]
    # ...and past it, every request reads the directory.
    _age("acme", 11)
    await content_directory.resolve("acme", ["team"])
    _age("acme", 11)
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme"] * 3


async def test_a_notice_for_one_org_drops_only_that_orgs_entries(directory: _Directory) -> None:
    directory.place("acme", "team")
    directory.place("globex", "team")
    grant_cache.heard()  # the listen session answered: notices are heard
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    directory.generations["acme"] = 1
    grant_cache.generation_heard("acme", KIND, 1)
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    assert directory.reads == ["acme", "globex", "acme"]


async def test_a_process_with_no_listener_drops_an_org_at_the_poll_that_finds_it_raised(
    directory: _Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 0.0)
    directory.place("acme", "team")
    directory.place("globex", "team")
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    await content_directory.resolve("acme", ["team"])  # polled: unchanged
    assert directory.reads == ["acme", "globex"]
    directory.generations["acme"] = 1
    await content_directory.resolve("acme", ["team"])
    await content_directory.resolve("globex", ["team"])
    assert directory.reads == ["acme", "globex", "acme"]


async def test_a_moved_answer_drops_the_org_and_the_next_read_goes_to_postgres(
    directory: _Directory,
) -> None:
    directory.place("acme", "team")
    await content_directory.resolve("acme", ["team"])
    content_directory.forget("acme")
    await content_directory.resolve("acme", ["team"])
    assert directory.reads == ["acme", "acme"]


async def test_a_name_missing_from_the_cache_reads_every_name_and_keeps_the_others(
    directory: _Directory,
) -> None:
    directory.place("acme", "x")
    directory.place("acme", "z")
    await content_directory.resolve("acme", ["x", "z"])
    # y is created without moving the org's generation: the read of it keeps x and z.
    directory.place("acme", "y")
    found = await content_directory.resolve("acme", ["x", "y"])
    assert sorted(found.placed) == ["x", "y"]
    await content_directory.resolve("acme", ["x", "y", "z"])
    assert directory.asked == [["x", "z"], ["x", "y"]]


async def test_a_cached_name_whose_generation_moved_unheard_is_read_with_the_missing_one(
    directory: _Directory,
) -> None:
    """The cached entry still current by its fence, x changed by a move of the org's
    generation this process has not heard of, and y created: the read of y replaces x's row
    too, and neither name is answered as unplaced."""
    directory.place("acme", "x")
    await content_directory.resolve("acme", ["x"])
    directory.generations["acme"] = 1
    directory.rows[("acme", "x")]["state"] = "restoring"
    directory.place("acme", "y")
    directory.created |= {("acme", "x"), ("acme", "y")}
    found = await content_directory.resolve("acme", ["x", "y"])
    assert (list(found.placed), found.left_out) == (["y"], ("x",))
    assert directory.asked == [["x"], ["x", "y"]]


async def test_a_lost_notice_is_bounded_by_the_stale_bound_in_a_listening_process(
    directory: _Directory,
) -> None:
    directory.place("acme", "team")
    grant_cache.heard()  # the listen session answered: notices are heard
    await content_directory.resolve("acme", ["team"])
    # The namespace set restoring and its generation raised, the notice lost.
    directory.generations["acme"] = 1
    directory.rows[("acme", "team")]["state"] = "restoring"
    _age("acme", 8)
    grant_cache.heard()
    assert list((await content_directory.resolve("acme", ["team"])).placed) == ["team"]
    # Past the stale bound the process reads the generation itself, and the row again.
    _age("acme", 11)
    grant_cache.heard()
    found = await content_directory.resolve("acme", ["team"])
    assert (dict(found.placed), found.left_out) == ({}, ("team",))
    assert directory.reads == ["acme", "acme"]


async def test_a_name_with_no_row_is_read_each_time_so_its_creation_is_seen_at_once(
    directory: _Directory,
) -> None:
    assert dict((await content_directory.resolve("acme", ["new"])).placed) == {}
    directory.place("acme", "new")
    assert list((await content_directory.resolve("acme", ["new"])).placed) == ["new"]
    assert directory.reads == ["acme", "acme"]


async def test_resolution_reads_only_the_tokens_org(directory: _Directory) -> None:
    directory.place("globex", "team")
    found = await content_directory.resolve("acme", ["team"])
    assert dict(found.placed) == {}  # globex's namespace of the same name is not acme's


async def test_a_never_created_name_answers_empty_and_a_created_one_with_no_row_raises(
    directory: _Directory,
) -> None:
    # A name of a mirror's form is the one the read looks a mirror row up for.
    mirror = naming.new_mirror_name()
    found = await content_directory.resolve("acme", ["never", mirror])
    assert (dict(found.placed), found.left_out, found.coverage()) == ({}, (), None)
    assert directory.asked[-1] == sorted(["never", mirror])
    directory.created.add(("acme", "never"))
    with pytest.raises(NamespaceNotPlaced):
        await content_directory.resolve("acme", ["never"])


@pytest.mark.parametrize("state", ["restoring", "dropping"])
async def test_a_restoring_or_dropping_namespace_is_left_out_and_named(
    directory: _Directory, state: str
) -> None:
    directory.place("acme", "team")
    directory.place("acme", "other")
    directory.rows[("acme", "team")]["state"] = state
    found = await content_directory.resolve("acme", ["team", "other"])
    assert list(found.placed) == ["other"]
    coverage = found.coverage()
    assert coverage is not None
    assert (coverage.leg, coverage.state, coverage.reason) == (
        "knowledge",
        "partial",
        "namespace_unavailable",
    )
    assert coverage.namespaces == ["team"]


def test_the_directory_caches_are_named() -> None:
    from server.core.ttl_cache import CACHE_NAMES

    assert {"content.directory", "content.registry"} <= CACHE_NAMES


# -- ids and writer buckets ----------------------------------------------------------------


async def test_a_cell_left_at_number_0_issues_no_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two cells left at the default number would issue the same ids."""
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "cell_number", 0)
    with pytest.raises(RuntimeError, match="LOOM_CELL_NUMBER"):
        await content_directory._draw(_Conn(), "loom.content_ns_ids", 1)


def test_a_new_row_covers_every_bucket_and_a_key_finds_its_buckets_shard() -> None:
    one = _entry(shards=content_directory.one_entry(5, 16), writer_buckets=16)
    content_directory.check_ranges(one.shards, 16)
    assert {one.shard_of(k) for k in (0, 1 << 63, (1 << 64) - 1)} == {5}
    spread = _entry(shards=(ShardRange(0, 31, 5), ShardRange(32, 63, 6)), writer_buckets=64)
    content_directory.check_ranges(spread.shards, 64)
    assert spread.shard_of(0) == 5
    assert spread.shard_of((1 << 64) - 1) == 6
    assert content_directory.bucket_of(1 << 63, 64) == 32
    assert spread.shard_ids() == (5, 6)


def test_writer_buckets_take_up_to_16_on_one_shard_and_64_spread() -> None:
    with pytest.raises(ShardRefused):
        content_directory.check_ranges(content_directory.one_entry(5, 17), 17)
    with pytest.raises(ShardRefused):
        content_directory.check_ranges((ShardRange(0, 64, 5), ShardRange(65, 65, 6)), 66)
    # Entries that split the buckets on one shard count as one shard.
    with pytest.raises(ShardRefused, match="on 1 shard"):
        content_directory.check_ranges((ShardRange(0, 31, 5), ShardRange(32, 63, 5)), 64)
    content_directory.check_ranges((ShardRange(0, 7, 5), ShardRange(8, 15, 5)), 16)
    content_directory.check_ranges((ShardRange(0, 31, 5), ShardRange(32, 63, 6)), 64)
    with pytest.raises(ShardRefused, match="once, in order"):
        content_directory.check_ranges((ShardRange(0, 3, 5), ShardRange(5, 7, 6)), 8)
    with pytest.raises(ShardRefused, match="every writer bucket"):
        content_directory.check_ranges((ShardRange(0, 3, 5),), 8)


def test_a_namespaces_writer_leases_name_each_bucket() -> None:
    entry = _entry(org_id=7, ns_id=11, writer_buckets=3)
    assert entry.lease_names() == [
        "content-writer:7:11:0",
        "content-writer:7:11:1",
        "content-writer:7:11:2",
    ]


# -- the shard registry and the shard choice -----------------------------------------------


class _Conn:
    """A transaction's connection over registry rows: the statements `_pick` and
    `register_shard` send."""

    def __init__(self, shards: Sequence[Shard] = (), warehouses: Sequence[str] = ()) -> None:
        self.shards = list(shards)
        self.warehouses = set(warehouses)
        self.inserted: list[tuple[Any, ...]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "WHERE warehouse = $1" in sql:
            return [vars(s) for s in self.shards if s.warehouse == args[0]]
        assert "kind = 'pooled'" in sql
        return [
            vars(s)
            for s in self.shards
            if s.state == "active" and (s.org == args[0] or s.kind == "pooled")
        ]

    async def fetchrow(self, sql: str, shard: int) -> dict[str, Any] | None:
        return next((vars(s) for s in self.shards if s.shard == shard), None)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "FROM loom.content_warehouses" in sql:
            return args[0] in self.warehouses or None
        if "INSERT INTO loom.content_shards" in sql:
            self.inserted.append(args)
            return 100 + len(self.inserted)
        if "INSERT INTO loom.cache_generations" in sql or "cache_generations" in sql:
            return 1
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.inserted.append(args)
        return ""


def _shard(shard: int, kind: str = "pooled", org: str = "", warehouse: str = "w1") -> Shard:
    return Shard(shard, kind, org, warehouse, f"db{shard}", "active", 1 << 30)


SHARDS = (
    _shard(1),
    _shard(2),
    _shard(3, "dedicated", "acme", "w2"),
    _shard(4, "dedicated", "globex", "w3"),
)


async def test_place_takes_the_orgs_dedicated_shard_first() -> None:
    conn = _Conn(SHARDS)
    assert (await content_directory._pick(conn, "acme", None)).shard == 3
    # Never another org's dedicated shard: an org with none goes to a pooled one.
    assert (await content_directory._pick(conn, "initech", None)).shard == 1


async def test_with_no_metering_place_takes_the_first_pooled_shard() -> None:
    assert (await content_directory._pick(_Conn(SHARDS), "initech", None)).shard == 1
    with pytest.raises(ShardRefused, match="no active content shard"):
        await content_directory._pick(_Conn(), "initech", None)


async def test_place_and_a_move_refuse_another_orgs_dedicated_shard() -> None:
    with pytest.raises(ShardRefused, match="dedicated to another org"):
        await content_directory._pick(_Conn(SHARDS), "initech", 3)
    with pytest.raises(ShardRefused, match="dedicated to another org"):
        content_directory.check_shard_for(SHARDS[2], "globex")
    content_directory.check_shard_for(SHARDS[2], "acme")
    closed = Shard(5, "pooled", "", "w1", "db5", "closed", 1)
    with pytest.raises(ShardRefused, match="takes no new namespace"):
        content_directory.check_shard_for(closed, "acme")


class _RowConn(_Conn):
    """A namespace's directory row, two writer buckets on shard 1, beside the registry rows:
    what `set_state` reads before it writes. Its update is recorded, and answers no row."""

    def __init__(self, shards: Sequence[Shard]) -> None:
        super().__init__(shards)
        self.updates: list[tuple[Any, ...]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        if "FROM loom.content_shards" in sql:
            return await super().fetchrow(sql, *args)
        if "FOR UPDATE" in sql:
            return {"writer_buckets": 2}
        self.updates.append(args)
        return None


@pytest.mark.parametrize(
    ("target", "refusal"),
    [
        ((ShardRange(0, 0, 2),), "every writer bucket"),
        ((ShardRange(0, 1, 2), ShardRange(1, 1, 2)), "once, in order"),
        ((ShardRange(0, 1, 4),), "dedicated to another org"),
        ((ShardRange(0, 1, 9),), "not registered"),
        ((ShardRange(0, 1, 5),), "takes no new namespace"),
    ],
)
async def test_a_move_target_is_checked_before_it_is_written(
    target: tuple[ShardRange, ...], refusal: str
) -> None:
    closed = Shard(5, "pooled", "", "w1", "db5", "closed", 1)
    conn = _RowConn((*SHARDS, closed))
    with pytest.raises(ShardRefused, match=refusal):
        await content_directory.set_state(
            content_directory.Writing(conn), "acme", "team", "moving", target=target
        )
    assert conn.updates == []


@pytest.mark.parametrize(
    ("kind", "org", "warehouse", "database", "refusal"),
    [
        ("dedicated", "", "w2", "db9", "names its one org"),
        ("pooled", "acme", "w1", "db9", "names its one org"),
        ("pooled", "", "w9", "db9", "not registered"),
        ("dedicated", "acme", "w1", "db9", "never both"),
        ("pooled", "", "w2", "db9", "never both"),
        ("dedicated", "initech", "w2", "db9", "another org's"),
        ("pooled", "", "w1", "db1", "already holds a shard in that database"),
        ("pooled", "", "w1", "Bad-Name", "database name"),
        ("sharded", "", "w1", "db9", "one of"),
    ],
)
async def test_register_shard_refuses(
    kind: str, org: str, warehouse: str, database: str, refusal: str
) -> None:
    conn = _Conn(SHARDS, warehouses=("w1", "w2", "w3"))
    with pytest.raises(ShardRefused, match=refusal):
        await content_directory.register_shard(
            content_directory.Writing(conn), kind, org, warehouse, database, 1 << 30
        )
    assert conn.inserted == []


async def test_register_shard_writes_a_dedicated_row_with_its_org_and_a_pooled_without() -> None:
    conn = _Conn(SHARDS, warehouses=("w1", "w2"))
    w = content_directory.Writing(conn)
    assert await content_directory.register_shard(w, "dedicated", "acme", "w2", "db9", 5) == 101
    assert await content_directory.register_shard(w, "pooled", "", "w1", "db8", 5) == 102
    assert conn.inserted == [("acme", "dedicated", "w2", "db9", 5), ("", "pooled", "w1", "db8", 5)]


async def test_register_warehouse_writes_one_inserting_member_with_no_start_time() -> None:
    conn = _Conn()
    w = content_directory.Writing(conn)
    row = await content_directory.register_warehouse(w, "w1", "shard-1.internal:8443")
    assert row.members == (Member("shard-1.internal:8443", inserts=True),)
    # Per member: its name, whether it inserts, whether it is the spare and a start time of
    # its own, and no serving or standby mark.
    assert conn.inserted[0] == (
        "w1",
        [{"name": "shard-1.internal:8443", "inserts": True, "spare": False, "started_at": None}],
    )
    with pytest.raises(ShardRefused):
        await content_directory.register_warehouse(w, "w2", "no-port")


# -- routing ----------------------------------------------------------------------------


def test_every_statement_of_a_shard_goes_to_its_database_on_the_inserting_member() -> None:
    warehouse = Warehouse(
        "w1",
        (
            Member("search-1.internal:8443", inserts=False),
            Member("insert.internal:8443", inserts=True),
            Member("spare.internal:8443", inserts=False, spare=True),
        ),
    )
    a, b = _shard(1), _shard(2)
    assert content_directory.route(a, warehouse) == ("insert.internal", 8443, "db1")
    assert content_directory.route(b, warehouse) == ("insert.internal", 8443, "db2")


def test_a_warehouse_with_no_inserting_member_refuses() -> None:
    warehouse = Warehouse("w1", (Member("search-1.internal:8443", inserts=False),))
    with pytest.raises(Exception, match="no inserting member") as e:
        content_directory.route(_shard(1), warehouse)
    assert getattr(e.value, "status_code", 0) == 503


# -- the reader's rule -------------------------------------------------------------------


def _placed(entry: Entry, state: str = "active", generation: int = 1, **kw: Any) -> Placed:
    values = {"cell": 0, "org": entry.org, "namespace": entry.namespace, **kw}
    return Placed(entry.org_id, entry.ns_id, generation, state, **values)


@pytest.mark.parametrize(
    ("state", "generation", "answer"),
    [
        ("active", 2, "read"),
        ("active", 1, "read"),  # the newer generation's row is not in yet
        ("active", 3, "moved"),
        ("draining", 2, "moved"),
        ("dropped", 2, "moved"),
        ("restoring", 2, "left_out"),
        ("dropping", 2, "dropping"),
        ("dropping", 1, "dropping"),  # whatever generation the reader holds
    ],
)
def test_the_reader_judges_its_entry_against_the_placement_row(
    state: str, generation: int, answer: str
) -> None:
    entry = _entry(generation=2)
    assert content_placement.verdict(entry, _placed(entry, state, generation)) == answer


def test_a_missing_placement_row_is_empty_at_the_first_generation_and_a_bug_after() -> None:
    assert content_placement.verdict(_entry(generation=1), None) == "empty"
    with pytest.raises(NamespaceNotPlaced):
        content_placement.verdict(_entry(generation=2), None)


class _Shards:
    """The shards' `placement` rows, by (org_id, ns_id), behind `served`."""

    def __init__(self, entries: list[Entry]) -> None:
        self.entries = entries
        self.rows: dict[tuple[int, int], Placed] = {}
        self.resolves = 0

    async def resolve(self, org: str, names: Sequence[str]) -> content_directory.Resolution:
        self.resolves += 1
        return content_directory.Resolution({e.namespace: e for e in self.entries})

    async def found(self, placed: Mapping[str, Entry]) -> dict[str, Placed | None]:
        return {n: self.rows.get((e.org_id, e.ns_id)) for n, e in placed.items()}


@pytest.fixture
def shards(monkeypatch: pytest.MonkeyPatch) -> _Shards:
    found = _Shards([_entry()])
    monkeypatch.setattr(content_directory, "resolve", found.resolve)
    monkeypatch.setattr(content_placement, "_found", found.found)
    return found


async def test_a_moved_row_costs_one_directory_read_and_one_retry(
    shards: _Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = shards.entries[0]
    shards.rows[(7, 11)] = _placed(stale, generation=2)

    async def resolve(org: str, names: Sequence[str]) -> content_directory.Resolution:
        shards.resolves += 1
        if shards.resolves > 1:
            shards.entries = [_entry(generation=2)]
        return content_directory.Resolution({e.namespace: e for e in shards.entries})

    monkeypatch.setattr(content_directory, "resolve", resolve)
    served = await content_placement.served("acme", ["team"])
    assert served.placed["team"].generation == 2
    assert shards.resolves == 2


async def test_a_second_moved_is_a_503_never_an_empty_answer(shards: _Shards) -> None:
    shards.rows[(7, 11)] = _placed(shards.entries[0], "draining")
    with pytest.raises(Exception, match="moved during the read") as e:
        await content_placement.served("acme", ["team"])
    assert getattr(e.value, "status_code", 0) == 503
    assert shards.resolves == 2


async def test_a_restoring_placement_row_is_left_out_and_named(shards: _Shards) -> None:
    shards.rows[(7, 11)] = _placed(shards.entries[0], "restoring")
    served = await content_placement.served("acme", ["team"])
    assert (dict(served.placed), served.left_out) == ({}, ("team",))
    coverage = served.coverage()
    assert coverage is not None and coverage.reason == "namespace_unavailable"


async def test_a_dropping_id_is_read_again_then_answers_empty(shards: _Shards) -> None:
    shards.rows[(7, 11)] = _placed(shards.entries[0], "dropping", generation=2)
    served = await content_placement.served("acme", ["team"])
    assert (dict(served.placed), served.left_out, served.empty) == ({}, (), ("team",))
    assert shards.resolves == 2


# -- a move's or a restore's target --------------------------------------------------------


def test_the_target_check() -> None:
    entry = _entry()
    content_placement.check_target(entry, None, cell=0)
    content_placement.check_target(entry, _placed(entry), cell=0)
    # The id-only row this namespace left on moving away, naming its current cell.
    content_placement.check_target(entry, _placed(entry, "dropped", org="", namespace=""), cell=0)
    for found in (
        _placed(entry, org="globex"),
        _placed(entry, namespace="other"),
        _placed(entry, cell=4),
        _placed(entry, "dropped", org="", namespace="", cell=4),
    ):
        with pytest.raises(ShardRefused):
            content_placement.check_target(entry, found, cell=0)


# -- the censuses -------------------------------------------------------------------------


def test_the_directory_tables_hold_no_memory_content_and_say_why() -> None:
    for table in TABLES:
        assert len(PG_NO_MEMORY_CONTENT[table]) >= 20, table
    # Org deletion keeps the org-keyed ones while the org's shard rows remain.
    assert set(TABLES[:3]) <= set(org_scope.PG_ORG_KEPT)


_WRITE = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+loom\.(content_(?:namespaces|orgs|shards|"
    r"warehouses))\b",
    re.I,
)


def test_only_the_directory_module_writes_the_directory_tables() -> None:
    writers = {
        str(path.relative_to(ROOT))
        for path in (ROOT / "server").rglob("*.py")
        if _WRITE.search(path.read_text())
    }
    assert writers == {"server/core/content_directory.py"}


def test_no_server_module_applies_the_shard_schema_yet() -> None:
    """Nothing in the server imports the shard schema's runner, so no boot makes a content
    database; the switch to content shards adds its caller."""
    importers = {
        str(path.relative_to(ROOT))
        for path in (ROOT / "server").rglob("*.py")
        if re.search(r"\bimport content_migrate\b|schema\.content_migrate\b", path.read_text())
    }
    assert importers == set()
