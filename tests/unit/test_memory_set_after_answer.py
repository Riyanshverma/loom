"""memory.set of an ordinary new memory under ClickHouse alone answers once its row is
stored; its vector, its search document and its conflict verdict follow the answer
(`server/memory/app/set_after_answer.py`)."""

from __future__ import annotations

import asyncio
import calendar
import json
import time
from types import SimpleNamespace as NS
from typing import Any

import pytest
from fastapi import HTTPException

import server.memory.store as memory_repo
from server.core import audit_label
from server.core.errors import BackendUnavailableError, ProviderUnavailableError
from server.core.hashing import sha256_value
from server.memory.app import after_write, embed_queue, learnings, set_after_answer
from server.memory.app import conflicts as cf
from server.memory.app import verify as verify_mod
from server.memory.app import write as write_mod
from server.memory.domain import review_policy
from server.memory.domain.conflicts import ConflictResult, WriteConfig
from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.labels import LabelSet
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import MemoryRow, review_gate
from server.memory.store.rows import build_memory_version_row, identity_key
from server.observability import cost_accumulator
from server.settings import settings
from tests.unit.memory_store import pair_read_from
from tests.unit.test_memory_set_verdict import (
    _NOW,
    _PEER_ID,
    _Embedder,
    _existing_row,
    _input,
    _peer,
    _wire,
)

# `_wire` replaces each: the check with a fixed verdict, the mark with a record of its call.
_CHECK = cf.check_on_commit
_MARK_PEERS = cf.mark_peers_conflicted


def _new(**kw: Any):
    return _input(wait_for_verdict=False, **kw)


def _tables(ch: Any) -> list[str]:
    return [table for table, _ in ch.inserts]


async def _steps_ran() -> None:
    await after_write.drain(timeout_s=2.0)


def _heads(monkeypatch, ch: Any, *stored: MemoryRow) -> None:
    """`get_by_id`, which reads a duplicate's canonical row, and `heads_by_ids_for_write`,
    which reads the peers a verdict's audit row names, find the rows the fake stored and the
    rows `stored` before the test."""

    async def by_id(memory_id: str, **_: Any) -> MemoryRow | None:
        rows = [row for row in ch.heads.values() if row["memory_id"] == memory_id]
        if not rows:
            return next((row for row in stored if row.memory_id == memory_id), None)
        # A None the insert carries reads back as the column's default.
        fields = MemoryRow.model_fields
        kept = {k: v for k, v in rows[-1].items() if v is not None or fields[k].is_required()}
        return MemoryRow.model_validate(kept)

    async def by_ids(_org: str, _ns: str, ids: list[str], **_: Any) -> dict[str, MemoryRow]:
        return {mid: row for mid in ids if (row := await by_id(mid)) is not None}

    monkeypatch.setattr("server.memory.store.get_by_id", by_id)
    monkeypatch.setattr("server.memory.store.heads_by_ids_for_write", by_ids)


def _judged(monkeypatch, *, landed: bool = True) -> list[dict[str, Any]]:
    """The marks the step sends; each lands unless the row no longer holds the content
    judged (`landed`)."""
    marks: list[dict[str, Any]] = []

    async def mark(**kw: Any) -> bool:
        marks.append(kw)
        return landed

    monkeypatch.setattr(cf, "mark_judged_write", mark)
    return marks


def _counted(monkeypatch) -> list[str]:
    outcomes: list[str] = []
    monkeypatch.setattr(set_after_answer, "count_write", outcomes.append)
    return outcomes


def _reinforced(monkeypatch) -> list[str]:
    peers: list[str] = []

    async def reinforce(_input: Any, peer_id: str, **_: Any) -> None:
        peers.append(peer_id)

    monkeypatch.setattr(cf, "auto_reinforce_peer", reinforce)
    return peers


def _drops(monkeypatch) -> list[tuple[Any, ...]]:
    drops: list[tuple[Any, ...]] = []
    monkeypatch.setattr(set_after_answer, "record_drop", lambda *a, **_: drops.append(a))
    return drops


def _verdict_rows(calls: Any) -> list[dict[str, Any]]:
    return [row for row in calls.audit if row["event_type"] == set_after_answer.VERDICT_EVENT]


def _assert_verdict_row(
    calls: Any,
    out: Any,
    verdict: str,
    status: str,
    peers: list[str] | None = None,
    labels: list[dict[str, Any]] | None = None,
) -> None:
    """The one audit row of a verdict the step landed: the receipt's scope and actor, and a
    subject of ids and hashes, no value, with the `labels` of the rows it names."""
    [receipt] = [row for row in calls.audit if row["event_type"] == "memory.set"]
    [row] = _verdict_rows(calls)
    assert (row["org"], row["namespace"]) == ("test", "personal")
    assert row["actor"] == receipt["actor"]
    assert row["subject"] == {
        "memory_id": out.memory_id,
        "memory_key": "release_day",
        "content_sha256": out.content_sha256,
        "verdict": verdict,
        "status": status,
        "peers": [_PEER_ID] if peers is None else peers,
        audit_label.FIELD: labels or [],
    }


def _refines(monkeypatch) -> list[dict[str, Any]]:
    applied: list[dict[str, Any]] = []

    async def apply_refines(**kw: Any) -> int:
        applied.append(kw)
        return 1

    monkeypatch.setattr(cf, "apply_refines", apply_refines)
    return applied


def _checked_beside(monkeypatch, *, policy: str, **peer: Any) -> list[dict[str, Any]]:
    """The step runs the check itself, beside one close row and under the namespace's
    `policy`; returns the peer reads it made."""
    row = {
        "memory_id": _PEER_ID,
        "memory_key": "deploy_day",
        "value": '"Deploys happen on Tuesday"',
        "pinned": 0,
        "dist": 0.02,
        "scope_tags": [],
    }
    reads: list[dict[str, Any]] = []

    async def read_peers(*_: Any, **kw: Any) -> list[dict[str, Any]]:
        reads.append(kw)
        return [row | peer]

    async def config(*_: Any) -> WriteConfig:
        return WriteConfig(0.85, 0.97, policy, {}, None, "semantic")

    monkeypatch.setattr(cf, "check_on_commit", _CHECK)
    monkeypatch.setattr(cf, "_read_peers", read_peers)
    monkeypatch.setattr(cf, "prefetch_write_config", config)
    return reads


def _duplicate(verdict: str) -> ConflictResult:
    canonical = {"duplicate_of_id" if verdict == "duplicate" else "existing_memory_id": _PEER_ID}
    return ConflictResult(verdict=verdict, peers=[_peer(similarity=0.99)], **canonical)


@pytest.mark.asyncio
async def test_a_new_key_answers_pending_once_its_row_is_stored(monkeypatch) -> None:
    """The answer follows the row's insert and its receipt; the search document (built from
    the stored row, its files too) and then the check follow the answer. The check judges
    the rows stored before the write's own (`inserted`)."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    outcomes = _counted(monkeypatch)
    out = await write_mod.handle_memory_set(_new(files=["src/deploy.py"]))
    assert (out.conflict_verdict, out.status, out.peers, out.next) == ("pending", "active", [], "")
    assert out.version > 0 and not out.noop and out.chunks_written == 0
    assert _tables(ch) == ["loom.memory"] and calls.check == [] and outcomes == []
    [receipt] = calls.audit
    assert receipt["subject"]["verdict"] == "pending"
    await _steps_ran()
    assert outcomes == ["created"]
    assert _tables(ch) == ["loom.memory", "loom.memory_embeddings"]
    [(_, [row]), (_, [document])] = ch.inserts
    assert (document["memory_key"], document["embedding_dim"]) == ("release_day", 4)
    assert (document["content_sha256"], document["files"]) == (
        out.content_sha256,
        ["src/deploy.py"],
    )
    [check] = calls.check
    created_s = calendar.timegm(row["created_at"].utctimetuple())
    assert check["inserted"] == (created_s, out.version)


@pytest.mark.asyncio
async def test_a_new_key_stores_its_label_state_before_its_row(monkeypatch) -> None:
    """A label with removal entries only (a read of a namespace every reader of the target
    reads) leaves the row in the target, and its entries are stored before it. The graph
    takes no entity of it, since no graph read applies a removal."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    label = LabelSet((), ("org#1:bot",), "bot", "registered_bot")
    recorded: list[tuple[LabelSet, list[str]]] = []

    async def write_label(*_: Any) -> LabelSet:
        return label

    async def record_write(_org: str, _ns: str, written: LabelSet, **_: Any) -> None:
        recorded.append((written, _tables(ch)))

    monkeypatch.setattr(write_mod, "_write_label", write_label)
    projected: list[str] = []

    def project(_input: Any, *, memory_id: str, **_: Any) -> list[Any]:
        projected.append(memory_id)
        return []

    monkeypatch.setattr(write_mod.labels, "record_write", record_write)
    monkeypatch.setattr(set_after_answer, "_entity_projection_tail", project)
    out = await write_mod.handle_memory_set(_new(), labelled=True)
    assert out.conflict_verdict == "pending"
    assert recorded == [(label, [])]
    unlabelled = await write_mod.handle_memory_set(_new(memory_key="another_key"))
    assert projected == [unlabelled.memory_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "row_changed"])
async def test_a_conflict_found_after_the_answer_flags_the_row_and_its_peers(
    monkeypatch, landed: bool
) -> None:
    """The flag and its audit row land while the row holds the content judged; a row that
    changed since keeps its status and gets no audit row."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="conflict", peers=[_peer()]))
    _heads(monkeypatch, ch, _existing_row())
    outcomes = _counted(monkeypatch)

    async def mark(**kw: Any) -> str:
        calls.marked.append(kw)
        return "conflict" if landed else "moved"

    monkeypatch.setattr(cf, "mark_peers_conflicted", mark)
    out = await write_mod.handle_memory_set(_new())
    assert out.conflict_verdict == "pending" and calls.marked == []
    await _steps_ran()
    [mark_kw] = calls.marked
    assert mark_kw["new_memory_id"] == out.memory_id and mark_kw["peer_ids"] == [_PEER_ID]
    assert mark_kw["expected_sha256"] == out.content_sha256
    if landed:
        assert outcomes == ["conflicted"]
        _assert_verdict_row(calls, out, "conflict", "conflicted")
    else:
        assert outcomes == ["created"] and _verdict_rows(calls) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["duplicate", "merge"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "row_changed"])
async def test_a_duplicate_found_after_the_answer_marks_the_row(
    monkeypatch, verdict: str, landed: bool
) -> None:
    """The row is marked a duplicate of its canonical, which a merge also reinforces; either
    counts as a duplicate and drops nothing, since the row is stored. A row that changed
    since the check keeps its status, reinforces nothing and gets no audit row."""
    ch, calls = _wire(monkeypatch, _duplicate(verdict))
    _heads(monkeypatch, ch, _existing_row())
    marks = _judged(monkeypatch, landed=landed)
    reinforced = _reinforced(monkeypatch)
    outcomes = _counted(monkeypatch)
    drops = _drops(monkeypatch)
    out = await write_mod.handle_memory_set(_new())
    await _steps_ran()
    [mark] = marks
    assert mark["memory_id"] == out.memory_id and mark["expected_sha256"] == out.content_sha256
    assert mark["update"](NS()) == {"status": "duplicate", "duplicate_of": _PEER_ID}
    assert drops == []
    if landed:
        assert reinforced == ([_PEER_ID] if verdict == "merge" else [])
        assert outcomes == ["duplicate"]
        _assert_verdict_row(calls, out, verdict, "duplicate")
    else:
        assert reinforced == [] and outcomes == ["created"] and _verdict_rows(calls) == []


@pytest.mark.asyncio
async def test_a_verdict_row_keeps_no_hash_of_a_row_tagged_high(monkeypatch) -> None:
    """A row tagged `sensitivity:high` answers before its verdict (its column is not
    `high`), and its verdict's audit row keeps no content hash, as its receipt keeps
    none."""
    ch, calls = _wire(monkeypatch, _duplicate("duplicate"))
    _heads(monkeypatch, ch, _existing_row())
    _judged(monkeypatch)
    out = await write_mod.handle_memory_set(_new(tags=["sensitivity:high"]))
    assert out.conflict_verdict == "pending"
    await _steps_ran()
    [receipt] = [row for row in calls.audit if row["event_type"] == "memory.set"]
    [row] = _verdict_rows(calls)
    assert "content_sha256" not in receipt["subject"]
    assert row["subject"] == {
        "memory_id": out.memory_id,
        "memory_key": "release_day",
        "verdict": "duplicate",
        "status": "duplicate",
        "peers": [_PEER_ID],
        audit_label.FIELD: [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("outranked", [False, True], ids=["retires", "outranked"])
async def test_a_refinement_found_after_the_answer_retires_its_peers(
    monkeypatch, outranked: bool
) -> None:
    """A refinement retires the rows it refines while the row holds the content judged; a
    peer that outranks the row flags it conflicted instead."""
    ch, calls = _wire(
        monkeypatch, ConflictResult(verdict="refines", peers=[_peer()], refined_peers=[_peer()])
    )
    outcomes = _counted(monkeypatch)
    applied: list[dict[str, Any]] = []

    async def apply_refines(**kw: Any) -> int:
        applied.append(kw)
        if outranked:
            kw["flagged"].add(kw["new_memory_id"])
            return 0
        return 1

    monkeypatch.setattr(cf, "apply_refines", apply_refines)
    out = await write_mod.handle_memory_set(_new())
    await _steps_ran()
    [kw] = applied
    assert (kw["new_memory_id"], kw["expected_sha256"]) == (out.memory_id, out.content_sha256)
    assert [p.memory_id for p in kw["refined_peers"]] == [_PEER_ID]
    assert outcomes == ["conflicted" if outranked else "created"]
    assert _verdict_rows(calls) == [], "`memory.auto_supersede` records a refinement"


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [False, True])
async def test_the_late_check_reads_no_peer_for_a_write_past_its_end(
    monkeypatch, ended: bool
) -> None:
    """The same sentence with another value is an update to flag, above the duplicate gate
    too, and a fact stored as over disputes nothing."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    reads = _checked_beside(monkeypatch, policy="auto_reinforce")
    marks = _judged(monkeypatch)
    outcomes = _counted(monkeypatch)
    out = await write_mod.handle_memory_set(_new(valid_to=_NOW if ended else None))
    assert out.conflict_verdict == "pending"
    await _steps_ran()
    assert len(reads) == (0 if ended else 1)
    assert [m["peer_ids"] for m in calls.marked] == ([] if ended else [[_PEER_ID]])
    assert marks == [], "no duplicate"
    assert outcomes == ["created" if ended else "conflicted"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_key", "new_key", "retires"),
    [
        ("deploy_day", "release_day", True),
        ("deploys_tuesday", "deploys_thursday", False),  # each key names its own value
    ],
)
async def test_under_newest_wins_the_late_check_retires_an_updated_value_only(
    monkeypatch, old_key: str, new_key: str, retires: bool
) -> None:
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _checked_beside(monkeypatch, policy="newest_wins", memory_key=old_key)
    applied = _refines(monkeypatch)
    out = await write_mod.handle_memory_set(_new(memory_key=new_key))
    assert (out.conflict_verdict, out.next) == ("pending", "")
    await _steps_ran()
    refined = [[p.memory_id for p in kw["refined_peers"]] for kw in applied]
    flagged = [m["peer_ids"] for m in calls.marked]
    assert (refined, flagged) == (([[_PEER_ID]], []) if retires else ([], [[_PEER_ID]]))


@pytest.mark.asyncio
async def test_a_write_the_review_rule_makes_a_proposal_answers_its_verdict(monkeypatch) -> None:
    """The caller sent no `proposed`: the rule is read before the write chooses to answer
    early."""
    ch, calls = _wire(
        monkeypatch, ConflictResult(verdict="refines", peers=[_peer()], refined_peers=[_peer()])
    )

    async def rules(_ch: Any, _org: str, namespaces: Any) -> dict[str, Any]:
        rule = review_policy.NamespaceRules(writer_proposals="required")
        return dict.fromkeys(namespaces, rule)

    monkeypatch.setattr(review_gate, "_writer", lambda: "human:member@loom.test")
    monkeypatch.setattr(review_gate, "read", rules)
    out = await write_mod.handle_memory_set(_new())
    assert (out.conflict_verdict, out.status) == ("refines", "proposed")
    assert calls.check[0]["inserted"] is None, "checked before its row was stored"
    assert after_write.pending() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [True, False], ids=["late", "inline"])
async def test_a_row_does_not_retire_the_peer_that_retired_it(monkeypatch, late: bool) -> None:
    """Of two close writes that each refine the other, the one applied second finds its own
    row retired by the first and leaves that row, so one of the two stays served. The row is
    read once, sequentially: a replica behind the write would answer an earlier version."""
    from server.core.ch import sequential_reads_active
    from server.memory.app import standing

    row = _existing_row().model_copy(
        update={
            "memory_id": "m-later",
            "status": "superseded",
            "superseded_by": _PEER_ID,
            "content_sha256": "sha",
        }
    )
    weighed: list[Any] = []
    reads: list[bool] = []

    async def by_id(*_: Any, **__: Any) -> MemoryRow:
        reads.append(sequential_reads_active())
        return row

    async def behind(*a: Any, **__: Any) -> dict[str, int]:
        weighed.append(a)
        return {}

    monkeypatch.setattr("server.memory.store.get_by_id", by_id)
    monkeypatch.setattr(standing, "behind", behind)
    n = await cf.apply_refines(
        org="test",
        namespace="personal",
        new_memory_id=row.memory_id,
        new_memory_key=row.memory_key,
        refined_peers=[_peer()],
        expected_sha256="sha" if late else "",
    )
    assert (n, weighed, reads) == (0, [], [True])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "raised"), [("supersession", RuntimeError), ("receipt", BackendUnavailableError)]
)
async def test_a_failure_after_the_insert_still_judges_the_stored_row(
    monkeypatch, step: str, raised: type[Exception]
) -> None:
    """A step before the answer that fails after the row's insert fails the call, and the
    stored row still gets its search document and its check. The write is counted once, as
    the failed request."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    outcomes = _counted(monkeypatch)
    monkeypatch.setattr(write_mod, "count_write", outcomes.append)

    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError(f"the {step} failed")

    if step == "supersession":
        monkeypatch.setattr(set_after_answer, "supersede_same_key", fails)
    else:
        monkeypatch.setattr("server.observability.audit.emit_strict", fails)
    with pytest.raises(raised):
        await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert _tables(ch) == ["loom.memory", "loom.memory_embeddings"]
    assert len(calls.check) == 1
    assert outcomes == ["error"]


@pytest.mark.asyncio
async def test_a_late_merge_reinforces_no_row_the_writer_cannot_read(monkeypatch) -> None:
    ch, _ = _wire(monkeypatch, _duplicate("merge"))
    _heads(monkeypatch, ch, _existing_row(user_id="someone-else"))
    marks = _judged(monkeypatch)
    reinforced = _reinforced(monkeypatch)
    monkeypatch.setattr(set_after_answer, "_peer_in_read_scope", lambda _row: False)
    await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert len(marks) == 1, "the row is still the duplicate it is"
    assert reinforced == []


@pytest.mark.asyncio
async def test_a_late_merge_reinforces_nothing_for_a_caller_that_asked_for_none(
    monkeypatch,
) -> None:
    """A write whose merge may reinforce nothing (`_reinforce`) marks its row a duplicate
    after the answer and leaves the canonical row unreinforced, as the write that waits
    does."""
    ch, calls = _wire(monkeypatch, _duplicate("merge"))
    _heads(monkeypatch, ch, _existing_row())
    marks = _judged(monkeypatch)
    reinforced = _reinforced(monkeypatch)
    write = _new()
    write._reinforce = False
    out = await write_mod.handle_memory_set(write)
    assert out.conflict_verdict == "pending"
    await _steps_ran()
    assert len(marks) == 1 and reinforced == []
    _assert_verdict_row(calls, out, "merge", "duplicate")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "canonical",
    [
        None,
        _existing_row().model_copy(update={"status": "superseded"}),
        _existing_row().model_copy(update={"expires_at": _NOW}),
        _existing_row().model_copy(update={"tags": ["ci", PROPOSED_TAG]}),
    ],
    ids=["gone", "retired", "ended", "undecided"],
)
async def test_a_merge_into_no_decided_row_leaves_the_row_as_it_is(
    monkeypatch, canonical: MemoryRow | None
) -> None:
    """A canonical gone, retired or past its end since the check, or an idea nobody decided
    (the write that waits answers `still_undecided` and stores nothing): the decided save
    stays served."""
    ch, calls = _wire(monkeypatch, _duplicate("merge"))
    _heads(monkeypatch, ch, *([canonical] if canonical else []))
    marks = _judged(monkeypatch)
    reinforced = _reinforced(monkeypatch)
    outcomes = _counted(monkeypatch)
    await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert marks == [] and reinforced == [] and _verdict_rows(calls) == []
    assert outcomes == ["created"]
    [(_, [document])] = [i for i in ch.inserts if i[0] == "loom.memory_embeddings"]
    assert document["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["another_row", "the_row_itself"])
async def test_a_canonical_marked_a_duplicate_gives_way_to_the_row_it_duplicates(
    monkeypatch, held_by: str
) -> None:
    """Of three near copies saved together, the third's check can pick the second before that
    one is marked a duplicate of the first: the third duplicates the first, so one copy is
    served. A canonical marked a duplicate of the row itself leaves the row served."""
    ch, calls = _wire(monkeypatch, _duplicate("duplicate"))
    marks = _judged(monkeypatch)
    outcomes = _counted(monkeypatch)
    out = await write_mod.handle_memory_set(_new())
    another = held_by == "another_row"
    held = {"status": "duplicate", "duplicate_of": "m-first" if another else out.memory_id}
    first = _existing_row().model_copy(update={"memory_id": "m-first"})
    _heads(monkeypatch, ch, first, _existing_row().model_copy(update=held))
    await _steps_ran()
    assert [m["update"](NS())["duplicate_of"] for m in marks] == (["m-first"] if another else [])
    assert outcomes == ["duplicate" if another else "created"]
    if another:
        _assert_verdict_row(calls, out, "duplicate", "duplicate", peers=["m-first"])
    else:
        assert _verdict_rows(calls) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["lands", "check_fails"])
async def test_the_step_books_its_embed_on_a_worker_row_of_the_write(
    monkeypatch, fails: bool
) -> None:
    """The request's row took its total when it answered, so the embed after the answer is
    on a row of its own, however the step ends, and never on both."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    embed_many = _Embedder.embed_many

    async def billed(self: Any, texts: Any) -> Any:
        cost_accumulator.report_embed("text-embedding-3-large", 40)
        return await embed_many(self, texts)

    async def refused(**_: Any) -> None:
        raise RuntimeError("the check failed")

    monkeypatch.setattr(_Embedder, "embed_many", billed)
    if fails:
        monkeypatch.setattr(cf, "check_on_commit", refused)
    events: list[Any] = []
    monkeypatch.setattr("server.observability.events.get_emitter", lambda: NS(emit=events.append))
    with cost_accumulator.isolated_op() as request:
        await write_mod.handle_memory_set(_new(user_id="ana", session_id="s1", run_id="r1"))
        await _steps_ran()
    assert request.embed_tokens == 0
    [row] = events
    assert (row.operation, row.kind, row.embedding_tokens) == ("worker.set_verdict", "worker", 40)
    assert (row.org, row.namespace, row.agent) == ("test", "personal", "cursor")
    assert (row.user_id, row.session_id, row.run_id) == ("ana", "s1", "r1")


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind", ["conversation_seeder", "assistant_turn"])
async def test_a_reviewed_candidate_close_to_a_pinned_row_is_refused(
    monkeypatch, source_kind: str
) -> None:
    """The promotion waits for its verdict: the refusal reaches the review, which leaves the
    candidate pending, and no row is stored."""
    verdict = ConflictResult(
        verdict="rejected", peers=[_peer(pinned=True)], pinned_blocker_id=_PEER_ID
    )
    ch, _ = _wire(monkeypatch, verdict)
    candidate = {
        "candidate_id": "c-1",
        "source_kind": source_kind,
        "memory_key": "release_day",
        "proposed_value": '"Deploys happen on Thursday"',
    }
    with pytest.raises(HTTPException) as refusal:
        await learnings._do_promote("test", "personal", candidate, "ana", "seen twice")
    assert refusal.value.status_code == 409
    assert refusal.value.detail["code"] == "PINNED_CONFLICT"
    assert ch.inserts == [] and after_write.pending() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False], ids=["a_peer", "no_peer"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "row_changed"])
async def test_a_close_pinned_row_found_after_the_answer_flags_the_row_conflicted(
    monkeypatch, named: bool, landed: bool
) -> None:
    """Whether the writer may read the pinned row or not: the write that waits is refused
    either way. A row that changed since the check keeps its status and gets no audit
    row."""
    peers = [_peer(pinned=True)] if named else []
    verdict = ConflictResult(verdict="rejected", peers=peers, pinned_blocker_id=_PEER_ID)
    ch, calls = _wire(monkeypatch, verdict)
    _heads(monkeypatch, ch, _existing_row())
    marks = _judged(monkeypatch, landed=landed)
    outcomes = _counted(monkeypatch)
    monkeypatch.setattr(set_after_answer, "_peer_in_read_scope", lambda _row: named)
    out = await write_mod.handle_memory_set(_new())
    assert out.conflict_verdict == "pending", "the pinned check runs after the answer"
    await _steps_ran()
    [mark] = marks
    held = NS(conflict_with=["other"])
    assert mark["update"](held) == {"status": "conflicted", "conflict_with": ["other", _PEER_ID]}
    if landed:
        assert outcomes == ["conflicted"]
        _assert_verdict_row(calls, out, "rejected", "conflicted")
    else:
        assert outcomes == ["created"] and _verdict_rows(calls) == []


def _landing(monkeypatch, verdict: str) -> tuple[Any, Any]:
    """The step lands `verdict` against the one peer `_PEER_ID`: a conflict, a duplicate or
    a close pinned row."""
    if verdict == "conflict":
        result = ConflictResult(verdict="conflict", peers=[_peer()])
    elif verdict == "rejected":
        pinned = [_peer(pinned=True)]
        result = ConflictResult(verdict="rejected", peers=pinned, pinned_blocker_id=_PEER_ID)
    else:
        result = _duplicate(verdict)
    ch, calls = _wire(monkeypatch, result)
    _judged(monkeypatch)
    return ch, calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "status"),
    [("conflict", "conflicted"), ("duplicate", "duplicate"), ("rejected", "conflicted")],
)
async def test_a_verdict_row_carries_the_label_of_each_row_it_names(
    monkeypatch, verdict: str, status: str
) -> None:
    """A peer the writer reads through a removal it holds is named by its id, so the row
    carries the peer's label: a reader the removal keeps from the peer is kept from it."""
    ch, calls = _landing(monkeypatch, verdict)
    removed = _existing_row().model_copy(update={"reach_removed": ["personal:removal"]})
    _heads(monkeypatch, ch, removed)
    out = await write_mod.handle_memory_set(_new())
    await _steps_ran()
    _assert_verdict_row(calls, out, verdict, status, labels=[audit_label.label_of(removed)])


@pytest.mark.asyncio
async def test_a_labelled_writes_verdict_row_carries_its_own_label(monkeypatch) -> None:
    """A write whose label has removal entries only stays in the target and answers before
    its verdict; its verdict row carries its label as its receipt does, so a reader the
    removal keeps from the row is kept from both."""
    ch, calls = _landing(monkeypatch, "conflict")
    _heads(monkeypatch, ch, _existing_row())

    async def write_label(*_: Any) -> LabelSet:
        return LabelSet((), ("org#1:bot",), "bot", "registered_bot")

    async def record_write(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(write_mod, "_write_label", write_label)
    monkeypatch.setattr(write_mod.labels, "record_write", record_write)
    out = await write_mod.handle_memory_set(_new(), labelled=True)
    await _steps_ran()
    [receipt] = [row for row in calls.audit if row["event_type"] == "memory.set"]
    labels = receipt["subject"][audit_label.FIELD]
    assert labels, "the receipt carries the row's label"
    _assert_verdict_row(calls, out, "conflict", "conflicted", labels=labels)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["peer_gone", "read_fails"])
async def test_a_verdict_row_names_no_peer_whose_label_it_cannot_read(
    monkeypatch, read: str
) -> None:
    """A peer deleted since the verdict is left out of the row, which cannot read its label.
    A read of the peers that fails drops the row, counted, and leaves the landed verdict as
    it is."""
    ch, calls = _landing(monkeypatch, "conflict")
    outcomes = _counted(monkeypatch)
    dropped: list[tuple[str, int]] = []
    monkeypatch.setattr(set_after_answer.audit, "count_dropped", lambda *a: dropped.append(a))
    if read == "read_fails":

        async def fails(*_: Any, **__: Any) -> dict[str, MemoryRow]:
            raise RuntimeError("the store is unreachable")

        monkeypatch.setattr("server.memory.store.heads_by_ids_for_write", fails)
    else:
        _heads(monkeypatch, ch)
    out = await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert outcomes == ["conflicted"]
    if read == "peer_gone":
        _assert_verdict_row(calls, out, "conflict", "conflicted", peers=[])
        assert dropped == []
    else:
        assert _verdict_rows(calls) == []
        assert dropped == [(set_after_answer.VERDICT_EVENT, 1)]


def _documents(ch: Any) -> list[dict[str, Any]]:
    return [row for table, rows in ch.inserts if table == "loom.memory_embeddings" for row in rows]


def _change(ch: Any, **columns: Any) -> None:
    """Another op writes the next version of the one stored row."""
    [row] = ch.heads.values()
    row |= {"version": row["version"] + 10, **columns}


def _before_insert(monkeypatch, *ops: Any) -> None:
    """Run the next of `ops` each time the step sends a document built from the head it read."""
    insert = memory_repo.insert_embedding_rows
    waiting = list(ops)

    async def after_op(rows: list[dict[str, Any]], **kw: Any) -> list[dict[str, Any]]:
        if waiting:
            waiting.pop(0)()
        return await insert(rows, **kw)

    monkeypatch.setattr(memory_repo, "insert_embedding_rows", after_op)


@pytest.mark.asyncio
@pytest.mark.parametrize("head", ["deleted", "revised", "made_high"])
async def test_a_head_replaced_before_its_document_is_owed_nothing(monkeypatch, head: str) -> None:
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    queued = _queued(monkeypatch)
    await write_mod.handle_memory_set(_new())
    if head == "deleted":
        _change(ch, tombstoned_at=_NOW)
    elif head == "revised":
        value = "Deploys happen on Monday"
        _change(ch, value=json.dumps(value), content_sha256=sha256_value(value))
    else:
        _change(ch, sensitivity="high")
    await _steps_ran()
    assert calls.check == [] and queued == []
    assert _tables(ch) == ["loom.memory"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["superseded", "duplicate", "conflicted"])
async def test_a_row_another_write_marked_gets_its_document_and_is_judged_if_served(
    monkeypatch, status: str
) -> None:
    """A search for replaced or past facts reads the document of a row retired before its
    step; only a row a read still serves is judged."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    await write_mod.handle_memory_set(_new())
    _change(ch, status=status)
    await _steps_ran()
    [document] = _documents(ch)
    assert document["status"] == status
    assert len(calls.check) == (1 if status == "conflicted" else 0)


@pytest.mark.asyncio
async def test_a_row_attested_while_its_document_is_written_is_searched_as_reviewed(
    monkeypatch,
) -> None:
    """memory.verify found no document to flag: the step writes it again, and once only."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))

    def verify() -> None:
        [row] = ch.heads.values()
        _change(ch, verified_by="human:ann", verified_sha256=row["content_sha256"])

    _before_insert(monkeypatch, verify)
    await write_mod.handle_memory_set(_new())
    await _steps_ran()
    [row] = ch.heads.values()
    first, second = _documents(ch)
    assert (first["verified"], second["verified"]) == (0, 1)
    assert first["version"] < second["version"] == row["version"]
    assert len(calls.check) == 1


@pytest.mark.asyncio
async def test_an_attestation_of_a_value_served_in_another_form_keeps_what_the_row_is_owed(
    monkeypatch,
) -> None:
    """The JSON column drops a null member, so memory.verify stores another hash of the same
    value: the row gets its document, flagged reviewed, and its verdict."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="conflict", peers=[_peer()]))
    out = await write_mod.handle_memory_set(_new(value={"limit": 5, "owner": None}))
    served = {"limit": 5}
    sha = sha256_value(served)
    _change(
        ch,
        value_json=json.dumps(served),
        content_sha256=sha,
        verified_by="human:ann",
        verified_sha256=sha,
    )
    await _steps_ran()
    assert sha != out.content_sha256
    [document] = _documents(ch)
    assert (document["verified"], document["content_sha256"]) == (1, sha)
    assert len(calls.check) == 1
    assert [mark["expected_sha256"] for mark in calls.marked] == [sha]


@pytest.mark.asyncio
@pytest.mark.copy_head_check
async def test_a_row_deleted_while_its_document_is_written_leaves_none_live(monkeypatch) -> None:
    """The delete lands after the insert's own read of the row and finds no document. Fails
    also when the check needs `LOOM_CH_READ_YOUR_WRITES`: without it a head that is not
    found says nothing."""
    monkeypatch.setattr("server.memory.store.sql.read_your_writes_enabled", lambda: False)
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    insert = ch.insert

    async def deleted_first(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if table == "loom.memory_embeddings" and not _documents(ch):
            _change(ch, tombstoned_at=_NOW)
        await insert(table, rows, **kw)

    monkeypatch.setattr(ch, "insert", deleted_first)
    await write_mod.handle_memory_set(_new())
    await _steps_ran()
    document, tombstone = _documents(ch)
    assert document["tombstoned_at"] is None and tombstone["tombstoned_at"] is not None
    assert tombstone["version"] > document["version"]
    assert calls.check == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [1, 5], ids=["once", "under_every_insert"])
async def test_a_row_flagged_while_its_document_is_written_is_searched_and_judged(
    monkeypatch, changes: int
) -> None:
    """The insert drops a document whose status is no longer the row's, with no error: the
    step writes it again, and leaves a row that keeps changing to the embedding worker."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    queued = _queued(monkeypatch)
    statuses = ["conflicted", "active"] * changes
    _before_insert(monkeypatch, *(lambda s=s: _change(ch, status=s) for s in statuses[:changes]))
    out = await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert [d["status"] for d in _documents(ch)] == (["conflicted"] if changes == 1 else [])
    assert queued == ([] if changes == 1 else [[out.memory_id]])
    assert len(calls.check) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [True, False], ids=["embeds", "embedder_hangs"])
async def test_a_graph_walk_waits_for_the_verdict_no_longer_than_its_bound(
    monkeypatch, answers: bool
) -> None:
    """`facts.traverse` settles the namespace's work first (`after_write.settle`), since the
    verdict can retire a peer the walk would serve."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _queued(monkeypatch)
    outcomes = _counted(monkeypatch)
    if not answers:

        async def hangs(*_: Any, **__: Any) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(set_after_answer, "_set_embed", hangs)
    await write_mod.handle_memory_set(_new())
    assert await after_write.settle("test", "another", timeout_s=2.0) == 0
    async with asyncio.timeout(1.5):
        in_flight = await after_write.settle("test", "personal", timeout_s=1.0 if answers else 0.05)
    assert in_flight >= 1
    assert outcomes == (["created"] if answers else [])
    await after_write.drain(timeout_s=0.05)


@pytest.mark.parametrize(
    ("change", "lands"),
    [
        ({}, True),
        ({"content_sha256": "revised"}, False),
        ({"status": "superseded"}, False),
        ({"redacted_at": _NOW}, False),
    ],
    ids=["as_judged", "revised", "retired", "redacted"],
)
@pytest.mark.asyncio
async def test_a_late_verdict_lands_only_on_the_live_content_it_judged(
    monkeypatch, change: dict[str, Any], lands: bool
) -> None:
    """A revision, a retirement or a redaction landed between the answer and the verdict
    keeps the verdict off the row; a verdict that lands is the read version + 1."""
    row = _existing_row().model_copy(update={"content_sha256": "judged", "version": 7} | change)
    written: list[dict[str, Any]] = []

    async def write_versions_by_ids(_org, _ids, update, *, skip, judged, **_: Any) -> int:
        assert judged, "the status mirror copies the judged write's own vector rows"
        kept = [r for r in [row] if not skip(r)]
        written.extend(update(r) for r in kept)
        return len(kept)

    monkeypatch.setattr("server.memory.store.write_versions_by_ids", write_versions_by_ids)
    landed = await cf.mark_judged_write(
        org="o",
        namespace="ns",
        memory_id="m",
        expected_sha256="judged",
        update=lambda _row: {"status": "duplicate"},
    )
    assert landed is lands
    assert written == ([{"status": "duplicate", "version": 8}] if lands else [])


def _rendered(text: str) -> str:
    """An object's text as the JSON column renders it: a whole float as an integer."""
    return json.dumps(
        json.loads(text, parse_float=lambda n: int(float(n)) if float(n).is_integer() else float(n))
    )


def _stored_beside_a_peer(monkeypatch, ch: Any) -> Any:
    """`ch` answers what a landing verdict reads: the ids' keys, each head with its value as
    the JSON column renders it, and the live documents. Returns the current head of an id."""
    peer = build_memory_version_row(_existing_row())
    ch.heads[identity_key(peer)] = peer
    others = ch.query_all

    def head(memory_id: str) -> dict[str, Any]:
        [row] = [row for row in ch.heads.values() if row["memory_id"] == memory_id]
        return row

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "SELECT DISTINCT agent, user_id, session_id, memory_key" in sql:
            return [row for row in ch.heads.values() if row["memory_id"] in params["ids"]]
        if "FROM loom.memory_embeddings FINAL" in sql:
            newest = {identity_key(d): d for d in sorted(_documents(ch), key=_version)}
            return [d for d in newest.values() if d["memory_key"] in params["k"]]
        rows = await others(sql, params, **kw)
        if "FROM loom.memory FINAL" not in sql:
            return rows
        served = [_rendered(r["value"]) if r["value"].startswith("{") else "" for r in rows]
        return [
            {**r, "value": text or r["value"], "value_text": r["value"], "value_json": text or "{}"}
            for r, text in zip(rows, served, strict=True)
        ]

    monkeypatch.setattr(ch, "query_all", query_all)
    monkeypatch.setattr(verify_mod, "get_client", lambda: ch)
    monkeypatch.setattr(cf, "mark_peers_conflicted", _MARK_PEERS)
    return head


def _version(row: dict[str, Any]) -> int:
    return int(row["version"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "between", "status"),
    [
        ("conflict", "verified", "conflicted"),
        ("rejected", "verified", "conflicted"),
        ("duplicate", "verified", "duplicate"),
        ("conflict", "pinned", "conflicted"),
        ("conflict", "edited", "active"),
        ("conflict", "redacted", "active"),
    ],
)
async def test_a_verdict_lands_on_the_row_as_changed_while_its_check_ran(
    monkeypatch, verdict: str, between: str, status: str
) -> None:
    """memory.verify stores the hash of the value as served, `{"limit": 5}` for the text
    `{"limit": 5.0}`: the same content, which takes the verdict on its row and on its search
    document, and stays verified. An edited or a redacted row takes none, and its peer stays
    as it is."""
    results = {
        "conflict": ConflictResult(verdict="conflict", peers=[_peer()]),
        "rejected": ConflictResult(
            verdict="rejected", peers=[_peer(pinned=True)], pinned_blocker_id=_PEER_ID
        ),
        "duplicate": _duplicate("duplicate"),
    }
    ch, calls = _wire(monkeypatch, results[verdict], existing_by_id=_existing_row())
    head = _stored_beside_a_peer(monkeypatch, ch)
    check = cf.check_on_commit
    at_verdict: list[dict[str, Any]] = []

    async def changed_meanwhile(**kw: Any) -> ConflictResult:
        [row] = [r for r in ch.heads.values() if r["memory_id"] != _PEER_ID]
        memory_id = row["memory_id"]
        if between == "verified":
            read = await memory_repo.heads_by_ids_for_write("test", "personal", [memory_id])
            sha = verify_mod.current_content_sha256(read[memory_id])
            assert sha != row["content_sha256"]
            await verify_mod.write_attestation(
                read[memory_id], actor="human:ann", verified_at=_NOW, sha=sha, via=""
            )
        elif between == "redacted":  # a mutation: no version, and the stored hash stays
            row.update(value=REDACTED_VALUE, redacted_at=_NOW)
        else:
            value = {"limit": 6}
            changed = {"value": json.dumps(value), "content_sha256": sha256_value(value)}
            row.update(
                {"pinned": 1} if between == "pinned" else changed, version=row["version"] + 10
            )
        at_verdict.append(dict(head(memory_id)))
        return await check(**kw)

    monkeypatch.setattr(cf, "check_on_commit", changed_meanwhile)
    out = await write_mod.handle_memory_set(_new(value={"limit": 5.0}))
    await _steps_ran()
    [before], row = at_verdict, head(out.memory_id)
    lands = status != "active"
    assert (row["status"], row["version"]) == (status, before["version"] + lands)
    kept = ("value", "content_sha256", "verified_by", "verified_sha256", "pinned")
    assert {c: row[c] for c in kept} == {c: before[c] for c in kept}
    assert max(_documents(ch), key=_version)["status"] == status
    assert len(_verdict_rows(calls)) == lands
    assert head(_PEER_ID)["status"] == (
        "conflicted" if lands and verdict == "conflict" else "active"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "retires"),
    [
        ({"content_sha256": sha256_value({"limit": 5})}, True),
        ({"value": {"limit": 6}, "value_text": '{"limit": 6}', "content_sha256": "new"}, False),
        ({"value": "[REDACTED]", "value_text": REDACTED_VALUE, "redacted_at": _NOW}, False),
    ],
    ids=["verified", "edited", "redacted"],
)
async def test_a_late_refinement_retires_its_peers_while_the_row_holds_the_content_judged(
    monkeypatch, change: dict[str, Any], retires: bool
) -> None:
    row = _existing_row().model_copy(
        update={
            "memory_id": "m-later",
            "value": {"limit": 5},
            "value_text": '{"limit": 5.0}',
            "content_sha256": sha256_value({"limit": 5.0}),
        }
        | change
    )
    retired: list[str] = []

    async def by_id(*_: Any, **__: Any) -> MemoryRow:
        return row

    async def supersede(_org: str, victims: list[dict[str, Any]], **_: Any) -> int:
        retired.extend(v["memory_id"] for v in victims)
        return len(victims)

    monkeypatch.setattr("server.memory.store.get_by_id", by_id)
    monkeypatch.setattr("server.memory.store.supersede_duplicates", supersede)
    await cf.apply_refines(
        org="test",
        namespace="personal",
        new_memory_id=row.memory_id,
        new_memory_key=row.memory_key,
        refined_peers=[_peer()],
        expected_sha256=sha256_value({"limit": 5.0}),
        record_into={},
        decided=[_PEER_ID],
        ch=object(),
    )
    assert retired == ([_PEER_ID] if retires else [])


def _queued(monkeypatch) -> list[list[str]]:
    queued: list[list[str]] = []

    async def queue_written(rows: list[dict[str, Any]], **_: Any) -> None:
        queued.append([row["memory_id"] for row in rows])

    monkeypatch.setattr(embed_queue, "queue_written", queue_written)
    return queued


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["embed", "document"])
async def test_a_step_that_fails_before_its_document_queues_the_row_for_the_worker(
    monkeypatch, fails: str
) -> None:
    """A provider that does not answer after the answer leaves the row stored, with no
    vector, for the embedding worker."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    outcomes = _counted(monkeypatch)
    queued = _queued(monkeypatch)
    drops = _drops(monkeypatch)

    async def raises(*_: Any, **__: Any) -> Any:
        if fails == "embed":
            raise ProviderUnavailableError("the embedder did not answer")
        raise RuntimeError("the insert failed")

    if fails == "embed":
        monkeypatch.setattr(set_after_answer, "_set_embed", raises)
    else:
        monkeypatch.setattr("server.memory.store.insert_embedding_rows", raises)
    out = await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert queued == [[out.memory_id]]
    assert _tables(ch) == ["loom.memory"] and calls.check == []
    assert outcomes == ["created"]
    assert drops == [("test", "personal", "set.verdict", "step_failed")]


@pytest.mark.asyncio
async def test_a_step_that_fails_after_its_document_leaves_the_row_unjudged(monkeypatch) -> None:
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    outcomes = _counted(monkeypatch)
    queued = _queued(monkeypatch)
    drops = _drops(monkeypatch)

    async def raises(**_: Any) -> Any:
        raise RuntimeError("the check failed")

    monkeypatch.setattr(cf, "check_on_commit", raises)
    await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert queued == []
    assert _tables(ch) == ["loom.memory", "loom.memory_embeddings"]
    assert outcomes == ["created"]
    assert drops == [("test", "personal", "set.verdict", "step_failed")]


@pytest.mark.asyncio
async def test_a_step_still_embedding_at_shutdown_is_cancelled_and_queues_the_row(
    monkeypatch,
) -> None:
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    queued = _queued(monkeypatch)
    drops = _drops(monkeypatch)

    async def hangs(*_: Any, **__: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(set_after_answer, "_set_embed", hangs)
    out = await write_mod.handle_memory_set(_new())
    assert await after_write.drain(timeout_s=0.05) == 1
    assert queued == [[out.memory_id]]
    assert drops == [("test", "personal", "set.verdict", "cancelled")]
    assert after_write.pending() == 0


@pytest.mark.asyncio
async def test_drain_cancels_a_verdict_step_and_lets_other_side_effects_run_on() -> None:
    """Only a task scheduled with `cancel_at_drain` is cancelled at shutdown: a graph
    projection still running goes on while the rest of shutdown drains."""
    release = asyncio.Event()

    async def projection() -> None:
        await release.wait()

    async def step() -> None:
        await asyncio.Event().wait()

    kept = after_write.schedule(projection(), name="loom-set-graph")
    cancelled = after_write.schedule(
        step(), name=set_after_answer.VERDICT_STEP, cancel_at_drain=True
    )
    assert kept is not None and cancelled is not None
    assert await after_write.drain(timeout_s=0.05) == 2
    assert cancelled.cancelled() and not kept.done()
    release.set()
    await kept


@pytest.mark.asyncio
async def test_a_check_owing_the_resolver_a_judgement_stamps_the_document(monkeypatch) -> None:
    """The resolver's mark, which the check decides, reaches the search document written
    before it."""
    from server.memory.store.conflict_resolver import OWED_MARK

    monkeypatch.setattr(
        set_after_answer.conflicts.settings, "memory_conflict_resolver_enabled", True
    )
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[], review=True))
    stamped: list[tuple[str, Any]] = []

    async def stamp(judged: dict[str, Any], *, mark: Any, **_: Any) -> int:
        stamped.append((judged["memory_id"], mark))
        return 1

    monkeypatch.setattr(set_after_answer, "stamp_judged", stamp)
    out = await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert stamped == [(out.memory_id, OWED_MARK)]


def _write(**input: Any) -> Any:
    base = {
        "value": "Releases ship on Tuesdays.",
        "memory_type": "semantic",
        "memory_key": "release_day",
        "relations": [],
        "pinned": False,
        "proposed": False,
        "dry_run": False,
        "if_match_sha256": None,
        "wait_for_verdict": False,
    }
    return NS(input=NS(**(base | input)), head=None, stored_apart=False)


@pytest.mark.parametrize(
    "write",
    [
        _write(relations=[("a", "uses", "b")]),
        _write(pinned=True),
        _write(proposed=True),
        _write(dry_run=True),
        _write(if_match_sha256="0" * 64),
        _write(wait_for_verdict=True),
        NS(input=_write().input, head=_existing_row(), stored_apart=False),
        NS(input=_write().input, head=None, stored_apart=True),
        _write(value="Releases ship on Tuesdays. " * 200),
    ],
    ids=[
        "relations",
        "pinned",
        "proposed",
        "dry_run",
        "if_match",
        "wait",
        "existing_key",
        "stored_in_a_shadow",
        "chunked_value",
    ],
)
def test_only_an_ordinary_new_key_answers_before_its_verdict(write: Any) -> None:
    assert set_after_answer.answers_before_verdict(_write())
    assert not set_after_answer.answers_before_verdict(write)


@pytest.mark.asyncio
async def test_a_write_to_a_deleted_key_answers_before_its_verdict(monkeypatch) -> None:
    """Fails when the deleted head a write goes above counts as a live row of its key, or
    when the row does not go above it: it would stay hidden under the deletion."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    above = time.time_ns() + 60_000_000_000
    deleted = _existing_row().model_copy(
        update={"memory_key": "release_day", "tombstoned_at": _NOW, "version": above}
    )

    async def by_key(*_: Any, **__: Any) -> MemoryRow:
        return deleted

    pair_read_from(monkeypatch, by_key)
    out = await write_mod.handle_memory_set(_new())
    assert out.conflict_verdict == "pending" and out.memory_id != deleted.memory_id
    assert out.version > above and _tables(ch) == ["loom.memory"]
    await _steps_ran()
    assert _tables(ch) == ["loom.memory", "loom.memory_embeddings"]


@pytest.mark.asyncio
async def test_a_new_key_waits_for_its_verdict_while_the_steps_cap_is_reached(
    monkeypatch,
) -> None:
    """Fails when a writer faster than the steps after the answer starts more of them than
    `memory_set_verdict_steps_max`: past it a write waits, so the writer is slowed."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _queued(monkeypatch)
    _drops(monkeypatch)

    async def hangs(*_: Any, **__: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(set_after_answer, "_set_embed", hangs)
    monkeypatch.setattr(settings, "memory_set_verdict_steps_max", 1)
    await write_mod.handle_memory_set(_new())
    assert after_write.pending() == 1
    assert not set_after_answer.answers_before_verdict(_write())
    assert await after_write.drain(timeout_s=0.05) == 1
    assert set_after_answer.answers_before_verdict(_write())


@pytest.mark.asyncio
async def test_writes_sent_at_once_answer_before_their_verdict_up_to_the_cap(monkeypatch) -> None:
    """Every write decides while the first inserts are still in flight. Fails when a write is
    counted only once its row is stored: all of them then answer early and start a step."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    monkeypatch.setattr(settings, "memory_set_verdict_steps_max", 2)
    decided = 0
    all_decided = asyncio.Event()
    decide, land = set_after_answer.answers_before_verdict, set_after_answer._land_plain_clickhouse

    def decides(w: Any) -> bool:
        nonlocal decided
        decided += 1
        if decided == 5:
            all_decided.set()
        return decide(w)

    async def lands(*args: Any, **kw: Any) -> int:
        await all_decided.wait()
        return await land(*args, **kw)

    monkeypatch.setattr(set_after_answer, "answers_before_verdict", decides)
    monkeypatch.setattr(set_after_answer, "_land_plain_clickhouse", lands)
    writes = [write_mod.handle_memory_set(_new(memory_key=f"release_day_{n}")) for n in range(5)]
    outs = await asyncio.gather(*writes)
    assert [out.conflict_verdict for out in outs] == ["pending"] * 2 + ["clear"] * 3
    await _steps_ran()
    assert decide(_write()), "their steps ended"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fails", ["_store_label_state", "_land_plain_clickhouse", "supersede_same_key"]
)
async def test_a_write_that_fails_gives_its_place_back(monkeypatch, fails: str) -> None:
    """Before, during or after its insert; after it, once the stored row's step ends."""
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    monkeypatch.setattr(settings, "memory_set_verdict_steps_max", 1)

    async def raises(*_: Any, **__: Any) -> None:
        assert not set_after_answer.answers_before_verdict(_write()), "it holds the place"
        raise RuntimeError(f"{fails} failed")

    monkeypatch.setattr(set_after_answer, fails, raises)
    with pytest.raises(RuntimeError, match=f"{fails} failed"):
        await write_mod.handle_memory_set(_new())
    await _steps_ran()
    assert set_after_answer.answers_before_verdict(_write())


@pytest.mark.asyncio
async def test_a_write_cancelled_during_its_insert_gives_its_place_back(monkeypatch) -> None:
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    monkeypatch.setattr(settings, "memory_set_verdict_steps_max", 1)
    inserting = asyncio.Event()

    async def hangs(*_: Any, **__: Any) -> None:
        inserting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(set_after_answer, "_land_plain_clickhouse", hangs)
    write = asyncio.create_task(write_mod.handle_memory_set(_new()))
    await inserting.wait()
    assert not set_after_answer.answers_before_verdict(_write())
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write
    assert set_after_answer.answers_before_verdict(_write())


@pytest.mark.asyncio
async def test_a_step_cancelled_before_it_starts_gives_its_place_back(monkeypatch) -> None:
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    monkeypatch.setattr(settings, "memory_set_verdict_steps_max", 1)
    schedule = after_write.schedule

    def cancelled(*args: Any, **kw: Any) -> Any:
        step = schedule(*args, **kw)
        assert step is not None and step.cancel()
        return step

    monkeypatch.setattr(after_write, "schedule", cancelled)
    out = await write_mod.handle_memory_set(_new())
    assert out.conflict_verdict == "pending"
    await _steps_ran()
    assert set_after_answer.answers_before_verdict(_write())


def test_under_postgres_every_write_waits_for_the_verdict(monkeypatch) -> None:
    monkeypatch.setattr(set_after_answer.pg, "enabled", lambda: True)
    assert not set_after_answer.answers_before_verdict(_write())
