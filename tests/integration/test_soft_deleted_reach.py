"""A person's sign-in reaches a soft-deleted restricted namespace only as its admin, who
decides whether it comes back: a live direct admin grant. No fan-out reads a soft-deleted
namespace, standard or restricted: a call reaches one only by naming it."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.authz import check_authorized, identity_write
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.repo_base import _default_client
from server.identity.app import namespace_kinds
from server.identity.app.directory import IdentityDirectory
from server.operations.base import Role
from tests.integration._resources import unique_org

# namespace -> (classification, active, ann's grant role, grant revoked)
ROWS = {
    "r-live-viewer": ("restricted", True, "viewer", False),
    "r-gone-admin": ("restricted", False, "admin", False),
    "r-gone-writer": ("restricted", False, "writer", False),
    "r-gone-revoked": ("restricted", False, "admin", True),
    "s-gone-admin": ("standard", False, "admin", False),
    "s-live-admin": ("standard", True, "admin", False),
}


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    ch: Any = _default_client()
    await ch.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    name = unique_org("soft-deleted-reach")
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    namespaces = [
        {
            "org": name,
            "namespace": ns,
            "kind": "memory",
            "active": active,
            "visibility": "private",
            "classification": classification,
            "join_policy": "closed",
            "created_at": now,
            "updated_at": now,
        }
        for ns, (classification, active, _, _) in ROWS.items()
    ]
    grants = [
        {
            "org": name,
            "namespace": ns,
            "subject": "Ann",  # the claim matches every case of the subject's spellings
            "role": role,
            "granted_by": "test",
            "revoked_at": now if revoked else None,
            "status": "active",
            "version": time.time_ns(),
        }
        for ns, (_, _, role, revoked) in ROWS.items()
    ]
    with identity_write(name):
        await ch.insert("loom.namespaces", namespaces)
    await ch.insert("loom.namespace_grants", grants)
    namespace_kinds.forget(name)
    try:
        yield name
    finally:
        namespace_kinds.forget(name)
        for table in ("loom.namespaces", "loom.namespace_grants"):
            await ch.execute(
                f"DELETE FROM {table} WHERE org = {{org:String}}", params={"org": name}
            )
        await ch.disconnect()


async def test_a_sign_in_reaches_the_deleted_restricted_names_it_administers(org: str) -> None:
    """Not one ann reads or writes, nor one her revoked admin grant names."""
    reached = []
    for namespace, (classification, _, _, _) in ROWS.items():
        if classification != "restricted":
            continue
        try:
            await check_authorized(_sign_in(org, Role.WRITER), Role.VIEWER, org, namespace)
        except PermissionError:
            continue
        reached.append(namespace)
    assert reached == ["r-live-viewer", "r-gone-admin"]


@pytest.mark.parametrize("kinds", [None, ""], ids=["memory-kinds", "every-kind"])
async def test_no_fanout_reads_a_soft_deleted_namespace(org: str, kinds: str | None) -> None:
    claimed = ["ann", *ROWS]
    swept = await IdentityDirectory().fanout_namespaces(org, claimed, kinds)
    assert swept == ["ann", "r-live-viewer", "s-live-admin"]


async def test_a_delete_leaves_this_process_fanout_at_once(org: str) -> None:
    from server.identity.app.namespace import delete_namespace

    directory = IdentityDirectory()
    assert await directory.fanout_namespaces(org, ["s-live-admin"], "") == ["s-live-admin"]
    assert (await delete_namespace(org, "s-live-admin")).deleted
    assert await directory.fanout_namespaces(org, ["s-live-admin"], "") == []


def _sign_in(org: str, role: Role) -> AuthInfo:
    """Ann's dashboard sign-in: it names her own namespace and no grant."""
    return AuthInfo(
        subject="ann",
        org=org,
        namespaces=("ann",),
        roles=(role,),
        is_service_account=False,
        sign_in_client="dashboard",
    )


async def test_only_an_admin_reaching_sign_in_takes_the_deleted_namespace_back(org: str) -> None:
    """The gate's own-role factor decides: the same sign-in and admin grant, as `org_admin`
    and as `writer`."""
    await check_authorized(_sign_in(org, Role.ORG_ADMIN), Role.ADMIN, org, "r-gone-admin")
    with pytest.raises(PermissionError):
        await check_authorized(_sign_in(org, Role.WRITER), Role.ADMIN, org, "r-gone-admin")


async def test_the_dashboard_list_offers_no_soft_deleted_namespace(org: str) -> None:
    from server.identity.api.models import NamespaceListMineInput
    from server.identity.app.namespace_membership import handle_namespace_list_mine

    token = current_auth_var.set(_sign_in(org, Role.ORG_ADMIN))
    try:
        out = await handle_namespace_list_mine(NamespaceListMineInput(org=org))
    finally:
        current_auth_var.reset(token)
    assert sorted(r.namespace for r in out.rows) == ["ann", "r-live-viewer", "s-live-admin"]
