-- The last applied version of each ontology file per namespace
-- (docs/features/ontology-files.md): one row per successful apply that sent a source label,
-- after its terms, also when none changed. Read by namespace.list_ontology's `files` and
-- by a plan's `last_applied`. Labels, commit ids and the applying principal; no memory
-- content. Only namespace.apply_ontology writes it, an op no older build serves.
CREATE TABLE IF NOT EXISTS loom.ontology_files
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- the apply's `source` label (`acme/shop:ontology.yaml`)
    `source` String,
    -- 7 to 40 hex characters, '' when the apply sent none
    `commit_sha` String DEFAULT '',
    -- the applied plan's digest
    `plan_sha256` String DEFAULT '',
    -- term rows the apply stored; 0 when every term already matched
    `terms_written` UInt32 DEFAULT 0,
    `applied_by` String DEFAULT '',
    -- the version: an apply under the namespace's vocabulary claim writes one past the
    -- stored row's, whatever the hosts' clocks
    `applied_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(applied_at)
ORDER BY (org, namespace, source)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
