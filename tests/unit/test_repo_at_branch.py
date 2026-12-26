"""A code call, and a vector search status or set, names a branch as `<repository or
namespace>@<branch>`.

HTTP and MCP resolve the form alike, before the gate: the gate then authorizes the
namespace the name resolves to, as it authorizes any other. A branch the repository
does not index, or the caller cannot read, answers UNKNOWN_BRANCH and names the branches
the caller can read. `repo_members` lists a repository's entries for the docs namespace
and the release set, each answering as the derivation it replaced; the history reads keep
the entries on their own clone.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
import server.transport.mcp_call as mcp_call
import server.transport.mcp_outcome as mcp_outcome
from server.auth.jwt import AuthInfo, TokenError
from server.code.domain.index import repos
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.transport import gates
from server.transport import namespace_resolve as nr
from tests.unit.code_fixtures import repo_config

ORG = "acme"
# The read check both transports make, which the probe replaces.
GATE_MAY_READ = gates.may_read


def _entry(ns: str, repo: str, branch: str, **kw: Any) -> repos.RepoConfig:
    return repo_config(org=kw.pop("org", ORG), namespace=ns, repo=repo, git_branch=branch, **kw)


ENTRIES = [
    _entry("code-kj-26-7", "Acme/kj", "26.7", git_dir="/m/kj"),
    _entry("code-kj-26-10", "Acme/kj", "26.10", git_dir="/m/kj"),
    _entry("code-kj", "Acme/kj", "master", git_dir="/m/kj"),
    _entry("code-other", "Acme/other", "main", git_dir="/m/other"),
    _entry("code-kj", "Acme/kj", "master", org="elsewhere", git_dir="/e/kj"),
]


@pytest.fixture(autouse=True)
def _registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repos, "configured_repos", lambda: list(ENTRIES))
    monkeypatch.setattr("server.tracker.domain.namespaces.configured_namespaces", lambda: [])


def _readable(unreadable: set[str] = frozenset(), unchecked: set[str] = frozenset()):  # type: ignore[assignment]
    """The read check: refused on `unreadable`, and on `unchecked` refused because a read
    it needed failed."""

    async def may_read(ns: str) -> tuple[bool, bool]:
        if ns in unchecked:
            return False, True
        return ns not in unreadable, False

    return may_read


async def _never_hidden(ns: str) -> tuple[bool, bool]:
    """`kept_from` for a caller kept from no repository."""
    return False, False


def _resolve(name: str, unreadable: set[str] = frozenset()) -> str | None:  # type: ignore[assignment]
    return _resolved(name, unreadable)[0]


def _resolved(name: str, unreadable: set[str] = frozenset()) -> tuple[str | None, Any]:  # type: ignore[assignment]
    """(the namespace, the note the resolution left): both read in the task that set it."""

    async def run() -> tuple[str | None, Any]:
        nr.RESOLVED.set(None)
        got = await nr.resolve_branch(ORG, name, _readable(unreadable), _never_hidden)
        return got, nr.RESOLVED.get()

    return asyncio.run(run())


def _unknown_branch(name: str, unreadable: set[str] = frozenset()) -> Any:  # type: ignore[assignment]
    from server.core.errors import UnknownBranchError

    with pytest.raises(UnknownBranchError) as e:
        _resolve(name, unreadable)
    return e.value


# ------------------------------------------------------------------ the resolver


@pytest.mark.parametrize(
    ("name", "want"),
    [
        ("Acme/kj@26.7", "code-kj-26-7"),  # the repository
        ("acme/kj@26.10", "code-kj-26-10"),
        ("kj@master", "code-kj"),  # its name
        ("code-kj@26.7", "code-kj-26-7"),  # a namespace of it, any branch's
        ("code-kj-26-10@master", "code-kj"),
        (" kj @ 26.7 ", "code-kj-26-7"),
    ],
)
def test_a_repository_or_namespace_with_a_branch_names_that_branchs_namespace(
    name: str, want: str
) -> None:
    assert _resolved(name) == (want, {"from": name, "to": want})


@pytest.mark.parametrize(
    "name", ["kj", "code-kj", "@me", "@26.7", "kj@", "kj@ ", "nosuch@master", "memory-ns@x"]
)
def test_a_name_that_is_no_branch_of_a_repository_is_left_for_the_gate(name: str) -> None:
    assert _resolve(name) is None


def test_a_configured_namespace_that_holds_an_at_sign_is_the_name_it_spells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    odd = _entry("code-kj@26.7", "Acme/odd", "main", git_dir="/m/odd")
    monkeypatch.setattr(repos, "configured_repos", lambda: [*ENTRIES, odd])
    assert _resolve("code-kj@26.7") is None
    assert _resolve("kj@26.7") == "code-kj-26-7"


def test_the_branches_of_another_org_never_resolve() -> None:
    from server.core.errors import UnknownBranchError

    assert (
        asyncio.run(nr.resolve_branch("elsewhere", "kj@master", _readable(), _never_hidden))
        == "code-kj"
    )
    with pytest.raises(UnknownBranchError) as e:  # that org indexes the repository's trunk only
        asyncio.run(nr.resolve_branch("elsewhere", "kj@26.7", _readable(), _never_hidden))
    assert e.value.extra["branches"] == ["master"]


def test_an_unindexed_branch_names_the_branches_the_caller_can_read() -> None:
    err = _unknown_branch("Acme/kj@26.9")
    assert err.code == "UNKNOWN_BRANCH" and err.status_code == 404
    assert err.extra["repository"] == "Acme/kj" and err.extra["branch"] == "26.9"
    assert err.extra["branches"] == ["master", "26.10", "26.7"]  # the page's branch order
    assert "26.9" in err.message and "master, 26.10, 26.7" in err.message


def test_a_branch_the_caller_cannot_read_is_refused_as_an_unindexed_one() -> None:
    """One answer for both: a branch the caller cannot read is not confirmed to exist, and
    is not listed."""
    hidden = {"code-kj-26-7"}
    unreadable = _unknown_branch("kj@26.7", hidden)
    unindexed = _unknown_branch("kj@26.9", hidden)
    assert unreadable.extra["branches"] == unindexed.extra["branches"] == ["master", "26.10"]
    assert unreadable.message.replace("26.7", "X") == unindexed.message.replace("26.9", "X")


def test_a_repository_the_caller_reads_no_branch_of_is_left_for_the_gate_to_refuse() -> None:
    everything = {"code-kj", "code-kj-26-7", "code-kj-26-10"}
    assert _resolve("kj@26.7", everything) is None


def test_a_check_that_could_not_run_is_the_servers_failure_never_an_unknown_branch() -> None:
    """A branch whose read check failed may be readable: the refusal is the gate's, marked
    unverified, and no list of branches is given from a partial check."""
    for asked in ("kj@26.7", "kj@26.9"):
        with pytest.raises(PermissionError) as e:
            asyncio.run(
                nr.resolve_branch(ORG, asked, _readable(unchecked={"code-kj-26-7"}), _never_hidden)
            )
        assert getattr(e.value, "unverified", False) is True, asked
    with pytest.raises(PermissionError):  # no branch could be checked
        everything = {"code-kj", "code-kj-26-7", "code-kj-26-10"}
        asyncio.run(
            nr.resolve_branch(ORG, "kj@26.7", _readable(unchecked=everything), _never_hidden)
        )
    # The branch asked for was checked and is readable: it resolves.
    got = asyncio.run(
        nr.resolve_branch(ORG, "kj@26.10", _readable(unchecked={"code-kj-26-7"}), _never_hidden)
    )
    assert got == "code-kj-26-10"


@pytest.mark.parametrize("branch", ["26.9", "x" * 100_000], ids=["plain", "long"])
def test_an_unknown_branch_names_the_branch_within_the_bound(branch: str) -> None:
    """Fails when the refusal of a branch the repository does not index, or of branches
    that could not be checked, repeats a name that cannot be listed (in its message or
    its `branch` field), or changes a byte of the answer for a name that can."""
    listed = len(branch) < 100
    err = _unknown_branch(f"Acme/kj@{branch}")
    assert err.message == (
        f"'Acme/kj' indexes no branch {repr(branch) if listed else '(name not shown)'} "
        "that you can read. Readable branches: master, 26.10, 26.7."
    )
    assert err.extra["branch"] == (branch if listed else "")
    assert err.extra["repository"] == "Acme/kj"
    assert err.extra["branches"] == ["master", "26.10", "26.7"]
    assert len(json.dumps(err.to_detail())) < 2_000

    name = f"kj@{branch}"
    with pytest.raises(PermissionError) as unchecked:
        asyncio.run(
            nr.resolve_branch(ORG, name, _readable(unchecked={"code-kj-26-7"}), _never_hidden)
        )
    assert str(unchecked.value) == (
        f"the branches {repr(name) if listed else '(name not shown)'} names could not be checked"
    )


def test_a_registry_not_yet_read_resolves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def unread() -> list[Any]:
        raise repos.RegistryUnread("not read")

    monkeypatch.setattr(repos, "configured_repos", unread)
    assert _resolve("kj@26.7") is None


# ------------------------------------------------------------------ repo_members


def test_repo_members_lists_one_repository_of_one_org_in_the_pages_branch_order() -> None:
    got = repos.repo_members(ORG, "Acme/kj")
    assert [c.namespace for c in got] == ["code-kj", "code-kj-26-10", "code-kj-26-7"]
    assert [c.namespace for c in repos.repo_members("elsewhere", "Acme/kj")] == ["code-kj"]
    assert repos.repo_members(ORG, "Acme/nope") == []
    # the repository as its entries spell it, as the documents namespace always grouped
    assert repos.repo_members(ORG, "acme/kj") == []
    # a snapshot handed in is the one read
    assert repos.repo_members(ORG, "Acme/kj", ENTRIES[:1]) == ENTRIES[:1]


def test_an_entry_of_the_repository_on_a_fork_remote_stays_one_of_its_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry that spells the repository as the others do and fetches it from a fork is
    one of its branches: it reads the trunk's documents, is in its release set, and its
    branch resolves, as before `repo_members`."""
    from server.code.app import backport, memory_links, repo_scope

    fork = "https://github.com/SomeFork/kj.git"
    entries = [
        *ENTRIES,
        _entry("code-kj-fork", "Acme/kj", "26.9", git_dir="/m/kf", git_remote=fork),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries))
    assert repo_scope.trunk_namespace_of(ORG, "code-kj-fork") == "code-kj"
    assert memory_links.trunk_namespace(ORG, "code-kj-fork") == "code-kj"
    assert backport.resolve_branches(ORG, "code-kj", []) == [
        ("code-kj-26-10", "26.10"),
        ("code-kj-fork", "26.9"),
        ("code-kj-26-7", "26.7"),
    ]
    assert "code-kj-fork" in backport.branch_refs(ORG, "code-kj")[1]
    assert _resolve("kj@26.9") == "code-kj-fork"


def test_a_repository_configured_under_two_spellings_resolves_a_branch_of_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`match` finds a repository by its normalized spelling, so the branches listed
    for it must be found the same way: an entry that spells it `acme/kj` is a branch
    of `Acme/kj`, whichever spelling the name lands on."""
    entries = [
        *ENTRIES,
        _entry("code-kj-27-1", "acme/kj", "27.1", git_dir="/m/kj"),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries))
    assert _resolve("kj@27.1") == "code-kj-27-1"
    assert _resolve("kj@26.7") == "code-kj-26-7"
    assert _resolve("code-kj-27-1@master") == "code-kj"
    err = _unknown_branch("kj@nope")
    assert "27.1" in str(err) and "26.7" in str(err)


# ------------------------------------------------------------------ both transports


class _In(BaseModel):
    org: str = ""
    namespace: str = ""


class _Out(BaseModel):
    ok: bool = True


TOOL = "loom_code_test_branch_probe"


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """One code op on both transports; the gate records the (org, namespace) it
    authorizes and refuses subject "intruder"; the read check refuses `unreadable`."""
    import server.code.app.member_writes as member_writes
    from server.transport import http as http_mod

    seen: dict[str, Any] = {
        "authz": [],
        "ran": [],
        "ledger": [],
        "unreadable": set(),
        "unchecked": set(),
    }

    async def _handler(inp: Any) -> _Out:
        seen["ran"].append(inp.namespace)
        return _Out()

    op = Operation(
        name="code.test_branch_probe",
        input_model=_In,
        output_model=_Out,
        handler=_handler,
        idempotent=False,
        required_role=Role.VIEWER,
    )

    async def _authorize_op(auth: Any, op_: Any, *, org: Any, namespace: Any, **_k: Any) -> None:
        seen["authz"].append((org, namespace))
        if auth.subject == "intruder":
            raise PermissionError("not a member")

    async def _may_read(auth: Any, org: str, ns: str) -> tuple[bool, bool]:
        if ns in seen["unchecked"]:
            return False, True
        return ns not in seen["unreadable"], False

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    tokens = {
        "alice": AuthInfo(
            subject="alice",
            org=ORG,
            namespaces=("*",),
            roles=(Role.WRITER,),
            is_service_account=True,
        ),
        "intruder": AuthInfo(
            subject="intruder",
            org=ORG,
            namespaces=("*",),
            roles=(Role.WRITER,),
            is_service_account=True,
        ),
    }

    def _verify(token: str) -> AuthInfo:
        if token not in tokens:
            raise TokenError("bad token")
        return tokens[token]

    monkeypatch.setattr(member_writes, "authorize_op", _authorize_op)
    monkeypatch.setattr(gates, "may_read", _may_read, raising=False)
    monkeypatch.setattr("server.transport.gates.admitted", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "code-kj")
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setitem(OP_BUDGETS_P99_MS, op.name, 10_000)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    seen["http_emit"] = http_mod._emit_event  # the ledger writer, for a test that reads its rows
    monkeypatch.setattr(
        http_mod, "_emit_event", lambda *a, **k: seen["ledger"].append(("http", k["error_code"]))
    )
    app = FastAPI()
    app.include_router(http_mod.build_router())
    seen["http"] = TestClient(app)
    seen["tokens"] = tokens
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)

    async def _no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(
            mod,
            "_emit_mcp_event",
            lambda *a, **k: seen["ledger"].append(("mcp", k.get("error_code", ""))),
        )
    return seen


def _http(seen: dict[str, Any], who: str, namespace: str) -> Any:
    return seen["http"].post(
        "/v1/code.test_branch_probe",
        json={"org": ORG, "namespace": namespace},
        headers={"Authorization": f"Bearer {who}"},
    )


def _mcp(seen: dict[str, Any], who: str, namespace: str) -> dict[str, Any]:
    params = {"name": TOOL, "arguments": {"org": ORG, "namespace": namespace}}
    return asyncio.run(mcp_call._call_tool(1, params, auth=seen["tokens"][who]))["result"]  # type: ignore[no-any-return]


def test_both_transports_authorize_and_run_on_the_namespace_a_branch_name_resolves_to(
    probe: dict[str, Any],
) -> None:
    r = _http(probe, "alice", "Acme/kj@26.7")
    assert r.status_code == 200, r.text
    out = _mcp(probe, "alice", "Acme/kj@26.7")
    assert out["isError"] is False
    want = (ORG, "code-kj-26-7")
    assert probe["authz"] == [want, want]
    assert probe["ran"] == ["code-kj-26-7", "code-kj-26-7"]


def _ledger_rows(probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The list the probe op's ledger rows land in from here on, as the transports hand
    them to the event writer."""
    from server.observability import ledger
    from server.transport import http as http_mod
    from server.transport import mcp_tools

    rows: list[Any] = []
    monkeypatch.setattr(http_mod, "_emit_event", probe["http_emit"])
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", mcp_tools._emit_mcp_event)
    monkeypatch.setattr(ledger, "_dispatch_event", lambda e: rows.append(e) or True)
    return rows


def ledgered_rows(probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch, name: str) -> list[Any]:
    """The ledger rows of one served call on each transport that names `name`."""
    rows = _ledger_rows(probe, monkeypatch)
    assert _http(probe, "alice", name).status_code == 200
    assert _mcp(probe, "alice", name)["isError"] is False
    return [e for e in rows if e.operation == "code.test_branch_probe"]


def test_a_served_call_is_ledgered_under_the_namespace_it_ran_on(
    probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identity tuple of the row is the namespace the call ran on, so the namespace's
    activity, usage and erasure reach it; the branch name the caller wrote is nowhere in
    it."""
    rows = ledgered_rows(probe, monkeypatch, "Acme/kj@26.7")
    assert [(e.transport, e.org, e.namespace, e.success) for e in rows] == [
        ("http", ORG, "code-kj-26-7", True),
        ("mcp", ORG, "code-kj-26-7", True),
    ]
    assert all("Acme/kj@26.7" not in e.args.values() for e in rows)


def test_the_gate_still_refuses_the_resolved_namespace_to_a_caller_it_does_not_admit(
    probe: dict[str, Any],
) -> None:
    r = _http(probe, "intruder", "kj@26.7")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    out = _mcp(probe, "intruder", "kj@26.7")
    assert out["isError"] and out["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert probe["authz"] == [(ORG, "code-kj-26-7")] * 2  # the namespace it names, not the form
    assert probe["ran"] == []


def test_an_unreadable_or_unindexed_branch_is_refused_before_the_gate_on_both(
    probe: dict[str, Any],
) -> None:
    probe["unreadable"] = {"code-kj-26-7"}
    for name in ("kj@26.7", "kj@26.9"):
        r = _http(probe, "alice", name)
        detail = r.json()["detail"]
        assert r.status_code == 404 and detail["code"] == "UNKNOWN_BRANCH", r.text
        assert detail["branches"] == ["master", "26.10"]
        out = _mcp(probe, "alice", name)
        assert out["isError"] and out["structuredContent"]["code"] == "UNKNOWN_BRANCH"
        assert out["structuredContent"]["branches"] == ["master", "26.10"]
    assert probe["authz"] == [] and probe["ran"] == []
    assert probe["ledger"] == [("http", "UNKNOWN_BRANCH"), ("mcp", "UNKNOWN_BRANCH")] * 2


def test_a_check_that_could_not_run_is_refused_as_the_servers_failure_on_both(
    probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not UNKNOWN_BRANCH, the caller's error: the gate's refusal, marked as the check's
    failure, as the gate answers its own failed check on each transport."""
    probe["unchecked"] = {"code-kj-26-7"}
    rows = _ledger_rows(probe, monkeypatch)
    r = _http(probe, "alice", "kj@26.7")
    detail = r.json()["detail"]
    assert r.status_code == 403 and detail["code"] == "AUTH_INSUFFICIENT", r.text
    assert detail["retry"] is True and detail["category"] == "dependency"
    out = _mcp(probe, "alice", "kj@26.7")
    assert out["isError"] and out["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert probe["authz"] == [] and probe["ran"] == []
    assert [(e.transport, e.error_code, e.status_class) for e in rows] == [
        ("http", "AUTH_INSUFFICIENT", "server"),
        ("mcp", "AUTH_INSUFFICIENT", "server"),
    ]


def _subject_refused(monkeypatch: pytest.MonkeyPatch) -> str:
    """The gate's read check refuses the subject the call acts for; the message."""
    from server.auth import authz

    message = "subject 'alice' is deprovisioned"

    async def refused(*_a: Any, **_k: Any) -> None:
        raise authz.ActedForRefused(message)

    monkeypatch.setattr(gates, "may_read", GATE_MAY_READ)
    monkeypatch.setattr(authz, "check_authorized", refused)
    return message


def test_a_refused_subject_on_a_branch_name_is_the_op_gates_refusal_over_http(
    probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No index reason and no retry: the subject is refused, not the branch's index, and
    the refusal is the caller's."""
    message = _subject_refused(monkeypatch)
    rows = _ledger_rows(probe, monkeypatch)
    r = _http(probe, "alice", "kj@26.7")
    detail = r.json()["detail"]
    refused_subject = {"code": "AUTH_INSUFFICIENT", "message": message, "reason": "subject_refused"}
    assert r.status_code == 403 and detail == refused_subject
    assert [(e.transport, e.error_code, e.status_class) for e in rows] == [
        ("http", "AUTH_INSUFFICIENT", "client")
    ]
    assert probe["authz"] == [] and probe["ran"] == []


def test_a_name_that_is_no_branch_form_reaches_the_gate_as_given(probe: dict[str, Any]) -> None:
    for name in ("code-kj", "nosuch@master"):
        _http(probe, "alice", name)
        _mcp(probe, "alice", name)
    assert probe["authz"] == [
        (ORG, "code-kj"),
        (ORG, "code-kj"),
        (ORG, "nosuch@master"),
        (ORG, "nosuch@master"),
    ]


def test_only_a_code_op_and_the_vector_search_ops_read_the_form() -> None:
    """The vector search method of a code branch is set and read on the namespace that
    indexes it; no other op outside the code plane reads the form."""
    args = {"org": ORG, "namespace": "kj@26.7"}
    for name, want in (
        ("code.search", "code-kj-26-7"),
        ("knowledge.vector_search_status", "code-kj-26-7"),
        ("knowledge.vector_search_set", "code-kj-26-7"),
        ("knowledge.search", "kj@26.7"),
        ("memory.search", "kj@26.7"),
        ("tracker.item", "kj@26.7"),
    ):
        got = asyncio.run(gates.with_branch_name(OPERATIONS_BY_NAME[name], args, None))
        assert got["namespace"] == want, name
    assert args["namespace"] == "kj@26.7"  # a copy


# ------------------------------------------------------------------ the MCP screen


# The token the screen is handed, as `authenticate_token` builds it, holding no role: a refusal
# adds no unwielded `platform_admin` note.
_AUTH = AuthInfo(
    subject="sa:agent-x", org=ORG, namespaces=("*",), roles=(), is_service_account=True
)


def _screen(  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    namespace: str,
    unreadable: set[str],
    unchecked: set[str] = frozenset(),  # type: ignore[assignment]
):
    from server.transport import mcp_auth

    async def may_read(auth: Any, org: str, ns: str) -> tuple[bool, bool]:
        if ns in unchecked:
            return False, True
        return ns not in unreadable, False

    monkeypatch.setattr(gates, "may_read", may_read, raising=False)
    args = {"namespace": namespace, "query": "q"}
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }

    async def run() -> tuple[Any, Any]:
        refused = await mcp_auth._screen_tool_call(req, _AUTH)
        return refused, nr.RESOLVED.get()

    refused, note = asyncio.run(run())
    return refused, args, note


def test_the_mcp_screen_rewrites_a_branch_name_and_notes_the_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused, args, note = _screen(monkeypatch, "loom_code_search", "Acme/kj@26.10", set())
    assert refused is None and args["namespace"] == "code-kj-26-10"
    assert note == {"from": "Acme/kj@26.10", "to": "code-kj-26-10"}


def test_the_mcp_screen_answers_unknown_branch_for_an_unreadable_or_unindexed_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("kj@26.7", "kj@26.9"):
        refused, args, _ = _screen(monkeypatch, "loom_code_search", name, {"code-kj-26-7"})
        assert refused is not None and refused["id"] == 7
        body = refused["result"]["structuredContent"]
        assert body["code"] == "UNKNOWN_BRANCH" and body["branches"] == ["master", "26.10"]
        assert args["namespace"] == name  # nothing was rewritten


def test_the_mcp_screen_refuses_a_check_that_could_not_run_as_the_servers_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.transport import mcp_auth

    faults: list[bool] = []
    monkeypatch.setattr(
        mcp_auth, "_ledger_refusal", lambda *a, **k: faults.append(k.get("server_fault", False))
    )
    refused, args, _ = _screen(monkeypatch, "loom_code_search", "kj@26.7", set(), {"code-kj-26-7"})
    assert refused is not None
    assert refused["result"]["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert args["namespace"] == "kj@26.7" and faults == [True]


def test_the_mcp_screen_answers_a_refused_subject_on_a_branch_name_as_the_op_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.transport import mcp_auth

    message = _subject_refused(monkeypatch)
    ledgered: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        mcp_auth,
        "_ledger_refusal",
        lambda *a, **k: ledgered.append((k["error_code"], k.get("server_fault", False))),
    )
    args = {"namespace": "kj@26.7", "query": "q"}
    params = {"name": "loom_code_search", "arguments": args}
    req = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    refused = asyncio.run(mcp_auth._screen_tool_call(req, _AUTH))
    assert refused is not None
    body = refused["result"]["structuredContent"]
    # The op gate's refusal over MCP (`_authorize_call`), with no index reason.
    assert body == {
        "error": f"role check failed for code.search: {message}",
        "code": "AUTH_INSUFFICIENT",
        "required_role": "VIEWER",
        "reason": "subject_refused",
    }
    assert ledgered == [("AUTH_INSUFFICIENT", False)]
    assert args["namespace"] == "kj@26.7"


@pytest.mark.parametrize(
    "tool", ["loom_knowledge_vector_search_status", "loom_knowledge_vector_search_set"]
)
def test_the_mcp_screen_rewrites_a_vector_search_tools_branch_name(
    monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    refused, args, note = _screen(monkeypatch, tool, "Acme/kj@26.10", set())
    assert refused is None and args["namespace"] == "code-kj-26-10"
    assert note == {"from": "Acme/kj@26.10", "to": "code-kj-26-10"}
    refused, args, _ = _screen(monkeypatch, tool, "kj@26.7", {"code-kj-26-7"})
    assert refused is not None and args["namespace"] == "kj@26.7"
    assert refused["result"]["structuredContent"]["code"] == "UNKNOWN_BRANCH"


def test_a_vector_search_set_of_a_branch_the_caller_cannot_read_is_an_unknown_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import UnknownBranchError

    async def may_read(auth: Any, org: str, ns: str) -> tuple[bool, bool]:
        return ns != "code-kj-26-7", False

    monkeypatch.setattr(gates, "may_read", may_read, raising=False)
    op = OPERATIONS_BY_NAME["knowledge.vector_search_set"]
    with pytest.raises(UnknownBranchError) as unknown:
        asyncio.run(gates.with_branch_name(op, {"org": ORG, "namespace": "kj@26.7"}, _AUTH))
    assert "26.7" not in unknown.value.extra["branches"]


def test_the_mcp_screen_leaves_a_tracker_tool_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    refused, args, note = _screen(monkeypatch, "loom_tracker_search", "kj@26.7", set())
    assert args["namespace"] == "kj@26.7" and note is None
    assert refused is None  # the form is a code call's: the tracker gate reads the name as given


# ------------------------------------------------------------------ the callers keep their answers
#
# The two derivations `repo_members` replaced, as they were: each caller's answer on one
# configuration must equal theirs.


def _was_docs_namespaces(entries: list[Any]) -> dict[tuple[str, str], str]:
    best: dict[tuple[str, str], Any] = {}
    for c in entries:
        key = (c.org, c.repo)
        rank = (repos._trunk_rank(str(c.git_branch or "")), c.namespace)
        cur = best.get(key)
        if cur is None or rank < (repos._trunk_rank(str(cur.git_branch or "")), cur.namespace):
            best[key] = c
    return {k: c.namespace for k, c in best.items()}


def _was_release_namespaces(entries: list[Any], org: str, ns: str) -> list[tuple[str, str]]:
    from server.tracker.domain import backport as bp

    me = next((c for c in entries if (c.org, c.namespace) == (org, ns)), None)
    if me is None:
        return []
    out = []
    for r in entries:
        if r.org != org or r.namespace == ns or r.repo != me.repo:
            continue
        v = bp.version_key(r.git_branch)
        if v is not None:
            out.append((r.namespace, f"{v[0]}.{v[1]}"))
    out.sort(key=lambda x: bp.version_key(x[1]) or (0, 0), reverse=True)
    return out


def test_the_docs_namespace_and_the_release_set_answer_as_they_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import backport, memory_links, repo_scope

    entries = [
        *ENTRIES,
        _entry("code-w-dev", "Acme/w", "dev", git_dir="/m/w"),
        _entry("code-w-26-1", "Acme/w", "26.1", git_dir="/m/w"),
        _entry("code-w-26-3", "Acme/w", "release/26.3", git_dir="/m/w"),
        _entry("code-w-26-4", "Acme/w", "26.4", git_dir="/m/wf", git_remote="https://f.example/w"),
        _entry("code-w-26-2", "acme/w", "26.2", git_dir="/m/w"),  # another spelling
        _entry("code-z-b", "Acme/z", "beta", git_dir="/m/z"),
        _entry("code-z-a", "Acme/z", "alpha", git_dir="/m/z"),
        _entry("code-w-elsewhere", "Acme/w", "26.9", org="elsewhere", git_dir="/e/w"),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries))
    docs = _was_docs_namespaces(entries)
    for c in entries:
        assert repo_scope.trunk_namespace_of(c.org, c.namespace) == docs[(c.org, c.repo)]
        assert memory_links.trunk_namespace(c.org, c.namespace) == docs[(c.org, c.repo)]
        assert (
            backport.resolve_branches(c.org, c.namespace, [])
            == _was_release_namespaces(entries, c.org, c.namespace)[: backport.MAX_BRANCHES]
        )
    assert repo_scope.trunk_namespace_of(ORG, "code-nosuch") == ""
    assert backport.resolve_branches(ORG, "code-nosuch", []) == []


class _Stop(Exception):
    """Raised where a history read is handed its siblings: nothing after it runs."""


def _history_siblings(monkeypatch: pytest.MonkeyPatch, op: str, ns: str) -> list[str]:
    """The siblings `code.blame_range` or `code.first_build` hands its history reads, for
    a call on `ns`."""
    from types import SimpleNamespace

    from server.code.app import blame, first_build

    mod = blame if op == "blame_range" else first_build
    seen: list[str] = []

    def stop(*args: Any) -> Any:
        seen.extend(c.namespace for c in next(a for a in args if isinstance(a, list)))
        raise _Stop

    async def git_dir(cfg: Any, op: str, **_k: Any) -> tuple[str, str]:
        return cfg.git_dir, ""

    async def no_head(*_a: Any) -> str:
        return ""

    monkeypatch.setattr(mod, "require_code_intel", lambda: None)
    monkeypatch.setattr(mod, "resolve_code_identity", lambda o, n: (ORG, ns))
    monkeypatch.setattr(mod, "CodeRepo", lambda: object())
    # The seam each handler reads: blame reaches the resolver on the mirrors
    # module it imports, first_build imported the name itself.
    if op == "blame_range":
        monkeypatch.setattr(blame.mirrors, "history_dir", git_dir)
    else:
        monkeypatch.setattr(first_build, "history_dir", git_dir)
    monkeypatch.setattr(blame, "history_enabled", lambda: True)
    monkeypatch.setattr(blame, "_namespace_head", no_head)
    monkeypatch.setattr(blame, "_resolve_window", stop)
    monkeypatch.setattr(first_build, "IndexedView", stop)
    inp = SimpleNamespace(
        org=ORG,
        namespace=ns,
        sha="a" * 40,
        pr_number=0,
        path="a.py",
        start_line=1,
        end_line=2,
        stage="",
        to_sha="a" * 40,
        to_version="",
        from_sha="",
        from_version="",
    )
    handler = (
        blame.handle_code_blame_range
        if op == "blame_range"
        else first_build.handle_code_first_build
    )
    with pytest.raises(_Stop):
        asyncio.run(handler(inp))
    return seen


@pytest.mark.parametrize("op", ["blame_range", "first_build"])
def test_the_history_reads_keep_the_entries_on_their_own_clone(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A branch the operator gave its own clone is no sibling of the others: a history
    read resolves its refs in one clone. The entries on that clone are, however the
    repository is spelled, in the configuration's order."""
    entries = [
        _entry("code-x-26-1", "Acme/x", "26.1", git_dir="/m/x-own"),
        _entry("code-x", "Acme/x", "master", git_dir="/m/x"),
        _entry("code-x-26-2", "acme/x", "26.2", git_dir="/m/x"),
        _entry("code-x-26-3", "Acme/x", "26.3", git_dir="/m/x"),
        _entry("code-x", "Acme/x", "master", org="elsewhere", git_dir="/m/x"),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries))
    assert _history_siblings(monkeypatch, op, "code-x") == ["code-x", "code-x-26-2", "code-x-26-3"]
    assert _history_siblings(monkeypatch, op, "code-x-26-1") == ["code-x-26-1"]


def test_an_omitted_org_resolves_and_reads_in_the_code_plane_org_on_both_transports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A code call that names no org acts in the code plane's, not the token's: the
    branch resolves there and the namespace it names is read there, on HTTP (the
    resolver the transport calls) and on the MCP screen."""
    from server.transport import mcp_auth

    plane = "plane"
    entries = [
        *ENTRIES,
        _entry("code-pl-26-7", "Acme/pl", "26.7", org=plane, git_dir="/p/pl"),
        _entry("code-pl", "Acme/pl", "master", org=plane, git_dir="/p/pl"),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries))
    monkeypatch.setattr(settings, "code_org", plane)
    reads: list[tuple[str, str]] = []

    async def may_read(auth: Any, org: str, ns: str) -> tuple[bool, bool]:
        reads.append((org, ns))
        return True, False

    monkeypatch.setattr(gates, "may_read", may_read, raising=False)

    op = OPERATIONS_BY_NAME["code.search"]
    http = asyncio.run(gates.with_branch_name(op, {"namespace": "pl@26.7"}, _AUTH))
    http_reads = list(reads)
    reads.clear()

    args = {"namespace": "pl@26.7", "query": "q"}
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_code_search", "arguments": args},
    }
    assert asyncio.run(mcp_auth._screen_tool_call(req, _AUTH)) is None
    assert http["namespace"] == args["namespace"] == "code-pl-26-7"
    # the screen then reads the namespace it resolved to: in that org too, never the token's
    assert reads[: len(http_reads)] == http_reads and reads[-1] == (plane, "code-pl-26-7")
    assert {org for org, _ in reads} == {plane}

    # a name that is no branch is read in the code plane's org as well
    reads.clear()
    req["params"]["arguments"] = {"namespace": "code-pl", "query": "q"}
    assert asyncio.run(mcp_auth._screen_tool_call(req, _AUTH)) is None
    assert reads == [(plane, "code-pl")]
