"""The callers that cut a search declare the cut (`cut_deadline`), so the local reranker's
wait for its slot inside ends before it, and every caller but search.query's sections
declares a fixed one, by which the inference it would run after the wait is judged too
(tests/unit/test_rerank_builtin_local.py)."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import cut_deadline
from server.memory.api.models_search import _MemorySearchHit
from tests.unit.clock_fake import ManualClock, idle_time


def _fixed_s() -> float:
    """Seconds before the current task's soonest fixed cut (`cut_deadline.fixed_at`)."""
    return cut_deadline.fixed_at() - asyncio.get_running_loop().time()


def test_a_nested_cut_holds_the_sooner_of_the_two() -> None:
    assert cut_deadline.left_s() == math.inf
    with cut_deadline.cut_by(lambda: 5.0):
        with cut_deadline.cut_by(lambda: 10.0):
            assert cut_deadline.left_s() == 5.0
        with cut_deadline.cut_by(lambda: 2.0):
            assert cut_deadline.left_s() == 2.0
        assert cut_deadline.left_s() == 5.0
    assert cut_deadline.left_s() == math.inf


def test_a_nested_cut_follows_the_outer_cut_as_it_moves() -> None:
    outer = [5.0]
    with cut_deadline.cut_by(lambda: outer[0]):
        with cut_deadline.cut_by(lambda: 3.0):
            assert cut_deadline.left_s() == 3.0
            outer[0] = 1.0
            assert cut_deadline.left_s() == 1.0
            outer[0] = 4.0
            assert cut_deadline.left_s() == 3.0


@pytest.mark.asyncio
async def test_the_soonest_fixed_cut_holds_apart_from_a_moving_one() -> None:
    """`left_s` counts every cut and `fixed_at` the fixed ones alone, the sooner of two
    nested ones, however a moving one between them falls."""
    now = asyncio.get_running_loop().time()
    with cut_deadline.cut_at(now + 5.0):
        assert cut_deadline.fixed_at() == now + 5.0
        with cut_deadline.cut_by(lambda: 1.0):
            assert cut_deadline.left_s() == 1.0 and cut_deadline.fixed_at() == now + 5.0
            with cut_deadline.cut_at(now + 8.0):
                assert cut_deadline.left_s() == 1.0 and cut_deadline.fixed_at() == now + 5.0
            with cut_deadline.cut_at(now + 3.0):
                assert cut_deadline.fixed_at() == now + 3.0
        assert 4.0 < cut_deadline.left_s() <= 5.0 and cut_deadline.fixed_at() == now + 5.0
    with cut_deadline.cut_by(lambda: 1.0):
        assert cut_deadline.left_s() == 1.0 and cut_deadline.fixed_at() == math.inf
    assert cut_deadline.left_s() == math.inf and cut_deadline.fixed_at() == math.inf


@pytest.mark.asyncio
async def test_wait_for_declares_its_cut_to_the_work_and_its_tasks() -> None:
    async def _read() -> float:
        return cut_deadline.left_s()

    async def _left() -> tuple[float, float, float]:
        task = asyncio.create_task(_read())
        return cut_deadline.left_s(), await task, _fixed_s()

    here, in_task, fixed = await cut_deadline.wait_for(_left(), 3.0)
    assert 2.5 < in_task <= here <= 3.0 and 2.5 < fixed <= 3.0
    assert cut_deadline.left_s() == math.inf and cut_deadline.fixed_at() == math.inf


@pytest.mark.asyncio
async def test_context_pack_sections_run_under_the_pack_s_cut() -> None:
    from server.memory.app.context_pack import _await_sections

    async def _left() -> tuple[float, float]:
        return cut_deadline.left_s(), cut_deadline.fixed_at()

    until = asyncio.get_running_loop().time() + 3.0
    [(left, fixed)], stopped, timed_out = await _await_sections(
        until, {"memories": _left()}, advisory=()
    )
    assert 2.5 < left <= 3.0 and fixed == until and stopped == [] and not timed_out


@pytest.mark.asyncio
async def test_the_iterative_retry_runs_under_the_wall_budget_s_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.app.search as search_package
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    seen: list[tuple[float, float]] = []

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        return False, "another query"

    async def _search(_input: Any) -> Any:
        seen.append((cut_deadline.left_s(), _fixed_s()))
        return SimpleNamespace(results=[])

    hit = _MemorySearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="e",
        distance=0.5,
        similarity=0.5,
        rank_score=0.5,
        source="fact",
        namespace="n",
    )
    budget = SimpleNamespace(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 3.0,
    )
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", query="q", recipe="quality", top_k=5),
        final_hits=[hit],
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)
    monkeypatch.setattr(search_package, "handle_memory_search", _search)
    await fallbacks._maybe_iterative_retry(ctx)  # type: ignore[arg-type]
    [(left, fixed)] = seen
    assert 2.5 < left <= 3.0 and 2.5 < fixed <= 3.0


@pytest.mark.asyncio
async def test_an_assistant_tool_call_runs_under_the_answer_s_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call goes the whole way a model's does: `Tools.dispatch`'s child task, then the
    in-process request to `/mcp?toolset=assistant`, which reaches the op's handler."""
    from fastapi import FastAPI

    from server.assistant.app import agent, runtime, tools
    from server.memory.api.models_search import MemorySearchOutput
    from server.memory.app.search import handler
    from server.settings import settings
    from server.transport import mcp

    seen: list[tuple[float, float]] = []

    async def _afford(org: str, namespace: str) -> None:
        return None

    async def _search(_input: Any) -> MemorySearchOutput:
        seen.append((cut_deadline.left_s(), cut_deadline.fixed_at()))
        return MemorySearchOutput(results=[], embedding_model="e")

    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(runtime, "_afford", _afford)
    monkeypatch.setattr(handler, "handle_memory_search", _search)
    app = FastAPI()
    mcp.attach(app)
    monkeypatch.setattr(tools, "_app", app)
    called = tools.Tools(settings.self_signup_org, "default", "t", "assistant-run")
    state = agent.State(ends=asyncio.get_running_loop().time() + 60.0)
    checked = called.prepare(
        "c1", "loom_memory_search", {"query": "q"}, origin="model", wrapped=False
    )
    (receipt,) = await agent._send_checked(called, state, [checked])
    assert receipt.op == "memory.search" and receipt.result["results"] == []
    [(left, fixed)] = seen
    assert 30.0 < left <= 60.0 and fixed == state.ends


@pytest.mark.asyncio
async def test_an_answer_is_cut_at_its_ttl_and_its_tool_calls_see_that_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.assistant.api.models import NO_OPTIONS
    from server.assistant.app import agent, runtime
    from server.assistant.app.tools import CallRecord, Prepared
    from server.assistant.domain.answer_set import AnswerSet
    from server.settings import settings

    loop = asyncio.get_running_loop()
    seen: list[tuple[float, float, float]] = []

    async def _afford(org: str, namespace: str) -> None:
        return None

    class _Tools:
        org, namespace = "o", "n"

        async def dispatch(self, prepared: Prepared) -> CallRecord:
            seen.append((cut_deadline.left_s(), cut_deadline.fixed_at(), loop.time()))
            return prepared.record

    async def _run(
        org: str, namespace: str, token: str, asker: str, messages: Any, state: Any, **kw: Any
    ) -> AsyncIterator[dict[str, Any]]:
        record = CallRecord("c1", "memory.search", {}, "model", "ok")
        prepared = Prepared(record, "loom_memory_search", "", "")
        await agent._dispatch_all(_Tools(), state, [prepared])  # type: ignore[arg-type]
        # The run writes no text, which its check passes.
        state.checked = await kw["check"]("")
        return
        yield {}

    async def _ended(*args: Any, **kwargs: Any) -> AsyncIterator[bytes]:
        return
        yield b""

    monkeypatch.setattr(settings, "assistant_answer_ttl_s", 90)
    monkeypatch.setattr(runtime, "_afford", _afford)
    monkeypatch.setattr(agent, "run", _run)
    monkeypatch.setattr(runtime, "_ended", _ended)
    ticket = runtime.Ticket(
        org="o",
        namespace="n",
        token="t",
        slot=0,
        asker="",
        answer_set=AnswerSet("n", ("n",)),
        reader_digest="reader",
    )
    answer = runtime.Answer(ticket.answer_set)
    started = loop.time()
    chunks = runtime._stream(ticket, [], answer, progress=False, options=NO_OPTIONS)
    assert [chunk async for chunk in chunks] == []
    ended = loop.time()
    assert answer.state is not None
    assert started + 90 <= answer.state.ends <= ended + 90
    [(left, fixed, at)] = seen
    assert answer.state.ends - at <= left <= answer.state.ends - started
    assert fixed == answer.state.ends


@pytest.mark.asyncio
async def test_an_answer_whose_step_outlives_its_ttl_is_cut_at_its_state_s_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a loop clock that moves only while every task waits, starting the run takes 5 s
    before the stream enters its cut, and the run's one step waits for good: the answer
    ends with its deadline error at `state.ends`, the end its tool calls are cut at, not
    a TTL counted from the cut's entry."""
    from server.assistant.api.models import NO_OPTIONS
    from server.assistant.app import agent, runtime
    from server.assistant.domain.answer_set import AnswerSet
    from server.core.errors import AssistantUpstreamError
    from server.settings import settings

    loop = asyncio.get_running_loop()
    clock = ManualClock(t=1000.0)

    async def _afford(org: str, namespace: str) -> None:
        return None

    async def _step(
        org: str, namespace: str, token: str, asker: str, messages: Any, state: Any, **kw: Any
    ) -> AsyncIterator[dict[str, Any]]:
        await asyncio.Event().wait()
        yield {}

    def _run(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        clock.advance(5.0)
        return _step(*args, **kwargs)

    monkeypatch.setattr(settings, "assistant_answer_ttl_s", 90)
    monkeypatch.setattr(runtime, "_afford", _afford)
    monkeypatch.setattr(agent, "run", _run)
    ticket = runtime.Ticket(
        org="o",
        namespace="n",
        token="t",
        slot=0,
        asker="",
        answer_set=AnswerSet("n", ("n",)),
        reader_digest="reader",
    )
    answer = runtime.Answer(ticket.answer_set)
    with idle_time(loop, clock):
        with pytest.raises(AssistantUpstreamError) as cut:
            async for _ in runtime._stream(ticket, [], answer, progress=False, options=NO_OPTIONS):
                pass
        at = loop.time()
    assert cut.value.extra["reason"] == "deadline"
    assert answer.state is not None and answer.state.ends == 1090.0
    assert at == pytest.approx(answer.state.ends)
