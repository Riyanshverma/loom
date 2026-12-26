"""The statements of the memory chunk index, run on clickhouse-local against the tables as
schemas/schema.sql has them.

A defect these fail on: a fill that copies a tombstoned chunk, a chunk with no vector,
another model or width, or a chunk row under a newer one; a fill that copies a row twice;
a walk whose cursor skips or repeats a chunk; a dead row (a chunk row written again, a
tombstoned chunk, a key the source no longer holds) counted live, or a live row counted
dead; a recall check that compares the vector's own chunk; a search's candidates that
return a chunk once per row, or a stage 1 over them that ranks a revised chunk by the text
it replaced; a search's identity count that reads past the namespace.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index import warm
from server.core.vectors.index.domain import graph_read_settings
from server.memory.app.retrieval import chunks
from server.memory.store import chunk_vector_index as repo
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
_USE = ["USE loom"]
WIDTH = 3072
SPAN = {"org": "o", "ns": "n", "model": "m", "dim": WIDTH}

# One chunk row: its identity, its key, its version (`age` seconds after a fixed time),
# what the row predicate reads, and its vector, the unit vector along `axis` turned by
# `turn` towards the next axis. A chunk with no vector has `embedding_dim` 0 and the
# codec's placeholder width.
_ROW = (
    "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, chunk_index, "
    "content_sha256, content, embedding, embedding_model, embedding_dim, parent_memory_key, "
    "created_at, tombstoned_at) "
    "SELECT 'o', {ns:String}, {agent:String}, 'u', {session:String}, {index:UInt32}, "
    "leftPad({sha:String}, 64, '0'), 'text', "
    "arrayMap(i -> toFloat32(multiIf(i = {axis:UInt32}, 1, "
    "i = {axis:UInt32} + 1, {turn:Float32}, 0)), range(3072)), {model:String}, {dim:UInt16}, "
    "'parent', toDateTime('2026-01-01 00:00:00') + {age:UInt32}, if({tomb:Bool}, now(), NULL)"
)


class _Local:
    """The tables kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        tables = ("memory_chunks", "memory_chunk_vectors", "memory_chunk_vectors_staging")
        run(["SET enable_quantized_codec = 1", *(ddl(t) for t in tables)], "SELECT 1", path=path)

    def run(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return run(_USE, sql, params, path=self.path)

    def row(self, session: str, index: int, sha: str = "a", **over: Any) -> None:
        values = {
            "ns": "n",
            "agent": "a",
            "session": session,
            "index": index,
            "sha": sha,
            "model": "m",
            "dim": WIDTH,
            "axis": 0,
            "turn": 0.0,
            "age": 0,
            "tomb": False,
        }
        self.run(_ROW, **{**values, **over})


def _sha(text: str) -> str:
    return text.rjust(64, "0")


def _cursor(session: str, index: int, sha: str = "a") -> str:
    return json.dumps([session, index, _sha(sha)])


def _all() -> dict[str, str]:
    return {"after": "", "upto": _cursor("~", 0)}


def _params(after: str, upto: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {**SPAN, "after": repo._cursor(after)}
    if upto is not None:
        out["upto"] = repo._cursor(upto)
    return out


_INDEXED = (
    "SELECT session_id, chunk_index, toUInt32(created_at) - toUInt32(toDateTime("
    "'2026-01-01 00:00:00')) AS age, length(embedding) AS width "
    "FROM loom.memory_chunk_vectors ORDER BY session_id, chunk_index, created_at"
)


@needs_clickhouse
def test_the_fill_copies_the_live_chunk_rows_of_the_build_model_and_width_once(
    tmp_path: Path,
) -> None:
    ch = _Local(tmp_path)
    ch.row("s1", 0)
    ch.row("s1", 1)
    ch.row("s1", 1, age=60, axis=2)  # written again later: its newer row alone
    ch.row("s1", 2)
    ch.row("s1", 2, tomb=True)  # a tombstone at the chunk's own version: nothing copied
    ch.row("s1", 3, dim=0)  # no vector
    ch.row("s1", 4, model="m2")
    ch.row("s1", 5, ns="n2")
    ch.row("s2", 0, agent="b")
    params = _params("", _all()["upto"])
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 3
    ch.run(repo.FILL, **params, rows=2)  # the limit bounds a statement by rows
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 1
    ch.run(repo.FILL, **params, rows=9)
    ch.run(repo.FILL, **params, rows=9)  # run again, it copies nothing
    indexed = ch.run(_INDEXED)
    assert [(r["session_id"], int(r["chunk_index"]), int(r["age"])) for r in indexed] == [
        ("s1", 0, 0),
        ("s1", 1, 60),
        ("s2", 0, 0),
    ]
    assert {r["width"] for r in indexed} == {WIDTH}
    assert int(ch.run(repo.MISSING, **params)[0]["n"]) == 0


@needs_clickhouse
def test_a_walk_moves_along_the_cursor_and_counts_dead_rows(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    for index in (0, 1, 2):
        ch.row("s", index)
    ch.row("s", 2, sha="b", axis=3)  # a second chunk at one place
    end = ch.run(repo.BATCH_END, org="o", ns="n", model="m", after=repo._cursor(""), n=2)[0]
    assert end["upto"] == ["s", 1, _sha("a")] and int(end["n"]) == 2
    tail = ch.run(
        repo.BATCH_END, org="o", ns="n", model="m", after=repo._cursor(_cursor("s", 1)), n=9
    )[0]
    assert tail["upto"] == ["s", 2, _sha("b")] and int(tail["n"]) == 2
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    # Write chunk 0 again later (its index row dies), tombstone chunk 1 (dies), copy
    # chunk 2a's index row a second time, as a relabel's write does, and leave a key the
    # source no longer holds.
    ch.row("s", 0, age=60, axis=5)
    ch.row("s", 1, tomb=True)
    ch.run(
        "INSERT INTO loom.memory_chunk_vectors SELECT * FROM loom.memory_chunk_vectors "
        "WHERE chunk_index = 2 AND content_sha256 = {sha:String} "
        "SETTINGS materialize_skip_indexes_on_insert = 0",
        sha=_sha("a"),
    )
    ch.run(
        "INSERT INTO loom.memory_chunk_vectors (org, namespace, agent, session_id, "
        "embedding_model, chunk_index, content_sha256, created_at, embedding) SELECT 'o', 'n', "
        "'a', 't', 'm', 0, {sha:String}, now(), arrayMap(i -> toFloat32(i = 0), range(3072)) "
        "SETTINGS materialize_skip_indexes_on_insert = 0",
        sha=_sha("z"),
    )
    counted = ch.run(repo.COUNTS, **_params("", _cursor("s", 2, "b")))[0]
    assert {k: int(counted[k]) for k in ("n", "keys", "dead")} == {"n": 5, "keys": 4, "dead": 2}
    tail_counts = ch.run(repo.COUNTS_TAIL, **_params(_cursor("s", 2, "b")))[0]
    assert {k: int(tail_counts[k]) for k in ("n", "keys", "dead")} == {"n": 1, "keys": 1, "dead": 1}


@needs_clickhouse
def test_the_recall_check_leaves_the_vectors_own_chunk_out(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    ch.row("s", 0)
    ch.row("s", 1, turn=0.1)
    ch.row("s", 2, turn=0.5)
    ch.run(repo.FILL_STAGING, **_params("", _all()["upto"]), rows=9)
    ch.run(
        "INSERT INTO loom.memory_chunk_vectors_staging SELECT * FROM "
        "loom.memory_chunk_vectors_staging WHERE chunk_index = 0 "
        "SETTINGS materialize_skip_indexes_on_insert = 0"
    )  # the own chunk's row, which the staging table now holds twice
    version = int(ch.run(repo.SAMPLE_ONE_STAGING, org="o", ns="n", model="m")[0]["version"])
    of = repo._stored_params("o", "n", "m", ("s", 0, _sha("a"), version))
    rows = ch.run(repo.NEAREST_KEYS_STAGING, **of, c=160, k=20)
    assert [int(r["chunk_index"]) for r in rows] == [1, 2]
    exact = ch.run(repo.EXACT_NEIGHBOURS_STAGING, **of, dim=WIDTH, k=10)
    assert [int(r["chunk_index"]) for r in exact] == [1, 2]
    warmed = ch.run(warm.WARM_SQL.replace("{replicas}", f"({repo.WARM_EACH})"), **of, c=160)
    assert warmed == []  # the index table holds none of the staged rows
    probe = ch.run(repo.LOAD_PROBE_STAGING, **of, c=160)
    assert int(probe[0]["n"]) == 4
    sampled = ch.run(repo.SAMPLE_STAGING, org="o", ns="n", model="m", n=30)
    assert sorted(int(r["chunk_index"]) for r in sampled) == [0, 1, 2]
    keys = [repo._key(r) for r in sampled]
    held = ch.run(
        repo.HELD_KEYS_STAGING,
        org="o",
        ns="n",
        model="m",
        keys=[*keys, ("s", 9, _sha("a"), version)],
    )
    assert int(held[0]["n"]) == 3
    assert len(ch.run(repo.PARTITION_IDS_STAGING, org="o", ns="n", model="m")) == 1


@needs_clickhouse
def test_a_searchs_candidates_are_chunks_once_each(tmp_path: Path) -> None:
    """The candidates of a query fold a chunk row key's rows into one, at the nearer
    distance, with how many rows the graph gave of it."""
    ch = _Local(tmp_path)
    ch.row("s", 0)
    ch.row("s", 1, turn=0.5)
    ch.row("s", 2, axis=3)
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    ch.run(
        "INSERT INTO loom.memory_chunk_vectors SELECT * FROM loom.memory_chunk_vectors "
        "WHERE chunk_index = 0 SETTINGS materialize_skip_indexes_on_insert = 0"
    )
    query = [1.0] + [0.0] * (WIDTH - 1)
    rows = ch.run(repo.CANDIDATES, org="o", ns="n", model="m", q=query, c=3)
    assert [(int(r["chunk_index"]), int(r["n"])) for r in rows] == [(0, 2), (1, 1)]


@needs_clickhouse
def test_a_revised_chunk_is_ranked_by_its_own_text_while_its_old_row_stays(
    tmp_path: Path,
) -> None:
    """A chunk written again with another text at its index, as a long memory set again
    writes it, leaves the old text's index row until the audit. The candidates keep the
    two keys apart, each at the distance of its own text, and stage 1 over them, once the
    chunk rows' parts merged, ranks the live row by its own text: far from a query of
    the text it replaced."""
    ch = _Local(tmp_path)
    ch.row("s", 0, sha="a")
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    ch.row("s", 0, sha="a", age=1, tomb=True)
    ch.row("s", 0, sha="b", axis=3, age=1)
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    assert len(ch.run(_INDEXED)) == 2  # the old text's row stays
    query = [1.0] + [0.0] * (WIDTH - 1)
    found = run(
        _USE,
        repo.CANDIDATES,
        {"org": "o", "ns": "n", "model": "m", "q": query, "c": 3},
        path=tmp_path,
        settings=graph_read_settings(3, 3, 60),  # rescored, as a search reads it
    )
    assert [(r["sha"], float(r["distance"])) for r in found] == [(_sha("a"), 0.0), (_sha("b"), 1.0)]

    run([*_USE, "OPTIMIZE TABLE loom.memory_chunks FINAL"], "SELECT 1", path=tmp_path)
    keyed = {
        "g_sess": [r["session_id"] for r in found],
        "g_idx": [int(r["chunk_index"]) for r in found],
        "g_sha": [r["sha"] for r in found],
        "g_ident": [f"{r['session_id']}\x1f{r['chunk_index']}\x1f{r['sha']}" for r in found],
        "g_dist": [float(r["distance"]) for r in found],
    }
    ranked = ch.run(chunks._chunk_graph_sql(""), org="o", model="m", chunk_limit=10, **keyed)
    assert [(int(r["chunk_index"]), float(r["distance"])) for r in ranked] == [(0, 1.0)]


@needs_clickhouse
def test_a_searchs_counts_read_the_namespaces_rows(tmp_path: Path) -> None:
    """The base of a search's identity share is the namespace partition's rows, the count
    under the identity terms those of them the terms keep, and the dry run's price the
    chunk rows the graph takes."""
    ch = _Local(tmp_path)
    ch.row("s", 0)
    ch.row("s", 1, agent="b")
    ch.row("t", 0, agent="b")
    ch.row("s", 0, ns="n2")
    ch.run(repo.FILL, **_params("", _all()["upto"]), rows=9)
    of = {"org": "o", "ns": "n", "model": "m"}
    assert int(ch.run(repo.INDEX_ROWS, **of)[0]["n"]) == 3
    kept = repo.kept_sql(["agent = {agent:String}", "session_id = {session_id:String}"])
    assert int(ch.run(kept, **of, agent="b", session_id="s")[0]["n"]) == 1
    assert int(ch.run(repo.GRAPH_ROWS, **of, dim=WIDTH)[0]["n"]) == 3
