"""A chat-completions server the operator runs (Ollama, llama.cpp's server, vLLM).

The request and reply are OpenAI's chat-completions shape, so this is the OpenAI client
speaking chat completions to the saved root or `LOOM_LOCAL_LLM_BASE_URL`, sending no key.
Off the inference gateway the ledger prices every call as `local`, at no cost.
Behind a gateway it uses the served model's price because the gateway may bill.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from server.clients._http import KEY_HEADERS
from server.core.errors import ModelEndpointInsecure
from server.llm import customer, endpoint_posture, gateway, traits
from server.llm.billing import Billed
from server.llm.chat_completions import ChatCompletions
from server.llm.openai import Call, OpenAILLMClient, Reply, Wire
from server.observability.cost_accumulator import LOCAL_MODEL_PRICE
from server.settings import settings
from server.settings.catalog import url_host

if TYPE_CHECKING:
    from server.observability.genai import ProviderCall


def is_free_local_server(base_url: str | None = None) -> bool:
    """Whether a `local` call goes to a server the operator runs for nothing: Loom sends
    it no credential (no workload token, no userinfo in LOOM_LOCAL_LLM_BASE_URL, which
    httpx would send as Basic auth), names no customer for a gateway to meter by
    (LOOM_INFERENCE_CUSTOMER_HEADER), and LOOM_INFERENCE_GATEWAY_HOSTS does not list its
    host. A Chat-Completions-only gateway reached through `local` bills per token. A
    credential added outside Loom (mesh mTLS, an egress proxy that injects a key) is the
    operator's to declare, with LOOM_ASSISTANT_PRICE_MODEL."""
    try:
        url = httpx.URL(settings.local_llm_base_url if base_url is None else base_url)
    except httpx.InvalidURL:
        return False
    return (
        not gateway.keyless()
        and not url.userinfo
        and not settings.inference_customer_header
        and url_host(url) not in settings.gateway_hosts()
    )


def is_free_local_request(request: httpx.Request) -> bool:
    """Whether `request` is a call to the free local model: while `is_free_local_server`
    holds, it goes to the Chat Completions path under a configured local root (scheme,
    host, port and path) and carries no credential, in a header or as userinfo. A keyed
    call to that address is another provider's on a shared router, and an embeddings call
    there reports no usage to settle a $0 reservation. Keyed on the request, never on the
    model its body names."""
    url = request.url
    if url.userinfo or any(name in request.headers for name in ("authorization", *KEY_HEADERS)):
        return False
    # Ask AI and the dashboard's model jobs can use different local servers.
    for root in {settings.local_llm_base_url, settings.local_llm_root()}:
        if not is_free_local_server(root):
            continue
        base = httpx.URL(root)
        if (url.scheme, url_host(url), url.port) != (base.scheme, url_host(base), base.port):
            continue
        if url.path.rstrip("/") == base.path.rstrip("/") + "/chat/completions":
            return True
    return False


class LocalLLMClient(OpenAILLMClient):
    provider = "local"
    _source = "local:chat"
    # Ollama ignores max_completion_tokens without refusing it, so the cap goes as
    # max_tokens, which every chat-completions server reads.
    _wire: Wire = ChatCompletions(cap_name="max_tokens")
    _needs_key = False

    def __init__(self, model: str, *, base_url: str | None = None) -> None:
        super().__init__(model)
        # A connection check targets the proposed root without changing live calls.
        self._base_url = base_url
        self._traits_root = ""
        self._learned: dict[str, traits.Traits] = {}

    @property
    def _price_model(self) -> str:
        return LOCAL_MODEL_PRICE if is_free_local_server(self._root()) else super()._price_model

    def _root(self) -> str:
        return self._base_url if self._base_url is not None else settings.local_llm_root()

    async def _send(
        self, call: Call, who: customer.Customer, gen: ProviderCall, billed: Billed
    ) -> Reply:
        root = self._root()
        if (
            self._base_url or settings._dashboard_local_llm_root
        ) and not settings.local_llm_allowed(root):
            raise ModelEndpointInsecure(
                "The local LLM host needs a reason in LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED",
                hold_s=endpoint_posture.HOLD_S,
            )
        # The URL can change while this client stays cached. Leave in-flight
        # calls with the limits their own server taught them.
        if root != self._traits_root:
            self._traits_root, self._learned = root, {}
        with traits.local_traits(self._learned):
            return await super()._send(call, who, gen, billed)

    async def _headers(self, url: str) -> dict[str, str]:
        # No key of its own: behind an inference gateway the workload's token, which
        # also refuses a host off the gateway; otherwise no bearer at all.
        bearer = await gateway.bearer("", url)
        return {"Authorization": f"Bearer {bearer}"} if bearer else {}
