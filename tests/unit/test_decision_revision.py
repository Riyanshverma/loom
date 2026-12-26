"""The key's revision a decision version is stamped with: read inside the write's own
consistency (`ch.sequential_reads_active`) by `decision_current.retire_versions` and by a
history version's write, which keeps the ordinal where it is."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.ch import sequential_reads_active
from server.core.errors import PreconditionFailedError
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision, decision_current
from server.memory.app import records as records_app
from server.memory.domain.decision_people import People, PersonRef, people_tags, read_people
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import WriterRecord, records
from server.memory.store.records import KindRecord, RecordHistory

T0 = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
KEY = "decision:design_joins_hash_join_memory"
ME = (EXTRACTOR_AGENT, "-", "-")
MID = "00000000-0000-0000-0000-0000000000a1"
# The row move itself, which `_Reads` stands in for.
_MOVE_ROW = decision_current._move_row


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _held(rid: str, said: float, status: str = "superseded", to: float | None = None) -> KindRecord:
    return KindRecord(
        KEY,
        ME,
        rid,
        json.dumps({"outcome": rid, "category": "design:joins", "scenario": "Hash join memory"}),
        _at(said),
        status,
        _at(said),
        None if to is None else _at(to),
        100 + int(said),
    )


class _Reads:
    def __init__(self, mp: pytest.MonkeyPatch, held: list[KindRecord], ordinal: int) -> None:
        self.ordinal_scopes: list[bool] = []
        self.restamps: list[dict[str, Any]] = []
        self.closed: list[Any] = []
        # The (event type, subject) of each audit row, and each row move asked for.
        self.audits: list[tuple[str, Any]] = []
        self.moves: list[str] = []
        # Whether every record moved since its read: a restamp then lands none.
        self.moved = False
        # Words the blacklist refuses in a record's fields.
        self.blacklisted: set[str] = set()

        async def history(org: str, ns: str, schema: str, writers: Any, **kw: Any) -> Any:
            return list(held)

        async def ordinal_of(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            self.ordinal_scopes.append(sequential_reads_active())
            return {KEY: RecordHistory(ordinal, "{}", T0, "-", "-", 1)}

        async def restamp(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any) -> int:
            self.restamps.append(dict(changes))
            return 0 if self.moved else len(changes)

        async def closed(inp: Any) -> str:
            self.closed.append(inp)
            return "rid-closed"

        async def nothing(*a: Any, **kw: Any) -> None:
            return None

        async def unmoved(
            org: str, ns: str, key: str, current: Any, record: Any, before: Any
        ) -> bool:
            self.moves.append(current.record_id)
            return False

        async def emit(event_type: str, *, subject: Any = None, **kw: Any) -> str:
            self.audits.append((event_type, subject))
            return "h"

        async def no_policy(org: str) -> dict[Any, int]:
            return {}

        async def enforce(*, org: str, namespace: str, value: str, policy: Any = None) -> None:
            if any(word in value for word in self.blacklisted):
                raise HTTPException(status_code=422, detail={"code": "BLACKLISTED"})

        from server.memory.app import blacklist_guard
        from server.observability import audit

        mp.setattr(records, "kind_record_history", history)
        mp.setattr(records, "held_decision_record_history", ordinal_of)
        mp.setattr(decision_current, "restamp_records", restamp)
        mp.setattr(decision_current, "_move_row", unmoved)
        mp.setattr(audit, "emit", emit)
        mp.setattr(records_app, "restamp_records", restamp)
        mp.setattr(records_app, "write_closed_record", closed)
        mp.setattr(decision, "ensure_kind_schema", nothing)
        mp.setattr(blacklist_guard, "capture_policy", no_policy)
        mp.setattr(blacklist_guard, "enforce_on_insert", enforce)


async def test_a_settle_reads_the_ordinal_inside_the_scope_and_stamps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"]) == "v1"
    assert reads.ordinal_scopes == [True]
    (changes,) = reads.restamps
    assert changes["v1"].record_json["revision"] == 3 and changes["v1"].status == "active"
    assert changes["v2"].status == "tombstoned"
    ((event, subject),) = reads.audits
    assert event == decision_current.VERSION_AUDIT
    assert subject == {
        "memory_key": KEY,
        "action": "settled",
        "record_id": "v1",
        "retired_record_ids": ["v2"],
        "row_moved": False,
    }


async def test_a_settle_that_changes_nothing_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert await decision_current.retire_versions("o", "ns", KEY, []) == "v2"
    assert reads.restamps == [] and reads.ordinal_scopes == [True] and reads.audits == []
    assert reads.moves == ["v2"]


async def test_a_settle_under_a_row_a_person_stands_behind_leaves_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a settle told the row keeps its text (`move_row` False) writes the
    current version's text over it."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"], move_row=False) == "v1"
    assert reads.moves == [] and len(reads.restamps) == 1


def _unsaid(r: KindRecord) -> KindRecord:
    """`r` as a version mined before versions were kept stores it: no said time."""
    return r._replace(valid_at=None)


async def test_a_version_with_no_said_time_takes_the_one_its_author_edge_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_unsaid(_held("v1", 9, "active"))], ordinal=2)
    assert await decision_current.stamp_said("o", "ns", KEY, "v1", _at(1)) == _at(1)
    (changes,) = reads.restamps
    assert changes["v1"].valid_at == _at(1).replace(tzinfo=None)
    assert changes["v1"].read_version == 109
    assert [(e, s["action"]) for e, s in reads.audits] == [
        (decision_current.VERSION_AUDIT, "said_time")
    ]


async def test_a_said_time_never_orders_the_active_version_before_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the said time stored on the active version is before the start of a
    version it superseded: the next settle would make the older version current again.
    The intervals are re-tiled with it."""
    held = [_unsaid(_held("v1", 3, to=9)), _unsaid(_held("v2", 9, "active"))]
    reads = _Reads(monkeypatch, held, ordinal=2)
    assert await decision_current.stamp_said("o", "ns", KEY, "v2", _at(1)) == _at(3)
    (changes,) = reads.restamps
    assert changes["v2"].valid_at == _at(3).replace(tzinfo=None)
    assert changes["v1"].valid_to == _at(3).replace(tzinfo=None)
    assert {c.status for c in changes.values()} == {records_app.UNSET}


async def test_a_version_that_stores_a_said_time_is_not_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 9, "active")], ordinal=2)
    assert await decision_current.stamp_said("o", "ns", KEY, "v1", _at(1)) is None
    assert reads.restamps == [] and reads.audits == []


async def test_a_history_version_keeps_the_ordinal_and_is_stitched_by_said_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    row = SimpleNamespace(org="o", namespace="ns", memory_key=KEY, memory_id=MID, tags=[])
    writer = WriterRecord(*ME, reads_record("v3"), _at(3))
    inp = DecisionRecordInput(
        org="o",
        namespace="ns",
        agent=EXTRACTOR_AGENT,
        category="design:joins",
        scenario="Hash join memory",
        outcome="Spill at half the limit",
        reasoning="It runs out of memory",
    )
    rid = await decision.write_version(row, writer, inp, _people(), said_at=_at(2), history=True)
    assert rid == "rid-closed" and reads.ordinal_scopes == [True]
    (closed,) = reads.closed
    assert closed.fields["revision"].value == 2
    # The people the extractor checked, as they were mined.
    assert closed.fields["owner"].value == "Ben Ode"
    assert closed.fields["decision_maker_basis"].value == "stated"
    assert closed.valid_at == _at(2) and closed.valid_to == _at(3)
    # Stored as the current version's record is, with no memory id.
    assert closed.memory_id is None
    (changes,) = reads.restamps
    assert changes["v1"].valid_to == _at(2).replace(tzinfo=None)
    assert changes["v1"].read_version == 101


async def test_a_history_version_over_a_moved_version_before_it_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a history version is written while the version said before it moved
    since its read and could not be closed at its said time: the two intervals would
    overlap, and a placement read again would write the history version twice."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    reads.moved = True
    row = SimpleNamespace(org="o", namespace="ns", memory_key=KEY, memory_id=MID, tags=[])
    writer = WriterRecord(*ME, reads_record("v3"), _at(3))
    with pytest.raises(PreconditionFailedError):
        await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=True)
    assert len(reads.restamps) == 1 and reads.closed == []


def reads_record(rid: str) -> str:
    return json.dumps({"outcome": rid, "category": "design:joins", "scenario": "Hash join memory"})


def _people() -> People:
    return People(
        decision_maker=PersonRef("Ana Ruiz", ("pk-ana",)),
        decision_maker_basis="stated",
        owner=PersonRef("Ben Ode", ("pk-ben",)),
        owner_basis="stated",
    )


def _inp() -> DecisionRecordInput:
    return DecisionRecordInput(
        org="o",
        namespace="ns",
        agent=EXTRACTOR_AGENT,
        category="design:joins",
        scenario="Hash join memory",
        outcome="Spill at half the limit",
        reasoning="It runs out of memory",
        tags=["decision:owner:forged"],
    )


async def test_a_current_version_supersedes_at_its_said_time_with_its_people(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a current version is not a decision write over the row read, said at
    its said time and superseding the record read, or when the row would not carry
    exactly the people tags of the people the extractor checked (the row writer derives
    them from the record and drops every other)."""
    from server.memory.app import write as write_mod

    seen: list[dict[str, Any]] = []

    async def write_decision(**kw: Any) -> Any:
        seen.append(kw)
        return decision.WrittenDecision("rid-v2", {})

    monkeypatch.setattr(decision, "_write_decision", write_decision)
    monkeypatch.setattr(write_mod, "served_sha256", lambda row: "sha-read")
    row = SimpleNamespace(
        org="o",
        namespace="ns",
        memory_key=KEY,
        memory_id=MID,
        tags=["repo:r1"],
        entities=["hash join", "v1", "acme"],
    )
    writer = WriterRecord(*ME, reads_record("v1"), _at(1))
    rid = await decision.write_version(
        row, writer, _inp(), _people(), said_at=_at(2), history=False, names=["spill"]
    )
    assert rid == "rid-v2"
    (kw,) = seen
    assert (kw["valid_at"], kw["revises"], kw["if_match_sha256"]) == (_at(2), writer, "sha-read")
    assert "repo:r1" in kw["tags"]
    # The version's names first, then the row's the new text keeps: only v1 wrote "v1".
    assert kw["entities"] == ["spill", "hash join", "acme"]
    people = read_people(kw["payload"], writer_agent=EXTRACTOR_AGENT)
    assert people == _people()
    assert people_tags(people) == ["decision:owner:pk-ben", "decision:maker:pk-ana"]


def _row_writes(monkeypatch: pytest.MonkeyPatch, row: Any) -> list[dict[str, Any]]:
    """The real row move over `row`, read as the decision's row: each row write it asks."""
    from server.memory.app import write as write_mod

    monkeypatch.setattr(decision_current, "_move_row", _MOVE_ROW)
    writes: list[dict[str, Any]] = []

    async def get_by_key(*a: Any, **kw: Any) -> Any:
        return row

    async def no_edges(*a: Any, **kw: Any) -> list[Any]:
        return []

    async def set_row(**kw: Any) -> None:
        writes.append(kw)

    monkeypatch.setattr(decision_current, "get_by_key", get_by_key)
    monkeypatch.setattr(decision_current, "key_edges", no_edges)
    monkeypatch.setattr(decision, "set_decision_row", set_row)
    monkeypatch.setattr(write_mod, "served_sha256", lambda r: "sha-read")
    return writes


def _row(value: str, entities: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        value=value,
        tags=["decision"],
        files=[],
        source_class="derived",
        source_resource_id="knowledge:docs/a.md#",
        pinned=False,
        memory_id=MID,
        entities=entities,
    )


@pytest.mark.parametrize("stale", [True, False])
async def test_a_settle_moves_the_row_only_while_it_states_another_version(
    monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    """Fails when a settle that finds the active record unchanged leaves the row stating a
    version an earlier settle tombstoned (its row write failed after its restamp), or
    when it writes a row that states the active record already."""
    from server.memory.domain.decision_statement import memory_value

    _Reads(monkeypatch, [_held("v1", 1, "active")], ordinal=2)
    v1 = memory_value(json.loads(reads_record("v1")))
    writes = _row_writes(monkeypatch, _row("Hash join memory. v2" if stale else v1, ["acme"]))
    assert await decision_current.retire_versions("o", "ns", KEY, []) == "v1"
    assert [(w["payload"]["outcome"], w["entities"]) for w in writes] == (
        [("v1", ["acme"])] if stale else []
    )


async def test_a_moved_row_keeps_the_names_its_new_text_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a settle that makes another version current writes the row with no
    names, so entity search and graph links lose the decision, or keeps a name only the
    retired version's text wrote."""
    from server.memory.domain.decision_statement import memory_value

    _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    v2 = memory_value(json.loads(reads_record("v2")))
    writes = _row_writes(monkeypatch, _row(v2, ["hash join memory", "v2", "acme"]))
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"]) == "v1"
    (w,) = writes
    assert w["payload"]["outcome"] == "v1" and w["entities"] == ["hash join memory", "acme"]


async def test_a_history_version_the_blacklist_refuses_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a history version stores mined text the blacklist refuses on memory.set:
    `memory.record.query` about a time inside its interval would serve it."""
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    reads.blacklisted = {"half the limit"}
    row = SimpleNamespace(org="o", namespace="ns", memory_key=KEY, memory_id=MID, tags=[])
    writer = WriterRecord(*ME, reads_record("v3"), _at(3))
    with pytest.raises(HTTPException) as refused:
        await decision.write_version(row, writer, _inp(), _people(), said_at=_at(2), history=True)
    assert refused.value.status_code == 422
    assert reads.restamps == [] and reads.closed == []
