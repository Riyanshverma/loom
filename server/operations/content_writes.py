"""The content ops whose calls write.

A content op (`Operation.returns_content`) answers only once the namespaces its reply
serves from are recorded as its run's reads (`server.memory.app.run_reads`). When that
record cannot be stored after the handler answered, the reply of an op listed here is
served with its run marked incomplete: the call has written by then, and a refusal would
have the client send the write again. Any other content op is a read, a new op included:
its reply is refused then, an audited read (`knowledge.synthesize`) and one at a higher
role (`erasure.export`) too, since a resend writes no more than an audit row.
`tests/unit/test_run_reads_census.py` asks each content op that is not `read_only` to be
listed here or named a read in `tests/unit/run_reads_census.json`.
"""

from __future__ import annotations

from typing import Final

WRITES: Final = frozenset({
    "code.coverage.watch", "code.draft_doc", "code.repo.set_documents", "code.repo_group.set",
    "context.offload", "decision.outcome", "decision.record", "entity.decide", "experiment.record",
    "governance.declassify", "hypothesis.record", "inbox.register", "knowledge.add",
    "knowledge.bulk_add", "knowledge.corrections.apply", "knowledge.corrections.cancel",
    "knowledge.corrections.checkpoint", "knowledge.corrections.close", "knowledge.corrections.open",
    "knowledge.dataset_approve", "knowledge.delete", "knowledge.draft_decide",
    "knowledge.legal_hold.place", "knowledge.legal_hold.release", "knowledge.legal_hold.update",
    "knowledge.links.audit", "knowledge.source.add", "knowledge.source.held",
    "knowledge.source.rotate",
    "knowledge.source.set_rules", "knowledge.source.update", "knowledge.source.worker_assign",
    "knowledge.update_metadata", "knowledge.upsert", "live.source.add", "live.source.approve",
    "live.source.check", "live.source.rotate", "memory.append_batch", "memory.bulk_set",
    "memory.consolidate", "memory.import_curated", "memory.move", "memory.pin",
    "memory.record.write", "memory.set", "memory.set_aside", "memory.set_from_messages",
    "namespace.apply_ontology", "namespace.confirm_ontology", "namespace.guide_set",
    "namespace.register_ontology", "namespace.set_inherited_ontology", "observe.record",
    "org.set_model_calls", "policy.set",
    "procedure.evolve", "procedure.fork", "procedure.revise", "question.answer", "question.ask",
    "requirement.record", "run.intent", "session.brief_save", "skill.decide", "skill.fork",
    "skill.save", "stewardship.assign",
    "stewardship.review", "task.accept", "task.block", "task.cancel", "task.claim", "task.complete",
    "task.create", "task.defer", "task.fail", "task.heartbeat", "task.progress", "task.pull",
    "task.reassign", "task.reopen", "task.resume", "task.unblock", "task.update", "task.wont_do",
})  # fmt: skip
