"""GenAI generation spans: stage labelling, usage, and coverage guards.

The contract these spans rely on in Langfuse: a span carrying
`gen_ai.request.model` is stored as `type=GENERATION` with `usage` and
`calculatedTotalCost` populated, and the Langfuse `traceId` is the OTel
`trace_id` verbatim. These tests pin the loom side of that contract.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

import pytest

from server.observability import genai
from tests.unit.test_native_assistant_configuration import configured as configured

ROOT = Path(__file__).resolve().parents[2]


class _FakeSpan:
    def __init__(self) -> None:
        self.attrs: dict[str, Any] = {}

    def set_attribute(self, k: str, v: Any) -> None:
        self.attrs[k] = v


def test_unpriced_embedding_cost_and_missing_usage_are_not_zero() -> None:
    span = _FakeSpan()
    genai._Embedding(span, "bedrock:profile").record_usage(
        billed_tokens=0,
        called_provider=True,
        usage_known=False,
    )
    assert "gen_ai.usage.input_tokens" not in span.attrs
    assert "gen_ai.usage.cost" not in span.attrs
    assert span.attrs["loom.embed.cost_unknown"] is True
    assert span.attrs["loom.embed.usage_unknown"] is True


def test_unpriced_embedding_cache_hit_has_zero_spend_without_guessed_saving() -> None:
    span = _FakeSpan()
    genai._Embedding(span, "bedrock:profile").record_usage(
        billed_tokens=0,
        cached_tokens=12,
        cache_hits=1,
        called_provider=False,
        usage_known=False,
    )
    assert span.attrs["gen_ai.usage.input_tokens"] == 0
    assert span.attrs["gen_ai.usage.cost"] == 0.0
    assert "loom.embed.cost_saved_usd" not in span.attrs
    assert span.attrs["loom.embed.cost_saved_unknown"] is True


def test_stage_label_is_bounded() -> None:
    """An unknown stage collapses to `other` rather than minting a series.

    Same cardinality discipline as every other label in this package: the stage
    reaches a span attribute and would otherwise be caller-controlled.
    """
    with genai.llm_stage("hyde"):
        assert genai.current_stage() == "hyde"
    with genai.llm_stage("something-nobody-registered"):
        assert genai.current_stage() == "other"
    # Restored on exit, so the next call is not mislabelled.
    assert genai.current_stage() == "other"


@pytest.mark.asyncio
async def test_staged_decorator_resets_the_label() -> None:
    """The decorator must reset, not just set.

    A bare `_stage.set()` at function top leaks the label to whatever the same
    task calls next, silently mis-attributing the following generation — which
    is why this is a decorator and not an assignment.
    """

    @genai.staged("iterative_judge")
    async def _labelled() -> str:
        return genai.current_stage()

    assert await _labelled() == "iterative_judge"
    assert genai.current_stage() == "other"


def test_usage_and_cost_land_on_the_span(monkeypatch: pytest.MonkeyPatch) -> None:
    span = _FakeSpan()
    gen = genai._Attempt(span, "gpt-4o-mini")
    gen.record_usage(1000, 500, priced=True, reasoning_tokens=200)

    assert span.attrs["gen_ai.usage.input_tokens"] == 1000
    assert span.attrs["gen_ai.usage.output_tokens"] == 500
    assert span.attrs["gen_ai.usage.reasoning.output_tokens"] == 200
    assert gen.reported
    # Cost must match the accumulator's table exactly, or the Langfuse number and
    # agent_events.upstream_cost_usd will disagree for the same call.
    from server.observability.cost_accumulator import llm_cost_usd

    assert span.attrs["gen_ai.usage.cost"] == pytest.approx(llm_cost_usd("gpt-4o-mini", 1000, 500))


def _chat_reply(text: str, finish: str, completion: int, reasoning: int) -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": text}, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": completion,
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        },
    }


def test_each_request_span_prices_its_reply_as_its_ledger_row_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A free local server's call is booked under the `local` price, one ledger row per
    request; each request span names the served model (here one the table prices) but
    costs what its row does, a reply starved by reasoning and its re-send alike."""
    import httpx

    from server.llm import openai as openai_mod
    from server.llm.local import LocalLLMClient
    from server.observability import cost_accumulator

    assert cost_accumulator.is_priced("gpt-4o-mini")
    replies = [
        httpx.Response(200, json=_chat_reply("", "length", 100, 100)),
        httpx.Response(200, json=_chat_reply("ok", "stop", 400, 0)),
    ]
    exporter = _recording_tracer(monkeypatch)
    monkeypatch.setattr("server.llm.local.is_free_local_server", lambda _root=None: True)

    async def call() -> Any:
        transport = httpx.MockTransport(lambda _request: replies.pop(0))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(openai_mod, "_http_client", lambda: client)
            return await LocalLLMClient("gpt-4o-mini").complete("s", "u", max_tokens=100)

    with cost_accumulator.isolated_op() as acc:
        result = asyncio.run(call())
    assert (result.text, result.tokens_in, result.tokens_out) == ("ok", 2000, 500)
    assert (acc.llm_calls, list(acc.by_model), acc.cost_usd) == (2, ["local"], 0.0)
    call_span, attempts = _call_and_attempts(exporter)
    assert not _usage_keys(call_span)
    assert [a.attributes["gen_ai.request.model"] for a in attempts] == ["gpt-4o-mini"] * 2
    assert [a.attributes["gen_ai.usage.input_tokens"] for a in attempts] == [1000, 1000]
    assert [a.attributes["gen_ai.usage.output_tokens"] for a in attempts] == [100, 400]
    assert [a.attributes["gen_ai.usage.cost"] for a in attempts] == [0.0, 0.0]


@pytest.mark.parametrize(
    ("module", "ok_body"),
    [
        (
            "server.llm.openai",
            {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
                "usage": {"input_tokens": 3},
            },
        ),
        (
            "server.llm.anthropic",
            {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 3}},
        ),
    ],
)
@pytest.mark.asyncio
async def test_providers_give_each_retried_request_its_own_span(
    monkeypatch: pytest.MonkeyPatch, module: str, ok_body: dict[str, Any]
) -> None:
    """A call that succeeds on its third request shows all three under its span:
    tenacity returns only the last request's usage, so without them a retried call
    looks exactly like a slow one."""
    import importlib
    from unittest.mock import AsyncMock

    import httpx

    mod = importlib.import_module(module)
    exporter = _recording_tracer(monkeypatch)

    class _Resp:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return ok_body

    class _Client:
        calls = 0

        async def post(self, *_a: Any, **_kw: Any) -> _Resp:
            _Client.calls += 1
            if _Client.calls < 3:
                raise httpx.ConnectError("refused")
            return _Resp()

    monkeypatch.setattr(mod, "_http_client", lambda: _Client())
    monkeypatch.setattr(mod, "_raise_for_status", lambda r, _label: None)
    monkeypatch.setattr("server.clients._retry._sleep", AsyncMock())
    cls = mod.OpenAILLMClient if module.endswith("openai") else mod.AnthropicLLMClient
    client = cls.__new__(cls)
    client.model = "gpt-4o-mini" if module.endswith("openai") else "claude-haiku-4-5"
    client._api_key = "k"

    await client.complete("s", "u", max_tokens=16)

    call, attempts = _call_and_attempts(exporter)
    assert call.attributes["loom.llm.attempts"] == 3
    assert [a.attributes["loom.llm.attempt"] for a in attempts] == [1, 2, 3]
    for failed in attempts[:2]:
        assert failed.attributes["error.type"] == "ConnectError"
        assert not _usage_keys(failed)
    assert "error.type" not in attempts[2].attributes
    assert attempts[2].attributes["gen_ai.usage.input_tokens"] == 3
    assert "gen_ai.usage.cost" in attempts[2].attributes


def test_unpriced_model_is_marked_unknown_not_zero() -> None:
    """A $0 cost on a real model reads as "free", which is worse than a gap.

    `PRICE_PER_1K_TOKENS` silently defaults to (0.0, 0.0), so any model missing
    from it would otherwise publish a confident zero.
    """
    span = _FakeSpan()
    genai._Attempt(span, "some-model-nobody-priced").record_usage(10, 5, priced=False)
    assert "gen_ai.usage.cost" not in span.attrs
    assert span.attrs["loom.llm.cost_unknown"] is True
    # Langfuse adds any `gen_ai.usage.*` key to the token total.
    assert not [k for k in span.attrs if k.startswith("gen_ai.usage.") and "token" not in k]


def test_every_model_a_setting_defaults_to_is_priced() -> None:
    """A default model missing from the price table bills $0 on every call."""
    import re

    from server.observability.cost_accumulator import is_priced
    from server.settings import Settings

    model_name = re.compile(r"^(claude-|gpt-|o\d|text-embedding-|gemini-)")
    unpriced = [
        f"{field}={name}"
        for field, info in Settings.model_fields.items()
        if isinstance(info.default, str)
        for name in (part.strip() for part in info.default.split(","))
        if model_name.match(name) and not is_priced(name)
    ]
    assert not unpriced, f"add these to PRICE_PER_1K_TOKENS: {unpriced}"


@pytest.mark.asyncio
async def test_a_provider_call_never_raises_without_otel() -> None:
    """Telemetry must not fail a completion, even with no tracer available."""
    with genai.provider_call(provider="openai", model="gpt-4o-mini") as gen:
        assert await gen.send(_answer(1)) == 1
        gen.record_usage(1, 1, priced=True)


def test_every_llm_client_implementation_emits_a_generation() -> None:
    """Guard the coverage, not the instance.

    The whole point of instrumenting at the provider choke point is that every
    call site is covered by construction. A new provider that returns an
    `LLMResult` without opening a generation span would silently contribute no
    cost and no generation — the exact shape of bug this codebase keeps finding,
    so fail here instead of discovering it by querying Langfuse months later.
    """
    llm_dir = ROOT / "server" / "llm"
    offenders: list[str] = []
    for path in sorted(llm_dir.glob("*.py")):
        src = path.read_text()
        if "LLMResult(" not in src:
            continue  # not a provider implementation
        if path.name == "client.py":
            continue  # the Protocol + factories, not a caller of providers
        # `fake.py` is exempt: it makes no network call and synthesises usage as
        # len(text)//4, so emitting a generation would publish invented spend.
        if path.name == "fake.py":
            assert not _opens_requests(src), (
                "fake.py must NOT emit generations — its token counts are "
                "fabricated and would show as real spend"
            )
            continue
        # `cache.py` is exempt for the same reason: a hit is a
        # provider's earlier answer served without a call, so emitting a
        # generation would publish spend that did not happen; on a miss the
        # wrapped provider opens its own span.
        if path.name == "cache.py":
            assert not _opens_requests(src), (
                "cache.py must NOT emit generations — a served hit is not spend"
            )
            continue
        if not ("provider_call" in src and re.search(r"\.send\b", src)):
            offenders.append(path.name)
    assert not offenders, (
        f"these providers return an LLMResult without sending each request "
        f"through a provider call, so their cost and tokens reach neither "
        f"backend: {offenders}"
    )


def _opens_requests(src: str) -> bool:
    return "provider_call" in src or bool(re.search(r"\.send\b", src))


def test_cache_hits_are_reported_as_cached_not_billed() -> None:
    """A cache hit must never look like spend.

    `_embed_one_raw` is the only place the provider's `usage` block is read, and
    it does not run on a hit, so a hit would report zero tokens and
    `embedding_tokens` would undercount. The tokens are counted locally, but they
    go on `loom.embed.cached_tokens` with a cost of 0: `report_embed` feeds
    `agent_events.embedding_tokens`, which `insights/app/cost.py` sums into a billing
    report, so counting a hit as billed would invent spend that never happened.
    """
    span = _FakeSpan()
    genai._Embedding(span, "text-embedding-3-small").record_usage(
        billed_tokens=0, cached_tokens=400, cache_hits=1, cache_misses=0
    )
    assert span.attrs["gen_ai.usage.input_tokens"] == 0
    assert span.attrs["gen_ai.usage.cost"] == 0.0
    assert span.attrs["loom.embed.cached_tokens"] == 400
    # Not a provider cache read: under a `gen_ai.usage.*` cache key both tools
    # would subtract it from the billed input.
    assert not [k for k in span.attrs if k.startswith("gen_ai.usage.cache")]
    assert span.attrs["loom.embed.cost_saved_usd"] > 0.0
    assert span.attrs["loom.embed.cache_hits"] == 1


def test_embedders_do_not_feed_cached_tokens_into_the_cost_accumulator() -> None:
    """Guard the invariant, not just the current call sites.

    The tempting "fix" for the cache-hit gap is to call `report_embed` with a
    synthesized count. That silently inflates every namespace's cost report and
    the 24h LLM budget cap that `entity_extractor` enforces, so pin it: the only
    `report_embed` calls may be the two that read a real provider `usage` block.
    """
    src = (ROOT / "server" / "embedding" / "openai.py").read_text()
    for line in src.splitlines():
        if "report_embed(" in line and "import" not in line:
            assert line.strip() == "report_embed(model, tokens)", (
                f"report_embed must only ever be passed a token count parsed "
                f"from the provider response; got: {line.strip()!r}"
            )


def test_every_llm_complete_call_site_is_stage_labelled() -> None:
    """No caller may reach a provider without saying which leg it is.

    An unlabelled call lands in the `other` bucket, and `other` is not a
    diagnosis — the entity_extractor worker sat there producing the single
    largest share of all generations while looking like noise. Every new caller
    must pick a stage, so this fails at the point the caller is added rather
    than months later on a dashboard.
    """
    exempt = {
        # The provider implementations themselves, and the fake.
        "server/llm/openai.py",
        "server/llm/anthropic.py",
        "server/llm/fake.py",
        "server/llm/client.py",
    }
    unlabelled: list[str] = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel in exempt:
            continue
        src = path.read_text()
        # Repository `complete(...)` methods are unrelated and happen to share
        # the name; require an LLM-ish receiver.
        calls = re.findall(r"await (?:\w+\.)?(\w+)(?:\(\))?\.complete\(", src)
        if not any(c in ("llm", "client", "get_llm_client") for c in calls):
            continue
        if "llm_stage(" not in src and "@staged(" not in src:
            unlabelled.append(rel)
    assert not unlabelled, (
        f"these modules call an LLM provider without ever setting a stage, so "
        f"their generations report as `other`: {unlabelled}"
    )


def test_search_llm_helpers_are_all_stage_labelled() -> None:
    """Every helper that calls a provider must carry a stage.

    Without one the generation is named after the model, so a latency spike
    cannot be attributed to HyDE vs rerank vs judge — which is the question the
    span exists to answer.
    """
    src = (ROOT / "server" / "memory" / "app" / "search_llm.py").read_text()
    # Public + private async helpers that issue a completion.
    callers = re.findall(r"^(?:@staged\([^)]*\)\n)?async def (\w+)", src, re.M)
    labelled = set(re.findall(r'@staged\("[a-z_]+"\)\nasync def (\w+)', src))
    unlabelled = [
        name
        for name in callers
        if name not in labelled and re.search(rf"async def {name}\b.*?\.complete\(", src, re.S)
    ]
    # Only assert over helpers that really do call .complete()
    truly_unlabelled = []
    for name in unlabelled:
        body = src.split(f"async def {name}", 1)[1]
        nxt = body.find("\nasync def ")
        if ".complete(" in (body[:nxt] if nxt > 0 else body):
            truly_unlabelled.append(name)
    assert not truly_unlabelled, (
        f"these search-LLM helpers call a provider without a @staged label, so "
        f"their generations are unattributable: {truly_unlabelled}"
    )


def test_cache_hit_is_not_an_embedding_observation() -> None:
    """A cache hit made no provider call, so it is a SPAN, not an EMBEDDING.

    Marking every embed an embedding would put cache hits in Langfuse as
    embedding calls with 0 tokens and $0, as `traced(..., model=...)` would without
    the same rule. Empty embedding observations inflate the count and drag every
    per-call average down by exactly the cache hit rate.
    """
    span = _FakeSpan()
    genai._Embedding(span, "text-embedding-3-small").record_usage(
        billed_tokens=0, cached_tokens=400, cache_hits=1, called_provider=False
    )
    assert span.attrs["langfuse.observation.type"] == "span"

    span2 = _FakeSpan()
    genai._Embedding(span2, "text-embedding-3-small").record_usage(
        billed_tokens=400, cache_misses=1, called_provider=True
    )
    assert span2.attrs["langfuse.observation.type"] == "embedding"


def test_embedding_span_defers_observation_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """It cannot be set at span start: cache-hit status is not known until after.

    A type set when the span opens is what produced the $0 rows, so a span that
    records no usage must carry no type at all.
    """
    exporter = _recording_tracer(monkeypatch)
    with genai.embedding_span(provider="openai", model="text-embedding-3-small"):
        pass
    (span,) = exporter.get_finished_spans()
    assert "langfuse.observation.type" not in span.attributes


def test_billed_tokens_come_from_the_provider_not_an_estimate() -> None:
    """The span's cost and the ClickHouse billing figure must share one input.

    `embed()` routes through `cached_embed`, so the provider's `usage` block is
    only reachable if `_embed_one_raw` hands it back. Passing a local
    `count_tokens` estimate as `billed_tokens` made the two backends disagree for
    the same call — and `count_tokens` silently degrades to `len(text)//4 + 1`
    when tiktoken is missing, so the divergence could be large and invisible.
    """
    src = (ROOT / "server" / "embedding" / "openai.py").read_text()
    body = src.split("async def embed(self, text: str)", 1)[1].split("\n    async def", 1)[0]
    assert "billed_tokens=0 if was_hit else self._last_billed_tokens" in body, (
        "billed_tokens must be the provider's usage count, not count_tokens"
    )
    # The estimate may only feed the cache-savings figure.
    assert "cached_tokens=self.count_tokens(text) if was_hit else 0" in body


def _recording_tracer(monkeypatch: pytest.MonkeyPatch) -> Any:
    from opentelemetry import trace as _trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(_trace, "get_tracer", lambda name, *a, **k: provider.get_tracer(name))
    return exporter


def _call_and_attempts(exporter: Any) -> tuple[Any, list[Any]]:
    """The one `llm.<stage>` span and its attempts, in the order they were sent."""
    spans = exporter.get_finished_spans()
    (call,) = [s for s in spans if s.name.startswith("llm.")]
    attempts = sorted(
        (s for s in spans if s.parent is not None and s.parent.span_id == call.context.span_id),
        key=lambda s: s.attributes["loom.llm.attempt"],
    )
    return call, attempts


def _usage_keys(span: Any) -> list[str]:
    return [k for k in span.attributes if k.startswith("gen_ai.usage.") or "cost" in k]


async def _answer(value: Any) -> Any:
    return value


def test_generation_records_labels_without_prompt_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = _recording_tracer(monkeypatch)
    with (
        genai.generation_attrs(assistant_run_id="answer", assistant_turn="1"),
        genai.provider_call(provider="openai", model="gpt-4o-mini") as call,
    ):
        call.sent(start_ns=time.time_ns())
    for span in exporter.get_finished_spans():
        assert span.attributes["loom.assistant_run_id"] == "answer"
        assert span.attributes["loom.assistant_turn"] == "1"
        assert "langfuse.observation.input" not in span.attributes


@pytest.mark.asyncio
async def test_detached_generation_can_close_on_another_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import trace

    exporter = _recording_tracer(monkeypatch)
    with trace.get_tracer("test").start_as_current_span("request") as parent:
        span = genai.provider_call(provider="openai", model="gpt-4o-mini", attach=False)
        call = span.__enter__()

        async def close() -> None:
            # The streamed request's attempt opens where the stream ends.
            call.sent(start_ns=time.time_ns())
            span.__exit__(None, None, None)

        try:
            assert trace.get_current_span() is parent
        finally:
            await asyncio.create_task(close())
    attempt, generation, request = exporter.get_finished_spans()
    assert generation.parent == request.context
    # Named by the `llm.<stage>` span, not by the context it was opened in.
    assert attempt.parent == generation.context


@pytest.mark.parametrize("which", ["generation", "embedding"])
def test_a_failed_provider_call_is_an_error_span_without_its_message(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """Error views key on span status: a failed LLM or embed call must read as
    ERROR there, naming the exception type but not its text (a provider
    reply can quote the request)."""
    from opentelemetry.trace import StatusCode

    exporter = _recording_tracer(monkeypatch)
    cm = (
        genai.provider_call(provider="openai", model="gpt-4o-mini")
        if which == "generation"
        else genai.embedding_span(provider="openai", model="text-embedding-3-small")
    )
    with pytest.raises(RuntimeError), cm:
        raise RuntimeError("provider said: secret prompt text")
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes["error.type"] == "RuntimeError"
    assert "secret" not in (span.status.description or "")
    assert not span.events
    assert "loom.provider.latency_ms" in span.attributes


@pytest.mark.parametrize("which", ["generation", "embedding"])
def test_a_call_its_client_gave_up_on_names_the_last_failure(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """A provider call its client's retries could not clear is raised as
    ProviderUnavailableError; the span keeps the type the last try failed with."""
    import httpx

    from server.clients._retry import unavailable_after_retries
    from server.core.errors import ProviderUnavailableError

    exporter = _recording_tracer(monkeypatch)
    cm = (
        genai.provider_call(provider="openai", model="gpt-4o-mini")
        if which == "generation"
        else genai.embedding_span(provider="openai", model="text-embedding-3-small")
    )
    with (
        pytest.raises(ProviderUnavailableError),
        cm,
        unavailable_after_retries("openai", "gpt-4o-mini"),
    ):
        raise httpx.ReadTimeout("read timed out")
    (span,) = exporter.get_finished_spans()
    assert span.attributes["error.type"] == "ReadTimeout"
    assert span.status.description == "ReadTimeout"


def test_a_cancelled_provider_call_is_not_an_error_span(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from opentelemetry.trace import StatusCode

    exporter = _recording_tracer(monkeypatch)
    with pytest.raises(asyncio.CancelledError), genai.provider_call(provider="openai", model="m"):
        raise asyncio.CancelledError
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.UNSET


@pytest.mark.asyncio
async def test_provider_spans_carry_the_genai_semantic_convention_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HyperDX's LLM view and Langfuse key on these: the provider under
    `gen_ai.provider.name`, the operation as a convention value (`chat`,
    `embeddings`), and the cascade leg apart from it under `loom.llm.stage`."""
    from opentelemetry.trace import SpanKind

    exporter = _recording_tracer(monkeypatch)
    with (
        genai.llm_stage("hyde"),
        genai.provider_call(provider="openai", model="gpt-4o-mini") as g,
    ):
        await g.send(_answer(None))
        g.record_usage(1000, 50, priced=True, cached_input_tokens=600, cache_write_5m_tokens=100)
    with (
        genai.llm_stage("hyde"),
        genai.embedding_span(provider="openai", model="text-embedding-3-small") as e,
    ):
        e.record_usage(billed_tokens=30, cache_misses=1)
    chat, call, embed = exporter.get_finished_spans()
    assert (chat.name, chat.kind) == ("chat gpt-4o-mini", SpanKind.CLIENT)
    assert chat.attributes["gen_ai.provider.name"] == "openai"
    assert chat.attributes["gen_ai.operation.name"] == "chat"
    assert chat.attributes["loom.llm.stage"] == "hyde"
    assert chat.attributes["langfuse.observation.type"] == "generation"
    assert chat.attributes["gen_ai.usage.input_tokens"] == 1000
    assert chat.attributes["gen_ai.usage.cache_read.input_tokens"] == 600
    assert chat.attributes["gen_ai.usage.cache_write.input_tokens"] == 100
    assert (call.name, call.kind) == ("llm.hyde", SpanKind.INTERNAL)
    assert call.attributes["loom.llm.stage"] == "hyde"
    assert call.attributes["langfuse.observation.type"] == "span"
    assert call.attributes["loom.llm.attempts"] == 1
    assert not [k for k in call.attributes if k.startswith("gen_ai.")]
    assert embed.attributes["gen_ai.operation.name"] == "embeddings"
    assert embed.attributes["langfuse.observation.type"] == "embedding"
    assert "loom.provider.latency_ms" in embed.attributes
    for span in (chat, call, embed):
        assert "gen_ai.system" not in span.attributes
        assert "gen_ai.operation.kind" not in span.attributes


def test_the_resource_names_the_environment_under_the_current_convention_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`deployment.environment.name` (stable in semantic conventions 1.41.0), the
    key Langfuse and HyperDX read first; the deprecated `deployment.environment`
    is not sent."""
    from opentelemetry.sdk.resources import Resource

    from server.observability import otel

    seen: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def _create(attrs: dict[str, Any]) -> Any:
        seen.update(attrs)
        raise _Stop

    monkeypatch.setattr(Resource, "create", staticmethod(_create))
    monkeypatch.setattr(otel.settings, "otel_environment", "staging")
    with pytest.raises(_Stop):
        otel._start_tracing("ch", "")
    assert seen["deployment.environment.name"] == "staging"
    assert "deployment.environment" not in seen


def test_a_cache_write_without_a_read_is_its_own_share_of_the_input() -> None:
    span = _FakeSpan()
    genai._Attempt(span, "claude-haiku-4-5").record_usage(
        1000, 20, priced=True, cache_write_5m_tokens=200, cache_write_1h_tokens=100
    )
    assert span.attrs["gen_ai.usage.input_tokens"] == 1000
    assert span.attrs["gen_ai.usage.cache_write.input_tokens"] == 300
    assert "gen_ai.usage.cache_read.input_tokens" not in span.attrs


# --- one generation span per request sent ------------------------------------------------


_OPENAI_OK = {
    "status": "completed",
    "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
    "usage": {"input_tokens": 10, "output_tokens": 20},
}


def _http(monkeypatch: pytest.MonkeyPatch, module: Any, *answers: Any) -> list[dict[str, Any]]:
    """The provider's model client answers each request with the next of `answers`;
    returns the request bodies it was sent."""
    import json

    import httpx

    from server.clients import _retry
    from server.llm import traits

    sent: list[dict[str, Any]] = []
    queue = list(answers)

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return queue.pop(0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(module, "_http_client", lambda: client)
    monkeypatch.setattr(_retry, "_sleep", _answer)  # a retry's backoff waits no time
    monkeypatch.setattr(traits, "_TRAITS", {})
    return sent


async def _openai(system: str = "s") -> Any:
    from server.llm import openai as oa

    return await oa.OpenAILLMClient("gpt-4o-mini", api_key="k").complete(system, "u", 100)


def _waits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """When each retry's backoff began (`time.time_ns()`); the wait itself takes no time."""
    from server.clients import _retry

    began: list[int] = []

    async def wait(seconds: float) -> None:
        began.append(time.time_ns())

    monkeypatch.setattr(_retry, "_sleep", wait)
    return began


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        ({"status_code": 503, "json": {}}, "503"),
        # A Responses reply whose body says it failed, answered 200.
        (
            {"status_code": 200, "json": {"status": "failed", "error": {"code": "server_error"}}},
            "500",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_retried_request_is_a_failed_attempt_and_only_the_answer_is_billed(
    monkeypatch: pytest.MonkeyPatch, failure: dict[str, Any], error_type: str
) -> None:
    import httpx

    from server.llm import openai as oa

    exporter = _recording_tracer(monkeypatch)
    _http(monkeypatch, oa, httpx.Response(**failure), httpx.Response(200, json=_OPENAI_OK))
    waits = _waits(monkeypatch)
    await _openai()
    (waited,) = waits
    call, (failed, answered) = _call_and_attempts(exporter)
    assert call.attributes["loom.llm.attempts"] == 2
    assert failed.attributes["error.type"] == error_type
    assert not _usage_keys(failed)
    # The failed request ends before the retry's wait, so the wait is not its latency.
    assert failed.end_time <= waited <= answered.start_time
    assert "error.type" not in answered.attributes
    assert answered.attributes["gen_ai.usage.cost"] > 0


@pytest.mark.asyncio
async def test_a_refused_field_is_an_unbilled_attempt_before_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from server.llm import openai as oa

    refused = {
        "error": {
            "message": "Unsupported parameter: 'temperature' is not supported with this model.",
            "type": "invalid_request_error",
            "param": "temperature",
            "code": "unsupported_parameter",
        }
    }
    exporter = _recording_tracer(monkeypatch)
    sent = _http(
        monkeypatch, oa, httpx.Response(400, json=refused), httpx.Response(200, json=_OPENAI_OK)
    )
    await _openai()
    assert "temperature" in sent[0] and "temperature" not in sent[1]
    _, (refusal, answered) = _call_and_attempts(exporter)
    assert refusal.attributes["error.type"] == "400"
    assert not _usage_keys(refusal)
    assert "gen_ai.usage.cost" in answered.attributes


def _span_costs(exporter: Any) -> list[float]:
    return [
        float(s.attributes["gen_ai.usage.cost"])
        for s in exporter.get_finished_spans()
        if "gen_ai.usage.cost" in s.attributes
    ]


@pytest.mark.asyncio
async def test_a_reply_reasoning_starved_is_billed_on_its_own_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider charges for the starved reply, so the ledger and its span count it, and
    the call's spans add up to the call's ledger cost."""
    import httpx

    from server.llm import openai as oa
    from server.observability import cost_accumulator

    starved = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [{"type": "reasoning", "summary": []}],
        "usage": {
            "input_tokens": 10,
            "output_tokens": 100,
            "output_tokens_details": {"reasoning_tokens": 100},
        },
    }
    exporter = _recording_tracer(monkeypatch)
    _http(monkeypatch, oa, httpx.Response(200, json=starved), httpx.Response(200, json=_OPENAI_OK))
    with cost_accumulator.isolated_op() as ledger:
        result = await _openai()
    assert result.text == "ok"
    _, (first, second) = _call_and_attempts(exporter)
    assert first.attributes["gen_ai.usage.reasoning.output_tokens"] == 100
    # A usage with no reasoning breakdown states no count, rather than a measured zero.
    assert "gen_ai.usage.reasoning.output_tokens" not in second.attributes
    assert ledger.llm_calls == 2
    costs = _span_costs(exporter)
    assert len(costs) == 2
    assert sum(costs) == pytest.approx(ledger.cost_usd)


@pytest.mark.asyncio
async def test_an_anthropic_reply_thinking_starved_is_billed_on_its_own_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from server.llm import anthropic
    from server.observability import cost_accumulator

    starved = {
        "content": [{"type": "thinking", "thinking": "", "signature": "x"}],
        "stop_reason": "max_tokens",
        "usage": {
            "input_tokens": 10,
            "output_tokens": 64,
            "output_tokens_details": {"thinking_tokens": 64},
        },
    }
    answer = {
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    exporter = _recording_tracer(monkeypatch)
    _http(
        monkeypatch, anthropic, httpx.Response(200, json=starved), httpx.Response(200, json=answer)
    )
    client = anthropic.AnthropicLLMClient("claude-haiku-4-5", api_key="k")
    with cost_accumulator.isolated_op() as ledger:
        result = await client.complete("s", "u", 64)
    assert result.text == "ok"
    _, (first, second) = _call_and_attempts(exporter)
    assert first.attributes["gen_ai.usage.reasoning.output_tokens"] == 64
    assert "gen_ai.usage.reasoning.output_tokens" not in second.attributes
    # The content is the final reply's alone.
    assert "loom.prompt.sha" not in first.attributes
    assert second.attributes["loom.prompt.sha"]
    assert ledger.llm_calls == 2
    costs = _span_costs(exporter)
    assert len(costs) == 2
    assert sum(costs) == pytest.approx(ledger.cost_usd)


@pytest.mark.asyncio
async def test_a_cancelled_request_ends_its_attempt_without_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry.trace import StatusCode

    async def cancelled() -> None:
        raise asyncio.CancelledError

    exporter = _recording_tracer(monkeypatch)
    with (
        pytest.raises(asyncio.CancelledError),
        genai.provider_call(provider="openai", model="m") as call,
    ):
        await call.send(cancelled())
    call_span, (attempt,) = _call_and_attempts(exporter)
    for span in (call_span, attempt):
        assert "error.type" not in span.attributes
        assert span.status.status_code is StatusCode.UNSET


@pytest.mark.asyncio
async def test_a_request_its_deadline_cut_short_is_a_failed_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client's own deadline cancels the request in flight and fails the call with
    TimeoutError, so the request reads as failed, not as an unbilled success."""
    exporter = _recording_tracer(monkeypatch)
    with pytest.raises(TimeoutError), genai.provider_call(provider="openai", model="m") as call:
        async with asyncio.timeout(0):
            await call.send(asyncio.Event().wait())
    call_span, (attempt,) = _call_and_attempts(exporter)
    assert attempt.attributes["error.type"] == "TimeoutError"
    assert call_span.attributes["error.type"] == "TimeoutError"


@pytest.mark.asyncio
async def test_a_failed_call_fails_the_attempt_with_no_reported_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer the client could not read fails the request that brought it; an estimate
    of its spend does not make it answered."""
    exporter = _recording_tracer(monkeypatch)
    with pytest.raises(ValueError), genai.provider_call(provider="openai", model="m") as call:
        await call.send(_answer(None))
        call.record_accounting(usage_status="unknown", price_model="m", estimated_cost=0.5)
        raise ValueError("unreadable answer")
    _, (attempt,) = _call_and_attempts(exporter)
    assert attempt.attributes["error.type"] == "ValueError"
    assert attempt.attributes["loom.llm.estimated_cost_usd"] == 0.5


@pytest.mark.parametrize(("reported", "stated"), [(0, None), (40, 40)])
@pytest.mark.parametrize("record", ["usage", "accounting"])
@pytest.mark.asyncio
async def test_a_reasoning_count_of_zero_is_no_count(
    monkeypatch: pytest.MonkeyPatch, record: str, reported: int, stated: int | None
) -> None:
    """A request that reports 0 reasoning tokens states none, whether a one-shot reply's
    usage or a streamed turn's accounting carries the count, and is not marked unknown
    either."""
    exporter = _recording_tracer(monkeypatch)
    with genai.provider_call(provider="vertex", model="m") as call:
        await call.send(_answer(None))
        if record == "usage":
            call.record_usage(10, 50, priced=False, reasoning_tokens=reported)
        else:
            call.record_accounting(
                usage_status="reported", price_model="m", reasoning_tokens=reported
            )
    _, (attempt,) = _call_and_attempts(exporter)
    assert attempt.attributes.get("gen_ai.usage.reasoning.output_tokens") == stated
    assert "loom.llm.reasoning_tokens_unknown" not in attempt.attributes


@pytest.mark.asyncio
async def test_private_work_exports_no_span_and_still_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.diagnostics import private_work

    exporter = _recording_tracer(monkeypatch)
    with private_work(), genai.provider_call(provider="openai", model="m") as call:
        assert await call.send(_answer("reply")) == "reply"
        call.sent(start_ns=time.time_ns())
        call.record_usage(1, 1, priced=True)
        call.record_accounting(usage_status="unknown", price_model="m")
    assert exporter.get_finished_spans() == ()


def test_providers_take_the_conventions_well_known_names() -> None:
    assert genai.convention_provider("bedrock") == "aws.bedrock"
    assert genai.convention_provider("vertex") == "gcp.vertex_ai"
    assert genai.convention_provider("gemini") == "gcp.gemini"
    assert genai.convention_provider("openai") == "openai"


# --- the assistant's streamed turn ---------------------------------------------------------


def _assistant_turn(monkeypatch: pytest.MonkeyPatch, outcome: str) -> tuple[Any, Any]:
    """One assistant model turn under a chat root, whose stream answers, fails before its
    request goes out (`unsent`) or fails after (`dropped`): the spans and the turn."""
    from server.assistant.app import agent, service
    from server.core.errors import AssistantUpstreamError
    from server.llm import agent as models
    from server.observability import roots
    from tests.fixtures.span_capture import capture

    class Replay:
        async def stream(self, messages: Any, descriptors: Any, maximum: int, turn: Any) -> Any:
            if outcome != "unsent":
                turn.mark_sent()
            if outcome != "answered":
                raise AssistantUpstreamError("the model is unreachable", reason="model_failed")
            turn.usage_complete = True
            turn.usage = models.Usage(100, 10)
            turn.stop, turn.text = "stop", "Hello!"
            yield turn.text

    monkeypatch.setattr(models, "model_for", lambda provider, model: Replay())
    turn = models.Turn()

    async def scenario() -> None:
        messages = [{"role": "user", "content": "Hello!"}]
        definition = service.current_definition()
        size = agent._size(messages, [])
        with roots.unit_root("chat", "assistant.chat"):
            async for _ in agent._model(agent.State(), messages, [], turn, definition, size=size):
                pass

    with capture(monkeypatch) as cap:
        if outcome == "answered":
            asyncio.run(scenario())
        else:
            with pytest.raises(AssistantUpstreamError):
                asyncio.run(scenario())
    assert cap.orphans() == []
    return cap, turn


def test_a_sent_assistant_turn_is_one_attempt_from_when_it_was_sent(
    configured: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap, turn = _assistant_turn(monkeypatch, "answered")
    call, (attempt,) = _call_and_attempts(cap.exporter)
    assert attempt.start_time == turn.sent_ns
    # Opened detached, and still the parent of its request.
    assert attempt.parent.span_id == call.context.span_id
    assert call.attributes["loom.llm.attempts"] == 1
    assert call.attributes["loom.llm.provider"] == "anthropic"
    assert attempt.attributes["loom.llm.usage_status"] == "reported"
    assert attempt.attributes["gen_ai.usage.cost"] > 0
    assert not [k for k in call.attributes if k.startswith("gen_ai.")]


def test_an_unsent_assistant_turn_has_no_attempt(
    configured: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap, turn = _assistant_turn(monkeypatch, "unsent")
    call, attempts = _call_and_attempts(cap.exporter)
    assert not turn.sent and attempts == []
    assert call.attributes["loom.llm.usage_status"] == "not_sent"
    assert "loom.llm.reasoning_tokens_unknown" not in call.attributes
    assert call.attributes["loom.llm.attempts"] == 0
    assert call.attributes["error.type"] == "AssistantUpstreamError"


def test_a_sent_assistant_turn_that_fails_is_a_failed_attempt(
    configured: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream that fails after its request went out: the request carries the failure
    beside the reservation estimate the ledger books for it, and no usage."""
    cap, turn = _assistant_turn(monkeypatch, "dropped")
    call, (attempt,) = _call_and_attempts(cap.exporter)
    assert attempt.start_time == turn.sent_ns
    assert attempt.attributes["error.type"] == "AssistantUpstreamError"
    assert attempt.attributes["loom.llm.usage_status"] == "unknown"
    assert attempt.attributes["loom.llm.estimated_cost_usd"] > 0
    assert not [k for k in attempt.attributes if k.startswith("gen_ai.usage.")]
    assert call.attributes["error.type"] == "AssistantUpstreamError"
