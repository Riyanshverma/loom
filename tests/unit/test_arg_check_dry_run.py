"""A state-changing op sent `dry_run` or `preview_sha256` it has no field for refuses the
call (`arg_check.DRY_RUN_KEYS`): the caller asked for nothing to change, so serving the
call for real would make the change it asked not to make. A client of a newer release
can send either key to a replica of this one. A read-only op serves the call and names the
key; an op that has the field is unaffected."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from pydantic import BaseModel

from server.core.listed_names import quoted_name
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check
from tests.unit.nesting_transports import IDENT, probe, wire

_GRANT = OPERATIONS_BY_NAME["grants.approve"]
_SET = OPERATIONS_BY_NAME["memory.set"]


class _Ran(BaseModel):
    ran: bool = True


class _Read(BaseModel):
    org: str
    namespace: str
    agent: str = "-"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ran: list[str] = []

    def _handler(name: str) -> Any:
        async def _run(_inp: Any) -> _Ran:
            ran.append(name)
            return _Ran()

        return _run

    ops = {
        "grant": probe("test.dry_grant", _GRANT.input_model, _Ran, _handler("grant")),
        "set": probe("test.dry_set", _SET.input_model, _Ran, _handler("set")),
        # idempotent, at the viewer floor and writing nothing: read-only
        "read": replace(
            probe("test.dry_read", _Read, _Ran, _handler("read"), writes=False), idempotent=True
        ),
    }
    assert ops["read"].read_only and not ops["grant"].read_only
    return {"ops": ops, "ran": ran, "wired": wire(monkeypatch, list(ops.values()))}


def _message(op_name: str, keys: list[str]) -> str:
    sent = "them" if len(keys) > 1 else "it"
    return (
        f"{op_name} does not take {', '.join(quoted_name(k) for k in keys)} on this server; "
        f"nothing was changed. Send the call without {sent} to make the change, or retry once "
        "every replica runs a release that previews this op."
    )


@pytest.mark.parametrize(
    "extra",
    [{"dry_run": True}, {"preview_sha256": "ab" * 32}, {"dry_run": True, "preview_sha256": "x"}],
)
def test_a_write_without_the_field_refuses_the_key_and_runs_nothing(
    env: dict[str, Any], extra: dict[str, Any]
) -> None:
    op = env["ops"]["grant"]
    body = {"org": "o", "namespace": "n", "subject": "bob", "role": "viewer", **extra}
    keys = sorted(extra)
    over_http = env["wired"].post(op, body, "dry-http")
    over_mcp = env["wired"].call(op, body, "dry-mcp")
    want = {"code": "UNKNOWN_ARGUMENT", "message": _message(op.name, keys), "ignored_args": keys}
    assert over_http.status_code == 422, over_http.text
    assert over_http.json() == {"detail": want}
    assert over_mcp["isError"] is True
    assert over_mcp["structuredContent"] == {**want, "op": op.name}
    assert env["ran"] == [] and env["wired"].hashed == []


def test_the_registered_op_refuses_before_validation() -> None:
    refused = arg_check.named_argument_error(
        _GRANT, {"org": "o", "namespace": "n", "subject": "bob", "role": "viewer", "dry_run": True}
    )
    assert refused is not None
    assert refused.error_detail() == {
        "code": "UNKNOWN_ARGUMENT",
        "message": _message("grants.approve", ["dry_run"]),
        "ignored_args": ["dry_run"],
    }


def test_the_refusal_names_every_unknown_key_in_ignored_args(env: dict[str, Any]) -> None:
    op = env["ops"]["grant"]
    body = {"org": "o", "namespace": "n", "subject": "bob", "role": "viewer", "dry_run": True}
    body["stray"] = 1
    over_http = env["wired"].post(op, body)
    assert over_http.status_code == 422
    detail = over_http.json()["detail"]
    assert detail["message"] == _message(op.name, ["dry_run"])
    assert sorted(detail["ignored_args"]) == ["dry_run", "stray"]
    assert env["ran"] == []


def test_a_read_only_op_serves_the_key_and_names_it(env: dict[str, Any]) -> None:
    op = env["ops"]["read"]
    served = env["wired"].post(op, {**IDENT, "dry_run": True})
    assert served.status_code == 200, served.text
    assert served.json()["ignored_args"] == ["dry_run"]
    assert env["ran"] == ["read"]


def test_an_op_with_the_field_is_unaffected(env: dict[str, Any]) -> None:
    op = env["ops"]["set"]
    body = {**IDENT, "memory_key": "k", "value": "v", "dry_run": True}
    served = env["wired"].post(op, body)
    assert served.status_code == 200, served.text
    assert "ignored_args" not in served.json()
    assert env["ran"] == ["set"]
