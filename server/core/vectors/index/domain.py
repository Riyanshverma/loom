"""A namespace's vector index: its state slots, the build's values and the bounds a
search and the build agree on, whatever table the index copies.

A state table holds at most one row per namespace and slot. Each slot has one kind of
writer, so no writer overwrites another's fact:

- `method`: the namespace's vector search method, `brute_force`, `hnsw` or `ivf`.
- `reset`: a request to build the index again from an empty partition; its `detail`
  holds the reason.
- `build`: what the index build did: `queued`, `building`, `held`, `ready`, `failed` or
  `off`. Each row of a graph's build says so (`method: hnsw`), which is what asks for
  the graph of a namespace with no `method` override (`asks_graph`). Its `detail` names
  the reset, the model and the width the build is of, holds the walk's cursor, the
  counts of its last checks, the sampled keys a cut recall check has still to search,
  the graphs' loaded bytes and how they were counted, the setting that queues or holds
  the build, and `fill_started_at`, when its last fill statement started, by the state
  store's clock. A build in the staging table says so (`staging`), and `serving` names
  what searches read meanwhile: `hnsw` while the graph of the build it replaces still
  serves, whose figures it keeps under `graph`, the scan otherwise. The row is written
  again each time the build is verified, so its `written_at` says when the index was
  last known whole.
- `build` of a namespace whose method is `ivf`: what its `ivf` build did, `queued`,
  `held`, `clustering`, `verifying`, `ready` or `failed`; its `detail` says `method:
  ivf`. The build's `generation`, `copy` and `table` rows say which centroids reads
  route by, whether the namespace's coded copy is complete, and the band its copy rows
  take (`server/knowledge/app/vector_ivf_build.py`).
- `build` of a move to `exact`, `codes_first` or `ivf` (`move_of`): the check of the
  move, `queued`, `verifying` while a pass's budget cut it, `ready` once it passed or
  `failed` below its floor. Its `detail` names the method under `method` and what
  searches read until the check passes under `serving`; a move from a graph keeps that
  graph's figures under `graph` (`kept_graph`), so it serves until then. A ready move's
  partitions are dropped and its row says `off`, and an `ivf` build begins only after
  that (`server/knowledge/app/vector_method_move.py`).
- `purge`: a request to drop vector copies whose source rows a writer deleted, which
  the build's next audit answers by building the index again (both indexes: the
  document purge writes it too).
- `purge_due`: a windowed request to drop vector copies whose source rows an automatic
  purge deleted, answered by the first audit after its `due_at`, which its `detail`
  holds: automatic purges of a namespace share one rebuild a window.

`written_at` is the row's version: the newest row of a slot wins. A reset takes the
later of the clock of the ClickHouse replica that runs its insert and one millisecond
after the slot's newest row, so the resets of a namespace order as they were written
whatever the replicas' clocks, where the statement's sequentially consistent read sees
every acknowledged insert (ClickHouse Cloud and a single server). Rows of two slots
written on two replicas order by those replicas' clocks. Under the Postgres authority
the document index's state is one Postgres row per slot, written as `pg_state` says; the
functions at the end of this module compute from its rows what ClickHouse's statements
compute in SQL.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

from server.core import naming
from server.core.datetimes import to_naive_utc


@dataclass(frozen=True)
class IndexSpec:
    """The names one plane's index goes by."""

    # The index table and the state table, each `loom.`-qualified.
    index_table: str
    state_table: str
    # The migration a process must run to write every row the index holds: the one that
    # creates the state table, or a later one that adds rows to the index. A build that
    # reports it writes an index row with every source row of a namespace whose method
    # is `hnsw` and runs the erasure step that resets the index. While a process below it
    # is live no build begins or vouches for an index, a search reads no index vouched
    # for before such a process's last beat, and a build begun before that beat begins
    # again.
    migration: int
    # The worker that builds the index, as its registry row names it.
    worker: str
    # The table a build fills and verifies before `REPLACE PARTITION` moves its parts into
    # the index table, `loom.`-qualified, and the migration that creates it, or a later one
    # that changes its columns, no earlier than `migration`: no build begins or moves on
    # while a process below that migration is live.
    staging_table: str
    staging_migration: int
    # Whether the state is Postgres's under the Postgres authority (`pg_state`), in place
    # of `state_table`: the document index's is.
    state_in_postgres: bool = False
    # The migration from which every index row carries its source row's `created_at`,
    # which the index table's TTL reads: a build of a namespace whose rows expire, begun
    # before every live process ran it, is built again once (`BEGAN_UNSTAMPED`). 0: the
    # rows always carried it.
    stamped_migration: int = 0
    # For an index that shares its state table with another, the `<class>/<scope>` its
    # own slots end in (`slot`): its `build` row and its purge requests are its own, and
    # it follows the namespace's `method` row and every `reset` of the bare names, which
    # the other index's writers write. '' for an index whose slots are the bare names.
    own_slots: str = ""

    def slot(self, kind: str) -> str:
        """The name of the index's `kind` row in its state table: the bare name, or
        `<kind>/<own_slots>` for a `build`, `purge` or `purge_due` row of an index that
        has its own (`methods.slot`)."""
        if not self.own_slots or kind in (METHOD, RESET):
            return kind
        return f"{kind}/{self.own_slots}"

    @property
    def index_name(self) -> str:
        """The index table without its database, as `system` tables name it."""
        return self.index_table.removeprefix("loom.")

    @property
    def staging_name(self) -> str:
        """The staging table without its database, as `system` tables name it."""
        return self.staging_table.removeprefix("loom.")

    @property
    def actor(self) -> str:
        """The actor of the rows the build writes."""
        return "process:" + self.worker.replace("_", "-")


METHOD: Final = "method"
RESET: Final = "reset"
BUILD: Final = "build"
PURGE: Final = "purge"
PURGE_DUE: Final = "purge_due"
SLOTS: Final = (METHOD, RESET, BUILD, PURGE, PURGE_DUE)
# The other slots a layered statement writes (`write_slot`), each named as a literal of
# its statement: `<kind>`, `<kind>/<class>` or `<kind>/<class>/<scope>` (`methods.slot`),
# where a scope is '' or an id of letters, digits and `_ . : -`, so no name ends a literal.
_WRITABLE_SLOT: Final = re.compile(r"[a-z_]+(/[a-z_]+(/[A-Za-z0-9_.:-]{0,160})?)?")


def writable_slot(slot: str) -> str:
    """`slot`, as a statement of `write_slot` names it; raises ValueError for a name
    `methods.slot` does not give, or a slot of the index's own (`SLOTS`), which has its
    own writer."""
    if not _WRITABLE_SLOT.fullmatch(slot) or slot in SLOTS:
        raise ValueError(f"no layered statement writes the slot {slot!r}")
    return slot


# How long the first windowed purge request of a namespace waits before the audit
# rebuilds: every automatic purge of the window shares that one rebuild. The window, an
# audit period and a rebuild stay inside the 24 hours a privacy removal's copies may
# outlive it.
# not a setting: bound by those 24 hours
PURGE_WINDOW_SECONDS: Final = 43_200
# The latest an automatic purge's window closes after its removal: the 24 hours less an
# audit period and a rebuild. The document purge worker and the decision cascade pass
# the removal's time plus this as `due_by`.
# not a setting: derived from that bound
PURGE_DUE_BY: Final = timedelta(hours=22)

BRUTE_FORCE: Final = "brute_force"
EXACT: Final = "exact"
CODES_FIRST: Final = "codes_first"
HNSW: Final = "hnsw"
IVF: Final = "ivf"
# The word a `method` row holds for a cleared override: the scope reads its class
# default (`methods.method_for`).
DEFAULT: Final = "default"
# The `method` values of a namespace with no override: no row (''), or a cleared one.
NO_OVERRIDE: Final = ("", DEFAULT)
# The key of a `method` row's `detail` that names who chose the method, and the word it
# holds on a row the upgrade wrote for a namespace from before the staging build, which
# keeps the scan it served (`server/knowledge/app/vector_index_upgrade.py`). A row any
# other writer wrote holds `{}`: an admin's choice.
SOURCE: Final = "source"
UPGRADE: Final = "upgrade"
# The org-level row of the document index's discovery, `methods.slot("discovery",
# "documents")` (`server/knowledge/app/vector_index_discovery.py`), and the keys of its
# `detail` that list the namespaces past the graph minimum it did not queue when it last
# ran: those whose back-fill had not settled, and those whose graph would not have fit
# the memory budget or the org's share of it.
DISCOVERY: Final = "discovery/documents"
WAITING: Final = "waiting"
OVER_BUDGET: Final = "over_budget"
# The migration below which a process reads a graph with no override as none
# (`asks_graph` with no `method` row that says `hnsw`), so its writers copy no index row
# into it: a search reads such a graph only once vouched for after the newest beat of
# such a process (`state.Verified.below_ms`), and the build begins it again once such a
# beat is newer than its row (`build.Pass.below_ms`). The build builds such a graph, the
# discovery queues one, and a set that leaves one asked for or sets another method over
# one writes, only while every live process runs it (`machines.fleet_at`,
# `methods.Switch.default_graph_gated`). tests/unit/test_vector_methods.py ties it to
# the file.
DEFAULT_GRAPH_MIGRATION: Final = 461

# What a `build` row says. A `queued` build waits for a free build slot; a `held` one
# has filled its staging table and waits for room in the memory budget, then for a slot
# to build its graphs or check their recall.
QUEUED: Final = "queued"
BUILDING: Final = "building"
HELD: Final = "held"
READY: Final = "ready"
FAILED: Final = "failed"
OFF: Final = "off"
# The values of a graph build's row, from its queue to its last check: a row of one of
# them whose `detail` names `hnsw` is a graph's build (`builds_graph`).
GRAPH_BUILDS: Final = frozenset({QUEUED, BUILDING, HELD, READY, FAILED})
# What an `ivf` build's row says while it trains and fills (`clustering`) and while it
# checks recall (`verifying`), and what a coded copy's `copy` row an earlier build's
# back-fill wrote says while it walked (`backfilling`), which the copy's count replaces.
CLUSTERING: Final = "clustering"
VERIFYING: Final = "verifying"
BACKFILLING: Final = "backfilling"
# Where a `clustering` or `verifying` build is, in its `detail`: training the centroids,
# copying the rows the copy lacks with their cluster (`PHASE_FILL`), moving the rows of
# no cluster of the generation into one, checking recall (`PHASE_VERIFY`).
PHASE_TRAIN: Final = "train"
PHASE_REWRITE: Final = "rewrite"
# Why a build failed, in its `detail`: its recall check stayed below its floor, the
# mutation that builds a staging table's graphs failed, or an `ivf` build waited too
# long for ClickHouse to apply the deletes of the rows it moved.
RECALL_CHECK_FAILED: Final = "recall_check_failed"
DELETES_UNAPPLIED: Final = "deletes_unapplied"
MATERIALIZE_FAILED: Final = "materialize_failed"
# The reasons a graph build fails for.
GRAPH_FAIL_REASONS: Final = (RECALL_CHECK_FAILED, MATERIALIZE_FAILED)
# The reason a build of the release before this one gave a build it wrote as failed
# for the index cache: this release reads such a row as held.
CACHE_TOO_SMALL: Final = "cache_too_small"
# Why a build is held, in its `detail`, beside the setting that holds it (`LIMIT`); a
# queued build's `detail` names the setting that queues it under the same key.
REASON_BUDGET: Final = "vector_index_budget"
LIMIT: Final = "limit"
# The keys of a `build` row's `detail` that hold its graphs' loaded bytes and how they
# were counted: `observed` (the cache's growth when the build loaded them) or
# `block_capacity` (the allocator's block model of their parts).
GRAPH_BYTES: Final = "graph_bytes"
LOADED_BY: Final = "loaded_by"
# The part sizes the observed loaded bytes are of: merges that change the parts send
# the count back to the model.
OBSERVED_PARTS: Final = "observed_parts"
# Where a `building` build is, in its `detail`: waiting to drop the partitions, copying
# the namespace's rows into the staging table, waiting for its merges, building its
# graphs, checking their recall, moving its parts into the index table, copying what a
# write left out of the index table.
PHASE_DROP: Final = "drop"
PHASE_FILL: Final = "fill"
PHASE_MERGE: Final = "merge"
PHASE_MATERIALIZE: Final = "materialize"
PHASE_VERIFY: Final = "verify"
PHASE_REPLACE: Final = "replace"
PHASE_CATCH_UP: Final = "catch_up"
# The phases whose build keeps rows in the staging table.
STAGING_PHASES: Final = frozenset(
    {PHASE_FILL, PHASE_MERGE, PHASE_MATERIALIZE, PHASE_VERIFY, PHASE_REPLACE}
)
# The phases of a build the memory budget admitted: its graphs take their room from the
# moment ClickHouse is asked for them until the build ends.
ADMITTED_PHASES: Final = frozenset({PHASE_MATERIALIZE, PHASE_VERIFY, PHASE_REPLACE, PHASE_CATCH_UP})
# The keys of a `build` row's `detail` that say the build runs in the staging table, what
# searches read while it is not ready (`HNSW`, or `BRUTE_FORCE` for the scan), and the
# figures of the graph that serves meanwhile.
STAGING: Final = "staging"
SERVING: Final = "serving"
GRAPH: Final = "graph"
# The figures of a ready index that a build, or a move to another method, keeps under
# `GRAPH` while the graph serves: its rows, rescoring estimate, rows by partition, loaded
# bytes, how they were counted and the part sizes an observed figure is of.
GRAPH_FACTS: Final = (
    "rows",
    "estimate",
    "partition_rows",
    GRAPH_BYTES,
    LOADED_BY,
    OBSERVED_PARTS,
)
# The methods a namespace moves to whose `build` row is a check of the move: its detail
# names the method under `method` and what searches read until the check passes under
# `SERVING` (`move_of`).
MOVE_TARGETS: Final = (EXACT, CODES_FIRST, IVF)
# The values of a move's `build` row while the method it moves from serves: queued, its
# check cut by a pass's budget, or failed.
MOVE_HOLDING: Final = frozenset({QUEUED, VERIFYING, FAILED})
# The key of a `build` row's `detail` that holds, per ClickHouse replica, when the build
# last found the index's graphs loaded there (`server/core/vectors/index/warm.py`).
WARM: Final = "warm"

# Why an index is built again.
RESET_ERASURE: Final = "erasure"
RESET_REEMBED: Final = "reembed"
# The method was set to `hnsw`, or set again on a failed build.
RESET_SET: Final = "set"
# `loom reconcile` after a restore of either store, where one holds an index's state and the
# other its partitions.
RESET_RESTORE: Final = "restore"
# The build's discovery queued the graph of a document namespace that follows the class
# default once it passed the graph minimum (`server/knowledge/app/vector_index_discovery.py`).
RESET_AUTO: Final = "auto"
# Why a build began again without a reset, as the build counts it: its dead rows
# passed the plane's bound, a purge request came after its start, the build row it
# found names another model or width or is older than a process below the migration,
# or a release before the staging table wrote it in the middle of a build; its rows
# outlived their expiry by the time a TTL merge of the index table may take, or its rows
# expire and it began before they carried their source row's time
# (`IndexSpec.stamped_migration`).
BEGAN_WORN: Final = "worn"
BEGAN_PURGE: Final = "purge"
BEGAN_STALE: Final = "stale"
BEGAN_STAGING: Final = "staging"
BEGAN_EXPIRED: Final = "expired"
BEGAN_UNSTAMPED: Final = "unstamped"
# The key of a `build` row's `detail` that says the build began once every live process
# gave its index rows their source row's time.
STAMPED: Final = "stamped"
# An erasure's reset says whether its partition drop is still to come, so a saga that
# stopped between the drop and its second reset writes that reset when it resumes.
DROP_PENDING: Final = "pending"
DROP_DONE: Final = "done"

# How long a process serves the state it read. An index is whole only once this
# period and a write's time limit have passed since its method row changed.
# not a setting: the wait before an index is called whole is derived from it.
STATE_CACHE_SECONDS: Final = 30.0
# How long after its start a fill statement of the index build can still commit. A drop
# that must not be followed by what such a statement read waits this long from the fill
# start. The statement itself is stopped sooner than this, by `FILL_COMMIT_MARGIN_SECONDS`.
# not a setting: the fill statement and every wait before a drop share it.
FILL_TIME_LIMIT_SECONDS: Final = 120
# How long a training of an earlier build's copy back-fill may run past the latest time
# its sample's read may end.
# not a setting: with that read it bounds the training's start to its write
COPY_TRAIN_SECONDS: Final = 60
# How long after a start that a coded copy's `copy/documents` row records, of a batch or
# of a training of an earlier build's back-fill, it can still write: the fill limit, and
# a training's own time on top of the sample's read. An erasure waits it out before it
# deletes copy rows or forgets clusters.
# not a setting: derived from those two
COPY_FILL_LIMIT_SECONDS: Final = FILL_TIME_LIMIT_SECONDS + COPY_TRAIN_SECONDS
# How much sooner than FILL_TIME_LIMIT_SECONDS a statement the build stamps as a fill (a
# fill, or the swap of a staging partition) is stopped. A drop waits that limit from the
# stamp, which is written before the statement begins, and a statement stopped at its
# own limit has ended, with no part left to commit, by then.
# not a setting: the wait before a drop is derived from the same limit.
FILL_COMMIT_MARGIN_SECONDS: Final = 20
# Such a statement's limit, in ClickHouse and in this process: the client drops a
# statement at its class deadline unless a scope names another.
FILL_SECONDS: Final = FILL_TIME_LIMIT_SECONDS - FILL_COMMIT_MARGIN_SECONDS
# The key of a `build` row's `detail` that holds the start of its last fill statement.
FILL_STARTED_AT: Final = "fill_started_at"
# The other times a `build` row's `detail` holds, each the state store's clock when
# the row that set it was written: when the build began, when it dropped the
# partitions or moved the staging parts in, when it was first ready, when its last
# audit ended, when it was queued, when the staging table's part count last fell, when
# the graph that serves beside the build was last vouched for, and when searches
# turned from that graph to the scan.
STARTED_AT: Final = "started_at"
DROPPED_AT: Final = "dropped_at"
READY_AT: Final = "ready_at"
AUDITED_AT: Final = "audited_at"
QUEUED_AT: Final = "queued_at"
PARTS_AT: Final = "parts_at"
GRAPH_VERIFIED_AT: Final = "graph_verified_at"
GRAPH_UNSERVED_AT: Final = "graph_unserved_at"
BUILD_TIMES: Final = (
    STARTED_AT,
    DROPPED_AT,
    READY_AT,
    AUDITED_AT,
    QUEUED_AT,
    PARTS_AT,
    GRAPH_VERIFIED_AT,
    GRAPH_UNSERVED_AT,
)
# Every time a `build` row's `detail` holds, each written by the state store from its
# own clock (ClickHouse's, or Postgres's under the Postgres authority): a write keeps
# them as the row holds them.
ROW_TIMES: Final = (FILL_STARTED_AT, *BUILD_TIMES)

# Provisional, until a measurement on a corpus of production size pins them.
# The rows a candidate read may fetch at full precision before a search scans instead.
# not a setting: the build and the search must agree on it.
RESCORING_BOUND_ROWS: Final = 40_000
# The recall@10 a build must reach on the namespace's own vectors, against the exact scan;
# on each leg of an index of more than one, whose recall by leg a `build` row's `detail`
# holds under `RECALL_LEGS`.
RECALL_FLOOR: Final = 0.95
RECALL_LEGS: Final = "checked_recall_legs"
# The recall@10 an `ivf` build must reach before reads route through its clusters, and a
# move to a scan or to clusters before reads take it.
RECALL_FLOOR_METHOD: Final = 0.95
# How long the staging table's part count may stay where it is before the build builds
# a graph for each of the parts it has: merges that no longer lower it are not coming.
# not a setting: it bounds a build's wait, never what it serves.
MERGE_SETTLE_SECONDS: Final = 600
# How long after its creation a mutation that builds the staging table's graphs may
# still fail an attempt before the build fails: ClickHouse tries a failed attempt again
# and clears its reason once one succeeds, so an earlier failure may pass.
# not a setting: it bounds a build's wait, never what it serves.
MATERIALIZE_FAIL_SECONDS: Final = 3600

# What a candidate read asks for at the default page.
CANDIDATE_COUNT: Final = 160
# The rows ClickHouse reads at full precision from a part with a graph: sixteen for
# each candidate, the granule a candidate's row is in.
# not a setting: the table's granule and the candidate count give it.
RESCORED_ROWS_PER_GRAPH: Final = 16 * CANDIDATE_COUNT
# How many stored vectors the recall check searches, and how many neighbours of each.
RECALL_SAMPLE_VECTORS: Final = 30
RECALL_NEIGHBOURS: Final = 10
# A search trusts a `ready` row this long after it was written.
# not a setting: the build and the search must agree on it.
STAMP_FRESH_SECONDS: Final = 600
# How often a ready index is compared with the namespace's live source rows.
# not a setting: it is the longest a live row stays out of an index.
AUDIT_SECONDS: Final = 3600
# The time limit of the candidate read that verifies a ready index. It is longer than a
# search's: the read loads the graph on the replica it reaches.
# not a setting: the build's reads of the graph share it.
VERIFY_READ_SECONDS: Final = 60

# The fewest candidates a search's read through an index asks for, whatever its page:
# `vector_hnsw_rescore_multiplier` per row of the page sets the rest.
CANDIDATE_FLOOR: Final = 60
# The longest time limit a search's candidate read can have: the upper bound of
# `vector_index_read_timeout_ms` (tests/unit/test_vector_index_warm.py checks that the
# search hold covers the setting's bound).
# not a setting: every wait for searches to leave an index is derived from it.
SEARCH_READ_MAX_SECONDS: Final = 5
# How much longer than ClickHouse's own limit this process waits for a search's
# candidate read, so the server's timeout, not the client's, ends a slow read.
# not a setting: a margin over the setting's limit.
SEARCH_READ_MARGIN_SECONDS: Final = 0.25
# The time limit of a search's read through a namespace's clusters or its coded copy,
# which loads no graph: within the longest limit of a graph read.
# not a setting: a search that passes it is answered by the scan.
SEARCH_READ_SECONDS: Final = 1
# How long after a state row stops vouching for an index a search may still read it:
# the search's state can be one cache period old, and its candidate read runs its time
# limit, at most the setting's bound and the margin. A drop of partitions a search may
# trust waits this long after that row.
# not a setting: the bounds it is derived from give it.
SEARCH_HOLD_SECONDS: Final = (
    STATE_CACHE_SECONDS + SEARCH_READ_MAX_SECONDS + SEARCH_READ_MARGIN_SECONDS
)
# How long a process ranks a namespace by brute force after a read of its index failed.
# not a setting: it bounds the searches a broken index slows.
INDEX_SKIP_SECONDS: Final = 30.0
# How long a filter count of a namespace plans the searches that send the same filters,
# with the values they name, whatever their query.
# not a setting: a stale count costs a filtered read its refill or its scan, never a row.
FILTER_SHARE_SECONDS: Final = 60.0
# The time a filter count may take, in ClickHouse. Past it a document count stops where
# it is (`timeout_overflow_mode = 'break'`) and gives the share of the rows it read. A
# memory count fails instead and its shares are unknown: the filters it weighs are the
# leading columns of its table's sort key, so the rows a stopped count read are those of
# the agents and users that sort first.
# not a setting: a planning budget, which a stopped count only makes rougher.
FILTER_COUNT_SECONDS: Final = 0.25

# Why a search ranked a namespace other than by its method: a namespace whose method is
# `hnsw` or `ivf` by its scan, or any namespace by the exact scan. The build or the
# coded copy is not ready, or the build is of another reset, model or width.
SKIP_BUILDING: Final = "building"
# The indexes' parts hold too many rows to rescore for the request's candidates.
SKIP_MERGING: Final = "merging"
# The request's filters leave too small a share of the namespace's rows for its graph,
# or narrow a namespace read through its clusters; a source of the namespace is
# withheld, the caller's label condition leaves rows of a clustered namespace out, the
# request reads hidden chunks, or a filtered read of the graph came back short.
# So is a memory read's short page: the terms every memory search carries (the clock's,
# a head's state) filter what its graph proposes.
SKIP_FILTERED: Final = "filtered"
# The request asks for more candidates than a read through an index asks for.
SKIP_PAGE_SIZE: Final = "page_size"
# The request asks for brute force.
SKIP_REQUESTED: Final = "requested"
# No `ready` row vouches for the index: its stamp is stale or older than the beat of a
# process below the migration, or the state or the fleet could not be read.
SKIP_UNVERIFIED: Final = "unverified"
# A read of the index failed, passed its time limit or returned a short page.
SKIP_FAILED: Final = "failed"
# The request reads the chunks live at a past record time, which no index holds.
SKIP_VERSION_RESOLVED: Final = "version_resolved"
# The label removals the request does not hold leave too small a share of the
# namespace's rows for the graph, or a read under them alone came back short.
SKIP_PERMISSION: Final = "permission"
# A replica has not loaded the graph since it started, or missed it in its cache since it
# was loaded, or a read of the graph passed `vector_index_read_timeout_ms`.
SKIP_COLD: Final = "cold"
# A document namespace that follows the class default, `hnsw`, holds fewer chunks than
# `knowledge_vector_index_min_chunks`: no graph is built for it.
SKIP_BELOW_MIN: Final = "below_min_size"
SKIP_REASONS: Final = (
    SKIP_BUILDING,
    SKIP_MERGING,
    SKIP_FILTERED,
    SKIP_PAGE_SIZE,
    SKIP_REQUESTED,
    SKIP_UNVERIFIED,
    SKIP_FAILED,
    SKIP_VERSION_RESOLVED,
    SKIP_PERMISSION,
    SKIP_COLD,
    SKIP_BELOW_MIN,
)
# The reasons an answer names in `degraded`: the others are how the method works.
NOTED_SKIPS: Final = frozenset({SKIP_UNVERIFIED, SKIP_FAILED})

# The namespaces whose document vectors the coded copy (`loom.chunk_ivf`) is to hold,
# each with its rows: every namespace but a derived shadow (which the copy never holds,
# `vector_copy.holds`) holding live chunk rows of the model bound as `{model:String}`
# that carry a vector. The daily count of the copies reads these namespaces, and the
# upgrade's fill copies the same ones (`prechecks.copy_backfill_complete`), so the
# statement is one constant. It reads narrow columns only: no vector.
COPY_NAMESPACES: Final = (
    "SELECT org, namespace, count() AS n FROM loom.chunks "
    "WHERE embedding_model = {model:String} AND embedding_dim > 0 "
    f"AND doc_superseded_at IS NULL AND NOT {naming.shadow_name_sql()} "
    "GROUP BY org, namespace"
)

# A pending window that closes this little after a request's `due_by` counts as no
# later: two hosts' clocks never write a row a call.
# not a setting: a bound on the clock difference between hosts
_DUE_SKEW_MS: Final = 60_000

# What a walk counts of the index rows of a range: how many, their distinct keys, the
# dead rows among them, whose source row is no longer live, and in a namespace whose rows
# expire the rows past their expiry by longer than a TTL merge of the index table may
# take to remove them. A row past its expiry is never dead: it leaves by that merge, or
# by the build its count begins.
COUNT_NAMES: Final = ("n", "keys", "dead", "expired")
# A row's expiry, `{days}` after its `created_at`, widened to DateTime64: DateTime ends
# in 2106, so a window of a century computed on it wraps. `{days}` is a UInt32: the
# deployment's windows have no upper bound, and a UInt16 parameter wraps past 65,535.
_EXPIRY_SQL: Final = "toDateTime64(created_at, 0) + toIntervalDay({days:UInt32})"
# UNEXPIRED_SQL: the row has not reached its expiry. OVERDUE_SQL: the row is `{grace}`
# seconds past it.
UNEXPIRED_SQL: Final = f"{_EXPIRY_SQL} > now()"
OVERDUE_SQL: Final = f"{_EXPIRY_SQL} + toIntervalSecond({{grace:UInt32}}) <= now()"


def count_columns(dead: str, expiring: bool) -> str:
    """The `dead` and `expired` columns of a walk's count (`COUNT_NAMES`), where `dead`
    is the store's test of a dead row. With `expiring` a row past its expiry is never
    dead, and `expired` counts the rows `{grace}` seconds past it; else it is 0."""
    if expiring:
        return f"countIf({UNEXPIRED_SQL} AND {dead}) AS dead, countIf({OVERDUE_SQL}) AS expired"
    return f"countIf({dead}) AS dead, 0 AS expired"


def expiry_params(days: int, grace_s: int | None = None) -> dict[str, int]:
    """The parameters of the expiry terms in a namespace whose rows expire `days` after
    their `created_at`, with `OVERDUE_SQL`'s `grace_s` when given; none when they never
    expire (0), whose statements hold no such term."""
    if not days:
        return {}
    return {"days": days} if grace_s is None else {"days": days, "grace": grace_s}


class Move(NamedTuple):
    """A move of a namespace's searches to a scan or to clusters, as its `build` row
    names it: the method moved to, and the method searches read until the move's
    recall check passes (the target itself once it has)."""

    target: str
    serving: str


def move_of(build: str, detail: Mapping[str, Any]) -> Move | None:
    """The move a `build` row, `build` with `detail`, checks (`MOVE_TARGETS`): queued,
    verifying or failed with another method serving, or ready once its check passed.
    None for any other row: a graph build's, an `ivf` build's, or a queued row whose
    method already serves, a failed build set again."""
    target, serving = detail.get("method"), detail.get(SERVING)
    if target not in MOVE_TARGETS or not isinstance(serving, str) or not serving:
        return None
    if build == READY or (build in MOVE_HOLDING and serving != target):
        return Move(str(target), serving)
    return None


def move_row(
    target: str, serving: str, kept: Mapping[str, Any]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """The `detail` and the stamps of the `queued` `build` row of a move to `target`
    (`move_of`): what serves until its check passes, `serving`, but the scan for a graph
    whose figures `kept` lacks, and what the row keeps of that graph (`kept_graph`).
    Stamped queued, and begun, now, unless the kept graph began serving earlier."""
    if serving == HNSW and GRAPH not in kept:
        serving = BRUTE_FORCE
    stamps = (QUEUED_AT,) if STARTED_AT in kept else (QUEUED_AT, STARTED_AT)
    return {"method": target, SERVING: serving, **kept}, stamps


# Every insert into an index table or its staging table: the write waits for its rows,
# and the graph is left to a merge.
INDEX_INSERT_SETTINGS: Final[dict[str, Any]] = {
    "async_insert": 0,
    "wait_for_async_insert": 1,
    "materialize_skip_indexes_on_insert": 0,
}
# Every read of a source table under `FINAL`: the row predicate stays after the collapse.
SOURCE_SETTINGS: Final[dict[str, Any]] = {
    "optimize_move_to_prewhere_if_final": 0,
    "use_skip_indexes_if_final": 0,
}


def graph_read_settings(count: int, candidate_list: int, seconds: float) -> dict[str, Any]:
    """What a read through an index's graph of `count` candidates, its `LIMIT`, is sent
    with: the candidates rescored from the table's own column, and ClickHouse's time
    limit, past which it throws. ClickHouse reads no graph for a `LIMIT` above
    `max_limit_for_vector_search_queries` and scans instead, without saying so: each
    read allows its own."""
    return {
        "vector_search_with_rescoring": 1,
        "hnsw_candidate_list_size_for_search": candidate_list,
        "max_limit_for_vector_search_queries": count,
        "max_execution_time": seconds,
        "timeout_overflow_mode": "throw",
    }


def serving_graph(build: str, detail: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The figures of the graph that keeps serving while the namespace's build, `build`
    with `detail`, is not ready (`SERVING`, `GRAPH`); None when the scan serves
    meanwhile."""
    graph = detail.get(GRAPH)
    if build == READY or detail.get(SERVING) != HNSW or not isinstance(graph, dict):
        return None
    return graph


def admitted(build: str, detail: Mapping[str, Any]) -> bool:
    """Whether `build` with `detail` is a build in the staging table that the memory
    budget admitted (`ADMITTED_PHASES`): its own graphs take their room."""
    phase = detail.get("phase")
    return build == BUILDING and bool(detail.get(STAGING)) and phase in ADMITTED_PHASES


def builds_graph(build: str, detail: Mapping[str, Any]) -> bool:
    """Whether a `build` row, `build` with `detail`, is of a graph's build: one of
    `GRAPH_BUILDS` whose detail names `hnsw`. The index build names it in each row it
    writes; a row that drops a graph (`disable`), `off` and a row of another method's
    build name none."""
    return build in GRAPH_BUILDS and detail.get("method") == HNSW


def asks_graph(method: str, *, reset: bool, graph_build: bool) -> bool:
    """Whether a namespace's graph is asked for, from its `method` row's value ('' with
    none), whether it holds a reset and whether its `build` row is of a graph's build
    (`builds_graph`): its method row says `hnsw`, or it holds no override (no row, or
    `DEFAULT`) and a graph's build that a reset came with. A set of the class default and
    the build's discovery write the reset before the build row, and an erasure of the
    namespace's state deletes both, so a build row a pass wrote behind that erasure asks
    for nothing."""
    if method == HNSW:
        return True
    return method in NO_OVERRIDE and reset and graph_build


def room_bytes(build: str, detail: Mapping[str, Any]) -> int:
    """The loaded bytes the namespace's graphs take in the cache, as `build` with `detail`
    recorded them: the graph a search reads, the one a build keeps serving while it does,
    and beside it an admitted build's own graphs, which the build loads while that graph
    still serves."""
    graph = serving_graph(build, detail)
    own = graph_bytes(detail.get(GRAPH_BYTES)) if graph is None or admitted(build, detail) else 0
    return own + (0 if graph is None else graph_bytes(graph.get(GRAPH_BYTES)))


class IndexState(NamedTuple):
    """What the state table holds for one namespace, as the index build reads it: the
    newest row of each slot, with every age computed by the state store from its own
    clock. A slot with no row reads as its empty value."""

    org: str
    namespace: str
    method: str
    method_age_ms: int
    # The version of the newest reset, in milliseconds; 0 with none.
    reset: int
    # That reset is an erasure's whose partition drop is still to come.
    reset_pending: bool
    build: str
    build_age_ms: int
    detail: dict[str, Any]
    # Milliseconds since each of BUILD_TIMES the build row holds.
    ages_ms: dict[str, int]
    # When the build row was written, by the state store's clock; None with no build row.
    build_written_at: datetime | None = None
    # The newest reset's reason, '' with none.
    reset_reason: str = ""
    # Milliseconds since the newest purge request; None with none.
    purge_age_ms: int | None = None
    # Milliseconds since the newest windowed purge request; None with none.
    purge_due_age_ms: int | None = None
    # Milliseconds since that request's `due_at`, on the state store's clock: negative
    # while its window is open; None when it holds none that reads.
    purge_due_past_ms: int | None = None

    def _since_start(self, age_ms: int | None) -> bool:
        started = self.ages_ms.get(STARTED_AT)
        return age_ms is not None and (started is None or age_ms < started)

    def purged_since_start(self) -> bool:
        """Whether a purge request came after the build began: the index may hold a
        copy of a vector its source row no longer has."""
        return self._since_start(self.purge_age_ms)

    def purge_due_since_start(self) -> bool:
        """Whether a windowed purge request came after the build began and its window
        closed; a `due_at` that does not read counts as closed."""
        if not self._since_start(self.purge_due_age_ms):
            return False
        return self.purge_due_past_ms is None or self.purge_due_past_ms >= 0

    def purge_pending(self) -> bool:
        """Whether a purge or a windowed purge request came after the build began: a
        rebuild to come already answers a later windowed request."""
        return self.purged_since_start() or self._since_start(self.purge_due_age_ms)

    def purge_due_by(self, due_by_ms: int) -> bool:
        """Whether a windowed request after the build's start closes no later than
        `due_by_ms` from now (within a minute, for the hosts' clocks)."""
        if not self._since_start(self.purge_due_age_ms) or self.purge_due_past_ms is None:
            return False
        return -self.purge_due_past_ms <= due_by_ms + _DUE_SKEW_MS

    def asks_graph(self) -> bool:
        """Whether the namespace's graph is asked for (`asks_graph`)."""
        return asks_graph(
            self.method, reset=self.reset > 0, graph_build=builds_graph(self.build, self.detail)
        )

    def asks_default_graph(self) -> bool:
        """Whether the graph is asked for with no `method` row that says `hnsw`: one of a
        namespace with no override, which a process below `DEFAULT_GRAPH_MIGRATION` reads
        as none."""
        return self.method != HNSW and self.asks_graph()

    def below_ms(self, below_age_ms: int, default_age_ms: int) -> int:
        """Of the ages of the newest beats of a process below the index's migration and
        of one below `DEFAULT_GRAPH_MIGRATION`, that of a process that writes no index
        row of this graph: the second for a graph asked for with no `hnsw` method row
        (`asks_default_graph`), which such a process reads as none. A search's stamp
        check and the build's both take it (`state.Verified.below_ms`,
        `build.Pass.below_ms`)."""
        return default_age_ms if self.asks_default_graph() else below_age_ms

    def names(self, *, model: str, width: int) -> bool:
        """Whether the build row is of the newest reset, this model and this width."""
        d = self.detail
        return (d.get("reset"), d.get("model"), d.get("width")) == (self.reset, model, width)

    def fresh(self, *, later_ms: int = 0) -> bool:
        """Whether the build row is one a search still trusts, `later_ms` after the
        state was read: it was written in the last ten minutes."""
        return self.build_age_ms + later_ms <= STAMP_FRESH_SECONDS * 1000

    def serving_graph(self) -> Mapping[str, Any] | None:
        """The figures of the graph that keeps serving while a build of the namespace
        is not ready (`serving_graph`); None when the scan serves meanwhile."""
        return serving_graph(self.build, self.detail)

    def admitted(self) -> bool:
        """Whether the row is of a build the memory budget admitted (`admitted`)."""
        return admitted(self.build, self.detail)

    def move(self) -> Move | None:
        """The move to a scan or to clusters the build row checks (`move_of`)."""
        return move_of(self.build, self.detail)

    def room_bytes(self) -> int:
        """The loaded bytes the namespace's graphs take in the cache (`room_bytes`)."""
        return room_bytes(self.build, self.detail)

    def graph_facts(self) -> Mapping[str, Any]:
        """What the build recorded of the graph a search reads: the serving graph's while
        one serves beside a build, else the row's own."""
        graph = self.serving_graph()
        return self.detail if graph is None else graph

    def refusal(self, *, model: str, width: int, below_age_ms: int, later_ms: int = 0) -> str:
        """Why a search of `model` at `width` may not read the index, `later_ms` after
        the state was read; '' when it may. `below_age_ms` is the age, at that read, of
        the newest beat of a process that writes no index row of this graph (`below_ms`).
        A search reads an index whose graph is asked for (`asks_graph`), or whose move to
        another method keeps its graph serving, and whose build row names the newest
        reset, the model and the width, with no erasure's drop to come: a `ready` row
        written in the last ten minutes and after that beat, or a row of a build or a move
        that keeps the graph serving (`serving_graph`), vouched for in the last ten minutes
        and after that beat."""
        graph = self.asks_graph() or self.serving_graph() is not None
        if not graph or self.reset_pending or not self.names(model=model, width=width):
            return SKIP_BUILDING
        if self.build == READY:
            age_ms: int | None = self.build_age_ms
        elif self.serving_graph() is not None:
            age_ms = self.ages_ms.get(GRAPH_VERIFIED_AT)
        else:
            return SKIP_BUILDING
        if (
            age_ms is None
            or age_ms + later_ms > STAMP_FRESH_SECONDS * 1000
            or age_ms >= below_age_ms
        ):
            return SKIP_UNVERIFIED
        return ""

    def rescored_rows(self) -> int:
        """The rows a candidate read of `CANDIDATE_COUNT` candidates fetches at full
        precision, as the build last recorded them for the graph a search reads
        (`graph_facts`); the bound itself where the row holds no count, so a search of
        it scans."""
        estimate = self.graph_facts().get("estimate")
        if isinstance(estimate, int) and not isinstance(estimate, bool) and estimate >= 0:
            return estimate
        return RESCORING_BOUND_ROWS

    def counted_rows(self) -> int:
        """The index rows the build counted of the graph a search reads (`graph_facts`)
        when it last wrote the row; 0 where the row holds no count. The index table
        loses rows by a partition drop, or by a TTL merge of expired rows, so an index
        that returns fewer is not the one the row vouches for, or its retention emptied
        it."""
        rows = self.graph_facts().get("rows")
        return rows if isinstance(rows, int) and not isinstance(rows, bool) and rows > 0 else 0

    def failed_for_cache(self) -> bool:
        """Whether a build of the release before this one wrote the row as failed for
        the index cache."""
        return self.build == FAILED and self.detail.get("reason") == CACHE_TOO_SMALL

    def held(self) -> bool:
        """Whether the build is held for the memory budget: a `held` row, or one failed
        for the index cache (`failed_for_cache`)."""
        return self.build == HELD or self.failed_for_cache()

    def loaded_bytes(self) -> int | None:
        """The graphs' loaded bytes the row records as the namespace's own; None when
        it records none. Only a row this release wrote says how it counted them
        (`LOADED_BY`). A build of the release before this one recorded the serialized
        bytes, and in a row it failed for the index cache the sum of every graph of the
        deployment. While a graph serves beside a build, its own figure."""
        facts = self.graph_facts()
        if facts.get(LOADED_BY) is None:
            return None
        return graph_bytes(facts.get(GRAPH_BYTES))


def index_state(row: Mapping[str, Any]) -> IndexState:
    """One row of the build's state read as an `IndexState`. A `detail` that is not a
    JSON object reads as empty, so its build names no reset and is built again."""
    try:
        detail = json.loads(row.get("build_detail") or "{}")
    except ValueError:
        detail = {}
    return IndexState(
        org=str(row["org"]),
        namespace=str(row["namespace"]),
        method=str(row.get("method") or ""),
        method_age_ms=int(row.get("method_age_ms") or 0),
        reset=int(row.get("reset") or 0),
        reset_pending=bool(row.get("reset_pending")),
        build=str(row.get("build") or ""),
        build_age_ms=int(row.get("build_age_ms") or 0),
        detail=detail if isinstance(detail, dict) else {},
        ages_ms={
            key: int(row[f"{key}_age_ms"])
            for key in BUILD_TIMES
            if row.get(f"{key}_age_ms") is not None
        },
        build_written_at=row.get("build_written_at") if row.get("build") else None,
        reset_reason=str(row.get("reset_reason") or ""),
        purge_age_ms=_ms(row.get("purge_age_ms")),
        purge_due_age_ms=_ms(row.get("purge_due_age_ms")),
        purge_due_past_ms=_ms(row.get("purge_due_past_ms")),
    )


def kept_graph(state: IndexState) -> dict[str, Any]:
    """What a move away from the namespace's graph keeps of it in its `build` row, so
    the graph serves until the move's check passes: the reset, model and width it is
    of, its figures under `GRAPH`, its replicas' warm-ups, and when a pass last vouched
    for it (`GRAPH_VERIFIED_AT`, by the state store's clock): its ready row's time, or
    the stamp of the graph a build or a move keeps serving, with that one's start
    (`STARTED_AT`), from which it serves for an audit period. None of it for a graph of
    an older reset, with an erasure's drop to come, or that no pass vouched for in the
    last ten minutes: no search reads it."""
    d = state.detail
    if state.reset_pending or d.get("reset") != state.reset:
        return {}
    fresh_ms = STAMP_FRESH_SECONDS * 1000
    verified_ms = state.ages_ms.get(GRAPH_VERIFIED_AT)
    if state.build == READY and state.build_written_at is not None and state.fresh():
        facts: Mapping[str, Any] = d
        vouched = stamp_text(state.build_written_at)
    elif (
        (graph := state.serving_graph()) is not None
        and verified_ms is not None
        and verified_ms <= fresh_ms
        and json_text(d, GRAPH_VERIFIED_AT)
    ):
        facts, vouched = graph, json_text(d, GRAPH_VERIFIED_AT)
    else:
        return {}
    kept: dict[str, Any] = {key: d[key] for key in ("reset", "model", "width") if key in d}
    kept[GRAPH] = {key: facts[key] for key in GRAPH_FACTS if key in facts}
    if WARM in d:
        kept[WARM] = d[WARM]
    kept[GRAPH_VERIFIED_AT] = vouched
    if facts is not d and json_text(d, STARTED_AT):
        kept[STARTED_AT] = json_text(d, STARTED_AT)
    return kept


def _ms(value: Any) -> int | None:
    return None if value is None else int(value)


def kept_sample[K: Hashable](
    held: object, parse_key: Callable[[Any], K]
) -> tuple[list[K], int, int]:
    """What a recall check that a pass cut kept in the `build` row's `detail`: the
    sampled keys it has still to search, each read back by `parse_key`, and how many
    exact neighbours the ones it searched found and had. No key and no count when the
    row holds none, or a value that is not one: the check then starts with a new
    sample."""
    if not isinstance(held, dict):
        return [], 0, 0
    try:
        left = [parse_key(key) for key in held["left"]]
        return left, int(held["hits"]), int(held["wanted"])
    except (KeyError, TypeError, ValueError):
        return [], 0, 0


def kept_legs(held: object) -> dict[str, tuple[int, int]]:
    """What a recall check that a pass cut kept beside its sample (`kept_sample`) for an
    index of more than one leg: the hits and the exact neighbours of each leg; none
    when the row holds none, or a value that is not one."""
    legs = held.get("legs") if isinstance(held, dict) else None
    if not isinstance(legs, dict):
        return {}
    try:
        return {str(leg): (int(hits), int(wanted)) for leg, (hits, wanted) in legs.items()}
    except (TypeError, ValueError):
        return {}


def neighbours_found(found: Mapping[Any, float], exact: Mapping[Any, float]) -> tuple[int, int]:
    """How many of one vector's exact neighbours the index returned, and how many
    exact neighbours it has: `found` and `exact` map row keys to their distance from
    the vector. An exact neighbour nearer than the farthest of them is found by its
    key. The rows at that farthest distance tie for the places left (one text under
    many keys), and of more of them than a read has candidates the graph returns
    some and the exact scan names others: any other found key that is no farther than
    that distance takes one of those places."""
    if not exact:
        return 0, 0
    edge = max(exact.values())
    nearer = {key for key, distance in exact.items() if distance < edge}
    tied = sum(
        key in exact or distance <= edge for key, distance in found.items() if key not in nearer
    )
    return len(nearer & found.keys()) + min(len(exact) - len(nearer), tied), len(exact)


def candidate_count(limit: int, per_row: float) -> int:
    """The candidates a search of `limit` rows asks the index for: `per_row` per row
    (`vector_hnsw_rescore_multiplier`), at least `CANDIDATE_FLOOR`."""
    return max(CANDIDATE_FLOOR, math.ceil(limit * per_row))


def filter_digest(terms: Iterable[str], values: Mapping[str, Any]) -> str:
    """The digest a filter count's shares are kept under: its terms, in order, and the
    values they name, whatever order those come in."""
    text = json.dumps([list(terms), sorted(values.items())], default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def postfilter_count(base: int, multiplier: float, ceiling: int) -> tuple[int, int]:
    """The candidates of a graph read under filters, or under label removals that hide
    rows, and those it wants: `multiplier` times `base` (`vector_filter_fetch_multiplier`),
    at most `ceiling` (`vector_index_candidate_ceiling`)."""
    want = math.ceil(base * multiplier)
    return min(want, ceiling), want


def rescored_by(estimate: int, candidates: int) -> float:
    """The rows a read of `candidates` candidates fetches at full precision, at most,
    from indexes whose builds recorded `estimate` for `CANDIDATE_COUNT` candidates.
    ClickHouse rescores a granule for each candidate, so the figure grows with the
    count: exact for a part whose graph caps it, high for a part with no graph or with
    fewer rows, which the estimate already counts in full."""
    return estimate * max(1.0, candidates / CANDIDATE_COUNT)


def drop_to_come(rows: Iterable[Mapping[str, Any]], namespace: str) -> bool:
    """Whether the index build has still to drop the partitions of a namespace whose
    graph is no longer asked for, from an org's state rows: no graph asked for
    (`asks_graph`) and no `build` row that says `off`. With no `method` row, while a
    `build` row is left: the graph of the class default once no longer asked for, or a
    row an erasure left. Of a move (`row_move`), until a failed one's partitions were
    dropped (`move_dropped`); of an `ivf` namespace only while its `build` row is a
    move's: a move from a graph keeps that graph until the build drops it and writes
    `off`, and the `ivf` build begins after that. A search may read such an index for
    `SEARCH_HOLD_SECONDS` after its state stopped vouching for it, and the build drops it
    later than that."""
    own = [r for r in rows if r.get("namespace") == namespace]
    held = {r.get("slot"): r for r in own}
    build = held.get(BUILD) or {}
    if build.get("value") == OFF or _asked(own).asks(namespace):
        return False
    if row_move(build) is not None:
        return not move_dropped(build)
    method: str | None = (held.get(METHOD) or {}).get("value")
    if method is None:
        return bool(build.get("value"))
    return method != IVF


def overridden(rows: Iterable[Mapping[str, Any]], namespace: str) -> bool:
    """Whether a namespace holds a `method` override, from an org's state rows: a row
    with a value, and not a cleared one (`DEFAULT`)."""
    return any(
        r.get("namespace") == namespace
        and r.get("slot") == METHOD
        and str(r.get("value") or "") not in NO_OVERRIDE
        for r in rows
    )


def recall(hits: int, wanted: int) -> float:
    """The share of the exact neighbours the index returned, over every sampled vector.
    1.0 when the exact scans returned nothing: an index of no row, or of one, has
    nothing to miss."""
    return hits / wanted if wanted else 1.0


def row_builds_graph(
    row: Mapping[str, Any], build: str = BUILD, detail: Mapping[str, Any] | None = None
) -> bool:
    """Whether a state row is a `build` row of a graph's build (`builds_graph`): by the
    `graph_build` the read selects (Postgres's) or else its `detail`'s (ClickHouse's),
    parsed here unless the caller passes it. The `build` row is the index's own
    (`IndexSpec.slot`); the detail of a row of any other slot or value is never parsed."""
    value = str(row.get("value") or "")
    if row.get("slot") != build or value not in GRAPH_BUILDS:
        return False
    if "graph_build" in row:
        return bool(row["graph_build"])
    if detail is None:
        detail = detail_of(row.get("detail"))
    return detail is not None and builds_graph(value, detail)


def detail_of(raw: Any) -> dict[str, Any] | None:
    """A state row's `detail` as a dict, whichever store gave it: Postgres's as it is,
    ClickHouse's JSON text parsed, and none as empty; None for one that is not an
    object."""
    if raw is None or isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


class _Asked:
    """What says whether each namespace's graph is asked for (`asks_graph`), and which
    namespaces' `build` row keeps a graph serving (`keeps_old_graph`), gathered from an
    org's state rows (the newest row of each slot, as a `FINAL` read returns them). The
    `build` row is the slot `build` names (`IndexSpec.slot`)."""

    def __init__(self, build: str = BUILD) -> None:
        self.build = build
        self.method: dict[str, str] = {}
        self.reset: set[str] = set()
        self.built: set[str] = set()
        self.kept: set[str] = set()

    def add(self, row: Mapping[str, Any], detail: Mapping[str, Any] | None = None) -> None:
        namespace, slot = str(row.get("namespace")), row.get("slot")
        if slot == METHOD:
            self.method[namespace] = str(row.get("value") or "")
        elif slot == RESET:
            self.reset.add(namespace)
        elif slot == self.build:
            if detail is None and "detail" in row:  # ClickHouse's: parsed once for both
                detail = detail_of(row["detail"]) or {}
            if row_builds_graph(row, self.build, detail):
                self.built.add(namespace)
            if keeps_old_graph(row, self.build, detail):
                self.kept.add(namespace)

    def asks(self, ns: str) -> bool:
        return asks_graph(
            self.method.get(ns, ""), reset=ns in self.reset, graph_build=ns in self.built
        )

    def namespaces(self) -> frozenset[str]:
        return frozenset(ns for ns in {*self.method, *self.built} if self.asks(ns))


def _asked(rows: Iterable[Mapping[str, Any]], build: str = BUILD) -> _Asked:
    asked = _Asked(build)
    for r in rows:
        asked.add(r)
    return asked


class Graphs(NamedTuple):
    """The namespaces of an org's state rows whose graph is asked for (`asks_graph`), and
    those whose index takes rows: those, and those whose `build` row keeps a graph
    serving (`keeps_old_graph`), as a move to another method does until its check
    passes."""

    asked: frozenset[str]
    indexed: frozenset[str]


def graphs_of(rows: Iterable[Mapping[str, Any]], build: str = BUILD) -> Graphs:
    """`Graphs` of an org's state rows (the newest row of each slot, as a `FINAL` read
    returns them) for the index whose `build` row is the slot `build` names
    (`IndexSpec.slot`), each row's detail parsed once."""
    asked = _asked(rows, build)
    graphs = asked.namespaces()
    return Graphs(graphs, graphs | asked.kept)


def indexed_namespaces(rows: Iterable[Mapping[str, Any]], build: str = BUILD) -> frozenset[str]:
    """The namespaces whose index takes rows, from an org's state rows (the newest row of
    each slot, as a `FINAL` read returns them): those whose graph is asked for, and those
    whose `build` row (the slot `build` names, `IndexSpec.slot`) keeps a graph serving,
    as a move to another method does until its check passes (`graphs_of`)."""
    return graphs_of(rows, build).indexed


def build_targets(
    rows: Iterable[Mapping[str, Any]], build: str = BUILD
) -> dict[str, tuple[str, int]]:
    """The model and width a write copies into each namespace's index, from an org's
    state rows: the namespaces whose graph is asked for (`asks_graph`) and whose `build`
    row (the slot `build` names, `IndexSpec.slot`) names a model and a width, each row's
    detail parsed once. A namespace with no such build row yet takes no index row: the
    build's walk copies what was written before it."""
    asked = _Asked(build)
    built: dict[str, tuple[str, int]] = {}
    for r in rows:
        if r.get("slot") != build:
            asked.add(r)
            continue
        detail = detail_of(r.get("detail"))
        if detail is None:
            continue
        asked.add(r, detail)
        model, width = detail.get("model"), detail.get("width")
        if isinstance(model, str) and model and type(width) is int and width > 0:
            built[str(r.get("namespace"))] = (model, width)
    return {ns: target for ns, target in built.items() if asked.asks(ns)}


class DiscoveryLists(NamedTuple):
    """The namespaces past the graph minimum the discovery's row lists: waiting for their
    back-fill (`WAITING`), and whose graph would pass the memory budget or the org's share
    of it (`OVER_BUDGET`)."""

    waiting: frozenset[str] = frozenset()
    over_budget: frozenset[str] = frozenset()


def discovery_lists(rows: Iterable[Mapping[str, Any]]) -> DiscoveryLists:
    """What the discovery's row lists, from an org's state rows: by the lists the read
    selects (Postgres's) or else its `detail`'s (ClickHouse's). Empty with no such row,
    and for a key that holds no list."""
    for r in rows:
        if r.get("slot") != DISCOVERY or r.get("namespace"):
            continue
        held = r if WAITING in r else (detail_of(r.get("detail")) or {})
        return DiscoveryLists(_listed(held.get(WAITING)), _listed(held.get(OVER_BUDGET)))
    return DiscoveryLists()


def _listed(names: Any) -> frozenset[str]:
    return frozenset(map(str, names)) if isinstance(names, list) else frozenset()


def graph_bytes(val: Any) -> int:
    """The loaded bytes a build row's detail holds under `GRAPH_BYTES`: the whole number
    the build wrote. Anything else reads as 0; no writer writes it."""
    return val if type(val) is int and 0 <= val < 2**64 else 0


def slot_value(row: Mapping[str, Any]) -> str:
    """A state row's value as this release reads it: `held` for a `failed` build row
    that a build of the release before this one wrote for the index cache, by the
    `reason` the read selects (Postgres's) or else its `detail`'s (ClickHouse's)."""
    value = str(row.get("value") or "")
    if value != FAILED:
        return value
    reason = row.get("reason")
    if "reason" not in row:
        try:
            detail = json.loads(row.get("detail") or "{}")
        except ValueError:
            detail = None
        reason = detail.get("reason") if isinstance(detail, dict) else None
    return HELD if reason == CACHE_TOO_SMALL else value


def keeps_old_graph(
    row: Mapping[str, Any], build: str = BUILD, detail: Mapping[str, Any] | None = None
) -> bool:
    """Whether a state row is a `build` row, not `ready`, of a build that keeps the graph
    it replaces serving (`IndexState.serving_graph`): by the `keeps_old_graph` the read
    selects (Postgres's) or else its `detail`'s (ClickHouse's), parsed here unless the
    caller passes it. The `build` row is the index's own (`IndexSpec.slot`); the detail
    of a row of any other slot is never parsed."""
    value = str(row.get("value") or "")
    if row.get("slot") != build or value in ("", READY):
        return False
    if "keeps_old_graph" in row:
        return bool(row["keeps_old_graph"])
    if detail is None:
        detail = detail_of(row.get("detail"))
    return detail is not None and serving_graph(value, detail) is not None


def by_upgrade(row: Mapping[str, Any]) -> bool:
    """Whether a state row is a `method` row, of any scope, that the upgrade wrote: by the
    `by_upgrade` the read selects (Postgres's) or else its `detail`'s `SOURCE`
    (ClickHouse's). Only a method row whose detail holds the word `UPGRADE` is parsed:
    every other writer's holds `{}`."""
    slot = str(row.get("slot") or "")
    if slot != METHOD and not slot.startswith(f"{METHOD}/"):
        return False
    if "by_upgrade" in row:
        return bool(row["by_upgrade"])
    raw = row.get("detail")
    if not isinstance(raw, str) or UPGRADE not in raw:
        return False
    try:
        detail = json.loads(raw)
    except ValueError:
        return False
    return isinstance(detail, dict) and detail.get(SOURCE) == UPGRADE


def row_move(row: Mapping[str, Any]) -> Move | None:
    """The move a state row checks (`move_of`): a `build` row, ready or holding the
    method it moves from, by the `target` and `serving` the read selects (Postgres's)
    or else its `detail`'s (ClickHouse's). The detail of a row of any other slot or
    value is never parsed."""
    value = str(row.get("value") or "")
    if row.get("slot") != BUILD or (value != READY and value not in MOVE_HOLDING):
        return None
    if "target" in row:
        return move_of(value, {"method": row["target"], SERVING: row.get("serving")})
    try:
        detail = json.loads(row.get("detail") or "{}")
    except ValueError:
        return None
    return move_of(value, detail) if isinstance(detail, dict) else None


def move_dropped(row: Mapping[str, Any]) -> bool:
    """Whether a move's `build` row (`row_move`) says the build dropped its partitions
    (`DROPPED_AT`), as a failed move's says once its graph stopped serving: by the
    `dropped` the read selects (Postgres's) or else its `detail`'s (ClickHouse's)."""
    if "dropped" in row:
        return bool(row["dropped"])
    try:
        detail = json.loads(row.get("detail") or "{}")
    except ValueError:
        return False
    return isinstance(detail, dict) and DROPPED_AT in detail


class HeldBytes(NamedTuple):
    """The loaded bytes the builds recorded for an index table's graphs that a search
    may load: of every namespace of the deployment, of one org's, and of one namespace
    of that org."""

    deployment: int
    org: int
    namespace: int


# --- The state as Postgres holds it ---
#
# A raw row is one slot of one namespace: `org`, `namespace`, `slot`, `value`, `detail` (the
# parsed JSON) and `written_ms`, its version in epoch milliseconds. `now_ms` is Postgres's
# clock when the read ran. Each function answers as ClickHouse's statement on the same rows
# does, so every decision on the state stays the code above.

EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
# The detail of an erasure's reset whose partition drop is still to come.
PENDING_DETAIL: Final = {"reason": RESET_ERASURE, "drop": DROP_PENDING}


def json_text(detail: Any, key: str) -> str:
    """The string a detail holds under `key`; '' for anything else. Writers store only
    strings under the keys read this way; ClickHouse's JSONExtractString would read
    another value as its JSON text."""
    val = detail.get(key) if isinstance(detail, dict) else None
    return val if isinstance(val, str) else ""


def reset_pending(detail: Any) -> bool:
    """Whether a reset's detail is an erasure's whose partition drop is still to come."""
    return all(json_text(detail, key) == want for key, want in PENDING_DETAIL.items())


def stamp_ms(val: Any) -> int | None:
    """A time a writer stamped in a detail (`YYYY-MM-DD HH:MM:SS.mmm`, UTC) in epoch
    milliseconds; None for a value that is no such time, as ClickHouse's
    parseDateTime64BestEffortOrNull leaves it."""
    if not isinstance(val, str):
        return None
    try:
        at = datetime.fromisoformat(val)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return (at - EPOCH) // timedelta(milliseconds=1)


def stamp_text(at: datetime) -> str:
    """A time as the state store stamps one in a detail (`YYYY-MM-DD HH:MM:SS.mmm`,
    UTC); a naive time is UTC, as a ClickHouse time reads."""
    return to_naive_utc(at).isoformat(sep=" ", timespec="milliseconds")


def stamp_age_ms(detail: Any, key: str, now_ms: int) -> int | None:
    """Milliseconds since the time a detail holds under `key`; None with none that
    parses."""
    at = stamp_ms(detail.get(key) if isinstance(detail, dict) else None)
    return None if at is None else now_ms - at


def from_epoch_ms(ms: int) -> datetime:
    """Epoch milliseconds as a time, exactly."""
    return EPOCH + timedelta(milliseconds=ms)


def build_rows(rows: Iterable[Mapping[str, Any]], now_ms: int) -> list[dict[str, Any]]:
    """The build's state read, one dict per namespace in the order of `rows`, with the
    columns ClickHouse's statement gives (`index_state` reads either): each slot's value,
    the reset's version, whether it is a pending erasure's and its reason, the build
    row's detail and time, the purge requests, and every age by `now_ms`. A slot with no
    row reads as ClickHouse's empty value."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        key = (str(r["org"]), str(r["namespace"]))
        row = out.get(key)
        if row is None:
            row = out[key] = {
                "org": key[0],
                "namespace": key[1],
                "method": "",
                "method_age_ms": 0,
                "reset": 0,
                "reset_pending": False,
                "build": "",
                "build_detail": "",
                "build_age_ms": 0,
                "build_written_at": None,
                "reset_reason": "",
                "purge_age_ms": None,
                "purge_due_age_ms": None,
                "purge_due_past_ms": None,
                **{f"{t}_age_ms": None for t in BUILD_TIMES},
            }
        slot, detail, ms = r["slot"], r["detail"], int(r["written_ms"])
        if slot == METHOD:
            row.update(method=str(r["value"]), method_age_ms=now_ms - ms)
        elif slot == RESET:
            row.update(
                reset=ms,
                reset_pending=reset_pending(detail),
                reset_reason=json_text(detail, "reason"),
            )
        elif slot == BUILD:
            row.update(
                build=str(r["value"]),
                build_detail=json.dumps(detail),
                build_age_ms=now_ms - ms,
                build_written_at=from_epoch_ms(ms),
            )
            row.update({f"{t}_age_ms": stamp_age_ms(detail, t, now_ms) for t in BUILD_TIMES})
        elif slot == PURGE:
            row["purge_age_ms"] = now_ms - ms
        elif slot == PURGE_DUE:
            row.update(
                purge_due_age_ms=now_ms - ms,
                purge_due_past_ms=stamp_age_ms(detail, "due_at", now_ms),
            )
    return list(out.values())


def fill_wait_ms(stamps: Iterable[Any], now_ms: int, limit_s: int) -> int:
    """What is left of `limit_s` since the newest fill start, in milliseconds: `stamps`
    are the values the rows that hold `FILL_STARTED_AT` hold under it. One that is no
    time waits the whole limit; 0 with none."""
    limit_ms = limit_s * 1000
    waits = []
    for val in stamps:
        at = stamp_ms(val)
        waits.append(limit_ms if at is None else min(limit_ms, max(0, limit_ms - (now_ms - at))))
    return max(waits, default=0)
