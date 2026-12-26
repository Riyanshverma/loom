"""One rule decides who wields `platform_admin`: an unscoped token of the principal
itself, minted outside a sign-in session or in Loom's own (the dashboard, `loom login`).
`AuthorizationClaims.has_role` applies it, so every check that admits the role, or a role
the role outranks, admits those tokens and refuses a third-party client's session, an
impersonated subject and a scoped or delegated token holding the role, which count it as
writer (`AuthorizationClaims.wielded_roles`; docs/architecture/security.md, who wields
platform_admin). A check that reads the token's own role instead of asking `has_role`
reads `wielded_roles` too."""

from __future__ import annotations

import ast
import contextlib
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server.auth import authz, context, delegation, fail_closed, sharing, tenancy
from server.auth import directory as directory_module
from server.auth.jwt import AuthInfo
from server.code.app import coverage_watch, groups, repo_admin, repo_groups, search_fanout
from server.code.domain.index import repos
from server.code.domain.repo_groups import GroupRecord
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.core.grant_cache import GrantMap
from server.erasure.api.erasure import ErasureExportInput, ErasureRequestInput
from server.erasure.app import handlers as erasure
from server.erasure.app import speaker_added
from server.erasure.domain import export_pages
from server.erasure.domain.speaker_match import ClearPerson, HashedPerson
from server.erasure.store import speaker_items
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_deployment import DeploymentStatusInput
from server.identity.app import conversation_logging, deployment_status, instance_transfers
from server.identity.app import namespace as namespace_app
from server.identity.app import namespace_classification as classification
from server.identity.app import orgs as org_admin
from server.insights.api.models_audit import AuditListInput
from server.insights.api.models_usage import UsageMonthInput
from server.insights.app import admin_routes, usage
from server.insights.app import audit as audit_app
from server.knowledge.app import catalog_admin, conversations, sources
from server.memory.api.models_copy_rules import (
    MemoryCopyRuleDeleteInput,
    MemoryCopyRuleRunInput,
    MemoryCopyRuleSetInput,
)
from server.memory.api.models_crud import MemoryVerifyInput
from server.memory.api.models_exposure import MemoryOwnerReportInput
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCrossPromoteInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import (
    blacklist,
    copy_ops,
    copy_rules,
    exposure,
    procedure_evolve,
    verify,
)
from server.memory.app.search.request import _apply_top_k_ceiling
from server.memory.domain.copy_rules import CopyRuleConditions
from server.operations.base import Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.tasks.app import common as tasks_common
from server.tasks.app import inboxes, trust, watch_routes
from server.tasks.store import repo as tasks_repo
from server.tracker.app import registry_sources
from server.tracker.app import sources as tracker_sources
from server.transport import mcp_auth, mcp_call
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

HOME, OTHER = "home", "other"
CLOSED, RESTRICTED = "code-closed", "code-restricted"  # repositories no claim or grant opens


def _person(**fields: Any) -> AuthInfo:
    # A sign-in's claim names only the person's own namespaces.
    return principal(
        Role.PLATFORM_ADMIN, org=HOME, namespaces=("personal",), service_account=False, **fields
    )


WIELDS = {
    "operator token": principal(Role.PLATFORM_ADMIN, org=HOME, namespaces=("*",), subject="sa:ops"),
    "password sign-in": _person(),
    "first-party session": _person(session_id="family-1", first_party=True),
}
HOLDS_ONLY = {
    "third-party session": _person(session_id="family-1"),
    "impersonated subject": _person(impersonated_by="sa:gateway"),
    "scoped token": _person(ns_roles=(("personal", "admin"),)),
    # The gate refuses it at the four gate rows on its creator's live account and grants,
    # which top at admin, whatever role it holds (`_check_creator`, `_check_delegated`).
    # Its other rows read the token's role.
    "delegated token": _person(creator="ops@example.com", parents=("parent-token",)),
}


async def _passes(check: Awaitable[Any]) -> bool:
    try:
        await check
    except (PermissionError, AuthInsufficientError, IdentityIncompleteError):
        return False
    return True


async def _admits_as(auth: AuthInfo, check: Callable[[], None]) -> bool:
    with acting_as(auth):
        try:
            check()
        except AuthInsufficientError:
            return False
    return True


async def _no_collection_filter(auth: AuthInfo) -> bool:
    with acting_as(auth):
        return await context.collection_clause(OTHER) == ("", {})


async def _ok(value: Any) -> Any:
    return value


_ASSIGNED = SimpleNamespace(name="drive", registrant_subject="someone-else@example.com")
_SHARED = SimpleNamespace(
    kind="drive", credential_mode="shared", worker_history=None, org=HOME, namespace="team"
)

# Each check that admits `platform_admin`, asked for another org where it names one. The
# gate's repository reads are asked in the token's own org, where no org check refuses
# first; the restricted verdict, which checks no provisioning, in another org.
SITES: dict[str, Callable[[AuthInfo], Awaitable[bool | None]]] = {
    "has_role platform_admin": lambda a: _ok(a.has_role(Role.PLATFORM_ADMIN)),
    "has_role org_admin": lambda a: _ok(a.has_role(Role.ORG_ADMIN)),
    "may_act_in_org": lambda a: _ok(authz.may_act_in_org(a, OTHER)),
    "gate, op naming no namespace": lambda a: _passes(
        authz.check_authorized(a, Role.PLATFORM_ADMIN, OTHER, None)
    ),
    "gate, org-admin op in its own org": lambda a: _passes(
        authz.check_authorized(a, Role.ORG_ADMIN, HOME, None)
    ),
    "gate, closed repository read": lambda a: _passes(
        authz.check_authorized(a, Role.VIEWER, HOME, CLOSED)
    ),
    "gate, restricted repository read": lambda a: _passes(
        authz.check_authorized(a, Role.VIEWER, HOME, RESTRICTED)
    ),
    "restricted verdict, another org's repository": lambda a: authz.restricted_verdict(
        a, Role.VIEWER, OTHER, RESTRICTED
    ),
    "org-wide rollup": lambda a: _ok(context.reads_every_namespace(a, OTHER)),
    "collection gate": lambda a: _passes(sharing.check(a, Role.ADMIN, OTHER, "col-team")),
    "collection filter": _no_collection_filter,
    "erasure org-wide view": lambda a: _ok(authz.org_wide_admin(a, OTHER)),
    "erasure of a mirror": lambda a: _ok(authz.is_platform_admin(a)),
    "global blacklist pattern": lambda a: _admits_as(
        a, lambda: blacklist._require_scope_authority("global", "add")
    ),
    "repository self-service": lambda a: _ok(repo_admin._is_platform_admin(a)),
    "assigned source removal": lambda a: _admits_as(
        a, lambda: sources._require_registrant_or_operator(_ASSIGNED)
    ),
    "cell placement": lambda a: _ok(not tenancy.scoped_to(a, HOME)),
}


@pytest.fixture
def repository(monkeypatch: pytest.MonkeyPatch) -> None:
    def entry(org: str, namespace: str, classification: str = "standard") -> Any:
        return repo_config(
            org=org,
            namespace=namespace,
            repo=f"example/{namespace}",
            classification=classification,
            org_readable=False,
        )

    entries = {
        (HOME, CLOSED): entry(HOME, CLOSED),
        (HOME, RESTRICTED): entry(HOME, RESTRICTED, "restricted"),
        (OTHER, RESTRICTED): entry(OTHER, RESTRICTED, "restricted"),
    }
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: entries.get((org, ns)))
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries.values()))
    monkeypatch.setattr(classification, "restricted_set", AsyncMock(return_value=frozenset()))
    monkeypatch.setitem(classification._closed, HOME, frozenset())  # no row's rule is closed


@pytest.mark.parametrize("site", list(SITES))
@pytest.mark.parametrize("token", list(WIELDS))
async def test_a_token_wielding_the_role_passes_every_check(
    repository: None, site: str, token: str
) -> None:
    assert await SITES[site](WIELDS[token])


@pytest.mark.parametrize("site", list(SITES))
@pytest.mark.parametrize("token", list(HOLDS_ONLY))
async def test_a_token_only_holding_the_role_passes_none(
    repository: None, site: str, token: str
) -> None:
    assert not await SITES[site](HOLDS_ONLY[token])


@pytest.mark.parametrize("token", list(HOLDS_ONLY))
def test_a_role_held_without_authority_counts_as_writer(token: str) -> None:
    auth = HOLDS_ONLY[token]
    assert auth.roles == (Role.PLATFORM_ADMIN,)  # the claim as minted
    assert auth.wielded_roles == (Role.WRITER,)
    assert auth.has_role(Role.WRITER) and not auth.has_role(Role.ADMIN)


async def test_a_third_party_session_keeps_its_claim_at_writer() -> None:
    """The person's own namespaces stay theirs to read and write; admin there comes from
    the owner's grant, as for any other person's session."""
    session = HOLDS_ONLY["third-party session"]
    await authz.check_authorized(session, Role.WRITER, HOME, "personal")
    assert not await _passes(authz.check_authorized(session, Role.ADMIN, HOME, "personal"))


class _Restricted:
    """Classifies the person's own namespace restricted."""

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace == "personal"


async def _top_k_ceiling(auth: AuthInfo) -> int:
    asked = MemorySearchInput(org=HOME, namespace="personal", agent="*", query="q", top_k=500)
    with acting_as(auth):
        return (await _apply_top_k_ceiling(asked))[1]


async def _restricted_admin(auth: AuthInfo) -> bool:
    grants = GrantMap(ranks={"personal": grant_rank("admin")})  # the grant factor passes
    return await _passes(authz._check_restricted(auth, Role.ADMIN, HOME, "personal", grants))


# Each check that reads the token's own role rather than asking `has_role`, asked on the
# namespace the token's claim names.
ROLE_READERS: dict[str, Callable[[AuthInfo], Awaitable[Any]]] = {
    "delegation ceiling": lambda a: _ok(delegation.ceiling_role(a, HOME, "personal")),
    "search top_k ceiling": _top_k_ceiling,
    "restricted own-role factor": _restricted_admin,
    "collection claim limit": lambda a: _ok(sharing._claim_ceiling(a, HOME, "personal")),
}


@pytest.fixture
def role_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(directory_module, "_directory", _Restricted())
    monkeypatch.setattr(settings, "restricted_serve", True)
    monkeypatch.setattr(settings, "memory_search_top_k_ceiling_viewer", 10)
    monkeypatch.setattr(settings, "memory_search_top_k_ceiling_writer", 30)

    async def creator_role(org: str, namespace: str, creator: str) -> Role:
        return Role.ADMIN  # a creator who caps nothing: the token's own role decides

    monkeypatch.setattr(delegation, "creator_role", creator_role)


@pytest.mark.parametrize("site", list(ROLE_READERS))
@pytest.mark.parametrize("token", list(HOLDS_ONLY))
async def test_a_check_reading_the_tokens_own_role_reads_writer(
    role_readers: None, site: str, token: str
) -> None:
    """A token only holding `platform_admin` gets what the same token minted with writer
    gets: a delegation ceiling of writer, the writer's `top_k` ceiling, no admin through
    the restricted gate's own-role factor and a writer's collection claim limit."""
    auth = HOLDS_ONLY[token]
    as_writer = replace(auth, roles=(Role.WRITER,))
    assert await ROLE_READERS[site](auth) == await ROLE_READERS[site](as_writer)


async def test_a_refusal_says_why_a_held_platform_admin_does_not_count(
    repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/v1/whoami` lists the role as minted, so a refusal says why it counts as writer,
    beside a grant below the role too: its own sign-in would be admitted."""

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        return Role.WRITER if namespace == "granted" else None

    async def _cap(auth: AuthInfo, org: str, namespace: str) -> int | None:
        return grant_rank("writer") if namespace == "personal" else None

    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    monkeypatch.setattr(authz, "claim_cap", _cap)
    session = HOLDS_ONLY["third-party session"]
    gate = {  # the role refusal, the refusal of another org, a namespace it does not cover
        "role": (Role.PLATFORM_ADMIN, HOME, None, "role PLATFORM_ADMIN required"),
        "org": (Role.PLATFORM_ADMIN, OTHER, None, "token is for another org"),
        "namespace": (Role.VIEWER, HOME, "team", "(JWT namespaces + no grant)"),
        # a writer grant on a namespace the claim does not cover, and one that caps the claim
        "grant below the role": (
            Role.ADMIN,
            HOME,
            "granted",
            "through a grant, which does not allow ADMIN",
        ),
        "capped claim": (Role.ADMIN, HOME, "personal", "goes no further than the grant held there"),
    }
    for role, org, namespace, said in gate.values():
        with pytest.raises(PermissionError) as refused:
            await authz.check_authorized(session, role, org, namespace)
        assert said in str(refused.value)
        assert str(refused.value).count(authz.UNWIELDED_NOTE) == 1, str(refused.value)
        assert str(refused.value).endswith(f". {authz.UNWIELDED_NOTE}")
    # The note's remedy holds: the same principal's own sign-in passes where a grant caps
    # the claim below the role, and beside a grant below it.
    for case in ("capped claim", "grant below the role"):
        await authz.check_authorized(WIELDS["first-party session"], *gate[case][:3])
    # Platform reach gives no write on a repository, so a write's refusal there names only
    # the maintainers' grant; a read, which the role wielded admits, keeps the note.
    for role, noted in ((Role.VIEWER, True), (Role.WRITER, False)):
        with pytest.raises(PermissionError) as refused:
            await authz.check_authorized(session, role, HOME, CLOSED)
        assert "This is a repository namespace" in str(refused.value)
        assert (authz.UNWIELDED_NOTE in str(refused.value)) is noted, str(refused.value)
    # A claim that covers the repository leaves only the role short, so the role wielded
    # admits even an admin call there: a trusted caller acting for a subject is told so,
    # and the operator token's own call passes.
    acting = principal(
        Role.PLATFORM_ADMIN, org=HOME, namespaces=("*",), subject="alice", impersonated_by="sa:gw"
    )
    with pytest.raises(PermissionError) as refused:
        await authz.check_authorized(acting, Role.ADMIN, HOME, CLOSED)
    assert "role ADMIN required; principal has ['WRITER']" in str(refused.value)
    assert str(refused.value).count(authz.UNWIELDED_NOTE) == 1, str(refused.value)
    assert isinstance(refused.value, authz.UnwieldedRefusal)
    await authz.check_authorized(WIELDS["operator token"], Role.ADMIN, HOME, CLOSED)


def test_the_note_is_one_rule(repository: None) -> None:
    """`authz.wielding_admits` decides every refusal's note: a token holding the role
    without wielding it, where the role wielded would admit the call, and on a namespace
    whose kind the caller may not learn, only on a read."""
    session = HOLDS_ONLY["third-party session"]
    admits = authz.wielding_admits
    for auth in (*WIELDS.values(), replace(session, roles=(Role.WRITER,)), None):
        assert not admits(auth)
        assert not admits(auth, Role.VIEWER, HOME, "team", covered=True)
    # The role alone decides, or the refusing check found the claim covers the namespace.
    assert admits(session)
    assert admits(session, Role.ADMIN, HOME, CLOSED, covered=True)
    # No tenant org, a mirror's or code store's name, a restricted namespace: never.
    for org in ("", "-", "*"):
        assert not admits(session, Role.VIEWER, org, "team", known=True)
    assert not admits(session, Role.VIEWER, HOME, "acl-" + "0" * 24)
    assert not admits(session, Role.VIEWER, HOME, "team", known=True, restricted=True)
    # A namespace whose kind the caller may not learn: a read's refusal only, whatever it is.
    for namespace in ("team", CLOSED, RESTRICTED):
        assert admits(session, Role.VIEWER, HOME, namespace)
        assert not admits(session, Role.WRITER, HOME, namespace)
    # Known: platform reach, or a repository's read; a restricted one's gate decides.
    for role, namespace, noted in (
        (Role.VIEWER, "team", True),
        (Role.ADMIN, "team", True),
        (Role.VIEWER, CLOSED, True),
        (Role.WRITER, CLOSED, False),
        (Role.WRITER, RESTRICTED, False),
    ):
        assert admits(session, role, HOME, namespace, known=True) is noted, (role, namespace)
    # Outside the token's `ns_write` claim, reach gives no write.
    narrow = replace(session, write_namespaces=("personal",))
    assert not admits(narrow, Role.WRITER, HOME, "team", known=True)
    assert admits(narrow, Role.VIEWER, HOME, "team", known=True)
    assert authz.unwielded_note("refused.", True, None) == f"refused. {authz.UNWIELDED_NOTE}"
    assert authz.unwielded_note("refused.", False, None) == "refused."


async def test_a_write_on_a_repository_it_reads_gets_no_note_on_either_transport(
    repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Platform reach gives no write on a repository, so a reader's write there is told the
    maintainers' grant alone, over MCP as over HTTP. On a namespace it reads where the
    role wielded writes, both say why it counts as writer."""

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        return Role.VIEWER

    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    session = HOLDS_ONLY["third-party session"]
    for op, namespace, noted in (
        (OPERATIONS_BY_NAME["code.refresh"], CLOSED, False),
        (OPERATIONS_BY_NAME["tracker.source.set_mapping"], "tracker-team", True),
    ):
        assert op.required_role == Role.WRITER
        await authz.check_authorized(session, Role.VIEWER, HOME, namespace)  # it reads
        with pytest.raises(PermissionError) as refused:  # the gate's answer, as HTTP gives it
            await authz.check_authorized(session, op.required_role, HOME, namespace)
        assert (authz.UNWIELDED_NOTE in str(refused.value)) is noted, str(refused.value)
        result = await mcp_call.forbidden_result(op, refused.value, session, HOME, namespace)
        assert (authz.UNWIELDED_NOTE in result["structuredContent"]["error"]) is noted


async def test_an_index_it_cannot_read_is_refused_as_a_missing_one_over_mcp(
    repository: None,
) -> None:
    """A restricted repository and a name that does not exist get one answer, the read's
    note from the token alone and none above it, so the note tells neither apart."""
    session = HOLDS_ONLY["third-party session"]
    for op in (OPERATIONS_BY_NAME["code.search"], OPERATIONS_BY_NAME["code.refresh"]):
        answers = []
        for namespace in (RESTRICTED, "code-missing"):
            with pytest.raises(PermissionError) as refused:
                await authz.check_authorized(session, op.required_role, HOME, namespace)
            result = await mcp_call.forbidden_result(op, refused.value, session, HOME, namespace)
            answers.append(json.dumps(result).replace(namespace, "<namespace>"))
        assert answers[0] == answers[1], answers
        noted = op.required_role == Role.VIEWER
        assert (authz.UNWIELDED_NOTE in answers[0]) is noted, answers[0]


async def test_the_screens_note_tells_no_index_it_cannot_read_from_a_missing_name(
    repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The screen refuses a call naming an index the caller cannot read before the op's
    gate. Its note adds nothing that tells that index from a name that does not exist: it
    is the read's, from the token alone, and none above a read. While a self-service
    registry is unread every name is refused as given, so the three answers are one; once
    it is read, or with self-service off, a missing name is UNKNOWN_NAMESPACE to a write
    and a repository no index holds to a read (no configured name is near it and the
    client here names no repository of its own, so it is offered no other one), and so is
    the restricted repository, which the listings keep from the caller (it has no
    directory row), while the closed one is refused on its name."""
    from server.identity.app import registration

    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(registration, "namespace_row", AsyncMock(return_value=None))
    session = HOLDS_ONLY["third-party session"]

    async def screened(tool: str, namespace: str) -> dict[str, Any]:
        call = {
            "id": 1,
            "params": {"name": tool, "arguments": {"org": HOME, "namespace": namespace}},
        }
        answer = await mcp_auth._screen_tool_call(call, session)
        assert answer is not None, namespace
        return dict(json.loads(json.dumps(answer).replace(namespace, "<namespace>")))

    for self_service, loaded in ((True, False), (True, True), (False, False)):
        monkeypatch.setattr(settings, "code_self_service_enabled", self_service)
        monkeypatch.setattr(repos, "_registry_loaded", loaded)
        for op in (OPERATIONS_BY_NAME["code.search"], OPERATIONS_BY_NAME["code.refresh"]):
            closed, restricted, missing = [
                await screened(op.mcp_tool_name, ns) for ns in (CLOSED, RESTRICTED, "code-missing")
            ]
            said = closed["result"]["structuredContent"]
            assert said["code"] == "AUTH_INSUFFICIENT"
            assert (authz.UNWIELDED_NOTE in said["error"]) is (op.required_role == Role.VIEWER)
            assert restricted == missing, (restricted, missing)
            if repos.registry_unread():
                assert missing == closed, (missing, closed)
                continue
            unknown = missing["result"]["structuredContent"]
            if op.read_only:
                assert unknown["abstain_code"] == "repo_not_indexed", unknown
            else:
                assert unknown["code"] == "UNKNOWN_NAMESPACE", unknown
            assert authz.UNWIELDED_NOTE not in json.dumps(unknown)


async def test_a_poster_refusal_says_why_only_where_the_wielded_role_writes(
    repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write on the owner namespace admits a poster the inbox's list leaves out: the role
    wielded gives it on a standard namespace, never on a repository."""
    monkeypatch.setattr(authz, "check_authorized", _gate_admitting())
    writer = replace(WIELDS["password sign-in"], roles=(Role.WRITER,))
    for namespace, noted in (("team", True), (CLOSED, False)):
        inbox: Any = {"org": HOME, "owner_namespace": namespace, "inbox": "i", "posters": []}

        def post(a: AuthInfo, inbox: Any = inbox) -> Awaitable[None]:
            return trust._require_poster(inbox, a.subject, "-")

        for auth in HOLDS_ONLY.values():
            said = await _refusal(auth, post)
            assert said.endswith(f". {authz.UNWIELDED_NOTE}") is noted, (namespace, said)
        assert authz.UNWIELDED_NOTE not in await _refusal(writer, post)


async def test_the_restricted_gate_says_why_a_held_platform_admin_does_not_count(
    role_readers: None,
) -> None:
    """The restricted gate's one refusal names nothing about the namespace or why. On a
    namespace the claim names, refused on the token's own role where its direct grant
    passes, the note says why the held role counts as writer."""
    grants = GrantMap(ranks={"personal": grant_rank("admin")})  # the grant factor passes
    refused_on_its_own_role = ("third-party session", "impersonated subject", "delegated token")
    writer = replace(WIELDS["password sign-in"], roles=(Role.WRITER,))
    for auth in (*(HOLDS_ONLY[t] for t in refused_on_its_own_role), writer):
        with pytest.raises(PermissionError) as refused:
            await authz._check_restricted(auth, Role.ADMIN, HOME, "personal", grants)
        assert str(refused.value).endswith(f". {authz.UNWIELDED_NOTE}") is (auth is not writer)


class _RestrictedRepository(_Restricted):
    """`_Restricted`, with RESTRICTED a configured repository."""

    def code_entry(self, org: str, namespace: str) -> object | None:
        return object() if namespace == RESTRICTED else None


async def test_the_restricted_gate_says_why_only_where_the_wielded_role_passes(
    role_readers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restricted namespace the claim does not name refuses a token wielding the role
    too, so its refusal gives no note; a restricted repository, which a wielding token
    reads on its own authority, does."""
    monkeypatch.setattr(directory_module, "_directory", _RestrictedRepository())
    for auth in HOLDS_ONLY.values():
        with pytest.raises(PermissionError) as unnamed:
            await authz._check_restricted(auth, Role.VIEWER, HOME, "hr")
        assert authz.UNWIELDED_NOTE not in str(unnamed.value)
        with pytest.raises(PermissionError) as repository_read:
            await authz._check_restricted(auth, Role.VIEWER, HOME, RESTRICTED)
        assert str(repository_read.value).endswith(f". {authz.UNWIELDED_NOTE}")
    with pytest.raises(PermissionError):
        await authz._check_restricted(WIELDS["password sign-in"], Role.VIEWER, HOME, "hr")
    # Refused on its own role, a token gets the note only where its direct grant then
    # admits: an admin grant on an admin check, not a writer grant, and never on a role
    # above admin, which no grant reaches.
    refused_on_its_own_role = ("third-party session", "impersonated subject", "delegated token")
    for grant, required, noted in (
        (Role.ADMIN, Role.ADMIN, True),
        (Role.WRITER, Role.ADMIN, False),
        (Role.ADMIN, Role.PLATFORM_ADMIN, False),
    ):
        monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=grant))
        for token in refused_on_its_own_role:
            with pytest.raises(PermissionError) as own_role:
                await authz._check_restricted(HOLDS_ONLY[token], required, HOME, "personal")
            assert str(own_role.value).endswith(f". {authz.UNWIELDED_NOTE}") is noted

    # The refusal stands whatever the grant says, so a grant read that fails only leaves
    # the note out and marks nothing unverified.
    async def unread_grant(*_a: Any) -> None:
        fail_closed.note_unreadable()

    monkeypatch.setattr(authz, "grant_role_for", unread_grant)
    with pytest.raises(PermissionError) as unread:
        await authz._check_restricted(
            HOLDS_ONLY["third-party session"], Role.ADMIN, HOME, "personal"
        )
    assert authz.UNWIELDED_NOTE not in str(unread.value)
    assert not getattr(unread.value, "unverified", False)
    # A restricted namespace's update answers as the gate does: on the own-role factor
    # with the note, on a namespace the claim does not name without it.
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=Role.ADMIN))
    for token in refused_on_its_own_role:
        auth = HOLDS_ONLY[token]
        for namespace, noted in (("personal", True), ("hr", False)):
            update = namespace_app.require_admin_of_existing(
                {"classification": "restricted"}, HOME, namespace, auth.subject, visibility=None
            )
            assert (await _refusal(auth, lambda a, u=update: u)).endswith(
                f". {authz.UNWIELDED_NOTE}"
            ) is noted


def _erasure(scope_type: str, scope_value: str) -> Awaitable[Any]:
    asked = ErasureRequestInput(
        org=HOME, scope_type=scope_type, scope_value=scope_value, requester="ops@example.com"
    )
    return erasure.handle_erasure_request(asked)


def _export(scope_type: str, scope_value: str) -> Awaitable[Any]:
    asked = ErasureExportInput(
        org=HOME, scope_type=scope_type, scope_value=scope_value, requester="ops@example.com"
    )
    return erasure.handle_erasure_export(asked)


# The request a preview of "team" builds for one person, and the row its record keeps of
# them.
_PERSON_REQUEST = json.dumps(
    {
        "preview_id": "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10",
        "namespaces": ["team"],
        "identifiers": {"emails": ["ana@example.com"]},
    }
)
_PERSON_ROW = speaker_added.PersonRecord(
    at=datetime(2026, 1, 1),
    digest="",
    person=HashedPerson.of_clear(HOME, ClearPerson.of(["ana@example.com"], [], [])),
    forms={},
    parts={},
)


async def _per_user_page(auth: AuthInfo) -> Any:
    """erasure.export's next page of a per-user section of a person's export, asked by
    `auth` as an admin of the namespace the preview searched, with a cursor of that
    section built here and bound to its subject. The refusal comes before the cursor's
    position is read, so the position is empty."""
    asked = ErasureExportInput(
        org=HOME, scope_type="speaker", scope_value=_PERSON_REQUEST, requester="ops@example.com"
    )
    scope = export_pages.cursor_scope(
        auth.subject,
        asked.org,
        asked.scope_type,
        asked.scope_value,
        asked.requester,
        asked.section_limit,
        asked.include_tombstoned,
    )
    issued = int(time.time())
    at = export_pages.Cursor(
        export_pages.USER_SECTIONS[0], {}, datetime.fromtimestamp(issued, UTC), issued, ("u-1",)
    )
    page = asked.model_copy(update={"cursor": export_pages.encode(scope, at)})
    with (
        patch.object(authz, "row_in_scope", AsyncMock(return_value=True)),
        patch.object(speaker_items, "preview_markers", AsyncMock(return_value={"team"})),
        patch.object(speaker_added, "person_record", AsyncMock(return_value=_PERSON_ROW)),
    ):
        return await erasure.handle_erasure_export(page)


async def _auth_on(call: Callable[[], Any]) -> Any:
    """`call` on a server with auth on, where a bearer header verifies as the current
    principal."""
    with (
        patch.object(type(settings), "auth_actually_required", lambda self: True),
        patch("server.auth.bearer.verify_bearer_header", AsyncMock(side_effect=_bearer)),
    ):
        made = call()
        return await made if inspect.isawaitable(made) else made


async def _bearer(header: str | None) -> AuthInfo | None:
    return context.current_auth()


def _bearer_request() -> Request:
    """A request with a bearer header, routed to no endpoint, so no gate reads a settings
    body."""
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"authorization", b"Bearer t")],
        }
    )


def _cross_promote(from_namespace: str) -> Awaitable[Any]:
    asked = MemoryCrossPromoteInput(
        from_org=HOME, from_namespace=from_namespace, from_memory_id="m-1", to_namespace="personal"
    )
    return copy_ops.handle_memory_cross_promote(asked)


async def _set_logging(namespace: str) -> None:
    """conversation.set_logging's check on `namespace`, registered to someone else, on a
    server with sign-in on."""
    row = {"active": True, "owner_email": "someone-else@example.com"}
    with patch.object(
        conversation_logging.namespaces_repo, "fetch_row", AsyncMock(return_value=row)
    ):
        await _auth_on(lambda: conversation_logging.check_may_set_logging(HOME, namespace))


async def _delete_session(namespace: str) -> None:
    """conversation.delete's check on a session of `namespace` the caller wrote part of."""
    writers = AsyncMock(return_value={(namespace, "s"): {"me", ""}})
    with (
        patch.object(conversations.session_lexical, "session_writers", writers),
        patch.object(conversations, "my_writer_list", AsyncMock(return_value=("me",))),
    ):
        await conversations._authorize_session_delete(HOME, namespace, "s", "me")


def _copy(from_namespace: str, to_namespace: str) -> Awaitable[Any]:
    asked = MemoryCopyToInput(
        from_org=HOME, from_namespace=from_namespace, memory_key="k", to_namespace=to_namespace
    )
    return copy_ops.handle_memory_copy_to(asked)


# A repository group of a namespace the caller reads and one it may only request.
_GROUP = GroupRecord(
    org=HOME,
    repo_group="checkout",
    members=("personal", "team"),
    description="",
    created_at=datetime(2026, 1, 1),
    updated_at=datetime(2026, 1, 1),
    is_deleted=False,
    version=1,
)


async def _group_read() -> Any:
    gates = {"personal": True, "team": False}
    with (
        patch.object(groups, "resolve", AsyncMock(return_value=_GROUP)),
        patch("server.code.app.repos.listing_gates", AsyncMock(return_value=gates)),
    ):
        return await groups.authorize(HOME, "checkout", op="code.search")


async def _group_edit(namespace: str) -> Any:
    with patch.object(repo_groups, "listing_gates", AsyncMock(return_value={namespace: True})):
        return await repo_groups._require_admin(
            "code.repo_group.set", HOME, "checkout", [namespace]
        )


# The copy rule every read of `copy_rules.repo` finds, someone else's, reading "team".
_RULE = {
    "owner": "someone-else@example.com",
    "tombstoned_at": None,
    "from_namespace": "team",
    "conditions": CopyRuleConditions(pinned=True).model_dump_json(exclude_none=True),
}

# Each refusal outside the gate that turns on the role, made as the current principal.
NOTED: dict[str, Callable[[AuthInfo], Any]] = {
    "global blacklist pattern": lambda a: blacklist._require_scope_authority("global", "add"),
    "erasure of a mirror": lambda a: _erasure("namespace", "acl-" + "0" * 24),
    "erasure of a namespace list": lambda a: _erasure("namespace_list", '["team-a", "team-b"]'),
    "export of a user": lambda a: _export("user_id", "u-1"),
    "export of a namespace list": lambda a: _export("namespace_list", '["team-a", "team-b"]'),
    "export of a person, a per-user section": _per_user_page,
    "collection gate": lambda a: sharing.check(a, Role.ADMIN, OTHER, "col-team"),
    "assigned source removal": lambda a: sources._require_registrant_or_operator(_ASSIGNED),
    "self-service repository rule": lambda a: repo_admin._require_platform_admin(),
    "coverage watch": lambda a: coverage_watch._authorize(HOME, "team", "inbox-1"),
    "code search fan-out": lambda a: search_fanout.authorize(HOME, ["personal", "team"]),
    "repository group read": lambda a: _group_read(),
    "procedure fork": lambda a: procedure_evolve._assert_can_read_namespace(HOME, "team"),
    "git proxy identity": lambda a: repo_admin._require_git_proxy_admin(
        "proxy-1", repo_admin._NAMES_GIT_PROXY_IDENTITY
    ),
    "watch of another org": lambda a: watch_routes._resolve_key(OTHER, "", False, "", a),
    "admin route in another org": lambda a: admin_routes.admit_org(a, OTHER, "list bots"),
    "admin route acting in another org": lambda a: admin_routes.refuse_foreign_org(
        a, OTHER, "list bots"
    ),
    "owner report": lambda a: exposure.handle_memory_owner_report(
        MemoryOwnerReportInput(org=HOME, namespace="team", user_id="u-1")
    ),
    "admin endpoint": lambda a: _auth_on(
        lambda: admin_routes._verified_admin(_bearer_request(), Role.PLATFORM_ADMIN)
    ),
    "instance transfer": lambda a: _auth_on(instance_transfers._admin),
    "org administration": lambda a: _auth_on(org_admin._admin),
    "deployment status": lambda a: _auth_on(
        lambda: deployment_status.handle_deployment_status(DeploymentStatusInput())
    ),
    "usage month": lambda a: _auth_on(
        lambda: usage.handle_usage_month(UsageMonthInput(month="2026-03"))
    ),
    "mirror purges in the audit log": lambda a: _auth_on(
        lambda: audit_app._check_mirror_purges(
            AuditListInput(org=HOME, namespace="team", mirror_purges=True)
        )
    ),
    "memory copy, the source": lambda a: _copy("team", "personal"),
    "copy rule save": lambda a: copy_rules.handle_copy_rule_set(
        MemoryCopyRuleSetInput(
            org=HOME,
            namespace="personal",
            rule_id="r",
            from_namespace="team",
            conditions=CopyRuleConditions(pinned=True),
        )
    ),
    "copy rule run": lambda a: copy_rules.handle_copy_rule_run(
        MemoryCopyRuleRunInput(org=HOME, namespace="personal", rule_id="r")
    ),
}


def _inbox(namespace: str) -> Any:
    return {"org": HOME, "owner_namespace": namespace, "inbox": "i", "posters": []}


# Each refusal outside the gate of a call above viewer on a namespace: what the namespace
# is decides its note, so it has one only where the caller reads the namespace.
NOTED_WHERE_READ: dict[str, Callable[[AuthInfo, str], Any]] = {
    "namespace update": lambda a, ns: namespace_app.require_admin_of_existing(
        {"classification": "standard"}, HOME, ns, a.subject, visibility=None
    ),
    "shared source sync": lambda a, ns: sources._require_syncable(
        SimpleNamespace(**{**vars(_SHARED), "namespace": ns})
    ),
    "inbox admin side": lambda a, ns: tasks_common._require_admin_side(HOME, ns),
    "inbox owner side": lambda a, ns: tasks_common._require_owner_side(HOME, ns),
    "inbox poster": lambda a, ns: trust._require_poster(_inbox(ns), a.subject, "-"),
    "tracker source rotation": lambda a, ns: tracker_sources._authority(HOME, ns, "every"),
    "memory verify": lambda a, ns: verify.handle_memory_verify(
        MemoryVerifyInput(org=HOME, namespace=ns, memory_key="k")
    ),
    "cross-promotion": lambda a, ns: _cross_promote(ns),
    "memory copy, the target": lambda a, ns: _copy("personal", ns),
    "copy rule deletion": lambda a, ns: copy_rules.handle_copy_rule_delete(
        MemoryCopyRuleDeleteInput(org=HOME, namespace=ns, rule_id="r")
    ),
    # An inbox is named for its owner namespace here (`off_gate`).
    "coverage watch, the owner": lambda a, ns: coverage_watch._authorize(HOME, "personal", ns),
    "inbox watch": lambda a, ns: watch_routes._resolve_key(HOME, ns, False, "", a),
    "recording switch": lambda a, ns: _set_logging(ns),
    "repository group edit": lambda a, ns: _group_edit(ns),
    "part-written session delete": lambda a, ns: _delete_session(ns),
    "source card update": lambda a, ns: catalog_admin._require_card_admin(HOME, ns),
}
# A caller that cannot read an inbox's owner namespace is told no inbox is there.
_INBOX_UNSEEN = frozenset({"inbox poster", "coverage watch, the owner", "inbox watch"})


def _gate_admitting(*, unread: str = "") -> Callable[..., Awaitable[None]]:
    """A gate that refuses every call above viewer, and a read of `unread`."""

    async def check(
        auth: Any, required_role: Role, org: Any = None, namespace: Any = None, **_k: Any
    ) -> None:
        if required_role.value > Role.VIEWER.value or namespace == unread:
            raise PermissionError("refused")

    return check


@pytest.fixture
def off_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    # No grant anywhere, read without failing: each refusal is the role's.
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    # A self-service tracker source over the one namespace its name is.
    monkeypatch.setattr(registry_sources, "refresh_db_sources", AsyncMock())
    monkeypatch.setattr(
        registry_sources, "find", lambda org, name: SimpleNamespace(namespaces={name: {}})
    )
    monkeypatch.setattr("server.tracker.domain.sources.key_for", lambda org, name: f"{org}/{name}")
    monkeypatch.setattr("server.tracker.domain.sources.source_origin", lambda key: "registry")
    # Every replica serves copy rules, a claim is always free and every rule read finds
    # `_RULE`; an inbox's owner namespace is its name.
    monkeypatch.setattr(copy_rules, "fleet_at", AsyncMock(return_value=True))
    monkeypatch.setattr(copy_rules.repo, "find", AsyncMock(return_value=_RULE))
    monkeypatch.setattr(
        copy_rules.leases, "holding", lambda *_a, **_k: contextlib.nullcontext(True)
    )

    async def inbox(org: str, name: str, **_k: Any) -> dict[str, Any]:
        return {"org": org, "inbox": name, "owner_namespace": name}

    monkeypatch.setattr(inboxes, "fetch_inbox", inbox)
    monkeypatch.setattr(tasks_repo, "fetch_inbox_row", inbox)


async def _refusal(auth: AuthInfo, check: Callable[[AuthInfo], Any]) -> str:
    with acting_as(auth):
        try:
            made = check(auth)
            if inspect.isawaitable(made):
                made = await made
        except PermissionError as refused:  # AuthInsufficientError included
            return str(getattr(refused, "message", refused))
        except HTTPException as refused:
            assert refused.status_code == 403
            return str(refused.detail["message"])
    if isinstance(made, dict):  # an MCP tool result, or the JSON-RPC answer holding one
        result = made.get("result", made)
        assert result["isError"], result
        return str(result["structuredContent"]["error"])
    raise AssertionError("admitted")


@pytest.mark.parametrize("site", list(NOTED))
async def test_a_refusal_off_the_gate_says_why_a_held_platform_admin_does_not_count(
    off_gate: None, site: str
) -> None:
    for auth in HOLDS_ONLY.values():
        assert (await _refusal(auth, NOTED[site])).endswith(f". {authz.UNWIELDED_NOTE}")
    writer = replace(WIELDS["password sign-in"], roles=(Role.WRITER,))
    assert authz.UNWIELDED_NOTE not in await _refusal(writer, NOTED[site])


@pytest.mark.parametrize("site", list(NOTED_WHERE_READ))
async def test_a_refusal_above_a_read_says_why_only_where_the_caller_reads(
    off_gate: None, repository: None, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """On a namespace it reads, the note goes where the role wielded would admit the call:
    a standard namespace, not a repository. On one it cannot read, what the namespace is
    stays unsaid, so there is no note."""
    writer = replace(WIELDS["password sign-in"], roles=(Role.WRITER,))
    for namespace, reads, noted in (
        ("team", True, True),
        (CLOSED, True, False),
        ("team", False, False),
    ):
        if not reads and site in _INBOX_UNSEEN:
            continue
        unread = "" if reads else namespace
        monkeypatch.setattr(authz, "check_authorized", _gate_admitting(unread=unread))

        def refuse(a: AuthInfo, ns: str = namespace) -> Any:
            return NOTED_WHERE_READ[site](a, ns)

        for auth in HOLDS_ONLY.values():
            said = await _refusal(auth, refuse)
            assert said.endswith(f". {authz.UNWIELDED_NOTE}") is noted, (namespace, reads, said)
        assert authz.UNWIELDED_NOTE not in await _refusal(writer, refuse)


async def _cut_by_the_audience(auth: AuthInfo) -> None:
    """The gate's audience step on "team", which the caller reads and the request's
    audience does not."""
    from server.auth import reach as request_reach

    async def reads_nothing(org: str, audience: request_reach.Audience) -> frozenset[str]:
        return frozenset()

    group = request_reach.Audience("group", name="g", sent="group:g")
    with (
        patch.object(request_reach, "_namespaces", reads_nothing),
        request_reach.bound(request_reach.Reach(org=HOME, audience=group)),
    ):
        await authz._audience_step(auth, Role.VIEWER, HOME, "team")


# Every refusal that can say why a held platform_admin does not count, each made where the
# token is refused: those above a read on "shared", which a handler's check reads.
NOTE_SITES: dict[str, Callable[[AuthInfo], Any]] = {
    **NOTED,
    **{site: (lambda a, s=site: NOTED_WHERE_READ[s](a, "shared")) for site in NOTED_WHERE_READ},
    "gate, another org": lambda a: authz.check_authorized(a, Role.VIEWER, OTHER, "team"),
    "gate, a role no namespace binds": lambda a: authz.check_authorized(
        a, Role.PLATFORM_ADMIN, HOME, None
    ),
    "gate, a namespace": lambda a: authz.check_authorized(a, Role.WRITER, HOME, "team"),
    "gate, a repository": lambda a: authz.check_authorized(a, Role.VIEWER, HOME, CLOSED),
    "restricted gate": lambda a: authz._check_restricted(a, Role.ADMIN, HOME, "personal"),
    "trunk readers of a restricted branch": lambda a: repo_admin._require_inheritance_widening(
        HOME, "personal"
    ),
    "gate, a namespace the audience does not read": _cut_by_the_audience,
    "restricted namespace update": lambda a: namespace_app.require_admin_of_existing(
        {"classification": "restricted"}, HOME, "personal", a.subject, visibility=None
    ),
    "namespace restriction": lambda a: _auth_on(
        lambda: namespace_app.admit_restrict(
            NamespaceRegisterInput(
                org=HOME, namespace="personal", owner_email=a.subject, classification="restricted"
            ),
            {"kind": "memory"},
        )
    ),
    "index refusal over MCP, a read": lambda a: mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["code.search"], PermissionError("refused"), a, HOME, CLOSED
    ),
    "index refusal over MCP, a write": lambda a: mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["code.refresh"], PermissionError("refused"), a, HOME, CLOSED
    ),
    "index screen over MCP": lambda a: mcp_auth._not_accessible_result(
        "loom_code_grep", a, CLOSED, org=HOME
    ),
    "namespace screen over MCP": lambda a: mcp_auth._not_accessible_result(
        "loom_memory_get", a, "team", org=HOME
    ),
    "another org over MCP": lambda a: mcp_auth._screen_tool_call(
        {"id": 1, "params": {"name": "loom_memory_get", "arguments": {"org": OTHER}}}, a
    ),
}


@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize("site", list(NOTE_SITES))
async def test_every_refusal_asks_the_one_rule(
    off_gate: None, repository: None, monkeypatch: pytest.MonkeyPatch, site: str, answer: bool
) -> None:
    """Each refusal has the note exactly when `authz.wielding_admits` says so: no site
    decides it another way."""
    monkeypatch.setattr(authz, "wielding_admits", lambda *_a, **_k: answer)

    async def reach(org: str, namespace: str, required_role: Role = Role.VIEWER) -> bool:
        return required_role == Role.VIEWER and namespace != "team"

    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *_a, **_k: None)
    said = await _refusal(HOLDS_ONLY["third-party session"], NOTE_SITES[site])
    assert said.count(authz.UNWIELDED_NOTE) == int(answer), said


# Each function that decides whether a refusal says why a held platform_admin does not
# count, or calls a helper that does, and the NOTE_SITES entries that reach it.
NOTE_DECIDERS: dict[str, tuple[str, ...]] = {
    "server/auth/authz.py:_check_branch_claims": ("gate, a role no namespace binds",),
    "server/auth/authz.py:_check_provisioning": ("gate, another org",),
    "server/auth/authz.py:_check_restricted.refused": ("restricted gate",),
    "server/auth/authz.py:_claims_refusal": ("gate, a namespace", "gate, a repository"),
    "server/auth/authz.py:_missing_words": ("gate, a namespace the audience does not read",),
    "server/auth/authz.py:_refusal": ("gate, another org", "gate, a role no namespace binds"),
    "server/auth/authz.py:_refused": ("gate, a namespace", "gate, a repository"),
    "server/auth/authz.py:require_platform_admin": (
        "instance transfer",
        "org administration",
        "deployment status",
        "usage month",
        "mirror purges in the audit log",
    ),
    "server/auth/authz.py:scope_refusal": ("coverage watch", "memory copy, the target"),
    "server/auth/authz.py:wielding_admits_read": ("memory verify", "owner report"),
    "server/auth/sharing.py:check": ("collection gate",),
    "server/auth/sharing.py:missing": ("collection gate",),
    "server/auth/tenancy.py:refused_because": ("watch of another org",),
    "server/code/app/coverage_watch.py:_authorize": (
        "coverage watch",
        "coverage watch, the owner",
    ),
    "server/code/app/groups.py:authorize": ("repository group read",),
    "server/code/app/repo_admin.py:_inheritance_widening_refusal": (
        "trunk readers of a restricted branch",
    ),
    "server/code/app/repo_admin.py:_require_git_proxy_admin": ("git proxy identity",),
    "server/code/app/repo_admin.py:_require_platform_admin": ("self-service repository rule",),
    "server/code/app/repo_groups.py:_require_admin": ("repository group edit",),
    "server/code/app/search_fanout.py:authorize": ("code search fan-out",),
    "server/erasure/app/handlers.py:_export_sections": ("export of a person, a per-user section",),
    "server/erasure/app/handlers.py:_export_shown": (
        "export of a user",
        "export of a namespace list",
    ),
    "server/erasure/app/handlers.py:handle_erasure_request": (
        "erasure of a mirror",
        "erasure of a namespace list",
    ),
    "server/identity/app/conversation_logging.py:check_may_set_logging": ("recording switch",),
    "server/identity/app/deployment_status.py:handle_deployment_status": ("deployment status",),
    "server/knowledge/app/conversations.py:_authorize_session_delete": (
        "part-written session delete",
    ),
    "server/identity/app/instance_transfers.py:_admin": ("instance transfer",),
    "server/identity/app/orgs.py:_admin": ("org administration",),
    "server/insights/app/usage.py:handle_usage_month": ("usage month",),
    "server/insights/app/audit.py:_check_mirror_purges": ("mirror purges in the audit log",),
    "server/identity/app/namespace.py:admit_restrict": ("namespace restriction",),
    "server/identity/app/namespace.py:require_admin_of_existing": (
        "namespace update",
        "restricted namespace update",
    ),
    "server/identity/app/registration.py:not_admin_error": ("namespace update",),
    "server/insights/app/admin_routes.py:_verified_admin": ("admin endpoint",),
    "server/insights/app/admin_routes.py:refuse_foreign_org": (
        "admin route in another org",
        "admin route acting in another org",
    ),
    "server/knowledge/app/catalog_admin.py:_require_card_admin": ("source card update",),
    "server/knowledge/app/sources.py:_require_registrant_or_operator": ("assigned source removal",),
    "server/knowledge/app/sources.py:require_source_admin": ("shared source sync",),
    "server/memory/app/blacklist.py:_require_scope_authority": ("global blacklist pattern",),
    "server/memory/app/copy_ops.py:handle_memory_copy_to": (
        "memory copy, the source",
        "memory copy, the target",
    ),
    "server/memory/app/copy_ops.py:handle_memory_cross_promote": ("cross-promotion",),
    "server/memory/app/copy_rules.py:handle_copy_rule_delete": ("copy rule deletion",),
    "server/memory/app/copy_rules.py:handle_copy_rule_run": ("copy rule run",),
    "server/memory/app/copy_rules.py:handle_copy_rule_set": ("copy rule save",),
    "server/memory/app/exposure.py:handle_memory_owner_report": ("owner report",),
    "server/memory/app/procedure_evolve.py:_assert_can_read_namespace": ("procedure fork",),
    "server/memory/app/verify.py:handle_memory_verify": ("memory verify",),
    "server/tasks/app/common.py:_require_admin_side": ("inbox admin side",),
    "server/tasks/app/common.py:_require_owner_side": ("inbox owner side",),
    "server/tasks/app/common.py:_role_refused": ("inbox owner side", "inbox poster"),
    "server/tasks/app/trust.py:_require_poster": ("inbox poster",),
    "server/tasks/app/watch_routes.py:_resolve_key": ("watch of another org", "inbox watch"),
    "server/tracker/app/sources.py:_authority": ("tracker source rotation",),
    "server/transport/access_refusal.py:refusal": ("index refusal over MCP, a read",),
    "server/transport/mcp_auth.py:_not_accessible_result": ("index screen over MCP",),
    "server/transport/mcp_auth.py:_refusal_body": ("namespace screen over MCP",),
    "server/transport/mcp_auth.py:_screen_tool_call": ("another org over MCP",),
    "server/transport/mcp_call.py:forbidden_result": (
        "index refusal over MCP, a read",
        "index refusal over MCP, a write",
    ),
}
# The rule and the helpers that answer it for a site.
_NOTE_CALLS = frozenset(
    {
        "unwielded_note",
        "wielding_admits",
        "wielding_admits_read",
        "scope_refusal",
        "require_platform_admin",
        "restricted_refusal",
        "_role_refused",
    }
)


def _note_deciders() -> set[str]:
    root = Path(__file__).resolve().parents[2]
    found: set[str] = set()

    def walk(path: str, node: ast.AST, scope: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                walk(path, child, (*scope, child.name))
                continue
            if isinstance(child, ast.Call):
                called = child.func
                name = called.attr if isinstance(called, ast.Attribute) else None
                name = name or (called.id if isinstance(called, ast.Name) else None)
                if name in _NOTE_CALLS:
                    found.add(f"{path}:{'.'.join(scope)}")
            walk(path, child, scope)

    for source in sorted((root / "server").rglob("*.py")):
        walk(source.relative_to(root).as_posix(), ast.parse(source.read_text()), ())
    return found


def test_every_function_deciding_the_note_has_its_sites_tested() -> None:
    """A refusal that asks the rule, directly or through a helper, is listed with the
    NOTE_SITES entries that reach it, so a new one cannot go untested."""
    assert _note_deciders() == set(NOTE_DECIDERS)
    assert {s for sites in NOTE_DECIDERS.values() for s in sites} <= set(NOTE_SITES)
