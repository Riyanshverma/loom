"""The argument map of a call's ledger row gives a reader nothing to test a guess of a value
the op's other records keep only as a keyed hash.

`loom.agent_events.args` holds an unkeyed digest of a call's arguments (`_sha256`), with no
org, namespace or secret in it, and `erasure.export` hands those rows to a namespace admin
and an org admin. A `grants.resolve` audit row keeps the addresses a call asked about only
as hashes keyed by the root secret and bound to the namespace (`resolve_spelling_hmac`), a
removal's row its requester's address bound to the namespace, an alias's rows its person
and address and an SSO connection's row an address, each bound to the org, a suite's audit
row its cases' text only as a keyed hash, a crawl's proof its people only as keyed
hashes, and a public grant's dry-run record and audit row its preview hash only keyed
(`public_previews.keyed`). Were those values in the digest, a reader of the export would test a guessed value
against every call offline, and so with the id `person.alias_confirm` names, an unkeyed
hash of the alias's address (`alias_rows.alias_id`). So the input marks each such field
`LEDGER_HIDDEN`, and the map and its digest are built without it and without every argument
the input does not declare (`event_args.read_args`). The digest still covers the call's
other arguments, and the policy gate, a `policy.check` dry run and the stored row read it
alike."""

from __future__ import annotations

import ast
import hashlib
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import alias_rows
from server.core import ch as ch_core
from server.identity.api.models_policy import PolicyCheckInput
from server.identity.app import history_policy_ops, policy_gate
from server.observability import events, ledger
from server.observability.event_args import IDENTITY_KEYS, project_args
from server.observability.events import AgentEvent, EventEmitter
from server.observability.instance import stamps
from server.operations.base import LEDGER_HIDDEN
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

_IDENTITY = {"org": "acme", "namespace": "team", "agent": "a", "user_id": "-", "session_id": "-"}
_SCOPE = {"org": "acme", "namespace": "team"}
_GUESS = ["ada@example.com"]

_CASE = {"case_id": "c1", "kind": "expect", "prompt": "Who owns billing?", "expectation": "Ada"}
_DRAFT = {"kind": "decline", "prompt": "What is Ada's salary?"}
_RULE = {"kind": "document", "value": {"address": "https://drive/9"}, "reason": "privacy"}
# Two addresses and two persons of an alias call, whose person and address are both
# hidden: its row keeps the org alone, so it has no digest.
_ADDRESSES = ("ada@example.com", "bob@example.com")
_PERSONS = ("robin@example.com", "lee@example.com")
_CRAWL = {
    "directory_subject": "reader@example.com",
    "subjects": [{"type": "person", "email": "ada@example.com"}],
}
# The rest of a call of each outbound screen terms op: one per op, as `_HIDDEN_OPS` keeps
# one, ending in an argument the digest covers.
_TERMS_PAGE = {"org": "acme", "limit": 10}
_TERMS_CHANGE = {"org": "acme", "detectors": {"email": "block"}}
# Each field an input marks `LEDGER_HIDDEN`: the op, the field, the rest of a call (its
# last argument one the digest still covers, when the op has one beside its identity),
# and two values of the field.
_HIDDEN: list[tuple[str, str, dict[str, Any], tuple[Any, Any]]] = [
    (
        "code.search",
        "delivered_ranges",
        {**_SCOPE, "query": "where is price computed"},
        (
            [dict(path="a.py", start_line=1, end_line=2, commit="a" * 40, blob_sha="b" * 40)],
            [dict(path="b.py", start_line=3, end_line=4, commit="c" * 40, blob_sha="d" * 40)],
        ),
    ),
    ("content.screen_terms.list", "after", _TERMS_PAGE, ("a" * 24, "b" * 24)),
    ("content.screen_terms.list", "contains", _TERMS_PAGE, ("falcon", "billing")),
    (
        "content.screen_terms.set",
        "add",
        _TERMS_CHANGE,
        ([{"term": "Project Falcon", "action": "block"}], [{"term": "Ada Lovelace"}]),
    ),
    ("content.screen_terms.set", "remove", _TERMS_CHANGE, (["a" * 24], ["b" * 24])),
    ("grants.resolve", "subjects", _SCOPE, (_GUESS, ["bob@example.com", "eve@example.com"])),
    (
        "grants.create",
        "preview_sha256",
        {**_SCOPE, "subject": "public", "role": "viewer"},
        ("a" * 64, "b" * 64),
    ),
    ("person.alias_add", "address", {"person": _PERSONS[0], "org": "acme"}, _ADDRESSES),
    ("person.alias_remove", "address", {"person": _PERSONS[0], "org": "acme"}, _ADDRESSES),
    ("person.alias_add", "person", {"address": _ADDRESSES[0], "org": "acme"}, _PERSONS),
    ("person.alias_remove", "person", {"address": _ADDRESSES[0], "org": "acme"}, _PERSONS),
    (
        "person.alias_confirm",
        "alias_id",
        {"org": "acme"},
        tuple(alias_rows.alias_id("acme", _PERSONS[0], a) for a in _ADDRESSES),
    ),
    ("knowledge.source.remove", "requester", {**_SCOPE, "name": "people"}, _ADDRESSES),
    ("knowledge.source.exclude", "requester", {**_SCOPE, "name": "people"}, _ADDRESSES),
    (
        "knowledge.source.set_rules",
        "add",
        {**_SCOPE, "name": "people"},
        ([{**_RULE, "requester": "ada@example.com"}], [{**_RULE, "requester": "bob@example.com"}]),
    ),
    (
        "knowledge.source.add",
        "crawl_options",
        {**_SCOPE, "kind": "gdrive", "credential_mode": "crawl", "name": "people"},
        (_CRAWL, {**_CRAWL, "subjects": [{"type": "group", "email": "eng@example.com"}]}),
    ),
    (
        "knowledge.source.update",
        "crawl_options",
        {**_SCOPE, "name": "people"},
        (_CRAWL, {**_CRAWL, "directory_subject": "other@example.com"}),
    ),
    (
        "knowledge.suites.add_draft",
        "case",
        {**_SCOPE, "memory_key": "billing.owner"},
        (_DRAFT, {**_DRAFT, "prompt": "What is Bob's salary?"}),
    ),
    (
        "knowledge.suites.publish",
        "cases",
        {**_SCOPE, "expected_revision": 0, "memory_keys": ["billing.owner"], "suite": "core"},
        ([_CASE], [{**_CASE, "expectation": "Bob"}]),
    ),
]
_HIDDEN_IDS = [f"{op}:{field}" for op, field, _, _ in _HIDDEN]


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, dict[str, Any]], dict[str, str]]:
    """The `args` of the ledger row a call of an op is recorded with, given its body."""
    emitter = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)

    def row_args(op_name: str, body: dict[str, Any]) -> dict[str, str]:
        ledger.emit_agent_event(
            op_name=op_name,
            identity=_IDENTITY,
            request_id="r",
            latency_ms=1,
            success=True,
            error_code="",
            raw_args=body,
        )
        return emitter.events[-1].args

    return row_args


def _outsider_digest(value: Any) -> str:
    """The digest a reader with no secret computes of a guessed argument object, as the
    ledger digests one: key-sorted compact JSON, SHA-256, 16 hex."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _without_identity(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key not in IDENTITY_KEYS}


def _leaf_strings(value: Any) -> list[str]:
    """Every string `value` holds, a key of a mapping included, at any depth."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_leaf_strings(k), *_leaf_strings(v))]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _leaf_strings(v)]
    return []


def _says_of(args: dict[str, str], field: str, value: Any) -> list[str]:
    """The entries of `args` that say something of `value`, sent in `field`: one under the
    field's name, or one that holds an address or a text the value holds."""
    words = [w for w in _leaf_strings(value) if "@" in w or " " in w]
    return [k for k, v in args.items() if k == field or any(w in v for w in words)]


def test_a_grants_resolve_row_holds_no_digest_of_a_guessed_address(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
) -> None:
    """Fails when a value of the ledger row of a `grants.resolve` call equals the digest a
    reader without the root secret computes of a guessed subject list, or when the row
    changes with the addresses the call asked about."""
    row = stored("grants.resolve", {**_SCOPE, "subjects": _GUESS})
    assert _outsider_digest({"subjects": _GUESS}) not in row.values()
    assert row == stored("grants.resolve", {**_SCOPE, "subjects": ["bob@example.com"]})
    # Nothing of the call is left to digest, so a rule's `_sha256` leaf reads no value.
    assert row == stored("grants.resolve", _SCOPE) and "_sha256" not in row


def test_every_field_an_input_marks_ledger_hidden_is_listed() -> None:
    """Fails when an op's input gains or loses a `LEDGER_HIDDEN` field this file does not
    list: each needs a case below."""
    marked = sorted(
        (op.name, name)
        for op in ALL_OPERATIONS
        for name, info in op.input_model.model_fields.items()
        if any(m is LEDGER_HIDDEN for m in info.metadata)
    )
    assert marked == sorted((op_name, field) for op_name, field, _, _ in _HIDDEN)


def test_every_input_field_named_alias_id_is_ledger_hidden() -> None:
    """Fails when an op's input takes an alias's id without `LEDGER_HIDDEN`: the id is an
    unkeyed hash of its address (`alias_rows.alias_id`), so whichever op takes it hides it."""
    takes = [
        (op.name, info)
        for op in ALL_OPERATIONS
        for name, info in op.input_model.model_fields.items()
        if name == "alias_id"
    ]
    assert takes
    assert [n for n, info in takes if not any(m is LEDGER_HIDDEN for m in info.metadata)] == []


_ROOT = Path(__file__).resolve().parents[2]
# The keyed hashes an audit row or a proof holds a caller's value as.
_KEYED_HASHES = frozenset(
    {
        "server.observability.audit.keyed",
        "server.knowledge.app.suites.keyed_hash",
        "server.knowledge.app.crawl_sources.audit_hash",
    }
)
# Each function that calls one of `_KEYED_HASHES`: the arguments, as (op, field), whose
# value it hashes, or why it hashes none a caller sends.
_KEYED_CALLERS: dict[str, list[tuple[str, str]] | str] = {
    "server.identity.app.grants:resolve_spelling_hmac": [("grants.resolve", "subjects")],
    "server.identity.app.person_aliases:address_hmac": [
        ("person.alias_add", "address"),
        ("person.alias_remove", "address"),
    ],
    "server.identity.app.person_aliases:person_hmac": [
        ("person.alias_add", "person"),
        ("person.alias_remove", "person"),
    ],
    "server.knowledge.app.removal_audit:requester_hmac": [
        ("knowledge.source.remove", "requester"),
        ("knowledge.source.exclude", "requester"),
        ("knowledge.source.set_rules", "add"),
    ],
    "server.knowledge.app.suites:publish_audit_subject": [("knowledge.suites.publish", "cases")],
    "server.knowledge.app.suite_drafts:add_draft_audit_subject": [
        ("knowledge.suites.add_draft", "case")
    ],
    "server.knowledge.app.crawl_sources:_proof": [
        ("knowledge.source.add", "crawl_options"),
        ("knowledge.source.update", "crawl_options"),
    ],
    "server.identity.store.public_previews:keyed": [("grants.create", "preview_sha256")],
    "server.auth.scim:_flag_collateral": "the subject a SCIM deprovisioning revoked, which "
    "the server resolved; a SCIM route writes no ledger row",
    "server.auth.scim:_audit": "the subjects of a SCIM user row, which the server resolved; "
    "a SCIM route writes no ledger row",
}

# Each function that keys an argument of an op whose ledger row keeps no argument at all
# (`Operation.retains_no_payload`), so the argument needs no mark: the op.
_KEYED_PAYLOAD_FREE = {"server.identity.app.org_sso:entry_hmac": "org.sso.set"}


def _imported_names(tree: ast.Module, module: str) -> dict[str, str]:
    """Each name `tree`, the source of `module`, binds by an import, with the dotted name
    it stands for."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = module.split(".")[: -node.level] if node.level else []
            source = ".".join([*base, *([node.module] if node.module else [])])
            for alias in node.names:
                names[alias.asname or alias.name] = f"{source}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name
    return names


def _called(func: ast.expr, names: dict[str, str], module: str) -> str:
    """The dotted name a call's `func` stands for, '' when it is no plain name."""
    if isinstance(func, ast.Name):
        return names.get(func.id, f"{module}.{func.id}")
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        owner = names.get(func.value.id, func.value.id)
        return f"{owner}.{func.attr}"
    return ""


def _units(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """Each function of `tree` by its name, a method as `Class.method`, and each other
    statement of the module or of a class under the name of the module or the class."""
    for top in tree.body:
        if isinstance(top, ast.FunctionDef | ast.AsyncFunctionDef):
            yield top.name, top
        elif isinstance(top, ast.ClassDef):
            for node in top.body:
                fn = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                yield (f"{top.name}.{node.name}" if fn else top.name), node
        else:
            yield "<module>", top


def _keyed_hash_callers() -> Iterator[str]:
    """`module:function` of each function under `server/` that calls one of
    `_KEYED_HASHES`, a nested one under its outermost."""
    for path in sorted((_ROOT / "server").rglob("*.py")):
        module = ".".join(path.relative_to(_ROOT).with_suffix("").parts)
        if module.endswith(".__init__"):
            module = module.removesuffix(".__init__")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = _imported_names(tree, module)
        callers = {
            name
            for name, unit in _units(tree)
            for node in ast.walk(unit)
            if isinstance(node, ast.Call) and _called(node.func, names, module) in _KEYED_HASHES
        }
        yield from (f"{module}:{name}" for name in sorted(callers))


def test_every_argument_an_audit_row_keys_is_ledger_hidden() -> None:
    """Fails when a function under `server/` calls `audit.keyed`, `suites.keyed_hash` or
    `crawl_sources.audit_hash` and this file does not say whose argument it hashes, when
    such an argument is not marked `LEDGER_HIDDEN`, or when an op whose argument is keyed
    unmarked writes a ledger row that keeps arguments: the ledger row of the call would
    hold an unkeyed digest of the value the audit row keys."""
    assert sorted(_keyed_hash_callers()) == sorted({**_KEYED_CALLERS, **_KEYED_PAYLOAD_FREE})
    for op_name in _KEYED_PAYLOAD_FREE.values():
        assert OPERATIONS_BY_NAME[op_name].retains_no_payload, op_name
    for fields in _KEYED_CALLERS.values():
        for op_name, field in fields if isinstance(fields, list) else ():
            info = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field]
            assert any(m is LEDGER_HIDDEN for m in info.metadata), (op_name, field)


@pytest.mark.parametrize(("op_name", "field", "rest", "values"), _HIDDEN, ids=_HIDDEN_IDS)
def test_the_row_of_a_call_is_the_same_whatever_its_hidden_field_holds(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    op_name: str,
    field: str,
    rest: dict[str, Any],
    values: tuple[Any, Any],
) -> None:
    """Fails when the map of the row, its digest included, changes with the value or the
    presence of a `LEDGER_HIDDEN` field, when a value of it is the digest an outsider
    computes of the call, when an entry says something of the field, when the digest stays
    the same though another argument of the call changed, or when a call with no other
    argument keeps a digest."""
    first, second, none = (
        stored(op_name, {**rest, **sent}) for sent in ({field: values[0]}, {field: values[1]}, {})
    )
    assert first == second == none
    guessed = _outsider_digest(_without_identity({**rest, field: values[0]}))
    assert guessed not in first.values()
    assert _says_of(first, field, values[0]) == []
    last = next(reversed(rest))
    if last in IDENTITY_KEYS:
        # Nothing of the call is left to digest beside its identity.
        assert "_sha256" not in first
        return
    other = stored(op_name, {**rest, last: f"{rest[last]}-2", field: values[0]})
    assert "_sha256" in first and other["_sha256"] != first["_sha256"]


# Each op of `_HIDDEN` once, with the rest of a call of it there.
_HIDDEN_OPS = sorted({op_name: rest for op_name, _, rest, _ in _HIDDEN}.items())


@pytest.mark.parametrize(("op_name", "own"), _HIDDEN_OPS, ids=[op for op, _ in _HIDDEN_OPS])
def test_an_argument_the_input_does_not_declare_is_left_out(
    stored: Callable[[str, dict[str, Any]], dict[str, str]], op_name: str, own: dict[str, Any]
) -> None:
    """Fails when the row of a call of an op with a `LEDGER_HIDDEN` field changes with an
    argument the op does not declare, where a value of that field sent under another name
    lands, or loses a key the transports read."""
    plain = stored(op_name, own)
    declared = OPERATIONS_BY_NAME[op_name].input_model.model_fields
    # `grants.create` declares `subject`, which its row keeps.
    undeclared = [
        key
        for key in ("emails", "subject", "case_text", "requested_by", "previewSha256")
        if key not in declared
    ]
    assert len(undeclared) >= 4
    for key in undeclared:
        assert stored(op_name, {**own, key: _GUESS}) == plain
    with_consumer = stored(op_name, {**own, "consumer": "sdk"})
    assert with_consumer["consumer"] == "sdk"
    assert with_consumer.get("_sha256") not in (None, plain.get("_sha256"))


def test_the_row_of_a_dry_run_holds_no_digest_of_the_addresses_of_the_call_it_judges(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
) -> None:
    """Fails when the row of a `policy.check` call that judges a `grants.resolve` call
    changes with the addresses that call asks about, or holds the digest an outsider
    computes of the dry run with a guessed address."""

    def row(judged: dict[str, Any]) -> dict[str, str]:
        return stored("policy.check", {**_SCOPE, "operation": "grants.resolve", "args": judged})

    first, second, none = row({"subjects": _GUESS}), row({"subjects": ["bob@example.com"]}), row({})
    assert first == second == none and "_sha256" in first
    guessed = {"args": {"subjects": _GUESS}, "operation": "grants.resolve"}
    assert _outsider_digest(guessed) not in first.values()


@pytest.mark.parametrize(("op_name", "field", "rest", "values"), _HIDDEN, ids=_HIDDEN_IDS)
def test_the_gate_judges_a_call_by_the_digest_its_row_stores(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    op_name: str,
    field: str,
    rest: dict[str, Any],
    values: tuple[Any, Any],
) -> None:
    """Fails when the context a rule's leaves read (`$args`) changes with a
    `LEDGER_HIDDEN` field, or holds another digest than the row of the same call: a rule's
    `_sha256` leaf would compare the call with no row of it. A call with nothing left to
    digest has no `_sha256` on either side."""
    op = OPERATIONS_BY_NAME[op_name]
    judged = [
        policy_gate.context_for(op, _IDENTITY, {**rest, field: value}).args for value in values
    ]
    assert judged[0] == judged[1] == project_args(rest, op.input_model)
    row = stored(op_name, {**rest, field: values[0]})
    assert judged[0].get("_sha256") == row.get("_sha256")


async def test_a_dry_run_compares_the_digest_the_gate_compares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `policy.check` binds a leaf that compares `_sha256` to a digest that
    changes with a `LEDGER_HIDDEN` field of the call it is sent, or to another digest than
    the row of that call stores."""
    op_name, field, rest, values = _HIDDEN[-1]
    bound: list[Any] = []

    class _Trace:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            bound.append((params or {}).get("p_av0"))
            return [{"protected_history": 0, "n": 0}]

    async def flush_now() -> None:
        return None

    monkeypatch.setattr(ch_core, "get_client", lambda: _Trace())
    monkeypatch.setattr(events, "get_emitter", lambda: SimpleNamespace(flush_now=flush_now))
    monkeypatch.setattr(settings, "policy_mode", "enforce")
    rule = {
        "policy_id": "once",
        "effect": "forbid",
        "actions": [op_name],
        "condition": {
            "op": "formerly",
            "within": "1h",
            "operation": [op_name],
            "args_equal": {"_sha256": "$args._sha256"},
        },
    }
    for value in values:
        await history_policy_ops.handle_policy_check(
            PolicyCheckInput(
                org="acme",
                namespace="team",
                operation=op_name,
                args={**rest, field: value},
                rules=[rule],
            )
        )
    assert len(bound) == 2 and bound[0] == bound[1]
    assert bound[0] == project_args(rest, OPERATIONS_BY_NAME[op_name].input_model)["_sha256"]


async def test_the_ledger_row_of_a_grants_resolve_call_reads_back_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row a `grants.resolve` call writes to `loom.agent_events`, read back
    from the insert, differs from the row the call should write in any column, or holds
    anything of the addresses the call asked about."""
    ch = RecordingCH().install(monkeypatch, "server.observability.events")
    emitter = EventEmitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)
    before = datetime.now(UTC)
    ledger.emit_agent_event(
        op_name="grants.resolve",
        identity=_IDENTITY,
        request_id="req-1",
        latency_ms=12,
        success=True,
        error_code="",
        raw_args={**_SCOPE, "subjects": _GUESS},
        transport="http",
        slo_class="interactive",
        budget_ms=500,
    )
    await emitter.flush_now()
    (row,) = ch.inserted("agent_events")
    assert before <= row["ts"] <= datetime.now(UTC)
    assert row == {
        **stamps(),
        "ts": row["ts"],
        **_IDENTITY,
        "run_id": "",
        "operation": "grants.resolve",
        "request_id": "req-1",
        "trace_id": "",
        "latency_ms": 12,
        "input_tokens": 0,
        "output_tokens": 0,
        "embedding_tokens": 0,
        "upstream_cost_usd": 0.0,
        "bytes_written": 0,
        "success": True,
        "error_code": "",
        "memory_key": "",
        "impersonated_by": "",
        "subject": "",
        "kind": "request",
        "args": {"consumer_source": "class"},
        "model": "",
        "llm_calls": 0,
        "transport": "http",
        "slo_class": "interactive",
        "status_class": "ok",
        "budget_ms": 500,
        "mirror_marked": 0,
        "response_tokens": 0,
        "prompt_id": "",
        "tool_call_id": "",
        "bot": "",
        "audience": "",
        "unpriced_calls": 0,
        "cost_by_model": [],
        # No token, no `consumer` argument: the class of no subject, and no traffic class.
        "consumer": "anonymous",
        "traffic_class": "",
    }
    assert "ada@example.com" not in json.dumps(row, default=str)
