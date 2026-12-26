"""Build, verify and drop the index of each vector class with a shared graph table
(code, conversations, entities, tracker and other) for each namespace whose method for
the class is `hnsw`: one worker per class. A pass with no such namespace and none left
to drop is one read of the class's state table."""

from server.core.vectors.index.build import MAX_PASS_SECONDS as MAX_PASS_SECONDS
from server.core.vectors.index.classes import CLASS_INDEXES, VectorClass
from server.memory.app.class_index_build import run_once
from server.workers import pass_context
from server.workers.status import record_pass


async def _run_pass(cls: VectorClass) -> dict[str, int]:
    """One pass of the class's worker. The supervisor tags the worker's statements."""
    worker = CLASS_INDEXES[cls].worker
    with record_pass(worker, trace_pass=False) as rec:
        outcome = await run_once(cls)
        rec.outcome = dict(outcome)
    if not outcome:
        pass_context.mark_idle()
    return outcome


async def run_code_pass() -> dict[str, int]:
    """Build, verify and drop the code vector index (chunks and file cards) of each
    namespace whose code method is `hnsw`."""
    return await _run_pass("code")


async def run_conversations_pass() -> dict[str, int]:
    """Build, verify and drop the conversation vector index (turns and session digests)
    of each namespace whose conversation method is `hnsw`."""
    return await _run_pass("conversations")


async def run_entities_pass() -> dict[str, int]:
    """Build, verify and drop the entity vector index (entity vectors) of each namespace
    whose entity method is `hnsw`."""
    return await _run_pass("entities")


async def run_tracker_pass() -> dict[str, int]:
    """Build, verify and drop the tracker vector index of each namespace whose tracker
    method is `hnsw`."""
    return await _run_pass("tracker")


async def run_other_pass() -> dict[str, int]:
    """Build, verify and drop the category vector index of each namespace whose method
    for the class other is `hnsw`."""
    return await _run_pass("other")
