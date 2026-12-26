"""Streaming model contract for a bounded tool loop, separate from one-shot synthesis."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, ClassVar, Final, Protocol

from server.core import request_tail, shielded
from server.core.errors import AssistantUpstreamError
from server.core.quotes import quote_in
from server.llm import traits
from server.llm.billing import Usage
from server.settings import settings


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str

    def wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": self.arguments,
            },
        }


@dataclass(frozen=True)
class SearchResult:
    """One document a read returned, sent as a provider search-result block with citations
    enabled. The caller builds it from a tool receipt; the route only renders it and
    resolves the provider's citation spans against it."""

    source: str  # the document's address
    title: str  # its title, else its address
    blocks: tuple[str, ...]  # the read text, split: "".join(blocks) is the text read
    marker: str  # the caller's citation of this document, written where a span cites it

    def quoted(self, start: int, end: int, quote: str) -> str | None:
        """The text of blocks `start` to `end` (exclusive) when they exist and hold `quote`
        (`quote_in`); else None."""
        if not 0 <= start < end <= len(self.blocks):
            return None
        text = "".join(self.blocks[start:end])
        return text if quote_in(quote, text) else None


@dataclass(frozen=True)
class CitationSpan:
    """One citation the provider attached to answer text: the blocks of one search result
    it says the text rests on, and the text it quotes from them. Unchecked: the caller
    checks it against the result before an answer shows it."""

    result: SearchResult | None  # None: the index names no result of the request
    source: str  # the result's address, as the provider returned it
    cited_text: str
    start_block: int
    end_block: int  # exclusive


@dataclass
class Turn:
    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    usage: Usage | None = None
    stop: str = ""
    # When the request was sent (`time.time_ns()`, the start of its span); 0 until then.
    sent_ns: int = 0
    usage_complete: bool = False
    vertex_parts: list[dict[str, Any]] | None = None
    citations: list[CitationSpan] = field(default_factory=list)
    # Ask the provider for text alone this turn: the tool list is still sent unchanged,
    # so its cached prefix holds. A route with no such choice sends the request as it is.
    tools_off: bool = False
    # The reasoning effort to ask for ('' for none), and the one the request carried ('' when
    # the route sends none or the model refused the field).
    effort: str = ""
    effort_sent: str = ""
    # The thinking to ask for ('' for none, 'adaptive'), on a route of `THINKING_PROVIDERS`.
    thinking: str = ""
    # Ask the provider to clear old tool results from its context (`CLEARING_PROVIDERS`).
    clear_tool_results: bool = False
    # A turn that reasoned: its reasoning blocks as the provider sent them and the place of
    # each tool call among them (`{"type": "tool_use", "id": ...}`), in order, which the
    # next request sends back with the reasoning unchanged. Never shown, stored or logged.
    provider_blocks: list[dict[str, Any]] | None = field(default=None, repr=False)
    # Called once, when the provider begins this turn's response (`streaming`).
    on_stream: Callable[[], None] | None = field(default=None, repr=False)

    def streaming(self) -> None:
        """The provider began this turn's response, so a prefix the request marked is now
        cached: wake the answers waiting to read it. Every route calls it right after its
        response's status check; a second call does nothing."""
        callback, self.on_stream = self.on_stream, None
        if callback is not None:
            callback()

    @property
    def sent(self) -> bool:
        return self.sent_ns > 0

    def mark_sent(self) -> None:
        self.sent_ns = time.time_ns()

    def reported_usage(self) -> Usage | None:
        if self.usage_complete and self.usage is not None and self.usage.total_input > 0:
            return self.usage
        return None

    def check(self) -> None:
        if self.reported_usage() is None:
            raise AssistantUpstreamError(
                "the model ended without complete usage", reason="model_failed"
            )
        if self.stop not in ("stop", "tool_calls"):
            raise AssistantUpstreamError(
                "the model refused or cut the answer", reason="model_failed"
            )
        if bool(self.calls) != (self.stop == "tool_calls"):
            raise AssistantUpstreamError(
                "the model's tool frame is incomplete", reason="model_failed"
            )
        if not self.calls and not self.text.strip():
            raise AssistantUpstreamError("the model returned no answer", reason="model_failed")
        ids = [call.id for call in self.calls]
        if len(set(ids)) != len(ids) or any(not i for i in ids):
            raise AssistantUpstreamError(
                "the model repeated or omitted a tool call id", reason="model_failed"
            )


def cache_marker(model: str) -> dict[str, str] | None:
    """The marker a route that takes explicit markers puts on the answer loop's stable
    prefix, or None when caching is off. It asks for `1h` only when the setting does and the
    model has not refused the field; `5m` is the provider's default, sent as no ttl."""
    if not settings.assistant_prompt_cache:
        return None
    marker = {"type": "ephemeral"}
    if (
        settings.assistant_prompt_cache_ttl == "1h"
        and traits.CACHE_TTL_FIELD not in traits.traits(model).refused
    ):
        marker["ttl"] = "1h"
    return marker


# The providers whose route puts `cache_marker` on its requests. Every other route sends
# none: its provider caches a stable prefix by itself, for as long as it chooses.
CACHE_MARKER_PROVIDERS: Final = frozenset({"anthropic", "bedrock"})


# The providers whose route sends a tool message's `search_results` as search-result
# blocks with citations enabled, and fills `Turn.citations`. Every other route sends each
# tool result as text, and its tool messages carry no `search_results`.
SEARCH_RESULT_PROVIDERS: Final = frozenset({"anthropic"})


# The providers whose route asks the provider to clear old tool results when
# `Turn.clear_tool_results` is set. Every other route sends its requests as they are.
CLEARING_PROVIDERS: Final = frozenset({"anthropic"})


# The providers whose route sends `Turn.effort` in the provider's own field and sets
# `Turn.effort_sent`. Every other route sends no effort, and a deployment default effort
# on one refuses the assistant (`effort_unsupported`).
EFFORT_PROVIDERS: Final = frozenset({"anthropic", "openai"})


# The providers whose route sends `Turn.thinking` as the provider's `thinking` field: the
# request's own on the anthropic route, `additionalModelRequestFields.thinking` on the
# bedrock route. Every other route sends none.
THINKING_PROVIDERS: Final = frozenset({"anthropic", "bedrock"})


class AgentModel(Protocol):
    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: Turn,
    ) -> AsyncGenerator[str]: ...


@asynccontextmanager
async def model_stream(client: Any, *args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
    """Close the provider response despite repeated cancellation before accounting."""
    context = client.stream(*args, **kwargs)
    response = await context.__aenter__()
    try:
        yield response
    finally:

        async def closed() -> None:
            async with asyncio.timeout(request_tail.REQUIRED_STEP_TIMEOUT_S):
                await context.__aexit__(None, None, None)

        await shielded.to_its_end(closed(), name="assistant.model.response")


def count(raw: Any) -> int:
    if type(raw) is not int or raw < 0:
        raise AssistantUpstreamError("the model returned invalid usage", reason="model_failed")
    return raw


async def sse(response: Any) -> AsyncGenerator[dict[str, Any] | None]:
    """Bound every frame before parsing; None is the explicit OpenAI terminal marker."""
    # aiter_bytes can buffer an unbounded line; consume bounded network chunks instead.
    pending = b""
    async for chunk in response.aiter_bytes():
        pending += chunk
        if len(pending) > 262144:
            raise AssistantUpstreamError(
                "the model returned an oversized stream frame", reason="model_failed"
            )
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                yield None
                continue
            try:
                frame = json.loads(data)
            except (ValueError, UnicodeError) as e:
                raise AssistantUpstreamError(
                    "the model returned a malformed stream frame", reason="model_failed"
                ) from e
            if not isinstance(frame, dict) or frame.get("error"):
                raise AssistantUpstreamError(
                    "the model returned a stream error", reason="model_failed"
                )
            yield frame
    if pending.strip():
        raise AssistantUpstreamError("the model stream ended inside a frame", reason="model_failed")


# What the fake route answers every question with: the abstention sentence, and no tool call.
FAKE_ANSWER: Final = "Nothing stored in Loom answers this."


class FakeAgentModel:
    """An explicit, deterministic offline route; never a missing-key fallback."""

    # The module that reports this client's usage (usage meter); "": it sends no provider
    # request.
    usage_reporter: ClassVar[str] = ""

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: Turn,
    ) -> AsyncGenerator[str]:
        del tools, max_tokens
        turn.mark_sent()
        turn.text = FAKE_ANSWER
        turn.usage = Usage(input=len(json.dumps(messages).encode()), output=10)
        turn.usage_complete = True
        turn.stop = "stop"
        yield turn.text


def model_for(provider: str, model: str) -> AgentModel:
    if provider == "fake":
        return FakeAgentModel()
    if provider in ("openai", "anthropic", "local"):
        from server.llm.agent_http import HTTPAgentModel

        return HTTPAgentModel(provider, model)
    if provider == "bedrock":
        from server.llm.agent_bedrock import BedrockAgentModel

        return BedrockAgentModel(model)
    if provider == "vertex":
        from server.llm.agent_vertex import VertexAgentModel

        return VertexAgentModel(model)
    raise ValueError("unsupported assistant provider")
