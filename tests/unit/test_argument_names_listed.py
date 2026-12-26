"""The argument names an op does not read are listed whole, in `ignored_args` and in
`X-Loom-Ignored-Args`, or the call is refused with `422 VALIDATION_FAILED` before
validation, the idempotency gate and the handler, on both transports."""

from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import pytest
from pydantic import BaseModel

from server.core import request_work
from server.core.errors import ValidationError, register_exception_handler
from server.core.listed_names import names_fit
from server.operations import registry
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import arg_check
from tests.unit.nesting_transports import IDENT, probe, wire

_SERVER = Path(__file__).resolve().parents[2] / "server"
_SEARCH = OPERATIONS_BY_NAME["memory.search"]

# Arguments no probe op reads whose names cannot all be listed: an empty name, a name
# UTF-8 cannot encode, alone and as a close match of the field `text`, one name past the
# bound, and many short names that pass it together.
_UNLISTED: dict[str, dict[str, Any]] = {
    "empty": {"": 1},
    "lone-surrogate": {"\ud800zzzz": 1},
    "lone-surrogate-near-a-field": {"text\ud800": 1},
    "long": {"n" * 200_000: 1},
    "many": {f"unread_argument_{i:04d}": 1 for i in range(300)},
}
# The bytes one name alone may take in its longer form: the bound less the two a name adds.
_ONE_NAME = 2046
# Characters a name may hold, by what each costs in the two forms.
_CHARACTERS: dict[str, str] = {
    "quote": '"',
    "backslash": "\\",
    "percent": "%",
    "comma": ",",
    "cr": "\r",
    "lf": "\n",
    "control": "\x01",
    "two-byte": "é",
    "four-byte": "😀",
}


def _most(character: str) -> int:
    """How many of `character` the longest name that can be listed holds, by the rule:
    the longer of its JSON form (each character escaped, inside two quotes) and its
    percent-encoded form is at most `_ONE_NAME` bytes."""
    as_json = len(json.dumps(character, ensure_ascii=True)) - 2
    as_header = len(quote(character, safe=""))
    return min((_ONE_NAME - 2) // as_json, _ONE_NAME // as_header)


# The longest lists that fit, by what a name costs: an identifier its JSON form, a space
# and non-ASCII text their percent-encoded form.
_AT_THE_BOUND: dict[str, list[str]] = {
    "identifier": ["a" * 2044],
    "names-of-16": [f"unread_name_{i:04d}" for i in range(102)],
    "spaces": [" " * 682],
    "non-ascii": ["東" * 227],
    **{shape: [character * _most(character)] for shape, character in _CHARACTERS.items()},
}
_PAST_THE_BOUND: dict[str, list[str]] = {
    "identifier": ["a" * 2045],
    "names-of-16": [f"unread_name_{i:04d}" for i in range(103)],
    "spaces": [" " * 683],
    "non-ascii": ["東" * 228],
    **{shape: [character * (_most(character) + 1)] for shape, character in _CHARACTERS.items()},
}


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Out(BaseModel):
    ran: bool = True
    ignored_args: list[str] = []


def _refusal() -> dict[str, Any]:
    return ValidationError(arg_check.UNLISTED_NAMES_ERROR).to_detail()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.memory.api.models_apply import MemoryApplyInput

    ran: list[str] = []
    rows: list[Any] = []
    searched = [name for name in _SEARCH.input_model.model_fields if name not in IDENT]
    # What a test has each call's handler leave in the request's work bag.
    work: dict[str, Any] = {}

    def _handler(name: str, unapplied: list[str] | None = None) -> Any:
        async def _run(_inp: Any) -> _Out:
            ran.append(name)
            for counter, value in work.items():
                setattr(request_work.current(), counter, value)
            return _Out(ignored_args=list(unapplied or ()))

        return _run

    ops = {
        "read": probe("test.names_read", _In, _Out, _handler("read"), writes=False),
        "write": probe("test.names_write", _In, _Out, _handler("write")),
        "apply": probe("test.names_apply", MemoryApplyInput, _Out, _handler("apply")),
        # `memory.search`'s input, answered with the fields in `searched` left unapplied.
        "search": probe(
            "test.names_search",
            _SEARCH.input_model,
            _Out,
            _handler("search", searched),
            writes=False,
        ),
    }
    wired = wire(monkeypatch, list(ops.values()), rows)
    register_exception_handler(wired.app)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(arg_check, "_NOTED", set())
    return {
        "ops": ops,
        "ran": ran,
        "rows": rows,
        "wired": wired,
        "searched": searched,
        "work": work,
    }


def _bytes(body: dict[str, Any]) -> bytes:
    """The body as a client sends it: a lone surrogate is spelled as its escape."""
    return json.dumps(body, ensure_ascii=True).encode()


def _frame(response: Any) -> dict[str, Any]:
    """The tool call's frame of a `/mcp` answer, single or batched; a batch's ping is
    answered beside it."""
    assert response.status_code == 200, response.text
    body = response.json()
    if isinstance(body, dict):
        return body
    assert {"jsonrpc": "2.0", "id": 2, "result": {}} in body
    (frame,) = [f for f in body if f["id"] == 1]
    return frame  # type: ignore[no-any-return]


def _strings(value: Any) -> list[str]:
    """Every string a ledger row holds, keys of `args` included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for pair in value.items() for member in pair for s in _strings(member)]
    if isinstance(value, list | tuple):
        return [s for member in value for s in _strings(member)]
    return []


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_a_call_whose_unread_names_cannot_be_listed_is_refused_over_http(
    env: dict[str, Any], kind: str, names: str
) -> None:
    """Fails when such a call reaches validation, the idempotency gate or the handler,
    or when its answer names a key: a read and a write answer the same 422, with and
    without an idempotency key."""
    op, wired = env["ops"][kind], env["wired"]
    body = _bytes({**IDENT, **_UNLISTED[names]})
    for key in ("", "names-" + names):
        response = wired.post(op, body, key)
        assert response.status_code == 422
        assert len(response.content) < 512
        detail = response.json()["detail"]
        assert {k: detail[k] for k in ("code", "message")} == _refusal()
        assert set(detail) == {"code", "message", "category", "retryable"}
    assert env["ran"] == [] and wired.hashed == [] and wired.stored == {}
    assert arg_check._NOTED == set()


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize("batch", [False, True], ids=["frame", "batch"])
@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_a_call_whose_unread_names_cannot_be_listed_is_refused_over_mcp(
    env: dict[str, Any], kind: str, batch: bool, names: str
) -> None:
    """Fails when such a call is not answered as a tool error with the code HTTP answers,
    when the entry beside it in a batch is not answered, or when the handler ran."""
    op, wired = env["ops"][kind], env["wired"]
    frame = _frame(wired.frames(op, {**IDENT, **_UNLISTED[names]}, batch=batch))
    assert frame["result"]["isError"] is True
    told = frame["result"]["structuredContent"]
    assert {k: told[k] for k in ("code", "message", "op")} == {**_refusal(), "op": op.name}
    assert not {"field", "ignored_args", "did_you_mean", "unknown"} & set(told)
    assert env["ran"] == [] and wired.hashed == []
    assert arg_check._NOTED == set()


@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_loom_op_refuses_a_call_whose_unread_names_cannot_be_listed(
    env: dict[str, Any], names: str
) -> None:
    """Fails when a call sent through `loom_op` passes the bound its listed tool holds."""
    op, wired = env["ops"]["write"], env["wired"]
    response = wired.frames(op, {**IDENT, **_UNLISTED[names]}, batch=False, loom_op=True)
    told = _frame(response)["result"]["structuredContent"]
    assert {k: told[k] for k in ("code", "message", "op")} == {**_refusal(), "op": op.name}
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_AT_THE_BOUND))
def test_names_at_the_bound_are_listed_whole_and_one_step_past_it_is_refused(
    env: dict[str, Any], shape: str
) -> None:
    """Fails when a list at the bound is refused or cut, when the header passes 2,046
    bytes of unread names, or when a list one step past the bound is served."""
    op, wired = env["ops"]["read"], env["wired"]
    names = _AT_THE_BOUND[shape]
    served = wired.post(op, {**IDENT, **dict.fromkeys(names, 1)})
    assert served.status_code == 200, served.text
    header = served.headers["X-Loom-Ignored-Args"]
    assert len(header) <= 2046
    assert [unquote(part) for part in header.split(",")] == sorted(names)
    assert served.json()["ignored_args"] == sorted(names)
    over_mcp = wired.call(op, {**IDENT, **dict.fromkeys(names, 1)})
    assert over_mcp["structuredContent"]["ignored_args"] == sorted(names)

    past = dict.fromkeys(_PAST_THE_BOUND[shape], 1)
    refused = wired.post(op, {**IDENT, **past})
    assert refused.status_code == 422
    assert refused.json()["detail"]["message"] == arg_check.UNLISTED_NAMES_ERROR
    assert wired.call(op, {**IDENT, **past})["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert env["ran"] == ["read", "read"]


def test_a_call_with_no_unread_name_is_served_with_no_list(env: dict[str, Any]) -> None:
    """Fails when a call whose every argument the op reads is refused, or answered with
    an unread name in its body or with the header, on either transport."""
    op, wired = env["ops"]["write"], env["wired"]
    served = wired.post(op, {**IDENT, "text": "t"})
    assert served.status_code == 200, served.text
    assert served.json() == {"ran": True, "ignored_args": []}
    assert "X-Loom-Ignored-Args" not in served.headers
    over_mcp = wired.call(op, {**IDENT, "text": "t"})
    assert over_mcp["isError"] is False
    assert not over_mcp["structuredContent"].get("ignored_args")
    assert env["ran"] == ["write", "write"]


def _deployed_head(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, unread: str
) -> tuple[Any, bytes]:
    """The answer of the `memory.search`-shaped probe to a call that sends the unread
    name `unread`, and its response head as a client of the deployed app receives it:
    the headers the app sets on every answer (`server.main._response_headers`, a
    draining process's among them), the `Content-Encoding` and `Vary` the app adds when
    it compresses an answer of 1,024 bytes or more for a client that accepts gzip, the
    two lines the ASGI server adds, and the transport's own headers at their largest:
    the caller's 64-character request id, a trace id, the rate-limit headers of the
    widest shipped bucket, the longest hint and hint code, and the five parts of
    `Server-Timing` for a call of 99,999 ms that ran 999 statements on each store."""
    from email.utils import formatdate

    import uvicorn
    from starlette.middleware.gzip import GZipMiddleware

    from server import main
    from server.core import ratelimit
    from server.insights.app import mentor, mentor_rules
    from server.transport import gates, http

    op, wired = env["ops"]["search"], env["wired"]
    monkeypatch.setattr(main._readiness, "draining", lambda: True)
    # As `server.main` adds them: the compression, then the header middleware around it.
    wired.app.add_middleware(GZipMiddleware, minimum_size=1024)
    wired.app.middleware("http")(main._response_headers)
    monkeypatch.setattr(http, "current_trace_id", lambda: "f" * 32)
    shipped = [*ratelimit.DEFAULT_LIMITS.values(), *ratelimit.DEFAULT_ORG_LIMITS.values()]
    widest = max(limit.capacity for limit in shipped)
    # Half full, so the headers show this bucket and not the early charge's.
    bucket = ratelimit.CheckResult(
        allowed=True,
        retry_after_s=0.0,
        limit=widest,
        remaining=widest / 2,
        reset_s=max(limit.capacity / limit.rate for limit in shipped),
    )
    monkeypatch.setattr(gates, "rate_limit", lambda *_a, **_k: bucket)
    hint = (max(mentor_rules.CALL_HINT_OPS, key=len), "h" * mentor_rules.HINT_CHARS)
    monkeypatch.setattr(mentor, "call_hint", lambda *_a, **_k: hint)
    monkeypatch.setattr(request_work, "ms_since", lambda _began: 99_999)
    env["work"].update(
        provider_wait_ms=99_999.0,
        ch_statements=999,
        ch_read_bytes=999_900_000,
        ch_elapsed_ms=99_999.0,
        pg_statements=999,
        pg_elapsed_ms=99_999.0,
    )
    served = wired.http.post(
        f"/v1/{op.name}",
        json={**IDENT, "query": "q", unread: 1},
        headers={"Authorization": "Bearer alice", "X-Request-Id": "r" * 64},
    )
    assert served.status_code == 200, served.text
    carried = {
        "X-Request-Id": "r" * 64,
        "X-Trace-Id": "f" * 32,
        "X-RateLimit-Limit": str(int(widest)),
        "X-Loom-Hint-Code": hint[0],
        "X-Loom-Hint": hint[1],
        "X-Content-Type-Options": "nosniff",
        "Connection": "close",
        "Content-Encoding": "gzip",
        "Vary": "Accept-Encoding",
    }
    assert {name: served.headers.get(name) for name in carried} == carried
    assert "Strict-Transport-Security" in served.headers
    timing = served.headers["Server-Timing"]
    assert [
        part for part in ("app", "handler", "provider", "ch", "pg") if part + ";dur=9" in timing
    ]
    assert timing.count(";dur=9") == 5
    config = uvicorn.Config(wired.app, log_config=None, lifespan="off")
    config.load()
    lines = [
        *served.headers.raw,
        (b"date", formatdate(usegmt=True).encode()),
        *config.encoded_headers,
    ]
    head = b"HTTP/1.1 200 OK\r\n" + b"".join(k + b": " + v + b"\r\n" for k, v in lines)
    return served, head + b"\r\n"


# The bytes of an op's own unapplied fields the head has room for beside unread names at
# the bound.
_OWN_FIELD_BYTES = 900


def test_the_response_head_of_a_call_at_the_bound_fits_one_page(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the bound or the headers an answer carries grow until the response head
    a client of the deployed app receives is 4,096 bytes or more, for an answer that
    lists unread names at the bound after 900 bytes of fields the op itself did not
    apply."""
    own = env["searched"]
    while len(",".join(own)) > _OWN_FIELD_BYTES:
        own.pop()
    (name,) = _AT_THE_BOUND["spaces"]
    served, head = _deployed_head(env, monkeypatch, name)
    header = served.headers["X-Loom-Ignored-Args"]
    assert header == ",".join([*own, "%20" * 682])
    # Counted as if the fields left unapplied took all 900 bytes.
    assert len(head) + _OWN_FIELD_BYTES - len(",".join(own)) < 4096


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_the_ledger_row_of_a_refused_call_holds_no_unread_name(
    env: dict[str, Any], kind: str, names: str
) -> None:
    """Fails when a refused call leaves no row, a row that says success, or a row that
    holds an unread name: each transport files one `VALIDATION_FAILED` row under the
    call's identity, and every string of it encodes as UTF-8."""
    op, wired, rows = env["ops"][kind], env["wired"], env["rows"]
    unread = _UNLISTED[names]
    wired.post(op, _bytes({**IDENT, "text": "t", **unread}))
    wired.call(op, {**IDENT, "text": "t", **unread})
    assert [(row.operation, row.success, row.error_code) for row in rows] == [
        (op.name, False, "VALIDATION_FAILED")
    ] * 2
    for row in rows:
        assert (row.org, row.namespace, row.agent) == ("o", "n", "a")
        held = _strings(dataclasses.asdict(row))
        # An empty name has no text a row could hold.
        assert not [text for text in held if any(name and name in text for name in unread)]
        for text in held:
            text.encode("utf-8")


def _live_refusal_rows(
    monkeypatch: pytest.MonkeyPatch, unread: dict[str, Any]
) -> tuple[Any, Any, list[Any]]:
    """`knowledge.source.live`, an op that retains no payload, refused before validation
    on each transport for a body that names the token's org and a `consumer` and holds
    `unread`: HTTP's error, MCP's answer and the two rows."""
    from fastapi import HTTPException

    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.observability import consumer, ledger
    from server.operations.base import Role
    from server.transport import http, mcp_call

    rows: list[Any] = []
    monkeypatch.setattr(ledger, "_dispatch_event", rows.append)
    op = OPERATIONS_BY_NAME["knowledge.source.live"]
    arguments = {
        "org": "test-org",
        "namespace": "docs-canary",
        "agent": "agent-canary",
        "user_id": "user-canary",
        "session_id": "session-canary",
        "name": "test",
        "resource_id": "mcp://example/test",
        "memory_key": "key-canary",
        "consumer": "consumer-canary",
        **unread,
    }
    auth = AuthInfo(
        subject="alice",
        org="test-org",
        namespaces=("docs-canary",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )
    bound = current_auth_var.set(auth)
    try:
        with pytest.raises(HTTPException) as refused:
            http._checked_body(op, "r", dict(arguments))
        # MCP reads the call's `consumer` before validation (`_bind_caller_identity`).
        consumer.bind_current_consumer(arguments, auth)
        over_mcp = mcp_call._validated_input(1, op, dict(arguments), "r")
    finally:
        consumer.set_current_consumer("")
        current_auth_var.reset(bound)
    return refused.value, over_mcp, rows


_ROW_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id")


def test_the_refusal_row_of_an_op_that_retains_no_payload_holds_no_identity_or_argument_of_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of `knowledge.source.live`'s refusal holds an identity field,
    an argument or an unread name of the body: on both transports it is filed under the
    token's org with no namespace, agent, user, session or `memory_key`, and the one
    string of the body it holds is the `consumer` tag the transport read."""
    refused, over_mcp, rows = _live_refusal_rows(monkeypatch, {"\ud800name-canary": True})
    assert refused.status_code == 422
    assert refused.detail == _refusal()
    live = "knowledge.source.live"
    assert over_mcp["result"]["structuredContent"] == {**_refusal(), "op": live}
    assert len(rows) == 2
    for row in rows:
        assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
        filed = {column: getattr(row, column) for column in _ROW_IDENTITY}
        assert filed == {"org": "test-org", **dict.fromkeys(_ROW_IDENTITY[1:], "-")}
        assert row.memory_key == ""
        assert row.consumer == "consumer-canary"
        held = [text for text in _strings(dataclasses.asdict(row)) if "canary" in text]
        assert held == ["consumer-canary"]


def test_another_refusal_of_an_op_that_retains_no_payload_is_filed_under_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a refusal of `knowledge.source.live` other than the one for names that
    cannot be listed stops naming the call's identity: the refusal of a time field the
    op cannot honour is filed under the body's namespace, agent, user and session, with
    no argument."""
    refused, over_mcp, rows = _live_refusal_rows(monkeypatch, {"as_of": "2026-01-01"})
    assert refused.detail["code"] == "PAST_TIME_UNSUPPORTED"
    assert over_mcp["result"]["structuredContent"]["code"] == "PAST_TIME_UNSUPPORTED"
    assert len(rows) == 2
    for row in rows:
        assert (row.success, row.error_code) == (False, "PAST_TIME_UNSUPPORTED")
        assert [getattr(row, column) for column in _ROW_IDENTITY] == [
            "test-org",
            "docs-canary",
            "agent-canary",
            "user-canary",
            "session-canary",
        ]
        assert row.memory_key == ""
        assert not [text for text in _strings(row.args) if "canary" in text]


def test_no_close_match_is_looked_up_for_names_that_cannot_be_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call whose unread names cannot be listed reaches the close-match
    search: 20,000 unread names are refused without one lookup."""

    def _looked_up(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a close match was looked up for a call that is refused")

    monkeypatch.setattr(arg_check, "closest_field", _looked_up)
    monkeypatch.setattr(arg_check, "_NOTED", set())
    unread = {f"name_{i:05d}": 1 for i in range(20_000)}
    refused = arg_check.named_argument_error(_SEARCH, {**IDENT, "query": "q", **unread})
    assert refused is not None and refused.error_detail() == _refusal()
    assert arg_check._NOTED == set()


@pytest.mark.parametrize(
    ("names", "fit"),
    [
        ([], True),
        (["a" * 2044], True),
        (["a" * 2045], False),
        ([" " * 682], True),
        ([" " * 683], False),
        (["\x01" * 340], True),
        (["\x01" * 341], False),
        (["a"] * 409, True),
        (["a"] * 410, False),
        (["\ud800"], False),
        (["fits", "\ud800"], False),
        ([""], False),
        (["fits", ""], False),
        *[([c * _most(c)], True) for c in _CHARACTERS.values()],
        *[([c * (_most(c) + 1)], False) for c in _CHARACTERS.values()],
    ],
)
def test_names_fit_counts_the_longer_of_a_names_json_and_header_forms(
    names: list[str], fit: bool
) -> None:
    """Fails when a name is counted by one form only (an identifier is longest as JSON, a
    space, a quote, a backslash, a percent sign, a comma, a CR or an LF percent-encoded,
    a control character and a 2-byte or 4-byte character as a JSON escape), when the two
    bytes a name adds are not counted, or when an empty name or one UTF-8 cannot encode
    is accepted."""
    assert names_fit(names) is fit
    assert names_fit(name for name in names) is fit


def test_the_longest_name_of_each_character_is_counted_by_its_longer_form() -> None:
    """Fails when the figures the cases above are built from stop following the rule: a
    name of one character repeated holds 682 of a character that is three bytes
    percent-encoded, 340 of one that is six bytes escaped in JSON, and 170 of one that
    is twelve."""
    assert {shape: _most(character) for shape, character in _CHARACTERS.items()} == {
        "quote": 2046 // 3,
        "backslash": 2046 // 3,
        "percent": 2046 // 3,
        "comma": 2046 // 3,
        "cr": 2046 // 3,
        "lf": 2046 // 3,
        "control": 2044 // 6,
        "two-byte": 2044 // 6,
        "four-byte": 2044 // 12,
    }


def test_a_nested_objects_unknown_keys_are_listed_whole_or_left_out(
    env: dict[str, Any],
) -> None:
    """Fails when a validation tool error names a nested key that cannot be listed, or
    lists part of an object's unknown keys: such an object's keys are all left out, and
    an object whose keys can be listed keeps its suggestion."""
    op, wired = env["ops"]["apply"], env["wired"]
    call = {**IDENT, "action": "delete", "reason": "r"}
    unlisted = "\ud800zzzz"

    def _unknown(target: dict[str, Any]) -> dict[str, Any]:
        frame = _frame(wired.frames(op, {**call, "target": target}, batch=False))
        assert frame["result"]["isError"] is True
        told = frame["result"]["structuredContent"]
        assert told["code"] == "VALIDATION_FAILED" and told["errors"]
        return told["unknown"]  # type: ignore[no-any-return]

    assert _unknown({"keys": ["k"], unlisted: 1}) == {}
    assert _unknown({"memory_keys": ["k"]}) == {"target.memory_keys": "target.keys"}
    assert _unknown({"memory_keys": ["k"], unlisted: 1}) == {}
    assert env["ran"] == []


@pytest.mark.parametrize("names", ["empty", "lone-surrogate", "long", "many"])
def test_every_op_refuses_names_that_cannot_be_listed(names: str) -> None:
    """Fails, naming the op, when an op's input keeps or forbids extra keys, so its
    unread names are not the ones this bound reads. An op's input does neither: every
    client adds `consumer` or identity fields to an op's body, which an input that
    forbids extra keys refuses. A route's body or a nested model may be a `ClosedModel`."""
    served = [
        op.name
        for op in ALL_OPERATIONS
        if (refused := arg_check.named_argument_error(op, dict(_UNLISTED[names]))) is None
        or refused.error_detail() != _refusal()
    ]
    assert served == []


# Each function that reads or echoes a call's unknown keys, with why the keys it reads
# can be listed.
_ECHO_SITES: dict[str, str] = {
    "transport/arg_check.py::unknown_args": "sorts `unread_keys` for the callers below",
    "transport/arg_check.py::unlisted_names_refusal": "the check itself",
    "transport/arg_check.py::ignored_block": "called after `named_argument_error`",
    "transport/arg_check.py::search_ignored_block": "called after `named_argument_error`",
    "transport/arg_check.py::named_argument_error": "the block it reads follows the check",
    "transport/arg_check.py::response_body": "a served call passed `named_argument_error`",
    "transport/arg_check.py::header_value": "a served call passed `named_argument_error`",
    "transport/arg_feedback.py::_walk_guesses": "checks `names_fit` at each level",
    "transport/arg_feedback.py::feedback": "reads what `_walk_guesses` kept",
    "transport/gates.py::with_single_user_identity": "HTTP calls it after `_checked_body`",
    "transport/http.py::_validate_payload": "a dict body passed `_checked_body`; another reads none",
    "transport/http.py::_handled_within_budget": "reads them only in `added`, below",
    "transport/http.py::added": "measures a served call's notes; its body passed `_checked_body`",
    "transport/lean_results.py::_with_ignored_args": "a served call passed the check",
    "transport/mcp_outcome.py::_search_answer": "a served call passed the check",
    "transport/mcp_outcome.py::reply_adds": "a served call passed the check",
    "knowledge/app/composites.py::_unread": "names a part's keys only when `names_fit` holds",
    "memory/api/models_webhook.py::_filter_in_events": "names the key through `quoted_name`, "
    "which checks `names_fit`",
    "operations/arguments.py::unread_paths": "names none; its caller is `_unread` above",
}
_ECHO_CALLS = frozenset(
    {
        "unknown_args",
        "unread_keys",
        "unread_paths",
        "_unknown_nested_keys",
        "ignored_block",
        "search_ignored_block",
        "did_you_mean",
        "guesses",
    }
)


_ECHO_MODULES = ("arg_check", "arg_feedback")
# What a module that reads a call's unknown keys names: one of the two, or a reader
# `server.operations.arguments` holds for the modules that may not import the transport.
_ECHO_NAMES = (*_ECHO_MODULES, "unread_keys", "unread_paths")


def _echo_sites() -> set[str]:
    """`path::function` of every function under `server/` that calls one of
    `_ECHO_CALLS`, in the two modules that define them and each module that names one of
    `_ECHO_NAMES`."""
    found: set[str] = set()
    for path in sorted(_SERVER.rglob("*.py")):
        source = path.read_text()
        if path.stem not in _ECHO_MODULES and not any(m in source for m in _ECHO_NAMES):
            continue
        for scope in ast.walk(ast.parse(source)):
            if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(scope):
                called = getattr(node, "func", None) if isinstance(node, ast.Call) else None
                name = getattr(called, "id", None) or getattr(called, "attr", None)
                if name in _ECHO_CALLS:
                    found.add(f"{path.relative_to(_SERVER).as_posix()}::{scope.name}")
    return found


def test_every_reader_of_unknown_keys_is_listed_with_its_reason() -> None:
    """Fails when a function starts to read a call's unknown keys: list it in
    `_ECHO_SITES` with why the keys it reads passed `names_fit`, or check them there."""
    assert _echo_sites() == set(_ECHO_SITES)


def test_every_field_name_of_the_registry_can_be_listed() -> None:
    """Fails when an op gains a field whose name alone cannot be listed, or when the 55
    longest field names no longer fit together."""
    names = {name for op in ALL_OPERATIONS for name in op.input_model.model_fields}
    assert [name for name in sorted(names) if not names_fit([name])] == []
    assert names_fit(sorted(names, key=len, reverse=True)[:55])


@pytest.mark.parametrize(
    ("answer", "sent_to"),
    [
        ("memory.get", "memory.delete"),
        ("memory.get", "memory.update"),
        ("memory.get", "memory.set"),
        ("memory.ask", "memory.search"),
    ],
)
def test_a_whole_answer_sent_back_as_arguments_can_be_listed(answer: str, sent_to: str) -> None:
    """Fails, naming the pair, when an answer gains fields until a client that sends the
    whole answer back as another op's arguments would be refused: the fields that op
    does not read must fit the bound."""
    fields = dict.fromkeys(OPERATIONS_BY_NAME[answer].output_model.model_fields, 1)
    unread = arg_check.unknown_args(OPERATIONS_BY_NAME[sent_to].input_model, fields)
    assert unread and names_fit(unread)
