"""`loom namespace` (the Python SDK's command): `list`, `show`, `set`, `tune`, `take-up`
and `join`, each over the operation's own wire models.

These tests fail when `list` says anything but the served `in_sessions`, prints a waiting
request as a role the caller holds or names no command that takes a namespace up; when
`show` drops or reorders a field or prints a value that is not the token that sets it;
when `set` sends a field the row already holds, loses the stored owner, tags or the keys
of a stored object, sends a null or a `tag_registry` the operation would not store as
printed, sends a prefix change from a shell with no terminal, or exits 0 for a field the
server did not apply; when `tune` sends a draft's text, a draft the operation does not
apply or the drafts of another namespace; when `join` asks for another role than the one
named, viewer by default, or prints a waiting request as a role held; when `requests`
prints a first join as a role held, hides a namespace with no admin or names no command
that decides a request; when `approve` or `deny` sends another decision, subject or role
than the one named, or exits 0 when no request waited; and when `--json` prints anything
but what the server answered.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
import stat
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_namespace, cli_proposals
from loom.cli_apply import APPLY_HINT
from pydantic import BaseModel, ValidationError

from server.cli.login import SDK_COMMANDS
from server.identity.api.models import (
    NamespaceGetInput,
    NamespaceGetOutput,
    NamespaceJoinInput,
    NamespaceJoinOutput,
    NamespaceListInput,
    NamespaceListMineInput,
    NamespaceListMineOutput,
    NamespaceListOutput,
    NamespaceMarkSeenInput,
    NamespaceMarkSeenOutput,
    NamespaceRegisterInput,
    NamespaceRegisterOutput,
    _MineEntry,
    _NamespaceEntry,
)
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.api.models_grants import (
    GrantsApproveInput,
    GrantsApproveOutput,
    GrantsListInput,
    GrantsListOutput,
    GrantsPendingForMeInput,
    GrantsPendingForMeOutput,
    _PendingForMeEntry,
)
from server.identity.api.models_namespace_catalog import (
    NamespaceRegisterOntologyInput,
    NamespaceRegisterOntologyOutput,
)
from server.identity.api.models_namespace_tune import (
    NamespaceTuneApplyInput,
    NamespaceTuneApplyOutput,
    NamespaceTuneInput,
    NamespaceTuneOutput,
    TuneProposal,
)
from tests.unit import cli_commands
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_curator import _wired

# The header over rows whose widest role and kind are `viewer` and `memory`.
HEADER = "NAMESPACE  ROLE    KIND    IN YOUR SESSIONS"
TAKE_UP = "Take one up: loom namespace take-up "
CREATOR = "A namespace this token inherits is taken up by the person who made the token."

BEARER = "private-admin-bearer"
# What the session stamps on every call beside the org and the namespace.
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
SUPPORT = {"org": "acme", "namespace": "support"}
GET, REGISTER = cli_namespace.GET_OP, cli_namespace.REGISTER_OP
TUNE, TUNE_APPLY = cli_namespace.TUNE_OP, cli_namespace.TUNE_APPLY_OP
REGISTER_ONTOLOGY = cli_namespace.REGISTER_ONTOLOGY_OP
MARK_SEEN, LIST = cli_namespace.MARK_SEEN_OP, cli_namespace.OP
JOIN = cli_namespace.JOIN_OP
PENDING, DECIDE = cli_namespace.PENDING_OP, cli_namespace.DECIDE_OP
GRANTS = "grants.list"
MANUAL = {"mode": "manual", "min_passes": 2, "max_fails": 0, "reject_after_fails": 0}
# A registered namespace, as the fields of the `namespace.get` answer.
STORED: dict[str, Any] = {
    "found": True,
    "namespace": "support",
    "kind": "memory",
    "owner_email": "alice@example.com",
    "description": "Support team notes",
    "tags": ["team"],
    "visibility": "private",
    "retention_days": 0,
    "review_policy": "off",
    "memory_protection": "off",
    "writer_proposals": "off",
    "clean_up_auto": "",
    "curator_mode": "findings",
    "reminder_inbox": "",
    "proposal_policy": MANUAL,
    "user_corrections": None,
    "link_suggestions": None,
    "coverage_sweep": None,
}
READ_AT, SEEN_AT, APPLIES_BY = "2027-02-01T10:02:11Z", "2027-02-01T10:02:11", "2027-02-03T00:00:00Z"
# The longest field name `namespace.get` serves: `show` pads every name to it.
WIDEST = len("effective_retention_conversations_days")
NOT_REGISTERED = "loom namespace: namespace 'support' is not registered\n"
NOT_TAKEN = "the namespace is the first argument and the org is --org"
# A server and a profile that are not the default ones, and how a printed command
# repeats them: after the org, the profile as one shell word.
OTHER_SERVER, OTHER_PROFILE = "http://other.invalid", "second profile"
ELSEWHERE = ("--server", OTHER_SERVER, "--profile", OTHER_PROFILE)
REPEATED = " --server http://other.invalid --profile 'second profile'"
GUIDE_NOW = "# Guide\nKeys are kebab-case."
GUIDE_NEXT = f"{GUIDE_NOW}\nPrefixes: billing/, support/."


def _draft(target: str, title: str, op: str, **more: Any) -> dict[str, Any]:
    """A draft as `namespace.tune` serves it; `more` sets its other fields, and `args`
    the arguments of its write."""
    apply = {"op": op, "args": more.pop("args", {}), "required_role": "admin", "guard": "none"}
    fields = {
        # Sixteen hexadecimal characters, one id a title.
        "id": hashlib.sha256(title.encode()).hexdigest()[:16],
        "scope": "namespace acme/support",
        "rationale": "The rows show it.",
        "current": "",
        "proposed": "",
        "evidence": {},
        "historical": "Stored rows are not changed.",
        **more,
    }
    draft = TuneProposal(target=target, title=title, apply=apply, **fields)
    return draft.model_dump(mode="json")


GUIDE = _draft(
    "namespace.guide",
    "Name the key prefixes the guide leaves out",
    "namespace.guide_set",
    current=GUIDE_NOW,
    current_revision=4,
    proposed=GUIDE_NEXT,
    args={"content": GUIDE_NEXT, "expected_revision": 4},
)
CATEGORY = _draft(
    "namespace.category",
    "Register the category billing",
    "namespace.register_category",
    proposed="Invoices and refunds",
    args={"name": "billing", "description": "Invoices and refunds"},
)


def _ontology(
    name: str, title: str, description: str = "", kind: str = "entity_type", **more: Any
) -> dict[str, Any]:
    """An ontology draft: its write registers `name` accepted, its reject tombstoned,
    both with what was drafted (`more` adds `code_refs` or evidence) and both refused
    once the namespace stores the name."""
    refs = {"code_refs": more.pop("code_refs")} if "code_refs" in more else {}
    args = {**SUPPORT, "kind": kind, "name": name, "description": description, **refs}
    args["if_match_sha256"] = "absent"
    reject = {
        "op": "namespace.register_ontology",
        "args": {**args, "status": "tombstoned"},
        "required_role": "admin",
        "guard": "none",
    }
    return _draft(
        "namespace.ontology",
        title,
        "namespace.register_ontology",
        args={**args, "status": "accepted"},
        proposed=name,
        reject=reject,
        **more,
    )


ONTOLOGY = _ontology("escalates_to", "Accept the relation verb escalates_to", kind="relation_verb")
CUSTOMER_REFS = ["a1b2c3d4e5:db/schema.sql#customers", "a1b2c3d4e5:models/customer.py#Customer"]
CUSTOMER = _ontology(
    "customer",
    "Register entity type customer from code",
    "One row per paying customer.",
    code_refs=CUSTOMER_REFS,
    evidence={
        "supporting_count": 2,
        "code_symbols": [
            {
                "repo": "acme/shop",
                "path": "db/schema.sql",
                "qualified_name": "customers",
                "kind": "table",
                "uses": 0,
            },
            {
                "repo": "acme/shop",
                "path": "models/customer.py",
                "qualified_name": "Customer",
                "kind": "class",
                "uses": 9,
            },
        ],
        "code_only": False,
    },
)
ORDER = _ontology(
    "order",
    "Register entity type order from code",
    code_refs=["a1b2c3d4e5:db/schema.sql#orders"],
    evidence={
        "supporting_count": 1,
        "code_symbols": [
            {
                "repo": "acme/shop",
                "path": "db/schema.sql",
                "qualified_name": "orders",
                "kind": "table",
                "uses": 0,
            },
        ],
        "code_only": True,
    },
)
# A draft this command applies in no way: an extraction rule.
RULE = _draft(
    "extraction_instructions.request",
    "Add an extraction rule",
    "memory.set_from_messages",
)
SECOND = _draft(
    "namespace.category",
    "Register the category refunds",
    "namespace.register_category",
    current="Money returned",
    proposed="Refund requests and their outcome",
    args={"name": "refunds", "description": "Refund requests and their outcome"},
)
DRAFTS = [GUIDE, CATEGORY, ONTOLOGY]
LISTED = [
    f"3 drafts for support, read {READ_AT}:",
    "  1  namespace.guide     Name the key prefixes the guide leaves out"
    "  [applies; undo available]",
    "  2  namespace.category  Register the category billing"
    "  [applies; undo available while no memory is filed under it]",
    "  3  namespace.ontology  Accept the relation verb escalates_to"
    "  [ontology draft: choose it with --only 3]",
    "skipped: chunking: no live document",
]
UNDO = (
    "undo: read revision 4 with namespace.guide_get and save its content with "
    "namespace.guide_set, expected_revision 5"
)
MOVED = "A category of this name was registered after the drafts were read; read the drafts again."
# What an applied category draft answers: its detail, and the removal that takes it back.
REMOVABLE = "Undone by removing the category while no memory is filed under it."
DIGEST = hashlib.sha256(b"Invoices and refunds").hexdigest()
UNDO_CATEGORY = {"op": "namespace.remove_category", "if_match_sha256": DIGEST}


def _result(draft: dict[str, Any], status: str, **more: Any) -> dict[str, Any]:
    return {"id": draft["id"], "target": draft["target"], "status": status, **more}


def _named(draft: dict[str, Any]) -> dict[str, Any]:
    """What `namespace.tune_apply` is sent of a draft."""
    return {name: draft[name] for name in ("target", "id", "current_revision")}


def _row(namespace: str, in_sessions: bool | None, **more: Any) -> dict[str, Any]:
    """A row as the server's output model serves it."""
    fields = {"role": "viewer", **more}
    entry = _MineEntry(namespace=namespace, in_sessions=in_sessions, **fields)
    served: dict[str, Any] = NamespaceListMineOutput(rows=[entry]).model_dump(mode="json")
    row: dict[str, Any] = served["rows"][0]
    return row


class _Wire:
    """A server that answers every `namespace.list_mine` with `rows` and the fields in
    `more`, and keeps the bodies it was sent."""

    def __init__(self, rows: list[dict[str, Any]], **more: Any) -> None:
        self.rows = rows
        self.more = more
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/namespace.list_mine"
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"rows": self.rows, **self.more})


class _Server:
    """A deployment's seven namespace operations. Each body is read through the operation's
    input model and kept without what the session stamps on it, and each answer is its
    output model's. `row` holds the fields of the `namespace.get` answer, `registered`
    those of a register's, `drafts` and `skipped` what `namespace.tune` answers,
    `results` what `namespace.tune_apply` did, `rows` the caller's namespaces and `joined`
    the fields of a join's answer beside its namespace.
    `refusals` refuses one operation, `extra` lays keys over one operation's answer and
    `without` takes keys out of it."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = dict(STORED)
        self.registered: dict[str, Any] = {"registered": True, "updated_at": READ_AT}
        self.drafts: list[dict[str, Any]] = list(DRAFTS)
        self.skipped: list[str] = ["chunking: no live document"]
        self.results: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.joined: dict[str, Any] = {"joined": True, "status": "active"}
        self.pending: list[dict[str, Any]] = []
        # The namespace's grants, as `grants.list` answers its rows, and whether more follow.
        self.grants: list[dict[str, Any]] = []
        self.more_grants = False
        # The role a decided request has; None when no request of the subject waits.
        self.decided: str | None = "writer"
        self.refusals: dict[str, tuple[int, dict[str, Any]]] = {}
        self.extra: dict[str, dict[str, Any]] = {}
        self.without: dict[str, tuple[str, ...]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: list[dict[str, Any]] = []

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]

    def _answer(self, op: str, body: dict[str, Any]) -> BaseModel:
        if op == GET:
            NamespaceGetInput.model_validate(body)
            return NamespaceGetOutput(**self.row)
        if op == REGISTER:
            sent = NamespaceRegisterInput.model_validate(body)
            return NamespaceRegisterOutput(namespace=sent.namespace, **self.registered)
        if op == TUNE:
            read = NamespaceTuneInput.model_validate(body)
            return NamespaceTuneOutput(
                org=read.org,
                namespace=read.namespace,
                computed_at=READ_AT,
                proposals=self.drafts,
                skipped=self.skipped,
            )
        if op == REGISTER_ONTOLOGY:
            entry = NamespaceRegisterOntologyInput.model_validate(body)
            fields = entry.model_dump(include={"org", "namespace", "kind", "name", "status"})
            return NamespaceRegisterOntologyOutput(registered=True, **fields)
        if op == TUNE_APPLY:
            NamespaceTuneApplyInput.model_validate(body)
            counts = Counter(result["status"] for result in self.results)
            return NamespaceTuneApplyOutput(results=self.results, **counts)
        if op == MARK_SEEN:
            seen = NamespaceMarkSeenInput.model_validate(body)
            return NamespaceMarkSeenOutput(namespace=seen.namespace, seen_at=SEEN_AT)
        if op == JOIN:
            asked = NamespaceJoinInput.model_validate(body)
            fields = {"role": asked.role, **self.joined}
            return NamespaceJoinOutput(namespace=asked.namespace, joined_at=SEEN_AT, **fields)
        if op == PENDING:
            listed = GrantsPendingForMeInput.model_validate(body)
            rows = [_PendingForMeEntry(**row) for row in self.pending[: listed.limit]]
            return GrantsPendingForMeOutput(rows=rows)
        if op == DECIDE:
            decided = GrantsApproveInput.model_validate(body)
            role = (decided.role or self.decided) if self.decided else None
            return GrantsApproveOutput(
                subject=decided.subject,
                namespace=decided.namespace,
                decision=decided.decision,
                role=role,
                decided_at=SEEN_AT,
            )
        if op == GRANTS:
            listed = GrantsListInput.model_validate(body)
            assert listed.fields == ["status"]
            return GrantsListOutput(rows=self.grants[: listed.limit], truncated=self.more_grants)
        assert op == LIST, op
        NamespaceListMineInput.model_validate(body)
        return NamespaceListMineOutput(rows=self.rows)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        session = {name: body.pop(name, None) for name in SESSION}
        assert session == SESSION, session
        self.calls.append((op, body))
        if op in self.refusals:
            status, detail = self.refusals[op]
            return httpx.Response(status, json={"detail": detail})
        answer = self._answer(op, body).model_dump(mode="json")
        for key in self.without.get(op, ()):
            del answer[key]
        self.answers.append({**answer, **self.extra.get(op, {})})
        return httpx.Response(200, json=self.answers[-1])


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    return _wired(monkeypatch, tmp_path, _Server())


def _list(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[str], str]:
    code = cli.main(["namespace", "list", "--org", "acme", *args])
    printed = capsys.readouterr()
    return code, printed.out.split("\n"), printed.err


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """Run `loom namespace <args> --org acme`."""
    code = cli.main(["namespace", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _signed_in_elsewhere(tmp_path: Path) -> None:
    """Store the sign-in a run with `ELSEWHERE` reads: a named profile sends its own
    token, never the key of the environment."""
    login = {"server": OTHER_SERVER, "access_token": "t", "expires_at": int(time.time()) + 3600}
    (tmp_path / "credentials").write_text(json.dumps({"profiles": {OTHER_PROFILE: login}}))


def _refused(capsys: pytest.CaptureFixture[str], action: str, why: str, *args: str) -> None:
    """The command stops with exit 2 and `why`, and prints nothing else."""
    assert _run(capsys, action, "support", *args) == (2, "", f"loom namespace {action}: {why}\n")


def _file(tmp_path: Path, drafts: list[dict[str, Any]], **inputs: Any) -> str:
    """A drafts file as `--out` writes it, read with `inputs`."""
    answer = NamespaceTuneOutput(**SUPPORT, computed_at=READ_AT, proposals=drafts)
    path = tmp_path / "drafts.json"
    path.write_text(json.dumps({"inputs": inputs, "answer": answer.model_dump(mode="json")}))
    return str(path)


def _shown(name: str, value: str) -> str:
    """One field of `loom namespace show`."""
    return f"  {name.ljust(WIDEST)}  {value}"


def test_the_command_is_in_both_command_lists() -> None:
    assert "namespace" in cli.COMMANDS and "namespace" in SDK_COMMANDS
    parser = cli.build_parser("loom")
    for action in (
        "list",
        "show support",
        "set support",
        "tune support",
        "take-up support",
        "join support",
        "requests",
        "approve support bob@example.com",
        "deny support bob@example.com",
    ):
        parsed = parser.parse_args(["namespace", *action.split()])
        assert parsed.action == action.split()[0]
    said = SDK_COMMANDS["namespace"]
    assert len(said) <= 200
    parts = ("settings", "tune drafts", "take a namespace up", "join requests")
    assert all(part in said for part in parts)


def test_list_prints_the_column_from_the_served_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`yes` for `true`, `no` for `false` and a dash for `null`, each cell on one line and
    the columns as wide as their widest cell."""
    rows = [
        _row("team-platform", True, role="admin"),
        _row("billing", False),
        _row("col-research", None, kind="collection", role="writer"),
        # The name is its creator's text: a line break in it stays on the row's line.
        _row("odd\nname", True),
    ]
    wire = _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert wire.bodies[0]["org"] == "acme"
    assert out == [
        "NAMESPACE      ROLE    KIND        IN YOUR SESSIONS",
        "team-platform  admin   memory      yes",
        "billing        viewer  memory      no",
        "col-research   writer  collection  -",
        "odd\\nname      viewer  memory      yes",
        TAKE_UP + "billing --org acme",
        "",
    ]


def test_a_row_that_reads_no_prints_the_take_up_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The line names the first row the caller's own call takes up; with every row in
    the caller's sessions there is no such line."""
    rows = [_row("team", True), _row("billing", False), _row("support", False)]
    wire = _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out[-2:] == [TAKE_UP + "billing --org acme", ""]
    assert sum(line.startswith("Take one up") for line in out) == 1
    assert CREATOR not in out
    # Run against another server and profile, the line names both: as printed, the
    # command records the visit where this one read the list.
    _signed_in_elsewhere(tmp_path)
    code, out, err = _list(capsys, *ELSEWHERE)
    assert (code, err) == (0, "")
    assert out[-2:] == [TAKE_UP + "billing --org acme" + REPEATED, ""]
    wire.rows = [_row("team", True)]
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out == [HEADER, "team       viewer  memory  yes", ""]


def test_the_take_up_line_prints_a_served_name_as_one_shell_word(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a namespace of the answer that holds a space, a `;` or a line feed
    reaches the take-up command as more than one shell word, or unescaped: copied, the
    line runs a second command."""
    _wired(monkeypatch, tmp_path, _Wire([_row("a b; id\n", False)]))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out[-2:] == [TAKE_UP + "'a b; id\\n' --org acme", ""]
    command = shlex.split(out[-2].removeprefix("Take one up: "))
    assert command == ["loom", "namespace", "take-up", "a b; id\\n", "--org", "acme"]


def test_an_inherited_row_that_reads_no_names_the_creator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token's own visit does not take up what its creator did not: an inherited `no`
    gets the creator's line and is never named in the take-up command."""
    rows = [_row("team", False, inherited=True), _row("billing", False)]
    wire = _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out[-3:] == [TAKE_UP + "billing --org acme", CREATOR, ""]
    wire.rows = [_row("team", False, inherited=True)]
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out[-2:] == [CREATOR, ""]
    assert not any(line.startswith("Take one up") for line in out)


def test_a_missing_field_prints_a_dash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that serves no `in_sessions` states nothing: a dash, never `no`, and no
    line that tells the caller to take a namespace up. A row with no `status` and no
    `pending_admins`, as a build one release behind serves it, prints its role."""
    row = _row("team", None)
    for name in ("in_sessions", "status", "pending_role", "pending_admins"):
        del row[name]
    _wired(monkeypatch, tmp_path, _Wire([row]))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out == [HEADER, "team       viewer  memory  -", ""]


def test_json_prints_the_rows_as_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_row("team", True), _row("billing", False), _row("shared", False, inherited=True)]
    _wired(monkeypatch, tmp_path, _Wire(rows))
    code, out, err = _list(capsys, "--json")
    assert (code, err) == (0, "")
    assert json.loads("\n".join(out)) == rows
    assert not any(line.startswith(("Take one up", "A namespace")) for line in out)


def test_no_row_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Wire([]))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out == ["You reach no namespace in acme.", ""]


def test_a_waiting_request_is_not_printed_as_a_held_role(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `pending` row is a request with no access: its role is the one asked for. An
    active row with a `pending_role` holds its role and waits for the higher one."""
    admins = ["ann@example.com", "bob@example.com"]
    server.rows = [
        _row("billing", None, status="pending"),
        _row("team", True, pending_role="writer", pending_admins=admins),
        _row("notes", True),
    ]
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    held = "viewer (writer requested, waiting)"
    assert out == [
        f"NAMESPACE  {'ROLE'.ljust(len(held))}  KIND    IN YOUR SESSIONS",
        f"billing    {'viewer requested, waiting'.ljust(len(held))}  memory  -",
        f"team       {held}  memory  yes",
        f"notes      {'viewer'.ljust(len(held))}  memory  yes",
        "team: the request waits for an admin: ann@example.com, bob@example.com",
        "",
    ]


def test_a_claim_only_row_prints_the_role_the_token_holds(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A namespace the token names with no grant behind it is served as `jwt`: the cell
    prints the role the token holds there, or `token` when the server names none, never
    the marker."""
    server.rows = [
        _row("team", True, role="jwt", token_role="writer"),
        _row("notes", True),
        _row("ops", True, role="jwt", token_role=None),
    ]
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    assert out == [
        "NAMESPACE  ROLE            KIND    IN YOUR SESSIONS",
        "team       writer (token)  memory  yes",
        "notes      viewer          memory  yes",
        "ops        token           memory  yes",
        "",
    ]


def test_a_grant_row_prints_the_lower_role_the_token_holds(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A scoped or delegated token can hold less than the grant: the server names the
    token's role there and the cell prints it beside the grant's, so an admin op the token
    is refused does not read as held. The same role, or none named, prints the grant's."""
    server.rows = [
        _row("personal-gina", True, role="admin", token_role="writer"),
        _row("team", True, role="writer", token_role="writer"),
        _row("notes", True),
    ]
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    held = "admin (token: writer)"
    assert out == [
        f"NAMESPACE      {'ROLE'.ljust(len(held))}  KIND    IN YOUR SESSIONS",
        f"personal-gina  {held}  memory  yes",
        f"team           {'writer'.ljust(len(held))}  memory  yes",
        f"notes          {'viewer'.ljust(len(held))}  memory  yes",
        "",
    ]


def _token(**claims: Any) -> str:
    """An unsigned token with `claims`: the CLI reads them and verifies nothing."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


@pytest.mark.parametrize(
    ("claims", "said"),
    [
        (
            {"org": "acme", "namespaces": ["*"], "roles": ["admin"]},
            "`loom namespace show NAMESPACE --org acme` reads one by name, and an org admin "
            "of acme lists them all.",
        ),
        (
            {"org": "*", "namespaces": ["*"], "roles": ["org_admin"]},
            "`loom namespace show NAMESPACE --org acme` reads one by name, and an org admin "
            "of acme lists them all.",
        ),
        (
            {"org": "acme", "namespaces": ["*"], "roles": ["org_admin"]},
            "`loom namespace list --all --org acme` lists every namespace of the org.",
        ),
        (
            {"org": "*", "namespaces": ["*"], "roles": ["platform_admin"]},
            "`loom namespace list --all --org acme` lists every namespace of the org.",
        ),
        (
            # A third-party client's session: the server counts the role as writer.
            {"org": "acme", "namespaces": ["*"], "roles": ["platform_admin"], "sid": "s1"},
            "`loom namespace show NAMESPACE --org acme` reads one by name, and an org admin "
            "of acme lists them all.",
        ),
    ],
    ids=[
        "star-admin",
        "star-org-org-admin",
        "tenant-org-admin",
        "platform-admin",
        "platform-admin-held-in-a-session",
    ],
)
def test_a_star_token_is_told_its_list_leaves_namespaces_out_and_what_it_can_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    claims: dict[str, Any],
    said: str,
) -> None:
    """Fails when the list of a token that names `*`, which holds grants on only some of
    the namespaces it reaches, reads as all of them, when the line names `--all` to a
    token `namespace.list` refuses (a namespace admin, or an org admin of `*`), when it
    lands on standard output, or when a token that names no `*` is told so."""
    head = "Your token names `*`, so it reaches namespaces this list leaves out; "
    _wired(monkeypatch, tmp_path, _Wire([_row("personal-ada", True, role="admin")]))
    monkeypatch.setenv("LOOM_API_KEY", _token(**claims))
    for json_flag in ((), ("--json",)):
        code, out, err = _list(capsys, *json_flag)
        assert code == 0 and err == f"{head}{said}\n"
        assert not any("Your token" in line for line in out)
    monkeypatch.setenv("LOOM_API_KEY", _token(org="acme", namespaces=["personal-ada"]))
    assert _list(capsys)[2] == ""


@pytest.mark.parametrize(
    "claims",
    [
        {"creator": "ada@acme.test"},
        {"ns_roles": {"*": "writer", "personal-ada": "admin"}},
    ],
    ids=["delegated", "scoped"],
)
def test_a_delegated_or_scoped_star_token_is_told_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    claims: dict[str, Any],
) -> None:
    """Fails when the `*` note is printed for a token whose `*` the gate does not take as
    the whole org: a delegated token (the one `loom token create` and Settings → Tokens
    mint) reaches only where its creator holds a grant, and a scoped token only its role
    map, which list_mine already lists."""
    _wired(monkeypatch, tmp_path, _Wire([_row("personal-ada", True, role="admin")]))
    star = {"org": "acme", "namespaces": ["*"], "roles": ["platform_admin"]}
    monkeypatch.setenv("LOOM_API_KEY", _token(**star, **claims))
    assert _list(capsys)[2] == ""


@pytest.mark.parametrize(
    "claims",
    [{"creator": "ada@acme.test"}, {"ns_roles": {"personal-ada": "writer"}}],
    ids=["delegated", "scoped"],
)
def test_a_grant_row_where_a_scoped_or_delegated_token_holds_no_role_says_none(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    claims: dict[str, Any],
) -> None:
    """Fails when a grant the token cannot use reads as held: list_mine answers a scoped
    or delegated token's own role on each active row, and a null there is no role once the
    answer says it read the roles. A flat token's null is a role nobody asked about, and
    an answer that did not read them (an older server's, or an unread gate) says nothing."""
    rows = [
        _row("personal-ada", True, role="admin", token_role="writer"),
        _row("ops", True, role="admin"),
        _row("billing", None, role="viewer", status="pending"),
    ]
    wire = _wired(monkeypatch, tmp_path, _Wire(rows, token_roles_read=True))
    monkeypatch.setenv("LOOM_API_KEY", _token(org="acme", namespaces=["personal-ada"], **claims))
    code, out, err = _list(capsys)
    assert (code, err) == (0, "")
    role_at, kind_at = out[0].index("ROLE"), out[0].index("KIND")
    cells = {line[:role_at].strip(): line[role_at:kind_at].strip() for line in out[1:4]}
    assert cells == {
        "personal-ada": "admin (token: writer)",
        "ops": "admin (token: none)",
        "billing": "viewer requested, waiting",
    }
    monkeypatch.setenv("LOOM_API_KEY", _token(org="acme", namespaces=["personal-ada"]))
    assert _list(capsys)[1][2].split()[:2] == ["ops", "admin"]
    monkeypatch.setenv("LOOM_API_KEY", _token(org="acme", namespaces=["ops"], **claims))
    wire.rows, wire.more = [_row("ops", True, role="admin")], {}
    assert _list(capsys)[1][1].split() == ["ops", "admin", "memory", "yes"]
    unread = ["namespace.list_mine: token_roles_unread (registry unreadable)"]
    wire.more = {"token_roles_read": False, "degraded": unread}
    code, out, err = _list(capsys)
    assert out[1].split() == ["ops", "admin", "memory", "yes"]
    assert err == f"degraded: {unread[0]}\n"


def _paged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`namespace.list` answering `pages` in turn; each body, as its input model reads it."""
    bodies: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/namespace.list"
        bodies.append(NamespaceListInput.model_validate(json.loads(request.content)).model_dump())
        return httpx.Response(200, json=pages[len(bodies) - 1])

    _wired(monkeypatch, tmp_path, server)
    return bodies


def test_all_lists_every_namespace_of_the_org_page_by_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--all` reads the caller's memberships instead of `namespace.list`,
    stops after its first page, leaves out a row's kind, visibility or owner, or drops
    what an earlier page could not read (a restricted namespace left out unread)."""
    pages = [
        {
            "rows": [_entry("agt-o11y", owner_email="pat@acme.test")],
            "next_cursor": "c1",
            "degraded": ["identity: restricted_unverified"],
        },
        {"rows": [_entry("team", kind="bench", visibility="public")], "next_cursor": None},
    ]
    bodies = _paged(monkeypatch, tmp_path, pages)
    code, out, err = _list(capsys, "--all")
    assert (code, err) == (0, "degraded: identity: restricted_unverified\n")
    assert [(b["cursor"], b["limit"]) for b in bodies] == [(None, 2000), ("c1", 2000)]
    assert out == [
        "NAMESPACE  KIND    VISIBILITY  OWNER",
        "agt-o11y   memory  private     pat@acme.test",
        "team       bench   public      -",
        "",
    ]
    bodies.clear()
    code, out, err = _list(capsys, "--all", "--json")
    assert (code, err) == (0, "degraded: identity: restricted_unverified\n")
    assert [row["namespace"] for row in json.loads("\n".join(out))] == ["agt-o11y", "team"]


def test_all_refused_exits_1_with_one_line_and_no_output(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a token `namespace.list` refuses gets a traceback, a partial table, or
    an exit that reads as success."""
    server.refusals["namespace.list"] = (
        403,
        {"code": "AUTH_INSUFFICIENT", "message": "namespace.list needs an org admin"},
    )
    code, out, err = _list(capsys, "--all")
    assert (code, out) == (1, [""])
    assert len(err.splitlines()) == 1 and "namespace.list needs an org admin" in err


def _entry(namespace: str, **more: Any) -> dict[str, Any]:
    """A `namespace.list` row as the server's output model serves it."""
    fields: dict[str, Any] = {"owner_email": "", "description": "", "tags": [], "active": True}
    fields |= {"created_at": READ_AT, "updated_at": READ_AT}
    row = _NamespaceEntry(namespace=namespace, **{**fields, **more})
    served: dict[str, Any] = NamespaceListOutput(rows=[row]).model_dump(mode="json")
    return served["rows"][0]  # type: ignore[no-any-return]


def test_list_notes_go_to_standard_error(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """What the answer could not read is said in text and with `--json`, whose output is
    the rows alone."""
    server.rows = [_row("team", True)]
    server.extra[LIST] = {"degraded": ["in_sessions_unread"]}
    code, out, err = _list(capsys)
    assert (code, err) == (0, "degraded: in_sessions_unread\n")
    assert out == [HEADER, "team       viewer  memory  yes", ""]
    code, out, err = _list(capsys, "--json")
    assert (code, err) == (0, "degraded: in_sessions_unread\n")
    assert json.loads("\n".join(out)) == server.rows


def test_show_prints_the_policy_fields_first_then_the_rest(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert set(cli_namespace.POLICY_FIELDS) <= set(NamespaceGetOutput.model_fields)
    assert set(cli_namespace.POLICY_FIELDS) <= set(NamespaceRegisterInput.model_fields)
    assert set(cli_namespace.POLICY_FIELDS) <= set(STORED)
    # A line break in a stored text stays on the field's line.
    server.row["description"] = "Support team notes\nand runbooks"
    code, out, err = _run(capsys, "show", "support")
    assert (code, err) == (0, "")
    lines = out.split("\n")
    expected = [
        "support",
        _shown("owner_email", "alice@example.com"),
        _shown("tags", '["team"]'),
        _shown("visibility", "private"),
        _shown("retention_days", "0"),
        _shown("review_policy", "off"),
        _shown("memory_protection", "off"),
        _shown("writer_proposals", "off"),
        _shown("clean_up_auto", '""'),
        _shown("curator_mode", "findings"),
        _shown("reminder_inbox", '""'),
        _shown("proposal_policy", json.dumps(MANUAL)),
        _shown("user_corrections", "null"),
        _shown("link_suggestions", "null"),
        _shown("coverage_sweep", "null"),
        "",
        _shown("kind", "memory"),
        _shown("description", "Support team notes\\nand runbooks"),
    ]
    assert lines[: len(expected)] == expected
    # Then every other field of the answer, in the order served, one line each.
    (served,) = server.answers
    rest = [name for name in served if name not in cli_namespace.POLICY_FIELDS]
    rest = [name for name in rest if name not in ("found", "namespace")]
    assert [line.split()[0] for line in lines[lines.index("") + 1 : -1]] == rest
    assert lines[-1] == ""
    assert server.calls == [(GET, SUPPORT)]


def test_show_prints_no_line_for_a_field_the_server_does_not_serve(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build that serves no `user_corrections` gets no such line, and the notes of an
    answer are said on standard error, never as a row."""
    server.without[GET] = ("user_corrections",)
    server.extra[GET] = {"degraded": ["guide_unread"]}
    code, out, err = _run(capsys, "show", "support")
    assert (code, err) == (0, "degraded: guide_unread\n")
    names = [line.split()[0] for line in out.split("\n") if line.startswith("  ")]
    assert "user_corrections" not in names and "degraded" not in names
    policy = [n for n in cli_namespace.POLICY_FIELDS if n != "user_corrections"]
    assert names[: len(policy)] == policy
    code, out, err = _run(capsys, "show", "support", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == server.answers[-1]
    assert server.ops() == [GET, GET]


def test_a_namespace_with_no_row_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.row = {"found": False, "namespace": "support"}
    assert _run(capsys, "show", "support") == (1, "", NOT_REGISTERED)
    assert _run(capsys, "show", "support", "--json") == (1, "", NOT_REGISTERED)
    # `set` creates no namespace.
    assert _run(capsys, "set", "support", "retention_days=30", "--apply") == (
        1,
        "",
        NOT_REGISTERED,
    )
    assert server.ops() == [GET, GET, GET]


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_set_without_apply_prints_before_and_after_and_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    tokens = ("retention_days=30", "visibility=private", "traffic_class=production")
    code, out, err = _run(capsys, "set", "support", *tokens, *flags)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would send namespace.register for support:",
        "  retention_days  0 -> 30",
        # The answer serves no `traffic_class`: the row holds it as a tag.
        "  traffic_class   (not served) -> production",
        "already held, not sent: visibility",
        APPLY_HINT,
        "",
    ]
    assert server.calls == [(GET, SUPPORT)]


def test_set_prints_a_default_answer_set_change_and_sends_nothing_without_apply(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.row["assistant_default_namespaces"] = []
    code, out, err = _run(capsys, "set", "support", "assistant_default_namespaces=docs-public")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would send namespace.register for support:",
        '  assistant_default_namespaces  [] -> ["docs-public"]',
        APPLY_HINT,
        "",
    ]
    assert server.calls == [(GET, SUPPORT)]
    code, _, err = _run(
        capsys, "set", "support", "assistant_default_namespaces=docs-public", "--apply"
    )
    assert (code, err) == (0, "")
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    sent = {**SUPPORT, **owner, "assistant_default_namespaces": ["docs-public"]}
    assert server.calls[-1] == (REGISTER, sent)


def test_set_sends_the_stored_owner_and_tags_and_only_what_changed(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.registered["retention_applies_by"] = APPLIES_BY
    tokens = ("retention_days=30", "visibility=private", "traffic_class=production")
    code, out, err = _run(capsys, "set", "support", *tokens, "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "sent namespace.register for support:",
        "  retention_days  0 -> 30",
        "  traffic_class   (not served) -> production",
        "already held, not sent: visibility",
        f"the new retention reaches the rows written before it by about {APPLIES_BY}",
        "",
    ]
    # The stored owner and tags and the two fields that differ: `visibility` is not sent,
    # so the server keeps it as it keeps every setting the command did not name.
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    changed = {"retention_days": 30, "traffic_class": "production"}
    assert server.calls == [(GET, SUPPORT), (REGISTER, {**SUPPORT, **owner, **changed})]
    # Tags given replace the stored list, and an empty text is sent as given.
    server.row["reminder_inbox"] = "support-reviews"
    code, _, err = _run(capsys, "set", "support", "tags=x", "tags=y", "reminder_inbox=", "--apply")
    assert (code, err) == (0, "")
    sent = {**SUPPORT, **owner, "tags": ["x", "y"], "reminder_inbox": ""}
    assert server.calls[-1] == (REGISTER, sent)


@pytest.mark.parametrize(("served", "before"), [(True, "false"), (False, "(not served)")])
def test_set_sends_label_person_writes_with_the_stored_owner_and_tags(
    server: _Server, capsys: pytest.CaptureFixture[str], served: bool, before: str
) -> None:
    """`label_person_writes` takes no dry run: --apply sends it beside the owner and tags
    the operation requires, compared with the value `label_settings` serves (its default
    while that is null), or with none from a server that serves no label setting; the
    answer echoes it."""
    if not served:
        server.without[GET] = ("label_person_writes", "label_settings")
    server.registered["label_person_writes"] = True
    code, out, err = _run(capsys, "set", "support", "label_person_writes=true", "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "sent namespace.register for support:",
        f"  label_person_writes  {before} -> true",
        "",
    ]
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    sent = {**SUPPORT, **owner, "label_person_writes": True}
    assert server.calls == [(GET, SUPPORT), (REGISTER, sent)]


def test_set_sends_no_label_person_writes_the_row_holds(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """`namespace.get` serves the stored `label_person_writes` in `label_settings`: a value
    the row holds is not sent."""
    server.row["label_settings"] = {**cli_namespace.LABEL_DEFAULTS, "label_person_writes": True}
    code, out, err = _run(capsys, "set", "support", "label_person_writes=true", "--apply")
    assert (code, out, err) == (0, "no change: support already holds every value given\n", "")
    assert server.ops() == [GET]


def test_set_lays_an_object_over_the_stored_one(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The operation replaces an object whole, so one key given rides with the stored
    ones; an empty object clears; a null is sent as a null."""
    server.row |= {
        "proposal_policy": {**MANUAL, "mode": "auto"},
        "retrieval_defaults": {"top_k": 5},
        "coverage_sweep": True,
    }
    code, out, _ = _run(capsys, "set", "support", "proposal_policy.reject_after_fails=3", "--apply")
    policy = server.calls[-1][1]["proposal_policy"]
    assert code == 0 and policy == {**MANUAL, "mode": "auto", "reject_after_fails": 3}
    assert type(policy["reject_after_fails"]) is int
    before, after = json.dumps({**MANUAL, "mode": "auto"}), json.dumps(policy)
    assert out.split("\n")[1] == f"  proposal_policy  {before} -> {after}"
    code, _, _ = _run(capsys, "set", "support", "retrieval_defaults:={}", "--apply")
    assert code == 0 and server.calls[-1][1]["retrieval_defaults"] == {}
    code, out, _ = _run(capsys, "set", "support", "coverage_sweep:=null", "--apply")
    assert code == 0 and out.split("\n")[1] == "  coverage_sweep  true -> null"
    sent = server.calls[-1][1]
    assert "coverage_sweep" in sent and sent["coverage_sweep"] is None
    # Over a row that inherits already there is nothing to send.
    server.row["coverage_sweep"] = None
    registers = server.ops().count(REGISTER)
    code, out, _ = _run(capsys, "set", "support", "coverage_sweep:=null", "--apply")
    assert (code, out) == (0, "no change: support already holds every value given\n")
    assert server.ops().count(REGISTER) == registers == 3


def test_set_with_nothing_to_change_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    said = "no change: support already holds every value given\n"
    held = ("set", "support", "visibility=private", "retention_days=0")
    assert _run(capsys, *held) == (0, said, "")
    assert _run(capsys, *held, "--apply") == (0, said, "")
    # With `--json` standard output holds JSON or nothing.
    assert _run(capsys, *held, "--apply", "--json") == (0, "", said)
    # A single-precision column serves the 0.7 it stores as the nearest value it holds.
    server.row["conflict_threshold"] = 0.699999988079071
    assert _run(capsys, "set", "support", "conflict_threshold=0.7", "--apply") == (0, said, "")
    assert server.ops() == [GET, GET, GET, GET]


def test_set_refuses_what_is_not_a_setting(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _refused(
        capsys,
        "set",
        "name at least one setting, as name=value; `loom call namespace.register --help` "
        "lists them",
    )
    # The keys any operation's body takes are no setting of the row.
    for name in ("namespace", "org", "agent"):
        why = f"{name} is not a field of namespace.register this command takes; {NOT_TAKEN}"
        _refused(capsys, "set", why, f"{name}=other", "--apply")
    _refused(
        capsys,
        "set",
        "tag_registry is not set here: namespace.register adds or replaces an entry by its "
        "memory_type and removes none, so no before and after can be printed; send it with "
        "loom call namespace.register --namespace support --org acme",
        "tag_registry:=[]",
    )
    for name in ("user_corrections", "retention_days"):
        _refused(
            capsys,
            "set",
            f'{name}:=null changes nothing: namespace.register reads a null there as "keep '
            'the stored value"; only capture_generation_io, coverage_sweep and '
            "conflict_threshold take null, which returns them to the inherited value",
            f"{name}:=null",
            "--apply",
        )
    # A name the operation's body lacks is refused by the parser, with the nearest field.
    with pytest.raises(SystemExit) as refused:
        _run(capsys, "set", "support", "retention=30")
    assert refused.value.code == 2 and "retention_days" in capsys.readouterr().err
    assert server.calls == []


def test_the_null_rule_and_the_applied_targets_are_the_servers() -> None:
    """Fails when the server stores a null for a setting `set` refuses one for, keeps the
    stored value where `set` sends one, applies another draft target or takes another
    number of drafts than the command holds."""
    from server.identity.app.namespace import registry_row
    from server.identity.app.namespace_tune_apply import INNER_OPS

    stored = {
        "owner_email": "alice@example.com",
        "conversation_logging_enabled": False,
        "capture_generation_io": True,
        "coverage_sweep": True,
        "conflict_threshold": 0.9,
        "user_corrections": False,
        "retention_days": 30,
    }
    now = datetime(2027, 2, 1)

    def written(name: str) -> Any:
        """What a register that sends `name` as null stores for it."""
        form = NamespaceRegisterInput(**SUPPORT, owner_email="alice@example.com", **{name: None})
        return registry_row(form, stored, now)[name]

    for name in cli_namespace.NULL_INHERITS:
        assert written(name) is None, name
    for name in ("user_corrections", "retention_days"):
        assert written(name) == stored[name], name
    assert set(cli_namespace.APPLIED_TARGETS) == set(INNER_OPS)
    fields = set(NamespaceRegisterInput.model_fields)
    assert {*cli_namespace.NOT_SET, *cli_namespace.NULL_INHERITS} <= fields

    def named(count: int) -> list[dict[str, Any]]:
        return [{"target": "namespace.category", "id": f"{at:016x}"} for at in range(count)]

    NamespaceTuneApplyInput(**SUPPORT, proposals=named(cli_namespace.MAX_APPLIED))
    with pytest.raises(ValidationError):
        NamespaceTuneApplyInput(**SUPPORT, proposals=named(cli_namespace.MAX_APPLIED + 1))


def test_set_names_assist_and_points_at_the_curator_help(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.row["curator_mode"] = "off"
    code, out, err = _run(capsys, "set", "support", "curator_mode=assist")
    assert (code, err) == (0, "")
    assert out.split("\n")[1:] == [
        "  curator_mode  off -> assist",
        "curator_mode assist sends content of this namespace to the deployment's model "
        "provider; `loom curator mode --help` lists what is sent.",
        APPLY_HINT,
        "",
    ]
    code, out, err = _run(capsys, "set", "support", "curator_mode=findings")
    assert (code, err) == (0, "")
    assert out.split("\n")[1:] == ["  curator_mode  off -> findings", APPLY_HINT, ""]


AUTO_NOTE = (
    "proposal_policy mode auto rejects a proposal once its failed graded runs reach "
    "reject_after_fails, and this policy's reject_after_fails is 0, so it rejects none. "
    "No mode accepts a proposal: a person who administers the namespace does, with "
    "`loom proposals accept`."
)


def test_set_says_when_an_automatic_proposal_policy_rejects_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """`mode=auto` only rejects, at `reject_after_fails` failed graded runs: over the
    default count of 0 it changes nothing, which the dry run and the applied change say."""
    auto = json.dumps({**MANUAL, "mode": "auto"})
    code, out, err = _run(capsys, "set", "support", "proposal_policy.mode=auto")
    assert (code, err) == (0, "")
    assert out.split("\n")[1:] == [
        f"  proposal_policy  {json.dumps(MANUAL)} -> {auto}",
        AUTO_NOTE,
        APPLY_HINT,
        "",
    ]
    code, out, err = _run(capsys, "set", "support", "proposal_policy.mode=auto", "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n")[2:] == [AUTO_NOTE, ""]
    # A count to reject at gives the mode its effect.
    code, out, err = _run(
        capsys,
        "set",
        "support",
        "proposal_policy.mode=auto",
        "proposal_policy.reject_after_fails=3",
    )
    assert (code, err) == (0, "") and AUTO_NOTE not in out


def test_set_exits_1_when_the_server_did_not_apply_a_field(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build that does not know a field answers the call and names the field: the
    change was not stored, so the command does not exit 0."""
    server.extra[REGISTER] = {"ignored_args": ["user_corrections"]}
    code, out, err = _run(capsys, "set", "support", "user_corrections=false", "--apply")
    assert code == 1
    assert out.split("\n") == [
        "sent namespace.register for support:",
        "  user_corrections  null -> false",
        "",
    ]
    assert err == "not applied by the server: user_corrections\n"
    code, out, err = _run(capsys, "set", "support", "user_corrections=false", "--apply", "--json")
    assert (code, err) == (1, "") and json.loads(out) == server.answers[-1]


def test_set_json_prints_the_body_then_the_answer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "set", "support", "retention_days=30", "--json")
    assert (code, err) == (0, f"{APPLY_HINT}\n")
    body = {**SUPPORT, "owner_email": "alice@example.com", "tags": ["team"], "retention_days": 30}
    assert json.loads(out) == body
    assert server.ops() == [GET]
    code, out, err = _run(capsys, "set", "support", "retention_days=30", "--json", "--apply")
    assert (code, err) == (0, "")
    assert json.loads(out) == server.answers[-1]
    assert server.calls[-1] == (REGISTER, body)


def test_writer_proposals_checks_the_owner_and_only_sends_tags_when_changed(
    server: _Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    server.registered["writer_proposals"] = "required"
    for extra, tags in (([], {}), (["tags=ops"], {"tags": ["ops"]})):
        args = ["set", "support", "writer_proposals=required", *extra, "--apply"]
        assert _run(capsys, *args)[0] == 0
        assert server.calls[-1] == (
            REGISTER,
            {
                **SUPPORT,
                "owner_email": "alice@example.com",
                "expected_owner_email": "alice@example.com",
                "writer_proposals": "required",
                **tags,
            },
        )


def test_set_refuses_a_writer_rule_the_server_does_not_serve(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.without[GET] = ("writer_proposals",)
    code, _, err = _run(capsys, "set", "support", "writer_proposals=required", "--apply")
    assert code == 2 and "proposal rule" in err
    assert server.ops() == [GET]


def test_set_sends_protected_prefixes_only_from_a_persons_terminal(
    server: _Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A shell an agent runs may hold the person's session: a prefix change, a person's
    act, is sent only once the person at the terminal agrees; a dry run asks nothing."""
    prefixes = ('protected_prefixes:=["policies/"]',)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert _run(capsys, "set", "support", *prefixes)[0] == 0
    with pytest.raises(SystemExit) as stopped:
        cli.main(["namespace", "set", "support", *prefixes, "--apply", "--org", "acme"])
    assert stopped.value.code == 2
    assert capsys.readouterr().err == (
        "loom namespace set (it sets protected_prefixes): a person must run this in their "
        "own terminal; agents: tell the user\n"
    )
    assert server.ops() == [GET, GET]
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    stored = {"prefix": "policies/", "set_by": "human:alice", "set_at": READ_AT}
    server.registered["document_rules"] = {"namespace": "support", "protected_prefixes": [stored]}
    assert _run(capsys, "set", "support", *prefixes, "--apply")[0] == 0
    assert server.calls[-1][0] == REGISTER
    assert server.calls[-1][1]["protected_prefixes"] == ["policies/"]


def _grant(subject: str, status: str = "active") -> dict[str, Any]:
    return {
        "subject": subject,
        "role": "admin" if subject.startswith("alice") else "viewer",
        "status": status,
        "granted_at": READ_AT,
        "granted_by": "alice@example.com",
    }


RESTRICT = ("classification=restricted",)
RESTRICT_LINES = [
    "restricting support is permanent: no command or op returns it to standard",
    "after it, a read or write needs a direct grant of the caller's own, and a token that "
    "names support or the caller's own sign-in: 2 people hold a direct grant here",
    "grants that are not direct (group or inherited), tokens whose namespace claim is `*` "
    "and org-readable rules stop reaching it",
    "visibility becomes private, and the join policy approval unless it is closed or approval",
]


def test_restricting_prints_what_it_does_and_sends_nothing_without_apply(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The dry run counts the active direct grants on one page and says what stops reaching
    the namespace; past one page the count is 500 or more."""
    server.row["classification"] = "standard"
    server.grants = [
        _grant("alice@example.com"),
        _grant("bob@example.com"),
        _grant("cy", "pending"),
    ]

    code, out, err = _run(capsys, "set", "support", *RESTRICT)

    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would send namespace.register for support:",
        "  classification  standard -> restricted",
        *RESTRICT_LINES,
        APPLY_HINT,
        "",
    ]
    assert server.ops() == [GET, GRANTS]
    server.more_grants = True
    _, out, _ = _run(capsys, "set", "support", *RESTRICT)
    assert "own sign-in: 500 or more people hold a direct grant here" in out
    assert REGISTER not in server.ops()


def test_restricting_is_sent_only_when_the_person_types_the_namespace_name(
    server: _Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a terminal nothing is sent (exit 2); on one, the effect is printed again and
    any answer but the namespace's exact name sends nothing (exit 1)."""
    server.row["classification"] = "standard"
    server.grants = [_grant("alice@example.com"), _grant("bob@example.com")]
    apply = ["namespace", "set", "support", *RESTRICT, "--apply", "--org", "acme"]
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        cli.main(apply)
    assert stopped.value.code == 2
    assert "it sets classification" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    prompts: list[str] = []

    def answer(text: str) -> Any:
        def typed(prompt: str) -> str:
            prompts.append(prompt)
            return text

        return typed

    for wrong in ("y", "yes", "Support", "support-x"):
        monkeypatch.setattr("builtins.input", answer(wrong))
        with pytest.raises(SystemExit) as stopped:
            cli.main(apply)
        assert stopped.value.code == 1
    err = capsys.readouterr().err
    assert all(text in err for text in RESTRICT_LINES)
    assert prompts[-1].endswith("Type support to send it as you: ")
    assert REGISTER not in server.ops()
    monkeypatch.setattr("builtins.input", answer("support"))
    server.registered["classification"] = "restricted"

    code, out, _ = _run(capsys, "set", "support", *RESTRICT, "--apply")

    assert code == 0 and "  classification  standard -> restricted" in out
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    assert server.calls[-1] == (REGISTER, {**SUPPORT, **owner, "classification": "restricted"})


def test_a_restricted_namespace_is_not_sent_again(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.row["classification"] = "restricted"

    code, out, _ = _run(capsys, "set", "support", *RESTRICT, "--apply")

    assert (code, out) == (0, "no change: support already holds every value given\n")
    assert server.ops() == [GET]


def test_a_refused_register_exits_1(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    refusal = {"code": "AUTH_INSUFFICIENT", "message": "this call needs a higher role"}
    server.refusals = {REGISTER: (403, refusal)}
    code, out, err = _run(capsys, "set", "support", "retention_days=30", "--apply")
    assert (code, out) == (1, "")
    assert err == "loom namespace: [AUTH_INSUFFICIENT] this call needs a higher role\n"
    assert BEARER not in out + err
    # One attempt: the refusal is printed at once.
    assert server.ops() == [GET, REGISTER]


def test_curator_mode_sends_the_row_namespace_set_sends(
    server: _Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`loom curator mode` builds its row with this module's read and row: the two
    commands send equal bodies, and a read that fails here fails the curator's command."""
    server.row["curator_mode"] = "off"
    mode = ["curator", "mode", "--namespace", "support", "findings", "--apply", "--org", "acme"]
    assert cli.main(mode) == 0
    assert _run(capsys, "set", "support", "curator_mode=findings", "--apply")[0] == 0
    (_, _), (first, by_curator), (_, _), (second, by_set) = server.calls
    assert first == second == REGISTER and by_curator == by_set

    async def unread(agent: Any, namespace: str) -> dict[str, Any]:
        raise ValueError(f"no row of {namespace} was read")

    monkeypatch.setattr(cli_namespace, "stored_row", unread)
    assert cli.main(mode) == 1
    assert capsys.readouterr().err == "loom curator: no row of support was read\n"
    assert len(server.calls) == 4


def test_tune_lists_each_draft_with_its_index_target_and_undo(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "tune", "support")
    assert (code, err) == (0, "")
    keep = "add --out FILE to keep the drafts: --from FILE applies the ones you choose"
    assert out.split("\n") == [*LISTED, keep, ""]
    assert server.calls == [(TUNE, SUPPORT)]
    code, out, err = _run(capsys, "tune", "support", "--json")
    assert (code, err) == (0, "") and json.loads(out) == server.answers[-1]
    # No draft, and none that this command applies: no line about a file.
    server.drafts = []
    code, out, err = _run(capsys, "tune", "support")
    assert (code, err) == (0, "")
    assert out.split("\n") == ["No draft for support.", LISTED[-1], ""]
    server.drafts = [ONTOLOGY]
    code, out, _ = _run(capsys, "tune", "support")
    assert code == 0 and out.split("\n")[0] == f"1 draft for support, read {READ_AT}:"
    assert len(out.split("\n")) == 4


def test_tune_sends_its_tokens_and_out_keeps_them_with_the_answer(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = tmp_path / "my drafts.json"
    # A file of that name is replaced, and with it its mode.
    kept.write_text("old")
    kept.chmod(0o644)
    tokens = ("min_rows=10", "draft_entity_types=true")
    code, out, err = _run(capsys, "tune", "support", *tokens, "--out", str(kept))
    assert (code, err) == (0, "")
    inputs = {"min_rows": 10, "draft_entity_types": True}
    assert server.calls == [(TUNE, {**SUPPORT, **inputs})]
    assert type(server.calls[0][1]["min_rows"]) is int
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    written = kept.read_text(encoding="utf-8")
    assert written.endswith("}\n")
    assert json.loads(written) == {"inputs": inputs, "answer": server.answers[0]}
    quoted = shlex.quote(str(kept))
    assert out.split("\n") == [
        *LISTED,
        f"written to {quoted}; read the chosen drafts with "
        f"`loom namespace tune support --org acme --from {quoted} --only INDEX`, "
        "then add --apply",
        "",
    ]
    # Run against another server and profile, the `--from` command names both.
    _signed_in_elsewhere(tmp_path)
    code, out, err = _run(capsys, "tune", "support", "--out", str(kept), *ELSEWHERE)
    assert (code, err) == (0, "")
    assert out.split("\n")[-2] == (
        f"written to {quoted}; read the chosen drafts with "
        f"`loom namespace tune support --org acme{REPEATED} --from {quoted} --only INDEX`, "
        "then add --apply"
    )
    # `--json` prints the answer and still writes the file.
    kept.unlink()
    code, out, err = _run(capsys, "tune", "support", "--out", str(kept), "--json")
    assert (code, err) == (0, "") and json.loads(out) == server.answers[-1]
    assert json.loads(kept.read_text(encoding="utf-8"))["inputs"] == {}
    calls = len(server.calls)
    missing = str(tmp_path / "none" / "drafts.json")
    _refused(capsys, "tune", f"--out: the folder of {missing} does not exist", "--out", missing)
    # A folder is no file to write: refused before the request, not after the answer.
    _refused(capsys, "tune", f"--out: {tmp_path} cannot be written", "--out", str(tmp_path))
    why = f"namespace is not a field of namespace.tune this command takes; {NOT_TAKEN}"
    _refused(capsys, "tune", why, "namespace=other")
    assert len(server.calls) == calls


def test_from_prints_the_chosen_drafts_and_sends_nothing(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = _file(tmp_path, [GUIDE, CATEGORY, ONTOLOGY, SECOND])
    code, out, err = _run(capsys, "tune", "support", "--from", file)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "1  namespace.guide  Name the key prefixes the guide leaves out",
        "--- current guide, revision 4",
        "+++ proposed guide",
        "@@ -1,2 +1,3 @@",
        " # Guide",
        " Keys are kebab-case.",
        "+Prefixes: billing/, support/.",
        "  undo: available",
        "2  namespace.category  Register the category billing",
        "  name      billing",
        "  current   (none)",
        "  proposed  Invoices and refunds",
        "  undo: available while no memory is filed under it",
        "4  namespace.category  Register the category refunds",
        "  name      refunds",
        "  current   Money returned",
        "  proposed  Refund requests and their outcome",
        "  undo: available while no memory is filed under it",
        "would send namespace.tune_apply for 3 drafts of support",
        APPLY_HINT,
        "",
    ]
    # A guide draft whose text the guide holds, and a control character in a draft.
    same = {**GUIDE, "proposed": GUIDE_NOW, "title": "Keep\x1b[2Jthe guide"}
    code, out, _ = _run(capsys, "tune", "support", "--from", _file(tmp_path, [same]), "--dry-run")
    assert code == 0 and out.split("\n") == [
        "1  namespace.guide  Keep\\x1b[2Jthe guide",
        "the guide already holds this text",
        "  undo: available",
        "would send namespace.tune_apply for 1 draft of support",
        APPLY_HINT,
        "",
    ]
    assert server.calls == []


def test_from_apply_sends_the_ids_and_the_values_the_drafts_were_read_with(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.results = [_result(GUIDE, "applied", revision=5), _result(CATEGORY, "applied")]
    file = _file(tmp_path, DRAFTS, min_rows=10, draft_entity_types=True)
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--apply")
    assert (code, err) == (0, "")
    # One call, never a read: the two drafts the operation applies, by id and revision,
    # and the `min_rows` they were read with. The read sent no `max_category_proposals`.
    body = {**SUPPORT, "proposals": [_named(GUIDE), _named(CATEGORY)], "min_rows": 10}
    assert server.calls == [(TUNE_APPLY, body)]
    assert body["proposals"][0]["current_revision"] == 4
    assert "Prefixes" not in json.dumps(server.calls) and "Invoices" not in json.dumps(server.calls)
    # The dry run's `--json` is that body, less what the session adds, and no register:
    # an ontology draft is chosen only by --only.
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--json")
    assert (code, err) == (0, f"{APPLY_HINT}\n")
    sent = {name: body[name] for name in ("proposals", "min_rows")}
    assert json.loads(out) == {"tune_apply": sent, "register_ontology": []}
    assert len(server.calls) == 1


def test_only_chooses_by_index_in_the_order_given(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.results = [_result(CATEGORY, "applied"), _result(GUIDE, "applied", revision=5)]
    file = _file(tmp_path, DRAFTS)
    only = ("--only", "2", "--only", "1", "--only", "2")
    code, _, err = _run(capsys, "tune", "support", "--from", file, *only, "--apply")
    assert (code, err) == (0, "")
    assert server.calls == [
        (TUNE_APPLY, {**SUPPORT, "proposals": [_named(CATEGORY), _named(GUIDE)]})
    ]
    for index in ("0", "4"):
        why = f"{file} holds no draft {index}: it has 3"
        _refused(capsys, "tune", why, "--from", file, "--only", index, "--apply")
    _refused(
        capsys,
        "tune",
        "draft 1 (extraction_instructions.request) is not applied by this command: "
        "memory.set_from_messages applies it",
        "--from",
        _file(tmp_path, [RULE]),
        "--only",
        "1",
    )
    needs_file = (
        "--only, --reject and --apply take a drafts file: read with --out FILE, then run "
        "--from FILE"
    )
    _refused(capsys, "tune", needs_file, "--only", "1")
    _refused(capsys, "tune", needs_file, "--apply")
    _refused(capsys, "tune", needs_file, "--reject")
    _refused(
        capsys,
        "tune",
        "--from takes the drafts and the values they were read with from the file: name no field",
        "min_rows=10",
        "--from",
        file,
    )
    many = [{**CATEGORY, "id": f"{at:016x}"} for at in range(cli_namespace.MAX_APPLIED + 1)]
    crowded = _file(tmp_path, many)
    why = "at most 20 drafts in one call: name them with --only"
    _refused(capsys, "tune", why, "--from", crowded, "--apply")
    _refused(capsys, "tune", why, "--from", crowded, "--only", "1-21", "--apply")
    assert len(server.calls) == 1
    # The cap is namespace.tune_apply's: ontology drafts are one register each.
    registers = [_ontology(f"term_{at}", f"Register term_{at}") for at in range(30)]
    code, out, _ = _run(
        capsys, "tune", "support", "--from", _file(tmp_path, registers), "--only", "1-30"
    )
    assert code == 0 and out.count("would register term_") == 30


def test_a_file_that_is_no_drafts_file_or_of_another_namespace_is_refused(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "drafts.json"
    no_file = f"{file} is not a drafts file written by --out"
    _refused(capsys, "tune", no_file, "--from", str(file), "--apply")
    held = json.loads(Path(_file(tmp_path, DRAFTS)).read_text())
    not_drafts: list[bytes] = [
        b"\xff\xfe not text",
        b"not json",
        b"[]",
        json.dumps({"inputs": {}, "answer": {"proposals": ["a"]}}).encode(),
        json.dumps({"answer": held["answer"]}).encode(),
    ]
    for content in not_drafts:
        file.write_bytes(content)
        _refused(capsys, "tune", no_file, "--from", str(file), "--apply")
    for scope in ({"namespace": "billing"}, {"org": "other"}):
        theirs = {**SUPPORT, **scope}
        file.write_text(json.dumps({**held, "answer": {**held["answer"], **scope}}))
        why = (
            f"{file} holds the drafts of {theirs['org']}/{theirs['namespace']}, not of acme/support"
        )
        _refused(capsys, "tune", why, "--from", str(file), "--apply")
    assert server.calls == []


def test_a_file_with_no_draft_to_apply_sends_nothing(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nothing = json.dumps({"tune_apply": None, "register_ontology": []}, indent=2) + "\n"
    file = _file(tmp_path, [RULE])
    said = f"nothing to apply: {file} holds no guide or category draft\n"
    assert _run(capsys, "tune", "support", "--from", file, "--apply") == (0, said, "")
    assert _run(capsys, "tune", "support", "--from", file, "--apply", "--json") == (
        0,
        nothing,
        said,
    )
    # Ontology drafts wait for --only, and the line says how to choose them.
    file = _file(tmp_path, [ONTOLOGY, RULE, CUSTOMER])
    held = (
        f"nothing to apply: {file} holds no guide or category draft; its 2 ontology drafts "
        "are chosen with --only N[,M-K]\n"
    )
    assert _run(capsys, "tune", "support", "--from", file, "--apply") == (0, held, "")
    assert _run(capsys, "tune", "support", "--from", file, "--json") == (0, nothing, held)
    one = _file(tmp_path, [CUSTOMER])
    assert _run(capsys, "tune", "support", "--from", one)[1] == (
        f"nothing to apply: {one} holds no guide or category draft; its 1 ontology draft "
        "is chosen with --only N[,M-K]\n"
    )
    assert server.calls == []


def test_results_print_status_revision_and_undo(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    undo = {"op": "namespace.guide_set", "restore_revision": 4, "expected_revision": 5}
    server.results = [
        _result(GUIDE, "applied", revision=5, undo=undo),
        _result(CATEGORY, "refused", code="PRECONDITION_FAILED", detail=MOVED),
        _result(SECOND, "noop", detail="The category holds this description."),
    ]
    file = _file(tmp_path, [GUIDE, CATEGORY, ONTOLOGY, SECOND])
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--apply")
    assert (code, err) == (1, "")
    # Each result under the draft's index in the file: the ontology draft is the third.
    assert out.split("\n") == [
        "namespace.tune_apply for support: 1 applied, 1 noop, 1 refused",
        "  1  namespace.guide     applied  revision 5",
        f"       {UNDO}",
        f"  2  namespace.category  refused  PRECONDITION_FAILED: {MOVED}",
        "  4  namespace.category  noop  The category holds this description.",
        "",
    ]
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--apply", "--json")
    assert (code, err) == (1, "")
    assert json.loads(out) == {"tune_apply": server.answers[-1], "register_ontology": []}
    # A guide written where there was none is undone by clearing it.
    server.results = [_result(GUIDE, "applied", revision=1, undo={**undo, "restore_revision": 0})]
    server.extra[TUNE_APPLY] = {"degraded": ["audit_unwritten"]}
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--only", "1", "--apply")
    assert (code, err) == (0, "degraded: audit_unwritten\n")
    assert out.split("\n") == [
        "namespace.tune_apply for support: 1 applied",
        "  1  namespace.guide  applied  revision 1",
        '       undo: there was no guide; clear it with namespace.guide_set, content "" and '
        "expected_revision 5",
        "",
    ]


def test_an_applied_category_prints_the_removal_that_undoes_it(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command holds the draft's name and the digest the answer carried, with the
    session's options. Fails when the line is left out, names another draft's category,
    or drops the server and profile the run was given."""
    server.results = [
        _result(CATEGORY, "applied", detail=REMOVABLE, undo_category=UNDO_CATEGORY),
        _result(SECOND, "noop", detail="The category holds this description."),
    ]
    file = _file(tmp_path, [GUIDE, CATEGORY, ONTOLOGY, SECOND])
    removal = f"loom call namespace.remove_category namespace=support name=billing if_match_sha256={DIGEST}"
    run = ("tune", "support", "--from", file, "--only", "2,4", "--apply")
    code, out, err = _run(capsys, *run)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "namespace.tune_apply for support: 1 applied, 1 noop",
        f"  2  namespace.category  applied  {REMOVABLE}",
        f"       undo: {removal} --org acme",
        "  4  namespace.category  noop  The category holds this description.",
        "",
    ]
    _signed_in_elsewhere(tmp_path)
    code, out, err = _run(capsys, *run, *ELSEWHERE)
    assert (code, err) == (0, "")
    assert out.split("\n")[2] == f"       undo: {removal} --org acme{REPEATED}"
    # A name a shell would split, or a terminal would act on, is one quoted, escaped word.
    odd = {**CATEGORY, "apply": {**CATEGORY["apply"], "args": {"name": "a b\x1b[2J"}}}
    server.results = [_result(odd, "applied", undo_category=UNDO_CATEGORY)]
    code, out, _ = _run(capsys, "tune", "support", "--from", _file(tmp_path, [odd]), "--apply")
    assert code == 0 and "\x1b" not in out
    assert out.split("\n")[2] == (
        "       undo: loom call namespace.remove_category namespace=support "
        f"'name:=\"a b\\u001b[2J\"' if_match_sha256={DIGEST} --org acme"
    )
    # An answer of a server that names no removal prints none.
    server.results = [_result(CATEGORY, "applied")]
    file = _file(tmp_path, [GUIDE, CATEGORY])
    code, out, _ = _run(capsys, "tune", "support", "--from", file, "--only", "2", "--apply")
    assert code == 0 and out.split("\n") == [
        "namespace.tune_apply for support: 1 applied",
        "  2  namespace.category  applied",
        "",
    ]


def _args(draft: dict[str, Any], write: str = "apply") -> dict[str, Any]:
    """The arguments of a draft's accept (`apply`) or `reject`, as drafted."""
    args: dict[str, Any] = draft[write]["args"]
    return args


def test_ontology_drafts_are_registered_only_when_only_names_them(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = _file(tmp_path, [GUIDE, CATEGORY, ONTOLOGY, CUSTOMER])
    # With no --only, the guide and category drafts alone: one call, no register.
    server.results = [_result(GUIDE, "applied", revision=5), _result(CATEGORY, "applied")]
    code, _, err = _run(capsys, "tune", "support", "--from", file, "--apply")
    assert (code, err) == (0, "") and server.ops() == [TUNE_APPLY]
    server.calls.clear()
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--only", "2,4")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "2  namespace.category  Register the category billing",
        "  name      billing",
        "  current   (none)",
        "  proposed  Invoices and refunds",
        "  undo: available while no memory is filed under it",
        "would send namespace.tune_apply for 1 draft of support",
        "would register customer (accepted)",
        APPLY_HINT,
        "",
    ]
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--only", "2,4", "--json")
    assert (code, err) == (0, f"{APPLY_HINT}\n")
    assert json.loads(out) == {
        "tune_apply": {"proposals": [_named(CATEGORY)]},
        "register_ontology": [_args(CUSTOMER)],
    }
    assert server.calls == []
    server.results = [_result(CATEGORY, "applied")]
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--only", "4,3,2", "--apply")
    assert (code, err) == (0, "")
    # The drafted arguments, code refs in id form included, one register a draft.
    assert server.calls == [
        (TUNE_APPLY, {**SUPPORT, "proposals": [_named(CATEGORY)]}),
        (REGISTER_ONTOLOGY, _args(CUSTOMER)),
        (REGISTER_ONTOLOGY, _args(ONTOLOGY)),
    ]
    assert server.calls[1][1]["code_refs"] == CUSTOMER_REFS
    # The precondition the file holds is sent: the register refuses a name stored since.
    assert [body["if_match_sha256"] for _, body in server.calls[1:]] == ["absent", "absent"]
    assert out.split("\n") == [
        "namespace.tune_apply for support: 1 applied",
        "  2  namespace.category  applied",
        "registered customer (accepted)",
        "registered escalates_to (accepted)",
        "",
    ]
    server.calls.clear()
    code, out, err = _run(
        capsys, "tune", "support", "--from", file, "--only", "4", "--apply", "--json"
    )
    assert (code, err) == (0, "")
    assert json.loads(out) == {"tune_apply": None, "register_ontology": [server.answers[-1]]}
    assert server.ops() == [REGISTER_ONTOLOGY]


def test_reject_sends_each_chosen_drafts_reject(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = _file(tmp_path, [GUIDE, CATEGORY, ONTOLOGY, CUSTOMER])
    reject = ("--from", file, "--only", "4,3", "--reject")
    code, out, err = _run(capsys, "tune", "support", *reject)
    assert (code, err) == (0, "")
    assert out.split("\n") == ["would reject customer", "would reject escalates_to", APPLY_HINT, ""]
    code, out, _ = _run(capsys, "tune", "support", *reject, "--json")
    assert json.loads(out) == {
        "tune_apply": None,
        "register_ontology": [_args(CUSTOMER, "reject"), _args(ONTOLOGY, "reject")],
    }
    assert server.calls == []
    code, out, err = _run(capsys, "tune", "support", *reject, "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == ["rejected customer", "rejected escalates_to", ""]
    # Tombstoned with the drafted description and code refs, so a restore brings them back.
    customer = _args(CUSTOMER, "reject")
    assert server.calls == [
        (REGISTER_ONTOLOGY, customer),
        (REGISTER_ONTOLOGY, _args(ONTOLOGY, "reject")),
    ]
    assert (customer["status"], customer["description"]) == (
        "tombstoned",
        "One row per paying customer.",
    )
    assert customer["code_refs"] == CUSTOMER_REFS
    assert [body["if_match_sha256"] for _, body in server.calls] == ["absent", "absent"]
    _refused(
        capsys,
        "tune",
        "--reject takes the drafts to reject: add --only N[,M-K]",
        "--from",
        file,
        "--reject",
    )
    for at, kind in (("1", "guide"), ("2", "category")):
        why = f"draft {at} is a {kind} draft; --reject applies to ontology drafts"
        _refused(capsys, "tune", why, "--from", file, "--only", f"3,{at}", "--reject", "--apply")
    assert len(server.calls) == 2


def test_a_refused_register_is_said_and_exits_1(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = _file(tmp_path, [ONTOLOGY, CUSTOMER])
    message = "code ref a1b2c3d4e5:db/schema.sql#customers names no symbol in the index"
    server.refusals[REGISTER_ONTOLOGY] = (422, {"code": "VALIDATION_ERROR", "message": message})
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--only", "2,1", "--apply")
    assert (code, err) == (1, "")
    # Each draft is sent: one refusal does not stop the others.
    assert server.ops() == [REGISTER_ONTOLOGY, REGISTER_ONTOLOGY]
    assert out.split("\n") == [
        f"could not register customer: VALIDATION_ERROR: {message}",
        f"could not register escalates_to: VALIDATION_ERROR: {message}",
        "",
    ]
    code, out, _ = _run(
        capsys, "tune", "support", "--from", file, "--only", "2", "--reject", "--apply", "--json"
    )
    assert code == 1
    assert json.loads(out) == {
        "tune_apply": None,
        "register_ontology": [
            {"name": "customer", "error": {"code": "VALIDATION_ERROR", "message": message}}
        ],
    }


def test_a_register_the_server_stored_unchecked_says_so_and_exits_1(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a register that a server a release behind stored without the
    precondition is printed as one that could not be registered: the entry is stored."""
    file = _file(tmp_path, [ONTOLOGY, CUSTOMER])
    server.extra[REGISTER_ONTOLOGY] = {"ignored_args": ["if_match_sha256"]}
    unchecked = "not applied by this server: if_match_sha256; the server stored the call without it"
    code, out, err = _run(capsys, "tune", "support", "--from", file, "--only", "2,1", "--apply")
    assert (code, err) == (1, "")
    assert server.ops() == [REGISTER_ONTOLOGY, REGISTER_ONTOLOGY]
    assert out.split("\n") == [
        f"registered customer (accepted); {unchecked}",
        f"registered escalates_to (accepted); {unchecked}",
        "",
    ]
    reject = ("--from", file, "--only", "2", "--reject", "--apply")
    code, out, err = _run(capsys, "tune", "support", *reject)
    assert (code, out, err) == (1, f"rejected customer; {unchecked}\n", "")
    code, out, _ = _run(capsys, "tune", "support", *reject, "--json")
    assert code == 1
    message = (
        "namespace.register_ontology: this server does not support if_match_sha256; it "
        "stored the write without it"
    )
    assert json.loads(out) == {
        "tune_apply": None,
        "register_ontology": [
            {
                "name": "customer",
                "stored": True,
                "error": {"code": "NOT_APPLIED", "message": message},
            }
        ],
    }


def test_only_takes_lists_and_ranges(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    terms = [_ontology(f"term_{at}", f"Register term_{at}") for at in range(1, 25)]
    file = _file(tmp_path, terms)
    only = ("--only", "3,5,10-12", "--only", "5,2-3")
    code, out, err = _run(capsys, "tune", "support", "--from", file, *only)
    assert (code, err) == (0, "")
    # Each once, in the order given.
    named = [line.split()[2] for line in out.split("\n") if line.startswith("would register")]
    assert named == [f"term_{at}" for at in (3, 5, 10, 11, 12, 2)]
    for value, why in (
        ("x", "--only x: name drafts by index or range, as 3,5,10-24"),
        ("3,", "--only 3,: name drafts by index or range, as 3,5,10-24"),
        ("-2", "--only -2: name drafts by index or range, as 3,5,10-24"),
        ("5-3", "--only 5-3: the range 5-3 ends before it starts"),
        ("0", f"{file} holds no draft 0: it has 24"),
        ("20-25", f"{file} holds no draft 25: it has 24"),
    ):
        _refused(capsys, "tune", why, "--from", file, "--only", value)
    assert server.calls == []


def test_the_listing_prints_what_a_code_draft_names_and_when_agents_are_told(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.drafts = [CUSTOMER, ORDER]
    server.skipped = ["code: acme/api is not indexed yet; it drafts after its first index"]
    code, out, err = _run(capsys, "tune", "support", "sources=code")
    assert (code, err) == (0, "")
    assert server.calls == [(TUNE, {**SUPPORT, "sources": ["code"]})]
    add_alias = (
        "loom ontology set order --kind entity_type --add-alias '<two words>' "
        "--namespace support --org acme"
    )
    assert out.split("\n") == [
        f"2 drafts for support, read {READ_AT}:",
        "  1  namespace.ontology  Register entity type customer from code"
        "  [ontology draft: choose it with --only 1]",
        "     code: table acme/shop:db/schema.sql#customers, "
        "class acme/shop:models/customer.py#Customer",
        "     description: One row per paying customer.",
        "     accepting tells agents this description when the term comes up",
        "  2  namespace.ontology  Register entity type order from code"
        "  [ontology draft: choose it with --only 2]",
        "     code: table acme/shop:db/schema.sql#orders",
        "     description: (none drafted)",
        "     order is a common word: accepting tells agents its name and code refs when a "
        "prompt writes it as code (`order`, Order mid-sentence, order.id) or the agent opens "
        "one of its files. To match it in plain prose, add an alias of two or more words "
        f"after accepting (`{add_alias}`).",
        "skipped: code: acme/api is not indexed yet; it drafts after its first index",
        "",
    ]


def test_take_up_records_the_visit(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(capsys, "take-up", "support")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"Took up support (visit recorded {SEEN_AT}).",
        "`loom namespace list --org acme` shows whether it is in your sessions: a memory "
        "namespace you hold no grant on, or a namespace a token inherits, is not.",
        "",
    ]
    assert server.calls == [(MARK_SEEN, SUPPORT)]
    code, out, err = _run(capsys, "take-up", "support", "--json")
    assert (code, err) == (0, "") and json.loads(out) == server.answers[-1]


def test_join_asks_for_viewer_unless_role_names_another(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "join", "support")
    assert (code, out, err) == (0, "Joined support as viewer.\n", "")
    code, out, err = _run(capsys, "join", "support", "--role", "admin", "--json")
    assert (code, err) == (0, "") and json.loads(out) == server.answers[-1]
    assert server.calls == [
        (JOIN, {**SUPPORT, "role": "viewer"}),
        (JOIN, {**SUPPORT, "role": "admin"}),
    ]


def test_a_join_that_waits_is_printed_as_a_request_not_a_role(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a request that waits for an admin reads as a role the caller holds."""
    waiting = {"status": "pending", "requested_role": "writer"}
    server.joined = {**waiting, "joined": False, "pending_admins": ["alice@example.com"]}
    code, out, err = _run(capsys, "join", "support", "--role", "writer")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "No access to support yet.",
        "Your request for writer waits for an admin's approval: alice@example.com.",
        "",
    ]
    # A member keeps its role while its request for more waits, on the org's admins here:
    # filed by this call (`joined` true) or by an earlier one (`joined` false).
    held = [
        "You hold viewer on support.",
        "Your request for writer waits for an admin's approval: the org's admins.",
        "",
    ]
    for joined in (True, False):
        server.joined = {**waiting, "joined": joined, "role": "viewer", "pending_admins": []}
        code, out, _ = _run(capsys, "join", "support", "--role", "writer")
        assert (code, out.split("\n")) == (0, held), joined
    # Nothing changed for a role already held.
    server.joined = {"joined": False, "status": "active"}
    code, out, _ = _run(capsys, "join", "support")
    assert (code, out) == (0, "You already hold viewer on support.\n")
    # An open namespace grants viewer at once while an earlier request for writer waits:
    # granted by this call (`joined` true) or held before it (`joined` false).
    asked = {
        "status": "active",
        "requested_role": "writer",
        "pending_admins": ["alice@example.com"],
    }
    still = "Your request for writer waits for an admin's approval: alice@example.com."
    for joined, role in (
        (True, "Joined support as viewer."),
        (False, "You already hold viewer on support."),
    ):
        server.joined = {**asked, "joined": joined}
        code, out, _ = _run(capsys, "join", "support")
        assert (code, out.split("\n")) == (0, [role, still, ""]), joined


def test_a_refused_join_exits_1(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    refusal = {"code": "AUTH_INSUFFICIENT", "message": "support takes no join"}
    server.refusals = {JOIN: (403, refusal)}
    code, out, err = _run(capsys, "join", "support")
    assert (code, out) == (1, "")
    assert err == "loom namespace: [AUTH_INSUFFICIENT] support takes no join\n"


# Two requests as `grants.pending_for_me` serves them, newest first: a member's request
# for more, and a first join on a namespace with no admin, whose row carries the role
# asked for as its current role.
WAITING_SINCE = "2027-01-15T10:00:00"
REQUESTS = [
    {
        "namespace": "support",
        "subject": "bob@example.com",
        "current_role": "viewer",
        "requested_role": "writer",
        "pending_since": WAITING_SINCE,
    },
    {
        "namespace": "agt-team2",
        "subject": "sa:coder2",
        "current_role": "viewer",
        "requested_role": "viewer",
        "pending_since": "2027-01-12T12:00:00",
        "has_admin": False,
    },
]


def test_requests_lists_what_waits_for_you_and_how_to_decide_one(
    server: _Server, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `requests` prints a first join as a role held, leaves out a namespace with
    no admin, names no command that decides the first request, or prints with `--json`
    anything but the answer."""
    now = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(now).time)
    server.pending = REQUESTS
    code = cli.main(["namespace", "requests", "--org", "acme"])
    printed = capsys.readouterr()
    assert (code, printed.err) == (0, "")
    assert printed.out.split("\n") == [
        "NAMESPACE  SUBJECT          ASKS FOR  HOLDS   WAITING",
        "support    bob@example.com  writer    viewer  2h",
        "agt-team2  sa:coder2        viewer    none    3d",
        "agt-team2 has no admin: its requests wait on the org's admins.",
        "Approve one: loom namespace approve support bob@example.com --org acme",
        "Deny one: loom namespace deny support bob@example.com --org acme",
        "",
    ]
    assert server.calls == [(PENDING, {"org": "acme", "limit": 500})]
    code = cli.main(["namespace", "requests", "--org", "acme", "--json"])
    assert code == 0 and json.loads(capsys.readouterr().out) == server.answers[-1]
    server.pending = []
    code = cli.main(["namespace", "requests", "--org", "acme"])
    assert (code, capsys.readouterr().out) == (0, "No join request waits for you in acme.\n")


def test_the_commands_requests_prints_decide_the_first_request(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a printed command does not parse to the namespace and the subject of the
    first request, in the run's org."""
    server.pending = REQUESTS
    cli.main(["namespace", "requests", "--org", "acme"])
    lines = capsys.readouterr().out.split("\n")
    for verb in ("approve", "deny"):
        printed = next(line for line in lines if line.startswith(f"{verb.capitalize()} one: "))
        parsed = cli_commands.parsed(printed.partition(": ")[2])
        assert (parsed.action, parsed.namespace, parsed.subject) == (
            verb,
            "support",
            "bob@example.com",
        )
        assert parsed.org == "acme"


def test_approve_and_deny_send_the_decision_on_the_named_request(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `approve` or `deny` sends another decision, subject or role than the one
    named, or says another outcome than the answer's."""
    code, out, err = _run(capsys, "approve", "support", "bob@example.com")
    assert (code, out, err) == (0, "Approved: bob@example.com holds writer on support.\n", "")
    code, out, _ = _run(capsys, "approve", "support", "bob@example.com", "--role", "viewer")
    assert (code, out) == (0, "Approved: bob@example.com holds viewer on support.\n")
    code, out, _ = _run(capsys, "deny", "support", "bob@example.com")
    assert (code, out) == (0, "Denied bob@example.com's request for writer on support.\n")
    code, out, _ = _run(capsys, "deny", "support", "bob@example.com", "--json")
    assert code == 0 and json.loads(out) == server.answers[-1]
    asked = {**SUPPORT, "subject": "bob@example.com"}
    assert server.calls == [
        (DECIDE, {**asked, "decision": "approve"}),
        (DECIDE, {**asked, "decision": "approve", "role": "viewer"}),
        (DECIDE, {**asked, "decision": "reject"}),
        (DECIDE, {**asked, "decision": "reject"}),
    ]
    with pytest.raises(SystemExit):
        cli.build_parser("loom").parse_args(["namespace", "deny", "support", "bob", "--role", "x"])


def test_a_decision_with_no_request_waiting_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a decision on a subject with no request waiting exits 0 or names no way to
    list the requests that wait."""
    server.decided = None
    code, out, err = _run(capsys, "approve", "support", "bob@example.com")
    assert (code, out) == (1, "")
    assert err == (
        "loom namespace approve: no request of bob@example.com waits on support; nothing "
        "changed (`loom namespace requests --org acme` lists the requests)\n"
    )
    code, out, _ = _run(capsys, "deny", "support", "bob@example.com", "--json")
    assert code == 1 and json.loads(out)["role"] is None


def test_the_commands_the_output_prints_parse(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command the output tells the person to run is not one the parser
    takes, or reads another org, server or profile than the command that printed it: the
    take-up line of `list` and the `--from` line of `tune --out`."""
    server.rows = [_row("billing", False)]
    _signed_in_elsewhere(tmp_path)
    _, listed, _ = _list(capsys, *ELSEWHERE)
    take_up = next(line for line in listed if line.startswith("Take one up: "))
    kept = str(tmp_path / "my drafts.json")
    _, out, _ = _run(capsys, "tune", "support", "--out", kept, *ELSEWHERE)
    written = next(line for line in out.split("\n") if line.startswith("written to "))
    # `--only` takes a number where the line prints the placeholder.
    read = written.split("`")[1].replace("INDEX", "1")
    parser = cli.build_parser("loom")
    for command, action in ((take_up.removeprefix("Take one up: "), "take-up"), (read, "tune")):
        program, *words = shlex.split(command)
        parsed = parser.parse_args(words)
        assert (program, parsed.cmd, parsed.action) == ("loom", "namespace", action)
        assert parsed.org == "acme"
        assert ("--server", parsed.server, "--profile", parsed.profile) == ELSEWHERE
    assert (parsed.namespace, parsed.drafts, parsed.only) == ("support", kept, ["1"])
    # Run with no session option, the commands name none: each reads the org, the server
    # and the profile as this one did.
    assert cli.main(["namespace", "list"]) == 0
    assert TAKE_UP + "billing" in capsys.readouterr().out.split("\n")
    assert cli.main(["namespace", "tune", "support", "--out", kept]) == 0
    assert f"`loom namespace tune support --from {shlex.quote(kept)} --only INDEX`" in (
        capsys.readouterr().out
    )


def test_the_commands_set_and_take_up_name_carry_the_options_of_the_run(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command `set` or `take-up` names for the person to run next leaves
    out an option of the run that it reads: copied, the op's help is read from the
    default server, the `tag_registry` call writes to the token's first namespace in the
    default org, and the listing lists the default org. Fails too when the op's help,
    which reads no org, carries `--org`, or when a run given no option prints one."""
    # Both refusals of `set` come before any request, so the profile needs no session.
    given = ("--server", "https://loom.example", "--profile", "work")
    code, out, err = _run(capsys, "set", "support", *given)
    fields = err.split("`")[1]
    assert (code, out) == (2, "")
    assert fields == (
        "loom call namespace.register --help --server https://loom.example --profile work"
    )
    assert cli_commands.session_of(fields) == (None, "https://loom.example", "work")
    code, out, err = _run(capsys, "set", "support", "tag_registry:=[]", *given)
    call = cli_commands.parsed(err.strip().partition("send it with ")[2])
    assert (code, out) == (2, "")
    assert (call.target, call.namespace) == ("namespace.register", "support")
    assert (call.org, call.server, call.profile) == ("acme", "https://loom.example", "work")
    assert server.calls == []
    _signed_in_elsewhere(tmp_path)
    code, out, _ = _run(capsys, "take-up", "support", *ELSEWHERE)
    listing = out.split("\n")[1].split("`")[1]
    assert code == 0 and listing == f"loom namespace list --org acme{REPEATED}"
    listed = cli_commands.parsed(listing)
    assert (listed.cmd, listed.action, listed.org) == ("namespace", "list", "acme")
    assert ("--server", listed.server, "--profile", listed.profile) == ELSEWHERE
    # A run given no session option names none, and the call names the run's namespace.
    assert cli.main(["namespace", "set", "support"]) == 2
    assert "; `loom call namespace.register --help` lists them\n" in capsys.readouterr().err
    assert cli.main(["namespace", "set", "support", "tag_registry:=[]"]) == 2
    assert capsys.readouterr().err.endswith(
        "send it with loom call namespace.register --namespace support\n"
    )
    assert cli.main(["namespace", "take-up", "support"]) == 0
    assert capsys.readouterr().out.split("\n")[1].startswith("`loom namespace list` shows ")


def test_the_help_names_the_settings_and_the_two_forms_of_tune(
    capsys: pytest.CaptureFixture[str],
) -> None:
    helps = {}
    for action in ("set", "tune"):
        with pytest.raises(SystemExit) as shown:
            cli.main(["namespace", action, "--help"])
        assert shown.value.code == 0
        helps[action] = " ".join(capsys.readouterr().out.split())
    for said in ("proposal_policy", "coverage_sweep", "user_corrections", "tag_registry"):
        assert said in helps["set"], said
    assert "loom curator mode --help" in helps["set"]
    for name in cli_namespace.NULL_INHERITS:
        assert name in helps["set"], name
    for said in ("--from", "--only", "--out", "namespace.tune_apply"):
        assert said in helps["tune"], said


ANA = '["Ana Ruiz <ana@example.com>"]'
PREVIEW_SHA = "a" * 64
PREVIEW = {
    "meeting_maps": 3,
    "held": 1,
    "mirrored": True,
    "added": 1,
    "removed": 0,
    "preview_sha256": PREVIEW_SHA,
}


def _previewing(server: _Server) -> None:
    server.registered = {"registered": False, "updated_at": READ_AT, "attribution_preview": PREVIEW}


def test_an_opt_out_change_sends_its_dry_run_and_prints_the_line_that_applies_it(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --apply the command sends the previewed field alone, as a dry run, prints
    the counts, and a run of its apply line confirms the change with the other settings
    given."""
    _previewing(server)
    code, out, err = _run(
        capsys, "set", "support", f"attribution_opt_out_add:={ANA}", "retention_days=30"
    )
    assert (code, err) == (0, "")
    lines = out.split("\n")
    assert lines[:4] == [
        "dry run of namespace.register for support:",
        "3 stored meeting maps name these people; nothing was written.",
        "1 held by a legal hold is rewritten when it is released.",
        "Maps in mirrored copies are rewritten too, not counted.",
    ]
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    added = {"attribution_opt_out_add": ["Ana Ruiz <ana@example.com>"]}
    assert server.calls == [
        (GET, SUPPORT),
        (REGISTER, {**SUPPORT, **owner, **added, "dry_run": True}),
    ]
    apply = lines[4].removeprefix("apply: ")
    assert lines[4].startswith("apply: loom namespace set support --org acme ") and lines[5:] == [
        ""
    ]
    assert f"preview_sha256={PREVIEW_SHA}" in apply and apply.endswith(" --apply")

    server.registered["attribution_preview"] = {**PREVIEW, "preview_sha256": ""}
    assert cli.main(shlex.split(apply)[1:]) == 0
    out = capsys.readouterr().out.split("\n")
    assert out[0] == "sent namespace.register for support:"
    assert out[-2] == "3 stored meeting maps are rewritten."
    # No `dry_run`: a server a release behind would name it as not applied.
    sent = {**SUPPORT, **owner, "retention_days": 30, **added, "preview_sha256": PREVIEW_SHA}
    assert server.calls[-1] == (REGISTER, sent)


def test_the_apply_line_sends_a_text_that_starts_with_at_as_given(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the apply line prints a text that starts with `@` as `name=@...`, which
    `loom call` reads as the name of a file to send: run as printed, it would confirm
    another value than the one given."""
    _previewing(server)
    given = ("attribution_opt_out_remove=ana@example.com", 'description:="@support notes"')
    code, out, err = _run(capsys, "set", "support", *given)
    assert (code, err) == (0, "")
    [apply] = [
        line.removeprefix("apply: ") for line in out.split("\n") if line.startswith("apply: ")
    ]
    assert "'description:=\"@support notes\"'" in apply

    server.registered["attribution_preview"] = {**PREVIEW, "preview_sha256": ""}
    assert cli.main(shlex.split(apply)[1:]) == 0
    capsys.readouterr()
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    removed = {"attribution_opt_out_remove": ["ana@example.com"]}
    sent = {**SUPPORT, **owner, "description": "@support notes", **removed}
    assert server.calls[-1] == (REGISTER, {**sent, "preview_sha256": PREVIEW_SHA})


def test_an_opt_out_dry_run_with_json_prints_the_answer_and_the_apply_line_apart(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _previewing(server)
    code, out, err = _run(
        capsys, "set", "support", "attribution_opt_out_remove=ana@example.com", "--json"
    )
    assert code == 0 and json.loads(out) == server.answers[-1]
    assert err.startswith("apply: loom namespace set support --org acme ") and err.endswith(
        " --apply\n"
    )


def test_an_opt_out_change_is_not_sent_without_its_preview(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _refused(
        capsys, "set", cli_namespace._NEEDS_PREVIEW, f"attribution_opt_out_add:={ANA}", "--apply"
    )
    _refused(capsys, "set", cli_namespace._CONFIRMS_NOTHING, f"preview_sha256={PREVIEW_SHA}")
    assert server.calls == []


def test_an_empty_opt_out_list_is_refused(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty list changes nothing, and a current server answers it no preview: the
    command refuses it before any call, as it refuses a null."""
    for name in cli_namespace.OPT_OUT_FIELDS:
        why = f"{name}:=[] changes nothing: name at least one person"
        _refused(capsys, "set", why, f"{name}:=[]")
        _refused(capsys, "set", why, f"{name}:=[]", f"preview_sha256={PREVIEW_SHA}", "--apply")
    assert server.calls == []


def test_a_namespace_that_changed_since_the_dry_run_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    said = "The namespace changed since the dry run; run it again and confirm the new counts."
    server.refusals[REGISTER] = (
        409,
        {"code": "PRECONDITION_FAILED", "reason": "preview_changed", "message": said},
    )
    tokens = (f"attribution_opt_out_add:={ANA}", f"preview_sha256={PREVIEW_SHA}", "--apply")
    code, out, err = _run(capsys, "set", "support", *tokens)
    assert (code, out) == (1, "") and said in err


def test_a_server_that_ignores_the_opt_out_fields_changed_nothing_and_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that does not know the opt-out fields names them and `dry_run` in
    `ignored_args` and answers no `attribution_preview`: the SDK raises its not-applied
    error, and the command prints its line and no counts."""
    server.without[REGISTER] = ("attribution_preview",)
    server.extra[REGISTER] = {"ignored_args": ["attribution_opt_out_add", "dry_run"]}
    code, out, err = _run(capsys, "set", "support", f"attribution_opt_out_add:={ANA}")
    assert (code, out) == (1, "")
    assert err == (
        "loom namespace: not applied by this server: attribution_opt_out_add, dry_run; the "
        "server stored the call without them\n"
    )


def test_the_commands_an_mcp_refusal_names_for_the_opt_out_parse() -> None:
    """The commands the MCP refusal of an opt-out list names run as written: the CLI
    reads their tokens as the op's fields."""
    from server.transport import mcp_op

    commands = re.findall(r"`(loom [^`]+)`", mcp_op._ATTRIBUTION_OPT_OUT)
    filled = {"<ns>": "support", "<org>": "acme", "<collection>": "col-plans"}
    for hole, value in filled.items():
        commands = [command.replace(hole, value) for command in commands]
    set_line, call_line = commands
    named = cli_commands.parsed(set_line)
    assert (named.action, named.namespace, named.org) == ("set", "support", "acme")
    assert named.token_fields == {"attribution_opt_out_add": ["Name <email>"]}
    called = cli_commands.parsed(call_line)
    assert called.target == "collection.settings_set"
    assert CollectionSettingsSetInput.model_validate(called.body).dry_run
    assert called.body == {
        "org": "acme",
        "namespace": "col-plans",
        "attribution_opt_out_add": ["Name <email>"],
        "dry_run": True,
    }


def test_the_commands_an_mcp_refusal_names_for_the_label_settings_parse() -> None:
    """The commands the MCP refusal of a label setting names run as written."""
    from server.transport import mcp_op

    instead = mcp_op._PERSON_FIELD_INSTEAD["label_person_writes"]
    assert instead == mcp_op._PERSON_FIELD_INSTEAD["default_label"]
    assert "Namespace settings → Governance" in instead
    filled = {"<ns>": "support", "<org>": "acme", "<collection>": "col-plans", "<namespace>": "hr"}
    commands = re.findall(r"`(loom [^`]+)`", instead)
    for hole, value in filled.items():
        commands = [command.replace(hole, value) for command in commands]
    set_line, call_line = commands
    named = cli_commands.parsed(set_line)
    assert (named.action, named.namespace, named.org) == ("set", "support", "acme")
    assert named.token_fields == {"default_label": ["hr"]} and named.dry_run
    called = cli_commands.parsed(call_line)
    assert called.target == "collection.settings_set"
    assert called.body == {
        "org": "acme",
        "namespace": "col-plans",
        "default_label": ["hr"],
        "dry_run": True,
    }


LABEL_PREVIEW = {
    "grant_holders": 30,
    "persons_judged": 30,
    "persons_losing": 12,
    "groups_losing": 2,
    "rows_withheld": 340,
    "admins_losing": ["ada@example.com", "bo@example.com"],
    "admins_losing_total": 3,
    "caller_keeps": True,
    "working_for_rows": None,
    "working_for_rows_not_by_named_bots": None,
    "working_for_delegators_without_grant": None,
    "working_for_delegators_capped": False,
    "preview_sha256": PREVIEW_SHA,
}


def test_a_default_label_change_sends_its_dry_run_and_prints_who_loses_reach(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --apply the command sends the default label alone as a dry run with the
    stored owner and tags, prints who loses reach and the line that applies it, which
    confirms it with the dry run's hash."""
    server.registered = {"registered": False, "updated_at": READ_AT, "label_preview": LABEL_PREVIEW}
    code, out, err = _run(capsys, "set", "support", "default_label=hr")
    assert (code, err) == (0, "")
    lines = out.split("\n")
    assert lines[:6] == [
        "dry run of namespace.register for support:",
        "12 people and 2 groups lose reach",
        "340 rows are withheld",
        "Admins who lose its administration: ada@example.com, bo@example.com (and 1 more)",
        "You keep reach.",
        lines[5],
    ]
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    assert server.calls == [
        (GET, SUPPORT),
        (REGISTER, {**SUPPORT, **owner, "default_label": ["hr"], "dry_run": True}),
    ]
    apply = lines[5].removeprefix("apply: ")
    assert f"preview_sha256={PREVIEW_SHA}" in apply and apply.endswith(" --apply")

    server.registered["label_preview"] = {**LABEL_PREVIEW, "preview_sha256": ""}
    assert cli.main(shlex.split(apply)[1:]) == 0
    sent = {**SUPPORT, **owner, "default_label": ["hr"], "preview_sha256": PREVIEW_SHA}
    assert server.calls[-1] == (REGISTER, sent)


def test_emptying_the_label_of_a_working_namespace_clears_its_bots_too(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bots need a label, so the server refuses an empty label beside stored bots: the
    dry run and the confirm send the bots cleared with it, and the apply line names them."""
    server.row["label_settings"] = {
        **cli_namespace.LABEL_DEFAULTS,
        "default_label": ["hr"],
        "working_for": ["triage"],
    }
    server.registered = {"registered": False, "updated_at": READ_AT, "label_preview": LABEL_PREVIEW}
    code, out, err = _run(capsys, "set", "support", "default_label:=[]")
    assert (code, err) == (0, "")
    owner = {"owner_email": "alice@example.com", "tags": ["team"]}
    cleared = {"default_label": [], "working_for": []}
    assert server.calls[-1] == (REGISTER, {**SUPPORT, **owner, **cleared, "dry_run": True})
    apply = out.split("\n")[-2].removeprefix("apply: ")
    assert shlex.split(apply)[6:] == [
        "default_label:=[]",
        "working_for:=[]",
        f"preview_sha256={PREVIEW_SHA}",
        "--apply",
    ]

    server.registered["label_preview"] = {**LABEL_PREVIEW, "preview_sha256": ""}
    assert cli.main(shlex.split(apply)[1:]) == 0
    sent = {**SUPPORT, **owner, **cleared, "preview_sha256": PREVIEW_SHA}
    assert server.calls[-1] == (REGISTER, sent)


def test_a_dry_run_that_judged_only_some_grant_holders_says_more_may_lose_reach() -> None:
    lines = cli_namespace._label_lines(
        {
            **LABEL_PREVIEW,
            "grant_holders": 3000,
            "persons_judged": 200,
            "persons_losing": 0,
            "groups_losing": 0,
        }
    )
    assert lines[:2] == [
        "Nobody checked loses reach",
        "Checked 200 of 3000 people one by one, admins first: more may lose reach.",
    ]


def test_a_working_for_dry_run_prints_what_the_bots_read(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A working_for change's counts follow the label lines, a capped delegator count
    marked with a plus."""
    counts = {
        "working_for_rows": 1200,
        "working_for_rows_not_by_named_bots": 800,
        "working_for_delegators_without_grant": 5000,
        "working_for_delegators_capped": True,
    }
    server.registered = {
        "registered": False,
        "updated_at": READ_AT,
        "label_preview": {**LABEL_PREVIEW, **counts},
    }
    code, out, err = _run(capsys, "set", "support", "working_for=triage")
    assert (code, err) == (0, "")
    assert out.split("\n")[4:8] == [
        "Rows in this namespace: 1200",
        "Rows not written by these bots: 800",
        "Delegators of these bots with no grant here: 5000+",
        "You keep reach.",
    ]


def test_a_default_label_change_is_not_sent_without_its_preview(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    for token in ("default_label=hr", "working_for=triage"):
        _refused(capsys, "set", cli_namespace._NEEDS_PREVIEW, token, "--apply")
    assert server.calls == []


def test_a_held_default_label_is_not_sent(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """`label_settings` is read back under the names `set` takes, so a label the row
    already holds is said and sent nowhere; the other settings given go as any `set`."""
    server.row["label_settings"] = {**cli_namespace.LABEL_DEFAULTS, "default_label": ["hr"]}
    code, out, err = _run(capsys, "set", "support", "default_label=hr")
    assert (code, err) == (0, "") and out == "already held, not sent: default_label\n"
    assert server.calls == [(GET, SUPPORT)]

    code, out, _ = _run(capsys, "set", "support", "default_label=hr", "retention_days=30")
    assert code == 0 and out.startswith("already held, not sent: default_label\n")
    assert REGISTER not in server.ops()


def test_a_held_default_label_under_json_leaves_standard_output_to_the_answer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under --json the held line goes to standard error: standard output holds nothing
    when nothing is sent, and the JSON alone when the other settings are."""
    server.row["label_settings"] = {**cli_namespace.LABEL_DEFAULTS, "default_label": ["hr"]}
    code, out, err = _run(capsys, "set", "support", "default_label=hr", "--json")
    assert (code, out, err) == (0, "", "already held, not sent: default_label\n")

    code, out, err = _run(
        capsys, "set", "support", "default_label=hr", "retention_days=30", "--json"
    )
    assert code == 0 and err.startswith("already held, not sent: default_label\n")
    assert json.loads(out)["retention_days"] == 30


def test_a_json_dry_run_that_sends_some_label_settings_says_the_held_ones_apart(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run that sends the bots and finds the label held prints the answer alone on
    standard output, and the held line before the apply line on standard error."""
    server.row["label_settings"] = {**cli_namespace.LABEL_DEFAULTS, "default_label": ["hr"]}
    server.registered = {"registered": False, "updated_at": READ_AT, "label_preview": LABEL_PREVIEW}
    code, out, err = _run(capsys, "set", "support", "default_label=hr", "working_for=x", "--json")
    assert code == 0 and json.loads(out)["label_preview"] == LABEL_PREVIEW
    held, apply, end = err.split("\n")
    assert (held, end) == ("already held, not sent: default_label", "")
    assert apply.startswith("apply: ") and apply.endswith(" --apply")
    assert server.calls[-1][1]["working_for"] == ["x"]
    assert "default_label" not in server.calls[-1][1]


@pytest.mark.parametrize(
    "tokens",
    [
        ("default_label=hr",),
        ("default_label=hr", f"preview_sha256={PREVIEW_SHA}", "--apply"),
        ("label_person_writes=false", "--apply"),
    ],
)
def test_label_settings_the_server_could_not_read_are_not_compared_or_sent(
    server: _Server, capsys: pytest.CaptureFixture[str], tokens: tuple[str, ...]
) -> None:
    """`label_settings` is null both while every setting holds its default and when the
    server could not read them, which `degraded` names: a value given then cannot be told
    held or changed, so the command sends nothing and exits 1. Other settings still go."""
    server.extra[GET] = {"degraded": [f"{cli_namespace.LABELS_UNREAD} (BackendUnavailableError)"]}
    code, out, err = _run(capsys, "set", "support", *tokens)
    assert (code, out) == (1, "")
    assert err == (
        "loom namespace: Loom couldn't read the namespace's label settings, so the ones given "
        "cannot be compared with them; nothing was sent. Try again in a minute.\n"
    )
    assert server.ops() == [GET]

    code, _, err = _run(capsys, "set", "support", "retention_days=30", "--apply")
    assert (code, err) == (0, "") and server.calls[-1][1]["retention_days"] == 30


def test_a_default_label_naming_a_namespace_the_caller_cannot_read_is_not_changed(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The caller is shown only the label's namespaces it reads, so neither the label it
    gives nor the one it is shown says what the server holds: the command reads the label
    as neither held nor changed, sends nothing and exits 2. A change of the other label
    settings is sent."""
    server.row["label_settings"] = {
        **cli_namespace.LABEL_DEFAULTS,
        "default_label": ["hr"],
        "default_label_hidden": 1,
    }
    why = (
        "the default label also names 1 namespace you cannot read, so only an org admin "
        "who reads them changes it; nothing was sent"
    )
    for tokens in (
        ("default_label=hr",),
        ("""default_label:=["hr","ops"]""",),
        ("default_label=hr", f"preview_sha256={PREVIEW_SHA}", "--apply"),
    ):
        _refused(capsys, "set", why, *tokens)
    assert REGISTER not in server.ops()

    code, _, err = _run(capsys, "set", "support", "declassify_review=true", "--apply")
    assert (code, err) == (0, "")
    assert server.calls[-1][1]["declassify_review"] is True


def test_a_held_default_label_given_in_another_order_is_not_sent(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server stores a label de-duplicated and sorted, so a list given in another order
    or with a repeat is the one it holds."""
    server.row["label_settings"] = {**cli_namespace.LABEL_DEFAULTS, "default_label": ["hr", "ops"]}
    code, out, err = _run(capsys, "set", "support", """default_label:=["ops","hr","ops"]""")
    assert (code, err) == (0, "") and out == "already held, not sent: default_label\n"
    assert server.calls == [(GET, SUPPORT)]


def test_a_dry_run_answered_without_a_preview_says_the_label_is_held(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that holds the label sent (set since the row was read) answers no preview:
    the command says so and exits 0."""
    server.registered = {"registered": False, "updated_at": READ_AT}
    code, out, err = _run(capsys, "set", "support", "default_label=hr")
    assert (code, err) == (0, "") and out == "already held, not sent: default_label\n"
    assert server.ops() == [GET, REGISTER]


def test_a_list_written_as_text_is_one_name(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """`default_label='["hr"]'` is a text token: one name, which the server refuses as a
    namespace no one reads; the JSON form takes `:=`."""
    server.registered = {"registered": False, "updated_at": READ_AT, "label_preview": LABEL_PREVIEW}
    _run(capsys, "set", "support", 'default_label=["hr"]')
    assert server.calls[-1][1]["default_label"] == ['["hr"]']


def test_the_set_help_names_the_two_steps_of_an_opt_out_change(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["namespace", "set", "--help"])
    shown = " ".join(capsys.readouterr().out.split())
    for said in (
        "attribution_opt_out_add",
        "attribution_opt_out_remove",
        "preview_sha256",
        "default_label",
        "working_for",
        "label_person_writes",
        "declassify_review",
        "declassify_role",
    ):
        assert said in shown, said
