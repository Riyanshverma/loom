"""The base tables a class graph indexes (`classes.BASES`), the keys their index rows
carry, and the migration that creates the class tables.

A defect these fail on: a key whose encoding sorts otherwise than the base table's rows,
so a walk's range of the base table and the same range of `item_key` hold different rows
and the build copies a row twice or never; a key that does not read back as the values
it was written from, so a graph's candidate names no base row; a key that is not the
base table's sort key, so a walk's range is not a primary-key range; a vector column of
the five classes that neither a graph nor `UNINDEXED` accounts for; a gate that names
another migration than the one that creates the tables; and a Python twin of a SQL term
(`item_key`, `version_of`, `servable`, `scope_of`) that computes otherwise than ClickHouse
does on the same row, so every index row a write sends reads as dead to the build and
every base row as missing; and a walk's batch whose rows span more agents' scopes than
one insert may span partitions, so its fill fails at that batch on every pass.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index.class_store import ClassIndexStore
from server.core.vectors.index.classes import (
    BASES,
    CLASS_INDEX_MIGRATION,
    CLASS_INDEXES,
    SHARED_GRAPH_CLASSES,
    UNINDEXED,
    VECTOR_COLUMNS,
    Excluded,
    item_key,
    key_of,
    key_text,
    key_values,
    scope_of,
    servable,
    version_of,
)
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = (ROOT / "schemas" / "schema.sql").read_text()


def _statement(table: str) -> str:
    start = SCHEMA.index(f"CREATE TABLE IF NOT EXISTS loom.{table}\n")
    return SCHEMA[start : SCHEMA.index(";", start)]


def _sort_key(table: str) -> list[str]:
    found = re.search(r"\nORDER BY \((.*)\)", _statement(table))
    assert found, table
    return [c.strip() for c in found.group(1).split(",")]


def _column_type(table: str, column: str) -> str:
    found = re.search(rf"\n    `{column}` ([^,\n]+)", _statement(table))
    assert found, (table, column)
    kind = found.group(1).split(" DEFAULT ")[0].split(" CODEC")[0].strip()
    return re.sub(r"^LowCardinality\((.*)\)$", r"\1", kind)


@pytest.mark.parametrize("base", sorted(BASES))
def test_a_key_is_the_base_tables_sort_key_after_the_tenant_and_the_model(base: str) -> None:
    spec = BASES[base]
    rest = [
        c
        for c in _sort_key(base)
        if c not in ("org", "namespace", "embedding_model") and c not in dict(spec.allowed)
    ]
    assert rest == [column for column, _ in spec.key]
    assert _sort_key(base)[:2] == ["org", "namespace"]
    for column, ch_type in spec.key:
        assert _column_type(base, column) == ch_type, (base, column)
    for column in (spec.column, spec.version, *spec.nonempty, *dict(spec.allowed)):
        assert f"`{column}`" in _statement(base), (base, column)


def test_every_vector_column_of_the_five_classes_is_indexed_or_says_why_not() -> None:
    columns = {
        key
        for key, cls in VECTOR_COLUMNS.items()
        if not isinstance(cls, Excluded) and cls in SHARED_GRAPH_CLASSES
    }
    indexed = {(spec.table, spec.column) for spec in BASES.values()}
    assert not indexed & set(UNINDEXED)
    assert columns == indexed | set(UNINDEXED)
    assert all(VECTOR_COLUMNS[(s.table, s.column)] == s.cls for s in BASES.values())


def test_the_class_tables_are_created_by_the_migration_the_gates_name() -> None:
    (path,) = (ROOT / "schemas" / "migrations").glob(f"{CLASS_INDEX_MIGRATION}_*.sql")
    created = set(re.findall(r"CREATE TABLE IF NOT EXISTS (loom\.\w+)", path.read_text()))
    expected = set()
    for cls in SHARED_GRAPH_CLASSES:
        spec = CLASS_INDEXES[cls]
        expected |= {spec.index_table, spec.staging_table, spec.state_table}
        assert spec.migration == spec.staging_migration == CLASS_INDEX_MIGRATION
        assert spec.worker == f"{cls}_vector_index"
    assert created == expected


# Each class's state rows are written by the statements every index's state takes
# (`server/core/vectors/index/state.py`), so each state table is the memory index's in
# all but its name.
_STATE_TABLES = (
    "loom.code_vector_state",
    "loom.conversations_vector_state",
    "loom.entities_vector_state",
    "loom.tracker_vector_state",
    "loom.other_vector_state",
)


def test_each_class_state_table_is_the_memory_index_state_table_under_its_name() -> None:
    assert _STATE_TABLES == tuple(CLASS_INDEXES[c].state_table for c in SHARED_GRAPH_CLASSES)
    memory = _statement("memory_vector_state").split("\n", 1)[1]
    for table in _STATE_TABLES:
        assert _statement(table.removeprefix("loom.")).split("\n", 1)[1] == memory, table


_STRINGS = ["", "-", "a", "a.b", "ab", "b", "é", "日本", "a\x00", "\x7f"]


def test_a_string_key_reads_back_and_sorts_as_its_bytes() -> None:
    keys = {s: key_text("categories", [s]) for s in _STRINGS}
    assert all(key_of("categories", k) == (s,) for s, k in keys.items())
    by_bytes = sorted(_STRINGS, key=lambda s: s.encode())
    assert sorted(_STRINGS, key=lambda s: keys[s]) == by_bytes


def test_a_tuple_key_sorts_as_the_tuple_does() -> None:
    rows = [(a, b) for a in ("", "a", "ab", "b") for b in ("", "x", "xy")]
    keys = {r: key_text("code_chunks", [r[0], uuid.UUID(int=len(r[1]))]) for r in rows}
    by_tuple = sorted(rows, key=lambda r: (r[0].encode(), len(r[1])))
    assert sorted(rows, key=lambda r: keys[r]) == by_tuple


def test_a_number_key_sorts_as_the_number_does() -> None:
    numbers = [0, 1, 9, 10, 255, 256, 2**40, 2**64 - 1]
    keys = [key_text("qa_item_embeddings", ["pr", n]) for n in numbers]
    assert keys == sorted(keys)
    assert [key_of("qa_item_embeddings", k) for k in keys] == [("pr", n) for n in numbers]


def test_a_uuid_key_sorts_as_clickhouse_sorts_uuids() -> None:
    """ClickHouse compares a UUID's second 64-bit half first, then its first."""
    ids = [uuid.UUID(int=(hi << 64) | lo) for hi in (0, 1, 2**63) for lo in (0, 7, 2**64 - 1)]
    keys = {u: key_text("code_chunks", ["a.py", u]) for u in ids}
    by_clickhouse = sorted(ids, key=lambda u: (u.int & (2**64 - 1), u.int >> 64))
    assert sorted(ids, key=lambda u: keys[u]) == by_clickhouse
    assert all(key_of("code_chunks", k) == ("a.py", str(u)) for u, k in keys.items())


def test_key_values_bind_one_column_as_scalars_and_more_as_tuples() -> None:
    one = key_text("categories", ["billing"])
    two = key_text("conversation_embeddings", ["t1", "m1"])
    assert key_values("categories", [one]) == ["billing"]
    assert key_values("conversation_embeddings", [two]) == [("t1", "m1")]


@pytest.mark.parametrize(
    ("base", "key"),
    [
        ("conversation_embeddings", ""),
        ("conversation_embeddings", "4142"),
        ("conversation_embeddings", "ZZ.41"),
        ("categories", "4142.43"),
        ("categories", "C3"),
        ("qa_item_embeddings", "7072.12"),
        ("code_chunks", "612E7079.00"),
    ],
)
def test_a_key_of_another_shape_is_refused(base: str, key: str) -> None:
    with pytest.raises(ValueError):
        key_of(base, key)


def test_a_rows_key_scope_version_and_liveness() -> None:
    at = datetime(2026, 5, 1, 12, 0, 0, 123456)
    turn = {
        "thread_id": "t1",
        "msg_id": "m1",
        "agent": "helper",
        "role": "user",
        "ts": at,
        "tombstoned_at": None,
    }
    assert item_key("conversation_embeddings", turn) == key_text(
        "conversation_embeddings", ["t1", "m1"]
    )
    assert scope_of("conversation_embeddings", turn) == "agent:helper"
    assert scope_of("entity_vectors", {"agent": "helper"}) == ""
    millis = int(at.replace(tzinfo=UTC).timestamp()) * 1000 + 123
    assert version_of("conversation_embeddings", turn) == millis
    assert version_of("entity_vectors", {"created_at": at}) == millis // 1000
    assert version_of("categories", {"version": 7}) == 7
    assert version_of("categories", {}) == 0
    assert servable("conversation_embeddings", turn)
    assert not servable("conversation_embeddings", {**turn, "role": "tool"})
    assert not servable("conversation_embeddings", {**turn, "tombstoned_at": at})
    card = {"scope_type": "file", "summary": "parses the config"}
    assert servable("code_summaries", card)
    assert not servable("code_summaries", {**card, "scope_type": "module"})
    assert not servable("code_summaries", {**card, "summary": ""})


# Fixture values of each key column type, the last column's distinct per row; and a value
# outside each `allowed` column's.
_KEY_VALUES: dict[str, list[Any]] = {
    "String": ["", "-", "a.b", "b", "é", "日本", "\x7f", "a"],
    "UInt64": [0, 9, 10, 255, 256, 2**40, 7, 1],
    "UUID": [
        str(uuid.UUID(int=(hi << 64) | lo))
        for hi, lo in (
            (0, 0),
            (1, 7),
            (2**63, 0),
            (0, 2**64 - 1),
            (5, 5),
            (2**63, 1),
            (3, 1),
            (1, 3),
        )
    ],
}
_OUTSIDE = {"scope_type": "module", "role": "tool"}
_AT = datetime(2026, 5, 1, 12, 0, 0, 123000)


def _fixture(base: str, i: int) -> dict[str, Any]:
    """Row `i` of a base table's fixture, as a writer holds it: every column a term of the
    spec reads, and an agent where a row's scope is its agent's."""
    spec = BASES[base]
    row: dict[str, Any] = {"org": "acme", "namespace": "webapp", "embedding_model": "m"}
    if spec.agent_scoped:
        row["agent"] = ("helper", "-")[i % 2]
    for at, (column, ch_type) in enumerate(spec.key):
        row[column] = _KEY_VALUES[ch_type][i if at == len(spec.key) - 1 else i % 3]
    if spec.version_unit == "ms":
        row[spec.version] = _AT + timedelta(milliseconds=7 * i)
    elif spec.version_unit == "s":
        row[spec.version] = _AT.replace(microsecond=0) + timedelta(seconds=i)
    else:
        row[spec.version] = 1000 * i
    for column, values in spec.allowed:
        row[column] = _OUTSIDE[column] if i % 4 == 1 else values[0]
    for column in spec.nonempty:
        row[column] = "" if i % 4 == 2 else "text"
    row["tombstoned_at"] = _AT if i % 4 == 3 else None
    return row


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("base", sorted(BASES))
def test_each_python_term_computes_what_its_sql_term_does_in_clickhouse(
    base: str, tmp_path: Path
) -> None:
    """The write hook computes a row's key, version, liveness and scope in Python; the
    build computes them in ClickHouse from the stored row. On the base table's own
    definition both give the same values for the same rows, the rows sorted by the
    table's key are sorted by `item_key`, and the keys read back bind the rows they name."""
    spec = BASES[base]
    rows = [_fixture(base, i) for i in range(8)]
    stored = [{c: str(v) if isinstance(v, datetime) else v for c, v in r.items()} for r in rows]
    columns = ", ".join(rows[0])
    setup = [
        # A Quantized codec beside another (entity_vectors') is refused without the second.
        "SET enable_quantized_codec = 1, allow_suspicious_codecs = 1",
        ddl(base),
        f"INSERT INTO loom.{base} ({columns}, {spec.column}) SELECT {columns}, "
        f"arrayWithConstant(3072, 0.5) FROM format(JSONEachRow, $${json.dumps(stored)}$$)",
    ]
    found = run(
        setup,
        f"SELECT {spec.item_key_sql} AS ik, {spec.version_sql} AS v, ({spec.live_sql}) AS live, "
        f"{spec.index_scope_sql} AS sc FROM loom.{base} ORDER BY {spec.key_sql}",
        path=tmp_path,
    )
    sql = [(r["ik"], int(r["v"]), bool(r["live"]), r["sc"]) for r in found]
    python = [
        (item_key(base, r), version_of(base, r), servable(base, r), scope_of(base, r)) for r in rows
    ]
    assert sorted(sql) == sorted(python)
    keys = [k for k, *_ in sql]
    assert keys == sorted(keys)
    bound = run(
        [],
        f"SELECT count() AS n FROM loom.{base} WHERE {spec.key_restriction}",
        {"ck": key_values(base, keys)},
        path=tmp_path,
    )
    assert int(bound[0]["n"]) == len(rows)


# More agents than one insert may span partitions, each with one thread of two turns.
_AGENTS = 150


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_walk_fills_a_namespace_of_more_agents_than_one_insert_spans(
    tmp_path: Path,
) -> None:
    """Thread `t-<i>` holds two turns of agent `a-<i>`, so the threads' key order visits
    150 scopes. One fill of them all is refused; the walk's batches end at the 100th
    scope's last key, and their fills copy every turn."""
    turns = [
        {
            "org": "acme",
            "namespace": "webapp",
            "agent": f"a-{i:03}",
            "thread_id": f"t-{i:03}",
            "msg_id": f"m-{m}",
            "role": "user",
            "embedding_model": "m",
            "embedding_dim": 3072,
            "ts": str(_AT),
        }
        for i in range(_AGENTS)
        for m in range(2)
    ]
    columns = ", ".join(turns[0])
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("conversation_embeddings"),
        ddl("session_summaries"),
        ddl("conversations_hnsw"),
        ddl("conversations_hnsw_staging"),
    )
    await ch.execute(
        f"INSERT INTO loom.conversation_embeddings ({columns}, embedding) SELECT {columns}, "
        f"arrayWithConstant(3072, 0.5) FROM format(JSONEachRow, $${json.dumps(turns)}$$)"
    )
    store = ClassIndexStore("conversations", ch=ch)  # type: ignore[arg-type]
    batch = 1000

    async def fill(after: str, upto: str, *, staged: bool) -> None:
        await store.fill(
            "acme", "webapp", model="m", dim=3072, after=after, upto=upto, rows=batch, staged=staged
        )

    end = json.dumps([0, item_key("conversation_embeddings", turns[-1])])
    with pytest.raises(AssertionError, match="TOO_MANY_PARTS"):
        await fill("", end, staged=False)

    ends: list[str] = []
    after, last = "", False
    while not last:
        upto, last = await store.batch_end("acme", "webapp", model="m", after=after, rows=batch)
        if upto:
            await fill(after, upto, staged=True)
            ends.append(upto)
            after = upto
    cut = json.dumps([0, item_key("conversation_embeddings", turns[199])])
    assert ends == [cut, end]
    copied = await ch.query_one(
        "SELECT count() AS n, uniqExact(scope) AS scopes FROM loom.conversations_hnsw_staging"
    )
    assert (int(copied["n"]), int(copied["scopes"])) == (2 * _AGENTS, _AGENTS)
