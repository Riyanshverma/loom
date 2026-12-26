"""A provider change must account for all persisted vector spaces, not only memory."""

import re
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.core.schema import vector_index_ddl
from server.insights.domain.provider_rebuild import (
    EMBEDDING_SURFACES,
    EMPTY_TWIN_TABLES,
    NO_TWIN_ACTIONS,
    REBUILD_TABLES,
    REEMBED_TABLES,
    EmbeddingSurface,
    rebuild_surfaces,
)
from server.insights.domain.provider_rebuild_manifest import RebuildManifest, RebuildTablePlan
from server.insights.store.provider_index import reset_derived_index, truncate
from server.insights.store.provider_rebuild import (
    rebuild_inventory,
    tables_with_vectors,
    unpublishable_rebuild_tables,
)
from server.insights.store.provider_staging import StagingNames


def schema_columns() -> list[dict[str, str]]:
    schema = (Path(__file__).resolve().parents[2] / "schemas/schema.sql").read_text()
    columns = []
    for table, body in re.findall(
        r"CREATE TABLE IF NOT EXISTS loom\.(\w+)\s*\((.*?)\n\)\nENGINE", schema, re.S
    ):
        for name, column_type in re.findall(r"^\s+`([^`]+)` (.+)$", body, re.M):
            columns.append({"table": table, "name": name, "type": column_type})
    return columns


def test_every_canonical_vector_column_has_an_explicit_rebuild_action():
    assert rebuild_surfaces(schema_columns()) == EMBEDDING_SURFACES
    keys = [(surface.table, surface.column) for surface in EMBEDDING_SURFACES]
    assert len(keys) == len(set(keys))
    assert ("memory_embeddings", "memory_key_embedding") in keys


@pytest.mark.parametrize("column_type", ["Array(Float32)", "QBit(Float32, 3072)"])
@pytest.mark.parametrize("column_name", ["embedding", "vector"])
def test_unregistered_operator_vector_table_fails_closed(column_type, column_name):
    columns = schema_columns() + [
        {"table": "custom_vectors", "name": column_name, "type": column_type}
    ]
    with pytest.raises(ValueError, match=rf"unknown=\[custom_vectors\.{column_name}\]"):
        rebuild_surfaces(columns)


def test_partial_database_schema_cannot_look_like_a_complete_rebuild():
    columns = [row for row in schema_columns() if row["table"] != "qa_item_embeddings"]
    with pytest.raises(ValueError, match=r"missing=\[qa_item_embeddings.embedding\]"):
        rebuild_surfaces(columns)


def test_historical_evidence_and_disposable_cache_are_not_reembedded():
    actions = {surface.table: surface.action for surface in EMBEDDING_SURFACES}
    assert actions["events"] == "preserve_history"
    assert actions["embedding_cache"] == "invalidate_cache"
    assert actions["code_chunks_prefix"] == "derive_prefix"


def test_a_derive_index_surface_gets_no_twin():
    """The index table is in the inventory, so an embedding change accounts for it, and
    in no table list a twin is made from: it is not snapshotted, re-embedded, prepared
    or renamed, and the prepared DDL never meets its vector index."""
    assert EmbeddingSurface("chunk_vectors", "embedding", "derive_index") in EMBEDDING_SURFACES
    assert EmbeddingSurface("memory_vectors", "embedding", "derive_index") in EMBEDDING_SURFACES
    derived = {s.table for s in EMBEDDING_SURFACES if s.action == "derive_index"}
    assert derived == set(vector_index_ddl.INDEX_TABLES)
    assert not derived & set(REBUILD_TABLES)
    assert not derived & set(REEMBED_TABLES)
    assert set(REBUILD_TABLES) == {s.table for s in EMBEDDING_SURFACES} - derived - {
        "events",
        "knowledge_catalog_index",
    }


def test_catalogue_needs_publication_even_when_it_holds_the_only_vectors():
    table = "knowledge_catalog_index"
    assert EmbeddingSurface(table, "embedding", "refresh_catalog") in EMBEDDING_SURFACES
    assert table in REEMBED_TABLES
    assert table not in REBUILD_TABLES


def test_a_derive_copy_surface_gets_an_empty_twin():
    """The coded copy of the chunks' vectors gets a twin, published empty as the cache's
    is: it is neither re-embedded nor an index table, and its live rows are of the old
    model."""
    assert EmbeddingSurface("chunk_ivf", "embedding", "derive_copy") in EMBEDDING_SURFACES
    assert "derive_copy" not in NO_TWIN_ACTIONS
    assert EMPTY_TWIN_TABLES == ("chunk_ivf", "embedding_cache", "vector_centroids")
    assert set(EMPTY_TWIN_TABLES) <= set(REBUILD_TABLES)
    assert not set(EMPTY_TWIN_TABLES) & set(REEMBED_TABLES)
    assert "chunk_ivf" not in vector_index_ddl.INDEX_TABLES


TABLES = vector_index_ddl.INDEX_TABLES


class _IndexCH:
    """The index tables as two reads see each: its row count and its declared index."""

    def __init__(self, rows: int, declared: str | None) -> None:
        self.rows, self.declared = rows, declared
        self.executed: list[str] = []

    async def query_one(self, sql: str, params=None):
        if sql.startswith("SELECT count()"):
            assert sql.removeprefix("SELECT count() AS rows FROM loom.") in (
                *TABLES,
                "knowledge_catalog_index",
            )
            return {"rows": self.rows}
        assert params["table"] in TABLES and params["name"] == "embedding_hnsw"
        return None if self.declared is None else {"type_full": self.declared}

    async def execute(self, sql: str, params=None) -> None:
        self.executed.append(sql)


@pytest.mark.asyncio
async def test_publication_truncates_and_redeclares_every_index_at_the_new_width():
    """Rows of the old model leave, and each index takes the new width and that width's
    quantization: ClickHouse refuses every insert of another width."""
    ch = _IndexCH(rows=5, declared=vector_index_ddl.index_type(3072))
    await reset_derived_index(1024, ch=ch)
    assert ch.executed == [
        statement
        for table in TABLES
        for statement in (
            f"TRUNCATE TABLE loom.{table} SYNC SETTINGS max_table_size_to_drop = 0",
            f"ALTER TABLE loom.{table} DROP INDEX IF EXISTS embedding_hnsw",
            f"ALTER TABLE loom.{table} ADD INDEX IF NOT EXISTS embedding_hnsw embedding "
            "TYPE vector_similarity('hnsw', 'cosineDistance', 1024, 'i8', 32, 128) "
            "GRANULARITY 100000000",
        )
    ] + [truncate("knowledge_catalog_index")]
    assert TABLES == (
        "chunk_vectors",
        "memory_vectors",
        "chunk_vectors_staging",
        "memory_vectors_staging",
        *(
            table
            for cls in ("code", "conversations", "entities", "tracker", "other")
            for table in (f"{cls}_hnsw", f"{cls}_hnsw_staging")
        ),
        "memory_chunk_vectors",
        "memory_chunk_vectors_staging",
    )


@pytest.mark.asyncio
async def test_an_empty_index_table_at_the_new_width_gets_no_statement():
    ch = _IndexCH(rows=0, declared=vector_index_ddl.index_type(1024))
    await reset_derived_index(1024, ch=ch)
    assert ch.executed == []


@pytest.mark.asyncio
async def test_a_same_width_model_change_empties_the_tables_and_keeps_the_index(census_guard):
    ch = _IndexCH(rows=2, declared=vector_index_ddl.index_type(3072))
    census_guard(ch)
    await reset_derived_index(3072, ch=ch)
    assert ch.executed == [truncate(table) for table in (*TABLES, "knowledge_catalog_index")]


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [None, "vector_similarity('hnsw', 'cosineDistance', 8)"])
async def test_an_empty_table_still_takes_the_new_width(declared):
    """An index missing or left at another width would refuse the first insert."""
    ch = _IndexCH(rows=0, declared=declared)
    await reset_derived_index(3072, ch=ch)
    assert ch.executed == [
        s for table in TABLES for s in vector_index_ddl.redeclare_statements(table, 3072)
    ]


@pytest.mark.asyncio
async def test_an_unknown_row_count_resets_nothing():
    ch = _IndexCH(rows=0, declared=None)
    ch.rows = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match="row count"):
        await reset_derived_index(3072, ch=ch)
    assert ch.executed == []


@pytest.mark.asyncio
async def test_live_preflight_reads_metadata_without_changing_data():
    client = AsyncMock()
    client.query_all.return_value = schema_columns()
    assert await rebuild_inventory(ch=client) == EMBEDDING_SURFACES
    client.query_all.assert_awaited_once()
    client.insert.assert_not_awaited()
    client.command.assert_not_awaited()


@pytest.fixture
def manifest():
    return RebuildManifest(
        uuid4(),
        "a" * 64,
        tuple(
            RebuildTablePlan(
                table,
                uuid4(),
                "MergeTree",
                ("embedding",),
                "b" * 64,
                uuid4(),
                uuid4(),
                uuid4(),
                0,
            )
            for table in REBUILD_TABLES
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["snapshot", "target", "prepared", "backup"])
async def test_recovery_excludes_only_manifest_owned_uuid(manifest, kind):
    table = manifest.tables[0]
    names = StagingNames(manifest.job_id, table.table)
    identity = {
        "snapshot": table.snapshot_uuid,
        "target": table.target_uuid,
        "prepared": table.prepared_uuid,
        "backup": table.source_uuid,
    }[kind]
    client = AsyncMock()
    extra = {
        "table": getattr(names, kind),
        "name": "embedding",
        "type": "Array(Float32)",
        "table_uuid": identity,
    }
    client.query_all.return_value = [*schema_columns(), extra]
    assert await rebuild_inventory(manifest=manifest, ch=client) == EMBEDDING_SURFACES
    extra["table_uuid"] = uuid4()
    with pytest.raises(ValueError, match="replaced staging"):
        await rebuild_inventory(manifest=manifest, ch=client)
    client.execute.assert_not_awaited()
    client.insert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_job", [False, True])
async def test_staging_prefix_alone_never_hides_an_unknown_vector(manifest, other_job):
    names = StagingNames(uuid4() if other_job else manifest.job_id, manifest.tables[0].table)
    client = AsyncMock()
    client.query_all.return_value = [
        *schema_columns(),
        {
            "table": names.snapshot,
            "name": "embedding",
            "type": "Array(Float32)",
            "table_uuid": manifest.tables[0].snapshot_uuid,
        },
    ]
    with pytest.raises(ValueError, match="unknown="):
        await rebuild_inventory(manifest=manifest if other_job else None, ch=client)


@pytest.mark.asyncio
async def test_unpublishable_tables_are_rebuild_sources_on_other_engines():
    client = AsyncMock()
    client.query_all.return_value = [
        {"name": "code_chunks", "engine": "SharedReplacingMergeTree"},
        {"name": "memory_embeddings", "engine": "ReplacingMergeTree"},
        {"name": "query_nodes", "engine": "ReplicatedMergeTree"},
    ]
    assert await unpublishable_rebuild_tables(ch=client) == (
        ("code_chunks", "SharedReplacingMergeTree"),
        ("query_nodes", "ReplicatedMergeTree"),
    )
    assert client.query_all.await_args.args[1] == {"tables": list(REBUILD_TABLES)}


@pytest.mark.asyncio
async def test_tables_with_vectors_counts_unknown_row_counts_as_rows():
    client = AsyncMock()
    client.query_all.return_value = [
        {"name": "chunks", "total_rows": 0},
        {"name": "code_chunks", "total_rows": None},
        {"name": "memory_embeddings", "total_rows": 12},
    ]
    assert await tables_with_vectors(ch=client) == ("code_chunks", "memory_embeddings")
    assert "embedding_cache" not in client.query_all.await_args.args[1]["tables"]


def test_the_centroids_get_an_empty_twin():
    """Centroids trained in the old model's space are worthless in the new one: the
    table is published empty, never re-embedded, and each `ivf` scope trains again."""
    assert (
        EmbeddingSurface("vector_centroids", "centroid", "invalidate_cache") in EMBEDDING_SURFACES
    )
    assert "vector_centroids" in REBUILD_TABLES
    assert "vector_centroids" not in REEMBED_TABLES
