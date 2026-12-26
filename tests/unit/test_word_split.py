"""The word split of keyword search (`server.core.bm25`): a run `splitByNonAlpha` keeps is
one word, except a run that holds a character of a script written without spaces, which
ICU's dictionaries split into words. The query side (icu4py) and the write side
(ClickHouse's `icu` tokenizer in `words_sql`) must split every text alike, or a query word
is no term the views counted; the SQL side runs on clickhouse-local."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from server.core import bm25
from server.memory.app.retrieval.lexical import _lexical_score_expr, non_ascii_words
from server.memory.domain.search_types import SearchQuery
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, ddl, ddl_less_vector_codec, run

FIXTURE = Path(__file__).parent / "fixtures" / "unspaced_sentences.json"
SENTENCES = [row["text"] for rows in json.loads(FIXTURE.read_text()).values() for row in rows]

# Text of scripts written with spaces, which the split leaves as `splitByNonAlpha` splits
# it: Latin, Cyrillic, Greek and Korean, digits inside a token, `~`, non-ASCII punctuation.
SPACED = [
    "Deploy the s3bucket on k8s, then roll back: x~y snake_case naïve café данные Ω",
    "deploy—rollback 2024-01-02 ~ 회의는 내일 서울에서 열립니다",
]
# Text it splits further: Lao, Khmer and Myanmar; kana, an ideograph beyond the Basic
# Multilingual Plane and the small Katakana extension; fullwidth and halfwidth forms; Latin
# words written against a run with no space; symbols inside a run.
UNSPACED = [
    "ສະບາຍດີ ພວກເຮົາໄປຕະຫຼາດ",
    "ខ្ញុំចង់ទៅផ្សារ",
    "မင်္ဂလာပါ ကျွန်တော်ဈေးသွားမယ်",
    "𠮷野家で牛丼を食べた。カタカナㇰㇱ",
    "ＡＢＣ１２３ｶﾀｶﾅを使う",
    "使用ClickHouse存储数据，v2.3版本发布了",
    "価格は¥1,000（税込）です★☆",
]
TEXTS = [*SENTENCES, *SPACED, *UNSPACED, ""]
_RUN_SPLIT = re.compile("[" + re.escape("".join(sorted(bm25.SEPARATORS))) + "]+")


def _runs(text: str) -> list[str]:
    """`splitByNonAlpha`'s runs of `text`."""
    return [run for run in _RUN_SPLIT.split(text) if run]


def test_a_run_of_a_spaced_script_is_one_word() -> None:
    """Fails when the split changes text that holds no character of a script written
    without spaces, so a term the views wrote before the split would change; or when the
    session plane's split (`run_tokens`) is not `splitByNonAlpha`'s."""
    for text in SPACED:
        assert bm25.words(text) == _runs(text)
    assert bm25.run_tokens("Deploy x~y deploy—rollback, DEPLOY", min_len=3) == [
        "deploy",
        "x~y",
        "deploy—rollback",
    ]
    assert bm25.run_tokens("这项研究，明年", min_len=3) == ["这项研究，明年"]


def test_a_run_of_an_unspaced_script_is_split_into_its_words() -> None:
    """Fails when a run of Chinese, Japanese, Thai, Lao, Khmer or Myanmar text stays one
    word, when a Latin word written against one is not a word of its own, or when the
    punctuation or a symbol inside a run is kept as a word."""
    assert bm25.words("他补充道，这项研究将在明年发表。") == [
        *("他", "补充", "道", "这项", "研究", "将", "在", "明年", "发表"),
    ]
    assert {"東京", "会議"} <= set(bm25.words("東京で会議が開かれました。"))
    assert bm25.words("วันนี้อากาศดีมาก") == ["วัน", "นี้", "อากาศ", "ดี", "มาก"]
    for text in UNSPACED:
        assert len(bm25.words(text)) > len(_runs(text)), text
    assert bm25.words("使用ClickHouse存储") == ["使用", "ClickHouse", "存储"]
    assert not {"，", "。", "★", "☆", "¥", "（", "）"} & set(bm25.words(" ".join(TEXTS)))


def test_a_word_s_span_is_counted_in_characters() -> None:
    """Fails when a span is counted in another unit than Python's characters (ICU
    counts UTF-16 units, two for a character beyond the Basic Multilingual Plane), so a
    word after such a character is cut at the wrong place, or when two spans overlap or
    come out of order. `test_the_sql_split_is_the_python_split` holds each span's text to
    the words ClickHouse finds."""
    for text in TEXTS:
        spans = list(bm25.word_spans(text))
        assert all(b <= c for (_, b), (c, _) in zip(spans, spans[1:], strict=False))
    assert list(bm25.word_spans("𠮷研究 x")) == [(0, 1), (1, 3), (4, 5)]


def test_the_scripts_written_without_spaces() -> None:
    """Fails when a character of a script written without spaces is not told apart, or
    when one of a spaced script is: Korean and Latin runs are split by `splitByNonAlpha`
    alone."""
    for text in ("研究", "かな", "カナ", "ไทย", "ລາວ", "ខ្មែរ", "မြန်မာ", "ＡＢＣ", "𠮷", "ㇰ"):
        assert bm25.has_unspaced(text), text
    for text in ("deploy", "회의", "данные", "naïve", "Ω", "—", "", "x~y"):
        assert not bm25.has_unspaced(text), text


def test_query_tokens_keep_a_word_of_three_bytes() -> None:
    """Fails when the query side drops a word of one ideograph (three bytes, as the
    views count `length`), or keeps a word the views drop; each query word once, in
    order."""
    assert bm25.query_tokens("研究 研究 在", min_len=3) == ["研究", "在"]
    assert bm25.query_tokens("会議ab", min_len=3) == ["会議"]
    assert bm25.query_tokens("ไปไหน", min_len=bm25.MIN_TERM_LEN) == bm25.words("ไปไหน")


def _score_tokens(query: str, mode: str) -> object:
    """The score tokens the memory lexical arm binds for `query` in `mode`."""
    params: dict[str, object] = {}
    q = SearchQuery(
        org="o",
        namespace="n",
        scope="shared",
        agent="a",
        embedding_model="m",
        query_vec=[0.1],
        top_k=5,
        query_text=query,
        search_mode=mode,
    )
    _lexical_score_expr(q, params)
    return params["score_tokens"]


def test_the_memory_lexical_arm_scores_the_words_of_an_unspaced_query() -> None:
    """Fails when the lexical, hybrid and rrf arm of memory search scores a Chinese,
    Japanese, Thai or Korean query as one string, which matches only an excerpt that
    holds the query whole: its score tokens are the query's words, as the views split
    them, after the lemmas of its words in ASCII letters. A Latin word written against
    such text is one of its words, since the lemmas find no word boundary there, and is
    scored once when the query also writes it apart. A word whose only non-ASCII
    characters are punctuation is left to the lemmas."""
    for mode in ("lexical", "hybrid", "rrf"):
        assert _score_tokens("Deploy 这项研究 明年", mode) == ["deploy", "这项", "研究", "明年"]
        assert _score_tokens("회의 서울", mode) == ["회의", "서울"], mode
        assert _score_tokens("使用ClickHouse存储", mode) == ["使用", "clickhouse", "存储"]
        assert _score_tokens("ClickHouse 使用ClickHouse", mode) == ["clickhouse", "使用"]
    assert _score_tokens("“rollback” deploy—plan café", "lexical") == [
        *("rollback", "deploy", "plan", "café"),
    ]
    assert non_ascii_words("deploy 東京で会議") == ["東京", "で", "会議"]
    assert non_ascii_words("deploy 使用ClickHouse存储") == ["使用", "clickhouse", "存储"]
    assert non_ascii_words("deploy rollback 회의 данные") == ["회의", "данные"]


@pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")
def test_the_sql_split_is_the_python_split() -> None:
    """Fails when the text of the spans `word_spans` finds, which `words` returns, is not
    the words `words_sql` finds in ClickHouse, a span cut at the wrong place included, or
    when `terms_sql` keeps other terms than `query_tokens`: a query word would then be no
    term the views counted, the ranked statement would count another number of words, and
    a snippet would centre elsewhere than on the word."""
    rows = run(
        [],
        f"SELECT x, {bm25.words_sql('x')} AS words, {bm25.terms_sql('x')} AS terms "
        "FROM (SELECT arrayJoin({texts:Array(String)}) AS x)",
        {"texts": TEXTS},
    )
    assert len(rows) == len(TEXTS)
    for row in rows:
        text = row["x"]
        assert row["words"] == [text[start:end] for start, end in bm25.word_spans(text)], text
        want = bm25.query_tokens(row["x"], min_len=bm25.MIN_TERM_LEN)
        assert sorted(row["terms"]) == sorted(want), row["x"]


@pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")
def test_the_sql_class_is_the_python_class() -> None:
    """Fails when the RE2 class `words_sql` gates on and the class `has_unspaced` tests
    differ at a block's edge: a run would be split on one side and not the other."""
    edges = {cp for lo, hi in bm25.UNSPACED_BLOCKS for cp in (lo - 1, lo, hi, hi + 1)}
    chars = [chr(cp) for cp in sorted(edges)]
    rows = run(
        [],
        f"SELECT x, match(x, '{bm25.UNSPACED_SQL}') AS held "
        "FROM (SELECT arrayJoin({chars:Array(String)}) AS x)",
        {"chars": chars},
    )
    assert {row["x"]: bool(row["held"]) for row in rows} == {
        ch: bm25.has_unspaced(ch) for ch in chars
    }


def _view_select(name: str) -> str:
    """The select of the view `loom.<name>` as the last migration leaves it."""
    schema = (ROOT / "schemas" / "schema.sql").read_text()
    found = re.search(
        rf"CREATE MATERIALIZED VIEW IF NOT EXISTS loom\.{name}\b.*?\nAS (SELECT.*?);", schema, re.S
    )
    assert found, name
    return found.group(1)


def _terms_by_namespace(setup: list[str], view: str) -> dict[str, list[str]]:
    """The terms the view's select writes for each namespace, sorted."""
    rows = run(
        setup,
        f"SELECT namespace, arraySort(groupArray(term)) AS terms FROM ({_view_select(view)}) "
        "WHERE term != '' GROUP BY namespace",
    )
    return {str(row["namespace"]): list(row["terms"]) for row in rows}


def _expected(texts: list[str]) -> dict[str, list[str]]:
    """The query side's terms of each text, by the namespace it is stored in."""
    return {
        f"n{i}": sorted(terms)
        for i, text in enumerate(texts)
        if (terms := bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN))
    }


@pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")
def test_each_term_view_writes_the_query_side_s_words() -> None:
    """Fails when the select of `memory_term_freq_refresh`, `chunk_term_freq_mv` or
    `chunk_context_term_freq_mv`, as the last migration leaves it, writes other terms for
    a text than `query_tokens` finds in it, or reads another column than its own: a query
    word would have no document frequency from that row. Each text is stored in a
    namespace of its own; a chunk's context is another text than its own. The postings'
    view is held to the ranked statement in `tests/unit/test_chunk_terms_view.py`."""
    hexed = [text.encode().hex() for text in TEXTS]
    memory = [
        ddl_less_vector_codec("memory_embeddings"),
        ddl("memory_term_freq"),
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, scope, content_excerpt, embedding_model, embedding_dim, "
        "version) VALUES "
        + ", ".join(
            f"('o', 'n{i}', 'a', '-', '-', 'k', 'semantic', 'shared', unhex('{h}'), 'm', 4, 1)"
            for i, h in enumerate(hexed)
        ),
    ]
    assert _terms_by_namespace(memory, "memory_term_freq_refresh") == _expected(TEXTS)
    contexts = TEXTS[::-1]
    chunks = [
        ddl_less_vector_codec("chunks"),
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "embedding_model, embedding_dim, doc_version) VALUES "
        + ", ".join(
            f"('o', 'n{i}', 'u', 0, unhex('{h}'), unhex('{contexts[i].encode().hex()}'), 'm', 4, 7)"
            for i, h in enumerate(hexed)
        ),
    ]
    assert _terms_by_namespace(chunks, "chunk_term_freq_mv") == _expected(TEXTS)
    # A chunk with no text counts no context term either.
    held = [context if text else "" for text, context in zip(TEXTS, contexts, strict=True)]
    assert _terms_by_namespace(chunks, "chunk_context_term_freq_mv") == _expected(held)
