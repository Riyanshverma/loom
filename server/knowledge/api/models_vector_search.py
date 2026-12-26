"""Wire models of a namespace's vector search method per vector class and scope: the
choice of method, the dry run of what a change costs, and the status of every class.

The methods are `exact` (a full-precision scan), `codes_first` (a scan of the
compressed codes, rescored at full precision), `hnsw` (a graph index: candidates from a
graph, ranked exactly; approximate, faster on a large scope, loaded in ClickHouse
memory) and `ivf` (the compressed codes grouped into clusters, of which a search reads
the nearest). A set also takes `brute_force`, the class's scan method, and `default`,
which clears the scope's override so it follows the class default.

The classes are `documents`, `memory`, `code`, `conversations`, `entities`, `tracker`
and `other`. Each has a default method, a platform setting, and each scope of it an
override. The status lists a class's scopes only where the namespace holds its vectors
or set its method.

A search ranks a document namespace with no `method` row by the documents default, and
`hnsw` or `ivf` there by the scan: a graph or clusters are built only for a namespace
set to one. A filtered search reads a namespace's `hnsw` index while its filters keep at
least `vector_filter_postfilter_min_share` of the namespace's rows, and its scan
otherwise. A memory search and a write's conflict check candidate read rank a scope
with no memory `method` row by the memory default, and `hnsw` there by the scan; an
`exact` memory default also turns the codes-first read of a memory search's main fact
leg off. A search of another class ranks a scope with no `method` row by its class's
default, and `hnsw` there by the scan.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from server.core.read_envelope import Applied
from server.core.vectors.index.classes import Method, VectorClass
from server.core.vectors.index.methods import MethodPhase
from server.knowledge.domain.vector_copy import CopyState
from server.knowledge.domain.vector_search_option import RequestedMethod, WarningCode
from server.operations.reply_shape import ReplyResume


class VectorSearchStatusInput(ReplyResume):
    """Read a namespace's vector search method of every class and scope."""

    org: str
    namespace: str
    # One class alone, listed with its scopes whatever the namespace holds; null for
    # every class, each listed with its scopes only where the namespace holds its vectors.
    vector_class: VectorClass | None = None


class VectorSearchSetInput(BaseModel):
    """Set the vector search method of one class and scope of a namespace. Setting the
    method a scope holds changes nothing, except on a failed build, which is begun
    again."""

    org: str
    namespace: str
    # The class whose method is set.
    vector_class: VectorClass = "documents"
    # '' for the whole namespace; agent:<agent> for one agent's conversations.
    scope: str = Field("", max_length=512)
    # exact, codes_first, hnsw or ivf; brute_force for the class's scan method; default
    # to clear the scope's override, so it follows the class default.
    method: RequestedMethod
    # True states what the change costs and writes nothing.
    dry_run: bool = False


class DryRunWarning(BaseModel):
    """A figure of a dry run worth reading before the change is applied."""

    code: WarningCode
    # The setting the figure is weighed against; null when none is.
    setting: str | None = None
    # One sentence on it.
    text: str


class DryRun(BaseModel):
    """What setting a method on a scope would cost. Nothing is built by it."""

    # The method the call sets, with brute_force and default resolved.
    method: Method
    # Index partitions and parts the scope would hold after the build.
    partitions: int
    parts: int
    # Active parts of the table the scope's index lives in after the build, and the
    # bound they count toward (vector_index_part_budget).
    table_parts: int
    part_budget: int
    # Bytes the scope's index takes loaded in ClickHouse memory: the allocator's block
    # model of a graph, or a router of float32 centroids; 0 for a scan.
    memory_bytes: int
    # Bytes the index adds on disk.
    storage_bytes: int
    # Seconds the build takes, at least, and the rebuild after an erasure or purge.
    build_seconds: int
    rebuild_seconds: int
    # Seconds a replica takes to load the index after a restart.
    cold_load_seconds: int
    # Seconds until a graph's dead rows pass the plane's dead-row rule at the scope's
    # write rate of the last 7 days; null for another method or with no write.
    dead_row_rebuild_seconds: int | None = None
    # Projected p95 of a search, and CPU milliseconds a search takes; null with no
    # benchmark row for the method at the scope's size.
    p95_ms: float | None = None
    cpu_ms_per_search: float | None = None
    # The org's loaded bytes over its share of the memory budget after the change; null
    # when the budget could not be read.
    org_share: float | None = None
    # The deployment's loaded bytes over the memory budget after the change; null for
    # anyone but a platform admin.
    deployment_share: float | None = None
    # ivf: the clusters the build trains; null below the class's scan threshold, where
    # the scope is read as one cluster, and for another method.
    clusters: int | None = None
    warnings: list[DryRunWarning] = Field(default_factory=list)


class ScopeWarning(BaseModel):
    """A fact of a scope's state worth reading, in one sentence."""

    code: WarningCode
    text: str


class VectorIvfStatus(BaseModel):
    """The clusters of a scope configured or serving `ivf`, beside the scope's own
    generation, cluster count and recall."""

    # Why there are fewer clusters than rows / vector_ivf_target_cluster_rows: 'router'
    # (the router's cap of 32,768), 'sample_memory' (the training sample's memory) or ''.
    clusters_capped_by: str = ""
    # Clusters a search probes besides the fresh tier, and the codes it rescores as a
    # multiple of its candidates: the larger of the setting and the build's recall check.
    probes: int = 0
    codes_multiplier: int = 0
    # recall@10 of the clusters against the exact scan of the copy, strictly by key,
    # from the last check; null before one.
    checked_recall_strict: float | None = None
    # The first partition of the scope's own band of the coded copy; 0 for the shared
    # buckets. Admin only.
    band: int = 0
    # The setting that kept the scope in the shared buckets; '' with a band. Admin only.
    band_held_by: str = ""


class VectorCopyStatus(BaseModel):
    """The namespace's coded copy of a class's vectors, which its searches read.

    It holds every vector of the namespace's live chunks of the serving model."""

    # 'ready': every chunk write stores its vector in the copy first. 'waiting', 'queued'
    # and 'backfilling' are the states of a copy still being filled, which only an older
    # server answers during a rolling upgrade.
    state: CopyState
    # The namespace's live chunk rows of the serving model, each of which has its copy
    # row: `copied` equals `total`.
    copied: int = 0
    total: int = 0
    # Whole percent of copied over total, rounded down: 100 once ready. The CLI and the
    # dashboard print this figure.
    progress: int = Field(default=0, ge=0, le=100)
    started_at: datetime | None = None
    ready_at: datetime | None = None
    # Why a copy that was ready is filled again; '' from this server, which never fills
    # a copy again.
    reason: str = ""


class ReplicaWarmth(BaseModel):
    """One ClickHouse replica and whether it holds the scope's graph loaded."""

    # The replica's host name for a platform admin; for anyone else its place, from 1,
    # among the replicas in host-name order.
    replica: str
    # Whether the replica has loaded the graph since it started, with no cache miss since.
    warm: bool
    # When the index worker found the graph loaded on the replica; null before that.
    warmed_at: datetime | None = None
    # Seconds from the replica's last restart until the index worker found the graph
    # loaded on it; null when the replica has not restarted since the graph was ready.
    warmup_seconds: float | None = None


class ScopeStatus(BaseModel):
    """One scope's method and the state of its index. A viewer reads the sizes of the
    documents class's whole-namespace scope only."""

    # '' for the whole namespace; agent:<agent>, read by a viewer as agent#<n>.
    scope: str
    # A display name where the scope id does not say it: `<repository>@<branch>` for the
    # code class's whole-namespace scope of a namespace that indexes a branch; ''
    # otherwise.
    label: str = ""
    # The method chosen (the override, or the class default), and the one searches use
    # now.
    configured: Method
    serving: Method
    # ready, queued, building, verifying, held, failed, backfilling, clustering,
    # warming or below_minimum.
    phase: MethodPhase
    # Where `configured` comes from: the class default, the scope's override, or an
    # override an upgrade wrote.
    source: Literal["default", "override", "upgrade"]
    # Why `serving` differs from `configured`, why the index waits, or why its newest
    # build failed while what served before still serves, as a word; '' for none.
    reason: str = ""
    # One sentence on `reason`; the CLI and the dashboard print it as it is.
    detail: str = ""
    # Whole percent while the index builds; null otherwise.
    progress: int | None = Field(default=None, ge=0, le=100)
    # recall@10 of the index against the exact scan, from its last check; for ivf, the
    # check of the serving generation or of a build under way or failed, so null while a
    # ready build serves no generation.
    recall: float | None = None
    # ivf: the clusters of the serving generation; null at generation 0.
    clusters: int | None = None
    # ivf: the serving centroid generation; 0 while the copy is read as one cluster.
    generation: int | None = None
    # ivf: rows of no cluster, which every search reads. Admin only.
    fresh_rows: int | None = None
    # ivf: upkeep of the clusters is under way or due.
    recentre_due: bool = False
    # Live rows of the scope, not past their expiry under a retention, and the rows its
    # index holds.
    rows: int | None = None
    indexed_rows: int | None = None
    # The share, 0 to 1, of the index's rows whose source row is no longer live.
    dead_share: float | None = None
    # The parts and partitions the index is stored in. Admin only.
    parts: int | None = None
    partitions: int | None = None
    # Bytes the index takes loaded in ClickHouse memory, and how they were counted:
    # 'observed' (the cache's growth when the build loaded the graphs) or
    # 'block_capacity' (the allocator's block model of their parts).
    memory_bytes: int | None = None
    memory_counted_by: Literal["observed", "block_capacity"] | None = None
    # Bytes the index takes on disk.
    storage_bytes: int | None = None
    # The setting that holds or queues the build; '' when none does.
    budget_limit: str = ""
    # When the index was first ready, and when its build last verified it.
    built_at: datetime | None = None
    verified_at: datetime | None = None
    # Each ClickHouse replica and whether it holds the graph loaded, for a graph a search
    # may read, which searches read only while every replica holds it: the documents
    # class's whole-namespace scope configured hnsw; empty otherwise.
    replicas: list[ReplicaWarmth] = Field(default_factory=list)
    # The clusters of a scope configured or serving ivf.
    ivf: VectorIvfStatus | None = None
    # Method -> the sentence a set to it is refused with now, whatever the scope's
    # size: a deployment state, or clusters over a graph still in place. Admin only.
    refused: dict[str, str] = Field(default_factory=dict)
    warnings: list[ScopeWarning] = Field(default_factory=list, max_length=16)


class ClassStatus(BaseModel):
    """One vector class of the namespace: its default and its scopes."""

    vector_class: VectorClass
    # The class's default method, a platform setting.
    default: Method
    # The class's tables read exactly although the method is codes_first: their vector
    # column carries no Quantized codec.
    exact_tables: list[str] = Field(default_factory=list, max_length=32)
    # The embedding model and the vector width the class's index is of, or would be.
    embedding_model: str
    embedding_dim: int
    # The namespace's coded copy of the class's vectors; null where it has none.
    vector_copy: VectorCopyStatus | None = None
    # Empty where the namespace holds none of the class's vectors and never set its
    # method, unless the class was asked for.
    scopes: list[ScopeStatus] = Field(default_factory=list)


class OrgBudget(BaseModel):
    """The org's use of the vector index budgets now."""

    # The org's loaded bytes over its share of the memory budget; null while the budget
    # is switched off (vector_index_memory_budget_bytes is 0).
    memory_share: float | None = None
    # The org's index parts over its part allowance; null where it is not counted.
    parts_share: float | None = None


class VectorSearchStatusOutput(BaseModel):
    # Every vector class, in the order documents, memory, code, conversations, entities,
    # tracker, other; the one class the input names in `vector_class`, when it names one.
    classes: list[ClassStatus] = Field(default_factory=list, max_length=7)
    # Whether the caller may change the class defaults: a platform admin.
    can_change_defaults: bool = False
    # The org's use of the budgets, for a namespace admin; null for a viewer, and when
    # the budget could not be read.
    org_budget: OrgBudget | None = None


class VectorSearchSetOutput(VectorSearchStatusOutput):
    # The status after the call: every vector class, as the status answers it; a dry
    # run answers its own class alone.
    classes: list[ClassStatus] = Field(default_factory=list, max_length=7)
    # What the change costs, answered by every call: a dry run and an apply alike.
    dry_run: DryRun
    # Whether the call wrote a state row; always false on a dry run.
    changed: bool = False
    # How brute_force or default was served: the method it resolved to.
    applied: list[Applied] = Field(default_factory=list, max_length=2)
