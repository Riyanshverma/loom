"""Bedrock Converse streaming over the same guarded HTTP pool as other models."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import Any, ClassVar, Final

from server.clients import bedrock
from server.clients._http import get_model_client, refuse_off_gateway
from server.core import request_tail, shielded
from server.core.errors import AssistantUpstreamError, GatewayRequiredError
from server.llm import customer
from server.llm.agent import ToolCall, Turn, cache_marker, count, model_stream
from server.llm.agent_http import MAX_REASONING_CHARS, anthropic_messages
from server.llm.billing import Usage
from server.observability.provider_health import recording
from server.settings import settings


def _usage(raw: dict[str, Any]) -> Usage:
    written = count(raw.get("cacheWriteInputTokens", 0))
    split = {"5m": 0, "1h": 0}
    details = raw.get("cacheDetails") or []
    for part in details:
        ttl = part.get("ttl")
        if ttl not in split:
            raise AssistantUpstreamError(
                "Bedrock returned an unknown cache TTL", reason="model_failed"
            )
        split[ttl] += count(part.get("inputTokens"))
    if written != sum(split.values()):
        raise AssistantUpstreamError(
            "Bedrock omitted its cache-write price breakdown", reason="model_failed"
        )
    return Usage(
        count(raw.get("inputTokens")),
        count(raw.get("outputTokens")),
        count(raw.get("cacheReadInputTokens", 0)),
        split["5m"],
        split["1h"],
    )


def cache_point(marker: dict[str, str] | None) -> dict[str, Any] | None:
    """The Converse form of the answer loop's prefix marker (`agent.cache_marker`)."""
    if marker is None:
        return None
    return {
        "cachePoint": {"type": "default", **({"ttl": marker["ttl"]} if "ttl" in marker else {})}
    }


def converse_body(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    max_tokens: int,
    point: dict[str, Any] | None = None,
    *,
    thinking: str = "",
) -> dict[str, Any]:
    """The Converse request. With `point`, a cache point ends the system block, which
    caches the tools with it, and the last message, which the answer's next turn reads.
    With `thinking`, the model is asked for it in the additional model request fields. A
    turn's reasoning blocks (`BedrockStream`) go back as reasoning content, unchanged and
    in their place."""
    converted = anthropic_messages(messages)
    out = []
    for message in converted:
        blocks = []
        for block in message["content"]:
            if block["type"] == "text":
                blocks.append({"text": block["text"]})
            elif block["type"] == "thinking":
                text = {"text": block["thinking"], "signature": block["signature"]}
                blocks.append({"reasoningContent": {"reasoningText": text}})
            elif block["type"] == "redacted_thinking":
                blocks.append({"reasoningContent": {"redactedContent": block["data"]}})
            elif block["type"] == "tool_use":
                blocks.append(
                    {
                        "toolUse": {
                            "toolUseId": block["id"],
                            "name": block["name"],
                            "input": block["input"],
                        }
                    }
                )
            else:
                blocks.append(
                    {
                        "toolResult": {
                            "toolUseId": block["tool_use_id"],
                            "content": [{"text": block["content"]}],
                        }
                    }
                )
        out.append({"role": message["role"], "content": blocks})
    system: list[dict[str, Any]] = [{"text": messages[0]["content"]}]
    if point is not None:
        system.append(point)
        out[-1]["content"].append(point)
    body: dict[str, Any] = {
        "messages": out,
        "system": system,
        "inferenceConfig": {"maxTokens": max_tokens},
        "toolConfig": {
            "tools": [
                {
                    "toolSpec": {
                        "name": t["function"]["name"],
                        "description": t["function"]["description"],
                        "inputSchema": {"json": t["function"]["parameters"]},
                    }
                }
                for t in tools
            ]
        },
    }
    if thinking:
        body["additionalModelRequestFields"] = {"thinking": {"type": thinking}}
    return body


async def _signed_request(
    payload: dict[str, Any], headers: dict[str, str]
) -> tuple[str, bytes, dict[str, str]]:
    # SDK credential refresh can block. Keep it off the event loop and join it
    # before a cancelled producer can finish; it never sends a model request.
    task = asyncio.create_task(
        asyncio.to_thread(
            bedrock._signed, "converse_stream", payload, headers, settings.bedrock_region
        )
    )
    try:
        return await asyncio.shield(task)
    finally:

        async def joined() -> None:
            async with asyncio.timeout(request_tail.REQUIRED_STEP_TIMEOUT_S):
                await asyncio.gather(task, return_exceptions=True)

        await shielded.to_its_end(joined(), name="assistant.bedrock.signing")


class BedrockAgentModel:
    # The module that reports this client's usage (usage meter): this one fills
    # `Turn.usage`, and the answer's loop reports it.
    usage_reporter: ClassVar[str] = "server.assistant.app.agent"

    def __init__(self, model: str) -> None:
        self.model = model

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: Turn,
    ) -> AsyncGenerator[str]:
        from botocore.eventstream import EventStreamBuffer

        who = await customer.require()
        if settings.gateway_required():
            raise GatewayRequiredError(
                "Native Bedrock cannot bypass the required inference gateway"
            )
        payload = {
            "modelId": bedrock.model_id(self.model),
            **converse_body(
                messages,
                tools,
                max_tokens,
                cache_point(cache_marker(self.model)),
                thinking=turn.thinking,
            ),
        }
        url, body, headers = await _signed_request(
            payload, {**customer.headers(who), "Accept": "application/vnd.amazon.eventstream"}
        )
        refuse_off_gateway(url)
        parser = BedrockStream(turn)
        buffer = EventStreamBuffer()
        with recording("bedrock:assistant"):
            turn.mark_sent()
            async with model_stream(
                get_model_client(),
                "POST",
                url,
                content=body,
                headers=headers,
                timeout=settings.llm_request_timeout_s,
                follow_redirects=False,
                extensions={"loom_identity_retried": True},
            ) as response:
                response.raise_for_status()
                turn.streaming()
                async for chunk in response.aiter_bytes(chunk_size=4096):
                    buffer.add_data(chunk)
                    # Reject the announced frame length before the parser can accumulate it.
                    pending = buffer._data
                    if len(pending) >= 4 and int.from_bytes(pending[:4], "big") > 262144:
                        raise AssistantUpstreamError(
                            "Bedrock returned an oversized frame", reason="model_failed"
                        )
                    for event in buffer:
                        if event.headers.get(":message-type") != "event":
                            raise AssistantUpstreamError(
                                "Bedrock returned a stream error", reason="model_failed"
                            )
                        kind = event.headers.get(":event-type")
                        text = parser.feed(str(kind), json.loads(event.payload))
                        if text:
                            turn.text += text
                            if len(turn.text) > settings.assistant_max_output_chars:
                                raise AssistantUpstreamError(
                                    "the answer exceeded its output bound", reason="output_bound"
                                )
                            yield text
                if buffer._data:
                    raise AssistantUpstreamError(
                        "Bedrock ended inside a frame", reason="model_failed"
                    )
            parser.finish()


# Most reasoning blocks one turn may carry; past it the stream is refused.
# not a setting: a parser bound, as the anthropic route's 64 content blocks per turn.
_MAX_REASONING_BLOCKS: Final = 64
# Each Converse reasoning delta's key, and the field of the anthropic-shaped block it fills.
_REASONING_FIELDS: Final = {"text": "thinking", "signature": "signature", "redactedContent": "data"}


class BedrockStream:
    """A Converse stream. A reasoning block is kept whole, in the anthropic route's shape,
    for the next request alone (`converse_body`): none of it is returned, so it never
    reaches the answer's text or stream."""

    def __init__(self, turn: Turn) -> None:
        self.turn = turn
        self.calls: dict[int, ToolCall] = {}
        self.texts: set[int] = set()
        self.reasoning: dict[int, dict[str, str]] = {}
        self.reasoned = 0
        self.open: set[int] = set()
        self.closed: set[int] = set()
        self.started = self.done = self.usage_seen = False

    def feed(self, kind: str, frame: dict[str, Any]) -> str:
        if kind == "messageStart" and not self.started:
            self.started = True
        elif not self.started:
            raise AssistantUpstreamError("Bedrock omitted messageStart", reason="model_failed")
        elif kind == "contentBlockStart" and not self.done:
            index = count(frame.get("contentBlockIndex"))
            if (
                index in self.open
                or index in self.closed
                or len(self.calls) >= settings.assistant_max_tool_calls
            ):
                raise AssistantUpstreamError(
                    "Bedrock repeated or exceeded tool blocks", reason="model_failed"
                )
            tool = frame.get("start", {}).get("toolUse")
            if not isinstance(tool, dict):
                raise AssistantUpstreamError(
                    "Bedrock returned an unsupported content block", reason="model_failed"
                )
            self.calls[index] = ToolCall(tool["toolUseId"], tool["name"], "")
            self.open.add(index)
        elif kind == "contentBlockDelta" and not self.done:
            return self._delta(frame)
        elif kind == "contentBlockStop" and not self.done:
            index = count(frame.get("contentBlockIndex"))
            if index not in self.open:
                raise AssistantUpstreamError(
                    "Bedrock closed an unopened block", reason="model_failed"
                )
            self.open.remove(index)
            self.closed.add(index)
        elif kind == "messageStop" and not self.done:
            if self.open:
                raise AssistantUpstreamError(
                    "Bedrock left content blocks open", reason="model_failed"
                )
            self.done = True
            stop = frame.get("stopReason")
            self.turn.stop = {"end_turn": "stop", "tool_use": "tool_calls"}.get(
                str(stop), str(stop)
            )
        elif kind == "metadata" and self.done and not self.usage_seen:
            self.usage_seen = True
            # Converse reports uncached input separately from both cache counters.
            self.turn.usage = _usage(frame["usage"])
            self.turn.usage_complete = True
        else:
            raise AssistantUpstreamError(
                "Bedrock returned an unexpected stream frame", reason="model_failed"
            )
        return ""

    def _delta(self, frame: dict[str, Any]) -> str:
        index = count(frame.get("contentBlockIndex"))
        if index in self.closed:
            raise AssistantUpstreamError(
                "Bedrock reopened a closed content block", reason="model_failed"
            )
        delta = frame["delta"]
        if "text" in delta and index not in self.calls and index not in self.reasoning:
            self.open.add(index)
            self.texts.add(index)
            if isinstance(delta["text"], str):
                return delta["text"]
        if "toolUse" in delta and index in self.open and index in self.calls:
            call = self.calls[index]
            call.arguments += delta["toolUse"]["input"]
            if len(call.arguments) <= 20000:
                return ""
        if (
            "reasoningContent" in delta
            and index not in self.calls
            and index not in self.texts
            and self._reason(index, delta["reasoningContent"])
        ):
            self.open.add(index)
            return ""
        raise AssistantUpstreamError(
            "Bedrock returned an invalid content delta", reason="model_failed"
        )

    def _reason(self, index: int, raw: Any) -> bool:
        """Append one reasoning delta to block `index`: its text or signature to a thinking
        block, its redacted content to a redacted one. False for a delta of another kind,
        one that changes the block's kind, or one past the turn's bounds."""
        if not isinstance(raw, dict) or len(raw) != 1:
            return False
        ((part, value),) = raw.items()
        if (name := _REASONING_FIELDS.get(part)) is None or not isinstance(value, str):
            return False
        kind = "redacted_thinking" if name == "data" else "thinking"
        block = self.reasoning.get(index)
        if block is None:
            if len(self.reasoning) >= _MAX_REASONING_BLOCKS:
                return False
            empty = {"data": ""} if name == "data" else {"thinking": "", "signature": ""}
            block = {"type": kind, **empty}
        if block["type"] != kind or self.reasoned + len(value) > MAX_REASONING_CHARS:
            return False
        self.reasoned += len(value)
        block[name] += value
        self.reasoning[index] = block
        return True

    def finish(self) -> None:
        if not self.done or not self.usage_seen:
            raise AssistantUpstreamError(
                "Bedrock ended before its terminal usage", reason="model_failed"
            )
        self.turn.calls = list(self.calls.values())
        self.turn.check()
        if self.reasoning:
            # As on the anthropic route: the reasoning blocks and each tool call's place
            # among them, in order; text beside tool calls fails the answer, so none is kept.
            self.turn.provider_blocks = [
                self.reasoning[i]
                if i in self.reasoning
                else {"type": "tool_use", "id": self.calls[i].id}
                for i in sorted(self.reasoning.keys() | self.calls.keys())
            ]
