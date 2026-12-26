"""Every error the assistant answers names its reason, one fixed next step and the
client's outcome, on `assistant.ask` over HTTP and MCP and on the chat route, streamed
and whole, and none of them carries what a failure's own text held."""

from __future__ import annotations

import ast
import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, get_args
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.api import ops as assistant_ops
from server.assistant.app import outcomes as app_outcomes
from server.assistant.app import routes, runtime, tools
from server.assistant.domain import outcomes
from server.auth.authz import ActedForRefused
from server.auth.fail_closed import marks_unverified, note_unreadable
from server.core.errors import (
    ANSWER_BOUNDS,
    AssistantSelfCallError,
    AssistantUnavailableError,
    AssistantUpstreamError,
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    RateLimitedError,
    UpstreamReason,
    ValidationError,
    classified,
    unverified_class,
)
from server.llm.billing import Usage
from server.llm.customer import ModelCallsDisabled
from server.observability.consumer import ASSISTANT_CONSUMER
from server.settings import settings
from tests.unit._assistant_script import Turn, run_answer, unlabelled
from tests.unit.clock_fake import ManualClock
from tests.unit.test_assistant_authorization import HEADERS, QUESTION, ROUTE, _caller
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

ROOT = Path(__file__).resolve().parents[2]

# What a person reads for each row, verbatim: (outcome, next step, retryable, category);
# None keeps the error's own.
_SENTENCES: dict[str, tuple[str, str, bool | None, str | None]] = {
    "duplicate": (
        "duplicate",
        "This question is already being answered; use that answer.",
        False,
        "input",
    ),
    "rate": (
        "rate_limited",
        "Too many questions right now; try again in {n} s.",
        True,
        "capacity",
    ),
    "daily": (
        "rate_limited",
        "Today's answer budget is spent; try again later.",
        True,
        "capacity",
    ),
    "slots": ("rate_limited", "The assistant is busy; try again in {n} s.", True, "capacity"),
    "too_broad": (
        "too_broad",
        "This question needs more reading than one answer allows; narrow it to a source, "
        "channel or date range.",
        False,
        "input",
    ),
    "deadline": (
        "timeout",
        "This answer took too long; narrow the question or try again.",
        True,
        "dependency",
    ),
    "unchecked": (
        "error",
        "The answer's sources could not be checked; ask again.",
        True,
        "dependency",
    ),
    "failed": (
        "error",
        "A search or the model failed; try again in a minute.",
        True,
        "dependency",
    ),
    "unavailable": (
        "error",
        "The assistant is unavailable right now; try again in a minute.",
        None,
        None,
    ),
    "refused": ("refused", "You don't have access to these sources.", False, "auth"),
    "audience": (
        "misconfigured",
        "This conversation is not set up for answers; the team has been told.",
        False,
        "configuration",
    ),
    "disabled": ("disabled", "Answers are switched off right now.", False, "configuration"),
    "misconfigured": (
        "misconfigured",
        "The assistant is misconfigured; the team has been told.",
        False,
        "configuration",
    ),
    "too_long": (
        "too_long",
        "Your message is over 20,000 characters; send the relevant part.",
        False,
        "input",
    ),
    "namespaces": (
        "misconfigured",
        "The request names too many namespaces.",
        False,
        "input",
    ),
    "default_namespaces": (
        "misconfigured",
        "This namespace's default answer set is longer than the limit of {limit}; an admin "
        "must shorten it.",
        False,
        "configuration",
    ),
    "turn_key": ("misconfigured", "The request's turn key is invalid.", False, "input"),
    "option": (
        "misconfigured",
        "The request carries an option Loom does not accept. Fix the named option and ask again.",
        False,
        "input",
    ),
    "history": (
        "misconfigured",
        "The request's history is not valid. Fix what the error names and ask again.",
        False,
        "input",
    ),
    "other": (
        "error",
        "The assistant is unavailable right now; try again in a minute.",
        None,
        None,
    ),
}

# Strings a failure's own text holds that no client may read.
_PROBES = (
    "provider said: sk-probe-123",
    "/var/lib/loom/probe.db",
    "SELECT probe_secret FROM t",
    "probe-exception-text",
)


@pytest.mark.parametrize("key", sorted(_SENTENCES))
def test_every_row_has_its_sentence(key: str) -> None:
    assert set(outcomes.ROWS) == set(_SENTENCES)
    row = outcomes.ROWS[key]
    assert (row.outcome, row.next_step, row.retry_helps, row.category) == _SENTENCES[key]


def test_a_wait_fills_its_sentence_and_nothing_else_does() -> None:
    def step(code: str, reason: str, retry_after_s: Any) -> str:
        return outcomes.next_step(outcomes.outcome_row(code, reason), retry_after_s)

    assert step("RATE_LIMITED", "", 7) == "Too many questions right now; try again in 7 s."
    assert step("OVERLOADED", "answer_slots", 0.2) == "The assistant is busy; try again in 1 s."
    assert step("OVERLOADED", "rollout_incomplete", 30) == (
        "The assistant is busy; try again in 30 s."
    )
    assert step("RATE_LIMITED", "daily_cap", 3600) == (
        "Today's answer budget is spent; try again later."
    )
    # A code or reason the table does not name reads as any other error.
    assert outcomes.outcome_row("NO_SUCH_CODE", "no_such_reason") is outcomes.ROWS["other"]


def test_a_limit_fills_its_sentence_and_nothing_else_does() -> None:
    row = outcomes.outcome_row("VALIDATION_FAILED", "default_namespaces_over_limit")
    assert outcomes.next_step(row, None, 16) == (
        "This namespace's default answer set is longer than the limit of 16; an admin "
        "must shorten it."
    )
    # A limit leaves the sentence of every row without one as it is.
    for key, current in outcomes.ROWS.items():
        if "{limit}" not in current.next_step:
            assert outcomes.next_step(current, 5, 16) == current.next_step.replace("{n}", "5"), key


def _expect(detail: dict[str, Any], key: str, *, retryable: bool | None = None) -> None:
    """`detail` answers row `key`: its outcome, its sentence (a wait filled from the
    detail's own `retry_after_s`), and the row's `retryable` and `category`, or the
    error's own (`retryable`) where the row keeps them."""
    outcome, step, retry, category = _SENTENCES[key]
    wait = str(max(1, int(detail.get("retry_after_s") or 1)))
    assert (detail["outcome"], detail["next_step"]) == (outcome, step.replace("{n}", wait))
    assert detail["retryable"] is (retry if retry is not None else retryable)
    if category is not None:
        assert detail["category"] == category


def _refused_tool(_name: str, _arguments: dict[str, Any]) -> Response:
    text = "SELECT probe_secret FROM t"
    result = {
        "isError": True,
        "content": [{"type": "text", "text": text}],
        "structuredContent": {"error": text, "code": "INTERNAL_ERROR"},
    }
    return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})


def _huge_result(_name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"results": ["x" * 2_000]}


def _provider_refusal() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.example.com/v1/messages")
    body = "provider said: sk-probe-123"
    response = httpx.Response(400, text=body, request=request)
    return httpx.HTTPStatusError(body, request=request, response=response)


# One injection per reason an answer fails with once it streams: run_answer's arguments.
_UPSTREAM: dict[str, dict[str, Any]] = {
    "step_budget": {
        "turns": [Turn(calls=[("loom_memory_search", {"query": "rollback"})])],
        "assistant_max_steps": 1,
    },
    "tool_budget": {"turns": [], "assistant_max_tool_calls": 0},
    "cost_ceiling": {"turns": [], "assistant_answer_ceiling_usd": 0.0},
    "token_budget": {"turns": ["ok"], "assistant_max_tokens": 10},
    "context_bound": {"turns": ["ok"], "assistant_max_context_bytes": 10},
    "output_bound": {
        "turns": ["An answer longer than its bound."],
        "assistant_max_output_chars": 5,
    },
    "output_token_cap": {
        "turns": [Turn(text="ok", usage=Usage(100, 50))],
        "assistant_max_output_tokens": 20,
    },
    "result_bound": {
        "turns": ["ok"],
        "tools_answer": _huge_result,
        "assistant_max_tool_result_chars": 1_000,
    },
    # The stall and the deadline run on a manual clock: the answer never waits.
    "deadline": {
        "turns": [Turn(text="ok", stall=30)],
        "assistant_answer_ttl_s": 0.05,
        "clock": ManualClock(t=1000.0),
    },
    "tool_failed": {"turns": ["ok"], "tools_answer": _refused_tool},
    "model_failed": {"turns": [Turn(raise_=httpx.ConnectError("/var/lib/loom/probe.db"))]},
    # A tool no answer is offered, as text a tool returned would ask for.
    "tool_outside_plan": {"turns": [Turn(calls=[("loom_memory_set", {"value": "x"})])]},
    "provider_refused": {"turns": [Turn(raise_=_provider_refusal())]},
    "namespace_not_in_set": {
        "turns": [Turn(calls=[("loom_memory_search", {"query": "x", "namespace": "elsewhere"})])]
    },
}
_UPSTREAM_ROW = {
    **dict.fromkeys(ANSWER_BOUNDS, "too_broad"),
    "deadline": "deadline",
    "tool_failed": "failed",
    "model_failed": "failed",
    "tool_outside_plan": "failed",
    "namespace_not_in_set": "failed",
    "provider_refused": "misconfigured",
}


def _failed(events: list[Any]) -> dict[str, Any]:
    """The stream's last event, its error."""
    assert events and isinstance(events[-1], dict) and "error" in events[-1], events
    error: dict[str, Any] = events[-1]["error"]
    return error


@pytest.mark.parametrize("reason", sorted(_UPSTREAM))
def test_a_failed_answer_ends_its_stream_with_its_row(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    _, events = run_answer(monkeypatch, "What is our deploy policy?", **_UPSTREAM[reason])
    error = _failed(events)
    assert (error["code"], error["reason"], error["status"]) == (
        "ASSISTANT_UPSTREAM_FAILED",
        reason,
        503,
    )
    _expect(error, _UPSTREAM_ROW[reason])
    # A wait is named only where asking again can succeed.
    assert ("retry_after_s" in error) is error["retryable"]
    assert not any(probe in json.dumps(events) for probe in _PROBES), events


def _soon() -> Any:
    return _caller(expires_at=int(time.time()) + 30)


def _as(make: Any) -> Any:
    def arrange(_world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            routes, "verify_bearer_header", AsyncMock(side_effect=lambda *_a, **_k: make())
        )

    return arrange


def _set(name: str, value: Any) -> Any:
    def arrange(w: Any, _monkeypatch: pytest.MonkeyPatch) -> None:
        setattr(w, name, value)

    return arrange


def _setting(name: str, value: Any) -> Any:
    def arrange(_world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, name, value)

    return arrange


def _patched(target: Any, name: str, value: Any) -> Any:
    def arrange(_world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(target, name, value)

    return arrange


async def _refused_subject(*_: Any) -> None:
    raise ActedForRefused("probe-exception-text")


@marks_unverified
async def _unread_grant(*_: Any) -> None:
    """A role check whose grant read failed, refusing as it does then."""
    note_unreadable()
    raise PermissionError("probe-exception-text")


_LONG = [{"role": "user", "content": "q" * 20_001}]

# One refusal per check the chat route makes before its headers: (arrange, messages, the
# error raised, reason, row, the error's own `retryable` where the row keeps it).
_REFUSALS: dict[str, tuple[Any, list[dict[str, str]], type[LoomServerError], str, str, Any]] = {
    "daily_cap": (_set("over_cap", True), QUESTION, RateLimitedError, "daily_cap", "daily", None),
    "spend_unread": (
        _set("over_cap", None),
        QUESTION,
        BackendUnavailableError,
        "spend_unread",
        "unavailable",
        True,
    ),
    "answer_slots": (
        _setting("assistant_concurrent_answers", 0),
        QUESTION,
        OverloadedError,
        "answer_slots",
        "slots",
        None,
    ),
    "not_configured": (
        _setting("assistant_enabled", False),
        QUESTION,
        AssistantUnavailableError,
        "not_configured",
        "unavailable",
        False,
    ),
    "subject_refused": (
        _patched(routes, "check_acted_for", _refused_subject),
        QUESTION,
        AuthInsufficientError,
        "subject_refused",
        "refused",
        None,
    ),
    "switched_off": (
        _set("switched_off", True),
        QUESTION,
        ModelCallsDisabled,
        "",
        "disabled",
        None,
    ),
    "token_expires_soon": (
        _as(_soon),
        QUESTION,
        AuthInsufficientError,
        "token_expires_soon",
        "misconfigured",
        None,
    ),
    "narrowed": (
        _patched(runtime, "token_read_narrowed", lambda _auth: True),
        QUESTION,
        AuthInsufficientError,
        "narrowed",
        "misconfigured",
        None,
    ),
    "org_wide": (
        _as(lambda: _caller(org="*", namespaces=("*",))),
        QUESTION,
        AuthInsufficientError,
        "org_wide",
        "misconfigured",
        None,
    ),
    "no_read": (
        _set("denied", True),
        QUESTION,
        AuthInsufficientError,
        "no_read",
        "misconfigured",
        None,
    ),
    # The server's fault, never the caller's missing read: no reason, worth asking again.
    "no_read_unverified": (
        _patched(runtime, "check_authorized", _unread_grant),
        QUESTION,
        AuthInsufficientError,
        "",
        "unavailable",
        True,
    ),
    "self_call": (
        _as(lambda: _caller(consumer=ASSISTANT_CONSUMER)),
        QUESTION,
        AssistantSelfCallError,
        "",
        "misconfigured",
        None,
    ),
    "question_too_long": (
        lambda *_: None,
        _LONG,
        ValidationError,
        "question_too_long",
        "too_long",
        None,
    ),
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_a_refused_question_answers_its_row_on_the_chat_route(
    client: Any, world: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    arrange, messages, raised, reason, key, own_retryable = _REFUSALS[case]
    arrange(world, monkeypatch)
    http, rows = client
    r = http.post(ROUTE, headers=HEADERS, json={"messages": messages})
    detail = r.json()["detail"]
    assert (r.status_code, detail["code"]) == (raised.status_code, raised.code), r.text
    assert detail.get("reason", "") == reason
    _expect(detail, key, retryable=own_retryable)
    # The answer's ledger row and the refusal name one request.
    (row,) = rows
    assert row["error_code"] == raised.code and r.headers["X-Request-Id"]
    assert "probe-exception-text" not in r.text


def _sse(text: str) -> list[Any]:
    lines = [line.removeprefix("data: ") for line in text.splitlines() if line.startswith("data: ")]
    return [line if line == "[DONE]" else json.loads(line) for line in lines]


@pytest.mark.parametrize("stream", [True, False])
def test_an_error_no_check_names_is_an_internal_error_naming_the_request(
    client: Any, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """A failure the route does not know, raised once the answer runs: the stream's last
    event, or before the headers a 500, with the request id and no word of the error."""

    async def broken(*_: Any) -> dict[str, Any]:
        raise RuntimeError("probe-exception-text at /var/lib/loom/probe.db")

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(broken))
    http, rows = client
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "stream": stream})
    if stream:
        assert r.status_code == 200
        detail = _failed(_sse(r.text))
        assert detail["status"] == 500
    else:
        assert r.status_code == 500
        detail = r.json()["detail"]
    assert detail["code"] == "INTERNAL_ERROR" and "reason" not in detail
    _expect(detail, "other", retryable=classified({"code": "INTERNAL_ERROR"}, 500)["retryable"])
    (row,) = rows
    assert row["error_code"] == "INTERNAL_ERROR"
    assert detail["message"] == f"internal error; request_id={r.headers['X-Request-Id']}"
    assert not any(probe in r.text for probe in _PROBES), r.text


def test_a_credential_refused_before_the_answer_names_its_row(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    async def invalid(*_: Any, **__: Any) -> Any:
        raise HTTPException(401, detail={"code": "AUTH_INVALID", "message": "token expired"})

    http, rows = client
    monkeypatch.setattr(routes, "verify_bearer_header", invalid)
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION})
    assert r.status_code == 401
    _expect(r.json()["detail"], "misconfigured")
    assert rows == []


def _calls_of(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
    ]


def _reasons_of(call: ast.Call) -> set[Any]:
    """Each `reason=` a call can pass: a constant, either constant of a conditional, or
    `ActedForRefused.reason`; the expression's text for anything else, none without one."""

    def values(node: ast.expr) -> set[Any]:
        if isinstance(node, ast.Constant):
            return {node.value}
        if isinstance(node, ast.IfExp):
            return values(node.body) | values(node.orelse)
        if ast.unparse(node) == "ActedForRefused.reason":
            return {ActedForRefused.reason}
        return {ast.unparse(node)}

    return next((values(k.value) for k in call.keywords if k.arg == "reason"), {None})


def test_every_raise_names_a_known_reason() -> None:
    known = set(get_args(UpstreamReason))
    assistant = sorted((ROOT / "server/assistant").rglob("*.py"))
    upstream = [
        *assistant,
        *sorted((ROOT / "server/llm").glob("agent*.py")),
        ROOT / "server/observability/provider_budget.py",
    ]
    raised = 0
    for path in upstream:
        for call in _calls_of(ast.parse(path.read_text()), "AssistantUpstreamError"):
            raised += 1
            assert _reasons_of(call) <= known, f"{path}:{call.lineno}"
    assert raised > 40
    access = {
        "subject_refused",
        "token_expires_soon",
        "narrowed",
        "org_wide",
        "no_read",
    }
    # `assistant.feedback.close`'s refusal of an admin who does not read every namespace
    # the answer read. The feedback ops take no outcome, so the table never reads it.
    unannotated = {"note_unreadable"}
    assert all(
        op.error_detail is None for op in assistant_ops.OPERATIONS if op.name != "assistant.ask"
    )
    for path in assistant:
        for call in _calls_of(ast.parse(path.read_text()), "AuthInsufficientError"):
            reasons = _reasons_of(call)
            if any(k.arg is None and _calls_of(k.value, "unverified_class") for k in call.keywords):
                # A check that could not run (row 13) names no reason.
                assert reasons == {None}, f"{path}:{call.lineno}"
                continue
            allowed = access | (unannotated if path.name == "feedback.py" else set())
            assert reasons <= allowed, f"{path}:{call.lineno}"
            for reason in reasons - unannotated:
                row = outcomes.outcome_row("AUTH_INSUFFICIENT", reason)
                assert row.outcome in ("refused", "misconfigured")
    assert {
        reason for code, reason in outcomes._BY_REASON if code == "ASSISTANT_UPSTREAM_FAILED"
    } == known


def test_annotated_is_idempotent_and_keeps_an_unverified_check_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted: list[str] = []
    monkeypatch.setattr(app_outcomes.metrics, "record_assistant_refusal", counted.append)
    # A check that could not run: the server's fault, worth asking again.
    unread = {
        "code": "AUTH_INSUFFICIENT",
        "message": "the role check could not run",
        **unverified_class("AUTH_INSUFFICIENT", True),
    }
    once = app_outcomes.with_outcome(unread, 403)
    assert "reason" not in once and once["retryable"] is True
    _expect(once, "unavailable", retryable=True)
    assert app_outcomes.with_outcome(once, 403) == once
    # A check that ran and refused: the caller's own missing read.
    refused = app_outcomes.with_outcome({"code": "AUTH_INSUFFICIENT", "message": "no"}, 403)
    assert refused["reason"] == "no_read"
    _expect(refused, "misconfigured")
    assert app_outcomes.with_outcome(refused, 403) == refused
    # A reason the table does not name, and none at all.
    app_outcomes.with_outcome({"code": "RATE_LIMITED", "reason": "elsewhere"}, 429)
    app_outcomes.with_outcome({"code": "OVERLOADED"}, 503)
    # Counted once each, however often the fields are filled in.
    assert counted == ["none", "no_read", "other", "none"]
    # A detail with no code takes its status's code.
    assert outcomes.annotated({"message": "bad"}, 422)["outcome"] == "misconfigured"


_OPTIONS = frozenset({"answer_chars"})


def test_a_refused_option_is_the_callers_and_another_field_is_not() -> None:
    def reason(loc: list[str], **detail: Any) -> str:
        listed = {"errors": [{"loc": loc, "type": "greater_than_equal"}], **detail}
        return outcomes.infer_reason("VALIDATION_FAILED", listed, option_fields=_OPTIONS)

    assert reason(["answer_chars"]) == "option_invalid"
    assert reason(["org"]) == ""
    # A refused earlier message is the history's, as the chat route refuses it.
    assert reason(["history", 0, "name"]) == "history_invalid"
    assert reason(["history"]) == "history_invalid"
    # Without the options named, no field reads as one.
    assert outcomes.infer_reason("VALIDATION_FAILED", {"errors": [{"loc": ["answer_chars"]}]}) == ""
    over = {"code": "VALIDATION_FAILED", "errors": [{"loc": ["answer_chars"]}]}
    _expect(outcomes.annotated(over, 422, option_fields=_OPTIONS), "option")
    # A reason the raiser named is never replaced.
    named = {**over, "reason": "turn_key_invalid"}
    assert outcomes.annotated(named, 422, option_fields=_OPTIONS)["reason"] == "turn_key_invalid"


@pytest.mark.parametrize(
    ("support", "wrapped_up", "clarification", "outcome"),
    [
        ("supported", False, False, "ok"),
        ("unchecked", False, False, "ok"),
        ("supported", True, False, "ok_partial"),
        ("unsupported", False, False, "ok_unsupported"),
        ("unsupported", True, False, "ok_partial"),
        ("none", False, False, "no_answer"),
        ("none", True, False, "no_answer"),
        ("supported", True, True, "needs_choice"),
    ],
)
def test_an_answer_that_ended_has_one_outcome(
    support: str, wrapped_up: bool, clarification: bool, outcome: str
) -> None:
    got = outcomes.answer_outcome(
        support=support, wrapped_up=wrapped_up, clarification=clarification
    )
    assert got == outcome
    # One vocabulary with the refusals' outcomes.
    assert got in get_args(outcomes.Outcome)


def test_an_older_servers_detail_still_has_its_class() -> None:
    """A detail from a replica of the previous build names no reason, outcome or next
    step: it keeps its class, and a client maps it by its code."""
    from loom.errors import from_response

    older = classified({"code": "ASSISTANT_UPSTREAM_FAILED", "message": "the model failed"}, 503)
    assert older["category"] == "dependency" and isinstance(older["retryable"], bool)
    err = from_response({"detail": older}, 503)
    assert err.code == "ASSISTANT_UPSTREAM_FAILED" and "outcome" not in err.detail
    assert outcomes.outcome_row(err.code).outcome == "error"


async def _unreached(_inp: Any) -> Any:
    raise AssertionError("the handler ran")


def _served(monkeypatch: pytest.MonkeyPatch, handler: Any = _unreached) -> tuple[Any, Any]:
    """assistant.ask, answering with `handler`, and a probe op with no hook of its own, on
    both transports, as alice, who reads namespace `n` alone."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.assistant.api.ops import assistant_ask
    from server.transport import http as http_mod
    from server.transport import mcp, mcp_call
    from tests.unit.mcp_probe import FLAT_TOOL, serve_probe

    probe = serve_probe(monkeypatch)
    asked = replace(assistant_ask, handler=handler)
    flat = mcp_call.TOOLS_BY_NAME[FLAT_TOOL]

    async def authorize(_op: Any, auth: Any, target: Any, **_: Any) -> None:
        if target.namespace != "n" or auth.subject == "intruder":
            raise PermissionError("not a viewer")

    async def may_read(auth: Any, _org: str, ns: str) -> tuple[bool, bool]:
        return ns == "n" and auth.subject != "intruder", False

    monkeypatch.setattr("server.transport.gates.authorize", authorize)
    monkeypatch.setattr("server.transport.mcp_auth._may_read", may_read)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [asked, flat])
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, asked.mcp_tool_name, asked)
    tokens = probe["tokens"]
    verify = AsyncMock(side_effect=lambda token: tokens[token])
    monkeypatch.setattr("server.auth.jwt.authenticate_token", verify)
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    app = FastAPI()
    app.include_router(http_mod.build_router())
    mcp.attach(app)
    return TestClient(app), asked


def _over_mcp(http: Any, tool: str, arguments: dict[str, Any], who: str = "alice") -> Any:
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    r = http.post(
        "/mcp",
        json={**call, "params": {"name": tool, "arguments": arguments}},
        headers={"Authorization": f"Bearer {who}", "Accept": "application/json, text/event-stream"},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _refused_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import ratelimit

    refused = ratelimit.CheckResult(False, 6.2, 10, 0, 7)
    monkeypatch.setattr(
        "server.transport.gates.charge_call",
        lambda op_name, *_a: ratelimit.CallerCharge("acme", "t", op_name, "", refused),
    )


@pytest.mark.parametrize("via", ["http", "tool", "loom_op"])
def test_the_op_hook_runs_on_both_transports(monkeypatch: pytest.MonkeyPatch, via: str) -> None:
    http, asked = _served(monkeypatch)

    def ask(arguments: dict[str, Any]) -> dict[str, Any]:
        body = {"org": "acme", **arguments}
        if via == "http":
            r = http.post(f"/v1/{asked.name}", json=body, headers={"Authorization": "Bearer alice"})
            assert r.status_code >= 400
            detail: dict[str, Any] = {**r.json()["detail"], "status": r.status_code}
            return detail
        if via == "tool":
            result = _over_mcp(http, asked.mcp_tool_name, body)
        else:
            result = _over_mcp(http, "loom_op", {"op": asked.name, "arguments": body})
        assert result["isError"] is True
        refusal: dict[str, Any] = result["structuredContent"]
        # The text a model reads holds the same next step, on a line of its own.
        assert "\n" + refusal["next_step"] + "\n" in result["content"][0]["text"] + "\n"
        return refusal

    no_read = ask({"namespace": "elsewhere", "question": "q"})
    assert no_read["reason"] == "no_read"
    _expect(no_read, "misconfigured")
    too_long = ask({"namespace": "n", "question": "q" * 20_001})
    assert (too_long["code"], too_long["reason"]) == ("VALIDATION_FAILED", "question_too_long")
    _expect(too_long, "too_long")
    # An option out of its bounds: the caller's, with the chat route's reason and sentence.
    option = ask({"namespace": "n", "question": "q", "answer_chars": 0})
    assert (option["code"], option["reason"]) == ("VALIDATION_FAILED", "option_invalid")
    assert "answer_chars" in json.dumps(option)
    _expect(option, "option")
    # A list past the wire's bound reads as a request over the namespace limit.
    over = ask({"namespace": "n", "question": "q", "namespaces": ["docs-public"] * 101})
    assert (over["code"], over["reason"]) == ("VALIDATION_FAILED", "namespaces_over_limit")
    _expect(over, "namespaces")
    _refused_rate(monkeypatch)
    rate = ask({"namespace": "n", "question": "q"})
    assert (rate["code"], rate["retry_after_s"]) == ("RATE_LIMITED", 7)
    assert rate["next_step"] == "Too many questions right now; try again in 7 s."
    _expect(rate, "rate")


def test_an_op_without_a_hook_keeps_its_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.mcp_probe import FLAT_PATH, FLAT_TOOL

    http, _ = _served(monkeypatch)
    r = http.post(FLAT_PATH, json={"namespace": "n"}, headers={"Authorization": "Bearer intruder"})
    assert r.status_code == 403
    assert {"outcome", "next_step"}.isdisjoint(r.json()["detail"])
    refusal = _over_mcp(http, FLAT_TOOL, {"namespace": "n"}, who="intruder")["structuredContent"]
    assert {"outcome", "next_step"}.isdisjoint(refusal)


def test_acted_for_refusal_names_its_reason_on_every_op(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.transport import mcp_call
    from tests.unit.mcp_probe import FLAT_PATH, FLAT_TOOL, serve_probe

    probe = serve_probe(monkeypatch)

    async def refused(*_: Any, **__: Any) -> None:
        raise ActedForRefused("the subject this request acts for is revoked")

    monkeypatch.setattr("server.transport.gates.authorize", refused)
    r = probe["http"].post(
        FLAT_PATH, json={"namespace": "n"}, headers={"Authorization": "Bearer alice"}
    )
    assert r.status_code == 403
    assert (r.json()["detail"]["code"], r.json()["detail"]["reason"]) == (
        "AUTH_INSUFFICIENT",
        "subject_refused",
    )
    params = {"name": FLAT_TOOL, "arguments": {"namespace": "n"}}
    out = asyncio.run(mcp_call._call_tool(1, params, auth=probe["tokens"]["alice"]))
    body = out["result"]["structuredContent"]
    assert (body["code"], body["reason"]) == ("AUTH_INSUFFICIENT", "subject_refused")


@pytest.mark.parametrize(
    ("reason", "key"), [("deadline", "deadline"), ("step_budget", "too_broad")]
)
def test_a_failed_answer_on_the_op_is_retryable_as_its_row_says(
    monkeypatch: pytest.MonkeyPatch, reason: UpstreamReason, key: str
) -> None:
    """The op is not idempotent, so a handler's 5xx would read as not retryable: the row
    decides instead, on both transports."""

    async def fails(_inp: Any) -> Any:
        raise AssistantUpstreamError("the answer failed", reason=reason)

    http, asked = _served(monkeypatch, fails)
    body = {"org": "acme", "namespace": "n", "question": "q"}
    r = http.post(f"/v1/{asked.name}", json=body, headers={"Authorization": "Bearer alice"})
    assert r.status_code == 503 and r.json()["detail"]["reason"] == reason
    _expect(r.json()["detail"], key)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    answered = http.post(
        "/mcp",
        json={**call, "params": {"name": asked.mcp_tool_name, "arguments": body}},
        headers={"Authorization": "Bearer alice", "Accept": "application/json, text/event-stream"},
    ).json()
    # A handler's fault is a JSON-RPC error over MCP, its fields in `data`.
    assert answered["error"]["data"]["reason"] == reason
    _expect(answered["error"]["data"], key)


def test_an_unread_spend_is_retryable_on_every_surface(
    client: Any, world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spend is read before anything runs: asking again may succeed, on the chat route
    and on the op, whose 5xx would otherwise read as not retryable."""
    world.over_cap = None  # the spend read fails
    route, _rows = client
    details = [route.post(ROUTE, headers=HEADERS, json={"messages": QUESTION}).json()["detail"]]

    async def affords(_inp: Any) -> Any:
        await runtime._afford("acme", "n")

    http, asked = _served(monkeypatch, affords)
    body = {"org": "acme", "namespace": "n", "question": "q"}
    r = http.post(f"/v1/{asked.name}", json=body, headers={"Authorization": "Bearer alice"})
    details.append(r.json()["detail"])
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    answered = http.post(
        "/mcp",
        json={**call, "params": {"name": asked.mcp_tool_name, "arguments": body}},
        headers={"Authorization": "Bearer alice", "Accept": "application/json, text/event-stream"},
    ).json()
    details.append(answered["error"]["data"])
    for detail in details:
        assert (detail["code"], detail["reason"]) == ("BACKEND_UNAVAILABLE", "spend_unread")
        _expect(detail, "unavailable", retryable=True)


@pytest.mark.parametrize(
    ("envelope", "code"),
    [({"stray": 1}, "UNKNOWN_ARGUMENT"), ({"arguments": "q"}, "VALIDATION_FAILED")],
)
def test_a_loom_op_envelope_refusal_carries_the_ops_fields(
    monkeypatch: pytest.MonkeyPatch, envelope: dict[str, Any], code: str
) -> None:
    http, asked = _served(monkeypatch)
    result = _over_mcp(http, "loom_op", {"op": asked.name, **envelope})
    refusal = result["structuredContent"]
    assert result["isError"] is True and refusal["code"] == code
    _expect(refusal, "misconfigured")
    # The text a model reads is the same body.
    assert json.loads(result["content"][0]["text"]) == refusal
