"""What `loom instance export` does with each table that holds an org's rows: a section of
the bundle carries it, the manifest counts its live rows among what the export leaves
behind (`instance_export._LEFT_BEHIND`, and the lists of repositories and sources to
register again), or it is named below with why the export leaves it out. A table judged
by none of these would be dropped silently by every export, so a new one is judged the day
it lands; docs/operations/consolidation.md, "What moves", says the same to the operator.
CH-free."""

from __future__ import annotations

import inspect
import re

from server.cli import instance_export as exp
from server.cli.instance_bundle import SECTIONS
from tests.unit import schema_ddl
from tests.unit._pg_tables import migrated_sql

# The ClickHouse table each section of the bundle reads.
_SECTION_TABLES = {
    "namespaces": "loom.namespaces",
    "grants": "loom.namespace_grants",
    "namespace_types": "loom.namespace_types",
    "namespace_policies": "loom.namespace_policies",
    "namespace_guides": "loom.namespace_guides",
    "entity_decisions": "loom.entity_decisions",
    "sso_links": "loom.sso_links",
    "service_accounts": "loom.service_accounts",
    "bots": "loom.machine_identities",
    "connected_accounts": "loom.connected_accounts",
    "blacklist": "loom.blacklist",
    "memories": "loom.memory",
    "documents": "loom.documents",
    "memory_refusals": "loom.memory_refusals",
    "revoked": "loom.revoked_tokens",
}
# Read with a section: the documents' originals, located through their catalogue.
_READ_WITH = {"loom.document_blobs": "documents"}
# A section that carries no table's rows: each namespace the carried memories' label
# entries and removals name, with its incarnation, which places those entries on import.
_PLACEMENT = frozenset({"labels"})
# Listed in the manifest for their owners to register again (`_left_behind`).
_LISTED = frozenset({"loom.code_repos", "loom.knowledge_sources"})

# The tables that hold an org's rows and that the export leaves out, by why.
_OUTSIDE: dict[str, frozenset[str]] = {
    "search state the target builds again as it embeds and indexes what it holds, a graph "
    "index build's staging partitions among it": frozenset(
        {
            "loom.chunk_ivf",
            "loom.chunk_supersessions",
            "loom.chunk_term_freq",
            "loom.chunk_terms",
            "loom.chunk_vectors",
            "loom.chunk_vectors_staging",
            "loom.chunks",
            "loom.code_hnsw",
            "loom.code_hnsw_staging",
            "loom.conversation_embeddings",
            "loom.conversations_hnsw",
            "loom.conversations_hnsw_staging",
            "loom.entities_hnsw",
            "loom.entities_hnsw_staging",
            "loom.knowledge_catalog_index",
            "loom.memory_doc_stats",
            "loom.memory_embeddings",
            "loom.memory_spelling_freq",
            "loom.memory_term_freq",
            "loom.memory_chunk_vectors",
            "loom.memory_chunk_vectors_staging",
            "loom.memory_vectors",
            "loom.memory_vectors_staging",
            "loom.namespace_calibration_result",
            "loom.other_hnsw",
            "loom.other_hnsw_staging",
            "loom.session_term_freq",
            "loom.tracker_hnsw",
            "loom.tracker_hnsw_staging",
            "loom.vector_centroids",
        }
    ),
    "the entity graph and the alias map, which the target's resolver and projections build "
    "again from the memories it holds; a relation comes back as its writer states it again, "
    "and the manifest counts each by its links to the rows that state it": frozenset(
        {
            "loom.entity_canonical_map",
            "loom.entity_communities",
            "loom.entity_degree",
            "loom.entity_edge_memories",
            "loom.entity_edge_rows",
            "loom.entity_edges",
            "loom.entity_name_keys",
            "loom.entity_triple_memories",
            "loom.entity_triples",
            "loom.entity_vectors",
        }
    ),
    "derived from a document's text, original or source as the target ingests it: its "
    "parses, turns, anchors, facets, mined decisions and uploader, the links its source's "
    "rules assert and both ends of every link, a source's listings and stats, and the "
    "directory groups an org identity source's turns load (the addresses a user erasure "
    "keeps out of the directory are counted)": (
        frozenset(
            {
                "loom.blob_uploads",
                "loom.dataset_rows",
                "loom.decision_proposals",
                "loom.decision_sources",
                "loom.discussion_turns",
                "loom.document_anchors",
                "loom.document_facet_items",
                "loom.document_facets",
                "loom.document_link_targets",
                "loom.document_parses",
                "loom.item_derivations",
                "loom.item_link_ends",
                "loom.knowledge_group_members",
                "loom.knowledge_source_listings",
                "loom.knowledge_source_stats",
                "loom.link_target_checks",
                "loom.org_identity_groups",
            }
        )
    ),
    "rollups of the source's own reads, spend and usage": frozenset(
        {
            "loom.agent_cost_rollup_daily",
            "loom.agent_spend_hourly",
            "loom.memory_exposure_breadth_hourly",
            "loom.memory_reinforcement",
            "loom.memory_usage_totals",
            "loom.subject_last_seen",
        }
    ),
    "the code index and the tracker's items, and the memories' links into them: the target "
    "indexes the repositories the manifest lists again, and reads the items again from the "
    "tracker sources the manifest counts": frozenset(
        {
            "loom.code_answers",
            "loom.code_backport_gaps",
            "loom.code_call_sites_unresolved",
            "loom.code_caller_guards",
            "loom.code_chunks",
            "loom.code_chunks_prefix",
            "loom.code_commit_cache",
            "loom.code_context_packs",
            "loom.code_contract_facets",
            "loom.code_coverage_files",
            "loom.code_doc_stats",
            "loom.code_edges",
            "loom.code_files",
            "loom.code_gh_items",
            "loom.code_hook_events",
            "loom.code_index_state",
            "loom.code_paths_batches",
            "loom.code_paths_parts",
            "loom.code_pr_decision_reads",
            "loom.code_pr_history",
            "loom.code_pr_reviews",
            "loom.code_registrations",
            "loom.code_repair_done",
            "loom.code_review_briefs",
            "loom.code_scip_batches",
            "loom.code_scip_parts",
            "loom.code_search_memo",
            "loom.code_search_outcome",
            "loom.code_search_trace",
            "loom.code_summaries",
            "loom.code_symbol_ids",
            "loom.code_symbol_names",
            "loom.code_symbol_stats",
            "loom.code_symbols",
            "loom.code_term_df",
            "loom.code_term_freq",
            "loom.code_test_facets",
            "loom.code_test_map",
            "loom.code_unit_risk",
            "loom.code_unit_signal",
            "loom.memory_code_link_queue",
            "loom.memory_code_links",
            "loom.memory_event_refs",
            "loom.memory_instruction_refs",
            "loom.qa_fail_hours",
            "loom.qa_item_embeddings",
            "loom.qa_link_candidates",
            "loom.qa_rollup_days",
            "loom.qa_test_daily",
        }
    ),
    "the settings of code-index namespaces, which no bundle carries: the org's repository "
    "groups, a repository's audiences and the watches on its commits' coverage, which the "
    "maintainers set again once the target indexes the repositories": frozenset(
        {"loom.code_coverage_watches", "loom.code_repo_audience", "loom.code_repo_groups"}
    ),
    "a log, trace, audit or telemetry row of the source's own operation, or a record of a "
    "run, pass or result there: the target writes its own": frozenset(
        {
            "loom.agent_events",
            "loom.agent_events_private",
            "loom.agent_turn_usage",
            "loom.audit_log",
            "loom.compliance_exports",
            "loom.consolidation_runs",
            "loom.document_mark_events",
            "loom.events",
            "loom.knowledge_gaps",
            "loom.knowledge_suite_results",
            "loom.memory_copy_rule_runs",
            "loom.memory_drops",
            "loom.memory_exposures",
            "loom.memory_served_daily",
            "loom.memory_usage_events",
            "loom.namespace_finding_counts",
            "loom.namespace_snapshots",
            "loom.policy_decisions",
            "loom.procedure_runs",
            "loom.query_nodes",
            "loom.read_receipts",
            "loom.read_receipts_private",
            "loom.search_misses",
            "loom.search_trace_log",
            "loom.security_canaries",
            "loom.stored_advice",
            "loom.usage_meter",
            "loom.write_trace",
            "loom_telemetry.sli_minute",
        }
    ),
    "the run ledger of the source's agents: each run's state, claims, intents, reads, "
    "checks, the changes it reported and its session's outcome label": frozenset(
        {
            "loom.agent_run_claims",
            "loom.agent_runs",
            "loom.code_run_links",
            "loom.run_checks",
            "loom.run_intents",
            "loom.run_reads",
            "loom.run_state",
            "loom.session_outcomes_by_user",
        }
    ),
    "a lease, claim, cursor, queue, job, cache or change counter of the source's processes, "
    "which the export's procedure stops and lets drain first": frozenset(
        {
            "loom.acl_versions",
            "loom.delete_version_checks",
            "loom.embedding_cache",
            "loom.graph_projections",
            "loom.idempotency",
            "loom.knowledge_ingest_cancels",
            "loom.knowledge_ingestions",
            "loom.knowledge_uploads",
            "loom.live_handles",
            "loom.llm_response_cache",
            "loom.memory_ask_precedents",
            "loom.memory_extraction_queue",
            "loom.memory_projection_failures",
            "loom.memory_suggestion_jobs",
            "loom.memory_webhook_outbox",
            "loom.namespace_write_marks",
            "loom.retention_restamps",
            "loom.task_leases",
            "loom.task_webhook_cursor",
            "loom.upstream_budgets_km",
        }
    ),
    "the earlier versions and history of rows the bundle carries or the manifest counts: on "
    "the target, history starts at the import": frozenset(
        {
            "loom.document_marks",
            "loom.memory_record_versions",
            "loom.memory_versions",
            "loom.session_brief_revisions",
            "loom.shared_versions",
        }
    ),
    "part of rows the manifest counts, which stays behind with them: a record's fields and "
    "conflicts, a schema's fields, a brief's marks, a message's state and thread, a task's "
    "events, a candidate's supporters, a suite's drafts, a skill's reviews of its drafts, "
    "a live source's specs, an inbox's poster policies, the ontology file versions a "
    "vocabulary was applied from, the aliases an entity record or a decision on entity "
    "addresses asserts, and a rejected suggestion the target's pass, which suggests for its "
    "own captures only, never makes again (a document's lookup aliases come back with it)": (
        frozenset(
            {
                "loom.address_alias_owners",
                "loom.address_aliases",
                "loom.conversation_states",
                "loom.conversation_threads",
                "loom.knowledge_suite_drafts",
                "loom.learnings_supporters",
                "loom.live_specs",
                "loom.memory_record_conflicts",
                "loom.memory_record_fields",
                "loom.memory_schema_fields",
                "loom.memory_suggestion_rejections",
                "loom.ontology_files",
                "loom.session_brief_marks",
                "loom.skill_reviews",
                "loom.task_events",
                "loom.task_poster_policies",
            }
        )
    ),
    "the evidence behind memories: links to the evidence the manifest counts, and what a "
    "session capture found in the user's turns": frozenset(
        {
            "loom.memory_belief_sources",
            "loom.memory_chunk_sources",
            "loom.memory_user_corrections",
        }
    ),
    "a knowledge source's own rows, which go with the sources the manifest lists to "
    "register again, and the mirror namespaces they fill": frozenset(
        {
            "loom.knowledge_mirrors",
            "loom.knowledge_schema_checks",
            "loom.knowledge_source_archive_imports",
            "loom.knowledge_source_cards",
            "loom.knowledge_source_changes",
            "loom.knowledge_source_controls",
            "loom.knowledge_source_kept_items",
            "loom.knowledge_source_passes",
            "loom.knowledge_source_push",
            "loom.knowledge_source_rules",
            "loom.knowledge_source_unread",
            "loom.link_audit_labels",
        }
    ),
    "the values a document's screen held out of its text, sealed under the source "
    "deployment's hold key: a carried document keeps its placeholders": frozenset(
        {"loom.knowledge_held_items"}
    ),
    "label sets and removal entries, which the import stores again from the entries and "
    "removals of the memories it carries, and the item sets of per-item labels: the export "
    "leaves every memory whose label carries items behind": frozenset(
        {"loom.label_item_sets", "loom.label_removals", "loom.label_sets"}
    ),
    "a namespace's label settings: a namespace that holds them refuses the export": frozenset(
        {"loom.namespace_label_settings"}
    ),
    "access the target's admins grant again: tokens and registered clients, groups, "
    "collections, open invitations, consents to bots, a person's other addresses and SQL "
    "users": frozenset(
        {
            "loom.collections",
            "loom.delegation_consents",
            "loom.namespace_invites",
            "loom.oauth_state",
            "loom.person_aliases",
            "loom.principal_groups",
            "loom.sql_access",
        }
    ),
    "a decision's review records, each naming its reviewer: a carried decision keeps its "
    "attestation (`verified_by`), which the target folds as its confirmation while it holds "
    "no record (`review_state.adopted`), and the target's people review it again": frozenset(
        {"loom.decision_reviews"}
    ),
    "a namespace's vector index slots: its build state and the requests to rebuild it, "
    "the document postings sweep's state and an org's upgrade marker, which the target "
    "writes as it indexes what it holds, and the method a namespace admin set for a class "
    "and a scope (`knowledge.vector_search_set`) or an upgrade kept a document namespace "
    "on, which stays behind: the target ranks the class by its default method, and by the "
    "scan where that default is `hnsw` or `ivf`, until its admins set one": frozenset(
        {
            "loom.chunk_vector_state",
            "loom.code_vector_state",
            "loom.conversations_vector_state",
            "loom.entities_vector_state",
            "loom.memory_vector_state",
            "loom.other_vector_state",
            "loom.tracker_vector_state",
        }
    ),
    "a deployment decision stratum, which measures the source's decision mining on what the "
    "source holds: its items name documents at the revisions the source pinned and the "
    "decisions it mined from them, its labels are spans of those revisions, and its report "
    "scores the source's miner. The target's measurement owner draws a task of their own": (
        frozenset({"loom.decision_strata"})
    ),
    "what an erasure still owes a namespace: the documents a legal hold keeps waiting, the "
    "removals it deferred, and the copies a person erasure left outside its reach that no "
    "confirmation has judged. The export refuses while one names a namespace it exports "
    "(`instance_export._refuse_owed_deletions`); a finished or judged one is the source's "
    "record": (
        frozenset(
            {"loom.document_removals", "loom.erasure_hold_waits", "loom.speaker_outside_rows"}
        )
    ),
    "the source deployment's own record of an org: its directory row and the admins an "
    "owner claim made there, which the target org keeps for itself, and its erasures, "
    "deletions, transfers and canary": frozenset(
        {
            "loom.analysis_canary",
            "loom.erasure_requests",
            "loom.erasure_reversals",
            "loom.governance_outbox",
            "loom.instance_transfer_orgs",
            "loom.namespace_incarnations",
            "loom.org_admins",
            "loom.org_deletions",
            "loom.org_directory",
            "loom.speaker_erasure_items",
        }
    ),
    "what a person last saw and set in the source's dashboard": frozenset(
        {"loom.namespace_visits", "loom.user_state"}
    ),
}


def _org_tables() -> set[str]:
    """Every ClickHouse table of the schema with an `org` column."""
    names = {f"loom.{t}" for t in schema_ddl.tables()}
    names |= set(
        re.findall(
            r"^CREATE TABLE IF NOT EXISTS (loom_telemetry\.\w+)", schema_ddl.schema_text(), re.M
        )
    )
    return {n for n in names if "org" in schema_ddl.columns(n)}


def _counted() -> set[str]:
    """The tables the manifest counts the live rows of, or lists."""
    named = [t for _, t, _ in exp._LEFT_BEHIND] + [exp._SKILL_ACTS]
    return {re.search(r"loom\.\w+", t).group(0) for t in named} | _LISTED  # type: ignore[union-attr]


def _carried() -> set[str]:
    return set(_SECTION_TABLES.values()) | set(_READ_WITH)


def test_every_section_names_the_table_it_reads() -> None:
    assert set(_SECTION_TABLES) | _PLACEMENT == SECTIONS
    assert not set(_SECTION_TABLES) & _PLACEMENT
    assert set(_READ_WITH.values()) <= SECTIONS
    # Catches a misspelt or stale entry: the module names each section's table somewhere.
    source = inspect.getsource(exp)
    unread = [t for t in _SECTION_TABLES.values() if not re.search(rf"{re.escape(t)}\b", source)]
    assert not unread, unread


def test_every_table_holding_an_orgs_rows_is_carried_counted_or_left_out_for_a_reason() -> None:
    tables = _org_tables()
    assert len(tables) >= 250, len(tables)  # the schema parsed
    outside = set().union(*_OUTSIDE.values())
    unjudged = sorted(tables - _carried() - _counted() - outside)
    assert not unjudged, (
        "tables holding an org's rows that no bundle section carries, no count of "
        "instance_export._LEFT_BEHIND names and _OUTSIDE gives no reason for: an export "
        f"drops their rows silently. Count each, carry it, or say why it is left out: {unjudged}"
    )


def test_each_table_has_one_class_and_exists() -> None:
    tables = _org_tables()
    # The documents an end user wrote, or a source writes again, are counted; the rest move.
    assert _carried() & _counted() == {"loom.documents"}
    classes = [_carried() | _counted(), *_OUTSIDE.values()]
    named = set().union(*classes)
    assert sum(len(c) for c in classes) == len(named), "a table has two classes"
    # Each holds an org's rows, but the revocations, which carry no org.
    assert named - tables == {"loom.revoked_tokens"}, named - tables
    for reason in _OUTSIDE:
        assert len(reason) >= 40, reason


# Under the Postgres authority: the Postgres tables the export reads, the sections' and
# the registries `_left_behind` lists, and the originals' catalogue it locates them in.
_PG_READ = frozenset(
    {
        "loom.code_repos",
        "loom.document_catalog",
        "loom.knowledge_sources",
        "loom.machine_identities",
        "loom.memory_current",
        "loom.memory_refusals",
        "loom.namespace_grants",
        "loom.namespace_types",
        "loom.namespaces",
        "loom.scim_users",
        "loom.service_accounts",
        "loom.sso_links",
    }
)
# The Postgres tables that hold the rows of a ClickHouse table judged above under another
# name; one of the same name holds that table's rows. Either takes its twin's class.
_PG_TWINS = {
    "loom.context_offloads": "loom.context_blobs",
    "loom.document_uploaders": "loom.blob_uploads",
    "loom.erasure_ledger": "loom.erasure_requests",
    "loom.knowledge_datasets": "loom.datasets",
    "loom.knowledge_heads": "loom.documents",
    "loom.knowledge_jobs": "loom.knowledge_ingestions",
    "loom.knowledge_published": "loom.documents",
    "loom.learning_candidates": "loom.learnings_queue",
    "loom.learning_supporters": "loom.learnings_supporters",
    "loom.namespace_calibration": "loom.namespace_calibration_result",
    "loom.principal_group_members": "loom.principal_groups",
    "loom.record_fields": "loom.memory_record_fields",
    "loom.record_schemas": "loom.memory_schemas",
    "loom.records": "loom.memory_records",
    "loom.run_claims": "loom.agent_run_claims",
    "loom.run_read_items": "loom.run_reads",
    "loom.shared_current": "loom.shared",
    "loom.suite_drafts": "loom.knowledge_suite_drafts",
    "loom.suite_result_sets": "loom.knowledge_suite_results",
    "loom.suite_revisions": "loom.knowledge_suites",
    "loom.upstream_budgets": "loom.upstream_budgets_km",
}
# The twins of a ClickHouse table the export counts or carries whose rows it reads from
# ClickHouse under the Postgres authority too, each with why ClickHouse holds them: the
# others are counted in Postgres (`_PG_LEFT_BEHIND`).
_PROJECTED = {
    "loom.knowledge_datasets": "each catalogue row reaches loom.datasets after its commit, a "
    "failed projection with the next write, and a read takes the rows only ClickHouse holds",
    "loom.knowledge_heads": "the export reads the documents from their ClickHouse projection "
    "and refuses while a selected namespace's publications are owed",
    "loom.knowledge_published": "a published version's text, kept for the restore horizon, "
    "is written as its publication settles, and the export reads the documents from their "
    "ClickHouse projection, refusing while a selected namespace's publications are owed",
    "loom.legal_holds": "every read of a hold reads ClickHouse; Postgres keeps a record of "
    "each to bring a restored store up to the other",
    "loom.records": "each commit's rows reach loom.memory_records through its record.publish "
    "job, and a record with no key or a superseded version lives there alone",
}
# The Postgres tables with no ClickHouse twin that the export leaves out, by why.
_PG_OUTSIDE: dict[str, frozenset[str]] = {
    "the authority's bookkeeping of what it owes ClickHouse and in what order: deliveries, "
    "outboxes, the journal, sends, stages, marks, generations, counters, jobs and cursors": (
        frozenset(
            {
                "loom.audit_outbox",
                "loom.budget_warning_claims",
                "loom.cache_generations",
                "loom.code_repos_changes",
                "loom.content_deliveries",
                "loom.conversation_marks",
                "loom.cursor_entries",
                "loom.cursors",
                "loom.graph_inflight",
                "loom.graph_writes",
                "loom.idempotency_fences",
                "loom.job_headers",
                "loom.job_memories",
                "loom.job_part_hashes",
                "loom.job_users",
                "loom.jobs",
                "loom.knowledge_deliveries",
                "loom.memory_deliveries",
                "loom.memory_journal",
                "loom.memory_journal_floor",
                "loom.memory_unconfirmed",
                "loom.memory_usage_counters",
                "loom.memory_vector_stage",
                "loom.mirror_deliveries",
                "loom.org_scan_slots",
                "loom.org_usage_counts",
                "loom.scope_generations",
                "loom.suite_sends",
                "loom.summary_deliveries",
                "loom.task_counts",
                "loom.task_outbox",
            }
        )
    ),
    "the keys the source deployment seals content and answers under: the target seals what "
    "it writes under its own": frozenset(
        {
            "loom.answer_keys",
            "loom.content_key_retirements",
            "loom.content_key_wraps",
            "loom.content_keys",
        }
    ),
    "the source deployment's own record of an org: its cell row, sign-in connections, SCIM "
    "tokens and token issuers, which the target org keeps for itself, its authority "
    "migration and the evidence of its erasures": frozenset(
        {
            "loom.authority_mover_scopes",
            "loom.erased_documents",
            "loom.erased_memories",
            "loom.erased_messages",
            "loom.org_oidc_connections",
            "loom.org_scim_tokens",
            "loom.org_token_issuers",
            "loom.orgs",
            "loom.tenancy",
        }
    ),
    "the redactions of history reads: on the target, history starts at the import": frozenset(
        {"loom.memory_redactions"}
    ),
    "the source worker's accounts, enrollments and approvals, which hold upstream "
    "credentials: the target's admins enroll a worker again": frozenset(
        {
            "loom.mcp_worker_accounts",
            "loom.mcp_worker_approvals",
            "loom.mcp_worker_enrollment_challenges",
            "loom.mcp_worker_source_readers",
        }
    ),
    "a knowledge source's retirement queue and exclusion lists, which go with the sources "
    "the manifest lists to register again": frozenset(
        {"loom.knowledge_source_exclusions", "loom.knowledge_source_retirements"}
    ),
    "a shared head's sources, which stay behind with the heads the manifest counts": (
        frozenset({"loom.shared_sources"})
    ),
    "the source's content directory, the ids and shards that place the org's namespaces "
    "there: the target places each namespace the import creates as it places any new one": (
        frozenset({"loom.content_namespaces", "loom.content_orgs", "loom.content_shards"})
    ),
}


def _pg_org_tables() -> set[str]:
    """Every Postgres table of the migrations with an `org` column."""
    return {
        name
        for name, body in re.findall(
            r"CREATE (?:UNLOGGED )?TABLE IF NOT EXISTS (loom\.\w+) \((.*?)\n\)[^;\n]*;",
            migrated_sql(),
            re.S,
        )
        if re.search(r"^\s*org ", body, re.M)
    }


def _left_behind_table(kind: str) -> str:
    (table,) = [t for k, t, _ in exp._LEFT_BEHIND if k == kind]
    return re.search(r"loom\.\w+", table).group(0)  # type: ignore[union-attr]


def test_every_postgres_table_holding_an_orgs_rows_is_read_counted_twinned_or_left_out() -> None:
    tables = _pg_org_tables()
    assert len(tables) >= 100, len(tables)  # the migrations parsed
    counted_in_pg = set(exp._PG_LEFT_BEHIND.values())
    outside = set().union(*_OUTSIDE.values())
    moved_or_counted = _carried() | _counted()
    unjudged = []
    for t in sorted(tables - _PG_READ - counted_in_pg - set().union(*_PG_OUTSIDE.values())):
        twin = _PG_TWINS.get(t, t)
        if twin in outside or (twin in moved_or_counted and t in _PROJECTED):
            continue
        unjudged.append(f"{t} (twin {twin})" if twin in moved_or_counted else t)
    assert not unjudged, (
        "Postgres tables holding an org's rows that the export neither reads nor counts "
        "under the Postgres authority: a twin of a table it counts from ClickHouse is "
        "counted in Postgres (instance_export._PG_LEFT_BEHIND) or named in _PROJECTED with "
        f"why ClickHouse's copy holds its rows; any other gets a reason: {unjudged}"
    )


def test_each_postgres_table_has_one_class_and_exists() -> None:
    tables = _pg_org_tables()
    classes = [_PG_READ, set(exp._PG_LEFT_BEHIND.values()), *_PG_OUTSIDE.values()]
    named = set().union(*classes)
    assert sum(len(c) for c in classes) == len(named), "a table has two classes"
    assert named <= tables, named - tables
    assert set(_PG_TWINS) <= tables and set(_PROJECTED) <= tables
    assert not set(_PG_TWINS) & named - set(exp._PG_LEFT_BEHIND.values())
    assert not set(_PROJECTED) & named
    for reason in [*_PG_OUTSIDE, *_PROJECTED.values()]:
        assert len(reason) >= 40, reason


def test_each_kind_counted_in_postgres_is_counted_from_its_twin() -> None:
    """A kind `_left_behind` counts in Postgres under that authority counts the twin of the
    ClickHouse table it counts otherwise."""
    for kind, table in exp._PG_LEFT_BEHIND.items():
        assert _PG_TWINS.get(table, table) == _left_behind_table(kind), kind
