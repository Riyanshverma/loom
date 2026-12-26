"""Every ClickHouse table the erasure census knows as holding content is labelled, a
dependent of a labelled table, a labelled history, a derived table (`DERIVED_TABLES`,
held to its rule by `test_derived_tables.py`), or listed in
`label_scope.UNLABELLED_TABLES` with its reason, and every labelled table's columns are in
`schemas/schema.sql` (docs/architecture/labels.md). A table added to the census fails here
until it is classified, and a table that carries removals until the rollback note of
`docs/operations/upgrades.md` counts them in it."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from server.core import label_scope
from server.erasure.store import census
from tests.unit.schema_ddl import columns, tables

# Each column as `schemas/schema.sql` declares it.
_HEAD_TYPES = {
    "input_namespaces": "Array(String) DEFAULT []",
    "label_set_id": "UInt64 DEFAULT 0",
    "reach_removed": "Array(String) DEFAULT []",
    "derived_from_run": "String DEFAULT ''",
}
_DEPENDENT_TYPES = {c: _HEAD_TYPES[c] for c in label_scope.DEPENDENT_COLUMNS}
_LISTS = {
    "LABELLED_TABLES": frozenset(label_scope.LABELLED_TABLES),
    "DEPENDENT_TABLES": frozenset(label_scope.DEPENDENT_TABLES),
    "LABELLED_HISTORY": frozenset(label_scope.LABELLED_HISTORY),
    "DERIVED_TABLES": frozenset(label_scope.DERIVED_TABLES),
    "UNLABELLED_TABLES": frozenset(label_scope.UNLABELLED_TABLES),
}


def _content_tables() -> set[str]:
    """The ClickHouse tables that can hold memory content."""
    return {t for t in census.content_tables() if not t.startswith("pg:")} - set(
        census.NO_MEMORY_CONTENT
    )


def _unclassified(content: Iterable[str]) -> list[str]:
    known = set().union(*_LISTS.values())
    return sorted(set(content) - known)


def _short(table: str) -> str:
    return table.removeprefix("loom.")


def test_every_content_table_is_classified() -> None:
    missing = _unclassified(_content_tables())
    assert not missing, (
        f"add to label_scope (labelled, dependent, derived or unlabelled): {missing}"
    )


def test_a_new_content_table_fails_until_classified() -> None:
    assert _unclassified([*_content_tables(), "loom.new_content"]) == ["loom.new_content"]


def test_no_entry_names_a_table_without_content() -> None:
    known = set().union(*_LISTS.values())
    assert not known - _content_tables(), sorted(known - _content_tables())


def test_a_table_is_in_one_list() -> None:
    names = list(_LISTS)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            assert not _LISTS[a] & _LISTS[b], f"{a} and {b} share {sorted(_LISTS[a] & _LISTS[b])}"


def test_every_unlabelled_table_gives_a_reason() -> None:
    assert all(reason.strip() for reason in label_scope.UNLABELLED_TABLES.values())


def test_the_head_and_history_tables_carry_the_head_columns() -> None:
    labelled = [*label_scope.LABELLED_TABLES, *label_scope.LABELLED_HISTORY]
    for table in labelled:
        stored = columns(_short(table))
        assert {c: stored.get(c) for c in _HEAD_TYPES} == _HEAD_TYPES, table
    assert set(label_scope.HEAD_COLUMNS) == set(_HEAD_TYPES)


def test_every_history_is_of_a_labelled_head() -> None:
    assert set(label_scope.LABELLED_HISTORY.values()) <= set(label_scope.LABELLED_TABLES)


def test_the_dependent_tables_carry_the_dependent_columns() -> None:
    for table in label_scope.DEPENDENT_TABLES:
        stored = columns(_short(table))
        assert {c: stored.get(c) for c in _DEPENDENT_TYPES} == _DEPENDENT_TYPES, table
    assert label_scope.DEPENDENT_COLUMNS_DDL == ", ".join(
        f"`{c}` {t}" for c, t in _DEPENDENT_TYPES.items()
    )


def test_the_graph_index_copies_carry_no_label_column() -> None:
    # A graph table and its staging table must keep the same columns in the same order.
    classes = ("code", "conversations", "entities", "tracker", "other")
    for table in ("chunk_vectors", "memory_vectors", *(f"{c}_hnsw" for c in classes)):
        assert table in tables()
        assert not set(_HEAD_TYPES) & set(columns(table)), table


def test_the_defaults_are_fresh_lists() -> None:
    first, second = label_scope.head_defaults(), label_scope.head_defaults()
    assert first == {
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        "derived_from_run": "",
    }
    assert first["input_namespaces"] is not second["input_namespaces"]


def test_the_rollback_note_counts_the_removals_of_every_table_that_carries_them() -> None:
    page = (Path(__file__).parents[2] / "docs/operations/upgrades.md").read_text()
    counted = re.findall(
        r"^SELECT count\(\) FROM (loom\.\w+) WHERE notEmpty\(reach_removed\);$", page, re.M
    )
    carriers = _LISTS["LABELLED_TABLES"] | _LISTS["DEPENDENT_TABLES"] | _LISTS["LABELLED_HISTORY"]
    assert sorted(counted) == sorted(carriers)
