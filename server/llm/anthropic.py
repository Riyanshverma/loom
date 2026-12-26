"""Anthropic (Claude) chat completion client for `llm_provider == "anthropic"`.

JSON mode: the Messages API has no `response_format` parameter. A
`{"type": "json_object"}` hint is honoured with a system-prompt directive
plus code-fence stripping on the way out (assistant-prefill 400s on current
models). A `json_schema` format is sent as the Messages API's structured
output (`output_config.format`), which constrains the reply to the schema;
the schema is also written into the directive, so a model or gateway that
refuses `output_config` still answers in the caller's shape.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal

import httpx

from server.clients._http import get_model_client as _http_client
from server.clients._http_errors import raise_for_status_with_detail as _raise_for_status
from server.clients._retry import unavailable_after_retries
from server.core.provider_keys import provider_key
from server.llm import customer, gateway, traits
from server.llm._retry import retrying
from server.llm.billing import Billed, Usage
from server.llm.client import LLMResult
from server.llm.json_text import strip_code_fence

if TYPE_CHECKING:
    from server.observability.genai import ProviderCall

log = logging.getLogger(__name__)

_API_VERSION = "2023-06-01"
_ANTHROPIC_ROOT = "https://api.anthropic.com"

# Fields a model may refuse; server/llm/traits.py learns which, per model, from
# the 400 that names them (e.g. "`temperature` is deprecated for this model").
# A 400 naming one key of output_config refuses that key alone
# ("output_config.effort", "output_config.format"), so the other is still sent.
_OPTIONAL = ("temperature", "output_config")
# A 400 pointing inside the sent schema rejects that schema alone: the call is
# re-sent without the format, and later requests still send theirs.
_SCHEMA_REJECTED = "schema"
_LEARNED = "learned"
CacheTtl = Literal["5m", "1h"]
# The provider's default lifetime of a cached prefix, asked for by sending no `ttl`.
# A 400 naming a `ttl` that was sent refuses it for the model, like a field above:
# the call is re-sent on the default.
_DEFAULT_TTL: Final = "5m"
_SPLIT_KEYS = frozenset({"ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens"})
_cache_ttl: ContextVar[CacheTtl] = ContextVar("loom_anthropic_cache_ttl", default=_DEFAULT_TTL)

_JSON_DIRECTIVE = (
    "Respond with exactly one valid JSON object and nothing else — "
    "no prose, no markdown code fences."
)


def _json_schema(response_format: dict[str, Any] | None) -> dict[str, Any] | None:
    """The JSON Schema a chat-completions `json_schema` response format carries."""
    if (response_format or {}).get("type") != "json_schema":
        return None
    spec = (response_format or {}).get("json_schema")
    schema = spec.get("schema") if isinstance(spec, dict) else None
    return schema if isinstance(schema, dict) else None


def _json_request(
    system: str, response_format: dict[str, Any] | None
) -> tuple[str, dict[str, Any] | None, bool]:
    """(system prompt, schema, JSON mode) for a chat-completions response format:
    a JSON format appends the directive, naming the schema when there is one."""
    kind = (response_format or {}).get("type")
    if kind not in ("json_object", "json_schema"):
        if response_format:
            log.debug("anthropic client ignoring response_format=%s", response_format)
        return system, None, False
    schema = _json_schema(response_format)
    directive = _JSON_DIRECTIVE
    if schema is not None:
        directive = f"{directive} The object matches this JSON Schema: {json.dumps(schema)}"
    return (f"{system}\n\n{directive}" if system else directive), schema, True


@contextmanager
def cache_ttl(ttl: CacheTtl) -> Iterator[None]:
    """Calls made inside ask the provider to keep their cached system prompt for
    `ttl` (`1h`, or `5m`, the default). For a job whose calls send the same system
    prompt and start more than five minutes apart: a 1-hour write costs 2x the
    input rate against 1.25x, and each call that then reads it pays 0.1x or less."""
    token = _cache_ttl.set(ttl)
    try:
        yield
    finally:
        _cache_ttl.reset(token)


def _asked_one_hour(payload: dict[str, Any]) -> bool:
    return any("ttl" in block["cache_control"] for block in payload.get("system", ()))


def _split_cache_writes(
    usage: dict[str, Any], total_write: int, asked_one_hour: bool
) -> tuple[int, int]:
    """(1-hour, 5-minute) cache-write token counts. The API reports the TTL
    split under `usage.cache_creation.{ephemeral_1h,ephemeral_5m}_input_tokens`;
    without either count every write has the lifetime the request asked for."""
    detail = usage.get("cache_creation")
    one_hour = total_write if asked_one_hour else 0
    if isinstance(detail, dict) and detail.keys() & _SPLIT_KEYS:
        raw = detail.get("ephemeral_1h_input_tokens", 0)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            one_hour = max(0, min(int(raw), total_write))
    return one_hour, max(0, total_write - one_hour)


def _usage(data: dict[str, Any], asked_one_hour: bool) -> Usage:
    """A reply's usage; `asked_one_hour` is whether its request asked for 1-hour writes.
    Anthropic reports cached prefix tokens outside `input_tokens`: `cache_read` was served
    from the cache and the writes went to it on this request."""
    usage = data.get("usage") or {}
    cache_write = max(0, int(usage.get("cache_creation_input_tokens", 0) or 0))
    cache_write_1h, cache_write_5m = _split_cache_writes(usage, cache_write, asked_one_hour)
    return Usage(
        input=int(usage.get("input_tokens", 0)),
        output=int(usage.get("output_tokens", 0)),
        cache_read=max(0, int(usage.get("cache_read_input_tokens", 0) or 0)),
        cache_write_5m=cache_write_5m,
        cache_write_1h=cache_write_1h,
        reasoning=_thinking_tokens(data),
    )


def _thought(data: dict[str, Any]) -> bool:
    """The reply showed reasoning: it carries a thinking block."""
    return any(b.get("type") == "thinking" for b in data.get("content") or [])


def _thinking_starved(data: dict[str, Any]) -> bool:
    """The reply hit max_tokens with thinking blocks and no visible text."""
    blocks = data.get("content") or []
    return (
        data.get("stop_reason") == "max_tokens"
        and _thought(data)
        and not any(str(b.get("text") or "").strip() for b in blocks if b.get("type") == "text")
    )


def _note(model: str, data: dict[str, Any]) -> None:
    """What the reply teaches the model's reserve (`traits.note_reply`)."""
    traits.note_reply(
        model, _thinking_tokens(data), starved=_thinking_starved(data), reasoned=_thought(data)
    )


def _resend_cut(
    model: str, cap: int, data: dict[str, Any], payload: dict[str, Any]
) -> dict[str, Any] | None:
    """The request to re-send when `data`, the answer to `payload`, was thinking-starved:
    `payload` at `traits.resend_payload`'s `max_tokens` from `cap`, the caller's own. None
    for any other answer, or when `payload` already had the room."""
    if not _thinking_starved(data):
        return None
    return traits.resend_payload(model, cap, payload, "max_tokens")


def _payload(
    model: str,
    system: str,
    user: str,
    max_tokens: int,
    temperature: float | None,
    schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The request this call would like to send, minus what the model refused."""
    from server.settings import settings

    t = traits.traits(model)
    # max_tokens is required; it counts thinking, so the model's learned
    # reserve rides on top of the caller's cap.
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": traits.output_cap(model, max_tokens),
        "messages": [{"role": "user", "content": user}],
    }
    output_config: dict[str, Any] = {}
    if settings.llm_anthropic_effort and "output_config.effort" not in t.refused:
        output_config["effort"] = settings.llm_anthropic_effort
    if schema is not None and "output_config.format" not in t.refused:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    if output_config and "output_config" not in t.refused:
        payload["output_config"] = output_config
    if system:
        # Prompt caching: the system prompt is the static prefix of every
        # loom call (extraction instructions, synthesis rules), the user
        # turn is the variable part. Marking the system block ephemeral
        # lets Anthropic serve it from cache on the next call with the
        # same prefix; below the model's minimum cacheable length the
        # marker is a no-op, so it is always safe to send. The entry lives
        # five minutes from its last use unless the caller's scope asks
        # for longer (`cache_ttl`).
        cache_control = {"type": "ephemeral"}
        if _cache_ttl.get() != _DEFAULT_TTL and traits.CACHE_TTL_FIELD not in t.refused:
            cache_control["ttl"] = _cache_ttl.get()
        payload["system"] = [{"type": "text", "text": system, "cache_control": cache_control}]
    if temperature is not None and "temperature" not in t.refused:
        payload["temperature"] = temperature
    return payload


def _schema_rejected(body: Any, payload: dict[str, Any]) -> bool:
    """Whether a 400 points inside the schema this request sent (a keyword the
    API does not take). That rejects this schema, not the model's structured
    output, so it is never learned for the model."""
    sent = payload.get("output_config")
    return (
        isinstance(sent, dict)
        and "format" in sent
        and traits.names_inside(body, "output_config.format")
    )


def _refusal(model: str, r: httpx.Response, payload: dict[str, Any]) -> str | None:
    """What a 400 refused, for a re-send without it: `_SCHEMA_REJECTED` for this
    request's schema (dropped for this call alone), `_LEARNED` for a limit or a
    field the model does not take (remembered for the model), None for no refusal."""
    if r.status_code != 400:
        return None
    try:
        body = r.json()
    except Exception:  # noqa: BLE001 — an undecodable body is not a refusal
        return None
    if _schema_rejected(body, payload):
        return _SCHEMA_REJECTED
    if traits.learn_output_limit(model, body):
        return _LEARNED
    if traits.learn_refusal(model, body, payload, _OPTIONAL):
        return _LEARNED
    if _asked_one_hour(payload) and traits.names(body, "ttl"):
        traits.traits(model).refused.add(traits.CACHE_TTL_FIELD)
        return _LEARNED
    return None


def _thinking_tokens(data: dict[str, Any]) -> int:
    details = (data.get("usage") or {}).get("output_tokens_details") or {}
    raw = details.get("thinking_tokens") if isinstance(details, dict) else 0
    return int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 0


async def _post(
    client: Any, model: str, api_key: str, payload: dict[str, Any], who: customer.Customer
) -> httpx.Response:
    from server.settings import settings

    root = settings.anthropic_base_url.rstrip("/")
    headers = {
        "x-api-key": api_key,
        "anthropic-version": _API_VERSION,
        "Content-Type": "application/json",
        **customer.headers(who),
    }
    if root != _ANTHROPIC_ROOT:
        headers["Authorization"] = f"Bearer {api_key}"  # what gateways in front of it take
    r: httpx.Response = await client.post(
        f"{root}/v1/messages",
        headers=headers,
        json=payload,
        timeout=settings.llm_request_timeout_s,
    )
    return r


class AnthropicLLMClient:
    # The module that reports this client's usage (usage meter).
    usage_reporter: ClassVar[str] = "server.llm.billing"
    provider = "anthropic"

    def __init__(self, model: str, *, api_key: str | None = None) -> None:
        self.model = model
        self._api_key = provider_key("anthropic") if api_key is None else api_key
        if not self._api_key and not gateway.keyless():
            raise RuntimeError(
                "ANTHROPIC_API_KEY not set; AnthropicLLMClient requires a key. "
                "Use LOOM_LLM_PROVIDER=fake for local dev."
            )

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
        temperature: float | None = 0.0,
    ) -> LLMResult:
        # Before the gateway token and outside `recording`: a call naming no
        # customer is the caller's to fix, not a provider failure.
        who = await customer.require()
        from server.observability.cost_accumulator import named_price
        from server.observability.genai import provider_call
        from server.observability.provider_health import recording

        system, schema, json_mode = _json_request(system, response_format)
        # The `llm.<stage>` span covers the WHOLE retry loop, so its duration is
        # the latency the caller paid; each request sent is a span of its own under it.
        with provider_call(provider=self.provider, model=self.model) as gen:
            billed = Billed(named_price(self.provider, self.model), gen)
            # Retries exhausted or non-retryable: health reports a
            # configured-but-failing provider. Cancellation is not recorded.
            with (
                unavailable_after_retries(self.provider, self.model),
                recording("anthropic:messages"),
            ):
                data = await self._send(
                    system, user, max_tokens, temperature, schema, who, gen, billed
                )
            text = "".join(
                str(block.get("text", ""))
                for block in (data.get("content") or [])
                if block.get("type") == "text"
            )
            if json_mode:
                text = strip_code_fence(text)
            total = billed.total()  # tokens_in counts the cache shares in: Usage.total_input
            # Bounded prompt + completion, and the prompt-version link. Here
            # rather than at the call sites because this is the only place
            # that holds the system prompt, the user prompt AND the model's
            # reply together — and it covers every caller by construction.
            gen.record_content(system=system, user=user, output=text or "")
        return LLMResult(
            text=text or "",
            tokens_in=total.total_input,
            tokens_out=total.output,
            provider=self.provider,
            model=self.model,
            cached_input_tokens=total.cache_read,
            cache_write_input_tokens=total.cache_write_5m + total.cache_write_1h,
            stop_reason=str(data.get("stop_reason") or ""),
        )

    async def _send(
        self,
        system: str,
        user: str,
        max_tokens: int,
        temperature: float | None,
        schema: dict[str, Any] | None,
        who: customer.Customer,
        gen: ProviderCall,
        billed: Billed,
    ) -> dict[str, Any]:
        """The body of the call's last reply, each reply it reads, retries included, added
        to `billed`. A refusal and a starved reply are re-sent by the rules in
        server/llm/traits.py. Each request goes through `gen.send`, which gives it its own
        span."""
        from server.settings import settings

        client = _http_client()
        # Kept across the retries, so a retry sends the cap a re-send raised.
        payload = _payload(self.model, system, user, max_tokens, temperature, schema)
        root = settings.anthropic_base_url.rstrip("/")
        key = await gateway.bearer(self._api_key, root)  # an outage is the provider's
        async for attempt in retrying(self.provider):
            with attempt:
                r = await gen.send(_post(client, self.model, key, payload, who))
                # Each answer but the last may be re-sent (a refusal rebuilt, a
                # thinking-starved reply with room): at most traits.MAX_RESENDS per attempt,
                # of any kind.
                for _ in range(traits.MAX_RESENDS):
                    refused = _refusal(self.model, r, payload)
                    if refused is None:
                        data = self._read(r, payload, billed)
                        again = _resend_cut(self.model, max_tokens, data, payload)
                        if again is None:
                            return data
                        payload = again
                    else:
                        if refused == _SCHEMA_REJECTED:
                            schema = None  # the directive still names it
                        # Without what it refused, at a first send's cap.
                        payload = _payload(
                            self.model, system, user, max_tokens, temperature, schema
                        )
                    r = await gen.send(_post(client, self.model, key, payload, who))
                return self._read(r, payload, billed)
        raise RuntimeError("LLM retry loop exited without result")

    def _read(self, r: httpx.Response, payload: dict[str, Any], billed: Billed) -> dict[str, Any]:
        """The body of an answer that is no HTTP error to `payload`. Every reply read is
        billed and teaches the model's reserve, so it is added to `billed`, which records it
        on its request's span, and noted (`_note`) here."""
        _raise_for_status(r, "anthropic:messages")
        data: dict[str, Any] = r.json()
        billed.add(_usage(data, _asked_one_hour(payload)))
        _note(self.model, data)
        return data
