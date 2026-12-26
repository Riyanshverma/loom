"""A world for judging model calls by the namespaces whose text they carry
(`server.llm.endpoint_posture`): org `ORG`, a mirror's name, a directory that restricts
the namespaces it is given, a model-client wire that keeps what reached it, an operator
reranker on it, the search hits and code units of a namespace or a mirror, and memory.ask
and native assistant answers whose model is reached keyless over plain HTTP.

    from tests.unit.posture_world import sent as sent  # the fixture

    async def test_x(sent: list[httpx.Request]) -> None:
        with customer.for_org(ORG, namespace="secret"), pytest.raises(ModelEndpointInsecure):
            async with wire_client(sent) as client:
                await client.post(ROOT + "/embeddings", json={"input": ["text"]})
        assert sent == []
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from types import SimpleNamespace

import httpx
import pytest

from server.auth import directory as directory_mod
from server.auth.directory import ClassificationUnavailable
from server.clients import _http
from server.llm import customer
from server.settings import settings
from tests.unit._assistant_script import passing_check, unlabelled

ORG = "acme"
MIRROR = "acl-" + "0123456789abcdef01234567"
ROOT = "http://emb.internal:8080/v1"
EMBED_URL = ROOT + "/embeddings"
LLM_URL = "http://llm.internal/v1/chat/completions"


class RestrictedDirectory:
    """Restricts `restricted` in ORG; `broken` raises as an unreadable directory does."""

    def __init__(self, restricted: frozenset[str] = frozenset(), *, broken: bool = False):
        self.restricted, self.broken = restricted, broken

    async def is_restricted(self, org: str, namespace: str) -> bool:
        if self.broken:
            raise ClassificationUnavailable("no snapshot")
        return org == ORG and namespace in self.restricted

    async def restricted_set(self, org: str) -> frozenset[str]:
        if self.broken:
            raise ClassificationUnavailable("no snapshot")
        return self.restricted if org == ORG else frozenset()

    def restricted_code_namespaces(self, org: str) -> set[str]:
        return set()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """What reached the wire; `secret` is restricted in ORG, and embedding_base_url is ROOT."""
    kept = directory_mod._directory
    directory_mod.use_directory(RestrictedDirectory(frozenset({"secret"})))  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "embedding_base_url", ROOT)
    seen: list[httpx.Request] = []
    yield seen
    directory_mod.use_directory(kept)


@pytest.fixture
def reranker(sent, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """A keyless operator reranker at a plain-HTTP host (`lab`), on the model client."""
    monkeypatch.setattr(_http, "get_model_client", lambda: wire_client(sent))
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"lab": "http://rerank.example/v1"}')
    return sent


def wire_client(seen: list[httpx.Request]) -> httpx.AsyncClient:
    def wire(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    return _http._build(
        transport=httpx.MockTransport(wire), event_hooks={"request": [_http._on_request]}
    )


class WireLLM:
    """An answering model reached keyless over plain HTTP: each prompt is posted to
    LLM_URL through the model client, whose wire keeps what reached it."""

    model = "m"

    def __init__(self, seen: list[httpx.Request], text: str = "An answer.") -> None:
        self.seen, self.text = seen, text

    async def complete(self, system: str, user: str, **kwargs: object) -> object:
        async with wire_client(self.seen) as client:
            await client.post(LLM_URL, json={"system": system, "user": user})
        return SimpleNamespace(text=self.text, stop_reason="stop", model=self.model)


def code_unit(name: str, namespace: str = "") -> object:
    """A code unit `name`, of `namespace` when a search across namespaces names one."""
    from server.code.domain.units import CodeUnit

    return CodeUnit(
        unit_id=name, path=f"{name}.py", symbol=name, body=f"def {name}(): ...", namespace=namespace
    )


def knowledge_hit(namespace: str, *, stored_in: str = "") -> object:
    from server.knowledge.api.models_knowledge import _SearchHit

    hit = _SearchHit(
        source_uri=f"doc://{namespace}",
        chunk_idx=0,
        content=f"text of {namespace}",
        tags=[],
        distance=0.2,
        similarity=0.8,
        namespace=namespace,
    )
    if stored_in:
        hit._stored_at = (stored_in, hit.source_uri)
    return hit


def memory_hit(key: str, namespace: str = "", *, distance: float = 0.2) -> object:
    from server.memory.api.models_search import _MemorySearchHit

    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"{key} of {namespace or 'open'}",
        distance=distance,
        similarity=1.0 - distance,
        rank_score=1.0 - distance,
        source="fact",
        namespace=namespace,  # set by a search across namespaces only
    )


@pytest.fixture
def ask(sent, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """memory.ask on `open` with its answering model on the wire: `found` holds the hits
    its search returns, `passages` the hits of its knowledge block."""
    import server.llm.client as llm_client
    import server.memory.app.search as memory_search
    from server.memory.api.models_search import MemorySearchOutput
    from server.memory.app.ask import pipeline
    from server.memory.app.ask.context_blocks import AskBlock
    from tests.unit.memory_ask_world import ask_memory, make_env

    make_env(monkeypatch)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: WireLLM(sent, "An answer [k0]."))
    env = SimpleNamespace(found=[], passages=[])

    class _Knowledge:
        async def current(self) -> AskBlock:
            return AskBlock("KNOWLEDGE PASSAGES: ...", len(env.passages), tuple(env.passages))

    async def knowledge(*args: object, **kwargs: object) -> _Knowledge:
        return _Knowledge()

    async def search(search_input: object) -> MemorySearchOutput:
        return MemorySearchOutput(results=list(env.found), embedding_model="e")

    async def run(**overrides: object) -> object:
        with customer.for_org(ORG, namespace="open"):
            return await ask_memory(org=ORG, namespace="open", **overrides)

    monkeypatch.setattr(pipeline, "knowledge_passages", knowledge)
    monkeypatch.setattr(memory_search, "handle_memory_search", search)
    env.run = run
    return env


@pytest.fixture
def assistant(sent, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Awaitable[None]]:
    """A native answer on `open` whose model is reached keyless over plain HTTP and whose
    tools answer with no rows."""
    from server.assistant.app import agent, runtime, tools
    from server.llm import agent as model
    from server.llm.billing import Usage

    for name, value in (
        ("assistant_enabled", True),
        ("assistant_provider", "fake"),
        ("assistant_model", ""),
        ("assistant_price_model", ""),
        ("assistant_max_context_bytes", 200000),
        ("assistant_max_tokens", 1000000),
    ):
        monkeypatch.setattr(settings, name, value)

    async def affordable(*args: object) -> None:
        return None

    async def no_rows(self: object, name: str, args: object) -> dict[str, object]:
        return {"results": []}

    class _WireModel:
        async def stream(
            self, messages: list[object], descriptors: object, maximum: int, turn: model.Turn
        ) -> AsyncIterator[str]:
            async with wire_client(sent) as client:
                await client.post(LLM_URL, json={"messages": messages})
            turn.mark_sent()
            turn.usage_complete = True
            turn.usage, turn.stop, turn.text = Usage(10, 1), "stop", "An answer."
            yield turn.text

    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(tools.Tools, "_request", unlabelled(no_rows))
    monkeypatch.setattr(model, "model_for", lambda *_: _WireModel())

    async def answer(question: str, *, reads_mirrors: bool = False) -> None:
        asked = [{"role": "user", "content": question}]
        state = agent.State()
        frames = agent.run(
            ORG,
            "open",
            "t",
            "viewer",
            asked,
            state,
            reads_mirrors=reads_mirrors,
            reader_digest="reader",
            check=passing_check,
        )
        with customer.for_org(ORG, namespace="open"):
            async for _ in frames:
                pass

    return answer
