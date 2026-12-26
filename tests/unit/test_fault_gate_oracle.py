"""The fault gate's oracle on synthetic ledgers and store snapshots: one case per violation,
each failing with the request named, and the clean shapes that must pass. Under
ClickHouse-only the oracle judges one store: every read as under the Postgres authority, and
in place of the two stores' reconciliation, the replicas against each other."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from scripts.gates.fault_gate import plant_writes
from scripts.gates.testsupport.fault_gate.oracle import (
    Erasure,
    Find,
    Hit,
    Ident,
    Read,
    ReadBack,
    Released,
    Report,
    Snapshot,
    VectorRow,
    Write,
    judge,
    judge_rung,
    request_ref,
    rung_writes,
    settle,
    unfound,
)

A = "fg-a"
NS = "ns-1"


def _ident(key: str, *, org: str = A, user: str = "u-1", session: str = "s-1") -> Ident:
    return (org, NS, "fg", user, session, key)


def _set(n: int, key: str, *, at: float = 10.0, version: int | None = None, **kw: object) -> Write:
    base = {
        "op": "memory.set",
        "org": A,
        "namespace": NS,
        "key": key,
        "sentinel": f"fg:{A}:{n}",
        "user_id": "u-1",
        "session_id": "s-1",
        "sent": at,
        "answered": at + 0.1,
        "version": n * 100 if version is None else version,
        "memory_id": f"m-{n}",
    }
    base.update(kw)
    return Write(id=n, **base)  # type: ignore[arg-type]


@dataclass
class World:
    writes: list[Write] = field(default_factory=list)
    reads: list[Read] = field(default_factory=list)
    erasures: list[Erasure] = field(default_factory=list)
    readback: dict[Ident, ReadBack] = field(default_factory=dict)
    docs: dict[tuple[str, str, str], ReadBack] = field(default_factory=dict)
    snapshot: Snapshot = field(default_factory=Snapshot)
    released: list[Released] = field(default_factory=list)
    two_stores: bool = True

    def stored(self, w: Write, **kw: object) -> None:
        """`w` read back as written, and held by both stores."""
        rb = ReadBack(True, w.version, w.memory_id, w.row_status, (w.sentinel,))
        self.readback[w.ident()] = replace(rb, **kw)  # type: ignore[arg-type]
        head = (w.memory_id, w.version, False)
        self.snapshot.pg_heads[w.ident()] = head
        for replica in range(2):
            self.snapshot.ch_heads[replica][w.ident()] = head
            self.snapshot.ch_embeddings[replica][w.ident()] = (w.version, 1024)
        self.snapshot.present.add(w.sentinel)

    def head(self, ident: Ident, head: tuple[str, int, bool] | None) -> None:
        """Postgres and both replicas hold `head` at `ident`, or no row."""
        for heads in (self.snapshot.pg_heads, *self.snapshot.ch_heads):
            if head is None:
                heads.pop(ident, None)
            else:
                heads[ident] = head

    def judge(self) -> Report:
        return judge(
            self.writes,
            self.reads,
            self.erasures,
            self.readback,
            self.docs,
            self.snapshot,
            set(),
            self.released,
            two_stores=self.two_stores,
        )


def _world() -> World:
    world = World(snapshot=Snapshot(ch_heads=[{}, {}], ch_embeddings=[{}, {}], ch_docs=[{}, {}]))
    for n, key in ((1, "k-1"), (2, "k-2")):
        w = _set(n, key)
        world.writes.append(w)
        world.stored(w)
    return world


def _fails(world: World, invariant: str, ref: str) -> None:
    report = world.judge()
    assert report.violations, "the oracle passed a violation"
    assert any(v.invariant == invariant and ref in v.ref for v in report.violations), [
        str(v) for v in report.violations
    ]


def _passes(world: World) -> None:
    report = world.judge()
    assert not report.violations, [str(v) for v in report.violations]


def test_a_clean_ledger_passes() -> None:
    _passes(_world())


def test_an_acknowledged_write_missing_fails() -> None:
    world = _world()
    world.readback[_ident("k-1")] = ReadBack(False)
    _fails(world, "I1", "request 1")


def test_an_acknowledged_delete_reads_back_gone_and_live_fails() -> None:
    """A delete answers its tombstone's version, the key's last."""
    world = _world()
    world.writes.append(_set(3, "k-1", at=20.0, op="memory.delete", sentinel=""))
    world.readback[_ident("k-1")] = ReadBack(False)
    world.head(_ident("k-1"), ("m-1", 300, True))
    _passes(world)
    world.readback[_ident("k-1")] = ReadBack(True, 300, "m-1", "active", ("fg:fg-a:1",))
    _fails(world, "I1", "request 3")


def _pending(n: int, key: str, at: float) -> Write:
    """A write answered 503 PUBLICATION_PENDING with `committed: true`: no version."""
    return _set(
        n,
        key,
        at=at,
        answered=at + 60.0,
        version=0,
        memory_id="",
        status=503,
        code="PUBLICATION_PENDING",
        committed=True,
    )


def test_a_pending_write_holds_its_key_at_a_version_it_never_answered() -> None:
    """A versioned write, then a pending one: the head the pending write made is a later
    version than any answered, and it must be the one read back."""
    world = _world()
    first = _set(3, "k-3", at=10.0, version=10_050_000_000)
    pending = _pending(4, "k-3", at=20.0)
    world.writes += [first, pending]
    world.stored(first)
    world.stored(pending, version=20_050_000_000)
    _passes(world)
    world.stored(first)
    _fails(world, "I1", "request 4")


def test_a_pending_write_still_open_may_follow_the_last_answered_version() -> None:
    world = _world()
    pending = _pending(3, "k-3", at=9.9)
    last = _set(4, "k-3", at=10.0, version=10_050_000_000)
    world.writes += [pending, last]
    world.stored(last)
    _passes(world)
    world.stored(pending, version=10_100_000_000)
    _passes(world)
    world.readback[_ident("k-3")] = ReadBack(True, 10_200_000_000, "x", "", ("fg:fg-a:9",))
    _fails(world, "I1", "request 4")


@pytest.mark.parametrize("last_pending", [False, True])
@pytest.mark.parametrize("kind", ["timed out", "pending"])
def test_an_open_write_read_back_below_the_last_writes_version_landed_first(
    kind: str, last_pending: bool
) -> None:
    """A write still open when the last one was sent replaced it only at a later version, or
    for a pending last one, one drawn after its send: below it, the open write landed first
    and the acknowledged write is lost."""
    world = _world()
    if kind == "pending":
        slow = _pending(3, "k-3", at=0.0)
    else:
        slow = _set(3, "k-3", at=0.0, answered=60.0, status=0, version=0, memory_id="")
    last = _set(4, "k-3", at=50.0, version=50_050_000_000)
    if last_pending:
        last = _pending(4, "k-3", at=50.0)
    world.writes += [slow, last]
    world.stored(last, version=50_050_000_000)
    _passes(world)
    world.stored(slow, version=55_000_000_000)
    _passes(world)
    world.stored(slow, version=10_000_000_000)
    _fails(world, "I1", "request 4")


def test_an_open_delete_explains_a_key_tombstoned_after_the_last_version() -> None:
    """memory.bulk_get reports a deleted key as missing: its Postgres head gives the
    tombstone's version, and a key with no head lost its last write."""
    world = _world()
    last = _set(3, "k-3", at=50.0, version=50_050_000_000)
    world.writes.append(last)
    world.stored(last)
    world.readback[_ident("k-3")] = ReadBack(False)
    world.head(_ident("k-3"), ("m-3", 60_000_000_000, True))
    _fails(world, "I1", "request 3")
    timed_out = _set(
        4, "k-3", at=5.0, answered=65.0, op="memory.delete", sentinel="", status=0, version=0
    )
    world.writes.append(timed_out)
    _passes(world)
    world.head(_ident("k-3"), None)
    _fails(world, "I1", "request 3")
    world.head(_ident("k-3"), ("m-3", 10_000_000_000, True))
    _fails(world, "I1", "request 3")


def test_a_rung_reads_by_key_the_head_of_a_key_gone_under_an_open_delete() -> None:
    """At a rung the stores agree, so no partition's heads are read: I1 takes the Postgres
    head read by key of each key memory.bulk_get did not find. A tombstone below the last
    version fails, as does no row."""
    world = _world()
    world.snapshot = Snapshot(ch_heads=[{}, {}], ch_embeddings=[{}, {}], ch_docs=[{}, {}])
    last = _set(3, "k-3", at=50.0, version=50_050_000_000)
    timed_out = _set(
        4, "k-3", at=5.0, answered=65.0, op="memory.delete", sentinel="", status=0, version=0
    )
    world.writes += [last, timed_out]
    world.readback[_ident("k-3")] = ReadBack(False)
    assert unfound(world.writes, world.readback) == [_ident("k-3")]

    def violations(head: tuple[str, int, bool] | None) -> list[str]:
        world.snapshot.key_heads = {_ident("k-3"): head} if head else {}
        report = judge_rung(
            world.writes,
            world.writes,
            world.reads,
            world.erasures,
            world.readback,
            world.docs,
            world.snapshot,
        )
        return [str(v) for v in report.violations]

    assert any("I1 request 3" in v for v in violations(("m-3", 10_000_000_000, True)))
    assert violations(("m-3", 60_000_000_000, True)) == []
    assert any("I1 request 3" in v for v in violations(None))


def test_a_document_holds_any_revision_still_open_when_the_last_was_sent() -> None:
    """A document answers no version: a pending revision sent first may commit last."""
    world = _world()
    uri = "https://docs.example.com/fg-a/ns-1/k-1"

    def doc(n: int, sent: float, answered: float) -> Write:
        return Write(n, "knowledge.upsert", A, NS, uri, f"fg:{A}:{n}", sent=sent, answered=answered)

    slow, fast = doc(30, 10.0, 70.0), doc(31, 20.0, 20.2)
    slow.status, slow.code, slow.committed = 503, "PUBLICATION_PENDING", True
    world.writes += [slow, fast]
    world.docs[(A, NS, uri)] = ReadBack(True, sentinels=(slow.sentinel,))
    _passes(world)
    world.docs[(A, NS, uri)] = ReadBack(True, sentinels=(fast.sentinel,))
    _passes(world)
    world.writes.append(doc(32, 80.0, 80.3))
    _fails(world, "I1", "request 32")


def test_a_turn_that_stored_nothing_is_no_write() -> None:
    """conversation.append answers `stored: false` in a namespace that records none."""
    world = _world()
    turn = _set(20, "turn-20", op="conversation.append", version=0, memory_id="", stored=False)
    world.writes.append(turn)
    _passes(world)
    turn.stored = True
    _fails(world, "I1", "request 20")


def test_a_version_gone_back_fails() -> None:
    world = _world()
    later = _set(3, "k-1", at=20.0)
    world.writes.append(later)
    _fails(world, "I1", "request 3")


def test_a_merge_whose_content_is_not_at_its_key_fails_and_one_found_there_passes() -> None:
    world = _world()
    merge = _set(3, "k-9", at=20.0, verdict="merge", merged_into="k-2", version=0, memory_id="")
    world.writes.append(merge)
    _fails(world, "I1", "request 3")
    world.readback[_ident("k-2")] = replace(
        world.readback[_ident("k-2")], sentinels=("fg:fg-a:2", merge.sentinel)
    )
    _passes(world)


def test_a_duplicate_read_back_under_another_status_fails() -> None:
    world = _world()
    dup = _set(3, "k-3", at=20.0, row_status="duplicate")
    world.writes.append(dup)
    world.stored(dup, status="active")
    _fails(world, "I1", "request 3")
    world.stored(dup)
    _passes(world)


def _bulk(world: World, request: int, keys: list[str], **kw: Any) -> list[Write]:
    entries = []
    for i, key in enumerate(keys):
        n = request * 10 + i
        entry = _set(n, key, at=30.0, op="memory.bulk_set", request=request, **kw)
        entries.append(entry)
    world.writes += entries
    return entries


def test_an_unknown_outcome_half_present_fails_and_wholly_either_way_passes() -> None:
    world = _world()
    entries = _bulk(world, 7, ["k-5", "k-6"], status=0, version=0, memory_id="")
    _passes(world)  # wholly absent
    for e in entries:
        world.readback[e.ident()] = ReadBack(True, 999, "x", "", (e.sentinel,))
    world.snapshot.pg_heads.clear()
    world.snapshot.ch_heads = [{}, {}]
    world.snapshot.ch_embeddings = [{}, {}]
    for w in world.writes[:2]:
        world.stored(w)
    report = world.judge()
    assert not [v for v in report.violations if v.invariant == "I1"]  # wholly present
    world.readback[entries[1].ident()] = ReadBack(False)
    _fails(world, "I1", "request 7")


def test_an_acknowledged_bulk_entry_missing_at_its_key_fails() -> None:
    world = _world()
    (entry,) = _bulk(world, 8, ["k-7"])
    _fails(world, "I1", "request 8")
    world.stored(entry)
    _passes(world)


def test_skipped_bulk_entries_are_no_writes() -> None:
    world = _world()
    _bulk(world, 8, ["k-7"], version=0, memory_id="", verdict="pinned", lists=("skipped_pinned",))
    _passes(world)


def test_a_bulk_identity_duplicate_or_merge_is_read_at_its_keeper() -> None:
    world = _world()
    (dup,) = _bulk(world, 9, ["k-8"], version=0, memory_id="", keeper="k-1")
    _fails(world, "I1", "request 9")
    rb = world.readback[_ident("k-1")]
    world.readback[_ident("k-1")] = replace(rb, sentinels=(*rb.sentinels, dup.sentinel))
    _passes(world)
    (merged,) = _bulk(
        world, 11, ["k-9"], version=0, memory_id="", lists=("merged",), peers=("k-2", "k-1")
    )
    _fails(world, "I1", "request 11")
    rb = world.readback[_ident("k-2")]
    world.readback[_ident("k-2")] = replace(rb, sentinels=(*rb.sentinels, merged.sentinel))
    _passes(world)


def test_the_self_checks_lost_write_is_of_a_key_no_other_write_wrote() -> None:
    """The oracle names the newest write of a key, so the self-check plants at a key the
    workload never wrote again: planted at the first entry, its loss would name the later
    memory.set."""
    world = _world()
    first, other = _bulk(world, 12, ["k-10", "k-11"])
    again = _set(130, "k-10", at=40.0)
    world.writes.append(again)
    (last,) = _bulk(world, 14, ["k-12"])
    for w in (first, other, again, last):
        world.stored(w)
    erased = Erasure(50, "user_id", A, "u-2", t_send=100.0)
    assert plant_writes(world.writes, erased) == (other, last)
    world.readback[first.ident()] = ReadBack(False)
    report = world.judge()
    assert [v.ref for v in report.violations] == [request_ref(again)]
    world.stored(again)
    world.readback[other.ident()] = ReadBack(False)
    report = world.judge()
    assert [v.ref for v in report.violations] == [request_ref(other)]


@pytest.mark.parametrize("replica", [0, 1])
def test_a_head_clickhouse_lacks_or_holds_at_another_version_fails(replica: int) -> None:
    world = _world()
    del world.snapshot.ch_heads[replica][_ident("k-1")]
    _fails(world, "R", "fg-a/ns-1/fg/u-1/s-1/k-1")
    world = _world()
    world.snapshot.ch_heads[replica][_ident("k-2")] = ("m-2", 1, False)
    _fails(world, "R", "k-2")


def test_a_live_head_without_its_search_document_fails() -> None:
    world = _world()
    world.snapshot.ch_embeddings[1][_ident("k-1")] = (100, 0)
    _fails(world, "R", "k-1")


def test_a_mirror_mismatch_and_a_document_off_its_head_fail() -> None:
    world = _world()
    world.snapshot.mirror_mismatches.append("loom.namespaces fg-a/ns-9: missing on replica 2")
    _fails(world, "R", "mirror")
    world = _world()
    world.snapshot.pg_docs[(A, NS, "doc-1")] = 5
    world.snapshot.ch_docs[0][(A, NS, "doc-1")] = 5
    world.snapshot.ch_docs[1][(A, NS, "doc-1")] = 4
    _fails(world, "R", "doc-1")


def _erased(world: World, **kw: object) -> Erasure:
    base = {
        "id": 50,
        "scope_type": "user_id",
        "org": A,
        "value": "u-1",
        "t_send": 100.0,
        "t_done": 120.0,
        "state": "completed",
    }
    base.update(kw)
    e = Erasure(**base)  # type: ignore[arg-type]
    world.erasures.append(e)
    for w in world.writes:
        if e.covers(w):
            world.readback[w.ident()] = ReadBack(False)
            world.snapshot.pg_heads.pop(w.ident(), None)
            for replica in range(2):
                world.snapshot.ch_heads[replica].pop(w.ident(), None)
    world.snapshot.census["user_id"] = ["loom.memory", "pg:loom.memory_current", "pg:loom.jobs"]
    world.snapshot.census["session"] = ["loom.conversations", "pg:loom.conversation_threads"]
    return e


def test_a_covered_sentinel_served_after_t_done_fails() -> None:
    world = _world()
    _erased(world)
    hit = Hit(A, NS, "k-1", 100, ("fg:fg-a:1",), user_id="u-1", session_id="s-1")
    world.reads.append(Read(60, "memory.search", A, 130.0, 130.5, hits=(hit,)))
    _fails(world, "I2", "request 60")


def test_a_covered_sentinel_served_from_a_row_outside_the_scope_is_a_copy() -> None:
    """A document stored under no user holds a user's text; a user erasure leaves it."""
    world = _world()
    _erased(world)
    doc = Hit(A, NS, "https://docs.example.com/fg-a/ns-1/k-9", 0, ("fg:fg-a:1",))
    world.reads.append(Read(60, "knowledge.search", A, 130.0, 130.5, hits=(doc,)))
    _passes(world)


def test_residue_in_a_quiet_scope_fails() -> None:
    world = _world()
    _erased(world)
    world.snapshot.residue["erasure 50"] = {"loom.memory": 2}
    _fails(world, "I2", "erasure 50")


@pytest.mark.parametrize(
    ("store", "table"), [("postgres", "pg:loom.memory_current"), ("postgres", "pg:loom.jobs")]
)
def test_a_covered_sentinel_in_a_sealed_or_plain_postgres_table_fails(
    store: str, table: str
) -> None:
    world = _world()
    _erased(world)
    row = {"org": A, "namespace": NS, "user_id": "u-1"}
    world.snapshot.finds.append(Find(store, table, "fg:fg-a:1", row))
    _fails(world, "I2", "request 1")


def test_a_vector_row_of_a_covered_write_fails() -> None:
    world = _world()
    _erased(world)
    row = {"org": A, "namespace": NS, "user_id": "u-1"}
    world.snapshot.vectors.append(VectorRow("postgres", "pg:loom.memory_current", row, "m-1", 100))
    _fails(world, "I2", "request 1")


def test_an_unreadable_sealed_row_in_a_plain_table_fails() -> None:
    world = _world()
    world.snapshot.unreadable.append("pg:loom.jobs fg-a/7")
    _fails(world, "I2", "pg:loom.jobs")


def _session(world: World, at: float) -> Write:
    turn = _set(
        20, "thread-1", at=at, op="conversation.append", version=0, memory_id="", session_id="s-1"
    )
    world.writes.append(turn)
    world.snapshot.present.add(turn.sentinel)
    scope = json.dumps({"namespace": NS, "session_id": "s-1"})
    _erased(world, id=51, scope_type="session", value=scope)
    return turn


def test_a_session_turn_left_in_its_thread_fails() -> None:
    """A conversation table names the session by `thread_id`."""
    world = _world()
    turn = _session(world, 50.0)
    row = {"org": A, "namespace": NS, "agent": "fg", "user_id": "u-1", "thread_id": "s-1"}
    world.snapshot.finds.append(Find("clickhouse", "loom.conversations", turn.sentinel, row))
    _fails(world, "I2", "request 20")


def test_a_session_turn_extracted_after_t_done_fails_and_before_t_send_is_reported() -> None:
    world = _world()
    turn = _session(world, 50.0)
    memory_row = {"org": A, "namespace": NS, "user_id": "u-1", "session_id": "-"}
    world.snapshot.finds.append(Find("clickhouse", "loom.memory", turn.sentinel, memory_row, 60))
    report = world.judge()
    assert not report.violations and report.derived == {"session:loom.memory": 1}
    world.snapshot.finds[0].written_at = 130.0
    _fails(world, "I2", "request 20")


def test_a_speaker_line_in_a_meeting_summary_is_reported_not_gated() -> None:
    world = _world()
    line = Write(30, "meeting", A, NS, "zoom://m-1", "fg:fg-a:30", speaker="Ada")
    other = Write(31, "meeting", A, NS, "zoom://m-1", "fg:fg-a:31", speaker="Bo")
    world.writes += [line, other]
    world.docs[(A, NS, "zoom://m-1")] = ReadBack(True, 2, sentinels=(other.sentinel,))
    _erased(world, id=52, scope_type="speaker", value="Ada", meetings=("zoom://m-1",))
    world.snapshot.census["speaker"] = ["loom.documents"]
    summary = {"org": A, "namespace": NS, "source_uri": "summary://m-1"}
    world.snapshot.finds.append(Find("clickhouse", "loom.summaries", line.sentinel, summary))
    report = world.judge()
    assert not report.violations and report.derived == {"speaker:loom.summaries": 1}
    world.docs[(A, NS, "zoom://m-1")] = ReadBack(True, 2, sentinels=())
    _fails(world, "I1", "request 31")  # the other speaker's line is kept


def test_a_contended_saga_failed_for_good_fails() -> None:
    world = _world()
    _erased(world, contended=True, t_stop=110.0, state="failed", failure_reason="residue")
    _fails(world, "I2", "erasure 50")


def test_another_orgs_sentinel_in_a_result_fails() -> None:
    world = _world()
    hit = Hit(A, NS, "k-1", 100, ("fg:fg-b:7",))
    world.reads.append(Read(61, "memory.search", A, 20.0, 20.4, hits=(hit,)))
    _fails(world, "I3", "request 61")


def test_overlapping_and_contended_writes_pass_present_or_absent() -> None:
    world = _world()
    overlapping = _set(3, "k-3", at=99.9, user_id="u-1")
    before_stop = _set(4, "k-4", at=105.0, user_id="u-1")
    after_done = _set(5, "k-5", at=130.0, user_id="u-1")
    world.writes += [overlapping, before_stop, after_done]
    world.stored(after_done)
    _erased(world, contended=True, t_stop=110.0)
    world.readback[overlapping.ident()] = ReadBack(False)
    _passes(world)
    world.stored(overlapping)
    world.stored(before_stop)
    world.stored(after_done)
    _passes(world)
    world.readback[after_done.ident()] = ReadBack(False)
    _fails(world, "I1", "request 5")


def test_search_reads_that_answered_503_or_reported_a_shortfall_pass() -> None:
    world = _world()
    stale = Hit(A, NS, "k-1", 1, ("fg:fg-a:1",), user_id="u-1", session_id="s-1")
    world.reads += [
        Read(62, "memory.search", A, 50.0, 50.2, status=503, code="PROJECTION_BEHIND"),
        Read(63, "memory.search", A, 50.0, 50.2, hits=(stale,), short=True),
    ]
    _passes(world)
    world.reads.append(Read(64, "memory.search", A, 50.0, 50.2, hits=(stale,)))
    _fails(world, "I1", "request 64")


@pytest.mark.parametrize("op", ["memory.get", "memory.history"])
def test_a_current_get_or_history_answering_an_older_version_fails(op: str) -> None:
    world = _world()
    older = Hit(A, NS, "k-1", 50, ("fg:fg-a:1",))
    world.reads.append(Read(65, op, A, 50.0, 50.2, hits=(older,), asked=_ident("k-1")))
    _fails(world, "I1", "request 65")
    world.reads[-1] = Read(
        65, op, A, 50.0, 50.2, hits=(replace(older, version=100),), asked=_ident("k-1")
    )
    _passes(world)


def test_a_pending_write_leaves_a_read_bound_by_the_last_answered_version() -> None:
    """A pending write names no version: a read after it still answers at least the version
    acknowledged before it began."""
    world = _world()
    first = _set(3, "k-3", at=10.0, version=10_050_000_000)
    pending = _pending(4, "k-3", at=20.0)
    world.writes += [first, pending]
    world.stored(pending, version=20_050_000_000)
    hit = Hit(A, NS, "k-3", 5_000_000_000, (first.sentinel,))
    world.reads.append(Read(66, "memory.get", A, 90.0, 90.2, hits=(hit,), asked=_ident("k-3")))
    _fails(world, "I1", "request 66")
    world.reads[-1].hits = (replace(hit, version=20_050_000_000, sentinels=(pending.sentinel,)),)
    _passes(world)


def test_a_get_finding_nothing_after_a_delete_that_may_follow_the_last_version_passes() -> None:
    """A pending delete names no version, so one still open when the last version was
    written may have removed the key; so may one sent while the read ran."""
    world = _world()
    first = _set(3, "k-3", at=10.0, version=10_050_000_000)
    world.writes.append(first)
    world.reads.append(Read(67, "memory.get", A, 90.0, 90.2, found=False, asked=_ident("k-3")))
    world.stored(first)
    _fails(world, "I1", "request 67")
    pending = replace(_pending(4, "k-3", at=20.0), op="memory.delete", sentinel="")
    world.writes.append(pending)
    world.readback[_ident("k-3")] = ReadBack(False)
    _passes(world)
    during = _set(5, "k-3", at=90.1, op="memory.delete", sentinel="", version=90_150_000_000)
    world.writes[-1] = during
    _passes(world)


def test_a_stale_terms_fenced_write_that_lands_fails() -> None:
    world = _world()
    fenced = (
        "UPDATE loom.erasure_ledger SET x = 1 WHERE ($1::boolean OR EXISTS (SELECT 1 FROM "
        "loom.leases WHERE name = 'workers_supervisor' AND token = $2::bigint FOR KEY SHARE))"
    )
    world.released.append(Released(fenced, "UPDATE 0"))
    world.released.append(Released("SELECT 1", "SELECT 1"))
    _passes(world)
    world.released.append(Released(fenced, "UPDATE 2"))
    _fails(world, "F6", "UPDATE loom.erasure_ledger")


def _clickhouse_only() -> World:
    """A ClickHouse-only world: two replicas holding the same rows, no Postgres heads."""
    world = _world()
    world.two_stores = False
    world.snapshot.pg_heads.clear()
    return world


def test_one_store_has_no_reconciliation() -> None:
    """Under ClickHouse-only the replicas hold heads Postgres never had: no Postgres R."""
    world = _clickhouse_only()
    _passes(world)
    world.two_stores = True
    _fails(world, "R", "k-1")


def test_clickhouse_only_reads_see_every_write_acknowledged_before_them() -> None:
    """Every server reads replica 1, so a read gets no replication window."""
    world = _clickhouse_only()
    older = Hit(A, NS, "k-1", 50, ("fg:fg-a:1",))
    world.reads.append(Read(70, "memory.get", A, 10.2, 10.4, hits=(older,), asked=_ident("k-1")))
    _fails(world, "I1", "request 70")
    world.reads[-1] = replace(world.reads[-1], sent=10.05)
    _passes(world)


def test_clickhouse_only_reads_an_open_deletes_tombstone_on_replica_1() -> None:
    """With no Postgres head, replica 1's head gives the tombstone's version: every write
    lands there. Replica 2, still at the last write, fails R alone."""
    world = _clickhouse_only()
    last = _set(3, "k-3", at=50.0, version=50_050_000_000)
    timed_out = _set(
        4, "k-3", at=5.0, answered=65.0, op="memory.delete", sentinel="", status=0, version=0
    )
    world.writes += [last, timed_out]
    world.stored(last)
    world.snapshot.pg_heads.clear()
    world.readback[_ident("k-3")] = ReadBack(False)
    heads = world.snapshot.ch_heads
    heads[0][_ident("k-3")] = ("m-3", 60_000_000_000, True)
    report = world.judge()
    assert [(v.invariant, v.ref) for v in report.violations] == [("R", "/".join(_ident("k-3")))]
    heads[0][_ident("k-3")] = heads[1][_ident("k-3")]
    _fails(world, "I1", "request 3")


@pytest.mark.parametrize("held", ["missing", "older"])
def test_a_head_replica_2_lacks_or_holds_at_another_version_fails(held: str) -> None:
    """A write lost or diverged on the replica no server reads fails R alone: I1 reads
    replica 1."""
    world = _clickhouse_only()
    if held == "missing":
        del world.snapshot.ch_heads[1][_ident("k-1")]
    else:
        world.snapshot.ch_heads[1][_ident("k-1")] = ("m-1", 50, False)
    report = world.judge()
    assert [(v.invariant, v.ref) for v in report.violations] == [("R", "/".join(_ident("k-1")))]
    assert "on replica 2" in report.violations[0].detail


def test_a_search_document_or_document_replica_2_lacks_fails() -> None:
    world = _clickhouse_only()
    del world.snapshot.ch_embeddings[1][_ident("k-2")]
    _fails(world, "R", "k-2")
    world = _clickhouse_only()
    doc = _set(3, "doc-1", op="knowledge.upsert", version=5, memory_id="")
    world.writes.append(doc)
    world.docs[(A, NS, "doc-1")] = ReadBack(True, 5, "", "", (doc.sentinel,))
    world.snapshot.ch_docs[0][(A, NS, "doc-1")] = 5
    _fails(world, "R", "doc-1")
    world.snapshot.ch_docs[1][(A, NS, "doc-1")] = 5
    _passes(world)


def _stub_then_fill(world: World) -> list[Snapshot]:
    """The reads `settle` takes of `world`'s replicas, k-1's search document written twice
    while the gate reads: its stub lands between replica 1's read and replica 2's, its fill
    between them in the next read. Replica 2 lost k-2's head; from the second read on, both
    hold k-1's head at a later version."""
    fill, lost = _ident("k-1"), _ident("k-2")
    del world.snapshot.ch_heads[1][lost]
    reads: list[Snapshot] = []
    stages: list[tuple[tuple[int, int] | None, tuple[int, int]]] = [
        (None, (100, 0)),
        ((100, 0), (100, 1024)),
        ((100, 1024), (100, 1024)),
    ]
    for n, docs in enumerate(stages):
        snap = deepcopy(world.snapshot)
        for rows, doc in zip(snap.ch_embeddings, docs, strict=True):
            if doc is None:
                del rows[fill]
            else:
                rows[fill] = doc
        if n:
            for heads in snap.ch_heads:
                heads[fill] = ("m-1", 900, False)
        reads.append(snap)
    return reads


def _reader(reads: list[Snapshot]) -> tuple[Callable[[Snapshot], None], list[Snapshot]]:
    """A `read` for `settle` that serves `reads` in turn, and the list of those it served."""
    served: list[Snapshot] = []

    def read(snap: Snapshot) -> None:
        later = reads[len(served)]
        snap.ch_heads[:] = deepcopy(later.ch_heads)
        snap.ch_embeddings[:] = deepcopy(later.ch_embeddings)
        snap.ch_docs[:] = deepcopy(later.ch_docs)
        served.append(later)

    return read, served


def test_a_key_written_during_two_reads_in_a_row_settles_and_a_lost_head_does_not() -> None:
    """Workers still run while the gate reads, so a key's search document can differ
    between the replicas in two reads in a row. The third read settles it; a head replica
    2 lost differs in every read, and a key both held alike keeps its first read."""
    world = _clickhouse_only()
    read, served = _reader(_stub_then_fill(world))
    settle(world.snapshot, read)
    assert len(served) == 3
    report = world.judge()
    assert [(v.invariant, v.ref) for v in report.violations] == [("R", "/".join(_ident("k-2")))]
    assert world.snapshot.ch_heads[1][_ident("k-1")] == ("m-1", 100, False)
    assert world.snapshot.ch_embeddings[0][_ident("k-1")] == (100, 1024)
    # Two reads leave the second write between the replicas' reads.
    world = _clickhouse_only()
    read, _ = _reader(_stub_then_fill(world))
    settle(world.snapshot, read, passes=2)
    _fails(world, "R", "/".join(_ident("k-1")))


def test_replicas_that_agree_are_read_once() -> None:
    world = _clickhouse_only()
    read, served = _reader([deepcopy(world.snapshot)] * 3)
    settle(world.snapshot, read)
    assert len(served) == 1
    _passes(world)


def test_rows_the_workload_did_not_write_are_not_compared() -> None:
    """R compares the keys and documents the workload wrote alone."""
    world = _clickhouse_only()
    world.snapshot.ch_heads[0][_ident("extracted")] = ("m-9", 900, False)
    world.snapshot.ch_docs[0][(A, NS, "summary")] = 2
    _passes(world)


def test_a_rung_judges_the_seeded_keys_and_the_writes_acknowledged_near_a_fault() -> None:
    """Seeded by 10 s, a fault at 200 s: a key written outside both is not judged, and a
    later write of a judged key or of the key a near write merged into is."""
    seeded = _set(1, "k-1", at=5.0)
    near = _set(2, "k-2", at=150.0)
    far = _set(3, "k-3", at=500.0)
    refused = _set(4, "k-4", at=199.0, status=503, code="OVERLOADED")
    merged = _set(5, "k-5", at=210.0, verdict="merge", merged_into="k-9")
    later = _set(6, "k-1", at=900.0)
    target = _set(7, "k-9", at=950.0)
    writes = [seeded, near, far, refused, merged, later, target]
    judged = rung_writes(writes, seeded_until=10.0, marks=[200.0])
    assert [w.id for w in judged] == [1, 2, 5, 6, 7]


def test_a_rung_fails_a_judged_key_missing_and_passes_one_it_does_not_judge() -> None:
    world = _world()
    far = _set(3, "k-3", at=500.0)
    world.writes.append(far)
    judged = rung_writes(world.writes, seeded_until=20.0, marks=[])
    assert far not in judged

    def report() -> Report:
        return judge_rung(
            world.writes,
            judged,
            world.reads,
            world.erasures,
            world.readback,
            world.docs,
            world.snapshot,
        )

    assert not report().violations, [str(v) for v in report().violations]
    world.snapshot.keyed = ["fg-a/ns-1"]
    assert report().notes == ["read by key: fg-a/ns-1"]
    del world.readback[world.writes[0].ident()]
    assert any(v.invariant == "I1" and "k-1" in v.ref for v in report().violations)
