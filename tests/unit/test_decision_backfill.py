"""The decision maker backfill (`server.memory.app.decision_backfill`): the records an older
build mined with the extractor as their decision maker, found by their maker field rows a
page at a time, rewritten under the review lease of each decision's live row with an empty
maker and no basis; and its share of the lineage pass, org after org once the fleet mark
holds. Fakes of the records store, the decisions' rows, the record rewrite, the lease and
the clock; the statements themselves run on clickhouse-local at the end. The record the
rewrite stores is `decision_people.without_extractor`'s (tests/unit/test_decision_people.py)."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import leases, org_registry
from server.core.errors import OverloadedError
from server.memory.app import decision_backfill as backfill
from server.memory.app import decision_gates, decision_review
from server.memory.app import records as record_writes
from server.memory.domain.decision_people import MINING_PROCESS
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.store import reads, records
from server.memory.store.records import KeyRecord, MakerRecord
from server.memory.store.rows import IdentityKey
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl
from tests.unit.clock_fake import ManualClock

EXTRACTOR = ("loom-decisions", "-", "-")
AGENT = ("planner", "-", "-")
T = datetime(2026, 1, 5, 9, 0)
NOW = 1_800_000_000.0


def _rid(n: int) -> str:
    return str(uuid.UUID(int=n))


def _record(maker: str = MINING_PROCESS, **over: Any) -> dict[str, Any]:
    return {
        "category": "deploy",
        "scenario": "Release train",
        "reasoning": "Fewer conflicts.",
        "outcome": "Weekly releases",
        "decision_maker": maker,
        **over,
    }


class _World:
    """Records by (namespace, record id) in ClickHouse's order, each with its key, writer,
    stored JSON and maker field row's value, and no memory id, as a decision record is
    written; the decisions' live rows by identity key, the rewrites asked, the decisions
    whose lease another review holds, and those whose lease store does not answer. As in
    ClickHouse under FINAL, a page selects only the records whose maker field row holds the
    value, and a rewrite stores its JSON and writes the field row again from it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: list[MakerRecord] = []
        self.stored: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, str] = {}  # record id -> its maker field row's value
        self.versions: dict[str, int] = {}
        self.heads: dict[IdentityKey, str] = {}  # identity key -> its live row's id
        self.id_reads: list[list[IdentityKey]] = []
        self.reads: list[tuple[str, tuple[str, str], int]] = []  # (org, after, limit)
        self.rewrites: list[tuple[str, str, dict[str, record_writes.RecordChange]]] = []
        self.busy: set[str] = set()
        self.unavailable: set[str] = set()
        self.leases: list[str] = []
        self.orgs: dict[str, list[str]] = {}  # org -> the namespaces of its pages
        self.org_reads: list[tuple[str, list[str]]] = []
        self.ready = True
        self.clock = ManualClock(t=NOW)

        async def records_with_maker(
            org: str, value: str, *, after: tuple[str, str], limit: int, ch: Any = None
        ) -> Any:
            assert value == MINING_PROCESS
            self.reads.append((org, after, limit))
            found = [
                r
                for r in self.rows
                if self._org(r) == org
                and (r.namespace, r.record_id) > after
                and self.fields[r.record_id] == value
            ][:limit]
            return [(r.namespace, r.record_id) for r in found], found

        async def key_records(org: str, ns: str, key: str, value: str, ids: Any, **kw: Any) -> Any:
            return [
                KeyRecord(
                    rid,
                    self.versions.get(rid, 1),
                    json.dumps(self.stored[rid]),
                    self.fields.get(rid) == value,
                )
                for rid in ids
                if rid in self.stored
            ]

        async def live_ids_by_identity_keys(keys: Any, *, ch: Any = None) -> Any:
            self.id_reads.append(list(keys))
            return {k: self.heads[k] for k in keys if k in self.heads}

        async def restamp_records(
            org: str, ns: str, schema: str, key: str, changes: Any, *, scrub: bool = False
        ) -> int:
            assert schema == SCHEMA_NAME and not scrub
            if changes:
                self.rewrites.append((ns, key, dict(changes)))
            for rid, change in changes.items():
                self.stored[rid] = dict(change.record_json)
                self.fields[rid] = change.record_json.get("decision_maker") or ""
                self.versions[rid] = self.versions.get(rid, 1) + 1
            return len(changes)

        @asynccontextmanager
        async def review_lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator:
            assert wait_s == 0
            if memory_id in self.busy:
                raise OverloadedError("busy", retry_after_s=1) from leases.LeaseBusy(memory_id)
            if memory_id in self.unavailable:
                down = leases.LeaseUnavailable("lease store down")
                raise OverloadedError("unavailable", retry_after_s=2) from down
            self.leases.append(memory_id)
            yield

        async def next_maker_org(value: str, *, after: str, refused: Any, ch: Any = None) -> Any:
            self.org_reads.append((after, sorted(refused)))
            return next((o for o in sorted(self.orgs) if o > after and o not in refused), None)

        async def maker_backfill_ready() -> bool:
            return self.ready

        monkeypatch.setattr(records, "records_with_maker", records_with_maker)
        monkeypatch.setattr(records, "key_records", key_records)
        monkeypatch.setattr(backfill, "live_ids_by_identity_keys", live_ids_by_identity_keys)
        monkeypatch.setattr(records, "next_maker_org", next_maker_org)
        monkeypatch.setattr(record_writes, "restamp_records", restamp_records)
        monkeypatch.setattr(decision_review, "review_lease", review_lease)
        monkeypatch.setattr(decision_gates, "maker_backfill_ready", maker_backfill_ready)
        monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org not in refused)
        monkeypatch.setattr(backfill, "time", self.clock)

    def _org(self, row: MakerRecord) -> str:
        return next(o for o, nss in self.orgs.items() if row.namespace in nss)

    def add(
        self,
        n: int,
        key: str,
        *,
        ns: str = "ns",
        writer: tuple[str, str, str] = EXTRACTOR,
        record: dict[str, Any] | None = None,
        live: bool = True,
    ) -> str:
        """A record whose maker field row names the extractor, and with `live` its
        writer's live row at the key, whose id is `mid-<key>`."""
        rid = _rid(n)
        row = MakerRecord(ns, rid, key, writer)
        self.rows.append(row)
        self.stored[rid] = record if record is not None else _record()
        self.fields[rid] = MINING_PROCESS
        self.orgs.setdefault("acme", ["ns"])
        if live:
            self.heads[(self._org(row), ns, *writer, key)] = f"mid-{key}"
        return rid


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def test_a_turn_pages_by_its_cursor_until_a_page_comes_back_short(world: _World) -> None:
    rids = [world.add(n, f"decision:k{n}") for n in range(1, 6)]
    first = await backfill.maker_backfill_turn("acme", limit=2)
    assert first == backfill.Turn(("ns", rids[1]), 2, False)
    second = await backfill.maker_backfill_turn("acme", first.after or backfill.START, limit=2)
    assert second.after == ("ns", rids[3])
    last = await backfill.maker_backfill_turn("acme", second.after or backfill.START, limit=2)
    assert last == backfill.Turn(None, 1, False)
    assert [after for _, after, _ in world.reads] == [
        backfill.START,
        ("ns", rids[1]),
        ("ns", rids[3]),
    ]
    rewritten = [rid for _, _, changes in world.rewrites for rid in changes]
    assert rewritten == rids
    for _, _, changes in world.rewrites:
        for change in changes.values():
            assert change.record_json["decision_maker"] == ""
            assert change.read_version == 1


async def test_each_key_is_rewritten_under_its_review_lease_with_the_version_read(
    world: _World,
) -> None:
    a1, a2 = world.add(1, "decision:a"), world.add(2, "decision:a")
    b = world.add(3, "decision:b")
    world.versions[a2] = 7
    await backfill.maker_backfill_turn("acme")
    # One read of the page's decisions' live rows, by the extractor's identity and key.
    assert world.id_reads == [
        [("acme", "ns", *EXTRACTOR, "decision:a"), ("acme", "ns", *EXTRACTOR, "decision:b")]
    ]
    assert world.leases == ["mid-decision:a", "mid-decision:b"]
    assert [(key, sorted(changes)) for _, key, changes in world.rewrites] == [
        ("decision:a", sorted([a1, a2])),
        ("decision:b", [b]),
    ]
    assert world.rewrites[0][2][a2].read_version == 7


async def test_another_writers_records_are_left_as_they_are(world: _World) -> None:
    mined = world.add(1, "decision:mined")
    # An agent that sent the extractor's name as its maker: not a mined record.
    world.add(2, "decision:sent", writer=AGENT)
    world.add(3, "decision:own", writer=("loom-decisions", "u1", "-"))
    turn = await backfill.maker_backfill_turn("acme")
    assert turn == backfill.Turn(None, 1, False)
    assert [list(changes) for _, _, changes in world.rewrites] == [[mined]]
    assert world.leases == ["mid-decision:mined"]
    assert world.id_reads == [[("acme", "ns", *EXTRACTOR, "decision:mined")]]


async def test_a_deleted_decisions_records_are_rewritten_with_no_lease(world: _World) -> None:
    """Fails when a decision with no live row, which no review can hold, keeps the extractor
    as its maker, or when one with a live row is rewritten without its lease."""
    gone = world.add(1, "decision:deleted", live=False)
    held = world.add(2, "decision:live")
    assert await backfill.maker_backfill_turn("acme") == backfill.Turn(None, 2, False)
    assert [list(changes) for _, _, changes in world.rewrites] == [[gone], [held]]
    assert world.leases == ["mid-decision:live"]


async def test_a_record_that_no_longer_names_the_extractor_is_not_rewritten(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = world.add(1, "decision:k")
    kept = world.add(2, "decision:k")
    select = records.records_with_maker

    async def then_emptied(*args: Any, **kwargs: Any) -> Any:
        page = await select(*args, **kwargs)
        # A writer emptied it since the page read: its JSON and its field rows.
        world.stored[gone], world.fields[gone] = _record(maker=""), ""
        return page

    monkeypatch.setattr(records, "records_with_maker", then_emptied)
    await backfill.maker_backfill_turn("acme")
    assert [list(changes) for _, _, changes in world.rewrites] == [[kept]]


async def test_a_field_row_still_naming_the_extractor_is_written_again_from_the_json(
    world: _World,
) -> None:
    """Fails when a record whose JSON a rewrite emptied, while its field rows did not land,
    is left with a field row that names the extractor, which every later page selects."""
    stored = _record(maker="", decision_maker_basis=None)
    rid = world.add(1, "decision:k", record=stored)
    assert await backfill.maker_backfill_turn("acme") == backfill.Turn(None, 1, False)
    ((_, _, changes),) = world.rewrites
    assert dict(changes[rid].record_json) == stored
    assert world.fields[rid] == ""  # the next page no longer selects it


async def test_a_held_lease_leaves_its_key_to_the_next_turn(world: _World) -> None:
    first = world.add(1, "decision:a")
    world.add(2, "decision:b")
    world.add(3, "decision:c")
    world.add(4, "decision:b")
    world.busy.add("mid-decision:b")
    turn = await backfill.maker_backfill_turn("acme", limit=4)
    # Every other key is rewritten; the cursor stops before b's first record.
    assert turn == backfill.Turn(("ns", first), 2, True)
    assert [key for _, key, _ in world.rewrites] == ["decision:a", "decision:c"]
    world.busy.clear()
    again = await backfill.maker_backfill_turn("acme", turn.after or backfill.START, limit=4)
    # c, rewritten past the cursor, is not selected again: its field row no longer holds it.
    assert [key for _, key, _ in world.rewrites[2:]] == ["decision:b"]
    assert again == backfill.Turn(None, 2, False)


async def test_a_held_first_key_keeps_the_cursor_it_was_given(world: _World) -> None:
    world.add(1, "decision:a")
    world.add(2, "decision:b")
    world.busy.add("mid-decision:a")
    assert await backfill.maker_backfill_turn("acme") == backfill.Turn(backfill.START, 1, True)


@pytest.mark.parametrize("store", ["lease", "write"])
async def test_a_store_refusing_a_key_leaves_it_and_every_key_after_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    """Fails when a turn goes on past a key a store refused for overload (the lease store,
    or the write's own store), as it does past a key another review holds."""
    first = world.add(1, "decision:a")
    world.add(2, "decision:b")
    world.add(3, "decision:c")
    if store == "lease":
        world.unavailable.add("mid-decision:b")
    else:
        rewrite = record_writes.restamp_records

        async def saturated(org: str, ns: str, schema: str, key: str, changes: Any) -> int:
            if key == "decision:b":
                raise OverloadedError("pool saturated", retry_after_s=1)
            return await rewrite(org, ns, schema, key, changes)

        monkeypatch.setattr(record_writes, "restamp_records", saturated)
    turn = await backfill.maker_backfill_turn("acme", limit=3)
    assert turn == backfill.Turn(("ns", first), 1, True)
    assert [key for _, key, _ in world.rewrites] == ["decision:a"]


async def test_a_turn_leaves_the_keys_its_time_did_not_reach(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.add(1, "decision:a")
    world.add(2, "decision:b")
    rewrite = record_writes.restamp_records

    async def slow(org: str, ns: str, schema: str, key: str, changes: Any) -> int:
        world.clock.advance(10)
        return await rewrite(org, ns, schema, key, changes)

    monkeypatch.setattr(record_writes, "restamp_records", slow)
    turn = await backfill.maker_backfill_turn("acme", stop_at=world.clock.t + 5)
    assert turn == backfill.Turn(("ns", first), 1, True)
    assert [key for _, key, _ in world.rewrites] == ["decision:a"]


async def test_a_refused_rewrite_is_passed_and_the_page_goes_on(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(1, "decision:a")
    last = world.add(2, "decision:b")
    rewrite = record_writes.restamp_records

    async def refusing(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any) -> int:
        if key == "decision:a":
            raise HTTPException(status_code=404, detail={"code": "SCHEMA_NOT_FOUND"})
        return await rewrite(org, ns, schema, key, changes, **kw)

    monkeypatch.setattr(record_writes, "restamp_records", refusing)
    assert await backfill.maker_backfill_turn("acme", limit=2) == backfill.Turn(
        ("ns", last), 1, False
    )
    assert [key for _, key, _ in world.rewrites] == ["decision:b"]


def test_the_selection_reads_the_maker_field_rows_never_the_record_json() -> None:
    window = " ".join(records._WITH_MAKER.split())
    assert "FROM loom.memory_record_fields WHERE" in window and "FINAL" not in window
    assert "field_name = 'decision_maker'" in window
    assert "value_string = {value:String}" in window
    assert window.endswith("ORDER BY namespace, record_id LIMIT {lim:UInt32}")
    keys = " ".join(records._MAKER_KEYS.split())
    # A record's key from any of its versions; its maker field row as it stands.
    assert "FROM loom.memory_records PREWHERE" in keys
    assert "FROM loom.memory_record_fields FINAL" in keys
    assert "record_json" not in window + keys
    assert "FROM loom.memory_record_fields" in records._NEXT_MAKER_ORG


def _leg(world: _World, cursor: dict[str, Any], refused: tuple[str, ...] = ()) -> Counter[str]:
    counts: Counter[str] = Counter()
    asyncio.run(backfill.maker_leg(list(refused), cursor, counts, stop_at=world.clock.t + 1))
    return counts


def test_the_leg_reads_nothing_before_the_fleet_mark(world: _World) -> None:
    world.add(1, "decision:a")
    world.ready = False
    cursor: dict[str, Any] = {}
    assert _leg(world, cursor) == Counter()
    assert cursor == {} and world.org_reads == [] and world.reads == []


def test_the_leg_walks_every_org_and_stores_when_its_round_ended(world: _World) -> None:
    world.orgs = {"acme": ["a1"], "beta": ["b1"]}
    a = world.add(1, "decision:a", ns="a1")
    b = world.add(2, "decision:b", ns="b1")
    cursor: dict[str, Any] = {"after": ["acme", "a1"]}
    counts = _leg(world, cursor)
    assert counts == Counter(makers_emptied=2)
    assert [rid for _, _, changes in world.rewrites for rid in changes] == [a, b]
    assert [after for after, _ in world.org_reads] == ["", "acme", "beta"]
    assert cursor == {"after": ["acme", "a1"], "maker": {"done_at": int(NOW)}}
    # The next round starts a day after the last one ended.
    world.clock.advance(backfill.RECHECK_S - 1)
    _leg(world, cursor)
    assert len(world.org_reads) == 3
    world.clock.advance(1)
    _leg(world, cursor)
    assert len(world.org_reads) == 6


def test_the_leg_goes_on_from_its_cursor(world: _World) -> None:
    world.orgs = {"acme": ["a1"], "beta": ["b1"]}
    world.add(1, "decision:a", ns="a1")
    second = world.add(2, "decision:b", ns="a1")
    b = world.add(3, "decision:c", ns="b1")
    cursor: dict[str, Any] = {"maker": {"org": "acme", "after": ["a1", world.rows[0].record_id]}}
    _leg(world, cursor)
    assert world.reads[0] == ("acme", ("a1", world.rows[0].record_id), backfill.MAKER_PAGE)
    assert [rid for _, _, changes in world.rewrites for rid in changes] == [second, b]
    # An org whose pages ended reads the org after it.
    cursor = {"maker": {"org": "acme"}}
    _leg(world, cursor)
    assert world.reads[-1][0] == "beta" and world.org_reads[-2][0] == "acme"


def test_a_refused_org_waits_for_a_later_round(world: _World) -> None:
    world.orgs = {"acme": ["a1"], "beta": ["b1"]}
    world.add(1, "decision:a", ns="a1")
    b = world.add(2, "decision:b", ns="b1")
    cursor: dict[str, Any] = {}
    _leg(world, cursor, refused=("acme",))
    assert world.org_reads[0] == ("", ["acme"])
    assert [rid for _, _, changes in world.rewrites for rid in changes] == [b]
    assert "done_at" in cursor["maker"]


def test_a_held_key_ends_the_share_and_keeps_the_cursor(world: _World) -> None:
    world.add(1, "decision:a")
    world.busy.add("mid-decision:a")
    cursor: dict[str, Any] = {}
    assert _leg(world, cursor) == Counter()
    assert cursor == {"maker": {"org": "acme", "after": list(backfill.START)}}
    assert len(world.reads) == 1


def test_a_failure_ends_the_share_and_keeps_the_cursor(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(1, "decision:a")

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(records, "records_with_maker", unreachable)
    cursor: dict[str, Any] = {"maker": {"org": "acme", "after": ["ns", _rid(9)]}}
    assert _leg(world, cursor) == Counter()
    assert cursor == {"maker": {"org": "acme", "after": ["ns", _rid(9)]}}


def test_a_shut_cell_gate_holds_the_cursor_on_the_org_it_reached(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a cell gate shut since the pass began makes the leg step past the orgs it
    refuses, ending a round that read none of them."""
    world.orgs = {"acme": ["a1"], "beta": ["b1"]}
    world.add(1, "decision:a", ns="b1")
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: False)
    monkeypatch.setattr(org_registry, "gate_shut", lambda: True)
    cursor: dict[str, Any] = {"maker": {"org": "acme"}}
    _leg(world, cursor)
    assert cursor == {"maker": {"org": "acme"}}
    assert world.org_reads == [("acme", [])] and world.reads == []


def test_the_share_ends_at_its_time(world: _World) -> None:
    world.add(1, "decision:a")
    cursor: dict[str, Any] = {"maker": {"org": "acme", "after": ["ns", _rid(9)]}}
    counts: Counter[str] = Counter()
    asyncio.run(backfill.maker_leg([], cursor, counts, stop_at=world.clock.t))
    assert world.reads == [] and cursor["maker"]["org"] == "acme"


def test_an_edited_cursor_goes_on_with_the_next_org(world: _World) -> None:
    world.orgs = {"acme": ["a1"], "beta": ["b1"]}
    world.add(1, "decision:a", ns="b1")
    for after in (["a1", "not-a-uuid"], "a1", ["a1"]):
        world.org_reads.clear()
        _leg(world, {"maker": {"org": "acme", "after": after}})
        assert world.org_reads[0][0] == "acme"


# ---- The statements, on clickhouse-local ----

_FIELD = {"org": "acme", "schema_name": SCHEMA_NAME, "field_type": "string"}


def _field(ch: KeptCH, rid: str, value: str, **over: Any) -> None:
    row = {
        **_FIELD,
        "namespace": "ns",
        "record_id": rid,
        "field_name": "decision_maker",
        "value_string": value,
        "created_at": T,
        **over,
    }
    asyncio.run(ch.insert("loom.memory_record_fields", [row]))


def _stored(ch: KeptCH, rid: str, key: str, *, ns: str = "ns", **over: Any) -> None:
    """A decision record, with no memory id as a decision record is written."""
    row = {
        "org": "acme",
        "namespace": ns,
        "schema_name": SCHEMA_NAME,
        "record_id": rid,
        "memory_key": key,
        "identity_agent": EXTRACTOR[0],
        "record_json": json.dumps(_record()),
        "created_at": T,
        "updated_at": T,
        **over,
    }
    asyncio.run(ch.insert("loom.memory_records", [row]))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_statements_select_the_records_still_naming_the_extractor(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("memory_record_fields"), ddl("memory_records"))
    for n in range(1, 6):
        _field(ch, _rid(n), MINING_PROCESS, version=1)
        # The fifth: an agent that sent the extractor's name as its maker.
        writer = AGENT[0] if n == 5 else EXTRACTOR[0]
        _stored(ch, _rid(n), f"decision:k{n}", version=1, identity_agent=writer)
    _field(ch, _rid(2), "", value_state="absent", version=2)  # rewritten since
    _field(ch, _rid(3), MINING_PROCESS, version=2, tombstoned_at=T)  # an erasure stamped it
    _field(ch, _rid(4), MINING_PROCESS, field_name="run_id")  # another field's value
    _field(ch, _rid(6), MINING_PROCESS, org="beta")
    _field(ch, _rid(7), "planner")
    _field(ch, _rid(8), MINING_PROCESS, namespace="ns2", version=1)
    _stored(ch, _rid(8), "decision:k8", ns="ns2", version=1)

    def page_after(after: tuple[str, str]) -> tuple[list[tuple[str, str]], list[Any]]:
        page, found = asyncio.run(
            records.records_with_maker("acme", MINING_PROCESS, after=after, limit=2, ch=ch)
        )
        return page, [(r.namespace, r.record_id, r.memory_key, r.writer) for r in found]

    # A record rewritten since, or stamped by an erasure, is never found; until a merge
    # folds its rows it may stay in a page, for the cursor.
    pages: list[tuple[str, str]] = []
    found: list[Any] = []
    page, hits = page_after(backfill.START)
    while page:
        assert len(page) <= 2 and {f[:2] for f in hits} <= set(page)
        pages += page
        found += hits
        page, hits = page_after(page[-1])
    assert found == [
        ("ns", _rid(1), "decision:k1", EXTRACTOR),
        ("ns", _rid(4), "decision:k4", EXTRACTOR),
        ("ns", _rid(5), "decision:k5", AGENT),
        ("ns2", _rid(8), "decision:k8", EXTRACTOR),
    ]
    assert (
        {f[:2] for f in found}
        <= set(pages)
        <= {("ns", _rid(n)) for n in range(1, 6)} | {("ns2", _rid(8))}
    )
    assert len(pages) == len(set(pages))  # no pair read twice
    # The rest of a namespace, then the next one.
    assert page_after(("ns", _rid(4)))[0] == [("ns", _rid(5)), ("ns2", _rid(8))]

    assert asyncio.run(records.next_maker_org(MINING_PROCESS, after="", refused=[], ch=ch)) == (
        "acme"
    )
    assert (
        asyncio.run(records.next_maker_org(MINING_PROCESS, after="acme", refused=["beta"], ch=ch))
        is None
    )

    def held(key: str, rid: str) -> list[tuple[str, int, bool]]:
        found = asyncio.run(records.key_records("acme", "ns", key, MINING_PROCESS, [rid], ch=ch))
        return [(r.record_id, r.version, r.field_holds) for r in found]

    # The field row of k2 no longer names the extractor, and k3's an erasure stamped.
    assert held("decision:k2", _rid(2)) == [(_rid(2), 1, False)]
    assert held("decision:k3", _rid(3)) == [(_rid(3), 1, False)]
    _stored(ch, _rid(1), "decision:k1", version=3, status="tombstoned", tombstoned_at=T)
    _stored(ch, _rid(4), "decision:k4", version=3, tombstoned_at=T)  # an erasure stamped it
    assert held("decision:k1", _rid(1)) == [(_rid(1), 3, True)]
    assert held("decision:k4", _rid(4)) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_live_ids_are_read_by_identity_key_alone() -> None:
    """Fails when the lease's id read answers a deleted head, an older version's id, or
    another identity's row at the key."""

    def row(key: str, mid: int, version: int, agent: str = EXTRACTOR[0], gone: bool = False) -> str:
        tomb = "toDateTime(1767225600)" if gone else "NULL"
        return f"('acme', 'ns', '{agent}', '-', '-', '{key}', '{_rid(mid)}', {tomb}, {version})"

    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, tombstoned_at, version) VALUES "
        + ", ".join(
            [
                row("decision:a", 1, 1),
                row("decision:a", 2, 2),  # a revision: the head holds the newer id
                row("decision:b", 3, 1),
                row("decision:b", 3, 2, gone=True),  # deleted
                row("decision:c", 4, 1, agent=AGENT[0]),  # another identity's row
            ]
        ),
    )
    keys = [("acme", "ns", *EXTRACTOR, k) for k in ("decision:a", "decision:b", "decision:c")]
    assert await reads.live_ids_by_identity_keys(keys, ch=ch) == {keys[0]: _rid(2)}
