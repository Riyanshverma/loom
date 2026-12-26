"""The erasure sagas' step order and what each step issues, pinned.

Each saga runs end to end against a recording ClickHouse stub that reports
one live row for every count, so every step reaches its mutation; the erased user's one
experiment refuted another writer's hypothesis, so the step that sets its status again
reaches its write. The trace is the ordered step names with the statements each one
submitted, reduced to (kind, table): `UPDATE` / `DELETE` / `DROP PARTITION` for an
`ALTER TABLE`, `LIGHTWEIGHT` for a `DELETE FROM`, `INSERT` for a row insert of memory
versions. A refactor of how the steps are declared or submitted must leave the trace
unchanged; a change to the trace is a change to what erasure does. Step names are
stored in the ledger's `steps_completed`, so a rename is a resume break too. CH-free.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.erasure.store import census as erasure_census
from server.memory.store.rows import _hydrate, identity_key
from tests.unit import kinds_rows
from tests.unit.erasure_saga_stub import ns_list as _ns_list
from tests.unit.erasure_saga_stub import saga_runner
from tests.unit.memory_rows import memory_head

EXP, HYP = "exp:latency-run", "hyp:ledger-latency"


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Any:
    run = saga_runner(monkeypatch)
    _refuted_by_the_user(monkeypatch, run.ch)
    return run


def _refuted_by_the_user(monkeypatch: pytest.MonkeyPatch, ch: Any) -> None:
    """The erased user's one experiment, in namespace `a`, refuted another writer's live
    hypothesis there, which the step's reads answer at its newest version, the versions
    the step inserts included. Every other read is the stub's."""
    from server.memory.app import kind_records, kind_status
    from server.memory.store import lifecycle, operator_edges, write_fence

    first = memory_head(
        org="o",
        namespace="a",
        agent="b",
        memory_key=HYP,
        memory_type="hypothesis",
        tags=["kind-status:refuted", f"kind-status-by:{EXP}"],
        version=1,
    )

    def newest() -> Any:
        rows = [r for r in ch.versions if identity_key(r) == identity_key(first)]
        return _hydrate(rows[-1]) if rows else first

    async def experiment_keys_of_user(org: str, user_id: str) -> list[tuple[str, list[str]]]:
        return [("a", [EXP])]

    async def opened() -> bool:
        return True

    async def edge_rows_out(org: str, ns: str, keys: list[str], **_k: Any) -> list[Any]:
        return [{"to_key": HYP, "relation": "refutes", "tombstoned_at": None}]

    async def kind_heads_for_write(org: str, ns: str, keys: list[str], **_k: Any) -> list[Any]:
        h = newest()
        fields = {"namespace": "a", "agent": "b", "memory_id": h.memory_id}
        return [replace(kinds_rows.head("hypothesis", h.tags, **fields), version=h.version)]

    heads_by_ids, by_keys = (
        lifecycle.heads_by_ids_for_write,
        write_fence.memory_rows_by_identity_keys,
    )

    async def heads_by_ids_(org: str, ns: str, ids: list[str], **k: Any) -> dict[str, Any]:
        h = newest()
        return {h.memory_id: h} if ids == [h.memory_id] else await heads_by_ids(org, ns, ids, **k)

    async def by_keys_(keys: list[Any], **k: Any) -> dict[Any, Any]:
        h = newest()
        return {identity_key(h): h} if keys == [identity_key(h)] else await by_keys(keys, **k)

    monkeypatch.setattr(kind_status, "experiment_keys_of_user", experiment_keys_of_user)
    monkeypatch.setattr(kind_records, "kinds_open", opened)
    monkeypatch.setattr(operator_edges, "edge_rows_out", edge_rows_out)
    monkeypatch.setattr(kind_status, "kind_heads_for_write", kind_heads_for_write)
    monkeypatch.setattr(lifecycle, "heads_by_ids_for_write", heads_by_ids_)
    monkeypatch.setattr(write_fence, "memory_rows_by_identity_keys", by_keys_)


U, D, L = "UPDATE", "DELETE", "LIGHTWEIGHT"
# the index table's partitions, its staging table's first: a drop in every mode, never
# a row delete. A user erasure writes a reset request before the drops and after them; a
# namespace erasure deletes the namespace's index state after them, lightweight.
_DROP = (
    ("DROP PARTITION", "loom.chunk_vectors_staging"),
    ("DROP PARTITION", "loom.chunk_vectors"),
)
_CHUNK_VECTORS_USER = ("chunk_vectors.drop", (("OTHER", "INSERT"), *_DROP, ("OTHER", "INSERT")))
_CHUNK_VECTORS_NS = ("chunk_vectors.drop", (*_DROP, (L, "loom.chunk_vector_state")))
# The same for the memory index table and its state.
_MEMORY_DROP = (
    ("DROP PARTITION", "loom.memory_vectors_staging"),
    ("DROP PARTITION", "loom.memory_vectors"),
)
_MEMORY_VECTORS_USER = (
    "memory_vectors.drop",
    (("OTHER", "INSERT"), *_MEMORY_DROP, ("OTHER", "INSERT")),
)
_MEMORY_VECTORS_NS = ("memory_vectors.drop", (*_MEMORY_DROP, (L, "loom.memory_vector_state")))


# The same for a vector class's graph table and its state, where a user erasure also
# deletes the `build` row, whose cursor and recall sample are keys of base rows.
def _class_drop(cls: str) -> tuple[tuple[str, str], ...]:
    return (
        ("DROP PARTITION", f"loom.{cls}_hnsw_staging"),
        ("DROP PARTITION", f"loom.{cls}_hnsw"),
    )


def _class_vectors_user(cls: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    return (
        f"class_vectors.drop_{cls}",
        (
            ("OTHER", "INSERT"),
            *_class_drop(cls),
            (L, f"loom.{cls}_vector_state"),
            ("OTHER", "INSERT"),
        ),
    )


_CLASS_VECTORS_NS = (
    "class_vectors.drop",
    tuple(
        step
        for cls in ("code", "conversations", "entities", "tracker", "other")
        for step in (*_class_drop(cls), (L, f"loom.{cls}_vector_state"))
    ),
)


# The memory chunk index: its partitions alone in a namespace erasure, before the memory
# index's step deletes the state both keep.
_MEMORY_CHUNK_DROP = (
    ("DROP PARTITION", "loom.memory_chunk_vectors_staging"),
    ("DROP PARTITION", "loom.memory_chunk_vectors"),
)
_MEMORY_CHUNK_VECTORS_USER = (
    "memory_chunk_vectors.drop",
    (("OTHER", "INSERT"), *_MEMORY_CHUNK_DROP, ("OTHER", "INSERT")),
)
_MEMORY_CHUNK_VECTORS_NS = ("memory_chunk_vectors.drop", _MEMORY_CHUNK_DROP)
# The spelling counts: once a refresh pass that may have read the erased rows has ended,
# deleted with the other aggregates in a namespace erasure, rebuilt from the live rows of
# the user's namespaces in a user erasure's `memory.retire`.
_REFRESH_WAIT = ("OTHER", "SYSTEM")
_TERM_AGGREGATES = (
    "term_aggregates.delete",
    (
        _REFRESH_WAIT,
        (D, "loom.memory_term_freq"),
        (D, "loom.memory_doc_stats"),
        (D, "loom.chunk_term_freq"),
        (D, "loom.session_term_freq"),
        (D, "loom.memory_spelling_freq"),
    ),
)
# each namespace's delete and fold under its rebuild claim: taken first, released last
_SPELLINGS_REBUILD = (
    _REFRESH_WAIT,
    ("OTHER", "INSERT"),
    (D, "loom.memory_spelling_freq"),
    ("OTHER", "INSERT"),
    (D, "loom._migration_lock"),
)
# The postings of the chunks: term rows, then chunk rows, lightweight.
_CHUNK_TERMS = ("chunk_terms.erase", ((L, "loom.chunk_terms"), (L, "loom.chunk_terms")))
# The copy rows of the chunks, each namespace's under its clusters lease, taken first and
# released last. The stub's copy holds no cluster to re-centre and no generation of
# centroids, so no centroid delete is sent.
_CHUNK_IVF_USER = (
    "chunk_ivf.recentre",
    (("OTHER", "INSERT"), (L, "loom.chunk_ivf"), (D, "loom._migration_lock")),
)


def _chunk_ivf_ns(namespaces: int = 1) -> tuple[str, tuple[tuple[str, str], ...]]:
    """A namespace's copy rows, then its `generation` and `maintenance` rows cleared,
    under its clusters lease, one namespace after another."""
    one = (
        ("OTHER", "INSERT"),
        (L, "loom.chunk_ivf"),
        ("OTHER", "INSERT"),
        ("OTHER", "INSERT"),
        (D, "loom._migration_lock"),
    )
    return ("chunk_ivf.recentre", one * namespaces)


USER_BACKENDS = ["langfuse.delete_user", "clickstack.delete_user"]
NS_BACKENDS = [
    "langfuse.delete_namespace",
    "clickstack.delete_namespace",
]
# The stub backends (nothing configured under the unit defaults) and the
# census (patched clean) issue no statements.
_SILENT: tuple[tuple[str, str], ...] = ()

# under the link worker's queue lease: taken first, released last
_CODE_LINKS = (
    ("OTHER", "INSERT"),
    (D, "loom.memory_code_links"),
    (D, "loom.memory_event_refs"),
    (D, "loom.memory_code_link_queue"),
    (D, "loom.memory_instruction_refs"),
    (D, "loom._migration_lock"),
)

# The parse records, anchors and marks, lightweight deletes: a user's by whole key.
# A namespace's anchor rules go with it; a user erasure rewrites the rules rows, then
# the repository documents options, that name the user. The edges other pages hold to
# an erased document are scrubbed first (a rewrite of those edges only), then both link
# tables' rows go: a user's by edge key and by the user's documents they name, a
# namespace's by its documents and its targets.
_LIVING_TABLES = (
    (L, "loom.document_parses"),
    (L, "loom.document_anchors"),
    (L, "loom.document_open_marks"),
    (L, "loom.document_marks"),
    (L, "loom.document_mark_events"),
)
_LINKS_SCRUB = ("OTHER", "INSERT")
_LINKS = (L, "loom.document_links")
_LINK_TARGETS = (L, "loom.document_link_targets")
_LIVING_DOCUMENTS_USER = (
    "living_documents.delete",
    (
        *_LIVING_TABLES,
        _LINKS_SCRUB,
        _LINKS,
        _LINKS,
        _LINK_TARGETS,
        _LINK_TARGETS,
        ("OTHER", "INSERT"),
        ("OTHER", "INSERT"),
    ),
)
# A namespace's step first rewrites its decisions' addresses in the decision marks of
# other namespaces' pages resting on them, open-marks rows then episodes; its own mark
# rows go with its other rows.
_DECISION_SCRUB = (("OTHER", "INSERT"), ("OTHER", "INSERT"))
_LIVING_DOCUMENTS_NS = (
    "living_documents.delete",
    (
        *_DECISION_SCRUB,
        _LINKS_SCRUB,
        *_LIVING_TABLES,
        _LINKS,
        _LINK_TARGETS,
        (L, "loom.document_rules"),
    ),
)
# Agents' held edits, lightweight in every mode: a user's drafts whole, every version.
_DOCUMENT_DRAFTS = ("document_drafts.delete", ((L, "loom.document_drafts"),))
# The turn maps, lightweight deletes: a user's by whole key.
_DISCUSSION_TURNS_USER = ("discussion_turns.delete_by_user", ((L, "loom.discussion_turns"),))
_DISCUSSION_TURNS_NS = ("discussion_turns.delete", ((L, "loom.discussion_turns"),))
# The tables derived from one item, each owner-keyed table after the one holding its rows
# in another order, lightweight; a user's rows by whole key, every version. A link's
# target check goes after the link, and a namespace's check cursors after its rows.
_LINK_TABLES = (
    (L, "loom.item_link_ends"),
    (L, "loom.item_links"),
    (L, "loom.link_target_checks"),
    (L, "loom.address_aliases"),
    (L, "loom.address_alias_owners"),
)
_FACET_TABLES = ((L, "loom.document_facets"), (L, "loom.document_facet_items"))
_ITEM_FACETS = (
    ("document_facets.delete", (*_FACET_TABLES, (L, "loom.item_derivations"))),
    ("link_audits.delete", ((L, "loom.link_audit_labels"),)),
)
_ITEM_LINKS_NS = (
    ("item_links.delete", (*_LINK_TABLES, (L, "loom.code_index_state"))),
    *_ITEM_FACETS,
)
_ITEM_LINKS_USER = (("item_links.delete", _LINK_TABLES), *_ITEM_FACETS)
# The archive import decisions naming the user rewritten without the name, then their older
# versions deleted; a namespace's jobs and decisions whole.
_ARCHIVE_IMPORTS_USER = (
    "archive_imports.delete",
    (("OTHER", "INSERT"), (D, "loom.knowledge_source_archive_imports")),
)
_ARCHIVE_IMPORTS_NS = ("archive_imports.delete", ((D, "loom.knowledge_source_archive_imports"),))

# The stub answers one namespace that holds sources: its lease taken and released (every
# erased namespace's lease and the turn lease are only read, which writes nothing).
_SOURCES_RETIRE = ("knowledge_sources.retire", (("OTHER", "INSERT"), (D, "loom._migration_lock")))


def _usage_events(
    step: str, write: tuple[str, str], namespaces: int = 1
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Under each namespace's credit-retraction claim, every one taken first and released
    last; a user step's namespaces are the stub's one row."""
    takes = (("OTHER", "INSERT"),) * namespaces
    return (step, (*takes, write, *((D, "loom._migration_lock"),) * namespaces))


def _release_erased(namespaces: int) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Each namespace's holds lease taken and released while its active holds are marked
    (the stub answers none), then the released holds' older versions deleted."""
    lease = (("OTHER", "INSERT"), (D, "loom._migration_lock"))
    return ("legal_holds.release_erased", (*lease * namespaces, (D, "loom.legal_holds")))


def _catalog_index(namespaces: int) -> tuple[str, tuple[tuple[str, str], ...]]:
    """The catalogue lines deleted, as a lightweight delete, under every erased
    namespace's index lease, each taken first and released last."""
    return _usage_events(
        "knowledge_catalog_index.delete", (L, "loom.knowledge_catalog_index"), namespaces
    )


def _push_delete(namespaces: int) -> tuple[str, tuple[tuple[str, str], ...]]:
    return (
        "knowledge_source_push.delete",
        (("OTHER", "INSERT"), (D, "loom.knowledge_source_push"), (D, "loom._migration_lock"))
        * namespaces,
    )


NS_TRACE: list[tuple[str, tuple[tuple[str, str], ...]]] = [
    ("memory.tombstone", ((L, "loom.memory"),)),
    ("memory_embeddings.tombstone", ((L, "loom.memory_embeddings"),)),
    ("shared.tombstone", ((D, "loom.shared"),)),
    ("shared_versions.delete", ((D, "loom.shared_versions"),)),
    ("memory_versions.delete", ((D, "loom.memory_versions"),)),
    ("code_links.delete", _CODE_LINKS),
    ("working_memory.tombstone", ((D, "loom.working_memory"),)),
    ("entity_canonical_map.tombstone", ((D, "loom.entity_canonical_map"),)),
    ("entity_name_keys.delete", ((D, "loom.entity_name_keys"),)),
    ("entity_decisions.delete", ((D, "loom.entity_decisions"),)),
    ("entity_records.delete", ((D, "loom.entity_records"),)),
    ("entity_pairs.delete", ((D, "loom.entity_pairs"),)),
    ("derived_facts.delete", ((D, "loom.derived_facts"),)),
    ("memory_reinforcement.delete", ((D, "loom.memory_reinforcement"),)),
    (
        "raw_evidence.delete",
        (
            (L, "loom.memory_evidence"),
            (D, "loom.memory_extraction_queue"),
            (D, "loom.memory_user_corrections"),
        ),
    ),
    (
        "link_suggestions.delete",
        (
            (D, "loom.memory_suggestion_jobs"),
            (D, "loom.memory_suggestions"),
            (D, "loom.memory_suggestion_rejections"),
        ),
    ),
    ("change_requests.delete", ((D, "loom.memory_change_requests"),)),
    ("memory_chunks.tombstone", ((L, "loom.memory_chunks"),)),
    (
        "source_links.tombstone",
        ((D, "loom.memory_belief_sources"), (D, "loom.memory_chunk_sources")),
    ),
    (
        "graph_links.delete",
        (
            (D, "loom.entity_triple_memories"),
            (D, "loom.entity_edge_memories"),
            (D, "loom.entity_triple_rows"),
            (D, "loom.entity_edge_rows"),
            (D, "loom.entity_type_rows"),
        ),
    ),
    (
        "entity_graph.delete",
        (
            (D, "loom.entity_edges"),
            (D, "loom.entity_triples"),
            (D, "loom.entity_degree"),
        ),
    ),
    ("entity_vectors.delete", ((L, "loom.entity_vectors"),)),
    ("summaries.tombstone", ((L, "loom.session_summaries"), (L, "loom.entity_summaries"))),
    (
        "records.tombstone",
        (
            (D, "loom.memory_records"),
            (D, "loom.memory_record_fields"),
            (D, "loom.memory_record_conflicts"),
            (D, "loom.memory_record_versions"),
        ),
    ),
    # the namespace's edges deleted, then the other namespaces' edges quoting its
    # documents stamped and their older versions deleted
    (
        "decision_sources.delete",
        ((L, "loom.decision_sources"), ("OTHER", "INSERT"), (L, "loom.decision_sources")),
    ),
    # the proposals of the namespace's decisions and those quoting its documents
    ("decision_proposals.delete", ((L, "loom.decision_proposals"),)),
    ("entity_communities.delete", ((D, "loom.entity_communities"),)),
    ("ask_precedents.delete", ((D, "loom.memory_ask_precedents"),)),
    ("llm_response_cache.delete", ((D, "loom.llm_response_cache"),)),
    ("code_answers.delete", ((L, "loom.code_answers"),)),
    ("procedure_runs.delete", ((D, "loom.procedure_runs"),)),
    ("query_nodes.delete", ((D, "loom.query_nodes"),)),
    (
        "session_outcomes.delete",
        ((D, "loom.session_outcomes_by_user"),),
    ),
    _TERM_AGGREGATES,
    ("chunks.supersede", ((L, "loom.chunks"),)),
    _CHUNK_TERMS,
    _chunk_ivf_ns(),
    ("vector_centroids.delete", ((L, "loom.vector_centroids"),)),
    _CHUNK_VECTORS_NS,
    _MEMORY_CHUNK_VECTORS_NS,
    _MEMORY_VECTORS_NS,
    (
        "documents.tombstone",
        (
            (D, "loom.document_blobs"),
            (U, "loom.documents"),
            (D, "loom.blob_uploads"),
            (D, "loom.knowledge_uploads"),
            (D, "loom.knowledge_ingestions"),
            (D, "loom.knowledge_ingest_cancels"),
            (D, "loom.datasets"),
            (D, "loom.dataset_rows"),
            (D, "loom.knowledge_held_items"),
            (L, "loom.documents"),
        ),
    ),
    _DOCUMENT_DRAFTS,
    _LIVING_DOCUMENTS_NS,
    _release_erased(1),
    _DISCUSSION_TURNS_NS,
    *_ITEM_LINKS_NS,
    # The namespaces' label sets, removal entries and mirrors' label items, then the named
    # ones' label settings.
    (
        "label_state.delete",
        (
            (D, "loom.label_removals"),
            (D, "loom.label_sets"),
            (D, "loom.label_item_sets"),
            (D, "loom.namespace_label_settings"),
        ),
    ),
    (
        "conversations.tombstone",
        (
            (L, "loom.conversations"),
            (D, "loom.conversation_threads"),
            (L, "loom.conversation_embeddings"),
        ),
    ),
    ("context_blobs.tombstone", ((L, "loom.context_blobs"),)),
    (
        "session_briefs.delete",
        (
            (D, "loom.session_briefs"),
            (D, "loom.session_brief_revisions"),
            (D, "loom.session_brief_marks"),
        ),
    ),
    ("memory_exposures.delete", ((L, "loom.memory_exposures"),)),
    # each delete after the audit chain's erased markers for its receipts
    (
        "read_receipts.delete",
        (
            ("OTHER", "INSERT"),
            (L, "loom.read_receipts"),
            ("OTHER", "INSERT"),
            (L, "loom.read_receipts_private"),
        ),
    ),
    ("run_reads.delete", ((L, "loom.run_reads"),)),
    ("answer_feedback.delete", ((L, "loom.answer_feedback"),)),
    ("decision_strata.delete", ((L, "loom.decision_strata"),)),
    _usage_events("memory_usage_events.delete", (D, "loom.memory_usage_events")),
    ("search_trace_log.delete", ((D, "loom.search_trace_log"),)),
    (
        "code_search_trace.delete",
        (
            (D, "loom.code_search_trace"),
            (D, "loom.code_search_outcome"),
            (L, "loom.code_hook_events"),
        ),
    ),
    ("live_handles.delete", ((L, "loom.live_handles"),)),
    ("search_misses.delete", ((D, "loom.search_misses"),)),
    ("knowledge_gaps.delete", ((D, "loom.knowledge_gaps"),)),
    (
        "knowledge_reports.delete",
        (("OTHER", "INSERT"), (D, "loom.knowledge_reports"), (D, "loom._migration_lock")),
    ),
    ("speaker_suppressions.delete", ((L, "loom.speaker_suppressions"),)),
    ("speaker_outside_rows.delete", ((L, "loom.speaker_outside_rows"),)),
    (
        "corrections.delete",
        (("OTHER", "INSERT"), (D, "loom.corrections"), (D, "loom._migration_lock")),
    ),
    ("events.delete", ((D, "loom.events"),)),
    ("memory_drops.delete", ((D, "loom.memory_drops"),)),
    ("delete_version_checks.delete", ((D, "loom.delete_version_checks"),)),
    ("memory_webhook_outbox.delete", ((D, "loom.memory_webhook_outbox"),)),
    (
        "learnings_queue.delete",
        (
            ("OTHER", "INSERT"),
            (D, "loom.learnings_supporters"),
            (D, "loom.learnings_queue"),
            (D, "loom._migration_lock"),
        ),
    ),
    ("namespace_guides.delete", ((D, "loom.namespace_guides"),)),
    ("stewardship.delete", ((D, "loom.stewardship_events"),)),
    ("decision_reviews.delete", ((D, "loom.decision_reviews"),)),
    (
        "schema_checks.delete",
        (
            ("OTHER", "INSERT"),  # the schema checks' write fence
            (D, "loom.knowledge_schema_checks"),
            (D, "loom._migration_lock"),
        ),
    ),
    ("skills.delete", ((D, "loom.skill_reviews"), (D, "loom.skills"))),
    (
        "knowledge_suites.delete",
        (
            (D, "loom.knowledge_suites"),
            (D, "loom.knowledge_suite_results"),
            (D, "loom.knowledge_suite_drafts"),
        ),
    ),
    (
        "tasks.delete",
        (
            ("OTHER", "INSERT"),
            (D, "loom.tasks"),
            (D, "loom.task_events"),
            (D, "loom._migration_lock"),
        ),
    ),
    ("agent_runs.delete", ((D, "loom.agent_run_claims"), (D, "loom.agent_runs"))),
    (
        "run_ledger.delete",
        (
            (L, "loom.run_state"),
            (L, "loom.run_checks"),
            (L, "loom.run_intents"),
            (L, "loom.code_run_links"),
        ),
    ),
    (
        "curation.tombstone",
        ((D, "loom.operator_edges"), (D, "loom.conflict_allowlist"), (D, "loom.memory_categories")),
    ),
    ("consolidation_runs.delete", ((D, "loom.consolidation_runs"),)),
    ("projection_failures.delete", ((D, "loom.memory_projection_failures"),)),
    ("idempotency.delete", ((D, "loom.idempotency"), (L, "loom.embedding_cache"))),
    (
        "instance_transfers.drop",
        (
            (L, "loom.instance_transfer_parts"),
            ("OTHER", "INSERT"),  # each transfer's deleted version
            (L, "loom.instance_transfers"),  # its older versions
            (D, "loom.instance_transfer_orgs"),
        ),
    ),
    ("code_index.purge", ()),
    (
        # the vocabulary refs anchored in the code namespace, under its refs lease
        "ontology_code_refs.purge",
        (
            ("OTHER", "INSERT"),  # the lease taken
            (L, "loom.ontology_code_refs"),
            (D, "loom._migration_lock"),  # and released
        ),
    ),
    _CLASS_VECTORS_NS,
    ("authority_copy.forget", ()),
    ("knowledge_composites.delete", ((D, "loom.knowledge_composites"),)),
    ("knowledge_source_listings.delete", ((D, "loom.knowledge_source_listings"),)),
    ("knowledge_source_stats.delete", ((D, "loom.knowledge_source_stats"),)),
    ("knowledge_source_passes.delete", ((D, "loom.knowledge_source_passes"),)),
    ("knowledge_group_members.delete", ((L, "loom.knowledge_group_members"),)),
    ("knowledge_mirrors.forget", ()),
    (
        "copy_rules.delete",
        ((D, "loom.memory_copy_rule_runs"), (D, "loom.memory_copy_rules")),
    ),
]


# The memory rows the later steps read the user's keys from are stamped first and
# deleted, with the summaries built from them, in `memory.retire`.
USER_TRACE: list[tuple[str, tuple[tuple[str, str], ...]]] = [
    ("memory.refusals", _SILENT),
    ("memory.proven_query_by_actor", ()),
    ("memory.tombstone", ((U, "loom.memory"),)),
    (
        "consolidated.tombstone",
        (
            (L, "loom.memory_embeddings"),
            (U, "loom.memory"),
            (D, "loom.memory_code_links"),
            (D, "loom.memory_event_refs"),
        ),
    ),
    # The status of the hypothesis the user's experiment refuted, set again: a new version,
    # inserted, never an ALTER.
    ("kinds.recompute", (("INSERT", "loom.memory"),)),
    # the user's search rows, the summaries' and the shared copies'
    ("memory_embeddings.tombstone", ((L, "loom.memory_embeddings"),) * 3),
    ("code_links.delete", _CODE_LINKS),
    ("working_memory.tombstone", ((D, "loom.working_memory"),)),
    # the copies' search rows again, then the copies
    ("shared.tombstone", ((L, "loom.memory_embeddings"), (D, "loom.shared"))),
    ("shared_versions.delete", ((D, "loom.shared_versions"),)),
    _MEMORY_VECTORS_USER,
    (
        "agent_events.scrub",
        (
            (U, "loom.agent_events"),
            (U, "loom.agent_events_private"),
            ("OTHER", "SYSTEM"),  # wait for the spend rollup's running refresh
            (D, "loom.agent_spend_hourly"),
        ),
    ),
    _usage_events("memory_usage_events.scrub", (U, "loom.memory_usage_events")),
    ("derived_facts.delete", ((D, "loom.derived_facts"),)),
    ("memory_reinforcement.delete", ((D, "loom.memory_reinforcement"),)),
    (
        "raw_evidence.delete",
        (
            (L, "loom.memory_evidence"),
            (D, "loom.memory_extraction_queue"),
            (D, "loom.memory_user_corrections"),
        ),
    ),
    (
        "link_suggestions.delete",
        (
            (D, "loom.memory_suggestion_jobs"),
            (D, "loom.memory_suggestions"),
            (D, "loom.memory_suggestion_rejections"),
        ),
    ),
    (
        "change_requests.delete",
        ((D, "loom.memory_change_requests"), (U, "loom.memory_change_requests")),
    ),
    ("memory_chunks.tombstone", ((L, "loom.memory_chunks"), (L, "loom.memory_chunks"))),
    _MEMORY_CHUNK_VECTORS_USER,
    (
        "source_links.tombstone",
        (
            (D, "loom.memory_belief_sources"),
            (D, "loom.memory_chunk_sources"),
        ),
    ),
    ("entity_vectors.delete", ((L, "loom.entity_vectors"), (L, "loom.entity_vectors"))),
    ("entity_names.prune", ()),  # the stub's link tables hold no names
    (
        "graph_links.delete",
        (
            # first the graph rows and communities its links alone hold
            (D, "loom.entity_triples"),
            (D, "loom.entity_edges"),
            (D, "loom.entity_communities"),
            # the user's row links, then the summaries'
            (D, "loom.entity_triple_rows"),
            (D, "loom.entity_triple_rows"),
            (D, "loom.entity_edge_rows"),
            (D, "loom.entity_edge_rows"),
            (D, "loom.entity_type_rows"),
            (D, "loom.entity_type_rows"),
            (D, "loom.entity_triple_memories"),
            (D, "loom.entity_edge_memories"),
        ),
    ),
    ("llm_response_cache.delete", ((D, "loom.llm_response_cache"),)),
    ("ask_precedents.delete", ((D, "loom.memory_ask_precedents"),)),
    ("code_answers.delete", ((L, "loom.code_answers"),)),
    ("memory_versions.delete", ((D, "loom.memory_versions"), (D, "loom.memory_versions"))),
    (
        "summaries.tombstone",
        (
            (L, "loom.session_summaries"),
            (L, "loom.entity_summaries"),
        ),
    ),
    (
        "records.tombstone",
        (
            (D, "loom.memory_record_fields"),
            (D, "loom.memory_record_conflicts"),
            (D, "loom.memory_records"),
            (D, "loom.memory_record_versions"),
        ),
    ),
    ("session_outcomes.delete", ((D, "loom.session_outcomes_by_user"),)),
    _class_vectors_user("entities"),
    (
        "memory.retire",
        (
            # the user's late rows stamped, the summaries' and the user's search rows
            # deleted, the answers that quoted either, the shared copies with their search
            # rows and what a summary written since fed, the spelling counts rebuilt after
            # the last search row's delete, then the rows
            (U, "loom.memory"),
            (L, "loom.memory_embeddings"),
            (U, "loom.memory"),
            (D, "loom.memory_code_links"),
            (D, "loom.memory_event_refs"),
            (L, "loom.memory_embeddings"),
            (D, "loom.llm_response_cache"),
            (D, "loom.memory_ask_precedents"),
            (L, "loom.code_answers"),
            (L, "loom.memory_embeddings"),
            (D, "loom.shared"),
            (D, "loom.shared_versions"),
            (L, "loom.memory_chunks"),
            (L, "loom.memory_chunks"),
            (L, "loom.entity_vectors"),
            (L, "loom.entity_vectors"),
            (D, "loom.entity_triples"),
            (D, "loom.entity_edges"),
            (D, "loom.entity_communities"),
            (D, "loom.entity_triple_rows"),
            (D, "loom.entity_triple_rows"),
            (D, "loom.entity_edge_rows"),
            (D, "loom.entity_edge_rows"),
            (D, "loom.entity_type_rows"),
            (D, "loom.entity_type_rows"),
            (D, "loom.entity_triple_memories"),
            (D, "loom.entity_edge_memories"),
            (D, "loom.memory_versions"),
            (D, "loom.memory_versions"),
            *_SPELLINGS_REBUILD,
            (L, "loom.memory"),
            (L, "loom.memory"),
        ),
    ),
    ("chunks.supersede", ((L, "loom.chunks"),)),
    _CHUNK_TERMS,
    _CHUNK_IVF_USER,
    _CHUNK_VECTORS_USER,
    # the edges quoting the user's documents stamped, their older versions deleted
    ("decision_sources.scrub", (("OTHER", "INSERT"), (L, "loom.decision_sources"))),
    # the proposals quoting the user's documents
    ("decision_proposals.delete_by_user", ((L, "loom.decision_proposals"),)),
    (
        "documents.tombstone",
        (
            (D, "loom.document_blobs"),
            (U, "loom.documents"),
            (D, "loom.blob_uploads"),
            ("OTHER", "INSERT"),
            (D, "loom.knowledge_uploads"),
            (D, "loom.knowledge_ingestions"),
            (D, "loom.knowledge_ingest_cancels"),
            (D, "loom.datasets"),
            (D, "loom.dataset_rows"),
            (D, "loom.knowledge_held_items"),
            (U, "loom.documents"),
            (L, "loom.documents"),
        ),
    ),
    _DOCUMENT_DRAFTS,
    _LIVING_DOCUMENTS_USER,
    _DISCUSSION_TURNS_USER,
    *_ITEM_LINKS_USER,
    _ARCHIVE_IMPORTS_USER,
    # The user's name blanked on the evidence pack exports they made: no live row names
    # them here, so no older version is deleted.
    ("compliance_exports.scrub", (("OTHER", "INSERT"),)),
    # The user's addresses held out of the org identity source's turns, then the org's
    # memberships that name them rewritten without them and the older versions deleted.
    ("org_identity_members.rewrite", ((L, "loom.knowledge_group_members"),)),
    # The user's email aliases, then their name off the aliases they entered for others,
    # under the org's alias lease.
    (
        "person_aliases.delete",
        (
            ("OTHER", "INSERT"),
            (D, "loom.person_aliases"),
            (U, "loom.person_aliases"),
            (D, "loom._migration_lock"),
        ),
    ),
    ("grants.revoke", ((D, "loom.namespace_grants"),)),
    # No consent names the user: the step writes nothing.
    ("delegation_consents.delete", _SILENT),
    ("stewardship.scrub", ((U, "loom.stewardship_events"),)),
    ("decision_reviews.scrub", ((U, "loom.decision_reviews"),)),
    # The checks and locks naming the user on any memory, then the versions they wrote of
    # the memories not their own and the markers of the conflicts they settled.
    (
        "memory_principals.scrub",
        (
            (U, "loom.memory"),
            (U, "loom.memory_versions"),
            (U, "loom.memory"),
            (U, "loom.memory_versions"),
            (U, "loom.memory"),
            (U, "loom.memory_versions"),
        ),
    ),
    (
        "source_rules.blank_requester",
        ((U, "loom.knowledge_source_rules"), (U, "loom.knowledge_source_changes")),
    ),
    (
        "schema_checks.scrub",
        (
            ("OTHER", "INSERT"),  # the schema checks' write fence
            (U, "loom.knowledge_schema_checks"),
            (D, "loom._migration_lock"),
        ),
    ),
    ("entity_decisions.scrub", ((U, "loom.entity_decisions"),)),
    # the user's principal off the pair rows, then the records written under their id
    (
        "entity.erase_person",
        (("OTHER", "INSERT"), (D, "loom.entity_pairs"), (D, "loom.entity_records")),
    ),
    (
        "tasks.person_delete",
        (("OTHER", "INSERT"), (D, "loom.tasks"), (D, "loom._migration_lock")),
    ),
    ("groups.remove_member", (("OTHER", "INSERT"),)),
    ("personal.retire", (("OTHER", "INSERT"),)),
    (
        "collections.forget_owner",
        (
            ("OTHER", "INSERT"),
            ("OTHER", "INSERT"),
        ),
    ),
    ("namespaces.forget_optout_adder", ()),
    ("subject_last_seen.delete", ((D, "loom.subject_last_seen"),)),
    # The conversation index's reset request, while the turns still name its namespaces.
    ("class_vectors.mark_conversations", (("OTHER", "INSERT"),)),
    ("tasks.delete", (("OTHER", "INSERT"), (D, "loom.task_events"), (D, "loom._migration_lock"))),
    (
        "conversations.tombstone",
        (
            (L, "loom.conversations"),
            (D, "loom.conversation_threads"),
            (L, "loom.conversation_embeddings"),
        ),
    ),
    ("context_blobs.tombstone", ((L, "loom.context_blobs"),)),
    (
        "session_briefs.delete",
        (
            (D, "loom.session_briefs"),
            (D, "loom.session_brief_revisions"),
            (D, "loom.session_brief_marks"),
        ),
    ),
    ("memory_exposures.delete", ((L, "loom.memory_exposures"),)),
    # each delete after the audit chain's erased markers for its receipts
    (
        "read_receipts.delete",
        (
            ("OTHER", "INSERT"),
            (L, "loom.read_receipts"),
            ("OTHER", "INSERT"),
            (L, "loom.read_receipts_private"),
        ),
    ),
    ("run_reads.delete", ((L, "loom.run_reads"),)),
    ("answer_feedback.delete", ((L, "loom.answer_feedback"),)),
    ("decision_strata.delete", ((L, "loom.decision_strata"),)),
    (
        "code_search_trace.delete",
        (
            (D, "loom.code_search_trace"),
            (D, "loom.code_search_outcome"),
            (L, "loom.code_hook_events"),
        ),
    ),
    ("live_handles.delete", ((L, "loom.live_handles"),)),
    ("search_misses.delete", ((D, "loom.knowledge_gaps"), (D, "loom.search_misses"))),
    (
        "knowledge_reports.delete",
        (
            ("OTHER", "INSERT"),  # the reports' write fence
            (D, "loom.knowledge_reports"),
            (U, "loom.knowledge_reports"),
            (D, "loom._migration_lock"),
        ),
    ),
    ("speaker_outside_rows.delete", ((L, "loom.speaker_outside_rows"),)),
    (
        "corrections.delete",
        (
            ("OTHER", "INSERT"),  # the corrections' write fence
            (D, "loom.corrections"),
            (U, "loom.corrections"),
            (D, "loom._migration_lock"),
        ),
    ),
    ("events.delete", ((D, "loom.events"),)),
    ("delete_version_checks.delete", ((D, "loom.delete_version_checks"),)),
    ("memory_webhook_outbox.delete", ((D, "loom.memory_webhook_outbox"),)),
    (
        "agent_runs.delete",
        (
            (D, "loom.agent_run_claims"),
            (D, "loom.agent_runs"),
        ),
    ),
    (
        "run_ledger.delete",
        (
            (L, "loom.run_state"),
            (L, "loom.run_checks"),
            (L, "loom.run_intents"),
            (L, "loom.code_run_links"),
        ),
    ),
    ("learnings_queue.delete", ((D, "loom.learnings_supporters"),)),
    ("consolidation_runs.delete", ((D, "loom.consolidation_runs"),)),
    ("projection_failures.delete", ((D, "loom.memory_projection_failures"),)),
    (
        "idempotency.delete",
        (
            (D, "loom.idempotency"),
            (L, "loom.embedding_cache"),
        ),
    ),
    (
        "instance_transfers.drop",
        (
            (L, "loom.instance_transfer_parts"),
            ("OTHER", "INSERT"),  # each transfer's deleted version
            (L, "loom.instance_transfers"),  # its older versions
            (D, "loom.instance_transfer_orgs"),
        ),
    ),
    _class_vectors_user("conversations"),
    # The label sets that hold the user's person entry.
    ("label_state.delete", ((D, "loom.label_sets"),)),
]


def _with_tail(
    trace: list[tuple[str, tuple[tuple[str, str], ...]]], backends: list[str]
) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    return [
        *trace,
        *[(b, _SILENT) for b in backends],
        # no namespace of the fakes is held, so the step records no wait
        ("erasure_hold_waits.record", _SILENT),
        ("verify.residue", _SILENT),
    ]


def _claims(
    trace: list[tuple[str, tuple[tuple[str, str], ...]]], namespaces: int
) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    """`trace` with the usage events' delete under one claim per erased namespace, the
    legal holds' marks and the copy rows' delete under one lease per erased namespace,
    and the catalogue lines' delete under one index lease per erased namespace, after
    the source stats'."""
    step = "memory_usage_events.delete"
    usage = _usage_events(step, (D, "loom.memory_usage_events"), namespaces)
    holds = _release_erased(namespaces)
    ivf = _chunk_ivf_ns(namespaces)
    by_name = {step: usage, holds[0]: holds, ivf[0]: ivf}
    out = [by_name.get(name, (name, w)) for name, w in trace]
    stats = next(i for i, (name, _) in enumerate(out) if name == "knowledge_source_stats.delete")
    out.insert(stats + 1, _catalog_index(namespaces))
    return out


PEOPLE = "document_people.scrub"
COPY = "authority_copy.forget"


async def test_user_saga_trace(run: Any) -> None:
    """The user's name on others' documents, as `<erased>`, is rewritten after the last
    backend's step, and the removal from a pre-copy follows it, before the record of
    held documents."""
    assert await run("user_id", "alice") == [
        *USER_TRACE,
        *[(b, _SILENT) for b in USER_BACKENDS],
        (PEOPLE, ((U, "loom.documents"),)),
        (COPY, _SILENT),  # no pre-copy exists
        # no namespace of the fakes is held, so the step records no wait
        ("erasure_hold_waits.record", _SILENT),
        ("verify.residue", _SILENT),
    ]
    assert PEOPLE in run.last["out"].steps_completed


@pytest.mark.parametrize("postgres", [False, True])
async def test_a_user_saga_rewrites_the_users_name_on_documents_after_every_step_but_a_pre_copys_removal(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a step of a user saga other than the removal from a pre-copy, which
    only a ClickHouse-authority saga runs, follows `document_people.scrub`, or when the
    saga runs the rewrite anywhere but right after the last backend's step: the step
    fails while a name is still stored, so only the steps that must follow it stand
    behind it, the copy's removal, the record of held documents and the census."""
    from types import SimpleNamespace

    from server.core import pg
    from server.erasure.app import saga, saga_steps

    calls: list[str] = []

    async def recorded(*, step_name: str, **kw: Any) -> Any:
        calls.append(step_name)
        return SimpleNamespace(step=step_name, rows_affected=0, notes="")

    async def noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(saga, "_do_step", recorded)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", noop)
    monkeypatch.setattr(saga, "pin_person_hashes", noop)  # no directory to read
    names = [name for name, _ in saga_steps.authority_steps(saga_steps.USER_STEPS)]
    copy = [] if postgres else [COPY]
    assert names[names.index(PEOPLE) :] == [PEOPLE, *copy] and names.count(PEOPLE) == 1
    assert PEOPLE in saga_steps.DOCUMENT_STEPS  # a legal hold's release leg runs it
    assert PEOPLE not in [name for name, _ in saga_steps.NAMESPACE_STEPS]
    await saga._saga_user_id("o", "alice", completed=set(), row={})
    assert calls == [
        *names[: names.index(PEOPLE)],
        *USER_BACKENDS,
        PEOPLE,
        *copy,
        "erasure_hold_waits.record",
        "verify.residue",
    ]


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "backends"),
    [
        ("namespace", "a", NS_BACKENDS),
        ("namespace_list", _ns_list(external=True), NS_BACKENDS),
        ("namespace_list", _ns_list(external=False), []),
    ],
)
async def test_namespace_saga_trace(
    run: Any, scope_type: str, scope_value: str, backends: list[str]
) -> None:
    """Every row is deleted, none tombstoned: the wide tables by a lightweight DELETE,
    the narrow ones by an ALTER DELETE. Each named namespace's derived shadow is erased
    with it, so a step that takes a lease a namespace takes one for the shadow too."""
    erased = 2 * (1 if scope_type == "namespace" else 2)
    want = [
        # Before the sources retire, the owner notices recorded in the ledger row: no
        # source of the fakes holds an owner's data, so none.
        ("source_owner.capture", _SILENT),
        # Each named namespace's new incarnation: one insert, no mutation.
        ("namespace_incarnations.bump", _SILENT),
        # No plan in the request row: no read, no statement.
        ("label_reached.erase", _SILENT),
        ("memory.refusals", _SILENT),
        _SOURCES_RETIRE,
        # A count of the open audio and video jobs: it changes nothing.
        ("media_jobs.cut", _SILENT),
        _ARCHIVE_IMPORTS_NS,
        _push_delete(erased),
        # No consent names the namespace: the step writes nothing.
        ("delegation_consents.delete", _SILENT),
        (
            "query_history_sources.delete",
            (
                ("OTHER", "INSERT"),
                (D, "loom.query_history_sources"),
                (D, "loom._migration_lock"),
            ),
        ),
        (
            "live_sources.delete",
            (
                ("OTHER", "INSERT"),
                (D, "loom.live_sources"),
                (D, "loom.live_specs"),
                (D, "loom._migration_lock"),
            ),
        ),
        # Once every delete is done, each notice sent: none here.
        *_with_tail([*_claims(NS_TRACE, erased), ("source_owner.notify", _SILENT)], backends),
    ]
    assert await run(scope_type, scope_value) == want


@pytest.mark.parametrize(("scope_type", "scope_value"), [("user_id", "alice"), ("namespace", "a")])
async def test_every_census_owner_step_runs(run: Any, scope_type: str, scope_value: str) -> None:
    """A table the census counts is erased by a step the saga actually runs."""
    names = {name for name, _ in await run(scope_type, scope_value)}
    owners = set(erasure_census.step_owners(scope_type))
    assert owners <= names, sorted(owners - names)


async def test_unconfigured_backends_are_noted_as_stubs(run: Any) -> None:
    await run("namespace", "a")
    notes = {s.step: s.notes for s in run.last["out"].steps}
    assert {b: notes[b] for b in NS_BACKENDS} == dict.fromkeys(NS_BACKENDS, "stub: not configured")
    assert notes["memory.tombstone"] == ""


def test_a_code_link_erasure_waits_longer_than_a_linking_pass_runs() -> None:
    from server.erasure.app import saga_steps
    from server.workers.registry import _WORKERS, _spec_for

    (row,) = [w for w in _WORKERS if w.name == "memory_code_links"]
    assert _spec_for(row).deadline_seconds() < saga_steps._LINK_PASS_WAIT_S


@pytest.mark.parametrize("scope", ["user_id", "namespace"])
def test_under_postgres_the_run_claims_step_runs_right_after_the_runs_step(
    scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres the claims are deleted right after `agent_runs.delete`, where a
    ClickHouse-only saga drops the KeeperMap's: in either mode, only a begin that claims
    after that point and dies before its release leaves a claim behind.
    `agent_runs.delete` sends Keeper no delete under Postgres (`test_erasure_late_steps.py`)."""
    from server.core import pg
    from server.erasure.app import saga_steps

    steps = saga_steps.USER_STEPS if scope == "user_id" else saga_steps.NAMESPACE_STEPS
    monkeypatch.setattr(pg, "enabled", lambda: True)
    names = [name for name, _ in saga_steps.authority_steps(steps)]
    assert names.index("pg_run_claims.delete") == names.index("agent_runs.delete") + 1
    assert "pg_run_claims.delete" in saga_steps.PG_ONLY_STEPS
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert "pg_run_claims.delete" not in [n for n, _ in saga_steps.authority_steps(steps)]


@pytest.mark.parametrize("scope", ["user_id", "namespace"])
def test_under_postgres_the_tasks_step_runs_beside_the_jobs_step(
    scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pg_tasks.delete` runs right after `pg_cell_jobs.delete`, before every ClickHouse
    step: a user's reminder and question tasks before `tasks.person_delete`, a
    namespace's tasks before `tasks.delete`. A ClickHouse-only saga runs neither the step
    nor a statement of it."""
    from server.core import pg
    from server.erasure.app import saga_steps

    steps = saga_steps.USER_STEPS if scope == "user_id" else saga_steps.NAMESPACE_STEPS
    monkeypatch.setattr(pg, "enabled", lambda: True)
    names = [name for name, _ in saga_steps.authority_steps(steps)]
    tasks = names.index("pg_tasks.delete")
    assert names[tasks - 1] == "pg_cell_jobs.delete"
    assert tasks < names.index("memory.tombstone")
    assert "pg_tasks.delete" in saga_steps.PG_ONLY_STEPS
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert "pg_tasks.delete" not in [n for n, _ in saga_steps.authority_steps(steps)]


def test_under_postgres_the_task_outbox_step_runs_after_the_tasks_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace's `pg_task_outbox.delete` runs right after `pg_tasks.delete`, so no
    transition of its tasks commits another event, and before `tasks.delete` deletes the
    events that landed. A user scope has none: a task event names user '-'. A
    ClickHouse-only saga runs no such step."""
    from server.core import pg
    from server.erasure.app import saga_steps

    monkeypatch.setattr(pg, "enabled", lambda: True)
    names = [name for name, _ in saga_steps.authority_steps(saga_steps.NAMESPACE_STEPS)]
    outbox = names.index("pg_task_outbox.delete")
    assert names[outbox - 1] == "pg_tasks.delete"
    assert outbox < names.index("tasks.delete")
    assert "pg_task_outbox.delete" in saga_steps.PG_ONLY_STEPS
    user = [name for name, _ in saga_steps.authority_steps(saga_steps.USER_STEPS)]
    assert "pg_task_outbox.delete" not in user
    monkeypatch.setattr(pg, "enabled", lambda: False)
    names = [name for name, _ in saga_steps.authority_steps(saga_steps.NAMESPACE_STEPS)]
    assert "pg_task_outbox.delete" not in names
