"""The build of a namespace's memory vector index on a real ClickHouse: a namespace of a
few thousand search documents whose method is `hnsw` reaches `ready` with its recall
check passed and every servable head in the index once, and an erasure, a purge
request, revisions past the dead-row bound and the retention TTL each leave the index
holding no copy its source no longer has. A `hnsw` row written in the index worker's own
name, as a build of the index that chose its own namespaces left it, goes back to the
class default at the key leg's migration and its partitions are dropped, while an
admin's row beside it stays. A user erased while the namespace's chunk graph is ready, or
while its build waits for its graphs in the staging table, leaves no row of the user in
either chunk index table, and the chunk build begun again is ready with the other user's
chunks alone.

A defect these fail on: a build that never reaches `ready` or passes a recall check
below the floor, a servable head with no index row or one held twice, a user erasure
whose rebuild copies a row of the user, a purge request that starts no rebuild or whose
rebuild copies a deleted version, dead rows past the bound that start no build, an
index a search may read while a process below the migration beats, a TTL that removes
the documents and keeps their copies, a worker's own `hnsw` row left on a graph or an
admin's turned back, a chunk index or staging row of an erased user, or one the census
does not count, and a statement ClickHouse refuses.

The method row is written with the selection's own writer, the documents straight into
`loom.memory_embeddings` and the chunks into `loom.memory_chunks`. Each test drives its
own namespace's turns, so no other namespace of the ClickHouse is read or dropped.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from server.core import instances
from server.core.ch import get_client
from server.core.schema.journal import split_statements
from server.core.vectors.index import budget
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.erasure.app import saga_steps
from server.erasure.store import census
from server.erasure.store import steps_memory as memory_steps
from server.memory.app.vector_index_build import MEMORY, MEMORY_CHUNKS
from server.memory.domain.vector_index import KEY_LEG_MIGRATION, MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.settings import settings
from server.storage import retention_overrides
from tests.integration import _vector_index
from tests.integration._resources import unique_org

if not os.environ.get("LOOM_CH_HOST"):
    pytest.skip("needs LOOM_CH_HOST", allow_module_level=True)

pytestmark = pytest.mark.oldest_clickhouse

MODEL = "mem-idx-model"
KEYS = 3000
MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"

# `n` keys from the `first`th at `version`, half of them the user u-1's and half u-2's, their vectors
# distinct and `days` old. Groups of 50 share half their coordinates so the exact
# neighbours stand out from unrelated keys even after one user's rows are erased.
# No index row goes in with them, as for a write that had not read the method.
_INSERT = (
    "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, scope, "
    "memory_key, memory_type, embedding_model, embedding_dim, embedding, version, status, "
    "created_at, memory_key_embedding) "
    "SELECT {org:String}, {ns:String}, 'writer', if(number % 2 = 0, 'u-1', 'u-2'), '-', "
    "'private', concat('k-', leftPad(toString(number), 5, '0')), 'semantic', {model:String}, "
    "{dim:UInt16}, arrayMap(i -> toFloat32(cityHash64("
    "if(i % 2 = 0, intDiv(number, 50), number), i, {version:UInt64}) % 2000) "
    "/ 1000 - 1, range({dim:UInt16})), {version:UInt64}, 'active', "
    "now() - toIntervalDay({days:UInt32}), arrayMap(i -> toFloat32(0), range({dim:UInt16})) "
    "FROM numbers({first:UInt32}, {n:UInt32})"
)
_SCOPE = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
_KEY = "toString(scope), agent, user_id, session_id, memory_key, version"
_HEADS = (
    f"SELECT {_KEY} FROM loom.memory_embeddings FINAL WHERE {_SCOPE} "
    f"AND tombstoned_at IS NULL ORDER BY {_KEY} "
    "SETTINGS optimize_move_to_prewhere_if_final = 0, use_skip_indexes_if_final = 0"
)
_INDEX_ROWS = f"SELECT {_KEY} FROM loom.memory_vectors WHERE {_SCOPE} ORDER BY {_KEY}"
_OF_USER = (
    "SELECT count() AS n FROM loom.memory_vectors WHERE org = {org:String} "
    "AND namespace = {ns:String} AND user_id = {uid:String}"
)
_HOURS_AGO = "SELECT toString(now64(3, 'UTC') - toIntervalHour({h:UInt32})) AS t"
# `n` chunks of long memories, four a memory under its set-chunk session, a memory the
# user u-1's or u-2's in turn, their vectors distinct in groups of 50 as the keys' are, and
# no index row.
CHUNKS = 400
_INSERT_CHUNKS = (
    "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, chunk_index, "
    "content_sha256, content, embedding, embedding_model, embedding_dim, parent_memory_key) "
    "SELECT {org:String}, {ns:String}, 'writer', "
    "if(intDiv(number, 4) % 2 = 0, 'u-1', 'u-2'), "
    "concat('memory.set:k-', toString(intDiv(number, 4))), toUInt32(number % 4), "
    "leftPad(lower(hex(cityHash64(number))), 64, '0'), 'text', arrayMap(i -> toFloat32("
    "cityHash64(if(i % 2 = 0, intDiv(number, 50), number), i) % 2000) / 1000 - 1, "
    "range({dim:UInt16})), {model:String}, {dim:UInt16}, "
    "concat('k-', toString(intDiv(number, 4))) FROM numbers({n:UInt32})"
)
_CHUNK_TABLES = (
    "loom.memory_chunks",
    MEMORY_CHUNK_INDEX.index_table,
    MEMORY_CHUNK_INDEX.staging_table,
)


@pytest.fixture(autouse=True)
async def _ch_connected(monkeypatch: pytest.MonkeyPatch):
    """The test the namespace's only writer, so no write is still in flight under a
    state it read before the method row or the drop, and no search holds a state older
    than a `building` row. The build takes the staging table's parts as they are once
    their count stops falling."""
    monkeypatch.setattr(engine, "whole_after_ms", lambda: 0)
    monkeypatch.setattr(engine, "unread_after_ms", lambda: 0)
    monkeypatch.setattr(vi, "MERGE_SETTLE_SECONDS", 0)
    index_state.reset_cache()
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()
    index_state.reset_cache()


async def _no_sleep(_seconds: float) -> None:
    return None


class _Namespace:
    def __init__(self, label: str) -> None:
        self.org, self.ns = unique_org(label), "mem"
        self.params: dict[str, Any] = {"org": self.org, "ns": self.ns, "model": MODEL}

    async def width(self) -> int:
        width = await index_state.declared_width(MEMORY_INDEX)
        assert width, "the index table declares no vector index"
        return width

    async def add(self, version: int, *, first: int = 0, n: int = KEYS, days: int = 0) -> None:
        params = {**self.params, "dim": await self.width(), "version": version}
        await get_client().execute(_INSERT, {**params, "first": first, "n": n, "days": days})

    async def set_hnsw(self) -> None:
        await index_state.request_reset(
            MEMORY_INDEX, self.org, [self.ns], vi.RESET_SET, actor="test"
        )
        await index_state.write_method(MEMORY_INDEX, self.org, self.ns, vi.HNSW, actor="test")

    async def rows(self, sql: str, **extra: Any) -> list[tuple[Any, ...]]:
        found = await get_client().query_all(sql, {**self.params, **extra})
        return [tuple(r.values()) for r in found]

    async def state(self) -> vi.IndexState:
        return await index_state.build_state(MEMORY_INDEX, self.org, self.ns)

    async def turn(self) -> str:
        below_age_ms, below_live, staging_live = await instances.read_below_both(
            get_client(), MEMORY_INDEX.migration, MEMORY_INDEX.staging_migration
        )
        env = engine.Pass(
            plane=MEMORY,
            model=MODEL,
            width=await self.width(),
            below_age_ms=below_age_ms,
            below_live=below_live,
            staging_live=staging_live,
            limit=await budget.limit_bytes(),
        )
        return await engine.advance(await self.state(), env)

    async def until_ready(self) -> vi.IndexState:
        """Turns until the build is ready, half a second apart while it waits for the
        staging table's merges and the mutation that builds its graphs."""
        outcomes = [await self.turn()]
        while outcomes[-1] != vi.READY and len(outcomes) < 120:
            await asyncio.sleep(0.5)
            outcomes.append(await self.turn())
        assert outcomes[-1] == vi.READY, outcomes
        return await self.state()

    async def index_is_the_heads(self) -> int:
        heads = await self.rows(_HEADS)
        indexed = await self.rows(_INDEX_ROWS)
        assert indexed == heads
        return len(heads)

    async def audit_due(self) -> None:
        """Write the ready row again as it reads two hours on: its audit is due, and no
        fill statement of the build can still commit."""
        state = await self.state()
        assert state.build == vi.READY
        old = (await get_client().query_all(_HOURS_AGO, {"h": 2}))[0]["t"]
        await index_state.write_build(
            MEMORY_INDEX,
            self.org,
            self.ns,
            vi.READY,
            detail=json.dumps({**state.detail, vi.AUDITED_AT: old, vi.FILL_STARTED_AT: old}),
            actor="test",
        )


async def _built(label: str) -> _Namespace:
    ns = _Namespace(label)
    await ns.add(1)
    await ns.set_hnsw()
    started = time.monotonic()
    state = await ns.until_ready()
    print(f"memory index of {KEYS} rows built in {time.monotonic() - started:.1f} s")
    assert state.detail["checked_recall"] >= vi.RECALL_FLOOR
    assert await ns.index_is_the_heads() == KEYS
    return ns


async def test_a_namespace_reaches_ready_and_a_process_below_the_migration_unverifies_it() -> None:
    ns = await _built("mem-idx-ready")
    state = await ns.state()
    model, width = MODEL, await ns.width()
    assert state.refusal(model=model, width=width, below_age_ms=10**12, later_ms=0) == ""
    # A beat below the migration newer than the build row: the index is not read.
    assert state.refusal(model=model, width=width, below_age_ms=0, later_ms=0) != ""


async def test_a_user_erasure_drops_the_partition_and_the_rebuild_holds_none_of_the_user() -> None:
    ns = await _built("mem-idx-erase")
    await ns.audit_due()  # no fill statement of the build can still commit
    await get_client().execute(
        f"DELETE FROM loom.memory_embeddings WHERE {_SCOPE} AND user_id = 'u-1'",
        ns.params,
        settings={"lightweight_deletes_sync": 2},
    )
    dropped = await saga_steps._step_drop_memory_vectors_by_user(ns.org, "u-1", sleep=_no_sleep)
    assert dropped == KEYS
    assert await ns.rows(_OF_USER, uid="u-2") == [(0,)]
    await ns.until_ready()
    assert await ns.rows(_OF_USER, uid="u-1") == [(0,)]
    assert await ns.index_is_the_heads() == KEYS // 2


async def test_a_purge_request_rebuilds_without_the_deleted_versions() -> None:
    ns = await _built("mem-idx-purge")
    await get_client().execute(
        f"DELETE FROM loom.memory_embeddings WHERE {_SCOPE} AND memory_key < 'k-00100'",
        ns.params,
        settings={"lightweight_deletes_sync": 2},
    )
    index_state.forget(MEMORY_INDEX, ns.org)  # read the method row the build set
    await index_state.request_purge(MEMORY_INDEX, ns.org, ns.ns, actor="test")
    await ns.audit_due()
    assert await ns.turn() == vi.BUILDING
    await ns.until_ready()
    assert await ns.index_is_the_heads() == KEYS - 100


async def test_revisions_past_the_dead_row_bound_rebuild() -> None:
    ns = await _built("mem-idx-worn")
    # Two revisions of every key, each with its index row, as a writer leaves them.
    for version in (2, 3):
        await ns.add(version)
        rows = await get_client().query_all(
            f"SELECT * FROM loom.memory_embeddings WHERE {_SCOPE} AND version = {{v:UInt64}}",
            {**ns.params, "v": version},
        )
        await repo.write_index_rows(rows, await repo.read_targets(rows))
    assert len(await ns.rows(_INDEX_ROWS)) == 3 * KEYS
    await ns.audit_due()
    assert await ns.turn() == vi.BUILDING
    await ns.until_ready()
    assert await ns.index_is_the_heads() == KEYS


async def test_the_retention_ttl_removes_the_copies_with_their_documents() -> None:
    """The namespace's retention override, as the retention worker renders it, on both
    tables: the expired documents and their copies leave at the same merge."""
    ns = _Namespace("mem-idx-ttl")
    await ns.add(1, n=100, days=40)
    await ns.add(1, first=100, n=100, days=0)
    await ns.set_hnsw()
    await ns.until_ready()
    assert len(await ns.rows(_INDEX_ROWS)) == 200
    override = {"org": ns.org, "namespace": ns.ns, "retention_days": 30, "warm_days": 0}
    alters = {
        target.table: sql
        for target, sql, _ in retention_overrides.compute_alters(
            settings, namespace_overrides=[override]
        )
    }
    tables = ("loom.memory_embeddings", "loom.memory_vectors")
    try:
        for table in tables:
            await get_client().execute(alters[table])
            await get_client().execute(f"OPTIMIZE TABLE {table} FINAL")
        assert await ns.index_is_the_heads() == 100
        assert all(row[4] >= "k-00100" for row in await ns.rows(_INDEX_ROWS))
    finally:
        for table in tables:
            await get_client().execute(f"ALTER TABLE {table} REMOVE TTL")


async def test_a_method_row_in_the_workers_name_goes_back_to_the_default_and_is_dropped() -> None:
    """A namespace built under a `hnsw` row the index worker wrote in its own name, and
    another whose row an admin wrote: the key leg's migration writes `default` over the
    first alone, and the turn of a namespace no longer set to a graph drops its
    partitions. The migration's statement runs on the test's org alone, as other tests
    share the ClickHouse."""
    ns = _Namespace("mem-idx-chosen")
    await ns.add(1, n=100)
    actor = MEMORY_INDEX.actor
    await index_state.request_reset(MEMORY_INDEX, ns.org, [ns.ns], vi.RESET_SET, actor=actor)
    await index_state.write_method(MEMORY_INDEX, ns.org, ns.ns, vi.HNSW, actor=actor)
    await ns.until_ready()
    assert await ns.index_is_the_heads() == 100
    await index_state.write_method(MEMORY_INDEX, ns.org, "chosen-by-admin", vi.HNSW, actor="test")
    await ns.audit_due()  # no fill statement of the build can still commit

    migration = MIGRATIONS / f"{KEY_LEG_MIGRATION:03d}_memory_vector_key_leg.sql"
    (step,) = [s for s in split_statements(migration.read_text()) if s.startswith("INSERT")]
    await get_client().execute(f"{step} AND org = {{org:String}}", {"org": ns.org})
    index_state.forget(MEMORY_INDEX, ns.org)
    assert (await ns.state()).method == vi.DEFAULT
    admin = await index_state.build_state(MEMORY_INDEX, ns.org, "chosen-by-admin")
    assert admin.method == vi.HNSW
    assert await engine.turn_off(MEMORY, await ns.state()) == vi.OFF
    assert await ns.rows(_INDEX_ROWS) == []


async def _chunk_residue(org: str) -> dict[str, int]:
    """The census of u-1 in the chunk tables: each that holds a row of theirs, and how
    many."""
    found = await census.table_residue(org, "user_id", "u-1", contact_keys=[], spellings=["u-1"])
    return {table: n for table, n in found.items() if n and table in _CHUNK_TABLES}


@pytest.mark.parametrize("staged", [False, True], ids=["ready", "staged"])
async def test_a_user_erasure_leaves_no_row_of_the_user_in_the_chunk_index(staged: bool) -> None:
    """The user's chunk rows and their copies in the chunk index, ready or still in the
    staging table: the user steps for the chunks and for the chunk index leave no row of
    the user in any chunk table, and the chunk build begun again copies the other user's
    chunks alone."""
    org, ns = unique_org("mem-chunk-erase"), "mem"
    width = await index_state.declared_width(MEMORY_CHUNK_INDEX)
    assert width, "the chunk index table declares no vector index"
    params = {"org": org, "ns": ns, "model": MODEL, "dim": width, "n": CHUNKS}
    await get_client().execute(_INSERT_CHUNKS, params)
    await index_state.request_reset(MEMORY_INDEX, org, [ns], vi.RESET_SET, actor="test")
    await index_state.write_method(MEMORY_INDEX, org, ns, vi.HNSW, actor="test")
    if staged:
        await _vector_index.build_until(
            org,
            ns,
            model=MODEL,
            plane=MEMORY_CHUNKS,
            done=lambda state: state.detail.get("phase") == vi.PHASE_MATERIALIZE,
        )
        held = MEMORY_CHUNK_INDEX.staging_table
    else:
        ready = await _vector_index.build_until_ready(org, ns, model=MODEL, plane=MEMORY_CHUNKS)
        assert ready.detail["rows"] == CHUNKS, ready.detail
        held = MEMORY_CHUNK_INDEX.index_table
    assert held in await _chunk_residue(org)

    await memory_steps.delete_memory_chunks_by_user(org, "u-1")
    dropped = await saga_steps._step_drop_memory_chunk_vectors_by_user(org, "u-1", sleep=_no_sleep)

    assert dropped > 0 and await _chunk_residue(org) == {}
    rebuilt = await _vector_index.build_until_ready(org, ns, model=MODEL, plane=MEMORY_CHUNKS)
    assert rebuilt.detail["rows"] == CHUNKS // 2, rebuilt.detail
    assert await _chunk_residue(org) == {}
