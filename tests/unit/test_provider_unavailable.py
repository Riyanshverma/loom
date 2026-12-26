"""A provider failure its client's retries could not clear (a 503, a timeout, no connection)
raises PROVIDER_UNAVAILABLE, a 503 of category `dependency`: a memory.set that waits for its
verdict answers it and writes nothing, and so does memory.ask when its synthesis call fails.
A request the provider refuses (a 400) still raises the provider's own error. A provider
that refuses the deployment's key (401, 403) or does not serve its model (404) raises its
own error too, tagged with the call, and the transports answer it as PROVIDER_REFUSED, a 503
of category `configuration`. Past the provider's retry share the call raises
RETRY_BUDGET_EXHAUSTED, a PROVIDER_UNAVAILABLE that says when a retry fits again."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.clients import _retry
from server.clients._retry import unavailable_after_retries
from server.core.errors import (
    ProviderRefusedError,
    ProviderUnavailableError,
    register_exception_handler,
)
from server.embedding import compatible
from server.insights.app import provider_validation
from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
from server.llm import openai as oa
from server.llm.fallback import FallbackLLMClient
from server.llm.local import LocalLLMClient
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.app import write as write_mod
from server.observability.event_args import bounded_error
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import http as http_mod
from tests.unit.ch_fake import RecordingCH
from tests.unit.checked_pack_fakes import install_pack_knowledge
from tests.unit.clock_fake import ManualClock
from tests.unit.memory_store import MemoryStore, wire_memory_store

BODY = "the provider's own words"
KEY = "sk-live-0123456789abcdef"
REFUSALS = ("401", "403", "404")
# A provider failing fast is tried until the next backoff (0.5 s doubling, capped at a sixth
# of the budget) no longer fits the budget: 10 tries in 60 s, 11 in 120 s. A read timeout
# is resent once.
EMBED_TRIES = {"503": 10, "timeout": 2}
LLM_TRIES = {"503": 11, "timeout": 2}


def _failing(how: str, sent: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        if how == "timeout":
            raise httpx.ReadTimeout("read timed out", request=request)
        if how in REFUSALS:
            error = {"code": "invalid_api_key", "message": f"{BODY}: Incorrect API key {KEY}"}
            return httpx.Response(int(how), json={"error": error})
        status = 400 if how == "refused" else 503
        return httpx.Response(status, json={"error": {"code": "overloaded", "message": BODY}})

    return handler


@pytest.fixture(autouse=True)
def _budget_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries on a manual clock, ended by the time budget alone: the retry share is
    out of the way unless a test puts it back."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(_retry, "_now", clock.monotonic)
    monkeypatch.setattr(_retry, "_sleep", clock.async_sleep)
    monkeypatch.setattr(_retry, "RETRY_FLOOR", 10**6)
    monkeypatch.setattr(settings, "embedding_retry_total_s", 60.0)
    monkeypatch.setattr(settings, "llm_retry_total_s", 120.0)


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list[str]]:
    """Points the embedding and LLM clients at a provider that fails as asked; each call
    returns the list of the URLs the clients then send to."""

    def fail(how: str) -> list[str]:
        sent: list[str] = []
        client = httpx.AsyncClient(transport=httpx.MockTransport(_failing(how, sent)))
        monkeypatch.setattr(compatible, "get_model_client", lambda: client)
        monkeypatch.setattr(oa, "_http_client", lambda: client)
        return sent

    return fail


def _embedder() -> compatible.CompatibleEmbedder:
    return compatible.CompatibleEmbedder(
        model="stub-trigram", dim=4, base_url="http://embedder.example/v1", api_key="k"
    )


def _check(err: ProviderUnavailableError, provider_name: str, model: str, how: str) -> None:
    detail = err.to_detail()
    assert detail["code"] == "PROVIDER_UNAVAILABLE" and err.status_code == 503
    assert (detail["provider"], detail["model"]) == (provider_name, model)
    assert BODY not in str(detail)
    assert isinstance(err.__cause__, httpx.HTTPError)
    # The request ledger's row keeps the model, the status and the provider's error code.
    failure = "HTTP 503 overloaded" if how == "503" else "ReadTimeout"
    assert bounded_error(err)[1] == (
        f"the {provider_name} model {model} did not answer after its retries ({failure})"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["503", "timeout"])
async def test_a_failing_embed_raises_provider_unavailable_after_the_retries(
    provider: Callable[[str], list[str]], how: str
) -> None:
    for call in ("embed", "embed_many"):
        sent = provider(how)
        embedder = _embedder()
        with pytest.raises(ProviderUnavailableError) as raised:
            if call == "embed":
                await embedder.embed(f"one text {call}")
            else:
                await embedder.embed_many([f"one text {call}"])
        _check(raised.value, "compatible", "stub-trigram", how)
        assert len(sent) == EMBED_TRIES[how], call


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["503", "timeout"])
async def test_a_failing_completion_raises_provider_unavailable_after_the_retries(
    provider: Callable[[str], list[str]], how: str
) -> None:
    sent = provider(how)
    with pytest.raises(ProviderUnavailableError) as raised:
        await LocalLLMClient("stub").complete("s", "u", max_tokens=10)
    _check(raised.value, "local", "stub", how)
    assert len(sent) == LLM_TRIES[how]


@pytest.mark.asyncio
async def test_a_refused_request_keeps_the_providers_error(
    provider: Callable[[str], list[str]],
) -> None:
    sent = provider("refused")
    with pytest.raises(httpx.HTTPStatusError):
        await _embedder().embed_many(["a text the provider refuses"])
    assert len(sent) == 1
    sent = provider("refused")
    with pytest.raises(httpx.HTTPStatusError):
        await LocalLLMClient("stub").complete("s", "u", max_tokens=10)
    assert len(sent) == 1


def test_a_google_error_code_that_repeats_the_status_is_left_out() -> None:
    request = httpx.Request("POST", "https://provider.example/v1beta/models")
    body = {"error": {"code": 429, "message": BODY, "status": "RESOURCE_EXHAUSTED"}}
    response = httpx.Response(429, request=request, json=body)
    error = httpx.HTTPStatusError("429", request=request, response=response)
    with (
        pytest.raises(ProviderUnavailableError) as raised,
        unavailable_after_retries("gemini", "gemini-embedding-001"),
    ):
        raise error
    assert bounded_error(raised.value)[1] == (
        "the gemini model gemini-embedding-001 did not answer after its retries (HTTP 429)"
    )


def _answer(monkeypatch: pytest.MonkeyPatch, name: str, body: dict[str, Any]) -> dict[str, Any]:
    """What the HTTP transport answers for the registered op `name` called with `body`."""
    op = OPERATIONS_BY_NAME[name]
    monkeypatch.setattr(http_mod, "_emit_event", lambda *_a, **_k: None)
    monkeypatch.setattr(http_mod.settings, "auth_required", False)
    monkeypatch.setattr(
        type(http_mod.settings), "auth_actually_required", lambda self: False, raising=False
    )
    app = FastAPI()
    register_exception_handler(app)  # the server's own: it classes every coded error
    app.add_api_route(op.http_path, http_mod._make_endpoint(op), methods=["POST"])
    resp = TestClient(app, raise_server_exceptions=False).post(op.http_path, json=body)
    assert resp.status_code == 503, resp.text
    detail: dict[str, Any] = resp.json()["detail"]
    return detail


def _dependency(detail: dict[str, Any]) -> None:
    assert detail["code"] == "PROVIDER_UNAVAILABLE"
    assert (detail["category"], detail["retryable"]) == ("dependency", True)


# It embeds before its answer: a new key's write that does not wait answers once stored and
# leaves a failed embed to the embedding worker (`test_memory_set_after_answer.py`).
WRITE = {
    "org": "o",
    "namespace": "n",
    "agent": "a",
    "memory_key": "boats/tern",
    "value": "Edda Brandt sails a small boat called Tern.",
    "classify": False,
    "wait_for_verdict": True,
}


def _wire_set(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    monkeypatch.setattr(write_mod, "get_embedder", _embedder)
    return store


@pytest.mark.parametrize("how", ["503", "timeout"])
def test_a_set_whose_embed_fails_answers_a_dependency_error_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, provider: Callable[[str], list[str]], how: str
) -> None:
    store = _wire_set(monkeypatch)
    sent = provider(how)
    _dependency(_answer(monkeypatch, "memory.set", WRITE))
    assert sent == ["http://embedder.example/v1/embeddings"] * EMBED_TRIES[how]
    assert store.versions == [] and store.embeddings == []


def test_a_set_past_the_retry_share_answers_when_to_resend_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, provider: Callable[[str], list[str]]
) -> None:
    monkeypatch.setattr(_retry, "RETRY_FLOOR", 3)
    store = _wire_set(monkeypatch)
    sent = provider("503")
    detail = _answer(monkeypatch, "memory.set", WRITE)
    assert detail["code"] == "RETRY_BUDGET_EXHAUSTED" and detail["provider"] == "compatible"
    assert (detail["category"], detail["retryable"]) == ("dependency", True)
    # Named like PROVIDER_UNAVAILABLE, so the request ledger's row keeps the model and the
    # failure the share refused to retry.
    assert detail["model"] == "stub-trigram"
    assert bounded_error(detail["message"])[1].startswith(
        "the compatible model stub-trigram failed (HTTP 503 overloaded); retries to it are past"
    )
    # Refused 3.5 s in, after waits of 0.5, 1 and 2 s: the first retry leaves the window at 60.
    assert detail["retry_after_s"] == 57 and BODY not in str(detail)
    assert len(sent) == 1 + 3  # the first try and the three retries the floor allows
    assert store.versions == [] and store.embeddings == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields", [{"memory_type": "episodic"}, {"sensitivity": "high"}], ids=["episodic", "high"]
)
async def test_a_write_that_is_not_embedded_builds_no_embedder(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    """Fails when memory.set builds its embedder before it knows that it embeds: an unset
    provider key would then refuse a write that sends no text to the provider."""
    store = _wire_set(monkeypatch)

    def unbuildable() -> Any:
        raise RuntimeError("no provider key is set")

    monkeypatch.setattr(write_mod, "get_embedder", unbuildable)
    out = await write_mod.handle_memory_set(MemorySetInput(**WRITE | fields))
    assert [row["memory_id"] for row in store.versions] == [out.memory_id]
    # A `high` row's fence retires the key's vectors.
    assert all(row["tombstoned_at"] is not None for row in store.embeddings)


def _hit() -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key="people/ilan/club",
        memory_type="semantic",
        content_excerpt="Ilan Reyes plays chess at the Rook Club.",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )


def _wire_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    """memory.ask with retrieval, the cost gate and the knowledge read faked, as
    test_memory_ask runs it, and its synthesis model a `LocalLLMClient`."""
    import server.llm.client as llm_client
    import server.memory.app.search as hsearch
    import server.observability.budget as budget

    async def search(_: Any) -> MemorySearchOutput:
        return MemorySearchOutput(results=[_hit()], embedding_model="fake-embed")

    async def under_cap(*_a: Any, **_k: Any) -> bool:
        return False

    async def knowledge(_: Any) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(results=[], embedding_model="fake-embed")

    async def nothing_pending(*_a: Any, **_k: Any) -> int:
        return 0

    RecordingCH(strict=False).install(monkeypatch, "server.memory.app.working_memory")
    monkeypatch.setattr(hsearch, "handle_memory_search", search)
    monkeypatch.setattr(budget, "namespace_over_cap", under_cap)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: LocalLLMClient("stub"))
    install_pack_knowledge(monkeypatch, knowledge)
    monkeypatch.setattr("server.memory.app.pending_disclosure.pending_extraction", nothing_pending)


ASK = {"org": "o", "namespace": "n", "agent": "*", "query": "Where does Ilan play chess?"}


def test_an_ask_whose_synthesis_fails_answers_a_dependency_error(
    monkeypatch: pytest.MonkeyPatch, provider: Callable[[str], list[str]]
) -> None:
    _wire_ask(monkeypatch)
    sent = provider("503")
    _dependency(_answer(monkeypatch, "memory.ask", ASK))
    assert len(sent) == LLM_TRIES["503"]


def _configuration(detail: dict[str, Any], status: int, provider_name: str, model: str) -> None:
    """The answer for a refused key or an unknown model: a coded configuration error that
    names the call and the status, with nothing the provider wrote."""
    assert detail["code"] == "PROVIDER_REFUSED"
    assert (detail["category"], detail["retryable"]) == ("configuration", False)
    assert (detail["provider"], detail["model"], detail["provider_status"]) == (
        provider_name,
        model,
        status,
    )
    assert detail["provider_code"] == "invalid_api_key"
    assert f"HTTP {status} invalid_api_key" in detail["message"]
    assert BODY not in str(detail) and KEY not in str(detail)


@pytest.mark.parametrize("how", REFUSALS)
def test_a_set_whose_embedder_refuses_the_key_or_model_answers_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, provider: Callable[[str], list[str]], how: str
) -> None:
    store = _wire_set(monkeypatch)
    sent = provider(how)
    detail = _answer(monkeypatch, "memory.set", WRITE)
    _configuration(detail, int(how), "compatible", "stub-trigram")
    assert sent == ["http://embedder.example/v1/embeddings"]  # a refusal is not retried
    assert store.versions == [] and store.embeddings == []


@pytest.mark.parametrize("how", REFUSALS)
def test_an_ask_whose_model_refuses_the_key_or_model_answers_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, provider: Callable[[str], list[str]], how: str
) -> None:
    _wire_ask(monkeypatch)
    sent = provider(how)
    detail = _answer(monkeypatch, "memory.ask", ASK)
    _configuration(detail, int(how), "local", "stub")
    assert len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("how", REFUSALS)
async def test_a_refusal_is_still_the_clients_status_error(
    provider: Callable[[str], list[str]], how: str
) -> None:
    """The callers that read a refusal's status keep the `httpx.HTTPStatusError`."""
    from server.clients._http_errors import ConfigurationRefused

    provider(how)
    for call in (
        _embedder().embed_many(["a text"]),
        LocalLLMClient("stub").complete("s", "u", max_tokens=10),
    ):
        with pytest.raises(httpx.HTTPStatusError) as raised:
            await call
        assert isinstance(raised.value, ConfigurationRefused)
        assert raised.value.response.status_code == int(how)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", REFUSALS)
async def test_the_fallback_does_not_hand_a_refusal_over(
    provider: Callable[[str], list[str]], how: str
) -> None:
    provider(how)
    secondary = LocalLLMClient("other")
    chain = FallbackLLMClient(LocalLLMClient("stub"), secondary)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await chain.complete("s", "u", max_tokens=10)
    assert raised.value.response.status_code == int(how) and chain.fallbacks == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("how", "code"),
    [("401", "invalid_credentials"), ("403", "invalid_credentials"), ("404", "model_unavailable")],
)
async def test_the_provider_check_reads_a_refusals_status(
    provider: Callable[[str], list[str]], how: str, code: str
) -> None:
    provider(how)
    result = await provider_validation._check("llm", "openai", "gpt-test", "k", 0)
    assert (result.code, result.detail) == (code, f"HTTP {how} (invalid_api_key)")
    assert KEY not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", REFUSALS)
async def test_the_mcp_transport_answers_a_refusal_as_http_does(
    monkeypatch: pytest.MonkeyPatch, provider: Callable[[str], list[str]], how: str
) -> None:
    from server.core.errors import classified, handler_failure_detail
    from server.transport import gates
    from server.transport.mcp_refusals import server_failure

    provider(how)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await _embedder().embed_many(["a text"])
    answered = await gates.handler_refusal(
        OPERATIONS_BY_NAME["memory.set"], raised.value, None, transport="mcp"
    )
    assert isinstance(answered, ProviderRefusedError)
    failure = server_failure(answered)
    assert failure is not None
    status = failure["status"]
    failure = classified(handler_failure_detail(failure, status, True), status)
    _configuration(failure, int(how), "compatible", "stub-trigram")
    assert failure["status"] == 503  # the HTTP status the answer rides on
