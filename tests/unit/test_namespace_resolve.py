"""A code/tracker tool's `namespace` that names no namespace.

`namespace: "clickhouse"` on loom_tracker_duplicate_check must say the
namespace does not exist, not answer the self-signup claim text for an
index that does not exist (which sends the model off to `gh`).
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.bot_flags import NO_FLAGS
from server.transport import namespace_resolve as nr

KNOWN = {
    "code-clickhouse": "ClickHouse/ClickHouse",
    "code-clickhouse-26-8": "ClickHouse/ClickHouse",
    "code-example-private": "ClickHouse/example-private",
    "code-loom": "ClickHouse/loom",
    "qa-clickhouse": "ClickHouse/ClickHouse",
}


@pytest.mark.parametrize(
    ("name", "want"),
    [
        ("clickhouse", "code-clickhouse"),
        ("ClickHouse/ClickHouse", "code-clickhouse"),
        ("clickhouse/clickhouse", "code-clickhouse"),
        ("loom", "code-loom"),
        ("code-loom", "code-loom"),
        ("example-private", "code-example-private"),
        ("nonsense", ""),
    ],
)
def test_a_repository_name_resolves_to_its_code_namespace(name: str, want: str) -> None:
    got = nr.match(
        name, KNOWN, default_branch={"code-clickhouse", "code-loom", "code-example-private"}
    )
    assert got == want


def test_the_default_branch_wins_over_a_release_branch() -> None:
    known = {
        "code-clickhouse-26-8": "ClickHouse/ClickHouse",
        "code-clickhouse": "ClickHouse/ClickHouse",
    }
    assert nr.match("clickhouse", known, default_branch={"code-clickhouse"}) == "code-clickhouse"


def test_suggestions_prefer_substrings_then_close_names() -> None:
    readable = ["code-clickhouse", "qa-clickhouse", "code-loom"]
    assert nr.suggest("clickhous", readable)[:2] == ["code-clickhouse", "qa-clickhouse"]


@pytest.mark.parametrize(
    ("name", "near"),
    [
        ("code-ap", ["code-app", "code-app-2b4afb6cd0a7"]),
        ("acme/appp", ["code-app", "code-app-2b4afb6cd0a7"]),
        ("code-app-c559a8421ac4", ["code-app", "code-app-2b4afb6cd0a7"]),  # another commit
        ("code-payments", []),  # the prefix alone is no likeness
        ("acme/payments", []),
        ("code", []),
        ("code-", []),
        ("co", []),
        ("2b4afb6cd0a7", ["code-app-2b4afb6cd0a7"]),
    ],
)
def test_suggestions_that_fill_no_list_are_near_names_alone(name: str, near: list[str]) -> None:
    readable = ["code-main", "code-app", "code-app-2b4afb6cd0a7"]
    assert nr.suggest(name, readable, fill=False) == near
    assert set(nr.suggest(name, readable)) == set(readable)


def test_the_unknown_result_never_carries_the_claim_text() -> None:
    body = nr.unknown_result("clickhouse", ["code-clickhouse"], "o")["structuredContent"]
    assert body["code"] == nr.UNKNOWN_NAMESPACE and body["did_you_mean"] == ["code-clickhouse"]
    assert "claim" not in body["error"] and "self-signup" not in body["error"]


def test_a_restricted_namespace_is_never_suggested_to_an_outsider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repos = [
        SimpleNamespace(
            org="clickhouse",
            namespace="code-clickhouse",
            classification="standard",
            repo="ClickHouse/ClickHouse",
            git_branch="master",
        ),
        SimpleNamespace(
            org="clickhouse",
            namespace="code-secret",
            classification="restricted",
            repo="ClickHouse/secret",
            git_branch="main",
        ),
    ]
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: repos)
    monkeypatch.setattr("server.tracker.domain.namespaces.configured_namespaces", lambda: [])
    monkeypatch.setattr(
        "server.identity.app.namespace_classification._closed", {"clickhouse": frozenset()}
    )
    got = nr.suggestable("clickhouse", lambda org, ns: False)
    assert got == ["code-clickhouse"]
    assert "code-secret" in nr.suggestable("clickhouse", lambda org, ns: ns == "code-secret")


def test_a_restricted_repository_is_suggested_to_a_sign_in_holding_a_grant_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The restricted gate counts a person's own sign-in as naming each restricted namespace
    it holds a live grant on, so a near miss offers it the name; any other token, a grant
    that is not live and a grant map that cannot be read offer only what the claim names."""
    from server.auth import authz
    from server.auth.jwt import AuthInfo
    from server.core import grant_cache
    from server.core.errors import BackendUnavailableError

    repos = [
        SimpleNamespace(
            org="clickhouse",
            namespace=ns,
            classification="restricted",
            repo=f"ClickHouse/{ns}",
            git_branch="main",
        )
        for ns in ("code-secret", "code-other")
    ]
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: repos)
    monkeypatch.setattr("server.tracker.domain.namespaces.configured_namespaces", lambda: [])
    monkeypatch.setattr(
        "server.identity.app.namespace_classification._closed", {"clickhouse": frozenset()}
    )
    down = False

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        if down:
            raise BackendUnavailableError("grants could not be read")
        return grant_cache.GrantMap(ranks={"code-secret": 1, "code-other": 0})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    minted = AuthInfo(
        subject="mia", org="clickhouse", namespaces=("mia",), roles=(), is_service_account=False
    )
    sign_in = dataclasses.replace(minted, sign_in_client="dashboard")

    def offered(auth: AuthInfo) -> list[str]:
        return nr.suggestable("clickhouse", asyncio.run(authz.naming_predicate(auth, "clickhouse")))

    assert offered(sign_in) == ["code-secret"]
    assert offered(minted) == []
    down = True
    assert offered(sign_in) == []


def test_a_closed_namespace_is_suggested_only_where_the_claim_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`namespace.join` answers a closed namespace as an absent name to a caller with no
    grant or request there, a tracker namespace as a repository, so no suggestion names
    one unless the claim does."""
    trackers = [
        SimpleNamespace(org="clickhouse", namespace="tracker-ops", restricted=False),
        SimpleNamespace(org="clickhouse", namespace="tracker-docs", restricted=False),
    ]
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [])
    monkeypatch.setattr(
        "server.tracker.domain.namespaces.org_namespaces",
        lambda org: {t.namespace: t for t in trackers if t.org == org},
    )
    monkeypatch.setattr(
        "server.identity.app.namespace_classification._closed",
        {"clickhouse": frozenset({"tracker-ops"})},
    )
    assert nr.suggestable("clickhouse", lambda org, ns: False) == ["tracker-docs"]
    named = nr.suggestable("clickhouse", lambda org, ns: ns == "tracker-ops")
    assert sorted(named) == ["tracker-docs", "tracker-ops"]


def test_past_the_stale_bound_only_a_named_namespace_is_suggested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, once the org's classification snapshot was read longer ago than the
    stale bound, a suggestion still names a namespace that snapshot held as open."""
    import server.identity.app.namespace_classification as nc
    from server.settings import settings

    trackers = [
        SimpleNamespace(org="clickhouse", namespace="tracker-ops", restricted=False),
        SimpleNamespace(org="clickhouse", namespace="tracker-docs", restricted=False),
    ]
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: [])
    monkeypatch.setattr(
        "server.tracker.domain.namespaces.org_namespaces",
        lambda org: {t.namespace: t for t in trackers if t.org == org},
    )
    now = [1000.0]
    monkeypatch.setattr(nc, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(nc, "_closed", {"clickhouse": frozenset()})
    monkeypatch.setattr(nc, "_read_began", {"clickhouse": now[0]})
    nobody = nr.suggestable("clickhouse", lambda org, ns: False)
    assert sorted(nobody) == ["tracker-docs", "tracker-ops"]
    now[0] += settings.jwt_revocation_max_stale_seconds
    assert nr.suggestable("clickhouse", lambda org, ns: False) == []
    assert nr.suggestable("clickhouse", lambda org, ns: ns == "tracker-ops") == ["tracker-ops"]


# ---- the MCP gate ------------------------------------------------------------------


class _Auth:
    org = "clickhouse"
    subject = "sa:agent-x"
    # What a refusal reads to say whether a role is held without being wielded: none is.
    roles = wielded_roles = ()
    ns_roles = ()
    # A token without the bot flags claim, as `AuthorizationClaims` defaults it.
    bot_flags = NO_FLAGS
    own_sign_in = False  # an agent's token, never a person's sign-in

    def __init__(self, readable: set[str]) -> None:
        self.readable = readable
        self.namespaces = tuple(readable)  # the claim names what it reads

    def can_access(self, org: str, ns: str) -> bool:
        return ns in self.readable


def _claim_gate(monkeypatch: pytest.MonkeyPatch, unchecked: Iterable[str] = ()) -> None:
    """The gate's read check, reduced to the token's claim. The check of a namespace in
    `unchecked` could not run."""

    async def may_read(auth: Any, org: str, ns: str) -> tuple[bool, bool]:
        if ns in unchecked:
            return False, True
        return bool(auth.can_access(org, ns)), False

    monkeypatch.setattr("server.transport.mcp_auth._may_read", may_read)


@pytest.fixture
def _known(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nr, "known_namespaces", lambda org: dict(KNOWN))
    monkeypatch.setattr(nr, "default_branches", lambda org: {"code-clickhouse", "code-loom"})
    monkeypatch.setattr(nr, "suggestable", lambda *_a, **_k: ["code-clickhouse", "qa-clickhouse"])
    _claim_gate(monkeypatch)


def test_the_gate_resolves_a_repository_name(_known: None) -> None:
    from server.transport import mcp_auth

    async def one_request() -> tuple[Any, Any]:
        # the gate and the tool call run in one task: the note reaches the result
        got, _ = await mcp_auth._plane_namespace(
            "loom_tracker_duplicate_check", _Auth({"code-clickhouse"}), "clickhouse", "clickhouse"
        )
        return got, nr.RESOLVED.get()

    got, note = asyncio.run(one_request())
    assert got == "code-clickhouse" and note == {"from": "clickhouse", "to": "code-clickhouse"}


def test_the_gate_names_an_unknown_namespace_instead_of_refusing_access(_known: None) -> None:
    from server.transport import mcp_auth

    got, _ = asyncio.run(
        mcp_auth._plane_namespace(
            "loom_tracker_duplicate_check", _Auth(set()), "nosuch", "clickhouse"
        )
    )
    assert isinstance(got, dict) and got["structuredContent"]["code"] == nr.UNKNOWN_NAMESPACE


def test_an_existing_namespace_keeps_the_real_refusal(_known: None) -> None:
    from server.transport import mcp_auth

    got, _ = asyncio.run(
        mcp_auth._plane_namespace(
            "loom_code_search", _Auth(set()), "code-example-private", "clickhouse"
        )
    )
    assert got is None, "the namespace exists: the caller refuses with the claim text as before"


def test_a_resolution_the_caller_cannot_read_is_refused_on_the_real_namespace(_known: None) -> None:
    from server.transport import mcp_auth

    got, _ = asyncio.run(
        mcp_auth._plane_namespace("loom_code_search", _Auth(set()), "clickhouse", "clickhouse")
    )
    assert isinstance(got, dict) and got["structuredContent"]["namespace"] == "code-clickhouse"


def test_a_memory_tool_is_untouched(_known: None) -> None:
    from server.transport import mcp_auth

    assert (
        asyncio.run(
            mcp_auth._plane_namespace("loom_memory_get", _Auth(set()), "clickhouse", "clickhouse")
        )[0]
        is None
    )


def test_a_batch_entry_does_not_inherit_the_previous_entrys_resolution(_known: None) -> None:
    """A JSON-RPC batch runs its entries in one task: the note one call's
    resolution left must not reach the next call's result."""
    from server.transport import mcp_auth

    def call(ns: str) -> dict[str, Any]:
        args = {"namespace": ns, "query": "q"}
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_tracker_duplicate_check", "arguments": args},
        }

    async def batch() -> list[Any]:
        auth = _Auth({"code-clickhouse", "code-loom"})
        notes = []
        for req in (call("clickhouse"), call("code-loom")):
            assert await mcp_auth._screen_tool_call(req, auth) is None
            notes.append(nr.RESOLVED.get())
        return notes

    first, second = asyncio.run(batch())
    assert first == {"from": "clickhouse", "to": "code-clickhouse"}
    assert second is None


def test_the_tool_result_carries_the_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates, mcp_call, mcp_outcome, post_rows

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(post_rows, "post_handler_rows", no_rows)
    op = OPERATIONS_BY_NAME["code.reindex"]
    org, ns = "clickhouse", "code-clickhouse"
    inp = op.input_model(org=org, namespace=ns, git_head="a" * 40)
    target = gates.authz_target(op, org=org, namespace=ns, auth=None)
    call = mcp_call._AdmittedCall(1, op, inp, {}, None, "r", "", ns, org, target)
    out = op.output_model(previous_head="", new_head="a" * 40)

    async def answered(note: dict[str, str] | None) -> dict[str, Any]:
        nr.RESOLVED.set(note)
        reply = await mcp_outcome._success_response(call, out, 0, (None, None), None)
        body: dict[str, Any] = reply["result"]["structuredContent"]
        return body

    note = {"from": "clickhouse", "to": "code-clickhouse"}
    assert asyncio.run(answered(note))["namespace_resolved"] == note
    assert "namespace_resolved" not in asyncio.run(answered(None))


# ---- a code namespace named with a longer or shorter commit hash -------------------

INDEXED = "code-acme-app-c559a8421ac4"
SHORTER = "code-acme-app-c559a84"
OTHER_COMMIT = "code-acme-app-2b4afb6cd0a7"
FULL = "code-acme-app-c559a8421ac4865ebfe66024be6cd43a6103a62b"


@pytest.mark.parametrize(
    ("name", "want"),
    [
        (FULL, [INDEXED]),  # the commit in full, for an index named by its first 12 characters
        ("code-acme-app-c559a84", [INDEXED]),  # a shorter hash than the index's
        ("CODE-ACME-APP-C559A8421AC4865E", [INDEXED]),
        ("code-acme-app-c559a8", []),  # six characters name no commit
        ("code-acme-app-c559a8421ac5865e", []),  # another commit
        ("code-acme-api-c559a8421ac4865e", []),  # another repository
        ("acme-app-c559a8421ac4865e", []),  # not a code namespace
        ("code-acme-app-c559a8421ac4-865e", []),  # more than a hash after the index's name
        ("code-acme-lib-c559a8421ac4", []),  # the index's own suffix is too short to be a hash
        ("code-clickhouse-26-80", []),  # a version is no hash
        ("tracker-acme-app-c559a8421ac4865e", []),
    ],
)
def test_a_commit_hash_of_another_length_matches_its_code_namespace(
    name: str, want: list[str]
) -> None:
    known = [*KNOWN, INDEXED, OTHER_COMMIT, "code-acme-lib-c559a8", "tracker-acme-app-c559a8421ac4"]
    assert nr.revision_matches(name, known) == want


def test_every_index_whose_hash_the_name_extends_matches() -> None:
    assert nr.revision_matches(FULL, [SHORTER, INDEXED, OTHER_COMMIT]) == [SHORTER, INDEXED]


def _index(namespace: str, classification: str = "standard") -> SimpleNamespace:
    return SimpleNamespace(
        org="clickhouse",
        namespace=namespace,
        classification=classification,
        repo="acme/app",
        git_branch=namespace.rsplit("-", 1)[-1],
    )


def _gate(
    monkeypatch: pytest.MonkeyPatch, repos: list[SimpleNamespace], readable: set[str], name: str
) -> tuple[Any, Any]:
    """What the MCP gate answers `loom_code_search` naming `name` and the resolution it
    noted, for a caller that reads `readable` of the configured `repos`."""
    from server.transport import mcp_auth

    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: repos)
    monkeypatch.setattr("server.tracker.domain.namespaces.configured_namespaces", lambda: [])
    monkeypatch.setattr(
        "server.identity.app.namespace_classification._closed", {"clickhouse": frozenset()}
    )
    _claim_gate(monkeypatch)

    async def one_request() -> tuple[Any, Any]:
        nr.RESOLVED.set(None)
        got, _ = await mcp_auth._plane_namespace(
            "loom_code_search", _Auth(readable), name, "clickhouse"
        )
        return got, nr.RESOLVED.get()

    return asyncio.run(one_request())


def test_the_gate_answers_a_commit_hash_near_miss_from_the_one_readable_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repos = [_index(INDEXED), _index(OTHER_COMMIT)]
    got, note = _gate(monkeypatch, repos, {INDEXED, OTHER_COMMIT}, FULL)
    assert got == INDEXED and note == {"from": FULL, "to": INDEXED}
    got, note = _gate(monkeypatch, repos, {INDEXED, OTHER_COMMIT}, "code-acme-app-2b4afb6")
    assert got == OTHER_COMMIT and note == {"from": "code-acme-app-2b4afb6", "to": OTHER_COMMIT}


@pytest.mark.parametrize(
    "tool",
    [
        "loom_code_search",
        "loom_code_grep",
        "loom_code_symbol",
        "loom_code_edit_context",
        "loom_tracker_duplicate_check",
    ],
)
def test_code_and_tracker_tools_run_on_the_resolved_namespace(
    monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    from server.transport import mcp_auth

    monkeypatch.setattr(nr, "known_namespaces", lambda org: {INDEXED: "acme/app"})
    monkeypatch.setattr(nr, "default_branches", lambda org: set())
    _claim_gate(monkeypatch)
    args = {"namespace": FULL}
    params = {"name": tool, "arguments": args}
    req: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}

    async def one_request() -> tuple[Any, Any]:
        return await mcp_auth._screen_tool_call(req, _Auth({INDEXED})), nr.RESOLVED.get()

    refusal, note = asyncio.run(one_request())
    assert refusal is None and args == {"namespace": INDEXED}
    assert note == {"from": FULL, "to": INDEXED}


def test_two_readable_indexes_of_the_commit_keep_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repos = [_index(SHORTER), _index(INDEXED)]
    got, note = _gate(monkeypatch, repos, {SHORTER, INDEXED}, FULL)
    body = got["structuredContent"]
    assert body["abstain_code"] == "unknown_namespace" and note is None
    assert set(body["did_you_mean"]) == {SHORTER, INDEXED}


def test_a_near_miss_of_an_index_the_caller_cannot_read_is_answered_as_no_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal is the one the name gets when no such index is configured, and never
    names the index."""
    hidden = _index(INDEXED, "restricted")
    got, note = _gate(monkeypatch, [_index(OTHER_COMMIT), hidden], set(), FULL)
    absent, _ = _gate(monkeypatch, [_index(OTHER_COMMIT)], set(), FULL)
    assert got == absent and note is None
    body = got["structuredContent"]
    assert body["abstain_code"] == "unknown_namespace" and body["did_you_mean"] == [OTHER_COMMIT]
    assert f"`{INDEXED}`" not in body["source_note"]


def test_an_index_the_caller_cannot_read_does_not_change_which_one_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hidden = _index(SHORTER, "restricted")
    got, note = _gate(monkeypatch, [_index(INDEXED), hidden], {INDEXED}, FULL)
    assert got == INDEXED and note == {"from": FULL, "to": INDEXED}
    # the same two indexes read by a caller that holds both: ambiguous, so refused
    got, _ = _gate(monkeypatch, [_index(INDEXED), hidden], {INDEXED, SHORTER}, FULL)
    assert got["structuredContent"]["abstain_code"] == "unknown_namespace"


# ---- a near miss whose read check could not run -------------------------------------


def _screened(
    monkeypatch: pytest.MonkeyPatch, namespaces: list[str], unchecked: Iterable[str] = ()
) -> tuple[Any, str, Any, list[tuple[str, str]]]:
    """How the MCP screen answers `loom_code_search` naming FULL, for a caller whose
    claim names every one of the configured `namespaces`: the refusal's body (None when
    the call is dispatched), the namespace the call would run on, the resolution noted
    and the refusal's ledger rows as (code, status class)."""
    from server.observability import events
    from server.transport import mcp_auth
    from tests.unit.principals import principal

    emitted: list[Any] = []
    emitter = SimpleNamespace(emit=emitted.append)
    monkeypatch.setattr(events, "get_emitter", lambda: emitter)
    monkeypatch.setattr("server.observability.ledger.get_emitter", lambda: emitter)
    repos = [_index(ns) for ns in namespaces]
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: repos)
    monkeypatch.setattr("server.tracker.domain.namespaces.configured_namespaces", lambda: [])
    _claim_gate(monkeypatch, unchecked)
    auth = principal("viewer", org="clickhouse", namespaces=namespaces)
    args = {"namespace": FULL, "query": "q"}
    params = {"name": "loom_code_search", "arguments": args}
    req: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}

    async def one_request() -> tuple[Any, Any]:
        return await mcp_auth._screen_tool_call(req, auth), nr.RESOLVED.get()

    refusal, note = asyncio.run(one_request())
    body = refusal["result"]["structuredContent"] if refusal else None
    return body, args["namespace"], note, [(e.error_code, e.status_class) for e in emitted]


def test_a_near_miss_whose_read_check_could_not_run_is_refused_as_the_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller gets the answer of a name no index has, which does not name the
    unchecked index; the ledger row counts against the server."""
    assert _screened(monkeypatch, [INDEXED, OTHER_COMMIT]) == (
        None,
        INDEXED,
        {"from": FULL, "to": INDEXED},
        [],
    )
    body, ran_on, note, rows = _screened(monkeypatch, [INDEXED, OTHER_COMMIT], unchecked={INDEXED})
    absent, _, _, absent_rows = _screened(monkeypatch, [OTHER_COMMIT])
    assert body == absent and body["did_you_mean"] == [OTHER_COMMIT]
    assert (ran_on, note) == (FULL, None)
    assert rows == [(nr.UNKNOWN_NAMESPACE, "server")]
    assert absent_rows == [(nr.UNKNOWN_NAMESPACE, "client")]


def test_one_unchecked_match_keeps_the_call_off_the_other_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, ran_on, note, rows = _screened(monkeypatch, [SHORTER, INDEXED], unchecked={SHORTER})
    assert body["abstain_code"] == "unknown_namespace" and body["did_you_mean"] == [INDEXED]
    assert (ran_on, note) == (FULL, None)
    assert rows == [(nr.UNKNOWN_NAMESPACE, "server")]
    # both checks ran: the same refusal, the caller's
    body, _, _, rows = _screened(monkeypatch, [SHORTER, INDEXED])
    assert set(body["did_you_mean"]) == {SHORTER, INDEXED}
    assert rows == [(nr.UNKNOWN_NAMESPACE, "client")]


def test_the_gates_own_read_check_decides_which_near_miss_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No stub for the read check: a restricted index the token does not name is not
    counted, and while no classification can be read the one match is not resolved to."""
    from unittest.mock import AsyncMock

    from server.auth.directory import ClassificationUnavailable, directory
    from server.code.domain.index import repos
    from server.identity.app import namespace_classification as classification
    from server.transport import mcp_auth
    from tests.unit.code_fixtures import repo_config
    from tests.unit.principals import principal

    org = "clickhouse"
    entries = {
        INDEXED: repo_config(org=org, namespace=INDEXED, repo="acme/app", org_readable=True),
        SHORTER: repo_config(
            org=org, namespace=SHORTER, repo="acme/app", classification="restricted"
        ),
    }
    monkeypatch.setattr(repos, "config_entry", lambda o, ns: entries.get(ns) if o == org else None)
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries.values()))
    monkeypatch.setattr("server.tracker.domain.namespaces.configured_namespaces", lambda: [])
    monkeypatch.setattr(classification, "restricted_set", AsyncMock(return_value=frozenset()))
    auth = principal("viewer", org=org, namespaces=("personal",))

    async def gate() -> tuple[Any, bool, Any]:
        nr.RESOLVED.set(None)
        got, unverified = await mcp_auth._plane_namespace(
            "loom_code_search", auth, FULL, "clickhouse"
        )
        return got, unverified, nr.RESOLVED.get()

    assert asyncio.run(gate()) == (INDEXED, False, {"from": FULL, "to": INDEXED})
    monkeypatch.setattr(
        directory(), "is_restricted", AsyncMock(side_effect=ClassificationUnavailable())
    )
    got, unverified, note = asyncio.run(gate())
    assert unverified and note is None
    assert got["structuredContent"]["abstain_code"] == "repo_not_indexed"  # no name to offer
