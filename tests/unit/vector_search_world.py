"""The facts `knowledge.vector_search_set` and `knowledge.vector_search_status` read, and
every state row they write, for the unit tests of the two ops
(`tests/unit/test_vector_search_option.py`, `tests/unit/test_vector_search_redaction.py`).

`install` replaces each read of `server/knowledge/app/vector_search_option.py` with the
world's own: the documents namespace's state row (`World.row`), the slots of every class
in its own state table (`World.slots_of`), the classes the namespace holds, the caller's
roles, the memory budget, the rows a memory or class graph would hold and the deployment
states. Every replica holds every graph loaded (`every_graph_warm`). A write lands in
`World.written` and in the rows the next read of its state table returns.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any

import pytest

from server.auth import authz, machines
from server.core import instances
from server.core.schema import preflight
from server.core.vectors.index import budget, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VectorClass
from server.knowledge.app import vector_index_read
from server.knowledge.app import vector_search_option as option
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_index as repo
from server.memory.app import class_index_build
from server.memory.app import vector_index_build as memory_build
from server.memory.domain.vector_index import MEMORY_INDEX, state_spec
from server.settings import settings
from tests.unit._warm_graphs import every_graph_warm

ORG, NS, MODEL, WIDTH = "acme", "docs", "m", 3072
GIB = 1 << 30
MIB = 1 << 20


class Embedder:
    model_name = MODEL
    dim = WIDTH


class World:
    """The facts the two ops read, and every state row they write, in order."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = {"org": ORG, "namespace": NS}
        # Every slot of the chunk state besides the documents namespace's own `method`
        # and `build` rows, by (namespace, slot); and every slot of each other state
        # table (memory's and each other class's), by table, then (namespace, slot).
        self.slots: dict[tuple[str, str], str] = {}
        self.tables: dict[str, dict[tuple[str, str], str]] = {}
        # The (namespace, slot) of each documents `method` row the upgrade wrote, and the
        # namespaces the discovery's row lists past the graph minimum and waiting for
        # their back-fill.
        self.upgraded: set[tuple[str, str]] = set()
        self.waiting: set[str] = set()
        # (state table, namespace, slot, value, detail, actor), in the order written.
        self.written: list[tuple[str, str, str, str, dict[str, Any], str]] = []
        self.chunks = 300_000
        # Of them, those past their expiry that no TTL merge removed yet: no index holds
        # them, and the coded copy does.
        self.expired = 0
        self.written_7d = 0
        # The rows the memory namespace's graph would hold: a value and a key row a head.
        self.memory_rows = 0
        # The rows each other class's graph of the namespace would hold, by class.
        self.class_rows: dict[str, int] = {}
        self.present: frozenset[str] | Exception = frozenset({"documents"})
        # The caller administers the namespace (None: a refusal that could not be
        # verified), and holds the platform admin role.
        self.admin: bool | None = True
        self.platform = False
        self.fleet = True
        # The newest migration every live process runs; None for every one.
        self.fleet_runs: int | None = None
        self.version: str | Exception = "26.11.2.1"
        self.ttl_days = 0  # the days after its chunk's time an index row expires
        self.ttl_grace_s = 8 * 3600  # how long a row stays past it for a TTL merge
        self.weight: budget.Weight | Exception = budget.Weight(100 * GIB, 0, 0, 0)
        self.table_parts = 40
        self.parts = {
            "parts": 0,
            "n": 0,
            "estimate": 0,
            "disk_bytes": 0,
            "part_rows": [],
            "partitions": 0,
        }
        # The rows of the documents namespace in the staging table.
        self.staged = 0
        # The rows `index_state.read_slots` reads: the generation, maintenance, table
        # and copy rows of the documents namespace.
        self.generation: list[dict[str, Any]] = []
        # The oldest generation of centroids the namespace stores (0 for none).
        self.oldest = 0

    def indexed(self, build: str = vi.READY, *, age_s: float = 20, **detail: Any) -> vi.IndexState:
        """The namespace's method is `hnsw`, with a build row of the newest reset, the
        model and the width; the process's caches hold that state."""
        held = {"reset": 7, "model": MODEL, "width": WIDTH, "estimate": 2560, **detail}
        self.row.update(
            method=vi.HNSW,
            method_age_ms=3_600_000,
            reset=7,
            reset_pending=0,
            build=build,
            build_age_ms=int(age_s * 1000),
            build_detail=json.dumps(held),
        )
        state = vi.index_state(self.row)
        now = time.monotonic()
        index_state._cache[(DOCUMENT_INDEX, ORG)] = (
            math.inf,
            index_state._State([], frozenset({NS}), WIDTH),
        )
        index_state._fleet[DOCUMENT_INDEX] = (now, instances.Below(10**12, 10**12, None))
        index_state._verified[(DOCUMENT_INDEX, ORG)] = index_state.Verified(
            {NS: state}, 10**12, 10**12, now
        )
        return state

    def of(self, spec: vi.IndexSpec) -> dict[tuple[str, str], str]:
        """The slots of a state table other than the chunk state."""
        return self.tables.setdefault(spec.state_table, {})

    @property
    def memory_slots(self) -> dict[tuple[str, str], str]:
        return self.of(MEMORY_INDEX)

    def slots_of(self, cls: VectorClass) -> dict[tuple[str, str], str]:
        """The slots of the state table that holds the class's (`state_spec`): the chunk
        state's for documents, besides the namespace's own `method` and `build` rows."""
        spec = state_spec(cls)
        return self.slots if spec == DOCUMENT_INDEX else self.of(spec)

    def values(self, spec: vi.IndexSpec) -> dict[tuple[str, str], str]:
        if spec != DOCUMENT_INDEX:
            return dict(self.of(spec))
        build = vi.slot_value(
            {"value": self.row.get("build"), "detail": self.row.get("build_detail")}
        )
        own = {(NS, vi.METHOD): self.row.get("method") or "", (NS, vi.BUILD): build}
        return {**self.slots, **{k: v for k, v in own.items() if v}}

    def serving_graphs(self, spec: vi.IndexSpec) -> list[tuple[str, str]]:
        """The documents namespace's `build` slot while its build keeps the graph it
        replaces serving."""
        row = {
            "slot": vi.BUILD,
            "value": self.row.get("build"),
            "detail": self.row.get("build_detail"),
        }
        return [(NS, vi.BUILD)] if spec == DOCUMENT_INDEX and vi.keeps_old_graph(row) else []

    def moves(self, spec: vi.IndexSpec) -> dict[tuple[str, str], vi.Move]:
        """The documents namespace's `build` slot while it holds a move whose check has
        not passed (`domain.row_move`)."""
        row = {
            "slot": vi.BUILD,
            "value": self.row.get("build"),
            "detail": self.row.get("build_detail"),
        }
        move = vi.row_move(row)
        if spec != DOCUMENT_INDEX or move is None or row["value"] not in vi.MOVE_HOLDING:
            return {}
        return {(NS, vi.BUILD): move}

    def wrote(self) -> list[tuple[str, str, str]]:
        """(namespace, slot, value) of each row written, in order."""
        return [(ns, slot, value) for _, ns, slot, value, _, _ in self.written]

    def _record(
        self, spec: vi.IndexSpec, ns: str, slot: str, value: str, detail: str, actor: str
    ) -> None:
        self.written.append((spec.state_table, ns, slot, value, json.loads(detail or "{}"), actor))
        if spec != DOCUMENT_INDEX:
            self.of(spec)[(ns, slot)] = value
            return
        self.upgraded.discard((ns, slot))
        if ns == NS and slot == vi.METHOD:
            self.row["method"] = value
        elif ns == NS and slot == vi.BUILD:
            self.row.update(build=value, build_detail=detail)
        else:
            if ns == NS and slot == vi.RESET:
                self.row["reset"] = int(self.row.get("reset") or 0) + 1
            self.slots[(ns, slot)] = value


async def _value(of: Any) -> Any:
    if isinstance(of, Exception):
        raise of
    return of


def install(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    every_graph_warm(monkeypatch)

    async def build_state(spec: vi.IndexSpec, org: str, namespace: str, **_: Any) -> vi.IndexState:
        return vi.index_state(w.row if namespace == NS else {"org": org, "namespace": namespace})

    async def slot_values(spec: vi.IndexSpec, org: str, **_: Any) -> index_state.SlotValues:
        if spec != DOCUMENT_INDEX:
            return index_state.SlotValues(w.values(spec))
        asked = vi.index_state(w.row).asks_graph()
        return index_state.SlotValues(
            w.values(spec),
            w.serving_graphs(spec),
            w.upgraded,
            w.moves(spec),
            graphs={NS} if asked else (),
            waiting=w.waiting,
        )

    async def namespace_slots(spec: vi.IndexSpec, org: str, namespace: str) -> dict[str, str]:
        return {slot: v for (ns, slot), v in w.values(spec).items() if ns == namespace}

    async def write_method(
        spec: vi.IndexSpec, org: str, ns: str, value: str, *, actor: str, **_: Any
    ) -> None:
        w._record(spec, ns, vi.METHOD, value, "{}", actor)

    async def write_build(
        spec: vi.IndexSpec, org: str, ns: str, value: str, *, detail: str, actor: str, **_: Any
    ) -> None:
        w._record(spec, ns, vi.BUILD, value, detail, actor)

    async def write_reset(
        spec: vi.IndexSpec, org: str, namespaces: Any, *, detail: str, actor: str, **_: Any
    ) -> None:
        for ns in namespaces:
            w._record(spec, ns, vi.RESET, "", detail, actor)

    async def write_slot(
        spec: vi.IndexSpec,
        org: str,
        ns: str,
        slot: str,
        value: str,
        *,
        detail: str,
        actor: str,
        **_: Any,
    ) -> None:
        w._record(spec, ns, slot, value, detail, actor)

    async def fleet_at(ch: Any, migration: int) -> bool:
        return w.fleet and (w.fleet_runs is None or migration <= w.fleet_runs)

    async def graph_rows(org: str, namespace: str) -> int:
        return w.memory_rows

    async def class_graph_rows(cls: str, org: str, namespace: str) -> int:
        return w.class_rows.get(cls, 0)

    async def index_ttl_days(table: str, scopes: Any) -> dict[tuple[str, str], int]:
        assert table == DOCUMENT_INDEX.index_table
        return dict.fromkeys(scopes, w.ttl_days)

    async def declared_width(spec: vi.IndexSpec, **_: Any) -> int:
        return WIDTH

    async def read_slots(spec: vi.IndexSpec, slots: Any, **_: Any) -> list[dict[str, Any]]:
        return [r for r in w.generation if r["slot"] in slots]

    async def generation_span(org: str, namespace: str, cls: str, scope: str) -> tuple[int, int]:
        return w.oldest, w.oldest

    async def live_chunks(org: str, namespace: str, *, days: int = 0, **_: Any) -> int:
        assert days in (0, w.ttl_days)
        return w.chunks - w.expired if days else w.chunks

    async def read_ttl_grace_s(table: str) -> int:
        assert table == DOCUMENT_INDEX.index_table and w.ttl_days
        return w.ttl_grace_s

    async def written_7d(org: str, namespace: str, **_: Any) -> int:
        return w.written_7d

    async def classes_present(org: str, ns: str, **_: Any) -> Any:
        return await _value(w.present)

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return w.admin

    async def weigh(org: str, ns: str, own_table: str, **_: Any) -> budget.Weight:
        return await _value(w.weight)

    async def parts_used(table: str, **_: Any) -> int:
        return w.table_parts

    monkeypatch.setattr(index_state, "build_state", build_state)
    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(index_state, "fresh_slot_values", slot_values)
    monkeypatch.setattr(index_state, "namespace_slots", namespace_slots)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(index_state, "write_method", write_method)
    monkeypatch.setattr(index_state, "write_build", write_build)
    monkeypatch.setattr(index_state, "write_slot", write_slot)
    monkeypatch.setattr(index_state, "write_reset", write_reset)
    monkeypatch.setattr(index_state, "declared_width", declared_width)
    monkeypatch.setattr(vector_centroids, "generation_span", generation_span)
    monkeypatch.setattr(repo, "live_chunks", live_chunks)
    monkeypatch.setattr(repo, "written_7d", written_7d)
    monkeypatch.setattr(memory_build, "graph_rows", graph_rows)
    monkeypatch.setattr(class_index_build, "graph_rows", class_graph_rows)
    monkeypatch.setattr(repo, "parts", lambda *a, **k: _value(w.parts))
    monkeypatch.setattr(repo, "staged_rows", lambda *a, **k: _value(w.staged))
    monkeypatch.setattr(preflight, "oldest_replica_version", lambda ch: _value(w.version))
    monkeypatch.setattr(methods, "classes_present", classes_present)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(budget, "weigh", weigh)
    monkeypatch.setattr(budget, "parts_used", parts_used)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    monkeypatch.setattr(option, "fleet_at", fleet_at)
    monkeypatch.setattr(option, "read_ttl_grace_s", read_ttl_grace_s)
    monkeypatch.setattr(option, "_platform", lambda: w.platform)
    monkeypatch.setattr(option.retention_stamp, "index_ttl_days", index_ttl_days)
    monkeypatch.setattr(option, "get_embedder", lambda: Embedder())
    monkeypatch.setattr(option, "get_client", lambda: object())
    monkeypatch.setattr(option, "writer_actor", lambda: "user:ada")
    vector_index_read.reset_skips()
    return w
