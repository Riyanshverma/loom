"""A document vector search's read plan, and its reads through a namespace's vector
index, its clusters or its coded copy.

**The plan.** Each namespace of a request is ranked by its method, from one read of the
org's slots (`methods.method_from`): `exact` and `codes_first` by their scan, `hnsw`
through its graph, `ivf` through its clusters. A scan is named as it reads: `codes_first`
reads full precision, and is named `exact`, while the codes do not apply to the table it
reads. A graph is read only where it can return the request's page whole; every other
namespace whose method is `hnsw` is ranked by its scan, the class's scan method, and
named with the reason:

- the request asks for brute force (`requested`: every namespace takes the exact scan),
  reads a past record time (`version_resolved`) or hidden chunks (`filtered`);
- the graph is not built (`building`), or is the class default of a namespace below the
  graph minimum, for which none is built (`below_min_size`);
- neither a `ready` row nor the `graph_verified_at` of a build, or of a move to another
  method, that keeps the graph serving vouches for it in the last ten minutes
  (`unverified`), a source of the namespace is withheld (`filtered`), or this process
  saw a read of it fail in the last 30 s (`failed`);
- the request needs more candidates than `vector_index_candidate_ceiling` (`page_size`);
- the label removals the request does not hold leave less than
  `vector_filter_postfilter_min_share` of the graph's rows, or their count fails
  (`permission`), or the request's filters keep less than that of what the removals,
  read or not, leave, or their count fails (`filtered`), each by a count of the
  namespace's chunk rows, the graph's own unit, that stops at a quarter second and is
  kept a minute;
- the rows the graphs rescore pass the bound (`merging`), those of cold graphs counted;
- last, of the graphs every reason above leaves to the read: a replica of the cluster
  has not loaded it since that replica started or missed it in its cache since (`cold`,
  as the build's warm-ups record it: `server/core/vectors/index/warm.py`), or this
  process saw a read of it pass `vector_index_read_timeout_ms` in the last 30 s
  (`cold`). So `cold` names only a scan the graph's warm-up would have spared.

A namespace whose `ivf` is the class default, with no `method` row, is ranked by its
scan with no reason: a build of clusters begins only for a namespace whose `method` row
names `ivf`. One whose `hnsw` is the class default is read through its graph once the
build's discovery or a set of the class default asked for it
(`state.indexed_namespaces`); until then its scan ranks it, named `below_min_size` below
the graph minimum (`knowledge_vector_index_min_chunks`), with no reason past it while
its back-fill settles or its graph would pass the memory budget. A mirror, a code store
or a derived shadow gets no such graph, and its scan ranks it with no reason.

A graph read under filters, or under removals the count says hide rows, asks for
`vector_filter_fetch_multiplier` times its candidates, at most the ceiling; a filtered
read the ceiling caps and the graph serves is named in the answer's `applied`. One the
removals alone widen is not: the entry would tell the caller that a row of the
namespace is hidden from it, which `permission` says only of a large share. Removals that
were not read name no entry to count: the read asks for its usual candidates under the
label predicate, and a page they leave short takes the refill and the fallback below.
Under removals, read or not, the filter count reads under the label predicate too, so a
row hidden from the caller never decides the path.

The index proposes keys with exact distances, and `loom.chunks` decides what is
returned: the keyed read applies the leg's own scope, its filters and label predicate
included, so a wrong or stale index row can cost recall or a fallback and cannot add a
row. A filter is never put on the graph's own statement, which would turn the index
off.

**The read.** The candidate statement returns the nearest index rows of a group of graph
namespaces with their exact distances, each flagged when its version is retired. The
process drops the flagged rows and a key's second row and reads the nearest keys from
`loom.chunks` under the leg's scope: the page and some spare keys, divided by the share
of rows the plan expects the filters to keep, and once more the rest of the candidates
when that leaves the page short. Each row takes its distance from the candidate
statement, and in the rewrite leg its distance from the query from its copy row, read
beside (`_hit_rows`). The page is whole when it is full, or when the index returned
fewer rows than asked for and every unflagged key was read. When a full page of live
rows is among the nearest candidates, every live chunk nearer than the last of them is
among those candidates too: an index row whose chunk is gone costs a spare key or a
fallback, never a miss. A filtered read whose page is short asks the graph once more at
the ceiling, where the rows its group rescores there stay under the bound, and reads
every key of that answer the first read did not, so no chunk the first read found is
served ahead of a nearer one the refill returned; still short, or with no such refill,
its namespaces take their scan, named `filtered` (`permission` when only label removals
filter it). Fewer rows than asked for, and fewer than the builds counted when they
vouched for the indexes, are no page: the index table loses rows only by a partition
drop or by a TTL merge of rows past their expiry, so such an index is empty, being
filled again, or lost rows the next pass records, and the scan answers.

Each graph candidate statement has `vector_index_read_timeout_ms`. A read past it is
answered by the scan in the same request, with no second wait, and names its namespaces
`cold`: a graph that slow is being loaded.

**A namespace is read through its clusters** when its `method` row says `ivf` and the
request carries no filter, asks for no brute force, hidden chunks or past record time,
and needs no more candidates than the ceiling. One candidate statement per namespace
reads the copy, codes first, NAMESPACES_AT_ONCE of them at once: the clusters nearest
the query, the clusters the build emptied and the fresh tier, or the whole copy as one
cluster while the namespace has no serving centroids. A probe set whose rows would pass
the scan threshold is clamped (`ivf.clamp`), and the answer's `applied` names it. The
keyed read of the hits is the index read's. A failed statement, or a page short of rows
the probed clusters still held, is answered by the scan. An `ivf` namespace the scan
ranks is named with its reason: it holds a withheld copy or rows the caller's label
condition leaves out (`filtered`: the probed clusters are the query's nearest whatever
the reader may see in them), its clustered read failed in the last `INDEX_SKIP_SECONDS`
(`failed`), or the request reads no clusters (its reason).

**A namespace is read through its copy** when it is served by a scan (`codes_first` or
`exact`, by `methods.method_from`, the documents default for a namespace with no
`method` row), is not a derived shadow, and the request carries no filter but
`shared_only`, does not ask for brute force or hidden chunks,
reads at no past time and needs no more candidates than the ceiling. The copies one
request reads so hold no more rows together than the scan threshold
(`thresholds.scan_rows`), by the `total` each one's `copy/documents` row records, taken
in the request's order: a read of a whole copy runs under the clustered read's time
limit, which holds for as many rows as that read's probes are cut to, and the scan ranks
the namespaces past it. One candidate statement for each way such namespaces are read,
codes first or at full precision, reads their copy with the request's label condition
and `shared_only`'s `user_id` term, and the keyed read of the hits is the index read's:
the vectors are rescored from the copy, and only the hits' rows are read from
`loom.chunks`. The label condition is applied before the statement ranks, so a namespace
whose rows it leaves out for the caller is read through its copy all the same; one that
holds a withheld copy is scanned, since only the keyed read leaves those rows out. A
failed statement, or a page short of rows the copy still held, is answered by the
namespace's own scan, codes first where it reads so, and so are the searches of those
namespaces for `INDEX_SKIP_SECONDS` after; each reports them skipped with `failed`.
Every copy is complete (`vector_copy_state`), an embedding rebuild's among them, which
publishes a copy it filled, so a statement short of its candidates holds every row of
its copies the request may see. A namespace whose `copy/documents` row records no
`total` of the request's model is ranked by its scan, which reads its copy too. A
namespace read through its copy is named as the copy's scan reads, and `brute_force` in
`vector_methods`.

A process keeps the namespaces it skips in memory and can lose them: the next read of
a broken index fails again and is answered by the scan.

A search one of whose namespaces read cold notes it for the request's ledger row
(`request_work.note_vector_fallback`), and the coverage of its documents leg says
`tier: cold` (`Report.tier`).
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
import math
from collections.abc import Awaitable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from server.core import label_scope, leg_work, request_work
from server.core.background import bounded_gather, gather_or_cancel
from server.core.ch_errors import timed_out
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.read_envelope import Applied, VectorLeg
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import budget, ivf, methods, thresholds, warm
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method
from server.core.vectors.search_settings import codes_first_applies
from server.knowledge.app import copy_freshness, ivf_routers, search
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import (
    CANDIDATE_SPARE_KEYS,
    DOCUMENT_INDEX,
    ChunkKey,
    nearest_unretired,
)
from server.knowledge.store import source_candidates
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_index as repo
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The method word the answer's `vector_methods` names a scan by.
_LEGACY_METHODS: Final[Mapping[str, str]] = {"exact": vi.BRUTE_FORCE, "codes_first": vi.BRUTE_FORCE}
# not a setting: the namespaces a plan counts at once, and the keyed statements each of a
# group's reads has in flight (the rewrite leg runs its row and distance reads side by
# side, each at this bound)
_READS_AT_ONCE: Final = 8
# The setting a clamped probe set names, and what the answer's `applied` names: the
# clustered read's probes, which no input field sets.
CLAMP_SETTING = thresholds.setting("documents")
PROBES_FIELD = "probes"
# What the answer's `applied` names a filtered graph read the candidate ceiling capped
# by: the candidates it wanted and those it asked for, which no input field sets.
CANDIDATES_FIELD: Final = "candidates"
# not a setting: one search's clustered reads at once; the ClickHouse pool bounds the total
NAMESPACES_AT_ONCE: Final = 4
# The groups of graph legs label removals form beside the one nothing filters, one page
# read each (`Plan.graph_groups`): one under removals that hide no row or were not read,
# and one under removals counted to hide rows. A request's filters put every leg in one.
_REMOVAL_GROUPS: Final = 2


@dataclass
class Report:
    """What ranked the vector legs of one request, by namespace. A later leg over a
    namespace replaces the earlier one: a search that fetches a deeper page of the
    same namespaces serves that page alone."""

    # The path that ranked each searched namespace: its method, or the scan.
    ranked: dict[str, Method] = field(default_factory=dict)
    # Each namespace ranked otherwise than by its method, or by its scan in place of its
    # copy read, with the reason.
    skipped: dict[str, str] = field(default_factory=dict)
    # Each namespace read through its clusters whose probes were clamped: the probes
    # asked for and those read.
    clamped: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Each namespace read through its graph whose filtered read the candidate ceiling
    # capped: the candidates it wanted and those it asked for.
    capped: dict[str, tuple[int, int]] = field(default_factory=dict)
    # What each run of the vector leg (`search.hybrid_search`) and of the literal leg
    # (`search.literal_scan`) read.
    legs: list[leg_work.LegWork] = field(default_factory=list)

    def vector_methods(self) -> list[str]:
        """The methods as `vector_methods` names them: both scans as `brute_force`."""
        return sorted({_LEGACY_METHODS.get(m, m) for m in self.ranked.values()})

    def tier(self) -> leg_work.Tier | None:
        """`cold` when a statement of a vector or literal leg run reached
        `vector_cold_read_ms`, or a namespace read its scan because its graph was not
        loaded on every replica or read too slowly (`SKIP_COLD`); `warm` when the runs'
        statements were measured and neither holds; None when no statement of a run
        carried its server time and no graph was skipped as cold."""
        graph: leg_work.Tier | None = "cold" if vi.SKIP_COLD in self.skipped.values() else None
        return leg_work.colder([graph, *(work.tier() for work in self.legs)])

    def applied(self) -> list[Applied]:
        """One entry for the clamped probes of every namespace, and one for the candidates
        of every filtered graph read the ceiling capped: each the most wanted and the
        fewest read."""
        out: list[Applied] = []
        if self.clamped:
            out.append(
                Applied(
                    field=PROBES_FIELD,
                    requested=max(asked for asked, _ in self.clamped.values()),
                    served=min(read for _, read in self.clamped.values()),
                    setting=CLAMP_SETTING,
                )
            )
        if self.capped:
            out.append(
                Applied(
                    field=CANDIDATES_FIELD,
                    requested=max(wanted for wanted, _ in self.capped.values()),
                    served=min(asked for _, asked in self.capped.values()),
                    setting="vector_index_candidate_ceiling",
                )
            )
        return out

    def vector_index_skipped(self) -> list[tuple[str, str]]:
        return sorted(self.skipped.items())

    def vector_legs(self) -> list[VectorLeg]:
        """One `coverage.legs[].vector` entry per namespace searched, by name."""
        return [
            VectorLeg(namespace=ns, method=method, skipped=self.skipped.get(ns))
            for ns, method in sorted(self.ranked.items())
        ]


_report: contextvars.ContextVar[Report | None] = contextvars.ContextVar(
    "loom_vector_index_report", default=None
)


@contextmanager
def reporting() -> Iterator[Report]:
    """Record what ranks every vector leg run inside the block, in the report it
    yields. Outside such a block a leg records nothing."""
    report = Report()
    token = _report.set(report)
    try:
        yield report
    finally:
        _report.reset(token)


@dataclass(frozen=True)
class LegPlan:
    """How one vector leg ranks one namespace."""

    namespace: str
    # The path the leg takes: `hnsw` through the graph, `ivf` through the clusters, else
    # the scan it names.
    method: Method
    # Why the namespace is not ranked by its method; None when it is.
    skipped: str | None = None
    # The namespace is read through its coded copy (`copy_page`), not by its scan.
    copy: bool = False
    # The scan a copy leg's namespace takes when its copy read gives no page: its own.
    # None on every other leg, which takes the class's scan.
    own_scan: Method | None = None
    # The candidates a graph leg asks for.
    count: int = 0
    # Where the ceiling capped a filtered graph read: the candidates it wanted and those
    # it asks for, which the answer's `applied` names; None otherwise, and for a read the
    # label removals alone widen.
    capped: tuple[int, int] | None = None
    # The reason a graph page left short by what filters the read falls to the scan with:
    # `filtered` under the request's filters, `permission` under label removals alone;
    # None when nothing filters the read, and a short page is a failed read.
    fallback: str | None = None
    # The share of the graph's rows the plan expects the filters and removals to keep.
    share: float = 1.0
    # The index rows the build counted when it vouched for the graph.
    rows: int = 0
    # The rows a read of `CANDIDATE_COUNT` candidates rescores, as the build recorded them.
    rescored: int = 0


@dataclass(frozen=True)
class Plan:
    """How one vector leg ranks its namespaces, one `LegPlan` each in the request's
    order."""

    legs: tuple[LegPlan, ...]

    def graph(self) -> tuple[LegPlan, ...]:
        """The legs read through a graph."""
        return tuple(leg for leg in self.legs if leg.method == "hnsw")

    def clustered(self) -> tuple[str, ...]:
        """The namespaces read through their clusters (`ivf_page`)."""
        return tuple(leg.namespace for leg in self.legs if leg.method == "ivf")

    def copied(self, *, exact: bool) -> tuple[str, ...]:
        """The namespaces read through their copy (`copy_page`), at full precision when
        `exact`, else codes first."""
        return tuple(
            leg.namespace for leg in self.legs if leg.copy and (leg.method == "exact") == exact
        )

    def by_method(self) -> dict[Method, tuple[str, ...]]:
        """The namespaces each scan (`search._scan`) ranks."""
        out: dict[Method, list[str]] = {}
        for leg in self.legs:
            if leg.method not in ("hnsw", "ivf") and not leg.copy:
                out.setdefault(leg.method, []).append(leg.namespace)
        return {method: tuple(names) for method, names in out.items()}

    def graph_groups(self) -> list[tuple[LegPlan, ...]]:
        """The graph legs by the read they share, one page read each (`page`): those that
        ask for one count and fall back with one reason."""
        groups: dict[tuple[int, str | None], list[LegPlan]] = {}
        for leg in self.graph():
            groups.setdefault((leg.count, leg.fallback), []).append(leg)
        return [tuple(legs) for legs in groups.values()]

    def routed(self) -> dict[Method, tuple[str, ...]]:
        """The namespaces read other than by a scan (`search._scan`), by the scan that
        ranks each when its read gives no page (`_scanned`)."""
        scan = _scan_method()
        out: dict[Method, list[str]] = {}
        for leg in self.legs:
            if leg.copy or leg.method in ("hnsw", "ivf"):
                out.setdefault(leg.own_scan or scan, []).append(leg.namespace)
        return {method: tuple(names) for method, names in out.items()}

    def leg(self, namespace: str) -> LegPlan:
        return next(leg for leg in self.legs if leg.namespace == namespace)

    def failed(self, fell: Mapping[str, str]) -> Plan:
        """The plan once the reads of the namespaces `fell` names gave no whole page:
        each takes its scan, named with the reason `fell` gives it."""
        return Plan(
            tuple(
                _scanned(leg, fell[leg.namespace]) if leg.namespace in fell else leg
                for leg in self.legs
            )
        )

    def scanned(self, *, clusters: bool, copies: bool) -> Plan:
        """The plan of a read that takes no clusters (`clusters`) or no copy (`copies`):
        the scan ranks those namespaces."""
        return Plan(
            tuple(
                _scanned(leg, leg.skipped)
                if (clusters and leg.method == "ivf") or (copies and leg.copy)
                else leg
                for leg in self.legs
            )
        )


def _scan_method() -> Method:
    """The scan a document namespace whose graph or clusters do not serve a read takes,
    as it reads now: the class's scan, named `exact` while the codes do not apply to the
    copy it ranks (`codes_first_applies`), which `search._scan` then reads at full
    precision."""
    if methods.class_scan("documents") == "codes_first" and codes_first_applies(
        table=copy_repo.COPY_TABLE
    ):
        return "codes_first"
    return "exact"


def _scanned(leg: LegPlan, reason: str | None) -> LegPlan:
    """`leg` sent to its scan for `reason`: a copy leg's namespace by its own scan, a
    graph or clustered leg's by the class's."""
    return LegPlan(leg.namespace, leg.own_scan or _scan_method(), reason)


# The namespaces whose index this process does not read for `INDEX_SKIP_SECONDS`, each
# with why: its read failed, or passed its time limit.
_skips: TtlCache[tuple[str, str], str] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="knowledge.index_skips", maxsize=10_000
)
# The share of a namespace's index rows the request's filters, or the label removals it
# does not hold, keep, by (org, namespace, model, digest of the terms and their values).
_shares: TtlCache[tuple[str, str, str, str], float] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="knowledge.index_filter_shares", maxsize=10_000
)


def reset_skips() -> None:
    """Tests only."""
    _skips.clear()
    _shares.clear()


def _skipped(org: str, namespace: str) -> str:
    """Why this process does not read the namespace's index now; '' when it may."""
    return _skips.get((org, namespace)) or ""


def _request_reason(q: search.HybridSearchQuery) -> str:
    """Why no graph serves this request, whatever its namespaces' state; '' when one
    may. The index holds the chunks live now and no hidden one (`vector_index._INDEXABLE`)."""
    if q.brute_force:
        return vi.SKIP_REQUESTED
    if q.record_ns is not None:
        return vi.SKIP_VERSION_RESOLVED
    if q.include_hidden:
        return vi.SKIP_FILTERED
    return ""


def _clusters_reason(q: search.HybridSearchQuery) -> str:
    """Why no clusters serve this request, whatever its namespaces' state; '' when they
    may: a graph's reasons, any filter, which the clusters' statement does not apply, or
    more candidates than the ceiling."""
    if reason := _request_reason(q):
        return reason
    if search.filtered(q):
        return vi.SKIP_FILTERED
    if _graph_count(q) is None:
        return vi.SKIP_PAGE_SIZE
    return ""


def _copy_refused(q: search.HybridSearchQuery) -> bool:
    """Whether this request reads no copy, whatever its namespaces' state: as the
    clusters are refused, but for `shared_only`, which the copy applies."""
    return bool(_clusters_reason(dataclasses.replace(q, shared_only=False)))


def _candidates(q: search.HybridSearchQuery) -> int:
    """The candidates a read of the request through a graph or clusters asks for."""
    return vi.candidate_count(max(int(q.top_k), 1), settings.vector_hnsw_rescore_multiplier)


def _graph_count(q: search.HybridSearchQuery) -> int | None:
    """The candidates a graph read of the request asks for; None past the ceiling."""
    count = _candidates(q)
    return None if count > settings.vector_index_candidate_ceiling else count


def _postfilter_count(org: str, namespace: str, base: int) -> tuple[int, tuple[int, int] | None]:
    """The candidates of a graph read under filters, or under removals that hide rows
    (`vi.postfilter_count`); and, where the ceiling caps them, the candidates wanted and
    those asked for. A cap is logged at debug."""
    count, want = vi.postfilter_count(
        base, settings.vector_filter_fetch_multiplier, settings.vector_index_candidate_ceiling
    )
    if want <= count:
        return count, None
    log.debug(
        "vector index plan: org %s, namespace %s, a filtered graph read capped from %d"
        " candidates to the ceiling of %d",
        log_value(org),
        log_value(namespace),
        want,
        count,
    )
    return count, (want, count)


def _rescored(legs: Iterable[LegPlan], count: int = 0) -> float:
    """The rows reads of `legs` rescore at full precision, each at its own count, or at
    `count` when one is given. The builds recorded their estimates for their own count."""
    return sum(vi.rescored_by(leg.rescored, count or leg.count) for leg in legs)


def _refill(legs: Sequence[LegPlan]) -> int:
    """The candidates a group of filtered legs whose page came back short asks the graph
    for once more: the ceiling, where that adds candidates and the rows the group
    rescores there stay under the bound; 0 otherwise, and the page falls to the scan."""
    ceiling = settings.vector_index_candidate_ceiling
    if legs[0].count < ceiling and _rescored(legs, ceiling) < vi.RESCORING_BOUND_ROWS:
        return ceiling
    return 0


def _readable(scope: label_scope.LabelScope, namespace: str, params: dict[str, Any]) -> str:
    """The label condition on the namespace's own rows under `scope`, bound in `params`:
    the rows the removals the request does not hold leave it, and no shadow row."""
    own = dataclasses.replace(label_scope.without_shadows(scope), targets=(namespace,))
    return label_scope.namespaces_sql(own, params, prefix="kept")


async def copy_totals(org: str, namespaces: Iterable[str], *, model: str) -> dict[str, int]:
    """Each of `namespaces` whose `copy/documents` row counts its live chunk vectors of
    `model`, with that `total`: a search bounds the copies it reads whole by these totals.
    One the copy holds (`vector_copy.holds`) but whose row counts none of `model` yet, as
    after its first write or an embedding rebuild, is ranked by the scan, which reads its
    copy too. A derived shadow, which has no copy, is never among them."""
    held = [ns for ns in dict.fromkeys(namespaces) if vector_copy.holds(ns)]
    if not held:
        return {}
    rows = await index_state.slot_vectors(DOCUMENT_INDEX, org) or {}
    return {
        ns: row.total
        for ns in held
        if (row := rows.get((ns, methods.COPY_SLOT))) and row.model == model
    }


async def plan(
    q: search.HybridSearchQuery,
    ch: search._CHClient,
    *,
    removals: bool = True,
    copies: bool = True,
) -> Plan:
    """How the vector leg ranks each of the request's namespaces, and why a namespace
    whose method is `hnsw` or `ivf` is not read through its graph or clusters. An
    unreadable state serves every namespace its scan. `removals=False` plans for a caller
    who holds every label entry: what a namespace serves whoever asks. A caller that
    reads no copy (`copies` off) has none planned: its scan ranks the copy rows a copy
    read would."""
    names = tuple(dict.fromkeys(q.namespaces))
    reason = _request_reason(q)
    off = budget.switched_off()
    scan = _scan_method()
    class_exact = methods.class_scan("documents") == "exact"
    # One read of the org's slots for every namespace: an unreadable state costs one
    # read and one warning, and serves each namespace its scan.
    values = await index_state.slot_values(DOCUMENT_INDEX, q.org)
    legs: dict[str, LegPlan] = {}
    graph: list[str] = []
    clusters: list[str] = []
    # The namespaces served by a scan, each with whether that scan reads full precision:
    # those whose copy read may serve in place of their scan.
    exact_scan: dict[str, bool] = {}
    for ns in names:
        state = methods.method_from(values, ns, "documents")
        full = state.serving == "exact" or class_exact
        if q.brute_force:
            legs[ns] = LegPlan(ns, "exact", vi.SKIP_REQUESTED)
        elif state.serving == "ivf" and state.source != "default":
            if why := _clusters_reason(q):
                legs[ns] = LegPlan(ns, scan, why)
            else:
                clusters.append(ns)
        elif off or "hnsw" not in (state.configured, state.serving):
            # A deployment that turned its graphs off serves every namespace whose method
            # is `hnsw` its scan; any scan but `exact` is the class's, named as it reads now.
            legs[ns] = LegPlan(ns, "exact" if state.serving == "exact" else scan)
            exact_scan[ns] = full
        elif state.serving != "hnsw":
            legs[ns] = LegPlan(ns, scan, state.graph_skip())
            exact_scan[ns] = full
        elif reason:
            legs[ns] = LegPlan(ns, scan, reason)
        else:
            graph.append(ns)
    # The state read above: an unreadable one serves no copy, and is not read again.
    copied = (
        await copy_totals(q.org, exact_scan, model=q.embedding_model)
        if copies and exact_scan and values and not _copy_refused(q)
        else {}
    )
    if graph or clusters or copied:
        withheld = copy_freshness.withheld(q.org, q.namespaces, ch=ch)
        reps: tuple[warm.ReplicaStart, ...] | None = None
        if graph:
            # A graph is read only once every replica holds it, so the replica list is
            # read beside the withheld sources.
            found, reps = await asyncio.gather(withheld, warm.replicas(ch=ch))
        else:
            found = await withheld
        held = found.namespaces
        scope = (
            await label_scope.scope(q.org, q.namespaces)
            if removals and (graph or clusters)
            else None
        )
        if graph:
            served = await _graph_legs(q, graph, ch, held, reps, scope, scan=scan)
            legs.update((leg.namespace, leg) for leg in served)
        if clusters:
            # The probed clusters are the query's nearest whatever the reader may see in
            # them: rows the label condition leaves out make the page short.
            out = held | {ns for ns in clusters if scope is not None and scope.leaves_out(ns)}
            legs.update((leg.namespace, leg) for leg in _clustered(q, clusters, out, scan))
        if copied:
            ready = {ns: rows for ns, rows in copied.items() if ns not in held}
            legs.update((leg.namespace, leg) for leg in _through_copy(q, legs, ready, exact_scan))
    return Plan(tuple(legs[ns] for ns in names))


async def _graph_legs(
    q: search.HybridSearchQuery,
    graph: list[str],
    ch: search._CHClient,
    held: frozenset[str],
    reps: Sequence[warm.ReplicaStart] | None,
    scope: label_scope.LabelScope | None,
    *,
    scan: Method,
) -> list[LegPlan]:
    """The legs of the namespaces whose graph serves: those the plan reads through it,
    under the request's filters and the label removals of `scope` or none, and those it
    sends to `scan`. `held` names the namespaces holding a withheld copy, and `reps` the
    replicas that must all hold a graph for it to be read."""
    verified = await index_state.verified_states(DOCUMENT_INDEX, q.org)
    if verified is None:
        return [LegPlan(ns, scan, vi.SKIP_UNVERIFIED) for ns in graph]
    out, kept = _refused(q, graph, verified, held, scan=scan)
    base = _graph_count(q)
    if base is None:
        return [*out, *(LegPlan(ns, scan, vi.SKIP_PAGE_SIZE) for ns in kept)]
    filters, bound = search._filters(q)
    legs = await bounded_gather(
        _READS_AT_ONCE,
        (
            _leg(q, ns, state, base, scope, filters, bound, scan=scan, ch=ch)
            for ns, state in kept.items()
        ),
    )
    read = [leg for leg in legs if leg.method == "hnsw"]
    out += [leg for leg in legs if leg.method != "hnsw"]
    if _rescored(read) >= vi.RESCORING_BOUND_ROWS:
        return [*out, *(LegPlan(leg.namespace, scan, vi.SKIP_MERGING) for leg in read)]
    # Last: `cold` names only a scan the graph's warm-up would have spared.
    return [
        *out,
        *(
            LegPlan(leg.namespace, scan, vi.SKIP_COLD)
            if _cold(q.org, leg.namespace, kept[leg.namespace], reps)
            else leg
            for leg in read
        ),
    ]


def _refused(
    q: search.HybridSearchQuery,
    graph: list[str],
    verified: index_state.Verified,
    held: frozenset[str],
    *,
    scan: Method,
) -> tuple[list[LegPlan], dict[str, vi.IndexState]]:
    """The namespaces of `graph` whose graph may not serve the request, each sent to
    `scan` with why, and the states of the others. The term that leaves withheld copies
    out (`held`) is a filter the graph cannot count: those namespaces are scanned, and
    the leg's WHERE reads the same kept stamps. A cold graph is kept: `_graph_legs`
    names it once no other reason has."""
    out: list[LegPlan] = []
    kept: dict[str, vi.IndexState] = {}
    for ns in graph:
        state = verified.states.get(ns)
        if state is None:
            why = vi.SKIP_BUILDING
        else:
            why = verified.refusal(ns, model=q.embedding_model, width=len(q.query_vec))
        if not why and ns in held:
            why = vi.SKIP_FILTERED
        if not why and _skipped(q.org, ns) == vi.SKIP_FAILED:
            why = vi.SKIP_FAILED
        if state is None or why:
            out.append(LegPlan(ns, scan, why))
        else:
            kept[ns] = state
    return out, kept


def _cold(
    org: str,
    namespace: str,
    state: vi.IndexState,
    reps: Sequence[warm.ReplicaStart] | None,
) -> bool:
    """Whether the namespace's graph is not loaded on every replica of `reps` (an unread
    list holds none), or this process saw a read of it pass `vector_index_read_timeout_ms`
    in the last `INDEX_SKIP_SECONDS`."""
    return _skipped(org, namespace) == vi.SKIP_COLD or not warm.is_warm(state.detail, reps)


async def _leg(
    q: search.HybridSearchQuery,
    namespace: str,
    state: vi.IndexState,
    base: int,
    scope: label_scope.LabelScope | None,
    filters: list[str],
    bound: dict[str, Any],
    *,
    scan: Method,
    ch: search._CHClient,
) -> LegPlan:
    """The leg of a namespace whose graph may serve the request at `base` candidates,
    by the share of its rows the request reads: the rows the label removals of `scope`
    it does not hold leave, which under `vector_filter_postfilter_min_share` send it to
    `scan` as `permission`, then those its `filters` keep of them, as `filtered`. Under
    removals, read or not, each count reads only the rows the caller may read, so a row
    hidden from the caller never decides the path. The answer names a read the ceiling
    caps only under filters: under removals alone the entry would tell the caller that a
    row of the namespace is hidden from it."""
    rows = state.counted_rows()
    min_share = settings.vector_filter_postfilter_min_share
    terms, params = list(filters), dict(bound)
    share = 1.0
    unheld = scope is not None and bool(scope.unheld.get(namespace))
    if scope is not None and (unheld or scope.summary_unread):
        label: dict[str, Any] = {}
        term = _readable(scope, namespace, label)
        # Counted in the graph's own rows, not taken from the summary: its estimates count
        # the heads of every labelled table, and a document is many chunk rows. Removals
        # that were not read name no entry to count.
        if unheld:
            readable = await _kept_share(q, namespace, rows, [term], label, ch, vi.SKIP_PERMISSION)
            if readable is None or readable < min_share:
                return LegPlan(namespace, scan, vi.SKIP_PERMISSION)
            share = readable
        terms.append(term)
        params |= label
    if filters:
        kept = await _kept_share(q, namespace, rows, terms, params, ch, vi.SKIP_FILTERED)
        if kept is None or kept < min_share:
            return LegPlan(namespace, scan, vi.SKIP_FILTERED)
        share = kept
    rescored = state.rescored_rows()
    if not terms:
        return LegPlan(namespace, "hnsw", count=base, rows=rows, rescored=rescored)
    # Removals that hide no row, or were not read, ask for no more candidates: the refill
    # covers a page they leave short.
    count, capped = (
        _postfilter_count(q.org, namespace, base) if filters or share < 1.0 else (base, None)
    )
    return LegPlan(
        namespace,
        "hnsw",
        count=count,
        capped=capped if filters else None,
        fallback=vi.SKIP_FILTERED if filters else vi.SKIP_PERMISSION,
        share=share,
        rows=rows,
        rescored=rescored,
    )


async def _kept_share(
    q: search.HybridSearchQuery,
    namespace: str,
    rows: int,
    terms: list[str],
    params: dict[str, Any],
    ch: search._CHClient,
    skip: str,
) -> float | None:
    """The share of the namespace's `rows` index rows that `terms`, with their `params`,
    keep, at most 1; None when it is unknown: no count of the graph's rows, or a count
    that failed, which sends the namespace to its scan as `skip`."""
    if rows <= 0:
        return None
    # `since` is counted back from now, a new value at every request: the key takes the
    # request's `since_seconds` in its place.
    values = {name: q.since_seconds if name == "since" else v for name, v in params.items()}
    key = (q.org, namespace, q.embedding_model, vi.filter_digest(terms, values))
    share = _shares.get(key)
    if share is not None:
        return share
    try:
        n = await repo.filter_matches(
            q.org, namespace, model=q.embedding_model, filters=terms, params=params, ch=ch
        )
    except Exception as e:  # noqa: BLE001 — an unread count is answered by the scan, which is always right
        log.warning(
            "vector index share count failed for org %s, namespace %s; scanned as %s: %s",
            log_value(q.org),
            log_value(namespace),
            skip,
            error_summary(e),
        )
        return None
    # The count reads every version under the terms and `rows` are the build's: a
    # namespace grown since, or holding retired versions, can count more than `rows`.
    share = min(1.0, n / rows)
    _shares.put(key, share)
    return share


def _clustered(
    q: search.HybridSearchQuery,
    clusters: list[str],
    out: AbstractSet[str],
    scan: Method,
) -> list[LegPlan]:
    """The legs of the namespaces whose `method` row says `ivf`: read through their
    clusters, or sent to `scan` with why: the namespace is among those `out` names,
    holding a withheld copy or rows the label condition leaves out for the caller
    (`filtered`), or this process skips its clustered read after a failure (`failed`)."""
    legs: list[LegPlan] = []
    for ns in clusters:
        if ns in out:
            legs.append(LegPlan(ns, scan, vi.SKIP_FILTERED))
        elif _skipped(q.org, ns):
            legs.append(LegPlan(ns, scan, vi.SKIP_FAILED))
        else:
            legs.append(LegPlan(ns, "ivf"))
    return legs


def _through_copy(
    q: search.HybridSearchQuery,
    legs: Mapping[str, LegPlan],
    copied: Mapping[str, int],
    exact_scan: Mapping[str, bool],
) -> list[LegPlan]:
    """The legs of `copied` (each with its copy's `total`): read through their copy at
    full precision where the namespace's scan reads so (`exact_scan`) or the codes do not
    apply to the copy, else codes first, each keeping its namespace's scan for a copy
    read that gives no page; or, for one whose copy read this
    process skips since one failed, left to that scan for `failed`. The copies read hold no
    more rows together than the class's scan threshold, in the request's order: a read of
    the whole copy runs under the time limit of a clustered read, whose probes are cut to
    that many rows. The scan ranks the namespaces past it."""
    coded = codes_first_applies(table=copy_repo.COPY_TABLE)
    out: list[LegPlan] = []
    room = thresholds.scan_rows("documents")
    for ns, rows in copied.items():
        leg = legs[ns]
        if _skipped(q.org, ns):
            out.append(dataclasses.replace(leg, skipped=vi.SKIP_FAILED))
        elif rows <= room:
            room -= rows
            method: Method = "codes_first" if coded and not exact_scan[ns] else "exact"
            out.append(dataclasses.replace(leg, method=method, copy=True, own_scan=leg.method))
    return out


async def default_search_skip(
    org: str, namespace: str, *, model: str, width: int, ch: search._CHClient
) -> str:
    """Why a search of the namespace that sets no field but its query is not read through
    its graph now; '' when it is. The answer is `plan`'s for the rows that search asks
    its vector leg for, so the status of an index and a search decide by one function."""
    # Here, not at the top: `knowledge_search` imports this module.
    from server.knowledge.app.knowledge_search import default_vector_leg_rows

    q = search.HybridSearchQuery(
        org=org,
        namespaces=(namespace,),
        embedding_model=model,
        query_vec=[0.0] * width,
        top_k=default_vector_leg_rows(org, namespace),
    )
    # A status says what the namespace serves, whoever reads it: no caller's removals.
    leg = (await plan(q, ch, removals=False, copies=False)).leg(namespace)
    if leg.method == "hnsw":
        return ""
    return leg.skipped or vi.SKIP_BUILDING


def record_leg(work: leg_work.LegWork) -> None:
    """Keep what a run of the vector or literal leg read in the request's report, for its
    tier. Nothing outside `reporting()`."""
    report = _report.get()
    if report is not None:
        report.legs.append(work)


def record(
    plan: Plan, clamped: Mapping[str, tuple[int, int]] | None = None, *, op: str = "knowledge"
) -> None:
    """Record how a vector leg was ranked, in the request's report: the path of each
    namespace, the reason of each ranked otherwise than by its method, the over-fetch of
    each filtered graph read the ceiling capped, and the probes asked for and read of
    each namespace whose clustered read was clamped (`clamped`). A skip that is no part
    of how the method works is named in `degraded` under `op`, without counting against
    a provider: one namespace's index does not mark the deployment. A namespace that read
    cold is noted for the request's ledger row. Nothing outside `reporting()`. Memory
    search's fact leg records here too (`memory_vector_leg.record`): no request runs a
    document leg and a memory leg under one report."""
    if any(leg.skipped == vi.SKIP_COLD for leg in plan.legs):
        request_work.note_vector_fallback(vi.SKIP_COLD)
    report = _report.get()
    if report is None:
        return
    for leg in plan.legs:
        report.ranked[leg.namespace] = leg.method
        report.clamped.pop(leg.namespace, None)
        if leg.capped:
            report.capped[leg.namespace] = leg.capped
        else:
            report.capped.pop(leg.namespace, None)
        if leg.skipped:
            report.skipped[leg.namespace] = leg.skipped
        else:
            report.skipped.pop(leg.namespace, None)
    report.clamped.update(clamped or {})
    skipped = {leg.skipped for leg in plan.legs}
    for reason in sorted(vi.NOTED_SKIPS.intersection(skipped)):
        degradations.partial(op, "vector_index_fallback", reason)


class GraphPage(NamedTuple):
    """What the graph reads of a plan returned: the page of each group of graph legs
    that read one, and the namespaces of those that did not, each with why. The caller
    ranks those by their scan."""

    hits: list[search.ChunkHit]
    fell: dict[str, str]


class _Read(NamedTuple):
    # The page; None when the candidates gave no whole page.
    hits: list[search.ChunkHit] | None
    # The graph returned every candidate asked for.
    full: bool
    # The graph read passed `vector_index_read_timeout_ms`.
    timed_out: bool = False


@dataclass
class _Found:
    """The keyed reads of one group of namespaces (`namespaces`): the chunks they found
    and every key they read, so that a refill reads only the keys it adds, and the scope
    every read of the group takes, read with its first. With `keys_only` they read under
    the scope of a read that counts the chunks and serves none, whatever the state of
    their copies (`search.cut_where`), each chunk found as its key and distance alone
    (`search.cut_hit`)."""

    q: search.HybridSearchQuery
    namespaces: tuple[str, ...]
    keys_only: bool = False
    hits: list[search.ChunkHit] = field(default_factory=list)
    keys: set[ChunkKey] = field(default_factory=set)
    # The WHERE terms and their parameters of every read of the group.
    scope: tuple[list[str], dict[str, Any]] | None = None

    async def read(
        self, nearest: Mapping[ChunkKey, Mapping[str, Any]], ch: search._CHClient
    ) -> None:
        """Read the keys of `nearest` (`nearest_unretired`) that no earlier read of the
        group read, each chunk with its candidate's distance: with `keys_only` its key
        alone (`source_candidates.rows_at`), else its hit columns (`_hit_rows`),
        `KEYED_BATCH` keys a statement, `_READS_AT_ONCE` statements at a time."""
        if self.scope is None:
            scoped = dataclasses.replace(self.q, namespaces=self.namespaces)
            where, params = await (
                search.cut_where(scoped) if self.keys_only else search._where(scoped, ch)
            )
            self.scope = (where, source_candidates.unranked(params))
        where, params = self.scope
        fresh = [key for key in nearest if key not in self.keys]
        self.keys.update(fresh)
        if self.keys_only:
            rows = await source_candidates.rows_at(
                fresh, "", where, params, ch=ch, at_once=_READS_AT_ONCE
            )
        else:
            rows = await _hit_rows(self.q, fresh, where, params, ch)
        hit = search.cut_hit if self.keys_only else search.vector_hit
        self.hits += [hit(row, float(nearest[key]["distance"])) for key, row in rows.items()]

    def nearest_first(self) -> list[search.ChunkHit]:
        """The chunks found, sorted in place nearest first, then by key."""
        self.hits.sort(
            key=lambda h: (h.distance, h.namespace, h.source_uri, h.chunk_idx, h.doc_version)
        )
        return self.hits


async def _whole_page(
    q: search.HybridSearchQuery,
    legs: Sequence[LegPlan],
    ch: search._CHClient,
    count: int,
    found: _Found,
    *,
    refill: bool = False,
) -> _Read:
    """A graph read of `legs` at `count` candidates: the live chunks among the nearest
    candidates, with those an earlier read of the group found (`found`), nearest first.
    A `refill` reads every candidate at once: the chunks the read before it found can lie
    past any shorter prefix of them, with a nearer key between that only this read
    returned. A graph read that passes its time limit gives no page; any other failure,
    of it or of the keyed reads of the chunks, is the caller's."""
    limit = int(q.top_k)
    try:
        candidates = await repo.candidates(
            q.org,
            tuple(leg.namespace for leg in legs),
            model=q.embedding_model,
            vector=q.query_vec,
            count=count,
            candidate_list=max(settings.vector_hnsw_ef_search, count),
            seconds=settings.vector_index_read_timeout_ms / 1000,
            ch=ch,
        )
    except Exception as e:
        if not timed_out(e):
            raise
        warm.note_read_timeout(DOCUMENT_INDEX.index_name)
        log.warning(
            "vector index read timed out for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        return _Read(None, False, timed_out=True)
    full = len(candidates) >= count
    if len(candidates) < min(count, sum(leg.rows for leg in legs)):
        return _Read(None, full)  # a drop or a TTL merge removed rows since the builds counted
    # A read under filters reads as many keys as the share it expects them to keep
    # needs; a refill reads every one.
    share = min(leg.share for leg in legs)
    first = count if refill else math.ceil((limit + CANDIDATE_SPARE_KEYS) / share)
    nearest, more = nearest_unretired(candidates, first)
    await found.read(nearest, ch)
    if len(found.hits) < limit and more and legs[0].fallback:
        nearest, more = nearest_unretired(candidates, count)
        await found.read(nearest, ch)
    hits = found.nearest_first()
    # Fewer candidates than asked for are the whole of the indexes.
    if len(hits) < limit and (more or full):
        return _Read(None, full)
    return _Read(hits, full)


def page_reads(q: search.HybridSearchQuery, *, removals: bool) -> int:
    """The statements `page` sends at once at most for the request, before its plan, each
    group of graph legs its keyed reads: none when no graph may serve it; up to
    `_READS_AT_ONCE` for the one group its filters put every leg in, which a short page
    sends to the rest of its candidates; with no filter, one for each `KEYED_BATCH` of
    the candidate keys of the group nothing filters (`source_candidates.keyed_reads`)
    and, when label removals narrow its namespaces (`removals`), up to `_READS_AT_ONCE`
    for each group they form. More than a plan's counts send at once."""
    if _request_reason(q) or _graph_count(q) is None:
        return 0
    if search.filtered(q):
        return _READS_AT_ONCE
    plain = min(_READS_AT_ONCE, source_candidates.keyed_reads(int(q.top_k)))
    return plain + (_REMOVAL_GROUPS * _READS_AT_ONCE if removals else 0)


async def _hit_rows(
    q: search.HybridSearchQuery,
    keys: list[ChunkKey],
    where: list[str],
    params: dict[str, Any],
    ch: search._CHClient,
) -> dict[ChunkKey, dict[str, Any]]:
    """The hit columns of each of `keys` the leg's scope holds (`source_candidates.rows_at`,
    `_READS_AT_ONCE` statements at a time) and, in the rewrite leg, each one's distance
    from the query (`q.measured_from`). That distance is read from the key's copy row,
    beside the rows and as many statements at a time (`vector_copy.distances`): the keys
    are those of namespaces read through their index, clusters or copy, which the copy
    holds, and a key the copy holds no row of is left out, as the copy ranks none."""
    fields = source_candidates.HIT_FIELDS
    at_once = _READS_AT_ONCE
    if not q.measured_from:
        return await source_candidates.rows_at(keys, fields, where, params, ch=ch, at_once=at_once)
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Awaitable[Any], ...] = (
        source_candidates.rows_at(keys, fields, where, params, ch=ch, at_once=at_once),
        copy_repo.distances(
            q.org, q.embedding_model, q.measured_from, keys, ch=ch, at_once=at_once
        ),
    )
    rows: dict[ChunkKey, dict[str, Any]]
    distances: dict[ChunkKey, float]
    rows, distances = await gather_or_cancel(*reads)
    return {
        key: {**row, "query_distance": distances[key]}
        for key, row in rows.items()
        if key in distances
    }


async def page(
    q: search.HybridSearchQuery,
    plan: Plan,
    ch: search._CHClient,
    *,
    keys_only: bool = False,
) -> GraphPage:
    """The request's page over the plan's graph legs: for each group of legs that ask
    for one count, the top-K live chunks by cosine distance, then by key. `keys_only`
    reads each chunk's key and distance alone, no text (`search.cut_hit`), under the scope
    of a read that counts the chunks and serves none, whatever the state of their copies
    (`search.cut_where`). A group whose read failed or gave no whole page falls to its
    scan as `failed`, and one whose graph read passed `vector_index_read_timeout_ms` as
    `cold`: the process then skips those namespaces' indexes for `INDEX_SKIP_SECONDS`,
    for the same reason. A filtered group whose page stays short at the ceiling, or for
    which the rescoring bound allows no refill, falls with its legs' `fallback`, and its
    indexes are read again."""
    groups = plan.graph_groups()
    reads = await asyncio.gather(*(_group_page(q, legs, ch, keys_only) for legs in groups))
    hits: list[search.ChunkHit] = []
    fell: dict[str, str] = {}
    for legs, got in zip(groups, reads, strict=True):
        if isinstance(got, str):
            fell.update(dict.fromkeys((leg.namespace for leg in legs), got))
        else:
            hits += got
    return GraphPage(hits, fell)


async def _group_page(
    q: search.HybridSearchQuery, legs: Sequence[LegPlan], ch: search._CHClient, keys_only: bool
) -> list[search.ChunkHit] | str:
    """One group's page, or why it fell to the scan."""
    fallback = legs[0].fallback
    try:
        names = tuple(leg.namespace for leg in legs)
        found = _Found(q, names, keys_only)
        got = await _whole_page(q, legs, ch, legs[0].count, found)
        ceiling = _refill(legs) if got.hits is None and fallback and got.full else 0
        if ceiling:
            got = await _whole_page(q, legs, ch, ceiling, found, refill=True)  # once
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "vector index read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        got = _Read(None, False)
    if got.hits is not None:
        return got.hits[: int(q.top_k)]
    if fallback and got.full:
        return fallback
    why = vi.SKIP_COLD if got.timed_out else vi.SKIP_FAILED
    for leg in legs:
        _skips.put((q.org, leg.namespace), why)
    return why


class ClusteredPage(NamedTuple):
    """What a read through clusters answers."""

    # The page; None when the scan answers for every namespace read.
    hits: list[search.ChunkHit] | None
    # The probes asked for and read of each namespace whose probes were clamped.
    clamped: dict[str, tuple[int, int]]


async def _clustered_candidates(
    q: search.HybridSearchQuery, namespace: str, count: int, ch: search._CHClient
) -> tuple[list[dict[str, Any]], tuple[int, int] | None]:
    """One namespace's candidates read through its clusters, and the probes asked for
    and read when the clamp cut them."""
    cents = await ivf_routers.centroids(q.org, namespace, q.embedding_model)
    multiplier = settings.vector_ivf_codes_multiplier
    cids: list[int] | None = None
    clamped = None
    if cents is not None:
        multiplier = max(multiplier, cents.codes_multiplier)
        # A product over every centroid, up to tens of MB: off the event loop.
        cids, clamped = await asyncio.to_thread(
            ivf.probe_ids,
            q.query_vec,
            cents,
            max(settings.vector_ivf_probes, cents.probes),
            thresholds.scan_rows("documents"),
        )
    rows = await copy_repo.candidates(
        q.org,
        [namespace],
        model=q.embedding_model,
        vector=q.query_vec,
        cids=cids,
        count=count,
        multiplier=multiplier,
        seconds=vi.SEARCH_READ_SECONDS,
        ch=ch,
    )
    return rows, clamped


async def _ivf_whole_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient
) -> ClusteredPage:
    """The live chunks among the nearest candidates of `namespaces`' clusters, nearest
    first; no page when it is short of rows the probed clusters still held."""
    count = _candidates(q)
    read = await bounded_gather(
        NAMESPACES_AT_ONCE, [_clustered_candidates(q, ns, count, ch) for ns in namespaces]
    )
    of = dict(zip(namespaces, read, strict=True))
    clamped = {ns: cut for ns, (_rows, cut) in of.items() if cut is not None}
    merged = sorted((r for rows, _cut in read for r in rows), key=lambda r: float(r["distance"]))
    # A namespace's read came back with every candidate.
    full = any(len(rows) >= count for rows, _cut in read)
    return ClusteredPage(await _keyed_page(q, namespaces, merged, full=full, ch=ch), clamped)


async def _keyed_page(
    q: search.HybridSearchQuery,
    namespaces: tuple[str, ...],
    rows: list[dict[str, Any]],
    *,
    full: bool,
    ch: search._CHClient,
) -> list[search.ChunkHit] | None:
    """The live chunks at the keys of the nearest copy rows (`rows`, nearest first),
    nearest first; None when the page is short and the copy still held rows past those
    read (`full`: a statement returned all it was asked for)."""
    limit = int(q.top_k)
    # A key is read twice while a build moves its row into its cluster, or a key was
    # written twice.
    nearest, more = nearest_unretired(rows, limit + CANDIDATE_SPARE_KEYS)
    found = _Found(q, namespaces)
    await found.read(nearest, ch)
    hits = found.nearest_first()
    if len(hits) < limit and (more or full):
        return None
    return hits


async def ivf_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient
) -> ClusteredPage:
    """The request's page over `namespaces`, read through their clusters: the top-K live
    chunks by cosine distance, then by key. No page when a statement failed or passed
    its time limit, or the page is short; the process then skips the clustered reads of
    those namespaces for `INDEX_SKIP_SECONDS`, and the caller scans them."""
    if not namespaces:
        return ClusteredPage([], {})
    try:
        page = await _ivf_whole_page(q, namespaces, ch)
    except Exception as e:  # noqa: BLE001 — a failed clustered read is answered by the scan
        log.warning(
            "ivf read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        page = ClusteredPage(None, {})
    if page.hits is None:
        for ns in namespaces:
            _skips.put((q.org, ns), vi.SKIP_FAILED)
        return ClusteredPage(None, {})
    return page._replace(hits=page.hits[: int(q.top_k)])


async def _copy_whole_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient, *, exact: bool
) -> list[search.ChunkHit] | None:
    """The live chunks among the nearest candidates of `namespaces`' copy, nearest
    first; None when the page is short of rows the copy still held."""
    # As many candidates as the keyed read takes: the copy's own statement leaves out
    # what is superseded, hidden or not the reader's, so the spare keys cover a key held
    # twice and what only the chunks say (an erasure's stamp before its copy delete).
    # More would only widen the shortlist ClickHouse rescores at full precision.
    count = int(q.top_k) + CANDIDATE_SPARE_KEYS
    rows = await copy_repo.candidates(
        q.org,
        namespaces,
        model=q.embedding_model,
        vector=q.query_vec,
        count=count,
        shared_only=q.shared_only,
        exact=exact,
        seconds=vi.SEARCH_READ_SECONDS,
        ch=ch,
    )
    return await _keyed_page(q, namespaces, rows, full=len(rows) >= count, ch=ch)


async def copy_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient, *, exact: bool
) -> list[search.ChunkHit] | None:
    """The request's page over `namespaces`, read through their copy, codes first or at
    full precision (`exact`): the top-K live chunks by cosine distance, then by key.
    None when a statement failed or the page is short; the process then skips those
    namespaces' copy reads for `INDEX_SKIP_SECONDS`, and the caller scans."""
    try:
        hits = await _copy_whole_page(q, namespaces, ch, exact=exact)
    except Exception as e:  # noqa: BLE001 — a failed copy read is answered by the scan
        log.warning(
            "copy read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        hits = None
    if hits is None:
        for ns in namespaces:
            _skips.put((q.org, ns), vi.SKIP_FAILED)
        return None
    return hits[: int(q.top_k)]
