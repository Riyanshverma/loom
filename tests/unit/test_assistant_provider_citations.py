"""On a route with search results, document reads go to the model as search-result blocks
with citations enabled, and each citation span the provider returns is checked against
the text of the result it points at before the answer shows it: a span that holds is a
document citation through a marker Loom writes from the read, with the read text of the
blocks it cites as its snippet and its quote, which `require_quotes` takes; one that does
not marks that citation unverified. Every other route, and every other read, sends what it
sent before."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.api.models import AskOptions
from server.assistant.app import agent
from server.assistant.app.search_results import (
    BLOCK_MAX_CHARS,
    BLOCK_MIN_CHARS,
    MAX_BLOCKS,
    MAX_RESULTS,
    blocks,
    documents,
    marker,
)
from server.assistant.app.tools import Receipt
from server.assistant.domain.citation_fields import SNIPPET_CHARS
from server.assistant.domain.corrections import REASON_TEXT
from server.core.errors import AssistantUpstreamError
from server.core.quotes import QUOTE_MAX_CHARS
from server.llm import agent as models
from server.llm import agent_http
from server.llm.agent import CitationSpan, SearchResult, ToolCall, Turn
from server.llm.agent_bedrock import converse_body
from server.llm.agent_http import MAX_SPANS, AnthropicStream, anthropic_messages
from server.llm.customer import Customer
from server.settings import settings
from tests.unit import _assistant_script as script

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "assistant_citation_streams.json").read_text("utf-8")
)
HITS: list[dict[str, Any]] = FIXTURE["hits"]
STREAMS: dict[str, list[dict[str, Any]]] = FIXTURE["streams"]
REFUNDS = "[doc:kb://refunds.md § Policy]"
SHIPPING = "[doc:kb://shipping.md § Delivery times]"
NOT_QUOTED = "the cited text is not in what this answer read"
# The model plays one turn: an answer whose span fails its check is kept as it is.
NO_RETRY = AskOptions(citation_retry=False)
REQUIRE_QUOTES = AskOptions(require_quotes=True)


def _search_answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"results": HITS if name == "loom_knowledge_search" else []}


def _answer(
    monkeypatch: pytest.MonkeyPatch, frames: list[dict[str, Any]], **kwargs: Any
) -> tuple[Any, list[Any]]:
    """The refund question answered on a route with search results: the host's search
    reads `HITS`, then the model plays `frames`."""
    return script.run_answer(
        monkeypatch,
        "What is the refund policy?",
        turns=[script.Turn(frames=frames)],
        tools_answer=kwargs.pop("tools_answer", _search_answer),
        search_results=True,
        **kwargs,
    )


def _streamed(events: list[Any]) -> str:
    return "".join(
        choice["delta"].get("content") or ""
        for e in events
        if isinstance(e, dict) and e.get("object") == "chat.completion.chunk"
        for choice in e["choices"]
    )


def _citations(events: list[Any]) -> dict[str, Any]:
    return next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")


def _error(events: list[Any]) -> dict[str, Any]:
    assert "[DONE]" not in events
    assert isinstance(events[-1], dict) and "error" in events[-1], events[-1]
    error: dict[str, Any] = events[-1]["error"]
    return error


def test_a_span_that_holds_is_a_verified_document_citation_with_its_passage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, events = _answer(monkeypatch, STREAMS["valid_span"])
    assert _streamed(events).endswith(f"inspection. {REFUNDS}")
    assert events[-1] == "[DONE]"
    (cited,) = _citations(events)["citations"]
    assert (cited["text"], cited["verified"], cited["title"]) == (REFUNDS, True, "Refunds")
    assert cited["snippet"] == " ".join(HITS[0]["content"].split())[:SNIPPET_CHARS]
    assert answer.support == "supported"
    (span,) = answer.state.spans
    assert span.result is not None and "".join(span.result.blocks) == HITS[0]["content"]


@pytest.mark.parametrize(
    ("scenario", "marked"),
    [("index_points_elsewhere", SHIPPING), ("altered_text", REFUNDS)],
)
def test_a_span_whose_text_its_result_does_not_hold_marks_its_citation_unverified(
    monkeypatch: pytest.MonkeyPatch, scenario: str, marked: str
) -> None:
    # No correction turn: the span's check is the answer's last.
    answer, events = _answer(monkeypatch, STREAMS[scenario], options=NO_RETRY)
    assert _streamed(events).endswith(marked) and events[-1] == "[DONE]"
    (cited,) = _citations(events)["citations"]
    assert (cited["text"], cited["verified"], cited["reason"]) == (marked, False, NOT_QUOTED)
    assert cited["snippet"] == "" and cited["title"] == ""
    assert answer.support == "unsupported"


def test_a_correction_turn_drops_the_spans_of_the_text_it_voids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first text's span fails, so its marker gets a correction turn; the corrected
    text's span for the same marker holds, and only that span judges it."""
    turns = [script.Turn(frames=STREAMS["altered_text"]), script.Turn(frames=STREAMS["valid_span"])]
    answer, events = script.run_answer(
        monkeypatch,
        "What is the refund policy?",
        turns=turns,
        tools_answer=_search_answer,
        search_results=True,
    )
    objects = [e.get("object") for e in events if isinstance(e, dict)]
    assert objects.count("loom.text_retry") == 1 and events[-1] == "[DONE]"
    (cited,) = _citations(events)["citations"]
    assert (cited["text"], cited["verified"]) == (REFUNDS, True)
    assert answer.support == "supported"
    assert len(answer.state.spans) == 1


def test_under_require_quotes_a_span_that_holds_is_its_citations_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The marker a span writes carries no quote of its own: the read text the span cites
    is its quote, so the answer needs no correction turn and keeps its citation."""
    answer, events = _answer(monkeypatch, STREAMS["valid_span"], options=REQUIRE_QUOTES)
    assert events[-1] == "[DONE]" and answer.state.corrections == 0
    (cited,) = _citations(events)["citations"]
    assert (cited["text"], cited["verified"]) == (REFUNDS, True)
    assert cited["quote"] == " ".join(HITS[0]["content"].split())[:QUOTE_MAX_CHARS]
    assert answer.state.quote_checks == {"found": 1}


def test_under_require_quotes_a_span_that_fails_refuses_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = AskOptions(require_quotes=True, citation_retry=False)
    answer, events = _answer(monkeypatch, STREAMS["altered_text"], options=options)
    assert _error(events)["reason"] == "unverified_citation"
    assert answer.state.quote_checks == {"not_found": 1}


def test_a_span_that_names_no_result_of_its_request_adds_an_unverified_citation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, events = _answer(monkeypatch, STREAMS["index_out_of_range"], options=NO_RETRY)
    assert "[doc:" not in _streamed(events)
    (cited,) = _citations(events)["citations"]
    assert (cited["text"], cited["verified"], cited["reason"]) == ("[doc:]", False, NOT_QUOTED)
    assert answer.support == "unsupported"


def test_a_citation_of_another_type_fails_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _, events = _answer(monkeypatch, STREAMS["bad_type"])
    assert _error(events)["reason"] == "model_failed"


def test_more_spans_than_one_turn_holds_fail_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = copy.deepcopy(STREAMS["valid_span"])
    frames[7:8] = [frames[7]] * (MAX_SPANS + 1)
    _, events = _answer(monkeypatch, frames)
    assert _error(events)["reason"] == "model_failed"


def test_a_refused_read_leaves_no_receipt_to_send_as_a_search_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(name: str, arguments: dict[str, Any]) -> dict[str, Any] | Response:
        if name != "loom_knowledge_search":
            return _search_answer(name, arguments)
        result = {"isError": True, "content": [], "structuredContent": {"results": HITS}}
        return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})

    answer, events = _answer(monkeypatch, STREAMS["valid_span"], tools_answer=refused)
    assert _error(events)["reason"] == "tool_failed"
    # The host plan's reads are sent together: the refusal ended the answer, and only the
    # read that answered before it is kept.
    assert [r.op for r in answer.state.receipts] == ["memory.search"]


def test_an_answer_keeps_its_route_when_the_provider_changes_between_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its tool messages carry search results for the route it started on, which no
    other route could send."""

    def switching(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments.get("query") == "refund window":
            monkeypatch.setattr(settings, "assistant_provider", "local")
            monkeypatch.setattr(settings, "assistant_model", "qwen3:8b")
        return _search_answer(name, arguments)

    answer, events = script.run_answer(
        monkeypatch,
        "What is the refund policy?",
        turns=[
            script.Turn(calls=[("loom_knowledge_search", {"query": "refund window"})]),
            script.Turn(frames=STREAMS["valid_span"]),
        ],
        tools_answer=switching,
        search_results=True,
    )
    assert settings.assistant_provider == "local" and events[-1] == "[DONE]"
    assert answer.state.turns == 2
    served = {e["model"] for e in events if isinstance(e, dict) and "model" in e}
    assert served == {"fake-echo-1"}
    (cited,) = _citations(events)["citations"]
    assert (cited["text"], cited["verified"]) == (REFUNDS, True)


def _stream(frames: list[dict[str, Any]], results: list[SearchResult]) -> Turn:
    turn = Turn()
    parser = AnthropicStream(turn, results)
    for frame in frames:
        turn.text += parser.feed(copy.deepcopy(frame))
    parser.finish()
    return turn


def test_the_parser_keeps_a_well_formed_span_that_points_elsewhere_for_the_check() -> None:
    results = documents("knowledge.search", {"results": HITS})[0]
    turn = _stream(STREAMS["index_out_of_range"], results)
    (span,) = turn.citations
    assert (span.result, span.start_block, span.end_block) == (None, 0, 2)
    turn = _stream(STREAMS["valid_span"], results)
    assert turn.citations[0].result == results[0] and turn.text.endswith(REFUNDS)


@pytest.mark.parametrize(
    "citation",
    [
        "not an object",
        {"type": "search_result_location", "cited_text": 3},
        {"type": "search_result_location", "cited_text": "x", "source": "kb://refunds.md"},
        {
            "type": "search_result_location",
            "cited_text": "x",
            "source": "kb://refunds.md",
            "search_result_index": -1,
            "start_block_index": 0,
            "end_block_index": 1,
        },
    ],
)
def test_a_malformed_citation_fails_the_turn(citation: Any) -> None:
    frames = copy.deepcopy(STREAMS["valid_span"])
    frames[7]["delta"]["citation"] = citation
    with pytest.raises(AssistantUpstreamError, match="invalid citation"):
        _stream(frames, [])


def test_a_text_block_that_starts_with_citations_fails_the_turn() -> None:
    frames = copy.deepcopy(STREAMS["valid_span"])
    frames[4]["content_block"]["citations"] = [frames[7]["delta"]["citation"]]
    with pytest.raises(AssistantUpstreamError, match="unsupported content"):
        _stream(frames, [])


def _span(result: SearchResult | None, cited: str, start: int = 0, end: int = 1) -> CitationSpan:
    source = result.source if result else "kb://refunds.md"
    return CitationSpan(result, source, cited, start, end)


def _receipts() -> list[Receipt]:
    return [Receipt("knowledge.search", {}, {"results": HITS}, "host_context", 1)]


def test_a_span_that_holds_gives_its_citation_its_blocks_read_text_as_its_snippet() -> None:
    refunds = documents("knowledge.search", {"results": HITS})[0][0]
    second = refunds.blocks[1]
    (cited,) = script.citations_of(REFUNDS, _receipts(), [_span(refunds, second, 1, 2)])
    assert cited.verified and cited.snippet == " ".join(second.split())[:SNIPPET_CHARS]
    assert cited.quote == " ".join(second.split())[:QUOTE_MAX_CHARS]
    assert not HITS[0]["content"].startswith(cited.snippet)


def test_require_quotes_takes_a_held_span_as_the_quote_its_marker_lacks() -> None:
    refunds = documents("knowledge.search", {"results": HITS})[0][0]
    held = [_span(refunds, refunds.blocks[0])]
    (spanned,) = script.citations_of(REFUNDS, _receipts(), held, require_quotes=True)
    assert spanned.verified and spanned.quote
    (bare,) = script.citations_of(REFUNDS, _receipts(), require_quotes=True)
    assert (bare.verified, bare.reason) == (False, REASON_TEXT["quote_required"])
    altered = [_span(refunds, refunds.blocks[0].replace("30 days", "60 days"))]
    (failed,) = script.citations_of(REFUNDS, _receipts(), altered, require_quotes=True)
    assert (failed.verified, failed.reason, failed.quote) == (False, NOT_QUOTED, "")


def test_a_snippet_never_shows_words_the_provider_added_to_its_quote() -> None:
    refunds = documents("knowledge.search", {"results": HITS})[0][0]
    first = refunds.blocks[0]
    tagged = first.replace("unopened item", "unopened item <even when opened>", 1)
    assert tagged != first
    (cited,) = script.citations_of(REFUNDS, _receipts(), [_span(refunds, tagged)])
    assert cited.verified and cited.snippet == " ".join(first.split())[:SNIPPET_CHARS]
    assert "even when opened" not in cited.snippet


@pytest.mark.parametrize(
    ("source", "start", "end"),
    [("kb://shipping.md", 0, 1), ("kb://refunds.md", 1, 1), ("kb://refunds.md", 0, 3)],
)
def test_a_span_with_another_address_or_a_block_range_outside_its_result_fails(
    source: str, start: int, end: int
) -> None:
    refunds = documents("knowledge.search", {"results": HITS})[0][0]
    span = CitationSpan(refunds, source, refunds.blocks[0], start, end)
    (cited,) = script.citations_of(REFUNDS, _receipts(), [span])
    assert (cited.verified, cited.reason) == (False, NOT_QUOTED)


def test_a_span_check_is_in_addition_to_the_marker_check() -> None:
    ghost = SearchResult("kb://gone.md", "Gone", ("Unread text.",), "[doc:kb://gone.md]")
    (cited,) = script.citations_of(ghost.marker, _receipts(), [_span(ghost, "Unread text.")])
    assert (cited.verified, cited.reason) == (False, "this answer did not read this source")


def _messages(*receipts: Receipt, sends_search_results: bool) -> list[dict[str, Any]]:
    calls = [ToolCall(f"call-{i}", "loom_knowledge_search", "{}") for i in range(len(receipts))]
    messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "refunds?"}]
    agent._append(
        messages, calls, list(receipts), nonce="f1xed", sends_search_results=sends_search_results
    )
    return messages


def _hits(*hits: dict[str, Any]) -> Receipt:
    return Receipt("knowledge.search", {}, {"results": list(hits), "coverage": {}}, "model", 1)


def _anthropic_body(
    monkeypatch: pytest.MonkeyPatch, messages: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[SearchResult]]:
    async def customer() -> Customer:
        return Customer()

    async def bearer(key: str, url: str) -> str:
        return "fixture-key"

    monkeypatch.setattr(agent_http.customer, "require", customer)
    monkeypatch.setattr(agent_http.gateway, "bearer", bearer)
    monkeypatch.setattr(agent_http, "provider_key", lambda _: "fixture-key")
    request = agent_http.HTTPAgentModel("anthropic", "m")._request(messages, [], 100, Turn())
    _url, _headers, body, results = asyncio.run(request)
    return body, results


def test_document_reads_go_as_search_results_with_citations_and_details_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = _messages(_hits(*HITS), _hits(HITS[1]), sends_search_results=True)
    body, results = _anthropic_body(monkeypatch, messages)
    (_question, _calls, answers) = body["messages"]
    assert [b["type"] for b in answers["content"]] == ["tool_result"] * 2 + ["text"] * 2
    first = answers["content"][0]["content"]
    assert [b["type"] for b in first] == ["search_result", "search_result"]
    assert all(b["citations"] == {"enabled": True} for b in first)
    assert ["".join(t["text"] for t in b["content"]) for b in first] == [h["content"] for h in HITS]
    # The provider's index counts every search result of the request, in order.
    assert [r.source for r in results] == [
        "kb://refunds.md",
        "kb://shipping.md",
        "kb://shipping.md",
    ]
    assert results[:2] == messages[3]["search_results"]
    details = answers["content"][2]["text"].removeprefix("Details of result call-0: ")
    sent = json.loads(details)["results"]
    assert [(h["search_result"], "content" in h) for h in sent] == [(0, False), (1, False)]
    assert sent[0]["section"] == "Policy" and json.loads(details)["coverage"] == {}


def test_a_memory_read_keeps_its_text_on_a_route_with_search_results() -> None:
    memory = Receipt("memory.search", {}, {"results": [{"memory_key": "k"}]}, "model", 1)
    messages = _messages(memory, sends_search_results=True)
    assert messages[-1].keys() == {"role", "tool_call_id", "content"}
    (result,) = anthropic_messages(messages, [])[-1]["content"]
    assert result["content"] == messages[-1]["content"]


def test_a_route_without_search_results_sends_what_it_sent_before() -> None:
    assert models.SEARCH_RESULT_PROVIDERS == {"anthropic"}
    plain = _messages(_hits(*HITS), sends_search_results=False)
    assert plain[-1].keys() == {"role", "tool_call_id", "content"}
    marked = _messages(_hits(*HITS), sends_search_results=True)
    assert converse_body(marked, [], 100) == converse_body(plain, [], 100)
    assert anthropic_messages(marked) == anthropic_messages(plain)
    assert agent_http.responses_input(marked) == agent_http.responses_input(plain)


def test_the_context_bound_measures_a_tool_message_by_its_text() -> None:
    plain = _messages(_hits(*HITS), sends_search_results=False)
    marked = _messages(_hits(*HITS), sends_search_results=True)
    assert agent._size(marked, []) == agent._size(plain, [])


def test_blocks_concatenate_to_the_text_and_keep_their_trailing_whitespace() -> None:
    text = HITS[0]["content"]
    assert blocks(text) == (text[: text.index("\n\n") + 2], text[text.index("\n\n") + 2 :])
    paragraphs = "".join(f"Paragraph {i} " + "word " * 80 + "\n\n" for i in range(60))
    long = paragraphs + "x" * (3 * BLOCK_MAX_CHARS) + "\n \n\t"
    cut = blocks(long)
    assert "".join(cut) == long and len(cut) == MAX_BLOCKS
    assert all(BLOCK_MIN_CHARS <= len(b) <= BLOCK_MAX_CHARS for b in cut[:-1])
    assert all(b.strip() for b in cut)
    assert blocks("tiny\n\n\n  last") == ("tiny\n\n\n  last",)
    words = "word " * 1000
    assert all(b.endswith(" ") and len(b) <= BLOCK_MAX_CHARS for b in blocks(words))
    assert [len(b) for b in blocks("x" * 4500)] == [BLOCK_MAX_CHARS, BLOCK_MAX_CHARS, 500]


def test_a_marker_is_written_only_when_it_parses_back_to_its_address_and_section() -> None:
    assert (
        marker("kb://refunds.md", "Policy > Returns") == "[doc:kb://refunds.md § Policy > Returns]"
    )
    assert marker("kb://refunds.md", "") == "[doc:kb://refunds.md]"
    for source, section in [
        ("kb://a]b.md", ""),
        ("kb://a§b.md", ""),
        ("kb://a.md", "Fees]"),
        ("kb://a.md", "Fees, revision 3"),
        (" kb://a.md", ""),
        ("", ""),
    ]:
        assert marker(source, section) is None, (source, section)


def test_a_document_whose_marker_cannot_be_written_stays_in_the_details() -> None:
    hits = [{**HITS[0], "source_uri": "kb://odd]name.md"}, HITS[1], {**HITS[1], "content": " "}]
    sent, details = documents("knowledge.search", {"results": hits})
    assert [r.source for r in sent] == ["kb://shipping.md"]
    shown = json.loads(details)["results"]
    assert [h.get("search_result") for h in shown] == [None, 0, None]
    assert shown[0]["content"] == HITS[0]["content"]


def test_a_search_sends_at_most_its_bound_and_later_hits_keep_their_text() -> None:
    hits = [{**HITS[1], "source_uri": f"kb://doc-{i}.md"} for i in range(MAX_RESULTS + 2)]
    sent, details = documents("knowledge.search", {"results": hits})
    assert len(sent) == MAX_RESULTS
    assert [("content" in h) for h in json.loads(details)["results"][-3:]] == [False, True, True]


def test_a_search_of_memory_and_documents_sends_its_document_hits() -> None:
    memory = {"results": [{"memory_key": "refunds/window", "value": "30 days", "version": 2}]}
    sent, details = documents("search.query", {"memory": memory, "knowledge": {"results": HITS}})
    assert [r.source for r in sent] == [h["source_uri"] for h in HITS]
    shown = json.loads(details)
    # The memory section is left as it came; each sent document's text is its index.
    assert shown["memory"] == memory
    assert [h.get("search_result") for h in shown["knowledge"]["results"]] == [0, 1]
    assert all("content" not in h for h in shown["knowledge"]["results"])
    assert documents("search.query", {"memory": memory}) == ([], "")


def test_a_read_sends_its_document_only_when_found_with_text() -> None:
    found = {"found": True, "source_uri": "kb://refunds.md", "title": None, "content": "Text."}
    (sent,), details = documents("knowledge.get", found)
    assert (sent.title, sent.marker, sent.blocks) == (
        "kb://refunds.md",
        "[doc:kb://refunds.md]",
        ("Text.",),
    )
    assert json.loads(details) == {
        "found": True,
        "source_uri": "kb://refunds.md",
        "title": None,
        "search_result": 0,
    }
    assert documents("knowledge.get", {**found, "found": False}) == ([], "")
    assert documents("memory.get", found) == ([], "")


def test_cited_text_longer_than_a_tool_result_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "assistant_max_tool_result_chars", 1000)
    frames = copy.deepcopy(STREAMS["valid_span"])
    frames[7]["delta"]["citation"]["cited_text"] = "x" * 1001
    with pytest.raises(AssistantUpstreamError, match="invalid citation"):
        _stream(frames, [])
