-- The categories decisions mined from a namespace's meetings, chats, emails and issues take
-- ([] mines into the defaults). An older build's namespace.register writes the registry row
-- without the column, which resets it, so the list is written only once every live replica
-- runs this migration (decision_categories.DECISION_CATEGORIES_MIGRATION); the build that
-- carries it no longer stores the decision extractor as a mined decision's maker.
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `decision_categories` Array(String) DEFAULT [];
