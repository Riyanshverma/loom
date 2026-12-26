"""OpenAI's Responses API client, and the call it shares with `LocalLLMClient`.

`OpenAILLMClient` sends one `POST <openai_base_url>/responses` per completion;
`LocalLLMClient` (server/llm/local.py) is the same client speaking chat
completions (server/llm/chat_completions.py) to a server the operator runs. Each
API owns its request and its reply (a `Wire`). The call around them is shared:
bounded retries on transient transport, rate-limit and 5xx answers over the
process-wide model client, the bearer and the customer headers, the re-sends that
server/llm/traits.py learns from, the call and request spans, provider health, the cost
report and the content capture.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

import httpx

from server.clients._http import get_model_client as _http_client
from server.clients._http_errors import raise_for_status_with_detail as _raise_for_status
from server.clients._retry import unavailable_after_retries
from server.core.provider_keys import provider_key
from server.llm import customer, gateway, traits
from server.llm._retry import retrying
from server.llm.billing import Billed, Usage
from server.llm.client import LLMResult

if TYPE_CHECKING:
    from server.observability.genai import ProviderCall


@dataclass(frozen=True)
class Call:
    """What one completion asks for, before the model's traits shape the request."""

    system: str
    user: str
    max_tokens: int
    response_format: Mapping[str, Any] | None
    temperature: float | None
    # The client's own reasoning effort ('' = the pin, else the lowest the model takes).
    effort: str


@dataclass(frozen=True)
class Reply:
    """One answer, read the same way from either API."""

    text: str
    # The whole prompt, its cached share included.
    tokens_in: int
    tokens_out: int
    # The prompt's share served from the provider's prefix cache, billed at a
    # discount. Extraction sends a long static system prompt on every call, so
    # the hit rate drives its latency and spend.
    cached_in: int
    # Reasoning tokens, counted in tokens_out and in the output cap.
    hidden: int
    # In chat completions' words: "stop", "length", "content_filter", "refusal".
    stop_reason: str
    # Whether the reply showed reasoning whatever its count: a block its content opened
    # with `<think>`, a reasoning field or item. A starved reply that reports no count
    # teaches a reserve only with it (traits.note_reply).
    reasoned: bool = False

    @property
    def starved(self) -> bool:
        return is_starved(self.stop_reason, self.text)

    @property
    def usage(self) -> Usage:
        """Its tokens as the ledger prices them: the prompt count includes the cached
        share, which bills at a discount."""
        return Usage(
            self.tokens_in - self.cached_in,
            self.tokens_out,
            cache_read=self.cached_in,
            reasoning=self.hidden,
        )


def is_starved(stop_reason: str, text: str) -> bool:
    """A reply that hit the cap with no visible text. A function rather than the property
    alone, so the judges that re-send such a reply can fingerprint it."""
    return stop_reason == "length" and not text.strip()


class Wire(Protocol):
    """One API's request and reply."""

    @property
    def path(self) -> str:
        """Appended to the API root."""
        ...

    @property
    def optional(self) -> tuple[str, ...]:
        """Top-level fields a model may refuse; traits.refused_field drops them."""
        ...

    def payload(self, model: str, call: Call) -> dict[str, Any]: ...

    def cap_field(self, payload: Mapping[str, Any]) -> str | None:
        """The field of `payload` that carries the output cap, if any."""
        ...

    def effort(self, payload: Mapping[str, Any]) -> str:
        """The reasoning effort `payload` asks for ('' for none)."""
        ...

    def reply(self, data: Any) -> Reply: ...


def count(data: Any, *path: str) -> int:
    """The token count at `path` in an answer's JSON; 0 when absent or not a number."""
    for key in path:
        data = data.get(key) if isinstance(data, dict) else None
    if isinstance(data, bool) or not isinstance(data, (int, float)):
        return 0
    return max(0, int(data))


def effort_for(model: str, wanted: str = "") -> str:
    """The reasoning effort to ask `model` for. Loom's calls are structured
    extraction, judging and grounded synthesis, so the default is the lowest
    the model takes ('none' until it names a higher floor), and
    `llm_openai_reasoning_effort` pins one. `wanted`, a client's own effort,
    replaces both. Neither goes below the model's floor."""
    from server.settings import settings

    floor = traits.traits(model).effort or traits.EFFORT_ORDER[0]
    wanted = wanted or settings.llm_openai_reasoning_effort.strip()
    if wanted in traits.EFFORT_ORDER and floor in traits.EFFORT_ORDER:
        return max(wanted, floor, key=traits.EFFORT_ORDER.index)
    return wanted or floor


def _error_body(r: httpx.Response) -> Any:
    """The decoded body of a 400, which the refusal readers learn from; None for any
    other status or a body that is not JSON."""
    if r.status_code != 400:
        return None
    try:
        return r.json()
    except Exception:  # noqa: BLE001 — an undecodable 400 teaches nothing; the caller raises it
        return None


def learn_from_refusal(wire: Wire, model: str, r: httpx.Response, payload: dict[str, Any]) -> bool:
    """Whether a 400 taught something about the model (the call is then re-sent)."""
    body = _error_body(r)
    if body is None:
        return False
    if traits.learn_output_limit(model, body):
        return True
    if traits.starved_error(body):
        # A starved 400 refuses no field, even when its param names the cap: `resend_starved`
        # re-sends it when it has room, and the caller raises it when not.
        return False
    return traits.learn_refusal(model, body, payload, wire.optional, wire.effort(payload))


def resend_starved(
    wire: Wire, model: str, cap: int, r: httpx.Response, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """The request to re-send when `r` is a starved 400 (`traits.starved_error`), noted
    as a cut reply that showed reasoning (`traits.note_reply`): `payload` at
    `traits.resend_payload`'s cap from `cap`, the caller's own. None for any other answer,
    or when `payload` already had the room. The rule is in server/llm/traits.py."""
    cap_field = wire.cap_field(payload)
    body = _error_body(r)
    if cap_field is None or body is None or not traits.starved_error(body):
        return None
    traits.note_reply(model, 0, starved=True, reasoned=True)
    return traits.resend_payload(model, cap, payload, cap_field)


def _resend_cut(
    wire: Wire, model: str, cap: int, reply: Reply, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """The request to re-send when `reply`, the answer to `payload`, hit its cap with no
    visible text: `payload` at `traits.resend_payload`'s cap from `cap`, the caller's own.
    None for any other reply, or when `payload` already had the room."""
    cap_field = wire.cap_field(payload)
    if cap_field is None or not reply.starved:
        return None
    return traits.resend_payload(model, cap, payload, cap_field)


# The Responses API refuses a smaller `max_output_tokens`.
_LEAST_OUTPUT_TOKENS = 16


@dataclass(frozen=True)
class Responses:
    """The Responses API wire. Every request sets `store: false`, so the provider
    keeps no response to retrieve later, and none carries `previous_response_id`,
    `tools` or `prompt`."""

    path: str = "/responses"
    # Fields a model may refuse (server/llm/traits.py learns which from its 400s).
    # The cap is not one: a call is never sent uncapped.
    optional: tuple[str, ...] = ("temperature", "reasoning")

    def payload(self, model: str, call: Call) -> dict[str, Any]:
        """The request this call would like to send, minus what the model refused."""
        t = traits.traits(model)
        # The output cap counts hidden reasoning, so the model's learned reserve
        # rides on top of the caller's cap.
        cap = max(traits.output_cap(model, call.max_tokens), _LEAST_OUTPUT_TOKENS)
        # The system prompt is the first input message, not `instructions`: a
        # `json_object` format needs the word "json" in an input message, and
        # Loom's prompts say it in the system prompt. Prompt caching here is
        # automatic and prefix-based (≥ 1,024 tokens, no breakpoint to place):
        # the cached run is the system message followed by however much of the
        # user message repeats.
        payload: dict[str, Any] = {
            "model": model,
            "input": [
                *([{"role": "developer", "content": call.system}] if call.system else []),
                {"role": "user", "content": call.user},
            ],
            "store": False,
            "max_output_tokens": cap,
        }
        if "reasoning" not in t.refused:
            payload["reasoning"] = {"effort": effort_for(model, call.effort)}
        if call.temperature is not None and "temperature" not in t.refused:
            payload["temperature"] = call.temperature
        if call.response_format is not None:
            payload["text"] = {"format": _text_format(call.response_format)}
        return payload

    def cap_field(self, payload: Mapping[str, Any]) -> str | None:
        return "max_output_tokens"

    def effort(self, payload: Mapping[str, Any]) -> str:
        reasoning = payload.get("reasoning")
        return str(reasoning.get("effort") or "") if isinstance(reasoning, dict) else ""

    def reply(self, data: Any) -> Reply:
        """The text of the `output_text` parts of the message items (reasoning
        items carry none), and the usage."""
        items = [item for item in data.get("output") or [] if isinstance(item, dict)]
        parts = [
            part
            for item in items
            if item.get("type") == "message"
            for part in item.get("content") or []
            if isinstance(part, dict)
        ]
        tokens_in = count(data, "usage", "input_tokens")
        return Reply(
            text="".join(str(p.get("text") or "") for p in parts if p.get("type") == "output_text"),
            tokens_in=tokens_in,
            tokens_out=count(data, "usage", "output_tokens"),
            cached_in=min(count(data, "usage", "input_tokens_details", "cached_tokens"), tokens_in),
            hidden=count(data, "usage", "output_tokens_details", "reasoning_tokens"),
            stop_reason=_stop_reason(data, parts),
            reasoned=any(item.get("type") == "reasoning" for item in items),
        )


# Why a Responses reply is incomplete, in chat completions' words (others as given).
_INCOMPLETE = {"max_output_tokens": "length"}


def _stop_reason(data: Mapping[str, Any], parts: list[dict[str, Any]]) -> str:
    """The reply's status in the words callers read (`LLMResult.stop_reason`)."""
    if any(p.get("type") == "refusal" for p in parts):
        return "refusal"
    status = str(data.get("status") or "")
    if status == "completed":
        return "stop"
    details = data.get("incomplete_details")
    reason = str(details.get("reason") or "") if isinstance(details, dict) else ""
    return _INCOMPLETE.get(reason, reason or status)


def _text_format(response_format: Mapping[str, Any]) -> dict[str, Any]:
    """A chat-completions `response_format` as the Responses `text.format`: a JSON
    schema's `name`, `schema` and `strict` sit beside its `type`."""
    if response_format.get("type") == "json_schema":
        return {"type": "json_schema", **(response_format.get("json_schema") or {})}
    return dict(response_format)


# The HTTP status that a failed Responses reply's `error.code` stands for; any
# other code is the request's problem, as a 400.
_FAILED_STATUS = {"server_error": 500, "rate_limit_exceeded": 429}


def _raise_for_failed(data: Any, url: str, source: str) -> None:
    """A 200 whose body says the response failed (`status: "failed"`) raises the
    HTTP error that its `error.code` stands for, so the retries, the fallback and
    provider health treat it as that error."""
    if not isinstance(data, dict) or data.get("status") != "failed":
        return
    error = data.get("error")
    if not isinstance(error, dict):
        error = {}
    status = _FAILED_STATUS.get(str(error.get("code") or ""), 400)
    request = httpx.Request("POST", url)
    _raise_for_status(httpx.Response(status, json={"error": error}, request=request), source)


async def _post(
    client: Any, url: str, headers: dict[str, str], payload: dict[str, Any]
) -> httpx.Response:
    from server.settings import settings

    r: httpx.Response = await client.post(
        url, headers=headers, json=payload, timeout=settings.llm_request_timeout_s
    )
    return r


class OpenAILLMClient:
    # The module that reports this client's usage (usage meter).
    usage_reporter: ClassVar[str] = "server.llm.billing"
    provider = "openai"
    # What /v1/health and an error's detail call this client's calls.
    _source = "openai:responses"
    # The API the client speaks.
    _wire: Wire = Responses()
    # Whether the client refuses to start without OPENAI_API_KEY.
    _needs_key = True
    # This client's own reasoning effort ('' = the pin, else the lowest the model takes).
    reasoning_effort = ""

    def __init__(
        self, model: str, *, api_key: str | None = None, reasoning_effort: str = ""
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort
        self._api_key = ""
        if self._needs_key:
            self._api_key = provider_key("openai") if api_key is None else api_key
            if not self._api_key and not gateway.keyless():
                raise RuntimeError(
                    "OPENAI_API_KEY not set; OpenAILLMClient requires a key. "
                    "Use LOOM_LLM_PROVIDER=fake for local dev."
                )

    def _root(self) -> str:
        from server.settings import settings

        return settings.openai_base_url

    @property
    def _price_model(self) -> str:
        """The price-table name its calls are reported under."""
        from server.observability.cost_accumulator import named_price

        return named_price(self.provider, self.model)

    async def _headers(self, url: str) -> dict[str, str]:
        bearer = await gateway.bearer(self._api_key, url)  # an outage is the provider's
        return {"Authorization": f"Bearer {bearer}"}

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, str] | None = None,
        temperature: float | None = 0.0,
    ) -> LLMResult:
        # Before the gateway token and outside `recording`: a call naming no
        # customer is the caller's to fix, not a provider failure.
        who = await customer.require()
        call = Call(
            system=system,
            user=user,
            max_tokens=max_tokens,
            response_format=response_format,
            temperature=temperature,
            effort=self.reasoning_effort,
        )
        from server.observability.genai import provider_call
        from server.observability.provider_health import recording

        # The `llm.<stage>` span covers the WHOLE retry loop, so its duration is
        # the latency the caller paid; each request sent is a span of its own under it.
        with provider_call(provider=self.provider, model=self.model) as gen:
            billed = Billed(self._price_model, gen)
            # A failure after the retries (or a non-retryable one, or an
            # unreadable answer) marks the provider failing for /v1/health.
            with unavailable_after_retries(self.provider, self.model), recording(self._source):
                reply = await self._send(call, who, gen, billed)
            # The content of the reply the caller gets, on the request that answered.
            gen.record_content(system=call.system, user=call.user, output=reply.text)
        total = billed.total()
        return LLMResult(
            text=reply.text,
            tokens_in=total.total_input,
            tokens_out=total.output,
            provider=self.provider,
            model=self.model,
            cached_input_tokens=total.cache_read,
            stop_reason=reply.stop_reason,
        )

    async def _send(
        self, call: Call, who: customer.Customer, gen: ProviderCall, billed: Billed
    ) -> Reply:
        """The call's answer, each reply it reads, retries included, added to `billed`.
        A refusal and a starved reply are re-sent by the rules in server/llm/traits.py.
        Each request goes through `gen.send`, which gives it its own span."""
        client = _http_client()
        wire, model = self._wire, self.model
        url = f"{self._root().rstrip('/')}{wire.path}"
        headers = {
            **await self._headers(url),
            "Content-Type": "application/json",
            **customer.headers(who),
        }
        # Kept across the retries, so a retry sends the cap a re-send raised.
        payload = wire.payload(model, call)
        async for attempt in retrying(self.provider):
            with attempt:
                r = await gen.send(_post(client, url, headers, payload))
                # Each answer but the last may be re-sent (a starved 400 or a cut reply with
                # room, a refusal rebuilt): at most traits.MAX_RESENDS per attempt, of any
                # kind.
                for _ in range(traits.MAX_RESENDS):
                    again = resend_starved(wire, model, call.max_tokens, r, payload)
                    if again is not None:
                        payload = again
                    elif learn_from_refusal(wire, model, r, payload):
                        # Without what it refused, at a first send's cap.
                        payload = wire.payload(model, call)
                    else:
                        reply = self._read(url, r, gen, billed)
                        again = _resend_cut(wire, model, call.max_tokens, reply, payload)
                        if again is None:
                            return reply
                        payload = again
                    r = await gen.send(_post(client, url, headers, payload))
                return self._read(url, r, gen, billed)
        raise RuntimeError("LLM retry loop exited without result")

    def _read(self, url: str, r: httpx.Response, gen: ProviderCall, billed: Billed) -> Reply:
        """The reply of an answer that is neither an HTTP error nor a failed response. Every
        reply read is billed and teaches the model's reserve, so it is added to `billed`,
        which records it on its request's span, and noted (`traits.note_reply`) here."""
        _raise_for_status(r, self._source)
        data = r.json()
        try:
            _raise_for_failed(data, url, self._source)
        except httpx.HTTPStatusError as e:
            # The request that brought it failed, and its span ends before a retry's wait.
            gen.fail(e)
            raise
        reply = self._wire.reply(data)
        billed.add(reply.usage)
        traits.note_reply(self.model, reply.hidden, starved=reply.starved, reasoned=reply.reasoned)
        return reply
