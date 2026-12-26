"""A curator's draft is a private review candidate: a namespace administrator reads it,
a person accepts it by hash, and the accepted text is that reviewer's fact. A person
who rewrites it stores their own text as their fact with the draft's citation, and the
draft closes without its text being served."""

from __future__ import annotations

import json
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.jwt import AuthInfo
from server.core.errors import (
    AuthInsufficientError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.pg_lease import PublicationPending
from server.knowledge.domain import citation_pointer
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.api.models_learnings import (
    LearningsListInput,
    LearningsQualityInput,
    LearningsReviewInput,
    LearningsReviewOutput,
)
from server.memory.app import (
    curator_draft_review,
    definition_queue,
    definition_review,
    learning_access,
    learnings,
    write,
)
from server.memory.app.provenance import writer_actor
from server.memory.domain import curator, lock
from server.memory.domain.definitions import (
    CURATOR_DRAFT_KIND,
    CURATOR_DRAFT_MIGRATION,
    DEFINITION_DRAFT_KINDS,
    LIVE_OPERATION_DRAFT_KIND,
    PRIVATE_CANDIDATE_KINDS,
)
from server.memory.store import learnings as repository
from server.memory.store import refusals
from server.memory.store.history import HistoryTarget
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH
from tests.unit.definition_queue_fake import install
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.single_user import NOT_LOCAL, NOT_THE_USER, from_peer, serve

CID = str(uuid.UUID(int=7))
KEY = "curator/gap/returns"
VALUE = "Returns are accepted within 30 days of delivery."
SHA = served_content_sha256(VALUE)
POINTER = {
    "kind": "document",
    "key": "handbook/returns",
    "version": 3,
    "sha256": "a" * 64,
    "recheck": [f"0:24:{'b' * 64}"],
    "run_id": "cur-0000000001",
    "redraft_of": "",
}
ALICE = principal("admin", subject="Alice", service_account=False)
ROBOT = principal("admin", subject="sa:robot")
READER = principal("viewer", subject="Rita", service_account=False)
# A reviewer's own text for the draft, the fact a rewrite stores it as, and the reason
# the closed draft holds.
REWRITE = "Returns are accepted within 30 days of delivery, with the receipt."
FACT = str(uuid.UUID(int=11))
MARKER = f"rewritten:{FACT}"


def draft(**over: Any) -> dict[str, Any]:
    return {
        "candidate_id": CID,
        "memory_key": KEY,
        "memory_type": "semantic",
        "proposed_value": json.dumps(VALUE),
        "supporter_count": 3,
        "confidence_avg": 0.0,
        "supporters": [],
        "rationale": "A model wrote this answer from the cited document.",
        "source_kind": CURATOR_DRAFT_KIND,
        "source_resource_id": "gap-1",
        "agent": "",
        "evidence": json.dumps(POINTER),
        "seeded_from_thread_id": None,
        "seeded_from_msg_id": None,
        "status": "pending",
        "proposed_at": datetime(2026, 1, 1),
        "decided_at": None,
        "decided_by": "",
        "decision_reason": "",
        "version": 10**19,
        **over,
    }


@pytest.fixture
def review(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The review's seams: the candidate it reads, the fact it writes and what the write
    answers or refuses with, the decision row it records, the live row under the draft's
    key, and whether the fleet is ready."""
    from server.auth import aliases, authz
    from server.core import leases

    state: dict[str, Any] = {
        "fence": install(monkeypatch),
        "candidate": draft(),
        "head": None,
        "fleet": True,
        "writes": [],
        "answer": MemorySetOutput(
            version=1, memory_key=KEY, memory_id=FACT, conflict_verdict="clear"
        ),
        "refusal": None,
        "decisions": [],
        "actors": [],
    }

    async def find(*a: Any, **kw: Any) -> Any:
        return state["candidate"]

    async def decide(row: dict[str, Any]) -> None:
        state["decisions"].append(row)
        state["candidate"] = {**state["candidate"], **row}

    async def put(input: MemorySetInput) -> MemorySetOutput:
        state["writes"].append(input)
        # The actor `memory.set` stamps the fact row with.
        state["actors"].append(writer_actor())
        if state["refusal"] is not None:
            raise state["refusal"]
        answer: MemorySetOutput = state["answer"]
        if not answer.noop:
            # The row the write stored is the key's head from here on.
            state["head"] = held(input.value, trace=input.source_trace)
        return answer

    async def head(identity: Any, key: str, **kw: Any) -> Any:
        assert (identity.agent, identity.user_id, identity.session_id) == ("loom-curator", "-", "-")
        assert key == KEY and kw["strong"] and not kw["include_expired"]
        return state["head"]

    async def admits(self: authz.CachedGate, namespace: str, role: Role) -> bool:
        assert (self.org, namespace, role) == (ORG, NAMESPACE, Role.ADMIN)
        return Role.ADMIN in self.auth.roles

    async def read_aliases(org: str, subject: str, ch: Any) -> list[str]:
        return [subject]

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == CURATOR_DRAFT_MIGRATION
        return bool(state["fleet"])

    @asynccontextmanager
    async def claim(name: str, **kw: Any) -> Any:
        assert name == f"definition.review/{ORG}/{NAMESPACE}/{CID}"
        yield True

    monkeypatch.setattr(leases, "holding", claim)
    monkeypatch.setattr(authz.CachedGate, "admits", admits)
    monkeypatch.setattr(aliases, "read_aliases", read_aliases)
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(learnings.learnings_repo, "find_candidate", find)
    monkeypatch.setattr(learnings.learnings_repo, "insert_row", decide)
    monkeypatch.setattr(curator_draft_review.memory_repo, "get_by_key", head)
    monkeypatch.setattr(write, "handle_memory_set", put)
    return state


def held(text: str, *, trace: str = f"curator:{CID}", memory_id: str = FACT) -> SimpleNamespace:
    """A live row under the draft's key, as the review reads the key's head."""
    return SimpleNamespace(source_trace=trace, value=text, memory_id=memory_id)


def rewritten(**over: Any) -> dict[str, Any]:
    """A draft a rewrite closed, as the fact `FACT`."""
    return draft(status="rejected", decision_reason=MARKER, decided_by="human:Alice", **over)


def request(decision: str = "promote", **kw: Any) -> LearningsReviewInput:
    return LearningsReviewInput(
        org=ORG, namespace=NAMESPACE, candidate_id=CID, decision=decision, **kw
    )


async def decide(auth: AuthInfo | None, decision: str = "promote", **kw: Any) -> Any:
    with acting_as(auth):
        return await learnings.handle_learnings_review(request(decision, **kw))


# ---- visibility


async def test_every_visibility_use_takes_the_private_tuple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a list, quality, erasure or scrub statement, the queue's erasure fence
    or the lineage gate still filters on the definition kinds alone."""
    assert PRIVATE_CANDIDATE_KINDS == (
        *DEFINITION_DRAFT_KINDS,
        CURATOR_DRAFT_KIND,
        LIVE_OPERATION_DRAFT_KIND,
    )
    private = list(PRIVATE_CANDIDATE_KINDS)
    ch = RecordingCH(strict=False)
    ch.install(monkeypatch)
    monkeypatch.setattr(repository, "_default_client", lambda: ch)

    with acting_as(READER):
        monkeypatch.setattr(learnings, "private_candidates_visible", _no)
        await learnings.handle_learnings_list(LearningsListInput(org=ORG, namespace=NAMESPACE))
        await learnings.handle_learnings_quality(
            LearningsQualityInput(org=ORG, namespace=NAMESPACE, source_kind=CURATOR_DRAFT_KIND)
        )
    await repository.private_candidate_namespaces("org = {org:String}", {"org": ORG})
    await repository.private_candidates_after(ORG, NAMESPACE, "")
    await repository.scrub_private_candidate(ORG, NAMESPACE, CID)

    listed, counted = ch.statements("ORDER BY proposed_at"), ch.statements("approve_ratio")
    assert "source_kind NOT IN {excluded_kinds:Array(String)}" in listed[0].sql
    assert listed[0].params["excluded_kinds"] == private
    # A viewer who asks for the kind by name still gets no count of it.
    assert "source_kind NOT IN {private_kinds:Array(String)}" in counted[0].sql
    assert (counted[0].params["private_kinds"], counted[0].params["draft_admin_ns"]) == (
        private,
        [],
    )
    assert ch.statements("SELECT DISTINCT namespace")[0].params["private_kinds"] == private
    assert ch.statements("toString(candidate_id) >")[0].params["kinds"] == private
    scrub = ch.statements("ALTER TABLE loom.learnings_queue UPDATE")[0]
    assert scrub.params["kinds"] == private and "evidence = ''" in scrub.sql

    monkeypatch.setattr(learning_access, "private_candidates_visible", _no)
    assert not await learning_access.candidate_visible(ORG, NAMESPACE, CURATOR_DRAFT_KIND)
    assert await learning_access.candidate_visible(ORG, NAMESPACE, "conversation_seeder")

    # The queue's writer fence is the erasure fence: a draft row takes it.
    fence = install(monkeypatch)
    await definition_queue.persist({**draft(), "org": ORG, "namespace": NAMESPACE})
    assert len(fence.reads) == 1 and len(ch.inserted("learnings_queue")) == 1
    await definition_queue.persist(
        {**draft(source_kind="conversation_seeder"), "org": ORG, "namespace": NAMESPACE}
    )
    assert len(fence.reads) == 1


async def _no(*a: Any, **kw: Any) -> bool:
    return False


async def test_only_an_admin_gets_a_draft_entry_with_its_hash_and_pointer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the entry of a draft lacks the hash a reviewer accepts it by or its
    pointer, or when another candidate's entry carries either."""
    rows = [draft(), draft(candidate_id=str(uuid.UUID(int=8)), source_kind="conversation_seeder")]
    ch = RecordingCH().on("FROM loom.learnings_queue FINAL", rows)
    monkeypatch.setattr(repository, "_default_client", lambda: ch)
    with acting_as(None):
        out = await learnings.handle_learnings_list(
            LearningsListInput(org=ORG, namespace=NAMESPACE)
        )
    entry, other = out.rows
    assert (entry.content_sha256, entry.evidence) == (SHA, POINTER)
    assert (other.content_sha256, other.evidence) == ("", None)
    assert "evidence" in ch.statements("ORDER BY proposed_at")[0].sql


# ---- review


@pytest.mark.parametrize(
    ("auth", "approved", "refusal"),
    [
        (ROBOT, SHA, AuthInsufficientError),
        (ALICE, "", PreconditionFailedError),
        (ALICE, "b" * 64, PreconditionFailedError),
        (ALICE, SHA, None),
    ],
    ids=["service account", "no hash", "another hash", "the hash served"],
)
async def test_promote_needs_a_person_and_the_hash(
    review: dict[str, Any], auth: AuthInfo, approved: str, refusal: type[Exception] | None
) -> None:
    """Fails when any case but the last promotes, or a refusal writes anything."""
    if refusal is None:
        out = await decide(auth, approved_sha256=approved)
        assert (out.new_status, out.promoted_to_shared) == ("promoted", True)
        assert len(review["writes"]) == 1 and review["decisions"][0]["status"] == "promoted"
        return
    with pytest.raises(refusal) as refused:
        await decide(auth, approved_sha256=approved)
    assert not review["writes"] and not review["decisions"]
    # The 409 never returns the stored hash: a reviewer approves text they have read.
    assert SHA not in str(getattr(refused.value, "payload", "")) + str(refused.value)


async def test_a_draft_is_promoted_only_to_memory(review: dict[str, Any]) -> None:
    """Fails when a draft reaches the knowledge store, which serves it without the
    curator's identity or its pointer."""
    for destination in ("knowledge", "both"):
        with pytest.raises(ValidationError):
            await decide(ALICE, approved_sha256=SHA, destination=destination)
    assert not review["writes"] and not review["decisions"]


async def test_reject_needs_admin_only(
    review: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a viewer rejects, or an administrator's service account cannot."""
    with pytest.raises(HTTPException) as missing:
        await decide(READER, "reject")
    assert missing.value.status_code == 404
    assert missing.value.detail == {"code": "RESOURCE_NOT_FOUND"}
    assert not review["decisions"]

    out = await decide(ROBOT, "reject", approved_sha256="ignored", reason="not our policy")
    assert (out.new_status, out.promoted_to_shared) == ("rejected", False)
    assert not review["writes"]
    row = review["decisions"][0]
    assert (row["status"], row["decided_by"]) == ("rejected", "process:sa:robot")
    # The decided row keeps the draft's pointer and its first proposal time.
    assert row["evidence"] == json.dumps(POINTER) and row["proposed_at"] == datetime(2026, 1, 1)
    assert row["version"] > 10**19


async def test_an_accepted_draft_is_a_cited_row(review: dict[str, Any]) -> None:
    """Fails when the write lacks `absent`, `derived` or the curator agent, when the row
    or the decision is stamped with another actor, when `fact()` writes another grade
    than `cited`, or an `evidence` that `citation_pointer.parse` does not read back as
    the draft's reference."""
    await decide(ALICE, approved_sha256=SHA, approver="forged")
    (fact,) = review["writes"]
    assert (fact.org, fact.namespace, fact.agent, fact.user_id, fact.session_id) == (
        ORG,
        NAMESPACE,
        "loom-curator",
        "-",
        "-",
    )
    assert (fact.memory_key, fact.memory_type, fact.value, fact.tags) == (
        KEY,
        "semantic",
        VALUE,
        [],
    )
    assert (fact.if_match_sha256, fact.source_class) == ("absent", "derived")
    assert (fact.source_trace, fact.source_resource_id) == (f"curator:{CID}", POINTER["key"])
    # A draft made before a pointer held the document's hash: the reference names the
    # candidate's namespace, counts nothing missed and holds no document hash, so no
    # read compares the document with it. The pass stays on the candidate.
    reference = {
        "kind": "document",
        "namespace": NAMESPACE,
        "key": POINTER["key"],
        "version": 3,
        "sha256": "a" * 64,
        "doc_sha256": "",
        "recheck": POINTER["recheck"],
        "missed": 0,
    }
    assert fact._grounding == "cited"
    assert citation_pointer.parse(fact._grounding, fact._evidence, NAMESPACE) == [reference]
    assert "run_id" not in fact._evidence and "redraft_of" not in fact._evidence
    assert review["decisions"][0]["decided_by"] == "human:Alice"

    state = write._SetWrite(
        input=fact,
        version=1,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value=json.dumps(VALUE),
        new_sha=SHA,
    )
    with acting_as(ALICE):
        write._set_build_memory_row(state)
    row = state.memory_row
    assert (row["actor"], row["source_class"]) == ("human:Alice", "derived")
    assert (row["grounding"], row["evidence"]) == ("cited", fact._evidence)

    # A pointer with the document's hash and another namespace keeps both.
    hashed = {**POINTER, "namespace": "handbooks", "doc_sha256": "c" * 64, "missed": 0}
    kept = curator_draft_review.fact(ORG, NAMESPACE, draft(evidence=json.dumps(hashed)))
    (stored,) = citation_pointer.parse(kept._grounding, kept._evidence, NAMESPACE)
    assert stored == {**reference, "namespace": "handbooks", "doc_sha256": "c" * 64}


async def test_a_draft_that_cites_no_document_is_not_promoted(review: dict[str, Any]) -> None:
    """Fails when a draft with no pointer is written as a fact resting on a document."""
    review["candidate"] = draft(evidence="")
    with pytest.raises(ValidationError):
        await decide(ALICE, approved_sha256=SHA)
    assert not review["writes"] and not review["decisions"]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("promote", "reject"),
        ("reject", "promote"),
        ("rewrite", "promote"),
        ("rewrite", "reject"),
        ("promote", "rewrite"),
        ("reject", "rewrite"),
    ],
    ids=str,
)
async def test_a_decided_draft_refuses_the_other_decision(
    review: dict[str, Any], first: str, second: str
) -> None:
    """Each order of two different decisions that meet: fails when both succeed, when
    the fact and the candidate's state disagree, or when a rewritten draft, stored as
    `rejected`, takes a rejection as the repeat of its own decision."""

    async def send(decision: str) -> Any:
        text = {"value": REWRITE} if decision == "rewrite" else {}
        return await decide(ALICE, decision, approved_sha256=SHA, **text)

    await send(first)
    with pytest.raises(PreconditionFailedError) as refused:
        await send(second)
    made = {"promote": "promoted", "reject": "rejected", "rewrite": "rewritten"}[first]
    assert str(refused.value) == f"this draft is already {made}"
    assert [row["status"] for row in review["decisions"]] == [
        "promoted" if first == "promote" else "rejected"
    ]
    assert len(review["writes"]) == (0 if first == "reject" else 1)
    # A repeat of the decision made answers it and writes nothing more.
    again = await send(first)
    assert (again.new_status, again.decision) == (review["decisions"][0]["status"], made)
    assert len(review["decisions"]) == 1 and len(review["writes"]) <= 1


async def test_a_promotion_interrupted_after_the_write_completes_on_retry(
    review: dict[str, Any],
) -> None:
    """Fails when a repeat writes the fact twice (which `absent` refuses, leaving the
    draft pending for ever), or records a promotion over another row under the key."""
    review["head"] = SimpleNamespace(source_trace=f"curator:{CID}", value=VALUE)
    out = await decide(ALICE, approved_sha256=SHA)
    assert out.new_status == "promoted" and not review["writes"]
    assert review["decisions"][0]["status"] == "promoted"

    for other in (
        SimpleNamespace(source_trace="", value=VALUE),
        SimpleNamespace(source_trace=f"curator:{CID}", value="Another text."),
    ):
        review.update(candidate=draft(), head=other, writes=[], decisions=[])
        await decide(ALICE, approved_sha256=SHA)
        # The write is sent, and its `absent` precondition is what refuses it.
        assert [w.if_match_sha256 for w in review["writes"]] == ["absent"]


# ---- rewrite

OTHER = str(uuid.UUID(int=12))


@pytest.mark.parametrize(
    ("stored", "head", "text", "refusal", "written", "closed_on"),
    [
        (draft(), None, REWRITE, None, 1, FACT),
        (draft(), held("An earlier rewrite.", memory_id=OTHER), REWRITE, None, 0, OTHER),
        (draft(), held(VALUE), REWRITE, "send `promote` to close it", 0, ""),
        (draft(), held("Returns need a receipt.", trace=""), REWRITE, "absent", 1, ""),
        (rewritten(), held(REWRITE), REWRITE, None, 0, ""),
        (rewritten(), held(REWRITE), "Another text.", "already rewritten", 0, ""),
        (rewritten(), held(REWRITE, memory_id=OTHER), REWRITE, "already rewritten", 0, ""),
        (rewritten(), None, REWRITE, "already rewritten", 0, ""),
        (
            draft(status="rejected", decision_reason="out of date"),
            None,
            REWRITE,
            "already rejected",
            0,
            "",
        ),
        (draft(status="promoted"), held(VALUE), REWRITE, "already promoted", 0, ""),
    ],
    ids=[
        "pending, the key is free",
        "pending, a rewrite stopped after its write",
        "pending, an acceptance stopped after its write",
        "pending, the key holds another row",
        "rewritten, the same text",
        "rewritten, another text",
        "rewritten, another fact under the key",
        "rewritten, the fact is gone",
        "rejected",
        "promoted",
    ],
)
async def test_the_transition_table(
    review: dict[str, Any],
    stored: dict[str, Any],
    head: Any,
    text: str,
    refusal: str | None,
    written: int,
    closed_on: str,
) -> None:
    """A rewrite of each stored state. Fails when a row sends another number of writes,
    closes the draft on another fact or not at all, or answers where it should refuse:
    a second version under the key, a draft closed over an acceptance's text, and a
    repeat answered over a fact that is gone or holds other words."""
    review.update(candidate=stored, head=head)
    if refusal == "absent":
        # The write's own precondition refuses a key another row holds.
        review["refusal"] = _refused(409, "PRECONDITION_FAILED")
    if refusal is not None:
        with pytest.raises((PreconditionFailedError, HTTPException)) as refused:
            await decide(ALICE, "rewrite", approved_sha256=SHA, value=text)
        if refusal != "absent":
            assert refusal in str(refused.value)
        assert not review["decisions"] and not review["fence"].holders
        assert [w.if_match_sha256 for w in review["writes"]] == ["absent"] * written
        return
    out = await decide(ALICE, "rewrite", approved_sha256=SHA, value=text)
    assert (out.new_status, out.decision, out.promoted_to_shared) == (
        "rejected",
        "rewritten",
        False,
    )
    assert out.memory_id == (closed_on or FACT)
    assert len(review["writes"]) == written and not review["fence"].holders
    if closed_on:
        (row,) = review["decisions"]
        assert (row["status"], row["decision_reason"]) == ("rejected", f"rewritten:{closed_on}")
        assert row["decided_by"] == "human:Alice" and row["evidence"] == json.dumps(POINTER)
    else:
        assert not review["decisions"]


@pytest.mark.parametrize(
    ("auth", "body", "refusal", "reason"),
    [
        (ROBOT, {"approved_sha256": SHA, "value": REWRITE}, AuthInsufficientError, None),
        (ALICE, {"approved_sha256": "b" * 64, "value": REWRITE}, PreconditionFailedError, None),
        (
            ALICE,
            {"approved_sha256": SHA, "value": REWRITE, "destination": "both"},
            ValidationError,
            None,
        ),
        (ALICE, {"approved_sha256": SHA}, ValidationError, None),
        (ALICE, {"approved_sha256": SHA, "value": " \n"}, ValidationError, None),
        (
            ALICE,
            {"approved_sha256": SHA, "value": REWRITE, "reason": "clearer"},
            ValidationError,
            None,
        ),
        (ALICE, {"approved_sha256": SHA, "value": VALUE}, ValidationError, "same_as_draft"),
    ],
    ids=[
        "a service account",
        "another hash",
        "another destination",
        "no text",
        "a blank text",
        "a reason",
        "the draft's own text",
    ],
)
async def test_a_rewrite_needs_a_person_the_hash_and_a_text(
    review: dict[str, Any],
    auth: AuthInfo,
    body: dict[str, Any],
    refusal: type[Exception],
    reason: str | None,
) -> None:
    """Fails when any of these rewrites writes a fact or a decision, or when the draft's
    own text is refused without the reason a client reads."""
    with pytest.raises(refusal) as refused:
        await decide(auth, "rewrite", **body)
    assert not review["writes"] and not review["decisions"]
    assert getattr(refused.value, "extra", {}).get("reason") == reason
    assert SHA not in str(refused.value)


@pytest.mark.parametrize(
    ("stored", "head"),
    [
        (draft(), held("An earlier rewrite.", memory_id=OTHER)),
        (draft(), held(VALUE)),
        (rewritten(), held(REWRITE)),
        (draft(status="rejected", decision_reason="out of date"), None),
    ],
    ids=["a rewrite stopped", "an acceptance stopped", "rewritten", "rejected"],
)
async def test_the_drafts_own_text_is_refused_in_every_state(
    review: dict[str, Any], stored: dict[str, Any], head: Any
) -> None:
    """Fails when a rewrite that sends the draft's own text closes a draft, writes a
    fact, or is refused without the reason a client reads, in a state where the key
    already holds a fact of this draft or the draft is decided."""
    review.update(candidate=stored, head=head)
    with pytest.raises(ValidationError) as refused:
        await decide(ALICE, "rewrite", approved_sha256=SHA, value=VALUE)
    assert refused.value.extra["reason"] == "same_as_draft"
    assert not review["writes"] and not review["decisions"]
    assert not review["fence"].holders


async def test_an_answer_without_the_decision_is_read(review: dict[str, Any]) -> None:
    """Fails when the answer of a build that serves no `decision` and no `memory_id`
    does not decode, or when an answer of this build leaves `decision` empty."""
    older = {"candidate_id": CID, "new_status": "promoted", "decided_at": "2030-01-01T00:00:00Z"}
    read = LearningsReviewOutput.model_validate(older)
    assert (read.decision, read.memory_id) == ("", "")
    required = LearningsReviewOutput.model_json_schema()["required"]
    assert "decision" not in required and "memory_id" not in required

    assert (await decide(ALICE, approved_sha256=SHA)).decision == "promoted"
    review.update(candidate=draft(), head=None, writes=[], decisions=[])
    assert (await decide(ROBOT, "reject", reason="As it reads.")).decision == "rejected"
    review.update(candidate=draft(), head=None, writes=[], decisions=[])
    rewrote = await decide(ALICE, "rewrite", approved_sha256=SHA, value=REWRITE)
    assert rewrote.decision == "rewritten"


async def test_only_a_curator_draft_is_rewritten(review: dict[str, Any]) -> None:
    """Fails when a rewrite of another candidate writes anything, when a draft that
    cites no document is rewritten, or when a promotion or a rejection takes a `value`."""
    review["candidate"] = draft(source_kind="conversation_seeder")
    with pytest.raises(ValidationError):
        await decide(ALICE, "rewrite", approved_sha256=SHA, value=REWRITE)
    review["candidate"] = draft(evidence="")
    with pytest.raises(ValidationError):
        await decide(ALICE, "rewrite", approved_sha256=SHA, value=REWRITE)
    review["candidate"] = draft()
    for decision in ("promote", "reject"):
        with pytest.raises(ValidationError):
            await decide(ALICE, decision, approved_sha256=SHA, value=REWRITE)
    assert not review["writes"] and not review["decisions"]


async def test_the_rewritten_row_is_the_reviewers_fact(review: dict[str, Any]) -> None:
    """Fails when the write declares a `source_class`, lacks the grade `cited` or the
    draft's reference, names another identity, key or trace than an acceptance's, or
    when the row or the decision is stamped with another actor than the reviewer."""
    note_budget_shape("")
    out = await decide(ALICE, "rewrite", approved_sha256=SHA, value=REWRITE, approver="forged")
    assert (out.decision, out.memory_id, out.report_id) == ("rewritten", FACT, "")
    assert current_budget_shape() == "rewrite"
    (fact,) = review["writes"]
    accepted = curator_draft_review.fact(ORG, NAMESPACE, draft())
    for field in (
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
        "memory_type",
        "tags",
        "if_match_sha256",
        "source_trace",
        "source_resource_id",
        "_grounding",
        "_evidence",
    ):
        assert getattr(fact, field) == getattr(accepted, field), field
    assert (fact.agent, fact.if_match_sha256) == ("loom-curator", "absent")
    assert (fact.source_trace, fact._grounding) == (f"curator:{CID}", "cited")
    assert (
        citation_pointer.parse(fact._grounding, fact._evidence, NAMESPACE)[0]["key"]
        == POINTER["key"]
    )
    # The words are the reviewer's: their text, and the class of any statement of theirs.
    assert (fact.value, fact.source_class, accepted.source_class) == (REWRITE, None, "derived")
    assert review["actors"] == ["human:Alice"]
    (closed,) = review["decisions"]
    assert (closed["status"], closed["decision_reason"]) == ("rejected", MARKER)
    assert (closed["decided_by"], closed["proposed_value"]) == ("human:Alice", json.dumps(VALUE))

    state = write._SetWrite(
        input=fact,
        version=1,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value=json.dumps(REWRITE),
        new_sha=served_content_sha256(REWRITE),
    )
    with acting_as(ALICE):
        write._set_build_memory_row(state)
    row = state.memory_row
    assert (row["actor"], row["source_class"]) == ("human:Alice", "asserted")
    assert (row["grounding"], row["evidence"]) == ("cited", fact._evidence)


def test_the_marker_is_read_only_from_a_rejected_draft_with_an_id() -> None:
    """Fails when a reason with no id, a promoted row that holds the marker, or a reason
    a reviewer wrote by hand reads as rewritten, or when another candidate's row does."""
    assert curator.rewritten_reason(FACT) == MARKER
    assert curator.rewritten_fact("rejected", MARKER) == FACT
    for status, reason in (
        ("rejected", "rewritten:"),
        ("rejected", "rewritten:not-an-id"),
        ("promoted", MARKER),
        ("pending", MARKER),
        ("rejected", "rewritten by hand"),
        ("rejected", f" {MARKER}"),
        ("rejected", ""),
    ):
        assert curator.rewritten_fact(status, reason) == "", (status, reason)
    assert curator_draft_review.state(rewritten()) == "rewritten"
    assert curator_draft_review.state(draft(status="rejected", decision_reason="no")) == "rejected"
    assert curator_draft_review.decided(rewritten()) == ("rewritten", FACT)
    assert curator_draft_review.decided(draft(decision_reason=MARKER)) == ("", "")
    assert curator_draft_review.decided(draft(status="promoted", decision_reason=MARKER)) == (
        "promoted",
        "",
    )
    # A rejection of another candidate, stored before the prefix was reserved.
    assert curator_draft_review.decided(rewritten(source_kind="conversation_seeder")) == (
        "rejected",
        "",
    )


async def test_the_list_serves_the_decision_and_the_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `learnings.list` serves a rewritten draft as a plain rejection or
    without its fact, or serves `rewritten` for a candidate that is no draft."""
    rows = [
        rewritten(),
        draft(candidate_id=str(uuid.UUID(int=8)), status="rejected", decision_reason="no"),
        rewritten(candidate_id=str(uuid.UUID(int=9)), source_kind="conversation_seeder"),
        draft(candidate_id=str(uuid.UUID(int=10))),
    ]
    ch = RecordingCH().on("FROM loom.learnings_queue FINAL", rows)
    monkeypatch.setattr(repository, "_default_client", lambda: ch)
    with acting_as(None):
        out = await learnings.handle_learnings_list(
            LearningsListInput(org=ORG, namespace=NAMESPACE, status="rejected")
        )
    assert [(e.status, e.decision, e.memory_id) for e in out.rows] == [
        ("rejected", "rewritten", FACT),
        ("rejected", "rejected", ""),
        ("rejected", "rejected", ""),
        ("pending", "", ""),
    ]


@pytest.mark.parametrize("kind", [CURATOR_DRAFT_KIND, "query_history", "memory_supporters"])
@pytest.mark.parametrize("decision", ["promote", "reject", "rewrite"])
async def test_a_reason_that_begins_with_the_marker_is_refused(
    review: dict[str, Any], kind: str, decision: str
) -> None:
    """Fails when a caller's reason stores the marker only a rewrite writes, on any
    decision of any candidate: a rejected draft would then read as rewritten."""
    review["candidate"] = draft(source_kind=kind)
    with pytest.raises(ValidationError):
        await decide(ALICE, decision, approved_sha256=SHA, reason=f"{MARKER} by hand")
    assert not review["writes"] and not review["decisions"]


async def test_a_reason_that_only_resembles_the_marker_is_kept(review: dict[str, Any]) -> None:
    """Fails when a reason without the prefix is refused, or reads as a rewrite."""
    out = await decide(ALICE, "reject", reason="rewritten by hand elsewhere")
    assert (out.new_status, out.decision, out.memory_id) == ("rejected", "rejected", "")
    assert curator_draft_review.state(review["candidate"]) == "rejected"


async def test_a_committed_write_awaiting_publication_closes_the_draft_with_the_heads_id(
    review: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write committed under the Postgres memory authority answers no row. Fails when
    the draft then stays pending though its fact is committed, is closed on no fact, or
    is closed when the key's head is not the row this review wrote."""

    async def committed(input: MemorySetInput) -> MemorySetOutput:
        review["writes"].append(input)
        review["head"] = held(input.value, trace=input.source_trace, memory_id=OTHER)
        raise PublicationPending()

    monkeypatch.setattr(write, "handle_memory_set", committed)
    out = await decide(ALICE, "rewrite", approved_sha256=SHA, value=REWRITE)
    assert (out.decision, out.memory_id) == ("rewritten", OTHER)
    assert review["decisions"][0]["decision_reason"] == f"rewritten:{OTHER}"
    assert len(review["writes"]) == 1 and not review["fence"].holders

    # The head read finds no row of this draft: nothing names the fact, so the draft
    # stays pending and the retry closes it on the row once it is readable.
    async def unread(input: MemorySetInput) -> MemorySetOutput:
        raise PublicationPending()

    review.update(candidate=draft(), head=None, decisions=[])
    monkeypatch.setattr(write, "handle_memory_set", unread)
    with pytest.raises(PublicationPending):
        await decide(ALICE, "rewrite", approved_sha256=SHA, value=REWRITE)
    assert not review["decisions"]


def test_the_audit_subject_holds_no_rewrite_text() -> None:
    """Fails when the audit row of a rewrite keeps the reviewer's text, or a hash of it,
    and not its length alone: the text is marked `LedgerWithheld`."""
    with acting_as(ALICE):
        subject = learnings.learnings_review_audit_subject(
            request("rewrite", approved_sha256=SHA, value=REWRITE), None
        )
    assert subject["value"] == {"chars": len(REWRITE)}
    assert (subject["decision"], subject["approver"]) == ("rewrite", "human:Alice")
    assert REWRITE not in json.dumps(subject)


def test_a_rewrite_is_at_most_two_thousand_characters() -> None:
    """Fails when the op takes a longer text than the review's field allows."""
    assert request("rewrite", value="a" * 2000).value == "a" * 2000
    with pytest.raises(ValueError, match="at most 2000 characters"):
        request("rewrite", value="a" * 2001)


async def test_a_rewritten_report_draft_answers_its_report_id(review: dict[str, Any]) -> None:
    """Fails when a rewrite of a draft that answers a report names no report, on the
    first answer or on its repeat: the reviewer's fact can resolve the report."""
    review["candidate"] = answering()
    for _ in range(2):
        out = await decide(ALICE, "rewrite", approved_sha256=SHA, value=REWRITE)
        assert (out.decision, out.memory_id, out.report_id) == ("rewritten", FACT, REPORT)
    assert len(review["writes"]) == 1 and len(review["decisions"]) == 1


REPORT = "7c1d9a40-0000-4000-8000-00000000002a"


def answering(**over: Any) -> dict[str, Any]:
    """A draft that answers the missing-knowledge report `REPORT`: its candidate names the
    report as its source."""
    return draft(source_resource_id=f"report:{REPORT}", **over)


async def test_an_accepted_report_draft_answers_its_report_id(review: dict[str, Any]) -> None:
    """Fails when the id is missing on the first acceptance, on a repeat of a row already
    `promoted`, or on a retry that finds the fact written; fails when a gap's draft or a
    rejected draft answers one."""
    review["candidate"] = answering()
    first = await decide(ALICE, approved_sha256=SHA)
    assert (first.new_status, first.report_id) == ("promoted", REPORT)
    assert len(review["writes"]) == 1 and len(review["decisions"]) == 1
    # The row reads `promoted` now: the repeat writes nothing and names the report again.
    again = await decide(ALICE, approved_sha256=SHA)
    assert (again.new_status, again.report_id) == ("promoted", REPORT)
    assert len(review["writes"]) == 1 and len(review["decisions"]) == 1

    # A review that stopped after the fact's write: the retry finds it and writes the row.
    review.update(
        candidate=answering(),
        head=SimpleNamespace(source_trace=f"curator:{CID}", value=VALUE),
        writes=[],
        decisions=[],
    )
    retried = await decide(ALICE, approved_sha256=SHA)
    assert (retried.new_status, retried.report_id) == ("promoted", REPORT)
    assert not review["writes"] and len(review["decisions"]) == 1

    # A rejection resolves nothing, on its first answer and on its repeat.
    review.update(candidate=answering(), head=None, writes=[], decisions=[])
    for _ in range(2):
        rejected = await decide(ALICE, "reject", reason="The page is out of date.")
        assert (rejected.new_status, rejected.report_id) == ("rejected", "")

    # A draft that answers a repeated question names no report.
    review.update(candidate=draft(), head=None, writes=[], decisions=[])
    for _ in range(2):
        gap = await decide(ALICE, approved_sha256=SHA)
        assert (gap.new_status, gap.report_id) == ("promoted", "")

    # Another producer's candidate whose source id reads like a report's names none.
    other = answering(source_kind="conversation_seeder")
    assert curator_draft_review.report_of(other) == ""
    assert curator_draft_review.report_of(answering()) == REPORT


async def test_the_review_reads_no_report(
    review: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report is gone. Fails when the review reads `loom.knowledge_reports`, or
    answers no id: the id is the one the draft stores."""
    review["candidate"] = answering()
    # Every statement the review sends past its seams fails here: no report is held, and
    # none is asked for.
    ch = RecordingCH().install(monkeypatch)
    out = await decide(ALICE, approved_sha256=SHA)
    assert (out.new_status, out.report_id) == ("promoted", REPORT)
    again = await decide(ALICE, approved_sha256=SHA)
    assert again.report_id == REPORT
    assert ch.calls == []


def _refused(status: int, code: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code})


@pytest.mark.parametrize(
    "refusal",
    [
        _refused(409, "PRECONDITION_FAILED"),
        _refused(409, "PINNED_CONFLICT"),
        _refused(422, "BLACKLISTED"),
        lock.refusal(SimpleNamespace(memory_key=KEY), "value", op="memory.set", mode="read_only"),
        refusals._refused(),
    ],
    ids=[
        "a row now under the key",
        "a pinned conflict",
        "the blacklist",
        "a locked row under the key",
        "a text a deletion refuses",
    ],
)
async def test_a_refused_write_releases_the_writer_fence(
    review: dict[str, Any], refusal: Exception
) -> None:
    """Fails when a refusal `memory.set` raises before its insert decides the draft, or
    leaves the org's writer fence to expire: until it does, every other write of a
    private candidate in the org is refused, a rejection of this draft included."""
    review["refusal"] = refusal
    with pytest.raises(type(refusal)) as refused:
        await decide(ALICE, approved_sha256=SHA)
    assert refused.value is refusal
    assert len(review["writes"]) == 1 and not review["decisions"]
    assert not review["fence"].holders

    review["refusal"] = None
    out = await decide(ROBOT, "reject")
    assert out.new_status == "rejected" and not review["fence"].holders


async def test_a_suite_refusal_is_a_known_outcome(review: dict[str, Any]) -> None:
    """Fails when a required suite's refusal of a draft's write, raised at the commit
    before any insert, decides the draft or leaves the org's writer fence to expire."""
    from server.core.errors import ChecksRequiredError
    from server.memory.domain.suite_gate import Held

    refusal = ChecksRequiredError(
        [Held(KEY, "glossary", 2, "missing", 0, 0, 0, "c" * 64, False, (ORG, NAMESPACE, KEY))]
    )
    assert curator_draft_review.outcome_known(refusal)
    review["refusal"] = refusal
    with pytest.raises(ChecksRequiredError) as refused:
        await decide(ALICE, approved_sha256=SHA)
    assert refused.value is refusal
    assert len(review["writes"]) == 1 and not review["decisions"]
    assert not review["fence"].holders


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("the connection dropped"),
        _refused(503, "BACKEND_UNAVAILABLE"),
        ValidationError("the value cannot be stored"),
    ],
    ids=["a dropped connection", "an unavailable backend", "a refusal of no known kind"],
)
async def test_a_write_of_unknown_outcome_keeps_the_writer_fence(
    review: dict[str, Any], failure: Exception
) -> None:
    """Fails when a write that may have stored its row releases the fence a namespace
    erasure takes, which lets the erasure pass a row still on its way."""
    review["refusal"] = failure
    with pytest.raises(type(failure)):
        await decide(ALICE, approved_sha256=SHA)
    assert not review["decisions"]
    (holder,) = review["fence"].holders.values()
    assert holder.retained


async def test_a_draft_another_row_already_states_stays_pending(
    review: dict[str, Any],
) -> None:
    """Fails when a write `memory.set` merged into a row that already states the text,
    which stores nothing under the draft's key, is recorded as a promotion: no row would
    carry the reviewer, the draft's trace or its pointer."""
    review["answer"] = MemorySetOutput(
        version=1,
        memory_key=KEY,
        merged_into_key="handbook/returns-window",
        conflict_verdict="merge",
        noop=True,
    )
    with pytest.raises(PreconditionFailedError) as refused:
        await decide(ALICE, approved_sha256=SHA)
    assert "handbook/returns-window" in str(refused.value)
    assert len(review["writes"]) == 1 and not review["decisions"]
    assert not review["fence"].holders


async def test_review_waits_for_the_fleet(review: dict[str, Any]) -> None:
    """Fails when a draft is decided while a replica that lists it to viewers serves."""
    review["fleet"] = False
    for decision in ("promote", "reject"):
        with pytest.raises(OverloadedError):
            await decide(ALICE, decision, approved_sha256=SHA)
    assert not review["writes"] and not review["decisions"]


def test_the_fleet_constant_names_the_migration_file() -> None:
    """Fails when the constant is not the number of the file that adds the column: a
    renumbered file would open the gate on a fleet without it."""
    migrations = Path(__file__).parents[2] / "schemas" / "migrations"
    body = (migrations / f"{CURATOR_DRAFT_MIGRATION:03d}_curator_draft_evidence.sql").read_text()
    assert "ALTER TABLE loom.learnings_queue" in body and "`evidence`" in body


def test_one_constant_names_the_kind() -> None:
    """Fails when server code spells the kind a second time: a reader of the other
    spelling, such as the question walk's claim check, could drift from the queue's."""
    server = Path(__file__).parents[2] / "server"
    quoted = re.compile(rf"""["']{CURATOR_DRAFT_KIND}["']""")
    spelled = sorted(
        path.relative_to(server).as_posix()
        for path in server.rglob("*.py")
        if quoted.search(path.read_text())
    )
    assert spelled == ["memory/domain/definitions.py"]


# ---- what a request may send


def test_clients_cannot_send_grounding_or_evidence() -> None:
    """Fails when a wire `memory.set` body sets either private attribute, over the HTTP
    transport's validation or the MCP tool's schema."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import unknown_args
    from server.transport.mcp_schemas import model_schema

    model = OPERATIONS_BY_NAME["memory.set"].input_model
    assert model is MemorySetInput
    forged = {"_grounding": "verbatim", "_evidence": "{}", "grounding": "verbatim", "evidence": "x"}
    body = {"org": ORG, "namespace": NAMESPACE, "agent": "a", "memory_key": "k", "value": "v"}
    # Both transports build the input with `model_validate` of the request's arguments.
    for parsed in (
        model.model_validate({**body, **forged}),
        model.model_validate_json(json.dumps({**body, **forged})),
    ):
        assert (parsed._grounding, parsed._evidence) == ("", "")
    assert set(unknown_args(model, {**body, **forged})) == set(forged)
    for schema in (model.model_json_schema(), model_schema(model)):
        assert not {"grounding", "evidence", "_grounding", "_evidence"} & set(schema["properties"])
    # A copy the write path makes keeps what the review set.
    fact = model.model_validate(body)
    fact._grounding = "verbatim"
    assert fact.model_copy(update={"memory_type": "semantic"})._grounding == "verbatim"
    assert "_grounding" not in fact.model_dump()


# ---- redaction


def _target(**over: Any) -> HistoryTarget:
    fields: dict[str, Any] = {
        "org": ORG,
        "memory_id": str(uuid.UUID(int=9)),
        "namespace": NAMESPACE,
        "agent": "loom-curator",
        "user_id": "-",
        "session_id": "-",
        "memory_key": KEY,
        "version": 5,
        "content_sha256": SHA,
        "source_trace": f"curator:{CID}",
    }
    return HistoryTarget(**{**fields, **over})


@pytest.fixture
def scrubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"candidate": draft(status="promoted"), "reads": [], "scrubbed": []}
    install(monkeypatch)

    async def find(org: str, namespace: str, cid: str, **kw: Any) -> Any:
        state["reads"].append(cid)
        return state["candidate"]

    async def scrub(org: str, namespace: str, cid: str) -> None:
        state["scrubbed"].append((org, namespace, cid))

    async def page(*a: Any, **kw: Any) -> Any:
        raise AssertionError("a promoted draft's candidate is read by id, never scanned for")

    monkeypatch.setattr(repository, "find_candidate", find)
    monkeypatch.setattr(repository, "scrub_private_candidate", scrub)
    monkeypatch.setattr(repository, "private_candidates_after", page)
    return state


async def test_redacting_a_promoted_draft_blanks_its_candidate(scrubs: dict[str, Any]) -> None:
    """Fails when the draft's text outlives the redaction of the fact it became, or the
    candidate is looked for by scanning the queue."""
    await definition_review.redact_candidates(ORG, _target(), None)
    assert scrubs["reads"] == [CID] and scrubs["scrubbed"] == [(ORG, NAMESPACE, CID)]


async def test_redacting_a_moved_promoted_draft_blanks_its_candidate(
    scrubs: dict[str, Any],
) -> None:
    """A move replaces the fact's key, tags and value: fails when the candidate is then
    found by key or by the text's hash, which no longer name it."""
    moved = _target(memory_key="handbook/returns-window", tags=("policy",), content_sha256="c" * 64)
    await definition_review.redact_candidates(ORG, moved, None)
    assert scrubs["scrubbed"] == [(ORG, NAMESPACE, CID)]


@pytest.mark.parametrize(
    ("target", "candidate"),
    [
        (_target(agent="support-bot"), draft()),
        (_target(source_trace="curator:not-an-id"), draft()),
        (_target(), draft(source_kind="conversation_seeder")),
        (_target(), None),
    ],
    ids=["another agent's row", "a trace with no id", "another kind", "no candidate"],
)
async def test_a_row_that_names_no_draft_blanks_nothing(
    scrubs: dict[str, Any], target: HistoryTarget, candidate: Any
) -> None:
    """Fails when a trace a caller wrote blanks a candidate that is no draft, or fails
    the redaction it rides on."""
    scrubs["candidate"] = candidate
    await definition_review.redact_candidates(ORG, target, None)
    assert not scrubs["scrubbed"]


async def test_a_redacted_version_whose_text_is_still_live_keeps_the_draft(
    scrubs: dict[str, Any],
) -> None:
    """Fails when redacting an old version blanks the draft of the text still served."""
    await definition_review.redact_candidates(ORG, _target(), SimpleNamespace(content_sha256=SHA))
    assert not scrubs["reads"] and not scrubs["scrubbed"]


async def test_the_local_single_user_promotes_a_draft(
    review: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one user of a single-user server only this machine reaches cannot
    promote a draft from the HTTP transport, when the hash check is waived for it, or
    when the decision does not name the user."""
    serve(monkeypatch)
    with from_peer():
        with pytest.raises(PreconditionFailedError):
            await decide(None, approved_sha256="b" * 64)
        assert not review["writes"] and not review["decisions"]
        out = await decide(None, approved_sha256=SHA)
    assert (out.new_status, out.promoted_to_shared) == ("promoted", True)
    assert len(review["writes"]) == 1
    assert review["decisions"][0]["decided_by"] == "human:you"
    # The fact row names its reviewer, as a signed-in reviewer's token would.
    assert review["actors"] == ["human:you"]


@pytest.mark.parametrize(
    ("posture", "peer"),
    [*((p, "127.0.0.1") for p in NOT_LOCAL), *(("local", h) for h in NOT_THE_USER.values())],
)
async def test_no_single_user_promotion_elsewhere(
    review: dict[str, Any], monkeypatch: pytest.MonkeyPatch, posture: str, peer: str
) -> None:
    """Fails when a call without a token promotes a draft on a server others can reach or
    with sign-in on, or from another host or the MCP transport of a local one."""
    serve(monkeypatch, **NOT_LOCAL.get(posture, {}))
    with from_peer(peer), pytest.raises((AuthInsufficientError, HTTPException)):
        await decide(None, approved_sha256=SHA)
    assert not review["writes"] and not review["decisions"]


@pytest.mark.parametrize(
    ("peer", "decider"),
    [("", "learnings-reviewer"), ("10.0.0.7", "learnings-reviewer"), ("127.0.0.1", "human:you")],
)
async def test_a_local_reject_names_the_user_only_for_its_own_call(
    review: dict[str, Any], monkeypatch: pytest.MonkeyPatch, peer: str, decider: str
) -> None:
    """Fails when a draft rejected without a token over MCP, or from another host, of a
    local single-user server is recorded as the user's decision: only the user's own call
    over HTTP from this machine names `human:you`."""
    serve(monkeypatch)
    with from_peer(peer):
        out = await decide(None, "reject")
    assert out.new_status == "rejected" and not review["writes"]
    assert review["decisions"][0]["decided_by"] == decider
