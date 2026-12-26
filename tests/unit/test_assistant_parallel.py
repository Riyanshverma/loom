"""The calls of one model turn run together, at most `assistant_parallel_tool_calls` at a
time and its `insights.query` calls one at a time, under one spend check and one share of
the answer's cost allowance; their receipts, records and `loom.tool` frames keep call
order, and a call that ends the answer cancels the others and keeps those that ended
(docs/architecture/assistant.md#parallel-tool-calls)."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.assistant.app import agent, runtime, tools
from server.core.errors import AssistantUpstreamError, AuthInsufficientError, LoomServerError
from server.llm import agent as model
from server.observability import provider_budget
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._assistant_script import ScriptedModel, Turn, passing_check, unlabelled
from tests.unit.clock_fake import ManualClock, idle_time

ABSTAIN = "Nothing stored in Loom answers this."
# Three reads a turn may call, each named by its query, which picks how long it runs.
OPS = ("memory.search", "knowledge.search", "help.search")
DELAYS = {"alpha": 0.3, "beta": 0.2, "gamma": 0.1}
# A model price that admits a reservation of any size.
PRICED = "text-embedding-3-small"


def _call(op: str, query: str) -> tuple[str, Mapping[str, Any]]:
    return OPERATIONS_BY_NAME[op].mcp_tool_name, {"query": query}


THREE = [_call(op, query) for op, query in zip(OPS, DELAYS, strict=True)]
INSIGHTS = OPERATIONS_BY_NAME["insights.query"].mcp_tool_name


@dataclass
class Upstream:
    """The tools' transport: each call runs for its query's delay on the loop's clock and
    answers no results, or what `answers` holds for its query. A tool of `slots` refuses a
    call past that many of its own in flight as a rate limit, as an op with per-org slots
    does. Counts the calls in flight, and records the order calls start, end and are
    cancelled in."""

    answers: dict[str, Any] = field(default_factory=dict)
    slots: dict[str, int] = field(default_factory=dict)
    running: Counter[str] = field(default_factory=Counter)
    flying: int = 0
    peak: int = 0
    started: list[str] = field(default_factory=list)
    ended: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    async def request(self, tool: str, query: str) -> tools.Reply:
        if self.running[tool] >= self.slots.get(tool, len(DELAYS) + 1):
            return tools.Refusal({"code": "RATE_LIMITED", "status": 429}, "no free slot")
        self.running[tool] += 1
        self.started.append(query)
        self.flying += 1
        self.peak = max(self.peak, self.flying)
        try:
            await asyncio.sleep(DELAYS.get(query, 0.0))
            answer = self.answers.get(query, {"results": []})
            if callable(answer):
                answer = answer()
            self.ended.append(query)
            return answer
        except asyncio.CancelledError:
            self.cancelled.append(query)
            raise
        finally:
            self.flying -= 1
            self.running[tool] -= 1


@dataclass
class Ran:
    state: agent.State
    frames: list[dict[str, Any]]
    error: LoomServerError | None
    # The loop's clock from the first tool call's start to the last one's end.
    took: float
    affords: int
    # Tasks still alive once the answer ended.
    left: set[asyncio.Task[Any]]


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    calls: Sequence[tuple[str, Mapping[str, Any]]],
    upstream: Upstream,
    **overrides: Any,
) -> Ran:
    """One answer to a greeting, which plans no host read: a model turn asking for
    `calls`, then the abstention, on a clock that moves only while every task waits."""
    for name, value in {
        "assistant_enabled": True,
        "assistant_provider": "fake",
        "assistant_model": "",
        "assistant_price_model": "",
        "assistant_max_context_bytes": 200_000,
        "assistant_max_tokens": 1_000_000,
        **overrides,
    }.items():
        monkeypatch.setattr(settings, name, value)
    affords: list[str] = []

    async def afford(org: str, namespace: str) -> None:
        affords.append(namespace)

    async def request(_self: tools.Tools, name: str, arguments: dict[str, Any]) -> tools.Reply:
        return await upstream.request(name, _query(arguments))

    scripted = ScriptedModel([Turn(calls=calls), ABSTAIN])
    monkeypatch.setattr(runtime, "_afford", afford)
    monkeypatch.setattr(model, "model_for", lambda *_: scripted)
    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))

    async def scenario() -> Ran:
        loop = asyncio.get_running_loop()
        state = agent.State()
        frames: list[dict[str, Any]] = []
        error: LoomServerError | None = None
        with idle_time(loop, ManualClock()):
            began = loop.time()
            try:
                async for frame in agent.run(
                    "acme",
                    "acme-handbook",
                    "answer-token",
                    "viewer",
                    [{"role": "user", "content": "hi"}],
                    state,
                    reader_digest="reader",
                    check=passing_check,
                ):
                    frames.append(frame)
            except LoomServerError as e:
                error = e
            took = loop.time() - began
        left = asyncio.all_tasks() - {asyncio.current_task()}
        return Ran(state, frames, error, took, len(affords), left)

    return asyncio.run(scenario())


def _query(arguments: Mapping[str, Any]) -> str:
    """What names a call: a search's query, a statement's SQL."""
    return str(arguments.get("query") or arguments.get("sql") or "")


def _queries(records: Sequence[Any]) -> list[str]:
    return [_query(r.arguments) for r in records]


def test_a_turns_calls_run_together_and_keep_call_order(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Upstream()
    ran = _answer(monkeypatch, THREE, upstream)
    assert ran.error is None
    assert upstream.peak == 3
    # Together they take as long as the slowest, not the 0.6 s of the three in turn.
    assert ran.took <= 0.5
    # They end in the reverse of call order; everything the answer keeps is in call order.
    assert upstream.ended == ["gamma", "beta", "alpha"]
    assert _queries(ran.state.receipts) == _queries(ran.state.calls) == list(DELAYS)
    assert [r.op for r in ran.state.receipts] == list(OPS)
    tool_frames = [f for f in ran.frames if f["object"] == "loom.tool"]
    assert [f["operation"] for f in tool_frames] == list(OPS)
    assert [s.op for s in ran.state.steps] == list(OPS)
    # One spend check for the batch.
    assert ran.affords == 1
    assert ran.left == set()


@pytest.mark.parametrize(("limit", "peak"), [(1, 1), (2, 2), (16, 3)])
def test_no_more_calls_run_at_once_than_the_limit(
    monkeypatch: pytest.MonkeyPatch, limit: int, peak: int
) -> None:
    upstream = Upstream()
    ran = _answer(monkeypatch, THREE, upstream, assistant_parallel_tool_calls=limit)
    assert ran.error is None and upstream.peak == peak
    assert _queries(ran.state.receipts) == list(DELAYS)
    if limit == 1:
        # One at a time, in call order.
        assert upstream.started == upstream.ended == list(DELAYS)


def test_a_call_that_ends_the_answer_cancels_the_slower_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = tools.Refusal({"code": "AUTH_INSUFFICIENT", "status": 403}, "no grant")
    upstream = Upstream(answers={"gamma": refused})
    ran = _answer(monkeypatch, THREE, upstream)
    assert isinstance(ran.error, AuthInsufficientError)
    assert ran.error.to_detail()["reason"] == "subject_refused"
    assert sorted(upstream.cancelled) == ["alpha", "beta"] and upstream.ended == ["gamma"]
    # The refused call is not kept and the others were cancelled: no receipt, and nothing
    # left running.
    assert ran.state.receipts == [] and ran.state.calls == [] and ran.left == set()


def test_a_failed_batch_keeps_the_calls_that_ended_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = tools.Refusal({"code": "AUTH_INSUFFICIENT", "status": 403}, "no grant")
    upstream = Upstream(answers={"alpha": refused})
    ran = _answer(monkeypatch, THREE, upstream)
    assert isinstance(ran.error, AuthInsufficientError)
    assert upstream.ended == ["gamma", "beta", "alpha"] and upstream.cancelled == []
    # The two faster reads ran and are kept, in call order, so the failed answer's row
    # names what they searched; the refused one is not.
    assert _queries(ran.state.receipts) == _queries(ran.state.calls) == ["beta", "gamma"]
    assert [s.op for s in ran.state.steps] == list(OPS[1:])


def test_a_recoverable_call_leaves_the_others_receipts(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"code": "VALIDATION_FAILED", "category": "input", "message": "no such kind"}
    upstream = Upstream(answers={"beta": tools.Refusal(body, "")})
    ran = _answer(monkeypatch, THREE, upstream)
    assert ran.error is None
    assert [c.outcome for c in ran.state.calls] == ["ok", "recoverable", "ok"]
    assert _queries(ran.state.receipts) == ["alpha", "gamma"]


@pytest.mark.parametrize("limit", [2, 4])
def test_an_answers_statements_run_one_at_a_time_beside_its_other_calls(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """`insights.query` refuses a statement past its org's slots as a rate limit, which
    ends the answer: three statements of one turn run in turn, a search runs beside them,
    and a statement waiting for its turn holds no slot of the limit."""
    upstream = Upstream(slots={INSIGHTS: settings.ch_analysis_max_concurrent_per_org})
    calls = [(INSIGHTS, {"sql": query}) for query in DELAYS] + [_call("memory.search", "delta")]
    ran = _answer(monkeypatch, calls, upstream, assistant_parallel_tool_calls=limit)
    assert ran.error is None
    assert upstream.started == ["alpha", "delta", "beta", "gamma"] and upstream.peak == 2
    assert ran.took == pytest.approx(sum(DELAYS.values()))
    assert [c.outcome for c in ran.state.calls] == ["ok"] * 4
    assert _queries(ran.state.receipts) == [*DELAYS, "delta"]


def test_calls_running_together_share_one_cost_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each call reserves 0.6 of the answer's 1.0: the second reservation is refused with
    no wait between its check and its debit, whatever order the calls run in."""

    def reserve() -> dict[str, Any]:
        budget = provider_budget._current.get()
        assert budget is not None
        budget.reserve(PRICED, 0.6)
        return {"results": []}

    # Both reserve at once, before either sleeps.
    upstream = Upstream(answers={"alpha": reserve, "beta": reserve})
    monkeypatch.setitem(DELAYS, "alpha", 0.0)
    monkeypatch.setitem(DELAYS, "beta", 0.0)
    calls = [_call("memory.search", "alpha"), _call("knowledge.search", "beta")]
    ran = _answer(monkeypatch, calls, upstream, assistant_answer_ceiling_usd=1.0)
    assert isinstance(ran.error, AssistantUpstreamError)
    assert ran.error.to_detail()["reason"] == "cost_ceiling"
    assert ran.state.spent == pytest.approx(0.6)
    assert ran.state.spent <= settings.assistant_answer_ceiling_usd
    assert ran.left == set()


def test_a_repeat_and_a_call_after_the_wrap_up_are_never_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A budget of four calls and a share of 0.5: the third call to be sent crosses it.
    calls = [THREE[0], THREE[0], THREE[1], THREE[2]]
    upstream = Upstream()
    ran = _answer(
        monkeypatch, calls, upstream, assistant_max_tool_calls=4, assistant_wrap_up_share=0.5
    )
    assert ran.error is None
    assert sorted(upstream.started) == ["alpha", "beta"]
    assert [c.outcome for c in ran.state.calls] == ["ok", "repeat", "ok", "wrapped_up"]
    assert ran.affords == 1
