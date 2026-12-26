"""A person's own sign-in reaches a restricted namespace on their live direct grant alone,
whether the grant came before or after the sign-in, over real HTTP against a server that
requires auth, on whichever store the run's authority names. A third-party client's OAuth
session counts as a sign-in. The same sign-in reads and writes the namespace once granted,
lists and searches it, and is refused again once the grant is revoked; a token the person
minted that does not name it stays refused. On a soft-deleted restricted namespace a sign-in
counts only where its grant is admin."""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

_SECRET = secrets.token_urlsafe(48)
_KID = "default"  # the root secret signs as `default`
_ISS, _AUD = "it-sign-in-restricted-issuer", "it-sign-in-restricted-audience"
ORG = unique_org("sign-in-restricted")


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
    with loom_server("sign-in-restricted", env) as url:
        yield url


def _token(sub: str, namespaces: list[str], **claims: Any) -> str:
    """A person's token of ORG, naming `namespaces`."""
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


def _dashboard(sub: str, **claims: Any) -> str:
    """The dashboard's sign-in: it names the person's own namespace alone."""
    return _token(sub, [sub], cl="dashboard", **claims)


def _cli_login(sub: str) -> str:
    """A `loom login` session: first party, naming the person's own namespace alone."""
    return _token(sub, [sub], sid=uuid.uuid4().hex, fps=True)


def _third_party(sub: str) -> str:
    """A session of a client the person signed in to through OAuth (no `fps`)."""
    return _token(sub, [sub], sid=uuid.uuid4().hex)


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
    ns = f"si-{uuid.uuid4().hex[:8]}"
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


def test_a_sign_in_reaches_a_grant_made_after_it(base: str) -> None:
    ns, keeper = _restricted(base)
    nonce = f"zqsign{uuid.uuid4().hex[:10]}"
    _ok(base, "knowledge.add", keeper, namespace=ns, source_uri="doc/1", content=nonce)
    signed_in, minted = _dashboard("mia"), _token("mia", ["mia"])
    sessions = (_cli_login("mia"), _third_party("mia"))
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    assert _call(base, "memory.get", signed_in, **key).status_code == 403

    _ok(base, "grants.create", keeper, namespace=ns, subject="mia", role="writer")
    assert _call(base, "memory.set", signed_in, **key, value="written").status_code == 200
    for token in (signed_in, *sessions):
        assert _ok(base, "memory.get", token, **key)["found"] is True
    listed = _ok(base, "namespace.list_accessible", signed_in)["rows"]
    assert {"namespace": ns, "role": "writer"} in listed
    found = _ok(
        base,
        "knowledge.search",
        signed_in,
        namespace="mia",
        query=nonce,
        namespace_scope="all_mine",
        top_k=20,
    )
    assert ns in {h["namespace"] for h in found["results"] if nonce in h["content"]}
    # A token the person minted still has to name the namespace.
    assert _call(base, "memory.get", minted, **key).status_code == 403

    assert _ok(base, "grants.revoke", keeper, namespace=ns, subject="mia")["revoked"]
    for token in (signed_in, *sessions):
        assert _call(base, "memory.get", token, **key).status_code == 403


def test_a_soft_deleted_namespace_counts_for_a_sign_in_only_at_admin(base: str) -> None:
    ns, keeper = _restricted(base)
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    _ok(base, "memory.set", keeper, **key, value="kept")
    _ok(base, "grants.create", keeper, namespace=ns, subject="mia", role="writer")
    _ok(base, "grants.create", keeper, namespace=ns, subject="boss", role="admin")
    assert _ok(base, "namespace.delete", keeper, namespace=ns)["deleted"] is True

    assert _call(base, "memory.get", _dashboard("mia"), **key).status_code == 403
    boss = _dashboard("boss", roles=["org_admin"])
    assert _ok(base, "memory.get", boss, **key)["found"] is True
