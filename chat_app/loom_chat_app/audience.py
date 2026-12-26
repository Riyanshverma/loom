"""Whom an answer in a conversation is read for, and where it goes.

`resolve` picks the audience and the delivery by the first rule that holds:

1. a direct conversation is answered in its thread under the asker's own reach;
2. one with a guest goes to the asker alone, in a direct message;
3. a public conversation is read under `audience.workspace`;
4. a private conversation `audience.map` lists is read under its group, once
   `MembershipCheck` found every member in it;
5. any other private conversation follows `audience.private`: the asker alone, or the
   principal it names.

A map entry that is not used, because the conversation is public or its check failed,
falls back to the rule after it and never to its group. A group with full members of the
workspace outside it, or with no count it may still use (`GroupCheck`), is not used for a
private conversation, and a public one is read under `everyone` instead unless
`audience.public_while_incomplete` keeps it.
Each fallback narrows what an answer may reach, or sends it to the asker alone.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal

from loom.audience import asker_note

from loom_chat_app import logs
from loom_chat_app.adapters.base import (
    TOO_MANY_PEOPLE,
    Adapter,
    ConversationKind,
    ConversationRef,
    Person,
    PlatformError,
)
from loom_chat_app.admission import ConversationFacts
from loom_chat_app.config import ASKER, AudienceConfig, LoomConfig, is_group
from loom_chat_app.loom_client import AnswerResult, LoomClient, LoomFailure, bounded
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Delivery, Store
from loom_chat_app.ttl_cache import TtlCache

# Persons per `identity.members_in` call, within its bound.
MEMBERS_IN_CHUNK: Final = 500
# Loom answers one boolean per call, so the group count halves a list with someone
# outside until each such person stands alone. It asks about the first half, and about
# the second only when the first holds someone too: from log2(500) to 2 * log2(500), 9
# to 18 calls, per outside person. The count stops at this many of them.
OUTSIDE_CAP: Final = 50
# After its first `BURST` calls, a periodic check makes one every `PACE_S`, 20 a minute:
# a third of Loom's default limit of membership checks per caller for the group count,
# and well under the platform's limit of conversation lookups for the map's read, so the
# turns keep the rest of either budget while a check runs.
BURST: Final = 20
PACE_S: Final = 3.0
# How long after a directory read that failed the next may start; a directory past the
# adapter's bound (`TOO_MANY_PEOPLE`) waits a whole period.
DIRECTORY_RETRY_S: Final = 60.0
# How many persons the directory does not hold are looked up at once.
LOOKUPS_AT_ONCE: Final = 8
# How long a turn with more members than that to look up waits for the directory's read
# in flight, when the directory was never read or is two periods old.
DIRECTORY_WAIT_S: Final = 30.0
# How many members one turn may look up alone while no directory under two periods old
# serves them: each lookup spends the budget every turn's check of its asker needs.
LOOKUPS_WITHOUT_DIRECTORY: Final = 4 * LOOKUPS_AT_ONCE
# The code a read of more members than that fails with.
DIRECTORY_UNREAD: Final = "directory_unread"
# The codes of a platform answer that lists no reader of a conversation, or no person of
# the workspace: the asker is both, so such an answer cannot be right.
NO_READERS: Final = "no_readers"
NO_PEOPLE: Final = "no_people"
_CACHE_MAX: Final = 10_000

Rule = Literal["direct", "guests", "workspace", "map", "private", "asker", "group_incomplete"]


@dataclass(frozen=True)
class Resolution:
    audience: str | None  # None: the asker's own reach, no audience sent
    delivery: Delivery
    # `audience.map` lists the conversation, and it is answered under another rule
    # because it is public or its membership check failed; a guest's rule is not counted.
    fallback: bool
    rule: Rule


def answer_place(delivery: Delivery) -> ir.Place | None:
    """Where a post that goes where the answer goes is placed: the asker's direct
    conversation with the app under `asker` delivery, else where its entry says."""
    return "dm" if delivery == "asker" else None


@dataclass(frozen=True)
class MemberResult:
    ok: bool
    reason: Literal[
        "ok",
        "became_public",
        "guest_member",
        "outside_member",
        "unmapped_member",
        "platform_failed",
        "lookup_failed",
    ]


@dataclass(frozen=True)
class GroupState:
    """How many full members of the workspace are outside a group, as last counted."""

    outside: int
    capped: bool = False  # the count stopped at `OUTSIDE_CAP`
    # False while no count it may use is stored: the group counts as incomplete.
    checked: bool = True
    failed: str = ""  # why the latest count failed, or `OVERDUE`; '' when it succeeded

    @property
    def count(self) -> str:
        return f"{OUTSIDE_CAP} or more" if self.capped else str(self.outside)


UNCHECKED: Final = GroupState(1, checked=False)
# Why a stored count is no longer used: none succeeded for two periods, and none runs now.
OVERDUE: Final = "count_overdue"


def _incomplete(group: str, groups: Mapping[str, GroupState]) -> bool:
    return groups.get(group, UNCHECKED).outside > 0


def reads_members(kind: ConversationKind, conversation: str, cfg: AudienceConfig) -> bool:
    """Whether `resolve` needs the conversation's members: not for a direct conversation,
    whose other party is the asker, nor for a private one the map does not list while
    `audience.private` sends its answers to the asker alone, whoever its members are."""
    if kind == "direct":
        return False
    return kind == "public" or conversation in cfg.map or cfg.private != ASKER


def resolve(
    facts: ConversationFacts,
    conversation: str,
    *,
    cfg: AudienceConfig,
    member: MemberResult | None,
    groups: Mapping[str, GroupState],
) -> Resolution:
    """The rules above, for an admitted conversation: `member` is the membership check of
    a mapped private conversation (None when none ran), `groups` each group's count."""
    if facts.kind == "direct":
        return Resolution(None, "thread", False, "direct")
    if facts.has_guests:
        return Resolution(None, "asker", False, "guests")
    mapped = conversation in cfg.map
    if facts.kind == "public":
        audience = cfg.workspace
        if (
            is_group(audience)
            and _incomplete(audience, groups)
            and cfg.public_while_incomplete == "everyone"
        ):
            audience = "everyone"
        return Resolution(audience, "thread", mapped, "workspace")
    if mapped and member is not None and member.ok:
        return Resolution(cfg.map[conversation], "thread", False, "map")
    if cfg.private == ASKER:
        return Resolution(None, "asker", mapped, "asker")
    if is_group(cfg.private) and _incomplete(cfg.private, groups):
        return Resolution(None, "asker", mapped, "group_incomplete")
    return Resolution(cfg.private, "thread", mapped, "private")


def echo_ok(answer: AnswerResult, res: Resolution, loom: LoomConfig) -> bool:
    """Whether the answer was read for the audience asked for, as Loom echoes it, and
    read no namespace outside the answer set. An answer that names no namespace read
    its home one alone."""
    if res.audience is not None and answer.audience != res.audience:
        return False
    read = answer.namespaces_read or (loom.namespace,)
    return set(read) <= {loom.namespace, *loom.namespaces}


def covers(answer_audience: str | None, post_audience: str | None) -> bool:
    """Whether an answer read for `answer_audience` may be posted where `post_audience`
    reads (None for either: the asker alone). An answer read for `public` may go
    anywhere, one read for `everyone` into a group's conversation, and any other only
    where its own audience reads: two groups say nothing of each other."""
    if answer_audience in (post_audience, "public"):
        return True
    return answer_audience == "everyone" and is_group(post_audience or "")


def withheld_note_due(answer: AnswerResult, res: Resolution) -> bool:
    """Whether Loom left out something the asker may read and the audience may not, as
    the SDK reads a reply's coverage (`loom.audience.asker_note`): items withheld for
    the audience or a label, or a source skipped or partly searched for the audience, as
    Loom marks a source fed by a namespace the audience cut. The coverage counts only
    what the asker may read, so an asker with nothing more never gets the note; and a
    direct conversation has no other reader."""
    return res.rule != "direct" and asker_note({"coverage": answer.coverage}) is not None


def screen_withheld_entry(answer: AnswerResult) -> str:
    """The entry that tells the asker alone why Loom's outbound screen held the answer back
    from the conversation: `withheld_by_screen_block` when it found what the organization
    keeps out of shared conversations, `withheld_by_screen` when it could not check the
    answer, or a value this app does not know; '' for an answer it did not withhold, one
    with text or whose coverage counts nothing withheld by the screen. Neither entry names
    a count or what was found."""
    if answer.text.strip():
        return ""
    withheld = (answer.coverage or {}).get("withheld")
    counts = withheld if isinstance(withheld, Mapping) else {}
    if _as_count(counts.get("screen")) <= 0:
        return ""
    return "withheld_by_screen_block" if answer.screen_withheld == "block" else "withheld_by_screen"


def _as_count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def readers(members: Iterable[Person]) -> list[Person]:
    """The members who read what is posted in their conversation: neither bots nor
    deactivated accounts."""
    return [p for p in members if not (p.is_bot or p.deactivated)]


class Directory:
    """The workspace's people and the conversations' members, per process.

    The people come from the platform's directory, read every `audience.group_check_s`,
    first by the readiness pass before the replica serves (`refresh`). On the turns' path
    the read runs in the background: a person is served as the last read found them while
    it is under two periods old, so a person's guest, deactivated and email flags may be
    that old. A person it does not hold is looked up alone, `LOOKUPS_AT_ONCE` at a time,
    as the adapter keeps them. A turn with more than that to look up because the
    directory was never read, or is two periods old, first waits up to `DIRECTORY_WAIT_S`
    for the read in flight, and a read that lands between lookups serves the rest. With
    none landed, a turn with more than `LOOKUPS_WITHOUT_DIRECTORY` to look up fails
    `DIRECTORY_UNREAD`. A read that fails, or lists no one (`NO_PEOPLE`), is tried again
    `DIRECTORY_RETRY_S` later, or a period later when the directory is past the adapter's
    bound (`TOO_MANY_PEOPLE`). A conversation's members are kept `membership_cache_s`."""

    def __init__(
        self,
        adapter: Adapter,
        cfg: AudienceConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._refresh_s = float(cfg.group_check_s)
        self._clock = clock
        self._people: dict[str, Person] = {}
        self._read_at = -math.inf  # when the last read succeeded
        self._next_at = 0.0  # when the next read may start
        self._reading: asyncio.Task[None] | None = None  # the read in flight, or the last
        self._members: TtlCache[ConversationRef, tuple[str, ...]] = TtlCache(
            cfg.membership_cache_s, _CACHE_MAX, clock=clock
        )

    def refresh(self) -> None:
        """Start the directory's read in the background once it is due."""
        if self._age() >= self._refresh_s:
            self._read()

    async def everyone(self) -> list[Person]:
        """Every person of the workspace, the directory read again when it is due;
        `PlatformError` when that read fails, whichever caller started it."""
        if self._age() >= self._refresh_s:
            await asyncio.shield(self._read())
        return list(self._people.values())

    async def member_ids(self, ref: ConversationRef, *, fresh: bool = False) -> tuple[str, ...]:
        """The platform user ids of the conversation's members, as kept or, when `fresh`,
        as the platform answers now; `PlatformError` when the lookup fails, which is not
        kept."""
        ids = None if fresh else self._members.get(ref)
        if ids is None:
            ids = tuple(await self._adapter.members(ref))
            self._members.put(ref, ids)
        return ids

    async def members(self, ref: ConversationRef, *, fresh: bool = False) -> list[Person]:
        """The conversation's members, as kept or, when `fresh`, as the platform answers
        now; `PlatformError` when a lookup fails, `DIRECTORY_UNREAD` when more than
        `LOOKUPS_WITHOUT_DIRECTORY` of them would be looked up alone."""
        ids = await self.member_ids(ref, fresh=fresh)
        self.refresh()
        found: dict[str, Person] = {}
        missing = self._serve(ids, found)
        if len(missing) > LOOKUPS_AT_ONCE and not self._serves():
            # Each lookup spends the platform's budget for them: the read serves all at once.
            await self._landed()
            missing = self._serve(missing, found)
            if len(missing) > LOOKUPS_WITHOUT_DIRECTORY and not self._serves():
                raise PlatformError(DIRECTORY_UNREAD, retryable=True)
        while missing:
            read_at = self._read_at
            batch, missing = missing[:LOOKUPS_AT_ONCE], missing[LOOKUPS_AT_ONCE:]
            looked_up = await asyncio.gather(
                *map(self._adapter.person, batch), return_exceptions=True
            )
            for user_id, person in zip(batch, looked_up, strict=True):
                if isinstance(person, BaseException):
                    raise person
                found[user_id] = person
            if self._read_at != read_at:
                missing = self._serve(missing, found)
        return [found[user_id] for user_id in ids]

    async def close(self) -> None:
        """Cancel the read in flight, at shutdown."""
        if self._reading is not None:
            self._reading.cancel()
            await asyncio.gather(self._reading, return_exceptions=True)

    def _age(self) -> float:
        return self._clock() - self._read_at

    def _serves(self) -> bool:
        """Whether the last read serves its people: it is under two periods old."""
        return self._age() < 2 * self._refresh_s

    def _serve(self, ids: Sequence[str], found: dict[str, Person]) -> list[str]:
        """Put in `found` each of `ids` the last read holds while it serves them; the
        others."""
        people = self._people if self._serves() else {}
        missing = []
        for user_id in ids:
            if (person := people.get(user_id)) is not None:
                found[user_id] = person
            else:
                missing.append(user_id)
        return missing

    async def _landed(self) -> None:
        """Wait up to `DIRECTORY_WAIT_S` for the read in flight. One that fails or runs
        longer leaves the members to their lookups."""
        if self._reading is not None and not self._reading.done():
            await asyncio.wait((self._reading,), timeout=DIRECTORY_WAIT_S)

    def _read(self) -> asyncio.Task[None]:
        """The read in flight; the last one while it failed and the next may not start
        yet, so awaiting it raises that failure again; else a new one. A failed read is
        logged however it started."""
        if self._reading is None or (self._reading.done() and self._clock() >= self._next_at):
            self._next_at = self._clock() + DIRECTORY_RETRY_S
            self._reading = asyncio.create_task(self._fill())
            self._reading.add_done_callback(_log_failed_read)
        return self._reading

    async def _fill(self) -> None:
        try:
            people = await self._adapter.everyone()
        except PlatformError as e:
            if e.code == TOO_MANY_PEOPLE:  # it fails the same way until the workspace shrinks
                self._next_at = self._clock() + self._refresh_s
            raise
        if not people:
            raise PlatformError(NO_PEOPLE, retryable=True)
        self._people = {p.user_id: p for p in people}
        self._read_at = self._clock()


def _log_failed_read(read: asyncio.Task[None]) -> None:
    if read.cancelled() or (e := read.exception()) is None:
        return
    logs.warning(
        "directory_read_failed", error=e.code if isinstance(e, PlatformError) else type(e).__name__
    )


_PLATFORM_FAILED: Final = MemberResult(False, "platform_failed")
_LOOKUP_FAILED: Final = MemberResult(False, "lookup_failed")


def _verified(person: Person) -> str:
    """The person's email when the platform confirmed it, else ''."""
    return person.email.strip() if person.email_verified else ""


class MembershipCheck:
    """Whether every person in a mapped private conversation is a member of its group,
    kept `audience.membership_cache_s` per conversation and group. A check reads who the
    members are afresh, so a member who joined or left counts within that time, and reads
    each one as the directory serves them (`Directory`), whose flags may be two
    `audience.group_check_s` old; a failed check is never kept."""

    def __init__(
        self,
        adapter: Adapter,
        directory: Directory,
        loom: LoomClient,
        cfg: AudienceConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._directory = directory
        self._loom = loom
        self._results: TtlCache[tuple[ConversationRef, str], MemberResult] = TtlCache(
            cfg.membership_cache_s, _CACHE_MAX, clock=clock
        )

    async def check(
        self,
        ref: ConversationRef,
        group: str,
        *,
        request_id: str,
        kind: ConversationKind | None = None,
    ) -> MemberResult:
        """`ok`; `became_public` for a conversation now public; `guest_member` when a
        guest of the workspace is a member, whose answer goes to the asker alone whatever
        Loom says; `unmapped_member` when a person has no verified email; `outside_member`
        when Loom finds one outside the group or names none; `platform_failed` when the
        platform did not answer or listed no reader (`NO_READERS`), and `lookup_failed`
        when Loom did not. The members a check reads are kept as `Directory.members`
        keeps them. `kind`: the conversation's kind as the platform answered it just now;
        the check is then made now whatever is kept, kept in its place, and reads the
        conversation no more."""
        if kind is None and (kept := self._results.get((ref, group))) is not None:
            return kept
        try:
            result = await self._check(ref, group, request_id, kind)
        except (PlatformError, LoomFailure) as e:
            logs.warning("membership_check_failed", error=e.code, request_id=request_id)
            return _PLATFORM_FAILED if isinstance(e, PlatformError) else _LOOKUP_FAILED
        self._results.put((ref, group), result)
        return result

    async def _check(
        self, ref: ConversationRef, group: str, request_id: str, kind: ConversationKind | None
    ) -> MemberResult:
        if (kind or (await self._adapter.conversation(ref)).kind) == "public":
            return MemberResult(False, "became_public")
        people = readers(await self._directory.members(ref, fresh=True))
        if not people:
            raise PlatformError(NO_READERS, retryable=True)
        if any(p.is_guest for p in people):
            return MemberResult(False, "guest_member")
        emails = [_verified(p) for p in people]
        if not all(emails):
            return MemberResult(False, "unmapped_member")
        for chunk in _chunks(emails):
            if not await self._loom.members_in(group, chunk, request_id=request_id):
                return MemberResult(False, "outside_member")
        return MemberResult(True, "ok")


def _chunks(emails: Sequence[str]) -> list[Sequence[str]]:
    return [emails[i : i + MEMBERS_IN_CHUNK] for i in range(0, len(emails), MEMBERS_IN_CHUNK)]


def _result_key(group: str) -> str:
    return f"group_check:{group}"


def _lease_key(group: str) -> str:
    return f"group_check_lease:{group}"


def _why(e: PlatformError | LoomFailure) -> str:
    """The code a failed check is stored and told under: Loom's reason, else the code."""
    return bounded((e.reason if isinstance(e, LoomFailure) else "") or e.code)


def _epoch(value: object) -> float:
    """A stored ISO time in seconds since the epoch; -inf when it cannot be read."""
    try:
        return datetime.fromisoformat(value).timestamp() if isinstance(value, str) else -math.inf
    except ValueError:
        return -math.inf


def _now_iso(clock: Callable[[], float]) -> str:
    """The time `clock` reads, as it is stored."""
    return datetime.fromtimestamp(clock(), UTC).isoformat()


async def _meta_row(store: Store, key: str) -> dict[str, Any]:
    """The JSON object stored under `key`; {} when none is, or it cannot be read."""
    stored = await store.meta_get(key)
    try:
        row = json.loads(stored) if stored is not None else None
    except ValueError:
        row = None
    return row if isinstance(row, dict) else {}


class _Paced:
    """A periodic check's calls under its lease: the first `BURST` at once, then one every
    `PACE_S`, each first renewing the lease."""

    def __init__(
        self, store: Store, lease: str, holder: str, sleep: Callable[[float], Awaitable[object]]
    ) -> None:
        self._store = store
        self._lease = lease
        self._holder = holder
        self._sleep = sleep
        self._calls = 0

    async def turn(self) -> bool:
        """Wait for the next call's turn; False once another replica took the lease."""
        self._calls += 1
        if self._calls <= BURST:
            return True
        await self._sleep(PACE_S)
        return await self._store.meta_renew(self._lease, self._holder)


class GroupCheck:
    """How many full members of the workspace, neither guests, bots nor deactivated, are
    outside each group `audience.workspace` or `audience.private` names: one without a
    verified email counts as outside. One replica counts each group per
    `audience.group_check_s` and stores the count; every replica reads it. A count is
    used for two periods, as long as the directory serves a person for. Past that it is
    used only while the next count runs, its lease renewed, and no count failed since;
    otherwise the group counts as incomplete."""

    def __init__(
        self,
        cfg: AudienceConfig,
        store: Store,
        directory: Directory,
        loom: LoomClient,
        *,
        holder: str,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = cfg
        self._store = store
        self._directory = directory
        self._loom = loom
        self._holder = holder
        self._sleep = sleep
        self._clock = clock
        self._period_s = cfg.group_check_s
        self._kept_s = 2 * cfg.group_check_s

    async def run(self, group: str, *, request_id: str) -> None:
        """Count the group when this replica takes the period's lease, and store the
        count. A count that fails is logged and, while this replica still holds the
        lease, its reason is stored beside the last count, so readiness warns of it, and
        the lease dropped, so the next pass of any replica counts again, unless the
        directory is past the adapter's bound: the next count then waits out the
        period."""
        lease = _lease_key(group)
        if not await self._store.meta_lease(lease, self._holder, self._period_s):
            return
        try:
            state = await self._count(group, lease, request_id)
        except (PlatformError, LoomFailure) as e:
            logs.warning("group_check_failed", error=e.code, request_id=request_id)
            if await self._store.meta_renew(lease, self._holder):
                await self._failed(group, _why(e))
                if not (isinstance(e, PlatformError) and e.code == TOO_MANY_PEOPLE):
                    await self._store.meta_release_lease(lease, self._holder)
            return
        if state is None:
            return
        checked_at = _now_iso(self._clock)
        row = {"outside": state.outside, "capped": state.capped, "checked_at": checked_at}
        await self._store.meta_put(_result_key(group), json.dumps(row))

    async def states(self) -> dict[str, GroupState]:
        """Each group's last stored count, naming why the latest count failed when it
        did; `UNCHECKED` for one never counted, unread or overdue."""
        return {group: await self._state(group) for group in self._cfg.groups()}

    async def _state(self, group: str) -> GroupState:
        row = await _meta_row(self._store, _result_key(group))
        failed = row.get("failed")
        failed = failed if isinstance(failed, str) else ""
        outside = row.get("outside")
        if not isinstance(outside, int) or isinstance(outside, bool):
            return replace(UNCHECKED, failed=failed)
        if self._clock() - _epoch(row.get("checked_at")) >= self._kept_s and (
            failed or not await self._store.meta_lease_held(_lease_key(group), self._period_s)
        ):
            return replace(UNCHECKED, failed=failed or OVERDUE)
        return GroupState(outside, row.get("capped") is True, failed=failed)

    async def _failed(self, group: str, why: str) -> None:
        """Store why the latest count failed beside the last count, which stands until
        it is two periods old."""
        key = _result_key(group)
        row = {**await _meta_row(self._store, key), "failed": why}
        await self._store.meta_put(key, json.dumps(row))

    async def _count(self, group: str, lease: str, request_id: str) -> GroupState | None:
        """The group's count; None when another replica took the period's lease, which
        the count renews once the directory is read and at each paced call."""
        people = await self._directory.everyone()
        if not await self._store.meta_renew(lease, self._holder):
            return None
        full = [p for p in people if not (p.is_guest or p.is_bot or p.deactivated or p.external)]
        emails = [_verified(p) for p in full]
        outside = emails.count("")
        paced = _Paced(self._store, lease, self._holder, self._sleep)

        async def in_group(chunk: Sequence[str]) -> bool | None:
            """Whether every one of `chunk` is in the group; None once the lease is lost."""
            if not await paced.turn():
                return None
            return await self._loom.members_in(group, chunk, request_id=request_id)

        pending = _chunks([email for email in emails if email])
        while pending and outside < OUTSIDE_CAP:
            chunk = pending.pop()
            held = await in_group(chunk)
            # Narrow a list with someone outside to one such person. A first half with
            # no one outside leaves them in the second, which is split with no call of
            # its own; a person it leaves alone is asked about before being counted.
            while held is False and len(chunk) > 1:
                half = len(chunk) // 2
                first, second = chunk[:half], chunk[half:]
                held = await in_group(first)
                if held is False:
                    pending.append(second)  # asked about once `first` is narrowed
                    chunk = first
                elif held:
                    chunk = second
                    held = await in_group(second) if len(second) == 1 else False
            if held is None:
                return None
            if not held:
                outside += 1
        return GroupState(min(outside, OUTSIDE_CAP), capped=outside >= OUTSIDE_CAP)


# The public conversations the map lists with when a read last listed each, and when the
# latest read ended, as JSON; and the lease of the period that reads them.
_MAP_KEY: Final = "map_check"
_MAP_LEASE: Final = "map_check_lease"


class MapCheck:
    """Which conversations `audience.map` lists are public: the map is never used for
    one, and readiness warns of each and alerts the owner. One replica per
    `audience.group_check_s` reads every conversation its map lists and stores the public
    ones, each with when a read last listed it, a conversation it cannot read kept as it
    was last found. It adds and drops only the entries its own map lists, so during a
    rolling change of config a replica whose map lacks an entry leaves it as the replicas
    that list it found it. An entry counts for two periods after a read last listed it,
    and past that only while the next read runs, when the latest read listed it; a read
    first drops the entries no read listed for two periods. So an entry that left every
    config is named public from what was last found for two periods at most. Its reads
    are paced as the group count's calls, since every turn's conversation lookup spends
    the same budget. Every replica reads the set, so each warns and settles the owner's
    alerts from the same fact."""

    def __init__(
        self,
        cfg: AudienceConfig,
        store: Store,
        adapter: Adapter,
        *,
        holder: str,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = cfg
        self._store = store
        self._adapter = adapter
        self._holder = holder
        self._sleep = sleep
        self._clock = clock
        self._period_s = cfg.group_check_s
        self._kept_s = 2 * cfg.group_check_s

    async def run(self) -> None:
        """Read the map's conversations and store the public ones, when this replica
        takes the period's lease; a read whose lease another replica took stores
        nothing."""
        if not await self._store.meta_lease(_MAP_LEASE, self._holder, self._period_s):
            return
        read_at, stored = await self._stored()
        found = {c: at for c, at in stored.items() if self._recent(at)}
        if len(found) < len(stored):
            await self._put(read_at, found)
        listed: list[str] = []
        paced = _Paced(self._store, _MAP_LEASE, self._holder, self._sleep)
        for conversation in self._cfg.map:
            if not await paced.turn():
                return
            try:
                info = await self._adapter.conversation(ConversationRef("", conversation))
            except PlatformError as e:
                logs.warning("audience_map_read_failed", error=e.code)
                public = conversation in found  # as it was last found
            else:
                public = info.kind == "public"
            if public:
                listed.append(conversation)
            else:
                found.pop(conversation, None)
        now = _now_iso(self._clock)
        await self._put(now, found | dict.fromkeys(listed, now))

    async def public(self) -> list[str]:
        """The conversations this replica's map lists that were last found public, as
        stored, of the entries that count."""
        if not self._cfg.map:
            return []
        read_at, stored = await self._stored()
        mine = {c: at for c, at in stored.items() if c in self._cfg.map}
        if all(self._recent(at) for at in mine.values()):
            return list(mine)
        running = await self._store.meta_lease_held(_MAP_LEASE, self._period_s)
        return [c for c, at in mine.items() if self._recent(at) or (running and at == read_at)]

    def _recent(self, listed_at: str) -> bool:
        """Whether a read listed the entry within two periods."""
        return self._clock() - _epoch(listed_at) < self._kept_s

    async def _stored(self) -> tuple[str, dict[str, str]]:
        """When the latest read ended, and every conversation stored as public, whichever
        map listed it, with when a read last listed it."""
        row = await _meta_row(self._store, _MAP_KEY)
        read_at, public = row.get("read_at"), row.get("public")
        public = public if isinstance(public, dict) else {}
        return (
            read_at if isinstance(read_at, str) else "",
            {c: at for c, at in public.items() if isinstance(at, str)},
        )

    async def _put(self, read_at: str, public: Mapping[str, str]) -> None:
        row = {"read_at": read_at, "public": dict(sorted(public.items()))}
        await self._store.meta_put(_MAP_KEY, json.dumps(row))
