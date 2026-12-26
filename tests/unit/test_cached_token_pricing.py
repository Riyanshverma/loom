"""The cost ledger prices cached tokens at each model's cache rates, the ones
`cost_accumulator` holds, while the token columns keep counting the whole prompt."""

from __future__ import annotations

import contextlib
from typing import Any

import pytest

from server.observability import cost_accumulator as cost

OPUS_IN, OPUS_OUT = cost.PRICE_PER_1K_TOKENS["claude-opus-4-8"]
MINI_IN, MINI_OUT = cost.PRICE_PER_1K_TOKENS["gpt-4o-mini"]


@pytest.mark.parametrize("model", ("claude-haiku-5-5", "anthropic/claude-haiku-5.5"))
def test_haiku_default_is_priced_across_the_long_context_boundary(model: str) -> None:
    assert cost.is_priced(model)
    assert cost.llm_cost_usd(model, 100000, 1000) == pytest.approx(0.0105)
    assert cost.llm_cost_usd(model, 100001, 1000) == pytest.approx(0.0525005)
    assert cost.turn_cost_usd(
        model, input_tokens=0, output_tokens=1000, cache_read_tokens=100000
    ) == pytest.approx(0.0015)
    acc = cost.begin_op()
    cost.report_llm(model, 1, 1000, cache_read=100000)
    assert acc.cost_usd == pytest.approx(0.0075005)
    assert acc.llm_input_tokens == 100001
    assert acc.by_model[model][3] == acc.cost_usd


@pytest.mark.parametrize(
    ("model", "dollars"),
    [
        # $5 in and $22.50 out per M
        ("gpt-5.4", 1.5225),
        # $10 in and $45 out per M
        ("gpt-5.5", 3.045),
        # $0.20 in and $0.75 out per M
        ("gpt-6-luna", 0.06075),
        # $4 in and $15 out per M
        ("gpt-6-sol", 1.215),
        # $4 in and $15 out per M
        ("gpt-6.1-sol", 1.215),
        # $20 in and $75 out per M
        ("gpt-6-astra", 6.075),
        # gpt-6-sol behind its provider prefix
        ("openai/gpt-6-sol", 1.215),
    ],
)
def test_gpt_long_context_rates_apply_past_272k_input_tokens(model: str, dollars: float) -> None:
    """300,000 in and 1,000 out bill at each model's list rates past 272K input tokens."""
    threshold, in_mult, out_mult = cost._LONG_CONTEXT[cost._price_key(model)]
    base_in, base_out = cost.price_per_1k_tokens(model)
    assert threshold == 272_000
    assert cost.llm_cost_usd(model, 272_000, 1000) == pytest.approx(272 * base_in + base_out)
    assert cost.llm_cost_usd(model, 272_001, 1000) == pytest.approx(
        272.001 * base_in * in_mult + base_out * out_mult
    )
    assert cost.llm_cost_usd(model, 300_000, 1000) == pytest.approx(dollars)


def test_gpt_long_context_prices_cached_input_at_the_long_context_rate() -> None:
    """Cached input counts toward the 272K threshold, and past it reads at the long
    rate: $0.50 per M on gpt-5.4 rather than $0.25."""
    in_mult = cost._LONG_CONTEXT["gpt-5.4"][1]
    assert cost.cache_read_price_per_1k("gpt-5.4", input_tokens=272_000) == pytest.approx(0.00025)
    assert cost.cache_read_price_per_1k("gpt-5.4", input_tokens=300_000) == pytest.approx(
        0.00025 * in_mult
    )
    # 10,000 uncached at $5 per M, 290,000 read at $0.50 per M, 1,000 out at $22.50 per M
    assert cost.turn_cost_usd(
        "gpt-5.4", input_tokens=10_000, output_tokens=1_000, cache_read_tokens=290_000
    ) == pytest.approx(0.05 + 0.145 + 0.0225)
    acc = cost.begin_op()
    cost.report_llm("openai/gpt-5.4", 10_000, 1_000, cache_read=290_000)
    assert acc.cost_usd == pytest.approx(0.2175)


def test_a_model_without_a_long_context_tier_keeps_its_base_rate() -> None:
    """The provider lists no long-context rate for gpt-5.4-mini."""
    assert "gpt-5.4-mini" not in cost._LONG_CONTEXT
    assert cost.llm_cost_usd("gpt-5.4-mini", 300_000, 1000) == pytest.approx(0.225 + 0.0045)
    assert cost.cache_read_price_per_1k("gpt-5.4-mini", input_tokens=300_000) == pytest.approx(
        0.000075
    )


@pytest.mark.parametrize("model", sorted(cost._LONG_CONTEXT))
def test_cache_writes_that_carry_a_request_past_the_threshold_reprice_all_of_it(
    model: str,
) -> None:
    """The whole request picks the tier, cache writes included: with its uncached and cached
    input under the threshold and its writes taking it over, every share bills at the
    tier's rates. The accumulator books the call at exactly that price."""
    threshold, in_mult, out_mult = cost._LONG_CONTEXT[model]
    base_in, base_out = cost.price_per_1k_tokens(model)
    fresh, read, output = 1_000, threshold // 4, 2_000
    write_5m, write_1h = threshold // 2, threshold // 4
    assert fresh + read < threshold < fresh + read + write_5m + write_1h
    tier = (
        fresh * base_in * in_mult
        + read * cost.cache_read_price_per_1k(model, input_tokens=0) * in_mult
        + write_5m * base_in * in_mult * cost.CACHE_WRITE_5M_MULT
        + write_1h * base_in * in_mult * cost.CACHE_WRITE_1H_MULT
        + output * base_out * out_mult
    ) / 1000
    priced = cost.turn_cost_usd(
        model,
        input_tokens=fresh,
        output_tokens=output,
        cache_read_tokens=read,
        cache_creation_5m_tokens=write_5m,
        cache_creation_1h_tokens=write_1h,
    )
    assert priced == pytest.approx(tier)
    acc = cost._Accumulator()
    acc.add_llm(
        model, fresh, output, cache_read=read, cache_write_5m=write_5m, cache_write_1h=write_1h
    )
    (entry,) = acc.breakdown()
    assert (entry.cost_usd, entry.unpriced) == (priced, 0)


def test_every_long_context_tier_names_a_priced_completion_model() -> None:
    """A tier is looked up by the resolved key, so it must name a table key exactly: an
    alias such as `claude-haiku-5.5` would resolve to a price and never apply."""
    assert cost._LONG_CONTEXT.keys() <= cost._COMPLETION_PRICE_PER_1K_TOKENS.keys()


@pytest.mark.parametrize(
    ("model", "key"),
    [
        ("openai/gpt-6-luna", "gpt-6-luna"),
        ("anthropic/claude-haiku-5.5", "claude-haiku-5-5"),
        ("openai/gpt-4o-mini", "gpt-4o-mini"),
        ("openai/gpt-4.1", "gpt-4.1"),
    ],
)
def test_vendor_model_prices_include_cached_reads_and_writes(model: str, key: str) -> None:
    assert cost.llm_cost_usd(model, 1000, 1000) == pytest.approx(cost.llm_cost_usd(key, 1000, 1000))
    assert cost.cache_read_price_per_1k(model) == pytest.approx(cost.cache_read_price_per_1k(key))
    usage = dict(
        input_tokens=1000,
        output_tokens=1000,
        cache_read_tokens=2000,
        cache_creation_5m_tokens=3000,
        cache_creation_1h_tokens=4000,
    )
    assert cost.turn_cost_usd(model, **usage) == pytest.approx(cost.turn_cost_usd(key, **usage))
    if model == "openai/gpt-6-luna":
        assert cost.turn_cost_usd(model, **usage) == pytest.approx(0.001795)
    assert cost.is_priced(model) and cost.is_priced_for(model, embedding=False)
    assert not cost.is_priced_for(model, embedding=True)


@pytest.mark.parametrize(
    ("model", "dollars", "cached_rate"),
    [("gpt-6.1-sol", 0.012, 0.0001), ("gpt-4.1", 0.01, 0.0005)],
)
def test_exact_dotted_model_prices(model: str, dollars: float, cached_rate: float) -> None:
    assert cost.llm_cost_usd(model, 1000, 1000) == pytest.approx(dollars)
    assert cost.cache_read_price_per_1k(model) == pytest.approx(cached_rate)


@pytest.mark.parametrize(
    "model",
    [
        "google/gemini-3.8-flash",
        "openai/gpt-6-luna:free",
        "x/local",
        "x/fake-echo-1",
        "x/fake-ngram-512",
        "x/fake-ngram-1024",
        "x/fake-ngram-3072",
    ],
)
def test_unlisted_and_zero_price_aliases_stay_unpriced(model: str) -> None:
    assert not cost.is_priced(model)
    assert not cost.is_priced_for(model, embedding=False)
    assert not cost.is_priced_for(model, embedding=True)
    assert cost.llm_cost_usd(model, 1000, 1000) == 0
    assert cost.embed_cost_usd(model, 1000) == 0
    assert cost.cache_read_price_per_1k(model) == 0
    assert cost.turn_cost_usd(model, input_tokens=1000, output_tokens=1000) == 0


@pytest.mark.parametrize(
    ("model", "embedding"),
    [("local", False), ("fake-echo-1", False)]
    + [(f"fake-ngram-{width}", True) for width in (512, 1024, 3072)],
)
def test_exact_zero_prices_keep_their_protocol(model: str, embedding: bool) -> None:
    assert cost.is_priced(model)
    assert cost.is_priced_for(model, embedding=embedding)
    assert not cost.is_priced_for(model, embedding=not embedding)
    assert cost.llm_cost_usd(model, 1000, 1000) == 0
    assert cost.embed_cost_usd(model, 1000) == 0


@pytest.mark.parametrize(
    ("model", "rate"),
    [("openai/text-embedding-3-small", 0.00002), ("google/gemini-embedding-001", 0.00015)],
)
def test_paid_embedding_aliases_keep_their_protocol(model: str, rate: float) -> None:
    assert cost.embed_cost_usd(model, 1000) == pytest.approx(rate)
    assert cost.is_priced_for(model, embedding=True)
    assert not cost.is_priced_for(model, embedding=False)


@pytest.mark.parametrize(
    ("model", "dollars"),
    [
        ("vendor/model.1.2", 0.03),
        ("proxy/vendor/model.1.2", 0.07),
        ("proxy/vendor/model-1.2", 0.11),
        ("free/model.1.2", 0.0),
    ],
)
def test_price_lookup_precedence(
    monkeypatch: pytest.MonkeyPatch, model: str, dollars: float
) -> None:
    for key, rates in {
        "vendor/model.1.2": (0.01, 0.02),
        "model.1.2": (0.03, 0.04),
        "model-1-2": (0.05, 0.06),
        "free/model.1.2": (0.0, 0.0),
    }.items():
        monkeypatch.setitem(cost.PRICE_PER_1K_TOKENS, key, rates)
    assert cost.llm_cost_usd(model, 1000, 1000) == pytest.approx(dollars)


@pytest.mark.parametrize(
    ("model", "rates"),
    [
        ("openai/gpt-6-luna", (0.0001, 0.0005)),
        ("anthropic/claude-haiku-5.5", (0.0001, 0.0005)),
        ("proxy/vendor/claude.haiku.5.5", (0.0001, 0.0005)),
        ("openai/text-embedding-3-small", (0.00002, 0.0)),
        ("local", (0.0, 0.0)),
        ("x/local", (0.0, 0.0)),
        ("unknown/model", (0.0, 0.0)),
    ],
)
def test_base_rate_accessor(model: str, rates: tuple[float, float]) -> None:
    assert cost.price_per_1k_tokens(model) == rates


def test_alias_warnings_keep_only_unpriced_original_names(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cost, "_UNPRICED_SEEN", set())
    with caplog.at_level("WARNING", logger=cost.log.name):
        for model in ("openai/gpt-6-luna", "anthropic/claude-haiku-5.5", "x/local", "x/unknown"):
            cost._note_unpriced(model)
            cost.llm_cost_usd(model, 1000, 1000)
            cost.embed_cost_usd(model, 1000)
            cost.turn_cost_usd(model, input_tokens=1000, output_tokens=1000)
    assert cost._UNPRICED_SEEN == {"x/local", "x/unknown"}
    messages = [r.getMessage() for r in caplog.records if r.name == cost.log.name]
    assert len(messages) == 2
    assert "'x/local'" in messages[0] and "'x/unknown'" in messages[1]


def test_pricing_aliases_do_not_expand_metric_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import metrics
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_model", "gpt-6-luna")
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    assert metrics.model_label("x/gpt-6-luna") == "unlisted"


def test_cache_read_price_is_provider_specific() -> None:
    assert cost.cache_read_price_per_1k("claude-opus-4-8") == pytest.approx(OPUS_IN * 0.1)
    assert cost.cache_read_price_per_1k("gpt-4o-mini") == pytest.approx(MINI_IN * 0.5)
    assert cost.cache_read_price_per_1k("claude-fable-5-1") == 0.00025  # flat override
    assert cost.cache_read_price_per_1k("nobody-9") == 0.0
    assert cost.is_openai_model("gpt-4o") and cost.is_openai_model("o3-mini")
    assert not cost.is_openai_model("claude-sonnet-5")


def test_opus_and_sonnet_5_5_cached_reads_bill_at_a_twentieth_of_the_input_rate() -> None:
    """The provider's price list puts a cache read on these two models at 0.05x of the
    input rate ($0.20 and $0.10 per M); their predecessors read at 0.1x."""
    assert cost.cache_read_price_per_1k("claude-opus-5-5") == pytest.approx(0.0002)
    assert cost.cache_read_price_per_1k("claude-sonnet-5-5") == pytest.approx(0.0001)
    assert cost.cache_read_price_per_1k("claude-opus-5") == pytest.approx(0.0005)
    assert cost.cache_read_price_per_1k("claude-sonnet-5") == pytest.approx(0.0002)
    acc = cost.begin_op()
    # 10,000 uncached at $4 per M, 40,000 read at $0.20 per M, 15,000 out at $20 per M
    cost.report_llm("claude-opus-5-5", 10_000, 15_000, cache_read=40_000)
    assert acc.cost_usd == pytest.approx(0.04 + 0.008 + 0.30)


def test_gpt_6_luna_and_astra_cached_reads_bill_at_a_tenth_of_the_input_rate() -> None:
    """The provider's price list puts cached input for these two models at $0.01 and
    $1.00 per M, 0.1x of their input rates, not the 0.5x of gpt-4o."""
    assert cost.cache_read_price_per_1k("gpt-6-luna") == pytest.approx(0.00001)
    assert cost.cache_read_price_per_1k("gpt-6-astra") == pytest.approx(0.001)


def test_report_llm_prices_the_split_and_counts_the_whole_prompt() -> None:
    acc = cost.begin_op()
    # an opus synthesis: 6,000 uncached + 1,400 cached read + 0 written, 300 out
    cost.report_llm("claude-opus-4-8", 6000, 300, cache_read=1400)
    assert acc.llm_input_tokens == 7400 and acc.llm_output_tokens == 300 and acc.llm_calls == 1
    expected = 6.0 * OPUS_IN + 1.4 * OPUS_IN * 0.1 + 0.3 * OPUS_OUT
    assert acc.cost_usd == pytest.approx(expected)
    before = cost.llm_cost_usd("claude-opus-4-8", 7400, 300)  # the uncached rate
    assert before - acc.cost_usd == pytest.approx(1.4 * OPUS_IN * 0.9)
    assert acc.by_model["claude-opus-4-8"][:4] == [1, 7400, 300, pytest.approx(expected)]


def test_cache_writes_bill_above_the_input_rate() -> None:
    acc = cost.begin_op()
    cost.report_llm("claude-opus-4-8", 0, 0, cache_write_5m=1000, cache_write_1h=1000)
    assert acc.llm_input_tokens == 2000 and acc.llm_calls == 1
    assert acc.cost_usd == pytest.approx(OPUS_IN * 1.25 + OPUS_IN * 2.0)


def test_openai_cached_share_bills_at_half() -> None:
    acc = cost.begin_op()
    # extraction: 21,500 prompt of which 20,000 cached, 400 out
    cost.report_llm("gpt-4o-mini", 1500, 400, cache_read=20000)
    assert acc.llm_input_tokens == 21500
    assert acc.cost_usd == pytest.approx(1.5 * MINI_IN + 20.0 * MINI_IN * 0.5 + 0.4 * MINI_OUT)


def test_a_caller_without_a_breakdown_is_priced_as_before() -> None:
    acc = cost.begin_op()
    cost.report_llm("claude-opus-4-8", 7400, 300)
    assert acc.cost_usd == pytest.approx(cost.llm_cost_usd("claude-opus-4-8", 7400, 300))
    assert cost.turn_cost_usd(
        "claude-opus-4-8", input_tokens=7400, output_tokens=300
    ) == pytest.approx(acc.cost_usd)


class _Response:
    def __init__(self, data: dict) -> None:
        self._data = data
        self.status_code = 200
        self.text = ""

    def json(self) -> dict:
        return self._data

    def raise_for_status(self) -> None:
        pass


class _StubHTTP:
    def __init__(self, data: dict) -> None:
        self._data = data

    async def post(self, url: str, **kwargs: Any) -> _Response:
        return _Response(self._data)


class _Gen:
    def __init__(self, sink: dict) -> None:
        self.sink = sink

    def record_usage(self, tokens_in: int, tokens_out: int, **kw: Any) -> None:
        self.sink.update(tokens_in=tokens_in, tokens_out=tokens_out, **kw)

    def record_content(self, **kw: Any) -> None:
        pass

    async def send(self, request: Any) -> Any:
        return await request


class _Requests(list[dict[str, Any]]):
    """The usage recorded on each request span, in the order the replies were read."""

    def record_usage(self, tokens_in: int, tokens_out: int, **kw: Any) -> None:
        self.append({"tokens_in": tokens_in, "tokens_out": tokens_out, **kw})


async def test_anthropic_client_passes_the_split_to_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.llm import anthropic as anthropic_mod

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    data = {
        "content": [{"type": "text", "text": "hi"}],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 5,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 300,
            "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 100},
        },
    }
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: _StubHTTP(data))
    span: dict = {}

    @contextlib.contextmanager
    def _span(**kw: Any):
        yield _Gen(span)

    monkeypatch.setattr("server.observability.genai.provider_call", _span)
    acc = cost.begin_op()
    result = await anthropic_mod.AnthropicLLMClient(model="claude-opus-4-8").complete(
        "be terse", "say hello", max_tokens=64
    )
    assert result.tokens_in == 1300 and result.cached_input_tokens == 900
    assert acc.llm_input_tokens == 1300 and acc.llm_output_tokens == 5
    assert acc.cost_usd == pytest.approx(
        0.1 * OPUS_IN
        + 0.9 * OPUS_IN * 0.1
        + 0.2 * OPUS_IN * 1.25
        + 0.1 * OPUS_IN * 2.0
        + 0.005 * OPUS_OUT
    )
    assert span["tokens_in"] == 1300 and span["cached_input_tokens"] == 900
    assert span["cache_write_5m_tokens"] == 200 and span["cache_write_1h_tokens"] == 100


@pytest.mark.parametrize(
    ("usage", "asked", "dollars"),
    [
        # The reply names the split: a 1-hour write at $4 per million tokens.
        ({"cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}, "1h", 4.0),
        # A gateway that drops the split: the write has the lifetime the request asked for.
        ({}, "1h", 4.0),
        ({}, "5m", 2.5),
        # A gateway that keeps the object and drops its counts: the same.
        ({"cache_creation": {}}, "1h", 4.0),
        # The provider kept the prefix five minutes whatever was asked: billed as it reports.
        ({"cache_creation": {"ephemeral_5m_input_tokens": 1_000_000}}, "1h", 2.5),
    ],
)
async def test_a_cache_write_is_billed_at_the_lifetime_it_was_written_with(
    monkeypatch: pytest.MonkeyPatch, usage: dict, asked: str, dollars: float
) -> None:
    from server.llm import anthropic as anthropic_mod
    from server.llm import traits

    traits.reset_for_tests()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    data = {
        "content": [{"type": "text", "text": "hi"}],
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 1_000_000,
            **usage,
        },
    }
    monkeypatch.setattr(anthropic_mod, "_http_client", lambda: _StubHTTP(data))
    acc = cost.begin_op()
    with anthropic_mod.cache_ttl(asked):
        await anthropic_mod.AnthropicLLMClient(model="claude-sonnet-5-5").complete("sys", "user")
    assert acc.cost_usd == pytest.approx(dollars)


async def test_openai_client_passes_the_cached_share_to_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.llm import openai as openai_mod

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    data = {
        "status": "completed",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}],
        "usage": {
            "input_tokens": 21500,
            "output_tokens": 400,
            "input_tokens_details": {"cached_tokens": 20000},
        },
    }
    monkeypatch.setattr(openai_mod, "_http_client", lambda: _StubHTTP(data))
    span: dict = {}

    @contextlib.contextmanager
    def _span(**kw: Any):
        yield _Gen(span)

    monkeypatch.setattr("server.observability.genai.provider_call", _span)
    acc = cost.begin_op()
    result = await openai_mod.OpenAILLMClient(model="gpt-4o-mini").complete(
        "sys", "user", max_tokens=64
    )
    assert result.tokens_in == 21500 and result.cached_input_tokens == 20000
    assert acc.llm_input_tokens == 21500
    assert acc.cost_usd == pytest.approx(1.5 * MINI_IN + 20.0 * MINI_IN * 0.5 + 0.4 * MINI_OUT)
    assert span["cached_input_tokens"] == 20000


def test_each_request_of_a_re_sent_call_is_priced_on_its_own_prompt() -> None:
    """A starved reply and its re-send are two requests: each 200,000-token prompt bills at
    gpt-5.4's base rate, not the long-context rate their sum would cross, and each
    request's span carries its own tokens and its entry's cost."""
    from server.llm import openai as openai_mod
    from server.llm.billing import Billed

    starved = openai_mod.Reply("", 200_000, 1_000, 0, 1_000, "length")
    answer = openai_mod.Reply("hi", 200_000, 2_000, 0, 500, "stop")
    requests = _Requests()
    acc = cost.begin_op()
    billed = Billed("gpt-5.4", requests)
    billed.add(starved.usage)
    billed.add(answer.usage)
    base_in, base_out = cost.price_per_1k_tokens("gpt-5.4")
    assert acc.llm_calls == 2
    assert acc.cost_usd == pytest.approx(400 * base_in + 3 * base_out)
    sent = [(r["tokens_in"], r["tokens_out"], r["reasoning_tokens"]) for r in requests]
    assert sent == [(200_000, 1_000, 1_000), (200_000, 2_000, 500)]
    assert [r["cost_usd"] for r in requests] == pytest.approx(
        [200 * base_in + base_out, 200 * base_in + 2 * base_out]
    )


def test_a_reply_whose_ledger_entry_failed_costs_the_span_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`report_llm` books the ledger last, so one that raises booked nothing, and that
    reply's span costs nothing too: the two agree."""
    from server.llm.billing import Billed, Usage
    from server.observability import provider_budget

    observed = provider_budget.observed
    calls: list[str] = []

    def fails_once(model: str, dollars: float) -> None:
        calls.append(model)
        if len(calls) == 1:
            raise RuntimeError("budget unavailable")
        observed(model, dollars)

    monkeypatch.setattr(provider_budget, "observed", fails_once)
    requests = _Requests()
    acc = cost.begin_op()
    billed = Billed("gpt-4o-mini", requests)
    billed.add(Usage(1_000, 100))
    billed.add(Usage(2_000, 200))
    assert len(calls) == 2 and acc.llm_calls == 1
    assert acc.cost_usd == pytest.approx(2 * MINI_IN + 0.2 * MINI_OUT)
    assert [r["cost_usd"] for r in requests] == pytest.approx([0.0, acc.cost_usd])


@pytest.mark.parametrize(
    "model", ("claude-opus-4-8", "openai/gpt-6-luna", "anthropic/claude-haiku-5.5")
)
def test_span_cost_agrees_with_the_ledger(monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    import time

    from server.observability import genai
    from server.workers.cost_event import _worker_event

    class _Span:
        def __init__(self) -> None:
            self.attrs: dict[str, Any] = {}

        def set_attribute(self, k: str, v: Any) -> None:
            self.attrs[k] = v

    span = _Span()
    g = genai._Attempt(span, model)
    g.record_accounting(usage_status="reported", price_model=model)
    g.record_usage(7400, 300, priced=cost.is_priced(model), cached_input_tokens=1400)
    acc = cost.begin_op()
    cost.report_llm(model, 6000, 300, cache_read=1400)
    assert span.attrs["gen_ai.usage.cost"] == pytest.approx(acc.cost_usd)
    assert span.attrs["gen_ai.usage.input_tokens"] == 7400
    assert span.attrs["loom.llm.price_model"] == model
    assert list(acc.by_model) == [model]
    event = _worker_event(
        acc, org="example", namespace="test", operation="worker.test", started=time.monotonic()
    )
    assert event.model == model
    assert event.upstream_cost_usd == pytest.approx(acc.cost_usd)


def test_gpt41_family_is_priced_and_an_unlisted_model_is_named_once(caplog) -> None:
    """The table knows the GPT-4.1 family; a model the table lacks still bills
    $0 but is named once per process at WARNING, so an unpriced model does not
    go unnoticed."""
    assert cost.llm_cost_usd("gpt-4.1-mini", 1_000_000, 100_000) == pytest.approx(0.4 + 0.16)
    assert cost.llm_cost_usd("gpt-4.1", 1_000_000, 0) == pytest.approx(2.0)
    assert cost.llm_cost_usd("gpt-4.1-nano", 0, 1_000_000) == pytest.approx(0.4)
    cost._UNPRICED_SEEN.discard("gpt-9-turbo-xl")
    with caplog.at_level("WARNING"):
        assert cost.llm_cost_usd("gpt-9-turbo-xl", 10_000, 1_000) == 0.0
        assert cost.llm_cost_usd("gpt-9-turbo-xl", 10_000, 1_000) == 0.0
        assert cost.embed_cost_usd("gpt-9-turbo-xl", 500) == 0.0
    hits = [r for r in caplog.records if "no price for model 'gpt-9-turbo-xl'" in r.getMessage()]
    assert len(hits) == 1  # once per process, not once per call
    with caplog.at_level("WARNING"):
        cost.llm_cost_usd("", 10, 10)
        cost.llm_cost_usd("gpt-4o-mini", 10, 10)
    assert not [r for r in caplog.records if "no price for model ''" in r.getMessage()]


def test_gpt5x_is_priced_and_the_41_and_5x_cached_reads_use_their_list_rates() -> None:
    """gpt-5.4 / 5.5 / 5.4-mini at list price under 272K input tokens; cached
    input for the 4.1 family is 0.25x and for 5.x 0.1x of the input rate, not
    OpenAI's generic 0.5x (which stays right for gpt-4o-mini)."""
    assert cost.llm_cost_usd("gpt-5.4", 200_000, 100_000) == pytest.approx(0.5 + 1.5)
    assert cost.llm_cost_usd("gpt-5.5", 200_000, 0) == pytest.approx(1.0)
    assert cost.llm_cost_usd("gpt-5.4-mini", 0, 1_000_000) == pytest.approx(4.5)
    assert cost.cache_read_price_per_1k("gpt-5.4") == pytest.approx(0.00025)
    assert cost.cache_read_price_per_1k("gpt-4.1") == pytest.approx(0.0005)
    assert cost.cache_read_price_per_1k("gpt-4.1-mini") == pytest.approx(0.0001)
    assert cost.cache_read_price_per_1k("gpt-4o-mini") == pytest.approx(0.00015 * 0.5)


def test_an_unpriced_model_on_the_llm_path_is_named_once(caplog) -> None:
    """LLM calls price through `turn_cost_usd` (add_llm), not `llm_cost_usd`;
    an unlisted model there must still be named once at WARNING."""
    cost._UNPRICED_SEEN.discard("gpt-10-unlisted")
    with caplog.at_level("WARNING"):
        acc = cost._Accumulator()
        acc.add_llm("gpt-10-unlisted", 1000, 100)
        acc.add_llm("gpt-10-unlisted", 1000, 100)
        assert cost.turn_cost_usd("gpt-10-unlisted", input_tokens=5, output_tokens=5) == 0.0
    hits = [r for r in caplog.records if "no price for model 'gpt-10-unlisted'" in r.getMessage()]
    assert len(hits) == 1


# Every long-context model, two without a tier, and a provider-prefixed alias of a tiered one.
@pytest.mark.parametrize(
    "model",
    [*sorted(cost._LONG_CONTEXT), "claude-opus-4-8", "gpt-4.1", "anthropic/claude-haiku-5.5"],
)
@pytest.mark.parametrize("above", [False, True])
def test_the_per_share_rates_add_up_to_the_turn_cost(model: str, above: bool) -> None:
    """Each share of a request priced at its rate, at the tier the whole input reaches,
    adds up to `turn_cost_usd` on either side of a long-context threshold."""
    tier = cost._LONG_CONTEXT.get(cost._price_key(model))
    threshold = tier[0] if tier else 200_000
    whole = threshold + 1 if above else threshold
    shares = dict(cache_read_tokens=whole // 2, cache_creation_5m_tokens=1_000)
    shares["cache_creation_1h_tokens"] = 2_000
    shares["input_tokens"] = whole - sum(shares.values())
    rates = cost.token_rates_per_1k(model, input_tokens=whole)
    by_share = (
        shares["input_tokens"] * rates.fresh
        + shares["cache_read_tokens"] * rates.cache_read
        + shares["cache_creation_5m_tokens"] * rates.cache_write_5m
        + shares["cache_creation_1h_tokens"] * rates.cache_write_1h
        + 3_000 * rates.output
    ) / 1000
    assert cost.turn_cost_usd(model, output_tokens=3_000, **shares) == pytest.approx(by_share)
    if tier:
        below = cost.token_rates_per_1k(model, input_tokens=threshold)
        assert (rates.fresh > below.fresh) is above
