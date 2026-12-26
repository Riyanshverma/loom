"""Every way content reaches a labelled or dependent table is accounted for: each op that
may take content computes a label per write or per entry, or is listed with the reason it
does not yet; each op listed in `DERIVES` that stores rows built from rows it read says
whether they carry those rows' labels; each statement that inserts into such a table,
its table named or listed in `_insert_sites.UNRESOLVED`, is listed with what labels or
carries its rows; and each background worker states how it treats labels
(`server.workers.derivation_census`). An op may take content when its input has a field a
tag or name rule calls content, or a string field no rule classifies (an input model need
not classify its fields, so a text field under any other name counts), or when a hook
sends it session text (`session_content`). An op that takes no content and stores rows it
read is found by review, not by this test: `DERIVES` is its list.

A defect this fails on: a new op, worker or insert that stores content built from
restricted reads in the namespace itself, where readers without those namespaces are
served it.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from collections.abc import Collection, Iterable, Mapping
from typing import Any, get_args

from pydantic import BaseModel

from server.core import label_scope
from server.operations.base import Operation, Role
from server.operations.content import content_fields, unclassified
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.workers import registry
from server.workers.derivation_census import DERIVATION_CENSUS
from tests.integration.label_store_cases import INGEST_CASES, STORE_CASES
from tests.unit._insert_sites import UNRESOLVED, server_sites, sites

CONTENT_TABLES = label_scope.LABELLED_TABLES | label_scope.DEPENDENT_TABLES

# (file, function) of each insert into a content table -> what labels or carries its rows:
# `op:<name>` for one op's write, `worker:<name>` for one worker's, `carry:<why>` for a
# rewrite or copy whose rows keep the label columns of the rows they replace, and
# `store:<why>` for the one insert of a table that ops and workers reach, whose rows
# take the label columns their caller computed. A statement at module level is listed
# under the name it is assigned to.
SITES: dict[tuple[str, str], str] = {
    ("server/core/schema/prechecks.py", "FILL_COPY"): (
        "carry:the copy rows an upgrade writes for the chunk rows a store from before the "
        "copy holds, selected from those rows with their label columns"
    ),
    ("server/identity/store/skills.py", "insert_rows"): (
        "store:the skill rows of skill.save, skill.fork, skill.decide and skill.delete; the "
        "first three are listed in UNLABELLED, and skill.delete rewrites a row it read with "
        "its columns"
    ),
    ("server/knowledge/store/chunks.py", "insert_chunks"): (
        "store:the chunks of a document write, each with its document row's label set"
    ),
    ("server/knowledge/store/chunks.py", "copy_revision"): (
        "carry:a move or a revision copy inserts a document's chunks again, columns kept"
    ),
    ("server/knowledge/store/chunks.py", "copy_revisions"): (
        "carry:a tag rewrite copies chunks to their document's new version, columns kept"
    ),
    ("server/knowledge/store/conversations.py", "append"): "op:conversation.append",
    ("server/knowledge/store/vector_copy.py", "_INSERT"): (
        "carry:the copy rows of chunk rows, written from those rows with their label columns"
    ),
    ("server/knowledge/store/vector_copy.py", "insert_copy_rows"): (
        "store:the copy rows of a chunk batch, each with its chunk row's label columns"
    ),
    ("server/knowledge/store/conversations.py", "insert_embedding"): (
        "store:the vector row of a stored turn, with the turn's label columns"
    ),
    ("server/knowledge/store/conversations.py", "_embedding_versions"): (
        "carry:a turn's vector rows again, with the turn's label columns"
    ),
    ("server/knowledge/store/conversations.py", "_reconcile_sql"): (
        "carry:the vector rows a turn lacks, built from the turn's row and its columns"
    ),
    ("server/knowledge/store/documents.py", "publish"): (
        "store:the document rows of every knowledge write: knowledge.upsert and "
        "knowledge.bulk_add label theirs, the ingest ops declare theirs, the others are "
        "listed in UNLABELLED"
    ),
    ("server/knowledge/store/reports.py", "insert_version"): "op:knowledge.reports.update",
    ("server/memory/app/reembed.py", "_rewrite_page"): (
        "carry:a re-embed rewrites a turn's vector rows with every other column, label "
        "columns included"
    ),
    ("server/workers/pg_publish_jobs.py", "insert"): (
        "carry:publishes the record rows a request committed to the Postgres authority, with "
        "the label columns it stored"
    ),
    ("server/memory/app/consolidate.py", "_vector"): (
        "carry:the vector row of a merged summary, with the summary row's label, the union "
        "of the merged rows' labels"
    ),
    ("server/memory/app/records.py", "restamp_records"): (
        "carry:a record's fields rewritten in place, with the record's label columns"
    ),
    ("server/memory/app/records.py", "_write_in_clickhouse"): "op:memory.record.write",
    ("server/memory/app/records.py", "write_closed_record"): "op:memory.record.write",
    ("server/memory/app/working_memory.py", "_insert"): "op:working_memory.set",
    ("server/memory/store/inserts.py", "insert_memory_versions"): (
        "store:the memory rows of every memory write, each with the label its op computed "
        "or carried"
    ),
    ("server/memory/store/inserts.py", "insert_embedding_rows"): (
        "store:the vector rows of stored memories, each with its memory row's label set"
    ),
    ("server/memory/store/pg_shared.py", "insert_vectors"): (
        "carry:the shared tier's vector rows of a promoted memory, with its row's columns"
    ),
    ("server/memory/store/shared.py", "insert_shared_embedding"): (
        "carry:the shared tier's vector row of a promoted memory, with its row's columns"
    ),
    ("server/memory/store/pg_working_memory.py", "_LOCK"): (
        "store:a placeholder row that locks a new block's key, holding no content"
    ),
    ("server/memory/store/pg_working_memory.py", "_PUT"): (
        "store:a block's row under the authority, with the label its op computed"
    ),
    ("server/memory/store/pg_working_memory.py", "_COPY"): (
        "carry:the boot copy of every block, label columns included"
    ),
    ("server/memory/store/record_rewrites.py", "_RESTAMP"): (
        "carry:a record rewritten in place, with its label columns"
    ),
    ("server/memory/store/records.py", "_COPY_ACTIVE_RECORDS"): (
        "carry:active records copied with every column, label columns included"
    ),
    ("server/memory/store/refusals.py", "insert_content_rows"): (
        "store:the raw chunks of a memory write, with the memory row's label set"
    ),
    ("server/memory/store/session_briefs.py", "insert"): "op:session.brief_save",
    ("server/memory/store/session_briefs.py", "insert_committed"): "op:session.brief_save",
}

# The reasons several ops share below.
_READS = "reads and answers; stores no row of a labelled table"
_TASK = "changes a task in loom.tasks and its events, which hold no labelled row"
_CODE = "writes code index or repository registry tables, which hold no labelled row"
_SOURCE = "stores a source's registration, settings or sync state, no labelled table"
_WORKER_SETUP = "registers, approves or links a source worker, no labelled table"
_LIVE = "stores a live source's registration or spec, no labelled table"
_TRACKER = "stores a tracker source's registration, no labelled table"
_ORG = "stores an org's settings, issuers, domains or admins, no labelled table"
_GRANTS = "stores a grant or an invitation in the namespace registry, no labelled table"
_TRANSFER = "stores an instance transfer's state; its worker copies rows with their label columns"
_SCHEMA = "stores a record schema in loom.memory_schemas, which holds no memory content"
_SUITE = "stores a regression suite's drafts or results, which the table census lists unlabelled"
_CORRECTION = (
    "stores a correction's state in loom.corrections, which the table census lists unlabelled"
)
_TOMBSTONES = "tombstones rows it read; each tombstone keeps its row's label columns"
_REWRITES = "rewrites rows it read with their label columns; adds no text of its own"
_COMPOSITE = (
    "stores a composite read's declaration and card in loom.knowledge_composites, no labelled table"
)

# Ops whose input may carry content but which store none in a labelled or dependent table:
# they write elsewhere, or rewrite or tombstone rows they read with those rows' label
# columns, with why.
NOT_STORING: dict[str, str] = {
    "admin.users": _READS,
    "assistant.ask": "answers from reads and stores no row of a labelled table",
    "assistant.feedback.close": (
        "stores the closed copy of a viewer's label on an answer in loom.answer_feedback, "
        "which the table census lists unlabelled"
    ),
    "assistant.feedback.list": _READS,
    "assistant.feedback.submit": (
        "stores a viewer's label and note on an answer in loom.answer_feedback, which the "
        "table census lists unlabelled"
    ),
    "blacklist.add": "stores a pattern; the rows holding it are tombstoned with their columns",
    "blacklist.remove": "removes a pattern from loom.blacklist, no labelled table",
    "code.calibrate": _CODE,
    "code.coverage.unwatch": _CODE,
    "code.coverage.watch": _CODE,
    "code.draft_doc": (
        "writes a document draft in loom.document_drafts, which the table census lists "
        "unlabelled; knowledge.draft_decide publishes it"
    ),
    "code.hook_events": "records hook events in loom.code_hook_events, no labelled table",
    "code.outcome": "records a code search's outcome in loom.code_search_outcome",
    "code.paths_ingest": _CODE,
    "code.refresh": (
        "indexes a repository into the code tables and follows its memory links and "
        "document anchors in side tables, as the code_ingest worker does"
    ),
    "code.reindex": _CODE,
    "code.repo.add": _CODE,
    "code.repo.remove": "erases a repository's index and copies, keeping no new text",
    "code.repo.remove_all": "erases every repository's index and copies, keeping no new text",
    "code.repo.set_access": _CODE,
    "code.repo.set_documents": _CODE,
    "code.repo_group.delete": _CODE,
    "code.repo_group.set": _CODE,
    "code.scip_ingest": _CODE,
    "collection.budget_set": "stores a collection's budget in the namespace registry",
    "collection.create": "names a collection in its registry, an unlabelled table",
    "collection.document_rules_set": "stores a collection's document rules, no labelled table",
    "collection.move": "moves a collection in loom.collections, no labelled table",
    "collection.settings_set": "stores a collection's settings in the namespace registry",
    "conflicts.allowlist_remove": "removes a pair from loom.conflict_allowlist",
    "conflicts.resolve": "allows a pair or tombstones the losing side with its row's columns",
    "content.screen_terms.list": _READS,
    "content.screen_terms.set": (
        "stores an org's outbound screen terms and detector actions in "
        "loom.content_screen_terms, no labelled table"
    ),
    "context.offload": "stores a blob in loom.context_blobs, an unlabelled table",
    "conversation.create": (
        "opens a thread in loom.conversation_threads, a derived table whose row carries only "
        "the removals of the turns a title was written from"
    ),
    "conversation.update": "renames a thread in loom.conversation_threads",
    "cost.record_turns": "records a session's token use in loom.agent_turn_usage",
    "credentials.list": _READS,
    "curator.status": _READS,
    "delegation.admin_consent.list": _READS,
    "delegation.admin_consent.revoke": (
        "ends a bot's group consent in loom.delegation_consents, no labelled table"
    ),
    "delegation.admin_consent.set": (
        "stores a bot's group consent in loom.delegation_consents, no labelled table"
    ),
    "delegation.consent_link": "mints a consent link; stores no row of a labelled table",
    "entity.decide": "stores an identity decision in loom.entity_decisions, unlabelled",
    "entity.suggestions": _READS,
    "erasure.export": "exports a person's rows to the caller; stores none",
    "erasure.request": "erases rows in place; adds no text",
    "erasure.speaker_preview": "previews a speaker erasure's items, which name rows",
    "erasure.suppressions_list": _READS,
    "erasure.suppressions_remove": "removes a speaker suppression, no labelled table",
    "extraction_policy.set": "stores an extraction policy, no labelled table",
    "governance.declassify": (
        "rewrites the rows it selects with their label narrowed by the namespaces it drops; "
        "its reason goes to the audit row alone"
    ),
    "grants.accept_invite": _GRANTS,
    "grants.create": _GRANTS,
    "grants.invite": _GRANTS,
    "grants.list_invites": _READS,
    "grants.resolve": _READS,
    "grants.share_agent": _GRANTS,
    "grants.unshare_agent": _GRANTS,
    "inbox.policy_set": "stores an inbox's poster policy, no labelled table",
    "inbox.principals": _READS,
    "inbox.register": "registers an inbox in loom.task_inboxes, no labelled table",
    "instance.absorb": _TRANSFER,
    "instance.bundle.get_part": _TRANSFER,
    "instance.bundle.put_part": _TRANSFER,
    "instance.export": _TRANSFER,
    "instance.import": _TRANSFER,
    "knowledge.access.explain": _READS,
    "knowledge.bulk_delete": _TOMBSTONES,
    "knowledge.composite.approve": _COMPOSITE,
    "knowledge.composite.remove": _COMPOSITE,
    "knowledge.composite.set": _COMPOSITE,
    "knowledge.corrections.cancel": _CORRECTION,
    "knowledge.corrections.checkpoint": _CORRECTION,
    "knowledge.corrections.close": "closes a correction in loom.corrections, unlabelled",
    "knowledge.corrections.get": _READS,
    "knowledge.corrections.list": _READS,
    "knowledge.corrections.open": _CORRECTION,
    "knowledge.dataset_approve": "approves a dataset's columns, a document's stored form",
    "knowledge.dedup_list": _READS,
    "knowledge.delete": _TOMBSTONES,
    "knowledge.gaps.list": _READS,
    "knowledge.legal_hold.get": "previews a hold; writes nothing",
    "knowledge.legal_hold.list": _READS,
    "knowledge.legal_hold.place": "stores a hold's targets, which name rows, no content",
    "knowledge.legal_hold.release": "releases a hold in loom.legal_holds, no labelled table",
    "knowledge.legal_hold.update": "stores a hold's targets, which name rows, no content",
    "knowledge.links.audit": (
        "stores an audit's sample labels in loom.link_audit_labels, no labelled table"
    ),
    "knowledge.links.confirm": (
        "adds a decided assertion to a link in the item link tables, no labelled table"
    ),
    "knowledge.move": (
        "moves documents and their chunks to new addresses, columns kept; a source with a default label is refused"
    ),
    "knowledge.query_history.add": "registers a query history source, no labelled table",
    "knowledge.query_history.list": _READS,
    "knowledge.reports.evidence": (
        "adds item references to a report's row, rewritten with its label columns"
    ),
    "knowledge.schema_checks.set": "stores schema checks, which the table census lists unlabelled",
    "knowledge.source.add": "registers a source and its rules, an unlabelled table",
    "knowledge.source.check": _SOURCE,
    "knowledge.source.exclude": "excludes items of a source; their copies are tombstoned",
    "knowledge.source.held": (
        "puts a held span back into the source copy it was cut from, rewritten with its "
        "columns, or purges the copy"
    ),
    "knowledge.source.import_archive": (
        "queues an archive import; the sync turn writes its documents under live sync's label"
    ),
    "knowledge.source.list_org": _READS,
    "knowledge.source.locate": _READS,
    "knowledge.source.push_confirm": _SOURCE,
    "knowledge.source.remove": "removes a source; its copies are tombstoned with their columns",
    "knowledge.source.rotate": _SOURCE,
    "knowledge.source.set_retention": _SOURCE,
    "knowledge.source.set_rules": "stores a source's rules, an unlabelled table",
    "knowledge.source.update": "stores a source's settings, an unlabelled table",
    "knowledge.source.worker.claim": (
        "opens a worker turn; copies it overtakes are retired with their columns"
    ),
    "knowledge.source.worker.commit": (
        "ends a worker turn; copies the turn did not keep are retired with their columns"
    ),
    "knowledge.source.worker.put_identities": (
        "stores a source's users as entity records and its groups in the identity "
        "tables, no labelled table"
    ),
    "knowledge.source.worker.renew": "renews a worker turn's claim, no labelled table",
    "knowledge.source.worker.stored": _READS,
    "knowledge.source.worker_approve": _WORKER_SETUP,
    "knowledge.source.worker_assign": _WORKER_SETUP,
    "knowledge.source.worker_assign_preview": _READS,
    "knowledge.source.worker_enroll": _WORKER_SETUP,
    "knowledge.source.worker_register": _WORKER_SETUP,
    "knowledge.source.worker_resources": _READS,
    "knowledge.source.worker_unlink": _WORKER_SETUP,
    "knowledge.suites.add_draft": _SUITE,
    "knowledge.suites.decision_label": (
        "stores a decision sample's claims, labels and adjudications (spans, pointers and "
        "dates) in loom.decision_strata, which the table census lists unlabelled"
    ),
    "knowledge.suites.decision_sample": (
        "stores a decision sample's rule and item references in loom.decision_strata, which "
        "the table census lists unlabelled"
    ),
    "knowledge.suites.dismiss_drafts": _SUITE,
    "knowledge.suites.get": _READS,
    "knowledge.suites.publish": "stores a regression suite, an unlabelled table",
    "knowledge.suites.submit_results": _SUITE,
    "knowledge.synthesize": "answers a synthesis of documents it reads; stores none",
    "knowledge.vector_search_set": "stores a namespace's vector search method",
    "live.catalogue.confirm": (
        "confirms a held catalogue partition in the catalogue's state row and an audit row; "
        "the next refresh writes loom.entity_records, which the table census lists unlabelled"
    ),
    "live.source.add": _LIVE,
    "live.source.approve": _LIVE,
    "live.source.check": _LIVE,
    "live.source.rotate": _LIVE,
    "live.source.set_spec": _LIVE,
    "memory.apply": "deletes, expires, locks, labels or demotes rows it read, columns kept",
    "memory.copy_rule.set": "stores a copy rule in loom.memory_copy_rules, no labelled table",
    "memory.dedup_collapse": _TOMBSTONES,
    "memory.definitions.list": _READS,
    "memory.delete_version": _TOMBSTONES,
    "memory.demote": "retires a memory's shared copy; its own row keeps its columns",
    "memory.instructions_sync": "records which instruction files mark which keys, by key",
    "memory.link": "stores an edge in loom.operator_edges, which the table census lists unlabelled",
    "memory.lock": _REWRITES,
    "memory.outcome": "counts an outcome; a quarantine rewrites the row with its columns",
    "memory.outcome_run": "counts a run's outcomes in loom.memory_usage_events",
    "memory.redact": "scrubs text out of stored versions in place; adds no text",
    "memory.reindex": "embeds stored rows again; each vector row takes its row's label set",
    "memory.restore": "writes a version back with every column it had, label columns included",
    "memory.suggest_change": (
        "stores an asked change in loom.memory_change_requests, no labelled table; "
        "memory.change_request_decide applies it"
    ),
    "memory.suggestion_decide": (
        "decides link suggestions; an accepted supersede tombstones rows with their columns"
    ),
    "memory.unlock": _REWRITES,
    "memory_schema.approve": _SCHEMA,
    "memory_schema.propose": _SCHEMA,
    "memory_schema.register": _SCHEMA,
    "namespace.apply_ontology": (
        "stores an ontology file's terms and its applied version, no labelled table"
    ),
    "namespace.confirm_ontology": "confirms an ontology's code references, no labelled table",
    "namespace.guide_set": "stores the namespace guide, an unlabelled table",
    "namespace.list": _READS,
    "namespace.register": "registers a namespace or its settings in loom.namespaces",
    "namespace.register_category": "registers a category, an unlabelled table",
    "namespace.register_ontology": "stores a namespace's ontology, no labelled table",
    "namespace.set_inherited_ontology": (
        "stores a namespace's choices over seed terms in loom.namespace_ontology"
    ),
    "namespace.snapshot": "snapshots rows in loom.namespace_snapshots, columns kept",
    "observe.crystallize": (
        "marks a session's observations ready, each rewritten with its label columns"
    ),
    "ops.projection_failures.list": _READS,
    "ops.projection_failures.retry": (
        "runs failed projections of stored rows again; what they write takes each row's "
        "label columns"
    ),
    "org.domain.add": _ORG,
    "org.domain.remove": _ORG,
    "org.domain.verify": _ORG,
    "org.issuers.delete": _ORG,
    "org.issuers.set": _ORG,
    "org.list": _READS,
    "org.model_calls": _READS,
    "org.set_model_calls": _ORG,
    "org.sso.set": _ORG,
    "org.update": _ORG,
    "person.alias_add": "stores a person's alias in loom.person_aliases, no content",
    "person.alias_remove": "removes a person's alias from loom.person_aliases",
    "policy.delete": "removes a history policy, no labelled table",
    "policy.set": "stores a history policy in loom.namespace_policies",
    "procedure.record_run": "records a procedure's run in loom.procedure_runs, unlabelled",
    "profile_schema.set": "stores a profile schema, no labelled table",
    "question.ask": "stores a question as a task in loom.tasks, an unlabelled table",
    "run.begin": "opens a run in the run tables, which hold no labelled row",
    "run.complete": "closes a run in the run tables",
    "run.grade": (
        "grades runs in loom.agent_runs; the proposal policy then rewrites the proposals "
        "they used with their label columns"
    ),
    "run.intent": "records a run's intent in the run tables",
    "run.progress": "records a run's progress in the run tables",
    "stewardship.assign": "records a steward in loom.stewardship_events, unlabelled",
    "stewardship.review": "records a steward's review in loom.stewardship_events",
    "task.accept": _TASK,
    "task.block": _TASK,
    "task.cancel": _TASK,
    "task.claim": _TASK,
    "task.complete": _TASK,
    "task.create": "stores a task, an unlabelled table",
    "task.defer": _TASK,
    "task.fail": _TASK,
    "task.heartbeat": _TASK,
    "task.progress": _TASK,
    "task.pull": _TASK,
    "task.reassign": _TASK,
    "task.reopen": _TASK,
    "task.resume": _TASK,
    "task.unblock": _TASK,
    "task.update": "stores a task, an unlabelled table",
    "task.wont_do": _TASK,
    "tracker.source.add": _TRACKER,
    "tracker.source.remove": _TRACKER,
    "tracker.source.rotate": _TRACKER,
    "tracker.source.set_mapping": _TRACKER,
    "ui.vitals": "counts dashboard timings; stores no row of a labelled table",
    "usage.month": _READS,
    "webhook.register": (
        "stores a webhook's URL, secret variable name, event types and tag filter in "
        "loom.memory_webhooks, no labelled table"
    ),
}

# Ops that store content in a labelled table with no label computed from the writer's
# reads yet: each row is stored in the namespace itself. Shrinks as each one is labelled.
# The copies, the forks and the move take no content field and write a row read from
# another namespace, so the content check does not find them: they are listed here by name.
UNLABELLED: dict[str, str] = {
    "conversation.append": "stores a turn in the thread's namespace",
    "conversation.import": "stores imported turns in the thread's namespace",
    "conversation.save_message": "stores a turn in the thread's namespace",
    "decision.outcome": "rewrites a decision with the outcome it sends, under its row's label",
    "decision.record": (
        "stores a decision's scenario, reasoning and alternatives as a record and a memory "
        "in the namespace"
    ),
    "decision.review": "rewrites a decision's fields from a person's correction",
    "experiment.record": "stores an experiment's record and memory in the namespace",
    "hypothesis.record": "stores a hypothesis's record and memory in the namespace",
    "knowledge.add": "stores a document in the namespace; knowledge.upsert labels it",
    "knowledge.corrections.apply": "stores a correction's outputs as memories in the namespace",
    "knowledge.draft_decide": "publishes a draft's text as a document in the namespace",
    "knowledge.ingest": "stores an upload's extraction in the namespace",
    "knowledge.reports.request_removal": "stores a removal request and its note as a report",
    "knowledge.reports.submit": "stores a report and its text in the namespace",
    "knowledge.reports.update": "stores a report's resolution under the report's own row",
    "knowledge.update_metadata": "rewrites a document's title and tags in place",
    "learnings.review": "stores an accepted learning as a memory in the namespace",
    "memory.amend": "rewrites a memory in place under its row's label",
    "memory.append_batch": "appends memories in the namespace",
    "memory.change_request_decide": (
        "an accept revises the memory with the asked text as the person, as "
        "memory.update_by_id revises it in the namespace"
    ),
    "memory.import_curated": "stores a curated file's memories in the namespace",
    "memory.import_evidence": "stores raw evidence and digests in the namespace",
    "memory.move": "moves a memory to a new key in the namespace",
    "memory.proposal_decide": (
        "writes each decided proposal again with every column of its row; a reject stores "
        "the reason it sends, under its row's label"
    ),
    "memory.record.write": "stores a record in the namespace",
    "memory.set_aside": "rewrites a row with the set-aside note it sends, under its row's label",
    "memory.set_from_messages": "stores extracted memories in the namespace",
    "memory.update": "revises a memory in the namespace",
    "memory.update_by_id": "revises a memory in the namespace",
    "namespace.restore": (
        "restores a snapshot's memories with the labels they were stored with, a labelled "
        "row in the namespace's derived shadow; it adds no label of the restorer's reads"
    ),
    "observe.record": (
        "stores a tool call's input and output as an episodic memory in the namespace"
    ),
    "procedure.add": "stores a procedure as a memory in the namespace",
    "procedure.evolve": "stores a procedure's next revision, folded from its runs",
    "procedure.revise": "stores a procedure's revised graph as a memory in the namespace",
    "profile.append": "stores a profile section as a memory in the namespace",
    "profile.replace": "stores a profile section as a memory in the namespace",
    "profile.set": "stores a profile section as a memory in the namespace",
    "question.answer": "stores the answer's decision record in the namespace",
    "requirement.record": "stores a requirement's record and memory in the namespace",
    "session.brief_save": "stores a session brief in the namespace",
    "skill.decide": "rewrites a skill with the decision note it sends, under its row's label",
    "skill.fork": (
        "copies a skill of another namespace into the namespace with no label; a source with a default label is refused"
    ),
    "skill.save": "stores a skill in the namespace",
}

# Ops that take no content but store rows built from rows they read in a content table:
# `carries:` when each stored row keeps the labels of the rows it came from, `unlabelled:`
# when it is stored with no label yet.
DERIVES: dict[str, str] = {
    "memory.consolidate": "carries:a merged summary keeps the union of the merged rows' labels",
    "memory.consolidate_apply": (
        "carries:a summary is written as memory.consolidate writes it, with the union of the "
        "merged rows' labels"
    ),
    "memory.promote": (
        "carries:a row that carries a label or a removal is refused (LABELLED_COPY_REFUSED), "
        "so the shared copy names nothing its row did not"
    ),
    "memory.copy_to": (
        "carries:a copy is labelled as its writer's write citing the row "
        "(labels.label_for_copy): its label, the removals it carries and its namespace's "
        "default label, with the namespace itself unless a person's reach stands in for it"
    ),
    "memory.copy_rule.run": (
        "carries:each copy is labelled as its owner's write citing the row "
        "(labels.label_for_copy): its label, the removals it carries and its namespace's "
        "default label, with the namespace itself unless the owner's reach stands in for it"
    ),
    "memory.cross_promote": (
        "carries:a copy is labelled as its writer's write citing the row "
        "(labels.label_for_copy): its label, the removals it carries and its namespace's "
        "default label, with the namespace itself unless a person's reach stands in for it"
    ),
    "procedure.fork": (
        "unlabelled:adopts a procedure from another namespace with no label; a source with a default label is refused"
    ),
}


def _unlisted(found: Iterable[tuple[str, str]], listed: Mapping[tuple[str, str], str]) -> list[str]:
    return [
        f"{rel}: {where or '<module>'} inserts into a content table"
        for rel, where in sorted(set(found) - set(listed))
    ]


def _server_sites() -> set[tuple[str, str]]:
    found, unresolved = server_sites(CONTENT_TABLES)
    assert unresolved == set(), "list each client insert of an unnamed table in UNRESOLVED"
    return found


def _marked(name: str) -> bool:
    op = OPERATIONS_BY_NAME[name]
    return op.stores_content or op.ingest


def _takes_content(op: Operation) -> bool:
    """Whether an op's input may carry content: a field a tag or name rule calls content,
    a string-like field no rule classifies, or session text a hook sends."""
    model = op.input_model
    return op.session_content or bool(content_fields(model) or unclassified(model))


def _unaccounted(ops: Iterable[Operation], listed: Collection[str]) -> list[str]:
    """The ops that write, may take content, and are neither marked nor listed."""
    return [
        op.name
        for op in ops
        if not op.read_only
        and _takes_content(op)
        and not (op.stores_content or op.ingest)
        and op.name not in listed
    ]


def _census_gaps(workers: Collection[str], census: Mapping[str, tuple[str, str]]) -> list[str]:
    missing = [
        f"worker {w} has no row in DERIVATION_CENSUS" for w in sorted(set(workers) - set(census))
    ]
    gone = [
        f"DERIVATION_CENSUS names {w}, which is no worker"
        for w in sorted(set(census) - set(workers))
    ]
    return missing + gone


def test_every_insert_into_a_content_table_is_listed() -> None:
    found = _server_sites()
    assert _unlisted(found, SITES) == []
    assert sorted(set(SITES) - found) == [], "a listed site no longer inserts"
    for where, why in SITES.items():
        kind, _, rest = why.partition(":")
        assert kind in {"op", "worker", "carry", "store"} and rest.strip(), where


def test_an_unlisted_insert_fails_with_its_file_and_function() -> None:
    source = (
        "TABLE = 'loom.memory'\n"
        "async def handle_new_write(ch, row):\n"
        "    await ch.insert(TABLE, [row])\n"
        "SQL = f'INSERT INTO {TABLE} (org) VALUES (1)'\n"
    )
    found, _ = sites(source, "server/memory/app/new_write.py", CONTENT_TABLES)
    assert _unlisted(found, SITES) == [
        "server/memory/app/new_write.py: SQL inserts into a content table",
        "server/memory/app/new_write.py: handle_new_write inserts into a content table",
    ]


def test_an_insert_whose_table_is_not_named_is_listed_with_its_tables() -> None:
    """A client insert of a table passed in a variable counts for the tables `UNRESOLVED`
    lists for it; one not listed fails, and a listed one that is gone fails too."""
    _, every = server_sites(CONTENT_TABLES, unresolved={})
    assert sorted(every - set(UNRESOLVED)) == []
    assert sorted(set(UNRESOLVED) - every) == [], "an UNRESOLVED site no longer inserts"
    assert all(why for _, why in UNRESOLVED.values())
    source = "async def write_rows(ch, table, rows):\n    await ch.insert(table, rows)\n"
    _, unknown = sites(source, "server/memory/app/new_write.py", CONTENT_TABLES)
    assert unknown == {("server/memory/app/new_write.py", "write_rows")}


def test_each_listed_op_site_names_a_marked_or_unlabelled_op() -> None:
    for where, why in SITES.items():
        kind, _, name = why.partition(":")
        if kind == "op":
            assert name in OPERATIONS_BY_NAME, where
            assert _marked(name) or name in UNLABELLED, f"{where}: {name}"
        elif kind == "worker":
            assert DERIVATION_CENSUS[name][0] != "no_content", where


def test_every_op_that_takes_content_is_marked_or_listed() -> None:
    listed = {**NOT_STORING, **UNLABELLED, **DERIVES}
    missing = _unaccounted(ALL_OPERATIONS, listed)
    assert missing == [], "mark stores_content or ingest, or list the op with its reason"
    assert all(why for why in listed.values())
    assert len(listed) == len(NOT_STORING) + len(UNLABELLED) + len(DERIVES), "listed twice"
    assert not [n for n in listed if n not in OPERATIONS_BY_NAME or _marked(n)]


def test_an_unlisted_op_with_text_under_an_unregistered_name_fails() -> None:
    """An input model need not classify its fields: an op whose text field has a name no
    rule knows still counts as taking content, and one that is neither marked nor listed
    fails with its name."""

    class _NoteInput(BaseModel):
        org: str
        scenario: str

    class _Out(BaseModel):
        ok: bool

    async def handle(_: Any) -> Any:
        return _Out(ok=True)

    op = Operation(
        name="note.record",
        input_model=_NoteInput,
        output_model=_Out,
        handler=handle,
        idempotent=False,
        required_role=Role.WRITER,
    )
    assert content_fields(_NoteInput) == []
    assert _unaccounted([op], {**NOT_STORING, **UNLABELLED}) == ["note.record"]


def test_each_op_that_stores_rows_it_read_says_what_labels_them() -> None:
    """An op that takes no content and stores rows built from rows it read is invisible to
    the content check above: `DERIVES` lists it with whether the stored rows carry the
    labels of the rows they came from or are stored unlabelled."""
    for name, why in DERIVES.items():
        op = OPERATIONS_BY_NAME[name]
        assert not op.read_only and not content_fields(op.input_model), name
        kind, _, rest = why.partition(":")
        assert kind in {"carries", "unlabelled"} and rest.strip(), name


def test_an_op_sets_at_most_one_mark() -> None:
    assert [op.name for op in ALL_OPERATIONS if op.stores_content and op.ingest] == []


def test_each_marked_op_takes_the_label_fields_and_answers_label_checked() -> None:
    for op in ALL_OPERATIONS:
        if not (op.stores_content or op.ingest):
            continue
        fields = set(op.input_model.model_fields)
        entries = op.input_model.model_fields.get("entries")
        for item in _models(entries.annotation) if entries is not None else ():
            fields |= set(item.model_fields)
        assert "labels" in fields, op.name
        if op.stores_content:
            assert "label_checked" in _answer_fields(op.output_model), op.name


def _answer_fields(model: type[BaseModel]) -> set[str]:
    """The fields of an answer and of each row its lists hold."""
    out = set(model.model_fields)
    for f in model.model_fields.values():
        out |= {name for row in _models(f.annotation) for name in row.model_fields}
    return out


def _models(annotation: Any) -> list[type[BaseModel]]:
    """The models an annotation names, through lists and optionals."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [m for arg in get_args(annotation) for m in _models(arg)]


def test_every_worker_has_one_census_row() -> None:
    assert _census_gaps({w.name for w in registry._WORKERS}, DERIVATION_CENSUS) == []
    assert all(rule and why for rule, why in DERIVATION_CENSUS.values())


def test_a_worker_missing_from_the_census_fails() -> None:
    workers = {*(w.name for w in registry._WORKERS), "synthetic_writer"}
    assert _census_gaps(workers, DERIVATION_CENSUS) == [
        "worker synthetic_writer has no row in DERIVATION_CENSUS"
    ]


def test_the_integration_cases_cover_each_marked_op() -> None:
    assert set(STORE_CASES) == {op.name for op in ALL_OPERATIONS if op.stores_content}
    assert set(INGEST_CASES) == {op.name for op in ALL_OPERATIONS if op.ingest}


def test_an_ingest_op_of_a_source_reads_its_derived_flag() -> None:
    """An ingest op that names a source declares each item through
    `labels.source_entry_declaration`, which refuses an undeclared item of a derived
    source."""
    for op in ALL_OPERATIONS:
        if not op.ingest or "name" not in op.input_model.model_fields:
            continue
        module = importlib.import_module(op.handler.__module__)
        calls = {
            node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            for node in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(node, ast.Call)
        }
        assert "source_entry_declaration" in calls, op.name
