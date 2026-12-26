"""Service-account JWT mint + verify (HS256 shared-secret, RS256 via JWKS).

`exp` is optional: tokens are indefinite unless the minter passes
`ttl_seconds`. Revoke every token of a key with `loom signing-key retire`;
revoke one through `loom revoke-token` (server/auth/revocation.py): by its
`jti` (every token minted here carries one), by its `sub`, or by `sub` with an
issued-before cutoff that spares a re-mint.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import jwt

from server.auth import bot_flags, org_host
from server.auth.authz import ACCOUNT_STATE_UNREAD, Role, grant_role
from server.auth.bot_flags import NO_FLAGS, BotFlags
from server.auth.sign_in_client import CLAIM as SIGN_IN_CLIENT_CLAIM
from server.auth.sign_in_client import DASHBOARD as DASHBOARD_SIGN_IN
from server.core import claim_conditions
from server.core.listed_names import quoted_name
from server.core.principals import BLANK_SUBJECT, CREDENTIAL_KINDS, subject_refusal
from server.settings import EndUserIssuer, settings

if TYPE_CHECKING:
    from server.auth.org_issuers import OrgIssuer


class TokenError(Exception):
    """Raised when a token is malformed, expired, or signed with the wrong key.
    `reason` is the bounded label `loom.auth.refusals` counts it under."""

    reason = "invalid"

    def __init__(self, message: str = "", *, reason: str = "") -> None:
        super().__init__(message)
        if reason:
            self.reason = reason


class DevSigningSecretRefused(RuntimeError):
    """A deployment with auth on is signing with the checked-in dev secret."""


# The instance label the local compose stack (`make dev`) sets: the one
# deployment profile allowed to sign with the checked-in dev secret.
DEV_PROFILE_LABEL = "deploy:dev"


def require_real_signing_secret(
    *,
    deployment: bool,
    instance_label: str,
    auth_required: bool,
    dev_secret: bool,
) -> None:
    """Refuse to start a deployment (`LOOM_DEPLOYMENT=1`) that requires auth
    while its root secret (`LOOM_JWT_SECRET`) is the checked-in dev default:
    anyone who has read the repository can mint tokens it accepts and open the
    credentials and signing keys it seals. The local compose stack
    (`LOOM_INSTANCE_LABEL=deploy:dev`) is the explicit exception; processes
    that are not the deployment (tests, isolated servers, CLIs) are not
    refused, and `loom doctor` / `/v1/health` still flag them."""
    if not (deployment and auth_required and dev_secret):
        return
    if instance_label.strip() == DEV_PROFILE_LABEL:
        return
    raise DevSigningSecretRefused(
        "refusing to start: auth is required and LOOM_JWT_SECRET is the checked-in dev "
        "default, which anyone can mint accepted tokens with. Set it to a private value; "
        f"the local dev stack (LOOM_INSTANCE_LABEL={DEV_PROFILE_LABEL}) is the only "
        "deployment exempt."
    )


class AuthUnavailable(TokenError):
    """The token may be valid, but this process cannot judge it yet: a
    retryable 503 AUTH_UNAVAILABLE, never a 401, sent with `Retry-After:
    retry_after_s`."""

    reason = "unavailable"
    retry_after_s = 5
    # Raised by a check of a delegation token's own (its bot's row, the person's account,
    # the revocation list read for it): its 503 also counts
    # `loom.auth.delegation{outcome="unavailable"}` (`metrics.record_auth_refusal`).
    delegation = False


class BotFlagsPending(AuthUnavailable):
    """The bot's token carries a flag this build does not enforce
    (`bot_flags.check_enforced`). A replica that enforces it serves the token, so the
    refusal clears once the rollout ends."""

    reason = "bot_flags_pending"
    retry_after_s = 30

    def __init__(self, names: frozenset[str]) -> None:
        super().__init__(
            f"this server does not enforce this bot's flags yet ({', '.join(sorted(names))}); "
            f"retry in {self.retry_after_s} s"
        )


class RevocationUnavailable(AuthUnavailable):
    """This process has not loaded the revocation list, or its copy is older
    than `jwt_revocation_max_stale_seconds`, so it cannot tell whether the
    token was revoked. The list loads on the next refresh."""


class CellUnavailable(AuthUnavailable):
    """The cell gate refuses this process (`server.core.cell.gate_reason`): a cell whose
    own rows are unread or do not accept its configuration, or a process with LOOM_CELL
    unset that its deployment's cell state gates. It judges no token."""


class KeyringUnavailable(AuthUnavailable):
    """This process has not read the signing keyring yet, or not within
    `jwt_revocation_max_stale_seconds`, so a retired kid may not be known."""


class SealingRootUnavailable(KeyringUnavailable):
    """The token's signing key may be sealed under the sealing root, which the key manager
    has not unwrapped in this process (`server.auth.sealing`): the keyring is read again
    once it answers."""

    retry_after_s = 30

    def __init__(self, kid: str) -> None:
        super().__init__(
            f"signing key {kid!r} does not open until the key manager unwraps the sealing "
            "root; retry shortly"
        )


def _key_fingerprint(key: Any) -> str:
    value = key.encode() if isinstance(key, str) else key
    if not isinstance(value, bytes):
        from cryptography.hazmat.primitives import serialization

        value = key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True, repr=False)
class SigningAuthority:
    """The successful verifier's identity, not a bearer or a stored signing key."""

    issuer: str
    kid: str
    algorithm: str
    fingerprint: str

    def current(self) -> bool:
        from server.auth import keyring

        return (
            keyring.loaded()
            and not keyring.stale()
            and self.issuer in settings.trusted_issuers()
            and self.algorithm in keyring.ALGORITHMS
            and bool(self.fingerprint)
            and any(
                secrets.compare_digest(self.fingerprint, _key_fingerprint(key))
                for key in keyring.verification_keys(self.kid, self.algorithm)
            )
        )


@dataclass(frozen=True)
class AuthorizationClaims:
    """Verified claim metadata, without making it an incoming request principal."""

    subject: str  # effective subject (post-impersonation if any)
    org: str
    namespaces: tuple[str, ...]  # readable namespaces (the `namespaces` claim)
    # The `roles` claim as minted, at viewer on a `read_only` token (`bot_flags`); checks
    # count `wielded_roles`.
    roles: tuple[Role, ...]
    is_service_account: bool
    # `ns_write` claim. Empty => writable wherever readable. Set => the only
    # scope new rows may be written to, so read-down inheritance is safe (a
    # child token reads its parent's namespace but cannot write into it).
    write_namespaces: tuple[str, ...] = ()
    # `ns_roles` claim: per-namespace effective role (namespace -> role name),
    # capped at the minter's live grant at mint time (and read at viewer on a
    # `read_only` token, `bot_flags`). When set, it is the
    # AUTHORITATIVE per-namespace role — a flat `roles` does not apply to
    # every namespace in the claim (that would let a reader token write).
    # Empty => flat token: fall back to flat `roles` + grant lookup. A flat
    # token leaves the claim out or sends null: the verifier refuses any other
    # claim that is not an object with at least one entry.
    # Priority/order lives in `namespaces` (a list), not here.
    ns_roles: tuple[tuple[str, str], ...] = ()
    # Bearer's real subject under X-Loom-On-Behalf-Of (`subject` holds the one it acts
    # for); the gate refuses a subject it may not act for (`authz.check_acted_for`).
    impersonated_by: str = ""
    # `read_scope` claim: the widest read this token may make inside a
    # namespace it holds — "" / "namespace" (every row: membership is the read
    # boundary), "own_user" (rows of the user_id the request names), or
    # "own_session" (rows of the session_id the request names). A request may
    # narrow further, never widen (server/identity/domain/read_scope.py).
    read_scope: str = ""
    # `read_user_id` claim: pins the token to ONE end user. Reads are filtered
    # to that user_id whatever the body says; a body naming another user is
    # refused. For the one-token-many-users agent shape, mint one per user.
    read_user_id: str = ""
    # The credential's id for the exposure and audit ledgers, so "which
    # credential read these keys" has an answer finer than `actor`: the `jti`
    # when the token carries one (every token `mint_token` issues does), else
    # sha256(token)[:16] for a token without one or from another issuer.
    # Revocation keys on jti/sub in loom.revoked_tokens, so this id is also
    # the revocation handle.
    token_id: str = ""
    # `consumer` claim: the client this credential speaks for,
    # bound at mint time. Overrides the request's own `consumer` field the way
    # the `traffic_class` claim overrides the request's hint (the claim ranks
    # first); rows it stamps read `consumer_source = claimed`. '' = the
    # request's field, else the subject class, and the row reads self-reported.
    consumer: str = ""
    # `capture_origin` claim: the integration a captured credential writes as
    # (claude-code | codex), stamped on its rows; '' = none. Never delegated.
    capture_origin: str = ""
    # `traffic_class` claim: the operator's override of the
    # class every request under this token runs as, or the class of the
    # answer an assistant answer token serves — production | interactive |
    # bench | background. '' = the namespace row (then the request's hint,
    # then interactive) decides.
    traffic_class: str = ""
    # Delegation chain (server/auth/delegation.py). `parents`: the token ids
    # of every ancestor token, root first, and the sign-in session of a
    # third-party MCP client that minted it; revoking any of them kills this
    # token. `creator`: the root principal whose live grants and account this
    # token is rechecked against on every request. '' = not a delegated token.
    # `parent_subjects`: the ancestors' `sub`s, in the same order, so revoking
    # an ancestor by subject (a service account's revoke) kills this token too.
    # `parent_iats`: each ancestor's `iat`, aligned with `parent_subjects`, so
    # an issued-before cutoff on an ancestor is judged by that ancestor's age.
    parents: tuple[str, ...] = ()
    parent_subjects: tuple[str, ...] = ()
    parent_iats: tuple[int, ...] = ()
    creator: str = ""
    # Explicit personal-agent or answer token; delegation never inherits this claim.
    reads_as_creator: bool = False
    # `live_accounts` claim: a personal agent token (with `reads_as_creator`) runs live legs
    # of its creator's connected accounts and on-behalf-of upstreams as its creator
    # (`reader_identity.live_accounts_subject`). Signed at mint, missing means false; set
    # without `reads_as_creator` it names nobody. Delegation never inherits this claim.
    live_accounts: bool = False
    # The answer token of a bot's own token: its tool calls read mirrored lists through the
    # labels the bot's row declares, as that token does (`reader_identity.bot_name`).
    # Delegation never inherits this claim.
    reads_as_bot: bool = False
    # `ceiling_bound` claim: the token's own roles bound every read of its creator's, a
    # code repository's included, which a delegated token otherwise reads through its
    # creator's grant alone (`authz._check_delegated`). Set for a strict bot acting for a
    # person (`gateway.effective_auth`) and carried to the tokens it mints.
    ceiling_bound: bool = False
    # The bridge fixes the caller's session-protection promise for one answer.
    session_protection: bool = False
    # A marked answer's fixed mirror admission, separate from its caller's promise.
    answer_mirrors: bool = False
    # `saves_to` claim: where a list token's calls that name no namespace save,
    # chosen at mint and read by `caller_home._pick_default`; '' = none recorded.
    saves_to: str = ""
    # `sid` claim: the sign-in session (server/auth/oauth.py) an hour-long
    # access token belongs to. Revoking it ends every token of the session;
    # '' = a token minted outside a sign-in session.
    session_id: str = ""
    # `fps` claim: the session is Loom's own sign-in (`loom login`, the
    # dashboard), whose children may outlive it (`delegation._child_ttl`);
    # False for a session a third-party client holds.
    first_party: bool = False
    # `cl` claim: the sign-in that minted the token, `dashboard` for the dashboard's
    # (`server.auth.sign_in_client`); '' for any other token.
    sign_in_client: str = ""
    # The agent an end-user token names (`agent:<id>`, signed by its issuer),
    # whose grants on a collection the request also holds; '' otherwise.
    agent_principal: str = ""
    # `bot_flags` claim: a registered bot's narrowing and run flags (`BotFlags.in_token`),
    # copied from its row at mint (server/auth/bot_flags.py); NO_FLAGS for every other
    # token. A `read_only` one holds `roles`, `ns_roles` and `ns_working` at viewer
    # (`verify_token`).
    bot_flags: BotFlags = NO_FLAGS
    # A delegation token's bot (`act.sub`, `sa:<bot>`), which reads as the person in
    # `subject` under their consent `delegation_id` (server/auth/consent.py); '' on every
    # other token. Kept apart from `impersonated_by`, so mirrored documents read as the
    # person (`reader_identity.reader_subject`).
    act: str = ""
    delegation_id: str = ""
    # `ns_working` claim of a delegation token: the bot's own role, at most writer, on each
    # of its working namespaces when the token was issued (viewer on a `read_only` token).
    # Only the working rule reads it, as its ceiling there (`working.working_role`): no
    # other check counts it, so it admits nothing where the rule does not apply, and a
    # child never inherits it. Empty on every other token.
    working_roles: tuple[tuple[str, str], ...] = ()
    # `cnf.jkt` claim: the thumbprint of the proof key the token is bound to (RFC 9449),
    # served only with a proof of that key (`server.auth.dpop.enforce`); '' for a bearer
    # token. Never carried to a token minted from this one.
    bound_key: str = ""
    # `delegation_group` claim: the group whose org admin consented for the bot to read as
    # its members (`consent.exchange_for_member`); every request checks the person is still
    # in it (`consent.verify`). '' for a person's own consent and every other token.
    delegation_group: str = ""
    # `aud_principal` claim: the audience every content read of the token is answered for
    # (server/auth/reach.py), as a request names it; '' for a token bound to none.
    aud_principal: str = ""
    # `ck` claim: the kind of credential the token is (`principals.CREDENTIAL_KINDS`), which
    # decides the label rules its writes follow; '' for a token minted without one, whose
    # kind is inferred from its other claims (server/memory/domain/labels.py).
    credential_kind: str = ""
    # `iat` as unix seconds; None for an identity no token backs (dev mode).
    issued_at: int | None = None
    # `exp` as unix seconds; None for a token without one.
    expires_at: int | None = None
    # Filled only by the normal verifier after it finds the actual successful key.
    signing_authority: SigningAuthority | None = field(default=None, repr=False)

    def has_role(self, required: Role) -> bool:
        return any(r.value >= required.value for r in self.wielded_roles)

    @property
    def wielded_roles(self) -> tuple[Role, ...]:
        """`roles` as every check counts them. `platform_admin` spans every org, so it
        counts only on a token whose principal wields it itself: an unscoped token (no
        `ns_roles`) that acts for no other subject and was made from no other token (no
        `creator` or `parents`), minted outside a sign-in session or in one of Loom's own
        (`first_party`: the dashboard, `loom login`). On any other token, a third-party
        client's session included, it counts as `writer`, the role a sign-in carries
        without it (`login.platform_roles`): an admin reach over every org would let such
        a token grant lasting access anywhere. On an org host (`server.auth.org_host`) it
        counts as `org_admin`, and the token acts in the host's org alone: one of that org is
        its org admin there, one of `*` the org admin of no org (`authz.org_admin_of`)."""
        if Role.PLATFORM_ADMIN not in self.roles:
            return self.roles
        if self.wields_platform_admin and not org_host.current():
            return self.roles
        lowered = Role.ORG_ADMIN if self.wields_platform_admin else Role.WRITER
        return tuple(lowered if r is Role.PLATFORM_ADMIN else r for r in self.roles)

    @property
    def wields_platform_admin(self) -> bool:
        """Whether a `platform_admin` this token holds counts off an org host: its
        principal wields it itself (`wielded_roles`)."""
        return Role.PLATFORM_ADMIN in self.roles and self.principal_own

    @property
    def principal_own(self) -> bool:
        """Whether its principal uses this token itself, the condition for an authority
        over other people's namespaces (platform reach, an org admin's reach): no
        `ns_roles`, acting for no other subject, made from no other token (no `creator`
        or `parents`), and minted outside a sign-in session or in one of Loom's own
        (`first_party`: the dashboard, `loom login`)."""
        return not (self.ns_roles or self.impersonated_by or self.creator or self.parents) and (
            not self.session_id or self.first_party
        )

    @property
    def own_sign_in(self) -> bool:
        """Whether this token is a person's own sign-in: the dashboard's (`cl`) or a token
        of a sign-in session (`sid`: `loom login`, the dashboard, or a client the person
        signed in to through OAuth), with no `ns_roles` or `ns_write`, acting for no other
        subject and made from no other token. The restricted gate counts it as naming every
        restricted namespace of its org, so the person's live grant decides there
        (`authz._check_restricted`). A third-party client's session counts too: it reads
        with the person's grants, and only the reach over other people's namespaces
        (`principal_own`) stays out of it."""
        derived = self.impersonated_by or self.creator or self.parents
        return not (derived or self.ns_roles or self.write_namespaces) and (
            self.sign_in_client == DASHBOARD_SIGN_IN or bool(self.session_id)
        )

    def has_ns_roles(self) -> bool:
        """True when this token carries an authoritative per-namespace role map
        (a "scoped" token). False for flat/wildcard tokens."""
        return bool(self.ns_roles)

    def effective_role(self, org: str, namespace: str) -> Role | None:
        """Per-namespace role from the `ns_roles` claim, or None when the token
        carries no map for this namespace. Authoritative when present — the
        token's role on `namespace`, already capped to the minter's grant. An
        entry naming anything but a grant role (org_admin, platform_admin, a
        typo) confers nothing: a per-namespace role is at most admin."""
        if self.org != "*" and self.org != org:
            return None
        for ns, role_name in self.ns_roles:
            if ns == namespace:
                return grant_role(role_name)
        return None

    def best_ns_role(self) -> Role | None:
        """The highest role the `ns_roles` claim grants anywhere, or None for a token
        without the map. A deployment-scoped op is gated on this: the op reads no
        namespace, so any namespace's role is the principal's standing."""
        best: Role | None = None
        for _ns, role_name in self.ns_roles:
            r = grant_role(role_name)
            if r is not None and (best is None or r.value > best.value):
                best = r
        return best

    def can_access(self, org: str, namespace: str) -> bool:
        # `org="*"` / `namespaces=["*"]` are opt-in cross-org wildcards.
        if self.org != "*" and self.org != org:
            return False
        return namespace in self.namespaces or "*" in self.namespaces

    def can_write(self, org: str, namespace: str) -> bool:
        """Whether this token may write *new* rows tagged with `namespace`.

        No `ns_write` claim => writable wherever readable. With it, writes are
        restricted to that scope (read does not imply write).
        """
        if not self.write_namespaces:
            return self.can_access(org, namespace)
        if self.org != "*" and self.org != org:
            return False
        return namespace in self.write_namespaces or "*" in self.write_namespaces


@dataclass(frozen=True)
class AuthInfo(AuthorizationClaims):
    """An authenticated request principal, passed through to handlers."""


# The `read_scope` claim's values, widest first.
READ_SCOPES: tuple[str, ...] = ("namespace", "own_user", "own_session")


def validate_read_scope(value: str) -> str:
    v = (value or "").strip()
    if v not in READ_SCOPES:
        raise ValueError(f"read_scope must be one of {', '.join(READ_SCOPES)}; got {value!r}")
    return v


def mint_token(
    subject: str,
    org: str,
    namespaces: list[str],
    roles: list[str],
    *,
    write_namespaces: list[str] | None = None,
    ns_roles: dict[str, str] | None = None,
    ttl_seconds: int | None = None,
    is_service_account: bool = True,
    secret: str | None = None,
    read_scope: str | None = None,
    read_user_id: str | None = None,
    traffic_class: str | None = None,
    consumer: str | None = None,
    capture_origin: str | None = None,
    jti: str | None = None,
    session_id: str | None = None,
    first_party: bool = False,
    parents: list[str] | None = None,
    parent_subjects: list[str] | None = None,
    parent_iats: list[int] | None = None,
    creator: str | None = None,
    reads_as_creator: bool = False,
    live_accounts: bool = False,
    reads_as_bot: bool = False,
    session_protection: bool = False,
    answer_mirrors: bool = False,
    saves_to: str | None = None,
    issued_at: int | None = None,
    bot_flags: Mapping[str, Any] | None = None,
    ceiling_bound: bool = False,
    sign_in_client: str | None = None,
    act: str | None = None,
    delegation_id: str | None = None,
    working_roles: Mapping[str, str] | None = None,
    cnf_jkt: str = "",
    consent_exp: int | None = None,
    aud_principal: str = "",
    delegation_group: str = "",
    credential_kind: str = "",
) -> str:
    """Mint a JWT for service accounts, user onboarding, and tests.

    Every token carries a `jti`: `jti` when given —
    the CLI and the admin endpoint generate one with `new_jti()` first so
    they can report it beside the token — else a fresh one here. It is the
    credential's id in the ledgers (`AuthInfo.token_id`) and the handle
    `loom revoke-token --jti` retires; it is not a secret.

    `namespaces` is the readable set (its ORDER is preserved verbatim and is
    the read priority for scoped tokens). `write_namespaces` (the `ns_write`
    claim), if given, restricts writes to that subset. `ns_roles`, if given,
    is the authoritative per-namespace role map (namespace -> role name),
    already capped to the minter's grant; when present it governs
    authorization per namespace instead of the flat `roles`. No `ttl_seconds`
    => no `exp` => indefinite token. The signing kid goes in the header so
    verifiers pick the matching key during signing-key rotation.
    `parents` / `parent_subjects` / `parent_iats` / `creator` are the delegation claims
    `delegation.delegate` computes; a token minted from another token gets
    them from there. `saves_to` is the namespace a list token saves to when a
    call names none (`token_saves_to.saves_to_target`). `issued_at` (unix
    seconds; default now) is the `iat`:
    a path that read the revocations before minting passes the time it took
    before that read, so a revocation that landed after it still postdates
    the token. `bot_flags` is a bot's claim (`bot_flags.to_claim`), left out when None.
    `ceiling_bound`: the token's roles bound every read of its creator's
    (`AuthorizationClaims.ceiling_bound`). `act` and `delegation_id`: the bot a delegation
    token reads as the person for, as RFC 8693's `act` object, and the consent it reads
    under (`consent.exchange`); `delegation_group`, the group of an org admin's group
    consent it reads under; `working_roles`, the bot's roles on its working namespaces
    (the `ns_working` claim, `AuthorizationClaims.working_roles`), written only when it has
    an entry; `consent_exp`, when that consent expires (unix seconds), which `/v1/whoami`
    answers with no read. `cnf_jkt`: the thumbprint of the proof key the token is bound to
    (`server.auth.dpop`), as RFC 9449's `cnf` object. `aud_principal`: the audience every
    content read of the token is answered for (`reach.parse_audience`), written only when
    set. `live_accounts`: the token runs live legs of its creator's accounts as its creator
    (`AuthorizationClaims.live_accounts`), only beside `reads_as_creator`.
    `credential_kind`: the kind of credential the token is (`principals.CREDENTIAL_KINDS`),
    the `ck` claim, written only when set.
    """
    refused = subject_refusal(subject)
    if refused:
        raise ValueError(f"{refused}: {subject!r}")
    if ns_roles is not None and not ns_roles:
        # A map is the token's per-namespace authority; a flat token carries none.
        raise ValueError("ns_roles must hold at least one entry; pass None for a flat token")
    if live_accounts and not reads_as_creator:
        # Only a token that reads as its creator reads its creator's live accounts.
        raise ValueError("live_accounts needs reads_as_creator")
    if credential_kind and credential_kind not in CREDENTIAL_KINDS:
        raise ValueError(f"not a credential kind: {credential_kind!r}")
    now = int(time.time()) if issued_at is None else issued_at
    payload: dict[str, Any] = {
        "sub": subject,
        "org": org,
        "namespaces": namespaces,
        "roles": roles,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
        "jti": jti or new_jti(),
        "sa": is_service_account,
    }
    if session_id:
        payload["sid"] = session_id
        if first_party:
            payload["fps"] = True
    if write_namespaces is not None:
        payload["ns_write"] = write_namespaces
    if ns_roles is not None:
        payload["ns_roles"] = ns_roles
    if read_scope:
        payload["read_scope"] = validate_read_scope(read_scope)
    if read_user_id:
        payload["read_user_id"] = str(read_user_id)
    payload.update(
        _label_claims(
            traffic_class, consumer, capture_origin, is_service_account=is_service_account
        )
    )
    if parents:
        payload["parents"] = list(parents)
    if parent_subjects:
        payload["parent_subjects"] = list(parent_subjects)
    if parent_iats:
        payload["parent_iats"] = list(parent_iats)
    if creator:
        payload["creator"] = creator
    for name, value in (
        ("reads_as_creator", reads_as_creator),
        ("live_accounts", live_accounts),
        ("reads_as_bot", reads_as_bot),
        ("session_protection", session_protection),
        ("answer_mirrors", answer_mirrors),
        ("ceiling_bound", ceiling_bound),
    ):
        if _bool_claim({name: value}, name):
            payload[name] = True
    if bot_flags:
        payload["bot_flags"] = dict(bot_flags)
    if sign_in_client:
        payload[SIGN_IN_CLIENT_CLAIM] = sign_in_client
    payload.update(
        _delegation_token_claims(act, delegation_id, delegation_group, consent_exp, working_roles)
    )
    if cnf_jkt:
        payload["cnf"] = {"jkt": cnf_jkt}
    for name, text in (
        ("saves_to", saves_to),
        ("aud_principal", aud_principal),
        ("ck", credential_kind),
    ):
        if text:
            payload[name] = text
    if ttl_seconds is not None:
        payload["exp"] = now + ttl_seconds
    if secret is not None:
        # Raw secret (e.g. test): label kid 'override' so verifiers skip lookup.
        return jwt.encode(payload, secret, algorithm="HS256", headers={"kid": "override"})

    from server.auth import keyring

    key = keyring.signing_key()
    return jwt.encode(payload, key.secret, algorithm=key.algorithm, headers={"kid": key.kid})


def verify_token(token: str, *, secret: str | None = None) -> AuthInfo:
    """Verify a JWT and return AuthInfo. Raises TokenError on failure.

    The header `kid` and `alg` pick the key (`server.auth.keyring`): a keyring
    key, the root secret (kid `default`, HS256), or a gateway's RS256 public
    key. A token whose kid has no key under its algorithm is refused.
    """
    if secret is None:
        from server.auth import keyring
        from server.core import cell

        # First, before any issuer's branch: a process the cell gate refuses (a cell
        # configured to accept what its directory row does not, among others) judges
        # nothing.
        if reason := cell.gate_reason():
            raise CellUnavailable(reason)
        end_user = _end_user_key(token)
        if end_user is not None:
            return _verify_end_user(token, *end_user)
        if not keyring.loaded():
            raise KeyringUnavailable("the signing keyring is not loaded yet; retry shortly")
        if keyring.stale():
            raise KeyringUnavailable("the signing keyring is stale; retry shortly")
        try:
            unverified_header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as e:
            raise TokenError(f"invalid token header: {e}") from e
        algorithm = unverified_header.get("alg")
        token_kid = unverified_header.get("kid", keyring.ROOT_KID)
        if algorithm not in keyring.ALGORITHMS or not isinstance(token_kid, str):
            raise TokenError(f"token alg {algorithm!r} is not one of {keyring.ALGORITHMS}")
        candidates = keyring.verification_keys(token_kid, algorithm)
        if not candidates and keyring.awaits_sealing_root(token_kid):
            raise SealingRootUnavailable(token_kid)
        if not candidates:
            raise TokenError(f"token kid {token_kid!r} has no {algorithm} key")
    else:
        algorithm = "HS256"
        candidates = [secret]

    trusted = settings.trusted_issuers()

    try:
        decoded, fingerprint = _decode(token, candidates, algorithm)
    except jwt.ExpiredSignatureError as e:
        raise TokenError(f"token expired: {e}", reason="expired") from e
    except jwt.PyJWTError as e:  # InvalidKeyError is not an InvalidTokenError
        raise TokenError(f"invalid token: {e}") from e
    # PyJWT accepts a numeric string for these; delegation and revocation read them
    # as numbers, so a string `exp` would mint an unbounded child. JSON numbers only.
    for claim in ("exp", "iat"):
        value = decoded.get(claim)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int | float)):
            raise TokenError(f"claim {claim!r} must be a number")
    if not isinstance(decoded.get("iss"), str):
        raise TokenError("claim 'iss' must be a string")
    if decoded.get("iss") not in trusted:
        # The trusted list is deployment config: logged, not told to the caller.
        logging.getLogger(__name__).warning(
            "untrusted issuer %r; allowed: %s", decoded.get("iss"), sorted(trusted)
        )
        raise TokenError(f"untrusted issuer {decoded.get('iss')!r}")

    sub = decoded["sub"]
    # The mint's rule, held here too: a token signed elsewhere is read by it as well.
    refused = subject_refusal(sub) if isinstance(sub, str) else BLANK_SUBJECT
    if refused:
        raise TokenError(f"claim 'sub': {refused}")
    try:
        _check_not_revoked(decoded)
    except RevocationUnavailable as e:
        e.delegation = "act" in decoded
        raise

    roles: list[Role] = []
    for name in _str_list(decoded, "roles"):
        try:
            roles.append(Role[name.upper()])
        except KeyError as e:
            raise TokenError(f"unknown role in token: {name!r}") from e

    ns_roles_claim = _ns_roles_claim(decoded)
    org = decoded.get("org", "")
    if not isinstance(org, str):
        raise TokenError("claim 'org' must be a string")
    if Role.ORG_ADMIN in roles and org not in ("", "*"):
        _check_org_admin_kept(decoded, org)
    _check_org_scim(decoded, org)
    _check_revoked_in_org(decoded, org)
    act, delegation_id, delegation_group = _delegation_claims(decoded)
    aud_principal = _aud_principal_claim(decoded)
    exp = decoded.get("exp")
    flags = bot_flags.from_claim(decoded.get(bot_flags.CLAIM))
    ns_roles = [(str(k), str(v)) for k, v in ns_roles_claim.items()]
    working_roles = _working_claim(decoded)
    if flags.read_only:
        # The claim alone makes the token read-only, whichever build minted it: every role
        # it names is served at viewer, and an entry that names no role still confers none.
        roles = [Role.VIEWER] if roles else []
        ns_roles = _at_viewer(ns_roles)
        working_roles = _at_viewer(working_roles)

    return AuthInfo(
        subject=sub,
        org=org,
        namespaces=tuple(_str_list(decoded, "namespaces")),
        write_namespaces=tuple(_str_list(decoded, "ns_write")),
        ns_roles=tuple(ns_roles),
        roles=tuple(roles),
        is_service_account=_bool_claim(decoded, "sa"),
        read_scope=_read_scope_claim(decoded),
        read_user_id=_optional_str_claim(decoded, "read_user_id"),
        token_id=token_id_of(token, decoded.get("jti")),
        traffic_class=_traffic_class_claim(decoded.get("traffic_class")),
        consumer=_consumer_claim(decoded.get("consumer")),
        capture_origin=_capture_origin_claim(decoded),
        parents=tuple(_str_list(decoded, "parents")),
        parent_subjects=tuple(_str_list(decoded, "parent_subjects")),
        parent_iats=tuple(_parent_iats(decoded)),
        creator=_creator_claim(decoded),
        reads_as_creator=_bool_claim(decoded, "reads_as_creator"),
        live_accounts=_bool_claim(decoded, "live_accounts"),
        reads_as_bot=_bool_claim(decoded, "reads_as_bot"),
        session_protection=_bool_claim(decoded, "session_protection"),
        answer_mirrors=_bool_claim(decoded, "answer_mirrors"),
        ceiling_bound=_bool_claim(decoded, "ceiling_bound"),
        saves_to=_optional_str_claim(decoded, "saves_to"),
        session_id=_optional_str_claim(decoded, "sid"),
        first_party=_bool_claim(decoded, "fps"),
        bot_flags=flags,
        sign_in_client=_optional_str_claim(decoded, SIGN_IN_CLIENT_CLAIM),
        act=act,
        delegation_id=delegation_id,
        working_roles=tuple(working_roles),
        bound_key=_bound_key_claim(decoded),
        delegation_group=delegation_group,
        aud_principal=aud_principal,
        credential_kind=_credential_kind_claim(decoded),
        issued_at=_iat_of(decoded),
        expires_at=int(exp) if exp is not None else None,
        signing_authority=(
            SigningAuthority(str(decoded["iss"]), token_kid, algorithm, fingerprint)
            if secret is None
            else None
        ),
    )


def sign_artifact(
    claims: Mapping[str, Any], *, audience: str, ttl_s: int, issued_at: int | None = None
) -> str:
    """`claims` signed with the keyring's signing key for `audience`, living `ttl_s`
    seconds from `issued_at` (default now): a link or a code the server hands out and reads
    back, never a bearer. `audience` is never `jwt_audience`, so `verify_token` refuses it."""
    from server.auth import keyring

    if audience == settings.jwt_audience:
        raise ValueError("an artifact's audience is never the bearer tokens' own")
    now = int(time.time()) if issued_at is None else issued_at
    payload = {**claims, "iss": settings.jwt_issuer, "aud": audience, "iat": now}
    payload["exp"] = now + ttl_s
    key = keyring.signing_key()
    return jwt.encode(payload, key.secret, algorithm=key.algorithm, headers={"kid": key.kid})


def open_artifact(token: str, *, audience: str, allow_expired: bool = False) -> dict[str, Any]:
    """The claims of an artifact `sign_artifact` signed for `audience`. TokenError for one
    that is malformed, signed by no key of this deployment, for another audience or by
    another issuer, and with reason `expired` past its `exp` unless `allow_expired`, which
    returns it and leaves the caller to compare `exp` with its clock; KeyringUnavailable
    while the keyring cannot tell a retired key, or while its key waits for the sealing
    root."""
    from server.auth import keyring

    if not keyring.loaded() or keyring.stale():
        raise KeyringUnavailable("the signing keyring is not read; retry shortly")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise TokenError(f"invalid header: {e}") from e
    algorithm, kid = header.get("alg"), header.get("kid", keyring.ROOT_KID)
    if algorithm not in keyring.ALGORITHMS or not isinstance(kid, str):
        raise TokenError(f"alg {algorithm!r} is not one of {keyring.ALGORITHMS}")
    keys = keyring.verification_keys(kid, algorithm)
    if not keys and keyring.awaits_sealing_root(kid):
        raise SealingRootUnavailable(kid)
    if not keys:
        raise TokenError(f"kid {kid!r} has no {algorithm} key")
    try:
        decoded, _ = _decode(
            token, keys, algorithm, audience=audience, verify_exp=not allow_expired
        )
    except jwt.ExpiredSignatureError as e:
        raise TokenError(f"expired: {e}", reason="expired") from e
    except jwt.PyJWTError as e:
        raise TokenError(f"invalid: {e}") from e
    if decoded.get("iss") != settings.jwt_issuer or not isinstance(decoded.get("exp"), int):
        raise TokenError("not signed by this deployment")
    return decoded


class EndUserKeysUnavailable(AuthUnavailable):
    """An end-user issuer's JWKS could not be fetched in this process (`issuer_keys`)."""


class OrgIssuersUnavailable(AuthUnavailable):
    """An org's own end-user issuers, or the set of orgs that have one, could not be read
    in this process within `org_identity_cache_s` (`server.auth.org_issuers`)."""


def _end_user_issuer(token: str) -> tuple[str, EndUserIssuer, str] | None:
    """(issuer, its spec, the token's kid) when `token` names an end-user issuer (its
    `iss`, checked against the signature after), else None."""
    issuers = settings.end_user_issuers()
    if not issuers:
        return None
    try:
        iss = jwt.decode(token, options={"verify_signature": False}).get("iss")
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError as e:
        raise TokenError(f"invalid token: {e}") from e
    if not isinstance(iss, str) or iss not in issuers:
        return None
    return iss, issuers[iss], kid if isinstance(kid, str) else ""


def _unverified(token: str) -> tuple[dict[str, Any], str] | None:
    """The claims and header `kid` of `token`, read before its signature is checked; None
    for a token that is no JWT, which `verify_token` refuses."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError:
        return None
    return claims, kid if isinstance(kid, str) else ""


async def _fetch_end_user_key(iss: object, kid: str) -> None:
    """Fetch key `kid` of the platform end-user issuer `iss` from its `jwks_url` when its
    `keys` lack it (`issuer_keys`), so `verify_token` finds it in memory. Any other `iss`
    fetches nothing."""
    from server.auth import issuer_keys

    spec = settings.end_user_issuers().get(iss) if isinstance(iss, str) else None
    if spec is None or not spec.jwks_url or kid in spec.keys:
        return
    try:
        await issuer_keys.key_for(spec.jwks_url, kid, sign_in=False)
    except issuer_keys.KeysUnavailable as e:
        raise EndUserKeysUnavailable(f"the keys of {iss!r} cannot be fetched; retry shortly") from e


def _end_user_key(token: str) -> tuple[str, EndUserIssuer, Any] | None:
    """(issuer, its spec, public key) when `token` names an end-user issuer, else None. The
    key is the issuer's own of the token's `kid`: from its `keys`, or the set this process
    fetched from its `jwks_url` (`_fetch_end_user_key`), never a federated key."""
    from server.auth import issuer_keys

    named = _end_user_issuer(token)
    if named is None:
        return None
    iss, spec, kid = named
    found = spec.keys.get(kid)
    if found is None and spec.jwks_url:
        try:
            fetched = issuer_keys.held_key(spec.jwks_url, kid)
        except issuer_keys.KeysUnavailable as e:
            raise EndUserKeysUnavailable(
                f"the keys of {iss!r} are not fetched yet; retry shortly"
            ) from e
        found = fetched.key if fetched is not None and not fetched.federated else None
    if found is None:
        raise TokenError(f"token kid {kid!r} is not a key of {iss!r}")
    return iss, spec, found


async def _org_issuer_key(claims: dict[str, Any], kid: str) -> tuple[OrgIssuer, Any] | None:
    """(the row, its public key) when the unverified `claims` are a token of an org's own
    end-user issuer (`server.auth.org_issuers`) for the org they name; None for any other
    token, which `verify_token` judges as before. Under the Postgres authority, a token
    naming one org whose `iss` the deployment does not accept itself is refused here when
    that org has no such enabled issuer: from memory for an org with none, before any
    signature check."""
    from server.auth import issuer_keys, org_issuers
    from server.core import cell, pg
    from server.core.errors import LoomServerError

    if not pg.enabled() or cell.gate_reason():
        return None  # nothing to read here; a gated process is refused by verify_token
    iss, org = claims.get("iss"), claims.get("org")
    if not isinstance(iss, str) or not isinstance(org, str) or org in ("", "*"):
        return None
    if org_issuers.deployment_accepts(iss):
        return None
    try:
        found = await org_issuers.for_token(org, iss)
    except LoomServerError as e:  # the index or the rows unread: refused, never honoured stale
        raise OrgIssuersUnavailable(
            f"the token issuers of org {quoted_name(org)} cannot be read; retry shortly"
        ) from e
    if found is None:
        raise TokenError(f"untrusted issuer {iss!r}")
    try:
        held = await issuer_keys.key_for(found.jwks_url, kid, sign_in=False, tenant=True)
    except issuer_keys.KeysUnavailable as e:
        raise EndUserKeysUnavailable(f"the keys of {iss!r} cannot be fetched; retry shortly") from e
    if held is None or held.federated:
        raise TokenError(f"token kid {kid!r} is not a key of {iss!r}")
    return found, held.key


async def _read_ahead(token: str) -> tuple[OrgIssuer, Any] | None:
    """What an end-user token's check reads before its signature, from one unverified
    decode: a platform issuer's key, fetched into memory, and an org's own issuer's row and
    key (`_org_issuer_key`), returned. With ClickHouse alone and no platform issuer it
    decodes nothing."""
    from server.core import pg

    if not pg.enabled() and not settings.end_user_issuers():
        return None
    unverified = _unverified(token)
    if unverified is None:
        return None
    claims, kid = unverified
    await _fetch_end_user_key(claims.get("iss"), kid)
    return await _org_issuer_key(claims, kid)


# Claims an end-user token may not carry: its identity is the user, nothing more.
_NOT_FOR_END_USERS = (
    "answer_mirrors",
    "reads_as_bot",
    "namespaces",
    "ns_write",
    "ns_roles",
    "roles",
    "sa",
    "read_scope",
    "read_user_id",
    "creator",
    "saves_to",
    "parents",
    "capture_origin",
    "bot_flags",
    "ceiling_bound",
    # RFC 8693's actor: another party holds the token, which Loom would serve as the user's
    # own, past any bound on that party.
    "act",
    "delegation_id",
    "delegation_group",
    "ns_working",
    "aud_principal",
)


async def authenticate_token(
    token: str, *, secret: str | None = None, fallback_org: str | None = None
) -> AuthInfo:
    """Verify the credential, then admit its complete person and ancestry graph. A token
    bound to a proof key is admitted only with the request's proof of it (`dpop.enforce`).

    Caller routes supply their configured fallback for an org-less or wildcard bearer;
    the returned token identity remains unchanged.
    """
    from server.auth import login, scim
    from server.core import cell

    org_issuer = None if secret is not None else await _read_ahead(token)
    if org_issuer is None:
        auth = verify_token(token, secret=secret)
    else:
        # An org's own issuer: verified with the row and key just read, as verify_token
        # verifies a platform end-user issuer's token, gate first.
        if reason := cell.gate_reason():
            raise CellUnavailable(reason)
        row, key = org_issuer
        auth = _verify_end_user(token, row.issuer, row, key, audience=row.audience())
    host = org_host.current()
    if host and auth.org not in (host, "*"):
        # The host only narrows: a token of another org is not one this host accepts.
        raise TokenError(f"this host serves org {host!r} only")
    from server.auth import dpop

    dpop.enforce(auth, token)
    org = fallback_org if auth.org in ("", "*") else None
    try:
        refused = (
            await scim.refuses_auth(auth, org=org)
            if org is not None
            else await scim.refuses_auth(auth)
        )
    except login.SignInUnavailable as e:
        raise AuthUnavailable(ACCOUNT_STATE_UNREAD) from e
    if refused:
        raise TokenError(
            "the person is not actively provisioned in this cell", reason="provisioning"
        )
    bot_flags.check_enforced(auth)
    if auth.act:
        from server.auth import consent

        await consent.verify(auth)
    return auth


def _verify_end_user(
    token: str,
    issuer: str,
    spec: EndUserIssuer | OrgIssuer,
    public_key: Any,
    *,
    audience: str | list[str] | None = None,
) -> AuthInfo:
    """A short-lived token an end-user issuer signed for one of its users: one
    org, `sub: user:<id>`, and the agent the request runs inside when there is
    one (`agent: agent:<id>`, signed, since an agent's grants widen the
    request). It runs as that user alone: an org member with no claim, whose
    reads are pinned to the user's rows (`own_user`) and who reaches what
    grants give the user, the user's groups and the agent. Its `aud` is one of
    `audience`, by default Loom's own."""
    from server.core.principals import AGENT, USER, end_user_revocation_subject, principal_id

    try:
        decoded, _ = _decode(token, [public_key], "RS256", audience=audience)
    except jwt.ExpiredSignatureError as e:
        raise TokenError(f"token expired: {e}", reason="expired") from e
    except jwt.PyJWTError as e:
        raise TokenError(f"invalid token: {e}") from e
    if decoded.get("iss") != issuer:
        raise TokenError(f"an end-user key of {issuer!r} signed a token of another issuer")
    user = principal_id(str(decoded.get("sub") or ""), USER)
    org = decoded.get("org")
    agent = decoded.get("agent") or ""
    exp, iat = decoded.get("exp"), decoded.get("iat")
    if not user:
        raise TokenError("an end-user token names one user: sub user:<id>")
    if not isinstance(org, str) or org in ("", "*"):
        raise TokenError("an end-user token names one org")
    if not spec.signs_for(org):
        raise TokenError(f"{issuer!r} does not sign for the org {quoted_name(org)}")
    if not isinstance(decoded.get("jti"), str) or not decoded["jti"]:
        raise TokenError("an end-user token carries a jti, so one token can be revoked")
    if not isinstance(agent, str) or (agent and not principal_id(agent, AGENT)):
        raise TokenError("an end-user token's agent is agent:<id>")
    if not isinstance(exp, int | float) or isinstance(exp, bool) or not isinstance(iat, int):
        raise TokenError("an end-user token carries a numeric iat and exp")
    if exp - iat > settings.jwt_end_user_max_ttl_seconds:
        raise TokenError(
            f"an end-user token lives at most {settings.jwt_end_user_max_ttl_seconds} s"
        )
    carried = [c for c in _NOT_FOR_END_USERS if c in decoded]
    if carried:
        raise TokenError(f"an end-user token carries no {', '.join(carried)} claim")
    # `user:<id>` names one person per org, so a subject revocation of an end
    # user names its org (`loom revoke-token --subject <org>/user:<id>`): one
    # tenant's never reaches the same id at another.
    _check_not_revoked({**decoded, "sub": end_user_revocation_subject(org, USER + user)})
    # Last, so a token refused for any other reason is refused for that one, and these
    # conditions answer nothing about a token that would not verify anyway.
    _check_required_claims(decoded, issuer, spec, org)
    return AuthInfo(
        subject=USER + user,
        org=org,
        namespaces=(),
        # A member of the org with no claim: an org-level read it may make, a
        # namespace only through a grant.
        roles=(Role.VIEWER,),
        is_service_account=False,
        impersonated_by=issuer,
        read_scope="own_user",
        read_user_id=user,
        agent_principal=agent,
        token_id=token_id_of(token, decoded.get("jti")),
        consumer=_consumer_claim(decoded.get("consumer")),
        bound_key=_bound_key_claim(decoded),
        issued_at=iat,
        expires_at=int(exp),
    )


def _check_required_claims(
    decoded: dict[str, Any], issuer: str, spec: EndUserIssuer | OrgIssuer, org: str
) -> None:
    """Refuse an end-user token that misses one of its issuer's required claim conditions
    (`authorized_party`, whichever claim names the application), and every token of an
    org's issuer whose stored conditions cannot be read (503). The log names the claim,
    never a value."""
    if spec.required_claims is None:
        raise OrgIssuersUnavailable(f"the claim conditions of issuer {issuer!r} cannot be read")
    missed = claim_conditions.unmet(spec.required_claims, decoded)
    if missed is None:
        return
    logging.getLogger(__name__).info(
        "auth: issuer %r for org %r refused a token: claim %r does not meet its condition",
        issuer,
        org,
        missed,
    )
    raise TokenError(
        f"claim {missed!r} does not meet a condition of issuer {issuer!r}",
        reason="authorized_party",
    )


def _decode(
    token: str,
    keys: list[Any],
    algorithm: str,
    *,
    audience: str | list[str] | None = None,
    verify_exp: bool = True,
) -> tuple[dict[str, Any], str]:
    """The claims under the first of `keys` the signature matches, for one of `audience`
    (by default `jwt_audience`). `issuer=` is checked by the caller (PyJWT takes one
    string, not a set); `exp` is not required (indefinite tokens) but enforced when
    present, unless `verify_exp` is off."""
    error = jwt.InvalidSignatureError("no key")
    for key in keys:
        try:
            decoded = jwt.decode(
                token,
                key,
                algorithms=[algorithm],
                audience=audience or settings.jwt_audience,
                options={"require": ["iat", "sub", "iss", "aud"], "verify_exp": verify_exp},
                leeway=settings.jwt_leeway_seconds,  # clock-skew tolerance
            )
            return decoded, _key_fingerprint(key)
        except jwt.InvalidSignatureError as e:
            error = e
    raise error


# What a revoked token's refusal says to do next: the token never works again.
_REVOKED_NEXT = "; it no longer signs in: sign in again or use another token"
# The same for a revoked principal: one revoked outright gets no new token either, and a
# cutoff leaves later ones working, which this refusal cannot tell apart.
REVOKED_PRINCIPAL_NEXT = "; get a new token, or ask an org admin if a new one is refused too"


def _check_not_revoked(decoded: dict[str, Any]) -> None:
    """Refuse a token revoked by `jti` (one token), by `sid` (its sign-in
    session), by `sub` (every token of a principal) or by `sub` with an
    issued-before cutoff (tokens minted before it die, a re-mint after it
    stays valid). A delegated token also
    dies with any ancestor token (`parents`), any ancestor's `sub`
    (`parent_subjects`, each judged by its own `parent_iats` entry: a child
    minted after the cutoff from an older parent must die with it) and its
    creator's `sub` (judged by the root's `iat`, the oldest in the chain).
    `iat` is required, so the cutoff always has an anchor."""
    from server.auth.revocation import is_revoked, loaded, snapshot_age_seconds

    if not loaded():
        raise RevocationUnavailable("token revocation list not loaded yet; retry shortly")
    if snapshot_age_seconds() > settings.jwt_revocation_max_stale_seconds:
        raise RevocationUnavailable("token revocation list is stale; retry shortly")
    jti = decoded.get("jti")
    if jti and is_revoked(str(jti)):
        raise TokenError(f"token jti {jti!r} is revoked{_REVOKED_NEXT}", reason="revoked")
    sid = decoded.get("sid")
    if sid and is_revoked(str(sid)):
        raise TokenError(
            f"the sign-in session of this token has ended{_REVOKED_NEXT}", reason="revoked"
        )
    (sub, issued_at), (creator, oldest), *chain = _holders(decoded)
    if sub and is_revoked(sub, issued_at=issued_at):
        raise TokenError(f"token sub {sub!r} is revoked{REVOKED_PRINCIPAL_NEXT}", reason="revoked")
    if any(is_revoked(parent) for parent in _str_list(decoded, "parents")):
        raise TokenError(f"a parent of this token is revoked{_REVOKED_NEXT}", reason="revoked")
    if creator and is_revoked(creator, issued_at=oldest):
        raise TokenError(
            f"token creator {creator!r} is revoked{REVOKED_PRINCIPAL_NEXT}", reason="revoked"
        )
    if any(is_revoked(parent, issued_at=iat) for parent, iat in chain):
        raise TokenError(
            f"a parent of this token is revoked{REVOKED_PRINCIPAL_NEXT}", reason="revoked"
        )


def _holders(decoded: dict[str, Any]) -> list[tuple[str, int | None]]:
    """The subjects a token is held by, each with the iat a cutoff judges it by: its `sub`
    at its own iat, its creator at the root's (the oldest in the chain), then each of
    `parent_subjects` at its `parent_iats` entry. A missing creator is ''."""
    issued_at = _iat_of(decoded)
    parent_iats = _parent_iats(decoded)
    oldest = min([*parent_iats, issued_at]) if issued_at is not None else None
    return [
        (str(decoded.get("sub") or ""), issued_at),
        (_creator_claim(decoded), oldest),
        *zip(_str_list(decoded, "parent_subjects"), parent_iats, strict=True),
    ]


def _check_org_admin_kept(decoded: dict[str, Any], org: str) -> None:
    """Refuse a token carrying org_admin in `org` that was issued to any of its holders
    (`_holders`) before `org.admin.remove` or `org.update` removed that subject's org admin
    role in `org` (`revocation.org_admin_key`). The same subject name in another org is
    another account, untouched."""
    from server.auth.revocation import is_revoked, org_admin_key

    held = _holders(decoded)
    if any(s and is_revoked(org_admin_key(org, s), issued_at=iat) for s, iat in held):
        raise TokenError("this token's org_admin role in its org was removed", reason="revoked")


def _check_org_scim(decoded: dict[str, Any], org: str) -> None:
    """Refuse a token of `org` issued to any of its holders (`_holders`) before the org's
    own SCIM token deactivated that subject (`revocation.org_scim_key`). The same subject
    name in another org is another account, untouched. Nothing under ClickHouse-only."""
    from server.auth.revocation import is_revoked, org_scim_key, scim_org

    if not scim_org(org):
        return
    held = _holders(decoded)
    if any(s and is_revoked(org_scim_key(org, s), issued_at=iat) for s, iat in held):
        raise TokenError(
            f"this token's subject was deprovisioned in its org{REVOKED_PRINCIPAL_NEXT}",
            reason="revoked",
        )


def _check_revoked_in_org(decoded: dict[str, Any], org: str) -> None:
    """Refuse a token of `org` whose holders (`_holders`) are revoked in `org`
    (`revocation.in_org_key`), each judged by its iat as `_check_not_revoked` judges a
    subject's own row. A token of no one org ('' or `*`) may act in every org, so a
    revocation of its holder in any org refuses it. The same subject name revoked in
    another org is another account, untouched."""
    from server.auth.revocation import revoked_in, token_scope

    scope = token_scope(org)
    (sub, issued_at), *made_from = _holders(decoded)
    if sub and revoked_in(sub, scope, issued_at=issued_at):
        raise TokenError(f"token sub {sub!r} is revoked{REVOKED_PRINCIPAL_NEXT}", reason="revoked")
    if any(s and revoked_in(s, scope, issued_at=iat) for s, iat in made_from):
        raise TokenError(
            f"a subject this token was made from is revoked{REVOKED_PRINCIPAL_NEXT}",
            reason="revoked",
        )


def _bool_claim(decoded: dict[str, Any], claim: str) -> bool:
    value = decoded.get(claim, False)
    if not isinstance(value, bool):
        raise TokenError(f"claim {claim!r} must be a boolean")  # "false" is truthy
    return value


def _optional_str_claim(decoded: dict[str, Any], claim: str) -> str:
    value = decoded.get(claim)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TokenError(f"claim {claim!r} must be a string")  # 0 / false read as unset
    return value


def _credential_kind_claim(decoded: dict[str, Any]) -> str:
    """The kind of credential the token names; '' for none and for a kind this build does
    not know, whose writes then follow the kind inferred from the token's other claims."""
    value = decoded.get("ck")
    return value if isinstance(value, str) and value in CREDENTIAL_KINDS else ""


def _aud_principal_claim(decoded: dict[str, Any]) -> str:
    """The audience the token is bound to, '' for none; a value that names no audience is
    refused: read as none it would widen every content read of the token."""
    from server.auth.reach import parse_audience
    from server.core.errors import ValidationError

    value = _optional_str_claim(decoded, "aud_principal")
    try:
        parse_audience(value)
    except ValidationError:
        raise TokenError("invalid aud_principal claim") from None
    return value


def _read_scope_claim(decoded: dict[str, Any]) -> str:
    """'' (namespace-wide) when absent; otherwise exactly one of READ_SCOPES. Any
    other value is refused: read as '' it would widen the token to the namespace."""
    value = _optional_str_claim(decoded, "read_scope")
    if value and value not in READ_SCOPES:
        raise TokenError(f"claim 'read_scope' must be one of {', '.join(READ_SCOPES)}")
    return value


def _creator_claim(decoded: dict[str, Any]) -> str:
    """The account a delegated token was made from, whose live grants cap it; '' for any
    other token. A creator no token may carry as its subject (`subject_refusal`) ends the
    token, as it ends the creator's own."""
    creator = decoded.get("creator") or ""
    if not isinstance(creator, str):
        raise TokenError("claim 'creator' must be a string")
    if creator and (refused := subject_refusal(creator)):
        raise TokenError(f"claim 'creator': {refused}")
    return creator


# A consent id: 32 lower-case hex characters (`consent.grant`).
_CONSENT_ID = re.compile(r"[0-9a-f]{32}")


def _delegation_claims(decoded: dict[str, Any]) -> tuple[str, str, str]:
    """A delegation token's bot (`act.sub`), consent (`delegation_id`) and the group of a
    group consent (`delegation_group`, '' for a person's own); three blanks for a token
    that carries none. Either of the first two alone, a group without them, or a token that
    names its bot without the bot and the consent among its parents, reads as anyone but
    its creator, or is not ceiling-bound, is refused: it would read past the consent's
    checks."""
    act, delegation_id = decoded.get("act"), decoded.get("delegation_id")
    group = decoded.get("delegation_group", "")
    if act is None and delegation_id is None and group == "":
        return "", "", ""
    bot = act.get("sub") if isinstance(act, dict) else None
    if (
        not isinstance(bot, str)
        or not bot.startswith("sa:")
        or bot == "sa:"
        or not isinstance(delegation_id, str)
        or not _CONSENT_ID.fullmatch(delegation_id)
        or delegation_id not in _str_list(decoded, "parents")
        or bot not in _str_list(decoded, "parent_subjects")
        or _creator_claim(decoded) != decoded.get("sub")
        or not _bool_claim(decoded, "ceiling_bound")
        or not isinstance(group, str)
    ):
        raise TokenError("malformed delegation claims")
    return bot, delegation_id, group


# An RFC 7638 SHA-256 thumbprint: 43 base64url characters.
_THUMBPRINT = re.compile(r"[A-Za-z0-9_-]{43}")


def _bound_key_claim(decoded: dict[str, Any]) -> str:
    """The proof key a token is bound to, `cnf.jkt`; '' for a token whose `cnf` holds no
    `jkt`, or that has none. Any other `cnf` member (a certificate's `x5t#S256`) is not
    checked here and is left alone, as it always was; a `jkt` that is no thumbprint is
    refused."""
    cnf = decoded.get("cnf")
    if not isinstance(cnf, dict) or "jkt" not in cnf:
        return ""
    jkt = cnf["jkt"]
    if not isinstance(jkt, str) or not _THUMBPRINT.fullmatch(jkt):
        raise TokenError("malformed cnf claim")
    return jkt


def _ns_roles_claim(decoded: dict[str, Any]) -> dict[str, Any]:
    """The `ns_roles` map; empty when the claim is left out or JSON null (a flat token).
    Any other claim is an object with at least one entry: the map is the token's
    per-namespace authority, and one without an entry holds a role on no namespace."""
    value = decoded.get("ns_roles")
    if value is None:
        return {}
    if not isinstance(value, dict) or not value:
        raise TokenError("claim 'ns_roles' must be an object with at least one entry")
    return value


def _at_viewer(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """`pairs` of namespace and role name with each role served at viewer: an entry that
    names no role still confers none."""
    return [(ns, "viewer" if grant_role(role) is not None else role) for ns, role in pairs]


def _working_claim(decoded: dict[str, Any]) -> list[tuple[str, str]]:
    """The `ns_working` map's entries; none when the claim is left out. Any other claim is
    an object of namespace to role name."""
    value = decoded.get("ns_working")
    if value is None:
        return []
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise TokenError("claim 'ns_working' must be an object of role names")
    return [(str(ns), role) for ns, role in value.items()]


def _str_list(decoded: dict[str, Any], claim: str) -> list[str]:
    """A list-of-strings claim; absent is empty. Any other shape is refused —
    iterating a string claim would yield one "namespace" per character."""
    value = decoded.get(claim) or []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise TokenError(f"claim {claim!r} must be a list of strings")
    return value


def _parent_iats(decoded: dict[str, Any]) -> list[int]:
    """The `parent_iats` claim, one int per `parent_subjects` entry. A missing
    or misaligned list is refused: without it an ancestor's cutoff would be
    judged by this token's (younger) `iat` and miss."""
    value = decoded.get("parent_iats") or []
    subjects = _str_list(decoded, "parent_subjects")
    if (
        not isinstance(value, list)
        or not all(isinstance(v, int) and not isinstance(v, bool) for v in value)
        or len(value) != len(subjects)
    ):
        raise TokenError("claim 'parent_iats' must list one int per parent subject")
    return value


def token_id_of(token: str, jti: Any) -> str:
    """The credential id the ledgers stamp: the `jti` when the
    token carries one (every `mint_token` output does), else the
    first 16 hex characters of sha256 over the encoded token — stable for the
    credential's lifetime, never the token."""
    if jti:
        return str(jti)
    import hashlib

    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:16]


def new_jti() -> str:
    """A fresh token id: 128 random bits as 32 hex characters. Unguessable so
    a revocation row cannot be pre-planted for a token yet to be minted, and
    plain hex so it survives the ledgers' String columns and a shell."""
    return secrets.token_hex(16)


def _iat_of(decoded: dict[str, Any]) -> int | None:
    """The token's `iat` as unix seconds (verify_token requires it and refuses a
    non-number); None only for a claims dict that carries none."""
    raw = decoded.get("iat")
    return int(raw) if raw is not None else None


def _consumer_claim(raw: Any) -> str:
    """The `consumer` claim normalised the way a request's field is; an
    unusable value is '' (the request's field decides) rather than refused."""
    from server.observability.consumer import claim_consumer

    return claim_consumer(raw)


CAPTURE_ORIGINS = frozenset({"claude-code", "codex"})


def _delegation_token_claims(
    act: str | None,
    delegation_id: str | None,
    delegation_group: str,
    consent_exp: int | None,
    working_roles: Mapping[str, str] | None,
) -> dict[str, Any]:
    """A delegation token's claims (`mint_token`): the bot as RFC 8693's `act` object, the
    consent it reads under, the group of a group consent, when that consent expires, and
    the bot's roles on its working namespaces (`ns_working`); none that is not given."""
    claims: dict[str, Any] = {}
    if act:
        claims["act"] = {"sub": act}
    if delegation_id:
        claims["delegation_id"] = delegation_id
    if delegation_group:
        claims["delegation_group"] = delegation_group
    if consent_exp is not None:
        claims["consent_exp"] = consent_exp
    if working_roles:
        claims["ns_working"] = dict(working_roles)
    return claims


def _label_claims(
    traffic_class: str | None,
    consumer: str | None,
    capture_origin: str | None,
    *,
    is_service_account: bool,
) -> dict[str, str]:
    """The claims that label a token's traffic: its class, its consumer and the integration
    a captured service-account credential writes as. A value none of them takes refuses
    the mint."""
    claims: dict[str, str] = {}
    if traffic_class:
        from server.observability.traffic_class import TRAFFIC_CLASSES, normalize_class

        tc = normalize_class(traffic_class)
        if not tc:
            raise TokenError(
                f"traffic_class must be one of {TRAFFIC_CLASSES}, got {traffic_class!r}"
            )
        claims["traffic_class"] = tc
    if consumer:
        from server.observability.consumer import claim_consumer

        c = claim_consumer(consumer)
        if not c:
            raise TokenError(f"consumer must be a printable name, got {consumer!r}")
        claims["consumer"] = c
    if capture_origin:
        if not is_service_account:
            raise TokenError(
                "capture_origin is only valid on an approved service-account credential"
            )
        if capture_origin not in CAPTURE_ORIGINS:
            raise TokenError("capture_origin must be claude-code or codex")
        claims["capture_origin"] = capture_origin
    return claims


def _capture_origin_claim(decoded: dict[str, Any]) -> str:
    """The `capture_origin` claim; one that names no known integration, or rides a token
    that is not a service account's, refuses the token."""
    if "capture_origin" not in decoded:
        return ""
    origin = decoded["capture_origin"]
    # A list or object is unhashable: refuse it before the set lookup raises.
    if (
        not isinstance(origin, str)
        or origin not in CAPTURE_ORIGINS
        or not _bool_claim(decoded, "sa")
    ):
        raise TokenError("claim 'capture_origin' is not a captured credential's")
    return str(origin)


def _traffic_class_claim(raw: Any) -> str:
    """The `traffic_class` claim normalised; an unknown value is ignored
    ('' — the namespace decides) rather than refused, so a token minted by
    a newer build still verifies here."""
    from server.observability.traffic_class import normalize_class

    return normalize_class(raw)
