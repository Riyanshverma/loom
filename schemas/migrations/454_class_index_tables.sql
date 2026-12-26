-- The index tables of the vector classes code, conversations, entities, tracker and other
-- (docs/architecture/clickhouse.md, "The class graph tables"). Each class has three:
--
-- loom.<class>_vector_state holds the state of each namespace's index of the class, in
-- loom.memory_vector_state's shape and with its slots: the namespace-wide `method` and
-- `build` rows, and a `method/<class>/<scope>` row for a scope that sets its own. The
-- rows hold namespace names, counters and no vector; the `build` row also holds a cursor
-- and, while a recall check is cut, sampled keys, each a base row's key, which encodes
-- its key columns, such as a user id or an entity's text. A namespace erasure deletes
-- the rows, and a user or session erasure the `build` row of each namespace whose index
-- it drops.
--
-- loom.<class>_hnsw holds a copy of the vector of each base row version of the class's
-- indexed tables (server/core/vectors/index/classes.py, `BASES`) in a namespace whose
-- method is `hnsw`: the base table, the scope the row is read under, the row's key
-- (`item_key`, its key columns' text in an order-preserving encoding), its version,
-- the identity columns the base table carries and the vector. It holds only rows that
-- are live as written, of the model and width the namespace's build names. No statement
-- inserts into it while no namespace's method is `hnsw`, the default, and no search
-- reads it. A search reads the keys its graph proposes back from the base table, under
-- every term the base read makes, so the base row decides what is served.
--
-- One partition per (org, namespace, embedding_model, base, scope): a filter on a
-- partition-key column prunes parts before the graph is searched. A conversation's
-- scope is its agent's (`agent:<agent>`); every other row's is ''. An erasure drops
-- whole partitions.
--
-- loom.<class>_hnsw_staging repeats its graph table's columns, sort key, partition key and
-- index, as `REPLACE PARTITION` requires, with the staging settings of
-- 444_vector_staging_tables.sql.
--
-- The index's dimension and quantization are written here for a 3,072-wide vector, as
-- for loom.chunk_vectors; the runner renders them for the width this deployment stores
-- (server/core/schema/vector_index_ddl.py), and this file stays as it is. This file's
-- number is the fleet gate of the five indexes' builds and reads (`IndexSpec.migration`).

CREATE TABLE IF NOT EXISTS loom.code_vector_state
(
    `org` LowCardinality(String),
    `namespace` String,
    `slot` LowCardinality(String),
    `value` String DEFAULT '',
    `detail` String DEFAULT '{}',
    `actor` String DEFAULT '',
    `written_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(written_at)
ORDER BY (org, namespace, slot)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.code_hnsw
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.code_hnsw_staging
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.conversations_vector_state
(
    `org` LowCardinality(String),
    `namespace` String,
    `slot` LowCardinality(String),
    `value` String DEFAULT '',
    `detail` String DEFAULT '{}',
    `actor` String DEFAULT '',
    `written_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(written_at)
ORDER BY (org, namespace, slot)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.conversations_hnsw
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.conversations_hnsw_staging
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.entities_vector_state
(
    `org` LowCardinality(String),
    `namespace` String,
    `slot` LowCardinality(String),
    `value` String DEFAULT '',
    `detail` String DEFAULT '{}',
    `actor` String DEFAULT '',
    `written_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(written_at)
ORDER BY (org, namespace, slot)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.entities_hnsw
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.entities_hnsw_staging
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.tracker_vector_state
(
    `org` LowCardinality(String),
    `namespace` String,
    `slot` LowCardinality(String),
    `value` String DEFAULT '',
    `detail` String DEFAULT '{}',
    `actor` String DEFAULT '',
    `written_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(written_at)
ORDER BY (org, namespace, slot)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.tracker_hnsw
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.tracker_hnsw_staging
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.other_vector_state
(
    `org` LowCardinality(String),
    `namespace` String,
    `slot` LowCardinality(String),
    `value` String DEFAULT '',
    `detail` String DEFAULT '{}',
    `actor` String DEFAULT '',
    `written_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(written_at)
ORDER BY (org, namespace, slot)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.other_hnsw
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.other_hnsw_staging
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `base` LowCardinality(String),
    `scope` String DEFAULT '',
    `item_key` String,
    `version` UInt64,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `embedding` Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128) GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, base, scope)
ORDER BY (org, namespace, embedding_model, base, scope, item_key, version)
SETTINGS index_granularity = 16, exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw',
         min_age_to_force_merge_seconds = 60, min_age_to_force_merge_on_partition_only = 1,
         non_replicated_deduplication_window = 1000;
