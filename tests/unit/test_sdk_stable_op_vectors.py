"""The Python SDK sends and parses every field of every op with a contract.

`sdk/testdata/stable_op_vectors.json` holds, per pinned op, one request per input field and
one answer holding every output field (`scripts/codegen/contract_vectors.py`). Each request
goes through the generated `agent.client.<group>.<method>`, from an Agent of the file's
identity, and must reach the server as the body beside that identity, and the answer must
come back as sent. Each op names the identity keys its input takes, which its requests are
validated with. The TypeScript, Ruby, Rust and Go suites read the same file.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent
from loom.ops import OPS
from pydantic import BaseModel, field_validator

from scripts.codegen import contract_vectors
from scripts.codegen.contract_vectors import TARGET, build, check_declarations, requests, response
from scripts.codegen.sdk_py_client_gen import split_op
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

VECTORS = Path(__file__).resolve().parents[2] / "sdk" / "testdata" / "stable_op_vectors.json"
# The identity and session keys the Agent adds to every call; one a request's body holds
# (an answer's `run_id`) is compared as sent.
STAMPED = frozenset({"org", "namespace", "agent", "user_id", "session_id", "run_id", "consumer"})
# The models a request reaches only through a later branch of a union: the generator takes
# the first branch, and the typed SDKs carry the union's value as raw JSON.
UNION_ONLY = frozenset({"FacetRange"})


def _file() -> dict[str, Any]:
    return dict(json.loads(VECTORS.read_text(encoding="utf-8")))


def _ops() -> list[dict[str, Any]]:
    return list(_file()["ops"])


def _set_fields(value: Any) -> Iterator[tuple[str, str]]:
    """(model, field) for each field set on `value` and on every model it holds."""
    if isinstance(value, BaseModel):
        fields = type(value).model_fields
        for name in value.model_fields_set:
            yield type(value).__name__, fields[name].alias or name
            yield from _set_fields(getattr(value, name))
    elif isinstance(value, dict):
        for item in value.values():
            yield from _set_fields(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _set_fields(item)


def test_the_file_is_current() -> None:
    assert TARGET.is_current(build()), "run python scripts/codegen/contract_vectors.py"


def test_a_refused_answer_stops_naming_the_op_and_the_field() -> None:
    """An answer the output model refuses stops the generator as a refused request does."""

    class Refusing(BaseModel):
        code: str

        @field_validator("code")
        @classmethod
        def _unknown(cls, value: str) -> str:
            raise ValueError("not a known code")

    op = dataclasses.replace(OPERATIONS_BY_NAME["search.query"], output_model=Refusing)
    with pytest.raises(SystemExit, match=r"^search\.query: the response is refused at code "):
        response(op)


def test_a_validator_refusal_names_the_declarations_and_the_values_that_fix_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """live.query without its `BASES` entry: its validator takes exactly one of calls and
    handle, and names no field, so the stop names every remedy."""
    monkeypatch.setattr(contract_vectors, "BASES", {})
    with pytest.raises(SystemExit) as stop:
        requests(OPERATIONS_BY_NAME["live.query"])
    message = str(stop.value)
    assert re.match(r"live\.query: the request for \w+ is refused \(", message)
    assert all(name in message for name in ("COMPANIONS", "BASES", "Field(examples", "EXAMPLES"))


@pytest.mark.parametrize(
    ("table", "entry", "error"),
    [
        ("EXAMPLES", {"memory.list": {"prefix": ("x",)}}, "EXAMPLES: memory.list is no op with"),
        ("EXAMPLES", {"live.query": {"cells": ([],)}}, "EXAMPLES: live.query has no field cells"),
        (
            "EXAMPLES",
            {"assistant.feedback.submit": {"run_id": ("x",)}},
            "EXAMPLES: assistant.feedback.submit run_id has examples of its own",
        ),
        ("BASES", {"memory.list": {"*": ("prefix",)}}, "BASES: memory.list is no op with"),
        ("BASES", {"live.query": {"cells": ("handle",)}}, "BASES: live.query has no field cells"),
        ("BASES", {"live.query": {"*": ("cells",)}}, "BASES: live.query has no field cells"),
        ("COMPANIONS", {"reply_sets": ("reply_offset",)}, "COMPANIONS: no op with a contract"),
        ("COMPANIONS", {"reply_set": ("cells",)}, r"COMPANIONS: \S+ has reply_set and no field"),
    ],
)
def test_a_declaration_names_an_op_with_a_contract_and_its_fields(
    monkeypatch: pytest.MonkeyPatch, table: str, entry: dict[str, Any], error: str
) -> None:
    monkeypatch.setattr(contract_vectors, table, entry)
    with pytest.raises(SystemExit, match=f"^{error}"):
        check_declarations([op for op in ALL_OPERATIONS if op.contract])


def test_the_file_holds_every_pinned_op_of_the_sdk() -> None:
    ops = {vector["op"]: vector["contract"] for vector in _ops()}
    assert ops == {name: spec.contract for name, spec in OPS.items() if spec.contract}


@pytest.mark.parametrize("vector", _ops(), ids=lambda vector: str(vector["op"]))
def test_the_requests_send_every_field_of_each_nested_model(vector: dict[str, Any]) -> None:
    """A nested model's every field reaches the SDKs in some request, so a typed SDK that
    drops one fails its round trip."""
    model = OPERATIONS_BY_NAME[vector["op"]].input_model
    defs = model.model_json_schema().get("$defs", {})
    nested = {
        (name, field)
        for name, node in defs.items()
        if name not in UNION_ONLY
        for field in node.get("properties", ())
    }
    sent = {
        pair
        for request in vector["requests"]
        for pair in _set_fields(model.model_validate({**vector["identity"], **request["body"]}))
    }
    assert sorted(nested - sent) == []


@pytest.mark.parametrize("vector", _ops(), ids=lambda vector: str(vector["op"]))
async def test_each_request_is_sent_and_the_answer_parsed(
    monkeypatch: pytest.MonkeyPatch, vector: dict[str, Any]
) -> None:
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=vector["response"])

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=transport)
    )
    identity = _file()["identity"]
    async with Agent(
        identity["org"],
        identity["namespace"],
        identity["agent"],
        base_url="http://loom.test",
        api_key="k",
    ) as agent:
        group, method = split_op(vector["op"])
        call = getattr(getattr(agent.client, group), method)
        for request in vector["requests"]:
            answer = await call(dict(request["body"]))
            body = {k: v for k, v in sent[-1].items() if k in request["body"] or k not in STAMPED}
            assert body == request["body"], (vector["op"], request["field"])
            assert answer == vector["response"], (vector["op"], request["field"])
    assert len(sent) == len(vector["requests"])
