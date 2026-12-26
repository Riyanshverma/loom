"""The entity suggestion pass (docs/architecture/entity-identity.md#the-suggestion-pass):
one walk over the namespaces that hold an entity kind, each from its watermark, a
namespace left a full window passed again while the pass has time.

For a namespace, the pass reads the entity addresses its live `mentions` links wrote
since its watermark and the records written since, and plans pairs
(`server.memory.domain.entity_suggest`): a name-only mention with the records its value
names best, and a changed record with its name twins and the holders of a key it shares
without being one identity. A pair already decided, dropped or under a decision is left
and takes no place in its mention's open set: a mention's candidates are ranked past such
pairs. An open pair with the same evidence is left as it is, and one with new evidence
gets a new version that keeps when it opened. The open suggestions of a namespace are
capped, the oldest dropped past it, and a suggestion dropped more than DROPPED_KEEP_DAYS
ago is deleted, so its pair may open again. The watermark, the position of the last
mention and record read, is written last: a pass cut before it plans the same window
again, and writes the same rows. A window reads no row newer than SETTLE_SECONDS, which
may still land behind one it read, and plans its records and mentions a pool read at a
time, off the event loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched
from typing import Any, Final

from server.core import governance_journal, org_registry
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import BackendUnavailableError
from server.core.repo_base import _CHClient
from server.identity.app import namespace_ontology
from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import passing
from server.memory.app.provenance import writer_actor
from server.memory.domain.entity_kinds import EntityRecord, EntitySpec, parse_address
from server.memory.domain.entity_score import FormCache
from server.memory.domain.entity_suggest import (
    ACTOR,
    DROPPED_KEEP_DAYS,
    PAIRS_PER_END_PAGE,
    PAIRS_PER_PASS_MAX,
    POOL_MAX,
    SETTLE_SECONDS,
    PairEvidence,
    PairRow,
    keep_open,
    merged,
    name_query_keys,
    over_cap,
    plan_mention,
    plan_record,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import entity_pairs
from server.memory.store import entity_records as records
from server.observability import metrics
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

_SOURCE_CLASS: Final = "derived"
_ATTEMPTS: Final = 3  # not a setting: tries of one namespace on a transient store error
_BACKOFF_SECONDS: Final = 1.0  # not a setting: the pause before each further try grows by it


@dataclass
class NamespaceOutcome:
    """What one namespace's pass did."""

    mentions: int = 0
    records: int = 0
    opened: int = 0
    refreshed: int = 0
    outranked: int = 0
    dropped_over_cap: int = 0
    aged_out: int = 0
    # whether a window was full, or more open suggestions are past the cap than a pass
    # drops, so the namespace has more to do
    full: bool = False

    def then(self, done: NamespaceOutcome) -> NamespaceOutcome:
        """This outcome and the namespace's next window `done`: the counts summed, and
        `full` as the next window left it."""
        return NamespaceOutcome(
            mentions=self.mentions + done.mentions,
            records=self.records + done.records,
            opened=self.opened + done.opened,
            refreshed=self.refreshed + done.refreshed,
            outranked=self.outranked + done.outranked,
            dropped_over_cap=self.dropped_over_cap + done.dropped_over_cap,
            aged_out=self.aged_out + done.aged_out,
            full=done.full,
        )


@dataclass
class Progress:
    """What one walk did."""

    namespaces: int = 0
    mentions: int = 0
    records: int = 0
    opened: int = 0
    refreshed: int = 0
    outranked: int = 0
    dropped_over_cap: int = 0
    aged_out: int = 0
    waiting: str = ""
    behind: bool = False

    def add(self, done: NamespaceOutcome) -> None:
        self.namespaces += 1
        self.mentions += done.mentions
        self.records += done.records
        self.opened += done.opened
        self.refreshed += done.refreshed
        self.outranked += done.outranked
        self.dropped_over_cap += done.dropped_over_cap
        self.aged_out += done.aged_out
        self.behind = self.behind or done.full


async def run(ch: _CHClient, *, deadline: float) -> Progress:
    """The walk from past the namespace the last pass reached until the last namespace or
    `deadline`, leaving out the orgs the registry refuses. The cursor is saved past each
    namespace, a failed one too, and once the walk is done it names none, so the next
    pass starts at the first."""
    progress = Progress()
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate: nothing may be taken
        progress.waiting = "org_registry"
        return progress
    # The walk wraps around, so the newest cursor is where it stands; a namespace a
    # stale one passes over keeps its watermark and is read on the next lap.
    org, ns = pass_context.resume_pair() or ("", "")
    while True:
        if time.monotonic() >= deadline:
            # The next pass, an interval later, goes on with the rest of the walk, past
            # a failed namespace too: the cursor is past it.
            pass_context.mark_behind(despite_failures=True)
            progress.behind = True
            return progress
        pass_context.check_stop()
        found = await namespace_ontology.next_entity_namespace(org, ns, refused, ch=ch)
        if found is None:
            break
        org, ns = found
        if org_registry.takes_work(org, refused):
            done = await _drained(ch, org, ns, deadline)
            if done is not None:
                progress.add(done)
        pass_context.set_cursor(json.dumps([org, ns]))
    # "[]" names no namespace: an empty cursor would keep the last pass's.
    pass_context.set_cursor("[]")
    # A namespace that failed waits for the next walk, as one an earlier pass failed does.
    pass_context.skip_partial_retry()
    if progress.behind:
        pass_context.mark_behind(despite_failures=True)
    else:
        pass_context.mark_idle()
    return progress


async def _drained(
    ch: _CHClient, org: str, namespace: str, deadline: float
) -> NamespaceOutcome | None:
    """`_attempted`, again while it leaves the namespace a full window and the pass has
    time, so a large write is planned in one walk rather than a window per walk over every
    namespace: the windows' outcomes summed, `full` the last one's; None when the first
    failed."""
    done = await _attempted(ch, org, namespace, deadline)
    while done is not None and done.full and time.monotonic() < deadline:
        pass_context.check_stop()
        if (more := await _attempted(ch, org, namespace, deadline)) is None:
            break
        done = done.then(more)
    return done


async def _attempted(
    ch: _CHClient, org: str, namespace: str, deadline: float
) -> NamespaceOutcome | None:
    """`namespace_pass`, tried again on a transient store error while the pass has time;
    None once it gave up, or on any other error, the failure noted."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return await namespace_pass(ch, org, namespace)
        except BackendUnavailableError as e:
            if attempt == _ATTEMPTS or time.monotonic() + _BACKOFF_SECONDS * attempt >= deadline:
                _skipped(org, namespace, e)
                return None
            await asyncio.sleep(_BACKOFF_SECONDS * attempt)
        # PassStopped and a cancel are BaseExceptions: they still end the pass.
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the walk
            _skipped(org, namespace, e)
            return None
    return None


def _skipped(org: str, namespace: str, e: Exception) -> None:
    log.warning("entity_resolution: %s/%s skipped", org, namespace, exc_info=e)
    pass_context.note_failure(e, "entity_resolution.namespace")


@dataclass
class _Plan:
    """One kind's pairs planned in a namespace."""

    kind: str
    planned: list[PairEvidence] = field(default_factory=list)
    # the window's changed records of the kind: address -> person keys
    window: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # the planned mentions whose pool read came back full (`keep_open`)
    full_pools: set[str] = field(default_factory=set)


async def namespace_pass(ch: _CHClient, org: str, namespace: str) -> NamespaceOutcome:
    """One namespace's window: plan, filter, write, cap and age out, then the
    watermark (docs/architecture/entity-identity.md#the-suggestion-pass)."""
    out = NamespaceOutcome()
    kinds = await namespace_ontology.load_entity_kinds(org, namespace)
    if not kinds:
        return out
    with pipeline_actor(ACTOR):
        actor = writer_actor()
        upto = time.time_ns() - SETTLE_SECONDS * 1_000_000_000
        # The window before may have moved the watermark a moment ago on another replica:
        # a plain read could hand back the old one and plan that window again.
        with sequential_reads():
            w = await entity_pairs.read_watermark(org, namespace, ch=ch)
            forms = await entity_link_reads.mention_forms_since(
                org, namespace, w.links, upto=upto, limit=PAIRS_PER_PASS_MAX, ch=ch
            )
            changed = await records.changed_since(
                org, namespace, w.records, upto=upto, limit=PAIRS_PER_PASS_MAX, ch=ch
            )
        out.full = len(forms) >= PAIRS_PER_PASS_MAX or len(changed) >= PAIRS_PER_PASS_MAX
        plans = await _mention_plans(ch, org, namespace, kinds, [f.address for f in forms])
        out.mentions = len(forms)
        live = [r for r in changed if r.kind in kinds and r.state == "live"]
        out.records = len(live)
        for kind, plan in (await _record_plans(ch, org, namespace, kinds, live)).items():
            kind_plan = plans.setdefault(kind, _Plan(kind))
            kind_plan.planned += plan.planned
            kind_plan.window |= plan.window
        rows = await _rows(ch, org, namespace, list(plans.values()), actor, out)
        await entity_pairs.insert(rows, ch=ch)
        out.dropped_over_cap, over = await _cap(ch, org, namespace, actor)
        out.full = out.full or over
        out.aged_out = await _age_out(ch, org, namespace)
        # Each window is read in position order: its last row is where the next starts.
        moved = entity_pairs.Watermark(
            (forms[-1].version, forms[-1].address) if forms else w.links,
            (changed[-1].version, changed[-1].kind, changed[-1].key) if changed else w.records,
        )
        if moved != w:
            await entity_pairs.write_watermark(org, namespace, moved, ch=ch)
    metrics.record_entity_suggestions("open", out.opened)
    metrics.record_entity_suggestions("dropped", out.outranked + out.dropped_over_cap)
    return out


def _plan_mentions(
    mentions: Sequence[str],
    kind: str,
    spec: EntitySpec,
    pools: Sequence[Sequence[EntityRecord]],
    shut: Collection[tuple[str, str]],
    limit: int,
) -> list[PairEvidence]:
    """The pairs of a batch of canonical `mentions`, each with its own pool, past the
    `shut` pairs, indexed once by end; the compared names of the batch's records are
    worked out once and let go with the batch."""
    closed: dict[str, set[str]] = defaultdict(set)
    for left, right in shut:
        closed[left].add(right)
        closed[right].add(left)
    forms = FormCache()
    return [
        e
        for m, pool in zip(mentions, pools, strict=True)
        for e in plan_mention(
            m, kind, spec, pool, limit=limit, closed=closed.get(m, ()), forms=forms
        )
    ]


async def _mention_plans(
    ch: _CHClient,
    org: str,
    namespace: str,
    kinds: Mapping[str, EntitySpec],
    addresses: Sequence[str],
) -> dict[str, _Plan]:
    """kind -> the pairs of the name-only mentions among `addresses`: those of a kind of
    the namespace that no alias row and no record key there answers. One alias read,
    then per kind one key read, and per NAME_QUERIES_MAX mentions one pool read and one
    read of the pairs naming those with a candidate that are held shut, which the scoring
    passes over so they take none of a mention's places; each batch scored off the event
    loop and let go."""
    refs = {}
    for a in addresses:
        ref = parse_address(a)
        if ref is not None and ref.kind in kinds:
            refs[a] = ref
    if not refs:
        return {}
    aliased = {
        r.alias_address
        for r in await entity_link_reads.entity_alias_rows(
            org, sorted({key(org, a) for a in refs}), [namespace], ch=ch
        )
    }
    by_kind: dict[str, list[str]] = defaultdict(list)
    for a, ref in refs.items():
        if a not in aliased:
            by_kind[ref.kind].append(a)
    limit = settings.knowledge_entity_name_candidates_max
    days = settings.knowledge_entity_catalog_history_days
    out: dict[str, _Plan] = {}
    for kind, mentions in sorted(by_kind.items()):
        keyed = {
            r.key
            for r in await records.by_keys(
                org, [namespace], kind, [refs[a].key for a in mentions], history_days=days, ch=ch
            )
        }
        names = [a for a in mentions if refs[a].key not in keyed]
        if not names:
            continue
        plan = _Plan(kind)
        for batch in batched(names, records.NAME_QUERIES_MAX):
            pools = await records.by_name_keys(
                org,
                namespace,
                kind,
                [name_query_keys([refs[a].key]) for a in batch],
                history_days=days,
                pool=POOL_MAX,
                ch=ch,
            )
            ends = [canonical(a) for a in batch]
            scored = [(m, pool) for m, pool in zip(ends, pools, strict=True) if pool]
            # a mention with no candidate has no place a shut pair could take
            shut = await entity_pairs.shut_naming(
                org, namespace, kind, [m for m, _ in scored], per_end=PAIRS_PER_END_PAGE, ch=ch
            )
            plan.full_pools |= {m for m, pool in scored if len(pool) >= POOL_MAX}
            plan.planned += await asyncio.to_thread(
                _plan_mentions, ends, kind, kinds[kind], pools, shut, limit
            )
            pass_context.check_stop()  # the scoring ran on past a lost lease
        out[kind] = plan
    return out


def _plan_records(
    recs: Sequence[EntityRecord],
    kind: str,
    spec: EntitySpec,
    pools: Sequence[Sequence[EntityRecord]],
    holders: Mapping[str, Sequence[EntityRecord]],
    limit: int,
) -> list[PairEvidence]:
    """The pairs of a batch of `recs`, each with its own pool and the holders of its own
    keys; the compared names of the batch's records are worked out once and let go with
    the batch."""
    forms = FormCache()
    planned: list[PairEvidence] = []
    for r, pool in zip(recs, pools, strict=True):
        mine = {m: holders.get(m, ()) for m in r.match_keys}
        planned += plan_record(r, kind, spec, pool, mine, limit=limit, forms=forms)
    return planned


async def _record_plans(
    ch: _CHClient,
    org: str,
    namespace: str,
    kinds: Mapping[str, EntitySpec],
    changed: Sequence[EntityRecord],
) -> dict[str, _Plan]:
    """kind -> the pairs of the `changed` records: per kind and per NAME_QUERIES_MAX
    records, one pool read and one read of the holders of their match keys, scored off
    the event loop and let go, never two reads a record."""
    by_kind: dict[str, list[EntityRecord]] = defaultdict(list)
    for r in changed:
        by_kind[r.kind].append(r)
    limit = settings.knowledge_entity_name_candidates_max
    days = settings.knowledge_entity_catalog_history_days
    out: dict[str, _Plan] = {}
    for kind, recs in sorted(by_kind.items()):
        plan = _Plan(kind, window={r.address: r.person_keys for r in recs})
        for batch in batched(recs, records.NAME_QUERIES_MAX):
            pools = await records.by_name_keys(
                org,
                namespace,
                kind,
                [name_query_keys(r.names) for r in batch],
                history_days=days,
                pool=POOL_MAX,
                ch=ch,
            )
            holders = await records.holders_by_match_key(
                org,
                namespace,
                kind,
                sorted({m for r in batch for m in r.match_keys}),
                history_days=days,
                pool=POOL_MAX,
                ch=ch,
            )
            plan.planned += await asyncio.to_thread(
                _plan_records, batch, kind, kinds[kind], pools, holders, limit
            )
            pass_context.check_stop()  # the scoring ran on past a lost lease
        out[kind] = plan
    return out


def _same_evidence(row: PairRow, e: PairEvidence, co_mentions: int) -> bool:
    return (
        row.pair_kind == e.pair_kind
        and round(row.name_score, 4) == round(e.name_score, 4)
        and tuple(row.shared_keys) == e.shared_keys
        and tuple(row.person_keys) == e.person_keys
        and row.co_mentions == co_mentions
    )


async def _rows(
    ch: _CHClient,
    org: str,
    namespace: str,
    plans: Sequence[_Plan],
    actor: str,
    out: NamespaceOutcome,
) -> list[dict[str, Any]]:
    """The rows to insert for `plans`, counting in `out` the suggestions they open,
    refresh and outrank. A pair planned twice is written once. A pair no decision or kept
    drop holds is ranked in its mention's open set (`keep_open`), and one in it is written
    with its co-mentions unless an open row has the same evidence; the open rows it
    outranks are dropped. The open rows of the window's records whose person keys moved
    are restated."""
    now, now_ns = naive_utc_now_ms(), time.time_ns()
    limit = settings.knowledge_entity_name_candidates_max
    rows: list[dict[str, Any]] = []
    for plan in plans:
        planned = merged(plan.planned)
        stored = await entity_pairs.rows_of_pairs(
            org, namespace, plan.kind, [e.ends for e in planned], ch=ch
        )
        suggestions = {r.ends: r for r in stored if not r.decision_id}
        # A decision, or a decided or kept dropped suggestion, holds the pair shut: it
        # takes no place in its mention's open set, so it outranks no open row. Planning
        # passed over the mention pairs shut then; this also leaves out record pairs and a
        # pair shut since.
        shut = {r.ends for r in stored if r.decision_id or r.state != "open"}
        free = [e for e in planned if e.ends not in shut]
        existing = await entity_pairs.open_naming(
            org,
            namespace,
            plan.kind,
            sorted({e.mention for e in free if e.mention}),
            per_end=PAIRS_PER_END_PAGE,
            ch=ch,
        )
        wanted, outranked = keep_open(existing, free, limit=limit, full_pools=plan.full_pools)
        counts = await _co_mentions(ch, org, namespace, wanted)
        for e, n in zip(wanted, counts, strict=True):
            row = suggestions.get(e.ends)
            if row is not None and _same_evidence(row, e, n):
                continue
            rows.append(
                entity_pairs.pair_row(
                    org,
                    namespace,
                    e,
                    co_mentions=n,
                    opened_at=row.opened_at if row is not None else now,
                    version=passing(now_ns, row.version) if row is not None else now_ns,
                    actor=actor,
                    source_class=_SOURCE_CLASS,
                )
            )
            if row is None:
                out.opened += 1
            else:
                out.refreshed += 1
        rows += [_restated(org, r, "dropped", "outranked", now_ns, actor) for r in outranked]
        out.outranked += len(outranked)
        # a row written above already says what it should, an outranked one included
        written = {e.ends for e in wanted} | {r.ends for r in outranked}
        rows += await _person_keys_moved(ch, org, namespace, plan, written, now_ns, actor)
    return rows


def _restated(
    org: str, row: PairRow, state: str, reason: str, now_ns: int, actor: str
) -> dict[str, Any]:
    return entity_pairs.restated_row(
        org,
        row,
        state=state,
        reason=reason,
        version=passing(now_ns, row.version),
        actor=actor,
        source_class=_SOURCE_CLASS,
    )


async def _person_keys_moved(
    ch: _CHClient,
    org: str,
    namespace: str,
    plan: _Plan,
    written: Collection[tuple[str, str]],
    now_ns: int,
    actor: str,
) -> list[dict[str, Any]]:
    """The open suggestion rows naming the window's records, not written again, whose
    person keys their records no longer hold alike, restated with them: every row by ends,
    page by page, and one key read of the other records they name."""
    if not plan.window:
        return []
    naming = await entity_pairs.open_naming(
        org, namespace, plan.kind, list(plan.window), per_end=PAIRS_PER_END_PAGE, ch=ch
    )
    stale = [r for r in naming if r.ends not in written]
    known = dict(plan.window)
    others = {e for r in stale if r.pair_kind == "record_record" for e in r.ends} - known.keys()
    other_records = await records.by_keys(
        org,
        [namespace],
        plan.kind,
        [ref.key for a in sorted(others) if (ref := parse_address(a)) is not None],
        history_days=settings.knowledge_entity_catalog_history_days,
        ch=ch,
    )
    known |= {r.address: r.person_keys for r in other_records}
    out = []
    for r in stale:
        ends = [known[end] for end in r.ends if end in known]
        if len(ends) < (1 if r.pair_kind == "mention_record" else 2):
            continue
        keys = tuple(sorted({k for e in ends for k in e}))
        if keys != tuple(r.person_keys):
            out.append(_restated(org, replace(r, person_keys=keys), "open", "", now_ns, actor))
    return out


def _end_keys(org: str, end: str, mention: str, owned: Mapping[str, Sequence[str]]) -> list[int]:
    """The address keys an end is named by: a mention's own; a record's and those of the
    live aliases it owns."""
    names = [end] if end == mention else [end, *owned.get(end, ())]
    return [key(org, a) for a in names]


async def _co_mentions(
    ch: _CHClient, org: str, namespace: str, pairs: Sequence[PairEvidence]
) -> list[int]:
    """Per pair, the namespace's items that mention both ends: one alias read and one
    count per CO_MENTION_PAIRS_MAX pairs."""
    out: list[int] = []
    step = entity_link_reads.CO_MENTION_PAIRS_MAX
    for start in range(0, len(pairs), step):
        part = pairs[start : start + step]
        owners = sorted({end for e in part for end in e.ends if end != e.mention})
        owned = await entity_link_reads.owned_alias_addresses(org, namespace, owners, ch=ch)
        out += await entity_link_reads.co_mentions_many(
            org,
            namespace,
            [
                (
                    _end_keys(org, e.left, e.mention, owned),
                    _end_keys(org, e.right, e.mention, owned),
                )
                for e in part
            ],
            ch=ch,
        )
    return out


async def _cap(ch: _CHClient, org: str, namespace: str, actor: str) -> tuple[int, bool]:
    """Drop the oldest open suggestions past `knowledge_entity_suggestions_max`, at most
    PAIRS_PER_PASS_MAX a pass, so a lowered cap drains over passes: the count dropped,
    and whether more are past it."""
    excess = over_cap(
        await entity_pairs.open_total(org, namespace, ch=ch),
        settings.knowledge_entity_suggestions_max,
    )
    if not excess:
        return 0, False
    now_ns = time.time_ns()
    oldest = await entity_pairs.oldest_open(org, namespace, min(excess, PAIRS_PER_PASS_MAX), ch=ch)
    await entity_pairs.insert(
        [_restated(org, r, "dropped", "over_cap", now_ns, actor) for r in oldest], ch=ch
    )
    return len(oldest), excess > PAIRS_PER_PASS_MAX


async def _age_out(ch: _CHClient, org: str, namespace: str) -> int:
    """Delete the suggestions dropped more than DROPPED_KEEP_DAYS ago, every version."""
    cuts = await entity_pairs.expired_dropped(
        org, namespace, keep_days=DROPPED_KEEP_DAYS, limit=PAIRS_PER_PASS_MAX, ch=ch
    )
    if cuts:
        with governance_journal.not_journalled("entity.suggestion_expiry"):
            await entity_pairs.delete_suggestions(org, namespace, cuts, ch=ch)
    return len(cuts)
