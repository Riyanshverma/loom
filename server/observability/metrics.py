"""Domain metrics for Loom — retrieval quality and system state.

`otel.py` owns the OTel plumbing (providers, exporters, the per-op
`loom.requests` / `loom.request.duration` pair). This module owns the metrics
that describe *whether Loom is doing its job*, which is a different question
from whether requests are fast.

Rate, latency and errors per operation say nothing about whether retrieval
found anything, what it cost, or whether the background planes keep up: a
search that returns confidently wrong results in 40ms looks perfect on an HTTP
dashboard.

Two design rules, both load-bearing:

1. **Cardinality discipline.** Attributes are drawn only from a closed set:
   operation and bounded enums (plane names, abstain reasons, outcomes). Never
   a namespace, org, trust, consumer, process id, `memory_key`, `user_id`,
   `session_id`, query text or any other id: a deployment holds millions of
   namespaces, and each would mint series until the per-instrument limit folds
   every later tenant into the overflow series. Per-tenant figures are read
   from the ledger with org and namespace fixed. A value a caller can choose
   goes through a bounding helper (`_short_label`, `messages_bucket`) first.

2. **State goes in observable gauges, not counters.** Backlogs, breaker state
   and row counts are *levels*, not events. OTel observable gauges invoke a
   callback at export time, so they cost nothing on the request path — but the
   export interval is 3s and the export timeout is 2.5s, so any callback that
   touches ClickHouse MUST be cached AND must never produce inline (see
   `metrics_gauges._TTLCache`). An uncached CH query here would mean 20 extra
   queries a minute forever; a blocking one means a `MetricsTimeoutError` and a
   dropped export cycle every time the cache refreshes. The gauges live in
   `metrics_gauges`; this module holds the event instruments.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from itertools import product
from typing import Any, Final, Literal, get_args

from server.core.diagnostics import public_only
from server.core.read_envelope import (
    RERANK_CALL_SKIPS,
    Coverage,
    LegCoverage,
    NoteReason,
    selected_legs,
)
from server.observability import label_cap
from server.observability.token_estimate import estimate_value
from server.settings import rerank_endpoint_map
from server.settings import settings as _settings

log = logging.getLogger(__name__)

# Instruments; None until `init_domain_metrics()` runs (or if OTel is off).
_search_results: Any = None
_search_top_similarity: Any = None
_search_confidence: Any = None
_search_judged_relevance: Any = None
_search_judge_verdict: Any = None
_search_abstain: Any = None
_search_plane_hits: Any = None
_search_assist: Any = None
_search_session_truncated: Any = None
_search_session_hits: Any = None
_search_coverage_incomplete: Any = None
_reply_cut: Any = None
_search_collapsed: Any = None
_memory_writes: Any = None
_paid_errors: Any = None
_meter_lost: Any = None
_meter_unattributed: Any = None
_meter_unmetered: Any = None
_org_usage_drift: Any = None
_org_usage_timeouts: Any = None
_process_refusals: Any = None
_egress_refused: Any = None
_memory_build_tokens: Any = None
_memory_extraction_yield: Any = None
_extract_cost_per_row: Any = None
_memory_drops: Any = None
_memory_protected: Any = None
_links_refused: Any = None
_vocabulary_reads: Any = None
_links_derived_evaluations: Any = None
_findings: Any = None
_links_written: Any = None
_links_deferred: Any = None
_link_read_seconds: Any = None
_link_read_cuts: Any = None
_links_unresolved: Any = None
_link_target_checks: Any = None
_extractor_matches: Any = None
_entity_resolutions: Any = None
_entity_suggestions: Any = None
_label_summary_repaired: Any = None
_entity_fetches: Any = None
_instruction_plans: Any = None
_suggestion_events: dict[str, Any] = {}
_anchoring: Any = None
_anchoring_ms: Any = None
_anchoring_rows: Any = None
_anchor_marks_raised: Any = None
_anchor_marks_cleared: Any = None
_hidden_marked: Any = None
_secrets: Any = None
_unfurl_links: Any = None
_hidden_reads: Any = None
_hidden_spans_stale: Any = None
_person_only_refusals: Any = None
_mail_mailboxes_refused: Any = None
_hidden_recheck: Any = None
_stt_jobs: Any = None
_stt_audio_seconds: Any = None
_document_purge: Any = None
_rolling_documents: Any = None
_unshare_bound_missed: Any = None
_ontology_refs_owed: Any = None
_ontology_lease_wait: Any = None
_ontology_apply_terms_written: Any = None
_ontology_notes: Any = None
_ontology_fold: Any = None
_governance_removed: Any = None
_governance_deferred: Any = None
_archive_messages: Any = None
_archive_documents: Any = None
_archive_jobs: Any = None
_archive_job_seconds: Any = None
_store_check_checked: Any = None
_access_withheld: Any = None
_access_stale_sources: Any = None
_access_group_cap: Any = None
_identity_turns: Any = None
_org_identity_stale: Any = None
_catalog_lint_findings: Any = None
_catalog_requests: Any = None
_source_pass_records: Any = None
_source_hint_events: Any = None
_source_hint_turns: Any = None
_source_unread_items: Any = None
_source_qualification: Any = None
_source_clock_lag: Any = None
_mode_advice: Any = None
_source_fields_dropped: Any = None
_source_redactions: Any = None
_source_profile_refused: Any = None
_revalidation: Any = None
_change_requests_written: Any = None
_board_items: Any = None
_decision_cascade: Any = None
_decision_lineage: Any = None
_turn_map_writes: Any = None
_person_identified: Any = None
_person_address: Any = None
_enumeration_shaped: Any = None
_attribute_tagged: Any = None
_graph_support_rereads: Any = None
_names_replaced_cut: Any = None
_oriented_reads: Any = None
_type_filter_reads: Any = None
_policy_decisions: Any = None
_procedure_runs: Any = None
_procedure_evolve: Any = None
_run_progress_parts: Any = None
_run_active_rows: Any = None
_run_intent_overlaps: Any = None
_run_links_resolved: Any = None
_code_why_verdicts: Any = None
_question_events: Any = None
_run_label_refusals: Any = None
_run_reads_incomplete: Any = None
_run_reads_recorded: Any = None
_run_reads_label_fallback: Any = None
_write_derivation_missing: Any = None
_write_label_declared_empty: Any = None
_labels_derivation_skipped: Any = None
_labels_per_item_checks: Any = None
_labels_per_item_check_capped: Any = None
_write_token_run_excluded: Any = None
_write_derivation_declared_complete: Any = None
_op_cost: Any = None
_op_tokens: Any = None
_llm_fallback: Any = None
_provider_retries: Any = None
_tracker_sections: Any = None
_tracker_section_ms: Any = None
_tracker_not_provided: Any = None
_tracker_edges_dropped: Any = None
_facet_query_ms: Any = None
_llm_response_cache: Any = None
_worker_passes: Any = None
_worker_pass_duration: Any = None
_audit_windows_unsigned: Any = None
_audit_notes_unchecked: Any = None
_audit_receipts_sealed: Any = None
_compliance_exports: Any = None
_security_canary_checks: Any = None
_outbound_screen_verdicts: Any = None
_outbound_screen_unavailable: Any = None
_compliance_export_bytes: Any = None
_compliance_export_duration: Any = None
_auth_refusals: Any = None
_assistant_refusals: Any = None
_assistant_cost_status: Any = None
_assistant_first_step: Any = None
_assistant_turn_key_unchecked: Any = None
_assistant_duplicate_turns: Any = None
_assistant_wrap_ups: Any = None
_assistant_recoverable: Any = None
_answer_record_failures: Any = None
_answer_support: Any = None
_answer_feedback: Any = None
_assistant_charts_dropped: Any = None
_assistant_sink_withheld: Any = None
_answer_judgments: Any = None
_quote_checks: Any = None
_agents_provisioned: Any = None
_delegation: Any = None
_security_events: Any = None
_read_audience: Any = None
_members_in: Any = None
_code_audience_config: Any = None
_masked_values: Any = None
_orgs_signed_up: Any = None
_jit_orgs_created: Any = None
_identity_index_skips: Any = None
_budget_backoff_served: Any = None
_budget_unverified: Any = None
_embed_inputs_cut: Any = None
_embed_inputs_refused: Any = None
_embed_reuse: Any = None
_embed_calls_saved: Any = None
_listing_tokens: Any = None
_knowledge_windows: Any = None
_mining_held: Any = None
_tier_held: Any = None
_live_legs: Any = None
_live_leg_duration: Any = None
_live_breaker_transitions: Any = None
_live_cache: Any = None
_live_check_failures: Any = None
_live_handle_refusals: Any = None
_live_registrations_unsafe: Any = None
_live_registrations_tier_held: Any = None
_live_owner_notices: Any = None
_live_proven: Any = None
_live_verifies: Any = None
_fetch_fresh: Any = None
_live_cancels: Any = None
_upstream_draws: Any = None
_upstream_throttles: Any = None
_upstream_headers_unparsed: Any = None

# The buckets of `loom.mcp.listing_tokens`, from 1,000 to 80,000 tokens: a curated roster
# lists a few thousand, the whole surface tens of thousands.
_LISTING_TOKEN_BOUNDS = tuple(1000.0 * k for k in (1, 2, 3, 4, 6, 8, 10, 15, 20, 30, 40, 60, 80))
# The buckets of `loom.live.leg_duration`, from 50 ms to the longest live deadline.
_LIVE_LEG_BOUNDS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 600.0)
# The buckets of `loom.ontology.lease_wait`, from 10 ms to a register's 5 s wait and an
# ontology file apply's 10 s (`ontology_lease`).
_LEASE_WAIT_BOUNDS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)
# A clock's lag from a quarter hour to a week, in seconds: its bounds sit between an hour and
# a few days.
_CLOCK_LAG_BOUNDS = (
    900.0,
    1800.0,
    3600.0,
    7200.0,
    14400.0,
    43200.0,
    86400.0,
    172800.0,
    259200.0,
    604800.0,
)

_initialized = False

# Planes whose `distance` is a genuine vector cosine. Everything else stores a
# synthesized value: "record" holds 1 - lexical_rank_score, and
# "computed"/"derived"/"scalar" evidence rows hardcode distance=0.0. Only these
# may feed a similarity metric — see record_search_quality.
# Ops whose response this module describes. An explicit set, not duck typing:
# keying on `results` alone would also match memory.get_many (a dict),
# memory.related and knowledge.search, padding the abstain-rate denominator, and
# requiring `retrieval_risk` would drop memory.search_trace, which has no such
# field. `test_every_search_op_is_covered_by_the_shape_gate` fails if a new op
# grows a retrieval envelope without being added here.
# code.search deliberately mirrors memory.search's abstain wire fields so
# this same pipeline covers it (span attrs, Langfuse scores, abstain
# metrics). Its hits carry no cosine `distance`, so the quality histograms
# skip them harmlessly.
_SEARCH_OPS: frozenset[str] = frozenset(
    {"memory.search", "memory.search_trace", "memory.ask", "code.search", "knowledge.search"}
)

# Hit `source` values whose `distance` is a genuine cosine (knowledge hits
# mark themselves "knowledge"; their distance is the vector leg's cosine even
# in hybrid mode, where `score` is the fused rank).
_COSINE_PLANES: frozenset[str] = frozenset(
    {"fact", "chunk", "summary", "entity_summary", "observation", "anchor", "knowledge"}
)


def _short_label(value: str | None) -> str:
    """A worker name, or a namespace handed to a trace score: '-' when empty, cut at
    64 characters."""
    if not value:
        return "-"
    text = str(value)
    return text if len(text) <= 64 else text[:64]


def init_domain_metrics(meter: Any) -> None:
    """Create the domain instruments on an existing meter.

    Called from `otel.py` once the MeterProvider exists. Safe to call twice.
    """
    global _initialized
    if _initialized:
        return
    try:
        _init_search_instruments(meter)
        _init_memory_instruments(meter)
        _init_label_instruments(meter)
        _init_link_check_instruments(meter)
        _init_finding_instruments(meter)
        _init_document_instruments(meter)
        _init_entity_instruments(meter)
        _init_ontology_instruments(meter)
        _init_ontology_write_instruments(meter)
        _init_lineage_instruments(meter)
        _init_procedure_instruments(meter)
        _init_run_instruments(meter)
        _init_build_cost_instruments(meter)
        _init_cost_instruments(meter)
        _init_tracker_check_instruments(meter)
        _init_embed_input_instruments(meter)
        _init_embed_reuse_instruments(meter)
        _init_worker_instruments(meter)
        _init_audit_instruments(meter)
        _init_auth_instruments(meter)
        _init_code_audience_instruments(meter)
        _init_egress_instruments(meter)
        _init_assistant_instruments(meter)
        _init_usage_meter_instruments(meter)
        _init_org_usage_instruments(meter)
        _init_org_delete_instruments(meter)
        _init_org_identity_instruments(meter)
        _init_task_instruments(meter)
        _init_read_batch_instruments(meter)
        _init_rerank_instruments(meter)
        _init_read_receipt_instruments(meter)
        _init_live_instruments(meter)
        _init_field_class_instruments(meter)
        _init_upstream_budget_instruments(meter)
        from server.observability import inflight, pg_pipeline, roots

        pg_pipeline.register(meter)
        roots.register(meter)
        inflight.register(meter)
        _initialized = True
        log.info("loom domain metrics initialized")
    except Exception as e:  # noqa: BLE001 — metrics init must not stop startup
        log.warning("domain metrics init failed: %s", e)


def _init_search_instruments(meter: Any) -> None:
    """The retrieval-quality instruments."""
    global _search_results, _search_top_similarity, _search_confidence
    global _search_judged_relevance, _search_judge_verdict, _search_abstain
    global _search_plane_hits, _search_assist, _search_session_truncated, _search_session_hits
    global _search_coverage_incomplete, _reply_cut, _search_collapsed
    # --- Retrieval quality -------------------------------------------
    # The core question: did the search find anything, and did it know
    # how sure it was?
    _search_results = meter.create_histogram(
        name="loom.search.results",
        description="Number of results returned per search",
        unit="1",
    )
    # The single most diagnostic retrieval signal. A drifting top
    # similarity means the corpus, the embedder or the query mix changed
    # — visible here long before users report bad answers.
    _search_top_similarity = meter.create_histogram(
        name="loom.search.top_similarity",
        description="Cosine similarity of the best hit (1.0 - distance)",
        unit="1",
    )
    _search_confidence = meter.create_histogram(
        name="loom.search.confidence",
        description="Loom's own retrieval_confidence for the response",
        unit="1",
    )
    # The INDEPENDENT quality axis. `confidence` and `top_similarity` above
    # are loom grading itself against its own embedder's distance
    # distribution; this comes from a judge that shares none of that state, so
    # the two can disagree — and the disagreement is the signal.
    #
    # Emitted as a metric, not only as a Langfuse score, for two reasons: the
    # alert that pages on quality collapse should not depend on a third party
    # being up, and it belongs beside the self-graded series it is meant to be
    # compared against.
    _search_judged_relevance = meter.create_histogram(
        name="loom.search.judged_relevance",
        description="Independent LLM judge's relevance rating for a sampled search",
        unit="1",
    )
    _search_judge_verdict = meter.create_counter(
        name="loom.search.judge_verdict",
        description="Judge verdicts on sampled searches, by category",
        unit="1",
    )
    # Abstention is a feature, not an error — but a rising abstain rate is
    # the earliest signal that retrieval has stopped working.
    _search_abstain = meter.create_counter(
        name="loom.search.abstain",
        description="Searches that abstained, by reason",
        unit="1",
    )
    # Which retrieval plane actually produced the winning hits. Tells you
    # which legs earn their latency: if the chunk plane never wins, it is
    # costing you a round-trip for nothing.
    _search_plane_hits = meter.create_counter(
        name="loom.search.plane_hits",
        description="Hits contributed per retrieval plane/source",
        unit="1",
    )
    # Optional LLM assists (rerank / HyDE / iterative judge) each add 1-3s.
    # Counting them separates "search is slow" from "search needed help".
    _search_assist = meter.create_counter(
        name="loom.search.assist",
        description="Optional retrieval assists engaged, by kind",
        unit="1",
    )
    # A session search whose words matched more turns than it scores: only the newest
    # months were ranked. A rising count says the cap is too low for the corpus.
    _search_session_truncated = meter.create_counter(
        name="loom.search.session_truncated",
        description="Session searches that scored only the newest months, by source",
        unit="1",
    )
    # Which source and which ranking serve session search's hits: how often the words
    # leg finds a turn the meaning leg does not.
    _search_session_hits = meter.create_counter(
        name="loom.search.session_hits",
        description="Session search hits served, by source and match",
        unit="1",
    )
    # A search answer whose coverage is not complete, once per reason: a leg not fully
    # searched, a source not current or copies withheld. Tells which part of the data
    # plane leaves answers short.
    _search_coverage_incomplete = meter.create_counter(
        name="loom.search.coverage_incomplete",
        description="Search answers whose coverage is incomplete, by operation and reason",
        unit="1",
    )
    # A read reply cut to its reply budget: which kind of reply and whether the caller's
    # budget or the transport's ceiling cut it.
    _reply_cut = meter.create_counter(
        name="loom.reply.cut",
        description="Read replies cut to their reply budget, by reply shape and reason",
        unit="1",
    )
    # Document hits folded into a hit an answer serves: a copy of the same passage, or
    # under `collapse_documents` another passage of the same document. Tells how much of
    # a page copies would otherwise fill.
    _search_collapsed = meter.create_counter(
        name="loom.search.collapsed_total",
        description="Document hits folded into another hit, by reason",
        unit="1",
    )


def _init_memory_instruments(meter: Any) -> None:
    """The memory lifecycle instruments."""
    global _paid_errors, _memory_writes, _policy_decisions, _memory_drops
    global _enumeration_shaped, _attribute_tagged, _graph_support_rereads, _instruction_plans
    global _names_replaced_cut, _oriented_reads
    global _suggestion_events, _links_refused, _vocabulary_reads, _links_written
    global _links_deferred, _link_read_seconds, _link_read_cuts
    global _extractor_matches, _memory_protected, _links_derived_evaluations
    # --- Memory lifecycle --------------------------------------------
    # Belief revision outcomes. `outcome` is a closed enum, so this stays
    # low-cardinality while answering "are writes being merged, flagged as
    # conflicts, or rejected outright?"
    # A request that ran the model (or the embedder) and then
    # failed is money spent for nothing; the ledger row has the cost and
    # the error code, this counter puts them on the same panel as latency.
    _paid_errors = meter.create_counter(
        name="loom.ops.paid_errors",
        description="Failed requests that had already incurred upstream cost",
        unit="1",
    )
    _memory_writes = meter.create_counter(
        name="loom.memory.writes",
        description=(
            "Memory write outcomes (created/updated/merged/duplicate/"
            "conflicted/rejected/blacklisted/too_large/precondition_failed/"
            "protected/error/unchanged)"
        ),
        unit="1",
    )

    # Ingest drop ledger (memory/app/drops.py). `stage` and `reason` are
    # bounded by convention (they also land in LowCardinality columns);
    # the free-text `item` never becomes a label.
    # History-policy gate verdicts (identity/app/policy_gate.py): mode × decision
    # × errored. In shadow mode `deny` counts what enforce WOULD block.
    _policy_decisions = meter.create_counter(
        name="loom.policy.decisions",
        description="History-policy gate decisions by mode, decision and errored",
        unit="1",
    )

    _memory_drops = meter.create_counter(
        name="loom.memory.drops",
        description=(
            "Items the memory ingest pipeline dropped, truncated or gave "
            "up on, by stage and reason (mirrors loom.memory_drops)"
        ),
        unit="1",
    )

    _memory_protected = meter.create_counter(
        name="loom.memory.protected",
        description=(
            "Changes of a memory a person pinned or verified that a namespace's protection "
            "kept out, by op, action and outcome: refused or skipped (a bulk op or a worker "
            "left the row and went on)"
        ),
        unit="1",
    )

    # Links refused at write; `reason` is a closed enum (`self_link`, the relation
    # registry's `relation_unknown`, `relation_retired`, `endpoint_type`,
    # `derived_relation` and `relation_reserved` (written only by decision lineage), and
    # `source_unknown`: a mirrored copy no registered source names, not derived).
    _links_refused = meter.create_counter(
        name="loom.links.refused",
        description="Links refused at write, by reason",
        unit="1",
    )
    # A links read of `knowledge.get`, by depth, and the walk of one derived rule, by its
    # path's length and its name (capped per process, `label_cap`; '' for a plain read).
    _link_read_seconds = meter.create_histogram(
        name="loom.links.read",
        description="Seconds one links read or derived rule walk took, by depth and rule",
        unit="s",
    )
    # Derived rule walks by outcome, a closed set: `ok`, `cut` (the node or seed bound
    # stopped it; a hub left out alone counts as `ok`) and `relation_retired` (a relation
    # of its path is not accepted).
    _links_derived_evaluations = meter.create_counter(
        name="loom.links.derived_evaluations",
        description="Derived rule walks of a links read, by outcome",
        unit="1",
    )
    # Links reads cut short, once a read by `reason`: limit (a node's `limit`, or past an
    # item's sorted block), hub (a node not walked through), nodes (the node cap), or
    # reply_budget or transport_ceiling (the graph past what the reply budget leaves, by
    # what set the budget).
    _link_read_cuts = meter.create_counter(
        name="loom.links.read_cuts",
        description="Links reads cut short, by reason",
        unit="1",
    )

    # Link rows an owner's write stored, by relation (a seed relation's name, `other` for
    # a namespace's own) and authority; and the document waves whose links were deferred.
    _links_written = meter.create_counter(
        name="loom.links.written",
        description="Link rows owners' writes stored, by relation and authority",
        unit="1",
    )
    _links_deferred = meter.create_counter(
        name="loom.links.derive_deferred",
        description="Documents and copies whose links, aliases and record were deferred",
        unit="1",
    )
    # Reference extractor matches in a derive, by `origin` (`default`, `deployment`) and
    # `outcome`, closed enums: `matched`, the reason a match or output was not asserted,
    # or `extractor_unloadable` for a stored extractor this build cannot load.
    _extractor_matches = meter.create_counter(
        name="loom.extractor.matches",
        description="Reference extractor matches in derives, by origin and outcome",
        unit="1",
    )

    # Team vocabulary reads by `read` (the presence read or the build) and `result`: hit
    # (answered from this process's cache), miss (read now), failed (serves no vocabulary
    # for 10 s and is noted on no pack of a namespace without it) or stale (a build not
    # kept because a register of its namespace moved its generation meanwhile).
    _vocabulary_reads = meter.create_counter(
        name="loom.vocabulary.reads",
        description="Team vocabulary presence reads and builds, by read and result",
        unit="1",
    )

    _enumeration_shaped = meter.create_counter(
        name="loom.memory.search.enumeration_shaped",
        description=(
            "memory.search queries shaped like a memory-extraction locator "
            "(asks for the stored records as a class); "
            "a signal, not a refusal"
        ),
        unit="1",
    )

    _attribute_tagged = meter.create_counter(
        name="loom.memory.attribute_tagged",
        description=(
            "Memory rows labelled attribute:<class> at write time — the value "
            "mentions a protected attribute or a proxy"
        ),
        unit="1",
    )

    # A walk, a path, a list of relations, a read of neighbours and the entity test of a
    # summary or an outline test live support for the facts the read can keep; where the
    # strongest of them lost their rows the read is made again over more candidates.
    _graph_support_rereads = meter.create_counter(
        name="loom.memory.graph.support_rereads",
        description=(
            "Hops of facts.traverse, frontiers of facts.path, pages of facts.list, "
            "neighbour reads of facts.related and entity tests of namespace.summary and "
            "memory.outline read a second time under the support test, by operation"
        ),
        unit="1",
    )

    # A namespace with more replaced decisions than one list holds: the oldest mark no
    # memory that names what they were about.
    _names_replaced_cut = meter.create_counter(
        name="loom.memory.names_replaced.cut",
        description=(
            "Lists of a namespace's replaced decisions that left the oldest out at a cap, "
            "one a refresh"
        ),
        unit="1",
    )

    # A facts.list asked for a registered relation with aliases or an inverse reads every
    # stored spelling in one statement, in the orientation asked.
    _oriented_reads = meter.create_counter(
        name="loom.ontology.oriented_reads",
        description=(
            "facts.list reads of a registered relation over its aliases' and inverse's "
            "facts, in the orientation asked"
        ),
        unit="1",
    )

    # How often a plan for a repository's instruction file adds a rule, only edits the
    # file, counts for the offer, or answers empty and why.
    _instruction_plans = meter.create_counter(
        name="loom.memory.instruction_plans",
        description=(
            "memory.instructions_plan answers by outcome: added, changed, counted, or "
            "the reason nothing was added"
        ),
        unit="1",
    )

    # What becomes of link and kind suggestions, one counter an event, by type and
    # relation: a low accepted share against rejected means the pass suggests noise.
    _suggestion_events = {
        event: meter.create_counter(
            name=f"loom.memory.suggestions.{event}",
            description=f"Link and kind suggestions {event}, by type and relation",
            unit="1",
        )
        for event in ("made", "accepted", "rejected", "expired", "dropped")
    }


def _init_label_instruments(meter: Any) -> None:
    """The instrument of the label removal summary's recount."""
    global _label_summary_repaired
    # Label removal entries a verifying count found rows for after the summary had cleared
    # or missed them. A re-opened entry was wrong only in its estimate, as the read
    # predicate applies a cleared entry too; an added one was missing, so until each
    # process reads it the predicate serves its rows to readers the entry hides them from.
    _label_summary_repaired = meter.create_counter(
        name="loom.labels.summary_repaired",
        description="Label removal entries a recount re-opened or added to the summary",
        unit="1",
    )


def _init_link_check_instruments(meter: Any) -> None:
    """The link target check worker's instruments."""
    global _link_target_checks, _links_unresolved
    # The link target check worker's rows by outcome, a closed set: a first check
    # `resolved` or `unresolved`, `unresolvable_skipped` (a scheme its source declares,
    # never looked up), `rechecked` and `retracted`. Set by its pass: per relation (capped,
    # `label_cap`), the share of the pass's first checks whose target did not resolve.
    _link_target_checks = meter.create_counter(
        name="loom.link_target_checks",
        description="Link target check rows written, by outcome",
        unit="1",
    )
    _links_unresolved = meter.create_gauge(
        name="loom.links.unresolved_ratio",
        description="Share of a check pass's first link checks of one relation whose target "
        "did not resolve",
        unit="1",
    )


def _init_finding_instruments(meter: Any) -> None:
    """The instruments of agent findings, records of a schema that declares a link."""
    global _findings
    # By `event`, a closed set: `written` (a record write asserted its link), `confirmed` (a
    # person's confirmation) and `refused` (a confirmation refused on the finding itself);
    # and by `relation` (capped per process, `label_cap`).
    _findings = meter.create_counter(
        name="loom.findings",
        description="Agent findings written, confirmed or refused, by event and relation",
        unit="1",
    )


def _init_document_instruments(meter: Any) -> None:
    """The instruments of documents and of the sources that write them, which the knowledge
    plane records."""
    _init_anchor_instruments(meter)
    _init_governance_instruments(meter)
    _init_archive_import_instruments(meter)
    _init_access_instruments(meter)
    _init_catalog_instruments(meter)
    _init_source_field_instruments(meter)
    _init_facet_instruments(meter)
    _init_revalidation_instruments(meter)
    _init_board_instruments(meter)
    _init_hidden_text_instruments(meter)
    _init_screen_instruments(meter)
    _init_unfurl_instruments(meter)
    _init_document_purge_instruments(meter)
    _init_rolling_instruments(meter)
    _init_unshare_instruments(meter)
    _init_discussion_instruments(meter)
    _init_stt_instruments(meter)
    _init_knowledge_window_instruments(meter)
    _init_mining_held_instruments(meter)
    _init_tier_held_instruments(meter)


def _init_anchor_instruments(meter: Any) -> None:
    """The instruments of documents' anchors."""
    global _anchoring, _anchoring_ms, _anchoring_rows, _anchor_marks_raised, _anchor_marks_cleared
    # A document write whose anchors could not be recorded is stored anyway (`deferred`);
    # the outcomes tell a parse's cost from a delete's tombstones and a write the record
    # already described, and the time is what anchoring adds inside the write's claim.
    _anchoring = meter.create_counter(
        name="loom.knowledge.anchoring",
        description="Document writes by anchoring outcome: parsed, restamped, deleted, deferred",
        unit="1",
    )
    _anchoring_ms = meter.create_histogram(
        name="loom.knowledge.anchoring_ms",
        description="Wall time of a document write's anchoring wave, by outcome",
        unit="ms",
    )
    _anchoring_rows = meter.create_counter(
        name="loom.knowledge.anchoring_rows",
        description="Parse records and anchor rows document writes inserted, by outcome",
        unit="1",
    )
    # Parts of document marks: opened by the anchor worker or a write, closed by how.
    _anchor_marks_raised = meter.create_counter(
        name="loom.knowledge.anchor_marks_raised",
        description="Parts of document section marks opened: an anchored definition changed",
        unit="1",
    )
    _anchor_marks_cleared = meter.create_counter(
        name="loom.knowledge.anchor_marks_cleared",
        description="Parts of document section marks closed, by how",
        unit="1",
    )


def _init_governance_instruments(meter: Any) -> None:
    """The instruments of the documents source governance deletes or defers."""
    global _governance_removed, _governance_deferred, _store_check_checked
    _governance_removed = meter.create_counter(
        name="loom.knowledge.governance.removed",
        description="Documents source governance deleted for good, and chat threads it "
        "removed messages past retention from, by source kind, cause and reason",
        unit="1",
    )
    _governance_deferred = meter.create_counter(
        name="loom.knowledge.governance.deferred",
        description="Documents source governance recorded as deferred by a legal hold, by "
        "source kind, cause and reason",
        unit="1",
    )
    _store_check_checked = meter.create_counter(
        name="loom.knowledge.store_check.checked",
        description="Stored transcripts the store check asked the store about, by mode and verdict",
        unit="1",
    )


def _init_archive_import_instruments(meter: Any) -> None:
    """The instruments of chat archive imports."""
    global _archive_messages, _archive_documents, _archive_jobs, _archive_job_seconds
    _archive_messages = meter.create_counter(
        name="loom.knowledge.archive_import.messages",
        description="Archive messages an import job handled, by outcome (written, skipped) "
        "and skip reason",
        unit="1",
    )
    _archive_documents = meter.create_counter(
        name="loom.knowledge.archive_import.documents_written",
        description="Documents archive import jobs wrote",
        unit="1",
    )
    _archive_jobs = meter.create_counter(
        name="loom.knowledge.archive_import.jobs",
        description="Archive import jobs that ended, by state (done, cancelled, failed, "
        "refused, undone); a preview that ends previewed is not counted",
        unit="1",
    )
    _archive_job_seconds = meter.create_histogram(
        name="loom.knowledge.archive_import.job_seconds",
        description="Seconds from an archive import job's start to its end, or an undo's, by state",
        unit="s",
    )


def _init_access_instruments(meter: Any) -> None:
    """The instruments of the uploads an access list kept from their readers, and of the
    mirrored sources the copy age scan finds with stale lists."""
    global _access_withheld, _access_stale_sources, _access_group_cap, _identity_turns
    global _org_identity_stale
    _access_withheld = meter.create_counter(
        name="loom.knowledge.access.withheld",
        description="Uploads to a mirrored source not stored because their access list was "
        "absent, too long or read ahead of the server's clock, or sent with a list already "
        "past the source's bound (acl_stale), by reason",
        unit="1",
    )
    _access_stale_sources = meter.create_counter(
        name="loom.knowledge.access.stale_sources",
        description="Mirrored sources assigned to a worker subject, not paused, that the copy "
        "age scan found holding a copy whose access list is past the source's bound, so no "
        "reader is shown it; each pass adds the sources of the page it read",
        unit="{source}",
    )
    _access_group_cap = meter.create_counter(
        name="loom.knowledge.access.group_cap",
        description="Over-cap rows an identity turn of a mirrored source wrote, by outcome: "
        "the row names readers in more of the source's groups than the cap, whom its group "
        "entries no longer admit (exceeded); the count could not be read, so the source's "
        "group entries admit nobody until a later turn counts it (unreadable)",
        unit="{source}",
    )
    _identity_turns = meter.create_counter(
        name="loom.knowledge.identity.turns",
        description="Identity turns of worker sources, which read a source's users and "
        "groups, by how they ended: ok, partial, failed (also a turn whose lease lapsed "
        "before its last page landed, counted when the source's next identity turn is "
        "claimed), rate_limited (the turn ran out of its upstream budget, or the budget "
        "granted none at the claim) or no_identity_reader",
        unit="{turn}",
    )
    _org_identity_stale = meter.create_counter(
        name="loom.knowledge.identity.org_stale",
        description="Org identity sources whose last complete identity turn started longer "
        "ago than their permission_lag_bound_s, or that ran none in that long since their "
        "designation, so the org's memberships pass their bound; each pass of the "
        "retirement worker adds those it found",
        unit="{source}",
    )


def _init_catalog_instruments(meter: Any) -> None:
    """The instruments of the source card lint, the catalogue's reads, its clocks and its
    mode advice."""
    global _catalog_lint_findings, _catalog_requests, _source_clock_lag, _source_qualification
    global _mode_advice, _source_pass_records, _source_hint_events, _source_hint_turns
    global _source_unread_items
    _catalog_lint_findings = meter.create_counter(
        name="loom.catalog.lint.findings",
        description="Findings the source card lint made of a card write, by rule and action "
        "(refuse or advise)",
        unit="1",
    )
    _catalog_requests = meter.create_counter(
        name="loom.catalog.requests",
        description="knowledge.catalog reads, by result (ok or failed)",
        unit="1",
    )
    _source_pass_records = meter.create_counter(
        name="loom.source.pass_records",
        description="Records of document source passes, by result (written, waiting while "
        "a replica runs an older build, or failed; up to two per pass of a mirrored "
        "source), and unfolded: one per failed fold of a lapsed worker turn into the "
        "listing, whatever the source's record count; a fold whose write was not answered "
        "may have landed, keeping the turn's counts in the listing with no pass recorded, "
        "else a later claim can fold that turn again, and its counts are lost once the new "
        "turn commits",
        unit="1",
    )
    _source_hint_events = meter.create_counter(
        name="loom.source.hint_events",
        description="Deliveries to Standard Webhooks push setups, by result (verified, "
        "refused, duplicate, joined or unavailable)",
        unit="1",
    )
    _source_hint_turns = meter.create_counter(
        name="loom.source.hint_turns",
        description="Sync requests a change notification recorded or made full",
        unit="1",
    )
    _source_unread_items = meter.create_counter(
        name="loom.source.unread_items",
        description="Items the complete full listings of document sources saw and did not "
        "read, by reason, added once a listing is recorded",
        unit="1",
    )
    _source_qualification = meter.create_counter(
        name="loom.source.qualification",
        description="Capability word results stored from a qualification, by stage, word "
        "and outcome",
        unit="1",
    )
    _source_clock_lag = meter.create_histogram(
        name="loom.source.clock_lag",
        description="Seconds each clock of a source lagged when the catalogue refreshed it, "
        "by clock (content, deletion)",
        unit="s",
        explicit_bucket_boundaries_advisory=_CLOCK_LAG_BOUNDS,
    )
    _mode_advice = meter.create_counter(
        name="loom.mode_advice",
        description="Moves of the catalogue's mode advice, by event (issued, applied or dismissed)",
        unit="1",
    )


def _init_source_field_instruments(meter: Any) -> None:
    """The instruments of what the field profiles of source workers did to the records
    they read."""
    global _source_fields_dropped, _source_redactions, _source_profile_refused
    _source_fields_dropped = meter.create_counter(
        name="loom.source.fields_dropped",
        description="Fields a source worker's field profile left out of the records it read",
        unit="1",
    )
    _source_redactions = meter.create_counter(
        name="loom.source.redactions",
        description="Values a source worker's field profile redacted, by kind (domain, mask, drop)",
        unit="1",
    )
    _source_profile_refused = meter.create_counter(
        name="loom.source.profile_refused",
        description="Documents a source worker did not send because their record does not "
        "have the shape its field profile needs",
        unit="1",
    )


def _init_facet_instruments(meter: Any) -> None:
    """The instrument of the facet reads of a search and of a facets dataset."""
    global _facet_query_ms
    _facet_query_ms = meter.create_histogram(
        name="loom.facet.query_ms",
        description="Wall time of the facet reads of a request, by kind: counts (a search's "
        "counts statement) or aggregate (a knowledge.query facets dataset's aggregate "
        "statement and presence read, run together)",
        unit="ms",
    )


@public_only
def record_facet_query(kind: str, ms: float) -> None:
    """The wall time of a request's facet reads of `kind` (`counts` or `aggregate`). The
    label is bounded: a fixed set of kinds, no namespace, no field name."""
    if _facet_query_ms is None:
        return
    try:
        _facet_query_ms.record(float(ms), attributes={"kind": kind})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _init_revalidation_instruments(meter: Any) -> None:
    """The instruments of the revalidation pass at the end of a source's sync turn and of
    the change requests a sync writes, which that pass reads again while they are open."""
    global _revalidation, _change_requests_written
    _revalidation = meter.create_counter(
        name="loom.knowledge.revalidation",
        description="Revalidation pass outcomes by kind: checked, changed, gone, moved, "
        "skipped, partial, error",
        unit="1",
    )
    _change_requests_written = meter.create_counter(
        name="loom.knowledge.change_requests_written",
        description="Change request documents a source's sync wrote",
        unit="1",
    )


def _init_board_instruments(meter: Any) -> None:
    """The instrument of the board items a sync turn's board listing sees."""
    global _board_items
    _board_items = meter.create_counter(
        name="loom.board.items",
        description="Board items seen by a complete board listing, by state: member or withheld",
        unit="1",
    )


def _init_document_purge_instruments(meter: Any) -> None:
    """The instrument of the purge of documents removed for privacy."""
    global _document_purge
    _document_purge = meter.create_counter(
        name="loom.knowledge.purge",
        description="Documents removed for privacy that a knowledge_document_purge pass "
        "handled, by outcome: purged (every version and copy gone), left (rows still "
        "readable, purged again at a later pass)",
        unit="1",
    )


def _init_rolling_instruments(meter: Any) -> None:
    """The instrument of the copies a rolling source's turns derive again and its
    governance leg removes."""
    global _rolling_documents
    _rolling_documents = meter.create_counter(
        name="loom.knowledge.rolling.documents",
        description="Copies of rolling sources by outcome: rederived (a sync turn fetched, "
        "converted and embedded one again before its window ended), gone (the file is gone, "
        "trashed or out of the source's reach, so it was not derived again), "
        "purged_unrederived (the governance pass removed a live copy at its window less a "
        "day, none derived again), expired_retired (it removed a retired copy at that age), "
        "versions_purged (it purged the older versions below a newer copy)",
        unit="1",
    )


def _init_entity_instruments(meter: Any) -> None:
    """Entity links resolved per served link, by `outcome` (exact, verified, suggested,
    tied, unresolved); and entity suggestions by the state they entered: `open` and
    `dropped` from the suggestion pass, `decided` when a decision on entity addresses
    settles one, `reopened` when that decision's revoke opens it again; and the reads of an
    entity address by `outcome` (found, missing)."""
    global _entity_resolutions, _entity_suggestions, _entity_fetches
    _entity_resolutions = meter.create_counter(
        name="loom.entity.resolution",
        description="Entity links resolved per served link, by outcome",
        unit="1",
    )
    _entity_suggestions = meter.create_counter(
        name="loom.entity.suggestions",
        description=(
            "Entity suggestions by the state they entered: opened or dropped by the suggestion "
            "pass, decided by a decision on entity addresses, reopened by its revoke"
        ),
        unit="1",
    )
    _entity_fetches = meter.create_counter(
        name="loom.entity.fetch",
        description="Reads of an entity address by knowledge.get, by outcome: found or missing",
        unit="1",
    )


def _init_unshare_instruments(meter: Any) -> None:
    """The instrument of the pages a page store source's id pass retired past its unshare
    bound."""
    global _unshare_bound_missed
    _unshare_bound_missed = meter.create_counter(
        name="loom.knowledge.unshare_bound_missed",
        description="Pages a page store source's id pass retired past the source's unshare bound",
        unit="1",
    )


def _init_ontology_instruments(meter: Any) -> None:
    """The instruments of a vocabulary register: the code-ref rows it could not write under
    the refs lease and left to the follow, and its wait for the namespace's claim; the
    terms an ontology file apply wrote; and the facts reads an entity type filters."""
    global _ontology_refs_owed, _ontology_lease_wait, _ontology_apply_terms_written
    global _type_filter_reads
    _ontology_refs_owed = meter.create_counter(
        name="loom.ontology_refs.owed",
        description="Vocabulary entries whose code-ref rows a register left owed, by result: "
        "written (its owed item stored), failed (not stored: the hourly reconcile writes "
        "the rows), settled (a follow pass wrote the rows)",
        unit="1",
    )
    _ontology_lease_wait = meter.create_histogram(
        name="loom.ontology.lease_wait",
        description="Seconds a vocabulary register or an ontology file apply waited for its "
        "namespace's claim, by outcome: held (it went on) or busy (it answered 503 after the "
        "wait)",
        unit="s",
        explicit_bucket_boundaries_advisory=_LEASE_WAIT_BOUNDS,
    )
    _ontology_apply_terms_written = meter.create_counter(
        name="loom.ontology.apply_terms_written",
        description="Term rows ontology file applies stored",
        unit="1",
    )
    # Checked per served row against an anchor's neighbourhood, or bound as the type's
    # entities on an unanchored facts.list or a search's namespace; a search's namespace
    # checked on its ranked hits alone, and a search's type check past its row cap.
    _type_filter_reads = meter.create_counter(
        name="loom.ontology.type_filter_reads",
        description="reads filtered by entity type, by how the filter was applied",
        unit="1",
    )


def _init_ontology_write_instruments(meter: Any) -> None:
    """The instruments of what memory writes met in the namespace's vocabulary."""
    global _ontology_notes, _ontology_fold
    _ontology_notes = meter.create_counter(
        name="loom.ontology.notes",
        description="Ontology notes memory writes answered, by reason: alias, unregistered, "
        "pending, retired, type_unregistered, type_pending, type_ambiguous, endpoint_type",
        unit="1",
    )
    _ontology_fold = meter.create_counter(
        name="loom.ontology.fold",
        description="Stated triples a memory write stored under their relation's name in "
        "place of the alias they were stated with",
        unit="1",
    )


def _init_lineage_instruments(meter: Any) -> None:
    """The instruments of the decision cascade and of a mined decision's placement."""
    global _decision_cascade, _decision_lineage
    _decision_cascade = meter.create_counter(
        name="loom.decision.cascade",
        description="Mined decisions the decision_cascade pass acted on after their document "
        "left every read or came back, by action: retired, deleted (purged), kept (a person "
        "stood behind it), restored",
        unit="1",
    )
    _decision_lineage = meter.create_counter(
        name="loom.decision.lineage",
        description="Mined decisions placed among the extractor's decisions of their scope, "
        "by outcome: restated (a lineage edge), version, history, proposal, new (written "
        "under its own key) or deferred (left for the next mining)",
        unit="1",
    )


def _init_screen_instruments(meter: Any) -> None:
    """The instrument of the document write path's secret screen."""
    global _secrets
    _secrets = meter.create_counter(
        name="loom.knowledge.secrets",
        description="Credential-shaped values document writes screened, by action: masked, "
        "held, refused (a document or a bulk call not stored) or detector_error (a text "
        "held, or refused before every replica screens, because the detector failed); and "
        "held values a namespace admin released or purged",
        unit="1",
    )


def _init_unfurl_instruments(meter: Any) -> None:
    """The instrument of unfurled links."""
    global _unfurl_links
    _unfurl_links = meter.create_counter(
        name="loom.unfurl.links",
        description="Links in source items' text a write met while its source unfurls links, "
        "by outcome: fetched (quoted after the item), capability_url (it may carry a key: "
        "never requested), not_allowlisted (its host is not on the source's list or the "
        "outbound allowlist refuses it), over_limit (past the per-item limit) or failed "
        "(not quoted)",
        unit="1",
    )


def _init_hidden_text_instruments(meter: Any) -> None:
    """The instruments of text an original file hid, and of the acts only a person takes."""
    global _hidden_marked, _hidden_reads, _hidden_spans_stale, _person_only_refusals
    global _hidden_recheck, _mail_mailboxes_refused
    _hidden_marked = meter.create_counter(
        name="loom.knowledge.hidden_passages_marked",
        description="Hidden passages document writes stored as an ingest, a source sync or an "
        "instance import marked them, by reason and whether default reads leave them out",
        unit="1",
    )
    _hidden_reads = meter.create_counter(
        name="loom.knowledge.hidden_reads",
        description="Reads a person opted into hidden text with include_hidden, by op",
        unit="1",
    )
    _hidden_spans_stale = meter.create_counter(
        name="loom.knowledge.hidden_spans_stale",
        description="Reads of a document whose stored hidden-text spans did not match its "
        "text, served as holding none or, in the file hook, as its pointer, by op",
        unit="1",
    )
    _person_only_refusals = meter.create_counter(
        name="loom.knowledge.person_only_refusals",
        description="Acts only a person may take refused, by act and why: agent or mcp",
        unit="1",
    )
    _mail_mailboxes_refused = meter.create_counter(
        name="loom.knowledge.mail_mailboxes_refused",
        description="Mailboxes of mail sources a turn's claim withheld as refused by the "
        "personal-mailbox guard, by rule, counted at each claim",
        unit="1",
    )
    _hidden_recheck = meter.create_counter(
        name="loom.knowledge.hidden_recheck",
        description="Hidden-text recheck runs of live documents, by outcome: checked, "
        "reflagged, text_changed, conflict, failed, cancelled, retried (the job runs again) "
        "or published (the row landed and a later step failed)",
        unit="1",
    )


def _init_discussion_instruments(meter: Any) -> None:
    """The instruments of meeting and chat documents."""
    global _turn_map_writes, _person_identified, _person_address
    _turn_map_writes = meter.create_counter(
        name="loom.knowledge.turn_map.writes",
        description="Turn maps written beside a stored meeting or chat document, by outcome: "
        "written, or deferred when the map insert failed after the document's row",
        unit="1",
    )
    _person_identified = meter.create_counter(
        name="loom.person.identified",
        description="Turn-map participants identified at a sync write or the turn backfill, "
        "by basis: email or upstream_id (each once per participant), none, fleet_wait (a "
        "replica runs an older build, or the replica heartbeats cannot be read) or "
        "unavailable (the entity key or the record read failed, beside email when the "
        "participant's own email gave a key)",
        unit="1",
    )
    _person_address = meter.create_counter(
        name="loom.person.address",
        description="Person addresses served for identities, by outcome: resolved, unresolved "
        "(no readable person record holds the identity's keys) or shared (more readable "
        "records than one person has, so no address)",
        unit="1",
    )


def _init_stt_instruments(meter: Any) -> None:
    """The instruments of the transcribe stage of audio and video jobs."""
    global _stt_jobs, _stt_audio_seconds
    _stt_jobs = meter.create_counter(
        name="loom.knowledge.stt.jobs",
        description="Transcribe-stage runs of audio and video jobs, by how each ended "
        "(transcribed: handed to the ingest queue; waiting: back to pending, the attempt "
        "refunded; retried; failed; cut: erased or cancelled while it ran) and by the "
        "route's backend (none when no route was read); a job in a mirror is not counted",
        unit="1",
    )
    _stt_audio_seconds = meter.create_counter(
        name="loom.knowledge.stt.audio_seconds",
        description="Seconds of audio or video the transcriber's answered calls measured, by "
        "backend; a job in a mirror is not counted",
        unit="s",
    )


def _init_procedure_instruments(meter: Any) -> None:
    """The procedure plane instruments."""
    global _procedure_runs, _procedure_evolve
    # --- Procedure plane ---------------------------------------------
    # Runs an agent reported against a procedure, by outcome, and what
    # evolve did with them. Together they answer "are procedures being
    # exercised, do they work, and is consolidation converging?".
    _procedure_runs = meter.create_counter(
        name="loom.procedure.runs",
        description="Procedure executions reported via procedure.record_run, by outcome",
        unit="1",
    )
    _procedure_evolve = meter.create_counter(
        name="loom.procedure.evolve",
        description="procedure.evolve calls by result (changed/stable/template)",
        unit="1",
    )


# The causes of a content call served after its run's record failed to store
# (`server.memory.app.run_reads`), the `reason` of `loom.run.reads_incomplete`.
RunReadsIncompleteReason = Literal[
    "store_unavailable", "label_state", "served_unknown", "answer_too_large"
]
RUN_READS_INCOMPLETE_REASONS: tuple[str, ...] = get_args(RunReadsIncompleteReason)
RUN_READS_INCOMPLETE_OUTCOMES = ("marked", "unmarked")


def _init_run_instruments(meter: Any) -> None:
    """The run coordination instruments."""
    global _run_progress_parts, _run_active_rows, _run_intent_overlaps, _run_links_resolved
    global _code_why_verdicts, _question_events
    global _run_label_refusals, _run_reads_incomplete, _run_reads_recorded
    global _run_reads_label_fallback, _write_derivation_missing, _write_label_declared_empty
    global _write_token_run_excluded, _write_derivation_declared_complete
    global _labels_derivation_skipped, _labels_per_item_checks, _labels_per_item_check_capped
    # The parts of each run.progress call (its live state, its checks, its commits and pull
    # request), by whether they were applied: a rising share not applied means clients
    # report on runs that are closed, not theirs or without a repository, or past a run's
    # limit of checks.
    _run_progress_parts = meter.create_counter(
        name="loom.run.progress.parts",
        description="Parts of run.progress calls, by part and whether they were applied",
        unit="1",
    )
    # The runs run.active answers, by state and tier (`full`: a run of a namespace the
    # caller reads): what the boards and orchestrators polling the fleet see.
    _run_active_rows = meter.create_counter(
        name="loom.run.active.rows",
        description="Runs run.active answers, by state and tier",
        unit="1",
    )
    # The overlaps run.intent answers, by kind and by how much of the other run is shown.
    _run_intent_overlaps = meter.create_counter(
        name="loom.run.intent.overlaps",
        description="Overlaps run.intent answered, by kind and tier",
        unit="1",
    )
    # The pending commits the PR history worker resolved, by the rule that resolved them:
    # a share of `branch` and `sha` that falls means clients stopped naming their PRs, and
    # none at all while runs report commits means the resolver is failing.
    _run_links_resolved = meter.create_counter(
        name="loom.run.links.resolved",
        description="Pending run commits resolved to a pull request or a direct push, by source",
        unit="1",
    )
    # The code.why answers, by verdict and by whether a linked run was left out for the
    # caller (`hidden_linked`, never in the answer): a high share of `no_readable_run`
    # with hidden linked runs means runs are kept in namespaces their readers' teammates
    # cannot read.
    _code_why_verdicts = meter.create_counter(
        name="loom.code_why.verdict",
        description="code.why answers, by verdict and whether a linked run was left out",
        unit="1",
    )
    # Questions agents ask people, by event: asked, settled (by a precedent), answered (with
    # how the answer reached Loom), dismissed, expired_read (a read past the deadline of an
    # open question) and poll_inbox_miss (a poll read without its inbox, org-wide).
    _question_events = meter.create_counter(
        name="loom.question.events",
        description="Question events, by event and how an answer reached Loom",
        unit="1",
    )
    # Content calls and run.begin calls refused because the run's record of what they read
    # could not be stored, by cause (`reason`: store_unavailable, label_state,
    # served_unknown, fleet_unread, store for a person's read whose marker failed too, or
    # answer_too_large for a bot's read whose answer holds too many items to record, which
    # its client must narrow): a bot's before its handler or once it read, a person's whose
    # run could not be read or marked. No org or namespace attribute.
    _run_label_refusals = meter.create_counter(
        name="loom.run.label_refusals",
        description=(
            "Content and run.begin calls refused: the run's record was not stored,"
            " or a bot's answer held too many items to record"
        ),
        unit="1",
    )
    # Content calls served after their record failed to store, a person's read or a call
    # that wrote, by cause (`reason`, `RUN_READS_INCOMPLETE_REASONS`) and `outcome`:
    # `marked` once each run key is marked incomplete, `unmarked` for a call that wrote
    # whose marker failed too, served with its runs' records short of its reads and no
    # marker saying so. No org or namespace attribute.
    _run_reads_incomplete = meter.create_counter(
        name="loom.run.reads_incomplete",
        description=(
            "Content calls served after their run's record failed to store, by cause and "
            "whether their runs were marked incomplete"
        ),
        unit="1",
    )
    # A zero for every cause and outcome, so a process's first count after a start moves
    # increase().
    for reason, outcome in product(RUN_READS_INCOMPLETE_REASONS, RUN_READS_INCOMPLETE_OUTCOMES):
        _run_reads_incomplete.add(0, attributes={"reason": reason, "outcome": outcome})
    # Rows of runs' records written, read rows and begin rows alike.
    _run_reads_recorded = meter.create_counter(
        name="loom.run.reads_recorded",
        description="Rows written to runs' records of the namespaces they read",
        unit="1",
    )
    # Namespaces a reply's record took without their served rows' label columns, one per
    # namespace and reply, which it records from what any row of the namespace could
    # carry, by kind (`shadow`, `target`): a read path that does not select the columns
    # shows here.
    _run_reads_label_fallback = meter.create_counter(
        name="loom.run.reads_label_fallback",
        description=(
            "Namespaces a reply's record took from their labels for want of their rows' "
            "label columns, by kind"
        ),
        unit="1",
    )
    # Bots' writes refused 422 `derivation_required` because they declared no derivation
    # and their runs read nothing, by op and outcome (`refused`); a dry run counts none.
    _write_derivation_missing = meter.create_counter(
        name="loom.write.derivation_missing",
        description=(
            "Bot writes refused for want of a declared derivation after reading nothing, "
            "by op and outcome"
        ),
        unit="1",
    )
    # Writes stored as content from outside Loom (`labels: []`, or a declaration that adds
    # no namespace to a run that read nothing), by op and declaration: `external`, or
    # `implicit` for an ingest write whose runs recorded no read.
    _write_label_declared_empty = meter.create_counter(
        name="loom.write.label_declared_empty",
        description="Writes stored as content from outside Loom, by op and declaration",
        unit="1",
    )
    # Rows a background derivation left out of what it read (`labels.derivable`): shadow
    # rows always, and before every build carries a derived row's removals, rows that carry
    # removals. By worker.
    _labels_derivation_skipped = meter.create_counter(
        name="loom.labels.derivation_skipped",
        description="Rows a derivation left out as labelled or carrying removals, by worker",
        unit="1",
    )
    # Items whose access list a read checked for a label set that carries them, by result:
    # `admitted`, `refused`, or `unverified` when the check could not run or verify.
    _labels_per_item_checks = meter.create_counter(
        name="loom.labels.per_item_checks",
        description="Items of per-item label sets checked against their lists, by result",
        unit="1",
    )
    # Per-item label sets a read refused unchecked: their items no longer fit the item rows
    # one request loads, or the shadow already lets in as many such sets as its read binds.
    # Counted per build of a read condition, so a set refused in two builds counts twice.
    _labels_per_item_check_capped = meter.create_counter(
        name="loom.labels.per_item_check_capped",
        description="Per-item label sets a read condition refused past its item or set bound",
        unit="1",
    )
    # Bot writes whose token run read namespaces the label leaves out because the write's
    # run recorded reads (audited as `token_run_excluded`), by op.
    _write_token_run_excluded = meter.create_counter(
        name="loom.write.token_run_excluded",
        description="Bot writes whose token run read namespaces the label leaves out, by op",
        unit="1",
    )
    # Writes labelled from their declarations alone (`derived_from_complete`), by op.
    _write_derivation_declared_complete = meter.create_counter(
        name="loom.write.derivation_declared_complete",
        description="Writes labelled from their declarations alone, by op",
        unit="1",
    )


def _init_build_cost_instruments(meter: Any) -> None:
    """The build-side cost instruments."""
    global _memory_build_tokens, _memory_extraction_yield, _extract_cost_per_row
    # --- Build-side cost --------------------------------
    # What it costs to BUILD memory, separately from what it costs to
    # read it. `loom.memory.build.tokens{stage,direction}` is the raw
    # spend; `loom.memory.extraction_yield` is prompt tokens per memory
    # actually written by one extraction call.
    _memory_build_tokens = meter.create_counter(
        name="loom.memory.build.tokens",
        description="LLM tokens spent building memory, by stage and direction (in/out)",
        unit="1",
    )
    _memory_extraction_yield, _extract_cost_per_row = _extraction_histograms(meter)


def _init_cost_instruments(meter: Any) -> None:
    """The spend, token, tracker and LLM instruments."""
    global _op_cost, _op_tokens, _tracker_sections, _tracker_section_ms, _tracker_not_provided
    global _llm_fallback
    global _llm_response_cache, _budget_backoff_served, _budget_unverified, _listing_tokens
    global _provider_retries
    # --- Cost / tokens ------------------------------------------------
    # Authoritative spend stays in loom.agent_events; these put it in the
    # same store as latency and retrieval quality so a spend spike and a
    # latency spike can be correlated without a cross-store join.
    _op_cost = meter.create_counter(
        name="loom.cost.usd",
        description="Upstream provider spend attributed to an operation",
        unit="USD",
    )
    _op_tokens = meter.create_counter(
        name="loom.tokens",
        description="Tokens consumed, by kind (embed/llm_input/llm_output)",
        unit="1",
    )
    _tracker_sections, _tracker_section_ms, _tracker_not_provided = _tracker_instruments(meter)
    # A primary LLM provider gave up after its retries and another model
    # answered (server/llm/fallback.py). Attributes: from/to model, reason.
    _llm_fallback = meter.create_counter(
        name="loom.llm.fallback",
        description="LLM calls answered by the fallback model after a provider outage",
        unit="1",
    )
    # A model or embedding provider call's retry decision (server/clients/_retry.py), by
    # `upstream` (the provider id) and `outcome`: `sent`, `budget_spent` (the call's time
    # budget leaves no room for the wait) or `share_exhausted` (past the retry share).
    _provider_retries = meter.create_counter(
        name="loom.provider.retries",
        description="Model and embedding provider retries, sent or refused, by outcome",
        unit="1",
    )
    # The exact-prompt response cache (server/llm/cache.py):
    # one increment per wrapped call, outcome hit | miss, by model.
    _llm_response_cache = meter.create_counter(
        name="loom.llm.response_cache",
        description="LLM calls checked against the exact-prompt response cache, by outcome",
        unit="1",
    )
    # The cost caps' per-process entries (server/observability/budget.py).
    _budget_backoff_served = meter.create_counter(
        name="loom.budget.backoff_served_total",
        description="Cost checks answered from an older spend read of a namespace or a "
        "bot, since its last read failed",
        unit="1",
    )
    _budget_unverified = meter.create_counter(
        name="loom.budget.unverified_total",
        description="Fail-open cost checks that went ahead with no spend read",
        unit="1",
    )
    # A zero each, so a process's first count after a start moves increase().
    _budget_backoff_served.add(0)
    _budget_unverified.add(0)
    # What a client reads before its first call: one point per `tools/list` answer. The
    # default boundaries stop at 10,000, below the larger listings.
    _listing_tokens = meter.create_histogram(
        name="loom.mcp.listing_tokens",
        description="Estimated tokens of one tools/list answer, by toolset, profile and plane",
        unit="{token}",
        explicit_bucket_boundaries_advisory=_LISTING_TOKEN_BOUNDS,
    )


def _init_embed_input_instruments(meter: Any) -> None:
    """The embedding input-limit instruments: every input past its embedder's limit, or a
    search's query past a local model's query lane, is either cut with the truncation mark
    (by who sent it) or refused (by model), never cut silently."""
    global _embed_inputs_cut, _embed_inputs_refused
    _embed_inputs_cut = meter.create_counter(
        name="loom.embed.inputs_cut",
        description=(
            "Embedding inputs cut with a mark to the embedder's limit or a local query lane,"
            " by path"
        ),
        unit="1",
    )
    _embed_inputs_refused = meter.create_counter(
        name="loom.embed.inputs_refused",
        description="Embedding inputs refused past the embedder's limit, by model",
        unit="1",
    )


def _init_embed_reuse_instruments(meter: Any) -> None:
    """How often a knowledge write's embedding inputs keep a stored vector
    (`server/knowledge/app/vector_reuse.py`), and the provider calls that saved."""
    global _embed_reuse, _embed_calls_saved
    _embed_reuse = meter.create_counter(
        name="loom.embed.reuse",
        description="Embedding inputs of knowledge writes checked against stored vectors, "
        "by write path, model and outcome",
        unit="1",
    )
    _embed_calls_saved = meter.create_counter(
        name="loom.embed.calls_saved",
        description="Knowledge write embeddings answered wholly by stored vectors, so no "
        "provider call was sent",
        unit="1",
    )


def _init_knowledge_window_instruments(meter: Any) -> None:
    """How documents are cut: the windows of each stored document version, by the content
    class they were sized by."""
    global _knowledge_windows
    _knowledge_windows = meter.create_counter(
        name="loom.knowledge.windows",
        description="Document windows of each stored document version, by content class",
        unit="1",
    )


def _init_mining_held_instruments(meter: Any) -> None:
    """Unmined chat documents the source sync's extraction leg holds back, by why."""
    global _mining_held
    # A level, set by each sync pass that reached the extraction leg; 0 on a process that
    # stops running the sync.
    _mining_held = meter.create_gauge(
        name="loom.knowledge.source.mining_held",
        description="Unmined chat documents the last sync pass's extraction leg held back, "
        "by reason (notice, no_entry)",
        unit="1",
    )


def _init_tier_held_instruments(meter: Any) -> None:
    """Document sources held for their environment tier."""
    global _tier_held
    # A level, set by each sync pass over every source; 0 on a process that stops running
    # the sync.
    _tier_held = meter.create_gauge(
        name="loom.knowledge.source.tier_held",
        description="Active document sources whose environment tier differs from the "
        "deployment's with no override for the pair, so they do not sync, as the last sync "
        "pass over every source counted them",
        unit="1",
    )


def _init_worker_instruments(meter: Any) -> None:
    """The background worker instruments."""
    global _worker_passes, _worker_pass_duration
    # --- Background workers -------------------------------------------
    # An in-process snapshot alone would make a worker that fails every
    # other pass look healthy whenever you happen to look, with no pass
    # duration anywhere. `worker` is bounded by the
    # registry (~25 names); `outcome` is success|failure.
    _worker_passes = meter.create_counter(
        name="loom.worker.passes",
        description="Background worker passes, by worker and outcome (success|failure)",
        unit="1",
    )
    _worker_pass_duration = meter.create_histogram(
        name="loom.worker.pass_duration_ms",
        description="Wall-clock duration of one background worker pass",
        unit="ms",
    )


def _init_audit_instruments(meter: Any) -> None:
    """The audit plane's instruments: the checkpoint chain's, the evidence pack's and the
    security canary's."""
    _init_audit_chain_instruments(meter)
    _init_compliance_instruments(meter)
    _init_security_canary_instruments(meter)
    _init_outbound_screen_instruments(meter)


def _init_audit_chain_instruments(meter: Any) -> None:
    """The audit checkpoint chain's instruments, counted by the audit verifier's passes."""
    global _audit_windows_unsigned, _audit_notes_unchecked, _audit_receipts_sealed
    _audit_windows_unsigned = meter.create_gauge(
        name="loom.audit.windows_unsigned",
        description="Of the audit checkpoint windows the verifier last recounted, those with "
        "no signed note: sealed while a process ran an older build or with no audit key loaded",
        unit="1",
    )
    _audit_notes_unchecked = meter.create_gauge(
        name="loom.audit.notes_unchecked",
        description="Of the audit checkpoint windows the verifier last recounted, the signed "
        "ones whose note it could not check, the audit key's history being unreadable",
        unit="1",
    )
    _audit_receipts_sealed = meter.create_counter(
        name="loom.audit.receipts_sealed",
        description="Read receipts the audit checkpoint chain sealed, erased and revoked ones "
        "included",
        unit="1",
    )


def _init_security_canary_instruments(meter: Any) -> None:
    """The security canary's check counter; its two gauges are state gauges
    (`metrics_gauges.set_security_canary`)."""
    global _security_canary_checks
    _security_canary_checks = meter.create_counter(
        name="loom.security_canary.checks",
        description="Security canary checks by check and result: pass, fail or not_run (the "
        "check could not run: no answer, a server error, the round's deadline or request cap)",
        unit="1",
    )


def _init_outbound_screen_instruments(meter: Any) -> None:
    """The outbound screen's counters: its verdicts and the screens that could not run."""
    global _outbound_screen_verdicts, _outbound_screen_unavailable
    _outbound_screen_verdicts = meter.create_counter(
        name="loom.outbound_screen.verdicts",
        description="Outbound screens of text bound for an audience wider than its asker, by "
        "verdict (pass, redact, block) and span kind (email, phone, card, term, classifier; "
        "none for a pass), once per distinct kind a screen found",
        unit="1",
    )
    _outbound_screen_unavailable = meter.create_counter(
        name="loom.outbound_screen.unavailable",
        description="Outbound screens that could not run, so their text was withheld, by "
        "reason (load, over_limit, timeout, classifier, llm_disabled, too_long)",
        unit="1",
    )


def _init_compliance_instruments(meter: Any) -> None:
    """The evidence pack's instruments: one record per pack the stream route ends, and per
    plan or export refused or failed before the stream."""
    global _compliance_exports, _compliance_export_bytes, _compliance_export_duration
    _compliance_exports = meter.create_counter(
        name="loom.compliance.exports",
        description="Evidence pack exports and plans by result: ok (the pack was sent whole), "
        "refused (a 4xx before the stream) or failed (a 5xx before the stream, or a stream "
        "that stopped short)",
        unit="1",
    )
    _compliance_export_bytes = meter.create_histogram(
        name="loom.compliance.export_bytes",
        description="Bytes of an evidence pack sent, by result",
        unit="By",
    )
    _compliance_export_duration = meter.create_histogram(
        name="loom.compliance.export_duration",
        description="Seconds from an evidence pack's request to its last byte, by result",
        unit="s",
    )


def _init_auth_instruments(meter: Any) -> None:
    """The authentication instruments, and the refusals made before any route runs."""
    global _auth_refusals, _agents_provisioned, _process_refusals, _orgs_signed_up, _delegation
    global _jit_orgs_created, _identity_index_skips, _security_events, _read_audience
    global _members_in
    # A refused bearer has no op ledger row (the request has no principal yet;
    # a /v1/me/* route writes only its own me.* row) and never reaches the SLI
    # rollup, so this counter is the trace of a 401 storm or of every caller
    # getting 503 while the revocation list is unloaded. `loom.surface` is `op`
    # where a verified twin of the request writes a counted row, so the server-fault
    # SLO adds the `unavailable` ones to both of its terms (docs/operations/monitoring.md).
    _auth_refusals = meter.create_counter(
        name="loom.auth.refusals",
        description=(
            "Requests refused for their bearer token (none, one that failed"
            " verification, or one that could not be checked yet), by reason, transport"
            " (http, mcp, or scim for a refusal on a SCIM route) and"
            " loom.surface (op|other)"
        ),
        unit="1",
    )
    # A gated cell, a drifted configuration, a model change or a stopping process
    # answers 503 before auth and the op route, so neither the ledger nor the counter
    # above sees it.
    _process_refusals = meter.create_counter(
        name="loom.process.refusals",
        description=(
            "Requests this process refused before any route ran, by loom.error_code,"
            " loom.transport (http, mcp, other) and loom.surface (op|other)"
        ),
        unit="1",
    )
    # A zero for every attribute set, so the first refusal after a start moves rate().
    for transport, reason, surface in product(
        AUTH_REFUSAL_TRANSPORTS, AUTH_REFUSAL_REASONS, SURFACES
    ):
        attrs = {"reason": reason, "loom.transport": transport, "loom.surface": surface}
        _auth_refusals.add(0, attributes=attrs)
    for transport, code, surface in product(TRANSPORTS, PROCESS_REFUSAL_CODES, SURFACES):
        attrs = {"loom.error_code": code, "loom.transport": transport, "loom.surface": surface}
        _process_refusals.add(0, attributes=attrs)
    # A leaked issuer key or a runaway control plane names new agents without
    # end: each one costs a namespace, and the trust stops at --max-agents. The
    # trust that surges is loom.auth.trusts_surging's to count, not a label here.
    _agents_provisioned = meter.create_counter(
        name="loom.auth.agents_provisioned",
        description=(
            "First exchanges of an agent of a workload trust, by outcome: made (its"
            " namespace was made) or at_cap (refused, the trust had made --max-agents)"
        ),
        unit="1",
    )
    # Bots that read as people: a burst of hint_mismatch is a link forwarded to, or opened
    # by, someone else; refused, opted_out, inactive and unavailable feed
    # LoomDelegationRefusals, and person_unknown and not_member, a bot's first contact with
    # a person no group consent covers, feed nothing.
    _delegation = meter.create_counter(
        name="loom.auth.delegation",
        description=(
            "Steps of delegation, by outcome: link_issued (a bot got a consent link),"
            " approved, renewed (a renewal link extended a consent), denied, hint_mismatch"
            " (the link was opened by another account than the one it was made for),"
            " issued (a code redemption or an exchange minted a"
            " token), member_issued (an exchange for a group consent's member did), bound"
            " (that token is bound to an audience the person consented to), refused (the"
            " consent, code or grant does not hold), audience_not_permitted (the bot asked"
            " for an audience the consent does not bind, or a group consent's token for a"
            " person whose own consent binds audiences), audience_ambiguous (it asked for"
            " none of the several the consent binds), person_unknown, not_member and"
            " opted_out (a person assertion named no person, one no group consent of the"
            " bot holds, or one who opted out), inactive (delegation off, the bot or the"
            " person not active, the person left the group, or the bot's group-consent"
            " tokens for the person revoked) or unavailable (what decides it could not be"
            " read). A redemption or exchange that waits for every replica to run the build"
            " that serves it is not counted"
        ),
        unit="1",
    )
    # Pushed security events: a rising `unverifiable` points at a transmitter's keys or
    # audience that no longer match its configuration.
    _security_events = meter.create_counter(
        name="loom.auth.security_events",
        description=(
            "Security events a transmitter pushed, by outcome: applied (a session-revoked"
            " event revoked the person's earlier tokens), ignored (another event type or"
            " subject format, an email no listed org held here has verified, or a replay),"
            " unverifiable (refused 400) or unavailable (keys or stores unreadable; answered"
            " 503, which the transmitter retries)"
        ),
        unit="1",
    )
    for outcome in SECURITY_EVENT_OUTCOMES:
        _security_events.add(0, attributes={"outcome": outcome})
    # Content reads under an audience. A burst of unreadable is a membership store that
    # cannot be read, which refuses every such read rather than admit one.
    _read_audience = meter.create_counter(
        name="loom.read.audience",
        description=(
            "Content reads that named an audience, by outcome: served (a reply was built or"
            " replayed and nothing was cut), withheld (a namespace the caller reads was"
            " cut), refused (the audience was refused), unreadable (its membership could"
            " not be read, and the read was refused) or groups_capped (a person past the"
            " group limit was read without their groups)"
        ),
        unit="1",
    )
    for outcome in READ_AUDIENCE_OUTCOMES:
        _read_audience.add(0, attributes={"outcome": outcome})
    # Bots checking a conversation's members. A burst of not_registered or rate_limited is
    # a caller probing for groups; unavailable answers no check.
    _members_in = meter.create_counter(
        name="loom.identity.members_in",
        description=(
            "Membership checks (identity.members_in), by outcome: all (every person is in"
            " the group), not_all, not_registered (the caller may not check that group),"
            " rate_limited or unavailable (the limiter, the bot's row or a membership could"
            " not be read)"
        ),
        unit="1",
    )
    # Deployment-wide and unlabelled: an alert on its hourly increase is the platform's
    # one view of a sign-up flood; refusing on it would let a few addresses stop everyone.
    _orgs_signed_up = meter.create_counter(
        name="loom.signup.orgs_created",
        description="Orgs a verified self-service sign-up created",
        unit="1",
    )
    # The same view of platform sign-ins under oidc_jit_org_mode=personal.
    _jit_orgs_created = meter.create_counter(
        name="loom.signin.jit_orgs_created",
        description="Personal orgs a first platform sign-in created",
        unit="1",
    )
    _identity_index_skips = meter.create_counter(
        name="loom.identity_index.posts_skipped",
        description=(
            "Posts to the router's email-to-org index that failed and were left to the"
            " daily reconcile"
        ),
        unit="1",
    )


def _init_code_audience_instruments(meter: Any) -> None:
    """The instrument of the operator entries' repository audience grants, applied once
    per configuration change. A `drift` is a configuration changed without a new
    generation."""
    global _code_audience_config
    _code_audience_config = meter.create_counter(
        name="loom.code.audience_config",
        description=(
            "Passes and entries of the operator configuration's repository audience grants,"
            " by outcome: applied (an entry written), nothing (a pass wrote none), drift (an"
            " entry differs from the stored value at the same generation), leasebusy,"
            " leaseunavailable or leaselost (the pass waits for the next registry read) or"
            " error"
        ),
        unit="1",
    )


def _init_egress_instruments(meter: Any) -> None:
    """The outbound host check's instrument."""
    global _egress_refused
    # Each outbound call to a host the outbound host allowlist does not list, reported or
    # refused. `host` is the host for the first 50 a process sees, then `other`: the
    # ledger rows Health reads keep the real host.
    _egress_refused = meter.create_counter(
        name="loom.egress.refused",
        description=(
            "Outbound calls to a host the outbound host allowlist does not list, by host"
            " (the first 50 a process sees, then other), mode (report: sent, enforce:"
            " refused) and component (web, workers, cli)"
        ),
        unit="1",
    )


# `upstream_budget.STATS` keys, by the `event` each counts as.
_BUDGET_STORE_EVENTS: Mapping[str, str] = {
    "conflicts": "conflict",
    "contended": "contended",
    "unavailable": "unavailable",
    "unwritten_reports": "unwritten_report",
}


def _init_upstream_budget_instruments(meter: Any) -> None:
    """The instruments of the upstream budgets document-source clients draw from
    (docs/architecture/upstream-budgets.md). `kind` is the upstream, a source kind;
    `method_class` and `principal_class` come from closed sets: never an org, a
    namespace, a credential or a subject. A draw under private work, such as a connected
    source's, is not counted (`public_only`)."""
    from opentelemetry.metrics import CallbackOptions, Observation

    from server.core import upstream_budget

    global _upstream_draws, _upstream_throttles, _upstream_headers_unparsed
    _upstream_draws = meter.create_counter(
        name="loom.upstream_budget.draws",
        description="Draws of upstream calls from their budget, by kind, method class, "
        "principal class and outcome: granted, waited (granted after a wait), refused or "
        "unavailable (the budget store did not answer)",
        unit="{draw}",
    )
    _upstream_throttles = meter.create_counter(
        name="loom.upstream_budget.throttles",
        description="Upstream answers that were a rate limit, by kind and method class",
        unit="{answer}",
    )
    _upstream_headers_unparsed = meter.create_counter(
        name="loom.upstream_budget.headers_unparsed",
        description="Rate-limit headers of upstream answers that could not be read, by kind",
        unit="{header}",
    )

    def store_events(_options: CallbackOptions) -> list[Observation]:
        return [
            Observation(upstream_budget.STATS[key], {"event": event})
            for key, event in _BUDGET_STORE_EVENTS.items()
        ]

    meter.create_observable_counter(
        name="loom.upstream_budget.store_events",
        callbacks=[store_events],
        description="Budget store events in a process, by event: conflict (a write lost to "
        "another), contended (a draw left undecided), unavailable (no answer) or "
        "unwritten_report (an observation not stored)",
        unit="{event}",
    )


def _init_field_class_instruments(meter: Any) -> None:
    """The field-class masking instrument (docs/architecture/sharing.md, Field classes)."""
    global _masked_values
    # Its `class` values are the built-in classes and at most 64 custom ones.
    _masked_values = meter.create_counter(
        name="loom.read.masked_values",
        description=(
            "Values a read served as masked because the caller's access does not include"
            " their field class, by class and surface: one per hidden cell and one per"
            " text field whose spellings of a hidden value were replaced"
        ),
        unit="1",
    )


def _init_live_instruments(meter: Any) -> None:
    """The live broker's instruments. `kind` is the engine (or a re-read leg's source
    kind), `state` the leg's or breaker's state, `reason` the leg's from a closed set:
    never a registration, a source name or an org. A leg or transition under private
    work, such as a connected source's search, is not counted (`public_only`)."""
    global _live_legs, _live_leg_duration, _live_breaker_transitions, _live_cache
    global _live_check_failures, _live_registrations_unsafe, _live_registrations_tier_held
    global _live_owner_notices, _live_proven
    global _live_verifies, _live_cancels, _live_handle_refusals, _fetch_fresh
    _live_legs = meter.create_counter(
        name="loom.live.legs",
        description="Live legs the broker ran, by kind, final state and reason",
        unit="1",
    )
    _live_leg_duration = meter.create_histogram(
        name="loom.live.leg_duration",
        description="Seconds from a live run's start to each leg's end, by kind and state",
        unit="s",
        explicit_bucket_boundaries_advisory=_LIVE_LEG_BOUNDS,
    )
    # A registration that keeps failing opens its breaker again after each cooldown, so a
    # rising count of `open` names an upstream that stays down.
    _live_breaker_transitions = meter.create_counter(
        name="loom.live.breaker_transitions",
        description="Live breaker transitions in a process, by kind and the state entered",
        unit="1",
    )
    # A low share of hits beside misses says the operations' cache times, or the
    # registrations' permission lag, are shorter than the reads' repeat interval; a high
    # share of `left` beside `shared` says upstream calls outlast the legs that join them.
    _live_cache = meter.create_counter(
        name="loom.live.cache",
        description=(
            "Live legs looked up in a process's result cache, by outcome: hit, miss, shared"
            " (served by an identical leg in flight), left (stopped waiting for it) or stored"
        ),
        unit="1",
    )
    # `reason` is a checklist item's code, or `timeout` for a run cut at its bound.
    _live_check_failures = meter.create_counter(
        name="loom.live.check_failures",
        description="Failing items of live source checklist runs, by item, and runs cut at "
        "their bound (timeout)",
        unit="1",
    )
    # Set by the check worker's pass, on the process that holds the workers lease; 0 on
    # one that lost it.
    _live_registrations_unsafe = meter.create_gauge(
        name="loom.live.registrations_unsafe",
        description="Live sources that do not serve: refused by their last checklist run, or "
        "ready with no passing run within live_registration_check_max_age_s",
        unit="{registration}",
    )
    # Set beside it: a changed deployment tier stops every source of another tier at once.
    _live_registrations_tier_held = meter.create_gauge(
        name="loom.live.registrations_tier_held",
        description="Live sources whose environment tier differs from the deployment's with "
        "no override for the pair, so they serve no call",
        unit="{registration}",
    )
    _live_owner_notices = meter.create_counter(
        name="loom.live.owner_notices",
        description="Notices to a live source's owners, by kind: a source its checklist refused "
        "(refused), or operations whose golden-parameter probe turned failing (probe_failing)",
        unit="1",
    )
    # A rising share of `skipped` beside `kept` says cited statements leave no record:
    # their answers read live results not every reader of the namespace reads, their
    # askers may not write the namespace or the labels of their writes name a person or
    # a namespace, their sources are gone or not ClickHouse, or their records cannot be
    # stored. A rising `unproposable` says shapes past the promotion thresholds hold no
    # operation a spec takes.
    _live_proven = meter.create_counter(
        name="loom.live.proven",
        description="Proven queries, by result: a cited statement kept as a record (kept) or "
        "not (skipped), a record a refused statement was offered (returned), or a statement "
        "shape proposed as a named operation (proposed) or not (unproposable)",
        unit="1",
    )
    # Every `fresh.verify` outside private work. A rising share of `unavailable` or
    # `rate_limited` beside the item states says more fresh reads end with no current
    # state read: the upstream fails, or its budget holds the calls.
    _live_verifies = meter.create_counter(
        name="loom.live.verifies",
        description=(
            "Fresh reads of one cited item, by its source kind and outcome: the item's state"
            " upstream, or why none was read"
        ),
        unit="1",
    )
    # Each document a knowledge.get with `fresh` served, by what its source said now, and
    # each entity, by whether its live call answered. Beside `loom.live.verifies`, which
    # counts the reads, it says how often an agent's stored copy had changed, and counts
    # the documents and entities no read was made for.
    _fetch_fresh = meter.create_counter(
        name="loom.fetch.fresh_total",
        description=(
            "Documents and entities a knowledge.get with fresh served, by outcome: changed or"
            " unchanged, the state of one no longer present upstream, ok for an entity whose"
            " live call answered, or why the source was not read"
        ),
        unit="1",
    )
    # A rising share of `confirmed="false"` says statements stopped at their deadline
    # are not proven stopped on the source: the kill found nothing (the statement had
    # ended), or the source refused it.
    _live_cancels = meter.create_counter(
        name="loom.live.cancel_total",
        description=(
            "Live statements Loom killed at their deadline, by whether the source confirmed"
            " the kill"
        ),
        unit="1",
    )
    # A rising count of `org_bytes` says an org pages large results more than
    # live_handle_max_bytes_per_org holds; `fleet` counts only during a rolling upgrade.
    _live_handle_refusals = meter.create_counter(
        name="loom.live.handle_refusals",
        description=(
            "Live results cut to a reply budget whose rest was not stored, by reason: the org"
            " holds live_handle_max_bytes_per_org (org_bytes), or not every server runs this"
            " version yet (fleet)"
        ),
        unit="1",
    )


def _init_assistant_instruments(meter: Any) -> None:
    """The native assistant's instruments."""
    global _assistant_refusals, _assistant_cost_status, _assistant_first_step
    global _assistant_turn_key_unchecked, _assistant_duplicate_turns
    global _assistant_wrap_ups, _assistant_recoverable, _answer_record_failures
    global _answer_support, _answer_feedback, _assistant_charts_dropped
    global _assistant_sink_withheld, _answer_judgments, _quote_checks
    # Every error the assistant answers, on assistant.ask and on its chat route, before
    # its answer or inside its stream: a rise of one reason names what to fix (a bound,
    # a provider, a grant) without reading the ledger.
    _assistant_refusals = meter.create_counter(
        name="loom.assistant.refusals",
        description=(
            "Errors the native assistant answered, by reason (the error's detail.reason;"
            " none for no reason, other for one the assistant's table does not name)"
        ),
        unit="1",
    )
    # Every answer that ended, by how sure its reported cost is: a rise of `estimated`
    # says provider usage went missing, one of `unknown` a cost sum that is not finite (an
    # unpriced route fails its first model turn and completes no answer). A mirrored
    # answer's work is private, so it is not counted.
    _assistant_cost_status = meter.create_counter(
        name="loom.assistant.cost_status",
        description=(
            "Answers the native assistant completed, by the status of their cost"
            " (reported, estimated or unknown)"
        ),
        unit="1",
    )
    # How long a person watching a streamed answer waits for its first progress line.
    _assistant_first_step = meter.create_histogram(
        name="loom.assistant.first_step_ms",
        description=(
            "Milliseconds from a streamed native assistant answer's opening to its first step"
        ),
        unit="ms",
    )
    # Answers with a turn key that ran without the check: a rise says the lease or the
    # idempotency store stopped answering, and duplicates may have run meanwhile.
    _assistant_turn_key_unchecked = meter.create_counter(
        name="loom.assistant.turn_key_unchecked",
        description="Answers with a turn key that ran because the claim store could not answer",
        unit="1",
    )
    # Requests refused because their turn key's answer was running or completed: a
    # client that resends while its first request still runs shows as `running`.
    _assistant_duplicate_turns = meter.create_counter(
        name="loom.assistant.duplicate_turns",
        description=(
            "Answer requests refused because their turn key's answer was running or"
            " completed, by state"
        ),
        unit="1",
    )
    # Answers asked to finish from what they held before a hard budget ended them, by the
    # budget that asked: a rise of one names the bound questions keep running into.
    _assistant_wrap_ups = meter.create_counter(
        name="loom.assistant.wrap_ups",
        description=(
            "Native assistant answers asked to finish from the evidence they held, by the"
            " budget that asked (steps, tool_calls, tokens, cost or time)"
        ),
        unit="1",
    )
    # Tool calls refused as the model can correct and shown to it, by Loom's code: a rise
    # of one names the argument the model keeps getting wrong.
    _assistant_recoverable = meter.create_counter(
        name="loom.assistant.recoverable",
        description=(
            "Native assistant tool calls refused as the model can correct, by the refusal's code"
        ),
        unit="1",
    )
    # An answer that streamed whole but left no record to label: no folded asker, a live
    # replica below the record's migration, a timeout or a failed insert.
    _answer_record_failures = meter.create_counter(
        name="loom.answer.record_failures",
        description="Finished assistant answers whose feedback record was not written",
        unit="1",
    )
    # Every answer whose checks ran: the share that is unsupported or failed a citation or
    # name check is what LoomAnswerQualityShift compares across a build or settings change.
    _answer_support = meter.create_counter(
        name="loom.answer.support",
        description=(
            "Assistant answers whose checks ran, by support grade, whether a citation or a"
            " name failed its check, and whether the answer abstained"
        ),
        unit="{answer}",
    )
    _answer_feedback = meter.create_counter(
        name="loom.answer.feedback",
        description="Labels written on assistant answers, by label and labeler kind",
        unit="{label}",
    )
    # Charts answers declared and left out, by why: a rise of one names the limit or the
    # receipt rule answers keep running into.
    _assistant_charts_dropped = meter.create_counter(
        name="loom.assistant.charts_dropped",
        description=(
            "Charts native assistant answers declared and left out, by reason (unknown_receipt,"
            " missing_column, non_numeric, too_many_points, too_many_series, too_many_charts,"
            " rows_cut or screened)"
        ),
        unit="1",
    )
    # Items of tool results withheld from an answer that goes beyond its asker, by the
    # item's label, and results not read for its audience: a rise of one names what the
    # audience's reads keep serving.
    _assistant_sink_withheld = meter.create_counter(
        name="loom.assistant.sink_withheld",
        description=(
            "Items of native assistant tool results withheld from an answer for an audience,"
            " by audience label (restricted, group and user for a label that names one,"
            " other for one this build does not know); no_echo counts a content result not"
            " read for the audience, once"
        ),
        unit="1",
    )
    _answer_judgments = meter.create_counter(
        name="loom.answer_judge.judgments",
        description=(
            "Finished assistant answers the online judge graded or left ungraded, by outcome"
            " and the reason it left one"
        ),
        unit="{answer}",
    )
    # Each check of a citation's quote (a provider citation span's included), and each
    # citation `require_quotes` refused for carrying none: a rise of `not_found` says
    # answers quote what they did not read.
    _quote_checks = meter.create_counter(
        name="loom.assistant.quote_checks",
        description=(
            "Assistant citation quotes checked, by result (found, not_found, length, required)"
        ),
        unit="1",
    )


# `authorized_party`: a token that misses one of its end-user issuer's required claims.
# `dpop_proof_required`: a token bound to a proof key sent without `Authorization: DPoP` and
# a proof; `dpop_proof_invalid`: its proof refused, or a bearer token sent under DPoP.
# `bot_flags_pending`: a bot's flag this server does not enforce (503). `grants_only`: a
# grants-only bot's op or route, the person erasure's preview and export included;
# `grants_only_read`: its other op calls that answer content, a write such as `memory.set`
# included, answered as a missing namespace (server/auth/bot_flags.py).
# `delegation_inactive`: a delegation token while delegation is off or its bot or person is
# no longer active (server/auth/consent.py);
# `delegation_route`: one on a route its consent does not bound (server/auth/bearer.py).
AUTH_REFUSAL_REASONS = (
    "missing",
    "malformed",
    "expired",
    "revoked",
    "invalid",
    "unavailable",
    "authorized_party",
    "bot_flags_pending",
    "grants_only",
    "grants_only_read",
    "delegation_inactive",
    "delegation_route",
    "dpop_proof_required",
    "dpop_proof_invalid",
    "audience_bound",
    "audience_unsupported",
    "audience_required",
)
# `loom.auth.security_events`' outcomes.
SECURITY_EVENT_OUTCOMES = ("applied", "ignored", "unverifiable", "unavailable")
AUTH_REFUSAL_TRANSPORTS = ("http", "mcp", "scim")
# The transports of a request metric; anything else is counted as the last.
TRANSPORTS = ("http", "mcp", "other")
# `op`: a request whose verified twin writes a ledger row the request metrics count.
SURFACES = ("op", "other")
# The 503s ModelMaintenanceMiddleware and RetirementMiddleware answer with.
PROCESS_REFUSAL_CODES = (
    "AUTH_UNAVAILABLE",
    "CONFIG_DRIFT",
    "MODEL_CHANGE_IN_PROGRESS",
    "GATEWAY_REQUIRED",
    "PROCESS_STOPPING",
)


def auth_refusal_reason(error: BaseException | None) -> str:
    """The bounded reason for a refused bearer: `missing` when there was
    none, else the `reason` its TokenError was raised with (a `LoomServerError`'s
    `detail.reason`), or `invalid` for one outside `AUTH_REFUSAL_REASONS`."""
    if error is None:
        return "missing"
    reason = getattr(error, "reason", None) or (getattr(error, "extra", None) or {}).get("reason")
    return str(reason) if reason in AUTH_REFUSAL_REASONS else "invalid"


@public_only
def record_auth_refusal(
    error: BaseException | None, *, transport: str, surface: str = "other", n: int = 1
) -> None:
    """`n` ticks of `loom.auth.refusals`, and one of `loom.auth.delegation` for a
    delegation token's own refusal: `inactive` for `delegation_inactive`, `unavailable` for
    a 503 its checks raised (`AuthUnavailable.delegation`). Counted where the refusal is
    answered, so a request the tenancy middleware passed on after the same refusal counts
    once, and a caller that swallows it (`/v1/health`) counts none. Never raises."""
    reason = auth_refusal_reason(error)
    if reason == "delegation_inactive":
        record_delegation(outcome="inactive")
    elif getattr(error, "delegation", False):
        record_delegation(outcome="unavailable")
    if _auth_refusals is None:
        return
    try:
        _auth_refusals.add(
            n,
            attributes={
                "reason": reason,
                "loom.transport": transport,
                "loom.surface": surface if surface in SURFACES else "other",
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_assistant_refusal(reason: str) -> None:
    """One tick of `loom.assistant.refusals`; `reason` is already a bounded label.
    Never raises."""
    if _assistant_refusals is None:
        return
    try:
        _assistant_refusals.add(1, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_turn_key_unchecked() -> None:
    """One tick of `loom.assistant.turn_key_unchecked`. Never raises."""
    if _assistant_turn_key_unchecked is None:
        return
    try:
        _assistant_turn_key_unchecked.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_duplicate_turn(state: str) -> None:
    """One tick of `loom.assistant.duplicate_turns`; `state` is `running` or
    `completed`. Never raises."""
    if _assistant_duplicate_turns is None:
        return
    try:
        _assistant_duplicate_turns.add(1, attributes={"state": state})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_assistant_cost_status(status: str) -> None:
    """One tick of `loom.assistant.cost_status`; `status` is a `CostStatus`. Never
    raises."""
    if _assistant_cost_status is None:
        return
    try:
        _assistant_cost_status.add(1, attributes={"status": status})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_assistant_wrap_up(trigger: str) -> None:
    """One tick of `loom.assistant.wrap_ups`; `trigger` is a `budgets.WrapTrigger`. Never
    raises."""
    if _assistant_wrap_ups is None:
        return
    try:
        _assistant_wrap_ups.add(1, attributes={"trigger": trigger})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_assistant_recoverable(code: str) -> None:
    """One tick of `loom.assistant.recoverable`; `code` is a Loom error code, which bounds
    the label. Never raises."""
    if _assistant_recoverable is None:
        return
    try:
        _assistant_recoverable.add(1, attributes={"code": code})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_assistant_chart_dropped(reason: str) -> None:
    """One tick of `loom.assistant.charts_dropped`; `reason` is a chart's `DropReason`,
    which bounds the label. Never raises."""
    if _assistant_charts_dropped is None:
        return
    try:
        _assistant_charts_dropped.add(1, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — a metric must not fail an answer
        pass


@public_only
def record_assistant_sink_withheld(labels: Sequence[str]) -> None:
    """One tick of `loom.assistant.sink_withheld` per entry of `labels`, by the entry: a
    withheld item's bounded label (`sink.metric_label`), or `no_echo` for a whole result.
    Never raises."""
    if _assistant_sink_withheld is None:
        return
    try:
        for label, n in Counter(labels).items():
            _assistant_sink_withheld.add(n, attributes={"label": label})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_assistant_first_step(ms: int) -> None:
    """One reading of `loom.assistant.first_step_ms`. Never raises."""
    if _assistant_first_step is None:
        return
    try:
        _assistant_first_step.record(ms)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_answer_record_failure() -> None:
    """One tick of `loom.answer.record_failures`. Never raises."""
    if _answer_record_failures is None:
        return
    try:
        _answer_record_failures.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


# The answer counters' closed attribute values; any other value counts as the fallback its
# recorder names.
_SUPPORT_GRADES = frozenset({"supported", "unsupported", "unchecked", "none"})
_FEEDBACK_LABELS = frozenset(
    {"correct", "partly_correct", "wrong", "unsure", "retracted", "unknown"}
)
_LABELER_KINDS = frozenset({"person", "automation", "judge"})
# Why the online judge left an answer ungraded (`answer_judge.SkipReason`).
_JUDGE_SKIPS = frozenset(
    {
        "rate",
        "unready",
        "no_consent",
        "gated",
        "cap",
        "gone",
        "too_large",
        "held",
        "queue_full",
        "error",
    }
)


@public_only
def record_answer_support(*, grade: str, check_failed: bool, abstain: bool) -> None:
    """One tick of `loom.answer.support` for an answer whose checks ran: its support
    `grade` (`unchecked` for one outside the closed set), whether a citation or a name
    failed its check, and whether it abstained. Never raises."""
    if _answer_support is None:
        return
    try:
        _answer_support.add(
            1,
            attributes={
                "grade": grade if grade in _SUPPORT_GRADES else "unchecked",
                "check_failed": "true" if check_failed else "false",
                "abstain": "true" if abstain else "false",
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_answer_feedback(*, label: str, labeler_kind: str) -> None:
    """One tick of `loom.answer.feedback` for a label written; a label or labeler kind
    outside its closed set counts as `other`. Never raises."""
    if _answer_feedback is None:
        return
    try:
        _answer_feedback.add(
            1,
            attributes={
                "label": label if label in _FEEDBACK_LABELS else "other",
                "labeler_kind": labeler_kind if labeler_kind in _LABELER_KINDS else "other",
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_answer_judgment(*, outcome: str, reason: str) -> None:
    """One tick of `loom.answer_judge.judgments`: `judged` with no reason, or `skipped`
    with why (`error` for a reason outside the closed set). Never raises."""
    if _answer_judgments is None:
        return
    try:
        judged = outcome == "judged"
        _answer_judgments.add(
            1,
            attributes={
                "outcome": "judged" if judged else "skipped",
                "reason": "" if judged else (reason if reason in _JUDGE_SKIPS else "error"),
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_quote_check(result: str) -> None:
    """One tick of `loom.assistant.quote_checks`; `result` is `found`, `not_found`,
    `length` or `required`. Never raises."""
    if _quote_checks is None:
        return
    try:
        _quote_checks.add(1, attributes={"result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_process_refusal(code: str, *, transport: str, surface: str) -> None:
    """One tick of `loom.process.refusals`. Never raises."""
    if _process_refusals is None:
        return
    try:
        _process_refusals.add(
            1,
            attributes={
                "loom.error_code": code,
                "loom.transport": transport if transport in TRANSPORTS else "other",
                "loom.surface": surface if surface in SURFACES else "other",
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_egress_refused(host: str, *, mode: str, component: str) -> None:
    """One tick of `loom.egress.refused`; `host` is already bounded. Never raises."""
    if _egress_refused is None:
        return
    try:
        _egress_refused.add(1, attributes={"host": host, "mode": mode, "component": component})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_agent_provisioned(*, outcome: str) -> None:
    """One tick of `loom.auth.agents_provisioned`; `outcome` is made or at_cap.
    Never raises."""
    if _agents_provisioned is None:
        return
    try:
        _agents_provisioned.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_delegation(*, outcome: str) -> None:
    """One tick of `loom.auth.delegation`; `outcome` is link_issued, approved, renewed,
    denied, hint_mismatch, issued, member_issued, bound (beside issued), refused,
    audience_not_permitted, audience_ambiguous, not_member, opted_out, person_unknown,
    inactive or unavailable. Never raises."""
    if _delegation is None:
        return
    try:
        _delegation.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


# The outcomes `loom.identity.members_in` counts.
MEMBERS_IN_OUTCOMES = ("all", "not_all", "not_registered", "rate_limited", "unavailable")


@public_only
def record_members_in(outcome: str) -> None:
    """One tick of `loom.identity.members_in`; `outcome` is one of `MEMBERS_IN_OUTCOMES`.
    Never raises."""
    if _members_in is None:
        return
    try:
        _members_in.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


# The outcomes `loom.read.audience` counts.
READ_AUDIENCE_OUTCOMES = ("served", "withheld", "refused", "unreadable", "groups_capped")


@public_only
def record_read_audience(outcome: str) -> None:
    """One tick of `loom.read.audience`; `outcome` is one of `READ_AUDIENCE_OUTCOMES`.
    Never raises."""
    if _read_audience is None:
        return
    try:
        _read_audience.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


CODE_AUDIENCE_CONFIG_OUTCOMES = (
    "applied",
    "nothing",
    "drift",
    "leasebusy",
    "leaseunavailable",
    "leaselost",
    "error",
)


@public_only
def record_code_audience_config(outcome: str) -> None:
    """One tick of `loom.code.audience_config`; `outcome` is one of
    `CODE_AUDIENCE_CONFIG_OUTCOMES`. Never raises."""
    if _code_audience_config is None:
        return
    try:
        _code_audience_config.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_security_event(*, outcome: str) -> None:
    """One tick of `loom.auth.security_events`; `outcome` is one of
    SECURITY_EVENT_OUTCOMES. Never raises."""
    if _security_events is None:
        return
    try:
        _security_events.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_masked_values(*, cls: str, surface: str, n: int) -> None:
    """`n` on `loom.read.masked_values`; `surface` is `search`, `fetch`, `list`, `grep`,
    `outline`, `synthesize`, `download`, `live`, `ingest_status`, `dataset`, `covering`,
    `for_file`, `citations`, `corrections`, `metadata`, `draft` or `aggregate`. Never
    raises."""
    if _masked_values is None or n <= 0:
        return
    try:
        _masked_values.add(n, attributes={"class": cls, "surface": surface})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_jit_org_created() -> None:
    """One tick of `loom.signin.jit_orgs_created`. Never raises."""
    if _jit_orgs_created is None:
        return
    try:
        _jit_orgs_created.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_identity_index_skip() -> None:
    """One tick of `loom.identity_index.posts_skipped`. Never raises."""
    if _identity_index_skips is None:
        return
    try:
        _identity_index_skips.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_org_signup() -> None:
    """One tick of `loom.signup.orgs_created`. Never raises."""
    if _orgs_signed_up is None:
        return
    try:
        _orgs_signed_up.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_search_quality(
    op_name: str,
    *,
    namespace: str,
    result: Any,
    transport: str = "http",
    query: str = "",
    org: str = "",
) -> None:
    """Emit retrieval-quality metrics from a search response.

    Duck-typed on the response rather than keyed to an op name, so
    `memory.search`, `memory.search_trace` and any future search-shaped op are
    all covered without a branch per op. Never raises: a telemetry bug must
    not fail a served request.

    Deliberately NOT gated on the domain instruments existing. Those are created
    only under `exporter_mode == "ch"`, but span export is configured
    independently — returning early when they are None would leave OTLP
    deployments with no `loom.search.*` span attributes at all, and the
    documented "show me the searches that abstained" query would return zero
    rows. Span attribution runs first; the metric
    recording below is what checks for instruments.
    """
    try:
        get = result.get if isinstance(result, dict) else lambda k, d=None: getattr(result, k, d)
        hits = get("results", None)
        if op_name not in _SEARCH_OPS or not isinstance(hits, list):
            return  # not a search op, or not a list of hits

        attrs = {
            "loom.operation": op_name,
            "loom.transport": transport if transport in ("http", "mcp") else "other",
        }

        # ---- Phase 1: parse. No emission, so a shape surprise cannot cost us
        # the span attribution below.
        conf = get("retrieval_confidence", None)
        conf_f = float(conf) if isinstance(conf, (int, float)) else None

        # Best distance among hits whose `distance` is ACTUALLY a cosine.
        # `distance` is overloaded: record-plane rows store
        # max(0, 1 - lexical_rank_score) — token overlap — and injected
        # computed/derived evidence rows hardcode distance=0.0, i.e. a perfect
        # 1.0. A plain min over every hit would report near-perfect quality for
        # searches that abstained, and every aggregational query would record
        # exactly 1.0, pinning the decile buckets in the top bin so the panel
        # that exists to catch degradation would read healthy.
        best_distance = None
        per_plane: dict[str, int] = {}
        for h in hits:
            get_h = h.get if isinstance(h, dict) else lambda k, d=None, _h=h: getattr(_h, k, d)
            src = str(get_h("source", "") or "") or "unknown"
            per_plane[src[:32]] = per_plane.get(src[:32], 0) + 1
            if src not in _COSINE_PLANES:
                continue
            d = get_h("distance")
            if isinstance(d, (int, float)) and (best_distance is None or d < best_distance):
                best_distance = float(d)
        top_sim = (1.0 - best_distance) if best_distance is not None else None
        if top_sim is None:
            # code.search: its units carry a fused RRF `score`, not a cosine
            # distance, so the per-hit walk above finds nothing. The handler
            # exposes the top vector-leg cosine at response level instead;
            # without this fallback the retrieval-quality panel and its
            # alert would be blind to the whole code plane.
            rt = get("top_similarity")
            if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt > 0:
                top_sim = float(rt)

        abstained = bool(get("abstain", False))
        reason = str(get("abstain_reason", "") or "unspecified")[:48]
        code = ""
        if abstained:
            # The metric label MUST be the bounded code, never the prose reason:
            # `abstain_reason` interpolates the similarity and threshold values,
            # so every distinct float would mint a new series — truncating the
            # string bounds its length, not its cardinality. Classify by prefix
            # for a response without `abstain_code`.
            code = str(get("abstain_code", "") or "")
            if code not in (
                "no_match",
                "below_threshold",
                "low_calibrated_confidence",
                "entity_absent",
                "not_covered",
                "page_expired",
            ):
                if reason.startswith("no memories matched"):
                    code = "no_match"
                elif reason.startswith("top hit similarity"):
                    code = "below_threshold"
                elif reason.startswith("calibrated retrieval confidence"):
                    code = "low_calibrated_confidence"
                else:
                    code = "unspecified"

        # Assists are recorded into SearchContext.actual_work and reach the
        # response inside `retrieval_work`.
        work = get("retrieval_work", None)
        if not isinstance(work, dict):
            work = {}

        def _flag(*keys: str) -> bool:
            """True if any key is a truthy bool or a non-zero call counter."""
            for k in keys:
                v = work.get(k)
                if isinstance(v, bool) and v:
                    return True
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    return True
            return False

        assists = {
            "hyde": _flag("hyde_initial_used", "llm_hyde_calls"),
            "rerank": _flag("inline_rerank_used", "external_rerank_used"),
            "iterative_judge": _flag("llm_iterative_judge_calls"),
            # code.ask / code.search expand=true: LLM identifier proposal
            "query_expand": _flag("llm_query_expand_calls"),
        }
        used = [kind for kind, on in assists.items() if on]

        # ---- Phase 2: span attribution, FIRST, as the docstring promises.
        # Deliberately not gated on the domain instruments: those exist only
        # under exporter_mode == "ch", while span export is configured
        # independently, and the span is the only per-request record the
        # documented drill-downs can use.
        from server.observability import otel as _otel

        _otel.set_search_attributes(
            hits=len(hits),
            confidence=conf_f,
            top_similarity=top_sim,
            abstain=abstained,
            abstain_reason=reason if abstained else "",
            assists=used,
        )

        # Langfuse scores, from the same parsed values. Fire-and-forget: enqueued
        # onto a bounded queue and posted by a background task, so a slow or down
        # Langfuse cannot add latency to a search. Placed with span attribution
        # rather than with the metrics below because, like the span, it is
        # per-request and does not depend on the domain instruments existing.
        try:
            from server.observability import langfuse_scores as _scores

            _scores.record_search_scores(
                confidence=conf_f,
                top_similarity=top_sim,
                abstained=abstained,
                abstain_code=code,
                namespace=_short_label(namespace),
            )
        except Exception:  # noqa: BLE001 — scores are additive; never fail a search
            pass

        # Independent judging of a sampled fraction. Here, not at the transports,
        # because this function is already the single funnel both of them call and
        # it has the parsed hits in hand — a second call site would drift.
        #
        # Off unless `retrieval_judge_sample_rate` > 0. Queued, never awaited: it
        # is an LLM call and this runs inside the request.
        try:
            if query:
                from server.observability import langfuse_scores as _sc
                from server.observability import retrieval_judge as _judge

                tid = _sc._current_trace_id()
                if tid:
                    _judge.submit(
                        trace_id=tid,
                        query=query,
                        hits=hits,
                        org=org,
                        # The whole name, uncut: the judge's call is consented, judged
                        # and metered by it.
                        namespace=namespace or "-",
                    )
        except Exception:  # noqa: BLE001 — judging is additive
            pass

        # ---- Phase 3: metrics. Each instrument is guarded individually.
        if _search_results is not None:
            _search_results.record(len(hits), attributes=attrs)
        if conf_f is not None and _search_confidence is not None:
            _search_confidence.record(conf_f, attributes=attrs)
        if top_sim is not None and _search_top_similarity is not None:
            _search_top_similarity.record(top_sim, attributes=attrs)
        if abstained and _search_abstain is not None:
            _search_abstain.add(1, attributes={**attrs, "reason": code})
        if _search_plane_hits is not None:
            for plane, n in per_plane.items():
                _search_plane_hits.add(n, attributes={**attrs, "plane": plane})
        if _search_assist is not None:
            for kind in used:
                _search_assist.add(1, attributes={**attrs, "kind": kind})

    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_judged_relevance(*, relevance: float, verdict: str, scheme: str = "") -> None:
    """Record the independent judge's verdict for one sampled search.

    Called from the judge's background worker, not the request path. The verdict
    label is bounded to the judge's four categories — it is derived from model
    output, so an unbounded label here would let an LLM mint metric series.

    `scheme` names how `relevance` was DERIVED, so points from different
    scoring schemes are never averaged together; a point with no `scheme`
    attribute (`Attributes['scheme'] = ''`) has none.

    A bounded constant defined in code, not model output — so it does not
    reopen the cardinality hole the verdict label is careful about.
    """
    try:
        attrs: dict[str, str] = {}
        if scheme:
            attrs["scheme"] = scheme[:40]
        if _search_judged_relevance is not None:
            _search_judged_relevance.record(max(0.0, min(1.0, float(relevance))), attributes=attrs)
        if _search_judge_verdict is not None:
            bounded = (
                verdict
                if verdict in ("answers", "partial", "off_topic", "empty")
                else "unspecified"
            )
            _search_judge_verdict.add(1, attributes={**attrs, "verdict": bounded})
    except Exception:  # noqa: BLE001 — telemetry must never break the judge
        pass


@public_only
def record_cost(
    op_name: str,
    *,
    cost_usd: float,
    embed_tokens: int,
    llm_input_tokens: int,
    llm_output_tokens: int,
) -> None:
    """Emit spend and token counters for one operation.

    Cost already lands in `loom.agent_events.upstream_cost_usd`, which cost.summary
    reads. It is not the billing record: its queue drops rows when full or when a flush
    fails, and billing reads `loom.usage_meter` (`usage_meter`). This exists so cost sits
    in the SAME store as latency and retrieval quality: answering "the p99 doubled and
    spend tripled — same cause?" should not require joining a CH table against a
    metrics backend. Counters here are for trend and alerting, not invoicing.

    Called from `observability/ledger.emit_agent_event`, which both the HTTP and MCP
    transports funnel through, so one hook covers every op on both interfaces.
    """
    if _op_cost is None:
        return
    try:
        attrs = {"loom.operation": op_name}
        # Skip zero-cost ops entirely: most operations touch no upstream, and
        # emitting a 0 for each would triple the series count for no signal.
        if cost_usd > 0:
            _op_cost.add(float(cost_usd), attributes=attrs)
        if embed_tokens:
            _op_tokens.add(int(embed_tokens), attributes={**attrs, "kind": "embed"})
        if llm_input_tokens:
            _op_tokens.add(int(llm_input_tokens), attributes={**attrs, "kind": "llm_input"})
        if llm_output_tokens:
            _op_tokens.add(int(llm_output_tokens), attributes={**attrs, "kind": "llm_output"})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _tracker_instruments(meter: Any) -> tuple[Any, Any, Any]:
    """One tracker-source read per planned section of tracker.answer: served | empty |
    tracker_unavailable | restricted_required | not_provided, by template — the rate of
    `tracker_unavailable` per template is what says a budget is wrong; `empty` per template
    says a statement is wrong — the read's wall time by template (a section that
    read nothing has none), and each section or part a source could not provide, by
    template and part, which says what a source's data lacks."""
    sections = meter.create_counter(
        name="loom.tracker.sections",
        description="tracker.answer sections by template and status",
        unit="1",
    )
    section_ms = meter.create_histogram(
        name="loom.tracker.section_ms",
        description="Wall time of one tracker.answer section's read, by template",
        unit="ms",
    )
    not_provided = meter.create_counter(
        name="loom.tracker.template_not_provided",
        description="tracker.answer sections and parts a source could not provide, "
        "by template and part",
        unit="1",
    )
    return sections, section_ms, not_provided


@public_only
def record_tracker_section(*, template: str, status: str, ms: float, restricted: bool) -> None:
    """One tracker.answer section: its template, its status and the time its read
    took. Labels are bounded: templates come from the
    catalogue, statuses from a fixed set; no namespace, no question text."""
    if _tracker_sections is None:
        return
    try:
        attrs = {
            "loom.tracker.template": template,
            "loom.tracker.status": status,
            "loom.tracker.restricted": "1" if restricted else "0",
        }
        _tracker_sections.add(1, attributes=attrs)
        unread = ("restricted_required", "not_provided", "planned")
        if _tracker_section_ms is not None and status not in unread:
            _tracker_section_ms.record(float(ms), attributes={"loom.tracker.template": template})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_tracker_not_provided(*, template: str, part: str) -> None:
    """One tracker.answer section (`part` "") or part of one that the source could not
    provide. Labels are bounded: the template and its parts come from the catalogue;
    no namespace, no source name."""
    if _tracker_not_provided is None:
        return
    try:
        _tracker_not_provided.add(
            1, attributes={"loom.tracker.template": template, "loom.tracker.part": part}
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _init_tracker_check_instruments(meter: Any) -> None:
    """The tracker source check's instruments."""
    global _tracker_edges_dropped
    # Edges of a check's sample whose end matches no item row, by the reason of the first
    # unmatched end: issue, change, restricted or unknown_type. Only the admin check
    # counts them; a read drops such an edge uncounted.
    _tracker_edges_dropped = meter.create_counter(
        name="loom.tracker.edges_dropped",
        description="Dangling edges a tracker source check found in its sample, by reason",
        unit="1",
    )


@public_only
def record_tracker_edges_dropped(*, reason: str, n: int) -> None:
    """`n` dangling edges of one check's sample under `reason`. The label is bounded: four
    reasons, no namespace, no source name."""
    if _tracker_edges_dropped is None or n <= 0:
        return
    try:
        _tracker_edges_dropped.add(int(n), attributes={"loom.tracker.reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_coverage(op: str, cov: Coverage) -> None:
    """One `loom.search.coverage_incomplete` count per distinct reason of an answer of
    `op` whose coverage is not complete: `leg_<state>` for a selected leg not searched
    (`leg_not_ready` for one not ready yet), `source_<state>` for a source not current,
    `connect_to_read` and `source_withheld` for a source that served the caller nothing,
    `withheld_<reason>` for copies left out. Labels are bounded: the op is one of the
    search ops, the reasons come from the coverage vocabularies. Never raises."""
    if _search_coverage_incomplete is None or cov.complete:
        return
    try:
        for reason in coverage_reasons(cov):
            _search_coverage_incomplete.add(1, attributes={"loom.operation": op, "reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_reply_cut(op_class: str, reason: str) -> None:
    """One `loom.reply.cut` count for a reply cut to its budget: `op_class` is the shape
    the op declares (`items`, `rows`, `ranges`, `self`) or `default`, `reason`
    `reply_budget` or `transport_ceiling`. Never raises."""
    if _reply_cut is None:
        return
    try:
        _reply_cut.add(1, attributes={"op_class": op_class, "reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_search_collapsed(folded: Mapping[str, int]) -> None:
    """The document hits one answer serves folded into another, by reason: `same_text`,
    `same_link` or `replaced` for a copy in a hit's `alternates` (`dedupe`), `document`
    for another passage of the hit's document (`collapse_documents`). Counts only;
    never raises."""
    if _search_collapsed is None:
        return
    try:
        for reason, n in folded.items():
            if n > 0:
                _search_collapsed.add(n, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def coverage_reasons(cov: Coverage) -> list[str]:
    """Why `cov` is not complete, each reason once, in the block's order."""
    reasons = [
        *(_leg_reason(leg) for leg in selected_legs(cov.legs) if leg.state != "searched"),
        *(f"source_{source.state}" for source in cov.sources if source.state != "current"),
        *(reason for reason in get_args(NoteReason) if getattr(cov, reason)),
        *(f"withheld_{reason}" for reason, n in cov.withheld.items() if n > 0),
    ]
    return list(dict.fromkeys(reasons))


def _leg_reason(leg: LegCoverage) -> str:
    # Advice the pack stopped waiting for counts apart from the legs a deadline or a timeout
    # cut (`leg_cut_off`).
    return "leg_not_ready" if leg.reason == "not_ready" else f"leg_{leg.state}"


UNLISTED_MODEL = "unlisted"


def model_label(model: str) -> str:
    """A model name as a metric label: a model the pricing table lists or the
    deployment's own LLM / fallback / embedding model keeps its name, anything else is
    `unlisted`. A model name can arrive from a request (`memory.ask`'s
    `mid_model`) or a namespace's rerank endpoint, and as a raw label every
    distinct string would mint series."""
    from server.observability.cost_accumulator import PRICE_PER_1K_TOKENS

    name = str(model or "")
    if name in PRICE_PER_1K_TOKENS or name in (
        _settings.llm_model,
        _settings.llm_fallback_model.strip(),
        _settings.embedding_model,
    ):
        return name
    return UNLISTED_MODEL


@public_only
def record_llm_fallback(*, from_model: str, to_model: str, reason: str) -> None:
    """One LLM call answered by the fallback model. Bounded labels: models
    through `model_label`, `reason` from server/llm/fallback.py (an HTTP status
    and the provider's error code, a timeout, a transport error)."""
    if _llm_fallback is None:
        return
    try:
        _llm_fallback.add(
            1,
            attributes={
                "loom.llm.from_model": model_label(from_model),
                "loom.llm.to_model": model_label(to_model),
                "loom.llm.fallback_reason": reason,
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_provider_retry(upstream: str, outcome: str) -> None:
    """One retry decision of a provider call. Bounded labels: `upstream` is a provider id
    (`anthropic`, `openai`, `compatible`, ...), `outcome` one of `sent`, `budget_spent`,
    `share_exhausted`."""
    if _provider_retries is None:
        return
    try:
        _provider_retries.add(1, attributes={"upstream": upstream, "outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _extraction_histograms(meter: Any) -> tuple[Any, Any]:
    """The two build-side histograms: `loom.memory.extraction_yield` (prompt
    tokens per memory written) and the marginal cost of construction —
    provider dollars per row one set_from_messages wrote, by the namespace's
    kind (traffic class), so a change that doubles rows or halves calls moves
    a number an operator watches."""
    extraction_yield = meter.create_histogram(
        name="loom.memory.extraction_yield",
        description="Prompt tokens per memory written by one extraction call",
        unit="1",
    )
    cost_per_row = meter.create_histogram(
        name="loom.extract.cost_per_row_usd",
        description="Upstream USD per memory row written by one extraction, by namespace kind",
        unit="USD",
    )
    return extraction_yield, cost_per_row


@public_only
def record_extract_cost_per_row(*, namespace_kind: str, cost_usd: float, rows: int) -> None:
    """One extraction's provider dollars per row written. A
    call that wrote nothing records its whole cost against one row, as the
    yield histogram does, so a namespace whose extraction writes nothing
    reads as the most expensive, not as free. Bounded label: the class."""
    if _extract_cost_per_row is None:
        return
    try:
        _extract_cost_per_row.record(
            float(cost_usd) / float(max(1, int(rows))),
            attributes={"loom.namespace_kind": str(namespace_kind or "unclassified")[:32]},
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_llm_response_cache(*, model: str, outcome: str) -> None:
    """One LLM call checked against the exact-prompt response cache. Bounded
    labels: the model through `model_label`, `outcome` is hit | miss."""
    if _llm_response_cache is None:
        return
    try:
        _llm_response_cache.add(
            1, attributes={"loom.llm.model": model_label(model), "loom.llm.cache_outcome": outcome}
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_listing_tokens(
    *, toolset: str, profile: str, plane: str, tools: list[dict[str, Any]]
) -> None:
    """One point per `tools/list`: the estimated tokens of `tools`, walked only when the
    point is kept. `toolset` is the resolved listing, a roster or the sorted parts of a
    union of curated rosters joined by `+`; `profile` is the resolved schema profile;
    `plane` is the one plane the listing holds, `code` or `memory`, or '' for every tool
    of its toolset. All three are closed sets."""
    if _listing_tokens is None:
        return
    try:
        _listing_tokens.record(
            estimate_value(tools, item_kind="tool_definition"),
            attributes={"toolset": toolset, "profile": profile, "plane": plane},
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_worker_pass(name: str, *, success: bool, duration_ms: float) -> None:
    """One tick of `loom.worker.passes` + `loom.worker.pass_duration_ms`.

    Called from `server.workers.status.record_pass`. No-op until the meter
    exists (OTel off, CLI process without metrics). Never raises.
    """
    try:
        attrs = {"worker": _short_label(name)}
        if _worker_passes is not None:
            _worker_passes.add(
                1, attributes={**attrs, "outcome": "success" if success else "failure"}
            )
        if _worker_pass_duration is not None:
            _worker_pass_duration.record(float(duration_ms), attributes=attrs)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_audit_recount(*, windows_unsigned: int, notes_unchecked: int) -> None:
    """The audit verifier's recount of the checkpoint chain: `loom.audit.windows_unsigned`
    and `loom.audit.notes_unchecked`, which stand until its next recount. Never raises."""
    try:
        if _audit_windows_unsigned is not None:
            _audit_windows_unsigned.set(windows_unsigned)
        if _audit_notes_unchecked is not None:
            _audit_notes_unchecked.set(notes_unchecked)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_receipts_sealed(count: int) -> None:
    """`loom.audit.receipts_sealed`: the read receipts one new checkpoint sealed. Never
    raises."""
    try:
        if _audit_receipts_sealed is not None and count:
            _audit_receipts_sealed.add(count)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_security_canary_check(check: str, result: str) -> None:
    """One security canary check's result: `loom.security_canary.checks`. `check` is one of
    the canary's fixed names. Never raises."""
    try:
        if _security_canary_checks is not None:
            _security_canary_checks.add(1, attributes={"check": check, "result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_outbound_screen_verdict(verdict: str, kinds: Sequence[str]) -> None:
    """One outbound screen's verdict: one tick of `loom.outbound_screen.verdicts` per
    span kind it found, `kinds` each named once (`none` for a pass). No org, never a term.
    Never raises."""
    try:
        if _outbound_screen_verdicts is not None:
            for kind in kinds:
                _outbound_screen_verdicts.add(1, attributes={"verdict": verdict, "kind": kind})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_outbound_screen_unavailable(reason: str) -> None:
    """One outbound screen that could not run: `loom.outbound_screen.unavailable`, by its
    reason. Never raises."""
    try:
        if _outbound_screen_unavailable is not None:
            _outbound_screen_unavailable.add(1, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_compliance_export(result: str, bytes_: int, seconds: float) -> None:
    """One evidence pack export's end: `loom.compliance.exports`, its bytes and its
    duration. `result`: ok, refused or failed. No org. Never raises."""
    try:
        attributes = {"result": result}
        if _compliance_exports is not None:
            _compliance_exports.add(1, attributes=attributes)
        if _compliance_export_bytes is not None:
            _compliance_export_bytes.record(max(0, int(bytes_)), attributes=attributes)
        if _compliance_export_duration is not None:
            _compliance_export_duration.record(max(0.0, float(seconds)), attributes=attributes)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_live_leg(*, kind: str, state: str, reason: str, seconds: float) -> None:
    """One live leg's end: `loom.live.legs` and `loom.live.leg_duration`. `reason` is
    already bounded. Never raises."""
    try:
        if _live_legs is not None:
            _live_legs.add(1, attributes={"kind": kind, "state": state, "reason": reason})
        if _live_leg_duration is not None:
            _live_leg_duration.record(seconds, attributes={"kind": kind, "state": state})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_live_breaker_transition(*, kind: str, state: str) -> None:
    """One tick of `loom.live.breaker_transitions`. Never raises."""
    if _live_breaker_transitions is None:
        return
    try:
        _live_breaker_transitions.add(1, attributes={"kind": kind, "state": state})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_live_check_failure(*, reason: str) -> None:
    """One tick of `loom.live.check_failures`. Never raises."""
    if _live_check_failures is None:
        return
    try:
        _live_check_failures.add(1, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_upstream_draw(
    *, kind: str, method_class: str, principal_class: str, outcome: str
) -> None:
    """One tick of `loom.upstream_budget.draws`. Never raises."""
    if _upstream_draws is None:
        return
    try:
        _upstream_draws.add(
            1,
            attributes={
                "kind": kind,
                "method_class": method_class,
                "principal_class": principal_class,
                "outcome": outcome,
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_upstream_answer(*, kind: str, method_class: str, throttled: bool, unparsed: int) -> None:
    """What one upstream answer counts: a tick of `loom.upstream_budget.throttles` when it
    was a rate limit, and its unreadable rate-limit headers in
    `loom.upstream_budget.headers_unparsed`. Never raises."""
    try:
        if throttled and _upstream_throttles is not None:
            _upstream_throttles.add(1, attributes={"kind": kind, "method_class": method_class})
        if unparsed and _upstream_headers_unparsed is not None:
            _upstream_headers_unparsed.add(unparsed, attributes={"kind": kind})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_live_registrations_unsafe(count: int) -> None:
    """`loom.live.registrations_unsafe`, as the check worker's pass counted it. Never
    raises."""
    if _live_registrations_unsafe is None:
        return
    try:
        _live_registrations_unsafe.set(int(count))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_live_registrations_tier_held(count: int) -> None:
    """`loom.live.registrations_tier_held`, as the check worker's pass counted it. Never
    raises."""
    if _live_registrations_tier_held is None:
        return
    try:
        _live_registrations_tier_held.set(int(count))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def clear_live_registration_gauges() -> None:
    """`loom.live.registrations_unsafe` and `loom.live.registrations_tier_held` at 0: this
    process runs no more check passes, and a gauge keeps exporting its last value. Never
    raises."""
    set_live_registrations_unsafe(0)
    set_live_registrations_tier_held(0)


def record_live_owner_notice(*, kind: str) -> None:
    """One tick of `loom.live.owner_notices`. Never raises."""
    if _live_owner_notices is None:
        return
    try:
        _live_owner_notices.add(1, attributes={"kind": kind})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_live_proven(*, result: str, n: int = 1) -> None:
    """`n` ticks of `loom.live.proven`: `kept`, `skipped`, `returned`, `proposed` or
    `unproposable`, outside private work, such as a refusal inside a mirrored answer.
    Never raises."""
    if _live_proven is None:
        return
    try:
        _live_proven.add(n, attributes={"result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_live_cache(*, outcome: str) -> None:
    """One tick of `loom.live.cache`: `hit`, `miss`, `shared`, `left` or `stored`. Never
    raises."""
    if _live_cache is None:
        return
    try:
        _live_cache.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_live_verify(*, kind: str, outcome: str) -> None:
    """One tick of `loom.live.verifies`: `kind` is a registered reader's source kind, or
    `other` for a kind with none, `outcome` an item state or a `FreshUnavailableReason`.
    Never raises."""
    if _live_verifies is None:
        return
    try:
        _live_verifies.add(1, attributes={"kind": kind, "outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_fetch_fresh(*, outcome: str) -> None:
    """One tick of `loom.fetch.fresh_total` for a document a `knowledge.get` with `fresh`
    served: `changed` or `unchanged` against its copy while present upstream, else its
    state (`gone`, `moved`, `no_access`, `unknown`), or a `FreshUnavailableReason`; for an
    entity, `ok` when its live call answered, or a `FreshUnavailableReason`. A mirrored
    copy is private work, and is not counted. Never raises."""
    if _fetch_fresh is None:
        return
    try:
        _fetch_fresh.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_live_handle_refusal(*, reason: str) -> None:
    """One tick of `loom.live.handle_refusals`: `org_bytes` or `fleet`. Never raises."""
    if _live_handle_refusals is None:
        return
    try:
        _live_handle_refusals.add(1, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_live_cancel(*, confirmed: bool) -> None:
    """One tick of `loom.live.cancel_total`: a live statement killed at its deadline,
    `confirmed` when its source proved it stopped. Never raises."""
    if _live_cancels is None:
        return
    try:
        _live_cancels.add(1, attributes={"confirmed": "true" if confirmed else "false"})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_memory_drop(*, stage: str, reason: str, n: int = 1) -> None:
    """Count `n` dropped items at `stage` for `reason` (both bounded enums)."""
    if _memory_drops is None:
        return
    try:
        _memory_drops.add(
            int(n),
            attributes={"stage": str(stage)[:32], "reason": str(reason)[:32]},
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_memory_protected(*, op: str, action: str, outcome: str, n: int = 1) -> None:
    """`n` ticks of `loom.memory.protected`. Never raises."""
    if _memory_protected is None:
        return
    try:
        _memory_protected.add(
            int(n),
            attributes={"op": str(op)[:48], "action": str(action)[:16], "outcome": outcome},
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_links_refused(refused: Mapping[str, int]) -> None:
    """Count refused links by reason, a bounded enum. Never raises."""
    if _links_refused is None:
        return
    try:
        for reason, n in refused.items():
            _links_refused.add(int(n), attributes={"reason": str(reason)[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_extractor_matches(counts: Mapping[tuple[str, str], int]) -> None:
    """Count reference extractor matches by (origin, outcome), both bounded enums. Never
    raises."""
    if _extractor_matches is None:
        return
    try:
        for (origin, outcome), n in counts.items():
            if n:
                _extractor_matches.add(
                    int(n), attributes={"origin": str(origin)[:16], "outcome": str(outcome)[:32]}
                )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_vocabulary_read(read: str, result: str) -> None:
    """Count one team vocabulary read: `read` "presence" or "build", `result` "hit",
    "miss", "failed" or "stale". Never raises."""
    if _vocabulary_reads is None:
        return
    try:
        _vocabulary_reads.add(1, attributes={"read": read[:32], "result": result[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_link_read(
    seconds: float, *, depth: int, cuts: Iterable[str] = (), rule: str = ""
) -> None:
    """Record one links read's time by the depth it was asked to walk, clamped to the
    hops setting (a small whole number), and by `rule` for a derived rule's walk (a
    capped label, `label_cap.capped`; '' for a links read), and count each reason it was
    cut for, from a closed set. Never raises."""
    if _link_read_seconds is None or _link_read_cuts is None:
        return
    try:
        _link_read_seconds.record(
            float(seconds), attributes={"depth": str(int(depth)), "rule": str(rule)[:64]}
        )
        for reason in cuts:
            _link_read_cuts.add(1, attributes={"reason": str(reason)})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


FINDING_EVENTS: Final = ("written", "confirmed", "refused")


@public_only
def record_finding(event: str, relation: str) -> None:
    """Count one finding event (`FINDING_EVENTS`; any other is dropped) of `relation`, a
    capped label (`label_cap.capped`). Never raises."""
    if _findings is None or event not in FINDING_EVENTS:
        return
    try:
        label = label_cap.capped("findings.relation", str(relation)[:64])
        _findings.add(1, attributes={"event": event, "relation": label})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


DERIVED_OUTCOMES: Final = ("ok", "cut", "relation_retired")


@public_only
def record_derived_evaluation(outcome: str) -> None:
    """Count one derived rule walk by outcome (`DERIVED_OUTCOMES`; any other is
    dropped). Never raises."""
    if _links_derived_evaluations is None or outcome not in DERIVED_OUTCOMES:
        return
    try:
        _links_derived_evaluations.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_links_written(written: Mapping[tuple[str, str], int]) -> None:
    """Count stored link rows by (relation, authority), both bounded. Never raises."""
    if _links_written is None:
        return
    try:
        for (relation, authority), n in written.items():
            attrs = {"relation": str(relation)[:64], "authority": str(authority)[:8]}
            _links_written.add(int(n), attributes=attrs)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_entity_resolution(outcome: str, n: int = 1) -> None:
    """Count `n` served entity links that resolved to `outcome`, a closed enum. Never
    raises."""
    if _entity_resolutions is None:
        return
    try:
        _entity_resolutions.add(int(n), attributes={"outcome": str(outcome)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_entity_fetch(outcome: str) -> None:
    """One tick of `loom.entity.fetch` for a `knowledge.get` of an entity address: `found`
    or `missing`. It carries no kind, so its series stay few. Never raises."""
    if _entity_fetches is None:
        return
    try:
        _entity_fetches.add(1, attributes={"outcome": str(outcome)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_entity_suggestions(state: str, n: int) -> None:
    """Count `n` entity suggestions that entered `state`: `open` or `dropped` by the
    suggestion pass, `decided` by a decision on entity addresses, `reopened` by its revoke.
    Never raises."""
    if _entity_suggestions is None or n <= 0:
        return
    try:
        _entity_suggestions.add(int(n), attributes={"state": str(state)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_links_deferred(n: int) -> None:
    """Count `n` documents of a write, or copies of a sync's catch-up, whose links were
    deferred. Never raises."""
    if _links_deferred is None:
        return
    try:
        _links_deferred.add(int(n))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_link_target_checks(counts: Mapping[str, int]) -> None:
    """Count one pass's link target check rows by outcome, the pass's closed set
    (`link_checks.LINK_CHECK_OUTCOMES`); an outcome with no rows is not counted. Never
    raises."""
    if _link_target_checks is None:
        return
    try:
        for outcome, n in counts.items():
            if n:
                _link_target_checks.add(int(n), attributes={"outcome": str(outcome)[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def set_links_unresolved_ratio(by_relation: Mapping[str, Sequence[int]]) -> None:
    """Set, per relation, the share of a pass's first checks whose target did not resolve
    from its (unresolved, checked) counts; the relations past the label cap share `other`
    (`label_cap.capped`). A relation the pass checked nothing of keeps its last value.
    Never raises."""
    if _links_unresolved is None:
        return
    try:
        shares: dict[str, list[int]] = {}
        for relation, (unresolved, checked) in by_relation.items():
            seen = shares.setdefault(label_cap.capped("relation", str(relation)), [0, 0])
            seen[0] += int(unresolved)
            seen[1] += int(checked)
        for label, (unresolved, checked) in shares.items():
            if checked:
                _links_unresolved.set(unresolved / checked, attributes={"relation": label})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_label_summary_repaired(n: int) -> None:
    """Count `n` label removal entries a recount re-opened or added. Never raises."""
    if _label_summary_repaired is None or n <= 0:
        return
    try:
        _label_summary_repaired.add(int(n))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_instruction_plan(*, outcome: str) -> None:
    """Count one memory.instructions_plan answer: "added" (a rule added), "changed" (lines
    only rewritten, removed or marked), "counted" (count_only), or the reason nothing was
    added ("no_namespace", …, "all_stated"). A bounded enum of ten values."""
    if _instruction_plans is None:
        return
    try:
        _instruction_plans.add(1, attributes={"outcome": str(outcome)[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_link_suggestions(event: str, *, type: str, relation: str = "", n: int = 1) -> None:
    """Count `n` suggestions of `type` (`kind` or `link`) and `relation` ("" for a kind)
    by what became of them: "made" (stored pending by the pass), "accepted", "rejected",
    "expired" (asked after their expiry) or "dropped" (their row was rejected in review,
    changed or redacted)."""
    counter = _suggestion_events.get(event)
    if counter is None:
        return
    try:
        counter.add(n, attributes={"type": type, "relation": relation})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_document_anchoring(*, outcome: str, ms: float, rows_written: int) -> None:
    """One published document's anchoring: "parsed" (its text parsed and recorded),
    "restamped" (its record already described the text: nothing inserted), "deleted"
    (its rows tombstoned) or "deferred" (it failed and the document was stored anyway);
    `ms` the wall time of the wave it was anchored in, `rows_written` its rows."""
    if _anchoring is None:
        return
    attrs = {"outcome": str(outcome)[:16]}
    try:
        _anchoring.add(1, attributes=attrs)
        _anchoring_ms.record(float(ms), attributes=attrs)
        _anchoring_rows.add(int(rows_written), attributes=attrs)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_anchor_marks(raised: int, *, cleared: Mapping[str, int]) -> None:
    """Count the mark parts one write wave opened and closed (`how`: a close reason, a
    closed set)."""
    if _anchor_marks_raised is None or _anchor_marks_cleared is None:
        return
    try:
        if raised:
            _anchor_marks_raised.add(raised)
        for how, n in cleared.items():
            _anchor_marks_cleared.add(n, attributes={"how": str(how)[:24]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_secrets(action: str, n: int = 1) -> None:
    """Count `n` values the document screen took `action` on, or a namespace admin
    released or purged (`released`, `purged`); nothing for 0."""
    if _secrets is None or n <= 0:
        return
    try:
        _secrets.add(n, attributes={"action": str(action)[:24]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_unfurl_links(outcome: str, n: int) -> None:
    """Count `n` links an item write met with `outcome` while its source unfurls links;
    nothing for 0. No host is a label. Never raises."""
    if _unfurl_links is None or n <= 0:
        return
    try:
        _unfurl_links.add(n, attributes={"outcome": str(outcome)[:24]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_hidden_marked(reasons: Mapping[tuple[str, bool], int]) -> None:
    """Count the hidden passages one write stored as its caller marked them, by (reason,
    excluded)."""
    if _hidden_marked is None:
        return
    try:
        for (reason, excluded), n in reasons.items():
            attrs = {"reason": str(reason)[:32], "excluded": "true" if excluded else "false"}
            _hidden_marked.add(n, attributes=attrs)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_governance_removals(
    *, kind: str, cause: str, removed: int, deferred: int, reason: str = ""
) -> None:
    """Add one privacy_remove answer of source governance, or its chat threads rewritten
    without their messages past retention. `kind`: the source kind (recording, gdrive,
    notion, linear, slack, or mcp for a source assigned to a worker); `cause`: retention,
    rule, store_deleted, source_removed, or retention_shortened for the rewrites;
    `reason`: why a person asked the removal, a `document` rule's or a source's removal
    for good (privacy, legal, quality or other), '' otherwise. No org, namespace, source
    name or address. Never raises."""
    try:
        attributes = {"kind": kind, "cause": cause, "reason": reason}
        if _governance_removed is not None and removed > 0:
            _governance_removed.add(removed, attributes=attributes)
        if _governance_deferred is not None and deferred > 0:
            _governance_deferred.add(deferred, attributes=attributes)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_group_cap(outcome: str) -> None:
    """Count one over-cap row an identity turn wrote: one that names a reader past the
    per-reader cap (`exceeded`), or one written for a count that could not be read
    (`unreadable`). No org, namespace, source or reader. Never raises."""
    try:
        if _access_group_cap is not None:
            _access_group_cap.add(1, attributes={"outcome": outcome[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_identity_turn(outcome: str) -> None:
    """Count one identity turn by how it ended. No org, namespace or source. Never
    raises."""
    try:
        if _identity_turns is not None:
            _identity_turns.add(1, attributes={"outcome": outcome[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_access_withheld(reason: str, n: int) -> None:
    """Add `n` uploads to a mirrored source an access list kept from its readers.
    `reason`: absent, too_many_entries or checked_at for one not stored; acl_stale for
    one sent with a list already past the source's bound. No org, namespace, source or
    address. Never raises."""
    try:
        if _access_withheld is not None and n > 0:
            _access_withheld.add(n, attributes={"reason": reason[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_access_stale_sources(n: int) -> None:
    """Add `n` mirrored sources a pass of the copy age scan found with a copy whose list is
    past the source's bound. No org, namespace, source or address. Never raises."""
    try:
        if _access_stale_sources is not None and n > 0:
            _access_stale_sources.add(n)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_org_identity_stale(n: int) -> None:
    """Add `n` org identity sources a pass found with no complete identity turn within their
    bound. No org, namespace or source. Never raises."""
    try:
        if _org_identity_stale is not None and n > 0:
            _org_identity_stale.add(n)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_catalog_lint(rule: str, action: str) -> None:
    """Add one finding of the source card lint on a card write. `rule`: the lint rule;
    `action`: refuse or advise. No org, source or text. Never raises."""
    try:
        if _catalog_lint_findings is not None:
            _catalog_lint_findings.add(1, attributes={"rule": rule, "action": action})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_catalog_request(result: str) -> None:
    """Add one `knowledge.catalog` read. `result`: ok or failed. No org or source. Never
    raises."""
    try:
        if _catalog_requests is not None:
            _catalog_requests.add(1, attributes={"result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_source_pass_records(result: str, count: int) -> None:
    """Add `count` records of document source passes. `result`: written, waiting or
    failed, one per record; or unfolded, one per failed fold of a lapsed worker turn. A
    fold whose write was not answered may have landed, keeping the turn's counts in the
    listing with no record; otherwise a later claim can fold the turn again, and its counts
    are lost and record never written once the new turn commits. No org, namespace or
    source. Never raises."""
    try:
        if _source_pass_records is not None and count > 0:
            _source_pass_records.add(count, attributes={"result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_source_hint_event(result: str) -> None:
    """Add one delivery to a Standard Webhooks push setup. `result`: verified, refused,
    duplicate, joined or unavailable. No org, namespace or source. Never raises."""
    try:
        if _source_hint_events is not None:
            _source_hint_events.add(1, attributes={"result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_source_hint_turn() -> None:
    """Add one sync request a change notification recorded. Never raises."""
    try:
        if _source_hint_turns is not None:
            _source_hint_turns.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_source_unread(counts: Mapping[str, int]) -> None:
    """Add the items one recorded listing did not read, by reason. No org, namespace or
    source. Never raises."""
    try:
        if _source_unread_items is not None:
            for reason, n in counts.items():
                if n > 0:
                    _source_unread_items.add(n, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_source_fields(*, dropped: int, redactions: dict[str, int], refused: int) -> None:
    """Add what a source worker's field profile did since the turn's last commit:
    `dropped` fields, `redactions` by kind (domain, mask, drop) and `refused` documents.
    No org, namespace or source; one committed inside a private scope is not counted.
    Never raises."""
    try:
        if _source_fields_dropped is not None and dropped > 0:
            _source_fields_dropped.add(dropped)
        if _source_redactions is not None:
            for kind, n in redactions.items():
                if n > 0:
                    _source_redactions.add(n, attributes={"kind": kind})
        if _source_profile_refused is not None and refused > 0:
            _source_profile_refused.add(refused)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_source_qualification(stage: str, word: str, outcome: str) -> None:
    """Add one capability word result of a stored qualification report. `stage`: offline
    or live; `word`: the capability word, as `kind`; `outcome`: proven, failed or
    not_claimed. No org or source; one stored inside a private scope is not counted.
    Never raises."""
    try:
        if _source_qualification is not None:
            _source_qualification.add(
                1, attributes={"stage": stage, "kind": word, "outcome": outcome}
            )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_mode_advice(event: str, n: int = 1) -> None:
    """Add `n` moves of the catalogue's mode advice. `event`: issued (a daily run gave a
    move the last one did not), applied (an admin set the move's rung) or dismissed (a
    move left the advice otherwise). No org, source or rung; a move whose advice was
    written inside a private scope is not counted. Never raises."""
    try:
        if _mode_advice is not None and n > 0:
            _mode_advice.add(n, attributes={"event": event})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_source_clock_lag(clock: str, seconds: float) -> None:
    """Record how far one clock of a source lagged at a catalogue refresh. `clock`: content
    or deletion, the clocks with a time outside a private scope. No org or source; a
    mirrored source's clocks, refreshed in its private scope, are not recorded. Never
    raises."""
    try:
        if _source_clock_lag is not None:
            _source_clock_lag.record(max(0.0, seconds), attributes={"clock": clock})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_store_check(*, mode: str, verdict: str) -> None:
    """Add one stored transcript whose store answer the store check turned into a verdict.
    `mode`: check or follow; `verdict`: present, missing or unknown. No org, source or
    address. Never raises."""
    try:
        if _store_check_checked is not None:
            _store_check_checked.add(1, attributes={"mode": mode, "verdict": verdict})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_revalidation(kind: str, outcomes: Mapping[str, int]) -> None:
    """Add one revalidation pass's counts by outcome: copies checked, changed, gone,
    moved and skipped, and a pass that ended partial or with an error. `kind`: the
    source kind, cut at 32 characters. No org, source or address. Never raises."""
    try:
        if _revalidation is None:
            return
        for outcome, n in outcomes.items():
            if n > 0:
                _revalidation.add(n, attributes={"kind": kind[:32], "outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_change_request_written() -> None:
    """Add one change request document a source's sync wrote. No attribute. Never raises."""
    try:
        if _change_requests_written is not None:
            _change_requests_written.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


BOARD_ITEM_STATES = frozenset({"member", "withheld"})


@public_only
def record_board_items(state: str, n: int) -> None:
    """Add `n` items a complete board listing saw in `state` (BOARD_ITEM_STATES), a
    closed set: no board, source or org is a label. Never raises."""
    try:
        if _board_items is not None and n > 0 and state in BOARD_ITEM_STATES:
            _board_items.add(n, attributes={"state": state})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_archive_import(*, outcome: str, reason: str, messages: int, documents: int = 0) -> None:
    """Count an import's messages by `outcome` (`written`, `skipped`) and skip `reason`
    ('' when written), and the documents it wrote."""
    if _archive_messages is None:
        return
    try:
        if messages:
            _archive_messages.add(messages, attributes={"outcome": outcome, "reason": reason})
        if documents and _archive_documents is not None:
            _archive_documents.add(documents)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_archive_job(*, state: str, seconds: float) -> None:
    """Count an import job's end by `state`, and how long it ran."""
    if _archive_jobs is None:
        return
    try:
        _archive_jobs.add(1, attributes={"state": state})
        if _archive_job_seconds is not None:
            _archive_job_seconds.record(max(seconds, 0.0), attributes={"state": state})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_document_purge(*, purged: int, left: int) -> None:
    """Count one purge batch's documents by outcome."""
    if _document_purge is None:
        return
    try:
        for outcome, n in (("purged", purged), ("left", left)):
            if n:
                _document_purge.add(n, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_rolling(
    *,
    rederived: int = 0,
    gone: int = 0,
    purged_unrederived: int = 0,
    expired_retired: int = 0,
    versions_purged: int = 0,
) -> None:
    """Count a rolling source's copies by outcome: a turn's rederived or gone, the
    governance leg's purged_unrederived, expired_retired or versions_purged."""
    if _rolling_documents is None:
        return
    try:
        for outcome, n in (
            ("rederived", rederived),
            ("gone", gone),
            ("purged_unrederived", purged_unrederived),
            ("expired_retired", expired_retired),
            ("versions_purged", versions_purged),
        ):
            if n:
                _rolling_documents.add(n, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_unshare_bound_missed(n: int) -> None:
    """`n` ticks of `loom.knowledge.unshare_bound_missed`. Never raises."""
    if _unshare_bound_missed is None or n <= 0:
        return
    try:
        _unshare_bound_missed.add(n)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_ontology_refs_owed(result: str, n: int = 1) -> None:
    """Count `n` owed vocabulary entries by `result`: written, failed or settled."""
    if _ontology_refs_owed is None or n <= 0:
        return
    try:
        _ontology_refs_owed.add(n, attributes={"result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_ontology_lease_wait(seconds: float, *, held: bool) -> None:
    """Record a register's or a file apply's wait for its namespace's claim, by whether it
    got it. Never raises."""
    if _ontology_lease_wait is None:
        return
    try:
        outcome = "held" if held else "busy"
        _ontology_lease_wait.record(float(seconds), attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_ontology_apply_terms_written(n: int) -> None:
    """Count `n` term rows an ontology file apply stored. Never raises."""
    if _ontology_apply_terms_written is None or n <= 0:
        return
    try:
        _ontology_apply_terms_written.add(n)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_ontology_notes(reason: str, n: int = 1) -> None:
    """Count `n` ontology notes a write answered with `reason`, one of
    `ontology_notes.NoteReason`. Never raises."""
    if _ontology_notes is None or n <= 0:
        return
    try:
        _ontology_notes.add(n, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_ontology_fold(n: int) -> None:
    """Count `n` stated triples stored under their relation's name in place of an alias.
    Never raises."""
    if _ontology_fold is None or n <= 0:
        return
    try:
        _ontology_fold.add(n)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_decision_cascade(action: str, n: int) -> None:
    """Count `n` decisions the cascade acted on with `action`. Never raises."""
    if _decision_cascade is None or n <= 0:
        return
    try:
        _decision_cascade.add(n, attributes={"action": action})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_decision_lineage(outcome: str) -> None:
    """Count one mined decision placed with `outcome`. Never raises."""
    if _decision_lineage is None:
        return
    try:
        _decision_lineage.add(1, attributes={"outcome": outcome})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_hidden_read(*, op: str, stale: bool) -> None:
    """One read of hidden text: a person's opted-in read, or (`stale`) a document whose
    stored spans did not verify."""
    instrument = _hidden_spans_stale if stale else _hidden_reads
    if instrument is None:
        return
    try:
        instrument.add(1, attributes={"op": str(op)[:40]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_turn_map_write(*, outcome: str, n: int = 1) -> None:
    """`n` ticks of `loom.knowledge.turn_map.writes`; `outcome` is written or deferred.
    Never raises."""
    if _turn_map_writes is None:
        return
    try:
        _turn_map_writes.add(n, attributes={"outcome": str(outcome)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_person_identified(*, basis: str, n: int = 1) -> None:
    """`n` ticks of `loom.person.identified`; `basis` is email, upstream_id, none,
    fleet_wait or unavailable. Never raises."""
    if _person_identified is None:
        return
    try:
        _person_identified.add(n, attributes={"basis": str(basis)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_person_address(*, outcome: str, n: int = 1) -> None:
    """`n` ticks of `loom.person.address`; `outcome` is resolved, unresolved or shared.
    Never raises."""
    if _person_address is None:
        return
    try:
        _person_address.add(n, attributes={"outcome": str(outcome)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_person_only_refusal(*, act: str, why: str) -> None:
    """One person-only act refused (`why`: agent, or mcp for a call not over HTTP)."""
    if _person_only_refusals is None:
        return
    try:
        _person_only_refusals.add(1, attributes={"act": str(act)[:24], "why": str(why)[:8]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_mail_mailbox_refused(*, rule: str) -> None:
    """One mailbox a claim withheld as refused by the personal-mailbox guard: an event of
    the claim, so a mailbox refused for several passes counts once a pass. Which mailboxes
    stand refused is the source's state, shown by `knowledge.source.inspect`."""
    if _mail_mailboxes_refused is None:
        return
    try:
        _mail_mailboxes_refused.add(1, attributes={"rule": str(rule)[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_hidden_recheck(*, outcome: str) -> None:
    """One hidden-text recheck run ended with `outcome`."""
    if _hidden_recheck is None:
        return
    try:
        _hidden_recheck.add(1, attributes={"outcome": str(outcome)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_stt_job(*, state: str, backend: str) -> None:
    """One transcribe-stage run ended as `state`: transcribed, waiting, retried, failed or
    cut."""
    if _stt_jobs is None:
        return
    try:
        _stt_jobs.add(1, attributes={"state": str(state)[:16], "backend": str(backend)[:24]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_stt_seconds(*, seconds: float, backend: str) -> None:
    """The seconds of media an answered transcription call measured."""
    if _stt_audio_seconds is None:
        return
    try:
        _stt_audio_seconds.add(max(0.0, float(seconds)), attributes={"backend": str(backend)[:24]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_attribute_tagged(*, attribute: str) -> None:
    """Count one attribute:<class> label written."""
    if _attribute_tagged is None:
        return
    try:
        _attribute_tagged.add(1, attributes={"attribute": str(attribute)[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_oriented_read() -> None:
    """Count one `facts.list` read over a registered relation's aliases and inverse
    (`server.memory.app.facts._oriented_list_sql`)."""
    if _oriented_reads is None:
        return
    try:
        _oriented_reads.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_type_filter(*, kind: str) -> None:
    """Count one read with an entity-type filter, by `kind`: a facts read `anchored`,
    checked per served row, or `set`, an unanchored `facts.list` that binds the type's
    entities (`server.memory.app.facts`); a namespace a search reads, `set` when its legs
    bind the type's entities or `ranked` when its ranked hits alone are checked, and a
    search's type check past its row cap, `capped` (`server.memory.app.search.type_check`)."""
    if _type_filter_reads is None:
        return
    try:
        _type_filter_reads.add(1, attributes={"kind": kind})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_graph_support_reread(*, op: str) -> None:
    """Count one hop of `facts.traverse`, frontier of `facts.path`, page of `facts.list`,
    neighbour read of `facts.related` or entity test of `namespace.summary` and
    `memory.outline` (`op`) read a second time under the support test
    (`server.memory.app.facts._supported_rows`, `server.memory.app.graph_entities`)."""
    if _graph_support_rereads is None:
        return
    try:
        _graph_support_rereads.add(1, attributes={"loom.operation": str(op)[:64]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_names_replaced_cut() -> None:
    """Count one list of a namespace's replaced decisions that left the oldest out
    (`server.memory.app.names_replaced`)."""
    if _names_replaced_cut is None:
        return
    try:
        _names_replaced_cut.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_session_truncated(*, source: str) -> None:
    """Count one session search whose words leg scored only the newest months."""
    if _search_session_truncated is None:
        return
    try:
        _search_session_truncated.add(1, attributes={"source": _short_label(source)})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_session_hits(counts: Mapping[tuple[str, str], int]) -> None:
    """Count the hits one session search served, per (source, match)."""
    if _search_session_hits is None:
        return
    try:
        for (source, match), n in counts.items():
            _search_session_hits.add(
                n, attributes={"source": _short_label(source), "match": _short_label(match)}
            )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_enumeration_shaped() -> None:
    """Count one enumeration-shaped memory.search query."""
    if _enumeration_shaped is None:
        return
    try:
        _enumeration_shaped.add(1)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_policy_decision(*, mode: str, decision: str, errored: bool) -> None:
    """Count one history-policy gate decision (bounded labels)."""
    if _policy_decisions is None:
        return
    try:
        _policy_decisions.add(
            1,
            attributes={
                "mode": str(mode)[:16],
                "decision": str(decision)[:16],
                "errored": bool(errored),
            },
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_procedure_run(*, ok: bool) -> None:
    """Count one reported procedure execution by outcome."""
    if _procedure_runs is None:
        return
    try:
        _procedure_runs.add(1, attributes={"outcome": "ok" if ok else "fail"})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_run_progress(*, part: str, accepted: bool) -> None:
    """Count one part of a run.progress call (`state`, `check`, `commit`, `pr`) by whether
    it was applied."""
    if _run_progress_parts is None:
        return
    try:
        _run_progress_parts.add(
            1, attributes={"part": part, "accepted": "true" if accepted else "false"}
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_run_label_refusal(*, reason: str) -> None:
    """Count one call refused because its run's record was not stored, or a bot's answer
    held too many items to record, by cause."""
    if _run_label_refusals is None:
        return
    try:
        _run_label_refusals.add(1, attributes={"reason": reason})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_run_reads_incomplete(*, reason: RunReadsIncompleteReason, marked: bool) -> None:
    """Count one content call served after its run's record failed to store, by cause and
    by whether its runs were marked incomplete (`outcome`: `marked`, `unmarked`)."""
    if _run_reads_incomplete is None:
        return
    try:
        _run_reads_incomplete.add(
            1, attributes={"reason": reason, "outcome": "marked" if marked else "unmarked"}
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_run_reads_recorded(rows: int) -> None:
    """Count the rows one reply wrote to its runs' records."""
    if _run_reads_recorded is None or rows <= 0:
        return
    try:
        _run_reads_recorded.add(rows)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_run_reads_label_fallback(kind: str) -> None:
    """Count one namespace a reply's record took without its rows' label columns, by kind
    (`shadow`, `target`)."""
    if _run_reads_label_fallback is None:
        return
    try:
        _run_reads_label_fallback.add(1, attributes={"kind": kind})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_write_derivation_missing(op: str) -> None:
    """Count one bot write refused for want of a declared derivation after reading
    nothing."""
    if _write_derivation_missing is None:
        return
    try:
        _write_derivation_missing.add(1, attributes={"op": op, "outcome": "refused"})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_write_label_declared_empty(op: str, declaration: str) -> None:
    """Count one write stored as content from outside Loom, by its declaration."""
    if _write_label_declared_empty is None:
        return
    try:
        _write_label_declared_empty.add(1, attributes={"op": op, "declaration": declaration})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_label_per_item_checks(result: str, n: int) -> None:
    """Count `n` items checked for a per-item label set, by result."""
    if _labels_per_item_checks is None or n <= 0:
        return
    try:
        _labels_per_item_checks.add(n, attributes={"result": result})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_label_per_item_check_capped(n: int) -> None:
    """Count `n` per-item label sets a read condition refused past its item or set bound."""
    if _labels_per_item_check_capped is None or n <= 0:
        return
    try:
        _labels_per_item_check_capped.add(n)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_labels_derivation_skipped(worker: str, n: int) -> None:
    """Count `n` rows a derivation left out as labelled or carrying removals."""
    if _labels_derivation_skipped is None or n <= 0:
        return
    try:
        _labels_derivation_skipped.add(n, attributes={"worker": worker})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_write_token_run_excluded(op: str) -> None:
    """Count one bot write whose token run read namespaces its label leaves out."""
    if _write_token_run_excluded is None:
        return
    try:
        _write_token_run_excluded.add(1, attributes={"op": op})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def count_write_derivation_declared_complete(op: str) -> None:
    """Count one write labelled from its declarations alone."""
    if _write_derivation_declared_complete is None:
        return
    try:
        _write_derivation_declared_complete.add(1, attributes={"op": op})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_run_active_rows(states: Mapping[str, int], *, tier: str) -> None:
    """Count the runs of one `tier` (`full`, `presence`) that one run.active call
    answers, `states` by their state."""
    if _run_active_rows is None:
        return
    try:
        for state, n in states.items():
            _run_active_rows.add(n, attributes={"state": state, "tier": tier})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_run_intent_overlap(*, kind: str, tier: str) -> None:
    """Count one overlap run.intent answered, by kind (`same_path`, `same_symbol`,
    `radius`) and the other run's tier (`full`, `presence`, `hidden`)."""
    if _run_intent_overlaps is None:
        return
    try:
        _run_intent_overlaps.add(1, attributes={"kind": kind, "tier": tier})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_run_link_resolved(*, source: str) -> None:
    """Count one pending run commit resolved, by its source (`explicit`, `trailer`, `sha`,
    `branch`, `direct`)."""
    if _run_links_resolved is None:
        return
    try:
        _run_links_resolved.add(1, attributes={"source": source})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_code_why_verdict(*, verdict: str, hidden_linked: bool) -> None:
    """Count one code.why answer by its verdict (`found`, `no_readable_run`, `unknown`)
    and whether a run linked to its lines was left out for the caller."""
    if _code_why_verdicts is None:
        return
    try:
        _code_why_verdicts.add(
            1,
            attributes={"verdict": verdict, "hidden_linked": "true" if hidden_linked else "false"},
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_question_event(event: str, answered_via: str = "") -> None:
    """Count one question event; `answered_via` is set on `answered`."""
    if _question_events is None:
        return
    try:
        _question_events.add(1, attributes={"event": event, "answered_via": answered_via})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_procedure_evolve(*, result: str) -> None:
    """Count one evolve call by result (changed / stable / template)."""
    if _procedure_evolve is None:
        return
    try:
        _procedure_evolve.add(1, attributes={"result": str(result)[:16]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


# `messages` on loom.memory.extraction_yield is the caller's batch size. As a
# raw number it would multiply stage x histogram buckets by up to
# 1000 values; these ranges hold the label to six.
MESSAGES_BUCKETS: tuple[tuple[int, str], ...] = (
    (0, "0"),
    (1, "1"),
    (5, "2-5"),
    (20, "6-20"),
    (100, "21-100"),
)
MESSAGES_BUCKET_OVER = "101+"


def messages_bucket(messages: int) -> str:
    """The `messages` label for a batch of this many messages:
    0 | 1 | 2-5 | 6-20 | 21-100 | 101+."""
    n = max(0, int(messages))
    return next((label for top, label in MESSAGES_BUCKETS if n <= top), MESSAGES_BUCKET_OVER)


@public_only
def record_extraction_build(
    *,
    tokens_in: int,
    tokens_out: int,
    written: int,
    messages: int = 0,
    stage: str = "extract",
) -> None:
    """Account one extraction call on the build side: tokens by direction and
    the yield (prompt tokens per memory written). A call that wrote nothing
    records its tokens against a yield of the full prompt (written treated as
    1), so a namespace whose extraction produces no memories reads as the
    most expensive, not as free. Never raises."""
    if _memory_build_tokens is None and _memory_extraction_yield is None:
        return
    try:
        attrs = {"stage": str(stage)[:32]}
        if _memory_build_tokens is not None:
            if tokens_in:
                _memory_build_tokens.add(int(tokens_in), attributes={**attrs, "direction": "in"})
            if tokens_out:
                _memory_build_tokens.add(int(tokens_out), attributes={**attrs, "direction": "out"})
        if _memory_extraction_yield is not None and tokens_in:
            _memory_extraction_yield.record(
                float(tokens_in) / float(max(1, written)),
                attributes={**attrs, "messages": messages_bucket(messages)},
            )
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


# The usage meter's gaps (server/observability/usage_meter.py), by the closed reasons it
# declares. Not public_only: they carry no tenant, and a private request's gap is still a gap.
def _init_usage_meter_instruments(meter: Any) -> None:
    global _meter_lost, _meter_unattributed, _meter_unmetered
    from server.observability import usage_meter

    _meter_lost = meter.create_counter(
        name="loom.meter.lost_total",
        description=(
            "Usage-meter increments this process could not land: its final flush failed"
            " (final_flush), or the clock went back to a day it had already dropped"
            " (dropped_day); by reason"
        ),
        unit="1",
    )
    _meter_unattributed = meter.create_counter(
        name="loom.meter.unattributed_cost_nano_usd",
        description=(
            "Model spend, nano-USD, the usage meter bills to no org: the deployment's own"
            " calls (system), calls made for no org (no_org) and calls by a token acting"
            " outside its own org (other_org); by reason"
        ),
        unit="1",
    )
    _meter_unmetered = meter.create_counter(
        name="loom.meter.unmetered_requests",
        description=(
            "Requests answered ok that the usage meter does not bill, by reason:"
            " no_admission, org_mismatch, other_org, answer_token, replay"
        ),
        unit="1",
    )
    # A zero for every reason, so a process's first count after a start moves increase().
    for reason in usage_meter.LOST_REASONS:
        _meter_lost.add(0, attributes={"reason": reason})
    for reason in usage_meter.UNATTRIBUTED_REASONS:
        _meter_unattributed.add(0, attributes={"reason": reason})
    for reason in usage_meter.UNMETERED_REASONS:
        _meter_unmetered.add(0, attributes={"reason": reason})


# The org_usage_recount worker's findings under the Postgres authority, by unit.
def _init_org_usage_instruments(meter: Any) -> None:
    global _org_usage_drift, _org_usage_timeouts
    _org_usage_drift = meter.create_counter(
        name="loom.org_usage.recount_drift",
        description="Heads an org's usage counters were off by at a recount, by unit",
        unit="1",
    )
    _org_usage_timeouts = meter.create_counter(
        name="loom.org_usage.recount_timeouts",
        description="Org recounts stopped at org_usage_recount_timeout_s, by unit",
        unit="1",
    )


_read_batch_dropped: Any = None
# The tables the read batch registered, so the counter starts each one's series at zero
# when it is created after them.
_read_batch_tables: set[str] = set()


def _init_read_batch_instruments(meter: Any) -> None:
    """The rows a read leaves after its answer (read receipts, exposures) that the
    process's batch lost, by table. A table name is one of the few the batch registers;
    its queue levels are gauges (`metrics_gauges`)."""
    global _read_batch_dropped
    _read_batch_dropped = meter.create_counter(
        name="loom.read_batch.dropped_rows",
        description="Rows the read batch lost, by table: dropped past its queue bound, or "
        "in an insert that failed",
        unit="1",
    )
    # A zero per table, so the first loss after a start moves increase().
    for table in sorted(_read_batch_tables):
        _read_batch_dropped.add(0, attributes={"table": table})


def start_read_batch_series(table: str) -> None:
    """Start `table`'s series of the counter at zero, now or when the counter is created,
    so the first loss after a start moves increase()."""
    _read_batch_tables.add(table)
    record_read_batch_drop(table, 0)


# Not `public_only`: a count of rows lost by table says nothing of what was read, and the
# loss of a private read's receipts is the audit gap the alert exists for.
def record_read_batch_drop(table: str, rows: int) -> None:
    """Count `rows` the read batch lost for `table`. Never raises."""
    if _read_batch_dropped is None:
        return
    try:
        _read_batch_dropped.add(rows, attributes={"table": table})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


_rerank_calls: Any = None
_rerank_skips: Any = None
_rerank_duration: Any = None
# The endpoints whose call and skip series started at zero in this process.
_rerank_started: set[str] = set()


def _init_rerank_instruments(meter: Any) -> None:
    """Calls to each reranker, its skips by reason and its calls' time. `endpoint` is a
    configured name or a builtin's kind, never a URL (`rerank.metric_endpoint`)."""
    global _rerank_calls, _rerank_skips, _rerank_duration
    _rerank_calls = meter.create_counter(
        name="loom.rerank.calls",
        description="Calls a search made to a reranker, by endpoint",
        unit="1",
    )
    _rerank_skips = meter.create_counter(
        name="loom.rerank.skips",
        description="Reranks that kept the fused order, by endpoint and reason: timeout, "
        "error, unavailable, not_configured or too_few",
        unit="1",
    )
    _rerank_duration = meter.create_histogram(
        name="loom.rerank.duration",
        description="Time of a call to a reranker, by endpoint",
        unit="ms",
    )
    _rerank_started.clear()
    _start_configured_rerank_series()
    from server.core import settings_overrides

    settings_overrides.on_adopt(_start_configured_rerank_series)


def _start_configured_rerank_series() -> None:
    """A zero per endpoint of the URL map in force, at startup and after each adopt of the
    setting overrides, so the first window after a start, or after an endpoint is added
    live, divides by a series that exists, and an export before the endpoint's first call
    holds the zero its first count is measured from. Never raises."""
    if _rerank_calls is None:
        return
    try:
        for name in rerank_endpoint_map(_settings.rerank_endpoints_json):
            _start_rerank_series(name)
    except Exception:  # noqa: BLE001 — telemetry must never fail an adopt
        pass


def _start_rerank_series(endpoint: str) -> None:
    """Start `endpoint`'s call series and the skip series the alert reads (a call's skips,
    `RERANK_CALL_SKIPS`) at zero, once; a builtin, which the URL map does not name, starts
    at its first call."""
    if endpoint in _rerank_started:
        return
    _rerank_started.add(endpoint)
    _rerank_calls.add(0, attributes={"endpoint": endpoint})
    for reason in sorted(RERANK_CALL_SKIPS):
        _rerank_skips.add(0, attributes={"endpoint": endpoint, "reason": reason})


@public_only
def record_rerank(endpoint: str, *, called: bool, skipped: str | None, ms: int) -> None:
    """Count one rerank of `endpoint`: a call and its time when one was made, and a skip
    with its reason when the fused order was kept. Never raises."""
    if _rerank_calls is None:
        return
    try:
        _start_rerank_series(endpoint)
        if called:
            _rerank_calls.add(1, attributes={"endpoint": endpoint})
            _rerank_duration.record(ms, attributes={"endpoint": endpoint})
        if skipped is not None:
            _rerank_skips.add(1, attributes={"endpoint": endpoint, "reason": skipped})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


_receipt_commit_wait: Any = None
_receipt_commit_refused: Any = None
# The receipt tables, so the refusal counter starts each one's series at zero when it is
# created after them.
_receipt_tables: set[str] = set()


def _init_read_receipt_instruments(meter: Any) -> None:
    """The receipts a read commits before its reply under `audit_reads_required`, by
    table: how long each commit waited, and the reads refused because theirs were not
    committed."""
    global _receipt_commit_wait, _receipt_commit_refused
    _receipt_commit_wait = meter.create_histogram(
        name="loom.read_receipts.commit_wait",
        description="Wait of a read's receipt commit before its reply, by table",
        unit="ms",
    )
    _receipt_commit_refused = meter.create_counter(
        name="loom.read_receipts.commit_refused",
        description="Reads refused because their receipts could not be committed, by table",
        unit="1",
    )
    # A zero per table, so the first refusal after a start moves increase().
    for table in sorted(_receipt_tables):
        _receipt_commit_refused.add(0, attributes={"table": table})


def start_receipt_commit_series(*tables: str) -> None:
    """Start each of `tables`' series of the refusal counter at zero, now or when the
    counter is created, so the first refusal after a start moves increase()."""
    _receipt_tables.update(tables)
    if _receipt_commit_refused is not None:
        try:
            for table in tables:
                _receipt_commit_refused.add(0, attributes={"table": table})
        except Exception:  # noqa: BLE001 — telemetry must never fail the caller
            pass


# Not `public_only`: a wait and a count by table say nothing of what was read, and a
# private read's refusal is part of the outage the alert reports.
def record_receipt_commit(table: str, wait_ms: float | None, *, refused: bool) -> None:
    """Record one commit of a read's receipts into `table`: its wait when an insert ran
    (`wait_ms`), and a refusal when the read was refused. Never raises."""
    try:
        if wait_ms is not None and _receipt_commit_wait is not None:
            _receipt_commit_wait.record(wait_ms, attributes={"table": table})
        if refused and _receipt_commit_refused is not None:
            _receipt_commit_refused.add(1, attributes={"table": table})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


_task_late_commits: Any = None


# Under the Postgres authority, task writes whose commit became visible past the cursor
# lag after their stamp (server/tasks/store/pg_tasks.py); each is named in a log line.
def _init_task_instruments(meter: Any) -> None:
    global _task_late_commits
    _task_late_commits = meter.create_counter(
        name="loom.task_events.late_commits_total",
        description=(
            "Task events whose commit became visible more than the cursor lag after their"
            " stamp, so a cursor may have passed them; each is named in a log line"
        ),
        unit="1",
    )
    # A zero, so a process's first count after a start moves increase().
    _task_late_commits.add(0)


def record_task_event_late_commit() -> None:
    if _task_late_commits is not None:
        _task_late_commits.add(1)


_org_delete_waiting: Any = None
_org_delete_stuck: Any = None


def _init_org_delete_instruments(meter: Any) -> None:
    global _org_delete_waiting, _org_delete_stuck
    # No org attribute: one series each, however many orgs are deleted.
    _org_delete_waiting = meter.create_gauge(
        name="loom.org_delete.waiting_orgs",
        description="Orgs due for the org_delete job's ClickHouse delete past the 1,000 a pass "
        "names, left for the next pass",
        unit="1",
    )
    _org_delete_stuck = meter.create_gauge(
        name="loom.org_delete.stuck",
        description="Org deletions whose count still found rows after three rounds; each is "
        "named in a log line, and `loom org erase` runs it again",
        unit="1",
    )


_org_sso_orgs: Any = None
_org_issuer_orgs: Any = None


def _init_org_identity_instruments(meter: Any) -> None:
    global _org_sso_orgs, _org_issuer_orgs
    _org_sso_orgs = meter.create_gauge(
        name="loom.org_identity.sso_orgs",
        description="Orgs with an enabled sign-in connection in this process's org identity "
        "index, at its last read",
        unit="1",
    )
    _org_issuer_orgs = meter.create_gauge(
        name="loom.org_identity.issuer_orgs",
        description="Orgs with an enabled end-user token issuer of their own in this "
        "process's org identity index, at its last read",
        unit="1",
    )


def record_org_sso_orgs(count: int) -> None:
    if _org_sso_orgs is not None:
        _org_sso_orgs.set(int(count))


def record_org_issuer_orgs(count: int) -> None:
    if _org_issuer_orgs is not None:
        _org_issuer_orgs.set(int(count))


def record_org_usage_recount_drift(unit: str, heads: int) -> None:
    if _org_usage_drift is not None:
        _org_usage_drift.add(int(heads), attributes={"unit": unit})


def record_org_usage_recount_timeout(unit: str) -> None:
    if _org_usage_timeouts is not None:
        _org_usage_timeouts.add(1, attributes={"unit": unit})


def record_org_delete(*, waiting: int, stuck: int) -> None:
    if _org_delete_waiting is not None and _org_delete_stuck is not None:
        _org_delete_waiting.set(waiting)
        _org_delete_stuck.set(stuck)


@public_only
def record_embed_input_cut(path: str) -> None:
    """One embedding input cut with the truncation mark to its embedder's limit, or a
    search's query cut to a local model's query lane. `path` is one of
    `_provider.CutPath`'s names."""
    if _embed_inputs_cut is None:
        return
    try:
        _embed_inputs_cut.add(1, attributes={"path": path})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_knowledge_windows(content_class: str, n: int) -> None:
    """`n` document windows of one stored document version, by the content class they were
    sized by (one of `content_class.CONTENT_CLASSES`); nothing for a version that planned
    none (no class, or no window)."""
    if _knowledge_windows is None or not (content_class and n):
        return
    try:
        _knowledge_windows.add(n, attributes={"content_class": content_class})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_mining_held(*, notice: int, no_entry: int) -> None:
    """`loom.knowledge.source.mining_held` from a sync pass: the unmined documents of the
    chat sources it mined that its extraction leg held back, by reason: `notice` (their
    channel's members were not told that a model reads it) or `no_entry` (the source
    records no entry for their channel). Never raises."""
    if _mining_held is None:
        return
    try:
        _mining_held.set(notice, attributes={"reason": "notice"})
        _mining_held.set(no_entry, attributes={"reason": "no_entry"})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_tier_held(n: int) -> None:
    """`loom.knowledge.source.tier_held` from a sync pass over every source. Never
    raises."""
    if _tier_held is None:
        return
    try:
        _tier_held.set(n)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def clear_mining_held() -> None:
    """`loom.knowledge.source.mining_held` at 0: this process runs no more sync passes, and
    a gauge keeps exporting its last value. Never raises."""
    set_mining_held(notice=0, no_entry=0)


@public_only
def record_embed_reuse(
    *, path: str, model: str, hits: int, misses: int, lookup_failed: bool
) -> None:
    """One knowledge write's embedding inputs checked against stored vectors: `hits` kept
    a stored vector, and the `misses` go to the embedder, counted as `lookup_failed` when
    a lookup could not answer. A write with no miss saved a provider call. Bounded labels:
    `path` is one of `vector_reuse.ReusePath`'s names, the model goes through
    `model_label`."""
    if _embed_reuse is None or _embed_calls_saved is None:
        return
    try:
        labels = {"path": path, "model": model_label(model)}
        miss = "lookup_failed" if lookup_failed else "miss"
        for outcome, n in (("hit", hits), (miss, misses)):
            if n:
                _embed_reuse.add(n, attributes={**labels, "outcome": outcome})
        if hits and not misses:
            _embed_calls_saved.add(1, attributes=labels)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_embed_input_refused(model: str) -> None:
    """One embedding input refused past its embedder's limit. `model` is the embedder's
    configured name, never a request's, cut at 64 characters."""
    if _embed_inputs_refused is None:
        return
    try:
        _embed_inputs_refused.add(1, attributes={"model": _short_label(model)})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def record_budget_backoff_served() -> None:
    if _budget_backoff_served is not None:
        _budget_backoff_served.add(1)


def record_budget_unverified() -> None:
    if _budget_unverified is not None:
        _budget_unverified.add(1)


def record_meter_lost(reason: str, increments: int) -> None:
    if _meter_lost is not None:
        _meter_lost.add(int(increments), attributes={"reason": reason})


def record_meter_unattributed(reason: str, nano_usd: int) -> None:
    if _meter_unattributed is not None:
        _meter_unattributed.add(int(nano_usd), attributes={"reason": reason})


def record_meter_unmetered(reason: str) -> None:
    if _meter_unmetered is not None:
        _meter_unmetered.add(1, attributes={"reason": reason})


@public_only
def record_paid_error(op_name: str) -> None:
    """Count a failed request that had already paid an upstream call. Its code and
    tenant are on its ledger row (`loom.agent_events`)."""
    if _paid_errors is None:
        return
    try:
        _paid_errors.add(1, attributes={"loom.operation": str(op_name)[:64]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def record_memory_write(*, outcome: str) -> None:
    """Count a belief-revision outcome. `outcome` must be a bounded enum."""
    if _memory_writes is None:
        return
    try:
        _memory_writes.add(1, attributes={"outcome": str(outcome)[:24]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass
