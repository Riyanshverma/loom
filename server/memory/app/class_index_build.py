"""The build of each namespace's index of the vector classes code, conversations,
entities, tracker and other: core's build (`server/core/vectors/index/build.py`) over
each class's statements (`server/core/vectors/index/class_store.py`), with the erasure
steps, the embedder, the audit log and the worker's pass context as its hooks.

A class's index is built for a namespace whose `method` row in the class's state table
says `hnsw`, and fills every base table and scope of the class at once: one build of a
namespace fills each agent's partition of a conversation. Each class has a worker of its
own, so every class's ready indexes are vouched for within their stamp's freshness.

Every class's build lives here, beside the memory index's: its hooks are the erasure
saga's steps and the embedder, which core may not import, and it counts every index of
the deployment against the memory budget (`INDEX_SPECS`), which this package lists.
"""

from __future__ import annotations

import functools
from collections.abc import Collection, Mapping
from typing import Final

from server.core.vectors.index import build
from server.core.vectors.index import state as index_state
from server.core.vectors.index.class_store import ClassIndexStore, parse_key
from server.core.vectors.index.classes import CLASS_INDEXES, VectorClass
from server.core.vectors.index.domain import READY_AT, IndexState
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.domain.vector_index import (
    CANDIDATE_SPARE_KEYS,
    DEAD_ROWS_SECONDS,
    DEAD_ROWS_SHARE,
    FILL_BATCH_ROWS,
)
from server.memory.domain.vector_index import INDEX_SPECS
from server.observability import audit
from server.settings import settings
from server.workers import pass_context


def _model() -> str:
    return get_embedder().model_name


async def _no_expiry(
    _table: str, scopes: Collection[tuple[str, str]]
) -> dict[tuple[str, str], int]:
    """A class's index rows carry no TTL: 0 for every namespace. A row whose base row
    expired is a dead row, which `worn` counts."""
    return dict.fromkeys(scopes, 0)


def worn(counts: Mapping[str, int], state: IndexState) -> bool:
    """Whether a class's index is to be built again from an empty partition: its dead
    rows, those that name no live head under their scope, passed their bound, a share of
    the index or any at all in a build ready for seven days, as the document index's.
    A row held twice counts as a dead one: a writer that sends a batch again sends its
    index rows again, and a search reads a key once whatever rows name it."""
    dead = counts["dead"] + counts["n"] - counts["keys"]
    ready_ms = state.ages_ms.get(READY_AT, 0)
    return dead > DEAD_ROWS_SHARE * counts["n"] or bool(
        dead and ready_ms > DEAD_ROWS_SECONDS * 1000
    )


def _plane(cls: VectorClass) -> build.Plane:
    hooks = build.BuildHooks(
        drop=functools.partial(saga_steps.drop_class_vectors_of_build, cls),
        delete_build_row=functools.partial(saga_steps.delete_class_vector_build_row, cls),
        drop_partitions=saga_steps.drop_vector_partitions_of_build,
        audit=audit.emit,
        model=_model,
        expiry_days=_no_expiry,
        check_stop=pass_context.check_stop,
        note_failure=pass_context.note_failure,
        resume_cursor=pass_context.resume_cursor,
        set_cursor=pass_context.set_cursor,
    )
    return build.Plane(
        CLASS_INDEXES[cls],
        ClassIndexStore(cls),
        hooks,
        batch_rows=FILL_BATCH_ROWS,
        spare_keys=CANDIDATE_SPARE_KEYS,
        parse_key=parse_key,
        worn=worn,
        indexes=INDEX_SPECS,
        searched=True,
    )


PLANES: Final[Mapping[VectorClass, build.Plane]] = {cls: _plane(cls) for cls in CLASS_INDEXES}


async def graph_rows(cls: VectorClass, org: str, namespace: str) -> int:
    """The rows the namespace's graph of the class holds once built, at the model and the
    width a build takes (the embedder's model, the width the graph table declares): what
    `knowledge.vector_search_set` prices a class graph by."""
    spec = CLASS_INDEXES[cls]
    dim = await index_state.declared_width(spec) or settings.embedding_dim
    store = ClassIndexStore(cls)
    return await store.graph_rows(org, namespace, model=_model(), dim=dim)


async def run_once(cls: VectorClass) -> dict[str, int]:
    """One pass of the class's index build over every namespace that holds a state row
    (`build.run_once`)."""
    return await build.run_once(PLANES[cls])
