-- Keyword search splits Chinese, Japanese, Thai, Lao, Khmer and Myanmar text into words
-- (docs/architecture/clickhouse.md, "The word split"). These scripts put no spaces
-- between words, and `splitByNonAlpha` keeps a run of them whole as one term. Every view
-- that counts the memory and knowledge terms splits a run that holds one of their
-- characters with ClickHouse's `icu` tokenizer, whose dictionaries find the words in it,
-- and the query side splits the query with the same dictionaries (server/core/bm25.py,
-- `words_sql` and `words`). A row with no such character is split by `splitByNonAlpha`.
--
-- The views run on the server, so a row any build writes is split this way from this
-- file on. A term row folded before it holds the whole run: `loom lexical-stats-rebuild`
-- folds a namespace's document frequencies again and `loom lexical-postings-reset`
-- writes its postings again.

-- loom.memory_term_freq: each memory excerpt's terms (`bm25.terms_sql`).
ALTER TABLE loom.memory_term_freq_refresh MODIFY QUERY
SELECT
    org,
    namespace,
    term,
    uniqExactState((toString(agent), user_id, session_id, toString(scope), toString(embedding_model), memory_key)) AS df_state,
    now() AS df_added_at,
    max(version) AS ts_hwm
FROM loom.memory_embeddings
ARRAY JOIN arrayDistinct(arrayFilter(t -> length(t) >= 3, arrayMap(t -> lowerUTF8(t), if(NOT isASCII(content_excerpt) AND match(content_excerpt, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(content_excerpt))), splitByNonAlpha(content_excerpt))))) AS term
WHERE embedding_dim > 0 AND tombstoned_at IS NULL
  AND version > (
      SELECT max(ts_hwm) FROM loom.memory_term_freq
      WHERE org = '' AND namespace = '' AND term = '')
  AND version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10)))
GROUP BY org, namespace, term
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    '' AS term,
    uniqExactStateIf((toString(agent), user_id, session_id, toString(scope), toString(embedding_model), memory_key), 0) AS df_state,
    now() AS df_added_at,
    max(version) AS sentinel_hwm
FROM loom.memory_embeddings
WHERE version > (
      SELECT max(ts_hwm) FROM loom.memory_term_freq
      WHERE org = '' AND namespace = '' AND term = '')
  AND version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10)))
HAVING max(version) > 0;

-- loom.chunk_term_freq: each chunk's terms, of its text and of its context.
ALTER TABLE loom.chunk_term_freq_mv MODIFY QUERY
SELECT
    org,
    namespace,
    term,
    uniqExactState((source_uri, chunk_idx)) AS df_state,
    now() AS df_added_at
FROM loom.chunks
ARRAY JOIN arrayDistinct(arrayFilter(t -> length(t) >= 3, arrayMap(t -> lowerUTF8(t), if(NOT isASCII(content) AND match(content, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(content))), splitByNonAlpha(content))))) AS term
WHERE content != '' AND doc_superseded_at IS NULL
    AND NOT match(namespace, '^acl-[0-9a-f]{24}$')
GROUP BY org, namespace, term;

ALTER TABLE loom.chunk_context_term_freq_mv MODIFY QUERY
SELECT
    org,
    namespace,
    term,
    uniqExactState((source_uri, chunk_idx)) AS df_state,
    now() AS df_added_at
FROM loom.chunks
ARRAY JOIN arrayDistinct(arrayFilter(t -> length(t) >= 3, arrayMap(t -> lowerUTF8(t), if(NOT isASCII(context) AND match(context, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(context))), splitByNonAlpha(context))))) AS term
WHERE content != '' AND context != '' AND doc_superseded_at IS NULL
    AND NOT match(namespace, '^acl-[0-9a-f]{24}$')
GROUP BY org, namespace, term;

-- loom.chunk_terms: the postings; the view's select is chunk_terms.VIEW_SELECT_SQL
-- (tests/unit/test_chunk_terms_view.py).
ALTER TABLE loom.chunk_terms_mv MODIFY QUERY
SELECT
    org,
    namespace,
    posting.1 AS term,
    sipHash64(namespace, of_source_uri, of_doc_version) AS version_id,
    chunk_idx,
    posting.2 AS term_count,
    doc_len,
    shared,
    hidden,
    if(term = '', of_source_uri, '') AS source_uri,
    if(term = '', of_doc_version, 0) AS doc_version,
    if(term = '', of_user_id, '') AS user_id
FROM
(
    WITH arrayConcat(if(NOT isASCII(lowerUTF8(context)) AND match(lowerUTF8(context), '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(lowerUTF8(context)))), splitByNonAlpha(lowerUTF8(context))), if(NOT isASCII(lowerUTF8(content)) AND match(lowerUTF8(content), '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(lowerUTF8(content)))), splitByNonAlpha(lowerUTF8(content)))) AS words
    SELECT
        org,
        namespace,
        chunk_idx,
        source_uri AS of_source_uri,
        doc_version AS of_doc_version,
        user_id AS of_user_id,
        toUInt32(length(words)) AS doc_len,
        toUInt8(user_id = '-') AS shared,
        hidden,
        arrayPushBack(
            arrayMap(
                w -> (w.1, toUInt32(w.2)),
                arrayFilter(
                    w -> w.3 = 1 AND length(w.1) BETWEEN 3 AND 128,
                    arrayZip(
                        words,
                        arrayEnumerateUniq(words),
                        arrayReverse(arrayEnumerateUniq(arrayReverse(words)))
                    )
                )
            ),
            ('', toUInt32(0))
        ) AS postings
    FROM loom.chunks
    WHERE content != '' AND embedding_dim > 0 AND doc_superseded_at IS NULL
        AND NOT match(namespace, '^acl-[0-9a-f]{24}$')
)
ARRAY JOIN postings AS posting;

-- loom.chunks: `unspaced_words` holds the words of a chunk whose context or text holds a
-- character of these scripts, split once at insert, and [] for any other chunk; the
-- knowledge statements read them in place of splitting the text at each search
-- (`lexical.WORDS`). `doc_len` counts the words they read. A part written before this
-- file computes `unspaced_words` on read until a merge or `MATERIALIZE COLUMN` stores it.
-- A changed expression is a metadata change: a row stored before it keeps its `doc_len`
-- until `MATERIALIZE COLUMN doc_len` rewrites it, and a part written before migration
-- 152 computes it on read.
ALTER TABLE loom.chunks
    ADD COLUMN IF NOT EXISTS `unspaced_words` Array(String)
    MATERIALIZED if((NOT isASCII(context_lc) AND match(context_lc, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]')) OR (NOT isASCII(content_lc) AND match(content_lc, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]')), arrayConcat(if(NOT isASCII(context_lc) AND match(context_lc, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(context_lc))), splitByNonAlpha(context_lc)), if(NOT isASCII(content_lc) AND match(content_lc, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), arrayFlatten(arrayMap(piece -> if(match(piece, '[\\x{0E00}-\\x{0EFF}\\x{1000}-\\x{109F}\\x{1780}-\\x{17FF}\\x{19E0}-\\x{19FF}\\x{2E80}-\\x{30FF}\\x{31F0}-\\x{31FF}\\x{3400}-\\x{4DBF}\\x{4E00}-\\x{9FFF}\\x{A9E0}-\\x{A9FF}\\x{AA60}-\\x{AA7F}\\x{F900}-\\x{FAFF}\\x{FF00}-\\x{FFEF}\\x{1AFF0}-\\x{1B16F}\\x{20000}-\\x{3FFFF}]'), tokens(piece, 'icu', 'en'), [piece]), splitByNonAlpha(content_lc))), splitByNonAlpha(content_lc))), []),
    MODIFY COLUMN `doc_len` UInt32
    MATERIALIZED length(if(notEmpty(unspaced_words), unspaced_words, arrayConcat(splitByNonAlpha(context_lc), splitByNonAlpha(content_lc))));
