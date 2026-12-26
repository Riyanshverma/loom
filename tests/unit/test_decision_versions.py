"""A decision key's versions placed by said time, and its lineage folded past the cap
(`server.memory.domain.decision_versions`), and the changes that settle a key's current
version (`server.memory.app.decision_current.settled_changes`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.memory.app import decision_current
from server.memory.app.records import UNSET
from server.memory.domain import decision_versions as dv
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.lineage import LineageEdge
from server.memory.store.records import KindRecord

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
GATE_FILE = "decision_versions_gate.sql"


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _stamp(rid: str, said: float | None, ingested: float) -> VersionStamp:
    return VersionStamp(rid, None if said is None else _at(said), _at(ingested))


def test_a_change_said_later_is_current_and_one_said_earlier_is_history() -> None:
    current = _stamp("v1", 10, 10)
    assert dv.place(current, _stamp("", 11, 20), frozen=False) == "version"
    assert dv.place(current, _stamp("", 9, 20), frozen=False) == "history"


def test_a_tie_in_said_time_goes_by_ingest_time() -> None:
    current = _stamp("v1", 10, 10)
    assert dv.place(current, _stamp("", 10, 11), frozen=False) == "version"
    assert dv.place(_stamp("v1", 10, 12), _stamp("", 10, 11), frozen=False) == "history"


def test_an_unknown_said_time_reads_as_its_ingest_time() -> None:
    assert dv.place(_stamp("v1", None, 10), _stamp("", 9, 20), frozen=False) == "history"
    assert dv.place(_stamp("v1", 10, 10), _stamp("", None, 20), frozen=False) == "version"


def test_a_change_to_a_frozen_version_is_a_proposal_and_an_earlier_one_never_is() -> None:
    current = _stamp("v1", 10, 10)
    assert dv.place(current, _stamp("", 11, 20), frozen=True) == "proposal"
    assert dv.place(current, _stamp("", 9, 20), frozen=True) == "history"
    assert dv.place(None, _stamp("", 9, 20), frozen=True) == "version"


def test_a_history_version_is_stitched_between_its_neighbours_by_said_time() -> None:
    stamps = [_stamp("v1", 1, 1), _stamp("v3", 3, 2)]
    before, after = dv.place_between(stamps, _stamp("", 2, 5))
    assert (before and before.record_id, after and after.record_id) == ("v1", "v3")
    assert dv.place_between(stamps, _stamp("", 0, 5))[0] is None
    assert dv.place_between(stamps, _stamp("", 4, 5))[1] is None
    assert dv.start(_stamp("v", None, 7)) == _at(7)


def _edge(n: int, stance: str = "restates", record_ids: tuple[str, ...] = ("v1",)) -> LineageEdge:
    return LineageEdge(
        org="o",
        key=("ns", "loom-decisions", "-", "-", "decision:k"),
        doc_namespace="docs",
        source_uri=f"d{n}.md",
        memory_id="00000000-0000-0000-0000-000000000001",
        section="",
        doc_revision=1,
        origin="chat",
        item_type="slack_thread",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        said_at=_at(n),
        record_ids=record_ids,
        stance=stance,
    )


def _sources(n: int) -> list[LineageEdge]:
    """An author edge and `n - 1` restating ones, said one hour apart."""
    return [_edge(0, "states"), *(_edge(i) for i in range(1, n))]


def test_past_the_cap_the_earliest_middle_restatements_fold() -> None:
    edges = _sources(60)
    kept, folded = dv.fold(edges, 50)
    assert len(kept) == 50 and len(folded) == 10
    assert [e.source_uri for e in folded] == [f"d{i}.md" for i in range(1, 11)]
    assert edges[0] in kept and edges[-1] in kept


def test_a_folded_edge_takes_no_room_and_each_later_source_folds_one_more() -> None:
    edges = _sources(60)
    _kept, folded = dv.fold(edges, 50)
    gone = {id(e) for e in folded}
    stored = [e if id(e) not in gone else _with(e, stance="folded") for e in edges]
    assert dv.fold(stored, 50)[1] == []
    _kept, again = dv.fold([*stored, _edge(60)], 50)
    assert [e.source_uri for e in again] == ["d11.md"]
    assert all(e.stance != "folded" for e in again)


def _with(e: LineageEdge, **over: Any) -> LineageEdge:
    from dataclasses import replace

    return replace(e, **over)


def test_an_author_edge_and_a_versions_only_support_never_fold() -> None:
    edges = [
        _edge(0, "states"),
        _edge(1, "changes", ("v2",)),
        _edge(2, "restates", ("v3",)),  # the only support of v3
        _edge(3),
        _edge(4),
        _edge(5),
    ]
    _kept, folded = dv.fold(edges, 2)
    assert [e.source_uri for e in folded] == ["d3.md", "d4.md"]


def test_a_version_is_said_when_its_live_author_edges_said_it() -> None:
    """Fails when a restatement, a retired edge or an edge of another version dates the
    version, or when an edge with no said time is not read at its item time."""
    edges = [
        _with(_edge(2, "states", ()), said_at=None, item_time=_at(3)),
        _edge(1, "", ()),
        _edge(8),  # a restatement
        _with(_edge(9, "states", ()), state="retired"),
        _edge(10, "changes", ("v2",)),
    ]
    assert dv.authored_at(edges, "v1") == _at(3)
    assert dv.authored_at(edges[2:4], "v1") is None


def test_under_the_cap_nothing_folds() -> None:
    edges = _sources(5)
    assert dv.fold(edges, 5) == (sorted(edges, key=lambda e: e.said_at or T0), [])


def _held(
    rid: str, said: float, *, status: str = "superseded", to: float | None = None
) -> KindRecord:
    return KindRecord(
        memory_key="decision:k",
        identity=("loom-decisions", "-", "-"),
        record_id=rid,
        record_json='{"outcome": "' + rid + '"}',
        created_at=_at(said),
        status=status,
        valid_at=_at(said),
        valid_to=None if to is None else _at(to),
        version=int(said) + 100,
    )


def test_a_stored_records_stamp_reads_its_times_as_utc() -> None:
    naive = datetime(2026, 5, 4, 9)
    stored = _held("v1", 1)._replace(valid_at=naive, created_at=naive)
    aware = naive.replace(tzinfo=UTC)
    assert dv.stamp_of(stored) == VersionStamp("v1", aware, aware)
    assert dv.stamp_of(stored._replace(valid_at=None)) == VersionStamp("v1", None, aware)


def test_retiring_the_current_version_makes_the_latest_left_current_and_stamps_it() -> None:
    held = [_held("v1", 1, to=2), _held("v2", 2, to=3), _held("v3", 3, status="active")]
    chosen, changes = decision_current.settled_changes(held, {"v3"}, ordinal=3)
    assert chosen == "v2"
    assert changes["v3"].status == "tombstoned" and changes["v3"].read_version == 103
    assert changes["v2"].status == "active" and changes["v2"].valid_to is None
    assert changes["v2"].record_json["revision"] == 4
    assert "v1" not in changes  # its interval already ends where v2 starts


def test_a_retired_middle_version_leaves_no_gap() -> None:
    held = [_held("v1", 1, to=2), _held("v2", 2, to=3), _held("v3", 3, status="active")]
    chosen, changes = decision_current.settled_changes(held, {"v2"}, ordinal=3)
    assert chosen == "v3" and "v3" not in changes
    assert changes["v1"].status is UNSET
    assert changes["v1"].valid_to == _at(3).replace(tzinfo=None)
    assert changes["v2"].status == "tombstoned"


def test_a_row_moved_to_a_version_cites_the_document_that_stated_it() -> None:
    """Fails when a row moved back to a version cites a restating document while the edge
    of the document that stated it, an earlier build's edge with no stance and no version
    named, supports the version too."""
    restating = _edge(2, "restates", ("v1",))
    author = _edge(1, "", ())
    assert decision_current._citation([restating, author], "v1") == "knowledge:docs/d1.md#"
    assert decision_current._citation([restating], "v1") == "knowledge:docs/d2.md#"


def test_no_version_left_writes_nothing() -> None:
    held = [_held("v1", 1, status="active")]
    assert decision_current.settled_changes(held, {"v1"}, ordinal=1) == (None, {})


def test_the_versions_gate_names_its_comment_only_migration() -> None:
    """A placement waits for the fleet at the constant's migration, so a renumber that
    misses the constant would wait on another file."""
    [migration] = [p for p in MIGRATIONS_DIR.glob("*.sql") if p.name.split("_", 1)[1] == GATE_FILE]
    assert int(migration.name.split("_", 1)[0]) == dv.DECISION_VERSIONS_MIGRATION
    assert all(ln.startswith("--") for ln in migration.read_text().splitlines() if ln.strip())


async def test_the_versions_gate_waits_for_the_people_marks_and_its_own(
    _decision_marks_unset: tuple[Callable[[], Awaitable[bool]], ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a placement is open while a live server runs below the versions mark or
    before the people marks hold."""
    from server.core import instances
    from server.memory.app import decision_gates

    # The real gate, which reads the people marks and the fleet through the module.
    versions_ready = _decision_marks_unset[4]

    for people_held, marked, want in (
        (False, True, False),
        (True, False, False),
        (True, True, True),
    ):

        async def people(held: bool = people_held) -> bool:
            return held

        async def fleet_at_cached(migration: int, marked: bool = marked) -> bool:
            return marked and migration == dv.DECISION_VERSIONS_MIGRATION

        monkeypatch.setattr(decision_gates, "people_ready", people)
        monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
        assert await versions_ready() is want, (people_held, marked)
