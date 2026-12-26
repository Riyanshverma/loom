"""One assistant answer played offline: a model whose turns are listed (`ScriptedModel`),
and `run_answer`, which streams an answer through the runtime as the chat route does and
returns the events its client reads; `whole_response` is the chat route's whole response
for such an answer. A turn can replay a provider stream with citations through the
route's own parser, against the search results the answer's request sent. `tool_call`
makes one call through an answer's tools without the loop around it. `citations_of`
checks a text's citations as the answer's check does, and `passing_check` is the check of
a test that runs `agent.run` itself."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from server.assistant.api.models import NO_OPTIONS, AskOptions, AssistantCitation, AssistantMessage
from server.assistant.app import evidence, routes, runtime, tools
from server.assistant.domain.answer_set import AnswerSet
from server.auth import audience_label, reach
from server.core.errors import LoomServerError
from server.llm import agent as model
from server.llm import agent_http
from server.llm.billing import Usage
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time


@dataclass(frozen=True)
class Labelled:
    """A tool's structured `result` with the label the MCP transport sends beside it, its
    `_meta.ifc` (`server.core.ifc.result_label`). `refined`: the namespaces whose
    `labelled` label the read refined for the answer's audience, noted as such a read
    notes them (`audience_label.note_refined_labelled`)."""

    result: dict[str, Any]
    ifc: dict[str, Any]
    refined: frozenset[str] = frozenset()


def unlabelled(
    request: Callable[..., Awaitable[tools.Reply]],
) -> Callable[..., Awaitable[tools.LabelledReply]]:
    """A stand-in for `tools.Tools._request` that answers what `request` replies with
    no result label, as an op that labels no item answers."""

    async def answered(self: tools.Tools, *args: Any) -> tools.LabelledReply:
        return await request(self, *args), None

    return answered


# What a tool call answers: its structured result, labelled or not, or the response the
# transport sends.
ToolAnswer = Callable[[str, dict[str, Any]], "dict[str, Any] | Labelled | Response"]
# The org and namespace every answer `run_answer` streams is asked in.
ORG, NAMESPACE = "acme", "acme-handbook"
# What a read the host makes for itself (`tools.Tools.read_op`) answers, by its op and
# body: the op's answer, or the response the route sends.
ReadAnswer = Callable[[str, dict[str, Any]], "dict[str, Any] | Response"]


@dataclass
class Turn:
    """One model turn: answer text, or tool calls as `(tool, arguments)` after any `text`
    streamed before them, or `frames`, a provider stream with citations, after `stall`
    seconds; `raise_` is raised before anything streams."""

    text: str = ""
    calls: Sequence[tuple[str, Mapping[str, Any]]] = ()
    raise_: BaseException | None = None
    usage: Usage = field(default_factory=lambda: Usage(100, 10))
    stall: float = 0.0
    frames: Sequence[Mapping[str, Any]] = ()


class ScriptedModel:
    """A `server.llm.agent.AgentModel` that plays its turns in order, one per request; a
    request past its last turn fails the test."""

    def __init__(self, turns: Sequence[Turn | str]) -> None:
        self.turns = [Turn(text=t) if isinstance(t, str) else t for t in turns]
        self.requests: list[list[dict[str, Any]]] = []
        # The names of the tools each request offered.
        self.offered: list[list[str]] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        del max_tokens
        self.requests.append(messages)
        self.offered.append([t["function"]["name"] for t in tools])
        # Not an IndexError: the model turn reads that as a frame its route cannot read,
        # which a correction turn survives, so an unplanned turn would pass unseen.
        if len(self.requests) > len(self.turns):
            raise AssertionError(f"no scripted turn {len(self.requests)}")
        step = self.turns[len(self.requests) - 1]
        if step.stall:
            await asyncio.sleep(step.stall)
        if step.raise_ is not None:
            raise step.raise_
        if step.frames:
            # The route's parser, against the results the request's rendering sends.
            results: list[model.SearchResult] = []
            agent_http.anthropic_messages(messages, results)
            parser = agent_http.AnthropicStream(turn, results)
            turn.mark_sent()
            for frame in step.frames:
                if text := parser.feed(dict(frame)):
                    turn.text += text
                    yield text
            parser.finish()
            return
        turn.mark_sent()
        turn.usage_complete = True
        turn.usage = step.usage
        if step.calls:
            if step.text:
                turn.text = step.text
                yield step.text
            turn.stop = "tool_calls"
            turn.calls = [
                model.ToolCall(f"call-{len(self.requests)}-{i}", name, json.dumps(dict(args)))
                for i, (name, args) in enumerate(step.calls)
            ]
            return
        turn.text, turn.stop = step.text, "stop"
        yield step.text


def citations_of(
    text: str,
    receipts: Sequence[tools.Receipt],
    spans: Sequence[model.CitationSpan] = (),
    *,
    require_quotes: bool = False,
) -> list[AssistantCitation]:
    """`text`'s citations as the answer's check marks them against `receipts` and the
    provider citation `spans`."""
    checked = evidence.check(text, receipts, spans, unknown_names=[], require_quotes=require_quotes)
    return checked.citations


async def passing_check(_text: str) -> evidence.Checked:
    """A check every text passes."""
    return evidence.Checked(citations=[], failures=[], unknown_names=[], receipts=())


def _no_results(_name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"results": []}


def _mcp(answer: ToolAnswer, reads: ReadAnswer | None = None) -> Starlette:
    """The MCP endpoint an answer's tool calls reach (`tools.Tools._request`), answering
    each call with `answer`, and with `reads` the `/v1/<op>` route the host's own reads
    reach; without it they are not found, so an answer reads no catalogue."""

    async def call(request: Request) -> Response:
        body = await request.json()
        params = body["params"]
        got = answer(params["name"], params["arguments"])
        if isinstance(got, Response):
            return got
        if isinstance(got, Labelled):
            audience_label.note_refined_labelled(got.refined)
            result = {"content": [], "structuredContent": got.result, "_meta": {"ifc": got.ifc}}
        else:
            result = {"content": [], "structuredContent": got}
        return JSONResponse({"jsonrpc": "2.0", "id": body["id"], "result": result})

    async def read(request: Request) -> Response:
        assert reads is not None
        got = reads(request.path_params["op"], await request.json())
        return got if isinstance(got, Response) else JSONResponse(got)

    served = [Route("/mcp", call, methods=["POST"])]
    if reads is not None:
        served.append(Route("/v1/{op}", read, methods=["POST"]))
    return Starlette(routes=served)


def _event(chunk: bytes) -> Any:
    data = chunk.decode().removeprefix("data: ").strip()
    return data if data == "[DONE]" else json.loads(data)


def run_answer(
    monkeypatch: pytest.MonkeyPatch,
    question: str,
    *,
    turns: Sequence[Turn | str] | None = None,
    agent_model: model.AgentModel | None = None,
    tools_answer: ToolAnswer = _no_results,
    reads: ReadAnswer | None = None,
    progress: bool = False,
    clock: ManualClock | None = None,
    search_results: bool = False,
    options: AskOptions = NO_OPTIONS,
    ticket: runtime.Ticket | None = None,
    answer_set: AnswerSet | None = None,
    answer_reach: reach.Reach | None = None,
    history: Sequence[Mapping[str, Any]] = (),
    **overrides: Any,
) -> tuple[runtime.Answer, list[Any]]:
    """Stream one answer to `question` through the runtime: the model plays `turns`, or
    `agent_model`, given instead of them, answers its requests, each tool call is answered by
    `tools_answer` behind the MCP transport's own bounds, each read the host makes for
    itself by `reads` (none is found without it), and `overrides` are settings. The spend
    gate admits every call. With `progress`, it streams its steps as the streamed chat
    route does. With `clock`, the answer's loop runs on it (`idle_time`): a turn's stall
    and the answer's deadline move that clock alone. With `search_results`, the scripted
    route sends document reads as search results, as a route of `SEARCH_RESULT_PROVIDERS`
    does. `options` are the request's, `ticket` the admitted answer's (by default one of
    its own over `answer_set`, its home namespace first, or `acme-handbook` alone, under
    the request's reach `answer_reach`), and `history` the messages sent before the
    question. Returns the answer and the events a client reads, decoded, a failure ending
    them as the route's error event."""
    if (turns is None) == (agent_model is None):
        raise TypeError("run_answer takes turns or agent_model, one of them")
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
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    if search_results:
        providers = frozenset({settings.assistant_provider})
        monkeypatch.setattr(model, "SEARCH_RESULT_PROVIDERS", providers)

    async def affordable(*_: Any) -> None:
        return None

    scripted = agent_model if turns is None else ScriptedModel(turns)
    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(model, "model_for", lambda *_: scripted)
    monkeypatch.setattr(tools, "_app", _mcp(tools_answer, reads))

    # Each earlier message as the chat route validates it.
    earlier = [AssistantMessage.model_validate(m).model_dump() for m in history]

    read = answer_set or AnswerSet(NAMESPACE, (NAMESPACE,))

    async def answer() -> tuple[runtime.Answer, list[Any]]:
        admitted = ticket or runtime.Ticket(
            ORG,
            read.home,
            "answer-token",
            1,
            "viewer",
            read,
            reader_digest="reader",
            answer_reach=answer_reach,
        )
        answered = runtime.Answer(admitted.answer_set)
        events: list[Any] = []
        loop = asyncio.get_running_loop()
        with idle_time(loop, clock) if clock else contextlib.nullcontext():
            try:
                async for chunk in runtime.stream(
                    admitted,
                    [*earlier, {"role": "user", "content": question}],
                    answered,
                    progress=progress,
                    options=options,
                ):
                    events.append(_event(chunk))
            except LoomServerError as e:
                events.append(_event(runtime.error_event(e)))
        return answered, events

    return asyncio.run(answer())


def whole_response(answer: runtime.Answer, request_id: str = "<request_id>") -> JSONResponse:
    """The chat route's whole response for `answer`, one `run_answer` ran without
    `progress`, under `request_id`."""

    async def ended() -> AsyncIterator[bytes]:
        for chunk in ():
            yield chunk

    async def close(_error: BaseException | None) -> None:
        return None

    held = SimpleNamespace(answer=answer, close=close, row=SimpleNamespace(request_id=request_id))
    return asyncio.run(routes._whole(ended(), held))  # type: ignore[arg-type]


# The ids `tool_call` gives calls that name none, distinct for calls made at once.
_CALL_IDS = itertools.count(1)


async def tool_call(
    native: tools.Tools, name: str, raw: dict[str, Any], *, origin: str, call_id: str = ""
) -> tools.CallRecord:
    """One call through `native`: checked (`Tools.prepare`), sent as it was prepared when
    it passes, without the answer loop's spend checks, then committed."""
    call_id = call_id or f"{origin}-{next(_CALL_IDS)}"
    prepared = native.prepare(call_id, name, raw, origin=origin, wrapped=False)
    record = prepared if isinstance(prepared, tools.CallRecord) else await native.dispatch(prepared)
    native.commit([record])
    return record
