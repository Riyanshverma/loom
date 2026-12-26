"""The vector search method of a (vector class, namespace, scope), as a reader resolves
it from the state rows.

A method is `exact` (a full-precision scan), `codes_first` (a scan of the Quantized
codes, rescored at full precision), `hnsw` (a graph index) or `ivf` (clustered codes).
A scope with no `method` row takes its class's default, a platform setting; a scope
with a row takes the row's method. Each class's state table holds no other class's
slots (`classes.CLASS_TABLES`), so the namespace-wide scope of every class keeps the
bare slot names the build reads and writes (`method`, `build`, ...); every other scope
is `<kind>/<class>/<scope>`, and the per-class kinds are `<kind>/<class>`. A scope can
hold `/` (a branch name), so a reader looks a slot name up whole; `scopes_of` alone cuts
one, after its kind and class, which hold none.

`method_for` reads every value a newer build may store and serves what this build can:

- a method this build does not serve for the class (`SERVED`: `ivf` is served for
  documents alone) reads as the class's scan method and names `method_not_served`; any
  other string reads as the scan and names `unknown_method`;
- a stored `brute_force`, the word `knowledge.vector_search_set` writes for a scan,
  reads as the class's scan method;
- a stored `default` is a cleared override: the class default, with no fallback to the
  namespace-wide row;
- a row the upgrade wrote (`state.SlotValues.by_upgrade`) reads as any other but for its
  source, `upgrade`: a namespace from before the staging build that keeps its scan
  (`server/knowledge/app/vector_index_upgrade.py`);
- `codes_first` on a table without a Quantized codec reads as `exact`;
- `hnsw` serves once its `build` row says `ready`, and the scan serves until then,
  unless the build keeps the graph it replaces serving until it moves its own parts in
  (`state.SlotValues.serving_graphs`). The memory scopes `private` and `shared` are
  partitions of one graph table that one build of the namespace fills, so both read the
  namespace-wide `build` row; so do a conversation's agent scopes (`agent:<agent>`),
  whose partitions one build of the namespace fills too. A scope whose `hnsw` is the
  class default has a build only once its graph is asked for
  (`state.SlotValues.graphs`): a document namespace's discovery queues it past the graph
  minimum, and a set of the class default over another method queues it at once. A
  memory or agent scope of the class default reads the namespace-wide graph once the
  namespace-wide `method` row says `hnsw`, whose build fills its partition
  (`_namespace_graph`). Until then the scan serves, and a document namespace reads phase
  `below_minimum`, or `queued` while the discovery's row lists it past the minimum with
  its back-fill unsettled (`state.SlotValues.waiting`) or its graph past the memory
  budget (`state.SlotValues.over_budget`). A mirror, a code store and a derived shadow
  get no such graph, and read `default_not_built` as any other scope does;
- `ivf` serves at the generation its `generation` row names, or, with none, as one
  cluster, a scan of the whole coded copy. Its phase is its `build` row's;
- a move of the documents namespace-wide scope to `exact`, `codes_first` or `ivf`
  keeps the method it moves from serving until the index build's check of it passes
  (`state.SlotValues.moves`): queued, verifying or failed, its `build` row names what
  serves, the graph it moves from only while the row keeps that graph's figures
  (`domain.kept_graph`, `state.SlotValues.serving_graphs`), the scan otherwise. A move
  of any other scope serves at once: no build checks it.

So a replica of this build returns correct results while a newer one moves a scope to a
method this build does not know. A writer of a slot this module names, or of a method
other than `hnsw` and `brute_force`, waits for `machines.fleet_at(ch,
METHOD_SLOTS_MIGRATION)`, so no replica that predates these readers serves beside it.

`switch` writes a scope's `method` row and the `queued` build row a change asks for
(`knowledge.vector_search_set`), after `plan` read what the change writes, the figures
of a graph a move away from it keeps serving among them; the only other writer of a
`method` row is the upgrade, for a namespace that holds none. A `queued` row is also
written by the build's discovery, which asks for the graph of a namespace past the graph
minimum (`server/knowledge/app/vector_index_discovery.py`), and by the index build, for
a build that waits for a slot and for a move whose row was lost (`build.requeue_move`).
`classes_present` and `scopes_of` are what the status reads to list a namespace's
classes and scopes.

Memory's write-time conflict check reads `method_for` to pick its candidate read, and
memory search's vector leg (`memory_vector_leg.plan_leg`) to pick its read of a scope.
The document read plan (`vector_index_read.plan`) reads the org's slots once and ranks
each namespace of a search by `method_from` over them. A build begins only for a
namespace whose graph is asked for (`state.indexed_namespaces`) or whose `method` row
says `ivf`, so both rank a scope whose `ivf` is the class default, or whose default
`hnsw` no build is asked for, by its scan.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Final, Literal, TypeGuard, get_args

from server.core.ch import own_write_reads
from server.core.naming import is_reserved_name
from server.core.repo_base import _CHClient, _default_client
from server.core.schema.vector_codec_ddl import CODED_TABLES
from server.core.vectors import codes_state
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state
from server.core.vectors.index.classes import (
    CLASS_TABLES,
    VECTOR_CLASSES,
    Method,
    VectorClass,
    scanned_columns,
)
from server.settings import settings

METHODS: Final[tuple[Method, ...]] = get_args(Method)
MethodPhase = Literal[
    "ready",
    "queued",
    "building",
    "verifying",
    "held",
    "failed",
    "backfilling",
    "clustering",
    "warming",
    "below_minimum",
]
SlotKind = Literal[
    "method",
    "build",
    "table",
    "generation",
    "copy",
    "fallback",
    "maintenance",
    "recentre",
    "upgrade",
    "discovery",
    "reset",
    "purge",
    "purge_due",
]

# The migration that adds `vector_class` to the state table: a writer of a slot this
# module names, or of a method other than `hnsw` and `brute_force`, waits for
# `machines.fleet_at(ch, METHOD_SLOTS_MIGRATION)`. tests/unit/test_vector_methods.py
# ties it to the file.
METHOD_SLOTS_MIGRATION: Final = 271

# What this build serves per class. A configured method outside it reads as the scan.
SERVED: Final[Mapping[VectorClass, frozenset[Method]]] = MappingProxyType(
    {
        **{c: frozenset({"exact", "codes_first", "hnsw"}) for c in VECTOR_CLASSES},
        "documents": frozenset({"exact", "codes_first", "hnsw", "ivf"}),
    }
)
# The memory scopes whose rows one graph table holds, a partition each: one build of the
# namespace fills both, under the namespace-wide `build` row.
_MEMORY_GRAPH_SCOPES: Final = frozenset({"private", "shared"})
# The memory scope of the chunk index, whose `build` and purge rows are its own
# (`IndexSpec.own_slots`).
MEMORY_CHUNK_SCOPE: Final = "chunks"
# The scopes whose graph indexes a base table other than their class's first.
_SCOPE_BASES: Final = {("memory", MEMORY_CHUNK_SCOPE): "loom.memory_chunks"}
# The prefix of a conversation's agent scope, whose partition one build of the namespace
# fills beside every other agent's (`classes.BaseSpec.agent_scoped`).
AGENT_SCOPE: Final = "agent:"
# The kinds a class holds one of, with no scope.
_CLASS_KINDS: Final = frozenset({"table", "copy", "upgrade", "discovery"})
# The slot kinds a scope of its own holds rows of.
_SCOPE_KINDS: Final[tuple[SlotKind, ...]] = ("method", "build")

Scan = Literal["exact", "codes_first"]
# Where a scope's configured method comes from: its class default, an admin's `method`
# row, or one the upgrade wrote for a namespace from before the staging build.
Source = Literal["default", "override", "upgrade"]
# A scope whose `hnsw` is the class default and whose graph no build is asked for: a
# document namespace below the graph minimum (`below_min_size`) or past it with its
# back-fill unsettled (`backfill_pending`) or its graph past the memory budget
# (`over_budget`), or any other scope (`default_not_built`), whose class default no build
# reads: a mirror's, a code store's or a derived shadow's whole namespace among them.
Reason = Literal[
    "method_not_served",
    "unknown_method",
    "not_built",
    "building",
    "moving",
    "failed",
    "state_unread",
    "below_min_size",
    "backfill_pending",
    "over_budget",
    "default_not_built",
]
# The reasons of a scope whose `hnsw` is the class default and whose graph no build is
# asked for (`_unasked`).
UNASKED: Final[frozenset[Reason]] = frozenset(
    {"below_min_size", "backfill_pending", "over_budget", "default_not_built"}
)
# The phase and the reason of a graph whose `build` row is not `ready`, by the row's
# value as the cached state reads it (`domain.slot_value`, which reads a row the release
# before this one failed for the index cache as `held`); any other value, or no row, is
# a graph still to build.
_NOT_READY: Final[Mapping[str, tuple[MethodPhase, Reason]]] = MappingProxyType(
    {
        vi.BUILDING: ("building", "building"),
        vi.HELD: ("held", "not_built"),
        vi.FAILED: ("failed", "failed"),
    }
)
_QUEUED: Final[tuple[MethodPhase, Reason]] = ("queued", "not_built")
# The phase and the reason of a move whose check has not passed (`state.SlotValues.moves`),
# by its `build` row's value: the method it moves from serves meanwhile.
_MOVE_PHASES: Final[Mapping[str, tuple[MethodPhase, Reason]]] = MappingProxyType(
    {
        vi.QUEUED: ("queued", "moving"),
        vi.VERIFYING: ("verifying", "moving"),
        vi.FAILED: ("failed", "failed"),
    }
)
# The phase of an `ivf` scope by its `build` row's value; any other value, or no row,
# is a build still to begin.
_IVF_PHASES: Final[Mapping[str, MethodPhase]] = MappingProxyType(
    {
        vi.QUEUED: "queued",
        vi.CLUSTERING: "clustering",
        vi.VERIFYING: "verifying",
        vi.READY: "ready",
        vi.FAILED: "failed",
    }
)


def slot(kind: SlotKind, cls: VectorClass, scope: str = "") -> str:
    """The slot name of (kind, class, scope). The namespace-wide scope keeps the bare
    names (`method`, `build`, `reset`, ...), in the class's own state table; every other
    scope is `<kind>/<class>/<scope>`; `table`, `copy`, `upgrade` and `discovery` are
    `<kind>/<class>`."""
    if kind in _CLASS_KINDS:
        return f"{kind}/{cls}"
    if not scope:
        return kind
    return scope_prefix(kind, cls) + scope


def scope_prefix(kind: SlotKind, cls: VectorClass) -> str:
    """What the slot name of a scope of (kind, class) begins with, the scope following
    it: `<kind>/<class>/`."""
    return f"{kind}/{cls}/"


# The namespace-wide rows of a document namespace's `ivf` method: the centroid
# generation its reads route by, its coded copy's fill and the band its copy rows take.
GENERATION_SLOT: Final = slot("generation", "documents")
COPY_SLOT: Final = slot("copy", "documents")
TABLE_SLOT: Final = slot("table", "documents")
# The upkeep of its clusters (counts and a split's plan), and the clusters whose rows a
# delete outside the clusters lease took (`vector_ivf_maintenance`, `vector_recentre`).
MAINTENANCE_SLOT: Final = slot("maintenance", "documents")
RECENTRE_SLOT: Final = slot("recentre", "documents")
# The namespace an org-level row is under: none.
ORG_WIDE: Final = ""
# The org's marker, an org-level row written once, that the upgrade has kept the document
# namespaces from before the staging build on their scan.
UPGRADE_SLOT: Final = slot("upgrade", "documents")
# The org's row of the build's discovery, written at most hourly: the namespaces it found
# past the graph minimum and did not queue, with their back-fill unsettled
# (`vi.WAITING`) or their graph past the memory budget (`vi.OVER_BUDGET`). The state
# reads take its name from `vi.DISCOVERY`, `slot("discovery", "documents")`.
DISCOVERY_SLOT: Final = vi.DISCOVERY
# The keys of the `generation` row's detail the namespace's next training reads: the
# first and last cluster id the copy's rows are filed under, and what capped their
# count. A user erasure that deletes the generation the row names keeps these alone.
FILED_IDS: Final = "ids"
CLUSTERS_CAPPED_BY: Final = "clusters_capped_by"
GENERATION_RETRAIN_KEYS: Final = (FILED_IDS, CLUSTERS_CAPPED_BY)


def scan_method(table: str, column: str = "embedding") -> Scan:
    """`codes_first` when the column carries a Quantized codec, from the last probe of
    the columns, or from `CODED_TABLES` before any probe; else `exact`."""
    coded = codes_state.is_coded(table, column)
    if coded is None:
        cols = CODED_TABLES.get(table.removeprefix("loom."))
        coded = cols is not None and column in cols[0]
    return "codes_first" if coded else "exact"


def class_scan(cls: VectorClass) -> Scan:
    """The scan method of the column the class's scans read (`scanned_columns`)."""
    return scan_method(*scanned_columns(cls)[0])


def class_default(cls: VectorClass) -> Method:
    """The class's default method, which `method_for` gives a scope with no `method` row.
    Read at call time: the seven settings are live."""
    match cls:
        case "documents":
            return settings.vector_method_default_documents
        case "memory":
            return settings.vector_method_default_memory
        case "code":
            return settings.vector_method_default_code
        case "conversations":
            return settings.vector_method_default_conversations
        case "entities":
            return settings.vector_method_default_entities
        case "tracker":
            return settings.vector_method_default_tracker
        case "other":
            return settings.vector_method_default_other
    raise ValueError(f"unknown vector class {cls!r}")


def _build_scope(cls: VectorClass, scope: str) -> str:
    """The scope whose `build` row says whether a scope's graph is ready: the
    namespace-wide one for a memory scope and for a conversation's agent scope, since
    one build of the namespace fills every such scope's partition; the scope's own for
    any other."""
    if cls == "memory" and scope in _MEMORY_GRAPH_SCOPES:
        return ""
    if cls == "conversations" and scope.startswith(AGENT_SCOPE):
        return ""
    return scope


def _known(word: str) -> TypeGuard[Method]:
    return word in METHODS


@dataclass(frozen=True)
class MethodState:
    """A scope's method as a reader resolves it."""

    cls: VectorClass
    scope: str
    # The method chosen: the scope's override, or the class default.
    configured: Method
    # The method reads use now.
    serving: Method
    phase: MethodPhase
    source: Source
    # Why `serving` differs from what the stored row asked for; None when it does not.
    reason: Reason | None
    # The graph table a scope serving `hnsw` reads; None otherwise.
    table: str | None = None
    # The centroid generation an `ivf` scope reads; 0 otherwise, and for an `ivf` scope
    # read as one cluster.
    generation: int = 0
    # The band base of the scope's coded copy rows; 0 for the shared buckets. The
    # cached state holds no slot's detail, so a reader takes an `ivf` scope's band with
    # its centroids (the `generation` row's detail), and this stays 0.
    band: int = 0
    # What serves a graph scope while its graph cannot.
    fallback: Literal["copy", "exact"] = "exact"

    def graph_skip(self) -> str | None:
        """Why a search names the scan for a scope whose method is `hnsw` and whose graph
        does not serve: `below_min_size` for a document namespace that follows the class
        default below the graph minimum, `building` for a graph that is asked for; None
        for one past the minimum that the discovery did not queue, and for any other
        scope whose class default no build reads."""
        if self.reason == "below_min_size":
            return vi.SKIP_BELOW_MIN
        if self.reason in UNASKED:
            return None
        return vi.SKIP_BUILDING


async def method_for(
    org: str, ns: str, cls: VectorClass, scope: str = "", *, spec: vi.IndexSpec
) -> MethodState:
    """The method of (class, namespace, scope) from the state rows of `spec`, the plane's
    spec whose state table holds the class's slots. An unreadable state serves the
    class's scan, which is always correct."""
    return method_from(await state.slot_values(spec, org), ns, cls, scope)


def method_from(
    values: state.SlotValues | None, ns: str, cls: VectorClass, scope: str = ""
) -> MethodState:
    """`method_for` over an org's slot values as `state.slot_values` read them, for a
    caller that resolves many namespaces from one read; None, an unread state, serves
    the class's scan."""
    scan = class_scan(cls)
    if values is None:
        return MethodState(
            cls,
            scope,
            configured=scan,
            serving=scan,
            phase="ready",
            source="default",
            reason="state_unread",
        )
    method_slot = (ns, slot("method", cls, scope))
    raw = values.get(method_slot, "")
    if scope and not raw:  # a scope with no row of its own takes the namespace-wide row
        method_slot = (ns, slot("method", cls))
        raw = values.get(method_slot, "")
    if raw == vi.DEFAULT:  # no override, and no namespace-wide fallback
        raw = ""
    source: Source = "default"
    if raw:  # an admin's choice, or the upgrade's
        source = "upgrade" if method_slot in values.by_upgrade else "override"
    method, reason = _configured(raw, cls)
    serving: Method = method
    phase: MethodPhase = "ready"
    # The `build` row that says whether the scope's method is ready (`_build_scope`): a
    # move and `ivf` are of documents scopes alone, whose own row it is.
    build_slot = (ns, slot("build", cls, _build_scope(cls, scope)))
    build = values.get(build_slot, "")
    move = values.moves.get(build_slot) if moves_checked(cls, scope) else None
    if method not in SERVED[cls]:
        serving, reason = scan, "method_not_served"
    elif move is not None and move.target == method:
        # The method moved from serves until the build's check of the move passes, a
        # graph only while the row keeps it: a row the release before this one wrote
        # names `hnsw` with no graph.
        phase, reason = _MOVE_PHASES.get(build, _MOVE_PHASES[vi.QUEUED])
        kept = move.serving != vi.HNSW or build_slot in values.serving_graphs
        serving = served(move.serving, cls) if kept else scan
    elif method == "hnsw":
        if source == "default" and not _default_graph(values, ns, cls, scope):
            # No build of the class default's graph is asked for: a `build` row is another
            # method's, or one the build turns `off`.
            serving, (phase, reason) = scan, _unasked(cls, scope, ns, values)
        elif build != vi.READY:
            phase, reason = _NOT_READY.get(build, _QUEUED)
            if build_slot in values.serving_graphs:
                reason = None  # the graph the build replaces serves until its swap
            else:
                serving = scan
    elif method == "ivf":
        phase = _IVF_PHASES.get(build, "queued")
    generation = (
        generation_of(values.get((ns, slot("generation", cls, scope)), ""))
        if serving == "ivf"
        else 0
    )
    return MethodState(
        cls,
        scope,
        configured=method,
        serving=serving,
        phase=phase,
        source=source,
        reason=reason,
        table=_graph_table(cls, scope) if serving == "hnsw" else None,
        generation=generation,
    )


def _graph_table(cls: VectorClass, scope: str) -> str:
    """The graph table a scope serving `hnsw` reads: that of the scope's base table
    (`_SCOPE_BASES`), else of the class's first."""
    tables = CLASS_TABLES[cls]
    base = _SCOPE_BASES.get((cls, scope), tables[0].base)
    return next(t.graph[0] for t in tables if t.base == base)


def configured(raw: str, cls: VectorClass) -> Method:
    """The method a stored `method` value, `raw`, configures for the class, as
    `method_from` reads it: the class default for none or `default`, the class's scan
    for `brute_force` or a word this release does not know, and `exact` for
    `codes_first` where the class's scan is `exact`."""
    return _configured("" if raw == vi.DEFAULT else raw, cls)[0]


def _configured(raw: str, cls: VectorClass) -> tuple[Method, Reason | None]:
    """`configured` of a value that is not `default`, and why it is not the stored one:
    `unknown_method` for a word this release does not know."""
    scan = class_scan(cls)
    stored = raw or class_default(cls)
    method: Method
    reason: Reason | None = None
    if stored == vi.BRUTE_FORCE:
        method = scan
    elif _known(stored):
        method = stored
    else:
        method, reason = scan, "unknown_method"
    if method == "codes_first" and scan == "exact":
        method = "exact"
    return method, reason


def moves_checked(cls: VectorClass, scope: str) -> bool:
    """Whether the index build checks a move of (class, scope) to a scan or to clusters
    before searches take it: the documents namespace-wide scope's, whose `build` row
    the document index build reads. A move of any other scope serves at once."""
    return cls == "documents" and not scope


def served(word: str, cls: VectorClass) -> Method:
    """The method a stored word serves for the class: the method it configures
    (`_configured`), or the class's scan for one this build does not serve."""
    method = _configured(word, cls)[0]
    return method if method in SERVED[cls] else class_scan(cls)


def _default_graph(values: state.SlotValues, ns: str, cls: VectorClass, scope: str) -> bool:
    """Whether a scope whose `hnsw` is the class default reads a graph whose build is
    asked for: the documents whole-namespace scope's own (`builds_default`) once the
    discovery or a set of the class default asked for it, or the namespace's graph that
    fills the scope's partition (`_namespace_graph`)."""
    if builds_default(cls, scope, vi.HNSW):
        return ns in values.graphs
    return _namespace_graph(values, ns, cls, scope)


def _namespace_graph(values: state.SlotValues, ns: str, cls: VectorClass, scope: str) -> bool:
    """Whether a scope whose partition one build of the namespace fills (`_build_scope`)
    has that build asked for: the namespace-wide `method` row says `hnsw`."""
    return (
        bool(scope)
        and not _build_scope(cls, scope)
        and values.get((ns, slot("method", cls)), "") == vi.HNSW
    )


def _unasked(
    cls: VectorClass, scope: str, ns: str, values: state.SlotValues
) -> tuple[MethodPhase, Reason]:
    """The phase and reason of a scope whose `hnsw` is the class default and whose graph
    no build is asked for: a document namespace waits for the graph minimum, or with the
    discovery's row listing it past the minimum for its back-fill or for room in the
    memory budget; any other scope has no build that the default begins
    (`builds_default`), and neither has a mirror, a code store or a derived shadow, which
    the build's discovery leaves out whatever its size and a set of a graph refuses."""
    if not builds_default(cls, scope, vi.HNSW) or is_reserved_name(ns):
        return "queued", "default_not_built"
    if ns in values.waiting:
        return "queued", "backfill_pending"
    if ns in values.over_budget:
        return "queued", "over_budget"
    return "below_minimum", "below_min_size"


def builds_default(cls: VectorClass, scope: str, method: Method) -> bool:
    """Whether a scope whose class default is `method` has that default's graph built: the
    documents class's whole-namespace scope with `hnsw`, which the build's discovery
    queues past the graph minimum and a set of the class default over another method
    queues at once. No other scope's class default is built."""
    return cls == "documents" and not scope and method == vi.HNSW


def generation_value(generation: int, token: str) -> str:
    """The value of a `generation` row that names `generation`: its number, `:`, and a
    token of the serve that wrote it. An erased namespace numbers its generations from 1
    again, and the token keeps a reader that loaded the generation before the erasure
    from taking it for the new one."""
    return f"{generation}:{token}"


def generation_of(value: str) -> int:
    """The centroid generation a `generation` row's value names (`generation_value`); 0
    (the copy read as one cluster) for none or a value that is not one."""
    number = value.partition(":")[0]
    return int(number) if number.isdigit() else 0


def _present_sql() -> str:
    """One existence read of every class's base tables in a namespace: a row per class
    with a row of any of its tables, each table read on its `(org, namespace)` key
    prefix with `LIMIT 1`. Table names come from `CLASS_TABLES`, never from a request."""
    return " UNION ALL ".join(
        f"SELECT '{cls}' AS c FROM (SELECT 1 FROM {t.base} "
        "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1)"
        for cls in VECTOR_CLASSES
        for t in CLASS_TABLES[cls]
    )


PRESENT: Final = _present_sql()


async def classes_present(
    org: str, ns: str, *, ch: _CHClient | None = None
) -> frozenset[VectorClass]:
    """The classes the namespace holds rows of. Raises when unread."""
    rows = await (ch or _default_client()).query_all(PRESENT, params={"org": org, "ns": ns})
    held = {r["c"] for r in rows}
    return frozenset(c for c in VECTOR_CLASSES if c in held)


async def scopes_of(
    org: str, ns: str, classes: Collection[VectorClass], *, spec: vi.IndexSpec
) -> dict[VectorClass, set[str]]:
    """The scopes of each of `classes`, whose slots the state of `spec` holds, that hold
    a `method` or `build` row in `ns`, from one walk of the namespace's slots in the
    read `method_for` keeps; none when the state cannot be read. The namespace-wide
    scope's slot is `slot(kind, cls)`; another scope's is `<kind>/<class>/` followed by
    the scope. A kind and a class hold no `/`, so that prefix ends at the name's second
    `/`, and the scope, which may hold one, is the rest."""
    found: dict[VectorClass, set[str]] = {cls: set() for cls in classes}
    whole = {slot(kind, cls): cls for cls in classes for kind in _SCOPE_KINDS}
    prefixes = {scope_prefix(kind, cls): cls for cls in classes for kind in _SCOPE_KINDS}
    for name, value in ((await state.namespace_slots(spec, org, ns)) or {}).items():
        if not value:
            continue
        if (cls := whole.get(name)) is not None:
            found[cls].add("")
            continue
        cut = name.find("/", name.find("/") + 1) + 1  # 0 for a name with no second `/`
        if cut and cut < len(name) and (cls := prefixes.get(name[:cut])) is not None:
            found[cls].add(name[cut:])
    return found


@dataclass(frozen=True)
class Switch:
    """What setting (class, namespace, scope) to a method writes, from the state read
    when it was planned."""

    cls: VectorClass
    scope: str
    # The method set, served as `exact` where the class's scan is.
    method: Method
    # The scope's method before the change.
    current: MethodState
    # What the `method` row holds before the change, and after it: the method, or the
    # word `default` for a cleared override.
    stored: str
    value: str
    # What a move away from the graph that serves keeps of it in the queued row, so the
    # graph serves until the move's check passes (`domain.kept_graph`); none otherwise.
    kept: Mapping[str, Any] = field(default_factory=dict)
    # Whether a cleared override of a class default `hnsw` leaves the scope on the graph
    # the namespace-wide `hnsw` row asks for, whose one build fills its partition
    # (`_namespace_graph`).
    namespace_graph: bool = False

    @property
    def builds(self) -> bool:
        """Whether a build is queued: the method changes, a failed build of it is begun
        again, or the row newly names a graph or clusters; for a cleared override, never
        where it leaves the scope on its class's scan (`unbuilt_default`) or on the graph
        the namespace's build already fills (`namespace_graph`). A build reads the row as
        written, so the queued row is what keeps it from stamping a `ready` row an
        earlier build left, which vouches for none of the rows written meanwhile. An
        `hnsw` row over the class default's graph, its build asked for, queues none: the
        build reads the namespace as asking for that graph either way (`vi.asks_graph`),
        and goes on."""
        if self.unbuilt_default or self.namespace_graph:
            return False
        newly = (
            self.value in (vi.HNSW, vi.IVF)
            and self.value != self.stored
            and not (self.value == vi.HNSW and self._default_graph_asked)
        )
        return self.method != self.current.configured or self.current.phase == "failed" or newly

    @property
    def unbuilt_default(self) -> bool:
        """Whether a cleared override leaves the scope on its class's scan with no build:
        its class default is a graph no build reads for the scope (`builds_default`) and
        no build of the namespace fills (`namespace_graph`), or the documents default's
        graph, which the scope already follows with none asked for (`UNASKED`): the
        build's discovery asks for it past the graph minimum, below which a scan is as
        fast, of any namespace but a mirror, a code store or a derived shadow. A clear to
        a default of another method queues its build as a set of that method does."""
        return (
            self.value == vi.DEFAULT
            and self.method == vi.HNSW
            and not self.namespace_graph
            and (
                not builds_default(self.cls, self.scope, self.method)
                or self.current.reason in UNASKED
            )
        )

    @property
    def asks_default_graph(self) -> bool:
        """Whether a cleared override leaves the class default's graph asked for: on the
        documents class's whole-namespace scope whose class default is `hnsw`
        (`builds_default`), it queues that graph (`asks_index`) or keeps the graph an
        `hnsw` override asked for, whose build row names `hnsw` (`vi.asks_graph`); never
        where it leaves the scope on its scan (`unbuilt_default`)."""
        return (
            self.value == vi.DEFAULT
            and builds_default(self.cls, self.scope, self.method)
            and not self.unbuilt_default
        )

    @property
    def default_graph_gated(self) -> bool:
        """Whether the change waits for every live process to run
        `vi.DEFAULT_GRAPH_MIGRATION`, below which a process reads a graph asked for with
        no `hnsw` method row as none and copies no index row into it: the change leaves
        such a graph asked for (`asks_default_graph`), or sets another method over one
        (`_default_graph_asked`). From that `method` row on, a search and the build wait
        out only the beat below the index's migration for the graph, or for the one a
        move keeps serving (`vi.IndexState.below_ms`), which would then miss the chunks
        such a process wrote."""
        return self.asks_default_graph or self._default_graph_asked

    @property
    def _default_graph_asked(self) -> bool:
        """Whether the scope follows its class default, `hnsw`, a graph whose build is
        asked for (`method_from`)."""
        current = self.current
        return (
            current.source == "default"
            and current.configured == vi.HNSW
            and builds_default(self.cls, self.scope, vi.HNSW)
            and current.reason not in UNASKED
        )

    @property
    def asks_index(self) -> bool:
        """Whether the change queues the build of a graph or clusters: a build is queued
        (`builds`) for a row that names `hnsw` or `ivf`, or for a cleared override of a
        class default `hnsw` that the build builds (`unbuilt_default`). A cleared
        override of any other default queues no graph or clusters: no build reads the
        word `default` as clusters."""
        if not self.builds:
            return False
        if self.value == vi.DEFAULT:
            return self.method == vi.HNSW
        return self.value in (vi.HNSW, vi.IVF)

    @property
    def writes_method(self) -> bool:
        """Whether the `method` row is written: the value it stores changes, or an admin
        sets the method the upgrade's row holds, which makes the choice theirs."""
        return self.value != self.stored or self.current.source == "upgrade"

    @property
    def moves(self) -> bool:
        """Whether the queued build is a move to a scan or to clusters whose check the
        index build runs before searches take it, the method serving now serving until
        then (`domain.move_of`)."""
        return (
            self.builds
            and self.method in vi.MOVE_TARGETS
            and self.current.serving != self.method
            and moves_checked(self.cls, self.scope)
        )

    @property
    def changed(self) -> bool:
        return self.builds or self.writes_method


async def plan(
    org: str,
    ns: str,
    cls: VectorClass,
    scope: str,
    method: Method,
    *,
    clear: bool,
    spec: vi.IndexSpec,
) -> Switch:
    """What setting (class, namespace, scope) to `method` writes, or with `clear`
    clearing its override: the `method` row then holds the word `default`, which
    `method_for` reads as the class default (`method`), a later change of it included.
    The state is read now, with sequential consistency, so a row another replica wrote
    a moment ago, a set's own included, is in it; one that cannot be read raises the
    store's error (`state.fresh_slot_values`). A move away from the graph that serves
    reads the graph's `build` row now too, for what it keeps of it."""
    values = await state.fresh_slot_values(spec, org)
    current = method_from(values, ns, cls, scope)
    effective: Method = (
        "exact" if method == "codes_first" and class_scan(cls) == "exact" else method
    )
    stored = values.get((ns, slot("method", cls, scope)), "")
    value = vi.DEFAULT if clear else method
    shared = clear and effective == vi.HNSW and _namespace_graph(values, ns, cls, scope)
    change = Switch(cls, scope, effective, current, stored, value, namespace_graph=shared)
    if not (change.moves and current.serving == vi.HNSW):
        return change
    with own_write_reads():
        held = await state.build_state(spec, org, ns)
    return replace(change, kept=vi.kept_graph(held))


async def switch(org: str, ns: str, change: Switch, *, spec: vi.IndexSpec, actor: str) -> bool:
    """Write `change`: first a `queued` build row naming the method and the one reads
    use until it is built, when a build is queued (`Switch.builds`); then the `method`
    row, when the value it stores changes or an admin adopts the upgrade's
    (`Switch.writes_method`). The build row goes first, so no pass finds the new method
    without a build that keeps the old one serving. A move to a scan or to clusters
    (`Switch.moves`) is checked by the index build before searches take it: its row says
    when it began and keeps the graph it moves from serving (`Switch.kept`). A queued
    graph of the namespace-wide scope, which the index build reads, writes a reset before
    both: a pass that read the graph `ready` before the change may still stamp it `ready`
    over the queued row, and that row then names an older reset, which vouches for
    nothing. For a cleared override (`Switch.asks_index`) the reset and the queued row
    are what ask for the class default's graph (`vi.asks_graph`). Whether a row was
    written. Its caller waits for `METHOD_SLOTS_MIGRATION` first."""
    try:
        await _write(org, ns, change, spec=spec, actor=actor)
    finally:
        # Each row is live once written: a write that raised after another leaves the
        # cached state as stale as one that succeeded.
        state.forget(spec, org)
    return change.changed


async def _write(org: str, ns: str, change: Switch, *, spec: vi.IndexSpec, actor: str) -> None:
    cls, scope = change.cls, change.scope
    method_slot, build_slot = slot("method", cls, scope), slot("build", cls, scope)
    if change.builds:
        body: Mapping[str, Any] = {"method": change.method, "serving": change.current.serving}
        stamp: tuple[str, ...] = (vi.QUEUED_AT,)
        if change.moves:
            body, stamp = vi.move_row(change.method, change.current.serving, change.kept)
        detail = json.dumps(body)
        # A fill statement may still commit: the drop that begins the build waits it out.
        keep = (vi.FILL_STARTED_AT,)
        if build_slot == vi.BUILD:
            if change.method == vi.HNSW and change.asks_index:
                await state.request_reset(spec, org, [ns], vi.RESET_SET, actor=actor)
            await state.write_build(
                spec, org, ns, vi.QUEUED, detail=detail, keep=keep, stamp=stamp, actor=actor
            )
        else:
            await state.write_slot(
                spec,
                org,
                ns,
                build_slot,
                vi.QUEUED,
                detail=detail,
                keep=keep,
                stamp=stamp,
                actor=actor,
            )
    if change.writes_method:
        if method_slot == vi.METHOD:
            await state.write_method(spec, org, ns, change.value, actor=actor)
        else:
            await state.write_slot(
                spec, org, ns, method_slot, change.value, detail="{}", actor=actor
            )
