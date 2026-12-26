"""The staging tables of the vector index builds: each repeats its graph table's
columns, keys and index, so `REPLACE PARTITION` moves a checked partition in, and the
build's statements for them run on clickhouse-local against schemas/schema.sql.

A defect these fail on: a column, type, order, sort key, partition key or index of a
graph table that its staging table lacks; a fleet gate that names a migration that
neither creates nor changes its staging table, or one before the index's own; a staging
merge that builds a graph; a read of the graphs' mutation that lists another partition's
or an older build's, that still lists one that was killed, or that reads a partition's
parts as holding their graphs while one lacks its own, or before the mutations; and a
swap that leaves rows out of the graph table.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

import pytest

from server.core.schema import vector_index_ddl
from server.core.vectors.index import staging
from server.core.vectors.index.domain import MATERIALIZE_FAIL_SECONDS, IndexSpec
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as docs_repo
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from tests.unit.clickhouse_local import CLICKHOUSE, COPIED_CHUNKS, ROOT, VECTOR, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
SPECS = (DOCUMENT_INDEX, MEMORY_INDEX, MEMORY_CHUNK_INDEX)


class _Shape(NamedTuple):
    columns: list[str]  # the column and index lines, in order
    keys: list[str]  # the engine, the partition key and the sort key
    settings: str


def _shape(table: str) -> _Shape:
    """The table as schemas/schema.sql has it."""
    body, tail = ddl(table).split("\n)\n", 1)
    columns = [line.strip().rstrip(",") for line in body.splitlines()[2:]]
    lines = tail.splitlines()
    keys = [line for line in lines if not line.startswith("SETTINGS")]
    settings = next(line for line in lines if line.startswith("SETTINGS"))
    return _Shape(columns, keys, settings)


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.index_name)
def test_each_staging_table_repeats_its_graph_tables_columns_keys_and_index(
    spec: IndexSpec,
) -> None:
    graph, staging = _shape(spec.index_name), _shape(spec.staging_name)

    assert staging.columns == graph.columns
    assert any(line.startswith("INDEX embedding_hnsw ") for line in staging.columns)
    assert staging.keys == graph.keys
    # Only the settings differ: a merge of the staging table builds no graph.
    leave_out = "exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw'"
    assert leave_out in staging.settings and leave_out not in graph.settings
    # The runner renders the index for the deployment on both tables alike.
    assert {spec.index_name, spec.staging_name} <= set(vector_index_ddl.INDEX_TABLES)


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.index_name)
def test_the_fleet_gate_is_the_migration_that_creates_or_changes_the_staging_table(
    spec: IndexSpec,
) -> None:
    """No earlier than the index's own gate, which `instances.read_below_both` refuses."""
    (path,) = (ROOT / "schemas" / "migrations").glob(f"{spec.staging_migration}_*.sql")
    text = path.read_text()
    created = f"CREATE TABLE IF NOT EXISTS {spec.staging_table}\n" in text
    assert created or f"ALTER TABLE {spec.staging_table} ADD COLUMN" in text
    assert spec.staging_migration >= spec.migration


class _Local:
    """The tables kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path, *tables: str) -> None:
        self.path = path
        run(["SET enable_quantized_codec = 1", *(ddl(t) for t in tables)], "SELECT 1", path=path)

    def run(self, sql: str, *setup: str, **params: Any) -> list[dict[str, Any]]:
        return run(["USE loom", *setup], sql, params, path=self.path)


_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, embedding_model, "
    f"embedding_dim, embedding, doc_version) SELECT 'o', {{ns:String}}, "
    f"concat('doc://', toString(number)), 0, 'text', 'm', 3072, {VECTOR}, 1 FROM numbers(4)"
)
# The fill takes each chunk's vector from its copy row.
_COPIES = ("chunks", "chunk_supersessions", "chunk_ivf")
_STAGED_ROWS = "SELECT count() AS n FROM loom.chunk_vectors_staging WHERE namespace = {ns:String}"
_INDEX_ROWS = "SELECT count() AS n FROM loom.chunk_vectors WHERE namespace = {ns:String}"


@needs_clickhouse
def test_a_staging_partition_takes_its_graphs_by_the_mutation_and_then_moves_in(
    tmp_path: Path,
) -> None:
    """Two namespaces, each filled into the staging table by two statements: two parts
    each, without a graph. A merge builds none. The mutation of one partition builds its
    graphs, its state reads that partition's mutation only, bounded by a read of
    ClickHouse's clock before it was created and not by a later time, and the swap
    moves that partition's parts into the index table."""
    ch = _Local(tmp_path, *_COPIES, "chunk_vectors", "chunk_vectors_staging")
    # The fill's own setting: its parts are written without a graph.
    skip = docs_repo.FILL_SETTINGS["materialize_skip_indexes_on_insert"]
    pids: dict[str, str] = {}
    for ns in ("docs", "other"):
        ch.run(_CHUNKS, ns=ns)
    ch.run(COPIED_CHUNKS)
    for ns in ("docs", "other"):
        span = {"org": "o", "ns": ns, "model": "m", "dim": 3072}
        for after, upto in (("", "doc://1"), ("doc://1", "doc://9")):
            fill = f"SET materialize_skip_indexes_on_insert = {skip}"
            ch.run(docs_repo.FILL_STAGING, fill, **span, after=after, upto=upto, rows=100)
        (row,) = ch.run(docs_repo.PARTITION_IDS_STAGING, org="o", ns=ns, model="m")
        pids[ns] = row["partition_id"]
    table = DOCUMENT_INDEX.staging_name

    def parts() -> dict[str, tuple[int, int, int]]:
        rows = ch.run(staging.STAGING_PARTS, table=table, ids=sorted(pids.values()))
        return {r["partition_id"]: (int(r["parts"]), int(r["n"]), int(r["graphs"])) for r in rows}

    assert parts() == {pids["docs"]: (2, 4, 0), pids["other"]: (2, 4, 0)}
    ch.run(f"OPTIMIZE TABLE {DOCUMENT_INDEX.staging_table} FINAL")
    assert parts() == {pids["docs"]: (1, 4, 0), pids["other"]: (1, 4, 0)}

    (clock,) = ch.run(staging.CLOCK)
    ch.run(staging.materialize_sql(DOCUMENT_INDEX), "SET mutations_sync = 2", pid=pids["docs"])

    assert parts() == {pids["docs"]: (1, 4, 1), pids["other"]: (1, 4, 0)}
    began = {"table": table, "since": clock["now"]}
    began["persist"] = MATERIALIZE_FAIL_SECONDS
    (state,) = ch.run(staging.MATERIALIZE_STATE, **began, pid=pids["docs"])
    done = (len(state["ids"]), int(state["done"]), int(state["killed"]), state["failure"])
    assert done == (1, 1, 0, "") and not int(state["lacking"])
    (other,) = ch.run(staging.MATERIALIZE_STATE, **began, pid=pids["other"])
    assert other["ids"] == [] and int(other["lacking"])
    later = {**began, "since": "2100-01-01 00:00:00.000"}
    (older,) = ch.run(staging.MATERIALIZE_STATE, **later, pid=pids["docs"])
    assert older["ids"] == []

    ch.run(staging.replace_sql(DOCUMENT_INDEX), pid=pids["docs"])

    assert [int(r["n"]) for r in ch.run(_INDEX_ROWS, ns="docs")] == [4]
    assert [int(r["n"]) for r in ch.run(_INDEX_ROWS, ns="other")] == [0]
    # The swap copies the parts: the build drops its staging rows itself.
    assert [int(r["n"]) for r in ch.run(_STAGED_ROWS, ns="docs")] == [4]
    moved = ch.run(
        "SELECT countIf(secondary_indices_uncompressed_bytes > 0) AS graphs, count() AS parts "
        "FROM system.parts WHERE database = 'loom' AND table = 'chunk_vectors' AND active"
    )
    assert [(int(r["graphs"]), int(r["parts"])) for r in moved] == [(1, 1)]


@needs_clickhouse
def test_a_killed_graph_mutation_leaves_the_mutations_read(tmp_path: Path) -> None:
    """A MergeTree table drops a killed mutation from `system.mutations` and flags none:
    the read of a partition's graph mutations no longer lists the one the build sent,
    which is how the build reads the kill. One clickhouse-local run, with the merges
    stopped, keeps the mutation under way until it is killed."""
    ch = _Local(tmp_path, *_COPIES, "chunk_vectors_staging")
    ch.run(_CHUNKS, ns="docs")
    ch.run(COPIED_CHUNKS)
    skip = docs_repo.FILL_SETTINGS["materialize_skip_indexes_on_insert"]
    span = {"org": "o", "ns": "docs", "model": "m", "dim": 3072, "after": "", "upto": "doc://9"}
    fill = f"SET materialize_skip_indexes_on_insert = {skip}"
    ch.run(docs_repo.FILL_STAGING, fill, **span, rows=100)
    (row,) = ch.run(docs_repo.PARTITION_IDS_STAGING, org="o", ns="docs", model="m")
    read = {"table": DOCUMENT_INDEX.staging_name, "since": "2000-01-01 00:00:00.000"}
    read |= {"persist": MATERIALIZE_FAIL_SECONDS, "pid": row["partition_id"]}

    running, killed = ch.run(
        staging.MATERIALIZE_STATE,
        f"SYSTEM STOP MERGES {DOCUMENT_INDEX.staging_table}",
        "SET mutations_sync = 0",
        staging.materialize_sql(DOCUMENT_INDEX),
        f"{staging.MATERIALIZE_STATE} FORMAT JSONEachRow",
        f"KILL MUTATION WHERE table = '{DOCUMENT_INDEX.staging_name}' SYNC FORMAT Null",
        **read,
    )

    assert (len(running["ids"]), int(running["done"]), int(running["killed"])) == (1, 0, 0)
    assert (killed["ids"], int(killed["killed"]), killed["failure"]) == ([], 0, "")
    assert int(running["lacking"]) and int(killed["lacking"])


@needs_clickhouse
def test_a_scalar_subquery_is_read_before_the_query_around_it(tmp_path: Path) -> None:
    """The build reads a partition's graph mutations in a scalar subquery of the read of
    its parts (`staging.MATERIALIZE_STATE`), so a mutation that ends between the two is
    seen under way, never done beside a part it had not built yet. ClickHouse runs a
    scalar subquery before the query around it reads: the subquery's block is stamped a
    second before the outer one, each read after a one-second sleep."""
    (row,) = run(
        [],
        "WITH (SELECT max(nowInBlock()) FROM system.one WHERE sleep(1) = 0) AS inner_at "
        "SELECT inner_at < max(nowInBlock()) AS before FROM system.one WHERE sleep(1) = 0",
        path=tmp_path,
    )
    assert int(row["before"])
