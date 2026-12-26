"""A request's effective reach: whom it reads as, and who will read its answer.

A content read (`Operation.returns_content`) may name an audience: the people its answer
will reach, by the `audience` field, the `X-Loom-Audience` header or the token's
`aud_principal` claim. `resolve` turns it into the request's `Reach`, and the transports
`bound` it around the gate and the handler. Every request form of the gate
(`authz.check_authorized`, `row_reach`, `row_in_scope`, `CachedGate`) then admits a
namespace only when the caller passes its own check and the audience reads the namespace
too (`audience_namespaces`), so the answer holds only what both may read. An audience
only narrows: a namespace the audience reads and the caller does not stays refused.

What an audience reads, from the cached grant maps and the directory, never per
namespace:

- `user:P`: the person's own reach: their direct grants, the collections they, their
  groups, everyone and the public principal read, the org-readable repositories, and
  the repositories whose audience grants name one of their groups or the public
  principal;
- `group:G`: the collections the group, everyone and the public principal read, the
  org-readable repositories, and the repositories whose audience grants name the group
  or the public principal;
- `everyone`: the collections everyone and the public principal read, the org-readable
  repositories, and the repositories whose audience grants name the public principal;
- `public`: the collections the public principal reads, and the repositories whose
  audience grants name it.

The public principal reads a collection its grant names and none of its children. An
org-readable repository is one neither its entry nor its directory row restricts, as the
gate asks first. A restricted one reaches a person audience through their direct grant
on it or through its audience grants naming one of their groups, and a group audience
through its audience grants naming the group; never the public principal. A directory,
or audience grants, that cannot be read refuse the request with 503
`audience_directory_unread`. A repository branch that takes its trunk's readers is read
by an audience that reads the trunk.

Under a narrowed reach (an audience that is not the person read as, or any audience of a
trusted caller acting for a person by attribution) a read also leaves out personal
collections, rows of one user, mirrored documents and live reads of a connected account.

A bot registered to require an audience (`require_audience`) reads content only under
one: a content read that names none is refused before anything is read for it. A bot
registered to read as people with their consent may read for a person before they
consent, with its own token under the person's audience: the reply's coverage then says
`delegation: absent` (`coverage_delegation`).

Nothing outside a request binds a reach, so a worker never narrows.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar, Final, Literal

from server.core import instances
from server.core.ch import query_tag
from server.core.errors import (
    AudienceRequestError,
    AudienceRequiredError,
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    ValidationError,
)
from server.core.principals import (
    EVERYONE,
    PRINCIPAL_PREFIXES,
    PUBLIC,
    SERVICE_ACCOUNT,
    is_principal_id,
)
from server.core.read_envelope import AUDIENCE_MAX_CHARS, WithheldReason
from server.operations.base import Role

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

log = logging.getLogger(__name__)

# schemas/migrations/347_audience_gate.sql: once every live process runs it, every replica
# narrows a content read by its audience and reads `public` as the public principal, so
# an audience-bound token and a grant to the public principal may be issued.
AUDIENCE_MIGRATION: Final = 347
AUDIENCE_HEADER: Final = "X-Loom-Audience"
# The longest address a person audience names.
# not a setting: an input bound, the longest a mail address can be
_ADDRESS_MAX_CHARS: Final = 254
_ADDRESS: Final = re.compile(r"[^\s@:,]+@[^\s@:,]+")

AudienceKind = Literal["self", "user", "group", "everyone", "public"]
Mode = Literal["own", "delegated", "strict", "attribution"]
# The audiences a bare word names.
_NAMED: Final[dict[str, AudienceKind]] = {EVERYONE: "everyone", PUBLIC: "public"}
# The query tag of the reads that resolve an audience and what it reads.
_QUERY_TAG: Final = "auth.audience"
# Whether an audience decision ticks `loom.read.audience`: off inside a `bound` or `resolve`
# with `metered=False`, a reach the server binds or resolves for reads of its own.
_METERED: ContextVar[bool] = ContextVar("loom_reach_metered", default=True)

# The words of a request whose audience does not resolve, by what it names; one
# wording whether the name is unknown, held by another org or could not be read.
_UNRESOLVED = "{field} must be group:<id>, everyone, public or user:<person>"
_NO_GROUP = "no group of this org with that name has members"
_NO_PERSON = "no person of this org with that name"
# The refusal of a bot that requires an audience and named none. It names the argument
# first: MCP reads the argument alone.
_REQUIRED = (
    "this bot must name an audience on every call that answers content: send the audience "
    "argument (over HTTP, the X-Loom-Audience header also works), or use a token bound to one"
)
# A pinned token's refusal: served only under `user:<the person it reads as>`, so the
# way through names that audience to a token that reads as a person, and none to one
# that reads as no person (`_reads_as_a_person`).
_PINNED_REFUSED = (
    "an audience-scoped read serves shared rows only, and this token reads one user's rows: "
    "send it without an audience, or with user:<the person this token reads as>, spelled as "
    "the request names that person (the token's subject, or X-Loom-On-Behalf-Of)"
)
_PINNED_REFUSED_NO_PERSON = (
    "an audience-scoped read serves shared rows only, and this token reads one user's rows "
    "as no person: send it without an audience"
)


@dataclass(frozen=True, slots=True)
class Audience:
    """Who an answer will reach. `sent` is the spelling the request carried, lower-cased
    and stripped: the answer echoes it. `name` is the group id, or the person's login
    handle once resolved."""

    kind: AudienceKind
    name: str = ""
    sent: str = ""

    def wire(self) -> str:
        """The one principal string the ledger, the receipts and the principal digest
        record: `user:<handle>`, `group:<id>`, `everyone`, `public`; '' for the caller
        alone."""
        if self.kind in ("user", "group"):
            return f"{self.kind}:{self.name}"
        return "" if self.kind == "self" else self.kind

    def echo(self) -> str | None:
        """What the answer echoes: the spelling sent, None for the caller alone."""
        return self.sent or None

    def principals(self) -> tuple[str, ...]:
        """The grant subjects whose collections the audience reads; a person's are read
        from the directory (`audience_namespaces`)."""
        if self.kind == "group":
            return (f"group:{self.name}", EVERYONE, PUBLIC)
        if self.kind == "everyone":
            return (EVERYONE, PUBLIC)
        return (PUBLIC,) if self.kind == "public" else ()


SELF: Final = Audience("self")


@dataclass(frozen=True, slots=True)
class Reach:
    """Whom a request reads as, and for whom: `mode` `own` for a caller reading for
    itself, `delegated` for a bot holding a person's delegation token, `strict` or
    `attribution` for a trusted bot acting for a person; `bot` the bot behind the call by
    name (`agents.bot_of`), as the ledger, the read receipts and its own quota name it;
    `person` the person read as or for (by login handle once a person audience is compared
    with it): the token's own person, a delegation's or the one a trusted bot acts for;
    `reader` the person mirrored documents are read as; `recorded` whether every live
    process runs `AUDIENCE_MIGRATION` (`state`): the ledger then records the audience,
    whose user erasure takes a person audience under any of the person's spellings, and
    an assistant answer may be served under it (`answer_set.admit_audience`)."""

    org: str
    mode: Mode = "own"
    bot: str = ""
    person: str = ""
    audience: Audience = SELF
    delegation_id: str = ""
    reader: str = ""
    recorded: bool = False

    @property
    def narrowed(self) -> bool:
        """Whether the audience cuts what the caller reads: any audience but the caller
        alone or the person read as. A trusted bot acting for a person by attribution
        reads under its own token's roles, not as that person, so every audience narrows
        it; a strict one reads within the person's live grants, as a delegation does."""
        if self.audience.kind == "self":
            return False
        return self.mode == "attribution" or not (
            self.audience.kind == "user" and self.person and self.audience.name == self.person
        )


class AudienceWithheld(PermissionError):
    """The caller passed and the audience did not: a single-namespace op answers as for a
    namespace the caller cannot read, and a multi-namespace read drops it. A plain
    `PermissionError` on the wire, so no reason tells it apart from that refusal; `reason`
    is the withheld count it is noted under (`note_withheld`)."""

    reason: ClassVar[WithheldReason] = "audience"


def _unresolved(message: str = "", *, field: str = "audience") -> ValidationError:
    """422 `audience_unresolved` on `field`, the argument that named the audience."""
    return ValidationError(
        message or _UNRESOLVED.format(field=field), reason="audience_unresolved", field=field
    )


def _tick(outcome: str) -> None:
    """One tick of `loom.read.audience`, unless the block reads for the server itself
    (`_METERED`)."""
    from server.observability.metrics import record_read_audience

    if _METERED.get():
        record_read_audience(outcome)


def _refused[E: LoomServerError](error: E) -> E:
    """`error`, counted and logged as a refused audience. The log names the reason, never
    the audience, which can name a person."""
    _tick("refused")
    log.info("audience refused: %s", error.extra.get("reason"))
    return error


def parse_audience(text: str, *, field: str = "audience") -> Audience:
    """The audience `text` names, read for its syntax only: '' for the caller alone,
    `everyone`, `public`, `group:<id>`, `user:<handle>` or `user:<address>`, after
    stripping and lower-casing. Anything else raises 422 `audience_unresolved` naming
    `field`, the argument that sent it."""
    value = text.strip().lower()
    if not value:
        return SELF
    if len(value) > AUDIENCE_MAX_CHARS:
        raise _unresolved(field=field)
    if named := _NAMED.get(value):
        return Audience(named, sent=value)
    kind, _, name = value.partition(":")
    if kind == "group" and is_principal_id(name):
        return Audience("group", name=name, sent=value)
    if kind == "user" and (
        ("@" not in name and is_principal_id(name))
        or (len(name) <= _ADDRESS_MAX_CHARS and _ADDRESS.fullmatch(name))
    ):
        return Audience("user", name=name, sent=value)
    raise _unresolved(field=field)


def header_names_audience(headers: Mapping[str, str]) -> bool:
    """Whether a request's `X-Loom-Audience` header names an audience: any value but a
    blank one, so a route that cannot keep its answer to it refuses an unparsable one too."""
    return bool((headers.get(AUDIENCE_HEADER) or "").strip())


def person_of(auth: AuthInfo) -> str:
    """The person the request reads as or for: the subject of a person's own token, of a
    delegation's, or the one a trusted bot acts for, whose token, a service account's or
    not, is the bot's own; '' for a service account or a grant principal. A read receipt
    names the same person where no reach is bound."""
    if auth.subject.startswith((SERVICE_ACCOUNT, *PRINCIPAL_PREFIXES)):
        return ""
    return auth.subject if auth.impersonated_by or not auth.is_service_account else ""


def for_token(auth: AuthInfo | None, org: str) -> Reach:
    """Whom the request reads as, from the token alone: its reach for the caller alone,
    which a route that reads for no audience binds so its ledger row names the bot."""
    from server.auth.agents import bot_of
    from server.auth.reader_identity import reader_subject

    if auth is None:
        return Reach(org=org)
    mode: Mode = "own"
    if auth.act:
        mode = "delegated"
    elif auth.impersonated_by:
        mode = "strict" if auth.bot_flags.acting_for == "strict" else "attribution"
    return Reach(
        org=org,
        mode=mode,
        bot=bot_of(auth),
        person=person_of(auth),
        delegation_id=auth.delegation_id,
        reader=reader_subject(auth),
    )


async def resolve(
    auth: AuthInfo | None,
    org: str,
    *,
    field: str | None,
    header: str | None,
    content: bool,
    pinned: bool,
    metered: bool = True,
) -> Reach:
    """The request's reach. `content`: whether the request reads for an audience: a call
    of an op that answers content which the gate does not refuse whatever it names
    (`gates.audience`), or the download route; any other reads for the caller alone, and
    an op that answers no content names its `audience` field in `ignored_args`.
    `pinned`: the token reads one user's rows (`read_user_id`), which a content read
    never serves under an audience that narrows it (`gates.read_scope`). Raises, before
    anything is read for the request: 400 `audience_conflict` when the field and the
    header name different audiences, 403 `audience_bound` when the token's
    `aud_principal` names another, 403 `audience_user_rows` for a pinned token under any
    audience but `user:<the person it reads as>`, spelled as the request names that
    person (`_names_the_caller`), so under every audience for one that reads as no
    person, decided with no lookup, so the answer is the same whether whom it names
    exists, and 422 `audience_unresolved` for an audience that names nothing, no group
    of the org with a member, no person of the org, or one whose membership cannot be
    read (the same words as the absent case of its kind, so a client never retries into
    a read). Each is counted in `loom.read.audience` unless `metered` is False (a reach
    the server resolves for reads of its own, which answer no request). A bot registered to
    require an audience whose request names none by field, header or claim is refused 400
    `audience_required` (`AudienceRequiredError`), which the caller counts in
    `loom.auth.refusals`."""
    quiet = _METERED.set(metered and _METERED.get())
    try:
        return await _resolve(auth, org, field, header, content=content, pinned=pinned)
    finally:
        _METERED.reset(quiet)


async def _resolve(
    auth: AuthInfo | None,
    org: str,
    field: str | None,
    header: str | None,
    *,
    content: bool,
    pinned: bool,
) -> Reach:
    """`resolve`, its outcomes counted as `_METERED` says."""
    base = for_token(auth, org)
    if not content:
        return base
    try:
        requested = parse_audience(field or "")
        in_header = parse_audience(header or "")
    except ValidationError as e:
        raise _refused(e) from None
    if requested.sent and in_header.sent and requested.sent != in_header.sent:
        raise _refused(
            AudienceRequestError(
                "audience field and X-Loom-Audience header name different audiences",
                reason="audience_conflict",
                field="audience",
            )
        )
    requested = requested if requested.sent else in_header
    # The claim parsed when the token was verified.
    claim = parse_audience(auth.aud_principal) if auth is not None else SELF
    if claim.sent:
        if requested.sent and requested.sent != claim.sent:
            raise _refused(
                AuthInsufficientError(
                    "this token reads only for its bound audience", reason="audience_bound"
                )
            )
        requested = claim
    if not requested.sent:
        if auth is not None and auth.bot_flags.require_audience:
            raise AudienceRequiredError(_REQUIRED, reason="audience_required", field="audience")
        return base
    if pinned and not _names_the_caller(base, requested):
        words = _PINNED_REFUSED if _reads_as_a_person(base) else _PINNED_REFUSED_NO_PERSON
        raise _refused(AuthInsufficientError(words, reason="audience_user_rows"))
    return await _resolved(base, requested)


def _reads_as_a_person(base: Reach) -> bool:
    """Whether an audience can name the person `base` reads as: not for a reach that
    reads as no person (a service account's token, a grant principal's, an end user's),
    nor for a trusted bot acting by attribution, which reads under its own token's roles,
    so every audience narrows it."""
    return bool(base.person) and base.mode != "attribution"


def _names_the_caller(base: Reach, audience: Audience) -> bool:
    """Whether `audience` names the person `base` reads as, spelled as the request names
    that person (`person`: the token's subject, or the subject `X-Loom-On-Behalf-Of`
    names), decided with no lookup. None does unless the reach reads as a person
    (`_reads_as_a_person`). Another spelling of the same person (an address of a handle,
    or the reverse), which only the directory could tell, counts as another person, so
    it is refused: fail closed."""
    return (
        audience.kind == "user"
        and _reads_as_a_person(base)
        and audience.name == base.person.lower()
    )


async def _resolved(base: Reach, audience: Audience) -> Reach:
    from server.auth import aliases, sharing

    org = base.org
    try:
        with query_tag(_QUERY_TAG):
            if audience.kind == "group":
                if f"group:{audience.name}" not in await sharing.groups_with_members(org):
                    raise _refused(_unresolved(_NO_GROUP))
            elif audience.kind == "user":
                handle = await aliases.verified_owner(org, audience.name)
                if handle is None:
                    raise _refused(_unresolved(_NO_PERSON))
                audience = dataclasses.replace(audience, name=handle)
                person = base.person
                if person and "@" in person:
                    person = await aliases.canonical_subject(org, person)
                base = dataclasses.replace(base, person=person)
    except ValidationError:
        raise
    except Exception as e:  # an unreadable membership refuses as an absent audience
        _tick("unreadable")
        log.warning("audience membership unreadable: %s", type(e).__name__)
        raise _unresolved(_NO_GROUP if audience.kind == "group" else _NO_PERSON) from e
    return dataclasses.replace(base, audience=audience, recorded=await state() == "enforced")


@dataclass(slots=True)
class _Bound:
    """One request's reach and what its reads noted, shared by its child tasks;
    `delegation` what its reply's coverage says of the consent behind it."""

    reach: Reach
    delegation: str | None = None
    namespaces: asyncio.Future[frozenset[str]] | None = None
    # Each namespace cut, with the withheld count it is noted under.
    withheld: dict[str, WithheldReason] = field(default_factory=dict)
    unlisted: bool = False
    served: bool = False
    # The login handle of each spelling the request asked for (`login_handle`).
    login_handles: dict[str, asyncio.Future[str]] = field(default_factory=dict)


_BOUND: ContextVar[_Bound | None] = ContextVar("loom_reach", default=None)


@contextmanager
def bound(reach: Reach, *, delegation: str | None = None, metered: bool = True) -> Iterator[None]:
    """`reach` for the request inside the block: `current` answers it, and the gate
    narrows by its audience. `delegation`: what the reply's coverage says of the consent
    behind the read (`consent.delegation_state`), which `coverage_delegation` answers. A
    narrowed request ticks `loom.read.audience` once as the block ends, whether the
    transport answers a refusal by raising it or by returning it: `withheld` when a
    namespace was cut, else `served` once its reply was built or replayed
    (`note_served`). A request refused before that with nothing cut ticks nothing here.
    `metered` False: the block is the server's own read under `reach`, not a request's
    content read, and neither it, an audience decision inside it nor a block bound inside
    it ticks the metric."""
    held = _Bound(reach, delegation)
    token = _BOUND.set(held)
    quiet = _METERED.set(metered and _METERED.get())
    try:
        yield
    finally:
        _BOUND.reset(token)
        if reach.narrowed and (held.withheld or held.unlisted):
            _tick("withheld")
        elif reach.narrowed and held.served:
            _tick("served")
        _METERED.reset(quiet)


def note_served() -> None:
    """Note that the bound request's reply was built, or a stored one replayed, which
    `bound` counts as `served` when nothing was cut."""
    held = _BOUND.get()
    if held is not None:
        held.served = True


@contextmanager
def rebound(reach: Reach) -> Iterator[None]:
    """`reach` again for what its request records after its `bound` block ended, such as
    a streamed answer's ledger row: `current` answers it. Its reads were counted in
    `loom.read.audience` by that block, so nothing is counted here."""
    token = _BOUND.set(_Bound(reach))
    try:
        yield
    finally:
        _BOUND.reset(token)


def current() -> Reach | None:
    """The bound request's reach; None outside a bound request."""
    held = _BOUND.get()
    return held.reach if held is not None else None


def coverage_delegation() -> str | None:
    """What the bound request's reply coverage says of the consent behind it, `absent`
    for a bot reading for a person who has not consented; None outside a bound request.
    Reads nothing: the audience phase decided it."""
    held = _BOUND.get()
    return held.delegation if held is not None else None


def caller_only(r: Reach | None) -> AbstractContextManager[None]:
    """The block reads on the caller's own grants: the bound reach `r` with no audience,
    so a namespace the caller reads and the audience does not is admitted, for a handler
    that cuts it and counts it itself (a code search's namespace list or repository
    group, `Operation.audience_split`). Nothing changes when `r` does not narrow."""
    if r is None or not r.narrowed:
        return nullcontext()
    return bound(dataclasses.replace(r, audience=SELF))


def token_bound(auth: AuthInfo | None, org: str) -> AbstractContextManager[None]:
    """The block reads as the token alone (`for_token`) where the request has bound no
    reach: a step that runs before the transport binds the call's reach (the default
    namespace of a call that names none, the fan-out an unaddressed search is addressed
    among) then reads as the call will, and the gate admits a bot's delegated or strict
    run to its working namespaces only within a bound run (`working`). Nothing changes
    inside a bound request or with no caller."""
    if auth is None or current() is not None:
        return nullcontext()
    return bound(for_token(auth, org))


def narrowed() -> bool:
    """Whether the bound request's audience narrows what it reads."""
    held = _BOUND.get()
    return held is not None and held.reach.narrowed


def sent_argument() -> dict[str, str]:
    """The `audience` argument of a call the bound request's answer names for its reader
    to make next (a search hit's read of its document, a section's next page): the
    audience the request named, as sent, so that call is cut to it too; none for the
    caller alone and outside a request."""
    held = _BOUND.get()
    echo = held.reach.audience.echo() if held is not None else None
    return {"audience": echo} if echo else {}


async def login_handle(org: str, subject: str) -> str:
    """The login handle of `subject` (`aliases.canonical_subject`), read once per bound
    request for each spelling, so the person's connected-account check and the live
    broker's identity check read one answer; outside a bound request, or for another org,
    read each time. A failed read raises, and raises again for the rest of the request."""
    from server.auth import aliases

    state = _BOUND.get()
    if state is None or state.reach.org != org:
        return await aliases.canonical_subject(org, subject)
    read = state.login_handles.get(subject)
    if read is None:
        read = state.login_handles[subject] = asyncio.ensure_future(
            aliases.canonical_subject(org, subject)
        )
        # The read runs on when its awaiter is cancelled; its failure is retrieved here,
        # as in `audience_namespaces`.
        read.add_done_callback(lambda done: done.cancelled() or done.exception())
    return await asyncio.shield(read)


async def audience_namespaces(org: str, audience: Audience) -> frozenset[str]:
    """Every namespace `audience` reads in `org` (the module's table), each inheriting
    branch of a repository it reads included. Read once per bound request; a read that
    fails raises, and the request refuses."""
    held = _BOUND.get()
    if held is None or held.reach.org != org or held.reach.audience != audience:
        return await _namespaces(org, audience)
    if held.namespaces is None:
        read = asyncio.ensure_future(_namespaces(org, audience))
        # The read runs on when every awaiter is cancelled, as a sibling task may still
        # await it; its failure is retrieved here, so the loop never logs it unretrieved.
        read.add_done_callback(lambda done: done.cancelled() or done.exception())
        held.namespaces = read
    return await asyncio.shield(held.namespaces)


async def audience_role(org: str, namespace: str, audience: Audience) -> Role | None:
    """VIEWER on a namespace the audience reads, else None; ADMIN for the caller alone,
    which narrows nothing."""
    if audience.kind == "self":
        return Role.ADMIN
    return Role.VIEWER if namespace in await audience_namespaces(org, audience) else None


async def audience_allows(
    org: str, namespaces: Iterable[str], audience: Audience
) -> frozenset[str]:
    """Those of `namespaces` the audience reads; all of them for the caller alone."""
    names = frozenset(namespaces)
    if audience.kind == "self":
        return names
    return names & await audience_namespaces(org, audience)


async def audience_reads(org: str, namespaces: Iterable[str], audience: Audience) -> frozenset[str]:
    """Those of `namespaces` a group, everyone or the public reads, as `audience_allows`
    answers: each one in the audience's collection and repository reach, or whose trunk
    is, where the branch takes its trunk's readers. It reads that reach whole but looks up
    the trunks of `namespaces` alone, where `audience_namespaces` walks every branch of
    every trunk the audience reads. Raises `ClassificationUnavailable` when the namespace
    directory could not be read."""
    from server.auth.directory import directory

    if audience.kind in ("self", "user"):
        raise ValueError("the caller's and a person's reach are read whole")
    names = frozenset(namespaces)
    held = await _reach(org, audience)
    found = names & held
    return found | {ns for ns in names - found if await directory().trunk_of(org, ns) in held}


async def _namespaces(org: str, audience: Audience) -> frozenset[str]:
    from server.auth.directory import ClassificationUnavailable, directory

    if audience.kind == "self":
        raise ValueError("the caller alone reads what the caller reads")
    try:
        found = await _reach(org, audience)
    except ClassificationUnavailable as e:  # an unknown restriction or grant opens nothing
        _tick("unreadable")
        # The request's first audience decision raises it, before any namespace is
        # admitted under the audience, so a resend is safe for any op.
        raise BackendUnavailableError(
            "the namespace directory could not be read; retry shortly",
            operation="audience",
            reason="audience_directory_unread",
            retryable=True,
        ) from e
    # Every trunk at once, from the org's snapshot the restricted reads just renewed (a
    # repository its grants name renews it as well).
    found.update(*directory().inheriting_branches(org, found).values())
    return frozenset(found)


async def _reach(org: str, audience: Audience) -> set[str]:
    """What a person, a group, everyone or the public reads, but the branches that take a
    trunk's readers: the person's reach (`_person_reach`), or the collections the
    audience's principals read and the repositories whose grants name one of them; and,
    but for the public, the repositories anyone in the org reads. Raises
    `ClassificationUnavailable` when the namespace directory could not be read."""
    from server.auth import sharing
    from server.auth.directory import directory

    namespaces = directory()
    with query_tag(_QUERY_TAG):
        if audience.kind == "user":
            found = await _person_reach(org, audience.name)
        else:
            principals = audience.principals()
            found = await sharing.audience_collections(org, principals)
            # a repository's grants name groups and the public principal, never everyone
            granted = [p for p in principals if p != EVERYONE]
            found |= await namespaces.audience_granted(org, granted)
        if audience.kind != "public":
            found |= await namespaces.org_readable_code_namespaces(org)
    return found


async def _person_reach(org: str, handle: str) -> set[str]:
    """What the person `handle` reads, but their personal collection and the org-readable
    repositories: their direct grants (a restricted namespace only through one), the
    collections they, their groups (none past `knowledge_identity_max_groups_per_reader`),
    everyone and the public principal read, and the repositories whose audience grants
    name one of their groups or the public principal: a person reads what each audience
    they belong to reads."""
    from server.auth import aliases, sharing
    from server.auth.directory import directory
    from server.core import grant_cache
    from server.settings import settings

    spellings = await aliases.verified_spellings(org, handle)
    groups = sorted({g for s in spellings for g in await sharing.groups_of(org, s)})
    if len(groups) > settings.knowledge_identity_max_groups_per_reader:
        _tick("groups_capped")
        groups = []
    found = await sharing.audience_collections(org, [*spellings, *groups, EVERYONE, PUBLIC])
    for ns, rank in (await grant_cache.grant_map(org, handle)).ranks.items():
        if rank > 0 and ns and not sharing.collection_kind(ns):
            found.add(ns)
    found |= await directory().audience_granted(org, [*groups, PUBLIC])
    return found


def note_withheld(namespace: str, reason: WithheldReason = "audience") -> None:
    """Note a namespace the caller reads and the audience cut: `audience` when the audience
    does not read it, `labelled_namespace` when it does not read a namespace of its default
    label."""
    held = _BOUND.get()
    if held is not None:
        held.withheld[namespace] = reason


def note_unlisted() -> None:
    """Note that a read's scope cut namespaces the audience does not read without
    naming them (an org-wide read's inclusion term)."""
    held = _BOUND.get()
    if held is not None:
        held.unlisted = True


# Marks partial the count open around this read of what the audience withheld
# (`counting_uncounted`); None outside one.
_UNCOUNTED: ContextVar[Callable[[], None] | None] = ContextVar("loom_reach_uncounted", default=None)


@contextmanager
def counting_uncounted(mark: Callable[[], None]) -> Iterator[None]:
    """Call `mark` for each `note_uncounted` of a read inside the block, in the tasks it
    starts too: the reads of one answer's leg, which count what the audience withheld
    from them (`coverage_tally.collect`). An inner block marks its own count alone."""
    token = _UNCOUNTED.set(mark)
    try:
        yield
    finally:
        _UNCOUNTED.reset(token)


def note_uncounted() -> None:
    """Note, on the count open around this read (`counting_uncounted`), that the audience
    cut rows no read counts: the labelled rows of a label set that names a namespace the
    caller reads and the audience does not. Nothing outside one."""
    mark = _UNCOUNTED.get()
    if mark is not None:
        mark()


def withheld_namespaces(reason: WithheldReason | None = None) -> frozenset[str]:
    """The namespaces the bound request's audience cut, each one the caller reads; with
    `reason`, those noted under it alone."""
    held = _BOUND.get()
    if held is None:
        return frozenset()
    return frozenset(n for n, why in held.withheld.items() if reason is None or why == reason)


def withheld_counts() -> dict[WithheldReason, int]:
    """What the bound request's coverage counts as withheld: the namespaces cut for their
    default label, under `labelled_namespace`, a count of namespaces kept apart from the
    rows a read counts under `label`. A namespace the audience alone cut is not counted;
    the legs it would have fed read partly searched (`read_envelope.audience_marked`)."""
    n = len(withheld_namespaces("labelled_namespace"))
    return {"labelled_namespace": n} if n else {}


def audience_cut() -> bool:
    """Whether the bound request's audience cut anything it would have read."""
    held = _BOUND.get()
    return held is not None and bool(held.withheld or held.unlisted)


async def state() -> Literal["pending", "enforced"]:
    """`enforced` once every live replica runs `AUDIENCE_MIGRATION` or later, so each
    narrows a content read by its audience; `pending` before, and when the fleet cannot
    be read. Kept `instances.FLEET_CACHE_S` in this process, a failed read for no later
    call."""
    return "enforced" if await instances.fleet_at_cached(AUDIENCE_MIGRATION) else "pending"


__all__ = [
    "AUDIENCE_HEADER",
    "AUDIENCE_MIGRATION",
    "SELF",
    "Audience",
    "AudienceWithheld",
    "Reach",
    "audience_allows",
    "audience_cut",
    "audience_namespaces",
    "audience_reads",
    "audience_role",
    "bound",
    "caller_only",
    "counting_uncounted",
    "coverage_delegation",
    "current",
    "for_token",
    "header_names_audience",
    "login_handle",
    "narrowed",
    "note_served",
    "note_uncounted",
    "note_unlisted",
    "note_withheld",
    "parse_audience",
    "person_of",
    "rebound",
    "resolve",
    "sent_argument",
    "state",
    "token_bound",
    "withheld_counts",
    "withheld_namespaces",
]
