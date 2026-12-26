"""authz: a service-account (sa:) subject inherits its creator's namespace grant.

resolve_my_namespaces (the search fan-out set) inherits an sa: token's creator
grants, and so must the authz GATE (_lookup_grant / check_authorized), or
loom_search resolves a granted namespace into its set and then 403s at the
gate. This pins the gate-layer inheritance. Pure unit: a fake CH routes the
service_accounts (creator) + namespace_grants (role) lookups; no live CH.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from typing import Any

import pytest

from server.auth import authz, fail_closed
from server.core.grant_cache import GrantMap
from server.operations.base import Role, grant_rank
from tests.unit.principals import principal


class _FakeCH:
    def __init__(
        self,
        *,
        creator: str | None,
        grant_holder: str | None = None,
        role: str = "admin",
        inherits: bool = True,
        roles: dict[str, str] | None = None,
        unread: Collection[str] = (),
    ) -> None:
        self._creator = creator
        self._inherits = inherits
        # subject -> the role of its own grant
        self._roles = {**({grant_holder: role} if grant_holder else {}), **(roles or {})}
        self._unread = frozenset(unread)  # the subjects whose role statement fails
        self.role_reads: list[list[str]] = []  # the `subs` of each role statement sent
        self.account_reads = 0  # the `service_accounts` statements sent

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if "service_accounts" in sql:
            self.account_reads += 1
            if not self._creator:
                return None
            return {
                "bounded_creator": self._creator,
                "bounded_lineage": [],
                "lineage_count": 0,
                "subject_bytes": len(self._creator.encode()),
                "revoked_at": None,
                "expires_at": None,
                "inherit_creator_grants": self._inherits,
                "kind": "",
            }
        if "namespace_grants" in sql:
            subs = list(params.get("subs", []))  # The alias pair rides `subs`
            self.role_reads.append(subs)
            if self._unread.intersection(subs):
                raise ConnectionError("down")
            held = [self._roles[s] for s in subs if s in self._roles]
            return {"role": max(held, key=grant_rank)} if held else None
        return None

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return []


def _patch(monkeypatch: pytest.MonkeyPatch, ch: _FakeCH) -> None:
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)


def test_sa_subject_inherits_creator_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    # sa: token has no grant of its own; creator 'alice' is granted on the ns.
    _patch(monkeypatch, _FakeCH(creator="alice", grant_holder="alice", role="admin"))
    role = asyncio.run(authz._lookup_grant("dev", "qa-team", "sa:claude-desktop-x"))
    assert role == Role.ADMIN  # inherited from the creator


def test_sa_subject_no_creator_grant_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # Creator exists but has no grant on this ns → no inheritance.
    _patch(monkeypatch, _FakeCH(creator="alice", grant_holder="bob"))
    assert asyncio.run(authz._lookup_grant("dev", "qa-team", "sa:claude-desktop-x")) is None


def test_non_sa_subject_does_not_consult_creator(monkeypatch: pytest.MonkeyPatch) -> None:
    # A normal subject with no direct grant gets None — no service_accounts hop.
    _patch(monkeypatch, _FakeCH(creator="alice", grant_holder="alice"))
    assert asyncio.run(authz._lookup_grant("dev", "qa-team", "bob")) is None


def test_sa_subject_with_own_grant_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    # Direct grant on the sa: subject itself wins without a creator lookup.
    _patch(monkeypatch, _FakeCH(creator=None, grant_holder="sa:claude-desktop-x"))
    assert asyncio.run(authz._lookup_grant("dev", "qa-team", "sa:claude-desktop-x")) == Role.ADMIN


def test_sa_subject_that_does_not_inherit_gets_no_creator_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An agent-signup token (inherit_creator_grants=false) reads nothing through
    # its creator, as the namespace listings already decide.
    _patch(monkeypatch, _FakeCH(creator="alice", grant_holder="alice", inherits=False))
    assert asyncio.run(authz._lookup_grant("dev", "qa-team", "sa:agent-box-1")) is None


# ── An own grant that cannot be read ─────────────────────────────────────────

# `sa:ci` holds a viewer grant of its own on `a` and inherits from `u2`, an admin there.
_OWN_VIEWER = {"sa:ci": "viewer", "u2": "admin"}


async def test_an_own_grant_that_cannot_be_read_takes_no_role_from_the_creator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An own grant that could not be read, its role statement or its grant map, answers no
    role, with the failure noted, and neither the account row nor the creator's grant is
    read. One that is read answers its own role."""
    ch = _FakeCH(creator="u2", roles=_OWN_VIEWER, unread={"sa:ci"})
    _patch(monkeypatch, ch)
    answer = await fail_closed.noting_failures(authz._lookup_grant("org-a", "a", "sa:ci"))
    assert answer == (None, True)
    assert ch.role_reads == [["sa:ci"]]
    assert ch.account_reads == 0

    readable = _FakeCH(creator="u2", roles=_OWN_VIEWER)
    _patch(monkeypatch, readable)
    answer = await fail_closed.noting_failures(authz._lookup_grant("org-a", "a", "sa:ci"))
    assert answer == (Role.VIEWER, False)
    assert readable.role_reads == [["sa:ci"]]

    # The account's grant map, read before its role statement, fails; its creator's answers.
    async def down_for_the_account(org: str, subject: str) -> GrantMap:
        if subject == "sa:ci":
            raise ConnectionError("down")
        return GrantMap(ranks={})

    mapless = _FakeCH(creator="u2", roles=_OWN_VIEWER)
    _patch(monkeypatch, mapless)
    monkeypatch.setattr("server.core.grant_cache.grant_map", down_for_the_account)
    answer = await fail_closed.noting_failures(authz._lookup_grant("org-a", "a", "sa:ci"))
    assert answer == (None, True)
    assert mapless.role_reads == []
    assert mapless.account_reads == 0


@pytest.mark.parametrize("required", [Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_the_gate_refuses_an_account_whose_own_grant_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, required: Role
) -> None:
    """The gate refuses, at each role, an account whose claim does not decide the call and
    whose own grant could not be read, in its words for an account with no grant, marked
    unverified, and does not read the creator's grant."""
    auth = principal("viewer", org="org-a", namespaces=("b",), subject="sa:ci")

    _patch(monkeypatch, _FakeCH(creator=None))  # no grant of its own and no creator
    with pytest.raises(PermissionError) as no_grant:
        await authz.check_authorized(auth, required, "org-a", "a")
    assert not getattr(no_grant.value, "unverified", False)

    ch = _FakeCH(creator="u2", roles=_OWN_VIEWER, unread={"sa:ci"})
    _patch(monkeypatch, ch)
    with pytest.raises(PermissionError) as refused:
        await authz.check_authorized(auth, required, "org-a", "a")
    assert str(refused.value) == str(no_grant.value)
    assert getattr(refused.value, "unverified", False) is True
    # The account's own grant was read and its creator's was not.
    assert ["sa:ci"] in ch.role_reads
    assert ["u2"] not in ch.role_reads


async def test_a_failure_noted_earlier_does_not_stop_the_inheritance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read noted before the account's own grant was read, which answered, is
    not a failure of that read: the account reads through its creator, and the earlier
    failure stays noted."""
    _patch(monkeypatch, _FakeCH(creator="u2", roles={"u2": "admin"}))
    fail_closed.note_unreadable()
    assert await authz._lookup_grant("org-a", "a", "sa:ci") == Role.ADMIN
    assert fail_closed.unreadable()
