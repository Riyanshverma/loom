"""A token carries org_admin only when a read that started after its issue time found the
org admin row live (docs/architecture/cells.md, "Owner claims"), and removing an org admin
takes its cutoff from the clock once the revoke returned: a sign-in whose role read missed
the removal is issued before that cutoff and ends with it."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from starlette.requests import Request

from server.auth import device, login, oauth, revocation, scim
from server.auth.jwt import TokenError, mint_token, verify_token
from server.core import cell, org_admins
from server.core.ch import sequential_reads_active
from server.identity.api.models_org import OrgCreateInput, OrgUpdateInput
from server.identity.app import orgs as handlers
from server.operations.base import Role
from server.settings import settings
from tests.unit.oauth_store_fake import MemoryOAuthStore
from tests.unit.principals import acting_as
from tests.unit.test_org_owner_claims import (
    ADMIN,
    _Cell,
    _Directory,
    _Revocations,
    cell_writes,
    directory,
    revocations,
)

__all__ = ["cell_writes", "directory", "revocations"]  # fixtures


class _Clock:
    """`time.time` and the removal's cutoff clock for the code under test, and the role
    reads it served."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, cell_writes: _Cell) -> None:
        self.now = float(int(time.time()))
        self.reads: list[tuple[float, bool]] = []  # (when, under sequential reads)
        self.read_takes_s = 0.0
        self._is_admin = cell_writes.is_admin
        monkeypatch.setattr(time, "time", lambda: self.now)
        monkeypatch.setattr(revocation, "from_now_on", self.from_now_on)
        monkeypatch.setattr(org_admins, "is_admin", self.is_admin)

    def from_now_on(self) -> datetime:
        return revocation.past_every_token_before(datetime.fromtimestamp(self.now, UTC))

    async def is_admin(self, org: str, subject: str) -> bool:
        self.reads.append((self.now, sequential_reads_active()))
        self.now += self.read_takes_s
        return await self._is_admin(org, subject)


@pytest.fixture
def clock(
    directory: _Directory,
    cell_writes: _Cell,
    revocations: _Revocations,
    monkeypatch: pytest.MonkeyPatch,
) -> _Clock:
    monkeypatch.setattr(cell, "gate_reason", lambda: "")  # the cell has read its rows
    return _Clock(monkeypatch, cell_writes)


async def _remove(subject: str = "ann") -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        await handlers.handle_update(
            OrgUpdateInput(name="acme", version=1, remove_org_admin=subject)
        )


def _org_admin_token(issued_at: int) -> str:
    return mint_token("ann", "acme", ["ann"], ["org_admin"], issued_at=issued_at)


# -- the cutoff ------------------------------------------------------------------------------


async def test_the_cutoff_is_taken_after_the_revoke_returned(
    clock: _Clock, cell_writes: _Cell
) -> None:
    """Both stores answer a revocation time from before the revoke became visible: the
    UPDATE's start before its standby wait, the instant before a ClickHouse insert. A code
    exchange that read the row live just before then mints with a later iat."""
    await cell_writes.grant("acme", "ann")
    cell_writes.revoked_at[("acme", "ann")] = datetime.now(UTC) - timedelta(seconds=10)
    exchanged = _org_admin_token(int(time.time()) - 2)
    await _remove()
    with pytest.raises(TokenError, match="org_admin role in its org was removed"):
        verify_token(exchanged)


async def test_a_revoke_that_raised_still_ends_the_tokens_issued_before_it(
    clock: _Clock, cell_writes: _Cell, revocations: _Revocations
) -> None:
    """The raise does not say whether the row was revoked: a cancelled standby wait leaves
    the commit on the primary. A row still live gives org_admin back at the next sign-in."""
    await cell_writes.grant("acme", "ann")
    signed_in = _org_admin_token(int(time.time()) - 60)
    cell_writes.fail_revoke = True
    with pytest.raises(RuntimeError, match="the store is away"):
        await _remove()
    assert len(revocations.rows) == 1
    with pytest.raises(TokenError, match="org_admin role in its org was removed"):
        verify_token(signed_in)
    clock.now += 10  # past the cutoff
    roles, issued_at = await login.roles_at_issue("ann", "acme", ["org_admin"])
    assert roles == ["org_admin"]
    assert verify_token(_org_admin_token(issued_at)).has_role(Role.ORG_ADMIN)


async def test_a_removal_whose_revoke_and_cutoff_both_fail_raises_and_writes_nothing(
    clock: _Clock, cell_writes: _Cell, revocations: _Revocations, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _away(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("ClickHouse is away")

    await cell_writes.grant("acme", "ann")
    cell_writes.fail_revoke = True
    monkeypatch.setattr(revocations, "insert", _away)
    with pytest.raises(ConnectionError) as raised:
        await _remove()
    assert isinstance(raised.value.__context__, RuntimeError)  # the revoke's, chained
    assert revocations.rows == []


# -- the issue time --------------------------------------------------------------------------


async def test_the_issue_time_is_taken_before_the_role_read(
    clock: _Clock, cell_writes: _Cell
) -> None:
    await cell_writes.grant("acme", "ann")
    before = int(clock.now)
    clock.read_takes_s = 10
    assert await login.roles_at_issue("ann", "acme", ["org_admin"]) == (["org_admin"], before)
    # Read as of every removal that returned, on another replica too.
    assert clock.reads == [(before, True)]


@pytest.fixture
def tokens(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> MemoryOAuthStore:
    """issue_tokens with its store in memory and no subject revoked or refused."""
    store = MemoryOAuthStore()

    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(oauth, "store", store)
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(scim, "refuses_subject", _no)
    monkeypatch.setattr(revocation, "subjects_revoked", _no)
    return store


def _grant(roles: list[str]) -> Any:
    return {
        "subject": "ann",
        "org": "acme",
        "namespaces": ["ann"],
        "roles": roles,
        "family": "fam-1",
        "upstream_refresh": "",
        "held": {},
    }


@pytest.mark.parametrize("client_id", ["some-mcp-client", device.DEVICE_CLIENT_ID])
async def test_a_code_or_device_grant_read_before_a_removal_mints_a_writer(
    clock: _Clock, cell_writes: _Cell, tokens: MemoryOAuthStore, client_id: str
) -> None:
    """The code carries the roles its authorize read up to a minute before, a device
    grant those of a sign-in up to ten minutes before the poll."""
    await cell_writes.grant("acme", "ann")
    authorized = _grant(["org_admin"])
    await _remove()
    clock.now += 7
    before = int(clock.now)
    body = await oauth.issue_tokens(authorized, client_id, since=before - 7)
    access = verify_token(body["access_token"])
    assert access.roles == (Role.WRITER,) and access.issued_at == before
    [refresh] = tokens.refresh.values()
    assert refresh["roles"] == ["writer"]  # the next refresh's grant
    # A live row keeps the role.
    await cell_writes.grant("acme", "ann")
    again = {**authorized, "family": "fam-2"}
    body = await oauth.issue_tokens(again, client_id, since=before)
    assert verify_token(body["access_token"]).has_role(Role.ORG_ADMIN)


@pytest.mark.parametrize("role", [Role.WRITER, Role.PLATFORM_ADMIN])
async def test_other_roles_mint_with_no_org_admin_read(
    clock: _Clock, cell_writes: _Cell, tokens: MemoryOAuthStore, role: Role
) -> None:
    roles = [role.name.lower()]
    await cell_writes.grant("acme", "ann")  # never promotes
    body = await oauth.issue_tokens(_grant(roles), "some-mcp-client", since=int(clock.now))
    assert verify_token(body["access_token"]).roles == (role,)
    signed_in = await oauth._dashboard_signed_in(("ann", "acme", ["ann"], roles), {})
    assert signed_in.status_code == 302
    assert clock.reads == []


async def test_a_refresh_reads_the_org_admin_row_once_at_its_mint(
    clock: _Clock, cell_writes: _Cell, tokens: MemoryOAuthStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Account:
        async def query_one(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"accounts": 1, "verified_email": ""}

    monkeypatch.setattr(login, "get_client", lambda: _Account())
    await cell_writes.grant("acme", "ann")
    exp = int(clock.now) + oauth._REFRESH_TTL
    grant = {**_grant(["org_admin"]), "client_id": "some-mcp-client", "exp": exp}
    body = await oauth._refresh_session(grant, "refresh-1")
    assert verify_token(body["access_token"]).has_role(Role.ORG_ADMIN)
    assert len(clock.reads) == 1


async def test_a_failed_role_read_at_a_mint_saves_no_demotion(
    clock: _Clock, cell_writes: _Cell, tokens: MemoryOAuthStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refresh grant would carry writer for its whole chain: the mint raises, as for a
    failed revocation read, and its caller puts the credential back."""

    async def _away(org: str, subject: str) -> bool:
        raise ConnectionError("the store is away")

    monkeypatch.setattr(org_admins, "is_admin", _away)
    with pytest.raises(ConnectionError):
        await oauth.issue_tokens(_grant(["org_admin"]), "some-mcp-client", since=int(clock.now))
    assert tokens.refresh == {}
    # A sign-in still goes on as writer, the lesser role.
    assert (await login.roles_at_issue("ann", "acme", ["org_admin"]))[0] == ["writer"]


async def test_a_dashboard_sign_in_reads_the_role_after_its_issue_time(
    clock: _Clock, cell_writes: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The callback resolved the identity, then the removal landed before the mint."""
    revoked_at: list[int] = []

    async def _not_revoked(subjects: list[str], *, issued_at: int, org: str = "") -> bool:
        revoked_at.append(issued_at)
        return False

    monkeypatch.setattr(revocation, "subjects_revoked", _not_revoked)
    await cell_writes.grant("acme", "ann")
    resolved = await login._with_org_admin(("ann", "acme", ["ann"], ["writer"]))
    assert resolved[3] == ["org_admin"]
    await _remove()
    clock.now += 7
    before = int(clock.now)
    clock.read_takes_s = 3
    signed_in = await oauth._dashboard_signed_in(resolved, {})
    token = verify_token(signed_in.headers["location"].split("#token=", 1)[1])
    assert token.roles == (Role.WRITER,) and token.issued_at == before
    assert clock.reads[-1][0] == before and revoked_at == [before]


async def test_a_password_sign_in_is_issued_before_its_role_read(
    clock: _Clock, cell_writes: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One role read per sign-in, inside `resolve_user_credentials`, after the issue time:
    a removal it missed ends the token."""
    before = int(clock.now)

    async def _checked(
        identifier: str, password: str, *, address: str = "", **kw: Any
    ) -> login.Identity:
        clock.now += 3  # the password check
        return await login._with_org_admin(("ann", "acme", ["ann"], ["writer"]))

    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(login, "resolve_user_credentials", _checked)
    await cell_writes.grant("acme", "ann")
    request = Request({"type": "http", "headers": [], "client": ("192.0.2.1", 1)})
    out = await login.login(login.LoginInput(identifier="ann", password="pw"), request)
    token = verify_token(out.token)
    assert token.has_role(Role.ORG_ADMIN) and token.issued_at == before
    assert out.expires_at == datetime.fromtimestamp(before + login._JWT_TTL_SECONDS, UTC).replace(
        tzinfo=None
    )
    assert len(clock.reads) == 1 and clock.reads[0][0] == before + 3
    await _remove()  # landed after the read
    with pytest.raises(TokenError, match="org_admin role in its org was removed"):
        verify_token(out.token)
