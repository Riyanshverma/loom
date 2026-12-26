"""The vector index memory budget on a real ClickHouse: a graph's loaded bytes are what
the vector index cache grows by when it loads, a build past an org's share is held
while another org's build goes on, builds wait for a slot under the bounds in flight,
a set past the budget is refused naming the setting, and an unread budget begins
nothing.

A defect these fail on: a model that strays from the cache's growth, a build whose
status keeps the model over the growth its first load observed, a graph that misses
the cache while it fits, a held build that names another org's figures or
fails, more builds in flight than the bounds allow, a fill that runs above the
background priority, a set past the budget that writes a method row, a build begun or
a set accepted while the budget cannot be read, and a build the release before this
one wrote as failed for the index cache that is never built.

Each test drives its own namespaces' turns, with a pass of its own over them, so no
other namespace of the ClickHouse is read or dropped.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
import pytest

from server.core.ch import get_client, set_query_tag
from server.core.errors import BackendUnavailableError
from server.core.schema import vector_index_ddl
from server.core.vectors.index import arena, budget
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import INDEX_SPECS
from server.settings import settings
from tests.integration import _copy_vectors, _in_process, _vector_index
from tests.integration._eventually import overrides_adopted
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration._vector_search import whole_scope

pytestmark = pytest.mark.slow

MODEL = "budget-model"
NS = "docs"
BUDGET = "vector_index_memory_budget_bytes"
SHARE = "vector_index_memory_org_share_max"
MIN_CHUNKS = "knowledge_vector_index_min_chunks"

# `docs` documents of ten chunks each, at version 1, their vectors pseudo-random and
# distinct, with no index row: what a write that had not yet read the method leaves.
_INSERT_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
    "embedding_model, embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    "SELECT {org:String}, {ns:String}, "
    "concat('doc://b/', leftPad(toString(intDiv(number, 10)), 5, '0')), "
    "number % 10, concat('chunk ', toString(number)), {model:String}, {dim:UInt16}, "
    "arrayMap(i -> toFloat32(cityHash64(number, i, {ns:String}) % 2000) / 1000 - 1, "
    "range({dim:UInt16})), 1, 'writer', 'u-1', 's-1' FROM numbers({docs:UInt32} * 10)"
)
# The same chunks under one vector: every exact neighbour ties, so a recall check finds
# them whatever order the graph visits them in, where on random vectors of this width a
# search through a graph misses some.
_INSERT_ONE_VECTOR = _INSERT_CHUNKS.replace("cityHash64(number, i, ", "cityHash64(i, ")
# The fill statements of the index table that ran under the worker's tag since `t`,
# with the priority each ran at.
_FILLS = (
    "SELECT log_comment, Settings['priority'] AS priority FROM system.query_log "
    "WHERE event_time >= toDateTime({t:UInt32}) AND type = 'QueryFinish' "
    "AND query_kind = 'Insert' AND has(tables, 'loom.chunk_vectors') "
    "AND startsWith(log_comment, 'worker.knowledge_vector_index')"
)
_CACHE_MISSES = (
    "SELECT count() AS reads, sum(ProfileEvents['VectorSimilarityIndexCacheMisses']) AS misses "
    "FROM system.query_log WHERE type = 'QueryFinish' AND startsWith(log_comment, {tag:String})"
)


@pytest.fixture(autouse=True)
async def _stores_connected():
    async with _in_process.stores():
        yield


@pytest.fixture(autouse=True)
def _every_writer_writes_index_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test is its namespaces' only writer and no search holds an older state: the
    drop and the catch-up do not wait, and a build takes the staging table's parts as they
    are once their count stops falling."""
    monkeypatch.setattr(engine, "whole_after_ms", lambda: 0)
    monkeypatch.setattr(engine, "unread_after_ms", lambda: 0)
    monkeypatch.setattr(vi, "MERGE_SETTLE_SECONDS", 0)


class _Namespace:
    def __init__(self, org: str, ns: str = NS) -> None:
        self.org, self.ns = org, ns

    async def add(self, docs: int, *, one_vector: bool = False) -> None:
        width = await index_state.declared_width(DOCUMENT_INDEX)
        assert width, "the index table declares no vector index"
        params = {"org": self.org, "ns": self.ns, "model": MODEL, "dim": width, "docs": docs}
        await get_client().execute(_INSERT_ONE_VECTOR if one_vector else _INSERT_CHUNKS, params)
        # Their copy rows, which the index fill takes each vector from.
        await _copy_vectors.copy_written(self.org, self.ns)

    async def set_hnsw(self) -> None:
        await _vector_index.set_method(self.org, self.ns, vi.HNSW)

    async def state(self) -> vi.IndexState:
        return await index_state.build_state(DOCUMENT_INDEX, self.org, self.ns)

    async def turn(self, env: engine.Pass) -> str:
        return await engine.advance(await self.state(), env)


async def _pass(
    graphs: Mapping[budget.GraphKey, int] | None = None,
    flights: budget.Flights | None = None,
) -> engine.Pass:
    """One pass under this ClickHouse's memory budget: `graphs` is the loaded bytes of
    the ready indexes it read, and `flights` the builds it read in flight."""
    return engine.Pass(
        plane=build.DOCUMENTS,
        model=MODEL,
        width=await index_state.declared_width(DOCUMENT_INDEX),
        fleet=await engine.read_fleet(DOCUMENT_INDEX),
        ready_graphs=dict(graphs or {}),
        limit=await budget.limit_bytes(),
        flights=flights or budget.Flights(),
    )


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0, headers=headers) as c:
        yield c


async def _status(http: httpx.AsyncClient, token: str, org: str, ns: str) -> httpx.Response:
    body = {"org": org, "namespace": ns}
    headers = {"Authorization": f"Bearer {token}"}
    return await past_rate_limit(
        lambda: http.post("/v1/knowledge.vector_search_status", json=body, headers=headers)
    )


async def test_an_org_past_its_share_is_held_and_another_org_builds(
    http: httpx.AsyncClient, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Org A holds half of the budget in another index, the share of each org: A's new
    build is held naming the share, and B's build of the same size is ready. A's admin
    reads the held build and the setting, and B's admin reads none of A's figures."""
    monkeypatch.setattr(settings, SHARE, 0.5)
    a, b = _Namespace(unique_org("budget-a")), _Namespace(unique_org("budget-b"))
    for ns in (a, b):
        await ns.add(30)
        await ns.set_hnsw()
    limit = await budget.limit_bytes()
    seeded = {("loom.chunk_vectors", a.org, "elsewhere"): limit // 2}

    outcomes: dict[str, list[str]] = {a.org: [], b.org: []}
    for _ in range(120):
        env = await _pass(seeded)
        for ns in (a, b):
            if outcomes[ns.org][-1:] not in ([vi.HELD], [vi.READY]):
                outcomes[ns.org].append(await ns.turn(env))
        if outcomes[a.org][-1:] == [vi.HELD] and outcomes[b.org][-1:] == [vi.READY]:
            break
        await asyncio.sleep(0.5)  # the mutation that builds B's graphs runs meanwhile
    assert (outcomes[a.org][-1], outcomes[b.org][-1]) == (vi.HELD, vi.READY), outcomes

    held = await a.state()
    assert (held.detail["reason"], held.detail[vi.LIMIT]) == (vi.REASON_BUDGET, SHARE)
    figure = vi.graph_bytes(held.detail[vi.GRAPH_BYTES])
    assert figure > 0 and held.reset == 0

    admin_a = mint_test_token(org=a.org, namespaces=[NS], roles=["admin"], subject="ada")
    mine = await _status(http, admin_a, a.org, NS)
    assert mine.status_code == 200, mine.text[:300]
    scope = whole_scope(mine.json())
    assert (scope["reason"], scope["budget_limit"]) == ("held", SHARE), mine.text
    admin_b = mint_test_token(org=b.org, namespaces=[NS], roles=["admin"], subject="bea")
    theirs = await _status(http, admin_b, b.org, NS)
    assert theirs.status_code == 200, theirs.text[:300]
    assert whole_scope(theirs.json())["budget_limit"] == "", theirs.text
    for leaked in (a.org, SHARE, "elsewhere"):
        assert leaked not in theirs.text, leaked


async def test_builds_wait_for_a_slot_and_fill_at_background_priority() -> None:
    """Six namespaces of three orgs ask for a build at once: no more builds are in
    flight than the deployment's bound and each org's, the rest wait `queued` and every
    one is ready in the end. Each fill statement runs at the background priority."""
    ch = get_client()
    started = int((await ch.query_one("SELECT toUnixTimestamp(now()) AS t"))["t"])
    spaces = [
        _Namespace(org, f"docs-{j}")
        for org in (unique_org(f"budget-flight-{i}") for i in range(3))
        for j in range(2)
    ]
    for ns in spaces:
        await ns.add(20)
        await ns.set_hnsw()
    set_query_tag(f"worker.{build.WORKER}")
    queued: set[str] = set()
    now: list[vi.IndexState] = []
    try:
        for _ in range(40):
            states = [await ns.state() for ns in spaces]
            graphs: dict[budget.GraphKey, int] = {}
            for state in states:
                graphs |= budget.ready_graphs(DOCUMENT_INDEX, [state])
            env = await _pass(graphs, budget.flights(states))
            for state in sorted(states, key=lambda s: engine._turn_order(s, {})):
                if await engine.advance(state, env) == vi.QUEUED:
                    queued.add(f"{state.org}/{state.namespace}")
                now = [await ns.state() for ns in spaces]
                flying = [s.org for s in now if budget.in_flight(s)]
                assert len(flying) <= settings.vector_index_builds_in_flight, flying
                per_org = max(Counter(flying).values(), default=0)
                assert per_org <= settings.vector_index_builds_in_flight_per_org, flying
            if all(s.build == vi.READY for s in now):
                break
            await asyncio.sleep(0.5)
    finally:
        set_query_tag("")
    assert [s.build for s in now] == [vi.READY] * len(spaces)
    assert len(queued) >= len(spaces) - settings.vector_index_builds_in_flight, queued

    await ch.execute("SYSTEM FLUSH LOGS query_log")
    fills = await ch.query_all(_FILLS, {"t": started})
    assert fills and {str(r["priority"]) for r in fills} == {"5"}, fills


async def test_hnsw_past_the_budget_is_refused_naming_the_setting(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    """With a budget of one byte the set is refused with the setting's name and the
    graph's own need, and the namespace keeps the method it had: none of its own."""
    org = unique_org("budget-set")
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin", "writer"], subject="ada")
    headers = {"Authorization": f"Bearer {admin}"}

    async def post(name: str, **body: Any) -> httpx.Response:
        sent = {"org": org, "namespace": NS, **body}
        return await past_rate_limit(lambda: http.post(f"/v1/{name}", json=sent, headers=headers))

    for name, value in ((BUDGET, 1), (MIN_CHUNKS, 1)):
        r = await http.post("/v1/admin/settings.set", json={"name": name, "value": value})
        assert r.status_code == 200, r.text
    await overrides_adopted()
    try:
        added = await post("knowledge.add", source_uri="doc://one", content="one short note")
        assert added.status_code == 200, added.text[:300]
        for dry_run in (True, False):
            refused = await post("knowledge.vector_search_set", method="hnsw", dry_run=dry_run)
            assert refused.status_code == 422, refused.text[:300]
            detail = refused.json()["detail"]
            assert detail["reason"] == "budget_exceeded", detail
            assert f"budget ({BUDGET}). Ask a platform admin to raise it" in detail["message"]
        status = await post("knowledge.vector_search_status")
        assert status.status_code == 200, status.text[:300]
        scope = whole_scope(status.json())
        assert (scope["configured"], scope["source"]) == ("hnsw", "default")
    finally:
        for name in (BUDGET, MIN_CHUNKS):
            r = await http.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert r.status_code == 200, r.text
        await overrides_adopted()
    assert await _vector_index.state_rows(org) == []


async def test_an_unread_budget_begins_no_build_and_weighs_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse reports no vector index cache size: the pass has no room, the
    namespace's turn writes nothing, and both the refusal the set asks for and an
    admission raise. Once the size reads, the same turn begins the build."""

    async def no_cache(*, ch: Any = None) -> int:
        return 0

    cache_bytes = budget.index_cache_bytes
    monkeypatch.setattr(budget, "index_cache_bytes", no_cache)
    monkeypatch.setattr(settings, BUDGET, None)
    ns = _Namespace(unique_org("budget-unread"))
    await ns.add(5)
    await ns.set_hnsw()
    before = await _vector_index.state_rows(ns.org)

    state = await ns.state()
    env = await engine.read_pass(build.DOCUMENTS, [state], [state], [])

    assert env.limit is None and env.room is None
    assert await ns.turn(env) == "waiting"
    assert await _vector_index.state_rows(ns.org) == before
    width = await index_state.declared_width(DOCUMENT_INDEX)
    asked = budget.BuildRequest(ns.org, ns.ns, "documents", rows=50, dim=width)
    for weigh in (budget.refusal, budget.admit):
        with pytest.raises(BackendUnavailableError):
            await weigh(asked, specs=INDEX_SPECS)

    monkeypatch.setattr(budget, "index_cache_bytes", cache_bytes)
    assert await ns.turn(await _pass()) == vi.BUILDING


async def test_a_build_the_last_release_failed_for_the_cache_is_built_again() -> None:
    """A build row the release before this one wrote as failed for the index cache, in
    the middle of a build in the index table, is read as held and begins again in the
    staging table: the turns that find room go on to `ready` with no reset and nothing
    of the old reason left."""
    ns = _Namespace(unique_org("budget-older"))
    await ns.add(20)
    await ns.set_hnsw()
    limit = await budget.limit_bytes()
    full = {("loom.chunk_vectors", ns.org, "elsewhere"): limit}
    outcomes = [await ns.turn(await _pass(full))]
    while outcomes[-1] == vi.BUILDING and len(outcomes) < 6:
        outcomes.append(await ns.turn(await _pass(full)))
    assert outcomes[-1] == vi.HELD, outcomes
    held = await ns.state()
    older = {k: v for k, v in held.detail.items() if k not in (vi.LIMIT, vi.LOADED_BY, vi.STAGING)}
    older.update(reason=vi.CACHE_TOO_SMALL, cache_bytes=limit, phase="settle")
    await index_state.write_build(
        DOCUMENT_INDEX,
        ns.org,
        ns.ns,
        vi.FAILED,
        detail=json.dumps(older),
        keep=list(vi.BUILD_TIMES),
        actor="test",
    )
    failed = await ns.state()
    assert failed.build == vi.FAILED and failed.held()

    outcomes = [await ns.turn(await _pass())]
    while outcomes[-1] != vi.READY and len(outcomes) < 120:
        await asyncio.sleep(0.5)
        outcomes.append(await ns.turn(await _pass()))

    assert outcomes[-1] == vi.READY, outcomes[-10:]
    ready = await ns.state()
    assert not {"reason", "cache_bytes", vi.LIMIT} & set(ready.detail)
    assert ready.reset == held.reset and ready.detail["checked_recall"] >= vi.RECALL_FLOOR


async def test_a_build_reports_the_cache_growth_its_first_load_observed(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    """A namespace of 10,000 chunks under one vector built to `ready` by the build's own
    turns, its staging part given its graph by the build's mutation and the vector index
    cache dropped before each turn: the check's first load measures the cache's growth
    on the replica that answered it, and the status reports that growth as the graph's
    memory, `observed`, within 5% of the block model of the part."""
    ch = get_client()
    ns = _Namespace(unique_org("budget-observed"))
    await ns.add(1_000, one_vector=True)
    await ns.set_hnsw()
    outcomes: list[str] = []
    while outcomes[-1:] != [vi.READY]:
        assert len(outcomes) < 120, outcomes[-10:]
        if outcomes:
            await asyncio.sleep(0.5)
        await ch.execute("SYSTEM DROP VECTOR SIMILARITY INDEX CACHE")
        outcomes.append(await ns.turn(await _pass()))

    ready = await ns.state()
    assert ready.detail[vi.LOADED_BY] == budget.OBSERVED, ready.detail
    parts = ready.detail["observed_parts"]
    assert sum(parts) == 10_000, parts
    modelled = budget.graph_model_bytes(parts, await index_state.declared_width(DOCUMENT_INDEX))
    observed = vi.graph_bytes(ready.detail[vi.GRAPH_BYTES])
    assert abs(observed - modelled) <= 0.05 * modelled, (observed, modelled)
    admin = mint_test_token(org=ns.org, namespaces=[NS], roles=["admin"], subject="ada")
    status = await _status(http, admin, ns.org, NS)
    assert status.status_code == 200, status.text[:300]
    body = status.json()
    assert (body["memory_counted_by"], body["memory_bytes"]) == (budget.OBSERVED, observed), body


# A scratch table of 200,000 64-wide vectors under the index the tables declare, i8.
_ROWS, _DIM = 200_000, 64
_QUANTIZATION = "i8"


async def test_a_graphs_loaded_bytes_are_the_cache_growth_and_it_stays_cached() -> None:
    """One graph of 200,000 vectors of 64 dimensions at i8: the vector index cache
    grows by the block model's figure within 5% when a search loads it, the observation
    the build takes reads that growth, and 30 more searches miss the cache none."""
    ch = get_client()
    nonce = uuid.uuid4().hex[:10]
    table = f"default.vector_budget_{nonce}"
    connections = vector_index_ddl.MAX_CONNECTIONS
    index = (
        f"vector_similarity('hnsw', 'cosineDistance', {_DIM}, '{_QUANTIZATION}', "
        f"{connections}, {vector_index_ddl.CONSTRUCTION_CANDIDATES})"
    )
    await ch.execute(
        f"CREATE TABLE {table} (id UInt32, embedding Array(BFloat16) CODEC(NONE), "
        f"INDEX h embedding TYPE {index} GRANULARITY 100000000) "
        "ENGINE = MergeTree ORDER BY id SETTINGS index_granularity = 16"
    )
    try:
        await ch.execute(
            f"INSERT INTO {table} SELECT number, arrayMap(i -> toBFloat16(randNormal(0, 1)), "
            f"range({_DIM})) FROM numbers({_ROWS})",
            settings={
                "max_insert_block_size": 10_000_000,
                "min_insert_block_size_rows": 10_000_000,
            },
        )
        await ch.execute(f"OPTIMIZE TABLE {table} FINAL")
        parts = await ch.query_all(
            "SELECT rows FROM system.parts WHERE database = 'default' "
            "AND table = {t:String} AND active",
            {"t": f"vector_budget_{nonce}"},
        )
        assert [int(p["rows"]) for p in parts] == [_ROWS]
        search = (
            f"SELECT hostName() AS replica, count() AS n FROM (WITH (SELECT CAST(embedding AS "
            f"Array(Float32)) FROM {table} WHERE id = 7) AS r SELECT id FROM {table} "
            "ORDER BY cosineDistance(embedding, r) LIMIT 10)"
        )

        async def probe() -> str:
            return str((await ch.query_all(search))[0]["replica"])

        modelled = arena.model_bytes(_ROWS, _DIM, _QUANTIZATION, connections)
        await ch.execute("SYSTEM DROP VECTOR SIMILARITY INDEX CACHE")
        seen = await budget.observe(probe, modelled, index="test", ch=ch)

        assert seen is not None
        assert abs(seen - modelled) <= 0.05 * modelled, (seen, modelled)
        tag = f"vector-budget-residency-{nonce}"
        set_query_tag(tag)
        try:
            for _ in range(30):
                await probe()
        finally:
            set_query_tag("")
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        row = await ch.query_one(_CACHE_MISSES, {"tag": tag})
        assert (int(row["reads"]), int(row["misses"])) == (30, 0), row
    finally:
        await ch.execute(f"DROP TABLE IF EXISTS {table} SYNC")
