-- loom:online-index loom.learning_candidates_private_kinds ON loom.learning_candidates (org, namespace, candidate_id) WHERE proposed_value <> '' AND (source_kind = 'knowledge_gap' OR source_kind = 'query_history' OR source_kind = 'curator_draft' OR source_kind = 'live_operation')
CREATE INDEX CONCURRENTLY learning_candidates_private_kinds ON loom.learning_candidates
USING btree (org COLLATE "C", namespace COLLATE "C", candidate_id)
WHERE proposed_value <> '' AND (source_kind = 'knowledge_gap' OR source_kind = 'query_history' OR source_kind = 'curator_draft' OR source_kind = 'live_operation');
