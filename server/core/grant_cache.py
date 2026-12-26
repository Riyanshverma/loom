"""Each subject's grant rows on an org, cached per process for the request path.

A token's claim on a namespace stands only where its subject holds no grant
row there; where it holds one, the claim is capped at that grant
(`authz.claim_cap`). That needs the subject's rows on every request, so one
read per (org, subject), every spelling of the person included, is kept for
`grant_cache_ttl_seconds`.

A grant write in this process drops the entries whose read covered the
spelling it wrote, at once; a write to the accounts that tie a person's
spellings, or to a person's aliases (`server.auth.alias_rows.write`, whose
verified ones the read holds as the person's), drops its org's. Every other
process, on this server or another, drops the org's entries within
`acl_watermark_poll_seconds`: the write moves the org's watermark, which each
process polls. The watermark counts each kind of change apart (grants, groups,
the collection tree), so a grant change does not reload an org's tree or
groups. An entry read before its org's watermark moved is not served, and none
is while the last poll is older than `acl_watermark_max_stale_seconds`; the TTL
bounds a change whose watermark row was never written. Under the ClickHouse
authority a request served an entry in the second half of its TTL starts the
entry's next read without waiting for it, so the subject's next request after
the TTL finds that read's entry instead of waiting for one; no entry is served
past the TTL. A failed re-read serves the old entry while it is younger than
`jwt_revocation_max_stale_seconds`, the bound a token check already lives with,
and refuses (503) past it; an entry a watermark move has since superseded is
never served so, whoever that write was for. A grant's expiry writes nothing, so
no watermark move announces it: an entry past the earliest expiry among the
grants it counted is read again before it is served, and never stands in for a
failed read. A check that must see what any process committed before it reads in
a `stored_reads` block, which serves no entry and keeps none.

Under the Postgres authority the watermark is `loom.cache_generations`
(`server/core/pg_generations.py`), which each web process hears on its listen
session (`server/core/pg_listen.py`). A write whose rows are Postgres heads
records its changes in its own transaction (`writing`); one whose rows are in
ClickHouse calls `changed` after its write. Either way this process drops the
change's entries once the commit has returned, so a read in between cannot keep
the rows from before it.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import logging
import time
from collections import defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Hashable,
    Iterable,
    Iterator,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from server.core import readiness
from server.core.datetimes import as_aware_utc
from server.core.errors import BackendUnavailableError
from server.core.grant_sql import GRANT_RANK_SQL, LIVE_GRANT, VERIFIED_EMAIL_SQL
from server.core.logging_config import log_value
from server.core.principals import PUBLIC, account_address_refusal, has_aliases, is_public
from server.core.ttl_cache import TtlCache
from server.settings import settings
from server.settings.catalog import alias_max_cap

log = logging.getLogger(__name__)

# The kinds of change the watermark counts apart: what each one drops.
GRANTS, GROUPS, COLLECTIONS = "grants", "groups", "collections"
# The registry's kind (Postgres only): its notices name a namespace, which goes to the
# registry caches' hooks (`on_namespace`) instead of moving the org's mark.
NAMESPACES = "namespaces"
# The repositories' audience grants (`server/code/app/repo_audience.py`): an org value of
# its own, so a maintainer's change reaches every process within the watermark poll.
CODE_AUDIENCE = "code_audience"
# The org's field class declarations (`server.knowledge.app.field_masking.org_classes`): no
# policy, but kept and dropped as an org value is. They govern reads only, so `changed`
# leaves the policy where it is for them.
FIELD_CLASSES = "field_classes"
# The kinds whose change in a batch (`announced`) also moves the org's policy; `changed`
# moves it for every kind but `FIELD_CLASSES`.
_POLICY_KINDS = frozenset({GRANTS, GROUPS, COLLECTIONS})


@dataclass(frozen=True, slots=True)
class GrantMap:
    """One subject's grants on one org: every namespace it has a row on, of
    any status, and the highest live grant rank there (0 when none is live);
    the spellings the read covered; and of those, the ones the subject holds:
    itself first, then the handle and email of each active account of it whose
    email is verified, then the verified aliases that tie those accounts' persons,
    less an address that spells another subject (`account_address_refusal`), which
    still sets the rank; and the field classes the live grants of the held spellings
    list, per namespace that lists any.

    An alias ties its person as `server.auth.alias_rows.admitted` reads it: a `verified`
    alias (never a `pending` or `removed` one) of the person of a held account, which is
    active with a verified email, while no other account holds its address. An account
    holds its login handle, in any state, and its verified email. An address with a letter
    beyond ASCII ties nobody here: neither store folds such text as `str.lower()` does, so
    the read could not tell that no other account holds it. An ASCII address is held by a
    handle or email that is the address in any case: ASCII letters folded, and the Kelvin
    sign (U+212A), the one character beyond ASCII that `str.lower()` lowers into ASCII,
    read as the `k` it lowers to. At most `_alias_limit()` aliases a read, in person and
    address order. `expires_at` is the earliest expiry among the live grants it counted,
    aware UTC (None when none expires): past it, a rank may be one that has ended."""

    ranks: dict[str, int]
    spellings: frozenset[str] = frozenset()
    held: tuple[str, ...] = ()
    classes: dict[str, frozenset[str]] = field(default_factory=dict)
    expires_at: datetime | None = None

    def rank(self, namespace: str) -> int | None:
        return self.ranks.get(namespace)

    def classes_on(self, namespace: str) -> frozenset[str]:
        return self.classes.get(namespace, frozenset())

    def ended(self) -> bool:
        """Whether a grant it counted may have expired since it was read."""
        return self.expires_at is not None and self.expires_at <= datetime.now(UTC)


_Key = tuple[str, str]
# (when stored, monotonic; the mark when its read began; the value)
_Entry = tuple[float, int | None, Any]


# The persons one subject's read can hold aliases for: its active, verified accounts'
# handles, as `aliases.TIE_ROWS` bounds what one subject matches.
_PERSONS = 8  # not a setting: a bound on what one subject matches, not a policy


def _alias_limit() -> int:
    """The verified aliases one read takes: each person's, at most the setting's upper
    bound (`alias_max_cap`). A read past it holds fewer aliases, never more."""
    return _PERSONS * alias_max_cap()


def _kept_s() -> float:
    """How long an entry is held: served for grant_cache_ttl_seconds, and until
    jwt_revocation_max_stale_seconds it may stand in for a failed re-read."""
    return max(settings.grant_cache_ttl_seconds, settings.jwt_revocation_max_stale_seconds)


# Each subject's grants, keyed (org, lowered subject).
_entries: TtlCache[_Key, _Entry] = TtlCache(_kept_s, name="auth.grants", maxsize=10_000)
# The org values the watermark tracks (`org_value`): the collection tree
# (COLLECTIONS) and the group members (GROUPS), keyed (org, kind) as the marks are.
# Served for grant_cache_ttl_seconds and never in place of a failed read, so kept as long.
_org_values: TtlCache[_Key, _Entry] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.org_values", maxsize=10_000
)
# Each principal's groups under the Postgres authority (`member_value`), keyed (org,
# principal): one read of the members' index a principal, kept as an org value is and
# dropped with the org's GROUPS value.
_member_values: TtlCache[_Key, _Entry] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.member_values", maxsize=10_000
)
# The read in flight per key of each, and the mark when it began.
_Loading = dict[_Key, tuple[asyncio.Task[Any], int | None]]
_loading: _Loading = {}
_org_loading: _Loading = {}
_member_loading: _Loading = {}
# Every read until it ends: an invalidation drops it from its `_loading`, not from here.
_running: set[asyncio.Task[Any]] = set()
# Bumped by every invalidation of (org, kind), so a read that began before it
# is not stored.
_generation: defaultdict[_Key, int] = defaultdict(int)
# The share of the TTL after which a served entry is read again in the background.
_READ_AHEAD_AT = 0.5  # not a setting: the TTL setting bounds what is served
# The entries a read-ahead began for, keyed (cache name, key): when each was stored. An
# entry is read ahead once, so after a failed read-ahead the next read is at its TTL. Sized
# for the two caches read ahead, `_entries` and `_org_values`.
_read_ahead_of: TtlCache[tuple[str, Hashable], float] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.read_ahead", maxsize=20_000
)
# The read-aheads running: each takes a pool slot of its own.
_ahead: set[asyncio.Task[Any]] = set()
# The reads of the current `stored_reads` block, by what each reads; None outside one.
_stored: ContextVar[dict[Hashable, asyncio.Task[Any]] | None] = ContextVar(
    "grant_cache_stored", default=None
)


@contextmanager
def stored_reads() -> Iterator[None]:
    """In this block each grant map and org value is read from the store as it is now, once
    per key, past this process's entries and its watermark, and is not kept: a check that
    decides a change under its claim then sees what another process committed before it,
    not only what this one has heard of. A block inside another serves what the outer one
    read."""
    if _stored.get() is not None:
        yield
        return
    token = _stored.set({})
    try:
        yield
    finally:
        _stored.reset(token)


async def _stored_value(
    stored: dict[Hashable, asyncio.Task[Any]],
    key: Hashable,
    read: Callable[[], Awaitable[Any]],
) -> Any:
    """`key`'s value as the current `stored_reads` block reads it: the first reader starts
    the read and every other, concurrent or later, awaits that one. The read is a task of
    its own, so a cancelled reader does not fail the others; a failed one leaves the block,
    so the next reader reads again and nothing stands in for it."""
    task = stored.get(key)
    if task is None:
        task = stored[key] = asyncio.ensure_future(read())
        _running.add(task)
        task.add_done_callback(functools.partial(_stored_done, stored, key))
    return await asyncio.shield(task)


def _stored_done(
    stored: dict[Hashable, asyncio.Task[Any]], key: Hashable, task: asyncio.Task[Any]
) -> None:
    _running.discard(task)
    # A failure is read here too, so one nobody awaited is not logged as lost.
    if (task.cancelled() or task.exception() is not None) and stored.get(key) is task:
        del stored[key]


async def grant_map(org: str, subject: str) -> GrantMap:
    """The grants `subject`, under any of its spellings, holds on `org`."""
    key: _Key = (org, subject.lower())
    if (stored := _stored.get()) is not None:
        read: GrantMap = await _stored_value(stored, (GRANTS, *key), lambda: _read_now(*key))
        return read
    writes = _writes(org, GRANTS)
    hit = _entries.get(key)
    if hit is not None and hit[2].ended():
        hit = None  # a grant it counted may have expired: read again, with no stand-in
    if hit is not None and _served(hit, writes):
        _read_ahead(_entries, _loading, key, writes, hit, lambda: _load(key, hit, writes))
        served: GrantMap = hit[2]
        return served
    # Only an entry the TTL aged may stand in for a failed read, not one a
    # watermark move superseded; while the watermark is stale, one read at the
    # last mark seen still may (no move since was seen).
    current = hit if hit is not None and _may_stand_in(hit, (org, GRANTS), writes) else None
    loaded: GrantMap = await shared_load(_loading, key, writes, lambda: _load(key, current, writes))
    return loaded


async def org_value[T](kind: str, org: str, load: Callable[[str], Awaitable[T]]) -> T:
    """`load(org)`, kept as a grant map is: until this process makes a change
    of `kind` in the org, the org's watermark of `kind` moves, or the TTL
    passes."""
    key = (org, kind)
    if (stored := _stored.get()) is not None:
        read: T = await _stored_value(stored, (kind, org, load), lambda: load(org))
        return read
    writes = _writes(org, kind)
    start = functools.partial(_load_org_value, key, load, writes)
    hit = _org_values.get(key)
    if hit is not None and _served(hit, writes):
        _read_ahead(_org_values, _org_loading, key, writes, hit, start)
        served: T = hit[2]
        return served
    loaded: T = await shared_load(_org_loading, key, writes, start)
    return loaded


async def member_value[T](org: str, principal: str, load: Callable[[str, str], Awaitable[T]]) -> T:
    """`load(org, principal)`, kept per principal as `org_value` keeps the org's groups:
    until this process makes a group change in the org, the org's GROUPS watermark moves,
    or the TTL passes."""
    key = (org, principal)
    if (stored := _stored.get()) is not None:
        read: T = await _stored_value(stored, (GROUPS, *key, load), lambda: load(*key))
        return read
    writes = _writes(org, GROUPS)
    hit = _member_values.get(key)
    if hit is not None and _served(hit, writes):
        served: T = hit[2]
        return served
    loaded: T = await shared_load(
        _member_loading, key, writes, lambda: _load_member_value(key, load, writes)
    )
    return loaded


def _served(hit: _Entry, writes: int | None) -> bool:
    """Whether a cached entry answers: read at the current mark, within the TTL."""
    return hit[1] == writes and time.monotonic() - hit[0] < settings.grant_cache_ttl_seconds


def _read_ahead(
    entries: TtlCache[_Key, _Entry],
    loading: _Loading,
    key: _Key,
    writes: int | None,
    hit: _Entry,
    start: Callable[[], Coroutine[Any, Any, Any]],
) -> None:
    """Under the ClickHouse authority, start the next read of `entries`' served entry `hit`
    once it is `_READ_AHEAD_AT` of its TTL old: once per entry, while no read of `key` is in
    flight and the pool has a slot for it beside the read-aheads running
    (`ch.pool_has_room`), so a read-ahead never starts while the pool is full; a request's
    next statement may still take the slot first, and the read-ahead then waits its turn.
    The read replaces the entry before it ages out, as any read does, and the request that
    starts it does not wait for it. Its statements carry the step `grant_cache.read_ahead`
    after the request's tag, but a loader that sets a tag of its own (the label removals,
    the field classes) sends that one, and no request's work bag counts them. Under the
    Postgres authority nothing is read ahead: the grant and group reads are index lookups on
    the requests' own pool, where an optional one would only compete with them, and a
    request past an org value's TTL waits for its read."""
    from server.core import pg, request_work
    from server.core.ch import pool_has_room, query_step_tag

    began = (entries.name, key)
    if (
        pg.enabled()
        or time.monotonic() - hit[0] < _READ_AHEAD_AT * settings.grant_cache_ttl_seconds
        or key in loading
        or _read_ahead_of.get(began) == hit[0]
        or not pool_has_room(len(_ahead) + 1)
    ):
        return
    _read_ahead_of.put(began, hit[0])
    with query_step_tag("grant_cache.read_ahead"), request_work.bind(None):
        task = _start(loading, key, start)
    loading[key] = (task, writes)
    _ahead.add(task)
    task.add_done_callback(_ahead.discard)


async def shared_load[K: Hashable](
    loading: dict[K, tuple[asyncio.Task[Any], int | None]],
    key: K,
    writes: int | None,
    start: Callable[[], Coroutine[Any, Any, Any]],
) -> Any:
    """One read per key at a time. A request joins the read in flight when it
    began at the mark the request reads at; a stale watermark (a negative mark)
    serves nothing cached but still joins a read begun on one, never one begun
    on a mark a watermark move has since moved. Else it starts its own: a task
    of its own, so a cancelled request does not fail the others."""
    pending = loading.get(key)
    if pending is not None and (pending[1] == writes or (_unread(writes) and _unread(pending[1]))):
        task = pending[0]
    else:
        task = _start(loading, key, start)
        loading[key] = (task, writes)
    return await asyncio.shield(task)


def _start[K: Hashable](
    loading: dict[K, tuple[asyncio.Task[Any], int | None]],
    key: K,
    start: Callable[[], Coroutine[Any, Any, Any]],
) -> asyncio.Task[Any]:
    """The read of `key`, started; it leaves `loading` when it ends, and the caller records
    it there with its mark."""
    from server.core.ch import shared_context

    # shared: the read runs outside the starter's best-effort block
    task = asyncio.get_running_loop().create_task(start(), context=shared_context())
    _running.add(task)
    task.add_done_callback(functools.partial(_loaded, loading, key))
    return task


def _loaded[K: Hashable](
    loading: dict[K, tuple[asyncio.Task[Any], int | None]], key: K, task: asyncio.Task[Any]
) -> None:
    _running.discard(task)
    if loading.get(key, (None, None))[0] is task:
        del loading[key]
    if not task.cancelled():
        task.exception()  # read here, so a failure nobody awaited is not logged as lost


def _keep(entries: TtlCache[_Key, _Entry], key: _Key, writes: int | None, value: Any) -> None:
    entries.put(key, (time.monotonic(), writes, value), fresh_s=settings.grant_cache_ttl_seconds)


def _may_stand_in(hit: _Entry, mark: _Key, writes: int | None) -> bool:
    """Whether a cached entry may answer for a failed re-read: it was read at
    the current `mark`, or, while the watermark is stale, at the last one seen
    (no move since was seen)."""
    if hit[1] == writes:
        return True
    return _watching and _unread(writes) and hit[1] == _marks.get(mark, 0)


async def _load_org_value(
    key: _Key, load: Callable[[str], Awaitable[Any]], writes: int | None
) -> Any:
    generation = _generation[key]
    value = await load(key[0])
    if _generation[key] == generation and not _unread(writes):
        _keep(_org_values, key, writes, value)
    return value


async def _load_member_value(
    key: _Key, load: Callable[[str, str], Awaitable[Any]], writes: int | None
) -> Any:
    generation = _generation[(key[0], GROUPS)]
    value = await load(*key)
    if _generation[(key[0], GROUPS)] == generation and not _unread(writes):
        _keep(_member_values, key, writes, value)
    return value


def invalidate(org: str, subjects: Iterable[str] | None = None, *, kind: str = GRANTS) -> None:
    """Drop, in this process, what a change of `kind` in `org` makes stale, and
    any read of it in flight: for GRANTS the cached grants whose read covered
    one of `subjects` (every one with None), else the org's value of `kind`, and
    for GROUPS each principal's groups. `changed` also tells every other process."""
    _generation[(org, kind)] += 1
    if kind == GROUPS:
        _member_values.pop_where(lambda key, _entry: key[0] == org)
        for key in [k for k in _member_loading if k[0] == org]:
            del _member_loading[key]
    if kind != GRANTS:
        _org_values.pop((org, kind))
        _org_loading.pop((org, kind), None)
        return
    lowered = None if subjects is None else {s.lower() for s in subjects}
    _entries.pop_where(
        lambda key, entry: (
            key[0] == org and (lowered is None or bool(lowered & (entry[2].spellings | {key[1]})))
        )
    )
    for key in [k for k in _loading if k[0] == org]:
        del _loading[key]


@asynccontextmanager
async def announced(
    org: str, subjects: Iterable[str] | None = None, *, kind: str = GRANTS
) -> AsyncIterator[None]:
    """Run a change's writes, then `changed`, even when one raises: a write
    whose reply was lost may have landed, and the retry finds nothing to do."""
    try:
        yield
    finally:
        await changed(org, subjects, kind=kind)


@asynccontextmanager
async def clickhouse_announced(org: str, *, kind: str) -> AsyncIterator[None]:
    """`announced` under ClickHouse-only. Under Postgres nothing: each head write of the
    block moves the generation of `kind` in its own transaction (`writing`)."""
    from server.core import pg

    if pg.enabled():
        yield
        return
    async with announced(org, kind=kind):
        yield


async def changed(org: str, subjects: Iterable[str] | None = None, *, kind: str = GRANTS) -> None:
    """A change of `kind` in `org` was written (a grant, a group, the tree): drop it here
    (under Postgres, once its bump transaction ends), and move the org's watermark of `kind`
    so every other process drops it: an `acl_versions` row each process polls, or under
    Postgres a generation bump it hears. A watermark that is never written leaves the change
    to the TTL."""
    from server.core import pg

    if pg.enabled():
        await _changed_in_postgres(org, subjects, kind)
        return
    invalidate(org, subjects, kind=kind)
    from server.core.ch import get_client

    try:
        await get_client().insert(
            "loom.acl_versions",
            [watermark_row(org, kind)],
            # Two changes in one millisecond write equal rows; each must count.
            settings={"async_insert": 0, "wait_for_async_insert": 1, "insert_deduplicate": 0},
        )
    except Exception as e:  # noqa: BLE001 — the grant write landed; the TTL bounds it elsewhere
        log.warning(
            "grant cache: watermark for org %s not written: %s", log_value(org), log_value(e)
        )


async def _changed_in_postgres(org: str, subjects: Iterable[str] | None, kind: str) -> None:
    """Bump the org's generation of `kind` and the org's policy in one transaction, so a
    memory write admitted under the old grants starts over; a declarations change, which no
    write's verdict reads, bumps its generation only. Drop the change here once the
    transaction ends, even when it fails (the write it follows may have landed), and notify
    after a commit."""
    from server.core import pg, pg_generations

    try:
        async with pg.transaction() as conn:
            notices = await pg_generations.bump(conn, org, [kind])
            if kind != FIELD_CLASSES:
                await pg.bump_policy_in(conn, org)
    finally:
        invalidate(org, subjects, kind=kind)
    await pg_generations.notify(notices)


@dataclass(frozen=True, slots=True)
class _Change:
    org: str
    subjects: frozenset[str] | None
    kind: str
    namespace: str


@dataclass(slots=True)
class Writing:
    """One `writing` transaction: its connection, the changes its block records, and the
    steps its block hands back to run once it commits (a namespace's creation hooks,
    `server.core.namespace_creation`)."""

    conn: Any
    changes: list[_Change]
    after: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    def changing(
        self,
        org: str,
        subjects: Iterable[str] | None = None,
        *,
        kind: str = GRANTS,
        namespace: str = "",
    ) -> None:
        """Record a change of `kind` in `org`: for GRANTS the spellings it wrote (every one
        with None), for NAMESPACES the namespace it wrote ('' for none)."""
        spellings = None if subjects is None else frozenset(subjects)
        self.changes.append(_Change(org, spellings, kind, namespace))


@asynccontextmanager
async def writing() -> AsyncIterator[Writing]:
    """A Postgres transaction whose block writes head rows these caches read and records
    each change (`Writing.changing`). Its tail bumps the generations, then the policy last,
    since every memory commit of the org waits on that lock. Once the commit returns, or
    fails with an unknown outcome, this process drops the changes; only a commit sends the
    notices and runs the block's steps (`Writing.after`)."""
    from server.core import pg, pg_generations

    changes: list[_Change] = []
    after: list[Callable[[], Awaitable[None]]] = []
    notices: list[str] = []
    try:
        async with pg.transaction() as conn:
            yield Writing(conn, changes, after)
            notices = await _bump(conn, changes)
    except BaseException as e:
        if pg.may_have_committed(e):
            _drop(changes)
        raise
    _drop(changes)
    await pg_generations.notify(notices)
    for step in after:
        await step()


async def _bump(conn: Any, changes: list[_Change]) -> list[str]:
    """Bump every org's generations, sorted by org, then the policy of each org with a
    grant, group or tree change: one lock order for every such transaction."""
    from server.core import pg, pg_generations

    notices = []
    policies = []
    for org in sorted({c.org for c in changes}):
        mine = [c for c in changes if c.org == org]
        kinds = {c.kind for c in mine}
        # A notice names one namespace; a change of several names none, which drops the
        # org's registry snapshots whole in every process.
        names = {c.namespace for c in mine if c.kind == NAMESPACES}
        namespace = names.pop() if len(names) == 1 else ""
        notices += await pg_generations.bump(conn, org, kinds, namespace)
        if kinds & _POLICY_KINDS:
            policies.append(org)
    for org in policies:
        await pg.bump_policy_in(conn, org)
    return notices


def _drop(changes: list[_Change]) -> None:
    for c in changes:
        if c.kind == NAMESPACES:
            _namespace_changed(c.org, c.namespace or None)
        else:
            invalidate(c.org, c.subjects, kind=c.kind)


def watermark_row(org: str, kind: str = GRANTS) -> dict[str, Any]:
    """One whole loom.acl_versions row: one more change of `kind` in `org`."""
    return {
        "org": org,
        "kind": kind,
        "changes": 1,
        "updated_at": datetime.now(UTC).replace(tzinfo=None),
    }


def clear() -> None:
    global _watching, _polled_at
    _entries.clear()
    _loading.clear()
    _org_values.clear()
    _org_loading.clear()
    _member_values.clear()
    _member_loading.clear()
    _read_ahead_of.clear()
    _ahead.clear()
    _watching = False
    _polled_at = None
    _seen.clear()
    _marks.clear()


# Every process polls the change counts in `loom.acl_versions` and keeps a mark
# per (org, kind): a count that moves when that change count moved. An entry, or
# a read in flight, is served only while its mark is the one its read began at.
# A process that never polls (the CLI, a unit test) keeps no marks and lives on
# the TTL.
_watching = False
_polled_at: float | None = None  # monotonic, the last poll that succeeded
_seen: dict[tuple[str, str], int] = {}  # (org, kind) -> its change count, last read
_marks: dict[tuple[str, str], int] = {}
_unreadable = itertools.count(-1, -1)
_warned: set[str] = set()


def _unread(writes: int | None) -> bool:
    return writes is not None and writes < 0


def _writes(org: str, kind: str) -> int | None:
    """The mark of (org, kind) in this process; None when it does not poll. A watermark
    older than `acl_watermark_max_stale_seconds` is a fresh negative mark each
    time, so no entry is served on it (a read in flight on one is still shared)."""
    if not _watching:
        return None
    if not fresh():
        return next(_unreadable)
    return _marks.get((org, kind), 0)


def fresh() -> bool:
    """Whether this process's last good poll is within the stale bound."""
    return (
        _polled_at is not None
        and time.monotonic() - _polled_at <= settings.acl_watermark_max_stale_seconds
    )


async def poll() -> None:
    """Read every change count once; move the mark of each (org, kind) whose
    count moved. A failure keeps the marks; `_writes` stops trusting them past the
    stale bound."""
    global _watching, _polled_at
    from server.core.ch import get_client, sequential_reads

    _watching = True
    try:
        # Sequential: a lagging replica would hide a change, and reads that
        # alternate between replicas would see counts move back and forth.
        with sequential_reads():
            rows = await get_client().query_all(
                "SELECT org, kind, sum(changes) AS n FROM loom.acl_versions GROUP BY org, kind"
            )
        for r in rows:
            mark, count = (str(r["org"]), str(r["kind"])), int(r["n"])
            if _seen.get(mark) != count:
                _seen[mark] = count
                _marks[mark] = _marks.get(mark, 0) + 1
    except Exception as e:  # noqa: BLE001 — a failed poll keeps the marks; staleness refuses the cache
        _warn_once("poll", "cannot read the grant watermark; cached grants expire: %s", e)
        return
    _warned.discard("poll")
    _polled_at = time.monotonic()


# Under Postgres the listener (`server/core/pg_listen.py`) keeps the marks, and `_seen`
# holds each (org, kind)'s generation, which the blacklist guard also reads
# (`seen_generation`).
_namespace_hooks: list[Callable[[str, str | None], None]] = []


def on_namespace(hook: Callable[[str, str | None], None]) -> None:
    """Call `hook(org, namespace)` when a change of that registry row is heard, and
    `hook(org, None)` when the org's registry moved in a way that names no row (a whole
    read found its generation moved, or a notice was missed): a cache of the org's rows
    drops that row, or the whole org."""
    _namespace_hooks.append(hook)


def seen_generation(org: str, kind: str) -> int:
    """Under Postgres, the generation of (org, kind) this process last heard of (0 for one
    it never heard of). Trust it only while `fresh()`."""
    return _seen.get((org, kind), 0)


def mark(org: str, kind: str) -> int:
    """The mark of (org, kind) in this process: it moves with each change it heard of."""
    return _marks.get((org, kind), 0)


def _namespace_changed(org: str, namespace: str | None) -> None:
    for hook in _namespace_hooks:
        try:
            hook(org, namespace)
        except Exception as e:  # noqa: BLE001 — one cache's hook must not stop the others
            log.warning("grant cache: a registry hook failed: %s", log_value(e))


def watch() -> None:
    """Keep marks from now on (`_writes`), before the first read has landed."""
    global _watching
    _watching = True


def heard() -> None:
    """The listener heard from Postgres: a notice, a ping's answer or a whole read."""
    global _polled_at
    watch()
    _polled_at = time.monotonic()


def generations_read(rows: Iterable[tuple[str, str, int]]) -> None:
    """Every generation, read at once: move the mark of each (org, kind) whose
    generation is not the one last seen."""
    for org, kind, generation in rows:
        if _seen.get((org, kind)) != generation:
            _move((org, kind), generation)


def generation_heard(org: str, kind: str, generation: int, namespace: str = "") -> None:
    """A notice: a generation above the one last seen moves the mark, and a late one
    moves nothing. A registry notice that names a namespace goes to the hooks instead
    and only raises the generation seen, unless it skips one (a notice missed, or two
    out of order), which moves the mark. Generation 0 names a row and counts nothing."""
    mark = (org, kind)
    seen = _seen.get(mark, 0)
    if kind == NAMESPACES and namespace:
        if generation > seen + 1:
            _move(mark, generation)
        elif generation > seen:
            _seen[mark] = generation
        _namespace_changed(org, namespace)
    elif generation > seen:
        _move(mark, generation)


def _move(mark: tuple[str, str], generation: int) -> None:
    _seen[mark] = generation
    _marks[mark] = _marks.get(mark, 0) + 1
    if mark[1] == NAMESPACES:
        _namespace_changed(mark[0], None)


def readiness_check() -> readiness.CheckResult:
    """Not required: a stale watermark only costs a grant read per request."""
    return readiness.result(
        fresh(), "the grant watermark is stale; grants are read on every request"
    )


def start_poll_loop(interval_s: float, *, name: str = "loom-grant-watermark") -> asyncio.Task[None]:
    """Poll the watermark every `interval_s` seconds until cancelled."""

    async def _run() -> None:
        from server.core.ch import set_query_tag

        set_query_tag("grant_cache.poll")
        while True:
            await asyncio.sleep(interval_s)
            await poll()

    return asyncio.get_running_loop().create_task(_run(), name=name)


def _warn_once(what: str, message: str, *args: object) -> None:
    if what not in _warned:
        _warned.add(what)
        log.warning("grant cache: " + message, *args)


async def _load(key: _Key, hit: _Entry | None, writes: int | None) -> GrantMap:
    org = key[0]
    generation = _generation[(org, GRANTS)]
    try:
        fresh = await _decided(org, key[1])
    except Exception as e:
        if (
            hit is not None
            and time.monotonic() - hit[0] < settings.jwt_revocation_max_stale_seconds
            and not hit[2].ended()
        ):
            stale: GrantMap = hit[2]
            return stale
        raise _grants_unread() from e
    # A read on a stale watermark is not kept: it would replace the entry read
    # at the last mark seen, the one a failed re-read may still fall back to.
    if _generation[(org, GRANTS)] == generation and not _unread(writes):
        _keep(_entries, key, writes, fresh)
    return fresh


async def _read_now(org: str, subject: str) -> GrantMap:
    """`_read` with nothing cached to fall back on: a failure refuses."""
    try:
        return await _decided(org, subject)
    except Exception as e:
        raise _grants_unread() from e


async def _decided(org: str, subject: str) -> GrantMap:
    """`_read` as a decision statement: a wrong read admits or refuses a principal."""
    from server.core.ch import decision_reads

    with decision_reads():
        return await _read(org, subject)


def _grants_unread() -> BackendUnavailableError:
    return BackendUnavailableError("grants could not be read; retry shortly", operation="grant_map")


async def _read(org: str, subject: str) -> GrantMap:
    """One read: the subject's rows under every spelling the directory ties to it
    (`server.auth.aliases`), folded per namespace. Only the spelling itself and its active
    account's pair, when the account's email is verified (`held`), set the rank there. An
    unverified pair (a self-signup's email, which anyone could have typed), its deactivated
    account's pair, and the spellings a release kept (`released_aliases`, never the row's
    current owner), still tie it at rank 0 (`capping`): their rows may be the revocations
    that cap, never a grant that admits. The person of each held account also holds the
    verified aliases that tie them (`GrantMap`), so a row stored under such an address
    before its proof sets the rank as one under the login handle does. One row: the
    namespaces' ranks, and every spelling read, for `invalidate`. The `held` it returns is
    the statement's less an address that spells another subject (`account_address_refusal`).
    Under Postgres it reads the registry's, the links', the aliases' and the grants' heads
    (`_read_in_postgres`); a subject of one spelling (an agent, a service account, a group)
    has no ties to read, nor has the public principal. A row under a tied `public` ranks 0
    for anyone but the public principal: that row is its grant, which opens a collection to
    every caller (`sharing`), never this subject's."""
    from server.core import pg
    from server.core.ch import get_client, own_write_reads

    human = has_aliases(subject) and not is_public(subject)
    if pg.enabled():
        return await _read_in_postgres(org, subject, human)
    with own_write_reads():
        row = await get_client().query_one(
            _TIES_AND_RANKS,
            params={
                "org": org,
                "sub": subject,
                "human": human,
                "public": PUBLIC,
                "aliases": _alias_limit(),
            },
        )
    row = row or {}
    grants = row.get("grants") or []
    return GrantMap(
        ranks={str(ns): int(rank) for ns, rank, _ in grants},
        spellings=frozenset(str(s) for s in row.get("spellings") or [subject]),
        held=_held([str(s) for s in row.get("held") or [subject]]),
        classes={str(ns): frozenset(map(str, c)) for ns, _, c in grants if c},
        expires_at=as_aware_utc(row.get("expires_at")),
    )


def _held(read: list[str]) -> tuple[str, ...]:
    """The subject, then its pairs: a stored address that spells another subject is that
    principal's name, so a revocation of that name is not this subject's."""
    first, *pairs = read
    return (first, *(s for s in pairs if not account_address_refusal(s)))


async def _read_in_postgres(org: str, subject: str, human: bool) -> GrantMap:
    """`_read` under Postgres: one statement (`_pg_read_sql`), as `_TIES_AND_RANKS` is
    ClickHouse-only's."""
    from server.core import pg

    rows = await pg.fetch_rows(_pg_read_sql(), org, subject, human, PUBLIC, _alias_limit())
    # fetch_rows sends nothing for text Postgres cannot store; the statement itself always
    # answers one row.
    if not rows:
        return GrantMap(ranks={}, spellings=frozenset([subject]), held=(subject,))
    row = rows[0]
    namespaces = row["namespaces"] or []
    return GrantMap(
        ranks=dict(zip(namespaces, row["ranks"] or [], strict=True)),
        spellings=frozenset([*row["held"], *row["capping"]]),
        held=_held(row["held"]),
        classes={
            ns: frozenset(c.split(","))
            for ns, c in zip(namespaces, row["classes"] or [], strict=True)
            if c
        },
        expires_at=as_aware_utc(row["expires_at"]),
    )


@functools.cache
def _pg_read_sql() -> str:
    """`_read_in_postgres`'s statement: the person's rows of the registry's head, read only
    when `$3` (the subject has aliases) is true, the held and capping spellings folded from
    them as `_read` describes, the verified aliases of the held accounts' persons that tie
    them (`GrantMap`: at most `$5`, read on the aliases' primary key; the org's registry
    rows are read once for the accounts that hold one of their addresses, `holders`, and
    only when there is one), and the grants of those spellings, one
    `namespace_grants_by_subject` descent each, with the field classes their live rows of
    held spellings list, joined by commas. `released_aliases <> '{}'` is the predicate of
    the index that holds the released spellings' keys; `$4` is the public principal, whose
    tied row ranks 0 for any other subject. The helpers are imported here: their modules
    import this one. Each person index that holds `org` is probed with the org and one
    spelling (`pg_grants.person_grants`, docs/architecture/storage-layout.md)."""
    from server.core import pg_grants
    from server.core.pg_registry import equals, folded, index_key, index_keys

    owner, contact = folded("n.owner_email"), folded("n.contact_email")
    # Each address folded as `GrantMap` compares it with an ASCII address.
    as_owner = folded("replace(n.owner_email, U&'\\212A', 'k')")
    as_contact = folded("replace(n.contact_email, U&'\\212A', 'k')")

    held = f"{LIVE_GRANT} AND lower(subject) = ANY(t.held) AND (lower(subject) <> $4 OR $2 = $4)"
    grants = pg_grants.person_grants(
        "namespace, subject, role, status, revoked_at, expires_at, field_classes",
        spellings="t.held || t.capping",
    )
    # `ties`' columns, computed in each part: over the parts' union, the planner may check
    # `holds` by reading every link once rather than each row's link by its key. The parts
    # hold no row twice, so none is checked twice.
    tie = (
        f"{owner} AS owner, {contact} AS contact, n.released_aliases,"
        f" n.contact_email <> '' AND $2 IN ({owner}, {contact}) AS own,"
        f" n.active AND {pg_grants.VERIFIED_EMAIL} AS holds"
    )
    return f"""WITH released AS MATERIALIZED (
    SELECT n.org, {tie} FROM loom.namespaces AS n
    WHERE $3 AND n.released_aliases <> '{{}}'
        AND {index_keys("n.released_aliases")} @> ARRAY[{index_key("$2::text")}]
        AND n.released_aliases @> ARRAY[$2::text]
), ties AS (
    SELECT {tie} FROM loom.namespaces AS n
    WHERE $3 AND n.org = $1 AND n.contact_email <> '' AND {equals(owner, "$2")}
    UNION ALL
    SELECT {tie} FROM loom.namespaces AS n
    WHERE $3 AND n.org = $1 AND n.contact_email <> '' AND {equals(contact, "$2")}
        AND {owner} <> $2
    UNION ALL
    SELECT owner, contact, released_aliases, own, holds FROM released
    WHERE org = $1 AND NOT own
), proved AS (
    SELECT a.person, a.address FROM loom.person_aliases AS a
    WHERE a.org = $1 AND a.state = 'verified'
        AND a.person = ANY(ARRAY(SELECT owner FROM ties WHERE own AND holds))
        AND octet_length(a.address) = length(a.address)
    ORDER BY a.person, a.address LIMIT $5
), holders AS MATERIALIZED (
    SELECT {owner} AS holder, {as_owner} AS owned,
        CASE WHEN n.contact_email <> '' AND {pg_grants.VERIFIED_EMAIL}
            THEN {as_contact} END AS verified
    FROM loom.namespaces AS n
    WHERE EXISTS (SELECT 1 FROM proved) AND n.org = $1
        AND ({as_owner} = ANY(ARRAY(SELECT address FROM proved))
            OR {as_contact} = ANY(ARRAY(SELECT address FROM proved)))
), aliased AS (
    SELECT p.person, p.address FROM proved AS p
    WHERE NOT EXISTS (
        SELECT 1 FROM holders AS h
        WHERE h.holder <> p.person AND p.address IN (h.owned, h.verified)
    )
), tied AS (
    SELECT ARRAY[$2::text]
            || ARRAY(SELECT unnest(ARRAY[owner, contact]) FROM ties WHERE own AND holds)
            || ARRAY(SELECT address FROM aliased ORDER BY person, address)
            AS held,
        ARRAY(SELECT unnest(CASE WHEN NOT own THEN released_aliases
                                 WHEN holds THEN '{{}}'
                                 ELSE ARRAY[owner, contact] END) FROM ties) AS capping
)
SELECT t.held, t.capping, g.namespaces, g.ranks, g.classes, g.expires_at
FROM tied AS t, LATERAL (
    SELECT array_agg(namespace) AS namespaces, array_agg(rank) AS ranks,
        array_agg(classes) AS classes, min(ends) AS expires_at
    FROM (
        SELECT namespace,
            max(CASE WHEN {held} THEN {pg_grants.RANK} ELSE 0 END) AS rank,
            coalesce(string_agg(array_to_string(field_classes, ','), ',')
                FILTER (WHERE {held} AND cardinality(field_classes) > 0), '') AS classes,
            min(expires_at) FILTER (WHERE {held}) AS ends
        FROM {grants} AS x
        GROUP BY namespace
    ) AS r
) AS g"""


# The grant map's read under ClickHouse-only: the spellings that tie to the subject
# (`ties`), from the registry beside `loom.sso_links`, with the persons of its held accounts
# (`ties.3`) and the verified aliases that tie them (`aliased`, by the rule `GrantMap`
# states), then its rows folded per namespace.
_TIES = """
            WITH (
                SELECT (
                    arrayFlatten(groupArrayIf(pair, own AND live AND verified)),
                    arrayFlatten(groupArray(arrayConcat(
                        if(own AND NOT (live AND verified), pair, []),
                        if(own, [], released_aliases)
                    ))),
                    groupUniqArrayIf(pair[1], own AND live AND verified)
                )
                FROM (
                    -- `own`: the row is the subject's account; else it matched on
                    -- `released_aliases` alone, and its current owner is someone else.
                    SELECT [lower(owner_email), lower(contact_email)] AS pair,
                           released_aliases,
                           contact_email != '' AND has(pair, {sub:String}) AS own,
                           active AS live,
                           {verified} AS verified
                    FROM loom.namespaces FINAL
                    WHERE {human:Bool} AND org = {org:String}
                      AND ((contact_email != ''
                            AND has([lower(owner_email), lower(contact_email)], {sub:String}))
                           OR has(released_aliases, {sub:String}))
                )
            ) AS ties,
            (
                SELECT groupArray((person, address)) FROM (
                    SELECT person, address FROM loom.person_aliases FINAL
                    WHERE notEmpty(ties.3) AND org = {org:String} AND has(ties.3, person)
                      AND state = 'verified' AND length(address) = lengthUTF8(address)
                    ORDER BY person, address
                    LIMIT {aliases:UInt32}
                )
            ) AS proved,
            -- (holder, address): each account's handle, in any state, and its verified
            -- email, where one is an address of `proved`.
            (
                SELECT groupUniqArray((holder, address)) FROM (
                    SELECT lower(owner_email) AS holder,
                           arrayJoin([{as_address_owner},
                                      if(contact_email != '' AND {verified},
                                         {as_address_contact}, '')]) AS address
                    FROM loom.namespaces FINAL
                    WHERE notEmpty(proved) AND org = {org:String}
                )
                WHERE has(arrayMap(p -> p.2, proved), address)
            ) AS holders,
            arrayMap(p -> p.2, arrayFilter(
                p -> NOT arrayExists(h -> h.2 = p.2 AND h.1 != p.1, holders), proved
            )) AS aliased,
            arrayConcat(arrayPushFront(ties.1, {sub:String}), aliased) AS held,
            ties.2 AS capping
"""
_TIES_AND_RANKS = (
    (
        _TIES
        + """            SELECT groupArray((namespace, rank, classes)) AS grants,
                   arrayConcat(held, capping) AS spellings,
                   held,
                   min(ends) AS expires_at
            FROM (
                SELECT namespace,
                       max(if(admits, {rank}, 0)) AS rank,
                       arraySort(groupUniqArrayArrayIf(field_classes, admits)) AS classes,
                       minIf(expires_at, admits) AS ends
                FROM (
                    SELECT namespace, role, field_classes, expires_at,
                           {live} AND has(held, lower(subject))
                               AND (lower(subject) != {public:String}
                                    OR {sub:String} = {public:String}) AS admits
                    FROM loom.namespace_grants FINAL
                    WHERE org = {org:String}
                      AND (has(held, lower(subject)) OR has(capping, lower(subject)))
                )
                GROUP BY namespace
            )
            """
    )
    .replace("{live}", LIVE_GRANT)
    .replace("{rank}", GRANT_RANK_SQL)
    .replace("{verified}", VERIFIED_EMAIL_SQL)
    .replace("{as_address_owner}", "lower(replaceAll(owner_email, '\\xE2\\x84\\xAA', 'k'))")
    .replace("{as_address_contact}", "lower(replaceAll(contact_email, '\\xE2\\x84\\xAA', 'k'))")
)
