"""Build, verify and drop the document vector index of each namespace whose graph is
asked for: by a `method` row that says `hnsw`, or, with no override while the documents
default is `hnsw`, by the discovery, which queues the graph of each namespace past the
graph minimum (`vector_index_discovery`). A pass with no such namespace is one read of
the state table, beside the discovery's reads of the fleet and of the orgs it is due
for; with no org due, the discovery reads nothing until the next org's row is an hour
old."""

from server.core.ch import set_query_tag
from server.core.vectors.index.build import MAX_PASS_SECONDS as MAX_PASS_SECONDS
from server.knowledge.app.vector_index_build import WORKER, run_once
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
