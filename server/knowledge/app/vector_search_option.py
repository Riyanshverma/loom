"""knowledge.vector_search_set and knowledge.vector_search_status: a namespace's vector
search method per vector class and scope, and what a change of it costs.

A set names a class, a scope of it and a method. `brute_force` is the class's scan
method and `default` the class default, each named in `applied`; `default` writes the
word `default`, which clears the scope's override so it follows a later change of the
default too. Every refusal comes before any write, and a dry run meets the same ones:

- 422 `invalid_scope` for a scope the class does not take, `method_unavailable` for a
  method this release does not serve for the class (`methods.SERVED`) and for `hnsw` on
  an agent's conversations scope, whose graph is the namespace's (`rules.agent_graph`);
- 409 `not_eligible` while the deployment cannot serve a graph or clusters of the
  namespace (`rules.refusal`), a fact that cannot be read included;
- 422 `budget_exceeded` or `org_share_exceeded` when the graph or router a change
  queues would pass the vector index memory budget or the org's share of it, beside the
  loaded bytes of every graph a search may load (`budget.weigh`). At budget 0 every
  graph and router is refused. A build that would wait for a build slot is no refusal:
  it waits `queued`;
- 503 `rollout_incomplete` until every server reads the method slots, for a write, and
  for one that queues a graph until every server runs its index's migration
  (`IndexSpec.migration`): a memory graph holds key rows. A cleared override that queues
  the class default's graph, or keeps the one an `hnsw` override asked for, and a set of
  another method over the class default's graph, also wait for that graph's gate
  (`vi.DEFAULT_GRAPH_MIGRATION`, `methods.Switch.default_graph_gated`): a server below
  it reads a graph with no override as none, copies no index row into it and turns it
  off.

`methods.plan` reads the scope's state now and `methods.switch` writes it: a reset
first for a graph of the documents class's whole-namespace scope, a `queued` build row
naming the method and the one reads use until it is built, then the `method` row. A
move of that scope to `exact`, `codes_first` or `ivf` keeps the method it moves from
serving, its graph included, until the index worker's check of the move passes
(`methods.method_from`, reason `moving`); a failed check keeps it serving with the
reason `recall_check_failed`. Setting the configured method again writes nothing, except
on a failed build, which is queued again. A dry run (`reference.dry_run`) states the
change's parts, memory, storage, build, rebuild and cold-load times, dead-row rebuild
cadence, search time and budget shares, with a warning for each figure worth reading
first; a memory graph's figures, and those of a graph of the classes code,
conversations, entities, tracker and other, are those of the rows its build copies. A
set of `default` on the documents class's whole-namespace scope whose class default is
`hnsw` over another method's override queues that graph's build as a set of `hnsw` does
(`methods.builds_default`), whatever the namespace's size, and is weighed and refused as
one; over an `hnsw` override it keeps the graph that override asked for, whose build row
names `hnsw`. Over no `method` row or a cleared one while no graph is asked for it
queues nothing: the namespace already follows the default, and the build's discovery
asks for its graph past the graph minimum. Such a set costs the class's scan, as does
every other cleared override whose class default is a graph or clusters, and says so
(`methods.Switch.asks_index`), except on a memory or agent scope while the
namespace-wide `method` row says `hnsw`: that scope reads the namespace's graph, whose
one build fills its partition, and queues nothing (`methods.Switch.namespace_graph`).

The status answers one `ClassStatus` per class with its default, and one `ScopeStatus`
per scope where the namespace holds the class's vectors (`methods.classes_present`) or a
`method` or `build` row of it: the namespace-wide scope, and each scope with a row of
its own. A status that names a class answers that class alone, with its scopes whatever
the namespace holds. A scope's method is `methods.method_for`'s. The documents class's
whole-namespace scope also reads what its index holds (the graph's parts and loaded
bytes, or the clusters) and whether a search that sets only its query reads it now, by
asking the read path's own plan (`vector_index_read.default_search_skip`). Its loaded
bytes are the figure the namespace's `build` row records as its own, else the block
model of its parts: a row the release before this one wrote as failed for the index
cache sums every org's graphs. For a graph a search may read it lists each ClickHouse
replica and whether that replica holds the graph loaded (`replicas`, from the build's
warm-ups: `server/core/vectors/index/warm.py`), and a ready graph some replica has not
loaded is in phase `warming`; a host name is deployment data, so only a platform admin
reads it, and anyone else the replica's place in host-name order. Clusters that follow
the class default are no build's, and say so: the class's scan serving, phase `queued`,
reason `default_not_built`, and no build time, verification, recall or clusters. A graph
that follows the class default is the build's once the build's discovery, or a set of
the class default over another method, asked for it; until then the class's scan
serves, in phase `below_minimum` (reason `below_min_size`) or, past the graph minimum,
`queued` while a source's back-fill settles (reason `backfill_pending`) or while its
graph would pass the memory budget (reason `over_budget`), with no build time,
verification or recall. A whole-namespace scope the upgrade kept on its scan (source
`upgrade`, `vector_index_upgrade`) that holds the graph minimum's chunks warns
`kept_by_upgrade` while its class default is a graph or clusters. The class also
carries its coded copy (`vector_copy`).

A namespace admin's status carries the org's use of the memory budget (`org_budget`)
and each scope's refusals. A viewer's (`rules.redact`) holds the sizes of the documents
class's whole-namespace scope alone, and reads each agent scope as `agent#<n>`. The code
class's whole-namespace scope of a namespace that indexes a repository's branch is
labelled `<repository>@<branch>`, the name both ops take for it
(`server/transport/namespace_resolve.py`).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections.abc import Awaitable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from server.auth import authz, machines
from server.auth.context import current_auth
from server.auth.machines import fleet_at
from server.code.domain.index.repos import RegistryUnread, repo_for_namespace
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.logging_config import log_value
from server.core.naming import is_reserved_name
from server.core.read_envelope import Applied
from server.core.schema import preflight, vector_index_ddl
from server.core.vectors.index import budget, classes, ivf, methods, thresholds, warm
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.build import read_ttl_grace_s
from server.core.vectors.index.classes import (
    CLASS_INDEXES,
    CLASS_TABLES,
    VECTOR_CLASSES,
    Method,
    VectorClass,
)
from server.embedding import get_embedder
from server.identity.app import retention_stamp
from server.knowledge.api.models_vector_search import (
    ClassStatus,
    DryRun,
    DryRunWarning,
    OrgBudget,
    ReplicaWarmth,
    ScopeStatus,
    ScopeWarning,
    VectorCopyStatus,
    VectorIvfStatus,
    VectorSearchSetInput,
    VectorSearchSetOutput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app import vector_index_read, vector_ivf_build
from server.knowledge.app.vector_ivf_maintenance import COUNTED_AT, FRESH_ROWS, OVERSIZED
from server.knowledge.domain import vector_copy
from server.knowledge.domain import vector_index as document_index
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_index as repo
from server.memory.app import class_index_build
from server.memory.app import vector_index_build as memory_vector_index_build
from server.memory.app.provenance import writer_actor
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import INDEX_SPECS, state_spec
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# What the agent scopes a viewer reads are numbered by: a key derived from the server's
# secret, so no caller can order the agent ids it guesses as the status does.
_AGENT_KEY_LABEL: Final = b"vector-search-agent-scopes"
# A scope's fields at the value a viewer reads in place of a hidden one.
_SCOPE_DEFAULTS: Final = {
    name: field.get_default(call_default_factory=True)
    for name, field in ScopeStatus.model_fields.items()
    if not field.is_required()
}
# The methods a deployment state can refuse a scope.
_INDEXED: Final[tuple[Method, ...]] = (vi.HNSW, vi.IVF)
# The reasons an `ivf` build's row gives a scope: its copy is read as one cluster, its
# build failed, or it waits for ClickHouse to apply the deletes of the rows it moved.
_IVF_REASONS: Final = frozenset(
    {
        vector_ivf_build.ONE_CLUSTER,
        vi.RECALL_CHECK_FAILED,
        vi.DELETES_UNAPPLIED,
        rules.REASON_DELETES_PENDING,
    }
)
# The reasons of a graph whose `building` row reports no progress of its own: a build
# that waits.
_NOT_BUILDING: Final = frozenset({vi.QUEUED, vi.HELD})


async def _read[T](what: str, reading: Awaitable[T]) -> T | None:
    """A fact the status or a refusal reads; None when it cannot be read, which
    refuses a graph or clusters and leaves the figure out."""
    try:
        return await reading
    except Exception as e:  # noqa: BLE001 — an unreadable fact refuses the index, never fails the status
        log.warning("vector search option: %s unreadable: %s", what, error_summary(e))
        return None


def _platform() -> bool:
    """Whether the caller may change the deployment's settings: a platform admin, or
    anyone while auth is off, as the settings route admits them."""
    return not settings.auth_actually_required() or authz.is_platform_admin(current_auth())


async def _admin(org: str, namespace: str) -> bool:
    """Whether the caller administers the namespace; a refusal that could not be
    verified reads as no."""
    return await authz.row_reach(org, namespace, Role.ADMIN) is True


def _graph_table(cls: VectorClass) -> str:
    """The class's graph table, which the budget names a graph by; '' for a class
    with none."""
    graphs = CLASS_TABLES[cls][0].graph
    return graphs[0] if graphs else ""


async def _weigh(org: str, namespace: str, cls: VectorClass) -> budget.Weight | None:
    """The memory budget a change of the scope is weighed against; None when unread."""
    weighing = budget.weigh(org, namespace, _graph_table(cls), specs=INDEX_SPECS)
    return await _read("vector index budget", weighing)


async def _facts(org: str, namespace: str, *, budget_read: bool) -> rules.Facts:
    """The deployment states that decide whether a graph or clusters may be set."""
    version = await _read("ClickHouse version", preflight.oldest_replica_version(get_client()))
    return rules.Facts(
        namespace_is_reserved=is_reserved_name(namespace),
        clickhouse_version=version,
        clickhouse_refusal="" if version is None else preflight.floor_refusal(version),
        budget_read=budget_read,
    )


@dataclass(frozen=True)
class _Documents:
    """What the documents class reads beyond its state rows: the namespace's state, the
    serving model and its query width, the width the graph table declares, the live
    chunk rows an index holds (`rows`: under a retention, those not past their expiry,
    `days` after their time) and those the coded copy holds (`live`: every one until a
    TTL merge removes it)."""

    index: vi.IndexState
    model: str
    width: int
    dims: int
    rows: int
    live: int
    days: int


async def _documents(org: str, namespace: str) -> _Documents:
    embedder = get_embedder()
    model = embedder.model_name
    dims = await index_state.declared_width(DOCUMENT_INDEX) or settings.embedding_dim
    # A build copies no chunk past its expiry (`server/knowledge/store/vector_index.py`).
    scope = (org, namespace)
    days = (await retention_stamp.index_ttl_days(DOCUMENT_INDEX.index_table, {scope}))[scope]
    live = await repo.live_chunks(org, namespace, model=model)
    rows = await repo.live_chunks(org, namespace, model=model, days=days) if days else live
    with own_write_reads():
        index = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    return _Documents(index, model, embedder.dim, dims, rows, live, days)


def _stamp_time(value: Any) -> datetime | None:
    """A time a state row's detail holds, as a UTC datetime; None for no such time."""
    ms = vi.stamp_ms(value)
    return None if ms is None else vi.from_epoch_ms(ms)


def _recall(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def _figure(recall: Any) -> str:
    """A measured recall as a sentence prints it: `0.91`."""
    return "" if (value := _recall(recall)) is None else f"{value:.2f}"


def _loaded(index: vi.IndexState, part_rows: list[int], dims: int) -> tuple[int, str]:
    """The namespace's graphs' loaded bytes and how they were counted: the figure its
    build row records as its own, else the block model of its parts at the index's
    declared width `dims`. A row the release before this one wrote records none of its
    own (`IndexState.loaded_bytes`), so its figure, which can sum every org's graphs,
    is never reported."""
    recorded = index.loaded_bytes()
    if recorded is None:
        return budget.graph_model_bytes(part_rows, dims), budget.BLOCK_CAPACITY
    observed = index.detail.get(vi.LOADED_BY) == budget.OBSERVED
    return recorded, budget.OBSERVED if observed else budget.BLOCK_CAPACITY


def _when(epoch: object) -> datetime | None:
    """A replica's clock reading in epoch seconds as a time; None when there is none."""
    return datetime.fromtimestamp(float(epoch), UTC) if isinstance(epoch, int | float) else None


async def _replicas(index: vi.IndexState) -> list[ReplicaWarmth]:
    """Each replica of the cluster and whether it holds the namespace's graphs loaded, as
    the build's warm-ups recorded it against the replicas' starts now. With the
    replicas unread, the replicas the warm-ups recorded, none of them warm, as no search
    reads the graphs then, and `degraded` says so. A platform admin reads each host name,
    anyone else its place in host-name order."""
    reps = await warm.replicas()
    if reps is None:
        degradations.partial("knowledge", "vector_replicas_unread")
    known = {r.replica: r for r in reps or ()}
    names = sorted(known) if reps is not None else sorted(index.detail.get(vi.WARM) or {})
    hosts = authz.is_platform_admin(current_auth())
    out = []
    for place, name in enumerate(names, start=1):
        found = warm.entry(index.detail, name) or {}
        ms = found.get("ms")
        out.append(
            ReplicaWarmth(
                replica=name if hosts else str(place),
                warm=name in known and warm.warm_on(index.detail, known[name]),
                warmed_at=_when(found.get("at")),
                warmup_seconds=ms / 1000 if isinstance(ms, int | float) else None,
            )
        )
    return out


async def _not_serving(
    org: str, namespace: str, docs: _Documents, state: methods.MethodState, *, disabled: bool
) -> str:
    """Why a search that sets only its query does not read the graph of a namespace whose
    `method` row names `hnsw`, or that asks for its class default's graph; '' when it
    reads it (`rules.not_serving`). A server below `vi.DEFAULT_GRAPH_MIGRATION`
    writes no index row of a graph asked for with no `hnsw` method row, so that gate is
    the graph's fleet gate too (`index_state.Verified.below_ms`)."""
    skip, below_age_ms = "", None
    if not disabled:
        skip = await vector_index_read.default_search_skip(
            org, namespace, model=docs.model, width=docs.width, ch=get_client()
        )
        verified = await index_state.verified_states(DOCUMENT_INDEX, org)
        below_age_ms = None if verified is None else verified.below_ms(docs.index)
    by_default = docs.index.asks_default_graph()
    gate = vi.DEFAULT_GRAPH_MIGRATION if by_default else DOCUMENT_INDEX.migration
    fleet_ready = await fleet_at(get_client(), gate)
    reason = rules.not_serving(
        docs.index, skip, disabled=disabled, fleet_ready=fleet_ready, below_age_ms=below_age_ms
    )
    if reason == vi.SKIP_BUILDING and docs.index.build in ("", vi.OFF):
        # No build row, or one turned off: nothing is being built.
        return state.reason or reason
    return reason


async def _copied(
    org: str, namespace: str, index: vi.IndexState, *, model: str, indexed: int
) -> int:
    """The rows a graph build has copied: none until its drop runs, while both tables may
    still hold an earlier build's rows; the staging table's from its fill until its swap
    (`vi.STAGING_PHASES`), while the index table holds only the graph that keeps serving
    or what writers added since the drop; the index table's, `indexed`, from the swap
    on."""
    phase = index.detail.get("phase") if index.detail.get(vi.STAGING) else None
    if phase == vi.PHASE_DROP:
        return 0
    if phase in vi.STAGING_PHASES:
        return await repo.staged_rows(org, namespace, model=model)
    return indexed


async def _graph(
    org: str, namespace: str, docs: _Documents, state: methods.MethodState
) -> dict[str, Any]:
    """The fields of the documents whole-namespace scope configured `hnsw`: what its
    build holds, and whether a search that sets only its query reads the graph. The
    query width is the serving embedder's: a graph declared for another width is read
    by no search. The graph's own width is the one the table declares."""
    index = docs.index
    disabled = budget.switched_off()
    model = str(index.detail.get("model") or docs.model)
    parts = await repo.parts(org, namespace, model=model)
    # A scope that follows the class default with no build asked for: the method says
    # why (`methods.method_from`). A graph the build rows describe is none a search
    # reads, so its build's phase, times and recall are not reported.
    unasked = state.reason in methods.UNASKED
    if unasked and not disabled:
        reason: str = state.reason or ""
    else:
        reason = await _not_serving(org, namespace, docs, state, disabled=disabled)
    serving = methods.class_scan("documents") if reason else vi.HNSW
    if not reason:
        # A rebuild whose searches still read the graph it is to replace says why it
        # has not replaced it: held for the budget, with the setting that holds it, or
        # failed.
        reason = rules.rebuild_reason(index)
    phase: methods.MethodPhase = state.phase
    if reason == rules.REASON_WARMING and index.build == vi.READY:
        # A ready graph some replica has not loaded: searches read it once every one has.
        # The graph a rebuild keeps serving keeps the rebuild's phase and progress.
        phase = "warming"
    built = {} if unasked else index.detail
    ready = not (disabled or unasked) and rules.graph_ready(
        index, model=docs.model, width=docs.width
    )
    memory_bytes, counted_by = _loaded(index, parts["part_rows"], docs.dims)
    # A row the release before this one wrote as failed for the index cache names none.
    limit = str(index.detail.get(vi.LIMIT) or "") if reason in (vi.QUEUED, vi.HELD) else ""
    progress = None
    if phase == "building" and reason not in _NOT_BUILDING:
        copied = await _copied(org, namespace, index, model=model, indexed=parts["n"])
        progress = rules.progress(copied, docs.rows)
    # A graph a search may read: ready, or one a build keeps serving.
    readable = ready or (index.serving_graph() is not None and not (disabled or unasked))
    return {
        "serving": serving,
        "phase": phase,
        "reason": reason,
        "detail_facts": {"limit": limit, "recall": built.get("checked_recall")},
        "progress": progress,
        "recall": _recall(built.get("checked_recall")),
        "indexed_rows": parts["n"],
        "dead_share": int(index.detail.get("dead") or 0) / parts["n"] if parts["n"] else 0.0,
        "parts": parts["parts"],
        "partitions": parts["partitions"],
        "memory_bytes": memory_bytes,
        "memory_counted_by": counted_by,
        "storage_bytes": parts["disk_bytes"],
        "budget_limit": limit,
        "built_at": _stamp_time(built.get(vi.READY_AT)),
        "verified_at": (
            as_aware_utc(index.build_written_at) if ready and index.build_written_at else None
        ),
        "replicas": await _replicas(index) if readable else [],
    }


async def _clusters(org: str, namespace: str, docs: _Documents) -> dict[str, Any]:
    """The fields of the documents whole-namespace scope configured or serving `ivf`:
    its serving generation, as its `generation` row records it, its build's reason (why
    the copy is read as one cluster, why the build failed or what it waits for) and
    recall, its upkeep, as its `maintenance` and `recentre` rows record it, and its band
    of the coded copy. A build row of another method's build is no state of it."""
    rows = {
        str(r["slot"]): r
        for r in await index_state.read_slots(
            DOCUMENT_INDEX,
            [
                methods.GENERATION_SLOT,
                methods.MAINTENANCE_SLOT,
                methods.RECENTRE_SLOT,
                methods.TABLE_SLOT,
            ],
            org=org,
            namespace=namespace,
        )
    }
    row = rows.get(methods.GENERATION_SLOT) or {}
    generation = methods.generation_of(str(row.get("value") or ""))
    served = row["detail"] if generation else {}
    upkeep = rows.get(methods.MAINTENANCE_SLOT) or {}
    counted = (upkeep.get("detail") or {}) if generation else {}
    # The rows of no cluster, under one key on two rows: the `generation` row's count
    # from its build, or the `maintenance` row's once it counted since that training.
    fresh = served.get(FRESH_ROWS)
    if FRESH_ROWS in counted and (vi.stamp_ms(counted.get(COUNTED_AT)) or 0) >= (
        vi.stamp_ms(served.get("trained_at")) or 0
    ):
        fresh = counted[FRESH_ROWS]
    oldest = (
        (await vector_centroids.generation_span(org, namespace, "documents", ""))[0]
        if generation
        else 0
    )
    index = docs.index
    built = index.detail if index.detail.get("method") == vi.IVF else {}
    build = index.build if built else ""
    reason = str(built.get("reason") or "") if build in (vi.READY, vi.FAILED) else ""
    waiting = int(built.get(vector_ivf_build.WAITING) or 0)
    if build in (vi.CLUSTERING, vi.VERIFYING) and waiting:
        reason = rules.REASON_DELETES_PENDING
    # The serving generation's recall, or that of a check under way or failed: a ready
    # build's is the generation's it served, which a user erasure may have deleted.
    checked = served or (built if build != vi.READY else {})
    clusters = int(served["clusters"]) if served.get("clusters") else None
    band = (rows.get(methods.TABLE_SLOT) or {}).get("detail") or {}
    out: dict[str, Any] = {
        "detail_facts": {
            "recall": built.get("recall"),
            "floor": vi.RECALL_FLOOR_METHOD,
            "read": rules.ivf_read(generation) if build == vi.FAILED else "",
            "deletes": f"{waiting:,}",
        },
        "recall": _recall(checked.get("recall")),
        "clusters": clusters,
        "generation": generation,
        "fresh_rows": int(fresh or 0),
        "recentre_due": bool(upkeep.get("value"))
        or int(counted.get(OVERSIZED) or 0) > 0
        or bool(generation and (rows.get(methods.RECENTRE_SLOT) or {}).get("value"))
        or 0 < oldest < generation,
        "partitions": ivf.BAND_PARTITIONS if int(band.get("band") or 0) else None,
        "memory_bytes": (clusters or 0) * docs.dims * reference.CENTROID_BYTES_PER_DIMENSION,
        "ivf": VectorIvfStatus(
            clusters_capped_by=str(served.get(methods.CLUSTERS_CAPPED_BY) or ""),
            probes=max(settings.vector_ivf_probes, int(served.get("probes") or 0)),
            codes_multiplier=max(
                settings.vector_ivf_codes_multiplier, int(served.get("codes_multiplier") or 0)
            ),
            checked_recall_strict=_recall(checked.get("recall_strict")),
            band=int(band.get("band") or 0),
            band_held_by=str(band.get("band_held_by") or ""),
        ),
    }
    if reason in _IVF_REASONS:
        out["reason"] = reason
    return out


async def _copy(org: str, namespace: str, *, model: str, rows: int) -> VectorCopyStatus | None:
    """The namespace's coded copy: `ready`, since it holds every chunk vector of the
    namespace (`vector_copy_state`), with the namespace's live chunk rows of the serving
    `model` (`rows`), and when its `copy/documents` row says it began and became ready.
    None for a derived shadow, which has no copy, and for a namespace with no live chunk."""
    if not rows or not vector_copy.holds(namespace):
        return None
    held = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.COPY_SLOT], org=org, namespace=namespace
    )
    detail = held[0]["detail"] if held and held[0]["detail"].get("model") == model else {}
    return VectorCopyStatus(
        state="ready",
        copied=rows,
        total=rows,
        progress=100,
        started_at=_stamp_time(detail.get(vi.STARTED_AT)),
        ready_at=_stamp_time(detail.get(vi.READY_AT)),
    )


async def _scope(
    org: str,
    namespace: str,
    cls: VectorClass,
    scope: str,
    *,
    docs: _Documents | None,
    refused: dict[str, str],
) -> ScopeStatus:
    """One scope's status. The documents whole-namespace scope (`docs` given) also
    reads what its index holds."""
    state = await methods.method_for(org, namespace, cls, scope, spec=state_spec(cls))
    fields: dict[str, Any] = {"reason": state.reason or ""}
    facts: dict[str, Any] = {}
    if docs is not None:
        fields["rows"] = docs.rows
        # A move to the configured method whose check has not passed: the method it moves
        # from serves meanwhile, and the target holds no state of its own yet.
        move = docs.index.move()
        checking = (
            move is not None and move.target == state.configured and docs.index.build != vi.READY
        )
        if state.configured == vi.IVF and state.source == "default" and not checking:
            # A search reads clusters only for a `method` row that names `ivf`, and no
            # build reads the class default: the scope is scanned, and a generation or
            # build an earlier `ivf` row left is none of its own. A move to it whose
            # check has not passed keeps the method it moves from serving, as
            # `method_for` says. With every index switched off, no set of `ivf` begins
            # one either.
            fields.update(
                serving=methods.class_scan(cls),
                phase="queued",
                reason=(
                    rules.REASON_DISABLED
                    if budget.switched_off()
                    else rules.REASON_DEFAULT_NOT_BUILT
                ),
            )
        elif state.serving == vi.IVF or (state.configured == vi.IVF and not checking):
            fields.update(await _clusters(org, namespace, docs))
        if state.configured == vi.HNSW:
            fields.update(await _graph(org, namespace, docs, state))
        if checking:
            fields.update(_move_check(docs.index))
        facts = fields.pop("detail_facts", {})
    serving = fields.pop("serving", state.serving)
    phase = fields.pop("phase", state.phase)
    reason = fields["reason"]
    detail = rules.detail(
        reason,
        serving=serving,
        configured=state.configured,
        limit=facts.get("limit", ""),
        recall=_figure(facts.get("recall")),
        floor=facts.get("floor", vi.RECALL_FLOOR),
        rows=f"{thresholds.scan_rows(cls):,}",
        setting=thresholds.setting(cls),
        read=facts.get("read", ""),
        deletes=facts.get("deletes", ""),
    )
    return ScopeStatus(
        scope=scope,
        label=_branch_label(org, namespace) if cls == "code" and not scope else "",
        configured=state.configured,
        serving=serving,
        phase=phase,
        source=state.source,
        detail=detail,
        refused=refused,
        warnings=_kept(state, docs),
        **fields,
    )


def _branch_label(org: str, namespace: str) -> str:
    """`<repository>@<branch>` of the repository branch the namespace indexes, the name a
    caller addresses it by; '' for a namespace that indexes none, and while the
    repository registry is unread."""
    try:
        cfg = repo_for_namespace(org, namespace)
    except RegistryUnread:
        return ""
    return f"{cfg.repo}@{cfg.git_branch}" if cfg and cfg.git_branch else ""


def _kept(state: methods.MethodState, docs: _Documents | None) -> list[ScopeWarning]:
    """The `kept_by_upgrade` warning of the documents whole-namespace scope (`docs`
    given) that the upgrade kept on its scan although it holds the graph minimum's
    chunks and its class default is a graph or clusters; none otherwise. A set of the
    class default, or of any method, replaces the upgrade's row, and the warning leaves."""
    default = methods.class_default(state.cls)
    if docs is None or state.source != "upgrade" or default not in _INDEXED:
        return []
    if docs.rows < settings.knowledge_vector_index_min_chunks:
        return []
    text = rules.detail(rules.KEPT_BY_UPGRADE, configured=state.configured, default=default)
    return [ScopeWarning(code=rules.KEPT_BY_UPGRADE, text=text)]


def _move_check(index: vi.IndexState) -> dict[str, Any]:
    """The fields of a move to a scan or to clusters whose check has not passed
    (`vi.IndexState.move`): the recall its check measured, and once it failed, the
    reason, with the floor the recall missed."""
    recall = _recall(index.detail.get("recall"))
    out: dict[str, Any] = {} if recall is None else {"recall": recall}
    if index.build == vi.FAILED:
        out["reason"] = vi.RECALL_CHECK_FAILED
        out["detail_facts"] = {"recall": recall, "floor": vi.RECALL_FLOOR_METHOD}
    return out


def _exact_tables(cls: VectorClass, default: Method) -> list[str]:
    """The class's tables a `codes_first` default reads exactly: their vector column
    carries no Quantized codec. A class whose vectors are copied is read in its copy
    (`classes.scanned_columns`)."""
    if default != "codes_first":
        return []
    return sorted(
        {t for t, col in classes.scanned_columns(cls) if methods.scan_method(t, col) == "exact"}
    )


async def _class(
    org: str,
    namespace: str,
    cls: VectorClass,
    *,
    held: set[str],
    listed: bool,
    admin: bool,
    reads: _AdminReads | None,
    docs: _Documents | None,
) -> ClassStatus:
    """One class's status: its default, and its scopes when `listed` or when it holds a
    scope's state row (`held`): the namespace-wide scope first, then the others in
    order. The documents class reads `_documents` now unless `docs` holds it, and for an
    admin (`reads`) each method's refusal."""
    default = methods.class_default(cls)
    embedder = get_embedder()
    if cls != "documents":
        docs = None
    elif docs is None:
        docs = await _documents(org, namespace)
    out = ClassStatus(
        vector_class=cls,
        default=default,
        exact_tables=_exact_tables(cls, default),
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
    )
    if docs is not None:
        indexed = docs.index.asks_graph()
        out.embedding_model = (
            str(docs.index.detail.get("model") or docs.model) if indexed else docs.model
        )
        out.embedding_dim = (
            int(docs.index.detail.get("width") or docs.dims) if indexed else docs.dims
        )
        out.vector_copy = await _copy(org, namespace, model=docs.model, rows=docs.live)
    if not (listed or held):
        return out
    refused: dict[str, str] = {}
    if reads is not None and cls == "documents":
        facts = await reads.facts()
        refused = {m: text for m in _INDEXED if (text := rules.refusal(facts, m))}
    for scope in ["", *sorted(held - {""})]:
        whole = docs if not scope else None
        out.scopes.append(
            await _scope(
                org, namespace, cls, scope, docs=whole, refused=refused if not scope else {}
            )
        )
    if not admin:
        out.scopes = _redacted(cls, out.scopes)
    return out


def _redacted(cls: VectorClass, scopes: list[ScopeStatus]) -> list[ScopeStatus]:
    """The scopes as a viewer reads them (`rules.redact`): the sizes of the documents
    whole-namespace scope alone, and each agent scope as `agent#<n>`. The agent scopes
    fill their places in the list in the order of their labels, so the list orders no
    agent ids either."""
    key = hmac.new(settings.jwt_secret.encode(), _AGENT_KEY_LABEL, hashlib.sha256).digest()
    labels = rules.agent_labels((s.scope for s in scopes), key=key)
    by_scope = {s.scope: s for s in scopes}
    agents = iter(labels)
    out = []
    for place in scopes:
        s = by_scope[next(agents)] if place.scope in labels else place
        whole = cls == "documents" and not s.scope
        kept = rules.redact(s.model_dump(), whole_documents=whole, defaults=_SCOPE_DEFAULTS)
        kept["scope"] = labels.get(s.scope, s.scope)
        out.append(ScopeStatus.model_validate(kept))
    return out


# The (class, scope) an index keeps its own `build` and purge rows under in another
# index's state (`IndexSpec.own_slots`): no setting names it, since the index follows that
# state's `method` row, so the status lists it as no scope.
_OWN_SLOTS: Final = frozenset(
    tuple(spec.own_slots.split("/", 1)) for spec in INDEX_SPECS if spec.own_slots
)


async def _scopes(
    org: str, namespace: str, classes: Sequence[VectorClass]
) -> dict[VectorClass, set[str]]:
    """The scopes of each class that hold a state row: one walk of the namespace's
    slots for each state table the classes' slots are in, without the slots of an index
    that follows a class's method (`_OWN_SLOTS`)."""
    held: dict[VectorClass, set[str]] = {}
    for spec in dict.fromkeys(state_spec(cls) for cls in classes):
        of = [cls for cls in classes if state_spec(cls) == spec]
        held.update(await methods.scopes_of(org, namespace, of, spec=spec))
    return {cls: {s for s in scopes if (cls, s) not in _OWN_SLOTS} for cls, scopes in held.items()}


@dataclass
class _AdminReads:
    """What an admin's status reads beyond a viewer's: the memory budget, None when
    unread, and the deployment states that refuse a method, read once when first asked
    for: an answer with no documents scope and a change that asks for no graph or
    clusters read none."""

    org: str
    namespace: str
    weight: budget.Weight | None
    _states: rules.Facts | None = None

    async def facts(self) -> rules.Facts:
        if self._states is None:
            budget_read = self.weight is not None
            self._states = await _facts(self.org, self.namespace, budget_read=budget_read)
        return self._states


async def _admin_reads(org: str, namespace: str, cls: VectorClass) -> _AdminReads:
    """The budget a change of a scope of `cls` is weighed against. The budget's limit
    and the org's graphs, all the status reads of it, are the same for every class."""
    return _AdminReads(org, namespace, await _weigh(org, namespace, cls))


async def _status(
    org: str,
    namespace: str,
    *,
    admin: bool,
    asked: VectorClass | None = None,
    only: VectorClass | None = None,
    docs: _Documents | None = None,
    reads: _AdminReads | None = None,
) -> dict[str, Any]:
    """The status of every class, each listing its scopes where the namespace holds its
    vectors or a state row of it, and `asked` whatever it holds; or of `only`, which
    lists its scopes whatever the namespace holds. While what the namespace holds
    cannot be read, every class lists its scopes. `docs` is the documents class's
    reads, when the caller made them after its last write, and `reads` an admin's reads
    the caller made, which no write changes. An admin's also carries the org's use of
    the memory budget and each scope's refusals, from one read of the budget."""
    classes = (only,) if only else VECTOR_CLASSES
    present = None
    if only is None:
        present = await _read("vector classes", methods.classes_present(org, namespace))
    held = await _scopes(org, namespace, classes)
    if not admin:
        reads = None
    elif reads is None:
        reads = await _admin_reads(org, namespace, "documents")
    out = [
        await _class(
            org,
            namespace,
            cls,
            held=held[cls],
            listed=cls == asked or present is None or cls in present,
            admin=admin,
            reads=reads,
            docs=docs,
        )
        for cls in classes
    ]
    org_budget = None
    if reads is not None and (weight := reads.weight) is not None:
        share = settings.vector_index_memory_org_share_max
        org_budget = OrgBudget(memory_share=rules.memory_share(weight.limit, share, weight.org))
    return {"classes": out, "can_change_defaults": _platform(), "org_budget": org_budget}


async def handle_vector_search_status(input: VectorSearchStatusInput) -> VectorSearchStatusOutput:
    admin = await _admin(input.org, input.namespace)
    status = await _status(input.org, input.namespace, admin=admin, only=input.vector_class)
    return VectorSearchStatusOutput(**status)


# --- The set ---


async def _dry_run(
    org: str,
    namespace: str,
    change: methods.Switch,
    weight: budget.Weight | None,
    docs: _Documents | None,
) -> reference.DryRun:
    """What `change` costs. The documents class (`docs`, its rows) also reads, for a
    graph, its rows written in the last 7 days, its own graph's parts when the graph is
    built again in their place, and the graph table's TTL merge grace when its rows
    expire. A memory graph is priced by the rows its build copies, a value row of each
    head and a key row of each key vector of the build's width
    (`vector_index_build.graph_rows`), and a graph of another class by the live rows of
    the build's width of its base tables, every agent's of a conversation
    (`class_index_build.graph_rows`); a scan reads none, as it costs nothing more. A
    cleared override whose class default is a graph or clusters costs the class's scan,
    which reads the scope (`reference.unbuilt_default`), but where it leaves the
    documents default's graph asked for, or the namespace's graph that fills the scope's
    partition (`methods.Switch.unbuilt_default`): no build reads the word `default` as
    clusters, or as a graph but those, and a namespace that follows that default with
    none asked for gets its graph from the build's discovery, past the graph minimum."""
    cls, method = change.cls, change.method
    unbuilt = change.unbuilt_default or (change.value == vi.DEFAULT and method == vi.IVF)
    if unbuilt:
        method = methods.class_scan(cls)
    dims = docs.dims if docs is not None else get_embedder().dim
    rows = docs.rows if docs is not None else 0
    written = own_parts = table_parts = grace_s = 0
    if method == vi.HNSW and cls == "memory":
        rows = await memory_vector_index_build.graph_rows(org, namespace)
    elif method == vi.HNSW and cls in CLASS_INDEXES:
        rows = await class_index_build.graph_rows(cls, org, namespace)
    if method == vi.HNSW and (graph := _graph_table(cls)):
        table_parts = await budget.parts_used(graph.removeprefix("loom."))
        if docs is not None:
            written = await repo.written_7d(org, namespace, model=docs.model)
            if change.current.configured == vi.HNSW:
                own_parts = int((await repo.parts(org, namespace, model=docs.model))["parts"])
            if docs.days:
                grace_s = await read_ttl_grace_s(DOCUMENT_INDEX.index_table)
    elif method == vi.IVF and (copy := CLASS_TABLES[cls][0].copy):
        table_parts = await budget.parts_used(copy.removeprefix("loom."))
    memory = cls == "memory"
    scope = reference.Scope(
        cls=cls,
        scope=change.scope,
        rows=rows,
        written_7d=written,
        dim=dims,
        quantization=vector_index_ddl.quantization(dims),
        connections=vector_index_ddl.MAX_CONNECTIONS,
        own_parts=own_parts,
        table_parts=table_parts,
        dead_rows_share=memory_index.DEAD_ROWS_SHARE if memory else document_index.DEAD_ROWS_SHARE,
        dead_rows_seconds=None if memory else document_index.DEAD_ROWS_SECONDS,
        expiry_days=docs.days if docs is not None else 0,
        ttl_grace_s=grace_s,
    )
    held = None
    if weight is not None:
        share = settings.vector_index_memory_org_share_max
        held = reference.Budget(weight.limit, share, weight.deployment, weight.org, weight.own)
    dry = reference.dry_run(
        method,
        scope,
        budget=held,
        platform_admin=_platform(),
        part_budget=settings.vector_index_part_budget,
        min_chunks=settings.knowledge_vector_index_min_chunks,
        scan_rows=thresholds.scan_rows(cls),
        scan_setting=thresholds.setting(cls),
        target_cluster_rows=settings.vector_ivf_target_cluster_rows,
    )
    return reference.unbuilt_default(dry, change.method) if unbuilt else dry


def _budget_refusal(
    change: methods.Switch, dry: reference.DryRun, weight: budget.Weight | None
) -> ValidationError | None:
    """The 422 of a change that asks for a graph or router past the memory budget or
    the org's share of it; None for any other change, and for an unread budget, which
    the deployment refusals answer."""
    if not change.asks_index or weight is None:
        return None
    limit = weight.passed(dry.memory_bytes)
    if limit is None:
        return None
    reason, text = rules.budget_refusal(
        limit,
        switched_off=weight.limit == 0,
        need=dry.memory_bytes,
        percent=100 * (dry.org_share or 0.0),
        share=settings.vector_index_memory_org_share_max,
    )
    return ValidationError(text, reason=reason)


def _applied(requested: str, served: Method) -> list[Applied]:
    """How `brute_force` or `default` was served: the method it resolved to."""
    if requested in (vi.BRUTE_FORCE, vi.DEFAULT):
        return [Applied(field="method", requested=requested, served=served)]
    return []


def _wire(dry: reference.DryRun) -> DryRun:
    fields = dry._asdict()
    fields["warnings"] = [DryRunWarning(**w._asdict()) for w in dry.warnings]
    return DryRun(**fields)


async def handle_vector_search_set(input: VectorSearchSetInput) -> VectorSearchSetOutput:
    """Set, or with `dry_run` weigh, the method of one class and scope. The answer is
    the status after the call: of the asked class alone on a dry run."""
    org, namespace, cls, scope = input.org, input.namespace, input.vector_class, input.scope
    if not rules.valid_scope(cls, scope):
        raise ValidationError(rules.invalid_scope(cls, scope), reason="invalid_scope")
    method = rules.resolve(
        input.method, scan=methods.class_scan(cls), default=methods.class_default(cls)
    )
    if method not in methods.SERVED[cls]:
        raise ValidationError(rules.unavailable(cls, method), reason="method_unavailable")
    if text := rules.agent_graph(scope, input.method):
        raise ValidationError(text, reason="method_unavailable")
    spec = state_spec(cls)
    change = await methods.plan(
        org, namespace, cls, scope, method, clear=input.method == vi.DEFAULT, spec=spec
    )
    reads = await _admin_reads(org, namespace, cls)
    # A cleared override is refused only where it queues its class default's graph: no
    # build reads the word `default` as any other.
    if change.value in _INDEXED or change.asks_index:
        facts = await reads.facts()
        refusal = rules.refusal(facts, method)
        if refusal:
            raise PreconditionFailedError(refusal, reason="not_eligible")
    docs = await _documents(org, namespace) if cls == "documents" else None
    dry = await _dry_run(org, namespace, change, reads.weight, docs)
    if refused := _budget_refusal(change, dry, reads.weight):
        raise refused
    changed = False
    if not input.dry_run:
        # A set that queues a build waits for the index's migration too, as the build
        # does: a memory graph holds key rows, which a process below it does not write.
        # One that leaves a graph with no override asked for, or sets another method over
        # one, waits for that graph's gate: a process below it reads the graph as none
        # and copies no index row into it.
        needed = methods.METHOD_SLOTS_MIGRATION
        if change.asks_index:
            needed = max(needed, spec.migration)
        if change.default_graph_gated:
            needed = max(needed, vi.DEFAULT_GRAPH_MIGRATION)
        await machines.require_fleet(get_client(), needed)
        actor = writer_actor() or "-"
        changed = await methods.switch(org, namespace, change, spec=spec, actor=actor)
        if changed:
            log.info(
                "vector search method %s/%s %s %s: %s",
                log_value(org),
                log_value(namespace),
                cls,
                log_value(scope),
                change.value,
            )
    # The answer reads the rows the call wrote, which another replica may serve, or with
    # none written the documents class's reads the dry run made. No write changes the
    # budget or the deployment states.
    with own_write_reads() if changed else nullcontext():
        status = await _status(
            org,
            namespace,
            admin=True,
            asked=cls,
            only=cls if input.dry_run else None,
            docs=None if changed else docs,
            reads=reads,
        )
    return VectorSearchSetOutput(
        **status, dry_run=_wire(dry), changed=changed, applied=_applied(input.method, method)
    )
