-- A bloom filter skip index on the principal a memory row's actor names, as a user erasure
-- matches it: the subject without its kind prefix, lower-cased. A user erasure's
-- proven-query step and its census find the shared proven-query records the user wrote by
-- it (server/erasure/store/steps_proven.py), which no sort key orders.
--
-- Metadata only: inserts and merges write the index into every new part. A part written
-- before this file is read whole by those statements until a merge rewrites it; no
-- MATERIALIZE INDEX runs at boot. This file's number is PROVEN_QUERY_MIGRATION
-- (server/live/domain/proven.py): no proven-query record is written until every live
-- process runs it.
ALTER TABLE loom.memory
    ADD INDEX IF NOT EXISTS actor_subject_bloom
        lowerUTF8(replaceRegexpOne(actor, '^(human:(user:)?|process:)', ''))
        TYPE bloom_filter(0.01) GRANULARITY 4;
ALTER TABLE loom.memory_versions
    ADD INDEX IF NOT EXISTS actor_subject_bloom
        lowerUTF8(replaceRegexpOne(actor, '^(human:(user:)?|process:)', ''))
        TYPE bloom_filter(0.01) GRANULARITY 4;
