"""Every repository's full-row column set is the table's column set in schema.sql.

The builders and inserts of these repositories refuse a row that misses one of
their columns, and a version row that omits a persisted column lands its
DEFAULT under FINAL. That check only compares a row with the repository's own
list; this one keeps the list equal to the table, so a migration that adds a
column fails here until the repository carries it.
"""

from __future__ import annotations

import importlib
from dataclasses import asdict
from typing import Any, get_type_hints

import pytest

from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names, columns

# (repository module, constant, table, columns the DDL fills and no writer sends)
CASES: list[tuple[str, str, str, frozenset[str]]] = [
    (
        "server.knowledge.store.document_rules",
        "DOCUMENT_RULES_COLUMNS",
        "loom.document_rules",
        frozenset(),
    ),
    ("server.knowledge.store.composites", "COLUMNS", "loom.knowledge_composites", frozenset()),
    ("server.knowledge.store.document_links", "COLUMNS", "loom.document_links", frozenset()),
    ("server.knowledge.store.item_links", "LINK_COLUMNS", "loom.item_links", frozenset()),
    ("server.knowledge.store.item_links", "ALIAS_COLUMNS", "loom.address_aliases", frozenset()),
    (
        "server.knowledge.store.item_links",
        "DERIVATION_COLUMNS",
        "loom.item_derivations",
        frozenset(),
    ),
    ("server.knowledge.store.document_facets", "COLUMNS", "loom.document_facets", frozenset()),
    ("server.insights.store.compliance", "_COLUMNS", "loom.compliance_exports", frozenset()),
    ("server.knowledge.store.link_audits", "COLUMNS", "loom.link_audit_labels", frozenset()),
    ("server.knowledge.store.link_checks", "COLUMNS", "loom.link_target_checks", frozenset()),
    ("server.identity.store.ontology", "ROW_COLUMNS", "loom.namespace_ontology", frozenset()),
    ("server.identity.store.ontology_files", "ROW_COLUMNS", "loom.ontology_files", frozenset()),
    ("server.memory.store.entity_records", "COLUMNS", "loom.entity_records", frozenset()),
    ("server.memory.store.entity_pairs", "COLUMNS", "loom.entity_pairs", frozenset()),
    ("server.knowledge.store.document_drafts", "COLUMNS", "loom.document_drafts", frozenset()),
    ("server.auth.local_orgs", "COLUMNS", "loom.org_directory", frozenset()),
    ("server.core.org_admins", "CH_COLUMNS", "loom.org_admins", frozenset()),
    ("server.erasure.store.org_deletions", "_CH_COLUMNS", "loom.org_deletions", frozenset()),
    ("server.knowledge.store.query_history", "_COLUMNS", "loom.query_history_sources", frozenset()),
    ("server.live.store.sources", "COLUMNS", "loom.live_sources", frozenset()),
    ("server.live.store.sources", "SPEC_COLUMNS", "loom.live_specs", frozenset()),
    ("server.knowledge.domain.reports", "COLUMNS", "loom.knowledge_reports", frozenset()),
    (
        "server.identity.store.instance_transfers",
        "COLUMNS",
        "loom.instance_transfers",
        frozenset(),
    ),
    ("server.knowledge.store.corrections", "COLUMNS", "loom.corrections", frozenset()),
    ("server.memory.store.copy_rules", "_COLUMNS", "loom.memory_copy_rules", frozenset()),
    (
        "server.memory.store.decision_proposals",
        "COLUMNS",
        "loom.decision_proposals",
        frozenset(),
    ),
    (
        "server.memory.store.session_briefs",
        "MARK_COLUMNS",
        "loom.session_brief_marks",
        frozenset(),
    ),
    (
        "server.memory.store.copy_rule_runs",
        "_COLUMNS",
        "loom.memory_copy_rule_runs",
        frozenset(),
    ),
    (
        "server.memory.store.finding_counts",
        "COLUMNS",
        "loom.namespace_finding_counts",
        frozenset(),
    ),
    (
        "server.memory.store.stored_advice",
        "COLUMNS",
        "loom.stored_advice",
        frozenset(),
    ),
    (
        "server.tracker.store.daily",
        "TRACKER_TEST_DAILY_COLS",
        "loom.qa_test_daily",
        frozenset(),
    ),
    (
        "server.tracker.store.daily",
        "TRACKER_FAIL_HOURS_COLS",
        "loom.qa_fail_hours",
        frozenset(),
    ),
    (
        "server.tracker.store.daily",
        "TRACKER_ROLLUP_DAYS_COLS",
        "loom.qa_rollup_days",
        frozenset(),
    ),
    ("server.memory.store.code_links", "LINK_COLS", "loom.memory_code_links", frozenset()),
    ("server.memory.store.event_refs", "COLS", "loom.memory_event_refs", frozenset()),
    (
        "server.memory.store.user_corrections",
        "COLS",
        "loom.memory_user_corrections",
        frozenset(),
    ),
    ("server.memory.store.link_suggestions", "COLS", "loom.memory_suggestions", frozenset()),
    (
        "server.memory.store.link_suggestions",
        "JOB_COLS",
        "loom.memory_suggestion_jobs",
        frozenset(),
    ),
    (
        "server.memory.store.link_suggestions",
        "REJECTION_COLS",
        "loom.memory_suggestion_rejections",
        frozenset(),
    ),
    (
        "server.memory.app.extraction_queue",
        "COLUMNS",
        "loom.memory_extraction_queue",
        frozenset(),
    ),
    ("server.tasks.store.repo", "INBOX_COLS", "loom.task_inboxes", frozenset()),
    ("server.tasks.store.repo", "POLICY_COLS", "loom.task_poster_policies", frozenset()),
    ("server.tasks.store.rows", "TASK_COLS", "loom.tasks", frozenset()),
    # Every task version insert writes TASK_FIELDS: a computed column there fails it.
    ("server.tasks.store.rows", "TASK_FIELDS", "loom.tasks", frozenset()),
    ("server.tasks.store.repo", "EVENT_COLS", "loom.task_events", frozenset()),
    ("server.tasks.store.repo", "WEBHOOK_CURSOR_COLS", "loom.task_webhook_cursor", frozenset()),
    (
        "server.tracker.store.embed",
        "TRACKER_EMBED_COLS",
        "loom.qa_item_embeddings",
        frozenset(),
    ),
    (
        "server.tracker.store.links",
        "TRACKER_LINK_COLS",
        "loom.qa_link_candidates",
        frozenset(),
    ),
    (
        "server.code.store.backport_gaps",
        "GAP_COLS",
        "loom.code_backport_gaps",
        frozenset(),
    ),
    (
        "server.code.store.index.paths_staging",
        "BATCH_COLS",
        "loom.code_paths_batches",
        frozenset(),
    ),
    (
        "server.code.store.index.rows",
        "CODE_COVERAGE_FILE_COLS",
        "loom.code_coverage_files",
        frozenset(),
    ),
    (
        "server.code.store.index.rows",
        "CODE_CONTRACT_FACETS_COLS",
        "loom.code_contract_facets",
        frozenset(),
    ),
    (
        "server.code.store.index.rows",
        "CODE_REGISTRATIONS_COLS",
        "loom.code_registrations",
        frozenset(),
    ),
    (
        "server.code.store.coverage_watches",
        "WATCH_COLS",
        "loom.code_coverage_watches",
        frozenset(),
    ),
    # `created_at` is the DDL's `now()`, the ReplacingMergeTree version.
    (
        "server.code.store.index.commit_cache",
        "COMMIT_CACHE_COLUMNS",
        "loom.code_commit_cache",
        frozenset({"created_at"}),
    ),
    (
        "server.code.store.index.files",
        "REPAIR_DONE_COLUMNS",
        "loom.code_repair_done",
        frozenset(),
    ),
    # `version` is stamped by the DDL (now64 nanoseconds), never by a writer.
    (
        "server.identity.store.policy",
        "_RULE_COLUMNS",
        "loom.namespace_policies",
        frozenset({"version"}),
    ),
]


def _names(value: Any) -> list[str]:
    if isinstance(value, str):
        return [c.strip() for c in value.split(",")]
    return list(value)


@pytest.mark.parametrize(("module", "const", "table", "ddl_only"), CASES)
def test_the_column_set_is_the_tables(
    module: str, const: str, table: str, ddl_only: frozenset[str]
) -> None:
    cols = _names(getattr(importlib.import_module(module), const))
    assert len(cols) == len(set(cols)), f"{const} repeats a column"
    schema = set(column_names(table.removeprefix("loom."), materialized=False))
    assert set(cols) == schema - ddl_only, set(cols) ^ (schema - ddl_only)


# (module, row type, table): the living-document stores and the read-back queue insert
# these rows whole.
ROW_TYPES: list[tuple[str, str, str]] = [
    ("server.knowledge.store.document_parses", "ParseRow", "loom.document_parses"),
    ("server.knowledge.domain.anchor_rows", "AnchorRow", "loom.document_anchors"),
    ("server.knowledge.store.document_marks", "MarkRow", "loom.document_marks"),
    ("server.knowledge.store.document_marks", "OpenMarkRow", "loom.document_open_marks"),
    ("server.knowledge.store.document_rules", "RulesRow", "loom.document_rules"),
    ("server.knowledge.store.document_links", "LinkRow", "loom.document_links"),
    ("server.knowledge.store.discussion_turns", "TurnRow", "loom.discussion_turns"),
    ("server.code.store.index.pr_decision_reads", "ReadRow", "loom.code_pr_decision_reads"),
    ("server.identity.store.ontology_refs", "RefRow", "loom.ontology_code_refs"),
]


@pytest.mark.parametrize(("module", "row", "table"), ROW_TYPES)
def test_the_row_type_is_the_tables(module: str, row: str, table: str) -> None:
    keys = set(get_type_hints(getattr(importlib.import_module(module), row)))
    schema = set(column_names(table.removeprefix("loom."), materialized=False))
    assert keys == schema, keys ^ schema


# (row type, its keyed read, table): the newest version of an owned link or alias as the
# write path reads it. With the owner's (org, namespace, owner_uri) it is every column of
# the tombstone, the re-sent tombstone or the moved row `item_links.owned_row` builds.
OWNED_ROWS: list[tuple[str, str, str]] = [
    ("LiveRow", "_LIVE_OWNED", "loom.item_links"),
    ("LiveAlias", "_LIVE_ALIASES", "loom.address_aliases"),
]


@pytest.mark.parametrize(("row", "read", "table"), OWNED_ROWS)
def test_an_owned_row_with_its_owner_is_the_tables(row: str, read: str, table: str) -> None:
    from server.knowledge.domain import item_links
    from server.knowledge.store import item_links as store

    fields = get_type_hints(getattr(item_links, row))
    keys = {"org", "namespace", "owner_uri", *fields}
    schema = set(column_names(table.removeprefix("loom."), materialized=False))
    assert keys == schema, keys ^ schema
    listed = getattr(store, read).split("SELECT ", 1)[1].split(" FROM ", 1)[0]
    selected = {c.rsplit(" AS ", 1)[-1].strip() for c in listed.split(",")}
    assert selected == {"owner_uri", *fields}, selected ^ {"owner_uri", *fields}


def test_a_decision_stratum_row_is_read_and_written_over_every_column() -> None:
    """A close writes the task row again as `COLUMNS` read it, with its org and namespace:
    a column of loom.decision_strata left out would read its DEFAULT after every close.
    The DDL stamps `ts` and `version`."""
    from server.knowledge.store import decision_strata

    cols = ["org", "namespace", *decision_strata.COLUMNS]
    assert len(cols) == len(set(cols)), "COLUMNS repeats a column"
    schema = set(column_names("decision_strata", materialized=False)) - {"ts", "version"}
    assert set(cols) == schema, set(cols) ^ schema
    assert set(decision_strata.BLANK) | decision_strata.REQUIRED <= schema


async def test_source_push_put_carries_every_persisted_registration_column() -> None:
    from server.knowledge.domain.source_push import PushRegistration
    from server.knowledge.store import source_push

    registration = PushRegistration(
        org="o",
        namespace="n",
        name="notes",
        source_id="source-id",
        provider="notion",
        generation="generation",
        fingerprint="fingerprint",
        provider_id="workspace",
        status="active",
        secret_enc="sealed",
        agent="agent",
        user_id="user",
        session_id="session",
        actor="process:writer",
    )
    ch = RecordingCH()
    await source_push.put(registration, ch=ch)  # type: ignore[arg-type]
    [row] = ch.inserted("knowledge_source_push")
    assert row == {**asdict(registration), "source_class": "derived"}
    schema = columns("knowledge_source_push", materialized=False)
    assert set(row) == set(schema) - {"updated_at", "version"}
    assert schema["updated_at"] == "DateTime64(3) DEFAULT now64(3)"
    assert schema["version"] == "UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))"


def test_an_export_row_carries_every_column_of_loom_compliance_exports() -> None:
    """`fail_running` re-inserts the rows it read through `_COLUMNS`: the builder and that
    list both hold the table's every column, so none lands as its DEFAULT under FINAL."""
    from datetime import UTC, datetime

    from server.insights.domain.compliance import Window
    from server.insights.store import compliance

    at = datetime(2026, 1, 1, tzinfo=UTC)
    row = compliance.row(
        "acme",
        "e-1",
        actor="human:ana@example.com",
        window=Window(at, at),
        sections=["audit"],
        state="running",
        created_at=at,
    )
    assert set(row) == set(column_names("compliance_exports"))
