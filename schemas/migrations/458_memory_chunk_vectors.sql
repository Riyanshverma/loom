-- The graph index of memory chunks (server/memory/domain/chunk_vector_index.py) and its
-- staging table (server/core/vectors/index/build.py), as loom.memory_vectors is the graph
-- index of memory embeddings (docs/architecture/clickhouse.md, "The memory vector index").
--
-- loom.memory_chunk_vectors holds a copy of the vector of each loom.memory_chunks row of a
-- namespace whose memory search uses an HNSW index: the chunk's identity, its key
-- (session_id, chunk_index, content_sha256), its created_at (the version of its row) and its
-- vector. It holds only rows with no tombstone, of the model and width the
-- namespace's build names. A search reads it for the chunks nearest to the query, and
-- reads loom.memory_chunks FINAL by their keys for what it serves. loom.memory_chunks keeps
-- no retention window, and neither do these tables: a row leaves with its namespace's
-- partitions, dropped by an erasure, a purge rebuild or the build.
--
-- One partition per (org, namespace, embedding_model): one graph per namespace and model.
-- The sort key is the source's (session_id, chunk_index, content_sha256), which a build's
-- walk reads in ranges. The staging table repeats the graph table's columns, keys and
-- index, as `REPLACE PARTITION` requires; only its settings differ, as for the other
-- staging tables (444_vector_staging_tables.sql). The runner renders the index's dimension
-- and quantization for the width this deployment stores (server/core/schema/vector_index_ddl.py).
--
-- This file's number is the chunk index's migration and its staging gate
-- (`MEMORY_CHUNK_INDEX`): no write sends a chunk index row and no build begins or vouches
-- for one while a process below it is live, since that process writes chunks with none.
CREATE TABLE IF NOT EXISTS loom.memory_chunk_vectors
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String,
    `embedding_model` LowCardinality(String),
    `chunk_index` UInt32,
    `content_sha256` FixedString(64),
    `created_at` DateTime,
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model)
ORDER BY (org, namespace, embedding_model, session_id, chunk_index, content_sha256)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.memory_chunk_vectors_staging
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String,
    `embedding_model` LowCardinality(String),
    `chunk_index` UInt32,
    `content_sha256` FixedString(64),
    `created_at` DateTime,
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model)
ORDER BY (org, namespace, embedding_model, session_id, chunk_index, content_sha256)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;
