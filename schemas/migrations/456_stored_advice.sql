-- context.pack's advice, computed once for the deployment
-- (server/memory/app/stored_advice.py): a namespace's health summary (`agent` '') and an
-- agent's mentor read under a plain label scope, each over its window. `kind` names the
-- advice and the version of its body. `body` is the answer as JSON: counts, shares, flags
-- and the server's own codes and texts, no key, value, user or sample. The newest
-- `computed_at` of a key is its row; every process reads it. Old builds never read or
-- write the table.
CREATE TABLE IF NOT EXISTS loom.stored_advice
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `kind` LowCardinality(String),
    `agent` String,
    `window_seconds` UInt32,
    `computed_at` DateTime64(3),
    `body` String
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (org, namespace, kind, agent, window_seconds)
TTL toDateTime(computed_at) + toIntervalDay(7)
SETTINGS non_replicated_deduplication_window = 1000, index_granularity = 1024;
