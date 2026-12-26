"""A password or identity provider sign-in names the namespaces the person owns and reads
no grant: the restricted gate counts the person's own sign-in as naming each restricted
namespace of its org (`authz._check_restricted`), so no grant is named on the token."""

from __future__ import annotations

from typing import Any

import pytest

import server.auth.login as login


class _FakeCH:
    """Answers the owned-namespace read with `ns_rows`; records every SQL."""

    def __init__(self, ns_rows: list[dict[str, Any]]):
        self.ns_rows = ns_rows
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        return self.ns_rows


def _own(*names: str) -> list[dict[str, Any]]:
    return [
        {
            "namespace": n,
            "owner_email": "jdoe",
            "org": "clickhouse",
            "password_hash": "$argon2id$x",
            "contact_email": "avery@example.com",
        }
        for n in names
    ]


@pytest.fixture
def no_org_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no(subject: str, org: str) -> bool:
        return False

    monkeypatch.setattr(login, "_org_admin", _no)


async def test_a_password_sign_in_names_the_owned_namespaces_alone(
    monkeypatch: pytest.MonkeyPatch, auth_attempts: Any, no_org_admin: None
) -> None:
    fake = _FakeCH(_own("jdoe", "jdoe-notes"))
    monkeypatch.setattr(login, "get_client", lambda: fake)

    async def _ok(_h: str, _p: str) -> bool:
        return True

    monkeypatch.setattr(login, "verify_password_off_loop", _ok)
    out = await login.resolve_user_credentials("avery@example.com", "pw")
    assert out == ("jdoe", "clickhouse", ["jdoe", "jdoe-notes"], ["writer"])
    assert not any("namespace_grants" in q for q in fake.sql)


async def test_an_identity_provider_sign_in_names_the_owned_namespaces_alone(
    monkeypatch: pytest.MonkeyPatch, no_org_admin: None
) -> None:
    fake = _FakeCH(_own("jdoe"))
    monkeypatch.setattr(login, "get_client", lambda: fake)
    out = await login.resolve_identity_for_email("Avery@Example.com")
    assert out is not None
    assert out[2] == ["jdoe"]
    assert not any("namespace_grants" in q for q in fake.sql)
