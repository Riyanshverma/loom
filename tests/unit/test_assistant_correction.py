"""An answer whose citations or names fail their check gets one correction turn: the text
so far is voided on the stream, the model is told each failed item and why, and the
answer it writes again is the one checked and kept. A second failure is marked, or with
`require_quotes` refuses the answer; `citation_retry: false` and an answer with no room
for the turn skip it, and a correction turn that cannot finish ends on the first text.
The answer's ledger row counts its correction turn and its quote checks. The chat route
and `assistant.ask` both take the two options; the route runs the turn only when asked."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.api.models import NO_OPTIONS, AskOptions, AssistantAskInput
from server.assistant.app import (
    agent,
    answer_judge,
    answer_record,
    ask,
    ledger_facts,
    routes,
    runtime,
    tools,
)
from server.assistant.app.charts import CHART_TOOL
from server.assistant.domain import corrections
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.corrections import REASON_TEXT
from server.assistant.domain.instructions import QUOTES_REQUIRED
from server.core import request_work
from server.llm import agent as models
from server.memory.domain.prompt_fence import fenced_line
from server.observability import metrics
from server.observability.event_args import request_work_columns
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport.arg_check import ignored_block
from tests.unit._assistant_script import (
    NAMESPACE,
    ORG,
    ScriptedModel,
    ToolAnswer,
    Turn,
    run_answer,
    unlabelled,
)
from tests.unit.clock_fake import ManualClock
from tests.unit.test_assistant_authorization import HEADERS, NS, QUESTION, ROUTE
from tests.unit.test_assistant_authorization import auth_off as auth_off  # the fixture
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import native_model as native_model  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

REFUND = "Refunds take five business days once the parcel is back."
HIT = {
    "source_uri": "handbook/refunds.md",
    "chunk_idx": 0,
    "section": "Refunds",
    "title": "Refund handbook",
    "content": f"{REFUND} Store credit is instant.",
    "namespace": "",
}
GOOD = f'Five business days [doc:handbook/refunds.md § Refunds | "{REFUND}"].'
WRONG_QUOTE = '[doc:handbook/refunds.md § Refunds | "Refunds take ten business days."]'
BAD = f"Ten business days {WRONG_QUOTE}."
ASKED = "How long do refunds take?"
SEARCH = "loom_knowledge_search"
READ = Turn(calls=[(SEARCH, {"query": "refund window"})])
SHAPE = ["text", "loom.text_retry", "text", "loom.text_done", "loom.citations", "[DONE]"]
# A correction turn that cannot finish: the first text again after a second retry.
RESTORED = [
    "text",
    "loom.text_retry",
    "loom.text_retry",
    "text",
    "loom.text_done",
    "loom.citations",
    "[DONE]",
]


def _tools(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"results": [HIT] if name == SEARCH else []}


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    turns: list[Turn | str],
    *,
    citation_retry: bool = True,
    require_quotes: bool = False,
    tools_answer: ToolAnswer = _tools,
    **overrides: Any,
) -> tuple[Any, list[Any], ScriptedModel]:
    """One streamed answer whose model plays `turns`, under the two citation options and
    the settings `overrides`: the answer, its events and the model."""
    played = ScriptedModel(turns)
    answer, events = run_answer(
        monkeypatch,
        ASKED,
        agent_model=played,
        tools_answer=tools_answer,
        progress=True,
        options=AskOptions(citation_retry=citation_retry, require_quotes=require_quotes),
        **overrides,
    )
    return answer, events, played


def _shape(events: list[Any]) -> list[str]:
    """The stream as a client reads it: text deltas, the retry, the end of the text, the
    checks and the end of the stream."""
    shape = []
    for e in events:
        if e == "[DONE]":
            shape.append(e)
        elif "error" in e:
            shape.append("error")
        elif e.get("object") in ("loom.text_retry", "loom.text_done", "loom.citations"):
            shape.append(e["object"])
        elif any(c.get("delta", {}).get("content") for c in e.get("choices", [])):
            shape.append("text")
    return shape


def _correction(model: ScriptedModel) -> str:
    """The correction message the model got: each request holds the answer's messages so
    far, which later turns extend."""
    return next(
        m["content"]
        for m in model.requests[-1]
        if m["role"] == "user" and m["content"].startswith("Some citations")
    )


def _citations(events: list[Any]) -> dict[str, Any]:
    return next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")


def _ended_on_the_first_text(answer: Any, events: list[Any], ended: str) -> None:
    """The answer ended as one without a correction turn does: its first text and that
    text's check, after the retry that voids what the correction turn streamed. Its ledger
    row says why the turn ended (`ended`)."""
    assert _shape(events) == RESTORED
    assert "".join(answer.text) == BAD
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["quote_not_found"])
    assert ledger_facts.facts(answer.state)["correction_ended"] == ended


def _model_reads(answer: Any) -> list[str]:
    return [r.op for r in answer.state.receipts if r.origin == "model_tool"]


# A long section for a correction turn's read to return, so its result grows the request
# after it well past the one before.
FILLER = " Store credit applies to every order." * 300


def _bound_between(first: int, retry: int, read: int) -> dict[str, Any]:
    """Settings whose context bound falls between a correction turn's request (`retry`)
    and the one after its read (`read`), with the wrap-up share at its highest, which the
    first request stays under, so the answer is not wrapped up before its correction."""
    bound, share = (retry + read) // 2, 0.95
    assert first < share * bound
    return {"assistant_max_context_bytes": bound, "assistant_wrap_up_share": share}


def _second_read(answer: dict[str, Any] | Response) -> ToolAnswer:
    """The answer's tools, with the correction turn's read (`READ`) answered by `answer`."""

    def tools(name: str, arguments: dict[str, Any]) -> dict[str, Any] | Response:
        return answer if arguments.get("query") == "refund window" else _tools(name, arguments)

    return tools


def test_a_failed_quote_gets_one_correction_turn_and_the_corrected_text_is_kept(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD, GOOD])
    assert _shape(events) == SHAPE
    assert "".join(answer.text) == GOOD
    (cited,) = _citations(events)["citations"]
    assert (cited["verified"], cited["quote"]) == (True, REFUND)
    assert answer.support == "supported"
    # The second request holds the voided answer and the message naming its failure.
    assert len(model.requests) == 2
    assert not any(QUOTES_REQUIRED in m["content"] for m in model.requests[0])
    voided, correction = model.requests[1][-2:]
    assert voided == {"role": "assistant", "content": BAD}
    assert correction["role"] == "user"
    assert correction["content"] == corrections.message(
        [(WRONG_QUOTE, "quote_not_found")], [], reads=True
    )
    cited = fenced_line("citation", WRONG_QUOTE, corrections.CITED_CHARS)
    assert f"- {cited}: {REASON_TEXT['quote_not_found']}" in correction["content"]


def test_the_correction_message_holds_the_failed_citation_and_not_the_text_read(monkeypatch):
    _, _, model = _answer(monkeypatch, [BAD, GOOD])
    correction = model.requests[1][-1]["content"]
    assert WRONG_QUOTE in correction
    assert REFUND not in correction and "Store credit" not in correction


def test_a_correction_turn_may_read_before_it_writes(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD, READ, GOOD])
    lead = _correction(model).splitlines()[0]
    assert lead.endswith(
        "You may first read what you have not read yet; a repeated read is refused."
    )
    assert len(model.requests) == 3 and _shape(events) == SHAPE
    assert "".join(answer.text) == GOOD
    assert [c.verified for c in answer.citations] == [True]


@pytest.mark.parametrize(
    ("steps", "turns", "reads"),
    [(2, [BAD, READ], False), (3, [BAD, READ, Turn(calls=[(SEARCH, {"query": "store"})])], True)],
    ids=["asks-to-read-on-the-last-step", "reads-then-asks-again-on-the-last-step"],
)
def test_a_correction_turn_with_no_turn_left_to_write_ends_on_the_first_text(
    monkeypatch, steps, turns, reads
):
    answer, events, model = _answer(monkeypatch, turns, assistant_max_steps=steps)
    assert len(model.requests) == steps
    assert _correction(model) == corrections.message(
        [(WRONG_QUOTE, "quote_not_found")], [], reads=reads
    )
    _ended_on_the_first_text(answer, events, "cannot_finish")
    # The read asked for on the last step never ran.
    assert len(_model_reads(answer)) == (1 if reads else 0)


def test_a_correction_turn_asking_for_more_tool_calls_than_are_left_ends_on_the_first_text(
    monkeypatch,
):
    plain, _, _ = _answer(monkeypatch, [BAD, GOOD])
    host = len(plain.state.receipts)
    three = Turn(calls=[(SEARCH, {"query": q}) for q in ("refund policy", "store credit", "fees")])
    # Two calls are left, under the share of the budget that would wrap the answer up.
    answer, events, model = _answer(monkeypatch, [BAD, three], assistant_max_tool_calls=host + 2)
    # The message invited a read; the turn asked for three.
    assert len(model.requests) == 2
    assert _correction(model) == corrections.message(
        [(WRONG_QUOTE, "quote_not_found")], [], reads=True
    )
    _ended_on_the_first_text(answer, events, "cannot_finish")
    assert _model_reads(answer) == []


def test_a_correction_turn_whose_reads_pass_the_context_bound_ends_on_the_first_text(
    monkeypatch,
):
    sizes: list[int] = []
    size = agent._size

    def measured(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        sizes.append(size(messages, tools))
        return sizes[-1]

    monkeypatch.setattr(agent, "_size", measured)
    long = _second_read({"results": [{**HIT, "content": f"{REFUND}{FILLER}"}]})
    _answer(monkeypatch, [BAD, READ, GOOD], tools_answer=long)
    # The request with the voided text and the message, then the one after the read.
    first, retry, _, read, _ = sizes
    assert first < retry < read
    bound = _bound_between(first, retry, read)
    answer, events, model = _answer(monkeypatch, [BAD, READ, GOOD], tools_answer=long, **bound)
    assert len(model.requests) == 2
    _ended_on_the_first_text(answer, events, "cannot_finish")
    # The read ran; the request that would hold its result was never sent.
    assert _model_reads(answer) == ["knowledge.search"]


@pytest.mark.parametrize(
    ("turns", "reads"),
    [
        ([READ, BAD, READ], ["knowledge.search"]),
        (
            [READ, BAD, Turn(calls=[(SEARCH, {"query": "Refund  WINDOW"})])],
            ["knowledge.search"],
        ),
        (
            [BAD, Turn(calls=[(SEARCH, {"query": "store credit"})] * 2)],
            [],
        ),
    ],
    ids=["repeats-a-read", "repeats-a-read-in-other-words", "asks-for-one-read-twice"],
)
def test_a_correction_turn_that_repeats_a_read_ends_on_the_first_text(monkeypatch, turns, reads):
    answer, events, model = _answer(monkeypatch, turns)
    assert len(model.requests) == len(turns)
    _ended_on_the_first_text(answer, events, "cannot_finish")
    # No read of the correction turn ran.
    assert _model_reads(answer) == reads


def test_a_correction_turn_that_writes_beside_its_reads_ends_on_the_first_text(monkeypatch):
    mixed = Turn(text="Let me check the handbook.", calls=[(SEARCH, {"query": "store credit"})])
    answer, events, model = _answer(monkeypatch, [BAD, mixed])
    assert len(model.requests) == 2
    # The sentence streamed, and the second retry voids it.
    assert _shape(events) == ["text", "loom.text_retry", "text", *RESTORED[2:]]
    assert "".join(answer.text) == BAD
    assert [c.verified for c in answer.citations] == [False]
    assert _model_reads(answer) == []
    assert ledger_facts.facts(answer.state)["correction_ended"] == "model_failed"


@pytest.mark.parametrize(
    ("turn", "ended"),
    [
        (Turn(), "model_failed"),
        (Turn(calls=[("loom_memory_frobnicate", {"query": "store credit"})]), "tool_outside_plan"),
        (
            Turn(calls=[(SEARCH, {"query": "store credit", "frobnicate": True})]),
            "tool_outside_plan",
        ),
        (
            Turn(calls=[(SEARCH, {"query": "store credit", "namespace": "elsewhere"})]),
            "namespace_not_in_set",
        ),
    ],
    ids=[
        "writes-nothing",
        "asks-for-a-tool-it-was-not-offered",
        "sends-an-input-outside-the-tool",
        "names-a-namespace-outside-the-set",
    ],
)
def test_a_correction_turn_the_answer_would_refuse_ends_on_the_first_text(monkeypatch, turn, ended):
    answer, events, model = _answer(monkeypatch, [BAD, turn])
    assert len(model.requests) == 2
    _ended_on_the_first_text(answer, events, ended)
    assert _model_reads(answer) == []


def test_a_correction_turn_that_declares_a_chart_ends_on_the_first_text(monkeypatch):
    # A query op in the roster offers the chart tool.
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    declared = {"receipt": "sha256:" + "ab" * 32 + "/40", "mark": "bar", "x": "a", "y": "n"}
    chart = Turn(calls=[(CHART_TOOL, {**declared, "title": "Refunds"})])
    answer, events, model = _answer(monkeypatch, [BAD, chart])
    assert answer.state.charting is not None
    assert len(model.requests) == 2
    _ended_on_the_first_text(answer, events, "cannot_finish")
    assert answer.charts == []


def test_a_correction_turn_whose_read_fails_ends_on_the_first_text(monkeypatch):
    failed = _second_read(JSONResponse({}, status_code=500))
    answer, events, _ = _answer(monkeypatch, [BAD, READ, GOOD], tools_answer=failed)
    _ended_on_the_first_text(answer, events, "tool_failed")


# A provider stream that begins its text.
BEGUN = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 100}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Five"}},
]
# A stop frame without its usage: a frame the route cannot read.
UNREADABLE = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}


@pytest.mark.parametrize(
    "rest",
    [[], [UNREADABLE], [{"type": "message_delta", "delta": "end_turn", "usage": {}}]],
    ids=["breaks-off", "frame-missing-a-key", "frame-of-the-wrong-type"],
)
def test_a_correction_turn_whose_model_stream_fails_ends_on_the_first_text(monkeypatch, rest):
    # After its first word the stream ends before its usage and its stop, or sends a stop
    # frame the route cannot read.
    answer, events, model = _answer(monkeypatch, [BAD, Turn(frames=[*BEGUN, *rest])])
    assert len(model.requests) == 2
    # The word it streamed, and the second retry voids it.
    assert _shape(events) == ["text", "loom.text_retry", "text", *RESTORED[2:]]
    assert "".join(answer.text) == BAD
    assert [c.reason for c in answer.citations] == [REASON_TEXT["quote_not_found"]]
    assert ledger_facts.facts(answer.state)["correction_ended"] == "model_failed"


def test_a_frame_the_route_cannot_read_refuses_an_answer_that_has_no_first_text(monkeypatch):
    _, events, model = _answer(monkeypatch, [Turn(frames=[*BEGUN, UNREADABLE])])
    assert len(model.requests) == 1
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "model_failed")


def _provider_status(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.example.com/v1/messages")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


@pytest.mark.parametrize(
    "failure",
    [
        _provider_status(503),
        _provider_status(429),
        _provider_status(408),
        httpx.ConnectError("connection refused"),
        httpx.ReadError("connection reset"),
        httpx.RemoteProtocolError("peer closed the connection mid-stream"),
    ],
    ids=["server-error", "rate-limit", "timeout", "unreachable", "read-error", "protocol-error"],
)
def test_a_correction_turn_whose_provider_fails_ends_on_the_first_text(monkeypatch, failure):
    answer, events, model = _answer(monkeypatch, [BAD, Turn(raise_=failure)])
    assert len(model.requests) == 2
    _ended_on_the_first_text(answer, events, "model_failed")


def test_a_correction_turn_whose_provider_refuses_the_request_refuses_the_answer(monkeypatch):
    _, events, model = _answer(monkeypatch, [BAD, Turn(raise_=_provider_status(400))])
    assert len(model.requests) == 2
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "provider_refused")


def test_a_correction_turn_whose_read_is_rate_limited_refuses_the_answer(monkeypatch):
    refused = {"isError": True, "structuredContent": {"code": "RATE_LIMITED", "status": 429}}
    limited = _second_read(JSONResponse({"jsonrpc": "2.0", "id": 0, "result": refused}))
    _, events, _ = _answer(monkeypatch, [BAD, READ, GOOD], tools_answer=limited)
    assert events[-1]["error"]["code"] == "RATE_LIMITED"


def test_a_bound_a_correction_turn_meets_still_refuses_the_answer(monkeypatch):
    oversized = {"results": [{**HIT, "content": "x" * settings.assistant_max_tool_result_chars}]}
    _, events, _ = _answer(monkeypatch, [BAD, READ, GOOD], tools_answer=_second_read(oversized))
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "result_bound")


def test_a_restored_first_text_is_judged_by_the_reads_its_check_saw(monkeypatch):
    """The correction turn's read returns the document the first text cited unread. The
    restored text's citation stays unread, and its support, record and the online judge's
    evidence leave that read out."""
    credit = "Store credit is instant and never expires on its own."
    later = {
        **HIT,
        "source_uri": "handbook/credit.md",
        "section": "Credit",
        "content": f"{credit}{FILLER}",
    }
    unread = f'Instant [doc:handbook/credit.md § Credit | "{credit}"].'
    tools = _second_read({"results": [later]})
    sizes: list[int] = []
    size = agent._size

    def measured(messages: list[dict[str, Any]], descriptors: list[dict[str, Any]]) -> int:
        sizes.append(size(messages, descriptors))
        return sizes[-1]

    monkeypatch.setattr(agent, "_size", measured)
    _answer(monkeypatch, [unread, READ, GOOD], tools_answer=tools)
    first, retry, _, read, _ = sizes
    answer, events, _ = _answer(
        monkeypatch, [unread, READ, GOOD], tools_answer=tools, **_bound_between(first, retry, read)
    )
    assert _shape(events) == RESTORED and "".join(answer.text) == unread
    # The read ran, and returned the cited document.
    assert _model_reads(answer) == ["knowledge.search"]
    assert answer.state.receipts[-1].result["results"] == [later]
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["not_read"])
    assert answer.support == "unsupported"
    read = AnswerSet(NAMESPACE, (NAMESPACE,))
    ticket = runtime.Ticket(ORG, NAMESPACE, "answer-token", 1, "viewer", read, reader_digest="r")
    assert answer_record.finished_answer(ticket, answer).citations == ()
    evidence = answer_judge.evidence_for(answer.state.checked)
    assert evidence and not any(credit in excerpt for excerpt in evidence)
    assert ledger_facts.facts(answer.state)["correction_ended"] == "cannot_finish"


def test_no_correction_turn_runs_when_its_request_would_pass_the_context_bound(monkeypatch):
    sizes: list[int] = []
    size = agent._size

    def measured(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        sizes.append(size(messages, tools))
        return sizes[-1]

    monkeypatch.setattr(agent, "_size", measured)
    _answer(monkeypatch, [BAD, GOOD])
    # The first request fits, the one with the voided text and the message does not.
    first, grown = sizes[:2]
    answer, events, model = _answer(
        monkeypatch, [BAD, GOOD], assistant_max_context_bytes=(first + grown) // 2
    )
    assert len(model.requests) == 1 and "loom.text_retry" not in _shape(events)
    assert "".join(answer.text) == BAD
    assert [c.verified for c in answer.citations] == [False]


def test_without_citation_retry_the_first_text_is_checked_and_marked(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD], citation_retry=False)
    assert len(model.requests) == 1 and "loom.text_retry" not in _shape(events)
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["quote_not_found"])
    assert "".join(answer.text) == BAD
    facts = ledger_facts.facts(answer.state)
    assert (facts["correction_turns"], facts["quote_checks"]) == ("0", "not_found:1")


def test_a_second_failure_is_marked_after_the_one_correction_turn(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD, BAD])
    assert len(model.requests) == 2
    assert _shape(events).count("loom.text_retry") == 1
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["quote_not_found"])
    assert answer.support == "unsupported"


def test_an_unknown_name_gets_a_correction_turn(monkeypatch):
    async def unknown(text: str, _receipts: object) -> list[str]:
        return ["memory.frobnicate"] if "memory.frobnicate" in text else []

    monkeypatch.setattr(runtime.citations, "unknown_names", unknown)
    answer, _, model = _answer(monkeypatch, [f"Call `memory.frobnicate`. {GOOD}", GOOD])
    correction = model.requests[1][-1]["content"]
    assert f"- `memory.frobnicate`: {corrections.UNKNOWN_NAME_TEXT}" in correction
    assert answer.unknown_names == [] and "".join(answer.text) == GOOD


def test_require_quotes_refuses_an_answer_whose_citation_fails_twice(monkeypatch):
    quoteless = "Five business days [doc:handbook/refunds.md § Refunds]."
    answer, events, model = _answer(monkeypatch, [quoteless, quoteless], require_quotes=True)
    # The rule follows the question, before the current time.
    assert f"{ASKED}\n\n{QUOTES_REQUIRED}\n\nCurrent time: " in model.requests[0][1]["content"]
    correction = model.requests[1][-1]["content"]
    assert REASON_TEXT["quote_required"] in correction
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "unverified_citation")
    assert answer.citations == []


def test_require_quotes_keeps_an_answer_whose_correction_quotes_its_source(monkeypatch):
    quoteless = "Five business days [doc:handbook/refunds.md § Refunds]."
    answer, events, _ = _answer(monkeypatch, [quoteless, GOOD], require_quotes=True)
    assert _shape(events)[-2:] == ["loom.citations", "[DONE]"]
    assert [c.verified for c in answer.citations] == [True]


def test_no_correction_turn_runs_past_the_step_budget(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD], assistant_max_steps=1)
    assert len(model.requests) == 1 and "loom.text_retry" not in _shape(events)
    assert [c.verified for c in answer.citations] == [False]


def test_no_correction_turn_runs_when_a_turn_as_long_would_end_past_the_deadline(monkeypatch):
    """A first text written in 60 seconds of a 100-second answer: a correction turn as long
    would end past the deadline, so the first text is checked and marked."""

    async def no_unknown_names(_text: str, _receipts: object) -> list[str]:
        return []

    # The name check builds the docs index in a thread on its first call in a process: a
    # wait the idle clock would run to the answer's deadline.
    monkeypatch.setattr(runtime.citations, "unknown_names", no_unknown_names)
    answer, events, model = _answer(
        monkeypatch,
        [Turn(text=BAD, stall=60), GOOD],
        clock=ManualClock(t=1000.0),
        assistant_answer_ttl_s=100,
    )
    assert len(model.requests) == 1 and "loom.text_retry" not in _shape(events)
    assert "".join(answer.text) == BAD
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["quote_not_found"])
    assert ledger_facts.facts(answer.state)["correction_turns"] == "0"


def test_both_turns_count_their_tokens_and_their_quote_checks(monkeypatch):
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_quote_check", counted.append)
    answer, events, _ = _answer(monkeypatch, [BAD, GOOD])
    usage = next(e["usage"] for e in events if isinstance(e, dict) and e.get("usage"))
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (200, 20)
    assert counted == ["not_found", "found"]
    facts = ledger_facts.facts(answer.state)
    assert (facts["correction_turns"], facts["quote_checks"]) == ("1", "found:1,not_found:1")
    assert facts["correction_ended"] == ""


@pytest.mark.parametrize("stream", [False, True])
def test_the_chat_routes_row_counts_the_correction_turn_and_the_quote_checks(
    client: Any,
    world: Any,
    native_model: list[str],
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    async def request(_self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return _tools(name, args)

    played = ScriptedModel([READ, BAD, GOOD])
    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    monkeypatch.setattr(models, "model_for", lambda *_: played)
    rows: list[dict[str, str]] = []
    monkeypatch.setattr(
        routes,
        "emit_agent_event",
        lambda **_: rows.append(request_work_columns(request_work.current())),
    )
    http, _ = client
    body = {"messages": QUESTION, "stream": stream, "loom": {"citation_retry": True}}
    r = http.post(ROUTE, headers=HEADERS, json=body)
    assert r.status_code == 200, r.text
    (columns,) = rows
    assert (columns["out_correction_turns"], columns["out_quote_checks"]) == (
        "1",
        "found:1,not_found:1",
    )
    # The corrected text was kept: nothing says the turn ended on the first one.
    assert "out_correction_ended" not in columns
    # Counts alone: no quote or citation text.
    assert REFUND not in json.dumps(columns) and "ten business days" not in json.dumps(columns)


def test_the_correction_message_lists_at_most_its_items_each_on_one_line_and_fenced():
    long_marker = "[doc:" + "a" * 400 + "]"
    statement = "```sql\nSELECT count()\nFROM events\n```"
    failures = [(f"[doc:guides/{i}.md]", "not_read") for i in range(corrections.MAX_ITEMS - 2)]
    text = corrections.message(
        [(long_marker, "not_read"), (statement, "not_read"), *failures],
        ["memory.frobnicate", "memory.defrobnicate"],
        reads=True,
    )
    lines = text.splitlines()
    assert lines[0].startswith("Some citations or names in your answer could not be checked.")
    assert lines[0].endswith("a repeated read is refused.")
    unread = corrections.message([(long_marker, "not_read")], [], reads=False).splitlines()[0]
    assert unread.endswith(
        "from what you have read, calling no tool: fix or remove each item below."
    )
    # A citation may copy what a read returned: it is fenced as data, cut within its bound.
    cut = fenced_line("citation", long_marker, corrections.CITED_CHARS)
    assert len(cut) <= corrections.CITED_CHARS and cut.startswith("<<data citation ")
    assert lines[1] == f"- {cut}: {REASON_TEXT['not_read']}"
    # A statement spans lines: its item takes one, so the message counts its items.
    one_line = fenced_line("citation", statement, corrections.CITED_CHARS)
    assert lines[2] == f"- {one_line}: {REASON_TEXT['not_read']}"
    assert "SELECT count() FROM events" in lines[2]
    assert len(lines) == 1 + corrections.MAX_ITEMS + 1 and lines[-1] == "- and 2 more"


def test_every_failure_has_a_fixed_reason():
    assert set(REASON_TEXT) == set(corrections.Failure.__args__)
    assert REASON_TEXT["quote_length"] == "a quote must be 20 to 600 characters"


def _streamed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[bool, bool]]:
    """The citation options of each answer, as `runtime.stream` got them."""
    got: list[tuple[bool, bool]] = []
    real = runtime.stream

    def stream(*args: Any, options: AskOptions = NO_OPTIONS, **kwargs: Any) -> Any:
        got.append((options.citation_retry, options.require_quotes))
        return real(*args, options=options, **kwargs)

    monkeypatch.setattr(runtime, "stream", stream)
    return got


def test_the_chat_route_reads_the_citation_options_from_its_loom_object(
    client: Any, world: Any, native_model: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route's stream clients may skip `loom.text_retry`, so it runs the correction
    turn only for a request that asks for it."""
    streamed = _streamed(monkeypatch)
    http, _rows = client
    body = {"messages": QUESTION, "loom": {"citation_retry": True, "require_quotes": True}}
    r = http.post(ROUTE, headers=HEADERS, json=body)
    assert r.status_code == 200 and "ignored_args" not in r.json()
    assert http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION}).status_code == 200
    assert streamed == [(True, True), (False, False)]


def test_assistant_ask_applies_the_citation_options_and_names_neither_ignored(
    auth_off: Any, world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    streamed = _streamed(monkeypatch)
    options = {"citation_retry": False, "require_quotes": True}
    inp = AssistantAskInput(org="acme", namespace=NS, question="Which?", **options)
    asyncio.run(ask.handle_assistant_ask(inp))
    assert streamed == [(False, True)]
    op = OPERATIONS_BY_NAME["assistant.ask"]
    assert ignored_block(op, {"question": "Which?", **options}) == {}
    unknown = ignored_block(op, {"question": "Which?", **options, "quote_mode": "strict"})
    assert unknown["ignored_args"] == ["quote_mode"]
