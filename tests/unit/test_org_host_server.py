"""A server serves org hosts `<org>.<suffix>` (docs/architecture/cells.md, "Org hosts"):
with no router the Host's label is the org, read from nothing; on a cell only an org its
registry replica holds. Either way the host narrows the request to its org, is its own
origin, and is its own OAuth issuer, handing the deployment IdP's round trip to the
cell host when the org has no sign-in connection of its own."""

from __future__ import annotations

import ast
import asyncio
import html
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import jwt as pyjwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server.auth import authz, login, oauth, org_host, scim
from server.auth.bearer import verify_bearer_header
from server.auth.jwt import AuthInfo, TokenError, authenticate_token, mint_token
from server.core import org_registry, pg
from server.main import attach_browser_middleware
from server.operations.base import Role
from server.settings import settings
from tests.unit import org_connection_fake
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app

ROOT = Path(__file__).resolve().parents[2]
OWN = "https://loom.example.test"
SUFFIX = "orgs.example.test"
ACME = f"https://acme.{SUFFIX}"

pytestmark = pytest.mark.usefixtures("subjects_not_revoked", "auth_attempts")


@pytest.fixture(autouse=True)
def org_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment with no router that serves org hosts, auth on, password sign-in."""
    monkeypatch.setattr(settings, "public_base_url", OWN)
    monkeypatch.setattr(settings, "org_host_suffix", SUFFIX)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_enabled", True)
    monkeypatch.setattr(settings, "oauth_issuer", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "cors_origins", "")
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())

    async def admitted(auth: Any, *, org: str | None = None) -> bool:
        return False

    monkeypatch.setattr(scim, "refuses_auth", admitted)

    async def active(subject: str, org: str, roles: list[str]) -> list[str]:
        return roles

    monkeypatch.setattr(login, "refreshed_roles", active)


@pytest.fixture
def env_oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(settings, "oauth_issuer", OWN)


def _token(org: str, roles: tuple[str, ...] = ("writer",)) -> str:
    return mint_token(
        subject="alice", org=org, namespaces=["ns"], roles=list(roles), is_service_account=False
    )


def _app() -> FastAPI:
    """The OAuth routes, sign-in and one bearer route behind the web gate, as
    server.main attaches them."""
    app = oauth_app()
    app.include_router(login.router)

    @app.post("/v1/probe")
    async def probe(request: Request) -> dict[str, Any]:
        auth = await verify_bearer_header(request.headers.get("Authorization"))
        assert auth is not None
        return {
            "acme": authz.may_act_in_org(auth, "acme"),
            "beta": authz.may_act_in_org(auth, "beta"),
            "other_orgs": authz.acts_in_other_orgs(auth),
        }

    attach_browser_middleware(app)
    return app


def _client(base: str = ACME) -> TestClient:
    return TestClient(_app(), base_url=base, follow_redirects=False)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ── boot ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("cell", ["", "eu-1"])
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"auth_required": False}, "needs authentication on every transport"),
        ({"mcp_auth_mode": "open"}, "needs authentication on every transport"),
        ({"public_base_url": ""}, "needs LOOM_PUBLIC_BASE_URL"),
        ({"public_base_url": f"https://loom.{SUFFIX}"}, f"covers loom.{SUFFIX}"),
        ({"public_base_url": f"http://loom.{SUFFIX}:7777"}, f"covers loom.{SUFFIX}"),
        ({"oauth_issuer": f"https://sso.{SUFFIX}"}, f"covers sso.{SUFFIX}"),
        ({"org_host_suffix": "localhost"}, "is not a DNS name"),
        ({"org_host_suffix": f"{SUFFIX}:7777"}, "is not a DNS name"),
    ],
)
def test_boot_refuses_org_hosts_it_cannot_serve(
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    cell: str,
    change: dict[str, Any],
    reason: str,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", authority)
    monkeypatch.setattr(settings, "cell", cell)
    for name, value in change.items():
        monkeypatch.setattr(settings, name, value)
    assert reason in org_host.settings_problem()
    with pytest.raises(RuntimeError, match="refusing to start"):
        org_host.require_settings()


def test_boot_takes_an_empty_suffix_and_a_usable_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert org_host.settings_problem() == ""
    monkeypatch.setattr(settings, "org_host_suffix", "")
    monkeypatch.setattr(settings, "auth_required", False)
    assert org_host.settings_problem() == ""


# ── resolution ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("host", "org"),
    [
        (f"acme.{SUFFIX}", "acme"),
        (f"ACME.{SUFFIX}.", "acme"),
        (f"acme.{SUFFIX}:443", "acme"),
        (f"acme.{SUFFIX}:7777", "acme"),  # the deployment's port, whatever the proxy passes
        ("loom.example.test", ""),  # the deployment's own host
        ("other.example.test", ""),  # outside the suffix: served as before
        (SUFFIX, ""),
        (f"www.{SUFFIX}", None),  # built-in reserved name
        (f"held.{SUFFIX}", None),  # LOOM_ORG_RESERVED_NAMES
        (f"a.b.{SUFFIX}", None),
        (f"-x.{SUFFIX}", None),
        (f"xn--abc.{SUFFIX}", None),
    ],
)
def test_no_router_takes_the_org_from_the_label_with_no_read(
    monkeypatch: pytest.MonkeyPatch, host: str, org: str | None
) -> None:
    monkeypatch.setattr(settings, "org_reserved_names", "held")

    def no_read(*_: Any) -> Any:
        raise AssertionError("an org host with no router reads nothing")

    monkeypatch.setattr(org_registry, "org_host_org", no_read)
    monkeypatch.setattr(pg, "fetchrow", no_read)
    assert org_host.org_of(host) == org


def test_an_empty_suffix_resolves_no_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "org_host_suffix", "")
    assert org_host.org_of(f"www.{SUFFIX}") == ""
    assert _client(f"https://www.{SUFFIX}").get("/oauth/device").status_code == 200


def test_a_cell_serves_only_the_org_hosts_its_replica_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "_loaded", True)
    monkeypatch.setattr(org_registry, "_orgs", {"acme": "active", "old": "active", "off": "x"})
    monkeypatch.setattr(org_registry, "_legacy", {"old"})

    async def no_read(*_: Any) -> Any:
        raise AssertionError("an org host is judged from the replica's map")

    monkeypatch.setattr(pg, "fetchrow", no_read)
    monkeypatch.setattr(pg, "fetch", no_read)
    assert org_host.org_of(f"acme.{SUFFIX}") == "acme"
    assert org_host.org_of(f"off.{SUFFIX}") == "off"  # its state is judged later
    for label in ("beta", "old", "www", "a_b"):  # not held, legacy, reserved, invalid
        assert org_host.org_of(f"{label}.{SUFFIX}") is None
    monkeypatch.setattr(org_registry, "_loaded", False)
    assert org_host.org_of(f"acme.{SUFFIX}") is None


def test_every_misdirected_host_gets_one_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "_loaded", True)
    monkeypatch.setattr(org_registry, "_orgs", {"acme": "active", "old": "active"})
    monkeypatch.setattr(org_registry, "_legacy", {"old"})
    bodies = []
    for label in ("beta", "old", "www", "a.b"):
        r = _client(f"https://{label}.{SUFFIX}").get("/oauth/device")
        assert r.status_code == 421
        bodies.append(r.json())
    assert bodies[0]["detail"]["code"] == "MISDIRECTED_REQUEST"
    assert all(body == bodies[0] for body in bodies)
    assert _client().get("/oauth/device").status_code == 200


def test_x_forwarded_host_is_ignored() -> None:
    headers = {"X-Forwarded-Host": f"www.{SUFFIX}"}
    assert _client().get("/oauth/device", headers=headers).status_code == 200
    headers = {"X-Forwarded-Host": f"acme.{SUFFIX}"}
    r = _client(OWN).get("/.well-known/oauth-authorization-server", headers=headers)
    assert r.json()["issuer"] == OWN


# ── narrowing ─────────────────────────────────────────────────────────────
def test_a_token_of_the_host_org_acts_there_alone() -> None:
    c = _client()
    assert c.post("/v1/probe", headers=_bearer(_token("acme"))).json() == {
        "acme": True,
        "beta": False,
        "other_orgs": False,
    }
    assert c.post("/v1/probe", headers=_bearer(_token("beta"))).status_code == 401
    # On the own host the same tokens answer as before.
    own = _client(OWN)
    assert own.post("/v1/probe", headers=_bearer(_token("beta"))).json()["beta"] is True


def test_org_wide_and_platform_admin_tokens_act_only_in_the_host_org() -> None:
    c = _client()
    wide = c.post("/v1/probe", headers=_bearer(_token("*"))).json()
    assert wide == {"acme": True, "beta": False, "other_orgs": False}
    admin = _token("acme", ("platform_admin",))
    assert c.post("/v1/probe", headers=_bearer(admin)).json()["beta"] is False
    # A platform admin of another org is refused, as a token of that org is.
    other_admin = _token("beta", ("platform_admin",))
    assert c.post("/v1/probe", headers=_bearer(other_admin)).status_code == 401
    assert _client(OWN).post("/v1/probe", headers=_bearer(other_admin)).json()["acme"] is True


def test_an_org_wide_token_acts_in_the_host_org_when_a_call_names_none() -> None:
    """memory.set naming a namespace and no org: over HTTP (`authz_target`) and MCP (the
    defaults' fill) a `*` token acts in the host's org, not the sign-up org."""
    from server.auth.context import caller_org
    from server.core.errors import IdentityIncompleteError
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates, mcp_identity

    op = OPERATIONS_BY_NAME["memory.set"]
    wide = AuthInfo(
        subject="ops", org="*", namespaces=("*",), roles=(Role.WRITER,), is_service_account=True
    )
    with pytest.raises(IdentityIncompleteError):
        gates.authz_target(op, org=None, namespace="ns", auth=wide)
    assert caller_org(wide) == settings.self_signup_org
    bound = org_host.bind("acme")
    try:
        assert gates.authz_target(op, org=None, namespace="ns", auth=wide).org == "acme"
        assert mcp_identity.acting_org(op, {"namespace": "ns"}, wide) == "acme"
        assert caller_org(wide) == "acme" and authz.may_act_in_org(wide, "acme")
    finally:
        org_host.unbind(bound)


def test_an_org_wide_token_draws_the_host_orgs_bucket_on_a_call_naming_no_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The early charge draws no org bucket for a `*` token, so the namespace-less call
    draws the host org's in `rate_limit`; an org token's was drawn early and is not
    drawn again."""
    from server.core import ratelimit
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    drawn: list[str | None] = []

    class Recorder:
        def check_caller(
            self, org: str | None, credential: str | None, op_name: str, *, traffic_class: str = ""
        ) -> None:
            drawn.append(org)

    monkeypatch.setattr(ratelimit, "get_limiter", Recorder)
    op = OPERATIONS_BY_NAME["task.list"]
    target = gates.Target(org="acme", namespace=None, named_namespace=None, register_namespace=None)
    wide = AuthInfo(
        subject="ops", org="*", namespaces=("*",), roles=(Role.WRITER,), is_service_account=True
    )
    own = AuthInfo(
        subject="u", org="acme", namespaces=("*",), roles=(Role.WRITER,), is_service_account=False
    )
    bound = org_host.bind("acme")
    try:
        gates.rate_limit(op, wide, target, "interactive")
        gates.rate_limit(op, own, target, "interactive")
    finally:
        org_host.unbind(bound)
    assert drawn == ["acme"]


def test_an_org_wide_token_on_an_org_host_draws_the_host_orgs_bucket_whatever_the_target_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `*` token's org bucket is the host org's, never a target org alone; off an org
    host it is the target's."""
    from server.core import ratelimit
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    drawn: list[str | None] = []

    class Recorder:
        def check_caller(self, org: str | None, *_a: Any, **_k: Any) -> None:
            drawn.append(org)

        def check(self, *_a: Any, org: str | None = None, **_k: Any) -> None:
            drawn.append(org)

    monkeypatch.setattr(ratelimit, "get_limiter", Recorder)
    op = OPERATIONS_BY_NAME["task.list"]
    wide = AuthInfo(
        subject="ops", org="*", namespaces=("*",), roles=(Role.WRITER,), is_service_account=True
    )
    targets = [
        gates.Target(org="beta", namespace=None, named_namespace=None, register_namespace=None),
        gates.Target(org="beta", namespace="ns", named_namespace="ns", register_namespace="ns"),
    ]

    def draw() -> list[str | None]:
        drawn.clear()
        for target in targets:
            gates.rate_limit(op, wide, target, "interactive")
        return list(drawn)

    bound = org_host.bind("acme")
    try:
        assert draw() == ["acme", "acme"]
    finally:
        org_host.unbind(bound)
    assert draw() == ["beta", "beta"]


def test_a_platform_admin_wields_org_admin_on_an_org_host() -> None:
    info = AuthInfo(
        subject="root",
        org="acme",
        namespaces=(),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    assert info.has_role(Role.PLATFORM_ADMIN)
    bound = org_host.bind("acme")
    try:
        assert info.wielded_roles == (Role.ORG_ADMIN,)
        assert not info.has_role(Role.PLATFORM_ADMIN) and info.has_role(Role.ORG_ADMIN)
    finally:
        org_host.unbind(bound)


def test_org_ops_and_instance_transfers_refuse_on_an_org_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth.context import set_current_auth
    from server.core.errors import AuthInsufficientError
    from server.identity.app import instance_transfers, orgs

    set_current_auth(
        AuthInfo(
            subject="root",
            org="acme",
            namespaces=(),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=False,
        )
    )
    bound = org_host.bind("acme")
    try:
        with pytest.raises(AuthInsufficientError, match="ORG_ADMIN of that org at most"):
            orgs._admin()
        with pytest.raises(AuthInsufficientError, match="ORG_ADMIN of that org at most"):
            instance_transfers._admin()
    finally:
        org_host.unbind(bound)
        set_current_auth(None)


def test_an_org_host_refusal_keeps_the_reason_a_token_never_wields_the_role() -> None:
    """A third-party client's session counts as writer on every host: its refusal says so,
    not that the own host would run the call."""
    wields = AuthInfo(
        subject="root",
        org="acme",
        namespaces=(),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    session = AuthInfo(
        subject="root",
        org="acme",
        namespaces=(),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
        session_id="family-1",
    )
    bound = org_host.bind("acme")
    try:
        assert session.wielded_roles == (Role.WRITER,)
        assert authz.unwielded_note("no", True, session) == f"no. {authz.UNWIELDED_NOTE}"
        assert authz.unwielded_note("no", True, wields) == f"no. {authz.ORG_HOST_NOTE}"
    finally:
        org_host.unbind(bound)
    assert authz.unwielded_note("no", True, session) == f"no. {authz.UNWIELDED_NOTE}"


def test_authenticate_token_refuses_another_org_on_an_org_host() -> None:
    bound = org_host.bind("acme")
    try:
        assert asyncio.run(authenticate_token(_token("acme"))).org == "acme"
        with pytest.raises(TokenError, match="serves org 'acme' only"):
            asyncio.run(authenticate_token(_token("beta")))
    finally:
        org_host.unbind(bound)


# ── password sign-in ──────────────────────────────────────────────────────
class _Namespaces:
    """loom.namespaces as the credential read sees it: one person with an account in
    beta and one in acme under one password, beta's row first."""

    def __init__(self) -> None:
        self.reads: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append(params)
        rows = [
            {
                "namespace": f"{org}-alice",
                "owner_email": "alice@example.com",
                "org": org,
                "password_hash": "same",
                "contact_email": "alice@example.com",
            }
            for org in ("beta", "acme")
        ]
        if "contact_email = {ident:String}" not in sql:
            return []
        if "org = {org:String}" in sql:
            rows = [r for r in rows if r["org"] == params["org"]]
        return rows


@pytest.fixture
def namespaces(monkeypatch: pytest.MonkeyPatch) -> _Namespaces:
    fake = _Namespaces()
    monkeypatch.setattr(login, "get_client", lambda: fake)

    async def verify(stored: str, password: str) -> bool:
        return stored == password

    async def as_is(identity: Any) -> Any:
        return identity

    monkeypatch.setattr(login, "verify_password_off_loop", verify)
    monkeypatch.setattr(login, "_with_org_admin", as_is)
    return fake


def test_a_password_signs_in_to_the_host_org_account(
    monkeypatch: pytest.MonkeyPatch, namespaces: _Namespaces
) -> None:
    unknown: list[str] = []

    async def timed(password: str) -> None:
        unknown.append(password)

    monkeypatch.setattr(login, "verify_as_unknown", timed)

    def sign_in(org: str) -> Any:
        bound = org_host.bind(org)
        try:
            return asyncio.run(login.resolve_user_credentials("alice@example.com", "same"))
        finally:
            org_host.unbind(bound)

    # Off an org host a sign-in names its org.
    named = login.resolve_user_credentials("alice@example.com", "same", org="beta")
    assert asyncio.run(named)[1] == "beta"
    assert sign_in("acme")[1] == "acme"
    assert sign_in("gamma") is None
    assert unknown == ["same"]  # timed as an unknown account
    assert [r.get("org") for r in namespaces.reads][-2:] == ["gamma", "gamma"]


def test_no_sign_in_post_answers_a_redirect(namespaces: _Namespaces) -> None:
    for base in (OWN, ACME):
        c = _client(base)
        r = c.post("/v1/auth/login", json={"identifier": "x@example.com", "password": "no"})
        assert r.status_code == 401
        r = c.post("/oauth/authorize", data={"client_id": "nobody", "redirect_uri": "x"})
        assert not 300 <= r.status_code < 400


# ── own origin ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Origin": ACME}, 422),  # admitted to the route, which refuses the empty body
        ({"Origin": f"https://beta.{SUFFIX}"}, 403),
        ({"Origin": OWN}, 403),
        ({"Origin": ACME, "Sec-Fetch-Site": "same-site"}, 403),
    ],
)
def test_an_org_host_is_its_own_origin(headers: dict[str, str], status: int) -> None:
    r = _client().post("/v1/auth/login", json={}, headers=headers)
    assert r.status_code == status


def test_an_org_host_takes_the_port_the_deployment_is_served_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behind the bundled proxy on :7777, which passes the Host without its port, the org
    host is served and its origin and issuer carry the port the browser used."""
    monkeypatch.setattr(settings, "public_base_url", "http://loom.local:7777")
    monkeypatch.setattr(settings, "org_host_suffix", "orgs.local")
    assert org_host.origin("acme") == "http://acme.orgs.local:7777"
    c = TestClient(_app(), base_url="http://acme.orgs.local", follow_redirects=False)
    meta = c.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == "http://acme.orgs.local:7777"
    origin = {"Origin": "http://acme.orgs.local:7777"}
    assert c.post("/v1/auth/login", json={}, headers=origin).status_code == 422
    assert c.post("/v1/auth/login", json={}, headers={"Origin": ACME}).status_code == 403


def test_the_own_host_origin_rule_is_unchanged() -> None:
    c = _client(OWN)
    assert c.post("/v1/probe", headers={"Origin": ACME}).status_code == 403
    assert c.post("/v1/probe", headers={"Origin": OWN, **_bearer(_token("a"))}).status_code == 200


def test_the_dashboard_referer_fallback_follows_the_org_host() -> None:
    from starlette.requests import Request as StarletteRequest

    from server.identity.app.dashboard_routes import _from_own_origin

    def page(referer: str) -> StarletteRequest:
        return StarletteRequest(
            {"type": "http", "headers": [(b"referer", referer.encode())], "method": "GET"}
        )

    bound = org_host.bind("acme")
    try:
        assert _from_own_origin(page(f"{ACME}/memories"))
        assert not _from_own_origin(page(f"{OWN}/memories"))
    finally:
        org_host.unbind(bound)
    assert _from_own_origin(page(f"{OWN}/memories"))


def test_a_drafts_review_link_opens_on_the_host_the_write_came_in_on() -> None:
    """Fails when the link an agent's write answers points a person on an org host at
    the deployment's own host, where their dashboard session is not."""
    from server.knowledge.app.drafts import review_link

    assert review_link("ns", "a.md", "d1").startswith(f"{OWN}/")
    bound = org_host.bind("acme")
    try:
        assert review_link("ns", "a.md", "d1").startswith(f"{ACME}/")
    finally:
        org_host.unbind(bound)


# ── the org host as an OAuth issuer ───────────────────────────────────────
def test_with_password_sign_in_the_org_host_is_its_issuer() -> None:
    c = _client()
    meta = c.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == ACME
    assert meta["token_endpoint"] == f"{ACME}/oauth/token"
    assert meta["authorization_endpoint"] == f"{ACME}/oauth/authorize"
    prm = c.get("/.well-known/oauth-protected-resource").json()
    assert prm["resource"] == f"{ACME}/mcp" and prm["authorization_servers"] == [ACME]
    device = c.post("/oauth/device_authorization", data={"client_id": "loom-cli"}).json()
    assert device["verification_uri"] == f"{ACME}/oauth/device"
    own = _client(OWN).get("/.well-known/oauth-authorization-server").json()
    assert own["issuer"] == OWN


def _code(org: str = "acme") -> tuple[str, dict[str, str]]:
    from tests.unit.test_oauth import _challenge

    verifier = "verifier-" + "x" * 40
    code = f"code-{org}-{len(oauth.store.keeper)}"
    asyncio.run(
        oauth.store.save_code(
            code,
            {
                "client_id": "loom-test",
                "redirect_uri": "http://127.0.0.1:9999/cb",
                "code_challenge": _challenge(verifier),
                "subject": "alice",
                "org": org,
                "namespaces": ["ns"],
                "roles": ["writer"],
                "exp": 2**40,
                "since": 0,
                "family": f"f-{code}",
                "upstream_refresh": "",
            },
        )
    )
    return code, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "http://127.0.0.1:9999/cb",
        "client_id": "loom-test",
        "code_verifier": verifier,
    }


def _claims(token: str) -> dict[str, Any]:
    claims = pyjwt.decode(token, options={"verify_signature": False})
    return {k: v for k, v in claims.items() if k not in ("jti", "iat", "exp", "sid")}


def test_a_code_yields_the_same_token_at_either_host() -> None:
    _, here = _code()
    _, there = _code()
    at_org = _client().post("/oauth/token", data=here).json()["access_token"]
    at_own = _client(OWN).post("/oauth/token", data=there).json()["access_token"]
    assert _claims(at_org)["iss"] == settings.jwt_issuer
    assert _claims(at_org) == _claims(at_own)


def test_a_refresh_at_the_org_host_rotates_and_revokes_there() -> None:
    _, form = _code()
    c = _client()
    refresh = c.post("/oauth/token", data=form).json()["refresh_token"]
    r = c.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": "loom-test"},
    )
    assert r.status_code == 200, r.text
    revoke = {"token": r.json()["refresh_token"], "client_id": "loom-test"}
    assert c.post("/oauth/revoke", data=revoke).status_code == 200


@pytest.mark.usefixtures("env_oidc")
def test_under_env_oidc_the_org_host_serves_its_own_oauth_endpoints() -> None:
    c = _client()
    prm = c.get("/.well-known/oauth-protected-resource").json()
    assert prm == {**prm, "resource": f"{ACME}/mcp", "authorization_servers": [ACME]}
    device = c.post("/oauth/device_authorization", data={"client_id": "loom-cli"}).json()
    assert device["verification_uri"] == f"{ACME}/oauth/device"
    assert c.get("/oauth/device").status_code == 200
    # An unknown client and an unknown grant are refused as such, not sent elsewhere.
    assert c.get("/oauth/authorize", params={"client_id": "x"}).status_code == 400
    bad = {"grant_type": "refresh_token", "refresh_token": "nope", "client_id": "loom-test"}
    assert c.post("/oauth/token", data=bad).status_code == 400
    assert c.post("/oauth/revoke", data={"token": "x", "client_id": "c"}).status_code == 200


@pytest.mark.usefixtures("env_oidc")
def test_under_env_oidc_the_mcp_challenge_names_the_org_host_metadata() -> None:
    from starlette.requests import Request as StarletteRequest

    from server.transport.mcp_auth import _oauth_challenge_header

    request = StarletteRequest({"type": "http", "headers": [], "method": "POST"})
    bound = org_host.bind("acme")
    try:
        header = _oauth_challenge_header(request)
    finally:
        org_host.unbind(bound)
    assert header == f'Bearer resource_metadata="{ACME}/.well-known/oauth-protected-resource"'
    assert OWN in _oauth_challenge_header(request)


@pytest.fixture
def acme_connection(monkeypatch: pytest.MonkeyPatch) -> Any:
    """acme serves its own sign-in connection, whose IdP's authorize page is
    `<issuer>/authorize`; beta has none."""
    from server.auth import oidc

    async def authorize_url(*, state: str, provider: oidc.Provider, **_: Any) -> str:
        return f"{provider.issuer}/authorize?state={state}"

    monkeypatch.setattr(oidc, "build_authorize_url", authorize_url)
    acme = org_connection_fake.connection("acme")
    org_connection_fake.serve(monkeypatch, acme)
    return acme


@pytest.mark.usefixtures("env_oidc", "acme_connection")
def test_under_env_oidc_an_org_host_with_its_own_connection_is_its_issuer() -> None:
    meta = _client().get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == ACME and meta["authorization_endpoint"] == f"{ACME}/oauth/authorize"
    prm = _client().get("/.well-known/oauth-protected-resource").json()
    assert prm["authorization_servers"] == [ACME]
    # beta has none: its host is its issuer too, and hands the IdP's round trip over.
    beta = _client(f"https://beta.{SUFFIX}").get("/.well-known/oauth-protected-resource").json()
    assert beta["authorization_servers"] == [f"https://beta.{SUFFIX}"]


@pytest.mark.usefixtures("acme_connection")
def test_a_password_sign_in_is_refused_in_an_org_with_its_own_connection(
    namespaces: _Namespaces,
) -> None:
    body = {"identifier": "alice@example.com", "password": "same"}
    refused = _client().post("/v1/auth/login", json=body)
    assert refused.status_code == 404 and "PASSWORD_LOGIN_SSO" in refused.text
    assert namespaces.reads == []  # refused before any account is read
    beta = _client(f"https://beta.{SUFFIX}").post("/v1/auth/login", json=body)
    assert beta.status_code == 200 and beta.json()["org"] == "beta"
    named = _client(OWN).post("/v1/auth/login", json=body | {"org": "acme"})
    assert named.status_code == 404


def _client_registered(c: TestClient) -> dict[str, str]:
    """The parameters of an authorize request of a client registered at `c`."""
    from tests.unit.test_oauth import _challenge

    redirect = "http://127.0.0.1:9999/cb"
    reg = c.post("/oauth/register", json={"redirect_uris": [redirect], "client_name": "t"})
    return {
        "client_id": reg.json()["client_id"],
        "redirect_uri": redirect,
        "response_type": "code",
        "code_challenge": _challenge("verifier-" + "x" * 40),
        "code_challenge_method": "S256",
        "state": "st",
    }


@pytest.mark.usefixtures("acme_connection")
def test_on_a_password_deployment_an_org_host_offers_its_orgs_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acme, beta = _client(), _client(f"https://beta.{SUFFIX}")
    idp = "https://idp.acme.example/authorize?"
    # The dashboard's SSO button, the MCP connect page and the device page all start at it.
    assert acme.get("/oauth/sso").headers["location"].startswith(idp)
    assert (
        acme.get("/oauth/authorize", params=_client_registered(acme))
        .headers["location"]
        .startswith(idp)
    )
    page = acme.get("/oauth/device").text
    assert "Continue with single sign-on" in page and 'name="password"' not in page
    # beta has none: the password forms as before, and no SSO button.
    assert beta.get("/oauth/sso").status_code == 404
    assert 'name="password"' in beta.get("/oauth/authorize", params=_client_registered(beta)).text
    assert 'name="password"' in beta.get("/oauth/device").text
    # Disabled, acme's host offers the password form again.
    org_connection_fake.serve(monkeypatch, org_connection_fake.connection("acme", enabled=False))
    assert acme.get("/oauth/sso").status_code == 404
    page = acme.get("/oauth/device").text
    assert 'name="password"' in page and "single sign-on" not in page


@pytest.mark.usefixtures("acme_connection")
def test_a_password_posted_for_an_org_with_its_own_connection_is_refused(
    namespaces: _Namespaces,
) -> None:
    own = _client(OWN)
    form = {"identifier": "alice@example.com", "password": "same"}
    for c, named in ((own, {"org": "acme"}), (_client(), {})):
        params = _client_registered(c)
        r = c.post("/oauth/authorize", data=params | form | named)
        assert r.status_code == 404 and "password_sign_in_disabled" in r.text
        user_code = c.post("/oauth/device_authorization", data={"client_id": "loom-cli"}).json()[
            "user_code"
        ]
        r = c.post("/oauth/device", data=form | named | {"user_code": user_code})
        if named:  # the own host's password form, naming acme
            assert r.status_code == 404 and login.ORG_SSO_ONLY in html.unescape(r.text)
        else:  # acme's host starts acme's own sign-in instead
            assert r.headers["location"].startswith("https://idp.acme.example/authorize?")
    assert namespaces.reads == []  # refused before any account is read
    # beta's password still signs in on the own host.
    r = own.post("/oauth/authorize", data=_client_registered(own) | form | {"org": "beta"})
    assert r.status_code == 302 and "code=" in r.headers["location"]


def test_a_code_redirect_names_the_issuer_of_the_host_the_client_called(
    monkeypatch: pytest.MonkeyPatch, namespaces: _Namespaces
) -> None:
    monkeypatch.setattr(scim, "refuses_subject", AsyncMock(return_value=False))
    form = {"identifier": "alice@example.com", "password": "same"}
    for base, named in ((ACME, {}), (OWN, {"org": "beta"})):
        c = _client(base)
        r = c.post("/oauth/authorize", data=_client_registered(c) | form | named)
        assert r.status_code == 302, r.text
        issuer = c.get("/.well-known/oauth-authorization-server").json()["issuer"]
        assert parse_qs(urlsplit(r.headers["location"]).query)["iss"] == [issuer] == [base]


@pytest.mark.parametrize(("decision", "answer"), [("approve", "code"), ("deny", "error")])
def test_a_consent_answer_after_a_hand_off_names_the_org_hosts_issuer(
    monkeypatch: pytest.MonkeyPatch, decision: str, answer: str
) -> None:
    from tests.unit.test_oauth import _consent_waiting

    ticket = _consent_waiting(monkeypatch, "http://127.0.0.1:9999/cb", "acme")
    c = _client()
    r = c.post("/oauth/authorize/approve", data={"ticket": ticket, "decision": decision})
    assert r.status_code == 302, r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    issuer = c.get("/.well-known/oauth-authorization-server").json()["issuer"]
    assert answer in q and q["iss"] == [issuer] == [ACME]


def _boot_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, org: str) -> dict[str, str]:
    """The dashboard boot snippet's sign-in flags on `org`'s host ('' : the own host)."""
    from starlette.requests import Request as StarletteRequest

    from server.identity.app import dashboard_routes

    (tmp_path / "index.html").write_text("<html><head></head><body></body></html>")
    monkeypatch.setattr(dashboard_routes, "_FRONTEND_DIST", tmp_path)
    request = StarletteRequest({"type": "http", "method": "GET", "path": "/", "headers": []})
    bound = org_host.bind(org)
    try:
        page = asyncio.run(dashboard_routes.dashboard_page(request))
    finally:
        org_host.unbind(bound)
    flags = dict(re.findall(r"window\.__LOOM_([A-Z_]+) = (.+?);", page.body.decode()))
    return {"sso": flags["SSO"], "self_signup": flags["SELF_SIGNUP"]}


@pytest.mark.usefixtures("acme_connection")
def test_the_dashboard_offers_an_orgs_connection_and_no_sign_up_it_would_refuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "self_signup", "open")
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    on, off = {"sso": "true", "self_signup": "false"}, {"sso": "false", "self_signup": "true"}
    assert _boot_flags(monkeypatch, tmp_path, "acme") == on
    assert _boot_flags(monkeypatch, tmp_path, "beta") == off
    assert _boot_flags(monkeypatch, tmp_path, "") == off
    # Sign-up lands in the self-signup org: where that org signs in through its own
    # connection, no host offers it.
    monkeypatch.setattr(settings, "self_signup_org", "acme")
    for org in ("beta", ""):
        assert _boot_flags(monkeypatch, tmp_path, org) == {"sso": "false", "self_signup": "false"}


# ── flows that finish on the own host ─────────────────────────────────────
def test_connected_accounts_start_on_the_own_host() -> None:
    from server.core.errors import register_exception_handler
    from server.identity.app import dashboard_routes
    from server.knowledge.app import connection_routes

    app = FastAPI()
    register_exception_handler(app)
    connection_routes.attach(app)
    dashboard_routes.attach(app)
    attach_browser_middleware(app)
    c = TestClient(app, base_url=ACME, follow_redirects=False)
    r = c.get("/settings/connected-accounts", params={"kind": "github"})
    assert r.status_code == 303
    assert r.headers["location"] == f"{OWN}/settings/connected-accounts?kind=github"
    token = _bearer(_token("acme"))
    assert c.post("/v1/worker-connect/start", headers=token).json() == {"status": "unavailable"}
    refused = c.post("/v1/connect/github/start", headers=token)
    assert refused.json()["detail"]["message"] == "the connected account is unavailable"


def test_no_cookie_names_a_domain() -> None:
    """Every cookie the server sets is host-only, so one set on an org host reaches no
    sibling org host."""
    for path in (ROOT / "server").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "set_cookie":
                assert "domain" not in {k.arg for k in node.keywords}, path


# ── the census of own-host URLs ───────────────────────────────────────────
# Every reader of the deployment's own address, classed: (a) an own-origin comparison
# and (b) a URL handed to a client of this host follow the org host; (c) a callback
# registered at an upstream provider, or a URL that must not depend on the request,
# keeps the deployment's own host; (d) configuration and boot checks, outside a request.
CENSUS = {
    "server/auth/oauth.py:own_issuer": "c",
    "server/auth/oauth.py:issuer": "b",
    "server/auth/oauth.py:idp_return_issuer": "b",
    "server/auth/oauth.py:authorize_submit": "b",
    "server/auth/oauth.py:connect_approve": "b",
    "server/auth/oauth.py:as_metadata": "b",
    "server/auth/oauth.py:prm_metadata": "b",
    "server/auth/platform_signin.py:start_hand_off": "c",
    "server/auth/oauth.py:_oidc_callback_url": "c",
    "server/auth/oauth.py:_offer_link": "c",
    "server/auth/platform_signin.py:_offer_choice": "c",
    "server/auth/platform_signin.py:_cell_origin": "c",
    "server/auth/oauth.py:token": "b",
    "server/auth/consent.py:page_origin": "b",
    "server/auth/device.py:device_authorization": "b",
    "server/auth/dpop.py:targets": "a",
    "server/auth/public_url.py:public_base_url": "c",
    "server/auth/public_url.py:own_origin": "b",
    "server/auth/public_url.py:on_own_host": "c",
    "server/auth/org_host.py:origin": "d",
    "server/auth/org_host.py:settings_problem": "d",
    "server/auth/self_signup.py:_base_url": "c",
    "server/auth/scim_routes.py:_resource": "c",
    "server/auth/oidc.py:validate_config": "d",
    "server/auth/single_user.py:reachable_only_locally": "d",
    "server/main.py:lifespan": "d",
    "server/main.py:_own_origin": "a",
    "server/main.py:web_refusal": "d",
    "server/core/cell.py:fingerprint_for": "d",
    "server/core/cell.py:settings_problem": "d",
    "server/transport/mcp_auth.py:_oauth_challenge_header": "b",
    "server/transport/mcp_server_card.py:server_card_route": "b",
    "server/cli/sso.py:_run": "c",
    "server/clients/connected_oauth.py:__post_init__": "d",
    "server/clients/connected_oauth.py:redirect_uri": "c",
    "server/memory/app/reminders.py:_turn": "c",
    "server/knowledge/app/source_push.py:callback_url": "c",
    "server/knowledge/app/connection_routes.py:worker_start": "c",
    "server/knowledge/app/connections.py:connect_url": "c",
    "server/knowledge/app/connected_accounts.py:client": "c",
    "server/knowledge/app/drafts.py:dashboard_origin": "b",
    "server/knowledge/app/composites.py:composite_origins": "c",
    "server/identity/app/admin_account_routes.py:sso_password_link": "b",
    "server/identity/app/me_service_accounts.py:_create_token": "b",
    "server/identity/app/dashboard_routes.py:_from_own_origin": "a",
    "server/identity/app/dashboard_routes.py:dashboard_page": "c",
    "server/identity/app/mail.py:link_base": "c",
    "server/identity/app/orgs.py:_claim_url": "c",
    "server/insights/app/security_canary.py:_precheck": "d",
    "server/insights/app/security_canary.py:_round": "c",
    "server/observability/problems.py:_exposure_problems": "d",
    "server/settings/__init__.py:inference_issuer": "c",
    "server/settings/__init__.py:_check_inference_identity": "d",
}
_READERS = re.compile(
    r"public_base_url\(|settings\.public_base_url|config\.public_base_url"
    r"|self\.public_base_url|settings\.oauth_issuer|config\.oauth_issuer|same_origin\("
    r"|[^_.\w]issuer\(request|oauth\.issuer\(|own_issuer\(|(?<![\w])own_origin\("
    r"|on_own_host\("
)


def _readers() -> set[str]:
    found = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("server/settings/catalog.py", "server/router/")):
            continue
        text = path.read_text()
        lines = text.splitlines()
        functions = [
            n
            for n in ast.walk(ast.parse(text))
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
        for number, line in enumerate(lines, 1):
            code = line.split("#", 1)[0]
            if not _READERS.search(code) or code.lstrip().startswith(("def ", "async def ")):
                continue
            inside = [f for f in functions if f.lineno <= number <= (f.end_lineno or 0)]
            if inside:
                found.add(f"{rel}:{max(inside, key=lambda f: f.lineno).name}")
    return found


def test_every_reader_of_the_own_address_is_classed() -> None:
    readers = _readers()
    assert sorted(readers - set(CENSUS)) == [], "class each new reader in CENSUS"
    assert sorted(set(CENSUS) - readers) == [], "drop CENSUS entries no code has"
