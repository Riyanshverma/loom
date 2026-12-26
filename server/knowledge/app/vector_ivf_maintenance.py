"""The upkeep of each clustered document copy (`loom.chunk_ivf`): an erasure's re-centre,
the split of an oversized cluster and the assignment of the rows of no cluster.

Every change of a namespace's clusters runs under its clusters lease (`clusters_lease`):
an erasure's re-centre, a split, an assignment, and the `ivf` build's training, rewrite
and serve (`vector_ivf_build`). So no two of them interleave, and none writes a row or a
centroid back across another's delete.

**Re-centre** (`recentre_and_delete`, the user and document steps `chunk_ivf.recentre`). For
each namespace that holds an erased copy row, under its lease: each cluster of the
serving generation that holds one moves to the mean of its rows left, read while the
erased rows are still there and leaving them out, and a new generation with the same
ids is written whole and switched to (`ivf.recentred`); a cluster with no row left
becomes an emptied one, which every read probes. Then every other generation is deleted,
among them any a training sampled before the erasure, and only then the erased rows. A
step that stopped anywhere finds the erased rows again and runs the same sequence, or
finds none, with nothing left to do. Each centroid a generation serves with is a mean of
rows its id held when it was taken: the build moves a training's centroids to the
means of their clusters' copy rows before the generation serves
(`vector_ivf_build.of_members`), and a re-centre and a split take their means by id;
the `generation` row names such a generation `OF_MEMBERS`. So re-centring every cluster
that holds an erased row leaves no centroid computed from it, but for rows deleted
since outside the lease (below). A generation the row does not name so was served by a
build before those means: its first re-centre moves every cluster, which reads every
row of the copy. Every re-centre reads its clusters in id order, so a hold of the lease
starts no means statement after `HOLD_SECONDS` and writes the clusters it moved as a
generation, and the next hold goes on after them: an erasure's or a re-verify's next
hold while the `generation` row names that generation, the upkeep's next turn with the
recorded clusters it moved settled, and a split's end after the cluster its plan names.
A re-centre of every cluster names on the row how far it went (`MEMBERS_TO`), so the
next hold goes on after it whoever takes it, the first hold of each run of an erasure
aside (below). An erasure takes holds until it ends, and deletes its rows in the hold
that ends it.

A copy row deleted outside the lease (a purge of retired versions or of a removed
document, say) leaves no row for an erasure to find, so each such delete records the
clusters it takes rows from on the namespace's `recentre` row (`vector_recentre`): every
user erasure re-centres the recorded clusters of each namespace of the org beside the
clusters it touched (a namespace erasure those of its namespaces), and the upkeep
re-centres them hourly. In a namespace where the erasure deletes nothing it deletes only
the generation that re-centre replaced, so a build there keeps its progress, and the
record stays while the build holds a generation, or while the serving generation is
stored under another model than the embedder's. The namespace step with no legal-hold
filter deletes every row, every centroid and the namespace's `generation`,
`maintenance` and `recentre` records (`clear_namespaces`).

The copy's retention TTL (the chunks' window) deletes rows with no lease and records
nothing, so a centroid may hold the vector of a row the TTL took, which no erasure
finds. A user erasure therefore moves every cluster of each namespace that serves a
generation and holds a document of the user, the erased rows left out (`whole`), and so
does a namespace erasure under a legal hold in its namespaces. A user whose documents
the documents' own retention took as well leaves nothing for an erasure to find. Such
an erasure goes on, in a later run of its step, only from the holds of its own saga
(`MEMBERS_BY`): another writer's mean may hold a vector of the erasure's that the TTL
took since. A namespace where its own re-centre of every cluster ended (`RECENTRED_BY`),
where no other writer moved a cluster since and none of its rows is left, is not moved
again: no centroid holds one.

The `generation` row's `trained_at` is the serve's (`vector_ivf_build.serve_generation`)
and a re-centre or a split keeps it, so `reverify` finds every copy whose centroids
were all taken before an erasure that left them; a re-centre of every cluster stamps
`recentred_at`, from its first hold.

**Split** (`run_once`). A clustered namespace whose `build` is settled, as read again
under its lease, is counted hourly (`MAINTENANCE_INTERVAL_SECONDS`, from its
`maintenance` row's age), after its recorded clusters are re-centred. Up to
`SPLITS_PER_PASS` clusters past twice `vector_ivf_target_cluster_rows` split at once:

1. the `maintenance` row says `split`, phase `copying`, with each (cluster, new id) pair
   and the generation to come;
2. each cluster's sample gives two centres (`ivf.split_centres`), and the rows nearer the
   second are copied under a new id above every id held (`ivf.next_cid`); the row then
   names only the pairs split, as a cluster whose live rows all fall on one side is not:
   its copies are deleted, and the count leaves it out until it holds more rows than it
   did then (`UNSPLIT`);
3. the new generation is written whole, each split cluster at the mean of the rows it
   keeps and each new one at the mean of its rows, and the `generation` row switches to
   it while it still names the generation the split began from;
4. the `maintenance` row says `switched`; `SEARCH_HOLD_SECONDS` later, when no read can
   route by the generation before, the rows copied are deleted from the cluster they
   left, by literal key a page at a time (a pass whose budget ends names the last key
   it deleted on the row, and the next goes on after it); a last delete waits until
   every replica applied them all, then the generations below are deleted, and the row
   says `''` again.

Until the switch reads route by the generation before, whose clusters hold every row;
after it a key read under both ids is read once. A split that stopped before the switch
deletes its copies and the generation it wrote; one that stopped after goes on, also
once a writer outside the lease named a generation without its new ids (an erasure of
the release before empties the `generation` row): its deletes may have begun, so its
copies stay under their new ids, which a read of the copy as one cluster scans. An
erasure's re-centre inside the hold takes a split cluster's mean with the rows it copied
out: once their deletes are applied, each such cluster is re-centred from its rows.

**Assignment** (`run_once`). The rows of no cluster of the serving generation (the fresh
tier, written by a release before this one or while the centroids could not be read)
are moved into their nearest cluster once they reach `vector_ivf_target_cluster_rows`,
as the build's rewrite moves them.

The counts land in the namespace's `maintenance` row (`fresh_rows`, `oversized`), which
the status reads; the `generation` row has writers outside the lease, which a count
written there could put back. A namespace whose method is neither `ivf` nor `hnsw` is
never clustered, and nothing runs with every index turned off for the deployment.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final

import numpy as np

from server.core import leases, org_registry
from server.core.ch import decision_reads, query_step_tag, set_query_tag
from server.core.error_summary import error_summary
from server.core.hashing import sha256_text
from server.core.logging_config import log_value
from server.core.vectors.index import budget, build, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import ivf_routers
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids, vector_recentre
from server.knowledge.store import vector_copy as copy_repo
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.maintenance"
RECENTRE_TAG: Final = "erasure.chunk_ivf_recentre"
SPLIT: Final = "split"
COPYING: Final = "copying"
SWITCHED: Final = "switched"
_CLASS: Final = "documents"
# The clusters lease's TTL: a re-centre reads every row of the clusters it touches, so
# the claim is generous.
# not a setting: HOLD_SECONDS is sized from its work window
LEASE_SECONDS: Final = 1_800.0
# How long an erasure waits for the clusters lease.
# not a setting: a step that does not win the lease fails and is run again
ERASURE_WAIT_SECONDS: Final = 60.0
# How long one hold of the clusters lease reads the means of a re-centre before it writes
# the clusters it moved, for the next hold to go on after them.
# not a setting: a third of the lease's work window (720 s, `leases.work_left`), which the
# last means statement, the generation's write and an erasure's deletes after it must fit
HOLD_SECONDS: Final = 240.0
# How long a build's serve waits for the clusters lease.
# not a setting: a serve that does not win it waits for a later pass, which checks its
# recall again; the wait only spares that check for a short hold
SERVE_WAIT_SECONDS: Final = 30.0
# How often a clustered namespace's clusters are counted.
# not a setting: it paces a background count, and bounds no resource
MAINTENANCE_INTERVAL_SECONDS: Final = 3_600
# The end of the worker's pass kept for the upkeep: the `ivf` builds, which run before
# it, stop this long before the pass's budget (`vector_ivf_build.Pass.spent`), so a
# build under way never leaves a split waiting.
# not a setting: a share of the pass's own budget
UPKEEP_SECONDS: Final = 20.0
# not a setting: clusters split in one generation, which bounds a split's statements
SPLITS_PER_PASS: Final = 4
# not a setting: the rows of a split's 2-means sample, which bound the pass's memory
SPLIT_SAMPLE_ROWS: Final = 4_096
# not a setting: how long a split's 2-means trains at most, a bound inside the pass
SPLIT_TRAIN_SECONDS: Final = 60.0
# not a setting: the keys a moved-row delete reads a page, which bound its statement
MOVED_PAGE_ROWS: Final = 10_000
# not a setting: the rows an assignment batch moves, which bound the pass's memory
ASSIGN_BATCH_ROWS: Final = 4_096
# The keys of the `maintenance` row's detail: when its clusters were last counted, the
# rows of no cluster and the oversized clusters then, the three the status reads too,
# and when a split's generation was switched to.
COUNTED_AT: Final = "counted_at"
FRESH_ROWS: Final = "fresh_rows"
OVERSIZED: Final = "oversized"
SWITCHED_AT: Final = "switched_at"


def lease_name(org: str, namespace: str) -> str:
    return f"vector_ivf:{org}:{namespace}"


def clusters_lease(
    org: str, namespace: str, *, wait_s: float = 0.0
) -> AbstractAsyncContextManager[bool]:
    """Claim the namespace's clusters lease for the block: True when this caller holds
    it. LeaseUnavailable when the store cannot answer, ClaimExpired when the block runs
    past its share of the TTL."""
    return leases.holding(lease_name(org, namespace), ttl_s=LEASE_SECONDS, wait_s=wait_s)


async def generation_slot(org: str, namespace: str) -> dict[str, Any]:
    """The namespace's `generation` row as stored, read now; {} with none."""
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.GENERATION_SLOT], org=org, namespace=namespace
    )
    return rows[0] if rows else {}


async def generation_row(org: str, namespace: str) -> tuple[int, dict[str, Any]]:
    """The namespace's serving generation and its row's detail, read now; (0, {}) with
    none."""
    row = await generation_slot(org, namespace)
    return methods.generation_of(str(row.get("value") or "")), dict(row.get("detail") or {})


async def _write_generation_row(
    org: str,
    namespace: str,
    generation: int,
    detail: Mapping[str, Any],
    *,
    stamp: Sequence[str] = (),
) -> str:
    """Name `generation` (none for 0) with `detail` as read from the row, its
    `trained_at` kept, under a token of this write (`methods.generation_value`); the
    value written."""
    value = methods.generation_value(generation, secrets.token_hex(4)) if generation else ""
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.GENERATION_SLOT,
        value,
        detail=json.dumps(dict(detail), sort_keys=True),
        stamp=stamp,
        actor=DOCUMENT_INDEX.actor,
    )
    return value


async def _write_maintenance(
    org: str,
    namespace: str,
    value: str,
    detail: Mapping[str, Any],
    *,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
) -> None:
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        namespace,
        methods.MAINTENANCE_SLOT,
        value,
        detail=json.dumps(dict(detail), sort_keys=True),
        keep=keep,
        stamp=stamp,
        actor=DOCUMENT_INDEX.actor,
    )


def _clusters(ids: np.ndarray, matrix: np.ndarray) -> int:
    """The clusters a generation holds that are not emptied."""
    return len(ids) - len(ivf.empty_ids(ids, matrix))


# --- The metrics ---

_COUNTERS: dict[str, Any] = {}
_COUNTED: Final = {
    "recentres": "Clustered copies an erasure or the upkeep re-centred, by vector class",
    "splits": "Oversized clusters split in two, by vector class",
}


def _count(name: str, n: int = 1) -> None:
    """`n` `loom.vector_ivf.<name>` counts of the documents class. Never raises."""
    try:
        from opentelemetry import metrics as _metrics

        counter = _COUNTERS.get(name)
        if counter is None:
            counter = _COUNTERS[name] = _metrics.get_meter("loom.vector_ivf").create_counter(
                name=f"loom.vector_ivf.{name}",
                description=_COUNTED[name],
                unit="1",
            )
        counter.add(n, attributes={"class": _CLASS})
    except Exception:  # noqa: BLE001 — telemetry must never fail a re-centre or a split
        pass


# --- The erasure's re-centre ---


# The condition of no row: a re-centre whose means are of every live row its clusters
# hold (the clusters a delete outside the lease took rows from, a split's). An erasure's
# re-centre leaves out its rows, under the step's legal-hold filter.
NONE_ERASED: Final = vector_copy.CopyRows("0", {})


@contextmanager
def _erasure_statements() -> Iterator[None]:
    """An erasure's statements here: the re-centre's tag after the caller's, and each read
    a decision statement (`ch.decision_reads`), since the erasure acts on what it finds."""
    with query_step_tag(RECENTRE_TAG), decision_reads():
        yield


# Deletes the erased rows of one (namespace, model); the rows it deleted.
DeleteRows = Callable[[str, str], Awaitable[int]]
# Deletes every copy row of one namespace; the rows it deleted.
DeleteNamespace = Callable[[str], Awaitable[int]]
# The key of a split's plan that names, as [cluster, *key], the last moved row a pass
# whose budget ended deleted from the cluster it left; the next pass goes on after it.
_DELETED_TO: Final = "deleted_to"
# The key of a split's plan that names, as [generation, cluster], how far the re-centre
# of its split clusters went when a pass's budget ended (`_Moved`); the next pass goes
# on after it while the `generation` row names that generation.
_RECENTRED_TO: Final = "recentred_to"
# The keys of a split's plan in the `maintenance` row's detail, beside the counts.
_PLAN: Final = (
    "pairs",
    "generation",
    "model",
    "phase",
    SWITCHED_AT,
    _DELETED_TO,
    _RECENTRED_TO,
)
# The key of the `maintenance` row's detail that lists, as [cluster, rows], each
# oversized cluster a split could not halve (a cluster of one vector repeated, say) with
# the rows it held then: the count leaves it out until it holds more.
UNSPLIT: Final = "unsplit"
# What a re-centre of every cluster of a copy stamps on its `generation` row.
RECENTRED_AT: Final = "recentred_at"
# On a `generation` row, and on a copy's row: the generation whose every centroid is a
# mean of rows its id holds (a build's, or an earlier build's back-fill's, after
# `of_members`, and a re-centre's or a split's of such a one). A generation, not a flag:
# a writer that names another generation without it leaves a marker that no longer
# matches.
OF_MEMBERS: Final = "of_members"
# On a `generation` row while a re-centre of every cluster goes on over several holds:
# [generation, cluster], every centroid of that generation up to that cluster a mean of
# rows its id holds; when its first hold wrote, which the last names `RECENTRED_AT`; and
# the erasure whose holds alone took those means (`_erasure_key`), none when another
# writer's are among them.
MEMBERS_TO: Final = "members_to"
MEMBERS_SINCE: Final = "members_since"
MEMBERS_BY: Final = "members_by"
# On a `generation` row: the erasure whose own re-centre of every cluster ended last,
# until another writer moves a cluster.
RECENTRED_BY: Final = "recentred_by"


@dataclass(frozen=True)
class _Moved:
    """What a re-centre left: the generation the `generation` row names, whether every
    cluster it had to move moved (False when its hold's budget ended first, and the next
    hold goes on), the last cluster it moved, in id order, and the row's value it wrote
    ('' when it wrote none)."""

    serving: int
    done: bool
    upto: int = 0
    value: str = ""


def _hold_budget() -> Callable[[], bool]:
    """Whether `HOLD_SECONDS` passed since this call: a hold's `spent`."""
    end = time.monotonic() + HOLD_SECONDS
    return lambda: time.monotonic() > end


async def _held_until_done[T](hold: Callable[[_Moved | None], Awaitable[T | _Moved]]) -> T:
    """Run `hold` until it ends, each hold after the first going on from the re-centre
    the one before stopped at its budget; what the last returned."""
    left = await hold(None)
    while isinstance(left, _Moved):
        left = await hold(left)
    return left


def _members_to(
    detail: Mapping[str, Any], serving: int, *, since_ms: int = 0, by: str | None = None
) -> int:
    """The cluster up to which a re-centre of every cluster that stopped at its budget
    moved the centroids of `serving`, its first hold written at `since_ms` or later, and
    with `by` only the erasure's own (`MEMBERS_BY`); 0 for none."""
    match detail.get(MEMBERS_TO):
        case [generation, upto] if int(generation) == serving:
            since = vi.stamp_ms(detail.get(MEMBERS_SINCE)) or 0
            own = by is None or detail.get(MEMBERS_BY) == by
            return int(upto) if own and since >= since_ms else 0
    return 0


def _name_members(
    detail: dict[str, Any],
    serving: int,
    new: int,
    *,
    moved: Sequence[int],
    whole: bool,
    after: int,
    stopped_at: int | None,
    by: str,
) -> tuple[str, ...]:
    """Name in `detail` how far the centroids of `new`, a re-centre of `serving` that
    moved `moved`, are means of rows their ids hold; the stamps its write takes. `whole`:
    a re-centre of every cluster past `after`, which moved them all (`stopped_at` None)
    or stopped at the hold's budget after the cluster `stopped_at`. `by`: the erasure
    whose re-centre it is, '' for another writer."""
    _carry_members(detail, serving, new, moved=moved, by=by)
    if not whole:
        return ()
    # the means are all the erasure's when it began them or went on from its own
    owner = by if not after or detail.get(MEMBERS_BY) == by else ""
    if stopped_at is not None:
        detail[MEMBERS_TO] = [new, max(after, stopped_at)]
        _name(detail, MEMBERS_BY, owner)
        return () if after else (MEMBERS_SINCE,)
    since = detail.pop(MEMBERS_SINCE, None)
    detail.pop(MEMBERS_TO, None)
    detail.pop(MEMBERS_BY, None)
    detail[OF_MEMBERS] = new
    _name(detail, RECENTRED_BY, owner)
    if not after:
        return (RECENTRED_AT,)
    if since:  # every centroid was taken from its first hold on
        detail[RECENTRED_AT] = since
    return ()


def _carry_members(
    detail: dict[str, Any], serving: int, new: int, *, moved: Collection[int], by: str = ""
) -> None:
    """Name `new` where `detail` names `serving` as of members, wholly or up to a cluster:
    a generation written from it with clusters moved to the means of their rows, or split
    into the means of each side, keeps both. A re-centre of every cluster under way, or
    one that ended (`RECENTRED_BY`), stays an erasure's own only while no other writer
    (`by`) moves a cluster it covers: that writer's mean may hold a row of the erasure's,
    one its failed delete left say, that the retention TTL takes before the erasure's
    next run."""
    if int(detail.get(OF_MEMBERS) or 0) == serving:
        detail[OF_MEMBERS] = new
    if upto := _members_to(detail, serving):
        detail[MEMBERS_TO] = [new, upto]
        if detail.get(MEMBERS_BY) != by and any(c <= upto for c in moved):
            detail.pop(MEMBERS_BY, None)
    if moved and detail.get(RECENTRED_BY) != by:
        detail.pop(RECENTRED_BY, None)


def _name(detail: dict[str, Any], key: str, value: str) -> None:
    """Name `value` under `key` in `detail`, or drop the key for ''."""
    if value:
        detail[key] = value
    else:
        detail.pop(key, None)


def _erasure_key(erasure: str, erased: vector_copy.CopyRows) -> str:
    """What names an erasure on a `generation` row (`MEMBERS_BY`, `RECENTRED_BY`): a
    digest of `erasure`, the same in each of its runs (its saga), and of the rows it
    erases, which its means leave out; one of this call alone when `erasure` is ''."""
    if not erasure:
        return secrets.token_hex(16)
    bound = json.dumps(dict(erased.params), sort_keys=True, default=str)
    return sha256_text(f"{erasure}\n{erased.where}\n{bound}")[:32]


async def erased_models(org: str, erased: vector_copy.CopyRows) -> dict[str, list[str]]:
    """The models of each namespace of the org whose copy holds a row `erased` names."""
    models: dict[str, list[str]] = {}
    with decision_reads():
        found = await copy_repo.erased_namespaces(
            org, where=erased.where, params=dict(erased.params)
        )
    for ns, model in found:
        models.setdefault(ns, []).append(model)
    return models


async def recentre_and_delete(
    org: str,
    erased: vector_copy.CopyRows,
    delete: DeleteRows,
    *,
    models: Mapping[str, Sequence[str]] | None = None,
    building: Collection[str] = (),
    whole: Collection[str] = (),
    namespaces: Collection[str] | None = None,
    erasure: str = "",
) -> int:
    """Delete the copy rows `erased` names, a namespace at a time under its clusters
    lease, after the clusters of the serving generation that hold one, and those a delete
    outside the lease recorded (`vector_recentre`), move to the mean of their rows left
    and every other generation is deleted (the module's docstring). `models`: the
    namespaces that hold an erased row, as `erased_models` reads them (read here when not
    given). `building`: namespaces whose `ivf` build is under way, whose generations but
    the serving one are deleted though they hold no erased row (their training may have
    sampled one from the chunks). `whole`: namespaces whose every cluster moves, erased
    row or not, since the retention TTL may have taken rows of the erasure's that a
    centroid was computed from (the module's docstring). `namespaces`: those whose
    recorded clusters it takes (every namespace of the org when None). In a namespace
    that is in none of these, only the recorded clusters move (`_recentre_recorded`),
    and a build there keeps its progress. A re-centre takes as many holds of the lease
    as it needs, each going on after the clusters the one before moved, and the rows go
    in the hold that ends it. `erasure`: its saga, the same in each run of the step,
    so a re-centre of every cluster goes on from the holds of an earlier run, and skips
    a namespace whose re-centre ended in one, once that namespace holds no erased row
    and no other writer moved a cluster there since; '' outside a saga, for the holds of
    this call alone. The rows deleted. LeaseBusy when the lease is held past
    `ERASURE_WAIT_SECONDS`: nothing more of that namespace is deleted, and the step
    fails, to be run again, going on from the clusters it moved."""
    with _erasure_statements():
        found = await erased_models(org, erased) if models is None else models
        recorded = await vector_recentre.due(org, namespaces)
        erasing = {**dict.fromkeys([*building, *whole], ()), **found}
        serving_model = get_embedder().model_name if recorded or whole else ""
        by = _erasure_key(erasure, erased)
        deleted = 0
        for ns in sorted({*erasing, *recorded}):
            deleted += await _held_until_done(
                partial(
                    _erase_in,
                    org,
                    ns,
                    erased,
                    delete,
                    erasing.get(ns),
                    recorded.get(ns, vector_recentre.Due()),
                    serving_model,
                    every_by=by if ns in whole else None,
                )
            )
        return deleted


async def _erase_in(
    org: str,
    namespace: str,
    erased: vector_copy.CopyRows,
    delete: DeleteRows,
    models: Sequence[str] | None,
    due: vector_recentre.Due,
    serving_model: str,
    stopped: _Moved | None,
    *,
    every_by: str | None = None,
) -> int | _Moved:
    """One hold of `recentre_and_delete` in one namespace: the rows deleted, or the
    re-centre that stopped at the hold's budget, which the next hold goes on from
    (`stopped`). `models`: the erased rows' models, None where the erasure deletes
    nothing. `every_by`: for a namespace whose every cluster moves, the erasure
    (`_erasure_key`). The record is settled once the serving generation was read: one
    stored under another model than the embedder's keeps its recorded clusters for the
    build that replaces it."""
    async with clusters_lease(org, namespace, wait_s=ERASURE_WAIT_SECONDS) as mine:
        if not mine:
            raise leases.LeaseBusy(lease_name(org, namespace))
        spent = _hold_budget()
        serving, detail = await generation_row(org, namespace)
        if models is None:
            moved = await _recentre_recorded(
                org, namespace, serving_model, serving, detail, due, spent=spent, stopped=stopped
            )
            return moved if moved is not None and not moved.done else 0
        read = not serving
        # every cluster moves, but where this erasure's own re-centre of them ended in an
        # earlier run, no other writer moved a cluster since and none of its rows is left:
        # no centroid holds one
        by = every_by if every_by and (models or detail.get(RECENTRED_BY) != every_by) else ""
        every = bool(by)
        # the erased rows' models, and the serving one for the recorded clusters or for
        # every cluster
        for model in dict.fromkeys([*models, serving_model] if due.clusters or every else models):
            moved = await _recentre(
                org,
                namespace,
                model,
                serving,
                detail,
                erased,
                reason="erasure",
                spent=spent,
                also=due.clusters,
                whole=every,
                by=by,
                stopped=stopped,
            )
            if moved is None:
                continue
            if not moved.done:
                return moved
            serving, read = moved.serving, True
        await _keep_only(org, namespace, serving)
        deleted = 0
        for model in models:
            deleted += await delete(namespace, model)
        if read:
            await vector_recentre.settle(org, namespace, due)
        return deleted


async def _keep_only(org: str, namespace: str, generation: int) -> None:
    """Delete every document generation of the namespace but `generation` (every one for
    0) when it holds another: the delete waits on every replica, so a namespace that
    holds no other is sent none."""
    span = await vector_centroids.generation_span(org, namespace, _CLASS, "")
    if span not in ((0, 0), (generation, generation)):
        await vector_centroids.delete_other_generations(
            org, namespace, _CLASS, "", generation=generation
        )


async def _recentre(
    org: str,
    namespace: str,
    model: str,
    serving: int,
    detail: dict[str, Any],
    erased: vector_copy.CopyRows,
    *,
    reason: str,
    spent: Callable[[], bool],
    cids: Collection[int] | None = None,
    also: Collection[int] = (),
    whole: bool = False,
    since_ms: int = 0,
    by: str = "",
    stopped: _Moved | None = None,
) -> _Moved | None:
    """Move clusters of the serving generation to the mean of their rows left (those
    `erased` does not name), as a new generation the `generation` row then names: each
    of `cids` when given, else each that holds an erased row and each of `also`, and with
    `whole` every one. A generation the row does not name `OF_MEMBERS` (one a build before
    those means served: a training's centroid may hold a vector its id does not) has
    every cluster moved, once.

    The clusters move in id order, a means statement a batch (`copy_repo.mean_batches`),
    until `spent()`, one batch at least: a hold whose budget ends writes those it moved
    and returns not done. `stopped`: such a return of an earlier hold of the same run;
    while the row still names the generation it wrote, the clusters up to its last are
    not moved again. A re-centre of every cluster that stops names in its generation how
    far it went (`MEMBERS_TO`), so the next hold goes on after it whoever holds it: a
    re-verify only after a first hold written past `since_ms`, its saga's census, since
    a mean taken before may hold a vector the saga erased; and the first hold of an
    erasure's run (`by`, with `stopped` None) only after the erasure's own holds, since
    another writer's mean may hold a vector of the erasure's the retention TTL has taken
    since, while its later holds find the row as written since its first. The generation
    whose every centroid it moved is named `OF_MEMBERS` and stamped `RECENTRED_AT`, from
    its first hold, and `RECENTRED_BY` names the erasure when every mean was its own.
    None when no generation serves under `model`."""
    if not serving:
        return None
    generation = await vector_centroids.read_generation(
        org, namespace, _CLASS, "", model=model, generation=serving
    )
    if generation is None:
        return None
    ids = [int(c) for c in generation.ids]
    whole = whole or int(detail.get(OF_MEMBERS) or 0) != serving
    # every cluster past `after` moves, and up to it each of `cids`
    own = by if by and stopped is None else None
    after = _members_to(detail, serving, since_ms=since_ms, by=own) if whole else 0
    params = dict(erased.params)
    if cids is None:
        touched = await copy_repo.touched_clusters(
            org, namespace, model=model, where=erased.where, params=params
        )
        cids = {*touched, *also}
    begun = stopped.upto if stopped is not None and stopped.serving == serving else 0
    to_move = [c for c in ids if c > begun and (c in cids or (whole and c > after))]
    means = partial(
        copy_repo.survivor_means,
        org,
        namespace,
        model=model,
        where=erased.where,
        params=params,
        rows=generation.rows,
    )
    began = time.monotonic()
    left: dict[int, copy_repo.Mean] = {}
    moved: list[int] = []
    for batch in copy_repo.mean_batches(to_move, generation.rows):
        if moved and spent():
            break
        left |= await means(cids=batch)
        moved += batch
    if not moved:
        return _Moved(serving, True)
    done = len(moved) == len(to_move)
    matrix = ivf.recentred(
        generation.ids, generation.matrix, {c: left[c][1] if c in left else None for c in moved}
    )
    counts = generation.rows | {c: left[c][0] if c in left else 0 for c in moved}
    new = max(serving, await vector_centroids.latest_generation(org, namespace, _CLASS, "")) + 1
    await vector_centroids.write_generation(
        org,
        namespace,
        _CLASS,
        "",
        model=model,
        generation=new,
        ids=generation.ids,
        matrix=matrix,
        rows=[counts[c] for c in ids],
        seed=new,
    )
    detail.update(clusters=_clusters(generation.ids, matrix), recentred=len(moved), reason=reason)
    stamp = _name_members(
        detail,
        serving,
        new,
        moved=moved,
        whole=whole,
        after=after,
        stopped_at=None if done else moved[-1],
        by=by,
    )
    value = await _write_generation_row(org, namespace, new, detail, stamp=stamp)
    if done:
        _count("recentres")
    log.info(
        "ivf re-centre %s/%s generation=%d clusters=%d seconds=%.1f done=%s",
        log_value(org),
        log_value(namespace),
        new,
        len(moved),
        time.monotonic() - began,
        done,
    )
    return _Moved(new, done, moved[-1], value)


async def _stale(
    org: str, namespaces: Collection[str] | None, *, before: datetime, left: vector_copy.CopyRows
) -> tuple[set[str], dict[str, list[str]]]:
    """For `loom erasure-re-verify --completed-since` of a saga a build before this one
    ran, which deleted copy rows and left the centroids, the clustered copies of the
    org's namespaces (of `namespaces` alone, when given) that may hold means of the
    vectors it erased: those whose centroids were all last taken before `before` (the
    saga's census, naive UTC: its `trained_at`, or its `recentred_at` from a re-verify,
    since a re-centre or a split moves only some), and those that still hold a row of
    `left` (the scope's copy rows written before the census, which a split or an
    assignment beside that erasure could copy back), with the models of each."""
    rows = await index_state.read_slots(DOCUMENT_INDEX, [methods.GENERATION_SLOT], org=org)
    cut = _epoch_ms(before)
    named = {
        str(r["namespace"])
        for r in rows
        if methods.generation_of(str(r["value"] or "")) and _taken_ms(r["detail"]) < cut
    }
    models = await erased_models(org, left)
    if namespaces is not None:
        named &= set(namespaces)
        models = {ns: m for ns, m in models.items() if ns in namespaces}
    return named, models


async def count_stale(
    org: str, namespaces: Collection[str] | None, *, before: datetime, left: vector_copy.CopyRows
) -> int:
    """How many clustered copies a re-verify would re-centre (`_stale`)."""
    with _erasure_statements():
        named, models = await _stale(org, namespaces, before=before, left=left)
    return len(named | models.keys())


async def reverify(
    org: str,
    namespaces: Collection[str] | None,
    *,
    before: datetime,
    left: vector_copy.CopyRows,
    delete: DeleteRows,
) -> int:
    """`loom erasure-re-verify --completed-since … --resume`: for each clustered copy
    `_stale` names, under its clusters lease, every cluster of one whose centroids were
    all taken before the census, and each cluster that holds a row of `left` of the
    others, moves to the mean of its rows outside `left` as a new generation; then every
    other generation is deleted, then the rows of `left` (`delete`). A re-centre takes
    as many holds as it needs. How many namespaces wait for the next run:
    one whose lease another holder keeps past `ERASURE_WAIT_SECONDS`, or whose centroids
    are not of the serving model.

    It takes no slot of `vector_index_builds_in_flight`: the slots are counted from the
    builds' state rows within an index worker's pass, and a command writes none. It
    re-centres one namespace at a time under that namespace's lease, a bounded batch of
    rows a statement (`copy_repo.MEAN_ROWS`), so it adds one statement at a time beside
    the builds, and a build of the same namespace waits for it."""
    with _erasure_statements():
        named, models = await _stale(org, namespaces, before=before, left=left)
        serving_model = get_embedder().model_name
        since_ms = _epoch_ms(before)
        waiting = 0
        for ns in sorted(named | models.keys()):
            waiting += not await _held_until_done(
                partial(
                    _reverify_in,
                    org,
                    ns,
                    models.get(ns, []),
                    whole=serving_model if ns in named else None,
                    left=left,
                    delete=delete,
                    since_ms=since_ms,
                )
            )
        return waiting


async def _reverify_in(
    org: str,
    namespace: str,
    models: Sequence[str],
    stopped: _Moved | None,
    *,
    whole: str | None,
    left: vector_copy.CopyRows,
    delete: DeleteRows,
    since_ms: int,
) -> bool | _Moved:
    """One hold of `reverify` in one namespace: every cluster moves under the model
    `whole` when given, while its centroids were all taken before the census, else those
    holding a row of `left` under each of `models`. Whether it ended (False: it waits
    for the next run), or the re-centre that stopped at the hold's budget, which the next
    hold goes on from (`stopped`)."""
    async with clusters_lease(org, namespace, wait_s=ERASURE_WAIT_SECONDS) as mine:
        if not mine:
            return False
        spent = _hold_budget()
        serving, detail = await generation_row(org, namespace)
        read = whole is None or not serving
        # decided at each hold: one that ended a re-centre of every cluster stamped it
        every = whole is not None and _taken_ms(detail) < since_ms
        for model in [whole] if whole else models:
            moved = await _recentre(
                org,
                namespace,
                model,
                serving,
                detail,
                left,
                reason="re-verify",
                spent=spent,
                whole=every,
                since_ms=since_ms,
                stopped=stopped,
            )
            if moved is None:
                continue
            if not moved.done:
                return moved
            serving, read = moved.serving, True
        await _keep_only(org, namespace, serving)
        for model in models:
            await delete(namespace, model)
        return read


def _epoch_ms(at: datetime) -> int:
    """A naive UTC time in epoch milliseconds, as `vi.stamp_ms` reads a stamp."""
    return int(at.replace(tzinfo=UTC).timestamp() * 1000)


def _taken_ms(detail: Mapping[str, Any]) -> int:
    """When every centroid a `generation` row names was last taken, on the store's
    clock: its serve after a training, or a re-centre of every cluster, from its first
    hold."""
    return max(vi.stamp_ms(detail.get(k)) or 0 for k in ("trained_at", RECENTRED_AT))


async def clear_namespaces(org: str, namespaces: Sequence[str], delete: DeleteNamespace) -> int:
    """For a namespace erasure no legal hold narrows: each namespace's copy rows, every
    one of its document centroids, its `generation` and `maintenance` rows and the
    clusters its `recentre` row records, under its clusters lease, so no split or
    assignment writes one back. The rows deleted. LeaseBusy as for
    `recentre_and_delete`."""
    with _erasure_statements():
        deleted = 0
        for ns in sorted(set(namespaces)):
            async with clusters_lease(org, ns, wait_s=ERASURE_WAIT_SECONDS) as mine:
                if not mine:
                    raise leases.LeaseBusy(lease_name(org, ns))
                due = await vector_recentre.due_in(org, ns)
                deleted += await delete(ns)
                await _keep_only(org, ns, 0)
                await _write_generation_row(org, ns, 0, {})
                await _write_maintenance(org, ns, "", {})
                await vector_recentre.settle(org, ns, due)
        return deleted


async def split_pending(org: str, namespace: str) -> bool:
    """Whether a split is under way in the namespace. A build trains only once it
    ended, so the build's rewrite never moves a split's copies beside the rows they
    were copied from."""
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.MAINTENANCE_SLOT], org=org, namespace=namespace
    )
    return bool(rows) and rows[0]["value"] == SPLIT


# --- The maintenance pass ---


@dataclass
class _Pass:
    model: str
    started: float
    # The `generation` and `maintenance` rows, as the pass read them after the builds,
    # by (org, namespace, slot).
    slots: dict[tuple[str, str, str], dict[str, Any]]
    # The fresh tier of each settled namespace, as its last count left it.
    fresh: dict[tuple[str, str], int] = field(default_factory=dict)

    def spent(self) -> bool:
        """Whether the worker's pass budget is used up; raises when the pass was stopped."""
        pass_context.check_stop()
        return time.monotonic() - self.started > build.PASS_BUDGET_SECONDS

    def row(self, org: str, namespace: str, slot: str) -> dict[str, Any]:
        return self.slots.get((org, namespace, slot)) or {}


# The rows a turn reads: the namespace's serving generation and its upkeep's.
_TURN_SLOTS: Final = [methods.GENERATION_SLOT, methods.MAINTENANCE_SLOT]


def settled(state: IndexState, slots: Callable[[str], Mapping[str, Any]]) -> bool:
    """Whether a namespace's clusters are its upkeep's to change: its method is `ivf`
    with a build that is ready or failed, or `hnsw`, or its move away from `ivf` keeps
    them serving (`_kept_by_move`), and it has a serving generation. A build under way
    owns them."""
    if not methods.generation_of(str(slots(methods.GENERATION_SLOT).get("value") or "")):
        return False
    if state.method == vi.IVF:
        return state.build in (vi.READY, vi.FAILED)
    return state.method == vi.HNSW or _kept_by_move(state)


def _kept_by_move(state: IndexState) -> bool:
    """Whether the namespace's move to a scan (`IndexState.move`) keeps `ivf` serving:
    until its check passes, or until the next set once it failed. The writers file rows
    into the clusters meanwhile (`ivf_routers.serving_value`), and no `ivf` build owns
    the namespace."""
    move = state.move()
    return move is not None and move.serving == vi.IVF and move.target != vi.IVF


def _due(p: _Pass, org: str, namespace: str) -> bool:
    """Whether the namespace has a split to finish, or its clusters are due a count."""
    row = p.row(org, namespace, methods.MAINTENANCE_SLOT)
    if row.get("value"):
        return True
    return not row or int(row.get("age_ms") or 0) >= MAINTENANCE_INTERVAL_SECONDS * 1000


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """One pass over every clustered namespace, after the `ivf` builds and the copy
    count over the same state read and the same orgs that take work
    (`build.AfterPass`), inside the worker's pass budget: each split under way goes on,
    whatever the state of its build or the namespace's method (one moved off `ivf` and
    `hnsw` would keep its copies under both ids), and each settled namespace due a count,
    one whose move away from `ivf` keeps its clusters serving among them (`settled`),
    has its recorded clusters re-centred, then is counted, its rows of no cluster
    assigned and its oversized clusters split. A namespace whose lease another holder
    keeps waits for the next pass. The largest fresh tier of the settled namespaces goes
    to `loom.vector_ivf.fresh_rows`. Its outcomes are named `maintenance.<outcome>`; with
    no namespace it reads nothing."""
    if not after.states or after.refused is None or budget.switched_off():
        return {}
    set_query_tag(QUERY_TAG)
    rows = await index_state.read_slots(DOCUMENT_INDEX, _TURN_SLOTS)
    p = _Pass(
        model=get_embedder().model_name,
        started=after.started,
        slots={(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows},
    )
    asked = [
        s
        for s in after.states
        if s.method in (vi.IVF, vi.HNSW)
        or _kept_by_move(s)
        or p.row(s.org, s.namespace, methods.MAINTENANCE_SLOT).get("value") == SPLIT
    ]
    if not asked:
        return {}
    outcome: Counter[str] = Counter()
    for state in asked:
        org, ns = state.org, state.namespace
        if not org_registry.takes_work(org, after.refused):
            continue
        maintenance = p.row(org, ns, methods.MAINTENANCE_SLOT)
        if maintenance.get("value") != SPLIT and not settled(state, partial(p.row, org, ns)):
            continue
        p.fresh[(org, ns)] = int(dict(maintenance.get("detail") or {}).get(FRESH_ROWS) or 0)
        if not _due(p, org, ns) or p.spent():
            continue
        try:
            outcome[f"maintenance.{await _turn(p, org, ns)}"] += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their turn
            pass_context.note_failure(e, "ivf maintenance")
            log.warning(
                "ivf maintenance: %s/%s stays as it is: %s",
                log_value(org),
                log_value(ns),
                error_summary(e),
            )
            outcome["maintenance.errors"] += 1
    budget.record_fresh_rows({_CLASS: max(p.fresh.values(), default=0)})
    return dict(outcome)


async def _turn(p: _Pass, org: str, namespace: str) -> str:
    """One namespace's turn under its lease, over its rows and its build read again
    there: an `ivf` build's turn earlier in the pass may have begun again since the
    pass's state read. A re-centre of the recorded clusters that the pass's budget stops
    short goes on at the next turn, before the count. What it did."""
    async with clusters_lease(org, namespace) as mine:
        if not mine:
            return "busy"
        rows = {
            str(r["slot"]): r
            for r in await index_state.read_slots(
                DOCUMENT_INDEX, _TURN_SLOTS, org=org, namespace=namespace
            )
        }
        generation = rows.get(methods.GENERATION_SLOT) or {}
        serving = methods.generation_of(str(generation.get("value") or ""))
        served = dict(generation.get("detail") or {})
        maintenance = rows.get(methods.MAINTENANCE_SLOT) or {"value": "", "detail": {}, "age_ms": 0}
        if maintenance["value"] == SPLIT:
            return await _resume(p, org, namespace, serving, served, maintenance)
        state = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
        if not settled(state, lambda slot: rows.get(slot) or {}):
            return "unsettled"
        value = str(generation.get("value") or "")
        cents = await ivf_routers.load_generation(org, namespace, p.model, value)
        if cents is None:
            return "unread"
        due = await vector_recentre.due_in(org, namespace)
        moved = await _recentre_recorded(
            org, namespace, p.model, serving, served, due, spent=p.spent, upkept=True
        )
        if moved is not None and not moved.done:
            return "recentring"
        if moved is not None and moved.serving != serving:
            cents = await ivf_routers.load_generation(org, namespace, p.model, moved.value)
            if cents is None:
                return "unread"
        return await _count_and_split(p, org, namespace, cents, dict(maintenance["detail"]))


async def _recentre_recorded(
    org: str,
    namespace: str,
    model: str,
    serving: int,
    served: dict[str, Any],
    due: vector_recentre.Due,
    *,
    spent: Callable[[], bool],
    upkept: bool = False,
    stopped: _Moved | None = None,
) -> _Moved | None:
    """Move the clusters `due` records to the means of their rows as a new generation and
    settle the record of those it moved: all of them, or those up to where the hold's budget
    stopped it, the others left to the next hold (`stopped`) or turn. In a namespace whose
    clusters are the upkeep's (`upkept`, as `settled` finds them) every other generation is
    deleted. Elsewhere only the one it replaces is, and the record is settled once the
    namespace holds no other generation: one a build under way trained may hold a mean taken
    with a row since deleted, so the record stays, and the upkeep re-centres those clusters
    once that generation serves. The record stays too while a serving generation is not read
    under `model` (one stored under the model before an embedder change, until a build
    replaces it). None when nothing is recorded or no generation serves under `model`."""
    if not due.clusters:
        return None
    moved = await _recentre(
        org,
        namespace,
        model,
        serving,
        served,
        NONE_ERASED,
        reason="purge",
        spent=spent,
        cids=due.clusters,
        stopped=stopped,
    )
    kept = serving if moved is None else moved.serving
    if upkept:
        await _keep_only(org, namespace, kept)
    elif kept != serving:
        await vector_centroids.delete_generation(org, namespace, _CLASS, "", generation=serving)
    if moved is None and serving:  # the serving generation is not read under `model`
        return None
    # every recorded cluster, when no generation serves to hold one
    read = due if moved is None or moved.done else due.upto(moved.upto)
    if upkept or await vector_centroids.generation_span(org, namespace, _CLASS, "") in (
        (0, 0),
        (kept, kept),
    ):
        await vector_recentre.settle(org, namespace, read)
    return moved


def _unsplit(detail: Mapping[str, Any]) -> dict[int, int]:
    """The clusters a split could not halve, each with the rows it held then (`UNSPLIT`)."""
    return {int(c): int(n) for c, n in detail.get(UNSPLIT) or ()}


async def _count_and_split(
    p: _Pass, org: str, namespace: str, cents: ivf.Centroids, detail: dict[str, Any]
) -> str:
    """Count the clusters, assign the rows of none once they are many, and begin the
    split of the largest oversized ones, those a split could not halve left out until
    they grow."""
    sizes = await copy_repo.cluster_sizes(org, namespace, model=p.model)
    # the count's time: each write that follows the count stamps it, or keeps the stamp
    detail.pop(COUNTED_AT, None)
    ids = {int(c) for c in cents.ids}
    fresh = sum(n for c, n in sizes.items() if c not in ids)
    bound = 2 * settings.vector_ivf_target_cluster_rows
    unsplit = {c: n for c, n in _unsplit(detail).items() if bound < sizes.get(c, 0) <= n}
    oversized = sorted(
        ((n, c) for c, n in sizes.items() if c in ids and n > bound and c not in unsplit),
        reverse=True,
    )
    assigned = 0
    if fresh >= settings.vector_ivf_target_cluster_rows:
        assigned = await assign(org, namespace, model=p.model, cents=cents, spent=p.spent)
        fresh -= assigned
    p.fresh[(org, namespace)] = fresh
    detail |= {FRESH_ROWS: fresh, OVERSIZED: len(oversized), UNSPLIT: sorted(unsplit.items())}
    if oversized and not p.spent():
        cids = [c for _n, c in oversized[:SPLITS_PER_PASS]]
        if await _split(p, org, namespace, cents, cids, sizes, detail):
            return "split"
    await _write_maintenance(org, namespace, "", detail, stamp=(COUNTED_AT,))
    return "assigned" if assigned else "counted"


async def assign(
    org: str,
    namespace: str,
    *,
    model: str,
    cents: ivf.Centroids,
    spent: Callable[[], bool],
) -> int:
    """Move the copy rows of no cluster of `cents` into their nearest one, a batch at a
    time in key order until none is left, `spent()`, or the namespace's rewrite deletes
    unapplied reach `copy_repo.REWRITE_DELETES_AHEAD`, as the build's rewrite does; the
    rows moved. Its last delete is sent again and waits until every replica applied it,
    and with it every one before (ClickHouse applies a table's mutations in order), so
    the next pass reads none of the former rows again."""
    ids = (int(cents.ids[0]), int(cents.ids[-1]))
    after: copy_repo.RewriteKey = (0, 0, "", 0, 0)
    moved = 0
    while (
        not spent()
        and await copy_repo.rewrites_unapplied(org, namespace) < copy_repo.REWRITE_DELETES_AHEAD
    ):
        rows = await copy_repo.rewrite_rows(
            org, namespace, model=model, ids=ids, after=after, rows=ASSIGN_BATCH_ROWS
        )
        if not rows:
            break
        keys = await rewrite_batch(org, namespace, model=model, cents=cents, ids=ids, rows=rows)
        await copy_repo.delete_rewritten(org, namespace, model=model, keys=keys)
        after = keys[-1]
        moved += len(rows)
    if moved:
        await copy_repo.delete_rewritten(org, namespace, model=model, keys=[after], wait=True)
    return moved


async def rewrite_batch(
    org: str,
    namespace: str,
    *,
    model: str,
    cents: ivf.Centroids,
    ids: tuple[int, int],
    rows: list[dict[str, Any]],
    deadline: float = math.inf,
) -> list[copy_repo.RewriteKey]:
    """Insert `rows` again, each under its nearest cluster of `cents` and its band; the
    keys of their former rows, which the caller deletes by literal key and former
    cluster. [] with nothing written when the clusters are found past `deadline`
    (`time.monotonic()`).

    A row whose key a cluster of `ids` holds already, which a pass stopped before its
    delete was applied moved, is not inserted again (`copy_repo.rewritten_keys`). The row
    inserted again of each whose former row a delete outside the lease took meanwhile is
    deleted (`drop_unheld`)."""
    keys = [copy_repo.copy_key(r) for r in rows]
    cids, held = await asyncio.gather(
        asyncio.to_thread(ivf.assign_rows, [r["embedding"] for r in rows], cents),
        copy_repo.rewritten_keys(org, namespace, model=model, ids=ids, keys=keys),
    )
    if time.monotonic() > deadline:
        return []
    inserted = [
        (r, key, cid) for r, key, cid in zip(rows, keys, cids, strict=True) if key not in held
    ]
    await copy_repo.insert_copy_rows(
        [vector_copy.rewritten(r, cid, cents.band) for r, _key, cid in inserted]
    )
    await drop_unheld(org, namespace, model=model, moved=[(key, cid) for _r, key, cid in inserted])
    return keys


async def drop_unheld(
    org: str,
    namespace: str,
    *,
    model: str,
    moved: Sequence[tuple[copy_repo.RewriteKey, int]],
) -> None:
    """For rows a copy under the clusters lease inserted again, each its former key (set,
    cluster, address, chunk, version) and the cluster it went to: delete, on every
    replica, the row inserted again of each whose former row is gone, which a delete
    outside the lease took while the copy was in flight (`vector_recentre`'s
    docstring)."""
    if not moved:
        return
    held = await copy_repo.held_keys(org, namespace, model=model, keys=[k for k, _c in moved])
    gone = [(k[0], int(to), k[2], k[3], k[4]) for k, to in moved if k not in held]
    if gone:
        await copy_repo.delete_rewritten(org, namespace, model=model, keys=gone, wait=True)


async def _split(
    p: _Pass,
    org: str,
    namespace: str,
    cents: ivf.Centroids,
    cids: Sequence[int],
    sizes: Mapping[int, int],
    detail: dict[str, Any],
) -> bool:
    """Split `cids` (steps 1 to 4 of the module's docstring, the wait aside). `detail`:
    the counts of the `maintenance` row, which it updates: each of `cids` that did not
    split leaves the `oversized` count for `UNSPLIT`, and each that did leaves it when
    the split ends. False when no cluster split, or the `generation` row moved
    meanwhile, with nothing of the split kept and the row the caller's to write."""
    g = cents.generation
    first = ivf.next_cid({*map(int, cents.ids), *sizes})
    pairs = [(int(c), first + i) for i, c in enumerate(cids)]
    new = max(g, await vector_centroids.latest_generation(org, namespace, _CLASS, "")) + 1
    plan = {**detail, "pairs": pairs, "generation": new, "model": p.model, "phase": COPYING}
    await _write_maintenance(org, namespace, SPLIT, plan, stamp=(COUNTED_AT,))
    began = time.monotonic()
    means: dict[int, copy_repo.Mean] = {}
    kept: list[tuple[int, int]] = []
    unsplit = _unsplit(detail)
    for cid, to in pairs:
        if sides := await _halve(p, org, namespace, cid, to):
            means |= sides
            kept.append((cid, to))
        else:
            unsplit[cid] = sizes[cid]
    detail[OVERSIZED] = max(0, int(detail[OVERSIZED]) - (len(pairs) - len(kept)))
    detail[UNSPLIT] = sorted(unsplit.items())
    if not kept:
        return False
    # The pairs split, before the switch: a split resumed after it goes on with these.
    plan.update(detail, pairs=kept)
    await _write_maintenance(org, namespace, SPLIT, plan, keep=(COUNTED_AT,))
    at = {int(c): i for i, c in enumerate(cents.ids)}
    matrix = cents.matrix.copy()
    for cid, _to in kept:
        matrix[at[cid]] = ivf.unit_rows(means[cid][1][None])[0]
    tos = [to for _cid, to in kept]
    ids = np.concatenate([cents.ids, np.asarray(tos, dtype=np.uint32)])
    matrix = np.vstack([matrix, ivf.unit_rows(np.stack([means[to][1] for to in tos]))])
    rows = [means[int(c)][0] if int(c) in means else sizes.get(int(c), 0) for c in ids]
    await vector_centroids.write_generation(
        org,
        namespace,
        _CLASS,
        "",
        model=p.model,
        generation=new,
        ids=ids,
        matrix=matrix,
        rows=rows,
        seed=new,
    )
    serving, served = await generation_row(org, namespace)
    if serving != g:  # a build or an erasure moved the generation: undo
        await _undo(org, namespace, p.model, kept, serving)
        return False
    served.update(
        {methods.FILED_IDS: [int(ids[0]), int(ids[-1])]},
        clusters=_clusters(ids, matrix),
        split=len(kept),
        reason="split",
    )
    # each side's centroid is the mean of its rows
    _carry_members(served, g, new, moved=[cid for cid, _to in kept])
    await _write_generation_row(org, namespace, new, served)
    await _write_maintenance(
        org,
        namespace,
        SPLIT,
        {**plan, "phase": SWITCHED},
        keep=(COUNTED_AT,),
        stamp=(SWITCHED_AT,),
    )
    log.info(
        "ivf split %s/%s generation=%d clusters=%d seconds=%.1f",
        log_value(org),
        log_value(namespace),
        new,
        len(kept),
        time.monotonic() - began,
    )
    return True


async def _halve(
    p: _Pass, org: str, namespace: str, cid: int, to: int
) -> dict[int, copy_repo.Mean]:
    """Copy the rows of `cid` nearer the second of two centres its sample gives under
    `to`: the live rows and mean of each side, or {} with the copies deleted when one
    side holds no live row (a cluster of one vector repeated, say)."""
    sample = await copy_repo.split_sample(
        org, namespace, model=p.model, cid=cid, rows=SPLIT_SAMPLE_ROWS
    )
    if len(sample) < 2:
        return {}
    centres = await asyncio.to_thread(
        ivf.split_centres, sample, seed=cid, deadline=time.monotonic() + SPLIT_TRAIN_SECONDS
    )
    await copy_repo.copy_side_b(org, namespace, model=p.model, cid=cid, to=to, centres=centres)
    if gone := await copy_repo.unheld_copies(org, namespace, model=p.model, cid=cid, to=to):
        # a delete outside the lease took these rows while the copy ran: their copies go,
        # on every replica, before the means are read (`vector_recentre`'s docstring)
        await copy_repo.delete_moved(org, namespace, model=p.model, cid=to, keys=gone, wait=True)
    sides = await copy_repo.split_means(
        org, namespace, model=p.model, cid=cid, to=to, centres=centres
    )
    if cid in sides and to in sides:
        return sides
    await copy_repo.delete_copies(org, namespace, model=p.model, cid=to)
    return {}


async def _undo(
    org: str, namespace: str, model: str, pairs: Sequence[tuple[int, int]], serving: int
) -> None:
    """Undo a split reads never switched to: its copies, the only rows under the new
    ids, then every generation but the serving one."""
    for _cid, to in pairs:
        await copy_repo.delete_copies(org, namespace, model=model, cid=to)
    await _keep_only(org, namespace, serving)


async def _resume(
    p: _Pass,
    org: str,
    namespace: str,
    serving: int,
    served: dict[str, Any],
    maintenance: Mapping[str, Any],
) -> str:
    """Go on with the split the `maintenance` row names: undo one reads never switched
    to (its phase `copying`, and the serving generation holding none of its new ids),
    and once no read can route by the generation before, delete the rows it copied
    from the clusters they left, a page at a time until the pass's budget is spent,
    when the row names the last key deleted for the next pass to go on after (a page
    deleted again deletes nothing), then the generations below the serving one. A
    re-centre since the switch (`served`, the `generation` row) took each split
    cluster's mean with the rows it copied out: each is re-centred from its rows once
    every delete is applied, over as many passes as the re-centre takes, the row naming
    how far it went. A split that switched goes on though the serving generation no
    longer holds its new ids (an erasure of the release before empties the `generation`
    row): its deletes may have begun, so its copies may be the only rows of their keys,
    and they stay under the new ids, which a read of the copy as one cluster scans and
    the next training or assignment files."""
    detail = dict(maintenance["detail"])
    pairs = [(int(c), int(t)) for c, t in detail.get("pairs") or ()]
    model = str(detail.get("model") or p.model)
    rest = {k: v for k, v in detail.items() if k not in _PLAN}
    switched = await _switched(org, namespace, model, serving, [t for _c, t in pairs])
    if detail.get("phase") != SWITCHED:
        if not switched:
            await _undo(org, namespace, model, pairs, serving)
            await _write_maintenance(org, namespace, "", rest, stamp=(COUNTED_AT,))
            return "undone"
        # switched, but stopped before saying so
        detail["phase"] = SWITCHED
        await _write_maintenance(org, namespace, SPLIT, detail, stamp=(SWITCHED_AT,))
        return "switched"
    done = detail.get(_DELETED_TO)  # the deletes began, so the hold has passed
    if not done and int(maintenance.get("age_ms") or 0) < vi.SEARCH_HOLD_SECONDS * 1000:
        return "split_waiting"
    last: tuple[int, tuple[int, str, int, int]] | None = None
    for cid, to in pairs:
        after: tuple[int, str, int, int] = (0, "", 0, 0)
        if done:
            if int(done[0]) != cid:  # a pair before it, whose rows are deleted
                continue
            after, done = (int(done[1]), str(done[2]), int(done[3]), int(done[4])), None
        while keys := await copy_repo.moved_keys(
            org, namespace, model=model, to=to, after=after, rows=MOVED_PAGE_ROWS
        ):
            await copy_repo.delete_moved(org, namespace, model=model, cid=cid, keys=keys)
            after = keys[-1]
            if p.spent():
                detail[_DELETED_TO] = [cid, *after]
                await _write_maintenance(org, namespace, SPLIT, detail)
                return "split_waiting"
        last = (cid, after)
    if last is not None:
        # The deletes are sent without waiting; a mutation is applied after every one
        # sent before it, so this delete of the last key again, which waits for every
        # replica, returns once all are applied. Until then a re-centre of a split
        # cluster, this one's or an erasure's once the row is cleared, would count the
        # rows it copied out.
        await copy_repo.delete_moved(
            org, namespace, model=model, cid=last[0], keys=[last[1]], wait=True
        )
    if switched and serving != int(detail.get("generation") or 0):
        stopped = None
        if recentred := detail.get(_RECENTRED_TO):
            stopped = _Moved(int(recentred[0]), False, int(recentred[1]))
        moved = await _recentre(
            org,
            namespace,
            model,
            serving,
            served,
            NONE_ERASED,
            reason=SPLIT,
            spent=p.spent,
            cids={cid for cid, _to in pairs},
            stopped=stopped,
        )
        if moved is not None and not moved.done:
            if last is not None:  # every delete is applied: the next pass goes on from here
                detail[_DELETED_TO] = [last[0], *last[1]]
            detail[_RECENTRED_TO] = [moved.serving, moved.upto]
            await _write_maintenance(org, namespace, SPLIT, detail)
            return "split_waiting"
        serving = serving if moved is None else moved.serving
    await vector_centroids.delete_generations_below(org, namespace, _CLASS, "", generation=serving)
    rest[OVERSIZED] = max(0, int(rest.get(OVERSIZED) or 0) - len(pairs))
    await _write_maintenance(org, namespace, "", rest)
    _count("splits", len(pairs))
    return "split_done"


async def _switched(
    org: str, namespace: str, model: str, serving: int, new_ids: Sequence[int]
) -> bool:
    """Whether reads route by a generation that holds a split's new ids: the split
    switched, and a re-centre since keeps every id."""
    if not serving:
        return False
    generation = await vector_centroids.read_generation(
        org, namespace, _CLASS, "", model=model, generation=serving
    )
    return generation is not None and all(t in generation.rows for t in new_ids)
