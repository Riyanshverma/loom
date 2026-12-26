"""An org admin administers access on every namespace of its org but a personal
collection, over real HTTP against a server that requires auth, on whichever store the
run's authority names: refused a read of a restricted namespace, it is told the way in,
grants itself a role there with `grants.create`, which leaves the restricted-access and
`grants.create` audit rows, and then reads and writes it from a token that names it. It
releases a restricted namespace's claim and adopts the orphan with
`/v1/admin/namespace.adopt`, and decides a request left there with no admin. A
namespace admin of another namespace is refused the restricted one in the words a missing
name gets, and a platform admin's own token of the org, which holds no org_admin,
administers none of it. No grant goes on a `col-` name no collection holds."""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

_SECRET = secrets.token_urlsafe(48)
_KID = "default"  # the root secret signs as `default`
_ISS, _AUD = "it-org-admin-access-issuer", "it-org-admin-access-audience"
ORG = unique_org("org-admin-access")


@pytest.fixture(scope="module")
def base(control_plane_url: str) -> Iterator[str]:
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_JWT_SECRET": _SECRET,
        "LOOM_JWT_ISSUER": _ISS,
        "LOOM_JWT_AUDIENCE": _AUD,
        "LOOM_JWT_PUBLIC_KEYS_JSON": "",
        "LOOM_JWT_TRUSTED_ISSUERS": "",
    }
    with loom_server("org-admin-access", env) as url:
        yield url


def _token(sub: str, namespaces: list[str], **claims: Any) -> str:
    """A person's own token of ORG."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "org": ORG,
        "namespaces": namespaces,
        "roles": ["writer"],
        "iss": _ISS,
        "aud": _AUD,
        "iat": now,
        "exp": now + 600,
        "jti": uuid.uuid4().hex,
        **claims,
    }
    return pyjwt.encode(payload, _SECRET, algorithm="HS256", headers={"kid": _KID})


def _boss(*named: str) -> str:
    """The org admin's own token; a restricted namespace is read only where it is named."""
    return _token("boss", ["*", *named], roles=["org_admin"])


def _call(base: str, path: str, token: str, **body: Any) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{path}",
        json={"org": ORG, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def _ok(base: str, path: str, token: str, **body: Any) -> dict[str, Any]:
    out = _call(base, path, token, **body)
    assert out.status_code == 200, out.text
    answer: dict[str, Any] = out.json()
    return answer


def _restricted(base: str) -> tuple[str, str]:
    """A restricted namespace its keeper registered and restricted, and the keeper's token,
    which names it and holds its one admin grant."""
    ns = f"oa-{uuid.uuid4().hex[:8]}"
    keeper = _token("keeper", [ns], roles=["admin"])
    _ok(base, "namespace.register", keeper, namespace=ns, owner_email="keeper")
    _ok(
        base,
        "namespace.register",
        keeper,
        namespace=ns,
        owner_email="keeper",
        classification="restricted",
    )
    return ns, keeper


def _audited(base: str, ns: str, reader: str, event_type: str, op: str = "") -> bool:
    rows = _ok(base, "audit.list", reader, namespace=ns, event_type=event_type, limit=100)
    return any(op in r["subject"] for r in rows["rows"])


def test_an_org_admin_grants_itself_a_role_on_a_restricted_namespace_audited(
    base: str,
) -> None:
    ns, _ = _restricted(base)
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    refused = _call(base, "memory.get", _boss(), **key)
    assert refused.status_code == 403, refused.text
    assert "grants.create" in refused.json()["detail"]["message"]

    _ok(base, "grants.create", _boss(), namespace=ns, subject="boss", role="writer")
    (mine,) = [
        r for r in _ok(base, "grants.list", _boss(), namespace=ns)["rows"] if r["subject"] == "boss"
    ]
    assert (mine["role"], mine["granted_by"]) == ("writer", "boss")

    # The org admin's own sign-in reads and writes it on the grant from then on, as does a
    # token that names it.
    signed_in = _token("boss", ["boss"], roles=["org_admin"], cl="dashboard")
    named = _boss(ns)
    for token in (signed_in, named):
        assert _call(base, "memory.set", token, **key, value="x").status_code == 200
        assert _ok(base, "memory.get", token, **key)["found"] is True
    wait_until(
        lambda: _audited(base, ns, named, "namespace.restricted_access", '"grants.create"'),
        max_wait=30,
        description="the restricted-access row of the self-grant",
    )
    wait_until(
        lambda: _audited(base, ns, named, "grants.create", '"boss"'),
        max_wait=30,
        description="the grants.create audit row",
    )


def test_an_org_admin_adopts_an_orphaned_restricted_namespace(base: str) -> None:
    ns, keeper = _restricted(base)
    released = _ok(base, "admin/claim_release", _boss(), namespace=ns)
    assert released["released"] is True and released["grants_revoked"] >= 1
    assert _call(base, "grants.list", keeper, namespace=ns).status_code == 403

    adopted = _ok(base, "admin/namespace.adopt", _boss(), namespace=ns, new_admin="kim")
    assert (adopted["adopted"], adopted["granted_by"]) == (True, "boss")
    rows = _ok(base, "grants.list", _boss(), namespace=ns)["rows"]
    assert [(r["subject"], r["role"]) for r in rows] == [("kim", "admin")]

    _ok(base, "grants.create", _boss(), namespace=ns, subject="boss", role="viewer")
    named = _boss(ns)
    for op in ("admin.claim_release", "admin.namespace.adopt"):
        wait_until(
            lambda op=op: _audited(base, ns, named, "namespace.restricted_access", f'"{op}"'),
            max_wait=30,
            description=f"the restricted-access row of {op}",
        )


def test_a_request_left_with_no_admin_waits_on_the_org_admin(base: str) -> None:
    """A request filed on a restricted namespace while it had an admin stays decidable once
    the last admin grant ends: the org admin's list names it, and its approval takes it.
    No grant op takes the last admin with no expiry, so the one admin here is the org
    admin's own grant with an expiry, on a namespace its first write registered with no
    admin."""
    ns = f"oa-{uuid.uuid4().hex[:8]}"
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    _ok(base, "memory.set", _token("sa:harness", ["*"]), **key, value="x")
    ends = (datetime.now(UTC) + timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    _ok(
        base,
        "grants.create",
        _boss(),
        namespace=ns,
        subject="boss",
        role="admin",
        expires_at=ends,
        reason="restricts it",
    )
    _ok(base, "grants.create", _boss(), namespace=ns, subject="bob", role="viewer")
    _ok(
        base,
        "namespace.register",
        _boss(ns),
        namespace=ns,
        owner_email="sa:harness",
        classification="restricted",
    )
    asked = _ok(base, "namespace.join", _token("bob", [ns]), namespace=ns, role="writer")
    assert (asked["status"], asked["pending_admins"]) == ("pending", ["boss"])

    def waiting() -> list[tuple[str, bool]]:
        rows = _ok(base, "grants.pending_for_me", _boss())["rows"]
        return [(r["subject"], r["has_admin"]) for r in rows if r["namespace"] == ns]

    wait_until(
        lambda: waiting() == [("bob", False)],
        max_wait=40,
        description="bob's request on the org admin's list once its admin grant ends",
    )
    _ok(base, "grants.approve", _boss(), namespace=ns, subject="bob", decision="approve")
    assert waiting() == []


def test_another_namespaces_admin_is_refused_it_as_a_missing_name(base: str) -> None:
    ns, _ = _restricted(base)
    other = f"oa-{uuid.uuid4().hex[:8]}"
    admin = _token("sam", [other], roles=["admin"])
    _ok(base, "namespace.register", admin, namespace=other, owner_email="sam")
    made_up = f"oa-{uuid.uuid4().hex[:8]}"

    def refusal(name: str) -> str:
        out = _call(base, "memory.get", admin, namespace=name, agent="a", memory_key="k")
        assert out.status_code == 403, out.text
        return str(out.json()["detail"]["message"]).replace(name, "<ns>")

    assert refusal(ns) == refusal(made_up)
    assert "grants.create" not in refusal(ns)


def test_a_platform_admin_of_the_org_administers_no_restricted_namespace(base: str) -> None:
    ns, _ = _restricted(base)
    operator = _token("ops-bot", ["*"], roles=["platform_admin"])
    granted = _call(base, "grants.create", operator, namespace=ns, subject="ops", role="writer")
    assert granted.status_code == 403, granted.text
    assert "grants.create" not in granted.json()["detail"]["message"]
    for path in ("admin/claim_release", "admin/namespace.adopt"):
        out = _call(base, path, operator, namespace=ns, new_admin="ops")
        assert out.status_code == 404, (path, out.text)
    rows = _ok(base, "grants.list", _boss(), namespace=ns)["rows"]
    assert [r["subject"] for r in rows] == ["keeper"]


def test_no_grant_goes_on_a_name_no_collection_holds(base: str) -> None:
    name = f"col-{uuid.uuid4().hex[:8]}"
    out = _call(base, "grants.create", _boss(), namespace=name, subject="kim", role="viewer")
    assert out.status_code == 403, out.text
