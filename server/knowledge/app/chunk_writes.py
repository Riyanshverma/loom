"""Every statement that makes a chunk live writes its vector copy row and its index row
first.

Each chunk row that carries a vector has a row in `loom.chunk_ivf`, the narrow coded
copy of its vector (`server/knowledge/domain/vector_copy.py`), whatever its namespace's
search method, except in a derived shadow, which a search only scans
(`vector_copy.holds`). A namespace whose document vector search method is `hnsw` also has
a row in `loom.chunk_vectors` for each live chunk of the serving model. A live chunk with no
copy or index row is a chunk a read of those tables misses, so the order is fixed here,
for the three ways a chunk becomes live: a batch insert, a copy (a move's, a re-flag's
or a tag rewrite's) and a restore. The copy row goes in first, then the index row, and
the failure of either is the write's failure, before `loom.chunks` holds anything. A
chunk statement that fails after them leaves rows with no live chunk, which no read
returns.

A row of a namespace with a serving centroid generation takes its cluster, assigned by
the process's cached centroids; any other row the fresh tier (`cid` 0), which every read
probes, so a row is found by the first read after its write either way.

Every write takes its copy rows, with no gate: the runner applies the migration
`VECTORS_IN_COPY_MIGRATION` only once every copy is complete, and the build before this
one, which serves beside it during a rolling upgrade, erases the copy too. A restore
writes no copy row: the copy keeps the rows of retired versions.

Once every live replica of every deployment runs `VECTORS_IN_COPY_MIGRATION`
(`vectors_dropped`), a chunk of a namespace that drops its vector
(`vector_copy.drops_vector`) is stored with an empty vector beside its real width: its copy
row, written first, holds the vector, and so does its index row. A copy of chunks (a
move's, a re-flag's or a tag rewrite's) takes the vectors of its copy and index rows from
the copy rows of the chunks it copies, and leaves them out of the chunks it writes.

An index row has the width the table's index is declared for. Where the serving model
has another width, as on a plain deployment whose model was chosen at another width
than the configured one until its next embedding rebuild, a write takes no index row:
a part that holds a vector of another width cannot be merged into a part with a graph.

A chunk write to a namespace with no method row costs one cached state lookup, its copy
statement and its chunk statement. A tag rewrite copies many documents' chunks in one
statement (`copy_revisions`), and their copy and index rows in one more each. Retiring
and deleting chunks write nothing to the index table.

An index row carries its chunk's `created_at` and retention stamps, so the two expire
together: a copy gives its three statements one time and the target's stamps.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from server.core import governance_journal, instances
from server.core.datetimes import naive_utc_now_seconds
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.core.vectors.index import domain as index_domain
from server.core.vectors.index import ivf
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.knowledge.app import ivf_routers
from server.knowledge.domain import vector_copy, vector_index
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import vector_copy as vector_copy_repo
from server.knowledge.store import vector_index as vector_index_repo
from server.memory.app.provenance import writer_actor

if TYPE_CHECKING:
    from server.knowledge.store.chunks import ChunkInsertRow

log = logging.getLogger(__name__)


async def vectors_dropped() -> bool:
    """Whether a chunk of a namespace that drops its vector (`vector_copy.drops_vector`)
    is stored without it: every live replica of every deployment runs
    `VECTORS_IN_COPY_MIGRATION`, so none reads the chunks' vectors. The answer is kept
    `instances.FLEET_CACHE_S`, so writes read the fleet once a period, and a replica of an
    older build that comes back closes it again; a fleet that cannot be read is closed,
    which only stores bytes."""
    return await instances.fleet_at_cached(vector_copy.VECTORS_IN_COPY_MIGRATION)


@asynccontextmanager
async def _copy_write(namespaces: Collection[str]) -> AsyncIterator[None]:
    """A failed copy statement answers a retryable 503 before anything else is written;
    the log names every namespace the statement wrote."""
    try:
        yield
    except Exception as e:
        log.warning(
            "knowledge write: the vector copy of %s was not written: %s",
            log_value(sorted(namespaces)),
            error_summary(e),
        )
        raise BackendUnavailableError(
            vector_copy.COPY_NOT_WRITTEN, operation="knowledge.vector_copy"
        ) from e


@asynccontextmanager
async def _index_write(namespace: str) -> AsyncIterator[None]:
    """A failed index statement answers a retryable 503 that names the remedy."""
    try:
        yield
    except Exception as e:
        log.warning(
            "knowledge write: the vector index of %s was not written: %s",
            log_value(namespace),
            error_summary(e),
        )
        raise BackendUnavailableError(
            vector_index.INDEX_NOT_WRITTEN, operation="knowledge.vector_index"
        ) from e


async def _assigned(rows: list[ChunkInsertRow]) -> dict[tuple[str, str, str], ivf.Assigned]:
    """The cluster of each row that carries a vector, for each (org, namespace, model)
    of the batch with a serving centroid generation (`ivf_routers.centroids`). The
    assignment is matrix products over every centroid, so it runs off the event loop.
    Any other row goes into the fresh tier, which every read probes."""
    groups: dict[tuple[str, str, str], list[ChunkInsertRow]] = {}
    for r in rows:
        if vector_copy.carries_vector(r):
            groups.setdefault(vector_copy.cluster_key(r), []).append(r)
    out: dict[tuple[str, str, str], ivf.Assigned] = {}
    for (org, namespace, model), group in groups.items():
        cents = await ivf_routers.centroids(org, namespace, model)
        if cents is None:
            continue
        cids = await asyncio.to_thread(ivf.assign_rows, [r["embedding"] for r in group], cents)
        out[(org, namespace, model)] = ivf.Assigned(cids, cents.band)
    return out


async def insert_chunks(rows: list[ChunkInsertRow]) -> int:
    """Insert a chunk batch: first its copy rows, none of a derived shadow's, each with its
    cluster in a clustered namespace (`_assigned`), then the index rows of its namespaces
    whose index takes rows (`index_state.indexed_namespaces`: the rows of the serving
    document model, at the width the index is declared for), then the chunks, each
    copied one without its vector once the fleet stores none (`vectors_dropped`)."""
    if not rows:
        return 0
    copied = [r for r in rows if vector_copy.holds(r["namespace"])]
    if copied:
        copies = vector_copy.copy_rows(copied, clusters=await _assigned(copied))
        if copies:
            async with _copy_write({c["namespace"] for c in copies}):
                await vector_copy_repo.insert_copy_rows(copies)
    index_rows: list[dict[str, Any]] = []
    # The org and namespace of the batch's own rows, never a caller's value.
    for org in sorted({r["org"] for r in rows}):
        namespaces = await index_state.indexed_namespaces(DOCUMENT_INDEX, org)
        if not namespaces:
            continue
        index_rows += vector_index.index_rows(
            # A hidden chunk takes no index row (`vector_index._INDEXABLE`).
            (cast("dict[str, Any]", r) for r in rows if r["org"] == org and not r.get("hidden")),
            namespaces=namespaces,
            model=get_embedder().model_name,
            width=await index_state.index_width(DOCUMENT_INDEX, org),
        )
    if index_rows:
        async with _index_write(index_rows[0]["namespace"]):
            await vector_index_repo.insert_index_rows(index_rows)
    if any(vector_copy.drops_vector(r["namespace"]) for r in copied) and await vectors_dropped():
        # The copy row holds the vector; the width stays the vector's. The caller's rows
        # keep theirs, so a retry of the write takes its copy rows again.
        rows = [
            cast("ChunkInsertRow", {**r, "embedding": []})
            if vector_copy.drops_vector(r["namespace"]) and vector_copy.carries_vector(r)
            else r
            for r in rows
        ]
    return await chunks_repo.insert_chunks(rows)


async def copy_revision(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    to_revision: int,
    flags: chunks_repo.ChunkFlags | None = None,
    labels: tuple[int, Sequence[str]] | None = None,
) -> bool:
    """A move's copy of a document's chunks into `to_namespace`, or a revision's chunks
    re-flagged with `flags` or relabelled with `labels` (`chunks.copy_revision`): its copy
    rows first, then its index rows when that namespace's method is `hnsw`, then the
    chunks, without their vectors once the fleet stores none (`vectors_dropped`). Whether
    every chunk landed."""
    stamp, created_at = await _copy_stamp(org, to_namespace)
    if vector_copy.holds(to_namespace):
        async with _copy_write([to_namespace]):
            await vector_copy_repo.copy_revision_rows(
                org,
                namespace,
                source_uri,
                revision=revision,
                upto_version=upto_version,
                to_namespace=to_namespace,
                to_version=to_version,
                stamp=stamp,
                created_at=created_at,
                flags=flags,
                labels=labels,
            )
    width = await _width_of_index(org, to_namespace)
    if width:
        shown = (
            None
            if flags is None
            else [i for i, h in zip(flags.idx, flags.hidden, strict=True) if not h]
        )
        async with _index_write(to_namespace):
            await vector_index_repo.copy_revision_rows(
                org,
                namespace,
                source_uri,
                revision=revision,
                upto_version=upto_version,
                to_namespace=to_namespace,
                to_version=to_version,
                model=get_embedder().model_name,
                dim=width,
                stamp=stamp,
                created_at=created_at,
                shown=shown,
            )
    return await chunks_repo.copy_revision(
        org,
        namespace,
        source_uri,
        revision=revision,
        upto_version=upto_version,
        to_namespace=to_namespace,
        to_version=to_version,
        to_revision=to_revision,
        stamp=stamp,
        created_at=created_at,
        flags=flags,
        labels=labels,
        drop_vector=await _drops(to_namespace),
    )


async def copy_revisions(
    org: str, namespace: str, moves: Sequence[chunks_repo.RevisionMove]
) -> bool:
    """A tag rewrite's copy of many documents' chunks to their new versions with their new
    tags (`chunks.copy_revisions`): their copy rows first, then their index rows when the
    namespace's method is `hnsw`, then the chunks, without their vectors once the fleet
    stores none (`vectors_dropped`). Whether every chunk landed."""
    if not moves:
        return True
    stamp, created_at = await _copy_stamp(org, namespace)
    if vector_copy.holds(namespace):
        async with _copy_write([namespace]):
            await vector_copy_repo.copy_revisions_rows(
                org, namespace, moves, stamp=stamp, created_at=created_at
            )
    width = await _width_of_index(org, namespace)
    if width:
        async with _index_write(namespace):
            await vector_index_repo.copy_revisions_rows(
                org,
                namespace,
                moves,
                model=get_embedder().model_name,
                dim=width,
                stamp=stamp,
                created_at=created_at,
            )
    return await chunks_repo.copy_revisions(
        org,
        namespace,
        moves,
        stamp=stamp,
        created_at=created_at,
        drop_vector=await _drops(namespace),
    )


async def _drops(namespace: str) -> bool:
    """Whether a chunk written to `namespace` now stores no vector: the namespace drops
    it (`vector_copy.drops_vector`) and the fleet stores none (`vectors_dropped`)."""
    return vector_copy.drops_vector(namespace) and await vectors_dropped()


async def unretire(
    org: str, namespace: str, source_uri: str, versions: Sequence[int], at: datetime
) -> None:
    """A restore's un-retirement of a document's ingestions (`restore.unretire`), their
    index rows filled first when the namespace's method is `hnsw`: of the chunks not
    past their expiry, as a build fills them. Their copy rows were kept when they were
    retired."""
    width = await _width_of_index(org, namespace)
    if width:
        scope = (org, namespace)
        days = await retention_stamp.index_ttl_days(DOCUMENT_INDEX.index_table, {scope})
        async with _index_write(namespace):
            await vector_index_repo.fill_versions(
                org,
                namespace,
                source_uri,
                versions,
                model=get_embedder().model_name,
                dim=width,
                days=days[scope],
            )
    await restore_repo.unretire(org, namespace, source_uri, versions, at)


async def _copy_stamp(org: str, namespace: str) -> tuple[tuple[int, int, int], datetime]:
    """What a copy into `namespace` gives every row it writes, its copy rows, index rows
    and chunks: the namespace's retention stamps (`retention_days`, `org_retention_days`,
    `warm_days`) and one time, to the second, so the three cross their expiry together."""
    found = (await retention_stamp.stamps({(org, namespace)}))[(org, namespace)]
    stamp = (found.retention_days, found.org_retention_days, found.warm_days)
    return stamp, naive_utc_now_seconds()


async def _width_of_index(org: str, namespace: str) -> int:
    """The vector width the namespace's index rows have; 0 when the namespace takes
    none (`index_state.indexed_namespaces`), or the table holds no index."""
    if namespace not in await index_state.indexed_namespaces(DOCUMENT_INDEX, org):
        return 0
    return await index_state.index_width(DOCUMENT_INDEX, org)


async def _state_without_index(org: str, namespace: str) -> list[dict[str, Any]] | None:
    """The org's state rows, read now, when they show no index of the namespace that
    takes rows: no graph asked for, and no `build` row that keeps a graph serving
    (`index_domain.indexed_namespaces`). None when they show one or cannot be read:
    only a state that was read says a namespace has no index."""
    rows = await index_state.state_rows(DOCUMENT_INDEX, org, fresh=True)
    if rows is None or namespace in index_domain.indexed_namespaces(rows):
        return None
    return rows


async def reset_after_erasure(org: str, namespace: str) -> None:
    """Remove the vector a write that raced an erasure put in the index table, which
    the erasure's own step may have run too early to remove. The state is read now,
    not from the cache the write used. A namespace whose index takes rows is asked to
    build its index again, and so is one whose state cannot be read. A namespace with
    no index (the erasure deleted its state, or its method was turned off and the
    build has dropped the index) loses its partitions of the index table: no search
    reads them, and no build would empty them. The state is read once more after that
    drop: a method turned on while it ran makes what it removed the rows of an index,
    which is then asked to be built again. A namespace whose index the build has still
    to drop keeps its rows for that drop: a search that read the graph as asked for may
    still read the index, and the build drops it once none does. One whose method was
    turned off is asked to be built again all the same: a method turned on again before
    that drop would leave the build a `ready` row to vouch for, and the reset makes it
    begin from an empty partition. One with no override is not: a reset beside the
    build row a pass wrote behind an erasure of its state would ask for that graph
    again, and a set or the build's discovery that asks for it writes a reset of its
    own. Never raises: the write it follows has its own answer, and the erasure's step
    resets the index too."""
    try:
        rows = await _state_without_index(org, namespace)
        if rows is not None and not index_domain.drop_to_come(rows, namespace):
            # The namespace has no index, so no search reads these partitions. An erasure
            # the write raced recorded their removal; a caller that could not read the
            # waiting erasures only presumes one.
            with governance_journal.not_journalled("erasure.fence"):
                await saga_steps.drop_chunk_vectors_without_index(org, namespace)
            if await _state_without_index(org, namespace) is not None:
                return
        elif rows is not None and not index_domain.overridden(rows, namespace):
            return  # the build drops the graph no one asks for (`disable`)
        await index_state.request_reset(
            DOCUMENT_INDEX,
            org,
            [namespace],
            index_domain.RESET_ERASURE,
            actor=writer_actor("process:knowledge-write"),
        )
    except Exception as e:  # noqa: BLE001 — the write's own answer stands, not this
        log.error(
            "knowledge write: the index rows of an erased write stay in %s: %s",
            log_value(namespace),
            error_summary(e),
        )
