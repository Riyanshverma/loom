"""The statements of memory.search's lexical pool over `loom.memory_embeddings`: the
ranking of the rows that hold a query word, the rows at a page's keys, and the nearest
rows of the score at the page's cut.

The word match reads the text indexes on the lowercase, stem and lemma excerpt columns
(`content_excerpt_text`, `content_excerpt_stem_text`, `content_excerpt_lemma_text`),
which yield candidates only: the caller's `where` (`search_sql._build_where`) decides
each row. A word found inside a run of a script written without spaces is no index
token, so it matches as a substring of the lowercase excerpt (`search_sql.UNSPACED_HIT`),
which no index serves. The ranking reads no vector. The rows above the cut's score are
read at their keys, so their distances cost no more than the page; every row at the
cut's score is ranked by distance, codes first where the codes apply, and rows at equal
distances by key. A word most rows hold puts every ranked row at the cut, and then that
read ranks every row that holds it.

Under FINAL the skip indexes are read in exact mode, which keeps every granule that
holds a newer version of a kept row, so an older version that held a word never shows
through. The text index's direct read stays off: under FINAL it hands back an empty
block (`server.memory.app.retrieval.retry`).
"""

from __future__ import annotations

from typing import Any

from server.core.vectors.search_settings import codes_first_applies, vector_search_settings
from server.memory.domain.search_sql import UNSPACED_HIT
from server.memory.domain.search_types import _CHClient
from server.memory.store.rows import KeyInNamespace

# Every pool statement carries these.
POOL_SETTINGS = (
    "query_plan_direct_read_from_text_index = 0, "
    "use_skip_indexes_if_final = 1, "
    "use_skip_indexes_if_final_exact_mode = 1"
)
TOKEN_MATCH = (
    "(hasAnyTokens(e.content_excerpt_lc, {tokens:Array(String)}) "
    "OR hasAnyTokens(e.content_excerpt_stem, {stem_tokens:Array(String)}) "
    "OR hasAnyTokens(e.content_excerpt_lemma, {lemma_tokens:Array(String)}))"
)


def token_match(params: dict[str, Any]) -> str:
    """The pool's word match: `TOKEN_MATCH`, or with `UNSPACED_HIT` when `params` binds
    the query's words of scripts written without spaces (`search_sql.bind_unspaced`)."""
    return f"({TOKEN_MATCH} OR {UNSPACED_HIT})" if "unspaced_tokens" in params else TOKEN_MATCH


# How many of the query's words the lowercase excerpt holds, stop words included
# (`words`); the match leaves them out (`tokens`).
LEX_SCORE = (
    "arraySum(arrayMap(t -> if(positionCaseInsensitive(e.content_excerpt_lc, t) > 0, 1.0, 0.0), "
    "{words:Array(String)}))"
)
# The rows at the given keys (`KeyInNamespace`); the pool's `where` fixes the org and namespace.
_KEY_IN = (
    "(e.agent, e.user_id, e.session_id, e.memory_key)"
    " IN {keys:Array(Tuple(String, String, String, String))}"
)
# The order of rows equal on score and distance; `row_order` is the same in Python.
_KEY_ORDER = "e.memory_key ASC, e.agent, e.user_id, e.session_id"
# Rows past its places a codes-first read of the cut takes: that read returns equal
# distances in no order, so the rows at the last place are chosen by key from these.
_CUT_SPARE = 10
_ROW_COLUMNS = f"""
            e.memory_key       AS memory_key,
            e.memory_type      AS memory_type,
            e.content_excerpt  AS content_excerpt,
            e.status           AS status,
            e.version          AS version,
            e.content_sha256   AS content_sha256,
            cosineDistance(e.embedding, {{q:Array(Float32)}}) AS distance,
            {LEX_SCORE} AS lex_score,
            toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
            e.temporal_confidence AS temporal_confidence,
            toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
            ifNull(e.source_resource_id, '') AS source_resource_id,
            e.source_class AS source_class,
            e.verified AS verified,
            e.agent AS agent,
            e.user_id AS user_id,
            e.session_id AS session_id,
            e.namespace AS namespace,
            e.tags AS tags"""


def row_order(r: dict[str, Any]) -> tuple[float, str, str, str, str]:
    """A pool row's sort key at one score: its distance, then `_KEY_ORDER`."""
    return (float(r["distance"]), r["memory_key"], r["agent"], r["user_id"], r["session_id"])


async def ranked(
    ch: _CHClient, where: list[str], params: dict[str, Any], *, limit: int
) -> list[dict[str, Any]]:
    """The first `limit` rows under `where` that hold a query word, by how many of the
    words they hold, then by key: each row's key and `lex_score`. It reads no vector and
    not `content_excerpt`, and the query's vector is not sent with it."""
    return await ch.query_all(
        f"""
        SELECT e.agent AS agent, e.user_id AS user_id, e.session_id AS session_id,
               e.memory_key AS memory_key, {LEX_SCORE} AS lex_score
        FROM loom.memory_embeddings AS e FINAL
        WHERE {" AND ".join([*where, token_match(params)])}
        ORDER BY lex_score DESC, {_KEY_ORDER}
        LIMIT {{limit:UInt32}}
        SETTINGS {POOL_SETTINGS}
        """,
        params={**{k: v for k, v in params.items() if k != "q"}, "limit": int(limit)},
    )


async def rows_at(
    ch: _CHClient, where: list[str], params: dict[str, Any], keys: list[KeyInNamespace]
) -> list[dict[str, Any]]:
    """The rows at `keys` under `where` that still hold a query word, each with its
    distance and `lex_score`, in no order. `where` fixes the scope and the model, so
    under FINAL each key has one row and a LIMIT of the keys' count drops none."""
    return await ch.query_all(
        f"""
        SELECT {_ROW_COLUMNS}
        FROM loom.memory_embeddings AS e FINAL
        WHERE {" AND ".join([*where, token_match(params), _KEY_IN])}
        LIMIT {{limit:UInt32}}
        SETTINGS {POOL_SETTINGS}
        """,
        params={**params, "keys": keys, "limit": len(keys)},
    )


async def level_nearest(
    ch: _CHClient, where: list[str], params: dict[str, Any], *, level: float, places: int
) -> list[dict[str, Any]]:
    """The `places` nearest rows under `where` that hold exactly `level` of the query's
    words, the rows at the page's cut, by distance and then by key. Codes first, that
    order is exact while the rows at that score are no more than the read's short list;
    the statement orders by distance alone, the one order that read serves, and reads
    `_CUT_SPARE` rows more, which are sorted here."""
    codes = codes_first_applies(table="loom.memory_embeddings")
    if codes:
        order, limit = "distance ASC", places + _CUT_SPARE
    else:
        order, limit = f"distance ASC, {_KEY_ORDER}", places
    vector = vector_search_settings(limit=limit, quantized=codes, table="loom.memory_embeddings")
    settings_head = f"{vector}," if vector else "SETTINGS"
    rows = await ch.query_all(
        f"""
        SELECT {_ROW_COLUMNS}
        FROM loom.memory_embeddings AS e FINAL
        WHERE {" AND ".join([*where, token_match(params), f"{LEX_SCORE} = {{level:Float64}}"])}
        ORDER BY {order}
        LIMIT {{limit:UInt32}}
        {settings_head} {POOL_SETTINGS}
        """,
        params={**params, "level": float(level), "limit": limit},
    )
    rows.sort(key=row_order)
    return rows[:places]
