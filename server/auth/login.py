"""Password-based sign-in: verify email-or-namespace + password, mint a JWT
with the user's namespace set.

The namespace set is the namespaces the person owns (by contact email). It names no
grant: a sign-in reaches a standard namespace through the person's grant, and the
restricted gate counts the person's own sign-in as naming each restricted namespace of
its org (`AuthorizationClaims.own_sign_in`, `authz._check_restricted`), so the live
grant decides on every call. A grant made after the sign-in reaches from it once the grant
cache hears it, and a revoked one ends access, with no name on a 365-day token to outlive
either."""

from __future__ import annotations

import asyncio
import functools
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from server.auth import attempts, org_host, sign_in_client, tenancy
from server.auth.attempts import Attempts, address_key, client_address
from server.auth.claim_codes import UNCLAIMED_SQL, is_unclaimed
from server.auth.jwt import mint_token
from server.auth.passwords import hash_password, verify_password_off_loop
from server.core import pg, pg_registry, write_deadline
from server.core.ch import get_client, own_write_reads
from server.core.principals import subject_refusal

log = logging.getLogger(__name__)
router = APIRouter()

_JWT_TTL_SECONDS = 365 * 86400


# Credentials are `repr=False`: a model that reaches a log line or a
# traceback shows every field but these.
class LoginInput(BaseModel):
    # email or namespace name — looked up in that order
    identifier: Annotated[str, Field(min_length=1, max_length=320)]
    password: Annotated[str, Field(min_length=1, max_length=256, repr=False)]
    # The org whose account signs in; empty: the org host's, else LOOM_SELF_SIGNUP_ORG.
    # Ignored on an org host, which names its own.
    org: Annotated[str, Field(max_length=2048)] = ""


class LoginOutput(BaseModel):
    token: str = Field(repr=False)
    subject: str
    org: str
    namespaces: list[str]
    expires_at: datetime


# A signed-in person: (subject, org, namespaces, roles).
Identity = tuple[str, str, list[str], list[str]]

# Generic auth-failure message — never leak whether the account exists. It names the
# org field always, so it never says whether the account is in another org.
BAD_CREDENTIALS = (
    "Invalid email or password. An account of another org signs in with its org named, "
    "or on its org's host."
)
_BAD_CREDS = {"code": "AUTH_INVALID", "message": BAD_CREDENTIALS}
# Why an account whose login handle no Loom token carries signs in to nothing
# (`handle_refusal`).
RESERVED_HANDLE = (
    "no Loom token carries this account's login handle, so it signs in to nothing; ask "
    "your Loom operator for an account under another handle"
)
# Why a password is refused for an org that signs in through its own identity provider.
ORG_SSO_ONLY = "this org signs in through its identity provider; use its org host"

# Failed sign-ins per identifier (guessing one account's password) and per
# client address (spraying many accounts), per 15 minutes. Each attempt is
# recorded and recounted before its password is checked, so a concurrent burst
# reaches the check at most `limit` times.
_by_identifier = Attempts("login.identifier", 10, 900)
_by_address = Attempts("login.address", 50, 900)


class LoginThrottled(Exception):
    """Too many failed sign-ins for this identifier or address; retry later."""

    retry_after_s = 900
    message = "Too many failed sign-ins; try again later."


class LoginBusy(LoginThrottled):
    """This process is checking as many sign-ins as it takes at once; retry shortly."""

    retry_after_s = 1
    message = "Too many sign-ins at once; try again in a second."


class SignInUnavailable(Exception):
    """A sign-in could not read or write what it needs; retry later."""


@functools.cache
def _unknown_account_hash() -> str:
    """A real argon2id hash of a random secret, verified against when no
    account matches, so an unknown identifier costs one full hash like a
    wrong password does. A malformed placeholder would be rejected in
    microseconds, which tells an attacker which accounts exist."""
    return hash_password(secrets.token_urlsafe(24))


async def verify_as_unknown(password: str) -> None:
    """One full hash against no account, so a miss costs what a wrong password does."""
    await verify_password_off_loop(await asyncio.to_thread(_unknown_account_hash), password)


def password_org(named: str = "") -> str:
    """The org a password sign-in reads accounts in: the org host's, else the one the
    request names, else LOOM_SELF_SIGNUP_ORG. Never every org."""
    from server.settings import settings

    return org_host.current() or named.strip() or settings.self_signup_org


async def resolve_user_credentials(
    identifier: str, password: str, *, address: str = "", org: str = ""
) -> Identity | None:
    """Verify (email-or-namespace + password) → (subject, org, namespaces, roles).

    Shared by /v1/auth/login and the OAuth /authorize endpoint so the two can't
    drift on identity / namespace-set / admin-role resolution. Returns None on
    bad credentials (caller picks the error shape); raises LoginThrottled past
    the failure limit for the identifier or `address`. Always runs one
    password hash so response timing doesn't leak account existence. Only the
    accounts of one org are candidates (`password_org` of `org`).
    """
    ident = identifier.strip().lower()
    in_org = password_org(org)
    return await throttled(ident, address, lambda: _check_credentials(ident, password, in_org))


async def throttled[T](
    ident: str, address: str, check: Callable[[], Awaitable[T | None]]
) -> T | None:
    """Run `check` of a secret for `ident` under the sign-in limits: it counts
    as a failure unless it answers something. Raises LoginThrottled past the
    limit for `ident` or `address`, LoginBusy when no check slot frees."""
    by_address = [(_by_address, address_key(address))] if address else []
    gates = [(_by_identifier, ident), *by_address]
    try:
        async with attempts.slot():
            admitted = await attempts.admit(gates)
            if admitted is None:
                raise LoginThrottled
            try:
                resolved = await check()
            except BaseException:
                # A check that crashed (a ClickHouse timeout) judged nothing.
                await _release_quietly(admitted)
                raise
            if resolved is not None:
                await attempts.release(admitted)
            return resolved
    except attempts.Busy as e:
        raise LoginBusy from e


async def _release_quietly(admitted: attempts.Admission) -> None:
    try:
        await attempts.release(admitted)
    except Exception as e:  # noqa: BLE001 — the check's own error is the one to raise
        log.warning("login: could not release a crashed attempt: %s", e)


async def _head_credentials(ident: str, org: str) -> list[dict[str, Any]]:
    """`_check_credentials`' rows from the Postgres head: the active password accounts of
    `org` whose email is `ident`, else the one it names, but an unclaimed agent's."""
    columns = ("namespace", "owner_email", "org", "password_hash", "contact_email", "tags")
    for match in (pg_registry.exactly("contact_email", "$2"), "namespace = $2"):
        rows = await pg_registry.select(
            columns, f"org = $1 AND {match} AND active AND password_hash <> ''", org, ident
        )
        rows = [r for r in rows if not is_unclaimed(r)]
        if rows:
            return rows
    return []


async def _check_credentials(ident: str, password: str, org: str) -> Identity | None:
    if not ident:
        # Agent accounts name no email: a blank identifier would test the
        # password against every one of them. Timed as an unknown account.
        await verify_as_unknown(password)
        return None
    ch = get_client()
    # An unclaimed agent's claim code is no password: it only claims
    # (`server.identity.app.agent_claim`), and its row is timed as unknown here.
    # Email first (one email may own several namespaces → mint with all of them).
    # Both reads name the org, so another org's row is never read, nor picked when the same
    # password verifies it; the name fallback is then a primary-key read.
    params = {"ident": ident, "org": org}
    if pg.enabled():
        rows = await _head_credentials(ident, org)
    else:
        rows = await ch.query_all(
            """
            SELECT namespace, owner_email, org, password_hash, contact_email
            FROM loom.namespaces FINAL
            WHERE org = {org:String} AND contact_email = {ident:String} AND active = 1
              AND password_hash != '' AND NOT {unclaimed}
            """.replace("{unclaimed}", UNCLAIMED_SQL),
            params=params,
        )
        if not rows:  # fallback: identifier is a namespace name
            rows = await ch.query_all(
                """
                SELECT namespace, owner_email, org, password_hash, contact_email
                FROM loom.namespaces FINAL
                WHERE org = {org:String} AND namespace = {ident:String} AND active = 1
                  AND password_hash != '' AND NOT {unclaimed}
                """.replace("{unclaimed}", UNCLAIMED_SQL),
                params=params,
            )
    if not rows:
        await verify_as_unknown(password)
        return None
    # The password proves one credential, not every row that shares the
    # email or name: sign in as the row it verifies, and mint only the
    # namespaces behind that same stored hash in that same org. Another
    # password row for the address (a sign-up race, another org) stays out.
    primary = None
    for r in rows:
        if await verify_password_off_loop(r["password_hash"], password):
            primary = r
            break
    if primary is None:
        return None
    same_credential = [
        r
        for r in rows
        if r is not primary
        and r["org"] == primary["org"]
        and r["password_hash"] == primary["password_hash"]
    ]
    return await _with_org_admin(_identity_from_rows([primary, *same_credential]))


async def _with_org_admin(identity: Identity) -> Identity:
    """A resolved identity with `org_admin` for the holder of a live org admin row
    (password and OIDC share it so the two never drift on the role)."""
    subject, org, namespaces, roles = identity
    if roles == ["writer"] and await _org_admin(subject, org):
        roles = ["org_admin"]
    return subject, org, namespaces, roles


async def roles_at_issue(
    subject: str,
    org: str,
    roles: list[str],
    *,
    read_must_answer: bool = False,
    from_connection: bool = False,
) -> tuple[list[str], int]:
    """`roles` as a token issued now may carry them, and that issue time: org_admin only
    when the org admin row, read after the time was taken, is live. For a mint whose roles
    an earlier request read. A removal the read misses landed after the issue time, so its
    cutoff ends the token. A failed read answers writer, or with `read_must_answer` raises:
    a mint that saves its roles for later refreshes must not save a demotion. A session of
    an org sign-in connection (`from_connection`) holds org_admin through the connection's
    admin group, which its sign-in and each refresh read, so its roles stand."""
    issued_at = int(time.time())
    if "org_admin" in roles and not from_connection:
        read = _holds_org_admin if read_must_answer else _org_admin
        roles = ["org_admin"] if await read(subject, org) else ["writer"]
    return roles, issued_at


async def _holds_org_admin(subject: str, org: str) -> bool:
    """Whether `subject` holds a live org admin row of `org` (an owner claim it redeemed,
    docs/architecture/cells.md "Owner claims", or an org admin or platform admin made it
    one), read as of every removal that returned.
    A failed read raises."""
    from server.core import org_admins

    with own_write_reads():
        return await org_admins.is_admin(org, subject)


async def _org_admin(subject: str, org: str) -> bool:
    """`_holds_org_admin`, with a failed read answering no: the sign-in goes on with writer,
    the lesser role."""
    try:
        return await _holds_org_admin(subject, org)
    except Exception:  # noqa: BLE001 — a sign-in never fails on this read; writer is the lesser role
        log.warning("login: org admin read failed for %r in %r; signing in as writer", subject, org)
        return False


def _identity_from_rows(rows: list[dict[str, Any]], *, verified_email: str = "") -> Identity:
    """Map matched loom.namespaces rows → (subject, org, namespaces, roles).

    Shared by password login and OIDC so the two can't drift on identity /
    namespace-set / admin-role resolution. `verified_email` is the address an
    identity provider vouched for; password login has none.
    """
    primary = rows[0]
    subject = primary["owner_email"]
    namespaces = sorted({r["namespace"] for r in rows})
    return (
        subject,
        primary["org"],
        namespaces,
        platform_roles(subject, verified_email=verified_email),
    )


def platform_roles(subject: str, *, verified_email: str = "") -> list[str]:
    """`["platform_admin"]` when LOOM_PLATFORM_ADMINS names this principal,
    else `["writer"]`.

    An email entry matches only an email an identity provider verified:
    self-signup never verifies `contact_email`, so matching it would let anyone
    who types an operator's address first become platform admin. A handle entry
    (no `@`) matches the login subject, which first-claim signup binds to one
    account.
    """
    from server.settings import settings

    admins = settings.platform_admins_set
    handle = subject.strip().lower()
    email = verified_email.strip().lower()
    if ("@" not in handle and handle in admins) or (email and email in admins):
        return ["platform_admin"]
    return ["writer"]


async def refreshed_roles(subject: str, org: str, roles: list[str]) -> list[str] | None:
    """The roles an OAuth refresh may carry now, or None when the subject has
    no active account left in `org` (deactivated, claim-released) — the refresh
    chain ends there. Re-derived from LOOM_PLATFORM_ADMINS, so removing a host demotes
    their next refresh; org_admin is kept as the grant carried it, and the mint reads
    its row (`roles_at_issue`). A refresh never promotes. An account's stored
    email counts only when it is verified (`VERIFIED_EMAIL_SQL`), as at sign-in
    (`platform_roles`)."""
    if pg.enabled():
        row = await _refreshed_account(org, subject)
    else:
        from server.core.grant_sql import VERIFIED_EMAIL_SQL

        row = await get_client().query_one(
            """
            SELECT count() AS accounts,
                   -- an owner's other rows (a personal namespace) name no email
                   anyIf(contact_email, contact_email != '' AND {verified}) AS verified_email
            FROM loom.namespaces FINAL
            WHERE org = {org:String} AND owner_email = {sub:String} AND active = 1
            """.replace("{verified}", VERIFIED_EMAIL_SQL),
            params={"org": org, "sub": subject},
        )
    row = row or {}  # typed optional; the aggregate answers one row, a count of 0 for none
    if not int(row.get("accounts") or 0):
        return None
    if "platform_admin" not in roles:
        return ["org_admin"] if "org_admin" in roles else ["writer"]
    return platform_roles(subject, verified_email=str(row.get("verified_email") or ""))


async def _refreshed_account(org: str, subject: str) -> dict[str, Any] | None:
    """`refreshed_roles`' read on the registry's and the links' heads: how many active
    accounts of `org` `subject` owns, and the verified email of one."""
    from server.core import pg_grants

    rows = await pg.fetch_rows(
        "SELECT count(*) AS accounts, min(n.contact_email) FILTER (WHERE n.contact_email <> ''"
        f" AND {pg_grants.VERIFIED_EMAIL}) AS verified_email FROM loom.namespaces AS n"
        f" WHERE n.org = $1 AND {pg_registry.exactly('n.owner_email', '$2')} AND n.active",
        org,
        subject,
    )
    return rows[0] if rows else None


async def resolve_identity_for_email(
    email: str, *, org: str = "", platform_org: str = ""
) -> Identity | None:
    """Map an externally-verified email (e.g. an OIDC id_token's) to a loom
    identity. No password — the IdP already authenticated the user. Matches
    active SSO-only accounts (no password) by contact_email, and password
    accounts linked to the email (`sso_links`). An unlinked password account
    is never matched: self-signup takes any typed email unverified, so
    matching it would hand a stranger's namespace to whoever owns the address
    at the IdP. None when nothing matches. With `org`, for that org's own sign-in
    connection: only `org`'s accounts, and no platform role; else the deployment
    IdP's view (`sso_links.reach`), within `platform_org` alone when a sign-in under
    `oidc_jit_org_mode=personal` names the org it signs in to, so an email with accounts
    in several orgs signs in to the one named.
    """
    from server.auth import pg_sso_links, sso_links

    ident = email.strip().lower()
    if not ident:  # rows with no email (agents', bots') are nobody's to sign in as
        return None
    if pg.enabled():
        reach = await sso_links.reach(org, platform_org=platform_org)
        rows = await pg_sso_links.reaching(ident, reach)
    else:
        seen = sso_links.scope(org, platform_org=platform_org)
        rows = await get_client().query_all(
            f"""
            SELECT namespace, owner_email, org, password_hash, contact_email
            FROM loom.namespaces FINAL
            WHERE contact_email = {{ident:String}} AND active = 1{seen.rows}
              AND (password_hash = '' OR (org, namespace) IN (
                  SELECT org, namespace FROM loom.sso_links FINAL
                  WHERE email = {{ident:String}} AND linked = 1{seen.links}
              ))
            ORDER BY org, namespace
            """,
            params={"ident": ident, **seen.params},
        )
    if not rows:
        return None
    # Fail closed on cross-org ambiguity: an externally-verified email must map
    # to exactly one org, else we can't safely choose the caller's tenant (a
    # namespace in another org sharing this contact_email could otherwise
    # capture the login). Same email may own several namespaces in ONE org.
    if len({r["org"] for r in rows}) > 1:
        return None
    # Likewise two owners (a password account linked beside another's): the
    # first row's subject would win, and with it the other's namespaces.
    if len({r["owner_email"] for r in rows}) > 1:
        return None
    # An org's IdP vouches within its org only: no platform role from its email.
    return await _with_org_admin(_identity_from_rows(rows, verified_email="" if org else ident))


@router.post("/v1/auth/login", response_model=LoginOutput)
async def login(input: LoginInput, request: Request) -> LoginOutput:
    # With SSO on, the identity provider is the only way in: a local password
    # would skip its MFA and outlive a deactivation there. An operator who is
    # locked out mints a token on the host (`loom mint-token`).
    org = password_org(input.org)
    if refusal := await sso_only_refusal(org):
        raise HTTPException(
            status_code=404, detail={"code": "PASSWORD_LOGIN_SSO", "message": refusal}
        )
    # Before the role read in `resolve_user_credentials`: a removal of the org admin row
    # that read misses postdates the token, so its cutoff ends it.
    issued_at = int(time.time())
    try:
        resolved = await resolve_user_credentials(
            input.identifier, input.password, address=client_address(request), org=org
        )
    except LoginThrottled as e:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "RATE_LIMITED",
                "message": e.message,
            },
            headers={"Retry-After": str(e.retry_after_s)},
        ) from e
    if resolved is None:
        raise HTTPException(status_code=401, detail=_BAD_CREDS)
    subject, org, namespaces, roles = resolved
    if refused := handle_refusal(subject):
        raise HTTPException(
            status_code=403,
            detail={"code": "AUTH_INSUFFICIENT", "message": refused, "reason": "public_reserved"},
        )
    await refuse_unadmitted_org(org)
    token = mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=roles,
        ttl_seconds=_JWT_TTL_SECONDS,
        is_service_account=False,
        issued_at=issued_at,
        sign_in_client=sign_in_client.DASHBOARD,
        credential_kind="person",
    )
    expires_at = datetime.fromtimestamp(issued_at + _JWT_TTL_SECONDS, UTC).replace(tzinfo=None)
    return LoginOutput(
        token=token,
        subject=subject,
        org=org,
        namespaces=namespaces,
        expires_at=expires_at,
    )


def handle_refusal(subject: str) -> str:
    """Why the account signed in as `subject` gets no token, '' when it may: no Loom token
    carries its login handle (`subject_refusal`), as for `public`, which an older build let
    an account take before it was reserved. Every sign-in checks it before its mint."""
    return RESERVED_HANDLE if subject_refusal(subject) else ""


async def refuse_unadmitted_org(org: str) -> None:
    """Refuse a sign-in to `org` as a call in it is refused (`tenancy.check_registry`):
    403 ORG_SUSPENDED for an org that is suspended or being deleted, 404 ORG_NOT_FOUND for
    one the required registry has no row for, 503 when the registry cannot be read. A sign-in
    that mints a person's token checks it first, so nobody gets one that every call refuses."""
    write_deadline.start()  # before the check that admits the org
    await tenancy.check_registry(org)


async def sso_only_refusal(org: str) -> str:
    """Why a password or a sign-up is refused in `org`: the deployment signs in through
    its identity provider, or the org through its own (`org_connections.sso_only`); ''
    when neither does."""
    from server.auth import org_connections
    from server.settings import settings

    if settings.oauth_login_provider == "oidc":
        return "this deployment uses SSO; sign in via your identity provider"
    if await org_connections.sso_only(org):
        return ORG_SSO_ONLY
    return ""


def attach(app: Any) -> None:
    app.include_router(router)
