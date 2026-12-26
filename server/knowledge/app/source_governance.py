"""The per-source legs of the knowledge_source_governance worker: apply a source's due
pending changes, remove its documents past retention and those its exclusion rules
match, settle the candidate records of applied and cancelled changes, and keep its counts
(docs/architecture/source-governance.md).

Sources are taken least recently governed first, by their governance rows' `pass_at`,
and only those the deployment-wide reads give work (`_why`), so an idle namespace costs
no statement. Each source is governed under its turn lease, as a sync turn, so the two
never overlap; every write of controls, changes, governance rows and the sync state's
`blocked` key is made under the namespace's sources lease after a re-read.

Every removal is decided on the document's head (`_still_due`) and runs through
`document_removals.privacy_remove`, which records first, defers a held document, and
tombstones the rest; the purge worker and the decision cascade finish.

A chat thread whose last message is within retention and whose first is past it is
rewritten without its messages past it (`_thread_leg`), and its earlier versions, with
their chunks and vectors, are purged in the same pass; a held one is left as it is.

A recording source's store deletions are removed too: the candidates of an applied
`store_check` change (what a done store check found Zoom deleted, confirmed by an admin),
and while it follows the store those its follow-mode sweeps and sync turns found
(`_store_leg`). Follow candidates over the absent share of the source's live copies are
held, none removed, and counted (`_follow_held`).

First, within a share of the pass, a source `knowledge.source.remove` retired in the
last day has the links it still holds retracted under its turn lease (`_retired_links`):
what a wave that raced the removal wrote, when the removal's late pass failed or was
cut. Once it holds none, its removal's mark records the repair done and later passes skip
it. Any other retirement is left alone.

Also the release leg's `("*", "retention")`, `("*", "rule")` and
`("recording", "store_deleted")` evaluators (registered at import) and the legal hold
answer's `conflicts` count.
"""

from __future__ import annotations

import asyncio
import bisect
import itertools
import logging
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from server.code.app.anchor_reads import Cursor
from server.code.app.index.pass_budget import PassBudget
from server.core import governance_journal, leases
from server.core.ch import sequential_reads, statement_timeout
from server.core.datetimes import utc_now
from server.core.errors import OverloadedError
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover
from server.knowledge.api.models_legal_holds import HoldConflicts
from server.knowledge.app import (
    document_removals,
    document_state,
    hold_release,
    item_links_write,
    legal_holds,
    source_controls,
    source_gate,
    source_rules,
    source_sync,
    speaker_documents,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain import kinds, speaker_text
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import source_worker_observations as observations
from server.knowledge.domain import sources as domain
from server.knowledge.domain.discussion import ItemMeta, TurnMap
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, source_names_of
from server.knowledge.domain.removals import Removal, record_doc_id
from server.knowledge.domain.source_controls import (
    ACTING_STATES,
    CHANGES_WINDOW,
    HOLDS_UNREADABLE,
    RETENTION_UNREADABLE,
    RULES_UNREADABLE,
    Change,
    Controls,
    ControlsUnreadable,
    Item,
    StateDelta,
    StoredControls,
    after_value,
    applied,
    counts_of,
    decode_acting,
    decode_change,
    decode_controls,
    defaults,
    epoch_after,
    new_pass_id,
    purge_owed,
    retention_after_of,
    sweep_cursors_of,
    swept_of,
    thread_after_of,
    unsettled_of,
)
from server.knowledge.domain.source_rules import Rule, RuleSet, RulesUnreadable, asked_reason
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    TURN_LEASE_TTL_S,
    KnowledgeSource,
    json_object,
    turn_lease_name,
)
from server.knowledge.domain.store_check import follow_change_id
from server.knowledge.store import document_purge
from server.knowledge.store import documents as documents_store
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store import mirrors as mirrors_store
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_rules as store_rules
from server.knowledge.store import sources as store
from server.knowledge.store.revocation_queue import REMOVAL_CAUSE
from server.knowledge.store.source_governance import StoredItem
from server.llm import customer
from server.memory.domain import lineage
from server.memory.domain.provenance import pipeline_actor
from server.observability import metrics
from server.settings import settings
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_source_governance"
REMOVALS_PER_SOURCE = 1000  # not a setting: one source's share of a pass
REMOVAL_BATCH = 500  # not a setting: knowledge.bulk_delete's own bound
# not a setting: one chunk of a thread page, one load, one owe and a write per thread
REWRITE_BATCH = 50
# Owed thread purges past which no thread is rewritten: one visit adds at most
# REMOVALS_PER_SOURCE, and a sync turn at most the threads it cut.
OWED_MAX = 1000  # not a setting: the governance row's bound, beside REMOVALS_PER_SOURCE
# not a setting: applied changes older than this are settled, with their row
# (source_controls.CHANGES_WINDOW is one day longer)
SETTLE_AFTER = timedelta(days=8)
COUNTS_FRESH = timedelta(hours=6)  # not a setting: how old an idle source's counts may get
# not a setting: below the 900 s interval, so every regular pass reaches a source that can
# delete and a behind pass does not
RECHECK_AFTER = timedelta(minutes=14)
ORPHANS_PER_PASS = 100  # not a setting: governance rows of removed sources settled per pass
# not a setting: how long after its removal a source's mark is read; what a removal no
# pass finished by then left stays until each item is written again or purged
RETIRED_LINKS_FOR = timedelta(days=1)
# not a setting: the share of the leg's time the removed sources' links take first, so a
# backlog of the sources after them never starves them past RETIRED_LINKS_FOR
RETIRED_LINKS_SHARE = 0.1
# The org the next pass's link repair starts at ('' for the first), kept across a change
# of leader. Not under a key of the worker's pass cursor (loom.worker_status): the release
# leg writes that cursor whole.
_REPAIR_FROM: Cursor[str] = Cursor("links_repair_from", "", namespace=WORKER)
CHECKED = (RETENTION_UNREADABLE, HOLDS_UNREADABLE, RULES_UNREADABLE)

WORK, RECHECK, RECOUNT = "work", "recheck", "recount"
_URGENCY = {WORK: 0, RECHECK: 1, RECOUNT: 2}
SourceKey = tuple[str, str, str, str]  # (org, namespace, name, source id)


# ======================================================================================
# The pass
# ======================================================================================


class PassReads:
    """The deployment-wide reads a governance pass shares between its sources leg and its
    catalogue leg (`catalog_leg`), each made once: the active sources, and whether each
    namespace a leg asks about is inactive. A failed read is not kept."""

    __slots__ = ("_inactive", "_sources")

    def __init__(self) -> None:
        self._sources: list[KnowledgeSource] | None = None
        self._inactive: dict[tuple[str, str], bool] = {}

    async def active_sources(self) -> list[KnowledgeSource]:
        if self._sources is None:
            self._sources = await store.all_active_sources()
        return self._sources

    async def inactive_namespaces(self, pairs: Collection[tuple[str, str]]) -> set[tuple[str, str]]:
        """The inactive (org, namespace) pairs among `pairs`, reading only those no leg of
        the pass asked about before."""
        new = sorted(set(pairs) - self._inactive.keys())
        if new:
            found = await store.inactive_namespaces(new)
            self._inactive.update((p, p in found) for p in new)
        return {p for p in pairs if self._inactive[p]}


@dataclass(slots=True)
class GovernResult:
    removed: int = 0
    deferred: int = 0
    shortened: int = 0  # chat threads rewritten without their messages past retention
    candidates_cancelled: int = 0  # what the settle step's cancel_candidates calls answered
    applied: list[str] = field(default_factory=list)
    blocked: str = ""
    # A leg stopped with a full page left (run.left 0, the budget out, or the controls moved).
    more: bool = False
    # The follow candidates the absent share holds (`_follow_held`); 0 when none is held.
    store_held: int = 0


@dataclass(slots=True)
class Tally:
    removed: int = 0
    deferred: int = 0
    shortened: int = 0
    candidates_cancelled: int = 0
    sources: int = 0  # sources governed (a skipped idle source is not counted)
    blocked: int = 0
    retired_links: int = 0  # removed sources whose leftover links the pass retracted
    behind: bool = False

    def add(self, r: GovernResult) -> None:
        self.removed += r.removed
        self.deferred += r.deferred
        self.shortened += r.shortened
        self.candidates_cancelled += r.candidates_cancelled
        self.sources += 1
        self.blocked += 1 if r.blocked else 0
        self.behind = self.behind or r.more

    def counts(self) -> dict[str, int]:
        return {
            "removed": self.removed,
            "deferred": self.deferred,
            "shortened": self.shortened,
            "candidates_cancelled": self.candidates_cancelled,
            "sources": self.sources,
            "blocked": self.blocked,
            "retired_links": self.retired_links,
        }

    def any(self) -> bool:
        return any(self.counts().values())


async def run_once(*, stop_at: float, reads: PassReads) -> Tally:
    """One pass of the per-source legs: first the links of the sources removed in the
    last day, within RETIRED_LINKS_SHARE of the pass (`_retired_links`); then six
    deployment-wide statements, two of them the pass's shared `reads`, the namespaces of
    the sources they give work, most urgent first, and the governance rows of removed
    sources."""
    budget = PassBudget(time.monotonic(), stop_at)
    tally = Tally()
    await _retired_links(budget.phase(1.0 - RETIRED_LINKS_SHARE), tally, reads)
    now = utc_now()
    found = [s for s in await reads.active_sources() if domain.retention_governed(s)]
    last = await gov_store.pass_order()
    # A source with an active rule is rechecked as one whose controls can delete: a rule's
    # sweep and its stale copies are found by the visit.
    deleting = await store_controls.controls_in_force() | await store_rules.ruled_sources()
    due = await store_controls.due_changes(now=now)
    live = {(s.org, s.namespace, s.name) for s in found}
    orphans = sorted(k for k, row in last.items() if row.unsettled and k not in live)
    pairs = sorted({(s.org, s.namespace) for s in found} | {(o, n) for o, n, _ in orphans})
    inactive = await reads.inactive_namespaces(pairs)
    picked = [
        (s, why)
        for s in found
        if (s.org, s.namespace) not in inactive and (why := _why(s, last, deleting, due, now))
    ]
    for (org, ns), sources in _work_first(picked, last):
        pass_context.check_stop()
        try:
            if await _govern_namespace(org, ns, sources, budget, tally) is not None:
                tally.behind = True  # the budget ran out mid-namespace
                break
        except Exception as e:  # noqa: BLE001 — one namespace's reads must not stop the others
            pass_context.note_failure(e, "source governance")
    for org, ns, name in [k for k in orphans if k[:2] not in inactive][:ORPHANS_PER_PASS]:
        if budget.exhausted():
            tally.behind = True
            break
        try:
            await _settle_orphan(org, ns, name, tally)
        except Exception as e:  # noqa: BLE001 — one orphan row must not stop the others
            pass_context.note_failure(e, "source governance orphan")
    return tally


def _why(
    src: KnowledgeSource,
    last: Mapping[tuple[str, str, str], gov_store.OrderRow],
    deleting: set[SourceKey],
    due: set[SourceKey],
    now: datetime,
) -> str:
    """Why the source is governed this pass, from the deployment-wide reads only; ''
    skips it (no statement, no lease, no `pass_at` write)."""
    key = (src.org, src.namespace, src.name, src.source_id)
    row = last.get(key[:3])
    if (
        row is None
        or row.source_id != src.source_id
        or row.pass_at is None
        or row.more
        or row.blocked
        or row.unsettled
        or key in due
    ):
        return WORK
    age = now - row.pass_at
    # An owed thread purge may wait on a hold or a delivery for long: rechecked, as a
    # source that can delete is, never worked at every pass.
    if (key in deleting or row.owed) and age >= RECHECK_AFTER:
        return RECHECK
    if age >= COUNTS_FRESH:
        return RECOUNT
    return ""


def _order(
    item: tuple[KnowledgeSource, str], last: Mapping[tuple[str, str, str], gov_store.OrderRow]
) -> tuple[int, int, datetime | None, tuple[str, str, str]]:
    src, why = item
    row = last.get((src.org, src.namespace, src.name))
    at = row.pass_at if row is not None and row.source_id == src.source_id else None
    return (_URGENCY[why], 0 if at is None else 1, at, (src.org, src.namespace, src.name))


def _work_first(
    picked: Sequence[tuple[KnowledgeSource, str]],
    last: Mapping[tuple[str, str, str], gov_store.OrderRow],
) -> list[tuple[tuple[str, str], list[tuple[KnowledgeSource, str]]]]:
    """Grouped by namespace; namespaces by their most urgent source (WORK, RECHECK,
    RECOUNT), then its `pass_at` (none first), then key; sources within in that order."""
    ordered = sorted(picked, key=lambda i: _order(i, last))
    groups: dict[tuple[str, str], list[tuple[KnowledgeSource, str]]] = {}
    for item in ordered:
        groups.setdefault((item[0].org, item[0].namespace), []).append(item)
    return list(groups.items())


@dataclass(slots=True)
class _Read:
    """A namespace's rows for its picked sources, read once."""

    controls: Mapping[str, Mapping[str, object]]  # name -> controls row
    # ACTING_STATES within CHANGES_WINDOW: no `cancelled` row (step 6 settles those by id)
    changes: Sequence[Mapping[str, object]]
    states: Mapping[str, gov_store.StoredState]  # decisions only: writes re-read
    held: HeldSet | None  # None: the held set could not be read
    # name -> its active rule rows; None: the rules could not be read
    rules: Mapping[str, Sequence[Mapping[str, Any]]] | None


async def _read(org: str, ns: str, names: Sequence[str]) -> _Read:
    # Rules before changes: set_rules writes a rule's pending change before the rule's
    # row, so a rule read here finds its pending change in the read after it; and it
    # removes a rule's row before cancelling its change, so a rule whose change reads
    # cancelled is gone from the rule leg's re-read. Neither is swept early. These two
    # statements may land on replicas at different points, so the rule leg reads both
    # again with sequential consistency before it sweeps.
    rules = await _rules_or_none(org, ns, names)
    return _Read(
        controls=await store_controls.read_controls(org, ns, names),
        changes=await store_controls.read_changes(
            org, ns, names, states=ACTING_STATES, since=utc_now() - CHANGES_WINDOW
        ),
        states=await gov_store.read_states(org, ns, names),
        held=await _held_or_none(org, ns),
        rules=rules,
    )


async def _rules_or_none(
    org: str, ns: str, names: Sequence[str]
) -> dict[str, list[Mapping[str, Any]]] | None:
    try:
        rows = await store_rules.read_active(org, ns, names)
    except Exception as e:  # noqa: BLE001 — unread rules block the sources, deleting nothing
        log.warning("%s: exclusion rules unread, nothing deleted: %s", WORKER, e)
        return None
    out: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        out.setdefault(str(r["source_name"]), []).append(r)
    return out


async def _held_or_none(org: str, ns: str) -> HeldSet | None:
    try:
        return await legal_holds.held_set(org, ns)
    except HoldsUnreadable as e:
        log.warning("%s: legal holds unread, nothing deleted: %s", WORKER, e)
        return None


async def _govern_namespace(
    org: str,
    ns: str,
    sources: Sequence[tuple[KnowledgeSource, str]],
    budget: PassBudget,
    tally: Tally,
) -> KnowledgeSource | None:
    """The first source not started when the budget ran out, or None."""
    read = await _read(org, ns, [s.name for s, _ in sources])
    now = utc_now()
    for src, _picked in sources:
        if budget.exhausted():
            return src
        try:
            async with leases.cluster_lease(
                turn_lease_name(org, ns, src.name), ttl_s=TURN_LEASE_TTL_S
            ):
                with customer.for_org(org, namespace=ns), pipeline_actor(SYNC_WORKER_ACTOR):
                    set_worker_identity(WORKER, org=org, namespace=ns)
                    pass_context.set_namespace(ns)
                    result = await govern_source(
                        src, source_sync.Pass(budget, REMOVALS_PER_SOURCE), read
                    )
            tally.add(result)
        except leases.LeaseBusy:
            if _has_due_work(src, read, now):
                tally.behind = True  # a sync turn holds the source: back after the behind wait
            continue
        except Exception as e:  # noqa: BLE001 — one source's failure must not stop the others
            pass_context.note_failure(e, "source governance")
    return None


def _has_due_work(src: KnowledgeSource, read: _Read, now: datetime) -> bool:
    """From the namespace rows, no statement: work a turn holding the source delays."""
    state = read.states.get(src.name)
    detail = state.detail if state is not None and state.source_id == src.source_id else {}
    if detail.get("more") is True:
        return True
    for r in read.changes:
        if r.get("source_name") != src.name or str(r.get("source_id")) != src.source_id:
            continue
        try:
            change = decode_change(r)
        except ControlsUnreadable:
            continue
        if change.state == "pending" and change.deletes_at <= now:
            return True
    row = read.controls.get(src.name)
    try:
        controls = (
            decode_controls(row, kind=src.kind, source_id=src.source_id).controls
            if row is not None
            else defaults(src.kind, src.source_id)
        )
    except ControlsUnreadable:
        return False
    counts = counts_of(detail)
    if (
        controls.retention_days > 0
        and counts["retention_pending"] > counts["retention_pending_held"]
    ):
        return True
    return controls.follow_store


# ======================================================================================
# One source
# ======================================================================================


async def govern_source(
    src: KnowledgeSource, run: source_sync.Pass, read: _Read | None = None
) -> GovernResult:
    """Under the source's turn lease (held by the caller); `read` None reads the rows for
    this one source."""
    if read is None:
        read = await _read(src.org, src.namespace, [src.name])
    result = GovernResult()
    now = utc_now()
    own = [r for r in read.changes if r.get("source_name") == src.name]
    # 1. Read and block.
    found, changes, stored, rows = await _read_own(src, read, own, now)
    async with source_ops.sources_lease(src.org, src.namespace):
        await source_controls.merge_sync_blocked(src, checked=CHECKED, found=found)
        if found:
            await gov_store.update_state(
                src.org,
                src.namespace,
                src.name,
                source_id=src.source_id,
                delta=StateDelta(pass_at=now, blocked=tuple(found), more=False),
            )
    if found:
        result.blocked = found[0]
        return result
    assert stored is not None and read.held is not None  # else a reason was found
    held = read.held
    # 2. Apply due changes.
    due = [c for c in changes if c.state == "pending" and c.deletes_at <= now]
    for change in sorted(due, key=lambda c: (c.deletes_at, c.change_id)):
        if await _apply(src, change, now):
            result.applied.append(change.change_id)
    if result.applied:
        stored = await source_controls.stored_controls(src)
    controls = stored.controls
    # 3. Retention: the purges earlier visits' thread rewrites still owe, whole items past
    # it, then the threads it keeps.
    state = read.states.get(src.name)
    detail = state.detail if state is not None and state.source_id == src.source_id else {}
    owed = await _purge_owed(src, purge_owed(detail), held)
    retention_after: dict[str, object] = {}
    thread_after: dict[str, object] | None = None  # None: the leg did not run
    leg_done = True
    if controls.retention_days > 0:
        start = retention_after_of(detail, stored.version) or epoch_after()
        after, leg_done, moved = await _retention_leg(src, stored, held, run, start, result)
        if not leg_done and not moved:
            retention_after = after_value(after, stored.version)
        # Past OWED_MAX owed purges (a purge failing visit after visit), no thread is
        # rewritten until they drain.
        if leg_done and controls.rewrites_threads(src.kind) and len(owed) <= OWED_MAX:
            start = thread_after_of(detail, stored.version) or epoch_after()
            passed = _Passed.of(src, rows, detail)
            stop = await _thread_leg(src, stored, held, run, start, owed, passed, result)
            thread_after = after_value(stop, stored.version) if stop else {}
    # 4. Exclusion rules: sweep each new rule, delete stale copies.
    swept = await _rule_leg(src, read, changes, rows, held, run, result)
    # 5. Store deletions.
    if not await _store_deletions(src, read, changes, stored, held, run, result):
        leg_done = False
    # 6. Counts and settle.
    counts = await source_controls.recount(src, controls, held)
    counts["store_deleted_held"] = result.store_held
    settled = await _settle(src, read, own, leg_done and not result.more, now, result, swept)
    async with source_ops.sources_lease(src.org, src.namespace):
        await gov_store.update_state(
            src.org,
            src.namespace,
            src.name,
            source_id=src.source_id,
            delta=StateDelta(
                drop_unsettled=tuple(settled),
                counts=counts,
                pass_at=now,
                more=result.more,
                blocked=swept.blocked,
                retention_after=retention_after,
                thread_after=thread_after,
                swept_add=tuple(swept.swept_add),
                swept_drop=tuple(swept.swept_drop),
                cursor_set=swept.cursor_set,
                cursor_drop=tuple(swept.cursor_drop),
                rule_removed_add=swept.removed,
            ),
        )
    if swept.blocked:
        result.blocked = swept.blocked[0]
    return result


async def _read_own(
    src: KnowledgeSource, read: _Read, own: Sequence[Mapping[str, object]], now: datetime
) -> tuple[list[str], list[Change], StoredControls | None, Sequence[Mapping[str, Any]]]:
    """The source's changes, controls and rule rows from the namespace read, and the
    block reasons of what could not be read."""
    found: list[str] = []
    changes: list[Change] = []
    stored: StoredControls | None = None
    try:
        changes = decode_acting(own, src.source_id)
    except ControlsUnreadable:
        found.append(RETENTION_UNREADABLE)
    try:
        stored = await _controls_now(src, read, changes, now)
    except ControlsUnreadable:
        if RETENTION_UNREADABLE not in found:
            found.append(RETENTION_UNREADABLE)
    if read.held is None:
        found.append(HOLDS_UNREADABLE)
    rows = read.rules.get(src.name, []) if read.rules is not None else []
    if read.rules is None or source_rules.decoded(src, rows)[1]:
        found.append(RULES_UNREADABLE)
    return found, changes, stored, rows


async def _controls_now(
    src: KnowledgeSource, read: _Read, changes: Sequence[Change], now: datetime
) -> StoredControls:
    """The namespace read's controls, re-read now when they can delete or a change is
    due: a lengthening or a clear is written at once under the sources lease, which the
    turn lease does not stop."""
    row = read.controls.get(src.name)
    first = (
        decode_controls(row, kind=src.kind, source_id=src.source_id)
        if row is not None
        else StoredControls(defaults(src.kind, src.source_id), "")
    )
    due = any(c.state == "pending" and c.deletes_at <= now for c in changes)
    if first.controls.retention_days > 0 or first.controls.follow_store or due:
        return await source_controls.stored_controls(src)
    return first


async def _apply(src: KnowledgeSource, change: Change, now: datetime) -> bool:
    """Under the sources lease: re-read the change; still pending → the controls take its
    `next`, then the row goes `applied` and its id into `unsettled`. Controls first: a
    failed second write applies again next pass, idempotently."""
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            rows = await store_controls.read_changes(
                src.org, src.namespace, [src.name], states=("pending",)
            )
        row = next(
            (
                r
                for r in rows
                if r.get("change_id") == change.change_id
                and str(r.get("source_id")) == src.source_id
            ),
            None,
        )
        if row is None:
            return False  # a cancel won
        fresh = decode_change(row)
        if fresh.cause in ("retention", "store_check"):
            stored = await source_controls.stored_controls(src)
            scope = fresh.next.get("retention_scope")
            await source_controls.write_controls(
                src,
                applied(stored, fresh),
                actor=fresh.confirmed_by,
                raw_scope=scope if isinstance(scope, str) else None,
            )
        version = await store_controls.change_next_version(
            src.org, src.namespace, src.name, fresh.change_id
        )
        done = replace(fresh, state="applied", changed_at=now)
        await store_controls.insert_changes([store_controls.change_row(src, done, version=version)])
        await gov_store.update_state(
            src.org,
            src.namespace,
            src.name,
            source_id=src.source_id,
            delta=StateDelta(add_unsettled=(fresh.change_id,)),
        )
    return True


async def _retention_leg(
    src: KnowledgeSource,
    stored: StoredControls,
    held: HeldSet,
    run: source_sync.Pass,
    after: tuple[datetime, str],
    result: GovernResult,
) -> tuple[tuple[datetime, str], bool, bool]:
    """Pages past the cut-off, oldest first after `after`, until a short page, `run.left`
    0 or the budget out. Answers (where it stopped, whether a short page ended it,
    whether the controls moved)."""
    controls = stored.controls
    cutoff = controls.cutoff(utc_now())
    assert cutoff is not None  # retention_days > 0
    types = source_controls.scope_types(src, controls)
    tag = domain.source_tag(src.name)
    pass_id = new_pass_id()
    while True:
        if run.left <= 0 or run.budget.exhausted():
            result.more = True
            return after, False, False
        limit = min(REMOVAL_BATCH, run.left)
        page = await gov_store.retention_page(
            src.org,
            src.namespace,
            tag,
            src.name,
            types=types,
            cutoff=cutoff,
            after=after,
            limit=limit,
        )
        if page:
            after = (page[-1].item_time or after[0], page[-1].uri)
        run.left -= len(page)
        due = await _still_due(src, controls, cutoff, page)
        if due:
            with sequential_reads():
                version = await store_controls.controls_version(src.org, src.namespace, src.name)
            if version != stored.version:
                result.more = True  # the controls moved: the next pass uses them
                return after, False, True
            out = await document_removals.privacy_remove(
                src.org,
                src.namespace,
                due,
                cause="retention",
                source=src,
                pass_id=pass_id,
                actor=SYNC_WORKER_ACTOR,
                held=held,
                decided=document_removals.decided_for(src, "retention"),
            )
            result.removed += len(out.removed)
            result.deferred += len(out.deferred)
            metrics.record_governance_removals(
                kind=src.kind,
                cause="retention",
                removed=len(out.removed),
                deferred=len(out.deferred),
            )
        if len(page) < limit:
            return after, True, False


async def _thread_leg(
    src: KnowledgeSource,
    stored: StoredControls,
    held: HeldSet,
    run: source_sync.Pass,
    after: tuple[datetime, str],
    owed: Mapping[str, int],
    passed: _Passed,
    result: GovernResult,
) -> tuple[datetime, str] | None:
    """Rewrite each chat thread whose first message is past the cut-off and whose last
    is not without its messages past it, by first message after `after` (`_thread_sweep`);
    then purge the earlier versions, chunks and vectors of every rewrite of the visit at
    once, whatever the retired-version purge says. A thread whose map keeps no message is
    removed (`privacy_remove`, cause `retention`). A held thread is left as it is, with
    no deferral: its release would remove it whole. A thread whose head moved since its
    load, or whose earlier purge is still `owed`, waits for the next sweep. A rewrite one
    of the `passed` rules matches is noted in the sync state's `rule_stale` once its page
    is written, so the rule leg removes it. Answers where the next visit goes on; None
    once a short page ends the sweep or the controls moved. A thread the leg cannot
    rewrite is so read once a sweep, never ahead of the rest at every visit."""
    if src.name in held.sources:
        return None  # the whole source is held: every thread stays as it is
    visit = _Rewrites(new_pass_id())
    stop = await _thread_sweep(src, stored, held, run, after, owed, passed, result, visit)
    # Settled: each purge that ran, and each entry whose write did not commit. A failed
    # purge stays owed, and so does a write whose delivery to ClickHouse is.
    failed = await _purge_below(src, visit.due)
    await _owe(src, drop={**visit.void, **_except(visit.due, failed)})
    result.shortened += visit.written
    if visit.written:
        log.info("%s: %s: %d threads lost messages past retention", WORKER, src.name, visit.written)
        metrics.record_governance_removals(
            kind=src.kind, cause="retention_shortened", removed=visit.written, deferred=0
        )
    return stop


async def _thread_sweep(
    src: KnowledgeSource,
    stored: StoredControls,
    held: HeldSet,
    run: source_sync.Pass,
    after: tuple[datetime, str],
    owed: Mapping[str, int],
    passed: _Passed,
    result: GovernResult,
    visit: _Rewrites,
) -> tuple[datetime, str] | None:
    """`_thread_leg`'s pages, REMOVAL_BATCH threads to a statement as the retention leg
    reads, each rewritten REWRITE_BATCH at a time with the controls version read before
    each, until a short page, `run.left` 0, the budget out or the controls moved. Answers
    where the next visit goes on, None once a short page ends the sweep or the controls
    moved."""
    cutoff = stored.controls.cutoff(utc_now())
    assert cutoff is not None  # retention_days > 0
    tag = domain.source_tag(src.name)
    while True:
        limit = min(REMOVAL_BATCH, run.left)
        if limit <= 0 or run.budget.exhausted():
            result.more = True
            return after
        page = await gov_store.thread_page(
            src.org,
            src.namespace,
            tag,
            cutoff=cutoff,
            after=after,
            limit=limit,
            held=sorted(held.docs),
            held_tags=held.source_tags(),
        )
        for chunk in itertools.batched(page, REWRITE_BATCH):
            if run.budget.exhausted():
                result.more = True
                return after
            with sequential_reads():
                version = await store_controls.controls_version(src.org, src.namespace, src.name)
            if version != stored.version:
                result.more = True  # the controls moved: the next pass uses them
                return None
            run.left -= len(chunk)
            after = (chunk[-1].first_at, chunk[-1].uri)
            uris = [t.uri for t in chunk if t.uri not in owed]
            await _rewrite_threads(src, uris, cutoff, held, passed, result, visit)
        if len(page) < limit:
            return None


@dataclass(slots=True)
class _Rewrites:
    """One visit's thread rewrites: how many were written, and each owed purge by its
    address and the revision below which the earlier versions go."""

    pass_id: str
    written: int = 0
    due: dict[str, int] = field(default_factory=dict)  # written, and ClickHouse has it
    void: dict[str, int] = field(default_factory=dict)  # owed, then not written


@dataclass(frozen=True, slots=True)
class _Passed:
    """The source's active rules whose sweep has begun: swept whole, or holding a cursor.
    A sweep never judges a copy it has passed again, so a copy there that the thread
    leg's cut leaves matching the rule is the leg's to note."""

    rules: RuleSet
    swept: frozenset[str]
    cursors: Mapping[str, str]  # rule id -> the address its sweep goes on after

    @classmethod
    def of(
        cls, src: KnowledgeSource, rows: Sequence[Mapping[str, Any]], detail: Mapping[str, Any]
    ) -> _Passed:
        cursors = sweep_cursors_of(detail)
        swept = frozenset(swept_of(detail))
        rules = source_rules.decoded(src, rows)[0]
        begun = tuple(r for r in rules.rules if r.rule_id in swept or r.rule_id in cursors)
        return cls(replace(rules, rules=begun), swept, cursors)

    def matching(self, uri: str, meta: ItemMeta) -> str:
        """The first rule whose sweep has passed `uri` and that matches `meta`; '' for
        none."""
        return next(
            (
                r.rule_id
                for r in self.rules.rules
                if (r.rule_id in self.swept or uri <= self.cursors.get(r.rule_id, ""))
                and self.rules.match(r, meta) is not None
            ),
            "",
        )


async def _rewrite_threads(
    src: KnowledgeSource,
    uris: Sequence[str],
    cutoff: datetime,
    held: HeldSet,
    passed: _Passed,
    result: GovernResult,
    visit: _Rewrites,
) -> None:
    """One page of `_thread_leg`, decided on each head and its map, into `visit`. Each
    rewrite's purge is owed in the governance row from before its write until it ran, so
    a visit that ends between the two (an error, a stopped worker) leaves it to the next
    (`_purge_owed`). A rewrite is stored past the gate, so each written one is judged as
    the sweep judges a stored copy: those a `passed` rule matches (a cut shorter than a
    length rule) are noted right after the page's writes, so a later page that fails
    leaves them noted. The holds are read by address beside the page's writes
    (`legal_holds.held_documents`): a thread one covers then is neither owed nor written,
    and holds that cannot be read end the visit before a write of the page."""
    docs = await speaker_documents.load_current(src.org, src.namespace, uris)
    tag = domain.source_tag(src.name)
    cuts: list[tuple[speaker_documents.LoadedDoc, speaker_text.Rewrite]] = []
    empty: list[str] = []
    for uri in sorted(docs):
        d = docs[uri]
        if tag not in d.tags or held.covers(d.source_names, uri):
            continue
        expired = {
            t.turn_id for t in d.turn_map.turns if t.said_at is not None and t.said_at < cutoff
        }
        if not expired:
            continue
        if len(expired) == len(d.turn_map.turns):
            empty.append(uri)
            continue
        r = speaker_text.remove_turns(
            d.text,
            d.turn_map,
            d.row.title,
            turn_ids=expired,
            participants=_unheard(d.turn_map, expired),
            retitle_at=None,
            placeholder="",
            unfurled=d.unfurled,
        )
        cuts.append((d, r))
    if cuts:
        # Read here, beside the page's writes: the pass's own set was read at the start
        # of the namespace, and a thread a hold covers now is left as it is.
        kept = await legal_holds.held_documents(
            src.org, src.namespace, [d.source_uri for d, _ in cuts]
        )
        cuts = [(d, r) for d, r in cuts if d.source_uri not in kept]
    # A write against the version read numbers the revision after it.
    owed = {d.source_uri: d.row.revision + 1 for d, _ in cuts}
    await _owe(src, add=owed)
    ruled: dict[str, str] = {}  # written: address -> rule id
    for d, r in cuts:
        # A starter whose messages all went takes `source_author` and its tag with them.
        metadata, tags = kinds.author_kept(
            slack_domain.kept_metadata(
                json_object(d.row.metadata), d.row.title, r.text, r.turn_map
            ),
            d.row.tags,
            r.turn_map,
        )
        w = await speaker_documents.store_rewrite(
            src.org,
            src.namespace,
            d,
            r,
            cause="retention",
            run_id=visit.pass_id,
            actor=SYNC_WORKER_ACTOR,
            review_route="internal:retention",
            metadata=metadata,
            description=d.row.description,
            tags=tags,
        )
        uri = d.source_uri
        if not w.written:
            visit.void[uri] = owed[uri]  # read again at the next sweep
            continue
        visit.written += 1
        if not w.pending:  # a pending one stays owed until ClickHouse has it
            visit.due[uri] = w.revision
        if not passed.rules.rules:
            continue
        meta = source_rules.rewritten_meta(
            src, uri=uri, title=r.title, metadata=metadata, text=r.text, turn_map=r.turn_map
        )
        if rule_id := passed.matching(uri, meta):
            ruled[uri] = rule_id
    if ruled:
        await _note_stale(src, ruled)
    if empty:
        out = await document_removals.privacy_remove(
            src.org,
            src.namespace,
            empty,
            cause="retention",
            source=src,
            pass_id=visit.pass_id,
            actor=SYNC_WORKER_ACTOR,
            held=held,
            decided=document_removals.decided_for(src, "retention"),
        )
        result.removed += len(out.removed)
        result.deferred += len(out.deferred)
        metrics.record_governance_removals(
            kind=src.kind, cause="retention", removed=len(out.removed), deferred=len(out.deferred)
        )


async def _note_stale(src: KnowledgeSource, found: Mapping[str, str]) -> None:
    """Note `found` (address -> rule id) in the sync state's `rule_stale` within
    STALE_MAX, as a turn notes a copy a rule keeps out, so the rule leg removes it."""

    def note(stale: dict[str, str]) -> dict[str, str]:
        noted = dict(stale)
        for address, rule_id in found.items():
            if len(noted) < source_gate.STALE_MAX:
                noted.setdefault(address, rule_id)
        return noted

    await _edit_stale(src, note)


async def _edit_stale(
    src: KnowledgeSource, edit: Callable[[dict[str, str]], dict[str, str]]
) -> None:
    """The sync state's `rule_stale` as `edit` leaves it, written when it changed: under
    the sources lease, after a re-read, so a turn's newer entries stay."""
    async with source_ops.sources_lease(src.org, src.namespace):
        state = await source_ops._read_state(src)
        detail = domain.json_object(state.get("detail", ""))
        stale = source_gate.rule_stale_of(detail.get("rule_stale"))
        if (edited := edit(stale)) != stale:
            await source_ops._update_state(src, state, {"rule_stale": edited})


def _unheard(turn_map: TurnMap, removed: set[int]) -> list[int]:
    """The participants (indexes) with no turn left once `removed` go."""
    kept = {t.speaker_ref for t in turn_map.turns if t.turn_id not in removed}
    return [i for i in range(len(turn_map.participants)) if i not in kept]


def _except(owed: Mapping[str, int], uris: Collection[str]) -> dict[str, int]:
    return {u: r for u, r in owed.items() if u not in uris}


async def _purge_below(src: KnowledgeSource, below: Mapping[str, int]) -> set[str]:
    """Every version of each address below its revision, its chunks and vectors at once
    (`vectors="now"`), `document_purge.MAX_ADDRESSES` to a call; the addresses not
    purged. The holds are read by address before each call
    (`legal_holds.held_documents`): an address one covers then keeps its versions and is
    answered among those not purged. A failed call, or holds that cannot be read beside
    it, is noted on the pass, and the calls after it wait for the next visit."""
    uris = sorted(below)
    left: set[str] = set()
    for i in range(0, len(uris), document_purge.MAX_ADDRESSES):
        part = uris[i : i + document_purge.MAX_ADDRESSES]
        done: Collection[str] = ()
        try:
            # Read here, beside the delete: an address a hold covers now keeps its versions.
            kept = await legal_holds.held_documents(src.org, src.namespace, part)
            if free := [u for u in part if u not in kept]:
                with governance_journal.not_journalled("knowledge.rewrite_purge"):
                    res = await document_purge.purge_documents(
                        src.org,
                        src.namespace,
                        free,
                        below_revision={u: below[u] for u in free},
                        vectors="now",
                    )
                done = res.done
        except Exception as e:  # noqa: BLE001 — a failed purge, or holds unread beside it, keeps the rewrites; their addresses stay owed
            pass_context.note_failure(e, "source governance thread purge")
            return left | set(uris[i:])
        left |= set(part).difference(done)
    return left


async def _purge_owed(
    src: KnowledgeSource, owed: Mapping[str, int], held: HeldSet
) -> dict[str, int]:
    """The purges earlier visits' thread rewrites still owe: each runs once ClickHouse has
    its rewrite (no delivery of the head owed) and no hold covers the thread. Settled:
    those that ran, and those with nothing to purge, a document gone whole or a rewrite
    that never committed (a head below its revision). Under the Postgres authority the
    step is refused (`HeadUnpublished` or `HeadMoved`, 409) before it purges or settles
    while an address it would settle with nothing purged has a head above the row the
    facts read answered, or a head and no row there. Answers what stays owed."""
    if not owed:
        return {}
    uris = sorted(owed)
    heads = await document_state.head_facts(src.org, src.namespace, uris)
    unpublished = set(
        await documents_store.copies_owed_at(src.org, src.namespace, uris, SYNC_WORKER_ACTOR)
    )
    settled: dict[str, int] = {}
    due: dict[str, int] = {}
    for uri, revision in owed.items():
        head = heads.get(uri)
        if head is None or head.revision < revision:
            settled[uri] = revision
        elif uri not in unpublished and not held.covers(source_names_of(head.tags), uri):
            due[uri] = revision
    # Asked before the visit purges or drops: `settled` holds only what nothing is purged for.
    await document_removals.refuse_unpublished(src.org, src.namespace, sorted(settled), heads)
    settled |= _except(due, await _purge_below(src, due))
    await _owe(src, drop=settled)
    return _except(owed, settled)


async def _owe(
    src: KnowledgeSource,
    *,
    add: Mapping[str, int] | None = None,
    drop: Mapping[str, int] | None = None,
) -> None:
    """Under the sources lease, the thread purges owed (`add`) and settled (`drop`) in the
    source's governance row; no statement when both are empty."""
    if not add and not drop:
        return
    async with source_ops.sources_lease(src.org, src.namespace):
        await gov_store.update_state(
            src.org,
            src.namespace,
            src.name,
            source_id=src.source_id,
            delta=StateDelta(owed_add=add or {}, owed_drop=drop or {}),
        )


async def _store_deletions(
    src: KnowledgeSource,
    read: _Read,
    changes: Sequence[Change],
    stored: StoredControls,
    held: HeldSet,
    run: source_sync.Pass,
    result: GovernResult,
) -> bool:
    """What Zoom deleted, while the source follows the store: the candidates of its applied
    `store_check` changes and its own follow candidates, unless the absent share holds
    those (`_follow_held`). Off, nothing: an applied `store_check` change turned it on, so
    off means it was turned off since, and the settle step cancels them. A follow id in
    `unsettled` is a turn-off governance has not settled yet: the settle step cancels it,
    again if the op's own cancel finished, before this leg reads it again. Answers whether
    every id was drained."""
    if not stored.controls.follow_store:
        return True
    state = read.states.get(src.name)
    unsettled = (
        set(unsettled_of(state.detail))
        if state is not None and state.source_id == src.source_id
        else set()
    )
    ids = _store_check_ids(changes, unsettled, result.applied)
    if (follow := follow_change_id(src.source_id)) not in unsettled:
        result.store_held = await _follow_held(src, follow)
        if not result.store_held:
            ids.append(follow)
    return not ids or await _store_leg(src, stored, held, run, ids, result)


async def _follow_held(src: KnowledgeSource, follow: str) -> int:
    """The follow candidates held, 0 when none is: all of them while they are more than
    `knowledge_source_absent_share_max` of the source's live copies, as a listing that
    lacks that many is held (`observations.absent_over_share`), since so many deletions
    at once are more often a store's fault than a person's. They stay candidates: a pass
    that finds them within the share removes them, and turning following off cancels
    them. Two statements; the second only when there are candidates."""
    pending = await document_removals.count_candidates(
        src.org,
        src.namespace,
        cause="store_deleted",
        change_id=follow,
        source_name=src.name,
    )
    if not pending:
        return 0
    copies = await store.count_documents(src.org, src.namespace, domain.source_tag(src.name))
    share = float(settings.knowledge_source_absent_share_max)
    return pending if observations.absent_over_share(pending, copies=copies, share_max=share) else 0


def _store_check_ids(
    changes: Sequence[Change], unsettled: Collection[str], applied_now: Sequence[str]
) -> list[str]:
    """The check ids of the applied `store_check` changes still in `unsettled`, and of
    those this pass applied."""
    out: list[str] = []
    for change in changes:
        live = change.state == "applied" and change.change_id in unsettled
        if change.cause != "store_check" or not (live or change.change_id in applied_now):
            continue
        check_id = change.next.get("check_id")
        if isinstance(check_id, str) and check_id and check_id not in out:
            out.append(check_id)
    return out


async def _store_leg(
    src: KnowledgeSource,
    stored: StoredControls,
    held: HeldSet,
    run: source_sync.Pass,
    change_ids: Sequence[str],
    result: GovernResult,
) -> bool:
    """The `store_deleted` candidates of each change id, a batch at a time: a document
    whose head is gone already, or that is still the source's copy (tagged with it, and
    the same document the record names), is removed; any other is cancelled (written
    again since, which the sync does only when Zoom listed the transcript). Under the
    Postgres authority a batch is refused (`HeadUnpublished` or `HeadMoved`, 409) before
    it cancels while an address it would cancel has a head above the row the facts read
    answered. Answers whether every id was drained; the controls moving stops the
    leg."""
    tag = domain.source_tag(src.name)
    pass_id = new_pass_id()
    for change_id in change_ids:
        after = ("", "")
        while True:
            if run.left <= 0 or run.budget.exhausted():
                result.more = True
                return False
            limit = min(REMOVAL_BATCH, run.left)
            page = await document_removals.removals_where(
                src.org,
                src.namespace,
                state="candidate",
                cause="store_deleted",
                change_id=change_id,
                source_name=src.name,
                after=after,
                limit=limit,
            )
            if not page:
                break
            after = (page[-1].address_sha256, page[-1].removal_id)
            run.left -= len(page)
            with sequential_reads():
                version = await store_controls.controls_version(src.org, src.namespace, src.name)
            if version != stored.version:
                result.more = True  # the controls moved: the next pass uses them
                return False
            heads = await document_state.head_facts(
                src.org, src.namespace, [r.source_uri for r in page]
            )
            remove: list[str] = []
            cancel: list[Removal] = []
            for r in page:
                head = heads.get(r.source_uri)
                if (
                    head is None
                    or head.deleted
                    or (tag in head.tags and r.doc_id in ("", record_doc_id(head.doc_id)))
                ):
                    remove.append(r.source_uri)
                else:
                    cancel.append(r)
            if cancel:
                await document_removals.refuse_unpublished(
                    src.org, src.namespace, [r.source_uri for r in cancel], heads
                )
                await document_removals.set_state(src.org, src.namespace, cancel, "cancelled")
            if remove:
                out = await document_removals.privacy_remove(
                    src.org,
                    src.namespace,
                    remove,
                    cause="store_deleted",
                    source=src,
                    pass_id=pass_id,
                    actor=SYNC_WORKER_ACTOR,
                    held=held,
                    decided=document_removals.decided_for(src, "lookup"),
                    change_id=change_id,
                )
                result.removed += len(out.removed)
                result.deferred += len(out.deferred)
                metrics.record_governance_removals(
                    kind=src.kind,
                    cause="store_deleted",
                    removed=len(out.removed),
                    deferred=len(out.deferred),
                )
            if len(page) < limit:
                break
    return True


async def _still_due(
    src: KnowledgeSource, controls: Controls, cutoff: datetime, page: Sequence[Item]
) -> list[str]:
    """The page's addresses whose heads still say so: present, not deleted, tagged with
    the source, in scope and with an item time before the cut-off. One head read."""
    if not page:
        return []
    heads = await document_state.head_facts(src.org, src.namespace, [i.uri for i in page])
    tag = domain.source_tag(src.name)
    out: list[str] = []
    for item in page:
        head = heads.get(item.uri)
        if head is None or head.deleted or tag not in head.tags:
            continue
        at = lineage.item_time_of(head.metadata)
        if at is None or at >= cutoff:
            continue
        if controls.in_scope(src.kind, lineage.item_type_of(head.metadata)):
            out.append(item.uri)
    return out


# ======================================================================================
# Exclusion rules
# ======================================================================================


@dataclass(slots=True)
class RuleLeg:
    """What the rule leg leaves in the governance row."""

    swept_add: list[str] = field(default_factory=list)
    swept_drop: list[str] = field(default_factory=list)
    cursor_set: dict[str, str] = field(default_factory=dict)
    cursor_drop: list[str] = field(default_factory=list)
    removed: dict[str, int] = field(default_factory=dict)
    active: set[str] = field(default_factory=set)  # rules active in the namespace read
    done: set[str] = field(default_factory=set)  # active rules swept, before or now
    blocked: tuple[str, ...] = ()  # RULES_UNREADABLE when the re-read failed


async def _rule_leg(
    src: KnowledgeSource,
    read: _Read,
    changes: Sequence[Change],
    rows: Sequence[Mapping[str, Any]],
    held: HeldSet,
    run: source_sync.Pass,
    result: GovernResult,
) -> RuleLeg:
    """Sweep each active rule not swept yet and with no pending change, then delete the
    copies noted in `rule_stale` (`_stale_copies`). Rules are re-read under the turn
    lease, then their pending changes, and their version checked before each batch: a
    rule removed since is not swept further."""
    leg = RuleLeg()
    state = read.states.get(src.name)
    detail = state.detail if state is not None and state.source_id == src.source_id else {}
    first, _ = source_rules.decoded(src, rows)
    swept = set(swept_of(detail))
    cursors = sweep_cursors_of(detail)
    leg.swept_drop = sorted(r for r in swept if not first.active(r))
    leg.cursor_drop = sorted(r for r in cursors if not first.active(r))
    leg.active = {r.rule_id for r in first.rules}
    leg.done = swept & leg.active
    if not first.rules:
        return leg
    waiting = {  # a change this pass applied waits no more: its rule is swept now
        c.rule_id
        for c in changes
        if c.cause == "rule" and c.state == "pending" and c.change_id not in result.applied
    }
    wanted = {r.rule_id for r in first.rules if r.rule_id not in swept | waiting}
    sync = domain.json_object((await source_ops._read_state(src)).get("detail", ""))
    stale = source_gate.rule_stale_of(sync.get("rule_stale"))
    if not wanted and not stale:
        return leg
    try:
        with sequential_reads():
            version = await source_rules.rules_version(src)
            rules = await source_rules.rules_of(src)
    except RulesUnreadable:
        leg.blocked = (RULES_UNREADABLE,)
        return leg
    if wanted:
        wanted -= await _rules_waiting(src)
    pass_id = new_pass_id()
    for rule in (r for r in rules.rules if r.rule_id in wanted):
        start = cursors.get(rule.rule_id, "")
        if not await _sweep(src, rule, version, start, held, run, result, leg, pass_id):
            return leg
    await _stale_copies(src, rules, leg, stale, version, held, result, pass_id)
    return leg


async def _rules_waiting(src: KnowledgeSource) -> set[str]:
    """The rules of the source's pending changes, read after the rules with sequential
    consistency. The namespace read's two statements may land on replicas at different
    points, so it can hold a rule without the change written before it; this read
    cannot. One statement."""
    with sequential_reads():
        rows = await store_controls.read_changes(
            src.org, src.namespace, [src.name], states=("pending",)
        )
    return {
        str(r.get("rule_id") or "")
        for r in rows
        if r.get("cause") == "rule" and str(r.get("source_id")) == src.source_id
    }


async def _sweep(
    src: KnowledgeSource,
    rule: Rule,
    version: int,
    after: str,
    held: HeldSet,
    run: source_sync.Pass,
    result: GovernResult,
    leg: RuleLeg,
    pass_id: str,
) -> bool:
    """One rule's matches from `after`, in batches confirmed on their heads; False when a
    bound or a rules change cut it (the cursor is where to go on)."""
    found = await source_rules.stored_matches(
        src, [rule], after=after, stop=run.budget.exhausted, limit=run.left
    )
    items = found.of_rule_id(rule.rule_id)
    handed = after
    while items:
        if run.left <= 0 or run.budget.exhausted() or await _rules_moved(src, version):
            leg.cursor_set[rule.rule_id] = handed
            result.more = True
            return False
        batch, items = items[: min(REMOVAL_BATCH, run.left)], items[min(REMOVAL_BATCH, run.left) :]
        run.left -= len(batch)
        await _remove_matched(src, rule, batch, held, result, leg, pass_id)
        handed = batch[-1].uri
    if found.next_after:
        leg.cursor_set[rule.rule_id] = found.next_after
        result.more = True
        return False
    leg.swept_add.append(rule.rule_id)
    leg.cursor_drop.append(rule.rule_id)
    leg.done.add(rule.rule_id)
    return True


async def _rules_moved(src: KnowledgeSource, version: int) -> bool:
    with sequential_reads():
        return await source_rules.rules_version(src) != version


async def _remove_matched(
    src: KnowledgeSource,
    rule: Rule,
    batch: Sequence[StoredItem],
    held: HeldSet,
    result: GovernResult,
    leg: RuleLeg,
    pass_id: str,
) -> None:
    """The batch's items whose heads still say what was matched (present, not deleted,
    tagged with the source, at the revision matched), deleted for good."""
    heads = await document_state.head_facts(src.org, src.namespace, [i.uri for i in batch])
    tag = domain.source_tag(src.name)
    due = [
        i.uri
        for i in batch
        if (h := heads.get(i.uri)) is not None
        and not h.deleted
        and tag in h.tags
        and h.revision == i.revision
    ]
    await _remove(src, rule, due, held, result, leg, pass_id)


async def _remove(
    src: KnowledgeSource,
    rule: Rule,
    uris: Sequence[str],
    held: HeldSet,
    result: GovernResult,
    leg: RuleLeg,
    pass_id: str,
) -> None:
    """The rule's copies at `uris` removed for good, counted with the reason a person asked
    them for (`asked_reason`): a `document` rule's, privacy for one stored without it, ''
    for another kind."""
    if not uris:
        return
    rule_id = rule.rule_id
    out = await document_removals.privacy_remove(
        src.org,
        src.namespace,
        list(uris),
        cause="rule",
        source=src,
        pass_id=pass_id,
        actor=SYNC_WORKER_ACTOR,
        held=held,
        decided=document_removals.decided_for(src, "rule"),
        rule_id=rule_id,
    )
    result.removed += len(out.removed)
    result.deferred += len(out.deferred)
    leg.removed[rule_id] = leg.removed.get(rule_id, 0) + len(out.removed)
    metrics.record_governance_removals(
        kind=src.kind,
        cause="rule",
        reason=asked_reason(rule.kind, rule.reason),
        removed=len(out.removed),
        deferred=len(out.deferred),
    )


async def _stale_copies(
    src: KnowledgeSource,
    rules: RuleSet,
    leg: RuleLeg,
    stale: Mapping[str, str],
    version: int,
    held: HeldSet,
    result: GovernResult,
    pass_id: str,
) -> None:
    """Each stored copy noted in `rule_stale` (by a turn's exclusion or refused write, or
    by the thread leg's cut) under a swept, active rule: deleted when its head is still
    the source's; then the handled entries leave the sync state (`_edit_stale`). Under
    the Postgres authority the step is refused (`HeadUnpublished` or `HeadMoved`, 409)
    before it removes a copy or drops an entry while an address it would drop without a
    removal has a head above the row the facts read answered, or a head and no row
    there."""
    ours = {a: r for a, r in stale.items() if rules.active(r) and r in leg.done}
    if not ours or await _rules_moved(src, version):
        return
    heads = await document_state.head_facts(src.org, src.namespace, sorted(ours))
    tag = domain.source_tag(src.name)
    by_rule: dict[str, list[str]] = {}
    dropped: list[str] = []  # the addresses whose entries leave with no removal
    for address, rule_id in sorted(ours.items()):
        head = heads.get(address)
        if head is not None and not head.deleted and tag in head.tags:
            by_rule.setdefault(rule_id, []).append(address)
        else:
            dropped.append(address)
    await document_removals.refuse_unpublished(src.org, src.namespace, dropped, heads)
    by_id = {r.rule_id: r for r in rules.rules}
    for rule_id, uris in sorted(by_rule.items()):
        await _remove(src, by_id[rule_id], uris, held, result, leg, pass_id)
    await _edit_stale(src, lambda now: {a: r for a, r in now.items() if ours.get(a) != r})


async def _settle(
    src: KnowledgeSource,
    read: _Read,
    own: Sequence[Mapping[str, object]],
    leg_done: bool,
    now: datetime,
    result: GovernResult,
    swept: RuleLeg,
) -> list[str]:
    """Cancel the candidate records of each `unsettled` id whose change is done; answer the
    ids settled. An applied rule change is done once its rule is swept or not active
    (removed, or never written by a failed confirm): no sweep of it is left. A settle a
    lagging rules read makes early only cancels candidates; a sweep writes records of its
    own. A row of another source id has its ids cancelled each by itself."""
    state = read.states.get(src.name)
    ids = unsettled_of(state.detail) if state is not None else []
    by_id: dict[str, Change] = {}
    for r in own:
        if str(r.get("source_id")) != src.source_id:
            continue
        try:
            change = decode_change(r)
        except ControlsUnreadable:
            continue
        by_id[change.change_id] = change
    settled: list[str] = []
    for cid in ids:
        known = by_id.get(cid) if state is not None and state.source_id == src.source_id else None
        if known is not None and known.state == "pending":
            continue  # a cancel the namespace read has not seen yet
        if known is not None and known.state == "applied" and known.cause == "rule":
            sweeping = known.rule_id in swept.active and known.rule_id not in swept.done
            if sweeping and known.changed_at >= now - SETTLE_AFTER:
                continue
            target = cid
        elif known is not None and known.state == "applied":
            if not (leg_done or known.changed_at < now - SETTLE_AFTER):
                continue
            target = cid
            if known.cause == "store_check":
                check = known.next.get("check_id")
                target = check if isinstance(check, str) and check else cid
        else:
            target = cid  # cancelled, settled long ago, or a removed source's id
        result.candidates_cancelled += await document_removals.cancel_candidates(
            src.org, src.namespace, target
        )
        settled.append(cid)
    return settled


async def _settle_orphan(org: str, ns: str, name: str, tally: Tally) -> None:
    """A governance row with no active source that takes retention and `unsettled` ids:
    cancel each id's candidates by the id itself, outside any lease, then drop the ids
    from the row."""
    with customer.for_org(org, namespace=ns), pipeline_actor(SYNC_WORKER_ACTOR):
        set_worker_identity(WORKER, org=org, namespace=ns)
        with sequential_reads():
            row = (await gov_store.read_states(org, ns, [name])).get(name)
        if row is None:
            return
        ids = unsettled_of(row.detail)
        for cid in ids:
            tally.candidates_cancelled += await document_removals.cancel_candidates(org, ns, cid)
        async with source_ops.sources_lease(org, ns):
            await gov_store.update_state(
                org, ns, name, source_id=row.source_id, delta=StateDelta(drop_unsettled=tuple(ids))
            )


async def _retired_links(budget: PassBudget, tally: Tally, reads: PassReads) -> None:
    """Retract what each source `knowledge.source.remove` retired within
    RETIRED_LINKS_FOR still holds (docs/architecture/links.md): only a source whose sync
    state carries the removal's open mark (`domain.REMOVAL_MARK`), in an active namespace
    no open erasure may cover. An org at a time from the stored `_REPAIR_FROM`
    (`_repair_org`), read once there is an org to repair: a budget that ends in an org
    leaves the pass behind and the next one starting there. A failure is noted, and the
    next pass tries again."""
    if not await item_links_write.may_hold_rows():
        return
    since = utc_now() - RETIRED_LINKS_FOR
    by_org: dict[str, list[KnowledgeSource]] = {}
    try:
        retired = await store.retired_since(since)
        inactive = await reads.inactive_namespaces({(s.org, s.namespace) for s in retired})
        for src in retired:
            if (src.org, src.namespace) not in inactive:
                by_org.setdefault(src.org, []).append(src)
        start = await _REPAIR_FROM.read() if by_org else ""
    except Exception as e:  # noqa: BLE001 — an unread registry or first org must not take the pass's other counts with it
        pass_context.note_failure(e, "retired source links")
        return
    orgs = sorted(by_org)
    first = bisect.bisect_left(orgs, start)
    for org in orgs[first:] + orgs[:first]:
        try:
            if not await _repair_org(org, by_org[org], since, budget, tally):
                tally.behind = True
                await _store_repair_from(start, org)
                return
        except Exception as e:  # noqa: BLE001 — one org's unread marks or ledger must not stop the others
            pass_context.note_failure(e, "retired source links")
    await _store_repair_from(start, "")


async def _store_repair_from(start: str, org: str) -> None:
    """Store `org` as the org the next pass's repair starts at, unless this pass started
    there (`start`). A failed write is noted, and the next pass starts at `start`."""
    if org == start:
        return
    try:
        await _REPAIR_FROM.write(org)
    except Exception as e:  # noqa: BLE001 — the pass's repairs are made; only the next pass's first org is lost
        pass_context.note_failure(e, "retired source links")


async def _repair_org(
    org: str, sources: list[KnowledgeSource], since: datetime, budget: PassBudget, tally: Tally
) -> bool:
    """Whether the budget lasted through the repair of those of `sources`, retired in
    `org`, whose removal's mark since `since` is open: oldest removal first, each under
    its turn lease (`_repair_removed`), after one keyed read of their marks and one of the
    org's open erasures. A busy turn or a cut retraction leaves the pass behind."""
    if budget.exhausted():
        return False
    marks = await store.read_removal_marks(
        org, {(s.namespace, s.name): s.source_id for s in sources}
    )
    found: list[tuple[datetime, KnowledgeSource]] = []
    for src in sources:
        if (at := _open_mark(marks.get((src.namespace, src.name)), src, since)) is not None:
            found.append((at, src))
    if not found:
        return True
    erasures = await ledger_reads.open_namespace_erasures(org)
    for _, src in sorted(found, key=lambda f: (f[0], f[1].namespace, f[1].name)):
        if _erasure_may_cover(erasures, src.namespace):
            continue
        if budget.exhausted():
            return False
        try:
            with (
                customer.for_org(src.org, namespace=src.namespace),
                pipeline_actor(SYNC_WORKER_ACTOR),
            ):
                set_worker_identity(WORKER, org=src.org, namespace=src.namespace)
                await _repair_removed(src, since, budget, tally)
        except (leases.LeaseBusy, TimeoutError):
            tally.behind = True  # a turn of it still runs, or the budget cut the retraction
        except Exception as e:  # noqa: BLE001 — one source's failure must not stop the others
            pass_context.note_failure(e, "retired source links")
    return True


async def _repair_removed(
    src: KnowledgeSource, since: datetime, budget: PassBudget, tally: Tally
) -> None:
    """Under the removed source's turn lease, so no turn of it still writes: while no
    active source holds the name, the removal's mark is open and no erasure that may
    cover the namespace has opened, `retract_source` when the source holds an item, then
    the mark recorded done (`source_ops.mark_removal_done`), both within the budget. A
    cut or failed retraction lets the lease expire rather than release it."""
    async with leases.cluster_lease(
        turn_lease_name(src.org, src.namespace, src.name), ttl_s=TURN_LEASE_TTL_S
    ) as lease:
        key = (src.namespace, src.name)
        with sequential_reads():
            if await store.get_source(src.org, src.namespace, src.name) is not None:
                return  # added again under the name: the new source's turns own it
            marks = await store.read_removal_marks(src.org, {key: src.source_id})
            if _open_mark(marks.get(key), src, since) is None:
                return  # the state no longer carries an open mark of this source
            if _erasure_may_cover(
                await ledger_reads.open_namespace_erasures(src.org), src.namespace
            ):
                return
            holds = await item_links_write.holds_items(src)
        if holds:
            if (left := budget.stop_after - time.monotonic()) <= 0:
                tally.behind = True  # nothing sent: the lease is released
                return
            try:
                async with asyncio.timeout(left):
                    # A statement still running once the lease is left to expire ends
                    # before the lease does.
                    with statement_timeout(leases.statement_bound(TURN_LEASE_TTL_S)):
                        await item_links_write.retract_source(src)
            except BaseException:  # re-raised: a statement it sent may still land
                lease.let_expire()
                raise
            tally.retired_links += 1
        wait_s = max(
            0.0, min(source_ops.SOURCES_LEASE_WAIT_S, budget.stop_after - time.monotonic())
        )
        try:
            await source_ops.mark_removal_done(src, utc_now(), wait_s=wait_s)
        except OverloadedError:
            tally.behind = True  # the namespace's sources lease is busy


def _open_mark(
    mark: Mapping[str, Any] | None, src: KnowledgeSource, since: datetime
) -> datetime | None:
    """When `src` was removed, while its removal's mark `mark` is since `since` and the
    repair has not finished it (`domain.removal_mark`)."""
    read = domain.removal_mark(mark, src.source_id)
    return read.at if read is not None and read.at >= since and not read.done else None


def _erasure_may_cover(erasures: list[dict[str, Any]], namespace: str) -> bool:
    """Whether one of the open namespace erasures `erasures` may cover `namespace`."""
    return any(may_cover(str(r["scope_type"]), str(r["scope_value"]), namespace) for r in erasures)


# ======================================================================================
# The release leg's evaluator, and a hold's conflicts
# ======================================================================================


async def retention_verdicts(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, hold_release.Verdict]:
    """A released deferral of cause `retention`: remove while the source's retention still
    says so on the head now, cancel once it does not, keep while the controls cannot be
    read."""
    if src is None or not src.active or not domain.retention_governed(src):
        return {r.removal_id: "cancel" for r in removals}
    try:
        controls = await source_controls.controls_of(src)
    except ControlsUnreadable:
        return {r.removal_id: "keep" for r in removals}
    cutoff = controls.cutoff(utc_now())
    if cutoff is None:
        return {r.removal_id: "cancel" for r in removals}
    try:
        heads = await document_state.head_facts(
            src.org, src.namespace, [r.source_uri for r in removals]
        )
    except Exception as e:  # noqa: BLE001 — an unread head is no verdict: the records wait for the next pass
        log.warning(
            "%s: %s: heads not read, %d deferred records kept: %s",
            WORKER,
            src.name,
            len(removals),
            e,
        )
        return {r.removal_id: "keep" for r in removals}
    tag = domain.source_tag(src.name)
    out: dict[str, hold_release.Verdict] = {}
    for r in removals:
        head = heads.get(r.source_uri)
        if head is None or head.deleted:
            out[r.removal_id] = "remove"  # gone already: the leg marks the record removed
        elif tag not in head.tags:
            out[r.removal_id] = "cancel"  # no longer this source's copy
        else:
            at = lineage.item_time_of(head.metadata)
            due = (
                at is not None
                and at < cutoff
                and controls.in_scope(src.kind, lineage.item_type_of(head.metadata))
            )
            out[r.removal_id] = "remove" if due else "cancel"
    return out


async def store_deleted_verdicts(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, hold_release.Verdict]:
    """A released deferral of cause `store_deleted` of a recording source: remove when the
    head is gone already, while the source follows the store, or when the record is one
    of a check an applied `store_check` change confirmed; cancel otherwise, and once the
    source is gone; keep while the controls or the changes cannot be read. The store is
    not asked again."""
    if src is None or not src.active or not domain.served(src):
        return {r.removal_id: "cancel" for r in removals}
    try:
        controls = await source_controls.controls_of(src)
        with sequential_reads():
            rows = await store_controls.read_changes(
                src.org, src.namespace, [src.name], states=("applied",)
            )
        confirmed = {
            check_id
            for c in decode_acting(rows, src.source_id)
            if c.cause == "store_check" and isinstance(check_id := c.next.get("check_id"), str)
        }
        heads = await document_state.head_facts(
            src.org, src.namespace, [r.source_uri for r in removals]
        )
    except Exception as e:  # noqa: BLE001 — an unread state is no verdict: the records wait for the next pass
        log.warning(
            "%s: %s: state not read, %d deferred records kept: %s",
            WORKER,
            src.name,
            len(removals),
            e,
        )
        return {r.removal_id: "keep" for r in removals}
    out: dict[str, hold_release.Verdict] = {}
    for r in removals:
        head = heads.get(r.source_uri)
        gone = head is None or head.deleted
        due = gone or controls.follow_store or (bool(r.change_id) and r.change_id in confirmed)
        out[r.removal_id] = "remove" if due else "cancel"
    return out


async def hold_conflicts(
    org: str, targets: Mapping[tuple[str, str], Sequence[tuple[str, str]]]
) -> dict[tuple[str, str], HoldConflicts]:
    """Per (namespace, hold label) ('' for a place dry run's hold) from its (kind, value)
    targets: what it keeps that its sources' retention would delete now. A source target
    counts its governance row's `retention_pending`; a document target not under one of
    the same hold's source targets counts when its live head is past the retention of a
    source its tags name; `rule_matched` counts the rule removals deferred on holds that
    its targets cover whose rule is still active on its live source. A record whose rule
    was removed is left out, though the release removes it when another rule of the
    source matches it then: judging that takes the copies, more than a count reads;
    `revocation_purge` counts the deferred records whose purge a revoked credential asked
    for that its targets cover (`_revocations_held`). One read of the deferred rule
    removals and one head read per namespace with a document target, then one read each
    of the sources, controls, governance rows and (with deferred rule removals) rules of
    every namespace at once, however many holds a page answers. Raises on a failed read
    (the caller answers `conflicts` null)."""
    names: set[tuple[str, str]] = set()
    docs: dict[str, set[str]] = {}
    for (ns, _label), ts in targets.items():
        names |= {(ns, v) for k, v in ts if k == "source"}
        docs.setdefault(ns, set()).update(v for k, v in ts if k == "document")
    revoked = await _revocations_held(org, targets)
    deferred = await gov_store.deferred_rule_removals(org, sorted(docs))
    ruled = {(ns, d.source_name) for ns, records in deferred.items() for d in records}
    heads: dict[str, dict[str, HeadFacts]] = {}
    for ns, uris in sorted(docs.items()):
        if uris:
            heads[ns] = await document_state.head_facts(org, ns, sorted(uris))
            live_heads = [h for h in heads[ns].values() if not h.deleted]
            names |= {(ns, n) for h in live_heads for n in source_names_of(h.tags)}
    if not names and not ruled:
        return {key: HoldConflicts(revocation_purge=revoked[key]) for key in targets}
    with sequential_reads():
        found = await store.active_sources_in(org, sorted({ns for ns, _ in names | ruled}))
    live = {(s.namespace, s.name): s for s in found if domain.retention_governed(s)}
    wanted = sorted(k for k in names if k in live)
    rows = await store_controls.read_controls_across(org, wanted) if wanted else {}
    states = await gov_store.read_states_across(org, wanted) if wanted else {}
    in_force = await _rules_in_force(org, live, ruled)
    counted = {
        ns: [d for d in records if (ns, d.source_name, d.rule_id) in in_force]
        for ns, records in deferred.items()
    }
    now = utc_now()
    controls: dict[tuple[str, str], Controls] = {}
    for key in wanted:
        src, row = live[key], rows.get(key)
        try:
            controls[key] = (
                decode_controls(row, kind=src.kind, source_id=src.source_id).controls
                if row is not None
                else defaults(src.kind, src.source_id)
            )
        except ControlsUnreadable:
            continue  # undecodable controls count 0
    out: dict[tuple[str, str], HoldConflicts] = {}
    for (ns, label), ts in targets.items():
        own_sources = {v for k, v in ts if k == "source"}
        n = 0
        for name in own_sources:
            key, state = (ns, name), states.get((ns, name))
            if key not in controls or not controls[key].retention_days:
                continue
            if state is not None and state.source_id == live[key].source_id:
                n += counts_of(state.detail)["retention_pending"]
        for uri in {v for k, v in ts if k == "document"}:
            fact = heads.get(ns, {}).get(uri)
            if fact is None or fact.deleted:
                continue
            tagged = source_names_of(fact.tags)
            if tagged & own_sources:
                continue  # counted with its source
            governed = [(live[(ns, t)].kind, c) for t in tagged if (c := controls.get((ns, t)))]
            if _past_retention(fact, governed, now):
                n += 1
        out[(ns, label)] = HoldConflicts(
            past_retention=n,
            rule_matched=_rule_matched(counted.get(ns, ()), ts),
            revocation_purge=revoked[(ns, label)],
        )
    return out


async def _revocations_held(
    org: str, targets: Mapping[tuple[str, str], Sequence[tuple[str, str]]]
) -> dict[tuple[str, str], int]:
    """Per hold, the deferred records whose purge a revoked credential asked for that its
    targets cover: in its namespace and the namespace's mirrors by a source target's name,
    and in its namespace by a document target its source targets do not name, read at the
    targets themselves, so a draft that no active hold's targets match yet counts as its
    placed hold would. Two statements with a source target, and one with a document
    target, for every hold of the answer at once: none for holds that name neither."""
    namespaces = sorted(
        {ns for (ns, _), ts in targets.items() if any(k == "source" for k, _ in ts)}
    )
    owner_of = await mirrors_store.mirrors_of(org, namespaces)  # mirror -> namespace
    counts = await holds_store.deferred_counts(org, [*namespaces, *owner_of])
    at = {(ns, v) for (ns, _), ts in targets.items() for k, v in ts if k == "document"}
    on_docs = await holds_store.deferred_at(org, at, cause=REMOVAL_CAUSE)
    out: dict[tuple[str, str], int] = {}
    for (ns, label), ts in targets.items():
        sources = {v for k, v in ts if k == "source"}
        docs = {v for k, v in ts if k == "document"}
        n = sum(
            c
            for (where, name, why), c in counts.items()
            if why == REMOVAL_CAUSE and name in sources and owner_of.get(where, where) == ns
        )
        n += sum(
            1 for where, uri, name in on_docs if where == ns and uri in docs and name not in sources
        )
        out[(ns, label)] = n
    return out


async def _rules_in_force(
    org: str,
    live: Mapping[tuple[str, str], KnowledgeSource],
    ruled: set[tuple[str, str]],
) -> set[tuple[str, str, str]]:
    """(namespace, source name, rule id) of the active rules of the live sources among
    `ruled`, a rule row of an earlier source of the name left out: one statement for every
    namespace, none without a live source."""
    keys = sorted(k for k in ruled if k in live)
    if not keys:
        return set()
    return {
        (ns, name, rule_id)
        for ns, name, source_id, rule_id in await store_rules.active_rule_ids(org, keys)
        if live[(ns, name)].source_id == source_id
    }


def _rule_matched(
    records: Sequence[gov_store.DeferredRule], targets: Sequence[tuple[str, str]]
) -> int:
    """The rule removals deferred on holds that a hold's targets cover: a source target
    by the record's source name, a document target by its address; each record once."""
    sources = {v for k, v in targets if k == "source"}
    docs = {v for k, v in targets if k == "document"}
    return sum(1 for d in records if d.source_name in sources or d.uri in docs)


def _past_retention(
    head: HeadFacts, governed: Sequence[tuple[str, Controls]], now: datetime
) -> bool:
    """Whether the head is past the retention, and in the scope, of one of its sources'
    (kind, controls)."""
    at = lineage.item_time_of(head.metadata)
    if at is None:
        return False
    item_type = lineage.item_type_of(head.metadata)
    return any(
        (cut := c.cutoff(now)) is not None and at < cut and c.in_scope(kind, item_type)
        for kind, c in governed
    )


async def rule_verdicts(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, hold_release.Verdict]:
    """A released deferral of cause `rule`: remove while the rule its record names is
    active on the source owning the document, or while another of its rules whose change
    has applied matches the copy now; cancel once neither holds (the rule removed or its
    change cancelled, the source gone, the copy no longer the source's); keep while the
    rules, the heads, the pending changes or the copies cannot be read. The record names
    only the last rule that swept the document, so a document two rules match is judged
    again on the others when that rule is removed; a record whose rule is active is not
    judged again, as an admin confirmed what it matched."""
    if src is None or not src.active or not domain.served(src):
        return {r.removal_id: "cancel" for r in removals}
    try:
        rules = await source_rules.rules_of(src)
    except RulesUnreadable:
        return {r.removal_id: "keep" for r in removals}
    tag = domain.source_tag(src.name)
    try:
        heads = await document_state.head_facts(
            src.org, src.namespace, [r.source_uri for r in removals]
        )
        orphaned = [
            r.source_uri
            for r in removals
            if not rules.active(r.rule_id)
            and (h := heads.get(r.source_uri)) is not None
            and not h.deleted
            and tag in h.tags
        ]
        matched = await _matched_by_applied_rules(src, rules, orphaned)
    except Exception as e:  # noqa: BLE001 — an unread head, pending change or copy is no verdict: the records wait for the next pass
        log.warning(
            "%s: %s: heads, changes or copies not read, %d deferred records kept: %s",
            WORKER,
            src.name,
            len(removals),
            e,
        )
        return {r.removal_id: "keep" for r in removals}
    out: dict[str, hold_release.Verdict] = {}
    for r in removals:
        head = heads.get(r.source_uri)
        if head is None or head.deleted:
            out[r.removal_id] = "remove"  # gone already: the leg marks the record removed
        elif tag not in head.tags:
            out[r.removal_id] = "cancel"
        elif rules.active(r.rule_id) or r.source_uri in matched:
            out[r.removal_id] = "remove"
        else:
            out[r.removal_id] = "cancel"
    return out


async def _matched_by_applied_rules(
    src: KnowledgeSource, rules: RuleSet, uris: Sequence[str]
) -> set[str]:
    """Those of `uris` whose copy one of the source's rules matches now, leaving out a
    rule whose change is still pending (an admin may cancel it): one read of the pending
    changes, then the copies'; no read without addresses or rules."""
    if not uris or not rules.rules:
        return set()
    waiting = await _rules_waiting(src)
    applied = [r for r in rules.rules if r.rule_id not in waiting]
    return await source_rules.copies_matched(src, applied, uris)


hold_release.register("*", "retention", retention_verdicts)
hold_release.register("*", "rule", rule_verdicts)
hold_release.register("recording", "store_deleted", store_deleted_verdicts)
