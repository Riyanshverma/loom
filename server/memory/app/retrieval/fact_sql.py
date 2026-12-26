"""The fact leg's statement: the distance expression and the assembled SELECT."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.vectors import codes_state, patch_parts
from server.core.vectors.patch_parts import fact_codes_first
from server.core.vectors.search_settings import codes_first_applies, vector_search_settings
from server.memory.app import scan_ceiling
from server.memory.app.retrieval.fact_rank import (
    NEIGHBOUR_WITHIN,
    _FactRankTerms,
    token_or_neighbour,
)
from server.memory.domain.search_sql import (
    identity_tests,
    names_key_sql,
    reads_whole_namespace,
)
from server.memory.domain.search_types import SearchQuery, _CHClient


def _main_leg_threads_sql(settings_obj: Any) -> str:
    """The thread pin on the main fact statement is a setting, written in the statement's own
    SETTINGS clause so it holds whoever sends the statement. 0 = no pin (the threads follow
    the marks): under the codes plan (quantized shortlist, lazy join over many parts)
    `max_threads = 4` cost server time for identical rows."""
    pin = int(settings_obj.memory_search_scan_max_threads or 0)
    return f"max_threads = {pin},\n            " if pin > 0 else ""


def _fact_distance_expr(key_axis: bool) -> str:
    """Phase 6's vector fragment: the `distance` expression over the statement's
    `value_distance`, on the key axis (`resolve_key_axis`) or off it."""
    # Key-embedding axis. Referencing `memory_key_embedding`
    # at all makes ClickHouse read the whole bf16 column for every candidate
    # row — the eager IF cannot skip it, and lazy materialization does not
    # defer a column the ORDER BY's SELECT list computes on. Off, `distance`
    # is the bare value distance and the column is never named in the query.
    if not key_axis:
        return "value_distance"
    return (
        "least(value_distance, cosineDistance("
        "if(e.memory_key_embedding_dim = length(query_vector)"
        " AND length(e.memory_key_embedding) = length(query_vector),"
        " e.memory_key_embedding, e.embedding), query_vector))"
    )


def _neighbours_from_codes(q: SearchQuery, codes: bool, settings_obj: Any) -> bool:
    """Whether bm25_hybrid's fact read asks its neighbour test of the nearest rows
    (`_nearest_within_sql`): a search of today's rows that reads its namespace whole, on a
    read that is codes first (`codes`: the statement carries the codes settings; the column
    carries codes, the last reading of the table found no patch part), in a namespace whose
    kept count is past `memory_search_bm25_codes_min_rows`. Under that size the two reads
    cost more time than the one exact read. The count comes last, so a search that fails an
    earlier test starts none."""
    if not codes or q.as_of_set is not None or not reads_whole_namespace(q):
        return False
    if codes_state.is_coded(patch_parts.TABLE, "embedding") is not True:
        return False
    if patch_parts.last_reading() != 0:
        return False
    return scan_ceiling.past_rows(
        q.org, q.namespace, int(settings_obj.memory_search_bm25_codes_min_rows)
    )


# A row's identity in `loom.memory_embeddings`: its sort key after `org`, of which the table
# keeps the highest version.
_ROW_IDENTITY = (
    "e.namespace, e.agent, e.user_id, e.session_id, e.scope, e.embedding_model, e.memory_key"
)


def head_test_sql(tests: list[str]) -> str:
    """The WHERE test that keeps each identity's highest version among the rows `tests`
    select: the row FINAL would keep. They test identity columns alone, the same for every
    version, so the set holds each identity's whole history. A statement that uses it sends
    `enable_shared_storage_snapshot_in_query = 1`, so the set and the read see the same
    parts, and `use_query_condition_cache = 0` (tests/analyzer/test_corpus.py checks both).
    Rows that tie on the highest version all pass, and the leg keeps the better ranked hit
    of the row (`search._merge_leg_hits`). How this differs from FINAL:
    docs/architecture/clickhouse.md, "The fact leg's head test"."""
    return f"""(sipHash128({_ROW_IDENTITY}), e.version) IN (
            SELECT sipHash128({_ROW_IDENTITY}) AS identity_hash, max(e.version)
            FROM loom.memory_embeddings AS e
            PREWHERE {" AND ".join(tests)}
            GROUP BY identity_hash)"""


def _nearest_within_sql(prewhere: list[str], where: list[str]) -> str:
    """bm25_hybrid's neighbour test, asked of the nearest rows: the row is within 0.6 of
    the query and among the `internal_limit` rows of the scope nearest to it. `prewhere`
    and `where` are the fact read's own, with its head test (`head_test_sql`), without the
    predicate; they fix the org, the namespace, the scope and the model, so the four columns
    name one row.

    It keeps the rows the read returns. A row within 0.6 is among the read's LIMIT rows
    only when fewer than LIMIT rows that pass the predicate are nearer; every row nearer
    than it is within 0.6 too, and passes; so it is one of the scope's nearest LIMIT rows.
    The inner read sorts every row of the scope by the bare distance and nothing else,
    which is the read the codes serve, and the outer read tests no distance. The inner
    read names the outer statement's `query_vector`, so the vector is bound once."""
    return f"""(e.agent, e.user_id, e.session_id, e.memory_key) IN (
            SELECT agent, user_id, session_id, memory_key
            FROM (
                SELECT
                    e.agent AS agent,
                    e.user_id AS user_id,
                    e.session_id AS session_id,
                    e.memory_key AS memory_key,
                    cosineDistance(e.embedding, query_vector) AS value_distance
                FROM loom.memory_embeddings AS e
                PREWHERE {" AND ".join(prewhere)}
                WHERE {" AND ".join(where)}
                ORDER BY value_distance ASC
                LIMIT {{internal_limit:UInt32}}
            )
            WHERE {NEIGHBOUR_WITHIN})"""


# The modes whose fact leg orders by the bare value distance (`fact_order`).
VECTOR_MODES = ("semantic", "hybrid", "bm25_hybrid", "rrf")


def fact_order(q: SearchQuery) -> str:
    """The fact leg's ORDER BY. The codes-first read applies only when ORDER BY is a BARE
    cosineDistance(col, ref). The `least(value_dist, key_dist)` composite that `distance`
    aliases does NOT qualify (full sort). So vector modes ORDER BY a bare value_distance
    alias and keep `distance` in the SELECT for scoring. The shortlist then sees only the
    value-embedding axis; the 4× over-fetch partially covers the key-embedding gap. A
    keyed read, the rows of the keys a graph proposed, orders the same way, so the page
    of a namespace does not move with its method. Lexical keeps composite ordering
    (token WHERE filter)."""
    if q.search_mode in VECTOR_MODES:
        return "ORDER BY value_distance ASC"
    return "ORDER BY rank_score DESC, distance ASC, e.memory_key ASC"


def fact_columns(t: _FactRankTerms, key_axis: bool) -> str:
    """The fact leg's select list over `e`, a `loom.memory_embeddings` row, with the rank
    terms `t`, on the key axis or off it."""
    return f"""            e.memory_key       AS memory_key,
            e.memory_type      AS memory_type,
            e.content_excerpt  AS content_excerpt,
            e.status           AS status,
            e.version          AS version,
            -- The content hash, for the read receipt of a hit this leg ranks.
            e.content_sha256   AS content_sha256,
            -- ClickHouse copies the vector for every placeholder: bind it once.
            cosineDistance(e.embedding, {{q:Array(Float32)}} AS query_vector) AS value_distance,
            -- Multi-vector axis: min(value_dist, key_dist). CH's IF is eager,
            -- so we can't gate cosineDistance on key-dim; the inner IF falls
            -- back to the value embedding on dim mismatch, making `least` a
            -- no-op for rows without a key embedding.
            {_fact_distance_expr(key_axis)} AS distance,
            ({t.entity_boost_expr}) AS entity_boost_sql,
            ({t.lexical_score_expr}) AS lexical_sql,
            -- Decomposition of the user-derived terms, so a
            -- caller can see what personalization added to each hit.
            ({t.preference_boost_expr}) AS preference_boost_sql,
            ({t.reinforcement_boost_expr}) AS reinforcement_sql,
            ({t.tag_boost_expr}) AS tag_boost_sql,
            ({t.category_boost_expr}) AS category_boost_sql,
            ({t.prior_group_select}) AS prior_group_sql,
            {t.rank_score_expr} AS rank_score,
            toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
            e.temporal_confidence AS temporal_confidence,
            toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
            toString(coalesce(e.created_at, toDateTime(0))) AS created_at,
            e.entities AS entities,
            ifNull(e.source_resource_id, '') AS source_resource_id,
            e.source_class AS source_class,
            e.verified AS verified,
            e.session_id AS session_id,
            e.tags AS tags,
            -- The folded reinforcement lives in a side table
            -- keyed on (agent, user_id, memory_key); the fact leg reads it
            -- after this fetch for its candidates and re-scores from the
            -- write-time base carried here.
            e.agent AS agent,
            e.user_id AS user_id,
            -- Where the row is stored, a derived shadow for a labelled row (`row_namespace`).
            e.namespace AS namespace,
            e.reinforcement_count AS reinforcement_base,
            e.last_reinforced_at AS last_reinforced_base"""


# The keys of a keyed fact statement: (agent, user_id, session_id, memory_key) each.
_FACT_KEYS = "{fact_keys:Array(Tuple(String, String, String, String))}"


def candidate_params(candidates: Sequence[tuple[str, str, str, str]]) -> dict[str, Any]:
    """The parameters of a keyed fact statement's keys, bound to that statement alone:
    no other statement of the search sends the array."""
    return {"fact_keys": list(candidates)}


def fact_limit(q: SearchQuery) -> int:
    """The rows the fact statement returns: 4x top_k, at least 60, so weak semantic
    candidates can rerank up on lexical and entity signals; the page is cut to top_k
    after the statement returns."""
    return max(int(q.top_k) * 4, 60)


async def _fact_leg_sql(
    q: SearchQuery,
    ch: _CHClient,
    where: list[str],
    params: dict[str, Any],
    t: _FactRankTerms,
    key_axis: bool,
    *,
    keyed: bool = False,
) -> str:
    """Phase 6 of `vector_search`: the fact leg's statement, on the key axis or off it.
    Binds `internal_limit` into `params`. Unless `keyed` it scans the scope. `keyed`, it
    ranks the rows of the keys (agent, user_id, session_id, memory_key) a graph proposed
    alone, exactly, in the scan's order: few rows, so no codes. Those keys are the
    statement's own parameters (`candidate_params`), which its reader binds."""
    internal_limit = fact_limit(q)
    params["internal_limit"] = internal_limit

    order_clause = fact_order(q)

    # The head set filters by this PREWHERE and the read's identity tests, so both stay on
    # identity columns (`head_test_sql`); row-state tests stay in the WHERE.
    prewhere_keys = {"e.org = {org:String}", "e.scope = {scope:String}"}
    prewhere_clauses = [w for w in where if w in prewhere_keys]
    prewhere_clauses.insert(1, names_key_sql(q, params))
    if keyed:
        # Identity columns too, so the keys narrow the read and its head set to their rows.
        prewhere_clauses.append(f"(e.agent, e.user_id, e.session_id, e.memory_key) IN {_FACT_KEYS}")
    identity_terms = identity_tests(q)
    identity = [w for w in where if w in identity_terms]
    rest_clauses = [head_test_sql(prewhere_clauses + identity)]
    rest_clauses += [w for w in where if w not in prewhere_keys]

    from server.settings import settings as _vs_settings

    # use_query_cache is deliberately NOT set — it breaks write-then-read.
    # The codes-first read on the main leg. The codes pass is
    # lazy materialization and ClickHouse skips the lazy step while the table
    # carries a patch part, so with patch parts present the
    # flag reads MORE than the plain scan (304 vs 177 ms on a large tenant).
    # `fact_codes_first` says yes unless the memory class's default method is `exact`,
    # and only while the 60 s probe of system.parts read zero patch parts; the shortlist
    # is then LIMIT x `vector_codes_first_multiplier_memory`.
    # Off, the statement is an exact scan whose fragment carries only the
    # concurrent-read threshold. No table has a vector index; the identity PREWHERE
    # keeps the read to the tenant's granules, and ClickHouse sorts their distances
    # exactly.
    codes = not keyed and codes_first_applies(
        quantized=await fact_codes_first(ch, settings_obj=_vs_settings),
        table="loom.memory_embeddings",
    )
    codes_sql = vector_search_settings(
        limit=internal_limit, quantized=codes, table="loom.memory_embeddings"
    )
    # bm25_hybrid's predicate tests a distance. In the WHERE that is the exact distance of
    # every row of the scope, so the read takes nothing from the codes: the vector column
    # whole. Where `_neighbours_from_codes` says so, the test is asked of the nearest rows
    # instead (`_nearest_within_sql`): two reads the codes serve, for the rows of the one.
    neighbour = token_or_neighbour(unspaced=t.unspaced_hit)
    if neighbour in rest_clauses and _neighbours_from_codes(q, codes, _vs_settings):
        scope_clauses = [w for w in rest_clauses if w != neighbour]
        rest_clauses[rest_clauses.index(neighbour)] = token_or_neighbour(
            _nearest_within_sql(prewhere_clauses, scope_clauses), unspaced=t.unspaced_hit
        )

    select_from = f"""
        SELECT
{fact_columns(t, key_axis)}
        FROM loom.memory_embeddings AS e
        PREWHERE {" AND ".join(prewhere_clauses)}
        WHERE {" AND ".join(rest_clauses)}
    """
    settings_head = f"{codes_sql}," if codes_sql else "SETTINGS"
    main_threads_sql = _main_leg_threads_sql(_vs_settings)
    # The primary key finds the granule of each key a graph proposed, which holds the key:
    # the key's ngram index drops none of them, at the cost of its own pass over them.
    keyed_sql = "ignore_data_skipping_indices = 'memory_key_ngram',\n            " if keyed else ""
    sql = f"""{select_from}
        {order_clause}
        LIMIT {{internal_limit:UInt32}}
        {settings_head}
            {main_threads_sql}{keyed_sql}-- A text index on content_excerpt_lc, if one is declared, fires on
            -- hasAnyTokens with no per-query setting. Its direct-read shortcut returned an
            -- empty block without the PREWHERE columns for some token sets (code 10,
            -- retry.py); it stays off until a read shows it correct.
            query_plan_direct_read_from_text_index = 0,
            -- The head test's set and the read take one snapshot of the table's parts, so a
            -- revision written meanwhile is in both or in neither. The default, sent so a
            -- profile cannot turn it off.
            enable_shared_storage_snapshot_in_query = 1,
            -- The cache skips granules by part name, and the filter holds sets that
            -- subqueries build (the head test among them), whose rows change while the
            -- parts do not.
            use_query_condition_cache = 0,
            use_statistics_cache = 1,
            allow_statistics_optimize = 1,
            query_plan_join_swap_table = 'auto',
            optimize_read_in_order = 1
    """
    return sql
