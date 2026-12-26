"""knowledge.search's two exact matches: every word of the query (`match: "all"`) and a
literal string (`contains`). The request's bounds, the terms each leg's statement
carries, and what those terms keep when the statement runs on clickhouse-local against
the real `loom.chunks`, whose lower-case text columns and text indexes the terms read.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.core import bm25, errors
from server.core.cursor_envelope import filters_digest
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import knowledge_search as ks
from server.knowledge.app import lexical_leg, source_search
from server.knowledge.app import search as search_app
from server.knowledge.app.search import (
    HybridSearchQuery,
    filtered,
    hybrid_search,
    keys_search,
    lexical_search,
    recent_page,
)
from server.knowledge.domain.docset import (
    HOLDS_NEEDLE,
    WHOLE_MATCH,
    DocSetFilter,
    docset_sql,
    whole_identifier_bounds,
)
from server.knowledge.domain.search_match import MATCH_ALL_MAX_TOKENS, inner_tokens
from server.knowledge.store import lexical, source_candidates
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, Statement
from tests.unit.clickhouse_local import CLICKHOUSE, COPIED_CHUNKS, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"
MIRROR = "acl-" + "1" * 24  # the namespace that holds a mirrored source's copies
SID = "11111111-1111-4111-8111-111111111111"
DIRECT_READ_OFF = {"query_plan_direct_read_from_text_index": 0}
UUID = "3f2a9c1e-7b4d-4e8a-9c0f-5d6e7f8a9b0c"
# A needle that would end a spliced literal, name a LIKE wildcard and start an escape.
HOSTILE = "it's 100% \\done"


def _text(value: str) -> str:
    """`value` as a SQL string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _chunk(uri: str, content: str, *, context: str = "runbook", namespace: str = "ns") -> str:
    """One embedded chunk of `uri` holding `content` under the breadcrumb `context`."""
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "doc_version, embedding_model, embedding_dim, embedding, keys) VALUES ('o', "
        f"{_text(namespace)}, {_text(uri)}, 0, {_text(content)}, {_text(context)}, 1, "
        f"'{MODEL}', 3072, arrayWithConstant(3072, toBFloat16(0.1)), ['deploys'])"
    )


def _local(*chunks: str) -> LocalCH:
    return LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_ivf"),
        *chunks,
        COPIED_CHUNKS,
    )


def _q(
    *, contains: str | None = None, contains_whole: bool = False, **overrides: Any
) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": "o",
        "namespaces": ("ns",),
        "embedding_model": MODEL,
        "query_vec": [0.1] * 3072,
        "top_k": 20,
        "docset": DocSetFilter(contains=contains, contains_whole=contains_whole),
    }
    return HybridSearchQuery(**{**base, **overrides})


def _found(q: HybridSearchQuery, *chunks: str) -> set[str]:
    """The addresses the vector leg returns: it ranks every chunk the filters keep."""
    return {h.source_uri for h in asyncio.run(hybrid_search(q, ch=_local(*chunks)))}


class _Recorder:
    """A ClickHouse client that answers no row, and no key to a count of the keys a
    filtered scan ranks the copy rows of, and records each statement with its
    parameters and per-statement settings."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {}), settings))
        return [{"n": 0}] if "SELECT count() AS n" in sql else []


def _input(**fields: Any) -> KnowledgeSearchInput:
    base: dict[str, Any] = {"org": "o", "namespace": "n", "query": "harbour pilot"}
    return KnowledgeSearchInput(**{**base, **fields})


def _handler(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """The handler over a recording ClickHouse that holds nothing, with an embedder
    that fails the test when a search ordered by date reads it."""

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return list(dict.fromkeys([namespace, *names]))

    class _Embedder:
        model_name = MODEL

        async def embed(self, text: str) -> list[float]:
            raise AssertionError("a search ordered by date embedded its query")

    ch = RecordingCH(strict=False)
    ch.install(monkeypatch)
    monkeypatch.setattr(search_app, "_default_client", lambda: ch)
    monkeypatch.setattr(ks, "get_embedder", _Embedder)
    monkeypatch.setattr(ks, "readable_namespaces", named)
    monkeypatch.setattr(ks.gaps_app, "record_miss", lambda **_k: None)
    return ch


def _chunk_reads(ch: RecordingCH) -> list[Statement]:
    return [call for call in ch.calls if "FROM loom.chunks" in call.sql]


# --- the request ---------------------------------------------------------------------


def test_the_request_bounds_both_fields() -> None:
    """`match` is one of two words and defaults to `any`; `contains` is 1 to 200
    characters and unset by default: fails when an empty or an oversized needle, or an
    unknown match word, reaches a statement."""
    plain = _input()
    assert (plain.match, plain.contains) == ("any", None)
    assert _input(match="all", contains="x" * 200).contains == "x" * 200
    for refused in ({"contains": ""}, {"contains": "x" * 201}, {"match": "every"}):
        with pytest.raises(ValidationError):
            _input(**refused)


async def test_more_tokens_than_the_bound_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `match: "all"` over more words than a statement takes a term for is refused
    before any read, the fix first; the bound itself is served, and so is a longer
    query that asks for any word. Fails when the bound is not checked, or is checked
    for `match: "any"`."""
    ch = _handler(monkeypatch)
    words = [f"word{i:02d}" for i in range(MATCH_ALL_MAX_TOKENS + 1)]
    over = " ".join(words)
    with pytest.raises(errors.TooManyTokensError) as refused:
        await ks.handle_knowledge_search(_input(query=over, match="all", namespaces=["n"]))
    assert refused.value.code == "TOO_MANY_TOKENS"
    assert refused.value.status_code == 422
    assert refused.value.message.startswith(
        "Shorten the query, or use contains for an exact string."
    )
    assert ch.calls == []
    served = {"search_mode": "lexical", "order": "recent", "namespaces": ["n"]}
    await ks.handle_knowledge_search(_input(query=" ".join(words[1:]), match="all", **served))
    await ks.handle_knowledge_search(_input(query=over, **served))
    assert len(_chunk_reads(ch)) == 2


async def test_a_run_written_without_spaces_counts_as_its_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound counts a Chinese sentence's words as ICU finds them, the words each of
    its terms tests: fails when eight sentences written as one run of 57 words pass it as
    one word, or when four of them, 31 words, are refused."""
    ch = _handler(monkeypatch)
    fixture = Path(__file__).with_name("fixtures") / "unspaced_sentences.json"
    sentences = [s["text"] for s in json.loads(fixture.read_text())["zh"]]
    over, under = "".join(sentences), "".join(sentences[:4])
    assert len(bm25.query_tokens(over, min_len=bm25.MIN_TERM_LEN)) > MATCH_ALL_MAX_TOKENS
    assert len(bm25.query_tokens(under, min_len=bm25.MIN_TERM_LEN)) <= MATCH_ALL_MAX_TOKENS
    with pytest.raises(errors.TooManyTokensError):
        await ks.handle_knowledge_search(_input(query=over, match="all", namespaces=["n"]))
    assert ch.calls == []
    served = {"search_mode": "lexical", "order": "recent", "namespaces": ["n"]}
    await ks.handle_knowledge_search(_input(query=under, match="all", **served))
    assert len(_chunk_reads(ch)) == 1


# --- match: all ----------------------------------------------------------------------


def test_every_token_is_one_term_with_its_own_parameter() -> None:
    where, params = lexical.every_token(["harbour", "pilot"])
    assert where == [
        "(hasAnyTokens(content_lc, {every0:Array(String)}) "
        "OR hasAnyTokens(context_lc, {every0:Array(String)}))",
        "(hasAnyTokens(content_lc, {every1:Array(String)}) "
        "OR hasAnyTokens(context_lc, {every1:Array(String)}))",
    ]
    assert params == {"every0": ["harbour"], "every1": ["pilot"]}


@needs_clickhouse
def test_match_all_needs_every_token_in_text_or_context() -> None:
    """A chunk is kept when each word is in its text or in its context, whichever, and
    dropped when one word is in neither: fails when one word is enough, or when a word
    in the context does not count. The lexical leg ranks the same chunks."""
    chunks = (
        _chunk("both-in-text", "The Harbour pilot boards at the buoy."),
        _chunk("one-in-context", "The pilot boards at the buoy.", context="Harbour > Arrivals"),
        _chunk("one-word", "The harbour master signs the log."),
        _chunk("neither", "The tide table is posted daily."),
        _chunk("split-word", "The harbourpilot boards at the buoy."),
    )
    every = _q(every_token=["harbour", "pilot"])
    assert _found(every, *chunks) == {"both-in-text", "one-in-context"}
    assert _found(_q(), *chunks) == {
        "both-in-text",
        "one-in-context",
        "one-word",
        "neither",
        "split-word",
    }
    scored = {"tokens": ["harbour", "pilot"], "idfs": [1.0, 1.0], "avgdl": 8.0}
    ranked = asyncio.run(
        lexical_search(_q(**scored, every_token=["harbour", "pilot"]), ch=_local(*chunks))
    )
    assert {h.source_uri for h in ranked} == {"both-in-text", "one-in-context"}
    any_word = asyncio.run(lexical_search(_q(**scored), ch=_local(*chunks)))
    assert {h.source_uri for h in any_word} == {"both-in-text", "one-in-context", "one-word"}


# --- contains ------------------------------------------------------------------------


@needs_clickhouse
def test_contains_finds_a_hyphenated_name_a_uuid_and_a_quoted_line_in_any_case() -> None:
    """Each literal is found as written, in any case, and a chunk that holds the same
    words apart is not: fails when tokenizing splits the literal, so that the words in
    another order or with other separators match, or when the match is case-exact."""
    chunks = (
        _chunk("setting", "Raise max-insert-threads before the backfill."),
        _chunk("setting-words", "Raise max insert threads; insert-max is unrelated."),
        _chunk("uuid", f"Request {UUID.upper()} failed twice."),
        _chunk("uuid-near", "Request 3f2a9c1e 7b4d 4e8a 9c0f 5d6e7f8a9b0c failed."),
        _chunk("line", 'The log says "Connection reset by peer" at boot.'),
        _chunk("line-words", "The peer reset the connection by hand."),
        _chunk("code", "It fails with ERR_QUOTA_EXCEEDED on write."),
    )
    assert _found(_q(contains="max-insert-threads"), *chunks) == {"setting"}
    assert _found(_q(contains="MAX-Insert-Threads"), *chunks) == {"setting"}
    assert _found(_q(contains=UUID), *chunks) == {"uuid"}
    assert _found(_q(contains='"connection reset by peer"'), *chunks) == {"line"}
    assert _found(_q(contains="err_quota_exceeded"), *chunks) == {"code"}
    assert _found(_q(contains="no-such-literal"), *chunks) == set()


def test_contains_is_a_parameter_never_spliced() -> None:
    """The needle reaches ClickHouse as a bound parameter and no statement text holds
    it: fails when a leg formats the needle into its SQL."""
    ch = _Recorder()
    q = _q(contains=HOSTILE, tokens=["harbour"], idfs=[1.0], avgdl=8.0, keys=["deploys"])
    asyncio.run(hybrid_search(q, ch=ch))
    asyncio.run(lexical_search(q, ch=ch))
    asyncio.run(keys_search(q, ch=ch))
    asyncio.run(recent_page(_q(contains=HOSTILE, recent=True), ch=ch))
    # The vector leg counts the keys its filter selects, then ranks their copy rows.
    assert len(ch.calls) == 5
    for sql, params, _settings in ch.calls:
        assert HOLDS_NEEDLE in sql
        assert params["needle"] == HOSTILE
        assert "100%" not in sql and "it's" not in sql and "done" not in sql


@needs_clickhouse
def test_a_needle_with_a_quote_a_percent_sign_and_a_backslash_matches_itself_only() -> None:
    """The needle is compared as text: its percent sign is no wildcard and its
    backslash no escape. Fails when the needle is read as a pattern."""
    chunks = (
        _chunk("exact", f"The note reads: {HOSTILE}."),
        _chunk("wildcard", "The note reads: it's 100 times \\done."),
        _chunk("unescaped", "The note reads: it's 100% done."),
    )
    assert _found(_q(contains=HOSTILE), *chunks) == {"exact"}


def test_the_guard_names_only_whole_inner_tokens() -> None:
    """The guard holds the tokens with a separator on both sides inside the needle,
    lower-cased, and never the first or the last run, which the text may continue:
    fails when the needle's first or last token is in the guard."""
    assert inner_tokens("max-insert-threads") == ["insert"]
    assert inner_tokens(UUID.upper()) == ["7b4d", "4e8a", "9c0f"]
    assert inner_tokens('"Connection reset by peer"') == ["connection", "reset", "by", "peer"]
    assert inner_tokens(" error ") == ["error"]
    assert inner_tokens("rror-42-ab") == ["42"]
    assert inner_tokens("a-b-a-b-a") == ["b", "a"]
    for none in ("error", "error-42", "-error", "error-", "", "  ", "-"):
        assert inner_tokens(none) == []
    # A run that holds a character ClickHouse may fold or split otherwise is left out.
    assert inner_tokens("a-straße-b") == []
    assert inner_tokens("a-x~y-b") == []
    assert inner_tokens("a-café-b") == []
    assert inner_tokens("a-café au-lait-b") == ["au", "lait"]

    where, params = docset_sql(DocSetFilter(contains="max-insert-threads"))
    assert where == ["hasAllTokens(content_lc, {inner:Array(String)})", HOLDS_NEEDLE]
    assert params == {"needle": "max-insert-threads", "inner": ["insert"]}
    assert docset_sql(DocSetFilter(contains="error-42")) == ([HOLDS_NEEDLE], {"needle": "error-42"})


@needs_clickhouse
def test_a_needle_cut_inside_its_first_and_last_token_is_found() -> None:
    """A needle that starts and ends inside a word of the text is found, guard and all:
    fails when the guard asks the index for the cut first or last run as a whole token."""
    chunks = (
        _chunk("holds", "The run ended with error-42-abc in the worker."),
        _chunk("other", "The run ended with error 43 abc in the worker."),
    )
    assert _found(_q(contains="rror-42-ab"), *chunks) == {"holds"}
    assert _found(_q(contains="ror-42-abc in the wor"), *chunks) == {"holds"}


# --- every leg -----------------------------------------------------------------------


async def test_both_are_hard_filters_on_every_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    """The vector leg, the lexical ranking and its row read, the exact-key leg, the leg
    ordered by date and the pass over a mirrored source's copies each carry both
    filters and run with direct read from the text index off; a request that sets
    either is a filtered one, which a vector index and a live source do not serve.
    Fails when a leg leaves one filter out."""
    q = _q(
        every_token=["harbour", "pilot"],
        contains="max-insert-threads",
        tokens=["harbour"],
        idfs=[1.0],
        avgdl=8.0,
        keys=["deploys"],
    )
    terms, bound = lexical.every_token(["harbour", "pilot"])
    needle, bound_needle = docset_sql(DocSetFilter(contains="max-insert-threads"))
    ch = _Recorder()
    await hybrid_search(q, ch=ch)
    await keys_search(q, ch=ch)
    await recent_page(replace(q, recent=True), ch=ch)
    await lexical_leg.rank(q, ch=ch)
    where, common = await search_app._common_where(q)
    key = ("ns", "doc", 0, 1)
    await source_candidates.chunks_at([key], lexical_leg._FIELDS, where, common, ch=ch)
    await lexical.tie_group(
        ch, where, {**common, "toks": ["harbour"], "idfs": [1.0], "avgdl": 8.0}, bits=1, places=1
    )

    opened: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def candidates(sql: str, params: dict[str, Any]) -> Any:
        opened.append((sql, params))

        async def rows() -> Any:
            for row in ():
                yield row

        yield rows()

    monkeypatch.setattr(source_search.store, "candidates", candidates)
    monkeypatch.setattr(source_search.pg, "enabled", lambda: False)
    plan: Any = SimpleNamespace(
        org="o",
        discovery_sources={(MIRROR, SID): "ns"},
        discovery_reader=None,
        discovery_keys=lambda: ["anyone"],
        failed=False,
        unread=False,
        check=AsyncMock(return_value=[]),
    )
    for leg in ("semantic", "lexical", "keys", "recent"):
        assert await source_search.collect_leg(plan, q, leg, limit=5) == []  # type: ignore[arg-type]
    assert not plan.failed

    statements = [(sql, params) for sql, params, _settings in ch.calls] + opened
    assert len(statements) == 7 + 4
    for sql, params in statements:
        for term in (*terms, *needle):
            assert term in sql
        assert (bound | bound_needle).items() <= params.items()
    for sql, _params, sent in ch.calls:
        in_text = "query_plan_direct_read_from_text_index = 0" in sql
        assert in_text or sent == DIRECT_READ_OFF
    for sql, _params in opened:
        assert "query_plan_direct_read_from_text_index = 0" in sql

    assert filtered(_q(every_token=["harbour"])) and filtered(_q(contains="x"))
    assert not filtered(_q())
    assert {"match", "contains"} <= set(ks._HARD_FILTERS)
    assert {"match", "contains"} <= set(ks._STORED_CHUNK_FILTERS)


async def test_without_a_filter_only_the_lexical_ranking_names_a_text_index() -> None:
    """A search that sets neither filter: the vector and exact-key statements name no
    text-index function and carry no setting, and the lexical ranking carries its token
    guard with direct read off. Fails when the setting rides a statement that names no
    text-index function, or the guard's statement reads the index directly."""
    ch = _Recorder()
    q = _q(tokens=["harbour"], idfs=[1.0], avgdl=8.0, keys=["deploys"])
    await hybrid_search(q, ch=ch)
    await keys_search(q, ch=ch)
    await lexical_leg.rank(q, ch=ch)
    *plain, (ranking, ranked, sent) = ch.calls
    assert len(plain) == 2
    for sql, params, plain_sent in plain:
        assert plain_sent is None
        assert "Tokens(" not in sql and "position(" not in sql
        assert "needle" not in params and "inner" not in params
    assert sent == DIRECT_READ_OFF and ranked["itoks"] == ["harbour"]
    assert "hasAllTokens(" not in ranking and "position(" not in ranking
    assert "needle" not in ranked and "inner" not in ranked


def test_a_literal_of_one_hyphen_is_a_filter_like_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`-` is a string to find, not an unset field: a request that sends it is a
    filtered one. Fails when its cursor digests as a request without a literal, when a
    live source is searched beside it, or when its empty page is recorded as a gap."""
    recent = {"search_mode": "lexical", "order": "recent"}
    assert ks._cursor_digest(_input(contains="-", **recent)) != ks._cursor_digest(_input(**recent))
    live = [{"namespace": "n", "name": "tracker"}]
    with pytest.raises(errors.ValidationError) as refused:
        ks._check_live_request(_input(contains="-", live_sources=live))
    assert "cannot be combined with contains" in refused.value.message
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    assert ks._missed(_input(), [], skipped=False, dropped=False)
    assert not ks._missed(_input(contains="-"), [], skipped=False, dropped=False)
    assert not ks._missed(_input(match="all"), [], skipped=False, dropped=False)


# --- ordered by date -----------------------------------------------------------------


async def test_contains_alone_with_recent_needs_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search ordered by date with a literal and no word is served: its statement
    matches on the literal alone and names no token. Without the literal the same query
    is still refused. Fails when `ORDER_RECENT_NEEDS_A_WORD` is raised for a request
    that names a literal, or when its statement asks for a token it does not have."""
    ch = _handler(monkeypatch)
    recent = {"search_mode": "lexical", "order": "recent", "namespaces": ["n"]}
    for query in ("", "? !"):
        out = await ks.handle_knowledge_search(
            _input(query=query, contains="error-42-abc", **recent)
        )
        assert out.results == [] and out.next_cursor is None
    reads = _chunk_reads(ch)
    assert len(reads) == 2
    for read in reads:
        assert f"PREWHERE {HOLDS_NEEDLE}" in read.sql
        assert "hasAnyTokens" not in read.sql and "toks" not in read.params
        assert read.params["needle"] == "error-42-abc" and read.params["inner"] == ["42"]
        assert "query_plan_direct_read_from_text_index = 0" in read.sql
    with pytest.raises(errors.OrderRecentNeedsAWordError) as refused:
        await ks.handle_knowledge_search(_input(query="? !", **recent))
    assert "contains" in refused.value.message
    assert len(_chunk_reads(ch)) == 2


async def test_a_whole_literal_alone_with_recent_filters_by_its_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search ordered by date with a literal matched as a whole identifier and no word
    keeps the literal's position term first in PREWHERE and adds the bounded match to
    its WHERE, with the bounds bound as parameters. Fails when the request's flag does
    not reach the statement, or the match is read before the position term."""
    ch = _handler(monkeypatch)
    recent = {"search_mode": "lexical", "order": "recent", "namespaces": ["n"]}
    out = await ks.handle_knowledge_search(
        _input(query="", contains="error-42-abc", contains_whole=True, **recent)
    )
    assert out.results == [] and out.next_cursor is None
    (read,) = _chunk_reads(ch)
    prewhere, where = read.sql.split("PREWHERE", 1)[1].split("WHERE", 1)
    assert HOLDS_NEEDLE in prewhere and WHOLE_MATCH not in prewhere
    assert WHOLE_MATCH in where
    assert read.params["needle"] == "error-42-abc" and read.params["inner"] == ["42"]
    assert (read.params["whole_l"], read.params["whole_r"]) == whole_identifier_bounds(
        "error-42-abc"
    )


@needs_clickhouse
def test_a_literal_alone_lists_its_documents_newest_first() -> None:
    """The statement of a search ordered by date with no word, run on clickhouse-local:
    the documents whose text holds the literal, and no other. Fails when the statement
    needs a token to return a row."""
    chunks = (
        _chunk("holds", "The run ended with error-42-abc in the worker."),
        _chunk("other", "The run ended with error 43 abc in the worker."),
        _chunk("context-only", "The run ended cleanly.", context="error-42-abc"),
    )
    page = asyncio.run(recent_page(_q(recent=True, contains="error-42-abc"), ch=_local(*chunks)))
    assert [h.source_uri for h in page.hits] == ["holds"]
    assert asyncio.run(recent_page(_q(recent=True), ch=_local(*chunks))).hits == []


def test_a_cursor_holds_for_the_match_it_was_made_with() -> None:
    """A page's cursor is refused with another literal or another match, and a request
    that sets neither digests as it does on a build without the fields: fails when a
    later page may change the literal, or when adding the fields voids every cursor."""
    recent = {"search_mode": "lexical", "order": "recent"}
    plain = ks._cursor_digest(_input(**recent))
    digests = {
        plain,
        ks._cursor_digest(_input(match="all", **recent)),
        ks._cursor_digest(_input(contains="error-42", **recent)),
        ks._cursor_digest(_input(contains="error-43", **recent)),
    }
    assert len(digests) == 4
    asked = _input(**recent)
    names = (
        "org",
        "namespace",
        "namespace_scope",
        "namespaces",
        "tags",
        "tags_every",
        "since_seconds",
        "since",
        "until",
        "uri_prefix",
        "session_ids",
        "source_classes",
        "formats",
        "block_types",
    )
    before = {"tokens": knowledge_bm25.tokenize(asked.query)} | {
        name: getattr(asked, name) for name in names
    }
    assert plain == filters_digest(before)
