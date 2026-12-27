"""Every read of a labelled table takes its namespace condition from `label_scope`.

A function of `server/` whose statement reads a table of `LABELLED_TABLES`,
`DEPENDENT_TABLES` or `LABELLED_HISTORY` (or `loom.memory_current`, the Postgres heads of
`loom.memory`) calls a `label_scope` condition (or a labelled org scope, or a condition
builder that does), or is listed in `LABEL_SCOPE_EXEMPT` with its reason. A function that
calls a statement builder (listed under `_BUILDER`) reads the builder's tables, so it takes
the condition or is listed too. A converted function keeps no namespace term of its own
beside the condition: AND-ing the two would leave out the rows the condition admits under
another name. An exempt entry that no longer names an unguarded read fails, so the list
only shrinks.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit import label_reads
from tests.unit.label_reads import Module

ROOT = Path(__file__).resolve().parents[2]

# Modules exempt as a category, each with its reason.
CATEGORY_EXEMPT: dict[str, str] = {
    "server/*/workers/": "a worker serves no caller: the loader gives it the plain filter",
    "server/workers/": "a worker serves no caller: the loader gives it the plain filter",
    "server/erasure/": "an erasure deletes every row in its scope",
    "server/cli/": "the CLI is an operator's tool",
}

_WRITE = (
    "a write path's read of the rows it replaces, copies, counts or retires: it reads every "
    "row, so each write carries the row's label columns"
)
_KEYED = (
    "a keyed head read: it reads every row, as the writes, removals, syncs and erasures "
    "that share it need, and the function that serves a row applies the label test "
    "(`admits`, `documents.label_hidden`) to the rows it returns"
)
_LOCATED = (
    "reads by (memory_id, version), or by identity and key, the rows another statement "
    "located under the whole condition, so it needs the namespace names alone"
)
_BUILDER = (
    "builds or runs a statement, or a term of one, under the namespace condition its caller "
    "took from label_scope, handed to it directly or in the reads object that holds it"
)
_STATISTICS = "a corpus statistic or a namespace-wide fact a reply reports: no row is served"
_SHARED_COUNT = (
    "a count kept once per namespace and served to each of its readers: it counts only "
    "rows that carry no removal entry, which every reader of the namespace reads"
)
_SHARED_REPORT = (
    "the clean-up report's groups, kept once per namespace and served to each of its "
    "readers: each statement lists only the heads `_heads` keeps, which carry no removal "
    "entry, and reads other rows only to date those heads or to leave keys out"
)
_UPKEEP = (
    "upkeep that serves no caller: index fills, reconciles, purges, garbage collection and "
    "the decision cascade read every row"
)
_SOURCE = (
    "a source's sync, retirement, governance or status: it reads the copies the source "
    "wrote, which it keeps or deletes whatever a reader may see"
)
_MIRROR = "a read of a source copy at an identity the source's own permission check admitted"
_HOLD = "a legal hold covers every row of its scope, whatever a reader may see"
_SCHEMA = "a schema check, a view definition or a census count"
_WITHHOLD = (
    "a withhold's decision of the addresses a read leaves out: a row it reads past the "
    "reader's condition only leaves more out"
)
_OPERATOR = "called only by the CLI, an operator's tool"
_PERSON_ERASURE = (
    "a person erasure's or an attribution opt-out's read of the documents it previews, "
    "rewrites or deletes, or of the decisions it judges: it covers every row of its scope, "
    "whatever a reader may see"
)
_REDACTION = (
    "a redaction's read of the version it scrubs and of the key's copies and derived rows: "
    "it must reach every copy of the key whatever a reader may see; nothing is scrubbed "
    "before the caller is authorized on the key's namespace"
)
_RESOLVER = (
    "the conflict resolver's reads of the pairs it judges and settles, and the assertion "
    "order a reviewed accept checks with it: each decides an action and serves no row, and "
    "each settle it writes carries the row's label columns"
)
_GUARD = (
    "a guard that withholds, such as a 'high' version that keeps an item back or audits a "
    "read: it reads every version of the rows a read names, one its caller may not see "
    "too, and serves none of them"
)
_BACKGROUND = (
    "called only by a background job, which serves no caller: the loader gives it the plain filter"
)
_USAGE_LEDGER = (
    "picks the row a usage ledger write credits for keys already served: it returns ids, "
    "never row content"
)
_SERVED_HEADS = (
    "reads the heads of rows a serving read already admitted, to check the revision that "
    "read served, add its trust and review fields, or date it for a search window: it "
    "brings in no row the read left out"
)
_PG_REPORT = (
    "a Postgres report head holds no label column, so there is nothing to test; the "
    "ClickHouse read of the same report takes the condition"
)
_ADMITTED = (
    "reads what belongs to rows a read under the condition admitted or names: a served key's "
    "vector models or a served record's field rows, or the keys and sessions a later read "
    "fetches again under the condition; it brings in no row that read left out"
)
_JUDGED_HEADS = (
    "reads the heads beside the upstream ladder by the names alone, with their label fields, "
    "and `upstream_reads.pg_head_versions` judges each, so a hidden head reads as cut"
)
_WRITER_TESTED = (
    "keeps to the heads `_served` admits, which tests each writer's memory head under the "
    "condition; its own read of the writer's live row only sets `proposed`"
)
_PAIR = (
    "pair read for supersession: a row outside the request's scope is never served, "
    "compared or counted"
)
_LABEL_HEADS = (
    "the label columns of a key's heads under the target and its shadow, each judged with "
    "`admits` and none served: a write's pair read for supersession, stewardship's test of "
    "a target `live_revisions` served no row for (`stewardship._unserved`), the note of "
    "an assign's or a review's target (`stewardship._label_rows`), and an instructions "
    "plan's test of the keys it located (`instructions_plan._Planner.forget_unreadable`)"
)
_FACET_TERM = (
    "a term that keeps the items holding a facet value, AND-ed into a statement that takes "
    "the reader's condition on the items' own rows: each facet row copies its owner head's "
    "label columns, so the term keeps no item the statement leaves out"
)
_OWNER_HEAD = (
    "an item's links, served only once the links read's visibility check admits the owner's "
    "document head under the reader's condition (`item_links_read.visible`): each link "
    "copies its owner head's label columns"
)
_DETAIL = "serves the detail sentence a check keeps beside its statement: it runs no statement"
_JUDGED_VERSIONS = (
    "reads versions or keys by the names alone, and serves only what the statement or the "
    "rule after it judges by each version's or head's label columns: a past change read's "
    "heads, the upstream ladder (`upstream_reads.ladder_versions`)"
)
_SPELLINGS = (
    "the entity spellings a search's filter adds: a spelling only a row the request may not "
    "read holds matches no row the search serves"
)

LABEL_SCOPE_EXEMPT: dict[str, str] = {
    **dict.fromkeys(
        (
            "server.identity.store.skills:held_namespace_acts",
            "server.identity.store.skills:held_skill_acts",
            "server.knowledge.domain.vector_copy:keyed_copy_sql",
            "server.knowledge.store.archive_imports:import_copies",
            "server.knowledge.store.archive_imports:removed_since",
            "server.knowledge.store.archive_imports:undo_figures",
            "server.knowledge.store.chunks:_of_live_chunks",
            "server.knowledge.store.chunks:_record_supersessions",
            "server.knowledge.store.chunks:copy_revision",
            "server.knowledge.store.chunks:copy_revisions",
            "server.knowledge.store.chunks:count_active_by_uri",
            "server.knowledge.store.chunks:count_active_for_doc",
            "server.knowledge.store.chunks:count_matching_chunk_hashes",
            "server.knowledge.store.chunks:count_revision",
            "server.knowledge.store.chunks:count_version",
            "server.knowledge.store.chunks:delete_versions",
            "server.knowledge.store.chunks:embedding_models",
            "server.knowledge.store.chunks:first_written_s",
            "server.knowledge.store.chunks:live_inputs",
            "server.knowledge.store.chunks:revision_chunks",
            "server.knowledge.store.conversation_batches:_batch_where",
            "server.knowledge.store.conversation_batches:_left_titled_or_pending_sql",
            "server.knowledge.store.conversation_batches:_live",
            "server.knowledge.store.conversation_batches:_page_sql",
            "server.knowledge.store.conversation_batches:_size_sql",
            "server.knowledge.store.conversation_batches:left_titled_threads",
            "server.knowledge.store.conversations:_embedding_versions",
            "server.knowledge.store.conversations:_peer_turns",
            "server.knowledge.store.conversations:_reconcile_sql",
            "server.knowledge.store.conversations:_unheld_embeddings",
            "server.knowledge.store.conversations:embedding_state",
            "server.knowledge.store.conversations:message_exists",
            "server.knowledge.store.conversations:message_state",
            "server.knowledge.store.conversations:removed_msg_ids",
            "server.knowledge.store.conversations:tombstone_embedding_if_message_gone",
            "server.knowledge.store.conversations:unsave_message",
            "server.knowledge.store.conversations:untitle_emptied_threads",
            "server.knowledge.store.document_purge:_closing_records",
            "server.knowledge.store.document_purge:_plan",
            "server.knowledge.store.document_purge:_purge_slice",
            "server.knowledge.store.document_purge:_written_since",
            "server.knowledge.store.documents:copies_under",
            "server.knowledge.store.documents:fields_under",
            "server.knowledge.store.documents:holds_protected",
            "server.knowledge.store.documents:protected_in",
            "server.knowledge.store.documents:revision_by_ingestion",
            "server.knowledge.store.documents:written_outside",
            "server.knowledge.store.pg_conversation_states:tombstoned",
            "server.knowledge.store.reports:completed_taking",
            "server.knowledge.store.reports:latest_in",
            "server.knowledge.store.reports:taken_by_document",
            "server.knowledge.store.reports:taken_by_erasure",
            "server.knowledge.store.restore:delete_row",
            "server.knowledge.store.restore:erased_chunks",
            "server.knowledge.store.restore:live_versions",
            "server.knowledge.store.restore:retired_by_delete",
            "server.knowledge.store.session_lexical:session_writers",
            "server.knowledge.store.thread_turns:live_threads",
            "server.knowledge.store.vector_copy:_chunk_vectors_sql",
            "server.knowledge.store.vector_copy:_copy_vectors_sql",
            "server.knowledge.store.vector_copy:_revision_copy",
            "server.knowledge.store.vector_index:_copy_revision",
            "server.knowledge.store.vector_index:copy_revisions_rows",
            "server.memory.app.edge_links:_restore_kept_links",
            "server.memory.app.edge_links:_rows_still_high",
            "server.memory.app.extract.evidence:_written_links",
            "server.memory.app.graph_holders:_unlinked_holders",
            "server.memory.app.graph_holders:carried_by",
            "server.memory.app.graph_holders:edge_holders",
            "server.memory.app.graph_holders:live_holders",
            "server.memory.app.key_supersession:keys_held_elsewhere",
            "server.memory.app.key_supersession:live_rows",
            "server.memory.app.observe:handle_observe_crystallize",
            "server.memory.app.ops:_recalled_rows",
            "server.memory.app.period_digest:_skipped_period_keys",
            "server.memory.app.period_digest:_source_memories",
            "server.memory.app.pipeline:_existing_keys_named",
            "server.memory.app.profile_search:reembed_after_write",
            "server.memory.app.records:_carry_folded_fields",
            "server.memory.app.restore:_key_head",
            "server.memory.app.restore:_restore_embedding_mirror",
            "server.memory.app.restore:_undelete_left_unmirrored",
            "server.memory.app.run_retention:load_run_rows",
            "server.memory.app.set_chunks:_key_chunks",
            "server.memory.app.triple_follow:_rows_along_chains",
            "server.memory.store.conflicts:pair_still_held",
            "server.memory.store.copy_rules:copies",
            "server.memory.store.decision_purge:delete_embeddings",
            "server.memory.store.decision_purge:delete_heads",
            "server.memory.store.decision_purge:identities_at",
            "server.memory.store.decision_purge:incarnations",
            "server.memory.store.decision_purge:links_without_rows",
            "server.memory.store.decision_purge:mutations_due",
            "server.memory.store.decision_purge:names_held",
            "server.memory.store.decision_purge:record_ids",
            "server.memory.store.decision_purge:shared_keys",
            "server.memory.store.decision_sources:content_authors",
            "server.memory.store.decision_sources:last_versions",
            "server.memory.store.decision_sources:unbacked_keys",
            "server.memory.store.dedup:find_orphan_duplicates",
            "server.memory.store.embeddings:_head_columns",
            "server.memory.store.embeddings:_live_rows_for_keys",
            "server.memory.store.embeddings:_live_vector_rows",
            "server.memory.store.embeddings:embedding_mirror_for_keys",
            "server.memory.store.embeddings:live_embedding_rows_for_key",
            "server.memory.store.embeddings:live_shared_embedding_rows_for_key",
            "server.memory.store.entity_identity:pair_residue_heads",
            "server.memory.store.history:_status_before",
            "server.memory.store.history:fetch_version_rows",
            "server.memory.store.history:revision_by_client_op",
            "server.memory.store.history:rollback_change_rows",
            "server.memory.store.learnings:rule_promoted",
            "server.memory.store.lifecycle:_clear_clickhouse_scope",
            "server.memory.store.lifecycle:_head_versions",
            "server.memory.store.lifecycle:_tombstone_ch_heads",
            "server.memory.store.lifecycle:_unlocked_parts",
            "server.memory.store.lifecycle:consolidated_dependents_of",
            "server.memory.store.lifecycle:live_source_keys",
            "server.memory.store.lifecycle:reject_by_identity",
            "server.memory.store.pg_delete_checks:carry",
            "server.memory.store.pg_memory:_judge",
            "server.memory.store.pg_memory:_refuse_moved_sources",
            "server.memory.store.pg_memory:consolidated_heads",
            "server.memory.store.pg_memory:delete_pg_memory_keys",
            "server.memory.store.pg_memory:head_sensitivities",
            "server.memory.store.pg_memory:head_versions",
            "server.memory.store.pg_memory:heads_at_values",
            "server.memory.store.pg_memory:heads_on_connection",
            "server.memory.store.pg_memory:high_entities_by_ids",
            "server.memory.store.pg_memory:identities_at_keys",
            "server.memory.store.pg_memory:key_heads_across_sessions",
            "server.memory.store.pg_memory:live_heads_in",
            "server.memory.store.pg_memory:live_heads_of",
            "server.memory.store.pg_memory:live_sibling_heads",
            "server.memory.store.pg_memory:pair_still_held",
            "server.memory.store.pg_memory:parked_heads",
            "server.memory.store.pg_memory:redact",
            "server.memory.store.pg_memory:settled_head_versions",
            "server.memory.store.pg_records:_delete_orphan_heads_sql",
            "server.memory.store.pg_records:live_writer_head",
            "server.memory.store.pg_shared:copy",
            "server.memory.store.pg_shared:live_vectors",
            "server.memory.store.pg_shared:newest_vectors",
            "server.memory.store.pg_shared:summary_entries",
            "server.memory.store.pg_working_memory:_drop_other",
            "server.memory.store.pg_working_memory:write",
            "server.memory.store.proposals:capture_queue",
            "server.memory.store.proposals:rejected_by",
            "server.memory.store.reads:_session_writers",
            "server.memory.store.reads:clickhouse_head_versions",
            "server.memory.store.reads:copy_hashes",
            "server.memory.store.reads:derived_sources",
            "server.memory.store.reads:experiment_keys_of_user",
            "server.memory.store.reads:fact_ids_by_keys",
            "server.memory.store.reads:key_heads_across_sessions",
            "server.memory.store.reads:pending_heads_by_keys",
            "server.memory.store.reads:served_key_rows",
            "server.memory.store.reads:versions_above",
            "server.memory.store.reads:whole_rows",
            "server.memory.store.record_rewrites:delete_below",
            "server.memory.store.record_rewrites:restamp",
            "server.memory.store.record_rewrites:stored",
            "server.memory.store.records:_active_record_row",
            "server.memory.store.records:_close_kind_records",
            "server.memory.store.records:_live_writer_record",
            "server.memory.store.records:live_writer_record",
            "server.memory.store.records:supersede_active_record",
            "server.memory.store.records:tombstone_kind_records",
            "server.memory.store.redaction:_key_history",
            "server.memory.store.redaction:profile_keys_built_from",
            "server.memory.store.refusals:_delete_old_vector",
            "server.memory.store.session_briefs:held_current",
            "server.memory.store.shared:newest_shared_vector_version",
            "server.memory.store.shared:reindex_copies",
            "server.memory.store.sweeps:_escaped_documents",
            "server.memory.store.sweeps:_memories_to_reindex",
            "server.memory.store.sweeps:_with_versions",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.documents:_head_rows",
            "server.knowledge.store.documents:_read",
            "server.knowledge.store.documents:_revision_rows",
            "server.knowledge.store.documents:live_versions",
            "server.knowledge.store.reports:latest",
            "server.memory.app.working_memory:_block_rows",
            "server.memory.store.pg_memory:heads_by_ids",
            "server.memory.store.pg_memory:heads_by_keys",
            "server.memory.store.pg_memory:live_key_heads",
            "server.memory.store.pg_working_memory:heads",
            "server.memory.store.reads:_clickhouse_heads_by_ids",
            "server.memory.store.reads:memory_rows_by_identity_keys",
        ),
        _KEYED,
    ),
    **dict.fromkeys(
        (
            "server.identity.app.namespace_audit:coordination_as_memory",
            "server.identity.app.namespace_audit:version_churn",
            "server.knowledge.app.lexical_leg:_held_ranked",
            "server.knowledge.app.lexical_leg:_held_rows",
            "server.knowledge.app.lexical_leg:_holding_copies",
            "server.knowledge.app.lexical_leg:_page",
            "server.knowledge.app.lexical_leg:_prune",
            "server.knowledge.app.lexical_leg:_ranked_postings",
            "server.knowledge.app.lexical_leg:_read_rows",
            "server.knowledge.app.lexical_leg:_rows",
            "server.knowledge.app.lexical_leg:group",
            "server.knowledge.app.lexical_leg:next",
            "server.knowledge.app.lexical_leg:read",
            "server.knowledge.app.lexical_leg:read_both",
            "server.knowledge.app.lexical_leg:tie_group",
            "server.knowledge.app.search:_broad",
            "server.knowledge.app.search:_held",
            "server.knowledge.app.search:_nearest_in_copy",
            "server.knowledge.app.vector_index_read:_hit_rows",
            "server.knowledge.app.vector_index_read:_kept_share",
            "server.knowledge.domain.live_chunks:has_live_chunks_sql",
            "server.knowledge.domain.live_chunks:live_chunk_keys_sql",
            "server.knowledge.store.chunk_terms:_candidates",
            "server.knowledge.store.chunk_terms:group_nearest",
            "server.knowledge.store.chunk_terms:ranked",
            "server.knowledge.store.chunk_terms:seed_scores",
            "server.knowledge.store.conversations:_recent_live_threads",
            "server.knowledge.store.conversations:_recent_unstamped_threads",
            "server.knowledge.store.document_drafts:_effective_open",
            "server.knowledge.store.document_drafts:open_keys_term",
            "server.knowledge.store.document_facets:admission_sql",
            "server.knowledge.store.document_facets:counts",
            "server.knowledge.store.document_facets:mirror_groups",
            "server.knowledge.store.document_facets:presence",
            "server.knowledge.store.document_parses:_current_of_live",
            "server.knowledge.store.document_parses:_links_of_live",
            "server.knowledge.store.facet_query:compile_facet_plan",
            "server.knowledge.store.lexical:keys_ranked",
            "server.knowledge.store.lexical:keys_tie_group",
            "server.knowledge.store.lexical:nearest",
            "server.knowledge.store.lexical:nearest_sql",
            "server.knowledge.store.lexical:ranked_sql",
            "server.knowledge.store.lexical:ranked",
            "server.knowledge.store.lexical:tie_group",
            "server.knowledge.store.near_duplicates:_checked_out",
            "server.knowledge.store.near_duplicates:_page_chunks",
            "server.knowledge.store.near_duplicates:_page_keys",
            "server.knowledge.store.near_duplicates:_section_chunks",
            "server.knowledge.store.near_duplicates:_section_keys",
            "server.knowledge.store.past_time:other_model_ingestions",
            "server.knowledge.store.session_lexical:_conversation_turns",
            "server.knowledge.store.source_candidates:answered_statement",
            "server.knowledge.store.source_candidates:chunks_at",
            "server.knowledge.store.source_candidates:recent_statement",
            "server.knowledge.store.source_candidates:rows_at",
            "server.knowledge.store.source_candidates:statement",
            "server.knowledge.store.vector_copy:_run_end_sql",
            "server.knowledge.store.vector_copy:ranked",
            "server.knowledge.store.vector_copy:ranked_in_runs",
            "server.knowledge.store.vector_copy:ranked_within",
            "server.knowledge.store.vector_index:filter_matches",
            "server.memory.app.deep_evidence:_links_sql",
            "server.memory.app.for_file:_namespace_sql",
            "server.memory.app.for_file:_naming_file",
            "server.memory.app.for_file:_own_sql",
            "server.memory.app.for_file:_select",
            "server.memory.app.for_file:_taken_up_sql",
            "server.memory.app.owner_report:_reads_sql",
            "server.memory.app.owner_report:_rows_sql",
            "server.memory.app.owner_report:_usage_sql",
            "server.memory.app.owner_report:build_queries",
            "server.memory.app.owner_report:owner_report",
            "server.memory.app.profile_search:profile_fetch_sql",
            "server.memory.app.profile_search:profile_locate_sql",
            "server.memory.app.profile_search:profile_vectors_sql",
            "server.memory.app.retrieval.chunks:_chunk_candidates_sql",
            "server.memory.app.retrieval.chunks:_chunk_graph_sql",
            "server.memory.app.retrieval.chunks:_graph_stage_one",
            "server.memory.app.retrieval.chunks:_chunk_stage2_one_trip_sql",
            "server.memory.app.retrieval.chunks:_named_chunks",
            "server.memory.app.retrieval.chunks:_neighbour_parent_keys",
            "server.memory.app.retrieval.chunks:_stage_one",
            "server.memory.app.retrieval.chunks:_unserved_parent_pred",
            "server.memory.app.retrieval.fact_sql:_fact_leg_sql",
            "server.memory.app.retrieval.fact_sql:_nearest_within_sql",
            "server.memory.app.retrieval.fact_sql:head_test_sql",
            "server.memory.app.retrieval.side_legs:_pool_page",
            "server.memory.app.retrieval.side_legs:at_cut",
            "server.memory.app.retrieval.side_legs:at_keys",
            "server.memory.app.search.named_memories:links_of",
            "server.memory.app.search.named_memories:memories_sql",
            "server.memory.app.search.payload:_source_links_sql",
            "server.memory.app.search.payload:_usage_rows_sql",
            "server.memory.app.search.sql:anchor_pool_sql",
            "server.memory.app.search.sql:digest_descent_sql",
            "server.memory.app.search.sql:key_match_component_sql",
            "server.memory.app.search.sql:key_match_precheck_sql",
            "server.memory.app.search.sql:key_match_sql",
            "server.memory.app.search.sql:replaced_facts_sql",
            "server.memory.store.conflict_candidates:_peer_candidates_sql",
            "server.memory.store.conflict_candidates:pinned_peers_sql",
            "server.memory.store.lexical_pool:level_nearest",
            "server.memory.store.lexical_pool:ranked",
            "server.memory.store.lexical_pool:rows_at",
            "server.memory.store.lookups:_fact_identifier_one_trip_sql",
            "server.memory.store.past_time:fenced_and",
            "server.memory.store.reads:_content_where",
            "server.memory.store.reads:_live_heads_sql",
            "server.memory.store.reads:_locate_then_preview",
            "server.memory.store.review_queue:queue_keys_sql",
            "server.memory.store.session_briefs:_branch_join",
            "server.memory.store.session_briefs:_listing_sql",
            "server.memory.store.sql:final_sql",
            "server.memory.store.sql:heads_sql",
            "server.tracker.domain.store_loom:_derived_projection",
            "server.tracker.domain.store_loom:_documents",
            "server.tracker.domain.store_loom:_edges_projection",
            "server.tracker.domain.store_loom:_family_documents",
            "server.tracker.domain.store_loom:_item_projection",
            "server.tracker.domain.store_loom:_projection",
            "server.tracker.domain.store_loom:edge_counts_sql",
            "server.tracker.domain.store_loom:facet_counts_sql",
            "server.tracker.domain.store_loom:items_sql",
            "server.tracker.domain.store_loom:located_sql",
            "server.tracker.domain.store_loom:projections",
            "server.tracker.domain.store_loom:rewrite",
            "server.tracker.store.source.base:_statement",
        ),
        _BUILDER,
    ),
    **dict.fromkeys(
        (
            "server.insights.store.ops:embedding_stub_count",
            "server.knowledge.app.bm25:_corpus",
            "server.knowledge.store.chunk_terms:_counts_sql",
            "server.knowledge.store.documents:highest_number",
            "server.knowledge.store.past_time:holds_imported",
            "server.knowledge.store.past_time:retained_from",
            "server.knowledge.store.vector_index:live_chunks",
            "server.knowledge.store.vector_index:written_7d",
            "server.memory.app.procedure_plane_health:procedure_plane",
            "server.memory.app.retrieval.key_axis:_probe_key_reuse",
            "server.memory.app.search.sql:_key_stats",
            "server.memory.app.search_bm25:_read",
            "server.memory.store.capacity:_pg_live_heads",
            "server.memory.store.capacity:live_heads",
            "server.memory.store.capacity:vector_rows",
            "server.memory.store.embeddings:holds_user_rows",
            "server.memory.store.embeddings:namespace_vector_rows",
            "server.memory.store.entity_identity:taxonomy_versions",
            "server.memory.store.history:earliest_version_in_namespace",
            "server.memory.store.past_time:before_retained_history",
            "server.memory.store.profile_sources:sources_digest",
            "server.memory.store.reads:namespace_version",
            "server.memory.store.record_query:record_history_start",
            "server.memory.store.record_query:shared_record_count",
            "server.memory.store.vector_index:kept_count",
        ),
        _STATISTICS,
    ),
    **dict.fromkeys(
        (
            "server.core.usage_counts:recount",
            "server.insights.store.provider_staging:session_chunks",
            "server.knowledge.app.restore_reconcile:_newest_versions",
            "server.knowledge.app.restore_reconcile:documents_ahead",
            "server.knowledge.app.state_retention:_visit",
            "server.knowledge.store.blobs:_held_by_clickhouse",
            "server.knowledge.store.blobs:unreferenced",
            "server.knowledge.store.chunk_terms:batch_end",
            "server.knowledge.store.chunk_terms:fill",
            "server.knowledge.store.chunk_terms:missing",
            "server.knowledge.store.chunk_vector_clear:pending_partitions",
            "server.knowledge.store.conversations:saved_page",
            "server.knowledge.store.conversations:saved_row_count",
            "server.knowledge.store.document_drafts:expired",
            "server.knowledge.store.documents:document_orgs",
            "server.knowledge.store.documents:reconcile_page",
            "server.knowledge.store.documents:reconcile_rows",
            "server.knowledge.store.documents:written_since",
            "server.knowledge.store.item_derive:next_namespace",
            "server.knowledge.store.item_derive:page_all_keys",
            "server.knowledge.store.mirrors:any_live",
            "server.knowledge.store.retired_purge:delete_chunks",
            "server.knowledge.store.retired_purge:delete_copies",
            "server.knowledge.store.retired_purge:purgeable_documents",
            "server.knowledge.store.vector_copy:_means",
            "server.knowledge.store.vector_copy:chunk_rows",
            "server.knowledge.store.vector_copy:cluster_sizes",
            "server.knowledge.store.vector_copy:copy_namespaces",
            "server.knowledge.store.vector_copy:copy_side_b",
            "server.knowledge.store.vector_copy:delete_copies",
            "server.knowledge.store.vector_copy:delete_moved",
            "server.knowledge.store.vector_copy:delete_rewritten",
            "server.knowledge.store.vector_copy:erased_namespaces",
            "server.knowledge.store.vector_copy:exact_copy_neighbours",
            "server.knowledge.store.vector_copy:held_keys",
            "server.knowledge.store.vector_copy:moved_keys",
            "server.knowledge.store.vector_copy:recall_sample",
            "server.knowledge.store.vector_copy:recall_vectors",
            "server.knowledge.store.vector_copy:rewrite_rows",
            "server.knowledge.store.vector_copy:rewritten_keys",
            "server.knowledge.store.vector_copy:sample_clusters",
            "server.knowledge.store.vector_copy:sample_vectors",
            "server.knowledge.store.vector_copy:split_sample",
            "server.knowledge.store.vector_copy:touched_clusters",
            "server.knowledge.store.vector_copy:unheld_copies",
            "server.knowledge.store.vector_index:_counts",
            "server.knowledge.store.vector_index:_fill",
            "server.knowledge.store.vector_index:_fill_versions",
            "server.knowledge.store.vector_index:_missing_rows",
            "server.knowledge.store.vector_index:batch_end",
            "server.knowledge.store.vector_index:count_past",
            "server.knowledge.store.vector_index:namespace_sizes",
            "server.knowledge.store.vector_index:namespaces_before",
            "server.knowledge.store.vector_index:namespaces_past",
            "server.knowledge.store.vector_index:staging_exact_neighbours",
            "server.knowledge.store.vector_index:unlisted_orgs",
            "server.knowledge.store.vector_recentre:_held",
            "server.memory.app.edge_repair:close_overtaken_values",
            "server.memory.app.edge_repair:value_ended_at",
            "server.memory.app.graph_holders:versions_held",
            "server.memory.app.projection_failures:_retry_belief_sources",
            "server.memory.app.projection_failures:_retry_memory_chunk_sources",
            "server.memory.app.projections:_retire_memories_behind_repairs",
            "server.memory.app.projections:held_pairs_ctes",
            "server.memory.app.reembed:_database_memory_page_sql",
            "server.memory.domain.spelling_rollup_sql:fold_sql",
            "server.memory.store.chunk_vector_index:batch_end",
            "server.memory.store.code_links:_drop_unlinkable",
            "server.memory.store.code_links:_heads",
            "server.memory.store.code_links:backfill_page",
            "server.memory.store.code_links:memory_heads",
            "server.memory.store.code_links:rescan_page",
            "server.memory.store.decision_reviews:attested_without_records",
            "server.memory.store.decision_reviews:namespaces_with_attested_decisions",
            "server.memory.store.decision_sources:candidates",
            "server.memory.store.decision_sources:document_fingerprints",
            "server.memory.store.decision_sources:orphans",
            "server.memory.store.embeddings:status_divergence_sql",
            "server.memory.store.entities:_mirror_rows_for_keys",
            "server.memory.store.entities:heal_divergent_entities",
            "server.memory.store.entity_repair:read",
            "server.memory.store.entity_repair:residue_heads",
            "server.memory.store.entity_repair:residue_keys",
            "server.memory.store.graph_relink:_key_links_sql",
            "server.memory.store.graph_relink:_unlinked_sql",
            "server.memory.store.graph_relink:retired_page",
            "server.memory.store.graph_relink:rows_linking_another_value",
            "server.memory.store.graph_relink:unlinked_of_rows",
            "server.memory.store.graph_relink:values_of",
            "server.memory.store.graph_support:_backed_sql",
            "server.memory.store.instructions:_drop_refs_of_erased",
            "server.memory.store.label_removals:count_carriers",
            "server.memory.store.label_removals:distinct_carried",
            "server.memory.store.pg_memory:_dropped_through",
            "server.memory.store.pg_memory:_gap_journal",
            "server.memory.store.pg_memory:_parked_exists",
            "server.memory.store.pg_memory:fold_usage",
            "server.memory.store.pg_memory:head_seqs",
            "server.memory.store.pg_memory:heads_holding_ids",
            "server.memory.store.pg_memory:heads_holding_ids_in",
            "server.memory.store.pg_memory:heads_owing",
            "server.memory.store.pg_memory:key_rows_left",
            "server.memory.store.pg_memory:keys_owed_document",
            "server.memory.store.pg_memory:link_page",
            "server.memory.store.pg_memory:linkable_ids",
            "server.memory.store.pg_memory:sweep_erasure_evidence",
            "server.memory.store.pg_publish:held_document_keys",
            "server.memory.store.records_copy:copy_fields_page",
            "server.memory.store.records_copy:copy_heads_page",
            "server.memory.store.records_copy:projection_keys_since",
            "server.memory.store.records_copy:projection_of_keys",
            "server.memory.store.redaction:redacted_since",
            "server.memory.store.restore_backlog:_documents",
            "server.memory.store.restore_backlog:_retire",
            "server.memory.store.restore_backlog:_slot_documents",
            "server.memory.store.restore_backlog:republish",
            "server.memory.store.sensitivity_sweep_sql:keys_sql",
            "server.memory.store.sensitivity_sweep_sql:scan_sql",
            "server.memory.store.sweeps:_orphan_heads",
            "server.memory.store.sweeps:_stub_rows",
            "server.memory.store.sweeps:find_embedding_stubs",
            "server.memory.store.sweeps:find_expired_candidates",
            "server.memory.store.sweeps:find_memories_without_embedding_rows",
            "server.memory.store.sweeps:find_orphans_in_slice",
            "server.memory.store.sweeps:memory_mirror_rows_for_keys",
            "server.memory.store.term_freq:rebuild",
            "server.memory.store.vector_index:_missing_rows",
            "server.memory.store.vector_index:batch_end",
            "server.memory.store.webhooks:keys_with_history",
        ),
        _UPKEEP,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.catalog:copies_marks",
            "server.knowledge.store.catalog:copy_fields",
            "server.knowledge.store.catalog:copy_page",
            "server.knowledge.store.catalog:count_rows",
            "server.knowledge.store.catalog:source_link_hosts",
            "server.knowledge.store.discussion_turns:_precision_join",
            "server.knowledge.store.discussion_turns:linked_keys",
            "server.knowledge.store.discussion_turns:pending_count",
            "server.knowledge.store.discussion_turns:pending_documents",
            "server.knowledge.store.discussion_turns:source_document_count",
            "server.knowledge.store.discussion_turns:source_max_version",
            "server.knowledge.store.discussion_turns:unlinked_keys",
            "server.knowledge.store.item_derive:behind_uris",
            "server.knowledge.store.item_derive:keys_at",
            "server.knowledge.store.item_derive:live_count",
            "server.knowledge.store.item_derive:page_keys",
            "server.knowledge.store.org_identity:evidence_matches",
            "server.knowledge.store.rolling:stale_addresses",
            "server.knowledge.store.source_governance:counts",
            "server.knowledge.store.source_governance:plan_items",
            "server.knowledge.store.source_governance:plan_threads",
            "server.knowledge.store.source_governance:retention_page",
            "server.knowledge.store.source_governance:stored_addresses",
            "server.knowledge.store.source_governance:stored_copies",
            "server.knowledge.store.source_governance:stored_items",
            "server.knowledge.store.source_governance:thread_page",
            "server.knowledge.store.sources:_copy_rows",
            "server.knowledge.store.sources:_count_by_source",
            "server.knowledge.store.sources:_live_chunk_keys",
            "server.knowledge.store.sources:addresses_in",
            "server.knowledge.store.sources:assigned_copies",
            "server.knowledge.store.sources:assigned_held",
            "server.knowledge.store.sources:assigned_stored",
            "server.knowledge.store.sources:assigned_stored_at",
            "server.knowledge.store.sources:container_counts",
            "server.knowledge.store.sources:copies_at",
            "server.knowledge.store.sources:copies_named",
            "server.knowledge.store.sources:count_assigned_copies",
            "server.knowledge.store.sources:count_documents",
            "server.knowledge.store.sources:count_items",
            "server.knowledge.store.sources:document_at",
            "server.knowledge.store.sources:documents_at",
            "server.knowledge.store.sources:page_addresses",
            "server.knowledge.store.sources:revalidation_page",
            "server.knowledge.store.sources:summaries_moved",
            "server.knowledge.store.sources:summary_orphans",
            "server.knowledge.store.sources:sync_copies",
            "server.knowledge.store.sources:written_by_others",
            "server.knowledge.store.store_check:stored_transcripts",
            "server.knowledge.store.store_check:transcripts_at",
        ),
        _SOURCE,
    ),
    "server.knowledge.store.sources:source_documents": (
        "a source's sync and retirement read every copy the source wrote, which they keep or "
        "delete whatever a reader may see; inspect, which names them to every reader of the "
        "namespace, applies the label test (`documents.label_hidden`) to the rows it returns"
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.source_access:count_named",
            "server.knowledge.store.source_access:metadata",
            "server.knowledge.store.source_documents:chunk_candidates",
            "server.knowledge.store.source_documents:contents",
            "server.knowledge.store.source_documents:link_copies",
            "server.knowledge.store.source_documents:list_candidates",
            "server.knowledge.store.source_documents:list_chunk_count",
            "server.knowledge.store.source_documents:list_projection",
            "server.knowledge.store.source_documents:ordinary_families",
            "server.knowledge.store.source_documents:title_projection",
        ),
        _MIRROR,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.domain.legal_holds:held_documents_sql",
            "server.knowledge.domain.legal_holds:originals_sql",
            "server.knowledge.store.legal_holds:addresses_naming",
            "server.knowledge.store.legal_holds:document_rows",
            "server.knowledge.store.legal_holds:documents_page",
            "server.knowledge.store.legal_holds:held_count_of_source",
            "server.knowledge.store.legal_holds:let_go",
            "server.knowledge.store.legal_holds:on_hold_by_source",
            "server.knowledge.store.legal_holds:page_document_presence",
            "server.knowledge.store.legal_holds:page_repository_counts",
            "server.knowledge.store.legal_holds:page_source_combos",
            "server.knowledge.store.legal_holds:repository_counts",
            "server.knowledge.store.legal_holds:source_combos",
            "server.knowledge.store.legal_holds:source_tags_of",
        ),
        _HOLD,
    ),
    **dict.fromkeys(
        (
            "server.core.ch:probe_reader_user",
            "server.core.pg_profile:_ch_holds_memory",
            "server.core.pg_profile:_require_authority",
            "server.core.schema.prechecks:_say_other_widths",
            "server.core.schema.prechecks:copy_backfill_complete",
            "server.core.schema.prechecks:no_ordinary_access_lists",
            "server.knowledge.domain.chunk_terms:view_select_sql",
            "server.memory.store.integrity:integrity_counts_sql",
            "server.memory.store.key_slices:agent_key_at",
            "server.memory.store.key_slices:agent_keys_through_sql",
            "server.memory.store.key_slices:next_memory_org",
            "server.memory.store.key_slices:slice_end_sql",
            "server.observability.integrity_census:_next_org",
            "server.observability.integrity_census:graph_sql",
            "server.observability.integrity_census:slice_sql",
        ),
        _SCHEMA,
    ),
    **dict.fromkeys(
        (
            "server.identity.store.namespace_census:unregistered_live",
            "server.insights.store.analytics_export:_hashed",
            "server.knowledge.store.pg_threads:removal_heads",
            "server.knowledge.app.state_restore:_remove_released",
            "server.knowledge.app.state_restore:_tombstone_namespace",
            "server.knowledge.app.state_restore:_tombstone_turns",
            "server.knowledge.app.state_restore:_undo_lost_compactions",
            "server.knowledge.store.documents:live_addresses",
            "server.memory.app.activity_trivia_cleanup:find",
            "server.memory.app.activity_trivia_cleanup:find_junk",
            "server.memory.app.reextract:_fact_classes",
            "server.memory.app.sensitivity_sweep:high_with_embedding_count",
            "server.memory.store.embeddings:divergent_namespaces",
            "server.memory.store.integrity:dim0_with_vector_rows",
            "server.memory.store.integrity:drift_sample",
            "server.memory.store.pg_memory:held_in",
        ),
        _OPERATOR,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.conflict_resolver:_in_turns",
            "server.memory.store.conflict_resolver:_nearest_sql",
            "server.memory.store.conflict_resolver:_queued_pairs",
            "server.memory.store.conflict_resolver:asserted_versions",
            "server.memory.store.conflict_resolver:cluster_peers",
            "server.memory.store.conflict_resolver:dead_flags",
            "server.memory.store.conflict_resolver:event_flags",
            "server.memory.store.conflict_resolver:protected_ids",
        ),
        _RESOLVER,
    ),
    **dict.fromkeys(
        (
            "server.identity.store.namespace_census:bench_gc_candidates",
            "server.knowledge.store.conversations:opening_turns",
            "server.knowledge.store.conversations:titler_candidates",
            "server.knowledge.store.conversations:turns_to_embed",
            "server.knowledge.store.thread_turns:has_live_turn",
            "server.knowledge.store.thread_turns:opening_turns",
            # the promotion pass's count of a live source's statement shapes
            "server.live.store.proven:shapes_past",
            "server.memory.app.session_outcomes:distil_contrasts",
            "server.memory.store.decision_sources:extractor_namespaces",
            "server.memory.store.entities:find_unentitied_keys",
            "server.memory.store.entities:read_unentitied_rows",
            "server.memory.store.event_refs:first_written",
            "server.memory.store.event_refs:first_written_in",
            "server.memory.store.names_replaced:replaced_rows",
            "server.memory.store.pg_memory:live_ids_by_keys",
            "server.memory.store.profile_sources:profile_head_hold",
            "server.memory.store.profile_sources:user_facts",
            "server.memory.store.profile_sources:users_behind",
            "server.memory.store.reads:live_ids_by_identity_keys",
            "server.memory.store.records:key_records",
            "server.memory.store.records:next_maker_org",
            "server.memory.store.records:records_with_maker",
        ),
        _BACKGROUND,
    ),
    "server.memory.store.usage:newest_key_ids": _USAGE_LEDGER,
    "server.identity.app.namespace_validate:meaning": _DETAIL,
    "server.memory.store.entities:held_entity_spellings": _SPELLINGS,
    **dict.fromkeys(
        (
            "server.memory.store.past_time:_change_range",
            "server.memory.store.upstream_reads:_changed_sql",
            "server.memory.store.upstream_reads:decision_changes_since",
            "server.memory.store.upstream_reads:decision_lapses_since",
        ),
        _JUDGED_VERSIONS,
    ),
    "server.core.schema.prechecks:_fill_copy": _WRITE,
    **dict.fromkeys(
        ("server.memory.store.declassify:heads", "server.memory.store.declassify:sql"), _BUILDER
    ),
    "server.memory.store.declassify:page": (
        "a labelled list's page of the rows a declassify role answers for: it reads every "
        "row of the target and its shadow, and the caller gives a title only for a row its "
        "own scope admits"
    ),
    **dict.fromkeys(
        ("server.memory.store.declassify:select", "server.memory.store.declassify:_select_pg"),
        (
            "a declassification's selection of the rows it rewrites: it reads every row of "
            "the target and its shadow that carries a dropped entry, and the caller gives a "
            "title only for a row its own scope admits"
        ),
    ),
    "server.memory.store.declassify:write_heads": (
        "the rows a declared list's writes stored, read by the ids their audit rows name: "
        "the caller gives a title only for a row its own scope admits"
    ),
    "server.memory.store.declassify:target_counts": _STATISTICS,
    "server.memory.store.declassify:waiting_runs": _STATISTICS,
    # A thread's metadata row and head, which writes rewrite and the titler re-checks:
    # every row is read, each write carries its title's removals, and the request path
    # (`thread_heads`) applies `admits` to what it serves.
    **dict.fromkeys(
        (
            "server.knowledge.store.conversations:fetch_thread",
            "server.knowledge.store.pg_threads:fetch_head",
        ),
        _KEYED,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.conversations:thread_rows",
            "server.knowledge.store.pg_threads:fetch_heads",
            "server.knowledge.store.pg_threads:untitle",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.document_purge:_retracted_residue",
            "server.knowledge.store.pg_threads:aged",
            "server.knowledge.store.pg_threads:expire",
            "server.knowledge.store.pg_threads:next_namespace",
            "server.knowledge.store.pg_threads:projected_page",
            "server.knowledge.store.thread_turns:copy_page",
            "server.knowledge.store.thread_turns:thread_row_count",
            "server.memory.app.entity_communities:has_pass",
            "server.memory.app.entity_communities:retire_passes",
        ),
        _UPKEEP,
    ),
    "server.memory.store.reads:_head_columns": _SERVED_HEADS,
    "server.memory.store.reads:shadow_set_rows": (
        "counts a shadow's rows per label set, less those the request's removal entries "
        "leave out (`removals_and`), which its caller sums over the sets its request's "
        "label scope admits"
    ),
    # An item's links, facets and derivation record, which copy the owner head's label
    # columns: the reads that serve them go through the owner's head, and the rest belong
    # to the writes, the sources and the workers that keep them.
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:_arm",
            "server.knowledge.store.item_links:mention_ends",
            "server.knowledge.store.link_audits:_arm",
            "server.knowledge.store.link_audits:live_samples",
        ),
        _OWNER_HEAD,
    ),
    "server.knowledge.domain.docset:facet_sql": _FACET_TERM,
    "server.tracker.domain.store_loom:_render_bound": _BUILDER,
    "server.tracker.store.source.items:located": (
        "runs `store_loom.located_sql` under the label condition of the request's read scope "
        "(`SourceBase.read_scope`), which the gate takes from `label_scope.namespaces_sql` "
        "(`loom_gate.read_scope`)"
    ),
    "server.knowledge.store.document_facets:facets_record": _ADMITTED,
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:delete_owned_keys",
            "server.knowledge.store.item_links:derivation_records",
            "server.knowledge.store.item_links:live_owned",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:holds_items",
            "server.knowledge.store.item_links:mark_source_pending",
            "server.knowledge.store.item_links:pending_items",
            "server.knowledge.store.item_links:retract_source_rows",
            "server.knowledge.store.item_links:unstamped_since",
        ),
        _SOURCE,
    ),
    "server.knowledge.store.item_links:owned_end_rows": (
        "one writer class's live links at an end (`item_links_read.owned_ends`): a github "
        "source's board step rewrites or retracts its rows, which carry their owner head's "
        "label columns, and serves none of them; the code plane's closure readers serve "
        "rows owned under `code:closing/`, which carry no label columns and where a "
        "caller's write stores no document (`document_review.refuse_reserved_address`)"
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:co_mentions",
            # the code plane's closing catch-up (`closing.catch_up`, in the PR history
            # worker), over records under `code:closing/` that carry no label columns
            "server.knowledge.store.item_links:derivation_totals",
            "server.knowledge.store.item_links:derivations_by_prefix",
            "server.knowledge.store.item_links:mention_forms_since",
        ),
        _BACKGROUND,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.item_derive:pending_unsourced",
            "server.knowledge.store.link_checks:backfill_sql",
            "server.knowledge.store.link_checks:linked_keys",
            "server.knowledge.store.link_checks:new_links",
            "server.knowledge.store.link_checks:owner_sources",
        ),
        _UPKEEP,
    ),
    "server.memory.store.pg_memory:newest_live_ids": _USAGE_LEDGER,
    "server.memory.store.pg_memory:guidance_heads": _SERVED_HEADS,
    "server.memory.store.pg_memory:head_versions_at_keys": _JUDGED_HEADS,
    "server.memory.store.pg_records:kind_heads": _WRITER_TESTED,
    "server.memory.store.records:key_heads": (
        "a finding's keyed head read: its record write decides on every row, and the links "
        "read and the confirmation read none of a namespace whose rows the request's label "
        "scope may leave out (`LabelScope.leaves_out`)"
    ),
    **dict.fromkeys(
        (
            "server.memory.store.graph_support:support_sql",
            "server.memory.store.pg_memory:newest_version",
            "server.memory.store.pg_memory:tagged_revisions",
            "server.memory.store.reads:evidence_marks",
            "server.memory.store.reads:high_memory_ids",
            "server.memory.store.redaction:keys_redacted",
        ),
        _GUARD,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.pg_reports:_taken_batch",
            "server.knowledge.store.pg_reports:copies_at",
            "server.knowledge.store.pg_reports:item_report_refs",
            "server.knowledge.store.pg_reports:latest_in",
            "server.knowledge.store.pg_reports:latest_many",
            "server.knowledge.store.pg_reports:open_counts",
            "server.knowledge.store.pg_reports:open_missing",
            "server.knowledge.store.pg_reports:open_on_memory_claims",
            "server.knowledge.store.pg_reports:open_on_targets",
            "server.knowledge.store.pg_reports:reads",
            "server.knowledge.store.pg_reports:reporters",
        ),
        _PG_REPORT,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.document_text:_published",
            "server.memory.store.curator:cited_evidence",
            "server.memory.store.curator:opinion_texts",
            "server.memory.store.curator:shown_chars",
            "server.memory.store.inspect:view_newest",
            "server.memory.store.proposals:fetch_previews",
            "server.memory.store.proposals:text_floors",
            "server.memory.store.reads:fetch_holds",
            "server.memory.store.reads:get_many_by_keys",
        ),
        _LOCATED,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.near_duplicates:_copied",
            "server.knowledge.store.session_lexical:session_source",
            "server.knowledge.store.vector_copy:distances",
            "server.memory.app.procedure:_load_key_embeddings",
            "server.memory.store.decision_reviews:corrected_in_review",
            "server.memory.store.embeddings:vector_models",
            "server.memory.store.past_time:_span_end",
            "server.memory.store.past_time:key_of_id",
            "server.memory.store.past_time:namespaces_of_id",
            "server.memory.store.past_time:scope_reduction",
            "server.memory.store.past_time_search:as_of_set",
            "server.memory.store.record_query:record_field_states",
        ),
        _ADMITTED,
    ),
    "server.knowledge.store.documents:uris_at_address_sha256": (
        "locates the addresses at the hashes its caller names and serves none of them: "
        "`document_state.stored_at` reads each one's head again under the condition "
        "(`documents.admitted_heads`), so a hidden document answers as one not stored"
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.catalog:pushed_sets",
            "server.knowledge.store.catalog:repo_sets",
            "server.memory.store.names_replaced:_live_rows_sql",
            "server.memory.store.protected_reads:counts",
        ),
        _SHARED_COUNT,
    ),
    **dict.fromkeys(
        ("server.memory.store.clean_up:_heads", "server.memory.store.clean_up:group_rows"),
        _SHARED_REPORT,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.documents:held_addresses_sql",
            "server.knowledge.store.documents:tags_of",
            "server.knowledge.store.session_lexical:sessions_with_conversations",
        ),
        _WITHHOLD,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.document_purge:purge_revisions",
            "server.knowledge.store.document_purge:revision_plan",
            "server.knowledge.store.speaker_matches:discussion_namespaces_sql",
            "server.knowledge.store.speaker_matches:label_counts",
            "server.knowledge.store.speaker_matches:matching_by_hash",
            "server.knowledge.store.speaker_matches:pending_uris",
            "server.knowledge.store.speaker_matches:retained_text",
            "server.knowledge.store.speaker_matches:titles_naming",
            "server.knowledge.store.speaker_matches:titles_naming_org",
            "server.knowledge.store.speaker_matches:top_labels",
            "server.knowledge.store.speaker_matches:unchecked_counts",
            "server.knowledge.store.speaker_matches:versions_naming",
            "server.memory.store.decision_purge:holding_of",
            "server.memory.store.decision_purge:keys_holding",
            "server.memory.store.decision_purge:people_left",
            "server.memory.store.decision_purge:records_holding",
            "server.memory.store.decision_purge:scrub_left",
            "server.memory.store.decision_purge:tagged_heads",
            "server.memory.store.decision_purge:version_ids",
            "server.memory.store.pg_memory:tagged_left",
            "server.memory.store.records:decision_namespaces",
        ),
        _PERSON_ERASURE,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.history:_delivered_target",
            "server.memory.store.history:_delivered_traces",
            "server.memory.store.pg_memory:text_left",
            "server.memory.store.redaction:_live_texts",
            "server.memory.store.redaction:key_derivative_scrubs",
            "server.memory.store.redaction:key_versions",
            "server.memory.store.redaction:kind_record_scrubs",
            "server.memory.store.redaction:kind_records",
            "server.memory.store.redaction:scrub_shared_copies",
            "server.memory.store.redaction:set_chunk_count",
        ),
        _REDACTION,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.pg_memory:label_heads_by_identity_keys",
            "server.memory.store.reads:label_heads_by_identity_keys",
        ),
        _LABEL_HEADS,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.reads:live_heads_of_key",
            "server.memory.store.records:active_records_of_key",
        ),
        _PAIR,
    ),
}

# The exempt functions that call the label condition only to order the rows they read, never
# to filter them: the census counts them as guarded, and they keep their exemption.
LABEL_ORDERED: frozenset[str] = frozenset({"server.memory.store.reads:live_heads_of_key"})

# A keyed head read with `for_write`, which only a write passes.
_FOR_WRITE = (
    "with `for_write` alone: a write's read of the head it replaces, so the new version "
    "carries the head's label columns; a read that serves the head takes the request's scope"
)
# The functions that read under the plain filter of a namespace (`label_scope.every_row`),
# which leaves out no row of it, each with its reason.
PLAIN_SCOPE: dict[str, str] = {
    "server.memory.store.reads:_get_by_key": _FOR_WRITE,
    "server.memory.store.pg_memory:head_by_key": _FOR_WRITE,
    "server.memory.store.reads:kind_heads_for_write": (
        "a hypothesis's status is the namespace's: its recompute reads every row it sets and "
        "every experiment that may assess it, whoever asked"
    ),
    "server.memory.store.conflict_candidates:pinned_key_holders": (
        "a write's guard of a pinned key: the pin of a row the caller's label scope leaves "
        "out still guards its key, and the holder is returned marked `hidden`"
    ),
    "server.memory.store.private_notes:heads": (
        "a private save and a move decide on the row that holds the key, whatever its labels, "
        "and a get of a note reads the row it names under the request's scope; it returns no "
        "value"
    ),
    "server.memory.store.private_notes:keys_held": (
        "whose each memory key of a run's report is, whatever the labels of the row: a key of "
        "the team left out here would be taken for the caller's own; it returns the keys asked"
    ),
    "server.memory.store.private_notes:tagged": (
        "whether a person holds a note about a team, which only says whether the reads of "
        "their notes are sent; it returns no row"
    ),
    "server.memory.store.private_notes:texts": (
        "what a session sends to a team is compared with every note of its person and the "
        "matching sentences are cut, so a row it left out would reach the team; it serves none"
    ),
    "server.memory.app.copy_rules:_evaluate": _WRITE,
    "server.memory.app.user_corrections_ops:_write_team": _WRITE,
    "server.memory.app.move:_keeps_chain": _WRITE,
    "server.memory.app.ops:handle_memory_resolve_orphan_duplicates": _WRITE,
    "server.memory.store.records:held_decision_record_history": (
        "the decision extraction reads every record of a key it may write over, so a hidden "
        "record never reopens a decision a person deleted"
    ),
    "server.memory.domain.search_sql:label_of": (
        "only with no loader installed (unit tests, the CLI), where `label_scope.scope` gives "
        "the same; a search query whose scope was never loaded is refused otherwise"
    ),
    "server.knowledge.app.link_audits:_draw_starts": (
        "the addresses a source's audit draws start from, the same for every caller so the "
        "draws of one extractor version walk one ring; it serves no row, and a draw checks "
        "each owner it reads as a links read does (`item_links_read.visible`)"
    ),
    "server.knowledge.store.session_lexical:_label": (
        "only with no loader installed (unit tests, the CLI), where `label_scope.scope` gives "
        "the same; a read whose scope was never loaded is refused otherwise"
    ),
}
# The modules that build a `LabelScope`: the helper and the request's loader.
_SCOPE_BUILDERS = frozenset({"server.core.label_scope", "server.auth.namespace_labels"})


def _in_category(path: str) -> bool:
    parts = path.split("/")
    return path.startswith(("server/workers/", "server/erasure/", "server/cli/")) or (
        len(parts) > 2 and parts[0] == "server" and parts[2] == "workers"
    )


@pytest.fixture(scope="module")
def server() -> dict[str, Module]:
    builders = {key for key, reason in LABEL_SCOPE_EXEMPT.items() if reason == _BUILDER}
    return label_reads.analyse(label_reads.server_modules(ROOT), builders)


def _reads(index: dict[str, Module]) -> list[tuple[Module, label_reads.Function]]:
    return [
        (m, fn)
        for m in index.values()
        if not _in_category(m.path)
        for fn in m.functions
        if fn.tables
    ]


def _unguarded(index: dict[str, Module]) -> list[str]:
    return sorted(
        {
            f"{m.path}:{fn.node.lineno} {fn.name} reads {', '.join(sorted(fn.tables))}"
            for m, fn in _reads(index)
            if not fn.guarded and fn.key not in LABEL_SCOPE_EXEMPT
        }
    )


def _own_terms(index: dict[str, Module]) -> list[str]:
    return sorted(
        {
            f"{m.path}:{fn.node.lineno} {fn.name}"
            for m, fn in _reads(index)
            if fn.guarded and fn.key not in LABEL_ORDERED and label_reads.own_term(fn, m)
        }
    )


def test_every_read_of_a_labelled_table_takes_the_label_condition(
    server: dict[str, Module],
) -> None:
    """Fails when a function reads a labelled or dependent table without the label
    condition and is not listed in LABEL_SCOPE_EXEMPT: its read would serve a row whose
    removal lapsed for a reader who does not hold it."""
    assert _unguarded(server) == [], (
        "take the namespace condition from label_scope.where (or admits after a keyed "
        "read), or list the function in LABEL_SCOPE_EXEMPT with its reason"
    )


def test_a_converted_read_keeps_no_namespace_term_of_its_own(server: dict[str, Module]) -> None:
    """Fails when a function that takes the label condition still holds a namespace term
    (`namespace = {`, `namespace IN {`, `not_reserved_sql(`): AND-ed with the condition it
    leaves out the rows the condition admits under another name."""
    assert _own_terms(server) == []


def test_every_exempt_entry_names_an_unguarded_read(server: dict[str, Module]) -> None:
    """Fails on an entry of LABEL_SCOPE_EXEMPT that names no function reading a labelled
    table without the condition: a converted, renamed or deleted function leaves the
    list."""
    unguarded = {fn.key for _, fn in _reads(server) if not fn.guarded}
    ordered = {fn.key for _, fn in _reads(server) if fn.guarded and fn.key in LABEL_ORDERED}
    assert sorted(set(LABEL_SCOPE_EXEMPT) - unguarded - ordered) == []
    # An ordering entry names an exempt read that still takes the condition to order by.
    assert sorted(LABEL_ORDERED - ordered) == []
    assert LABEL_ORDERED <= set(LABEL_SCOPE_EXEMPT)


def test_a_count_kept_for_every_reader_counts_no_row_that_carries_a_removal(
    server: dict[str, Module],
) -> None:
    """Fails when a read exempt as a count kept for every reader of its namespace counts a
    row that carries a removal entry: the count would tell one reader of rows hidden from
    them."""
    shared = {key for key, reason in LABEL_SCOPE_EXEMPT.items() if reason == _SHARED_COUNT}
    counting = {
        fn.key for _, fn in _reads(server) if any("empty(reach_removed)" in t for t in fn.texts)
    }
    assert sorted(shared - counting) == []


def test_every_plain_filter_names_its_reason(server: dict[str, Module]) -> None:
    """Fails when a function takes the plain filter (`label_scope.every_row`) and is not listed
    in PLAIN_SCOPE, when an entry names a function that no longer takes it, or when a
    function outside the helper and its loader builds a `LabelScope` by hand: either reads
    every row of a namespace, one a reader may not see too, without its reason."""
    plain = {fn.key for m in server.values() for fn in m.functions if fn.plain}
    assert sorted(plain ^ set(PLAIN_SCOPE)) == []
    assert all(PLAIN_SCOPE.values())
    built = sorted(
        fn.key
        for m in server.values()
        if m.name not in _SCOPE_BUILDERS
        for fn in m.functions
        if fn.builds_scope
    )
    assert built == [], "take label_scope.every_row and list the function in PLAIN_SCOPE"


def test_every_category_names_its_reason() -> None:
    """Fails when a category exemption holds no reason, or the test's category check
    leaves one out."""
    assert all(CATEGORY_EXEMPT.values())
    for prefix in CATEGORY_EXEMPT:
        assert _in_category(prefix.replace("*", "knowledge") + "x.py"), prefix


_FIXTURE = """
from server.core import label_scope
from server.auth.context import resolve_org_scope

TABLE = "loom.documents"


async def unguarded(ch, org, ns):
    return await ch.query_all(
        "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": org, "ns": ns},
    )


async def through_constant(ch, org):
    return await ch.query_all(f"SELECT 1 FROM {TABLE} FINAL WHERE org = {{org:String}}", {})


DESCRIBED = {"document": Described(table="loom.documents", live="superseded_at IS NULL")}


async def through_described(ch, org):
    t = DESCRIBED["document"]
    return await ch.query_all(f"SELECT 1 FROM {t.table} FINAL WHERE {t.live}", {})


async def converted(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.chunks WHERE org = {{org:String}} AND {names}", params
    )


async def names_alone(ch, org, ns):
    params = {"org": org}
    names = label_scope.key_sql(await label_scope.scope(org, [ns]), params)
    return await ch.query_all(
        f"SELECT 1 FROM loom.documents FINAL WHERE org = {{org:String}} AND {names}", params
    )


_KEYED = "SELECT 1 FROM loom.documents WHERE org = {org:String} AND /*key*/"


async def filled_names_alone(ch, org, ns):
    params = {"org": org}
    sql = await label_scope.filled(_KEYED, params, org=org, targets=[ns])
    return await ch.query_all(sql, params)


async def filled(ch, org, ns):
    params = {"org": org}
    sql = await label_scope.filled(
        "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} AND /*label*/",
        params,
        org=org,
        targets=[ns],
    )
    return await ch.query_all(sql, params)


async def converted_keeping_its_term(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} "
        f"AND namespace = {{ns:String}} AND {names}",
        params,
    )


async def converted_beside_a_directory_read(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.memory FINAL WHERE {names} UNION ALL "
        "SELECT 2 FROM loom.namespaces FINAL WHERE namespace = {ns:String}",
        params,
    )


async def converted_joining_a_directory_read(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        "SELECT 1 FROM loom.memory FINAL JOIN loom.namespaces USING (org, namespace) "
        f"WHERE {names} AND namespace = {{ns:String}}",
        params,
    )


async def _condition(params, org, ns):
    return await label_scope.where(params, org=org, targets=[ns])


async def through_builder(ch, org, ns):
    params = {"org": org}
    return await ch.query_all(
        f"SELECT 1 FROM loom.documents FINAL WHERE {await _condition(params, org, ns)}", params
    )


async def org_wide(ch, org):
    scope = await resolve_org_scope(org, column="namespace", labelled=True)
    return await ch.query_all(f"SELECT 1 FROM loom.memory FINAL WHERE {scope.where}", {})


async def org_wide_unlabelled(ch, org):
    scope = await resolve_org_scope(org, column="namespace")
    return await ch.query_all(f"SELECT 1 FROM loom.memory FINAL WHERE {scope.where}", {})


def not_a_read():
    return "SELECT 1 FROM loom.chunk_supersessions"


def _statement(names):
    return f"SELECT 1 FROM loom.chunks WHERE {names}"


async def through_statement_builder(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(_statement(names), params)


async def plain_into_statement_builder(ch, ns):
    return await ch.query_all(_statement("namespace = {ns:String}"), {"ns": ns})


async def with_nested_condition(ch, org, ns):
    params = {"org": org}

    async def narrowing():
        return await label_scope.where(params, org=org, targets=[ns])

    return await ch.query_all(f"SELECT 1 FROM loom.documents WHERE {await narrowing()}", params)


class Reads:
    async def narrowing(self, params, org, ns):
        return await label_scope.where(params, org=org, targets=[ns])


async def calls_its_parameter(ch, narrowing):
    return await ch.query_all(f"SELECT 1 FROM loom.documents WHERE {await narrowing()}", {})


def plain_filter(ns):
    return label_scope.every_row(ns)


def hand_built(ns):
    return label_scope.LabelScope(targets=(ns,))
"""


def test_the_check_finds_a_plain_filter_and_a_hand_built_scope() -> None:
    """Fails when the check misses a function that takes the plain filter or builds a
    `LabelScope` by hand, or flags one that does neither."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _FIXTURE)
    functions = {fn.name: fn for fn in module.functions}
    assert {name for name, fn in functions.items() if fn.plain} == {"plain_filter"}
    assert {name for name, fn in functions.items() if fn.builds_scope} == {"hand_built"}


def test_the_check_tells_an_unguarded_read_from_a_converted_one() -> None:
    """Fails when the check passes a read of a labelled table that takes no condition
    (named directly, through a constant, through a constant built of calls that each name a
    table, or through a statement builder it hands the plain namespace term), filters by
    the names alone (`key_sql` over a computed `scope`, or a `filled` statement whose only
    place is `/*key*/`), or calls a parameter named as a guarded nested function or method;
    or a converted read that keeps its own namespace term; or fails one that takes the
    condition itself, through a condition builder, a labelled org scope or a nested
    function, or hands it to a statement builder, or keeps a namespace term on a table
    without labels read beside it; or passes a term left in a statement that joins a
    labelled table to one without labels."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _FIXTURE)
    index = label_reads.analyse([module], {"server.fixture:_statement"})
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert set(reads) == {
        "unguarded",
        "through_constant",
        "through_described",
        "converted",
        "names_alone",
        "filled_names_alone",
        "filled",
        "converted_keeping_its_term",
        "converted_beside_a_directory_read",
        "converted_joining_a_directory_read",
        "through_builder",
        "org_wide",
        "org_wide_unlabelled",
        "_statement",
        "through_statement_builder",
        "plain_into_statement_builder",
        "with_nested_condition",
        "calls_its_parameter",
    }
    assert {name for name, fn in reads.items() if not fn.guarded} == {
        "unguarded",
        "through_constant",
        "through_described",
        "names_alone",
        "filled_names_alone",
        "org_wide_unlabelled",
        "_statement",
        "plain_into_statement_builder",
        "calls_its_parameter",
    }
    kept = {name for name, fn in reads.items() if fn.guarded and label_reads.own_term(fn, module)}
    assert kept == {"converted_keeping_its_term", "converted_joining_a_directory_read"}


_LISTED_FIXTURE = """
_DOCUMENTS = "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String}"
_CHUNKS = "SELECT 1 FROM loom.chunks WHERE org = {org:String}"
_STATEMENTS = (_DOCUMENTS, _CHUNKS)
_LISTED = [_CHUNKS]
_BY_KIND: dict[str, str] = {"documents": _DOCUMENTS, "chunks": _CHUNKS}


async def through_a_tuple(ch, org):
    for sql in _STATEMENTS:
        await ch.query_all(sql, {"org": org})


async def through_a_list(ch, org):
    return [await ch.query_all(sql, {"org": org}) for sql in _LISTED]


async def through_a_dict(ch, org, kind):
    return await ch.query_all(_BY_KIND[kind], {"org": org})
"""


def test_the_check_reads_through_a_tuple_or_dict_of_statement_names() -> None:
    """Fails when a read through a module-level tuple, list or dict of statement names is
    not seen as a read of each statement's table, so a read with no condition would
    pass."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _LISTED_FIXTURE)
    index = label_reads.analyse([module])
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert {name: fn.tables for name, fn in reads.items()} == {
        "through_a_tuple": {"documents", "chunks"},
        "through_a_list": {"chunks"},
        "through_a_dict": {"documents", "chunks"},
    }
    assert not any(fn.guarded for fn in reads.values())
