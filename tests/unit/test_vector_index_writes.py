"""The index row of a chunk goes in before the chunk, in every statement that makes a
chunk live (`server/knowledge/app/chunk_writes.py`), through a recording client.

A defect these fail on: a chunk written with no index row to a namespace whose method is
`hnsw`, a chunk written after its index insert failed, an index insert that builds its
graph inside the write, an index row for a vector the index cannot hold, an index row
that drops a chunk's identity columns, a re-flagged copy that indexes a chunk its flags
hide, an index turned on by a state nobody could read, the index rows of a write that an
erasure overtook left in a namespace with no index, a drop that emptied an index turned
on meanwhile with no reset after it, a drop of an index turned off that a search may
still read, an erased write that asks for no rebuild of an index turned off that may be
turned on again before its drop, or that asks again for a graph of the class default no
one asks for, and a reset or an erased write's state read that misses a row another
replica wrote. CH-free; the statements run on a real ClickHouse in
tests/integration/test_vector_index_writes.py.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from server.core import governance_journal
from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError
from server.core.governance_journal import GovernanceBypass
from server.core.schema import vector_index_ddl
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.erasure.app import saga_steps
from server.identity.app import retention_stamp
from server.knowledge.app import chunk_writes
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import vector_index as vector_index_repo

MODEL, WIDTH = "fake-ngram-4", 4
WRITTEN_AT = datetime(2026, 1, 2, 3, 4, 5)
S = index_state.sql(DOCUMENT_INDEX)


class _Embedder:
    model_name, dim = MODEL, WIDTH


class _CH:
    """Records every statement in order, with its settings; answers the state read
    with `state`, the read of the declared index with one `width` wide and the read of
    a namespace's index partitions with `partitions`, and fails the statements whose
    text or table holds `failing`. `state_reads` holds, for each state read, whether it
    ran with sequential consistency. Once the partitions are read the state becomes
    `state_after_partitions`, when that is set."""

    _client = object()  # connected, as the state cache checks

    def __init__(
        self, state: list[dict[str, Any]] | Exception, failing: str = "", width: int = WIDTH
    ) -> None:
        self.state, self.failing, self.width = state, failing, width
        self.partitions: list[str] = []
        self.state_after_partitions: list[dict[str, Any]] | Exception | None = None
        self.state_reads: list[bool] = []
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
        self.rows: dict[str, list[dict[str, Any]]] = {}

    def _record(self, kind: str, text: str, params: Any, settings: Any) -> None:
        self.calls.append((kind, text, dict(params or {}), dict(settings or {})))
        if self.failing and self.failing in text:
            raise RuntimeError("the statement failed")

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._record("read", sql, params, None)
        if "FROM loom.chunk_vector_state" in sql:
            self.state_reads.append(sequential_reads_active())
            if isinstance(self.state, Exception):
                raise self.state
            return self.state
        if "_partition_id" in sql:
            if self.state_after_partitions is not None:
                self.state = self.state_after_partitions
            return [{"partition_id": p, "n": 3} for p in self.partitions]
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._record("read", sql, params, None)
        if "system.data_skipping_indices" in sql:
            return {"type_full": vector_index_ddl.index_type(self.width)} if self.width else None
        return {"here": 1, "there": 1}  # a move's count of what it copied

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self._record("execute", sql, params, settings)

    async def insert(self, table: str, rows: Any, settings: Any = None, **_: Any) -> None:
        self._record("insert", table, None, settings)
        self.rows.setdefault(table, []).extend(dict(r) for r in rows)

    def writes(self) -> list[str]:
        """The table each write statement targets, in order, but the copy rows each chunk
        write inserts first (`test_chunk_copy_writes`)."""
        out = []
        for kind, text, _, _ in self.calls:
            if kind == "insert" and text != "loom.chunk_ivf":
                out.append(text)
            elif kind == "execute" and not text.startswith("INSERT INTO loom.chunk_ivf "):
                out.append(text.split()[2] if text.startswith("INSERT INTO") else text.split()[0])
        return out

    def executed(self) -> list[tuple[str, str, Any, Any]]:
        """The statements sent by `execute`, but the copy rows' (`writes`)."""
        return [
            c
            for c in self.calls
            if c[0] == "execute" and not c[1].startswith("INSERT INTO loom.chunk_ivf ")
        ]


def _method(namespace: str, value: str = vi.HNSW) -> dict[str, Any]:
    return {"namespace": namespace, "slot": "method", "value": value, "detail": "{}"}


def _chunk(namespace: str = "docs", idx: int = 0, **over: Any) -> dict[str, Any]:
    row = {
        "org": "o",
        "namespace": namespace,
        "source_uri": "doc://a",
        "chunk_idx": idx,
        "content": "text",
        "doc_version": 7,
        "embedding_model": MODEL,
        "embedding_dim": WIDTH,
        "embedding": [0.5] * WIDTH,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "actor": "user:alice",
        "source_class": "user",
        "created_at": WRITTEN_AT,
    }
    return {**row, **over}


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    def _install(ch: _CH) -> _CH:
        index_state.reset_cache()
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr(chunk_writes, "get_embedder", lambda: _Embedder())
        return ch

    yield _install
    index_state.reset_cache()


@pytest.mark.copy_rows
async def test_the_index_row_is_inserted_before_the_chunk(install: Any) -> None:
    """A namespace whose method is `hnsw` gets the index row first, in an insert that
    leaves the graph to a merge; the row is the chunk's key, identity, vector and time,
    which its expiry counts from."""
    ch = install(_CH([_method("docs")]))
    rows = [_chunk(idx=0), _chunk(idx=1)]

    assert await chunk_writes.insert_chunks(rows) == 2  # type: ignore[arg-type]

    assert ch.writes() == ["loom.chunk_vectors", "loom.chunks"]
    inserted = [table for kind, table, _, _ in ch.calls if kind == "insert"]
    assert inserted == ["loom.chunk_ivf", "loom.chunk_vectors", "loom.chunks"]
    index_insert = next(c for c in ch.calls if c[1] == "loom.chunk_vectors")
    assert index_insert[3]["materialize_skip_indexes_on_insert"] == 0
    assert index_insert[3]["async_insert"] == 0
    assert ch.rows["loom.chunk_vectors"] == [
        {
            "org": "o",
            "namespace": "docs",
            "embedding_model": MODEL,
            "source_uri": "doc://a",
            "chunk_idx": idx,
            "doc_version": 7,
            "agent": "writer",
            "user_id": "alice",
            "session_id": "s1",
            "embedding": [0.5] * WIDTH,
            "created_at": WRITTEN_AT,
        }
        for idx in (0, 1)
    ]
    assert ch.rows["loom.chunks"] == rows


async def test_a_failed_index_insert_fails_the_write_and_no_chunk_is_inserted(
    install: Any,
) -> None:
    ch = install(_CH([_method("docs")], failing="loom.chunk_vectors"))
    with pytest.raises(BackendUnavailableError) as refused:
        await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert refused.value.status_code == 503
    assert str(refused.value) == (
        "The namespace's vector index could not be written. Retry, or set the namespace's "
        "document vector search method to brute_force."
    )
    assert "loom.chunks" not in ch.writes() and "loom.chunks" not in ch.rows


async def test_a_namespace_without_the_method_inserts_chunks_only(install: Any) -> None:
    """No method row, a `brute_force` row and another namespace's `hnsw` row all leave
    the write as one chunk insert; the state is read once for the three batches, and
    the declared index once, with it."""
    ch = install(_CH([_method("docs", vi.BRUTE_FORCE), _method("other")]))
    for namespace in ("docs", "plain", "docs"):
        await chunk_writes.insert_chunks([_chunk(namespace)])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"] * 3
    assert [c[1] for c in ch.calls if c[0] == "read"] == [
        S.state,
        vector_index_ddl.DECLARED,
    ]

    # an org with no `hnsw` namespace reads its state alone
    ch = install(_CH([_method("docs", vi.BRUTE_FORCE)]))
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert [c[1] for c in ch.calls if c[0] == "read"] == [S.state]


async def test_rows_of_another_model_or_width_get_no_index_row(install: Any) -> None:
    """A partition holds one model, and a part that holds a vector of another width
    than the index's cannot be merged into a part with a graph: such a chunk is written
    without an index row."""
    ch = install(_CH([_method("docs")]))
    rows = [
        _chunk(idx=0),
        _chunk(idx=1, embedding_model="older-model"),
        _chunk(idx=2, embedding_dim=2, embedding=[0.5, 0.5]),
        _chunk(idx=3, embedding=[0.5]),  # a vector shorter than the width it declares
        _chunk("plain", idx=4),  # a namespace without the method, in the same batch
    ]
    await chunk_writes.insert_chunks(rows)  # type: ignore[arg-type]
    assert [r["chunk_idx"] for r in ch.rows["loom.chunk_vectors"]] == [0]
    assert len(ch.rows["loom.chunks"]) == 5

    # a batch with no row the index holds issues no index insert
    ch = install(_CH([_method("docs")]))
    await chunk_writes.insert_chunks([_chunk(embedding_model="older-model")])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]


async def test_an_index_declared_for_another_width_gets_no_row(install: Any) -> None:
    """The width is the declared index's, not the serving model's. Where the two
    differ a batch of the serving width takes no index row, and a move and a restore
    select rows of the declared width only. Where the table holds no index, no index
    statement runs at all."""
    move = dict(revision=3, upto_version=9, to_namespace="docs", to_version=11, to_revision=4)
    at = datetime(2026, 1, 2, 3, 4, 5)

    ch = install(_CH([_method("docs")], width=WIDTH * 2))
    await chunk_writes.insert_chunks([_chunk(idx=0), _chunk(idx=1)])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"] and len(ch.rows["loom.chunks"]) == 2
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **move)
    await chunk_writes.unretire("o", "docs", "doc://a", [5], at)
    dims = [c[2]["dim"] for c in ch.calls if "INSERT INTO loom.chunk_vectors" in c[1]]
    assert dims == [WIDTH * 2, WIDTH * 2]
    for statement in (vector_index_repo.COPY_REVISION, vector_index_repo.FILL_VERSIONS):
        # the vector is the copy row's, of the declared width
        assert "embedding_dim = {dim:UInt16}" in statement
        assert "length(c.embedding) = k.embedding_dim" in statement

    ch = install(_CH([_method("docs")], width=0))
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **move)
    await chunk_writes.unretire("o", "docs", "doc://a", [5], at)
    assert ch.writes() == ["loom.chunks", "loom.chunks", "DELETE"]


async def test_the_declared_width_is_read_with_the_state_and_kept_as_long(install: Any) -> None:
    """One read of the declared index per org and cache period, whatever number of
    writes: the move's copy and the restore's fill carry the width it returned."""
    ch = install(_CH([_method("docs")]))
    move = dict(revision=3, upto_version=9, to_namespace="docs", to_version=11, to_revision=4)
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **move)
    ch.width = WIDTH * 2  # declared again since: not read before the cache period ends
    await chunk_writes.unretire("o", "docs", "doc://a", [5], datetime(2026, 1, 2, 3, 4, 5))
    dims = [c[2]["dim"] for c in ch.calls if "INSERT INTO loom.chunk_vectors" in c[1]]
    assert dims == [WIDTH, WIDTH]
    assert [c[1] for c in ch.calls if c[0] == "read"].count(vector_index_ddl.DECLARED) == 1


async def test_a_move_copies_the_index_rows_first(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy into a namespace whose method is `hnsw` writes the index rows of the
    copied chunks first, inside ClickHouse, under the key the copy gives them, with the
    target's retention stamps and the time the chunk copy gives its rows: the two expire
    together."""

    async def stamps(keys: set[tuple[str, str]], **_: Any) -> dict[Any, Any]:
        return {key: retention_stamp.Stamp(30, 90, 7, 0.0) for key in keys if key[1] == "dst"}

    monkeypatch.setattr(retention_stamp, "stamps", stamps)
    ch = install(_CH([_method("dst")]))
    move = dict(revision=3, upto_version=9, to_namespace="dst", to_version=11, to_revision=4)

    assert await chunk_writes.copy_revision("o", "src", "doc://a", **move)

    assert ch.writes() == ["loom.chunk_vectors", "loom.chunks"]
    kind, sql, params, settings = ch.executed()[0]
    assert sql == vector_index_repo.COPY_REVISION
    assert sql.startswith("INSERT INTO loom.chunk_vectors ") and " FROM loom.chunk_ivf " in sql
    # one row a chunk, the newest ingestion's: the choice is the statement's
    assert " ORDER BY chunk_idx, doc_version DESC LIMIT 1 BY chunk_idx) AS k " in sql
    assert settings["materialize_skip_indexes_on_insert"] == 0
    created_at = params.pop("created_at")
    assert params == {
        "org": "o",
        "ns": "src",
        "uri": "doc://a",
        "rev": 3,
        "v": 9,
        "to_ns": "dst",
        "to_v": 11,
        "model": MODEL,
        "dim": WIDTH,
        "rd": 30,
        "ord": 90,
        "wd": 7,
    }
    chunk_copy = ch.executed()[1]
    assert chunk_copy[2]["created_at"] == created_at and created_at.microsecond == 0
    assert (chunk_copy[2]["rd"], chunk_copy[2]["ord"], chunk_copy[2]["wd"]) == (30, 90, 7)

    # the place it leaves has the method, the place it goes has not: chunks only
    ch = install(_CH([_method("src")]))
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **move)
    assert ch.writes() == ["loom.chunks"]

    # a failed index copy fails the move's copy before any chunk is copied
    ch = install(_CH([_method("dst")], failing="INSERT INTO loom.chunk_vectors"))
    with pytest.raises(BackendUnavailableError, match="could not be written"):
        await chunk_writes.copy_revision("o", "src", "doc://a", **move)
    assert ch.writes() == ["loom.chunk_vectors"]


async def test_a_reflagged_copy_indexes_the_chunks_its_flags_leave_visible(install: Any) -> None:
    """A copy in place with flags writes the index rows of the chunks the flags show,
    whatever the copied rows held, then the chunks with the flags read by `chunk_idx`:
    a chunk the flags do not name is written hidden. The count of what landed reads
    the copy's version only, so a copy into its own namespace is not counted twice."""
    ch = install(_CH([_method("docs")]))
    flags = chunks_repo.ChunkFlags(
        idx=(0, 1, 2), reason=("", "css_hidden", ""), passage=("", "p" * 64, ""), hidden=(0, 1, 0)
    )
    copy = dict(revision=3, upto_version=9, to_namespace="docs", to_version=11, to_revision=3)

    assert await chunk_writes.copy_revision("o", "docs", "doc://a", **copy, flags=flags)

    assert ch.writes() == ["loom.chunk_vectors", "loom.chunks"]
    index, chunks = ch.executed()
    assert index[1] == vector_index_repo.COPY_REVISION_SHOWN
    assert "has({shown:Array(UInt32)}, chunk_idx)" in index[1] and "hidden = 0" not in index[1]
    assert index[2]["shown"] == [0, 2]
    assert (
        chunks[2].items()
        >= {
            "f_idx": [0, 1, 2],
            "f_reason": ["", "css_hidden", ""],
            "f_passage": ["", "p" * 64, ""],
            "f_hidden": [0, 1, 0],
        }.items()
    )
    assert "indexOf({f_idx:Array(UInt32)}, chunk_idx) = 0, toUInt8(1)," in chunks[1]
    count = next(c[1] for c in ch.calls if c[0] == "read" and "countIf" in c[1])
    assert "countIf(namespace = {ns:String} AND doc_version <= {v:UInt64}) AS here" in count
    assert "countIf(namespace = {to_ns:String} AND doc_version = {to_v:UInt64}) AS there" in count

    # a move carries no flags: the copied rows' own flag decides the index rows
    ch = install(_CH([_method("docs")]))
    assert await chunk_writes.copy_revision("o", "src", "doc://a", **copy)
    index, chunks = ch.executed()
    assert index[1] == vector_index_repo.COPY_REVISION and "shown" not in index[2]
    assert "f_idx" not in chunks[2] and "indexOf" not in chunks[1]


@pytest.mark.parametrize("days", [0, 30])
async def test_a_restore_fills_the_index_rows_before_it_unretires(
    install: Any, monkeypatch: pytest.MonkeyPatch, days: int
) -> None:
    """The restored ingestions' index rows are filled from `loom.chunks` before their
    supersession rows are deleted: between the two the version is not live yet. In a
    namespace whose rows expire, the fill leaves out the chunks past their expiry, as a
    build's does: their rows would be overdue on arrival."""

    async def index_ttl_days(table: str, scopes: Any) -> dict[tuple[str, str], int]:
        assert table == DOCUMENT_INDEX.index_table
        return dict.fromkeys(scopes, days)

    monkeypatch.setattr(retention_stamp, "index_ttl_days", index_ttl_days)
    ch = install(_CH([_method("docs")]))
    at = datetime(2026, 1, 2, 3, 4, 5)

    await chunk_writes.unretire("o", "docs", "doc://a", [5, 6], at)

    assert ch.writes() == ["loom.chunk_vectors", "DELETE"]
    kind, sql, params, settings = next(c for c in ch.calls if c[0] == "execute")
    fill = vector_index_repo.FILL_VERSIONS_UNEXPIRED if days else vector_index_repo.FILL_VERSIONS
    assert sql == fill
    assert settings["materialize_skip_indexes_on_insert"] == 0
    assert params == {
        "org": "o",
        "ns": "docs",
        "uri": "doc://a",
        "vs": [5, 6],
        "model": MODEL,
        "dim": WIDTH,
        **({"days": days} if days else {}),
    }
    # only what the index lacks, and no chunk an erasure stamped
    assert "NOT IN (SELECT chunk_idx, doc_version FROM loom.chunk_vectors" in sql
    assert "doc_superseded_at IS NULL" in sql

    # a failed fill leaves the version retired
    ch = install(_CH([_method("docs")], failing="INSERT INTO loom.chunk_vectors"))
    with pytest.raises(BackendUnavailableError, match="could not be written"):
        await chunk_writes.unretire("o", "docs", "doc://a", [5], at)
    assert ch.writes() == ["loom.chunk_vectors"]

    # a namespace without the method: the un-retirement alone
    ch = install(_CH([]))
    await chunk_writes.unretire("o", "docs", "doc://a", [5], at)
    assert ch.writes() == ["DELETE"]


async def test_an_unreadable_state_writes_no_index_row(install: Any) -> None:
    """A state that cannot be read never turns an index on, and is not cached: the
    next write reads it again."""
    ch = install(_CH(RuntimeError("no state")))
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]

    ch.state = [_method("docs")]
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks", "loom.chunk_vectors", "loom.chunks"]

    # a client that has not connected is as unreadable
    ch = install(_CH([_method("docs")]))
    ch._client = None  # type: ignore[assignment]
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.writes() == ["loom.chunks"]


async def test_an_index_insert_names_the_batchs_own_org(install: Any) -> None:
    """The state is read for the org of the batch's rows, and another org's `hnsw`
    namespace of the same name turns nothing on."""
    ch = install(_CH([_method("docs")]))
    await chunk_writes.insert_chunks([_chunk(org="other-org")])  # type: ignore[list-item]
    state_read = next(c for c in ch.calls if c[0] == "read")
    assert state_read[2] == {"org": "other-org"}
    assert all(r["org"] == "other-org" for r in ch.rows["loom.chunk_vectors"])


async def test_a_reset_after_an_erasure_is_written_only_where_an_index_is(install: Any) -> None:
    ch = install(_CH([_method("docs")]))
    await chunk_writes.reset_after_erasure("o", "plain")
    assert ch.writes() == []
    await chunk_writes.reset_after_erasure("o", "docs")
    kind, sql, params, settings = next(c for c in ch.calls if c[0] == "execute")
    assert sql == S.write_reset
    assert params["org"] == "o" and params["ns"] == ["docs"]
    assert params["detail"] == '{"reason": "erasure"}'
    # its read of the slot's newest row sees a row another replica wrote
    assert settings == index_state.STATE_WRITE_SETTINGS
    assert settings == {"select_sequential_consistency": 1}

    # an unreadable state fails closed: the reset is requested
    ch = install(_CH(RuntimeError("no state")))
    await chunk_writes.reset_after_erasure("o", "plain")
    assert ch.writes() == ["loom.chunk_vector_state"]

    # a request that cannot be written is logged: the write it follows keeps its answer
    ch = install(_CH([_method("docs")], failing="INSERT INTO loom.chunk_vector_state"))
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.writes() == ["loom.chunk_vector_state"]


async def test_a_namespace_with_no_index_loses_the_rows_an_overtaken_write_left(
    install: Any,
) -> None:
    """A namespace erasure deletes the state rows, and a method can be turned off: a
    write that held the older state put its index rows in first, and no rebuild would
    remove them. The state is read again, not taken from the cache, and where the
    namespace has no index its partitions of the index table are dropped."""
    ch = install(_CH([_method("docs")]))
    assert await index_state.indexed_namespaces(DOCUMENT_INDEX, "o") == frozenset(
        {"docs"}
    )  # cached
    ch.state, ch.partitions = [], ["0af3"]  # the erasure deleted the namespace's state

    await chunk_writes.reset_after_erasure("o", "docs")

    assert ch.writes() == ["ALTER"]
    kind, sql, params, _ = next(c for c in ch.calls if c[0] == "execute")
    assert sql.startswith("ALTER TABLE loom.chunk_vectors DROP PARTITION ID ")
    assert params == {"partition_id": "0af3"}
    partitions_read = next(c for c in ch.calls if "_partition_id" in c[1])
    assert partitions_read[2] == {"org": "o", "ns": "docs"}  # the namespace's own, no other
    # what it read is what the next write is served
    assert await index_state.indexed_namespaces(DOCUMENT_INDEX, "o") == frozenset()

    # a method that was turned off, once the build has dropped the index and written
    # `off`, the same; a namespace that holds no row, no statement
    turned_off = _method("docs", vi.BRUTE_FORCE)
    ch = install(_CH([turned_off, {**turned_off, "slot": "build", "value": vi.OFF}]))
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.writes() == []
    assert any("_partition_id" in c[1] for c in ch.calls)

    # a method turned off whose index the build has still to drop: a search that read
    # the method as `hnsw` may still read the index, so its rows stay for that drop.
    # The reset is written: turned on again before that drop, the index is built again
    for build_row in ([], [{**turned_off, "slot": "build", "value": vi.READY}]):
        ch = install(_CH([turned_off, *build_row]))
        ch.partitions = ["0af3"]
        await chunk_writes.reset_after_erasure("o", "docs")
        assert ch.writes() == ["loom.chunk_vector_state"]
        assert not any("_partition_id" in c[1] for c in ch.calls)
        kind, sql, params, _ = ch.calls[-1]
        assert sql == S.write_reset
        assert params["ns"] == ["docs"] and params["detail"] == '{"reason": "erasure"}'

    # the other way: a method the cache has not seen yet takes the reset, and no drop
    ch = install(_CH([]))
    assert await index_state.indexed_namespaces(DOCUMENT_INDEX, "o") == frozenset()
    ch.state, ch.partitions = [_method("docs")], ["0af3"]
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.writes() == ["loom.chunk_vector_state"]

    # a drop that fails is logged: the write it follows keeps its answer
    ch = install(_CH([], failing="DROP PARTITION"))
    ch.partitions = ["0af3"]
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.writes() == ["ALTER"]

    # a method turned on while the drop ran: the drop emptied an index, which is asked
    # to be built again; a state that cannot be read after the drop is treated the same
    for after in ([_method("docs")], RuntimeError("no state")):
        ch = install(_CH([]))
        ch.partitions, ch.state_after_partitions = ["0af3"], after
        await chunk_writes.reset_after_erasure("o", "docs")
        assert ch.writes() == ["ALTER", "loom.chunk_vector_state"]
        kind, sql, params, _ = ch.calls[-1]
        assert sql == S.write_reset
        assert params["ns"] == ["docs"] and params["detail"] == '{"reason": "erasure"}'

    # another namespace's method turned on meanwhile: no reset of this one
    ch = install(_CH([]))
    ch.partitions, ch.state_after_partitions = ["0af3"], [_method("other")]
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.writes() == ["ALTER"]


async def test_a_graph_of_the_class_default_no_one_asks_for_is_left_to_the_builds_drop(
    install: Any,
) -> None:
    """A build row a pass wrote behind an erasure of the namespace's state names `hnsw`
    with no reset beside it, so it asks for no graph: no reset is written, which would ask
    for that graph again, and no partition is dropped, which a search that read the
    older state may still read. The build drops them (`disable`)."""
    detail = json.dumps({"method": vi.HNSW, "reset": 3})
    left = {"namespace": "docs", "slot": "build", "value": vi.BUILDING, "detail": detail}
    for state in ([left], [left, _method("docs", vi.DEFAULT)]):
        ch = install(_CH(state))
        ch.partitions = ["0af3"]
        await chunk_writes.reset_after_erasure("o", "docs")
        assert ch.writes() == [], state
        assert not any("_partition_id" in c[1] for c in ch.calls), state


async def test_an_overtaken_writes_rows_are_dropped_inside_the_erasure_fence_path(
    install: Any,
    monkeypatch: pytest.MonkeyPatch,
    census_guard: Callable[[Any], None],
    journal_path: Callable[[], str],
) -> None:
    """The partitions an overtaken write left in a namespace with no index are dropped
    with the erasure step's own statement, on the erasure fence's path, while the guard
    refuses a drop outside a journal path that holds the index table. Fails when the drop
    runs outside a path: its refusal is logged, so the rows stay, and a server counts a
    governance bypass."""
    ch = install(_CH([]))
    ch.partitions = ["0af3"]
    census_guard(ch)
    dropped_on: list[str] = []
    send = ch.execute

    async def execute(sql: str, *args: Any, **kw: Any) -> None:
        # By name: other paths hold the index table too, so the scope does not tell them apart.
        dropped_on.append(journal_path())
        await send(sql, *args, **kw)

    monkeypatch.setattr(ch, "execute", execute)

    await chunk_writes.reset_after_erasure("o", "docs")

    assert governance_journal.bypasses() == []
    assert dropped_on == ["erasure.fence"]
    assert ch.writes() == ["ALTER"]
    kind, sql, params, _ = next(c for c in ch.calls if c[0] == "execute")
    assert sql.startswith("ALTER TABLE loom.chunk_vectors DROP PARTITION ID ")
    assert params == {"partition_id": "0af3"}
    # Outside the write's take-back the guard refuses the same step's drop.
    with pytest.raises(GovernanceBypass, match="loom.chunk_vectors"):
        await saga_steps.drop_chunk_vectors_without_index("o", "docs")


@pytest.mark.parametrize("build", [vi.QUEUED, vi.CLUSTERING, vi.READY, vi.FAILED])
async def test_an_ivf_namespace_loses_the_rows_a_write_left_from_its_graph(
    install: Any, build: str
) -> None:
    """A namespace moved from `hnsw` to `ivf` holds no index once the move passed and the
    build dropped the graph's partitions and wrote the move's row `off`, whatever its
    `ivf` build then writes on the `build` row: a write that still held the `hnsw` state
    put a row in the index table, and the erasure's reset drops it at once. No other
    drop would ever come."""
    clusters = _method("docs", vi.IVF)
    ch = install(_CH([clusters, {**clusters, "slot": "build", "value": build}]))
    ch.partitions = ["0af3"]

    await chunk_writes.reset_after_erasure("o", "docs")

    assert ch.writes() == ["ALTER"]
    kind, sql, params, _ = next(c for c in ch.calls if c[0] == "execute")
    assert sql.startswith("ALTER TABLE loom.chunk_vectors DROP PARTITION ID ")
    assert params == {"partition_id": "0af3"}


async def test_state_writes_and_an_erased_writes_state_read_are_sequentially_consistent(
    install: Any,
) -> None:
    """A reset's version is one past the slot's newest row, and an erased write acts
    on the state as it is now: both hold across replicas only while the read sees a
    row another replica wrote. The cached read a chunk batch makes does not pay for
    that."""
    ch = install(_CH([_method("docs")]))
    await chunk_writes.insert_chunks([_chunk()])  # type: ignore[list-item]
    assert ch.state_reads == [False]
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.state_reads == [False, True]

    # the two reads around the drop of a namespace with no index
    ch = install(_CH([]))
    ch.partitions = ["0af3"]
    await chunk_writes.reset_after_erasure("o", "docs")
    assert ch.state_reads == [True, True]

    ch = install(_CH([_method("docs")]))
    await index_state.request_reset_every_index(DOCUMENT_INDEX, vi.RESET_REEMBED, actor="p")
    kind, sql, params, settings = next(c for c in ch.calls if c[0] == "execute")
    assert sql == S.write_reset_every_index
    assert params == {"detail": '{"reason": "reembed"}', "actor": "p"}
    assert settings == index_state.STATE_WRITE_SETTINGS
