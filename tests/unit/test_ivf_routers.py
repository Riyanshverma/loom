"""The centroids a document namespace's `ivf` reads and writes route by
(`server/knowledge/app/ivf_routers.py`): one load per (namespace, model, generation),
shared by the callers that miss together and kept, a failed one remembered as none.

A defect these fail on: callers that miss together each reading the generation; a load
that fails failing the read or the write that asked; a newer serving generation, or the
same number served again after an erasure, answered with the centroids loaded before;
a generation loaded with the probes, multiplier and fresh tier its `generation` row
records for another; the writers of a namespace set to another method still assigning
clusters no read routes by; and a load that waits for a stream slot, which downloads
hold for as long as their readers take, so a namespace is read as one cluster while
they last.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from server.core import ch as ch_mod
from server.core import ch_stream
from server.core.vectors.index import budget, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import ivf_routers
from server.knowledge.store import vector_centroids
from server.settings import settings

ORG, NS, MODEL = "acme", "docs", "m1"


def _cents(generation: int) -> ivf.Centroids:
    return ivf.Centroids(
        generation=generation,
        matrix=np.eye(2, dtype=np.float32),
        ids=np.asarray([1, 2], dtype=np.uint32),
        sizes={1: 1, 2: 1, 0: 0},
        band=0,
    )


class _Store:
    """The serving `generation` row's value, and `load_generation` answers that wait for
    `release`."""

    def __init__(self) -> None:
        self.value = "2:a1"
        self.loads: list[str] = []
        self.fail = False
        self.release = asyncio.Event()

    async def serving_value(self, org: str, namespace: str) -> str:
        return self.value

    async def load(self, org: str, namespace: str, model: str, value: str) -> Any:
        self.loads.append(value)
        await self.release.wait()
        if self.fail:
            raise ConnectionError("store unreachable")
        return _cents(methods.generation_of(value))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    s = _Store()
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    monkeypatch.setattr(ivf_routers, "serving_value", s.serving_value)
    monkeypatch.setattr(ivf_routers, "load_generation", s.load)
    ivf_routers.reset_cache()
    yield s
    ivf_routers.reset_cache()


async def test_callers_that_miss_together_share_one_load(store: _Store) -> None:
    waiting = [asyncio.create_task(ivf_routers.centroids(ORG, NS, MODEL)) for _ in range(8)]
    await asyncio.sleep(0)
    store.release.set()

    got = await asyncio.gather(*waiting)

    assert store.loads == ["2:a1"]
    assert all(c is got[0] and c is not None and c.generation == 2 for c in got)
    # kept: a later caller reads no generation
    assert await ivf_routers.centroids(ORG, NS, MODEL) is got[0]
    assert store.loads == ["2:a1"]


async def test_a_failed_load_answers_none_and_is_remembered(store: _Store) -> None:
    store.fail = True
    store.release.set()

    assert await ivf_routers.centroids(ORG, NS, MODEL) is None
    assert await ivf_routers.centroids(ORG, NS, MODEL) is None
    assert store.loads == ["2:a1"]


async def test_a_newer_serving_generation_is_loaded_apart(store: _Store) -> None:
    store.release.set()
    assert (await ivf_routers.centroids(ORG, NS, MODEL)).generation == 2  # type: ignore[union-attr]

    store.value = "3:b2"

    assert (await ivf_routers.centroids(ORG, NS, MODEL)).generation == 3  # type: ignore[union-attr]
    assert store.loads == ["2:a1", "3:b2"]


async def test_a_generation_served_again_after_an_erasure_is_loaded_apart(store: _Store) -> None:
    """An erasure deletes the namespace's centroids and its build numbers the next
    generation from what is left: the same number, trained on other rows, is served
    under another token."""
    store.release.set()
    first = await ivf_routers.centroids(ORG, NS, MODEL)

    store.value = "2:c3"

    again = await ivf_routers.centroids(ORG, NS, MODEL)
    assert again is not None and again is not first and again.generation == 2
    assert store.loads == ["2:a1", "2:c3"]


async def test_no_serving_generation_routes_by_none(store: _Store) -> None:
    store.value = ""
    assert await ivf_routers.centroids(ORG, NS, MODEL) is None
    assert store.loads == []


async def test_a_namespace_of_another_method_loads_no_centroids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace set to another method keeps its `generation` row: its reads route by
    no cluster, so its writers load and assign none, but while a move from `ivf` to it
    is still checked; a move to `ivf` routes by none until its check passed."""
    values = {(NS, methods.GENERATION_SLOT): "2:a1"}
    moves: dict[tuple[str, str], vi.Move] = {}
    loads: list[str] = []

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return index_state.SlotValues(values, moves=moves)

    async def load(org: str, namespace: str, model: str, value: str) -> ivf.Centroids:
        loads.append(value)
        return _cents(methods.generation_of(value))

    monkeypatch.setattr(budget, "switched_off", lambda: False)
    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(ivf_routers, "load_generation", load)
    ivf_routers.reset_cache()

    for method in ("", vi.BRUTE_FORCE, vi.HNSW):
        values[(NS, vi.METHOD)] = method
        assert await ivf_routers.centroids(ORG, NS, MODEL) is None
    assert loads == []

    # A move to `ivf` whose check has not passed: what it moves from serves.
    values[(NS, vi.METHOD)], values[(NS, vi.BUILD)] = vi.IVF, vi.QUEUED
    moves[(NS, vi.BUILD)] = vi.Move(vi.IVF, vi.HNSW)
    assert await ivf_routers.centroids(ORG, NS, MODEL) is None and loads == []

    moves.clear()
    assert (await ivf_routers.centroids(ORG, NS, MODEL)).generation == 2  # type: ignore[union-attr]
    assert loads == ["2:a1"]

    # A move from `ivf` whose check has not passed keeps its reads and writers routed.
    ivf_routers.reset_cache()
    values[(NS, vi.METHOD)] = "exact"
    moves[(NS, vi.BUILD)] = vi.Move("exact", vi.IVF)
    assert (await ivf_routers.centroids(ORG, NS, MODEL)).generation == 2  # type: ignore[union-attr]
    ivf_routers.reset_cache()


async def test_a_generation_takes_the_detail_its_row_records_for_it_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller whose cached state names generation 2 loads it after the row moved on to
    3: the row's probes, multiplier and fresh tier are 3's, so 2 takes the settings'."""
    row = {"value": "2:a1", "detail": {"probes": 96, "codes_multiplier": 80, "fresh_rows": 7}}

    async def read_slots(spec: Any, slots: Any, *, org: Any = None, namespace: Any = None) -> Any:
        return [{"org": ORG, "namespace": NS, "slot": slots[0], **row}]

    async def read_generation(*args: Any, generation: int, **kw: Any) -> Any:
        return vector_centroids.Generation(
            ids=np.asarray([1, 2], dtype=np.uint32),
            matrix=np.eye(2, dtype=np.float32),
            rows={1: 5, 2: 6},
        )

    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(vector_centroids, "read_generation", read_generation)

    named = await ivf_routers.load_generation(ORG, NS, MODEL, "2:a1")
    assert named is not None and named.generation == 2
    assert (named.probes, named.codes_multiplier, named.sizes[0]) == (96, 80, 7)

    for moved_on in ("3:b2", "2:c3"):  # a newer generation, or 2 served again
        row["value"] = moved_on
        passed = await ivf_routers.load_generation(ORG, NS, MODEL, "2:a1")
        assert passed is not None and passed.generation == 2
        sizes = {1: 5, 2: 6, 0: 0}
        assert (passed.probes, passed.codes_multiplier, passed.sizes) == (0, 0, sizes)


async def test_a_generation_the_row_moved_on_from_keeps_the_namespace_band(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller whose cached state names generation 2 loads it, after the row
    moved on to 3, with band 0: its writes would file clustered rows in the shared buckets
    instead of the namespace's band partitions, and nothing moves them back."""
    rows = {
        methods.GENERATION_SLOT: {"value": "3:b2", "detail": {"band": 72, "probes": 96}},
        methods.TABLE_SLOT: {"value": "loom.chunk_ivf", "detail": {"band": 72}},
    }

    async def read_slots(spec: Any, slots: Any, *, org: Any = None, namespace: Any = None) -> Any:
        return [{"org": ORG, "namespace": NS, "slot": s, **rows[s]} for s in slots if s in rows]

    async def read_generation(*args: Any, generation: int, **kw: Any) -> Any:
        return vector_centroids.Generation(
            ids=np.asarray([1, 2], dtype=np.uint32),
            matrix=np.eye(2, dtype=np.float32),
            rows={1: 5, 2: 6},
        )

    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(vector_centroids, "read_generation", read_generation)

    passed = await ivf_routers.load_generation(ORG, NS, MODEL, "2:a1")
    assert passed is not None
    assert (passed.generation, passed.band, passed.probes) == (2, 72, 0)


class _Driver:
    """The driver under a real `CHClient`: it answers a generation's width and its
    RowBinary rows, and opens streams that stay open until their reader closes them."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def query(self, sql: str, **_: Any) -> Any:
        return SimpleNamespace(column_names=("dim",), result_rows=[(2,)], summary=None)

    async def raw_query(self, sql: str, **_: Any) -> bytes:
        return self.body

    async def raw_stream(self, sql: str, **_: Any) -> Any:
        return _Open()


class _Open:
    async def __aenter__(self) -> _Open:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


async def test_a_load_reads_its_generation_while_downloads_hold_every_stream_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = np.zeros(2, dtype=ch_stream.vector_layout(vector_centroids._ROW, 2))
    rows["cid"], rows["rows"], rows["centroid_len"], rows["centroid"] = [1, 2], [5, 6], 2, np.eye(2)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 50)
    client = ch_mod.CHClient()
    client._client = _Driver(rows.tobytes())

    async def serving_value(org: str, namespace: str) -> str:
        return "2:a1"

    async def read_slots(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(budget, "switched_off", lambda: False)
    monkeypatch.setattr(ivf_routers, "serving_value", serving_value)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(vector_centroids, "get_client", lambda: client)
    ivf_routers.reset_cache()

    async with AsyncExitStack() as downloads:
        for _ in range(ch_mod.STREAM_SLOTS):
            await downloads.enter_async_context(client.raw_stream("SELECT data FORMAT RawBLOB"))
        cents = await ivf_routers.centroids(ORG, NS, MODEL)
    ivf_routers.reset_cache()

    assert cents is not None and cents.generation == 2
    assert cents.ids.tolist() == [1, 2] and cents.sizes == {1: 5, 2: 6, 0: 0}
    assert np.array_equal(cents.matrix, np.eye(2, dtype=np.float32))
