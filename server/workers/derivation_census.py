"""How each background worker treats the label of what it writes (docs/architecture/labels.md,
"Derivation census").

A labelled row is stored in its target's derived shadow and served only to readers of
every namespace it came from. A worker that writes rows from rows it read must not carry
a labelled row's content into an unlabelled one. Each row of the worker registry
(`server.workers.registry`) takes one rule here, with the reason it holds:

- `no_content`: it writes no row of a labelled or dependent table (`label_scope`);
- `carries`: it rewrites, copies, republishes or retires rows, each keeping the label
  columns of the row it replaces;
- `skips_shadow`: it writes new rows from what it reads, reads a namespace's own rows
  and never its derived shadow, and leaves out a row that carries removals
  (`reach_removed`, a label that only drops namespaces; `labels.derive_from`), so nothing
  it writes holds content a label names or a removal drops;
- `union`: it writes new rows from rows it read, each labelled with the union of their
  labels; a worker that reads no labelled row carries the union of their removals;
- `ingest`: it stores content an upstream carries in, read by no run, so its label is the
  implicit `labels: []` the ingest ops declare when no run recorded a read;
- `unlabelled`: it stores content a caller sent or another namespace holds with no label
  computed yet, as the op it replays or serves does.

`tests/unit/test_label_derivation_census.py` holds the table to the registry: a worker
added without a row, or a row left for a worker that is gone, fails it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal

DerivationRule = Literal["no_content", "carries", "skips_shadow", "union", "ingest", "unlabelled"]

_SWEEP: Final = "deletes or expires rows, and writes none"
_ERASURE: Final = "deletes or scrubs rows in place within an erasure, keeping their columns"
_GRAPH: Final = "writes graph, link or suggestion side tables, none of them labelled"
_CODE: Final = "writes code index tables, which hold no labelled row"
_TASKS: Final = "writes task, run or delivery state, none of it a labelled row"
_INDEX: Final = "builds, checks or drops an index copy of rows, which is never labelled"
_DIRECTORY: Final = "writes org, directory or usage state, none of it a labelled row"
_STAMPS: Final = "rewrites retention stamps of stored rows, keeping their label columns"
_PUBLISH: Final = (
    "publishes rows a request committed to the Postgres authority, with the label columns "
    "the request stored"
)
_MARKS: Final = "marks rows whose code or decisions changed, in side tables"

DERIVATION_CENSUS: Final[Mapping[str, tuple[DerivationRule, str]]] = MappingProxyType(
    {
        "embedding_worker": (
            "carries",
            "writes the vector rows of stored memories, each with its memory row's label set "
            "and removals",
        ),
        "audit_verifier": ("no_content", "verifies the audit log's signatures"),
        "adoption_telemetry": ("no_content", "counts usage"),
        "recalibration": ("no_content", "stores the embedder calibration"),
        "code_calibration": ("no_content", _CODE),
        "erasure_recovery": ("carries", _ERASURE),
        "org_delete": ("no_content", _SWEEP),
        "erasure_reclaim": ("no_content", _SWEEP),
        "retention_reconcile": ("no_content", "rewrites table retention clauses"),
        "retention_recalc": ("no_content", "recalculates the expiry stored parts record"),
        "retention_backfill": ("carries", _STAMPS),
        "retention_restamp": ("carries", _STAMPS),
        "document_blob_gc": ("no_content", _SWEEP),
        "context_offload_gc": ("no_content", _SWEEP),
        "knowledge_ingest": (
            "unlabelled",
            "stores an upload's extracted text as the document knowledge.ingest names, which "
            "computes no label yet",
        ),
        "knowledge_transcribe": (
            "unlabelled",
            "stores a recording's transcript as the document knowledge.ingest names, which "
            "computes no label yet; a source worker's recording carries the label its put "
            "computed",
        ),
        "namespace_gc": ("no_content", _SWEEP),
        "projection_repair": (
            "carries",
            "replays a memory write's raw chunks and side rows with the memory row's label "
            "set and removals",
        ),
        "pg_delivery": ("carries", _PUBLISH),
        "knowledge_pg_delivery": ("carries", _PUBLISH),
        "pg_retention_sweep": ("no_content", _SWEEP),
        "knowledge_pg_retention_sweep": ("no_content", _SWEEP),
        "auth_pg_retention_sweep": ("no_content", _SWEEP),
        "identity_pg_retention_sweep": ("no_content", _SWEEP),
        "code_pg_retention_sweep": ("no_content", _SWEEP),
        "tasks_pg_retention_sweep": ("no_content", _SWEEP),
        "pg_journal_partitions": ("no_content", "adds and drops journal partitions"),
        "usage_fold": ("no_content", "folds usage totals onto counter side tables"),
        "usage_reconcile": ("no_content", "raises usage counter rows"),
        "curator": (
            "no_content",
            "stores finding counts and opinions on pending proposals, beside the rows",
        ),
        "namespace_reminder": ("no_content", "writes reminder tasks"),
        "copy_rule_runs": (
            "union",
            "copies a rule's source rows, read in the source namespace, each labelled as its "
            "owner's write citing the row (labels.label_for_copy): its label, the removals it "
            "carries and its namespace's default label, with the namespace itself unless the "
            "owner's reach stands in for it",
        ),
        "label_upkeep": (
            "no_content",
            "recounts the label removal summary, an estimate beside the rows",
        ),
        "keeper_sweep": ("no_content", _SWEEP),
        "org_directory_sync": ("no_content", _DIRECTORY),
        "org_backfill": ("no_content", _DIRECTORY),
        "identity_index_reconcile": ("no_content", _DIRECTORY),
        "org_usage_recount": ("no_content", _DIRECTORY),
        "usage_cost_rollup": ("no_content", _DIRECTORY),
        "instance_transfers": (
            "carries",
            "imports an export's rows with the label columns they were exported with",
        ),
        "conflict_resolver": (
            "carries",
            "retires or revises the rows a verdict names, each keeping its label columns",
        ),
        "link_suggestions": ("no_content", _GRAPH),
        "graph_relink": ("no_content", _GRAPH),
        "entity_redecide": ("no_content", _GRAPH),
        "orphan_vector_reconcile": (
            "carries",
            "tombstones vector rows of deleted memories, keeping their label columns",
        ),
        "sensitivity_sweep": (
            "carries",
            "rewrites a memory's sensitivity in a new version that keeps its label columns",
        ),
        "conversation_embed_repair": (
            "unlabelled",
            "embeds the stored turns conversation.append left without a vector and stores each "
            "vector row as that op stores it, with no label yet",
        ),
        "conversation_titler": (
            "union",
            "titles a thread from its plain turns, of a namespace that records conversations, "
            "which no derived shadow does (no op names one); the title carries the removals "
            "of the turns it read",
        ),
        "query_history": (
            "skips_shadow",
            "drafts definitions from grouped queries, which no derived shadow holds",
        ),
        "knowledge_gaps": ("no_content", "groups unanswered queries into gap rows"),
        "profile_consolidation": (
            "skips_shadow",
            "folds a user's plain memories into a profile section, of a namespace that turns "
            "consolidation on, which no derived shadow does (no op names one)",
        ),
        "structured_profile": (
            "skips_shadow",
            "fills a user's structured profile from plain memories of a namespace that "
            "registered a profile schema, which no derived shadow does (no op names one)",
        ),
        "reflection_distill": (
            "skips_shadow",
            "distils reflections from session digests whose every source is a plain row of "
            "the namespace",
        ),
        "entity_extractor": (
            "carries",
            "stores extracted entities on a memory's new version, keeping its label columns; "
            "a labelled row is never sent to the model",
        ),
        "memory_code_links": ("no_content", _GRAPH),
        "code_doc_anchors": ("no_content", _MARKS),
        "code_doc_anchors_reconcile": ("no_content", _MARKS),
        "ontology_code_refs": ("no_content", _MARKS),
        "ontology_code_refs_reconcile": ("no_content", _MARKS),
        "doc_decision_links": ("no_content", _MARKS),
        "memory_expiry_sweep": (
            "carries",
            "applies an expired row's post-action in a version that keeps its label columns",
        ),
        "delete_version_check": (
            "carries",
            "finishes a delete's checks on rows that keep their label columns",
        ),
        "observe_extract": (
            "unlabelled",
            "extracts memories from a session's observations, which observe.record stores "
            "with no label yet, into the namespace with no label",
        ),
        "extraction_queue": (
            "unlabelled",
            "replays a queued memory.set_from_messages request: the messages its caller sent, "
            "stored as that op stores them, with no label yet",
        ),
        "code_ingest": ("no_content", _CODE),
        "code_scip_apply": ("no_content", _CODE),
        "code_scip_delta": ("no_content", _CODE),
        "code_scip_ts_delta": ("no_content", _CODE),
        "code_scip_py_delta": ("no_content", _CODE),
        "code_scip_go_delta": ("no_content", _CODE),
        "code_scip_jvm_delta": ("no_content", _CODE),
        "code_scip_full": ("no_content", _CODE),
        "code_crossref": ("no_content", _CODE),
        "code_pr_history": ("no_content", _CODE),
        "code_pr_decisions": ("no_content", _CODE),
        "knowledge_source_sync": (
            "ingest",
            "stores a registered source's changed files as its documents",
        ),
        "discussion_turn_backfill": (
            "no_content",
            "writes the turn maps of stored transcripts, beside their documents",
        ),
        "knowledge_store_check": ("no_content", "checks a recording source's stored transcripts"),
        "knowledge_source_requests": ("no_content", "starts the sync turns requests wait on"),
        "knowledge_source_retire": (
            "carries",
            "retires a removed source's copies in versions that keep their label columns",
        ),
        "worker_account_link_sweep": ("no_content", _SWEEP),
        "knowledge_retired_purge": ("no_content", _SWEEP),
        "knowledge_document_purge": ("no_content", _SWEEP),
        "knowledge_source_governance": (
            "carries",
            "retires documents past retention and retags copies in versions that keep their "
            "label columns",
        ),
        "decision_cascade": (
            "carries",
            "retires, restores or repairs mined decisions in versions that keep their label "
            "columns",
        ),
        "knowledge_vector_index": ("no_content", _INDEX),
        "chunk_vector_clear": (
            "carries",
            "empties the vectors chunk rows still hold, in place, keeping every other column, "
            "label columns included",
        ),
        "knowledge_chunk_terms": ("no_content", _INDEX),
        "memory_vector_index": ("no_content", _INDEX),
        "code_vector_index": ("no_content", _INDEX),
        "conversations_vector_index": ("no_content", _INDEX),
        "entities_vector_index": ("no_content", _INDEX),
        "tracker_vector_index": ("no_content", _INDEX),
        "other_vector_index": ("no_content", _INDEX),
        "knowledge_source_push": ("no_content", "renews upstream change channels"),
        "code_embed_recovery": ("no_content", _CODE),
        "entity_communities": (
            "no_content",
            "writes communities of the entity graph with no label or removal, for the "
            "registered namespaces (the consolidation opt-ins and those whose graph was read "
            "lately), which no derived shadow is (no op names one): no row with a label or "
            "removals feeds the graph at this build, and a reader for whom a removal of the "
            "namespace lapsed is served no community (`graph_support.withheld`)",
        ),
        "code_graph_stats": ("no_content", _CODE),
        "tracker_test_daily": ("no_content", "writes tracker rollups"),
        "code_summary": ("no_content", _CODE),
        "task_lease_sweep": ("no_content", _TASKS),
        "task_event_send": ("no_content", _TASKS),
        "oauth_signin_state_sweep": ("no_content", _SWEEP),
        "mcp_session_run_sweep": ("no_content", _TASKS),
        "task_webhook_deliver": ("no_content", _TASKS),
        "memory_webhook_deliver": ("no_content", _TASKS),
        "tracker_links": ("no_content", "writes tracker links"),
        "tracker_embed": ("no_content", "writes tracker vectors"),
        "code_backport_gaps": ("no_content", _CODE),
        "code_coverage_notify": ("no_content", _CODE),
        "code_coverage_import": ("no_content", _CODE),
        "live_registration_check": ("no_content", "checks live registrations"),
        "governance_journal_drainer": (
            "no_content",
            "appends the governance outbox to its journal, no labelled table",
        ),
        "credential_upkeep": ("no_content", "counts stored credentials by age; writes no row"),
        "security_canary": (
            "no_content",
            "sends the requests the deployment must refuse and stores each check's status",
        ),
        "patch_fold": ("no_content", "folds tables' patch parts into their parts; adds no row"),
        "content_key_retire": ("no_content", "retires content key wraps, no labelled table"),
        "key_tables_rewrite": ("no_content", "rewrites the content key tables, no labelled table"),
        "entity_resolution": ("no_content", _GRAPH),
        "entity_catalog": (
            "no_content",
            "stores a live catalogue's rows as entity records of its declared identity columns, "
            "and their aliases, none of them a labelled row",
        ),
        "memory_clean_up": (
            "carries",
            "expires machine-captured memories in versions that keep their label columns",
        ),
        "code_paths_apply": ("no_content", _CODE),
        "knowledge_item_derive": (
            "carries",
            "writes a source's items again from their stored rows, each keeping its row's "
            "label columns",
        ),
        "link_target_check": ("no_content", _GRAPH),
        "knowledge_source_probes": ("no_content", "probes failed sources and stores their state"),
    }
)
