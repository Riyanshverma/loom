"""A reader that lists, fetches and checks removals through a read mapping, and runs the
mapping's live operations, over a `Binder`: the transport that sends each call of the
mapping to the upstream, a protocol server's tools (`readers/mcp_mapped.py`) or HTTP
requests to an origin (`readers/http_mapped.py`). `MappedSite` is what the service's
reader classes of the two share.

The mapping names the calls, pins them and says how a result is read. The reader holds
no credential and no organization: its binder is its whole reach. A call that changed,
a result cut short and a result the mapping cannot read all refuse; none becomes a
partial document.

Every call ends by its own deadline, `call_timeout_s` after it starts and never past
the step's. A step of the turn (a page of the listing, a fetch) may make more than one
call: the pages of a listing level, a listing page asked again smaller
(`page_step.call_stepping`) or read in parts at that size, and the follow-ups of a
fetch. The turn's share of its upstream budget allows a step's first call, and the
reader awaits `before_call` before each call after it, and before every call of a
removal check, which is no step of the turn (`sync_types.CallsPerStep`). The
mapping's `pacing` spaces every call at the upstream's own rate as well, with at most
its `concurrency` in flight, so the slower of the two holds, and a call's deadline
starts once its wait is over. A call whose wait would reach the step's deadline is not
sent (`sync_types.StepSpent`). A service's protocol session sends requests of its own
beside the calls, its opening and tool listing, so it spaces and ends each of its
requests itself, and the reader ends a call through it by the step's deadline alone
(`Binder.spaces_requests`). A reader class holds one `Spacing` for every reader and
session it builds, so the pace holds across the readers of a turn, its live checks and
live operations included, across the turns a service runs at once, and from one turn
to the next.

An answer is read in one order: the mapping's error states first, which end the turn;
then a listing's expired cursor, the mapped denial and the transport's own class of an
answer that holds no value.

A mapping with a field profile (`fields`) has each fetched record read through it before
any path of the fetch is, and a record it cannot be applied to refuses with
`profile_refused`. The document is then built from the profiled record alone: without a
text path its text is the record's rendering, and the listing gives it only its walk's
id, revision and modified time, never a title, link, author or creation time that did
not pass the profile.

A mapping declares how a removal reads: the mapped not-found answer to a fetch, and under
version 2 a tombstone, on a listed item, whose id the page reports `gone`, or on a fetched
record. `removed` answers `gone` on them alone. A version 2 mapping's removals and complete
listings are evidence only once the conformance harness proved them for its digest
(`removal_needs_proof`): the turn decides that from its claim. A failure of a follow-up
call of a fetch is marked as such (`ReaderError.follow_up`).

A mapping that names the upstream API version it was reviewed against (`api_version`)
has its binder compare it with the version the upstream reports, where the mapping says
the upstream reports it: another version ends the turn `api_version_changed`
(`check_version`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
from abc import ABC, abstractmethod
from collections import abc
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, Protocol
from urllib.parse import quote, urljoin

import httpx

from .._mcp_transport import resolve_public_address
from .._syntax import MAX_METADATA_BYTES, canonical, https_origin, link_origin
from ..field_profile import FieldCounts, NonFinite, TooLarge, Unappliable, render
from ..mapping import (
    PARAM,
    PLACEHOLDER,
    Call,
    Fetch,
    HttpCall,
    Level,
    Listing,
    LiveOp,
    Mailboxes,
    Mapping,
    Matcher,
    Pagination,
    PathSpec,
    TextFrame,
    Tombstone,
    ToolCall,
    load,
    named,
)
from ..mapping_read import (
    at,
    date_at,
    effective_revision,
    error_state,
    every,
    found,
    matches,
    next_cursor,
    optional,
    result_value,
    size,
    strings,
    transport,
    utc,
    written,
)
from ..page_step import NO_STEP, PageStep, call_stepping
from ..sync_binding import SyncBinding
from ..sync_types import Listed, Page, ReaderError, StepSpent, SyncAccess, SyncDocument
from ..upstream_http import (
    REQUEST_TIMEOUT_S,
    PinnedOrigin,
    Resolver,
    SiteTransport,
    Spacing,
    Token,
    loop_time,
)
from .html_text import to_markdown

if TYPE_CHECKING:
    from ..conformance.fake_upstream import Recorded
    from ..service_backend import Profile

MAX_CHECKPOINT_BYTES = 4096
_TITLE_BYTES = 4096
# The characters of a reported API version a refusal carries at most, and what it
# carries for a version with a character that is no visible ASCII.
VERSION_SHOWN_MAX: Final = 64
UNPRINTABLE: Final = "unprintable"
# A page position of the offset and page number styles: a whole number.
_NUMBER: Final = re.compile(r"0|[1-9][0-9]{0,8}")
# The template member a follow-up reads a value of the fetch or the listing with.
_FROM: Final = "$from"


@dataclass(frozen=True, repr=False)
class Reply:
    """One upstream answer as the walk reads it: its structured value, the text of each
    of its content blocks, its error flag, the transport's own refusal of an answer that
    holds no value (None for a success), the next page a `Link` header names ('' for
    none) and the URL of the request it answers ('' for a tool call)."""

    structured: Any
    texts: list[str]
    is_error: bool
    refusal: ReaderError | None = None
    next_link: str = ""
    url: str = ""

    def value(self, mode: str) -> Any:
        """The value the answer holds, read as `mode` says (`result_value`)."""
        return result_value(self.structured, self.texts, mode)


class Binder(Protocol):
    """One transport of the mapped reader. A failure raises `ReaderError`."""

    # True: the transport spaces each of its requests by the mapping's pacing and ends
    # each by its own deadline, as a protocol session does: it sends requests of its own
    # beside the calls, its opening and tool listing. False: the reader spaces and ends
    # each call, which is one request.
    spaces_requests: bool

    async def verify(self, deadline: float) -> None:
        """Refuse `mapping_changed` unless the upstream serves every call the mapping
        pins as it pins it, by `deadline`. The reader awaits it before its first call,
        ended as a call is."""
        ...

    async def call(
        self,
        call: Call,
        values: abc.Mapping[str, Any],
        deadline: float,
        *,
        marker: str = PLACEHOLDER,
        link: str = "",
    ) -> Reply:
        """The upstream's answer to `call`, its template filled with `values` at its
        `marker` placeholders. `link` is a link the upstream named for a listing's next
        page, resolved against the page that named it, which an HTTP request asks in
        place of the call's path and query. A call the mapping does not hold raises
        `tool_not_allowed`, and one a binder that spaces its own requests would start
        only at or past `deadline` raises `StepSpent`: neither sends a request."""
        ...


def check_version(approved: str, reported: Any) -> None:
    """Refuse `api_version_changed` when the version the upstream reported is not
    `approved`, the one the mapping was reviewed against. A number reads as JSON writes
    it, and a missing or other value as none. The refusal's detail is the reported
    version cut to VERSION_SHOWN_MAX visible ASCII characters, UNPRINTABLE for one with
    any other character, '' for none: never more of the upstream's text."""
    if isinstance(reported, str):
        text = reported.strip()
    elif isinstance(reported, int | float) and not isinstance(reported, bool):
        text = json.dumps(reported)
    else:
        text = ""
    if text == approved:
        return
    shown = text[:VERSION_SHOWN_MAX] if all(33 <= ord(c) <= 126 for c in text) else UNPRINTABLE
    raise ReaderError("api_version_changed", detail=shown)


def _resolved(base: str, link: str) -> str | None:
    """The next page `link` names, resolved against `base`, the URL of the page that
    named it, as RFC 3986 resolves a relative reference; None for no link."""
    link = link.strip()
    return urljoin(base, link) if link else None


async def _go() -> None:
    """`before_call` of a reader no turn paces."""


def _slot(
    spacing: Spacing, binder: Binder, deadline: float
) -> contextlib.AbstractAsyncContextManager[float]:
    """The slot of one call (`Spacing.slot`), which answers when the call ends: the
    step's deadline alone for a binder that spaces and ends its own requests."""
    return contextlib.nullcontext(deadline) if binder.spaces_requests else spacing.slot(deadline)


def spacing_of(
    mapping: Mapping,
    *,
    timeout_s: float = REQUEST_TIMEOUT_S,
    clock: Callable[[], float] = loop_time,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Spacing:
    """The spacing of the requests to one upstream under `mapping`: at its `pacing`'s
    rate and concurrency, each ended `timeout_s` after it starts, on `clock` and waited
    with `sleep`."""
    pacing = mapping.pacing
    if pacing is None:
        return Spacing(timeout_s=timeout_s, clock=clock, sleep=sleep)
    return Spacing(
        1 / pacing.requests_per_second,
        concurrency=pacing.concurrency,
        timeout_s=timeout_s,
        clock=clock,
        sleep=sleep,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _access(value: Any, fetch: Fetch, checked_at: datetime) -> SyncAccess | None:
    """The access list at the fetch's access paths, read at `checked_at`; None when the
    mapping names no access path. A value missing at a named path refuses the
    document: it is never read without its list."""
    paths = fetch.access_paths()
    if all(path is None for path in paths):
        return None
    emails, groups, domains, anyone = paths
    everyone = False if anyone is None else at(value, anyone)
    if not isinstance(everyone, bool):
        raise ReaderError("protocol")
    return SyncAccess(
        emails=strings(value, emails),
        groups=strings(value, groups),
        domains=strings(value, domains),
        anyone=everyone,
        checked_at=checked_at.astimezone(UTC).isoformat(),
    )


def _lenient[**P](read: Callable[P, str], *args: P.args, **kwargs: P.kwargs) -> str:
    """What `read` reads, or '' where it refuses."""
    try:
        return read(*args, **kwargs)
    except ReaderError:
        return ""


def _identity(value: Any) -> str:
    if not isinstance(value, str) or not 0 < size(value) <= MAX_METADATA_BYTES:
        raise ReaderError("protocol")
    return value


def refuse(mapping: Mapping, reply: Reply, *, expired: Matcher | None = None) -> None:
    """Raise for an answer that holds no value, in order: an error state of the mapping,
    which ends the turn; `expired`, a listing's expired cursor; the mapped denial; the
    transport's own refusal."""
    is_error, texts = reply.is_error, reply.texts
    if (state := error_state(mapping, is_error=is_error, texts=texts)) is not None:
        raise state
    if matches(expired, is_error=is_error, texts=texts):
        raise _Expired
    if matches(mapping.denied, is_error=is_error, texts=texts):
        raise ReaderError("denied")
    if reply.refusal is not None:
        raise reply.refusal


# The failures of one mailbox's evidence call that cost only that mailbox.
_ONE_MAILBOX: Final = frozenset({"denied", "protocol", "too_large"})


def _named_value(value: Any, path: PathSpec | None, table: abc.Mapping[str, str]) -> str:
    """The table's name for the string at `path`; '' for an unmapped path, an absent value
    or one the table does not name."""
    return table.get(optional(value, path), "") if path is not None else ""


def _evidence(value: Any, block: Mailboxes) -> dict[str, str]:
    """One mailbox's evidence from the result of its call."""
    converted = block.converted_path is not None and (
        optional(value, block.converted_path) in block.converted_from_user
    )
    return {
        "type": _named_value(value, block.type_path, block.types),
        "converted_from": "user" if converted else "",
        "credential_scope": _named_value(value, block.scope_path, block.scopes),
    }


def _tombstoned(value: Any, tombstone: Tombstone | None) -> bool:
    """Whether `value` is marked removed: the value at the tombstone's path is one of
    its values, of the same JSON type. A path that reaches nothing marks nothing."""
    if tombstone is None:
        return False
    try:
        marked = found(value, tombstone.path)
    except ReaderError:
        return False
    return any(type(marked) is type(one) and marked == one for one in tombstone.equals)


def _sourced(call: Call, sources: dict[str, Any], values: dict[str, Any]) -> Call:
    """`call` with each `{"$from": {"call", "path"}}` of its template made a placeholder
    whose value `values` gets: the value at `path` in the result the `call` names, the
    fetch's or the listed item's; none when it reaches none."""

    def placed(node: Any) -> Any:
        if isinstance(node, dict):
            if set(node) == {_FROM}:
                source = sources.get(node[_FROM]["call"])
                name = f"{_FROM}{len(values)}"
                values[name] = None if source is None else found(source, node[_FROM]["path"])
                return {PLACEHOLDER: name}
            return {key: placed(inner) for key, inner in node.items()}
        if isinstance(node, list):
            return [placed(inner) for inner in node]
        return node

    if isinstance(call, ToolCall):
        return call.model_copy(update={"arguments": placed(call.arguments)})
    if call.body is None:
        return call
    return call.model_copy(update={"body": placed(call.body)})


def _reads(node: Any, source: str) -> bool:
    """Whether a template holds a `$from` member that reads the result `source` names."""
    if isinstance(node, dict):
        if set(node) == {_FROM}:
            return isinstance(node[_FROM], dict) and node[_FROM].get("call") == source
        return any(_reads(inner, source) for inner in node.values())
    if isinstance(node, list):
        return any(_reads(inner, source) for inner in node)
    return False


def _from_listing(mapping: Mapping) -> bool:
    """Whether a follow-up reads a value of the listed item."""
    return any(
        _reads(call.arguments if isinstance(call, ToolCall) else call.body, "listing")
        for call in (follow_up.call for follow_up in mapping.fetch.follow_ups)
    )


def _framed(raw: str, frame: TextFrame | None) -> str:
    if frame is None:
        return raw
    start, end = raw.find(frame.start), raw.rfind(frame.end)
    if start < 0 or end < start + len(frame.start):
        raise ReaderError("protocol")
    return raw[start + len(frame.start) : end]


def _stamp(when: datetime) -> str:
    """A UTC time as a checkpoint and a `since` argument spell it: to the second."""
    return when.isoformat(timespec="seconds").replace("+00:00", "Z")


def _decode(checkpoint: str | None) -> tuple[str | None, str | None, str | None, str | None]:
    """A checkpoint's `since`, `cursor`, `newest` and `started`."""
    if not checkpoint:
        return None, None, None, None
    try:
        if len(checkpoint.encode()) > MAX_CHECKPOINT_BYTES:
            raise ValueError
        data = json.loads(checkpoint)
        if not isinstance(data, dict) or set(data) != {"since", "cursor", "newest", "started"}:
            raise ValueError
        since, cursor = data["since"], data["cursor"]
        newest, started = data["newest"], data["started"]
        if any(
            part is not None and (not isinstance(part, str) or not part) for part in data.values()
        ):
            raise ValueError
        # A pending cursor, and only one, comes with the time its listing began.
        if (cursor is None) != (started is None):
            raise ValueError
    except (ValueError, RecursionError):
        raise ReaderError("protocol") from None
    for time in (since, newest, started):
        if time is not None:
            utc(time)
    return since, cursor, newest, started


def _encode(since: str | None, cursor: str | None, newest: str | None, started: str | None) -> str:
    """The checkpoint after a page: times and the listing's position, never document
    text. While a position is pending, `since` is the filter it was reached under,
    `newest` the newest modified time seen so far and `started` when the listing
    began."""
    checkpoint = json.dumps(
        {"since": since, "cursor": cursor, "newest": newest, "started": started},
        separators=(",", ":"),
    )
    # A position that does not fit is refused: a shortened one would resume elsewhere.
    if size(checkpoint) > MAX_CHECKPOINT_BYTES:
        raise ReaderError("protocol")
    return checkpoint


class _Expired(Exception):
    """A listing call answered that the position it was sent expired."""


class _PagesSpent(Exception):
    """The listing read the pages one call of `list_since` may read."""


@dataclass(frozen=True, slots=True)
class _Lister:
    """One level of a listing as the walk calls it: the listing itself (`depth` 0), or
    one of its levels below it. A `sized` level's call sends its page size, so a short
    page ends an offset or page number level, and a failing page may be asked again
    smaller."""

    depth: int
    call: Call
    result: Literal["structured", "json_text"]
    items_path: PathSpec
    id_path: PathSpec
    next_cursor_path: PathSpec | None
    pagination: Pagination | None
    sized: bool

    @classmethod
    def of(cls, level: Listing | Level, depth: int) -> _Lister:
        call = level.call() if isinstance(level, Listing) else level.call
        pagination = level.pagination
        return cls(
            depth,
            call,
            level.result,
            level.items_path,
            level.id_path,
            level.next_cursor_path,
            pagination,
            pagination is not None and "page_size" in named(call),
        )

    @property
    def page_size(self) -> int:
        """The size the mapping declares for the level's pages; 0 without pagination."""
        return self.pagination.page_size if self.pagination is not None else 0

    @property
    def style(self) -> str | None:
        """How the level goes on to its next page; None for a level of one page."""
        if self.pagination is not None:
            return self.pagination.style
        return "cursor" if self.next_cursor_path is not None else None


def _key(item: str) -> str:
    """The short digest a walk's position names an item by: an id may be too long to
    hold whole within the checkpoint's bound."""
    return hashlib.sha256(item.encode()).hexdigest()[:16]


# Where a frame of a walk stands: its page, the index of its item and that item's key,
# None past the page's items.
_Spot = tuple[str | None, int, str | None]


@dataclass(slots=True)
class _Frame:
    """A page of a level above the documents' one: where it was read, the ids it
    listed, the index of the one whose items are listed now and where the level's next
    page is, None for none."""

    position: str | None
    ids: list[str]
    index: int
    following: str | None

    @property
    def parent(self) -> str:
        return self.ids[self.index]

    @property
    def spot(self) -> _Spot:
        key = _key(self.parent) if self.index < len(self.ids) else None
        return self.position, self.index, key

    def find(self, index: int, key: str | None) -> int | None:
        """The index of the item a spot names on this page, read again: `index` while it
        lists that item there, else where it lists it now; None when it no longer lists
        it, or the spot was past the page's items."""
        if key is None:
            return None
        if index < len(self.ids) and _key(self.ids[index]) == key:
            return index
        return next((n for n, item in enumerate(self.ids) if _key(item) == key), None)


def _spots(stack: list[_Frame]) -> list[_Spot]:
    return [frame.spot for frame in stack]


def _walk_position(stack: list[_Frame], leaf: str | None) -> str:
    """The position of a listing with levels: where each frame stands, then the
    documents' next page."""
    return json.dumps({"at": _spots(stack), "next": leaf}, separators=(",", ":"))


def _read_walk(cursor: str | None, depth: int) -> tuple[list[_Spot], str | None]:
    """The spots and the documents' next page a position of `_walk_position` holds; none
    for None. A frame may be missing at the bottom: the walk reads its first page."""
    if cursor is None:
        return [], None
    try:
        data = json.loads(cursor)
        frames, leaf = data["at"], data["next"]
        if set(data) != {"at", "next"} or not isinstance(frames, list) or len(frames) > depth:
            raise ValueError
        read: list[_Spot] = []
        for frame in frames:
            position, index, key = frame
            if not (position is None or isinstance(position, str)) or type(index) is not int:
                raise ValueError
            if index < 0 or not (key is None or isinstance(key, str)):
                raise ValueError
            read.append((position, index, key))
        if not (leaf is None or (isinstance(leaf, str) and len(read) == depth)):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ReaderError("protocol") from None
    return read, leaf


def _listed(value: Any, path: PathSpec) -> list[Any]:
    """The items a listing answer holds at `path`; `protocol` for anything but a list."""
    listed = at(value, path)
    if not isinstance(listed, list):
        raise ReaderError("protocol")
    return listed


def _number(position: str | None, first: int) -> int:
    """The offset or page number a position holds; `first` for the first page."""
    if position is None:
        return first
    if not _NUMBER.fullmatch(position):
        raise ReaderError("protocol")
    return int(position)


class MappedReader:
    """One source read through one mapping over `binder`. `items` are the registration's
    selected ids, listed when the mapping has no listing; `scope` is the container a
    listing names; `now` reads the wall clock, the system's by default; `spacing` starts
    and ends each call of a binder that does not space its own requests, by default at
    the mapping's pacing on the running loop's clock; `step` is how a failing listing
    page whose call sends its page size is asked again smaller
    (`page_step.call_stepping`), its pauses waited on the spacing's clock. A reader
    lives for one turn: what it listed and read is its evidence."""

    budgeted: ClassVar[bool] = True

    def __init__(
        self,
        mapping: Mapping,
        binder: Binder,
        *,
        items: list[str],
        scope: str,
        now: Callable[[], datetime] | None = None,
        spacing: Spacing | None = None,
        step: PageStep = NO_STEP,
    ) -> None:
        self._mapping = mapping
        listing = mapping.listing
        self._listers = (
            [
                _Lister.of(listing, 0),
                *(_Lister.of(level, depth) for depth, level in enumerate(listing.levels, 1)),
            ]
            if listing is not None
            else []
        )
        # A version 2 mapping reads its dates in their declared format, and when its
        # listing maps a link a moved link is a new revision of the document.
        self._v2 = mapping.version == 2
        # A document a whole listing no longer names is gone from the scope. Under a
        # version 2 mapping that, as each removal the reader reads, is evidence only once
        # the conformance harness proved it (`sync_types.RemovalNeedsProof`).
        self.absence_retires = True
        self.removal_needs_proof = self._v2
        self._moves = self._v2 and listing is not None and listing.link_path is not None
        self._binder = binder
        self._items = list(items)
        self._scope = scope
        self._now = now or _utc_now
        self._spacing = spacing or spacing_of(mapping)
        self._step = step
        # The size a level's pages are asked at once one of them answered at a smaller
        # size: kept for the rest of the turn.
        self._sizes: dict[int, int] = {}
        # Set by the turn: awaited before each call of a step after its first.
        self.before_call: Callable[[], Awaitable[None]] = _go
        # The calls this reader handed to its binder (`_call`).
        self.calls = 0
        # Whether the turn allowed a step whose first call is still to be sent.
        self._stepped = False
        self._verified = False
        # The pages `list_since` may read still; a page's retries and parts count as one.
        self._pages_left = 0
        # What this reader's listing said of each id; a fetch falls back on it.
        self._listed: dict[str, Listed] = {}
        # Each listed item as the upstream wrote it, kept only for a follow-up that reads it.
        self._keeps_items = _from_listing(mapping)
        self._raw: dict[str, Any] = {}
        # The ids this reader's listing or fetch read with their tombstone: `removed`
        # answers them `gone`.
        self._tombstoned: set[str] = set()
        # The last document this reader read. A not-found answer is a removal only
        # while the scope still answers: the listing names an item again, or this
        # document reads again. Otherwise it may be a lost connection.
        self._read: str | None = None
        self._profile = mapping.fields.profile if mapping.fields is not None else None
        # The profile each document is read through, '' for none, and what it did over
        # the turn's fetches (`sync_types.Profiled`).
        self.fields_digest = self._profile.digest if self._profile is not None else ""
        self.field_counts = FieldCounts()

    async def _call(
        self,
        call: Call,
        values: abc.Mapping[str, Any],
        deadline: float,
        *,
        link: str = "",
        marker: str = PLACEHOLDER,
    ) -> Reply:
        """One call, once the turn's share and the mapping's pacing allow it, ended by
        its own deadline. The first call of the turn verifies the mapping's calls first.
        A binder that spaces its own requests spaces and ends each of them, so the call
        ends by the step's deadline alone. `calls` counts each call handed to the
        binder, except one the mapping does not hold (`tool_not_allowed`) or one its
        pace would start only past the deadline (`StepSpent`): the binder sends no
        request for either (`Binder.call`)."""
        if self._stepped:
            self._stepped = False
        else:
            await self.before_call()
        binder = self._binder
        try:
            async with _slot(self._spacing, binder, deadline) as ends:
                await self._verify(ends)
                self.calls += 1
                try:
                    async with asyncio.timeout_at(ends):
                        return await binder.call(call, values, ends, marker=marker, link=link)
                except ReaderError as e:
                    if e.code == "tool_not_allowed" or isinstance(e, StepSpent):
                        self.calls -= 1
                    raise
        except TimeoutError:
            raise ReaderError("timeout") from None

    def paced_s(self) -> float:
        """`sync_types.Paced`, read from the spacing of the mapping's pacing."""
        return self._spacing.paced_s()

    async def _verify(self, deadline: float) -> None:
        """Verify the mapping's calls (`Binder.verify`) once a turn, ended by `deadline`
        and, through a binder that does not end its own requests, the spacing's
        `timeout_s` after it starts at the latest, as a call is."""
        if self._verified:
            return
        binder, spacing = self._binder, self._spacing
        ends = deadline
        if not binder.spaces_requests:
            ends = min(deadline, spacing.clock() + spacing.timeout_s)
        try:
            async with asyncio.timeout_at(ends):
                await binder.verify(ends)
        except TimeoutError:
            raise ReaderError("timeout") from None
        self._verified = True

    def _link(self, link: str) -> str:
        """The link when it is https on an approved origin, else no link."""
        return link if link and link_origin(link) in self._mapping.link_origins else ""

    async def _page(
        self,
        lister: _Lister,
        values: abc.Mapping[str, Any],
        position: str | None,
        deadline: float,
        *,
        counted: bool = True,
    ) -> tuple[list[Any], str | None]:
        """The items of the page of `lister` at `position`, None for its first page, and
        the position of the page after it, None at the level's end. A page past the
        pages the turn has left raises `_PagesSpent`; one read again to resume is not
        `counted`. An offset or page number level ends at an empty page, or at a short
        one when its call names the page size.

        A level whose call names the page size asks a failing page again smaller
        (`_ask_stepping`). An offset or a cursor holds at any size, and a page number
        level reads a page asked smaller in parts (`_numbered_page`). A link names its
        own size: a page after the first is asked again at it."""
        if counted:
            if not self._pages_left:
                raise _PagesSpent
            self._pages_left -= 1
        style, pagination = lister.style, lister.pagination
        listing = self._mapping.listing
        expired = listing.expired_cursor if listing is not None and position else None
        if style == "page_number" and lister.sized:
            return await self._numbered_page(
                lister, values, _number(position, 1), deadline, expired
            )
        sent: dict[str, Any] = dict(values)
        link = ""
        if style == "cursor":
            sent["cursor"] = position
        elif style == "offset":
            sent["offset"] = _number(position, 0)
        elif style == "page_number":
            sent["page"] = _number(position, 1)
        elif style is not None:
            link = position or ""
        ask = partial(self._ask, lister, sent, deadline=deadline, expired=expired, link=link)
        reply, asked, _ = await self._ask_stepping(lister, ask, deadline, resizable=not link)
        value = reply.value(lister.result)
        listed = _listed(value, lister.items_path)
        following: str | None = None
        ended = not listed or (lister.sized and len(listed) < asked)
        if style == "cursor":
            following = next_cursor(value, lister.next_cursor_path) or None
        elif style == "offset" and not ended:
            following = str(sent["offset"] + len(listed))
        elif style == "page_number" and not ended:
            following = str(sent["page"] + 1)
        elif style == "link_header":
            following = _resolved(reply.url, reply.next_link)
        elif style == "next_url" and pagination is not None:
            following = _resolved(reply.url, optional(value, pagination.next_url_path))
        if following is not None and following == position:
            raise ReaderError("protocol")
        return listed, following

    async def _numbered_page(
        self,
        lister: _Lister,
        values: abc.Mapping[str, Any],
        page: int,
        deadline: float,
        expired: Matcher | None,
    ) -> tuple[list[Any], str | None]:
        """The items of page `page` of a page number level whose call names the page
        size, and the position of the page after it, None at the level's end. A page
        number names a page of the size asked, so a page asked smaller is read whole, in
        parts: each part is the smaller page that holds the page's next item, less the
        items before that item and past the page's end. The parts are one page of the
        turn and share its retries, and the position after them is the next page at the
        declared size."""
        declared = lister.page_size
        listed: list[Any] = []
        tries = 0
        while True:
            item = (page - 1) * declared + len(listed)  # the page's next item to read
            ask = partial(self._ask, lister, values, deadline=deadline, expired=expired, item=item)
            reply, asked, tries = await self._ask_stepping(lister, ask, deadline, tries=tries)
            part = _listed(reply.value(lister.result), lister.items_path)
            ended = len(part) < asked
            if asked == declared:
                listed = part  # the whole page, at the declared size
                break
            skip = item % asked
            listed += part[skip : skip + declared - len(listed)]
            if ended or len(listed) == declared:
                break
        return listed, None if ended else str(page + 1)

    async def _ask(
        self,
        lister: _Lister,
        values: abc.Mapping[str, Any],
        size: int,
        *,
        deadline: float,
        expired: Matcher | None,
        link: str = "",
        item: int | None = None,
    ) -> Reply:
        """The answer to one call of `lister` with `values`, at `size` entries a page,
        and for a page number level read in parts, the page at that size that holds
        `item`. An answer the mapping refuses raises (`refuse`)."""
        sent = dict(values)
        if lister.pagination is not None:
            sent["page_size"] = size
        if item is not None:
            sent["page"] = item // size + 1
        reply = await self._call(lister.call, sent, deadline, link=link)
        refuse(self._mapping, reply, expired=expired)
        return reply

    async def _ask_stepping(
        self,
        lister: _Lister,
        ask: Callable[[int], Awaitable[Reply]],
        deadline: float,
        *,
        resizable: bool = True,
        tries: int = 0,
    ) -> tuple[Reply, int, int]:
        """`ask`'s answer to a page of `lister`, the page size it answered at and the
        tries the page asked again, the `tries` its earlier parts spent included. A level
        whose call names the page size asks a failing page again smaller
        (`page_step.call_stepping`), from the size its last page answered at, and keeps
        a smaller size that answered for its later pages of the turn; a page that is not
        `resizable` is asked again at its size."""
        declared = lister.page_size
        if not lister.sized:
            return await ask(declared), declared, tries
        # Verified apart from the page: a smaller page does not answer a failure of the
        # verification, and the level would keep the smaller size for nothing.
        await self._verify(deadline)
        reply, asked, tries = await call_stepping(
            ask,
            size=self._sizes.get(lister.depth, declared),
            step=self._step,
            deadline=deadline,
            clock=self._spacing.clock,
            sleep=self._spacing.sleep,
            resizable=resizable,
            tries=tries,
        )
        if asked < declared:
            self._sizes[lister.depth] = asked
        return reply, asked, tries

    async def _ids(
        self,
        depth: int,
        stack: list[_Frame],
        values: abc.Mapping[str, Any],
        position: str | None,
        deadline: float,
        *,
        counted: bool = True,
    ) -> _Frame:
        """The page at `position` of the level `depth` above the documents' one, under
        the item the frame above it lists now."""
        lister = self._listers[depth]
        parent = {"parent": stack[depth - 1].parent} if depth else {}
        listed, following = await self._page(
            lister, {**values, **parent}, position, deadline, counted=counted
        )
        return _Frame(
            position, [_identity(at(item, lister.id_path)) for item in listed], 0, following
        )

    async def _settle(
        self, stack: list[_Frame], values: abc.Mapping[str, Any], deadline: float
    ) -> bool:
        """Point each frame of `stack` at an item, from the top: a frame past its page's
        items reads its level's next page, or gives way to the next item of the frame
        above it; a level with no frame reads its first page. False once the top level
        has no item left."""
        depth = len(self._listers) - 1
        while True:
            if stack and stack[-1].index >= len(stack[-1].ids):
                # The frame stays until its next page is read: a walk cut there resumes
                # at that page.
                following = stack[-1].following
                if following is not None:
                    level = len(stack) - 1
                    stack[-1] = await self._ids(level, stack, values, following, deadline)
                elif len(stack) == 1:
                    return False
                else:
                    stack.pop()
                    stack[-1].index += 1
                continue
            if len(stack) == depth:
                return True
            stack.append(await self._ids(len(stack), stack, values, None, deadline))

    async def _walk(
        self, values: abc.Mapping[str, Any], start: str | None, deadline: float
    ) -> AsyncIterator[tuple[list[Any], str | None]]:
        """The pages of the listing's documents from `start`, each with the position
        after it: None after the last. Past the pages one `list_since` may read, the walk
        ends with the position it reached, and with levels that may be a page of no
        items."""
        if len(self._listers) == 1:
            position = start
            try:
                while True:
                    listed, position = await self._page(
                        self._listers[0], values, position, deadline
                    )
                    yield listed, position
                    if position is None:
                        return
            except _PagesSpent:
                return
        documents = self._listers[-1]
        spots, leaf = _read_walk(start, len(self._listers) - 1)
        stack: list[_Frame] = []
        # The pages the position stands in are read again, to learn each parent: they
        # were counted when they were first read. Each parent is found by its key, where
        # its page lists it now. A page that no longer lists it ends the frames there:
        # the walk goes on with the item at its index, from that item's first page.
        for position, index, key in spots:
            frame = await self._ids(len(stack), stack, values, position, deadline, counted=False)
            listed_at = frame.find(index, key)
            frame.index = index if listed_at is None else listed_at
            stack.append(frame)
            if listed_at is None:
                leaf = None
                break
        reached = start
        try:
            while True:
                held = _spots(stack)
                if not await self._settle(stack, values, deadline):
                    yield [], None
                    return
                if _spots(stack) != held:
                    leaf = None  # another parent: its documents' listing starts at its first page
                parent = {"parent": stack[-1].parent}
                listed, leaf = await self._page(documents, {**values, **parent}, leaf, deadline)
                if leaf is None:
                    stack[-1].index += 1
                reached = _walk_position(stack, leaf)
                yield listed, reached
        except _PagesSpent:
            # The pages read on the levels above moved the walk on: the next call goes on
            # from there, at the first page of a parent it moved to.
            if _spots(stack) != held:
                leaf = None
            now = _walk_position(stack, leaf)
            if now != reached:
                yield [], now

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        listing = self._mapping.listing
        self._stepped = True
        if listing is None:
            # A selected source: the registration's items, which prove no absence.
            yield Page([Listed(item, "", "", "", "") for item in self._items], [], "", False)
            return
        since, cursor, newest, started = _decode(checkpoint)
        if full or not listing.changed_since:
            if since is not None:
                # A pending cursor was issued under that filter: the full listing restarts.
                cursor = None
            since = None
        if cursor is None:
            newest = None
        # A call that goes on from a cursor names only the rest of its listing.
        resumed = cursor is not None
        # A listing that resumes keeps the time it began at.
        if cursor is not None and started is not None:
            began = utc(started)
        else:
            began = self._now().astimezone(UTC)
        # The filter is sent as the listing writes its dates; the checkpoint keeps it in
        # ISO 8601.
        sent_since = None if since is None else written(since, listing.date_format)
        values = {"scope": self._scope, "since": sent_since}
        self._pages_left = self._mapping.limits.max_pages_per_turn
        documents = self._listers[-1]
        restarted = False
        while True:
            try:
                async for listed, position in self._walk(values, cursor, deadline):
                    items, gone = [], []
                    for raw in listed:
                        if _tombstoned(raw, listing.tombstone):
                            # Removed upstream: no document, and its id, when it reads, is
                            # reported gone.
                            with contextlib.suppress(ReaderError):
                                gone.append(_identity(at(raw, documents.id_path)))
                            continue
                        item = self._item(raw, listing, documents.id_path)
                        items.append(item)
                        if self._keeps_items:
                            self._raw[item.id] = raw
                    for item in items:
                        if item.modified_at:
                            when = utc(item.modified_at)
                            if newest is None or when > utc(newest):
                                newest = item.modified_at
                    self._listed.update((item.id, item) for item in items)
                    self._tombstoned.update(gone)
                    if position is not None:
                        checkpoint = _encode(since, position, newest, _stamp(began))
                        yield Page(items, gone, checkpoint, False, more=True)
                        self._stepped = True
                        continue
                    # A listing filtered by time names only what changed, and one that
                    # resumed only its last pages: neither is complete.
                    complete = listing.complete and since is None and not resumed
                    if listing.changed_since and newest is not None:
                        try:
                            margin = timedelta(seconds=listing.lag_s)
                            since = _stamp(min(utc(newest), began) - margin)
                        except OverflowError:
                            # A newest time with no margin before it is no modified time.
                            raise ReaderError("protocol") from None
                    yield Page(items, gone, _encode(since, None, None, None), complete)
                return
            except _Expired:
                # The listing starts over, once.
                if restarted:
                    raise ReaderError("protocol") from None
                restarted, cursor, resumed = True, None, False

    def _item(self, item: Any, listing: Listing, id_path: PathSpec) -> Listed:
        """One listed item. Under version 2 its times are read in the listing's
        `date_format`, and its revision carries its link when the listing maps one. A
        creation time or an author that does not read is empty: neither drives the
        walk, so one item's value never fails the listing."""
        if self._v2:
            modified = date_at(item, listing.modified_path, listing.date_format)
        else:
            modified = optional(item, listing.modified_path)
        revision = optional(item, listing.revision_path)
        link = self._link(optional(item, listing.link_path))
        return Listed(
            id=_identity(at(item, id_path)),
            revision=effective_revision(revision, link) if self._moves else revision,
            modified_at=modified,
            title=optional(item, listing.title_path),
            link=link,
            created_at=_lenient(date_at, item, listing.created_path, listing.date_format),
            author=_lenient(optional, item, listing.author_path),
        )

    def _revision(self, revision: str, listed: Listed | None, text: str) -> str:
        """The fetched document's revision: its own, the listed one, or its text's
        SHA-256, in that order. When the listing's link moves revisions, the listed
        link is folded in, so the listing and the fetch name one revision a state."""
        link = listed.link if self._moves and listed is not None else ""
        if revision:
            return effective_revision(revision, link)
        if listed is not None and listed.revision:
            return listed.revision
        return effective_revision(hashlib.sha256(text.encode()).hexdigest(), link)

    async def _followed(self, document_id: str, value: Any, deadline: float) -> Any:
        """The fetched record with each follow-up's result at `follow_ups.<name>`, the
        follow-ups called in order."""
        follow_ups = self._mapping.fetch.follow_ups
        if not follow_ups:
            return value
        if not isinstance(value, dict):
            raise ReaderError("protocol")
        sources = {"fetch": value, "listing": self._raw.get(document_id)}
        results: dict[str, Any] = {}
        for follow_up in follow_ups:
            values: dict[str, Any] = {"document_id": document_id, "scope": self._scope}
            try:
                call = _sourced(follow_up.call, sources, values)
                reply = await self._call(call, values, deadline)
                refuse(self._mapping, reply)
                results[follow_up.name] = reply.value(follow_up.result)
            except ReaderError as e:
                e.follow_up = True
                raise
        return {**value, "follow_ups": results}

    async def _document(
        self, document_id: str, reply: Reply, counts: FieldCounts, deadline: float
    ) -> SyncDocument:
        """The document a fetch's `reply` holds, with its follow-ups; what a field
        profile did adds to `counts`."""
        fetch, listed = self._mapping.fetch, self._listed.get(document_id)
        refuse(self._mapping, reply)
        if matches(self._mapping.removed.not_found, is_error=reply.is_error, texts=reply.texts):
            # No document; `removed` is the call that reports the id gone.
            raise ReaderError("protocol")
        marker = fetch.truncated_marker
        if marker is not None:
            read = reply.texts
            if fetch.result == "structured":
                read = [canonical(reply.structured).decode()]
            if any(marker in text for text in read):
                raise ReaderError("too_large")
        value = reply.value(fetch.result)
        if _tombstoned(value, fetch.tombstone):
            # No document; `removed` is the call that reports the id gone.
            self._tombstoned.add(document_id)
            raise ReaderError("not_found")
        value = await self._followed(document_id, value, deadline)
        title = link = revision = modified = created = author = ""
        tags: tuple[str, ...] = ()
        access: SyncAccess | None = None
        mime_type = fetch.media_type
        profile = self._profile
        if profile is not None:
            try:
                value = profile.apply(value, counts)
            except Unappliable:
                raise ReaderError("profile_refused") from None
        # The listing's entry fills what the fetch left empty. Under a field profile only
        # its revision and modified time do, which the walk compares and no field of the
        # record holds: its title, link, creation time and author did not pass.
        fills = profile is None
        if fetch.result == "text":
            text = _framed(value, fetch.text_frame)
            if fetch.title_regex is not None:
                head = value.encode()[:_TITLE_BYTES].decode(errors="ignore")
                match = re.search(fetch.title_regex, head)
                title = match.group(1) if match else ""
        else:
            assert fetch.id_path is not None  # checked by load
            if _identity(at(value, fetch.id_path)) != document_id:
                raise ReaderError("protocol")
            if fetch.text_path is None:  # a profiled record; load refuses it otherwise
                try:
                    text = render(value, self._mapping.limits.max_text_bytes)
                except TooLarge:
                    raise ReaderError("too_large") from None
                except NonFinite:
                    raise ReaderError("protocol") from None
                mime_type = "text/plain"
            else:
                text = at(value, fetch.text_path)
            if not isinstance(text, str):
                raise ReaderError("protocol")
            title = optional(value, fetch.title_path)
            link = self._link(optional(value, fetch.link_path))
            revision = optional(value, fetch.revision_path)
            tags = every(value, fetch.tags_path)
            access = _access(value, fetch, self._now())
            modified = date_at(value, fetch.modified_path, fetch.date_format)
            created = date_at(value, fetch.created_path, fetch.date_format)
            author = optional(value, fetch.author_path)
        dropped: tuple[tuple[str, int], ...] = ()
        if mime_type == "text/html":
            converted = to_markdown(text)
            text, mime_type, dropped = converted.text, "text/markdown", converted.dropped
            title = title or converted.title
        if size(text) > self._mapping.limits.max_text_bytes:
            raise ReaderError("too_large")
        if not link and listed and fills:
            link = listed.link
        if not link and fetch.link_template is not None:
            link = self._link(fetch.link_template.replace("{id}", quote(document_id, safe="")))
        return SyncDocument(
            id=document_id,
            title=title or (listed.title if listed and fills else "") or document_id,
            text=text,
            link=link,
            revision=self._revision(revision, listed, text),
            modified_at=modified or (listed.modified_at if listed else ""),
            tags=tags,
            mime_type=mime_type,
            access=access,
            created_at=created or (listed.created_at if listed and fills else ""),
            author=author or (listed.author if listed and fills else ""),
            fields_digest=self.fields_digest,
            dropped=dropped,
        )

    async def _fetch(self, document_id: str, deadline: float) -> Reply:
        values = {"document_id": _identity(document_id), "scope": self._scope}
        return await self._call(self._mapping.fetch.call(), values, deadline)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        self._stepped = True
        reply = await self._fetch(document_id, deadline)
        document = await self._document(document_id, reply, self.field_counts, deadline)
        self._read = document_id
        return document

    async def _still_reads(self, document_id: str, deadline: float) -> bool:
        """Whether the scope answers now as it answered this reader before: its listing
        names an item again, or the document this reader read last reads again. That
        document is no evidence when it is the one asked about, and no earlier one is
        tried. An empty page is no evidence: a lost connection may list nothing."""
        listing = self._mapping.listing
        if listing is not None and self._listed:
            try:
                reply = await self._call(listing.call(), {"scope": self._scope}, deadline)
                refuse(self._mapping, reply)
                listed = at(reply.value(listing.result), listing.items_path)
                if isinstance(listed, list) and listed:
                    _identity(at(listed[0], listing.id_path))
                    return True
            except ReaderError as e:
                if e.code == "rate_limited":
                    raise
        if self._read is None or self._read == document_id:
            return False
        # A check reads no document for the turn: what its profile did is not counted.
        await self._document(
            self._read, await self._fetch(self._read, deadline), FieldCounts(), deadline
        )
        return True

    async def mailbox_evidence(self, *, deadline: float) -> list[dict[str, Any]]:
        """The evidence of every mailbox the mapping names, one call each, in its order: its
        type, whether it was converted from a user mailbox and what the credential reaches,
        each '' when unreported. A mailbox whose answer is a denial, an error, too large or
        no value is reported `failed`, which keeps the evidence the server holds; any other
        failure (a timeout, a rate limit, a tool not advertised as pinned) is raised and ends
        the turn with its error before any document is read, as a failed listing does, and
        the last commit then carries no evidence, so the server keeps what it holds. Each
        call waits for the turn's share first, as a removal check's calls do
        (`sync_types.CallsPerStep`). None named, none read."""
        block = self._mapping.mailboxes
        if block is None:
            return []
        self._stepped = False
        reported: list[dict[str, Any]] = []
        for address in block.addresses:
            try:
                reply = await self._call(
                    block.call, {"mailbox": address, "scope": self._scope}, deadline
                )
                refuse(self._mapping, reply)
                reported.append({"address": address, **_evidence(reply.value(block.result), block)})
            except ReaderError as e:
                if e.code not in _ONE_MAILBOX:
                    raise
                reported.append({"address": address, "failed": True})
        return reported

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """Whether the upstream still has the document. `gone` needs a removal the
        mapping declares: the tombstone of the item this reader's listing named, the
        tombstone of the fetched record, or the mapped not-found answer with a scope
        that answered this reader before it and answers again after it. A denial, a
        timeout and every other failure are `unknown`; the upstream's rate limit raises
        `rate_limited`, which ends the turn as at any step. Its first call awaits
        `before_call` too: the turn allows no step for the check, so a check that
        calls nothing, as for a tombstone this reader read, spends none
        (`sync_types.CallsPerStep`)."""
        if document_id in self._tombstoned:
            return "gone"
        if (
            self._mapping.removed.mode != "fetch_not_found"
            and self._mapping.fetch.tombstone is None
        ):
            return "unknown"
        self._stepped = False
        try:
            reply = await self._fetch(document_id, deadline)
            texts, is_error = reply.texts, reply.is_error
            if matches(self._mapping.removed.not_found, is_error=is_error, texts=texts):
                return "gone" if await self._still_reads(document_id, deadline) else "unknown"
            await self._document(document_id, reply, FieldCounts(), deadline)
        except ReaderError as e:
            if e.code == "rate_limited":
                raise
            return "gone" if document_id in self._tombstoned else "unknown"
        self._read = document_id
        return "present"


def profiled_mapping(
    profile: Profile, kind: Literal["tool", "http"], *, own_keys: frozenset[str] = frozenset()
) -> Mapping:
    """The mapping a mapped profile holds at `mapping`, each of whose calls goes by
    `kind`. The profile names an https origin, and of its reader's keys only `mapping`
    and `own_keys`. Its digest covers the mapping, so an edit of the mapping is a
    profile to approve again. Its words are claimed in its own `conformance` key, which
    a service qualifies, so a mapping that holds one is refused rather than left
    unread. `ValueError` names the rule a profile breaks, and `MappingRefused` the
    complexity budget's."""
    upstream = profile.upstream
    if upstream is None or not https_origin(upstream.origin):
        raise ValueError("a mapped profile names an https origin")
    if "mapping" not in profile.config or not profile.config.keys() <= {"mapping", *own_keys}:
        raise ValueError(f"a {profile.reader} profile holds its mapping and no other key")
    mapping = load(canonical(profile.config["mapping"]))
    if mapping.conformance is not None:
        raise ValueError("a mapped profile claims its words at $.conformance, not in its mapping")
    if transport(mapping) != kind:
        each_call = "calls a tool" if kind == "tool" else "is an HTTP request"
        raise ValueError(f"each call of a {profile.reader} profile's mapping {each_call}")
    return mapping


def bound_reader(
    mapping: Mapping,
    binder: Binder,
    binding: SyncBinding,
    *,
    now: Callable[[], datetime] | None = None,
    spacing: Spacing | None = None,
) -> MappedReader:
    """The reader of the source `binding` names, through `mapping` over `binder`, with
    `now` as its clock (`MappedReader`): a listed source lists its one container item,
    and a selected one reads its items. A failing listing page is asked again as the
    claim's page step says. A source whose selection the mapping does not serve is
    `mapping_changed`."""
    listed = {"listed": True, "selected": False}.get(binding.selection)
    listing = mapping.listing
    # A listed source needs the mapping's listing, and a selected one a mapping without
    # it: that reader would list an empty scope.
    if (
        listed is None
        or listed != (listing is not None)
        or binding.changed_since != (listing is not None and listing.changed_since)
    ):
        raise ReaderError("mapping_changed")
    if listed and len(binding.items) != 1:
        raise ReaderError("protocol")
    return MappedReader(
        mapping,
        binder,
        items=[] if listed else list(binding.items),
        scope=binding.items[0] if listed else "",
        now=now,
        spacing=spacing,
        step=binding.page_step,
    )


class MappedSite(ABC):
    """The reader class of a mapped profile, `{"reader", "origin", "credential_file"? or
    "credential"?, "mapping"}`, whose every call goes by its subclass's `kind`. Its
    credential is a token read from `credential_file`, or one `client_credentials` mints
    from the `credential` block, authenticated by a client secret (`client_secret`) or a
    signed assertion (`private_key_jwt`). `own_keys` are the reader keys the subclass's
    profile takes beside `mapping`, which its `_admit` reads, and `binder` the binder of
    one turn, whose calls go to the profile's origin with its credential. A profile it
    does not admit raises `ValueError`. `transport`, `resolve` and `sleep` are what each
    request is sent with, the origin's name resolved with and a wait of the mapping's
    pacing waited with, on `clock`; `call_timeout_s` bounds each call. One `spacing`
    paces every reader, session and live operation the class's binders serve, across the
    turns the worker runs at once; each reader keeps it through a share that counts its
    own turn's requests (`Spacing.share`). A replay builds a class of its own, not
    `paced`: a recording answers each request at once, so no request waits for the
    mapping's pacing."""

    kind: ClassVar[Literal["tool", "http"]]
    own_keys: ClassVar[frozenset[str]] = frozenset()

    def __init__(
        self,
        profile: Profile,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = resolve_public_address,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = loop_time,
        call_timeout_s: float = REQUEST_TIMEOUT_S,
        paced: bool = True,
    ) -> None:
        self.mapping = self._admit(profile)
        assert profile.upstream is not None  # checked by `profiled_mapping`
        self._upstream = profile.upstream
        self._transport = SiteTransport(transport)
        self._resolve, self._sleep = resolve, sleep
        self.call_timeout_s = call_timeout_s
        self.spacing = (
            spacing_of(self.mapping, timeout_s=call_timeout_s, clock=clock, sleep=sleep)
            if paced
            else Spacing(timeout_s=call_timeout_s, clock=clock)
        )

    @property
    def api_version(self) -> str:
        """The upstream API version the mapping was reviewed against, which a
        qualification report names; '' for none."""
        return self.mapping.approved_api_version

    def _admit(self, profile: Profile) -> Mapping:
        """The mapping `profile` holds (`profiled_mapping`). A subclass with `own_keys`
        reads them here too, raising `ValueError` for a value it does not admit."""
        return profiled_mapping(profile, self.kind, own_keys=self.own_keys)

    @abstractmethod
    def binder(self, origin: PinnedOrigin, token: Token | None, spacing: Spacing) -> Binder:
        """The binder of one turn: each call to `origin`, with `token` as the bearer
        token, and each request of a binder that spaces its own by `spacing`."""

    async def aclose(self) -> None:
        await self._transport.aclose()

    def turn_binder(self, spacing: Spacing | None = None) -> Binder:
        """The binder of one turn's calls: to a new pinned origin of the profile's, with
        its credential, spacing its own requests by `spacing`, the class's by default."""
        upstream = self._upstream
        origin = PinnedOrigin(
            upstream.origin,
            self._transport.get(),
            self._resolve,
            self._sleep,
            wait_s=self.call_timeout_s,
        )
        token = upstream.token if upstream.sends_credential else None
        return self.binder(origin, token, spacing or self.spacing)

    def reader(
        self, binding: SyncBinding, *, now: Callable[[], datetime] | None = None
    ) -> MappedReader:
        """The reader of one claimed source, its clock `now` (the system's by default).
        Its requests keep the class's pace, and its `paced_s` counts them alone."""
        spacing = self.spacing.share()
        return bound_reader(
            self.mapping, self.turn_binder(spacing), binding, now=now, spacing=spacing
        )


class MappedOperation:
    """A live operation of a mapping, as the conformance harness runs it
    (`conformance.harness.LiveOperation`). `binder_of` answers the binder of a recorded
    epoch, or of the upstream itself for None. `spacing` starts and ends a call of the
    upstream itself, as it does each call of the readers beside it; a recording answers
    at once, so a call of one waits for no pace."""

    def __init__(
        self,
        op: LiveOp,
        mapping: Mapping,
        binder_of: Callable[[Recorded | None], Binder],
        *,
        spacing: Spacing,
    ) -> None:
        self._op, self._mapping, self._binder_of = op, mapping, binder_of
        self._spacing = spacing

    @property
    def name(self) -> str:
        return self._op.name

    @property
    def deadline_s(self) -> float:
        return self._op.deadline_s

    @property
    def golden(self) -> abc.Mapping[str, Any]:
        return self._op.golden

    @property
    def result_schema(self) -> abc.Mapping[str, Any] | None:
        return self._op.result_schema

    def binding_read_only(self) -> bool:
        """Whether the binding only reads: a tool, which `run` calls only while the
        upstream advertises it read-only under the definition the mapping pins, or an
        HTTP request that is no POST, or a POST the mapping marks a read."""
        call = self._op.call
        return not isinstance(call, HttpCall) or call.method != "POST" or call.read_post

    async def run(
        self, params: abc.Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any:
        """The operation's answer to `params`: its call's result, read as `result` says
        and at `result_path` when the operation names one, under the mapping's result
        bound, its error states and its denial. A call the upstream does not serve as
        pinned refuses with `mapping_changed` before any call; the deadline raises
        TimeoutError, and a pace that lets the call start only past it `StepSpent`."""
        op = self._op
        binder = self._binder_of(upstream)
        # A recording answers at once: a call of one waits for no pace.
        slot = (
            _slot(self._spacing, binder, deadline)
            if upstream is None
            else contextlib.nullcontext(deadline)
        )
        async with slot as ends, asyncio.timeout_at(ends):
            await binder.verify(ends)
            reply = await binder.call(op.call, params, ends, marker=PARAM)
        refuse(self._mapping, reply)
        value = reply.value(op.result)
        return value if op.result_path is None else at(value, op.result_path)
