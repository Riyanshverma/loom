"""Keyword search finds a word written inside a sentence of Chinese, Japanese or Thai, in
memory and in knowledge, on a live control plane and its ClickHouse, under either
storage authority: the term views count the sentence's words, not its whole run, the
postings hold them, and `memory.search` in each mode that carries a lexical arm and
`knowledge.search` in lexical mode return the sentence for a word of it.

A defect these fail on: a view that still counts a run of these scripts as one term (its
word has no document frequency, and a namespace's postings rank no chunk for it), a
query split another way than the stored text, and a lexical arm or text-index guard that
drops a row whose excerpt holds the word inside a longer run. The memory terms are read
as the refreshable view folds them and again as `loom lexical-stats-rebuild` folds them;
one document's title is Chinese, so the view that counts a chunk's context terms is read.

Runs against a real control plane (LOOM_BASE_URL) and its ClickHouse.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core import bm25
from server.embedding import get_embedder
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit

# The split is ClickHouse's ICU build's: the oldest release Loom runs on must split as icu4py does.
pytestmark = [pytest.mark.asyncio, pytest.mark.oldest_clickhouse]

AGENT = "writer"
# Each note's text, and a word written inside it that no whole run of it is.
NOTES = {
    "zh": ("他补充道，这项研究将在明年发表。", "研究"),
    "ja": ("新しいサーバーは来月導入される予定です。", "導入"),
    "th": ("ฐานข้อมูลถูกสำรองทุกคืน", "สำรอง"),
}
# Two words of each note that are not adjacent in its text, so the note holds the query
# as written nowhere: a lexical arm that scored the query whole scores it 0.
APART = {"zh": "研究 发表", "ja": "サーバー 導入", "th": "ข้อมูล สำรอง"}
# The Chinese document's title, and a word written inside it that its text does not hold.
TITLE = ("数据库备份计划", "备份")


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "unspaced-words")


@pytest.fixture
async def admin(
    control_plane_url: str, me: dict[str, str], mint_test_token: Any
) -> AsyncIterator[httpx.AsyncClient]:
    token = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin", "writer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as c:
        yield c


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


async def _ok(c: httpx.AsyncClient, me: dict[str, str], op: str, **body: Any) -> dict[str, Any]:
    sent = {"org": me["org"], "namespace": me["namespace"], **body}
    r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=sent))
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


async def test_each_word_is_inside_a_longer_run() -> None:
    """The words are the sentence's as the split finds them, and none is a whole run
    `splitByNonAlpha` keeps: search found none of them before the split."""
    for text, word in [*NOTES.values(), TITLE]:
        assert word in bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN)
        assert word not in bm25.run_tokens(text, min_len=1)
    assert all(TITLE[1] not in text for text, _word in NOTES.values())
    for lang, (text, _word) in NOTES.items():
        apart = APART[lang].split()
        assert set(apart) <= set(bm25.words(text)) and APART[lang] not in text


async def _published(ch: Any, me: dict[str, str], keys: list[str]) -> None:
    """Each key's search document is in ClickHouse (under Postgres, once its revision is
    published) and holds a vector."""

    async def held() -> bool:
        rows = await ch.query_all(
            "SELECT DISTINCT memory_key FROM loom.memory_embeddings FINAL"
            " WHERE org = {o:String} AND namespace = {n:String} AND memory_key IN {k:Array(String)}"
            " AND embedding_model = {m:String} AND tombstoned_at IS NULL AND embedding_dim > 0",
            params={
                "o": me["org"],
                "n": me["namespace"],
                "k": keys,
                "m": get_embedder().model_name,
            },
        )
        return len(rows) == len(keys)

    await eventually(held, max_wait=30.0, description="the notes' search documents")


async def _memory_terms(ch: Any, me: dict[str, str]) -> set[str]:
    rows = await ch.query_all(
        "SELECT DISTINCT term FROM loom.memory_term_freq"
        " WHERE org = {o:String} AND namespace = {n:String}",
        params={"o": me["org"], "n": me["namespace"]},
    )
    return {str(r["term"]) for r in rows}


def _hold_each_word(terms: set[str], texts: list[tuple[str, str]]) -> None:
    for text, word in texts:
        assert word in terms and text not in terms, (word, sorted(terms))


async def _folded_by_the_view(ch: Any, ch_client: Any, me: dict[str, str]) -> set[str]:
    """The namespace's memory terms once the refreshable view has folded every note: it
    folds a row ten seconds after its write, so it is refreshed until the words show."""

    async def folded() -> set[str] | None:
        ch_client.command("SYSTEM REFRESH VIEW loom.memory_term_freq_refresh")
        ch_client.command("SYSTEM WAIT VIEW loom.memory_term_freq_refresh")
        terms = await _memory_terms(ch, me)
        return terms if {word for _text, word in NOTES.values()} <= terms else None

    return await eventually(folded, max_wait=60.0, interval=2.0, description="the folded terms")


async def test_memory_search_finds_a_word_inside_a_sentence(
    admin: httpx.AsyncClient, me: dict[str, str], ch: Any, ch_client: Any
) -> None:
    """Each mode whose plan runs a lexical arm scores the note for words written inside
    it and no other note: `lexical` and `bm25_hybrid` return that note alone for one
    word, and `rrf`, which returns every note by its vector too, scores the note 1 for
    two words of it written apart (`APART`) and the others 0. (`hybrid` is left out:
    with no recipe its plan holds no lexical plane, so memory.search runs it as
    `semantic`.) The namespace's memory terms, as the view folds them and folded again
    as `loom lexical-stats-rebuild` folds them, hold each word and no whole run."""
    from server.memory.store import term_freq

    for lang, (text, _word) in NOTES.items():
        await _ok(
            admin,
            me,
            "memory.set",
            agent=AGENT,
            memory_key=f"note_{lang}",
            value=text,
            wait_for_verdict=True,
        )
    await _published(ch, me, [f"note_{lang}" for lang in NOTES])

    async def scored(query: str, mode: str) -> dict[str, float]:
        out = await _ok(
            admin,
            me,
            "memory.search",
            agent=AGENT,
            query=query,
            search_mode=mode,
            top_k=5,
            explain=True,
        )
        return {h["memory_key"]: h["score_components"].get("lexical") for h in out["results"]}

    for lang, (_text, word) in NOTES.items():
        note = f"note_{lang}"
        for mode in ("lexical", "bm25_hybrid"):
            found = await scored(word, mode)
            assert found.pop(note, 0) > 0 and found == {}, (lang, mode, found)
        found = await scored(APART[lang], "rrf")
        assert found.pop(note, 0) == 1.0, (lang, found)
        assert set(found.values()) == {0.0}, (lang, found)

    _hold_each_word(await _folded_by_the_view(ch, ch_client, me), list(NOTES.values()))
    await term_freq.rebuild(ch, org=me["org"], namespace=me["namespace"], planes=("memory",))
    _hold_each_word(await _memory_terms(ch, me), list(NOTES.values()))


async def test_knowledge_search_finds_a_word_inside_a_sentence(
    admin: httpx.AsyncClient, me: dict[str, str], ch: Any
) -> None:
    """`knowledge.search` in lexical mode returns the document for a word written inside
    its text or its title, and every view that counts its terms (the document
    frequencies of its text and of its context, and its postings) holds the word and no
    whole run."""
    for lang, (text, _word) in NOTES.items():
        title = TITLE[0] if lang == "zh" else ""
        await _ok(
            admin,
            me,
            "knowledge.add",
            source_uri=f"kb://unspaced/{lang}",
            content=text,
            title=title,
        )

    for lang, (_text, word) in [*NOTES.items(), ("zh", TITLE)]:

        async def found(word: str = word) -> list[str]:
            out = await _ok(admin, me, "knowledge.search", query=word, search_mode="lexical")
            return [h["source_uri"] for h in out["results"]]

        uris = await eventually(found, max_wait=30.0, description=f"the {lang} document")
        assert uris == [f"kb://unspaced/{lang}"], (lang, uris)

    params = {"o": me["org"], "n": me["namespace"]}
    frequencies = await ch.query_all(
        "SELECT DISTINCT term FROM loom.chunk_term_freq"
        " WHERE org = {o:String} AND namespace = {n:String}",
        params=params,
    )
    postings = await ch.query_all(
        "SELECT DISTINCT term FROM loom.chunk_terms"
        " WHERE org = {o:String} AND namespace = {n:String} AND term != ''",
        params=params,
    )
    for rows in (frequencies, postings):
        _hold_each_word({str(r["term"]) for r in rows}, [*NOTES.values(), TITLE])
