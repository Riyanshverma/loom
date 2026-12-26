"""LOOM_LLM_PROVIDER=none: a server that runs no server-side LLM job.

- Settings: `none` is explicit only; a model beside it refuses the load; the conflict
  resolver resolves off, and an explicit `true` refuses.
- Every LLM client factory raises LLMDisabledError (409 `LLM_DISABLED`, a configuration
  error, not retried), so a call site no gate stops fails closed.
- Every registered op the walk builds a minimal body for (`_body` with `_OVERRIDES`: at
  least 80% of the registry, and every op a configured provider's walk reaches a model
  from) runs under `none` with the factories recorded: none reaches one, and only the ops
  whose purpose is an LLM's output refuse, before any write. An op is not walked when a
  required field has no stand-in or its minimal body fails validation.
- The request paths answer without a model: memory.ask returns its evidence
  (`abstain_reason` `llm_disabled`), knowledge.synthesize abstains, code.ask serves a cache
  hit with no note and on a miss that does not abstain returns its units with a
  `degraded` note, memory.set_from_messages runs its pipeline with an extract step that
  asks no model (a deferred window on its replay too): the turns as evidence and chunks, a
  session capture's stated fix record, a request to forget and what the user said instead,
  capture-review expiry; a `record_schema` request keeps only its turns as evidence and
  runs no pipeline; and observe.crystallize marks nothing.
- An observation replay through the real capture handler raises under `none`, and returns
  with an LLM in force, whether its model or the response cache answers.
- The optional LLM legs of reads are off; their embedding and service legs stay.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import LLMDisabledError, error_class
from server.operations.registry import ALL_OPERATIONS
from tests.unit import test_code_ask_cache_v2 as _ask_cache
from tests.unit import test_memory_search_handler_gates as _gates
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_memory_search_handler_gates import _run, _svc_hit
from tests.unit.test_reads_llm_free import _body

search_env = _gates.search_env
llm_attempts = _gates.llm_attempts
code_ask_env = _ask_cache.env

_QUESTION = "how many model kits have I bought?"
_FACTORIES = ("get_llm_client", "get_llm_client_for_model", "get_llm_client_without_fallback")
_NOT_SYNTHESIZED = "llm: answer_not_synthesized (LOOM_LLM_PROVIDER=none)"


@pytest.fixture
def no_llm(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The live settings under LOOM_LLM_PROVIDER=none, with no client cached."""
    import server.llm.client as llm_client
    from server.observability import degradations
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    llm_client.reset()
    degradations.begin()
    yield settings
    llm_client.reset()


def _op(name: str) -> Any:
    return next(op for op in ALL_OPERATIONS if op.name == name)


# ---------------------------------------------------------------- settings and factories


def test_every_llm_factory_refuses_under_none(no_llm: Any, monkeypatch) -> None:
    from server.llm import client as llm_client

    # A fallback model and hosted job models are set; under none none of them runs.
    monkeypatch.setattr(no_llm, "llm_fallback_model", "gpt-6-luna")
    for build in (
        llm_client.get_llm_client,
        lambda: llm_client.get_llm_client_for_model("claude-opus-5-5"),
        lambda: llm_client.get_llm_client_without_fallback("gpt-6-luna", reasoning_effort="high"),
        # A blank job model means the deployment's, which none leaves blank too: no fake.
        lambda: llm_client.get_llm_client_without_fallback(""),
        lambda: llm_client.get_llm_client_without_fallback("  "),
    ):
        with pytest.raises(LLMDisabledError, match="LOOM_LLM_PROVIDER=none") as e:
            build()
        assert (e.value.code, e.value.status_code) == ("LLM_DISABLED", 409)
    assert error_class("LLM_DISABLED", 409) == ("configuration", False)
    # `none` is no fake: nothing reports a fake LLM or a missing key.
    assert llm_client.llm_is_fake() is False
    assert llm_client.provider_key_missing("none") is False


def test_the_conflict_resolver_is_off_under_none_and_refused_on(monkeypatch) -> None:
    from server.settings import Settings

    for var in ("LOOM_LLM_MODEL", "LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert Settings(_env_file=None, llm_provider="none").memory_conflict_resolver_enabled is False
    off = Settings(_env_file=None, llm_provider="none", memory_conflict_resolver_enabled=False)
    assert off.memory_conflict_resolver_enabled is False
    with pytest.raises(ValueError, match="LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=true needs an LLM"):
        Settings(_env_file=None, llm_provider="none", memory_conflict_resolver_enabled=True)


# ---------------------------------------------------------------- the op walk

# The ops whose purpose is an LLM's output: each refuses with LLMDisabledError before
# it writes anything.
_REFUSING = {"memory.consolidate", "knowledge.gaps.draft"}

# Minimal bodies `_body` cannot build, so the walk reaches the op's handler, and the
# opt-in fields that take an op's minimal body to a model step.
_OVERRIDES: dict[str, dict[str, Any]] = {
    # Query expansion asks a model for identifiers before the search reads a row.
    "code.search": {"expand": True},
    "memory.set_from_messages": {
        "messages": [{"role": "user", "content": "I moved to Lisbon last week"}]
    },
    "knowledge.synthesize": {"source_uris": ["https://example.com/a"]},
    "knowledge.query": {"datasets": ["d"]},
    "memory.bulk_set": {"entries": [{"memory_key": "k", "value": "v"}]},
    "memory.append_batch": {"entries": [{"memory_key": "k", "value": "v"}]},
    "memory.import": {"entries": [{"value": "v"}]},
    "knowledge.bulk_add": {"entries": [{"content": "c", "source_uri": "https://example.com/a"}]},
    # A declassification names the rows it selects and the namespaces it drops.
    "governance.declassify": {"run": "r", "drop_namespaces": ["legal"]},
    # A link check names a link; an answer's label, and its close, name the run.
    "knowledge.source.locate": {"entries": ["https://example.com/a"]},
    "assistant.feedback.submit": {"run_id": "assistant-" + "0" * 32},
    "assistant.feedback.close": {"run_id": "assistant-" + "0" * 32},
}


def _walk_body(op: Any) -> dict[str, Any] | None:
    body = _body(op.input_model)
    if body is None:
        return None
    return {**body, **_OVERRIDES.get(op.name, {})}


def _input_of(op: Any) -> Any:
    body = _walk_body(op)
    if body is None:
        return None
    try:
        return op.input_model(**body)
    except ValueError:
        return None


_WALKED = [op for op in ALL_OPERATIONS if _input_of(op) is not None]


class _Embedder:
    model_name = "fake-embed"
    dim = 8

    async def embed(self, text: str) -> list[float]:
        return [0.1] * 8

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 8 for _ in texts]


def _fake_every_module(
    monkeypatch: pytest.MonkeyPatch, ch: Any, calls: list[str], *, factories: bool = True
) -> None:
    """ClickHouse is `ch`, the embedder a constant, and, unless `factories` is false,
    each LLM client factory records its call and raises, in every server module that
    imported them."""
    import server.core.ch as ch_mod
    import server.embedding as emb_mod
    import server.llm.client as llm_client

    def recorded(name: str) -> Any:
        def factory(*a: Any, **k: Any) -> Any:
            calls.append(name)
            raise LLMDisabledError(f"{name} was called")

        return factory

    recorders = {getattr(llm_client, name): recorded(name) for name in _FACTORIES}
    fakes: dict[Any, Any] = {
        ch_mod.get_client: lambda: ch,
        emb_mod.get_embedder: lambda *a, **k: _Embedder(),
        **(recorders if factories else {}),
    }
    names = ("get_client", "get_embedder", *_FACTORIES)
    for mod in list(sys.modules.values()):
        if not getattr(mod, "__name__", "").startswith("server"):
            continue
        for attr in names:
            current = getattr(mod, attr, None)
            if current is not None and current in fakes:
                monkeypatch.setattr(mod, attr, fakes[current])


@pytest.fixture
def factory_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    _fake_every_module(monkeypatch, RecordingCH(strict=False), calls)
    return calls


async def _walk(op: Any) -> str:
    """Run the op's handler on its minimal body: "refused" for LLMDisabledError, else
    "ran". Any other failure is the empty fake data's: a handler that fails before a
    model step reaches no factory under any provider, so the walk checks the gates of the
    ops a configured provider's walk reaches one from (`_REACHES_A_MODEL`)."""
    try:
        await asyncio.wait_for(op.handler(_input_of(op)), timeout=30)
    except LLMDisabledError:
        return "refused"
    except Exception:  # noqa: BLE001 — the fake data, not the provider, failed it
        pass
    return "ran"


@pytest.mark.parametrize("op", _WALKED, ids=lambda op: op.name)
async def test_no_op_reaches_an_llm_client_under_none(
    no_llm: Any, factory_calls: list[str], op: Any
) -> None:
    # Walks the registry, so a new op is walked once the walk builds a body for it.
    outcome = await _walk(op)
    assert factory_calls == [], f"{op.name} asked for an LLM client"
    assert outcome == ("refused" if op.name in _REFUSING else "ran"), op.name


# The ops whose walk reaches an LLM client factory on a configured provider: the ones whose
# gate the walk under none checks. Any other op stops before a factory on the fake data, or
# calls no model on its minimal body, so for it the walk under none shows nothing. An op
# that stops reaching a factory, or starts, changes this set.
_REACHES_A_MODEL = {
    "code.ask",
    "code.search",
    "decision.precedents",
    "knowledge.synthesize",
    "memory.ask",
    "memory.brief",
    "memory.consolidate",
    "memory.search",
    "memory.set_from_messages",
    "search.query",
}


def test_the_walk_covers_the_ops_that_reach_a_model() -> None:
    walked = {op.name for op in _WALKED}
    assert len(walked) >= 0.8 * len(ALL_OPERATIONS)
    assert _REACHES_A_MODEL | _REFUSING <= walked


@pytest.mark.parametrize("op", _WALKED, ids=lambda op: op.name)
async def test_with_an_llm_the_walk_reaches_a_model_from_the_pinned_ops(
    factory_calls: list[str], monkeypatch: pytest.MonkeyPatch, op: Any
) -> None:
    # A positive control: on a configured provider the same walk reaches the factories
    # from the ops in `_REACHES_A_MODEL`, and from no other.
    import server.llm.client as llm_client
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "gpt-6-luna")
    llm_client.reset()
    await _walk(op)
    assert bool(factory_calls) == (op.name in _REACHES_A_MODEL), op.name


@pytest.mark.parametrize("provider", ["openai", "none"])
async def test_a_code_search_asks_the_hyde_model_only_with_an_llm(
    factory_calls: list[str], monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    # The deployment's HyDE model writes a hypothetical unit before the search reads a row,
    # so the walk's empty data reaches it with an LLM; under none the leg is off.
    import server.llm.client as llm_client
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_provider", provider)
    monkeypatch.setattr(settings, "llm_model", "gpt-6-luna" if provider == "openai" else "")
    monkeypatch.setattr(settings, "code_search_hyde_model", "gpt-6-luna")
    llm_client.reset()
    op = _op("code.search")
    await asyncio.wait_for(op.handler(op.input_model(**_body(op.input_model))), timeout=30)
    assert factory_calls == (["get_llm_client_for_model"] if provider == "openai" else [])


# ---------------------------------------------------------------- the request paths


async def test_an_ask_answers_with_its_evidence_and_says_why(
    search_env, llm_attempts, no_llm: Any, monkeypatch
) -> None:
    from server.memory.api.models_ask import MemoryAskInput
    from server.observability import degradations

    budget_reads: list[str] = []

    async def budget(*a: Any, **k: Any) -> Any:
        budget_reads.append("budget")
        return False

    monkeypatch.setattr("server.observability.budget.namespace_over_cap", budget)
    monkeypatch.setattr("server.observability.budget.namespace_budget_ratio", budget)
    search_env.hits = [_svc_hit("kit_a", sim=0.80, rank=0.8)]
    op = _op("memory.ask")
    out = await op.handler(MemoryAskInput(org="o", namespace="ns", query=_QUESTION))
    assert (out.source, out.abstain_reason, out.answer) == ("retrieval_only", "llm_disabled", "")
    assert out.memory_keys == ["kit_a"]
    assert llm_attempts == [] and budget_reads == []
    assert _NOT_SYNTHESIZED in degradations.current()
    # A caller that asked for the evidence alone is told nothing more.
    degradations.begin()
    plain = await op.handler(
        MemoryAskInput(
            org="o", namespace="ns", query=_QUESTION, allow_synthesis=False, decompose="always"
        )
    )
    assert (plain.source, plain.abstain_reason) == ("retrieval_only", "")
    assert llm_attempts == [] and _NOT_SYNTHESIZED not in degradations.current()


async def test_a_brief_returns_its_evidence_and_says_why_it_has_no_answer(
    search_env, llm_attempts, no_llm: Any
) -> None:
    from server.memory.api.models_brief import MemoryBriefInput
    from server.observability import degradations

    search_env.hits = [_svc_hit("kit_a", sim=0.80, rank=0.8)]
    out = await _op("memory.brief").handler(
        MemoryBriefInput(org="o", namespace="ns", agent="a", query=_QUESTION)
    )
    assert (out.answer, out.abstained, out.unknowns) == ("", False, [])
    assert [e.memory_key for e in out.evidence] == ["kit_a"]
    assert _NOT_SYNTHESIZED in degradations.current()
    assert llm_attempts == []


async def test_a_past_time_ask_answers_with_its_hits(no_llm: Any, monkeypatch) -> None:
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_search import _MemorySearchHit

    hit = _MemorySearchHit(
        memory_key="kit_a",
        memory_type="semantic",
        content_excerpt="bought a kit",
        distance=0.2,
        similarity=0.8,
    )

    async def search_at(search_input: Any, instants: Any) -> Any:
        return SimpleNamespace(results=[hit], coverage=None, abstain_reason="")

    async def no_clients(*a: Any, **k: Any) -> Any:
        raise AssertionError("the ask built a model client")

    monkeypatch.setattr("server.memory.app.ask.past_time.search_at", search_at)
    monkeypatch.setattr("server.memory.app.ask.handler._ask_clients", no_clients)
    out = await _op("memory.ask").handler(
        MemoryAskInput(org="o", namespace="ns", query=_QUESTION, as_of="2026-01-01T00:00:00Z")
    )
    assert (out.source, out.abstain_reason, out.memory_keys) == (
        "retrieval_only",
        "llm_disabled",
        ["kit_a"],
    )


async def test_a_synthesis_over_documents_abstains(no_llm: Any, monkeypatch) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeSynthesizeInput
    from server.knowledge.app import synthesize

    async def no_budget(*a: Any, **k: Any) -> bool:
        raise AssertionError("the budget was read")

    async def no_read(*a: Any, **k: Any) -> Any:
        raise AssertionError("the sources were read")

    monkeypatch.setattr("server.observability.budget.namespace_over_cap", no_budget)
    monkeypatch.setattr(synthesize.source_access, "prepare", no_read)
    body = KnowledgeSynthesizeInput(
        org="o", namespace="ns", task="summarize", source_uris=["https://example.com/a"]
    )
    out = await synthesize.handle_knowledge_synthesize(body)
    assert out.abstain and out.abstain_reason == "llm_disabled" and out.answer == ""


async def test_a_code_ask_returns_its_units_with_a_note(no_llm: Any, monkeypatch) -> None:
    from server.code.api.models_search import CodeAskInput
    from server.code.app import answers
    from server.code.app import ask as code_ask
    from server.observability import degradations

    seen: dict[str, Any] = {}

    async def ask(*a: Any, llm: Any, allow_synthesis: bool, **k: Any) -> Any:
        seen.update(llm=llm, allow_synthesis=allow_synthesis)
        return answers.AskResult(source="synthesized", answer="", citations=[{"path": "a.py"}])

    async def thresholds(org: str, ns: str) -> tuple[float, float, float]:
        return 0.3, 0.2, 0.6

    async def as_of(*a: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(no_llm, "code_intel_enabled", True)
    monkeypatch.setattr(answers, "ask", ask)
    monkeypatch.setattr(code_ask, "resolve_code_thresholds", thresholds)
    monkeypatch.setattr("server.code.app.common.index_as_of", as_of)
    monkeypatch.setattr(code_ask, "resolve_code_identity", lambda org, ns: ("o", "code-x"))
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: _Embedder())
    out = await code_ask.handle_code_ask(
        CodeAskInput(org="o", namespace="code-x", question="where are grants revoked")
    )
    assert seen == {"llm": None, "allow_synthesis": True}
    assert _NOT_SYNTHESIZED in degradations.current()
    assert out.answer == "" and out.citations


async def test_a_code_ask_serves_a_cached_answer_with_no_note(
    code_ask_env: dict[str, Any], monkeypatch
) -> None:
    import server.code.app.search as code_search
    import server.llm.client as llm_client
    from server.code.api.models_search import CodeAskInput
    from server.code.app import ask as code_ask
    from server.observability import degradations
    from server.settings import settings

    repo, built, units = code_ask_env["repo"], [], code_search.search

    async def search(*a: Any, **k: Any) -> Any:
        # The cache module's retrieval, with the fields the handler reads off it.
        return SimpleNamespace(
            **vars(await units(*a, **k)), retrieval_risk="low", tokens_returned=0
        )

    def client(model: str) -> Any:
        built.append(model)
        return _ask_cache._LLM()

    async def thresholds(org: str, ns: str) -> tuple[float, float, float]:
        return 0.3, 0.2, 0.6

    async def as_of(*a: Any) -> dict[str, Any]:
        return {"commit": _ask_cache.HEAD}

    async def under_cap(*a: Any, **k: Any) -> bool:
        return False

    monkeypatch.setattr(code_search, "search", search)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_ask_llm_model", _ask_cache._LLM.model)
    monkeypatch.setattr(llm_client, "get_llm_client_for_model", client)
    monkeypatch.setattr("server.observability.budget.namespace_over_cap", under_cap)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: _ask_cache._Embedder())
    monkeypatch.setattr(code_ask, "CodeRepo", lambda: repo)
    monkeypatch.setattr(code_ask, "resolve_code_thresholds", thresholds)
    monkeypatch.setattr("server.code.app.common.index_as_of", as_of)
    monkeypatch.setattr(code_ask, "schedule_code_trace", lambda **k: None)
    monkeypatch.setattr(
        code_ask, "resolve_code_identity", lambda org, ns: (_ask_cache.ORG, _ask_cache.NS)
    )
    body = CodeAskInput(org=_ask_cache.ORG, namespace=_ask_cache.NS, question="how does TTL work")

    # The model LOOM_CODE_ASK_LLM_MODEL names writes the entry before none takes effect.
    degradations.begin()
    written = await code_ask.handle_code_ask(body)
    assert (written.source, written.cache, built) == ("synthesized", "miss", ["gpt-4o"])
    assert written.answer and repo.inserts

    # Under none the key still names that model, so the read serves its answer, and no
    # note says the answer was not written.
    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    degradations.begin()
    served = await code_ask.handle_code_ask(body)
    assert (served.source, served.cache, served.answer) == ("cached", "hit", written.answer)
    assert _NOT_SYNTHESIZED not in degradations.current() and built == ["gpt-4o"]

    # With no model named, no entry matches: the units come back with the note.
    monkeypatch.setattr(settings, "code_ask_llm_model", "")
    degradations.begin()
    uncached = await code_ask.handle_code_ask(body)
    assert (uncached.source, uncached.cache, uncached.answer) == ("synthesized", "key_mismatch", "")
    assert uncached.citations and _NOT_SYNTHESIZED in degradations.current()

    # An abstention, which a model would not answer either, carries no note.
    code_ask_env["abstain"] = True
    degradations.begin()
    abstained = await code_ask.handle_code_ask(body)
    assert (abstained.source, abstained.abstain, abstained.answer) == ("abstained", True, "")
    assert _NOT_SYNTHESIZED not in degradations.current()


_TURNS = [("user", "I moved to Lisbon last week"), ("assistant", "Noted, Lisbon.")]
_CHUNK = "[user] I moved to Lisbon last week\n[assistant] Noted, Lisbon."
_NOW = datetime(2026, 9, 12, 10, 30)


def _window(turns: list[tuple[str, str]] = _TURNS, **kw: Any) -> Any:
    from server.memory.api.models_bulk import MemorySetFromMessagesInput, _Message

    return MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u1",
        session_id="s1",
        messages=[_Message(role=role, content=text) for role, text in turns],
        observation_date="2026-09-12",
        **kw,
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _evidence_rows(
    evidence_ids: list[str], *, writer: str = "", turns: list[tuple[str, str]] = _TURNS
) -> list[dict[str, Any]]:
    """The evidence rows of `turns`, as a capture under `none` writes them; `writer` is
    the request's person, none here, or on a replay the process that replays it. A turn
    takes the class its request's facts take: `extracted`, for a request declaring none."""
    return [
        {
            "evidence_id": evidence_id,
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "user_id": "u1",
            "session_id": "s1",
            "run_id": "-",
            "source_type": "message",
            "role": role,
            "actor": role,
            "content": text,
            "content_sha256": _sha(text),
            "source_resource_id": "memory.set_from_messages:s1:-",
            "observed_at": datetime(2026, 9, 12),
            "created_at": _NOW,
            "metadata": json.dumps({"index": i, "operation": "memory.set_from_messages"}),
            "tombstoned_at": None,
            "writer": writer,
            "source_class": "extracted",
        }
        for i, (evidence_id, (role, text)) in enumerate(zip(evidence_ids, turns, strict=True))
    ]


def _assert_chunks(ch: RecordingCH, evidence_ids: list[str]) -> None:
    """One verbatim chunk of `_TURNS` under no parent memory, sourced to each turn."""
    assert ch.inserted("memory_chunks") == [
        {
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "user_id": "u1",
            "session_id": "s1",
            "run_id": "-",
            "chunk_index": 0,
            "content_sha256": _sha(_CHUNK),
            "content": _CHUNK,
            "embedding": [0.1] * 8,
            "embedding_model": "fake-embed",
            "embedding_dim": 8,
            "parent_memory_key": "",
            "line_start": 1,
            "line_end": 2,
            "source_url": "memory.set_from_messages:s1",
            "created_at": _NOW,
            "tombstoned_at": None,
        }
    ]
    assert ch.inserted("memory_chunk_sources") == [
        {
            "org": "o",
            "namespace": "n",
            "agent": "a",
            "session_id": "s1",
            "chunk_index": 0,
            "content_sha256": _sha(_CHUNK),
            "memory_key": "",
            "evidence_id": evidence_id,
            "line_start": 1,
            "line_end": 2,
            "created_at": _NOW,
            "tombstoned_at": None,
        }
        for evidence_id in evidence_ids
    ]


@pytest.fixture
def capture_env(monkeypatch: pytest.MonkeyPatch, no_blacklisted_values: None) -> Any:
    """A capture over a recording ClickHouse, with no intake refusal, a pinned write time
    and every LLM client factory recorded."""
    calls: list[str] = []
    ch = RecordingCH(strict=False)
    _fake_every_module(monkeypatch, ch, calls)
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())
    for module in ("server.memory.app.evidence", "server.memory.app.chunk_projection"):
        monkeypatch.setattr(f"{module}.naive_utc_now", lambda: _NOW)
    return SimpleNamespace(ch=ch, calls=calls)


# The tables a capture that writes no memory writes: its turns, as evidence and chunks.
_TURN_TABLES = {"loom.memory_evidence", "loom.memory_chunks", "loom.memory_chunk_sources"}


def _inserted_tables(ch: RecordingCH) -> set[str]:
    return {str(s.table) for s in ch.calls if s.kind == "insert"}


async def test_a_capture_writes_its_turns_as_evidence_and_extracts_nothing(
    no_llm: Any, capture_env: Any
) -> None:
    from server.memory.app.extract.handler import handle_memory_set_from_messages
    from server.observability import degradations

    out = await handle_memory_set_from_messages(_window())
    assert len(set(out.evidence_ids)) == 2
    assert capture_env.ch.inserted("memory_evidence") == _evidence_rows(out.evidence_ids)
    _assert_chunks(capture_env.ch, out.evidence_ids)
    assert out.written == [] and out.tokens_in == 0
    # The transport adds the request's notes to the answer's `degraded`.
    assert degradations.current() == ["llm: extraction_skipped (LOOM_LLM_PROVIDER=none)"]
    assert _inserted_tables(capture_env.ch) == _TURN_TABLES
    assert capture_env.calls == []


_SESSION = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u1", "session_id": "s1"}
_REPLAYED = "[command_run] tool=Bash\ninput: pytest -q\noutput: 1 failed"


async def _replay() -> int:
    """`_extract_replay` of one replayed turn of `_SESSION`, for its org, as
    `observe_extract` runs it."""
    from server.llm import customer
    from server.memory.api.models_bulk import _Message
    from server.memory.app.observe_replay import _extract_replay

    with customer.for_org("o", namespace="n", subject="a", user_id="u1"):
        return await _extract_replay(
            _SESSION, [_Message(role="user", content=_REPLAYED)], "2026-09-12"
        )


async def test_a_replay_whose_extract_step_asked_no_model_refuses(
    no_llm: Any, capture_env: Any
) -> None:
    """The real handler's extract step skips extraction under none and defers nothing;
    `_extract_replay` reads the skip `note_extraction_skipped` records and raises, so
    `observe_extract` marks none of the session's observations done."""
    with pytest.raises(LLMDisabledError):
        await _replay()
    assert capture_env.calls == []


async def test_a_replay_whose_answer_names_no_provider_without_the_skip_note_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the replay reads an empty provider as none in force: a stand-in answer
    that names no provider, without the skip note, skipped no extraction, so the replay
    returns and `observe_extract` marks the session done."""
    from server.memory.api.models_bulk import MemorySetFromMessagesOutput
    from server.memory.app.extract import handler

    answer = AsyncMock(return_value=MemorySetFromMessagesOutput())
    monkeypatch.setattr(handler, "handle_memory_set_from_messages", answer)
    assert await _replay() == 0
    answer.assert_awaited_once()


async def test_a_replay_refuses_on_a_skip_its_notes_had_no_room_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the replay reads the skip from the degradation notes: they are capped,
    so a skip noted after eight other notes is dropped there, the replay returns 0 and
    `observe_extract` marks the session done unextracted."""
    from server.memory.api.models_bulk import MemorySetFromMessagesOutput
    from server.memory.app import pipeline
    from server.memory.app.extract import handler
    from server.observability import degradations

    async def answer(_inp: Any) -> MemorySetFromMessagesOutput:
        for i in range(8):
            degradations.partial("embedding", f"held_{i}")
        pipeline.note_extraction_skipped()
        assert not any("extraction_skipped" in n for n in degradations.current())
        return MemorySetFromMessagesOutput()

    monkeypatch.setattr(handler, "handle_memory_set_from_messages", answer)
    with pytest.raises(LLMDisabledError):
        await _replay()


@pytest.fixture
def replay_env(monkeypatch: pytest.MonkeyPatch, no_blacklisted_values: None) -> Iterator[Any]:
    """A replay over a recording ClickHouse on the unit suite's `fake` provider, with the
    real LLM client factories, keeping each answer of the real capture handler and each
    prompt the fake client is sent."""
    import server.llm.client as llm_client
    from server.llm.fake import FakeLLMClient
    from server.memory.app.extract import handler
    from server.settings import settings

    assert settings.llm_provider == "fake"
    llm_client.reset()
    ch = RecordingCH(strict=False)
    _fake_every_module(monkeypatch, ch, [], factories=False)
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())
    env = SimpleNamespace(ch=ch, answers=[], asked=[])
    handle, complete = handler.handle_memory_set_from_messages, FakeLLMClient.complete

    async def answered(body: Any) -> Any:
        env.answers.append(await handle(body))
        return env.answers[-1]

    async def asked(client: Any, system: str, user: str, *a: Any, **k: Any) -> Any:
        env.asked.append(user)
        return await complete(client, system, user, *a, **k)

    monkeypatch.setattr(handler, "handle_memory_set_from_messages", answered)
    monkeypatch.setattr(FakeLLMClient, "complete", asked)
    yield env
    llm_client.reset()


async def test_a_replay_whose_extract_step_asked_its_model_returns(replay_env: Any) -> None:
    """The positive control: with an LLM in force the real handler's extract step asks
    its model and notes no skip, so `_extract_replay` returns and `observe_extract` marks
    the session done."""
    written = await _replay()
    (out,) = replay_env.answers
    assert (out.llm_provider, out.deferred, out.llm_cache_misses) == ("fake", False, 0)
    assert replay_env.asked and written == len(out.written)


async def test_a_replay_its_response_cache_answers_returns(replay_env: Any) -> None:
    """A replay whose extract step every cached reply answers asks the provider nothing
    and notes no skip, so `_extract_replay` returns. The extractor's
    response cache is on for the `bench` class (`LOOM_LLM_POLICY_BY_TRAFFIC_CLASS`); the
    first replay fills it."""
    from server.core.traffic_context import traffic_class_var
    from server.llm import cache
    from tests.unit.model_cache_fake import settle

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = replay_env.ch.inserted(cache.table_name())
        return [r for r in rows if (r["model"], r["key"]) == (params["model"], params["key"])]

    replay_env.ch.on(cache.read_sql(), stored)
    token = traffic_class_var.set(("bench", ""))
    try:
        await _replay()
        await settle()
        filled = len(replay_env.asked)
        written = await _replay()
    finally:
        traffic_class_var.reset(token)
    first, out = replay_env.answers
    assert filled and first.llm_cache_misses == filled and first.llm_cache_hits == 0
    assert (out.llm_cache_hits, out.llm_cache_misses) == (filled, 0)
    assert len(replay_env.asked) == filled  # the cache answered every call
    assert (out.llm_provider, out.deferred) == ("fake", False)
    assert written == len(out.written)


async def test_a_record_request_never_runs_the_pipeline_whose_forget_step_would_retire_rows(
    no_llm: Any, capture_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a model, record mode writes its turns as evidence and one typed record, and
    never runs the pipeline, whose forget step retires the rows a request to forget reads
    as its target. With none it writes the same evidence and no record, asks no factory
    for a client (whose refusal would answer 409 LLM_DISABLED) and retires nothing, even
    when a turn asks to forget."""
    from server.memory.app.extract.handler import handle_memory_set_from_messages
    from server.observability import degradations

    ran = AsyncMock()
    monkeypatch.setattr("server.memory.app.pipeline.run_pipeline", ran)
    turns = [("user", "Forget that I use vim, I use emacs now."), ("assistant", "Done.")]
    out = await handle_memory_set_from_messages(
        _window(turns, record_schema={"editor": "string"}, memory_key="profile")
    )
    ran.assert_not_awaited()
    assert out.written == [] and out.forgotten == 0 and out.forgotten_keys == []
    assert len(set(out.evidence_ids)) == 2
    assert capture_env.ch.inserted("memory_evidence") == _evidence_rows(
        out.evidence_ids, turns=turns
    )
    assert degradations.current() == ["llm: extraction_skipped (LOOM_LLM_PROVIDER=none)"]
    assert _inserted_tables(capture_env.ch) == {"loom.memory_evidence"}
    assert capture_env.calls == []


def _first_version(row: dict[str, Any], *, value: str, **fields: Any) -> dict[str, Any]:
    """The first version of a memory a capture of `_window` writes, holding `value` and
    `fields`. Its id, version and write time are the row's own, checked to agree."""
    import uuid

    from server.core.hashing import sha256_value

    at = row["created_at"]
    assert row["updated_at"] == row["last_reinforced_at"] == at
    assert uuid.UUID(row["memory_id"]) and row["version"] > 0
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
        "run_id": "-",
        "memory_type": "semantic",
        "value": json.dumps(value),
        "value_json": "{}",
        "content_sha256": sha256_value(value),
        "confidence": 1.0,
        "source_trace": "pipeline:set_from_messages",
        "actor": "",
        "source_class": "extracted",
        "evidence_class": "",
        "memory_id": row["memory_id"],
        "version": row["version"],
        "status": "active",
        "created_at": at,
        "updated_at": at,
        "last_reinforced_at": at,
        "valid_at": datetime(2026, 9, 12),
        "valid_to": None,
        "expires_at": None,
        "tombstoned_at": None,
        "invalid_at": None,
        "redacted_at": None,
        "redaction_reason": "",
        "rejection_reason": "",
        "superseded_by": "",
        "duplicate_of": "",
        "conflict_with": [],
        "entities": [],
        "files": [],
        "concepts": [],
        "grounding": "",
        "evidence": "",
        "sensitivity": "",
        "temporal_anchor": None,
        "temporal_confidence": 0.0,
        "char_limit": None,
        "pinned": 0,
        "pinned_by": "",
        "requires_review": 0,
        "evidence_count": 1,
        "reinforcement_count": 1,
        "recall_count": 0,
        "last_recalled_at": None,
        "mentioned_at": None,
        "source_resource_id": "",
        "verified_by": "",
        "verified_at": None,
        "verified_sha256": "",
        "verified_via": "",
        "confirmed_at": None,
        "cross_promoted_from_memory_id": None,
        "cross_promoted_from_namespace": "",
        "lock_mode": "",
        "lock_reason": "",
        "lock_until": None,
        "locked_by": "",
        "locked_at": None,
        "on_expire": "",
        "expire_reason": "",
        # Only a tool observation asks for a later confidence reduction.
        "capture_demote_days": None,
        "capture_origin": "",
        "capture_sha256": "",
        "client_op_id": "",
        "label_set_id": 0,
        "derived_from_run": "",
        "input_namespaces": [],
        "reach_removed": [],
        **fields,
    }


# A coding plugin's SessionEnd window: its `source:` tag, the definitions its change is
# in, and, among its session's tool calls, a test run that passed after the change.
_TEST_RUN = "pytest tests/test_parse.py -q"
_STATED = (
    "Fixed in `parse_header` and `Parser` in http/parse.py. Tests passed after the change: "
    f"`{_TEST_RUN}`."
)


def _session_window() -> Any:
    from server.memory.api.models_bulk import _ChangedFile

    changed = _ChangedFile(
        path="http/parse.py",
        modified_at="2026-09-12T10:20:05+00:00",
        definitions=["parse_header", "Parser"],
    )
    return _window(
        [("user", "An empty header crashes the parser."), ("assistant", "Fixed; tests pass.")],
        extra_tags=["source:claude-code", "repo:r1"],
        changed_files=[changed],
    )


@pytest.fixture
def passing_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session's tool calls: one test run that passed after the changed file's write."""
    from server.memory.app import fix_records

    asked = json.dumps({"command": _TEST_RUN, "description": "Run the tests"})
    shown = json.dumps({"stdout": "..\n2 passed in 0.03s", "stderr": "", "interrupted": False})
    step = {
        "kind": "command_run",
        "tool_name": "Bash",
        "narrative": f"[command_run] tool=Bash\ninput: {asked}\noutput: {shown}",
        "file_paths": [],
        "at": datetime(2026, 9, 12, 10, 20, 6),
    }

    async def steps(state: Any) -> list[dict[str, Any]]:
        return [step]

    monkeypatch.setattr(fix_records, "session_steps", steps)


async def test_a_session_capture_writes_the_fix_record_it_writes_with_model_calls_off(
    no_llm: Any, capture_env: Any, passing_run: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under none a session capture runs as with LOOM_MEMORY_EXTRACT_SESSION_CAPTURES=false:
    # the fix record is stated from the definitions its client named, and written.
    import server.llm.client as llm_client
    from server.memory.app.extract.handler import handle_memory_set_from_messages

    out = await handle_memory_set_from_messages(_session_window())
    (row,) = capture_env.ch.inserted("memory")
    assert [w.memory_key for w in out.written] == [row["memory_key"]]
    assert row["memory_key"].startswith("fix_record_parse_header_parser_")
    assert row == _first_version(
        row,
        memory_key=row["memory_key"],
        value=_STATED,
        tags=[
            "fix-record",
            "code",
            "session-change",
            "source:claude-code",
            "repo:r1",
            "source_role:unattributed",
        ],
        entities=["parse_header", "parser", "http/parse.py"],
        files=["http/parse.py"],
    )
    assert out.tokens_in == 0 and capture_env.calls == []
    # The same window on a deployment with an LLM and its session captures' model calls
    # off stores the same row.
    monkeypatch.setattr(no_llm, "llm_provider", "openai")
    monkeypatch.setattr(no_llm, "llm_model", "gpt-6-luna")
    monkeypatch.setattr(no_llm, "memory_extract_session_captures", False)
    llm_client.reset()
    await handle_memory_set_from_messages(_session_window())
    _, reference = capture_env.ch.inserted("memory")
    volatile = ("memory_id", "version", "created_at", "updated_at", "last_reinforced_at")
    assert {k: v for k, v in row.items() if k not in volatile} == {
        k: v for k, v in reference.items() if k not in volatile
    }


async def test_a_deferred_window_is_queued_and_its_replay_writes_the_evidence(
    no_llm: Any, capture_env: Any
) -> None:
    # The queue keeps taking windows under none (extraction_queue is no LLM worker),
    # and a replay runs the same LLM-free legs as an inline capture.
    from server.memory.app import extraction_queue as queue
    from server.memory.app.extract.handler import handle_memory_set_from_messages

    out = await handle_memory_set_from_messages(_window(defer=True))
    assert out.deferred is True and out.queue_id
    (queued,) = capture_env.ch.inserted(queue.TABLE)
    assert json.loads(queued["payload"])["messages"][0]["content"] == "I moved to Lisbon last week"
    assert capture_env.ch.inserted("memory_evidence") == []  # nothing before the replay

    written = await queue.replay_row(queued)
    assert written == 0
    evidence = capture_env.ch.inserted("memory_evidence")
    evidence_ids = [str(r["evidence_id"]) for r in evidence]
    assert len(set(evidence_ids)) == 2
    assert evidence == _evidence_rows(evidence_ids, writer="process:extraction-worker")
    _assert_chunks(capture_env.ch, evidence_ids)
    assert capture_env.calls == []


@pytest.fixture
def stored_rows(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The namespace's nearest rows, `rows`, for every read of them (`asked` holds each
    read's texts), and `memory.delete` recorded in `deleted`."""
    env = SimpleNamespace(rows=[], asked=[], deleted=[])

    async def delete(body: Any, **kw: Any) -> Any:
        env.deleted.append(body)
        return SimpleNamespace(tombstoned=True)

    async def nearest(identity: Any, msgs: Any, **kw: Any) -> list[dict[str, str]]:
        env.asked.append([m["content"] for m in msgs])
        return list(env.rows)

    monkeypatch.setattr("server.memory.app.handlers.handle_memory_delete", delete)
    monkeypatch.setattr("server.memory.app.handlers._fetch_relevant_existing_memories", nearest)
    return env


def _deleted(env: Any) -> list[tuple[str, ...]]:
    return [
        (d.org, d.namespace, d.agent, d.user_id, d.session_id, d.memory_key) for d in env.deleted
    ]


# A window whose user turn asks to forget the stored `user_journal`, and the audit subject
# of that removal: the delete as it was sent, and the op that asked.
_FORGET_TURNS = [("user", "Please forget that I keep a journal."), ("assistant", "Done.")]
_FORGOTTEN = {
    "org": "o",
    "namespace": "n",
    "agent": "*",
    "user_id": "u1",
    "session_id": "-",
    "run_id": "-",
    "memory_key": "user_journal",
    "via": "memory.set_from_messages",
}


def _forget_audit(ch: RecordingCH) -> tuple[str, dict[str, Any]]:
    """The actor and the subject of the one audit row written, a `memory.delete` in `o/n`."""
    (audited,) = ch.inserted("audit_log")
    assert [audited[c] for c in ("event_type", "org", "namespace")] == ["memory.delete", "o", "n"]
    return audited["actor"], json.loads(audited["subject"])


async def test_a_request_to_forget_retires_its_target_under_none(
    no_llm: Any, capture_env: Any, stored_rows: Any
) -> None:
    # The forget pass reads the user's own turn, not an extractor's output: under none it
    # retires the row the request names, as on any capture, and the answer says so.
    from server.memory.app.extract.handler import handle_memory_set_from_messages

    stored_rows.rows = [
        {"memory_key": "user_journal", "value": "User keeps a journal", "scope": ""},
        {"memory_key": "user_city", "value": "User lives in Lisbon", "scope": ""},
    ]
    out = await handle_memory_set_from_messages(_window(_FORGET_TURNS))
    # The window's nearest rows, then the request's own clause.
    asked = [["Please forget that I keep a journal.", "Done."], ["I keep a journal"]]
    assert stored_rows.asked == asked and out.pipeline_errors == []
    assert (out.forget_requests, out.forgotten, out.forgotten_keys) == (1, 1, ["user_journal"])
    assert _deleted(stored_rows) == [("o", "n", "*", "u1", "-", "user_journal")]
    # The removal's audit row is the one write beside the turns: the tombstone stores the
    # removed version's writer, so this row is what names who asked and the key.
    assert out.written == [] and _inserted_tables(capture_env.ch) == _TURN_TABLES | {
        "loom.audit_log"
    }
    # No principal stands behind this direct call, made outside a request: the row names
    # Loom's own process, as the store names such a write.
    assert _forget_audit(capture_env.ch) == ("process:loom", _FORGOTTEN)
    assert capture_env.calls == []


@pytest.mark.parametrize(
    ("enqueuer", "actor"),
    [("human:alice", "alice"), ("", "process:extraction-worker")],
    ids=["enqueuer", "no-enqueuer"],
)
async def test_a_queued_request_to_forget_is_audited_when_its_window_is_replayed(
    no_llm: Any, capture_env: Any, stored_rows: Any, enqueuer: str, actor: str
) -> None:
    # The replay has no token. Its row names the enqueuer by the bare subject the transport
    # names on that principal's own `memory.delete` call, or the queue's worker for a
    # window queued for no one, and says the queue wrote it: its time is the replay's.
    from server.memory.app import extraction_queue as queue
    from server.memory.app.extract.handler import handle_memory_set_from_messages
    from server.memory.domain.provenance import pipeline_actor

    stored_rows.rows = [
        {"memory_key": "user_journal", "value": "User keeps a journal", "scope": ""}
    ]
    with pipeline_actor(enqueuer):  # whom the server stamps the queued window with
        out = await handle_memory_set_from_messages(_window(_FORGET_TURNS, defer=True))
    assert out.deferred is True
    (queued,) = capture_env.ch.inserted(queue.TABLE)
    assert queue.enqueued_actor(queued) == enqueuer
    assert stored_rows.deleted == [] and capture_env.ch.inserted("audit_log") == []
    await queue.replay_row(queued)
    assert _deleted(stored_rows) == [("o", "n", "*", "u1", "-", "user_journal")]
    assert _forget_audit(capture_env.ch) == (actor, {**_FORGOTTEN, "queued": True})


async def test_a_request_to_forget_in_a_workers_own_replay_is_audited_as_loom(
    replay_env: Any, stored_rows: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request to forget that a worker's own replay of a session lands is
    audited under a single-user server's user: the replay runs outside any request and
    replays no window the user queued, so the row names Loom's own process, as on a
    server with sign-in."""
    from server.auth import single_user
    from server.llm import customer
    from server.memory.api.models_bulk import _Message
    from server.memory.app.observe_replay import _extract_replay
    from server.memory.domain.provenance import pipeline_actor

    monkeypatch.setattr(single_user, "single_user_subject", lambda: "you")
    stored_rows.rows = [
        {"memory_key": "user_journal", "value": "User keeps a journal", "scope": ""}
    ]
    said = _Message(role="user", content=_FORGET_TURNS[0][1])
    # As `observe_extract._distill_session` runs it: no stage, the turns' person as owner.
    with (
        customer.for_org("o", namespace="n", subject="a", user_id="u1"),
        pipeline_actor("", session_owner="human:u1"),
    ):
        await _extract_replay(_SESSION, [said], "2026-09-12")
    assert _deleted(stored_rows) == [("o", "n", "*", "u1", "-", "user_journal")]
    deletes = [r for r in replay_env.ch.inserted("audit_log") if r["event_type"] == "memory.delete"]
    assert [(r["actor"], json.loads(r["subject"])) for r in deletes] == [
        ("process:loom", _FORGOTTEN)
    ]


async def test_a_request_to_forget_keeps_what_the_user_said_instead_under_none(
    no_llm: Any, capture_env: Any, stored_rows: Any
) -> None:
    # The replacement is read from the user's sentence, not an extractor's output: the old
    # value is retired and the new one is stored, never neither.
    from server.memory.app.extract.handler import handle_memory_set_from_messages

    stored_rows.rows = [{"memory_key": "user_editor", "value": "User uses vim", "scope": ""}]
    out = await handle_memory_set_from_messages(
        _window([("user", "Forget that I use vim, I use emacs now."), ("assistant", "Noted.")])
    )
    assert _deleted(stored_rows) == [("o", "n", "*", "u1", "-", "user_editor")]
    assert (out.forgotten_keys, [w.memory_key for w in out.written]) == (
        ["user_editor"],
        ["user_said_0_emac_now"],
    )
    (row,) = capture_env.ch.inserted("memory")
    said = 'User said: "I use emacs now."'
    assert row == _first_version(
        row, memory_key="user_said_0_emac_now", value=said, tags=["correction", "source_role:user"]
    )
    assert capture_env.calls == []


async def test_the_capture_review_expiry_runs_under_none(
    no_llm: Any, capture_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The writer's waiting captures still expire on the request's schedule; none adds one.
    from server.memory.app import capture_review
    from server.memory.app.extract.handler import handle_memory_set_from_messages

    expired: list[tuple[Any, ...]] = []

    async def expire(org: str, namespace: str, before: Any, *, n_new: int) -> None:
        expired.append((org, namespace, before, n_new))

    monkeypatch.setattr(capture_review, "own", AsyncMock(return_value=True))
    monkeypatch.setattr(capture_review, "expire", expire)
    before = datetime(2026, 9, 1, tzinfo=UTC)
    out = await handle_memory_set_from_messages(
        _window(proposed=True, expire_offered_before=before)
    )
    assert expired == [("o", "n", before, 0)]
    assert (out.ignored_args, out.proposed, out.written) == ([], [], [])


async def test_crystallize_marks_nothing_and_says_why(no_llm: Any, capture_env: Any) -> None:
    from server.memory.api.models_observe import ObserveCrystallizeInput
    from server.observability import degradations

    out = await _op("observe.crystallize").handler(
        ObserveCrystallizeInput(org="o", namespace="n", agent="a", session_id="s1")
    )
    assert out.enqueued == 0
    assert "llm: crystallize_skipped (LOOM_LLM_PROVIDER=none)" in degradations.current()
    assert capture_env.ch.calls == []  # not even read


@pytest.mark.parametrize("name", sorted(_REFUSING))
async def test_an_op_whose_output_a_model_writes_refuses_before_any_statement(
    no_llm: Any, capture_env: Any, name: str
) -> None:
    op = _op(name)
    with pytest.raises(LLMDisabledError, match="LOOM_LLM_PROVIDER=none"):
        await op.handler(_input_of(op))
    assert capture_env.ch.calls == [] and capture_env.calls == []


async def test_a_definition_draft_refuses_before_its_claim(no_llm: Any, capture_env: Any) -> None:
    from server.memory.app import definition_drafts

    async def still_valid() -> bool:
        raise AssertionError("the draft read its evidence")

    with pytest.raises(LLMDisabledError):
        await definition_drafts.draft(
            "o",
            "n",
            kind="knowledge_gap",
            resource_id="g1",
            evidence={"queries": ["q"]},
            rests_on={"gap_id": "g1"},
            supporters=3,
            still_valid=still_valid,
        )
    assert capture_env.ch.calls == []


async def test_a_compaction_compacts_nothing(no_llm: Any, capture_env: Any) -> None:
    from server.knowledge.api.models_conversations import ConversationCompactInput
    from server.knowledge.app.conversations import handle_conversation_compact

    out = await handle_conversation_compact(
        ConversationCompactInput(org="o", namespace="n", agent="a", thread_id="t")
    )
    assert (out.compacted, out.messages_summarized, out.reason) == (False, 0, "llm-disabled")
    assert capture_env.ch.calls == []


async def test_a_bulk_write_keeps_its_rows_uncontextualized(no_llm: Any) -> None:
    from server.memory.app import bulk_rows
    from server.observability import degradations

    pending = [(0, "k", "the text", "the excerpt")]
    out = await bulk_rows._bulk_contextualize(
        SimpleNamespace(contextualize=True), pending, SimpleNamespace(), {}
    )
    assert out is pending
    assert "llm: contextualize_skipped (LOOM_LLM_PROVIDER=none)" in degradations.current()


@pytest.mark.parametrize(
    "setting, value",
    [("memory_bulk_contextualize_allowed", False), ("memory_bulk_contextualize_max_entries", 0)],
)
async def test_a_bulk_write_the_settings_keep_uncontextualized_names_no_llm(
    no_llm: Any, monkeypatch, setting: str, value: Any
) -> None:
    """Contexts off, or a batch over the cap, skip as they do with an LLM: the note would
    blame `none` for a skip the settings decided."""
    from server.memory.app import bulk_rows
    from server.observability import degradations

    monkeypatch.setattr(no_llm, setting, value)
    pending = [(0, "k", "the text", "the excerpt")]
    out = await bulk_rows._bulk_contextualize(
        SimpleNamespace(contextualize=True), pending, SimpleNamespace(), {}
    )
    assert out is pending
    assert not any(n.startswith("llm: contextualize_skipped") for n in degradations.current())


async def test_the_paths_that_pick_a_model_pick_none(no_llm: Any) -> None:
    from server.code.app import draft_doc, pr_decisions_state
    from server.memory.app import curator_gates, session_brief
    from server.memory.app.decision_extract import no_model_error

    assert draft_doc._model() is None
    assert session_brief._use_llm(SimpleNamespace(use_llm=True))[0] is False
    # Decision reads from documents and pull requests, and the curator, wait for a model.
    assert "LOOM_LLM_PROVIDER=none" in no_model_error()
    assert pr_decisions_state.model_ok() is False
    assert await curator_gates.provider("o", "n") is False


async def test_a_session_capture_counts_no_user_correction_and_owes_no_suggestion(
    no_llm: Any, capture_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both are a model's reading of the capture: under none neither is asked for, and the
    # suggestion gate answers without building the client it would refuse.
    from server.memory.app import link_suggestions, user_corrections

    async def counting(org: str, namespace: str) -> bool:
        return True

    monkeypatch.setattr(user_corrections, "counting", counting)
    monkeypatch.setattr(user_corrections, "every_live_replica_at", lambda migration: True)
    assert await user_corrections.counts_now("o", "n") is False
    assert link_suggestions.model_missing() == "LOOM_LLM_PROVIDER=none"
    assert capture_env.calls == []
    monkeypatch.setattr(no_llm, "llm_provider", "openai")
    assert await user_corrections.counts_now("o", "n") is True


async def test_a_link_recheck_grants_no_judgement(no_llm: Any, monkeypatch) -> None:
    # The recheck's other steps run; a changed link stays due for a judge.
    from contextlib import asynccontextmanager

    from server.memory.app import code_link_recheck as recheck

    granted: list[int] = []

    async def namespaces() -> list[tuple[str, str]]:
        return [("o", "code-x"), ("o", "code-y")]

    async def owned(repositories: Any) -> Any:
        return repositories

    async def refused() -> set[str]:
        return set()

    async def no_gap(*a: Any) -> bool:
        return False

    async def recheck_one(org: str, cns: str, budget: Any, result: Any) -> None:
        granted.append(budget.judgements)

    @asynccontextmanager
    async def lease(name: str) -> Any:
        yield

    monkeypatch.setattr("server.code.domain.index.repos.registry_unread", lambda: False)
    monkeypatch.setattr(recheck.store, "code_namespaces", namespaces)
    monkeypatch.setattr(recheck, "repo_for_namespace", lambda org, cns: object())
    monkeypatch.setattr(recheck.shards, "owned_namespaces", owned)
    monkeypatch.setattr(recheck.org_registry, "work_refused", refused)
    monkeypatch.setattr(recheck.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(recheck, "_no_mirror", no_gap)
    monkeypatch.setattr(recheck.link_pass.repository_locks, "lease", lease)
    monkeypatch.setattr(recheck, "_recheck_repository", recheck_one)
    monkeypatch.setattr(no_llm, "memory_code_links_revise_per_pass", 10)
    await recheck.recheck_all(recheck.link_pass.PassResult())
    assert granted == [0, 0]
    monkeypatch.setattr(no_llm, "llm_provider", "openai")
    granted.clear()
    await recheck.recheck_all(recheck.link_pass.PassResult())
    assert granted == [5, 10]  # what the first leaves goes to the next


# ---------------------------------------------------------------- the read legs


@pytest.mark.parametrize(
    "posture",
    [{}, {"recipe": "quality"}, {"recipe": "graph"}, {"retrieval_budget": "deep"}],
    ids=["default", "quality", "graph", "deep"],
)
@pytest.mark.parametrize(
    "query",
    [
        "what is my favorite color",
        _QUESTION,
        "how many days passed between the day I got my binoculars and the day I "
        "noticed the goldfinches?",
    ],
)
async def test_any_memory_search_makes_no_llm_call(
    search_env, llm_attempts, no_llm: Any, query: str, posture: dict[str, Any]
) -> None:
    out = await _run(search_env, query=query, observation_date="2023-07-15", **posture)
    assert llm_attempts == []
    assert "hyde=off" in out.retrieval_plan and out.retrieval_cost_estimate["llm_calls"] == 0
    assert out.results


async def test_a_search_keeps_its_service_reranker_and_set_expansion(
    search_env, llm_attempts, no_llm: Any, monkeypatch
) -> None:
    # Only the LLM legs are off: a Cohere reranker is no LLM, and the set-question
    # phrases are embeddings.
    import server.memory.app.rerank as rerank_mod
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.plan import _collect_set_expansion

    reranked: list[str] = []
    real_rerank = rerank_mod.rerank

    async def namespace_rerank(org: str, ns: str) -> tuple[str, str]:
        return ("builtin:cohere", "")

    async def recording_rerank(*, endpoint: str, **kw: Any) -> Any:
        reranked.append(endpoint)
        return await real_rerank(endpoint=endpoint, **kw)

    monkeypatch.setattr(rerank_mod, "get_namespace_rerank_config", namespace_rerank)
    monkeypatch.setattr(rerank_mod, "rerank", recording_rerank)
    await _run(search_env)
    await _run(search_env, rerank="builtin:openai")
    assert reranked == ["builtin:cohere"] and llm_attempts == []
    question = "how many siblings and children do I have?"
    work: dict[str, Any] = {}
    plain = MemorySearchInput(org="o", namespace="ns", agent="a", query=question)
    assert _collect_set_expansion(plain, work) == [
        "has a sister",
        "has a brother",
        "has a son",
        "has a daughter",
    ]


def test_the_other_planes_drop_their_llm_legs(no_llm: Any, monkeypatch) -> None:
    from server.code.app.search import rerank as code_rerank
    from server.code.app.search_legs import llm_legs_off
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import _rerank_endpoint

    assert llm_legs_off("auto") is True
    monkeypatch.setattr(
        "server.code.domain.index.question_kind.kind_allowed", lambda kind, kinds: True
    )
    work = {"question_kind": "other"}
    monkeypatch.setattr(no_llm, "code_search_rerank_default", "builtin:cohere")
    assert code_rerank._default_rerank(dict(work))[0] == "builtin:cohere"
    monkeypatch.setattr(no_llm, "code_search_rerank_default", "builtin:openai")
    assert code_rerank._default_rerank(dict(work)) == ("", 0, 0)
    monkeypatch.setattr(no_llm, "code_search_pick_model", "gpt-6-luna")
    assert code_rerank._pick_client(issue=True) is None
    search = KnowledgeSearchInput(org="o", namespace="ns", query="q", rerank="builtin:openai")
    assert _rerank_endpoint(search) == ""
    assert _rerank_endpoint(search.model_copy(update={"rerank": "builtin:cohere"})) != ""


async def test_the_retrieval_judge_queues_no_search(no_llm: Any, monkeypatch) -> None:
    # A running loop gives the judge a queue, so only the gate keeps a sampled search with
    # hits out of it.
    from server.observability import retrieval_judge

    monkeypatch.setattr(retrieval_judge, "enabled", lambda: True)
    monkeypatch.setattr(retrieval_judge, "_sampled", lambda trace_id: True)
    monkeypatch.setattr(retrieval_judge, "_dropped_shutdown", 0)
    retrieval_judge._q.reset()
    hits = [{"content": "uses emacs", "namespace": "ns"}]
    try:
        queued = retrieval_judge.submit(
            trace_id="0" * 32, query="q", hits=hits, org="o", namespace="ns"
        )
        assert queued is False and retrieval_judge._q.queue is None
    finally:
        await retrieval_judge.stop()


@pytest.mark.parametrize(
    "hits", [[{"content": "uses emacs", "namespace": "ns"}], []], ids=["hits", "no_hits"]
)
async def test_a_judge_queue_filled_before_none_drains_with_no_client(
    hits: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A search is queued for judging on a configured provider, and none takes effect
    # before the queue's worker takes it: the item is dropped with no client built and no
    # score posted, and /v1/health counts it as dropped under none, not as judged. A
    # search with no hits is dropped too, not scored 0 as the judge scores one otherwise.
    import server.llm.client as llm_client
    from server.observability import langfuse_scores, retrieval_judge
    from server.settings import settings

    built: list[str] = []
    real_default, real_for_model = llm_client.get_llm_client, llm_client.get_llm_client_for_model

    def default() -> Any:
        built.append("")
        return real_default()

    def for_model(model: str) -> Any:
        built.append(model)
        return real_for_model(model)

    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(llm_client, "get_llm_client", default)
    monkeypatch.setattr(llm_client, "get_llm_client_for_model", for_model)
    monkeypatch.setattr(langfuse_scores, "post_score", lambda **kw: posted.append(kw))
    monkeypatch.setattr(retrieval_judge, "enabled", lambda: True)
    monkeypatch.setattr(retrieval_judge, "_sampled", lambda trace_id: True)
    monkeypatch.setattr(settings, "retrieval_judge_model", "")
    monkeypatch.setattr(retrieval_judge, "_judged", 0)
    monkeypatch.setattr(retrieval_judge, "_dropped_llm_disabled", 0)
    retrieval_judge._q.reset()
    assert retrieval_judge.submit(trace_id="0" * 32, query="q", hits=hits, org="o", namespace="ns")
    queue = retrieval_judge._q.queue
    assert queue is not None and queue.qsize() == 1
    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    llm_client.reset()
    caplog.set_level("DEBUG")
    try:
        await asyncio.wait_for(queue.join(), timeout=5)
    finally:
        await retrieval_judge.stop()
        llm_client.reset()
    assert built == [] and posted == []
    assert [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == []
    counts = retrieval_judge.status()
    assert (counts["judged"], counts["dropped_llm_disabled"]) == (0, 1)


async def test_every_plane_keeps_the_local_reranker(
    search_env,
    llm_attempts,
    no_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
    fastembed_installed: Any,
) -> None:
    # builtin:local is a cross-encoder in this process, not an LLM: none keeps it as a
    # memory search's reranker, named by the request or the namespace, as code.search's
    # default and as a knowledge.search request's reranker.
    import server.memory.app.rerank as rerank_mod
    from server.code.app.search import rerank as code_rerank
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import _rerank_endpoint

    scored: list[str] = []

    async def local(alias: str, query: str, candidates: list[Any], **kw: Any) -> Any:
        scored.append(alias)
        return rerank_mod.RerankOutcome(candidates, "applied")

    async def namespace_rerank(org: str, ns: str) -> tuple[str, str]:
        return ("builtin:local", "")

    fastembed_installed(True)
    monkeypatch.setattr(rerank_mod, "_rerank_with_builtin_local", local)
    await _run(search_env, rerank="builtin:local")
    assert len(scored) == 1
    monkeypatch.setattr(rerank_mod, "get_namespace_rerank_config", namespace_rerank)
    await _run(search_env)
    assert len(scored) == 2 and llm_attempts == []
    monkeypatch.setattr(
        "server.code.domain.index.question_kind.kind_allowed", lambda kind, kinds: True
    )
    monkeypatch.setattr(no_llm, "code_search_rerank_default", "builtin:local")
    assert code_rerank._default_rerank({"question_kind": "other"})[0] == "builtin:local"
    search = KnowledgeSearchInput(org="o", namespace="ns", query="q", rerank="builtin:local")
    assert _rerank_endpoint(search) == "builtin:local"


async def test_the_tracker_and_bisect_model_steps_keep_their_deterministic_answer(
    no_llm: Any, monkeypatch
) -> None:
    from server.code.app import bisect_fusion
    from server.tracker.app import dup_judge, dupcheck, dupcheck_answer
    from server.tracker.domain.bisect import Candidate

    async def judge(*a: Any, **k: Any) -> Any:
        raise AssertionError("an LLM call")

    async def no_text(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(dup_judge, "judge", judge)
    monkeypatch.setattr(dupcheck_answer.settings, "tracker_dupcheck_judge_enabled", True)
    pool = [Candidate(pr_number=1, title="t", author="a", merged_at="", minor_version="")]
    related = SimpleNamespace(items=[{"number": 1, "kind": "issue"}], verdict="related")
    draft = SimpleNamespace(org="o", namespace="ns", title="t", body="b", top_k=5)
    run = {"q": SimpleNamespace(text="t"), "unserved": []}
    src = SimpleNamespace(embed_items_by_number=no_text)
    assert await dupcheck._rerank_call(SimpleNamespace(title="t", body="b"), [{"k": 1}]) is None
    assert await dupcheck_answer.judge_uncertain(src, draft, run, related, object()) is related
    ranked, info = await bisect_fusion.rerank_stage(pool, text="crash", force=True, carried=())
    assert ranked is pool and info == {}
