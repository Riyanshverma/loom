"""The memory vector index's two legs, a memory's value vector and its key vector, and
the method of a memory scope.

A defect these fail on: a key row written before every live process runs the key leg's
migration, or for a key vector of another width, or carrying the value vector; a walk
that counts or fills the value leg alone; a row of a recall sample
the release before kept read as a key of this one; a value row and a key row of one
version counted as a row held twice; a recall check that lets the larger leg hide a
graph that misses the other one, or forgets what a cut pass found of each leg; a memory
scope that waits for a `build` row no build writes; memory's `hnsw` not served; and an
earlier release's selection rows left on `hnsw` past the key leg's migration, or an
admin's row turned back with them.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import COPIED_COLUMNS, KEY_LEG_MIGRATION, MEMORY_INDEX
from server.memory.store import vector_index as repo
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import ddl

ROOT = Path(__file__).resolve().parents[2]
MODEL, WIDTH = "m", 4
TARGETS = {"n": (MODEL, WIDTH)}


def test_the_key_leg_migration_is_the_file_that_adds_the_leg_to_both_tables() -> None:
    (path,) = (ROOT / "schemas/migrations").glob(f"{KEY_LEG_MIGRATION:03d}_*.sql")
    text = path.read_text()
    for table in (MEMORY_INDEX.index_table, MEMORY_INDEX.staging_table):
        assert re.search(rf"ALTER TABLE {re.escape(table)} ADD COLUMN IF NOT EXISTS leg\b", text)
    # Not in the sort key: a key's value row and key row lie side by side in one granule.
    for table in ("memory_vectors", "memory_vectors_staging"):
        create = ddl(table)
        assert "`leg` Enum8('value' = 1, 'key' = 2) DEFAULT 'value'" in create
        assert "leg" not in create.split("ORDER BY", 1)[1]


def _row(key: str = "k", **over: Any) -> dict[str, Any]:
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "scope": "private",
        "memory_key": key,
        "memory_type": "semantic",
        "embedding_model": MODEL,
        "embedding_dim": WIDTH,
        "embedding": [0.5] * WIDTH,
        "version": 7,
        "created_at": None,
        "status": "active",
        "tombstoned_at": None,
        "memory_key_embedding_dim": WIDTH,
        "memory_key_embedding": [0.25] * WIDTH,
    }
    return {**row, **over}


def test_a_version_takes_a_key_row_of_its_key_vector_beside_its_value_row() -> None:
    value, key = memory_index.index_rows([_row()], targets=TARGETS, key_leg=True)
    assert set(value) == set(key) == {*COPIED_COLUMNS, "leg"}
    assert (value["leg"], value["embedding"]) == ("value", [0.5] * WIDTH)
    assert (key["leg"], key["embedding"]) == ("key", [0.25] * WIDTH)
    assert {c: value[c] for c in COPIED_COLUMNS if c != "embedding"} == {
        c: key[c] for c in COPIED_COLUMNS if c != "embedding"
    }


@pytest.mark.parametrize(
    "over",
    [
        {"memory_key_embedding_dim": 0, "memory_key_embedding": []},
        {"memory_key_embedding_dim": 3, "memory_key_embedding": [0.25] * 3},
        {"memory_key_embedding_dim": WIDTH, "memory_key_embedding": [0.25] * 3},
        {"memory_key_embedding_dim": None, "memory_key_embedding": None},
    ],
    ids=["none", "other-width", "short", "absent"],
)
def test_a_key_vector_not_of_the_builds_width_takes_no_key_row(over: dict[str, Any]) -> None:
    rows = memory_index.index_rows([_row(**over)], targets=TARGETS, key_leg=True)
    assert [r["leg"] for r in rows] == ["value"]


def test_no_key_row_before_the_fleet_runs_the_key_leg() -> None:
    rows = memory_index.index_rows([_row()], targets=TARGETS, key_leg=False)
    assert [r["leg"] for r in rows] == ["value"]


@pytest.mark.parametrize("staged", [False, True])
def test_a_walk_counts_and_fills_both_legs_of_each_head(staged: bool) -> None:
    """No build moves on while a process below the key leg's migration is live, so a
    walk takes a key row of every head whose key vector has the build's width, in the
    count and the fill alike: a fill of other legs than its count could leave rows out
    as the cursor moves on."""
    reads = repo._reads(staged)
    legs = "arrayFilter(l -> l = 'value' OR (memory_key_embedding_dim = {dim:UInt16}"
    for sql in (reads.missing, reads.fill):
        assert legs in sql and "AS leg_name" in sql
    assert "if(leg_name = 'key', memory_key_embedding, embedding) AS vector" in reads.fill
    assert reads.missing.startswith("SELECT count() AS n FROM loom.memory_embeddings FINAL")


def test_a_key_names_its_leg_and_a_sample_of_six_values_starts_again() -> None:
    raw = ["private", "a", "u", "s", "k", 7, "key"]
    key = memory_index.parse_key(raw)
    assert key == ("private", "a", "u", "s", "k", 7, "key")
    assert memory_index.leg_of(key) == "key"
    for other in (raw[:6], [*raw[:6], "chunk"]):
        with pytest.raises(ValueError):
            memory_index.parse_key(other)
    # The build reads such a sample as none, and draws a new one.
    kept = {"left": [raw[:6]], "hits": 1, "wanted": 1}
    assert vi.kept_sample(kept, memory_index.parse_key) == ([], 0, 0)


def test_a_value_row_and_a_key_row_of_one_version_are_not_a_row_held_twice() -> None:
    state = SimpleNamespace()
    assert not memory_index.worn({"n": 2, "keys": 2, "dead": 0}, state)  # type: ignore[arg-type]
    assert memory_index.worn({"n": 3, "keys": 2, "dead": 0}, state)  # type: ignore[arg-type]


class _Store:
    """The recall check's reads: each key's graph neighbours and exact neighbours, the
    key leg's graph finding one of two."""

    def __init__(self, sample: list[memory_index.Key]) -> None:
        self.sample = sample
        self.searched: list[memory_index.Key] = []

    async def staging_held_keys(self, *_: Any, keys: list[Any], **__: Any) -> int:
        return len(set(keys))

    async def staging_sample(self, *_: Any, **__: Any) -> list[memory_index.Key]:
        return list(self.sample)

    async def staging_nearest_keys(self, *_: Any, of: memory_index.Key, **__: Any) -> dict:
        self.searched.append(of)
        return {"a": 0.1, "b": 0.2} if of[6] == "value" else {"a": 0.1}

    async def staging_exact_neighbours(self, *_: Any, of: memory_index.Key, **__: Any) -> dict:
        return {"a": 0.1, "b": 0.2}


def _key(name: str, leg: str) -> memory_index.Key:
    return ("private", "a", "u", "s", name, 1, leg)


def _turn(store: _Store, spent: Any = lambda: False, detail: dict | None = None) -> Any:
    plane = SimpleNamespace(
        store=store, parse_key=memory_index.parse_key, leg_of=memory_index.leg_of, spare_keys=10
    )
    env = SimpleNamespace(model=MODEL, width=WIDTH, spent=spent)
    return SimpleNamespace(
        env=env, detail={} if detail is None else detail, plane=plane, scope=("o", "n")
    )


async def test_the_recall_check_scores_each_leg_and_gives_the_lowest() -> None:
    """Three value keys found whole and one key key found half: 7 of 8 neighbours in
    all, over the floor, yet the key leg's graph misses half of its own."""
    sample = [_key("v1", "value"), _key("v2", "value"), _key("v3", "value"), _key("k1", "key")]
    turn = _turn(_Store(sample))
    assert await engine._recall(turn) == 0.5
    assert turn.detail[vi.RECALL_LEGS] == {"key": 0.5, "value": 1.0}


async def test_a_recall_check_cut_by_the_budget_keeps_each_legs_counts() -> None:
    sample = [_key("k1", "key"), _key("v1", "value"), _key("v2", "value")]
    store = _Store(sample)
    calls = iter([False, True])
    turn = _turn(store, spent=lambda: next(calls))
    assert await engine._recall(turn) is None
    kept = turn.detail["recall"]
    assert kept["legs"] == {"key": (1, 2), "value": (2, 2)}
    # The next pass goes on with the keys left, and what each leg found so far.
    resumed = _turn(store, detail=turn.detail)
    assert await engine._recall(resumed) == 0.5
    assert resumed.detail[vi.RECALL_LEGS] == {"key": 0.5, "value": 1.0}
    assert store.searched == sample


def test_a_kept_count_that_is_not_one_reads_as_none() -> None:
    assert vi.kept_legs({"legs": {"key": [1, 2]}}) == {"key": (1, 2)}
    for other in (None, [], {"legs": []}, {"legs": {"key": [1]}}, {"legs": {"key": ["x", 1]}}):
        assert vi.kept_legs(other) == {}


def test_memory_serves_hnsw_and_its_scopes_read_the_namespace_wide_build_row() -> None:
    """One build of the namespace fills both scopes' partitions and writes the bare
    `build` row: a scope that waited for a row of its own would never serve its graph."""
    assert "hnsw" in methods.SERVED["memory"]
    values = index_state.SlotValues(
        {("n", methods.slot("method", "memory")): "hnsw", ("n", "build"): vi.READY}
    )
    for scope in ("private", "shared"):
        state = methods.method_from(values, "n", "memory", scope)
        assert (state.configured, state.serving, state.source) == ("hnsw", "hnsw", "override")
    # Without the build row both scopes serve the scan.
    queued = index_state.SlotValues({("n", methods.slot("method", "memory")): "hnsw"})
    assert methods.method_from(queued, "n", "memory", "private").serving == "codes_first"


def test_a_default_row_returns_the_scope_to_the_class_default() -> None:
    """The row the key leg's migration writes over a selection row: the class default
    configured, and no graph named as coming, while the build turns the index off."""
    values = index_state.SlotValues(
        {("n", methods.slot("method", "memory")): vi.DEFAULT, ("n", "build"): vi.READY}
    )
    state = methods.method_from(values, "n", "memory", "private")
    assert (state.configured, state.serving, state.phase, state.source) == (
        "codes_first",
        "codes_first",
        "ready",
        "default",
    )
    # A graph with no override the memory default does not build: the pass drops it.
    assert vi.DEFAULT in vi.NO_OVERRIDE


def _selection_step() -> str:
    path = ROOT / "schemas/migrations" / f"{KEY_LEG_MIGRATION:03d}_memory_vector_key_leg.sql"
    (step,) = [s for s in clickhouse_local.migration(path.name) if s.startswith("INSERT")]
    return step


def test_the_migration_returns_the_workers_hnsw_rows_alone_to_the_default() -> None:
    step = _selection_step()
    assert f"INTO {MEMORY_INDEX.state_table} " in step
    assert f"actor = '{MEMORY_INDEX.actor}'" in step
    assert f"slot = '{vi.METHOD}' AND value = '{vi.HNSW}'" in step
    assert f"'{vi.DEFAULT}'" in step and f"FROM {MEMORY_INDEX.state_table} FINAL" in step


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_migration_turns_the_selection_back_and_keeps_an_admins_row(
    tmp_path: Path,
) -> None:
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory_vector_state"))
    worker, admin = MEMORY_INDEX.actor, "user:ada@example.com"
    rows = [
        ("n1", vi.METHOD, vi.HNSW, worker),
        ("n2", vi.METHOD, vi.HNSW, admin),
        ("n3", vi.BUILD, vi.READY, worker),
    ]
    for ns, slot, value, actor in rows:
        await ch.insert(
            MEMORY_INDEX.state_table,
            [{"org": "acme", "namespace": ns, "slot": slot, "value": value, "actor": actor}],
        )
    await ch.execute(_selection_step())
    await ch.execute(_selection_step())
    got = await ch.query_all(
        f"SELECT namespace, slot, value, actor FROM {MEMORY_INDEX.state_table} FINAL "
        "ORDER BY namespace"
    )
    assert [(r["namespace"], r["value"], r["actor"]) for r in got] == [
        ("n1", vi.DEFAULT, worker),
        ("n2", vi.HNSW, admin),
        ("n3", vi.READY, worker),
    ]
