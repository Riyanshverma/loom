"""SDK assistant client: `agent.assistant.stream` reads the chat route's server-sent
events into text pieces and one answer with its checked citations, maps a refusal and
a mid-stream error event to the typed errors, never resends, and `SyncAgent` iterates
it. CH-free: a MockTransport stands in for Loom."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import (
    AssistantAnswer,
    AssistantChart,
    AssistantChoice,
    AssistantCitation,
    AssistantClarification,
    AssistantCompletion,
    AssistantHistoryUsed,
    AssistantNotChecked,
    AssistantProgress,
    AssistantStep,
    AssistantText,
    AssistantTextRetry,
    AssistantUsage,
    ChartDropped,
)
from loom.agent import Agent
from loom.assistant import _read, _Reading
from loom.errors import (
    AnswerAlreadyStarted,
    AuthInsufficient,
    BackendUnavailable,
    LoomError,
    NotAppliedError,
    PreconditionFailed,
    RateLimited,
)
from loom.sync import SyncAgent

HELP = "[help:guides/tokens-and-grants.md § Tokens and grants > Mint a token]"
CITED = [
    {"kind": "memory", "text": "[memory:a/b/c@v3]", "verified": True, "reason": "", "ref": "a/b/c"},
    {
        "kind": "help",
        "text": HELP,
        "verified": True,
        "reason": "",
        "ref": "guides/tokens-and-grants.md",
        "anchor": "mint-a-token",
    },
]


def _sse(*events: Any) -> bytes:
    lines = [f"data: {json.dumps(e)}\n\n" for e in events]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


def _chunk(text: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "model": "m",
        "choices": [{"index": 0, "delta": {"content": text}}],
        **extra,
    }


ANSWER = _sse(
    _chunk("Deploys freeze "),
    _chunk("on Fridays."),
    {"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}},
    {
        "object": "loom.citations",
        "id": "chatcmpl-1",
        "citations": CITED,
        "support": "supported",
        "unknown_names": ["memory.frobnicate"],
    },
)


def _agent(handler: Any) -> Agent:
    a = Agent(org="acme", namespace="handbook", agent="bot", api_key="k", base_url="http://x")
    a.transport._client = httpx.AsyncClient(
        base_url="http://x",
        headers={"Authorization": "Bearer k"},
        transport=httpx.MockTransport(handler),
    )
    return a


def _collect(a: Agent, **kw: Any) -> list[Any]:
    async def run() -> list[Any]:
        return [e async for e in a.assistant.stream("When are deploys frozen?", **kw)]

    return asyncio.run(run())


def test_the_stream_yields_text_then_the_answer_with_its_citations() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER, headers={"content-type": "text/event-stream"})

    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello."}]
    events = _collect(_agent(handler), history=history)
    assert events[:2] == [AssistantText("Deploys freeze "), AssistantText("on Fridays.")]
    answer = events[-1]
    assert isinstance(answer, AssistantAnswer) and len(events) == 3
    assert answer.text == "Deploys freeze on Fridays." and answer.run_id == "chatcmpl-1"
    assert (answer.model, answer.prompt_tokens, answer.completion_tokens) == ("m", 9, 4)
    assert answer.verified == (
        AssistantCitation("memory", "[memory:a/b/c@v3]", True, ref="a/b/c"),
        AssistantCitation(
            "help", HELP, True, ref="guides/tokens-and-grants.md", anchor="mint-a-token"
        ),
    )
    assert answer.support == "supported"
    assert answer.unknown_names == ("memory.frobnicate",)
    (r,) = sent
    assert r.url.path == "/v1/assistant/chat/completions"
    assert r.headers["X-Loom-Namespace"] == "handbook"
    assert r.headers["Authorization"] == "Bearer k"
    body = json.loads(r.content)
    assert body == {
        "stream": True,
        "messages": [*history, {"role": "user", "content": "When are deploys frozen?"}],
    }


def test_eof_after_partial_text_does_not_yield_a_completed_answer() -> None:
    seen: list[Any] = []
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=ANSWER.removesuffix(b"data: [DONE]\n\n"))

    async def run() -> None:
        async with _agent(handler) as agent:
            async for event in agent.assistant.stream("q"):
                seen.append(event)

    with pytest.raises(LoomError, match="before completion") as cut:
        asyncio.run(run())
    assert seen == [AssistantText("Deploys freeze "), AssistantText("on Fridays.")]
    assert len(sent) == 1
    # A response cut off: the answer may have run.
    assert (cut.value.category, cut.value.retryable, cut.value.status) == ("dependency", False, 0)


def test_text_after_done_cannot_change_the_completed_answer() -> None:
    body = ANSWER + _sse(_chunk("discarded"))
    events = _collect(_agent(lambda request: httpx.Response(200, content=body)))
    assert events[:2] == [AssistantText("Deploys freeze "), AssistantText("on Fridays.")]
    assert len(events) == 3 and events[-1].text == "Deploys freeze on Fridays."


@pytest.mark.parametrize("support", ["a-later-state", None])
def test_an_unknown_or_missing_support_reads_as_unchecked(support: Any) -> None:
    event: dict[str, Any] = {"object": "loom.citations", "id": "chatcmpl-1", "citations": []}
    if support is not None:
        event["support"] = support
    stream = _sse(_chunk("Seven."), event)

    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})

    answer = _collect(_agent(handler))[-1]
    assert isinstance(answer, AssistantAnswer) and answer.support == "unchecked"


def test_a_refusal_raises_its_typed_error_and_is_not_resent() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        detail = {"code": "RATE_LIMITED", "message": "the assistant's share is spent"}
        return httpx.Response(429, json={"detail": detail}, headers={"Retry-After": "60"})

    with pytest.raises(RateLimited):
        _collect(_agent(handler))
    assert len(sent) == 1  # an answer runs once: even a 429 is not paced and resent


def test_another_namespace_is_named_per_call() -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        assert r.headers["X-Loom-Namespace"] == "library"
        detail = {"code": "AUTH_INSUFFICIENT", "message": "no viewer"}
        return httpx.Response(403, json={"detail": detail})

    with pytest.raises(AuthInsufficient):
        _collect(_agent(handler), namespace="library")


#: A namespace a header cannot carry, made up: it holds a line break.
_UNSENDABLE_NAMESPACE = "word-a\nword-b"


async def _stream(a: Agent) -> None:
    async for _ in a.assistant.stream("q", namespace=_UNSENDABLE_NAMESPACE):
        pass


async def _ask(a: Agent) -> None:
    await a.assistant.ask("q", namespace=_UNSENDABLE_NAMESPACE)


@pytest.mark.parametrize("send", [_stream, _ask], ids=["stream", "ask"])
def test_a_namespace_a_header_cannot_carry_is_refused_naming_the_argument_and_nothing_is_sent(
    send: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the assistant sends a `namespace` a header cannot carry, or when its
    refusal names another route than the assistant's or anything but the argument, has a
    cause, or when a text of it or a log record holds a part of the namespace."""
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        asyncio.run(send(_agent(handler)))
    err = refused.value
    assert type(err) is LoomError
    assert str(err) == (
        "/v1/assistant/chat/completions: not sent: namespace must be printable ASCII text "
        "with no space at either end"
    )
    assert (err.category, err.retryable, err.status) == ("input", False, 0)
    assert err.__cause__ is None and err.__context__ is None
    assert sent == []
    lines = [frame.line or "" for frame in traceback.extract_tb(err.__traceback__)]
    assert "word-" not in "\n".join([str(err), repr(err), repr(err.args), *lines])
    assert [r.name for r in caplog.records if "word-" in r.getMessage() + repr(r.args)] == []


def test_an_error_event_after_the_text_raises_the_typed_error() -> None:
    error = {
        "code": "ASSISTANT_UPSTREAM_FAILED",
        "message": "the native provider failed",
        "status": 503,
    }
    body = _sse(_chunk("Deploys "), {"error": error})
    seen: list[Any] = []

    async def run() -> None:
        a = _agent(lambda r: httpx.Response(200, content=body))
        async for e in a.assistant.stream("q"):
            seen.append(e)

    with pytest.raises(BackendUnavailable) as caught:
        asyncio.run(run())
    assert caught.value.code == "ASSISTANT_UPSTREAM_FAILED"
    assert seen == [AssistantText("Deploys ")]


@pytest.mark.parametrize("status", [None, "busy", 0])
def test_an_error_event_without_a_readable_status_raises_as_a_503(status: Any) -> None:
    error = {
        "code": "ASSISTANT_UPSTREAM_FAILED",
        "message": "the native provider failed",
        "status": status,
    }
    body = _sse(_chunk("Deploys "), {"error": error})
    with pytest.raises(BackendUnavailable) as caught:
        _collect(_agent(lambda r: httpx.Response(200, content=body)))
    assert caught.value.status == 503


def test_an_unreadable_chunk_is_skipped_and_unreadable_usage_reads_as_0() -> None:
    body = (
        _sse(_chunk("Deploys "))[: -len(b"data: [DONE]\n\n")]
        + b"data: not json\n\n"
        + _sse(
            _chunk("freeze."),
            {
                "id": "chatcmpl-1",
                "choices": [],
                "usage": {"prompt_tokens": "many", "completion_tokens": float("inf")},
            },
        )
    )
    events = _collect(_agent(lambda r: httpx.Response(200, content=body)))
    answer = events[-1]
    assert isinstance(answer, AssistantAnswer)
    assert (answer.text, answer.prompt_tokens, answer.completion_tokens) == (
        "Deploys freeze.",
        0,
        0,
    )


def test_a_stream_that_ends_before_the_answer_began_is_an_error() -> None:
    with pytest.raises(LoomError, match="before the answer began") as cut:
        _collect(_agent(lambda r: httpx.Response(200, content=b"data: [DONE]\n\n")))
    assert (cut.value.category, cut.value.retryable) == ("dependency", False)


def test_a_connection_cut_mid_stream_is_unreachable() -> None:
    class _Cut(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield b'data: {"id": "chatcmpl-1", "choices": []}\n\n'
            raise httpx.ReadError("connection reset")

    with pytest.raises(BackendUnavailable) as caught:
        _collect(_agent(lambda r: httpx.Response(200, stream=_Cut())))
    assert caught.value.code == "NETWORK"


def test_each_read_waits_read_timeout_s() -> None:
    waits: list[float] = []

    def handler(r: httpx.Request) -> httpx.Response:
        waits.append(r.extensions["timeout"]["read"])
        return httpx.Response(200, content=ANSWER)

    _collect(_agent(handler))
    _collect(_agent(handler), read_timeout_s=5.0)
    assert waits == [300.0, 5.0]


def test_ask_returns_the_whole_answer() -> None:
    a = _agent(lambda r: httpx.Response(200, content=ANSWER))
    answer = asyncio.run(a.assistant.ask("q"))
    assert answer.text == "Deploys freeze on Fridays." and answer.citations[0].verified


def test_sync_agent_iterates_the_stream() -> None:
    with SyncAgent(
        org="acme", namespace="handbook", agent="bot", api_key="k", base_url="http://x"
    ) as sa:
        sa.transport._client = httpx.AsyncClient(
            base_url="http://x",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=ANSWER)),
        )
        events = list(sa.assistant.stream("q"))
        assert isinstance(events[-1], AssistantAnswer) and len(events) == 3
        assert sa.assistant.ask("q").run_id == "chatcmpl-1"


def test_steps_ride_the_answer_and_loom_events_yield_nothing() -> None:
    step = {
        "op": "namespace.audit",
        "ok": True,
        "origin": "host_context",
        "duration_ms": 12,
        "phase": "reading",
        "label": "Reading the audit",
    }
    failed = {
        "op": "memory.search",
        "ok": False,
        "origin": "model_tool",
        "duration_ms": 4,
        "phase": "searching",
        "label": "A search failed",
    }
    query = {
        "op": "insights.query",
        "ok": True,
        "origin": "model_tool",
        "duration_ms": 9,
        "phase": "counting",
        "label": "Running a SQL query",
        "statement": "-- doc_set a: {}\nSELECT count() FROM docs_a",
    }
    # A step as an older server sends it, with no label, is left out.
    older = {"op": "help.get", "text": "Read a page of Loom's docs", "ok": True}
    stream = _sse(
        {"object": "loom.step", "id": "", "choices": [], "steps": [step]},
        _chunk("Seven."),
        # The end of the text, before the checks: no choices, so no text.
        {"object": "loom.text_done", "id": "chatcmpl-1", "choices": []},
        {
            "object": "loom.citations",
            "id": "chatcmpl-1",
            "citations": [],
            "support": "unchecked",
            "steps": [step, failed, query, {**query, "statement": 7}, older],
            "steps_cut": True,
        },
    )

    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})

    events = _collect(_agent(handler))
    assert events[0] == AssistantText("Seven.") and len(events) == 2
    answer = events[-1]
    assert isinstance(answer, AssistantAnswer) and answer.run_id == "chatcmpl-1"
    assert answer.steps == (
        AssistantStep("namespace.audit", True, "host_context", 12, "reading", "Reading the audit"),
        AssistantStep("memory.search", False, "model_tool", 4, "searching", "A search failed"),
        AssistantStep(
            "insights.query",
            True,
            "model_tool",
            9,
            "counting",
            "Running a SQL query",
            "-- doc_set a: {}\nSELECT count() FROM docs_a",
        ),
        # A statement that is not text reads as none.
        AssistantStep("insights.query", True, "model_tool", 9, "counting", "Running a SQL query"),
    )
    assert answer.steps_cut is True


def test_an_answer_from_a_server_that_sends_no_steps_has_none() -> None:
    answer = _collect(
        _agent(
            lambda r: httpx.Response(
                200, content=ANSWER, headers={"content-type": "text/event-stream"}
            )
        )
    )[-1]
    assert isinstance(answer, AssistantAnswer)
    assert (answer.steps, answer.steps_cut) == ((), False)
    # Nor what it searched or its coverage, nor any wrap-up.
    assert (answer.searched, answer.coverage) == ((), None)
    assert (answer.wrapped_up, answer.not_checked) == (False, ())


COVERAGE = {
    "complete": False,
    "legs": [{"leg": "knowledge", "state": "partial", "reason": "fanout_limit", "hits": 0}],
    "summary": "Partly searched: documents (too many namespaces).",
}


def test_what_the_answer_searched_and_its_coverage_ride_the_answer() -> None:
    stream = _sse(
        _chunk("Nothing stored answers this."),
        {
            "object": "loom.citations",
            "id": "chatcmpl-1",
            "citations": [],
            "support": "none",
            "searched": ["team-wiki", "all sources", 3],
            "coverage": COVERAGE,
        },
    )
    answer = _collect(_agent(lambda r: httpx.Response(200, content=stream)))[-1]
    assert isinstance(answer, AssistantAnswer)
    # A string is an entry; anything else is skipped.
    assert answer.searched == ("team-wiki", "all sources")
    assert answer.coverage == COVERAGE
    hash(answer)  # the coverage mapping leaves the answer hashable


def test_an_answer_that_wrapped_up_names_what_it_did_not_check() -> None:
    stream = _sse(
        _chunk("Deploys freeze on Fridays."),
        {
            "object": "loom.citations",
            "id": "chatcmpl-1",
            "citations": [],
            "support": "unsupported",
            "wrapped_up": True,
            "not_checked": [
                {"op": "memory.search", "label": "Searching memories"},
                {"op": "knowledge.search"},
                "Searching documents",
            ],
        },
    )
    answer = _collect(_agent(lambda r: httpx.Response(200, content=stream)))[-1]
    assert isinstance(answer, AssistantAnswer)
    # An entry without a label is skipped.
    assert answer.wrapped_up is True
    assert answer.not_checked == (AssistantNotChecked("memory.search", "Searching memories"),)
    hash(answer)


def test_a_coverage_of_the_wrong_shape_reads_as_none() -> None:
    stream = _sse(_chunk("Seven."), {"object": "loom.citations", "coverage": [], "searched": "x"})
    answer = _collect(_agent(lambda r: httpx.Response(200, content=stream)))[-1]
    assert isinstance(answer, AssistantAnswer)
    assert (answer.searched, answer.coverage) == ((), None)


def test_a_loom_event_the_reader_does_not_know_yields_nothing_and_changes_nothing() -> None:
    """A server newer than the SDK may send a `loom.*` event this reader does not know,
    before, between or after the known ones: it is skipped whole, even when it carries
    text, usage or an id."""
    future = {
        "object": "loom.future",
        "id": "x",
        "model": "other",
        "choices": [{"index": 0, "delta": {"content": "never shown"}}],
        "usage": {"prompt_tokens": 99, "completion_tokens": 99},
    }
    stream = _sse(
        future,
        _chunk("Deploys freeze "),
        future,
        _chunk("on Fridays."),
        {"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}},
        {"object": "loom.text_done", "id": "chatcmpl-1", "choices": []},
        future,
        {"object": "loom.citations", "id": "chatcmpl-1", "citations": [], "support": "none"},
        future,
    )
    events = _collect(_agent(lambda r: httpx.Response(200, content=stream)))
    assert events[:2] == [AssistantText("Deploys freeze "), AssistantText("on Fridays.")]
    answer = events[-1]
    assert isinstance(answer, AssistantAnswer) and len(events) == 3
    assert answer.text == "Deploys freeze on Fridays." and answer.run_id == "chatcmpl-1"
    assert (answer.model, answer.prompt_tokens, answer.completion_tokens) == ("m", 9, 4)


# A verified document citation as the server sends it, with every display field.
SHOWN = {
    "kind": "doc",
    "text": "[doc:handbook/deploys.md § Deploys > Freeze]",
    "verified": True,
    "reason": "",
    "ref": "handbook/deploys.md",
    "anchor": "",
    "title": "Deploy handbook",
    "link": "https://wiki.example.com/handbook/deploys",
    "date": "2026-03-02T09:30:00+00:00",
    "date_kind": "modified",
    "modified_at": "2026-03-02T09:30:00+00:00",
    "created_at": "2025-11-20T14:00:00+00:00",
    "synced_at": "2026-03-04T06:00:00+00:00",
    "status": "current",
    "authority": "authoritative",
    "complete": True,
    "origin": {"page": 3},
    "namespace": "handbook",
    "source": "team-wiki",
    "source_kind": "wiki",
    "discussion": "chat",
    "topic": "#deploys",
    "tags": ["deploys", "policy"],
    "snippet": "Deploys freeze from Friday noon until Monday morning.",
    "sql_digest": "sha256:5d1c",
}


def _cited(*citations: dict[str, Any]) -> tuple[AssistantCitation, ...]:
    stream = _sse(_chunk("Seven."), {"object": "loom.citations", "citations": list(citations)})
    answer = _collect(_agent(lambda r: httpx.Response(200, content=stream)))[-1]
    assert isinstance(answer, AssistantAnswer)
    return answer.citations


def test_a_citation_carries_the_display_fields_the_server_sends() -> None:
    (cited,) = _cited(SHOWN)
    assert cited == AssistantCitation(
        "doc",
        SHOWN["text"],
        True,
        ref="handbook/deploys.md",
        title="Deploy handbook",
        link="https://wiki.example.com/handbook/deploys",
        date="2026-03-02T09:30:00+00:00",
        date_kind="modified",
        modified_at="2026-03-02T09:30:00+00:00",
        created_at="2025-11-20T14:00:00+00:00",
        synced_at="2026-03-04T06:00:00+00:00",
        status="current",
        authority="authoritative",
        complete=True,
        origin={"page": 3},
        namespace="handbook",
        source="team-wiki",
        source_kind="wiki",
        discussion="chat",
        topic="#deploys",
        tags=("deploys", "policy"),
        snippet="Deploys freeze from Friday noon until Monday morning.",
        sql_digest="sha256:5d1c",
    )


def test_a_citation_from_a_server_without_display_fields_reads_them_as_empty() -> None:
    (cited,) = _cited(
        {"kind": "doc", "text": SHOWN["text"], "verified": True, "ref": "handbook/deploys.md"}
    )
    assert cited == AssistantCitation("doc", SHOWN["text"], True, ref="handbook/deploys.md")
    assert (cited.title, cited.date_kind, cited.origin, cited.tags) == ("", "", None, ())
    assert (cited.discussion, cited.topic) == ("", "")


def test_display_fields_of_the_wrong_shape_read_as_empty() -> None:
    odd = {"origin": "page 3", "tags": "deploys", "complete": "yes", "row_count": "3"}
    (cited,) = _cited({**SHOWN, **odd})
    assert (cited.origin, cited.tags, cited.complete, cited.row_count) == (None, (), False, None)


def test_a_live_citation_carries_what_its_call_answered() -> None:
    live = {
        "kind": "live",
        "text": "[live:0123456789ab]",
        "verified": True,
        "ref": "handbook/tickets/status",
        "namespace": "handbook",
        "source": "tickets",
        "operation": "handbook/tickets/status",
        "operation_title": "Ticket status",
        "parameter_digest": "9f2c",
        "fetched_at": "2026-03-02T09:30:00Z",
        "row_count": 3,
    }
    (cited,) = _cited(live)
    assert cited == AssistantCitation(
        "live",
        live["text"],
        True,
        ref="handbook/tickets/status",
        namespace="handbook",
        source="tickets",
        operation="handbook/tickets/status",
        operation_title="Ticket status",
        parameter_digest="9f2c",
        fetched_at="2026-03-02T09:30:00Z",
        row_count=3,
    )


def test_a_citation_with_a_locator_stays_hashable() -> None:
    (cited,) = _cited(SHOWN)
    assert {cited, cited} == {cited}


def test_a_statement_citation_carries_the_document_sets_it_read() -> None:
    doc_set = {"name": "a", "predicate": "out of memory", "documents": 4, "window": None}
    (cited,) = _cited(
        {
            "kind": "sql",
            "text": "```sql\nSELECT 1\n```",
            "verified": True,
            "doc_sets": [doc_set, "a"],
        }
    )
    assert cited.doc_sets == (doc_set,)
    assert {cited, cited} == {cited}
    (older,) = _cited({"kind": "sql", "text": "```sql\nSELECT 1\n```", "verified": True})
    assert older.doc_sets == ()


# The completion an answer's `loom.done` carries, every field set.
COMPLETION = {
    "cost_usd": 0.0123,
    "cost_status": "estimated",
    "duration_ms": 4200,
    "queue_ms": 35,
    "usage": {"input": 900, "output": 120, "cache_read": 3000, "cache_write": 0, "reasoning": 40},
    "steps": 2,
    "tool_calls": 3,
    "run_id": "chatcmpl-1",
    "model": "m",
    "request_id": "req-1",
    "effort_applied": True,
    "outcome": "ok",
}
DONE = {
    "object": "loom.done",
    "id": "chatcmpl-1",
    "completion": COMPLETION,
    "ignored_args": ["loom.colour"],
}


def test_the_completion_rides_the_answer_and_its_event_yields_nothing() -> None:
    stream = _sse(
        _chunk("Seven."),
        {"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}},
        {"object": "loom.citations", "id": "chatcmpl-1", "citations": [], "support": "none"},
        DONE,
    )
    events = _collect(_agent(lambda r: httpx.Response(200, content=stream)))
    assert [type(e) for e in events] == [AssistantText, AssistantAnswer]
    answer = events[-1]
    assert isinstance(answer, AssistantAnswer)
    assert answer.completion == AssistantCompletion(
        cost_usd=0.0123,
        cost_status="estimated",
        duration_ms=4200,
        queue_ms=35,
        usage=AssistantUsage(900, 120, 3000, 0, 40),
        steps=2,
        tool_calls=3,
        run_id="chatcmpl-1",
        model="m",
        request_id="req-1",
        outcome="ok",
        effort_applied=True,
    )
    assert answer.ignored_args == ("loom.colour",)
    assert (answer.prompt_tokens, answer.completion_tokens) == (9, 4)


@pytest.mark.parametrize(
    ("withheld", "read"), [("block", "block"), ("unavailable", "unavailable"), (None, ""), (1, "")]
)
def test_the_answer_carries_why_the_outbound_screen_withheld_it(withheld: Any, read: str) -> None:
    done = DONE if withheld is None else {**DONE, "screen_withheld": withheld}
    stream = _sse(_chunk("Seven."), done)
    answer = _collect(_agent(lambda r: httpx.Response(200, content=stream)))[-1]
    assert isinstance(answer, AssistantAnswer) and answer.screen_withheld == read


def test_an_older_servers_stream_has_no_completion_and_the_same_counts() -> None:
    stream = _sse(
        _chunk("Seven."),
        {"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}},
        {"object": "loom.citations", "id": "chatcmpl-1", "citations": []},
    )
    answer = _collect(_agent(lambda r: httpx.Response(200, content=stream)))[-1]
    assert isinstance(answer, AssistantAnswer)
    assert (answer.completion, answer.ignored_args) == (None, ())
    assert (answer.prompt_tokens, answer.completion_tokens) == (9, 4)


def test_a_reader_that_folds_the_completion_as_a_chunk_keeps_its_counts() -> None:
    """The completion's figures sit under `completion`: a reader that folds the event as
    a chunk, as one older than the `loom.` events does, reads no usage from it."""
    reading = _Reading()
    _read({"id": "chatcmpl-1", "choices": [], "usage": {"prompt_tokens": 9}}, reading)
    _read({**DONE, "object": "chat.completion.chunk"}, reading)
    assert reading.prompt_tokens == 9 and "usage" not in DONE


@pytest.mark.parametrize(
    "cost", [{"cost_status": "unknown", "cost_usd": None}, {"cost_status": "later"}]
)
def test_an_unknown_cost_reads_as_none_never_0(cost: dict[str, Any]) -> None:
    reading = _Reading()
    _read({**DONE, "completion": {**COMPLETION, **cost}}, reading)
    completion = reading.answer().completion
    assert completion is not None
    assert (completion.cost_usd, completion.cost_status) == (None, "unknown")


def test_answer_chars_and_effort_are_sent_in_the_loom_object() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    _collect(_agent(handler), answer_chars=600)
    _collect(_agent(handler), answer_chars=600, effort="high")
    _collect(_agent(handler))
    asked, both, plain = (json.loads(r.content) for r in sent)
    assert asked["loom"] == {"answer_chars": 600}
    assert both["loom"] == {"answer_chars": 600, "effort": "high"}
    assert "loom" not in plain


def test_a_turn_key_is_sent_in_the_loom_object_beside_the_other_options() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    _collect(_agent(handler), turn_key="chat-42:3")
    _collect(_agent(handler), turn_key="chat-42:4", answer_chars=600)
    keyed, both = (json.loads(r.content) for r in sent)
    assert keyed["loom"] == {"turn_key": "chat-42:3"}
    assert both["loom"] == {"answer_chars": 600, "turn_key": "chat-42:4"}


@pytest.mark.parametrize("reason", ["running", "completed"])
def test_a_repeated_turn_key_raises_answer_already_started_with_its_run(reason: str) -> None:
    """Nothing ran: the caller reads the answer the run id names, and the SDK never
    resends the request."""
    sent: list[httpx.Request] = []
    run_id = "assistant-" + "b" * 32

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        detail = {
            "code": "ANSWER_ALREADY_STARTED",
            "message": f"an answer with this turn key is {reason}",
            "reason": reason,
            "run_id": run_id,
            "outcome": "duplicate",
            "category": "input",
            "retryable": False,
        }
        return httpx.Response(409, json={"detail": detail}, headers={"X-Request-Id": "rid-9"})

    with pytest.raises(AnswerAlreadyStarted) as refused:
        _collect(_agent(handler), turn_key="chat-42:3")
    assert isinstance(refused.value, PreconditionFailed)
    assert (refused.value.reason, refused.value.run_id) == (reason, run_id)
    assert refused.value.detail["outcome"] == "duplicate"
    assert len(sent) == 1


def test_the_completion_says_whether_the_turn_key_was_checked() -> None:
    for sent, read in ((True, True), (False, False), (None, None), ("yes", None)):
        reading = _Reading()
        _read({**DONE, "completion": {**COMPLETION, "turn_key_checked": sent}}, reading)
        completion = reading.answer().completion
        assert completion is not None and completion.turn_key_checked is read
    reading = _Reading()
    _read(DONE, reading)  # an older server's, or a request with no key
    completion = reading.answer().completion
    assert completion is not None and completion.turn_key_checked is None


def _sent_headers(**kw: Any) -> httpx.Headers:
    """The headers of the one request a stream with `kw` sends."""
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    _collect(_agent(handler), **kw)
    [request] = sent
    return request.headers


def test_a_request_id_is_sent_as_given_and_one_the_server_would_not_keep_is_replaced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert _sent_headers(request_id="chat-0123456789abcdef01234567")["X-Request-Id"] == (
        "chat-0123456789abcdef01234567"
    )
    with caplog.at_level(logging.WARNING, logger="loom"):
        made = _sent_headers(request_id="not a token!")["X-Request-Id"]
    assert made != "not a token!" and len(made) == 36
    assert "sending a generated id" in caplog.text and "not a token!" not in caplog.text


@pytest.mark.parametrize("case", [str, str.lower])
def test_on_behalf_of_names_the_person_and_extra_headers_never_replace_the_sdk_s_own(
    case: Callable[[str], str],
) -> None:
    spoofed = ("User-Agent", "X-Request-Id", "X-Loom-On-Behalf-Of", "X-Loom-Namespace", "Accept")
    headers = _sent_headers(
        on_behalf_of="person@example.com",
        request_id="rid-1",
        extra_headers={"X-Trace": "t-1", **{case(name): "spoof" for name in spoofed}},
    )
    # One line each: a server reads the first of two, so a second would be the caller's.
    assert all(len(headers.get_list(name)) == 1 for name in spoofed)
    assert headers["X-Loom-On-Behalf-Of"] == "person@example.com"
    assert headers["X-Trace"] == "t-1"
    assert headers["X-Request-Id"] == "rid-1"
    assert headers["X-Loom-Namespace"] == "handbook"
    assert headers["Accept"] == "text/event-stream"
    assert headers["User-Agent"].startswith("loom-")
    assert headers["Authorization"] == "Bearer k"
    assert "X-Loom-On-Behalf-Of" not in _sent_headers()


@pytest.mark.parametrize("declared", [True, False])
def test_extra_headers_never_replace_a_client_default_or_declare_session_protection(
    declared: bool,
) -> None:
    """httpx lets a request's header replace a client default: the session protection
    declaration stays the constructor's, made or not."""
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    agent = _agent(handler)
    if declared:
        agent.transport._client.headers["X-Loom-Session-Protection"] = "v1"
    agent.transport._client.headers["X-Client-Default"] = "kept"
    spoofed = {"x-loom-session-protection": "spoof", "x-client-default": "spoof"}
    _collect(agent, extra_headers=spoofed)
    [request] = sent
    declaration = request.headers.get_list("X-Loom-Session-Protection")
    assert declaration == (["v1"] if declared else [])
    assert request.headers.get_list("X-Client-Default") == ["kept"]


def test_a_stream_error_carries_the_request_id_sent_when_the_server_echoes_none() -> None:
    with pytest.raises(LoomError, match="before the answer began") as ended:
        _collect(
            _agent(lambda r: httpx.Response(200, content=b"data: [DONE]\n\n")), request_id="rid-3"
        )
    assert ended.value.request_id == "rid-3"


@pytest.mark.parametrize(
    ("extra", "named"),
    [
        ({"X-Trace": "caf\u00e9"}, "printable ASCII"),
        ({"authorization": "Bearer other"}, "cannot carry a credential"),
        ({"Authorization": "Bearer other"}, "cannot carry a credential"),
    ],
)
def test_extra_headers_a_request_cannot_carry_or_a_credential_are_refused_before_sending(
    extra: dict[str, str], named: str
) -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    with pytest.raises(LoomError) as refused:
        _collect(_agent(handler), extra_headers=extra)
    assert named in str(refused.value) and "other" not in str(refused.value)
    assert refused.value.category == "input" and refused.value.retryable is False
    assert sent == []


def test_ask_forwards_the_request_id_and_the_person() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    answer = asyncio.run(
        _agent(handler).assistant.ask(
            "When are deploys frozen?", request_id="rid-2", on_behalf_of="person@example.com"
        )
    )
    assert answer.text == "Deploys freeze on Fridays."
    [request] = sent
    assert request.headers["X-Request-Id"] == "rid-2"
    assert request.headers["X-Loom-On-Behalf-Of"] == "person@example.com"


_STEP = {
    "op": "knowledge.search",
    "ok": True,
    "origin": "host_context",
    "duration_ms": 12,
    "phase": "searching",
    "label": "Searching documents",
}
RETRIED = _sse(
    {"object": "loom.step", "id": "chatcmpl-1", "choices": [], "steps": [_STEP]},
    _chunk("Deploys freeze on Mondays [doc:x]."),
    {"object": "loom.text_retry", "id": "chatcmpl-1", "choices": []},
    _chunk("Deploys freeze on Fridays."),
    {"object": "loom.text_done", "id": "chatcmpl-1", "choices": []},
    {"object": "loom.citations", "id": "chatcmpl-1", "citations": [], "support": "unchecked"},
)


def _retried(r: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=RETRIED)


def test_a_text_retry_leaves_the_answer_with_the_corrected_text_only() -> None:
    events = _collect(_agent(_retried))
    # Without progress the stream yields text pieces and the answer, as it always did.
    assert events[:2] == [
        AssistantText("Deploys freeze on Mondays [doc:x]."),
        AssistantText("Deploys freeze on Fridays."),
    ]
    assert len(events) == 3
    answer = events[-1]
    assert isinstance(answer, AssistantAnswer) and answer.text == "Deploys freeze on Fridays."


def test_progress_yields_each_step_event_and_the_retry_in_stream_order() -> None:
    events = _collect(_agent(_retried), progress=True)
    assert events[:4] == [
        AssistantProgress(
            (
                AssistantStep(
                    "knowledge.search", True, "host_context", 12, "searching", "Searching documents"
                ),
            )
        ),
        AssistantText("Deploys freeze on Mondays [doc:x]."),
        AssistantTextRetry(),
        AssistantText("Deploys freeze on Fridays."),
    ]
    assert len(events) == 5
    answer = events[-1]
    assert isinstance(answer, AssistantAnswer) and answer.text == "Deploys freeze on Fridays."


def test_history_labels_and_the_history_budget_are_sent_and_history_used_is_read() -> None:
    sent: list[httpx.Request] = []
    used = {"read": 3, "left_out": 2, "cut": 1}
    stream = _sse(_chunk("Seven."), {"object": "loom.citations", "history_used": used})

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=stream)

    history = [
        {"role": "user", "content": "hi", "name": "Ada", "speaker": "person"},
        {"role": "assistant", "content": "Hello.", "speaker": "assistant"},
    ]
    answer = _collect(_agent(handler), history=history, history_budget_chars=5_000)[-1]
    assert isinstance(answer, AssistantAnswer)
    assert answer.history_used == AssistantHistoryUsed(read=3, left_out=2, cut=1)
    (r,) = sent
    body = json.loads(r.content)
    assert body["messages"][:2] == history
    assert body["loom"] == {"history_budget_chars": 5_000}
    # A server that predates fitting sends no counts.
    older = _collect(_agent(lambda r: httpx.Response(200, content=ANSWER)))[-1]
    assert isinstance(older, AssistantAnswer) and older.history_used is None


def test_an_older_servers_completion_reads_no_effort_applied() -> None:
    reading = _Reading()
    older = {k: v for k, v in COMPLETION.items() if k != "effort_applied"}
    _read({**DONE, "completion": older}, reading)
    completion = reading.answer().completion
    assert completion is not None and completion.effort_applied is False


DECISION = {
    "origin": "meeting",
    "source_title": "Weekly planning",
    "speaker": "Ana Diaz",
    "said_at": "2026-03-04T10:12:34+00:00",
    "offset_ms": 754000,
    "recording_file": 0,
    "decision_maker": "Ana Diaz",
    "decision_maker_basis": "stated",
    "decision_maker_resolved": True,
    "owner": "Bo Chen",
    "owner_basis": "field",
    "owner_resolved": False,
    "version": "7",
    "line": (
        'Decision, meeting: Weekly planning, said by "Ana Diaz" on 4 Mar 2026 (at 12:34); '
        'decided by Ana Diaz; owner "Bo Chen" (unconfirmed)'
    ),
}


def test_a_decision_citation_carries_the_decision_the_server_sends_and_stays_hashable() -> None:
    sent = {"kind": "memory", "text": "[memory:decision:0a1b@v7]", "verified": True}
    decided, plain, odd = _cited(
        {**sent, "decision": DECISION}, sent, {**sent, "decision": "a decision"}
    )
    assert decided.decision == DECISION
    assert plain.decision is None and odd.decision is None
    assert {decided, decided} == {decided}


def _over_set(**echo: Any) -> bytes:
    """An answer whose last event echoes `echo`, what it read."""
    event = {"object": "loom.citations", "id": "chatcmpl-1", "citations": [], **echo}
    return _sse(_chunk("Seven."), event)


def test_the_named_namespaces_and_audience_ride_the_loom_object_and_come_back() -> None:
    sent: list[httpx.Request] = []
    echo = {"namespaces_read": ["handbook", "docs"], "namespaces_unread_count": 1}

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=_over_set(**echo, audience="group:support"))

    a = _agent(handler)
    answer = _collect(a, namespaces=["docs", "elsewhere"], audience="group:support")[-1]
    assert json.loads(sent[0].content)["loom"] == {
        "namespaces": ["docs", "elsewhere"],
        "audience": "group:support",
    }
    # The audience rides the header too.
    assert sent[0].headers["X-Loom-Audience"] == "group:support"
    assert answer.namespaces_read == ("handbook", "docs")
    assert (answer.namespaces_unread_count, answer.audience) == (1, "group:support")
    # Nothing named: no `loom` object nor audience header, and the answer still says what
    # it read.
    sent.clear()
    plain = asyncio.run(a.assistant.ask("q"))
    assert "loom" not in json.loads(sent[0].content)
    assert "X-Loom-Audience" not in sent[0].headers
    assert (plain.namespaces_read, plain.audience) == (("handbook", "docs"), "group:support")


def test_a_server_that_refuses_the_audience_header_answers_no_text() -> None:
    """A server a release behind skips the `loom` object but reads the audience header,
    and refuses it before the answer starts: no text is written for the caller alone."""
    refusal = {
        "code": "AUTH_INSUFFICIENT",
        "message": "this server does not answer the assistant under an audience yet",
        "reason": "assistant_audience_unsupported",
    }

    def handler(r: httpx.Request) -> httpx.Response:
        if r.headers.get("X-Loom-Audience"):
            return httpx.Response(403, json={"detail": refusal})
        return httpx.Response(200, content=_over_set())

    with pytest.raises(AuthInsufficient) as refused:
        _collect(_agent(handler), audience="public")
    assert refused.value.detail["reason"] == "assistant_audience_unsupported"


def test_an_audience_no_header_can_carry_is_refused_unsent() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=_over_set(audience="user:zoë@example.com"))

    with pytest.raises(LoomError) as refused:
        _collect(_agent(handler), audience="user:zoë@example.com")
    assert "audience must be printable ASCII" in str(refused.value) and sent == []


def test_live_false_rides_the_loom_object_and_its_echo_comes_back() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=_over_set(live=False))

    answer = _collect(_agent(handler), live=False)[-1]
    assert json.loads(sent[0].content)["loom"] == {"live": False}
    assert answer.live is False


@pytest.mark.parametrize(
    ("kw", "echo", "unapplied"),
    [
        ({"namespaces": ["docs"]}, {}, ("namespaces",)),
        ({"audience": "public"}, {"namespaces_read": ["handbook"]}, ("audience",)),
        ({"namespaces": ["docs"], "audience": "public"}, {}, ("namespaces", "audience")),
        ({"live": False}, {"namespaces_read": ["handbook"]}, ("live",)),
    ],
)
def test_a_server_that_did_not_apply_what_was_named_raises_in_place_of_the_answer(
    kw: dict[str, Any], echo: dict[str, Any], unapplied: tuple[str, ...]
) -> None:
    seen: list[Any] = []

    async def run() -> None:
        a = _agent(lambda r: httpx.Response(200, content=_over_set(**echo)))
        async for event in a.assistant.stream("q", **kw):
            seen.append(event)

    with pytest.raises(NotAppliedError) as refused:
        asyncio.run(run())
    assert refused.value.fields == unapplied and not refused.value.stored
    assert seen == [AssistantText("Seven.")]


@pytest.mark.parametrize(
    ("fields", "recorded", "chars"),
    [
        ({}, None, 0),  # a server that predates answer feedback says nothing
        ({"feedback_recorded": False, "feedback_note_chars": 0}, False, 0),
        ({"feedback_recorded": True, "feedback_note_chars": 2000}, True, 2000),
        ({"feedback_recorded": "yes", "feedback_note_chars": "many"}, None, 0),
    ],
)
def test_the_completion_says_whether_the_run_takes_a_label(
    fields: dict[str, Any], recorded: bool | None, chars: int
) -> None:
    reading = _Reading()
    _read({**DONE, "completion": {**COMPLETION, **fields}}, reading)
    completion = reading.answer().completion
    assert completion is not None
    assert (completion.feedback_recorded, completion.feedback_note_chars) == (recorded, chars)


def test_feedback_posts_the_label_for_the_agents_org() -> None:
    sent: list[httpx.Request] = []
    stored = {
        "run_id": "assistant-" + "a" * 32,
        "label": "wrong",
        "labeler_kind": "person",
        "recorded_at": "2026-03-01T12:00:00",
    }

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, json=stored)

    a = _agent(handler)
    run_id = stored["run_id"]
    assert asyncio.run(a.assistant.feedback(run_id, "wrong", note="Off by a week.")) == stored
    asyncio.run(a.assistant.feedback(run_id, "correct"))
    assert [r.url.path for r in sent] == ["/v1/assistant.feedback.submit"] * 2
    assert [json.loads(r.content) for r in sent] == [
        {"org": "acme", "run_id": run_id, "label": "wrong", "note": "Off by a week."},
        {"org": "acme", "run_id": run_id, "label": "correct"},
    ]


CHART = {
    "title": "Documents per month",
    "mark": "bar",
    "x": "month",
    "y": "n",
    "color": None,
    "receipt": "sha256:" + "ab" * 32 + "/40",
    "points": 2,
    "lower_bound": False,
    "spec": {"mark": {"type": "bar"}, "data": {"values": [{"x": "2026-01", "y": 4}]}},
}


def test_chart_events_fold_into_the_answer_and_its_dropped_charts_are_read() -> None:
    dropped = {"title": "Per author", "reason": "missing_column"}
    stream = _sse(
        _chunk("Seven."),
        {"object": "loom.text_done", "id": "chatcmpl-1", "choices": []},
        {"object": "loom.chart", "id": "chatcmpl-1", "choices": [], "chart": CHART},
        # A malformed chart is skipped.
        {"object": "loom.chart", "id": "chatcmpl-1", "choices": [], "chart": {"title": 3}},
        {"object": "loom.citations", "id": "chatcmpl-1", "charts_dropped": [dropped]},
    )
    events = _collect(_agent(lambda r: httpx.Response(200, content=stream)))
    assert events[:-1] == [AssistantText("Seven.")]
    answer = events[-1]
    assert answer.text == "Seven."
    assert answer.charts == (AssistantChart(**CHART),)
    assert answer.charts_dropped == (ChartDropped("Per author", "missing_column"),)
    # Hashable, as the answer's other fields are, whatever its spec holds.
    assert hash(answer.charts[0]) == hash(AssistantChart(**CHART))


def test_an_older_servers_answer_has_no_charts() -> None:
    (_, answer) = _collect(_agent(lambda r: httpx.Response(200, content=ANSWER)))[-2:]
    assert (answer.charts, answer.charts_dropped) == ((), ())


def test_charts_false_rides_the_loom_object_and_true_is_the_default_left_unsent() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    _collect(_agent(handler), charts=False)
    _collect(_agent(handler), charts=True)
    assert json.loads(sent[0].content)["loom"] == {"charts": False}
    assert "loom" not in json.loads(sent[1].content)


QUOTE = "Deploys freeze from Friday noon until Monday morning."
QUOTED = {
    "kind": "doc",
    "text": f'[doc:handbook/deploys.md § Freeze | "{QUOTE}"]',
    "verified": True,
    "ref": "handbook/deploys.md",
    "quote": QUOTE,
}


def test_a_citation_carries_its_quote() -> None:
    (cited,) = _cited(QUOTED)
    assert cited == AssistantCitation(
        "doc", QUOTED["text"], True, ref="handbook/deploys.md", quote=QUOTE
    )
    (plain,) = _cited({"kind": "doc", "text": "[doc:a.md]", "verified": True})
    assert plain.quote == ""


def test_the_citation_options_ride_the_loom_object_only_when_set() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(
            200, content=_sse(_chunk("Seven."), {"object": "loom.citations", "citations": [QUOTED]})
        )

    a = _agent(handler)
    _collect(a, citation_retry=True, require_quotes=True)
    assert json.loads(sent[0].content)["loom"] == {"citation_retry": True, "require_quotes": True}
    sent.clear()
    asyncio.run(a.assistant.ask("q", citation_retry=True))
    assert json.loads(sent[0].content)["loom"] == {"citation_retry": True}
    sent.clear()
    # Both are off by default: the server runs no correction turn and asks for no quote.
    asyncio.run(a.assistant.ask("q"))
    assert "loom" not in json.loads(sent[0].content)


def test_a_quoteless_citation_under_require_quotes_shows_the_option_was_not_applied() -> None:
    quoteless = {k: v for k, v in QUOTED.items() if k != "quote"}
    stream = _sse(_chunk("Seven."), {"object": "loom.citations", "citations": [quoteless]})
    with pytest.raises(NotAppliedError) as refused:
        _collect(_agent(lambda r: httpx.Response(200, content=stream)), require_quotes=True)
    assert refused.value.fields == ("require_quotes",)
    # A help citation takes no quote, and without the option nothing is checked.
    helped = _sse(_chunk("Seven."), {"object": "loom.citations", "citations": [CITED[1]]})
    assert isinstance(
        _collect(_agent(lambda r: httpx.Response(200, content=helped)), require_quotes=True)[-1],
        AssistantAnswer,
    )
    assert isinstance(
        _collect(_agent(lambda r: httpx.Response(200, content=stream)))[-1], AssistantAnswer
    )


CHOICES = {
    "question": "Which environment do you mean?",
    "choices": [
        {"label": "Production", "value": "How many deploys failed in production last week?"},
        {"label": "Staging", "value": "How many deploys failed in staging last week?"},
    ],
    "recommended": 1,
}


def _asked(clarification: Any) -> bytes:
    return _sse(
        _chunk("Which environment do you mean?\n\n1. Production\n2. Staging (recommended)"),
        {
            "object": "loom.citations",
            "id": "chatcmpl-1",
            "citations": [],
            "support": "none",
            "clarification": clarification,
        },
    )


def test_an_answer_that_asks_which_reading_is_meant_carries_its_choices() -> None:
    answer = _collect(_agent(lambda r: httpx.Response(200, content=_asked(CHOICES))))[-1]
    assert answer.clarification == AssistantClarification(
        "Which environment do you mean?",
        (
            AssistantChoice("Production", "How many deploys failed in production last week?"),
            AssistantChoice("Staging", "How many deploys failed in staging last week?"),
        ),
        1,
    )
    assert answer.text.startswith("Which environment do you mean?") and answer.citations == ()
    # An answer, and a server that predates the option, carry none.
    assert _collect(_agent(lambda r: httpx.Response(200, content=ANSWER)))[-1].clarification is None


@pytest.mark.parametrize(
    "malformed",
    [
        "Production or staging?",
        {**CHOICES, "question": 3},
        {**CHOICES, "choices": []},
        {**CHOICES, "choices": "Production"},
        {**CHOICES, "choices": [{"label": "Production"}, CHOICES["choices"][1]]},
        {**CHOICES, "recommended": 2},
        {**CHOICES, "recommended": -1},
        {**CHOICES, "recommended": True},
        {**CHOICES, "recommended": "1"},
    ],
)
def test_a_malformed_clarification_reads_as_none_and_the_answer_stays(malformed: Any) -> None:
    answer = _collect(_agent(lambda r: httpx.Response(200, content=_asked(malformed))))[-1]
    assert isinstance(answer, AssistantAnswer) and answer.clarification is None
    assert answer.text.startswith("Which environment do you mean?")


def test_clarify_rides_the_loom_object_only_when_set() -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, content=ANSWER)

    a = _agent(handler)
    _collect(a, clarify=True)
    _collect(a, clarify=False)
    asyncio.run(a.assistant.ask("q", clarify=True))
    assert json.loads(sent[0].content)["loom"] == {"clarify": True}
    assert "loom" not in json.loads(sent[1].content)
    assert json.loads(sent[2].content)["loom"] == {"clarify": True}
