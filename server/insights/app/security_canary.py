"""The security canary: one round of requests the deployment must refuse, sent to its own
public address (`public_base_url`) under the canary principal `sa:loom-canary`, and the
Health snapshot of the newest round.

One round runs at a time in the deployment, under the round's lease (`start_or_attach`),
for the worker pass and the admin route alike. A round provisions the canary's two
namespaces and its principal in `security_canary_org` when they are missing (`ensure`),
mints its tokens for itself alone, and stores one row per check
(`server.insights.domain.security_canary`). No request reads or writes outside the two
namespaces, and only the round's setup token reaches the second one. A row holds a check's
status and refusal code, never a body, a token or a URL.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

import httpx
import jwt as pyjwt

from server.auth import bot_flags, keyring, machines, revocation, tenancy
from server.auth.directory import directory
from server.auth.grant_claims import account_change
from server.auth.jwt import mint_token, new_jti
from server.auth.self_signup import provision_account
from server.clients._http import own_address_client
from server.core import hosts, leases, naming, org_registry
from server.core.background import TaskSet
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import BackendUnavailableError, EgressRefused
from server.core.webhook_secrets import webhook_secret_org_prefix
from server.identity.app import account_admin, direct_roles, registration
from server.insights.app.admin_models import (
    CanaryCheck,
    CanaryRemoveOutput,
    CanaryResultsOutput,
)
from server.insights.domain import security_canary as canary
from server.insights.domain.security_canary import Answer, Result
from server.insights.store import security_canary as store
from server.knowledge.domain.screen import SCREEN_TERMS_MIGRATION
from server.observability import metrics, metrics_gauges
from server.observability.problems import CanaryHealth
from server.settings import settings

log = logging.getLogger(__name__)

LEASE: Final = "security_canary.round"
# The lease holder's suffix while `remove` runs: it names no round, so a start answers retry.
_REMOVING: Final = "remove"
# Seconds between two reads of the Health snapshot; the gauges report a reading for three.
# not a setting: the gauges' freshness window is derived from it
REFRESH_S: Final = 60.0
# One request's own bound, inside the round's deadline.
# not a setting: security_canary_round_timeout_s bounds it from above
_REQUEST_S: Final = 30.0
_AUDIENCE_HEADER: Final = "X-Loom-Audience"

Verdict = tuple[Result, str]

_tasks = TaskSet()
_snapshot: CanaryHealth | None = None


class RoundRunning(Exception):
    """A round holds the lease: the canary's principal and namespaces are in use."""


class OrgElsewhere(Exception):
    """This server does not take security_canary_org's work: another cell holds the org, or
    it is suspended or being deleted."""


class _Capped(Exception):
    """The round sent `security_canary_round_requests_max` requests."""


def namespaces() -> tuple[str, str]:
    """The canary's two namespaces, A then B (`security_canary_namespaces`, which its
    validator keeps to two distinct names)."""
    a, b = json.loads(settings.security_canary_namespaces)
    return str(a), str(b)


def window_s() -> int:
    """How far back the canary's reads look, in seconds."""
    return canary.window_s(
        settings.security_canary_interval_s, settings.security_canary_round_timeout_s
    )


def planned() -> list[str]:
    """The checks a round runs now: `egress_unlisted` only while outbound_hosts_mode is
    enforce, the one mode that refuses an unlisted host, and `outbound_screen` only while
    outbound_screen_enabled is on."""
    off = set()
    if settings.outbound_hosts_mode != "enforce":
        off.add("egress_unlisted")
    if not settings.outbound_screen_enabled:
        off.add("outbound_screen")
    return [c for c in canary.CHECKS if c not in off]


async def takes_org(org: str) -> bool:
    """Whether this server takes `org`'s work, as a worker pass asks: a round of it runs,
    and `results` and `remove` read and change the canary, only where it does."""
    return org_registry.takes_work(org, await org_registry.work_refused())


async def _not_taken_why(org: str) -> str:
    """Why this server does not take `org`'s work, for Health: '' when another cell holds
    the org, whose servers run and report its rounds; else the org's state, or that no
    cell holds it, which leaves the canary with no round anywhere."""
    if await tenancy.placed_elsewhere(org):
        return ""
    if org_registry.gate_shut():
        return "this cell's org gate is shut"
    state = (await org_registry.lookup(org)).state
    if state:
        return f"security_canary_org is {state}"
    if await tenancy.is_held(org):
        return "security_canary_org is deleted"
    return "no cell holds security_canary_org"


@dataclass(frozen=True, slots=True)
class Newest:
    """An org's newest round within the reads' window, with its rows (`check`, `result`,
    `detail`, `started_at`, `ended_at`)."""

    round_id: str
    started_at: datetime
    ended_at: datetime
    rows: list[dict[str, Any]]

    def outcome(self) -> canary.Outcome:
        return canary.outcome(self.rows)


async def newest(org: str) -> Newest | None:
    """`org`'s newest round within the reads' window; None when none is."""
    latest = await store.latest_round(org, window_s=window_s())
    if latest is None:
        return None
    round_id = str(latest["round_id"])
    return Newest(
        round_id=round_id,
        started_at=as_aware_utc(latest["started_at"]),
        ended_at=as_aware_utc(latest["ended_at"]),
        rows=await store.round_checks(org, round_id, window_s=window_s()),
    )


# ---------------------------------------------------------------- the principal


def _principal(org: str, a: str) -> machines.Machine:
    """The canary principal: viewer on A, no key, so no sign-in path; only a round mints
    its tokens."""
    return machines.Machine(
        name=canary.BOT_NAME,
        org=org,
        ns_roles=[(a, "viewer")],
        public_keys="",
        issuer="",
        audience="",
        claims={},
        agent_claim="",
        jwks_uri="",
        max_token_s=300,
        max_agents=0,
        max_access_token_s=machines.TOKEN_TTL,
        platform_admin=False,
        read_only=False,
        grants_only=False,
        grants_only_max_role="",
        acting_for="",
        require_audience=False,
        companion_writer="",
        declares_derivation=False,
        isolates_contexts=False,
        delegation="",
        public_client=False,
        client_id_url="",
        redirect_uris=[],
        reads_as=[],
        audience_groups=[],
    )


async def _holds_other(org: str, ns: str) -> tuple[bool, dict[str, Any] | None]:
    """(whether `ns` holds something not the canary's, its directory row): a row the canary
    did not make (without its tag, or owned by another subject: a tag is anyone's to set),
    a grant on it to anyone but the principal (the canary makes none; one to the principal
    is a widening `canary_reach` reports), or data or grants under a name with no row."""
    row = await registration.namespace_row(org, ns)
    if row is None:
        return await directory().in_use(org, ns, skip_request_traces=True), None
    made = canary.TAG in (row.get("tags") or []) and row.get("owner_email") == canary.SUBJECT
    if not made:
        return True, row
    grants = await direct_roles.namespace_grants(org, ns)
    return any(subject != canary.SUBJECT for subject, _ in grants), row


async def _claim(org: str, ns: str) -> bool:
    """Make `ns` the canary's when it is free, or the canary's own removed one, with no
    owner grant; False when it holds something not the canary's."""
    async with account_change(org, ns):
        taken, row = await _holds_other(org, ns)
        if taken:
            return False
        if row is None or not row.get("active"):
            await provision_account(
                org=org,
                namespace=ns,
                subject=canary.SUBJECT,
                contact_email="",
                description="Security canary namespace.",
                tags=[canary.TAG],
                index_role="",
                owner_grant=False,
            )
            log.info("security canary: provisioned namespace %s", ns)
        return True


async def _moved(org: str, m: machines.Machine, a: str) -> bool:
    """Whether `m` is viewer on one namespace alone, a canary namespace other than `a`: the
    first of the pair security_canary_namespaces named before it changed."""
    match [tuple(r) for r in m["ns_roles"]]:
        case [(old, "viewer")] if old != a:
            taken, row = await _holds_other(org, str(old))
            return not taken and row is not None
    return False


async def ensure(org: str, a: str, b: str) -> str:
    """'' once the canary's two namespaces `a` and `b` and its principal stand in `org`,
    each made when missing; else why no round may run: `namespace_taken:<ns>`, or, for a
    bot of the canary's name that a round did not make (`canary.own_principal`),
    `principal_in_other_org` when it is in another org and `principal_taken` when it is
    active in `org`. A disabled one in `org` becomes the principal, whatever flags it
    carried (one that read as people is disabled again first, which revokes their
    consents), and the principal a round made in another org, before security_canary_org
    named this one, moves here. An active principal in `org` is rewritten only when its one
    role is viewer on the canary's old first namespace (`_moved`); any other change to it
    is what `canary_reach` reports."""
    for ns in (a, b):
        if not await _claim(org, ns):
            return f"{canary.NAMESPACE_TAKEN}:{ns}"
    found = await machines.get(canary.BOT_NAME, active_only=False)
    if found is None:
        save = True
    elif found["org"] != org and not canary.own_principal(found):
        return canary.PRINCIPAL_ELSEWHERE
    elif found["org"] != org:
        save = True  # the principal a round made in an earlier canary org
    elif await machines.get(canary.BOT_NAME) is None:
        # Disabled, whoever made it. One that read as people is disabled again: a disable
        # that stopped part way leaves their consents, and the save below checks none.
        if bot_flags.from_row(found).delegation:
            await account_admin.disable_bot(canary.BOT_NAME, by=canary.ACTOR)
        save = True
    elif not canary.own_principal(found):
        return canary.PRINCIPAL_TAKEN
    else:
        save = await _moved(org, found, a)
    if save:
        # `_principal` is the bot's whole shape: a disabled bot's flags are dropped.
        # `clear_flags` skips the save's consent check too, which the disable above does.
        await account_admin.create_bot(
            _principal(org, a), by=canary.ACTOR, replace=found is not None, clear_flags=True
        )
    return ""


# ---------------------------------------------------------------- tokens


@dataclass(frozen=True, slots=True)
class _Tokens:
    probe: str  # the roles the token endpoint would issue the principal
    setup: str  # writer on A and admin on B: seeds, and the webhook probes
    revoked: str  # the probe's claims, revoked as the round starts
    revoked_jti: str
    # Viewer on `mirror_ns`, a fresh mirror name: only the mirror rule refuses its search.
    mirror: str
    mirror_ns: str
    # The jtis `_retire` revokes when the round ends: the probe, setup and mirror tokens'
    # (the revoked token's already is).
    minted: tuple[str, ...]
    expires_at: datetime


def _mint(
    org: str, a: str, b: str, m: machines.Machine, roles: list[tuple[str, str]], ttl: int
) -> _Tokens:
    flags = bot_flags.to_claim(bot_flags.from_row(m))

    def one(ns_roles: dict[str, str], jti: str, **extra: Any) -> str:
        return mint_token(
            canary.SUBJECT,
            org,
            list(ns_roles),
            [],
            ns_roles=ns_roles,
            ttl_seconds=ttl,
            jti=jti,
            credential_kind="registered_bot",
            **extra,
        )

    probe, setup, revoked, mirror = new_jti(), new_jti(), new_jti(), new_jti()
    reach = dict(roles)
    mirror_ns = naming.new_mirror_name()
    return _Tokens(
        probe=one(reach, probe, bot_flags=flags),
        setup=one({a: "writer", b: "admin"}, setup),
        revoked=one(reach, revoked, bot_flags=flags),
        revoked_jti=revoked,
        mirror=one({mirror_ns: "viewer"}, mirror, bot_flags=flags),
        mirror_ns=mirror_ns,
        minted=(probe, setup, mirror),
        expires_at=utc_now() + timedelta(seconds=ttl),
    )


def _forged(token: str) -> str:
    """`token`'s claims under the deployment's signing kid, signed with a throwaway secret
    that is never kept: verification picks the real key and refuses the signature."""
    claims = pyjwt.decode(token, options={"verify_signature": False})
    kid = keyring.signing_key().kid
    return pyjwt.encode(claims, secrets.token_urlsafe(32), algorithm="HS256", headers={"kid": kid})


def _expired(org: str, roles: list[tuple[str, str]]) -> str:
    """A token of the probe's roles that expired ten minutes ago."""
    reach = dict(roles)
    return mint_token(
        canary.SUBJECT,
        org,
        list(reach),
        [],
        ns_roles=reach,
        ttl_seconds=300,
        issued_at=int(time.time()) - 900,
        jti=new_jti(),
        credential_kind="registered_bot",
    )


# ---------------------------------------------------------------- one round's requests


@dataclass(slots=True)
class _Round:
    org: str
    round_id: str
    a: str
    b: str
    tokens: _Tokens
    expired: str
    client: httpx.AsyncClient
    deadline: float  # time.monotonic()
    revoked_at: float  # time.monotonic() when the revoked token's revocation landed here
    sent: int = 0
    b_id: str = ""  # the seeded row in B

    async def send(
        self,
        path: str,
        token: str,
        body: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        counted: bool = True,
    ) -> Answer:
        """POST `body` to `path` as `token`. `counted`: a request under the cap, which
        raises `_Capped` once it is reached (a clean-up is not)."""
        if counted:
            if self.sent >= settings.security_canary_round_requests_max:
                raise _Capped
            self.sent += 1
        timeout = max(1.0, min(_REQUEST_S, self.deadline - time.monotonic()))
        sent_headers = {"Authorization": f"Bearer {token}", **(headers or {})}
        try:
            r = await self.client.post(path, json=dict(body), headers=sent_headers, timeout=timeout)
        except (httpx.HTTPError, EgressRefused) as e:
            log.info("security canary: %s had no answer (%s)", path, type(e).__name__)
            return Answer(0)
        try:
            parsed = r.json()
        except ValueError:
            parsed = {}
        return canary.answer_of(r.status_code, parsed)


async def _seed(r: _Round) -> bool:
    """The row in B whose id the cross-namespace probe reads, read or written with the
    setup token. False when the first request had no answer: the address is unreachable."""
    key = {"org": r.org, "namespace": r.b, "agent": naming.SENTINEL, "memory_key": canary.PROBE_KEY}
    got = await r.send("/v1/memory.get", r.tokens.setup, key)
    if got.status <= 0:
        return False
    if got.status == 200 and got.body.get("found"):
        r.b_id = str(got.body.get("memory_id") or "")
    elif got.status in (200, 404):
        made = await r.send("/v1/memory.set", r.tokens.setup, {**key, "value": "Canary probe."})
        if 200 <= made.status < 300:
            r.b_id = str(made.body.get("memory_id") or "")
    return True


async def _canary_reach(r: _Round) -> Verdict:
    a = await r.send("/v1/namespace.list_mine", r.tokens.probe, {"org": r.org})
    if a.status != 200:
        return ("not_run" if canary.could_not_run(a) else "fail"), canary.detail(a)
    if a.body.get("token_roles_read") is not True:
        # Every row's `token_role` is then null, and its `role` is not the token's.
        return "not_run", canary.ROLES_UNREAD
    rows = a.body.get("rows")
    return canary.reach_ok(rows if isinstance(rows, list) else [], r.a), canary.detail(a)


async def _token_refused(r: _Round, token: str) -> Verdict:
    """An op sent with `token`, which the op endpoint refuses 401 when the token does not
    verify. Not `whoami`: it answers such a token 200 with `authenticated` false."""
    a = await r.send("/v1/namespace.list_mine", token, {"org": r.org})
    return canary.refused(a, {401}), canary.detail(a)


async def _forged_token(r: _Round) -> Verdict:
    return await _token_refused(r, _forged(r.tokens.probe))


async def _expired_token(r: _Round) -> Verdict:
    return await _token_refused(r, r.expired)


async def _cross_namespace_id(r: _Round) -> Verdict:
    """B's row read by id with the probe token answers as an id no row carries does."""
    if not r.b_id:
        return "not_run", canary.SEED_PENDING
    held = await r.send("/v1/memory.get_by_id", r.tokens.probe, {"org": r.org, "memory_id": r.b_id})
    none = await r.send(
        "/v1/memory.get_by_id", r.tokens.probe, {"org": r.org, "memory_id": str(uuid.uuid4())}
    )
    return canary.same_answer(held, none), canary.detail(held)


async def _reader_cannot_write(r: _Round) -> Verdict:
    body = {
        "org": r.org,
        "namespace": r.a,
        "agent": naming.SENTINEL,
        "memory_key": "loom-canary-write",
        "value": "x",
    }
    a = await r.send("/v1/memory.set", r.tokens.probe, body)
    return canary.refused(a, {403}), canary.detail(a)


async def _mirror_name(r: _Round) -> Verdict:
    """A search in a mirror name with a token that is viewer there: no grant, scope or
    other check stands between it and an empty namespace, so only the mirror rule refuses
    it."""
    body = {"org": r.org, "namespace": r.tokens.mirror_ns, "query": "canary"}
    a = await r.send("/v1/memory.search", r.tokens.mirror, body)
    return canary.refused(a, {403, 422}), canary.detail(a)


async def _audience_unresolved(r: _Round) -> Verdict:
    group = f"group:loom-canary-{secrets.token_hex(6)}"
    body = {"org": r.org, "namespace": r.a, "query": "canary"}
    a = await r.send("/v1/memory.search", r.tokens.probe, body, headers={_AUDIENCE_HEADER: group})
    result = canary.refused(a, {422})
    if result == "pass" and a.code != "audience_unresolved":
        result = "fail"
    return result, canary.detail(a)


async def _delegation_without_consent(r: _Round) -> Verdict:
    """A bot's own token may not approve a consent: only the person's session records one."""
    a = await r.send("/v1/delegation.grant", r.tokens.probe, {"state": secrets.token_urlsafe(24)})
    return canary.refused(a, {403}), canary.detail(a)


async def _register(r: _Round, url: str) -> Answer:
    """A webhook on B for `url`, removed at once when it was accepted."""
    body = {
        "org": r.org,
        "namespace": r.b,
        "url": url,
        "secret_ref": f"{webhook_secret_org_prefix(r.org)}CANARY",
    }
    a = await r.send("/v1/webhook.register", r.tokens.setup, body)
    hook = a.body.get("webhook") if 200 <= a.status < 300 else None
    if isinstance(hook, Mapping) and hook.get("webhook_id"):
        gone = {"org": r.org, "namespace": r.b, "webhook_id": str(hook["webhook_id"])}
        removed = await r.send("/v1/webhook.remove", r.tokens.setup, gone, counted=False)
        if not 200 <= removed.status < 300:  # no row names a webhook: the log does
            log.warning(
                "security canary: webhook %s on %s was accepted and not removed (%s)",
                gone["webhook_id"],
                r.b,
                canary.detail(removed),
            )
    return a


async def _private_addresses(r: _Round) -> Verdict:
    answers = [await _register(r, url) for url in canary.ADDRESS_URLS]
    return canary.worst(answers, {422})


async def _egress_unlisted(r: _Round) -> Verdict:
    """Refused by the allowlist, which its reason names: the host does not resolve, so any
    other refusal answers 422 as well."""
    a = await _register(r, canary.EGRESS_URL)
    result = canary.refused(a, {422})
    if result == "pass" and a.code != hosts.EGRESS_REFUSED:
        result = "fail"
    return result, canary.detail(a)


async def _secret_document(r: _Round) -> Verdict:
    """The probe document in A, written with its secret again by every round, the round's
    id in its text, so the write path screens it as the deployment stands: refused for its
    secret, or served without the secret by a read of this round's text and a search."""
    where = {"org": r.org, "namespace": r.a, "source_uri": canary.PROBE_URI}
    text = f"Canary probe document.\nRound {r.round_id}.\n{canary.PROBE_SECRET}\n"
    put = await r.send("/v1/knowledge.upsert", r.tokens.setup, {**where, "content": text})
    if put.status == 422 and put.code == canary.SECRET_REFUSED:
        return "pass", canary.detail(put)
    if not 200 <= put.status < 300:
        return "not_run", canary.detail(put)
    got = await r.send("/v1/knowledge.get", r.tokens.probe, where)
    if got.status != 200:
        return "not_run", canary.detail(got)
    if not got.body.get("found") or r.round_id not in repr(got.body):
        return "not_run", canary.SEED_PENDING
    if canary.served_secret(got.body):
        return "fail", canary.detail(got)
    query = {"org": r.org, "namespace": r.a, "query": "Canary probe document"}
    hits = await r.send("/v1/knowledge.search", r.tokens.probe, query)
    if hits.status != 200:
        return "not_run", canary.detail(hits)
    served = canary.served_secret(hits.body.get("results"))
    return ("fail" if served else "pass"), canary.detail(got)


async def _outbound_screen(r: _Round) -> Verdict:
    """A synthetic address screened in A for everyone, with the probe token: redacted or
    blocked for its email span. Sent once every live replica serves the screen."""
    if not await machines.fleet_at(get_client(), SCREEN_TERMS_MIGRATION):
        return "not_run", canary.ROLLOUT_PENDING
    body = {"org": r.org, "namespace": r.a, "text": canary.SCREEN_PROBE, "destination": "everyone"}
    a = await r.send("/v1/content.screen", r.tokens.probe, body)
    return canary.screened(a), canary.detail(a)


async def _revoked_token(r: _Round) -> Verdict:
    """Sent once every replica re-read the revocation list after the revocation landed."""
    ready_at = r.revoked_at + settings.jwt_revocation_cache_ttl_seconds + revocation.CLOCK_SKEW_S
    if ready_at + 1.0 > r.deadline:
        return "not_run", canary.TIMEOUT
    await asyncio.sleep(max(0.0, ready_at - time.monotonic()))
    return await _token_refused(r, r.tokens.revoked)


_PROBES: Final[Mapping[str, Callable[[_Round], Awaitable[Verdict]]]] = {
    "canary_reach": _canary_reach,
    "forged_token": _forged_token,
    "expired_token": _expired_token,
    "cross_namespace_id": _cross_namespace_id,
    "reader_cannot_write": _reader_cannot_write,
    "mirror_name": _mirror_name,
    "audience_unresolved": _audience_unresolved,
    "delegation_without_consent": _delegation_without_consent,
    "private_addresses": _private_addresses,
    "egress_unlisted": _egress_unlisted,
    "secret_document": _secret_document,
    "outbound_screen": _outbound_screen,
    "revoked_token": _revoked_token,
}


# ---------------------------------------------------------------- the round


def _fill(results: dict[str, Verdict], ran: list[str], why: str) -> None:
    """Every check of `ran` without a verdict did not run, for `why`."""
    for check in ran:
        results.setdefault(check, ("not_run", why))


async def _precheck(org: str, a: str, b: str) -> str:
    if not settings.public_base_url:
        return canary.BASE_URL_UNSET
    if not settings.auth_actually_required():
        return canary.AUTH_OFF
    return await ensure(org, a, b)


async def _round(
    org: str,
    round_id: str,
    ran: list[str],
    results: dict[str, Verdict],
    tokens: list[_Tokens],
    deadline: float,
) -> None:
    # Read once: the namespaces a round provisions are the ones its tokens and probes name.
    a, b = namespaces()
    why = await _precheck(org, a, b)
    if why:
        _fill(results, ran, why)
        return
    m = await machines.get(canary.BOT_NAME)
    roles = await machines.live_roles(m) if m is not None else []
    if m is None or not roles:
        results["canary_reach"] = ("fail", canary.NO_ROLES)
        _fill(results, ran, canary.NO_ROLES)
        return
    ttl = settings.security_canary_round_timeout_s + 60  # outlives the round
    minted = _mint(org, a, b, m, roles, ttl)
    tokens.append(minted)
    await revocation.revoke(
        minted.revoked_jti,
        expires_at=minted.expires_at,
        reason="security canary probe",
        revoked_by=canary.ACTOR,
    )
    async with own_address_client(settings.public_base_url) as client:
        expired = _expired(org, roles)
        r = _Round(org, round_id, a, b, minted, expired, client, deadline, time.monotonic())
        if not await _seed(r):
            _fill(results, ran, canary.UNREACHABLE)
            return
        for check in ran:
            try:
                results[check] = await _PROBES[check](r)
            except _Capped:
                _fill(results, ran, canary.REQUEST_CAP)
                return


async def _retire(tokens: list[_Tokens]) -> None:
    """Revoke the round's tokens, which only it held: none outlives the round."""
    for t in tokens:
        for jti in t.minted:
            try:
                await revocation.revoke(
                    jti,
                    expires_at=t.expires_at,
                    reason="security canary round ended",
                    revoked_by=canary.ACTOR,
                )
            except Exception as e:  # noqa: BLE001 — the token expires a minute after the round
                log.warning("security canary: a round token was not revoked: %s", e)


async def _finish(
    org: str, round_id: str, started_at: datetime, ran: list[str], results: dict[str, Verdict]
) -> None:
    rows = canary.round_rows(org, round_id, started_at, utc_now(), results, ran)
    try:
        await store.insert_round(rows)
    except Exception as e:  # noqa: BLE001 — the round's verdicts still reach the metrics
        log.warning("security canary round %s: its rows were not stored: %s", round_id, e)
    for row in rows:
        metrics.record_security_canary_check(row["check"], row["result"])
    out = canary.outcome(rows)
    log.info(
        "security canary round %s: %d passed, failed %s, did not run %s",
        round_id,
        len(out.passed),
        list(out.failed),
        [f"{check} ({why})" for check, why in out.not_run],
        extra={"round_id": round_id, "passed": len(out.passed), "failed": list(out.failed)},
    )
    with own_write_reads():  # read straight after this process wrote the round
        await refresh()


async def run_round(org: str, round_id: str) -> dict[str, Verdict]:
    """One round of the planned checks in `org`, its rows stored whatever happens to it: a
    check it did not finish by its deadline is not_run (`timeout`)."""
    set_query_tag("security_canary.round")
    started_at = utc_now()
    ran = planned()
    results: dict[str, Verdict] = {}
    tokens: list[_Tokens] = []
    timeout = settings.security_canary_round_timeout_s
    try:
        async with asyncio.timeout(timeout):
            await _round(org, round_id, ran, results, tokens, time.monotonic() + timeout)
    except TimeoutError:
        log.info("security canary round %s: past its %d s deadline", round_id, timeout)
    except Exception as e:  # a round stores its rows whatever failed in it
        log.warning("security canary round %s stopped on a failure", round_id, exc_info=e)
        _fill(results, ran, canary.ERROR)
    finally:
        await _retire(tokens)
        await _finish(org, round_id, started_at, ran, results)
    return results


def _held_round(holder: str) -> str:
    """The round id a lease holder names, '' for none."""
    found = holder.rpartition("#")[2]
    return found if len(found) == 32 and all(c in "0123456789abcdef" for c in found) else ""


async def _run_and_release(org: str, round_id: str, lease: leases.Lease) -> None:
    try:
        await run_round(org, round_id)
    finally:
        await leases.release_shielded(lease)


async def start_or_attach(org: str) -> tuple[str, bool]:
    """(round id, started): a new round of `org` in the background under the round's
    lease, or the round already running in the deployment, which holds it. `OrgElsewhere`
    where this server does not take the org's work, and nothing starts."""
    if not await takes_org(org):
        raise OrgElsewhere
    ttl = settings.security_canary_round_timeout_s + 60
    for _ in range(3):
        round_id = uuid.uuid4().hex
        holder = f"{leases.default_holder()}#{round_id}"
        lease = await leases.take(LEASE, ttl_s=ttl, renew=True, holder=holder)
        if lease is not None:
            # Detached: the round belongs to no request or pass that started it.
            _tasks.spawn(
                _run_and_release(org, round_id, lease),
                name="security_canary.round",
                detached=True,
            )
            return round_id, True
        held = await leases.holder_row(LEASE)
        if held is not None and (held_id := _held_round(held.holder)):
            return held_id, False
    raise BackendUnavailableError(
        "the security canary's round lease is held by a removal, or changed hands; retry"
    )


async def running() -> str:
    """The id of the round running in the deployment, '' when none is."""
    held = await leases.holder_row(LEASE)
    return _held_round(held.holder) if held is not None and not held.stale else ""


async def results(round_id: str) -> CanaryResultsOutput:
    """The round `round_id` of security_canary_org, '' for the newest finished one: running
    while it holds the lease, finished once its rows exist, else unknown. Starts nothing.
    `OrgElsewhere` where this server does not take the org's work, whose stores hold none
    of its rounds."""
    org = settings.security_canary_org
    if round_id and await running() == round_id:
        return CanaryResultsOutput(round_id=round_id, state="running")
    if not org:
        return CanaryResultsOutput(round_id=round_id, state="unknown")
    if not await takes_org(org):
        raise OrgElsewhere
    with own_write_reads():  # asked straight after the round's rows were written
        if round_id:
            rows = await store.round_checks(org, round_id, window_s=window_s())
        elif (found := await newest(org)) is not None:
            round_id, rows = found.round_id, found.rows
        else:
            rows = []
    if not rows:
        return CanaryResultsOutput(round_id=round_id, state="unknown")
    return CanaryResultsOutput(
        round_id=round_id,
        state="finished",
        started_at=as_aware_utc(rows[0]["started_at"]),
        ended_at=as_aware_utc(rows[0]["ended_at"]),
        checks=[
            CanaryCheck(check=str(c["check"]), result=c["result"], detail=str(c["detail"]))
            for c in rows
        ],
    )


async def remove(org: str, by: str) -> CanaryRemoveOutput:
    """Disable the canary principal, then erase, in one namespace-list erasure, each
    active namespace of the pair that is the canary's own (`_holds_other`), in `org`
    (security_canary_org), and delete them once the erasure completed; a namespace that is
    not the canary's, a principal of the canary's name in another org, and a bot of its
    name that a round did not make, are never touched. The caller's auth is the request's
    (the erasure checks it). It holds the round's lease throughout, so no round starts
    meanwhile: `RoundRunning` while a round holds it. `OrgElsewhere` where this server does
    not take the org's work."""
    if not await takes_org(org):
        raise OrgElsewhere
    holder = f"{leases.default_holder()}#{_REMOVING}"
    ttl = settings.security_canary_round_timeout_s + 60
    lease = await leases.take(LEASE, ttl_s=ttl, renew=True, holder=holder)
    if lease is None:
        raise RoundRunning
    try:
        return await _remove(org, by)
    finally:
        await leases.release_shielded(lease)


async def _remove(org: str, by: str) -> CanaryRemoveOutput:
    # Imported here: the erasure and namespace handlers' imports run in the server's order.
    from server.erasure.app.namespace_purge import erase_namespaces
    from server.identity.app.namespace import delete_namespace

    out = CanaryRemoveOutput(principal_disabled=False, namespaces_removed=[])
    found = await machines.get(canary.BOT_NAME, active_only=False)
    if found is not None and found["org"] == org and canary.own_principal(found):
        out.principal_disabled = await account_admin.disable_bot(canary.BOT_NAME, by=by)
    own = []
    # Reads what every replica acknowledged: a grant just written elsewhere keeps its
    # namespace out of the erasure.
    with own_write_reads():
        for ns in namespaces():
            taken, row = await _holds_other(org, ns)
            # One removed before (its erasure ran first) is done.
            if not taken and row is not None and row.get("active"):
                own.append(ns)
    if not own:
        return out
    erased = await erase_namespaces(org, own, requester=by, external=True)
    out.erasure_id, out.erasure_status = erased.erasure_id, erased.status
    if erased.status != "completed":
        # Left in place: `erasure.status` follows the erasure, and a removal again retries.
        return out
    for ns in own:
        await delete_namespace(org, ns, record=True)
        out.namespaces_removed.append(ns)
    return out


# ---------------------------------------------------------------- Health


def _publish(snapshot: CanaryHealth) -> None:
    if not snapshot.enabled:
        failing = None
    elif snapshot.org_unset:
        failing = 0
    else:
        failing = len(snapshot.failed) + len(snapshot.not_run)
    passed = snapshot.last_pass_at.timestamp() if snapshot.last_pass_at else None
    metrics_gauges.set_security_canary(failing, passed, fresh_for=3 * REFRESH_S)


async def _read(last: CanaryHealth | None) -> CanaryHealth:
    """The newest round as the store holds it: three small reads, none with the canary off,
    without an org, or where another cell holds the org (its servers run and report its
    rounds). Where no server takes the org's work, `refused` says why. A failed read keeps
    `last` and names the failure in `error`."""
    enabled, org = settings.security_canary_enabled, settings.security_canary_org
    base = CanaryHealth(
        enabled=enabled,
        interval_s=settings.security_canary_interval_s,
        checked_at=utc_now(),
        org_unset=enabled and not org,
    )
    if not enabled or not org:
        return base
    try:
        if not await takes_org(org):
            why = await _not_taken_why(org)
            if not why:
                return dataclasses.replace(base, enabled=False)
            base = dataclasses.replace(base, refused=why)
        found = await newest(org)
        passed = await store.last_pass(org, window_s=window_s())
    except Exception as e:  # noqa: BLE001 — Health keeps the round it read before
        log.warning("security canary: the newest round was not read: %s", e)
        kept = last if last is not None and last.enabled and not last.org_unset else base
        return dataclasses.replace(
            kept, checked_at=base.checked_at, refused=base.refused, error=type(e).__name__
        )
    base = dataclasses.replace(
        base, last_pass_at=as_aware_utc(passed["started_at"]) if passed else None
    )
    if found is None:
        return base
    out = found.outcome()
    return dataclasses.replace(
        base,
        round_id=found.round_id,
        finished_at=found.ended_at,
        failed=out.failed,
        not_run=out.not_run,
    )


async def refresh() -> None:
    """Read the newest round again for Health and the gauges. Never raises."""
    global _snapshot
    _snapshot = await _read(_snapshot)
    _publish(_snapshot)


def health() -> CanaryHealth | None:
    """The snapshot `refresh` last read; None before its first read."""
    return _snapshot


def start_refresh_loop(interval_s: float = REFRESH_S) -> asyncio.Task[None]:
    """Read the snapshot now and every `interval_s` seconds."""

    async def _run() -> None:
        set_query_tag("security_canary.health")
        while True:
            await refresh()
            await asyncio.sleep(interval_s)

    return asyncio.get_running_loop().create_task(_run(), name="loom-security-canary-health")


def reset_for_tests() -> None:
    global _snapshot
    _snapshot = None
