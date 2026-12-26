"""Every vector column of the schema belongs to one vector class, or is excluded with a
reason (server/core/vectors/index/classes.py).

A defect these fail on: a new table whose vector column no class names, so no search
method ever applies to it; a mapped column the schema no longer holds; a coded column
excluded from every class; a code label's own table read as having no class; an unmapped
or excluded column given a class instead of refused; a class that leaves out a table of
its columns, or lists another class's; a class whose state table differs from the
spec its plane reads the class's slots through, or whose graph is another index's table
or is read as another class's; and a class holding a request trace, whose rows record
only that a call ran.
"""

from __future__ import annotations

import json
import re

import pytest

from server.core.schema.vector_codec_ddl import CODED_TABLES
from server.core.vectors import code_tables
from server.core.vectors.index import classes
from server.identity.store import namespace_census
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX, state_spec
from server.settings import settings
from tests.unit import schema_ddl

# A float-array column, inside an aggregate function's state or not, or a QBit column.
_VECTOR_TYPE = re.compile(r"Array\((?:Float32|Float64|BFloat16)\)|\bQBit\(")


def _schema_vector_columns() -> set[tuple[str, str]]:
    return {
        (table, column)
        for table in schema_ddl.tables()
        for column, declared in schema_ddl.columns(table).items()
        if _VECTOR_TYPE.search(declared)
    }


def test_every_vector_column_has_a_class_or_a_reason() -> None:
    """The map names every vector column of schemas/schema.sql, an aggregate state's
    vector included, and every score list among them is excluded."""
    found = _schema_vector_columns()
    assert ("query_nodes", "embedding") in found, "the aggregate state's vector is read"
    unmapped = sorted(found - classes.VECTOR_COLUMNS.keys())
    assert not unmapped, (
        f"vector columns with no class: {unmapped}; map each to a class, or to "
        "Excluded(reason), in server/core/vectors/index/classes.py"
    )


def test_every_mapped_column_exists() -> None:
    gone = sorted(classes.VECTOR_COLUMNS.keys() - _schema_vector_columns())
    assert not gone, f"mapped columns the schema does not hold as vectors: {gone}"


def test_every_class_has_a_column_and_every_excluded_column_a_reason() -> None:
    for cls in classes.VECTOR_CLASSES:
        assert classes.columns_of(cls), cls
    for key, found in classes.VECTOR_COLUMNS.items():
        assert isinstance(found, str) or found.reason.strip(), key


def test_every_coded_column_has_a_class() -> None:
    for table, (columns, _chain) in CODED_TABLES.items():
        for column in columns:
            assert classes.class_of(table, column) in classes.VECTOR_CLASSES, (table, column)


def test_a_class_is_found_with_or_without_the_database() -> None:
    assert classes.class_of("chunks") == "documents"
    assert classes.class_of("loom.memory_embeddings", "memory_key_embedding") == "memory"
    assert classes.class_of("loom.qa_item_embeddings") == "tracker"
    assert classes.columns_of("code")[0] == ("code_chunks", "embedding")


def test_a_code_label_table_is_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "code_vector_tables", '{"small": {"table": "loom.code_chunks_256", "dim": 256}}'
    )
    code_tables.reset()
    try:
        assert classes.class_of("loom.code_chunks_256") == "code"
        assert classes.class_of("code_chunks_256") == "code"
    finally:
        code_tables.reset()


@pytest.mark.parametrize("table", ["code_chunks_256\n", "loom.code_chunks_256\n"])
def test_a_code_label_table_with_a_final_newline_is_refused(table: str) -> None:
    # `$` alone matches before a final newline; the name lands in SQL unquoted.
    raw = json.dumps({"small": {"table": table, "dim": 256}})
    with pytest.raises(ValueError, match="bad table name"):
        code_tables._parse(raw)


def test_an_unmapped_column_raises() -> None:
    with pytest.raises(ValueError, match=r"unknown_table\.embedding has no vector class: map it"):
        classes.class_of("loom.unknown_table")
    with pytest.raises(ValueError, match="chunks.text has no vector class"):
        classes.class_of("chunks", "text")


def test_an_excluded_column_raises_with_its_reason() -> None:
    with pytest.raises(ValueError, match="a copy of chunks.embedding"):
        classes.class_of("chunk_vectors")
    with pytest.raises(ValueError, match="not a vector"):
        classes.class_of("events", "scores")


def test_each_class_lists_the_table_of_every_column_it_maps_as_a_base_or_a_copy() -> None:
    """In the order of the map, so a class's first base table holds its base column; a
    coded copy of a base table's vectors is that table's `copy`."""
    copies = {t.copy for ts in classes.CLASS_TABLES.values() for t in ts if t.copy}
    for cls in classes.VECTOR_CLASSES:
        bases = [t.base.removeprefix("loom.") for t in classes.CLASS_TABLES[cls]]
        mapped = [t for t, _ in classes.columns_of(cls) if f"loom.{t}" not in copies]
        assert bases == list(dict.fromkeys(mapped)), cls
    assert {t.base: t.copy for ts in classes.CLASS_TABLES.values() for t in ts if t.copy} == {
        "loom.chunks": "loom.chunk_ivf"
    }
    assert classes.class_of("loom.chunk_ivf") == "documents"


def test_each_class_reads_its_slots_through_the_spec_of_its_state_table() -> None:
    for cls in classes.VECTOR_CLASSES:
        assert {t.state for t in classes.CLASS_TABLES[cls]} == {state_spec(cls).state_table}, cls
    graphs = {t.base: t.graph for ts in classes.CLASS_TABLES.values() for t in ts if t.graph}
    assert graphs == {
        "loom.chunks": (DOCUMENT_INDEX.index_table,),
        "loom.memory_embeddings": (MEMORY_INDEX.index_table,),
        **{
            f"loom.{spec.table}": (classes.CLASS_INDEXES[spec.cls].index_table,)
            for spec in classes.BASES.values()
        },
        "loom.memory_chunks": (MEMORY_CHUNK_INDEX.index_table,),
    }
    # A build names the class of its graph table, whose scan serves while it fails.
    assert classes.graph_class(DOCUMENT_INDEX.index_table) == "documents"
    assert classes.graph_class(MEMORY_INDEX.index_table) == "memory"
    assert classes.graph_class(MEMORY_CHUNK_INDEX.index_table) == "memory"
    with pytest.raises(ValueError, match="no graph index table"):
        classes.graph_class(DOCUMENT_INDEX.staging_table)


def test_no_class_holds_a_table_whose_rows_record_only_that_a_call_ran() -> None:
    """A request trace (`namespace_census.REQUEST_TRACES`), such as a latency reading on
    `loom.events`, records that a call ran and holds no vector. The status lists a class's
    scopes where the namespace holds a row of one of its tables (`methods.PRESENT`), so
    such a table in a class would list a scope after any slow call of the namespace."""
    bases = {t.base for ts in classes.CLASS_TABLES.values() for t in ts}
    assert not bases & namespace_census.REQUEST_TRACES
    with pytest.raises(ValueError, match="no search ranks it"):
        classes.class_of("events")
