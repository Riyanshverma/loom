"""The draft step of an `assist` pass: what ends a question and with which code, what a
pass remembers of a question it decided, when no call is made, and that nothing is
written unless every check passed. A question that is a missing-knowledge report is
read again before its draft is stored, and its candidate names the report and holds
none of its words.

The step runs over seams the test answers: the walk's `draftable` questions with their
passages, a scripted model, the citation check, the dry run of `memory.set`, the review
queue and the pass rows. Each write and each call is recorded, so a test asserts both
the code and that nothing else happened.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import lease_writes
from server.knowledge.app import report_questions
from server.knowledge.app.gap_drafts import BuiltGap
from server.knowledge.app.report_questions import ReportQuestion
from server.knowledge.domain import citation_pointer
from server.knowledge.domain.gaps import gap_id
from server.knowledge.domain.rolling import may_be_rolling
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import (
    curator_draft_review,
    curator_drafts,
    curator_opinions,
    curator_questions,
    definition_queue,
)
from server.memory.app import curator_gates as gates
from server.memory.domain import curator as codes
from server.memory.domain import curator_prompts as prompts
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.store import learnings as learnings_store
from server.memory.store import refusals
from server.settings.catalog import LLM_MAX_TOKENS
from server.tasks.domain.session_runs import PASS_AGENT, pass_run_id
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.asyncio

ORG, NS = "acme", "team"
STARTED = 1_800_000_000
DOC = "kb://returns.md"
PASSAGE = (
    "Returns are accepted within thirty days of delivery. Send the parcel back with the "
    "prepaid label from https://returns.example/label and keep the receipt."
)
# The passage with more after it, so that it holds a quote over the upper length bound.
LONG_PASSAGE = PASSAGE + " Each parcel is weighed, photographed and logged on arrival." * 4
QUOTE = "Returns are accepted within thirty days of delivery."
VALUE = "A customer may return an order within thirty days of delivery."
# The store's count of open drafts, kept here because `world` replaces it on its module.
_open_drafts = learnings_store.open_drafts


def _gap(n: int = 1) -> BuiltGap:
    head = f"question {n}: how long may a customer return an order"
    return BuiltGap(gap_id(ORG, NS, head), head, ())


def _report(n: int = 1, problem: str = "") -> ReportQuestion:
    """An open missing-knowledge report as the walk read it."""
    text = problem or f"report {n}: nothing says how long a customer may return an order"
    return ReportQuestion(f"rep-{n:04d}", text, datetime(2030, 2, n, tzinfo=UTC))


def _hit(content: str = PASSAGE, *, uri: str = DOC, revision: int = 3, idx: int = 0) -> Any:
    return SimpleNamespace(
        source_uri=uri, revision=revision, chunk_idx=idx, content=content, context="Handbook"
    )


def _answer(value: str = VALUE, quotes: Any = None, **more: Any) -> str:
    listed = [{"passage": 1, "text": QUOTE}] if quotes is None else quotes
    return json.dumps({"answer": "fact", "value": value, "quotes": listed, **more})


class _World:
    """What the step reads and writes, set by the test."""

    def __init__(self) -> None:
        self.fleet = True
        self.provider = True
        self.mode = "assist"
        self.model_on = True
        self.under_cap = True
        self.open_drafts = 0
        # The pass rows the lookback reads, newest first.
        self.rows: list[dict[str, Any]] = []
        # The model's answers in order, the last repeated; an exception is raised.
        self.answers: list[Any] = [_answer()]
        self.prompts: list[tuple[str, str, dict[str, Any]]] = []
        # The class of the model a call asks; the fixture sets the scripted one.
        self.model: Any = None
        # Whether the citation check finds each quote, and the quotes it was asked.
        self.found = True
        self.cited: list[Any] = []
        self.eligibility = ""
        # How each read of step 8 was asked to count: marked askers alone, or everyone.
        self.marked_only: list[bool] = []
        # What the second read of a report answers, or raises, and the reports it read.
        self.still_open: str | Exception = report_questions.OPEN
        self.reread: list[str] = []
        # What the dry run answers or raises, and the writes it was sent.
        self.dry_run: Any = MemorySetOutput(
            version=0, memory_key="k", conflict_verdict="clear", noop=True, dry_run=True
        )
        self.dry_runs: list[MemorySetInput] = []
        # The candidates the queue holds by id, and what an insert raises.
        self.queue: dict[str, dict[str, Any]] = {}
        self.persist_raises: Exception | None = None
        self.waits: list[float] = []
        self.clock = 0.0
        self.failures: list[str] = []
        # Each document's metadata by address, as its live row reads; one not named is an
        # upload's, None has no row, and an exception fails the read.
        self.documents: dict[str, dict[str, Any] | None] = {}
        self.documents_raise: Exception | None = None
        self.document_reads: list[list[tuple[str, str]]] = []

    def walk(
        self, *questions: tuple[BuiltGap | ReportQuestion, list[Any]]
    ) -> curator_questions.Walk:
        """The walk that counted each gap or report of `questions` as `draftable`."""
        asked = [
            (
                curator_questions.of_gap(q)
                if isinstance(q, BuiltGap)
                else curator_questions.of_report(q),
                passages,
            )
            for q, passages in questions
        ]
        return curator_questions.Walk(
            decided=[(question.hash, "draftable") for question, _ in asked],
            built_s=STARTED - 3600,
            draftable=asked,
        )

    async def step(
        self, walked: curator_questions.Walk, work: curator_opinions.ModelWork | None = None
    ) -> curator_opinions.ModelWork:
        work = work or curator_opinions.ModelWork()
        await curator_drafts.run_step(ORG, NS, 0.0, STARTED, walked, work)
        return work

    def remember(self, walked: curator_questions.Walk) -> None:
        """File `walked` as the newest pass row of the namespace."""
        self.rows.insert(0, {"metadata": json.dumps(walked.metadata())})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def fleet_ready() -> bool:
        return w.fleet

    async def provider(org: str = "", namespace: str = "") -> bool:
        return w.provider

    async def pass_mode(org: str, namespace: str) -> str:
        return w.mode

    async def model_on(org: str, namespace: str) -> bool:
        return w.model_on

    async def under_cap(org: str, namespace: str) -> bool:
        return w.under_cap

    async def open_drafts(org: str, namespace: str, kind: str, *, limit: int) -> int:
        assert (org, namespace, kind, limit) == (ORG, NS, CURATOR_DRAFT_KIND, 21)
        # A draft the step wrote waits for review too.
        return min(limit, w.open_drafts + len(w.queue))

    async def pass_rows(org: str, namespaces: list[str], lower: int, limit: int) -> Any:
        assert (org, namespaces, lower, limit) == (ORG, [NS], 0, 30)
        return w.rows[:limit]

    async def resolve_or_off(org: str, namespace: str) -> str:
        return "off"

    class Model:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            w.prompts.append((system, user, kw))
            answer = w.answers[min(len(w.prompts), len(w.answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(text=answer)

    async def check_citations(org: str, namespace: str, citations: Any) -> Any:
        assert (org, namespace) == (ORG, NS)
        w.cited.extend(citations)
        verdict = "found" if w.found else "not_in_cited_revision"
        return SimpleNamespace(
            citations=[
                SimpleNamespace(
                    verdict=verdict,
                    recheck=f"{n}:20:{'a' * 64}",
                    text_sha256="b" * 64,
                    _doc_sha256="c" * 64,
                )
                for n, _ in enumerate(citations)
            ]
        )

    async def eligibility(
        org: str, namespace: str, gap: BuiltGap, built_s: int, *, marked_only: bool = False
    ) -> str:
        assert built_s == STARTED - 3600
        w.marked_only.append(marked_only)
        return w.eligibility

    async def still_open(org: str, namespace: str, report_id: str) -> str:
        assert (org, namespace) == (ORG, NS)
        w.reread.append(report_id)
        if isinstance(w.still_open, Exception):
            raise w.still_open
        return w.still_open

    async def handle_memory_set(input: MemorySetInput) -> MemorySetOutput:
        w.dry_runs.append(input)
        if isinstance(w.dry_run, Exception):
            raise w.dry_run
        answer: MemorySetOutput = w.dry_run
        return answer

    @asynccontextmanager
    async def holding(name: str, *, ttl_s: float, wait_s: float = 0.0) -> Any:
        assert name.startswith(f"definition.review/{ORG}/{NS}/")
        w.waits.append(wait_s)
        yield True

    async def find_candidate(org: str, namespace: str, cid: str) -> Any:
        return w.queue.get(cid)

    async def persist(row: dict[str, Any], *, wait_s: float = 0.0) -> None:
        w.waits.append(wait_s)
        if w.persist_raises is not None:
            raise w.persist_raises
        w.queue[row["candidate_id"]] = row

    async def rolling_rows(org: str, keys: Any) -> dict[tuple[str, str], bool]:
        assert org == ORG
        w.document_reads.append(list(keys))
        if w.documents_raise is not None:
            raise w.documents_raise
        found = {k: w.documents.get(k[1], {}) for k in keys}
        return {k: may_be_rolling(meta) for k, meta in found.items() if meta is not None}

    d = curator_drafts
    monkeypatch.setattr(d.hit_documents, "rolling_rows", rolling_rows)
    monkeypatch.setattr(curator_draft_review, "fleet_ready", fleet_ready)
    monkeypatch.setattr(gates, "provider", provider)
    monkeypatch.setattr(curator_opinions.store, "pass_mode", pass_mode)
    monkeypatch.setattr(gates, "model_on", model_on)
    monkeypatch.setattr(curator_opinions, "_under_cap", under_cap)
    monkeypatch.setattr(gates.learnings, "open_drafts", open_drafts)
    monkeypatch.setattr(d.run, "pass_rows", pass_rows)
    monkeypatch.setattr(d.capture_consent, "resolve_or_off", resolve_or_off)
    w.model = Model
    monkeypatch.setattr(d.llm_client, "get_llm_client", lambda: w.model())
    monkeypatch.setattr(d, "check_citations", check_citations)
    monkeypatch.setattr(d.questions, "eligibility", eligibility)
    monkeypatch.setattr(d.report_questions, "still_open", still_open)
    monkeypatch.setattr(d, "handle_memory_set", handle_memory_set)
    monkeypatch.setattr(d.leases, "holding", holding)
    monkeypatch.setattr(d.learnings, "find_candidate", find_candidate)
    monkeypatch.setattr(d.definition_queue, "persist", persist)
    monkeypatch.setattr(d, "emit_worker_cost_event_for", lambda **kw: None)
    monkeypatch.setattr(d.pass_context, "check_stop", lambda: None)
    monkeypatch.setattr(
        d.pass_context, "note_failure", lambda e, what: w.failures.append(f"{what}: {e}")
    )
    monkeypatch.setattr(d.time, "monotonic", lambda: w.clock)
    return w


def _codes(walked: curator_questions.Walk) -> list[str]:
    return [code for _, code in walked.decided]


async def test_a_draft_is_one_pending_candidate_with_a_pointer_and_no_quote(world: _World) -> None:
    """Fails when the candidate is not a `pending` row of the kind under the gap's draft
    key, when its pointer holds a quote's text, or when the pass row keeps no hash of
    what the question was decided on."""
    gap = _gap()
    walked = world.walk((gap, [_hit(), _hit("Another passage of the same handbook.", idx=1)]))
    work = await world.step(walked)

    assert _codes(walked) == ["drafted"]
    (row,) = world.queue.values()
    assert row["candidate_id"] == curator_drafts.candidate_id(
        ORG, NS, CURATOR_DRAFT_KIND, gap.gap_id
    )
    assert (row["source_kind"], row["source_resource_id"]) == (CURATOR_DRAFT_KIND, gap.gap_id)
    assert (row["status"], row["agent"], row["memory_type"]) == ("pending", PASS_AGENT, "semantic")
    assert row["memory_key"] == curator_questions.draft_key(gap.gap_id)
    assert json.loads(row["proposed_value"]) == VALUE
    assert row["rationale"] == "Drafted from a shared document; requires admin review."
    assert json.loads(row["evidence"]) == {
        "kind": "document",
        "namespace": NS,
        "key": DOC,
        "version": 3,
        "sha256": "b" * 64,
        "doc_sha256": "c" * 64,
        "recheck": [f"0:20:{'a' * 64}"],
        "missed": 0,
        "run_id": pass_run_id(STARTED),
    }
    assert QUOTE not in json.dumps(row, default=str).replace(json.dumps(VALUE), "")
    # The citation check was asked about the quote in the passages' revision.
    (cited,) = world.cited
    assert (cited.ref.key, cited.ref.version, cited.quote) == (DOC, 3, QUOTE)
    # One call, at the stage's budget, with the question and each passage in a fence.
    ((system, user, kw),) = world.prompts
    assert system == prompts.DRAFT_SYSTEM and kw["max_tokens"] == LLM_MAX_TOKENS["curator_answer"]
    assert LLM_MAX_TOKENS["curator_answer"] == 900
    assert user.count("<<memory ") == 3 and gap.head in user and PASSAGE in user
    assert (work.code, work.llm_calls) == ("ok", 1)
    # The row keeps a keyed hash of the material, and names no document or passage.
    stored = walked.metadata()["questions"]
    question = curator_questions.question_hash(gap.gap_id)
    assert stored["counts"] == {"draftable": 0, "drafted": 1}
    assert list(stored["shown"]) == [question] and len(stored["shown"][question]) == 12
    assert DOC not in json.dumps(stored) and "Returns" not in json.dumps(stored)


async def test_a_new_drafts_pointer_carries_the_document_hash(world: _World) -> None:
    """Fails when the pointer lacks `namespace`, `missed` or `doc_sha256`, loses
    `run_id`, or is not what the accepted fact keeps as its reference: the document
    row's hash is what a later read compares the document with."""
    second = "The prepaid label is valid for fourteen days after it is printed."
    quotes = [{"passage": 1, "text": QUOTE}, {"passage": 2, "text": second}]
    world.answers = [_answer(quotes=quotes)]
    walked = world.walk((_gap(), [_hit(), _hit(second, idx=1)]))
    await world.step(walked)

    assert _codes(walked) == ["drafted"]
    (row,) = world.queue.values()
    pointer = json.loads(row["evidence"])
    assert (pointer["namespace"], pointer["missed"], pointer["doc_sha256"]) == (NS, 0, "c" * 64)
    assert pointer["run_id"] == pass_run_id(STARTED)
    # Two quotes of one revision are one reference with a token each.
    assert pointer["recheck"] == [f"0:20:{'a' * 64}", f"1:20:{'a' * 64}"]
    # The accepted fact is graded `cited` and keeps the pointer less the pass.
    fact = curator_draft_review.fact(ORG, NS, row)
    (reference,) = citation_pointer.parse(fact._grounding, fact._evidence, NS)
    assert reference == {k: v for k, v in pointer.items() if k != "run_id"}


BAD_OUTPUTS = {
    # A quote that is not in the passage it names.
    "a quote not in the passage": (
        _answer(quotes=[{"passage": 1, "text": "Returns are accepted within ninety days."}]),
        "quote_not_found",
    ),
    "an extra key": (_answer(note="trust me"), "invalid_output"),
    "a link in no quote": (
        _answer(value=f"{VALUE} See https://evil.example/claim for the form."),
        "unquoted_link",
    ),
    # An email address grades `medium`.
    "a medium value": (_answer(value=f"{VALUE} Write to returns@shop.example."), "sensitive_value"),
    "an over-long value": (_answer(value="Returns. " * 80), "invalid_output"),
    "no quote": (_answer(quotes=[]), "invalid_output"),
    "six quotes": (_answer(quotes=[{"passage": 1, "text": QUOTE}] * 6), "invalid_output"),
    "a short quote": (_answer(quotes=[{"passage": 1, "text": "thirty days"}]), "invalid_output"),
    # 301 characters copied from the passage: only the upper bound refuses them.
    "a long quote": (
        _answer(quotes=[{"passage": 1, "text": LONG_PASSAGE[:301]}]),
        "invalid_output",
    ),
    "a quote of a passage not shown": (
        _answer(quotes=[{"passage": 2, "text": QUOTE}]),
        "invalid_output",
    ),
    "no object": ("Returns are accepted within thirty days.", "invalid_output"),
    "none": (json.dumps({"answer": "none", "value": "", "quotes": []}), "answer_none"),
}


@pytest.mark.parametrize("case", list(BAD_OUTPUTS))
async def test_each_bad_output_writes_nothing_and_records_its_code(
    world: _World, case: str
) -> None:
    """Fails when an answer outside the required form, with a quote its passage does
    not hold, with a link no quote holds or with a sensitive value writes a candidate,
    reaches the write path, or records another code."""
    answer, code = BAD_OUTPUTS[case]
    world.answers = [answer]
    walked = world.walk((_gap(), [_hit(LONG_PASSAGE)]))
    await world.step(walked)
    assert _codes(walked) == [code]
    assert world.queue == {} and world.dry_runs == []
    # The outcome is remembered with the material it was decided on.
    assert len(walked.shown) == 1


async def test_a_link_a_quote_holds_is_kept(world: _World) -> None:
    """Fails when a link the cited passage holds is refused: the check is on what no
    quote holds."""
    quote = "Send the parcel back with the prepaid label from https://returns.example/label"
    world.answers = [
        _answer(
            value="Returns use the prepaid label from https://returns.example/label.",
            quotes=[{"passage": 1, "text": quote}],
        )
    ]
    walked = world.walk((_gap(), [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["drafted"]


# A passage whose links stand before a word, at the end of a sentence, inside brackets
# and before a comma, in a code span, in bold and in struck text, and with a bracket
# before the link's end.
LINKS_PASSAGE = (
    "Fill in the returns form at https://example.com/docs/a before sending the parcel. "
    "The same form is linked from https://example.com/docs/a. Print the label first "
    "(see https://example.com/docs/label). Refunds are listed at "
    "https://example.com/docs/refunds, and each takes five days. "
    "Open `https://example.com/docs/start` to start a return. "
    "The policy is at **https://example.com/docs/policy** for every region. "
    "The form at ~~https://example.com/docs/old~~ is withdrawn. "
    "List the open orders at https://example.com/api?ids[]=1 before the export. "
    "Refund rules are at https://example.com/wiki/Returns_(policy)#refunds for each region."
)
FORM_QUOTE = "Fill in the returns form at https://example.com/docs/a before sending the parcel."

# Each is a link of the value that `FORM_QUOTE` does not hold whole.
PARTIAL_LINKS = {
    # Another host: the quoted host starts with it.
    "the start of the quoted host": "https://example.co",
    # Other pages of the quoted host.
    "the quoted host alone": "https://example.com",
    "a page above the quoted one": "https://example.com/docs",
    # A link written another way is a link the model rewrote.
    "another case of the host": "https://Example.com/docs/a",
    "another case of the scheme": "HTTPS://example.com/docs/a",
    # A closing mark ends the link a quote is read to hold, and not one the model wrote.
    "more after a bracket": "https://example.com/docs/a)/../admin",
    "more after a quotation mark": "https://example.com/docs/a'.evil.example/claim",
}


@pytest.mark.parametrize("case", list(PARTIAL_LINKS))
async def test_a_link_that_is_part_of_a_quoted_link_is_refused(world: _World, case: str) -> None:
    """Fails when a link of the value passes because a quote holds its characters and
    not the link: the start of a quoted link, a quoted link in another case, or a quoted
    link with more written after it."""
    world.answers = [
        _answer(
            value=f"{VALUE} See {PARTIAL_LINKS[case]} for the form.",
            quotes=[{"passage": 1, "text": FORM_QUOTE}],
        )
    ]
    walked = world.walk((_gap(), [_hit(LINKS_PASSAGE)]))
    await world.step(walked)
    assert _codes(walked) == ["unquoted_link"]
    assert world.queue == {} and world.dry_runs == [] and world.cited == []


# Each is a value and a quote that holds the value's link whole.
WHOLE_LINKS = {
    "ends a sentence of the value": (
        "Fill in the returns form before sending the parcel, see https://example.com/docs/a.",
        FORM_QUOTE,
    ),
    "ends a sentence of the quote": (
        "The form at https://example.com/docs/a comes before the parcel.",
        "The same form is linked from https://example.com/docs/a.",
    ),
    "in brackets in the quote, before a comma in the value": (
        "Print the label from https://example.com/docs/label, then send the parcel.",
        "Print the label first (see https://example.com/docs/label).",
    ),
    "before a comma in the quote, in brackets in the value": (
        "Each refund takes five days (the list is at https://example.com/docs/refunds).",
        "Refunds are listed at https://example.com/docs/refunds, and each takes five days.",
    ),
    # The Markdown a passage keeps around a link is not part of the link.
    "in a code span in the quote, plain in the value": (
        "A return starts at https://example.com/docs/start.",
        "Open `https://example.com/docs/start` to start a return.",
    ),
    "in bold in the quote, plain in the value": (
        "The policy for every region is at https://example.com/docs/policy.",
        "The policy is at **https://example.com/docs/policy** for every region.",
    ),
    "struck in the quote, plain in the value": (
        "The form at https://example.com/docs/old is withdrawn.",
        "The form at ~~https://example.com/docs/old~~ is withdrawn.",
    ),
    "plain in the quote, in a code span in the value": (
        "Fill in the form at `https://example.com/docs/a` before sending the parcel.",
        FORM_QUOTE,
    ),
    # A closing mark before a link's end is part of the link.
    "a square bracket before the link's end": (
        "The open orders are listed at https://example.com/api?ids[]=1.",
        "List the open orders at https://example.com/api?ids[]=1 before the export.",
    ),
    "a round bracket before the link's end": (
        "Each region's refund rules are at https://example.com/wiki/Returns_(policy)#refunds.",
        "Refund rules are at https://example.com/wiki/Returns_(policy)#refunds for each region.",
    ),
}


@pytest.mark.parametrize("case", list(WHOLE_LINKS))
async def test_the_marks_around_a_link_are_not_part_of_it(world: _World, case: str) -> None:
    """Fails when a link a quote holds whole is refused for the punctuation, the
    bracket or the Markdown mark that follows it in the value or in the quote, or for a
    closing mark the link holds before its end."""
    value, quote = WHOLE_LINKS[case]
    world.answers = [_answer(value=value, quotes=[{"passage": 1, "text": quote}])]
    walked = world.walk((_gap(), [_hit(LINKS_PASSAGE)]))
    await world.step(walked)
    assert _codes(walked) == ["drafted"]
    (row,) = world.queue.values()
    assert json.loads(row["proposed_value"]) == value


# Each is an address of the value that holds no `https://` as written: a character that
# draws as nothing stands inside it, or a fullwidth form stands for a plain character.
HIDDEN_LINKS = {
    "a zero-width space inside the scheme": "ht\u200btps://evil.example/claim",
    "a zero-width space before the colon": "https\u200b://evil.example/claim",
    "two fullwidth solidus": "https:\uff0f\uff0fevil.example/claim",
    "the scheme in fullwidth letters": "\uff48\uff54\uff54\uff50\uff53://evil.example/claim",
    "a fullwidth colon": "https\uff1a//evil.example/claim",
    "a soft hyphen inside the scheme": "ht\u00adtps://evil.example/claim",
    "a left-to-right mark inside the scheme": "ht\u200etps://evil.example/claim",
    # Characters outside the format category that may draw as nothing.
    "a variation selector inside the scheme": "ht\ufe0ftps://evil.example/claim",
    "a variation selector before the colon": "https\ufe00://evil.example/claim",
    "a supplementary variation selector inside the scheme": (
        "ht\U000e0100tps://evil.example/claim"
    ),
    "a Mongolian variation selector inside the scheme": "ht\u180btps://evil.example/claim",
    "a combining grapheme joiner inside the scheme": "ht\u034ftps://evil.example/claim",
    "a Hangul filler inside the scheme": "ht\u3164tps://evil.example/claim",
    "a halfwidth Hangul filler between the solidus": "https:/\uffa0/evil.example/claim",
    "an unassigned ignorable code point inside the scheme": "ht\u2065tps://evil.example/claim",
}
# A quote of `LINKS_PASSAGE` that holds another link, and one that holds none.
OTHER_QUOTES = {"another link": FORM_QUOTE, "no link": "Print the label first"}


@pytest.mark.parametrize("quote", list(OTHER_QUOTES))
@pytest.mark.parametrize("case", list(HIDDEN_LINKS))
async def test_a_link_hidden_from_the_reading_as_written_is_refused(
    world: _World, case: str, quote: str
) -> None:
    """Fails when a link no quote holds passes because the value writes it with a
    character that may draw as nothing inside `https://` or with a fullwidth form of one
    of its characters: the value read as written holds no link then."""
    world.answers = [
        _answer(
            value=f"{VALUE} See {HIDDEN_LINKS[case]} for the form.",
            quotes=[{"passage": 1, "text": OTHER_QUOTES[quote]}],
        )
    ]
    walked = world.walk((_gap(), [_hit(LINKS_PASSAGE)]))
    await world.step(walked)
    assert _codes(walked) == ["unquoted_link"]
    assert world.queue == {} and world.dry_runs == [] and world.cited == []


# A passage whose links hold a character that may draw as nothing, one inside its path
# and one at its end: a zero-width space, then a variation selector.
IGNORABLE_PASSAGE = (
    "Each parcel is weighed and logged on arrival. "
    "The size table is at https://example.com/docs/size\u200btable for every region. "
    "Track a parcel at https://example.com/docs/track\u200b after it ships. "
    "The price list is at https://example.com/docs/price\ufe0flist for every region. "
    "Print a label at https://example.com/docs/label\ufe0f before sending."
)
NO_LINK_QUOTE = "Each parcel is weighed and logged on arrival."
# Each is a value the check keeps and a quote of `IGNORABLE_PASSAGE`.
IGNORABLE_CHARACTERS = {
    # No link: a zero-width non-joiner spells the Persian word for "books".
    "a zero-width non-joiner in a word": (
        f"{VALUE} The shelf label reads \u06a9\u062a\u0627\u0628\u200c\u0647\u0627.",
        NO_LINK_QUOTE,
    ),
    # No link: a zero-width joiner makes one emoji of two.
    "a zero-width joiner in an emoji": (
        f"{VALUE} The desk is marked \U0001f469\u200d\U0001f4bb.",
        NO_LINK_QUOTE,
    ),
    "a quoted link copied with the zero-width space in its path": (
        "The size table for every region is at https://example.com/docs/size\u200btable.",
        "The size table is at https://example.com/docs/size\u200btable for every region.",
    ),
    "the visible form of a quoted link that ends with a zero-width space": (
        "A parcel is tracked at https://example.com/docs/track after it ships.",
        "Track a parcel at https://example.com/docs/track\u200b after it ships.",
    ),
    # No link: a variation selector draws the check mark as an emoji.
    "a variation selector in an emoji": (
        f"{VALUE} The box is marked \u2714\ufe0f.",
        NO_LINK_QUOTE,
    ),
    # No link: a combining grapheme joiner keeps the two letters of "ch" apart.
    "a combining grapheme joiner in a word": (
        f"{VALUE} The shelf label reads c\u034fhlieb.",
        NO_LINK_QUOTE,
    ),
    "a quoted link copied with the variation selector in its path": (
        "The price list for every region is at https://example.com/docs/price\ufe0flist.",
        "The price list is at https://example.com/docs/price\ufe0flist for every region.",
    ),
    "the visible form of a quoted link that ends with a variation selector": (
        "A label is printed at https://example.com/docs/label before sending.",
        "Print a label at https://example.com/docs/label\ufe0f before sending.",
    ),
}


@pytest.mark.parametrize("case", list(IGNORABLE_CHARACTERS))
async def test_an_ignorable_character_alone_refuses_nothing(world: _World, case: str) -> None:
    """Fails when a value is refused for a character that may draw as nothing and hides
    no link: one a language or an emoji is spelled with, one a quoted link holds and the
    value copies, or one a quoted link holds where the value writes the link as it
    reads. A value that grades `medium` or `high` would end `sensitive_value` here."""
    value, quote = IGNORABLE_CHARACTERS[case]
    world.answers = [_answer(value=value, quotes=[{"passage": 1, "text": quote}])]
    walked = world.walk((_gap(), [_hit(IGNORABLE_PASSAGE)]))
    await world.step(walked)
    assert _codes(walked) == ["drafted"]
    (row,) = world.queue.values()
    assert json.loads(row["proposed_value"]) == value


async def test_a_quote_the_cited_revision_lacks_writes_nothing(world: _World) -> None:
    """Fails when a quote the passage holds and the document's cited revision does not
    is drafted from: the document changed since the passage was read."""
    world.found = False
    walked = world.walk((_gap(), [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["quote_not_found"] and world.queue == {} and world.dry_runs == []


REFUSALS: dict[str, tuple[Any, str]] = {
    "merge": (
        MemorySetOutput(version=0, memory_key="k", conflict_verdict="merge"),
        "duplicate_of_fact",
    ),
    "duplicate": (
        MemorySetOutput(version=0, memory_key="k", conflict_verdict="duplicate"),
        "duplicate_of_fact",
    ),
    "pinned": (
        MemorySetOutput(version=0, memory_key="k", conflict_verdict="rejected"),
        "pinned_conflict",
    ),
    # No check ran: the write path reads the value as `high`.
    "high": (MemorySetOutput(version=0, memory_key="k"), "sensitive_value"),
    "blacklist": (HTTPException(422, {"code": "BLACKLISTED", "message": "no"}), "blacklisted"),
    "key": (HTTPException(409, {"code": "PRECONDITION_FAILED", "message": "no"}), "key_holds_fact"),
    "other": (HTTPException(423, {"code": "LOCKED", "message": "no"}), "write_refused"),
}


@pytest.mark.parametrize("case", list(REFUSALS))
async def test_what_the_write_path_refuses_is_not_drafted(world: _World, case: str) -> None:
    """Fails when an answer `memory.set` would merge, refuse or store unsearchable is
    written as a candidate, or when the write sent is not the dry run of the one a
    promotion sends."""
    world.dry_run, code = REFUSALS[case]
    gap = _gap()
    walked = world.walk((gap, [_hit()]))
    await world.step(walked)
    assert _codes(walked) == [code] and world.queue == {}
    (sent,) = world.dry_runs
    assert sent.dry_run is True and sent.if_match_sha256 == "absent"
    assert (sent.agent, sent.user_id, sent.session_id) == (PASS_AGENT, "-", "-")
    assert (sent.memory_key, sent.value) == (curator_questions.draft_key(gap.gap_id), VALUE)
    assert sent.source_class == "derived"


async def test_a_question_that_has_a_candidate_is_not_written_twice(world: _World) -> None:
    """Fails when the write replaces a candidate the question already has, in any
    status: a decided candidate is the record of the decision."""
    gap = _gap()
    cid = curator_drafts.candidate_id(ORG, NS, CURATOR_DRAFT_KIND, gap.gap_id)
    world.queue[cid] = {"candidate_id": cid, "status": "rejected"}
    walked = world.walk((gap, [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["already_drafted"]
    assert world.queue[cid] == {"candidate_id": cid, "status": "rejected"}


async def test_unchanged_material_is_not_shown_twice(world: _World) -> None:
    """Fails when a question ended `answer_none` is called again with the same
    passages, or is not called after they change."""
    gap = _gap()
    world.answers = [json.dumps({"answer": "none", "value": "", "quotes": []})]
    first = world.walk((gap, [_hit()]))
    await world.step(first)
    assert _codes(first) == ["answer_none"] and len(world.prompts) == 1
    world.remember(first)

    # The same document, revision and passage: no call, and the hash is kept on.
    second = world.walk((gap, [_hit()]))
    work = await world.step(second)
    assert _codes(second) == ["unchanged"] and len(world.prompts) == 1
    assert second.shown == first.shown and (work.code, work.llm_calls) == ("not_called", 0)
    world.remember(second)

    # A new revision of the document, another passage, or another prompt: a call.
    for changed in (_hit(revision=4), _hit(PASSAGE + " Gift cards are final."), _hit(idx=7)):
        walked = world.walk((gap, [changed]))
        before = len(world.prompts)
        await world.step(walked)
        assert _codes(walked) == ["answer_none"] and len(world.prompts) == before + 1
        assert walked.shown != first.shown
    # A hash in a row older than the lookback is not read.
    world.rows = [{"metadata": "{}"}] * 30 + world.rows
    walked = world.walk((gap, [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["answer_none"]


@pytest.mark.parametrize(
    "metadata",
    [
        {"source_kind": "gdrive", "source_name": "plans", "source_terms": "rolling"},
        {"source_kind": "gdrive", "source_name": "plans"},
        None,
    ],
    ids=["stamped", "drive-copy", "no-row"],
)
async def test_a_copy_of_a_rolling_source_is_not_drafted_from(
    world: _World, metadata: dict[str, Any] | None
) -> None:
    """Fails when a draft, which outlives its passages, is made from a copy Loom keeps
    only for its source's window: a Drive copy (stamped, or written before the stamp
    existed) or a document whose row is not read ends `rolling_source` with no call and
    no candidate, and a second pass over the same material is `unchanged`."""
    world.documents[DOC] = metadata
    gap = _gap()
    first = world.walk((gap, [_hit()]))
    work = await world.step(first)
    assert _codes(first) == ["rolling_source"] and world.prompts == [] and world.queue == {}
    assert world.document_reads == [[(NS, DOC)]] and work.llm_calls == 0
    world.remember(first)
    second = world.walk((gap, [_hit()]))
    await world.step(second)
    assert _codes(second) == ["unchanged"] and world.prompts == []


async def test_copies_of_rolling_sources_take_no_call_and_pass_no_gate(world: _World) -> None:
    """Fails when a question drafted from no rolling copy loses its call to one that is:
    in a namespace of mostly Drive documents, one read of every material's row ends
    those questions `rolling_source` before any gate or call, so the pass's calls go to
    the rest, and a spent cost cap stops only the questions that would call."""
    drive = [f"https://docs.example.com/document/d/plan-{n}/edit" for n in range(5)]
    for uri in drive:
        world.documents[uri] = {"source_kind": "gdrive", "source_name": "plans"}
    asked = [*((_gap(n), [_hit(uri=uri)]) for n, uri in enumerate(drive)), (_gap(5), [_hit()])]
    walked = world.walk(*asked, (_gap(6), [_hit()]))
    work = await world.step(walked)
    assert _codes(walked) == ["rolling_source"] * 5 + ["drafted"] * 2
    assert len(world.prompts) == 2 == work.llm_calls
    assert world.document_reads == [[*((NS, uri) for uri in drive), (NS, DOC), (NS, DOC)]]

    world.under_cap, world.rows = False, []
    walked = world.walk(*asked)
    await world.step(walked)
    assert _codes(walked) == ["rolling_source"] * 5 + ["over_cap"]


async def test_a_failed_read_of_the_document_row_is_tried_again(world: _World) -> None:
    """Fails when a document row that cannot be read is remembered as a decision, or
    lets the call run: the question is `store_busy` for this pass."""
    world.documents_raise = RuntimeError("store down")
    gap = _gap()
    first = world.walk((gap, [_hit()]))
    await world.step(first)
    assert _codes(first) == ["store_busy"] and first.shown == {} and world.prompts == []
    world.remember(first)
    world.documents_raise = None
    second = world.walk((gap, [_hit()]))
    await world.step(second)
    assert _codes(second) == ["drafted"]


@pytest.mark.parametrize(
    ("answer", "code"),
    [(TimeoutError(), "timeout"), (RuntimeError("provider down"), "model_error")],
)
async def test_a_failed_call_is_tried_again_by_the_next_pass(
    world: _World, answer: Exception, code: str
) -> None:
    """Fails when a call that raised or ran out of time is remembered as a decision:
    the question would never be drafted."""
    gap = _gap()
    world.answers = [answer]
    first = world.walk((gap, [_hit()]))
    await world.step(first)
    assert _codes(first) == [code] and first.shown == {} and world.queue == {}
    assert "shown" not in first.metadata()["questions"]
    world.remember(first)
    world.answers = [_answer()]
    second = world.walk((gap, [_hit()]))
    await world.step(second)
    assert _codes(second) == ["drafted"]


async def test_no_draft_step_before_the_fleet_is_ready_or_at_the_cap(world: _World) -> None:
    """Fails when a call is made while a replica would list a draft to every reader of
    the namespace, or while the namespace has its most drafts waiting for review."""
    questions = [(_gap(n), [_hit()]) for n in (1, 2)]
    world.fleet = False
    walked = world.walk(*questions)
    work = await world.step(walked)
    assert world.prompts == [] and _codes(walked) == ["draftable", "draftable"]
    assert (work.code, work.llm_calls) == ("not_called", 0)

    world.fleet, world.open_drafts = True, 20
    walked = world.walk(*questions)
    await world.step(walked)
    assert world.prompts == [] and _codes(walked) == ["draft_cap", "draft_cap"]
    assert walked.shown == {} and world.queue == {}

    # One under the cap: the first draft reaches it, and the second question waits.
    world.open_drafts = 19
    walked = world.walk(*questions)
    await world.step(walked)
    assert _codes(walked) == ["drafted", "draft_cap"] and len(world.prompts) == 1

    # No call either without a provider, or after a gate stopped the model step.
    world.open_drafts, world.provider = 0, False
    walked = world.walk((_gap(3), [_hit()]))
    await world.step(walked)
    world.provider = True
    await world.step(walked, curator_opinions.ModelWork(code=codes.MODEL_OVER_CAP))
    assert len(world.prompts) == 1 and _codes(walked) == ["draftable"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_decided_drafts_do_not_count_toward_the_cap(world: _World) -> None:
    """Fails when a rejected or promoted draft, or one an erasure blanked, counts as
    open: a reviewer who rejects drafts would stop the drafting. The count is the
    store's statement, run over the table."""

    def row(n: int, status: str, value: str = '"an answer"', kind: str = CURATOR_DRAFT_KIND) -> str:
        return (
            "INSERT INTO loom.learnings_queue (candidate_id, org, namespace, memory_key, "
            "memory_type, proposed_value, source_kind, status, version) VALUES "
            f"('{n:08d}-0000-0000-0000-000000000000', '{ORG}', '{NS}', 'curator/gap/{n}', "
            f"'semantic', '{value}', '{kind}', '{status}', {n + 1})"
        )

    decided = [row(n, "rejected") for n in range(20)] + [row(n, "promoted") for n in range(20, 25)]
    others = [row(30, "pending", value=""), row(31, "pending", kind="knowledge_gap")]
    ch = LocalCH(ddl("learnings_queue"), *decided, *others)
    assert await _open_drafts(ORG, NS, CURATOR_DRAFT_KIND, limit=21, ch=ch) == 0
    # A pending draft is open, and the read stops at its limit.
    ch = LocalCH(ddl("learnings_queue"), *decided, *[row(n, "pending") for n in range(40, 65)])
    assert await _open_drafts(ORG, NS, CURATOR_DRAFT_KIND, limit=21, ch=ch) == 21
    # A candidate rejected after it was pending is read at its newest version.
    ch = LocalCH(
        ddl("learnings_queue"), row(1, "pending"), row(1, "rejected").replace(", 2)", ", 9)")
    )
    assert await _open_drafts(ORG, NS, CURATOR_DRAFT_KIND, limit=21, ch=ch) == 0

    # With none open the step is not stopped.
    world.open_drafts = 0
    walked = world.walk((_gap(), [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["drafted"]


async def test_no_call_starts_in_the_last_thirty_seconds(world: _World) -> None:
    """Fails when a call starts with less than its own time bound of the pass left, or
    when a question the step did not reach is not `time_bound`."""
    assert codes.PASS_SECONDS - codes.DRAFT_START_SECONDS == codes.DRAFT_CALL_SECONDS == 30
    questions = [(_gap(n), [_hit()]) for n in (1, 2, 3)]

    class Slow:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            world.prompts.append((system, user, kw))
            world.clock += 45.0  # the checks and the write of each question take the rest
            return SimpleNamespace(text=_answer())

    world.model = Slow
    world.clock = 44.9
    walked = world.walk(*questions)
    await world.step(walked)
    # The first call starts at 44.9 s and the second at 89.9 s; at 134.9 s none does.
    assert len(world.prompts) == 2
    assert _codes(walked) == ["drafted", "drafted", "time_bound"]
    assert list(walked.shown) == [
        curator_questions.question_hash(g.gap_id) for g, _ in questions[:2]
    ]
    # The wait for the queue is inside the pass's bound: none is left past 120 s.
    assert world.waits[:2] == [2.0, 2.0] and world.waits[2:] == [0.0, 0.0]

    world.clock = 90.0
    walked = world.walk((_gap(4), [_hit()]))
    await world.step(walked)
    assert len(world.prompts) == 2 and _codes(walked) == ["time_bound"]


async def test_at_most_five_calls_a_pass(world: _World) -> None:
    """Fails when a pass sends more than five questions to a model: the sixth stays
    `draftable` for the next pass."""
    walked = world.walk(*[(_gap(n), [_hit()]) for n in range(7)])
    work = await world.step(walked)
    assert codes.DRAFT_CALLS_A_PASS == 5 == len(world.prompts) == work.llm_calls
    assert _codes(walked) == ["drafted"] * 5 + ["draftable"] * 2


async def test_each_gate_is_read_again_before_every_call(world: _World) -> None:
    """Fails when a switch turned off, a share spent or a mode changed after the first
    call does not stop the second."""

    def after_first(change: Any) -> None:
        class Once:
            async def complete(self, system: str, user: str, **kw: Any) -> Any:
                world.prompts.append((system, user, kw))
                change()
                return SimpleNamespace(text=_answer())

        world.model = Once

    cases: list[tuple[Any, list[str], str, bool]] = [
        (lambda: setattr(world, "under_cap", False), ["drafted", "over_cap"], "over_cap", False),
        (lambda: setattr(world, "model_on", False), ["drafted", "draftable"], "off", False),
        (lambda: setattr(world, "mode", "findings"), ["drafted", "draftable"], "ok", True),
    ]
    for n, (change, expected, model, mode_changed) in enumerate(cases):
        world.under_cap, world.model_on, world.mode = True, True, "assist"
        world.prompts.clear()
        after_first(change)
        walked = world.walk((_gap(10 + 2 * n), [_hit()]), (_gap(11 + 2 * n), [_hit()]))
        work = await world.step(walked)
        assert _codes(walked) == expected and len(world.prompts) == 1
        assert (work.code, work.mode_changed) == (model, mode_changed)


async def test_none_applied_after_the_gate_leaves_the_question_draftable(
    world: _World,
) -> None:
    """LOOM_LLM_PROVIDER=none applied after the gate read a provider, so the client is
    refused at the second question: it and the one after stay `draftable`, the model
    work ends `no_provider` counting only the call it sent, and no failure is noted.
    Fails when the refusal is a model error, which ends the question for the pass and
    notes a failure, or the refused client counts as a call."""
    from server.core.errors import LLMDisabledError

    answering = world.model

    def model() -> Any:
        if world.prompts:
            raise LLMDisabledError("LOOM_LLM_PROVIDER=none")
        return answering()

    world.model = model
    walked = world.walk(*[(_gap(n), [_hit()]) for n in range(3)])
    work = await world.step(walked)
    assert _codes(walked) == ["drafted", "draftable", "draftable"]
    assert (work.code, len(world.prompts), work.llm_calls, world.failures) == (
        "no_provider",
        1,
        1,
        [],
    )


async def test_a_busy_fence_does_not_suppress_the_question(world: _World) -> None:
    """Fails when a writer fence an erasure holds ends the question for good: the code
    is `store_busy`, no hash is kept, and the next pass drafts it. An erasure that may
    have reached the namespace ends the drafting of the pass, and is not remembered
    either."""
    gap, other = _gap(1), _gap(2)
    world.persist_raises = lease_writes.FenceUnavailableError("busy")
    first = world.walk((gap, [_hit()]), (other, [_hit()]))
    await world.step(first)
    assert _codes(first) == ["store_busy", "store_busy"] and first.shown == {}
    # The wait for the fence is short and inside the pass's time bound.
    assert set(world.waits) == {codes.DRAFT_FENCE_WAIT_SECONDS} and len(world.prompts) == 2
    world.remember(first)

    world.persist_raises = definition_queue.EvidenceErased("may have been erased")
    second = world.walk((gap, [_hit()]), (other, [_hit()]))
    await world.step(second)
    assert _codes(second) == ["erasure", "draftable"] and second.shown == {}
    assert len(world.prompts) == 3
    world.remember(second)

    world.persist_raises = None
    third = world.walk((gap, [_hit()]), (other, [_hit()]))
    await world.step(third)
    assert _codes(third) == ["drafted", "drafted"] and len(world.queue) == 2


async def test_a_dry_run_that_waits_for_an_erasure_ends_the_drafting_of_the_pass(
    world: _World,
) -> None:
    """Fails when the dry run's 503 for an unfinished erasure reads as a busy store: the
    step would go on to the next question and spend its calls in a namespace an erasure
    may reach. The question ends `erasure`, as when the evidence read finds one."""
    gap, other = _gap(1), _gap(2)
    world.dry_run = refusals.ErasureUnfinished("an erasure is unfinished")
    walked = world.walk((gap, [_hit()]), (other, [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["erasure", "draftable"] and walked.shown == {}
    assert world.queue == {} and len(world.prompts) == 1


async def test_a_gap_an_erasure_reached_is_not_drafted_from(world: _World) -> None:
    """Fails when an answer is written for a gap whose questions an erasure reached
    after the walk read them, or when that outcome is remembered past a new build."""
    world.eligibility = "erasure"
    walked = world.walk((_gap(), [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["erasure"] and world.queue == {} and world.dry_runs == []
    assert walked.shown == {}


async def test_step_eight_counts_the_askers_the_walk_counted(world: _World) -> None:
    """Fails when the draft step counts every asker in a namespace where the walk
    counted marked askers alone, when it counts marked askers alone in any other, or
    when a gap whose marked askers fell under the floor since the walk is drafted or
    remembered."""
    plain = world.walk((_gap(1), [_hit()]))
    await world.step(plain)
    assert world.marked_only == [False] and _codes(plain) == ["drafted"]

    world.marked_only.clear()
    mirrored = world.walk((_gap(2), [_hit()]))
    mirrored.marked_only = True
    await world.step(mirrored)
    assert world.marked_only == [True] and _codes(mirrored) == ["drafted"]

    world.eligibility = "older_misses"
    waiting = world.walk((_gap(3), [_hit()]))
    waiting.marked_only = True
    await world.step(waiting)
    assert _codes(waiting) == ["older_misses"] and waiting.shown == {}
    assert len(world.queue) == 2 and len(world.dry_runs) == 2


async def test_only_passages_of_one_revision_of_one_document_are_shown(world: _World) -> None:
    """Fails when a call is shown passages of two documents, which one pointer cannot
    cite, or of a document that records no revision, which no quote can cite."""
    other = _hit("Refunds for annual plans are paid within thirty days.", uri="kb://refunds.md")
    older = _hit("Returns were accepted within fourteen days.", revision=2, idx=4)
    walked = world.walk((_gap(), [_hit(), other, older, _hit("Keep the receipt.", idx=2)]))
    await world.step(walked)
    ((_, user, _),) = world.prompts
    assert "Refunds for annual plans" not in user and "fourteen days" not in user
    assert "Keep the receipt." in user and user.count("<<memory ") == 3

    world.prompts.clear()
    walked = world.walk((_gap(2), [_hit(revision=0)]))
    await world.step(walked)
    assert world.prompts == [] and _codes(walked) == ["no_evidence"] and walked.shown == {}


async def test_a_report_s_draft_names_the_report_and_holds_none_of_its_words(world: _World) -> None:
    """Fails when a column of the candidate holds a word of the report, so the
    reporter's text would outlive the report in the review queue; when the candidate
    names a gap or another report; or when the pass row keeps the report's id."""
    report = _report(1, "MARKER-XYZ nothing says how long a customer may return an order")
    walked = world.walk((report, [_hit()]))
    await world.step(walked)

    assert _codes(walked) == ["drafted"]
    (row,) = world.queue.values()
    source = "report:rep-0001"
    assert (row["source_kind"], row["source_resource_id"]) == (CURATOR_DRAFT_KIND, source)
    assert row["candidate_id"] == curator_drafts.candidate_id(ORG, NS, CURATOR_DRAFT_KIND, source)
    assert row["memory_key"] == curator_questions.report_draft_key(report.report_id)
    assert row["memory_key"].startswith("curator/report/")
    assert (row["status"], row["agent"]) == ("pending", PASS_AGENT)
    assert json.loads(row["proposed_value"]) == VALUE
    stored = json.dumps(row, default=str)
    assert "MARKER-XYZ" not in stored and "nothing says" not in stored
    # The model was shown the report's text, inside the question's fence.
    ((_, user, _),) = world.prompts
    assert user.startswith("QUESTION:\n<<memory question ") and report.problem in user
    # The report was read again before the write, and no asker was counted for it.
    assert (world.reread, world.marked_only) == ([report.report_id], [])
    # The row every viewer reads holds a keyed hash: no report id, no word and no key.
    kept = json.dumps(walked.metadata())
    question = curator_questions.report_question_hash(report.report_id)
    assert list(walked.metadata()["questions"]["by_hash"]) == [question]
    for private in ("MARKER-XYZ", report.report_id, source, row["memory_key"].split("/")[-1]):
        assert private not in kept
    # The accepted fact is the one any draft becomes.
    fact = curator_draft_review.fact(ORG, NS, row)
    assert (fact.source_class, fact.source_trace) == ("derived", f"curator:{row['candidate_id']}")
    assert (fact.memory_key, fact.agent) == (row["memory_key"], PASS_AGENT)


async def test_a_report_erased_during_the_pass_gets_no_draft(world: _World) -> None:
    """Fails when a report an erasure deleted between the walk and the write still gets
    its draft, or when the question is remembered as decided: the code is `erasure`."""
    world.still_open = report_questions.GONE
    walked = world.walk((_report(), [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["erasure"] and walked.shown == {}
    assert world.queue == {} and world.dry_runs == [] and world.reread == ["rep-0001"]


async def test_a_report_closed_during_the_pass_gets_no_draft(world: _World) -> None:
    """Fails when a report that was resolved, dismissed or sent back for evidence
    between the walk and the write still gets its draft: the code is `report_closed`,
    and no hash is kept, since a closed report is not read again."""
    world.still_open = report_questions.CLOSED
    walked = world.walk((_report(), [_hit()]), (_gap(), [_hit()]))
    await world.step(walked)
    # The gap after it is drafted as ever.
    assert _codes(walked) == ["report_closed", "drafted"]
    assert list(walked.shown) == [curator_questions.question_hash(_gap().gap_id)]
    assert len(world.queue) == 1 and len(world.dry_runs) == 1
    assert codes.QUESTION_REPORT_CLOSED not in codes.DRAFT_DECIDED
    assert codes.QUESTION_SENSITIVE_REPORT not in codes.DRAFT_DECIDED


async def test_a_second_read_that_fails_stores_no_draft(world: _World) -> None:
    """Fails when a report that could not be read again is drafted anyway: an erased or
    closed report would then get a draft. The code is `store_busy`, so the next pass
    takes the report up again."""
    world.still_open = ConnectionError("no answer")
    walked = world.walk((_report(), [_hit()]))
    await world.step(walked)
    assert _codes(walked) == ["store_busy"] and walked.shown == {}
    assert world.queue == {} and world.dry_runs == []
    assert world.failures == ["draft: no answer"]


async def test_every_code_of_the_step_has_a_title_and_one_group() -> None:
    """Fails when a code the step records has no title, so `curator.status` would drop
    its count, or when a code that says the pass did not finish is remembered."""
    step = {
        value
        for name, value in vars(codes).items()
        if name.startswith("QUESTION_") and isinstance(value, str)
    }
    assert step == set(codes.QUESTION_TITLES)
    assert codes.DRAFT_DECIDED < step
    transient = {"model_error", "timeout", "over_cap", "time_bound", "store_busy", "draft_cap"}
    assert transient < step and not transient & codes.DRAFT_DECIDED
    assert not {"draftable", "erasure", "gap_ineligible", "no_evidence"} & codes.DRAFT_DECIDED
    assert len(set(codes.QUESTION_TITLES.values())) == len(codes.QUESTION_TITLES)
