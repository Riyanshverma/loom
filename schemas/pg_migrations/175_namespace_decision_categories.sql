-- The categories decisions mined from a namespace's meetings, chats, emails and issues take
-- ('{}' mines into the defaults), on the registry's head as on its ClickHouse mirror
-- (schemas/migrations/452_namespace_decision_categories.sql). A write sets it only once
-- every live process runs the build that knows it
-- (decision_categories.DECISION_CATEGORIES_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS decision_categories text[] NOT NULL DEFAULT '{}';
