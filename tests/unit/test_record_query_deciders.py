"""The world-time decider of memory.record.query (`record_query._build_record_query_at`):
a decision's versions tile by said time, so the record whose interval holds the time is
the one served; every other schema keeps the record first written last."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from server.core import label_scope
from server.memory.api.models_records import MemoryRecordQueryInput
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.store import record_query

_LABEL = label_scope.LabelScope(("n",))
_AT = datetime(2026, 2, 1, tzinfo=UTC)


def _sql(schema: str) -> tuple[str, dict]:
    inp = MemoryRecordQueryInput(org="o", namespace="n", schema_name=schema)
    return record_query._build_record_query_at(inp, 5, _AT, _LABEL)


def test_the_decision_schema_takes_the_interval_decider() -> None:
    sql, params = _sql(SCHEMA_NAME)
    assert "a.valid_to IS NULL OR a.valid_to > {as_of:DateTime}" in sql
    assert "ORDER BY coalesce(a.valid_at, a.created_at) DESC, a.first_version DESC" in sql
    assert "a.status IN ('active', 'superseded') AND a.tombstoned_at IS NULL" in sql
    assert params["as_of"] == _AT and params["schema"] == SCHEMA_NAME


def test_every_other_schema_keeps_the_record_first_written_last() -> None:
    sql, _params = _sql("invoice")
    assert "ORDER BY a.first_version DESC, a.record_id DESC" in sql
    assert "a.valid_to" not in sql
    assert "coalesce(a.valid_at, a.created_at) DESC" not in sql


def test_the_statement_binds_every_value() -> None:
    sql, params = _sql(SCHEMA_NAME)
    named = set(re.findall(r"\{(\w+):", sql))
    assert named <= set(params), named - set(params)
    assert "o" not in re.findall(r"'([^']*)'", sql)


def test_every_place_holds_the_request_label_condition() -> None:
    for schema in (SCHEMA_NAME, "invoice"):
        sql, _params = _sql(schema)
        assert "/*" not in sql, schema
        assert f"WHERE {label_scope.namespaces_sql(_LABEL, {})}) AS r" in sql, schema
