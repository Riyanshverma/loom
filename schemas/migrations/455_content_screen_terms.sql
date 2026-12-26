-- loom.content_screen_terms: an org's outbound screen terms and detector actions
-- (docs/architecture/security.md, "Outbound screen"). One row per term, keyed by
-- `term_id`, the first 24 hex characters of SHA-256 over the term stripped and case-folded;
-- a detector's action is a row with `term_id` 'detector:<kind>' and an empty term. A removal
-- is a row with `removed` 1. Org admin data, set by an org admin: no namespace, agent or
-- person, and `author` is the admin's subject, kept as the audit log keeps actors. The
-- screen loads an org's whole list, which outbound_screen_terms_max caps.
--
-- This file's number is the terms gate (SCREEN_TERMS_MIGRATION in
-- server/knowledge/domain/screen.py): content.screen_terms.set writes only once every live
-- process runs it, so no older replica serves while terms it would ignore exist.
CREATE TABLE IF NOT EXISTS loom.content_screen_terms
(
    `org` LowCardinality(String),
    `term_id` String,
    `term` String,
    -- redact | block
    `action` LowCardinality(String),
    `author` String,
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `removed` UInt8 DEFAULT 0,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, term_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
