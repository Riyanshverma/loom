"""An answer that ended reports how it ran: its cost and how sure that cost is, its time,
usage, steps, tool calls, ids and outcome. The stream sends it as `loom.done` after
`loom.citations` and before `[DONE]`; the whole chat response and `assistant.ask` carry
the same object as `completion`. The request's options (`AskOptions`) ride the chat body's
`loom` object or the op's own fields: a refused one is the caller's 422 before anything is
spent, and a key this build does not read is named in `ignored_args`."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.assistant.api.models import (
    AskOptions,
    AssistantAskInput,
    AssistantCompletion,
    AssistantUsage,
)
from server.assistant.app import agent, ask, completion, ledger_facts, runtime, service
from server.assistant.domain import outcomes
from server.assistant.domain.answer_set import AnswerSet
from server.auth.context import set_current_auth
from server.core import request_work
from server.core.errors import AssistantUpstreamError
from server.core.logging_config import request_id_var
from server.llm import agent as model
from server.llm.billing import Usage
from server.observability import cost_accumulator, metrics, provider_budget
from server.observability.event_args import request_work_columns
from server.settings import settings
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer, whole_response
from tests.unit.clock_fake import ManualClock
from tests.unit.test_assistant_authorization import HEADERS, NS, ORG, QUESTION, ROUTE, _caller
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

SEARCH = "loom_memory_search"
ABSTAIN = "Nothing stored in Loom answers this."
EMBEDDER = "text-embedding-3-small"
PRICED = "claude-haiku-4-5"


def _done(events: list[Any]) -> dict[str, Any]:
    (event,) = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.done"]
    return event


def _embedding(text: str) -> httpx.Request:
    return httpx.Request(
        "POST", "https://provider.invalid/embeddings", json={"model": EMBEDDER, "input": text}
    )


def _sends(*, report: int | None) -> tuple[Any, list[float]]:
    """A tool answer whose call sends one embedding request to a model provider, reporting
    `report` tokens of usage, or none; and the reservations its sends booked."""
    reserved: list[float] = []

    def answer(_name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        request = _embedding("x" * 10_000)
        provider_budget.sending(request)
        reserved.append(cost_accumulator.embed_cost_usd(EMBEDDER, len(request.content)))
        if report is not None:
            cost_accumulator.report_embed(EMBEDDER, report)
        return {"results": []}

    return answer, reserved


# ---- the event


def test_an_answer_ends_with_its_completion_between_its_citations_and_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = [Turn(calls=[(SEARCH, {"query": "freeze"})]), ABSTAIN]
    answer, events = run_answer(monkeypatch, "hi", turns=turns, progress=True)
    kinds = [e if isinstance(e, str) else e["object"] for e in events]
    assert kinds[-3:] == ["loom.citations", "loom.done", "[DONE]"]
    done = _done(events)
    assert done["id"] == answer.run_id and "ignored_args" not in done
    # No `choices`: nothing after `loom.citations` reads as more of the answer's text.
    assert "choices" not in done
    got = AssistantCompletion.model_validate(done["completion"])
    assert got == answer.completion
    assert got.model_dump().keys() == AssistantCompletion.model_fields.keys()
    assert (got.run_id, got.model, got.steps, got.tool_calls) == (
        answer.run_id,
        "fake-echo-1",
        2,
        1,
    )
    # The fake route is free and its usage reported: a known $0, not an unknown one.
    assert (got.cost_usd, got.cost_status) == (0.0, "reported")
    assert got.usage == AssistantUsage(input=200, output=20, cache_read=0, cache_write=0)
    assert (
        got.outcome
        == "no_answer"
        == outcomes.answer_outcome(support=answer.support, wrapped_up=False, clarification=False)
    )


def test_a_failed_check_ends_the_stream_without_a_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The completion goes out once the checks passed: a refusal in them is the stream's
    error event, and the answer's row carries no outcome of an answer that ended."""

    async def unreadable(_text: str, _receipts: object) -> list[str]:
        raise AssistantUpstreamError("the citation check could not run", reason="model_failed")

    monkeypatch.setattr(runtime.citations, "unknown_names", unreadable)
    work = request_work.begin()
    ticket = runtime.Ticket(
        "acme",
        "acme-handbook",
        "answer-token",
        1,
        "viewer",
        AnswerSet("acme-handbook", ("acme-handbook",)),
        work=work,
        reader_digest="reader",
    )
    turns = ["Deploys freeze on Fridays."]
    answer, events = run_answer(monkeypatch, "hi", turns=turns, ticket=ticket)
    assert events[-1]["error"]["reason"] == "model_failed"
    assert not [e for e in events if isinstance(e, dict) and e.get("object") == "loom.done"]
    assert "[DONE]" not in events and answer.completion is None
    # The row holds the answer's facts, and none of an answer that ended.
    columns = request_work_columns(work)
    assert columns["out_cache_read_tokens"] == "0"
    assert "out_cost_status" not in columns and "out_outcome" not in columns


# ---- cost


def test_a_tool_send_that_reported_no_usage_makes_the_cost_an_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sends, reserved = _sends(report=None)
    turns = [Turn(calls=[(SEARCH, {"query": "q"})]), ABSTAIN]
    answer, events = run_answer(monkeypatch, "hi", turns=turns, tools_answer=sends)
    got = AssistantCompletion.model_validate(_done(events)["completion"])
    (booked,) = reserved
    assert booked > 0 and answer.state is not None
    assert answer.state.estimated_usd == pytest.approx(booked)
    assert (got.cost_usd, got.cost_status) == (round(booked, 6), "estimated")


def test_an_all_reported_answer_costs_its_turns_as_priced_plus_its_tools_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sends, reserved = _sends(report=40)
    turns = [Turn(calls=[(SEARCH, {"query": "q"})]), ABSTAIN]
    answer, events = run_answer(
        monkeypatch, "hi", turns=turns, tools_answer=sends, assistant_price_model=PRICED
    )
    got = AssistantCompletion.model_validate(_done(events)["completion"])
    state = answer.state
    assert state is not None
    turn = cost_accumulator.turn_cost_usd(PRICED, input_tokens=100, output_tokens=10)
    tool = cost_accumulator.embed_cost_usd(EMBEDDER, 40)
    assert state.model_cost_usd == pytest.approx(2 * turn)
    assert [r.cost_usd for r in state.receipts] == [pytest.approx(tool)]
    assert got.cost_status == "reported" and state.estimated_usd == 0
    assert got.cost_usd == round(math.fsum([2 * turn, tool]), 6) and got.cost_usd > 0
    # The ceiling's figure holds the send at its larger reservation; the cost does not.
    assert state.spent > state.model_cost_usd + tool and reserved[0] > tool


def test_a_cost_is_unknown_when_its_sum_is_not_finite() -> None:
    state = agent.State(model_cost_usd=0.01)
    assert completion.cost(state) == (0.01, "reported")
    state.calls.append(SimpleNamespace(cost_usd=math.inf))  # type: ignore[arg-type]
    assert completion.cost(state) == (None, "unknown")


def test_a_live_route_change_leaves_a_running_answer_its_own_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The completion names the model that answered, and prices the answer on its own
    route, not the route the settings name when it ends."""

    def switched(_name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        monkeypatch.setattr(settings, "assistant_provider", "openai")
        monkeypatch.setattr(settings, "assistant_model", "unpriced-1")
        return {"results": []}

    turns = [Turn(calls=[(SEARCH, {"query": "q"})]), ABSTAIN]
    answer, events = run_answer(monkeypatch, "hi", turns=turns, tools_answer=switched)
    assert not service.current_definition().has_verified_price()
    got = AssistantCompletion.model_validate(_done(events)["completion"])
    assert (got.model, got.cost_usd, got.cost_status) == ("fake-echo-1", 0.0, "reported")
    # The whole chat response and the op name that model at their top level too.
    whole = json.loads(whole_response(answer).body)
    assert whole["model"] == whole["completion"]["model"] == "fake-echo-1"

    async def answered(*_: Any, **__: Any) -> runtime.Answer:
        return answer

    monkeypatch.setattr(runtime, "ask", answered)
    monkeypatch.setattr(runtime, "caller", lambda *_: _caller())
    out = asyncio.run(
        ask.handle_assistant_ask(AssistantAskInput(org=ORG, namespace=NS, question="hi"))
    )
    assert out.model == "fake-echo-1"


def test_an_unknown_cost_is_never_a_number() -> None:
    fields: dict[str, Any] = {
        "duration_ms": 1,
        "queue_ms": 0,
        "usage": AssistantUsage(input=1, output=1, cache_read=0, cache_write=0),
        "steps": 1,
        "tool_calls": 0,
        "run_id": "run-1",
        "model": "fake-echo-1",
        "request_id": "req-1",
        "outcome": "ok",
    }
    with pytest.raises(ValueError, match="unknown"):
        AssistantCompletion(cost_usd=0.0, cost_status="unknown", **fields)
    with pytest.raises(ValueError, match="unknown"):
        AssistantCompletion(cost_usd=None, cost_status="reported", **fields)
    assert AssistantCompletion(cost_usd=None, cost_status="unknown", **fields).cost_usd is None


# ---- usage and time


def test_usage_sums_every_turn_and_agrees_with_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cached = Usage(100, 10, cache_read=500, cache_write_5m=20, cache_write_1h=5, reasoning=3)
    turns = [
        Turn(calls=[(SEARCH, {"query": "a"})], usage=cached),
        Turn(calls=[(SEARCH, {"query": "b"})], usage=cached),
        Turn(text=ABSTAIN, usage=cached),
    ]
    answer, events = run_answer(monkeypatch, "hi", turns=turns)
    got = AssistantCompletion.model_validate(_done(events)["completion"])
    facts = ledger_facts.facts(answer.state, searched=answer.searched, coverage=None)
    assert got.usage == AssistantUsage(
        input=300, output=30, cache_read=1500, cache_write=75, reasoning=9
    )
    assert (str(got.usage.cache_read), str(got.usage.cache_write)) == (
        facts["cache_read_tokens"],
        facts["cache_write_tokens"],
    )
    assert (got.steps, got.tool_calls) == (3, 2)

    # One turn without a reasoning count: the sum is not known, so none is sent.
    turns[1] = Turn(calls=[(SEARCH, {"query": "b"})], usage=Usage(100, 10))
    _, events = run_answer(monkeypatch, "hi", turns=turns)
    assert _done(events)["completion"]["usage"]["reasoning"] is None


def test_queue_time_counts_from_arrival_and_duration_from_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The runtime and `request_work` read `time.perf_counter`, which only the tool call
    # moves, by the 250 ms it takes.
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(time, "perf_counter", clock)

    def slow(_name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        clock.advance(0.25)
        return {"results": []}

    waited = runtime.Ticket(
        "acme",
        "acme-handbook",
        "answer-token",
        1,
        "viewer",
        AnswerSet("acme-handbook", ("acme-handbook",)),
        received=clock.t - 1.5,
        reader_digest="reader",
    )
    turns = [Turn(calls=[(SEARCH, {"query": "q"})]), ABSTAIN]
    _, events = run_answer(monkeypatch, "hi", turns=turns, tools_answer=slow, ticket=waited)
    got = AssistantCompletion.model_validate(_done(events)["completion"])
    # The wait is not in the answer's own time.
    assert (got.queue_ms, got.duration_ms) == (1500, 250)


# ---- options


def test_a_length_hint_ends_the_question_and_is_clamped_to_the_output_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def asked(options: AskOptions, **overrides: Any) -> str:
        run_answer(monkeypatch, "hi", turns=[ABSTAIN], options=options, **overrides)
        played: ScriptedModel = model.model_for("fake", "fake-echo-1")  # the answer's
        return str(played.requests[0][-1]["content"])

    # The hint ends the question, and the current time follows it.
    hinted = asked(AskOptions(answer_chars=400))
    assert "hi\n\nWrite about 400 characters.\n\nCurrent time: " in hinted
    assert "Write about" not in asked(AskOptions())
    clamped = asked(AskOptions(answer_chars=10**9), assistant_max_output_chars=2000)
    assert "\n\nWrite about 2000 characters.\n\nCurrent time: " in clamped


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """The answer's model on the route and the op: it abstains on its first turn; returns
    the messages each request sent."""
    sent: list[list[dict[str, Any]]] = []

    class Abstaining:
        async def stream(
            self, messages: list[dict[str, Any]], _tools: Any, _maximum: int, turn: model.Turn
        ) -> AsyncGenerator[str]:
            sent.append(messages)
            turn.mark_sent()
            turn.usage_complete = True
            turn.usage = Usage(100, 10)
            turn.text, turn.stop = ABSTAIN, "stop"
            yield ABSTAIN

    monkeypatch.setattr(model, "model_for", lambda *_: Abstaining())
    return sent


def _streamed(text: str) -> list[Any]:
    lines = [line.removeprefix("data: ") for line in text.split("\n\n") if line.strip()]
    return [line if line == "[DONE]" else json.loads(line) for line in lines]


@pytest.mark.parametrize("streamed", [False, True])
def test_the_chat_route_reads_its_options_and_names_the_rest(
    client: Any, scripted: list[list[dict[str, Any]]], streamed: bool
) -> None:
    http, rows = client
    body = {
        "messages": QUESTION,
        "stream": streamed,
        "loom": {"answer_chars": 400, "colour": "red"},
    }
    r = http.post(ROUTE, headers={**HEADERS, "X-Request-Id": "abc-1"}, json=body)
    assert r.status_code == 200
    (request,) = scripted
    last = [m for m in request if m["role"] == "user"][-1]
    assert "\n\nWrite about 400 characters.\n\nCurrent time: " in last["content"]
    if streamed:
        done = _done(_streamed(r.text))
        got, ignored = done["completion"], done["ignored_args"]
    else:
        whole = r.json()
        got, ignored = whole["completion"], whole["ignored_args"]
    assert ignored == ["loom.colour"]
    assert got["request_id"] == "abc-1" and got["outcome"] == "no_answer"
    (row,) = rows
    assert row["success"] is True


@pytest.mark.parametrize(
    "sent",
    [
        [],
        "400",
        {"answer_chars": 0},
        {"answer_chars": "many"},
        # Unread keys no answer can list: a lone surrogate, which no UTF-8 encodes, and a
        # key past the bound on listed names.
        {"\ud800": 1},
        {"k" * 4096: 1},
    ],
)
def test_a_refused_option_is_the_callers_422_before_the_model_is_called(
    client: Any, scripted: list[list[dict[str, Any]]], sent: Any
) -> None:
    http, rows = client
    # Encoded as ASCII, which writes a lone surrogate as its escape.
    body = json.dumps({"messages": QUESTION, "stream": False, "loom": sent})
    headers = {**HEADERS, "Content-Type": "application/json"}
    r = http.post(ROUTE, headers=headers, content=body)
    detail = r.json()["detail"]
    assert r.status_code == 422 and detail["code"] == "VALIDATION_FAILED"
    assert (detail["reason"], detail["outcome"]) == ("option_invalid", "misconfigured")
    # The message names what to fix: the option, the `loom` object or its unread keys.
    assert "loom" in detail["message"]
    assert detail["retryable"] is False
    assert scripted == [] and runtime._running == {}
    (row,) = rows
    assert row["error_code"] == "VALIDATION_FAILED"


def test_an_answer_without_options_names_nothing_ignored(
    client: Any, scripted: list[list[dict[str, Any]]]
) -> None:
    http, _ = client
    whole = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION}).json()
    assert "ignored_args" not in whole and whole["completion"]["cost_status"] == "reported"
    (request,) = scripted
    assert "Write about" not in request[-1]["content"]


def test_the_op_answers_with_its_completion_under_its_request_id(
    world: Any, scripted: list[list[dict[str, Any]]]
) -> None:
    async def asked() -> tuple[Any, dict[str, str]]:
        work = request_work.begin()
        set_current_auth(_caller())
        request_id_var.set("op-1")
        question = AssistantAskInput(org=ORG, namespace=NS, question="hi", answer_chars=300)
        return await ask.handle_assistant_ask(question), request_work_columns(work)

    out, columns = asyncio.run(asked())
    got = out.completion
    assert got is not None and got.request_id == "op-1" and got.outcome == "no_answer"
    assert got.run_id and got.model == out.model == "fake-echo-1"
    (request,) = scripted
    last = [m for m in request if m["role"] == "user"][-1]
    assert "\n\nWrite about 300 characters.\n\nCurrent time: " in last["content"]
    assert (columns["out_cost_status"], columns["out_outcome"]) == ("reported", "no_answer")
    assert runtime._running == {}


# ---- the metric


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[float, dict[str, Any]]] = []

    def add(self, value: float, attributes: dict[str, Any] | None = None) -> None:
        self.calls.append((value, dict(attributes or {})))


def test_every_completed_answer_counts_its_cost_status(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(metrics, "_assistant_cost_status", recorder)
    sends, _ = _sends(report=None)
    turns = [Turn(calls=[(SEARCH, {"query": "q"})]), ABSTAIN]
    run_answer(monkeypatch, "hi", turns=turns, tools_answer=sends)
    assert recorder.calls == [(1, {"status": "estimated"})]


def test_the_cost_status_metric_never_fails_its_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_assistant_cost_status", None)
    metrics.record_assistant_cost_status("reported")

    class Broken:
        def add(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("exporter down")

    monkeypatch.setattr(metrics, "_assistant_cost_status", Broken())
    metrics.record_assistant_cost_status("unknown")
