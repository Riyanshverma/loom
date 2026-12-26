-- The content-shard schema's first file, applied to each content shard's database against
-- that database's own `_migrations` ledger, by `apply` in
-- server/core/schema/content_migrate.py. Table names are unqualified: the runner connects
-- to the shard's database.

-- One row per namespace the shard serves or served (docs/architecture/content-directory.md).
-- The highest generation wins, so a writer's repeat of its `active` row never outranks the
-- `dropping` row an erasure wrote one generation above it. `cell` names the cell whose
-- Postgres holds the namespace's directory row; `org` and `namespace` are cleared on a
-- `dropped` row, which keeps the ids so they are never issued again.
CREATE TABLE IF NOT EXISTS placement
(
    `org_id` UInt64,
    `ns_id` UInt64,
    `generation` UInt64,
    `state` Enum8('active' = 1, 'draining' = 2, 'restoring' = 3, 'dropping' = 4, 'dropped' = 5),
    `cell` UInt16,
    `org` String,
    `namespace` String,
    `ins_time` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(generation)
ORDER BY (org_id, ns_id)
SETTINGS non_replicated_deduplication_window = 1000;
