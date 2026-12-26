"""memory.move's lineage marker in `source_trace` (`server.memory.domain.delete_marks`):
written only by the server, kept only on the version the move wrote, and left out by
every reader of the whole trace and every answer that serves it."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.identity.app import namespace_validate
from server.memory.app.curator_draft_review import TRACE as DRAFT_TRACE
from server.memory.app.curator_draft_review import candidate_of
from server.memory.app.get_output import row_output
from server.memory.domain import delete_marks as dm
from server.memory.domain.provenance import classify_trace
from server.memory.store.rows import MemoryRow
from server.tasks.domain.session_runs import PASS_AGENT
from tests.unit.clickhouse_local import CLICKHOUSE, run

_SRC = "11111111-1111-1111-1111-111111111111"
_NEXT = "22222222-2222-2222-2222-222222222222"


def test_move_marker_reserved() -> None:
    """The trace a move stores names its source and is one no caller may send back."""
    trace = dm.move_trace("conversation:t1", _SRC, "facts/old")
    assert trace == 'conversation:t1\nmoved:{"id":"' + _SRC + '","key":"facts/old"}'
    assert dm.moved_from(trace) == (_SRC, "facts/old")
    with pytest.raises(ValueError, match="moved:"):
        dm.caller_trace(trace)
    # a key holding quotes and newlines stays inside the JSON object
    odd = dm.move_trace("", _SRC, 'a "key"\nmoved:{}')
    assert dm.moved_from(odd) == (_SRC, 'a "key"\nmoved:{}')
    assert dm.trace_body(odd) == ""


def test_later_versions_drop_the_marker() -> None:
    """Only the version the move wrote names the source: a version carried from it, a copy
    of it and a second move's trace hold the trace behind the marker, so a row moved twice
    names its last source alone."""
    first = dm.move_trace("observed://alertmanager", _SRC, "facts/old")
    assert dm.carried_trace(first) == "observed://alertmanager"
    assert dm.copied_trace(first) == "observed://alertmanager"
    assert dm.carried_trace(dm.amend_trace(first)) == "observed://alertmanager"
    second = dm.move_trace(dm.carried_trace(first), _NEXT, "facts/renamed")
    assert dm.moved_from(second) == (_NEXT, "facts/renamed")
    assert second.count(dm.MOVE_MARK) == 1


def test_parsers_ignore_move_marker() -> None:
    """Every reader of the whole trace reads what its writer stored."""
    rule = dm.copy_rule_trace("runbooks", 3)
    assert dm.copy_rule_of(dm.move_trace(rule, _SRC, "k")) == "runbooks@3"
    published = dm.correction_trace("c1", "item-2")
    assert dm.correction_of(dm.move_trace(published, _SRC, "k")) == ("c1", "item-2")
    draft = f"{DRAFT_TRACE}{_NEXT}"
    assert candidate_of(PASS_AGENT, dm.move_trace(draft, _SRC, "k")) == _NEXT
    assert dm.trace_body(None) == "" and dm.trace_body("plain") == "plain"
    # memory.provenance classifies what the writer stated
    conversation = classify_trace(dm.move_trace("conversation:t1", _SRC, "k"))
    assert (conversation.kind, conversation.refs) == ("conversation", ("t1",))
    assert classify_trace(dm.move_trace(f"learning:{_NEXT}", _SRC, "k")).refs == (_NEXT,)
    assert classify_trace(dm.move_trace("", _SRC, "k")).kind == "manual"


def test_the_sql_trace_body_cuts_at_the_marker() -> None:
    """The statements that compare a whole trace cut it at the same marker, after the
    set-aside prefix, the namespace check for unsourced rows among them."""
    escaped = dm.MOVE_MARK.replace("\n", "\\n")
    assert dm.TRACE_BODY_SQL.startswith(f"splitByString('{escaped}', ")
    assert f"startsWith(source_trace, '{dm.SET_ASIDE_TRACE}')" in dm.TRACE_BODY_SQL
    unsourced = namespace_validate._CHECKS["unsourced_low_confidence"][2]
    assert f"{dm.TRACE_BODY_SQL} = ''" in unsourced


# A trace as each writer stores it, and what every reader of the whole trace reads.
_SET_ASIDE_TRACES = [
    (dm.set_aside_trace("conversation:t1"), "conversation:t1"),
    (dm.set_aside_trace(""), ""),
    (dm.set_aside_trace(dm.move_trace("observed://runbook", _SRC, "old")), "observed://runbook"),
    ("conversation:memory.set_aside:t1", "conversation:memory.set_aside:t1"),
    (dm.move_trace("conversation:t1", _SRC, "old"), "conversation:t1"),
    ("plain", "plain"),
]


def test_trace_body_drops_the_set_aside_prefix() -> None:
    """memory.set_aside's prefix is the server's: no answer or trace filter shows it, and
    only at the start of a trace is it one. A moved set-aside decision keeps its marker
    behind the prefix."""
    assert dm.set_aside_trace("conversation:t1") == "memory.set_aside:conversation:t1"
    for stored, body in _SET_ASIDE_TRACES:
        assert dm.trace_body(stored) == body, stored
    moved = dm.set_aside_trace(dm.move_trace("observed://runbook", _SRC, "old"))
    assert dm.moved_from(moved) == (_SRC, "old")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_sql_trace_body_reads_what_trace_body_reads() -> None:
    values = ", ".join(f"({i}, {_sql_string(t)})" for i, (t, _) in enumerate(_SET_ASIDE_TRACES))
    rows = run(
        [],
        f"SELECT i, {dm.TRACE_BODY_SQL} AS body "
        f"FROM values('i UInt8, source_trace String', {values}) ORDER BY i",
    )
    assert [r["body"] for r in rows] == [body for _, body in _SET_ASIDE_TRACES]


def _sql_string(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"


def test_carried_trace_drops_the_set_aside_prefix() -> None:
    """A version that does not set aside or restore, a restore of a deleted row included,
    carries the trace behind the prefix, so the next set-aside stamps it once."""
    stored = dm.set_aside_trace("conversation:t1")
    assert dm.carried_trace(stored) == "conversation:t1"
    assert dm.copied_trace(stored) == "conversation:t1"
    again = dm.set_aside_trace(dm.carried_trace(stored))
    assert again == stored and again.count(dm.SET_ASIDE_TRACE) == 1
    # A copy rule's run keeps its claim on the text through a set-aside.
    rule = dm.copy_rule_trace("runbooks", 3)
    assert dm.copy_rule_of(dm.set_aside_trace(rule)) == "runbooks@3"


def test_a_caller_trace_with_the_prefix_is_refused() -> None:
    with pytest.raises(ValueError, match="memory.set_aside:"):
        dm.caller_trace(dm.set_aside_trace("conversation:t1"))
    assert dm.caller_trace("conversation:memory.set_aside:t1") == "conversation:memory.set_aside:t1"


def test_a_served_row_answers_the_trace_without_the_marker() -> None:
    """A client that writes back the trace it read sends one the write accepts."""
    row = MemoryRow(
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="v",
        confidence=1,
        version=1,
        pinned=False,
        expires_at=None,
        created_at=datetime(2026, 12, 1),
        memory_id=_NEXT,
        source_trace=dm.move_trace("observed://runbook", _SRC, "old"),
    )
    out = row_output(row, sha="a" * 64, canonical_key=None, duplicate_of="", superseded_by="")
    assert out.source_trace == "observed://runbook"
    assert dm.caller_trace(out.source_trace) == "observed://runbook"


def test_the_cascade_traces_are_reserved_and_not_carried() -> None:
    assert dm.cascade_trace("deleted") == "decision_cascade:deleted"
    assert dm.cascade_privacy_trace("retention") == "decision_cascade:privacy:retention"
    assert dm.is_cascade("decision_cascade:deleted") and not dm.is_cascade_privacy(
        "decision_cascade:deleted"
    )
    assert dm.is_cascade_privacy("decision_cascade:privacy:retention")
    assert not dm.is_cascade("conversation:t1")
    with pytest.raises(ValueError, match="decision_cascade:"):
        dm.caller_trace("decision_cascade:anything")
    # A new version of a row the cascade tombstoned (a restore) carries no cascade trace.
    assert dm.carried_trace("decision_cascade:privacy:retention") == ""
    assert dm.carried_trace("decision_cascade:moved") == ""


def test_a_withdrawals_trace_is_its_own_reserved_and_not_carried() -> None:
    """A withdrawal's tombstone names the version it removed under a prefix of its own.
    Fails when the prefix sits under the delete's (a build that knows only the delete's
    would read the tombstone as a delete of a version it cannot parse), when a caller may
    write it, or when a later version of the row, a restored one included, carries it."""
    trace = dm.delete_version_trace(7, withdrawn=True)
    assert trace == "memory.withdraw_version:7"
    assert dm.delete_version_trace(7) == "memory.delete_version:7"
    assert not trace.startswith(dm.DELETE_VERSION_TRACE)
    assert dm.removes_a_version(trace) and dm.removes_a_version(dm.delete_version_trace(7))
    assert not dm.removes_a_version("conversation:t1") and not dm.removes_a_version(None)
    with pytest.raises(ValueError, match="memory.withdraw_version:"):
        dm.caller_trace(trace)
    assert dm.carried_trace(trace) == "" and dm.copied_trace(trace) == ""


def test_a_proven_query_s_trace_is_the_server_s_and_no_copy_carries_it() -> None:
    """Fails when a caller may write the live plane's trace, or a copy, another text or a
    restored row keeps it and so reads as a record the live plane wrote."""
    trace = dm.proven_trace("0a1b2c3d4e5f")
    assert trace == "live.proven:0a1b2c3d4e5f"
    with pytest.raises(ValueError, match="live.proven:"):
        dm.caller_trace(trace)
    assert dm.carried_trace(trace) == trace and dm.copied_trace(trace) == ""
    assert dm.caller_trace("conversation:live.proven:x") == "conversation:live.proven:x"
