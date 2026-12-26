"""`loom.chunk_terms_mv` writes each chunk's postings into `loom.chunk_terms`: one term
row per distinct word of 3 to 128 bytes with its count, and one chunk row that carries
the chunk's key. The migration's own statements run on clickhouse-local over the
production `loom.chunks` definition, and the stored counts and length are compared with
what the ranked lexical statement computes from the chunk's text."""

from __future__ import annotations

import random
import re
from pathlib import Path
from typing import Any

import pytest

from server.core import bm25
from server.knowledge.domain.chunk_terms import (
    TERM_MAX_BYTES,
    VERSION_ID_SQL,
    VIEW_SELECT_SQL,
    version_id_sql,
)
from server.knowledge.store import lexical
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    ROOT,
    ddl,
    ddl_less_vector_codec,
    migration,
    run,
)

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")

# Found by their names, so a renumbered file needs no edit here.
[_FILE] = sorted((ROOT / "schemas" / "migrations").glob("*_chunk_terms.sql"))
MIGRATION = _FILE.name
[_HIDDEN_FILE] = sorted((ROOT / "schemas" / "migrations").glob("*_hidden_text_marks.sql"))
QUERY = "ALTER TABLE loom.chunk_terms_mv MODIFY QUERY"
VECTOR_DIM = 3072
ACL_NAMESPACE = "acl-0123456789abcdef01234567"


def _latest_query() -> str:
    """The last statement of the migrations that sets the view's query."""
    files = (ROOT / "schemas" / "migrations").glob("*.sql")
    [*_, last] = sorted(
        (int(f.stem.split("_")[0]), f.name) for f in files if QUERY in f.read_text()
    )
    return [s for s in migration(last[1]) if s.startswith(QUERY)][-1]


def _statements() -> dict[str, str]:
    """The migration's statements by what each does, the hidden-text file's column of
    the postings, and the view's query as the last migration that sets it leaves it."""
    table, view, column, materialize = migration(MIGRATION)
    *_, hidden, _query = migration(_HIDDEN_FILE.name)
    return {
        "table": table,
        "view": view,
        "column": column,
        "materialize": materialize,
        "hidden": hidden,
        "query": _latest_query(),
    }


def postings_schema() -> list[str]:
    """The postings table and its view as the migrations leave them."""
    parts = _statements()
    return [parts["table"], parts["hidden"], parts["view"], parts["query"]]


def _hex(text: str) -> str:
    return text.encode().hex()


def _chunk(
    uri: str,
    text: str,
    *,
    context: str = "",
    idx: int = 0,
    namespace: str = "n",
    version: int = 7,
    user_id: str = "-",
    dim: int = VECTOR_DIM,
    erased: bool = False,
    hidden: int = 0,
) -> str:
    """One loom.chunks row as VALUES text; the bytes go as hex, so a control byte is
    stored as written. The vector itself stays empty: the view reads its width alone
    (`_chunks_table`)."""
    stamp = "now()" if erased else "NULL"
    return (
        f"('o', '{namespace}', '{uri}', {idx}, unhex('{_hex(text)}'), unhex('{_hex(context)}'), "
        f"'m', {dim}, {version}, '{user_id}', {stamp}, {hidden})"
    )


def _chunks_table() -> str:
    """The production `loom.chunks`, less its vector codec, which refuses the empty
    vector these rows carry."""
    return ddl_less_vector_codec("chunks")


def _setup(*chunks: str) -> list[str]:
    """The production chunk table, the postings table and view as the migrations leave
    them, then `chunks` in one insert that names neither a posting nor the lower-case
    columns."""
    return [
        _chunks_table(),
        *postings_schema(),
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "embedding_model, embedding_dim, doc_version, user_id, doc_superseded_at, hidden) "
        "VALUES " + ", ".join(chunks),
    ]


_STORED = (
    "SELECT namespace, term, version_id, chunk_idx, term_count, doc_len, shared, hidden, "
    "source_uri, doc_version, user_id FROM loom.chunk_terms "
    "ORDER BY namespace, version_id, chunk_idx, term"
)

# The parity alphabet: what `splitByNonAlpha` keeps inside a word (`~`, a control byte,
# digits, non-ASCII text), what it splits on (`_` among the punctuation), mixed case,
# words under three bytes, and runs of scripts written without spaces, which ICU splits
# into words.
_WORDS = (
    "alpha Beta GAMMA delta ~home config~backup ~ a\x01b x\x7fy snake_case __init__ k8s 2024 "
    "0x7f 3 ab a é naïve café 東京 данные straße Über ÉCOLE Ω "
    "这项研究将在明年发表。 東京で会議が開かれました วันนี้อากาศดีมาก"
).split(" ")
_SEPARATORS = (" ", "  ", "\n", "\t", ", ", ". ", "-", "/", "_", "(", ")", "!", ":")


def _random_text(rng: random.Random, words: int) -> str:
    return "".join(rng.choice(_WORDS) + rng.choice(_SEPARATORS) for _ in range(words))


def test_the_view_s_counts_and_length_equal_the_ranked_statement_s() -> None:
    """Fails when a posting holds another count than the ranked statement's
    `countEqual(words, tok)` for that token, when a chunk's stored length is not its
    `length(words)`, when a word of 3 to 128 bytes with a positive count has no posting,
    or when a posting names a word the statement does not count: a search that ranks
    from postings would then score another number than one that splits the text."""
    rng = random.Random(1189)
    chunks = [
        _chunk(
            f"doc{i // 3}",
            _random_text(rng, rng.randint(1, 40)),
            context=_random_text(rng, rng.randint(0, 4)),
            idx=i % 3,
        )
        for i in range(60)
    ]
    setup = _setup(*chunks)
    # The ranked statement's words, tf and length (`lexical.WORDS`, `lexical.score_sql`),
    # for every word any chunk holds.
    tfs = bm25.tf_array_sql("countEqual(words, tok)", "tokens")
    ranked = run(
        setup,
        f"""
        WITH (SELECT arrayDistinct(arrayFlatten(groupArray({lexical.WORDS})))
              FROM loom.chunks) AS tokens,
            {lexical.WORDS} AS words
        SELECT {VERSION_ID_SQL} AS version_id, chunk_idx, toUInt32(length(words)) AS dl,
            arrayFilter(p -> p.2 > 0, arrayZip(tokens, arrayMap(n -> toUInt32(n), {tfs})))
                AS counted
        FROM loom.chunks
        """,
    )
    assert len(ranked) == 60
    want_terms: dict[tuple[Any, int], dict[str, int]] = {}
    want_len: dict[tuple[Any, int], int] = {}
    shorter, longer = 0, 0
    for row in ranked:
        key = (row["version_id"], row["chunk_idx"])
        want_len[key] = row["dl"]
        want_terms[key] = {}
        for token, count in row["counted"]:
            size = len(token.encode())
            if size < bm25.MIN_TERM_LEN:
                shorter += 1
            elif size > TERM_MAX_BYTES:
                longer += 1
            else:
                want_terms[key][token] = count

    got_terms: dict[tuple[Any, int], dict[str, int]] = {key: {} for key in want_terms}
    got_len: dict[tuple[Any, int], set[int]] = {key: set() for key in want_terms}
    for row in run(setup, _STORED):
        key = (row["version_id"], row["chunk_idx"])
        got_len[key].add(row["doc_len"])
        if row["term"]:
            got_terms[key][row["term"]] = row["term_count"]
    assert got_terms == want_terms
    assert got_len == {key: {n} for key, n in want_len.items()}

    # The text held each class of the alphabet, so the equality above covers them.
    terms = {term for held in want_terms.values() for term in held}
    assert shorter > 0 and longer == 0
    assert any("~" in t for t in terms) and any("\x01" in t for t in terms)
    assert any(t.isdigit() for t in terms) and any(not t.isascii() for t in terms)
    assert "snake" in terms and "case" in terms and "snake_case" not in terms
    assert {"研究", "会議", "อากาศ"} <= terms and "这项研究将在明年发表。" not in terms
    assert any(count > 1 for held in want_terms.values() for count in held.values())


def test_a_word_above_128_bytes_is_not_a_term_and_counts_in_the_length() -> None:
    """Fails when a word longer than a term may be is stored as a posting (a corpus of
    hashes and encoded blobs would store each at its own length), when the longest word
    a term may be is left out, or when either is left out of the chunk's length, which
    the ranked statement counts."""
    longest, over = "x" * TERM_MAX_BYTES, "y" * (TERM_MAX_BYTES + 1)
    # Three bytes a character: 43 of them are 129 bytes. Hangul is written with spaces,
    # so the run stays one word.
    wide = "한" * 43
    rows = run(_setup(_chunk("doc", f"short {longest} {over} {wide} ab")), _STORED)
    assert {r["term"]: r["term_count"] for r in rows} == {"": 0, "short": 1, longest: 1}
    assert {r["doc_len"] for r in rows} == {5}


def test_a_run_written_without_spaces_is_stored_as_its_words() -> None:
    """Fails when a run of Chinese, Japanese or Thai text is stored as one posting, as
    `splitByNonAlpha` keeps it, so a search for a word inside it finds no chunk, or when
    a Latin word written against such a run with no space is not a posting of its own.
    Korean is written with spaces: its runs stay whole."""
    rows = run(
        _setup(
            _chunk("zh", "他补充道，这项研究将在明年发表。", context="使用ClickHouse存储"),
            _chunk("ja", "東京で会議が開かれました", idx=1),
            _chunk("th", "วันนี้อากาศดีมาก", idx=2),
            _chunk("ko", "회의는 내일 서울에서 열립니다", idx=3),
        ),
        _STORED,
    )
    by_chunk: dict[int, set[str]] = {}
    for row in rows:
        by_chunk.setdefault(row["chunk_idx"], set()).add(row["term"])
    assert {"研究", "明年", "发表", "补充", "使用", "clickhouse", "存储"} <= by_chunk[0]
    assert {"東京", "会議"} <= by_chunk[1] and {"อากาศ", "วัน", "มาก"} <= by_chunk[2]
    assert by_chunk[3] == {"", "회의는", "내일", "서울에서", "열립니다"}
    lengths = {r["chunk_idx"]: r["doc_len"] for r in rows if r["term"] == ""}
    assert lengths == {0: 9 + 3, 1: 9, 2: 5, 3: 4}


def test_the_chunk_row_carries_the_key_and_term_rows_do_not() -> None:
    """Fails when a term row stores the chunk's address, version or writer (a posting
    row would cost several times its bytes), when the chunk row lacks one of them (an id
    could not be mapped back to its chunk, and a user erasure could not find the user's
    postings), when `shared` is not `user_id = '-'`, when a row lacks its chunk's
    `hidden` (a default ranking would read a hidden chunk's postings), or when the chunk
    row is not the last row the view writes for a chunk."""
    setup = _setup(
        _chunk("guide/setup", "Install the server", context="Guide", idx=2, version=41),
        _chunk("notes/alice", "private note", user_id="alice", version=42, hidden=1),
    )
    rows = run(setup, _STORED)
    chunk_rows = {r["source_uri"]: r for r in rows if r["term"] == ""}
    assert set(chunk_rows) == {"guide/setup", "notes/alice"}
    shared, own = chunk_rows["guide/setup"], chunk_rows["notes/alice"]
    assert (shared["chunk_idx"], shared["doc_version"], shared["user_id"]) == (2, 41, "-")
    assert (shared["term_count"], shared["doc_len"], shared["shared"]) == (0, 4, 1)
    assert (own["chunk_idx"], own["doc_version"], own["user_id"]) == (0, 42, "alice")
    assert (own["term_count"], own["doc_len"], own["shared"]) == (0, 2, 0)

    term_rows = [r for r in rows if r["term"] != ""]
    assert sorted(r["term"] for r in term_rows) == [
        "guide",
        "install",
        "note",
        "private",
        "server",
        "the",
    ]
    assert {(r["source_uri"], r["doc_version"], r["user_id"]) for r in term_rows} == {("", 0, "")}
    by_id = {r["version_id"]: r["shared"] for r in term_rows}
    assert by_id == {shared["version_id"]: 1, own["version_id"]: 0}
    hidden = {(r["version_id"], r["hidden"]) for r in rows}
    assert hidden == {(shared["version_id"], 0), (own["version_id"], 1)}

    # The view's select in the order it writes: a chunk row closes its chunk's rows.
    written = run(setup, f"SELECT version_id, term FROM ({VIEW_SELECT_SQL})")
    for version_id in by_id:
        of_chunk = [r["term"] for r in written if r["version_id"] == version_id]
        assert of_chunk[-1] == "" and "" not in of_chunk[:-1]


def test_an_erased_or_textless_or_unembedded_chunk_writes_nothing() -> None:
    """Fails when a chunk an erasure stamped, one with no text, one with no vector or
    one of an access-list namespace gets postings: the ranked statement and the
    document-frequency views leave each out, so its postings would rank a chunk no
    search returns, and an erased chunk's words would be stored again. Also fails when a
    chunk whose words are all too short for a term loses its chunk row. The sentinel
    chunk of the same insert proves the view ran."""
    rows = run(
        _setup(
            _chunk("sentinel", "kept words"),
            _chunk("erased", "erased words", erased=True),
            _chunk("textless", "", context="Title Only"),
            _chunk("unembedded", "waiting for a vector", dim=0),
            _chunk("acl", "access list", namespace=ACL_NAMESPACE),
            _chunk("short", "a bc !! ~"),
        ),
        _STORED,
    )
    assert {(r["source_uri"], r["term"]) for r in rows if r["term"] == ""} == {
        ("sentinel", ""),
        ("short", ""),
    }
    assert sorted(r["term"] for r in rows if r["term"]) == ["kept", "words"]
    [short] = [r for r in rows if r["source_uri"] == "short"]
    assert (short["term_count"], short["doc_len"]) == (0, 3)


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def test_the_id_constant_is_the_view_s_and_the_supersession_column_s() -> None:
    """Fails when the view, the column of `loom.chunk_supersessions` and a statement
    that computes an id from bound values disagree on a version's id: a retired version
    would then not be excluded by its id, or a delete would name another version's
    postings. Also fails when the view the migrations leave is not the select the server
    holds."""
    parts = _statements()
    assert _flat(parts["query"]) == _flat(f"{QUERY} {VIEW_SELECT_SQL}")
    assert _flat(parts["column"]).endswith(f"`version_id` UInt64 MATERIALIZED {VERSION_ID_SQL}")
    assert VERSION_ID_SQL == "sipHash64(namespace, source_uri, doc_version)"
    assert Path(_FILE).read_text().count("sipHash64(") == 3  # the header, the view, the column

    column = f"`version_id` UInt64 MATERIALIZED {VERSION_ID_SQL}"
    assert column in ddl("chunk_supersessions")
    # The table as it was before the migration: the dump's, less the column.
    supersessions = re.sub(rf",\n\s+{re.escape(column)}", "", ddl("chunk_supersessions"))
    assert column not in supersessions
    setup = [
        *_setup(_chunk("guide/setup", "Install the server", version=41)),
        supersessions,
        # A row written before the column, then the migration's two statements, twice:
        # a boot that runs them again changes nothing.
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at) VALUES ('o', 'n', 'm', 'guide/setup', 41, now())",
        parts["column"],
        parts["materialize"] + " SETTINGS mutations_sync = 2",
        parts["column"],
    ]
    bound = version_id_sql("{ns:String}", "{uri:String}", "{v:UInt64}")
    [row] = run(
        setup,
        f"""
        SELECT
            (SELECT groupUniqArray(version_id) FROM loom.chunk_terms) AS stored,
            (SELECT groupUniqArray({VERSION_ID_SQL}) FROM loom.chunk_terms
             WHERE term = '') AS of_chunk_row,
            (SELECT groupUniqArray(version_id) FROM loom.chunk_supersessions) AS retired,
            [{bound}] AS of_values
        """,
        {"ns": "n", "uri": "guide/setup", "v": 41},
    )
    assert len(row["stored"]) == 1
    assert row["stored"] == row["of_chunk_row"] == row["retired"] == row["of_values"]
