"""The build's discovery of the document namespaces past the graph minimum, at most once
an hour for each org.

A document namespace with no `method` override follows the documents class default. While
that default is `hnsw`, no graph is built for a namespace below
`knowledge_vector_index_min_chunks` live chunks of the serving model: a scan of so few is
as fast. Discovery reads each org's namespaces past the minimum, every chunk row of the
model counted first (`repo.namespace_sizes`), then the live visible ones of those
(`repo.namespaces_past`), and queues the graph of each that

- follows the class default, `hnsw`, with no graph asked for (`state.SlotValues.graphs`)
  and no build row of its own but `off` or a `queued` row that asks for nothing;
- has its back-fill settled: every active source of the namespace has completed its first
  full listing (`first_full_at` in its sync state). A namespace with no active source is
  settled;
- has a graph that fits the memory budget and the org's share of it, weighed as a set of
  the method is (`budget.Weight`): its graph at the loaded bytes of its live chunks
  beside every graph a search may load, the org's graphs of every index that load
  nothing yet and that its builds can still load (`_unloaded`: one queued in an earlier
  hour, building or held, never a failed one), each priced as a set of it is, and those
  queued before it in the turn, the largest namespace first.

For each it writes a reset, `auto`, then a `queued` build row that names `hnsw` and the
scan that serves meanwhile, as a set of the method does (`methods.switch`): the two ask
for the graph (`vi.asks_graph`), and the index build builds it as it builds any other,
admitting it again against the budget before it builds its graphs. The build begins for
the reset's reason and counts it (`loom.vector_index.builds`), and its audit row of the
first ready graph names it (`vector_index.method_serving`).

Last it writes the org's row, `discovery/documents` (`methods.DISCOVERY_SLOT`), whose
age paces the next discovery and whose detail lists the namespaces past the minimum it
did not queue: those whose back-fill has not settled (`vi.WAITING`), which a read of the
cached state gives phase `queued` and reason `backfill_pending`, and those whose graph
does not fit (`vi.OVER_BUDGET`), reason `over_budget`: no graph is queued that the org's
own graphs would leave waiting held for room. Another org's graphs count only once they
load, so one of its builds can still take the room first, and the build's admission
decides, as it does for any build. Every other namespace of the class default with no
graph asked for reads `below_minimum`. A source state that cannot be read queues no
graph and writes no row: the org's earlier row keeps its lists, and the org takes its
turn again as one whose turn failed does.

Discovery waits until every live server runs `vi.DEFAULT_GRAPH_MIGRATION`, below
which a server reads a graph that follows the class default as none and turns it off,
and for the org's upgrade marker (`vector_index_upgrade`), which first keeps each
namespace from before the staging build on the scan it served. Nothing is discovered while
the class default is not `hnsw` or every index is turned off. The due orgs take their
turns oldest row first, an org with no row before any other; an org whose turn failed in
this process waits `RETRY_SECONDS`, then takes its turn after every other due org, so one
whose reads keep failing never holds the others back. Once no org is due, this process
reads them again when the next org's row is an hour old.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.auth import machines
from server.core import org_registry
from server.core.ch import get_client, own_write_reads, query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import budget, build, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES
from server.knowledge.domain.sources import FIRST_FULL_KEY, json_object
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import sources
from server.knowledge.store import vector_index as repo
from server.memory.app import class_index_build
from server.memory.app import vector_index_build as memory_vector_index_build
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_INDEX
from server.settings import settings

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.discovery"
# The value of the org's row.
DISCOVERED: Final = "done"
# How often an org's namespaces are discovered.
# not a setting: a namespace past the graph minimum waits at most this long for its build
INTERVAL_SECONDS: Final = float(vi.AUDIT_SECONDS)
# How long a pass begins org turns; the rest wait for the next. The last one begun may
# run its chunk count's time limit past it, within the work the index worker's pass
# allows before its build. Only that count has a limit of its own: the turn's other
# statements run under the store's timeouts, so a large org's turn can run longer.
# not a setting: derived from that share of the pass
BUDGET_SECONDS: Final = build.BEFORE_BUILD_SECONDS - repo.NAMESPACE_SIZES_SECONDS
# The most namespaces the org's row lists under each of its keys.
# not a setting: every read of the org's cached state carries the row; a namespace past it
# reads below the minimum until it is queued
LISTED_MAX: Final = 1000
# How long an org whose turn failed waits before this process tries it again.
# not a setting: a failed turn may have spent the chunk count's whole time limit
RETRY_SECONDS: Final = 300.0

# When this process reads the orgs again (`time.monotonic()`).
_idle_until = -math.inf
# When this process tries each org whose turn failed again (`time.monotonic()`).
_retry_at: dict[str, float] = {}


def reset() -> None:
    """Tests only."""
    global _idle_until
    _idle_until = -math.inf
    _retry_at.clear()


class Due(NamedTuple):
    """The orgs whose discovery is due and that take work, oldest row first, and with
    none due the seconds until the next org's row is an hour old."""

    orgs: list[str]
    wait_s: float


class Discovered(NamedTuple):
    """An org's turn: the graphs it queued, and whether its sources' states were unread,
    which queues none and writes no row, so the org is still due."""

    queued: int
    unread: bool


async def run_once(
    *,
    model: Callable[[], str],
    check_stop: Callable[[], None],
    note_failure: Callable[[BaseException, str], None],
) -> dict[str, int]:
    """One pass over the orgs whose discovery is due (`due`), those whose turn failed in
    this process last and only once `RETRY_SECONDS` have passed; `model` names the
    serving embedder's model, whose chunks the minimum counts, read only for an org's
    turn. Its outcomes: the orgs discovered (`discovery.orgs`), the graphs queued
    (`discovery.queued`), and the orgs whose turn failed or whose source states could
    not be read, which wait `RETRY_SECONDS` alike, or the reads that could not be made
    (`discovery.errors`)."""
    global _idle_until
    if time.monotonic() < _idle_until or budget.switched_off():
        return {}
    outcome: Counter[str] = Counter()
    with query_tag(QUERY_TAG):
        try:
            found = await due()
        except Exception as e:  # noqa: BLE001 — an unread discovery must not cost the builds their pass
            note_failure(e, "vector index discovery")
            log.warning("vector index discovery: not read: %s", error_summary(e))
            return {"discovery.errors": 1}
        if found is None:
            return {}
        if not found.orgs:
            _idle_until = time.monotonic() + found.wait_s
        # An org no longer due was discovered since, by this process or another.
        for org in _retry_at.keys() - set(found.orgs):
            del _retry_at[org]
        started = time.monotonic()
        # A stable sort: the orgs that never failed keep the oldest-first order.
        turns = sorted(found.orgs, key=lambda org: _retry_at.get(org, -math.inf))
        for org in turns:
            now = time.monotonic()
            if now - started >= BUDGET_SECONDS or _retry_at.get(org, -math.inf) > now:
                break
            check_stop()
            try:
                turn = await discover(org, model=model())
            except Exception as e:  # noqa: BLE001 — one org's failure must not cost the others their discovery
                _retry_at[org] = time.monotonic() + RETRY_SECONDS
                note_failure(e, "vector index discovery")
                log.warning(
                    "vector index discovery: org %s left for a later pass: %s",
                    log_value(org),
                    error_summary(e),
                )
                outcome["discovery.errors"] += 1
                continue
            if turn.unread:
                _retry_at[org] = time.monotonic() + RETRY_SECONDS
                outcome["discovery.errors"] += 1
                continue
            _retry_at.pop(org, None)
            outcome["discovery.queued"] += turn.queued
            outcome["discovery.orgs"] += 1
    return {k: n for k, n in outcome.items() if n}


async def due() -> Due | None:
    """The orgs that take work, hold the upgrade's marker and whose discovery row is
    missing or an hour old, oldest first; None while the documents class default is not
    `hnsw` or a live server runs below `vi.DEFAULT_GRAPH_MIGRATION`. The rows are
    read with no detail: the org's row lists up to `LISTED_MAX` namespaces under each
    key, which only a read of the org's state needs."""
    if methods.class_default("documents") != vi.HNSW:
        return None
    if not await machines.fleet_at(get_client(), vi.DEFAULT_GRAPH_MIGRATION):
        return None
    slots = [methods.UPGRADE_SLOT, methods.DISCOVERY_SLOT]
    rows = await index_state.slot_ages(DOCUMENT_INDEX, slots)
    marked = {str(r["org"]) for r in rows if r["slot"] == methods.UPGRADE_SLOT and r["value"]}
    left_ms = {
        str(r["org"]): INTERVAL_SECONDS * 1000 - int(r["age_ms"])
        for r in rows
        if r["slot"] == methods.DISCOVERY_SLOT and r["value"]
    }
    # Oldest row first, an org with no row before any other.
    orgs = sorted(
        (org for org in marked if left_ms.get(org, 0) <= 0),
        key=lambda org: (left_ms.get(org, -math.inf), org),
    )
    if orgs:
        refused = await org_registry.work_refused()
        orgs = [org for org in orgs if org_registry.takes_work(org, refused)]
    waits = [ms for org, ms in left_ms.items() if org in marked and ms > 0]
    return Due(orgs, min(waits, default=INTERVAL_SECONDS * 1000) / 1000)


async def discover(org: str, *, model: str) -> Discovered:
    """Queue the graph of each of the org's namespaces past the graph minimum whose
    back-fill has settled and whose graph fits the memory budget, then write the org's
    row: how many graphs it queued, and whether the source states were unread, which
    queues none and writes no row. Raises when the chunks, the org's state or the budget
    cannot be read: the org waits for a later pass."""
    spec = DOCUMENT_INDEX
    minimum = settings.knowledge_vector_index_min_chunks
    past: dict[str, int] = {}
    if sized := await repo.namespace_sizes(org, model=model, rows=minimum):
        values = await index_state.fresh_slot_values(spec, org)
        unbuilt = [ns for ns in sized if _unbuilt(values, ns)]
        past = await repo.namespaces_past(org, unbuilt, model=model, rows=minimum)
    settled = await _settled(org, list(past))
    if settled is None:
        # No namespace is known to wait for its back-fill: the earlier row's lists stand.
        return Discovered(0, True)
    ready = {ns: n for ns, n in past.items() if ns in settled}
    waiting = [ns for ns in past if ns not in ready]
    queued, over = await _fitting(org, ready, model=model)
    try:
        await index_state.request_reset(spec, org, queued, vi.RESET_AUTO, actor=spec.actor)
        detail = json.dumps({"method": vi.HNSW, vi.SERVING: methods.class_scan("documents")})
        for ns in queued:
            # A fill statement may still commit: the drop that begins the build waits it out.
            await index_state.write_build(
                spec,
                org,
                ns,
                vi.QUEUED,
                detail=detail,
                keep=(vi.FILL_STARTED_AT,),
                stamp=(vi.QUEUED_AT,),
                actor=spec.actor,
            )
        await index_state.write_slot(
            spec,
            org,
            methods.ORG_WIDE,
            methods.DISCOVERY_SLOT,
            DISCOVERED,
            detail=json.dumps(
                {vi.WAITING: waiting[:LISTED_MAX], vi.OVER_BUDGET: over[:LISTED_MAX]}
            ),
            actor=spec.actor,
        )
    finally:
        # Each row is live once written, a write that raised after another included.
        index_state.forget(spec, org)
    if queued or waiting or over:
        log.info(
            "vector index discovery: org %s queues %d graphs past the graph minimum, %d "
            "wait for their back-fill, %d would pass the memory budget",
            log_value(org),
            len(queued),
            len(waiting),
            len(over),
        )
    return Discovered(len(queued), False)


async def _fitting(org: str, live: Mapping[str, int], *, model: str) -> tuple[list[str], list[str]]:
    """Of the namespaces in `live`, each with its live chunks of `model`, those whose
    graph fits the memory budget and the org's share of it beside every graph a search
    may load, the org's graphs still to load (`_unloaded`) and those that fit before
    it, the largest first, and those whose graph does not; each in order. A graph
    is priced at the loaded bytes of one part of every live chunk at the width the index
    table declares (`budget.graph_model_bytes`), as a set's dry run prices it. Raises
    when the budget cannot be read."""
    if not live:
        return [], []
    spec = DOCUMENT_INDEX
    width = await index_state.declared_width(spec)
    # A table that declares no index builds no graph yet: every graph weighs nothing.
    # The unloaded graphs are read before the loaded ones, so a graph that loads between
    # the two reads counts twice rather than not at all.
    unloaded = await _unloaded(org, model=model, width=width) if width else 0
    # No graph of the namespaces in `live` is asked for, so none holds bytes of its own.
    weight = await budget.weigh(org, methods.ORG_WIDE, spec.index_table, specs=INDEX_SPECS)
    weight = _beside(weight, unloaded)
    fits: list[str] = []
    over: list[str] = []
    for ns in sorted(live, key=lambda ns: (-live[ns], ns)):
        need = budget.graph_model_bytes([live[ns]], width) if width else 0
        if weight.passed(need) is not None:
            over.append(ns)
            continue
        fits.append(ns)
        weight = _beside(weight, need)
    return sorted(fits), sorted(over)


def _beside(weight: budget.Weight, need: int) -> budget.Weight:
    """`weight` with another graph of the org at `need` loaded bytes."""
    return dataclasses.replace(weight, deployment=weight.deployment + need, org=weight.org + need)


async def _unloaded(org: str, *, model: str, width: int) -> int:
    """The loaded bytes of the org's graphs of every index (`INDEX_SPECS`) still to load
    (`_to_load`), each priced as a set of it is: a document graph at the live chunks of
    `model` in its namespace and the index table's declared `width`, a memory graph and a
    graph of another class at the rows its build copies
    (`memory_vector_index_build.graph_rows`, `class_index_build.graph_rows`). A graph
    discovery queued in an earlier hour is one until it is ready, and the build's
    admission weighs it beside the next."""
    chunks = await repo.namespaces_past(
        org, await _to_load(DOCUMENT_INDEX, org), model=model, rows=1
    )
    unloaded = budget.graph_model_bytes(chunks.values(), width)
    unloaded += await _priced(MEMORY_INDEX, org, memory_vector_index_build.graph_rows)
    for cls, spec in CLASS_INDEXES.items():
        unloaded += await _priced(spec, org, functools.partial(class_index_build.graph_rows, cls))
    return unloaded


async def _priced(spec: vi.IndexSpec, org: str, rows: Callable[[str, str], Awaitable[int]]) -> int:
    """The loaded bytes of the org's graphs of `spec` still to load (`_to_load`), each at
    the rows its build copies, `rows(org, namespace)`, and the width the index table
    declares; 0 while it declares none, which builds no graph."""
    namespaces = await _to_load(spec, org)
    if not namespaces:
        return 0
    width = await index_state.declared_width(spec)
    if not width:
        return 0
    return budget.graph_model_bytes([await rows(org, ns) for ns in namespaces], width)


async def _to_load(spec: vi.IndexSpec, org: str) -> list[str]:
    """The org's namespaces of `spec` whose graph is asked for and that its build can
    still load, but that hold none of the bytes `budget.weigh` counts
    (`state.graph_bytes_held`): not ready, never ready before, and keeping no graph
    serving beside the build. A build that failed its own check loads nothing until a
    newer reset begins it again; a held one, and one the release before this one failed
    for the index cache (`IndexState.held`), waits for room."""
    with own_write_reads():
        states = await index_state.org_build_states(spec, org)
    return [
        s.namespace
        for s in states
        if s.asks_graph()
        and (s.build not in (vi.READY, vi.FAILED) or s.held())
        and vi.READY_AT not in s.ages_ms
        and s.serving_graph() is None
    ]


def _unbuilt(values: index_state.SlotValues, ns: str) -> bool:
    """Whether the namespace follows the class default, `hnsw`, with no graph asked for
    and no build row of its own: none, `off`, or a `queued` one that asks for nothing.
    Any other row is a build's, or one the index build takes to `off` first."""
    if ns in values.graphs:
        return False
    state = methods.method_from(values, ns, "documents")
    if (state.configured, state.source) != (vi.HNSW, "default"):
        return False
    return values.get((ns, vi.BUILD), "") in ("", vi.OFF, vi.QUEUED)


async def _settled(org: str, namespaces: Sequence[str]) -> set[str] | None:
    """Those of `namespaces` each of whose active sources has completed its first full
    listing, one with no active source included; None when the sources or their states
    could not be read."""
    if not namespaces:
        return set()
    try:
        held = await sources.active_sources_in(org, list(namespaces))
        states = await sources.read_states_of(
            org, {(s.namespace, s.name): s.source_id for s in held}
        )
    except Exception as e:  # noqa: BLE001 — an unread source state queues no graph this turn
        log.warning(
            "vector index discovery: the source states of org %s are unread: %s",
            log_value(org),
            error_summary(e),
        )
        return None
    pending = {s.namespace for s in held if not _listed(states.get((s.namespace, s.name), {}))}
    return set(namespaces) - pending


def _listed(state: Mapping[str, Any]) -> bool:
    """Whether a source's sync state, as `sources.read_states_of` reads it, records the
    end of its first full listing."""
    return bool(json_object(state.get("detail", "")).get(FIRST_FULL_KEY))
