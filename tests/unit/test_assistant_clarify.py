"""An answer under the `clarify` option may ask which reading of an ambiguous question the
person means, in place of answering: a valid `loom_clarify` call ends it, runs none of
its turn's other calls, and completes with the clarification, support `none`, no
citation or chart, and the outcome `needs_choice`; its text is the question with the
numbered choices. An invalid call is refused for the model to correct. Without the
option the tool is not offered. An answer for a group passes the outbound screen with its
clarification, which is left out once the screen masked anything in it."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.assistant.api.models import AskOptions, AssistantAskOutput, Clarification
from server.assistant.app import agent, clarify
from server.assistant.domain.answer_set import AnswerSet
from server.auth import reach
from server.knowledge.app import outbound_screen
from server.observability import metrics
from tests.unit._assistant_script import (
    NAMESPACE,
    ORG,
    ScriptedModel,
    Turn,
    run_answer,
    whole_response,
)
from tests.unit.test_assistant_outbound_screen import _terms
from tests.unit.test_assistant_sink import GROUP, _search

QUESTION = "Show the errors from last week."
SEARCH = "loom_knowledge_search"
CHOICES: dict[str, Any] = {
    "question": "Which errors do you mean?",
    "choices": [
        {"label": "API errors", "value": "Show the API errors from last week."},
        {"label": "Job errors", "value": "Show the failed jobs from last week."},
        {"label": "Both", "value": "Show the API errors and the failed jobs from last week."},
    ],
    "recommended": 1,
}
# Two sources hold errors, so the question reads two ways.
HITS = [
    {
        "source_uri": "kb://api/errors.md",
        "chunk_idx": 0,
        "section": "Errors",
        "title": "API errors",
        "content": "The API answered 5xx on Monday.",
        "namespace": "",
    },
    {
        "source_uri": "kb://jobs/failures.md",
        "chunk_idx": 0,
        "section": "Failures",
        "title": "Job failures",
        "content": "Two nightly jobs failed on Tuesday.",
        "namespace": "",
    },
]
CLARIFY_ON = AskOptions(clarify=True)


def _tools(sent: list[tuple[str, dict[str, Any]]]):
    """Tool answers that record each call: a document search finds both sources."""

    def answer(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        sent.append((name, arguments))
        return {"results": HITS if name == SEARCH else []}

    return answer


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    turns: list[Turn | str],
    *,
    options: AskOptions = CLARIFY_ON,
    **overrides: Any,
) -> tuple[Any, list[Any], ScriptedModel, list[tuple[str, dict[str, Any]]]]:
    """The streamed answer, its events, its model and the tool calls sent."""
    model = ScriptedModel(turns)
    sent: list[tuple[str, dict[str, Any]]] = []
    answer, events = run_answer(
        monkeypatch,
        QUESTION,
        agent_model=model,
        tools_answer=overrides.pop("tools_answer", _tools(sent)),
        progress=True,
        options=options,
        **overrides,
    )
    return answer, events, model, sent


def _event(events: list[Any], kind: str) -> dict[str, Any]:
    return next(e for e in events if isinstance(e, dict) and e.get("object") == kind)


def _kinds(events: list[Any]) -> list[str]:
    return [
        e if isinstance(e, str) else "error" if "error" in e else str(e.get("object"))
        for e in events
    ]


def test_an_ambiguous_question_ends_with_three_choices_and_reads_nothing_more(monkeypatch):
    clarifying = Turn(calls=[(SEARCH, {"query": "errors last week"}), ("loom_clarify", CHOICES)])
    answer, events, model, sent = _answer(monkeypatch, [clarifying])
    expected = Clarification.model_validate(CHOICES)
    assert answer.clarification == expected
    assert (len(expected.choices), expected.recommended) == (3, 1)
    assert answer.completion.outcome == "needs_choice"
    assert (answer.support, answer.citations, answer.unknown_names) == ("none", [], [])
    assert "".join(answer.text) == clarify.text_of(expected)
    # The host plan's reads are the answer's only ones: the search beside the declaration
    # was never sent, and no model turn followed it.
    assert {r.origin for r in answer.state.receipts} == {"host_context"}
    assert [args.get("query") for name, args in sent if name == SEARCH] == [QUESTION]
    assert len(model.requests) == 1
    # The declaration is no tool call: no step, no `loom.tool` event, nothing counted.
    assert "loom.tool" not in _kinds(events)
    assert all(s.op != clarify.CLARIFY_TOOL for s in answer.state.steps)
    assert answer.state.calls_used == len(answer.state.receipts)
    cited = _event(events, "loom.citations")
    assert cited["clarification"] == expected.model_dump()
    assert (cited["support"], cited["citations"]) == ("none", [])
    assert _event(events, "loom.done")["completion"]["outcome"] == "needs_choice"
    assert events[-1] == "[DONE]"


def test_the_text_is_the_question_and_its_numbered_choices():
    two = Clarification.model_validate({**CHOICES, "choices": CHOICES["choices"][:2]})
    assert clarify.text_of(two) == (
        "Which errors do you mean?\n\n1. API errors\n2. Job errors (recommended)"
    )


def test_the_whole_response_and_assistant_ask_carry_the_clarification(monkeypatch):
    answer, _, _, _ = _answer(monkeypatch, [Turn(calls=[("loom_clarify", CHOICES)])])
    whole = json.loads(whole_response(answer).body)
    assert whole["clarification"] == CHOICES
    assert whole["completion"]["outcome"] == "needs_choice"
    assert whole["choices"][0]["message"]["content"] == clarify.text_of(answer.clarification)
    output = AssistantAskOutput(clarification=answer.clarification)
    assert output.model_dump()["clarification"] == CHOICES


def test_an_answer_carries_a_null_clarification(monkeypatch):
    answer, events, _, _ = _answer(monkeypatch, ["Nothing stored in Loom answers this."])
    assert answer.clarification is None
    assert _event(events, "loom.citations")["clarification"] is None
    assert json.loads(whole_response(answer).body)["clarification"] is None


def test_without_the_option_the_tool_is_not_offered_and_a_call_to_it_ends_the_answer(
    monkeypatch,
):
    answer, events, model, _ = _answer(
        monkeypatch, [Turn(calls=[("loom_clarify", CHOICES)])], options=AskOptions()
    )
    assert clarify.CLARIFY_TOOL not in model.offered[0]
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "tool_outside_plan")
    assert answer.clarification is None


@pytest.mark.parametrize(
    "outside",
    [
        ("loom_memory_delete", {"key": "errors"}),
        (SEARCH, {"query": "errors", "url": "https://example.com"}),
    ],
    ids=["tool-not-offered", "address-argument"],
)
def test_a_call_outside_the_plan_beside_a_valid_declaration_still_ends_the_answer(
    monkeypatch, outside
):
    answer, events, _, sent = _answer(
        monkeypatch, [Turn(calls=[outside, ("loom_clarify", CHOICES)])]
    )
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "tool_outside_plan")
    assert answer.clarification is None
    # Only the host plan's reads were sent.
    assert [args.get("query") for name, args in sent if name == SEARCH] == [QUESTION]


@pytest.mark.parametrize(
    "invalid",
    [
        {**CHOICES, "choices": [*CHOICES["choices"], {"label": "Other", "value": "Other?"}]},
        {**CHOICES, "recommended": 3},
        {**CHOICES, "choices": CHOICES["choices"][:2], "recommended": 2},
        {
            **CHOICES,
            "choices": [CHOICES["choices"][0], {**CHOICES["choices"][1], "label": "api ERRORS"}],
        },
        {
            **CHOICES,
            "choices": [CHOICES["choices"][0], {**CHOICES["choices"][1], "label": " API errors "}],
        },
        {**CHOICES, "question": "   "},
        {**CHOICES, "choices": [{**CHOICES["choices"][0], "value": "\n"}, *CHOICES["choices"][1:]]},
    ],
    ids=[
        "four-choices",
        "recommended-past-the-limit",
        "recommended-past-the-choices",
        "same-label",
        "same-label-but-spaces",
        "blank-question",
        "blank-value",
    ],
)
def test_an_invalid_declaration_is_refused_and_a_valid_one_then_ends_the_answer(
    monkeypatch, invalid
):
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_assistant_recoverable", counted.append)
    turns = [Turn(calls=[("loom_clarify", invalid)]), Turn(calls=[("loom_clarify", CHOICES)])]
    answer, events, model, _ = _answer(monkeypatch, turns)
    assert len(model.requests) == 2
    # The model read the refusal as its call's result: the rule broken, never what it sent.
    refusal = json.loads(model.requests[1][-1]["content"])
    assert refusal["error"]["code"] == "VALIDATION_FAILED"
    assert "API errors" not in refusal["error"]["message"]
    (refused,) = [c for c in answer.state.calls if c.op == clarify.CLARIFY_TOOL]
    assert (refused.outcome, refused.code) == ("recoverable", "VALIDATION_FAILED")
    assert counted == ["VALIDATION_FAILED"]
    # The refused call counts as one call; the declaration that ended the answer, none.
    assert answer.state.calls_used == len(answer.state.receipts) + 1
    assert answer.clarification == Clarification.model_validate(CHOICES)
    assert answer.completion.outcome == "needs_choice"


def test_a_refused_declaration_leaves_the_turns_other_calls_to_run(monkeypatch):
    turns = [
        Turn(calls=[(SEARCH, {"query": "api errors"}), ("loom_clarify", {"question": "Which?"})]),
        "Nothing stored in Loom answers this.",
    ]
    answer, _, _, sent = _answer(monkeypatch, turns)
    assert "api errors" in [args.get("query") for name, args in sent if name == SEARCH]
    assert answer.clarification is None


def test_text_streamed_before_the_declaration_is_voided(monkeypatch):
    mixed = Turn(text="Let me check which errors.", calls=[("loom_clarify", CHOICES)])
    answer, events, _, _ = _answer(monkeypatch, [mixed])
    texts = [
        (i, c["delta"]["content"])
        for i, e in enumerate(events)
        if isinstance(e, dict) and e.get("object") == "chat.completion.chunk"
        for c in e["choices"]
        if c.get("delta", {}).get("content")
    ]
    retry = _kinds(events).index("loom.text_retry")
    (voided_at, voided), (kept_at, kept) = texts
    assert voided_at < retry < kept_at
    assert voided == "Let me check which errors."
    assert kept == clarify.text_of(answer.clarification) == "".join(answer.text)
    assert answer.completion.outcome == "needs_choice"


def test_a_declaration_at_wrap_up_still_ends_the_answer(monkeypatch):
    # The host's two searches and the model's first call take three of four tool calls,
    # so its second call is refused and the answer is asked to finish.
    two = Turn(calls=[(SEARCH, {"query": "api errors"}), ("loom_memory_search", {"query": "jobs"})])
    turns = [two, Turn(calls=[("loom_clarify", CHOICES)])]
    answer, events, _, _ = _answer(monkeypatch, turns, assistant_max_tool_calls=4)
    assert "loom.wrap_up" in _kinds(events)
    assert answer.wrapped_up is True
    assert answer.clarification == Clarification.model_validate(CHOICES)
    assert answer.completion.outcome == "needs_choice"


def test_declarations_refused_after_the_wrap_up_switch_the_tools_off(monkeypatch):
    """Past the wrap-up, a turn of refused declarations counts as a refused turn, whether
    its call is counted or past the tool budget, so two of them switch the tools off."""
    two = Turn(calls=[(SEARCH, {"query": "api errors"}), ("loom_memory_search", {"query": "jobs"})])
    invalid = {**CHOICES, "recommended": 3}
    turns = [
        two,
        Turn(calls=[("loom_clarify", invalid)]),
        Turn(calls=[("loom_clarify", {**invalid, "question": "Which one?"})]),
        "Nothing stored in Loom answers this.",
    ]
    answer, events, _, _ = _answer(monkeypatch, turns, assistant_max_tool_calls=4)
    assert "loom.wrap_up" in _kinds(events)
    assert (answer.state.calls_used, answer.state.refused_turns) == (4, 2)
    assert "".join(answer.text) == "Nothing stored in Loom answers this."
    assert answer.clarification is None


QUERY = "SELECT source, count() AS n FROM docs_errors GROUP BY source ORDER BY source"
QUERY_RESULT = {
    "columns": [{"name": "source", "type": "String"}, {"name": "n", "type": "UInt64"}],
    "rows": [["api", 3], ["jobs", 2]],
    "row_count": 2,
    "sql_digest": "sha256:" + "ab" * 32 + f"/{len(QUERY)}",
    "statement": QUERY,
    "doc_sets": [],
}


def test_a_clarification_carries_no_chart_and_no_chart_left_out(monkeypatch):
    def counted(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        return QUERY_RESULT if name == "loom_insights_query" else {"results": []}

    chart = {"receipt": QUERY_RESULT["sql_digest"], "mark": "bar", "x": "source", "y": "n"}
    turns = [
        Turn(calls=[("loom_insights_query", {"sql": QUERY})]),
        Turn(
            calls=[
                ("loom_chart", {**chart, "title": "Errors per source"}),
                ("loom_chart", {**chart, "y": "missing", "title": "Left out"}),
            ]
        ),
        Turn(calls=[("loom_clarify", CHOICES)]),
    ]
    answer, events, _, _ = _answer(monkeypatch, turns, tools_answer=counted)
    # The answer held a chart and a refused one before it asked.
    assert answer.state.charting is not None and len(answer.state.charting.charts) == 1
    assert (answer.charts, answer.charts_dropped) == ([], [])
    assert "loom.chart" not in _kinds(events)
    assert _event(events, "loom.citations")["charts_dropped"] == []
    assert answer.completion.outcome == "needs_choice"


def test_a_clarification_whose_citation_fails_its_check_refuses_the_answer(monkeypatch):
    cited = {**CHOICES, "question": "Which errors [doc:kb://unread.md]?"}
    _, events, model, _ = _answer(monkeypatch, [Turn(calls=[("loom_clarify", cited)])])
    # No correction turn runs on a clarification.
    assert len(model.requests) == 1
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "unverified_citation")


UNREAD = "The API answered 5xx [doc:kb://unread.md]."


def test_a_correction_turn_may_ask_in_place_of_writing_again(monkeypatch):
    answer, events, model, _ = _answer(
        monkeypatch, [UNREAD, Turn(calls=[("loom_clarify", CHOICES)])]
    )
    assert len(model.requests) == 2
    assert _kinds(events).count("loom.text_retry") == 1
    assert answer.clarification == Clarification.model_validate(CHOICES)
    assert "".join(answer.text) == clarify.text_of(answer.clarification)
    assert answer.completion.outcome == "needs_choice"


def test_a_correction_turn_whose_clarification_fails_its_check_ends_on_the_first_text(
    monkeypatch,
):
    cited = {**CHOICES, "question": "Which errors [doc:kb://unread.md]?"}
    answer, events, model, _ = _answer(monkeypatch, [UNREAD, Turn(calls=[("loom_clarify", cited)])])
    assert len(model.requests) == 2
    # The first text's retry, then the one that voids the correction turn's.
    assert _kinds(events).count("loom.text_retry") == 2
    assert "error" not in _kinds(events)
    assert answer.clarification is None
    assert "".join(answer.text) == UNREAD
    assert _event(events, "loom.citations")["clarification"] is None
    assert answer.completion.outcome != "needs_choice"
    assert answer.state.correction_ended == "unverified_citation"


def test_a_correction_turn_whose_declaration_is_refused_ends_on_the_first_text(monkeypatch):
    # A correction turn reads to fix a citation: a declaration it cannot take is no read.
    refused = Turn(calls=[("loom_clarify", {"question": "Which errors?"})])
    answer, events, model, _ = _answer(monkeypatch, [UNREAD, refused])
    assert len(model.requests) == 2
    assert "error" not in _kinds(events)
    assert (answer.clarification, "".join(answer.text)) == (None, UNREAD)
    assert answer.state.correction_ended == "cannot_finish"


def test_the_descriptor_is_offered_last_with_its_keys_in_order_and_the_same_bytes(
    monkeypatch,
):
    turns = [
        Turn(calls=[(SEARCH, {"query": "api errors"})]),
        Turn(calls=[("loom_clarify", CHOICES)]),
    ]
    _, _, model, _ = _answer(monkeypatch, turns)
    assert [offered[-1] for offered in model.offered] == [clarify.CLARIFY_TOOL] * 2

    def ordered(value: Any) -> bool:
        if isinstance(value, dict):
            return list(value) == sorted(value) and all(map(ordered, value.values()))
        if isinstance(value, list):
            return all(map(ordered, value))
        return True

    first = clarify.descriptor()
    assert ordered(first)
    assert json.dumps(first) == json.dumps(clarify.descriptor())
    assert first["function"]["parameters"] == Clarification.model_json_schema()
    # A copy: changing what an answer was given never changes the next answer's.
    first["function"]["name"] = "changed"
    assert clarify.descriptor()["function"]["name"] == clarify.CLARIFY_TOOL


def test_the_tool_list_without_the_option_is_the_list_with_it_less_the_last(monkeypatch):
    sent: dict[bool, list[dict[str, Any]]] = {}
    size = agent._size
    for on in (True, False):

        def measured(
            messages: list[dict[str, Any]], tools: list[dict[str, Any]], on: bool = on
        ) -> int:
            sent.setdefault(on, tools)
            return size(messages, tools)

        monkeypatch.setattr(agent, "_size", measured)
        run_answer(monkeypatch, QUESTION, turns=["Hello."], options=AskOptions(clarify=on))
    assert sent[True][:-1] == sent[False]
    assert sent[True][-1] == clarify.descriptor()


def _shared(monkeypatch, action: str, term: str) -> tuple[Any, list[Any]]:
    """The clarifying answer written for a group, through the outbound screen, with `term`
    set to `action`."""
    _terms(monkeypatch, action, term)
    outbound_screen.reset_for_tests()
    answer, events, _, _ = _answer(
        monkeypatch,
        [Turn(calls=[("loom_clarify", CHOICES)])],
        tools_answer=_search(GROUP),
        answer_set=AnswerSet(NAMESPACE, (NAMESPACE,), audience=GROUP),
        answer_reach=reach.Reach(org=ORG, audience=reach.parse_audience(GROUP)),
        outbound_screen_enabled=True,
    )
    return answer, events


def test_a_shared_clarification_the_screen_leaves_as_it_was_is_kept(monkeypatch):
    answer, events = _shared(monkeypatch, "redact", "Fridays")
    assert answer.clarification == Clarification.model_validate(CHOICES)
    assert _event(events, "loom.citations")["clarification"] == CHOICES
    assert (answer.support, answer.completion.outcome) == ("none", "needs_choice")


@pytest.mark.parametrize("action", ["redact", "block"])
def test_a_shared_clarification_the_screen_masked_anything_in_is_left_out(monkeypatch, action):
    answer, events = _shared(monkeypatch, action, "API")
    assert answer.clarification is None
    assert _event(events, "loom.citations")["clarification"] is None
    assert "API" not in json.dumps(events)
    assert answer.completion.outcome == "no_answer"
    if action == "redact":
        # Its text, the question and the numbered choices, is sent as screened.
        assert "[removed: term]" in "".join(answer.text)
    else:
        assert (answer.screen_withheld, answer.text) == ("block", [])
