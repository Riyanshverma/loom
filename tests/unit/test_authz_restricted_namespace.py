"""Restricted namespaces: a read needs a token that names the namespace, or the person's
own sign-in, AND a live direct grant. Every widening rule — org-readable code,
visibility=public, wildcard claims and service-account inheritance — is off
there. Platform authority admits only registered repository reads; the
directory lookup fails closed."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

import server.auth.authz as authz
import server.core.grant_cache as grant_cache
import server.identity.app.namespace_classification as nc
import server.identity.app.namespace_kinds as namespace_kinds
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.code.app.repos import _unreadable_reason
from server.core.errors import BackendUnavailableError
from server.core.grant_cache import GrantMap
from server.operations.base import Role, grant_rank

ORG = "clickhouse"
NS = "code-example-private"


def _flat(namespaces=(NS,), roles=(Role.VIEWER,), org=ORG, subject="alice@x") -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=tuple(namespaces),
        roles=tuple(roles),
        is_service_account=False,
    )


def _scoped(
    ns_roles=((NS, "viewer"),), namespaces=(NS,), org=ORG, subject="sa:clickgap"
) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=tuple(namespaces),
        roles=(),
        is_service_account=True,
        ns_roles=tuple(ns_roles),
    )


@pytest.fixture
def restricted(monkeypatch: pytest.MonkeyPatch):
    """`NS` is restricted by the directory row; grants come from `state`."""
    import server.code.domain.index.repos as repos

    state = {
        "directory": frozenset({NS}),
        "config": {},  # (org, ns) -> classification
        "grants": {},  # (org, ns, subject) -> Role
        "org_readable": False,
        "unavailable": False,
        "serve": True,
        "deleted": frozenset(),  # the namespaces `namespace.delete` soft-deleted
        "kinds_unreadable": False,
        "grant_reads": [],  # the namespaces the gate read a grant on past the cached map
        "map_unreadable": False,
    }

    class _Cfg:
        def __init__(self, classification: str, org_readable: bool) -> None:
            self.classification = classification
            self.org_readable = org_readable

    def _repo_for(org, ns):
        cls = state["config"].get((org, ns))
        if cls is None and (org, ns) == (ORG, "code-clickhouse"):
            return _Cfg("standard", state["org_readable"])
        return _Cfg(cls, state["org_readable"]) if cls else None

    monkeypatch.setattr(repos, "config_entry", _repo_for)

    async def _restricted_set(org):
        if state["unavailable"]:
            raise ClassificationUnavailable("ch down")
        return state["directory"] if org == ORG else frozenset()

    monkeypatch.setattr(nc, "restricted_set", _restricted_set)

    async def _deleted(org, *, fail_closed=False):
        if state["kinds_unreadable"]:
            raise BackendUnavailableError("ch down")
        return state["deleted"] if org == ORG else frozenset()

    monkeypatch.setattr(namespace_kinds, "deleted", _deleted)

    async def _grant(org, ns, subject):
        state["grant_reads"].append(ns)
        return state["grants"].get((org, ns, subject))

    monkeypatch.setattr(authz, "grant_role_for", _grant)

    async def _grant_map(org, subject):
        """The subject's cached map, from the grants (a None one reads as a row not live)."""
        if state["map_unreadable"]:
            raise BackendUnavailableError("grants could not be read")
        held = {k: v for k, v in state["grants"].items() if k[0] == org and k[2] == subject}
        return GrantMap(
            ranks={k[1]: grant_rank(v.name.lower()) if v else 0 for k, v in held.items()}
        )

    monkeypatch.setattr(grant_cache, "grant_map", _grant_map)

    async def _creator(org, sa, **_kw):  # inheritance must never be consulted for NS
        return "alice@x"

    monkeypatch.setattr("server.auth.service_accounts.inheriting_creator", _creator)
    import server.settings as st

    monkeypatch.setattr(st.settings, "restricted_serve", True)
    state["settings"] = st.settings
    return state


async def _denied(auth, role=Role.VIEWER, ns=NS):
    with pytest.raises(PermissionError) as ei:
        await authz.check_authorized(auth, role, org=ORG, namespace=ns)
    return str(ei.value)


# --- the two factors ---------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_and_direct_grant_read(restricted) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    await authz.check_authorized(_flat(), Role.VIEWER, org=ORG, namespace=NS)


@pytest.mark.asyncio
async def test_claim_without_grant_is_refused(restricted) -> None:
    msg = await _denied(_flat())
    assert "cannot access" in msg and "grant" not in msg  # generic text, no cause


@pytest.mark.asyncio
async def test_grant_without_claim_is_refused(restricted) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    await _denied(_flat(namespaces=("personal",)))


@pytest.mark.asyncio
async def test_wildcard_claim_never_counts(restricted) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    await _denied(_flat(namespaces=("*",), roles=(Role.ADMIN,)))


@pytest.mark.asyncio
async def test_scoped_token_naming_the_namespace_with_grant_reads(restricted) -> None:
    restricted["grants"][(ORG, NS, "sa:clickgap")] = Role.VIEWER
    await authz.check_authorized(_scoped(), Role.VIEWER, org=ORG, namespace=NS)


@pytest.mark.asyncio
async def test_scoped_token_role_is_still_the_ceiling(restricted) -> None:
    restricted["grants"][(ORG, NS, "sa:clickgap")] = Role.ADMIN
    await _denied(_scoped(), Role.WRITER)  # ns_roles says viewer


@pytest.mark.asyncio
async def test_grant_below_required_role_is_refused(restricted) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    await _denied(_flat(roles=(Role.WRITER,)), Role.WRITER)


@pytest.mark.asyncio
async def test_service_account_does_not_inherit_creator_grant(restricted) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN  # the creator's grant
    await _denied(_flat(subject="sa:agent-1"))


@pytest.mark.asyncio
async def test_other_org_is_refused(restricted) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    await _denied(_flat(org="acme"))
    await _denied(_flat(org="*"))


@pytest.mark.asyncio
async def test_platform_admin_needs_two_factors_outside_registered_repositories(restricted) -> None:
    # A directory-only namespace is not a registered repository, despite its code prefix.
    await _denied(_flat(namespaces=("*",), roles=(Role.PLATFORM_ADMIN,)))
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    await authz.check_authorized(
        _flat(roles=(Role.PLATFORM_ADMIN,)), Role.VIEWER, org=ORG, namespace=NS
    )


# --- widening rules are switched off -----------------------------------------


@pytest.mark.asyncio
async def test_org_readable_code_rule_does_not_apply(restricted) -> None:
    restricted["config"][(ORG, NS)] = "restricted"
    restricted["org_readable"] = True
    await _denied(
        _scoped(ns_roles=(("clickgap-public", "writer"),), namespaces=("clickgap-public",))
    )
    assert not await authz.is_org_readable_code_namespace(ORG, NS)


@pytest.mark.asyncio
async def test_config_restricted_wins_over_a_standard_directory_row(restricted) -> None:
    restricted["directory"] = frozenset()
    restricted["config"][(ORG, NS)] = "restricted"
    await _denied(_flat(roles=(Role.ADMIN,)))
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    await authz.check_authorized(_flat(), Role.VIEWER, org=ORG, namespace=NS)


@pytest.mark.asyncio
async def test_standard_namespaces_keep_the_ordinary_rules(restricted) -> None:
    # The same flat viewer reads its own standard namespace with no grant.
    await authz.check_authorized(
        _flat(namespaces=("personal",)), Role.VIEWER, org=ORG, namespace="personal"
    )


# --- fail closed --------------------------------------------------------------


@pytest.mark.asyncio
async def test_directory_unavailable_denies(restricted) -> None:
    restricted["unavailable"] = True
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    await _denied(_flat(roles=(Role.ADMIN,)))


@pytest.mark.asyncio
async def test_kill_switch_refuses_everyone(restricted, monkeypatch) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    monkeypatch.setattr(restricted["settings"], "restricted_serve", False)
    await _denied(_flat(roles=(Role.ADMIN,)))


@pytest.mark.asyncio
async def test_auth_disabled_is_a_no_op(restricted) -> None:
    await authz.check_authorized(None, Role.ADMIN, org=ORG, namespace=NS)


@pytest.mark.asyncio
async def test_row_in_scope_hides_the_row(restricted, monkeypatch) -> None:
    import server.auth.context as ctx

    monkeypatch.setattr(ctx, "current_auth", lambda: _flat())
    assert await authz.row_in_scope(ORG, NS, Role.VIEWER) is False
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    assert await authz.row_in_scope(ORG, NS, Role.VIEWER) is True


def test_names_namespace_is_literal() -> None:
    assert authz.names_namespace(_flat(namespaces=(NS,)), ORG, NS)
    assert authz.names_namespace(_scoped(namespaces=()), ORG, NS)  # ns_roles names it
    assert not authz.names_namespace(_flat(namespaces=("*",)), ORG, NS)
    assert not authz.names_namespace(_flat(namespaces=(NS,), org="acme"), ORG, NS)


# --- a person's own sign-in ---------------------------------------------------


def _dashboard(roles=(Role.WRITER,)) -> AuthInfo:
    """The dashboard's sign-in: it names the person's own namespace alone."""
    return dataclasses.replace(
        _flat(namespaces=("alice",), roles=roles), sign_in_client="dashboard"
    )


def _cli_login(roles=(Role.WRITER,)) -> AuthInfo:
    """A `loom login` session: first party, naming the person's own namespace alone."""
    return dataclasses.replace(
        _flat(namespaces=("alice",), roles=roles), session_id="family-1", first_party=True
    )


def _third_party(roles=(Role.WRITER,)) -> AuthInfo:
    """A session of a client the person signed in to through OAuth (no `fps`)."""
    return dataclasses.replace(
        _flat(namespaces=("alice",), roles=roles), session_id="family-2", first_party=False
    )


SIGN_INS = pytest.mark.parametrize(
    "sign_in", [_dashboard, _cli_login, _third_party], ids=["dashboard", "cli", "third_party"]
)


async def _gate_refuses(auth, role=Role.VIEWER) -> str:
    with pytest.raises(PermissionError) as ei:
        await authz._check_restricted(auth, role, ORG, NS)
    return str(ei.value)


@SIGN_INS
@pytest.mark.asyncio
async def test_a_sign_in_reads_on_its_grant_without_naming_the_namespace(
    restricted, sign_in
) -> None:
    auth = sign_in()
    assert auth.own_sign_in and not authz.names_namespace(auth, ORG, NS)
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    await authz._check_restricted(auth, Role.VIEWER, ORG, NS)
    await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=NS)


@SIGN_INS
@pytest.mark.asyncio
async def test_a_sign_in_writes_on_a_writer_grant_with_no_write_claim(restricted, sign_in) -> None:
    auth = sign_in()
    assert not auth.write_namespaces
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    await authz._check_restricted(auth, Role.WRITER, ORG, NS)
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    words = await _gate_refuses(auth, Role.WRITER)
    # It holds a grant there, so it knows the name: the generic words, never "no grant".
    assert "cannot access" in words and "grant" not in words


@SIGN_INS
@pytest.mark.asyncio
async def test_a_sign_in_without_the_grant_is_refused_as_a_missing_name(
    restricted, sign_in
) -> None:
    auth = sign_in()
    assert await _gate_refuses(auth) == authz._unnamed_message(auth, Role.VIEWER, ORG, NS)
    restricted["grants"][(ORG, NS, "alice@x")] = None  # a revoked grant reads as none
    await _gate_refuses(auth, Role.WRITER)


@SIGN_INS
@pytest.mark.asyncio
async def test_a_sign_in_of_another_org_is_refused(restricted, sign_in) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    await _gate_refuses(dataclasses.replace(sign_in(), org="acme"))


# Each still has to name the namespace: none is its person's own sign-in.
NOT_SIGN_INS = {
    "minted": _flat(namespaces=("alice",), roles=(Role.WRITER,)),
    "scoped": dataclasses.replace(_dashboard(), ns_roles=(("alice", "writer"),)),
    "delegated": dataclasses.replace(_dashboard(), creator="alice@x", parents=("parent-jti",)),
    "impersonated": dataclasses.replace(_dashboard(), impersonated_by="gateway"),
    "write_claim": dataclasses.replace(_cli_login(), write_namespaces=("alice",)),
}


@pytest.mark.parametrize("name", list(NOT_SIGN_INS))
@pytest.mark.asyncio
async def test_other_tokens_still_have_to_name_the_namespace(restricted, name) -> None:
    auth = NOT_SIGN_INS[name]
    assert not auth.own_sign_in
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    await _gate_refuses(auth)  # the naming step
    await _gate_refuses(auth, Role.WRITER)  # the write step
    # Named the way its kind names a namespace, the same token passes on the same grant.
    named = dataclasses.replace(auth, namespaces=(NS,))
    if auth.ns_roles:
        named = dataclasses.replace(named, ns_roles=((NS, "writer"),))
    await authz._check_restricted(named, Role.VIEWER, ORG, NS)


@pytest.mark.asyncio
async def test_an_org_admin_sign_in_reads_and_writes_after_its_self_grant(restricted) -> None:
    auth = _dashboard(roles=(Role.ORG_ADMIN,))
    words = await _gate_refuses(auth)
    assert authz.ORG_ADMIN_GRANTS_ITSELF in words
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    await authz._check_restricted(auth, Role.VIEWER, ORG, NS)
    await authz._check_restricted(auth, Role.WRITER, ORG, NS)
    # Its sign-in reaches the namespace already: the grant's level refuses, which it raises.
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    words = await _gate_refuses(auth, Role.WRITER)
    assert authz.ORG_ADMIN_RAISES_GRANT in words and authz.ORG_ADMIN_GRANTS_ITSELF not in words


@pytest.mark.asyncio
async def test_an_org_admin_holding_a_grant_is_told_to_raise_it_only_where_it_refuses(
    restricted,
) -> None:
    """The grant is what refuses below the call's role, and below admin for a sign-in on a
    soft-deleted namespace. A token that does not reach the grant is told which tokens do,
    and one its own write claim refuses gets the generic words: raising changes nothing."""
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    restricted["deleted"] = frozenset({NS})
    sign_in = _dashboard(roles=(Role.ORG_ADMIN,))
    assert authz.ORG_ADMIN_RAISES_TO_ADMIN in await _gate_refuses(sign_in)
    restricted["deleted"] = frozenset()
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    named = _flat(roles=(Role.ORG_ADMIN,))
    assert authz.ORG_ADMIN_RAISES_GRANT in await _gate_refuses(named, Role.WRITER)
    minted = _flat(namespaces=("alice",), roles=(Role.ORG_ADMIN,))
    assert authz.ORG_ADMIN_OTHER_TOKENS_REACH in await _gate_refuses(minted)
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    claimed = dataclasses.replace(named, write_namespaces=("alice",))
    assert await _gate_refuses(claimed, Role.WRITER) == authz._denied_message(claimed, ORG, NS)


@pytest.mark.asyncio
async def test_an_admitted_org_admin_reads_nothing_for_the_refusal_words(
    restricted, monkeypatch
) -> None:
    async def _worded(*_args):
        raise AssertionError("the way in was read for a call the gate admits")

    monkeypatch.setattr(authz, "_org_admin_way_in", _worded)
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    await authz._check_restricted(_dashboard(roles=(Role.ORG_ADMIN,)), Role.WRITER, ORG, NS)
    await authz._check_restricted(_flat(roles=(Role.ORG_ADMIN,)), Role.WRITER, ORG, NS)


@SIGN_INS
@pytest.mark.asyncio
async def test_a_sign_in_reads_no_grant_where_its_grant_map_holds_none(restricted, sign_in) -> None:
    """A fan-out asks the gate about every restricted namespace of the org: the cached map
    answers where the person holds no live grant, and only a held one is read again."""
    others = [f"code-private-{i}" for i in range(5)]
    restricted["directory"] = frozenset({NS, *others})
    restricted["grants"][(ORG, others[0], "alice@x")] = None  # a row, not live
    restricted["grants"][(ORG, NS, "alice@x")] = Role.VIEWER
    verdicts = [await authz.restricted_verdict(sign_in(), Role.VIEWER, ORG, ns) for ns in others]
    assert verdicts == [False] * 5 and restricted["grant_reads"] == []
    assert await authz.restricted_verdict(sign_in(), Role.VIEWER, ORG, NS)
    assert restricted["grant_reads"] == [NS]


@pytest.mark.asyncio
async def test_a_grant_the_live_read_no_longer_finds_refuses_a_sign_in(
    restricted, monkeypatch
) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER

    async def _revoked(org, ns, subject):  # revoked after the map was read
        return None

    monkeypatch.setattr(authz, "grant_role_for", _revoked)
    await _gate_refuses(_dashboard())


@pytest.mark.asyncio
async def test_an_unreadable_grant_map_refuses_a_sign_in_as_the_servers_failure(
    restricted,
) -> None:
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    restricted["map_unreadable"] = True
    with pytest.raises(PermissionError) as refused:
        await authz._check_restricted(_dashboard(), Role.VIEWER, ORG, NS)
    assert getattr(refused.value, "unverified", False)


@pytest.mark.asyncio
async def test_a_soft_deleted_namespace_counts_for_a_sign_in_only_at_admin(restricted) -> None:
    restricted["deleted"] = frozenset({NS})
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    await _gate_refuses(_dashboard())
    # A token that names it still reaches it on the grant, as before the delete.
    await authz._check_restricted(_flat(roles=(Role.WRITER,)), Role.VIEWER, ORG, NS)
    # Its admin decides whether it comes back: an admin-reaching sign-in takes it back.
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    await authz._check_restricted(_dashboard(roles=(Role.ORG_ADMIN,)), Role.ADMIN, ORG, NS)
    await _gate_refuses(_dashboard(), Role.ADMIN)  # a writer sign-in's own role stays below


@pytest.mark.asyncio
async def test_an_unreadable_namespace_directory_refuses_a_sign_in_below_admin(
    restricted, monkeypatch
) -> None:
    restricted["kinds_unreadable"] = True
    restricted["grants"][(ORG, NS, "alice@x")] = Role.WRITER
    with pytest.raises(PermissionError) as refused:
        await authz._check_restricted(_dashboard(), Role.VIEWER, ORG, NS)
    assert getattr(refused.value, "unverified", False)  # the server's failure, not the caller's

    async def _worded(*_args):
        raise AssertionError("a way in was read where the directory could not answer")

    # An org admin is not told the namespace is deleted when that could not be read, and
    # no other way in is read for it.
    monkeypatch.setattr(authz, "_org_admin_way_in", _worded)
    words = await _gate_refuses(_dashboard(roles=(Role.ORG_ADMIN,)))
    assert words == authz._denied_message(_dashboard(), ORG, NS)
    # An admin grant counts on a deleted namespace too: nothing is read for it.
    restricted["grants"][(ORG, NS, "alice@x")] = Role.ADMIN
    await authz._check_restricted(_dashboard(), Role.VIEWER, ORG, NS)


def test_the_repository_listing_tells_a_minted_token_to_name_a_restricted_entry() -> None:
    entry = SimpleNamespace(org=ORG, namespace=NS)
    assert _unreadable_reason(_dashboard(), entry, True, "viewer") == "closed"
    assert _unreadable_reason(_third_party(), entry, True, "viewer") == "closed"
    assert _unreadable_reason(NOT_SIGN_INS["minted"], entry, True, "viewer") == "token_scope"
    assert _unreadable_reason(_flat(), entry, True, "viewer") == "closed"
