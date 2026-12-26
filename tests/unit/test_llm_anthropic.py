"""Unit tests for the Anthropic LLM client + provider selection.

Network is monkey-patched out: a stub stands in for the shared httpx
client and records the payload, so the tests pin the wire contract
(Messages API shape, JSON-mode directive + fence stripping, model-gated
temperature omission, usage mapping) without a key.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

import server.llm.anthropic as anthropic_mod
from server.core.errors import ProviderUnavailableError
from server.llm import traits
from server.llm.anthropic import AnthropicLLMClient
from server.llm.client import _build_llm_client
from server.llm.fake import FakeLLMClient
from server.observability import cost_accumulator


class _Response:
    def __init__(self, data: dict, status: int = 200) -> None:
        self._data = data
        self.status_code = status
        self.reason_phrase = ""
        self.text = str(data)
        self.request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("refused", request=self.request, response=self)  # type: ignore[arg-type]

    def json(self) -> dict:
        return self._data


class _StubHTTP:
    """Stands in for the shared httpx.AsyncClient; records each post."""

    def __init__(self, data: dict) -> None:
        self._data = data
        self.calls: list[dict] = []

    async def post(self, url: str, *, headers: dict, json: dict, **kwargs: object) -> _Response:
        # **kwargs swallows httpx-only params (timeout) the client passes.
        self.calls.append({"url": url, "headers": headers, "json": json})
        return _Response(self._data)


def _canned(text: str = "hello", tokens=(12, 7)) -> dict:
    return {
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1]},
    }


@pytest.fixture
def keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


@pytest.fixture(autouse=True)
def _fresh_traits(monkeypatch: pytest.MonkeyPatch) -> None:
    # A starved reply teaches its model a reserve; each test has its own.
    monkeypatch.setattr(traits, "_TRAITS", {})


@pytest.mark.asyncio
async def test_complete_payload_shape(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    stub = _StubHTTP(_canned())
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-haiku-4-5")

    result = await client.complete("be terse", "say hello", max_tokens=256)

    call = stub.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    assert call["headers"]["x-api-key"] == "test-key"
    assert "Authorization" not in call["headers"]  # Anthropic itself takes only x-api-key
    assert call["headers"]["anthropic-version"] == anthropic_mod._API_VERSION
    body = call["json"]
    assert body["model"] == "claude-haiku-4-5"
    # system is sent as a block with a cache breakpoint: the static prefix of
    # every loom call, served from Anthropic's prompt cache on the next call
    assert body["system"] == [
        {"type": "text", "text": "be terse", "cache_control": {"type": "ephemeral"}}
    ]
    assert body["max_tokens"] == 256  # required by the Messages API
    assert body["temperature"] == 0.0  # deterministic default, like OpenAI's
    assert body["messages"] == [{"role": "user", "content": "say hello"}]
    assert result.text == "hello"
    assert (result.tokens_in, result.tokens_out) == (12, 7)
    assert (result.provider, result.model) == ("anthropic", "claude-haiku-4-5")


@pytest.mark.asyncio
async def test_json_mode_uses_directive_not_prefill(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    """{"type": "json_object"} has no Messages-API parameter; the client
    appends a JSON-only directive to the system prompt and strips any
    markdown fences from the reply. Assistant-prefill 400s on current
    non-Haiku models, so there must be NO prefill turn."""
    stub = _StubHTTP(_canned(text='```json\n{"facts": []}\n```'))
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-haiku-4-5")

    result = await client.complete("extract", "msgs", response_format={"type": "json_object"})

    body = stub.calls[0]["json"]
    assert body["messages"] == [{"role": "user", "content": "msgs"}]
    system_text = body["system"][0]["text"]  # one cached text block
    assert system_text.startswith("extract")
    assert anthropic_mod._JSON_DIRECTIVE in system_text
    assert result.text == '{"facts": []}'


_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["peers"],
    "properties": {"peers": {"type": "array", "items": {"type": "string"}}},
}
_SCHEMA_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "judgement", "strict": True, "schema": _SCHEMA},
}


@pytest.mark.asyncio
async def test_a_json_schema_is_sent_as_structured_output_and_in_the_directive(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """A chat-completions json_schema format becomes the Messages API's
    output_config.format, and its schema is written into the JSON directive."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_anthropic_effort", "low")
    stub = _StubHTTP(_canned(text='```json\n{"peers": []}\n```'))
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    result = await AnthropicLLMClient(model="claude-a").complete(
        "judge", "notes", response_format=_SCHEMA_FORMAT
    )

    body = stub.calls[0]["json"]
    assert body["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": _SCHEMA},
    }
    system_text = body["system"][0]["text"]
    assert system_text.startswith("judge\n\n" + anthropic_mod._JSON_DIRECTIVE)
    assert '"required": ["peers"]' in system_text
    assert result.text == '{"peers": []}'


@pytest.mark.asyncio
async def test_a_json_schema_keeps_its_directive_where_output_config_is_refused(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    refusal = {
        "type": "error",
        "error": {"message": "output_config: Extra inputs are not permitted"},
    }
    stub = _SeqHTTP([(refusal, 400), _canned('{"peers": []}')])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    await AnthropicLLMClient(model="claude-old").complete(
        "judge", "notes", response_format=_SCHEMA_FORMAT
    )

    assert stub.calls[0]["json"]["output_config"]["format"]["schema"] == _SCHEMA
    resent = stub.calls[1]["json"]
    assert "output_config" not in resent
    assert '"required": ["peers"]' in resent["system"][0]["text"]


@pytest.mark.asyncio
async def test_an_effort_refusal_keeps_the_schema_format_on_later_requests(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """A 400 naming only output_config.effort drops the effort for the model, and
    a later schema request still sends output_config.format."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_anthropic_effort", "low")
    refusal = {
        "type": "error",
        "error": {"message": "output_config.effort: Extra inputs are not permitted"},
    }
    stub = _SeqHTTP([(refusal, 400), _canned("{}"), _canned('{"peers": []}')])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-no-effort")

    await client.complete("extract", "msgs", response_format={"type": "json_object"})
    await client.complete("judge", "notes", response_format=_SCHEMA_FORMAT)

    assert stub.calls[0]["json"]["output_config"] == {"effort": "low"}
    assert "output_config" not in stub.calls[1]["json"]
    assert stub.calls[2]["json"]["output_config"] == {
        "format": {"type": "json_schema", "schema": _SCHEMA}
    }


@pytest.mark.asyncio
async def test_a_format_refusal_keeps_the_effort(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_anthropic_effort", "low")
    refusal = {
        "type": "error",
        "error": {
            "message": "structured output is not supported for this model",
            "param": "output_config.format",
        },
    }
    stub = _SeqHTTP([(refusal, 400), _canned('{"peers": []}')])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    await AnthropicLLMClient(model="claude-no-format").complete(
        "judge", "notes", response_format=_SCHEMA_FORMAT
    )

    assert stub.calls[1]["json"]["output_config"] == {"effort": "low"}
    assert '"required": ["peers"]' in stub.calls[1]["json"]["system"][0]["text"]


_OTHER_SCHEMA = {
    "type": "object",
    "properties": {"facts": {"type": "array", "items": {"type": "string"}}},
    "required": ["facts"],
}


@pytest.mark.parametrize(
    "error",
    [
        {
            "message": "For 'string' type, property 'minLength' is not supported",
            "param": "output_config.format.schema.properties.name.minLength",
        },
        {
            "message": "output_config.format.schema: For 'string' type, "
            "property 'minLength' is not supported"
        },
    ],
)
@pytest.mark.asyncio
async def test_a_rejected_schema_drops_the_format_for_that_request_alone(
    monkeypatch: pytest.MonkeyPatch, keyed, error: dict
) -> None:
    """A 400 pointing inside the sent schema re-sends that call without the
    format, and a later request with another schema still sends its format."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_anthropic_effort", "low")
    stub = _SeqHTTP(
        [({"type": "error", "error": error}, 400), _canned('{"peers": []}'), _canned("{}")]
    )
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-schema")
    other = {"type": "json_schema", "json_schema": {"name": "facts", "schema": _OTHER_SCHEMA}}

    await client.complete("judge", "notes", response_format=_SCHEMA_FORMAT)
    await client.complete("extract", "msgs", response_format=other)

    resent = stub.calls[1]["json"]
    assert resent["output_config"] == {"effort": "low"}
    assert '"required": ["peers"]' in resent["system"][0]["text"]
    assert stub.calls[2]["json"]["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": _OTHER_SCHEMA},
    }
    assert traits.traits("claude-schema").refused == set()


@pytest.mark.asyncio
async def test_json_object_sends_no_output_format(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    stub = _StubHTTP(_canned(text="{}"))
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    await AnthropicLLMClient(model="claude-a").complete(
        "extract", "msgs", response_format={"type": "json_object"}
    )

    assert "output_config" not in stub.calls[0]["json"]


@pytest.mark.asyncio
async def test_json_mode_with_empty_system_is_directive_only(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    stub = _StubHTTP(_canned(text="{}"))
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-haiku-4-5")

    await client.complete("", "msgs", response_format={"type": "json_object"})

    assert stub.calls[0]["json"]["system"][0]["text"] == anthropic_mod._JSON_DIRECTIVE


@pytest.mark.asyncio
async def test_a_refused_temperature_is_dropped_and_never_sent_again(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    refusal = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "`temperature` is deprecated for this model.",
        },
    }
    stub = _SeqHTTP([(refusal, 400), _canned(), _canned()])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-new")

    assert (await client.complete("sys", "user")).text == "hello"
    await client.complete("sys", "user")

    assert "temperature" in stub.calls[0]["json"]
    assert "temperature" not in stub.calls[1]["json"]  # the re-send
    assert "temperature" not in stub.calls[2]["json"]  # the next call, from the start
    assert len(stub.calls) == 3


def _cache_controls(stub: _StubHTTP) -> list[dict]:
    return [call["json"]["system"][0]["cache_control"] for call in stub.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        # The Messages API's own shape: the path leads the message.
        {
            "type": "invalid_request_error",
            "message": "system.0.cache_control.ttl: Extra inputs are not permitted",
        },
        # A gateway that names the field in `param` and not in its message.
        {"message": "Extra inputs are not permitted", "param": "system.0.cache_control.ttl"},
        {"type": "invalid_request_error", "message": "unknown field `ttl`"},
        # Prose that capitalises the field.
        {"message": "1-hour cache TTL is not supported for this model"},
    ],
)
async def test_a_refused_cache_lifetime_is_dropped_and_never_sent_again(
    monkeypatch: pytest.MonkeyPatch, keyed, error: dict
) -> None:
    """A gateway or model that refuses the lifetime answers the same call on the
    five-minute default, and later calls in the scope no longer ask."""
    stub = _SeqHTTP([({"type": "error", "error": error}, 400), _canned(), _canned()])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-sonnet-5-5")

    with anthropic_mod.cache_ttl("1h"):
        assert (await client.complete("sys", "user")).text == "hello"
        await client.complete("sys", "user")

    assert _cache_controls(stub) == [
        {"type": "ephemeral", "ttl": "1h"},
        {"type": "ephemeral"},  # the re-send
        {"type": "ephemeral"},  # the next call, from the start
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "prompt is too long",
        # The whole object refused: a re-send without the lifetime still carries it.
        "system.0.cache_control: Extra inputs are not permitted",
    ],
)
async def test_a_400_that_does_not_name_the_cache_lifetime_keeps_it(
    monkeypatch: pytest.MonkeyPatch, keyed, message: str
) -> None:
    refusal = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    stub = _SeqHTTP([(refusal, 400), _canned()])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-sonnet-5-5")

    with anthropic_mod.cache_ttl("1h"):
        with pytest.raises(httpx.HTTPStatusError):
            await client.complete("sys", "user")
        await client.complete("sys", "user")

    assert _cache_controls(stub) == [{"type": "ephemeral", "ttl": "1h"}] * 2


_TTL_REFUSAL = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": "system.0.cache_control.ttl: Extra inputs are not permitted",
    },
}


@pytest.mark.asyncio
async def test_a_400_naming_a_lifetime_the_request_did_not_send_is_not_re_sent(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """A 400 naming `ttl` on a request that sent no lifetime raises after one request."""
    stub = _SeqHTTP([(_TTL_REFUSAL, 400), _canned()])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    with pytest.raises(httpx.HTTPStatusError):
        await AnthropicLLMClient(model="claude-sonnet-5-5").complete("sys", "user")

    assert _cache_controls(stub) == [{"type": "ephemeral"}]


@pytest.mark.asyncio
async def test_a_lifetime_refusal_is_re_sent_once(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    """A re-send without the lifetime that is refused the same way raises."""
    stub = _SeqHTTP([(_TTL_REFUSAL, 400), (_TTL_REFUSAL, 400), _canned()])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    with anthropic_mod.cache_ttl("1h"), pytest.raises(httpx.HTTPStatusError):
        await AnthropicLLMClient(model="claude-sonnet-5-5").complete("sys", "user")

    assert _cache_controls(stub) == [{"type": "ephemeral", "ttl": "1h"}, {"type": "ephemeral"}]


@pytest.mark.asyncio
async def test_a_write_after_a_refused_lifetime_is_billed_as_a_five_minute_write(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """The re-send asked for no lifetime, so a reply without the per-lifetime split is
    a five-minute write, $2.50 per million tokens here, though the scope says one hour."""
    written = _canned(tokens=(0, 0))
    written["usage"]["cache_creation_input_tokens"] = 1_000_000
    stub = _SeqHTTP([(_TTL_REFUSAL, 400), written])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    acc = cost_accumulator.begin_op()

    with anthropic_mod.cache_ttl("1h"):
        await AnthropicLLMClient(model="claude-sonnet-5-5").complete("sys", "user")

    assert _cache_controls(stub) == [{"type": "ephemeral", "ttl": "1h"}, {"type": "ephemeral"}]
    assert acc.cost_usd == pytest.approx(2.5)


@pytest.mark.asyncio
async def test_the_cache_lifetime_ends_with_its_scope(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    stub = _StubHTTP(_canned())
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-sonnet-5-5")

    with anthropic_mod.cache_ttl("1h"):
        await client.complete("sys", "inside")
    await client.complete("sys", "after")

    assert _cache_controls(stub) == [{"type": "ephemeral", "ttl": "1h"}, {"type": "ephemeral"}]


@pytest.mark.asyncio
async def test_empty_system_is_omitted(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    stub = _StubHTTP(_canned())
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-haiku-4-5")

    await client.complete("", "just a user turn")

    assert "system" not in stub.calls[0]["json"]


def test_missing_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        AnthropicLLMClient(model="claude-haiku-4-5")


def test_factory_builds_anthropic_when_keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    client = _build_llm_client("anthropic", "claude-haiku-4-5", fake_label="fake-echo-1", warn="w")
    assert isinstance(client, AnthropicLLMClient)


def test_factory_falls_back_to_fake_when_keyless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keyless boot must not crash the OSS dev container — same contract
    as the openai branch."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    client = _build_llm_client("anthropic", "claude-haiku-4-5", fake_label="fake-echo-1", warn="w")
    assert isinstance(client, FakeLLMClient)


def test_provider_inferred_from_override_model() -> None:
    """A stage model-override routes by model name, so opus synthesis can run
    on Anthropic while the global provider stays OpenAI (and vice-versa)."""
    from server.core.llm_provider import provider_for_model

    assert provider_for_model("claude-opus-4-8", "openai") == "anthropic"
    assert provider_for_model("claude-opus-5", "openai") == "anthropic"
    assert provider_for_model("gpt-4o", "anthropic") == "openai"
    assert provider_for_model("o3-mini", "anthropic") == "openai"
    assert provider_for_model("some-local-model", "openai") == "openai"  # default


@pytest.mark.asyncio
async def test_cached_prefix_tokens_are_folded_into_input_and_reported(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """Anthropic reports cached prefix tokens OUTSIDE input_tokens. The
    client folds cache reads and writes into the billed input total and
    reports the read subset as cached_input_tokens, so cost attribution and
    the prompt_cache_hit_ratio gauge see the OpenAI-shaped (total, cached)."""
    data = _canned("hi", tokens=(100, 5))
    data["usage"].update({"cache_read_input_tokens": 900, "cache_creation_input_tokens": 0})
    http = _StubHTTP(data)
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: http)
    recorded: dict = {}

    class _Gen:
        def record_usage(self, tokens_in, tokens_out, *, priced, cached_input_tokens=0, **cache):
            recorded.update(tokens_in=tokens_in, tokens_out=tokens_out, cached=cached_input_tokens)

        def record_content(self, **kw):
            pass

        async def send(self, request):
            return await request

    import contextlib

    @contextlib.contextmanager
    def _span(**kw):
        yield _Gen()

    monkeypatch.setattr("server.observability.genai.provider_call", _span)
    client = anthropic_mod.AnthropicLLMClient(model="claude-haiku-4-5")
    result = await client.complete("be terse", "say hello", max_tokens=256)
    assert result.tokens_in == 1000, "uncached 100 + cache read 900"
    assert recorded["tokens_in"] == 1000 and recorded["cached"] == 900


class _FailingHTTP:
    async def post(self, url: str, **kwargs: object) -> None:
        raise httpx.ConnectError("down")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_wait")
async def test_outcomes_reach_provider_health(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    from server.observability import provider_health

    provider_health.reset()
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: _StubHTTP(_canned()))
    await AnthropicLLMClient("claude-haiku-4-5").complete("s", "u")
    assert provider_health.status()["providers"]["anthropic:messages"]["failing"] is False

    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: _FailingHTTP())
    with pytest.raises(ProviderUnavailableError) as down:
        await AnthropicLLMClient("claude-haiku-4-5").complete("s", "u")
    assert isinstance(down.value.__cause__, httpx.ConnectError)
    assert provider_health.status()["degraded"] is True
    provider_health.reset()


class _SeqHTTP(_StubHTTP):
    """Answers each post with the next canned reply (a body, or (body, status))."""

    def __init__(self, replies: list) -> None:
        super().__init__({})
        self._replies = list(replies)

    async def post(self, url: str, *, headers: dict, json: dict, **kwargs: object) -> _Response:
        self.calls.append({"url": url, "headers": headers, "json": dict(json)})
        reply = self._replies[min(len(self.calls), len(self._replies)) - 1]
        body, status = reply if isinstance(reply, tuple) else (reply, 200)
        return _Response(body, status)


def _thought(text: str, thinking: int, stop: str = "end_turn") -> dict:
    content = [{"type": "thinking", "thinking": "", "signature": "x"}]
    if text:
        content.append({"type": "text", "text": text})
    return {
        "stop_reason": stop,
        "content": content,
        "usage": {
            "input_tokens": 50,
            "output_tokens": thinking + len(text),
            "output_tokens_details": {"thinking_tokens": thinking},
        },
    }


@pytest.mark.asyncio
async def test_thinking_a_model_reports_becomes_its_reserve_over_the_callers_cap(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    stub = _SeqHTTP([_thought("yes", 120), _thought("yes", 30)])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-thinker")

    await client.complete("", "judge", max_tokens=200)
    await client.complete("", "judge", max_tokens=10)

    assert stub.calls[0]["json"]["max_tokens"] == 200  # nothing learned yet
    assert stub.calls[1]["json"]["max_tokens"] == 10 + 2 * 120


@pytest.mark.asyncio
async def test_a_reply_starved_by_thinking_is_sent_once_more_with_room(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    stub = _SeqHTTP([_thought("", 10, stop="max_tokens"), _thought("yes", 60)])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    result = await AnthropicLLMClient(model="claude-thinker").complete("", "judge", max_tokens=10)

    assert result.text == "yes"
    assert len(stub.calls) == 2
    from server.settings import settings

    assert stub.calls[1]["json"]["max_tokens"] == 10 + settings.llm_hidden_reasoning_reserve_max


@pytest.mark.asyncio
async def test_a_reply_starved_with_no_thinking_count_gives_the_next_call_room(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """A starved reply whose usage carries no thinking count
    (`output_tokens_details.thinking_tokens`) teaches the starved floor's reserve, so the
    next call goes out with twice the floor over its cap."""
    starved = _thought("", 10, stop="max_tokens")
    del starved["usage"]["output_tokens_details"]
    stub = _SeqHTTP([starved, _thought("yes", 0), _thought("yes", 0)])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-thinker")

    await client.complete("", "judge", max_tokens=10)
    await client.complete("", "judge", max_tokens=10)

    assert stub.calls[2]["json"]["max_tokens"] == 10 + 2 * traits.STARVED_FLOOR


@pytest.mark.asyncio
async def test_a_model_never_starved_keeps_the_bare_cap(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    stub = _SeqHTTP([_thought("yes", 0), _thought("yes", 0)])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-thinker")

    await client.complete("", "judge", max_tokens=10)
    await client.complete("", "judge", max_tokens=10)

    assert [c["json"]["max_tokens"] for c in stub.calls] == [10, 10]


class _Replies:
    """Answers each post with the next reply, raising it when it is an exception."""

    def __init__(self, replies: list) -> None:
        self._replies = list(replies)
        self.calls: list[dict] = []

    async def post(self, url: str, *, headers: dict, json: dict, **kwargs: object) -> object:
        self.calls.append(dict(json))
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _spanned(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[dict]]:
    """The attributes of each request span the calls send, in the order they were sent."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **k: provider.get_tracer(name))
    return lambda: [
        dict(s.attributes or {})
        for s in exporter.get_finished_spans()
        if s.name.startswith("chat ")
    ]


@pytest.mark.asyncio
async def test_a_reply_starved_by_thinking_and_its_re_send_are_both_booked(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """Each request is one ledger entry at its own prompt's rates: a 60,000-token and a
    65,000-token prompt stay under claude-haiku-5-5's 100,000-token tier their sum would
    pass. The result counts both, 5-minute and 1-hour cache writes included, and each
    request's span carries its own prompt and costs what its entry does."""
    model = "claude-haiku-5-5"
    starved = _thought("", 10, stop="max_tokens")
    starved["usage"].update(input_tokens=10_000, cache_creation_input_tokens=50_000)
    answer = _thought("yes", 60)
    answer["usage"].update(
        input_tokens=10_000,
        cache_read_input_tokens=50_000,
        cache_creation_input_tokens=5_000,
        cache_creation={"ephemeral_1h_input_tokens": 5_000, "ephemeral_5m_input_tokens": 0},
    )
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: _SeqHTTP([starved, answer]))
    requests = _spanned(monkeypatch)

    with cost_accumulator.isolated_op() as acc:
        result = await AnthropicLLMClient(model=model).complete("", "judge", max_tokens=10)

    assert (result.text, result.stop_reason) == ("yes", "end_turn")
    assert (result.tokens_in, result.tokens_out) == (125_000, 10 + 63)
    assert (result.cached_input_tokens, result.cache_write_input_tokens) == (50_000, 55_000)
    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (2, 125_000, 73)
    assert (acc.llm_cache_read_tokens, acc.llm_cache_write_tokens) == (50_000, 55_000)
    each = [
        cost_accumulator.turn_cost_usd(
            model, input_tokens=10_000, output_tokens=10, cache_creation_5m_tokens=50_000
        ),
        cost_accumulator.turn_cost_usd(
            model,
            input_tokens=10_000,
            output_tokens=63,
            cache_read_tokens=50_000,
            cache_creation_1h_tokens=5_000,
        ),
    ]
    assert acc.cost_usd == pytest.approx(sum(each))
    assert [r["gen_ai.usage.cost"] for r in requests()] == pytest.approx(each)
    assert [r["gen_ai.usage.input_tokens"] for r in requests()] == [60_000, 65_000]


_MESSAGES = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("connection reset"),
        httpx.Response(529, request=_MESSAGES),
    ],
    ids=["transport", "status"],
)
async def test_a_starved_reply_whose_re_send_is_retried_is_still_booked(
    monkeypatch: pytest.MonkeyPatch, keyed, failure: object
) -> None:
    replies = [
        _Response(_thought("", 10, stop="max_tokens")),
        failure,
        _Response(_thought("yes", 60)),
    ]
    stub = _Replies(replies)
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    with cost_accumulator.isolated_op() as acc:
        result = await AnthropicLLMClient(model="claude-thinker").complete("", "q", max_tokens=10)

    # The retry sends the raised cap again, and its reply is the answer.
    assert len(stub.calls) == 3 and stub.calls[1]["max_tokens"] == stub.calls[2]["max_tokens"]
    assert (result.text, result.tokens_in, result.tokens_out) == ("yes", 100, 10 + 63)
    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (2, 100, 73)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    "failure",
    [None, httpx.ConnectError("connection reset"), httpx.Response(529, request=_MESSAGES)],
    ids=["unretried", "transport", "status"],
)
async def test_a_re_send_cut_again_teaches_the_floors_reserve_and_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch, keyed, failure: object
) -> None:
    """A re-send carries the caller's cap plus the ceiling, and so does the retry of one that
    failed: starved again with no thinking count, it ends the call, since its request
    already had all the room a re-send would ask for, and it teaches the floor's reserve
    as any such reply does, here over the 20 that a first cut reporting 10 thinking tokens
    taught."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 16384)
    again = _thought("", 10, stop="max_tokens")
    del again["usage"]["output_tokens_details"]
    replies = [_Response(_thought("", 10, stop="max_tokens")), _Response(again)]
    stub = _Replies(replies[:1] + ([failure] if failure else []) + replies[1:])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    result = await AnthropicLLMClient(model="claude-thinker").complete("", "q", max_tokens=10)

    assert [c["max_tokens"] for c in stub.calls] == [10, 16394, *([16394] if failure else [])]
    assert (result.text, result.stop_reason) == ("", "max_tokens")
    assert traits.traits("claude-thinker").reserve == 2 * traits.STARVED_FLOOR


@pytest.mark.asyncio
async def test_a_cut_request_that_already_carried_the_ceiling_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """A request whose reserve is at the ceiling already carries the caller's cap plus the
    ceiling, all the room a re-send would ask for: its thinking-starved reply is the call's
    result, and the call counts its one send."""
    from server.settings import settings

    ceiling = settings.llm_hidden_reasoning_reserve_max
    traits.note_hidden("claude-thinker", ceiling)
    stub = _Replies([_Response(_thought("", 10 + ceiling, stop="max_tokens"))])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    with cost_accumulator.isolated_op() as acc:
        result = await AnthropicLLMClient(model="claude-thinker").complete("", "q", max_tokens=10)

    assert [c["max_tokens"] for c in stub.calls] == [10 + ceiling]
    assert (result.text, result.stop_reason) == ("", "max_tokens")
    assert (result.tokens_in, result.tokens_out) == (50, 10 + ceiling)
    assert (acc.llm_calls, acc.llm_output_tokens) == (1, 10 + ceiling)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    "failure", [None, httpx.ConnectError("connection reset")], ids=["unretried", "transport"]
)
async def test_a_re_send_rebuilt_by_a_400_is_a_first_send_again(
    monkeypatch: pytest.MonkeyPatch, keyed, failure: object
) -> None:
    """A thinking-starved reply's re-send, or the retry of one that failed, learns the
    model's output limit from a 400 and is rebuilt at a first send's cap (10 plus the
    reserve the cut taught), so it no longer carries the re-send's room: starved, it is
    re-sent at that limit, and the re-sent reply's count sets the reserve."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 16384)
    limit = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "max_tokens: 16394 > 8192, which is the maximum allowed number of "
            "output tokens for claude-thinker",
        },
    }
    stub = _Replies(
        [
            _Response(_thought("", 10, stop="max_tokens")),
            *([failure] if failure else []),
            _Response(limit, status=400),
            _Response(_thought("", 30, stop="max_tokens")),
            _Response(_thought("yes", 60)),
        ]
    )
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    result = await AnthropicLLMClient(model="claude-thinker").complete("", "q", max_tokens=10)

    retried = [16394] if failure else []
    assert [c["max_tokens"] for c in stub.calls] == [10, 16394, *retried, 10 + 2 * 10, 8192]
    assert (result.text, result.stop_reason) == ("yes", "end_turn")
    assert (result.tokens_in, result.tokens_out) == (150, 10 + 30 + 63)
    learned = traits.traits("claude-thinker")
    assert (learned.reserve, learned.max_output) == (2 * 60, 8192)


@pytest.mark.asyncio
async def test_a_starved_reply_whose_re_send_is_refused_is_still_booked(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    """The call raises the refusal, and the starved reply it was billed for is one ledger
    entry and its request span's usage and cost; the refused request is a failed span."""
    model = "claude-haiku-5-5"
    refused = httpx.Response(400, json={"error": {"message": "bad request"}}, request=_MESSAGES)
    stub = _Replies([_Response(_thought("", 10, stop="max_tokens")), refused])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    requests = _spanned(monkeypatch)

    with cost_accumulator.isolated_op() as acc, pytest.raises(httpx.HTTPStatusError):
        await AnthropicLLMClient(model=model).complete("", "q", max_tokens=10)

    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (1, 50, 10)
    assert acc.cost_usd > 0
    starved, refusal = requests()
    assert starved["gen_ai.usage.input_tokens"] == 50
    assert starved["gen_ai.usage.cost"] == pytest.approx(acc.cost_usd)
    assert refusal["error.type"] == "400" and "gen_ai.usage.cost" not in refusal


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_wait")
async def test_a_starved_reply_whose_re_send_runs_out_of_retries_is_booked_once(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    overloaded = httpx.Response(529, request=_MESSAGES)
    stub = _Replies([_Response(_thought("", 10, stop="max_tokens")), *[overloaded] * 8])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    with cost_accumulator.isolated_op() as acc, pytest.raises(ProviderUnavailableError):
        await AnthropicLLMClient(model="claude-thinker").complete("", "q", max_tokens=10)

    # The re-send was retried, and every retry failed.
    assert len(stub.calls) > 2
    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (1, 50, 10)


@pytest.mark.asyncio
async def test_a_re_sent_reply_sets_the_reserve_by_its_own_thinking(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    stub = _SeqHTTP([_thought("", 10, stop="max_tokens"), _thought("yes", 3000)])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    await AnthropicLLMClient(model="claude-thinker").complete("", "q", max_tokens=10)

    assert traits.traits("claude-thinker").reserve == 2 * 3000


@pytest.mark.asyncio
async def test_the_reserve_is_capped_by_the_setting(monkeypatch: pytest.MonkeyPatch, keyed) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 500)
    stub = _SeqHTTP([_thought("yes", 9000), _thought("yes", 1)])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-thinker")

    await client.complete("", "q", max_tokens=10000)
    await client.complete("", "q", max_tokens=10)

    assert stub.calls[1]["json"]["max_tokens"] == 10 + 500


@pytest.mark.asyncio
async def test_effort_is_sent_when_set_and_dropped_where_refused(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_anthropic_effort", "low")
    refusal = {
        "type": "error",
        "error": {"message": "output_config: Extra inputs are not permitted"},
    }
    stub = _SeqHTTP([_canned("a"), (refusal, 400), _canned("b")])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)

    await AnthropicLLMClient(model="claude-a").complete("", "q", max_tokens=10)
    await AnthropicLLMClient(model="claude-b").complete("", "q", max_tokens=10)

    assert stub.calls[0]["json"]["output_config"] == {"effort": "low"}
    assert "output_config" in stub.calls[1]["json"]
    assert "output_config" not in stub.calls[2]["json"]


@pytest.mark.asyncio
async def test_a_cap_over_the_models_limit_is_clamped_to_the_limit_it_names(
    monkeypatch: pytest.MonkeyPatch, keyed
) -> None:
    refusal = {
        "type": "error",
        "error": {
            "message": "max_tokens: 20000 > 8192, which is the maximum allowed number of "
            "output tokens for claude-small"
        },
    }
    stub = _SeqHTTP([(refusal, 400), _canned(), _canned()])
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: stub)
    client = AnthropicLLMClient(model="claude-small")

    await client.complete("", "q", max_tokens=20000)
    await client.complete("", "q", max_tokens=30000)

    assert [c["json"]["max_tokens"] for c in stub.calls] == [20000, 8192, 8192]
