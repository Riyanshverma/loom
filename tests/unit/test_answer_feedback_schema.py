"""loom.answer_feedback as the store writes it: every column a row builder sets is in the
table, each builder sets every column its kind holds, the answer and label rows leave the
stamps to the column defaults, each required column is set, the sort key replaces one
labeler's label per run, and the run's answer row is read as a sequential decision read."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.assistant.app import answer_judge
from server.assistant.domain.feedback import AnswerRecord, CitedItem, FinishedAnswer
from server.assistant.store import feedback as feedback_store
from server.core import ch
from server.core.naming import RESERVED_NAME_PATTERN
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]
[MIGRATION] = (ROOT / "schemas/migrations").glob("*_answer_feedback.sql")
DDL = MIGRATION.read_text()
COLUMNS = set(re.findall(r"^    `(\w+)` ", DDL, re.M))
ANSWER = FinishedAnswer(
    org="acme",
    home="support",
    run_id="assistant-" + "0" * 32,
    answer_sha256="a" * 64,
    namespaces_read=("support", "policies"),
    citations=(CitedItem("memory", "policies", "refunds/window", 3, -1, True),),
    audience="",
)
RECORD = AnswerRecord(
    org="acme",
    home="support",
    run_id=ANSWER.run_id,
    answered_at=datetime(2026, 3, 1),
    answer_sha256="a" * 64,
    namespaces_read=("support", "policies"),
    citations=ANSWER.citations,
    audience="group:support-leads",
    user_id="ada@example.com",
    actor="human:ada@example.com",
    retention_days=90,
)


def _rows() -> list[dict[str, object]]:
    answer = feedback_store.answer_row(
        ANSWER,
        user_id="ada@example.com",
        actor="human:ada@example.com",
        answered_at=datetime(2026, 3, 1),
        retention_days=90,
    )
    label = feedback_store.label_row(
        RECORD,
        labeler="bo@example.com",
        labeler_kind="person",
        label="wrong",
        note="",
        fingerprint="",
        user_id="bo@example.com",
        actor="human:bo@example.com",
        source_class="asserted",
    )
    return [answer, label]


def test_the_write_gate_names_the_tables_migration() -> None:
    """A renumbered migration must move the gate with it: a gate below the file would let
    a replica whose erasure has no step for the table serve beside rows of it."""
    assert int(MIGRATION.name.split("_", 1)[0]) == feedback_store.ANSWER_FEEDBACK_MIGRATION


def test_each_row_sets_only_columns_of_the_table_and_never_the_stamps() -> None:
    for row in _rows():
        assert set(row) <= COLUMNS, set(row) - COLUMNS
        assert feedback_store.REQUIRED <= set(row)
        assert not {"ts", "version"} & set(row)
    assert {"ts", "version"} <= COLUMNS


# The columns a kind never holds: every version of its row keeps their default.
_NOT_HELD = {
    "answer": {"criteria"},
    "label": {"criteria"},
    "judge": {"note", "citations", "audience", "closed_at"},
}


def _judge_row() -> dict[str, object]:
    item = answer_judge.QueuedAnswer(
        org="acme",
        namespace="support",
        namespaces_read=("support", "policies"),
        carried=frozenset(),
        run_id=ANSWER.run_id,
        answered_at=datetime(2026, 3, 1),
        answer_sha256="a" * 64,
        user_id="ada@example.com",
        question="",
        answer="",
        evidence=(),
    )
    return answer_judge._judge_row(
        item,
        "correct",
        {"grounded": "pass"},
        stored={"ts": datetime(2026, 3, 1), "retention_days": 90},
        judge="f" * 16,
    )


def test_each_row_sets_every_column_its_kind_holds() -> None:
    """Fails when a builder leaves out a column its kind holds: the table keeps the newest
    version of a row whole, so a column left out would take its default over the value an
    earlier version stored. A judge row sets `ts`, the answer row's, so it is erased with
    the answer."""
    answer, label = _rows()
    assert set(answer) == COLUMNS - {"ts", "version"} - _NOT_HELD["answer"]
    assert set(label) == COLUMNS - {"ts", "version"} - _NOT_HELD["label"]
    assert set(_judge_row()) == COLUMNS - {"version"} - _NOT_HELD["judge"]


async def test_a_close_copies_every_column_of_the_label_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close writes `closed_row` of the row `label_of` returned: the label read selects
    every column and hands the row on whole, so the copy keeps the label's `ts` and
    replaces it at the next version."""
    stored = {**dict.fromkeys(COLUMNS, ""), "kind": "label", "version": 7}
    RecordingCH().on("FROM loom.answer_feedback", [stored]).install(monkeypatch)
    assert feedback_store._LABEL_OF_SQL.lstrip().startswith("SELECT *\n")
    row = await feedback_store.label_of("acme", ANSWER.run_id, "bo@example.com", retention=90)
    assert row == stored
    closed = feedback_store.closed_row(row)
    assert set(closed) == COLUMNS and closed["version"] == 8


def test_the_table_replaces_one_label_per_labeler_and_run_and_expires_by_the_row() -> None:
    assert "ENGINE = ReplacingMergeTree(version)" in DDL
    assert "ORDER BY (org, namespace, run_id, kind, labeler)" in DDL
    assert "PARTITION BY toYYYYMM(answered_at)" in DDL
    assert "TTL toDateTime(answered_at) + toIntervalDay(retention_days)" in DDL


def test_the_table_indexes_the_run_lookup_and_refuses_every_reserved_namespace() -> None:
    # An erasure's predicates compare derived values, which no skip index serves, so an
    # index on another column would cost every insert and serve no statement.
    assert re.findall(r"^    INDEX .*$", DDL, re.M) == [
        "    INDEX run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1,"
    ]
    assert re.search(
        r"CONSTRAINT ordinary_namespaces_only\s+CHECK NOT match\(namespace, '"
        + re.escape(RESERVED_NAME_PATTERN)
        + r"'\)",
        DDL,
    )
    assert "non_replicated_deduplication_window = 1000" in DDL
    assert "closed_by" not in COLUMNS
    assert re.search(r"verified UInt8,\s+doc_id String\)\)", DDL)


def test_a_label_keeps_neither_the_citations_nor_the_audience_of_its_answer() -> None:
    _, label = _rows()
    assert (label["citations"], label["audience"]) == ([], "")
    assert (label["answered_at"], label["retention_days"]) == (RECORD.answered_at, 90)


def test_every_read_keeps_a_row_within_both_retention_bounds() -> None:
    for sql in (
        feedback_store._ANSWER_BY_RUN_SQL,
        feedback_store._LABEL_OF_SQL,
        feedback_store._OPEN_REPORTS_FROM,
        feedback_store._PAGE_SELECT,
        feedback_store._RUN_ROWS_FROM,
    ):
        assert feedback_store.LIVE_ROWS_SQL in sql and "FINAL" in sql
    assert "toIntervalDay({retention:UInt16})" in feedback_store.LIVE_ROWS_SQL
    assert "toIntervalDay(retention_days) > now()" in feedback_store.LIVE_ROWS_SQL


def test_a_prewhere_names_only_sort_key_columns() -> None:
    """Fails when a statement's PREWHERE holds a column outside the sort key. PREWHERE is
    read before FINAL merges, so a condition on a column the versions of a row differ in,
    such as a close's `closed_at`, would let through the version a newer one replaces."""
    [key] = re.findall(r"^ORDER BY \(([^)]*)\)", DDL, re.M)
    sort_key = {c.strip() for c in key.split(",")}
    for sql in (feedback_store._OPEN_REPORTS_FROM, feedback_store._PAGE_SELECT):
        [prewhere] = re.findall(r"^PREWHERE (.*)$", sql, re.M)
        columns = set(re.findall(r"\b(\w+) (?:=|IN) ", prewhere))
        assert columns and columns <= sort_key, prewhere


async def test_the_answer_lookup_is_a_sequential_decision_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label sent right after the answer finished finds its row on any replica, and the
    lookup decides who may act on the run, whoever calls it."""
    scopes: list[tuple[bool, bool]] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        scopes.append((ch.sequential_reads_active(), ch.decision_reads_var.get()))
        return []

    RecordingCH().on("FROM loom.answer_feedback", answer).install(monkeypatch)
    assert await feedback_store.answer_by_run("acme", ANSWER.run_id, retention=365) is None
    assert scopes == [(True, True)]
