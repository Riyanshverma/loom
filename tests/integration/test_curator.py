"""The draft step of the curator's `assist` pass against a live Loom + ClickHouse: a
question several people asked, which a shared document answers, gets one drafted answer
as a private review candidate. Only an administrator of the namespace reads it, a
person accepts it by its hash, a rejected one is not drafted again, the pass changes no
fact, and two writes of one question leave one row. The accepted fact is graded `cited`
with a reference to the document, and `curator.status` lists it as stale, with a fact
of an accepted proposal that cites a document and a definition taken from one, when the
document holds another title or text or is gone, until the fact's text is saved or the
document's title and text are restored. A person who rewrites a draft leaves one fact
in their own text with the draft's citation, and the draft closes as rewritten without
its text ever being served. A shared fact a person reported, which a shared document
contradicts, gets one correction plan that awaits review: the pass changes nothing, and
only a person's accept publishes the plan's text. `curator.status` lists the reported
fact with the newest correction on its report, whoever opened it, in one statement for
every listed report, and a correction read that fails is said and fails no call.

The tick runs in-process on the store the server under test writes to, as in
`test_curator_pass`, and asks a scripted model in place of the deployment's, so no test
calls a provider. The review and every read are made over HTTP.
"""

from __future__ import annotations

import asyncio
import functools
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import ch_params, pg, request_work
from server.core.ch import get_client, query_tag
from server.core.hashing import served_content_sha256
from server.knowledge.app import document_state, gap_drafts
from server.knowledge.app import gaps as gaps_app
from server.knowledge.app.gap_drafts import BuiltGap
from server.knowledge.domain import citation_pointer
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.gaps import gap_id, normalize_query
from server.knowledge.store import corrections as corrections_store
from server.knowledge.workers import knowledge_gaps
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_curator import CuratorStatusInput
from server.memory.app import (
    curator_citing,
    curator_corrections,
    curator_draft_review,
    curator_drafts,
    curator_opinions,
    curator_questions,
    curator_status,
)
from server.memory.app.write import handle_memory_set
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.domain.provenance import pipeline_actor
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator as curator_store
from server.memory.store import learnings as learnings_store
from server.memory.workers import curator as worker
from server.observability import degradations
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.tasks.domain.session_runs import PASS_AGENT, pass_run_id
from tests.fixtures import curator_mirrored_cases as mirrored_cases
from tests.integration import _corrections as correction_rows
from tests.integration import _knowledge_reports, _mirrored_copy
from tests.integration._resources import past_rate_limit
from tests.integration.test_curator_draft_candidate import _seed_async, _token
from tests.integration.test_curator_pass import (
    ANSWERS,
    QUESTION,
    _asked,
    _asks,
    _document,
    _Model,
    _Org,
    org,  # noqa: F401 — the fixture of a fresh org with the in-process client
)

pytestmark = pytest.mark.asyncio

DOC = "kb://refunds.md"
QUOTE = "The refund window for annual plans is thirty days from the day of purchase."
VALUE = "An annual plan is refunded within thirty days of the day it was bought."
DRAFT = json.dumps({"answer": "fact", "value": VALUE, "quotes": [{"passage": 1, "text": QUOTE}]})
# The text of a draft `_seed` writes in the queue's own shape.
SEEDED = "Returns are accepted within 30 days of delivery."
_ROWS = (
    "SELECT toString(candidate_id), status, source_kind, source_resource_id, agent, "
    "memory_key, memory_type, proposed_value, rationale, evidence "
    "FROM loom.learnings_queue FINAL WHERE org = {org:String} AND namespace = {ns:String}"
)
_MEMORY = (
    "SELECT toString(memory_id), version, status, pinned, tombstoned_at, memory_key "
    "FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String} "
    "ORDER BY memory_id, version"
)


async def _drafted(o: _Org, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, _Model]:
    """A namespace in `assist` mode whose shared document answers a question three
    people asked, after one tick with a model that drafts the answer. Returns the
    namespace, the gap's id and the model."""
    model = _Model(DRAFT)
    _asks(monkeypatch, model)
    monkeypatch.setattr(curator_drafts.llm_client, "get_llm_client", lambda: model)
    team = await o.namespace("assist")
    await _document(o, team, DOC, ANSWERS)
    gap = await _asked(o, team, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0
    return team, gap, model


def _draft_calls(model: _Model) -> list[str]:
    """The prompts of the model's draft calls for the test's question: those that show
    the question or its document's passage. A tick serves every namespace of the store
    that set a mode, so the same model is also asked for an opinion on each proposal
    that waits in another organization, in a prompt that shows neither."""
    return [p for p in model.prompts if normalize_query(QUESTION) in p or QUOTE in p]


def _candidates(ch_client: Any, o: _Org, namespace: str) -> list[tuple[Any, ...]]:
    scope = {"org": o.org, "ns": namespace}
    return [tuple(r) for r in ch_client.query(_ROWS, parameters=scope).result_rows]


def _people(o: _Org, namespace: str) -> dict[str, str]:
    """A token for a person who administers the namespace, a service account that
    does, and a person who only reads it."""
    return {
        "alice": _token(o.org, namespace, "alice", "admin", person=True),
        "robot": _token(o.org, namespace, "sa:curation-bot", "admin", person=False),
        "vik": _token(o.org, namespace, "vik", "viewer", person=True),
    }


async def _post(o: _Org, token: str, op: str, **body: Any) -> Any:
    return await o.client.post(
        f"/v1/{op}", json={"org": o.org, **body}, headers={"Authorization": f"Bearer {token}"}
    )


async def _ok(o: _Org, token: str, op: str, **body: Any) -> dict[str, Any]:
    r = await _post(o, token, op, **body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


async def test_one_question_gets_one_draft_and_only_an_admin_reads_it(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the candidate is not `pending` with the kind, the pointer without
    text and the curator's agent, when a viewer finds it by `learnings.list`, search,
    list or get, or when the admin does not."""
    team, gap, model = await _drafted(org, monkeypatch)
    people = _people(org, team)

    (row,) = _candidates(ch_client, org, team)
    cid, status, kind, resource, agent, key, memory_type, value, rationale, evidence = row
    assert cid == curator_drafts.candidate_id(org.org, team, CURATOR_DRAFT_KIND, gap)
    assert (status, kind, resource, agent) == ("pending", CURATOR_DRAFT_KIND, gap, PASS_AGENT)
    assert (key, memory_type) == (curator_questions.draft_key(gap), "semantic")
    assert json.loads(value) == VALUE
    assert rationale == "Drafted from a shared document; requires admin review."
    pointer = json.loads(evidence)
    assert set(pointer) == {
        "kind",
        "namespace",
        "key",
        "version",
        "sha256",
        "doc_sha256",
        "recheck",
        "missed",
        "run_id",
    }
    assert (pointer["kind"], pointer["key"]) == ("document", DOC) and pointer["version"] >= 1
    assert (pointer["namespace"], pointer["missed"]) == (team, 0)
    assert len(pointer["sha256"]) == 64 and len(pointer["recheck"]) == 1
    # The hash the document's row stores, over its title and text.
    assert pointer["doc_sha256"] == _head(ch_client, org, team)[1]
    # The pointer says where the quote stands, and holds none of its words.
    assert "refund window" not in evidence and "thirty days" not in evidence
    # One call, which was shown the question and the document's passage.
    (prompt,) = _draft_calls(model)
    assert normalize_query(QUESTION) in prompt and QUOTE in prompt

    (passed,) = await org.passes(team)
    meta = passed["metadata"]
    assert pointer["run_id"] == passed["run_id"]
    assert (passed["status"], meta["outcome"], meta["llm_calls"]) == ("completed", "ok", 1)
    question = curator_questions.question_hash(gap)
    assert meta["questions"]["counts"] == {"draftable": 0, "drafted": 1}
    assert meta["questions"]["by_hash"] == {question: "drafted"}
    assert list(meta["questions"]["shown"]) == [question]
    # The row every viewer reads names no document, question, value or draft key.
    stored = json.dumps(meta)
    for private in (DOC, "refund", VALUE, gap, key):
        assert private not in stored
    served = await org.call("curator.status", namespace=team, sections=["proposals"])
    assert served["last_pass"]["questions"] == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 0},
        {"code": "drafted", "title": "An answer was drafted for review", "count": 1},
    ]
    assert {s["code"]: s["met"] for s in served["setup"]}["under_draft_cap"] is True

    # An administrator lists it with the hash a person accepts it by.
    listed = await _ok(org, people["alice"], "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    assert (entry["candidate_id"], entry["proposed_value"]) == (cid, VALUE)
    assert entry["evidence"] == pointer and len(entry["content_sha256"]) == 64

    # A viewer finds it nowhere: it is no fact, and the queue hides it from them.
    vik = people["vik"]
    for source_kind in (None, CURATOR_DRAFT_KIND):
        hidden = await _ok(org, vik, "learnings.list", namespace=team, source_kind=source_kind)
        assert hidden["rows"] == [], hidden
    found = await _ok(org, vik, "memory.search", namespace=team, query=QUESTION, agent="*")
    assert found["results"] == [], found
    listing = await _ok(org, vik, "memory.list", namespace=team, agent="*")
    assert listing["entries"] == [] and listing["total"] == 0, listing
    got = await _post(org, vik, "memory.get", namespace=team, agent=PASS_AGENT, memory_key=key)
    assert got.status_code == 404 or not got.json().get("found", True), got.text
    assert VALUE not in got.text


async def test_a_human_admin_accepts_by_hash_and_a_service_account_cannot(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the wrong hash or a service token promotes, or the right hash does
    not make the fact served with `derived` and `cited`."""
    team, gap, _ = await _drafted(org, monkeypatch)
    people = _people(org, team)
    listed = await _ok(org, people["alice"], "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    cid, sha = entry["candidate_id"], entry["content_sha256"]
    review = {"namespace": team, "candidate_id": cid, "decision": "promote"}

    by_robot = await _post(org, people["robot"], "learnings.review", **review, approved_sha256=sha)
    assert by_robot.status_code == 403, by_robot.text
    wrong = await _post(
        org, people["alice"], "learnings.review", **review, approved_sha256="b" * 64
    )
    assert wrong.status_code == 409, wrong.text
    assert _candidates(ch_client, org, team)[0][1] == "pending"

    done = await _ok(org, people["alice"], "learnings.review", **review, approved_sha256=sha)
    assert (done["new_status"], done["promoted_to_shared"]) == ("promoted", True)
    key = curator_questions.draft_key(gap)
    fact = ch_client.query(
        "SELECT agent, user_id, session_id, actor, source_class, source_trace, grounding, "
        "source_resource_id FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND memory_key = {key:String} AND tombstoned_at IS NULL",
        parameters={"org": org.org, "ns": team, "key": key},
    ).result_rows
    assert [tuple(r) for r in fact] == [
        (PASS_AGENT, "-", "-", "human:alice", "derived", f"curator:{cid}", "cited", DOC)
    ]
    # A viewer is served the accepted fact, under the hash the reviewer approved.
    got = await _ok(
        org, people["vik"], "memory.get", namespace=team, agent=PASS_AGENT, memory_key=key
    )
    assert (got["value"], got["content_sha256"]) == (VALUE, sha)


async def test_a_rejected_draft_is_not_drafted_again(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a second pass writes or calls for the same head or a merged sample,
    or when the rejected draft still counts toward the namespace's open drafts."""
    team, gap, model = await _drafted(org, monkeypatch)
    people = _people(org, team)
    (row,) = _candidates(ch_client, org, team)
    assert await learnings_store.open_drafts(org.org, team, CURATOR_DRAFT_KIND, limit=21) == 1
    done = await _ok(
        org,
        people["alice"],
        "learnings.review",
        namespace=team,
        candidate_id=row[0],
        decision="reject",
        reason="The handbook is out of date.",
    )
    assert done["new_status"] == "rejected"
    assert await learnings_store.open_drafts(org.org, team, CURATOR_DRAFT_KIND, limit=21) == 0

    # A second pass of the namespace, a second later than the first, on a fleet that has
    # the table of the finding counts, as the tick before it ran.
    (first,) = await org.passes(team)
    await worker._recorded_pass(org.org, team, "assist", int(first["run_id"][4:]) + 1, True)
    second = (await org.passes(team))[-1]
    assert second["run_id"] != first["run_id"]
    questions = second["metadata"]["questions"]
    assert questions["counts"] == {"draftable": 0, "already_drafted": 1}
    assert len(_draft_calls(model)) == 1  # the first pass's: the second made none
    ((_, status, *_),) = _candidates(ch_client, org, team)
    assert status == "rejected"
    # The question under another wording, with the decided one among its samples.
    reworded = "how many days until an annual plan can be refunded"
    merged = BuiltGap(gap_id(org.org, team, reworded), reworded, (normalize_query(QUESTION),))
    assert await curator_questions._claimed(org.org, team, merged) == "drafted_other_wording"


async def test_nothing_else_changed(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when any memory row was written, updated, deleted, pinned or graded by the
    pass: the namespace's facts and proposals read the same before and after a pass
    that wrote a draft."""
    model = _Model(DRAFT)
    _asks(monkeypatch, model)
    monkeypatch.setattr(curator_drafts.llm_client, "get_llm_client", lambda: model)
    team = await org.namespace("assist")
    await _document(org, team, DOC, ANSWERS)
    gap = await _asked(org, team, monkeypatch)
    # Facts the pass reads: a pinned one and a plain one.
    await org.call("memory.set", namespace=team, agent="desk", memory_key="pinned", value="Ship on Tuesdays.", pinned=True)  # fmt: skip
    await org.call("memory.set", namespace=team, agent="desk", memory_key="plain", value="The office closes at six.")  # fmt: skip
    scope = {"org": org.org, "ns": team}
    before = ch_client.query(_MEMORY, parameters=scope).result_rows
    assert len(before) == 2
    runs_before = ch_client.query(
        "SELECT count() FROM loom.agent_runs WHERE org = {org:String} AND namespace = {ns:String}",
        parameters=scope,
    ).result_rows[0][0]

    assert (await worker.run_pass())["failed"] == 0

    # The draft landed, so the pass ran every step to its write.
    (row,) = _candidates(ch_client, org, team)
    assert (row[1], row[3]) == ("pending", gap) and len(_draft_calls(model)) == 1
    assert ch_client.query(_MEMORY, parameters=scope).result_rows == before
    # The pass's own row is the one run the ledger gained, and it grades nothing.
    runs = ch_client.query(
        "SELECT run_id, agent FROM loom.agent_runs FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        parameters=scope,
    ).result_rows
    assert len(runs) == runs_before + 1
    assert [tuple(r) for r in runs if r[1] == PASS_AGENT] == [(runs[-1][0], PASS_AGENT)]


async def test_two_draft_writes_of_one_question_leave_one_row(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when two writes of one question's draft, made at once outside the pass
    lease, leave two candidates, or when the second does not answer `already_drafted`."""
    team = await org.namespace("assist")
    head = normalize_query(QUESTION)
    gap = BuiltGap(gap_id(org.org, team, head), head, ())
    pointer = {"kind": "document", "key": DOC, "version": 1, "sha256": "a" * 64, "recheck": []}
    started = int(time.time())
    rows = [
        curator_drafts.candidate(
            org.org,
            team,
            curator_questions.of_gap(gap),
            VALUE,
            {**pointer, "run_id": pass_run_id(started)},
            started,
        )
        for _ in range(2)
    ]
    assert rows[0]["candidate_id"] == rows[1]["candidate_id"]
    assert rows[0]["version"] != rows[1]["version"]

    began = time.monotonic()
    answers = await asyncio.gather(*(curator_drafts.write(row, began) for row in rows))

    assert sorted(answers) == ["already_drafted", "drafted"]
    versions = ch_client.query(
        "SELECT count() FROM loom.learnings_queue WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        parameters={"org": org.org, "ns": team},
    ).result_rows[0][0]
    assert versions == 1
    # A third write, after both, answers the same.
    assert await curator_drafts.write(rows[1], began) == "already_drafted"


async def test_the_drafts_section_shows_the_quote_in_its_passage(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a span does not select the quoted text, when the revision differs
    from the draft's pointer, when the hash is not the one `learnings.list` serves,
    when the writer is not the document row's, when a viewer is answered, or when
    the writer of a later revision is served as the writer of the cited one."""
    team, _, _ = await _drafted(org, monkeypatch)
    people = _people(org, team)
    listed = await _ok(org, people["alice"], "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    pointer = entry["evidence"]

    served = await _ok(org, people["alice"], "curator.status", namespace=team, sections=["drafts"])
    drafts = served["drafts"]
    assert (drafts["open"], drafts["cap"], drafts["unavailable"]) == (1, 20, "")
    (draft,) = drafts["items"]
    assert draft["candidate_id"] == entry["candidate_id"]
    assert draft["memory_key"] == entry["memory_key"]
    assert draft["content_sha256"] == entry["content_sha256"]
    assert (draft["source_uri"], draft["revision"]) == (DOC, pointer["version"])
    assert draft["run_id"] == pointer["run_id"]
    # The question is served while the server under test shows the namespace's gaps.
    assert (draft["question"], draft["question_state"]) in (
        (normalize_query(QUESTION), "current"),
        (None, "expired"),
    )
    evidence = draft["evidence"]
    assert (evidence["verdict"], evidence["reason"]) == ("found", "")
    ((start, end),) = evidence["quote_spans"]
    assert evidence["passage"][start:end] == QUOTE
    assert evidence["passage"] == ANSWERS
    # Who wrote the cited revision, as the document's row holds it.
    live = (
        "SELECT actor, source_class, ingested_at, revision FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
    )
    scope = {"org": org.org, "ns": team, "uri": DOC}
    ((actor, source_class, ingested_at, revision),) = ch_client.query(
        live, parameters=scope
    ).result_rows
    assert revision == pointer["version"]
    assert actor and (draft["source_actor"], draft["source_class"]) == (actor, source_class)
    assert draft["source_ingested_at"] == ingested_at.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # `candidate_ids` narrows the list and leaves the count the namespace's.
    cid = entry["candidate_id"]
    named = await _ok(
        org, people["alice"], "curator.status", namespace=team, sections=["drafts"], candidate_ids=[cid]
    )  # fmt: skip
    assert named["drafts"] == drafts
    other = await _ok(
        org,
        people["alice"],
        "curator.status",
        namespace=team,
        sections=["drafts"],
        candidate_ids=[str(uuid.uuid4())],
    )
    assert (other["drafts"]["open"], other["drafts"]["items"]) == (1, [])

    # A viewer is refused the op, so reads neither the draft nor the passage.
    refused = await _post(org, people["vik"], "curator.status", namespace=team, sections=["drafts"])
    assert refused.status_code in (403, 404), refused.text
    assert VALUE not in refused.text and QUOTE not in refused.text

    # The same words written again, spaced differently, are a later revision that the
    # pointer's hash still names: the quote stands in it, and its writer and time are
    # not served beside the revision the draft cites.
    await _document(org, team, DOC, ANSWERS.replace(" ", "  "))
    ((*_, rewritten_as),) = ch_client.query(live, parameters=scope).result_rows
    assert rewritten_as > pointer["version"]
    again = await _ok(org, people["alice"], "curator.status", namespace=team, sections=["drafts"])
    (rewritten,) = again["drafts"]["items"]
    assert rewritten["evidence"] == evidence and rewritten["revision"] == pointer["version"]
    assert (rewritten["source_actor"], rewritten["source_class"]) == ("", "")
    assert rewritten["source_ingested_at"] is None


async def test_a_changed_document_is_reported_as_superseded(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the evidence still reads plainly `found` with no reason after the
    document was replaced, when a passage of the new text is shown beside the draft,
    or when a deleted document does not read `missing`."""
    team, _, _ = await _drafted(org, monkeypatch)
    alice = _people(org, team)["alice"]

    async def evidence() -> dict[str, Any]:
        served = await _ok(org, alice, "curator.status", namespace=team, sections=["drafts"])
        (draft,) = served["drafts"]["items"]
        assert (draft["source_actor"], draft["source_ingested_at"]) == ("", None), draft
        return dict(draft["evidence"])

    await _document(org, team, DOC, "Annual plans are refunded within fourteen days of purchase.")
    unchecked = {"verdict": "unchecked", "passage": "", "quote_spans": []}
    assert await evidence() == {**unchecked, "reason": "superseded"}

    await org.call("knowledge.delete", namespace=team, source_uri=DOC)
    assert await evidence() == {**unchecked, "reason": "missing"}


# ---- a rewrite: the reviewer's own text in place of the draft's ----------------------

REWRITE = "Annual plans are refunded in full for thirty days after the day of purchase."
# Every version the key ever held, oldest first: no merge folds the history mirror.
_VERSIONS = (
    "SELECT toString(memory_id), value, actor, source_class, source_trace, grounding, "
    "evidence, source_resource_id, agent, user_id, session_id, version "
    "FROM loom.memory_versions WHERE org = {org:String} AND namespace = {ns:String} "
    "AND memory_key = {key:String} ORDER BY version"
)
_PG_VERSIONS = (
    "SELECT memory_id::text, payload->'row'->>'value', actor, source_class, "
    "payload->'row'->>'source_trace', payload->'row'->>'grounding', "
    "payload->'row'->>'evidence', payload->'row'->>'source_resource_id', "
    "agent, user_id, session_id, version FROM ("
    "SELECT DISTINCT ON (seq) * FROM loom.memory_journal "
    "WHERE org = $1 AND namespace = $2 AND memory_key = $3 "
    "ORDER BY seq, committed_at DESC) j ORDER BY version"
)
_CLOSED = (
    "SELECT status, decided_by, decision_reason, proposed_value, evidence "
    "FROM loom.learnings_queue FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND candidate_id = {cid:UUID}"
)
_PG_CLOSED = (
    "SELECT status, decided_by, decision_reason, proposed_value, evidence "
    "FROM loom.learning_candidates WHERE org = $1 AND namespace = $2 AND candidate_id = $3"
)


async def _versions(ch_client: Any, o: _Org, namespace: str, key: str) -> list[tuple[Any, ...]]:
    if pg.enabled():
        return [tuple(r) for r in await pg.fetch(_PG_VERSIONS, o.org, namespace, key)]
    scope = {"org": o.org, "ns": namespace, "key": key}
    return [tuple(r) for r in ch_client.query(_VERSIONS, parameters=scope).result_rows]


async def _closed(ch_client: Any, o: _Org, namespace: str, cid: str) -> tuple[Any, ...]:
    if pg.enabled():
        row = await pg.fetchrow(_PG_CLOSED, o.org, namespace, uuid.UUID(cid))
        assert row is not None
        return tuple(row)
    scope = {"org": o.org, "ns": namespace, "cid": cid}
    (row,) = ch_client.query(_CLOSED, parameters=scope).result_rows
    return tuple(row)


async def _entry(o: _Org, token: str, namespace: str, status: str = "pending") -> dict[str, Any]:
    """The one draft `learnings.list` serves an administrator under `status`."""
    listed = await _ok(o, token, "learnings.list", namespace=namespace, status=status)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    return dict(entry)


async def _review(o: _Org, token: str, namespace: str, entry: dict[str, Any], **body: Any) -> Any:
    """One `learnings.review` of the draft `entry` with the hash the list served, past
    the pace of the test's calls."""
    review = {
        "namespace": namespace,
        "candidate_id": entry["candidate_id"],
        "approved_sha256": entry["content_sha256"],
        **body,
    }
    return await past_rate_limit(lambda: _post(o, token, "learnings.review", **review))


async def _rewrite(
    o: _Org, token: str, namespace: str, entry: dict[str, Any], value: str = REWRITE
) -> Any:
    return await _review(o, token, namespace, entry, decision="rewrite", value=value)


async def _seeded(ch_client: Any, o: _Org, label: str) -> tuple[str, str, dict[str, str]]:
    """A namespace with one pending draft, written as the queue's writer writes it, and
    the people of `_people`. Returns the namespace, the candidate's id and the people."""
    namespace = f"{label}-{uuid.uuid4().hex[:8]}"
    return (
        namespace,
        await _seed_async(ch_client, o.org, namespace, ch_connected=True),
        _people(o, namespace),
    )


async def test_a_rewrite_leaves_one_fact_by_the_reviewer_citing_the_drafts_document(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two versions exist under the key, the actor is not the reviewer, the
    class is not `asserted`, the row is not `cited` with the draft's reference, or the
    identity, key or trace is not an accepted draft's."""
    team, gap, _ = await _drafted(org, monkeypatch)
    alice = _people(org, team)["alice"]
    entry = await _entry(org, alice, team)
    cid, key = entry["candidate_id"], curator_questions.draft_key(gap)

    done = await _rewrite(org, alice, team, entry)
    assert done.status_code == 200, done.text
    answer = done.json()
    assert (answer["new_status"], answer["decision"]) == ("rejected", "rewritten")
    assert (answer["promoted_to_shared"], answer["report_id"]) == (False, "")

    (version,) = await _versions(ch_client, org, team, key)
    memory_id, value, actor, source_class, trace, grounding, evidence, source, *identity, _ = (
        version
    )
    assert memory_id == answer["memory_id"] and json.loads(value) == REWRITE
    assert (actor, source_class) == ("human:alice", "asserted")
    assert (trace, source, identity) == (f"curator:{cid}", DOC, [PASS_AGENT, "-", "-"])
    # The citation is the draft's: the reference its pointer holds, without the pass.
    assert grounding == "cited"
    assert citation_pointer.parse(grounding, evidence, team) == citation_pointer.parse(
        grounding,
        citation_pointer.wrap([curator_draft_review.reference(team, entry["evidence"])]),
        team,
    )
    (reference,) = citation_pointer.parse(grounding, evidence, team)
    assert (reference["key"], reference["doc_sha256"]) == (DOC, _head(ch_client, org, team)[1])
    assert "run_id" not in evidence

    status, decided_by, reason, proposed, pointer = await _closed(ch_client, org, team, cid)
    assert (status, decided_by, reason) == ("rejected", "human:alice", f"rewritten:{memory_id}")
    # The closed draft keeps its own text and pointer, which a later pass reads.
    assert (json.loads(proposed), json.loads(pointer)) == (VALUE, entry["evidence"])


async def test_the_drafts_wording_was_never_served(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when any version of the key holds the draft's text, when a search, a get or
    the history serves it, or when the reviewer's text is not what a viewer reads."""
    team, gap, _ = await _drafted(org, monkeypatch)
    people = _people(org, team)
    key = curator_questions.draft_key(gap)
    done = await _rewrite(org, people["alice"], team, await _entry(org, people["alice"], team))
    assert done.status_code == 200, done.text

    assert [json.loads(v[1]) for v in await _versions(ch_client, org, team, key)] == [REWRITE]
    vik = people["vik"]
    got = await _ok(org, vik, "memory.get", namespace=team, agent=PASS_AGENT, memory_key=key)
    assert (got["value"], got["content_sha256"]) == (REWRITE, served_content_sha256(REWRITE))
    history = await _ok(
        org, vik, "memory.history", namespace=team, agent=PASS_AGENT, memory_key=key
    )
    assert VALUE not in json.dumps(history) and REWRITE in json.dumps(history)
    found = await _ok(org, vik, "memory.search", namespace=team, query=QUESTION, agent="*")
    assert VALUE not in json.dumps(found), found
    assert [r["memory_key"] for r in found["results"]] == [key], found
    listing = await _ok(org, vik, "memory.list", namespace=team, agent="*")
    assert VALUE not in json.dumps(listing) and listing["total"] == 1, listing


async def test_a_rewritten_draft_reads_rewritten_and_is_not_open_or_drafted_again(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `learnings.list` or the review's answer reads a rewritten draft as a
    plain rejection or without its fact, when it still counts as an open draft, or
    when a second pass drafts its question again."""
    team, gap, model = await _drafted(org, monkeypatch)
    alice = _people(org, team)["alice"]
    entry = await _entry(org, alice, team)
    assert (entry["status"], entry["decision"], entry["memory_id"]) == ("pending", "", "")
    assert await learnings_store.open_drafts(org.org, team, CURATOR_DRAFT_KIND, limit=21) == 1

    done = await _rewrite(org, alice, team, entry)
    assert done.status_code == 200, done.text
    memory_id = done.json()["memory_id"]
    listed = await _entry(org, alice, team, "rejected")
    assert (listed["candidate_id"], listed["status"]) == (entry["candidate_id"], "rejected")
    assert (listed["decision"], listed["memory_id"]) == ("rewritten", memory_id)
    assert listed["decided_by"] == "human:alice"
    # A repeat with the text the fact holds answers the stored decision and writes nothing.
    again = await _rewrite(org, alice, team, entry)
    assert again.status_code == 200, again.text
    assert (again.json()["decision"], again.json()["memory_id"]) == ("rewritten", memory_id)
    assert len(await _versions(ch_client, org, team, curator_questions.draft_key(gap))) == 1

    assert await learnings_store.open_drafts(org.org, team, CURATOR_DRAFT_KIND, limit=21) == 0
    status = await org.call("curator.status", namespace=team, sections=["drafts"])
    assert (status["drafts"]["open"], status["drafts"]["items"]) == (0, [])

    # A second pass of the namespace, a second later than the first.
    (first,) = await org.passes(team)
    await worker._recorded_pass(org.org, team, "assist", int(first["run_id"][4:]) + 1, True)
    second = (await org.passes(team))[-1]
    assert second["run_id"] != first["run_id"]
    assert second["metadata"]["questions"]["counts"] == {"draftable": 0, "already_drafted": 1}
    assert len(_draft_calls(model)) == 1  # the first pass's: the second made none
    if pg.enabled():
        (row,) = await pg.fetch(
            "SELECT status FROM loom.learning_candidates WHERE org = $1 AND namespace = $2",
            org.org,
            team,
        )
        stored = row["status"]
    else:
        ((_, stored, *_),) = _candidates(ch_client, org, team)
    assert stored == "rejected"


async def test_a_rewrite_of_a_rejected_or_promoted_draft_is_refused(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a rewrite of a decided draft writes a fact or changes the decision, or
    when a rewritten draft takes a promotion, a rejection or a rewrite in other words."""
    for first, stored in (("reject", "rejected"), ("promote", "promoted")):
        team, cid, people = await _seeded(ch_client, org, f"decided-{first}")
        alice = people["alice"]
        entry = await _entry(org, alice, team)
        decided = await _review(org, alice, team, entry, decision=first, reason="As it reads.")
        assert decided.status_code == 200, decided.text
        before = await _closed(ch_client, org, team, cid)

        refused = await _rewrite(org, alice, team, entry)
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert (detail["code"], detail["message"]) == (
            "PRECONDITION_FAILED",
            f"this draft is already {stored}",
        )
        assert await _closed(ch_client, org, team, cid) == before and before[0] == stored
        texts = [
            json.loads(v[1]) for v in await _versions(ch_client, org, team, entry["memory_key"])
        ]
        assert texts == ([SEEDED] if first == "promote" else [])

    team, cid, people = await _seeded(ch_client, org, "decided-rewrite")
    alice = people["alice"]
    entry = await _entry(org, alice, team)
    assert (await _rewrite(org, alice, team, entry)).status_code == 200
    before = await _closed(ch_client, org, team, cid)
    for body in (
        {"decision": "promote"},
        {"decision": "reject", "reason": "As it reads."},
        {"decision": "rewrite", "value": "Returns take thirty days, with the receipt."},
    ):
        other = await _review(
            org, people["robot" if body["decision"] == "reject" else "alice"], team, entry, **body
        )
        assert other.status_code == 409, other.text
        assert other.json()["detail"]["message"] == "this draft is already rewritten"
    assert await _closed(ch_client, org, team, cid) == before
    assert [
        json.loads(v[1]) for v in await _versions(ch_client, org, team, entry["memory_key"])
    ] == [REWRITE]


async def test_a_rejection_whose_reason_begins_with_the_marker_is_refused(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a caller's reason stores the marker a rewrite writes, on any decision:
    the draft would read as rewritten with a fact the caller named."""
    team, cid, people = await _seeded(ch_client, org, "marker")
    entry = await _entry(org, people["alice"], team)
    forged = f"rewritten:{uuid.uuid4()}"
    for body in (
        {"decision": "reject"},
        {"decision": "promote"},
        {"decision": "rewrite", "value": REWRITE},
    ):
        refused = await _review(org, people["alice"], team, entry, reason=forged, **body)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert (await _closed(ch_client, org, team, cid))[:3] == ("pending", "", "")
    assert await _versions(ch_client, org, team, entry["memory_key"]) == []

    # A reason that only resembles it is stored, and the draft reads rejected.
    done = await _review(
        org, people["robot"], team, entry, decision="reject", reason="rewritten by hand"
    )
    assert done.status_code == 200 and done.json()["decision"] == "rejected", done.text
    listed = await _entry(org, people["alice"], team, "rejected")
    assert (listed["decision"], listed["memory_id"]) == ("rejected", "")


async def test_a_service_account_cannot_rewrite(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a service account's rewrite writes a fact or a decision, or when a
    viewer's rewrite answers otherwise than for a candidate that does not exist."""
    team, cid, people = await _seeded(ch_client, org, "robot")
    entry = await _entry(org, people["alice"], team)

    by_robot = await _rewrite(org, people["robot"], team, entry)
    assert by_robot.status_code == 403, by_robot.text
    assert by_robot.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    by_viewer = await _rewrite(org, people["vik"], team, entry)
    missing = await _rewrite(org, people["vik"], team, {**entry, "candidate_id": str(uuid.uuid4())})
    assert by_viewer.status_code == missing.status_code >= 400, by_viewer.text
    assert by_viewer.json()["detail"]["code"] == missing.json()["detail"]["code"]
    assert SEEDED not in by_viewer.text

    assert (await _closed(ch_client, org, team, cid))[:3] == ("pending", "", "")
    assert await _versions(ch_client, org, team, entry["memory_key"]) == []


async def test_a_wrong_hash_is_refused(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a rewrite with no hash, or with the hash of other text, writes a fact
    or a decision, returns the stored hash, or when the draft's own text is stored as
    the reviewer's."""
    team, cid, people = await _seeded(ch_client, org, "hash")
    alice = people["alice"]
    entry = await _entry(org, alice, team)
    for wrong in ("", "b" * 64):
        refused = await _rewrite(org, alice, team, {**entry, "content_sha256": wrong})
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "PRECONDITION_FAILED"
        assert entry["content_sha256"] not in refused.text
    same = await _rewrite(org, alice, team, entry, value=SEEDED)
    assert same.status_code == 422, same.text
    assert same.json()["detail"]["reason"] == "same_as_draft"
    for blank in ("", "  \n"):
        empty = await _rewrite(org, alice, team, entry, value=blank)
        assert empty.status_code == 422, empty.text
    long = await _rewrite(org, alice, team, entry, value="a" * 2001)
    assert long.status_code == 422, long.text

    assert (await _closed(ch_client, org, team, cid))[:3] == ("pending", "", "")
    assert await _versions(ch_client, org, team, entry["memory_key"]) == []


async def test_the_rewritten_fact_goes_stale_with_its_document(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewritten fact is listed while its document holds the cited text,
    or is not listed `source_changed` once the document holds other text."""
    team, gap, _ = await _drafted(org, monkeypatch)
    alice = _people(org, team)["alice"]
    done = await _rewrite(org, alice, team, await _entry(org, alice, team))
    assert done.status_code == 200, done.text
    key = curator_questions.draft_key(gap)
    assert (await _stale(org, team))["items"] == []

    await _write_document(org, team, OTHER_TEXT)

    stale = await _stale(org, team)
    assert _listed(stale) == [(key, "source_changed", f"document:{DOC}")], stale
    assert stale["items"][0]["memory_id"] == done.json()["memory_id"]


async def test_redacting_the_rewritten_fact_blanks_its_candidate(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the draft's text, its pointer or its reason outlives the redaction of
    the fact its rewrite wrote, or when the blanked draft still takes a decision."""
    team, cid, people = await _seeded(ch_client, org, "redact")
    alice = people["alice"]
    entry = await _entry(org, alice, team)
    done = await _rewrite(org, alice, team, entry)
    assert done.status_code == 200, done.text
    (version,) = await _versions(ch_client, org, team, entry["memory_key"])
    assert (await _closed(ch_client, org, team, cid))[3] == json.dumps(SEEDED)

    # A redaction names a version that is no longer the live head.
    held = {"namespace": team, "agent": PASS_AGENT, "memory_key": entry["memory_key"]}
    await _ok(org, alice, "memory.delete", **held)
    redacted = await _ok(
        org, alice, "memory.redact", memory_id=version[0], version=str(version[-1]), reason="wrong"
    )
    assert redacted["redacted"], redacted

    # The scrub is a mutation the redaction does not wait for.
    deadline = time.monotonic() + 120
    while (await _closed(ch_client, org, team, cid))[2:] != ("", "", ""):
        assert time.monotonic() < deadline, await _closed(ch_client, org, team, cid)
        await asyncio.sleep(0.2)
    # Without its reason the closed draft names no fact, and it takes no decision.
    assert (await _closed(ch_client, org, team, cid))[0] == "rejected"
    gone = await _rewrite(org, alice, team, entry)
    assert gone.status_code == 404, gone.text


@pytest.mark.parametrize("retry", [REWRITE, "Refunds of annual plans end after thirty days."])
async def test_a_rewrite_killed_after_the_fact_is_written_closes_the_draft_on_retry(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    retry: str,
) -> None:
    """A rewrite that stopped between its write and its decision row, then sent again
    with the same text or with another. Fails when the retry writes a second version,
    leaves the draft pending, or closes it on another fact than the one written."""
    team, cid, people = await _seeded(ch_client, org, "killed")
    alice = people["alice"]
    entry = await _entry(org, alice, team)
    # The write of the rewrite, as the review sends it, and nothing after it.
    row = await learnings_store.find_candidate(org.org, team, cid)
    assert row is not None
    write: MemorySetInput = curator_draft_review.rewrite_fact(org.org, team, row, REWRITE)
    with pipeline_actor("human:alice"):
        written = await handle_memory_set(write)
    assert written.memory_id and not written.noop
    assert (await _closed(ch_client, org, team, cid))[:3] == ("pending", "", "")

    done = await _rewrite(org, alice, team, entry, value=retry)
    assert done.status_code == 200, done.text
    assert (done.json()["decision"], done.json()["memory_id"]) == ("rewritten", written.memory_id)
    assert (await _closed(ch_client, org, team, cid))[:3] == (
        "rejected",
        "human:alice",
        f"rewritten:{written.memory_id}",
    )
    # One version, with the text of the write that landed, whatever the retry sent.
    (version,) = await _versions(ch_client, org, team, entry["memory_key"])
    assert (version[0], json.loads(version[1])) == (written.memory_id, REWRITE)
    assert (version[2], version[3], version[5]) == ("human:alice", "asserted", "cited")


async def test_accept_and_rewrite_at_once_leave_one_fact(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Twenty rounds of an acceptance and a rewrite of one draft sent together. Fails
    when two versions exist under the key, when both calls succeed, or when the draft's
    decision disagrees with the fact: a promoted draft over the reviewer's text, or a
    rewritten one over the draft's."""
    winners = set()
    for round_ in range(20):
        team, cid, people = await _seeded(ch_client, org, f"race-{round_}")
        alice = people["alice"]
        entry = await _entry(org, alice, team)
        accept, rewrite = await asyncio.gather(
            _review(org, alice, team, entry, decision="promote"),
            _rewrite(org, alice, team, entry),
        )
        codes = sorted((accept.status_code, rewrite.status_code))
        # The loser met the reviewer's claim (503) or the decision already made (409).
        assert codes[0] == 200 and codes[1] in (409, 503), (accept.text, rewrite.text)
        (version,) = await _versions(ch_client, org, team, entry["memory_key"])
        status, _, reason, *_ = await _closed(ch_client, org, team, cid)
        if accept.status_code == 200:
            assert (status, reason) == ("promoted", "")
            assert (json.loads(version[1]), version[3]) == (SEEDED, "derived")
        else:
            assert (status, reason) == ("rejected", f"rewritten:{version[0]}")
            assert (json.loads(version[1]), version[3]) == (REWRITE, "asserted")
            assert rewrite.json()["memory_id"] == version[0]
        winners.add("accept" if accept.status_code == 200 else "rewrite")
        # Once it is decided, the other decision is refused whoever asks again.
        late = (
            await _rewrite(org, alice, team, entry)
            if accept.status_code == 200
            else await _review(org, alice, team, entry, decision="promote")
        )
        assert late.status_code == 409, late.text
        assert len(await _versions(ch_client, org, team, entry["memory_key"])) == 1
    assert winners, winners


# ---------------------------------------------------------------- a cited document

_HEAD = (
    "SELECT revision, content_sha256, version, title FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_FACT = (
    "SELECT toString(memory_id), grounding, evidence, source_resource_id, tags, status "
    "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND memory_key = {key:String} AND tombstoned_at IS NULL"
)
OTHER_TEXT = "Annual plans are refunded within fourteen days of the day of purchase."


def _head(ch_client: Any, o: _Org, namespace: str, uri: str = DOC) -> tuple[Any, ...]:
    """The document's head row: its revision, stored hash, row version and title."""
    (row,) = ch_client.query(
        _HEAD, parameters={"org": o.org, "ns": namespace, "uri": uri}
    ).result_rows
    return tuple(row)


def _fact(ch_client: Any, o: _Org, namespace: str, key: str) -> tuple[Any, ...]:
    """The live row under `key`: its id, grade, stored citations, source, tags, status."""
    (row,) = ch_client.query(
        _FACT, parameters={"org": o.org, "ns": namespace, "key": key}
    ).result_rows
    return tuple(row)


async def _write_document(o: _Org, namespace: str, content: str, **more: Any) -> None:
    """Write the document at `DOC`: its first text, or other text over it."""
    await o.call("knowledge.add", namespace=namespace, source_uri=DOC, content=content, **more)


async def _stale(o: _Org, namespace: str) -> dict[str, Any]:
    """The `stale` section as the namespace's administrator reads it."""
    served = await o.call("curator.status", namespace=namespace, sections=["stale"])
    return dict(served["stale"])


def _listed(stale: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(i["memory_key"], i["code"], i["ref"]) for i in stale["items"]]


async def _accepted(o: _Org, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """A namespace whose drafted answer a person accepted: the namespace and the key of
    the fact the acceptance wrote."""
    team, gap, _ = await _drafted(o, monkeypatch)
    alice = _people(o, team)["alice"]
    listed = await _ok(o, alice, "learnings.list", namespace=team)
    (entry,) = [r for r in listed["rows"] if r["source_kind"] == CURATOR_DRAFT_KIND]
    done = await _ok(
        o,
        alice,
        "learnings.review",
        namespace=team,
        candidate_id=entry["candidate_id"],
        decision="promote",
        approved_sha256=entry["content_sha256"],
    )
    assert done["new_status"] == "promoted"
    return team, curator_questions.draft_key(gap)


async def test_other_text_in_the_cited_document_lists_the_fact_as_source_changed(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the accepted draft is not a `cited` row whose reference holds the
    document row's hash, when the fact is listed while the document holds the cited
    text, or when other text does not list it as `source_changed` with its write."""
    team, key = await _accepted(org, monkeypatch)
    memory_id, grounding, evidence, source, _, _ = _fact(ch_client, org, team, key)
    (reference,) = citation_pointer.parse(grounding, evidence, team)
    revision, doc_sha256, _, _ = _head(ch_client, org, team)
    assert (grounding, source) == ("cited", DOC)
    assert (reference["kind"], reference["namespace"], reference["key"]) == ("document", team, DOC)
    assert (reference["version"], reference["doc_sha256"]) == (revision, doc_sha256)
    assert "run_id" not in reference and len(reference["recheck"]) == 1
    assert await _stale(org, team) == {
        "items": [],
        "unavailable": "",
        "partial": None,
        "citing_unavailable": "",
    }

    await _write_document(org, team, OTHER_TEXT)

    stale = await _stale(org, team)
    assert stale["citing_unavailable"] == ""
    (item,) = stale["items"]
    assert (item["memory_id"], item["memory_key"]) == (memory_id, key)
    assert (item["code"], item["title"]) == ("source_changed", "Source document changed")
    assert item["ref"] == f"document:{DOC}"
    served = await org.call("memory.get", namespace=team, agent=PASS_AGENT, memory_key=key)
    assert item["apply"]["op"] == "memory.update_by_id"
    assert item["apply"]["args"] == {
        "org": org.org,
        "memory_id": memory_id,
        "if_match_sha256": served["content_sha256"],
    }


async def _cited_proposal(o: _Org, ch_client: Any, namespace: str, key: str) -> str:
    """A fact of the namespace that an accepted proposal with a citation wrote; its id."""
    revision = _head(ch_client, o, namespace)[0]
    proposed = await o.call(
        "memory.set",
        namespace=namespace,
        agent="writer",
        memory_key=key,
        value=VALUE,
        proposed=True,
        citations=[{"ref": {"key": DOC, "version": revision}, "quote": QUOTE}],
    )
    assert proposed["status"] == "proposed", proposed
    alice = _people(o, namespace)["alice"]
    listed = await _ok(o, alice, "memory.proposals", namespace=namespace, memory_keys=[key])
    (proposal,) = listed["proposals"]
    decided = await _ok(
        o,
        alice,
        "memory.proposal_decide",
        namespace=namespace,
        memory_keys=[key],
        decision="accept",
        approved_sha256={key: proposal["content_sha256"]},
    )
    assert decided["decided"] == 1, decided
    return str(proposal["memory_id"])


async def test_an_accepted_proposal_with_citations_goes_stale_the_same_way(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a fact an accepted proposal wrote with a citation is not listed once
    its document holds other text, or is listed before."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    memory_id = await _cited_proposal(org, ch_client, team, "refunds/annual")
    _, grounding, evidence, _, _, status = _fact(ch_client, org, team, "refunds/annual")
    (reference,) = citation_pointer.parse(grounding, evidence, team)
    assert (status, grounding) == ("active", "cited")
    assert reference["doc_sha256"] == _head(ch_client, org, team)[1]
    assert _listed(await _stale(org, team)) == []

    await _write_document(org, team, OTHER_TEXT)

    stale = await _stale(org, team)
    assert _listed(stale) == [("refunds/annual", "source_changed", f"document:{DOC}")]
    assert stale["items"][0]["memory_id"] == memory_id


async def test_writing_the_same_text_again_or_reindexing_does_not_list_the_fact(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the same title and content written again, a rechunk into smaller
    windows, a reindex or a metadata update that leaves the title lists the fact, or
    changes the hash the document's row stores."""
    from server.cli.ops import rechunk_documents

    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS, title="Refunds")
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    _, cited_sha256, written, _ = _head(ch_client, org, team)

    async def same_again() -> None:
        await _write_document(org, team, ANSWERS, title="Refunds")

    async def rechunk() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(settings, "knowledge_window_tokens_prose", 32)
            done = await rechunk_documents(org.org, team, source_uri=DOC, dry_run=False)
        assert (done.rewritten, done.failed) == (1, []), done

    async def reindex() -> None:
        await org.call(
            "knowledge.update_metadata",
            namespace=team,
            source_uri=DOC,
            tags=["policy"],
            reindex=True,
        )

    async def describe() -> None:
        await org.call(
            "knowledge.update_metadata", namespace=team, source_uri=DOC, description="Refund rules."
        )

    for change in (same_again, rechunk, reindex, describe):
        await change()
        _, sha256, _, title = _head(ch_client, org, team)
        assert (sha256, title) == (cited_sha256, "Refunds"), change.__name__
        assert _listed(await _stale(org, team)) == [], change.__name__
    # The row was written again since the citation: the row version is not the rule.
    assert _head(ch_client, org, team)[2] > written


async def test_a_changed_title_lists_the_fact(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a metadata update that changes only the title does not list the fact
    as `source_changed`: the stored hash covers the title."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS, title="Refunds")
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    revision = _head(ch_client, org, team)[0]

    await org.call("knowledge.update_metadata", namespace=team, source_uri=DOC, title="Returns")

    assert _head(ch_client, org, team)[0] == revision
    assert _listed(await _stale(org, team)) == [
        ("refunds/annual", "source_changed", f"document:{DOC}")
    ]


async def test_the_same_revision_written_with_other_text_lists_the_fact(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the revision number decides: a head that holds the cited revision
    number and another hash lists the fact."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    revision, sha256, version, _ = _head(ch_client, org, team)
    assert _listed(await _stale(org, team)) == []

    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE ("
        "{other:String} AS content_sha256, version + 1 AS version) FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": org.org, "ns": team, "uri": DOC, "other": "f" * 64},
    )

    assert _head(ch_client, org, team)[:3] == (revision, "f" * 64, version + 1)
    assert sha256 != "f" * 64
    assert _listed(await _stale(org, team)) == [
        ("refunds/annual", "source_changed", f"document:{DOC}")
    ]


async def test_deleting_the_cited_document_lists_the_fact_as_source_gone(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a fact whose cited document was deleted is not listed as
    `source_gone` with its title, or reads `source_changed`."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    await _cited_proposal(org, ch_client, team, "refunds/annual")

    await org.call("knowledge.delete", namespace=team, source_uri=DOC)

    (item,) = (await _stale(org, team))["items"]
    assert (item["memory_key"], item["code"], item["ref"]) == (
        "refunds/annual",
        "source_gone",
        f"document:{DOC}",
    )
    assert item["title"] == "Source document gone"
    assert item["apply"]["op"] == "memory.update_by_id"


async def test_a_definition_whose_source_is_the_document_is_listed_the_same_way(
    org: _Org,  # noqa: F811 — the fixture
) -> None:
    """Fails when a definition taken from a document is listed before the document is
    written again, is not listed after, stays listed once a new version of it is
    written, is not `source_gone` once the document is deleted, or stays listed once
    its text is saved after the deletion; or when a definition whose source names no
    document is listed."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)

    async def define(key: str, value: str, source: str) -> None:
        await org.call(
            "memory.set",
            namespace=team,
            agent="-",
            memory_key=key,
            memory_type="definition",
            value=value,
            source_resource_id=source,
        )

    await define("refund window", "The days in which an annual plan is refunded.", DOC)
    await define("grace period", "The days after a missed payment.", f"gap-{uuid.uuid4().hex}")
    assert _listed(await _stale(org, team)) == []

    await _write_document(org, team, OTHER_TEXT)
    listed = ("refund window", "source_changed", f"document:{DOC}")
    assert _listed(await _stale(org, team)) == [listed]

    await define("refund window", "The fourteen days in which an annual plan is refunded.", DOC)
    assert _listed(await _stale(org, team)) == []

    await org.call("knowledge.delete", namespace=team, source_uri=DOC)
    (item,) = (await _stale(org, team))["items"]
    assert (item["memory_key"], item["code"], item["ref"]) == (
        "refund window",
        "source_gone",
        f"document:{DOC}",
    )

    # The write the finding names: the saved version is newer than the deleted head.
    saved = await org.call(
        "memory.update_by_id",
        **item["apply"]["args"],
        value="The fourteen days in which an annual plan was refunded.",
    )
    assert saved["updated"] is True
    assert _listed(await _stale(org, team)) == []


async def test_restoring_the_documents_text_takes_the_fact_off_the_list(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a fact stays listed after its document holds the title and the text
    as cited again, with nothing written to the fact."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS, title="Refunds")
    await _cited_proposal(org, ch_client, team, "refunds/annual")
    before = _fact(ch_client, org, team, "refunds/annual")

    await _write_document(org, team, OTHER_TEXT, title="Refunds")
    assert _listed(await _stale(org, team)) == [
        ("refunds/annual", "source_changed", f"document:{DOC}")
    ]
    await _write_document(org, team, ANSWERS, title="Other title")
    assert len((await _stale(org, team))["items"]) == 1

    await _write_document(org, team, ANSWERS, title="Refunds")
    assert _listed(await _stale(org, team)) == []
    assert _fact(ch_client, org, team, "refunds/annual") == before


async def test_saving_the_facts_text_takes_it_off_the_list_and_a_tag_edit_does_not(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when a save of the unchanged text leaves the row `cited`, or a tag-only
    save drops the reference."""
    team = await org.namespace("off")
    await _write_document(org, team, ANSWERS)
    memory_id = await _cited_proposal(org, ch_client, team, "refunds/annual")
    await _write_document(org, team, OTHER_TEXT)
    listed = [("refunds/annual", "source_changed", f"document:{DOC}")]
    assert _listed(await _stale(org, team)) == listed
    _, _, evidence, _, _, _ = _fact(ch_client, org, team, "refunds/annual")

    tagged = await org.call("memory.update_by_id", memory_id=memory_id, tags=["reviewed"])
    assert tagged["updated"] is True
    assert _fact(ch_client, org, team, "refunds/annual")[1:5] == (
        "cited",
        evidence,
        "",
        ["reviewed"],
    )
    assert _listed(await _stale(org, team)) == listed

    (item,) = (await _stale(org, team))["items"]
    saved = await org.call("memory.update_by_id", **item["apply"]["args"], value=VALUE)
    assert saved["updated"] is True
    assert _fact(ch_client, org, team, "refunds/annual")[1:5] == ("", "", "", ["reviewed"])
    assert _listed(await _stale(org, team)) == []


def _plant_facts(
    ch_client: Any, o: _Org, namespace: str, count: int, *, prefix: str, **columns: Any
) -> None:
    """Write `count` served, namespace-wide facts as rows, each with `columns`; a
    callable column is given the fact's number. `memory_type` among them is the facts'
    type, `semantic` without it."""
    memory_type = columns.pop("memory_type", "semantic")
    names = [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_type",
        "memory_key",
        "value",
        "version",
        "status",
        *columns,
    ]
    stamp = time.time_ns()
    rows = [
        [
            o.org,
            namespace,
            "writer",
            "-",
            "-",
            memory_type,
            f"{prefix}/{n:05d}",
            json.dumps(f"Fact {n} of {prefix}."),
            stamp + n,
            "active",
            *[c(n) if callable(c) else c for c in columns.values()],
        ]
        for n in range(count)
    ]
    ch_client.insert("loom.memory", rows, column_names=names)


def _cites_missing(n: int) -> str:
    """The stored citations of a fact whose document, numbered `n`, has no row."""
    reference = {
        "kind": "document",
        "key": f"kb://missing-{n}.md",
        "version": 1,
        "sha256": "a" * 64,
        "doc_sha256": "b" * 64,
        "recheck": [],
        "missed": 0,
    }
    return citation_pointer.wrap([reference])


async def test_extracted_rows_do_not_fill_the_scan(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails unless the 3 citing facts among 3,000 extracted facts with a transcript
    quote are listed and nothing is cut: a quoted fact is no part of the scan."""
    team = await org.namespace("off")
    _plant_facts(
        ch_client,
        org,
        team,
        3000,
        prefix="extracted",
        grounding="verbatim",
        evidence="the customer said the plan renews in March",
        source_resource_id="session-transcript",
    )
    _plant_facts(
        ch_client, org, team, 3, prefix="citing", grounding="cited", evidence=_cites_missing
    )

    stale = await _stale(org, team)

    assert (stale["unavailable"], stale["citing_unavailable"]) == ("", "")
    # Newest write first.
    assert _listed(stale) == [
        (f"citing/{n:05d}", "source_gone", f"document:kb://missing-{n}.md") for n in (2, 1, 0)
    ]


async def test_definitions_that_name_no_document_do_not_fill_the_scan(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails unless the 3 citing facts beside 2,100 definitions whose source is a gap
    id are listed and nothing is cut: a definition that names no document row of the
    namespace is no part of the scan."""
    team = await org.namespace("off")
    _plant_facts(
        ch_client,
        org,
        team,
        curator_store.SCAN_CAP + 100,
        prefix="defined",
        memory_type="definition",
        source_resource_id=lambda n: f"gap-{n:08x}",
    )
    _plant_facts(
        ch_client, org, team, 3, prefix="citing", grounding="cited", evidence=_cites_missing
    )

    stale = await _stale(org, team)

    assert (stale["unavailable"], stale["citing_unavailable"]) == ("", "")
    assert _listed(stale) == [
        (f"citing/{n:05d}", "source_gone", f"document:kb://missing-{n}.md") for n in (2, 1, 0)
    ]


def _plant_documents(ch_client: Any, o: _Org, namespace: str, count: int) -> None:
    """Write `count` shared documents of the namespace as rows, in one part, document
    `n` at the address `kb://copy-<n>.md`."""
    stamp = time.time_ns()
    ch_client.insert(
        "loom.documents",
        [
            [o.org, namespace, f"kb://copy-{n:05d}.md", f"Copy {n}", "Text.", stamp + n]
            for n in range(count)
        ],
        column_names=["org", "namespace", "source_uri", "title", "content", "version"],
    )


async def test_the_locate_reads_the_documents_the_definitions_name_and_no_other(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the locate reads the namespace's document rows where no definition
    names one, or reads all of them to find the one a definition names: its read grows
    with the namespace's facts, not with its documents (`system.query_log`)."""
    team = await org.namespace("off")
    _plant_facts(
        ch_client, org, team, 3, prefix="citing", grounding="cited", evidence=_cites_missing
    )

    async def located() -> tuple[list[str], int]:
        """The sources of the located rows, and the rows the statement read."""
        tag = f"citing-locate-{uuid.uuid4().hex}"
        with query_tag(tag):
            rows = await curator_store.citing_rows(
                org.org, team, statuses=SERVED_STATUSES, limit=curator_store.SCAN_CAP + 1
            )
        ch_client.command("SYSTEM FLUSH LOGS query_log")
        read = ch_client.query(
            "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' "
            "AND position(log_comment, {tag:String}) > 0",
            parameters={"tag": tag},
        ).result_rows
        assert len(read) == 1, read
        return [str(r["source_resource_id"]) for r in rows], int(read[0][0])

    # The read counts whole granules of the facts' table, which other namespaces'
    # rows share, so each read is compared with the read before any document: the
    # documents outnumber what a write beside this test adds to those granules.
    _, without = await located()
    documents = 40_000
    _plant_documents(ch_client, org, team, documents)
    sources, read = await located()
    assert sources == ["", "", ""] and read - without < documents // 2, (read, without)

    _plant_facts(
        ch_client,
        org,
        team,
        1,
        prefix="defined",
        memory_type="definition",
        source_resource_id="kb://copy-02500.md",
    )
    # The key range of the one address in each part of the documents' table.
    sources, read = await located()
    assert sources[0] == "kb://copy-02500.md" and len(sources) == 4
    assert read - without < documents // 2, (read, without)


async def test_past_the_cap_only_the_citing_kinds_are_cut(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Fails when the locate reads more rows than the cap plus one, when 2,100 citing
    facts are served as a list and not as `too_large`, or when the facts the section
    lists by their tag lose their place."""
    cap = curator_store.SCAN_CAP
    team = await org.namespace("off")
    _plant_facts(
        ch_client, org, team, cap + 100, prefix="citing", grounding="cited", evidence=_cites_missing
    )
    _plant_facts(ch_client, org, team, 2, prefix="tagged", tags=["source-changed"])

    began = int(time.time()) - 1
    stale = await _stale(org, team)

    assert (stale["unavailable"], stale["citing_unavailable"]) == ("", "too_large")
    assert sorted(_listed(stale)) == [
        ("tagged/00000", "source_changed", ""),
        ("tagged/00001", "source_changed", ""),
    ]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    # Every locate that finished since the call began, this test's among them: the
    # statement returns at most one row over the cap, whatever the namespace holds.
    most, statements = ch_client.query(
        "SELECT max(result_rows), count() FROM system.query_log WHERE type = 'QueryFinish' "
        "AND event_time >= toDateTime({began:UInt32}) AND query NOT LIKE '%system.query_log%' "
        "AND query LIKE {locate:String}",
        parameters={"began": began, "locate": "%grounding, memory_type, source_resource_id%"},
    ).result_rows[0]
    assert statements >= 1 and most == cap + 1, (most, statements)


async def test_a_head_read_that_fails_mid_scan_lists_nothing_of_the_citing_kinds(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a head read that fails on its second list of keys serves the facts
    the first list judged: the section lists no citing fact, says `unavailable`, and
    keeps the facts it lists by their tag."""
    from server.knowledge.store import documents as documents_repo

    team = await org.namespace("off")
    _plant_facts(
        ch_client, org, team, 12, prefix="citing", grounding="cited", evidence=_cites_missing
    )
    _plant_facts(ch_client, org, team, 1, prefix="tagged", tags=["source-changed"])
    whole, cut = await curator_citing.stale_citing(org.org, team, curator_store.SCAN_CAP)
    assert (len(whole), cut) == (12, False)

    # Lists of a few keys each, and a store that answers the first and fails the second.
    monkeypatch.setattr(
        document_state.ch_params, "chunks", functools.partial(ch_params.chunks, limit=120)
    )
    read = documents_repo.document_heads
    calls: list[list[str]] = []

    async def failing(org_: str, namespace: str, uris: list[str], **kw: Any) -> Any:
        calls.append(uris)
        if len(calls) == 2:
            raise ConnectionError("the store did not answer")
        return await read(org_, namespace, uris, **kw)

    monkeypatch.setattr(documents_repo, "document_heads", failing)
    with pytest.raises(ConnectionError):
        await curator_citing.stale_citing(org.org, team, curator_store.SCAN_CAP)
    assert len(calls) == 2 and 0 < len(calls[0]) < 12

    calls.clear()
    section = await curator_status._stale(org.org, team, 20)
    assert section.citing_unavailable == "unavailable" and len(calls) == 2
    assert [f.code for f in section.listed] == ["source_changed"]
    calls.clear()
    assert await curator_status.count_sections(org.org, team, ["stale"], 20) == {"stale": (1, "")}


# ---- a namespace with a mirrored source ------------------------------------------------

_MISSES = (
    "SELECT asker, recorded_rule FROM loom.search_misses "
    "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY asker"
)
NOTE = (
    "Questions asked through the MCP search tool, a document search or the assistant read "
    "the mirrored source and are not counted. Drafts come from memory searches made over "
    "HTTP, an SDK or the CLI."
)


class _Asker:
    """The token a search is made with: a person's, by its subject."""

    def __init__(self, subject: str) -> None:
        self.subject, self.creator = subject, ""


async def _mirrored(o: _Org, copy: str = mirrored_cases.UNRELATED) -> str:
    """A namespace in `assist` mode with an active mirrored source whose mirror holds
    `copy` under an access list."""
    team = await o.namespace("assist")
    await _mirrored_copy.install(o.org, team, copy, AccessList(owner="source-owner"))
    return team


async def _search(
    o: _Org, namespace: str, asker: str, question: str, *, op: str = "memory.search"
) -> None:
    """One search of `asker` for `question` that found nothing, reported as the op's
    handler reports it, on a deployment that records knowledge gaps for people who sign
    in. `knowledge.search` reads the namespace's mirror, so its request carries the
    mirror mark. The miss runs in-process, as the tick does: the server under test
    records none, since CI runs it with gaps off and one identity for every caller.
    The insert `record_miss` schedules is awaited here."""
    scheduled: list[Any] = []

    def schedule(coro: Any, *, name: str, scope: Any = None) -> object:
        scheduled.append(coro)
        return object()

    with pytest.MonkeyPatch.context() as patch, request_work.bind(request_work.RequestWork()):
        patch.setattr(settings, "knowledge_gaps_enabled", True)
        patch.setattr(settings, "identity_provider", "gateway")
        patch.setattr(gaps_app, "every_replica_erases_gaps", lambda: True)
        patch.setattr(gaps_app, "current_capture_level", lambda: "query")
        patch.setattr(gaps_app, "current_operation", lambda: op)
        patch.setattr("server.auth.context.current_auth", lambda: _Asker(asker))
        patch.setattr("server.memory.app.after_write.schedule", schedule)
        if op == mirrored_cases.READS_THE_MIRROR:
            assert request_work.mark_mirrored()
        gaps_app.record_miss(op=op, org=o.org, namespace=namespace, query=question)
    for insert in scheduled:
        await insert


async def _older_miss(o: _Org, namespace: str, asker: str, question: str) -> None:
    """A miss as a build that does not state the rule stores it: a row inserted without
    the `recorded_rule` column."""
    row = {"org": o.org, "namespace": namespace, "asker": asker}
    await get_client().insert(
        "loom.search_misses", [{**row, "normalized": normalize_query(question)}]
    )


def _stored_misses(ch_client: Any, o: _Org, namespace: str) -> list[tuple[str, int]]:
    """Each miss the namespace stores as (its asker, its rule mark), by asker."""
    scope = {"org": o.org, "ns": namespace}
    return [(str(a), int(m)) for a, m in ch_client.query(_MISSES, parameters=scope).result_rows]


async def _built(o: _Org, namespace: str, monkeypatch: pytest.MonkeyPatch) -> int | None:
    """One gap build of the namespace, on a deployment that records knowledge gaps and
    keeps query text, as the pass that follows reads it: the gaps it holds."""
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(settings, "langfuse_capture_io_level", "query")
    monkeypatch.setattr(gaps_app, "every_replica_erases_gaps", lambda: True)
    return await knowledge_gaps.build_namespace(o.org, namespace)


def _scripted(monkeypatch: pytest.MonkeyPatch, answer: str = DRAFT) -> _Model:
    """A scripted model in place of the deployment's, for the opinions and the drafts."""
    model = _Model(answer)
    _asks(monkeypatch, model)
    monkeypatch.setattr(curator_drafts.llm_client, "get_llm_client", lambda: model)
    return model


async def _decided(o: _Org, namespace: str) -> list[str]:
    """Run one tick and return the code of each question its pass row holds for the
    namespace."""
    assert (await worker.run_pass())["failed"] == 0
    (row,) = await o.passes(namespace)
    return list(row["metadata"]["questions"]["by_hash"].values())


def _cited(ch_client: Any, o: _Org, namespace: str) -> list[tuple[str, str]]:
    """Of each drafted answer the namespace holds: the namespace and the address of the
    document it cites."""
    pointers = [json.loads(row[-1]) for row in _candidates(ch_client, o, namespace)]
    return [(str(p["namespace"]), str(p["key"])) for p in pointers]


async def test_three_marked_misses_in_a_mirrored_namespace_get_one_draft(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with a mirrored source gets no draft for a question three
    people asked through `memory.search`: when a miss is stored without the rule mark,
    when the walk stops for the mirrored source, or when the draft cites anything but
    the namespace's shared document."""
    _scripted(monkeypatch)
    team = await _mirrored(org)
    await _document(org, team, DOC, ANSWERS)
    for user in ("u1", "u2", "u3"):
        await _search(org, team, user, QUESTION)
    assert _stored_misses(ch_client, org, team) == [("u1", 1), ("u2", 1), ("u3", 1)]
    assert await _built(org, team, monkeypatch) == 1

    assert await _decided(org, team) == ["drafted"]
    assert _cited(ch_client, org, team) == [(team, DOC)]
    served = await org.call("curator.status", namespace=team, sections=["drafts"])
    assert (served["mirrored_source"], served["mirrored_source_note"]) == (True, NOTE)
    assert served["drafts"]["open"] == 1
    assert served["last_pass"]["questions"] == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 0},
        {"code": "drafted", "title": "An answer was drafted for review", "count": 1},
    ]


async def test_a_search_that_read_the_mirror_gives_no_question_and_the_status_says_so(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search that read the mirror stores a miss, when the namespace then
    has a question to draft from, or when the status does not say which searches
    count."""
    _scripted(monkeypatch)
    team = await _mirrored(org)
    await _document(org, team, DOC, ANSWERS)
    for user in ("u1", "u2", "u3"):
        await _search(org, team, user, QUESTION, op=mirrored_cases.READS_THE_MIRROR)
    assert _stored_misses(ch_client, org, team) == []
    # A sentinel miss of another namespace landed, so the empty read is not a late one.
    other = await org.namespace("off")
    await _search(org, other, "u1", QUESTION)
    assert _stored_misses(ch_client, org, other) == [("u1", 1)]
    assert _stored_misses(ch_client, org, team) == []
    assert await _built(org, team, monkeypatch) == 0

    assert await _decided(org, team) == []
    assert _cited(ch_client, org, team) == []
    served = await org.call("curator.status", namespace=team, sections=["drafts"])
    assert (served["mirrored_source"], served["mirrored_source_note"]) == (True, NOTE)
    assert "no_mirrored_source" not in {entry["code"] for entry in served["setup"]}
    # A namespace without a mirrored source sends no note.
    plain = await org.call("curator.status", namespace=other, sections=["drafts"])
    assert (plain["mirrored_source"], plain["mirrored_source_note"]) == (False, "")


async def test_a_passage_only_in_a_mirrored_document_gives_no_draft(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a passage that only a mirrored copy holds counts as one every reader
    of the namespace can read: the question must end `no_evidence`, with no call and no
    draft whose reference names the mirror or the copy."""
    model = _scripted(monkeypatch)
    team = await _mirrored(org, copy=ANSWERS)
    await _document(org, team, "kb://kitchen.md", mirrored_cases.UNRELATED)
    for user in ("u1", "u2", "u3"):
        await _search(org, team, user, QUESTION)
    assert await _built(org, team, monkeypatch) == 1

    assert await _decided(org, team) == ["no_evidence"]
    assert _cited(ch_client, org, team) == [] and _draft_calls(model) == []


async def test_an_older_builds_miss_counts_as_unmarked(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row inserted without the column reads as marked: three such misses
    in a namespace with a mirrored source must end `older_misses` and draft nothing,
    and the same three must stay draftable where no source is mirrored."""
    model = _scripted(monkeypatch)
    team = await _mirrored(org)
    plain = await org.namespace("assist")
    for namespace in (team, plain):
        await _document(org, namespace, DOC, ANSWERS)
        for user in ("u1", "u2", "u3"):
            await _older_miss(org, namespace, user, QUESTION)
        assert _stored_misses(ch_client, org, namespace) == [("u1", 0), ("u2", 0), ("u3", 0)]
        assert await _built(org, namespace, monkeypatch) == 1

    assert (await worker.run_pass())["failed"] == 0
    (waiting,) = await org.passes(team)
    assert waiting["metadata"]["questions"]["counts"] == {"draftable": 0, "older_misses": 1}
    assert _cited(ch_client, org, team) == []
    (drafted,) = await org.passes(plain)
    assert drafted["metadata"]["questions"]["counts"] == {"draftable": 0, "drafted": 1}
    assert _cited(ch_client, org, plain) == [(plain, DOC)]
    # One draft call: the question that waits was shown to no model.
    assert len(_draft_calls(model)) == 1
    served = await org.call("curator.status", namespace=team, sections=["drafts"])
    assert served["last_pass"]["questions"][1] == {
        "code": "older_misses",
        "title": "Asked by enough people only through searches recorded before the mirror rule",
        "count": 1,
    }


async def test_the_gap_draft_op_answers_as_before(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `knowledge.gaps.draft` counts marked askers alone in a namespace
    with a mirrored source: three unmarked misses still give one definition draft
    resting on the question, as in a namespace without one."""
    from server.knowledge.api.models_gaps import KnowledgeGapsDraftInput
    from server.llm import client
    from server.llm.fake import FakeLLMClient

    model = FakeLLMClient()
    shown: list[dict[str, Any]] = []
    complete = model.complete

    async def counted(system: str, user: str, **kwargs: Any) -> Any:
        shown.append(json.loads(user))
        return await complete(system, user, **kwargs)

    monkeypatch.setattr(model, "complete", counted)
    monkeypatch.setattr(client, "get_llm_client", lambda: model)
    team = await _mirrored(org)
    for user in ("u1", "u2", "u3"):
        await _older_miss(org, team, user, QUESTION)
    assert await _built(org, team, monkeypatch) == 1
    gap = gap_id(org.org, team, normalize_query(QUESTION))
    minimum = settings.knowledge_gaps_min_askers
    since = int(time.time())
    # The curator's count and the op's differ only by the mark.
    marked = await gap_drafts.eligibility(org.org, team, gap, since, minimum, marked_only=True)
    assert marked == ("older_misses", [])
    counted_all = await gap_drafts.eligibility(org.org, team, gap, since, minimum)
    assert counted_all == ("", [normalize_query(QUESTION)])
    drafted = await gap_drafts.handle_gap_draft(
        KnowledgeGapsDraftInput(org=org.org, namespace=team, gap_id=gap)
    )
    assert shown == [{"queries": [normalize_query(QUESTION)]}]
    row = await learnings_store.find_candidate(org.org, team, drafted.candidate_id)
    assert row is not None and row["source_kind"] == "knowledge_gap"
    assert json.loads(row["proposed_value"])["rests_on"] == {"gap_id": gap}


async def _case(
    o: _Org, case: dict[str, Any], ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str | None, str | None]:
    """Run one case of the fixture in a namespace of its own: the namespace, the code
    its one question ended with (None when it has no question) and the address of the
    document its draft cites (None when it has no draft)."""
    (copy,) = case["mirrored_copies"]
    team = await _mirrored(o, copy=copy)
    for document in case["shared_documents"]:
        await _document(o, team, document["uri"], document["content"])
    for miss in case["misses"]:
        if miss["marked"] or miss["route"] == mirrored_cases.READS_THE_MIRROR:
            await _search(o, team, miss["asker"], case["question"], op=miss["route"])
        else:
            await _older_miss(o, team, miss["asker"], case["question"])
    _scripted(monkeypatch, case["model_answer"])
    await _built(o, team, monkeypatch)
    decided = await _decided(o, team)
    cited = _cited(ch_client, o, team)
    assert len(decided) <= 1 and len(cited) <= 1, case["name"]
    assert all(namespace == team for namespace, _ in cited), case["name"]
    return team, (decided[0] if decided else None), (cited[0][1] if cited else None)


async def test_the_five_mirrored_cases_end_as_expected(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a case of `tests/fixtures/curator_mirrored_cases.py` ends with
    another code than it names, or its draft cites another document: a marked asker
    that is not counted, an unmarked one that is, a miss stored for a search that read
    the mirror, or a mirrored copy read as a shared document."""
    assert len(mirrored_cases.CASES) == 5
    ended = {}
    for case in mirrored_cases.CASES:
        _, code, cited = await _case(org, case, ch_client, monkeypatch)
        ended[case["name"]] = (code, cited)
    assert ended == {
        case["name"]: (case["expected_code"], case["expected_cited_key"])
        for case in mirrored_cases.CASES
    }


async def test_the_walk_with_ten_thousand_misses_reads_the_range_once(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when counting marked askers adds a statement over the misses or a second
    read of the namespace's range to the walk: each question is counted by one
    statement, which reads less than twice the range, with the mark and without it
    (`system.query_log`)."""
    questions = (
        "what is the refund window for annual plans",
        "who approves travel expenses over the limit",
        "where is the holiday calendar published",
        "how do we rotate the signing keys",
    )
    team = await _mirrored(org)
    scope = {"org": org.org, "namespace": team}
    # 2,500 askers a question, every second one through a marked miss; the last
    # question's misses are all unmarked.
    rows = [
        {
            **scope,
            "asker": f"u{n}",
            "normalized": normalize_query(question),
            "recorded_rule": int(n % 2 == 1 and question != questions[-1]),
        }
        for question in questions
        for n in range(2_500)
    ]
    await get_client().insert("loom.search_misses", rows)
    assert await _built(org, team, monkeypatch) == len(questions)
    # The walk's statements carry this test's tag in place of the worker's.
    monkeypatch.setattr(curator_questions, "set_query_tag", lambda tag: None)

    async def walked(mirrored: bool) -> tuple[list[str], list[int]]:
        """The codes of one walk, and the rows each of its statements over the misses
        read."""

        async def registered(org_: str, namespace: str) -> bool:
            return mirrored

        monkeypatch.setattr(curator_questions.gates, "mirrored_source", registered)
        tag = f"walk-misses-{uuid.uuid4().hex}"
        with query_tag(tag):
            walk = await curator_questions.walk(org.org, team, time.monotonic())
        assert walk is not None and walk.marked_only is mirrored
        ch_client.command("SYSTEM FLUSH LOGS query_log")
        read = ch_client.query(
            "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' "
            "AND position(log_comment, {tag:String}) > 0 "
            "AND has(tables, 'loom.search_misses')",
            parameters={"tag": tag},
        ).result_rows
        return sorted(code for _, code in walk.decided), [int(r[0]) for r in read]

    # The namespace holds no shared document, so a question that reaches the floor
    # ends `no_evidence` with no search.
    codes_marked, read_marked = await walked(True)
    assert codes_marked == ["no_evidence"] * 3 + ["older_misses"]
    codes_all, read_all = await walked(False)
    assert codes_all == ["no_evidence"] * 4
    for read in (read_marked, read_all):
        # One statement a question, each reading the namespace's range once.
        assert len(read) == len(questions), read
        assert all(len(rows) <= rows_read < 2 * len(rows) for rows_read in read), read


# ── A prepared correction for a reported fact ──────────────────────────────────

LIMIT_DOC = "kb://limits.md"
LIMIT_KEY = "limits/upload"
LIMIT_FACT = "The upload limit is 10 files a request."
LIMIT_QUOTE = "The upload limit is 20 files a request."
LIMIT_TEXT = (
    f"{LIMIT_QUOTE} The handbook says the upload limit is 20 files, and larger batches "
    "are split by the client."
)
LIMIT_VALUE = "The upload limit is 20 files a request, and larger batches are split."
LIMIT_PROBLEM = "The handbook says the upload limit is 20 files a request, not 10."
CORRECTION = json.dumps(
    {"answer": "revise", "value": LIMIT_VALUE, "quotes": [{"passage": 1, "text": LIMIT_QUOTE}]}
)


async def _reported(
    o: _Org,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "assist",
    document: bool = True,
    answer: str = CORRECTION,
) -> tuple[str, dict[str, Any], str, _Model]:
    """A namespace in `mode` with a shared fact that a person reported as incorrect
    and, with `document`, a shared document that says otherwise; the tick asks a model
    that answers `answer`. Returns the namespace, the fact as served, the report's id
    and the model."""
    model = _Model(answer)
    _asks(monkeypatch, model)
    team = await o.namespace(mode)
    if document:
        await _document(o, team, LIMIT_DOC, LIMIT_TEXT)
    await o.call("memory.set", namespace=team, agent="desk", memory_key=LIMIT_KEY, value=LIMIT_FACT)
    fact = await o.call("memory.get", namespace=team, agent="desk", memory_key=LIMIT_KEY)
    filed = await o.call(
        "knowledge.reports.submit",
        namespace=team,
        agent="desk",
        kind="incorrect",
        target_kind="memory",
        target_key=LIMIT_KEY,
        problem=LIMIT_PROBLEM,
    )
    return team, fact, str(filed["report_id"]), model


async def _corrections(o: _Org, namespace: str) -> list[dict[str, Any]]:
    """Every correction of the namespace as an admin reads it, the first attempt
    first."""
    listed = await o.call("knowledge.corrections.list", namespace=namespace)
    read = [
        (
            await o.call(
                "knowledge.corrections.get", namespace=namespace, correction_id=i["correction_id"]
            )
        )["correction"]
        for i in listed["items"]
    ]
    return sorted(read, key=lambda c: c["attempt"])


def _state(correction: dict[str, Any]) -> tuple[str, ...]:
    """A correction's state, result, reason and plan state."""
    return tuple(str(correction[f]) for f in ("state", "result", "reason", "plan_state"))


async def _next_pass(o: _Org, namespace: str) -> None:
    """One more `assist` pass of the namespace alone, a second after its newest: a
    pass row is named by the second it began."""
    rows = await o.passes(namespace)
    started = int(rows[-1]["run_id"][4:]) + 1 if rows else int(time.time())
    await worker._recorded_pass(o.org, namespace, "assist", started, True)


def _correction_calls(model: _Model) -> list[str]:
    """The prompts of the model's correction calls: those that show the reported fact.
    A tick serves every namespace of the store that set a mode, so the same model is
    asked about other tests' namespaces too."""
    return [p for p in model.prompts if LIMIT_FACT in p]


async def test_a_reported_fact_gets_a_prepared_correction_that_names_the_document(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when no correction awaits review, or its plan's item does not target the
    fact, propose the document's value, cite the document's revision with a quote that
    reads `found`, and name the report in `resolves`."""
    team, fact, report, model = await _reported(org, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0

    (made,) = await _corrections(org, team)
    assert (made["opened_by"], made["agent"], made["attempt"]) == ("process:curator", PASS_AGENT, 1)
    assert _state(made) == (
        "closed",
        "awaiting_review",
        "A shared document contradicts the reported fact.",
        "awaiting_review",
    )
    assert [i["ref"] for i in made["inputs"]] == [f"report:{report}", f"memory:{fact['memory_id']}"]
    # The spend limit is what the curator's share of the daily cost cap leaves, at most 1.
    assert made["limits"]["max_idle_s"] == 900 and 0 < made["limits"]["max_usd"] <= 1.0
    (item,) = made["plan"]
    assert (item["item"], item["action"], item["proposed"]) == ("revise-1", "revise", LIMIT_VALUE)
    target = item["target"]
    assert (target["memory_id"], target["version"], target["content_sha256"]) == (
        fact["memory_id"],
        fact["version"],
        fact["content_sha256"],
    )
    (cited,) = item["citations"]
    assert (cited["key"], cited["verdict"]) == (LIMIT_DOC, "found")
    assert LIMIT_QUOTE in cited["passage"]
    assert (item["resolves"], [s["ref"] for s in item["supports"]]) == (
        [report],
        [f"report:{report}"],
    )
    evidence, draft = made["stages"]
    assert (evidence["stage"], draft["stage"]) == ("evidence", "draft")
    assert [i["ref"] for i in evidence["inspected"]] == [f"document:{LIMIT_DOC}@{cited['version']}"]
    assert (draft["outcome"], draft["cost"]["source"]) == ("completed", "metered")
    # One call, which was shown the fact, the report's words and the passage.
    (prompt,) = _correction_calls(model)
    assert LIMIT_PROBLEM in prompt and LIMIT_QUOTE in prompt


@pytest.mark.skipif(pg.enabled(), reason="the ClickHouse authority's memory and learnings rows")
async def test_nothing_but_a_person_accepts_the_curators_plan(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the fact, the report or any served row changed after the pass, when
    a service account's accept is not refused, or when a person's accept does not
    publish the plan's text."""
    team, fact, report, _ = await _reported(org, monkeypatch)
    await org.call(
        "memory.set", namespace=team, agent="desk", memory_key="plain", value="Ship on Tuesdays."
    )
    scope = {"org": org.org, "ns": team}
    before = ch_client.query(_MEMORY, parameters=scope).result_rows
    columns = "report_id, version, state"
    reports = await _knowledge_reports.held(ch_client, org.org, columns, team)
    assert (len(before), len(reports)) == (2, 1)

    assert (await worker.run_pass())["failed"] == 0

    (made,) = await _corrections(org, team)
    assert made["plan_state"] == "awaiting_review"
    assert ch_client.query(_MEMORY, parameters=scope).result_rows == before
    assert await _knowledge_reports.held(ch_client, org.org, columns, team) == reports
    assert _candidates(ch_client, org, team) == []
    assert await org.call("memory.get", namespace=team, agent="desk", memory_key=LIMIT_KEY) == fact

    people = _people(org, team)
    accept = {
        "namespace": team,
        "correction_id": made["correction_id"],
        "approved_sha256": made["plan_sha256"],
    }
    by_robot = await _post(org, people["robot"], "knowledge.corrections.apply", **accept)
    assert by_robot.status_code == 403, by_robot.text
    assert by_robot.json()["detail"]["reason"] == "service_account"
    assert ch_client.query(_MEMORY, parameters=scope).result_rows == before

    await _ok(org, people["alice"], "knowledge.corrections.apply", **accept)
    now = await org.call("memory.get", namespace=team, agent="desk", memory_key=LIMIT_KEY)
    assert (now["value"], now["memory_id"]) == (LIMIT_VALUE, fact["memory_id"])
    after = (await _corrections(org, team))[0]
    assert (after["plan_state"], after["applied_items"]) == ("applied", 1)
    closed = await org.call("knowledge.reports.get", namespace=team, report_id=report)
    assert closed["report"]["state"] == "resolved"


async def test_no_shared_document_means_evidence_unavailable_and_no_call(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a model is called for a fact no shared document covers, or the
    correction is not closed `evidence_unavailable` with no plan and no stage."""
    team, _, _, model = await _reported(org, monkeypatch, document=False)
    assert (await worker.run_pass())["failed"] == 0

    (made,) = await _corrections(org, team)
    assert _state(made) == (
        "closed",
        "evidence_unavailable",
        "No shared document of the namespace covers the reported fact.",
        "",
    )
    assert (made["plan"], made["stages"]) == ([], [])
    assert _correction_calls(model) == []
    (row,) = await org.passes(team)
    assert row["metadata"]["corrections"] == {"counts": {"evidence_unavailable": 1}}


async def test_adding_the_document_makes_the_next_pass_prepare_a_plan(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass opens a second correction while no document covers the fact,
    or when the pass after the document was added prepares no plan."""
    team, _, _, model = await _reported(org, monkeypatch, document=False)
    await _next_pass(org, team)
    await _next_pass(org, team)
    (waiting,) = await _corrections(org, team)
    assert waiting["result"] == "evidence_unavailable"

    await _document(org, team, LIMIT_DOC, LIMIT_TEXT)
    await _next_pass(org, team)
    first, second = await _corrections(org, team)
    assert (first["result"], second["attempt"]) == ("evidence_unavailable", 2)
    assert _state(second)[1::2] == ("awaiting_review", "awaiting_review")
    assert len(_correction_calls(model)) == 1
    counted = [row["metadata"].get("corrections") for row in await org.passes(team)]
    assert counted == [
        {"counts": {"evidence_unavailable": 1}},
        {"counts": {"evidence_unavailable": 1}},
        {"counts": {"prepared": 1}},
    ]


async def test_findings_mode_prepares_nothing(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass of a namespace in `findings` opens a correction, calls a model
    or counts the step in its row."""
    team, _, _, model = await _reported(org, monkeypatch, mode="findings")
    assert (await worker.run_pass())["failed"] == 0
    assert await _corrections(org, team) == []
    assert _correction_calls(model) == []
    (row,) = await org.passes(team)
    assert "corrections" not in row["metadata"]
    assert (await org.status(team))["last_pass"]["corrections"] == []


class _Slow(_Model):
    """A model whose correction call never answers inside the call's time."""

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        self.prompts.append(user)
        raise TimeoutError


async def test_a_scripted_model_that_times_out_leaves_a_coded_correction_and_no_plan(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call that ran out of time leaves an open correction or a plan, or
    when the next pass does not try the fact again."""
    team, _, _, _ = await _reported(org, monkeypatch)
    slow = _Slow("")
    _asks(monkeypatch, slow)
    await _next_pass(org, team)

    (made,) = await _corrections(org, team)
    assert _state(made) == ("cancelled", "", "timeout", "")
    assert made["plan"] == []
    assert [(s["stage"], s["outcome"], s["reason"]) for s in made["stages"]] == [
        ("evidence", "completed", ""),
        ("draft", "failed", "timeout"),
    ]
    assert len(_correction_calls(slow)) == 1

    _asks(monkeypatch, _Model(CORRECTION))
    await _next_pass(org, team)
    _, again = await _corrections(org, team)
    assert (again["attempt"], again["plan_state"]) == (2, "awaiting_review")


async def test_the_pass_row_and_status_count_the_step_in_codes_only(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pass row's metadata holds a key, an id or a word of the fact or
    the report, or `last_pass.corrections` lacks `prepared`."""
    team, fact, report, _ = await _reported(org, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0

    (row,) = await org.passes(team)
    assert row["metadata"]["corrections"] == {"counts": {"prepared": 1}}
    (made,) = await _corrections(org, team)
    assert made["run_id"] == row["run_id"]
    text = json.dumps(row["metadata"])
    for held in (LIMIT_KEY, fact["memory_id"], report, made["correction_id"], "upload", "handbook"):
        assert held not in text, held
    served = (await org.status(team))["last_pass"]
    assert served["corrections"] == [
        {"code": "prepared", "title": "A correction was prepared", "count": 1}
    ]
    assert (served["model"], served["llm_calls"]) == ("ok", 1)

    # The next pass leaves the plan to its reviewer, and says so.
    await _next_pass(org, team)
    assert (await org.status(team))["last_pass"]["corrections"] == [
        {"code": "awaiting_review", "title": "A prepared correction awaits review", "count": 1}
    ]
    assert len(await _corrections(org, team)) == 1


async def test_the_curator_prepares_a_plan_where_review_is_required(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the plan's dry run meets the refusal a namespace whose review rule
    is on gives a process's own write over a fact, so the curator can prepare no plan
    there, or when the pass changes the fact."""
    team, fact, _, _ = await _reported(org, monkeypatch)
    # The rule, as a person's turn-on stores it on a server that requires sign-in.
    ch_client.command(
        "INSERT INTO loom.namespaces SELECT * REPLACE ('independent' AS review_policy, "
        "updated_at + INTERVAL 1 SECOND AS updated_at) FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org.org, "ns": team},
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    assert (await org.call("namespace.get", namespace=team))["review_policy"] == "independent"

    assert (await worker.run_pass())["failed"] == 0
    (made,) = await _corrections(org, team)
    assert _state(made)[1::2] == ("awaiting_review", "awaiting_review")
    assert await org.call("memory.get", namespace=team, agent="desk", memory_key=LIMIT_KEY) == fact


async def test_two_runs_at_once_prepare_exactly_one_plan_for_one_report(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two correction steps started together on one namespace, outside the
    pass lease, leave two plans awaiting review or make two model calls for the
    report: the open is the guard, and the run that lost it reads `in_progress`."""
    team, _, _, model = await _reported(org, monkeypatch)
    began, started = time.monotonic(), int(time.time())

    done = await asyncio.gather(
        *(
            curator_corrections.run_step(
                org.org, team, began, started + n, curator_opinions.ModelWork()
            )
            for n in range(2)
        )
    )

    assert sorted(next(iter(d.counts)) for d in done) == ["in_progress", "prepared"]
    (made,) = await _corrections(org, team)
    assert made["plan_state"] == "awaiting_review"
    assert len(_correction_calls(model)) == 1


async def test_a_worker_stopped_after_the_open_is_retried_by_a_later_pass(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a correction whose worker stopped after the open stays open past its
    idle limit, or no later pass cancels it as `interrupted` and prepares the plan."""
    team, _, _, model = await _reported(org, monkeypatch)

    class Stopped(BaseException):
        """The worker's process ending: no handler of the step catches it."""

    async def stop(*_: Any, **__: Any) -> None:
        raise Stopped

    with monkeypatch.context() as killed:
        killed.setattr(curator_corrections, "_prepared", stop)
        with pytest.raises(Stopped):
            await curator_corrections.run_step(
                org.org, team, time.monotonic(), int(time.time()) - 2, curator_opinions.ModelWork()
            )
    (left,) = await _corrections(org, team)
    assert (_state(left)[0], left["stages"], left["interrupted"]) == ("open", [], False)

    # Inside its idle limit the correction is its worker's: a pass leaves it alone.
    await _next_pass(org, team)
    assert [_state(c)[0] for c in await _corrections(org, team)] == ["open"]
    assert _correction_calls(model) == []

    # Past the limit: the row as it reads once the limit's seconds have gone by.
    await correction_rows.changed(org.org, team, [left["correction_id"]], idle_s=3600)
    assert (await _corrections(org, team))[0]["interrupted"] is True
    await _next_pass(org, team)
    first, second = await _corrections(org, team)
    assert _state(first) == ("cancelled", "", "interrupted", "")
    assert (second["attempt"], second["plan_state"]) == (2, "awaiting_review")
    assert len(_correction_calls(model)) == 1


# ── The flagged row links to the newest correction on its report ───────────────

LIMIT_QUOTE_NOW = "The upload limit is 30 files a request."
LIMIT_TEXT_NOW = (
    f"{LIMIT_QUOTE_NOW} The handbook says the upload limit is 30 files, and larger batches "
    "are split by the client."
)
LIMIT_VALUE_NOW = "The upload limit is 30 files a request, and larger batches are split."
CORRECTION_NOW = json.dumps(
    {
        "answer": "revise",
        "value": LIMIT_VALUE_NOW,
        "quotes": [{"passage": 1, "text": LIMIT_QUOTE_NOW}],
    }
)
# A correction row as the store holds one that is closed with a plan awaiting review.
_CORRECTION_ROW = [
    "org",
    "namespace",
    "correction_id",
    "version",
    "attempt",
    "opened_by",
    "report_ids",
    "inputs",
    "limits",
    "max_idle_s",
    "state",
    "result",
    "plan_state",
    "opened_at",
    "updated_at",
]


async def _flagged(o: _Org, namespace: str, limit: int = 20) -> dict[str, Any]:
    """The `flagged` section as the namespace's administrator reads it."""
    served = await o.call("curator.status", namespace=namespace, sections=["flagged"], limit=limit)
    return dict(served["flagged"])


async def _accept(o: _Org, namespace: str, correction_id: str) -> None:
    """A person who administers the namespace accepts the correction's plan by its hash."""
    plan = await o.call(
        "knowledge.corrections.get", namespace=namespace, correction_id=correction_id
    )
    await _ok(
        o,
        _people(o, namespace)["alice"],
        "knowledge.corrections.apply",
        namespace=namespace,
        correction_id=correction_id,
        approved_sha256=plan["correction"]["plan_sha256"],
    )


async def test_the_flagged_row_links_to_its_prepared_correction(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the reported fact's row carries a correction before a pass prepared
    one, or when after the pass it lacks the plan's id, `plan_state` `awaiting_review`
    or that the curator opened it."""
    team, fact, report, _ = await _reported(org, monkeypatch)
    before = await _flagged(org, team)
    (row,) = before["items"]
    assert (row["code"], row["ref"], row["correction"]) == ("problem_reported", report, None)
    assert before["corrections_unavailable"] is False

    assert (await worker.run_pass())["failed"] == 0

    (made,) = await _corrections(org, team)
    after = await _flagged(org, team)
    (row,) = after["items"]
    assert (row["memory_id"], row["ref"]) == (fact["memory_id"], report)
    assert row["correction"] == {
        "correction_id": made["correction_id"],
        "state": "closed",
        "result": "awaiting_review",
        "plan_state": "awaiting_review",
        "by_curator": True,
    }
    assert after["corrections_unavailable"] is False
    # The link holds an id and codes: no word of the fact, the report or the plan.
    text = json.dumps(row["correction"])
    for held in ("upload", "handbook", LIMIT_KEY):
        assert held not in text, held


async def test_a_person_accepts_it_and_the_report_is_resolved(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, after a person accepts the plan the row links to, the fact does not
    read the document's value, the report is not resolved, or the fact is still
    flagged."""
    team, fact, report, _ = await _reported(org, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0
    (row,) = (await _flagged(org, team))["items"]

    await _accept(org, team, row["correction"]["correction_id"])

    now = await org.call("memory.get", namespace=team, agent="desk", memory_key=LIMIT_KEY)
    assert (now["value"], now["memory_id"]) == (LIMIT_VALUE, fact["memory_id"])
    closed = await org.call("knowledge.reports.get", namespace=team, report_id=report)
    assert closed["report"]["state"] == "resolved"
    flagged = await _flagged(org, team)
    assert flagged["items"] == [] and flagged["corrections_unavailable"] is False


async def test_a_row_published_by_a_plan_goes_stale_with_its_source_and_a_new_plan_clears_it(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the fact an accepted plan published is not listed `source_changed`
    once its document holds other text, or when an `outdated` report, a pass and a
    second accepted plan do not take it off the stale list."""
    team, fact, _, _ = await _reported(org, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0
    (first,) = (await _flagged(org, team))["items"]
    await _accept(org, team, first["correction"]["correction_id"])
    assert (await _stale(org, team))["items"] == []

    await _document(org, team, LIMIT_DOC, LIMIT_TEXT_NOW)

    stale = await _stale(org, team)
    assert _listed(stale) == [(LIMIT_KEY, "source_changed", f"document:{LIMIT_DOC}")], stale
    assert stale["items"][0]["memory_id"] == fact["memory_id"]

    again = await org.call(
        "knowledge.reports.submit",
        namespace=team,
        agent="desk",
        kind="outdated",
        target_kind="memory",
        target_key=LIMIT_KEY,
        problem="The handbook now says the upload limit is 30 files a request, not 20.",
    )
    _asks(monkeypatch, _Model(CORRECTION_NOW))
    await _next_pass(org, team)
    (second,) = (await _flagged(org, team))["items"]
    assert second["ref"] == again["report_id"]
    link = second["correction"]
    assert link["correction_id"] != first["correction"]["correction_id"]
    assert (link["plan_state"], link["by_curator"]) == ("awaiting_review", True)

    await _accept(org, team, link["correction_id"])

    now = await org.call("memory.get", namespace=team, agent="desk", memory_key=LIMIT_KEY)
    assert (now["value"], now["memory_id"]) == (LIMIT_VALUE_NOW, fact["memory_id"])
    assert (await _stale(org, team))["items"] == []
    assert (await _flagged(org, team))["items"] == []


async def test_a_result_with_no_plan_is_served_with_its_result(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reported fact no shared document covers lacks the correction that
    closed `evidence_unavailable`, or serves a plan state for it."""
    team, _, report, _ = await _reported(org, monkeypatch, document=False)
    assert (await worker.run_pass())["failed"] == 0

    (made,) = await _corrections(org, team)
    (row,) = (await _flagged(org, team))["items"]
    assert (row["ref"], row["correction"]) == (
        report,
        {
            "correction_id": made["correction_id"],
            "state": "closed",
            "result": "evidence_unavailable",
            "plan_state": "",
            "by_curator": True,
        },
    )


async def test_a_hosts_correction_on_the_report_is_linked_and_not_called_the_curators(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row keeps the curator's correction after a service account opened
    a later one on the same report, or when `by_curator` is true for the correction a
    service account opened."""
    team, _, report, _ = await _reported(org, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0
    (row,) = (await _flagged(org, team))["items"]
    curators = row["correction"]
    assert (curators["plan_state"], curators["by_curator"]) == ("awaiting_review", True)

    opened = await _ok(
        org,
        _people(org, team)["robot"],
        "knowledge.corrections.open",
        namespace=team,
        inputs=[f"report:{report}"],
    )
    hosts = opened["correction"]
    assert hosts["correction_id"] != curators["correction_id"]
    assert hosts["opened_by"] != "process:curator"

    # Two corrections name the report: the row shows the one that changed last.
    (row,) = (await _flagged(org, team))["items"]
    assert row["correction"] == {
        "correction_id": hosts["correction_id"],
        "state": "open",
        "result": "",
        "plan_state": "",
        "by_curator": False,
    }


async def test_a_failed_correction_read_keeps_the_status_and_says_so(
    org: _Org,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a correction read that raises fails the status, drops the reported
    fact from the list, leaves `corrections_unavailable` false or is not named in
    `degraded`."""
    team, fact, report, _ = await _reported(org, monkeypatch)
    assert (await worker.run_pass())["failed"] == 0
    asked = CuratorStatusInput(org=org.org, namespace=team, sections=["flagged"])
    # Positive control: the handler in-process reads the link the server serves.
    read = (await curator_status.handle_curator_status(asked)).flagged
    assert read is not None and read.items[0].correction is not None

    async def failing(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the store did not answer")

    monkeypatch.setattr(corrections_store, "newest_by_reports", failing)
    degradations.begin()
    flagged = (await curator_status.handle_curator_status(asked)).flagged
    assert flagged is not None and flagged.corrections_unavailable is True
    assert [(i.memory_id, i.ref, i.correction) for i in flagged.items] == [
        (fact["memory_id"], report, None)
    ]
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: corrections_unread"
    ]


_REPORTED_FACTS = 2000
_STATUS_CALLS = 5


@pytest.mark.skipif(pg.enabled(), reason="the ClickHouse authority's correction statements")
async def test_status_with_two_thousand_flagged_rows_reads_corrections_once(
    org: _Org,  # noqa: F811 — the fixture
    ch_client: Any,
) -> None:
    """Two thousand reported facts, each with a correction on its report. Fails when
    the status issues more than one statement on loom.corrections, when a listed fact
    lacks the correction on its own report, or when the median of five calls is over
    the operation's budget."""
    team = await org.namespace("off")
    _plant_facts(ch_client, org, team, _REPORTED_FACTS, prefix="reported")
    filed = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
    ch_client.insert(
        "loom.knowledge_reports",
        [
            [org.org, team, "writer", "-", "-", f"rep-{n:05d}", 1, "incorrect", "open"]
            + ["memory", f"reported/{n:05d}", "The number is wrong.", "human:ann", filed]
            for n in range(_REPORTED_FACTS)
        ],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "report_id",
            "version",
            "kind",
            "state",
            "target_kind",
            "target_key",
            "problem",
            "reporter",
            "created_at",
        ],
    )
    ch_client.insert(
        "loom.corrections",
        [
            [org.org, team, f"cor-{n:05d}-01", 1, 1, "process:curator", [f"rep-{n:05d}"]]
            + ["[]", "{}", 900, "closed", "awaiting_review", "awaiting_review", filed, filed]
            for n in range(_REPORTED_FACTS)
        ],
        column_names=_CORRECTION_ROW,
    )

    limit = 50
    tag = f"status-corrections-{uuid.uuid4().hex}"
    asked = CuratorStatusInput(org=org.org, namespace=team, sections=["flagged"], limit=limit)
    with query_tag(tag):
        flagged = (await curator_status.handle_curator_status(asked)).flagged
    assert flagged is not None and (flagged.unavailable, flagged.corrections_unavailable) == (
        "",
        False,
    )
    assert len(flagged.items) == limit
    for item in flagged.items:
        assert item.correction is not None
        assert item.correction.correction_id == f"cor-{item.ref[4:]}-01", item
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    statements = ch_client.query(
        "SELECT result_rows FROM system.query_log WHERE type = 'QueryFinish' "
        "AND position(log_comment, {tag:String}) > 0 "
        "AND has(tables, 'loom.corrections')",
        parameters={"tag": tag},
    ).result_rows
    # One statement for every listed report, one row a report.
    assert [int(r[0]) for r in statements] == [limit], statements

    took = []
    for _ in range(_STATUS_CALLS):
        started = time.perf_counter()
        served = await _flagged(org, team, limit)
        took.append(time.perf_counter() - started)
        assert len(served["items"]) == limit
        assert all(i["correction"]["plan_state"] == "awaiting_review" for i in served["items"])
    median = sorted(took)[len(took) // 2]
    budget = OP_BUDGETS_P99_MS["curator.status"] * settings.latency_budget_multiplier / 1000
    print(
        f"\ncurator.status, {_REPORTED_FACTS} reported facts with a correction each,"
        f" {_STATUS_CALLS} calls: median {median * 1000:.0f} ms, budget {budget * 1000:.0f} ms"
    )
    assert median <= budget, f"median {median * 1000:.0f} ms, budget {budget * 1000:.0f} ms"
