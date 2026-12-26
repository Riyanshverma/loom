"""Build, verify and drop the memory vector index and the memory chunk index of each
namespace whose method is `hnsw`. A pass with no such namespace and none left to drop
is two reads of the state table, one for each index."""

from server.core.ch import set_query_tag
from server.core.vectors.index.build import MAX_PASS_SECONDS as MAX_PASS_SECONDS
from server.memory.app.vector_index_build import WORKER, run_once
from server.workers import pass_context
from server.workers.status import record_pass


async def run_pass() -> dict[str, int]:
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER, trace_pass=False) as rec:
        outcome = await run_once()
        rec.outcome = dict(outcome)
    if not outcome:
        pass_context.mark_idle()
    return outcome
