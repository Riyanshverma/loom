"""Every table with a column naming a namespace (any column whose name holds `namespace`,
starts with `ns_`, or is a scope) is either read by the in-use check of a new name, or
exempt here with the reason a later owner of the name would inherit nothing from its
rows. A new table must be put in one or the other: unlisted, this test fails."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.erasure.store.census import namespace_tables
from server.erasure.store.steps_pg import PG_IN_USE_FROZEN, PG_IN_USE_LIVE, PG_IN_USE_TABLES
from server.identity.store.namespace_census import STATE_TABLES
from tests.unit._pg_tables import migrated_sql
from tests.unit.test_migrations_additive import _without_comments

ROOT = Path(__file__).resolve().parents[2]
_CREATE = re.compile(r"CREATE\s+(?:\w+\s+)*TABLE\s+(?:IF NOT EXISTS\s+)?([\w.]+)\s*\(", re.I)
# The tail stops at the next ALTER TABLE, so a statement with no `;` takes no column of the next.
_ALTER = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([\w.\"]+)((?:(?!ALTER\s+TABLE)[^;])*);", re.I
)
# Postgres takes ADD without the word COLUMN.
_ADD_COLUMN = re.compile(r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(\w+)", re.I)

_DERIVED = "derived from rows the check reads, or rebuilt from them"
_REQUEST = "records an admitted request (telemetry, audit, usage), not the name's content"
_CODE = "derived from the code index, whose content tables the census reads (code_chunks)"
_TRACKER = "a public tracker record or its rollup; no private content"
_CONFIG = "shapes or refuses writes; holds no content and names no outside target"
_TRANSIENT = "a short-lived claim or projection in Keeper"
_STORED_ANSWER = (
    "a stored answer of a keyed call, served only to the subject, operation and key it "
    "was stored for, so a later owner of the name is served no answer but one of its own "
    "call; row_namespace names the namespace that held the row its call addressed, "
    "handler_checks names the namespaces the call's handler checked, served_namespaces "
    "the ones it noted it served from, served_items the mirrored documents it served, and "
    "the namespace erasure deletes the org's stored answers"
)
_SOURCE_CONTROLS = (
    "a source's retention controls, changes or kept items: settings, ids, counts and who "
    "confirmed or asked, no "
    "content; a row counts only for the source id it was written for, which a later "
    "owner's source does not carry, and the namespace erasure deletes them"
)

_RUN_READS = (
    "read back only by run key (`reads_of`), so no read serves them to an owner of the "
    "name; names, no content, kept `run_reads_retention_days`"
)

_GOVERNANCE_OUTBOX = (
    "one record per removal: ids, offsets and hashes, no content; no read serves a "
    "namespace's rows from it, so a later owner of the name inherits nothing"
)
EXEMPT: dict[str, str] = {
    "loom.governance_outbox": _GOVERNANCE_OUTBOX,
    "loom.memory_refusals": "hash-only refusal policy intentionally survives namespace reuse; no content or outside target",
    "loom.namespaces": "the registry row, which every path reads before the check",
    "loom.namespace_invites": "made only on an active name, whose registry row keeps it",
    "loom.analysis_canary": "the analysis probe's one row, at org '' and namespace '', a scope no tenant uses",
    "loom.instance_transfers": "a platform admin's transfer ledger, keyed by id; its namespaces name what an export copies",
    "loom.document_rules": "the name's document rules (a repository id and a switch); no content, and the namespace erasure deletes them",
    "loom.document_removals": (
        "removal records: an address, its hash and a cause, no content; a record acts only "
        "on the doc_ids it removed, and a later owner's documents carry new ones"
    ),
    "loom.knowledge_source_archive_imports": (
        "a source's archive import jobs and the decisions on them: ids, counts, part hashes "
        "and the deciding principals, no content; a job acts only for the source id it was "
        "written for, which a later owner's source does not carry, and the namespace "
        "erasure deletes them"
    ),
    "loom.knowledge_source_controls": _SOURCE_CONTROLS,
    "loom.knowledge_source_changes": _SOURCE_CONTROLS,
    "loom.knowledge_source_kept_items": _SOURCE_CONTROLS,
    "loom.knowledge_source_rules": (
        "a source's exclusion rules: an admin's typed values and notes, which may name a "
        "participant or a document's title; a rule applies only to the source id it was "
        "written for, which a later owner's source does not carry, and the namespace "
        "erasure deletes them"
    ),
    "loom.knowledge_source_cards": (
        "an admin's description and tags of a source or a repository document set; a "
        "source's card counts only for the source id it was written for, which a later "
        "owner's source does not carry, and the namespace erasure deletes them"
    ),
    "loom.knowledge_source_unread": (
        "a source's unread sample: addresses, reasons and rule ids, no content; read only "
        "by the source id and listing id it was written for, which a later owner's source "
        "does not carry, and the namespace erasure deletes them"
    ),
    "loom.link_audit_labels": (
        "audit samples of a source's reference extractor and their labels: addresses and "
        "spans of the sampled items, no text; a sample is of the source name and extractor "
        "version it was drawn for, its items are live rows of the name, which the check "
        "reads, and the namespace erasure deletes them"
    ),
    "loom.legal_holds": (
        "a matter and its targets, no document text; a namespace with an active hold is "
        "never removed, and the namespace erasure scrubs a released hold to its number"
    ),
    "loom.erasure_hold_waits": (
        "addresses an erasure waits on, no content; each row finishes when the release runs "
        "the erasure's remaining steps, and a waiting row's document is a live row of the "
        "name, which the check reads"
    ),
    "loom.speaker_erasure_items": (
        "a speaker erasure's write-ahead lists and a person preview's record: addresses, "
        "revisions, hashes and decision keys, no content; read only by the saga of the "
        "erasure id, or the confirmation of the preview id, they were written for, which a "
        "later owner of the name does not carry, and aged out by their TTL"
    ),
    "loom.idempotency": _STORED_ANSWER,
    # derived
    "loom.chunk_supersessions": _DERIVED,
    "loom.chunk_vector_state": (
        "the method, reset requests and build state of the name's document vector index, "
        "and the state of its postings; no content, and both are built only from the "
        "name's own chunks"
    ),
    "loom.memory_vector_state": (
        "the method, size, reset and purge requests and build state of the name's memory "
        "vector index; no memory text, and it is built only from the name's own "
        "memory_embeddings rows"
    ),
    **dict.fromkeys(
        (
            "loom.code_vector_state",
            "loom.conversations_vector_state",
            "loom.entities_vector_state",
            "loom.tracker_vector_state",
            "loom.other_vector_state",
        ),
        "the method, reset requests and build state of the name's index of a vector class; "
        "no content, and it is built only from the name's own rows of the class's tables",
    ),
    "loom.chunk_term_freq": _DERIVED,
    "loom.memory_term_freq": _DERIVED,
    "loom.memory_doc_stats": _DERIVED,
    "loom.session_term_freq": _DERIVED,
    "loom.namespace_calibration_result": _DERIVED,
    "loom.namespace_finding_counts": _DERIVED,
    "loom.stored_advice": _DERIVED,
    "loom.namespace_write_marks": _DERIVED,
    "loom.memory_code_links": _DERIVED,
    "loom.memory_code_link_queue": _DERIVED,
    "loom.memory_event_refs": _DERIVED,
    "loom.blob_uploads": "records who uploaded which original; no content",
    "loom.document_anchors": "beside its document's loom.documents row, which the check reads, and erased with it",
    "loom.conversation_states": (
        "a message's saved state, beside its loom.conversations rows, which the check reads"
    ),
    "loom.document_mark_events": (
        "the transitions of a document's marks, beside its loom.documents row, which the "
        "check reads; no text"
    ),
    "loom.document_links": (
        "a page's built-from edges: one declared in the name is beside its page's "
        "loom.documents row, which the check reads, and one declared in another namespace "
        "is that namespace's, naming only an address here"
    ),
    "loom.document_link_targets": "the reverse index of loom.document_links, filled by its view",
    "loom.item_link_ends": (
        "the two end rows of each loom.item_links row, filled by its view; the check reads "
        "the links"
    ),
    "loom.address_aliases": (
        "the rows of loom.address_alias_owners ordered by alias; its view fills that table, "
        "which the check reads"
    ),
    "loom.decision_proposals": (
        "a proposal belongs to a decision with the matching key, whose rows the lookup "
        "reads; the cited namespace identifies the document it quotes"
    ),
    "loom.decision_sources": (
        "an edge belongs to a decision with the matching memory id, whose rows the lookup "
        "reads; the cited namespace identifies the document on that edge"
    ),
    "loom.namespace_snapshots": "counts and the source name of a snapshot; its payload is never stored",
    "loom.llm_response_cache": _DERIVED,
    "loom.code_answers": "an answer cache kept with its index's retired registry row; the memory rows it quotes are read",
    "loom.answer_feedback": (
        "an assistant answer's hash, the namespaces it read and its labels, counted by its "
        "own predicate (the namespace asked in or any namespace read); no read serves its "
        "rows, and the namespace erasure deletes them"
    ),
    "loom.query_nodes": "beside its memory's rows, which the check reads, and erased with them",
    "loom.procedure_runs": "beside its memory's rows, which the check reads, and erased with them",
    "loom.qa_item_embeddings": _TRACKER,
    "loom.qa_fail_hours": _TRACKER,
    "loom.qa_link_candidates": _TRACKER,
    "loom.qa_rollup_days": _TRACKER,
    "loom.qa_test_daily": _TRACKER,
    "loom.code_backport_gaps": _CODE,
    "loom.erasure_reversals": "records an erasure; holds no content",
    "loom.retention_restamps": "a TTL recalculation's progress per table; holds no content",
    "loom.retention_backfills": "a retention backfill's progress per table; holds no content",
    "loom.machine_identities": "a bot's roles, written only for a registered name, whose row stays",
    "loom.delegation_consents": (
        "a consent grants nothing alone: a token under it reads a name through the person's "
        "live grant or an org-readable configured repository, both of which the check counts; "
        "the namespace erasure deletes it"
    ),
    "loom.service_accounts": "its authority on a name is its creator's or its own live grant",
    "loom.oauth_state": "flows, clients and refresh tokens for names a registered row holds",
    "loom.user_state": "a person's default pick; no authority",
    "loom.run_reads": _RUN_READS,
    # requests
    "loom.agent_cost_rollup_daily": _REQUEST,
    "loom.agent_events": _REQUEST,
    "loom.agent_events_private": _REQUEST,
    "loom.agent_spend_hourly": _REQUEST,
    "loom.agent_turn_usage": _REQUEST,
    "loom.audit_log": _REQUEST,
    "loom.write_trace": _REQUEST,
    "loom.policy_decisions": _REQUEST,
    "loom.memory_usage_events": _REQUEST,
    "loom.memory_usage_totals": _REQUEST,
    "loom.memory_served_daily": _REQUEST,
    "loom.memory_exposure_breadth_hourly": _REQUEST,
    "loom.namespace_visits": _REQUEST,
    "loom.session_outcomes_by_user": _REQUEST,
    "loom.worker_status": _REQUEST,
    # transient
    "loom.agent_run_claims": _TRANSIENT,
    "loom.graph_projections": _TRANSIENT,
    # configuration
    "loom.blacklist": _CONFIG,
    "loom.categories": _CONFIG,
    "loom.extraction_policies": _CONFIG,
    "loom.namespace_policies": _CONFIG,
    "loom.namespace_ontology": _CONFIG,
    "loom.ontology_code_refs": (
        "the follow state of the code refs loom.namespace_ontology stores: every read keeps "
        "a row only while an accepted entry of the name still stores its ref, so a row "
        "goes with the configuration it follows"
    ),
    "loom.ontology_files": (
        "the file versions the vocabulary loom.namespace_ontology stores was applied from: "
        "labels, commit ids, a count and the applying principal, as that vocabulary's rows "
        "hold, no content; they stay with that vocabulary, which a later owner of the name "
        "keeps too, so the commit a plan takes as its base still describes the terms the "
        "name holds"
    ),
    "loom.namespace_types": _CONFIG,
    "loom.memory_schemas": _CONFIG,
    "loom.memory_schema_fields": _CONFIG,
    "loom.profile_schemas": _CONFIG,
    "loom.memory_copy_rules": (
        "a rule a later owner of the name finds is inert: it runs only on its owner's "
        "authority, with the roles a copy by hand needs, it writes proposals the "
        "namespace's administrators decide, and any administrator deletes it"
    ),
    "loom.memory_copy_rule_runs": (
        "the last run of a rule: times, counts and codes, read only beside a "
        "live rule of the name, and a run that started before its rule was saved is ignored"
    ),
    # the code index: every purged table is a census row but the one a view rebuilds
    "loom.code_term_df": _CODE,
    "loom.namespace_incarnations": (
        "a counter per erased namespace, no content; a later owner of the name writes "
        "under the incarnation it records, which no earlier label entry names"
    ),
    "loom.namespace_label_settings": (
        "the name's label options; no content, and the namespace erasure deletes them"
    ),
}

PG_EXEMPT: dict[str, str] = {
    "loom.governance_outbox": _GOVERNANCE_OUTBOX,
    "loom.cursors": (
        "a document source's sync state (stamps, statuses, counters, upstream ids) and the "
        "boot copy's record under org ''; each row names the registry source id it was "
        "written for and every read passes the id of the source it holds, so a later owner "
        "of the name reads none of an earlier source's state, restored or not, and the "
        "namespace erasure deletes them"
    ),
    "loom.cursor_entries": (
        "the map entries of a loom.cursors row, read only through that row once its source "
        "id matches, replaced by the next write of the current source, and deleted with it "
        "by the namespace erasure"
    ),
    "loom.record_schemas": _CONFIG,
    "loom.legal_holds": (
        "the record of the namespace's legal holds, which no request reads: a matter and "
        "its targets, no document text; a namespace with an active hold is never removed, "
        "and the namespace erasure scrubs a released hold to its number in both stores"
    ),
    "loom.knowledge_source_exclusions": (
        "a source's exclusion list; each row names the source id it was written for and a "
        "source reads only a list written for its own id, so a later owner of the name "
        "reads none of an earlier source's, and the namespace erasure deletes them"
    ),
    "loom.memory_refusals": "hash-only refusal policy intentionally survives namespace reuse; no content or outside target",
    "loom.namespaces": "the registry's head, which every path reads before the check",
    "loom.namespace_types": _CONFIG,
    "loom.memory_deliveries": "which targets a revision still owes; beside its journal row",
    "loom.memory_unconfirmed": "rows not yet seen on every replica; keys and versions",
    "loom.memory_journal_floor": (
        "the highest seq and newest commit time a namespace's journal lacks (its dropped "
        "partitions', or its authority migration's), and the latest time the journal may "
        "lack a commit or a late delivery of"
    ),
    "loom.memory_redactions": "a redaction's record; kept past its namespace's last memory",
    "loom.knowledge_published": (
        "a published version's text, kept for the restore horizon and read only by a "
        "restore's hold beside its head; the namespace erasure deletes it"
    ),
    "loom.memory_usage_counters": "the usage fold's counts of a memory; beside its head",
    "loom.content_keys": "a memory's content key; beside its rows",
    "loom.content_key_retirements": (
        "an org's retirement state; its cursor names the namespace a key pass reached, no content"
    ),
    "loom.shared_sources": "the sources of a shared head, which the in-use check reads",
    "loom.erased_memories": "evidence that rows were erased; holds no content",
    "loom.erased_documents": "evidence that documents were erased; holds no content",
    "loom.audit_outbox": _REQUEST,
    "loom.scope_generations": "a counter per scope; no content",
    "loom.graph_inflight": "the graph projections in flight; ids and start times, no content",
    "loom.graph_writes": "a graph-write counter per namespace; no content",
    "loom.suite_sends": "written by no build; tokens and deadlines, no content",
    "loom.summary_deliveries": (
        "a digest's send in flight; a user id, a random token and a lease end, no content"
    ),
    "loom.content_deliveries": "a content send in flight; a random token and a lease end",
    "loom.content_namespaces": (
        "the content directory's row of a name: its numeric id and shards, no content; the "
        "namespace erasure gives the name a fresh id (`content_directory.renumber`), so a "
        "later owner reads none of the earlier id's documents, and the row outlives the "
        "name's content, so reading it would keep every placed name in use"
    ),
    "loom.suites_backfill": "the boot copy's one row: the last namespace its walk copied",
    "loom.chunk_vector_state": (
        "the method, reset requests and build state of the name's document vector index, "
        "and the state of its postings; no content, and both are built only from the "
        "name's own chunks"
    ),
    "loom.threads_backfill": "the thread copy's one row: the last thread its walk copied",
    "loom.saved_states_backfill": "the saved-state copy's one row: the last thread it copied",
    "loom.offloads_backfill": "the offload copy's one row: the last key it copied",
    # A namespace whose messages are gone has nothing left these rows describe.
    "loom.conversation_states": "a message's saved state and saver; holds no content",
    "loom.erased_messages": "the message keys an erasure took; holds no content",
    "loom.conversation_marks": "a namespace's last state publication; no content",
    "loom.erasure_ledger": "the erasures requested of an org; holds no content",
    "loom.speaker_erasure_items": (
        "a speaker erasure's write-ahead lists: addresses, revisions and decision keys, no "
        "content; read only by the saga of the erasure id they were written for, and "
        "deleted with its loom.erasure_ledger row"
    ),
    "loom.authority_mover_scopes": "a pre-copy's progress per scope; holds no content",
    "loom.job_memories": "which memories a job names; its job's own namespace is read",
    "loom.record_fields": "a record head's field rows; held through their head, which is read",
    "loom.run_claims": "a run id claimed until its run row is written; ids, no content",
    "loom.run_reads": _RUN_READS,
    "loom.task_counts": "counts of loom.tasks rows, which the in-use check reads; no content",
    "loom.task_outbox": "task events not yet sent, each beside its task in loom.tasks",
    "loom.idempotency": _STORED_ANSWER,
    "loom.machine_identities": "a bot's roles, written only for a registered name, whose row stays",
    "loom.service_accounts": "its authority on a name is its creator's or its own live grant",
    "loom.code_coverage_watches": (
        "an inbox's wait for a commit of the name's code index; no content, and the "
        "namespace's erasure deletes it (`pg_cell_jobs.delete`)"
    ),
    "loom.namespace_invites": "made only on an active name, whose registry row keeps it",
    "loom.namespace_calibration": _DERIVED,
    "loom.oauth_state": "clients and refresh grants for names a registered row holds",
    # Read through the rows that carry them, which the check reads; the namespace erasure
    # deletes them with those rows.
    "loom.label_sets": "label state: set ids and label entries, no content",
    "loom.label_removals": "label state: removal entries, no content",
    "loom.run_read_items": (
        "read back only by run key (`reads_of`), so no read serves them to an owner of the "
        "name; item addresses, no content, kept `run_reads_retention_days`"
    ),
}


def _names_a_namespace(column: str) -> bool:
    return "namespace" in column or column.startswith("ns_") or column in ("scope", "scope_value")


def _keyed_by_name(sql: str) -> set[str]:
    out: set[str] = set()
    for m in _CREATE.finditer(sql):
        # The column list ends at the first line that starts with `)`.
        body = sql[m.end() :].split("\n)", 1)[0]
        if any(_names_a_namespace(c) for c in re.findall(r"^\s*`?(\w+)`?\s", body, re.M)):
            out.add(m.group(1))
    # A column a later migration adds keys its table as one of its CREATE does.
    bare = _without_comments(sql)
    parsed = 0
    for m in _ALTER.finditer(bare):
        added = [c for c in _ADD_COLUMN.findall(m.group(2)) if _names_a_namespace(c)]
        if added:
            out.add(m.group(1).replace('"', ""))
            parsed += len(added)
    every = [c for c in _ADD_COLUMN.findall(bare) if _names_a_namespace(c)]
    assert parsed == len(every), (
        f"a namespace column added outside a statement read here: {parsed} of {every} placed"
    )
    return out


def test_a_namespace_column_an_alter_table_adds_keys_its_table() -> None:
    sql = (
        "CREATE TABLE IF NOT EXISTS loom.a (\n    id text\n);\n"
        "-- ALTER TABLE loom.other ADD COLUMN ns_owner text;\n"
        "ALTER TABLE loom.a ADD COLUMN IF NOT EXISTS row_namespace text, ADD COLUMN note text;\n"
        'ALTER TABLE IF EXISTS ONLY "loom"."b" ADD COLUMN note text, ADD COLUMN "ns_owner" text;\n'
        "ALTER TABLE loom.c ADD COLUMN note text;\n"
        "ALTER TABLE loom.d ADD scope text;\n"
        "ALTER TABLE loom.e ADD COLUMN note text\n"
        "ALTER TABLE loom.f ADD COLUMN row_namespace text;\n"
    )
    assert _keyed_by_name(sql) == {"loom.a", "loom.b", "loom.d", "loom.f"}


def test_a_namespace_column_added_outside_a_statement_read_here_fails() -> None:
    with pytest.raises(AssertionError, match="outside a statement read here"):
        _keyed_by_name("EXECUTE 'ALTER TABLE ' || t || ' ADD COLUMN row_namespace text';")
    with pytest.raises(AssertionError, match=r"0 of \['row_namespace'\] placed"):
        _keyed_by_name(
            "ALTER TABLE loom.a ADD COLUMN row_namespace text\n"
            "ALTER TABLE loom.b ADD COLUMN note text;\n"
        )


def test_every_clickhouse_table_keyed_by_namespace_is_read_or_exempt() -> None:
    keyed = _keyed_by_name((ROOT / "schemas" / "schema.sql").read_text())
    read = set(namespace_tables()) | set(STATE_TABLES)
    missing = keyed - read - set(EXEMPT)
    assert not missing, f"read by the in-use check, or exempt with a reason: {sorted(missing)}"
    assert not (read & set(EXEMPT)), "a table is both read and exempt"
    assert set(EXEMPT) <= keyed, f"exempt but gone: {sorted(set(EXEMPT) - keyed)}"


def test_the_in_use_check_reads_no_org_admin_row() -> None:
    """A personal org's owner whose account write failed retakes the name its admin row
    names (`jit.free_name`). If the check counted that row, the retry would take another."""
    read = set(namespace_tables()) | set(STATE_TABLES) | set(PG_IN_USE_TABLES)
    assert "loom.org_admins" not in read


def test_every_postgres_table_keyed_by_namespace_is_read_or_exempt() -> None:
    keyed = _keyed_by_name(migrated_sql())
    read = set(PG_IN_USE_TABLES) | set(PG_IN_USE_LIVE)
    missing = keyed - read - set(PG_EXEMPT)
    assert not (read & set(PG_EXEMPT)), "a table is both read and exempt"
    assert not missing, f"read by the in-use check, or exempt with a reason: {sorted(missing)}"
    assert set(PG_EXEMPT) <= keyed, f"exempt but gone: {sorted(set(PG_EXEMPT) - keyed)}"


def test_each_postgres_head_the_check_reads_stands_in_for_a_state_table() -> None:
    """Under Postgres the ClickHouse statement leaves out the mirror of each head
    `pg_holds_namespace` reads its live rows from (`ledger_reads.pg_answered_tables`)."""
    assert set(PG_IN_USE_LIVE) <= set(STATE_TABLES)
    assert not set(PG_IN_USE_LIVE) & set(PG_IN_USE_TABLES)


def test_each_frozen_table_the_check_leaves_out_is_read_in_postgres() -> None:
    """Under Postgres the ClickHouse statement leaves out each table whose ClickHouse rows
    go stale, and `pg_holds_namespace` reads its Postgres rows."""
    assert PG_IN_USE_FROZEN <= set(PG_IN_USE_TABLES)
    assert PG_IN_USE_FROZEN <= set(STATE_TABLES) | set(namespace_tables())
