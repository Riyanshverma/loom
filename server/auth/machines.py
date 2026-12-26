"""Bots and CI jobs: machine identities that never sign in at an identity
provider and never hold a long-lived secret.

An operator registers one (`loom bot create`) with the namespaces its data
belongs in and how it proves itself at /oauth/token; each proof gets a
service-account token for `sa:<name>`: an hour, or the identity's own maximum
(`max_access_token_s`, at most a day) when shorter, unless the request asks for
another lifetime (`expires_in`) up to that maximum:

- a key: the bot signs a short assertion with its private key, the
  client-credentials grant with `private_key_jwt` (RFC 7523);
- a workload trust: a CI job hands over the OIDC token its platform issued
  for this run, accepted only from exactly the registered issuer, for its
  audience, with every listed claim matching (RFC 8693 token exchange).

Disabling one (`loom bot disable`) refuses every later proof and revokes the
tokens it already has. One registered `--platform-admin` names no namespace:
each of its tokens holds the platform_admin role, which spans every org.

Under the Postgres authority the bots are rows of the Postgres table
(`server.auth.pg_machines`, schemas/pg_migrations/090_service_accounts.sql), copied
from ClickHouse at the upgrade's boot (`copy_step`); ClickHouse-only keeps the
ClickHouse table.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypedDict

import httpx
import jwt

from server.auth import bot_flags, pg_machines
from server.auth.dpop import thumbprint
from server.auth.keyring import MIN_RSA_BITS
from server.core import governance_journal, instances, mode_steps, pg, pg_registry, star_patterns
from server.core.ch import get_client, own_write_reads
from server.core.errors import GrantBusyError, OverloadedError
from server.core.repo_base import _CHClient
from server.core.versions import next_version

log = logging.getLogger(__name__)

TABLE = "loom.machine_identities"
TOKEN_TTL = 3600
# not a setting: the ceiling an identity's own maximum may name, a product limit
MAX_TOKEN_TTL = 86400
# not a setting: a shorter one would run out before its first use (verify's leeway)
MIN_TOKEN_TTL = 60
_PLATFORM_ADMIN_MIGRATION = 76  # schemas/migrations/076_machine_platform_admin.sql
ACCESS_TOKEN_MIGRATION = 77  # schemas/migrations/077_machine_access_token_ttl.sql
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
# RFC 8693 token types: a JWT (a workload's token, a delegating bot's key proof), an OIDC
# ID token, a delegating bot's refresh grant, and the access token an exchange answers.
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
REFRESH_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:refresh_token"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
# What a workload's exchange takes as its subject token.
SUBJECT_TOKEN_TYPES = frozenset({JWT_TOKEN_TYPE, "urn:ietf:params:oauth:token-type:id_token"})
KEY_ALGORITHMS = frozenset({"ES256", "RS256", "EdDSA"})
_WORKLOAD_ALGORITHMS = ["RS256", "ES256"]
_ASSERTION_MAX_S = 300  # an assertion is made for one request, not kept
_LEEWAY_S = 30


class FlagColumns(TypedDict):
    """A bot's flags and attributes as its row holds them (server/auth/bot_flags.py), each
    "no flag" by default: the narrowing flags its tokens carry, and the attributes only
    its row holds."""

    read_only: bool
    grants_only: bool
    grants_only_max_role: str  # '' reads as viewer
    acting_for: str  # '' reads as attribution
    require_audience: bool
    companion_writer: str  # the bot that writes what this one reads; '' for none
    declares_derivation: bool
    isolates_contexts: bool
    delegation: str
    public_client: bool
    client_id_url: str
    redirect_uris: list[str]
    reads_as: list[str]
    audience_groups: list[str]


class Machine(FlagColumns):
    name: str
    org: str
    ns_roles: list[tuple[str, str]]
    public_keys: str
    issuer: str
    audience: str
    claims: dict[str, str]
    # A trust that tells agents apart (server/auth/agents.py); '' for one bot.
    agent_claim: str
    # Where the issuer publishes its keys; '' = its OIDC discovery says.
    jwks_uri: str
    # The longest a workload token may live to be taken, and how many agents
    # the trust may make.
    max_token_s: int
    max_agents: int
    # The longest token a proof may be issued when the request asks for one
    # (`expires_in`); without one it gets an hour, or this when shorter.
    max_access_token_s: int
    # Its tokens carry the platform_admin role, which spans every org; such a
    # bot names no namespace and tells no agents apart (`account_admin.bot_from`).
    platform_admin: bool


async def platform_admin_tokens_ready(ch: Any) -> bool:
    """Older replicas accept admin JWTs without protecting human sign-in changes."""
    return await fleet_at(ch, _PLATFORM_ADMIN_MIGRATION)


async def access_token_maximum_ready(ch: Any) -> bool:
    """Older replicas issue an hour whatever the maximum, and reset it when they save."""
    return await fleet_at(ch, ACCESS_TOKEN_MIGRATION)


# The text of every refusal with reason `rollout_incomplete`: a write that waits for
# `fleet_at`, retried after 30 seconds.
ROLLOUT_INCOMPLETE = "not every Loom server runs this version yet; try again in a minute"


async def fleet_at(ch: Any, migration: int) -> bool:
    """Every live replica, in every deployment, runs `migration` or later
    (`instances.fleet_state`). An unread fleet answers False, so what it gates refuses."""
    return await instances.fleet_state(ch, migration) is True


def rollout_refusal(*, stored_nothing: bool = False) -> OverloadedError:
    """The refusal of a call that waits for every live replica to run a migration: 503
    `rollout_incomplete` with `ROLLOUT_INCOMPLETE`, retried after 30 seconds.
    `stored_nothing`: the caller asks before it writes anything, so the refusal names
    `retryable: true`; any other names no `retryable`, and the transport decides it."""
    named = {"retryable": True} if stored_nothing else {}
    return OverloadedError(
        ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete", **named
    )


async def require_fleet(ch: Any, migration: int) -> None:
    """Refuse a write (`rollout_refusal`) until every live replica runs `migration`
    (`fleet_at`); an unread fleet refuses."""
    if not await fleet_at(ch, migration):
        raise rollout_refusal()


async def require_fleet_cached(migration: int) -> None:
    """`require_fleet` on `instances.fleet_at_cached`'s answer, for a gate asked on
    every request."""
    if not await instances.fleet_at_cached(migration):
        raise rollout_refusal()


class Refused(Exception):
    """A proof Loom does not accept; `error` is the OAuth error code, `extra` the fields
    the answer carries beside it, each a string the server built, and `retry_after_s`,
    when set, the seconds its `Retry-After` names."""

    def __init__(
        self,
        error: str,
        description: str = "",
        *,
        extra: dict[str, str] | None = None,
        retry_after_s: int = 0,
    ) -> None:
        super().__init__(description or error)
        self.error, self.description = error, description
        self.extra = extra or {}
        self.retry_after_s = retry_after_s


# The token subject of a machine identity: `sa:<name>`, its agents' `sa:<name>:<agent>`.
SUBJECT_PREFIX = "sa:"


def subject(name: str) -> str:
    return f"{SUBJECT_PREFIX}{name}"


def is_machine_subject(subject_: str) -> bool:
    """Whether a token subject is a machine identity's: a bot's `sa:<name>`, or one of its
    agents' `sa:<name>:<agent>`, in any case."""
    return subject_.lower().startswith(SUBJECT_PREFIX)


class Moved(GrantBusyError):
    """Bot `name` is in another org than the one its caller admitted or read: a replace
    moved it, or an absorb landed the name since. Nothing was saved; the caller retries,
    and the org it is in then is admitted or read."""


def moved(name: str) -> Moved:
    return Moved(f"bot {name!r} moved to another org; send this again")


async def get(name: str, *, active_only: bool = True, ch: Any = None) -> Machine | None:
    """The machine identity `name` (only an active one, unless `active_only` is
    off for an operator finishing a disable), read as of every write that
    landed: a replica a moment behind must not mint for a bot just disabled."""
    row = await _stored(name, active_only=active_only, ch=ch)
    return _machine(row) if row is not None else None


async def _stored(name: str, *, active_only: bool, ch: Any = None) -> dict[str, Any] | None:
    """The row saved for `name`, every column, as of every write that landed (only an
    active one when `active_only`)."""
    if pg.enabled():
        return await pg_machines.get(name, active_only=active_only)
    active = " AND active = 1" if active_only else ""
    with own_write_reads():
        row: dict[str, Any] | None = await (ch or get_client()).query_one(
            f"SELECT * FROM {TABLE} FINAL WHERE name = {{name:String}}{active}",
            params={"name": name},
        )
    return row


async def orgs_of(names: Sequence[str], *, ch: Any = None) -> dict[str, str]:
    """The org of each bot of `names` the registry holds, active or disabled."""
    if pg.enabled():
        return await pg_machines.orgs_of(names)
    with own_write_reads():
        rows = await (ch or get_client()).query_all(
            f"SELECT name, org FROM {TABLE} FINAL WHERE name IN {{names:Array(String)}}",
            params={"names": list(names)},
        )
    return {str(r["name"]): str(r["org"]) for r in rows}


def _machine(row: dict[str, Any]) -> Machine:
    return {
        "name": row["name"],
        "org": row["org"],
        "ns_roles": [(str(ns), str(role)) for ns, role in row["ns_roles"]],
        "public_keys": row["public_keys"],
        "issuer": row["issuer"],
        "audience": row["audience"],
        "claims": dict(row["claims"]),
        "agent_claim": row["agent_claim"],
        "jwks_uri": row["jwks_uri"],
        "max_token_s": int(row["max_token_s"]),
        "max_agents": int(row["max_agents"]),
        "max_access_token_s": int(row["max_access_token_s"]),
        "platform_admin": bool(row.get("platform_admin", 0)),  # a row of a build before it
        # Read from a ClickHouse row (UInt8, arrays) or a Postgres one (boolean, text[]).
        "read_only": bool(row.get("read_only", 0)),
        "grants_only": bool(row.get("grants_only", 0)),
        "grants_only_max_role": str(row.get("grants_only_max_role") or ""),
        "acting_for": str(row.get("acting_for") or ""),
        "require_audience": bool(row.get("require_audience", 0)),
        "companion_writer": str(row.get("companion_writer") or ""),
        "declares_derivation": bool(row.get("declares_derivation", 0)),
        "isolates_contexts": bool(row.get("isolates_contexts", 0)),
        "delegation": str(row.get("delegation") or ""),
        "public_client": bool(row.get("public_client", 0)),
        "client_id_url": str(row.get("client_id_url") or ""),
        "redirect_uris": [str(u) for u in row.get("redirect_uris") or ()],
        "reads_as": [str(label) for label in row.get("reads_as") or ()],
        "audience_groups": [str(g) for g in row.get("audience_groups") or ()],
    }


def asked_lifetime(raw: str | None) -> int | None:
    """Parse an optional lifetime in whole seconds, refusing invalid requests."""
    if raw is None or raw == "":
        return None
    refused = f"expires_in is a whole number of seconds, {MIN_TOKEN_TTL} or more"
    if not (raw.isascii() and raw.isdigit()):
        raise Refused("invalid_request", refused)
    digits = raw.lstrip("0")
    # Ten digits or more is past any maximum, and is cut to it: never converted
    # whole, as Python refuses a string of thousands of digits.
    value = MAX_TOKEN_TTL if len(digits) >= 10 else int(digits or "0")
    if value < MIN_TOKEN_TTL:
        raise Refused("invalid_request", refused)
    return value


def token_lifetime(m: Machine, asked: int | None) -> int:
    """Cap the requested or default lifetime at the bot's maximum (bot_from keeps it
    within a day)."""
    return min(TOKEN_TTL if asked is None else asked, m["max_access_token_s"])


async def live_roles(m: Machine) -> list[tuple[str, str]]:
    """The bot's (namespace, role) pairs on namespaces still active: one
    released or deleted since the bot was made grants it nothing."""
    active = await active_namespaces(m["org"], [ns for ns, _ in m["ns_roles"]])
    return [(ns, role) for ns, role in m["ns_roles"] if ns in active]


async def active_namespaces(org: str, names: list[str]) -> set[str]:
    """Those of `names` that are active namespaces of `org`."""
    if not names:
        return set()
    if pg.enabled():
        rows = await pg_registry.select(
            ("namespace",), "org = $1 AND namespace = ANY($2::text[]) AND active", org, names
        )
        return {r["namespace"] for r in rows}
    with own_write_reads():  # "register it, then the bot" may have used another replica
        rows = await get_client().query_all(
            "SELECT namespace FROM loom.namespaces FINAL WHERE org = {org:String} "
            "AND namespace IN {names:Array(String)} AND active",
            params={"org": org, "names": names},
        )
    return {r["namespace"] for r in rows}


async def naming(
    org: str, namespace: str, *, active_only: bool = True, ch: Any = None
) -> list[str]:
    """The bots naming (org, namespace): the active ones, or with `active_only` off the
    disabled ones too."""
    if pg.enabled():
        return await pg_machines.naming(org, namespace, active_only=active_only)
    ch = ch or get_client()
    active = " AND active = 1" if active_only else ""
    with own_write_reads():
        rows = await ch.query_all(
            f"SELECT name FROM {TABLE} FINAL WHERE org = {{org:String}}{active} "
            "AND arrayExists(r -> r.1 = {ns:String}, ns_roles)",
            params={"org": org, "ns": namespace},
        )
    return [str(r["name"]) for r in rows]


async def forget_namespace(org: str, namespace: str, *, ch: Any = None) -> list[str]:
    """Drop (org, namespace) from every bot of `org` registered on it, a disabled one
    included: it was released, and a next holder of the name is not who the bot was made
    for. A bot keeps its state and its `updated_by`, which a registration, a replace or a
    disable sets to the operator who made it. A release cut off in a bot's save keeps the
    claims it holds until that save has answered; a save that is itself cut off, at the
    claims' end or by a stop that does not wait for it, leaves them to expire. Returns the
    bots changed."""
    ch = ch or get_client()
    from server.auth.grant_claims import bot_change, to_its_end_within_claims

    changed = []
    for name in await naming(org, namespace, active_only=False, ch=ch):
        async with bot_change(name):  # read again under it: a disable or replace may land
            row = await _stored(name, active_only=False, ch=ch)
            if row is None or row["org"] != org:
                continue  # a replace moved it: a pair it holds is another org's
            m = _machine(row)
            kept = [(ns, role) for ns, role in m["ns_roles"] if ns != namespace]
            if len(kept) == len(m["ns_roles"]):
                continue
            m["ns_roles"] = kept
            # To its end, so a cut-off cannot release the bot while its row is in flight.
            await to_its_end_within_claims(
                save(m, by=row["updated_by"], active=bool(row["active"]), ch=ch),
                name=f"bot-release-save {name}",
            )
            changed.append(name)
    return changed


async def declared_labels(org: str) -> set[str]:
    """The identity labels (`reads_as`) the active bots of `org` declare."""
    if pg.enabled():
        return await pg_machines.declared_labels(org)
    with own_write_reads():  # a bot another replica saved a moment ago counts
        rows = await get_client().query_all(
            f"SELECT DISTINCT arrayJoin(reads_as) AS label FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND active = 1",
            params={"org": org},
        )
    return {str(r["label"]) for r in rows}


async def listed() -> list[dict[str, Any]]:
    if pg.enabled():
        return await pg_machines.listed()
    with own_write_reads():  # a trust another replica saved a moment ago counts
        return await get_client().query_all(
            f"SELECT name, org, ns_roles, public_keys != '' AS has_key, issuer, audience, claims, "
            f"agent_claim, jwks_uri, max_token_s, max_agents, max_access_token_s, "
            f"platform_admin, {', '.join(bot_flags.COLUMNS)}, active, updated_by, "
            f"updated_at FROM {TABLE} FINAL ORDER BY name"
        )


async def save(
    m: Machine, *, by: str, active: bool, ch: Any = None, replaces: str | None = None
) -> None:
    """Save bot `m`. Under Postgres, `replaces` is the org of the row of its name the caller
    read, which the save may delete, and it raises Moved when another org holds the name
    (an absorb landed it since); ClickHouse keys a bot by its name alone."""
    row = {
        **m,
        "platform_admin": int(m.get("platform_admin", False)),
        "active": int(active),
        "updated_by": by,
        "updated_at": datetime.now(UTC),
    }
    if pg.enabled():
        # Before governed_write records a narrowing that never commits.
        pg_machines.refuse(row)
    await governance_journal.governed_write(
        TABLE,
        [row],
        lambda: _save(row, ch=ch, replaces=replaces),
        # Postgres keys a name's row by its org too.
        stored=lambda: governance_journal.one_row(_stored(m["name"], active_only=False, ch=ch)),
    )


async def _save(row: dict[str, Any], *, ch: Any, replaces: str | None) -> None:
    from server.auth.authz import forget_ended

    name = row["name"]
    if pg.enabled():
        # In place, the name's row in the org it replaces deleted with it.
        forget_ended("bot", name)
        try:
            if not await pg_machines.save(row, replaces=replaces):
                raise moved(name)
        finally:  # a write that raised may have landed
            forget_ended("bot", name)
        return
    # Past the name's newest row, whichever replica's clock wrote it: under
    # FINAL a later change with a lower version would be lost.
    ch = ch or get_client()
    version = await next_version(ch, TABLE, {"name": name})
    forget_ended("bot", name)
    try:
        await ch.insert(TABLE, [{**row, "version": version}])
    finally:  # a write that raised may have landed
        forget_ended("bot", name)


async def verify_assertion(
    assertion: str, client_id: str, audiences: list[str]
) -> tuple[Machine, dict[str, Any]]:
    """The machine a client assertion proves, and its claims. The assertion
    names its machine (`iss` = `sub` = the name), is signed by one of its
    keys, is meant for this token endpoint and lives at most five minutes;
    the caller spends its `jti` once. A person assertion, whose `sub` is the
    person's address, is no client assertion."""
    try:
        name = str(jwt.decode(assertion, options={"verify_signature": False}).get("iss") or "")
    except jwt.PyJWTError:
        raise Refused("invalid_client", "the client assertion is not a JWT") from None
    m = await get(name) if name and client_id in ("", name) else None
    if m is None or not m["public_keys"]:
        raise Refused("invalid_client")
    claims = _signed_by(assertion, m, audiences, error="invalid_client", what="client assertion")
    if claims["sub"] != name:
        raise Refused("invalid_client", "the assertion's sub must be the client")
    return m, claims


def _signed_by(
    assertion: str, m: Machine, audiences: list[str], *, error: str, what: str
) -> dict[str, Any]:
    """The claims of `assertion`, signed by one of bot `m`'s registered keys (the one its
    header's `kid` names, when it names one) with a key algorithm Loom takes, issued by the
    bot for one of `audiences`, with every claim a proof carries, and living at most five
    minutes; Refused with OAuth code `error` otherwise."""
    try:
        kid = jwt.get_unverified_header(assertion).get("kid")
    except jwt.PyJWTError:
        raise Refused(error, f"the {what} is not a JWT") from None
    keys = [k for k in jwt.PyJWKSet.from_json(m["public_keys"]).keys if kid in (None, k.key_id)]
    for key in keys:
        if key.algorithm_name not in KEY_ALGORITHMS:
            continue
        try:
            claims: dict[str, Any] = jwt.decode(
                assertion,
                key.key,
                algorithms=[key.algorithm_name],
                audience=audiences,
                issuer=m["name"],
                options={"require": ["exp", "iat", "jti", "iss", "sub", "aud"]},
                leeway=_LEEWAY_S,
            )
        except jwt.InvalidSignatureError:
            continue
        except jwt.PyJWTError as e:
            raise Refused(error, f"{what} refused: {e}") from None
        if int(claims["exp"]) - int(claims["iat"]) > _ASSERTION_MAX_S:
            raise Refused(error, f"the {what} may live at most 5 minutes")
        return claims
    raise Refused(error, f"no registered key signed the {what}")


# The header `typ` of a person assertion: a bot's own signed statement of the person it
# asks to read as, which a client assertion never carries.
PERSON_ASSERTION_TYP = "loom-person+jwt"
# not a setting: a person assertion's longest address, RFC 5321's local-part and domain limits
_ADDRESS_MAX = 320


@dataclass(frozen=True)
class PersonAssertion:
    """What a person assertion proves: the address of the person the bot asks to read
    as, in lower case, and the `jti` and `exp` its single use is spent by."""

    email: str
    jti: str
    exp: int


def verify_person_assertion(assertion: str, m: Machine, audiences: list[str]) -> PersonAssertion:
    """The person assertion bot `m` (proved by its client assertion) sent: header `typ`
    `loom-person+jwt`, signed by one of the bot's keys, issued by the bot for this token
    endpoint, living at most five minutes, and naming as `sub` one address. Refused
    `invalid_grant` otherwise, so a client assertion is no person assertion; the caller
    spends its `jti` once."""
    try:
        typ = jwt.get_unverified_header(assertion).get("typ")
    except jwt.PyJWTError:
        raise Refused("invalid_grant", "the person assertion is not a JWT") from None
    if typ != PERSON_ASSERTION_TYP:
        raise Refused(
            "invalid_grant", f"send a person assertion: a JWT of typ {PERSON_ASSERTION_TYP}"
        )
    claims = _signed_by(assertion, m, audiences, error="invalid_grant", what="person assertion")
    sub = claims["sub"]
    if (
        not isinstance(sub, str)
        or any(c.isspace() for c in sub)
        or len(sub) > _ADDRESS_MAX
        or sub.count("@") != 1
        or not all(sub.split("@"))
    ):
        raise Refused("invalid_grant", "the person assertion's sub must be the person's address")
    return PersonAssertion(email=sub.lower(), jti=str(claims["jti"]), exp=int(claims["exp"]))


async def verify_workload(token: str, name: str) -> tuple[Machine, dict[str, Any]]:
    """The machine whose workload trust `token` satisfies, and its claims.
    Only the registered issuer's keys are ever fetched."""
    m = await get(name)
    if m is None or not m["issuer"] or not m["claims"]:
        raise Refused("invalid_client")
    if _unverified(token).get("iss") != m["issuer"]:
        raise Refused("invalid_grant", "the subject token is from another issuer")
    claims = await _signed(token, m)
    _meets(m, claims)
    return m, claims


async def verify_any_workload(token: str) -> tuple[Machine, dict[str, Any]]:
    """`verify_workload` for an exchange that names no client: the one active
    trust of the token's issuer whose audience and claims it meets (RFC 8693
    makes client_id optional; trusts of one issuer differ by their claims).
    The signature is checked once per place the trusts take keys from."""
    unverified = _unverified(token)
    aud = unverified.get("aud")
    # Read before the signature is: anything but strings is no audience.
    auds = {a for a in (aud if isinstance(aud, list) else [aud]) if isinstance(a, str)}
    if pg.enabled():
        rows = await pg_machines.of_issuer(str(unverified.get("iss", "")))
    else:
        with own_write_reads():
            rows = await get_client().query_all(
                f"SELECT * FROM {TABLE} FINAL WHERE issuer = {{iss:String}} AND active = 1 "
                "ORDER BY name",
                params={"iss": str(unverified.get("iss", ""))},
            )
    trusts = [m for m in map(_machine, rows) if m["claims"] and m["audience"] in auds]
    signed: dict[tuple[str, str], dict[str, Any] | Refused] = {}
    met: list[tuple[Machine, dict[str, Any]]] = []
    away: list[tuple[Machine, Refused]] = []  # trusts whose keys could not be had
    reasons: list[str] = []  # for the log: the presenter learns no trust's claims
    for m in trusts:
        source = (m["jwks_uri"], m["audience"])
        if source not in signed:
            try:
                signed[source] = await _signed(token, m)
            except Refused as e:
                signed[source] = e
        claims = signed[source]
        if isinstance(claims, Refused):
            if claims.error == "temporarily_unavailable":
                away.append((m, claims))
            reasons.append(f"{m['name']}: {claims}")
            continue
        try:
            _meets(m, claims)
            met.append((m, claims))
        except Refused as e:
            reasons.append(f"{m['name']}: {e}")
    if len(met) > 1:
        log.warning("workload token meets trusts %s", ", ".join(m["name"] for m, _ in met))
        raise Refused("invalid_request", "the subject token meets several trusts; name one")
    if met:
        # The claims are signed now: a trust whose keys are away matters only if
        # it would take them too, and then the answer must wait for its keys.
        for m, outage in away:
            if _could_meet(m, met[0][1]):
                raise outage
        return met[0]
    if away:
        raise away[0][1]
    log.info("workload token taken by no trust: %s", "; ".join(reasons) or "none of its issuer")
    raise Refused("invalid_grant", "no trust of this issuer takes the subject token")


def _could_meet(m: Machine, claims: dict[str, Any]) -> bool:
    try:
        _meets(m, claims)
    except Refused:
        return False
    return True


def _unverified(token: str) -> dict[str, Any]:
    try:
        claims: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        raise Refused("invalid_grant", "the subject token is not a JWT") from None
    return claims


async def _signed(token: str, m: Machine) -> dict[str, Any]:
    """The token's claims, its signature checked with the keys `m` takes."""
    from server.auth import issuer_keys, oidc

    try:
        jwks_uri = m["jwks_uri"] or await _jwks_uri(m["issuer"])
        kid = jwt.get_unverified_header(token).get("kid")
        found = await issuer_keys.key_for(
            jwks_uri, kid if isinstance(kid, str) else "", sign_in=False
        )
        if found is None:
            raise jwt.InvalidTokenError(f"the issuer has no signing key {kid!r}")
        claims: dict[str, Any] = jwt.decode(
            token,
            found.key,
            algorithms=_WORKLOAD_ALGORITHMS,
            audience=m["audience"],
            issuer=m["issuer"],
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=_LEEWAY_S,
        )
    except (*oidc.PROVIDER_AWAY, _Undiscovered) as e:
        # The answer is unauthenticated: the keys' URL and the network error are logged.
        log.warning(
            "workload token: the issuer's keys could not be read: %s: %s", type(e).__name__, e
        )
        raise Refused(
            "temporarily_unavailable", "the issuer's keys could not be read; retry"
        ) from e
    except (jwt.PyJWTError, ValueError, KeyError) as e:
        raise Refused("invalid_grant", f"subject token refused: {e}") from None
    return claims


def _meets(m: Machine, claims: dict[str, Any]) -> None:
    """Refused unless the verified claims meet the trust."""
    # A long-lived token is a credential to replay: the platform should not
    # issue one for this, and Loom does not take it.
    if int(claims["exp"]) - int(claims["iat"]) > m["max_token_s"]:
        raise Refused("invalid_grant", f"the subject token may live at most {m['max_token_s']} s")
    for claim, want in m["claims"].items():
        if not star_patterns.matches(want, str(claims.get(claim, ""))):
            raise Refused("invalid_grant", f"claim {claim!r} does not match the trust")


class _Undiscovered(Exception):
    """The issuer's discovery document could not be read, or does not name it."""


_discovered: dict[str, tuple[str, float]] = {}  # issuer -> (jwks_uri, read at)


async def _jwks_uri(issuer: str) -> str:
    from server.clients._http import get_client as http
    from server.settings import settings

    cached = _discovered.get(issuer)
    if cached and time.monotonic() - cached[1] < settings.auth_machine_discovery_ttl_s:
        return cached[0]
    try:
        r = await http().get(
            f"{issuer.rstrip('/')}/.well-known/openid-configuration",
            timeout=settings.identity_provider_timeout_s,
        )
        r.raise_for_status()
        doc = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise _Undiscovered(type(e).__name__) from e
    # A document that does not match is a trust registered wrong, not a fault to retry.
    if not isinstance(doc, dict) or doc.get("issuer") != issuer:
        raise Refused("invalid_client", "the trust's issuer names another in its discovery")
    jwks_uri = str(doc.get("jwks_uri", ""))
    if not jwks_uri.startswith("https://"):
        raise Refused("invalid_client", "the trust's issuer names no https jwks_uri")
    _discovered[issuer] = (jwks_uri, time.monotonic())
    return jwks_uri


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------

STEP = pg_machines.STEP
_COPY_PAGE = 5000  # not a setting: one read and one transaction of a step run once


def copy_step(ch: _CHClient) -> mode_steps.Step:
    """The one-time step that copies every bot from ClickHouse into Postgres, a page of names
    at a time from the last name copied. No erasure reaches a bot, which holds no memory
    content, so it leaves no saga's scope out; an org's deletion, which runs after the boot,
    deletes the copied rows. It clears nothing: no build reads ClickHouse's rows under the
    Postgres authority."""

    async def page(after: str | None) -> mode_steps.Page:
        rows = await _copy_page(ch, after, _COPY_PAGE)
        if not rows:
            return mode_steps.Page(None, None)
        last = rows[-1]["name"] if len(rows) == _COPY_PAGE else None
        return mode_steps.Page(lambda conn: pg_machines.copy_rows(conn, rows), last)

    return mode_steps.Step(page)


async def _copy_page(ch: _CHClient, after: str | None, limit: int) -> list[dict[str, Any]]:
    """The next `limit` bots after the name `after`, in name order: every row, a disabled
    one too, since none lapses."""
    return await ch.query_all(
        f"SELECT * FROM {TABLE} FINAL WHERE name > {{after:String}} "
        "ORDER BY name LIMIT {limit:UInt32}",
        params={"after": after or "", "limit": limit},
    )


def public_jwks(public_pem: bytes) -> str:
    """A JWKS holding one public key (PEM: P-256, RSA of 2048 bits or more, or
    Ed25519), with its algorithm and its RFC 7638 thumbprint as `kid`."""
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from jwt.algorithms import ECAlgorithm, OKPAlgorithm, RSAAlgorithm

    key = load_pem_public_key(public_pem)
    if isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name == "secp256r1":
        jwk, alg = ECAlgorithm.to_jwk(key, as_dict=True), "ES256"
    elif isinstance(key, rsa.RSAPublicKey) and key.key_size >= MIN_RSA_BITS:
        jwk, alg = RSAAlgorithm.to_jwk(key, as_dict=True), "RS256"
    elif isinstance(key, ed25519.Ed25519PublicKey):
        jwk, alg = OKPAlgorithm.to_jwk(key, as_dict=True), "EdDSA"
    else:
        raise ValueError("use a P-256, Ed25519 or RSA (2048 bits or more) public key")
    return json.dumps({"keys": [{**jwk, "alg": alg, "use": "sig", "kid": thumbprint(jwk)}]})


def generate_key() -> tuple[bytes, bytes]:
    """A new P-256 key pair: (private PEM, public PEM)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP256R1())
    return (
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ),
    )
