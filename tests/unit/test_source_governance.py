"""The per-source legs of the governance worker over in-memory stores
(`tests/unit/source_governance_fake.py`): which sources a pass takes and in what order, a
due change applied once, documents past retention removed only while their heads and the
controls in force still say so, held documents deferred, candidate records settled, the
rows of removed sources emptied, and a source a sync turn holds left for the next pass.
These guard the paths that delete documents for good."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from server.core.errors import OverloadedError
from server.knowledge.app import source_gate, source_rules
from server.knowledge.app import source_governance as gov
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import kinds
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import Decided, Removal
from server.knowledge.domain.source_controls import (
    HOLDS_UNREADABLE,
    Controls,
    StateDelta,
    apply_state_delta,
    epoch_after,
)
from server.knowledge.domain.sources import KnowledgeSource, turn_lease_name
from server.knowledge.store import documents
from server.knowledge.store import source_governance as gov_store
from server.memory.domain import lineage
from server.settings import settings
from server.workers import pass_context
from tests.unit.source_governance_fake import NOW, ORG, GovWorld, rewritten, sid
from tests.unit.test_privacy_remove_heads import _head_read, _unread_heads

NS = "legal"


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> GovWorld:
    return GovWorld().install(monkeypatch)


def _pass(w: GovWorld, *, seconds: float = 300.0) -> tuple[gov.Tally, pass_context.PassContext]:
    """One pass of the per-source legs inside a supervised pass's context."""
    ctx = pass_context.begin(gov.WORKER)
    try:
        tally = asyncio.run(gov.run_once(stop_at=time.monotonic() + seconds, reads=gov.PassReads()))
    finally:
        pass_context.clear()
    return tally, ctx


def _ago(**kw: float) -> str:
    return (NOW - timedelta(**kw)).isoformat()


# ---- a due change ----


def test_a_due_change_is_applied_once_and_its_documents_removed_in_batches(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1")  # due a minute ago: retention 30 days
    w.docs_of(src, 600, days_old=40)
    w.doc(src, "zoom://young", 10)
    tally, _ = _pass(w)
    assert w.controls_of(src).retention_days == 30
    assert w.change_state("pc_1") == "applied"
    assert [len(call["uris"]) for call in w.removals] == [500, 100]
    assert {(call["cause"], call["pass_id"]) for call in w.removals} == {
        ("retention", w.removals[0]["pass_id"])
    }
    assert {call["decided"] for call in w.removals} == {Decided("retention")}
    assert w.live(src) == ["zoom://young"]
    assert (tally.removed, tally.sources, tally.behind) == (600, 1, False)
    row = w.detail(src)
    assert row["unsettled"] == ["pc_1"] and row["more"] is False and "pass_at" in row
    # The next pass settles the applied change's candidate records once, and applies
    # nothing again.
    w.candidates["pc_1"] = 7
    tally, _ = _pass(w)
    assert (w.cancelled, tally.candidates_cancelled) == (["pc_1"], 7)
    assert w.detail(src)["unsettled"] == []
    assert w.count("insert controls") == 1 and w.count("insert changes") == 1


def test_a_change_cancelled_after_the_namespace_read_is_not_applied(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1")
    w.docs_of(src, 3, days_old=40)
    # The cancel lands after the namespace read; the apply re-reads under the lease.
    w.before["held set"] = lambda: w.change(src, "pc_1", state="cancelled")
    tally, _ = _pass(w)
    assert w.change_state("pc_1") == "cancelled" and w.controls == []
    assert w.removals == [] and tally.removed == 0


def test_a_due_drive_change_to_every_document_is_stored_as_all(w: GovWorld) -> None:
    src = w.source("drive", kind="gdrive")
    w.retention(src, 30)  # the kind's default: discussions
    w.change(src, "pc_1", next_={"retention_days": 30, "retention_scope": "all"})
    _pass(w)
    newest = w.newest(w.controls, "source_name")[(ORG, NS, "drive")]
    assert newest["retention_scope"] == "all" and w.controls_of(src).retention_scope == "all"


# ---- the controls in force ----


def test_controls_lengthened_before_the_visit_remove_nothing(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 5, days_old=40)
    # Written under the sources lease after the namespace read: the visit re-reads.
    w.before["held set"] = rewritten(w, src, 365)
    _pass(w)
    assert w.removals == [] and len(w.live(src)) == 5


def test_controls_written_between_two_batches_stop_the_leg_before_the_second(
    w: GovWorld,
) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 600, days_old=40)
    # After the first batch's version check, an admin lengthens the retention.
    w.before["privacy remove"] = lambda: w.before.update(
        {"controls version": rewritten(w, src, 365)}
    )
    tally, _ = _pass(w)
    assert [len(call["uris"]) for call in w.removals] == [500]
    assert tally.behind and w.detail(src)["more"] is True
    assert "retention_after" not in w.detail(src)  # the next visit reads the new controls


def test_an_assigned_sources_copies_past_retention_are_removed_and_a_mirrored_one_is_left(
    w: GovWorld,
) -> None:
    """Fails when the pass skips a source assigned to a worker whose copies live in the
    namespace, or visits a mirrored one, whose copies live in the mirror."""
    worker = {"kind": "mcp", "credential_mode": "worker", "worker_subject": "sa:fleet:scout"}
    tickets = KnowledgeSource(org=ORG, namespace=NS, name="tickets", source_id=sid(2), **worker)
    mirrored = KnowledgeSource(
        org=ORG, namespace=NS, name="wiki", source_id=sid(3), access="mirrored", **worker
    )
    w.sources += [tickets, mirrored]
    w.held.setdefault(NS, HeldSet({}, {}))
    w.retention(tickets, 30)
    w.retention(mirrored, 30)
    w.doc(tickets, "mcp://tickets/old", 40, item_type="other_document")
    w.doc(tickets, "mcp://tickets/new", 2, item_type="other_document")
    w.doc(mirrored, "mcp://wiki/old", 40, item_type="other_document")
    tally, _ = _pass(w)
    assert [call["uris"] for call in w.removals] == [["mcp://tickets/old"]]
    assert w.live(tickets) == ["mcp://tickets/new"] and w.live(mirrored) == ["mcp://wiki/old"]
    assert tally.sources == 1


def test_a_source_with_no_retention_and_no_due_change_reads_its_controls_once(
    w: GovWorld,
) -> None:
    src = w.source("board-calls")
    w.row(src, pass_at=_ago(hours=7))  # counts six hours old: a recount
    w.docs_of(src, 3, days_old=40)
    tally, _ = _pass(w)
    assert tally.sources == 1 and w.count("read controls") == 1
    assert w.count("controls version") == 0 and w.removals == []


# ---- heads ----


def test_only_documents_their_heads_still_say_are_due_are_removed(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.doc(src, "zoom://a-moved", 2, page_days_old=40)  # the page read an older time
    for uri in ("zoom://b-untagged", "zoom://c-deleted", "zoom://d-due"):
        w.doc(src, uri, 40)

    def heads_change() -> None:
        w.docs["zoom://b-untagged"].tags = ()
        w.docs["zoom://c-deleted"].deleted = True

    w.before["head facts"] = heads_change
    _pass(w)
    assert w.removed() == ["zoom://d-due"]
    assert [call["uris"] for call in w.removals] == [["zoom://d-due"]]


IMPORTED = {"source_import_job": "ai_" + "a" * 24}  # a copy an archive import wrote


def _chat_copies(w: GovWorld, days_old: float) -> tuple[KnowledgeSource, str, str]:
    """A chat source's imported thread and live channel-day, both `days_old`."""
    src = w.source("eng-slack", kind="slack")
    imported = w.doc(src, "slack://T1/C1/1700000000.000100", days_old, item_type="slack_thread")
    imported.metadata = dict(IMPORTED)
    w.doc(src, "slack://T1/C1/day/2023-11-14", days_old, item_type="slack_channel_day")
    return src, imported.uri, "slack://T1/C1/day/2023-11-14"


def test_the_retention_sweep_removes_imported_documents(w: GovWorld) -> None:
    """Fails when the sweep passes over a copy an archive import wrote
    (docs/architecture/document-sources.md, "Archive import"): it is removed past
    retention as a live copy is, with cause `retention`."""
    src, imported, live = _chat_copies(w, 40)
    w.retention(src, 30)
    _pass(w)
    assert sorted(w.removed()) == sorted([imported, live])
    assert {c["cause"] for c in w.removals} == {"retention"}


def test_a_drive_head_now_out_of_scope_is_not_removed(w: GovWorld) -> None:
    src = w.source("drive", kind="gdrive")
    w.retention(src, 30)  # discussions: transcripts only
    w.doc(src, "drive://export", 40)
    w.doc(src, "drive://spec", 40)
    w.before["head facts"] = lambda: setattr(w.docs["drive://spec"], "item_type", "other_document")
    _pass(w)
    assert w.removed() == ["drive://export"]


def test_a_page_whose_heads_all_disagree_is_followed_by_the_next(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    for i in range(500):
        w.doc(src, f"zoom://a/{i:04}", 2, page_days_old=41)
    for i in range(100):
        w.doc(src, f"zoom://b/{i:04}", 40)
    _pass(w)
    assert w.removed() == [f"zoom://b/{i:04}" for i in range(100)]
    assert w.pages == [epoch_after(), (NOW - timedelta(days=41), "zoom://a/0499")]


# ---- legal holds ----


def test_a_held_document_is_deferred_once_and_not_paged_again(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    for uri in ("zoom://held", "zoom://x", "zoom://y"):
        w.doc(src, uri, 40)
    w.held[NS] = HeldSet({}, {"zoom://held": (7,)})
    tally, _ = _pass(w)
    assert (tally.removed, tally.deferred) == (2, 1) and w.deferred == {"zoom://held"}
    w.now += timedelta(minutes=15)  # a recheck
    tally, _ = _pass(w)
    assert tally.sources == 1 and w.count("privacy remove") == 1


def test_a_batch_with_held_documents_counts_each_once(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 500, days_old=40)
    held = sorted(w.docs)[:3]
    w.held[NS] = HeldSet({}, {u: (1,) for u in held})
    _pass(w)
    assert w.recorded == [
        {"kind": "recording", "cause": "retention", "removed": 497, "deferred": 3}
    ]


def test_unread_holds_block_the_source_and_remove_nothing(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 3, days_old=40)
    w.held[NS] = None
    key = (ORG, NS, "board-calls")
    w.sync[key] = {"cursor": "c1"}
    # A sync turn writes its state after the namespace read: the block is merged into
    # what is stored when it is written, never into an earlier copy.
    turn = {"cursor": "c2", "kept_out": {"retention": {"m1": "2026-11-01T00:00:00+00:00"}}}
    w.before["read sync state"] = lambda: w.sync.update({key: turn})
    tally, _ = _pass(w)
    assert w.removals == [] and tally.blocked == 1 and tally.removed == 0
    assert w.sync[key] == {**turn, "blocked": [HOLDS_UNREADABLE]}
    row = w.detail(src)
    assert row["blocked"] == [HOLDS_UNREADABLE] and row["pass_at"] == NOW.isoformat()
    # Still unread: the stored reason is not written again. Read again: cleared.
    writes = w.sync_writes
    _pass(w)
    assert w.sync_writes == writes
    w.held[NS] = HeldSet({}, {})
    tally, _ = _pass(w)
    assert w.sync[key]["blocked"] == [] and w.detail(src)["blocked"] == []
    assert tally.removed == 3


# ---- leases ----


def test_a_source_a_sync_turn_holds_is_left_for_the_next_pass(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.row(src, pass_at=_ago(minutes=1), more=True)
    w.docs_of(src, 3, days_old=40)
    w.busy.add(turn_lease_name(ORG, NS, "board-calls"))
    before = dict(w.detail(src))
    tally, _ = _pass(w)
    assert tally.behind and tally.sources == 0 and w.removals == []
    assert w.detail(src) == before
    w.busy.clear()
    tally, _ = _pass(w)
    assert tally.removed == 3 and not tally.behind


def test_a_held_source_with_nothing_due_does_not_make_the_pass_behind(w: GovWorld) -> None:
    w.source("board-calls")  # no row yet: work, but nothing it could remove
    w.busy.add(turn_lease_name(ORG, NS, "board-calls"))
    tally, _ = _pass(w)
    assert not tally.behind and tally.sources == 0


def test_a_busy_sources_lease_leaves_the_source_first_for_the_next_pass(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 3, days_old=40)
    real = source_ops.sources_lease

    def busy(org: str, ns: str, **_: Any) -> Any:
        raise OverloadedError("a change to the document sources of 'legal' is running; retry")

    monkeypatch.setattr(source_ops, "sources_lease", busy)
    tally, ctx = _pass(w)
    assert [f[0] for f in ctx.failures] == ["source governance"]
    assert w.removals == [] and w.detail(src) == {}
    monkeypatch.setattr(source_ops, "sources_lease", real)
    tally, _ = _pass(w)
    assert tally.removed == 3


# ---- settling ----


def test_settle_cancels_by_what_each_change_row_says(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1", state="applied", changed_ago=timedelta(days=1))
    w.change(src, "pc_2", state="cancelled")
    w.change(src, "pc_3", due_in=timedelta(minutes=30))  # still pending
    w.change(
        src,
        "pc_4",
        state="applied",
        cause="store_check",
        next_={"follow_store": True, "check_id": "sc_1"},
    )
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_1", "pc_2", "pc_3", "pc_4", "pc_old"])
    w.candidates.update({"pc_1": 2, "pc_2": 3, "sc_1": 4})
    tally, _ = _pass(w)
    # A cancelled change, or one whose row is gone, settles by its own id; a Zoom store
    # check by its check id; a pending one waits.
    assert w.cancelled == ["pc_1", "pc_2", "sc_1", "pc_old"]
    assert tally.candidates_cancelled == 9
    assert w.detail(src)["unsettled"] == ["pc_3"]


def test_an_applied_change_waits_for_its_leg_until_it_is_old(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 2)
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 5, days_old=40)
    w.change(src, "pc_1", state="applied", changed_ago=timedelta(days=1))
    w.change(src, "pc_2", state="applied", changed_ago=timedelta(days=8, hours=12))
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_1", "pc_2"])
    tally, _ = _pass(w)
    assert tally.behind and w.cancelled == ["pc_2"]
    assert w.detail(src)["unsettled"] == ["pc_1"]


def test_ids_added_during_a_visit_and_other_writers_fields_survive_it(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(src, "pc_1", state="cancelled")
    w.rule(src, "title_contains", {"text": "salary"}, rule_id="r_1")
    w.row(src, unsettled=["pc_1"], swept_rules=["r_1"], rule_removed={"r_1": 3})
    key = (ORG, NS, "board-calls")

    def cancel_elsewhere() -> None:  # a set_retention cancel's _add_unsettled
        stored_id, detail = w.states[key]
        delta = StateDelta(add_unsettled=("pc_9",))
        w.states[key] = (stored_id, apply_state_delta(detail, stored_id, src.source_id, delta))

    w.before["counts"] = cancel_elsewhere
    _pass(w)
    row = w.detail(src)
    assert row["unsettled"] == ["pc_9"] and w.cancelled == ["pc_1"]
    assert row["swept_rules"] == ["r_1"] and row["rule_removed"] == {"r_1": 3}


# ---- removed sources ----


def test_the_rows_of_removed_sources_are_settled_and_emptied(w: GovWorld) -> None:
    for n, name in enumerate(("gone-a", "gone-b", "gone-c"), start=2):
        w.states[(ORG, NS, name)] = (sid(n), {"v": 1, "unsettled": [f"pc_{n}"]})
    w.states[(ORG, "erased", "gone-d")] = (sid(9), {"v": 1, "unsettled": ["pc_9"]})
    w.inactive.add((ORG, "erased"))
    tally, _ = _pass(w)
    assert w.cancelled == ["pc_2", "pc_3", "pc_4"]
    assert all(w.states[(ORG, NS, n)][1]["unsettled"] == [] for n in ("gone-a", "gone-b", "gone-c"))
    assert w.states[(ORG, "erased", "gone-d")][1]["unsettled"] == ["pc_9"]


def test_the_cancelled_change_of_a_source_switched_to_a_mirror_is_settled(w: GovWorld) -> None:
    """Fails when the change id a switch to a mirror cancelled keeps its candidates open:
    the source is active, but takes retention no more, so its row is an orphan's."""
    worker = {"kind": "mcp", "credential_mode": "worker", "worker_subject": "sa:fleet:scout"}
    mirrored = KnowledgeSource(
        org=ORG, namespace=NS, name="wiki", source_id=sid(3), access="mirrored", **worker
    )
    w.sources.append(mirrored)
    w.states[(ORG, NS, "wiki")] = (sid(3), {"v": 1, "unsettled": ["pc_7"]})
    _pass(w)
    assert w.cancelled == ["pc_7"] and w.states[(ORG, NS, "wiki")][1]["unsettled"] == []


def test_a_source_added_again_settles_the_old_ids_before_its_first_row(w: GovWorld) -> None:
    src = w.source("board-calls", n=2)
    w.states[(ORG, NS, "board-calls")] = (sid(1), {"v": 1, "unsettled": ["pc_old"], "more": True})
    _pass(w)
    assert w.cancelled == ["pc_old"]
    stored_id, row = w.states[(ORG, NS, "board-calls")]
    assert stored_id == src.source_id and row["unsettled"] == [] and row["more"] is False


# ---- picking ----


def _row(**kw: Any) -> gov_store.OrderRow:
    fields: dict[str, Any] = {
        "source_id": sid(1),
        "pass_at": NOW - timedelta(minutes=1),
        "unsettled": 0,
        "more": False,
        "blocked": 0,
        "owed": 0,
    }
    return gov_store.OrderRow(**(fields | kw))


SRC = KnowledgeSource(org=ORG, namespace=NS, name="calls", kind="recording", source_id=sid(1))
KEY = (ORG, NS, "calls", sid(1))


@pytest.mark.parametrize(
    ("row", "deleting", "due", "why"),
    [
        (None, False, False, gov.WORK),
        (_row(source_id=sid(2)), False, False, gov.WORK),
        (_row(pass_at=None), False, False, gov.WORK),
        (_row(more=True), False, False, gov.WORK),
        (_row(blocked=1), False, False, gov.WORK),
        (_row(unsettled=1), False, False, gov.WORK),
        # A thread purge still owed, which a hold may keep for months: rechecked.
        (_row(owed=1), False, False, ""),
        (_row(owed=1, pass_at=NOW - timedelta(minutes=14)), False, False, gov.RECHECK),
        (_row(), False, True, gov.WORK),
        (_row(pass_at=NOW - timedelta(minutes=10)), True, False, ""),
        (_row(pass_at=NOW - timedelta(minutes=14)), True, False, gov.RECHECK),
        (_row(pass_at=NOW - timedelta(hours=5)), False, False, ""),
        (_row(pass_at=NOW - timedelta(hours=7)), False, False, gov.RECOUNT),
    ],
)
def test_why_a_source_is_governed(
    row: gov_store.OrderRow | None, deleting: bool, due: bool, why: str
) -> None:
    last = {} if row is None else {KEY[:3]: row}
    got = gov._why(SRC, last, {KEY} if deleting else set(), {KEY} if due else set(), NOW)
    assert got == why


def test_work_comes_before_rechecks_and_rechecks_before_recounts() -> None:
    def src(ns: str) -> KnowledgeSource:
        return KnowledgeSource(org=ORG, namespace=ns, name="s", kind="recording", source_id=sid(1))

    picked = [(src("c"), gov.RECOUNT), (src("b"), gov.RECHECK), (src("a"), gov.WORK)]
    last = {(ORG, ns, "s"): _row(pass_at=NOW - timedelta(hours=h)) for ns, h in [("a", 1)]}
    assert [ns for (_, ns), _ in gov._work_first(picked, last)] == ["a", "b", "c"]
    # Among work, a source never governed goes first, then the least recently governed.
    picked = [(src("y"), gov.WORK), (src("x"), gov.WORK), (src("z"), gov.WORK)]
    last = {
        (ORG, "x", "s"): _row(pass_at=NOW - timedelta(hours=1)),
        (ORG, "y", "s"): _row(pass_at=NOW - timedelta(hours=2)),
    }
    assert [ns for (_, ns), _ in gov._work_first(picked, last)] == ["z", "y", "x"]


def test_idle_namespaces_cost_no_statement(w: GovWorld) -> None:
    for i in range(200):
        idle = w.source(f"s{i}", ns=f"ns-{i:03}", n=i + 10)
        w.row(idle, pass_at=_ago(hours=1))
    calls = w.source("calls", ns="busy")
    w.retention(calls, 30)
    w.row(calls, pass_at=_ago(minutes=1), more=True)
    w.docs_of(calls, 3, days_old=40)
    tally, _ = _pass(w)
    assert [s for s, _ in w.sent[:6]] == [
        "sources",
        "pass order",
        "controls in force",
        "ruled sources",
        "due changes",
        "inactive namespaces",
    ]
    reads = ("read controls", "read changes", "read states", "held set")
    assert {what for s, what in w.sent if s in reads} == {"busy"}
    assert w.turn_leases == [turn_lease_name(ORG, "busy", "calls")]
    assert tally.removed == 3 and tally.sources == 1


def test_a_recount_and_a_recheck_are_due_by_age(w: GovWorld) -> None:
    stale = w.source("stale", ns="a")
    w.row(stale, pass_at=_ago(hours=7))
    fresh = w.source("deleting", ns="b", n=2)
    w.retention(fresh, 30)
    w.row(fresh, pass_at=_ago(minutes=10))
    tally, _ = _pass(w)
    assert tally.sources == 1 and w.count("counts") == 1
    assert w.detail(stale)["pass_at"] == NOW.isoformat()
    w.now += timedelta(minutes=4)  # the deleting source's 14 minutes are up
    tally, _ = _pass(w)
    assert w.turn_leases[-1] == turn_lease_name(ORG, "b", "deleting")


def test_a_namespace_whose_reads_fail_is_noted_and_the_next_governed(w: GovWorld) -> None:
    first = w.source("calls", ns="a")
    w.retention(first, 30)
    second = w.source("calls", ns="b", n=2)
    w.retention(second, 30)
    w.docs_of(second, 2, days_old=40)

    def down() -> None:
        raise RuntimeError("the replica did not answer")

    w.before["read controls"] = down
    tally, ctx = _pass(w)
    assert [f[0] for f in ctx.failures] == ["source governance"]
    assert tally.removed == 2 and tally.sources == 1


class _Budget:
    """Room for `n` sources a pass, whatever the clock says."""

    def __init__(self, w: GovWorld, n: int) -> None:
        self.w, self.n, self.base = w, n, 0

    def __call__(self, started: float, stop_at: float) -> _Budget:
        self.base = len(self.w.turn_leases)
        return self

    def exhausted(self) -> bool:
        return len(self.w.turn_leases) - self.base >= self.n

    def phase(self, share_left: float) -> _Budget:
        return self  # the removed sources' links step, which reads no link row here


def test_a_pass_out_of_budget_is_behind_and_the_next_starts_where_it_stopped(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["s1", "s2", "s3", "s4"]
    for n, name in enumerate(names, start=1):
        w.source(name, n=n)
    monkeypatch.setattr(gov, "PassBudget", _Budget(w, 2))
    tally, _ = _pass(w)
    assert tally.behind and [t.rsplit("/", 1)[1] for t in w.turn_leases] == ["s1", "s2"]
    tally, _ = _pass(w)
    assert [t.rsplit("/", 1)[1] for t in w.turn_leases] == names


def test_run_once_leaves_the_release_legs_cursor_alone(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any) -> Any:
        raise AssertionError("the per-source legs keep no pass cursor")

    monkeypatch.setattr(pass_context, "set_cursor", refuse)
    monkeypatch.setattr(pass_context, "resume_cursor", refuse)
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 2, days_old=40)
    ctx = pass_context.begin(gov.WORKER, resume_cursor="r" * 2000)
    try:
        tally = asyncio.run(gov.run_once(stop_at=time.monotonic() + 300, reads=gov.PassReads()))
    finally:
        pass_context.clear()
    assert tally.removed == 2 and ctx.failures == []


# ---- draining and the keyset ----


def test_a_backlog_drains_a_thousand_a_pass(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 2500, days_old=40)
    behind = []
    for _ in range(3):
        tally, _ = _pass(w)
        behind.append((tally.removed, tally.behind))
    assert behind == [(1000, True), (1000, True), (500, False)]
    assert w.live(src) == []


@pytest.fixture
def disagreeing(w: GovWorld) -> KnowledgeSource:
    """1,200 oldest addresses whose heads are inside retention, then 100 past it."""
    src = w.source("board-calls")
    w.retention(src, 30)
    for i in range(1200):
        w.doc(src, f"zoom://a/{i:04}", 2, page_days_old=41)
    for i in range(100):
        w.doc(src, f"zoom://b/{i:04}", 40)
    return src


def test_the_keyset_carries_a_visit_past_what_it_considered(
    w: GovWorld, disagreeing: KnowledgeSource
) -> None:
    tally, _ = _pass(w)
    version = w.newest(w.controls, "source_name")[(ORG, NS, "board-calls")]["version"]
    assert tally.removed == 0 and tally.behind
    assert w.detail(disagreeing)["retention_after"] == {
        "time": (NOW - timedelta(days=41)).isoformat(),
        "uri": "zoom://a/0999",
        "version": version,
    }
    w.pages.clear()
    tally, _ = _pass(w)
    assert w.pages[0] == (NOW - timedelta(days=41), "zoom://a/0999")
    assert tally.removed == 100 and not tally.behind
    assert "retention_after" not in w.detail(disagreeing)  # a short page ended the leg


def test_new_controls_start_the_keyset_again(w: GovWorld, disagreeing: KnowledgeSource) -> None:
    _pass(w)
    w.retention(disagreeing, 30)  # saved again: a new version
    w.pages.clear()
    _pass(w)
    assert w.pages[0] == epoch_after()


def test_a_failed_head_read_keeps_the_keyset(w: GovWorld, disagreeing: KnowledgeSource) -> None:
    _pass(w)
    kept = w.detail(disagreeing)["retention_after"]

    def down() -> None:
        raise RuntimeError("the heads did not answer")

    w.before["head facts"] = down
    _, ctx = _pass(w)
    assert ctx.failures and w.detail(disagreeing)["retention_after"] == kept


# ---- exclusion rules ----


def _drive_docs(w: GovWorld, *titles: str) -> KnowledgeSource:
    src = w.source("decks", kind="gdrive")
    for n, title in enumerate(titles):
        w.doc(src, f"https://drive/{n}", 3, item_type="other_document", title=title)
    return src


def _rule_change(
    w: GovWorld, src: KnowledgeSource, change_id: str, rule_id: str, **kw: Any
) -> None:
    w.change(src, change_id, cause="rule", next_={"rule_id": rule_id}, **kw)
    w.changes[-1]["rule_id"] = rule_id


def test_an_applied_rule_change_sweeps_the_rules_matches(w: GovWorld) -> None:
    src = _drive_docs(w, "Salary review", "Salary bands", "Roadmap")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _rule_change(w, src, "pc_1", rule_id)
    _pass(w)
    assert w.change_state("pc_1") == "applied"
    assert w.live(src) == ["https://drive/2"]
    assert {(c["cause"], c["rule_id"]) for c in w.removals} == {("rule", rule_id)}
    assert {c["decided"] for c in w.removals} == {Decided("rule")}
    detail = w.detail(src)
    assert detail["swept_rules"] == [rule_id] and detail["rule_removed"] == {rule_id: 2}


def test_a_later_rule_removes_imported_copies(w: GovWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a rule's sweep passes over a copy an archive import wrote: it goes
    with cause `rule`, as a live copy does."""

    async def no_maps(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {}  # a chat copy is judged on its map: none here, the address decides

    monkeypatch.setattr(source_rules.discussion_turns, "turn_maps_many", no_maps)
    src, imported, live = _chat_copies(w, 3)
    rule_id = w.rule(src, "document", {"address": imported})
    _rule_change(w, src, "pc_1", rule_id)
    _pass(w)
    assert w.live(src) == [live]
    assert {(c["cause"], c["rule_id"]) for c in w.removals} == {("rule", rule_id)}


@pytest.mark.parametrize(
    ("kind", "value", "stored", "counted"),
    [
        ("document", {"address": "https://drive/0"}, "legal", "legal"),
        # Stored before reasons were recorded: privacy, the default a document rule takes.
        ("document", {"address": "https://drive/0"}, "", "privacy"),
        ("title_contains", {"text": "salary"}, "", ""),  # no person's reason
    ],
)
def test_a_rule_s_sweep_is_counted_with_the_rule_s_reason(
    w: GovWorld, kind: str, value: dict[str, str], stored: str, counted: str
) -> None:
    """Fails when the pass counts a `document` rule's removal, one a person asked for,
    without its reason: the pass sweeps such a rule after a confirm that wrote it failed."""
    src = _drive_docs(w, "Salary review", "Roadmap")
    rule_id = w.rule(src, kind, value, reason=stored)
    _pass(w)
    assert w.live(src) == ["https://drive/1"] and w.detail(src)["swept_rules"] == [rule_id]
    assert [(r["cause"], r["reason"], r["removed"]) for r in w.recorded] == [("rule", counted, 1)]


def test_an_applied_rule_change_settles_on_the_pass_after_its_rule_is_swept(
    w: GovWorld,
) -> None:
    """Fails when settling an applied rule change cancels another id's candidates, or
    fails the source's visit, instead of cancelling the change's own."""
    src = _drive_docs(w, "Salary review", "Salary bands", "Roadmap")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _rule_change(w, src, "pc_1", rule_id)
    w.candidates["pc_1"] = 2
    _pass(w)  # applies pc_1 and sweeps its rule; pc_1 joins `unsettled`
    assert w.detail(src)["swept_rules"] == [rule_id] and w.cancelled == []
    assert w.detail(src)["unsettled"] == ["pc_1"]
    tally, ctx = _pass(w)
    assert ctx.failures == [] and w.cancelled == ["pc_1"]
    assert tally.candidates_cancelled == 2 and w.detail(src)["unsettled"] == []


def test_a_rule_change_after_a_settled_retention_id_cancels_its_own_candidates(
    w: GovWorld,
) -> None:
    src = _drive_docs(w, "Salary review")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    w.change(src, "pc_1", state="applied", changed_ago=timedelta(days=9))  # retention
    _rule_change(w, src, "pc_2", rule_id, state="applied", changed_ago=timedelta(minutes=30))
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_1", "pc_2"], swept_rules=[rule_id])
    w.candidates.update({"pc_1": 1, "pc_2": 3})
    tally, ctx = _pass(w)
    assert ctx.failures == [] and w.cancelled == ["pc_1", "pc_2"]
    assert tally.candidates_cancelled == 4 and w.detail(src)["unsettled"] == []


def test_an_applied_rule_change_whose_sweep_is_cut_waits(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 1)
    src = _drive_docs(w, "Salary review", "Salary bands")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _rule_change(w, src, "pc_1", rule_id, state="applied", changed_ago=timedelta(days=1))
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_1"])
    _pass(w)
    assert len(w.removed()) == 1 and w.cancelled == []
    assert w.detail(src)["unsettled"] == ["pc_1"]


def test_an_applied_rule_change_settles_once_its_rule_is_removed_mid_sweep(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an applied rule change whose rule was removed before its sweep ended
    stays unsettled, and its source governed on every pass, until it is 8 days old."""
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 1)
    src = _drive_docs(w, "Salary review", "Salary bands")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _rule_change(w, src, "pc_1", rule_id, state="applied", changed_ago=timedelta(days=1))
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_1"])
    w.candidates["pc_1"] = 1
    _pass(w)
    assert len(w.removed()) == 1 and w.detail(src)["unsettled"] == ["pc_1"]
    w.remove_rule(rule_id)
    tally, _ = _pass(w)
    assert w.cancelled == ["pc_1"] and tally.candidates_cancelled == 1
    assert w.detail(src)["unsettled"] == [] and len(w.removed()) == 1


def test_a_rule_change_whose_rule_was_never_written_settles_once_applied(w: GovWorld) -> None:
    """Fails when the change a failed confirm leaves, naming a rule id that never got a
    row, stays unsettled for 8 days once it applies."""
    src = _drive_docs(w, "Salary review")
    _rule_change(w, src, "pc_1", "r_1")  # due; the confirm failed before the rule's row
    w.candidates["pc_1"] = 1
    _pass(w)
    assert w.change_state("pc_1") == "applied" and w.detail(src)["unsettled"] == ["pc_1"]
    _pass(w)
    assert w.cancelled == ["pc_1"] and w.detail(src)["unsettled"] == []
    assert w.live(src) == ["https://drive/0"]


def test_a_pending_rule_change_is_not_swept_before_its_hour(w: GovWorld) -> None:
    src = _drive_docs(w, "Salary review")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _rule_change(w, src, "pc_1", rule_id, due_in=timedelta(minutes=30))
    _pass(w)
    assert w.removals == [] and w.live(src) == ["https://drive/0"]


@pytest.mark.parametrize(
    "lands_before", ["read rules", "read controls", "read changes", "read states"]
)
def test_a_confirm_landing_at_any_point_of_the_namespace_read_sweeps_nothing(
    w: GovWorld, lands_before: str
) -> None:
    """set_rules writes the change before the rule and the pass reads rules before
    changes, so a rule the pass reads is never without the change that holds back its
    deletion, wherever the confirm lands among the namespace read's statements."""
    src = _drive_docs(w, "Salary review")
    w.retention(src, 365)  # governed for its retention, which deletes nothing yet
    landed: list[str] = []

    def confirm_lands() -> None:  # the change first, then the rule, as set_rules writes
        _rule_change(w, src, "pc_1", "r_1", due_in=timedelta(minutes=59))
        landed.append(w.rule(src, "title_contains", {"text": "salary"}))

    w.before[lands_before] = confirm_lands
    _pass(w)
    assert landed == ["r_1"] and w.removals == [] and w.live(src) == ["https://drive/0"]


def test_a_change_the_namespace_read_missed_still_holds_back_its_rule(w: GovWorld) -> None:
    """Fails when the rule leg trusts the namespace read's changes: that statement may land
    on a replica that has not seen the confirm's change while the rules statement saw the
    rule, and the rule would be swept before its hour."""
    src = _drive_docs(w, "Salary review")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    # Written once the namespace read's changes statement has answered: what a lagging
    # replica answers for it.
    w.before["read states"] = lambda: _rule_change(
        w, src, "pc_1", rule_id, due_in=timedelta(minutes=59)
    )
    _pass(w)
    assert w.removals == [] and w.live(src) == ["https://drive/0"]
    assert rule_id not in w.detail(src).get("swept_rules", [])


def test_a_rule_saved_with_no_match_sweeps_what_a_turn_wrote_since(w: GovWorld) -> None:
    src = _drive_docs(w, "Salary review")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})  # no change: no match then
    _pass(w)
    assert w.removed() == ["https://drive/0"] and w.detail(src)["swept_rules"] == [rule_id]
    w.removals.clear()
    _pass(w)
    assert w.removals == []  # swept once


def test_a_held_match_is_deferred_and_not_handed_again(w: GovWorld) -> None:
    src = _drive_docs(w, "Salary review", "Salary bands")
    w.held[NS] = HeldSet({}, {"https://drive/0": (7,)})
    w.rule(src, "title_contains", {"text": "salary"})
    _pass(w)
    assert w.deferred == {"https://drive/0"} and w.live(src) == ["https://drive/0"]
    assert w.removed() == ["https://drive/1"]


def _released(w: GovWorld, src: KnowledgeSource, uri: str) -> str:
    """The release's verdict on the open rule deferral of `uri`."""
    record = Removal(
        removal_id="rm_1",
        kind="privacy",
        cause="rule",
        state="deferred",
        source_name=src.name,
        item_type="other_document",
        item_time=None,
        hold_ids=(7,),
        pass_id="p1",
        source_uri=uri,
        rule_id=w.deferral_rule[uri],
    )
    return asyncio.run(gov.rule_verdicts(src, [record]))["rm_1"]


@pytest.mark.parametrize(("first_text", "verdict"), [("salary", "remove"), ("roadmap", "cancel")])
def test_a_held_copy_is_judged_on_the_other_rules_once_the_last_that_swept_it_is_removed(
    w: GovWorld, first_text: str, verdict: str
) -> None:
    """Fails when the release cancels a held copy whose record names the last rule that
    swept it, removed during the hold, while an earlier rule, swept and so never sweeping
    again, still matches it."""
    src = _drive_docs(w, "Salary review")
    w.held[NS] = HeldSet({}, {"https://drive/0": (7,)})
    first = w.rule(src, "title_contains", {"text": first_text})
    last = w.rule(src, "title_contains", {"text": "review"})
    _pass(w)
    assert set(w.detail(src)["swept_rules"]) == {first, last}
    assert w.deferral_rule == {"https://drive/0": last}
    w.remove_rule(last)
    assert _released(w, src, "https://drive/0") == verdict


def test_a_rule_whose_change_is_pending_leaves_a_released_copy_to_its_sweep(
    w: GovWorld,
) -> None:
    """Fails when the release removes a copy for a rule an admin can still cancel."""
    src = _drive_docs(w, "Salary review")
    w.held[NS] = HeldSet({}, {"https://drive/0": (7,)})
    swept = w.rule(src, "title_contains", {"text": "review"})
    _pass(w)
    w.remove_rule(swept)
    pending = w.rule(src, "title_contains", {"text": "salary"})
    _rule_change(w, src, "pc_1", pending, due_in=timedelta(minutes=30))
    assert _released(w, src, "https://drive/0") == "cancel"


def test_a_match_at_another_revision_or_untagged_is_not_removed(w: GovWorld) -> None:
    src = _drive_docs(w, "Salary review", "Salary bands")
    w.rule(src, "title_contains", {"text": "salary"})
    w.docs["https://drive/1"].tags = ()  # another writer's copy now

    real = gov.document_state.head_facts

    async def moved(org: str, ns: str, keys: Any) -> Any:
        heads = await real(org, ns, keys)
        return {
            k: h._replace(revision=2) if k == "https://drive/0" else h for k, h in heads.items()
        }

    gov.document_state.head_facts = moved  # type: ignore[assignment]
    try:
        _pass(w)
    finally:
        gov.document_state.head_facts = real  # type: ignore[assignment]
    assert w.removed() == [] and w.live(src) == ["https://drive/0", "https://drive/1"]


def test_a_rule_removed_between_batches_stops_its_sweep(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gov, "REMOVAL_BATCH", 2)
    src = _drive_docs(w, *(f"Salary {n}" for n in range(5)))
    rule_id = w.rule(src, "title_contains", {"text": "salary"})

    def remove_rule() -> None:  # an admin's removal lands after the first batch
        row = dict(w.rules[-1], state="removed", value="{}", match_keys=[], version=w.version())
        w.rules.append(row)

    w.before["privacy remove"] = remove_rule
    tally, _ = _pass(w)
    assert len(w.removed()) == 2 and tally.behind
    assert rule_id not in w.detail(src).get("swept_rules", [])


def test_a_sweep_resumes_from_its_cursor(w: GovWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 3)
    src = _drive_docs(w, *(f"Salary {n}" for n in range(5)))
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _pass(w)
    assert len(w.removed()) == 3
    assert w.detail(src)["sweep_cursor"] == {rule_id: "https://drive/2"}
    _pass(w)
    assert len(w.removed()) == 5 and w.detail(src)["swept_rules"] == [rule_id]
    assert "sweep_cursor" not in w.detail(src) or w.detail(src)["sweep_cursor"] == {}


def test_a_sweep_scans_about_as_far_as_it_can_remove(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sweep scans the rest of the source on each visit while it can remove
    only the visit's share of what it finds."""
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 3)
    monkeypatch.setattr(source_rules, "STORED_PAGE", 2)
    monkeypatch.setattr(source_rules, "HOOK_PAGE", 2)
    src = _drive_docs(w, *(f"Salary {n}" for n in range(10)))
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _pass(w)
    assert len(w.removed()) == 3 and w.count("stored items") == 2
    assert w.detail(src)["sweep_cursor"] == {rule_id: "https://drive/2"}


def test_a_rule_removed_before_its_sweep_ends_leaves_no_cursor(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 3)
    src = _drive_docs(w, *(f"Salary {n}" for n in range(5)))
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    _pass(w)
    assert w.detail(src)["sweep_cursor"] == {rule_id: "https://drive/2"}
    w.rules.append(
        dict(w.rules[-1], state="removed", value="{}", match_keys=[], version=w.version())
    )
    _pass(w)
    assert w.detail(src)["sweep_cursor"] == {} and len(w.removed()) == 3


def test_a_stale_copy_a_turn_recorded_is_removed_and_its_entry_dropped(w: GovWorld) -> None:
    src = _drive_docs(w, "Roadmap", "Old title")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    w.row(src, swept_rules=[rule_id])
    w.sync[(ORG, NS, src.name)] = {
        "rule_stale": {"https://drive/1": rule_id, "https://gone": rule_id}
    }
    _pass(w)
    assert w.removed() == ["https://drive/1"]  # the head that is gone is dropped, not removed
    assert w.sync[(ORG, NS, src.name)]["rule_stale"] == {}


def test_a_copy_a_later_turn_wrote_at_a_noted_address_is_kept(w: GovWorld) -> None:
    """Fails when governance removes a copy a turn wrote at an address an earlier turn
    noted for the rule (a write it refused): the rule let the new copy through, so the
    write takes the note away. A note no write followed is still acted on."""
    src = _drive_docs(w, "Roadmap", "Plan")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    w.row(src, swept_rules=[rule_id])
    rules = source_rules.decoded(src, w.rules)[0]

    def turn(stale_before: dict[str, str]) -> source_gate.Gate:
        controls = Controls(src.source_id, 0, "all")
        return source_gate.Gate(
            src, controls, HeldSet({}, {}), NOW, {}, {}, rules=rules, stale_before=stale_before
        )

    refused = turn({})
    for n in (0, 1):  # each write refused, and the live copy noted
        uri = f"https://drive/{n}"
        meta = ItemMeta(item_id=f"d{n}", address=uri, item_type="", item_time=None, title="")
        refused.kept(rule_id, meta, prior={"source_uri": uri})
    written = turn(refused.kind_state(whole=False)["rule_stale"])
    written.wrote("https://drive/0")  # a later write the rule let through
    w.sync[(ORG, NS, src.name)] = written.kind_state(whole=False)
    _pass(w)
    assert w.removed() == ["https://drive/1"] and w.live(src) == ["https://drive/0"]
    assert w.sync[(ORG, NS, src.name)]["rule_stale"] == {}


def _two_stale_notes(w: GovWorld) -> tuple[KnowledgeSource, dict[str, str]]:
    """A source with a swept rule and two noted addresses: one holds its copy, the other
    holds no row."""
    src = _drive_docs(w, "Roadmap", "Old title")
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    w.row(src, swept_rules=[rule_id])
    stale = {"https://drive/1": rule_id, "https://gone": rule_id}
    w.sync[(ORG, NS, src.name)] = {"rule_stale": dict(stale)}
    return src, stale


def _no_head_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ClickHouse authority, where a head read fails the test."""

    async def document_heads(*_: Any, **__: Any) -> Any:
        raise AssertionError("a head read under the ClickHouse authority")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(documents, "document_heads", document_heads)


# The three arms are the forms of an address whose entry leaves with no removal: no row,
# a deleted row, and a live row without the tag of the source. Fails when the step drops
# the entry of one before it asks about the head of that address with the version of the
# row it read, or removes the other copy first.
@pytest.mark.parametrize(
    ("row", "version"),
    [(None, 0), (("deleted", True), 1), (("tags", ("source:elsewhere",)), 1)],
    ids=["no row", "a deleted row", "a live row without the tag of the source"],
)
def test_the_stale_copy_step_is_refused_before_it_drops_an_entry_whose_address_has_a_head_above_the_row_it_read(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch, row: tuple[str, Any] | None, version: int
) -> None:
    src, stale = _two_stale_notes(w)
    if row is not None:
        setattr(w.doc(src, "https://gone", 3, item_type="other_document"), *row)
    read = _head_read(monkeypatch, "https://gone", (ORG, NS))
    _, ctx = _pass(w)
    assert [f[:2] for f in ctx.failures] == [("source governance", "HeadUnpublished")]
    assert w.sync[(ORG, NS, src.name)]["rule_stale"] == stale and w.removed() == []
    assert read.reads == [{"https://gone": version}]


# Fails when a head read that fails is taken as no head: the entries stay as they were.
def test_the_stale_copy_step_drops_no_entry_when_its_head_read_fails(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, stale = _two_stale_notes(w)
    _unread_heads(monkeypatch)
    _, ctx = _pass(w)
    assert [f[:2] for f in ctx.failures] == [("source governance", "Unread")]
    assert w.sync[(ORG, NS, src.name)]["rule_stale"] == stale and w.removed() == []


# Fails when the step asks about an address it hands to the removal, which asks itself.
def test_a_stale_copy_step_that_drops_no_entry_without_a_removal_asks_about_no_head(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, _ = _two_stale_notes(w)
    del w.sync[(ORG, NS, src.name)]["rule_stale"]["https://gone"]
    read = _head_read(monkeypatch, "https://drive/1", (ORG, NS))
    _pass(w)
    assert w.removed() == ["https://drive/1"] and read.reads == []
    assert w.sync[(ORG, NS, src.name)]["rule_stale"] == {}


def test_under_the_clickhouse_authority_the_stale_copy_step_sends_no_head_read(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, _ = _two_stale_notes(w)
    _no_head_read(monkeypatch)
    _, ctx = _pass(w)
    assert ctx.failures == [] and w.removed() == ["https://drive/1"]
    assert w.sync[(ORG, NS, src.name)]["rule_stale"] == {}


def test_unreadable_rules_block_the_source_and_delete_nothing(w: GovWorld) -> None:
    src = _drive_docs(w, "Salary review")
    w.rule(src, "title_contains", {"text": "salary"})
    w.rules[-1]["kind"] = "future_kind"
    _pass(w)
    assert w.removals == [] and "exclusion_rules_unreadable" in w.detail(src)["blocked"]


# ---- store deletions (follow-the-store) ----


def _store_check_applied(w: GovWorld, src: KnowledgeSource, **kw: Any) -> None:
    """A `store_check` change that applied, its id in `unsettled`, and the controls it set."""
    w.change(
        src,
        "pc_7",
        state="applied",
        cause="store_check",
        next_={"follow_store": True, "check_id": "sc_1"},
        **kw,
    )
    w.retention(src, 0, follow_store=True)
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_7"])


def test_an_applied_store_check_change_removes_its_checks_candidates(w: GovWorld) -> None:
    src = w.source("board-calls")
    _store_check_applied(w, src)
    for uri in ("zoom://a", "zoom://b"):
        w.doc(src, uri, 90)
        w.store_candidate(src, uri, "sc_1")
    tally, _ = _pass(w)
    assert w.removed() == ["zoom://a", "zoom://b"] and tally.removed == 2
    assert {c["cause"] for c in w.removals} == {"store_deleted"}
    # The store answered each missing when asked: its lookup decided the removal.
    assert {c["decided"] for c in w.removals} == {Decided("lookup")}
    assert {c["change_id"] for c in w.removals} == {"sc_1"}
    assert ("removals where", "sc_1|board-calls") in w.sent
    assert w.store_states("sc_1") == {"zoom://a": "removed", "zoom://b": "removed"}
    assert w.cancelled == ["sc_1"] and "pc_7" not in w.cancelled
    assert w.detail(src)["unsettled"] == []
    assert {r["cause"] for r in w.recorded} == {"store_deleted"}


# Fails when a pass drains a confirmed check's candidates after `follow_store` went off:
# turning it off stops the removals not yet made.
def test_an_applied_store_check_change_removes_nothing_once_following_is_off(
    w: GovWorld,
) -> None:
    src = w.source("board-calls")
    _store_check_applied(w, src)
    w.retention(src, 0)  # turned off while its candidates were still draining
    for uri in ("zoom://a", "zoom://b"):
        w.doc(src, uri, 90)
        w.store_candidate(src, uri, "sc_1")
    _pass(w)
    assert w.removed() == [] and w.cancelled == ["sc_1"]
    assert w.store_states("sc_1") == {"zoom://a": "cancelled", "zoom://b": "cancelled"}
    assert w.detail(src)["unsettled"] == []
    assert all(s != "removals where" for s, _ in w.sent)


def test_a_turn_off_the_op_did_not_finish_is_cancelled_before_anything_is_removed(
    w: GovWorld,
) -> None:
    src = w.source("board-calls")
    follow = f"follow_store:{src.source_id}"
    w.retention(src, 0, follow_store=True)  # turned on again before a pass settled the off
    w.row(src, pass_at=_ago(minutes=1), unsettled=[follow, "sc_1"])
    for uri, change_id in (("zoom://a", follow), ("zoom://b", "sc_1")):
        w.doc(src, uri, 90)
        w.store_candidate(src, uri, change_id)
    _pass(w)
    assert w.removed() == [] and w.cancelled == [follow, "sc_1"]
    assert w.store_states(follow) == {"zoom://a": "cancelled"}
    assert w.store_states("sc_1") == {"zoom://b": "cancelled"}
    assert w.detail(src)["unsettled"] == []


def test_a_following_source_removes_its_own_follow_candidates_only(w: GovWorld) -> None:
    a = w.source("a", n=1)
    b = w.source("b", n=2)
    for src in (a, b):
        w.retention(src, 0, follow_store=True)
        w.doc(src, f"zoom://{src.name}/1", 90)
        w.store_candidate(src, f"zoom://{src.name}/1", f"follow_store:{src.source_id}")
    _pass(w)
    assert sorted(w.removed()) == ["zoom://a/1", "zoom://b/1"]
    reads = {what for s, what in w.sent if s == "removals where"}
    assert reads == {f"follow_store:{sid(1)}|a", f"follow_store:{sid(2)}|b"}


def test_a_source_that_stopped_following_leaves_the_others_candidates(w: GovWorld) -> None:
    a = w.source("a", n=1)
    b = w.source("b", n=2)
    w.retention(a, 0)
    w.retention(b, 0, follow_store=True)
    for src in (a, b):
        w.doc(src, f"zoom://{src.name}/1", 90)
        w.store_candidate(src, f"zoom://{src.name}/1", f"follow_store:{src.source_id}")
    _pass(w)
    assert w.removed() == ["zoom://b/1"]
    assert w.store_states(f"follow_store:{sid(1)}") == {"zoom://a/1": "candidate"}
    assert all(not what.endswith("|a") for s, what in w.sent if s == "removals where")


def test_a_held_store_deletion_is_deferred(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 0, follow_store=True)
    w.doc(src, "zoom://a", 90)
    w.store_candidate(src, "zoom://a", f"follow_store:{src.source_id}")
    w.held[NS] = HeldSet({"board-calls": ("h_1",)}, {})
    tally, _ = _pass(w)
    assert w.removed() == [] and tally.deferred == 1
    assert w.store_states(f"follow_store:{src.source_id}") == {"zoom://a": "deferred"}


# Fails when a listing that lost a large share of a following source's transcripts at
# once has them removed, or the hold is not counted on the source's row.
def test_follow_candidates_over_the_absent_share_are_held_and_counted(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_absent_share_max", 0.10)
    src = w.source("board-calls")
    w.retention(src, 0, follow_store=True)
    w.docs_of(src, 30, 90)
    follow = f"follow_store:{src.source_id}"
    for i in range(4):  # more than a tenth of 30
        w.store_candidate(src, f"zoom://board-calls/{i:05}", follow)
    _pass(w)
    assert w.removed() == [] and set(w.store_states(follow).values()) == {"candidate"}
    assert w.detail(src)["counts"]["store_deleted_held"] == 4
    # Three of 30 is within the share: removed, and the count goes back to 0.
    w.store = [r for r in w.store if r.source_uri != "zoom://board-calls/00003"]
    w.now += timedelta(minutes=15)  # a recheck
    _pass(w)
    assert sorted(w.removed()) == [f"zoom://board-calls/{i:05}" for i in range(3)]
    assert w.detail(src)["counts"]["store_deleted_held"] == 0


def test_a_source_under_the_guards_floor_removes_every_follow_candidate(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_absent_share_max", 0.10)
    src = w.source("board-calls")
    w.retention(src, 0, follow_store=True)
    w.docs_of(src, 10, 90)
    for i in range(5):
        w.store_candidate(src, f"zoom://board-calls/{i:05}", f"follow_store:{src.source_id}")
    _pass(w)
    assert len(w.removed()) == 5
    assert w.detail(src)["counts"]["store_deleted_held"] == 0


def test_a_copy_written_again_or_no_longer_the_sources_is_cancelled(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.retention(src, 0, follow_store=True)
    follow = f"follow_store:{src.source_id}"
    w.doc(src, "zoom://again", 90)
    w.store_candidate(src, "zoom://again", follow, doc_id="d-older")
    w.doc(src, "zoom://moved", 90).tags = ("source:elsewhere",)
    w.store_candidate(src, "zoom://moved", follow)
    w.doc(src, "zoom://gone", 90).deleted = True
    w.store_candidate(src, "zoom://gone", follow)
    _pass(w)
    assert w.store_states(follow) == {
        "zoom://again": "cancelled",
        "zoom://moved": "cancelled",
        "zoom://gone": "removed",  # the record closes; the head was deleted already
    }
    assert not w.docs["zoom://again"].deleted and not w.docs["zoom://moved"].deleted


def _written_again_beside_one_gone(w: GovWorld) -> tuple[KnowledgeSource, str]:
    """A following source with two candidates: one whose address holds a copy written
    again, which the step cancels, and one whose head is deleted, which it removes."""
    src = w.source("board-calls")
    w.retention(src, 0, follow_store=True)
    follow = f"follow_store:{src.source_id}"
    w.doc(src, "zoom://again", 90)
    w.store_candidate(src, "zoom://again", follow, doc_id="d-older")
    w.doc(src, "zoom://gone", 90).deleted = True
    w.store_candidate(src, "zoom://gone", follow)
    return src, follow


# Fails when the step cancels a candidate before it asks about the head of its address,
# or sends the removal of its batch first, or the pass writes its state update.
def test_the_store_step_is_refused_before_it_cancels_a_candidate_whose_address_has_a_head_above_the_row_it_read(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, follow = _written_again_beside_one_gone(w)
    read = _head_read(monkeypatch, "zoom://again", (ORG, NS))
    before = dict(w.detail(src))
    _, ctx = _pass(w)
    assert [f[:2] for f in ctx.failures] == [("source governance", "HeadUnpublished")]
    assert w.store_states(follow) == {"zoom://again": "candidate", "zoom://gone": "candidate"}
    assert w.removed() == [] and w.detail(src) == before
    assert read.reads == [{"zoom://again": 1}]


# Fails when a head read that fails is taken as no head: the candidates stay as they were.
def test_the_store_step_cancels_no_candidate_when_its_head_read_fails(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, follow = _written_again_beside_one_gone(w)
    _unread_heads(monkeypatch)
    _, ctx = _pass(w)
    assert [f[:2] for f in ctx.failures] == [("source governance", "Unread")]
    assert w.store_states(follow) == {"zoom://again": "candidate", "zoom://gone": "candidate"}
    assert w.removed() == []


# Fails when the step asks about an address it hands to the removal, which asks itself.
def test_a_store_batch_that_cancels_no_candidate_asks_about_no_head(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = w.source("board-calls")
    w.retention(src, 0, follow_store=True)
    w.doc(src, "zoom://a", 90)
    w.store_candidate(src, "zoom://a", f"follow_store:{src.source_id}")
    read = _head_read(monkeypatch, "zoom://a", (ORG, NS))
    _pass(w)
    assert w.removed() == ["zoom://a"] and read.reads == []


def test_under_the_clickhouse_authority_the_store_step_sends_no_head_read(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, follow = _written_again_beside_one_gone(w)
    _no_head_read(monkeypatch)
    _, ctx = _pass(w)
    assert ctx.failures == []
    assert w.store_states(follow) == {"zoom://again": "cancelled", "zoom://gone": "removed"}


def test_turning_following_off_between_batches_stops_the_leg(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gov, "REMOVAL_BATCH", 2)
    src = w.source("board-calls")
    w.retention(src, 0, follow_store=True)
    follow = f"follow_store:{src.source_id}"
    for i in range(4):
        w.doc(src, f"zoom://{i}", 90)
        w.store_candidate(src, f"zoom://{i}", follow)

    def off_at_the_next_batch() -> None:
        w.before["controls version"] = lambda: w.retention(src, 0)

    w.before["controls version"] = off_at_the_next_batch
    tally, _ = _pass(w)
    assert len(w.removed()) == 2 and tally.behind
    assert w.detail(src)["more"] is True
    assert sorted(w.store_states(follow).values()) == [
        "candidate",
        "candidate",
        "removed",
        "removed",
    ]


def test_a_cancelled_store_check_change_settles_by_its_own_id(w: GovWorld) -> None:
    src = w.source("board-calls")
    w.change(
        src,
        "pc_7",
        state="cancelled",
        cause="store_check",
        next_={"follow_store": True, "check_id": "sc_1"},
    )
    w.row(src, pass_at=_ago(minutes=1), unsettled=["pc_7"])
    w.doc(src, "zoom://a", 90)
    w.store_candidate(src, "zoom://a", "sc_1")
    _pass(w)
    assert w.cancelled == ["pc_7"] and w.removed() == []
    assert w.store_states("sc_1") == {"zoom://a": "candidate"}
    assert w.detail(src)["unsettled"] == []


def test_an_applied_store_check_change_waits_for_its_leg_until_it_is_old(
    w: GovWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 1)
    src = w.source("board-calls")
    _store_check_applied(w, src, changed_ago=timedelta(days=1))
    for uri in ("zoom://a", "zoom://b"):
        w.doc(src, uri, 90)
        w.store_candidate(src, uri, "sc_1")
    tally, _ = _pass(w)
    assert tally.behind and w.cancelled == [] and w.detail(src)["unsettled"] == ["pc_7"]
    w.changes.clear()
    _store_check_applied(w, src, changed_ago=timedelta(days=8, hours=12))
    _pass(w)
    assert w.cancelled == ["sc_1"] and w.detail(src)["unsettled"] == []


# ---- the item time ----

_CREATED, _MODIFIED = "2026-11-04T10:00:00+00:00", "2026-11-04T11:15:00+00:00"


def test_the_kinds_dated_by_creation_are_the_ones_the_kinds_declare() -> None:
    """Fails when a kind's default date moves in one list and not the other: search would
    date its copies by creation while retention dates them by modification."""
    assert lineage.CREATED_DATE_KINDS == kinds.created_date_kinds()


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"source_kind": "recording", "source_created_at": _CREATED}, _CREATED),
        ({"source_kind": "recording"}, _MODIFIED),
        ({"source_kind": "recording", "source_created_at": "not a date"}, _MODIFIED),
        ({"source_kind": "recording", "source_created_at": "2100-01-01T00:00:00+00:00"}, _MODIFIED),
        ({"source_kind": "gdrive", "source_created_at": _CREATED}, _MODIFIED),
        ({"source_created_at": _CREATED}, _MODIFIED),
        ({"source_kind": ["recording"], "source_created_at": _CREATED}, _MODIFIED),
        ({"source_kind": {"recording": 1}, "source_created_at": _CREATED}, _MODIFIED),
    ],
    ids=[
        "recording",
        "recording-no-creation",
        "unreadable",
        "out-of-range",
        "gdrive",
        "no-kind",
        "kind-a-list",
        "kind-an-object",
    ],
)
def test_a_recording_copy_dates_by_its_creation_and_every_other_by_its_modification(
    metadata: dict[str, Any], expected: str
) -> None:
    item = lineage.item_time_of(metadata | {"source_modified_at": _MODIFIED})
    assert item == datetime.fromisoformat(expected)
