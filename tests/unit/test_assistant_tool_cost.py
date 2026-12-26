"""Tool-owned provider sends spend an answer's allowance before dispatch."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import httpx
import pytest

from server.assistant.app import agent, runtime, tools
from server.clients import _http
from server.core.errors import AssistantUpstreamError
from server.observability import cost_accumulator
from server.settings import settings
from tests.unit._assistant_script import passing_check, unlabelled


@pytest.fixture
def boundary(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    async def affordable(*_: Any) -> None:
        pass

    async def transport(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(settings, "assistant_answer_ceiling_usd", 0.000001)
    monkeypatch.setattr(settings, "inference_customer_header", "")
    monkeypatch.setattr(_http, "refuse_off_gateway", lambda _: None)

    async def request(self: tools.Tools, *_: Any, **__: Any) -> dict[str, Any]:
        async with _http._build(
            transport=httpx.MockTransport(transport),
            event_hooks={"request": [_http._on_request]},
        ) as client:
            await client.post(
                "https://provider.invalid/embeddings",
                json={"model": "text-embedding-3-small", "input": "x" * 1000},
            )
        cost_accumulator.report_embed("text-embedding-3-small", 1000)
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    return sent


async def _search(state: agent.State, origin: str) -> list[tools.CallRecord]:
    """One memory search, checked and sent as an answer's calls are."""
    native = tools.Tools("org", "ns", "t", "r")
    checked = native.prepare(
        "c1", "loom_memory_search", {"query": "policy"}, origin=origin, wrapped=False
    )
    return await agent._send_checked(native, state, [checked])


@pytest.mark.parametrize("origin", ["host_context", "model_tool"])
def test_tool_refuses_unaffordable_embedding_before_dispatch(boundary: list, origin: str) -> None:
    async def check() -> None:
        state = agent.State()
        with pytest.raises(AssistantUpstreamError, match="cost budget"):
            await _search(state, origin)
        assert boundary == []
        assert state.spent == 0

    asyncio.run(check())


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("embeddings", {"model": "unpriced", "input": "query"}),
        ("rerank", {"model": "gpt-4o-mini", "query": "query"}),
        ("chat/completions", {"model": "gpt-4o-mini", "messages": []}),
        ("messages", {"model": "claude-sonnet-4-6", "max_tokens": False}),
    ],
)
def test_unpriced_or_unbounded_send_is_refused(path: str, payload: dict) -> None:
    from server.observability import provider_budget

    with pytest.raises(AssistantUpstreamError, match="cost budget"):
        with provider_budget.limited(1) as budget:
            provider_budget.sending(
                httpx.Request("POST", "https://provider.invalid/" + path, json=payload)
            )
    assert budget.reserved == 0


@pytest.mark.parametrize("failure", [False, True, "cancel", "after_charge"])
def test_allowed_work_accounts_once_and_missing_usage_holds_reservation(
    boundary: list, monkeypatch: pytest.MonkeyPatch, failure: bool | str
) -> None:
    from server.observability import provider_budget

    async def check() -> None:
        parent = cost_accumulator.begin_op()
        state = agent.State()
        children = []
        monkeypatch.setattr(settings, "assistant_answer_ceiling_usd", 1)

        async def request(self: tools.Tools, *_: Any, **__: Any) -> dict:
            child = cost_accumulator.begin_op()
            children.append(child)
            req = httpx.Request(
                "POST",
                "https://provider.invalid/embeddings",
                json={"model": "text-embedding-3-small", "input": "query"},
            )
            provider_budget.sending(req)
            if failure == "cancel":
                raise asyncio.CancelledError
            if failure is True:
                raise ValueError("lost usage")
            cost_accumulator.report_embed("text-embedding-3-small", 5)
            if failure == "after_charge":
                raise ValueError("tool failed after charge")
            return {"results": []}

        monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
        try:
            await _search(state, "model_tool")
        except (ValueError, asyncio.CancelledError):
            assert failure
        assert state.spent > 0
        if failure is True or failure == "cancel":
            assert parent.cost_usd == state.spent
            assert parent.cost_estimated
            assert children[0].cost_usd == 0
        else:
            assert parent.cost_usd == 0
            assert children[0].cost_usd == cost_accumulator.embed_cost_usd(
                "text-embedding-3-small", 5
            )
            assert state.spent >= children[0].cost_usd
        # The cancelled or failed answer cannot leak its ceiling into other work.
        provider_budget.sending(httpx.Request("POST", "https://provider.invalid/unpriced", json={}))

    asyncio.run(check())


def test_retries_and_child_tasks_share_reservations_but_answers_are_isolated() -> None:
    from server.observability import provider_budget

    async def check() -> None:
        req = httpx.Request(
            "POST",
            "https://provider.invalid/embeddings",
            json={"model": "text-embedding-3-small", "input": "query"},
        )
        _, price = provider_budget._price(req)
        ready = asyncio.Event()
        release = asyncio.Event()

        async def bounded() -> None:
            with pytest.raises(AssistantUpstreamError):
                with provider_budget.limited(price * 1.5) as budget:

                    async def first() -> None:
                        provider_budget.sending(req)
                        ready.set()
                        await release.wait()

                    task = asyncio.create_task(first())
                    await ready.wait()
                    release.set()
                    await task
                    provider_budget.sending(req)
            assert budget.reserved == price

        async def separate() -> None:
            await ready.wait()
            with provider_budget.limited(price * 3) as budget:
                provider_budget.sending(req)
                provider_budget.sending(req)
            assert budget.reserved == price * 2

        await asyncio.gather(bounded(), separate())

    asyncio.run(check())


def test_fail_open_tool_cannot_swallow_a_refused_provider_send(
    boundary: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import provider_budget

    async def request(self: tools.Tools, *_: Any, **__: Any) -> dict:
        try:
            provider_budget.sending(
                httpx.Request("POST", "https://provider.invalid/rerank", json={"model": "unknown"})
            )
        except AssistantUpstreamError:
            pass
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))

    async def check() -> None:
        with pytest.raises(AssistantUpstreamError, match="cost budget"):
            await _search(agent.State(), "host_context")

    asyncio.run(check())


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("chat/completions", {"model": "gpt-4o-mini", "messages": [], "max_completion_tokens": 12}),
        ("v1/messages", {"model": "claude-sonnet-4-6", "messages": [], "max_tokens": 12}),
        (
            "responses",
            {
                "model": "gpt-4o-mini",
                "input": [{"role": "user", "content": "query"}],
                "store": False,
                "max_output_tokens": 16,
            },
        ),
    ],
)
def test_supported_protocol_reserves_before_each_actual_http_dispatch(
    path: str, payload: dict
) -> None:
    from server.observability import provider_budget

    async def check() -> None:
        sent = []

        async def transport(request: httpx.Request) -> httpx.Response:
            assert budget.reserved > 0
            sent.append(request)
            return httpx.Response(200)

        async with _http._build(
            transport=httpx.MockTransport(transport), event_hooks={"request": [_http._on_request]}
        ) as client:
            with provider_budget.limited(1) as budget:
                await client.post("https://provider.invalid/" + path, json=payload)
        assert len(sent) == 1 and len(budget.sends) == 1

    asyncio.run(check())


def test_reported_charge_beyond_bound_is_retained_and_refuses_answer() -> None:
    from server.observability import provider_budget

    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(1) as budget:
            budget.reserve("gpt-4o-mini", 0.1)
            cost_accumulator.report_charge("gpt-4o-mini", 0.2)
    assert budget.cost_usd == 0.2


def test_concurrent_provider_usage_binds_to_its_own_send() -> None:
    from server.observability import provider_budget

    async def check() -> None:
        first_sent = asyncio.Event()
        second_sent = asyncio.Event()
        acc = cost_accumulator.begin_op()

        async def call(size: int) -> None:
            provider_budget.sending(
                httpx.Request(
                    "POST",
                    "https://provider.invalid/embeddings",
                    json={"model": "text-embedding-3-small", "input": "x" * size},
                )
            )
            if size == 1000:
                first_sent.set()
                await second_sent.wait()
            else:
                second_sent.set()
            cost_accumulator.report_embed("text-embedding-3-small", size)

        with provider_budget.limited(1) as budget:
            large = asyncio.create_task(call(1000))
            await first_sent.wait()
            small = asyncio.create_task(call(1))
            await asyncio.gather(large, small)
        assert not budget.refused
        assert all(sent.reported for sent in budget.sends)
        assert not acc.cost_estimated
        assert acc.cost_usd == (
            cost_accumulator.embed_cost_usd("text-embedding-3-small", 1000)
            + cost_accumulator.embed_cost_usd("text-embedding-3-small", 1)
        )

    asyncio.run(check())


def test_host_plan_refuses_paid_context_before_first_model_turn(
    boundary: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "assistant_enabled", True)
    monkeypatch.setattr(settings, "assistant_provider", "fake")
    monkeypatch.setattr(settings, "assistant_model", "")
    monkeypatch.setattr(settings, "assistant_price_model", "")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)

    async def check() -> None:
        state = agent.State()
        with pytest.raises(AssistantUpstreamError, match="cost budget"):
            _ = [
                frame
                async for frame in agent.run(
                    "org",
                    "ns",
                    "t",
                    "viewer",
                    [{"role": "user", "content": "our deployment policy"}],
                    state,
                    reader_digest="reader",
                    check=passing_check,
                )
            ]
        assert state.turns == 0 and state.receipts == [] and state.spent == 0
        assert boundary == []

    asyncio.run(check())


def test_only_authentication_exchange_is_exempt(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.llm import gateway
    from server.observability import provider_budget

    monkeypatch.setattr(gateway, "exchanging", lambda: True)
    monkeypatch.setattr(settings, "inference_token_url", "https://auth.invalid/token")
    with provider_budget.limited(0) as budget:
        provider_budget.sending(
            httpx.Request(
                "POST", "https://auth.invalid/token", content=b"grant_type=client_credentials"
            )
        )
    assert budget.sends == []
    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(0):
            provider_budget.sending(httpx.Request("POST", "https://auth.invalid/other", json={}))


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("embeddings", {"model": "gpt-4o-mini", "input": "query"}),
        (
            "chat/completions",
            {"model": "text-embedding-3-small", "messages": [], "max_tokens": 100},
        ),
    ],
)
def test_a_price_for_another_protocol_never_admits_a_send(path: str, payload: dict) -> None:
    from server.observability import provider_budget

    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(1) as budget:
            provider_budget.sending(
                httpx.Request("POST", "https://provider.invalid/" + path, json=payload)
            )
    assert budget.sends == []


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "model/cohere.embed-v4%3A0/invoke",
            {
                "texts": ["query"],
                "input_type": "search_query",
                "embedding_types": ["float"],
                "output_dimension": 256,
                "truncate": "NONE",
            },
        ),
        ("model/text-embedding-3-small/invoke", {"texts": ["query"]}),
        (
            "model/claude-sonnet-4-6/converse",
            {"messages": [], "inferenceConfig": {"maxTokens": 12}},
        ),
        (
            "v2/rerank",
            {
                "model": "rerank-english-v3.0",
                "query": "query",
                "documents": ["one", "two"],
                "top_n": 2,
                "return_documents": False,
            },
        ),
        (
            "rerank",
            {"query": "query", "prompt_template": "", "candidates": [{"content_excerpt": "one"}]},
        ),
    ],
)
def test_routes_without_a_price_contract_refuse_before_dispatch(path: str, payload: dict) -> None:
    from server.observability import provider_budget

    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(1) as budget:
            provider_budget.sending(
                httpx.Request("POST", "https://provider.invalid/" + path, json=payload)
            )
    assert budget.sends == []


def test_builtin_llm_reranking_still_uses_priced_bounded_dispatch(
    boundary: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.llm import client as llm_client
    from server.llm import customer, openai
    from server.memory.app import rerank
    from server.observability import provider_budget

    async def check() -> None:
        sent = []

        async def transport(request: httpx.Request) -> httpx.Response:
            assert budget.reserved > 0
            sent.append(request)
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": '{"ranked": [1, 0]}'}],
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 5},
                },
            )

        async def who() -> Any:
            return object()

        async def headers(_: str) -> dict[str, str]:
            return {}

        model = openai.OpenAILLMClient("gpt-4o-mini", api_key="fixture-key")
        monkeypatch.setattr(model, "_headers", headers)
        monkeypatch.setattr(llm_client, "get_llm_client", lambda: model)
        monkeypatch.setattr(customer, "require", who)
        monkeypatch.setattr(customer, "headers", lambda _: {})
        monkeypatch.setattr(rerank, "no_llm_call", lambda: False)
        first = rerank.RerankCandidate("one", "ns", "one", "fact", 0.8)
        second = rerank.RerankCandidate("two", "ns", "two", "fact", 0.7)
        async with _http._build(
            transport=httpx.MockTransport(transport), event_hooks={"request": [_http._on_request]}
        ) as client:
            monkeypatch.setattr(openai, "_http_client", lambda: client)
            with provider_budget.limited(1) as budget:
                ordered = await rerank.rerank(
                    endpoint="builtin:openai",
                    prompt_template="",
                    query="query",
                    candidates=[first, second],
                    org="o",
                )
        assert ordered == [second, first]
        assert len(sent) == 1 and sent[0].url.path.endswith("/responses")
        payload = json.loads(sent[0].content)
        assert payload["store"] is False
        assert payload["max_output_tokens"] > 0
        assert len(budget.sends) == 1 and budget.sends[0].reported

    asyncio.run(check())


_LOCAL = "http://localhost:11434/v1"


def _hooked(answer: Any) -> httpx.AsyncClient:
    """A model client with Loom's hooks (and so the tool budget) over `answer`."""
    return _http._build(
        transport=httpx.MockTransport(answer),
        event_hooks={"request": [_http._on_request], "response": [_http._on_response]},
    )


_UNPRICED_BEDROCK_PROFILE = (
    "arn:aws:bedrock:us-east-1:000000000000:inference-profile/claude-sonnet-4-6"
)


def test_reserve_requires_an_exact_price() -> None:
    from server.observability import provider_budget

    budget = provider_budget.Budget(1)
    with pytest.raises(AssistantUpstreamError, match="cost budget"):
        budget.reserve(f"bedrock:{_UNPRICED_BEDROCK_PROFILE}", 0.01)
    assert budget.reserved == 0 and budget.sends == []

    with provider_budget.limited(1) as priced:
        priced.reserve("claude-sonnet-4-6", 0.01)
        priced.observed("claude-sonnet-4-6", 0.01)
    assert priced.reserved == 0.01


async def test_unpriced_bedrock_profile_never_reaches_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.parse import quote

    from server.observability import provider_budget

    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(_http, "refuse_off_gateway", lambda _: None)
    url = f"https://bedrock.invalid/model/{quote(_UNPRICED_BEDROCK_PROFILE, safe='')}/converse"
    async with _hooked(answer) as client:
        with pytest.raises(AssistantUpstreamError, match="cost budget"):
            with provider_budget.limited(1) as budget:
                await client.post(url, json={"messages": [], "inferenceConfig": {"maxTokens": 12}})
    assert sent == []
    assert budget.reserved == 0 and budget.sends == []


@pytest.mark.parametrize("redirect", [False, True])
def test_a_tool_call_to_the_operators_own_model_server_costs_nothing(
    monkeypatch: pytest.MonkeyPatch, redirect: bool
) -> None:
    # A tool's model call (memory.ask on the deployment's local model) under the answer's
    # tool budget: priced by the server it goes to, never by the model its body names. A
    # trailing-slash redirect hop is the same call.
    from server.llm import openai as oa
    from server.llm.local import LocalLLMClient
    from server.observability import provider_budget

    monkeypatch.setattr(settings, "local_llm_base_url", _LOCAL)

    def answer(request: httpx.Request) -> httpx.Response:
        if redirect and not request.url.path.endswith("/"):
            return httpx.Response(308, headers={"location": str(request.url) + "/"})
        body = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 1},
        }
        return httpx.Response(200, json=body)

    async def check():
        async with _hooked(answer) as client:
            monkeypatch.setattr(oa, "_http_client", lambda: client)
            with cost_accumulator.isolated_op() as acc:
                with provider_budget.limited(1) as budget:
                    await LocalLLMClient("qwen3:8b").complete("s", "u", max_tokens=9)
        return budget, acc

    budget, acc = asyncio.run(check())
    assert [(sent.model, sent.reserved, sent.reported) for sent in budget.sends] == [
        (cost_accumulator.LOCAL_MODEL_PRICE, 0.0, True)
    ]
    assert not budget.refused and budget.cost_usd == 0
    # One call, booked once and known: a redirect hop bills nothing.
    assert acc.llm_calls == 1 and not acc.cost_estimated


@pytest.mark.parametrize(
    "route",
    [
        "other_port",
        "workload_bearer",
        "gateway_host",
        # Only the Chat Completions path is the local model's.
        "embeddings",
        # A router serving both the local and a hosted provider: a keyed call is the
        # hosted one, priced by its body.
        "bearer_header",
        "x_api_key_header",
        "userinfo",
    ],
)
def test_a_tool_call_the_local_server_may_bill_is_priced_by_its_body(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    from server.observability import provider_budget

    base = "https://gateway.example/v1" if route == "gateway_host" else _LOCAL
    monkeypatch.setattr(settings, "local_llm_base_url", base)
    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    if route == "workload_bearer":
        monkeypatch.setattr(settings, "inference_workload_token_mode", "bearer")
    url = {
        "other_port": "http://localhost:11435/v1",
        "userinfo": "http://u:p@localhost:11434/v1",
    }.get(route, base)
    path = "/embeddings" if route == "embeddings" else "/chat/completions"
    headers = {
        "bearer_header": {"Authorization": "Bearer sk-test"},
        "x_api_key_header": {"x-api-key": "sk-test"},
    }.get(route, {})
    body = {"model": "qwen3:8b", "messages": [{"role": "user", "content": "q"}], "max_tokens": 9}
    if route == "embeddings":
        body = {"model": "nomic-embed-text", "input": "q"}
    request = httpx.Request("POST", url + path, json=body, headers=headers)
    # qwen3:8b and nomic-embed-text have no price, so the body's price refuses them.
    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(1):
            provider_budget.sending(request)


def test_a_compatible_embedder_at_the_local_server_is_not_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the local model's chat path is free: the compatible embedder reports no
    # usage, so its unpriced model is refused before the send, as everywhere.
    from server.embedding import compatible
    from server.observability import provider_budget

    monkeypatch.setattr(settings, "local_llm_base_url", _LOCAL)
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    async def check() -> None:
        async with _hooked(answer) as client:
            monkeypatch.setattr(compatible, "get_model_client", lambda: client)
            embedder = compatible.CompatibleEmbedder(
                model="nomic-embed-text", dim=2, base_url=_LOCAL, api_key=""
            )
            with pytest.raises(AssistantUpstreamError):
                with provider_budget.limited(1):
                    await embedder._request(["q"])

    asyncio.run(check())
    assert sent == []


def test_a_keyed_embedder_on_the_local_servers_router_pays_its_own_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One router (LiteLLM-style) behind both LOOM_LOCAL_LLM_BASE_URL and
    # LOOM_OPENAI_BASE_URL: the OpenAI embedder's keyed call is reserved at its price.
    from server.embedding import openai as openai_embedding
    from server.observability import provider_budget

    monkeypatch.setattr(settings, "local_llm_base_url", _LOCAL)
    monkeypatch.setattr(settings, "openai_base_url", _LOCAL)

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer sk-test"
        return httpx.Response(
            200, json={"data": [{"embedding": [0.1] * 1536}], "usage": {"total_tokens": 3}}
        )

    async def check() -> provider_budget.Budget:
        async with _hooked(answer) as client:
            monkeypatch.setattr(openai_embedding, "_http_client", lambda: client)
            embedder = openai_embedding.OpenAIEmbedder(api_key="sk-test")
            with cost_accumulator.isolated_op(), provider_budget.limited(1) as budget:
                await embedder._embed_one_raw("q")
        return budget

    budget = asyncio.run(check())
    ((sent,),) = [budget.sends]
    assert sent.model == "text-embedding-3-small" and sent.reserved > 0 and sent.reported
    assert not budget.refused


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("embeddings", {"model": "fake-ngram-3072", "input": "query"}),
        ("chat/completions", {"model": "fake-echo-1", "messages": [], "max_tokens": 100}),
        # An aliasing gateway may bill a request naming `local`; only Loom's own price is $0.
        ("chat/completions", {"model": "local", "messages": [], "max_tokens": 100}),
    ],
)
def test_offline_fake_prices_cannot_authorize_http_inference(path: str, payload: dict) -> None:
    from server.observability import provider_budget

    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(1) as budget:
            provider_budget.sending(
                httpx.Request("POST", "https://provider.invalid/" + path, json=payload)
            )
    assert budget.sends == []


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "chat/completions",
            {
                "model": "gpt-4o-mini",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": "https://content.invalid/image"},
                            }
                        ],
                    }
                ],
                "max_tokens": 10,
            },
        ),
        (
            "chat/completions",
            {
                "model": "gpt-4o-mini",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_audio",
                                "input_audio": {"data": "YQ==", "format": "wav"},
                            }
                        ],
                    }
                ],
                "max_tokens": 10,
            },
        ),
        (
            "v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "document",
                                "source": {
                                    "type": "url",
                                    "url": "https://content.invalid/document",
                                },
                            }
                        ],
                    }
                ],
                "max_tokens": 10,
            },
        ),
        (
            "v1/messages",
            {
                "model": "claude-sonnet-4-6",
                "messages": [],
                "system": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": "YQ=="},
                    }
                ],
                "max_tokens": 10,
            },
        ),
        (
            "chat/completions",
            {
                "model": "gpt-4o-mini",
                "messages": [],
                "tools": [{"type": "web_search"}],
                "max_tokens": 10,
            },
        ),
    ],
)
def test_nontext_or_external_work_cannot_use_the_text_token_bound(path: str, payload: dict) -> None:
    from server.observability import provider_budget

    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(1) as budget:
            provider_budget.sending(
                httpx.Request("POST", "https://provider.invalid/" + path, json=payload)
            )
    assert budget.sends == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"store": True},
        {"max_output_tokens": 0},
        {"max_output_tokens": True},
        {"previous_response_id": "saved-response"},
        {"tools": [{"type": "web_search"}]},
        {"input": [{"role": "user", "content": [{"type": "input_image"}]}]},
    ],
)
def test_responses_refuses_work_without_a_text_and_output_bound(overrides: dict) -> None:
    from server.observability import provider_budget

    payload = {
        "model": "gpt-4o-mini",
        "input": [{"role": "user", "content": "query"}],
        "store": False,
        "max_output_tokens": 16,
    } | overrides
    with pytest.raises(AssistantUpstreamError):
        with provider_budget.limited(1) as budget:
            provider_budget.sending(
                httpx.Request("POST", "https://provider.invalid/responses", json=payload)
            )
    assert budget.sends == []


@pytest.mark.parametrize("hop", ["followed", "unfollowed", "retried"])
def test_only_a_followed_redirect_releases_its_hops_reservation(hop: str) -> None:
    # A followed hop billed nothing, so the request it leads to is the one send. A 3xx the
    # client does not follow (Bedrock, Vertex) is a failed send and keeps its estimate, and
    # a retry re-sends its own request, which leaves the first attempt's estimate as well.
    from server.observability import provider_budget

    body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "q"}]}
    body["max_completion_tokens"] = 9
    url = "https://api.openai.com/v1/chat/completions"
    first = httpx.Request("POST", url, json=body)
    with cost_accumulator.isolated_op() as acc:
        with provider_budget.limited(1) as budget:
            provider_budget.sending(first)
            if hop != "unfollowed":
                # httpx builds a redirect request with the hop's extensions copied.
                again = (
                    httpx.Request("POST", url + "/", json=body, extensions=first.extensions)
                    if hop == "followed"
                    else first
                )
                provider_budget.sending(again)
                provider_budget.observed("gpt-4o-mini", 1e-6)
    sends = [(sent.reserved > 0, sent.reported) for sent in budget.sends]
    assert (
        sends
        == {
            "followed": [(True, True)],
            "unfollowed": [(True, False)],
            "retried": [(True, False), (True, True)],
        }[hop]
    )
    assert budget.reserved == sum(sent.reserved for sent in budget.sends)
    assert acc.cost_estimated is (hop != "followed")
    assert not budget.refused


def _reasoning_bodies(client: str) -> tuple[dict, dict]:
    """A reply that reasoning starved (40 prompt tokens, 10 output) and the answer to its
    re-send (40 and 7), in the client's API."""
    if client == "openai":
        starved = {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{"type": "reasoning"}],
            "usage": {
                "input_tokens": 40,
                "output_tokens": 10,
                "output_tokens_details": {"reasoning_tokens": 10},
            },
        }
        answer = {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {"input_tokens": 40, "output_tokens": 7},
        }
        return starved, answer
    if client == "anthropic":
        starved = {
            "stop_reason": "max_tokens",
            "content": [{"type": "thinking", "thinking": "", "signature": "x"}],
            "usage": {
                "input_tokens": 40,
                "output_tokens": 10,
                "output_tokens_details": {"thinking_tokens": 10},
            },
        }
        answer = {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 40, "output_tokens": 7},
        }
        return starved, answer
    starved = {
        "choices": [{"message": {"content": "<think>weigh"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 10},
    }
    answer = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 7},
    }
    return starved, answer


@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    ("client", "price"),
    [
        ("openai", "gpt-4o-mini"),
        ("anthropic", "claude-haiku-4-5"),
        # The operator's own model server, at $0: a second $0 charge on one send refuses.
        ("local", cost_accumulator.LOCAL_MODEL_PRICE),
    ],
)
@pytest.mark.parametrize("then", ["answer", "refused", "retried", "starved_again"])
def test_each_billed_reply_of_a_re_sent_call_settles_on_its_own_send(
    monkeypatch: pytest.MonkeyPatch, client: str, price: str, then: str
) -> None:
    # A tool's model call under the answer's tool budget, whose reply reasoning starved:
    # the re-send answers, is refused, or fails once and is retried, the retry's reply
    # answering or starved again. A retry sends the re-send's request, which already has
    # the caller's cap plus the ceiling, so a reply starved again ends the call.
    # Each billed reply settles the send that bought it, so none is refused and a known
    # charge leaves no reservation estimate behind.
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from server.llm import anthropic, openai, traits
    from server.llm.local import LocalLLMClient
    from server.observability import provider_budget

    # A starved reply teaches its model a reserve; this test's alone.
    monkeypatch.setattr(traits, "_TRAITS", {})
    monkeypatch.setattr(settings, "local_llm_base_url", _LOCAL)
    starved, answer = _reasoning_bodies(client)
    replies = [httpx.Response(200, json=starved)]
    if then == "refused":
        replies.append(httpx.Response(400, json={"error": {"message": "bad request"}}))
    elif then == "starved_again":
        replies += [httpx.Response(503), httpx.Response(200, json=starved)]
    else:
        replies += [httpx.Response(503)] if then == "retried" else []
        replies.append(httpx.Response(200, json=answer))
    exporter = InMemorySpanExporter()
    tracer = TracerProvider()
    tracer.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **k: tracer.get_tracer(name))
    make = {
        "openai": lambda: openai.OpenAILLMClient("gpt-4o-mini", api_key="fixture-key"),
        "anthropic": lambda: anthropic.AnthropicLLMClient("claude-haiku-4-5", api_key="k"),
        "local": lambda: LocalLLMClient("qwen3:8b"),
    }[client]

    async def check() -> tuple[provider_budget.Budget, Any, Any, Any]:
        result = None
        async with _hooked(lambda _: replies.pop(0)) as hooked:
            monkeypatch.setattr(anthropic, "_http_client", lambda: hooked)
            monkeypatch.setattr(openai, "_http_client", lambda: hooked)
            raised = pytest.raises(httpx.HTTPStatusError)
            # The answer's own ledger, where a send with no reported usage leaves its
            # reservation as an estimate, and the tool's.
            with cost_accumulator.isolated_op() as answer_ledger:
                with raised if then == "refused" else contextlib.nullcontext():
                    with provider_budget.limited(1) as budget:
                        with cost_accumulator.isolated_op() as tool_ledger:
                            result = await make().complete("s", "u", max_tokens=10)
        return budget, answer_ledger, tool_ledger, result

    budget, answer_ledger, tool_ledger, result = asyncio.run(check())
    assert replies == []
    reported = {
        "answer": [True, True],
        "refused": [True, False],
        "retried": [True, False, True],
        "starved_again": [True, False, True],
    }[then]
    assert [sent.reported for sent in budget.sends] == reported
    assert not budget.refused and budget.unreserved == 0
    billed = [sent for sent in budget.sends if sent.reported]
    # (prompt, output) of each billed reply, in the order the call read them.
    usage = {
        "answer": [(40, 10), (40, 7)],
        "refused": [(40, 10)],
        "retried": [(40, 10), (40, 7)],
        "starved_again": [(40, 10), (40, 10)],
    }[then]
    each = [
        cost_accumulator.turn_cost_usd(price, input_tokens=i, output_tokens=o) for i, o in usage
    ]
    assert [sent.actual for sent in billed] == pytest.approx(each)
    # One ledger row per billed reply, and only a send that reported no usage (the refused
    # or failed re-send) leaves its reservation on the answer's ledger.
    assert tool_ledger.llm_calls == len(billed) and not tool_ledger.cost_estimated
    assert tool_ledger.cost_usd == pytest.approx(sum(each))
    unknown = [sent.reserved for sent in budget.sends if not sent.reported]
    assert answer_ledger.llm_calls == len(unknown)
    assert answer_ledger.cost_usd == pytest.approx(sum(unknown))
    # Each billed reply's request span carries its tokens and its row's cost, also when the
    # call failed.
    priced = [s for s in exporter.get_finished_spans() if "gen_ai.usage.cost" in s.attributes]
    assert [s.attributes["gen_ai.usage.input_tokens"] for s in priced] == [40] * len(billed)
    assert [s.attributes["gen_ai.usage.cost"] for s in priced] == pytest.approx(each)
    # And the call's result counts the tokens of every billed reply.
    if then != "refused":
        assert (result.tokens_in, result.tokens_out) == tuple(map(sum, zip(*usage, strict=True)))
