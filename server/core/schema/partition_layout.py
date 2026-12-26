"""The tables the migration runner creates with no partition key under the Postgres
memory authority. Why: docs/architecture/clickhouse.md#partitioning-and-ttl."""

from __future__ import annotations

from server.core.schema.table_rebuild import created_table, without_partition_key
from server.core.schema.vector_index_ddl import INDEX_TABLES

# Tables partitioned per tenant, one partition per org or namespace. At thousands of
# tenants each holds parts no merge joins, every mutation walks them all, and one insert
# block spans at most 100 partitions. Each is rebuilt without the tenant key or moved to
# Postgres by its storage-layout wave, and leaves this map; no other table joins it
# (`tests/unit/test_schema_baseline.py`). The index tables are the exception: a graph is
# per part, so a read set shares a graph with no other tenant's rows only in a partition
# of its own (one model and, for memory, one scope; for a class's shared graph table,
# one base table and one scope). They hold rows only for the
# namespaces whose method is `hnsw`, at most what the vector index memory budget holds,
# and their inserts are split into blocks of at most 100 partitions. Their staging
# tables repeat the key: `REPLACE PARTITION` moves a partition between equal keys, and
# only the builds in flight hold staging rows.
TENANT_PARTITIONED = {
    "chunk_vectors": "(org, namespace, embedding_model)",
    "memory_vectors": "(org, namespace, embedding_model, scope)",
    "chunk_vectors_staging": "(org, namespace, embedding_model)",
    "memory_vectors_staging": "(org, namespace, embedding_model, scope)",
    **{
        table: "(org, namespace, embedding_model, base, scope)"
        for table in INDEX_TABLES
        if table.endswith(("_hnsw", "_hnsw_staging"))
    },
    "memory_chunk_vectors": "(org, namespace, embedding_model)",
    "memory_chunk_vectors_staging": "(org, namespace, embedding_model)",
    "entity_canonical_map": "org",
    "namespace_grants": "org",
    "namespace_ontology": "org",
    "namespace_snapshots": "org",
    "namespace_types": "org",
    "namespace_visits": "org",
    "namespaces": "org",
    "service_accounts": "org",
    "shared": "(org, namespace)",
    "user_state": "org",
    "working_memory": "(org, namespace)",
}

MEMORY_TABLES = ("memory", "memory_versions", "memory_embeddings")

# What a migration under the Postgres authority creates with no partition key: the
# memory tables and every tenant-partitioned table but the index tables.
UNPARTITIONED = frozenset(MEMORY_TABLES) | (TENANT_PARTITIONED.keys() - set(INDEX_TABLES))


def drop_partition_key(stmt: str) -> str:
    """`stmt` without its `PARTITION BY` line when it creates a table of `UNPARTITIONED`;
    any other statement unchanged. Pure."""
    if created_table(stmt) not in UNPARTITIONED:
        return stmt
    return without_partition_key(stmt)
