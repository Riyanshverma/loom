"""Role + namespace ACL authorization.

Hierarchy: VIEWER < WRITER < ADMIN < ORG_ADMIN < PLATFORM_ADMIN.

The JWT carries a global role for the namespaces it covers. A per-namespace
grant in `loom.namespace_grants` is additive: it elevates the principal above
their JWT role for one (org, namespace) but never demotes (the shared-datapack
"invite as Maintainer" workflow).

A namespace classified `restricted` is the one exception to "additive": every default that
widens a read — the org-readable code rule, `visibility=public`, a wildcard claim, a service
account inheriting its creator's grant — is switched off there, and a read needs BOTH a
token that names the namespace, or the person's own sign-in, AND a live direct grant, and a
token with a creator holds `writer` there at most (`restricted_own_role`). A token that
wields `platform_admin` (`AuthorizationClaims.wielded_roles`) may also read a configured
repository, subject to the restricted serving kill switch and classification availability,
and covers every standard namespace of every tenant org but a repository, with no grant
capping it (`_platform_covers`). An org admin's own token administers access (the grant
ops) on every namespace of its org but a personal collection, a restricted one included,
and reads it only through a grant (`_administers_access`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable, Hashable, Iterable, Iterator
from contextlib import contextmanager
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, cast

from server.auth import namespace_labels, org_host, reach, sharing, working
from server.auth.directory import ClassificationUnavailable, directory
from server.auth.fail_closed import (
    marks_unverified,
    note_answered_unverified,
    note_unreadable,
    noting_failures,
    reset,
    unreadable,
)
from server.core import naming, request_work
from server.core.cell import ORG_FREE
from server.core.grant_sql import GRANT_RANK_SQL, LIVE_GRANT
from server.core.listed_names import quoted_name, quoted_scope
from server.core.logging_config import log_value
from server.core.naming import RESERVED_REFUSED, is_reserved_name, sent_name_refusal
from server.core.principals import SERVICE_ACCOUNT, USER, bot_of, principal_id
from server.core.ttl_cache import TtlCache

# Re-export from operations.base so there's one canonical Role definition.
from server.operations.base import GRANT_ROLES, Role, grant_rank, rank_role
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo, AuthorizationClaims
    from server.auth.machines import Machine
    from server.core.errors import AuthInsufficientError
    from server.core.grant_cache import GrantMap
    from server.operations.base import Operation

log = logging.getLogger(__name__)


# The roles a namespace grant can hold. Org- and platform-wide roles are never
# grantable per namespace: an unknown grant role maps to no role at all.
_ROLE_NAME_TO_ENUM: dict[str, Role] = {name: Role[name.upper()] for name in GRANT_ROLES}


def grant_role(name: str | None) -> Role | None:
    """The Role a grant row's (or an `ns_roles` entry's) role name confers;
    None for anything that is not a grant role."""
    return _ROLE_NAME_TO_ENUM.get((name or "").strip().lower())


class _Unknown(Enum):
    """Not read yet: a caller passes no grant it already holds."""

    GRANT = "unknown"


_UNKNOWN_GRANT = _Unknown.GRANT

# The most a delegated token's own role counts for on a restricted namespace.
DELEGATED_RESTRICTED_CAP = Role.WRITER


def restricted_own_role(auth: AuthorizationClaims, role: Role | None) -> Role | None:
    """`role`, the token's own role on a restricted namespace, as the restricted gate
    counts it: at most `writer` on a delegated token (one with a `creator`: a consent's or
    a group consent's, a service account a person creates
    (`/v1/me/service_accounts.create` or `/v1/admin/token.mint`), a personal token, a
    session's child), whatever its claim or its bot's roles say, so no such token
    administers a restricted namespace. A strict trusted caller carries the person as its
    creator and is capped; a token with no creator (a sign-in, a token `loom mint-token`
    mints, `--service-account` included) counts its own, and so does a trusted caller that
    is not strict on such a token, since it gets no creator from the header."""
    if role is None or not auth.creator:
        return role
    return min(role, DELEGATED_RESTRICTED_CAP)


UNWIELDED_NOTE = (
    "This token's PLATFORM_ADMIN counts as WRITER: the role counts only on an unscoped"
    " token its principal uses itself, such as a dashboard or `loom login` sign-in or an"
    " operator token, never on a third-party client's session."
)


# The note on an org host (`server.auth.org_host`), where the role reaches that org alone.
ORG_HOST_NOTE = (
    "On an org host this token's PLATFORM_ADMIN counts as ORG_ADMIN of that org at most:"
    " calls across orgs run on the deployment's own host."
)

# How a person comes to hold org_admin, for a refusal of an org's own op.
ORG_ADMIN_HOW = (
    "an admin of every namespace is not an org admin: make the person one in the dashboard"
    " (Users → Make org admin) or with org.admin.add, then sign in again, or on a deployment"
    " with no sign-in mint their token with `loom mint-token --roles org_admin`"
)


def is_platform_admin(auth: AuthInfo | None) -> bool:
    """A token that wields platform_admin (`AuthorizationClaims.wielded_roles`)."""
    return auth is not None and auth.has_role(Role.PLATFORM_ADMIN)


def org_wide_admin(auth: AuthInfo, org: str) -> bool:
    """The org-wide view: a PLATFORM_ADMIN, or an org admin's own authority in `org`
    (`org_reach`): org-wide erasure, its exports and legal holds, and namespace adoption.
    Never a token of `*` or of another org, whose org admin role reaches no further than
    its claim and grants at the gate, nor a scoped token, whose authority is its
    namespaces, nor a delegated or impersonated token or a third-party client's session.
    It admits to the org, not to what an org-wide read hides from the caller (a
    restricted namespace without its grant, a namespace whose default label the caller
    does not hold, a repository an org admin's reach does not cover): a request and a
    namespace-list saga's status decide each name they hold
    (`context.org_wide_read_shows`), where an org admin's namespace, session or
    namespace-list erasure is refused as unknown (a platform admin's is not), and an
    export, `erasure.list` and the speaker view read the whole set
    (`context.org_wide_read_hidden`). Nor does it admit to reading the collections the
    caller may not read (`context.every_namespace_scope`). A user erasure by it stays
    complete. A speaker erasure's own check (`org_view.org_wide_view` with `erasing`)
    admits the repositories it names, but neither a restricted namespace hidden from the
    caller nor a namespace whose default label it does not hold: a caller that holds the
    label erases there."""
    return is_platform_admin(auth) or org_reach(auth, org)


def unwielded_note(message: str, noted: bool, auth: AuthorizationClaims | None) -> str:
    """`message`, ending with `UNWIELDED_NOTE` where `noted`: `wielding_admits`' answer for
    the refusal, the one rule that decides it. On an org host a token that wields the role
    elsewhere gets `ORG_HOST_NOTE` instead: there it counts as org admin."""
    if not noted:
        return message
    lowered = bool(org_host.current()) and auth is not None and auth.wields_platform_admin
    return f"{message.rstrip('.')}. {ORG_HOST_NOTE if lowered else UNWIELDED_NOTE}"


class UnwieldedRefusal(PermissionError):
    """A gate refusal that carries `UNWIELDED_NOTE` (`wielding_admits`), followed by a
    repository's join hint where `_refused` adds one, so a handler or transport answering
    it in its own words says so too."""


def _refusal(message: str, noted: bool, auth: AuthorizationClaims) -> PermissionError:
    """A gate refusal, with the note where `noted`."""
    return (
        UnwieldedRefusal(unwielded_note(message, True, auth)) if noted else PermissionError(message)
    )


def _holds_unwielded(auth: AuthorizationClaims | None) -> bool:
    """Whether `auth` holds a `platform_admin` it does not wield
    (`AuthorizationClaims.wielded_roles`), which `/v1/whoami` lists in `roles` and not in
    `wielded_roles`. With no token (auth off) there is no role to explain."""
    return auth is not None and auth.wielded_roles != auth.roles


def wielding_admits(
    auth: AuthorizationClaims | None,
    required_role: Role = Role.PLATFORM_ADMIN,
    org: str = "",
    namespace: str | None = None,
    *,
    covered: bool = False,
    known: bool = False,
    restricted: bool | None = None,
) -> bool:
    """Whether a refusal of `auth` says why its `platform_admin` counts as writer
    (`unwielded_note`), the rule every refusal asks: the token holds the role without
    wielding it, and the role wielded would admit the call.

    With no `namespace` the role alone decides: an org-level role check, another org, or a
    check platform_admin passes anywhere. `covered`: the refusing check found the same on
    its namespace (the token's claim covers it, so only the role is short, or the
    restricted gate's own factors pass). Otherwise a tenant org's namespace (not blank,
    `-` or `*`, and no mirror's, code store's or derived shadow's name), where what kind
    it is decides only where it is `known`: by the gate, whose refusal tells the kind
    itself, or by a caller that reads the namespace (`wielding_admits_read`). Not known,
    only a read's refusal has the note, from the token and the name alone, so no refusal
    tells a restricted namespace from a missing one. Known: a repository's read, or
    platform reach (`_reach_covers`) on the in-memory kind (`_is_code_namespace`); never
    on a `restricted` namespace, whose gate decides its own (None reads the cached
    classification)."""
    if auth is None or not _holds_unwielded(auth):
        return False
    if namespace is None or covered:
        return True
    if restricted or org in ORG_FREE or is_reserved_name(namespace):
        return False
    if not known:
        return required_role.value < Role.WRITER.value
    if restricted is None and directory().is_restricted_cached(org, namespace):
        return False
    repository = _is_code_namespace(org, namespace)
    if repository and _repository_read(required_role, org, namespace):
        return True
    return _reach_covers(auth, required_role, org, namespace, repository=repository)


async def wielding_admits_read(
    auth: AuthInfo | None,
    required_role: Role,
    org: str,
    namespace: str,
    *,
    refusal: PermissionError | None = None,
) -> bool:
    """`wielding_admits` for a refusal made apart from the gate's facts: a handler's
    yes-or-no check (`row_in_scope`), or a transport answering the gate's `refusal` in its
    own words. Above viewer the namespace is `known` only where `auth` reads it (the
    gate at viewer, a read only the wording makes); there the gate's `refusal`, where
    given, is the answer (`UnwieldedRefusal`)."""
    known = (
        required_role.value >= Role.WRITER.value
        and _holds_unwielded(auth)
        and await reads_for_wording(auth, org, namespace)
    )
    if known and refusal is not None:
        return isinstance(refusal, UnwieldedRefusal)
    return wielding_admits(auth, required_role, org, namespace, known=known)


async def reads_for_wording(auth: AuthInfo | None, org: str, namespace: str) -> bool:
    """Whether the gate lets `auth` read (org, namespace), asked only for a refusal's
    wording (`_for_wording`): a read that fails answers no and leaves the refusal as
    verified as the decision made it."""
    return await _for_wording(_reads(auth, org, namespace))


async def _reads(auth: AuthInfo | None, org: str, namespace: str) -> bool:
    """Whether the gate lets `auth` read (org, namespace); any refusal or failure is no."""
    from server.core.errors import LoomServerError

    try:
        await check_authorized(auth, Role.VIEWER, org, namespace)
    except (PermissionError, LoomServerError):
        return False
    return True


async def scope_refusal(
    message: str, required_role: Role, org: str, *namespaces: str
) -> AuthInsufficientError:
    """A handler's 403 after a yes-or-no check (`row_in_scope`) refused the current
    principal `required_role` on `namespaces` of `org`, with the note where the role
    wielded would admit it on each (`wielding_admits_read`)."""
    from server.auth.context import current_auth
    from server.core.errors import AuthInsufficientError

    auth = current_auth()
    noted = [await wielding_admits_read(auth, required_role, org, ns) for ns in namespaces]
    return AuthInsufficientError(unwielded_note(message, all(noted), auth))


def require_platform_admin(refused: str) -> None:
    """Refuse (403, `refused`) anyone but a token that wields `platform_admin`, and every
    caller with auth off: the gate of a platform admin's ops that name no namespace."""
    from server.auth.context import current_auth
    from server.core.errors import AuthInsufficientError

    auth = current_auth()
    if settings.auth_actually_required() and is_platform_admin(auth):
        return
    raise AuthInsufficientError(unwielded_note(refused, wielding_admits(auth), auth))


def _spans_orgs(auth: AuthorizationClaims) -> bool:
    return auth.org == "*" or auth.has_role(Role.PLATFORM_ADMIN)


def acts_in_other_orgs(auth: AuthorizationClaims) -> bool:
    """Whether `auth` may act outside its own org: an org-wide (`*`) token or a platform
    admin, the cross-org part of `may_act_in_org`; never on an org host."""
    return not org_host.current() and _spans_orgs(auth)


def may_act_in_org(auth: AuthorizationClaims, org: str) -> bool:
    """Whether `auth` may act in `org` at all: a token of that org, an
    org-wide (`*`) token, or a platform admin. The one cross-org rule — the
    transports and every handler's same-org check ask this. Restricted
    non-repository data still requires the namespace's own org. On an org host
    (`server.auth.org_host`) every org but the host's is refused."""
    host = org_host.current()
    if host and org != host:
        return False
    return auth.org == org or _spans_orgs(auth)


def another_org_refusal(auth: AuthorizationClaims, org: str) -> str:
    """Why `may_act_in_org` refuses `auth` in `org`, naming the org the caller may act in:
    the token's, or on an org host the host's. Never `org`, which a plane may have filled
    in (a code org the caller never sent), and the sentence is the same whether
    `org` exists."""
    host = org_host.current()
    if host and org != host:
        return f"token is for another org: this host serves org {quoted_name(host)}"
    return f"token is for another org: the token's org is {quoted_name(auth.org)}"


_ACTED_FOR_REVOKED = "the subject this request acts for is revoked or deprovisioned"
_ACTED_FOR_NO_BOT = "an sa: subject is acted for only while it names an active bot or its agent"
# What a call answers when the account state behind its token could not be read. That
# read runs with SCIM configured or not, and for a bot's token too on a cell that requires
# provisioning, so the text names no feature and no person.
ACCOUNT_STATE_UNREAD = "the account state behind this token could not be read; retry shortly"


class ActedForRefused(PermissionError):
    """The subject a trusted caller acts for is refused (revoked, deprovisioned, or an
    `sa:` subject naming no active bot): a refusal of the subject, not of the caller's
    access to an index, so a transport adds no index reason to it, only `reason`."""

    reason: ClassVar[str] = "subject_refused"


async def _check_provisioning(auth: AuthorizationClaims | None, org: str | None) -> None:
    from server.auth import login, scim
    from server.core.errors import BackendUnavailableError, LoomServerError

    if auth is None:
        return
    scope_org = auth.org if org is None else org
    # Before the first read keyed by the org: an org name past the bound a call may send
    # is refused as the claims check refuses it.
    if reason := sent_name_refusal("org", scope_org):
        raise PermissionError(reason)
    # Every gate runs this before a grant read: grants are keyed on (org, namespace,
    # subject) and a subject name is not unique across orgs (an org's admin mints any
    # subject), so one held in another org by the same name admits no other token.
    if not may_act_in_org(auth, scope_org):
        raise _refusal(another_org_refusal(auth, scope_org), wielding_admits(auth), auth)
    try:
        refused = await scim.refuses_auth(auth, org=scope_org)
    except login.SignInUnavailable as e:
        if isinstance(e.__cause__, LoomServerError):
            raise e.__cause__ from None
        raise BackendUnavailableError(ACCOUNT_STATE_UNREAD) from e
    if refused:
        raise ActedForRefused(_ACTED_FOR_REVOKED)


async def check_acted_for(auth: AuthorizationClaims | None, org: str | None) -> None:
    """Refuse a trusted caller acting for a revoked or SCIM-deactivated subject under any
    spelling it holds, or for an `sa:` subject that is not an active bot or one of its
    agents: a token's own subject, whose grants are the token's and end with it however
    it ends (an expiry, a revoke by jti, a cutoff on its maker), none of which its grants
    record; docs/architecture/security.md, Impersonation."""
    from server.auth import machines, revocation
    from server.auth.gateway import is_end_user
    from server.core import grant_cache

    await _check_provisioning(auth, org)
    # An end user's token names the user, whose revocation verify checked.
    if auth is None or not auth.impersonated_by or is_end_user(auth):
        return
    spellings: set[str] = {auth.subject}
    acting_org = org or auth.org  # one `_check_provisioning` let it act in
    if acting_org not in ("", "*"):
        spellings.update((await grant_cache.grant_map(acting_org, auth.subject)).held)
    folded = auth.subject.lower()  # bot names are lower-case; grants are read case-folded
    bot = bot_of(folded)
    if folded.startswith(SERVICE_ACCOUNT) and not bot:
        raise ActedForRefused(_ACTED_FOR_NO_BOT)
    if bot:
        spellings.add(machines.subject(bot))  # a revoked bot refuses its agents, as their mint does
    if any(revocation.revoked_outright_any_case(s, acting_org) for s in spellings):
        raise ActedForRefused(_ACTED_FOR_REVOKED)
    for email in {s.lower() for s in spellings if "@" in s}:
        if await _scim_deactivated(email, acting_org):
            raise ActedForRefused(_ACTED_FOR_REVOKED)
    if bot and await bot_ended(bot):
        raise ActedForRefused(_ACTED_FOR_NO_BOT)


# (kind, key) -> its answer (whether it ended, or a bot's flags), kept
# grant_cache_ttl_seconds from its read's start: a SCIM deactivation, or a bot created,
# changed or disabled, by another process reaches this one within that, and one written
# here drops its entry (`forget_ended`). A kind has one read, so its key holds one type.
_ENDED: TtlCache[tuple[Hashable, ...], object] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.ended", maxsize=10_000
)
# Forgets so far, so a read one overtook is not kept: per org for the org's person
# decisions (an org's identity write), and `_epoch` for those that reach every org. A
# count is never dropped: a lower one could equal what a read in flight began with.
_forgets: dict[str, int] = {}
_epoch = 0
# key -> (the read in flight, the forgets when it began), which a check of the key joins
# until a forget: checks side by side send one read. A key has one read function, so a
# check that joins gets the answer or the error its own read would.
_READING: dict[tuple[Hashable, ...], tuple[asyncio.Task[Any], int | None]] = {}


def _person_decision(key: tuple[Hashable, ...]) -> bool:
    return key[0] == "scim_people"


def _forgets_of(key: tuple[Hashable, ...]) -> int:
    """The forgets that reach `key`: a person decision has its org's (key[3]) and, where
    the token's org is another (key[4], else ''), that org's too."""
    if _person_decision(key):
        orgs = {str(key[3]), str(key[4]) or str(key[3])}
        return _epoch + sum(_forgets.get(org, 0) for org in orgs)
    return _epoch


def forget_ended(kind: str, key: str) -> None:
    """Drop the memo of a SCIM user ("scim", org, email), in every org, or bot ("bot", name)
    this process just wrote, so its own write takes effect here at once; a bot's flags
    ("bot_flags", name) go with it. Every org's person decisions go too: a deactivated
    email or a disabled bot can refuse a person in any org."""
    global _epoch
    folded = key.lower()
    kinds = (kind, "bot_flags") if kind == "bot" else (kind,)
    _ENDED.pop_where(lambda k, _: k[0] in kinds and k[-1] == folded)
    _ENDED.pop_where(lambda k, _: _person_decision(k))
    _epoch += 1


def _forget_orgs(orgs: tuple[str, ...]) -> None:
    """Drop the person decisions asked of one of `orgs` or for a token of one of them."""
    if not orgs:
        forget_ended("identity", "")
        return
    _ENDED.pop_where(
        lambda k, _: _person_decision(k) and (k[3] in orgs or str(k[4] or k[3]) in orgs)
    )
    for org in orgs:
        _forgets[org] = _forgets.get(org, 0) + 1


@contextmanager
def identity_write(*orgs: str) -> Iterator[None]:
    """Do not memoize person checks started before or during an identity write of
    `orgs` (every org's when none is named)."""
    _forget_orgs(orgs)
    try:
        yield
    finally:
        _forget_orgs(orgs)


async def remembered[V](key: tuple[Hashable, ...], read: Callable[[str], Awaitable[V]]) -> V:
    """`read(key[-1])`, kept under `key` in `_ENDED`; checks side by side join one read.
    `read` answers a value that is never None."""
    from server.core.grant_cache import shared_load

    hit = _ENDED.get(key)
    if hit is not None:
        return cast(V, hit)
    forgets = _forgets_of(key)
    answer: V = await shared_load(
        _READING, key, forgets, lambda: _read_and_keep(key, read, forgets)
    )
    return answer


async def _read_and_keep[V](
    key: tuple[Hashable, ...], read: Callable[[str], Awaitable[V]], forgets: int
) -> V:
    started = time.monotonic()
    answer = await read(str(key[-1]))
    if _forgets_of(key) != forgets:
        return answer  # a write here overtook the read: the next check reads afresh
    _ENDED.put(key, answer, started=started)
    return answer


async def _scim_deactivated(email: str, org: str) -> bool:
    """Whether SCIM deactivated `email` for `org`, kept under the memo key and read that
    `refuses_subject` uses, so the two join one read."""
    from server.auth import login, scim
    from server.core.errors import BackendUnavailableError, LoomServerError

    try:
        return await scim.remembered_deactivated(email, org)
    except login.SignInUnavailable as e:
        if isinstance(e.__cause__, LoomServerError):
            raise e.__cause__ from None  # its own code and Retry-After, as _bot_ended does
        raise BackendUnavailableError(ACCOUNT_STATE_UNREAD) from e


async def bot_ended(name: str) -> bool:
    """Whether no active bot holds `name` (lower-case), kept `grant_cache_ttl_seconds` and
    dropped by `forget_ended("bot", name)`. A LoomServerError when its row cannot be read:
    the read's own (a timeout keeps its code and Retry-After), else BackendUnavailableError.
    The caller refuses."""
    return await remembered(("bot", name), _bot_ended)


async def _bot_ended(name: str) -> bool:
    """Whether no active bot holds `name`: it is disabled, or no bot ever held it."""
    return await bot_row(name) is None


async def bot_row(name: str) -> Machine | None:
    """The row of the active bot `name`, None when no active bot holds it. A store error
    keeps its own code; any other failed read refuses (BackendUnavailableError, 503), as
    the grant read does."""
    from server.auth import machines
    from server.core.errors import BackendUnavailableError, LoomServerError

    try:
        return await machines.get(name)
    except LoomServerError:
        raise
    except Exception as e:  # an unread bot row refuses, as the grant read does
        raise BackendUnavailableError("cannot read the bot's row") from e


@marks_unverified
async def check_authorized(
    auth: AuthInfo | None,
    required_role: Role,
    org: str | None = None,
    namespace: str | None = None,
    *,
    deployment_scoped: bool = False,
    row_scoped: bool = False,
    known_grant: Role | None | _Unknown = _UNKNOWN_GRANT,
    grants: GrantMap | None = None,
    allow_repository_read: bool = True,
    member_write: bool = False,
    allow_trunk_read: bool = True,
    administers_access: bool = False,
) -> None:
    """Authorize an actual request principal with the common claim and live-grant rules.
    `member_write`: the op is a repository member's own write
    (`member_writes.CODE_MEMBER_WRITE_OPS`); it changes only a refusal's text, which can
    then name the join or grant that admits it, never what is admitted.
    `allow_trunk_read=False` decides on the namespace itself, never on the trunk whose
    readers read a branch (`_check_caller`): a check that a write rests on.
    `administers_access`: the op changes or lists who has access to the namespace
    (`Operation.administers_access`), which an org admin's own token may do on every
    namespace of its org but a personal collection (`_administers_access`)."""
    from server.auth.jwt import AuthInfo

    if auth is not None and not isinstance(auth, AuthInfo):
        raise PermissionError("invalid auth principal")
    await _check_authorized_claims(
        auth,
        required_role,
        org,
        namespace,
        deployment_scoped=deployment_scoped,
        row_scoped=row_scoped,
        known_grant=known_grant,
        grants=grants,
        allow_repository_read=allow_repository_read,
        member_write=member_write,
        allow_trunk_read=allow_trunk_read,
        administers_access=administers_access,
    )
    note_admitted(auth, org, namespace, required_role)


def note_admitted(
    auth: AuthInfo | None, org: str | None, namespace: str | None, role: Role
) -> None:
    """Keep that a check admitted the calling principal on (org, namespace) at `role`
    while the call's handler runs (`request_work.note_handler_check`): the stored answer
    of the call records it, and a repeat of the call's key is served that answer while
    its caller holds the role there (`gates.idempotency_check`). Nothing for a principal
    other than the request's, for a check that names no org or no namespace, or with auth
    off."""
    from server.auth.context import current_auth

    if auth is None or not org or not namespace or auth != current_auth():
        return
    request_work.note_handler_check(org, namespace, role.name, int(role))


async def _check_authorized_claims(
    auth: AuthorizationClaims | None,
    required_role: Role,
    org: str | None = None,
    namespace: str | None = None,
    **kw: Any,
) -> None:
    """The one decision on `auth`'s access to (org, namespace) at `required_role`: a
    bot's working namespace in its delegated or strict run, at the bot's own role
    (`working.working_admits`), or else the caller's own (`_check_caller`) and then the
    request's audience (`_audience_step`); then, on both paths, the namespace's default
    label (`namespace_labels.filter_reach`), always last. Every request form reaches it,
    auth off too; `claims_reach` takes the caller's alone."""
    if not await working.working_admits(auth, required_role, org, namespace):
        await _check_caller(auth, required_role, org, namespace, **kw)
        await _audience_step(auth, required_role, org, namespace)
    await namespace_labels.filter_reach(auth, org, namespace, required_role)


async def _audience_step(
    auth: AuthorizationClaims | None, required_role: Role, org: str | None, namespace: str | None
) -> None:
    """Under the request's narrowed audience (`reach`), refuse a namespace the audience
    does not read, and a personal collection, in the words of a namespace the caller
    cannot read (`AudienceWithheld`), noting it as withheld. Runs after the caller's own
    check, so what it withholds is always something the caller reads."""
    if not org or not namespace or not await audience_withholds(org, namespace):
        return
    reach.note_withheld(namespace, reach.AudienceWithheld.reason)
    raise reach.AudienceWithheld(_missing_words(auth, required_role, org, namespace))


async def audience_withholds(org: str, namespace: str) -> bool:
    """Whether the request's narrowed audience (`reach`) does not read `namespace`, or it
    is a personal collection, which no narrowed audience reads; False under no audience."""
    bound = reach.current()
    if bound is None or not bound.narrowed:
        return False
    return (
        sharing.is_personal(namespace)
        or await reach.audience_role(org, namespace, bound.audience) is None
    )


def _missing_words(
    auth: AuthorizationClaims | None, required_role: Role, org: str, namespace: str
) -> str:
    """The words the gate refuses `auth` a namespace in that does not exist: a
    collection's (`sharing.missing`), else `missing_namespace_message`'s, with the note
    where wielding the role would pass."""
    if auth is None:
        return f"cannot access {quoted_scope(org, namespace)}"
    if sharing.is_collection(namespace):
        return str(sharing.missing(auth, required_role, org, namespace))
    message = missing_namespace_message(auth, required_role, org, namespace)
    return unwielded_note(message, wielding_admits(auth, required_role, org, namespace), auth)


async def _check_caller(
    auth: AuthorizationClaims | None,
    required_role: Role,
    org: str | None = None,
    namespace: str | None = None,
    *,
    allow_trunk_read: bool = True,
    **kw: Any,
) -> None:
    """`_check_branch_claims`, and where it refuses a read of a repository branch that
    takes its trunk's readers (`directory().trunk_of`), the same check on the trunk: who
    reads the trunk, by a grant, a claim, a join or an org-readable entry, reads the
    branch. A write, an admin op, a collection and a check with `allow_trunk_read` off (a
    read a write rests on) are never decided on a trunk. A refusal on the trunk raises the
    branch's own, so its words never name the trunk; a trunk that cannot be told refuses
    as the branch did, marked unverified."""
    try:
        await _check_branch_claims(auth, required_role, org, namespace, **kw)
    except PermissionError as refused:
        if (
            not allow_trunk_read
            or auth is None
            or org is None
            or namespace is None
            or required_role > Role.VIEWER
            or sharing.is_collection(namespace)
        ):
            raise
        try:
            trunk = await directory().trunk_of(org, namespace)
        except ClassificationUnavailable:
            note_unreadable()
            raise refused from None
        if not trunk:
            raise
        # The branch's grant says nothing of the trunk: the check reads the trunk's.
        kw["known_grant"] = _UNKNOWN_GRANT
        try:
            await _check_branch_claims(auth, required_role, org, trunk, **kw)
        except PermissionError:
            raise refused from None


async def _check_branch_claims(
    auth: AuthorizationClaims | None,
    required_role: Role,
    org: str | None = None,
    namespace: str | None = None,
    *,
    deployment_scoped: bool = False,
    row_scoped: bool = False,
    known_grant: Role | None | _Unknown = _UNKNOWN_GRANT,
    grants: GrantMap | None = None,
    allow_repository_read: bool = True,
    member_write: bool = False,
    administers_access: bool = False,
) -> None:
    """Raise PermissionError if `auth` lacks `required_role` or access to `(org,
    namespace)` itself. Consults `loom.namespace_grants` as a fallback when the JWT role alone
    is insufficient. With `auth is None` (LOOM_AUTH_REQUIRED=false) it refuses only a
    mirror's, a code store's or a derived shadow's name and a name past the bound a call
    may send.
    `deployment_scoped`: the op reads the deployment's own facts and no namespace, so a
    scoped token is gated on its best per-namespace role instead of being refused as
    IDENTITY_INCOMPLETE. `row_scoped`: the op is addressed by an id and its handler
    checks the row's own namespace, or it lists rows of every namespace the caller reads
    and its handler scopes the statement, so a scoped token passes here on its best role
    in `org` and is decided there. `known_grant` (the grant the gate would read, the
    creator's for a delegated token) and `grants` (the subject's cached grant map, for
    the restricted check): what a caller that already read them hands in.
    `administers_access`: as `check_authorized` takes it, asked before the collection gate,
    the restricted gate and repository admission."""
    await check_preamble(auth, required_role, org, namespace)
    if auth is None:
        return

    # A scoped token carries its authority in ns_roles keyed by
    # (org, namespace). A request that omits either leaves it unaddressable:
    # answer 400 IDENTITY_INCOMPLETE, not a misleading 403.
    if auth.has_ns_roles() and (org is None or namespace is None):
        _check_scoped_without_target(auth, required_role, org, deployment_scoped, row_scoped)
        return

    if (
        administers_access
        and org is not None
        and namespace is not None
        and await _administers_access(auth, required_role, org, namespace)
    ):
        return

    # A collection is reached only through grants (server/auth/sharing.py):
    # no claim, org role or rule below applies to it.
    if org is not None and namespace is not None and sharing.is_collection(namespace):
        await sharing.check(auth, required_role, org, namespace)
        return

    if auth.creator and org is not None and namespace is not None:
        await _check_delegated(
            auth, required_role, org, namespace, known_grant, grants, member_write=member_write
        )
        return

    # Restricted reads retain their safety guards before repository admission.
    if org is not None and namespace is not None and await may_be_restricted(org, namespace):
        await _check_restricted(
            auth,
            required_role,
            org,
            namespace,
            grants,
            allow_repository_read=allow_repository_read,
        )
        return

    if (
        org is not None
        and namespace is not None
        and await _standard_code_read(
            auth, required_role, org, namespace, allow_repository_read=allow_repository_read
        )
    ):
        return

    # A claim on a namespace where the subject holds a grant row is capped at
    # that grant, so a revoked or lowered grant ends every older token's claim.
    cap = None if org is None or namespace is None else await claim_cap(auth, org, namespace)
    capped = cap is not None

    # Scoped token (carries an `ns_roles` map): the per-namespace role is
    # AUTHORITATIVE and was capped to the minter's live grant at mint, so it
    # cannot over-grant (this closes the flat-role write-escalation). For a
    # namespace-scoped op we authorize purely against effective_role and do
    # NOT fall through to grant lookup — the token was deliberately scoped
    # (and possibly downgraded), so it is its own ceiling. Non-namespace
    # (org-level) ops fall through to the flat-role check below.
    if auth.has_ns_roles() and org is not None and namespace is not None:
        role = _scoped_role(auth, required_role, org, namespace, cap=cap)
        if role is not None and role.value >= required_role.value:
            return
        if not _code_namespace_read(required_role, org, namespace):
            raise _scoped_refusal(
                auth, required_role, org, namespace, role, cap=cap, member_write=member_write
            )

    covered, registry_unread = (
        await _claim_or_platform_coverage(auth, required_role, org, namespace, cap, known_grant)
        if org is not None and namespace is not None
        else (False, False)
    )

    if auth.has_role(required_role) and (covered or namespace is None):
        scope_org = auth.org if org is None else org
        if (
            namespace is None
            and required_role is Role.ORG_ADMIN
            and not org_admin_of(auth, scope_org)
        ):
            raise _refusal(_not_org_admin_of(auth, scope_org), wielding_admits(auth), auth)
        return

    # Grants are per-namespace; with no (org, namespace) to bind one to,
    # surface the original failure.
    if org is None or namespace is None:
        if not auth.has_role(required_role):
            wielded = [r.name for r in auth.wielded_roles]
            how = f"; {ORG_ADMIN_HOW}" if required_role is Role.ORG_ADMIN else ""
            raise _refusal(
                f"role {required_role.name} required; principal has {wielded}{how}",
                wielding_admits(auth),
                auth,
            )
        # A namespace with no org: there is no pair to name.
        where = quoted_name(namespace)
        raise PermissionError(f"principal {quoted_name(auth.subject)} cannot access {where}")

    # A caller that already read the principal's
    # grants this request (a listing over many namespaces) hands the answer
    # in — `None` included — instead of paying one grants read per namespace.
    grant_role = await _grant_role(auth, org, namespace, cap, known_grant)
    if grant_role is not None and grant_role.value >= required_role.value:
        return
    if registry_unread:
        # Only platform authority could admit it, and the read it needs has no cache: a
        # retry, as for a grant map past its stale window, so a default pick or a listing
        # never passes the namespace over as refused.
        from server.core.errors import BackendUnavailableError

        raise BackendUnavailableError(
            "the repository registry could not be read", operation="code_repos"
        )

    raise _claims_refusal(
        auth,
        required_role,
        org,
        namespace,
        grant_role,
        capped=capped,
        covered=covered,
        member_write=member_write,
    )


async def check_preamble(
    auth: AuthorizationClaims | None,
    required_role: Role,
    org: str | None,
    namespace: str | None,
) -> None:
    """The checks that precede every role decision, the working rule's included: a
    reserved or over-long name refuses any caller, auth off too; then the token, the org
    it may act in and the cell that holds it, and a delegated token's creator account."""
    from server.auth.jwt import AuthorizationClaims  # circular import sidestep

    # A mirror, a code store or a derived shadow opens to no token, with auth off too: only
    # Loom's own workers and writers reach one.
    if namespace is not None and is_reserved_name(namespace):
        raise PermissionError(RESERVED_REFUSED)
    # Nor does a name past its bound (`sent_name_refusal`), for any caller: this is the one
    # check a route outside the op registry and a handler that authorizes a namespace
    # itself both reach, before tenancy, a grant or the restricted set is read by the name.
    if org is not None and (reason := sent_name_refusal("org", org)):
        raise PermissionError(reason)
    if namespace is not None and (reason := sent_name_refusal("namespace", namespace)):
        raise PermissionError(reason)
    if auth is None:
        return

    if not isinstance(auth, AuthorizationClaims):  # defensive
        raise PermissionError("invalid auth principal")

    # A cell serves only the orgs it holds: the routes outside the op registry
    # authorize here (the op gate checked before it got this far).
    from server.auth import tenancy

    await tenancy.acted_for_and_held(org, auth)

    if auth.creator:
        await _check_creator(auth, required_role, org, namespace)


def _denied_message(auth: AuthorizationClaims, org: str, namespace: str) -> str:
    """The generic refusal's words, which say nothing of why."""
    return f"principal {quoted_name(auth.subject)} cannot access {quoted_scope(org, namespace)}"


def _creator_named(auth: AuthorizationClaims) -> str:
    """The account a delegated token reads the live grants of, as its refusals name it. A
    `ceiling_bound` token (a strict bot's call for a person, and the tokens that call mints)
    was not created by that account, so it is named as the account the token acts for."""
    if auth.ceiling_bound:
        return "the account this token acts for"
    return "the account that created this token"


def _uncovered_message(auth: AuthorizationClaims, org: str, namespace: str) -> str:
    """The refusal's words where neither the claim nor a grant reaches (org, namespace)."""
    return f"{_denied_message(auth, org, namespace)} (JWT namespaces + no grant)"


def _unnamed_message(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str
) -> str:
    """The words the gate refuses a namespace in that the token's claim does not name and
    that has no repository entry or grant row, which is how a name that does not exist is
    refused: a delegated token's generic refusal (`_check_delegated`), a scoped token's
    role refusal (`_scoped_refusal`), else the uncovered claim's (`_claims_refusal`), with
    no join hint. The restricted gate, and `_claims_refusal` on a closed repository, refuse
    a token whose claim does not cover its namespace in them, so for that token the message
    does not tell the two apart. The words are those of a name the claim does not hold even
    where it does (a grants-only bot's read, `missing_namespace_message`), so they never
    say what the claim holds there."""
    if auth.creator:
        return _denied_message(auth, org, namespace)
    if auth.has_ns_roles():
        return _scoped_words(required_role, org, namespace, None)
    return _uncovered_message(auth, org, namespace)


def missing_namespace_message(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str | None
) -> str:
    """The words the gate refuses `namespace` in when it does not exist (`_unnamed_message`),
    and with none named its generic refusal of the org: what a grants-only bot's read is
    told (`bot_flags.refusal`), so a namespace it holds reads as a missing one."""
    if namespace:
        return _unnamed_message(auth, required_role, org, namespace)
    return _denied_message(auth, org, "*")


def _claims_refusal(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    grant_role: Role | None,
    *,
    capped: bool,
    covered: bool,
    member_write: bool,
) -> PermissionError:
    """The refusal of a claim on (org, namespace) that no grant admits (a scoped token's only
    on a repository read): `grant_role` is the live grant held there, `capped` whether a
    grant row caps the claim and `covered` whether the claim or platform authority covers
    the namespace."""
    # Be specific so the failing gate is visible to debug clients. A caller holding a grant
    # there is a member already, so these refusals do not tell them to join: their remedy is
    # a raised grant, which an admin gives directly or by approving their request for it.
    # A reader's join admits a read, and a member's own write the token itself may make there
    # (`member_writes` checks `write_ceiling`); any other call needs a maintainer's grant.
    from server.auth.delegation import write_ceiling

    is_read = required_role.value <= Role.VIEWER.value
    reader = is_read or (member_write and write_ceiling(auth, org, namespace) is not None)
    join = _access_hint(auth, org, namespace, reader=reader)
    # The note offers the role wielded, so it goes only where that admits the call: on a
    # repository at writer or above, the hint names the remedy instead. This refusal tells
    # a repository by its hint, but for a closed one, which has none (only the note tells
    # it then: `security.md`), and a restricted namespace went to its own gate.
    noted = wielding_admits(
        auth, required_role, org, namespace, covered=covered, known=True, restricted=False
    )
    if capped:
        # The grant step above admits on the grant alone, so raising it is one remedy;
        # platform reach, which needs the role wielded (the note), is the other. A scoped
        # token reaches here only on a repository read (`_code_namespace_read`) with no live
        # grant, where the hint names that grant.
        raise_grant = "" if auth.has_ns_roles() else f" {_RAISE_GRANT}"
        return _refused(
            f"{_capped_message(org, namespace, required_role)}{raise_grant}",
            org,
            namespace,
            hint=join if grant_role is None else "",
            noted=noted,
            auth=auth,
        )
    if grant_role is not None:
        # The grant can be a service account's inheriting creator's: the text says what a
        # grant gives, not whose it is, so building it reads nothing. Beside a `*` claim too:
        # raising the grant admits the call, where a token minted naming the namespace is
        # capped at the subject's own grant there.
        return _refusal(
            f"principal {quoted_name(auth.subject)} has {grant_role.name} on "
            f"{quoted_scope(org, namespace)} through a grant, which does not allow "
            f"{required_role.name}. {_RAISE_GRANT}",
            noted,
            auth,
        )
    if not covered:
        # As `namespace.join` and `code.repos` answer it: as a name that does not exist.
        if _closed_repository(org, namespace):
            return _refusal(_unnamed_message(auth, required_role, org, namespace), noted, auth)
        # An end user's grant comes from an admin: the join ops are not open to it.
        return _refused(
            _uncovered_message(auth, org, namespace),
            org,
            namespace,
            hint="" if principal_id(auth.subject, USER) else join,
            noted=noted,
            auth=auth,
        )
    # No live grant is held here, and a claim that names the namespace has no row there (`cap`
    # is None). A `*` claim's subject may hold a pending request or a revoked grant there,
    # which caps a token minted naming it at no access.
    capped_mint = (
        ""
        if names_namespace(auth, org, namespace)
        else ", which holds nothing while its subject has a pending request or a revoked "
        "grant there"
    )
    return _refused(
        f"role {required_role.name} required; "
        f"principal has {[r.name for r in auth.wielded_roles]} "
        f"(no per-namespace grant elevates). To hold it: a grant from an admin of "
        f"{quoted_scope(org, namespace)}, or a token minted with {required_role.name} on it"
        f"{capped_mint}.",
        org,
        namespace,
        hint=join,
        noted=noted,
        auth=auth,
    )


def _check_scoped_without_target(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str | None,
    deployment_scoped: bool,
    row_scoped: bool,
) -> None:
    """A scoped token on an op that names no (org, namespace): admitted on its
    best role anywhere for a row- or deployment-scoped op, else 400."""
    # Both admissions gate on the token's best role anywhere; the org the op
    # reads must still be the token's own.
    if (row_scoped or deployment_scoped) and org is not None and auth.org not in ("*", org):
        raise PermissionError(
            f"scoped token of org {quoted_name(auth.org)} cannot act in org {quoted_name(org)}"
        )
    if deployment_scoped or row_scoped:
        best = auth.best_ns_role()
        if best is not None and best.value >= required_role.value:
            return
        raise PermissionError(
            f"scoped token: {required_role.name} required on a namespace of the org; "
            f"token's best namespace role is {best.name if best else 'none'}"
        )
    from server.core.errors import IdentityIncompleteError

    raise IdentityIncompleteError(
        "scoped token requires org and namespace in the request body "
        "(the token's authority is per-namespace and cannot be applied "
        "without knowing which namespace the request targets)"
    )


async def _grant_role(
    auth: AuthorizationClaims,
    org: str,
    namespace: str,
    cap: int | None,
    known_grant: Role | None | _Unknown,
) -> Role | None:
    """The grant the subject holds there. Where its claim is capped, the cap's
    read decides for the subject itself: it covers every spelling consistently,
    and no second read of its own grants may loosen it. A service account with
    none live there still reads through its creator, as the listings do."""
    if cap is not None:
        role = rank_role(cap)
        if role is None:
            from server.auth.service_accounts import inheriting_creator

            creator = await inheriting_creator(org, auth.subject)
            if creator is not None:
                role = await grant_role_for(org, namespace, creator)
        return role
    if known_grant is not _UNKNOWN_GRANT:
        return known_grant
    return await _lookup_grant(org, namespace, auth.subject)


async def _check_creator(
    auth: AuthorizationClaims, required_role: Role, org: str | None, namespace: str | None
) -> None:
    """A delegated token stops when its creator's account is disabled. An op
    with no namespace has no grant to recheck, so a write there needs the
    creator to hold that role on some namespace of the org."""
    from server.auth.delegation import creator_account_active, creator_best_grant

    account_org = org or auth.org
    await _check_provisioning(auth, account_org)
    if not await creator_account_active(account_org, auth.creator):
        raise PermissionError(f"{_creator_named(auth)} is not active in {quoted_name(account_org)}")
    if namespace is None and required_role.value >= Role.WRITER.value:
        best = await creator_best_grant(account_org, auth.creator)
        if best is None or best.value < required_role.value:
            raise PermissionError(
                f"role {required_role.name} required; {_creator_named(auth)} holds "
                f"{best.name if best else 'no grant'} in {quoted_name(account_org)}"
            )


async def lists_as_flat_admin(auth: AuthorizationClaims, org: str) -> bool:
    """Whether a listing counts `auth` a flat admin of `org`, shown what only an admin may
    find there (a closed namespace, the adopt path): a flat role of admin or above and, on
    a delegated token, a creator who holds an admin grant on some namespace of the org,
    the cap `_check_creator` puts on an op that names none, so a token whose creator
    administers nothing there lists nothing an admin would."""
    if not auth.has_role(Role.ADMIN):
        return False
    if not auth.creator:
        return True
    from server.auth.delegation import creator_best_grant

    best = await creator_best_grant(org or auth.org, auth.creator)
    return best is not None and best.value >= Role.ADMIN.value


async def _check_delegated(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    known_grant: Role | None | _Unknown = _UNKNOWN_GRANT,
    grants: GrantMap | None = None,
    *,
    member_write: bool = False,
) -> None:
    """The namespace gate for a delegated token (it carries `creator`). Its
    own claim is the ceiling and its creator's live grant must also reach the
    role, so the token never outlasts or outgrows what the creator holds now.
    The subject's own grants do not widen it. A restricted namespace also
    needs its two-factor check; an org-readable code namespace is read by
    anyone in the org; on any other code namespace the creator's grant alone
    admits a read (the join is the read). A `ceiling_bound` token reads code within
    its claim too: an org-readable repository inside it with no grant, any other with
    the creator's grant, and its refusals carry no join hint, so a repository outside
    its reach answers as a missing one. `_check_creator` has checked the
    org. `known_grant` is the creator's grant and `grants` the subject's map, when
    the caller already read them. `member_write` as for `check_authorized`."""
    from server.auth.delegation import ceiling_role

    async def _grant() -> Role | None:
        if known_grant is not _UNKNOWN_GRANT:
            return known_grant
        return await creator_grant(org, namespace, auth.creator)

    def denied() -> str:
        # Built where it is raised, so an admitted call does not build it.
        return _denied_message(auth, org, namespace)

    is_read = required_role.value <= Role.VIEWER.value
    restricted = await may_be_restricted(org, namespace)
    if restricted:
        await _check_restricted(auth, required_role, org, namespace, grants)
    elif is_read and auth.org == org and await is_org_readable_code_namespace(org, namespace):
        if auth.ceiling_bound and ceiling_role(auth, org, namespace) is None:
            raise PermissionError(denied())
        return
    elif auth.ceiling_bound or not (is_read and _is_code_namespace(org, namespace)):
        ceiling = ceiling_role(auth, org, namespace, write=not is_read)
        if ceiling is None or ceiling.value < required_role.value:
            # The member rule admits a member's own write at any ceiling that reaches the
            # repository (`member_writes`), so the creator's join is the remedy where it would
            # admit the write, but for a ceiling-bound token, whose refusals carry no join
            # hint. The repository and grant checks only spare reads.
            if (
                member_write
                and not auth.ceiling_bound
                and ceiling is not None
                and _is_code_namespace(org, namespace)
                and await _for_wording(_grant()) is None
                and await _for_wording(_creator_join_admits_member(auth, org, namespace))
            ):
                raise _refused(
                    denied(),
                    org,
                    namespace,
                    hint=_access_hint(auth, org, namespace, reader=True),
                    auth=auth,
                )
            raise PermissionError(denied())
    grant = await _grant()
    if grant is not None and grant.value >= required_role.value:
        return
    # A restricted namespace's refusal stays generic, and so does a ceiling-bound
    # token's: the creator's join would not show it a namespace outside its claim.
    if restricted or (grant is None and auth.ceiling_bound):
        raise PermissionError(denied())
    if grant is None:
        # The token is admitted through its creator's grant, so the creator is who joins: as
        # a reader where that admits the call (a read, or a member's write the member rule
        # admits once the creator joins), else as a maintainer.
        reader = is_read or (
            member_write
            and _is_code_namespace(org, namespace)
            and await _for_wording(_creator_join_admits_member(auth, org, namespace))
        )
        raise _refused(
            denied(),
            org,
            namespace,
            hint=_access_hint(auth, org, namespace, reader=reader),
            auth=auth,
        )
    # The creator is a member already: raising their grant is the remedy.
    raise PermissionError(
        f"{_creator_named(auth)} holds {grant.name} on "
        f"{quoted_scope(org, namespace)}, which does not allow {required_role.name}. "
        f"{_RAISE_GRANT}"
    )


def delegated_role(
    auth: AuthorizationClaims,
    org: str,
    namespace: str,
    *,
    creator: Role | None,
    own: Role | None,
    restricted: bool,
) -> Role | None:
    """The highest role `_check_delegated` admits the delegated token `auth` at on
    `namespace`, for a listing that read the grants itself: the creator's live grant
    (`creator`), at most the token's own claim (`delegation.ceiling_role`). A code
    namespace's read (`_is_code_namespace`) needs the creator's grant alone; any other
    read, the claim's read ceiling; writer and admin, its write ceiling too. On a
    restricted namespace, which `LOOM_RESTRICTED_SERVE=false` closes to everyone, the claim
    must also be of the namespace's org and name it, the token's own direct grant (`own`)
    reach the role, and the role be `writer` at most (`_check_restricted`,
    `restricted_own_role`); nowhere else does the token's own grant count. A
    `ceiling_bound` token's code read needs the claim's read ceiling too. An org-readable
    repository's read, which needs no grant, is the listing's to show, and the listing's
    gate refuses it outside a `ceiling_bound` token's claim."""
    from server.auth.delegation import ceiling_role

    if restricted and not settings.restricted_serve:
        return None
    role = creator
    if restricted:
        named = auth.org == org and names_namespace(auth, org, namespace)
        role = min(creator, own) if creator is not None and own is not None and named else None
        role = restricted_own_role(auth, role)
    if role is None:
        return None
    if ceiling_role(auth, org, namespace) is None and (
        restricted or auth.ceiling_bound or not _is_code_namespace(org, namespace)
    ):
        return None
    write = ceiling_role(auth, org, namespace, write=True)
    if role == Role.VIEWER or write is None:
        return Role.VIEWER
    return min(role, write)


async def _for_wording[T](read: Awaitable[T]) -> T:
    """A read only a refusal's wording makes: its failure leaves the refusal as verified as
    the decision made it (`fail_closed.unreadable`)."""
    was = unreadable()
    try:
        return await read
    finally:
        if not was:
            reset()


async def _creator_join_admits_member(auth: AuthorizationClaims, org: str, namespace: str) -> bool:
    """Whether the member rule's grant read for this delegated token's subject
    (`_lookup_grant`) passes once its creator joins `namespace`: the subject is the
    creator, inherits the creator's grants, or holds a grant there (its own or one it
    inherits). A service account made with another service account's token reads through
    that account's grants where it inherits, not the token's creator's. Only a refusal's
    wording reads it, so `member_writes` reading the subject's grant again on that path
    costs one more read."""
    from server.auth.service_accounts import inheriting_creator

    if auth.subject == auth.creator:
        return True
    if await inheriting_creator(org, auth.subject) == auth.creator:
        return True
    return await _lookup_grant(org, namespace, auth.subject) is not None


async def creator_grant(org: str, namespace: str, creator: str) -> Role | None:
    """`grant_role_for` for a delegated token's creator, read once per request."""
    from server.auth.context import creator_grant_memo

    memo = creator_grant_memo.get()
    key = (org, namespace, creator)
    if memo is not None and key in memo:
        return memo[key]
    role = await grant_role_for(org, namespace, creator)
    if memo is not None and not unreadable():  # a failed read is retried, not remembered
        memo[key] = role
    return role


async def may_be_restricted(org: str, namespace: str) -> bool:
    """A directory that cannot be read denies: the caller
    treats True as "run the restricted check", and the restricted check
    itself re-raises the outage as a refusal. A derived shadow is restricted: its rows
    came from reads its target's readers need not hold."""
    if naming.is_shadow(namespace):
        return True
    try:
        return await directory().is_restricted(org, namespace)
    except ClassificationUnavailable:
        note_unreadable()
        return True


def names_namespace(auth: AuthorizationClaims, org: str, namespace: str) -> bool:
    """True when the token names `namespace` literally — in its `namespaces`
    claim or its `ns_roles` map. A wildcard (`*`) never counts: a restricted
    namespace must be asked for by name at mint time."""
    if auth.org not in ("*", org):
        return False
    if namespace in auth.namespaces:
        return True
    return any(ns == namespace for ns, _role in auth.ns_roles)


async def naming_predicate(auth: AuthorizationClaims, org: str) -> Callable[[str, str], bool]:
    """A predicate over (org, namespace): `names_namespace`, and for a person's own sign-in
    of `org` also each namespace there its subject holds a live grant on, which the
    restricted gate counts as named (`_sign_in_grant`). For a refusal that names a
    restricted or closed namespace only to a caller that knows it. A grant map that cannot
    be read leaves the claim's names alone: it only offers names."""
    held: GrantMap | None = None
    if auth.own_sign_in and auth.org == org:
        held = await _for_wording(_cached_grants(org, auth.subject))

    def named(at: str, namespace: str) -> bool:
        if names_namespace(auth, at, namespace):
            return True
        return held is not None and at == org and bool(held.rank(namespace))

    return named


def _scoped_role(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str, *, cap: int | None
) -> Role | None:
    """The role a scoped token holds on (org, namespace) for this op: its own,
    capped at the subject's live grant where it holds one. None for a write
    outside its `ns_write` claim (inherited by a delegated child)."""
    if (
        required_role.value >= Role.WRITER.value
        and auth.write_namespaces
        and not auth.can_write(org, namespace)
    ):
        return None
    role = auth.effective_role(org, namespace)
    if role is not None and cap is not None:
        live = rank_role(cap)
        role = None if live is None else min(role, live)
    return role


async def _standard_code_read(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    *,
    allow_repository_read: bool,
) -> bool:
    """Read exceptions for code after restricted safety guards have run.

    Platform authority reads every repository. Org-readable entries also admit
    the org's authenticated principals with their existing tokens. A service's
    end user is no member of its org's code. Directory visibility affects joining,
    never reading. Writes keep the ordinary claim and grant checks.
    """
    if allow_repository_read and _platform_repository_read(auth, required_role, org, namespace):
        return True
    return (
        required_role.value <= Role.VIEWER.value
        and (auth.org == org or auth.has_role(Role.PLATFORM_ADMIN))
        and not principal_id(auth.subject, USER)
        and await is_org_readable_code_namespace(org, namespace)
    )


def _platform_repository_read(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str
) -> bool:
    """Repository read authority, independent of claims and membership. The
    caller checks tenancy and restricted safety guards before admitting it."""
    return auth.has_role(Role.PLATFORM_ADMIN) and _repository_read(required_role, org, namespace)


def _repository_read(required_role: Role, org: str, namespace: str) -> bool:
    """Whether platform repository read authority reaches this read at all."""
    return not is_reserved_name(namespace) and _code_namespace_read(required_role, org, namespace)


async def _claim_or_platform_coverage(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    cap: int | None,
    known_grant: Role | None | _Unknown,
) -> tuple[bool, bool]:
    """Whether the token's claim, or else its own platform or org admin authority, covers
    (org, namespace) at `required_role`, and whether the registry that authority needed went
    unread: the grant may still admit the call, else the gate answers a retry. Reads
    check the readable set; writes (WRITER+) check the narrower writable set, so a token
    can read an inherited parent namespace without being able to write into it (absent
    a writer grant)."""
    covered = (
        auth.can_write(org, namespace)
        if required_role.value >= Role.WRITER.value
        else auth.can_access(org, namespace)
    )
    if cap is not None:
        live = rank_role(cap)
        covered = covered and live is not None and live >= required_role
    # Platform or org admin authority covers what the claim does not: no grant caps it, as
    # none caps `*`. A known grant that admits the call at the grant step leaves it unasked.
    if covered or _grant_admits(cap, known_grant, required_role):
        return covered, False
    try:
        return await _platform_covers(auth, required_role, org, namespace), False
    except ClassificationUnavailable:
        return False, True


def _grant_admits(cap: int | None, known_grant: Role | None | _Unknown, role: Role) -> bool:
    """Whether the grant a caller handed in admits `role` at the grant step: one the
    claim's cap does not override (`_grant_role`)."""
    return cap is None and isinstance(known_grant, Role) and known_grant >= role


def platform_reach(auth: AuthorizationClaims, org: str) -> bool:
    """Whether own platform authority can admit `auth` in `org` where its claim does not
    (`_platform_covers`): a token that wields platform_admin
    (`AuthorizationClaims.wielded_roles`), in a tenant org (not blank, `-` or `*`). At
    writer or above, the token's `ns_write` claim still bounds that authority."""
    return org not in ORG_FREE and auth.has_role(Role.PLATFORM_ADMIN)


def org_reach(auth: AuthorizationClaims, org: str) -> bool:
    """Whether an org admin's own authority can admit `auth` in `org` where its claim does
    not (`_platform_covers`): a token of `org` itself (never `*` or another org) that holds
    org_admin (or counts platform_admin as org_admin on an org host) and that its principal
    uses itself (`AuthorizationClaims.principal_own`): never a scoped or delegated token, a
    subject acted for, or a third-party client's session. It covers what platform reach
    covers, in that one org."""
    return (
        org not in ORG_FREE
        and auth.org == org
        and auth.has_role(Role.ORG_ADMIN)
        and auth.principal_own
    )


def _not_org_admin_of(auth: AuthorizationClaims, org: str) -> str:
    """Why `auth`, which holds org_admin, administers none of `org`'s ops that name no
    namespace (`org_admin_of`): a token of `*` administers no org, and one of another org
    administers that org alone."""
    if auth.org in ORG_FREE:
        why = f"a token of org {quoted_name(auth.org)} administers no org"
        if org in ORG_FREE:
            return f"{why}: use a token of the org you administer"
        return (
            f"an org admin of org {quoted_name(org)} required; {why}: use a token of org "
            f"{quoted_name(org)}"
        )
    return (
        f"an org admin of org {quoted_name(org)} required; principal "
        f"{quoted_name(auth.subject)} holds the role on a token of org {quoted_name(auth.org)}"
    )


def org_admin_of(auth: AuthorizationClaims, org: str) -> bool:
    """Whether `auth` holds an org admin's authority over the ops of `org` that name no
    namespace: a token that wields platform_admin, or a token of `org` itself that holds
    org_admin (or counts platform_admin as org_admin on an org host) and may act in it
    (`may_act_in_org`). A token of `*` is the org admin of no org: an org admin administers
    its own org, and only a platform admin spans orgs. Unlike `org_reach`, a token its
    principal does not use itself keeps this authority."""
    if auth.has_role(Role.PLATFORM_ADMIN):
        return True
    return (
        org not in ORG_FREE
        and auth.org == org
        and auth.has_role(Role.ORG_ADMIN)
        and may_act_in_org(auth, org)
    )


def own_reach(auth: AuthorizationClaims, org: str) -> bool:
    """Whether own platform or org admin authority reaches past `auth`'s claim in `org`."""
    return platform_reach(auth, org) or org_reach(auth, org)


def holds_org_admin(auth: AuthorizationClaims, org: str) -> bool:
    """Whether `auth` is an org admin's own token of `org` (`org_reach`) that holds the
    org_admin role itself. `has_role` ranks platform_admin above org_admin, so `org_reach`
    alone would let a platform admin's token of the org administer its access."""
    return Role.ORG_ADMIN in auth.roles and org_reach(auth, org)


async def _administers_access(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str
) -> bool:
    """Whether an op that administers access (`Operation.administers_access`) passes on
    (org, namespace) for `auth` as an org admin's own token of `org` (`holds_org_admin`):
    on every namespace of the org but a personal collection, which is its owner's alone,
    and a `col-` name no collection holds, and at writer or above only inside the token's
    `ns_write` claim where it has one. The namespace's classification is read first, as
    the restricted gate reads it: the access audit row of a restricted namespace is
    written from it (`is_restricted_cached`), so one that cannot be read admits nothing
    here and the restricted gate refuses the call."""
    if not holds_org_admin(auth, org) or sharing.is_personal(namespace):
        return False
    if not _reach_covers(auth, required_role, org, namespace, repository=False):
        return False
    if sharing.is_collection(namespace):
        # A name deleted or never created gets no grant row. A tree that cannot be read
        # admits nothing here, and the collection gate answers its own read.
        try:
            return namespace in (await sharing.tree(org)).parent
        except Exception:  # noqa: BLE001 — sharing.check reads the tree again and decides
            return False
    try:
        # Fills the snapshot the access audit row reads; the answer itself is not needed.
        await directory().is_restricted(org, namespace)
    except ClassificationUnavailable:
        return False
    return True


def _reach_covers(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str, *, repository: bool
) -> bool:
    """The shape of platform reach, whether a token wielding platform_admin covers (org,
    namespace) at `required_role`: any namespace of a tenant org (not blank, `-` or `*`)
    but a `repository`, and at writer or above only inside the token's `ns_write` claim
    where it has one. `_platform_covers` asks it with the registry's answer for
    `repository`, a refusal's note (`wielding_admits`) with the repository config's."""
    if org in ORG_FREE or repository:
        return False
    return (
        required_role.value < Role.WRITER.value
        or not auth.write_namespaces
        or auth.can_write(org, namespace)
    )


async def _platform_covers(
    auth: AuthorizationClaims, required_role: Role, org: str, namespace: str
) -> bool:
    """Whether own platform authority covers (org, namespace), as a `*` claim covers its
    own org's: any namespace of a tenant org but a repository, which keeps the read-only
    authority of `_platform_repository_read`. An org admin's own authority covers its own
    org the same way (`org_reach`). The gate asks it after reserved names, collections,
    delegated tokens and restricted namespaces have gone to their own checks.

    For a platform admin's viewer check, a repository is a configured or snapshot entry
    (`code_entry`): it reads every repository anyway, and the read check of a member write
    (`member_writes`) stays the grant's. At writer or above (a write, or a read's admin
    check), a check outside the token's `ns_write` claim is not covered, and the registry
    row is read at the call (inside `directory.repositories_read_once`, read for the whole
    org at the scope's first check in it); so is it for an org admin's viewer check, which
    nothing else keeps from a repository the snapshot does not hold yet. For an org admin
    a registry row is a repository whether or not code self-service is on. When that
    registry read fails it raises `ClassificationUnavailable`, which the gate answers with
    a 503 unless a grant admits the call. A blank, `-` or `*` org is no tenant. Only a
    token that wields the role holds this authority (`platform_reach`), or one of `org`
    holding org_admin that its principal uses itself (`org_reach`)."""
    if not own_reach(auth, org):
        return False
    if required_role.value < Role.WRITER.value and platform_reach(auth, org):
        repository = _is_code_namespace(org, namespace)
    elif _reach_covers(auth, required_role, org, namespace, repository=False):
        # Read only where it decides; for an org admin, with code self-service off too.
        repository = await directory().is_repository(
            org, namespace, self_service_off_too=not platform_reach(auth, org)
        )
    else:
        return False
    return _reach_covers(auth, required_role, org, namespace, repository=repository)


def _code_namespace_read(required_role: Role, org: str, namespace: str) -> bool:
    """A read of a configured code namespace, which a scoped token leaves to
    the grant check. On a repository the join IS the read: a code index is
    read-only reference data a maintainer admits people to by grant, so a
    reader grant (the subject's own, or the creator's for a service account)
    widens reads there and nothing else. Without it, every agent token minted
    before a person joined a repository would need a re-mint to follow them."""
    return required_role.value <= Role.VIEWER.value and _is_code_namespace(org, namespace)


def _scoped_refusal(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    held: Role | None,
    *,
    cap: int | None,
    member_write: bool,
) -> PermissionError:
    """The refusal of a scoped token whose role `held` there (capped at its subject's
    grant row, `cap`) is below `required_role`."""
    own = _scoped_role(auth, required_role, org, namespace, cap=None)
    if member_write and own is not None and _is_code_namespace(org, namespace):
        # A grant admits a member's own write on a repository (`member_writes`); the hint goes
        # only to a token whose own write claim reaches it. Under a grant row there, a token
        # minted anew is capped as this one is, so only the grant is named.
        minted = (
            f" To hold it: a token minted with {required_role.name} on that namespace."
            if cap is None
            else ""
        )
        return _refused(
            f"scoped token: {required_role.name} required on {quoted_scope(org, namespace)}; "
            f"token grants {held.name if held else 'no access'} there.{minted}",
            org,
            namespace,
            hint=_access_hint(auth, org, namespace, reader=True),
            auth=auth,
        )
    live = rank_role(cap) if cap is not None else None
    if cap is not None and own is not None and (live is None or live < required_role):
        # The grant is below the role or not live, and the token's own role may be below it
        # too: raising one alone admits nothing while the other stays below. A grant helps
        # only with no live grant there and a token whose own role reaches the op. Where
        # the grant allows the role, the token's own role is what refuses (the text below).
        return _refused(
            f"{_capped_message(org, namespace, required_role)} To hold it, the grant held "
            f"there and the token's own role must both allow {required_role.name}.",
            org,
            namespace,
            # Reached on a repository above viewer only (`_code_namespace_read`), and not for a
            # member's write, which the branch above takes.
            hint=_access_hint(auth, org, namespace, reader=False)
            if live is None and own.value >= required_role.value
            else "",
            auth=auth,
        )
    if own is None and auth.effective_role(org, namespace) is not None:
        member_repo = member_write and _is_code_namespace(org, namespace)
        return _write_claim_refusal(required_role, org, namespace, cap, member_repo=member_repo)
    return PermissionError(_scoped_words(required_role, org, namespace, own))


def _scoped_words(required_role: Role, org: str, namespace: str, own: Role | None) -> str:
    """A scoped token's refusal where its own role there, `own` (None: none), is below the
    op's. A grant never lifts a scoped token above its own role, and nor does a join, so
    the refusal offers neither. A token minted anew is capped at the subject's grant there,
    which a token that does not name the namespace never reads."""
    capped = " (capped at any grant its subject holds there)" if own is None else ""
    return (
        f"scoped token: {required_role.name} required on {quoted_scope(org, namespace)}; "
        f"token grants {own.name if own else 'no access'} there. To hold it: a token minted with "
        f"{required_role.name} on that namespace{capped}; a grant does not raise a scoped "
        "token."
    )


def _write_claim_refusal(
    required_role: Role, org: str, namespace: str, cap: int | None, *, member_repo: bool
) -> PermissionError:
    """A scoped token that names the namespace but whose write claim leaves it out. A
    token minted anew is capped at the subject's grant row there as this one is, so the
    remedy names the grant where it is below the role or not live; a member's write
    on a repository needs only a live one (`member_writes`). With a live one there, the
    caller of a member's write is a member, refused by `member_writes` itself."""
    role = required_role.name
    live = rank_role(cap) if cap is not None else None
    held = "no write there"
    if cap is None or (live is not None and live >= required_role):
        remedy = "; a grant does not raise a scoped token"
    elif live is None:
        held = "no access there: its subject's grant is not live"
        remedy = ", and a live grant" if member_repo else f", and a grant that allows {role}"
    else:
        remedy = f", and a grant that allows {role}"
    return PermissionError(
        f"scoped token: {role} required on {quoted_scope(org, namespace)}; token grants "
        f"{held}. To hold it: a token minted with {role} on that namespace and in its write "
        f"claim{remedy}."
    )


def _capped_message(org: str, namespace: str, required_role: Role) -> str:
    # No quote mark stands before the scope, so the ledger row's rule for quoted spans
    # (`event_args.bounded_error`) takes the scope whole.
    return (
        f"the reach of this token on {quoted_scope(org, namespace)} goes no further than "
        f"the grant held there, which does not allow {required_role.name}."
    )


async def claim_cap(auth: AuthorizationClaims, org: str, namespace: str) -> int | None:
    """The live grant rank this token's claim on `namespace` is capped at (0:
    none live), where the token names it and its subject holds a grant row
    there of any status. None where the subject never held one (an operator's
    `loom mint-token`): the claim stands as minted."""
    from server.core.grant_cache import grant_map

    if not names_namespace(auth, org, namespace):
        return None
    return (await grant_map(org, auth.subject)).rank(namespace)


async def live_claims(auth: AuthorizationClaims, org: str, namespaces: Iterable[str]) -> list[str]:
    """The named `namespaces` (no `*`), in order, that the claim still reaches:
    all but those capped at a grant that is no longer live."""
    return [ns for ns in namespaces if ns and ns != "*" and await claim_cap(auth, org, ns) != 0]


@marks_unverified
async def _check_restricted(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    grants: GrantMap | None = None,
    *,
    allow_repository_read: bool = True,
) -> None:
    """The two-factor gate for restricted namespaces. Raises PermissionError unless:

    1. the token belongs to `org` (no cross-org wildcard);
    2. the token names `namespace` (claim or ns_roles; no wildcard), or is its person's
       own sign-in (`own_sign_in`) whose subject holds a live direct grant there (on a
       soft-deleted namespace, at admin); a write also needs it in the token's
       `ns_write` set when it has one, which a sign-in never carries;
    3. the token's own role there — the scoped `ns_roles` entry, else the
       flat roles it wields (`wielded_roles`), at most `writer` on a delegated token
       (`restricted_own_role`) — reaches `required_role`;
    4. a live DIRECT grant for the token's subject reaches `required_role`
       (no service-account → creator inheritance).

    A token that wields platform_admin (`AuthorizationClaims.wielded_roles`) also admits
    repository viewer reads after the kill switch and classification check, within held
    orgs.
    A token whose claim does not cover the namespace is refused in the words a name that
    does not exist gets (`_unnamed_message`); one whose claim covers it (by name or `*`), or
    a sign-in whose subject holds a grant there, in the generic "cannot access" line, which
    says nothing of why. The message tells the first kind of token nothing about whether the
    namespace exists; the second is admitted to a name that does not exist, so for it the
    refusal itself does, and the note can. An org admin's own token (`holds_org_admin`),
    which administers access here, gets the generic words and, where it has one, the way in:
    a grant to itself where it holds none there (`ORG_ADMIN_GRANTS_ITSELF`), a higher one
    where the grant it holds is what refuses (`ORG_ADMIN_RAISES_GRANT`, or
    `ORG_ADMIN_RAISES_TO_ADMIN` for a sign-in on a soft-deleted namespace), or the tokens
    that reach a grant this one does not (`ORG_ADMIN_OTHER_TOKENS_REACH`). Where this token
    reaches its grant and the token itself refuses, the generic words stand alone.
    For a token that holds `platform_admin` without wielding it, the refusals a wielding
    token would pass are an `UnwieldedRefusal` (`wielding_admits`): a repository read,
    and the own-role factor where the direct grant reaches the role (`_wielding_passes`).
    So the note tells such a token whether a restricted namespace its claim does not name
    is a repository.
    `LOOM_RESTRICTED_SERVE=false` refuses everyone (kill switch: the plane
    keeps ingesting, nobody reads). `grants`: the subject's cached grant map,
    when the caller already holds it, in place of a read of its own.
    """
    # A token whose claim does not cover the namespace has not learned the name, and is
    # refused as a name that does not exist is (`_unnamed_message`). One it covers is never
    # refused on a name that does not exist, so those words would only misstate its cause.
    message = (
        _denied_message(auth, org, namespace)
        if auth.can_access(org, namespace)
        else _unnamed_message(auth, required_role, org, namespace)
    )
    org_admin = False  # set once the namespace's classification is read

    async def refused(passes: bool, way_in: str | None = None) -> PermissionError:
        # `passes`: the token, wielding the platform_admin it holds, would pass. An org
        # admin is told the way in: `way_in` where the refusing step decides it ("" for
        # none), else (None) what its grant map says, read only now, so an admitted call
        # reads nothing for the words.
        noted = wielding_admits(
            auth, required_role, org, namespace, covered=passes, restricted=True
        )
        if not org_admin:
            return _refusal(message, noted, auth)
        if way_in is None:
            way_in = await _org_admin_way_in(auth, org, namespace, grants)
        return _refusal(f"{message}: {way_in}" if way_in else message, noted, auth)

    if not settings.restricted_serve:
        raise await refused(False)
    try:
        await directory().is_restricted(org, namespace)
    except ClassificationUnavailable as e:
        note_unreadable()
        raise await refused(False) from e
    org_admin = holds_org_admin(auth, org)
    if org_admin:
        # An org admin administers access here (`_administers_access`), so it may tell the
        # namespace exists, and is told the way in.
        message = _denied_message(auth, org, namespace)
    repository_read = allow_repository_read and _repository_read(required_role, org, namespace)
    if repository_read and auth.has_role(Role.PLATFORM_ADMIN):
        from server.auth import tenancy

        # restricted_allows also calls this gate directly, outside check_authorized.
        await tenancy.ensure_held(org, auth)
        return
    passes = repository_read  # a token wielding the role it holds reads a repository here
    if auth.org != org:
        raise await refused(passes)

    named = names_namespace(auth, org, namespace)
    sign_in_grant: Role | None = None
    if not named:
        # A person's own sign-in counts as naming it where its live grant is, and as
        # writable there: a sign-in carries no write claim, so the grant decides a write as
        # it decides a read.
        sign_in_grant = await _sign_in_grant(auth, org, namespace, grants)
        if sign_in_grant is None:
            raise await refused(passes)
        if sign_in_grant.value < Role.ADMIN.value and await _may_be_deleted(org, namespace):
            # A soft-deleted namespace counts only for its admins, who decide whether it
            # comes back. One the directory cannot answer is not called deleted, and no way
            # in is named for it.
            raise await refused(passes, "" if unreadable() else ORG_ADMIN_RAISES_TO_ADMIN)
        if not org_admin:
            # The grant tells the person the name, so the generic words say nothing new.
            message = _denied_message(auth, org, namespace)
    elif required_role.value >= Role.WRITER.value and not auth.can_write(org, namespace):
        raise await refused(passes)
    own = auth.effective_role(org, namespace) if auth.has_ns_roles() else None
    if own is None and not auth.has_ns_roles():
        own = max(auth.wielded_roles, default=None)
    own = restricted_own_role(auth, own)
    if own is None or own.value < required_role.value:
        if await _wielding_passes(auth, required_role, org, namespace, grants):
            raise await refused(True)
        raise await refused(passes)
    grant = await _direct_grant(auth, org, namespace, grants) if named else sign_in_grant
    if grant is None or grant.value < required_role.value:
        raise await refused(passes, None if grant is None else ORG_ADMIN_RAISES_GRANT)


async def _direct_grant(
    auth: AuthorizationClaims, org: str, namespace: str, grants: GrantMap | None
) -> Role | None:
    """The live direct grant of the token's subject on (org, namespace): from `grants`, the
    cached grant map, when the caller holds it."""
    if grants is not None:
        return rank_role(grants.rank(namespace) or 0)
    return await grant_role_for(org, namespace, auth.subject)


async def _sign_in_grant(
    auth: AuthorizationClaims, org: str, namespace: str, grants: GrantMap | None
) -> Role | None:
    """The live direct grant by which a person's own sign-in reaches a restricted namespace
    its claim does not name: the sign-in counts as naming it, so a grant made after the
    sign-in counts too. None for any other token and for no grant. The gate then refuses one
    below admin on a soft-deleted namespace."""
    if not auth.own_sign_in:
        return None
    # The subject's grant map says where it holds a live grant at all, so a fan-out over the
    # org's restricted namespaces reads nothing where it holds none. Where the caller passed
    # no map, the grant itself is then read as for a token that names it.
    held = grants if grants is not None else await _cached_grants(org, auth.subject)
    if held is None or not held.rank(namespace):
        return None
    return await _direct_grant(auth, org, namespace, grants)


async def _org_admin_way_in(
    auth: AuthorizationClaims, org: str, namespace: str, grants: GrantMap | None
) -> str | None:
    """The way in the restricted gate names to an org admin's own token it refuses where the
    refusing step leaves it to the grant map: a grant of its own where its subject holds
    none there, or, where it holds one this token does not reach, the tokens that do (its
    sign-in, or a token that names the namespace). None where this token reaches the grant,
    so the token, not the grant, refused. A map that cannot be read names the first."""
    from server.core.errors import BACKEND_NOT_NOW

    held = grants
    if held is None:
        try:
            held = await _for_wording(_cached_grants(org, auth.subject))
        except BACKEND_NOT_NOW:
            pass  # only the words read it: the refusal stands as decided
    if held is None or not held.rank(namespace):
        return ORG_ADMIN_GRANTS_ITSELF
    if auth.own_sign_in or names_namespace(auth, org, namespace):
        return None
    return ORG_ADMIN_OTHER_TOKENS_REACH


async def _cached_grants(org: str, subject: str) -> GrantMap | None:
    """The subject's cached grant map; None, noted, where it cannot be read."""
    from server.core.errors import BackendUnavailableError
    from server.core.grant_cache import grant_map

    try:
        return await grant_map(org, subject)
    except BackendUnavailableError:
        note_unreadable()
        return None


async def _may_be_deleted(org: str, namespace: str) -> bool:
    """Whether `namespace.delete` may have soft-deleted (org, namespace). A directory that
    cannot be read answers True, noted, so the restricted gate refuses on it."""
    try:
        return await directory().is_deleted(org, namespace)
    except ClassificationUnavailable:
        note_unreadable()
        return True


async def _wielding_passes(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    grants: GrantMap | None,
) -> bool:
    """Whether a token refused on its own role by the restricted gate would pass it
    wielding the platform_admin it holds: its flat roles count there, and its direct grant
    reaches the role, which a role above admin never does. The refusal stands either way,
    so a grant read that fails only leaves the note out, and marks nothing unverified."""
    if Role.PLATFORM_ADMIN not in auth.roles or auth.has_ns_roles():
        return False
    if grants is not None:
        grant = rank_role(grants.rank(namespace) or 0)
    else:
        grant = await _for_wording(grant_role_for(org, namespace, auth.subject))
    return grant is not None and grant.value >= required_role.value


async def restricted_refusal(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    *,
    hides_answer: bool = True,
) -> PermissionError | None:
    """The restricted gate's refusal of `auth` (`_check_restricted`), or None where it
    admits, for a handler that refuses in its own words: an `UnwieldedRefusal` where the
    note applies, and the server's (`note_answered_unverified`) where a read it needed
    failed, unless `hides_answer` is False: the refusal decides nothing the caller asked
    for, as for `restricted_allows`."""
    try:
        await _check_restricted(auth, required_role, org, namespace)
    except PermissionError as e:
        if hides_answer and getattr(e, "unverified", False):
            note_answered_unverified()
        return e
    return None


async def restricted_allows(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    *,
    grants: GrantMap | None = None,
    hides_answer: bool = True,
) -> bool:
    """`_check_restricted` as a predicate. A refusal made because a read it
    needed failed marks the request the server's, as `row_in_scope` does
    (`hides_answer` there)."""
    verdict = await restricted_verdict(auth, required_role, org, namespace, grants=grants)
    if verdict is None and hides_answer:  # the server's failure
        note_answered_unverified()
    return bool(verdict)


async def restricted_verdict(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    *,
    grants: GrantMap | None = None,
) -> bool | None:
    """`restricted_allows`' answer, None for a refusal that could not be verified. A read
    of a branch that takes its trunk's readers (`directory().trunk_of`) is answered on
    the trunk where the branch refuses it, as `_check_caller` decides it."""
    verdict = await _restricted_answer(auth, required_role, org, namespace, grants)
    if verdict is not False or required_role > Role.VIEWER:
        return verdict
    try:
        trunk = await directory().trunk_of(org, namespace)
    except ClassificationUnavailable:
        return None
    if not trunk:
        return False
    return await _restricted_answer(auth, required_role, org, trunk, grants)


async def _restricted_answer(
    auth: AuthorizationClaims,
    required_role: Role,
    org: str,
    namespace: str,
    grants: GrantMap | None,
) -> bool | None:
    try:
        await _check_restricted(auth, required_role, org, namespace, grants)
    except PermissionError as e:
        return None if getattr(e, "unverified", False) else False
    return True


async def gate_spellings(org: str, subject: str, grants: GrantMap) -> list[str]:
    """The spellings whose grant rows the gate counts for `subject`, each once: the
    accounts' ties (`subject_aliases`), then the others `grants`, the subject's grant map,
    holds (`GrantMap.held`, the only read that ties an alias). The gate's uncached read
    (`grant_role_for`) and a ClickHouse-only namespace list (`context._person_spellings`)
    both take them, so the list names what the read admits."""
    from server.auth.aliases import subject_aliases

    return list(dict.fromkeys([*await subject_aliases(org, subject), *grants.held]))


async def grant_role_for(org: str, namespace: str, subject: str) -> Role | None:
    """Granted role for (org, namespace, subject), or None, after a failed read too
    (`read_grant_role`, which raises). The person's login handle, their verified email and
    the verified aliases that tie them are one principal: a grant under any of their
    spellings (`gate_spellings`), in any case, counts, so this read admits by the rows the
    cached map does."""
    from server.core.grant_cache import grant_map

    try:
        spellings = await gate_spellings(org, subject, await grant_map(org, subject))
        return await read_grant_role(org, namespace, spellings)
    except Exception as e:  # noqa: BLE001 — CH glitch treated as no grant (closed)
        # Don't fail auth open on a CH glitch — treat as no grant.
        # The scope is the request's: named as a refusal names it (`quoted_scope`).
        log.warning(
            "namespace_grants lookup failed for %s, subject %s: %s",
            quoted_scope(org, namespace),
            log_value(subject),
            log_value(e),
        )
        note_unreadable()
        return None


async def read_grant_role(org: str, namespace: str, spellings: list[str]) -> Role | None:
    """The highest live role granted on (org, namespace) under any of a subject's
    `spellings`, or None; raises where the read fails, for a caller that writes on the
    answer. A spelling matches whatever its case, as the cached grant maps match it
    (`grant_cache`). Pending grants are excluded: an unapproved writer-request must not
    elevate."""
    from server.auth.aliases import lowered
    from server.core import pg, pg_grants
    from server.core.ch import get_client

    subjects = lowered(spellings)
    if pg.enabled():
        found = await pg.fetch_rows(
            "SELECT role FROM loom.namespace_grants WHERE org = $1 AND namespace = $2"
            f" AND lower(subject) = ANY($3::text[]) AND {LIVE_GRANT}"
            f" ORDER BY {pg_grants.RANK} DESC LIMIT 1",
            org,
            namespace,
            subjects,
        )
        return grant_role(found[0]["role"]) if found else None
    row = await get_client().query_one(
        """
        SELECT role FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND lower(subject) IN {subs:Array(String)} AND {live}
        ORDER BY {rank} DESC
        LIMIT 1
        """.replace("{live}", LIVE_GRANT).replace("{rank}", GRANT_RANK_SQL),
        params={"org": org, "ns": namespace, "subs": subjects},
    )
    return None if row is None else grant_role(row.get("role"))


# The restricted gate's refusal of an org admin's own token: the way in it has, a grant of
# its own where it holds none there, a higher one where the grant it holds is what refuses,
# or the tokens that reach a grant this one does not.
ORG_ADMIN_GRANTS_ITSELF = (
    "it is restricted, so an org admin reads it only through a grant of its own. Give "
    "yourself a role there with grants.create, which is audited; your sign-in then reaches it"
)
ORG_ADMIN_RAISES_GRANT = (
    "it is restricted, so an org admin reads it only through a grant of its own, and yours "
    "is below this call's role. Raise it with grants.create, which is audited"
)
ORG_ADMIN_RAISES_TO_ADMIN = (
    "it is restricted and deleted, so a sign-in reaches it only through an admin grant, "
    "and yours is below admin. Raise it with grants.create, which is audited"
)
ORG_ADMIN_OTHER_TOKENS_REACH = (
    "it is restricted, so an org admin reads it only through a grant of its own. Yours "
    "reaches it from your sign-in or a token that names the namespace, not from this token"
)
# Where a grant below the role is the refusal, raising it is the remedy.
_RAISE_GRANT = "An admin of the namespace can raise the grant."
# Each join names its role, so the remedy reads the same whatever namespace.join's default.
# The dashboard offers neither beside a waiting request; namespace.join still takes the join
# then.
_JOIN_READER = (
    "join it with namespace.join and role viewer, or from the dashboard's Repositories page "
    "while no request waits on it"
)
_ASK_MAINTAINERS = (
    "ask the repository's maintainers for maintainer access with namespace.join and role "
    "admin, or from the dashboard's Repositories page while no request waits on any of its "
    "branches"
)


def _access_hint(auth: AuthorizationClaims, org: str, namespace: str, *, reader: bool) -> str:
    """A repository's join as a refusal's remedy: a reader's, or where only a maintainer's
    grant admits the call, a request for it. A delegated token is admitted through its
    creator's grant, so its creator joins. A scoped token's join would widen nothing, its
    map being its ceiling (`namespace.join` acts for it only on a namespace the map names),
    and its subject is most often a bot's or an agent's, which holds no other token: a
    maintainer's grant to the subject admits it, on a closed repository too. grants.create
    takes any subject's spelling. A closed repository takes no join, and `namespace.join`
    and `code.repos` answer it as a name that does not exist to a caller with no grant or
    request there: it gets no join hint, and the grant's only where the token's claim
    names it (`_closed_repository`)."""
    closed = _closed_repository(org, namespace)
    if auth.has_ns_roles() and not auth.creator:
        if closed and not names_namespace(auth, org, namespace):
            return ""
        role = "viewer" if reader else "admin"
        return (
            " This is a repository namespace: a maintainer of it can grant the token's "
            f"subject {role} there with grants.create."
        )
    if closed:
        return ""
    how = _JOIN_READER if reader else _ASK_MAINTAINERS
    if auth.creator:
        how = f"{_creator_named(auth)} can {how}"
    elif reader:
        how += ", or call code.repos to see what you can join"
    return f" This is a repository namespace: {how}."


def _refused(
    message: str,
    org: str,
    namespace: str,
    *,
    hint: str,
    auth: AuthorizationClaims,
    noted: bool = False,
) -> PermissionError:
    """The refusal for a namespace-bound check. On a repository namespace the refusal also
    says how to get in: the join IS the read, so "no access" on a code namespace is an
    invitation the caller could not see. A refusal a join or grant would not lift passes
    no hint, or is raised without this, and so does one on a closed repository
    (`_access_hint`). The kind comes from the in-memory repo config this path already
    consults (`_is_code_namespace`): no directory read, no CH, so the scoped-resolve path
    stays CH-free. The error class, and so the AUTH_INSUFFICIENT code the transport maps
    it to, is unchanged; `noted` puts the note before the hint (`UnwieldedRefusal`)."""
    message = unwielded_note(message, noted, auth)
    if hint and _is_code_namespace(org, namespace):
        message += ("" if message.endswith(".") else ".") + hint
    return (UnwieldedRefusal if noted else PermissionError)(message)


def _is_code_namespace(org: str, namespace: str) -> bool:
    """True for a configured code-plane entry (no I/O)."""
    return directory().code_entry(org, namespace) is not None


def _closed_repository(org: str, namespace: str) -> bool:
    """A configured repository whose directory row may say `closed`: the org's
    classification snapshot, which the gate reads before refusing (`may_be_restricted`),
    lists it, holds nothing for the org, or its read began past the staleness limit, or
    under Postgres a notice named the repository since or the head holds no snapshot of
    the org (`may_be_closed`). No I/O."""
    return _is_code_namespace(org, namespace) and directory().may_be_closed(org, namespace)


async def is_org_readable_code_namespace(org: str, namespace: str) -> bool:
    """True for a configured code-plane entry the deployment marks
    org_readable (LOOM_CODE_ORG_READABLE or the entry's own flag). No I/O.

    The directory row's `visibility = public` does not widen reads: "open"
    means joinable, and reads need a grant or a token naming the namespace
    like every other row."""
    cfg = directory().code_entry(org, namespace)
    if cfg is None:
        return False
    # Belt and braces: a restricted entry is never org-readable, whatever
    # the flag says (the gate above already returned).
    return cfg.classification != "restricted" and cfg.org_readable


async def _lookup_grant(org: str, namespace: str, subject: str) -> Role | None:
    """Return the granted role for (org, namespace, subject), or None.

    A service account with no grant of its own reads through its creator's
    when its row says it inherits (`service_accounts.inheriting_creator`) —
    the rule every namespace listing applies, so the gate admits exactly
    what the listings include. An own grant that could not be read is not
    one the account lacks: its creator's is not read, and the answer is
    None with the failure noted.
    """
    role, unread = await noting_failures(grant_role_for(org, namespace, subject))
    if role is None and not unread:
        from server.auth.service_accounts import inheriting_creator

        creator = await inheriting_creator(org, subject)
        if creator is not None:
            role = await grant_role_for(org, namespace, creator)
    return role


async def subject_grant_role(org: str, namespace: str, subject: str) -> Role | None:
    """The role `subject` holds on `namespace` through grants alone, no token's claim
    counted: on a collection as `sharing.roles` reads it, elsewhere `_lookup_grant`.
    A read that fails raises, or answers None and notes it (`fail_closed.unreadable`)."""
    if sharing.is_collection(namespace):
        return await sharing.granted_role(org, subject, namespace)
    return await _lookup_grant(org, namespace, subject)


class CachedGate:
    """`check_authorized` for one token in one org, for the listings that must agree
    with the gate, and for the default, which asks it without platform or org admin reach
    (`admits_without_reach`): the gate itself, handed the grant
    it falls back to from the cached grant maps (`server.core.grant_cache`)
    instead of a fresh read per namespace. Each map is read at most once per
    gate. (A claim capped at a revoked grant still has the gate read a
    service account's creator for itself.) A platform admin's check at writer or above
    that no claim or grant covers reads the repository registry at each check (once per
    org inside `directory.repositories_read_once`) and raises `BackendUnavailableError`
    when it cannot (`_platform_covers`).

    `provisioned`: a personal namespace `gates.authorize` gives this person,
    with an admin grant, before the gate runs (`caller_home`); counted as
    that grant."""

    def __init__(self, auth: AuthInfo, org: str, provisioned: str = "") -> None:
        self.auth = auth
        self.org = org
        self.provisioned = provisioned
        self._maps: dict[str, GrantMap] = {}
        self._inherited: str | None | _Unknown = _UNKNOWN_GRANT

    async def grants(self, subject: str | None = None) -> GrantMap:
        """The grant map of `subject` (the token's own by default)."""
        from server.core.grant_cache import grant_map

        subject = subject or self.auth.subject
        if subject not in self._maps:
            self._maps[subject] = await grant_map(self.org, subject)
        return self._maps[subject]

    async def admits(
        self, namespace: str, required_role: Role, *, administers_access: bool = False
    ) -> bool:
        """`check_authorized`'s answer; `administers_access` as an op that administers
        access asks it (`Operation.administers_access`)."""
        return await self._admits(
            self.auth, namespace, required_role, administers_access=administers_access
        )

    async def admits_without_reach(self, namespace: str, required_role: Role) -> bool:
        """`admits` with own reach removed: the gate's answer for the same token with
        `platform_admin`, and an `org_admin` that reaches past its claim (`org_reach`),
        lowered to `writer`, the role a sign-in carries without them
        (`login.platform_roles`, `login.roles_at_issue`), so every other rule applies as to
        any token. The real token's subject check and cell check run first, in the gate's
        order (`tenancy.acted_for_and_held`): the lowered token is scoped to its own org
        (`tenancy.scoped_to`), so its own cell check could place an org there that the
        real token never places."""
        if not (self.auth.has_role(Role.PLATFORM_ADMIN) or org_reach(self.auth, self.org)):
            return await self.admits(namespace, required_role)
        from server.auth import tenancy

        try:
            await tenancy.acted_for_and_held(self.org, self.auth)
        except PermissionError:
            return False
        return await self._admits(_without_reach(self.auth), namespace, required_role)

    async def _admits(
        self,
        auth: AuthInfo,
        namespace: str,
        required_role: Role,
        *,
        administers_access: bool = False,
    ) -> bool:
        known: Role | None
        if namespace and namespace == self.provisioned:
            known = Role.ADMIN
        elif self.auth.creator:
            known = rank_role((await self.grants(self.auth.creator)).rank(namespace) or 0)
        elif self.auth.has_ns_roles() and not _code_namespace_read(
            required_role, self.org, namespace
        ):
            known = None  # the gate never asks: a scoped token's role is its own
        else:
            known = await self._grant_role(namespace)
        try:
            await check_authorized(
                auth,
                required_role,
                self.org,
                namespace,
                known_grant=known,
                grants=await self.grants(),
                administers_access=administers_access,
            )
        except PermissionError:
            return False
        return True

    async def _grant_role(self, namespace: str) -> Role | None:
        """`_lookup_grant`: the subject's live grant, else the inheriting creator's."""
        from server.auth.service_accounts import inheriting_creator

        role = rank_role((await self.grants()).rank(namespace) or 0)
        if role is not None:
            return role
        if self._inherited is _UNKNOWN_GRANT:
            self._inherited = await inheriting_creator(self.org, self.auth.subject)
        if not self._inherited:
            return None
        return rank_role((await self.grants(self._inherited)).rank(namespace) or 0)


def _without_reach(auth: AuthInfo) -> AuthInfo:
    """`auth` with its `platform_admin` and `org_admin` roles lowered to `writer`, the role
    a sign-in carries without them, which reaches only what its claims and grants do."""
    lowered = (Role.WRITER if r >= Role.ORG_ADMIN else r for r in auth.roles)
    return dataclasses.replace(auth, roles=tuple(dict.fromkeys(lowered)))


def gate_flags(op: Operation) -> dict[str, bool]:
    """The op's gate flags, as `check_authorized` keywords: its two scoped-token flags and
    whether it administers access (`Operation.administers_access`). Both transports pass
    them the same way."""
    return {
        "deployment_scoped": op.deployment_scoped,
        "row_scoped": op.row_scoped,
        "administers_access": op.administers_access,
    }


async def row_in_scope(
    org: str,
    namespace: str,
    required_role: Role = Role.VIEWER,
    *,
    hides_answer: bool = True,
    files_row: bool = False,
) -> bool:
    """Second gate for ops addressed by an org-wide id (memory_id, …), asked
    once the handler has the row. True when the current principal may act on
    (org, namespace) at `required_role`, or with no auth context (but never on
    a mirror, nor under a name past its bound); False on any refusal, so the
    caller hides the row (`found=False`): a 403 would confirm the id exists. A
    refusal that could not be verified marks the request the server's (`fail_closed`);
    `hides_answer=False` when this refusal does not decide what the caller
    asked for. `files_row`: this check decides the namespace of the row the call
    acts on, and a true verdict files the call's ledger row there
    (`request_work.note_row_namespace`)."""
    verdict = await row_reach(org, namespace, required_role)
    if verdict is None and hides_answer:  # the server's failure
        note_answered_unverified()
    if verdict and files_row:
        request_work.note_row_namespace(org, namespace)
    return bool(verdict)


async def row_reach(org: str, namespace: str, required_role: Role = Role.VIEWER) -> bool | None:
    """`row_in_scope`'s answer, None for a refusal that could not be verified."""
    from server.auth.context import current_auth
    from server.core.errors import IdentityIncompleteError

    auth = current_auth()
    try:
        await check_authorized(auth, required_role=required_role, org=org, namespace=namespace)
    except PermissionError as e:
        return None if getattr(e, "unverified", False) else False
    except IdentityIncompleteError:
        return False
    return True


async def readable_among(org: str, namespaces: Iterable[str], *, unverified: str) -> list[str]:
    """The namespaces among `namespaces` the bound caller may read (`row_reach`, viewer),
    by name: a gate over namespaces Loom adds on its own, so a refused one is left out.
    One whose grant could not be verified is left out too and noted as
    `identity: <unverified>`, naming no namespace."""
    from server.observability import degradations

    names = sorted(set(namespaces))
    allowed = await asyncio.gather(*(row_reach(org, ns, Role.VIEWER) for ns in names))
    if None in allowed:
        degradations.partial("identity", unverified)
    return [ns for ns, ok in zip(names, allowed, strict=True) if ok]


# The caller's own check, branch inheritance included, with a refusal after a failed
# read marked unverified.
_check_claims = marks_unverified(_check_caller)


async def claims_reach(
    claims: AuthorizationClaims, org: str, namespace: str, required_role: Role = Role.VIEWER
) -> bool | None:
    """`row_reach`'s answer for `claims` without the working rule, the request's audience
    or a namespace's default label: for a copy rule owner's kept claims, and for the
    request's own caller at the label step and on a lapsed removal entry's namespace
    (`namespace_labels._caller_reads`, `_gate_reads`). It notes no admission
    (`note_admitted`); a read it needed that failed stays noted (`note_unreadable`), and a
    refusal after one answers None (`marks_unverified`). Any other error is raised."""
    from server.core.errors import IdentityIncompleteError

    try:
        await _check_claims(claims, required_role, org, namespace)
    except PermissionError as e:
        return None if getattr(e, "unverified", False) else False
    except IdentityIncompleteError:
        return False
    return True


__all__ = [
    "GRANT_ROLES",
    "CachedGate",
    "Role",
    "audience_withholds",
    "check_authorized",
    "check_preamble",
    "claim_cap",
    "claims_reach",
    "creator_grant",
    "gate_flags",
    "grant_rank",
    "grant_role",
    "grant_role_for",
    "holds_org_admin",
    "lists_as_flat_admin",
    "live_claims",
    "may_be_restricted",
    "names_namespace",
    "note_admitted",
    "org_admin_of",
    "org_reach",
    "own_reach",
    "platform_reach",
    "read_grant_role",
    "readable_among",
    "restricted_allows",
    "restricted_refusal",
    "restricted_verdict",
    "row_in_scope",
    "row_reach",
    "scope_refusal",
    "unwielded_note",
    "wielding_admits",
    "wielding_admits_read",
]
