"""A refusal of an answer's tool call that the model can correct comes back to it as the
call's result, Loom's code and message alone; any other ends the answer under fixed
text (docs/architecture/assistant.md#recoverable-results)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pydantic
import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.api.models import AskOptions
from server.assistant.app import ledger_facts, outcomes, tools
from server.assistant.domain.recoverable import MESSAGE_MAX, Recoverable, classify
from server.core.errors import (
    AssistantUpstreamError,
    AuthInsufficientError,
    DateRangeEmptyError,
    DocSetRefusedError,
    LoomServerError,
    RateLimitedError,
    ValidationError,
)
from server.core.read_envelope import LegCoverage
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis, doc_sets
from server.insights.domain import analysis as boundary
from server.knowledge.domain.date_range import date_range
from server.llm.customer import ModelCallsDisabled
from server.observability import metrics
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport._common import validation_errors
from server.transport.arg_feedback import feedback, tool_error
from server.transport.mcp_refusals import classify_tool_errors, refusal_body, refusal_text
from tests.unit._assistant_script import Turn, run_answer, tool_call, unlabelled

SEARCH = "loom_knowledge_search"
QUERY = "loom_insights_query"
SECRET = "acme-internal-7f3a"
# The catalogue of a namespace with a document source: the answer runs in corpus mode,
# offered `search.query` as `loom_search`.
CATALOGUE = {"sources": [{"type": "source", "name": "wiki", "kind": "web"}], "truncated": False}


@pytest.mark.parametrize(
    ("body", "text", "expected"),
    [
        (
            {"code": "VALIDATION_FAILED", "category": "input", "message": "until is before since"},
            "",
            Recoverable("VALIDATION_FAILED", "until is before since"),
        ),
        # Without a message of its own the tool's text says it, whitespace collapsed.
        (
            {"code": "BAD_REQUEST", "category": "input"},
            "the  cursor\nis not this search's",
            Recoverable("BAD_REQUEST", "the cursor is not this search's"),
        ),
        # Without a category, the class of its code and status.
        (
            {"code": "RESOURCE_NOT_FOUND", "status": 404, "message": "no such page"},
            "",
            Recoverable("RESOURCE_NOT_FOUND", "no such page"),
        ),
        (
            {"abstain_code": "page_expired", "message": "run the search again"},
            "",
            Recoverable("PAGE_EXPIRED", "run the search again"),
        ),
        ({"code": "AUTH_INSUFFICIENT", "category": "auth", "message": "no"}, "", None),
        ({"code": "AUTH_INSUFFICIENT", "status": 403}, "", None),
        ({"code": "RATE_LIMITED", "status": 429}, "", None),
        ({"code": "BACKEND_UNAVAILABLE", "category": "dependency"}, "", None),
        # A body that says neither its category nor its status ends the answer.
        ({"code": "INTERNAL_ERROR"}, "", None),
        # Only a code Loom answers with is ever shown or counted.
        ({"code": "not a code", "category": "input"}, "", None),
        ({"code": 422, "category": "input"}, "", None),
        ({"category": "input", "message": "no code"}, "", None),
        (None, "anything", None),
    ],
)
def test_only_an_input_refusal_is_recoverable(
    body: dict[str, Any] | None, text: str, expected: Recoverable | None
) -> None:
    assert classify(body, text) == expected


@pytest.mark.parametrize(
    ("code", "state"),
    [
        ("RATE_LIMITED", "rate_limited"),
        ("SERVER_BUSY", "rate_limited"),
        ("OVERLOADED", "unavailable"),
    ],
)
def test_a_live_request_refused_for_load_is_shown_with_its_wait_and_leg(
    code: str, state: str
) -> None:
    body = {"code": code, "status": 429, "message": SECRET, "retry_after_s": 1.2}
    got = classify(body, SECRET, op="live.query")
    assert got is not None and got.code == code and got.retry_after_s == 2
    # The wait rounds up to whole seconds, and the answer's coverage names the leg.
    assert got.leg == LegCoverage(leg="live", state=state, reason=code, retry_after_s=2)
    assert got.result()["error"]["retry_after_s"] == 2 and SECRET not in json.dumps(got.result())
    # Any other op's refusal for load ends the answer.
    assert classify(body, SECRET) is None
    # A wait that is not a number of seconds is left out.
    for wait in (True, -1, "soon"):
        unset = classify({**body, "retry_after_s": wait}, "", op="live.query")
        assert unset is not None and unset.retry_after_s is None and unset.leg is not None
        assert unset.leg.retry_after_s is None


def test_the_model_reads_the_code_and_message_alone() -> None:
    body = {
        "code": "VALIDATION_FAILED",
        "category": "input",
        "message": "x" * (MESSAGE_MAX + 50),
        "detail": SECRET,
        "statement": f"SELECT {SECRET}",
    }
    got = classify(body, SECRET)
    assert got is not None
    result = got.result()
    assert list(result) == ["error"] and set(result["error"]) == {"code", "message"}
    assert len(result["error"]["message"]) == MESSAGE_MAX
    assert result["error"]["message"].endswith("…")
    assert SECRET not in json.dumps(result)


def _replying(monkeypatch: pytest.MonkeyPatch, reply: tools.Reply) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> tools.Reply:
        sent.append(args)
        return reply

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    return sent


@pytest.mark.parametrize(
    ("body", "error", "reason"),
    [
        (
            {"code": "AUTH_INSUFFICIENT", "category": "auth", "message": SECRET},
            AuthInsufficientError,
            "subject_refused",
        ),
        ({"code": "MODEL_CALLS_DISABLED", "message": SECRET}, ModelCallsDisabled, None),
        ({"code": "INTERNAL_ERROR", "message": SECRET}, AssistantUpstreamError, "tool_failed"),
        (
            {"code": "BACKEND_UNAVAILABLE", "category": "dependency", "message": SECRET},
            AssistantUpstreamError,
            "tool_failed",
        ),
    ],
)
def test_a_refusal_the_model_cannot_correct_ends_the_answer_under_fixed_text(
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
    error: type[LoomServerError],
    reason: str | None,
) -> None:
    _replying(monkeypatch, tools.Refusal(body, SECRET))
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    with pytest.raises(error) as ended:
        asyncio.run(tool_call(native, SEARCH, {"query": "q"}, origin="model_tool"))
    assert ended.value.extra.get("reason") == reason
    assert SECRET not in str(ended.value) and SECRET not in json.dumps(ended.value.extra)


def test_a_rate_limited_call_ends_the_answer_with_its_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Loom 429 ends the answer `RATE_LIMITED` with its wait and no reason: the client
    reads it as `rate_limited`, and the refusal counter's label is `none`."""
    _replying(monkeypatch, tools.Refusal({"code": "RATE_LIMITED", "retry_after_s": 7}, ""))
    refusals: list[str] = []
    monkeypatch.setattr(metrics, "record_assistant_refusal", refusals.append)
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    with pytest.raises(RateLimitedError) as ended:
        asyncio.run(tool_call(native, SEARCH, {"query": "q"}, origin="model_tool"))
    assert ended.value.extra["retry_after_s"] == 7 and "reason" not in ended.value.extra
    detail = outcomes.with_outcome(ended.value.to_detail(), ended.value.status_code)
    assert (detail["code"], detail["outcome"], refusals) == (
        "RATE_LIMITED",
        "rate_limited",
        ["none"],
    )


def test_a_recoverable_call_counts_against_the_tool_budget_and_leaves_no_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"code": "VALIDATION_FAILED", "category": "input", "message": "until is before since"}
    _replying(monkeypatch, tools.Refusal(body, ""))
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_assistant_recoverable", counted.append)
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    refused = asyncio.run(tool_call(native, SEARCH, {"query": "q"}, origin="model_tool"))
    assert (refused.outcome, refused.receipt) == ("recoverable", None)
    assert refused.result == {"error": {"code": "VALIDATION_FAILED", "message": body["message"]}}
    assert (native.calls_used, native.receipts, counted) == (1, [], ["VALIDATION_FAILED"])


def test_an_argument_the_tool_does_not_offer_ends_the_answer_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An input outside the tool's schema is outside the answer's plan, as copied text may
    name one: nothing is sent or counted, and the answer ends under fixed text."""
    sent = _replying(monkeypatch, {"results": []})
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    with pytest.raises(AssistantUpstreamError) as ended:
        asyncio.run(
            tool_call(native, SEARCH, {"query": "q", "rerank_model": SECRET}, origin="model_tool")
        )
    assert (ended.value.extra["reason"], sent, native.calls_used) == ("tool_outside_plan", [], 0)
    assert SECRET not in str(ended.value)


def _transported(result: dict[str, Any]) -> dict[str, Any]:
    """An MCP refusal as the transport sends it: its body with the class of its code."""
    return classify_tool_errors({"jsonrpc": "2.0", "id": 1, "result": result})["result"]


def _handler_refusal(e: LoomServerError, **extra: Any) -> dict[str, Any]:
    """The MCP result for a handler's refusal `e`, with `extra` fields on its body."""
    body = refusal_body(e)
    assert body is not None
    body |= extra
    text = [{"type": "text", "text": refusal_text(body)}]
    return _transported({"isError": True, "content": text, "structuredContent": body})


def _invalid(op: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The MCP result for a call whose `arguments` fail `op`'s input model."""
    operation = OPERATIONS_BY_NAME[op]
    with pytest.raises(pydantic.ValidationError) as failed:
        operation.input_model.model_validate(
            {"org": "acme", "namespace": "acme-handbook", **arguments}
        )
    told = feedback(operation, arguments, validation_errors(failed.value))
    return _transported(tool_error(*told))


def _empty_range(**extra: Any) -> dict[str, Any]:
    """The refusal of a window that ends before it starts."""
    with pytest.raises(DateRangeEmptyError) as refused:
        date_range(datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC))
    return _handler_refusal(refused.value, **extra)


def _refusing(tool: str, refused: dict[str, Any], result: dict[str, Any]) -> Any:
    """Tool answers: the MCP refusal `result` for a call of `tool` sent with the arguments
    `refused`, nothing found for any other call."""

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any] | Response:
        if name == tool and all(args.get(k) == v for k, v in refused.items()):
            return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})
        if name == "loom_search":
            return {"memory": {"results": []}, "knowledge": {"results": []}}
        return {"results": []}

    return answer


def test_the_model_corrects_a_refused_argument_and_the_answer_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = {"query": "freeze", "since": "2026-02-01T00:00:00Z", "until": "2026-01-01T00:00:00Z"}
    refusal = _empty_range(detail=SECRET)
    message = refusal["structuredContent"]["message"]
    answer, events = run_answer(
        monkeypatch,
        "When did deploys freeze?",
        turns=[
            Turn(calls=[(SEARCH, window)]),
            Turn(calls=[(SEARCH, {**window, "until": "2026-03-01T00:00:00Z"})]),
            "Nothing stored in Loom answers this.",
        ],
        tools_answer=_refusing(SEARCH, window, refusal),
        progress=True,
    )
    tools_seen = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.tool"]
    assert [e["outcome"] for e in tools_seen] == ["recoverable", "ok"]
    assert answer.state is not None
    refused = answer.state.calls[2]
    assert refused.result == {"error": {"code": "DATE_RANGE_EMPTY", "message": message}}
    assert SECRET not in json.dumps([c.result for c in answer.state.calls])
    # The refused call was counted, and its step shows it failed.
    completion = next(e["completion"] for e in events if isinstance(e, dict) and "completion" in e)
    assert completion["tool_calls"] == 4
    assert [s.ok for s in answer.state.steps if s.origin == "model_tool"] == [False, True]
    assert ledger_facts.facts(answer.state)["recoverable_codes"] == "DATE_RANGE_EMPTY:1"


_UNSUPPLIED = {"sql": "SELECT count() FROM docs_refunds", "doc_sets": {"returns": {}}}
_EMPTY_WINDOW = {
    "query": "refunds",
    "since": "2026-02-01T00:00:00Z",
    "until": "2026-01-01T00:00:00Z",
}
_LONG_LITERAL = {"query": "refunds", "contains": "x" * 201}


def _doc_set_unsupplied() -> dict[str, Any]:
    """The refusal of a statement that reads a document set the call does not name."""
    call = InsightsQueryInput.model_validate(
        {"org": "acme", "namespace": "acme-handbook", **_UNSUPPLIED}
    )
    with pytest.raises(DocSetRefusedError) as refused:
        doc_sets.checked(call)
    assert refused.value.extra["reason"] == "doc_set_unsupplied"
    return _handler_refusal(refused.value)


@pytest.mark.parametrize(
    ("tool", "args", "refusal", "code"),
    [
        (QUERY, _UNSUPPLIED, _doc_set_unsupplied, "VALIDATION_FAILED"),
        ("loom_search", _EMPTY_WINDOW, _empty_range, "DATE_RANGE_EMPTY"),
        (
            "loom_search",
            _LONG_LITERAL,
            lambda: _invalid("search.query", _LONG_LITERAL),
            "VALIDATION_FAILED",
        ),
    ],
    ids=["document set unsupplied", "date range empty", "literal past its bound"],
)
def test_an_argument_the_op_refuses_comes_back_to_the_model_as_one_call(
    monkeypatch: pytest.MonkeyPatch, tool: str, args: dict[str, Any], refusal: Any, code: str
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    answer, events = run_answer(
        monkeypatch,
        "How many refunds were filed?",
        turns=[Turn(calls=[(tool, args)]), "Nothing stored in Loom answers this."],
        tools_answer=_refusing(tool, args, refusal()),
        reads=lambda _op, _body: CATALOGUE,
    )
    assert answer.state is not None and answer.state.corpus
    planned = [c for c in answer.state.calls if c.origin == "host_context"]
    (refused,) = [c for c in answer.state.calls if c.origin == "model_tool"]
    assert (refused.outcome, refused.code, refused.receipt) == ("recoverable", code, None)
    assert set(refused.result["error"]) == {"code", "message"}
    assert answer.state.calls_used == len(planned) + 1
    assert events[-1] == "[DONE]"


def test_a_statement_the_database_refused_is_corrected_and_its_result_cited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model reads the database's own refusal of a column the table lacks, runs the
    corrected statement, and a citation of that statement verifies."""
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    # Loaded before any statement runs, as `load_secrets` loads it.
    monkeypatch.setattr(analysis, "_setting_names", boundary.SettingNames("SQL_"))
    wrong = "SELECT owner, count() FROM documents GROUP BY owner"
    right = "SELECT source, count() FROM documents GROUP BY source"
    refused = analysis._refusal(
        Exception(
            f"Code: 47. DB::Exception: Unknown expression identifier `owner` in scope {wrong}. "
            "(UNKNOWN_IDENTIFIER) (version 25.3.1.1)"
        )
    )
    assert refused is not None
    refusal = _handler_refusal(refused)
    rows = {
        "columns": [{"name": "source", "type": "String"}, {"name": "count()", "type": "UInt64"}],
        "rows": [["wiki", 3]],
        "row_count": 1,
        "truncated": False,
        "sql_digest": "sha256:aa",
    }

    def answer_(name: str, args: dict[str, Any]) -> dict[str, Any] | Response:
        if name == QUERY and args["sql"] == wrong:
            return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": refusal})
        return rows if name == QUERY else {"results": []}

    answer, _ = run_answer(
        monkeypatch,
        "How many documents does each source hold?",
        turns=[
            Turn(calls=[(QUERY, {"sql": wrong})]),
            Turn(calls=[(QUERY, {"sql": right})]),
            f"The wiki holds 3 documents.\n\n```sql\n{right}\n```",
        ],
        tools_answer=answer_,
    )
    assert answer.state is not None
    first, second = [c for c in answer.state.calls if c.op == "insights.query"]
    message = refusal["structuredContent"]["message"]
    assert message.startswith("ClickHouse refused the statement: ") and "`owner`" in message
    assert first.result == {"error": {"code": "VALIDATION_FAILED", "message": message}}
    assert (second.outcome, second.arguments["sql"]) == ("ok", right)
    (cited,) = [c for c in answer.citations if c.kind == "sql"]
    assert cited.verified


def test_an_error_result_is_no_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """The text of a refusal is never a receipt: a citation of what it said is not
    verified."""
    refusal = _handler_refusal(
        ValidationError("handbook/deploys.md: Deploys freeze from Friday noon.")
    )
    answer, _ = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            "Deploys freeze from Friday noon [doc:handbook/deploys.md § Deploys > Freeze].",
        ],
        tools_answer=_refusing(SEARCH, {"query": "freeze"}, refusal),
        # The unverified citation stays in the one text the model writes.
        options=AskOptions(citation_retry=False),
    )
    assert answer.state is not None
    # The host's two reads hold the only receipts.
    assert [r.origin for r in answer.state.receipts] == ["host_context"] * 2
    assert answer.support == "unsupported"
    assert not [c for c in answer.citations if c.verified]
