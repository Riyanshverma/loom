"""Every registered operation, on both transports, admits a call only through
its gates.

The matrix is generated from `ALL_OPERATIONS`, so an operation added later
is covered without anyone listing it:

- HTTP: no bearer, a malformed Authorization header or a rejected token is a
  401 AUTH_INVALID; a body that is not JSON is a 400 and a JSON body that is
  not an object is a 422 VALIDATION_FAILED;
- HTTP and MCP: a wrong-typed `namespace` is refused naming that field
  (HTTP 422 VALIDATION_FAILED; MCP isError with the field in `errors`);
- HTTP and MCP: a caller whose role is one rank below the op's
  `required_role` is refused AUTH_INSUFFICIENT;
- MCP: an op kept off MCP is OP_NOT_ON_MCP for every caller, the op's own
  role included;
- HTTP and MCP: an org admin of another org is refused, except by the ops
  that authorize the org inside the handler (`_ORG_CHECKED_IN_HANDLER`,
  each with the test that covers its refusal);
- no refusal runs the handler, and a caller at the op's role reaches it over
  HTTP, and over MCP when the op is on MCP (the positive control that proves
  the refusals come from the gates, not from a broken probe).

The real role gate (`server.auth.authz.check_authorized`) runs. Only its
storage reads are stubbed: no namespace is restricted, org-readable or
granted, and the member-write rule admits nobody. The one stored source is
the worker assignment's, assigned the digest its body sends, so MCP's
person-field check serves that body. The limiter is off (one
namespace takes a call per op per test, and a bucket is not under test here).
The handlers are stubs.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import enum
import types
import typing
from collections.abc import Collection, Iterator, Mapping
from typing import Any
from unittest.mock import AsyncMock

import annotated_types
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import AwareDatetime, BaseModel

import server.transport.mcp_call as mcp_call
import server.transport.mcp_outcome as mcp_outcome
from server.auth.jwt import AuthInfo, TokenError
from server.core import ratelimit
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource, normalize_name
from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.settings import settings
from server.transport.mcp_config import _LOOM_ACTIVATE_TOOL_NAME, _LOOM_SEARCH_TOOL_NAME
from tests.unit.mcp_probe import STUB_ANSWERS

ORG = "acme"
NAMESPACE = "team"
_HEX = "abcdef0123456789"  # a commit sha, a batch id and a plain string at once

# Inputs the builder's placeholders fail: a validator's combination of fields, or one
# field's own constraint (a `pattern`, a string's `min_length`, a field validator); or
# what a transport serves, for the positive control (`erasure.request` on MCP).
_BODIES: dict[str, dict[str, Any]] = {
    "memory.touch": {"memory_key": "k", "clear_expiry": True},
    "memory.apply": {"target": {"keys": ["k"]}},
    # A cluster hash is 64 lower-case hex characters, and a cluster holds two members.
    "memory.consolidate_apply": {
        "clusters": [
            {
                "cluster_hash": "a" * 64,
                "canonical_key": "k",
                "canonical_value": "v",
                "members": [
                    {"memory_key": key, "memory_id": key, "content_sha256": "a" * 64}
                    for key in ("k1", "k2")
                ],
            }
        ]
    },
    # An offer's id is `uc_` and 16 lower-case hex characters.
    "memory.user_corrections.accept": {"offer_id": "uc_" + _HEX},
    "memory.user_corrections.decline": {"offer_id": "uc_" + _HEX},
    # A dismiss names an event or a memory key: one of the two.
    "memory.user_corrections.dismiss": {"event_id": "e"},
    # A change request names its memory by id or by key, and action `text` its new text.
    "memory.suggest_change": {"memory_key": "k", "value": "v"},
    # A decision names the suggestion by its fingerprint, 64 lower-case hex characters.
    "memory.change_request_decide": {"fingerprint": "a" * 64},
    "run.grade": {"run_id": "r", "grade": "pass"},
    # A declassify selects by items, by run or by filter, one of the three, and names the
    # namespaces it drops unless its filter takes the lapsed removals.
    "governance.declassify": {"run": "r", "drop_namespaces": ["legal"]},
    "run.reliance": {"run_id": "r"},
    # The item is named by its key, or a report by its id: one of the two.
    "run.revision_runs": {"key": "k"},
    # A version is decimal text, and the two name different versions.
    "run.compare_revisions": {"key": "k", "baseline": "1", "compared": "2"},
    # An answer's run id is `assistant-` and 32 lower-case hex characters.
    "assistant.feedback.submit": {"run_id": "assistant-" + "0" * 32},
    "assistant.feedback.close": {"run_id": "assistant-" + "0" * 32},
    # A search names something to search by: words, a phrase, a time window or a thread.
    "conversation.search": {"query": "q"},
    # A get names a thread or a search hit's ref: one of the two.
    "conversation.get": {"thread_id": "t"},
    # A delete names a session by its id or a ref, and confirms the id.
    "conversation.delete": {"thread_id": "t", "confirm_thread_id": "t"},
    "code.outcome": {"action": "opened_file", "trace_run_id": "r"},
    # A commit is 40 lower-case hex characters.
    "code.changed_paths": {"base_commit": "a" * 40},
    "code.scip_ingest": {"batch_id": "00000000-0000-4000-8000-000000000001"},
    # A timeline names a session or a run: one of the two.
    "code.session_timeline": {"session_id": "s"},
    # A receipt likewise.
    "session.receipt": {"session_id": "s"},
    "code.paths_ingest": {"batch_id": "00000000-0000-4000-8000-000000000001"},
    "knowledge.synthesize": {"source_uris": ["doc://a"]},
    # A dataset of kind `dataset` names its source and its id.
    "knowledge.query": {"datasets": [{"source_uri": "doc://a", "dataset_id": "d"}]},
    # MCP serves the session scope alone, so the positive control sends that one.
    "erasure.request": {
        "scope_type": "session",
        "scope_value": '{"namespace": "n", "session_id": "s"}',
    },
    # A speaker preview names one identifier of the person at least.
    "erasure.speaker_preview": {"namespaces": ["n"], "identifiers": {"emails": ["a@b.c"]}},
    # A words-kept-out entry is `sx_` and 12 hex characters.
    "erasure.suppressions_remove": {"entry_id": "sx_" + _HEX[:12]},
    # A removal request names exactly one of a transcript or thread address and a decision.
    "knowledge.reports.request_removal": {"target": {"source_uri": "doc://a"}},
    # A hold is addressed as `H-<number>`.
    "knowledge.legal_hold.update": {"hold_id": "H-1"},
    "knowledge.legal_hold.release": {"hold_id": "H-1"},
    "knowledge.legal_hold.get": {"hold_id": "H-1"},
    # A content hash is 64 lower-case hex characters, and a result names one target.
    "knowledge.suites.submit_results": {"memory_key": "k", "content_sha256": "a" * 64},
    "knowledge.suites.results": {"memory_key": "k", "content_sha256": "a" * 64},
    # A draft's id is `draft-` and 12 hex characters, as the server issues it.
    "knowledge.suites.dismiss_drafts": {"case_ids": ["draft-0123456789ab"]},
    "stewardship.review": {"if_match_sha256": "a" * 64},
    # A removal names the description read by its SHA-256, 64 lower-case hex characters.
    "namespace.remove_category": {"if_match_sha256": "a" * 64},
    # The reviewed files' `content_sha256`, 64 lower-case hex characters, as `skill.get`
    # answers it.
    "skill.review": {"approved_sha256": "a" * 64},
    # A correction's id is `cor-`, 20 hex characters, a dash and the attempt in two digits.
    "knowledge.corrections.get": {"correction_id": "cor-0123456789abcdef0123-01"},
    "knowledge.corrections.cancel": {"correction_id": "cor-0123456789abcdef0123-01"},
    "knowledge.corrections.apply": {
        "correction_id": "cor-0123456789abcdef0123-01",
        "approved_sha256": "a" * 64,
    },
    "knowledge.corrections.checkpoint": {
        "correction_id": "cor-0123456789abcdef0123-01",
        "stage": "read-the-report",
        "outcome": "completed",
    },
    "knowledge.corrections.close": {
        "correction_id": "cor-0123456789abcdef0123-01",
        "result": "no_correction_needed",
    },
    # A rule's conditions state at least one selecting predicate.
    "memory.copy_rule.set": {"conditions": {"pinned": True}},
    # An import batch id is the one `loom ingest-transcript` prints.
    "conversation.undo_import": {"batch_id": "imp_0123456789abcdef"},
    # A snapshot id is a UUID, as the snapshot mints it.
    "namespace.restore": {"payload": {"snapshot_id": "00000000-0000-4000-8000-000000000002"}},
    "conflicts.bulk_accept": {
        "items": [
            {
                "memory_id": "a",
                "peer_id": "b",
                "memory_sha256": "a" * 64,
                "peer_sha256": "b" * 64,
            }
        ]
    },
    # A worker profile is named by its opaque id and digest; a generation is decimal text.
    "knowledge.source.worker_approve": {
        "worker_id": "00000000-0000-4000-8000-000000000003",
        "profile_digest": "a" * 64,
        "expected_generation": "0",
    },
    "knowledge.source.worker_enroll": {
        "worker_id": "00000000-0000-4000-8000-000000000003",
        "profile_digest": "a" * 64,
        "connection_id": "00000000-0000-4000-8000-000000000004",
        "connection_generation": "1",
    },
    # A capability read and a listing name the caller's own account on a profile.
    "knowledge.source.worker_capabilities": {
        "worker_id": "00000000-0000-4000-8000-000000000003",
        "profile_digest": "a" * 64,
        "connection_id": "00000000-0000-4000-8000-000000000004",
    },
    "knowledge.source.worker_resources": {
        "worker_id": "00000000-0000-4000-8000-000000000003",
        "profile_digest": "a" * 64,
        "connection_id": "00000000-0000-4000-8000-000000000004",
    },
    # A worker source has a registry name and names its exact resources.
    "knowledge.source.worker_preview": {
        "name": "probe",
        "worker_id": "00000000-0000-4000-8000-000000000003",
        "profile_digest": "a" * 64,
        "connection_id": "00000000-0000-4000-8000-000000000004",
        "selection": [{"type": "resource", "id": "probe"}],
    },
    "knowledge.source.worker_register": {
        "name": "probe",
        "worker_id": "00000000-0000-4000-8000-000000000003",
        "profile_digest": "a" * 64,
        "connection_id": "00000000-0000-4000-8000-000000000004",
        "selection": [{"type": "resource", "id": "probe"}],
        "fingerprint": "a" * 64,
        "evidence": "probe",
    },
    # A team reader links their own enrolled account to a source by name.
    "knowledge.source.worker_link": {
        "name": "probe",
        "connection_id": "00000000-0000-4000-8000-000000000004",
    },
    # A disconnect names the worker and the profile of the caller's own accounts.
    "knowledge.source.worker_disconnect": {
        "worker_id": "00000000-0000-4000-8000-000000000003",
        "profile_digest": "a" * 64,
    },
    # A text put sends its text, the text's hash and its type: each has a default, and the
    # model requires the three with payload_kind text.
    "knowledge.source.worker.put": {
        "payload": "probe",
        "text_sha256": "a" * 64,
        "mime_type": "text/plain",
    },
    # A batch's one entry, as an upload's.
    "knowledge.source.worker.put_batch": {
        "entries": [
            {
                "document_id": "probe",
                "revision": "r1",
                "title": "probe",
                "payload": "probe",
                "text_sha256": "a" * 64,
                "mime_type": "text/plain",
            }
        ]
    },
    # A document draft's id is a UUID.
    "knowledge.draft_decide": {"draft_id": "00000000-0000-4000-8000-000000000005"},
    # A live source's spec is approved by its digest, 64 lower-case hex characters.
    "live.source.approve": {"digest": "a" * 64},
    # A composite read's version is approved by its digest likewise.
    "knowledge.composite.approve": {"digest": "a" * 64},
    # A live request runs calls or reads a page of a handle, never both; a call names an
    # operation, or a live source with a statement.
    "live.query": {"calls": [{"op": "team/events/daily", "params": {}}]},
    # A PKCE code challenge is 43 to 128 unreserved characters.
    "delegation.consent_link": {"code_challenge": "a" * 43},
    # A consent's id is 32 lower-case hex characters.
    "delegation.revoke": {"consent_id": "a" * 32},
    # A group is named `group:<id>`.
    "identity.members_in": {"group": "group:probe"},
    # A designation names the source by its namespace and its name, or sends `clear` alone.
    "org.set_identity_source": {"name": "probe"},
    # The assignment keeps the digest its source is assigned (`_assigned`): MCP refuses a
    # call that binds another one.
    "knowledge.source.worker_assign": {"profile_digest": "a" * 64},
}


def _min_len(metadata: tuple[Any, ...]) -> int:
    for m in metadata:
        if isinstance(m, annotated_types.MinLen):
            return int(m.min_length)
        n = getattr(m, "min_length", None)
        if n:
            return int(n)
    return 0


def _value(ann: Any, metadata: tuple[Any, ...] = ()) -> Any:
    """A value `ann` accepts: the first member of a Literal/Enum, the shortest
    list its min_length allows, a nested model's own required fields."""
    origin, args = typing.get_origin(ann), typing.get_args(ann)
    if origin is typing.Annotated:
        return _value(args[0], metadata + tuple(args[1:]))
    if origin in (typing.Union, types.UnionType):
        return _value(next(a for a in args if a is not type(None)), metadata)
    if origin is typing.Literal:
        return args[0]
    if origin in (list, tuple, set, frozenset):
        return [_value(args[0] if args else str) for _ in range(_min_len(metadata))]
    if origin is dict:
        return {}
    if isinstance(ann, type):
        if issubclass(ann, bool):
            return False
        if issubclass(ann, enum.Enum):
            return next(iter(ann)).value
        if issubclass(ann, int):
            return 1
        if issubclass(ann, float):
            return 0.5
        if issubclass(ann, BaseModel):
            return _required(ann)
        if ann is AwareDatetime:  # no datetime subclass: it only validates one
            return "2020-01-01T00:00:00Z"
        if issubclass(ann, datetime.datetime):
            return "2020-01-01T00:00:00"
        if issubclass(ann, datetime.date):
            return "2020-01-01"
    return _HEX


def _required(model: type[BaseModel]) -> dict[str, Any]:
    return {
        f.alias or name: _value(f.annotation, tuple(f.metadata))
        for name, f in model.model_fields.items()
        if f.is_required()
    }


def _body(op: Operation) -> dict[str, Any]:
    body = _required(op.input_model)
    for name, value in _BODIES.get(op.name, {}).items():
        nested = isinstance(value, dict) and isinstance(body.get(name), dict)
        body[name] = {**body[name], **value} if nested else value
    fields = op.input_model.model_fields
    for name, value in (("org", ORG), ("namespace", NAMESPACE), ("agent", "probe")):
        if name in fields:
            body[name] = value
    return body


_ASSIGN = OPERATIONS_BY_NAME["knowledge.source.worker_assign"]


def _assigned(body: Mapping[str, Any]) -> KnowledgeSource:
    """The registry row of the source the worker assignment `body` names, assigned the
    digest it sends."""
    return encode_assigned_source(
        org=body["org"],
        namespace=body["namespace"],
        name=normalize_name(body["name"]),
        source_id="00000000-0000-4000-8000-000000000006",
        worker_subject="sa:probe:worker",
        registrant="probe-admin",
        access=NAMESPACE_ACCESS,
        config=AssignedSourceConfig(
            version=1,
            reader="probe",
            ref="probe",
            generation=1,
            profile_digest=body["profile_digest"],
            selection="selected",
            changed_since=False,
            max_documents=1,
            paused=False,
        ),
        items=(AssignedItem(id="probe"),),
    )


def _below(role: Role) -> Role:
    return max(r for r in Role if r < role)


def _principal(role: Role) -> AuthInfo:
    return AuthInfo(
        subject=f"probe-{role.name.lower()}",
        org=ORG,
        namespaces=("*",),
        roles=(role,),
        is_service_account=True,
    )


_RIVAL = dataclasses.replace(_principal(Role.ORG_ADMIN), subject="rival-admin", org="rival")
_TOKENS = {f"tok-{r.name.lower()}": _principal(r) for r in Role} | {"tok-rival": _RIVAL}

# Ops whose input names no `org` for the transport to check (an org-wide id,
# a `from_org`, or a signed link that carries its org), so the handler is the
# org boundary, and the test that holds it there.
_ORG_CHECKED_IN_HANDLER = {
    "delegation.grant": "test_consent::test_delegation_grant_refuses_a_person_of_another_org",
    "erasure.status": "test_transport_security::test_erasure_status_foreign_org_token_is_not_found",
    "memory.cross_promote": (
        "test_cross_promote_source_scope::test_another_orgs_admin_cannot_cross_promote"
    ),
    "memory.copy_to": (
        "test_cross_promote_source_scope::test_another_orgs_admin_cannot_copy_into_or_out_of_an_org"
    ),
}


def _token(role: Role) -> str:
    return f"tok-{role.name.lower()}"


@dataclasses.dataclass
class _Env:
    http: TestClient
    ran: list[str]


@pytest.fixture(scope="module")
def _app() -> Iterator[_Env]:
    """One router over every op for the module: building it is most of the cost."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        yield from _patched_app(monkeypatch)


def _patched_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    real: Collection[str] = (),
    answers: Mapping[str, Mapping[str, Any]] | None = None,
) -> Iterator[_Env]:
    """The router and the MCP dispatch over every op, each with a stub handler but the ops
    `real` names, which keep their own. A stub answers its op's output model with no field
    set but those its serializer reads (`STUB_ANSWERS`) and those `answers` holds for the op."""
    import server.auth.authz as authz
    import server.auth.bearer as bearer_mod
    import server.code.app.member_writes as member_writes
    from server.knowledge.store import sources as source_store
    from server.transport import access_refusal, gates
    from server.transport import http as http_mod

    ran: list[str] = []

    def _stub(op: Operation) -> Operation:
        fields = {**STUB_ANSWERS.get(op.name, {}), **(answers or {}).get(op.name, {})}

        async def _handler(_inp: Any) -> BaseModel:
            ran.append(op.name)
            return op.output_model.model_construct(**fields)

        return dataclasses.replace(op, handler=_handler)

    ops = [op if op.name in real else _stub(op) for op in ALL_OPERATIONS]

    def _verify(token: str) -> AuthInfo:
        if token not in _TOKENS:
            raise TokenError("bad token")
        return _TOKENS[token]

    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    stored = _assigned(_body(_ASSIGN))

    async def _get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        held = (org, namespace, name) == (stored.org, stored.namespace, stored.name)
        return stored if held else None

    monkeypatch.setattr(authz, "may_be_restricted", _no)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _no)
    monkeypatch.setattr(authz, "_lookup_grant", _none)
    monkeypatch.setattr(member_writes, "is_member", _no)
    monkeypatch.setattr(source_store, "get_source", _get_source)
    monkeypatch.setattr("server.transport.gates.admitted", _none)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _none)
    monkeypatch.setattr(access_refusal, "is_plane_op", lambda name: False)
    monkeypatch.setattr(gates, "rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(
        "server.transport.gates.charge_call",
        lambda op_name, *a: ratelimit.CallerCharge(None, None, op_name, "", None),
    )
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", NAMESPACE)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    for op in ops:
        monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, op)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _none)
    monkeypatch.setattr(mcp_call, "_emit_mcp_event", lambda *a, **k: None)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield _Env(http=client, ran=ran)


@pytest.fixture
def env(_app: _Env) -> Iterator[_Env]:
    _app.ran.clear()
    yield _app
    _app.ran.clear()


def _post(env: _Env, op: Operation, body: Any, auth: str | None, **kw: Any) -> Any:
    headers = {"Authorization": auth} if auth is not None else {}
    return env.http.post(op.http_path, json=body, headers=headers, **kw)


def _code(response: Any) -> str:
    detail = response.json().get("detail")
    return detail.get("code", "") if isinstance(detail, dict) else ""


def _mcp(op: Operation, body: dict[str, Any], role: Role | AuthInfo) -> dict[str, Any]:
    params = {"name": op.mcp_tool_name, "arguments": dict(body)}
    auth = role if isinstance(role, AuthInfo) else _principal(role)
    return asyncio.run(mcp_call._call_tool(1, params, auth=auth))


def _report(failures: list[str]) -> None:
    assert not failures, f"{len(failures)} op(s):\n" + "\n".join(failures)


def test_every_op_has_a_body_its_input_model_accepts() -> None:
    """The matrix's own precondition: a refusal below is the gate's, not the
    validator's. An op whose input the builder's placeholders fail gets an entry
    in `_BODIES`: a validator's combination of fields, or one field's own
    constraint (a `pattern`, a string's `min_length`, a field validator). So does
    an op whose body must be what a transport serves, for the positive control
    (`erasure.request` on MCP)."""
    failures = []
    for op in ALL_OPERATIONS:
        try:
            op.input_model.model_validate(_body(op))
        except Exception as e:  # noqa: BLE001 — every failure is reported, not the first
            failures.append(f"{op.name}: {str(e).splitlines()[:2]}")
    _report(failures)
    assert not set(_BODIES) - {op.name for op in ALL_OPERATIONS}, "stale _BODIES entry"


@pytest.mark.parametrize(
    ("auth", "why"),
    [
        (None, "no Authorization header"),
        ("Basic dXNlcjpwdw==", "not a bearer"),
        ("Bearer forged", "rejected token"),
    ],
)
def test_every_op_401s_an_unauthenticated_http_call(env: _Env, auth: str | None, why: str) -> None:
    failures = []
    for op in ALL_OPERATIONS:
        r = _post(env, op, _body(op), auth)
        if (r.status_code, _code(r)) != (401, "AUTH_INVALID"):
            failures.append(f"{op.name}: {r.status_code} {_code(r)} ({why})")
    _report(failures)
    assert env.ran == []


def test_every_op_refuses_a_body_that_is_not_a_json_object(env: _Env) -> None:
    token = f"Bearer {_token(Role.PLATFORM_ADMIN)}"
    failures = []
    for op in ALL_OPERATIONS:
        r = _post(env, op, None, token, content=b"{not json")
        if (r.status_code, _code(r)) != (400, "VALIDATION_FAILED"):
            failures.append(f"{op.name}: invalid JSON gave {r.status_code} {_code(r)}")
        r = _post(env, op, ["an", "array"], token)
        if (r.status_code, _code(r)) != (422, "VALIDATION_FAILED"):
            failures.append(f"{op.name}: a JSON array gave {r.status_code} {_code(r)}")
    _report(failures)
    assert env.ran == []


def test_every_op_refuses_a_wrong_typed_field_by_name_on_both_transports(env: _Env) -> None:
    token = f"Bearer {_token(Role.PLATFORM_ADMIN)}"
    failures = []
    for op in ALL_OPERATIONS:
        if "namespace" not in op.input_model.model_fields:
            continue
        body = {**_body(op), "namespace": ["not", "a", "string"]}
        r = _post(env, op, body, token)
        locs = [e.get("loc") for e in (r.json().get("detail") or {}).get("errors", [])]
        if (r.status_code, _code(r)) != (422, "VALIDATION_FAILED") or ["namespace"] not in locs:
            failures.append(f"{op.name} http: {r.status_code} {_code(r)} {locs}")
        if op in _ON_MCP:
            out = _mcp(op, body, Role.PLATFORM_ADMIN).get("result") or {}
            errors = (out.get("structuredContent") or {}).get("errors") or []
            if not (out.get("isError") and ["namespace"] in [e.get("loc") for e in errors]):
                failures.append(f"{op.name} mcp: isError={out.get('isError')} {errors}")
    _report(failures)
    assert env.ran == []


@pytest.mark.parametrize("name", ["ops.projection_failures.list", "ops.projection_failures.retry"])
@pytest.mark.parametrize("limit", [-1, 0, 1001, 50_000_000, 4_294_967_295])
def test_projection_failure_limits_refuse_before_handler(env: _Env, name: str, limit: int) -> None:
    op = next(op for op in ALL_OPERATIONS if op.name == name)
    body = {**_body(op), "limit": limit}
    r = _post(env, op, body, f"Bearer {_token(Role.ORG_ADMIN)}")
    assert (r.status_code, _code(r)) == (422, "VALIDATION_FAILED"), r.text
    assert ["limit"] in [error["loc"] for error in r.json()["detail"]["errors"]]
    assert env.ran == []


_GATED = [op for op in ALL_OPERATIONS if op.required_role > Role.VIEWER]
# An op whose MCP tool name is a hand-written tool (`search` is `loom_search`)
# is answered on MCP by that tool's own path, which its own tests cover.
_SYNTHETIC_TOOLS = {_LOOM_SEARCH_TOOL_NAME, _LOOM_ACTIVATE_TOOL_NAME}
_ON_MCP = [
    op
    for op in ALL_OPERATIONS
    if op.name not in _MCP_HIDDEN_OPS and op.mcp_tool_name not in _SYNTHETIC_TOOLS
]


def test_the_role_matrix_has_ops_at_every_gated_role() -> None:
    assert {op.required_role for op in _GATED} >= {Role.WRITER, Role.ADMIN, Role.ORG_ADMIN}


def test_every_gated_op_refuses_the_role_below_its_floor_over_http(env: _Env) -> None:
    failures = []
    for op in _GATED:
        below = _below(op.required_role)
        r = _post(env, op, _body(op), f"Bearer {_token(below)}")
        if (r.status_code, _code(r)) != (403, "AUTH_INSUFFICIENT"):
            failures.append(f"{op.name} as {below.name}: {r.status_code} {_code(r)}")
    _report(failures)
    assert env.ran == []


def test_every_gated_op_refuses_the_role_below_its_floor_over_mcp(env: _Env) -> None:
    failures = []
    for op in (op for op in _GATED if op in _ON_MCP):
        below = _below(op.required_role)
        out = _mcp(op, _body(op), below).get("result") or {}
        code = (out.get("structuredContent") or {}).get("code")
        if not (out.get("isError") and code == "AUTH_INSUFFICIENT"):
            failures.append(f"{op.name} as {below.name}: isError={out.get('isError')} {code}")
    _report(failures)
    assert env.ran == []


def test_an_op_kept_off_mcp_is_refused_there_for_every_role(env: _Env) -> None:
    hidden = [op for op in ALL_OPERATIONS if op.name in _MCP_HIDDEN_OPS]
    assert hidden and not set(_MCP_HIDDEN_OPS) - {op.name for op in hidden}, "stale hidden op"
    failures = []
    for op in hidden:
        for role in {op.required_role, Role.PLATFORM_ADMIN}:
            out = _mcp(op, _body(op), role).get("result") or {}
            code = (out.get("structuredContent") or {}).get("code")
            if not (out.get("isError") and code == "OP_NOT_ON_MCP"):
                failures.append(f"{op.name} as {role.name}: isError={out.get('isError')} {code}")
    _report(failures)
    assert env.ran == []


def test_the_upload_ops_keep_their_role_floor_where_mcp_serves_them(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mcp_code_upload_tools` takes the upload ops off the hidden roster; the gates
    then hold them as they hold every op on MCP."""
    monkeypatch.setattr(settings, "mcp_code_upload_tools", True)
    by_name = {op.name: op for op in ALL_OPERATIONS}
    for upload in ("scip", "paths"):
        env.ran.clear()
        ingest, status = by_name[f"code.{upload}_ingest"], by_name[f"code.{upload}_status"]
        refused = _mcp(ingest, _body(ingest), Role.VIEWER)["result"]
        assert refused["isError"] and refused["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
        assert env.ran == []
        assert not _mcp(ingest, _body(ingest), Role.WRITER)["result"]["isError"]
        assert not _mcp(status, _body(status), Role.VIEWER)["result"]["isError"]
        assert env.ran == [f"code.{upload}_ingest", f"code.{upload}_status"]


def test_another_orgs_admin_reaches_no_handler_the_transport_can_check(env: _Env) -> None:
    admitted = set()
    for op in ALL_OPERATIONS:
        before = len(env.ran)
        _post(env, op, _body(op), "Bearer tok-rival")
        if op in _ON_MCP:
            _mcp(op, _body(op), _RIVAL)
        if len(env.ran) > before:
            admitted.add(op.name)
    assert admitted == set(_ORG_CHECKED_IN_HANDLER)


def test_each_handler_org_check_names_a_test_that_exists() -> None:
    from pathlib import Path

    for op, ref in _ORG_CHECKED_IN_HANDLER.items():
        module, name = ref.split("::")
        source = (Path(__file__).parent / f"{module}.py").read_text(encoding="utf-8")
        assert f"def {name}(" in source, f"{op}: {ref} is gone"


def test_an_assignment_that_binds_another_digest_is_refused_over_mcp(env: _Env) -> None:
    """The positive control's assignment keeps its source's digest; the same call binding
    another one is a person's act, refused on MCP at the op's own role."""
    other = {**_body(_ASSIGN), "profile_digest": "b" * 64}
    out = _mcp(_ASSIGN, other, _ASSIGN.required_role)["result"]
    assert out["isError"] and out["structuredContent"]["code"] == "OP_NOT_ON_MCP"
    assert out["structuredContent"]["fields"] == ["profile_digest"]
    assert env.ran == []


def test_a_caller_at_the_ops_role_reaches_its_handler(env: _Env) -> None:
    """Positive control for the refusals above."""
    missed = []
    for op in ALL_OPERATIONS:
        before = len(env.ran)
        _post(env, op, _body(op), f"Bearer {_token(op.required_role)}")
        want = 2 if op in _ON_MCP else 1
        if op in _ON_MCP:
            _mcp(op, _body(op), op.required_role)
        if env.ran[before:] != [op.name] * want:
            missed.append(f"{op.name}: handler ran {env.ran[before:].count(op.name)}/{want}")
    _report(missed)
