"""The admission sequence both transports run for a registry op.

authn → early rate charge (`charge_call`) and one of the org's in-flight slots
(`tenant_slot`; a call whose token names no org takes its slot once authorized)
→ audience → authz target → authz → the namespace `*` refusal (`wildcard_refusal`) →
traffic class → namespace rate tier → a bot's daily cost (`bot_cost`) → what an admitted
call leaves (`admitted`) → read scope → per-item scope → history policy → dispatch. HTTP
and MCP each verify the token and render refusals in their own protocol (a status +
detail, an `isError` tool result); the decisions in between are made here, once:

- `charge_call`: the org and credential buckets, and a bot's own rate and daily request
  buckets (`server.core.bot_quota`), drawn from the verified token before any gate reads
  or writes, so a caller over its rate costs nothing but the token check and the parse.
  A call refused before its handler gets its org token back
  (`server.core.ratelimit.CallerCharge`).

- `audience`: the audience a content read names (its `audience` field, HTTP's
  `X-Loom-Audience` header or the token's `aud_principal` claim), resolved into the
  request's reach (`server.auth.reach`), which the transport binds from here to the
  response: the gate then admits only what both the caller and the audience read, and
  the answer echoes it (`handled`). Refused before anything is read for the call. A call
  whose handler cuts its namespaces to what the audience reads
  (`Operation.audience_split`) is checked for the caller alone, and its handler checks
  each namespace.
- `authz_target`: the (org, namespace) a call is authorized against, which
  is also what its handler reads. An empty or "-" field is absent. The org is
  the request's, else the code plane's for code.*, else the verified token's own
  org. A namespace is never authorized without an org:
  that is a refusal (IDENTITY_INCOMPLETE), not a flat-role pass.
- `with_branch_name`: a code op's `namespace` spelled `<repository>@<branch>`, or a
  vector search op's (`namespace_resolve.BRANCH_NAMED_OPS`), becomes the namespace of
  that branch, before validation, so the gate below authorizes the namespace it names
  exactly as it does any other.
- `with_single_user_identity`: on a single-user server, a call with no token
  gets the install's org, and on the everyday memory and search ops
  (SINGLE_USER_FILLED_OPS) its namespace and the op's agent, where it left
  them out; the HTTP body every later phase reads.
- `with_resolved_org` / `with_target`: before validation a blank or "-"
  org is set to the org the call acts in, a blank or "-" namespace is left
  out (validation names a required one) and a padded org or namespace is
  stripped; after authorization an absent optional namespace is set to the
  authorized one, and read-only operations take its absent optional org too.
  The handler therefore reads and writes where the call was
  authorized. A refused default (a member's namespace, or the registry unread)
  sets none and is kept for the request, so the handler refuses too.
- `authorize`: the refusal of `@me` and of a mirror's name first, then the call's
  write deadline (`server.core.write_deadline`), the cell's complete person and
  acted-for check (`authz.check_acted_for`) and the tenancy check
  (`tenancy.ensure_held`), in that order in `tenancy.acted_for_and_held`, then a
  grants-only bot's refusal (`bot_flags_gate`), then
  first-contact provisioning, the role + namespace gate (`authorize_op`, raising
  PermissionError / IdentityIncompleteError; a scoped token in its own org gets a
  refused default's own refusal instead, and where the deployment sets no default, its
  code call that names no namespace is told which code namespaces it reads; over MCP, so
  is an unnamed code read of a client that names no checkout, where its caller cannot read
  the default (`_default_not_read`); a refusal of a caller that reads the namespace ends
  with the op's `refused_instead`).
- `wildcard_refusal`: right after `authorize`, VALIDATION_FAILED for a write-shaped op
  whose namespace is `*` (`Operation.refuses_wildcard_namespace`), so a caller the gate
  refuses gets its 403 first.
- `admitted`: after the namespace rate tier, the restricted-access audit row and the
  first-write registration, so a call the limiter refuses leaves neither.
- `handled`: the dispatch, then, for a content reply, the record of the namespaces it
  serves from as its run's reads (decided before the handler runs, and refusing a read by
  a bot that can write whose record was not stored), then the restricted-access audit row
  of the namespace the handler's own check admitted the caller on, where `admitted` wrote
  none for it: a call addressed by a row's id, and an op whose namespace only its handler
  checks.
- `idempotency_check`: the stored answer of a key, read once the call is admitted, on
  every op but a read-only one or one declared `replays=False`, and on every call but a
  dry run of an op declared `dry_run_replays=False`; a store that cannot answer refuses
  the call (503 BACKEND_UNAVAILABLE). A call that kept a publication proof stores no
  answer (`post_rows.post_handler_rows`), so its repeat finds none and runs. A stored
  answer is served to a caller who holds each role the answer records its handler was
  admitted at on a namespace. The answer of a call addressed by a row's id is served to
  a caller who also holds the op's role on the namespace it records, and leaves that
  namespace's restricted-access audit row. Any other caller's call runs as one sent with
  no key. A content answer replayed is recorded as the resend's run's reads first, as
  `handled` records one.
- `policy`: the history policy gate on the authorized identity (raises
  PolicyForbiddenError): the namespace the role gate checked, and none for an op that
  skips that check, with the agent, user and session the call's ledger row is filed
  under. It keeps the call for the handler that finds the namespace of the
  row it acts on, or admits the caller on the namespace the call names, which asks
  the gate for that namespace (`policy_gate.gate_row`).
- `read_scope`: the read scope (token ceiling and pin, narrowed by the
  request), resolved once and bound for the handler's store reads. Under a narrowed
  audience it reads the rows of no one user (`user_id` `-`), and refuses a call that
  names a user's rows or an op that cannot keep its answer inside that scope.
- `per_item`: the per-item scope (`server.core.per_item_scope`), resolved once from the
  op's census class, the call's `include_per_item`, the client's build and the automatic
  mark, and bound for the handler's reads; `handled` puts its `applied` entry in the
  answer.
- `scope_completes`: whether the request's read scope would pass `read_scope` on
  another op, which the transports hand the mentor so that a narrowed call is pointed
  only at an op it is served. It binds nothing.
- `traffic_class` and `rate_limit`: availability controls. Classification FAILS OPEN
  on its own errors: an unclassifiable call is `interactive`, counted and logged once
  per interval. A limiter that raises meets `ratelimit_on_error`
  (`server.core.limiter_errors`): by default the call is refused with 503
  BACKEND_UNAVAILABLE, reason `rate_limiter_unavailable`; each error is counted at the
  gate that meets it, and logged and listed in `ops.incidents` once per gate per window.
- `bot_cost`: after the namespace tier, the daily cost bound of the bot behind the call
  (`server.observability.budget.admit_bot`): 429 RATE_LIMITED at or past it, 503 when
  its spend cannot be read.
- `handler_refusal`: after the dispatch, a code handler's own refusal of a call that
  names no namespace is told the code namespaces its caller reads, as the gate's is, and
  a provider's refused key or unknown model answers PROVIDER_REFUSED.
  Over MCP the refusal of a client that says nothing of where it works also says how to
  bind it. A call that names no namespace draws no bucket, so the lookup draws
  code.repos' from a slot of the caller's own (`source.code_names_rate_limit`). Past it,
  or when the limiter fails, nothing is read and the refusal names none.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel

from server.auth import agents, bot_flags, org_host, reach, tenancy
from server.clients._http_errors import ConfigurationRefused, provider_refusal
from server.code.app.common import (
    NoCodeNamespaceError,
    gate_default_refused,
    name_a_namespace,
    namespaces_field,
    note_gate_default_refused,
    plane_namespace_for,
    plane_org_for,
)
from server.core import fail_open, label_scope, limiter_errors, per_item_scope, request_work
from server.core.errors import (
    AudienceRequiredError,
    AuthInsufficientError,
    BackendUnavailableError,
    IdentityIncompleteError,
    ProviderRefusedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.naming import (
    RESERVED_REFUSED,
    SENTINEL,
    WILDCARD_REFUSED,
    is_reserved_name,
    present,
)
from server.identity.app.namespace_membership import kept_from
from server.observability.metrics import record_auth_refusal

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.core.idempotency import CacheHit, Scope
    from server.core.ratelimit import CallerCharge, CheckResult
    from server.operations.base import Operation

log = logging.getLogger("server.transport.gates")

# The org-level ops an end user may call (server/auth/gateway.py):
# make and list collections, read their own standing, and read the static agent guide
# and documentation.
END_USER_ORG_OPS = frozenset(
    {
        "collection.create",
        "collection.list",
        "namespace.list_mine",
        "grants.pending_for_me",
        "mentor.guide",
        "help.search",
        "help.get",
    }
)

# The code a role / namespace refusal carries on both transports: the one the
# SDKs map (`AuthInsufficient`) and docs/reference/errors.md lists.
ROLE_REFUSAL_CODE: Final = "AUTH_INSUFFICIENT"


async def session_content(op: Operation, auth: AuthInfo | None, arguments: Any) -> None:
    """Run deployment session protection before any content-bearing side effect. `arguments`
    is the request's body as it was parsed, not validated yet: one that is no object is
    refused right after."""
    filled = isinstance(arguments, dict) and any(
        arguments.get(name) for name in op.session_content_fields
    )
    if op.session_content or filled:
        from server.knowledge.app.session_admission import require

        await require(auth)


def _token_org(auth: AuthInfo | None) -> str | None:
    """The verified token's org; for a `*` token, the org of the request's host, if any."""
    org = present(getattr(auth, "org", None)) if auth is not None else None
    return (org_host.current() or None) if org == "*" else org


@dataclass(frozen=True, slots=True)
class Target:
    """Where one call is authorized and what it names.

    `org` / `namespace`: the authorization target (`namespace` is None for
    an op that skips the namespace check or names none), which is the scope the
    call is admitted under and its ledger row is filed in until a handler's check
    names another. `named_namespace`: the namespace the request itself names — the
    rate limiter's namespace tier keys on it where the gate authorized it, so a
    call that names none never draws a plane's shared bucket. `register_namespace`:
    the namespace the call acts in, named or the plane's default, authorized or not
    (a first write registers `namespace`, never this one). `caller_only`: the gate
    checks the caller alone on the target, as the op's handler cuts the call's
    namespaces to what the request's audience reads (`Operation.audience_split`)."""

    org: str | None
    namespace: str | None
    named_namespace: str | None
    register_namespace: str | None
    caller_only: bool = False


def authz_target(
    op: Operation, *, org: Any, namespace: Any, auth: AuthInfo | None, payload: Any = None
) -> Target:
    """The authorization target of a call whose request carries `org` / `namespace`,
    checked for the caller alone where the op's handler splits the validated `payload` by
    the audience itself (`Operation.audience_split`). Raises IdentityIncompleteError when
    a call names a namespace with no resolvable org: an authenticated one, and one
    without a token on a server whose identity provider is not `single-user` (sign-in off
    under another provider, or MCP in open mode), where `caller_org` gives none and a
    `code.*` call takes only `LOOM_CODE_ORG` (`plane_org_for`). Refusing it keeps rows out
    of an empty org."""
    from server.settings import settings

    named_ns = present(namespace)
    resolved_org = resolve_org(op, org, auth)
    note_gate_default_refused(None)
    resolved_ns = named_ns or present(_plane_default(op, resolved_org))
    authz_ns = None if op.skip_namespace_authz else resolved_ns
    if authz_ns is not None and resolved_org is None:
        if auth is not None:
            raise IdentityIncompleteError(
                f"{op.name} names namespace {quoted_name(authz_ns)} but no org, and the token "
                "has no single org to take it from; put `org` in the request"
            )
        if settings.effective_identity_provider() != "single-user":
            raise IdentityIncompleteError(
                f"{op.name} names namespace {quoted_name(authz_ns)} but no org, and a call "
                "without a token takes one only on a single-user server; put `org` in the "
                "request"
            )
    return Target(
        org=resolved_org,
        namespace=authz_ns,
        named_namespace=named_ns,
        register_namespace=resolved_ns,
        caller_only=payload is not None
        and op.audience_split is not None
        and op.audience_split(payload),
    )


def _plane_default(op: Operation, org: str | None) -> str:
    """The plane's default namespace for a call naming none, or "" when it is refused
    (a member's namespace, or the registry unread). The refusal is kept for the
    request: an op that skips the namespace check never needs the default, and one
    that reads it refuses (`resolve_code_identity`, `authorize`)."""
    from server.code.domain.index.repos import RegistryUnread

    try:
        return plane_namespace_for(op.name, org)
    except (RegistryUnread, ValidationError) as e:
        note_gate_default_refused(e)
        return ""


def org_for_op(op_name: str, org: Any, auth: AuthInfo | None) -> str | None:
    """The org a call to the op named `op_name` acts in: the request's, else the code
    plane's for code.*, else the verified token's own single org."""
    return present(org) or present(plane_org_for(op_name)) or _token_org(auth)


def resolve_org(op: Operation, org: Any, auth: AuthInfo | None) -> str | None:
    """`org_for_op` of `op`."""
    return org_for_op(op.name, org, auth)


def with_resolved_org(
    op: Operation, args: dict[str, Any], auth: AuthInfo | None, *, fill_missing: bool = False
) -> dict[str, Any]:
    """The arguments to validate, with `org` and `namespace` as the gate reads
    them: an org sent as a blank or "-" string, or with `fill_missing` (HTTP) left
    out where the op requires one, is the org the call acts in, a namespace sent as
    one is left out, and a padded org or namespace is stripped. MCP fills a missing
    org from the caller's defaults before this (`mcp_identity.filled_org`). The
    handler, and a validator that reads the org (an inbox's webhook secret names
    it), then see the tenant the gate authorizes, never the literal "-" every token
    reaches or a padded name an erasure of the org would miss. The gate checks no
    namespace for a blank one, so an op that requires one answers VALIDATION_FAILED
    naming it; one where it is optional runs without it, except a `code.*` op,
    which takes the code namespace (`with_target`). A copy: validation, and its own
    refusal row, read it; every later refusal's ledger row reads the arguments as
    admitted (over HTTP, after the single-user fill and the `@me` mapping). A null
    or non-string value is left for validation, as is a missing org that nothing
    fills (a `*` token's) or that another key names (`arg_check.names_an_org`)."""
    update: dict[str, str] = {}
    if isinstance(args.get("org"), str) or (fill_missing and _fills_missing_org(op, args)):
        org = resolve_org(op, args.get("org"), auth)
        if org and org != args.get("org"):
            update["org"] = org
    blank_namespace = False
    if isinstance(args.get("namespace"), str):
        namespace = present(args["namespace"])
        blank_namespace = namespace is None
        if namespace and namespace != args["namespace"]:
            update["namespace"] = namespace
    if blank_namespace:
        return {**{k: v for k, v in args.items() if k != "namespace"}, **update}
    return {**args, **update} if update else args


def _fills_missing_org(op: Operation, args: dict[str, Any]) -> bool:
    """Whether a call that left out `org` takes the org it acts in, as a "-" one does: the
    op requires an org, and no other key names one (`arg_check.names_an_org`). An optional
    org keeps its default for `with_target`."""
    from server.transport.arg_check import names_an_org

    field = op.input_model.model_fields.get("org")
    if "org" in args or field is None or not field.is_required():
        return False
    return not names_an_org(op.input_model, args)


async def may_read(auth: AuthInfo, org: str, namespace: str) -> tuple[bool, bool]:
    """(allowed, unverified): whether the gate admits `auth` to read (org, namespace)
    — the claim, a grant (or an inheriting service account's creator's), the
    org-readable code rule and the restricted two-factor check, then, under a bound
    reach that narrows, the audience step (`authz._audience_step`), which refuses a
    namespace the audience does not read and notes it withheld; all decided by
    `check_authorized` alone — and, for a refusal, whether it was made
    because a read it needed failed (server.auth.fail_closed): still
    refused, but the server's failure. A refused subject (`ActedForRefused`) is
    raised: it is no answer about the namespace."""
    from server.auth.authz import ActedForRefused, check_authorized
    from server.operations.base import Role

    try:
        await check_authorized(auth, Role.VIEWER, org=org, namespace=namespace)
    except ActedForRefused:
        raise  # the subject's refusal, not the namespace's: answered as the op gate's
    except PermissionError as e:
        return False, bool(getattr(e, "unverified", False))
    except IdentityIncompleteError:
        return False, False
    return True, False


async def with_branch_name(
    op: Operation, args: dict[str, Any], auth: AuthInfo | None
) -> dict[str, Any]:
    """The arguments with the `namespace` of an op that may name a branch
    (`namespace_resolve.names_branch`) spelled `<repository or namespace>@<branch>`
    replaced by the namespace that indexes that branch
    (`namespace_resolve.resolve_branch`), so HTTP and MCP resolve it alike before
    the gate authorizes the namespace it names, as it authorizes any other. A name
    that is not that form, or names no repository, is left for the gate to refuse; a
    restricted or closed repository the caller is kept from (`namespace_membership.kept_from`)
    counts as none.
    Raises UnknownBranchError for a branch the caller cannot read, and the gate's
    PermissionError, marked `unverified`, when a read check could not run. A copy."""
    from server.transport import namespace_resolve as nr

    name = args.get("namespace")
    if not (isinstance(name, str) and "@" in name and nr.names_branch(op.name)):
        return args
    org = resolve_org(op, args.get("org"), auth)
    if org is None:
        return args

    async def readable(ns: str) -> tuple[bool, bool]:
        return (True, False) if auth is None else await may_read(auth, org, ns)

    async def hidden(ns: str) -> tuple[bool, bool]:
        return (False, False) if auth is None else await kept_from(auth, org, ns)

    resolved = await nr.resolve_branch(org, name.strip(), readable, hidden)
    return {**args, "namespace": resolved} if resolved else args


# Ops whose namespace a no-token single-user call may leave out, mapped to the agent
# filled when it names none ("": none, so the op's own default applies). Each value is
# checked against the op: "http" where it is the writer, or a key delete that falls
# back to any agent; "*" where MCP also reads across agents.
SINGLE_USER_FILLED_OPS: Final[dict[str, str]] = {
    "memory.set": "http",
    "memory.append_batch": "http",
    "memory.bulk_set": "http",
    "memory.get": "",
    "memory.delete": "http",
    "memory.list": "*",
    "memory.history": "*",
    "memory.search": "",
    "memory.search_trace": "",
    "memory.ask": "",
    "memory.update": "",
    "search.query": "",
    "knowledge.search": "",
}


async def with_single_user_identity(
    op: Operation, args: dict[str, Any], auth: AuthInfo | None
) -> dict[str, Any]:
    """The body every later phase of an HTTP call reads, with the install's identity
    where the call left it out: only for a call with no token on a single-user server.
    The org (`caller_org`) on every op but code ones; the namespace
    (`default_namespace`, as MCP asks it) and the agent on a SINGLE_USER_FILLED_OPS
    op. A field is filled when missing, null, or a string the gates read as absent
    (`_absent`: an agent of "-" is kept)."""
    from server.auth.context import caller_org
    from server.identity.app.caller_home import default_namespace
    from server.settings import settings
    from server.transport.arg_check import did_you_mean, names_an_org, unknown_args

    if auth is not None or settings.effective_identity_provider() != "single-user":
        return args
    # Code ops keep the code plane's identity even when no code org is configured: their
    # org and namespace name the index, never the install's memory. A tracker op takes the
    # install's org (a tracker namespace belongs to one org) and never its namespace.
    if op.name.startswith("code."):
        return args
    org = caller_org(None) or ""
    fill = {"org": org}
    if op.name in SINGLE_USER_FILLED_OPS:
        fill["namespace"] = await default_namespace(None, org)
        names_scope = present(args.get("user_id")) or present(args.get("session_id"))
        # A history's "*" also reads every user and session (a list keeps its user
        # and session filters): a history that names one names its agent.
        if op.name != "memory.history" or not names_scope:
            fill["agent"] = SINGLE_USER_FILLED_OPS[op.name]
    fields = op.input_model.model_fields
    # A key that misspells a field this would fill (`namepsace`), or names an org under
    # another key (`organization`), means the call named one: it is not filled, so
    # validation names it instead of the call running in the install's identity.
    meant = set(did_you_mean(op.input_model, unknown_args(op.input_model, args)).values())
    if names_an_org(op.input_model, args):
        meant.add("org")
    update = {
        name: value
        for name, value in fill.items()
        if value and name in fields and name not in meant and _absent(name, args.get(name))
    }
    # A blank value the call sent on a field a near-miss key kept from the fill is a
    # missing one, named by validation, never the empty org or agent
    # (`with_resolved_org` leaves out every blank namespace).
    drop = {name for name in fill if name in meant}
    drop = {name for name in drop if isinstance(args.get(name), str) and _absent(name, args[name])}
    if not update and not drop:
        return args
    return {**{k: v for k, v in args.items() if k not in drop}, **update}


def _absent(name: str, value: Any) -> bool:
    """Missing, null, or a string the gates read as no identity. An agent of "-"
    names no agent, which the agents views leave out, so it is kept."""
    if name == "agent" and value == "-":
        return False
    return value is None or (isinstance(value, str) and present(value) is None)


def with_target(op: Operation, input_obj: Any, target: Target) -> Any:
    """Fill an absent optional namespace and a read's org from its target.

    Required fields stay subject to validation. The namespace never becomes a
    code fan-out list. Writes keep their org for stable replay hashes across
    builds, and an explicit identity is never replaced.
    """
    fields = type(input_obj).model_fields
    update: dict[str, str] = {}
    org_field = fields.get("org")
    if (
        op.read_only
        and target.org
        and org_field is not None
        and not org_field.is_required()
        and present(input_obj.org) is None
    ):
        update["org"] = target.org
    ns_field = fields.get("namespace")
    if (
        target.register_namespace
        and ns_field is not None
        and not ns_field.is_required()
        and present(input_obj.namespace) is None
    ):
        update["namespace"] = target.register_namespace
    return input_obj.model_copy(update=update) if update else input_obj


def wildcard_refusal(op: Operation, target: Target) -> ValidationError | None:
    """VALIDATION_FAILED for a write-shaped op whose namespace is `*`
    (`Operation.refuses_wildcard_namespace`), None for any other call. A string check: it
    reads nothing."""
    if target.register_namespace == "*" and op.refuses_wildcard_namespace:
        return ValidationError(WILDCARD_REFUSED)
    return None


async def audience(
    op: Operation, auth: AuthInfo | None, payload: Any, header: str | None, *, transport: str
) -> tuple[reach.Reach, str | None]:
    """The call's reach (`reach.resolve`): the audience its `audience` field, `header`
    (HTTP's `X-Loom-Audience`; MCP reads the field alone) or its token's claim names,
    for an op that answers content; the caller alone for any other op, which names the
    field in `ignored_args`. Beside it, what a content reply's coverage says of the
    consent behind the read (`consent.delegation_state`); the transport binds both
    (`reach.bound`). A refusal is raised for the transport to answer and ledger, a
    token's `audience_bound` and a bot's missing audience (`AudienceRequiredError`)
    counted in `loom.auth.refusals` too, and a bot row that cannot be read answers 503
    before anything is read. A token that may not act in the call's org, and a
    grants-only bot calling an op the gate refuses it whatever the call names
    (`bot_flags.refuses_op`), read for themselves: `authorize` refuses them next, and no
    group or person is looked up for them, so the answer never tells whether one exists,
    or has a member. A token pinned to one user's rows, which `read_scope` refuses under
    an audience that narrows the read, is refused `audience_user_rows` before its
    audience is looked up, for the same reason, unless the audience is
    `user:<the person it reads as>`, spelled as the request names that person
    (`reach.resolve`); as `read_scope`'s, that refusal is not counted in
    `loom.auth.refusals`."""
    from server.auth import consent
    from server.auth.authz import may_act_in_org
    from server.identity.domain.read_scope import pinned_user
    from server.operations.content import returns_content

    org = resolve_org(op, getattr(payload, "org", None), auth) or ""
    refused_anyway = auth is not None and (
        not may_act_in_org(auth, org) or bot_flags.refuses_op(auth, op)
    )
    try:
        r = await reach.resolve(
            auth,
            org,
            field=getattr(payload, "audience", None),
            header=header,
            content=returns_content(op) and not refused_anyway,
            pinned=bool(pinned_user(auth)),
        )
    except (AuthInsufficientError, AudienceRequiredError) as e:
        if e.extra.get("reason") != "audience_user_rows":
            record_auth_refusal(e, transport=transport, surface="op")
        raise
    return r, await consent.delegation_state(auth, r)


async def authorize(
    op: Operation, auth: AuthInfo | None, target: Target, *, transport: str
) -> None:
    """The role + namespace gate for an authenticated call, fail closed, then
    what an admitted call leaves (restricted-access audit, first-write
    registration). No-op without a principal (auth off), but for `@me`, a mirror's name
    and on a cell the tenancy check. First, for a keyed call, whether the call's org may
    hold a labelled row (`note_key_org`), unless `key_sent` read that org: a token that
    names no org, and one that acts in another org than its own, have it read here."""
    from server.auth.sharing import PERSONAL_ALIAS

    await note_key_org(target.org)

    # HTTP maps `@me` to the end user's personal collection before this gate;
    # anywhere else it names nothing, and is never a namespace of its own.
    if target.named_namespace == PERSONAL_ALIAS:
        raise PermissionError(f"{PERSONAL_ALIAS!r} names an end user's personal collection")
    # Before the auth-off return: no call names a mirror, a code store or a derived shadow,
    # whatever the deployment's auth.
    # The namespace the request names, or the plane default it would register
    # (`authz_target`); other namespace fields are refused where they are read.
    if target.register_namespace and is_reserved_name(target.register_namespace):
        raise PermissionError(RESERVED_REFUSED)
    # A cell serves only the orgs it holds: checked before anything below provisions
    # or writes for the call (docs/architecture/cells.md).
    await tenancy.acted_for_and_held(target.org, auth)
    if auth is None:
        _note_admitted(target)
        return
    bot_flags_gate(op, auth, target, transport=transport)
    from server.auth.answer_tokens import is_answer_token
    from server.auth.authz import gate_flags
    from server.auth.gateway import is_end_user
    from server.auth.personal_namespace import ensure_personal_namespace_cached
    from server.code.app.member_writes import authorize_op
    from server.core import org_registry

    # First contact for a federated subject that never ran self-signup.
    # Idempotent and process-cached; after impersonation, so a trusted caller
    # provisions for the effective user. An end user gets a personal
    # collection instead, the first time a request addresses `@me`.
    if is_end_user(auth):
        # Of the ops no namespace gates, an end user may call only those in
        # END_USER_ORG_OPS: no directory self-service (register, join, browse).
        org_level = op.skip_namespace_authz or op.deployment_scoped
        if org_level and op.name not in END_USER_ORG_OPS:
            raise PermissionError(f"{op.name} is not open to an end user")
    else:
        # A subject a trusted caller may not act for (revoked, deprovisioned, or an `sa:`
        # subject naming no active bot) is refused before anything is provisioned for it
        # (`check_acted_for` admits every other call).
        # The personal namespace is the token's own org's: on a cell, written only
        # where that org is held and its registry row admits it (a platform admin of
        # another org acting here is not). The call itself is judged by its target.
        # An assistant answer only reads, and with auth off its token is minted in
        # whatever org the ask names, so it provisions nothing.
        if not is_answer_token(auth) and (
            auth.org == target.org
            or (await tenancy.is_held(auth.org) and (await org_registry.lookup(auth.org)).admits)
        ):
            await ensure_personal_namespace_cached(
                org=auth.org, subject=auth.subject, is_service_account=auth.is_service_account
            )
    # A handler that splits the call's namespaces by the audience checks each one itself.
    cut = reach.caller_only(reach.current()) if target.caller_only else nullcontext()
    try:
        with cut:
            await authorize_op(
                auth, op, org=target.org, namespace=target.namespace, **gate_flags(op)
            )
    except IdentityIncompleteError as e:
        # The gate had no namespace to check because the default was refused: answer
        # with that refusal (in the token's own org), not the incomplete-identity one.
        refused = gate_default_refused()
        if refused is None or op.skip_namespace_authz:
            # A code call that names no namespace where the deployment sets no default:
            # the refusal names the code namespaces the token reads.
            if target.org and op.name.startswith("code.") and not op.skip_namespace_authz:
                readable, remedy = await _namespaces_to_name(auth, target.org, transport)
                raise IdentityIncompleteError(
                    f"{e.message}; {remedy}", **namespaces_field(readable)
                ) from None
            raise
        if auth.org not in ("*", target.org):
            raise PermissionError(
                f"token of org {quoted_name(auth.org)} cannot act in org {quoted_name(target.org)}"
            ) from None
        raise refused from None
    except PermissionError as e:
        if (unnamed := await _default_not_read(op, e, auth, target, transport)) is not None:
            raise unnamed from None
        await _end_with_instead(op, e, auth, target)
        raise
    _note_admitted(target)


def bot_flags_gate(op: Operation, auth: AuthInfo, target: Target, *, transport: str) -> None:
    """A grants-only bot's answer, before anything is read or provisioned for the call
    (`bot_flags.refusal`): the grant ops pass to their own checks, the person erasure's
    ops are refused 403 `grants_only` by name, a content read as a missing namespace, and
    every other op 403 `grants_only`. Raised before `authorize_op`, so no next step is
    added."""
    refused = bot_flags.refusal(auth, op, target.org or auth.org, target.namespace)
    if refused is None:
        return
    record_auth_refusal(refused, transport=transport, surface="op")
    raise refused


async def _end_with_instead(
    op: Operation, refusal: PermissionError, auth: AuthInfo, target: Target
) -> None:
    """End the role gate's `refusal` of `op` with who makes the call and where
    (`Operation.refused_instead`) when the caller reads the namespace. A caller the gate
    keeps out of the namespace gets the refusal as it was, which tells it nothing about
    the namespace. Changed in place, so the refusal keeps its class and `unverified`."""
    from server.auth.authz import reads_for_wording

    if not (op.refused_instead and target.org and target.namespace):
        return
    if not await reads_for_wording(auth, target.org, target.namespace):
        return
    said = str(refusal)
    refusal.args = (f"{said}{'' if said.endswith('.') else '.'} {op.refused_instead}",)


async def _default_not_read(
    op: Operation, refusal: PermissionError, auth: AuthInfo, target: Target, transport: str
) -> IdentityIncompleteError | None:
    """What answers a code read over MCP in place of the gate's `refusal` of the
    deployment's default, where the call names no `namespace` and its client no repository:
    the namespaces the caller reads. None for any other call, for one whose check could not
    run or whose audience decides, and for a caller that reads none, whom the refusal tells
    how to get in."""
    from server.code.app.source import unbound_connection

    if (
        transport != "mcp"
        or not (op.name.startswith("code.") and op.read_only)
        or not (target.org and target.namespace)
        or target.named_namespace
        or getattr(refusal, "unverified", False)
        or reach.narrowed()
        or not unbound_connection()
    ):
        return None
    readable, remedy = await _namespaces_to_name(auth, target.org, transport)
    if not readable:
        return None
    return IdentityIncompleteError(
        f"the call names no `namespace` and you cannot read this deployment's default; {remedy}",
        **namespaces_field(readable),
    )


async def _readable_code_namespaces(auth: AuthInfo | None, org: str) -> list[str] | None:
    """The code namespaces of `org` the caller reads, for a refusal that tells it which to
    name: the entries `code.repos` lists to it as readable, so never one it is refused.
    None where they were not read, and the refusal then points to `code.repos` alone: the
    caller's budget for the lookup is spent (`code_names_rate_limit`), which is drawn
    before anything is read, or the listing cannot be read."""
    from server.code.app.repos import readable_namespaces
    from server.code.app.source import code_names_rate_limit

    if not code_names_rate_limit(auth, org):
        return None
    try:
        return await readable_namespaces(auth, org)
    except Exception as e:  # noqa: BLE001 — the refusal is answered with or without the names
        log.warning("code namespaces of %s unread for a refusal: %s", log_value(org), log_value(e))
        return None


async def _namespaces_to_name(
    auth: AuthInfo | None, org: str, transport: str
) -> tuple[list[str] | None, str]:
    """What the refusal of a code call in `org` that names no namespace ends with: the
    code namespaces the caller reads there, which its body lists as `namespaces` where they
    were read, and the words that say to name one (`name_a_namespace`). An MCP client that
    says nothing of where it works (`unbound_connection`) is told one for each repository,
    at most three (`readable_code`), and how to bind it to one."""
    from server.code.app.source import readable_code, unbound_connection
    from server.transport.code_answers import bind_remedy

    if transport == "mcp" and unbound_connection():
        known = await readable_code(auth, org)
        if known is None:
            return None, name_a_namespace()
        return known.namespaces, bind_remedy(org, [r.namespace for r in known.repositories])
    readable = await _readable_code_namespaces(auth, org)
    return readable, name_a_namespace(readable)


async def handler_refusal[E: BaseException](
    op: Operation, error: E, auth: AuthInfo | None, *, transport: str
) -> E | NoCodeNamespaceError | ProviderRefusedError:
    """A handler's `error` as its caller is answered: itself, but for a provider's refused
    key or unknown model (`ConfigurationRefused`), which answers PROVIDER_REFUSED, and a
    code op's refusal of a call that names no namespace (`NoCodeNamespaceError`), which
    names the code namespaces the caller reads, as `authorize` answers a scoped token's.
    The handler does not know them, and they are read only once it has refused, within
    the caller's budget for the lookup."""
    if isinstance(error, ConfigurationRefused):
        return provider_refusal(error)
    if not (op.name.startswith("code.") and isinstance(error, NoCodeNamespaceError)):
        return error
    readable, remedy = await _namespaces_to_name(auth, error.org, transport)
    return NoCodeNamespaceError(error.org, readable, remedy=remedy)


def _note_admitted(target: Target) -> None:
    """Keep the scope the gate authorized the call in: a namespace only where the gate
    checked the caller's role on it. For an op that skips that check, a reader of the
    admitted scope (the ledger row, the mentor) names a namespace only once a handler's
    check has noted one (`request_work.note_row_namespace`)."""
    from server.core import request_work

    bag = request_work.current()
    if bag is not None:
        bag.admitted = (target.org or "-", target.namespace or "-")


async def admitted(op: Operation, auth: AuthInfo | None, target: Target, *, transport: str) -> None:
    """What an admitted call leaves, once `authorize` and the namespace rate tier pass: one
    `namespace.restricted_access` audit row when the target is restricted, then the
    first-write registration of the namespace `authorize` checked (best-effort, so an
    unauthorized or rate-limited write registers nothing; an op that skips the namespace
    check registers nothing here, its handler authorizes what it names). The registration
    raises NewNameRefused for a new name of another alphabet than the rule's
    (`namespace_autoregister.refuse_new_name`), which each transport answers. A call
    without a token leaves only the registration, and only on a single-user server. Both
    are waits the op's budget does not price (`request_work.gate_wait`)."""
    from server.identity.app.namespace_autoregister import maybe_autoregister
    from server.identity.app.restricted_access import note_restricted_access

    with request_work.gate_wait():
        if auth is not None:
            await note_restricted_access(
                auth, op=op.name, org=target.org, namespace=target.namespace, transport=transport
            )
        await maybe_autoregister(op, org=target.org, namespace=target.namespace, auth=auth)


async def handled(
    op: Operation, auth: AuthInfo | None, target: Target | None, input_obj: Any, *, transport: str
) -> Any:
    """The handler's answer, with the per-item scope's `applied` entry when a read of the
    request counted and the answer has `applied` (`per_item_scope.applied_entry`), and the
    audience a content read was served for. Once the handler has answered or failed, the
    call leaves what its handler's own admission leaves (`_row_admitted`). A call a
    history rule refuses in its handler, after the handler's check
    (`policy_gate.gate_row`), leaves it too, as a call `policy` refuses has left what
    `admitted` wrote.

    A content reply leaves only once the namespaces it serves from are recorded as its
    run's reads (`run_reads.record_reply`). Whether and where it records is decided before
    the handler runs (`run_reads.recording`), so a refusal that does not depend on the
    answer changes nothing. After the handler, a read by a bot that can write whose record
    was not stored is refused, and its answer is dropped with its read receipts and the
    writes it leaves, which wait for the record (`read_receipts.holding`); a call that
    writes (`content_writes.WRITES`) is never refused then. A reply of a request whose
    label scopes let in a derived shadow names each such shadow as its target
    (`label_scope.present_answer`), after the record took the stored names."""
    from server.memory.app import read_receipts, run_reads

    namespace = target.namespace if target is not None else None
    recording = await run_reads.recording(
        op, auth, _record_org(target, input_obj, auth), input_obj, namespace
    )
    held = read_receipts.holding() if recording is not None else nullcontext(_release_nothing)
    with held as release:
        try:
            # A check that admits the caller on a namespace is kept only while the handler
            # runs: the stored answer of the call records what its handler asked.
            with request_work.handler_checks_noted(), request_work.collect_served() as served:
                result = await op.handler(input_obj)
        except Exception:  # raised again: the row is written for a call that failed too
            await _row_admitted(op, auth, target, transport=transport)
            raise
        try:
            if recording is not None:
                await run_reads.record_reply(recording, op, namespace, served, result)
            await release()
        finally:
            await _row_admitted(op, auth, target, transport=transport)
    if served.admitted:
        result = label_scope.present_answer(result, served.admitted)
    return echoed(op, _with_per_item_entry(result))


async def _release_nothing() -> None:
    """The release of a call whose receipts are not held."""


def _record_org(target: Target | None, input_obj: Any, auth: AuthInfo | None) -> str:
    """The org a content call's run record is filed under: the target's, else the one the
    input names, else the token's."""
    return (target.org if target is not None else "") or str(
        getattr(input_obj, "org", "") or getattr(auth, "org", "") or ""
    )


async def _replay_recorded(
    op: Operation, auth: AuthInfo | None, target: Target, input_obj: Any, hit: CacheHit
) -> None:
    """Record what the stored answer `hit` serves as the resend's run's reads before it is
    replayed (`run_reads.record_replay`), and refuse it as `handled` refuses a handler's
    answer: the resend's run header and token need not be the first call's."""
    from server.memory.app import run_reads

    namespace = target.namespace
    recording = await run_reads.recording(
        op, auth, _record_org(target, input_obj, auth), input_obj, namespace
    )
    if recording is not None:
        checked = [*hit.handler_checks, hit.row_namespace]
        await run_reads.record_replay(
            recording, op, namespace, hit.body, checked, hit.served_namespaces, hit.served_items
        )


def _with_per_item_entry(result: Any) -> Any:
    """`result` with the per-item scope's `applied` entry after its own, in a copy; as it
    is when no read of the request counted or the answer has no `applied`. A dict is the
    JSON-mode dump of an answer that has `applied`, which an MCP reply measured as sent
    leaves out when it is empty (`mcp_outcome.reply_adds`)."""
    entry = per_item_scope.applied_entry()
    if entry is None:
        return result
    if isinstance(result, dict):
        held = result.get("applied", [])
        if not isinstance(held, list):
            return result
        return {**result, "applied": [*held, entry.model_dump(mode="json")]}
    held = getattr(result, "applied", None)
    if not isinstance(result, BaseModel) or not isinstance(held, list):
        return result
    return result.model_copy(update={"applied": [*held, entry]})


def echoed(op: Operation, result: Any) -> Any:
    """`result` with `audience` set to the spelling the request sent (`Audience.echo`) for
    a content op, so a client tells an answer kept to its audience from one of a build
    that read none, and its coverage's `delegation` set to what the audience phase found
    (`reach.coverage_delegation`); as it is when no audience was sent. A copy: a handler's
    answer may be shared."""
    from server.core.read_envelope import Coverage
    from server.operations.content import returns_content

    bound = reach.current()
    echo = bound.audience.echo() if bound is not None else None
    if echo is None or not returns_content(op):
        return result
    update: dict[str, Any] = {"audience": echo}
    coverage = (
        result.get("coverage") if isinstance(result, dict) else getattr(result, "coverage", None)
    )
    if delegation := reach.coverage_delegation():
        if isinstance(coverage, Coverage):
            update["coverage"] = coverage.model_copy(update={"delegation": delegation})
        elif isinstance(coverage, dict):
            update["coverage"] = {**coverage, "delegation": delegation}
    if isinstance(result, BaseModel):
        fields = type(result).model_fields
        update = {k: v for k, v in update.items() if k in fields}
        return result.model_copy(update=update) if update else result
    return {**result, **update} if isinstance(result, dict) else result


async def _row_admitted(
    op: Operation, auth: AuthInfo | None, target: Target | None, *, transport: str
) -> None:
    """One `namespace.restricted_access` audit row for the namespace a handler's check
    admitted the caller on as the one that holds the row the call acts on
    (`request_work.row_namespace`), when it is restricted and `admitted` wrote no row for
    it. A call answered as for an id no namespace holds kept no namespace and leaves
    none. Nothing with auth off. A wait the op's budget does not price."""
    held = request_work.row_namespace()
    if auth is None or held is None:
        return
    if target is not None and held == (target.org, target.namespace):
        return  # the pair the gate checked: `admitted` wrote its row
    from server.identity.app.restricted_access import note_restricted_access

    with request_work.gate_wait():
        await note_restricted_access(
            auth, op=op.name, org=held[0], namespace=held[1], transport=transport
        )


async def _stored_answer_admitted(
    op: Operation, auth: AuthInfo | None, target: Target, hit: CacheHit, *, transport: str
) -> bool:
    """Whether the stored answer `hit` is served to this caller. First on the checks
    the answer records (`_handler_checks_held`): the caller holds each role the first
    call's handler was admitted at on a namespace. Then, the answer of an op that is not
    addressed by a row's id (`row_scoped` false) records no row namespace and is served
    as the role gate admitted the call: where the op names a namespace the gate checks,
    that check ran before the read. An op addressed by a row's id (`row_scoped`): on the
    namespace the answer records, the one its handler's check admitted the first caller
    on as holding the row. "-" (that check admitted the caller on no namespace) is
    served; an answer that records none is not; a name is served once the caller holds
    the op's role on it in the org the call is admitted in, which is the handler's own
    check (`authz.row_in_scope`), and then leaves what a handler's admission leaves
    (`_row_admitted`) and files the call's ledger row there. The row is not looked up
    again: where it is now, or that it is gone, changes nothing. The check is a wait the
    op's budget does not price."""
    if not await _handler_checks_held(target, hit):
        return False
    if not op.row_scoped or hit.row_namespace == SENTINEL:
        return True
    if not hit.row_namespace or target.org is None:
        return False
    from server.auth import authz

    with request_work.gate_wait():
        held = await authz.row_in_scope(
            target.org, hit.row_namespace, op.required_role, files_row=True
        )
    if held:
        await _row_admitted(op, auth, target, transport=transport)
    return held


async def _handler_checks_held(target: Target, hit: CacheHit) -> bool:
    """Whether the caller holds each role the stored answer `hit` records on its
    namespace (`CacheHit.handler_checks`), in the org the call is admitted in: the checks
    that admitted the first call's handler, asked again as a handler asks them
    (`authz.row_in_scope`), up to the first one that refuses. An answer that records none
    is held by every caller. One that records a role name this build does not know, or a
    call admitted in no org, is not. A refusal that could not be verified marks the
    request the server's. The checks file no ledger row and leave no restricted-access
    row; they are a wait the op's budget does not price."""
    if not hit.handler_checks:
        return True
    if target.org is None:
        return False
    from server.auth import authz
    from server.operations.base import Role

    with request_work.gate_wait():
        for namespace, name in hit.handler_checks.items():
            role = Role.__members__.get(name)
            if role is None or not await authz.row_in_scope(target.org, namespace, role):
                return False
    return True


async def policy(
    op: Operation, target: Target, input_obj: Any, raw_args: dict[str, Any], *, request_id: str
) -> None:
    """The history policy gate, after authorization and before the handler, on the identity
    the role gate authorized: the org, the namespace the role gate checked the caller's
    role on, and the agent, user and session the call's ledger row is filed under
    (`ledger_identity`), which a rule's leaves over the event trace read and its decision
    row carries. A `breadth_within` leaf counts under the labels the call's exposure rows
    carry: the validated input's agent, which is noted for the filer of those rows
    (`request_work.note_exposed_agent`), the user the token is pinned to, else the
    validated input's, and the validated input's session; the user and the session
    without the white space around them (`-` when nothing is left). It reads the marked
    calls recorded under those and under the ledger row's. Raises PolicyForbiddenError
    when an enforcing rule denies; a no-op with no rule. Its reads are a wait the op's
    budget does not price (`request_work.gate_wait`).

    For an op that skips the role gate's namespace check that is no namespace, and no rule
    is read here: a namespace the call names, or the plane's default, judges the call only
    once the handler's own check has admitted the caller on it (`policy_gate.gate_row`).

    The call is kept with the pair asked here and those labels: a handler that finds the
    namespace of the row the call acts on asks the gate for that namespace with them
    (`policy_gate.gate_row`), and binds a `breadth_within` leaf to the ledger row's agent
    and user and the session the call sent (`sent_identity`): no exposure row carries a
    session its client only declared. With `LOOM_POLICY_MODE=off` the agent is noted and nothing
    else is computed, kept or asked."""
    from server.identity.app import policy_gate

    # In every policy mode: the agent of a row does not follow the mode.
    agent = str(getattr(input_obj, "agent", None) or "-")
    request_work.note_exposed_agent(agent)
    if not policy_gate.keeps_calls():
        return
    from server.auth.context import current_auth
    from server.identity.domain.read_scope import pinned_user
    from server.transport._common import sent_identity, with_declared_session

    user, session = (str(getattr(input_obj, k, None) or "-") for k in ("user_id", "session_id"))
    asked = (target.org or "-", target.namespace or "-")
    sent = sent_identity(op.name, raw_args)
    filed = with_declared_session(sent)
    labels = {k: filed[k] for k in ("agent", "user_id", "session_id")}
    identity: dict[str, Any] = {
        "org": asked[0],
        "namespace": asked[1],
        **labels,
        "exposed_as": (agent, pinned_user(current_auth()) or user, session),
    }
    policy_gate.keep_call(
        op,
        labels,
        raw_args,
        request_id=request_id,
        asked=asked,
        exposed_as=(sent["agent"], sent["user_id"], sent["session_id"]),
    )
    with request_work.gate_wait():
        await policy_gate.gate(op, identity, raw_args, request_id=request_id)


def read_scope(op: Operation, auth: AuthInfo | None, input_obj: Any) -> Any:
    """Resolve the call's read scope and bind it for the request
    (`server.identity.domain.read_scope`; the rules are in
    docs/concepts/identities-and-namespaces.md). Returns the input the handler runs with:
    under a narrowed scope it names the bound user (and session).

    Not obvious: a body user the token is not pinned to, or `*` under a narrowed scope, is
    refused for every op, writes included. A scope that does not resolve is refused here for
    a read op (`SCOPED_OPS`) and for an op that would otherwise write or count as user '-'
    (`_would_act_as_nobody`); any other op is admitted and its first memory read raises or
    is not made. An op that cannot keep its answer inside a narrowed scope is refused with
    AuthInsufficientError."""
    from server.core.errors import AuthInsufficientError
    from server.identity.domain.read_scope import (
        SCOPED_OPS,
        bind_request_read_filters,
        honours_read_scope,
        resolve_read_filters,
        with_read_identity,
    )

    try:
        result: Any = resolve_read_filters(
            requested=getattr(input_obj, "read_scope", None),
            user_id=getattr(input_obj, "user_id", None),
            session_id=getattr(input_obj, "session_id", None),
            auth=auth,
        )
        narrowed = result.narrowed
    except (AuthInsufficientError, IdentityIncompleteError) as e:
        result, narrowed = e, True
    if reach.narrowed():
        result = _audience_read_scope(op, auth, input_obj, result)
    bind_request_read_filters(auth, result)
    if narrowed and not honours_read_scope(op.name):
        raise AuthInsufficientError(
            f"{op.name} cannot keep its answer inside this token's read scope "
            "(read_scope / read_user_id); call it with a namespace-scoped token"
        )
    # A body naming another user than the token's pin (or `*`) is refused for
    # every op, writes included: a pinned token never writes as someone else.
    if isinstance(result, AuthInsufficientError):
        raise result
    if isinstance(result, Exception):
        if op.name in SCOPED_OPS or _would_act_as_nobody(op):
            raise _read_scope_error(op, result)
        # Bound above: a memory read inside this op raises the same refusal or is not made.
        return input_obj
    return with_read_identity(input_obj, result)


# Ops that keep their answer to an audience themselves: the assistant, whose answer token
# carries the audience to every read it makes (`server.assistant.app.runtime.answer_token`).
_KEEPS_AUDIENCE_ITSELF: Final = frozenset({"assistant.ask"})


def _audience_read_scope(op: Operation, auth: AuthInfo | None, input_obj: Any, result: Any) -> Any:
    """The read scope under a narrowed audience: the rows of no one user (`user_id` `-`),
    which every reader of the namespace reads. A call that names a user's rows (a
    `user_id`, a token pinned to a user, `own_session`) is refused, a scope the token's
    own claims do not resolve stays refused, and so is an op that cannot keep its answer
    inside that scope: fail closed. An op that admits each namespace it reads for the
    audience itself (`AUDIENCE_SCOPED_OPS`) is served though a pinned token is not."""
    from server.identity.domain.read_scope import ReadFilters, keeps_audience, pinned_user

    user_id = getattr(input_obj, "user_id", None)
    if (
        user_id not in (None, "", SENTINEL)
        or pinned_user(auth)
        or (isinstance(result, ReadFilters) and result.scope == "own_session")
    ):
        raise AuthInsufficientError(
            "an audience-scoped read serves shared rows only: send it without user_id, or "
            "with the audience set to the reading person",
            reason="audience_user_rows",
        )
    if isinstance(result, Exception):
        raise result
    if not keeps_audience(op.name) and op.name not in _KEEPS_AUDIENCE_ITSELF:
        raise AuthInsufficientError(
            f"{op.name} cannot keep its answer to an audience; call it without one",
            reason="audience_unsupported",
        )
    return ReadFilters(scope="own_user", user_id=SENTINEL, session_id=None)


def _read_scope_error(op: Operation, e: Exception) -> Exception:
    """Explain an incomplete scope for an op whose input has neither user_id nor
    session_id, so the request body cannot complete it."""
    fields = op.input_model.model_fields
    if not isinstance(e, IdentityIncompleteError) or "user_id" in fields or "session_id" in fields:
        return e
    return IdentityIncompleteError(
        f"{op.name} takes no user_id or session_id, so it cannot complete this token's read "
        "scope; call it with a namespace-scoped token or one pinned to a user "
        "(read_scope own_user with read_user_id)"
    )


def _would_act_as_nobody(op: Operation) -> bool:
    """An op that, admitted under a scope that did not resolve, would write or count
    as user '-': a write whose body carries a user or session, and cost.summary (its
    counts are filtered by the body's user). Code-index ops carry a user field but
    reach no user's rows: their memory reads raise the bound refusal on their own or are
    not made."""
    if op.name.startswith("code."):
        return False
    fields = getattr(op.input_model, "model_fields", {})
    carries_identity = "user_id" in fields or "session_id" in fields
    return carries_identity and (not op.read_only or op.name == "cost.summary")


def per_item(
    op: Operation,
    auth: AuthInfo | None,
    input_obj: Any,
    *,
    transport: Literal["http", "mcp"],
    sdk: str | None = None,
    read: str | None = None,
) -> None:
    """Resolve the call's per-item scope and bind it for the request
    (`server.core.per_item_scope`): from the op's census class, the `include_per_item` the
    call sent and the call's facts (`per_item_facts.request_facts`): the client build `sdk`
    names (`X-Loom-SDK`) and whether the client made the read on its own (`read`,
    `X-Loom-Read: automatic`), neither of which an MCP tool call passes. Reads no store."""
    from server.identity.app.per_item_facts import request_facts

    facts = request_facts(op.name, auth, input_obj, transport=transport, sdk=sdk, read=read)
    sent = getattr(input_obj, per_item_scope.FIELD, None)
    per_item_scope.bind(per_item_scope.resolve(op.census_class, sent, facts))


def scope_completes(op_name: str) -> bool:
    """Whether a call of `op_name` by the current caller would pass `read_scope`: one that
    names the user and session of the request's own read scope in each of the two fields
    the op's input has. False for a name no op has and for a request whose scope does not
    resolve. An op the gate admits under a scope that does not resolve on it answers
    True: the question is whether the read scope step admits the call. `read_scope` binds
    what it resolves, so it runs in a copy of the context and the request keeps its
    scope. Reads no store."""
    from server.auth.context import current_auth
    from server.core.errors import AuthInsufficientError
    from server.identity.domain.read_scope import request_read_filters
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME.get(op_name)
    if op is None:
        return False
    auth = current_auth()
    try:
        scope = request_read_filters(auth)
        fields = op.input_model.model_fields
        named = SimpleNamespace(
            read_scope=None,
            user_id=scope.user_id if "user_id" in fields else None,
            session_id=scope.session_id if "session_id" in fields else None,
        )
        contextvars.copy_context().run(read_scope, op, auth, named)
    except (AuthInsufficientError, IdentityIncompleteError):
        return False
    return True


async def traffic_class(
    op: Operation, auth: AuthInfo | None, target: Target, args: Any
) -> tuple[str, str]:
    """The call's traffic class and where it came from, published on the
    request context. A call without a principal is classed by its hint, never
    by the namespace registry (`classify`). Fails open to `interactive`."""
    from server.identity.app.traffic_class_registry import classify
    from server.observability.traffic_class import set_current_traffic_class

    try:
        cls, source = await classify(auth, target.org, target.namespace, args)
    except Exception as e:  # noqa: BLE001 — FAILS OPEN: classification never refuses a call
        fail_open.note("traffic_class", op.name, e)
        cls, source = "interactive", "default"
    set_current_traffic_class(cls, source)
    return cls, source


def _rate_limit_org(auth: AuthInfo | None, target: Target) -> str | None:
    """The org bucket a call draws: the verified token's org, else the
    target's (a wildcard-org service account). Never a body value alone."""
    return _token_org(auth) or target.org


def _trust_group(auth: AuthInfo | None) -> str:
    """The trust domain whose share of the org's worker buckets a call draws: the trust
    of an agent's service-account token, from the verified subject; '' for any other
    caller, a token of every org among them."""
    if auth is None or not auth.is_service_account or auth.org == "*":
        return ""
    return agents.trust_of(auth.subject or "")


def charge_call(op_name: str, auth: AuthInfo | None, args: Any) -> CallerCharge:
    """The early charge of a call to `op_name` (`server.core.ratelimit.charge_caller`):
    the token's org bucket, its credential's, for an agent's worker call its trust
    domain's share and, for a call a bot is behind, the bot's own rate and daily request
    buckets, in the class known without a read (the token claim, the cached registry
    class, the request's hint or bench prefix), so a bench sweep draws the bench bucket.
    A wildcard-org token draws only its credential's here; its org bucket is drawn with
    the namespace tier, against the target org."""
    from server.core.ratelimit import caller_credential, caller_org, charge_caller
    from server.identity.app.traffic_class_registry import classify_cached

    org = caller_org(auth)
    body = args if isinstance(args, dict) else None
    namespace = body.get("namespace") if body is not None else None
    try:
        cls, _source = classify_cached(
            auth, org, namespace if isinstance(namespace, str) else None, body
        )
    except Exception as e:  # noqa: BLE001 — FAILS OPEN: classification never refuses a call
        fail_open.note("traffic_class", op_name, e)
        cls = ""
    return charge_caller(
        op_name,
        org=org,
        credential=caller_credential(auth),
        traffic_class=cls,
        group=_trust_group(auth),
        bot=agents.bot_of(auth),
        person_read=partial(agents.person_read, op_name, auth, cls),
    )


def rate_limit(
    op: Operation, auth: AuthInfo | None, target: Target, traffic: str
) -> CheckResult | None:
    """The namespace tier's answer for this call (and the org tier's with the calling
    agent's trust-domain share, when the early charge did not draw them), or None when
    it does not apply or the limiter itself failed and `ratelimit_on_error` admitted the
    call; under its default the failure raises 503 BACKEND_UNAVAILABLE. The namespace and actor
    buckets are drawn only for a namespace the gate authorized: a call that names no
    namespace, or names one the gate does not check, draws only the org tier here, and
    only where the early charge could not draw it: for a wildcard-org token, and for a
    call with no token that names a namespace."""
    from server.core.ratelimit import caller_org, get_limiter, org_charged

    org = _rate_limit_org(auth, target)
    try:
        if target.named_namespace is None or target.namespace is None:
            # `charge_call` drew a named org's bucket; a `*` token's (its org
            # host's, else the target's) is drawn here, and the target's for a call
            # with no token that names a namespace, which no other bucket bounds.
            unnamed = auth is None and target.named_namespace is None
            if not org or caller_org(auth) or unnamed:
                return None
            return get_limiter().check_caller(org, None, op.name, traffic_class=traffic)
        return get_limiter().check(
            target.named_namespace,
            op.name,
            org=org,
            # A delegation token's calls draw its bot's bucket, whoever it reads as.
            actor=(auth.act or auth.subject or None) if auth is not None else None,
            traffic_class=traffic,
            org_tier=not org_charged(),
            group=_trust_group(auth),
        )
    except Exception as e:  # noqa: BLE001 — the limiter failed: ratelimit_on_error decides
        limiter_errors.on_limiter_error(
            "namespace", op.name, e, person_read=partial(agents.person_read, op.name, auth, traffic)
        )
        return None


async def bot_cost(auth: AuthInfo | None, target: Target) -> None:
    """The daily cost bound of the bot behind the call, in the org it acts in (the
    verified token's, else the target's), once the namespace tier admitted it
    (`server.observability.budget.admit_bot`): 429 RATE_LIMITED at or past it, 503
    BACKEND_UNAVAILABLE when its spend cannot be read. Nothing with auth off, nor for a
    call no bot is behind."""
    from server.observability.budget import admit_bot_of

    await admit_bot_of(auth, _rate_limit_org(auth, target) or "")


def session_end_rate_limit(auth: AuthInfo | None, org: str) -> CheckResult | None:
    """The limiter's answer for a `DELETE /mcp`, which names no namespace: it
    draws run.complete's buckets from a slot of the caller's own (its token's org and
    subject; one slot for the callers with no token), so no other caller's calls and
    no namespace's name can use it up; every DELETE still counts against the org's
    shared bucket. A limiter that fails meets `ratelimit_on_error` as a call that is no
    person's read: a session end is no read, and an unclosed session expires."""
    from server.core.ratelimit import caller_slot, get_limiter

    try:
        return get_limiter().check(
            caller_slot("mcp-session-end", auth),
            "run.complete",
            org=org or None,
        )
    except Exception as e:  # noqa: BLE001 — the limiter failed: ratelimit_on_error decides
        limiter_errors.on_limiter_error("session_end", "run.complete", e)
        return None


def initialize_rate_limit(auth: AuthInfo | None, org: str) -> CheckResult | None:
    """The limiter's answer for an MCP `initialize` sent with a verified token, which
    names no namespace: it draws context.pack's buckets (the `default` class) from a slot
    of the caller's own (its token's org and subject) in the org it acts in (`org`), so
    no other caller's calls and no namespace's name can use it up; every such handshake
    still counts against that org's shared bucket. Both are the buckets of the token's
    traffic class, as `charge_call` reads it, so a bench token's handshakes draw the
    bench buckets. None with no verified token, the limiter not asked: that handshake
    reads no profile and files no row, and the callers with no token share no slot. A
    limiter that fails meets `ratelimit_on_error` as a call to context.pack does: a
    person's own handshake is a read."""
    if auth is None:
        return None
    from server.core.ratelimit import caller_slot, get_limiter
    from server.identity.app.traffic_class_registry import classify_cached

    try:
        cls = classify_cached(auth, org, None, None)[0]
    except Exception as e:  # noqa: BLE001 — FAILS OPEN: classification never refuses a call
        fail_open.note("traffic_class", "mcp.initialize", e)
        cls = ""
    try:
        return get_limiter().check(
            caller_slot("mcp-initialize", auth), "context.pack", org=org or None, traffic_class=cls
        )
    except Exception as e:  # noqa: BLE001 — the limiter failed: ratelimit_on_error decides
        limiter_errors.on_limiter_error(
            "initialize",
            "context.pack",
            e,
            person_read=partial(agents.person_read, "context.pack", auth, cls),
        )
        return None


@contextmanager
def tenant_slot(auth: AuthInfo | None, target: Target | None) -> Iterator[None]:
    """Hold one of the org's in-flight slots, and start the request's vector-scan count
    (`server.core.tenant_slots`). The org is the verified token's, else the target's, as
    for the rate limiter. The transports take it right after the early charge, or, for a
    call whose token names no org (a wildcard-org token's, or one with no token), once the
    target is authorized."""
    from server.core import tenant_slots

    org = _rate_limit_org(auth, target) if target is not None else _token_org(auth)
    with tenant_slots.hold(org):
        yield


@dataclass(frozen=True, slots=True)
class Replay:
    """The idempotency decision for one admitted call. `scope` and `body_hash` ride to
    the row stored after the handler (None: no key, or the op is read-only or keeps no
    replay of this call, or its stored answer is not served to this caller);
    `conflict` means the key was used with other arguments, and `hit` is the stored
    answer to replay."""

    scope: Scope | None = None
    body_hash: str | None = None
    conflict: bool = False
    hit: CacheHit | None = None
    # With `conflict`: a request with this key is still running (not other arguments).
    in_progress: bool = False


async def key_sent(op: Operation, client_key: str, token_org: str | None) -> None:
    """Each transport calls this once the token is verified and the early charge and the
    org's slot have passed, whose refusal rows keep no argument, and before any gate whose
    refusal row keeps the call's arguments. A call sent with a key on an op that replays
    may resend one whose answer touched a labelled row, so until the store answers
    (`idempotency_check`) its ledger row keeps no argument in an org that may hold one
    (`request_work.note_repeat_unknown`): a refusal by a check of its body, the rate tiers,
    the bot's cost, the admission or the history policy, and an erased commit, among them.
    The token's org is read here (`note_key_org`), and holds for a row filed under it; a
    token that names no org (`ratelimit.caller_org`), or one that acts in another org,
    has the call's org read once `authorize` knows it, and a row filed under an org not
    read keeps no argument (`request_work.args_withheld`)."""
    if client_key and not op.read_only and op.replays:
        request_work.note_repeat_unknown()
        await note_key_org(token_org)


async def note_key_org(org: str | None) -> None:
    """Read whether `org` may hold a labelled row, for a call whose ledger row would
    withhold its arguments on an unknown repeat alone, unless `org` is the org last read
    (`request_work.wants_org_labels`): in an org that holds no label set and no removal
    entry the repeat names no labelled row, and a row filed under it keeps its arguments.
    Until it is read, the row keeps none."""
    if org and request_work.wants_org_labels(org):
        from server.auth import namespace_labels

        possible = await namespace_labels.may_hold_labelled_rows(org)
        request_work.note_org_labels(org, possible)


async def idempotency_check(
    op: Operation,
    auth: AuthInfo | None,
    target: Target,
    client_key: str,
    input_obj: Any,
    *,
    transport: str,
    unset: tuple[str, ...] = (),
) -> Replay:
    """For an op sent with a key, once the call is admitted: the replay cache holds
    nothing for a read-only op (its retry just reads again), one with `replays=False`
    (its answer must not outlive what it names) or a dry run of one with
    `dry_run_replays=False` (it answers a read under the caller's access now), so none
    costs a lookup or an in-progress claim. Otherwise the key scoped to the verified caller,
    the end user its token is pinned to and the parties its call runs through
    (`acting_parties`) included (an anonymous call to the target's org), and
    the op, the validated input's hash — `unset` names fields the transport filled for the
    caller, the audience the call reads for stands in its `audience` field, and a private
    note's team and session in the fields that sent them — and what the replay cache holds
    for them. The row is filed under the org the call acted in (`target.org`), and under
    the caller's where the call has none.
    A store that cannot answer refuses the call under either authority (503
    BACKEND_UNAVAILABLE, `idempotency.unanswered()`), since running it could apply its
    write twice. Under ClickHouse a miss binds the key the revision of a row-replayed op
    carries (`idempotency.bind_row_key`). The claim and the read are a wait the op's
    budget does not price (`request_work.gate_wait`): whether a call sends a key is the
    client's choice.

    A stored answer is served only to a caller who holds each role the answer records its
    handler was admitted at on a namespace, and, for an op addressed by a row's id, the
    op's role on the namespace the answer records (`_stored_answer_admitted`). Any other
    caller's call goes on as one sent with no key: its handler answers, as for an id no
    namespace holds where the caller does not reach the row, and the stored answer stays
    as it is. A stored answer of a content op is served once it is recorded as the
    resend's run's reads, and refused as `handled` refuses a handler's answer
    (`_replay_recorded`).

    The call's ledger row follows what its answer touched, as no handler runs to note it.
    It keeps no argument until the store answers (`key_sent`) in an org that may hold a
    labelled row, so neither does a call whose store did not answer or whose answer's
    commit was erased, nor one refused because a request with the key still runs or the
    key holds other arguments (`request_work.note_repeat_unknown`): each repeats a call
    that may have touched one. Once the stored answer recorded a labelled row
    (`request_work.note_labelled_repeat`), a replay, a resend the admission or the record
    refuses, and one that goes on with no key keep none in any org."""
    from server.auth.context import acting_parties
    from server.core import idempotency, pg
    from server.identity.domain.read_scope import pinned_user
    from server.memory.app import private_notes

    idempotency.unbind()
    unkept_dry_run = not op.dry_run_replays and getattr(input_obj, "dry_run", False) is True
    if op.read_only or not op.replays or not client_key or unkept_dry_run:
        request_work.note_key_read()  # no answer under the key is read
        return Replay()

    keyed_org = auth.org if auth is not None else (target.org or "")
    scope = idempotency.scope(
        client_key,
        org=keyed_org,
        subject=auth.subject if auth is not None else "",
        operation=op.name,
        pinned_user=pinned_user(auth),
        acting_parties=acting_parties(auth),
        filed_under=target.org or keyed_org,
    )
    bound = reach.current()
    note = private_notes.addressed()
    body_hash = idempotency.request_hash(
        input_obj,
        unset=unset,
        audience=bound.audience.sent if bound is not None else "",
        sent={"namespace": note.team, "session_id": note.session} if note is not None else None,
    )
    with request_work.gate_wait():
        try:
            if pg.enabled():
                cached = await idempotency.check_owned(scope, op.name, body_hash)
            else:
                cached = await idempotency.check(scope.key, body_hash)
                if cached.hit is None and not cached.conflict:
                    idempotency.bind_row_key(op.name, scope.key, body_hash)
        except BackendUnavailableError:  # `idempotency.unanswered()`
            idempotency.note(op.name, "refused")
            raise
    request_work.note_key_read()
    if cached.hit is not None and cached.hit.touched_labelled:
        request_work.note_labelled_repeat()
    if cached.hit is not None and not await _stored_answer_admitted(
        op, auth, target, cached.hit, transport=transport
    ):
        return Replay()
    if cached.hit is not None:
        await _replay_recorded(op, auth, target, input_obj, cached.hit)
        idempotency.note(op.name, "committed" if cached.hit.committed else "replayed")
        reach.note_served()  # the stored answer is the call's reply
    elif cached.conflict:
        idempotency.note(op.name, "in_progress" if cached.in_progress else "conflict")
        request_work.note_repeat_unknown()
    return Replay(
        scope=scope,
        body_hash=body_hash,
        conflict=cached.conflict,
        hit=cached.hit,
        in_progress=cached.in_progress,
    )


IN_PROGRESS_MESSAGE = "a request with this idempotency key is still running; retry once it answers"


def retry_after_s(rl: CheckResult) -> int:
    return max(1, int(rl.retry_after_s + 0.99))


def rate_limited_message(op: Operation, target: Target) -> str:
    """What a refusal by `rate_limit` says: the namespace whose bucket the call drew,
    else the org."""
    if target.named_namespace is None or target.namespace is None:
        return f"org {quoted_name(target.org)} exceeded {op.name} rate limit"
    return f"namespace {quoted_name(target.named_namespace)} exceeded {op.name} rate limit"
