"""The memory chunk index: its spec and state rows, the rows a write copies, the plane the
memory worker runs, and how a search's chunk leg reads a namespace's chunk graph
(`memory_vector_leg.chunk_candidates`, `chunks._stage_one`), through fakes of the
state, the graph read and ClickHouse.

A defect these fail on: the spec's migration that is not the file creating both tables;
a chunk index that reads or writes the memory index's `build` or purge rows, or a
memory index that reads the chunk index's; a `build` row of the chunk index whose kept
graph is not seen, or one of the memory index's that counts a namespace as the chunk
index's; a copied row that is tombstoned, of another model or width, or that carries
the text; a relabelled chunk's second row left out of `worn`; a pass that does not
build both indexes in one budget, that always runs one index first, or that names the
chunk plane's outcomes as the memory plane's; a chunk write whose index rows are sent
after its chunks; a chunk graph that serves a namespace whose memory method is not
`hnsw`, whose chunk build is not ready or vouched for, a request whose terms keep few
of a chunk's parents, label removals, a page past the ceiling, a read that failed, or
identity bounds that keep a small share of the index; a chunk's revised text proposed
at the distance of the text it replaced; a stage 1 over the graph's chunks that reads
the vectors, keys a row by less than its text, loses the scan's terms, or serves a
short page while the graph had more to give.
"""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.erasure.app import saga_steps
from server.memory.app import vector_index_build
from server.memory.app.retrieval import chunks
from server.memory.app.retrieval import memory_vector_leg as leg
from server.memory.domain import chunk_vector_index as chunk_index
from server.memory.domain.search_types import SearchQuery
from server.memory.domain.vector_index import (
    CHUNK_INDEX_MIGRATION,
    DEAD_ROWS_SHARE,
    INDEX_SPECS,
    MEMORY_CHUNK_INDEX,
    MEMORY_INDEX,
    MEMORY_SPECS,
)
from server.memory.store import chunk_vector_index as chunk_repo
from server.memory.store import refusals
from server.observability import degradations
from server.settings import settings
from tests.unit.clickhouse_local import ddl

ROOT = Path(__file__).resolve().parents[2]
ORG, NS = "acme", "team"
CHUNK_BUILD = "build/memory/chunks"


# --- The spec and its state rows ---


def test_the_chunk_index_migration_is_the_file_that_creates_both_tables() -> None:
    (path,) = (ROOT / "schemas/migrations").glob(f"{CHUNK_INDEX_MIGRATION:03d}_*.sql")
    text = path.read_text()
    for table in (MEMORY_CHUNK_INDEX.index_table, MEMORY_CHUNK_INDEX.staging_table):
        assert f"CREATE TABLE IF NOT EXISTS {table}\n" in text
    assert MEMORY_CHUNK_INDEX.migration == MEMORY_CHUNK_INDEX.staging_migration
    assert MEMORY_CHUNK_INDEX.migration == CHUNK_INDEX_MIGRATION
    assert MEMORY_CHUNK_INDEX.state_table == MEMORY_INDEX.state_table
    assert MEMORY_SPECS == (MEMORY_INDEX, MEMORY_CHUNK_INDEX)
    assert set(MEMORY_SPECS) <= set(INDEX_SPECS)
    # The copy holds no text and no parent key: the source table decides what is served.
    create = ddl("memory_chunk_vectors")
    for column in ("content", "parent_memory_key", "tombstoned_at"):
        assert f"`{column}`" not in create
    assert "PARTITION BY (org, namespace, embedding_model)" in create


def test_the_chunk_index_owns_its_build_and_purge_rows_and_follows_the_method() -> None:
    assert [MEMORY_CHUNK_INDEX.slot(k) for k in (vi.METHOD, vi.RESET)] == ["method", "reset"]
    assert MEMORY_CHUNK_INDEX.slot(vi.BUILD) == CHUNK_BUILD
    assert MEMORY_CHUNK_INDEX.slot(vi.PURGE) == "purge/memory/chunks"
    assert MEMORY_INDEX.slot(vi.BUILD) == vi.BUILD and MEMORY_INDEX.slot(vi.PURGE) == vi.PURGE
    chunk_sql = index_state.sql(MEMORY_CHUNK_INDEX)
    memory_sql = index_state.sql(MEMORY_INDEX)
    assert f"slot = '{CHUNK_BUILD}'" in chunk_sql.build_states
    assert "slot = 'purge/memory/chunks'" in chunk_sql.build_states
    assert f"slot = '{vi.METHOD}'" in chunk_sql.build_states  # the shared method row
    assert "'purge/memory/chunks'" in chunk_sql.write_purge
    assert "'purge_due/memory/chunks'" in chunk_sql.write_purge_due
    assert "memory/chunks" not in memory_sql.build_states + memory_sql.write_purge


def test_the_chunk_scope_serving_hnsw_names_the_chunk_graph_table() -> None:
    values = index_state.SlotValues(
        {(NS, vi.METHOD): vi.HNSW, (NS, vi.BUILD): vi.READY, (NS, CHUNK_BUILD): vi.READY}
    )
    chunk = methods.method_from(values, NS, "memory", leg.CHUNK_SCOPE)
    assert (chunk.serving, chunk.table) == (vi.HNSW, MEMORY_CHUNK_INDEX.index_table)
    assert methods.method_from(values, NS, "memory").table == MEMORY_INDEX.index_table


def _state_row(slot: str, value: str, **detail: Any) -> dict[str, Any]:
    return {"namespace": NS, "slot": slot, "value": value, "detail": json.dumps(detail)}


def test_a_write_takes_the_targets_of_its_own_build_row() -> None:
    rows = [
        _state_row(vi.METHOD, vi.HNSW),
        _state_row(vi.BUILD, vi.READY, model="m", width=8),
        _state_row(CHUNK_BUILD, "filling", model="m", width=4),
    ]
    assert vi.build_targets(rows) == {NS: ("m", 8)}
    assert vi.build_targets(rows, MEMORY_CHUNK_INDEX.slot(vi.BUILD)) == {NS: ("m", 4)}
    assert vi.build_targets(rows[1:], CHUNK_BUILD) == {}  # no `hnsw` method row


def test_a_chunk_build_that_keeps_its_old_graph_is_seen_by_the_chunk_index_alone() -> None:
    kept = {"namespace": NS, "slot": CHUNK_BUILD, "value": "filling", "keeps_old_graph": 1}
    assert vi.keeps_old_graph(kept, CHUNK_BUILD) and not vi.keeps_old_graph(kept)
    assert not vi.keeps_old_graph({**kept, "value": vi.READY}, CHUNK_BUILD)
    assert index_state.SlotValues.of_rows([kept], CHUNK_BUILD).serving_graphs == {(NS, CHUNK_BUILD)}
    assert index_state.SlotValues.of_rows([kept]).serving_graphs == frozenset()


@pytest.mark.asyncio
async def test_each_index_counts_a_namespace_indexed_by_its_own_build_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no `hnsw` method row, a namespace is indexed while its build keeps an old
    graph serving: the memory index's by its bare `build` row, the chunk index's by its
    own, whatever the other's says."""
    rows = [
        {"namespace": "memory-kept", "slot": vi.BUILD, "value": "filling", "keeps_old_graph": 1},
        {"namespace": "chunks-kept", "slot": CHUNK_BUILD, "value": "filling", "keeps_old_graph": 1},
    ]
    assert vi.indexed_namespaces(rows) == {"memory-kept"}
    assert vi.indexed_namespaces(rows, CHUNK_BUILD) == {"chunks-kept"}

    async def read_state(spec: Any, org: str) -> list[dict[str, Any]]:
        return rows

    async def declared_width(spec: Any, **_kw: Any) -> int:
        return 8

    monkeypatch.setattr(index_state, "read_state", read_state)
    monkeypatch.setattr(index_state, "declared_width", declared_width)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    # A connected client, as the state cache checks before it reads.
    monkeypatch.setattr("server.core.ch.get_client", lambda: SimpleNamespace(_client=object()))
    index_state.reset_cache()
    try:
        for spec, indexed in ((MEMORY_INDEX, "memory-kept"), (MEMORY_CHUNK_INDEX, "chunks-kept")):
            assert await index_state.indexed_namespaces(spec, ORG) == {indexed}
    finally:
        index_state.reset_cache()


# --- The rows a write copies ---


def _chunk(**over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "embedding_model": "m",
        "embedding_dim": 4,
        "embedding": [0.1, 0.2, 0.3, 0.4],
        "chunk_index": 2,
        "content_sha256": "f" * 64,
        "created_at": "2026-01-02 03:04:05",
        "parent_memory_key": "deploy_window",
        "content": "The deploy window opens on Tuesday.",
        "tombstoned_at": None,
        **over,
    }


def test_a_chunk_row_takes_one_index_row_of_its_identity_key_and_vector() -> None:
    (row,) = chunk_index.index_rows([_chunk()], targets={NS: ("m", 4)})
    assert tuple(row) == chunk_index.COPIED_COLUMNS
    assert "content" not in row and "parent_memory_key" not in row
    assert chunk_index.partition(row) == (ORG, NS, "m")


@pytest.mark.parametrize(
    "over",
    [
        {"tombstoned_at": "2026-01-02 03:04:06"},
        {"embedding_model": "other"},
        {"embedding_dim": 0, "embedding": []},
        {"embedding_dim": 3, "embedding": [0.1, 0.2, 0.3]},
        {"namespace": "elsewhere"},
        {"created_at": None},
    ],
    ids=["tombstoned", "model", "no-vector", "width", "no-build", "default-version"],
)
def test_a_chunk_row_the_build_does_not_name_takes_no_index_row(over: dict[str, Any]) -> None:
    assert chunk_index.index_rows([_chunk(**over)], targets={NS: ("m", 4)}) == []


def test_a_key_round_trips_and_a_row_held_twice_wears_the_index() -> None:
    assert chunk_index.parse_key(["s", 2, "f" * 64, 7]) == ("s", 2, "f" * 64, 7)
    with pytest.raises(ValueError):
        chunk_index.parse_key(["s", 2, "f" * 64])
    # A relabel writes a chunk again at its own `created_at`: a second row of one key.
    half = int(DEAD_ROWS_SHARE * 100)
    assert not chunk_index.worn({"n": 100, "keys": 100, "dead": half}, None)
    assert not chunk_index.worn({"n": 100, "keys": 90, "dead": half - 10}, None)
    assert chunk_index.worn({"n": 100, "keys": 90, "dead": half - 9}, None)
    assert chunk_index.worn({"n": 100, "keys": 100, "dead": half + 1}, None)


@pytest.mark.asyncio
async def test_a_chunk_write_sends_its_index_rows_before_its_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, list[dict[str, Any]]]] = []

    class _CH:
        async def insert(self, table: str, rows: list[dict[str, Any]], **_kw: Any) -> None:
            sent.append((table, rows))

    @contextlib.asynccontextmanager
    async def publication(*_a: Any, **_kw: Any):
        yield

    async def read_targets(_rows: Any) -> chunk_repo.Targets:
        return {ORG: {NS: ("m", 4)}}

    monkeypatch.setattr(refusals, "publication", publication)
    monkeypatch.setattr(refusals.chunk_vector_index, "read_targets", read_targets)
    rows = [_chunk(), _chunk(chunk_index=3, tombstoned_at="2026-01-02 03:04:06")]
    await refusals.insert_content_rows(_CH(), "loom.memory_chunks", rows)  # type: ignore[arg-type]
    assert [table for table, _ in sent] == [MEMORY_CHUNK_INDEX.index_table, "loom.memory_chunks"]
    assert [r["chunk_index"] for r in sent[0][1]] == [2]  # the tombstone takes none
    assert len(sent[1][1]) == 2


# --- Erasure ---


def test_each_saga_drops_the_chunk_index_after_the_chunks_it_copies() -> None:
    """Both sagas drop the chunk index's partitions once the chunks are gone, so no fill
    copies them back; a namespace erasure drops them before `memory_vectors.drop`
    deletes the state both indexes keep, whose chunk `build` row the drop's wait reads."""
    for saga in (saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS):
        order = [name for name, _ in saga]
        assert order.index("memory_chunks.tombstone") < order.index("memory_chunk_vectors.drop")
    order = [name for name, _ in saga_steps.NAMESPACE_STEPS]
    assert order.index("memory_chunk_vectors.drop") < order.index("memory_vectors.drop")


# --- The plane ---


@pytest.mark.asyncio
async def test_a_pass_builds_both_indexes_in_one_budget_each_first_in_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The index that goes second has what is left of the pass's budget: the two take
    turns going first, so neither waits behind the other's builds for more than a pass."""
    ran: list[tuple[Any, float | None]] = []

    async def run_once(plane: Any, *, started: float | None = None) -> dict[str, int]:
        ran.append((plane, started))
        return {"ready": 1} if plane is vector_index_build.MEMORY else {"ready": 2, "waiting": 1}

    monkeypatch.setattr(vector_index_build.build, "run_once", run_once)
    memory, chunks_plane = vector_index_build.MEMORY, vector_index_build.MEMORY_CHUNKS
    orders = []
    for _ in range(3):
        ran.clear()
        outcome = await vector_index_build.run_once()
        assert outcome == {"ready": 1, "chunks.ready": 2, "chunks.waiting": 1}
        (_, first), (_, second) = ran
        assert isinstance(first, float) and first == second  # one pass's budget
        orders.append(tuple(plane for plane, _ in ran))
    assert set(orders[:2]) == {(memory, chunks_plane), (chunks_plane, memory)}
    assert orders[2] == orders[0]
    assert chunks_plane.spec is MEMORY_CHUNK_INDEX and chunks_plane.store is chunk_repo
    assert chunks_plane.indexes == INDEX_SPECS


# --- A search's chunk graph ---


def _q(**over: Any) -> SearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "scope": "shared",
        "agent": "bot",
        "embedding_model": "m",
        "query_vec": [0.1] * 8,
        "top_k": 10,
    }
    return SearchQuery(**{**base, **over})


class _Verified:
    def __init__(self, why: str = "", rescored: int = 100) -> None:
        self.why, self.rescored = why, rescored
        self.states = {NS: self}

    def refusal(self, namespace: str, *, model: str, width: int) -> str:
        return self.why

    def rescored_rows(self) -> int:
        return self.rescored


# The texts of the count of the namespace's chunk index rows and of the count under the
# request's identity bounds.
ROWS = "SELECT count() AS n FROM loom.memory_chunk_vectors WHERE org = {org:String} "
BOUNDED = "AND user_id = {user_id:String}"


class _CountCH:
    """Answers the count of the namespace's index rows with `n` and the bounded count
    with `kept`, or raises `fail` at every count."""

    def __init__(self, n: int = 100, kept: int = 100, fail: Exception | None = None) -> None:
        self.n, self.kept, self.fail = n, kept, fail
        self.calls: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_kw: Any) -> list[dict[str, Any]]:
        self.calls.append(sql)
        if self.fail is not None:
            raise self.fail
        return [{"n": self.kept if BOUNDED in sql else self.n}]


# A chunk row key's content hash: one per text.
OLD, NEW = "a" * 64, "b" * 64
# The chunk row keys the graph proposes, as its read folds them: the first from two rows
# (a relabelled chunk), and two keys of one chunk, its text before a revision and after.
GRAPH_ROWS = [
    {"session_id": "s1", "chunk_index": 0, "sha": OLD, "distance": 0.1, "n": 2},
    {"session_id": "s2", "chunk_index": 3, "sha": OLD, "distance": 0.2, "n": 1},
    {"session_id": "s1", "chunk_index": 0, "sha": NEW, "distance": 0.3, "n": 1},
]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    """A namespace whose memory method row says `hnsw`, its chunk build `ready` and
    vouched for, and a chunk graph that proposes `GRAPH_ROWS`."""
    leg.reset_caches()
    held: dict[str, Any] = {
        "values": {(NS, vi.METHOD): vi.HNSW, (NS, CHUNK_BUILD): vi.READY},
        "verified": _Verified(),
        "rows": GRAPH_ROWS,
        "reads": [],
        "specs": [],
        "fail": None,
    }

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        held["specs"].append(spec)
        return index_state.SlotValues(held["values"])

    async def verified_states(spec: Any, org: str) -> Any:
        held["specs"].append(spec)
        return held["verified"]

    async def candidates(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        held["reads"].append({"org": org, "namespace": namespace, **kw})
        if held["fail"] is not None:
            raise held["fail"]
        return held["rows"]

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(index_state, "verified_states", verified_states)
    monkeypatch.setattr(leg.chunk_repo, "candidates", candidates)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    yield held
    leg.reset_caches()


async def _chunk_plan(q: SearchQuery, limit: int = 40, ch: Any = None) -> leg.ChunkPlan:
    return await leg.chunk_candidates(q, limit, ch=ch or _CountCH())


@pytest.mark.asyncio
async def test_a_ready_chunk_graph_proposes_each_key_at_its_own_distance_nearest_first(
    world: dict[str, Any],
) -> None:
    """A chunk's two texts are two keys: the revised one keeps its own distance, not the
    nearer one of the text it replaced."""
    plan = await _chunk_plan(_q())
    assert plan.chunks == (("s1", 0, OLD, 0.1), ("s2", 3, OLD, 0.2), ("s1", 0, NEW, 0.3))
    (read,) = world["reads"]
    count = min(
        vi.candidate_count(40, settings.vector_hnsw_rescore_multiplier),
        settings.vector_index_candidate_ceiling,
    )
    assert (read["org"], read["namespace"], read["model"], read["count"]) == (ORG, NS, "m", count)
    assert read["candidate_list"] == max(settings.vector_hnsw_ef_search, count)
    assert plan.full is False  # four rows of the count asked for
    assert set(world["specs"]) == {MEMORY_CHUNK_INDEX}


@pytest.mark.asyncio
async def test_a_graph_that_gave_every_candidate_asked_for_is_full(
    world: dict[str, Any],
) -> None:
    world["rows"] = [{**GRAPH_ROWS[0], "n": leg._chunk_count(40)}]
    assert (await _chunk_plan(_q())).full is True


@pytest.mark.parametrize(
    "values",
    [
        {},
        {(NS, vi.METHOD): "exact"},
        {(NS, vi.METHOD): vi.HNSW},
        # The memory index's build row is not the chunk index's.
        {(NS, vi.METHOD): vi.HNSW, (NS, vi.BUILD): vi.READY},
        {(NS, vi.METHOD): vi.HNSW, (NS, CHUNK_BUILD): "filling"},
    ],
    ids=["default", "exact", "unbuilt", "memory-build-only", "building"],
)
@pytest.mark.asyncio
async def test_a_namespace_no_chunk_graph_serves_is_scanned(
    world: dict[str, Any], values: dict
) -> None:
    world["values"] = values
    with degradations.scoped() as notes:
        assert await _chunk_plan(_q()) == leg.ChunkPlan() and world["reads"] == []
    assert notes == []  # how the method works, never a fallback


REMOVALS = label_scope.LabelScope(targets=(NS,), unheld={NS: ("restricted",)})


@pytest.mark.parametrize(
    "over",
    [
        {"run_id": "r1"},
        {"repo_tags": ("repo:acme/app",)},
        {"private_tag": "private:notes"},
        {"tags": ["deploy"]},
        {"label": REMOVALS},
    ],
    ids=["run", "repositories", "private-note", "required-tag", "removals"],
)
@pytest.mark.asyncio
async def test_a_request_whose_terms_the_graph_cannot_weigh_is_scanned(
    world: dict[str, Any], over: dict[str, Any]
) -> None:
    plan = await _chunk_plan(_q(**over))
    assert plan.chunks is None and world["reads"] == []


@pytest.mark.asyncio
async def test_an_excluded_tag_leaves_the_graph_serving(world: dict[str, Any]) -> None:
    """Stage 1 applies the exclusion to the graph's chunks: a page it leaves short falls to
    the scan."""
    plan = await _chunk_plan(_q(exclude_tags=["draft"]))
    assert plan.chunks is not None and len(world["reads"]) == 1


# The note a chunk graph that does not serve for a reason outside how the method works
# leaves in `degraded`.
NOTE = "memory.search: chunk_index_fallback ({})"


@pytest.mark.parametrize(
    ("verified", "noted"),
    [
        (None, [NOTE.format(vi.SKIP_UNVERIFIED)]),
        (_Verified(why=vi.SKIP_BUILDING), []),
        (_Verified(rescored=10**12), []),
    ],
    ids=["unverified", "refused", "merging"],
)
@pytest.mark.asyncio
async def test_a_chunk_graph_no_check_vouches_for_is_scanned(
    world: dict[str, Any], verified: Any, noted: list[str]
) -> None:
    world["verified"] = verified
    with degradations.scoped() as notes:
        plan = await _chunk_plan(_q())
    assert plan.chunks is None and world["reads"] == []
    assert notes == noted


@pytest.mark.asyncio
async def test_a_page_past_the_ceiling_is_scanned(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", 100)
    plan = await _chunk_plan(_q(), limit=101)
    assert plan.chunks is None and world["reads"] == []
    plan = await _chunk_plan(_q(), limit=100)
    assert plan.chunks is not None
    assert [read["count"] for read in world["reads"]] == [100]  # clamped, and served


@pytest.mark.asyncio
async def test_a_failed_graph_read_is_scanned_and_skipped_for_a_while(
    world: dict[str, Any],
) -> None:
    world["fail"] = RuntimeError("graph read failed")
    with degradations.scoped() as notes:
        assert (await _chunk_plan(_q())).chunks is None
    assert notes == [NOTE.format(vi.SKIP_FAILED)]
    world["fail"] = None
    with degradations.scoped() as notes:
        assert (await _chunk_plan(_q())).chunks is None and len(world["reads"]) == 1
    assert notes == [NOTE.format(vi.SKIP_FAILED)]
    # A supplemental leg's plan, as its fact statement's, notes nothing.
    with degradations.scoped() as notes:
        assert (await _chunk_plan(_q(reports_vector_leg=False))).chunks is None
    assert notes == []


@pytest.mark.parametrize(
    ("kept", "asked"),
    [(100, "base"), (50, "more"), (1, None)],
    ids=["all", "half", "few"],
)
@pytest.mark.asyncio
async def test_identity_bounds_are_weighed_by_their_share_of_the_index(
    world: dict[str, Any], kept: int, asked: str | None
) -> None:
    """A share below one asks the graph for more candidates, and one below the floor
    reads no graph."""
    ch = _CountCH(n=100, kept=kept)
    plan = await _chunk_plan(_q(user_id="u"), ch=ch)
    assert any(ROWS in sql and BOUNDED in sql for sql in ch.calls)
    assert all(sql.startswith(ROWS) for sql in ch.calls)  # the index's own rows
    counts = [read["count"] for read in world["reads"]]
    if asked is None:
        assert plan.chunks is None and counts == []
    else:
        assert (counts[0] > leg._chunk_count(40)) == (asked == "more"), counts


@pytest.mark.parametrize("n", [0, None], ids=["no-row", "failed"])
@pytest.mark.asyncio
async def test_a_count_that_found_no_row_or_failed_scans(
    world: dict[str, Any], n: int | None
) -> None:
    ch = _CountCH(n=0) if n == 0 else _CountCH(fail=RuntimeError("count failed"))
    plan = await _chunk_plan(_q(user_id="u"), ch=ch)
    assert plan.chunks is None and world["reads"] == []


def test_a_private_read_bounds_its_agent() -> None:
    terms, params = leg._chunk_identity(_q(scope="private", agent="bot", session_id="s1"))
    assert terms == ["agent = {agent:String}", "session_id = {session_id:String}"]
    assert params == {"agent": "bot", "session_id": "s1"}
    assert leg._chunk_identity(_q()) == ([], {})


# --- Stage 1 over the graph's chunks ---


class _StageCH:
    """Answers each statement with the next of `returns`, recording it."""

    def __init__(self, *returns: list[dict[str, Any]]) -> None:
        self.returns = list(returns)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_kw: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return self.returns.pop(0) if self.returns else []


def _planned(full: bool, *proposed: leg.GraphChunk) -> leg.ChunkPlan:
    return leg.ChunkPlan(proposed, full)


def _rows(*pairs: tuple[str, int]) -> list[dict[str, Any]]:
    return [
        {"session_id": s, "chunk_index": i, "parent_memory_key": "k", "distance": 0.1 * (n + 1)}
        for n, (s, i) in enumerate(pairs)
    ]


async def _search(monkeypatch: pytest.MonkeyPatch, plan: leg.ChunkPlan, ch: _StageCH) -> None:
    async def chunk_candidates(q: Any, limit: int, *, ch: Any) -> leg.ChunkPlan:
        return plan

    monkeypatch.setattr(chunks, "chunk_candidates", chunk_candidates)
    q = _q(scope="private", query_text="deploy window", top_k=5)
    await chunks._search_memory_chunks(ch, q, {"q": q.query_vec})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_stage_one_ranks_the_graphs_chunks_by_their_distance_without_the_vectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _StageCH(_rows(("s1", 0)), [])
    await _search(monkeypatch, _planned(False, ("s1", 0, NEW, 0.1), ("s2", 3, OLD, 0.2)), ch)
    (stage1, p1), (stage2, p2) = ch.calls
    assert "cosineDistance" not in stage1 and "c.embedding" not in stage1.split("FROM", 1)[0]
    # Each row is keyed, and ranked, by its text: a chunk's revised row takes no distance
    # of the text it replaced.
    keyed = (
        r"\(c\.session_id, c\.chunk_index, c\.content_sha256\)\s+IN arrayZip\("
        r"\{g_sess:Array\(String\)\}, \{g_idx:Array\(UInt32\)\},\s+"
        r"\{g_sha:Array\(FixedString\(64\)\)\}\)"
    )
    assert re.search(keyed, stage1)
    assert "toString(c.content_sha256))," in stage1  # the distance's key ends in the hash
    # The parents' reads are bound to the graph's chunks, and stage 1 keeps the scan's terms.
    assert "{g_sess:Array(String)}" in stage1.split("FROM loom.memory FINAL", 1)[1]
    for term in ("c.org = {org:String}", "c.tombstoned_at IS NULL", "c.agent = {agent:String}"):
        assert term in stage1
    assert (p1["g_sess"], p1["g_idx"], p1["g_sha"]) == (["s1", "s2"], [0, 3], [NEW, OLD])
    assert p1["g_ident"] == [f"s1\x1f0\x1f{NEW}", f"s2\x1f3\x1f{OLD}"]
    assert p1["g_dist"] == [0.1, 0.2]
    # Stage 2 is the keyed read of the candidates stage 1 kept, as for the scan.
    assert "FROM loom.memory_chunks AS c FINAL" in stage2
    assert (p2["cand_sess"], p2["cand_idx"]) == (["s1"], [0])


@pytest.mark.asyncio
async def test_a_short_page_of_a_full_graph_falls_to_the_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _StageCH(_rows(("s1", 0)), _rows(("s1", 0), ("s3", 1)), [])
    await _search(monkeypatch, _planned(True, ("s1", 0, OLD, 0.1)), ch)
    (graph, _), (scan, _), (stage2, p2) = ch.calls
    assert "{g_sess:Array(String)}" in graph
    assert "cosineDistance" in scan and "{g_sess" not in scan
    assert (p2["cand_sess"], p2["cand_idx"]) == (["s1", "s3"], [0, 1])


@pytest.mark.asyncio
async def test_a_graph_that_proposed_nothing_reads_no_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _StageCH()
    await _search(monkeypatch, _planned(False), ch)
    assert ch.calls == []


def test_the_graph_stage_one_keeps_the_scans_order_and_limit() -> None:
    sql = chunks._chunk_graph_sql("AND c.agent = {agent:String}")
    assert re.search(
        r"ORDER BY distance ASC, session_id, chunk_index\s+LIMIT \{chunk_limit:UInt32\}", sql
    )
    assert " FINAL" not in sql and "JOIN" not in sql
    assert "'\\x1f'" in sql  # the separator ClickHouse reads, not the byte itself
