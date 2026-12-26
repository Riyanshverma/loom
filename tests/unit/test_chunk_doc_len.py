"""`loom.chunks.doc_len` holds a chunk's length in words: the count the ranked lexical
statement scores with, which the corpus statistics average. `loom.chunks.unspaced_words`
holds the words of a chunk of a script written without spaces, which the statements read
in place of splitting its text. The migrations' own statements run on clickhouse-local
over rows written before the columns (computed on read), between `doc_len` and the word
split (stored with the old split until `MATERIALIZE COLUMN` rewrites them) and after both
(computed by an insert that does not name them, as a build that predates them makes)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import bm25
from server.knowledge.store.chunk_terms import MATERIALIZE_LENGTH
from server.knowledge.store.lexical import UNSPACED_WORDS, WORDS
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, migration, run

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")

MIGRATION = "152_chunk_doc_len.sql"
# The statement of the word split's migration that changes the column's expression,
# found by its name, so a renumbered file needs no edit here.
[_SPLIT_FILE] = sorted((ROOT / "schemas" / "migrations").glob("*_unspaced_word_split.sql"))
[SPLIT] = [s for s in migration(_SPLIT_FILE.name) if s.startswith("ALTER TABLE loom.chunks\n")]

# name -> (context, text, the words the two hold)
CASES: dict[str, tuple[str, str, int]] = {
    "plain": ("Guide > Setup", "Install the server and run it", 8),
    "mixed-case": ("RELEASE Notes", "MiXeD Case WORDS", 5),
    # `~` and a control byte are no separators: each stays inside its word, and a lone
    # `~` is a word.
    "tilde": ("", "~ home ~/loom/config~backup", 5),
    "control-byte": ("", "one\x01two\ttab\nline\x7fend", 3),
    "underscore": ("snake_case", "__init__ _private name_", 5),
    "digits": ("v2", "k8s 2024 0x7f 3.14 a1b2", 7),
    "non-ascii": ("Über", "naïve café 東京 данные straße", 6),
    # A run of a script written without spaces is split into its words; an ASCII word
    # glued to one is a word of its own.
    "chinese": ("", "他补充道，这项研究将在明年发表。", 9),
    "japanese": ("東京", "東京で会議が開かれました", 10),
    "thai": ("", "วันนี้อากาศดีมาก", 5),
    "glued": ("", "使用ClickHouse存储", 3),
    "short-tokens": ("a", "b cd e fg hi j k9", 8),
    "punctuation-only": ("---", "... !!! ???", 0),
    "no-context": ("", "text alone", 2),
    "no-text": ("Title Only", "", 2),
    "empty": ("", "", 0),
}


def _hex(text: str) -> str:
    return text.encode().hex()


def _insert(prefix: str) -> str:
    """An insert of every case that names the context and the text alone; the bytes go
    as hex, so a control byte is stored as written."""
    values = ", ".join(
        f"('{prefix}/{name}', unhex('{_hex(context)}'), unhex('{_hex(text)}'))"
        for name, (context, text, _) in CASES.items()
    )
    return f"INSERT INTO loom.chunks (source_uri, context, content) VALUES {values}"


def _setup() -> list[str]:
    created = (
        "CREATE TABLE loom.chunks (source_uri String, content String, "
        "context String DEFAULT '', context_lc String MATERIALIZED lowerUTF8(context), "
        "content_lc String MATERIALIZED lowerUTF8(content)) "
        "ENGINE MergeTree ORDER BY source_uri"
    )
    # Twice: a boot that runs the migration again changes nothing.
    return [
        created,
        _insert("before"),
        *migration(MIGRATION),
        *migration(MIGRATION),
        _insert("between"),
        SPLIT,
        SPLIT,
        _insert("after"),
    ]


class _Recorder:
    def __init__(self) -> None:
        self.sqls: list[str] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> list[Any]:
        self.sqls.append(" ".join(sql.split()))
        return []


def test_the_stored_length_equals_the_statement_s_word_count() -> None:
    """Fails when the column counts a chunk's words differently from the ranked
    statement (another split, another case, one of the two columns left out), so the
    mean length the statistics read is not the mean of the lengths the leg scores."""
    from server.knowledge.app.search import HybridSearchQuery, lexical_search

    ch = _Recorder()
    query = HybridSearchQuery(
        org="o",
        namespaces=("n",),
        embedding_model="m",
        query_vec=[0.1] * 8,
        top_k=5,
        tokens=["server"],
        idfs=[1.0],
        avgdl=4.0,
    )
    asyncio.run(lexical_search(query, ch=ch))
    assert f"WITH {WORDS} AS words SELECT" in ch.sqls[0]
    assert "* length(words) / {avgdl:Float32}" in ch.sqls[0]

    rows = run(
        _setup(),
        f"WITH {WORDS} AS words SELECT source_uri, doc_len, length(words) AS dl, "
        "toTypeName(doc_len) AS type FROM loom.chunks WHERE source_uri LIKE 'after/%'",
    )
    assert {r["source_uri"]: (r["doc_len"], r["type"]) for r in rows} == {
        f"after/{name}": (words, "UInt32") for name, (_, _, words) in CASES.items()
    }
    assert all(r["doc_len"] == r["dl"] for r in rows)


def test_a_part_written_before_the_column_returns_the_same_value() -> None:
    """Fails when a chunk written before the migration reads another length than one
    written after it, or when the column becomes one a writer must name: a build that
    predates it does not, and `SELECT *` (a move's copy) must leave it out."""
    rows = run(_setup(), "SELECT source_uri, doc_len FROM loom.chunks")
    assert {r["source_uri"]: r["doc_len"] for r in rows if "between" not in r["source_uri"]} == {
        f"{prefix}/{name}": words
        for prefix in ("before", "after")
        for name, (_, _, words) in CASES.items()
    }
    # The three inserts are three parts, and only the later two store the column.
    parts = run(
        _setup(),
        "SELECT countIf(column = 'doc_len') AS stored FROM system.parts_columns "
        "WHERE database = 'loom' AND table = 'chunks' AND active GROUP BY name ORDER BY name",
    )
    assert [p["stored"] for p in parts] == [0, 1, 1]
    [column] = run(
        _setup(),
        "SELECT type, default_kind FROM system.columns "
        "WHERE database = 'loom' AND table = 'chunks' AND name = 'doc_len'",
    )
    assert column == {"type": "UInt32", "default_kind": "MATERIALIZED"}
    [star] = run(_setup(), "SELECT * FROM loom.chunks ORDER BY source_uri LIMIT 1")
    assert sorted(star) == ["content", "context", "source_uri"]


def test_the_stored_words_are_the_split_of_the_text() -> None:
    """Fails when the words a statement reads (`WORDS`) differ from those `bm25.words_sql`
    splits from the chunk's context and text, for a chunk written before the column,
    whose words are computed on read, or after it; when the column stores words for a
    chunk with no character of a script written without spaces, which would store its
    text a second time; or when the migration's column is not `UNSPACED_WORDS`."""
    assert f"MATERIALIZED {UNSPACED_WORDS}," in SPLIT
    assert f"MATERIALIZED length({WORDS})" in SPLIT
    split = f"arrayConcat({bm25.words_sql('context_lc')}, {bm25.words_sql('content_lc')})"
    rows = run(
        _setup(),
        f"SELECT source_uri, {WORDS} AS words, {split} AS split, "
        "length(unspaced_words) AS stored FROM loom.chunks",
    )
    assert len(rows) == 3 * len(CASES)
    assert all(r["words"] == r["split"] for r in rows)
    joined = {"non-ascii", "chinese", "japanese", "thai", "glued"}
    assert {r["source_uri"] for r in rows if r["stored"]} == {
        f"{prefix}/{name}" for prefix in ("before", "between", "after") for name in joined
    }


def test_a_length_stored_before_the_word_split_is_rewritten_by_materialize() -> None:
    """Fails when the word split's migration rewrites stored lengths itself (a mutation
    of every chunk at boot), or when `MATERIALIZE COLUMN` leaves a stored length of the
    old split: a chunk written between the two migrations counts a run of a script
    written without spaces as one word until the operator's mutation rewrites it."""
    between = "SELECT source_uri, doc_len FROM loom.chunks WHERE source_uri LIKE 'between/%'"
    held = {r["source_uri"]: r["doc_len"] for r in run(_setup(), between)}
    assert held["between/chinese"] == 1 and held["between/japanese"] == 2
    assert held["between/plain"] == CASES["plain"][2]
    rewritten = run(
        [*_setup(), MATERIALIZE_LENGTH.replace("mutations_sync = 0", "mutations_sync = 2")],
        between,
    )
    assert {r["source_uri"]: r["doc_len"] for r in rewritten} == {
        f"between/{name}": words for name, (_, _, words) in CASES.items()
    }
