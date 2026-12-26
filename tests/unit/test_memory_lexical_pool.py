"""memory.search's lexical pool: a ranking over the text indexes that reads no vector,
the rows above the page's cut read at their keys, and the rows at the cut nearest first
(`server/memory/store/lexical_pool.py`). The clickhouse-local cases run the statements
against the real `loom.memory_embeddings`, with and without its text indexes, and
compare the page with the single statement the pool replaces."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.memory.app.retrieval.side_legs import _lexical_recall_fallback
from server.memory.domain.search_sql import _build_where
from server.memory.store import lexical_pool
from server.memory.store.rows import key_in_namespace
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_memory_search_service import _q

_INDEXES = ("content_excerpt_text", "content_excerpt_stem_text", "content_excerpt_lemma_text")


def _ranked_row(key: str, score: float) -> dict[str, Any]:
    return {
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "lex_score": score,
    }


def _full_row(key: str, score: float, distance: float) -> dict[str, Any]:
    row = {"memory_type": "semantic", "content_excerpt": key, "distance": distance}
    return {**_ranked_row(key, score), **row}


class _PoolCH:
    """Answers each pool statement from its own rows and records what it was sent."""

    def __init__(
        self,
        ranked: list[dict[str, Any]],
        rows: list[dict[str, Any]] | None = None,
        cut: list[dict[str, Any]] | None = None,
    ) -> None:
        self.ranked, self.rows, self.cut = ranked, rows or [], cut or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((sql, dict(params or {})))
        if "{level:Float64}" in sql:
            return self.cut
        if "{keys:" in sql:
            keys = set(params["keys"]) if params else set()
            return [r for r in self.rows if key_in_namespace(r) in keys]
        return self.ranked

    def sent(self, marker: str) -> list[tuple[str, dict[str, Any]]]:
        return [(sql, p) for sql, p in self.calls if marker in sql]


async def _pool(ch: Any, query: str = "deploy window cache", limit: int = 5) -> list[Any]:
    return await _lexical_recall_fallback(ch, _q(query_text=query), limit=limit, max_distance=2.0)


@pytest.mark.asyncio
async def test_the_ranking_reads_no_vector_and_no_stored_excerpt() -> None:
    ch = _PoolCH([])
    assert await _pool(ch) == []
    ((sql, params),) = ch.calls
    assert lexical_pool.TOKEN_MATCH in sql and lexical_pool.LEX_SCORE in sql
    # The model and width filters stay; the vector, its query and the stored text do not.
    assert not re.search(r"\bembedding\b", sql) and "{q:" not in sql and "q" not in params
    assert not re.search(r"\bcontent_excerpt\b", sql)
    assert params["tokens"] == ["deploy", "window", "cache"] and params["limit"] == 5


@pytest.mark.asyncio
async def test_a_query_of_stop_words_sends_no_statement() -> None:
    ch = _PoolCH([_ranked_row("k", 1.0)])
    assert await _pool(ch, query="what is this about") == []
    assert ch.calls == []


@pytest.mark.asyncio
async def test_stop_words_leave_the_match_but_stay_in_the_score() -> None:
    """A row that holds only a stop word ("on") is no candidate, but the score still
    counts every word of the query the generic-word filter keeps, so a row's lexical
    share keeps the scale fusion weighs it at: two of the four words."""
    ch = _PoolCH([_ranked_row("k", 2.0)], [_full_row("k", 2.0, 0.5)])
    (hit,) = await _pool(ch, query="the deploy window on tuesday")
    _, params = ch.calls[0]
    assert params["tokens"] == ["deploy", "window", "tuesday"]
    assert params["words"] == ["deploy", "window", "on", "tuesday"]
    assert "{words:Array(String)}" in lexical_pool.LEX_SCORE
    assert "{words:" not in lexical_pool.TOKEN_MATCH and "{tokens:" not in lexical_pool.LEX_SCORE
    assert hit.score_components["lexical"] == pytest.approx(2 / 4)


@pytest.mark.asyncio
async def test_the_page_is_the_rows_above_the_cut_then_the_cut_nearest_first() -> None:
    ranked = [
        _ranked_row("a", 3.0),
        _ranked_row("b", 2.0),
        _ranked_row("c", 2.0),
        _ranked_row("d", 1.0),
        _ranked_row("e", 1.0),
    ]
    rows = [_full_row("c", 2.0, 0.1), _full_row("a", 3.0, 0.9), _full_row("b", 2.0, 0.4)]
    cut = [_full_row("x", 1.0, 0.05), _full_row("d", 1.0, 0.3)]
    ch = _PoolCH(ranked, rows, cut)
    hits = await _pool(ch)
    # Above the cut by score, then distance; the cut's places by distance alone, so a row
    # the ranking did not reach ("x") takes the place of one it did ("e").
    assert [h.memory_key for h in hits] == ["a", "c", "b", "x", "d"]
    ((keyed, at_keys),) = ch.sent("{keys:")
    assert sorted(at_keys["keys"]) == [("bot", "-", "-", k) for k in "abc"]
    # One row a key under FINAL: the keyed read's LIMIT is the keys' count.
    assert "LIMIT {limit:UInt32}" in keyed and at_keys["limit"] == 3
    ((_, at_cut),) = ch.sent("{level:Float64}")
    assert at_cut["level"] == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("codes", [True, False])
async def test_the_cut_takes_its_places_by_distance_then_key(
    monkeypatch: pytest.MonkeyPatch, codes: bool
) -> None:
    """Codes first, the read at the cut returns equal distances in no order, so it reads
    spare rows past its places and they are sorted by distance, then key: two rows at
    the last place's distance ("y", "z") give the place to the same one on every
    search. At full precision the statement orders by key and reads its places alone."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", codes)
    ranked = [_ranked_row("a", 2.0), _ranked_row("b", 1.0), _ranked_row("c", 1.0)]
    cut = [_full_row(k, 1.0, d) for k, d in (("z", 0.2), ("w", 0.3), ("y", 0.2), ("x", 0.1))]
    ch = _PoolCH(ranked, [_full_row("a", 2.0, 0.5)], cut)
    hits = await _pool(ch, limit=3)
    assert [h.memory_key for h in hits] == ["a", "x", "y"]
    ((_, at_cut),) = ch.sent("{level:Float64}")
    assert at_cut["limit"] == 2 + (lexical_pool._CUT_SPARE if codes else 0)


@pytest.mark.asyncio
async def test_every_pool_statement_carries_the_callers_scope() -> None:
    """A search pinned to one user: the ranking, the keyed read of the rows above the cut
    and the read at the cut each carry every term of `_build_where`, so none of them
    reads another user's row."""
    q = _q(query_text="deploy window cache", user_id="u-a")
    ranked = [_ranked_row("a", 2.0), _ranked_row("b", 1.0)]
    ch = _PoolCH(ranked, [_full_row("a", 2.0, 0.1)], [_full_row("b", 1.0, 0.2)])
    await _lexical_recall_fallback(ch, q, limit=2, max_distance=2.0)
    where, _ = _build_where(q)
    assert "e.user_id = {user_id:String}" in where
    assert len(ch.calls) == 3
    for sql, params in ch.calls:
        assert all(term in sql for term in where) and params["user_id"] == "u-a"


@pytest.mark.asyncio
async def test_a_short_ranking_reads_every_row_at_its_key_and_no_cut() -> None:
    ranked = [_ranked_row("a", 2.0), _ranked_row("b", 1.0), _ranked_row("c", 1.0)]
    rows = [_full_row("c", 1.0, 0.2), _full_row("b", 1.0, 0.2), _full_row("a", 2.0, 0.7)]
    ch = _PoolCH(ranked, rows)
    hits = await _pool(ch)
    assert [h.memory_key for h in hits] == ["a", "b", "c"]
    assert not ch.sent("{level:Float64}") and len(ch.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("codes", [True, False])
async def test_every_pool_statement_carries_the_pool_settings(
    monkeypatch: pytest.MonkeyPatch, codes: bool
) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", codes)
    ranked = [_ranked_row("a", 2.0), _ranked_row("b", 1.0)]
    ch = _PoolCH(ranked, [_full_row("a", 2.0, 0.1)], [_full_row("b", 1.0, 0.2)])
    await _pool(ch, limit=2)
    assert len(ch.calls) == 3
    for sql, _ in ch.calls:
        assert sql.count("SETTINGS") == 1 and lexical_pool.POOL_SETTINGS in sql
        # No statement names an index, so each runs on a table without them.
        assert not any(name in sql for name in _INDEXES)
    ((cut, _),) = ch.sent("{level:Float64}")
    assert ("vector_search_use_quantized_codes = 1" in cut) is codes
    # Codes first, the order is the bare distance that read serves, and the rows it
    # returns are sorted by key; at full precision the statement orders by key.
    ties = "" if codes else ", e.memory_key ASC, e.agent, e.user_id, e.session_id"
    assert f"ORDER BY distance ASC{ties}\n" in cut


# -- on clickhouse-local -------------------------------------------------------------

_DIM = 3072
_QUERY = [1.0] + [0.0] * (_DIM - 1)


def _row(key: str, text: str, angle: int) -> str:
    """A row whose vector is at `angle` hundredths of a radian from the query's: a larger
    angle is farther."""
    vector = f"arrayResize([cos({angle} / 100), sin({angle} / 100)], {_DIM}, 0)"
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version) VALUES ('acme', 'ns', 'bot', 'u', '-',"
        f" '{key}', 'semantic', 'private', '{text}', {vector}, {vector},"
        f" 'text-embedding-3-small', {_DIM}, 1)"
    )


_ROWS = [
    _row("deploy_days", "deploy window opens tuesday and the cache warms", 50),
    _row("deploy_freeze", "deploy freeze before the release window", 10),
    _row("cache_ttl", "cache entries expire after an hour", 30),
    _row("window_size", "the window is ten minutes", 70),
    _row("deploy_owner", "the deploy owner is on call", 20),
    _row("cache_size", "cache holds four gigabytes", 40),
    _row("lunch", "lunch is at noon", 5),
    _row("stop_words_only", "what is the plan", 60),
]

# The single statement the pool replaces, as it read the same rows.
_REFERENCE = f"""
    SELECT e.memory_key AS memory_key, {lexical_pool.LEX_SCORE} AS lex_score,
           cosineDistance(e.embedding, {{q:Array(Float32)}}) AS distance
    FROM loom.memory_embeddings AS e FINAL
    WHERE {{where}} AND {lexical_pool.TOKEN_MATCH}
    ORDER BY lex_score DESC, distance ASC, e.memory_key ASC
    LIMIT {{limit:UInt32}}
    SETTINGS query_plan_direct_read_from_text_index = 0
"""


def _without_text_indexes(table: str) -> str:
    kept = [ln for ln in table.splitlines() if not any(f"INDEX {n} " in ln for n in _INDEXES)]
    return "\n".join(kept).replace(",\n)\nENGINE", "\n)\nENGINE")


class _Recording(LocalCH):
    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "no_index"])
async def test_the_page_equals_the_single_statements_on_clickhouse_local(indexed: bool) -> None:
    table = ddl("memory_embeddings")
    assert all(f"INDEX {n} " in table for n in _INDEXES)
    if not indexed:
        table = _without_text_indexes(table)
        assert not any(n in table for n in _INDEXES)
    ch = _Recording("SET enable_quantized_codec = 1", table, *_ROWS)
    q = _q(
        org="acme", query_vec=_QUERY, user_id="u", agent="bot", query_text="the deploy window cache"
    )
    hits = await _lexical_recall_fallback(ch, q, limit=4, max_distance=2.0)
    # The ranking, the rows above the cut and the rows at it.
    assert len(ch.sent) == 3
    # The rows that hold more words lead; the cut at one word takes its two nearest rows,
    # and a row that holds only a stop word ("the") is no candidate.
    keys = ["deploy_days", "deploy_freeze", "deploy_owner", "cache_ttl"]
    assert [h.memory_key for h in hits] == keys

    where, _ = _build_where(q)
    params = {**ch.sent[0][1], "q": _QUERY}
    reference = await ch.query_all(_REFERENCE.replace("{where}", " AND ".join(where)), params)
    assert [r["memory_key"] for r in reference] == keys


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_word_inside_a_run_written_without_spaces_is_a_candidate() -> None:
    """Fails when the pool finds a row only through the text indexes, which hold the run
    `他补充道，这项研究将在明年发表。` whole: `研究` is then no candidate, and in semantic mode,
    where the pool is memory.search's only keyword leg, no keyword finds the row. The
    query's run is its words, so the score counts each of them, and a Latin word of the
    query still matches through the indexes."""
    rows = [
        _row("study", "他补充道，这项研究将在明年发表。", 50),
        _row("lunch", "午饭在中午。", 5),
        _row("deploy_days", "deploy window opens tuesday", 10),
    ]
    ch = _Recording("SET enable_quantized_codec = 1", ddl("memory_embeddings"), *rows)
    q = _q(org="acme", query_vec=_QUERY, user_id="u", agent="bot", query_text="这项研究 deploy")
    hits = await _lexical_recall_fallback(ch, q, limit=5, max_distance=2.0)
    ranking, params = ch.sent[0]
    assert lexical_pool.token_match(params) in ranking
    assert params["words"] == ["deploy", "这项", "研究"]
    assert params["unspaced_tokens"] == ["这项", "研究"]
    lexical = {h.memory_key: h.score_components["lexical"] for h in hits}
    assert lexical == {"study": pytest.approx(2 / 3), "deploy_days": pytest.approx(1 / 3)}
