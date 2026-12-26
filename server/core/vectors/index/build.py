"""The build of a namespace's vector index: what one pass decides and does, for any
source table. A plane hands it a `Plane`: its `IndexSpec`, its `IndexStore` (the
statements on its source and index tables), its `BuildHooks` (the erasure steps, the
embedder's model and the worker's pass context, none of which core may import) and its
own rules: the batch size, the spare keys of a search, its key and its dead-row bound.

Writes keep an index complete from the moment a namespace's graph is asked for: its
method row says `hnsw`, or it holds no override and a set of the class default or the
build's discovery queued the graph with a reset (`domain.asks_graph`). Each row the
build writes for it names `hnsw`, so a namespace with no override keeps asking for its
graph through the build, which builds it only while its class default is `hnsw`. The
build copies what was there before into the plane's staging table, waits for its
merges, has ClickHouse build its graphs there, checks them on the namespace's own
vectors, and only then moves its parts into the index table, copies what writes put in
meanwhile, and calls the index ready. It drops the partitions when the index is turned
off, erased or stale. It is the only writer of the `build` slot, and a `ready` row it
wrote in the last ten minutes is the one thing that says an index is whole: a pass
that cannot read the fleet, the state or the parts writes none. The row says so of the
reset, the model and the width it names (`IndexState.names`), so a reset written
beside it, before or after, leaves a row that vouches for nothing.

Every decision is made from rows: the state table, the `build` row's `detail` (the
phase, the cursor, the counts) and the state store's own clock, which computes every
age. Nothing is kept between passes, so another process continues a build where the row
says it is. Two passes that overlap are harmless: the fill copies only rows the index
lacks, a partition drop of an empty partition does nothing, a row two fills both
inserted fails the uniqueness check, which starts the build again, and a swap that
finds the build row moved on by the other pass, which may have moved the staging
table's partitions in and dropped them, moves and drops nothing. A pass that was
stopped, or whose process no longer holds a fresh lease, writes and drops nothing more.

A namespace's turn, by its `build` row:

- none, `off`, `queued`, or one that names another reset, model or width: begin. A
  build that begins with no partitions to drop (no row, `off` or `queued`) begins
  only in a free build slot (`budget.Flights`); without one it writes `queued`, once,
  and the oldest queued build takes the next free slot. Any other begins at once: a
  `building` row holds its slot already, and the partitions of a held, failed or ready
  index hold copies that writers made, which the build drops. The build writes
  `building`, waits in later turns until no search still reads the index under the
  state it held and no earlier fill statement can still commit, and drops the
  namespace's partitions: of the staging table, and of the index table unless the
  graph of the build it replaces keeps serving (a worn, expired or unstamped index:
  then only the index table's partitions of other models). Then, by the `phase` of
  its detail:
  - `fill`: it copies the live rows into the staging table in batches along the
    store's cursor;
  - `merge`: it waits until the staging table holds one part a partition, or until
    the part count has not fallen for `MERGE_SETTLE_SECONDS`, then admits the graphs
    by their modelled loaded bytes within the memory budget and the org's share of it
    (`budget.Room`), beside the graph of the build it replaces when that one keeps
    serving. A build past the budget or the share writes `held`, keeps its staging
    rows and asks ClickHouse for no graph;
  - `materialize`: it asks ClickHouse to build the staging table's graphs, one
    mutation a partition, counts the mutations it sent, and waits until every part
    holds its graph. A partition whose parts lack theirs with none of its mutations
    under way is asked again; a mutation that was killed, which ClickHouse flags or
    drops from its list, or whose attempt still fails `MATERIALIZE_FAIL_SECONDS` after
    it was created, fails the build;
  - `verify`: the first check loads the graphs once and keeps the cache's growth in
    place of the model when the two agree (`budget.observe`), then measures recall on
    the staging table against the exact scan;
  - `replace`: it turns searches from the graph of the build it replaces to the
    scan and waits until no search still reads that graph; then, with the state still
    asking for the build and the staging table still holding every partition the check
    passed, it moves the staging table's parts into the index table
    (`REPLACE PARTITION`) and drops the index table's partitions the staging table had
    none for. A staging table that lost a checked partition with no swap, as a
    retention TTL can empty one, sends the build back to `fill`;
  - `catch_up`: once every write that began before the swap has ended, it copies
    into the index table what writes put in meanwhile, walking until a walk copies
    nothing, counts every key once, and writes `ready`.
  Searches read the graph of the build it replaces until the `replace` phase, or
  until the build is an audit period old if that comes first: no pass audits that
  graph meanwhile. Each pass reads its parts into the figures the row keeps of it.
  Searches read the scan from then until `ready`.
- `held`: the checks again, in a pass that has time for them: the room other indexes
  take can come back. A held build that fits takes a free build slot and resumes the
  phase it was held in, asking for its graphs or checking their recall, and stays held
  while no slot is free. A row that a build of the release before this one wrote as
  failed for the index cache is read as held. The graph of the build it replaces keeps
  serving for an audit period from the build's start, as for any build.
- `ready`: verify. A process below the migration that beat since the stamp starts
  the build again once it is gone; so does one below `vi.DEFAULT_GRAPH_MIGRATION` for
  a graph asked for with no `hnsw` method row, which such a process reads as none
  (`Pass.below_ms`). A stamp older than ten minutes goes back to the catch-up walk
  before the row says `ready` again. In a namespace whose rows expire, a build that
  began while a process below the plane's `stamped_migration` was live starts again
  once none is (`unstamped`), its graph serving: its rows may hold the time of their
  copy, not of their source row. Otherwise the pass reads the parts,
  runs one candidate read on every replica unless the pass is out of time, which
  loads the graphs there and records which replicas hold them (`warm`), and writes
  the row again with the graphs' loaded bytes; an index whose graphs grew past the
  budget keeps serving, and only new builds are held. Hourly it also audits: a purge
  request newer than the build's start, or a windowed one whose `due_at` has passed,
  begins the build again, rows the index lacks are copied and counted, rows a TTL
  merge was due to remove (`expired`) start the build again once the parts the build
  moved in had a TTL merge period and an audit period, and so do dead rows past the
  plane's bound.
- `failed`: for the recall check or the graphs' mutation, nothing, until a newer reset,
  but vouch for a graph that still serves, for an audit period from the build's start:
  no pass audits that graph meanwhile, so searches then turn to the scan. A purge
  request newer than the build's start, or a windowed one whose `due_at` has passed,
  begins the build again once the build is an audit period old; so it does a held
  build's.

No build begins or moves on while a process below the staging table's migration is
live (`waiting_fleet`): such a process builds in place. Ready indexes are still
vouched for, audited and caught up, but their audits begin no build: a purge request
waits for the gate, and a worn or expired index is built again at its first audit
after it. A `building` or `held` row such a process wrote begins again through the
staging table once none is live.

Each change of a build's phase is logged at info, with the rows and the staging parts
the row records.

A reset whose partition drop is still to come belongs to an erasure: the build waits
for the erasure's second reset.

A namespace whose method row holds a scan (`brute_force`, `exact` or `codes_first`) is
taken to `off`: its partitions are dropped once every writer and every search has read
the row. One with no override (no method row, or a cleared one, `default`) whose build
row is neither `off` nor a move's and whose graph the build does not build, because none
is asked for, its class default is no longer `hnsw`, or a process below
`vi.DEFAULT_GRAPH_MIGRATION` is live, which reads such a graph as none, turns it
off and writes no index row for it, is taken to `off` as `disable` takes it. On the
plane whose pass checks moves (`methods.moves_checked`: the documents namespace-wide
scope), a move to `exact`, `codes_first` or `ivf` (`IndexState.move`) is taken there
only once that pass checked its recall (`Plane.after_pass`) and wrote it `ready`, from
that row (`end_move`): until then its `build` row keeps the graph it moves from serving,
and that graph's turn vouches for it as for a build's (`_keep_serving`), for an audit
period from the move's start. A failed move's partitions are dropped once its graph
stopped serving, and its row stays `failed`. A move whose row a graph turn that read the
state before the set wrote over is queued again from the `method` row, the scan serving
until its check passes (`lost_move`). An `ivf` row is otherwise not turned off: its
build owns the `build` row, and begins only from none, `off` or its own. Every other
plane turns a method row that asks for no graph `off` whatever its `build` row says.

With every index turned off for the deployment (`budget.switched_off`: the memory
budget is 0) no namespace takes one of those turns. Each whose graph is asked for is
taken to `off` instead (`disable`): a `building` row first, then the partition drop
once no search and no write that began before that row can still run. Turned on
again, the build begins from `off`; a namespace with no override begins once a set or
the discovery asks for its graph again.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from server.core import governance_journal, instances, org_registry
from server.core.ch import get_client, own_write_reads, write_limit_s
from server.core.ch_errors import retry_may_pass, timed_out
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.table_settings import table_setting
from server.core.vectors.index import budget, methods, staging, warm
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VectorClass, graph_class
from server.core.vectors.index.domain import IndexSpec, IndexState
from server.settings import settings

log = logging.getLogger(__name__)

# No batch, check or audit starts after this long in a pass.
# not a setting: the work a pass starts is bounded by it.
PASS_BUDGET_SECONDS = 100.0
# The worker's interval, as its registry row names it.
# not a setting: the pass deadline is derived from it.
PASS_INTERVAL_SECONDS = 60.0
# How long a plane's work before the build in the same pass is planned to run: the
# document discovery's org turns (`server/knowledge/app/vector_index_discovery.py`), the
# last one begun within its budget and its chunk count run to that count's time limit.
# Only the count is bounded: a large org's turn runs its other statements under the
# store's timeouts and can take longer, and so can the upgrade's turns, which each org
# takes once and which are left out.
# not a setting: the discovery's budget is derived from it.
BEFORE_BUILD_SECONDS = 50.0
# How far back a pass reads the cache misses of ops reads: from about the start of the
# pass before it, the work planned before its build included. A miss two passes read
# marks its replica cold twice, and each pass warms the graphs again.
EVICTED_SECONDS = int(PASS_INTERVAL_SECONDS + BEFORE_BUILD_SECONDS + PASS_BUDGET_SECONDS)
# A ready index is stamped by one pass and read at the start of the next, when its
# stamp is as old as that pass was long plus the interval. The deadline keeps that
# inside the stamp's freshness, with the longest statement a turn may start to spare.
MAX_PASS_SECONDS = vi.STAMP_FRESH_SECONDS - PASS_INTERVAL_SECONDS - vi.FILL_TIME_LIMIT_SECONDS
_CURSOR = "cursor"
# The rows the walks copied since the build began or the index was last audited.
_INSERTED = "inserted"
# The sums of the counts of the ranges a walk has passed, and what a recall check that
# a pass's budget cut kept: the sampled keys still to search and what the others found.
_COUNTED = "counted"
_RECALL = "recall"
# The copied count a catch-up walk began with: the walk copied rows when the count has
# moved on since, whichever passes walked it.
_WALK_FROM = "walk_from"
# What a held row must already say for a pass that holds the build again to write
# nothing: the setting and the graphs' figure, with how it was counted.
_HELD_KEYS = (vi.LIMIT, vi.GRAPH_BYTES, vi.LOADED_BY)
# The part count of the staging table the merge phase last read.
_STAGED_PARTS = "staged_parts"
# The staging partitions whose graphs passed the recall check: the swap moves them in
# only while the staging table holds every one of them.
_CHECKED_PARTITIONS = "checked_partitions"
# The staging partitions whose graphs the build asked for and has not seen built, each
# with the ids of its mutations listed, all done, when it asked: the ask's own mutation
# is listed beside them. ClickHouse drops a killed mutation from its list on a MergeTree
# table, so an asked partition that lists none but those lost its mutation to a kill. A
# partition seen with every graph built leaves the map: ClickHouse also drops a
# finished mutation from the list in time (`finished_mutations_to_keep`).
_ASKED = "asked"
# ClickHouse's clock right before the build dropped its staging partitions
# (`staging.clock`): the graphs' mutations it reads are the ones created since, on the
# clock that stamps them whichever store holds the state. An earlier build's mutations
# of the same partitions came before it.
_MUTATIONS_SINCE = "mutations_since"
# The `build` rows whose partitions may hold index rows: a build begun from one drops
# them, and one begun from any other value has none to drop.
_HOLDS_PARTITIONS = (vi.BUILDING, vi.HELD, vi.READY, vi.FAILED)
# The method row values a graph is dropped for: a scan.
_TURNED_OFF: Final = frozenset({vi.BRUTE_FORCE, vi.EXACT, vi.CODES_FIRST})
# Why the build began (`_Turn.begin`), as `loom.vector_index.builds` counts it: the
# audit row of its first ready graph names it.
_BEGAN = "began"
# What a build in progress keeps in the `detail` and a `ready` row does not hold.
_PROGRESS_KEYS = (
    "phase",
    _BEGAN,
    _CURSOR,
    _INSERTED,
    _COUNTED,
    _WALK_FROM,
    _STAGED_PARTS,
    _CHECKED_PARTITIONS,
    _ASKED,
    _MUTATIONS_SINCE,
    vi.STAGING,
    vi.GRAPH,
)
# What a turn answers while a process below the staging table's migration is live.
WAITING_FLEET = "waiting_fleet"
# What the turn of a move to a scan or to clusters answers while it keeps the graph it
# moves from serving (`_keep_serving`), and once a failed move's partitions are dropped
# (`end_move`).
MOVING = "moving"
DROPPED = "dropped"
# What a pass answers for a move whose lost `build` row it queued again (`requeue_move`).
REQUEUED = "requeued"
# Why a build begins whose ready graph keeps serving until it moves its own parts in:
# each row of that graph is a source row's copy, and the keyed read drops a candidate
# whose source row is gone, a dead row's or one a TTL merge removed.
_KEEPS_GRAPH = frozenset({vi.BEGAN_WORN, vi.BEGAN_EXPIRED, vi.BEGAN_UNSTAMPED})
# The audit events of a build: it moved searches to its graph, or it failed.
METHOD_SERVING_EVENT = "vector_index.method_serving"
BUILD_FAILED_EVENT = "vector_index.build_failed"

# A source row's key in a namespace's index, as the store gives it. The build passes
# keys back to the store and compares them; it reads nothing inside one.
Key = Any


class IndexStore(Protocol):
    """The statements the build sends on a plane's source and index tables. A walk
    moves along the store's cursor, a string the store orders rows by. A statement that
    reads either the index table or its staging table takes `staged`; one that reads
    only the staging table, which the recall check scores, is named for it. In a
    namespace whose rows expire `days` after their `created_at`, a walk's statements
    take `days`, and its counts the time a TTL merge may take to remove a row too
    (`grace_s`). The staging statements every plane shares are core's (`staging`)."""

    async def batch_end(
        self, org: str, namespace: str, *, model: str, after: str, rows: int
    ) -> tuple[str, bool]: ...

    async def missing(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        after: str,
        upto: str,
        staged: bool = ...,
        days: int = ...,
    ) -> int: ...

    async def fill(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        after: str,
        upto: str,
        rows: int,
        staged: bool = ...,
        days: int = ...,
    ) -> None: ...

    async def counts(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        after: str,
        upto: str | None,
        days: int = ...,
        grace_s: int = ...,
    ) -> dict[str, int]: ...

    async def parts(self, org: str, namespace: str, *, model: str) -> dict[str, Any]: ...

    async def partition_ids(
        self, org: str, namespace: str, *, model: str, staged: bool = ...
    ) -> list[str]: ...

    async def stored_key(
        self, org: str, namespace: str, *, model: str, staged: bool = ...
    ) -> Key | None: ...

    async def staging_sample(
        self, org: str, namespace: str, *, model: str, vectors: int
    ) -> list[Key]: ...

    async def staging_held_keys(
        self, org: str, namespace: str, *, model: str, keys: Sequence[Key]
    ) -> int: ...

    async def staging_nearest_keys(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
        keys: int,
    ) -> dict[Key, float]: ...

    async def staging_exact_neighbours(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        of: Key,
        count: int,
    ) -> dict[Key, float]: ...

    async def warm(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
    ) -> dict[str, float]: ...

    async def indexed(self) -> dict[tuple[str, str], bool]: ...

    async def staging_load_probe(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
    ) -> str: ...


class AuditHook(Protocol):
    """One audit row, as `server.observability.audit.emit` writes it; never raises."""

    async def __call__(
        self, event_type: str, *, org: str, namespace: str, actor: str, subject: dict[str, Any]
    ) -> object: ...


@dataclass(frozen=True)
class BuildHooks:
    """The plane's own steps, which core reaches only through these callables."""

    # The erasure step's partition drop of a namespace, in the index table and its
    # staging table, and its delete of a `build` row that has no `method` row beside it.
    drop: Callable[[str, str], Awaitable[object]]
    delete_build_row: Callable[[str, str], Awaitable[None]]
    # The erasure step's drop of the namespace's partitions of one table (the index
    # table or its staging table) but those whose id the collection names.
    drop_partitions: Callable[[str, str, str, Collection[str]], Awaitable[object]]
    # One audit row of the build's, written under the spec's actor.
    audit: AuditHook
    # The serving embedder's model name.
    model: Callable[[], str]
    # The days after `created_at` a row of a table expires in each of the namespaces
    # (org, namespace), as the table's TTL decides it, in one read; 0: never.
    expiry_days: Callable[[str, Collection[tuple[str, str]]], Awaitable[dict[tuple[str, str], int]]]
    # The worker's pass context.
    check_stop: Callable[[], None]
    note_failure: Callable[[BaseException, str], None]
    resume_cursor: Callable[[], str]
    set_cursor: Callable[[str], None]


# The builds in flight of a pass as its turns left them, read when first asked for: a
# pass whose later builds have nothing to begin reads no other index's state.
PassFlights = Callable[[], Awaitable[budget.Flights]]


@dataclass(frozen=True)
class AfterPass:
    """What a pass read and left for the plane's other builds (`Plane.after_pass`)."""

    states: Sequence[IndexState]
    # When the pass began (`time.monotonic()`): the other builds share its budget.
    started: float
    # The orgs that take no work (`org_registry.work_refused`).
    refused: list[str] | None
    # The builds in flight of every index, with those the pass's turns began: one object
    # for every later build, read at the first call when the pass read none, having no
    # namespace whose method is `hnsw`.
    flights: PassFlights


@dataclass(frozen=True)
class Plane:
    """One plane's index, as the build takes it."""

    spec: IndexSpec
    store: IndexStore
    hooks: BuildHooks
    # The rows one fill statement copies, about.
    batch_rows: int
    # The keys a reader of the candidates takes beyond its page.
    spare_keys: int
    # A key as a `build` row's `detail` holds it, read back.
    parse_key: Callable[[Any], Key]
    # Whether the index is to be built again from an empty partition, from the counts
    # of the last walk (`COUNT_NAMES`): a key held twice, or dead rows past the
    # plane's bound.
    worn: Callable[[dict[str, int], IndexState], bool]
    # Every index of the deployment: their graphs share ClickHouse's index cache, so
    # the memory budget counts them all, and their builds share the build slots.
    indexes: tuple[IndexSpec, ...]
    # The plane's other builds over the same state read, run after the `hnsw` turns in
    # what is left of the pass's budget. Their outcomes join the pass's, each named
    # `<method>.<outcome>`.
    after_pass: Callable[[AfterPass], Awaitable[dict[str, int]]] | None = None
    # Whether searches read the index's graphs, once every replica holds them: only then
    # does a pass report the graphs it left cold (`warm.record_cold`), which the alert
    # on cold indexes reads.
    searched: bool = False
    # The leg a key's row is of, for an index that holds the vectors of more than one
    # column: the recall check scores each leg apart. '' for an index of one.
    leg_of: Callable[[Key], str] = lambda _key: ""


@dataclass
class Pass:
    """What one pass read once, for every namespace's turn."""

    plane: Plane
    # The serving model and the width the table's index is declared for.
    model: str
    width: int
    # The processes below each gate of the pass (`read_fleet`).
    fleet: instances.Below
    # How long a row of the index table may stay past its expiry for the TTL merge that
    # removes it (`read_ttl_grace_s`): a row a walk counts this long past its expiry is
    # one a TTL merge left. Read only when a namespace's rows expire.
    ttl_grace_s: int = 0
    # The days after `created_at` the index rows of each indexed namespace expire, by
    # (org, namespace) (`BuildHooks.expiry_days`); 0 or none: never.
    expiry_days: dict[tuple[str, str], int] = field(default_factory=dict)
    # The loaded bytes each namespace's graphs take in the cache (`IndexState.room_bytes`):
    # of an index that is ready, or has been and is catching up, of the graph a build
    # keeps serving, and of a build the budget admitted, by (index table, org,
    # namespace), as last recorded; the turns keep it current.
    ready_graphs: dict[budget.GraphKey, int] = field(default_factory=dict)
    # The memory budget in bytes; None when it could not be read, which begins no build
    # from nothing and calls none ready.
    limit: int | None = None
    # The builds in flight of the deployment's orgs that take work.
    flights: budget.Flights = field(default_factory=budget.Flights)
    # Every replica of the cluster and when it started, None when unread; the replicas
    # whose ops reads of the index table missed the vector index cache since the last
    # pass; and, as the turns record their warm-ups, how many graphs they recorded and
    # how many of those stay cold on each replica.
    replicas: tuple[warm.ReplicaStart, ...] | None = None
    evicted: frozenset[str] = frozenset()
    warmed: int = 0
    cold: Counter[str] = field(default_factory=Counter)
    started: float = field(default_factory=lambda: time.monotonic())

    @property
    def room(self) -> budget.Room | None:
        """The memory budget over `ready_graphs` as the turns left them; None when the
        budget could not be read."""
        return None if self.limit is None else budget.Room(self.limit, self.ready_graphs)

    @property
    def below_live(self) -> bool:
        """Whether a process below the index's migration is live: it writes no index
        row, so no build begins or is vouched for."""
        return self.fleet.live(self.plane.spec.migration)

    @property
    def staging_live(self) -> bool:
        """Whether a process below the staging table's migration is live: it builds in
        place, so no build begins or moves on."""
        return self.fleet.live(self.plane.spec.staging_migration)

    @property
    def unstamped_live(self) -> bool:
        """Whether a process below the plane's `stamped_migration` is live: an index row
        it writes carries no time its source row gave it."""
        spec = self.plane.spec
        return bool(spec.stamped_migration) and self.fleet.live(spec.stamped_migration)

    def below_ms(self, state: IndexState) -> int:
        """Milliseconds since the newest beat of a process that writes no index row of
        the namespace's graph, as a search's stamp check reads it
        (`IndexState.below_ms`). The beat `read_fleet` reads below its latest gate is no
        older than the one below `vi.DEFAULT_GRAPH_MIGRATION`, so the check is never
        looser than the search's."""
        return state.below_ms(self.fleet.age_ms, self.fleet.later_age_ms)

    def spent(self) -> bool:
        """Whether the pass's budget is used up; raises when the pass was stopped."""
        self.plane.hooks.check_stop()
        return time.monotonic() - self.started > PASS_BUDGET_SECONDS


def whole_after_ms() -> int:
    """How long after a method row changes, or a partition is dropped, every write that
    started before it has ended: the state cache period plus a write's time limit. A
    row written inside it can lack its index row."""
    return int((vi.STATE_CACHE_SECONDS + write_limit_s()) * 1000)


def unread_after_ms() -> int:
    """How long after a state row stops vouching for an index every search that read
    the state before it has ended (`vi.SEARCH_HOLD_SECONDS`). A partition dropped
    sooner is read, empty or half filled, by a search that still trusts the index."""
    return int(vi.SEARCH_HOLD_SECONDS * 1000)


async def graph_bytes_by_namespace(
    plane: Plane, org: str, namespaces: Collection[str] | None
) -> dict[str, int]:
    """The loaded graph bytes of each of the org's namespaces' index on `plane` that
    take room in the cache (`budget.loads_graph`): a ready graph, one that has been and
    is catching up, the graph a build keeps serving, and the graphs of a build the
    budget admitted, as the build row records them (`IndexState.room_bytes`, what the
    budget counts); `namespaces` None: every indexed namespace of the org. One read of
    the org's build states; with the budget at 0 no index holds a graph. A build not yet
    admitted counts nothing, and so does a row that records no figure of its own until
    this release's pass verifies it (`IndexState.loaded_bytes`): the release before this
    one recorded serialized bytes, and in a row it failed for the index cache the sum of
    every graph of the deployment, every org's."""
    if budget.switched_off():
        return {}
    keep = None if namespaces is None else set(namespaces)
    graphs: dict[str, int] = {}
    for s in await index_state.org_build_states(plane.spec, org):
        counted = budget.loads_graph(s) and s.loaded_bytes() is not None
        if counted and (keep is None or s.namespace in keep):
            graphs[s.namespace] = s.room_bytes()
    return graphs


async def read_ttl_grace_s(table: str) -> int:
    """How long a row of the index table `table` may stay past its expiry for the TTL
    merge that removes it: the table's `merge_with_ttl_timeout` until ClickHouse picks the
    merge, and as long again for the merge to run, which builds the merged part's graph."""
    return 2 * await table_setting(get_client(), table, "merge_with_ttl_timeout")


async def read_fleet(spec: IndexSpec) -> instances.Below:
    """The processes below each gate of the index's pass, from one read: its migration,
    its staging table's, the one that stamps its rows and the one below which a process
    reads a graph with no override as none (`vi.DEFAULT_GRAPH_MIGRATION`)."""
    later = max(spec.staging_migration, spec.stamped_migration, vi.DEFAULT_GRAPH_MIGRATION)
    return await instances.read_below_both(get_client(), spec.migration, later)


async def read_pass(
    plane: Plane,
    states: Sequence[IndexState],
    indexed: Sequence[IndexState],
    refused: list[str] | None,
    fleet: instances.Below | None = None,
    *,
    started: float | None = None,
) -> Pass:
    """The pass's own reads: the fleet, unless the pass read it already (`fleet`), the
    serving model, the declared width, the window of each namespace the pass builds
    (`indexed`) and, when one's rows expire, the index table's TTL merge period, the
    graphs and the builds in flight of every index of the deployment, and the memory
    budget. `refused` is the orgs that take no work (`org_registry.work_refused`): their
    builds hold no slot. Raises when one but the budget cannot be read, so the pass
    writes no stamp; an unread budget is noted and leaves `limit` None. The pass's
    budget runs from `started` when given, a pass of another plane that began before it
    in the same worker pass, else from now."""
    spec = plane.spec
    if fleet is None:
        fleet = await read_fleet(spec)
    others = await _other_states(plane)
    graphs = budget.ready_graphs(spec, states)
    for other, held in others.items():
        graphs |= budget.ready_graphs(other, held)
    limit: int | None
    try:
        limit = await budget.limit_bytes()
    except Exception as e:  # noqa: BLE001 — an unread budget holds the builds, never the stamps of ready indexes
        plane.hooks.note_failure(e, "vector index budget")
        limit = None
    expiry_days = await plane.hooks.expiry_days(
        spec.index_table, {(s.org, s.namespace) for s in indexed}
    )
    ttl_grace_s = await read_ttl_grace_s(spec.index_table) if any(expiry_days.values()) else 0
    return Pass(
        plane=plane,
        model=plane.hooks.model(),
        width=await index_state.declared_width(spec),
        fleet=fleet,
        ttl_grace_s=ttl_grace_s,
        expiry_days=expiry_days,
        ready_graphs=graphs,
        limit=limit,
        flights=await pass_flights(plane, states, others, refused),
        replicas=await warm.replicas(),
        evicted=await warm.evicted_replicas(spec.index_table, seconds=EVICTED_SECONDS),
        started=time.monotonic() if started is None else started,
    )


async def _other_states(plane: Plane) -> dict[IndexSpec, list[IndexState]]:
    """The build states of the deployment's other indexes."""
    others: dict[IndexSpec, list[IndexState]] = {}
    for other in plane.indexes:
        if other != plane.spec:
            with own_write_reads():
                others[other] = await index_state.build_states(other)
    return others


async def pass_flights(
    plane: Plane,
    states: Sequence[IndexState],
    others: Mapping[IndexSpec, Sequence[IndexState]],
    refused: list[str] | None,
) -> budget.Flights:
    """The builds in flight of the orgs that take work: those the build rows of every
    index hold (`states`, the plane's, and `others`)."""
    every = {**others, plane.spec: states}
    return budget.flights(
        s for held in every.values() for s in held if org_registry.takes_work(s.org, refused)
    )


def _record_parts(d: dict[str, Any], parts: dict[str, Any], width: int) -> None:
    """The parts' counts into a `build` row's detail: the rows, the rescoring estimate
    where the parts have one (the staging table's are read by no search), the rows of
    each partition where the store counts them, and the graphs' loaded bytes. Those are
    the allocator's block model of the parts, unless the detail holds an observed
    figure for the same part sizes: a measurement is kept until merges change the
    parts."""
    d["rows"] = parts["n"]
    if "estimate" in parts:
        d["estimate"] = parts["estimate"]
    if "partition_rows" in parts:
        d["partition_rows"] = parts["partition_rows"]
    part_rows = sorted(parts["part_rows"])
    if d.get(vi.LOADED_BY) == budget.OBSERVED and d.get(vi.OBSERVED_PARTS) == part_rows:
        return
    d.pop(vi.OBSERVED_PARTS, None)
    d.update(
        {
            vi.GRAPH_BYTES: budget.graph_model_bytes(part_rows, width),
            vi.LOADED_BY: budget.BLOCK_CAPACITY,
        }
    )


def _count_build(spec: IndexSpec, reason: str) -> None:
    """One `loom.vector_index.builds` count: an index began again, and why. Never
    raises."""
    global _BUILDS
    try:
        from opentelemetry import metrics as _metrics

        if _BUILDS is None:
            _BUILDS = _metrics.get_meter("loom.vector_index").create_counter(
                name="loom.vector_index.builds",
                description="Vector index builds begun again from an empty partition, by "
                "index table and reason",
                unit="1",
            )
        _BUILDS.add(1, attributes={"index": spec.index_name, "reason": reason[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail a build
        pass


_BUILDS: Any = None

# The builds this process wrote as failed since it started, by index table and reason;
# `loom.vector_index.failed_builds_total` exports them. The gauge is read on the metric
# reader's thread.
_FAILED: Counter[tuple[str, str]] = Counter()
_FAILED_LOCK = threading.Lock()


def failed_builds() -> dict[tuple[str, str], int]:
    """The builds this process wrote as failed, by (index table, reason): each reason
    of an index whose worker ran a pass here, from 0."""
    with _FAILED_LOCK:
        return dict(_FAILED)


def seed_reasons(table: str, reasons: Sequence[str]) -> None:
    """Export a 0 for each of `reasons` of the index table `table` before its first
    failure, so a rule that reads the increase sees that failure too."""
    with _FAILED_LOCK:
        for reason in reasons:
            _FAILED.setdefault((table, reason), 0)


async def _drop(plane: Plane, org: str, namespace: str) -> None:
    """Drop the namespace's partitions, of the index table and its staging table, unless
    the pass was stopped: another process may be filling them by now."""
    plane.hooks.check_stop()
    # Every drop of the build is housekeeping: no search reads the index by then.
    with governance_journal.not_journalled("vector_index.build"):
        await plane.hooks.drop(org, namespace)


async def _drop_partitions(
    plane: Plane, org: str, namespace: str, table: str, keep: Collection[str] = ()
) -> None:
    """Drop the namespace's partitions of `table` but those `keep` names, unless the pass
    was stopped: housekeeping, as for `_drop`."""
    plane.hooks.check_stop()
    with governance_journal.not_journalled("vector_index.build"):
        await plane.hooks.drop_partitions(org, namespace, table, keep)


class _Turn:
    """One namespace's turn: the `detail` it is changing and the times the state store
    is to stamp into it with the next write."""

    def __init__(self, state: IndexState, env: Pass) -> None:
        self.state, self.env = state, env
        self.plane = env.plane
        # The times stay in the row: the statement that writes it carries them over.
        self.detail: dict[str, Any] = {
            k: v for k, v in state.detail.items() if k not in vi.ROW_TIMES
        }
        self.stamps: list[str] = []
        self.keep: tuple[str, ...] = vi.ROW_TIMES
        # The build began in this turn: the ages the state read holds are another's.
        self.fresh = False
        # The phase the row says as last written, or its value where it names none.
        self.phase: str = state.detail.get("phase") or state.build or "-"
        # The days after `created_at` the namespace's rows expire (`Pass.expiry_days`).
        self.days = env.expiry_days.get(self.scope, 0)

    @property
    def scope(self) -> tuple[str, str]:
        return self.state.org, self.state.namespace

    @property
    def graph(self) -> tuple[str, str, str]:
        """The turn's index in the pass's `ready_graphs`."""
        return (self.plane.spec.index_table, *self.scope)

    @property
    def was_ready(self) -> bool:
        """Whether the build the turn found has been ready."""
        return not self.fresh and vi.READY_AT in self.state.ages_ms

    async def write(self, value: str, *stamp: str) -> str:
        """Write the `build` row, which names `hnsw` for a graph's build
        (`domain.builds_graph`) and keeps the method of a move whose graph the turn keeps
        serving (`_keep_serving`); `value` back, as the turn's outcome. A stopped pass
        writes none: the row it read may be older than the one another process wrote. A
        row that names another phase than the turn's last is logged."""
        self.plane.hooks.check_stop()
        d = self.detail
        if self.state.asks_graph():
            d["method"] = vi.HNSW
        if value == vi.READY or vi.admitted(value, d):
            self.env.ready_graphs[self.graph] = vi.room_bytes(value, d)
        elif not self.was_ready and vi.serving_graph(value, d) is None:
            # An index that is being built again, held or failed has no graph a search
            # reads: it takes no room in the cache from the turns that follow in this
            # pass. One that has been ready and is catching up keeps its room, so does
            # the graph a build keeps serving, and so do the graphs the budget admitted.
            self.env.ready_graphs.pop(self.graph, None)
        await index_state.write_build(
            self.plane.spec,
            *self.scope,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=self.keep,
            stamp=list(dict.fromkeys([*self.stamps, *stamp])),
            actor=self.plane.spec.actor,
        )
        self.stamps, self.keep = [], vi.ROW_TIMES
        phase = d.get("phase")
        if phase is not None and phase != self.phase:
            log.info(
                "vector index build %s/%s of %s: %s after %s, %s rows, %s staging parts",
                log_value(self.state.org),
                log_value(self.state.namespace),
                self.plane.spec.index_name,
                phase,
                self.phase,
                d.get("rows", "-"),
                d.get(_STAGED_PARTS, "-"),
            )
        self.phase = phase or value
        return value

    async def begin(self, reason: str) -> str:
        """Start the build again in an empty staging table: write `building`, and leave
        the drop to a later turn. A search that read the row this one replaces may
        still read the index, so the drop waits `unread_after_ms()` from this write.
        Of the held row's times only the last fill start is kept: the drop waits it
        out too. A worn, expired or unstamped index this turn vouched for keeps serving
        until the build moves its own parts in: the row keeps its graph's figures and
        its stamp. On a plane with a `stamped_migration`, once no process below it is
        live, the row says the build's rows carry their source row's time (`STAMPED`).
        `reason` is counted (`_count_build`), and the row keeps it for the audit row of
        the build's first ready graph (`_audited`)."""
        state, env = self.state, self.env
        serves = (
            reason in _KEEPS_GRAPH
            and state.build == vi.READY
            and state.fresh()
            and not state.reset_pending
            and state.names(model=env.model, width=env.width)
        )
        graph = {key: self.detail[key] for key in vi.GRAPH_FACTS if key in self.detail}
        # The replicas as this turn's warm-up left them, or as the row held them when
        # the turn ran none: a replica it found cold stays cold.
        warmth = self.detail.get(vi.WARM)
        self.detail = {
            "reset": state.reset,
            "model": env.model,
            "width": env.width,
            "phase": vi.PHASE_DROP,
            _BEGAN: reason,
            vi.STAGING: True,
            vi.SERVING: vi.HNSW if serves else vi.BRUTE_FORCE,
        }
        if self.plane.spec.stamped_migration and not env.unstamped_live:
            self.detail[vi.STAMPED] = True
        stamps = [vi.STARTED_AT]
        if serves:
            self.detail[vi.GRAPH] = graph
            if warmth is not None:
                self.detail[vi.WARM] = warmth
            stamps.append(vi.GRAPH_VERIFIED_AT)
        self.keep, self.fresh = (vi.FILL_STARTED_AT,), True
        written = await self.write(vi.BUILDING, *stamps)
        _count_build(self.plane.spec, reason)
        return written

    def restart_walk(self) -> None:
        """Send the walk back to the first row, with nothing counted, and record the
        copied count it starts from."""
        self.detail.update({_CURSOR: "", _WALK_FROM: self.copied})
        self.detail.pop(_COUNTED, None)

    @property
    def copied(self) -> int:
        """The rows the walks copied since the build began or the index was last
        audited."""
        return int(self.detail.get(_INSERTED) or 0)

    async def still_asked(self, *, unmoved: bool = False) -> bool:
        """Whether the state, read now, still asks for this build: the graph is asked
        for (`IndexState.asks_graph`) and the newest reset is the one the build names,
        with no erasure's drop to come. With `unmoved`, the `build` row must also still
        say the value and the phase the turn read: no pass that overlapped this one
        moved the build on."""
        with own_write_reads():
            now = await index_state.build_state(self.plane.spec, *self.scope)
        if unmoved and (now.build, now.detail.get("phase")) != (
            self.state.build,
            self.state.detail.get("phase"),
        ):
            return False
        return now.asks_graph() and now.reset == self.detail.get("reset") and not now.reset_pending


async def advance(state: IndexState, env: Pass) -> str:
    """One turn of a namespace whose graph the build builds (`run_once`), or whose move to
    another method keeps its graph serving (`_moving`); what it left the build as, or
    `waiting` when it wrote nothing."""
    if state.reset_pending or env.below_live or not env.width:
        # An erasure's drop is to come, a process that writes no index row is live, or
        # the table declares no index: no build and no stamp.
        return "waiting"
    turn = _Turn(state, env)
    if not state.asks_graph():
        # A move to a scan or to clusters that keeps the graph serving (`_moving`).
        return await _keep_serving(turn)
    if state.build not in _HOLDS_PARTITIONS or state.detail.get("reset") != state.reset:
        return await _begin(turn, state.reset_reason or vi.RESET_SET)
    if state.build in (vi.FAILED, vi.HELD):
        started_ms = state.ages_ms.get(vi.STARTED_AT)
        audited = started_ms is None or started_ms >= vi.AUDIT_SECONDS * 1000
        if _purge_due(state) and audited and not env.staging_live:
            # A failed or held index is never audited, but writers still copy rows into
            # it: a purge request is answered within an audit period, as a ready one's is.
            return await _begin(turn, vi.BEGAN_PURGE)
        if not state.held():
            # The build failed its own check: a reset builds it again. The graph it was
            # to replace keeps serving for an audit period from the build's start.
            return await _vouch(turn) or vi.FAILED
    ready = state.build == vi.READY
    begun_ms = state.build_age_ms if ready else state.ages_ms.get(vi.STARTED_AT, 0)
    if not state.names(model=env.model, width=env.width) or env.below_ms(state) < begun_ms:
        # Another model or width serves, or a process that writes no index row of the
        # graph beat since: it may have written rows with no index row and erased
        # without the drop.
        return await _begin(turn, vi.BEGAN_STALE)
    if ready and state.fresh() and turn.days and _unstamped(state, env):
        # Its rows expire, and some may hold a time no source row gave them, which no
        # TTL merge or count reads right: the build copies them again from the source,
        # and the graph serves meanwhile. A stale index catches up first, so its graph
        # serves again before the build begins.
        return await _begin(turn, vi.BEGAN_UNSTAMPED)
    if ready and state.fresh():
        return await _verify(turn)
    if ready:
        # Nobody vouched for the index for ten minutes: catch up before anything else.
        turn.detail["phase"] = vi.PHASE_CATCH_UP
        turn.restart_walk()
        return await _build(turn)
    if vi.READY_AT not in state.ages_ms:
        if not state.detail.get(vi.STAGING):
            # A release before the staging table wrote the row in the middle of a build
            # in the index table itself.
            return await _begin(turn, vi.BEGAN_STAGING)
        if (unserved := await _vouch(turn)) is not None:
            # The state this pass read still names the graph: the build goes on from
            # the row just written, in the next pass.
            return unserved
        if env.staging_live:
            return WAITING_FLEET
    return await _build(turn)


def _moving(state: IndexState) -> bool:
    """Whether the namespace's method is not `hnsw` and its `build` row is a move to it
    (`IndexState.move`) that keeps the graph it moves from serving until the move's
    check passes: the graph's turn vouches for it meanwhile (`_keep_serving`)."""
    return (
        state.method != vi.HNSW and state.move() is not None and state.serving_graph() is not None
    )


async def _keep_serving(turn: _Turn) -> str:
    """The turn of a move that keeps the graph it moves from serving (`_moving`): the
    graph is vouched for as a build's is (`_vouch`), for an audit period from the
    move's start. A graph of another reset, model or width, or one a process that writes
    no index row of it (`Pass.below_ms`) beat past since the move began or since a pass
    last vouched for it (the kept stamp, as `IndexState.refusal` reads it, which may
    predate the move), turns its searches to the scan at once. The plane's own pass
    checks the move (`Plane.after_pass`), and `end_move` drops the graph once it
    passed."""
    state, env = turn.state, turn.env
    verified_ms = state.ages_ms.get(vi.GRAPH_VERIFIED_AT)
    below_ms = env.below_ms(state)
    beaten = (
        verified_ms is None
        or below_ms <= verified_ms
        or below_ms < state.ages_ms.get(vi.STARTED_AT, 0)
    )
    if beaten or not state.names(model=env.model, width=env.width):
        await _unserve(turn, state.build)
    else:
        await _vouch(turn)
    return MOVING


def _unstamped(state: IndexState, env: Pass) -> bool:
    """Whether the namespace's build began before every live process gave its index rows
    their source row's time (`IndexSpec.stamped_migration`), now that every one does."""
    stamped = not env.plane.spec.stamped_migration or state.detail.get(vi.STAMPED)
    return not stamped and not env.unstamped_live


async def _vouch(turn: _Turn) -> str | None:
    """Vouch again for the graph a build keeps serving (`IndexState.serving_graph`), as
    a pass vouches for a ready index: its parts read into the figures the row keeps of
    it, which writers' parts move on, the graph warmed on every replica (`_warm`), and
    the row written with the stamp a search checks. Nothing for a build whose searches
    scan meanwhile. A build an audit period past its start turns its searches to the
    scan instead, and that write is what it returns: the graph was last audited when
    the build began, and only a ready index's pass audits it again."""
    env, store = turn.env, turn.plane.store
    state = turn.state
    graph = state.serving_graph()
    if graph is None or not state.names(model=env.model, width=env.width):
        return None
    if state.ages_ms.get(vi.STARTED_AT, 0) >= vi.AUDIT_SECONDS * 1000:
        return await _unserve(turn, state.build)
    org, namespace = turn.scope
    facts = dict(graph)
    _record_parts(facts, await store.parts(org, namespace, model=env.model), env.width)
    turn.detail[vi.GRAPH] = facts
    env.ready_graphs[turn.graph] = vi.room_bytes(state.build, turn.detail)
    await _warm(turn)
    await turn.write(state.build, vi.GRAPH_VERIFIED_AT)
    return None


async def _unserve(turn: _Turn, value: str) -> str:
    """Write the build as `value` with the scan serving in place of the graph it kept
    serving, stamped: a search that read the row before may read the graph for
    `unread_after_ms()` more, so the build moves no part into the index table until
    then (`_replace`). The graph's warm-ups go with it: the swap moves in other parts."""
    turn.detail = _unserved(turn.detail)
    return await turn.write(value, vi.GRAPH_UNSERVED_AT)


def _unserved(detail: Mapping[str, Any]) -> dict[str, Any]:
    """`detail` with the scan serving in place of the graph it kept serving, the graph's
    figures and warm-ups gone."""
    kept = {k: v for k, v in detail.items() if k not in (vi.GRAPH, vi.WARM)}
    return {**kept, vi.SERVING: vi.BRUTE_FORCE}


def _log_waiting(turn: _Turn, value: str, limit: str) -> None:
    log.info(
        "vector index build %s/%s %s: %s",
        log_value(turn.state.org),
        log_value(turn.state.namespace),
        value,
        limit,
    )


async def _begin(turn: _Turn, reason: str) -> str:
    """Begin the build (`_Turn.begin`). A build with no partitions to drop (no row,
    `off` or `queued`) takes a free slot, and without one waits `queued`; with the
    budget unread it waits and writes nothing. Any other begins at once, past the
    bound in flight: a `building` row holds its slot already, and the partitions of a
    held, failed or ready index hold copies that writers made. Its drop answers a
    purge, an erasure or a stale or worn index, and is never kept waiting."""
    env, state = turn.env, turn.state
    if env.staging_live:
        return WAITING_FLEET
    if state.build not in _HOLDS_PARTITIONS:
        if env.limit is None:
            return vi.QUEUED if state.build == vi.QUEUED else "waiting"
        wait = env.flights.wait(state.org)
        if wait:
            return await _queue(turn, wait)
        env.flights.take(state.org)
    return await turn.begin(reason)


async def _queue(turn: _Turn, limit: str) -> str:
    """Write the build `queued` behind `limit`, the setting whose slots are taken, with
    nothing a writer copies rows for; nothing when the row already says so. A row
    queued before keeps its time: the oldest begins first."""
    state = turn.state
    queued = state.build == vi.QUEUED
    if queued and state.detail.get(vi.LIMIT) == limit:
        return vi.QUEUED
    turn.detail = {vi.LIMIT: limit}
    if queued:
        turn.keep = (vi.FILL_STARTED_AT, vi.QUEUED_AT)
        return await turn.write(vi.QUEUED)
    _log_waiting(turn, vi.QUEUED, limit)
    turn.keep = (vi.FILL_STARTED_AT,)
    return await turn.write(vi.QUEUED, vi.QUEUED_AT)


async def _hold(turn: _Turn, limit: str) -> str:
    """Hold the build behind `limit`, the setting its graphs would pass or, once they
    fit, the one whose slots are taken: nothing is dropped, the staging rows stay,
    writers keep copying into the index table, and searches read the graph a worn,
    expired or unstamped index's rebuild replaces until the build stops serving it
    (`_KEEPS_GRAPH`), the scan otherwise. Each pass takes the checks again in the phase
    the build was held in. Nothing is written when the row already names `limit` and the
    graphs' figure: an observed figure, or a model changed by merges, is always
    written."""
    state = turn.state
    turn.detail.update({"reason": vi.REASON_BUDGET, vi.LIMIT: limit})
    if state.build == vi.HELD and all(
        state.detail.get(key) == turn.detail.get(key) for key in _HELD_KEYS
    ):
        return vi.HELD
    if not state.held():
        _log_waiting(turn, vi.HELD, limit)
    return await turn.write(vi.HELD)


async def _walk(
    turn: _Turn, value: str, *, count: bool = False, staged: bool = False
) -> bool | None:
    """Copy the rows the index lacks, or the staging table with `staged`, in batches
    along the store's cursor from the cursor in the turn's detail. True when the walk
    reached the end, False when the pass's budget ran out first, None when the state
    stopped asking for this build. A batch that lacks nothing issues no insert. Before
    each fill statement the state is read again and the row is written with the cursor
    and the fill start; what the statement copies is added to the detail's count. One
    statement copies at most a batch of rows, so a batch that lacks more, because one
    cursor value holds more rows than a batch, is walked again before the cursor moves.
    With `count` the walk also counts the index rows of each batch it passes, and of
    every cursor value after the last that holds a source row, into the detail's
    sums."""
    env, d = turn.env, turn.detail
    store = turn.plane.store
    org, namespace = turn.scope
    while not env.spent():
        batch = turn.plane.batch_rows
        after = str(d.get(_CURSOR) or "")
        upto, last = await store.batch_end(org, namespace, model=env.model, after=after, rows=batch)
        if upto:
            lacking = await store.missing(
                org,
                namespace,
                model=env.model,
                dim=env.width,
                after=after,
                upto=upto,
                staged=staged,
                days=turn.days,
            )
            if lacking:
                if not await turn.still_asked():
                    return None
                await turn.write(value, vi.FILL_STARTED_AT)
                await store.fill(
                    org,
                    namespace,
                    model=env.model,
                    dim=env.width,
                    after=after,
                    upto=upto,
                    rows=batch,
                    staged=staged,
                    days=turn.days,
                )
                d[_INSERTED] = turn.copied + min(lacking, batch)
                if lacking > batch:
                    continue
        if count:
            seen = await store.counts(
                org,
                namespace,
                model=env.model,
                after=after,
                upto=None if last else upto,
                days=turn.days,
                grace_s=env.ttl_grace_s,
            )
            # A row a release before `expired` wrote mid-walk holds no such count.
            held = _counted(d)
            d[_COUNTED] = {name: held[name] + seen[name] for name in vi.COUNT_NAMES}
        if upto:
            d[_CURSOR] = upto
        if last:
            return True
    return False


async def _build(turn: _Turn) -> str:
    """Take a `building` build as far as this pass can; what it left the build as."""
    d, state = turn.detail, turn.state
    org, namespace = turn.scope
    dropped_ms = state.ages_ms.get(vi.DROPPED_AT)
    if d.get("phase") == vi.PHASE_DROP:
        if state.ages_ms.get(vi.STARTED_AT, 0) < unread_after_ms():
            return "waiting"  # a search may still read the index under the state it holds
        if await index_state.fill_wait_seconds(turn.plane.spec, org, [namespace]) > 0:
            return "waiting"  # a fill statement that read a row may still commit
        since = await staging.clock()
        await _drop_for_build(turn)
        d.update({"phase": vi.PHASE_FILL, _CURSOR: "", _MUTATIONS_SINCE: since})
        turn.stamps.append(vi.DROPPED_AT)
    if d.get("phase") == vi.PHASE_FILL:
        done = await _walk(turn, vi.BUILDING, staged=True)
        if done is None:
            return "waiting"
        if not done:
            return await turn.write(vi.BUILDING)
        d["phase"] = vi.PHASE_MERGE
        d.pop(_CURSOR, None)
    if d.get("phase") == vi.PHASE_MERGE:
        if (merging := await _merge(turn)) is not None:
            return merging
    if d.get("phase") == vi.PHASE_MATERIALIZE:
        if (materializing := await _materialize(turn)) is not None:
            return materializing
    if d.get("phase") == vi.PHASE_VERIFY:
        if (verifying := await _verify_staging(turn)) is not None:
            return verifying
    if d.get("phase") == vi.PHASE_REPLACE:
        return await _replace(turn)
    if d.get("phase") == vi.PHASE_CATCH_UP:
        if min(state.method_age_ms, dropped_ms or 0) < whole_after_ms():
            return await turn.write(vi.BUILDING)  # a write may still skip its index row
        done = await _walk(turn, vi.BUILDING, count=True)
        if done is None:
            return "waiting"
        if done and turn.copied != d.get(_WALK_FROM):
            # A walk whose count of copied rows moved, in this pass or in the row it
            # resumed from, is walked again; so is one whose row holds no start count.
            # A fill's rows reach the row with its next write: a pass that ended
            # before that write left them uncounted.
            turn.restart_walk()
            done = False
        if not done:
            return await turn.write(vi.BUILDING)
        # The graphs were checked in the staging table, and nothing the swap or the
        # time without a stamp can change is the checks': the walk copied what was
        # missing, and the counts say whether the index is worn. The parts the swap
        # moved in are loaded nowhere yet: `_look` warms them, and searches read them
        # once every replica has.
        await _look(turn)
        return await _audited(turn, first=not turn.was_ready)
    # A phase this release does not know: the build begins again.
    return await _begin(turn, vi.BEGAN_STAGING)


async def _drop_for_build(turn: _Turn) -> None:
    """The drop a build begins with: the namespace's staging rows, and its index rows
    but those of the graph that keeps serving until the build moves its own parts in."""
    plane, env = turn.plane, turn.env
    org, namespace = turn.scope
    if turn.state.serving_graph() is None:
        await _drop(plane, org, namespace)
        return
    await _drop_partitions(plane, org, namespace, plane.spec.staging_table)
    serving = await plane.store.partition_ids(org, namespace, model=env.model)
    await _drop_partitions(plane, org, namespace, plane.spec.index_table, serving)


async def _admit(turn: _Turn, built: dict[str, Any] | None = None) -> str | None:
    """Whether the build's graphs, at the figure its detail holds, fit the memory budget
    and the org's share of it now: None when they do, and the build goes on; otherwise
    what the turn left the build as. A held build holds no slot: one that meets a spent
    pass or an unread budget stays held unwritten, one past the budget or the share
    stays held behind that setting, one that fits with no slot free stays held behind
    the setting whose slots are taken, and one that fits takes a slot. With the staging
    table's `built` parts, whose graphs exist, a figure that fits is measured once by
    the cache's growth while one candidate read loads them, and that measurement has
    to fit too. The graphs fit beside the graph the build keeps serving, which a search
    keeps loaded until the swap."""
    env, d = turn.env, turn.detail
    org = turn.state.org
    held = turn.state.held()
    room = env.room
    if env.spent() or room is None:
        return vi.HELD if held else await turn.write(vi.BUILDING)
    serving = vi.serving_graph(turn.state.build, d)
    beside = 0 if serving is None else vi.graph_bytes(serving.get(vi.GRAPH_BYTES))
    if refused := room.refusal(org, turn.graph, d[vi.GRAPH_BYTES] + beside):
        return await _hold(turn, refused)
    if held and (wait := env.flights.wait(org)):
        return await _hold(turn, wait)
    if built is not None and d.get(vi.LOADED_BY) != budget.OBSERVED:
        # Before the recall check's first read, which loads the graphs: the cache's
        # growth is the graphs' only while nothing loaded them yet.
        seen = await budget.observe(
            lambda: _load_probe(turn),
            d[vi.GRAPH_BYTES],
            index=turn.plane.spec.index_name,
        )
        if seen is not None:
            d.update({vi.GRAPH_BYTES: seen, vi.LOADED_BY: budget.OBSERVED})
            d[vi.OBSERVED_PARTS] = sorted(built["part_rows"])
            if refused := room.refusal(org, turn.graph, seen + beside):
                return await _hold(turn, refused)
    if held:
        env.flights.take(org)
    for key in (vi.LIMIT, "reason"):
        d.pop(key, None)  # a held build that fits again
    return None


async def _merge(turn: _Turn) -> str | None:
    """Wait for the staging table's merges: until it holds one part a partition, or its
    part count has not fallen for `MERGE_SETTLE_SECONDS`, when each part it has gets
    its own graph. Then admit the graphs by their modelled loaded bytes before any is
    built, and write the build at `materialize` before ClickHouse is asked for them: a
    held build keeps its staging rows and asks ClickHouse for no graph."""
    env, d = turn.env, turn.detail
    parts = await _staged_parts(turn)
    seen = d.get(_STAGED_PARTS)
    d[_STAGED_PARTS] = parts["parts"]
    if parts["parts"] > len(parts["ids"]):
        if not isinstance(seen, int) or parts["parts"] < seen:
            return await turn.write(vi.BUILDING, vi.PARTS_AT)  # merges are under way
        if turn.state.ages_ms.get(vi.PARTS_AT, 0) < vi.MERGE_SETTLE_SECONDS * 1000:
            return "waiting" if parts["parts"] == seen else await turn.write(vi.BUILDING)
    _record_parts(d, parts, env.width)
    if (refused := await _admit(turn)) is not None:
        return refused
    d["phase"] = vi.PHASE_MATERIALIZE
    await turn.write(vi.BUILDING)
    for pid in parts["lacking"]:
        await _ask(turn, pid, [])
    return await turn.write(vi.BUILDING)


async def _ask(turn: _Turn, pid: str, listed: list[str]) -> None:
    """Ask ClickHouse to build the graphs of the staging partition `pid`, and record the
    partition as asked beside the ids of its mutations `listed` before (`_ASKED`)."""
    turn.plane.hooks.check_stop()
    await staging.materialize(turn.plane.spec, pid)
    turn.detail.setdefault(_ASKED, {})[pid] = listed


async def _staged_ids(turn: _Turn) -> list[str]:
    """The namespace's partitions in the staging table."""
    org, namespace = turn.scope
    store = turn.plane.store
    return await store.partition_ids(org, namespace, model=turn.env.model, staged=True)


async def _staged_parts(turn: _Turn) -> dict[str, Any]:
    """The staging table's active parts of the namespace's partitions (`staging.parts`)."""
    return await staging.parts(turn.plane.spec, await _staged_ids(turn))


async def _materialize(turn: _Turn) -> str | None:
    """Wait until every part of the staging table holds its graph; None once each does
    and the build is at `verify`. The build's mutations are the ones ClickHouse created
    since it dropped its staging partitions (`_MUTATIONS_SINCE`). One that failed for
    good (`staging.materialize_state`) fails the build, and so does a partition asked
    for its graphs (`_ASKED`) that lists no mutation but those listed when it was asked:
    ClickHouse dropped a killed one. A partition whose own parts lack their graph with
    no mutation of this build under way, because it was never sent or a merge since
    left a part without one, is asked again; a partition whose parts all hold theirs is
    not, whatever the others' mutations do. A partition's mutations and parts are one
    read, which one replica answers and in which the mutations come first: one that ends
    between the two is seen under way, never done beside a part it had not built yet.
    The row is written when the asked partitions change."""
    d, spec = turn.detail, turn.plane.spec
    since = str(d.get(_MUTATIONS_SINCE) or "")
    states = {
        pid: await staging.materialize_state(spec, pid, since=since)
        for pid in await _staged_ids(turn)
    }
    lacking = [pid for pid, state in states.items() if state["lacking"]]
    sent = d.get(_ASKED) or {}
    asked = d[_ASKED] = {pid: sent[pid] for pid in lacking if pid in sent}
    if not lacking:
        d["phase"] = vi.PHASE_VERIFY
        return None
    for pid in lacking:
        state, listed = states[pid], asked.get(pid)
        failure = state["failure"]
        if not failure and listed is not None and set(state["ids"]) <= set(listed):
            failure = staging.KILLED
        if failure:
            return await _fail(turn, vi.MATERIALIZE_FAILED, cause=failure)
        if not state["ids"] or state["done"]:
            await _ask(turn, pid, state["ids"])
    return "waiting" if asked == sent else await turn.write(vi.BUILDING)


async def _verify_staging(turn: _Turn) -> str | None:
    """Check the staging table's graphs: their loaded bytes within the memory budget
    and the org's share (`_admit`), then their recall against the exact scan. None once
    recall reaches `RECALL_FLOOR` and the build is at `replace`; under it the build
    fails, and the graph it was to replace keeps serving for an audit period from the
    build's start (`_vouch`). A merge that left a part without its graph sends the
    build back to `materialize`."""
    env, d = turn.env, turn.detail
    parts = await _staged_parts(turn)
    if parts["lacking"]:
        d["phase"] = vi.PHASE_MATERIALIZE
        return await turn.write(vi.BUILDING)
    _record_parts(d, parts, env.width)
    if (refused := await _admit(turn, parts)) is not None:
        return refused
    checked = await _recall(turn)
    if checked is None:
        return await turn.write(vi.BUILDING)  # the next pass goes on with the check
    d["checked_recall"] = checked
    if checked < vi.RECALL_FLOOR:
        return await _fail(turn, vi.RECALL_CHECK_FAILED)
    d.update({"phase": vi.PHASE_REPLACE, _CHECKED_PARTITIONS: parts["ids"]})
    return None


async def _replace(turn: _Turn) -> str:
    """Move the staging table's parts into the index table, with the state still asking
    for the build. A graph the build kept serving is taken from searches first: the
    turn writes the row with the scan serving, and the swap waits in later turns until
    no search still reads that graph under the row before (`_unserve`), since the
    staging table lacks what writers copied into the index table after the fill. Then,
    with the staging table still holding every partition the recall check passed
    (`_CHECKED_PARTITIONS`), the row is written stamped as a fill, so that an erasure's
    drop waits the swap out, each staging partition replaces the index table's of its
    id, and the index table's partitions it has none for are dropped. A row that moved
    on since the turn read it was written by a pass that overlapped this one, which
    may have swapped the partitions in and dropped them: the turn moves and drops
    nothing, and the row that pass wrote goes on. A staging table that no longer holds
    the checked partitions under an unmoved row lost one with no swap, and the build
    fills it again (`_refill`). The catch-up waits from the stamp the next row writes
    for every write that began before the swap, which may have put its row in the
    partition the swap replaced. The staging rows are dropped once the row says so."""
    plane, env, d = turn.plane, turn.env, turn.detail
    org, namespace = turn.scope
    if vi.GRAPH in d:
        return await _unserve(turn, vi.BUILDING)
    unserved_ms = turn.state.ages_ms.get(vi.GRAPH_UNSERVED_AT)
    if unserved_ms is not None and unserved_ms < unread_after_ms():
        # A search may still read the graph the swap replaces: a row that does not say
        # the checks passed yet says so now.
        if turn.state.detail.get("phase") == vi.PHASE_REPLACE:
            return "waiting"
        return await turn.write(vi.BUILDING)
    ids = await plane.store.partition_ids(org, namespace, model=env.model, staged=True)
    # Read after the partitions: a pass that swaps writes its row before it drops them.
    if not await turn.still_asked(unmoved=True):
        return "waiting"
    if ids != d.get(_CHECKED_PARTITIONS):
        return await _refill(turn)
    await turn.write(vi.BUILDING, vi.FILL_STARTED_AT)
    for pid in ids:
        plane.hooks.check_stop()
        await staging.replace(plane.spec, pid)
    await _drop_partitions(plane, org, namespace, plane.spec.index_table, ids)
    d["phase"] = vi.PHASE_CATCH_UP
    d.pop(_INSERTED, None)  # the catch-up counts what the staging table lacked
    turn.restart_walk()
    written = await turn.write(vi.BUILDING, vi.DROPPED_AT)
    await _drop_partitions(plane, org, namespace, plane.spec.staging_table)
    return written


async def _refill(turn: _Turn) -> str:
    """Send the build back to `fill`: the staging table lost a partition the recall
    check passed, or holds one it did not, and no pass swapped them in, as when a
    retention TTL expired every row of a partition. The walk copies what the staging
    table lacks again, then the merge, the graphs and the checks run anew; a partition
    whose parts all kept their graphs is not asked for them again."""
    d = turn.detail
    for key in (_STAGED_PARTS, _CHECKED_PARTITIONS, _ASKED, "checked_recall"):
        d.pop(key, None)
    d["phase"] = vi.PHASE_FILL
    turn.restart_walk()
    return await turn.write(vi.BUILDING)


def _counted(d: dict[str, Any]) -> dict[str, int]:
    """The sums of the last walk's counts."""
    held = d.get(_COUNTED) or {}
    return {name: int(held.get(name) or 0) for name in vi.COUNT_NAMES}


def candidate_list() -> int:
    """The candidate list the build's reads of a graph keep: the one searches keep
    (`vector_hnsw_ef_search`), so the recall check measures the graph searches read."""
    return max(settings.vector_hnsw_ef_search, vi.CANDIDATE_COUNT)


async def keep_loaded(
    store: IndexStore, org: str, namespace: str, *, model: str
) -> dict[str, float]:
    """Load the namespace's graphs on every replica with one candidate read of a stored
    vector of its index (`IndexStore.warm`): each replica that returned candidates, with
    its clock's time then; none for an index that holds none."""
    if (own := await store.stored_key(org, namespace, model=model)) is None:
        return {}
    return await store.warm(
        org,
        namespace,
        model=model,
        of=own,
        count=vi.CANDIDATE_COUNT,
        candidate_list=candidate_list(),
        seconds=vi.VERIFY_READ_SECONDS,
    )


async def _load_probe(turn: _Turn) -> str:
    """Load the namespace's graphs of the staging table through one candidate read with
    a stored vector; the replica that answered it, '' for a table that holds no
    vector."""
    env, store = turn.env, turn.plane.store
    org, namespace = turn.scope
    own = await store.stored_key(org, namespace, model=env.model, staged=True)
    if own is None:
        return ""
    return await store.staging_load_probe(
        org,
        namespace,
        model=env.model,
        of=own,
        count=vi.CANDIDATE_COUNT,
        candidate_list=candidate_list(),
        seconds=vi.VERIFY_READ_SECONDS,
    )


async def _fail(turn: _Turn, reason: str, *, cause: str = "") -> str:
    """Write the build as failed for `reason`, count it (`failed_builds`), log it with
    the `cause` ClickHouse gave, record the failure in the audit log and drop its
    staging rows. The audit row comes before the drop: no later pass records the
    failure again, and the hourly sweep drops staging rows a failed drop left. A graph
    the build was to replace keeps serving; otherwise the class's scan serves, which the
    audit row names as the status does."""
    plane, d = turn.plane, turn.detail
    org, namespace = turn.scope
    d["reason"] = reason
    serving = d.get(vi.SERVING)
    if serving != vi.HNSW:
        serving = methods.class_scan(graph_class(plane.spec.index_table))
    written = await turn.write(vi.FAILED)
    record_failed(plane.spec.index_name, reason)
    log.warning(
        "vector index build %s/%s failed: %s%s",
        log_value(org),
        log_value(namespace),
        reason,
        f": {log_value(cause[:200])}" if cause else "",
    )
    await plane.hooks.audit(
        BUILD_FAILED_EVENT,
        org=org,
        namespace=namespace,
        actor=plane.spec.actor,
        subject={
            "index": plane.spec.index_name,
            "method": vi.HNSW,
            "reason": reason,
            "recall": d.get("checked_recall"),
            "serving": serving,
        },
    )
    await _drop_partitions(plane, org, namespace, plane.spec.staging_table)
    return written


def record_failed(table: str, reason: str) -> None:
    """Count one build of the index table `table` written as failed for `reason`
    (`failed_builds`): the graph's table for an `hnsw` build, the clustered copy's for
    an `ivf` one."""
    with _FAILED_LOCK:
        _FAILED[(table, reason)] += 1


async def _sample(turn: _Turn) -> tuple[list[Key], int, int, dict[str, tuple[int, int]]]:
    """The sampled keys a recall check has still to search, and what the ones it
    searched found, in all and by leg. A check that a pass's budget cut kept them in the
    detail, and goes on with them while the staging table holds every one. Otherwise the
    check starts: a new sample, with nothing found yet."""
    env, store = turn.env, turn.plane.store
    org, namespace = turn.scope
    held = turn.detail.pop(_RECALL, None)
    left, hits, wanted = vi.kept_sample(held, turn.plane.parse_key)
    # The sample is a row per staging row and the read counts a key once: a key the
    # table holds twice is twice among the kept keys.
    if left and len(set(left)) == await store.staging_held_keys(
        org, namespace, model=env.model, keys=left
    ):
        return left, hits, wanted, vi.kept_legs(held)
    sampled = await store.staging_sample(
        org, namespace, model=env.model, vectors=vi.RECALL_SAMPLE_VECTORS
    )
    return sampled, 0, 0, {}


async def _recall(turn: _Turn) -> float | None:
    """Recall@10 of the staging table's graphs on the namespace's own vectors: each
    sampled vector's nearest keys among its candidates against the exact scan of the
    source table, the vector's own row left out of both. A search takes spare keys
    beyond its page, which the rows whose source row is gone use up, so an exact
    neighbour is found when it is among them. Rows at one distance tie, so a kept key
    as near as the farthest exact neighbour counts as one found
    (`vi.neighbours_found`). A check scores one sample, drawn when it starts, and gives
    a value only once every key of it was searched. None when the pass's budget ran out
    between two vectors: the detail holds the keys still to search and what the others
    found, and the next pass goes on with those keys. An index of more than one leg
    (`Plane.leg_of`) is scored by each leg apart: the value is the lowest leg's, and
    the detail keeps each one's under `RECALL_LEGS`."""
    env, d, store = turn.env, turn.detail, turn.plane.store
    org, namespace = turn.scope
    left, hits, wanted, legs = await _sample(turn)
    for done, own in enumerate(left):
        if done and env.spent():
            d[_RECALL] = {"left": left[done:], "hits": hits, "wanted": wanted}
            if legs:
                d[_RECALL]["legs"] = legs
            return None
        found = await store.staging_nearest_keys(
            org,
            namespace,
            model=env.model,
            of=own,
            count=vi.CANDIDATE_COUNT,
            candidate_list=candidate_list(),
            seconds=vi.VERIFY_READ_SECONDS,
            keys=vi.RECALL_NEIGHBOURS + turn.plane.spare_keys,
        )
        exact = await store.staging_exact_neighbours(
            org,
            namespace,
            model=env.model,
            dim=env.width,
            of=own,
            count=vi.RECALL_NEIGHBOURS,
        )
        got, of = vi.neighbours_found(found, exact)
        hits, wanted = hits + got, wanted + of
        if leg := turn.plane.leg_of(own):
            leg_hits, leg_wanted = legs.get(leg, (0, 0))
            legs[leg] = (leg_hits + got, leg_wanted + of)
    if not legs:
        return vi.recall(hits, wanted)
    by_leg = {leg: vi.recall(*counts) for leg, counts in sorted(legs.items())}
    d[vi.RECALL_LEGS] = by_leg
    return min(by_leg.values())


async def _look(turn: _Turn) -> None:
    """Read a ready index's parts into the detail and its graphs' loaded bytes into the
    pass's count, whether or not they still fit the memory budget (it keeps serving:
    only new builds are held), and warm its graphs on every replica (`_warm`)."""
    env, d, store = turn.env, turn.detail, turn.plane.store
    org, namespace = turn.scope
    parts = await store.parts(org, namespace, model=env.model)
    _record_parts(d, parts, env.width)
    env.ready_graphs[turn.graph] = d[vi.GRAPH_BYTES]
    await _warm(turn)


async def _warm(turn: _Turn) -> None:
    """Load the index's graphs on every replica with one candidate read of a stored
    vector, sent to each replica, and record in the detail which replicas hold them
    (`warm.warmed`): a search reads the graphs only while every replica does. A replica
    the pass found missing the cache is cold unless it answered. A read that passes its
    time limit, one ClickHouse could not answer now (`retry_may_pass`: busy, short of
    shared memory, out of connections or not reached), or a replica that does not answer,
    changes no other entry: a restarted replica is cold by its start, a slow graph read by
    the search's own time limit, and the next pass reads the graphs again. A read that
    fails otherwise, such as on index files a replica cannot read, marks every replica
    cold: searches then take the scan rather than a graph read that fails, and the alert
    on cold indexes fires. Once the pass's budget is spent the turn sends no read and
    records the replicas as if none answered: a read waits for its slowest replica, and
    the turns after it still need their stamps. The cold indexes took their turns first
    (`_turn_order`). A replica that answered and that the pass's replica list lacks
    leaves the list unread for the rest of the pass. The replicas still cold are counted
    for the pass's gauge."""
    env, store = turn.env, turn.plane.store
    org, namespace = turn.scope
    answered: dict[str, float] = {}
    cold: Collection[str] = env.evicted
    if not env.spent():
        try:
            answered = await keep_loaded(store, org, namespace, model=env.model)
        except Exception as e:  # noqa: BLE001 — a failed warm-up costs the graphs at most their warmth, never the index its stamp
            log.warning(
                "vector index warm-up %s/%s failed: %s",
                log_value(org),
                log_value(namespace),
                error_summary(e),
            )
            if not (timed_out(e) or retry_may_pass(e)):
                cold = {*cold, *(turn.detail.get(vi.WARM) or {})}
    reps = env.replicas
    if reps is not None and not answered.keys() <= {r.replica for r in reps}:
        # Statements reach servers the list does not name: a cluster the connected server
        # does not know, behind a balancer over several replicas, or a replica that joined
        # since the list was read. The list vouches for none of them.
        env.replicas = reps = None
    turn.detail[vi.WARM] = warm.warmed(turn.detail, answered, reps, cold)
    env.warmed += 1
    if reps is not None:
        env.cold.update(warm.cold_replicas(turn.detail, reps))


async def _audited(turn: _Turn, *, first: bool = False) -> str:
    """End a walk that reached the last row of the index: build it again when the
    walk's counts hold rows a TTL merge left past their expiry, which the build copies
    none of while the graph keeps serving, or say it is worn, else write `ready` with
    what the walk copied and the dead rows it counted. Neither build begins while a
    process below the staging table's migration is live. Rows that expired while the
    last build ran moved in with its parts and wait for those parts' TTL merge: no
    `expired` build begins until `_ttl_merge_due`. With `first`, the catch-up of a
    build whose parts the staging table moved in: the row says the graph serves, and
    the audit log records that searches moved to it."""
    d = turn.detail
    counts = _counted(d)
    if counts["expired"] and not first and _ttl_merge_due(turn) and not turn.env.staging_live:
        org, namespace = turn.scope
        log.info(
            "vector index %s/%s of %s: %s rows past their expiry, building again",
            log_value(org),
            log_value(namespace),
            turn.plane.spec.index_name,
            counts["expired"],
        )
        return await _begin(turn, vi.BEGAN_EXPIRED)
    if turn.plane.worn(counts, turn.state) and not turn.env.staging_live:
        return await _begin(turn, vi.BEGAN_WORN)
    d.update(missing=turn.copied, dead=counts["dead"])
    # Why the build of this graph began: `auto` for one the discovery queued.
    why = d.get(_BEGAN)
    for key in _PROGRESS_KEYS:
        d.pop(key, None)
    if not first:
        return await turn.write(vi.READY, vi.AUDITED_AT)
    d[vi.SERVING] = vi.HNSW
    written = await turn.write(vi.READY, vi.AUDITED_AT, vi.READY_AT)
    org, namespace = turn.scope
    log.info(
        "vector index build %s/%s ready: %s rows, recall %s",
        log_value(org),
        log_value(namespace),
        d.get("rows"),
        d.get("checked_recall"),
    )
    await turn.plane.hooks.audit(
        METHOD_SERVING_EVENT,
        org=org,
        namespace=namespace,
        actor=turn.plane.spec.actor,
        subject={
            "index": turn.plane.spec.index_name,
            "method": vi.HNSW,
            "reason": why,
            "recall": d.get("checked_recall"),
        },
    )
    return written


def _ttl_merge_due(turn: _Turn) -> bool:
    """Whether the parts the build moved in are `Pass.ttl_grace_s` and an audit period
    old. The rows that expired while it ran moved in with them, and ClickHouse may pick
    the partition's next TTL merge a period after the one before the swap, then run it:
    until then a row past its expiry is not one a TTL merge left, and a build begun for
    it would begin again after each build that runs longer than the grace."""
    moved_ms = turn.state.ages_ms.get(vi.READY_AT)
    return moved_ms is None or moved_ms >= (turn.env.ttl_grace_s + vi.AUDIT_SECONDS) * 1000


def _purge_due(state: IndexState) -> bool:
    """A purge request newer than the build's start, or a windowed one whose window has
    closed: the index may hold copies of vectors whose source rows were deleted."""
    return state.purged_since_start() or state.purge_due_since_start()


async def _verify(turn: _Turn) -> str:
    """Vouch for a ready index again: read its parts, warm its graphs on every replica,
    audit it when an hour has passed, and write the row. That write is
    the stamp a search checks. An audit that finds a purge request newer than the
    build's start, or a windowed one whose window closed, begins the build again, which
    answers every request before its own start, so a namespace rebuilds for purges at
    most once an audit period. The start and not the drop: a write may copy a vector
    between the drop and its stamp. While a process below the staging table's
    migration is live the request waits: the index is vouched for unaudited, and each
    pass finds the request again until a build can begin."""
    d = turn.detail
    audited_ms = turn.state.ages_ms.get(vi.AUDITED_AT)
    due = _CURSOR in d or audited_ms is None or audited_ms >= vi.AUDIT_SECONDS * 1000
    if due and _purge_due(turn.state):
        if not turn.env.staging_live:
            return await _begin(turn, vi.BEGAN_PURGE)
        due = False
    await _look(turn)
    if due:
        done = await _walk(turn, vi.READY, count=True)
        if done is None:
            return "waiting"
        if done:
            return await _audited(turn)
    return await turn.write(vi.READY)


async def _off(plane: Plane, state: IndexState, since_ms: int) -> str:
    """Drop the namespace's partitions and write `off`, once the row that took the
    index from its searches is `since_ms` old, long enough for every writer and every
    search to have read it, and no fill statement can still commit."""
    if since_ms < max(whole_after_ms(), unread_after_ms()):
        return "waiting"
    if await index_state.fill_wait_seconds(plane.spec, state.org, [state.namespace]) > 0:
        return "waiting"
    await _drop(plane, state.org, state.namespace)
    await index_state.write_build(
        plane.spec, state.org, state.namespace, vi.OFF, detail="{}", actor=plane.spec.actor
    )
    return vi.OFF


async def end_move(plane: Plane, state: IndexState, *, disabled: bool = False) -> str | None:
    """The graph side of a namespace's move to a scan or to clusters (`IndexState.move`),
    whose check the plane's own pass runs: once it passed (`ready`), the partitions are
    dropped and the row says `off`, as for a method turned off (`_off`), from the
    `ready` write; an `ivf` build begins only after that. Until then the graph it keeps
    serving is the turn's (`_keep_serving`), but with every index turned off for the
    deployment it stops serving here. Once a failed move's graph stopped serving, or
    from its failure with none, its partitions are dropped, from that write, and the
    row says so (`DROPPED_AT`) and stays `failed`. None when it writes nothing."""
    if state.build == vi.READY:
        return await _off(plane, state, state.build_age_ms)
    if state.serving_graph() is not None:
        if not disabled:
            return None
        plane.hooks.check_stop()
        await rewrite(plane.spec, state, state.build, _unserved(state.detail), vi.GRAPH_UNSERVED_AT)
        return MOVING
    if state.build != vi.FAILED or vi.DROPPED_AT in state.ages_ms:
        return None
    since_ms = state.ages_ms.get(vi.GRAPH_UNSERVED_AT, state.build_age_ms)
    if since_ms < max(whole_after_ms(), unread_after_ms()):
        return "waiting"
    if await index_state.fill_wait_seconds(plane.spec, state.org, [state.namespace]) > 0:
        return "waiting"
    await _drop(plane, state.org, state.namespace)
    await rewrite(plane.spec, state, state.build, state.detail, vi.DROPPED_AT)
    return DROPPED


def lost_move(state: IndexState, cls: VectorClass) -> str | None:
    """The scan or the clusters a namespace's `method` row moves it to
    (`methods.configured`, `vi.MOVE_TARGETS`) when its `build` row was written for no
    move there: by a graph turn that read the state before a set and wrote over the
    move's row, or by a set whose `method` row never followed. None for a row that names
    that method, `off` or none, while an erasure's drop is to come, and for a `queued`
    row young enough to be a set's whose `method` row is still to come. A `brute_force`
    row, which no set of this release writes, is a method turned off (`turn_off`)."""
    if state.method in ("", vi.HNSW, vi.BRUTE_FORCE) or state.build in ("", vi.OFF):
        return None
    if state.reset_pending:
        return None
    target = methods.configured(state.method, cls)
    if target not in vi.MOVE_TARGETS or state.detail.get("method") == target:
        return None
    queued_ms = state.ages_ms.get(vi.QUEUED_AT)
    if state.build == vi.QUEUED and queued_ms is not None and queued_ms < whole_after_ms():
        return None
    return target


async def requeue_move(plane: Plane, state: IndexState, target: str) -> str:
    """Queue again the move to `target` whose `build` row was lost (`lost_move`), as
    `methods.switch` writes a move, with the scan serving until its check passes: no
    pass vouches for a graph the lost row names as a move's, and the writers may have
    stopped copying rows into it since the set. The partitions are then dropped as a
    move's (`end_move`). The state is read again first: `waiting` when the row was
    written for the move meanwhile."""
    with own_write_reads():
        now = await index_state.build_state(plane.spec, state.org, state.namespace)
    if lost_move(now, graph_class(plane.spec.index_table)) != target:
        return "waiting"
    detail, stamp = vi.move_row(target, vi.BRUTE_FORCE, {})
    plane.hooks.check_stop()
    await index_state.write_build(
        plane.spec,
        state.org,
        state.namespace,
        vi.QUEUED,
        detail=json.dumps(detail),
        keep=(vi.FILL_STARTED_AT,),
        stamp=list(stamp),
        actor=plane.spec.actor,
    )
    log.warning(
        "vector index build %s/%s: the move to %s is queued again, its build row %s "
        "having been written over",
        log_value(state.org),
        log_value(state.namespace),
        target,
        now.build,
    )
    return REQUEUED


async def rewrite(
    spec: IndexSpec, state: IndexState, value: str, detail: Mapping[str, Any], *stamp: str
) -> None:
    """Write the namespace's `build` row as `value` with `detail`, over the times the
    row holds (`vi.ROW_TIMES`), which the write keeps as they are, stamped `stamp`."""
    timeless = {k: v for k, v in detail.items() if k not in vi.ROW_TIMES}
    await index_state.write_build(
        spec,
        state.org,
        state.namespace,
        value,
        detail=json.dumps(timeless, sort_keys=True),
        keep=vi.ROW_TIMES,
        stamp=list(stamp),
        actor=spec.actor,
    )


async def turn_off(plane: Plane, state: IndexState) -> str:
    """Drop the partitions of a namespace whose method row holds a scan (`_TURNED_OFF`)
    and write `off`, once every writer and every search has read the method and no fill
    statement can still commit."""
    return await _off(plane, state, state.method_age_ms)


async def disable(plane: Plane, state: IndexState, *, switched_off: bool) -> str:
    """One turn of a namespace whose graph is asked for while the index is turned off
    for the deployment (`switched_off`), or of one with no override whose graph the
    build does not build (`run_once`): drop its partitions and write `off`. A search or
    a write whose process has not read the setting or the state yet may still read the
    index or copy a row into it, so the turn first writes a `building` row, which
    vouches for nothing and names no method, so it asks for no graph of a namespace with
    no override, and drops in a later turn, once every search and every write that
    began before that row has ended and no fill statement can still commit. A build that
    was waiting to drop is at that row already, unless it still asks for its graph with
    the index on: then no writer has stopped copying."""
    at_drop = state.build == vi.BUILDING and state.detail.get("phase") == vi.PHASE_DROP
    # At that row, with no writer copying into the index: it is turned off, or its graph
    # is no longer asked for.
    drops = at_drop and (switched_off or not state.asks_graph())
    if not drops:
        plane.hooks.check_stop()
        await index_state.write_build(
            plane.spec,
            state.org,
            state.namespace,
            vi.BUILDING,
            detail=json.dumps({"phase": vi.PHASE_DROP}),
            keep=(vi.FILL_STARTED_AT,),
            stamp=[vi.STARTED_AT],
            actor=plane.spec.actor,
        )
        return vi.BUILDING
    return await _off(plane, state, state.ages_ms.get(vi.STARTED_AT, 0))


def _fills_staging(state: IndexState) -> bool:
    """Whether the namespace's build may hold rows in the staging table: one that runs
    in it, from its drop to its swap, held or not."""
    phases = (vi.PHASE_DROP, *vi.STAGING_PHASES)
    return (
        state.asks_graph()
        and state.build in (vi.BUILDING, vi.HELD)
        and bool(state.detail.get(vi.STAGING))
        and state.detail.get("phase") in phases
    )


async def sweep(plane: Plane, states: Sequence[IndexState], *, disabled: bool = False) -> int:
    """Drop the partitions of every namespace that holds index rows, no `method` row and
    no `build` row the pass takes to `off` itself, and delete an `off` row with no method
    row beside it: what an erasure of the namespace's state left behind a build, which
    `disable` took to `off`, or a graph of the class default the build turned off. Drop
    the staging rows of every namespace whose build no longer runs in the staging table:
    what a pass stopped between a swap or a failure and its drop left. With the index
    turned off for the deployment, drop again the partitions of every namespace the
    build turned off: a process that had not read the setting may have written index
    rows since. On a plane whose pass checks moves, drop the index table's partitions of
    every namespace whose `build` row is an `ivf` build's own (`_clustered`) and that
    holds index rows: the release before this one took a queued move to `ivf` for its
    own build and left the graph's rows behind. One read of the index table finds the
    namespaces that hold rows, and whether each holds a `method` row
    (`IndexStore.indexed`). How many namespaces it cleared."""
    moves = methods.moves_checked(graph_class(plane.spec.index_table), "")
    swept = 0
    held = {(s.org, s.namespace) for s in states if s.build not in ("", vi.OFF)}
    indexed = await plane.store.indexed()
    for (org, namespace), named in indexed.items():
        if named or (org, namespace) in held:
            # Its graph is asked for, or `disable` drops it once no search reads it.
            continue
        await _drop(plane, org, namespace)
        swept += 1
    filling = {(s.org, s.namespace) for s in states if _fills_staging(s)}
    for org, namespace in await staging.staged(plane.spec):
        if (org, namespace) not in filling:
            await _drop_partitions(plane, org, namespace, plane.spec.staging_table)
            swept += 1
    for state in states:
        if state.build == vi.OFF and not state.method:
            plane.hooks.check_stop()
            # The build's own row: written behind an erasure of the namespace's state, or
            # of a graph of the class default it turned off.
            with governance_journal.not_journalled("vector_index.build"):
                await plane.hooks.delete_build_row(state.org, state.namespace)
            swept += 1
        elif disabled and state.method == vi.HNSW and state.build == vi.OFF:
            await _drop(plane, state.org, state.namespace)
    for state in states:
        if moves and (state.org, state.namespace) in indexed and _clustered(state):
            await _drop_partitions(plane, state.org, state.namespace, plane.spec.index_table)
            swept += 1
    return swept


def _clustered(state: IndexState) -> bool:
    """Whether the namespace's `build` row is an `ivf` build's own, no move, written
    long enough ago that no writer or search still reads a graph under an earlier row:
    no rows of the index table are then of a graph any search reads."""
    return (
        state.method == vi.IVF
        and state.detail.get("method") == vi.IVF
        and state.move() is None
        and state.build_age_ms >= max(whole_after_ms(), unread_after_ms())
    )


def _sweep_due(plane: Plane) -> bool:
    """Whether an hour has passed since the sweep the worker's cursor names. The
    cursor is the pass row's, so another process reads it; the hour is this process's
    clock, which only paces a drop that is safe at any time."""
    try:
        return time.time() - float(plane.hooks.resume_cursor() or 0) >= vi.AUDIT_SECONDS
    except ValueError:
        return True


def _turn_order(state: IndexState, cold: Mapping[tuple[str, str], int]) -> tuple[int, int]:
    """Where a namespace's turn comes in a pass: the indexes a search trusts first, those
    whose graphs some replica has not loaded (`cold`) ahead of the others and the most
    searched first, then the indexes catching up and the builds under way, the held
    builds, the queued ones oldest first, and the rest. A build's or a stale index's
    walk may use the pass's budget, a search stops trusting an index whose stamp is ten
    minutes old, searches of a cold index scan until its graphs are loaded, and the
    oldest queued build takes the first free slot."""
    if state.build == vi.READY and state.fresh():
        searches = cold.get((state.org, state.namespace))
        return (0, -1 - searches) if searches is not None else (0, 0)
    if state.build in (vi.READY, vi.BUILDING) or state.move() is not None:
        return (1, 0)
    if state.held():
        return (2, 0)
    if state.build == vi.QUEUED:
        return (3, -state.ages_ms.get(vi.QUEUED_AT, 0))
    return (4, 0)


def _waiting(outcome: Counter[str], state: str) -> int:
    """The builds of every method a pass left as `state`: the `hnsw` turns' outcome, and
    the other builds' `<method>.<state>`."""
    return sum(n for name, n in outcome.items() if name.rpartition(".")[2] == state)


async def _cold_order(states: Sequence[IndexState], env: Pass) -> dict[tuple[str, str], int]:
    """The ready indexes some replica has not loaded, or that the pass found missing the
    cache, each with the searches it served in the last hour (`warm.read_shares`); none
    for a plane whose graphs no search reads (`Plane.searched`), which reads no count."""
    if not env.plane.searched:
        return {}
    cold = [
        (s.org, s.namespace)
        for s in states
        if s.build == vi.READY
        and s.fresh()
        and (env.evicted or not warm.is_warm(s.detail, env.replicas))
    ]
    if not cold:
        return {}
    shares = await warm.read_shares({org for org, _ in cold})
    return {key: shares.get(key, 0) for key in cold}


def _record_levels(plane: Plane, env: Pass | None, outcome: Counter[str], off: bool) -> None:
    """What the pass read of the memory budget and the waiting builds of every method,
    and, of an index searches read, the graphs its turns left cold on each replica, for
    the gauges. A pass with no namespace to build (`env` None) read neither the budget
    nor the graphs, unless every index is off: the budget is then 0, and so is what the
    graphs take. With the replicas unread every graph it warmed is cold, counted under
    `warm.UNREAD`."""
    graphs = env.ready_graphs if env is not None else {}
    limit: int | None = None
    used: int | None = None
    if off:
        limit = used = 0
    elif env is not None:
        limit, used = env.limit, sum(graphs.values())
    budget.record_levels(
        plane.spec.index_name,
        budget.Levels(
            limit=limit,
            used=used,
            loaded=sum(v for k, v in graphs.items() if k[0] == plane.spec.index_table),
            queued=_waiting(outcome, vi.QUEUED),
            held=_waiting(outcome, vi.HELD),
        ),
    )
    if plane.searched:
        warm.record_cold(plane.spec.index_name, _cold_counts(env))


def _cold_counts(env: Pass | None) -> dict[str, int]:
    """The graphs the pass's turns warmed that stay cold on each replica; every graph
    it warmed, under `warm.UNREAD`, when it could not read the replica list."""
    if env is None:
        return {}
    if env.replicas is None:
        return {warm.UNREAD: env.warmed}
    return {r.replica: env.cold[r.replica] for r in env.replicas}


def _default_asked(cls: VectorClass, states: Sequence[IndexState]) -> bool:
    """Whether a namespace with no override asks for its graph
    (`IndexState.asks_default_graph`) on a plane whose class default's graph is one a
    search reads (`methods.builds_default`). The pass builds such a graph only while no
    process below `vi.DEFAULT_GRAPH_MIGRATION` is live: one reads that graph as
    none, so its writers copy no index row into it and its pass turns it off, and below
    the gate the pass turns it off too."""
    if not methods.builds_default(cls, "", methods.class_default(cls)):
        return False
    return any(s.asks_default_graph() for s in states)


async def run_once(plane: Plane, *, started: float | None = None) -> dict[str, int]:
    """One pass over every namespace that holds a state row. The build builds each
    namespace whose graph is asked for (`IndexState.asks_graph`): by a `method` row that
    says `hnsw`, or with no override while the class default is `hnsw`, its graph is one
    a search reads (`methods.builds_default`: the documents index's) and no process below
    `vi.DEFAULT_GRAPH_MIGRATION` is live (`_default_asked`). With no such
    namespace, and none turned off since its last build, it is the state read alone,
    and hourly the read of the index table's partitions. With every index turned off for
    the deployment no index is built or verified, and every namespace whose graph is
    asked for is turned off as one set to a scan is (`disable`), as is one with no
    override whose graph the build does not build. The plane's other builds then take
    their turns over the same read (`Plane.after_pass`). A worker that runs two planes
    in one pass gives the second the first's `started` (`time.monotonic()`), so both
    share one pass's budget."""
    seed_reasons(plane.spec.index_name, vi.GRAPH_FAIL_REASONS)
    begun = time.monotonic() if started is None else started
    with own_write_reads():
        states = await index_state.build_states(plane.spec)
    outcome: Counter[str] = Counter()
    disabled = budget.switched_off()
    # An org that is not active on this cell gets no build or stamp; turning an index off
    # below only drops it.
    refused = await org_registry.work_refused()
    cls = graph_class(plane.spec.index_table)
    # A move keeps its graph serving only on a plane whose own pass checks it.
    moves = methods.moves_checked(cls, "")
    # The processes are read once for the pass: here while a namespace with no override
    # asks for its graph, which they decide, or else in `read_pass`. Unread, they raise,
    # so the pass neither builds nor drops such a graph. None are read with every index
    # turned off: every graph is turned off then.
    fleet = await read_fleet(plane.spec) if not disabled and _default_asked(cls, states) else None
    by_default = fleet is not None and not fleet.live(vi.DEFAULT_GRAPH_MIGRATION)
    built = {
        (s.org, s.namespace)
        for s in states
        if s.asks_graph() and (s.method == vi.HNSW or by_default)
    }
    indexed = [
        s
        for s in states
        if ((s.org, s.namespace) in built or (moves and _moving(s)))
        and not disabled
        and org_registry.takes_work(s.org, refused)
    ]
    env: Pass | None = None
    if indexed:
        env = await read_pass(plane, states, indexed, refused, fleet, started=started)
        cold = await _cold_order(indexed, env)
        for state in sorted(indexed, key=lambda s: _turn_order(s, cold)):
            try:
                outcome[await advance(state, env)] += 1
            except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their stamp
                plane.hooks.note_failure(e, "vector index build")
                log.warning(
                    "vector index build: %s/%s stays as it is: %s",
                    log_value(state.org),
                    log_value(state.namespace),
                    error_summary(e),
                )
                outcome["errors"] += 1
    for state in states:
        lost = lost_move(state, cls) if moves else None
        if lost is not None:
            outcome[await requeue_move(plane, state, lost)] += 1
        elif moves and state.method != vi.HNSW and state.move() is not None:
            # A move's graph is dropped once its check passed, never while it serves.
            ended = await end_move(plane, state, disabled=disabled)
            if ended is not None:
                outcome[ended] += 1
        elif state.method in _TURNED_OFF and state.build != vi.OFF:
            outcome[await turn_off(plane, state)] += 1
        elif disabled and state.method == vi.HNSW and state.build != vi.OFF:
            outcome[await disable(plane, state, switched_off=True)] += 1
        elif (
            state.method in vi.NO_OVERRIDE
            and state.build not in ("", vi.OFF)
            and (disabled or (state.org, state.namespace) not in built)
        ):
            # A graph of the class default no longer asked for, or one the pass does not
            # build (`_default_asked`).
            outcome[await disable(plane, state, switched_off=disabled)] += 1
    if _sweep_due(plane):
        outcome["swept"] += await sweep(plane, states, disabled=disabled)
        plane.hooks.set_cursor(str(int(time.time())))
    try:
        if plane.after_pass is not None:
            flights = _flights_once(plane, states, env, refused)
            outcome.update(await plane.after_pass(AfterPass(states, begun, refused, flights)))
    finally:
        _record_levels(plane, env, outcome, disabled)
    return dict(outcome)


def _flights_once(
    plane: Plane, states: Sequence[IndexState], env: Pass | None, refused: list[str] | None
) -> PassFlights:
    """The builds in flight as the `hnsw` turns left them (`env`), or read at the first
    call when no turn ran; every call answers the same object, so a slot one later build
    takes is taken for the next."""
    held = [] if env is None else [env.flights]

    async def flights() -> budget.Flights:
        if not held:
            held.append(await pass_flights(plane, states, await _other_states(plane), refused))
        return held[0]

    return flights
