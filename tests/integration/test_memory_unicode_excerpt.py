"""A memory written in Chinese, Thai, Russian or accented French is excerpted, embedded and
keyword-indexed as its own characters, and `memory.reindex` rebuilds a search document that
holds them as JSON escapes, writing no memory version and re-embedding no other memory. A
shared copy's escaped document is rebuilt too, and its escaped stub filled with the
characters; a search at a past time finds a past text by its words in any script.

Runs against a real control plane (LOOM_BASE_URL) and its ClickHouse, under either storage
authority.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import bm25
from server.embedding import get_embedder
from server.embedding.documents import document_vector
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.store.rows import EMBEDDING_PERSISTED_COLS, build_embedding_row
from server.memory.workers.embedding import EmbeddingWorkerConfig, run_pass
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit

pytestmark = pytest.mark.asyncio

AGENT = "writer"
# The same note in Chinese, Thai, Russian and accented French.
VALUES = {
    "zh": "他补充道，新的缓存策略下周上线。",
    "th": "ทีมตัดสินใจย้ายฐานข้อมูลในสัปดาห์หน้า",
    "ru": "Команда перенесла релиз на пятницу.",
    "fr": "L'équipe a déplacé la réunion à vendredi, café compris.",
}
# A term the term views wrote from an escape (`\u041a` read as the word `u041a`).
_ESCAPE_TERM = re.compile(r"u[0-9a-f]{4}")


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "unicode-excerpt")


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


async def _set(c: httpx.AsyncClient, me: dict[str, str], key: str, value: str) -> None:
    fact = {"agent": AGENT, "memory_key": key, "value": value}
    await _ok(c, me, "memory.set", **fact, wait_for_verdict=True)


async def _document(ch: Any, me: dict[str, str], key: str, *, agent: str = AGENT) -> dict[str, Any]:
    """The key's live search document under the served model, once it is in ClickHouse
    (under Postgres, once its revision is published) and holds a vector."""
    found: dict[str, Any] = {}

    async def published() -> bool:
        rows = await ch.query_all(
            "SELECT * FROM loom.memory_embeddings FINAL"
            " WHERE org = {o:String} AND namespace = {n:String} AND agent = {a:String}"
            " AND memory_key = {k:String} AND embedding_model = {m:String}"
            " AND tombstoned_at IS NULL AND embedding_dim > 0",
            params={
                "o": me["org"],
                "n": me["namespace"],
                "a": agent,
                "k": key,
                "m": get_embedder().model_name,
            },
        )
        if rows:
            found.update(rows[0])
        return bool(rows)

    await eventually(published, max_wait=30.0, description=f"{key}'s search document")
    return found


async def _vector(text: str) -> list[float]:
    return await document_vector(get_embedder(), text, path="memory")


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


async def _holds(document: dict[str, Any], key: str, value: str) -> None:
    """`document` is the one `memory.set` builds for `value` under `key`: its excerpt holds
    the characters, and its vector is that of the text with them, not of the escapes."""
    excerpt, embed_text, _ = embedding_texts("semantic", value, json.dumps(value), key)
    assert document["content_excerpt"] == excerpt
    assert value in excerpt and "\\u" not in excerpt
    escaped = f"{json.dumps(value)} (#{key})"
    stored = [float(x) for x in document["embedding"]]
    readable = _cosine(stored, await _vector(embed_text))
    assert readable > 0.9 and readable - _cosine(stored, await _vector(escaped)) > 0.2


async def _holds_copy(document: dict[str, Any], key: str, value: str) -> None:
    """`document` is the one a shared copy of `value`, promoted from `key`, is served by:
    its excerpt holds the characters, and its vector is that of the excerpt."""
    excerpt = build_excerpt(json.dumps(value), memory_key=key)
    assert document["content_excerpt"] == excerpt and value in excerpt
    stored = [float(x) for x in document["embedding"]]
    readable = _cosine(stored, await _vector(excerpt))
    escaped = await _vector(f"{json.dumps(value)} (#{key})")
    assert readable > 0.9 and readable - _cosine(stored, escaped) > 0.2


async def _plant(ch: Any, document: dict[str, Any], excerpt: str, *, vector: bool) -> None:
    """Replace `document` with one that holds `excerpt`: with its vector, as a build that
    cut the excerpt from the escaped JSON wrote it, or as such a build's stub."""
    await ch.insert(
        "loom.memory_embeddings",
        [
            build_embedding_row(
                **{c: document[c] for c in EMBEDDING_PERSISTED_COLS if c in document}
                | {
                    "content_excerpt": excerpt,
                    "content_excerpt_lemma": "",
                    "embedding": await _vector(excerpt) if vector else [],
                    "embedding_dim": document["embedding_dim"] if vector else 0,
                    "version": int(document["version"]) + 1,
                }
            )
        ],
    )


async def _reindexed(c: httpx.AsyncClient, me: dict[str, str]) -> int:
    """The rows `memory.reindex` re-embeds, followed to the end of its walk."""
    processed, cursor = 0, None
    for _ in range(10):
        out = await _ok(c, me, "memory.reindex", **({"cursor": cursor} if cursor else {}))
        processed, cursor = processed + int(out["processed"]), out.get("next_cursor")
        if cursor is None:
            return processed
    raise AssertionError(f"the walk did not end: {cursor}")


async def _terms(ch: Any, me: dict[str, str]) -> set[str]:
    """The namespace's memory terms, rebuilt from its live search documents as `loom
    lexical-stats-rebuild` rebuilds them, with the term views' own SELECT."""
    from server.memory.store import term_freq

    await term_freq.rebuild(ch, org=me["org"], namespace=me["namespace"], planes=("memory",))
    rows = await ch.query_all(
        "SELECT DISTINCT term FROM loom.memory_term_freq"
        " WHERE org = {o:String} AND namespace = {n:String}",
        params={"o": me["org"], "n": me["namespace"]},
    )
    return {str(r["term"]) for r in rows}


async def test_a_write_in_any_script_is_excerpted_embedded_and_indexed_as_its_characters(
    admin: httpx.AsyncClient, me: dict[str, str], ch: Any
) -> None:
    for lang, value in VALUES.items():
        await _set(admin, me, f"note_{lang}", value)

    for lang, value in VALUES.items():
        await _holds(await _document(ch, me, f"note_{lang}"), f"note_{lang}", value)
        got = await _ok(admin, me, "memory.get", agent=AGENT, memory_key=f"note_{lang}")
        assert got["value"] == value

    terms = await _terms(ch, me)
    for value in VALUES.values():
        words = set(bm25.query_tokens(value, min_len=bm25.MIN_TERM_LEN))
        assert words and words <= terms, (value, sorted(words - terms))
    assert not any(_ESCAPE_TERM.fullmatch(t) for t in terms), sorted(terms)


async def test_the_reindex_rebuilds_an_escaped_document_and_only_it(
    admin: httpx.AsyncClient, me: dict[str, str], ch: Any
) -> None:
    key, value = "note_ru", VALUES["ru"]
    await _set(admin, me, key, value)
    await _set(admin, me, "note_en", "The team moved the release to Friday.")
    document = await _document(ch, me, key)
    ascii_version = int((await _document(ch, me, "note_en"))["version"])

    escaped = f"{json.dumps(value)} (#{key})"
    await _plant(ch, document, escaped, vector=True)
    assert (await _document(ch, me, key))["content_excerpt"] == escaped
    assert any(_ESCAPE_TERM.fullmatch(t) for t in await _terms(ch, me))
    head = await _ok(admin, me, "memory.get", agent=AGENT, memory_key=key)
    versions = await _history(ch, me)

    assert await _reindexed(admin, me) == 1
    await _holds(await _document(ch, me, key), key, value)
    assert int((await _document(ch, me, "note_en"))["version"]) == ascii_version
    terms = await _terms(ch, me)
    assert set(bm25.query_tokens(value, min_len=bm25.MIN_TERM_LEN)) <= terms
    assert not any(_ESCAPE_TERM.fullmatch(t) for t in terms), sorted(terms)
    # No memory version was written: the head and the history are as they were.
    after = await _ok(admin, me, "memory.get", agent=AGENT, memory_key=key)
    assert {k: after[k] for k in ("value", "version", "content_sha256")} == {
        k: head[k] for k in ("value", "version", "content_sha256")
    }
    assert await _history(ch, me) == versions


async def _history(ch: Any, me: dict[str, str]) -> list[tuple[str, int]]:
    """(key, version) of each version `loom.memory_versions` holds of the namespace, once
    it holds both keys (under Postgres, once their revisions reach the history)."""

    async def held() -> list[tuple[str, int]]:
        rows = await ch.query_all(
            "SELECT memory_key, version FROM loom.memory_versions"
            " WHERE org = {o:String} AND namespace = {n:String}"
            " ORDER BY memory_key, version LIMIT 1 BY memory_key, version",
            params={"o": me["org"], "n": me["namespace"]},
        )
        out = [(str(r["memory_key"]), int(r["version"])) for r in rows]
        return out if {k for k, _ in out} == {"note_ru", "note_en"} else []

    return await eventually(held, max_wait=30.0, description="both keys' history")


async def test_a_shared_copys_escaped_document_and_stub_are_rebuilt(
    admin: httpx.AsyncClient, me: dict[str, str], ch: Any
) -> None:
    """A shared copy's document that holds its source's characters as JSON escapes is
    rebuilt by `memory.reindex`, and such a stub, which N-1 writes, is filled by a pass of
    the embedding worker with the characters: each proves the copy against its source."""
    key, value = "note_zh", VALUES["zh"]
    await _set(admin, me, key, value)
    got = await _ok(admin, me, "memory.get", agent=AGENT, memory_key=key)
    sha = got["content_sha256"]
    await _ok(admin, me, "memory.promote", agent=AGENT, memory_key=key, approved_sha256=sha)
    copy = await _document(ch, me, key, agent=SHARED_AGENT)
    await _holds_copy(copy, key, value)

    escaped = f"{json.dumps(value)} (#{key})"
    await _plant(ch, copy, escaped, vector=True)
    assert (await _document(ch, me, key, agent=SHARED_AGENT))["content_excerpt"] == escaped
    assert await _reindexed(admin, me) == 1  # the copy; its source's document holds the text
    copy = await _document(ch, me, key, agent=SHARED_AGENT)
    await _holds_copy(copy, key, value)
    await _holds(await _document(ch, me, key), key, value)

    await _plant(ch, copy, escaped, vector=False)
    await run_pass(EmbeddingWorkerConfig(org_filter=me["org"], namespace_filter=me["namespace"]))
    await _holds_copy(await _document(ch, me, key, agent=SHARED_AGENT), key, value)


async def test_a_search_at_a_past_time_finds_a_past_text_by_its_words_in_any_script(
    admin: httpx.AsyncClient, me: dict[str, str]
) -> None:
    """The words leg of a search at a past time reads the stored JSON, where each
    non-ASCII character is its escape: a past Russian text, whose vector its edit
    replaced, is found by a word of it. (The lexical arm takes the lemmas of a query's
    ASCII words and its words that hold a non-ASCII letter or digit, and a query with
    neither as one phrase.)"""
    key = "release"
    first = await _ok(admin, me, "memory.set", agent=AGENT, memory_key=key, value=VALUES["ru"])
    await _set(admin, me, key, "The team moved the release to Friday.")
    version = int(first["version"])
    # The first microsecond at which the key holds its first version.
    then = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=version // 1000 + 1)

    async def found() -> list[dict[str, Any]]:
        out = await _ok(
            admin,
            me,
            "memory.search",
            agent=AGENT,
            query="пятницу",
            known_as_of=then.isoformat(),
        )
        return list(out["results"])

    hits = await eventually(found, max_wait=30.0, description="the past text's words hit")
    assert [(h["memory_key"], h["matched_on"], h["version"]) for h in hits] == [
        (key, "words", version)
    ]
    assert "релиз на пятницу" in hits[0]["content_excerpt"]
