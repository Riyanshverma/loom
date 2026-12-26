"""The build of each namespace's document vector index: first the upgrade's pin of the
namespaces from before the staging build to their scan (`vector_index_upgrade`), then
the discovery of the namespaces past the graph minimum that follow the class default,
whose graphs it queues (`vector_index_discovery`), then core's build
(`server/core/vectors/index/build.py`) over the chunk statements of
`server/knowledge/store/vector_index.py`, with the erasure steps, the embedder, the
audit log, the worker's pass context and the namespace's retention as its hooks, then
the check of each namespace's move to a scan or to clusters (`vector_method_move`), then
the `ivf` build of each namespace whose method is `ivf` (`vector_ivf_build`), then the
count of every namespace's coded copy (`vector_copy_state`), then the upkeep of every
clustered copy (`vector_ivf_maintenance`)."""

from __future__ import annotations

from server.core import governance_journal
from server.core.vectors.index import build
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.knowledge.app import (
    vector_copy_state,
    vector_index_discovery,
    vector_index_upgrade,
    vector_ivf_build,
    vector_ivf_maintenance,
    vector_method_move,
)
from server.knowledge.domain import vector_index as docs
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import INDEX_SPECS
from server.observability import audit
from server.workers import pass_context

WORKER = docs.DOCUMENT_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


async def _after_pass(after: build.AfterPass) -> dict[str, int]:
    """The checks of the moves to a scan or to clusters, then the `ivf` builds, then the
    copy count, then the upkeep of the clustered copies, over the `hnsw` pass's state
    read, inside its budget, of which the first two leave the upkeep its end; the `ivf`
    builds take their slots from the builds in flight it left. The deletes the build
    names a journal path for are its own (`vector_index.ivf_build`); the others, copy
    rows moved into another cluster and centroid generations no read routes by, are the
    upkeep's housekeeping (`knowledge.vector_upkeep`)."""
    with governance_journal.not_journalled("knowledge.vector_upkeep"):
        outcome = await vector_method_move.run_once(after)
        outcome |= await vector_ivf_build.run_once(after)
        outcome |= await vector_copy_state.run_once(after)
        return outcome | await vector_ivf_maintenance.run_once(after)


HOOKS = build.BuildHooks(
    drop=saga_steps.drop_chunk_vectors_of_build,
    delete_build_row=saga_steps.delete_chunk_vector_build_row,
    drop_partitions=saga_steps.drop_vector_partitions_of_build,
    audit=audit.emit,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
    expiry_days=retention_stamp.index_ttl_days,
)
DOCUMENTS = build.Plane(
    docs.DOCUMENT_INDEX,
    repo,
    HOOKS,
    batch_rows=docs.FILL_BATCH_ROWS,
    spare_keys=docs.CANDIDATE_SPARE_KEYS,
    parse_key=docs.parse_key,
    worn=docs.worn,
    indexes=INDEX_SPECS,
    after_pass=_after_pass,
    searched=True,
)


async def run_once() -> dict[str, int]:
    """One pass of the document index build: the upgrade's pin of the orgs it has still
    to mark, then the discovery of the orgs it is due for, then the build over every
    namespace that holds a state row (`build.run_once`), with the `ivf` builds and the
    copy count over the same read."""
    outcome = await vector_index_upgrade.run_once(
        model=_model, check_stop=HOOKS.check_stop, note_failure=HOOKS.note_failure
    )
    outcome |= await vector_index_discovery.run_once(
        model=_model, check_stop=HOOKS.check_stop, note_failure=HOOKS.note_failure
    )
    return outcome | await build.run_once(DOCUMENTS)
