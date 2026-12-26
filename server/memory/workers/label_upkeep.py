"""The label upkeep worker: every 5 minutes, one pass that recounts the label removal
summary (docs/architecture/labels.md).

A summary entry says the rows of a target carry `<namespace>#<incarnation>:<rule>` in
`reach_removed`. Its `est_rows` is a planning estimate and `cleared` says a count found no
row; neither decides a read, whose predicate applies every entry that lapsed, cleared or
not. Each pass takes, per org, the entries due a count (`label_removals.candidates`):
those no count has estimated yet, those last counted a day ago or more, and those a count
cleared within `label_removals.RECHECK_SECONDS`. The rows of each target that carry each
of its entries are counted (`count_carriers`), and every counted entry is written back
whole: cleared at no row, live with its count otherwise. A pass's clears move the org's
removal watermark once, after its last target of the org, so a write that carries the
entry re-opens it rather than take it as live, and is counted again at the passes within
`RECHECK_SECONDS`: a row whose write took the entry as live before it read the clear may
land after the count that cleared it. Such a recheck that still finds no row writes
nothing, so a write's re-open stands. A cleared entry that rows carry again is re-opened.
Once a day per target, the entries its rows carry and the summary lacks are added with
their counts. Each re-opened or added entry is counted in `loom.labels.summary_repaired`.

A count that fails or runs past its time leaves the target's entries as they were and
the pass goes on with the next target, and an org whose due entries cannot be read is
left for the next pass while the pass goes on with the next org. A target an erasure
unfinished since its entries were read may reach is left as it was: the erasure deletes
its entries, and a write would bring them back. Such a target, and one whose count
failed, rests for an hour in this process: the due read leaves its entries out, so it
takes no other entry's place and no pass time. A pass starts no target once too little
of its time is left; what is left is due at the next pass, which starts at the org the
last one did not finish (the pass's resume cursor). An added entry moves the org's
removal watermark at its target, so every process reads the summary again; that move
also covers the clears written before it.

Each pass first counts the labelled outputs waiting for review in every org whose
namespaces ask for it, and the age of the oldest, for the
`loom.governance.labelled_awaiting_review` gauges (`backlog_pass`), in at most half of the
pass's time, so the recount always has the rest. An org that takes no work
(`org_registry.takes_work`: suspended, deleting or deleted) is left out, as nobody can
clear its items, and while the cell gate is shut nothing is counted. The gauges publish
a whole sweep of the orgs or nothing, as a part of the orgs would read as a smaller
backlog: a sweep the pass's share does not finish is left to the next pass, which goes on
after the last org it counted, and the pass is behind. A sweep left unfinished for over
an hour starts again, and the gauges are reported for an hour after the last whole sweep.
An org whose backlog read fails is read once more while the share has room; one still
not counted leaves its sweep unpublished.
"""

from __future__ import annotations

import bisect
import logging
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from server.auth import namespace_labels
from server.core import grant_cache, org_registry
from server.core.ch import set_query_tag
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.label_scope import SummaryEntry, removal_key
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover
from server.memory.app import labelled_list
from server.memory.store import declassify
from server.memory.store import label_removals as store
from server.observability import metrics_gauges
from server.observability.metrics import record_label_summary_repaired
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "label_upkeep"
# Who an entry the recount adds was written by: the worker, never a principal.
ACTOR: Final = "process:label-upkeep"
# A target's count is one statement, and its daily read of what its rows carry one more,
# each stopped at `COUNT_SECONDS`; a target is started only with room for both and for the
# reads and the write around them.
_TARGET_ROOM_SECONDS: Final = 2.0 * store.COUNT_SECONDS + 60.0
_DAY: Final = timedelta(days=1)
# An org's backlog is a few statements over its review targets; an org is started only
# with room for them.
# not a setting: room for one org's statements, which the pass's share bounds as a whole
_BACKLOG_ORG_ROOM_SECONDS: Final = 30.0
# The share of a pass's time left the backlog count takes at most: the recount has the rest.
_BACKLOG_SHARE: Final = 0.5
# A sweep this process left unfinished for longer starts again: its figures would be older
# than the gauges report any.
_SWEEP_FRESH_SECONDS: Final = metrics_gauges.LABELLED_BACKLOG_FRESH_S
# How long a target whose count failed, or that an unfinished erasure may reach, is left
# out of the due read: one more try an hour costs at most one target's room.
# not a setting: the retry pace of a count that fails
_REST_SECONDS: Final = 3600.0
# (org, target) of each target resting in this process.
_resting: TtlCache[tuple[str, str], bool] = TtlCache(
    _REST_SECONDS, name="memory.label_upkeep_resting", maxsize=4096
)


@dataclass(slots=True)
class _Sweep:
    """The count of every review org's backlog under way in this process: when it began
    (monotonic seconds), the last org counted, and the items and the oldest wait so far."""

    began: float = field(default_factory=time.monotonic)
    last: str = ""
    items: int = 0
    oldest: datetime | None = None

    def add(self, org: str, items: int, oldest: datetime | None) -> None:
        self.last = org
        self.items += items
        if oldest is not None:
            self.oldest = oldest if self.oldest is None else min(self.oldest, oldest)

    def restart(self) -> None:
        self.began, self.last, self.items, self.oldest = time.monotonic(), "", 0, None


_sweep = _Sweep()


async def run_pass() -> dict[str, Any]:
    """One pass; its outcome is what `_pass` counted, with the backlog of a sweep the pass
    finished. A pass that counted nothing is idle."""
    with record_pass(WORKER) as rec:
        awaiting, backlog_left = await backlog_pass()
        set_query_tag("label_upkeep.recount")
        done = rec.outcome = await _pass()
        if awaiting is not None:
            done["awaiting_review"] = awaiting
        if not done.get("entries") and not backlog_left:
            pass_context.mark_idle()
        elif done.get("left") or backlog_left:
            pass_context.mark_behind()
    return done


async def backlog_pass() -> tuple[int | None, bool]:
    """Count the labelled outputs waiting for review in every org that takes work and whose
    namespaces ask for it (`labelled_list.backlog`), and publish them with the age of the
    oldest (`loom.governance.labelled_awaiting_review`) once every org is counted. The count
    starts no org past `_BACKLOG_SHARE` of the pass's time left: the orgs not reached are
    left to the next pass, which goes on after the last org counted, and the gauges keep
    the last whole sweep's figures, reported for an hour after it, until then. An org whose
    backlog cannot be read (`_org_backlog`) is a failed leg of the pass, so an org that
    keeps failing shows in the worker's failures, and it ends the sweep, which publishes
    nothing, as it would read as a smaller backlog: the next pass starts a new sweep that
    reads the org again. A shut cell gate counts nothing, and one that shuts during the
    sweep holds it where it is. Returns the items it published (None when it published
    none), and whether orgs were left for the next pass."""
    set_query_tag("label_upkeep.backlog")
    try:
        refused = await org_registry.work_refused()
        if refused is None:
            return None, False
        orgs = sorted(await declassify.review_orgs(refused=refused))
    except Exception as e:  # noqa: BLE001 — the recount stands; the gauges wait for the next pass
        log.warning("labelled backlog: the orgs could not be read: %s", error_summary(e))
        return None, False
    sweep = _sweep
    if time.monotonic() - sweep.began > _SWEEP_FRESH_SECONDS:
        sweep.restart()
    # Once this little time is left, the rest of the pass is the recount's.
    stop_at = pass_context.time_left() * (1.0 - _BACKLOG_SHARE) + _BACKLOG_ORG_ROOM_SECONDS
    todo = orgs[bisect.bisect_right(orgs, sweep.last) :]
    for i, org in enumerate(todo):
        pass_context.check_stop()
        if pass_context.time_left() < stop_at:
            log.info(
                "labelled backlog: %d of %d orgs left to the next pass; the gauges keep their"
                " figures",
                len(todo) - i,
                len(orgs),
            )
            return None, True
        if not org_registry.takes_work(org, refused):
            if org_registry.gate_shut():
                return None, False  # the gate shut mid-sweep: the next pass goes on from here
            continue  # suspended, deleting or deleted: nobody can clear its items
        counted = await _org_backlog(org, stop_at)
        if counted is None:
            sweep.restart()
            log.info("labelled backlog: an org was not counted; the gauges keep their figures")
            return None, False
        sweep.add(org, *counted)
    items, oldest = sweep.items, sweep.oldest
    sweep.restart()
    age = 0.0 if oldest is None else max(0.0, (naive_utc_now() - oldest).total_seconds())
    metrics_gauges.set_labelled_backlog(items, age)
    return items, False


async def _org_backlog(org: str, stop_at: float) -> tuple[int, datetime | None] | None:
    """The org's backlog, read once more when the first read fails and the count's share of
    the pass has room, as a transient failure clears; None, noted as a failed leg of the
    pass, when neither read answers."""
    try:
        return await labelled_list.backlog(org)
    except Exception as e:  # noqa: BLE001 — read once more below, within the count's share
        failed: Exception = e
    if pass_context.time_left() >= stop_at:
        try:
            return await labelled_list.backlog(org)
        except Exception as e:  # noqa: BLE001 — one org's backlog never stops the others'
            failed = e
    log.warning("labelled backlog of %s not counted: %s", log_value(org), error_summary(failed))
    pass_context.note_failure(failed, "labelled backlog")
    return None


async def _pass() -> dict[str, Any]:
    """Recount each org's due entries. `left` counts the orgs not reached and the orgs
    with more entries due than one pass counts."""
    refused = await org_registry.work_refused()
    if refused is None:
        return {"idle": "cell_gate"}
    totals: Counter[str] = Counter()
    orgs = _from(await store.orgs(refused=refused), pass_context.resume_cursor())
    for i, org in enumerate(orgs):
        pass_context.check_stop()
        if pass_context.time_left() < _TARGET_ROOM_SECONDS:
            pass_context.set_cursor(org)
            totals["left"] += len(orgs) - i
            break
        # A pass cut inside this org starts the next one at the org after it, so an org
        # that outlasts the pass keeps no other from its count.
        pass_context.set_cursor(orgs[(i + 1) % len(orgs)])
        if not org_registry.takes_work(org, refused):
            continue
        totals.update(await recount_pass(org))
    if totals["entries"] or totals["stopped"]:
        log.info(
            "label summary recount: %d entries, %d cleared, %d repaired",
            totals["entries"],
            totals["cleared"],
            totals["repaired"],
        )
    return {"orgs": len(orgs), **dict.fromkeys(("entries", "cleared", "repaired"), 0), **totals}


def _from(orgs: list[str], cursor: str) -> list[str]:
    """`orgs`, sorted, from the first at or after `cursor`, those before it moved to the
    end."""
    i = bisect.bisect_left(orgs, cursor)
    return orgs[i:] + orgs[:i]


async def recount_pass(org: str) -> Counter[str]:
    """Count and write back the org's entries due a count, target by target, but those of
    a resting target: `entries` written, `cleared` newly cleared, `repaired` re-opened or
    added, `added` the added ones alone, `stopped` the targets whose count failed (1 when
    the org's due entries could not be read), `erasing` the targets an unfinished erasure
    may reach, `left` 1 when more entries are due than one pass counts. A target stopped
    or erasing rests."""
    set_query_tag("label_upkeep.recount")
    out: Counter[str] = Counter()
    began = int(time.time())
    try:
        resting = [target for _, target in _resting.keys_where(lambda key: key[0] == org)]
        due = await store.candidates(org, skip=resting)
    except Exception as e:  # noqa: BLE001 — one org's read must not stop the others' counts
        log.warning(
            "label summary recount of org %s stopped; entries left as they were: %s",
            log_value(org),
            error_summary(e),
        )
        out["stopped"] += 1
        return out
    out["left"] = int(len(due) >= store.RECOUNT_ENTRIES_PER_PASS)
    by_target: dict[str, list[SummaryEntry]] = defaultdict(list)
    for entry in due:
        by_target[entry.target].append(entry)
    await _recount_targets(org, by_target, began, out)
    return out


async def _recount_targets(
    org: str, by_target: dict[str, list[SummaryEntry]], began: int, out: Counter[str]
) -> None:
    """`recount_pass`'s count of each target's due entries, in name order, into `out`,
    then one move of the org's removal watermark for the clears no added entry's move
    covered (`_unannounced`), also when the pass stops in it. A move that fails is noted as
    a failed leg of the pass."""
    day_ago = naive_utc_now() - _DAY
    unannounced = 0
    try:
        for target, entries in sorted(by_target.items()):
            pass_context.check_stop()
            if pass_context.time_left() < _TARGET_ROOM_SECONDS:
                out["left"] = 1
                break
            try:
                # A target with an entry a day old is due its daily check for missing ones.
                held = None
                if any(r.counted_at is None or r.counted_at < day_ago for r in entries):
                    held = await namespace_labels.entries_of(org, [target])
                done = await _recount(org, target, entries, held=held, since=began)
            except Exception as e:  # noqa: BLE001 — one target's count must not stop the others'
                done = Counter(stopped=1)
                log.warning(
                    "label summary recount of %s stopped; entries left as they were: %s",
                    log_value(target),
                    error_summary(e),
                )
            if done["stopped"] or done["erasing"]:
                _resting.put((org, target), True)
            out.update(done)
            unannounced = _unannounced(unannounced, done)
    finally:
        try:
            await _announce_clears(org, unannounced)
        except Exception as e:  # noqa: BLE001 — one org's move must not stop the others' counts
            log.warning(
                "label summary clears of org %s not announced: %s",
                log_value(org),
                error_summary(e),
            )
            pass_context.note_failure(e, "label summary clears")


async def rebuild_target(org: str, target: str) -> Counter[str]:
    """Recount every entry the summary holds for `target` and every one its rows carry.
    A read at its bound, the summary's (`namespace_labels.entries_of`) or the rows'
    (`label_removals.CARRIED_MAX`), refuses rather than recount a part. Raises when a read
    or a count fails, with nothing written."""
    set_query_tag("label_upkeep.rebuild")
    began = int(time.time())
    held = await namespace_labels.entries_of(org, [target])
    done = await _recount(org, target, held, held=held, since=began)
    await _announce_clears(org, _unannounced(0, done))
    return done


def _unannounced(before: int, done: Counter[str]) -> int:
    """The clears no watermark move covers after a target's count `done`: `before` and its
    own, or none when it added an entry, whose move followed its write."""
    return 0 if done["added"] else before + done["cleared"]


async def _announce_clears(org: str, cleared: int) -> None:
    """Move the org's removal watermark for `cleared` clears no move covers yet. A process
    that still holds a cleared entry live writes no summary entry for a row that carries
    it; once it reads the clear, such a write re-opens the entry. A clear decides no read,
    so one move covers every clear before it."""
    if cleared:
        await grant_cache.changed(org, kind=namespace_labels.REMOVALS)


async def _recount(
    org: str,
    target: str,
    entries: Sequence[SummaryEntry],
    *,
    held: Sequence[SummaryEntry] | None = None,
    since: int,
) -> Counter[str]:
    """Count `entries` of `target` and, given `held` (every entry the summary holds for
    it), the entries its rows carry that the summary lacks; then write each counted entry
    back, unless an erasure unfinished at `since` (seconds), when they were read, may
    reach the target. A cleared entry a count again finds no row carrying is written only
    at its daily count: a recheck of a fresh clear leaves it as it is, so a write that
    re-opened it meanwhile stands. An added entry, counted in `added`, moves the org's
    removal watermark after the write, which covers its clears; the caller announces the
    others (`_announce_clears`)."""
    missing: list[SummaryEntry] = []
    if held is not None:
        known = {e.entry for e in held} | {e.entry for e in entries}
        missing = list(_parsed(target, await store.distinct_carried(org, target) - known))
    counts = await store.count_carriers(org, target, [e.entry for e in [*entries, *missing]])
    if await _erasing(org, target, since):
        log.info(
            "label summary recount of %s skipped: an unfinished erasure may reach it",
            log_value(target),
        )
        return Counter(erasing=1)
    now = naive_utc_now()
    day_ago = now - _DAY
    out: Counter[str] = Counter()
    written: list[SummaryEntry] = []
    for e in entries:
        n = counts.get(e.entry, 0)
        if n == 0 and e.cleared and e.counted_at is not None and e.counted_at >= day_ago:
            continue
        written.append(store.counted(e, n, now=now))
        out["cleared"] += int(n == 0 and not e.cleared)
        out["repaired"] += int(n > 0 and e.cleared)
    added = [store.counted(e, counts[e.entry], now=now) for e in missing if counts.get(e.entry)]
    written += added
    out["added"] = len(added)
    out["repaired"] += len(added)
    await store.write_entries(org, written)
    out["entries"] += len(written)
    if added:
        # No process holds an added entry yet: until each reads the summary again, it
        # serves the rows that carry it to readers the entry hides them from.
        await grant_cache.changed(org, kind=namespace_labels.REMOVALS)
    record_label_summary_repaired(out["repaired"])
    return out


async def _erasing(org: str, target: str, since: int) -> bool:
    """Whether an erasure unfinished at `since` (seconds) may reach `target`'s summary
    entries: one of its namespace, or of a scope that may name it. A user erasure deletes
    no entry, and one the recovery worker gave up on runs no step until it is resumed."""
    rows = await ledger_reads.unfinished_reaching(
        org, target, "", since, ledger_reads.LEDGER_CLOCK_MARGIN_S, skip_abandoned=True
    )
    return any(may_cover(str(r["scope_type"]), str(r["scope_value"]), target) for r in rows)


def _parsed(target: str, entries: Iterable[str]) -> Iterable[SummaryEntry]:
    """Each of `entries` (`<namespace>#<incarnation>:<rule>`) as a new entry of `target`;
    text of another shape is no removal and is left out."""
    now = naive_utc_now()
    for text in sorted(entries):
        if (key := removal_key(text)) is not None:
            namespace, incarnation, rule = key
            yield SummaryEntry(target, namespace, incarnation, rule, counted_at=now, actor=ACTOR)
