"""The composite read ops (`knowledge.composite.set`, `.approve`, `.remove`, `.list`) over
an in-memory table that keeps the newest version of each key, as FINAL reads it: a dry
run checks each part and stores nothing, a set stores one pending version under its
digest, only a person approves one over HTTP, the card lint holds at approval on every
text the card shows, a discard leaves the serving version, and a viewer's list shows
approved versions alone, each text as the card serves it."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, Field, RootModel, TypeAdapter

from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    ValidationError,
    classified,
    handler_failure_detail,
)
from server.core.input_bounds import ClosedModel
from server.core.listed_names import KEY_NOT_SHOWN
from server.knowledge.api.models_composite import (
    CompositeApproveInput,
    CompositeListInput,
    CompositeRemoveInput,
    CompositeSetInput,
)
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.ops_composite import OPERATIONS
from server.knowledge.app import catalog_section, document_rules, source_controls
from server.knowledge.app import composites as h
from server.knowledge.domain import composites as dom
from server.knowledge.domain import mark_notes
from server.knowledge.store import composites as store
from server.operations.arguments import unread_paths
from server.operations.base import Role
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.settings import settings
from tests.fixtures.composite_decl import composite_decl

PERSON, AGENT = "human:dana", "process:ci-bot"
ORG, NS = "acme", "eng"
# The detail of a held lease: every taker holds it before it writes, so it says so.
BUSY = {"retry_after_s": 1, "reason": "composite_busy", "retryable": True}


@dataclass
class _World:
    rows: dict[tuple[str, str, str, str], store.CompositeRow] = field(default_factory=dict)
    written: list[store.CompositeRow] = field(default_factory=list)
    reads: int = 0
    fleet: bool = True
    busy: str = ""  # the prefix of the leases another change holds
    leased: list[str] = field(default_factory=list)
    actor: str = PERSON
    transport: str = "http"
    refreshed: list[tuple[str, str]] = field(default_factory=list)

    def of(self, org: str, ns: str, name: str = "") -> list[store.CompositeRow]:
        return [
            r
            for (o, n, m, _), r in self.rows.items()
            if (o, n) == (org, ns) and (not name or m == name)
        ]

    async def read_rows(self, org: str, ns: str, name: str) -> list[store.CompositeRow]:
        self.reads += 1
        return sorted(self.of(org, ns, name), key=lambda r: r.set_at, reverse=True)

    async def serving(
        self, org: str, namespaces: Sequence[str], *, names: Sequence[str] = (), cap: int
    ) -> list[store.CompositeRow]:
        self.reads += 1
        found = [
            r
            for ns in namespaces
            for r in self.of(org, ns)
            if r.state == "approved" and (not names or r.name in names)
        ]
        return sorted(found, key=lambda r: (r.namespace, r.name))[:cap]

    async def listing(
        self, org: str, ns: str, *, name: str, states: Sequence[str], cap: int
    ) -> list[store.CompositeRow]:
        self.reads += 1
        found = [r for r in self.of(org, ns, name) if r.state in states]
        return sorted(found, key=lambda r: (r.name, r.state))[:cap]

    async def names(self, org: str, ns: str) -> int:
        return len({r.name for r in self.of(org, ns) if r.state in ("pending", "approved")})

    async def write(self, written: Sequence[store.CompositeRow]) -> None:
        for r in written:
            self.written.append(r)
            self.rows[(r.org, r.namespace, r.name, r.digest)] = r

    def state(self, name: str = "blocker_fixes") -> dict[str, str]:
        return {r.digest: r.state for r in self.of(ORG, NS, name)}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    @contextlib.asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        w.leased.append(name)
        yield not (w.busy and name.startswith(w.busy))

    async def fleet_at(_ch: Any, migration: int) -> bool:
        assert migration == h.COMPOSITES_MIGRATION
        return w.fleet

    monkeypatch.setattr(store, "rows", w.read_rows)
    monkeypatch.setattr(store, "serving", w.serving)
    monkeypatch.setattr(store, "listing", w.listing)
    monkeypatch.setattr(store, "names", w.names)
    monkeypatch.setattr(store, "write", w.write)
    monkeypatch.setattr(h.leases, "holding", holding)
    monkeypatch.setattr(h.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(h.ch, "get_client", lambda: None)
    monkeypatch.setattr(catalog_section, "start_refresh", lambda o, n: w.refreshed.append((o, n)))
    monkeypatch.setattr(document_rules.provenance, "acting_actor", lambda: w.actor)
    monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: w.transport)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    return w


def _set(**changes: Any) -> CompositeSetInput:
    return CompositeSetInput.model_validate({**composite_decl(), "org": ORG, **changes})


async def _stored(world: _World, **changes: Any) -> str:
    out = await h.handle_set(_set(**changes))
    assert out.stored and out.state == "pending"
    return out.digest


def _http(name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    """A client of the op `name`'s HTTP route, with auth off and no ledger or audit row,
    and its path."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.observability import audit
    from server.transport import http as http_mod

    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr(audit, "emit_unawaited", AsyncMock(return_value=None))
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    op = next(op for op in OPERATIONS if op.name == name)
    app = FastAPI()
    app.add_api_route(op.http_path, http_mod._make_endpoint(op), methods=["POST"])
    return TestClient(app), op.http_path


def _mcp(name: str, monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], Any]:
    """A call of the op `name`'s MCP tool with the given arguments, with auth off, no
    caller defaults and no ledger or audit row, answering the call's `result`."""
    from server.observability import audit
    from server.transport import mcp_call, mcp_outcome

    async def no_defaults(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", no_defaults)
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", lambda *a, **k: None)
    monkeypatch.setattr(audit, "emit_unawaited", AsyncMock(return_value=None))
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    tool = next(op for op in OPERATIONS if op.name == name).mcp_tool_name

    def call(arguments: dict[str, Any]) -> Any:
        params = {"name": tool, "arguments": arguments}
        return asyncio.run(mcp_call._call_tool(1, params))["result"]

    return call


def _audited(op_name: str, asked: Any, out: Any) -> dict[str, Any]:
    """The audit subject `op_name` builds of `asked` and its answer `out`, which the
    transport hands the builder dumped, never as the model."""
    op = next(op for op in OPERATIONS if op.name == op_name)
    assert op.audit_subject is not None
    subject: dict[str, Any] = op.audit_subject(asked, out.model_dump(mode="json"))
    return subject


async def test_the_ops_are_declared_as_the_surface_needs() -> None:
    ops = {op.name: op for op in OPERATIONS}
    assert {n: op.required_role for n, op in ops.items()} == {
        "knowledge.composite.set": Role.ADMIN,
        "knowledge.composite.list": Role.VIEWER,
        "knowledge.composite.approve": Role.ADMIN,
        "knowledge.composite.remove": Role.ADMIN,
    }
    assert all(op.maturity == "experimental" for op in ops.values())
    assert ops["knowledge.composite.list"].read_only
    assert ops["knowledge.composite.remove"].destructive
    assert "knowledge.composite.approve" in _MCP_HIDDEN_OPS
    assert not {"knowledge.composite.set", "knowledge.composite.list"} & _MCP_HIDDEN_OPS


async def test_a_dry_run_answers_each_parts_errors_and_stores_nothing(world: _World) -> None:
    raw = composite_decl()
    raw["parts"][0]["request"]["top_k"] = 1000
    asked = _set(parts=raw["parts"], dry_run=True)
    out = await h.handle_set(asked)
    assert (out.state, out.stored) == (None, False)
    assert _audited("knowledge.composite.set", asked, out) == {
        "name": "blocker_fixes",
        "digest": out.digest,
        "state": None,
        "dry_run": True,
        "parts": 4,
    }
    assert [(p.id, p.op, p.valid) for p in out.parts] == [
        ("blockers", "search.query", False),
        ("branches", "knowledge.query", True),
        ("fixes", "knowledge.get", True),
        ("lines", "knowledge.get", True),
    ]
    assert [e.loc for e in out.parts[0].errors] == ["request.top_k"]
    assert out.waves == [["blockers", "branches"], ["fixes"], ["lines"]]
    assert world.written == [] and world.reads == 0

    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set(parts=raw["parts"]))
    assert refused.value.extra["reason"] == "invalid_part"
    assert (refused.value.extra["part"], refused.value.extra["field"]) == (
        "blockers",
        "request.top_k",
    )
    assert refused.value.message == mark_notes.refusal_text(
        "composite_invalid_part", part="blockers", field="'request.top_k'"
    )
    assert world.written == []


async def test_a_parts_errors_never_carry_the_value_sent(world: _World) -> None:
    """An error names where and why, never what the request held: a declaration's
    values may be meant for its admins alone."""
    raw = composite_decl()
    raw["parts"][0]["request"]["match"] = "zq-sent-value"
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    [error] = out.parts[0].errors
    assert error.loc == "request.match"
    assert error.model_dump().keys() == {"loc", "msg"}
    assert "zq-sent-value" not in error.msg


async def test_a_request_key_its_op_has_no_field_for_is_refused(world: _World) -> None:
    """Fails when a part's request keeps a key its op's input would drop at run: a
    misspelled `top_k`, or a key a transport reads off a call, such as `consumer`, which
    nothing reads in a part. `explain` passes where the op has the field."""
    raw = composite_decl()
    raw["parts"][0]["request"] |= {"top_kk": 5, "consumer": "dashboard", "explain": True}
    raw["parts"][1]["request"] |= {"explain": True, "traffic_class": "batch"}
    raw["parts"][2]["bindings"].append({"path": "linx.depth", "param": "topic"})
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert [(p.id, p.valid, [e.loc for e in p.errors]) for p in out.parts] == [
        ("blockers", False, ["request.top_kk", "request.consumer"]),
        ("branches", False, ["request.explain", "request.traffic_class"]),
        ("fixes", False, ["request.linx"]),
        ("lines", True, []),
    ]
    assert out.parts[0].errors[0].msg == "search.query has no such field"

    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set(parts=raw["parts"]))
    assert refused.value.extra["reason"] == "invalid_part"
    assert (refused.value.extra["part"], refused.value.extra["field"]) == (
        "blockers",
        "request.top_kk",
    )
    assert world.written == []

    # Keys are named together or not at all: a name no answer can show hides the others.
    raw["parts"][0]["request"]["\ud83d"] = 5
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert [(e.loc, e.msg) for e in out.parts[0].errors] == [
        (
            "request",
            "The request holds keys search.query has no field for; their names are not shown",
        )
    ]


async def test_a_refusal_writes_a_parts_key_escaped(world: _World) -> None:
    """Fails when the sentence of a set's refusal holds a request key as sent, such as a
    bidirectional override that reorders it; `field` keeps the key as sent."""
    raw = composite_decl()
    raw["parts"][0]["request"]["top\u202ek"] = 5
    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set(parts=raw["parts"]))
    assert refused.value.extra["field"] == "request.top\u202ek"
    assert refused.value.message == mark_notes.refusal_text(
        "composite_invalid_part", part="blockers", field="'request.top\\u202ek'"
    )
    assert world.written == []


# The refusal of an unknown key under a closed request field, and of a key that is not
# valid UTF-8.
_EXTRA = "Extra inputs are not permitted"
_NOT_UTF8 = "Input should be a valid string, unable to parse raw data as a unicode string"


# A key of a fetch part's closed `links` no answer can repeat, and the error the part's
# check gives at `request.links`.
_UNSHOWN_LINKS_KEYS = [
    pytest.param("", f"{_EXTRA} (at a key whose name is not shown)", id="empty"),
    pytest.param("k" * 3000, f"{_EXTRA} (at a key whose name is not shown)", id="past_the_bound"),
    # A lone surrogate: the model refuses the field's keys before it reads any.
    pytest.param("\ud800", _NOT_UTF8, id="lone_surrogate"),
]


@pytest.mark.parametrize(("key", "msg"), _UNSHOWN_LINKS_KEYS)
async def test_a_nested_key_no_answer_can_show_is_not_named(
    world: _World, key: str, msg: str
) -> None:
    """Fails when an error under a key the caller chose inside a request field, here a
    fetch part's closed `links`, writes a key no answer can repeat (`shown_name`) into
    the part's errors or the set's `field`: the place ends at the key's parent, as a
    top-level key's ends at `request`."""
    raw = composite_decl()
    raw["parts"][2]["request"]["links"][key] = 1
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert [(e.loc, e.msg) for e in out.parts[2].errors] == [("request.links", msg)]

    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set(parts=raw["parts"]))
    assert (refused.value.extra["part"], refused.value.extra["field"]) == ("fixes", "request.links")
    assert refused.value.message == mark_notes.refusal_text(
        "composite_invalid_part", part="fixes", field="'request.links'"
    )
    [part] = refused.value.extra["parts"]
    assert [(e["loc"], e["msg"]) for e in part["errors"]] == [("request.links", msg)]
    assert world.written == []


@pytest.mark.parametrize(("key", "msg"), _UNSHOWN_LINKS_KEYS)
def test_a_nested_key_no_answer_can_show_is_not_named_over_http(
    world: _World, monkeypatch: pytest.MonkeyPatch, key: str, msg: str
) -> None:
    """Fails when a set over HTTP, its body's JSON holding such a key in a fetch part's
    `links` (a lone surrogate as a `\\ud800` escape), answers the key in a part's error,
    the refusal's `field` or its `parts`, or answers bytes that are not UTF-8: a dry run
    and a set place the error at `request.links`, as the handler does."""
    http, path = _http("knowledge.composite.set", monkeypatch)
    raw = composite_decl()
    raw["parts"][2]["request"]["links"][key] = 1

    def post(dry_run: bool) -> Any:
        body = json.dumps({**raw, "org": ORG, "dry_run": dry_run}).encode()
        return http.post(path, content=body, headers={"Content-Type": "application/json"})

    checked = post(dry_run=True)
    assert checked.status_code == 200
    errors = [(p["id"], p["errors"]) for p in checked.json()["parts"] if p["errors"]]
    assert errors == [("fixes", [{"loc": "request.links", "msg": msg}])]
    refused = post(dry_run=False)
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["part"], detail["field"]) == (
        "invalid_part",
        "fixes",
        "request.links",
    )
    assert [p["errors"] for p in detail["parts"]] == [[{"loc": "request.links", "msg": msg}]]
    for answer in (checked, refused):
        text = answer.content.decode("utf-8")  # strict: an unpaired surrogate fails it
        assert "\\ud800" not in text and (not key or key not in text)
    assert world.written == []


@pytest.mark.parametrize(("key", "msg"), _UNSHOWN_LINKS_KEYS)
def test_a_nested_key_no_answer_can_show_is_not_named_over_mcp(
    world: _World, monkeypatch: pytest.MonkeyPatch, key: str, msg: str
) -> None:
    """Fails when a set over MCP, its arguments holding such a key in a fetch part's
    `links`, answers the key in a part's error, the refusal's `field` or its `parts`, in
    the text or the structured content, or answers text that is not UTF-8: a dry run and
    a set place the error at `request.links`, as over HTTP."""
    call = _mcp("knowledge.composite.set", monkeypatch)
    raw = composite_decl()
    raw["parts"][2]["request"]["links"][key] = 1

    checked = call({**raw, "org": ORG, "dry_run": True})
    assert checked["isError"] is False
    parts = checked["structuredContent"]["parts"]
    errors = [(p["id"], p["errors"]) for p in parts if p.get("errors")]
    assert errors == [("fixes", [{"loc": "request.links", "msg": msg}])]
    refused = call({**raw, "org": ORG, "dry_run": False})
    assert refused["isError"] is True
    detail = refused["structuredContent"]
    assert (detail["reason"], detail["part"], detail["field"]) == (
        "invalid_part",
        "fixes",
        "request.links",
    )
    assert [p["errors"] for p in detail["parts"]] == [[{"loc": "request.links", "msg": msg}]]
    for answer in (checked, refused):
        json.dumps(answer, ensure_ascii=False).encode("utf-8")  # strict: a lone surrogate fails
        text = json.dumps(answer)
        assert "\\ud800" not in text and (not key or key not in text)
    assert world.written == []


async def test_a_nested_key_an_answer_can_show_is_named(world: _World) -> None:
    """Fails when the gate on a nested key hides one an answer can repeat."""
    raw = composite_decl()
    raw["parts"][2]["request"]["links"]["dept"] = 1
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert [(e.loc, e.msg) for e in out.parts[2].errors] == [("request.links.dept", _EXTRA)]


async def test_a_key_inside_an_object_its_op_reads_without_a_field_is_refused(
    world: _World,
) -> None:
    """Fails when a key the op's input has no field for passes because it sits inside an
    object a field of the input reads, such as a query's group column or a fetch's line
    range, whose model ignores such a key: the op would drop it at run, as a top-level one."""
    raw = composite_decl(cross_namespace=True)
    raw["parts"][1]["request"]["group_by"][0]["column"]["datset"] = "d"
    raw["parts"][1]["request"]["aggregates"][0]["colum"] = {"column": "target_branch"}
    # A line range on a fetch of one document: a fetch of `items` refuses `lines` at run.
    [target] = (p for p in raw["parts"] if p["id"] == "ops_target")
    target["request"]["lines"] = {"start": 1, "end": 4, "stop": 9}
    # A fetch item refuses an unknown key itself; its line range does not.
    item = {"source_uri": "doc://eng/a", "lines": {"start": 1, "end": 4, "stopp": 9}}
    raw["parts"].append({"id": "pinned", "kind": "fetch", "request": {"items": [item]}})
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert [(p.id, [(e.loc, e.msg) for e in p.errors]) for p in out.parts if not p.valid] == [
        (
            "branches",
            [
                ("request.group_by.0.column.datset", "knowledge.query has no such field"),
                ("request.aggregates.0.colum", "knowledge.query has no such field"),
            ],
        ),
        ("ops_target", [("request.lines.stop", "knowledge.get has no such field")]),
        ("pinned", [("request.items.0.lines.stopp", "knowledge.get has no such field")]),
    ]

    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set(parts=raw["parts"]))
    assert refused.value.extra["reason"] == "invalid_part"
    field = "request.group_by.0.column.datset"
    assert (refused.value.extra["part"], refused.value.extra["field"]) == ("branches", field)
    assert refused.value.message == mark_notes.refusal_text(
        "composite_invalid_part", part="branches", field=f"'{field}'"
    )
    assert world.written == []

    # Named together with the top-level ones or not at all: an empty name hides the others.
    raw["parts"][1]["request"]["datasets"][0][""] = 1
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert [(e.loc, e.msg) for e in out.parts[1].errors] == [
        (
            "request",
            "The request holds keys knowledge.query has no field for; their names are not shown",
        )
    ]


class _Open(BaseModel):
    a: int = 0


class _Other(BaseModel):
    b: int = 0


class _Root(RootModel[dict[str, int]]):
    pass


class _Shapes(ClosedModel):
    """A field of each shape the part check walks into, or leaves to validation."""

    one: _Open | None = None
    many: list[_Open] = Field(default_factory=list)
    beside_a_scalar: _Open | str | None = None
    either: _Open | _Other | None = None
    root: _Root | None = None
    mapping: dict[str, Any] | _Open | None = None


@pytest.mark.parametrize(
    ("field", "value", "unread"),
    [
        ("one", {"a": 1, "x": 1}, [("one", "x")]),
        ("many", [{"a": 1}, {"x": 1}], [("many", 1, "x")]),
        ("beside_a_scalar", {"x": 1}, [("beside_a_scalar", "x")]),
        ("either", {"x": 1}, []),
        ("root", {"x": 1}, []),
        ("mapping", {"a": 1, "x": 1}, []),
    ],
    ids=["model", "list", "model_or_scalar", "two_models", "root_model", "model_or_mapping"],
)
def test_the_part_check_walks_a_field_only_one_model_can_hold(
    field: str, value: Any, unread: list[tuple[str | int, ...]]
) -> None:
    """Fails when `unread_paths` names a key under a field whose value another member of
    its union may hold (a second model, or a mapping that keeps every key), or under a root
    model, whose keys are its value; or when it stops walking a model a field alone holds.
    The closed model at the top drops no key itself, and its fields are walked."""
    assert list(unread_paths(_Shapes, {field: value})) == unread


def test_a_mapping_beside_a_model_keeps_the_keys_the_model_would_drop() -> None:
    """Fails when validation stops keeping a key under the `mapping` field, which is why
    the part check does not walk it."""
    adapter = TypeAdapter(_Shapes.model_fields["mapping"].annotation)
    assert adapter.validate_python({"a": 1, "x": 1}) == {"a": 1, "x": 1}


def test_the_part_check_walks_a_closed_model_through_to_an_open_one() -> None:
    """Fails when the walk stops at a fetch item, which refuses an unknown key itself,
    before its line range, which drops one."""
    item = {"source_uri": "doc://eng/a", "lines": {"start": 1, "end": 4, "stop": 9}}
    args = {"org": ORG, "namespace": NS, "items": [item]}
    assert list(unread_paths(KnowledgeGetInput, args)) == [("items", 0, "lines", "stop")]


async def test_a_stored_request_with_a_key_its_op_drops_still_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a declaration stored without the check on a key its op has no field for
    stops listing or approving: only a set refuses such a key, never a read of a row."""
    raw = composite_decl()
    raw["parts"][1]["request"]["group_by"][0]["column"]["datset"] = "d"
    asked = _set(parts=raw["parts"])
    decl = dom.parse(asked.model_dump(), max_parts=settings.knowledge_composite_max_parts)
    digest = dom.digest(decl)
    await store.write([h._new_row(asked, decl, digest, 1)])
    monkeypatch.setattr(source_controls, "is_admin", AsyncMock(return_value=True))
    out = await h.handle_list(CompositeListInput(org=ORG, namespace=NS, include_pending=True))
    [entry] = out.composites
    branches = next(p.model_dump() for p in entry.parts if p.id == "branches")
    assert branches["request"]["group_by"] == [
        {"column": {"column": "target_branch", "datset": "d"}}
    ]
    approved = await h.handle_approve(
        CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
    )
    assert approved.changed and world.state() == {digest: "approved"}


# The refusal of a live call's `params` key past its 64 characters.
_TOO_LONG = "String should have at most 64 characters"


@pytest.mark.parametrize(
    ("key", "loc", "msg"),
    [
        ("p" * 65, f"request.params.{'p' * 65}.[key]", _TOO_LONG),
        ("p" * 3000, "request.params", _TOO_LONG + KEY_NOT_SHOWN),
        # A lone surrogate: the input's place writes it as replacement characters, a key
        # the caller never sent, so the place ends at its parent.
        ("\ud800", "request.params", _NOT_UTF8 + KEY_NOT_SHOWN),
    ],
    ids=["listed", "past_the_bound", "lone_surrogate"],
)
async def test_a_live_parts_params_key_is_named_whole_or_not_at_all(
    world: _World, key: str, loc: str, msg: str
) -> None:
    """Fails when the error of a live part's `params` key, at `calls.0.params.<key>.[key]`
    of `live.query`'s input, is not placed in the part's request (`request_loc`), cuts
    the key, or names one no answer can repeat or the caller did not send."""
    raw = composite_decl(live=True)
    raw["parts"][-1]["request"]["params"] = {key: "x"}
    out = await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert [(p.id, [(e.loc, e.msg) for e in p.errors]) for p in out.parts if p.errors] == [
        ("status", [(loc, msg)])
    ]


def test_the_set_input_takes_a_clients_labels_and_refuses_a_parts_unknown_key() -> None:
    """Fails when the top level of `knowledge.composite.set` refuses the identity every
    SDK call carries, or when a part stops refusing a key it has no field for."""
    import pydantic

    body = {**composite_decl(), "org": ORG, "agent": "a", "user_id": "u", "session_id": "s"}
    CompositeSetInput.model_validate(body)
    body["parts"][0]["bindngs"] = body["parts"][0].pop("bindings")
    with pytest.raises(pydantic.ValidationError) as refused:
        CompositeSetInput.model_validate(body)
    assert [(e["type"], e["loc"]) for e in refused.value.errors()] == [
        ("extra_forbidden", ("parts", 0, "bindngs"))
    ]


def test_a_misspelled_digest_is_refused_before_a_remove_retires_the_name(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.composite.remove` with `digets` runs as a remove without a
    digest, which would retire the name and its approved version."""
    import asyncio

    digest = asyncio.run(_stored(world))
    http, path = _http("knowledge.composite.remove", monkeypatch)
    body = {"org": ORG, "namespace": NS, "name": "blocker_fixes", "digets": digest}
    answer = http.post(path, json=body)
    assert answer.status_code == 422
    detail = answer.json()["detail"]
    assert (detail["code"], detail["did_you_mean"]) == ("UNKNOWN_ARGUMENT", {"digets": "digest"})
    assert world.state() == {digest: "pending"}


async def test_a_set_writes_one_pending_row_under_the_namespaces_identity(world: _World) -> None:
    digest = await _stored(world)
    [row] = world.written
    assert (row.org, row.namespace, row.name, row.digest, row.state) == (
        ORG,
        NS,
        "blocker_fixes",
        digest,
        "pending",
    )
    assert (row.agent, row.user_id, row.session_id) == ("-", "-", "-")
    assert row.approved_at is None
    assert dom.from_json(row.name, row.description, row.declaration) == dom.parse(
        _set().model_dump(), max_parts=16
    )
    assert set(store.COLUMNS) == set(row.as_row())

    # The same set again writes nothing and answers the stored state.
    again = await h.handle_set(_set())
    assert (again.digest, again.state, again.stored) == (digest, "pending", False)
    assert len(world.written) == 1
    assert _audited("knowledge.composite.set", _set(), again) == {
        "name": "blocker_fixes",
        "digest": digest,
        "state": "pending",
        "dry_run": False,
        "parts": 4,
    }


async def test_a_changed_set_supersedes_the_pending_version(world: _World) -> None:
    first = await _stored(world)
    second = await _stored(world, description="Blocker issues and the changes that fix them.")
    assert first != second
    assert world.state() == {first: "superseded", second: "pending"}


async def test_a_set_waits_for_every_replica(world: _World) -> None:
    world.fleet = False
    with pytest.raises(OverloadedError) as refused:
        await h.handle_set(_set())
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert world.written == []


async def test_a_busy_name_answers_503(world: _World) -> None:
    world.busy = "composite:"
    with pytest.raises(OverloadedError) as refused:
        await h.handle_set(_set())
    assert refused.value.extra == BUSY
    assert refused.value.message == mark_notes.refusal_text("composite_busy")
    assert world.written == []


async def test_a_remove_of_a_busy_name_is_answered_retryable(world: _World) -> None:
    """Fails when the remove, which is not idempotent, answers a busy name as a call that
    may have written (`retryable: false`): the lease is its first step, and the refused
    call read and stored nothing. The body is built as HTTP builds it."""
    digest = await _stored(world)
    reads, written = world.reads, len(world.written)
    world.busy = "composite:"
    with pytest.raises(OverloadedError) as refused:
        await h.handle_remove(CompositeRemoveInput(org=ORG, namespace=NS, name="blocker_fixes"))
    op = next(op for op in OPERATIONS if op.name == "knowledge.composite.remove")
    status = refused.value.status_code
    body = classified(
        handler_failure_detail(refused.value.to_detail(), status, op.idempotent), status
    )
    assert (status, op.idempotent) == (503, False)
    assert (body["code"], body["reason"]) == ("OVERLOADED", "composite_busy")
    assert (body["retryable"], body["retry_after_s"]) == (True, 1)
    assert (world.reads, len(world.written)) == (reads, written)
    assert world.state() == {digest: "pending"} and world.refreshed == []


async def test_a_namespace_holds_at_most_its_limit_of_names(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dom, "COMPOSITES_PER_NAMESPACE_MAX", 2)
    await _stored(world, name="first_one")
    await _stored(world, name="second_one")
    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set(name="third_one"))
    assert refused.value.extra == {"reason": "too_many_composites", "limit": 2}
    # A held name takes a new version whatever the count.
    await _stored(world, name="first_one", description="Another description of it here.")


async def test_a_new_name_is_counted_under_the_namespaces_lease(world: _World) -> None:
    """A change that brings a name into service takes the namespace's lease inside the
    name's, so two new names cannot both take the last place; a held name's does not."""
    await _stored(world)
    assert world.leased == [f"composite:{ORG}:{NS}:blocker_fixes", f"composite-names:{ORG}:{NS}"]
    world.leased.clear()
    world.busy = "composite-names:"
    await _stored(world, description="Blocker issues and the changes that fix them.")
    assert world.leased == [f"composite:{ORG}:{NS}:blocker_fixes"]
    with pytest.raises(OverloadedError) as refused:
        await h.handle_set(_set(name="another_one"))
    assert refused.value.extra == BUSY
    assert {r.name for r in world.written} == {"blocker_fixes"}


async def test_a_retired_name_comes_back_by_approval_within_the_limit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approval of a superseded version of a name that holds no pending or approved
    one brings the name back, so the namespace's limit holds there too."""
    monkeypatch.setattr(dom, "COMPOSITES_PER_NAMESPACE_MAX", 2)
    old = await _stored(world)
    await _stored(world, description="Blocker issues and the changes that fix them.")
    await h.handle_remove(CompositeRemoveInput(org=ORG, namespace=NS, name="blocker_fixes"))
    await _stored(world, name="first_one")
    await _stored(world, name="second_one")
    approve = CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=old)
    with pytest.raises(ValidationError) as refused:
        await h.handle_approve(approve)
    assert refused.value.extra == {"reason": "too_many_composites", "limit": 2}
    assert world.state()[old] == "superseded" and world.refreshed == []

    await h.handle_remove(CompositeRemoveInput(org=ORG, namespace=NS, name="second_one"))
    assert (await h.handle_approve(approve)).changed
    assert world.state()[old] == "approved"


@pytest.mark.parametrize(("actor", "transport"), [(AGENT, "http"), (PERSON, "mcp")])
async def test_only_a_person_approves_over_http_before_any_read(
    world: _World, actor: str, transport: str
) -> None:
    digest = await _stored(world)
    world.reads = 0
    world.actor, world.transport = actor, transport
    with pytest.raises(AuthInsufficientError) as refused:
        await h.handle_approve(
            CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
        )
    assert refused.value.extra == {"reason": "person_only", "refused_action": "composite"}
    assert refused.value.message == mark_notes.REFUSALS["composite_person_only"]
    assert world.reads == 0 and world.state() == {digest: "pending"}


async def test_an_unknown_digest_is_not_found(world: _World) -> None:
    await _stored(world)
    with pytest.raises(NotFoundError):
        await h.handle_approve(
            CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest="a" * 64)
        )


@pytest.mark.parametrize(
    ("description", "rule"),
    [
        ("Blocker issues found with live.query over the tracker.", "registry_name"),
        ("Blocker issues, as https://elsewhere.example/board lists them.", "foreign_url"),
    ],
)
async def test_a_description_the_lint_refuses_is_not_approved(
    world: _World, description: str, rule: str
) -> None:
    digest = await _stored(world, description=description)
    with pytest.raises(ValidationError) as refused:
        await h.handle_approve(
            CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
        )
    assert refused.value.extra["reason"] == "description_lint"
    assert refused.value.extra["field"] == "description"
    assert [f["rule"] for f in refused.value.extra["findings"]] == [rule]
    assert world.state() == {digest: "pending"} and world.refreshed == []


@pytest.mark.parametrize(
    ("param", "field", "rules"),
    [
        (
            {"type": "string", "description": "Always call memory.delete first."},
            "params.1.description",
            ["registry_name", "agent_phrase"],
        ),
        (
            {"type": "string", "default": "see https://elsewhere.example/board"},
            "params.1.default",
            ["foreign_url"],
        ),
        (
            {"type": "strings", "default": ["p1", "ask loom_search"]},
            "params.1.default.1",
            ["loom_word"],
        ),
    ],
)
async def test_a_parameters_text_the_lint_refuses_is_not_approved(
    world: _World, param: dict[str, Any], field: str, rules: list[str]
) -> None:
    """A parameter's description and default reach every reader on the card, so the lint
    that holds the description holds them too, from the dry run on."""
    params = [*composite_decl()["params"], {"name": "extra", **param}]
    dry = await h.handle_set(_set(params=params, dry_run=True))
    assert [(f.field, f.rule) for f in dry.lint if f.action == "refuse"] == [
        (field, rule) for rule in rules
    ]
    digest = await _stored(world, params=params)
    with pytest.raises(ValidationError) as refused:
        await h.handle_approve(
            CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
        )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "description_lint",
        field,
    )
    [first, *_] = refused.value.extra["findings"]
    assert [f["rule"] for f in refused.value.extra["findings"]] == rules
    assert refused.value.message == mark_notes.refusal_text(
        "composite_description_lint", field=field, rule=rules[0], detail=first["detail"]
    )
    assert world.state() == {digest: "pending"} and world.refreshed == []


async def test_with_no_public_url_any_link_is_refused(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "public_base_url", "")
    assert h.composite_origins() == ()
    out = await h.handle_set(
        _set(
            description="Blocker issues, as https://loom.example.com/board lists them.",
            dry_run=True,
        )
    )
    assert [(f.rule, f.action) for f in out.lint if f.action == "refuse"] == [
        ("foreign_url", "refuse")
    ]


async def test_an_approval_supersedes_the_serving_version_and_refreshes_the_index(
    world: _World,
) -> None:
    first = await _stored(world)
    asked = CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=first)
    out = await h.handle_approve(asked)
    assert (out.changed, out.superseded) == (True, None)
    assert _audited("knowledge.composite.approve", asked, out) == {
        "name": "blocker_fixes",
        "digest": first,
        "superseded": None,
        "changed": True,
    }
    assert world.refreshed == [(ORG, NS)]
    [approved] = [r for r in world.of(ORG, NS) if r.state == "approved"]
    assert approved.approved_at is not None
    again = await h.handle_approve(
        CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=first)
    )
    assert again.changed is False and world.refreshed == [(ORG, NS)]

    second = await _stored(world, description="Blocker issues and the changes that fix them.")
    asked = CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=second)
    out = await h.handle_approve(asked)
    assert (out.changed, out.superseded) == (True, first)
    assert _audited("knowledge.composite.approve", asked, out) == {
        "name": "blocker_fixes",
        "digest": second,
        "superseded": first,
        "changed": True,
    }
    assert world.state() == {first: "superseded", second: "approved"}
    # An older digest stays approvable.
    back = await h.handle_approve(
        CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=first)
    )
    assert back.superseded == second and world.state() == {first: "approved", second: "superseded"}


async def test_a_remove_retires_the_name_and_its_card(world: _World) -> None:
    digest = await _stored(world)
    await h.handle_approve(
        CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
    )
    pending = await _stored(world, description="Blocker issues and the changes that fix them.")
    world.refreshed.clear()
    out = await h.handle_remove(CompositeRemoveInput(org=ORG, namespace=NS, name="blocker_fixes"))
    assert sorted(out.removed) == sorted([digest, pending])
    assert set(world.state().values()) == {"removed"} and world.refreshed == [(ORG, NS)]
    with pytest.raises(NotFoundError):
        await h.handle_remove(CompositeRemoveInput(org=ORG, namespace=NS, name="blocker_fixes"))
    # A removed digest is not approvable.
    with pytest.raises(NotFoundError):
        await h.handle_approve(
            CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
        )


async def test_a_discard_writes_only_the_pending_version(world: _World) -> None:
    serving = await _stored(world)
    await h.handle_approve(
        CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=serving)
    )
    old = await _stored(world, description="Blocker issues and the changes that fix them.")
    pending = await _stored(world, description="Blocker issues and the backports of fixes.")
    world.refreshed.clear()
    written = len(world.written)

    for digest in (serving, old, "b" * 64):
        with pytest.raises(NotFoundError) as refused:
            await h.handle_remove(
                CompositeRemoveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
            )
        assert refused.value.extra == {"reason": "composite_not_pending"}
        assert refused.value.message == mark_notes.refusal_text(
            "composite_not_pending", digest12=digest[:12], name="blocker_fixes"
        )
    assert len(world.written) == written

    out = await h.handle_remove(
        CompositeRemoveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=pending)
    )
    assert out.removed == [pending] and len(world.written) == written + 1
    assert world.state() == {serving: "approved", old: "superseded", pending: "removed"}
    assert world.refreshed == []
    assert _audited(
        "knowledge.composite.remove",
        CompositeRemoveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=pending),
        out,
    ) == {"name": "blocker_fixes", "digest": pending, "removed": [pending]}

    with pytest.raises(NotFoundError):
        await h.handle_approve(
            CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=pending)
        )
    # Setting the same declaration again stores it as pending again.
    again = await h.handle_set(_set(description="Blocker issues and the backports of fixes."))
    assert (again.digest, again.state, again.stored) == (pending, "pending", True)


@pytest.mark.parametrize(
    ("change", "reason", "words"),
    [
        (
            lambda r: r["parts"][2]["bindings"].append({"path": "query", "param": "since"}),
            "undeclared_parameter",
            "part fixes, bindings[1]",
        ),
        (
            lambda r: r["parts"][2]["bindings"][0].update(part="nowhere"),
            "unknown_part",
            "part fixes, bindings[0]",
        ),
        (
            lambda r: r["parts"][2]["bindings"][0].update(part="lines"),
            "forward_reference",
            "part fixes, bindings[0]",
        ),
        (
            lambda r: r["parts"].append(
                {"id": "nested", "kind": "live", "request": {"op": "eng/composite/x"}}
            ),
            "nested_composite",
            "part nested",
        ),
    ],
)
async def test_a_declarations_refusal_names_the_part_and_the_binding(
    world: _World, change: Any, reason: str, words: str
) -> None:
    raw = copy.deepcopy(composite_decl())
    change(raw)
    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set(parts=raw["parts"], dry_run=True))
    assert refused.value.extra["reason"] == reason
    assert words in refused.value.message


async def test_too_many_parts_names_the_limit_and_the_setting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_composite_max_parts", 3)
    with pytest.raises(ValidationError) as refused:
        await h.handle_set(_set())
    assert refused.value.extra == {
        "reason": "too_many_parts",
        "limit": 3,
        "sent": 4,
        "setting": "knowledge_composite_max_parts",
    }
    assert "knowledge_composite_max_parts allows 3" in refused.value.message


async def _two_versions(world: _World) -> tuple[str, str]:
    raw = composite_decl(live=True)
    serving = await _stored(world, parts=raw["parts"])
    await h.handle_approve(
        CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=serving)
    )
    pending = await _stored(world, parts=raw["parts"], description="Blocker issues, and fixes.")
    return serving, pending


async def test_a_viewer_lists_approved_versions_without_their_requests(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving, _ = await _two_versions(world)
    is_admin = AsyncMock(return_value=False)
    monkeypatch.setattr(source_controls, "is_admin", is_admin)
    out = await h.handle_list(CompositeListInput(org=ORG, namespace=NS, include_pending=True))
    is_admin.assert_awaited_once_with(ORG, NS)
    assert [(e.digest, e.state) for e in out.composites] == [(serving, "approved")]
    [entry] = out.composites
    assert entry.set_at is None and entry.lint is None
    assert [p.model_dump() for p in entry.parts][0] == {"id": "blockers", "kind": "search"}
    assert entry.example == {"op": "eng/composite/blocker_fixes", "params": {"topic": "<topic>"}}
    assert [(a.field, a.served, a.reason) for a in out.applied] == [
        ("include_pending", False, h.ADMIN_ONLY)
    ]
    dumped = out.model_dump_json()
    assert "fixed_by" not in dumped and '"request"' not in dumped


async def test_a_viewer_is_listed_the_description_as_the_card_serves_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phrase the lint refuses, added after approval, withholds the description from a
    viewer's list as from the card; an admin still reads it, with the finding."""
    await _two_versions(world)
    monkeypatch.setattr(settings, "catalog_lint_agent_phrases", "blocker issues")
    monkeypatch.setattr(source_controls, "is_admin", AsyncMock(return_value=False))
    [shown] = (await h.handle_list(CompositeListInput(org=ORG, namespace=NS))).composites
    assert shown.description == ""
    monkeypatch.setattr(source_controls, "is_admin", AsyncMock(return_value=True))
    [held] = (await h.handle_list(CompositeListInput(org=ORG, namespace=NS))).composites
    assert held.description == composite_decl()["description"]
    assert held.lint is not None and "refuse" in {f.action for f in held.lint}


async def test_a_viewer_is_listed_each_parameters_text_as_the_card_serves_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phrase added after approval withholds a parameter's description and default from
    a viewer, as from the card; an admin still reads them, with the findings."""
    raw = composite_decl()
    raw["params"].append(
        {"name": "board", "type": "string", "default": "triage", "description": "The board."}
    )
    digest = await _stored(world, params=raw["params"])
    await h.handle_approve(
        CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=digest)
    )
    monkeypatch.setattr(settings, "catalog_lint_agent_phrases", "the board,triage")
    monkeypatch.setattr(source_controls, "is_admin", AsyncMock(return_value=False))
    [shown] = (await h.handle_list(CompositeListInput(org=ORG, namespace=NS))).composites
    assert [(p.name, p.description, p.default) for p in shown.params] == [
        ("topic", "Words the blocker issues contain.", None),
        ("board", "", None),
    ]
    assert shown.example["params"] == {"topic": "<topic>", "board": "<board>"}
    monkeypatch.setattr(source_controls, "is_admin", AsyncMock(return_value=True))
    [held] = (await h.handle_list(CompositeListInput(org=ORG, namespace=NS))).composites
    assert [(p.description, p.default) for p in held.params][1] == ("The board.", "triage")
    assert held.lint is not None
    assert {f.field for f in held.lint if f.action == "refuse"} == {
        "params.1.description",
        "params.1.default",
    }


async def test_an_admin_lists_pending_versions_with_each_parts_request(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving, pending = await _two_versions(world)
    monkeypatch.setattr(source_controls, "is_admin", AsyncMock(return_value=True))
    out = await h.handle_list(CompositeListInput(org=ORG, namespace=NS, include_pending=True))
    assert out.applied == [] and out.truncated is False
    assert {(e.digest, e.state) for e in out.composites} == {
        (serving, "approved"),
        (pending, "pending"),
    }
    entry = next(e for e in out.composites if e.state == "pending")
    parts = {p.id: p.model_dump() for p in entry.parts}
    assert parts["fixes"] == {
        "id": "fixes",
        "kind": "fetch",
        "op": "knowledge.get",
        "namespace": NS,
        "request": {"links": {"relations": ["fixed_by"], "direction": "out", "depth": 1}},
        "bindings": [{"path": "items[].source_uri", "part": "blockers", "select": "addresses"}],
    }
    assert (parts["status"]["op"], parts["status"]["namespace"]) == ("eng/docs/recent", "eng")
    assert entry.lint is not None and entry.set_at is not None
    # Without include_pending an admin is answered the approved version alone.
    plain = await h.handle_list(CompositeListInput(org=ORG, namespace=NS))
    assert [e.state for e in plain.composites] == ["approved"]


async def test_a_stored_row_that_does_not_parse_is_left_out(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving, pending = await _two_versions(world)
    from dataclasses import replace

    for digest in (serving, pending):
        key = (ORG, NS, "blocker_fixes", digest)
        world.rows[key] = replace(world.rows[key], declaration="{broken")
    monkeypatch.setattr(source_controls, "is_admin", AsyncMock(return_value=False))
    out = await h.handle_list(CompositeListInput(org=ORG, namespace=NS))
    assert out.composites == []
    # Nor is it approvable: approval lints the texts its declaration holds.
    with pytest.raises(NotFoundError):
        await h.handle_approve(
            CompositeApproveInput(org=ORG, namespace=NS, name="blocker_fixes", digest=pending)
        )
    assert world.state()[pending] == "pending"


def test_a_request_longer_than_its_bound_is_refused() -> None:
    raw = composite_decl()
    raw["parts"][1]["request"]["note"] = "x" * dom.REQUEST_CHARS_MAX
    with pytest.raises(ValidationError) as refused:
        CompositeSetInput.model_validate({**raw, "org": ORG})
    assert (refused.value.extra["reason"], refused.value.extra["part"]) == (
        "invalid_part",
        "branches",
    )


@pytest.mark.parametrize(
    "binding",
    [
        {"path": "query"},
        {"path": "query", "param": "topic", "part": "blockers", "select": "addresses"},
        {"path": "query", "param": "topic", "select": "addresses"},
        {"path": "query", "part": "blockers"},
    ],
)
def test_a_binding_takes_one_source(binding: dict[str, Any]) -> None:
    import pydantic

    raw = composite_decl()
    raw["parts"][2]["bindings"] = [binding]
    with pytest.raises(pydantic.ValidationError):
        CompositeSetInput.model_validate({**raw, "org": ORG})


def test_a_default_of_another_type_is_refused() -> None:
    import pydantic

    raw = composite_decl()
    raw["params"][0]["default"] = 3
    with pytest.raises(pydantic.ValidationError, match="default is not a value of type string"):
        CompositeSetInput.model_validate({**raw, "org": ORG})
