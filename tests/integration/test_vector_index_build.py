"""The build of a namespace's document vector index on a real ClickHouse: a namespace of
a few thousand chunks whose method is `hnsw` reaches `ready` with every live key in the
index once, and retiring, deleting and restoring documents and an audit leave the
index holding the namespace's live keys.

A defect these fail on: a build that never reaches `ready`, a live chunk with no index
row, a key the index holds twice, a retired or deleted chunk's vector copied by a
build, an audit that leaves a chunk a write skipped out of the index or does not count
it, dead rows past their bound that start no build, a stale index that retired
copies of one vector fail or build again, a stale index whose audit row leaves out the
rows its catch-up copied, a build that stays failed once the cache has room for its
graph, live copies of one vector that fail a sound
index, a stamp written for an index that was not checked, a recall check that goes on
with another sample than the one it began with or counts what an earlier one found, an
exact scan that names a key twice, a partition left after the method is turned off,
a rebuild under the recall floor that stops the graph it was to replace serving or
leaves no audit row, a build that changes another namespace's index parts, a ready
index whose graphs no replica is recorded to hold, a move to a scan or to clusters
that stops the graph serving before its recall check passed, whose searches do not
read a full page through the graph until then and through the target after, drops it
before then or keeps it after, or leaves no audit row, a set of `hnsw` that serves anything
but the scan before its graph is ready, and a statement ClickHouse refuses.
A build fills a staging table, waits there for the mutation that builds its graphs and
moves the parts in once their recall holds, so the turns poll while ClickHouse runs it.

The method row is written through the state module, to the store that holds the
state (Postgres's under the Postgres authority), and the chunks into `loom.chunks` with
their copy rows; a method change is written as `knowledge.vector_search_set` writes it
(`methods.plan`, `methods.switch`), and what a search reads is resolved from the state
read now (`methods.method_from`) and planned as a search plans it
(`vector_index_read.plan`). Each test drives its own namespace's turns, so no other namespace
of the ClickHouse is read or dropped.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import instances
from server.core.ch import get_client
from server.core.vectors.index import budget, methods, warm
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method
from server.knowledge.app import search, vector_index_read, vector_method_move
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain import vector_index as docs
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import vector_index as repo
from tests.integration import _copy_vectors, _in_process, _vector_index
from tests.integration._resources import unique_org

pytestmark = pytest.mark.oldest_clickhouse

MODEL = "idx-build-model"
CHUNKS_PER_DOC = 10
# The times of a ready row: a build that took a free slot at once was never queued, and
# one that served the scan meanwhile vouched for no graph and turned no search from one.
# Whether it waited for the staging table's merges (`parts_at`) is ClickHouse's.
READY_TIMES = frozenset(vi.BUILD_TIMES) - {
    vi.QUEUED_AT,
    vi.PARTS_AT,
    vi.GRAPH_VERIFIED_AT,
    vi.GRAPH_UNSERVED_AT,
}

# `docs` documents of ten chunks each, at version 1, their vectors pseudo-random and
# distinct. No index row goes in with them: what a write that had not yet read the
# method leaves.
_INSERT_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
    "embedding_model, embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    "SELECT {org:String}, {ns:String}, "
    "concat('doc://', {label:String}, '/', leftPad(toString(intDiv(number, 10)), 5, '0')), "
    "number % 10, concat('chunk ', toString(number)), {model:String}, {dim:UInt16}, "
    "arrayMap(i -> toFloat32(cityHash64(number, i, {label:String}) % 2000) / 1000 - 1, "
    "range({dim:UInt16})), 1, 'writer', 'u-1', 's-1' FROM numbers({docs:UInt32} * 10)"
)
_KEY = "source_uri, chunk_idx, doc_version, agent, user_id, session_id"
_SCOPE = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
_RETIRED = (
    "(org, namespace, embedding_model, source_uri, doc_version) IN ("
    "SELECT org, namespace, embedding_model, source_uri, doc_version "
    "FROM loom.chunk_supersessions WHERE org = {org:String} AND namespace = {ns:String})"
)
_LIVE_CHUNKS = (
    f"SELECT {_KEY} FROM loom.chunks WHERE {_SCOPE} "
    f"AND doc_superseded_at IS NULL AND NOT {_RETIRED} ORDER BY {_KEY}"
)
_INDEX_ROWS = f"SELECT {_KEY} FROM loom.chunk_vectors WHERE {_SCOPE} ORDER BY {_KEY}"
_INDEX_PARTS = (
    "SELECT name, modification_time, rows, secondary_indices_uncompressed_bytes > 0 AS graph "
    "FROM system.parts WHERE database = currentDatabase() AND table = 'chunk_vectors' "
    "AND active AND partition_id IN {ids:Array(String)} ORDER BY name"
)
_AUDITED = (
    "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND event_type = {event:String}"
)
_STAGED_ROWS = f"SELECT {_KEY} FROM loom.chunk_vectors_staging WHERE {_SCOPE} ORDER BY {_KEY}"
# The vector the index stores for the first chunk of a document's first version.
_STORED_VECTOR = (
    "SELECT CAST(embedding AS Array(Float32)) AS v FROM loom.chunk_vectors WHERE "
    f"{_SCOPE} AND source_uri = {{uri:String}} AND chunk_idx = 0 AND doc_version = 1 LIMIT 1"
)
# The vector the coded copy stores for the namespace's first chunk: a search's query.
_COPY_VECTOR = (
    "SELECT CAST(embedding AS Array(Float32)) AS v FROM loom.chunk_ivf "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "ORDER BY source_uri, chunk_idx LIMIT 1"
)
# Index rows whose vector is not the vector of the chunk with the same key.
_OTHER_VECTORS = (
    "SELECT count() AS n FROM loom.chunk_vectors AS v INNER JOIN loom.chunks AS c "
    "ON c.org = v.org AND c.namespace = v.namespace AND c.embedding_model = v.embedding_model "
    "AND c.source_uri = v.source_uri AND c.chunk_idx = v.chunk_idx "
    "AND c.doc_version = v.doc_version "
    "WHERE v.org = {org:String} AND v.namespace = {ns:String} "
    "AND L2Distance(v.embedding, c.embedding) > 0.001"
)
# `versions` ingestions, from version `first`, of one document of ten chunks whose text
# did not change: every chunk of every version holds one vector, `shift` away from the
# document's own, in the chunk table and, as a write to an indexed namespace leaves it,
# in the index. The build samples by the hash of the key, and with this address four of
# its thirty vectors are retired copies.
HOT = "doc://hot/00004"
_HOT_VECTOR = (
    "arrayMap(i -> toFloat32(cityHash64(i, 'hot') % 2000) / 1000 - 1 "
    "+ if(i % 7 = 0, {shift:Float32}, 0), range({dim:UInt16}))"
)
_HOT_ROWS = "FROM numbers({first:UInt32} * 10, {versions:UInt32} * 10)"
_INSERT_HOT_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
    "embedding_model, embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    "SELECT {org:String}, {ns:String}, {uri:String}, number % 10, 'unchanged', "
    f"{{model:String}}, {{dim:UInt16}}, {_HOT_VECTOR}, intDiv(number, 10), "
    f"'writer', 'u-1', 's-1' {_HOT_ROWS}"
)
_INSERT_HOT_INDEX_ROWS = (
    "INSERT INTO loom.chunk_vectors (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, agent, user_id, session_id, embedding) "
    "SELECT {org:String}, {ns:String}, {model:String}, {uri:String}, number % 10, "
    f"intDiv(number, 10), 'writer', 'u-1', 's-1', {_HOT_VECTOR} {_HOT_ROWS}"
)
# `n` live chunks under `n` addresses that hold one vector: one text in many documents.
_INSERT_COPIES = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
    "embedding_model, embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    "SELECT {org:String}, {ns:String}, concat('doc://copy/', leftPad(toString(number), 3, '0')), "
    "0, 'the same text', {model:String}, {dim:UInt16}, "
    "arrayMap(i -> toFloat32(cityHash64(i, 'copy') % 2000) / 1000 - 1, range({dim:UInt16})), "
    "1, 'writer', 'u-1', 's-1' FROM numbers({n:UInt32})"
)


async def _write_chunks(sql: str, params: dict[str, Any]) -> None:
    """The chunk rows a statement writes, then their copy rows, which every read of a
    chunk's vector and the index fill take it from."""
    await get_client().execute(sql, params)
    await _copy_vectors.copy_written(params["org"], params["ns"])


@pytest.fixture(autouse=True)
async def _stores_connected():
    async with _in_process.stores():
        yield


@pytest.fixture(autouse=True)
def _every_writer_writes_index_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test is the namespace's only writer, so no write is still in flight under
    a state it read before the method row or the drop: the catch-up starts at once.
    No search holds a state older than a `building` row either: the drop is the turn
    after the one that began the build. The build takes the staging table's parts as
    they are once their count stops falling."""
    monkeypatch.setattr(engine, "whole_after_ms", lambda: 0)
    monkeypatch.setattr(engine, "unread_after_ms", lambda: 0)
    monkeypatch.setattr(vi, "MERGE_SETTLE_SECONDS", 0)


class _Namespace:
    def __init__(self, label: str, *, org: str = "", ns: str = "docs") -> None:
        self.org, self.ns = org or unique_org(label), ns
        self.params: dict[str, Any] = {"org": self.org, "ns": self.ns, "model": MODEL}

    async def set_method(self, value: str) -> None:
        await _vector_index.set_method(self.org, self.ns, value)

    async def add_documents(self, label: str, docs: int) -> None:
        width = await index_state.declared_width(DOCUMENT_INDEX)
        assert width, "the index table declares no vector index"
        await _write_chunks(
            _INSERT_CHUNKS, {**self.params, "label": label, "dim": width, "docs": docs}
        )

    async def rows(self, sql: str) -> list[tuple[Any, ...]]:
        return [tuple(r.values()) for r in await get_client().query_all(sql, self.params)]

    async def state(self) -> vi.IndexState:
        return await index_state.build_state(DOCUMENT_INDEX, self.org, self.ns)

    async def turn(self, *, other_graphs: int = 0) -> str:
        """One turn of the namespace, as a pass gives it, under the memory budget of
        this ClickHouse. `other_graphs` is the loaded bytes of the graphs the pass read
        for another namespace's ready index."""
        below_age_ms, below_live, staging_live = await instances.read_below_both(
            get_client(), DOCUMENT_INDEX.migration, DOCUMENT_INDEX.staging_migration
        )
        graphs = {("loom.chunk_vectors", self.org, "another"): other_graphs} if other_graphs else {}
        env = engine.Pass(
            plane=build.DOCUMENTS,
            model=MODEL,
            width=await index_state.declared_width(DOCUMENT_INDEX),
            below_age_ms=below_age_ms,
            below_live=below_live,
            staging_live=staging_live,
            ready_graphs=graphs,
            limit=await budget.limit_bytes(),
            replicas=await warm.replicas(),
        )
        return await engine.advance(await self.state(), env)

    async def until_ready(self) -> vi.IndexState:
        """Turns until the build is ready, half a second apart while the staging table's
        merges and the mutation that builds its graphs run."""
        return await self.until(lambda state: state.build == vi.READY)

    async def until(self, done: Callable[[vi.IndexState], bool]) -> vi.IndexState:
        """Turns, half a second apart, until the state after one is `done`."""
        for _ in range(120):
            await self.turn()
            state = await self.state()
            if done(state):
                return state
            await asyncio.sleep(0.5)
        raise AssertionError(f"not reached: {state.build} {state.detail.get('phase')}")

    async def stage(self) -> None:
        """Copy the namespace's live chunks into the staging table as a build's fill
        does, for a check of the recall statements, which read that table."""
        width = await index_state.declared_width(DOCUMENT_INDEX)
        await repo.fill(
            self.org,
            self.ns,
            model=MODEL,
            dim=width,
            after="",
            upto="doc://~",
            rows=100_000,
            staged=True,
        )

    async def index_is_the_live_chunks(self) -> int:
        """The index holds exactly the namespace's live keys, once each, with their
        identity columns and vectors; how many."""
        live = await self.rows(_LIVE_CHUNKS)
        indexed = await self.rows(_INDEX_ROWS)
        assert indexed == live
        assert len(set(indexed)) == len(indexed)
        assert await self.rows(_OTHER_VECTORS) == [(0,)]
        return len(live)

    async def two_hours_later(self) -> None:
        """Write the ready row again as it reads two hours on (`audit_due`)."""
        await _vector_index.audit_due(self.org, self.ns)

    async def add_versions(self, first: int, versions: int, *, shift: float) -> None:
        """Ingestions of the hot document, each with its index rows."""
        params = {
            **self.params,
            "uri": HOT,
            "dim": await index_state.declared_width(DOCUMENT_INDEX),
        }
        params.update(first=first, versions=versions, shift=shift)
        await _write_chunks(_INSERT_HOT_CHUNKS, params)
        await get_client().execute(
            _INSERT_HOT_INDEX_ROWS, params, settings=vi.INDEX_INSERT_SETTINGS
        )

    async def found_stale(self) -> None:
        """Write the row a pass leaves that found the stamp older than ten minutes and
        ran out of budget in its catch-up walk: `building`, with the times of the ready
        row, and no fill statement of the build still able to commit."""
        state = await self.state()
        assert state.build == vi.READY
        old = _vector_index.stamp(await _vector_index.store_now_ms() - 2 * 3600 * 1000)
        walk = {"phase": vi.PHASE_CATCH_UP, "cursor": "", "inserted": 0, "walk_from": 0}
        await index_state.write_build(
            DOCUMENT_INDEX,
            self.org,
            self.ns,
            vi.BUILDING,
            detail=json.dumps({**state.detail, vi.FILL_STARTED_AT: old, **walk}),
            actor="test",
        )

    async def index_parts(self) -> list[tuple[Any, ...]]:
        """The index table's active parts of the namespace: each one's name, last change,
        rows and whether it holds its graph."""
        ids = await repo.partition_ids(self.org, self.ns, model=MODEL)
        rows = await get_client().query_all(_INDEX_PARTS, {"ids": ids})
        return [tuple(r.values()) for r in rows]

    async def readable(self) -> bool:
        """Whether a search of the model may read the namespace's graph now."""
        below_age_ms, _ = await instances.read_below(get_client(), DOCUMENT_INDEX.migration)
        width = await index_state.declared_width(DOCUMENT_INDEX)
        state = await self.state()
        return state.refusal(model=MODEL, width=width, below_age_ms=below_age_ms) == ""

    async def audited(self, event: str) -> list[dict[str, Any]]:
        """The subjects of the org's audit rows of `event`."""
        rows = await get_client().query_all(_AUDITED, {"org": self.org, "event": event})
        return [json.loads(r["subject"]) for r in rows]

    async def switch(self, method: Method) -> None:
        """Set the method as `knowledge.vector_search_set` writes it."""
        change = await methods.plan(
            self.org, self.ns, "documents", "", method, clear=False, spec=DOCUMENT_INDEX
        )
        assert await methods.switch(self.org, self.ns, change, spec=DOCUMENT_INDEX, actor="test")

    async def serving(self) -> tuple[str, str, str | None]:
        """What a search of the namespace reads now, its phase and why it is not the
        method configured."""
        values = await index_state.fresh_slot_values(DOCUMENT_INDEX, self.org)
        method = methods.method_from(values, self.ns, "documents")
        return method.serving, method.phase, method.reason

    async def check_move(self) -> str:
        """The check of the namespace's move, as the index worker's pass runs it."""
        return await vector_method_move.turn(await self.state(), model=MODEL, spent=lambda: False)

    async def end_move(self) -> str | None:
        """The graph side of the namespace's move, as the index worker's pass runs it."""
        return await engine.end_move(build.DOCUMENTS, await self.state())

    async def searched(self) -> tuple[str, str | None]:
        """The leg a search of the namespace by a vector it stores takes now, its state
        read afresh (`vector_index_read.plan`): the method it reads by and why that is
        not the namespace's method. A leg is one only once a page of ten reads in full
        through it, as the search reads that leg: through the graph
        (`vector_index_read.page`), the clusters (`ivf_page`), the copy (`copy_page`) or
        the scan (`search._scan`)."""
        index_state.forget(DOCUMENT_INDEX, self.org)
        vector_index_read.reset_skips()
        (stored,) = await get_client().query_all(_COPY_VECTOR, self.params)
        q = search.HybridSearchQuery(
            org=self.org,
            namespaces=(self.ns,),
            embedding_model=MODEL,
            query_vec=list(stored["v"]),
            top_k=10,
        )
        ch = get_client()
        plan = await vector_index_read.plan(q, ch)
        (leg,) = plan.legs
        hits: list[search.ChunkHit] | None
        if leg.method == vi.HNSW:
            page = await vector_index_read.page(q, plan, ch)
            assert page.fell == {}, page.fell
            hits = page.hits
        elif leg.method == vi.IVF:
            hits = (await vector_index_read.ivf_page(q, (self.ns,), ch)).hits
        elif leg.copy:
            exact = leg.method == vi.EXACT
            hits = await vector_index_read.copy_page(q, (self.ns,), ch, exact=exact)
        else:
            hits = await search._scan(q, ch, exact=leg.method == vi.EXACT)
        assert hits is not None and len(hits) == 10, (leg, hits)
        return leg.method, leg.skipped

    async def stamp(self) -> Any:
        """The version of the namespace's `build` row."""
        rows = await _vector_index.state_rows(self.org)
        return next(r["written_ms"] for r in rows if r["slot"] == vi.BUILD)


def _uris(label: str, docs: range) -> list[tuple[str, int]]:
    return [(f"doc://{label}/{n:05d}", 1) for n in docs]


async def test_a_namespace_of_a_few_thousand_chunks_reaches_ready() -> None:
    ns = _Namespace("idx-build")
    await ns.add_documents("a", 300)
    # A retired document and a chunk of another model: neither belongs in the index.
    await chunks_repo.retire_versions(
        ns.org, ns.ns, _uris("a", range(3)), embedding_models=[MODEL], when=datetime.now(UTC)
    )
    await _write_chunks(
        _INSERT_CHUNKS.replace("{model:String}", "'another-model'"),
        {
            **ns.params,
            "label": "other",
            "dim": await index_state.declared_width(DOCUMENT_INDEX),
            "docs": 2,
        },
    )
    await ns.set_method(vi.HNSW)

    state = await ns.until_ready()

    assert await ns.index_is_the_live_chunks() == 297 * CHUNKS_PER_DOC
    d = state.detail
    assert (d["model"], d["width"], d["reset"]) == (
        MODEL,
        await index_state.declared_width(DOCUMENT_INDEX),
        0,
    )
    assert d["rows"] == 297 * CHUNKS_PER_DOC and d["missing"] == 0 and d["dead"] == 0
    assert d["checked_recall"] >= vi.RECALL_FLOOR
    assert d["estimate"] < vi.RESCORING_BOUND_ROWS
    assert "phase" not in d and "cursor" not in d
    assert set(state.ages_ms) - {vi.PARTS_AT} == READY_TIMES
    assert await ns.rows(_STAGED_ROWS) == []
    # The next turn vouches for the index again and changes nothing in it.
    stamped = await ns.stamp()
    assert await ns.turn() == vi.READY
    assert await ns.stamp() > stamped
    kept = ("reset", "model", "width", "checked_recall", *READY_TIMES)
    assert {k: (await ns.state()).detail[k] for k in kept} == {k: d[k] for k in kept}
    assert await ns.index_is_the_live_chunks() == 297 * CHUNKS_PER_DOC


async def test_a_ready_index_is_warm_on_every_replica_until_one_restarts() -> None:
    """The first `ready` row records the build's warm-up on every replica of the
    cluster, each at its own clock's time, so a search reads the graph; a replica that
    started after its entry reads cold. The next pass keeps the entries of the replicas
    still warm."""
    ns = _Namespace("idx-warm")
    await ns.add_documents("a", 300)
    await ns.set_method(vi.HNSW)
    ready = await ns.until_ready()
    warm.reset()
    reps = await warm.replicas()

    assert reps, "every replica answers"
    entries = ready.detail[vi.WARM]
    assert set(entries) == {r.replica for r in reps}
    assert warm.is_warm(ready.detail, reps)
    restarted = tuple(
        warm.ReplicaStart(r.replica, float(entries[r.replica]["at"]) + 1) for r in reps
    )
    assert not warm.is_warm(ready.detail, restarted)

    assert await ns.turn() == vi.READY
    assert (await ns.state()).detail[vi.WARM] == entries


async def test_retiring_deleting_and_restoring_leave_the_index_the_live_chunks() -> None:
    ns = _Namespace("idx-audit")
    await ns.add_documents("a", 300)
    await ns.set_method(vi.HNSW)
    await ns.until_ready()
    when = datetime.now(UTC).replace(microsecond=0)

    # Thirty documents a write left out of the index, twenty retired, ten of those
    # restored: the audit copies what is missing and counts it, and the ten documents
    # that stay retired are dead rows under the bound.
    await ns.add_documents("b", 30)
    await chunks_repo.retire_versions(
        ns.org, ns.ns, _uris("a", range(20)), embedding_models=[MODEL], when=when
    )
    for uri, version in _uris("a", range(10)):
        await restore_repo.unretire(ns.org, ns.ns, uri, [version], when)
    await ns.two_hours_later()
    assert await ns.turn() == vi.READY
    audited = await ns.state()
    assert audited.detail["missing"] == 30 * CHUNKS_PER_DOC
    assert audited.detail["dead"] == 10 * CHUNKS_PER_DOC
    assert audited.ages_ms[vi.AUDITED_AT] < 60_000
    live = await ns.rows(_LIVE_CHUNKS)
    indexed = await ns.rows(_INDEX_ROWS)
    assert len(live) == 320 * CHUNKS_PER_DOC and set(live) <= set(indexed)
    assert len(indexed) == len(set(indexed)) == 330 * CHUNKS_PER_DOC

    # A hundred documents deleted: with the ten retired ones, a third of the index is
    # dead, which is past the bound, so the audit builds the index again.
    await chunks_repo.delete_versions(ns.org, ns.ns, _uris("a", range(100, 200)))
    await ns.two_hours_later()
    rebuilt = await ns.until_ready()
    assert rebuilt.detail[vi.DROPPED_AT] > audited.detail[vi.DROPPED_AT]
    assert await ns.index_is_the_live_chunks() == 220 * CHUNKS_PER_DOC

    # A second audit of the fresh index finds nothing to copy and nothing dead.
    await ns.two_hours_later()
    assert await ns.turn() == vi.READY
    again = await ns.state()
    assert (again.detail["missing"], again.detail["dead"]) == (0, 0)
    assert again.detail[vi.DROPPED_AT] == rebuilt.detail[vi.DROPPED_AT]
    assert again.ages_ms[vi.AUDITED_AT] < 60_000
    assert await ns.index_is_the_live_chunks() == 220 * CHUNKS_PER_DOC


async def test_a_stale_index_that_retired_copies_crowd_catches_up_and_is_ready() -> None:
    """A document ingested forty-one times with the same text leaves 400 retired index
    rows on one vector, under the dead-row bound. They fill the candidates of a sampled
    vector among them, so a recall check would find none of its live neighbours. An
    index nobody vouched for is not checked again: it catches up, its rows are counted,
    and it is ready as the build it was."""
    ns = _Namespace("idx-crowd")
    await ns.add_documents("a", 300)
    await ns.set_method(vi.HNSW)
    first = await ns.until_ready()
    await ns.add_versions(1, 40, shift=0.0)
    await ns.add_versions(41, 1, shift=0.05)
    await chunks_repo.retire_versions(
        ns.org,
        ns.ns,
        [(HOT, version) for version in range(1, 41)],
        embedding_models=[MODEL],
        when=datetime.now(UTC),
    )
    counts = await repo.counts(ns.org, ns.ns, model=MODEL, after="", upto=None)
    assert counts["dead"] == 400 and counts["dead"] < docs.DEAD_ROWS_SHARE * counts["n"]
    # The candidates of a retired copy are retired copies, all of them: a recall check
    # of this index would find none of its nearest keys.
    (stored,) = await get_client().query_all(_STORED_VECTOR, {**ns.params, "uri": HOT})
    crowd = await repo.candidates(
        ns.org,
        [ns.ns],
        model=MODEL,
        vector=stored["v"],
        count=vi.CANDIDATE_COUNT,
        candidate_list=engine.candidate_list(),
        seconds=vi.VERIFY_READ_SECONDS,
    )
    assert len(crowd) == vi.CANDIDATE_COUNT and all(c["retired"] for c in crowd)

    await ns.found_stale()
    again = await ns.until_ready()

    assert again.detail[vi.DROPPED_AT] == first.detail[vi.DROPPED_AT]
    assert again.detail[vi.READY_AT] == first.detail[vi.READY_AT]
    assert again.detail["checked_recall"] == first.detail["checked_recall"]
    assert "reason" not in again.detail and "phase" not in again.detail
    assert (again.detail["missing"], again.detail["dead"]) == (0, 400)
    assert again.ages_ms[vi.AUDITED_AT] < 60_000
    live = await ns.rows(_LIVE_CHUNKS)
    indexed = await ns.rows(_INDEX_ROWS)
    assert len(live) == 301 * CHUNKS_PER_DOC and set(live) <= set(indexed)
    assert len(indexed) == len(set(indexed)) == len(live) + 400


async def test_a_stale_index_counts_the_rows_its_catch_up_copied() -> None:
    """Chunks written with no index row while nobody vouched for the index are copied
    by the catch-up, which then walks again and finds nothing missing. The audit row
    that ends it counts the rows of both walks."""
    ns = _Namespace("idx-stale-missing")
    await ns.add_documents("a", 40)
    await ns.set_method(vi.HNSW)
    first = await ns.until_ready()
    await ns.add_documents("b", 20)

    await ns.found_stale()
    assert await ns.turn() == vi.BUILDING  # the walk copied rows: it is walked again
    again = await ns.until_ready()

    assert (again.detail["missing"], again.detail["dead"]) == (20 * CHUNKS_PER_DOC, 0)
    assert again.detail[vi.READY_AT] == first.detail[vi.READY_AT]
    assert "inserted" not in again.detail and "phase" not in again.detail
    assert await ns.index_is_the_live_chunks() == 60 * CHUNKS_PER_DOC


async def test_a_build_held_for_the_budget_is_ready_once_its_graph_fits() -> None:
    """The graph of another ready index fills the memory budget: the build is held once
    its staging table's parts settle, naming the budget and its own loaded bytes, with
    its rows kept there and no graph asked for, and its next turn writes nothing. On the
    turn that finds the room back it goes on to its graphs and the recall check, with no
    reset."""
    ns = _Namespace("idx-held")
    await ns.add_documents("a", 30)
    await ns.set_method(vi.HNSW)
    limit = await budget.limit_bytes()
    assert limit > 0

    outcomes = [await ns.turn(other_graphs=limit)]
    while outcomes[-1] == vi.BUILDING and len(outcomes) < 6:
        outcomes.append(await ns.turn(other_graphs=limit))
    assert outcomes[-1] == vi.HELD, outcomes
    held = await ns.state()
    d = held.detail
    assert (d["reason"], d[vi.LIMIT]) == (vi.REASON_BUDGET, "vector_index_memory_budget_bytes")
    assert vi.graph_bytes(d[vi.GRAPH_BYTES]) > 0 and held.reset == 0
    stamped = await ns.stamp()
    assert await ns.turn(other_graphs=limit) == vi.HELD
    assert await ns.stamp() == stamped
    assert len(await ns.rows(_STAGED_ROWS)) == 30 * CHUNKS_PER_DOC
    assert await ns.rows(_INDEX_ROWS) == []

    ready = await ns.until_ready()

    assert "reason" not in ready.detail and vi.LIMIT not in ready.detail
    assert ready.detail["checked_recall"] >= vi.RECALL_FLOOR and ready.reset == 0
    assert set(ready.ages_ms) - {vi.PARTS_AT} == READY_TIMES
    assert await ns.index_is_the_live_chunks() == 30 * CHUNKS_PER_DOC


async def test_a_rebuild_below_the_recall_floor_keeps_the_graph_it_was_to_replace_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A floor no graph reaches: the rebuild of a worn index fails its recall check in the
    staging table. The graph it was to replace keeps serving, vouched for, with its rows
    in the index table; the audit log records the failure with the recall and what
    serves, and the staging rows are dropped."""
    ns = _Namespace("idx-floor")
    await ns.add_documents("a", 300)
    await ns.set_method(vi.HNSW)
    await ns.until_ready()
    # A third of the index dead: the audit builds it again, and the graph serves meanwhile.
    await chunks_repo.delete_versions(ns.org, ns.ns, _uris("a", range(100, 200)))
    await ns.two_hours_later()
    indexed = await ns.rows(_INDEX_ROWS)
    monkeypatch.setattr(vi, "RECALL_FLOOR", 1.01)

    failed = await ns.until(lambda state: state.build == vi.FAILED)

    d = failed.detail
    assert (d["reason"], d[vi.SERVING]) == (vi.RECALL_CHECK_FAILED, vi.HNSW)
    assert 0 < d["checked_recall"] <= 1 and failed.serving_graph() is not None
    assert await ns.turn() == vi.FAILED  # vouches for the graph that still serves
    assert await ns.readable()
    assert await ns.rows(_INDEX_ROWS) == indexed
    assert await ns.rows(_STAGED_ROWS) == []
    assert await ns.audited(engine.BUILD_FAILED_EVENT) == [
        {
            "index": DOCUMENT_INDEX.index_name,
            "method": vi.HNSW,
            "reason": vi.RECALL_CHECK_FAILED,
            "recall": d["checked_recall"],
            "serving": vi.HNSW,
        }
    ]


async def test_a_build_leaves_the_graph_of_another_namespace_untouched() -> None:
    """One namespace's graph serves while another of the org is built: the serving
    namespace keeps the same index parts, with their graphs, and neither leaves a staging
    row once ready."""
    serving = _Namespace("idx-beside")
    await serving.add_documents("a", 30)
    await serving.set_method(vi.HNSW)
    await serving.until_ready()
    parts = await serving.index_parts()
    assert parts and all(graph for *_, graph in parts), parts
    ns = _Namespace("idx-beside", org=serving.org, ns="other")
    await ns.add_documents("b", 30)
    await ns.set_method(vi.HNSW)

    await ns.until_ready()

    assert await ns.index_is_the_live_chunks() == 30 * CHUNKS_PER_DOC
    assert await serving.index_parts() == parts
    assert await serving.index_is_the_live_chunks() == 30 * CHUNKS_PER_DOC
    assert await ns.rows(_STAGED_ROWS) == [] and await serving.rows(_STAGED_ROWS) == []


async def test_copies_of_one_text_under_many_addresses_do_not_fail_the_recall_check() -> None:
    """Sixty live chunks hold one vector: each is at distance zero from the others, so
    which ten are a chunk's nearest is a tie. The candidates and the exact scan break
    it the same way, and the build is ready with every neighbour found."""
    ns = _Namespace("idx-copies")
    await ns.add_documents("a", 20)
    width = await index_state.declared_width(DOCUMENT_INDEX)
    await _write_chunks(_INSERT_COPIES, {**ns.params, "dim": width, "n": 60})
    await ns.set_method(vi.HNSW)

    state = await ns.until_ready()

    assert state.detail["checked_recall"] == 1.0
    assert await ns.index_is_the_live_chunks() == 20 * CHUNKS_PER_DOC + 60
    # A copy's nearest keys are the copies before the others, in key order, as the
    # exact scan returns them.
    await ns.stage()
    own = ("doc://copy/030", 0, 1)
    asked: dict[str, Any] = {"model": MODEL, "of": own}
    found = await repo.staging_nearest_keys(
        ns.org,
        ns.ns,
        **asked,
        count=vi.CANDIDATE_COUNT,
        candidate_list=engine.candidate_list(),
        seconds=vi.VERIFY_READ_SECONDS,
        keys=20,
    )
    exact = await repo.staging_exact_neighbours(ns.org, ns.ns, **asked, dim=width, count=10)
    assert list(exact) == [(f"doc://copy/{n:03d}", 0, 1) for n in range(10)]
    assert list(found) == [(f"doc://copy/{n:03d}", 0, 1) for n in range(20)]


async def test_more_copies_of_one_vector_than_a_read_has_candidates_do_not_fail_the_check() -> None:
    """Two hundred live chunks hold one vector, more than the 160 candidates of a read.
    The candidates of a copy are some of the copies, whichever ClickHouse returns, and
    the exact scan names the ten smallest keys of them all. Every kept key is at the
    exact neighbours' distance, so the check counts each neighbour found and the build
    is ready."""
    copies = vi.CANDIDATE_COUNT + 40
    ns = _Namespace("idx-many-copies")
    await ns.add_documents("a", 20)
    width = await index_state.declared_width(DOCUMENT_INDEX)
    await _write_chunks(_INSERT_COPIES, {**ns.params, "dim": width, "n": copies})
    await ns.set_method(vi.HNSW)

    state = await ns.until_ready()

    assert state.detail["checked_recall"] == 1.0
    assert await ns.index_is_the_live_chunks() == 20 * CHUNKS_PER_DOC + copies
    await ns.stage()
    sampled = await repo.staging_sample(
        ns.org, ns.ns, model=MODEL, vectors=vi.RECALL_SAMPLE_VECTORS
    )
    of_copies = [key for key in sampled if key[0].startswith("doc://copy/")]
    assert of_copies, "no sampled vector is a copy: the check did not see the tie"
    asked: dict[str, Any] = {"model": MODEL, "of": of_copies[0]}
    found = await repo.staging_nearest_keys(
        ns.org,
        ns.ns,
        **asked,
        count=vi.CANDIDATE_COUNT,
        candidate_list=engine.candidate_list(),
        seconds=vi.VERIFY_READ_SECONDS,
        keys=20,
    )
    exact = await repo.staging_exact_neighbours(ns.org, ns.ns, **asked, dim=width, count=10)
    assert len(found) == 20 and all(key[0].startswith("doc://copy/") for key in found)
    assert max(found.values()) <= max(exact.values())
    assert vi.neighbours_found(found, exact) == (10, 10)


# A second live row of every chunk of one document, under the same keys, its vector
# turned the other way: the farthest from where the first row's is.
_INSERT_SECOND_ROWS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
    "embedding_model, embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    "SELECT org, namespace, source_uri, chunk_idx, content, embedding_model, embedding_dim, "
    "arrayMap(x -> -toFloat32(x), embedding), doc_version, agent, user_id, session_id FROM loom.chunks "
    f"WHERE {_SCOPE} AND source_uri = {{uri:String}}"
)


async def test_a_recall_check_cut_between_two_vectors_scores_the_sample_it_began_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that a pass's budget cuts keeps the keys it has still to search in the
    `build` row, and the passes that follow search those: chunks copied into the
    staging table in between change what a new draw would hold and not what the check
    scores. A kept key the staging table does not hold starts the check over, with
    nothing counted from before. The exact scan names a key that two live rows hold
    once."""
    ns = _Namespace("idx-check-cut")
    await ns.add_documents("a", 4)
    await ns.set_method(vi.HNSW)
    width = await index_state.declared_width(DOCUMENT_INDEX)
    monkeypatch.setattr(vi, "RECALL_SAMPLE_VECTORS", 3)
    searched: list[docs.Key] = []
    in_turn: list[docs.Key] = []
    read = repo.staging_nearest_keys

    async def nearest_keys(*args: Any, **kw: Any) -> dict[docs.Key, float]:
        searched.append(kw["of"])
        in_turn.append(kw["of"])
        return await read(*args, **kw)

    monkeypatch.setattr(repo, "staging_nearest_keys", nearest_keys)
    # A turn's budget is spent once it searched one sampled vector.
    monkeypatch.setattr(engine.Pass, "spent", lambda self: bool(in_turn))
    turn = ns.turn

    async def one_turn(**kw: Any) -> str:
        in_turn.clear()
        return await turn(**kw)

    monkeypatch.setattr(ns, "turn", one_turn)

    state = await ns.until(lambda _: bool(searched))
    sampled = await repo.staging_sample(ns.org, ns.ns, model=MODEL, vectors=3)
    assert state.build == vi.BUILDING and searched == sampled[:1]
    assert state.detail["recall"]["left"] == [list(key) for key in sampled[1:]]
    # Two more documents, copied into the staging table: a new draw holds other keys.
    await ns.add_documents("b", 2)
    await ns.stage()
    assert await repo.staging_sample(ns.org, ns.ns, model=MODEL, vectors=3) != sampled
    state = await ns.until_ready()

    assert state.detail["checked_recall"] == 1.0
    assert searched == sampled and "recall" not in state.detail

    # A check whose kept keys the staging table does not all hold: its sums are of no
    # sample the graphs can still be scored on.
    await ns.stage()
    kept = {"left": [["doc://gone", 0, 1], list(sampled[0])], "hits": 0, "wanted": 10}
    walk = {"phase": vi.PHASE_VERIFY, vi.STAGING: True, vi.SERVING: vi.BRUTE_FORCE}
    walk["recall"] = kept
    begun = {k: v for k, v in state.detail.items() if k not in (vi.READY_AT, vi.AUDITED_AT)}
    await index_state.write_build(
        DOCUMENT_INDEX,
        ns.org,
        ns.ns,
        vi.BUILDING,
        detail=json.dumps({**begun, **walk}),
        actor="test",
    )
    del searched[:]
    drawn = await repo.staging_sample(ns.org, ns.ns, model=MODEL, vectors=3)
    state = await ns.until_ready()
    assert state.detail["checked_recall"] == 1.0
    assert searched == drawn

    await _write_chunks(_INSERT_SECOND_ROWS, {**ns.params, "uri": "doc://a/00000"})
    await ns.stage()
    own = sampled[0]
    asked = {**ns.params, "dim": width, "of_uri": own[0], "of_idx": own[1], "of_v": own[2]}
    rows = await get_client().query_all(repo.EXACT_NEIGHBOURS_STAGING, {**asked, "k": 1000})
    keys = [repo._key(row) for row in rows]
    live = {key[:3] for key in await ns.rows(_LIVE_CHUNKS)}
    assert len(keys) == len(set(keys)) and set(keys) == live - {own}


async def test_turning_the_method_off_drops_the_partitions() -> None:
    ns = _Namespace("idx-off")
    await ns.add_documents("a", 20)
    await ns.set_method(vi.HNSW)
    await ns.until_ready()
    assert len(await ns.rows(_INDEX_ROWS)) == 20 * CHUNKS_PER_DOC

    await ns.set_method(vi.BRUTE_FORCE)
    # The build's last fill statement started inside its time limit: no drop yet.
    assert await engine.turn_off(build.DOCUMENTS, await ns.state()) == "waiting"
    assert len(await ns.rows(_INDEX_ROWS)) == 20 * CHUNKS_PER_DOC
    await ns.two_hours_later()
    assert await engine.turn_off(build.DOCUMENTS, await ns.state()) == vi.OFF

    assert await ns.rows(_INDEX_ROWS) == []
    state = await ns.state()
    assert (state.build, state.detail) == (vi.OFF, {})
    # Turned on again, it is a fresh build.
    await ns.set_method(vi.HNSW)
    await ns.until_ready()
    assert await ns.index_is_the_live_chunks() == 20 * CHUNKS_PER_DOC


async def _graph_ready(label: str) -> _Namespace:
    """A namespace whose graph serves, with no fill statement of its build still able to
    commit."""
    ns = _Namespace(label)
    await ns.add_documents("a", 100)
    await ns.set_method(vi.HNSW)
    await ns.until_ready()
    await ns.two_hours_later()
    return ns


async def test_a_move_to_ivf_keeps_the_graph_serving_until_its_check_passes_and_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move from `hnsw` to `ivf`: the graph serves, vouched for, until the check of
    the copy read as one cluster passes; then the clusters serve, the audit log records
    the move with its recall, and the graph's partitions are dropped. Set to `hnsw`
    again, the scan serves until the new graph is ready."""
    ns = await _graph_ready("idx-move-ivf")
    indexed = await ns.rows(_INDEX_ROWS)
    # A floor every read reaches: the check's outcome is the case's, its recall the copy's.
    monkeypatch.setattr(vi, "RECALL_FLOOR_METHOD", 0.0)

    assert await ns.searched() == (vi.HNSW, None)

    await ns.switch(vi.IVF)
    assert await ns.serving() == (vi.HNSW, "queued", "moving")
    assert await ns.searched() == (vi.HNSW, None)
    assert await ns.turn() == engine.MOVING  # vouches for the graph that still serves
    assert await ns.readable()
    assert await ns.searched() == (vi.HNSW, None)
    assert await ns.end_move() is None
    assert await ns.rows(_INDEX_ROWS) == indexed

    assert await ns.check_move() == vi.READY
    state = await ns.state()
    recall = state.detail["recall"]
    assert 0 < recall <= 1 and state.detail[vi.SERVING] == vi.IVF
    assert (await ns.serving())[0] == vi.IVF
    assert await ns.searched() == (vi.IVF, None)
    assert {
        "index": DOCUMENT_INDEX.index_name,
        "method": vi.IVF,
        "recall": recall,
        "moved_from": vi.HNSW,
    } in await ns.audited(engine.METHOD_SERVING_EVENT)
    assert await ns.end_move() == vi.OFF
    assert await ns.rows(_INDEX_ROWS) == []
    assert (await ns.state()).build == vi.OFF
    assert (await ns.serving())[0] == vi.IVF
    assert await ns.searched() == (vi.IVF, None)

    await ns.switch(vi.HNSW)
    scan = methods.class_scan("documents")
    assert (await ns.serving())[:2] == (scan, "queued")
    await ns.turn()
    assert (await ns.serving())[0] == scan
    method, skipped = await ns.searched()
    assert method not in (vi.HNSW, vi.IVF) and skipped is not None
    await ns.until_ready()
    assert await ns.serving() == (vi.HNSW, "ready", None)
    assert await ns.searched() == (vi.HNSW, None)
    assert await ns.index_is_the_live_chunks() == 100 * CHUNKS_PER_DOC


async def test_a_move_to_exact_passes_its_check_at_once_and_drops_the_graph() -> None:
    ns = await _graph_ready("idx-move-exact")

    await ns.switch(vi.EXACT)
    assert await ns.serving() == (vi.HNSW, "queued", "moving")
    assert await ns.readable()
    assert await ns.searched() == (vi.HNSW, None)

    assert await ns.check_move() == vi.READY
    assert (await ns.state()).detail["recall"] == 1.0
    assert await ns.serving() == (vi.EXACT, "ready", None)
    assert await ns.searched() == (vi.EXACT, None)
    assert await ns.end_move() == vi.OFF
    assert await ns.rows(_INDEX_ROWS) == []
    assert await ns.searched() == (vi.EXACT, None)


async def test_a_move_below_the_floor_keeps_the_graph_serving_and_audits_its_recall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A floor no read reaches: the move fails, the graph keeps serving with its rows in
    the index table, and the audit log records the failure with the recall and what
    serves."""
    ns = await _graph_ready("idx-move-floor")
    indexed = await ns.rows(_INDEX_ROWS)
    monkeypatch.setattr(vi, "RECALL_FLOOR_METHOD", 1.01)

    await ns.switch(vi.IVF)
    assert await ns.check_move() == vi.FAILED

    state = await ns.state()
    recall = state.detail["recall"]
    assert 0 < recall <= 1 and state.detail["reason"] == vi.RECALL_CHECK_FAILED
    assert await ns.serving() == (vi.HNSW, "failed", "failed")
    assert await ns.turn() == engine.MOVING
    assert await ns.readable()
    assert await ns.searched() == (vi.HNSW, None)
    assert await ns.end_move() is None
    assert await ns.rows(_INDEX_ROWS) == indexed
    assert await ns.audited(engine.BUILD_FAILED_EVENT) == [
        {
            "index": DOCUMENT_INDEX.index_name,
            "method": vi.IVF,
            "reason": vi.RECALL_CHECK_FAILED,
            "recall": recall,
            "serving": vi.HNSW,
        }
    ]


async def test_a_set_from_a_scan_to_hnsw_scans_until_its_graph_is_ready() -> None:
    ns = _Namespace("idx-scan-to-graph")
    await ns.add_documents("a", 100)
    scan = methods.class_scan("documents")
    await ns.set_method(scan)
    assert await ns.serving() == (scan, "ready", None)

    await ns.switch(vi.HNSW)
    assert await ns.serving() == (scan, "queued", "not_built")
    await ns.turn()
    assert (await ns.serving())[0] == scan
    await ns.until_ready()
    assert await ns.serving() == (vi.HNSW, "ready", None)
    assert await ns.index_is_the_live_chunks() == 100 * CHUNKS_PER_DOC
