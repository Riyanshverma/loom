"""`assistant_provider_compaction` lets the anthropic provider clear old tool results from
its context; every other route sends its requests as they are. Citations still verify
against Loom's own receipts, a provider citation counted over the search results the
clearing left names the result with its address whose cited blocks hold its quote (with
clearing off, the result at its index), and a repeat of a call from an earlier turn
carries that call's result, which the model may no longer see
(docs/architecture/assistant.md#provider-side-clearing)."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from server.assistant.api.models import AskOptions
from server.llm import agent as model
from server.llm import agent_bedrock, agent_http
from server.llm.customer import Customer
from server.settings import settings
from tests.unit._assistant_script import Turn, run_answer

MESSAGES = [{"role": "system", "content": "rules"}, {"role": "user", "content": "question"}]
BETA = "context-management-2025-06-27"
SEARCH = "loom_memory_search"
# The route that clears (`CLEARING_PROVIDERS`), priced for the answer's reservations.
ANTHROPIC = {
    "assistant_provider": "anthropic",
    "assistant_model": "claude-haiku-4-5",
    "assistant_price_model": "claude-haiku-4-5",
    "assistant_answer_ceiling_usd": 5.0,
}
FREEZE = {"memory_key": "policy/deploy/freeze", "version": 12, "value": "Fridays"}
CITATIONS = json.loads(
    (Path(__file__).parent / "fixtures" / "assistant_citation_streams.json").read_text("utf-8")
)
REFUNDS_HIT, SHIPPING_HIT = CITATIONS["hits"]
# The whole shipping page a read returns: the search hit's section and one after it.
INTERNATIONAL = "International orders arrive within ten to fifteen business days."
SHIPPING_PAGE = {
    "found": True,
    "source_uri": SHIPPING_HIT["source_uri"],
    "title": SHIPPING_HIT["title"],
    "content": f"{SHIPPING_HIT['content']}\n\n{INTERNATIONAL}",
}


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def customer() -> Customer:
        return Customer()

    async def bearer(key: str, url: str) -> str:
        return "fixture-key"

    monkeypatch.setattr(agent_http.customer, "require", customer)
    monkeypatch.setattr(agent_http.gateway, "bearer", bearer)
    monkeypatch.setattr(agent_http, "provider_key", lambda _: "fixture-key")
    monkeypatch.setattr(agent_bedrock.customer, "require", customer)
    monkeypatch.setattr(type(settings), "gateway_required", lambda _: False)


def _request(provider: str, *, clear: bool) -> tuple[dict[str, str], dict[str, Any]]:
    """The headers and body of one turn's request on `provider`'s HTTP route."""
    turn = model.Turn(clear_tool_results=clear)

    async def built() -> tuple[dict[str, str], dict[str, Any]]:
        _, headers, body, _ = await agent_http.HTTPAgentModel(provider, "m")._request(
            MESSAGES, [], 100, turn
        )
        return headers, body

    return asyncio.run(built())


class _Signed(Exception):
    """Stops a Converse request once it is built."""


def _converse(monkeypatch: pytest.MonkeyPatch, *, clear: bool) -> dict[str, Any]:
    """The Converse payload of one bedrock turn, captured before it is signed."""
    payloads: list[dict[str, Any]] = []

    async def signed(payload: dict[str, Any], headers: dict[str, str]) -> Any:
        payloads.append(payload)
        raise _Signed

    monkeypatch.setattr(agent_bedrock, "_signed_request", signed)

    async def sent() -> None:
        stream = agent_bedrock.BedrockAgentModel("bedrock:fixture-profile").stream(
            MESSAGES, [], 100, model.Turn(clear_tool_results=clear)
        )
        with pytest.raises(_Signed):
            await anext(stream)

    asyncio.run(sent())
    (payload,) = payloads
    return payload


def test_clearing_is_off_by_default() -> None:
    assert settings.assistant_provider_compaction is False
    headers, body = _request("anthropic", clear=False)
    assert "context_management" not in body and "anthropic-beta" not in headers


def _clearing(trigger: int) -> dict[str, Any]:
    trigger_at = {"type": "input_tokens", "value": trigger}
    return {"edits": [{"type": "clear_tool_uses_20250919", "trigger": trigger_at}]}


def test_the_anthropic_route_asks_the_provider_to_clear_old_tool_results() -> None:
    headers, body = _request("anthropic", clear=True)
    # An eighth of the default 100,000-byte context bound: the provider's own default
    # trigger lies past every request that bound admits.
    assert body["context_management"] == _clearing(12_500)
    assert headers["anthropic-beta"] == BETA


def test_clearing_starts_at_an_eighth_of_the_context_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "assistant_max_context_bytes", 400_000)
    _, body = _request("anthropic", clear=True)
    assert body["context_management"] == _clearing(50_000)


@pytest.mark.parametrize("provider", ["openai", "local"])
def test_every_other_http_route_sends_its_request_as_it_is(provider: str) -> None:
    assert _request(provider, clear=True) == _request(provider, clear=False)


def test_the_bedrock_route_sends_its_request_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    on, off = _converse(monkeypatch, clear=True), _converse(monkeypatch, clear=False)
    assert on == off and "context_management" not in on


def _cited(monkeypatch: pytest.MonkeyPatch, *, clearing: bool) -> Any:
    """Four turns on the anthropic route: a search that finds the freeze policy, another,
    the first again, then an answer citing what the first found."""

    def answer(_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"results": [FREEZE] if arguments["query"].casefold() == "freeze" else []}

    return run_answer(
        monkeypatch,
        "hi",
        turns=[
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            Turn(calls=[(SEARCH, {"query": "rollback"})]),
            Turn(calls=[(SEARCH, {"query": "Freeze"})]),
            "Deploys freeze on Fridays [memory:policy/deploy/freeze@v12].",
        ],
        tools_answer=answer,
        **ANTHROPIC,
        assistant_provider_compaction=clearing,
    )


def test_with_clearing_on_a_citation_still_verifies_against_loom_s_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, _ = _cited(monkeypatch, clearing=True)
    (cited,) = answer.citations
    assert cited.verified and answer.support == "supported"
    # The repeat carries what the call it repeats returned, unsent.
    repeat = answer.state.calls[-1]
    assert (repeat.outcome, repeat.receipt) == ("repeat", None)
    assert repeat.result == {"repeat_of": "call-1-0", "result": {"results": [FREEZE]}}


def test_a_repeat_of_a_call_of_the_same_turn_names_the_call_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call it repeats is not yet kept when the turn's calls are checked, and its
    result goes to the model in the same turn as the repeat."""
    answer, _ = run_answer(
        monkeypatch,
        "hi",
        turns=[
            Turn(calls=[(SEARCH, {"query": "freeze"}), (SEARCH, {"query": "Freeze"})]),
            "Nothing stored in Loom answers this.",
        ],
        **ANTHROPIC,
        assistant_provider_compaction=True,
    )
    first, repeat = answer.state.calls[-2:]
    assert (first.call_id, first.outcome) == ("call-1-0", "ok")
    assert (repeat.outcome, repeat.result) == ("repeat", {"repeat_of": "call-1-0"})


@pytest.mark.parametrize(("clearing", "provider"), [(False, "anthropic"), (True, "openai")])
def test_without_clearing_a_repeat_names_the_call_alone(
    monkeypatch: pytest.MonkeyPatch, clearing: bool, provider: str
) -> None:
    answer, _ = run_answer(
        monkeypatch,
        "hi",
        turns=[
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            "Nothing stored in Loom answers this.",
        ],
        assistant_provider=provider,
        assistant_model="claude-haiku-4-5" if provider == "anthropic" else "gpt-4o-mini",
        assistant_price_model="claude-haiku-4-5" if provider == "anthropic" else "gpt-4o-mini",
        assistant_answer_ceiling_usd=5.0,
        assistant_provider_compaction=clearing,
    )
    assert answer.state.calls[-1].result == {"repeat_of": "call-1-0"}


def _citing(index: int, source: str, cited: str) -> list[dict[str, Any]]:
    """A text turn whose one citation names search result `index` at `source`, quoting
    `cited` from its first block."""
    frames: list[dict[str, Any]] = copy.deepcopy(CITATIONS["streams"]["valid_span"])
    (span,) = (
        f["delta"]["citation"]
        for f in frames
        if f.get("delta", {}).get("type") == "citations_delta"
    )
    span.update(
        search_result_index=index,
        source=source,
        cited_text=cited,
        start_block_index=0,
        end_block_index=1,
    )
    return frames


def _result(name: str) -> model.SearchResult:
    return model.SearchResult(f"kb://{name}.md", name, (f"{name} text",), f"[doc:kb://{name}.md]")


def _parsed(
    results: list[model.SearchResult],
    index: int,
    source: str,
    cited: str = "shipping text",
    *,
    clearing: bool = True,
) -> model.Turn:
    """A text turn citing as `_citing` says, parsed against `results` on a request that
    let the provider clear old tool results unless `clearing` is off."""
    turn = model.Turn(clear_tool_results=clearing)
    parser = agent_http.AnthropicStream(turn, results)
    for frame in _citing(index, source, cited):
        turn.text += parser.feed(frame)
    parser.finish()
    return turn


@pytest.mark.parametrize("index", [2, 0], ids=["over-the-request", "over-what-clearing-left"])
def test_a_span_names_the_result_with_its_address_however_the_provider_counted(
    index: int,
) -> None:
    """Whether the provider counts the request's search results or those its clearing of
    the two oldest left, the span names the result with its address."""
    results = [_result("refunds"), _result("returns"), _result("shipping")]
    turn = _parsed(results, index, "kb://shipping.md")
    (span,) = turn.citations
    assert span.result is results[2]
    assert turn.text.endswith(" [doc:kb://shipping.md]")


def test_a_span_never_names_a_result_before_its_index() -> None:
    """Clearing only lowers an index: an earlier result with the span's address is not the
    one it cites, and the result at its index then fails the check."""
    results = [_result("shipping"), _result("refunds")]
    (span,) = _parsed(results, 1, "kb://shipping.md").citations
    assert span.result is results[1]


# A search hit of the shipping page and a later read of the whole page, one address.
HIT = model.SearchResult("kb://shipping.md", "shipping", ("ships in two days",), "[hit]")
PAGE = model.SearchResult("kb://shipping.md", "shipping", ("whole page text",), "[page]")


def test_a_span_names_the_result_of_its_address_whose_blocks_hold_its_quote() -> None:
    """A cleared read of the span's address can stand at its index: of the results with
    that address, the span names the one that holds what it quotes."""
    turn = _parsed([HIT, PAGE], 0, "kb://shipping.md", "Whole  PAGE text")
    (span,) = turn.citations
    assert span.result is PAGE
    assert turn.text.endswith(" [page]")


def test_a_span_whose_quote_no_result_holds_names_the_first_of_its_address() -> None:
    (span,) = _parsed([HIT, PAGE], 0, "kb://shipping.md", "returns text").citations
    assert span.result is HIT


def test_without_clearing_a_span_names_the_result_at_its_index() -> None:
    """The provider counts the request's search results: neither a later read of the
    span's address that holds its quote nor a later result with its address is named, and
    the result at its index then fails the check."""
    (span,) = _parsed(
        [HIT, PAGE], 0, "kb://shipping.md", "whole page text", clearing=False
    ).citations
    assert span.result is HIT
    results = [_result("refunds"), _result("shipping")]
    (span,) = _parsed(results, 0, "kb://shipping.md", clearing=False).citations
    assert span.result is results[0]


def test_a_citation_the_provider_numbered_after_a_clear_still_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host's search read the refund policy and the model's the delivery times; once
    the provider cleared the host's result, it numbers the delivery times 0."""

    def found(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name != "loom_knowledge_search":
            return {"results": []}
        shipping = arguments.get("query") == "delivery times"
        return {"results": [SHIPPING_HIT if shipping else REFUNDS_HIT]}

    answer, _ = run_answer(
        monkeypatch,
        "What is the refund policy?",
        turns=[
            Turn(calls=[("loom_knowledge_search", {"query": "delivery times"})]),
            Turn(frames=_citing(0, SHIPPING_HIT["source_uri"], SHIPPING_HIT["content"])),
        ],
        tools_answer=found,
        assistant_provider_compaction=True,
        **ANTHROPIC,
    )
    (cited,) = answer.citations
    assert (cited.text, cited.verified) == ("[doc:kb://shipping.md § Delivery times]", True)
    assert answer.support == "supported"


@pytest.mark.parametrize(
    ("clearing", "index", "marker", "verified"),
    [
        (True, 0, "[doc:kb://shipping.md]", True),
        (False, 1, "[doc:kb://shipping.md]", True),
        (False, 0, "[doc:kb://shipping.md § Delivery times]", False),
    ],
    ids=["numbered-after-the-clear", "numbered-over-the-request", "the-hit-without-clearing"],
)
def test_a_read_cited_after_a_search_hit_of_its_address_verifies_where_its_index_is_its_own(
    monkeypatch: pytest.MonkeyPatch, clearing: bool, index: int, marker: str, verified: bool
) -> None:
    """The host's search found the shipping page's delivery times and the model read the
    whole page. Once the provider cleared the host's result, it numbers the read 0, where
    the hit stood, and the citation names the read, whose text holds the quote. With no
    clearing the read is 1 and 0 is the hit, which does not hold it."""

    def found(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "loom_fetch":
            return SHIPPING_PAGE
        return {"results": [SHIPPING_HIT] if name == "loom_knowledge_search" else []}

    answer, _ = run_answer(
        monkeypatch,
        "How long does shipping take?",
        turns=[
            Turn(calls=[("loom_fetch", {"source_uri": SHIPPING_HIT["source_uri"]})]),
            Turn(frames=_citing(index, SHIPPING_HIT["source_uri"], INTERNATIONAL)),
        ],
        tools_answer=found,
        # A citation that fails its check stays in the one text the model writes.
        options=AskOptions(citation_retry=False),
        assistant_provider_compaction=clearing,
        **ANTHROPIC,
    )
    (cited,) = answer.citations
    assert (cited.text, cited.verified) == (marker, verified)
    assert answer.support == ("supported" if verified else "unsupported")
