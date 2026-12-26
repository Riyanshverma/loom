"""The statements that look for a query's words of scripts written without spaces as
substrings of a row (`bm25.holds_any_sql`) take any number of them: `multiSearchAny`
refuses more than 255 needles, and a Chinese paragraph sent as a query holds more distinct
words than that. Each statement is sent 300 words on clickhouse-local over the production
table definitions: the knowledge text ranking's guard, the date-ordered read's text term
and memory's lexical and `bm25_hybrid` predicates. The knowledge terms that match such a
word among a chunk's words, `match: "all"`, a Latin word written against such text
among them, and the guard of a query that also holds a Latin word, run there too."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core import bm25
from server.core.vectors.index import state as index_state
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import lexical_leg
from server.knowledge.domain.search_match import joined_tokens
from server.knowledge.store import lexical, source_candidates
from server.memory.app.retrieval.fact_rank import token_or_neighbour
from server.memory.domain.search_sql import UNSPACED_HIT
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import ddl_less_vector_codec, run
from tests.unit.test_lexical_postings_rank import _chunk, _db, _q

pytestmark = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)

SENTENCE = "他补充道，这项研究将在明年发表。"
# 299 words of two ideographs that occur in no row, then a word the sentence holds
# inside a longer run, so only the last one finds it.
WORDS = [chr(0x4E00 + i) + chr(0x6000 + i) for i in range(299)] + ["研究"]


@pytest.fixture(autouse=True)
def _a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    index_state.reset_cache()
    knowledge_bm25.reset_cache()
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)


def test_the_words_are_three_hundred_words_of_a_script_written_without_spaces() -> None:
    assert len(set(WORDS)) == 300 and bm25.unspaced(WORDS) == WORDS
    assert "研究" in bm25.words(SENTENCE)
    assert all(word not in SENTENCE for word in WORDS[:-1])


async def test_the_knowledge_text_ranking_takes_three_hundred_words(tmp_path: Path) -> None:
    """Fails when the text ranking's token guard refuses the query or drops the chunk
    that holds the last word."""
    ch = _db(tmp_path, after=[_chunk("u/zh", SENTENCE), _chunk("u/en", "deploy rollback")])
    page = await lexical_leg._text_page(_q(WORDS, top_k=10), ch)
    assert [h.source_uri for h in page.hits] == ["u/zh"]


def _kept(texts: dict[str, str], sql: str, params: dict[str, object]) -> list[str]:
    """The addresses `sql` returns over one chunk of each of `texts` by its address."""
    insert = (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "embedding_model, embedding_dim, doc_version) VALUES "
        + ", ".join(
            f"('o', 'n', '{uri}', 0, '{text}', '', 'm', 4, 7)" for uri, text in texts.items()
        )
    )
    rows = run([ddl_less_vector_codec("chunks"), insert], sql, params)
    return sorted(row["source_uri"] for row in rows)


def _dated(tokens: list[str], texts: dict[str, str]) -> list[str]:
    """The addresses the date-ordered read returns for `tokens`, one chunk of each of
    `texts` by its address."""
    sql, params = source_candidates.recent_statement(
        ["org = {org:String}"], {"org": "o", "toks": tokens}, page_k=10
    )
    return _kept(texts, sql, params)


def _every(query: str, texts: dict[str, str]) -> list[str]:
    """The addresses `match: "all"` keeps for `query`, one chunk of each of `texts` by
    its address."""
    words = knowledge_bm25.tokenize(query)
    terms, params = lexical.every_token(words, joined_tokens(query, words))
    return _kept(texts, f"SELECT source_uri FROM loom.chunks WHERE {' AND '.join(terms)}", params)


def test_the_date_ordered_read_takes_three_hundred_words() -> None:
    """Fails when the date-ordered read's text term refuses the query or drops the chunk
    that holds the last word among its words."""
    assert _dated(WORDS, {"u/zh": SENTENCE, "u/en": "deploy rollback"}) == ["u/zh"]


def test_the_date_ordered_read_matches_a_word_as_the_ranked_leg_does() -> None:
    """Fails when the date-ordered read keeps a chunk that holds a query word only inside
    a longer word (`研究` inside `研究生`), which the ranked leg and `match: "all"` leave
    out: the two orders would select other chunks for one query."""
    assert "研究" not in bm25.words("他是一名研究生。")
    texts = {"u/student": "他是一名研究生。", "u/study": SENTENCE}
    assert _dated(["研究"], texts) == ["u/study"]


def test_match_all_keeps_a_chunk_whose_words_hold_the_word() -> None:
    """Fails when the `match: "all"` term of a word written without spaces keeps a chunk
    that holds it only inside a longer word (`研究` inside `研究生`), or drops the chunk
    whose words hold it, which no text index token stands for; a Latin word beside it
    keeps its index term."""
    texts = {"u/study": SENTENCE, "u/student": "他是一名研究生，明年毕业。", "u/en": "研究 deploy"}
    assert _every("研究 明年", texts) == ["u/study"]
    assert lexical.every_token(["deploy"])[0] == [
        "(hasAnyTokens(content_lc, {every0:Array(String)}) "
        "OR hasAnyTokens(context_lc, {every0:Array(String)}))"
    ]


def test_match_all_finds_a_latin_word_the_query_writes_against_such_text() -> None:
    """Fails when `match: "all"` looks a Latin word written against Chinese text up in
    the text indexes, which hold the chunk's whole run `使用clickhouse存储数据`, and so
    drops the chunk that holds the query as written."""
    assert joined_tokens("使用ClickHouse存储", ["使用", "clickhouse", "存储"]) == (
        "使用",
        "clickhouse",
        "存储",
    )
    texts = {"u/ch": "使用ClickHouse存储数据。", "u/redis": "使用Redis存储"}
    assert _every("使用ClickHouse存储", texts) == ["u/ch"]


async def test_the_text_ranking_guards_a_latin_word_and_an_unspaced_one(tmp_path: Path) -> None:
    """Fails when the guard of a query that holds both a Latin word and a word written
    without spaces drops the chunks that hold one of them: the Latin chunk through the
    text index, the Chinese one through the substring test."""
    where, _ = lexical.guarded([], {"toks": ["clickhouse", "研究"]})
    assert where == [f"({lexical._INDEXED} OR {lexical._held('utoks')})"]
    chunks = [
        _chunk("u/zh", SENTENCE),
        _chunk("u/en", "clickhouse stores rows"),
        _chunk("u/x", "lunch"),
    ]
    page = await lexical_leg._text_page(
        _q(["clickhouse", "研究"], top_k=10), _db(tmp_path, after=chunks)
    )
    assert sorted(h.source_uri for h in page.hits) == ["u/en", "u/zh"]


def test_the_memory_predicates_take_three_hundred_words() -> None:
    """Fails when the substring test of memory's lexical and `bm25_hybrid` predicates
    refuses the query or drops the row whose excerpt holds the last word."""
    insert = (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding_model, embedding_dim) "
        f"VALUES ('o', 'n', 'a', '-', '-', 'zh', 'semantic', 'shared', '{SENTENCE}', 'm', 4), "
        "('o', 'n', 'a', '-', '-', 'en', 'semantic', 'shared', 'deploy rollback', 'm', 4)"
    )
    setup = [ddl_less_vector_codec("memory_embeddings"), insert]
    params = {
        "unspaced_tokens": WORDS,
        "query_tokens": WORDS,
        "query_stem_tokens": WORDS,
        "query_lemma_tokens": WORDS,
    }
    for where in (UNSPACED_HIT, token_or_neighbour("0", unspaced=True)):
        rows = run(
            setup, f"SELECT e.memory_key FROM loom.memory_embeddings AS e WHERE {where}", params
        )
        assert [row["memory_key"] for row in rows] == ["zh"], where
