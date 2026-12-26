"""OpenAI and Anthropic streaming tool requests over the guarded model transport."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncGenerator, Iterator, Sequence
from typing import Any, ClassVar, Final

import httpx

from server.clients._http import get_model_client
from server.core.errors import AssistantUpstreamError
from server.core.provider_keys import provider_key
from server.llm import customer, gateway, traits
from server.llm.agent import (
    CitationSpan,
    SearchResult,
    ToolCall,
    Turn,
    cache_marker,
    count,
    model_stream,
    sse,
)
from server.llm.billing import Usage
from server.llm.openai import effort_for
from server.observability.provider_health import recording
from server.settings import settings

log = logging.getLogger(__name__)
# How much of an error body is read, and for how long: a local server's 404 (a missing model
# or a wrong path) and a refusal's error fields are at its start.
_ERROR_BODY_BYTES = 4096
_ERROR_BODY_S = 5.0  # not a setting: the call's timeout bounds each read, not a trickled body
# The beta the anthropic route's provider-side clearing of old tool results needs.
_CONTEXT_MANAGEMENT_BETA: Final = "context-management-2025-06-27"
# The fields of an answer's request a model may refuse, by route: the reasoning effort's,
# on each route of `EFFORT_PROVIDERS`. The anthropic route's thinking is learned apart.
_OPTIONAL: Final = {"anthropic": ("output_config",), "openai": ("reasoning",)}
# A 400 whose subject is the thinking field: its message starts with it, in any case and
# perhaps quoted ("thinking.type: ...", "`thinking` is not supported ...", "Adaptive
# thinking ..."). One that names it later, as a replayed block's ("messages.1.content.0:
# Invalid signature in thinking block"), refuses something else and leaves thinking on.
_THINKING_REFUSED_RE: Final = re.compile(
    r"\s*[`'\"]?(?:adaptive[`'\"]?\s+)?thinking\b", re.IGNORECASE
)


def _clearing() -> dict[str, Any]:
    """The anthropic route's `context_management`: clear old tool results once a request's
    input passes an eighth of `assistant_max_context_bytes` in tokens, about half the largest
    request at four bytes a token. The provider's default trigger lies past every request
    the default bounds let an answer send."""
    trigger = {"type": "input_tokens", "value": settings.assistant_max_context_bytes // 8}
    return {"edits": [{"type": "clear_tool_uses_20250919", "trigger": trigger}]}


def anthropic_messages(
    messages: list[dict[str, Any]], results: list[SearchResult] | None = None
) -> list[dict[str, Any]]:
    """The conversation after the system message as Messages API turns. With `results`, a
    tool message that carries `search_results` goes as search-result blocks with citations
    enabled, followed by a text block holding its `details`, and `results` gains its
    results in request order: the provider's `search_result_index` counts the search-result
    blocks of the whole request in that order, or those its clearing of old tool results
    left (`AnthropicStream._result`). Every other tool result goes as text. An
    assistant turn that reasoned goes back as its `provider_blocks`: its reasoning blocks
    unchanged and each tool call in its place, in order, as the provider requires."""
    out: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        blocks: list[dict[str, Any]]
        if role == "system":
            continue
        if replayed := message.get("provider_blocks"):
            # Copies: a cache marker set on the request never reaches the turn's own blocks.
            # Each tool call goes where its block stood, built from `tool_calls` as any turn's.
            uses = {call["id"]: _tool_use(call) for call in message["tool_calls"]}
            blocks = [uses[b["id"]] if b["type"] == "tool_use" else dict(b) for b in replayed]
        elif role == "tool":
            call_id = message["tool_call_id"]
            sent = message.get("search_results")
            if sent and results is not None:
                results.extend(sent)
                blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": [_search_result(r) for r in sent],
                    },
                    {"type": "text", "text": f"Details of result {call_id}: {message['details']}"},
                ]
            else:
                blocks = [
                    {"type": "tool_result", "tool_use_id": call_id, "content": message["content"]}
                ]
            role = "user"
        else:
            blocks = (
                [{"type": "text", "text": message["content"]}] if message.get("content") else []
            )
            blocks += [_tool_use(call) for call in message.get("tool_calls", [])]
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})
    for turn in out:
        if turn["role"] == "user":
            # Tool results lead their user message, as the provider requires: the details
            # follow every result of the message. The sort is stable.
            turn["content"].sort(key=lambda block: block["type"] != "tool_result")
    return out


def _tool_use(call: dict[str, Any]) -> dict[str, Any]:
    fn = call["function"]
    return {
        "type": "tool_use",
        "id": call["id"],
        "name": fn["name"],
        "input": json.loads(fn["arguments"]),
    }


def _search_result(result: SearchResult) -> dict[str, Any]:
    return {
        "type": "search_result",
        "source": result.source,
        "title": result.title,
        "content": [{"type": "text", "text": block} for block in result.blocks],
        "citations": {"enabled": True},
    }


def responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The conversation after the system message as Responses API input items: a tool call
    goes back as a `function_call` item (by its `call_id`, without the item id the answer
    gave it) and its result as a `function_call_output`."""
    out: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        if role == "system":
            continue
        if role == "tool":
            out.append(
                {
                    "type": "function_call_output",
                    "call_id": message["tool_call_id"],
                    "output": message["content"],
                }
            )
            continue
        if message.get("content"):
            out.append({"role": role, "content": message["content"]})
        for call in message.get("tool_calls", []):
            fn = call["function"]
            out.append(
                {
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": fn["name"],
                    "arguments": fn["arguments"],
                }
            )
    return out


class HTTPAgentModel:
    # The module that reports this client's usage (usage meter): this one fills
    # `Turn.usage`, and the answer's loop reports it.
    usage_reporter: ClassVar[str] = "server.assistant.app.agent"

    def __init__(self, provider: str, model: str) -> None:
        self.provider, self.model = provider, model

    async def _request(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: Turn,
    ) -> tuple[str, dict[str, str], dict[str, Any], list[SearchResult]]:
        """The request's URL, headers and body for `turn`, and the search results its body
        sends, in the order the provider counts them. A turn with its tools off keeps the
        tool list and asks for no tool call, on the routes that take a tool choice. The
        turn's reasoning effort goes in the anthropic and openai routes' own fields, and its
        thinking in the anthropic route's, unless the model refused them, and its clearing
        of old tool results on the anthropic route; the other routes send none of them."""
        who = await customer.require()
        anthropic = self.provider == "anthropic"
        root = (
            settings.anthropic_base_url
            if anthropic
            else settings.local_llm_base_url
            if self.provider == "local"
            else settings.openai_base_url
        ).rstrip("/")
        # OpenAI's Chat Completions refuses function tools beside some reasoning models'
        # default effort, so OpenAI is asked through the Responses API, as Loom's other OpenAI
        # calls are.
        url = root + {"anthropic": "/v1/messages", "openai": "/responses"}.get(
            self.provider, "/chat/completions"
        )
        key = provider_key(self.provider) if self.provider != "local" else ""
        bearer = await gateway.bearer(key, url)
        headers = dict(customer.headers(who))
        if bearer:
            # A local server takes no key; an empty bearer is not a legal header value.
            headers["Authorization"] = f"Bearer {bearer}"
        results: list[SearchResult] = []
        if anthropic:
            headers.update({"x-api-key": bearer, "anthropic-version": "2023-06-01"})
            converted = anthropic_messages(messages, results)
            system: str | list[dict[str, Any]] = messages[0]["content"]
            if (marker := cache_marker(self.model)) is not None:
                # The prefix is tools, then system, then messages: the system block's marker
                # caches the tools with it, for every answer, and the last message's caches
                # the conversation so far, which the answer's next turn reads. Two of the
                # provider's four breakpoints, on one lifetime.
                system = [{"type": "text", "text": system, "cache_control": marker}]
                converted[-1]["content"][-1]["cache_control"] = dict(marker)
            body = {
                "model": self.model,
                "stream": True,
                "max_tokens": max_tokens,
                "system": system,
                "messages": converted,
                "tools": [
                    {
                        "name": t["function"]["name"],
                        "description": t["function"]["description"],
                        "input_schema": t["function"]["parameters"],
                    }
                    for t in tools
                ],
            }
            if turn.tools_off:
                body["tool_choice"] = {"type": "none"}
            # The one-shot client's field and the fields it learned the model refuses.
            refused = traits.traits(self.model).refused
            if turn.effort and refused.isdisjoint(("output_config", "output_config.effort")):
                body["output_config"] = {"effort": turn.effort}
                turn.effort_sent = turn.effort
            # `thinking` only when the answer asks for it: a model that reasons by default
            # goes on doing so without it, and the effort bounds what it spends.
            if turn.thinking and "thinking" not in refused:
                body["thinking"] = {"type": turn.thinking}
            if turn.clear_tool_results:
                body["context_management"] = _clearing()
                headers["anthropic-beta"] = _CONTEXT_MANAGEMENT_BETA
        elif self.provider == "openai":
            # No temperature or speculative capability negotiation: the model's defaults,
            # and a reasoning effort only when the answer asks for one. An incompatible
            # endpoint refuses this route; no paid 400 is retried with another field.
            # `store: false`, as Loom's other Responses calls.
            body = {
                "model": self.model,
                "instructions": messages[0]["content"],
                "input": responses_input(messages),
                "tools": [
                    {
                        "type": "function",
                        "name": t["function"]["name"],
                        "description": t["function"]["description"],
                        "parameters": t["function"]["parameters"],
                    }
                    for t in tools
                ],
                "stream": True,
                "store": False,
                "max_output_tokens": max_tokens,
            }
            if turn.tools_off:
                body["tool_choice"] = "none"
            if turn.effort and "reasoning" not in traits.traits(self.model).refused:
                # Never below the model's learned floor.
                turn.effort_sent = effort_for(self.model, turn.effort)
                body["reasoning"] = {"effort": turn.effort_sent}
        else:
            # A local model server speaks Chat Completions (Ollama, vLLM, llama.cpp).
            body = {
                "model": self.model,
                "messages": messages,
                "tools": tools,
                "stream": True,
                "stream_options": {"include_usage": True},
                "max_tokens": max_tokens,
            }
        return url, headers, body, results

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: Turn,
    ) -> AsyncGenerator[str]:
        url, headers, body, results = await self._request(messages, tools, max_tokens, turn)
        client = get_model_client()
        with recording(f"{self.provider}:assistant"), _local_server(self.provider, url):
            turn.mark_sent()
            async with model_stream(
                client,
                "POST",
                url,
                json=body,
                headers=headers,
                timeout=settings.llm_request_timeout_s,
                follow_redirects=False,
                extensions={"loom_identity_retried": True, "loom_bounded_refusal": True},
            ) as response:
                if self.provider == "local" and response.status_code == 404:
                    raise await _not_served(response, url, self.model)
                if response.is_error:
                    await _note_refusal(response, self.provider, self.model, body, turn.effort_sent)
                response.raise_for_status()
                turn.streaming()
                parser: AnthropicStream | ResponsesStream | ChatCompletionsStream = (
                    AnthropicStream(turn, results)
                    if self.provider == "anthropic"
                    else ResponsesStream(turn)
                    if self.provider == "openai"
                    else ChatCompletionsStream(turn)
                )
                async for frame in sse(response):
                    text = parser.feed(frame)
                    if text:
                        turn.text += text
                        if len(turn.text) > settings.assistant_max_output_chars:
                            raise AssistantUpstreamError(
                                "the answer exceeded its output bound", reason="output_bound"
                            )
                        yield text
                parser.finish()


@contextlib.contextmanager
def _local_server(provider: str, url: str) -> Iterator[None]:
    """A local model server that is not running is named, not reported as an invalid
    provider response. The caller reads the setting's name; its value, which can carry a
    credential, goes only to the log."""
    try:
        yield
    except httpx.ConnectError as e:
        if provider != "local":
            raise
        log.warning(
            "no model server answers at %s: start it (with Ollama: ollama serve)", _shown(url)
        )
        raise AssistantUpstreamError(
            "no model server answers at LOOM_LOCAL_LLM_BASE_URL: start it, or point the "
            "setting at one",
            reason="model_failed",
        ) from e


async def _not_served(response: httpx.Response, url: str, model: str) -> AssistantUpstreamError:
    """A local server's 404: the model is missing when the body's start says so,
    else the base URL's path serves no Chat Completions (Ollama's ends in /v1)."""
    text = (await _body_prefix(response)).decode("utf-8", "replace").lower()
    if "model" in text and ("not found" in text or "does not exist" in text):
        log.warning(
            "the model server at %s does not serve %s (with Ollama: ollama pull %s)",
            _shown(url),
            model,
            model,
        )
        return AssistantUpstreamError(
            "the model server does not serve the configured model LOOM_ASSISTANT_MODEL",
            reason="provider_refused",
        )
    log.warning(
        "the model server answered 404 at %s: is the base URL's path its "
        "Chat Completions root (Ollama's ends in /v1)?",
        _shown(url),
    )
    return AssistantUpstreamError(
        "the path of LOOM_LOCAL_LLM_BASE_URL serves no Chat Completions endpoint",
        reason="provider_refused",
    )


async def _body_prefix(response: httpx.Response) -> bytes:
    """An error body's first bytes, read within a short deadline: they only name the error,
    so a stalled or trickled body never holds the failed answer."""
    body = b""
    with contextlib.suppress(httpx.HTTPError, httpx.StreamError, TimeoutError):
        async with asyncio.timeout(_ERROR_BODY_S):
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) >= _ERROR_BODY_BYTES:
                    break
    return body[:_ERROR_BODY_BYTES]


def _shown(url: str) -> str:
    """`url` for a log line, without the userinfo a credential can ride in."""
    return str(httpx.URL(url).copy_with(userinfo=b""))


async def _note_refusal(
    response: httpx.Response, provider: str, model: str, sent: dict[str, Any], effort: str
) -> None:
    """Log what a refusal's body names: its error type, code and the field it refused
    (OpenAI's `error.param`), read from a bounded prefix. Not its message, which can quote
    part of the key, and nothing to the caller. A 400 also teaches what the model does not
    take of the request `sent`, which carried the reasoning effort `effort`
    (`traits.learn_refusal`), on a route of `_OPTIONAL`; a field learned is logged. The
    request is not sent again, so an effort the model takes none of is left out of later
    answers, and one out of its range fails only this one. `thinking` is learned only from
    a refusal whose subject it is (`_THINKING_REFUSED_RE`). Any other refusal goes to
    `traits.learn_refusal`, so one that names the effort's field (`output_config`,
    `reasoning`) or quotes `output_config`'s `effort` key, and quotes no effort level, is
    learned as a refusal of the effort, which lasts until a restart; one it learns nothing
    from, of a request that asked for thinking, says so in the log, as thinking may be its
    cause."""
    data: Any = None
    with contextlib.suppress(ValueError, UnicodeError):
        data = json.loads(await _body_prefix(response))
    error = data.get("error") if isinstance(data, dict) else None
    fields = (
        {k: error[k] for k in ("type", "code", "param") if error.get(k)}
        if isinstance(error, dict)
        else {}
    )
    log.warning(
        "the %s model %s refused the assistant's request (HTTP %d) %s",
        provider,
        model,
        response.status_code,
        json.dumps(fields)[:300],
    )
    if response.status_code == 400 and provider in _OPTIONAL:
        message = error.get("message") if isinstance(error, dict) else None
        refused = traits.traits(model).refused
        before = set(refused)
        # A refusal of thinking is learned as itself: no effort rule reads it first.
        if "thinking" in sent and isinstance(message, str) and _THINKING_REFUSED_RE.match(message):
            refused.add("thinking")
        elif not traits.learn_refusal(model, data, sent, _OPTIONAL[provider], effort, resend=False):
            if "thinking" in sent:
                log.warning(
                    "the %s model %s refused a request that asked for thinking, which it may "
                    "not take: LOOM_ASSISTANT_THINKING is for the models the assistant "
                    "guide lists",
                    provider,
                    model,
                )
        for name in sorted(refused - before):
            log.warning(
                "the %s model %s refuses %s: later answers leave it out", provider, model, name
            )


class ChatCompletionsStream:
    """Chat Completions chunks, which the `local` provider streams."""

    def __init__(self, turn: Turn) -> None:
        self.turn = turn
        self.calls: dict[int, ToolCall] = {}
        self.done = False

    def feed(self, frame: dict[str, Any] | None) -> str:
        if self.done:
            raise AssistantUpstreamError(
                "the model sent data after its terminal marker", reason="model_failed"
            )
        if frame is None:
            self.done = True
            return ""
        if frame.get("usage") is not None:
            self._usage(frame["usage"])
        choices = frame.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise AssistantUpstreamError(
                "the model returned invalid choices", reason="model_failed"
            )
        if not choices:
            return ""
        choice = choices[0]
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict) or delta.get("refusal"):
            raise AssistantUpstreamError("the model refused the answer", reason="model_failed")
        if self.turn.stop:
            raise AssistantUpstreamError(
                "the model sent choices after its stop", reason="model_failed"
            )
        for call in delta.get("tool_calls", []):
            self._call(call)
        if choice.get("finish_reason") is not None:
            self.turn.stop = str(choice["finish_reason"])
        text = delta.get("content") or ""
        if not isinstance(text, str):
            raise AssistantUpstreamError(
                "the model returned non-text content", reason="model_failed"
            )
        return text

    def _usage(self, raw: dict[str, Any]) -> None:
        if self.turn.usage is not None:
            raise AssistantUpstreamError("the model repeated usage", reason="model_failed")
        total = count(raw.get("prompt_tokens"))
        cached = count((raw.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
        if cached > total:
            raise AssistantUpstreamError(
                "the model returned invalid cache usage", reason="model_failed"
            )
        details = raw.get("completion_tokens_details") or {}
        reasoning = details.get("reasoning_tokens")
        self.turn.usage = Usage(
            total - cached,
            count(raw.get("completion_tokens")),
            cached,
            reasoning=count(reasoning) if reasoning is not None else None,
        )
        self.turn.usage_complete = True

    def _call(self, raw: dict[str, Any]) -> None:
        index = count(raw.get("index"))
        if index >= settings.assistant_max_tool_calls:
            raise AssistantUpstreamError(
                "the model requested too many tools", reason="model_failed"
            )
        if index not in self.calls:
            self.calls[index] = ToolCall("", "", "")
        call = self.calls[index]
        call.id += str(raw.get("id") or "")
        fn = raw.get("function") or {}
        call.name += str(fn.get("name") or "")
        call.arguments += str(fn.get("arguments") or "")
        _bounded(call)

    def finish(self) -> None:
        if not self.done:
            raise AssistantUpstreamError(
                "the model stream ended without its terminal marker", reason="model_failed"
            )
        if sorted(self.calls) != list(range(len(self.calls))):
            raise AssistantUpstreamError("the model omitted a tool frame", reason="model_failed")
        self.turn.calls = list(self.calls.values())
        self.turn.check()


class ResponsesStream:
    """The Responses API's events: output text, function calls by output index, and one
    terminal `response.completed`, `response.incomplete` or `response.failed` (the stream
    has no `[DONE]`; a gateway's trailing one is ignored)."""

    def __init__(self, turn: Turn) -> None:
        self.turn = turn
        self.calls: dict[int, ToolCall] = {}
        self.done = False

    def feed(self, frame: dict[str, Any] | None) -> str:
        if frame is None:
            return ""
        if self.done:
            raise AssistantUpstreamError(
                "the model sent data after its terminal event", reason="model_failed"
            )
        kind = frame.get("type")
        if kind == "response.output_text.delta":
            text = frame.get("delta")
            if not isinstance(text, str):
                raise AssistantUpstreamError(
                    "the model returned non-text content", reason="model_failed"
                )
            return text
        if kind == "response.output_item.added":
            item = frame.get("item") or {}
            if item.get("type") == "function_call":
                self._call(count(frame.get("output_index")), item)
        elif kind == "response.function_call_arguments.delta":
            call = self.calls.get(count(frame.get("output_index")))
            if call is None:
                raise AssistantUpstreamError(
                    "the model wrote to an unopened tool call", reason="model_failed"
                )
            call.arguments += str(frame.get("delta") or "")
            _bounded(call)
        elif kind in ("response.refusal.delta", "response.refusal.done"):
            raise AssistantUpstreamError("the model refused the answer", reason="model_failed")
        elif kind in ("response.completed", "response.incomplete", "response.failed"):
            self._end(frame.get("response") or {})
        elif kind == "error":
            raise AssistantUpstreamError("the model returned a stream error", reason="model_failed")
        return ""

    def _call(self, index: int, item: dict[str, Any]) -> None:
        if index in self.calls or len(self.calls) >= settings.assistant_max_tool_calls:
            raise AssistantUpstreamError(
                "the model repeated or exceeded its tool calls", reason="model_failed"
            )
        call = ToolCall(
            str(item.get("call_id") or ""),
            str(item.get("name") or ""),
            str(item.get("arguments") or ""),
        )
        _bounded(call)
        self.calls[index] = call

    def _end(self, response: dict[str, Any]) -> None:
        self.done = True
        status = response.get("status")
        if status == "failed":
            raise AssistantUpstreamError("the model failed the answer", reason="model_failed")
        usage = response.get("usage")
        if isinstance(usage, dict):
            total = count(usage.get("input_tokens"))
            cached = count((usage.get("input_tokens_details") or {}).get("cached_tokens", 0))
            if cached > total:
                raise AssistantUpstreamError(
                    "the model returned invalid cache usage", reason="model_failed"
                )
            reasoning = (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
            self.turn.usage = Usage(
                total - cached,
                count(usage.get("output_tokens")),
                cached,
                reasoning=count(reasoning) if reasoning is not None else None,
            )
            self.turn.usage_complete = True
        if status == "completed":
            self.turn.stop = "tool_calls" if self.calls else "stop"
        else:
            # Cut at the output cap or filtered: `Turn.check` refuses the turn.
            self.turn.stop = str((response.get("incomplete_details") or {}).get("reason") or status)

    def finish(self) -> None:
        if not self.done:
            raise AssistantUpstreamError(
                "the model stream ended without its terminal event", reason="model_failed"
            )
        self.turn.calls = [self.calls[i] for i in sorted(self.calls)]
        self.turn.check()


def _bounded(call: ToolCall) -> None:
    if len(call.arguments) > 20000 or len(call.name) > 200 or len(call.id) > 256:
        raise AssistantUpstreamError(
            "the model returned an oversized tool request", reason="model_failed"
        )


# Most citation spans one turn may carry; the parser bounds its content blocks at 64.
MAX_SPANS: Final = 64  # not a setting: a bound on parser state, as the block bound
_SPAN_INDEXES = ("search_result_index", "start_block_index", "end_block_index")
# Most characters of reasoning one turn may carry, signatures included; past it the stream
# is refused.
MAX_REASONING_CHARS: Final = 1_000_000  # not a setting: a parser bound, far above any output cap
# The field of a thinking block each reasoning delta appends to.
_REASONING_DELTAS: Final = {"thinking_delta": "thinking", "signature_delta": "signature"}


class AnthropicStream:
    """A Messages API stream. A citation on a text block, which the provider sends only
    for the request's search results (`results`, in request order), is kept as a span on
    the turn; the block's end then writes the cited results' markers into the text. A
    reasoning block is kept whole for the next request alone: none of it is returned, so
    it never reaches the answer's text or stream."""

    def __init__(self, turn: Turn, results: Sequence[SearchResult] = ()) -> None:
        self.turn = turn
        self.results = results
        # Each block by index: text (None), a tool call, or a reasoning block as it goes back.
        self.blocks: dict[int, ToolCall | dict[str, Any] | None] = {}
        self.reasoned = 0
        self.open: set[int] = set()
        self.started = self.done = False
        # The markers of the results each open text block cites, in citation order.
        self.cited: dict[int, list[str]] = {}

    def feed(self, frame: dict[str, Any] | None) -> str:
        if frame is None or self.done:
            raise AssistantUpstreamError(
                "the model returned an invalid terminal frame", reason="model_failed"
            )
        kind = frame.get("type")
        if kind == "ping":
            return ""
        if kind == "message_start":
            if self.started:
                raise AssistantUpstreamError(
                    "the model repeated message_start", reason="model_failed"
                )
            self.started = True
            self._usage(frame["message"]["usage"], initial=True)
        elif not self.started:
            raise AssistantUpstreamError("the model omitted message_start", reason="model_failed")
        elif kind == "content_block_start":
            self._start(frame)
        elif kind == "content_block_delta":
            return self._delta(frame)
        elif kind == "content_block_stop":
            index = count(frame.get("index"))
            if index not in self.open:
                raise AssistantUpstreamError(
                    "the model closed an unopened block", reason="model_failed"
                )
            self.open.remove(index)
            markers = self.cited.pop(index, None)
            if markers:
                return " " + " ".join(dict.fromkeys(markers))
        elif kind == "message_delta":
            if self.turn.stop:
                raise AssistantUpstreamError("the model repeated its stop", reason="model_failed")
            stop = frame["delta"].get("stop_reason")
            self.turn.stop = {"end_turn": "stop", "tool_use": "tool_calls"}.get(stop, str(stop))
            self._usage(frame["usage"], initial=False)
        elif kind == "message_stop":
            self.done = True
        else:
            raise AssistantUpstreamError(
                "the model returned an unsupported stream frame", reason="model_failed"
            )
        return ""

    def _start(self, frame: dict[str, Any]) -> None:
        index = count(frame.get("index"))
        if index in self.blocks or len(self.blocks) >= 64:
            raise AssistantUpstreamError(
                "the model repeated or exceeded its content blocks", reason="model_failed"
            )
        block = frame["content_block"]
        kind = block.get("type")
        if kind == "text" and not block.get("text") and not block.get("citations"):
            self.blocks[index] = None
        elif kind == "tool_use" and not block.get("input"):
            self.blocks[index] = ToolCall(str(block["id"]), str(block["name"]), "")
        elif (
            kind == "thinking"
            and (thought := self._reasoning(block.get("thinking") or "")) is not None
            and (signature := self._reasoning(block.get("signature") or "")) is not None
        ):
            # What the start carries is kept, and the block's deltas append to it.
            self.blocks[index] = {"type": "thinking", "thinking": thought, "signature": signature}
        elif kind == "redacted_thinking" and (data := self._reasoning(block.get("data"))):
            self.blocks[index] = {"type": "redacted_thinking", "data": data}
        else:
            raise AssistantUpstreamError(
                "the model returned unsupported content", reason="model_failed"
            )
        self.open.add(index)

    def _delta(self, frame: dict[str, Any]) -> str:
        index = count(frame.get("index"))
        if index not in self.open:
            raise AssistantUpstreamError(
                "the model wrote to an unopened block", reason="model_failed"
            )
        delta, block = frame["delta"], self.blocks[index]
        kind = delta.get("type")
        if kind == "text_delta" and block is None:
            text = delta["text"]
            if isinstance(text, str):
                return text
        elif kind == "citations_delta" and block is None:
            self._span(index, delta.get("citation"))
            return ""
        elif kind == "input_json_delta" and isinstance(block, ToolCall):
            block.arguments += delta["partial_json"]
            if len(block.arguments) <= 20000:
                return ""
        elif (
            (field := _REASONING_DELTAS.get(kind))
            and isinstance(block, dict)
            and block["type"] == "thinking"
            and (value := self._reasoning(delta.get(field))) is not None
        ):
            block[field] += value
            return ""
        raise AssistantUpstreamError(
            "the model returned an invalid block delta", reason="model_failed"
        )

    def _reasoning(self, value: Any) -> str | None:
        """`value` when it is reasoning text within the turn's bound, which it then counts
        toward; None otherwise."""
        if not isinstance(value, str) or self.reasoned + len(value) > MAX_REASONING_CHARS:
            return None
        self.reasoned += len(value)
        return value

    def _span(self, block: int, raw: Any) -> None:
        """Keep one citation of text block `block`. A malformed one, one of another type
        than a search result's, or one past MAX_SPANS fails the turn; a well-formed one
        that points at the wrong place is kept, and fails the caller's check. Its cited
        text is part of one tool result, which `assistant_max_tool_result_chars` bounds."""
        if (
            not isinstance(raw, dict)
            or raw.get("type") != "search_result_location"
            or not isinstance(cited := raw.get("cited_text"), str)
            or len(cited) > settings.assistant_max_tool_result_chars
            or not isinstance(source := raw.get("source"), str)
            or not all(type(raw.get(k)) is int and raw[k] >= 0 for k in _SPAN_INDEXES)
            or len(self.turn.citations) >= MAX_SPANS
        ):
            raise AssistantUpstreamError(
                "the model returned an invalid citation", reason="model_failed"
            )
        index, start, end = (raw[k] for k in _SPAN_INDEXES)
        result = self._result(index, source, cited, start, end)
        self.turn.citations.append(CitationSpan(result, source, cited, start, end))
        if result is not None:
            self.cited.setdefault(block, []).append(result.marker)

    def _result(
        self, index: int, source: str, quote: str, start: int, end: int
    ) -> SearchResult | None:
        """The result a span names: the one at `index`, else None. A turn whose request let
        the provider clear old tool results (`Turn.clear_tool_results`) may count `index`
        over the search results its clearing left, which drops the oldest: the result cited
        is then the one at `index` or a later one, and a cleared read of the same address
        may come before it, which the quote tells apart. Its span names, among the results
        from `index` on with its `source`, the first whose blocks `start` to `end` hold its
        `quote`, else the first of them; else the one at `index`. A result that does not
        hold the quote fails the caller's check."""
        if not self.turn.clear_tool_results:
            return self.results[index] if index < len(self.results) else None
        later = self.results[index:]
        named = [r for r in later if r.source == source] or later[:1]
        held = (r for r in named if r.quoted(start, end, quote) is not None)
        return next(held, named[0] if named else None)

    def _usage(self, raw: dict[str, Any], *, initial: bool) -> None:
        if initial:
            writes = count(raw.get("cache_creation_input_tokens", 0))
            split = raw.get("cache_creation") or {}
            hour = count(split.get("ephemeral_1h_input_tokens", 0))
            if hour > writes:
                raise AssistantUpstreamError(
                    "the model returned invalid cache usage", reason="model_failed"
                )
            self.turn.usage = Usage(
                count(raw.get("input_tokens")),
                0,
                count(raw.get("cache_read_input_tokens", 0)),
                writes - hour,
                hour,
            )
        else:
            if self.turn.usage is None:
                raise AssistantUpstreamError("the model omitted input usage", reason="model_failed")
            self.turn.usage.output = count(raw.get("output_tokens"))
            self.turn.usage_complete = True

    def finish(self) -> None:
        if not self.done or self.open:
            raise AssistantUpstreamError(
                "the model stream ended before message_stop", reason="model_failed"
            )
        self.turn.calls = [b for b in self.blocks.values() if isinstance(b, ToolCall)]
        self.turn.check()
        if any(isinstance(b, dict) for b in self.blocks.values()):
            # A turn that is sent back holds no answer text (text beside tool calls fails
            # its answer), so its text blocks are left out. A tool call keeps only its place:
            # `anthropic_messages` builds it from the turn's `tool_calls`, whose arguments
            # the answer checks before anything is sent.
            self.turn.provider_blocks = [
                b if isinstance(b, dict) else {"type": "tool_use", "id": b.id}
                for _, b in sorted(self.blocks.items())
                if b is not None
            ]
