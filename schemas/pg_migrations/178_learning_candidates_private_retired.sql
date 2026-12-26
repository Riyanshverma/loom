-- The private candidates that hold their text are read through
-- `learning_candidates_private_kinds` (177), whose predicate names the proposed live
-- operations among the private kinds (`PRIVATE_CANDIDATE_KINDS`). A statement that spells
-- fewer kinds, as the build before it does, still implies that predicate, so the index of
-- the three earlier kinds serves no statement.
DROP INDEX IF EXISTS loom.learning_candidates_private;
