"""The vector index memory budget: the block model of a graph's loaded bytes, the room
a build is admitted against, the builds in flight, and the part counts.

A defect these fail on: a model that drifts from the allocator's blocks (an item that
spans two blocks, a block that does not double, a node rounded up), a constant factor
in place of the blocks, a build admitted past the budget or its org's share, its own
graph counted twice, a move to a scan or to clusters that holds a build slot or leaves
the graph it keeps serving uncounted, a budget that reads 0 from an unread cache size, a
part's graph
counted at another width than its table declares, a part count that passes its bound,
and an `IndexSpec` whose graphs the budget does not count.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.core.schema import vector_index_ddl
from server.core.schema.replicated_mergetree import LEDGER_ENGINE_SQL
from server.core.schema.vector_index_ddl import INDEX_TABLES
from server.core.vectors.index import arena, budget
from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import CLASS_INDEXES
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
MiB = 1 << 20


def _reference(rows: int, dim: int, quantization: str, connections: int) -> int:
    """The allocator item by item: an item goes in the current block while it fits,
    else in a new block of twice the reserve, up to the largest."""
    vector = -(-arena.QUANTIZED_BYTES[quantization](dim) // 8) * 8
    node = arena.NODE_BYTES[connections]

    def reserve(item: int) -> tuple[int, int]:
        reserved = blocks = 0
        cap, free = 4 * MiB, 0
        for _ in range(rows):
            if free < item:
                cap = min(max(cap, 1 << (item - 1).bit_length()) * 2, 512 * MiB)
                reserved, blocks, free = reserved + cap, blocks + 1, cap - 16 - 1
            free -= item
        return reserved, blocks

    vectors, _ = reserve(vector)
    nodes, node_blocks = reserve(node)
    return vectors + nodes - 16 * node_blocks + 8 * rows + {"b1": 1_736, "i8": 12_488}[quantization]


@pytest.mark.parametrize("rows", [1, 2, 1_000, 31_000, 200_000, 1_000_000])
@pytest.mark.parametrize(("dim", "quantization"), [(64, "i8"), (1024, "i8"), (3072, "b1")])
def test_the_model_is_the_allocator_item_by_item(rows: int, dim: int, quantization: str) -> None:
    assert arena.model_bytes(rows, dim, quantization, 32) == _reference(rows, dim, quantization, 32)


@pytest.mark.parametrize(
    ("rows", "dim", "quantization", "grown"),
    [
        (10_000, 1024, "i8", 33_646_904),
        (30_000, 1024, "i8", 67_361_336),
        (60_000, 1024, "i8", 151_487_400),
        (100_000, 256, "i8", 118_252_952),
        (50_000, 64, "i8", 33_966_888),
        (120_000, 64, "i8", 68_081_304),
        (200_000, 64, "i8", 85_498_520),
        (300_000, 64, "i8", 153_407_368),
        (30_000, 3072, "b1", 33_796_152),
        (200_000, 3072, "b1", 186_151_064),
    ],
)
def test_the_model_matches_the_cache_growth_a_load_measured(
    rows: int, dim: int, quantization: str, grown: int
) -> None:
    """The growth of VectorSimilarityIndexCacheBytes when one graph of `rows` vectors
    at `quantization` and 32 connections loaded on ClickHouse 26.11, after the cache
    was dropped (`bench/vector_loaded_bytes.py`). `b1` is the deployment default: the
    tables declare it from 3,072 dimensions."""
    assert vector_index_ddl.quantization(dim) == quantization
    assert abs(arena.model_bytes(rows, dim, quantization, 32) - grown) <= 32


def test_no_rows_take_nothing_and_an_unknown_index_raises() -> None:
    assert arena.model_bytes(0, 64, "i8", 32) == 0
    with pytest.raises(KeyError):
        arena.model_bytes(10, 64, "f16", 32)
    with pytest.raises(KeyError):
        arena.model_bytes(10, 64, "i8", 16)


def test_a_partition_counts_one_graph_a_part() -> None:
    dim = 1024
    quantization = vector_index_ddl.quantization(dim)
    one = arena.model_bytes(20_000, dim, quantization, vector_index_ddl.MAX_CONNECTIONS)
    assert budget.graph_model_bytes([20_000, 20_000], dim) == 2 * one
    assert budget.graph_model_bytes([40_000], dim) != 2 * one  # no constant factor
    assert budget.graph_model_bytes([], dim) == 0


KEY_A = ("loom.chunk_vectors", "a", "docs")
KEY_B = ("loom.chunk_vectors", "b", "docs")
KEY_MEM = ("loom.memory_vectors", "a", "mem")


def test_the_room_names_the_budget_then_the_org_share(monkeypatch: pytest.MonkeyPatch) -> None:
    """Org `a` at half of the budget with a share of 0.5 is refused by its share; org
    `b` is not. Past the budget either is refused by the budget."""
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.5)
    room = budget.Room(1000, {KEY_A: 300, KEY_MEM: 200})
    assert room.refusal("a", ("loom.chunk_vectors", "a", "new"), 1) == (
        "vector_index_memory_org_share_max"
    )
    assert room.refusal("b", KEY_B, 500) is None
    assert room.refusal("b", KEY_B, 501) == "vector_index_memory_budget_bytes"
    assert room.refusal("a", ("loom.chunk_vectors", "a", "new"), 600) == (
        "vector_index_memory_budget_bytes"
    )


def test_the_room_replaces_the_builds_own_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 1.0)
    room = budget.Room(1000, {KEY_A: 600, KEY_B: 300})
    assert room.refusal("a", KEY_A, 700) is None  # 700 + 300, its 600 replaced
    assert room.refusal("a", KEY_A, 701) == "vector_index_memory_budget_bytes"


def test_a_budget_of_zero_refuses_every_graph() -> None:
    assert budget.Room(0, {}).refusal("a", KEY_A, 0) == "vector_index_memory_budget_bytes"


def test_the_flights_name_the_orgs_bound_then_the_deployments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    flights = budget.Flights()
    assert flights.wait("a") is None
    flights.take("a")
    assert flights.wait("a") == "vector_index_builds_in_flight_per_org"
    assert flights.wait("b") is None
    flights.take("b")
    assert flights.wait("c") == "vector_index_builds_in_flight"
    assert flights.wait("a") == "vector_index_builds_in_flight_per_org"
    assert flights == budget.Flights(2, Counter({"a": 1, "b": 1}))


def _state(method: str, build: str, detail: dict[str, Any]) -> vi.IndexState:
    return vi.IndexState("o", "a", method, 0, 0, False, build, 0, detail, {})


def test_a_move_holds_no_slot_and_a_graph_it_keeps_serving_takes_its_room() -> None:
    """A move to a scan or to clusters is checked in one pass and holds no build slot,
    `ivf` included, and the graph it keeps serving until then is loaded in the cache
    whatever the `method` row says; once its check passed the graph is not counted."""
    graph = {vi.GRAPH: {vi.GRAPH_BYTES: 40}}
    keeping = _state("exact", vi.QUEUED, {"method": "exact", vi.SERVING: vi.HNSW, **graph})
    checking = _state(vi.IVF, vi.VERIFYING, {"method": vi.IVF, vi.SERVING: "exact"})
    passed = _state(vi.IVF, vi.READY, {"method": vi.IVF, vi.SERVING: vi.IVF, **graph})
    clustering = _state(vi.IVF, vi.VERIFYING, {"method": vi.IVF, "generation": 2})
    assert not budget.in_flight(keeping) and not budget.in_flight(checking)
    assert budget.in_flight(clustering)
    assert budget.loads_graph(keeping) and not budget.loads_graph(passed)
    assert keeping.room_bytes() == 40


class _Client:
    """Answers each statement from `answers`, by its text; raises for one it holds an
    exception for."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.sent: list[str] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.sent.append(sql)
        answer = self.answers[sql]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def test_the_budget_is_the_setting_or_80_percent_of_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 1234)
    assert await budget.limit_bytes(ch=_Client()) == 1234  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    cache = _Client(**{budget.INDEX_CACHE: {"bytes": 1000}})
    assert await budget.limit_bytes(ch=cache) == 800  # type: ignore[arg-type]


async def test_an_unread_cache_size_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed: a cache that reports 0, or no row, is no budget of 0 bytes."""
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    for answer in ({"bytes": 0}, None):
        with pytest.raises(BackendUnavailableError):
            await budget.limit_bytes(ch=_Client(**{budget.INDEX_CACHE: answer}))  # type: ignore[arg-type]


def test_a_budget_of_zero_switches_every_index_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert budget.switched_off()
    for value in (None, 1):
        monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", value)
        assert not budget.switched_off()


async def test_a_parts_loaded_bytes_are_the_model_at_the_width_its_table_declares() -> None:
    """One active part's graph is the block model of its rows at the width, the
    quantization and the connectivity its table's index declares: a 30,000-row part of
    1,024-wide vectors loads what was measured. A part that is gone, or a table that
    declares no index, takes nothing."""
    declared = {"type_full": vector_index_ddl.index_type(1024)}
    ch = _Client(**{budget.PART_ROWS: {"rows": 30_000}, vector_index_ddl.DECLARED: declared})
    loaded = await budget.loaded_bytes("chunk_vectors", "all_1_9_2", ch=ch)  # type: ignore[arg-type]
    assert abs(loaded - 67_361_336) <= 32
    gone = _Client(**{budget.PART_ROWS: None})
    assert await budget.loaded_bytes("chunk_vectors", "all_1_1_0", ch=gone) == 0  # type: ignore[arg-type]
    assert gone.sent == [budget.PART_ROWS]
    bare = _Client(**{budget.PART_ROWS: {"rows": 30_000}, vector_index_ddl.DECLARED: None})
    assert await budget.loaded_bytes("chunk_vectors", "all_1_9_2", ch=bare) == 0  # type: ignore[arg-type]


def _held_bytes(graphs: dict[str, dict[tuple[str, str], int]], read: list[Any]) -> Any:
    """`state.graph_bytes_held` over `graphs`, the ready graphs' bytes by index table and
    (org, namespace), recording each read."""

    async def graph_bytes_held(spec: Any, org: str, namespace: str, *, ch: Any = None) -> Any:
        read.append((spec.index_table, org, namespace))
        rows = graphs.get(spec.index_table, {})
        return vi.HeldBytes(
            sum(rows.values()),
            sum(n for (o, _), n in rows.items() if o == org),
            rows.get((org, namespace), 0),
        )

    return graph_bytes_held


async def test_a_refusal_weighs_the_sums_of_the_ready_graphs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The set's refusal reads the budget and, of each index, the sums of the ready
    graphs of the deployment, the build's org and its namespace, its own graph of its
    class's table replaced and its graph in another table counted; past the org's share
    it names the share, and another org under it fits. A build of no rows reads no
    graph and fits any budget but 0, which refuses every graph."""
    from server.core.vectors.index import state as index_state

    graphs = {
        "loom.chunk_vectors": {("a", "docs"): 600, ("b", "docs"): 300},
        "loom.memory_vectors": {("a", "docs"): 50},
    }
    read: list[Any] = []
    monkeypatch.setattr(index_state, "graph_bytes_held", _held_bytes(graphs, read))
    monkeypatch.setattr(budget, "graph_model_bytes", lambda part_rows, dim: sum(part_rows))
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 1.0)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 1000)
    build = budget.BuildRequest("a", "docs", "documents", rows=650, dim=4)
    assert await budget.refusal(build, specs=INDEX_SPECS) == ""
    assert read == [(spec.index_table, "a", "docs") for spec in INDEX_SPECS]
    bigger = budget.BuildRequest("a", "docs", "documents", rows=651, dim=4)
    assert await budget.refusal(bigger, specs=INDEX_SPECS) == "vector_index_memory_budget_bytes"
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.5)
    assert await budget.refusal(build, specs=INDEX_SPECS) == "vector_index_memory_org_share_max"
    other = budget.BuildRequest("b", "docs", "documents", rows=350, dim=4)
    assert await budget.refusal(other, specs=INDEX_SPECS) == ""
    read.clear()
    empty = budget.BuildRequest("a", "docs", "documents", rows=0, dim=4)
    assert await budget.refusal(empty, specs=INDEX_SPECS) == "" and read == []
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert await budget.refusal(empty, specs=INDEX_SPECS) == "vector_index_memory_budget_bytes"


def _building(org: str, namespace: str) -> Any:
    """A `building` row of an index that has never been ready: it holds a slot."""
    row = {"org": org, "namespace": namespace, "method": vi.HNSW, "build": vi.BUILDING}
    return vi.index_state(row)


async def test_an_admission_weighs_the_room_then_the_builds_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the budget a build is refused by the setting and reads no build row. Under
    it, a build of an org whose slot is taken is queued behind the org's bound, and the
    builds of an org that takes no work hold no slot. Admitted, it is truthy. With the
    orgs that take work unread no build is admitted: the admission raises."""
    from server.core import org_registry
    from server.core.vectors.index import state as index_state

    rows = {"loom.chunk_vectors": [_building("a", "x"), _building("gone", "y")]}
    read: list[str] = []

    async def build_states(spec: Any, *, ch: Any = None) -> list[Any]:
        read.append(spec.index_table)
        return rows.get(spec.index_table, [])

    async def work_refused() -> list[str]:
        return ["gone"]

    monkeypatch.setattr(index_state, "graph_bytes_held", _held_bytes({}, []))
    monkeypatch.setattr(index_state, "build_states", build_states)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(budget, "graph_model_bytes", lambda part_rows, dim: sum(part_rows))
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 1.0)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 100)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)

    refused = await budget.admit(
        budget.BuildRequest("a", "docs", "documents", rows=101, dim=4), specs=INDEX_SPECS
    )
    assert refused == budget.Admission(False, False, "vector_index_memory_budget_bytes")
    assert not refused and read == []
    queued = await budget.admit(
        budget.BuildRequest("a", "docs", "documents", rows=100, dim=4), specs=INDEX_SPECS
    )
    assert queued == budget.Admission(False, True, "vector_index_builds_in_flight_per_org")
    assert read == [spec.index_table for spec in INDEX_SPECS]
    admitted = await budget.admit(
        budget.BuildRequest("b", "docs", "documents", rows=100, dim=4), specs=INDEX_SPECS
    )
    assert admitted == budget.Admission(True, False, None) and admitted

    async def unread() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", unread)
    read.clear()
    with pytest.raises(BackendUnavailableError, match="orgs that take work"):
        await budget.admit(
            budget.BuildRequest("b", "docs", "documents", rows=100, dim=4), specs=INDEX_SPECS
        )
    assert read == []


class _Metric:
    """The cache metric's reads: each answers the next of `reads`, by host, or raises
    the exception in its place."""

    def __init__(self, *reads: dict[str, int] | Exception) -> None:
        self.reads = list(reads)

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert sql == budget.CACHE_BYTES
        read = self.reads.pop(0)
        if isinstance(read, Exception):
            raise read
        return [{"replica": host, "bytes": n} for host, n in read.items()]


@pytest.mark.parametrize(
    ("reads", "seen", "disagreed"),
    [
        (({"r1": 500, "r2": 9}, {"r1": 1500, "r2": 9}), 1000, 0),
        (({"r1": 500}, {"r1": 2000}), None, 1),
        (({"r1": 500}, {"r1": 500}), None, 0),
        (({"r2": 500}, {"r1": 1500}), None, 0),
        ((RuntimeError("unread"), {"r1": 1500}), None, 0),
        (({"r1": 500}, RuntimeError("unread")), None, 0),
    ],
)
async def test_an_observation_is_the_growth_on_the_replica_the_probe_reached(
    monkeypatch: pytest.MonkeyPatch,
    reads: tuple[dict[str, int] | Exception, ...],
    seen: int | None,
    disagreed: int,
) -> None:
    """The growth on the probe's replica, by host, while it lies in the band of the
    model. Outside the band it is counted and the model kept; no growth, a replica a
    read missed and a metric unread before or after the load keep the model uncounted.
    Unread before the load, the probe does not run."""
    monkeypatch.setattr(settings, "ch_cluster", "")
    budget.reset_levels()
    probed: list[str] = []

    async def probe() -> str:
        probed.append("r1")
        return "r1"

    got = await budget.observe(probe, 1000, index="idx", ch=_Metric(*reads))  # type: ignore[arg-type]

    assert got == seen
    assert budget.disagreed().get("idx", 0) == disagreed
    assert probed == ([] if isinstance(reads[0], Exception) else ["r1"])
    budget.reset_levels()


def test_the_settings_an_answer_names_are_live_settings() -> None:
    """Each name the budget answers with is a setting an operator can change while
    Loom runs."""
    from server import settings as named
    from server.settings._live import is_live

    names = (
        named.VECTOR_BUDGET_SETTING,
        named.VECTOR_ORG_SHARE_SETTING,
        named.VECTOR_BUILDS_SETTING,
        named.VECTOR_ORG_BUILDS_SETTING,
        named.VECTOR_PART_BUDGET_SETTING,
    )
    assert all(is_live(named.Settings.model_fields[name]) for name in names)


def _parts(table: int, service: int, engine: str) -> _Client:
    return _Client(
        **{
            budget.PARTS: {"parts": table},
            budget.SERVICE_PARTS: {"parts": service},
            LEDGER_ENGINE_SQL: {"engine": engine},
        }
    )


@pytest.fixture
def parts_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "vector_index_part_budget", 100)
    budget.reset_levels()
    yield
    budget.reset_levels()


@pytest.mark.usefixtures("parts_budget")
async def test_a_table_at_its_part_budget_takes_no_more_parts() -> None:
    ch = _parts(92, 0, "ReplicatedMergeTree")
    assert await budget.part_room("chunk_vectors", 8, ch=ch) is None  # type: ignore[arg-type]
    assert await budget.part_room("chunk_vectors", 9, ch=ch) == "vector_index_part_budget"  # type: ignore[arg-type]
    assert budget.SERVICE_PARTS not in ch.sent  # a self-hosted table is counted alone


@pytest.mark.usefixtures("parts_budget")
async def test_a_managed_service_counts_every_table_together() -> None:
    assert budget.service_part_budget() == 400
    ch = _parts(10, 395, "SharedMergeTree")
    assert await budget.part_room("chunk_vectors", 5, ch=ch) is None  # type: ignore[arg-type]
    assert await budget.part_room("chunk_vectors", 6, ch=ch) == "vector_index_part_budget"  # type: ignore[arg-type]


@pytest.mark.usefixtures("parts_budget")
async def test_an_unread_part_count_raises() -> None:
    ch = _Client(**{budget.PARTS: RuntimeError("unread")})
    with pytest.raises(RuntimeError):
        await budget.part_room("chunk_vectors", 1, ch=ch)  # type: ignore[arg-type]


def test_every_index_spec_is_counted_by_the_budget() -> None:
    """Every `IndexSpec(...)` constructed under server/ is in `INDEX_SPECS`, whose
    graphs the budget sums: the document index, the memory index and the memory chunk
    index, and the one constructor of the class indexes (`classes.CLASS_INDEXES`). Its
    table and its staging table are ones the schema declares an index on."""
    built = Counter()
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "IndexSpec":
                built[str(path.relative_to(ROOT))] += 1
    assert built == {
        "server/knowledge/domain/vector_index.py": 1,
        "server/memory/domain/vector_index.py": 2,
        "server/core/vectors/index/classes.py": 1,
    }
    assert INDEX_SPECS == (
        DOCUMENT_INDEX,
        MEMORY_INDEX,
        MEMORY_CHUNK_INDEX,
        *CLASS_INDEXES.values(),
    )
    names = (*(s.index_name for s in INDEX_SPECS), *(s.staging_name for s in INDEX_SPECS))
    assert sorted(names) == sorted(INDEX_TABLES)  # INDEX_TABLES: in migration order


def test_a_build_request_counts_against_its_classs_graph_table() -> None:
    build = budget.BuildRequest("acme", "docs", "documents", rows=10, dim=4)
    assert build.graph == ("loom.chunk_vectors", "acme", "docs")
    code = budget.BuildRequest("acme", "webapp", "code", rows=10, dim=4)
    assert code.graph == ("loom.code_hnsw", "acme", "webapp")
