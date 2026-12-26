"""Local CPU embedder — provider selection + offline embed behavior.

Covers the optional latency-lever embedder (server/embedding/local.py)
and its wiring through the factory (server/embedding/embedder.py):

  - provider selection: local vs openai via LOOM_EMBEDDING_MODEL and
    the additive LOOM_EMBEDDING_PROVIDER override;
  - the default path still resolves to OpenAI (no default change);
  - the local model-alias → (fastembed name, dim) resolution;
  - the embedder returns an L2-normalized vector of the expected dim
    WITHOUT any network call, exercised against a stub `fastembed`
    (the real package is not a hard dependency and need not be
    installed in the test env).

These are pure-wiring tests: no ClickHouse, no network, no model
download. The heavy fastembed path is gated behind an availability
check in LocalEmbedder.__init__; here we substitute a stub so the
selection + normalization logic is testable offline.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import gc
import logging
import math
import sys
import threading
import weakref
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from pathlib import Path

import pytest

from server.embedding import embedder as emb
from server.embedding import local as local_mod
from server.settings import settings
from tests.unit.clock_fake import ManualClock


@pytest.fixture(autouse=True)
def _isolate_embedder(monkeypatch: pytest.MonkeyPatch):
    """Reset the cached embedder and pin a deterministic embedding config for each
    test, then restore."""
    emb.reset()
    # Default-ish baseline; individual tests override as needed.
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-1024")
    monkeypatch.setattr(settings, "embedding_dim", 1024)
    yield
    emb.reset()


# ---- provider resolution (no instantiation) -----------------------------


def test_provider_inferred_from_model_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_provider", "")
    assert emb.provider_for("fake-ngram-1024") == "fake"
    assert emb.provider_for("local") == "local"
    assert emb.provider_for("local:bge-small") == "local"
    assert emb.provider_for("text-embedding-3-small") == "openai"


def test_explicit_provider_overrides_model_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pinning the provider wins regardless of the model string.
    monkeypatch.setattr(settings, "embedding_provider", "local")
    assert emb.provider_for("text-embedding-3-small") == "local"
    monkeypatch.setattr(settings, "embedding_provider", "openai")
    assert emb.provider_for("fake-ngram-1024") == "openai"


def test_unknown_explicit_provider_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_provider", "cohere")
    with pytest.raises(ValueError, match="unknown LOOM_EMBEDDING_PROVIDER"):
        emb.provider_for("text-embedding-3-small")


def test_unknown_model_with_no_provider_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "embedding_provider", "")
    with pytest.raises(ValueError, match="unknown embedding model"):
        emb.provider_for("nonsense-model-9")


# ---- default factory path (no default change) ---------------------------


def test_default_selects_openai_when_key_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shipping default is OpenAI text-embedding-3-small; with a key
    present and no provider override, the factory returns the OpenAI
    embedder — local must NOT be reachable by default."""
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-small")
    monkeypatch.setattr(settings, "embedding_dim", 1536)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    got = emb.get_embedder()
    assert got.model_name == "text-embedding-3-small"
    assert got.dim == 1536
    # Defensive: it is the OpenAI implementation, not the local one.
    assert type(got).__name__ == "OpenAIEmbedder"


def test_openai_model_without_key_raises_and_builds_no_other_embedder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No key → EmbedderKeyMissing. It must NOT switch to the local provider (a default
    change) nor to the fake one (vectors nothing ranks by meaning)."""
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-small")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(emb.gateway, "keyless", lambda: False)
    with pytest.raises(emb.EmbedderKeyMissing, match="OPENAI_API_KEY"):
        emb.get_embedder()
    assert emb._cached is None


def test_gemini_model_without_key_raises_naming_both_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "gemini-embedding-001")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(emb.EmbedderKeyMissing, match="GEMINI_API_KEY or GOOGLE_API_KEY"):
        emb.get_embedder()
    assert emb._cached is None


def test_explicit_provider_does_not_apply_to_secondary_models(
    _stub_fastembed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LOOM_EMBEDDING_PROVIDER names the served model's provider. A secondary
    vector model infers from its own spec: provider=fake must not turn a
    `text-embedding-3-large` arm into a fake one, and provider=openai must not
    send `local:bge-small` to OpenAI."""
    monkeypatch.setattr(
        settings, "code_search_vector_models", "text-embedding-3-large,local:bge-small"
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setattr(settings, "embedding_provider", "fake")
    large = emb.get_secondary_embedder("text-embedding-3-large")
    assert type(large).__name__ == "OpenAIEmbedder"
    assert large.model_name == "text-embedding-3-large"
    emb.reset()
    monkeypatch.setattr(settings, "embedding_provider", "openai")
    small = emb.get_secondary_embedder("local:bge-small")
    assert type(small).__name__ == "LocalEmbedder"
    # the served model still honours the explicit provider
    assert emb.provider_for("fake-ngram-1024") == "openai"


@pytest.mark.parametrize("label", ["prefix:256:fake-ngram-1024", "ctx:fake-ngram-1024"])
def test_a_label_over_the_served_model_cannot_be_the_served_model(
    monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    monkeypatch.setattr(settings, "embedding_model", label)
    with pytest.raises(ValueError, match="unknown embedding model"):
        emb.get_embedder()


# ---- local model-alias resolution ---------------------------------------


def test_local_specs_name_an_alias() -> None:
    from server.embedding.local_models import PINNED

    assert local_mod._alias("local") == "bge-small"
    assert local_mod._alias("local:") == "bge-small"
    assert local_mod.pinned("local") is PINNED["bge-small"]
    for alias in ("bge-small", "bge-base", "minilm", "qwen3-0.6b", "arctic-m-v2"):
        assert local_mod._alias(f"local:{alias}") == alias
        assert local_mod.pinned(f"local:{alias}") is PINNED[alias]


def test_an_unknown_alias_or_a_non_local_spec_raises() -> None:
    with pytest.raises(ValueError, match="unknown local embedding model alias"):
        local_mod._alias("local:gigantic-model")
    with pytest.raises(ValueError, match="unknown local embedding model alias"):
        local_mod.pinned("local:gigantic-model")
    with pytest.raises(ValueError, match="not a local model spec"):
        local_mod._alias("text-embedding-3-small")


# ---- offline embed via a stub fastembed ----------------------------------


class _StubTextEmbedding:
    """Stand-in for fastembed.TextEmbedding. Records that it was
    constructed and returns a fixed, deliberately NON-unit-norm vector so
    the embedder's defensive L2-normalize is exercised. No network."""

    instantiated_with: list[str] = []
    loaded_from: list[str] = []
    cached_in: list[str] = []
    loaded_threads: list[int | None] = []
    calls: list[list[str]] = []
    batch_sizes: list[int] = []
    # ("registered", alias) and ("loaded", model) in the order they happen
    events: list[tuple[str, str]] = []

    def __init__(
        self,
        model_name: str,
        specific_model_path: str,
        cache_dir: str,
        threads: int | None = None,
    ) -> None:
        type(self).events.append(("loaded", model_name))
        type(self).instantiated_with.append(model_name)
        type(self).loaded_from.append(specific_model_path)
        type(self).cached_in.append(cache_dir)
        type(self).loaded_threads.append(threads)
        self.model_name, self.threads = model_name, threads

    def embed(self, texts, *, batch_size):
        import array

        type(self).calls.append(list(texts))
        type(self).batch_sizes.append(batch_size)
        for _ in texts:
            # 384-dim raw vector (norm != 1) — .tolist() compatible.
            yield array.array("f", [3.0, 4.0] + [0.0] * 382)


class _StubTokenizer:
    """Stand-in for tokenizers.Tokenizer: a word is one id, and every encoding adds the
    two special tokens the model sees. Records the file it was loaded from and the
    calls that turn its truncation and padding off."""

    loaded: list[str] = []
    switched_off: list[str] = []

    @classmethod
    def from_file(cls, path: str) -> _StubTokenizer:
        cls.loaded.append(path)
        return cls()

    def no_truncation(self) -> None:
        type(self).switched_off.append("truncation")

    def no_padding(self) -> None:
        type(self).switched_off.append("padding")

    def encode(self, text: str):
        import types

        return types.SimpleNamespace(ids=[101, *range(len(text.split())), 102])


@pytest.fixture
def _stub_fastembed(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Inject stub `fastembed` and `tokenizers` modules, and pinned files that need no
    fetch, so LocalEmbedder loads offline."""
    from server.embedding import local_models

    _StubTextEmbedding.instantiated_with = []
    _StubTextEmbedding.loaded_from = []
    _StubTextEmbedding.cached_in = []
    _StubTextEmbedding.loaded_threads = []
    _StubTextEmbedding.calls = []
    _StubTextEmbedding.batch_sizes = []
    _StubTextEmbedding.events = []
    _StubTokenizer.loaded = []
    _StubTokenizer.switched_off = []
    monkeypatch.setattr(local_models, "model_dir", lambda alias: tmp_path / alias)
    monkeypatch.setattr(
        local_models,
        "register",
        lambda alias: _StubTextEmbedding.events.append(("registered", alias)),
    )
    monkeypatch.setattr(local_models, "tokenizer_dir", lambda alias: tmp_path / alias)
    import importlib.machinery
    import types

    stub = types.ModuleType("fastembed")
    # Found as an installed package is (`catalog.fastembed_installed`): building the
    # embedder checks it first.
    stub.__spec__ = importlib.machinery.ModuleSpec("fastembed", None)
    stub.TextEmbedding = _StubTextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", stub)
    tokenizers = types.ModuleType("tokenizers")
    tokenizers.Tokenizer = _StubTokenizer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tokenizers", tokenizers)
    yield stub


@pytest.mark.asyncio
async def test_local_embed_returns_unit_norm_vector_offline(
    _stub_fastembed,
) -> None:
    """The local embedder returns an L2-normalized vector of the model's
    dim with no network — the stub provides a non-unit vector and the
    embedder normalizes it."""
    e = local_mod.LocalEmbedder(spec="local:bge-small")
    assert e.dim == 384
    assert e.model_name == "local:bge-small"
    assert e.fastembed_name == "BAAI/bge-small-en-v1.5"

    vec = await e.embed("how do I configure the embedder")
    assert len(vec) == 384
    norm = math.sqrt(sum(x * x for x in vec))
    assert norm == pytest.approx(1.0, abs=1e-6)
    # [3,4,0,...] normalizes to [0.6, 0.8, 0, ...]
    assert vec[0] == pytest.approx(0.6, abs=1e-6)
    assert vec[1] == pytest.approx(0.8, abs=1e-6)
    # The stub loaded the model by its fastembed name, and exactly once (lazy load).
    assert _StubTextEmbedding.instantiated_with == ["BAAI/bge-small-en-v1.5"]
    assert _StubTextEmbedding.loaded_from[0].endswith("bge-small")
    # The library's cache directory is the model's own: it makes none of its choosing.
    assert _StubTextEmbedding.cached_in == _StubTextEmbedding.loaded_from


@pytest.mark.asyncio
async def test_local_embed_empty_input_is_zero_vector(_stub_fastembed) -> None:
    e = local_mod.LocalEmbedder(spec="local")
    vec = await e.embed("   ")
    assert vec == [0.0] * 384
    # No model load needed for the empty short-circuit.
    assert _StubTextEmbedding.instantiated_with == []


@pytest.mark.parametrize("batch_size", [1, 16, 32])
@pytest.mark.asyncio
async def test_local_embed_many_is_one_inference_call_over_the_raw_texts(
    _stub_fastembed,
    monkeypatch: pytest.MonkeyPatch,
    batch_size: int,
) -> None:
    """The write path sends raw text (queries are normalised; batches are
    not) in one inference call; a blank text is a zero vector in its slot."""
    monkeypatch.setattr(settings, "local_embedding_batch_size", batch_size)
    e = local_mod.LocalEmbedder(spec="local")
    out = await e.embed_many(["a  b", "   ", "c\n\nd"])
    assert _StubTextEmbedding.calls == [["a  b", "c\n\nd"]]
    assert out[1] == [0.0] * 384
    assert out[0][:2] == pytest.approx([0.6, 0.8]) and out[2][:2] == pytest.approx([0.6, 0.8])
    await e.embed("a  b")
    assert _StubTextEmbedding.calls[-1] == ["a b"]
    assert _StubTextEmbedding.batch_sizes == [batch_size, batch_size]


def _words(n: int) -> str:
    return " ".join(f"w{i}" for i in range(n))


def test_the_tokenizer_counts_whole_texts_with_their_special_tokens(_stub_fastembed) -> None:
    """Truncation and padding are off, or a tokenizer file that states a truncation
    would cap every count at the limit and hide every input past it."""
    e = local_mod.LocalEmbedder(spec="local")
    assert e.count_tokens(_words(600)) == 602
    (loaded,) = _StubTokenizer.loaded
    assert loaded.endswith("bge-small/tokenizer.json")
    assert sorted(_StubTokenizer.switched_off) == ["padding", "truncation"]
    e.count_tokens("again")
    assert len(_StubTokenizer.loaded) == 1  # loaded once


def test_the_limit_is_the_pin_and_reads_no_file(_stub_fastembed) -> None:
    from server.embedding import local_models

    e = local_mod.LocalEmbedder(spec="local:bge-small")
    assert e.max_input_tokens == local_models.PINNED["bge-small"].max_input_tokens == 512
    assert local_mod.LocalEmbedder(spec="local:minilm").max_input_tokens == 256
    assert local_mod.LocalEmbedder(spec="local:qwen3-0.6b").max_input_tokens == 2048
    assert local_mod.LocalEmbedder(spec="local:arctic-m-v2").max_input_tokens == 512
    assert _StubTokenizer.loaded == []


@pytest.mark.asyncio
async def test_embed_many_refuses_a_text_past_the_limit_before_any_inference(
    _stub_fastembed,
) -> None:
    from server.embedding._provider import EmbedderInputTooLarge

    e = local_mod.LocalEmbedder(spec="local")
    with pytest.raises(EmbedderInputTooLarge, match="513 tokens"):
        await e.embed_many(["short", _words(511)])
    assert _StubTextEmbedding.calls == []
    await e.embed_many([_words(510)])  # 512 tokens with the special ones
    assert _StubTextEmbedding.calls == [[_words(510)]]


@pytest.mark.asyncio
async def test_embed_cuts_a_query_past_the_limit_with_the_mark(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.token_counter import TRUNCATION_MARK
    from tests.unit.embedder_tokens import count_embed_inputs

    counted = count_embed_inputs(monkeypatch)
    e = local_mod.LocalEmbedder(spec="local")
    await e.embed(_words(598))
    ((sent,),) = _StubTextEmbedding.calls
    assert sent.endswith(TRUNCATION_MARK.strip()) and e.count_tokens(sent) <= 512
    assert counted["cut"] == [{"path": "query"}]


@pytest.mark.asyncio
async def test_one_request_runs_one_inference_for_a_query_several_legs_embed(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sections of one context.pack and the legs of one search embed the same
    query at the same moment. The second waits for the first's vector, and a later
    one reads it from the process cache, as with a hosted embedder."""
    from server.embedding import _cache as query_cache
    from server.observability import genai

    monkeypatch.setattr(settings, "embedding_cache_shared", False)
    query_cache._cache.clear()
    genai.set_identity(org="acme", namespace="ns", operation="context.pack")
    try:
        e = local_mod.LocalEmbedder(spec="local")
        first, second = await asyncio.gather(
            e.embed("where is the bound set"), e.embed("where is the  bound set")
        )
        # `local` is this alias: the same weights, so the same cache entries
        third = await local_mod.LocalEmbedder(spec="local:bge-small").embed(
            "where is the bound set"
        )
    finally:
        genai._identity.set(None)
        query_cache._cache.clear()
    assert first == second == third
    assert first[:2] == pytest.approx([0.6, 0.8])
    assert _StubTextEmbedding.calls == [["where is the bound set"]]


@pytest.mark.asyncio
async def test_factory_returns_local_when_selected(
    monkeypatch: pytest.MonkeyPatch, _stub_fastembed
) -> None:
    """End-to-end through get_embedder(): LOOM_EMBEDDING_MODEL=local:* and
    LOOM_EMBEDDING_PROVIDER=local both yield a working local embedder."""
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "local:minilm")
    got = emb.get_embedder()
    assert type(got).__name__ == "LocalEmbedder"
    assert got.dim == 384
    vec = await got.embed("ping")
    assert len(vec) == 384

    # Provider-pinned form, with the model string left at an OpenAI name:
    # the factory uses the default local spec ('local' → bge-small, 384).
    emb.reset()
    monkeypatch.setattr(settings, "embedding_provider", "local")
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-small")
    got2 = emb.get_embedder()
    assert type(got2).__name__ == "LocalEmbedder"
    assert got2.dim == 384
    assert got2.model_name == "local"


async def test_a_configuration_change_that_keeps_the_local_model_keeps_its_session(
    monkeypatch: pytest.MonkeyPatch, _stub_fastembed
) -> None:
    """A Models & keys save sets the new settings, then resets the served embedder in every
    process, a new LLM or a rotated key included. Kept, the same local model serves on the
    session it loaded, through a second save and the check that comes before it, where a
    new embedder would load a second copy beside the one requests in flight hold. Another
    model, another spec of it, another provider, or a reset that keeps nothing drops it."""
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "local:minilm")
    served = emb.get_embedder()
    await served.embed("ping")
    emb.reset(keep_local=True)
    assert emb.built_embedder() is served  # the next save's check embeds on it
    emb.reset(keep_local=True)  # that save, with no embed between
    assert emb.get_embedder() is served
    await served.embed("pong")
    assert len(_StubTextEmbedding.instantiated_with) == 1

    monkeypatch.setattr(settings, "embedding_model", "local:bge-small")
    emb.reset(keep_local=True)
    assert emb.built_embedder() is None  # the old session is released at once
    other = emb.get_embedder()
    assert other is not served and other.model_name == "local:bge-small"
    monkeypatch.setattr(settings, "embedding_model", "local")
    emb.reset(keep_local=True)
    default = emb.get_embedder()
    assert default is not other and default.model_name == "local"
    emb.reset()
    assert emb.get_embedder() is not default
    monkeypatch.setattr(settings, "embedding_provider", "compatible")
    monkeypatch.setattr(settings, "embedding_model", "local")
    emb.reset(keep_local=True)  # an endpoint's model id is not the local model
    assert emb.built_embedder() is None
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-1024")
    emb.reset(keep_local=True)
    assert type(emb.get_embedder()).__name__ == "FakeNGramEmbedder"
    emb.reset(keep_local=True)  # a fake is not kept
    assert emb.built_embedder() is None


def test_an_embedder_serves_every_spec_of_its_model_and_no_other(_stub_fastembed) -> None:
    """A Models & keys check reuses the served embedder by it: `local` and its default
    alias are one model, another alias is not, and an unknown alias is no model."""
    from server.settings.catalog import DEFAULT_LOCAL_EMBEDDING_MODEL, LOCAL_EMBEDDING_MODELS

    e = local_mod.LocalEmbedder(spec="local")
    assert e.serves(f"local:{DEFAULT_LOCAL_EMBEDDING_MODEL}")
    assert e.serves("local")
    other = next(a for a in LOCAL_EMBEDDING_MODELS if a != DEFAULT_LOCAL_EMBEDDING_MODEL)
    assert not e.serves(f"local:{other}")
    with pytest.raises(ValueError, match="unknown local embedding model alias"):
        e.serves("local:nope")
    assert _StubTextEmbedding.instantiated_with == []  # no model loaded


def test_the_built_embedder_is_the_served_one_and_none_before_it_is_built() -> None:
    """A Models & keys check reads it without building an embedder of its own."""
    emb.reset()
    assert emb.built_embedder() is None
    served = emb.get_embedder()  # the fake model the fixture configures
    assert type(served).__name__ == "FakeNGramEmbedder"
    assert emb.built_embedder() is served
    emb.reset()
    assert emb.built_embedder() is None


def test_local_provider_missing_package_raises_clear_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A fastembed that is installed but does not import (a missing one is refused before
    the embedder is built, `_served`) raises an actionable ImportError naming the error's
    kind, and the import error's own text goes to the log, not to the caller."""
    # Ensure no stub is present and the import fails.
    monkeypatch.setitem(sys.modules, "fastembed", None)
    with caplog.at_level(logging.WARNING, logger=local_mod.__name__):
        with pytest.raises(ImportError) as raised:
            local_mod.LocalEmbedder(spec="local:bge-small")
    said = str(raised.value)
    assert "fastembed package, which does not import here (ModuleNotFoundError)." in said
    assert "import of fastembed halted" not in said
    logged = [r.getMessage() for r in caplog.records if r.name == local_mod.__name__]
    assert any("import of fastembed halted" in m for m in logged), logged


def test_calibration_does_not_treat_local_as_fake() -> None:
    """The adaptive-threshold probe skips ONLY fake embedders. The local
    embedder's model_name must not contain 'fake', so the percentile probe
    re-derives gates per local model (the dim/distribution-safety path)."""
    assert "fake" not in "local".lower()
    assert "fake" not in "local:bge-small".lower()
    assert "fake" not in "local:minilm".lower()


def test_secondary_embedder_is_allow_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    emb.reset()
    monkeypatch.setattr(emb.settings, "code_search_vector_models", "")
    with pytest.raises(ValueError):
        emb.get_secondary_embedder("fake-ngram-64")
    monkeypatch.setattr(emb.settings, "code_search_vector_models", "fake-ngram-64, fake-ngram-32")
    a = emb.get_secondary_embedder("fake-ngram-64")
    assert a.dim == 64 and a.model_name == "fake-ngram-64"
    assert emb.get_secondary_embedder("fake-ngram-64") is a  # cached per spec
    assert emb.allowed_vector_models() == ["fake-ngram-64", "fake-ngram-32"]
    emb.reset()


def test_the_served_fake_model_has_one_width_on_every_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A coded vector column takes one length: the served model named as a
    secondary spec is built at LOOM_EMBEDDING_DIM, like get_embedder()."""
    emb.reset()
    monkeypatch.setattr(emb.settings, "embedding_model", "fake-ngram-1024")
    monkeypatch.setattr(emb.settings, "embedding_dim", 3072)
    monkeypatch.setattr(emb.settings, "code_search_vector_models", "fake-ngram-1024, fake-ngram-64")
    assert emb.get_secondary_embedder("fake-ngram-1024").dim == 3072
    assert emb.get_secondary_embedder("fake-ngram-64").dim == 64
    emb.reset()


def test_each_web_worker_gets_its_share_of_the_cpus_for_onnx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import web_workers
    from server.embedding import local

    monkeypatch.setattr(web_workers, "cpu_limit", lambda: 8)
    monkeypatch.setattr(emb.settings, "web_workers", 4)
    assert local.onnx_threads() == 2
    monkeypatch.setattr(emb.settings, "web_workers", 16)
    assert local.onnx_threads() == 1


def test_onnx_threads_stay_within_the_cpu_quota(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.core import web_workers
    from server.embedding import local

    (tmp_path / "cpu.max").write_text("200000 100000\n")
    limit = functools.partial(web_workers.cpu_limit, cpus=32, proc_cgroup="0::/\n", root=tmp_path)
    monkeypatch.setattr(web_workers, "cpu_limit", limit)
    monkeypatch.setattr(emb.settings, "web_workers", 1)
    assert local.onnx_threads() == 2


@pytest.mark.parametrize(
    ("spec", "system", "machine", "workers", "threads"),
    [
        ("local", "Darwin", "arm64", 1, 4),
        ("local:bge-small", "Darwin", "arm64", 7, 2),
        ("local:bge-base", "Darwin", "arm64", 1, 14),
        ("local", "Darwin", "x86_64", 1, 14),
        ("local", "Linux", "arm64", 1, 14),
    ],
)
def test_bge_small_limits_session_threads_on_arm64_macos(
    _stub_fastembed,
    monkeypatch: pytest.MonkeyPatch,
    spec: str,
    system: str,
    machine: str,
    workers: int,
    threads: int,
) -> None:
    import platform

    from server.core import web_workers

    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(web_workers, "cpu_limit", lambda: 14)
    monkeypatch.setattr(settings, "web_workers", workers)
    local_mod.LocalEmbedder(spec)._load()
    assert _StubTextEmbedding.loaded_threads == [threads]
    assert local_mod.onnx_threads() == 14 // workers


@pytest.mark.asyncio
# arctic's serial batches are a server process's: in a bulk process its texts run on the
# streams too, which `code_backfill_workers.sized` counts a stream's memory for.
@pytest.mark.parametrize("spec", ["local", "local:arctic-m-v2"])
async def test_a_bulk_process_embeds_one_text_per_inference_on_its_share_of_the_cpus(
    _stub_fastembed,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    spec: str,
) -> None:
    """`share_cpus`, for a model with no token budget: a one-thread session, every text
    its own inference whatever the batch size setting, as many side by side as the
    process's share of the CPUs."""
    import array
    import threading

    from server.core import web_workers

    # An inference returns once four are in flight; twelve texts pass it three times.
    four_in_flight = threading.Barrier(4, timeout=30)
    lock, running = threading.Lock(), {"now": 0, "peak": 0, "threads": 0}

    class _Gated(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            with lock:
                running["now"] += 1
                running["peak"] = max(running["peak"], running["now"])
                running["threads"] = self.threads
                type(self).calls.append(list(texts))
                type(self).batch_sizes.append(batch_size)
            four_in_flight.wait()
            with lock:
                running["now"] -= 1
            return [array.array("f", [float(len(t)), 1.0]) for t in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _Gated)
    monkeypatch.setattr(web_workers, "cpu_limit", lambda: 8)
    monkeypatch.setattr(settings, "local_embedding_batch_size", 16)
    e = local_mod.LocalEmbedder(spec=spec)
    with caplog.at_level(logging.INFO, logger=local_mod.__name__):
        e.share_cpus(2)
    assert caplog.messages == [
        f"local embedder {spec} embeds on one-thread streams (streams=4, processes=2)"
    ]
    texts = ["x" * n for n in range(1, 13)]
    out = await e.embed_many([*texts[:6], "  ", *texts[6:]])
    assert sorted(_Gated.calls) == sorted([t] for t in texts), "one inference per text"
    assert set(_Gated.batch_sizes) == {1}
    assert running["peak"] == 4 and running["threads"] == 1
    assert out.pop(6) == [0.0] * e.dim, "a blank text is a zero vector in its slot"
    assert [round(v[0] / v[1]) for v in out] == list(range(1, 13)), "in input order"


def test_a_process_s_streams_stay_within_its_cpus(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.core import web_workers

    monkeypatch.setattr(web_workers, "cpu_limit", lambda: 2)
    e = local_mod.LocalEmbedder(spec="local")
    with caplog.at_level(logging.INFO, logger=local_mod.__name__):
        e.share_cpus(1)
        e.share_cpus(4)  # more processes than CPUs: one stream each
    assert [m.split("(")[1] for m in caplog.messages] == [
        "streams=2, processes=1)",
        "streams=1, processes=4)",
    ]


@pytest.mark.parametrize(
    ("env", "dim"),
    [
        ({"LOOM_EMBEDDING_MODEL": "local:bge-base"}, 768),
        ({"LOOM_EMBEDDING_MODEL": "local:qwen3-0.6b"}, 1024),
        ({"LOOM_EMBEDDING_MODEL": "local:arctic-m-v2"}, 768),
        ({"LOOM_EMBEDDING_MODEL": "local"}, 384),
        ({"LOOM_EMBEDDING_MODEL": "x", "LOOM_EMBEDDING_PROVIDER": "local"}, 384),
        ({"LOOM_EMBEDDING_MODEL": "local:bge-base", "LOOM_EMBEDDING_DIM": "512"}, 512),
        ({"LOOM_EMBEDDING_MODEL": "fake-ngram-3072"}, 3072),
        ({"LOOM_EMBEDDING_MODEL": "local:nope"}, 3072),  # refused when built
    ],
)
def test_an_unset_width_is_the_local_models_own(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], dim: int
) -> None:
    """The schema is sized from `embedding_dim`, so a coded table created at the
    default 3072 would refuse every vector a 384-dim local model writes. An
    inferred width is not the env's choice."""
    from server.settings import Settings

    for var in ("LOOM_EMBEDDING_MODEL", "LOOM_EMBEDDING_DIM", "LOOM_EMBEDDING_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    s = Settings(_env_file=None)
    assert s.embedding_dim == dim
    assert ("embedding_dim" in s.env_fields_set()) is ("LOOM_EMBEDDING_DIM" in env)


# ---- query prefixes ----------------------------------------------------------


@pytest.mark.parametrize("alias", ["bge-small", "bge-base", "minilm"])
@pytest.mark.asyncio
async def test_the_existing_aliases_embed_their_text_with_no_prefix(
    _stub_fastembed, alias: str
) -> None:
    """Their vector spaces and query-cache keys stay what they were: no prefix, no
    registration, no token budget, batches side by side; and a backfill counts one GiB for
    each worker."""
    from server.embedding import local_models

    pin = local_models.PINNED[alias]
    assert (
        pin.query_prefix,
        pin.listing,
        pin.max_batch_tokens,
        pin.query_lane_tokens,
        pin.footprint,
        pin.serial_batches,
    ) == ("", None, None, None, None, False)
    e = local_mod.LocalEmbedder(spec=f"local:{alias}")
    assert e._cache_model == f"local:{alias}@{pin.revision}"
    await e.embed("a  b")
    await e.embed_many(["a  b"])
    await e._embed_query_raw("a  b")
    assert _StubTextEmbedding.calls == [["a b"], ["a  b"], ["a b"]]


_QWEN3_QUERY = (
    "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"
)


@pytest.mark.parametrize(
    ("alias", "prefix"), [("qwen3-0.6b", _QWEN3_QUERY), ("arctic-m-v2", "query: ")]
)
@pytest.mark.asyncio
async def test_a_query_carries_the_pinned_prefix_and_a_document_does_not(
    _stub_fastembed, alias: str, prefix: str
) -> None:
    """The prefix goes on after the query is normalised, so its newline stays; a document
    is sent as it is, as the model's card prescribes."""
    e = local_mod.LocalEmbedder(spec=f"local:{alias}")
    await e.embed("what   is\nloom")
    await e.embed_many(["Loom  stores\nmemories."])
    assert _StubTextEmbedding.calls == [[prefix + "what is loom"], ["Loom  stores\nmemories."]]


@pytest.mark.asyncio
async def test_a_model_fastembed_does_not_list_is_registered_before_it_loads(
    _stub_fastembed,
) -> None:
    e = local_mod.LocalEmbedder(spec="local:arctic-m-v2")
    assert _StubTextEmbedding.events == []  # building it registers nothing
    await e.embed_many(["one", "two"])
    await e.embed("three")
    assert _StubTextEmbedding.events == [
        ("registered", "arctic-m-v2"),
        ("loaded", "loom/arctic-m-v2"),
    ]


def _toy(monkeypatch: pytest.MonkeyPatch, **pin: object) -> local_mod.LocalEmbedder:
    """A LocalEmbedder of a toy alias pinned with `pin`, 384 dimensions wide."""
    from server.embedding import local_models
    from server.settings.catalog import LOCAL_EMBEDDING_MODELS

    fields: dict[str, object] = {"revision": "r1", "files": {}, "max_input_tokens": 512}
    monkeypatch.setitem(local_models.PINNED, "toy", local_models.PinnedModel(**{**fields, **pin}))
    monkeypatch.setitem(LOCAL_EMBEDDING_MODELS, "toy", ("org/toy", 384))
    return local_mod.LocalEmbedder(spec="local:toy")


@pytest.mark.asyncio
async def test_a_query_is_cut_with_its_prefix_counted(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.token_counter import TRUNCATION_MARK
    from tests.unit.embedder_tokens import count_embed_inputs

    counted = count_embed_inputs(monkeypatch)
    e = _toy(monkeypatch, query_prefix="Instruct: find\nQuery: ")
    await e.embed(_words(598))
    ((sent,),) = _StubTextEmbedding.calls
    assert sent.startswith("Instruct: find\nQuery: w0 w1")
    assert sent.endswith(TRUNCATION_MARK.strip()) and e.count_tokens(sent) <= 512
    assert counted["cut"] == [{"path": "query"}]
    assert e.count_tokens(_words(510)) == 512  # a document's count is its own text's


@pytest.mark.asyncio
async def test_the_raw_paths_never_use_the_query_cache(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild and the connection check embed with them: one keeps each vector's
    purpose, and neither reads nor fills a serving cache."""

    async def no_cache(*args: object, **kwargs: object) -> object:
        raise AssertionError("the query cache must not be used")

    monkeypatch.setattr(local_mod, "cached_embed", no_cache)
    e = _toy(monkeypatch, query_prefix="q: ")
    await e._embed_query_raw("a  b")
    await e._embed_document_raw("a  b")
    assert _StubTextEmbedding.calls == [["q: a b"], ["a  b"]]


# ---- the token budget of one inference ---------------------------------------


@pytest.mark.parametrize(
    ("tokens", "budget", "size", "batches"),
    [
        ({0: 18, 1: 4, 2: 10, 3: 4, 4: 4, 5: 10, 6: 4}, 20, 16, [[1, 3, 4, 6], [2, 5], [0]]),
        ({0: 18, 1: 4, 2: 10, 3: 4, 4: 4, 5: 10, 6: 4}, 20, 2, [[1, 3], [4, 6], [2, 5], [0]]),
        ({0: 30, 1: 5}, 20, 16, [[1], [0]]),  # a text past the budget is its own batch
        ({}, 20, 16, []),
    ],
)
def test_a_batch_holds_at_most_its_budget_of_padded_tokens(
    tokens: dict[int, int], budget: int, size: int, batches: list[list[int]]
) -> None:
    got = local_mod.within_budget(tokens, budget, size)
    assert got == batches
    for batch in got:
        assert len(batch) <= size
        assert len(batch) == 1 or len(batch) * max(tokens[i] for i in batch) <= budget


@pytest.mark.asyncio
async def test_a_budgeted_model_splits_a_batch_and_answers_in_input_order(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    import array

    class _Lengths(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            type(self).calls.append(list(texts))
            type(self).batch_sizes.append(batch_size)
            return [array.array("f", [float(len(t.split())), 1.0]) for t in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _Lengths)
    monkeypatch.setattr(settings, "local_embedding_batch_size", 16)
    e = _toy(monkeypatch, max_input_tokens=20, max_batch_tokens=20)
    # 16, 2, 8, 2, 2, 8 and 2 words: 18, 4, 10, 4, 4, 10 and 4 tokens with the special ones
    texts = [_words(n) for n in (16, 2, 8, 2, 2, 8, 2)]
    out = await e.embed_many([*texts[:3], "  ", *texts[3:]])
    assert [len(call) for call in _Lengths.calls] == [4, 2, 1]
    assert _Lengths.batch_sizes == [4, 2, 1]
    assert max(len(c) * max(e.count_tokens(t) for t in c) for c in _Lengths.calls) <= 20
    assert out.pop(3) == [0.0] * 384, "a blank text is a zero vector in its slot"
    assert [round(v[0] / v[1]) for v in out] == [16, 2, 8, 2, 2, 8, 2], "in input order"


@pytest.mark.asyncio
async def test_a_budgeted_model_tokenizes_each_document_once(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size check's counts split the batch, so no document is counted twice."""
    e = _toy(monkeypatch, max_input_tokens=20, max_batch_tokens=20)
    count_tokens, seen = e.count_tokens, []

    def counted(text: str) -> int:
        seen.append(text)
        return count_tokens(text)

    monkeypatch.setattr(e, "count_tokens", counted)
    texts = [_words(n) for n in (16, 2, 8)]
    out = await e.embed_many([*texts, "  "])
    assert sorted(seen) == sorted(texts)
    assert len(out) == 4 and out[3] == [0.0] * 384


def _count_sent(
    monkeypatch: pytest.MonkeyPatch, alias: str, lane: local_mod.Lane = "batches"
) -> list[object]:
    """One entry per work item sent to the alias's executor of `lane`, as it is sent."""
    executor = local_mod._inference_executor(alias, lane)
    sent: list[object] = []
    submit = executor.submit

    def counted(fn: Callable[..., object], /, *args: object, **kwargs: object) -> object:
        sent.append(fn)
        return submit(fn, *args, **kwargs)

    monkeypatch.setattr(executor, "submit", counted)
    return sent


async def _until(predicate: Callable[[], bool], what: str) -> None:
    """Polls `predicate` on the event loop for up to 30 s, so the wait holds no thread of
    any executor."""
    for _ in range(6000):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting until {what}")


@pytest.mark.asyncio
async def test_a_budgeted_model_runs_one_inference_at_a_time_in_the_process(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whichever embedder of the alias, request or event loop sends it: two embedders, as
    the served one and a rebuild's hold, never infer side by side."""
    import array
    import threading

    entered, release = threading.Event(), threading.Event()
    guard, running = threading.Lock(), {"now": 0, "peak": 0}

    class _Held(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            with guard:
                running["now"] += 1
                running["peak"] = max(running["peak"], running["now"])
            entered.set()
            release.wait(timeout=30)
            with guard:
                running["now"] -= 1
            return [array.array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _Held)
    first = _toy(monkeypatch, max_batch_tokens=512)
    second = local_mod.LocalEmbedder(spec="local:toy")
    sent = _count_sent(monkeypatch, "toy")
    await first._ensure_loaded()
    await second._ensure_loaded()
    one = asyncio.create_task(first.embed_many(["a"]))
    tasks = [one]
    try:
        await asyncio.to_thread(entered.wait, 30)
        other = asyncio.create_task(asyncio.to_thread(asyncio.run, second.embed_many(["b"])))
        tasks.append(other)
        await _until(
            lambda: len(sent) == 2, "the second inference is queued on the alias's executor"
        )
        assert running["now"] == 1, "the second inference waits for the first"
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert running["peak"] == 1


@pytest.mark.asyncio
async def test_a_budgeted_model_declines_streams_and_keeps_to_its_share_of_the_cpus(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each stream would hold a long text's activations: the model keeps one session,
    whose threads are the process's share of the CPUs when `processes` embed side by
    side (`loom code backfill --workers`), not every CPU each, and says why."""
    from server.core import web_workers

    monkeypatch.setattr(web_workers, "cpu_limit", lambda: 8)
    monkeypatch.setattr(settings, "web_workers", 1)
    e = _toy(monkeypatch, max_batch_tokens=2048)
    await e.embed_many(["loaded before"])  # on every thread the process has
    # A logger level an earlier test left at INFO captures the load lines too.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=local_mod.__name__):
        e.share_cpus(3)
    said = caplog.messages
    await e.embed_many(["a", "b"])
    assert e._streams is None
    assert _StubTextEmbedding.loaded_threads == [8, 2], "opened again on its share"
    assert said == [
        "local embedder local:toy keeps one inference at a time (threads=2, processes=3): "
        "its activations hold up to 2048 tokens, and a stream would hold that many"
    ]


def test_a_waiting_budgeted_inference_holds_no_thread_of_the_default_executor(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call waits its turn on the model's own executor: with one held there, other
    calls queued behind it leave `asyncio.to_thread` work of the loop free to run."""
    import array
    import threading
    from concurrent.futures import ThreadPoolExecutor

    entered, release = threading.Event(), threading.Event()

    class _Held(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            entered.set()
            release.wait(timeout=30)
            return [array.array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _Held)
    e = _toy(monkeypatch, max_batch_tokens=512)
    sent = _count_sent(monkeypatch, "toy")

    async def main() -> str:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
        await e._ensure_loaded()
        held = [asyncio.create_task(e.embed_many([text])) for text in ("a", "b", "c", "d")]
        await _until(entered.is_set, "the first inference runs")
        await _until(lambda: len(sent) == 4, "the other three are queued on the model's executor")
        try:
            return await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 5)
        finally:
            release.set()
            await asyncio.gather(*held)

    assert asyncio.run(main()) == "free"


@pytest.mark.asyncio
async def test_a_search_answers_within_its_bound_beside_a_held_document(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document batch holds the budgeted model's lane, as a long text does for seconds
    on a CPU. A search's query runs on the query lane beside it and answers within
    `memory_search_embed_bound_s` on its first attempt; a longer one is cut to
    `query_lane_tokens` first and does the same, so at most one budget and one short
    query's activations are held at once. The same long query from another caller is cut
    to the input limit and takes its turn with the documents."""
    import array
    import threading

    from server.embedding.bound import bounded_embed

    entered, release = threading.Event(), threading.Event()

    class _HeldDocuments(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            type(self).calls.append(list(texts))
            if not texts[0].startswith("q: "):
                entered.set()
                release.wait(timeout=30)
            return [array.array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _HeldDocuments)
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 2.5)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 0)
    e = _toy(monkeypatch, query_prefix="q: ", max_batch_tokens=512, query_lane_tokens=16)
    batches, queries = _count_sent(monkeypatch, "toy"), _count_sent(monkeypatch, "toy", "queries")
    document = asyncio.create_task(e.embed_many([_words(300)]))
    try:
        await asyncio.to_thread(entered.wait, 30)
        vector = await bounded_embed(e, "where is the  config")  # 7 tokens, prefix counted
        assert vector == [1.0, 0.0]
        assert (len(batches), len(queries)) == (1, 1)
        assert await bounded_embed(e, _words(40)) == [1.0, 0.0]  # 43 tokens, cut to 16
        assert (len(batches), len(queries)) == (1, 2)
        other = asyncio.create_task(e.embed(_words(40)))
        await _until(lambda: len(batches) == 2, "the other caller's query is queued")
        assert not document.done() and not other.done()
    finally:
        release.set()
        await document
    assert await other == [1.0, 0.0]
    assert _HeldDocuments.calls[1] == ["q: where is the config"]
    assert e.count_tokens(_HeldDocuments.calls[2][0]) == 16
    assert _HeldDocuments.calls[3] == ["q: " + _words(40)]


@pytest.mark.asyncio
async def test_a_search_query_reaches_its_lane_without_a_default_executor_thread(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_fit` counts a query on the event loop once the tokenizer is loaded, so its count
    for the query lane is made there too: a default executor whose threads are all busy
    cannot hold a search back before its lane. A document batch and a rebuild's query are
    counted off the loop."""
    import threading

    e = _toy(monkeypatch, query_prefix="q: ", max_batch_tokens=512, query_lane_tokens=16)
    queries = _count_sent(monkeypatch, "toy", "queries")
    await e.embed("warm up")  # loads the tokenizer and the session
    hops: list[object] = []
    to_thread = asyncio.to_thread

    async def recorded(fn, /, *args, **kwargs):
        hops.append(fn)
        return await to_thread(fn, *args, **kwargs)

    loop_thread, on_loop = threading.get_ident(), []
    count_tokens = e.count_tokens

    def counted(text: str) -> int:
        on_loop.append(threading.get_ident() == loop_thread)
        return count_tokens(text)

    monkeypatch.setattr(asyncio, "to_thread", recorded)
    monkeypatch.setattr(e, "count_tokens", counted)
    await e.embed("where is the config")
    assert hops == [] and len(queries) == 2
    assert on_loop and all(on_loop)
    on_loop.clear()
    await e.embed_many([_words(20)])
    assert on_loop and not any(on_loop)
    on_loop.clear()
    await e._embed_query_raw("where is the config")
    assert on_loop and not any(on_loop)


@pytest.mark.asyncio
async def test_a_long_search_query_is_cut_to_the_query_lane_and_runs_on_it(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qwen3's search query of 500 tokens holds 96 with its instruction once cut, so it
    runs on the query lane and searches by its head, never behind a document; a search
    and a rebuild of a search's stored query vector cut it alike."""
    from server.core.token_counter import TRUNCATION_MARK
    from server.embedding.bound import bounded_embed
    from tests.unit.embedder_tokens import count_embed_inputs

    counted = count_embed_inputs(monkeypatch)
    e = local_mod.LocalEmbedder(spec="local:qwen3-0.6b")
    assert (e.query_lane_tokens, e.max_input_tokens) == (96, 2048)
    batches = _count_sent(monkeypatch, "qwen3-0.6b")
    queries = _count_sent(monkeypatch, "qwen3-0.6b", "queries")
    query = _words(498)
    assert e.count_tokens(query) == 500
    await bounded_embed(e, query)
    await e._embed_search_raw(query)
    (searched,), (raw,) = _StubTextEmbedding.calls
    assert searched == raw
    assert searched.startswith(_QWEN3_QUERY + "w0 w1")
    assert searched.endswith(TRUNCATION_MARK.strip())
    assert e.count_tokens(searched) == 96
    assert (len(batches), len(queries)) == (0, 2)
    assert counted["cut"] == [{"path": "query"}] * 2


@pytest.mark.asyncio
async def test_a_long_query_of_another_caller_keeps_the_input_limit_and_the_documents_turn(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.ask`, the duplicate check and extraction embed a query no search bound waits
    on: Qwen3 cuts it to its input limit, not to the query lane, and runs it with the
    documents; one within the lane still runs beside them. A rebuild of a cached answer's
    question (`_embed_query_raw`) embeds it alike."""
    from server.core.token_counter import TRUNCATION_MARK
    from tests.unit.embedder_tokens import count_embed_inputs

    counted = count_embed_inputs(monkeypatch)
    e = local_mod.LocalEmbedder(spec="local:qwen3-0.6b")
    batches = _count_sent(monkeypatch, "qwen3-0.6b")
    queries = _count_sent(monkeypatch, "qwen3-0.6b", "queries")
    await e.embed(_words(498))
    await e._embed_query_raw(_words(498))
    await e.embed(_words(2100))
    await e.embed("where is the config")
    whole, raw, cut, short = (call for (call,) in _StubTextEmbedding.calls)
    assert whole == raw == _QWEN3_QUERY + _words(498)
    assert cut.startswith(_QWEN3_QUERY + "w0 w1") and cut.endswith(TRUNCATION_MARK.strip())
    assert 2000 < e.count_tokens(cut) <= 2048
    assert short == _QWEN3_QUERY + "where is the config"
    assert (len(batches), len(queries)) == (3, 1)
    assert counted["cut"] == [{"path": "query"}]


async def _conversation_leg(
    monkeypatch: pytest.MonkeyPatch, embedder: local_mod.LocalEmbedder, query: str
) -> object:
    """The meaning leg of `conversation.search` and of loom_search's conversations section:
    the vector it reads the turns by."""
    from types import SimpleNamespace

    from server.knowledge.app import session_search

    read_by: list[list[float]] = []

    async def vector_search(read: object) -> list[object]:
        read_by.append(read.query_vec)  # type: ignore[attr-defined]
        return []

    monkeypatch.setattr(session_search, "get_embedder", lambda: embedder)
    monkeypatch.setattr(session_search, "vector_search", vector_search)
    unset = ("scope", "thread_id", "exclude_thread", "role", "run_id", "user_id", "since", "until")
    q = SimpleNamespace(
        query=query, org="o", agent="*", mine=False, saved_only=False, **dict.fromkeys(unset)
    )
    await session_search._meaning(q, None, ["ns"], 5, None)  # type: ignore[arg-type]
    (vector,) = read_by
    return vector


async def _profile_leg(
    monkeypatch: pytest.MonkeyPatch, embedder: local_mod.LocalEmbedder, query: str
) -> object:
    """loom_search's profile section: the vector it scores the stored sections by."""
    from server.core.label_scope import LabelScope
    from server.memory.app import profile_search

    class _Vectors:
        params: dict[str, object] = {}

        async def query_all(self, sql: str, params: dict[str, object]) -> list[object]:
            self.params = params
            return []

    ch = _Vectors()
    label = LabelScope(targets=("k",))
    await profile_search._similarities(ch, "o", [], query, label, embedder=embedder)
    return ch.params["qv"]


async def _procedure_goal(
    monkeypatch: pytest.MonkeyPatch, embedder: local_mod.LocalEmbedder, query: str
) -> object:
    """`procedure.match`'s goal axis: the goal's cosine with a key vector."""
    from server.memory.app import procedure

    async def key_vectors(org: str, keys: dict[str, list[str]]) -> dict[object, list[float]]:
        return {("ns", "k"): [1.0, 0.0]}

    monkeypatch.setattr(emb, "get_embedder", lambda: embedder)
    monkeypatch.setattr(procedure, "_load_key_embeddings", key_vectors)
    return await procedure._goal_similarities("o", query, {"ns": ["k"]})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("leg", "answer"),
    [
        (_conversation_leg, [1.0, 0.0]),
        (_profile_leg, [1.0, 0.0]),
        (_procedure_goal, {("ns", "k"): 1.0}),
    ],
    ids=["conversations", "profile", "procedure goal"],
)
async def test_every_leg_of_a_search_runs_its_long_query_on_the_query_lane(
    _stub_fastembed,
    monkeypatch: pytest.MonkeyPatch,
    leg: Callable[..., Awaitable[object]],
    answer: object,
) -> None:
    """A Qwen3 document batch holds the documents' thread. A search's query of 108 words
    (123 tokens with the instruction), embedded by a leg outside the memory leg's bound,
    is cut to the query lane as the memory leg cuts it, so it runs beside the batch and
    the leg answers: the whole text would take its turn behind the batch."""
    import array
    import threading

    entered, release = threading.Event(), threading.Event()

    class _HeldDocuments(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            type(self).calls.append(list(texts))
            if not texts[0].startswith(_QWEN3_QUERY):
                entered.set()
                release.wait(timeout=30)
            return [array.array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _HeldDocuments)
    e = local_mod.LocalEmbedder(spec="local:qwen3-0.6b")
    batches = _count_sent(monkeypatch, "qwen3-0.6b")
    queries = _count_sent(monkeypatch, "qwen3-0.6b", "queries")
    document = asyncio.create_task(e.embed_many([_words(300)]))
    try:
        await asyncio.to_thread(entered.wait, 30)
        assert await asyncio.wait_for(leg(monkeypatch, e, _words(108)), 5) == answer
        assert (len(batches), len(queries)) == (1, 1)
        assert not document.done()
    finally:
        release.set()
        await document
    (sent,) = _HeldDocuments.calls[1]
    assert sent.startswith(_QWEN3_QUERY + "w0 w1") and e.count_tokens(sent) == 96


@pytest.mark.asyncio
async def test_the_legs_of_one_search_embed_its_long_query_once(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """loom_search's memory, conversations and profile sections embed its query at the same
    moment. Each cuts a long one to the query lane, so all three wait on one cache key and
    Qwen3 runs one inference."""
    from server.embedding import _cache as query_cache
    from server.embedding.bound import bounded_embed
    from server.observability import genai

    monkeypatch.setattr(settings, "embedding_cache_shared", False)
    query_cache._cache.clear()
    genai.set_identity(org="acme", namespace="ns", operation="search.query")
    e = local_mod.LocalEmbedder(spec="local:qwen3-0.6b")
    query = _words(108)
    try:
        memory, conversation, profile = await asyncio.gather(
            bounded_embed(e, query),
            _conversation_leg(monkeypatch, e, query),
            _profile_leg(monkeypatch, e, query),
        )
    finally:
        genai._identity.set(None)
        query_cache._cache.clear()
    assert memory == conversation == profile
    ((sent,),) = _StubTextEmbedding.calls
    assert e.count_tokens(sent) == 96


@pytest.mark.asyncio
async def test_the_conversation_leg_cuts_a_query_past_the_excerpt_limit_from_all_of_it(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query whose first 2048 characters fit the query lane and whose whole text does
    not: cut from those characters it would be embedded with no truncation mark, and
    Qwen3 would embed it beside the memory leg's head. The conversation leg cuts the whole
    query, as the memory leg does: the two wait on one cache key and Qwen3 runs one
    inference."""
    from server.core.token_counter import TRUNCATION_MARK
    from server.embedding import _cache as query_cache
    from server.embedding.bound import bounded_embed
    from server.knowledge.domain.conversations import EMBEDDED_EXCERPT_CHARS
    from server.observability import genai

    monkeypatch.setattr(settings, "embedding_cache_shared", False)
    query_cache._cache.clear()
    genai.set_identity(org="acme", namespace="ns", operation="search.query")
    e = local_mod.LocalEmbedder(spec="local:qwen3-0.6b")
    # 80 words, then one that crosses the excerpt limit, then 20 more
    query = f"{_words(80)} {'x' * EMBEDDED_EXCERPT_CHARS} {_words(20)}"
    assert e.count_tokens(_QWEN3_QUERY + query[:EMBEDDED_EXCERPT_CHARS]) == 96
    try:
        memory, conversation = await asyncio.gather(
            bounded_embed(e, query), _conversation_leg(monkeypatch, e, query)
        )
    finally:
        genai._identity.set(None)
        query_cache._cache.clear()
    assert memory == conversation
    ((sent,),) = _StubTextEmbedding.calls
    assert sent.startswith(_QWEN3_QUERY + "w0 w1") and e.count_tokens(sent) <= 96
    assert sent.endswith(TRUNCATION_MARK.strip())


@pytest.mark.asyncio
async def test_a_rebuild_cuts_each_query_table_as_its_writer_cuts_it(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild to Qwen3 cuts each stored query text as its writer cut it: a query node's
    to the query lane, as a search cuts its query, and a cached `code.ask` answer's
    question to the input limit, as `embed` cuts it. A node keeps only the query as typed,
    not the dates or HyDE passage a search may have embedded with it."""
    from server.insights.app import provider_rebuild_batch
    from server.insights.app.provider_rebuild_target import rebuild_target

    target = rebuild_target(("local", "local:qwen3-0.6b", 1024, "", False), None)
    e = local_mod.LocalEmbedder(spec="local:qwen3-0.6b")
    batches = _count_sent(monkeypatch, "qwen3-0.6b")
    queries = _count_sent(monkeypatch, "qwen3-0.6b", "queries")
    query = _words(498)
    await provider_rebuild_batch._embedded("query_nodes", target, [query])
    await provider_rebuild_batch._embedded("code_answers", target, [query])
    (node,), (answer,) = _StubTextEmbedding.calls
    assert e.count_tokens(node) == 96
    assert answer == _QWEN3_QUERY + query
    assert (len(batches), len(queries)) == (1, 1)


@pytest.mark.asyncio
async def test_a_query_is_cut_by_the_text_the_model_sees(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cut counts the whitespace-normalised query after the instruction, the text the
    model is sent: with a tokenizer that counts each space, a search's query of double
    spaces cut by its raw text would keep fewer words than the lane holds."""
    import re
    import types

    from server.embedding.bound import bounded_embed

    monkeypatch.setattr(
        _StubTokenizer,
        "encode",
        lambda self, text: types.SimpleNamespace(ids=re.findall(r"\S+|\s", text)),
    )
    e = local_mod.LocalEmbedder(spec="local:qwen3-0.6b")
    queries = _count_sent(monkeypatch, "qwen3-0.6b", "queries")
    await bounded_embed(e, "  ".join(f"w{i}" for i in range(200)))
    ((sent,),) = _StubTextEmbedding.calls
    # A word and its space are two tokens here, so the cut can stop one short.
    assert e.query_lane_tokens - 1 <= e.count_tokens(sent) <= e.query_lane_tokens
    assert len(queries) == 1


@pytest.mark.asyncio
async def test_a_search_query_of_a_model_with_no_query_lane_keeps_the_input_limit(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A budgeted model with no lane sends a search's 500-token query whole, with the
    documents."""
    from server.embedding.bound import bounded_embed

    assert local_mod.LocalEmbedder(spec="local:arctic-m-v2").query_lane_tokens is None
    e = _toy(monkeypatch, query_prefix="q: ", max_batch_tokens=512)
    assert e.query_lane_tokens is None
    batches = _count_sent(monkeypatch, "toy")
    query = _words(498)
    await bounded_embed(e, query)
    assert _StubTextEmbedding.calls == [["q: " + query]]
    assert len(batches) == 1


# ---- a large model's batches ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_large_models_batches_run_one_at_a_time_in_the_process(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each arctic batch of long texts holds its activations beside the loaded model, so its
    pin sets `serial_batches`: two calls, from the served embedder and a rebuild's, never
    embed side by side, and a long call's batches each take a turn of their own."""
    import array
    import threading

    entered, release = threading.Event(), threading.Event()
    guard, running = threading.Lock(), {"now": 0, "peak": 0}

    class _Held(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            with guard:
                running["now"] += 1
                running["peak"] = max(running["peak"], running["now"])
            entered.set()
            release.wait(timeout=30)
            with guard:
                running["now"] -= 1
            return [array.array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _Held)
    monkeypatch.setattr(settings, "local_embedding_batch_size", 2)
    first = local_mod.LocalEmbedder(spec="local:arctic-m-v2")
    second = local_mod.LocalEmbedder(spec="local:arctic-m-v2")
    sent = _count_sent(monkeypatch, "arctic-m-v2")
    await first._ensure_loaded()
    await second._ensure_loaded()
    one = asyncio.create_task(first.embed_many(["a", "b", "c"]))
    tasks = [one]
    try:
        await asyncio.to_thread(entered.wait, 30)
        other = asyncio.create_task(asyncio.to_thread(asyncio.run, second.embed_many(["d"])))
        tasks.append(other)
        await _until(lambda: len(sent) == 2, "the second call's batch is queued on the lane")
        assert running["now"] == 1, "the second batch waits for the first"
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert len(await one) == 3 and len(await other) == 1
    assert running["peak"] == 1
    assert len(sent) == 3, "one turn for each batch of two texts"


@pytest.mark.asyncio
async def test_a_large_models_query_answers_while_a_batch_is_held(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An arctic query, one text, runs beside a held batch, not behind it, and a search's
    answers within its bound."""
    import array
    import threading

    from server.embedding.bound import bounded_embed

    entered, release = threading.Event(), threading.Event()

    class _HeldDocuments(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            if not texts[0].startswith("query: "):
                entered.set()
                release.wait(timeout=30)
            return [array.array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _HeldDocuments)
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 2.5)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 0)
    e = local_mod.LocalEmbedder(spec="local:arctic-m-v2")
    sent = _count_sent(monkeypatch, "arctic-m-v2")
    batch = asyncio.create_task(e.embed_many([_words(300)]))
    try:
        await asyncio.to_thread(entered.wait, 30)
        assert await bounded_embed(e, "where is the config") == [1.0, 0.0]
        assert await asyncio.wait_for(e.embed(_words(300)), 5) == [1.0, 0.0]
        assert len(sent) == 1 and not batch.done()
    finally:
        release.set()
        await batch


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["bge-small", "bge-base", "minilm", "toy"])
async def test_a_small_models_batches_keep_running_side_by_side(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch, alias: str
) -> None:
    """No pin of theirs sets serial batches or a token budget: a second call's batch runs
    while the first's is held, as many at once as their callers send. A footprint alone
    (the toy's) sizes a backfill's workers and leaves the batches side by side."""
    import array
    import threading

    from server.embedding.local_models import Footprint

    if alias == "toy":
        _toy(monkeypatch, footprint=Footprint(loaded=2_000_000_000, stream=85_000_000))
    entered, release = threading.Event(), threading.Event()
    guard, running = threading.Lock(), {"now": 0, "peak": 0}

    class _Held(_StubTextEmbedding):
        def embed(self, texts, *, batch_size):
            with guard:
                running["now"] += 1
                running["peak"] = max(running["peak"], running["now"])
            entered.set()
            release.wait(timeout=30)
            with guard:
                running["now"] -= 1
            return [array.array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _Held)
    first = local_mod.LocalEmbedder(spec=f"local:{alias}")
    second = local_mod.LocalEmbedder(spec=f"local:{alias}")
    await first._ensure_loaded()
    await second._ensure_loaded()
    one = asyncio.create_task(first.embed_many(["a"]))
    other: asyncio.Task[list[list[float]]] | None = None
    try:
        await asyncio.to_thread(entered.wait, 30)
        other = asyncio.create_task(second.embed_many(["b"]))
        await _until(lambda: running["now"] == 2, "the second batch runs beside the first")
    finally:
        release.set()
        await one
        if other is not None:
            await other
    assert running["peak"] == 2


@pytest.mark.asyncio
async def test_waiters_cancelled_during_a_load_leave_one_load_for_the_next_caller(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search's bound cancels a call waiting for the session to load, and its retry is
    cancelled too; the load runs on, and the next caller waits for the same one instead of
    loading a second copy of the model beside it."""
    import threading

    from server.core.errors import EmbedTimeoutError
    from server.embedding.bound import bounded_embed

    started, release = threading.Event(), threading.Event()
    starts: list[str] = []

    class _SlowLoad(_StubTextEmbedding):
        def __init__(
            self,
            model_name: str,
            specific_model_path: str,
            cache_dir: str,
            threads: int | None = None,
        ):
            starts.append(model_name)
            started.set()
            release.wait(timeout=30)
            super().__init__(model_name, specific_model_path, cache_dir, threads)

    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _SlowLoad)
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.05)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    e = _toy(monkeypatch, max_batch_tokens=512)
    try:
        with pytest.raises(EmbedTimeoutError):
            await bounded_embed(e, "a search")
        # The load can be submitted on the last try, just before the bound gives up.
        assert await asyncio.to_thread(started.wait, 30)
        others = [asyncio.create_task(e.embed_many([f"text {i}"])) for i in range(3)]
        await asyncio.sleep(0.05)
        for other in others:
            other.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        assert all(other.cancelled() for other in others)
        last = asyncio.create_task(e.embed_many(["after"]))
        await asyncio.sleep(0.05)
        assert not last.done()
    finally:
        release.set()
    assert len(await last) == 1
    assert await e.embed("a search")
    assert starts == ["org/toy"], "one load, whichever callers were cancelled"


@pytest.mark.asyncio
async def test_a_failed_load_raises_in_its_caller_and_the_next_call_loads_again(
    _stub_fastembed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A caller cancelled while the load runs leaves its failure read too: the loop reports
    no future whose exception nobody retrieved."""
    started, release = threading.Event(), threading.Event()

    class _FailsOnce(_StubTextEmbedding):
        failures = [OSError("the model file is unreadable")]

        def __init__(
            self,
            model_name: str,
            specific_model_path: str,
            cache_dir: str,
            threads: int | None = None,
        ):
            if type(self).failures:
                started.set()
                release.wait(timeout=30)
                raise type(self).failures.pop()
            super().__init__(model_name, specific_model_path, cache_dir, threads)

    caplog.set_level(logging.ERROR, logger="asyncio")
    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _FailsOnce)
    e = _toy(monkeypatch)
    first = asyncio.create_task(e.embed_many(["a"]))
    try:
        assert await asyncio.to_thread(started.wait, 30)
        gone = asyncio.create_task(e._ensure_loaded())
        await asyncio.sleep(0)  # it awaits the load
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
    finally:
        release.set()
    with pytest.raises(OSError, match="unreadable"):
        await first
    assert len(await e.embed_many(["a"])) == 1
    assert _FailsOnce.instantiated_with == ["org/toy"]
    del first, gone  # their tracebacks hold the load, which holds every waiter's future
    assert not _never_retrieved(caplog)


def _never_retrieved(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The loop's reports of a future whose exception nobody read, once the futures left
    behind are collected."""
    gc.collect()
    said = [r.getMessage() for r in caplog.records if r.name == "asyncio"]
    return [m for m in said if "never retrieved" in m]


class _HeldQuery(_StubTextEmbedding):
    """A session whose query inference (a text after the toy's `q: ` prefix) waits for
    `release`, as a query beside a long text can outlast a search's bound, then for its
    event in `holds` where it has one, and whose queries fail while `failures` holds one."""

    entered = threading.Event()
    release = threading.Event()
    failures: list[Exception] = []
    holds: dict[str, threading.Event] = {}

    def embed(self, texts, *, batch_size):
        import array

        type(self).calls.append(list(texts))
        if texts[0].startswith("q: "):
            if type(self).failures:
                raise type(self).failures.pop()
            type(self).entered.set()
            type(self).release.wait(timeout=30)
            if (hold := type(self).holds.get(texts[0])) is not None:
                hold.wait(timeout=30)
        return [array.array("f", [1.0, 0.0]) for _ in texts]


@pytest.fixture
async def _held_query(_stub_fastembed, monkeypatch: pytest.MonkeyPatch):
    """The toy model with a query lane on `_HeldQuery`, loaded, its query lane's submits
    counted, and no query cache entry left behind; the hold is released at the end."""
    from server.embedding import _cache as query_cache
    from server.observability import genai

    monkeypatch.setattr(_HeldQuery, "entered", threading.Event())
    monkeypatch.setattr(_HeldQuery, "release", threading.Event())
    monkeypatch.setattr(_HeldQuery, "failures", [])
    monkeypatch.setattr(_HeldQuery, "holds", {})
    monkeypatch.setattr(_stub_fastembed, "TextEmbedding", _HeldQuery)
    monkeypatch.setattr(settings, "embedding_cache_shared", False)
    e = _toy(monkeypatch, query_prefix="q: ", max_batch_tokens=512, query_lane_tokens=16)
    await e.embed_many(["warm up"])  # loads the tokenizer and the session
    queries = _count_sent(monkeypatch, "toy", "queries")
    query_cache._cache.clear()
    try:
        yield e, queries
    finally:
        _HeldQuery.release.set()
        for hold in _HeldQuery.holds.values():
            hold.set()
        genai._identity.set(None)
        query_cache._cache.clear()


@pytest.fixture
def _lane_clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The query lane's clock (`local._monotonic`), moved only by the test: a caller that
    left counts until the test moves it past the bound. The event loop's timers, a
    search's bound among them, keep real time."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(local_mod, "_monotonic", clock.monotonic)
    return clock


def _as_org(org: str) -> None:
    from server.observability import genai

    genai.set_identity(org=org, namespace="ns", operation="search.query")


@pytest.mark.asyncio
async def test_a_search_retry_after_its_bound_takes_the_vector_its_cancelled_try_started(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound cancels a try whose query holds the query lane's one thread. The inference
    runs on, and the retry waits for its vector instead of queueing a second inference
    behind it, which would leave the retry the rest of the first plus a whole one."""
    from server.embedding.bound import bounded_embed

    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.5)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    _as_org("acme")
    work: dict[str, object] = {}
    search = asyncio.create_task(bounded_embed(e, "where is the config", work))
    try:
        await _until(lambda: work.get("embed_timeouts") == 1, "the first try is cancelled")
        assert _HeldQuery.entered.is_set() and not search.done()
    finally:
        _HeldQuery.release.set()
    assert await search == [1.0, 0.0]
    assert len(queries) == 1, "the retry took the vector of the inference its try started"
    assert _HeldQuery.calls == [["warm up"], ["q: where is the config"]]


@pytest.mark.asyncio
async def test_a_search_retry_joins_the_inference_its_cancelled_try_left_queued(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Searches that arrive together: another org's query holds the query lane, so the
    bound cancels a search's first try with its inference still waiting its turn. The
    retry joins that inference instead of queueing a second one behind it."""
    from server.embedding.bound import bounded_embed

    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.5)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        _as_org("acme")
        work: dict[str, object] = {}
        search = asyncio.create_task(bounded_embed(e, "where is the config", work))
        await _until(lambda: work.get("embed_timeouts") == 1, "the first try is cancelled")
        assert len(queries) == 2 and not search.done()
    finally:
        _HeldQuery.release.set()
    assert await search == await blocker == [1.0, 0.0]
    assert len(queries) == 2, "the retry joined the inference its try left queued"
    assert _HeldQuery.calls[1:] == [["q: what holds the lane"], ["q: where is the config"]]


@pytest.mark.asyncio
async def test_a_queued_inference_whose_callers_all_left_does_not_run(
    _held_query,
    _lane_clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Another org's query holds the query lane while one search fails at its last try
    (503 `EMBED_TIMEOUT`) and a request's deadline cuts another's leg. Once a bound has
    passed, neither leaves its inference for the lane to run when it is free, so a later
    search waits for no one's, and the futures the cancelled callers left read the dropped
    turn's error: the loop reports none unretrieved."""
    from server.core.errors import EmbedTimeoutError
    from server.embedding.bound import bounded_embed

    caplog.set_level(logging.ERROR, logger="asyncio")
    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.05)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        _as_org("acme")
        with pytest.raises(EmbedTimeoutError):
            await bounded_embed(e, "a search that gives up", {})
        cut = asyncio.create_task(e.embed("a leg its deadline cuts"))
        await _until(lambda: len(queries) == 3, "the second search's query is queued")
        cut.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cut
        _lane_clock.advance(0.06)  # past the bound a caller that left still counts for
    finally:
        _HeldQuery.release.set()
    assert await blocker == [1.0, 0.0]
    assert await e.embed("a later search") == [1.0, 0.0]
    assert _HeldQuery.calls[1:] == [["q: what holds the lane"], ["q: a later search"]]
    assert not e._lane_flights
    assert not _never_retrieved(caplog)


@pytest.mark.asyncio
async def test_a_search_retry_that_reaches_the_lane_after_its_inferences_turn_joins_it(
    _held_query, _lane_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry reads the shared query cache before it reaches the lane, and the lane can
    come to its cancelled try's inference meanwhile. A caller that left still counts for
    one bound, so that inference runs, and the retry joins it instead of queueing a second
    inference behind the queries sent since."""
    from server.embedding import _cache as query_cache
    from server.embedding.bound import bounded_embed

    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.5)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    query, sent = "where is the config", "q: where is the config"
    monkeypatch.setattr(_HeldQuery, "holds", {sent: threading.Event()})
    reads: list[str] = []

    async def shared_read(model: str, key: str, text: str, dim: int) -> None:
        reads.append(text)
        if reads.count(query) == 2:  # the retry's, while the lane frees and runs the first
            _lane_clock.advance(0.25)  # within the bound the first try counts for
            _HeldQuery.release.set()
            await _until(lambda: [sent] in _HeldQuery.calls, "the first try's turn comes")

    monkeypatch.setattr(query_cache, "_shared_get", shared_read)
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
    _as_org("acme")
    work: dict[str, object] = {}
    search = asyncio.create_task(bounded_embed(e, query, work))
    flights = e._lane_flights
    await _until(lambda: flights.get(("acme", sent)) is not None, "the first try is queued")
    flight = flights[("acme", sent)]
    await _until(lambda: work.get("embed_timeouts") == 1, "the first try is cancelled")
    await _until(lambda: flight.waiters == 1, "the retry joins the running inference")
    _HeldQuery.holds[sent].set()
    assert await search == await blocker == [1.0, 0.0]
    assert len(queries) == 2, "the retry joined the inference its try left"
    assert _HeldQuery.calls[1:] == [["q: what holds the lane"], [sent]]


@pytest.mark.asyncio
async def test_a_search_retry_takes_the_vector_of_its_tries_inference_that_ended_meanwhile(
    _held_query, _lane_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lane runs a cancelled try's inference to its end while the retry reads the
    shared query cache. No caller awaited that vector, so the query cache holds none, and
    the lane keeps it while the try still counts: the retry takes it instead of queueing
    a second inference behind the queries sent since. Once no caller counts, the next
    call drops it."""
    from server.embedding import _cache as query_cache
    from server.embedding.bound import bounded_embed

    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.5)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    query, sent = "where is the config", "q: where is the config"
    flights = e._lane_flights
    reads: list[str] = []

    async def shared_read(model: str, key: str, text: str, dim: int) -> None:
        reads.append(text)
        if reads.count(query) == 2:  # the retry's, while the lane runs the first to its end
            _lane_clock.advance(0.25)  # within the bound the first try counts for
            _HeldQuery.release.set()
            flight = flights[("acme", sent)]
            await _until(flight.future.done, "the first try's inference ends")

    monkeypatch.setattr(query_cache, "_shared_get", shared_read)
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
    _as_org("acme")
    work: dict[str, object] = {}
    search = asyncio.create_task(bounded_embed(e, query, work))
    assert await search == await blocker == [1.0, 0.0]
    assert work.get("embed_timeouts") == 1, "the first try was cancelled"
    assert len(queries) == 2, "the retry took the vector of the inference its try left"
    assert _HeldQuery.calls[1:] == [["q: what holds the lane"], [sent]]
    _lane_clock.advance(0.3)  # past the bound the try counted for
    _as_org("org-b")
    assert await e.embed("a later search") == [1.0, 0.0]
    assert not flights, "the kept vector is dropped once no caller counts"


@pytest.mark.asyncio
async def test_a_search_retry_takes_the_vector_its_try_was_cancelled_before_receiving(
    _held_query, _lane_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound can cancel a try after its inference ended on the lane's thread and before
    the event loop hands the try the vector. No query cache holds that vector, so the lane
    keeps it as for a caller that left before the end: the retry takes it instead of
    running the text a second time."""
    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 2.0)
    key = ("acme", "q: where is the config")
    _as_org("acme")
    first = asyncio.create_task(e.embed("where is the config"))
    assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
    flight = e._lane_flights[key]
    assert flight.waiters == 1
    ended = threading.Event()
    flight.future.add_done_callback(lambda _: ended.set())  # after the lane's own callbacks
    _HeldQuery.release.set()
    # Waited for on the loop's thread, so the loop delivers nothing before the cancel.
    assert ended.wait(timeout=30)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert e._lane_flights.get(key) is flight, "the vector the try never received is kept"
    assert await e.embed("where is the config") == [1.0, 0.0]
    assert len(queries) == 1, "the retry took the vector of the inference its try left"
    assert _HeldQuery.calls[1:] == [["q: where is the config"]]


@pytest.mark.asyncio
async def test_a_failed_inference_whose_callers_all_left_is_not_kept(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled caller's inference runs within the bound it still counts for and fails:
    nothing is kept for its retry, which sends the text again."""
    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 30.0)
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        _HeldQuery.failures.append(RuntimeError("the session failed"))
        _as_org("acme")
        gone = asyncio.create_task(e.embed("where is the config"))
        await _until(lambda: len(queries) == 2, "the query is on the lane")
        flight = e._lane_flights[("acme", "q: where is the config")]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
    finally:
        _HeldQuery.release.set()
    assert await blocker == [1.0, 0.0]
    await _until(lambda: not e._lane_flights, "the failed inference is not kept")
    assert isinstance(flight.future.exception(), RuntimeError)
    assert await e.embed("where is the config") == [1.0, 0.0]
    assert len(queries) == 3


@pytest.mark.asyncio
async def test_a_caller_that_finds_a_failed_inference_before_its_callbacks_run_sends_again(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lane future is done before its done callbacks run, so a retry can find its try's
    failed inference in the map before the callback that removes it: the retry sends the
    text again instead of raising the error that inference ended on."""
    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 30.0)
    sent = "q: where is the config"
    landing, land = threading.Event(), threading.Event()

    def hold(_: Future[list[float]]) -> None:  # the first of the future's callbacks
        landing.set()
        land.wait(timeout=30)

    class _HeldLanding(local_mod._LaneFlight):
        def __init__(self, future: Future[list[float]]) -> None:
            super().__init__(future)
            future.add_done_callback(hold)

    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        monkeypatch.setattr(local_mod, "_LaneFlight", _HeldLanding)
        _HeldQuery.failures.append(RuntimeError("the session failed"))
        _as_org("acme")
        gone = asyncio.create_task(e.embed("where is the config"))
        await _until(lambda: len(queries) == 2, "the query is queued on the lane")
        flight = e._lane_flights[("acme", sent)]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
        _HeldQuery.release.set()
        assert await asyncio.to_thread(landing.wait, 30)
        assert isinstance(flight.future.exception(), RuntimeError)
        assert e._lane_flights[("acme", sent)] is flight, "no callback has removed it yet"
        again = asyncio.create_task(e.embed("where is the config"))
        await _until(lambda: again.done() or len(queries) == 3, "the retry reaches the lane")
    finally:
        land.set()
        _HeldQuery.release.set()
    assert await again == await blocker == [1.0, 0.0]
    assert len(queries) == 3, "the retry sent the text again"
    assert e._lane_flights.get(("acme", sent)) is not flight


@pytest.mark.asyncio
async def test_a_caller_that_takes_a_kept_vector_does_not_extend_its_stay(
    _held_query, _lane_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vector kept for a cancelled caller stays one bound from when that caller left, the
    bound's last instant included. A caller of the org that takes it meanwhile does not
    restart that bound, so repeated callers cannot keep it past the query cache's own
    limits."""
    from server.embedding import _cache as query_cache

    e, queries = _held_query
    bound = 2.0
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", bound)
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        _as_org("acme")
        gone = asyncio.create_task(e.embed("where is the config"))
        await _until(lambda: len(queries) == 2, "the query is on the lane")
        flight = e._lane_flights[("acme", "q: where is the config")]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
    finally:
        _HeldQuery.release.set()
    assert await blocker == [1.0, 0.0]
    await _until(flight.future.done, "the cancelled caller's inference ends")
    assert e._lane_flights[("acme", "q: where is the config")] is flight
    assert flight.left == _lane_clock.t, "the cancelled caller left now"

    async def search_after(seconds: float) -> list[float]:
        _lane_clock.advance(seconds)
        query_cache._cache.clear()
        _as_org("acme")
        return await e.embed("where is the config")

    assert await search_after(bound / 2) == [1.0, 0.0]
    assert len(queries) == 2, "the caller took the kept vector"
    assert await search_after(bound / 2) == [1.0, 0.0]
    assert len(queries) == 2, "the vector stays until its bound's last instant"
    assert await search_after(0.001) == [1.0, 0.0]
    assert len(queries) == 3, "the kept vector left a bound after its own caller"


@pytest.mark.asyncio
async def test_a_caller_before_its_turn_joins_a_queued_inference_whose_callers_left_long_ago(
    _held_query, _lane_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another org's query holds the query lane while a caller leaves its queued inference,
    and more than a bound passes before the lane is free. That inference is still in
    flight, not a kept vector, so no query sent meanwhile drops it: the org's next caller
    of the same text joins it, and the lane runs the text once."""
    e, queries = _held_query
    bound = 2.0
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", bound)
    sent = "q: where is the config"
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        _as_org("acme")
        gone = asyncio.create_task(e.embed("where is the config"))
        await _until(lambda: len(queries) == 2, "the query is queued on the lane")
        flight = e._lane_flights[("acme", sent)]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
        _lane_clock.advance(bound + 1)
        again = asyncio.create_task(e.embed("where is the config"))
        await _until(lambda: flight.waiters == 1, "the next caller joins the queued inference")
        assert e._lane_flights[("acme", sent)] is flight
    finally:
        _HeldQuery.release.set()
    assert await again == await blocker == [1.0, 0.0]
    assert len(queries) == 2, "the next caller started no second inference"
    assert _HeldQuery.calls[1:] == [["q: what holds the lane"], [sent]]


@pytest.mark.asyncio
async def test_a_kept_vector_leaves_its_embedder_to_be_freed_at_once(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no garbage collection, an embedder whose query lane keeps a vector for a
    cancelled caller is freed, its session with it, as soon as nothing else holds it: a
    replaced embedder does not sit beside the one serving until a collection of cycles."""
    _, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 30.0)
    replaced = local_mod.LocalEmbedder(spec="local:toy")
    await replaced.embed_many(["warm up"])  # loads its own session
    _as_org("acme")
    gone = asyncio.create_task(replaced.embed("where is the config"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        flight = replaced._lane_flights[("acme", "q: where is the config")]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
    finally:
        _HeldQuery.release.set()
    lane = local_mod._inference_executor("toy", "queries")
    await asyncio.wrap_future(lane.submit(int))  # the inference and its callbacks are done
    assert replaced._lane_flights == {("acme", "q: where is the config"): flight}
    assert flight.future.result() == [1.0, 0.0], "the vector is kept"
    alive = weakref.ref(replaced)
    session = weakref.ref(replaced._embedder)
    queries.clear()  # the counted submits hold the session's inference
    gc.disable()
    try:
        del replaced, gone, flight
        assert alive() is None and session() is None
    finally:
        gc.enable()


@pytest.mark.asyncio
async def test_a_kept_vector_leaves_memory_with_no_later_call_on_the_lane(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search's caller leaves its query's inference, which runs past several bounds before
    it ends. The vector kept for that caller, with the org's query text in its key, leaves
    memory a bound or so after it lands although no other query comes: a quiet process
    does not hold it until the embedder is replaced. Fails without the sweep, with one that
    stops while the inference runs, or with one that waits several bounds."""
    e, queries = _held_query
    bound = 0.2
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", bound)
    _as_org("acme")
    gone = asyncio.create_task(e.embed("where is the config"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        flight = e._lane_flights[("acme", "q: where is the config")]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
        await asyncio.sleep(3 * bound)  # sweeps that find the inference still running
    finally:
        _HeldQuery.release.set()
    await _until(flight.future.done, "the inference the caller left ends")
    loop = asyncio.get_running_loop()
    ended = loop.time()
    assert flight.future.result() == [1.0, 0.0]
    await _until(lambda: not e._lane_flights, "the kept vector leaves memory")
    # A bound at most once the caller's bound has passed; the rest is room for a busy host.
    assert loop.time() - ended < 10 * bound
    assert len(queries) == 1, "no later call on the lane dropped it"


# A request's state in a context variable (`test_a_pending_sweep_keeps_no_state_of_the_
# request_that_left`), as `RequestWork` and the identity live in theirs.
_REQUEST_STATE: contextvars.ContextVar[object] = contextvars.ContextVar("request_state")


@pytest.mark.asyncio
async def test_a_pending_sweep_keeps_no_state_of_the_request_that_left(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that leaves without its vector starts a sweep that waits a bound, here longer
    than the test, on the event loop. Fails when that timer runs in the caller's context,
    which holds its request's state (the `RequestWork` bag and its legs, the identity) for
    as long as the sweeps run after the request has answered."""
    e, _ = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 30.0)
    _as_org("acme")

    class State:
        pass

    async def request(state: object) -> list[float]:
        _REQUEST_STATE.set(state)
        return await e.embed("where is the config")

    state = State()
    alive = weakref.ref(state)
    gone = asyncio.create_task(request(state))
    del state
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        flight = e._lane_flights[("acme", "q: where is the config")]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
    finally:
        _HeldQuery.release.set()
    await _until(flight.future.done, "the inference the caller left ends")
    await asyncio.sleep(0.05)  # the loop hands the vector to the futures the caller left
    del gone
    gc.collect()
    assert e._lane_flights[("acme", "q: where is the config")] is flight, "the sweep waits"
    assert alive() is None, "the pending sweep holds the request's context"


@pytest.mark.asyncio
async def test_a_sweep_drops_kept_vectors_at_the_search_bound_set_when_it_runs(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The search bound is a live setting. A sweep started under a short bound that runs
    once it was raised keeps a vector whose caller left within the new bound, which that
    search's retry can still take: fails when the sweep keeps the bound it started under."""
    e, _ = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.2)
    key = ("acme", "q: where is the config")
    _as_org("acme")
    gone = asyncio.create_task(e.embed("where is the config"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        flight = e._lane_flights[key]
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
        monkeypatch.setattr(settings, "memory_search_embed_bound_s", 30.0)
    finally:
        _HeldQuery.release.set()
    await _until(flight.future.done, "the inference the caller left ends")
    await asyncio.sleep(1.0)  # past the sweeps a 0.2 s bound would run
    assert e._lane_flights.get(key) is flight, "kept within the bound set now"


@pytest.mark.asyncio
async def test_two_orgs_sending_one_query_get_an_inference_each(_held_query) -> None:
    """The query lane shares an inference within an org only, as the query cache does: an
    org whose query another org has on the lane waits its own turn, so its time never says
    that someone else sent the same text."""
    e, queries = _held_query

    async def search_as(org: str) -> list[float]:
        _as_org(org)
        return await e.embed("where is the config")

    first = asyncio.create_task(search_as("org-a"))
    second: asyncio.Task[list[float]] | None = None
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        second = asyncio.create_task(search_as("org-b"))
        await _until(lambda: len(queries) == 2, "the second org's query is on the lane")
    finally:
        _HeldQuery.release.set()
    assert second is not None
    assert await first == await second == [1.0, 0.0]
    assert _HeldQuery.calls[1:] == [["q: where is the config"]] * 2


def _private_embed(e: local_mod.LocalEmbedder, text: str) -> asyncio.Task[list[float]]:
    """A task that embeds `text` as private work, in the request bound when it is made."""
    from server.core.diagnostics import private_work

    async def embed() -> list[float]:
        with private_work():
            return await e.embed(text)

    return asyncio.create_task(embed())


@pytest.mark.asyncio
async def test_the_callers_of_one_request_share_its_query_inference_under_private_work(
    _held_query,
) -> None:
    """A read of mirrored items runs its sections as private work, at once, and each embeds
    the same query. The query cache keeps nothing then (`genai.cache_org`), so the lane
    shares the inference within the request: the second section joins the first's."""
    from server.core import request_work

    e, queries = _held_query
    sent = "q: where is the config"
    _as_org("acme")
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        first = _private_embed(e, "where is the config")
        second: asyncio.Task[list[float]] | None = None
        try:
            assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
            second = _private_embed(e, "where is the config")
            flight = e._lane_flights[("request", bag.share_key, sent)]
            await _until(lambda: flight.waiters == 2, "the second section joins the first's")
        finally:
            _HeldQuery.release.set()
    assert second is not None
    assert await first == await second == [1.0, 0.0]
    assert len(queries) == 1, "the request's sections shared one inference"
    assert _HeldQuery.calls[1:] == [[sent]]
    assert not e._lane_flights


@pytest.mark.asyncio
async def test_two_requests_of_one_org_under_private_work_get_an_inference_each(
    _held_query,
) -> None:
    """Private work shares within its request only: a read of mirrored items never takes
    the inference another request of its org started, so neither's time tells of the
    other's query, and nothing it leaves on the lane is another request's to take."""
    from server.core import request_work

    e, queries = _held_query
    _as_org("acme")
    with request_work.bind(request_work.RequestWork()):
        first = _private_embed(e, "where is the config")
    second: asyncio.Task[list[float]] | None = None
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        with request_work.bind(request_work.RequestWork()):
            second = _private_embed(e, "where is the config")
        await _until(lambda: len(queries) == 2, "the second request's query is on the lane")
    finally:
        _HeldQuery.release.set()
    assert second is not None
    assert await first == await second == [1.0, 0.0]
    assert _HeldQuery.calls[1:] == [["q: where is the config"]] * 2
    assert not e._lane_flights


def test_no_request_bag_can_hold_another_bags_share_key() -> None:
    """The lane keys a request's private work by its bag's `share_key`: a copy of the bag
    (`dataclasses.replace`) gets a key of its own, and no caller can hand a bag another's,
    so two bags never share an inference or a kept vector."""
    import dataclasses

    from server.core import request_work

    bag = request_work.RequestWork()
    assert dataclasses.replace(bag).share_key is not bag.share_key
    with pytest.raises(TypeError, match="share_key"):
        request_work.RequestWork(share_key=bag.share_key)


@pytest.mark.asyncio
async def test_a_private_search_retry_after_its_bound_takes_the_vector_its_cancelled_try_started(
    _held_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search of mirrored items runs as private work: the bound cancels its try while the
    query holds the lane's one thread, and the retry, the same request's, waits for that
    inference's vector instead of queueing a second one behind it."""
    from server.core import request_work
    from server.core.diagnostics import private_work
    from server.embedding.bound import bounded_embed

    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.5)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    _as_org("acme")
    work: dict[str, object] = {}

    async def search() -> list[float]:
        with private_work():
            return await bounded_embed(e, "where is the config", work)

    with request_work.bind(request_work.RequestWork()):
        searching = asyncio.create_task(search())
    try:
        await _until(lambda: work.get("embed_timeouts") == 1, "the first try is cancelled")
        assert _HeldQuery.entered.is_set() and not searching.done()
    finally:
        _HeldQuery.release.set()
    assert await searching == [1.0, 0.0]
    assert len(queries) == 1, "the retry took the vector of the inference its try started"
    assert _HeldQuery.calls == [["warm up"], ["q: where is the config"]]


@pytest.mark.asyncio
async def test_a_retry_takes_the_vector_its_cancelled_try_left_to_a_caller_that_received_it(
    _held_query, _lane_clock: ManualClock
) -> None:
    """A search's bounded section and an unbounded one of the same request share the query
    inference. The bound cancels the bounded try while it runs, and the other section then
    receives the vector: the lane keeps it for the try's retry all the same, which would
    otherwise run the text a second time."""
    from server.core import request_work

    e, queries = _held_query
    sent = "q: where is the config"
    _as_org("acme")
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        bounded = _private_embed(e, "where is the config")
        other: asyncio.Task[list[float]] | None = None
        try:
            assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
            other = _private_embed(e, "where is the config")
            flight = e._lane_flights[("request", bag.share_key, sent)]
            await _until(lambda: flight.waiters == 2, "the other section joins the try's")
            bounded.cancel()
            with pytest.raises(asyncio.CancelledError):
                await bounded
        finally:
            _HeldQuery.release.set()
        assert other is not None
        assert await other == [1.0, 0.0]
        assert await _private_embed(e, "where is the config") == [1.0, 0.0]
    assert len(queries) == 1, "the retry took the vector the other section received"
    assert _HeldQuery.calls[1:] == [[sent]]


@pytest.mark.asyncio
async def test_a_vector_put_back_leaves_a_newer_flight_under_its_key(
    _held_query, _lane_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bounded section is cancelled after its inference ended but before the loop
    delivered the vector, and another section of the same request has meanwhile started a
    newer inference of the text. The cancelled section's put-back leaves the newer flight
    under the key: replacing it, the newer flight's turn would take the old one for its own
    and, queued past a bound, raise into the section waiting on it."""
    from server.core import request_work

    e, queries = _held_query
    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 2.0)
    sent = "q: where is the config"
    first, blocking = threading.Event(), threading.Event()
    _HeldQuery.holds.update({sent: first, "q: another org's query": blocking})
    _as_org("acme")
    bag = request_work.RequestWork()
    key = ("request", bag.share_key, sent)
    with request_work.bind(bag):
        bounded = _private_embed(e, "where is the config")
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        _HeldQuery.release.set()
        _as_org("other")
        blocker = asyncio.create_task(e.embed("another org's query"))
        await _until(lambda: len(queries) == 2, "the other org's query queues")
        _as_org("acme")
        old = e._lane_flights[key]
        ended = threading.Event()
        old.future.add_done_callback(lambda _: ended.set())
        first.set()
        # Waited on the loop's thread, so the loop delivers nothing before the next lines.
        assert ended.wait(timeout=30)
        other = _private_embed(e, "where is the config")  # runs before the cancel lands
        bounded.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bounded
        assert e._lane_flights[key] is not old, "the newer flight keeps the key"
        _lane_clock.t += 3.0
        blocking.set()
        assert await blocker == [1.0, 0.0]
        assert await other == [1.0, 0.0]


@pytest.mark.parametrize(
    "outside", ["nothing bound", "an org with no request bound", "a worker pass"]
)
@pytest.mark.asyncio
async def test_private_work_outside_a_request_shares_no_query_inference(
    _held_query, outside: str
) -> None:
    """Private work outside a request (a worker pass, a call with no request bound, even
    one with an admitted org) has no request to share within, and the query cache keeps
    nothing for it: two calls that send the same query each wait their own inference."""
    from server.core import request_work
    from server.observability import genai

    e, queries = _held_query
    genai._identity.set(None)
    bag = None
    if outside == "an org with no request bound":
        _as_org("acme")
    elif outside == "a worker pass":
        genai.set_worker_identity("toy", org="acme", namespace="ns")
        bag = request_work.RequestWork()
    with request_work.bind(bag) if bag is not None else contextlib.nullcontext():
        first = _private_embed(e, "where is the config")
        second: asyncio.Task[list[float]] | None = None
        try:
            assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
            second = _private_embed(e, "where is the config")
            await _until(lambda: len(queries) == 2, "the second call's query is on the lane")
        finally:
            _HeldQuery.release.set()
    assert second is not None
    assert await first == await second == [1.0, 0.0]
    assert _HeldQuery.calls[1:] == [["q: where is the config"]] * 2
    assert not e._lane_flights


@pytest.mark.asyncio
async def test_a_cancelled_call_with_no_org_drops_its_queued_inference(_held_query) -> None:
    """A call with no org (a worker, a rebuild) shares no inference, so nothing waits on its
    query once it is cancelled: the lane drops it before its turn."""
    from server.observability import genai

    e, queries = _held_query
    _as_org("org-b")
    blocker = asyncio.create_task(e.embed("what holds the lane"))
    try:
        assert await asyncio.to_thread(_HeldQuery.entered.wait, 30)
        genai._identity.set(None)
        cut = asyncio.create_task(e.embed("where is the config"))
        await _until(lambda: len(queries) == 2, "the query is queued on the lane")
        cut.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cut
    finally:
        _HeldQuery.release.set()
    assert await blocker == [1.0, 0.0]
    lane = local_mod._inference_executor("toy", "queries")
    await asyncio.wrap_future(lane.submit(int))  # whatever was queued before it has run
    assert _HeldQuery.calls[1:] == [["q: what holds the lane"]]
    assert not e._lane_flights


@pytest.mark.asyncio
async def test_a_failed_query_inference_raises_in_its_caller_and_the_next_call_runs_again(
    _held_query,
) -> None:
    e, queries = _held_query
    _HeldQuery.failures.append(RuntimeError("the session failed"))
    _HeldQuery.release.set()
    _as_org("acme")
    with pytest.raises(RuntimeError, match="the session failed"):
        await e.embed("where is the config")
    assert not e._lane_flights, "the failure is not kept"
    assert await e.embed("where is the config") == [1.0, 0.0]
    assert len(queries) == 2, "the failed inference is not shared with the next call"
