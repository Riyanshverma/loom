"""knowledge.source.set_retention — one source's retention, previewed, confirmed and
pending for an hour (docs/architecture/source-governance.md).

A change that deletes nothing (lengthen, clear, a scope that reaches less) is in force at
once. One that deletes stored documents needs a dry run's `preview_sha256` and the
source's name in `confirm`; it is then a pending change for `PENDING_DELAY`, which
`cancel_pending` stops and the governance worker applies. Every plan, count and hash is
read outside the namespace's sources lease; under it the op re-reads the state, compares
its fingerprint with the one the plan was read on, and writes (`preview_stale` when the
state moved).

The state access here (`controls_of`, `controls_for_turn`, `write_controls`) is what the
sync gate and governance read; an unreadable row is `ControlsUnreadable`, never the
defaults.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, NamedTuple, TypeVar

from server.auth import authz, machines, reach
from server.core import ch, ch_params
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    BadConfigError,
    HoldsUnreadableError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.app import registration
from server.knowledge.api.models_sources import (
    EffectiveRetention,
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceSetRetentionOutput,
    PendingChange,
    RetentionByType,
    RetentionValues,
    RuleOut,
    StoreCheck,
    WouldDelete,
)
from server.knowledge.app import document_removals, legal_holds, source_rules, store_check
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain import store_check as check
from server.knowledge.domain.legal_holds import (
    HeldSet,
    HoldsUnreadable,
    source_names_of,
    unreadable_message,
)
from server.knowledge.domain.removals import MAX_CANDIDATES, MECHANISM_OF_CAUSE
from server.knowledge.domain.source_controls import (
    ACTING_STATES,
    APPLIED_FIELDS,
    AUTHORED_KINDS,
    CHANGE_CAUSES,
    CHANGE_STATES,
    CHANGES_WINDOW,
    PENDING_DELAY,
    PREVIEW_TTL,
    RETENTION_CAUSES,
    RETENTION_GATES,
    RETENTION_KINDS,
    RETENTION_UNREADABLE,
    SOURCE_BACKFILL_MIGRATION,
    SOURCE_CONTROLS_MIGRATION,
    UNREADABLE_RESTORED,
    BotThreads,
    Change,
    Controls,
    ControlsUnreadable,
    Item,
    RetentionRequest,
    StateDelta,
    StoredControls,
    Thread,
    bucket_of,
    by_type_of,
    counts_of,
    decode_acting,
    decode_change,
    decode_controls,
    defaults,
    digest_sorted,
    kind_not_ready,
    live_buckets,
    merge,
    merge_blocked,
    not_governable,
    restored_sentence,
    retention_not_governable,
    shortened,
    store_kind_refused,
    utc_instant,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.store_check import CheckState, follow_change_id, new_check_id, started
from server.knowledge.store import source_controls as store
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_rules as rules_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store import store_check as check_store
from server.memory.app import decision_lineage
from server.memory.app.provenance import writer_actor
from server.memory.domain.lineage import ITEM_TYPES
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.storage import retention_overrides

log = logging.getLogger(__name__)

# Addresses one preview counts decisions for (5 calls of removal_effects); past it the
# counts are lower bounds and `decisions_exact` false.
# not a setting: it holds one preview to at most 30 statements
DECISION_COUNT_MAX = 5_000
CANDIDATE_PAGE = MAX_CANDIDATES
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_STALE = "The documents changed since this preview. Review the new counts and confirm again."
_MOVED = "This source's retention changed meanwhile. Review it and save again."
_CONTROLS_UNREADABLE = (
    "Loom couldn't read this source's controls: save its retention again, on or off, then "
    "make this change."
)
_SYNC_OFF = "Loom cannot ask Zoom while source syncing is off on this deployment; ask the operator."
_CHECK_REQUIRED = "Loom needs a finished Zoom check first."
_FOLLOWING = (
    "This source already deletes the transcripts Zoom deletes: Loom asks Zoom about each one "
    "every week, so there is no check to start."
)
BACKFILL_KIND_TEXT = (
    "backfill_days and backfill_all apply to a source assigned to a worker (worker, mapped, "
    "table, push or feed sources); a slack source sets its window when it is added."
)
SCOPE_TEXT = "This source's documents are not discussions; its retention takes scope all."
T = TypeVar("T")


# ======================================================================================
# Who takes controls
# ======================================================================================


async def require_controls_fleet(
    kind: str = "", retention_days: int = 0, *, assigned: bool = False
) -> None:
    """A write of source controls is refused until every live replica runs the controls
    migration: a build before it would fetch an item past a retention it does not read.
    One of a retention above 0 on a `kind` of `RETENTION_GATES` waits for that kind's
    migration too: an older build reads the row as unreadable. Any write of an `assigned`
    source's controls waits for the backfill migration instead: a build before it stores
    the source's uploads past their retention or window."""
    first = SOURCE_BACKFILL_MIGRATION if assigned else SOURCE_CONTROLS_MIGRATION
    await machines.require_fleet(ch.get_client(), first)
    if retention_days and (at := RETENTION_GATES.get(kind)):
        await machines.require_fleet(ch.get_client(), at)


def require_governable(src: KnowledgeSource) -> None:
    """Exclusions and document rules: a source this build serves, or a mirrored source the
    sync writes into the namespace's mirror (`domain.governed`)."""
    if not domain.governed(src):
        raise not_governable(src.name)


def require_retention_governable(src: KnowledgeSource) -> None:
    """Retention: a source this build serves, or one assigned to a worker subject whose
    copies live in the namespace (`domain.retention_governed`). Only the assigned one also
    takes the first-run window, and only a served recording source the store check."""
    if not domain.retention_governed(src):
        raise retention_not_governable(src)


def require_controls_kind(src: KnowledgeSource) -> None:
    """Retention above 0 only on a kind whose turn feeds every listed item to the gate."""
    if src.kind not in RETENTION_KINDS:
        raise kind_not_ready(src.kind)


# ======================================================================================
# State access
# ======================================================================================


async def stored_controls(src: KnowledgeSource) -> StoredControls:
    """The source's stored controls; the defaults with no row or a row of another source
    id. ControlsUnreadable for an unreadable row or a failed read."""
    try:
        with sequential_reads():  # a replica behind an op's write would answer the old value
            rows = await store.read_controls(src.org, src.namespace, [src.name])
    except Exception as e:  # a failed read is an unreadable row: fail closed
        raise ControlsUnreadable("the controls could not be read") from e
    row = rows.get(src.name)
    if row is None:
        return StoredControls(defaults(src.kind, src.source_id), "")
    return decode_controls(row, kind=src.kind, source_id=src.source_id)


async def controls_of(src: KnowledgeSource) -> Controls:
    """Defaults with no row or a row of another source id; ControlsUnreadable for an
    unreadable row or a failed read."""
    return (await stored_controls(src)).controls


async def controls_for_turn(src: KnowledgeSource) -> Controls:
    """controls_of, and ControlsUnreadable when an acting change row of the source id
    (pending, or applied within CHANGES_WINDOW) does not decode or cannot be read: the rows
    governance judges, so the two writers of retention_unreadable agree. Two statements."""
    controls = await controls_of(src)
    try:
        with sequential_reads():
            rows = await store.read_changes(
                src.org,
                src.namespace,
                [src.name],
                states=ACTING_STATES,
                since=utc_now() - CHANGES_WINDOW,
            )
    except Exception as e:  # a failed read is an unreadable row: fail closed
        raise ControlsUnreadable("the change rows could not be read") from e
    decode_acting(rows, src.source_id)
    return controls


async def write_controls(
    src: KnowledgeSource, controls: Controls, *, actor: str, raw_scope: str | None = None
) -> None:
    """The caller holds the sources lease and read the row it replaces. `raw_scope` None
    keeps the stored explicit scope. Two statements (version, insert)."""
    if raw_scope is None:
        raw_scope = (await stored_controls(src)).raw_scope
    version = await store.controls_next_version(src.org, src.namespace, src.name)
    await store.insert_controls(
        [store.controls_row(src, controls, raw_scope, actor=actor, version=version)]
    )


class UnreadableChange(NamedTuple):
    change_id: str  # a String column: always readable
    cause: str  # as stored ('' when not one of CHANGE_CAUSES)
    rule_id: str
    row: Mapping[str, Any]  # the raw row, rewritten as `cancelled` by the recovery


@dataclass(slots=True)
class SourceState:
    stored: StoredControls | None  # None: unreadable
    changes: list[Change]  # every change of this source id that decodes
    unreadable_changes: list[UnreadableChange]  # rows of this source id that do not decode
    versions: tuple[int, tuple[tuple[str, int], ...]]  # controls, every (change_id, version)
    source_id: str = ""

    @property
    def changes_readable(self) -> bool:
        return not self.unreadable_changes

    def pending_retention(self) -> Change | None:
        return next(
            (c for c in self.changes if c.cause in RETENTION_CAUSES and c.state == "pending"),
            None,
        )

    def change(self, change_id: str) -> Change | None:
        return next((c for c in self.changes if c.change_id == change_id), None)

    def fingerprint(self) -> tuple[Any, ...]:
        """Equal before the plan and under the lease = nothing was written meanwhile."""
        return (self.source_id, *self.versions)


async def read_state(src: KnowledgeSource) -> SourceState:
    """Controls and every change of the source: two statements, sequential_reads()."""
    with sequential_reads():
        controls = await store.read_controls(src.org, src.namespace, [src.name])
        rows = await store.read_changes(src.org, src.namespace, [src.name], states=CHANGE_STATES)
    row = controls.get(src.name)
    try:
        stored: StoredControls | None = (
            decode_controls(row, kind=src.kind, source_id=src.source_id)
            if row is not None
            else StoredControls(defaults(src.kind, src.source_id), "")
        )
    except ControlsUnreadable:
        stored = None
    changes: list[Change] = []
    unreadable: list[UnreadableChange] = []
    versions: list[tuple[str, int]] = []
    for r in rows:
        if str(r.get("source_id") or "") != src.source_id:
            continue
        versions.append((str(r["change_id"]), int(r.get("version") or 0)))
        try:
            changes.append(decode_change(r))
        except ControlsUnreadable:
            cause = str(r.get("cause") or "")
            unreadable.append(
                UnreadableChange(
                    str(r["change_id"]),
                    cause if cause in CHANGE_CAUSES else "",
                    str(r.get("rule_id") or ""),
                    r,
                )
            )
    own_version = (
        int(row.get("version") or 0) if row and str(row.get("source_id")) == src.source_id else 0
    )
    return SourceState(
        stored, changes, unreadable, (own_version, tuple(sorted(versions))), src.source_id
    )


# ======================================================================================
# The plan
# ======================================================================================


@dataclass(slots=True)
class Plan:
    """The source's items past the new cut-off at `now`, read once: every live bucket's
    set is a subset of it (an earlier bucket's cut-off is earlier). For a chat source,
    also every thread a live bucket may count as shortened."""

    src: KnowledgeSource
    before: Controls
    after: Controls
    now: datetime
    items: list[Item]  # in address order, unique, each with an item time
    unknown_time: int
    values: dict[str, Any]  # the hash's `values`
    fingerprint: tuple[Any, ...]  # SourceState.fingerprint() the plan was read on
    threads: list[Thread] = field(default_factory=list)  # in address order
    _encoded: list[bytes] = field(init=False, repr=False)
    _times: list[datetime] = field(init=False, repr=False)
    _was_in: list[bool] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        kind = self.src.kind
        self._encoded = [i.uri.encode() for i in self.items]
        self._times = [i.item_time for i in self.items if i.item_time is not None]
        self._was_in = [self.before.in_scope(kind, i.item_type) for i in self.items]

    def at(self, as_of: datetime) -> list[Item]:
        """The items the change deletes at `as_of`, in address order."""
        return self._select(as_of, self.items)

    def shortened(self, as_of: datetime) -> list[Thread]:
        """The threads the change removes older messages from at `as_of`."""
        return shortened(self.threads, self.src.kind, self.before, self.after, as_of)

    def shortened_held(self, as_of: datetime, held: HeldSet) -> tuple[int, int]:
        """`shortened(as_of)` counted (no hold keeps, a hold keeps): by address or by any
        source the thread is tagged with, as the governance pass tests them."""
        threads = self.shortened(as_of)
        kept = sum(1 for t in threads if held.covers(source_names_of(t.tags), t.uri))
        return len(threads) - kept, kept

    def preview(self, as_of: datetime) -> str:
        n = len(self.shortened(as_of))
        return digest_sorted(self._hashed(n), as_of, self._select(as_of, self._encoded))

    async def match(self, sha: str) -> datetime | None:
        """The bucket whose preview `sha` is, or None: newest first, stopping at the first
        match, in a thread."""
        if len(sha) != 64:
            return None
        return await asyncio.to_thread(self._match, sha)

    def _match(self, sha: str) -> datetime | None:
        """A bucket whose preview deletes or shortens something, as a confirm needs."""
        for b in live_buckets(self.now):
            chosen = self._select(b, self._encoded)
            n = len(self.shortened(b))
            if (chosen or n) and digest_sorted(self._hashed(n), b, chosen) == sha:
                return b
        return None

    def _hashed(self, shortened: int) -> dict[str, Any]:
        """The hash's `values` with the count of `shortened` threads, held ones included,
        when there are any, so a preview made before it moved no longer confirms."""
        return {**self.values, "shortened": shortened} if shortened else self.values

    def _select(self, at: datetime, column: Sequence[T]) -> list[T]:
        """Entries of `column` (parallel to `items`) newly past retention at `at`: the
        cut-offs once per call, one zip, no call per item."""
        after_cut, before_cut = self.after.cutoff(at), self.before.cutoff(at)
        if after_cut is None:
            return []
        return [
            x
            for x, t, w in zip(column, self._times, self._was_in, strict=True)
            if t < after_cut and not (w and before_cut is not None and t < before_cut)
        ]


def _values(src: KnowledgeSource, after: Controls) -> dict[str, Any]:
    return {
        "op": "set_retention",
        "source_id": src.source_id,
        "retention_days": after.retention_days,
        "retention_scope": after.retention_scope,
    }


def scope_types(src: KnowledgeSource, controls: Controls) -> list[str]:
    return [t for t in ITEM_TYPES if controls.in_scope(src.kind, t)]


async def plan_retention(
    src: KnowledgeSource, state: SourceState, before: Controls, after: Controls, now: datetime
) -> Plan:
    """Read outside the sources lease."""
    items, unknown_time = await gov_store.plan_items(
        src.org,
        src.namespace,
        domain.source_tag(src.name),
        types=scope_types(src, after),
        cutoff=after.cutoff(now) or _EPOCH,
    )
    threads: list[Thread] = []
    if (cut := after.cutoff(now)) is not None and after.rewrites_threads(src.kind):
        oldest = min(live_buckets(now))
        threads = await gov_store.plan_threads(
            src.org,
            src.namespace,
            domain.source_tag(src.name),
            first_before=cut,
            last_from=after.cutoff(oldest) or cut,
        )
    return Plan(
        src,
        before,
        after,
        now,
        items,
        unknown_time,
        _values(src, after),
        state.fingerprint(),
        threads,
    )


async def would_delete_answer(
    plan: Plan, as_of: datetime, held: HeldSet, *, with_hash: bool
) -> WouldDelete:
    items = await asyncio.to_thread(plan.at, as_of)
    unheld = [i for i in items if not held.covers(plan.src.name, i.uri)]
    counted = [i.uri for i in unheld[:DECISION_COUNT_MAX]]  # address order: the same subset
    unfrozen = frozen = 0
    for page in itertools.batched(counted, decision_lineage.REMOVAL_EFFECTS_MAX):
        effects = await decision_lineage.removal_effects(
            plan.src.org, plan.src.namespace, list(page)
        )
        for a, b in effects.values():
            unfrozen, frozen = unfrozen + a, frozen + b
    shortened_n, shortened_held = await asyncio.to_thread(plan.shortened_held, as_of, held)
    return WouldDelete(
        documents=len(unheld),
        by_type=RetentionByType(**by_type_of(i.item_type for i in unheld)),
        decisions_deleted=unfrozen,
        restorable=False,
        decisions_kept=frozen,
        decisions_exact=len(unheld) <= DECISION_COUNT_MAX,
        documents_on_hold=len(items) - len(unheld),
        unknown_time=plan.unknown_time,
        shortened=shortened_n,
        shortened_on_hold=shortened_held,
        as_of=as_of,
        expires_at=as_of + PREVIEW_TTL,
        preview_sha256=await asyncio.to_thread(plan.preview, as_of) if with_hash else "",
        store_check=None,
    )


# ======================================================================================
# Effective retention and the views list and inspect serve
# ======================================================================================


async def namespace_retention(org: str, namespace: str) -> tuple[int, str]:
    """(days, owner) of the namespace's documents TTL; (0, '') under the Postgres
    authority, where document TTLs are refused."""
    if not retention_overrides.namespace_retention_applies("loom.documents"):
        return 0, ""
    row = await registration.namespace_row(org, namespace) or {}
    own = int(row.get("retention_days") or 0)
    if own:
        return own, "namespace"
    inherited = await registration.namespace_retention_days(org, namespace)
    if inherited:
        return inherited, "org"
    return int(settings.retention_documents_days), "namespace"


def effective_retention(
    controls: Controls, ns_days: int, ns_owner: str
) -> EffectiveRetention | None:
    """The one that deletes first: fewest days; a tie goes to the source (item time is
    never later than ingest time)."""
    own = controls.retention_days
    if own and (not ns_days or own <= ns_days):
        return EffectiveRetention(days=own, owner="source", clock="item_time")
    if ns_days and ns_owner in ("namespace", "org"):
        return EffectiveRetention(days=ns_days, owner=ns_owner, clock="ingest_time")  # type: ignore[arg-type]
    return None


def pending_view(change: Change, *, admin: bool) -> PendingChange:
    return PendingChange(
        id=change.change_id,
        cause=change.wire_cause(admin=admin),
        deletes_at=change.deletes_at,
        documents=change.documents,
        by_type=RetentionByType(**change.by_type),
        previous=dict(change.previous) if admin else None,
        next=dict(change.next) if admin else None,
        confirmed_by=change.confirmed_by if admin else None,
    )


@dataclass(slots=True)
class GovernanceView:
    unreadable: bool  # the controls row or an acting change row did not decode (blocks)
    controls_unreadable: bool  # the controls row did not decode: the values are defaults
    retention_days: int
    retention_scope: str
    effective: EffectiveRetention | None
    unknown_time: int
    pending: int  # held included for an admin, left out otherwise
    pending_changes: list[PendingChange]
    recording_links: bool = False  # a recording source's switch; off when unreadable
    optout_reaction: str = ""  # a Slack source's opt-out reaction; '' when unreadable
    rules_unreadable: bool = False  # a rule row did not decode, or the rules were unread
    rule_counts: dict[str, int] = field(default_factory=dict)
    excluded_items: dict[str, int] = field(default_factory=dict)
    rules: list[RuleOut] | None = None  # namespace admins only
    follow_store: bool = False  # off when unreadable
    store_check: StoreCheck | None = None  # a recording source's, for an admin only
    # The follow candidates governance holds over the absent share, while it follows.
    store_deleted_held: int = 0
    secret_policy: str = ""  # '' for the deployment default, and when unreadable
    secret_allow_pattern_count: int = 0
    exclude_authors: list[str] | None = None  # a chat source's, for an admin only
    bot_threads: dict[str, Any] | None = None  # a chat source's, for an admin only
    # An assigned source's first-run window; None reads every item, and on every other
    # source, whose entry keeps its own (a Slack source's, from its channels' read).
    backfill_days: int | None = None
    unfurl_json: str = ""  # the unfurl option as stored, raw; '' when unreadable

    def fields(self) -> dict[str, Any]:
        """The entry fields list and inspect set; `backfill_days` only when a window is
        stored, so None leaves the entry's own."""
        window = {} if self.backfill_days is None else {"backfill_days": self.backfill_days}
        return {
            **window,
            "rule_counts": self.rule_counts,
            "excluded_items": self.excluded_items,
            "rules": self.rules,
            "retention_days": self.retention_days,
            "retention_scope": self.retention_scope,
            "effective_retention": self.effective,
            "retention_unknown_time": self.unknown_time,
            "retention_pending": self.pending,
            "pending_changes": self.pending_changes,
            "retention_unreadable": self.controls_unreadable,
            "recording_links": self.recording_links,
            "optout_reaction": self.optout_reaction,
            "follow_store": self.follow_store,
            "store_check": self.store_check,
            "secret_policy": self.secret_policy,
            "secret_allow_pattern_count": self.secret_allow_pattern_count,
            "exclude_authors": self.exclude_authors,
            "bot_threads": self.bot_threads,
        }


async def governance_views(
    org: str,
    namespace: str,
    sources: Sequence[KnowledgeSource],
    *,
    admin: bool,
    syncs: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, GovernanceView]:
    """One view per source that takes retention (`domain.retention_governed`): four
    statements (controls, acting changes, governance rows, exclusion rules), a fifth for an
    admin shown a recording source (its store check rows), the namespace's retention,
    whatever the count, and the sync states when the caller has not read them (`syncs`). A
    failed read answers every view unreadable (the source's sync reads blocked too), never
    the defaults."""
    with_views = [s for s in sources if domain.retention_governed(s)]
    if not with_views:
        return {}
    names = [s.name for s in with_views]
    recordings = [s.name for s in with_views if s.kind == "recording"]
    now = utc_now()
    try:
        controls = await store.read_controls(org, namespace, names)
        changes = await store.read_changes(
            org, namespace, names, states=ACTING_STATES, since=now - CHANGES_WINDOW
        )
        states = await gov_store.read_states(org, namespace, names)
        rule_rows = await rules_store.read_active(org, namespace, names)
        if syncs is None:
            syncs = await sources_store.read_states(
                org, namespace, {s.name: s.source_id for s in with_views}
            )
        checks = (
            await check_store.read_checks(org, namespace, recordings)
            if admin and recordings
            else {}
        )
        ns_days, ns_owner = await namespace_retention(org, namespace)
    except Exception as e:  # noqa: BLE001 — the list answers; the sources read unreadable
        degradations.partial("knowledge.source", "governance_unread", e)
        return {s.name: _unread_view(s) for s in with_views}
    by_source: dict[str, list[Mapping[str, Any]]] = {}
    for r in changes:
        by_source.setdefault(str(r["source_name"]), []).append(r)
    rules_by: dict[str, list[Mapping[str, Any]]] = {}
    for r in rule_rows:
        rules_by.setdefault(str(r["source_name"]), []).append(r)
    views: dict[str, GovernanceView] = {}
    for s in with_views:
        view = _view(
            s,
            controls.get(s.name),
            by_source.get(s.name, []),
            states.get(s.name),
            ns_days,
            ns_owner,
            admin=admin,
            check_view=store_check.view(store_check.decoded(checks.get(s.name), s), now)
            if admin and s.kind == "recording"
            else None,
        )
        if domain.governed(s):  # an assigned source takes no exclusion rules
            sync = domain.json_object((syncs.get(s.name) or {}).get("detail", ""))
            _rules_view(view, s, rules_by.get(s.name, []), states.get(s.name), sync, admin=admin)
        views[s.name] = view
    return views


def _rules_view(
    view: GovernanceView,
    src: KnowledgeSource,
    rows: Sequence[Mapping[str, Any]],
    state: gov_store.StoredState | None,
    sync: Mapping[str, Any],
    *,
    admin: bool,
) -> None:
    """The view's rule fields: counts for every reader, the rules for an admin."""
    ruleset, bad = source_rules.decoded(src, rows)
    view.rules_unreadable = bool(bad)
    view.rule_counts = source_rules.rule_counts(ruleset, bad)
    view.excluded_items = source_rules.excluded_items(ruleset, sync)
    if admin:
        view.rules = source_rules.rule_outs(
            ruleset,
            bad,
            gov_detail=state.detail
            if state is not None and state.source_id == src.source_id
            else {},
            sync_detail=sync,
            pending={
                p.cause.removeprefix("rule:"): p.id
                for p in view.pending_changes
                if p.cause.startswith("rule:")
            },
        )


def _unread_view(src: KnowledgeSource) -> GovernanceView:
    controls = defaults(src.kind, src.source_id)
    return GovernanceView(
        True, True, 0, controls.retention_scope, None, 0, 0, [], rules_unreadable=True
    )


def _view(
    src: KnowledgeSource,
    row: Mapping[str, Any] | None,
    rows: Sequence[Mapping[str, Any]],
    state: gov_store.StoredState | None,
    ns_days: int,
    ns_owner: str,
    *,
    admin: bool,
    check_view: StoreCheck | None,
) -> GovernanceView:
    controls_unreadable = False
    try:
        controls = (
            decode_controls(row, kind=src.kind, source_id=src.source_id).controls
            if row is not None
            else defaults(src.kind, src.source_id)
        )
    except ControlsUnreadable:
        controls, controls_unreadable = defaults(src.kind, src.source_id), True
    pending: list[PendingChange] = []
    changes_unreadable = False
    for r in rows:
        if str(r.get("source_id") or "") != src.source_id:
            continue
        try:
            change = decode_change(r)
        except ControlsUnreadable:
            changes_unreadable = True
            continue
        if change.state == "pending":
            pending.append(pending_view(change, admin=admin))
    counts = (
        counts_of(state.detail) if state and state.source_id == src.source_id else counts_of({})
    )
    held = counts["retention_pending_held"]
    follows = src.kind == "recording" and controls.follow_store
    return GovernanceView(
        unreadable=controls_unreadable or changes_unreadable,
        controls_unreadable=controls_unreadable,
        retention_days=controls.retention_days,
        retention_scope=controls.retention_scope,
        effective=effective_retention(controls, ns_days, ns_owner),
        unknown_time=counts["retention_unknown_time"],
        pending=counts["retention_pending"]
        if admin
        else max(0, counts["retention_pending"] - held),
        pending_changes=pending,
        recording_links=src.kind == "recording" and controls.recording_links,
        optout_reaction=controls.optout_reaction,
        follow_store=follows,
        store_check=check_view,
        store_deleted_held=counts["store_deleted_held"] if follows else 0,
        secret_policy=controls.secret_policy,
        secret_allow_pattern_count=len(controls.secret_allow_patterns),
        exclude_authors=(
            list(controls.exclude_authors) if admin and src.kind in AUTHORED_KINDS else None
        ),
        bot_threads=(
            _bot_threads_view(controls.bot_threads)
            if admin and src.kind in AUTHORED_KINDS
            else None
        ),
        backfill_days=controls.backfill_days,
        unfurl_json=controls.unfurl_json,
    )


def _bot_threads_view(rule: BotThreads) -> dict[str, Any]:
    """A chat source's bot thread rule as the wire shows it (`KnowledgeSourceBotThreads`)."""
    return {
        "exclude": rule.exclude,
        "keep_channels": list(rule.keep_channels),
        "keep_authors": list(rule.keep_authors),
    }


async def is_admin(org: str, namespace: str) -> bool:
    """One admin check per response; None counts as not admin, and a request narrowed to
    an audience is none."""
    return not reach.narrowed() and await authz.row_reach(org, namespace, Role.ADMIN) is True


# ======================================================================================
# The op
# ======================================================================================


async def handle_knowledge_source_set_retention(
    input: KnowledgeSourceSetRetentionInput,
) -> KnowledgeSourceSetRetentionOutput:
    name = domain.normalize_name(input.name)
    if input.cancel_pending:  # sent alone
        return await _cancel_call(input, name)
    if input.start_store_check:  # sent alone
        return await _start_store_check(input, name)
    # Everything below reads outside the sources lease; a dry run never takes it.
    src, state = await _checked(input, name)
    stored = state.stored or StoredControls(defaults(src.kind, src.source_id), "")
    before = stored.controls
    after = merge(src.kind, stored, _request(input))
    # The window deletes nothing, so it is in force at once, beside a retention change
    # that waits its hour.
    in_force = replace(before, backfill_days=after.backfill_days)
    if (
        state.stored is not None
        and after == before
        and (not input.dry_run or input.follow_store is not None)
    ):
        return await _answer(
            src,
            before,
            changed=False,
            state=state,
            store_check=await _check_shown(src) if input.follow_store else None,
        )
    if state.stored is not None and in_force != before and after == in_force:  # the window alone
        if input.dry_run:  # the values in force; nothing is written
            return await _answer(src, before, changed=False, state=state)
        return await _set_window(input, src, after)
    if (waiting := state.pending_retention()) is not None:
        raise _change_pending(waiting)
    if input.follow_store is not None:  # on previews the check's finds; off is at once
        return await (_follow_on if input.follow_store else _follow_off)(input, src, state, stored)
    held = await _held(src)
    now = utc_now()
    plan = await plan_retention(src, state, before, after, now)
    as_of = bucket_of(now)
    if input.dry_run:
        would = await would_delete_answer(plan, as_of, held, with_hash=True)
        return await _answer(
            src, before, changed=False, unreadable=state.stored is None, would_delete=would
        )
    deletes, confirms = await _takes_confirm(plan, as_of)
    matched = await _confirmed(src, input, plan, as_of, held, deletes=deletes) if confirms else None
    chosen = await asyncio.to_thread(plan.at, matched) if matched is not None else []
    change: Change | None = None
    async with source_ops.sources_lease(input.org, input.namespace):  # re-read, compare, write
        with sequential_reads():
            again = await source_ops._source_or_404(input.org, input.namespace, name)
        # The fingerprint misses a switch to a mirror that found no change to cancel.
        require_retention_governable(again)
        fresh = await read_state(again)
        moved = fresh.fingerprint() != plan.fingerprint
        if not moved and not confirms:  # deletes nothing: in force at once
            await write_controls(src, after, actor=writer_actor(), raw_scope=_raw(stored, input))
            await _clear_blocked(src, (RETENTION_UNREADABLE,))
        elif not moved:
            # An unreadable row is rewritten with the values in force, a new window too.
            if state.stored is None or in_force != before:
                await write_controls(
                    src, in_force, actor=writer_actor(), raw_scope=stored.raw_scope
                )
            change = await _open_change_row(
                src,
                chosen,
                held,
                cause="retention",
                previous=before.retention_values(),
                next_=after.retention_values(),
            )
            await _clear_blocked(src, (RETENTION_UNREADABLE,))
    if moved:
        raise await _refusal_on(again, fresh, input, held)
    if change is not None:
        await _record_change_candidates(src, change, chosen)
        await _after_controls_change(src, in_force, held)
        return await _answer(
            src,
            in_force,
            changed=True,
            pending_change=change,
            previous=_previous(before) if in_force != before else None,
        )
    await _after_controls_change(src, after, held)
    return await _answer(src, after, changed=True, previous=_previous(before))


async def _set_window(
    input: KnowledgeSourceSetRetentionInput, src: KnowledgeSource, after: Controls
) -> KnowledgeSourceSetRetentionOutput:
    """A save that changes only an assigned source's first-run window, which deletes
    nothing: in force at once with no plan, whether a retention change waits its hour or
    not, which the answer names. The source and its controls are read again under the
    lease: a source switched to a mirror since the first read is refused, retention a
    pass or another admin wrote meanwhile stays, and a row that no longer decodes is
    refused, since the first read's values would undo what changed it."""
    async with source_ops.sources_lease(input.org, input.namespace):  # re-read, set, write
        again = await source_ops.fresh_under_lease(src, "knowledge.source.set_retention")
        require_retention_governable(again)
        fresh = await read_state(again)
        if (current := fresh.stored) is None:
            raise PreconditionFailedError(_MOVED, reason="preview_stale")
        in_force = replace(current.controls, backfill_days=after.backfill_days)
        await write_controls(again, in_force, actor=writer_actor(), raw_scope=current.raw_scope)
    return await _answer(
        again, in_force, changed=True, state=fresh, previous=_previous(current.controls)
    )


async def _checked(
    input: KnowledgeSourceSetRetentionInput, name: str
) -> tuple[KnowledgeSource, SourceState]:
    """The source a save names and its state, read outside the sources lease, once every
    refusal that needs no plan has passed: a source that takes no retention, fields it
    does not take, unreadable changes, a save over a controls row that does not decode
    that would keep fields it does not send (`_keeps_unsent`), and a fleet behind for a
    write."""
    with sequential_reads():
        src = await source_ops._source_or_404(input.org, input.namespace, name)
    require_retention_governable(src)
    _refuse_follow(input, src)
    # A Slack source sets its window when it is added; an assigned source's documents are
    # no discussions.
    assigned = domain.is_assigned(src)
    if _window_sent(input) and not assigned:
        raise BadConfigError(BACKFILL_KIND_TEXT, reason="backfill_not_supported")
    if assigned and input.retention_scope == "discussions":
        raise BadConfigError(SCOPE_TEXT, reason="retention_scope_not_supported")
    if input.retention_days:
        require_controls_kind(src)
    state = await read_state(src)
    if not state.changes_readable:
        raise _change_unreadable(state)
    if state.stored is None and _keeps_unsent(input):
        # The defaults it would be saved beside would undo the retention, scope and
        # secret policy the row holds.
        raise PreconditionFailedError(_CONTROLS_UNREADABLE, reason=RETENTION_UNREADABLE)
    if not input.dry_run:
        await require_controls_fleet(src.kind, input.retention_days or 0, assigned=assigned)
    return src, state


async def _takes_confirm(plan: Plan, as_of: datetime) -> tuple[bool, bool]:
    """(deletes, confirms): a change that deletes documents or cuts messages from threads,
    held ones included as they go once the hold ends, takes the typed confirm and the
    pending hour; any other is in force at once."""
    deletes = bool(await asyncio.to_thread(plan.at, as_of))
    return deletes, deletes or bool(await asyncio.to_thread(plan.shortened, as_of))


def _request(input: KnowledgeSourceSetRetentionInput) -> RetentionRequest:
    return RetentionRequest(
        input.retention_days,
        input.retention_scope,
        input.follow_store,
        input.backfill_days,
        input.backfill_all,
    )


def _previous(controls: Controls) -> RetentionValues:
    """The values a call that changed them at once replaced."""
    return RetentionValues(**controls.retention_values(), backfill_days=controls.backfill_days)


def _window_sent(input: KnowledgeSourceSetRetentionInput) -> bool:
    return input.backfill_days is not None or input.backfill_all


def _keeps_unsent(input: KnowledgeSourceSetRetentionInput) -> bool:
    """Whether a save sends no `retention_days`, the one field whose save rewrites the
    whole controls row by design: it keeps every field it does not send as stored. A
    `follow_store` save is one, since it goes in a save of its own (`_refuse_follow`): it
    writes the row it read with the switch turned."""
    return input.retention_days is None


def _refuse_follow(input: KnowledgeSourceSetRetentionInput, src: KnowledgeSource) -> None:
    """`follow_store` on a kind other than `recording`, or beside a retention field:
    follow-the-store is a retention setting, saved in a change of its own."""
    if input.follow_store is not None and src.kind != "recording":
        raise store_kind_refused(src.kind, "follow_store")
    if input.follow_store is not None and (
        input.retention_days is not None or input.retention_scope
    ):
        turn = "on" if input.follow_store else "off"
        raise BadConfigError(
            f"Turn {turn} deleting what Zoom deleted in a save of its own.", reason="one_change"
        )


# ======================================================================================
# The store check and follow-the-store
# ======================================================================================


async def _check_shown(src: KnowledgeSource) -> StoreCheck:
    return store_check.view(await store_check.read_check(src), utc_now())


def _pending_check(state: SourceState) -> Change | None:
    return next(
        (c for c in state.changes if c.cause == "store_check" and c.state == "pending"), None
    )


def _follows(state: SourceState) -> bool:
    return state.stored is not None and state.stored.controls.follow_store


def _start_refusal(state: SourceState) -> Exception | None:
    """Why a check cannot start: a pending `store_check` change (a new check would cancel
    the candidates that change is bound to), or a source that follows the store already
    (its sweeps ask Zoom, and governance would never remove what a check found)."""
    if (waiting := _pending_check(state)) is not None:
        return _change_pending(waiting)
    if _follows(state):
        return BadConfigError(_FOLLOWING, reason="follow_store_on")
    return None


async def _start_store_check(
    input: KnowledgeSourceSetRetentionInput, name: str
) -> KnowledgeSourceSetRetentionOutput:
    """Start a store check, or answer the one running (`_start_refusal` first). The new
    check's first slice cancels the old check's candidates (`CheckState.replaces`), so
    none of its open records hides an address from the new one. A row a removed source of
    the same name left has its candidates cancelled first, since the new row replaces the
    ids it holds."""
    if (
        input.retention_days is not None
        or input.retention_scope
        or input.follow_store is not None
        or _window_sent(input)
        or input.dry_run
        or input.confirm
        or input.preview_sha256
    ):
        raise ValidationError("start_store_check: send it alone")
    with sequential_reads():
        src = await source_ops._source_or_404(input.org, input.namespace, name)
    require_retention_governable(src)
    if src.kind != "recording":
        raise store_kind_refused(src.kind, "start_store_check")
    if not settings.knowledge_source_sync_enabled:
        raise BadConfigError(_SYNC_OFF, reason="sync_off")
    await require_controls_fleet()
    state = await read_state(src)
    if not state.changes_readable:
        raise _change_unreadable(state)
    if (refusal := _start_refusal(state)) is not None:
        raise refusal
    row = await store_check.read_row(src)
    current = store_check.decoded(row, src)
    controls, unreadable = _in_force(src, state)
    if current.state == "running":
        return await _answer(
            src,
            controls,
            changed=False,
            unreadable=unreadable,
            store_check=store_check.view(current, utc_now()),
        )
    if row is not None and row.source_id != src.source_id:
        for change_id in check.left_open(row.source_id, row.detail):  # paged and idempotent
            await document_removals.cancel_candidates(src.org, src.namespace, change_id)
    total = await sources_store.count_documents(src.org, src.namespace, domain.source_tag(src.name))
    written: CheckState | None = None
    async with source_ops.sources_lease(input.org, input.namespace):  # five statements
        with sequential_reads():
            again = await source_ops._source_or_404(input.org, input.namespace, name)
        fresh = await read_state(again)
        refusal = _start_refusal(fresh)
        now_check = await store_check.read_check(again)
        if refusal is None and now_check.state != "running":
            written = started(now_check, new_check_id(), total, utc_now())
            await check_store.write_checks(
                src.org,
                src.namespace,
                {src.name: check_store.StoredCheck(src.source_id, check.encode(written))},
            )
    if refusal is not None:
        raise refusal
    return await _answer(
        src,
        controls,
        changed=written is not None,
        unreadable=unreadable,
        store_check=store_check.view(written or now_check, utc_now()),
    )


class CheckPlan(Plan):
    """The live documents a done store check found Zoom deleted: every one at any
    `as_of`, so only `as_of` varies between a preview's buckets."""

    def _select(self, at: datetime, column: Sequence[T]) -> list[T]:
        return list(column)


async def plan_store_check(
    src: KnowledgeSource, state: SourceState, before: Controls, current: CheckState, now: datetime
) -> CheckPlan:
    """Read outside the sources lease: the check's candidate records, paged, whose
    documents are live copies of the source."""
    found: dict[str, Item] = {}
    after_key = ("", "")
    while True:
        page = await document_removals.removals_where(
            src.org,
            src.namespace,
            state="candidate",
            cause="store_deleted",
            change_id=current.check_id,
            source_name=src.name,
            after=after_key,
            limit=CANDIDATE_PAGE,
        )
        for r in page:
            found.setdefault(r.source_uri, Item(r.source_uri, r.item_time, r.item_type))
        if len(page) < CANDIDATE_PAGE:
            break
        after_key = (page[-1].address_sha256, page[-1].removal_id)
    live: set[str] = set()
    for part in ch_params.chunks(sorted(found)):
        live |= set(
            await sources_store.copies_named(
                src.org, src.namespace, part, tag=domain.source_tag(src.name)
            )
        )
    after = replace(before, follow_store=True)
    values = {**_values(src, after), "follow_store": True, "check_id": current.check_id}
    items = [found[u] for u in sorted(found) if u in live]
    return CheckPlan(src, before, after, now, items, 0, values, state.fingerprint())


async def _follow_on(
    input: KnowledgeSourceSetRetentionInput,
    src: KnowledgeSource,
    state: SourceState,
    stored: StoredControls,
) -> KnowledgeSourceSetRetentionOutput:
    """Turn follow-the-store on against a done check: what it found Zoom deleted is
    previewed and confirmed like a retention change, then pending for PENDING_DELAY as a
    `store_check` change. With nothing to delete it is on at once, and no change settles
    the check's candidates (their documents are gone already); their open records would
    hide those addresses from the follow sweeps, so the check id goes into `unsettled`
    under the lease and its candidates are cancelled after it."""
    before = stored.controls
    after = replace(before, follow_store=True)
    current = await store_check.read_check(src)
    shown = store_check.view(current, utc_now())
    if shown.state != "done":
        if input.dry_run:
            return await _answer(src, before, changed=False, store_check=shown)
        raise _check_required(shown)
    held = await _held(src)
    now = utc_now()
    plan = await plan_store_check(src, state, before, current, now)
    as_of = bucket_of(now)
    if input.dry_run:
        would = await would_delete_answer(plan, as_of, held, with_hash=True)
        would.store_check = shown
        return await _answer(src, before, changed=False, would_delete=would, store_check=shown)
    deletes = bool(plan.items)
    if deletes:
        await _confirmed(src, input, plan, as_of, held)
    change: Change | None = None
    async with source_ops.sources_lease(input.org, input.namespace):  # re-read, compare, write
        with sequential_reads():
            again = await source_ops._source_or_404(input.org, input.namespace, src.name)
        fresh = await read_state(again)
        now_check = await store_check.read_check(again)
        moved = (
            fresh.fingerprint() != plan.fingerprint
            or now_check.check_id != current.check_id
            or now_check.shown(utc_now()) != "done"
        )
        if not moved and not deletes:  # deletes nothing: on at once
            if current.missing_at_store:
                await _add_unsettled(src, (current.check_id,))
            await write_controls(src, after, actor=writer_actor(), raw_scope=stored.raw_scope)
            await _clear_blocked(src, (RETENTION_UNREADABLE,))
        elif not moved:
            change = await _open_change_row(
                src,
                plan.items,
                held,
                cause="store_check",
                previous={"follow_store": False},
                next_={"follow_store": True, "check_id": current.check_id},
            )
            await _clear_blocked(src, (RETENTION_UNREADABLE,))
    if moved:
        raise await _follow_refusal(again, fresh, now_check, input, held)
    if change is not None:
        await _after_controls_change(src, before, held)
        return await _answer(src, before, changed=True, pending_change=change, store_check=shown)
    if current.missing_at_store:  # paged and idempotent; governance retries a failure
        await document_removals.cancel_candidates(src.org, src.namespace, current.check_id)
    await _after_controls_change(src, after, held)
    return await _answer(
        src,
        after,
        changed=True,
        previous=_previous(before),
        store_check=shown,
    )


def _check_required(shown: StoreCheck) -> PreconditionFailedError:
    return PreconditionFailedError(
        _CHECK_REQUIRED, reason="store_check_required", store_check=shown.model_dump(mode="json")
    )


async def _follow_refusal(
    src: KnowledgeSource,
    fresh: SourceState,
    current: CheckState,
    input: KnowledgeSourceSetRetentionInput,
    held: HeldSet,
) -> Exception:
    """The refusal of a follow-the-store confirm whose state or check moved after its
    plan."""
    if not fresh.changes_readable:
        return _change_unreadable(fresh)
    if (waiting := fresh.pending_retention()) is not None:
        return _change_pending(waiting)
    now = utc_now()
    shown = store_check.view(current, now)
    if shown.state != "done":
        return _check_required(shown)
    stored = fresh.stored or StoredControls(defaults(src.kind, src.source_id), "")
    plan = await plan_store_check(src, fresh, stored.controls, current, now)
    return await _stale(plan, bucket_of(now), held)


async def _follow_off(
    input: KnowledgeSourceSetRetentionInput,
    src: KnowledgeSource,
    state: SourceState,
    stored: StoredControls,
) -> KnowledgeSourceSetRetentionOutput:
    """Turn follow-the-store off, at once: it deletes nothing. The source's follow-mode
    candidates and those of the checks that turned it on are cancelled after the lease;
    their ids go into `unsettled` first, since a retry finds the switch off and answers
    unchanged, so governance finishes a cancel this call does not."""
    before = stored.controls
    after = replace(before, follow_store=False)
    if input.dry_run:
        return await _answer(src, before, changed=False)
    ids = [follow_change_id(src.source_id), *_applied_check_ids(state)]
    async with source_ops.sources_lease(input.org, input.namespace):  # re-read, compare, write
        with sequential_reads():
            again = await source_ops._source_or_404(input.org, input.namespace, src.name)
        fresh = await read_state(again)
        moved = fresh.fingerprint() != state.fingerprint()
        if not moved:
            # Off, nothing is held: the held count goes with the candidates it counted.
            await _add_unsettled(src, ids, counts={"store_deleted_held": 0})
            await write_controls(src, after, actor=writer_actor(), raw_scope=stored.raw_scope)
            await _clear_blocked(src, (RETENTION_UNREADABLE,))
    if moved:
        if not fresh.changes_readable:
            raise _change_unreadable(fresh)
        if (waiting := fresh.pending_retention()) is not None:
            raise _change_pending(waiting)
        raise PreconditionFailedError(_MOVED, reason="preview_stale")
    for change_id in ids:  # paged and idempotent
        await document_removals.cancel_candidates(src.org, src.namespace, change_id)
    return await _answer(src, after, changed=True, previous=_previous(before))


def _applied_check_ids(state: SourceState) -> list[str]:
    """The check ids the source's applied `store_check` changes name."""
    return list(
        dict.fromkeys(
            check_id
            for change in state.changes
            if change.cause == "store_check"
            and change.state == "applied"
            and isinstance(check_id := change.next.get("check_id"), str)
            and check_id
        )
    )


async def _confirmed(
    src: KnowledgeSource,
    input: KnowledgeSourceSetRetentionInput,
    plan: Plan,
    as_of: datetime,
    held: HeldSet,
    *,
    deletes: bool = True,
) -> datetime:
    """The bucket of the dry run a deleting or shortening change confirms: the source's
    name typed in `confirm`, and a hash one of the live buckets still answers."""
    if domain.normalize_name(input.confirm) != src.name:
        would = await would_delete_answer(plan, as_of, held, with_hash=False)
        what = "these documents" if deletes else "these messages"
        raise ValidationError(
            f"Type the source's name ({domain.shown(src.name)}) in `confirm` to delete {what}.",
            code="CONFIRM_REQUIRED",
            would_delete=would.model_dump(mode="json"),
        )
    if (matched := await plan.match(input.preview_sha256)) is None:
        raise await _stale(plan, as_of, held)
    return matched


def _raw(stored: StoredControls, input: KnowledgeSourceSetRetentionInput) -> str:
    """The scope a call sent, else the stored explicit one (notion keeps its `all`)."""
    return input.retention_scope or stored.raw_scope


async def _held(src: KnowledgeSource) -> HeldSet:
    """The held set of where the source's copies live (its namespace, or a mirrored
    source's mirror); HOLDS_UNREADABLE when it cannot be read, since an unread hold state
    would count everything held. A mirrored source in a namespace with no mirror holds no
    copy, so none is held."""
    if not domain.has_home(src):
        return HeldSet({}, {})
    try:
        return await legal_holds.held_set(src.org, domain.home(src)[0])
    except HoldsUnreadable as e:
        log.warning("legal holds unread: %s", type(e).__name__)
        raise HoldsUnreadableError(unreadable_message("holds")) from e


async def _stale(plan: Plan, as_of: datetime, held: HeldSet) -> PreconditionFailedError:
    would = await would_delete_answer(plan, as_of, held, with_hash=False)
    return PreconditionFailedError(
        _STALE, reason="preview_stale", would_delete=would.model_dump(mode="json")
    )


async def _refusal_on(
    src: KnowledgeSource,
    fresh: SourceState,
    input: KnowledgeSourceSetRetentionInput,
    held: HeldSet,
) -> Exception:
    """The refusal of a confirm whose state moved after its plan: the state the person
    confirms against now, with its counts."""
    if not fresh.changes_readable:
        return _change_unreadable(fresh)
    if (waiting := fresh.pending_retention()) is not None:
        return _change_pending(waiting)
    stored = fresh.stored or StoredControls(defaults(src.kind, src.source_id), "")
    after = merge(src.kind, stored, _request(input))
    now = utc_now()
    plan = await plan_retention(src, fresh, stored.controls, after, now)
    return await _stale(plan, bucket_of(now), held)


def _change_unreadable(state: SourceState) -> PreconditionFailedError:
    ids = [c.change_id for c in state.unreadable_changes]
    return PreconditionFailedError(
        f"Loom couldn't read a pending change of this source ({', '.join(ids)}). Cancel it "
        "to go on: nothing it would delete is deleted.",
        reason="change_unreadable",
        change_ids=ids,
    )


def _change_pending(c: Change) -> PreconditionFailedError:
    return PreconditionFailedError(
        f"A deletion is pending: {c.documents} documents will be deleted at "
        f"{c.deletes_at:%H:%M} UTC. Stop it with cancel_pending {c.change_id}, or wait until "
        "it applies.",
        reason="change_pending",
        pending_change=pending_view(c, admin=True).model_dump(mode="json"),
    )


async def _open_change_row(
    src: KnowledgeSource,
    chosen: Sequence[Item],
    held: HeldSet,
    *,
    cause: str,
    previous: Mapping[str, Any],
    next_: Mapping[str, Any],
) -> Change:
    """Under the lease: the next `pc_<n>` of the namespace, pending for PENDING_DELAY from
    the confirm, its counts those of the confirmed set without the held documents. Three
    statements."""
    unheld = [i for i in chosen if not held.covers(src.name, i.uri)]
    change_id = f"pc_{await store.next_change_no(src.org, src.namespace)}"
    now = utc_now()
    change = Change(
        change_id=change_id,
        source_id=src.source_id,
        cause=cause,
        rule_id="",
        state="pending",
        deletes_at=now + PENDING_DELAY,
        documents=len(unheld),
        by_type=by_type_of(i.item_type for i in unheld),
        previous=dict(previous),
        next=dict(next_),
        confirmed_by=writer_actor(),
        created_at=now,
        changed_at=now,
    )
    version = await store.change_next_version(src.org, src.namespace, src.name, change_id)
    await store.insert_changes([store.change_row(src, change, version=version)])
    return change


async def _write_change_state(src: KnowledgeSource, change: Change, state: str) -> None:
    """The full change row with a new state: two statements."""
    rewritten = replace(change, state=state, changed_at=utc_now())
    version = await store.change_next_version(src.org, src.namespace, src.name, change.change_id)
    await store.insert_changes([store.change_row(src, rewritten, version=version)])


async def _record_change_candidates(
    src: KnowledgeSource, change: Change, items: Sequence[Item]
) -> None:
    """After the lease: a candidate record per confirmed address, then one re-read of the
    change; a cancel that won meanwhile cancels the candidates again. Partial candidates
    are harmless: the apply is driven by the controls."""
    uris = [i.uri for i in items]
    decided = document_removals.decided_for(src, MECHANISM_OF_CAUSE[change.cause])
    for start in range(0, len(uris), CANDIDATE_PAGE):
        await document_removals.record_candidates(
            src.org,
            src.namespace,
            uris[start : start + CANDIDATE_PAGE],
            cause=change.cause,
            source=src,
            change_id=change.change_id,
            deletes_at=change.deletes_at,
            decided=decided,
            rule_id=change.rule_id,
        )
    with sequential_reads():
        rows = await store.read_changes(src.org, src.namespace, [src.name], states=("pending",))
    if not any(str(r["change_id"]) == change.change_id for r in rows):
        await document_removals.cancel_candidates(src.org, src.namespace, change.change_id)


async def recount(src: KnowledgeSource, controls: Controls, held: HeldSet | None) -> dict[str, int]:
    """The governance row's counts under `controls`: one statement (and one more per
    further list of held addresses one parameter carries, twice for a chat source)."""
    found = await gov_store.counts(
        src.org,
        src.namespace,
        domain.source_tag(src.name),
        types=scope_types(src, controls),
        cutoff=controls.cutoff(utc_now()) or _EPOCH,
        held=sorted(held.docs) if held is not None else (),
        whole_source_held=held is not None and src.name in held.sources,
        threads=controls.rewrites_threads(src.kind),
        held_tags=held.source_tags() if held is not None else (),
    )
    # A held thread with messages past retention keeps them while held: pending, held.
    return {
        "retention_pending": found.past + found.straddling_held,
        "retention_pending_held": found.past_held + found.straddling_held,
        "retention_unknown_time": found.unknown_time,
    }


async def _after_controls_change(
    src: KnowledgeSource, controls: Controls, held: HeldSet | None
) -> None:
    """After the lease: the counts under the controls in force, then a short hold of the
    lease to write them. A failure leaves the old counts until the next pass."""
    try:
        counts = await recount(src, controls, held)
        async with source_ops.sources_lease(src.org, src.namespace):
            await gov_store.update_state(
                src.org,
                src.namespace,
                src.name,
                source_id=src.source_id,
                delta=StateDelta(counts=counts),
            )
    except Exception as e:  # noqa: BLE001 — the counts are a hint; the next pass writes them
        log.warning("knowledge.source.set_retention: %s: counts not written: %s", src.name, e)


async def _add_unsettled(
    src: KnowledgeSource, ids: Sequence[str], *, counts: Mapping[str, int] | None = None
) -> None:
    """Under the caller's lease: ids whose candidates governance cancels if this call's
    own cancel does not finish, with any `counts` the same write replaces. A concurrent
    pass keeps them (it drops only what it settled)."""
    if isinstance(ids, str):
        raise TypeError("_add_unsettled takes a sequence of change ids, not one id")
    await gov_store.update_state(
        src.org,
        src.namespace,
        src.name,
        source_id=src.source_id,
        delta=StateDelta(add_unsettled=tuple(ids), counts=counts),
    )


async def merge_sync_blocked(
    src: KnowledgeSource, *, checked: Sequence[str], found: Sequence[str]
) -> None:
    """The caller holds the sources lease: re-read the sync state inside it (never a copy
    read earlier, which would put back a turn's old cursor), merge the blocked reasons,
    and write only when they differ. One read, at most one write."""
    state = await source_ops._read_state(src)
    stored = domain.json_object(state.get("detail", "")).get("blocked")
    merged = merge_blocked(stored, checked=checked, found=found)
    if merged != (stored if isinstance(stored, list) else []):
        await source_ops._update_state(src, state, {"blocked": merged})


async def _clear_blocked(src: KnowledgeSource, reasons: Sequence[str]) -> None:
    await merge_sync_blocked(src, checked=reasons, found=())


async def _answer(
    src: KnowledgeSource,
    controls: Controls,
    *,
    changed: bool,
    state: SourceState | None = None,
    unreadable: bool = False,
    would_delete: WouldDelete | None = None,
    pending_change: Change | None = None,
    previous: RetentionValues | None = None,
    restored: str = "",
    store_check: StoreCheck | None = None,
) -> KnowledgeSourceSetRetentionOutput:
    pending = pending_change or (state.pending_retention() if state is not None else None)
    ns_days, ns_owner = await namespace_retention(src.org, src.namespace)
    return KnowledgeSourceSetRetentionOutput(
        name=src.name,
        retention_days=controls.retention_days,
        retention_scope=controls.retention_scope,
        follow_store=controls.follow_store,
        store_check=store_check,
        effective_retention=effective_retention(controls, ns_days, ns_owner),
        backfill_days=controls.backfill_days,
        changed=changed,
        would_delete=would_delete,
        pending_change=pending_view(pending, admin=True) if pending is not None else None,
        previous=previous,
        restored=restored,
        retention_unreadable=unreadable,
    )


# ======================================================================================
# Cancel, and the recovery of a change Loom cannot read
# ======================================================================================


async def _cancel_call(
    input: KnowledgeSourceSetRetentionInput, name: str
) -> KnowledgeSourceSetRetentionOutput:
    if (
        input.retention_days is not None
        or input.retention_scope
        or input.follow_store is not None
        or _window_sent(input)
        or input.start_store_check
        or input.dry_run
        or input.confirm
        or input.preview_sha256
    ):
        raise ValidationError("cancel_pending: send it alone")
    async with source_ops.sources_lease(input.org, input.namespace):  # keyed reads, two inserts
        with sequential_reads():
            src = await source_ops._source_or_404(input.org, input.namespace, name)
        require_retention_governable(src)
        state = await read_state(src)
        change, written = await _cancel(src, state, input.cancel_pending)
    if written:  # after the lease: paged and idempotent
        await document_removals.cancel_candidates(src.org, src.namespace, change.change_id)
    controls, unreadable = _in_force(src, state)  # a cancel writes no controls
    restored = (
        UNREADABLE_RESTORED if isinstance(change, UnreadableChange) else restored_sentence(change)
    )
    return await _answer(
        src, controls, unreadable=unreadable, changed=written, state=None, restored=restored
    )


def _in_force(src: KnowledgeSource, state: SourceState) -> tuple[Controls, bool]:
    """The controls a read under the lease found, without another statement; the
    defaults, marked unreadable, when the row does not decode."""
    if state.stored is not None:
        return state.stored.controls, False
    return defaults(src.kind, src.source_id), True


async def _cancel(
    src: KnowledgeSource, state: SourceState, change_id: str
) -> tuple[Change | UnreadableChange, bool]:
    if (
        bad := next((c for c in state.unreadable_changes if c.change_id == change_id), None)
    ) is not None:
        await _cancel_unreadable(src, state, bad)
        return bad, True
    change = state.change(change_id)
    if change is None:
        raise NotFoundError(
            f"no change {domain.shown(change_id)} of source {src.name!r}",
            reason="change_not_found",
        )
    if change.cause == "rule":
        raise ValidationError(
            f"{change_id} is an exclusion rule's change: cancel it with knowledge.source.set_rules"
        )
    if change.state == "cancelled":
        return change, True  # its candidates are cancelled again: a retry finishes the job
    if change.state == "applied":
        raise PreconditionFailedError(
            f"This change applied at {change.deletes_at:%H:%M} UTC; set retention again to "
            "change it.",
            reason="change_applied",
        )
    await _write_change_state(src, change, "cancelled")
    await _add_unsettled(src, (change.change_id,))
    return change, True


async def cancel_pending_retention(src: KnowledgeSource) -> None:
    """Under the sources lease, as `src` stops taking retention (an assigned source's
    switch to a mirror): cancel its pending retention change and put the id into
    `unsettled`, so the governance pass cancels the change's candidates as an orphan's.
    Left pending, the change would wait where no view shows it and no cancel reaches it,
    and apply at once on a switch back. Two statements, six with a change."""
    change = (await read_state(src)).pending_retention()
    if change is not None:
        await _write_change_state(src, change, "cancelled")
        await _add_unsettled(src, (change.change_id,))


async def _cancel_unreadable(
    src: KnowledgeSource, state: SourceState, bad: UnreadableChange
) -> None:
    """Write the row again as `cancelled` from its readable columns, so it decodes; its id
    into `unsettled`; the block cleared when nothing else blocks. Nothing is deleted."""
    raw, now = bad.row, utc_now()

    def at(key: str) -> datetime:
        value = raw.get(key)
        return utc_instant(value) if isinstance(value, datetime) else now

    cancelled = Change(
        change_id=bad.change_id,
        source_id=src.source_id,
        cause=bad.cause or "retention",  # a cause this build reads, so the row decodes
        rule_id=bad.rule_id,
        state="cancelled",
        deletes_at=at("deletes_at"),
        documents=0,
        by_type={},
        previous={},
        next={},
        confirmed_by=str(raw.get("confirmed_by") or ""),
        created_at=at("created_at"),
        changed_at=now,
    )
    version = await store.change_next_version(src.org, src.namespace, src.name, bad.change_id)
    await store.insert_changes([store.change_row(src, cancelled, version=version)])
    await _add_unsettled(src, (bad.change_id,))
    since = now - CHANGES_WINDOW
    others = [
        c
        for c in state.unreadable_changes
        if c.change_id != bad.change_id and _acting(c.row, since)
    ]
    if state.stored is not None and not others:  # the rows blocking judges read now
        await _clear_blocked(src, (RETENTION_UNREADABLE,))


def _acting(row: Mapping[str, Any], since: datetime) -> bool:
    """Whether a row is one the sync gate and governance step 1 read (`read_changes` with
    ACTING_STATES and `since`)."""
    state = str(row.get("state") or "")
    if state == "pending":
        return True
    changed = row.get("changed_at")
    return state == "applied" and (
        not isinstance(changed, datetime) or utc_instant(changed) >= since
    )


# ======================================================================================
# Audit subject: values and counts, never an address or a title
# ======================================================================================

# A pending change carries APPLIED_FIELDS; a first-run window is in force at once.
AUDITED_FIELDS = (*APPLIED_FIELDS, "backfill_days")


def set_retention_audit_subject(
    input: KnowledgeSourceSetRetentionInput, response: Any
) -> dict[str, Any]:
    change = response.get("pending_change") or {}
    would = response.get("would_delete") or {}
    in_force = {k: response[k] for k in AUDITED_FIELDS if k in response}
    asked = _asked(input, in_force)
    if input.cancel_pending:
        action = "cancel"
    elif input.start_store_check and response["changed"]:
        action = "store_check"
    elif input.dry_run:
        action = "preview"
    elif change and response["changed"] and _opens_change(asked, in_force):
        action = "pending"
    else:
        action = "set" if response["changed"] else "unchanged"
    after = (change.get("next") if action == "pending" else None) or asked
    if action == "pending" and _window_sent(input):  # in force at once, beside the change
        after = {**after, "backfill_days": response.get("backfill_days")}
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": response["name"],
        "action": action,
        "before": response.get("previous") or in_force,
        "after": after,
        "change_id": input.cancel_pending or (change.get("id", "") if action == "pending" else ""),
        "documents": change.get("documents", 0)
        if action == "pending"
        else would.get("documents", 0),
        "by_type": change.get("by_type", {}) if action == "pending" else would.get("by_type", {}),
        "restored": response.get("restored", ""),
        "check_id": (response.get("store_check") or {}).get("check_id", "")
        if action == "store_check"
        else "",
    }


def _opens_change(asked: Mapping[str, Any], in_force: Mapping[str, Any]) -> bool:
    """Whether a call that answered a pending change asked for it: a value a change
    carries differs from the one in force. A save of the window alone, or of the values in
    force, answers the change that waits and opens none."""
    return any(asked.get(k) != in_force.get(k) for k in APPLIED_FIELDS)


def _asked(input: KnowledgeSourceSetRetentionInput, in_force: Mapping[str, Any]) -> dict[str, Any]:
    """The asked values, unset fields taken as in force (preview, unchanged, set; for a
    cancel the values restored); `backfill_all` asks for no window."""
    asked = {
        k: v if (v := getattr(input, k, None)) is not None else in_force.get(k)
        for k in AUDITED_FIELDS
    }
    if input.backfill_all:
        asked["backfill_days"] = None
    return asked
