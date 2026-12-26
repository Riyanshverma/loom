"""The build of a namespace's document vector index (`knowledge_vector_index`): what a
pass decides from the state rows, through a client that keeps the state, the chunks and
the index of its namespaces and records every statement; and the statements whose
rule lives in SQL, run on clickhouse-local against the tables as schemas/schema.sql has
them.

A defect these fail on: a stamp written for an index a newer reset replaced, a
partition dropped while a fill statement can still commit or while a search may still
read the index under the state it holds, a walk that goes on after an
erasure's reset, an index called ready before a catch-up walk copied nothing, a part
without a graph counted as if it had one, a duplicate key, a graph past the memory
budget or its org's share or a recall under the floor called ready, an index vouched for after
a process below the migration was live, a stale stamp renewed without a catch-up or
sent through the build's checks again, a build called ready in the room of an index
that is catching up, a held build written `building` by a pass with no budget for
its check, more builds in flight than their bounds or a queued build passed by a
newer one, an observed growth outside the band of the model kept, a walk whose row counts a copied row read as one that copied nothing after
a pass ended in the middle of it, a missing chunk the audit does not copy or
count, dead rows left past their bound or past the last address that holds a chunk, a
count that reads the whole partition in one statement, a recall check that starts at
its first vector in every pass, one that goes on with another sample than the one it
began with or calls an index ready from a part of one, an exact scan that names a key
twice, a pass that may outlast a stamp's freshness, a stale
index that takes its turn before the fresh ones, a statement the client drops at its
class deadline, a stamp or a drop by a pass that was stopped, a stored vector read
into the process, a retired version or the vector's own chunk among the keys the
recall check compares, chunks of one vector that fail a sound graph, a partition kept
after the method is turned off or its namespace has no method row, a row deleted or a
merge asked for on the index table, a pass that reads more than the state, once an
hour, the index table's partitions and the upkeep's own rows when no namespace has an
index, and, with the index turned off for the deployment, an index that is still built
or vouched for, a partition dropped while a search may still read it, and index rows a
late writer left that stay in the table. Of the staged build: a killed graph mutation
sent again, a finished one ClickHouse no longer lists read as killed, a mutation that
ended between the build's reads sent again, an old graph served past an audit period
from the build's start or by figures its parts left behind, and a ready index left
without its stamp behind the fleet gate. Of the moves to a scan or to clusters: a
move's graph dropped before its check passed, or served after a process below the
migration beat past its kept stamp, a move a graph turn wrote over turned off
or taken by an `ivf` build, a memory namespace set to a scan left queued for a check
no pass runs, and the rows of a graph an earlier release's `ivf` build left behind
kept. Of the warm-ups: a graph whose warm-up read
fails on the index itself still called warm on any replica, one whose read met a busy
or unreachable ClickHouse called cold, and search counts read for an index no search
reads. The statements run on a real ClickHouse in
tests/integration/test_vector_index_build.py.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import governance_journal, table_settings
from server.core.ch import statement_timeout_var
from server.core.errors import BackendUnavailableError, OverloadedError
from server.core.governance_journal import GovernanceBypass
from server.core.schema import vector_index_ddl
from server.core.vectors.index import budget, methods, staging, warm
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES
from server.erasure.store import steps_index_vectors
from server.knowledge.app import vector_index_build as build
from server.knowledge.app import vector_method_move
from server.knowledge.domain import vector_index as docs
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.memory.app import class_index_build
from server.memory.app import vector_index_build as memory_build
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.settings import settings
from server.workers import pass_context, registry
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, COPYING_CHUNKS, VECTOR, ddl, run
from tests.unit.clock_fake import ManualClock

S = index_state.sql(DOCUMENT_INDEX)
# The deployment-wide read of the slots the clusters' upkeep reads each pass after the
# `hnsw` turns (`vector_index_build._after_pass`) when a namespace holds a state row: its
# `maintenance` and `generation` rows.
_UPKEEP_SLOTS = index_state.read_slots_sql(DOCUMENT_INDEX.state_table).replace("<of>", "")
_UPKEEP_SLOT_NAMES = {"generation", "maintenance"}
# The times, as ages in seconds, of a ready index whose parts the build moved in twice
# the fake's TTL merge period and an audit period ago (`Pass.ttl_grace_s`).
_MERGED = {vi.STARTED_AT: 34_000, vi.DROPPED_AT: 33_990, vi.READY_AT: 33_000}
# The fills, the reads of missing rows and the counts the build sends: whether a fill or a
# read of missing rows is of the staging table, whether a count's range has no end, and
# whether the namespace's rows expire.
WALKS = {
    (staged, expiring): repo._WALK_READS.of(staged, int(expiring))
    for staged in (False, True)
    for expiring in (False, True)
}
FILLS = {reads.fill: key for key, reads in WALKS.items()}
MISSINGS = {reads.missing: key for key, reads in WALKS.items()}
COUNTS = {sql: key for key, sql in repo._COUNTS.items()}
# The class indexes' state reads a pass makes for the budget: no class has a graph here.
_CLASS_BUILD_STATES = {index_state.sql(spec).build_states for spec in CLASS_INDEXES.values()}
# The staging statements every plane shares, as the document index sends them.
MATERIALIZE = staging.materialize_sql(DOCUMENT_INDEX)
REPLACE = staging.replace_sql(DOCUMENT_INDEX)
STAGED = staging.staged_sql(DOCUMENT_INDEX)
# The warm-up's statements as they read with no cluster set: each replica's part is a
# subquery on the connected server.
WARM = warm.WARM_SQL.replace("{replicas}", f"({repo.WARM_EACH})")
REPLICAS = warm.REPLICAS_SQL.replace("{replicas}", f"({warm._STARTS})")
EVICTED = warm.EVICTED_SQL.replace("{replicas}", f"({warm._MISSES})")
ROOT = Path(__file__).resolve().parents[2]
MODEL, WIDTH = "fake-ngram-4", 4
ORG, NS = "o", "docs"
SCOPE = (ORG, NS)
EPOCH_MS = 1_800_000_000_000  # the age ClickHouse reports for a beat that never was
Key = tuple[str, int, int]


class _Embedder:
    model_name, dim = MODEL, WIDTH


def _doc(n: int, chunks: int = 2) -> list[Key]:
    return [(f"doc://{n:03d}", i, 1) for i in range(chunks)]


class _CH:
    """The state rows, the chunks and the index rows of its namespaces, changed by the
    statements the build issues, each of which it records. Ages are numbers that
    `elapse` moves on, as ClickHouse's clock would."""

    _client = object()

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.times: dict[tuple[str, str], dict[str, int]] = {}
        self.chunks: dict[tuple[str, str], dict[Key, bool]] = {}  # key -> live
        self.index: dict[tuple[str, str], list[Key]] = {}
        # The staging table's rows of each namespace, the partitions whose parts hold
        # their graphs, how many parts a partition holds (None: one), the namespaces
        # whose rows lie in two partitions, as memory's scopes do, and the graphs'
        # mutations by partition.
        self.staging: dict[tuple[str, str], list[Key]] = {}
        self.staged_graphs: set[str] = set()
        self.staging_parts: int | None = None
        self.split: set[tuple[str, str]] = set()
        self.mutations: dict[str, dict[str, Any]] = {}
        # The reason the next graphs' mutation fails an attempt, and how long after its
        # creation it last failed one: by default past the bound, a failure for good.
        self.mutation_failure = ""
        self.failing_s = vi.MATERIALIZE_FAIL_SECONDS
        self.mutation_runs = False  # the next graphs' mutation stays under way
        self.clock_reads: list[str] = []  # ClickHouse's clock, as each read returned it
        self.audits: list[tuple[str, tuple[str, str], dict[str, Any]]] = []
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
        self.builds: list[tuple[str, dict[str, Any], list[str]]] = []
        self.below: tuple[int, bool] | Exception = (EPOCH_MS, False)
        self.below_staging = False  # a process below the staging tables' migration is live
        # A process below the migration from which index rows carry their chunk's time.
        self.below_stamped = False
        # A process below the migration from which a graph of the class default is built
        # is live, and the age of the newest beat of one, a stopped one included, where
        # it is newer than `below`'s.
        self.below_default = False
        self.default_beat_ms: int | None = None
        # The days after `created_at` the namespace's rows expire (0: never), the index
        # table's TTL merge period, and the keys of chunks and index rows past both.
        self.days = 0
        self.ttl_timeout = 14_400
        self.overdue: set[Key] = set()
        self.width = WIDTH
        self.cache_bytes = 5 << 30
        # Each namespace's graph bytes: the rows of its one part, which the fake's model
        # (`_install`) counts at a byte a row. A namespace without one counts its rows.
        self.graph_bytes: dict[tuple[str, str], int] = {}
        # The vector index cache's bytes on its one replica, and what a load probe adds.
        self.cache_used = 0
        self.load_growth = 0
        # The memory index's state rows, whose graphs share the budget.
        self.memory_states: list[dict[str, Any]] = []
        self.estimate: int | None = None  # None: no part holds a graph
        self.blind_index = False  # the candidate statement finds nothing
        self.twice = False  # the next fill inserts every row twice
        self.after_fill: Any = None  # called after each fill statement
        self.after_search: Any = None  # called after each read of a vector's nearest keys
        # Called inside each read of a partition's graph mutations and parts, between
        # the two: ClickHouse runs the mutations' scalar subquery first.
        self.after_mutations: Any = None
        self.after_warm: Any = None  # called after each warm-up read
        # The client's deadline scope when each statement last arrived; 0.0 with none.
        self.scoped: dict[str, float] = {}
        # The replicas and their starts, by ClickHouse's clock (`now_s`), or the error
        # their read raises; the replicas a warm-up reaches (None: every one), or the
        # error it raises; the replicas whose searches missed the cache; and the
        # searches of each namespace in the last hour.
        self.now_s = 1_000.0
        self.replica_starts: list[dict[str, Any]] | Exception = [{"replica": "ch-1", "started": 0}]
        self.warm_reaches: list[str] | Exception | None = None
        self.evicted: list[str] = []
        self.searches: dict[tuple[str, str], int] = {}

    # -- what a test sets up --
    def method(self, value: str, *, age_s: float = 3600, scope: tuple[str, str] = SCOPE) -> None:
        row = self._row(scope)
        row.update(method=value, method_age_ms=int(age_s * 1000))

    def reset(self, version: int, *, pending: bool = False) -> None:
        self._row(SCOPE).update(reset=version, reset_pending=int(pending))

    def ready(self, *, age_s: float = 30, scope: tuple[str, str] = SCOPE, **detail: Any) -> None:
        """A ready index of every live chunk, of this model and width, built and
        audited ten minutes ago and vouched for `age_s` ago. A time in `detail` is
        its age in seconds."""
        self.index[scope] = [k for k, live in self.chunks.get(scope, {}).items() if live]
        times = {vi.STARTED_AT: 700, vi.DROPPED_AT: 690, vi.READY_AT: 600, vi.AUDITED_AT: 600}
        named = {"reset": 0, "model": MODEL, "width": WIDTH, **times, **detail}
        self.times[scope] = {k: int(named.pop(k) * 1000) for k in list(named) if k in vi.ROW_TIMES}
        self._row(scope).update(
            build=vi.READY, build_detail=json.dumps(named), build_age_ms=int(age_s * 1000)
        )

    def begun(self, *, scope: tuple[str, str] = SCOPE) -> None:
        """A build a pass began long enough ago for its drop: the `building` row that
        pass wrote, and no search left that reads the index under an older state."""
        named = {"reset": 0, "model": MODEL, "width": WIDTH, "phase": vi.PHASE_DROP}
        named |= {vi.STAGING: True, vi.SERVING: vi.BRUTE_FORCE}
        age_ms = int(vi.SEARCH_HOLD_SECONDS * 1000)
        self.times[scope] = {vi.STARTED_AT: age_ms}
        self._row(scope).update(
            build=vi.BUILDING, build_detail=json.dumps(named), build_age_ms=age_ms
        )

    def settling(self, *, scope: tuple[str, str] = SCOPE) -> None:
        """A build that filled the staging table with every live chunk, whose parts
        hold their graphs: it waits for its checks. Its figure is the one its merge
        phase recorded, which the checks model again."""
        keys = [k for k, live in self.chunks.get(scope, {}).items() if live]
        self.staging[scope] = keys
        self.staged_graphs.update(self.pids(scope))
        named = {"reset": 0, "model": MODEL, "width": WIDTH, vi.STAGING: True}
        named |= {vi.SERVING: vi.BRUTE_FORCE, "rows": len(keys)}
        named |= {"graph_bytes": self.graph_bytes.get(scope, len(keys)), "loaded_by": "block"}
        self.times[scope] = {vi.STARTED_AT: 700_000, vi.DROPPED_AT: 690_000}
        self._row(scope).update(
            build=vi.BUILDING,
            build_detail=json.dumps({**named, "phase": vi.PHASE_VERIFY}),
            build_age_ms=30_000,
        )

    def swapped(self, *, scope: tuple[str, str] = SCOPE) -> None:
        """A build whose checked parts the staging table moved into the index table,
        which holds every live chunk, two minutes ago: its catch-up walk is due."""
        keys = [k for k, live in self.chunks.get(scope, {}).items() if live]
        self.index[scope] = keys
        named = {"reset": 0, "model": MODEL, "width": WIDTH, vi.STAGING: True}
        named |= {vi.SERVING: vi.BRUTE_FORCE, "checked_recall": 1.0}
        named |= {"phase": vi.PHASE_CATCH_UP, "cursor": "", "walk_from": 0}
        self.times[scope] = {vi.STARTED_AT: 700_000, vi.DROPPED_AT: 120_000}
        self._row(scope).update(
            build=vi.BUILDING, build_detail=json.dumps(named), build_age_ms=120_000
        )

    def audit_due(self) -> None:
        self.times[SCOPE][vi.AUDITED_AT] = vi.AUDIT_SECONDS * 1000

    def add(self, *docs: int, live: bool = True, scope: tuple[str, str] = SCOPE) -> None:
        for n in docs:
            self.chunks.setdefault(scope, {}).update(dict.fromkeys(_doc(n), live))

    def elapse(self, seconds: float) -> None:
        self.now_s += seconds
        ms = int(seconds * 1000)
        for row in self.rows.values():
            row["method_age_ms"] += ms
            row["build_age_ms"] += ms
        for times in self.times.values():
            for key in times:
                times[key] += ms

    # -- what a test reads --
    def state(self, scope: tuple[str, str] = SCOPE) -> vi.IndexState:
        return vi.index_state(self._shown(scope))

    def written(self) -> list[str]:
        """The value of each `build` row written, in order."""
        return [value for value, _, _ in self.builds]

    def statements(self, text: str) -> list[dict[str, Any]]:
        return [params for _, sql, params, _ in self.calls if text in sql]

    # -- the statements --
    @staticmethod
    def pid(scope: tuple[str, ...]) -> str:
        """A partition's id, as ClickHouse derives it from the partition key: the same
        in the index table and the staging table."""
        return hashlib.md5("/".join(scope).encode()).hexdigest()[:12]

    def pids(self, scope: tuple[str, str]) -> list[str]:
        """The partitions the namespace's rows lie in: one, or two for a split one."""
        own = self.pid(scope)
        return sorted([own, self.pid((*scope, "split"))]) if scope in self.split else [own]

    def _scope_of(self, pid: str) -> tuple[str, str]:
        known = {*self.index, *self.staging, *self.chunks, *self.rows}
        return next(s for s in known if pid in self.pids(s))

    def _row(self, scope: tuple[str, str]) -> dict[str, Any]:
        blank = {"method": "", "method_age_ms": 0, "reset": 0, "reset_pending": 0}
        blank.update(build="", build_detail="", build_age_ms=0)
        return self.rows.setdefault(scope, {"org": scope[0], "namespace": scope[1], **blank})

    def _shown(self, scope: tuple[str, str]) -> dict[str, Any]:
        """The row as the state read gives it: each time's age beside the detail, which
        holds the time itself, as ClickHouse stamped it."""
        row = dict(self.rows[scope])
        times = self.times.get(scope, {})
        for key, age in times.items():
            row[f"{key}_age_ms"] = age
        detail = json.loads(row["build_detail"] or "{}") if row["build_detail"] else {}
        if times and isinstance(detail, dict):
            stamped = {key: f"2027-01-01 00:00:00.{age % 1000:03d}" for key, age in times.items()}
            row["build_detail"] = json.dumps({**detail, **stamped})
        return row

    def _lacking(
        self, scope: tuple[str, str], p: dict[str, Any], staging: bool, expiring: bool
    ) -> list[Key]:
        """The live chunks of the range with no row in the table; of a namespace whose
        rows expire, those not past their expiry."""
        assert expiring == bool(self.days) and p.get("days", 0) == self.days
        have = set((self.staging if staging else self.index).get(scope, []))
        return [
            key
            for key, live in sorted(self.chunks.get(scope, {}).items())
            if live
            and p["after"] < key[0] <= p["upto"]
            and key not in have
            and not (expiring and key in self.overdue)
        ]

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        p = dict(params or {})
        self.calls.append(("read", sql, p, dict(kw.get("settings") or {})))
        self.scoped[sql] = statement_timeout_var.get()
        scope = (p.get("org", ""), p.get("ns", ""))
        if sql == S.build_states:
            return [self._shown(s) for s in sorted(self.rows)]
        if sql == index_state.sql(MEMORY_INDEX).build_states:
            return list(self.memory_states)
        if sql in _CLASS_BUILD_STATES:
            return []
        if sql == index_state.sql(MEMORY_CHUNK_INDEX).build_states:
            return []  # the memory chunk index holds no build here
        if sql == S.build_state:
            return [self._shown(scope)] if scope in self.rows else []
        if sql == repo.INDEXED_NAMED:
            return [
                {
                    "org": o,
                    "namespace": n,
                    "named": int(bool(self.rows.get((o, n), {}).get("method"))),
                }
                for (o, n), keys in sorted(self.index.items())
                if keys
            ]
        if sql == STAGED:
            return [
                {"org": o, "namespace": n} for (o, n), keys in sorted(self.staging.items()) if keys
            ]
        if sql == staging.STAGING_PARTS:
            assert p["table"] == DOCUMENT_INDEX.staging_name
            out = []
            for pid in p["ids"]:
                scope = self._scope_of(pid)
                # A split namespace holds one row in its second partition, and the
                # graph of that row takes a byte.
                held = len(self.staging.get(scope, []))
                figure = self.graph_bytes.get(scope, held)
                second = int(scope in self.split)
                if pid == self.pids(scope)[0]:
                    rows, figure = held - second, figure - second
                else:
                    rows = figure = 1
                parts = self.staging_parts or 1
                graphs = parts if pid in self.staged_graphs else 0
                out.append({"partition_id": pid, "parts": parts, "n": rows})
                out[-1] |= {"graphs": graphs, "part_rows": [figure]}
            return out
        if "_partition_id" in sql:  # the erasure step's read, and the parts read's
            table = self.staging if "chunk_vectors_staging" in sql else self.index
            names = p["ns"] if isinstance(p.get("ns"), list) else [p.get("ns", "")]
            return [
                {"partition_id": pid, "n": len(table[s])}
                for s in sorted(table)
                if s[0] == p.get("org") and s[1] in names and table[s]
                for pid in self.pids(s)
            ]
        if sql in COUNTS:
            tail, expiring = COUNTS[sql]
            assert ("upto" in p) == (not tail)
            assert (p.get("days"), p.get("grace")) == (
                (self.days, 2 * self.ttl_timeout) if expiring else (None, None)
            )
            keys = [
                k
                for k in self.index.get(scope, [])
                if p["after"] < k[0] and ("upto" not in p or k[0] <= p["upto"])
            ]
            live = {k for k, alive in self.chunks.get(scope, {}).items() if alive}
            # A row past its expiry is no dead row: a TTL merge or the build removes it.
            expired = [k for k in keys if expiring and k in self.overdue]
            dead = sum(k not in live and k not in expired for k in keys)
            n = {"n": len(keys), "keys": len(set(keys))}
            return [n | {"dead": dead, "expired": len(expired)}]
        if sql == repo.SAMPLE_STAGING:
            # A row per staging row, as the statement returns: a key held twice, twice.
            keys = sorted(self.staging.get(scope, []))[: p["n"]]
            return [{"source_uri": u, "chunk_idx": i, "doc_version": v} for u, i, v in keys]
        if sql == REPLICAS:
            if isinstance(self.replica_starts, Exception):
                raise self.replica_starts
            return list(self.replica_starts)
        if sql == EVICTED:
            assert p["table"] == DOCUMENT_INDEX.index_table and p["s"] == engine.EVICTED_SECONDS
            return [{"replica": r} for r in self.evicted]
        if sql == warm.READ_SHARE_SQL:
            return [
                {"org": o, "namespace": n, "n": count}
                for (o, n), count in sorted(self.searches.items())
                if o in p["orgs"]
            ]
        if sql == WARM:
            # One candidate read on each replica the read reaches, each answering at
            # its own clock's time.
            assert p["idx"] == [p["ns"]]
            own = (p["of_uri"], p["of_idx"], p["of_v"])
            assert own in self.index.get(scope, []), "the reference vector is a stored one"
            if isinstance(self.warm_reaches, Exception):
                raise self.warm_reaches
            starts = [] if isinstance(self.replica_starts, Exception) else self.replica_starts
            reached = self.warm_reaches
            if reached is None:
                reached = [str(r["replica"]) for r in starts]
            if self.after_warm:
                self.after_warm()
            return [{"replica": r, "at": self.now_s} for r in reached]
        if sql == repo.NEAREST_KEYS_STAGING:
            assert p["idx"] == [p["ns"]]
            own = (p["of_uri"], p["of_idx"], p["of_v"])
            table = self.staging
            assert own in table.get(scope, []), "the reference vector is a stored one"
            keys = [] if self.blind_index else sorted(table.get(scope, []))
            live = self.chunks.get(scope, {})
            rows = [
                {"source_uri": k[0], "chunk_idx": k[1], "doc_version": k[2]}
                | {"retired": int(not live.get(k, False))}
                for k in keys[: p["c"]]
            ]
            # What the statement keeps of its candidates: the live keys, each once,
            # without the vector's own chunk, up to `k` of them.
            kept = dict.fromkeys(
                (r["source_uri"], r["chunk_idx"], r["doc_version"])
                for r in rows
                if not r["retired"]
            )
            if self.after_search:
                self.after_search()
            return [self._neighbour(scope, k) for k in [k for k in kept if k != own][: p["k"]]]
        if sql in (budget.CACHE_BYTES, budget.CACHE_BYTES_ALL_REPLICAS):
            return [{"replica": "ch-1", "bytes": self.cache_used}]
        if sql == _UPKEEP_SLOTS and "maintenance" in p["slots"]:
            assert set(p["slots"]) <= _UPKEEP_SLOT_NAMES
            return []  # the clusters' upkeep: an `hnsw` build holds none of its slots
        if sql == repo.LOAD_PROBE_STAGING:
            own = (p["of_uri"], p["of_idx"], p["of_v"])
            staged = self.staging.get(scope, [])
            assert own in staged, "the reference vector is a stored one"
            self.cache_used += self.load_growth
            return [{"replica": "ch-1", "n": min(p["c"], len(staged))}]
        if sql == repo.EXACT_NEIGHBOURS_STAGING:
            # The live chunks the staging table holds a row of.
            own = (p["of_uri"], p["of_idx"], p["of_v"])
            staged = set(self.staging.get(scope, []))
            live = sorted(k for k, alive in self.chunks.get(scope, {}).items() if alive)
            live = [k for k in live if k in staged]
            return [self._neighbour(scope, k) for k in [k for k in live if k != own][: p["k"]]]
        raise AssertionError(f"a read the build should not issue: {sql}")

    def _neighbour(self, scope: tuple[str, str], key: tuple[str, int, int]) -> dict[str, Any]:
        """A key with its distance from a sampled vector: the farther along the keys,
        the farther, and the same in the candidates and in the exact scan."""
        held = {*self.index.get(scope, []), *self.staging.get(scope, [])}
        keys = sorted({*held, *self.chunks.get(scope, {})})
        u, i, v = key
        distance = keys.index(key) / 1000
        return {"source_uri": u, "chunk_idx": i, "doc_version": v, "distance": distance}

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        p = dict(params or {})
        self.calls.append(("read", sql, p, {}))
        self.scoped[sql] = statement_timeout_var.get()
        scope = (p.get("org", ""), p.get("ns", ""))
        if "FROM loom.instances" in sql:
            if isinstance(self.below, Exception):
                raise self.below
            # Each flag is a live process just below its migration, so below every later
            # one too; the read keeps those below `later`.
            age_ms, live = self.below
            versions = (
                (DOCUMENT_INDEX.migration, live),
                (DOCUMENT_INDEX.staging_migration, self.below_staging),
                (DOCUMENT_INDEX.stamped_migration, self.below_stamped),
                (vi.DEFAULT_GRAPH_MIGRATION, self.below_default),
            )
            lowest = min((m - 1 for m, on in versions if on and m <= p["later"]), default=None)
            later = age_ms if self.default_beat_ms is None else min(age_ms, self.default_beat_ms)
            return {"newest_age_ms": age_ms, "later_age_ms": later, "lowest_live": lowest}
        if sql == table_settings.ENGINE_SQL:
            assert p == table_settings.engine_params(DOCUMENT_INDEX.index_table)
            engine_full = f"MergeTree SETTINGS merge_with_ttl_timeout = {self.ttl_timeout}"
            return {"engine_full": engine_full}
        if sql == vector_index_ddl.DECLARED:
            return {"type_full": vector_index_ddl.index_type(self.width)} if self.width else None
        if sql == staging.CLOCK:
            self.clock_reads.append(f"2027-01-02 00:00:00.{len(self.clock_reads) % 1000:03d}")
            return {"now": self.clock_reads[-1]}
        if sql == S.fill_wait:
            limit = vi.FILL_TIME_LIMIT_SECONDS * 1000
            started = self.times.get((p["org"], p["ns"][0]), {}).get(vi.FILL_STARTED_AT)
            return {"wait_ms": 0 if started is None else max(0, limit - started)}
        if sql == repo.BATCH_END:
            uris = sorted(k[0] for k in self.chunks.get(scope, {}) if k[0] > p["after"])
            return {"upto": uris[: p["n"]][-1] if uris else "", "n": len(uris[: p["n"]])}
        if sql in MISSINGS:
            staged, expiring = MISSINGS[sql]
            return {"n": len(self._lacking(scope, p, staged, expiring))}
        if sql == staging.MATERIALIZE_STATE:
            # The reason of a failed attempt counts once it was made `persist` seconds
            # or more after its mutation was created.
            assert p["table"] == "chunk_vectors_staging" and p["since"]
            assert p["persist"] == vi.MATERIALIZE_FAIL_SECONDS
            held = dict(self.mutations.get(p["pid"], {"ids": [], "done": 0, "failure": ""}))
            failure = held["failure"] if held.get("failing_s", 0) >= p["persist"] else ""
            if self.after_mutations:
                self.after_mutations()
            lacking = p["pid"] not in self.staged_graphs
            return {**held, "killed": held.get("killed", 0), "failure": failure, "lacking": lacking}
        if sql == repo.PARTS:
            scopes = [self._scope_of(i) for i in p["ids"]]
            held = sum(len(self.index[s]) for s in scopes)
            estimate = held if self.estimate is None else self.estimate
            part_rows = [self.graph_bytes.get(s, len(self.index[s])) for s in scopes]
            return {
                "parts": 1,
                "n": held,
                "estimate": estimate,
                "part_rows": part_rows,
                "disk_bytes": 0,
            }
        if sql == budget.INDEX_CACHE:
            return {"bytes": self.cache_bytes}
        if sql == repo.HELD_KEYS_STAGING:
            return {"n": len(set(p["keys"]) & set(self.staging.get(scope, [])))}
        if sql in (repo.SAMPLE_ONE, repo.SAMPLE_ONE_STAGING):
            table = self.staging if sql == repo.SAMPLE_ONE_STAGING else self.index
            keys = sorted(table.get(scope, []))[:1]
            return (
                {"source_uri": keys[0][0], "chunk_idx": keys[0][1], "doc_version": keys[0][2]}
                if keys
                else None
            )
        raise AssertionError(f"a read the build should not issue: {sql}")

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        p = dict(params or {})
        self.calls.append(("execute", sql, p, dict(settings or {})))
        self.scoped[sql] = statement_timeout_var.get()
        scope = (p.get("org", ""), p.get("ns", ""))
        if sql == S.write_build:
            times = self.times.get(scope, {})
            kept = {k: times[k] for k in p["keep"] if k in times}
            self.times[scope] = {**kept, **dict.fromkeys(p["stamp"], 0)}
            self._row(scope).update(build=p["value"], build_detail=p["detail"], build_age_ms=0)
            self.builds.append((p["value"], json.loads(p["detail"]), list(p["stamp"])))
        elif sql in FILLS:
            staging, expiring = FILLS[sql]
            rows = self._lacking(scope, p, staging, expiring)[: p["rows"]]
            table = self.staging if staging else self.index
            table.setdefault(scope, []).extend(rows * (2 if self.twice else 1))
            self.twice = False
            if self.after_fill:
                self.after_fill()
        elif sql == MATERIALIZE:
            assert settings == {"mutations_sync": 0}
            failure, runs = self.mutation_failure, self.mutation_runs
            self.mutation_failure, self.mutation_runs = "", False
            done = not failure and not runs
            # The partition's mutations since the build began: the earlier ones are done.
            ids = [*self.mutations.get(p["pid"], {}).get("ids", ()), f"m{len(self.calls)}"]
            self.mutations[p["pid"]] = {"ids": ids, "done": int(done), "failure": failure}
            if failure:
                self.mutations[p["pid"]]["failing_s"] = self.failing_s
            if done:
                self.staged_graphs.add(p["pid"])
        elif sql == REPLACE:
            scope = self._scope_of(p["pid"])
            self.index[scope] = list(self.staging.get(scope, []))
        elif sql == steps_index_vectors.DROP_PARTITION:
            self.index[self._scope_of(p["partition_id"])] = []
        elif sql == steps_index_vectors.STAGING_DROP_PARTITION:
            self.staging[self._scope_of(p["partition_id"])] = []
            self.staged_graphs.discard(p["partition_id"])
        else:
            raise AssertionError(f"a statement the build should not issue: {sql}")


def _install(monkeypatch: pytest.MonkeyPatch, client: _CH) -> _CH:
    """`client` as the build's ClickHouse, with the hooks that reach it."""
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(engine, "get_client", lambda: client)
    monkeypatch.setattr(build, "get_embedder", lambda: _Embedder())

    async def delete_build_row(org: str, namespace: str) -> None:
        client.calls.append(("delete", "build row", {"org": org, "ns": namespace}, {}))
        client.rows.pop((org, namespace), None)

    async def audit(event: str, *, org: str, namespace: str, actor: str, subject: Any) -> None:
        assert actor == DOCUMENT_INDEX.actor
        client.audits.append((event, (org, namespace), dict(subject)))

    async def expiry_days(table: str, scopes: Any) -> dict[tuple[str, str], int]:
        assert table == DOCUMENT_INDEX.index_table
        return dict.fromkeys(scopes, client.days)

    hooks = replace(
        build.HOOKS, delete_build_row=delete_build_row, audit=audit, expiry_days=expiry_days
    )
    # The check of a move to a scan or to clusters audits through the audit log itself.
    monkeypatch.setattr(vector_method_move.audit, "emit", audit)
    monkeypatch.setattr(build, "DOCUMENTS", replace(build.DOCUMENTS, hooks=hooks))
    # The fake's model: a part's graph takes a byte a row, so a test sets a graph's
    # loaded bytes as its part's rows. tests/unit/test_vector_budget.py checks the model.
    monkeypatch.setattr(budget, "graph_model_bytes", lambda part_rows, dim: sum(part_rows))
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    monkeypatch.setattr(settings, "ch_cluster", "")
    budget.reset_levels()
    warm.reset()
    return client


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    return _install(monkeypatch, _CH())


def _batch(monkeypatch: pytest.MonkeyPatch, rows: int) -> None:
    """Fill statements of `rows` chunk rows."""
    monkeypatch.setattr(build, "DOCUMENTS", replace(build.DOCUMENTS, batch_rows=rows))


def _drops(ch: _CH) -> int:
    """The index table's partition drops."""
    return len(ch.statements(steps_index_vectors.DROP_PARTITION))


def _build_statements(ch: _CH, held: int = 0) -> list[str]:
    """The statements since call `held` of the `hnsw` build: every one but the upkeep's
    read of its slots (`_UPKEEP_SLOTS`)."""
    return [sql for _, sql, _, _ in ch.calls[held:] if sql != _UPKEEP_SLOTS]


async def _until(
    ch: _CH, value: str, *, passes: int = 8, step_s: float = 60, scope: tuple[str, str] = SCOPE
) -> None:
    """Passes a minute apart until the namespace's build says `value`."""
    for _ in range(passes):
        await build.run_once()
        if ch.state(scope).build == value:
            return
        ch.elapse(step_s)
    raise AssertionError(f"the build is {ch.state(scope).build}, not {value}: {ch.written()}")


def _swapped(ch: _CH, scope: tuple[str, str] = SCOPE) -> bool:
    """Whether the namespace's build passed its checks and moved the staging table's
    parts in: it waits for its catch-up."""
    state = ch.state(scope)
    return state.build == vi.BUILDING and state.detail.get("phase") == vi.PHASE_CATCH_UP


async def test_a_reset_newer_than_the_build_starts_a_rebuild(ch: _CH) -> None:
    """A ready build that names an older reset is not vouched for: the pass writes
    `building`, naming the newest reset, and no `ready` row."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(reset=5)
    ch.reset(9)

    await build.run_once()

    assert ch.written()[0] == vi.BUILDING and vi.READY not in ch.written()
    _, detail, stamp = ch.builds[0]
    assert (detail["reset"], detail["model"], detail["width"]) == (9, MODEL, WIDTH)
    assert detail["phase"] == vi.PHASE_DROP and stamp == [vi.STARTED_AT]
    # Of the old build's times only the fill start is carried: the drop waits it out.
    assert ch.statements("INSERT INTO loom.chunk_vector_state")[0]["keep"] == [vi.FILL_STARTED_AT]
    await _until(ch, vi.READY)
    assert ch.state().detail["reset"] == 9


def _vouched(state: vi.IndexState) -> bool:
    """Whether the state says the namespace's index is whole, as a reader of it decides:
    the method is `hnsw`, no erasure's drop is to come, and a `ready` row written in
    the last ten minutes names the newest reset, the serving model and the width."""
    return (
        state.method == vi.HNSW
        and not state.reset_pending
        and state.build == vi.READY
        and state.names(model=MODEL, width=WIDTH)
        and state.build_age_ms <= vi.STAMP_FRESH_SECONDS * 1000
    )


def _during(ch: _CH, monkeypatch: pytest.MonkeyPatch, sql: str, write: Any) -> None:
    """Another writer's `write`, landing once, right after the pass's first read of
    `sql`: between the pass's read of the state and its next `build` row."""
    read, due = ch.query_all, [write]

    async def query_all(text: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        rows = await read(text, params, **kw)
        if text == sql and due:
            due.pop()()
        return rows

    monkeypatch.setattr(ch, "query_all", query_all)


# Where a pass writes `ready`, and a read it issues after its state read and before
# that write: the count of a build's catch-up after its swap, the count of a stale
# index's catch-up, and the candidate read of the pass that vouches.
_READY_WRITES = {
    "check": (lambda ch: ch.swapped(), repo.COUNTS_TAIL),
    "count": (lambda ch: ch.ready(age_s=vi.STAMP_FRESH_SECONDS + 1), repo.COUNTS_TAIL),
    "stamp": (lambda ch: ch.ready(), WARM),
}


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("lands", ["before", "after"])
@pytest.mark.parametrize("at", sorted(_READY_WRITES))
async def test_a_reset_beside_a_ready_write_leaves_a_row_that_vouches_for_nothing(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, at: str, lands: str, pending: bool
) -> None:
    """A `ready` row vouches for the reset it names. A reset written while the pass
    counts or checks, before its `ready` row or after it, is newer than the one that
    row names, so the row says nothing of the index a reader would search, and the
    next pass builds from an empty partition. An erasure's first reset, whose drop is
    to come, is such a reset: the build waits for its second."""
    held, read = _READY_WRITES[at]
    ch.add(1, 2)
    ch.method(vi.HNSW)
    held(ch)

    def reset() -> None:
        ch.reset(7, pending=pending)

    if lands == "before":
        _during(ch, monkeypatch, read, reset)
    await build.run_once()
    if lands == "after":
        reset()

    state = ch.state()
    assert ch.written() == [vi.READY] and state.build_age_ms == 0
    assert state.detail["reset"] == 0 and state.reset == 7
    assert not _vouched(state)
    ch.builds.clear()
    await build.run_once()
    if pending:
        assert ch.builds == [] and _drops(ch) == 0  # the erasure's drop is to come
        ch.reset(8)
        await build.run_once()
    assert ch.written()[0] == vi.BUILDING and vi.READY not in ch.written()
    assert ch.builds[0][1]["reset"] == ch.state().reset
    assert ch.builds[0][1]["phase"] == vi.PHASE_DROP
    assert not _vouched(ch.state())
    await _until(ch, vi.READY, step_s=120)
    assert _vouched(ch.state())


@pytest.mark.parametrize("back", ["after_the_drop", "inside_the_wait"])
async def test_a_method_turned_off_beside_a_ready_write_ends_in_a_new_build(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, back: str
) -> None:
    """A method row turned to `brute_force` while a build counts its catch-up leaves
    the `ready` row the pass writes, and a namespace whose method is not `hnsw` has no
    index to read. Once every writer has read the method the pass drops the
    partitions and writes `off`, so a namespace turned on again after that is built
    from an empty partition. Turned on again inside the wait, with the reset that asks
    for a build, the row names an older reset than the newest."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.swapped()
    _during(ch, monkeypatch, repo.COUNTS_TAIL, lambda: ch.method(vi.BRUTE_FORCE, age_s=0))

    await build.run_once()

    assert ch.written() == [vi.READY] and not _vouched(ch.state())
    if back == "after_the_drop":
        ch.elapse(120)
        await build.run_once()
        assert ch.written() == [vi.READY, vi.OFF] and ch.index[SCOPE] == []
        ch.method(vi.HNSW, age_s=0)
    else:
        ch.elapse(60)
        await build.run_once()
        assert ch.written() == [vi.READY] and _drops(ch) == 0  # writers may not have read it
        ch.method(vi.HNSW, age_s=0)
        ch.reset(7)
    assert not _vouched(ch.state())
    ch.builds.clear()
    await build.run_once()
    assert ch.written()[0] == vi.BUILDING and vi.READY not in ch.written()
    assert ch.builds[0][1]["phase"] == vi.PHASE_DROP
    await _until(ch, vi.READY, step_s=120)
    assert _vouched(ch.state()) and sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2))


async def test_a_namespace_with_no_build_is_built_and_called_ready(ch: _CH) -> None:
    """The whole life of a build: begin, drop once no search reads an older state,
    fill the staging table, its merges, the graphs' mutation, the checks there, the
    swap into the index table, wait until every writer that began before it has ended,
    a catch-up walk that copies nothing, `ready`, and the audit row that says the
    graph serves."""
    ch.add(1, 2, 3)
    ch.add(4, live=False)  # a retired document: not copied
    ch.method(vi.HNSW, age_s=0)

    await build.run_once()  # begins: the drop and the fill are a later turn's
    assert ch.written() == [vi.BUILDING] and ch.statements("INSERT INTO loom.chunk_vectors") == []
    begun = ch.builds[0][1]
    assert (begun[vi.STAGING], begun[vi.SERVING]) == (True, vi.BRUTE_FORCE)
    ch.elapse(60)
    await build.run_once()  # drops, fills, finds one part, asks for the graphs
    phases = [d.get("phase") for _, d, _ in ch.builds[1:]]
    assert phases == [vi.PHASE_FILL, vi.PHASE_MATERIALIZE, vi.PHASE_MATERIALIZE]
    assert ch.builds[1][2] == [vi.DROPPED_AT, vi.FILL_STARTED_AT]
    # Admitted before the graphs are asked for, and the partition recorded as asked once sent.
    assert "asked" not in ch.builds[2][1] and ch.builds[3][1]["asked"] == {ch.pid(SCOPE): []}
    assert ch.index.get(SCOPE, []) == [] and len(ch.staging[SCOPE]) == 6
    ch.elapse(60)
    await build.run_once()  # the graphs are built: the checks, then the swap
    assert [d.get("phase") for _, d, _ in ch.builds[4:]] == [vi.PHASE_REPLACE, vi.PHASE_CATCH_UP]
    assert ch.builds[-2][2] == [vi.FILL_STARTED_AT]  # the swap is stamped as a fill
    assert ch.builds[-1][2] == [vi.DROPPED_AT]
    assert ch.statements(repo.FILL) == [] and len(ch.statements(repo.FILL_STAGING)) == 1
    assert sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2) + _doc(3))
    assert ch.staging[SCOPE] == []  # dropped once the row said the swap was done
    assert [p["pid"] for p in ch.statements(MATERIALIZE)] == [ch.pid(SCOPE)]
    assert [p["pid"] for p in ch.statements(REPLACE)] == [ch.pid(SCOPE)]
    state = ch.state()
    assert (state.build, state.detail[vi.SERVING]) == (vi.BUILDING, vi.BRUTE_FORCE)
    ch.elapse(60)
    await build.run_once()  # 60 s after the swap: a write may still skip its index row
    assert ch.state().build == vi.BUILDING and ch.audits == []
    ch.elapse(30)
    await build.run_once()

    state = ch.state()
    assert state.build == vi.READY
    d = state.detail
    assert (d["rows"], d["missing"], d["dead"], d["checked_recall"]) == (6, 0, 0, 1.0)
    assert d[vi.SERVING] == vi.HNSW
    assert {"phase", "cursor", "inserted", "asked", vi.STAGING, vi.GRAPH} & set(d) == set()
    # It never waited, its merges were done at once, and no graph served beside it.
    assert set(state.ages_ms) == set(vi.BUILD_TIMES) - {
        vi.QUEUED_AT,
        vi.PARTS_AT,
        vi.GRAPH_VERIFIED_AT,
        vi.GRAPH_UNSERVED_AT,
    }
    assert ch.audits == [
        (
            engine.METHOD_SERVING_EVENT,
            SCOPE,
            {"index": "chunk_vectors", "method": "hnsw", "reason": vi.RESET_SET, "recall": 1.0},
        )
    ]
    assert ch.statements(repo.FILL_STAGING)[0] == {
        "org": ORG,
        "ns": NS,
        "model": MODEL,
        "dim": WIDTH,
        "after": "",
        "upto": "doc://004",
        "rows": docs.FILL_BATCH_ROWS,
    }


async def test_the_turn_that_writes_building_issues_no_drop(ch: _CH) -> None:
    """A search keeps the state it read for a cache period, and its candidate read
    runs up to the longest limit the setting allows: one that read the `ready` row just
    before the pass wrote `building` still reads the index. The partitions stay until
    that time has passed since the build began, and a turn that waits writes nothing."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(reset=5)
    ch.reset(9)

    await build.run_once()
    assert ch.written() == [vi.BUILDING] and _drops(ch) == 0
    assert ch.builds[0][1]["phase"] == vi.PHASE_DROP
    assert sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2))
    ch.elapse(vi.SEARCH_HOLD_SECONDS - 1)
    await build.run_once()
    assert ch.written() == [vi.BUILDING] and _drops(ch) == 0
    ch.elapse(1)
    await build.run_once()
    assert _drops(ch) == 1 and ch.builds[1][2][0] == vi.DROPPED_AT


async def test_no_drop_inside_the_fill_time_limit(ch: _CH) -> None:
    """A fill statement that started 30 s ago may still commit, so the rebuild drops
    nothing until its time limit has passed."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready(reset=1, fill_started_at=30)
    ch.reset(2)

    await build.run_once()
    assert ch.written() == [vi.BUILDING] and _drops(ch) == 0
    assert ch.index[SCOPE] == _doc(1)
    ch.elapse(60)
    await build.run_once()
    assert _drops(ch) == 0  # 90 s since the fill start
    ch.elapse(31)
    await build.run_once()
    assert _drops(ch) == 1


async def test_a_newer_reset_ends_the_walk_before_the_next_batch(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The state is read again before each batch: an erasure's reset written during
    the first batch stops the walk, and the row is not written again."""
    _batch(monkeypatch, 2)
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.begun()
    ch.after_fill = lambda: ch.reset(7, pending=True)

    await build.run_once()

    fills = ch.statements(repo.FILL_STAGING)
    assert [(f["after"], f["upto"]) for f in fills] == [("", "doc://001")]
    assert ch.written() == [vi.BUILDING]  # before the one batch
    assert ch.builds[-1][2] == [vi.DROPPED_AT, vi.FILL_STARTED_AT]
    # While the erasure's drop is to come the build does nothing; its second reset
    # is the one a build starts from.
    ch.after_fill = None
    await build.run_once()
    assert len(ch.builds) == 1 and len(ch.statements(repo.FILL_STAGING)) == 1
    ch.reset(8)
    await build.run_once()
    assert ch.builds[1][1]["reset"] == 8 and ch.builds[1][1]["phase"] == vi.PHASE_DROP


async def test_the_walk_writes_the_cursor_and_the_fill_start_before_each_batch(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _batch(monkeypatch, 4)
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.begun()

    await build.run_once()

    fills = ch.statements(repo.FILL_STAGING)
    assert [(f["after"], f["upto"]) for f in fills] == [
        ("", "doc://002"),
        ("doc://002", "doc://004"),
        ("doc://004", "doc://005"),
    ]
    before = [(d["cursor"], stamp) for _, d, stamp in ch.builds[:3]]
    assert before == [
        ("", [vi.DROPPED_AT, vi.FILL_STARTED_AT]),
        ("doc://002", [vi.FILL_STARTED_AT]),
        ("doc://004", [vi.FILL_STARTED_AT]),
    ]
    order = [sql for _, sql, _, _ in ch.calls if sql in (S.write_build, repo.FILL_STAGING)]
    assert order[:6] == [S.write_build, repo.FILL_STAGING] * 3


async def test_a_pass_out_of_budget_resumes_from_the_cursor(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _batch(monkeypatch, 2)
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.begun()
    clock = ManualClock()
    monkeypatch.setattr(engine.time, "monotonic", clock.monotonic)
    ch.after_fill = lambda: clock.advance(1000)

    await build.run_once()  # one batch, then the budget is spent
    assert ch.state().detail["cursor"] == "doc://001"
    assert ch.staging[SCOPE] == _doc(1)
    ch.after_fill = None
    await build.run_once()
    assert sorted(ch.staging[SCOPE]) == sorted(_doc(1) + _doc(2) + _doc(3))
    assert _drops(ch) == 0  # the partition held no row at the drop, and none after


async def test_an_address_with_more_chunks_than_a_batch_is_copied_in_several_statements(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch ends on an address, so one document can hold more chunks than a batch.
    No statement copies more than a batch of rows: the same range is walked again
    until it lacks nothing, and only then does the cursor move."""
    _batch(monkeypatch, 2)
    ch.chunks[SCOPE] = dict.fromkeys(_doc(1, chunks=5) + _doc(2), True)
    ch.method(vi.HNSW)
    ch.begun()
    copied: list[int] = []
    ch.after_fill = lambda: copied.append(len(ch.staging[SCOPE]))

    await build.run_once()

    fills = ch.statements(repo.FILL_STAGING)
    assert [(f["after"], f["upto"], f["rows"]) for f in fills] == [
        ("", "doc://001", 2),
        ("", "doc://001", 2),
        ("", "doc://001", 2),
        ("doc://001", "doc://002", 2),
    ]
    assert copied == [2, 4, 5, 7]
    assert sorted(ch.staging[SCOPE]) == sorted(_doc(1, chunks=5) + _doc(2))
    await _until(ch, vi.READY)
    assert sorted(ch.index[SCOPE]) == sorted(_doc(1, chunks=5) + _doc(2))


async def test_no_fill_starts_once_the_method_row_is_gone(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace erasure deletes the namespace's state rows after its own waited
    drop. The walk reads the state before each fill statement, so none starts for a
    namespace with no `method` row; the sweep drops what an earlier one copied, and
    the next sweep deletes the `build` row the walk left."""
    _batch(monkeypatch, 2)
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.begun()
    ch.after_fill = lambda: ch.rows[SCOPE].update(method="", method_age_ms=0)

    await build.run_once()

    assert len(ch.statements(repo.FILL_STAGING)) == 1 and ch.staging[SCOPE] == _doc(1)
    ch.after_fill = None
    await build.run_once()
    assert len(ch.statements(repo.FILL_STAGING)) == 1
    # The sweep drops the staging rows of a namespace whose build no longer runs.
    assert ch.staging[SCOPE] == [] and ch.statements(steps_index_vectors.STAGING_DROP_PARTITION)
    # The row the walk left asks for no graph: the pass takes it to `off` through a drop,
    # and the sweep deletes the `off` row.
    assert ch.state().detail["phase"] == vi.PHASE_DROP
    for _ in range(3):
        ch.elapse(vi.FILL_TIME_LIMIT_SECONDS)
        await build.run_once()
    assert len(ch.statements(repo.FILL_STAGING)) == 1
    assert SCOPE not in ch.rows


async def test_ready_needs_a_catch_up_pass_that_inserts_nothing(ch: _CH) -> None:
    """A chunk written with no index row while the build filled is copied by the
    catch-up walk, and the build is ready only after a walk that copied nothing."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    await build.run_once()
    ch.add(3)  # a write that had not read the method yet
    ch.elapse(60)
    await build.run_once()  # the checks on what the staging table holds, the swap
    state = ch.state()
    assert state.build == vi.BUILDING and state.detail["phase"] == vi.PHASE_CATCH_UP
    assert not set(_doc(3)) & set(ch.index[SCOPE])
    ch.elapse(120)

    await build.run_once()
    state = ch.state()
    assert state.build == vi.BUILDING and state.detail["phase"] == vi.PHASE_CATCH_UP
    assert set(_doc(3)) <= set(ch.index[SCOPE])
    await build.run_once()
    assert ch.state().build == vi.READY and ch.state().detail["missing"] == 2
    assert len(ch.statements(repo.FILL_STAGING)) == 1 and len(ch.statements(repo.FILL)) == 1


async def test_the_build_waits_for_the_staging_merges_until_they_settle(ch: _CH) -> None:
    """The staging table's merges build no graph. The build asks for the graphs once
    it holds one part a partition, or once its part count has not fallen for
    `MERGE_SETTLE_SECONDS`: each part it has then gets its own graph."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    ch.staging_parts = 3
    await build.run_once()
    state = ch.state()
    assert (state.detail["phase"], state.detail["staged_parts"]) == (vi.PHASE_MERGE, 3)
    assert vi.PARTS_AT in state.ages_ms and ch.statements(MATERIALIZE) == []
    ch.elapse(60)
    written = len(ch.builds)
    await build.run_once()  # the count stays: nothing to write
    assert len(ch.builds) == written and ch.statements(MATERIALIZE) == []
    ch.staging_parts = 2  # a merge lowered it: the wait starts again
    ch.elapse(vi.MERGE_SETTLE_SECONDS - 60)
    await build.run_once()
    assert ch.builds[-1][2] == [vi.PARTS_AT] and ch.statements(MATERIALIZE) == []
    ch.elapse(vi.MERGE_SETTLE_SECONDS - 1)
    await build.run_once()
    assert ch.statements(MATERIALIZE) == []
    ch.elapse(1)
    await build.run_once()
    assert len(ch.statements(MATERIALIZE)) == 1
    assert ch.state().detail["phase"] == vi.PHASE_MATERIALIZE
    await _until(ch, vi.READY, step_s=120)


async def test_each_phase_a_build_writes_is_logged_once(
    ch: _CH, caplog: pytest.LogCaptureFixture
) -> None:
    """One info line for each phase a build's row says, with the one before it: an
    operator reads from the times of the lines how long each phase took."""
    caplog.set_level(logging.INFO, logger=engine.__name__)
    ch.add(1, 2)
    ch.method(vi.HNSW)

    await _until(ch, vi.READY)

    lines = [r.getMessage() for r in caplog.records if r.name == engine.__name__]
    changes = [m.groups() for line in lines if (m := re.search(r": (\w+) after ([\w-]+),", line))]
    assert changes == [
        (vi.PHASE_DROP, "-"),
        (vi.PHASE_FILL, vi.PHASE_DROP),
        (vi.PHASE_MATERIALIZE, vi.PHASE_FILL),
        (vi.PHASE_REPLACE, vi.PHASE_MATERIALIZE),
        (vi.PHASE_CATCH_UP, vi.PHASE_REPLACE),
    ]
    assert "chunk_vectors" in lines[0]
    assert "4 rows" in next(line for line in lines if ": replace after" in line)


async def test_a_graph_mutation_under_way_is_waited_for_and_one_that_ended_short_is_sent_again(
    ch: _CH,
) -> None:
    """ClickHouse builds the staging table's graphs in the background. The build waits
    while its mutation runs, sends it again when the mutation ended and a part still
    lacks its graph, and checks the graphs once every part holds one."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    ch.mutation_runs = True
    await build.run_once()  # fills and asks for the graphs
    pid = ch.pid(SCOPE)
    assert (len(ch.mutations[pid]["ids"]), ch.mutations[pid]["done"]) == (1, 0)
    for _ in range(2):
        ch.elapse(60)
        await build.run_once()
        assert ch.state().detail["phase"] == vi.PHASE_MATERIALIZE
    assert len(ch.statements(MATERIALIZE)) == 1
    # Only the build's own mutations of the partition count: the ones ClickHouse created
    # since its clock, read once before the drop and the fill, whichever store holds
    # the state.
    since = {p["since"] for p in ch.statements(staging.MATERIALIZE_STATE)}
    assert len(ch.clock_reads) == 1 and since == set(ch.clock_reads)
    order = [sql for _, sql, _, _ in ch.calls if sql in (staging.CLOCK, repo.FILL_STAGING)]
    assert order[0] == staging.CLOCK
    ch.mutations[pid]["done"] = 1  # it ended, and a merge since left a part without one
    ch.elapse(60)
    await build.run_once()
    assert len(ch.statements(MATERIALIZE)) == 2
    ch.elapse(60)
    await build.run_once()
    assert _swapped(ch)


async def test_a_partition_whose_graphs_are_built_is_not_asked_again_beside_another(
    ch: _CH,
) -> None:
    """A namespace's rows can lie in two partitions, as memory's scopes do, each built by
    a mutation of its own. While the first one's still runs, the partition whose graphs
    its mutation built is not asked for them again: only a partition whose own parts
    lack their graph, with no mutation under way, is."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.split.add(SCOPE)
    ch.begun()
    ch.mutation_runs = True  # the first partition's mutation, sent first, runs on
    await build.run_once()  # fills and asks for both partitions' graphs
    first, second = ch.pids(SCOPE)
    assert [p["pid"] for p in ch.statements(MATERIALIZE)] == [first, second]
    assert ch.staged_graphs == {second}
    for _ in range(3):
        ch.elapse(60)
        await build.run_once()
        assert ch.state().detail["phase"] == vi.PHASE_MATERIALIZE
    assert len(ch.statements(MATERIALIZE)) == 2
    assert ch.state().detail["asked"] == {first: []}  # the built one is watched no more
    ch.mutations[first]["done"] = 1
    ch.staged_graphs.add(first)
    ch.elapse(60)
    await build.run_once()
    assert _swapped(ch) and len(ch.statements(MATERIALIZE)) == 2
    assert [p["pid"] for p in ch.statements(REPLACE)] == [first, second]


async def test_a_finished_mutation_that_left_the_list_is_no_kill(ch: _CH) -> None:
    """ClickHouse keeps only a table's latest finished mutations, and every build shares
    the staging table. A partition whose graphs the build saw built, then lost to a
    merge after its finished mutation left the list, lists none of the build's
    mutations, as a kill would leave it: the build asks for its graphs again and does
    not fail."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.split.add(SCOPE)
    ch.begun()
    ch.mutation_runs = True  # the first partition's mutation runs on
    await build.run_once()  # fills and asks for both partitions' graphs
    first, second = ch.pids(SCOPE)
    ch.elapse(60)
    await build.run_once()  # the second's graphs are built
    ch.staged_graphs.discard(second)  # a merge left a part without its graph
    del ch.mutations[second]  # and its finished mutation left the list
    ch.elapse(60)
    await build.run_once()

    state = ch.state()
    assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_MATERIALIZE)
    assert [p["pid"] for p in ch.statements(MATERIALIZE)] == [first, second, second]
    ch.mutations[first]["done"] = 1
    ch.staged_graphs.add(first)
    ch.elapse(60)
    await build.run_once()
    assert _swapped(ch)


@pytest.mark.parametrize("left", ["the new one", "the finished one"])
async def test_a_partition_asked_again_reads_a_kill_from_its_new_mutation(
    ch: _CH, left: str
) -> None:
    """A partition asked again lists its earlier mutation, finished, beside the new one.
    The new one's absence is a kill, whatever the finished one does; the finished one's
    absence is no kill while the new one runs."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    await build.run_once()  # fills and asks for the graphs, which the mutation builds
    pid = ch.pid(SCOPE)
    ch.staged_graphs.discard(pid)  # a merge left a part without its graph
    ch.mutation_runs = True
    ch.elapse(60)
    await build.run_once()  # asks again, and the new mutation runs
    finished, new = ch.mutations[pid]["ids"]
    if left == "the new one":
        ch.mutations[pid].update(ids=[finished], done=1)
    else:
        ch.mutations[pid]["ids"] = [new]
    ch.elapse(60)
    await build.run_once()

    state = ch.state()
    if left == "the new one":
        assert (state.build, state.detail["reason"]) == (vi.FAILED, vi.MATERIALIZE_FAILED)
    else:
        assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_MATERIALIZE)
        assert state.detail["asked"] == {pid: [finished]}
    assert len(ch.statements(MATERIALIZE)) == 2


async def test_a_graph_mutation_that_ends_between_the_reads_is_not_sent_again(ch: _CH) -> None:
    """The build reads a partition's mutations and its parts in one statement, which one
    replica answers, the mutations first: no read of the parts apart from it decides
    the partition. A mutation that ends between the two is seen under way beside parts
    that hold their graphs by then, and the build goes on: read in the other order, it
    would be done beside a part that lacked its graph, and the build would ask for the
    whole partition's graphs again."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    ch.mutation_runs = True
    await build.run_once()  # fills and asks for the graphs
    pid = ch.pid(SCOPE)

    def ends() -> None:
        ch.mutations[pid]["done"] = 1
        ch.staged_graphs.add(pid)
        ch.after_mutations = None

    ch.elapse(60)
    held = len(ch.calls)
    await build.run_once()  # the mutation runs on
    assert ch.state().detail["phase"] == vi.PHASE_MATERIALIZE
    assert staging.STAGING_PARTS not in [sql for _, sql, _, _ in ch.calls[held:]]
    ch.after_mutations = ends
    ch.elapse(60)
    await build.run_once()
    assert _swapped(ch) and len(ch.statements(MATERIALIZE)) == 1


async def test_a_failed_attempt_of_the_graphs_mutation_fails_no_build(ch: _CH) -> None:
    """ClickHouse tries a failed attempt of a mutation again, and clears its reason once
    one succeeds: an attempt that failed sooner than `MATERIALIZE_FAIL_SECONDS` after
    the mutation was created is waited out, and the build goes on once the graphs are
    built."""
    before = engine.failed_builds().get((DOCUMENT_INDEX.index_name, vi.MATERIALIZE_FAILED), 0)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    ch.mutation_failure, ch.failing_s = "Memory limit exceeded", vi.MATERIALIZE_FAIL_SECONDS - 1
    await build.run_once()  # fills and asks for the graphs
    for _ in range(2):
        ch.elapse(60)
        await build.run_once()
        state = ch.state()
        assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_MATERIALIZE)
    assert len(ch.statements(MATERIALIZE)) == 1 and ch.audits == []
    pid = ch.pid(SCOPE)
    ch.mutations[pid].update(done=1, failure="")  # a later attempt succeeded
    ch.staged_graphs.add(pid)
    ch.elapse(60)
    await build.run_once()
    assert _swapped(ch)
    failed = engine.failed_builds().get((DOCUMENT_INDEX.index_name, vi.MATERIALIZE_FAILED), 0)
    assert failed == before


@pytest.mark.parametrize("how", ["failing", "killed", "dropped"])
async def test_a_graph_mutation_that_failed_fails_the_build(
    ch: _CH, caplog: pytest.LogCaptureFixture, how: str
) -> None:
    """A mutation of the build's that failed for good fails it, one that still fails its
    attempts `MATERIALIZE_FAIL_SECONDS` after it was created as one that was killed,
    whether ClickHouse flags the kill or drops the mutation from its list, as a MergeTree
    table does: the reason is `materialize_failed`, counted, logged once with
    ClickHouse's cause, and in the audit log, and its staging rows are dropped. No graph
    served before it, and none serves after."""
    caplog.set_level(logging.WARNING, logger=engine.__name__)
    before = engine.failed_builds().get((DOCUMENT_INDEX.index_name, vi.MATERIALIZE_FAILED), 0)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    if how == "failing":
        ch.mutation_failure = "Memory limit exceeded"
    else:
        ch.mutation_runs = True
    await build.run_once()  # fills and asks for the graphs
    assert ch.state().detail["phase"] == vi.PHASE_MATERIALIZE
    if how == "killed":
        ch.mutations[ch.pid(SCOPE)]["killed"] = 1
    elif how == "dropped":
        del ch.mutations[ch.pid(SCOPE)]
    ch.elapse(60)
    await build.run_once()

    state = ch.state()
    assert (state.build, state.detail["reason"]) == (vi.FAILED, vi.MATERIALIZE_FAILED)
    assert ch.staging[SCOPE] == [] and ch.index.get(SCOPE, []) == []
    assert state.serving_graph() is None
    failed = engine.failed_builds()[(DOCUMENT_INDEX.index_name, vi.MATERIALIZE_FAILED)]
    assert failed == before + 1
    cause = "Memory limit exceeded" if how == "failing" else staging.KILLED
    warned = [
        r.getMessage()
        for r in caplog.records
        if r.name == engine.__name__ and r.levelno == logging.WARNING
    ]
    assert warned == [f"vector index build {'/'.join(SCOPE)} failed: materialize_failed: {cause}"]
    assert ch.audits == [
        (
            engine.BUILD_FAILED_EVENT,
            SCOPE,
            {
                "index": "chunk_vectors",
                "method": "hnsw",
                "reason": vi.MATERIALIZE_FAILED,
                "recall": None,
                # The scan the status names, as the class reads it.
                "serving": methods.class_scan("documents"),
            },
        )
    ]
    # A reset builds it again; until then the pass leaves it as it is.
    ch.elapse(600)
    await build.run_once()
    assert ch.state().build == vi.FAILED and len(ch.statements(MATERIALIZE)) == 1


async def test_a_failure_is_audited_though_its_staging_drop_fails(ch: _CH) -> None:
    """The audit row comes before the staging drop. A drop that raises ends the turn with
    the row already failed, and no later pass records the failure again: written after
    the drop, the failure would be in no audit row. The sweep drops the rows later."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    ch.mutation_failure = "Memory limit exceeded"
    await build.run_once()  # fills and asks for the graphs
    execute = ch.execute

    async def staging_drop_times_out(sql: str, params: Any = None, **kw: Any) -> None:
        if sql == steps_index_vectors.STAGING_DROP_PARTITION:
            ch.execute = execute  # type: ignore[method-assign]
            raise TimeoutError("Timeout exceeded")
        await execute(sql, params, **kw)

    ch.execute = staging_drop_times_out  # type: ignore[method-assign]
    ch.elapse(60)
    await build.run_once()
    assert ch.state().build == vi.FAILED and ch.staging[SCOPE]
    ch.elapse(60)
    await build.run_once()

    assert [event for event, _, _ in ch.audits] == [engine.BUILD_FAILED_EVENT]


def _readable(state: vi.IndexState) -> bool:
    """Whether a search of the serving model may read the namespace's graph."""
    return state.refusal(model=MODEL, width=WIDTH, below_age_ms=EPOCH_MS) == ""


@pytest.mark.parametrize("recall", [0.94, 0.95])
async def test_the_recall_floor_decides_whether_the_new_graphs_replace_the_serving_one(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, recall: float
) -> None:
    """A worn index is built again while its graph keeps serving, vouched for each
    pass: the drop leaves its rows, and the build fills the staging table. Under
    `RECALL_FLOOR` the build fails, its staging rows go and the old graph serves on. At
    the floor the row turns searches to the scan, and no part moves until no search can
    still read the old graph under the row before: the staging table lacks what writers
    copied into the index table since the fill. Then the staging parts replace the
    index's, the scan serves until the catch-up ends, and then the new graph."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    old = sorted(ch.index[SCOPE])
    await build.run_once()
    state = ch.state()
    assert state.build == vi.BUILDING and reasons == [vi.BEGAN_WORN]
    graph = state.serving_graph()
    assert graph is not None and (graph["rows"], graph["graph_bytes"]) == (10, 10)
    assert state.detail[vi.SERVING] == vi.HNSW and _readable(state)
    monkeypatch.setattr(vi, "recall", lambda hits, wanted: recall)
    ch.elapse(vi.SEARCH_HOLD_SECONDS)

    await build.run_once()  # vouches for the graph, drops the staging rows, fills
    assert sorted(ch.index[SCOPE]) == old and _drops(ch) == 0
    assert ch.builds[1][2] == [vi.GRAPH_VERIFIED_AT] and _readable(ch.state())
    assert len(ch.staging[SCOPE]) == 6
    ch.elapse(60)
    await build.run_once()  # the checks

    state = ch.state()
    if recall < vi.RECALL_FLOOR:
        d = state.detail
        assert (state.build, d["reason"], d["checked_recall"]) == (
            vi.FAILED,
            vi.RECALL_CHECK_FAILED,
            recall,
        )
        assert sorted(ch.index[SCOPE]) == old and ch.staging[SCOPE] == []
        assert ch.statements(REPLACE) == [] and _readable(state)
        assert ch.audits == [
            (
                engine.BUILD_FAILED_EVENT,
                SCOPE,
                {
                    "index": "chunk_vectors",
                    "method": "hnsw",
                    "reason": vi.RECALL_CHECK_FAILED,
                    "recall": recall,
                    "serving": vi.HNSW,
                },
            )
        ]
        # The next passes vouch for the old graph, as for a ready index.
        ch.elapse(vi.STAMP_FRESH_SECONDS - 1)
        await build.run_once()
        state = ch.state()
        assert state.build == vi.FAILED and state.ages_ms[vi.GRAPH_VERIFIED_AT] == 0
        assert _readable(state) and reasons == [vi.BEGAN_WORN]
        return
    d = state.detail
    assert (state.build, d["phase"], d[vi.SERVING]) == (
        vi.BUILDING,
        vi.PHASE_REPLACE,
        vi.BRUTE_FORCE,
    )
    assert vi.GRAPH not in d and not _readable(state)
    assert ch.builds[-1][2] == [vi.GRAPH_UNSERVED_AT]
    assert ch.statements(REPLACE) == [] and sorted(ch.index[SCOPE]) == old
    ch.elapse(vi.SEARCH_HOLD_SECONDS - 1)
    written = len(ch.builds)
    await build.run_once()  # a search may still read the old graph
    assert ch.statements(REPLACE) == [] and len(ch.builds) == written
    ch.elapse(1)
    await build.run_once()
    state = ch.state()
    assert _swapped(ch) and state.detail[vi.SERVING] == vi.BRUTE_FORCE
    assert vi.GRAPH not in state.detail and not _readable(state)
    assert sorted(ch.index[SCOPE]) == sorted(_doc(3) + _doc(4) + _doc(5))
    assert ch.audits == []
    await _until(ch, vi.READY, step_s=30)
    state = ch.state()
    assert state.detail[vi.SERVING] == vi.HNSW and _readable(state)
    assert [event for event, _, _ in ch.audits] == [engine.METHOD_SERVING_EVENT]


@pytest.mark.parametrize("value", [vi.FAILED, vi.HELD])
async def test_a_held_or_failed_rebuild_turns_from_its_old_graph_an_audit_period_on(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """The graph a worn index's rebuild keeps serving was last audited when the build
    began, and no pass audits it while the build is held or failed. A held one is held
    because its own graphs do not fit beside that graph, which searches keep loaded.
    Once the build is an audit period old its searches turn to the scan, and a held one
    whose graphs then fit goes on, but moves no part into the index table until no
    search can still read the old graph under the row before."""
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    if value == vi.HELD:
        # The new graphs (6 bytes) fit alone, not beside the old one (10 bytes).
        monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 12)
    else:
        monkeypatch.setattr(vi, "recall", lambda hits, wanted: 0.5)
    await build.run_once()  # begins, the old graph serving
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()  # drops the staging rows, fills, and holds or asks for graphs
    if value == vi.FAILED:
        ch.elapse(60)
        await build.run_once()  # the checks
    state = ch.state()
    assert state.build == value and _readable(state)
    assert state.serving_graph() is not None and ch.statements(REPLACE) == []
    ch.elapse(vi.AUDIT_SECONDS - vi.SEARCH_HOLD_SECONDS - 120)
    await build.run_once()  # still under an audit period: the graph is vouched for
    state = ch.state()
    assert state.build == value and state.ages_ms[vi.GRAPH_VERIFIED_AT] == 0
    assert _readable(state)
    assert len(ch.statements(MATERIALIZE)) == (1 if value == vi.FAILED else 0)
    ch.elapse(120)
    unserved = len(ch.builds)
    await build.run_once()

    _, detail, stamps = ch.builds[unserved]
    assert (ch.builds[unserved][0], detail[vi.SERVING], stamps) == (
        value,
        vi.BRUTE_FORCE,
        [vi.GRAPH_UNSERVED_AT],
    )
    assert vi.GRAPH not in detail and ch.statements(REPLACE) == []
    if value == vi.FAILED:
        state = ch.state()
        assert state.build == vi.FAILED and not _readable(state)
        written = len(ch.builds)
        ch.elapse(60)
        await build.run_once()  # nothing serves to vouch for
        assert len(ch.builds) == written
        return
    # That pass wrote the row and nothing more. Its graphs fit once the old one leaves
    # the room: the next pass asks for them.
    assert len(ch.builds) == unserved + 1 and ch.state().detail["phase"] == vi.PHASE_MERGE
    ch.elapse(10)
    await build.run_once()
    assert ch.state().detail["phase"] == vi.PHASE_MATERIALIZE
    ch.elapse(10)
    await build.run_once()  # the checks pass, and the swap waits
    state = ch.state()
    assert (state.detail["phase"], state.detail["checked_recall"]) == (vi.PHASE_REPLACE, 1.0)
    assert ch.statements(REPLACE) == []
    ch.elapse(vi.SEARCH_HOLD_SECONDS - 20)
    await build.run_once()
    assert _swapped(ch) and len(ch.statements(REPLACE)) == 1


async def test_a_rebuild_under_way_turns_from_its_old_graph_an_audit_period_on(ch: _CH) -> None:
    """A rebuild whose graphs' mutation runs on for an audit period stops serving the
    old graph then, as a held or failed one does: no pass audits that graph meanwhile.
    The pass that says so writes the row and nothing more, and the swap waits until no
    search can still read the old graph under the row before."""
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    ch.mutation_runs = True
    await build.run_once()  # begins, the old graph serving
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()  # drops the staging rows, fills, asks for the graphs
    state = ch.state()
    assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_MATERIALIZE)
    assert _readable(state)
    ch.elapse(vi.AUDIT_SECONDS - vi.SEARCH_HOLD_SECONDS - 1)
    await build.run_once()  # still under an audit period: the graph is vouched for
    assert _readable(ch.state())
    ch.elapse(1)
    written = len(ch.builds)
    await build.run_once()

    assert len(ch.builds) == written + 1
    value, detail, stamps = ch.builds[-1]
    assert (value, detail["phase"], detail[vi.SERVING], stamps) == (
        vi.BUILDING,
        vi.PHASE_MATERIALIZE,
        vi.BRUTE_FORCE,
        [vi.GRAPH_UNSERVED_AT],
    )
    assert vi.GRAPH not in detail and not _readable(ch.state())
    pid = ch.pid(SCOPE)
    ch.mutations[pid]["done"] = 1
    ch.staged_graphs.add(pid)
    ch.elapse(10)
    await build.run_once()  # the checks pass, and the swap waits
    assert ch.state().detail["phase"] == vi.PHASE_REPLACE and ch.statements(REPLACE) == []
    ch.elapse(vi.SEARCH_HOLD_SECONDS - 10)
    await build.run_once()
    assert _swapped(ch) and len(ch.statements(REPLACE)) == 1


async def test_a_pass_that_read_the_build_before_another_swapped_it_moves_nothing(
    ch: _CH,
) -> None:
    """Two passes that overlap can both read a rebuild at `replace`. The one that swaps
    second finds the staging table without the partitions the recall check passed,
    which the first moved in and dropped: it writes no row and drops no partition, and
    the index keeps the graphs the first moved in."""
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    await build.run_once()  # begins, the old graph serving
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()  # drops the staging rows, fills, asks for the graphs
    ch.elapse(60)
    await build.run_once()  # the checks pass, and searches turn to the scan
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    stale = ch.state()
    assert stale.detail["phase"] == vi.PHASE_REPLACE
    await build.run_once()  # the first pass swaps and drops the staging rows
    assert _swapped(ch) and ch.staging[SCOPE] == []
    swapped = sorted(ch.index[SCOPE])
    assert swapped == sorted(_doc(3) + _doc(4) + _doc(5))
    written, drops = len(ch.builds), _drops(ch)

    env = await engine.read_pass(build.DOCUMENTS, [stale], [stale], [])
    assert await engine.advance(stale, env) == "waiting"

    assert len(ch.builds) == written and _drops(ch) == drops
    assert len(ch.statements(REPLACE)) == 1 and sorted(ch.index[SCOPE]) == swapped
    assert _swapped(ch)


async def test_a_checked_partition_gone_before_the_swap_sends_the_build_back_to_fill(
    ch: _CH,
) -> None:
    """A staging partition the recall check passed can leave before the swap with no
    pass moving it in, as when a retention TTL expires every row of it. The swap moves
    and drops nothing, and the build goes back to `fill` rather than waiting for a
    partition that never comes back: the walk copies the rows again, the graphs and
    the checks run anew, and the build then swaps."""
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    await build.run_once()  # begins, the old graph serving
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()  # drops the staging rows, fills, asks for the graphs
    ch.elapse(60)
    await build.run_once()  # the checks pass, and searches turn to the scan
    assert ch.state().detail["phase"] == vi.PHASE_REPLACE
    pid = ch.pid(SCOPE)
    ch.staging[SCOPE] = []  # every row of the checked partition expired
    ch.staged_graphs.discard(pid)
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    drops, asked = _drops(ch), len(ch.statements(MATERIALIZE))

    await build.run_once()

    value, detail, _ = ch.builds[-1]
    assert (value, detail["phase"], detail["cursor"]) == (vi.BUILDING, vi.PHASE_FILL, "")
    assert not {"checked_partitions", "checked_recall", "asked"} & set(detail)
    assert ch.statements(REPLACE) == [] and _drops(ch) == drops
    ch.elapse(60)
    await build.run_once()  # fills again and asks for the graphs
    assert len(ch.statements(MATERIALIZE)) == asked + 1
    ch.elapse(60)
    await build.run_once()  # the checks pass on the new graphs, and the swap runs
    assert _swapped(ch) and len(ch.statements(REPLACE)) == 1
    assert sorted(ch.index[SCOPE]) == sorted(_doc(3) + _doc(4) + _doc(5))


async def test_the_graph_a_rebuild_keeps_serving_is_recorded_as_its_parts_grow(ch: _CH) -> None:
    """Writers keep copying rows into the index table while a rebuild keeps its old
    graph serving. Each pass that vouches for that graph reads its parts again, so the
    rows, the rescoring estimate and the loaded bytes a search and the budget read are
    the graph's as it is, not as it was when the build began."""
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    ch.mutation_runs = True
    await build.run_once()  # begins, the old graph serving
    assert ch.state().counted_rows() == 10
    ch.add(6)
    ch.index[SCOPE] += _doc(6)  # a writer's rows
    ch.elapse(vi.SEARCH_HOLD_SECONDS)

    await build.run_once()

    state = ch.state()
    graph = state.serving_graph()
    assert graph is not None and (graph["rows"], graph["graph_bytes"]) == (12, 12)
    assert (state.counted_rows(), state.rescored_rows(), state.loaded_bytes()) == (12, 12, 12)
    # Its own graphs, admitted, count beside it.
    assert state.room_bytes() == 12 + len(ch.staging[SCOPE])


async def test_no_build_moves_while_a_process_below_the_staging_tables_is_live(
    ch: _CH,
) -> None:
    """A process of the release before the staging tables would build in the index
    table itself: while one is live, no build begins and none goes on, and a ready
    index is still vouched for. Once none is, the builds go on."""
    ch.below_staging = True
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ready, checking = (ORG, "ready"), (ORG, "checking")
    for scope in (ready, checking):
        ch.add(3, scope=scope)
        ch.method(vi.HNSW, scope=scope)
    ch.ready(scope=ready)
    ch.settling(scope=checking)

    for _ in range(2):
        outcome = await build.run_once()
        ch.elapse(60)
    assert outcome.get(engine.WAITING_FLEET) == 2
    assert ch.written() == [vi.READY, vi.READY] and ch.state().build == ""
    assert ch.state(checking).detail["phase"] == vi.PHASE_VERIFY
    assert ch.statements(repo.FILL_STAGING) == ch.statements(repo.NEAREST_KEYS_STAGING) == []
    ch.below_staging = False
    await _until(ch, vi.READY, step_s=120)
    assert ch.state(checking).build == vi.READY


@pytest.mark.parametrize("method", [vi.HNSW, vi.DEFAULT])
async def test_one_read_of_the_processes_answers_every_gate_of_a_pass(ch: _CH, method: str) -> None:
    """The pass reads the processes below the index's migration and those below the
    staging tables', the migration that stamps the index rows and the one below which a
    graph with no override is none in one statement, whether a `method` row or the class
    default asks for the graph."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.reset(1)
    await _until(ch, vi.READY, step_s=120)
    ch.method(method)
    ch.calls.clear()

    await build.run_once()

    reads = [
        (p["migration"], p["later"]) for _, sql, p, _ in ch.calls if "FROM loom.instances" in sql
    ]
    assert reads == [(DOCUMENT_INDEX.migration, vi.DEFAULT_GRAPH_MIGRATION)]
    assert ch.state().build == vi.READY and ch.state().asks_graph()


@pytest.mark.parametrize("due", ["purge", "worn", "expired"])
async def test_a_ready_index_whose_audit_asks_for_a_build_keeps_serving_behind_the_gate(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, due: str
) -> None:
    """While a process below the staging tables is live no build begins, and a ready
    index stays vouched for whatever its audit finds. A purge request waits, found again
    by each pass, and begins the build at the first pass after the gate; a worn index,
    or one that holds rows past their expiry, serves until its next audit, which begins
    the build."""
    reasons = _counted(monkeypatch)
    ch.below_staging = True
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601, stamped=True, **(_MERGED if due == "expired" else {}))
    if due == "purge":
        ch._row(SCOPE)["purge_age_ms"] = 100_000  # after the build began
    elif due == "worn":
        ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    else:
        ch.days = 30
        ch.overdue.update(_doc(1))

    for _ in range(12):  # past a stamp's freshness
        await build.run_once()
        assert ch.state().build == vi.READY and _readable(ch.state())
        ch.elapse(60)

    assert reasons == [] and set(ch.written()) == {vi.READY}
    audited_s = ch.state().ages_ms[vi.AUDITED_AT] / 1000
    assert audited_s > vi.AUDIT_SECONDS if due == "purge" else audited_s < vi.AUDIT_SECONDS
    ch.below_staging = False
    if due != "purge":
        ch.audit_due()
    await build.run_once()
    assert ch.state().build == vi.BUILDING
    began = {"purge": vi.BEGAN_PURGE, "worn": vi.BEGAN_WORN, "expired": vi.BEGAN_EXPIRED}
    assert reasons == [began[due]]


async def test_the_sweep_drops_staging_rows_no_build_fills(ch: _CH) -> None:
    """Hourly: the staging rows of a namespace whose build no longer runs in the
    staging table, which a pass stopped between a swap or a failure and the drop left,
    are dropped. A build's own stay, held for the memory budget too."""
    held, stray, off = (ORG, "held"), (ORG, "stray"), (ORG, "off")
    for scope in (held, stray):
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)
    ch.settling(scope=held)
    ch.rows[held]["build"] = vi.HELD
    ch.cache_bytes, ch.graph_bytes = 1000, {held: 900}
    ch.ready(scope=stray)
    ch.staging[stray] = list(ch.index[stray])
    ch.staging[off] = _doc(2)
    ch.method(vi.BRUTE_FORCE, scope=off)
    ch.rows[off]["build"] = vi.OFF

    outcome = await build.run_once()

    assert outcome["swept"] == 2
    assert (ch.staging[stray], ch.staging[off]) == ([], [])
    assert ch.staging[held] == _doc(1) and ch.state(held).build == vi.HELD
    assert ch.index[stray] == _doc(1)


async def test_a_duplicate_key_rebuilds(ch: _CH) -> None:
    """Two fills that both inserted a row leave a key twice: the uniqueness check
    starts the build again from an empty partition, which a later turn drops."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.begun()
    ch.twice = True
    await build.run_once()
    assert len(ch.staging[SCOPE]) == 8
    ch.elapse(60)
    await build.run_once()  # the checks, the swap
    assert len(ch.index[SCOPE]) == 8
    ch.elapse(120)

    await build.run_once()  # the catch-up counts each key twice

    assert _drops(ch) == 0 and ch.state().build == vi.BUILDING
    assert ch.state().detail["phase"] == vi.PHASE_DROP
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()
    assert _drops(ch) == 1
    assert sorted(ch.staging[SCOPE]) == sorted(_doc(1) + _doc(2))
    await _until(ch, vi.READY)
    assert sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2))


BUDGET = "vector_index_memory_budget_bytes"


async def test_a_graph_past_the_budget_is_held_with_its_setting(ch: _CH) -> None:
    """The loaded bytes of every ready graph plus this one must fit the budget, 80% of
    the cache while the setting is unset. Past it the build is held, drops nothing,
    and goes on once there is room."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.method(vi.HNSW, scope=(ORG, "other"))
    ch.rows[(ORG, "other")].update(
        build=vi.FAILED, build_detail=json.dumps({"reset": 0, "graph_bytes": 10**12})
    )
    other = ("o2", "ready")  # the cache is ClickHouse's: every org's graphs share it
    ch.add(7, scope=other)
    ch.method(vi.HNSW, scope=other)
    ch.ready(scope=other, graph_bytes=500)
    ch.cache_bytes, ch.graph_bytes = 1000, {SCOPE: 301, other: 500}

    await _until(ch, vi.HELD, step_s=120)

    # Held where its staging table's merges ended, before any graph is built: the
    # staging rows stay, and ClickHouse is asked for no graph.
    d = ch.state().detail
    assert (d["reason"], d["limit"], d["graph_bytes"]) == (vi.REASON_BUDGET, BUDGET, 301)
    assert (d["loaded_by"], d["phase"]) == (budget.BLOCK_CAPACITY, vi.PHASE_MERGE)
    assert sorted(ch.staging[SCOPE]) == sorted(_doc(1)) and ch.statements(MATERIALIZE) == []
    drops = _drops(ch)
    # Each pass takes the check again and writes nothing while the row says so, and
    # the recall check is not run.
    written = _written_of(ch, NS)
    ch.elapse(300)
    ch.cache_bytes = 1001
    await build.run_once()
    state = ch.state()
    assert (state.build, state.build_age_ms) == (vi.HELD, 300_000)
    assert _written_of(ch, NS) == written
    assert [c for c in ch.calls if c[1] == repo.NEAREST_KEYS_STAGING] == []
    assert ch.statements(MATERIALIZE) == []
    # A larger cache is room no reset announces: the build goes on.
    ch.cache_bytes = 1002
    await build.run_once()
    assert ch.state().detail["phase"] == vi.PHASE_MATERIALIZE
    assert len(ch.statements(MATERIALIZE)) == 1
    await _until(ch, vi.READY)
    state = ch.state()
    assert state.build == vi.READY and state.detail["graph_bytes"] == 301
    assert "reason" not in state.detail and "limit" not in state.detail
    assert state.detail["checked_recall"] == 1.0 and state.ages_ms[vi.READY_AT] == 0
    assert _drops(ch) == drops  # held, it kept its partition


async def test_a_graph_past_its_orgs_share_is_held_and_another_org_builds(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Org `o` past its share holds only its own build; org `o2`, under its share,
    builds in the same pass. The held row names the share's setting."""
    monkeypatch.setattr(settings, BUDGET, 1000)
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.5)
    mine, theirs = (ORG, "ready"), ("o2", "docs")
    ch.add(7, scope=mine)
    ch.method(vi.HNSW, scope=mine)
    ch.ready(scope=mine, graph_bytes=400)
    for scope in (SCOPE, theirs):
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)
        ch.settling(scope=scope)
    ch.graph_bytes = {mine: 400, SCOPE: 200, theirs: 200}

    await build.run_once()

    held = ch.state(SCOPE)
    assert (held.build, held.detail["limit"]) == (vi.HELD, "vector_index_memory_org_share_max")
    assert _swapped(ch, theirs)
    assert "limit" not in ch.state(theirs).detail


def _written_of(ch: _CH, namespace: str) -> list[str]:
    """The value of each `build` row written for one namespace, in order."""
    written = ch.statements("INSERT INTO loom.chunk_vector_state")
    return [p["value"] for p in written if p["ns"] == namespace]


async def test_a_held_build_is_left_as_it_is_by_a_pass_with_no_budget_for_the_check(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check is work a pass starts only inside its budget. When an earlier
    namespace's fill used it, the held row is not written and keeps its setting. The
    org's bound in flight leaves a slot for the held build beside the fill."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 2)
    filling = (ORG, "a")  # its turn comes first, in the order of the read
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.cache_bytes, ch.graph_bytes = 1000, {SCOPE: 801}
    await build.run_once()
    held = ch.state()
    assert (held.build, held.detail["limit"]) == (vi.HELD, BUDGET)
    ch.add(1, 2, scope=filling)
    ch.method(vi.HNSW, scope=filling)
    ch.begun(scope=filling)
    clock = ManualClock()
    monkeypatch.setattr(engine.time, "monotonic", clock.monotonic)
    ch.after_fill = lambda: clock.advance(1000)
    ch.elapse(60)
    ch.cache_bytes = 2000  # room the pass has no budget to find

    await build.run_once()

    assert ch.staging[filling] == _doc(1) + _doc(2)  # the fill that used the budget
    assert _written_of(ch, NS) == [vi.HELD]
    state = ch.state()
    assert (state.build, state.build_age_ms, state.detail) == (vi.HELD, 60_000, held.detail)
    # A pass with budget takes the check again, finds the room and swaps.
    ch.after_fill = None
    await build.run_once()
    assert _written_of(ch, NS) == [vi.HELD, vi.BUILDING, vi.BUILDING] and _swapped(ch)


async def test_a_held_build_is_no_failure(ch: _CH) -> None:
    """`loom.vector_index.failed_builds_total` counts the builds that failed their own
    check: a build held for the budget moves no count, and each reason of the index
    reads 0 from its first pass."""
    recall = (DOCUMENT_INDEX.index_name, vi.RECALL_CHECK_FAILED)
    before = engine.failed_builds()
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.cache_bytes, ch.graph_bytes = 1000, {SCOPE: 801}

    await build.run_once()

    counts = engine.failed_builds()
    assert ch.state().build == vi.HELD
    assert counts[recall] == before.get(recall, 0)
    assert {reason for index, reason in counts if index == DOCUMENT_INDEX.index_name} == {
        vi.RECALL_CHECK_FAILED,
        vi.MATERIALIZE_FAILED,
    }


async def test_a_build_held_for_room_an_index_built_again_gives_back_goes_on(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget counts every ready index, among them a stale one whose turn comes
    later in the pass and builds it again. The build held for its graph takes the
    check again on the next pass, with no reset of its own, in the slot the org's bound
    leaves beside the index built again."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 2)
    early, late = (ORG, "a"), (ORG, "b")  # the turns of one pass, in the order of the read
    ch.add(1, scope=early)
    ch.method(vi.HNSW, scope=early)
    ch.settling(scope=early)  # a build at its checks
    ch.add(7, scope=late)
    ch.method(vi.HNSW, scope=late)
    ch.ready(scope=late, age_s=vi.STAMP_FRESH_SECONDS + 1, graph_bytes=700)
    ch.rows[late]["reset"] = 9  # an erasure reset it: it is built again
    ch.cache_bytes, ch.graph_bytes = 1000, {early: 300, late: 700}

    await build.run_once()
    assert ch.state(early).build == vi.HELD and ch.state(late).build == vi.BUILDING
    ch.staging_parts = 2  # the staging merges of the index built again take their time
    ch.elapse(60)
    await build.run_once()

    state = ch.state(early)
    assert _swapped(ch, early) and "reason" not in state.detail
    assert _written_of(ch, "a") == [vi.HELD, vi.BUILDING, vi.BUILDING]
    # The index built again finds the budget taken: the two never are ready together.
    for _ in range(4):
        ch.elapse(300)
        await build.run_once()
    assert ch.state(late).build == vi.HELD and ch.state(early).build == vi.READY
    assert ch.state(late).detail["graph_bytes"] == 700
    assert vi.READY not in _written_of(ch, "b")


async def test_two_builds_that_together_pass_the_budget_are_not_both_ready(
    ch: _CH,
) -> None:
    """Each graph fits alone and the two do not: the first to reach its checks is
    ready, the other is held and stays held, unwritten, on every pass while the first
    is ready, and goes on once the first is turned off: no search reads its graph any
    more."""
    first, second = (ORG, "a"), (ORG, "b")
    for scope in (first, second):
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)
        ch.settling(scope=scope)
    ch.cache_bytes, ch.graph_bytes = 1000, {first: 500, second: 500}

    for _ in range(3):
        await build.run_once()
        ch.elapse(60)
        assert ch.state(first).build in (vi.BUILDING, vi.READY)
        assert ch.state(second).build == vi.HELD
    assert ch.state(first).build == vi.READY and _written_of(ch, "b") == [vi.HELD]
    ch.method(vi.BRUTE_FORCE, scope=first)
    await build.run_once()

    assert ch.state(first).build == vi.OFF and _swapped(ch, second)
    assert "reason" not in ch.state(second).detail
    await _until(ch, vi.READY, step_s=30, scope=second)


@pytest.mark.parametrize("stale", ["a", "b"])
async def test_a_stale_index_keeps_its_room_in_the_budget_while_it_catches_up(
    ch: _CH, stale: str
) -> None:
    """An index that has been ready says `ready` again when its catch-up ends, with no
    budget check. Its graph is the one it had, so the row that says `building` in
    between still takes its room: a build held for that room stays held, whether its
    turn comes before the stale index's or after it."""
    # The turns of one pass come in the order of the read: `a`, then `b`.
    building, caught_up = (ORG, "b" if stale == "a" else "a"), (ORG, stale)
    ch.add(1, scope=building)
    ch.method(vi.HNSW, scope=building)
    ch.settling(scope=building)  # a build at its checks
    ch.add(7, scope=caught_up)
    ch.method(vi.HNSW, scope=caught_up)
    ch.ready(scope=caught_up, age_s=vi.STAMP_FRESH_SECONDS + 1, graph_bytes=700)
    ch.add(8, scope=caught_up)  # written while nobody vouched
    ch.cache_bytes, ch.graph_bytes = 1000, {building: 300, caught_up: 700}

    await build.run_once()
    assert (ch.state(building).build, ch.state(caught_up).build) == (vi.HELD, vi.BUILDING)
    assert set(_doc(8)) <= set(ch.index[caught_up])
    for _ in range(3):
        ch.elapse(60)
        await build.run_once()
        assert (ch.state(building).build, ch.state(caught_up).build) == (vi.HELD, vi.READY)

    assert _written_of(ch, building[1]) == [vi.HELD]
    assert _written_of(ch, caught_up[1])[:3] == [vi.BUILDING, vi.BUILDING, vi.READY]


async def test_an_index_being_built_again_takes_no_room_in_the_budget(ch: _CH) -> None:
    """The budget counts the graphs of ready indexes. One that a reset sent back to
    `building` earlier in the pass no longer counts, so it cannot hold a namespace
    whose own graph fits."""
    first = (ORG, "a")  # ready indexes take their turn first, in the order of the read
    ch.add(7, scope=first)
    ch.method(vi.HNSW, scope=first)
    ch.ready(scope=first, graph_bytes=700)
    ch.rows[first]["reset"] = 9  # an erasure reset it: it is built again
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()  # a build at its checks
    ch.cache_bytes, ch.graph_bytes = 1000, {first: 700, SCOPE: 300}

    await build.run_once()

    assert ch.state(first).build == vi.BUILDING
    assert _swapped(ch) and "reason" not in ch.state().detail


async def test_a_ready_graph_past_the_budget_keeps_serving_and_holds_new_builds(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An index that has been ready keeps its room when its graphs grow past the
    budget: it stays ready and vouched for with its new figure, the pass's used bytes
    pass the budget, and a new build at its checks is held."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready(graph_bytes=100)
    later = (ORG, "later")  # its turn comes after the ready index's
    _eligible(ch, later)
    ch.settling(scope=later)
    monkeypatch.setattr(settings, BUDGET, 1000)
    ch.graph_bytes = {SCOPE: 1001, later: 1}

    await build.run_once()

    state = ch.state()
    assert (state.build, state.build_age_ms) == (vi.READY, 0) and _vouched(state)
    assert state.detail["graph_bytes"] == 1001
    assert ch.state(later).build == vi.HELD
    levels = budget.levels()[DOCUMENT_INDEX.index_name]
    assert (levels.limit, levels.used) == (1000, 1001)


async def test_an_observed_growth_inside_the_band_replaces_the_model(ch: _CH) -> None:
    """Before the first recall read the build measures the cache's growth while one
    candidate read loads the graphs, on the replica that answered it. Within the band
    of the model it is the graph's count, kept while the parts stay as they are."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.graph_bytes = {SCOPE: 1000}
    ch.cache_used, ch.load_growth = 5000, 1100

    await build.run_once()

    d = ch.state().detail
    assert _swapped(ch)
    assert (d["graph_bytes"], d["loaded_by"]) == (1100, budget.OBSERVED)
    probe, nearest = repo.LOAD_PROBE_STAGING, repo.NEAREST_KEYS_STAGING
    probes = [c for c in ch.calls if c[1] == probe]
    reads = [i for i, c in enumerate(ch.calls) if c[1] in (probe, nearest)]
    assert len(probes) == 1 and ch.calls[reads[0]][1] == probe
    # The index table's parts are the ones moved in: the measurement stays, and
    # nothing loads again.
    await _until(ch, vi.READY, step_s=30)
    d = ch.state().detail
    assert (d["graph_bytes"], d["loaded_by"]) == (1100, budget.OBSERVED)
    assert len([c for c in ch.calls if c[1] == probe]) == 1
    # A merge that changes the parts sends the count back to the model.
    ch.graph_bytes = {SCOPE: 900}
    await build.run_once()
    d = ch.state().detail
    assert (d["graph_bytes"], d["loaded_by"]) == (900, budget.BLOCK_CAPACITY)


@pytest.mark.parametrize("growth", [2000, 0])
async def test_a_growth_outside_the_band_keeps_the_model(ch: _CH, growth: int) -> None:
    """A growth past the band is another load's or an eviction's: the model counts and
    the disagreement is counted. No growth is a graph loaded already: nothing to count."""
    budget.reset_levels()
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.graph_bytes = {SCOPE: 1000}
    ch.cache_used, ch.load_growth = 5000, growth

    await build.run_once()

    d = ch.state().detail
    assert _swapped(ch)
    assert (d["graph_bytes"], d["loaded_by"]) == (1000, budget.BLOCK_CAPACITY)
    expected = {DOCUMENT_INDEX.index_name: 1} if growth else {}
    assert budget.disagreed() == expected


async def test_an_observed_growth_past_the_budget_holds_the_build(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model fits and the measured growth, inside the band, does not: the build is
    held at the measured figure."""
    monkeypatch.setattr(settings, BUDGET, 1050)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.graph_bytes = {SCOPE: 1000}
    ch.cache_used, ch.load_growth = 5000, 1100

    await build.run_once()

    d = ch.state().detail
    assert ch.state().build == vi.HELD
    assert (d["graph_bytes"], d["loaded_by"], d["limit"]) == (1100, budget.OBSERVED, BUDGET)


async def test_a_held_build_records_each_new_figure_of_its_graphs(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held build's row follows its figure under the same setting: a model that
    merges changed, and the growth the load measured once the model fit. That growth
    still refused, the next pass reads the observed figure and stays held, where the
    model would fit and a load of the graph, cached by then, would measure nothing."""
    monkeypatch.setattr(settings, BUDGET, 1050)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.graph_bytes = {SCOPE: 1100}
    await build.run_once()
    held = ch.state()
    assert (held.build, held.detail["limit"], held.detail["graph_bytes"]) == (vi.HELD, BUDGET, 1100)
    ch.graph_bytes = {SCOPE: 1060}  # merges changed the parts
    await build.run_once()
    assert ch.state().detail["graph_bytes"] == 1060
    ch.graph_bytes = {SCOPE: 1000}
    ch.cache_used, ch.load_growth = 5000, 1100

    await build.run_once()

    state = ch.state()
    assert (state.build, state.detail["limit"]) == (vi.HELD, BUDGET)
    assert (state.detail["graph_bytes"], state.detail["loaded_by"]) == (1100, budget.OBSERVED)
    written = _written_of(ch, NS)
    ch.load_growth = 0  # the graph is cached now
    for _ in range(2):
        ch.elapse(60)
        await build.run_once()
    assert ch.state().build == vi.HELD and _written_of(ch, NS) == written
    assert len([c for c in ch.calls if c[1] == repo.LOAD_PROBE_STAGING]) == 1
    assert [c for c in ch.calls if c[1] == repo.NEAREST_KEYS_STAGING] == []


@pytest.mark.parametrize("value", [vi.BUILDING, vi.HELD, vi.FAILED])
async def test_a_build_row_of_the_release_before_the_staging_table_begins_again(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """A release before the staging table built in the index table itself. Its row of
    a build not yet ready names no staging table: in the middle of a build, held for
    the memory budget, or failed for the index cache with the sum of every graph of
    the deployment. The build begins again in the staging table, the old figures leave
    the row, and the turn after the wait drops the index table's rows."""
    reasons = _counted(monkeypatch)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.index[SCOPE] = _doc(1)
    old = {"reset": 0, "model": MODEL, "width": WIDTH, "phase": "settle", "graph_bytes": 5000}
    if value == vi.HELD:
        old.update(reason=vi.REASON_BUDGET, limit=BUDGET, loaded_by="block")
    elif value == vi.FAILED:
        old.update(reason=vi.CACHE_TOO_SMALL, cache_bytes=1000)
    ch.rows[SCOPE].update(build=value, build_detail=json.dumps(old), build_age_ms=30_000)
    ch.times[SCOPE] = {vi.STARTED_AT: 700_000, vi.DROPPED_AT: 690_000}

    await build.run_once()

    assert ch.written() == [vi.BUILDING] and reasons == [vi.BEGAN_STAGING]
    assert ch.builds[0][1] == {
        "reset": 0,
        "model": MODEL,
        "width": WIDTH,
        "method": vi.HNSW,
        "phase": vi.PHASE_DROP,
        "began": vi.BEGAN_STAGING,
        vi.STAGING: True,
        vi.SERVING: vi.BRUTE_FORCE,
        vi.STAMPED: True,
    }
    assert _drops(ch) == 0  # a search may still read the index under the row it read
    await _until(ch, vi.READY, step_s=120)
    assert _drops(ch) == 1 and sorted(ch.index[SCOPE]) == sorted(_doc(1))


async def test_an_unread_budget_writes_nothing_for_a_build_at_its_checks(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: with no cache size to take 80% of, no build is called ready, held
    or begun, and the pass notes the failure."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.add(2, scope=(ORG, "new"))
    ch.method(vi.HNSW, scope=(ORG, "new"))
    ch.cache_bytes = 0

    outcome = await build.run_once()

    assert {value for value, _, _ in ch.builds} == {vi.BUILDING}  # the checks wait
    assert outcome.get("waiting") == 1 and ch.state((ORG, "new")).build == ""
    checks = (repo.NEAREST_KEYS_STAGING, repo.LOAD_PROBE_STAGING)
    assert [c for c in ch.calls if c[1] in checks] == []


def _eligible(ch: _CH, *scopes: tuple[str, str]) -> None:
    for scope in scopes:
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)


async def test_builds_in_flight_are_bounded_per_deployment_and_per_org(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five new builds of two orgs: two begin, one an org, and the others write
    `queued` once, naming the bound that keeps them, and not again while it does."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    scopes = [(ORG, "a"), (ORG, "b"), (ORG, "c"), ("o2", "a"), ("o2", "b")]
    _eligible(ch, *scopes)

    await build.run_once()

    built = {s: ch.state(s) for s in scopes}
    assert [s for s, st in built.items() if st.build == vi.BUILDING] == [(ORG, "a"), ("o2", "a")]
    queued = {s: st.detail["limit"] for s, st in built.items() if st.build == vi.QUEUED}
    assert queued == dict.fromkeys(
        [(ORG, "b"), (ORG, "c"), ("o2", "b")], "vector_index_builds_in_flight_per_org"
    )
    assert all(vi.QUEUED_AT in st.ages_ms for st in built.values() if st.build == vi.QUEUED)
    writes = len(ch.builds)
    ch.elapse(10)
    await build.run_once()
    assert [b for b in ch.builds[writes:] if b[0] == vi.QUEUED] == []
    # A larger per-org bound leaves the deployment's binding: the queued rows say so.
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 8)
    await build.run_once()
    for scope in [(ORG, "b"), (ORG, "c"), ("o2", "b")]:
        assert ch.state(scope).detail["limit"] == "vector_index_builds_in_flight"
    assert [b[0] for b in ch.builds[writes:]].count(vi.QUEUED) == 3


async def test_the_oldest_queued_build_takes_the_next_free_slot(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 1)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    _eligible(ch, (ORG, "a"))
    await build.run_once()
    _eligible(ch, (ORG, "z"))
    await build.run_once()
    ch.elapse(30)
    _eligible(ch, (ORG, "b"))
    await build.run_once()
    assert ch.state((ORG, "z")).build == ch.state((ORG, "b")).build == vi.QUEUED
    assert ch.state((ORG, "z")).ages_ms[vi.QUEUED_AT] > ch.state((ORG, "b")).ages_ms[vi.QUEUED_AT]

    for _ in range(12):
        ch.elapse(60)
        await build.run_once()
        if ch.state((ORG, "a")).build == vi.READY:
            break
    assert ch.state((ORG, "a")).build == vi.READY
    assert ch.state((ORG, "z")).build == vi.QUEUED  # the slot was counted before `a` was ready
    await build.run_once()
    assert (ch.state((ORG, "z")).build, ch.state((ORG, "b")).build) == (vi.BUILDING, vi.QUEUED)


def _slots_taken(ch: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both build slots are held by two builds of another org."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 2)
    for scope in (("o2", "a"), ("o2", "b")):
        _eligible(ch, scope)
        ch.begun(scope=scope)
        ch.times[scope][vi.STARTED_AT] = 0  # it may not drop yet: it stays in flight


async def test_a_held_build_whose_fit_comes_back_waits_held_for_a_slot(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held build holds no slot. Once it fits it goes on to the recall check only
    in a free slot, so a check the pass cuts, which leaves it `building`, never runs
    one build more than the bound. With every slot taken it stays held, its row
    written once to name the bound in flight in place of the memory budget."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.cache_bytes, ch.graph_bytes = 1000, {SCOPE: 801}
    await build.run_once()
    assert ch.state().build == vi.HELD
    _slots_taken(ch, monkeypatch)
    ch.cache_bytes = 2000

    for _ in range(2):
        await build.run_once()

    assert _written_of(ch, NS) == [vi.HELD, vi.HELD]
    d = ch.state().detail
    assert (d["limit"], d["graph_bytes"]) == ("vector_index_builds_in_flight", 801)
    reads = (repo.NEAREST_KEYS_STAGING, repo.LOAD_PROBE_STAGING)
    assert [c for c in ch.calls if c[1] in reads] == []
    ch.method(vi.BRUTE_FORCE, scope=("o2", "a"))  # a slot frees
    await build.run_once()
    assert _written_of(ch, NS)[:3] == [vi.HELD, vi.HELD, vi.BUILDING] and _swapped(ch)
    assert "limit" not in ch.state().detail


@pytest.mark.parametrize("build_value", [vi.HELD, vi.FAILED])
@pytest.mark.parametrize("unread", [False, True])
async def test_a_purge_of_a_held_or_failed_build_drops_its_copies_with_every_slot_taken(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, build_value: str, unread: bool
) -> None:
    """Writers copy rows into a held or a failed build, which has never been ready. A
    purge request newer than its start begins the build again once that start is an
    audit period old, with both slots taken or the budget unread, and a later turn
    drops the partition: the copies of the purged rows outlive the request by at most
    an audit period and the waits before the drop."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.settling()
    ch.index[SCOPE] = list(ch.staging[SCOPE])  # the writers' copies
    detail = json.loads(ch.rows[SCOPE]["build_detail"])
    detail.update(reason=vi.REASON_BUDGET if build_value == vi.HELD else vi.RECALL_CHECK_FAILED)
    ch.rows[SCOPE].update(build=build_value, build_detail=json.dumps(detail))
    _slots_taken(ch, monkeypatch)
    if unread:
        ch.cache_bytes = 0
    ch._row(SCOPE)["purge_age_ms"] = 0
    ch.times[SCOPE][vi.STARTED_AT] = vi.AUDIT_SECONDS * 1000

    await build.run_once()

    assert ch.state().build == vi.BUILDING and reasons == [vi.BEGAN_PURGE]
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    for scope in (("o2", "a"), ("o2", "b")):
        ch.times[scope][vi.STARTED_AT] = 0
    await build.run_once()
    assert _drops(ch) == 1 and not ch.index.get(SCOPE)


async def test_a_held_build_begun_again_by_a_reset_drops_its_copies_with_every_slot_taken(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new reset of a held build begins it at once: queued, it would keep copies
    that no writer adds to and no purge request reaches until a slot frees."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.settling()
    ch.rows[SCOPE]["build"] = vi.HELD
    _slots_taken(ch, monkeypatch)
    ch.rows[SCOPE]["reset"] = 9

    await build.run_once()

    assert ch.state().build == vi.BUILDING and ch.state().detail["reset"] == 9
    assert vi.QUEUED not in _written_of(ch, NS)


async def test_a_rebuild_of_an_index_that_has_been_ready_takes_no_slot(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure's reset of a ready index begins its build at once, with every slot
    taken: it answers the erasure, and is never kept waiting."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 1)
    _eligible(ch, (ORG, "a"))
    await build.run_once()
    assert ch.state((ORG, "a")).build == vi.BUILDING
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    ch.rows[SCOPE]["reset"] = 9  # an erasure reset it

    await build.run_once()

    assert ch.state().build == vi.BUILDING and ch.state().detail["reset"] == 9


async def test_a_recall_check_below_the_floor_fails_with_the_value(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each read of the check allows its own `LIMIT` past the search ceiling: a graph
    read capped under it would be the exact scan, and pass any graph."""
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", 100)
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.blind_index = True

    await _until(ch, vi.FAILED, step_s=120)

    d = ch.state().detail
    assert (d["reason"], d["checked_recall"]) == (vi.RECALL_CHECK_FAILED, 0.0)
    searched = [c for c in ch.calls if c[1] == repo.NEAREST_KEYS_STAGING]
    assert len(searched) == 6  # every stored vector, up to thirty
    assert searched[0][3] == {
        "vector_search_with_rescoring": 1,
        "hnsw_candidate_list_size_for_search": settings.vector_hnsw_ef_search,
        "max_limit_for_vector_search_queries": vi.CANDIDATE_COUNT,
        "max_execution_time": vi.VERIFY_READ_SECONDS,
        "timeout_overflow_mode": "throw",
    }
    # Each asks for the candidates of a search's default page and keeps its page and
    # the spare keys of them, without the vector's own chunk.
    params = searched[0][2]
    assert (params["c"], params["k"]) == (vi.CANDIDATE_COUNT, 20)
    assert (params["of_uri"], params["of_idx"], params["of_v"]) == _doc(1)[0]
    # The vector is named by its key: none is read into the process or sent from it.
    sent = [p for kind, _, p, _ in ch.calls if kind == "read"]
    assert not any("q" in p or "embedding" in p for p in sent)


async def test_a_stale_index_is_not_sent_through_the_checks_again(ch: _CH) -> None:
    """Nothing the time without a stamp can change is the checks': a missing row is the
    catch-up's and a dead row the audit's. So an index that was ready is not failed by
    a cache that other namespaces filled since, nor by dead rows that take a sampled
    vector's candidates: it catches up, is counted, and says `ready` again."""
    ch.add(*range(100, 200))
    ch.method(vi.HNSW)
    ch.ready(age_s=vi.STAMP_FRESH_SECONDS + 1)
    ch.add(*range(20), live=False)  # 40 retired rows, under the dead-row bound
    ch.index[SCOPE] += [key for n in range(20) for key in _doc(n)]
    ch.blind_index = True  # a recall check would read 0.0
    ch.cache_bytes, ch.graph_bytes = 1000, {SCOPE: 900}  # a budget check would hold it

    await build.run_once()

    state = ch.state()
    assert ch.written() == [vi.READY] and _drops(ch) == 0
    assert (state.detail["missing"], state.detail["dead"]) == (0, 40)
    assert "reason" not in state.detail and "phase" not in state.detail
    assert state.ages_ms[vi.AUDITED_AT] == 0 and state.ages_ms[vi.READY_AT] >= 600_000
    checks = (repo.NEAREST_KEYS_STAGING, repo.EXACT_NEIGHBOURS_STAGING, repo.LOAD_PROBE_STAGING)
    assert [c for c in ch.calls if c[1] in checks] == []
    # The parts and the one candidate read, as every pass that vouches runs them.
    assert len([c for c in ch.calls if c[1] == WARM]) == 1
    assert state.detail["graph_bytes"] == 900


def _cut_after_two_vectors(ch: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pass's budget is spent once it searched two sampled vectors."""
    clock = ManualClock()
    monkeypatch.setattr(engine.time, "monotonic", clock.monotonic)
    ch.after_search = lambda: clock.advance(60)


def _searched(ch: _CH) -> list[tuple[str, int]]:
    """The keys the recall checks searched the staging table's graphs for."""
    nearest = repo.NEAREST_KEYS_STAGING
    return [(c[2]["of_uri"], c[2]["of_idx"]) for c in ch.calls if c[1] == nearest]


async def test_a_recall_check_cut_by_the_budget_goes_on_in_the_next_pass(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check searches thirty vectors, two statements each. A pass whose budget
    runs out between two of them writes the keys still to search and what the others
    found, and the next pass goes on with those keys: no vector is searched twice."""
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.settling()
    _cut_after_two_vectors(ch, monkeypatch)
    keys = [list(key) for key in sorted(ch.staging[SCOPE])]

    await build.run_once()
    state = ch.state()
    assert state.build == vi.BUILDING
    assert state.detail["recall"] == {"left": keys[2:], "hits": 10, "wanted": 10}
    await build.run_once()
    assert ch.state().detail["recall"] == {"left": keys[4:], "hits": 20, "wanted": 20}
    await build.run_once()

    state = ch.state()
    assert _swapped(ch) and state.detail["checked_recall"] == 1.0
    assert "recall" not in state.detail and "counted" not in state.detail
    assert _searched(ch) == [(uri, idx) for uri, idx, _ in keys]
    assert len([c for c in ch.calls if c[1] == repo.EXACT_NEIGHBOURS_STAGING]) == 6
    # One sample, and before each pass that went on, one read of the keys it kept.
    assert len([c for c in ch.calls if c[1] == repo.SAMPLE_STAGING]) == 1
    assert [c[2]["keys"] for c in ch.calls if c[1] == repo.HELD_KEYS_STAGING] == [
        [tuple(key) for key in keys[2:]],
        [tuple(key) for key in keys[4:]],
    ]


def test_a_kept_sample_that_is_not_one_reads_as_none() -> None:
    """A `detail` whose kept sample is not the keys and the two sums starts the check
    with a new sample, as a `detail` that is not a JSON object starts the build."""
    kept = {"left": [["doc://a", 0, 1], ["doc://b", 3, 2]], "hits": 7, "wanted": 10}
    assert vi.kept_sample(kept, docs.parse_key) == ([("doc://a", 0, 1), ("doc://b", 3, 2)], 7, 10)
    for other in (None, ["doc://a"], {}, {"left": [["doc://a", 0]], "hits": 1, "wanted": 1}):
        assert vi.kept_sample(other, docs.parse_key) == ([], 0, 0)


async def test_a_chunk_written_between_two_passes_of_a_check_changes_no_sampled_vector(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check scores one sample, drawn once. A chunk written while the check waits for
    its next pass would stand among the keys of a second draw, so the passes that
    follow search the keys the first one kept: each once, and none of another sample."""
    ch.add(2, 3, 4)
    ch.method(vi.HNSW)
    ch.settling()
    _cut_after_two_vectors(ch, monkeypatch)

    await build.run_once()
    sampled = sorted(ch.staging[SCOPE])
    assert ch.state().detail["recall"]["left"] == [list(key) for key in sampled[2:]]
    ch.add(1)  # a document whose keys come before every sampled one
    ch.staging[SCOPE] += _doc(1)
    await _until(ch, vi.READY)

    assert ch.state().detail["checked_recall"] == 1.0
    assert _searched(ch) == [key[:2] for key in sampled]
    assert len([c for c in ch.calls if c[1] == repo.SAMPLE_STAGING]) == 1


async def test_a_kept_key_the_index_no_longer_holds_starts_the_check_over(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check whose kept keys are not all in the index it reads draws a new sample and
    scores all of it: no `ready` row is written from the vectors a cut check had
    scored, and no sum holds vectors of two samples."""
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.settling()
    _cut_after_two_vectors(ch, monkeypatch)

    await build.run_once()
    assert ch.state().build == vi.BUILDING and len(_searched(ch)) == 2
    # The staging table, as the next pass reads it, holds the first document's keys only.
    ch.staging[SCOPE] = _doc(1)
    ch.chunks[SCOPE] = dict.fromkeys(_doc(1), True)
    await build.run_once()

    state = ch.state()
    assert _swapped(ch) and state.detail["checked_recall"] == 1.0
    assert "recall" not in state.detail
    assert _searched(ch)[2:] == [key[:2] for key in _doc(1)]
    assert len([c for c in ch.calls if c[1] == repo.SAMPLE_STAGING]) == 2


async def test_a_cut_check_goes_on_with_a_sample_that_holds_a_key_twice(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that landed after the walk counted its range gives the index a key twice,
    and the sample both rows. The index holds every kept key, so a check cut before
    that key goes on with the keys it kept: it draws no second sample, and ends."""
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.settling()
    ch.staging[SCOPE].append(_doc(3)[0])
    _cut_after_two_vectors(ch, monkeypatch)
    sampled = sorted(ch.staging[SCOPE])
    assert sampled[4] == sampled[5] == _doc(3)[0]

    await build.run_once()
    assert ch.state().detail["recall"]["left"] == [list(key) for key in sampled[2:]]
    await build.run_once()
    assert ch.state().detail["recall"]["left"] == [list(key) for key in sampled[4:]]
    await build.run_once()
    assert ch.state().detail["recall"]["left"] == [list(key) for key in sampled[6:]]
    await build.run_once()

    assert _swapped(ch) and ch.state().detail["checked_recall"] == 1.0
    assert _searched(ch) == [key[:2] for key in sampled]
    assert len([c for c in ch.calls if c[1] == repo.SAMPLE_STAGING]) == 1


def test_a_pass_and_the_wait_after_it_end_inside_a_stamps_freshness() -> None:
    """A ready index is stamped by one pass and read at the start of the next. The
    supervisor cuts a pass at its deadline and waits the interval, so the two together
    are shorter than a stamp stays fresh, with the longest statement to spare."""
    row = next(w for w in registry._WORKERS if w.name == build.WORKER)
    assert row.cadence_seconds() == engine.PASS_INTERVAL_SECONDS
    deadline = registry.pass_deadline_seconds(build.WORKER)
    assert deadline == engine.MAX_PASS_SECONDS
    assert engine.MAX_PASS_SECONDS + row.cadence_seconds() < vi.STAMP_FRESH_SECONDS
    longest = max(vi.FILL_TIME_LIMIT_SECONDS, repo.FILL_SECONDS, vi.VERIFY_READ_SECONDS)
    assert engine.MAX_PASS_SECONDS + row.cadence_seconds() + longest <= vi.STAMP_FRESH_SECONDS
    assert engine.PASS_BUDGET_SECONDS + longest < engine.MAX_PASS_SECONDS


async def test_a_stale_index_takes_its_turn_after_the_fresh_ones(ch: _CH) -> None:
    """A fresh stamp is renewed before a stale index is walked: the walk may use the
    pass's budget, and the indexes a search trusts must not wait behind it."""
    stale, fresh = (ORG, "a"), (ORG, "b")
    for scope in (stale, fresh):
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)
    ch.ready(scope=stale, age_s=vi.STAMP_FRESH_SECONDS + 1)
    ch.ready(scope=fresh, age_s=vi.STAMP_FRESH_SECONDS)

    await build.run_once()

    assert [p["ns"] for p in ch.statements("INSERT INTO loom.chunk_vector_state")] == ["b", "a"]


async def test_each_long_statement_runs_under_its_own_time_limit(ch: _CH) -> None:
    """The client drops a read at its class deadline and a write at its own, whatever
    `max_execution_time` the statement carries, unless a scope names another. The
    fill, the swap of a partition, the counts and the reads of the graph each open one
    of their own limit."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    await _until(ch, vi.READY)
    await build.run_once()  # the pass that vouches: one candidate read

    assert ch.scoped[repo.FILL_STAGING] == repo.FILL_SETTINGS["max_execution_time"] == 100
    # The swap is stamped as a fill, and stops as a fill statement does.
    assert ch.scoped[REPLACE] == vi.FILL_SECONDS == repo.FILL_SECONDS
    assert ch.scoped[repo.COUNTS_TAIL] == repo.COUNTS_SETTINGS["max_execution_time"] == 120
    assert ch.scoped[WARM] == vi.VERIFY_READ_SECONDS
    assert ch.scoped[repo.NEAREST_KEYS_STAGING] == vi.VERIFY_READ_SECONDS
    # A statement with no limit of its own runs under the class deadline.
    assert ch.scoped[S.write_build] == ch.scoped[repo.MISSING_STAGING] == 0.0
    assert ch.scoped[MATERIALIZE] == 0.0
    assert statement_timeout_var.get() == 0.0


@pytest.mark.parametrize("left", ["ready", "turned_off", "orphan"])
async def test_a_stopped_pass_writes_no_stamp_and_drops_nothing(ch: _CH, left: str) -> None:
    """A pass the supervisor stopped, or whose process no longer holds a fresh lease,
    may be acting on rows another process has replaced: it writes no `build` row and
    drops no partition."""
    ch.add(1)
    if left == "ready":
        ch.method(vi.HNSW)
        ch.ready()
    elif left == "turned_off":
        ch.ready(fill_started_at=3600)
        ch.method(vi.BRUTE_FORCE)
    else:
        ch.index[SCOPE] = _doc(1)
    ctx = pass_context.begin(build.WORKER)
    ctx.stopped.set()

    try:
        with pytest.raises(pass_context.PassStopped):
            await build.run_once()
    finally:
        pass_context.clear()

    assert ch.builds == [] and _drops(ch) == 0
    assert ch.index[SCOPE] == _doc(1)


def test_recall_is_the_share_of_the_exact_neighbours_found() -> None:
    assert vi.neighbours_found({1: 0.1, 2: 0.2, 3: 0.4}, {1: 0.1, 2: 0.2, 9: 0.3}) == (2, 3)
    assert vi.neighbours_found({4: 0.1}, {4: 0.1, 5: 0.2}) == (1, 2)
    assert vi.neighbours_found({}, {}) == (0, 0)
    assert vi.neighbours_found({}, {1: 0.1}) == (0, 1)
    assert vi.recall(3, 5) == 3 / 5
    assert vi.recall(0, 0) == 1.0


def test_a_found_key_as_near_as_the_farthest_exact_neighbour_stands_for_one() -> None:
    """Chunks at one distance tie, and which of them the graph returns and the exact
    scan names is each statement's own choice once there are more of them than a read
    has candidates. A found key at the distance of the farthest exact neighbour is as
    good a neighbour as the one the scan named."""
    # More copies of one vector than candidates: no found key is one the scan named.
    copies = {f"copy-{n}": 0.0 for n in range(10)}
    others = {f"copy-{n}": 0.0 for n in range(500, 520)}
    assert vi.neighbours_found(others, copies) == (10, 10)
    assert vi.neighbours_found(dict(list(others.items())[:4]), copies) == (4, 10)
    # A nearer exact neighbour is found by its key alone: the ties stand for the
    # exact neighbours at their own distance, not for one the index missed.
    exact = {"near": 0.1, "tie-1": 0.5, "tie-2": 0.5}
    ties = {"tie-7": 0.5, "tie-8": 0.5, "tie-9": 0.5}
    assert vi.neighbours_found(ties, exact) == (2, 3)
    assert vi.neighbours_found({"near": 0.1, **ties}, exact) == (3, 3)
    assert vi.neighbours_found({"near": 0.1, "tie-1": 0.5, "far": 0.6}, exact) == (2, 3)
    # A key farther than every exact neighbour stands for none.
    assert vi.neighbours_found({"far": 0.6, "farther": 0.9}, exact) == (0, 3)


async def test_a_ready_build_is_vouched_for_each_pass(ch: _CH) -> None:
    """Verify: the parts, one candidate read with a stored vector, and the row
    written again, with every time of the build carried over."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready(age_s=70)
    ch.graph_bytes[SCOPE] = 77

    assert await build.run_once() == {vi.READY: 1, "swept": 0}

    assert ch.written() == [vi.READY] and ch.state().build_age_ms == 0
    assert ch.builds[0][2] == [] and ch.state().detail["graph_bytes"] == 77
    assert ch.statements("INSERT INTO loom.chunk_vector_state")[0]["keep"] == list(vi.ROW_TIMES)
    (read,) = [c for c in ch.calls if c[1] == WARM]
    assert (read[2]["of_uri"], read[2]["of_idx"], read[2]["of_v"]) == _doc(1)[0]
    assert read[3]["max_execution_time"] == vi.VERIFY_READ_SECONDS
    assert ch.statements("INSERT INTO loom.chunk_vectors") == [] and _drops(ch) == 0
    audit = (repo.MISSING, repo.COUNTS, repo.COUNTS_TAIL)
    assert [c for c in ch.calls if c[1] in audit] == []  # no audit yet


async def test_a_heartbeat_below_the_migration_newer_than_the_stamp_rebuilds(ch: _CH) -> None:
    """A process below the migration writes chunks with no index row and erases
    without the drop. While one is live nothing is vouched for; once it is gone, an
    index it beat after is built again."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready(age_s=60)
    ch.below = (5_000, True)

    await build.run_once()
    assert ch.builds == []  # live: no stamp, no build
    ch.elapse(120)
    ch.below = (125_000, False)  # its last beat is older than the stamp was: 180 s
    await build.run_once()

    assert ch.written()[0] == vi.BUILDING and ch.builds[0][1]["phase"] == vi.PHASE_DROP
    assert vi.READY not in ch.written()
    # A beat older than the stamp is one the index was verified after.
    ch.ready(age_s=60)
    ch.builds.clear()
    ch.below = (61_000, False)
    await build.run_once()
    assert ch.written() == [vi.READY]


async def test_an_unreadable_fleet_writes_no_stamp(ch: _CH) -> None:
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    ch.below = RuntimeError("the fleet cannot be read")

    with pytest.raises(RuntimeError):
        await build.run_once()
    assert ch.builds == []


async def test_a_stamp_older_than_ten_minutes_catches_up_first(ch: _CH) -> None:
    """Nobody vouched for the index while the worker was away, so a chunk may be
    missing: the catch-up walk runs before the row says `ready` again."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(age_s=601)
    ch.add(3)  # written while nobody audited

    await build.run_once()

    assert ch.written()[0] == vi.BUILDING and ch.builds[0][1]["phase"] == vi.PHASE_CATCH_UP
    assert _drops(ch) == 0 and set(_doc(3)) <= set(ch.index[SCOPE])
    await build.run_once()
    state = ch.state()
    assert state.build == vi.READY
    assert state.ages_ms[vi.READY_AT] >= 600_000  # it keeps the time it was first ready
    assert state.ages_ms[vi.AUDITED_AT] == 0 and state.detail["dead"] == 0
    assert "phase" not in state.detail and "cursor" not in state.detail
    # The audit row counts what the catch-up copied, in the walk before the one that
    # found nothing missing.
    assert state.detail["missing"] == 2 and "inserted" not in state.detail
    ch.audit_due()
    await build.run_once()
    assert ch.state().detail["missing"] == 0  # the count is of one audit


async def test_a_stale_catch_up_cut_by_the_budget_counts_every_row_it_copied(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A catch-up walk that copied rows and ran out of budget goes on from its cursor
    in the next pass, and is followed by another from the first address: the index is
    `ready` only after a walk that copied nothing, and its audit row counts the rows
    of every walk since the last one."""
    _batch(monkeypatch, 2)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(age_s=vi.STAMP_FRESH_SECONDS + 1)
    ch.add(3, 4, 5)  # written while nobody vouched
    clock = ManualClock()
    monkeypatch.setattr(engine.time, "monotonic", clock.monotonic)
    ch.after_fill = lambda: clock.advance(1000)

    await build.run_once()  # copies one batch, then the budget is spent
    state = ch.state()
    assert state.build == vi.BUILDING and state.detail["cursor"] == "doc://003"
    assert sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2) + _doc(3))
    ch.after_fill = None
    await build.run_once()  # copies the rest, from the cursor
    state = ch.state()
    assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_CATCH_UP)
    assert (state.detail["cursor"], state.detail["inserted"]) == ("", 6)
    assert sorted(ch.index[SCOPE]) == sorted(key for n in range(1, 6) for key in _doc(n))
    counts = (repo.COUNTS, repo.COUNTS_TAIL)
    held = len(ch.calls)
    await build.run_once()

    state = ch.state()
    assert state.build == vi.READY and state.detail["missing"] == 6
    # The walk that ends the catch-up starts at the first address and copies nothing.
    after = [(sql, p) for _, sql, p, _ in ch.calls[held:] if sql in (repo.FILL, *counts)]
    assert after[0][0] in counts and after[0][1]["after"] == ""
    assert repo.FILL not in [sql for sql, _ in after]
    assert _drops(ch) == 0


async def test_a_catch_up_walk_that_ended_after_its_second_fill_is_walked_again(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether a walk copied rows is read from the `build` row, which holds the copied
    count the walk began with. A pass that ends right after a walk's second fill
    leaves a row with the first fill's count, so the next pass, which finds nothing
    missing from the cursor on, walks again from the first address before `ready`."""
    _batch(monkeypatch, 2)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(age_s=vi.STAMP_FRESH_SECONDS + 1)
    ch.add(3, 4)  # written while nobody vouched
    fills: list[int] = []

    def the_second_fill_is_the_pass_s_last() -> None:
        fills.append(len(ch.index[SCOPE]))
        if len(fills) == 2:
            raise RuntimeError("the client dropped the statement after it committed")

    ch.after_fill = the_second_fill_is_the_pass_s_last

    assert (await build.run_once())["errors"] == 1
    state = ch.state()
    assert (state.build, state.detail["cursor"]) == (vi.BUILDING, "doc://003")
    assert sorted(ch.index[SCOPE]) == sorted(key for n in range(1, 5) for key in _doc(n))
    ch.after_fill = None
    await build.run_once()  # nothing is missing from the cursor on

    state = ch.state()
    assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_CATCH_UP)
    assert state.detail["cursor"] == "" and vi.READY not in ch.written()
    held = len(ch.calls)
    await build.run_once()

    state = ch.state()
    assert state.build == vi.READY and len(fills) == 2
    assert "walk_from" not in state.detail and "inserted" not in state.detail
    counts = (repo.COUNTS, repo.COUNTS_TAIL)
    walked = [p["after"] for _, sql, p, _ in ch.calls[held:] if sql in counts]
    assert walked == ["", "doc://001", "doc://002", "doc://003", "doc://004"]


async def test_the_audit_fills_a_missing_chunk_and_counts_it(ch: _CH) -> None:
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(3)

    await build.run_once()

    state = ch.state()
    assert state.build == vi.READY and sorted(ch.index[SCOPE]) == sorted(
        _doc(1) + _doc(2) + _doc(3)
    )
    assert (state.detail["missing"], state.detail["dead"]) == (2, 0)
    assert state.ages_ms[vi.AUDITED_AT] == 0 and "cursor" not in state.detail
    # The fill start is written before the one insert, as in a build.
    assert [stamp for _, _, stamp in ch.builds] == [[vi.FILL_STARTED_AT], [vi.AUDITED_AT]]
    # An audit that finds nothing missing issues no insert and stamps no fill start.
    ch.audit_due()
    ch.builds.clear()
    await build.run_once()
    assert [stamp for _, _, stamp in ch.builds] == [[vi.AUDITED_AT]]
    assert len(ch.statements("INSERT INTO loom.chunk_vectors")) == 1
    assert ch.state().detail["missing"] == 0


async def test_the_audit_counts_the_index_one_batch_of_addresses_at_a_time(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No statement counts the whole partition: the walk counts the index rows of
    each batch it passes, and after the last address that holds a chunk every row
    that follows, where the rows of a deleted document lie."""
    _batch(monkeypatch, 4)
    ch.add(*range(1, 11))
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(2, live=False)  # retired: two dead rows
    for key in _doc(10):
        del ch.chunks[SCOPE][key]  # deleted: two dead rows past the last chunk

    await build.run_once()

    counted = [(sql == repo.COUNTS_TAIL, p["after"], p.get("upto")) for _, sql, p, _ in ch.calls
               if sql in (repo.COUNTS, repo.COUNTS_TAIL)]  # fmt: skip
    assert counted == [
        (False, "", "doc://002"),
        (False, "doc://002", "doc://004"),
        (False, "doc://004", "doc://006"),
        (False, "doc://006", "doc://008"),
        (True, "doc://008", None),
    ]
    state = ch.state()
    assert state.build == vi.READY and state.detail["dead"] == 4
    assert "counted" not in state.detail and "cursor" not in state.detail


async def test_dead_rows_over_the_bound_rebuild(ch: _CH) -> None:
    """Index rows whose chunk is no longer live: at a fifth of the partition they
    stay, past it the index is built again."""
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, live=False)  # 2 of 10 rows

    await build.run_once()
    assert ch.written() == [vi.READY] and ch.state().detail["dead"] == 2
    ch.add(2, live=False)  # 4 of 10
    ch.audit_due()
    await build.run_once()

    # The worn graph keeps serving until the build moves the staging table's parts in.
    assert ch.written()[1:] == [vi.BUILDING] and _drops(ch) == 0
    assert ch.builds[1][1]["phase"] == vi.PHASE_DROP
    assert ch.state().serving_graph() is not None
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()
    assert _drops(ch) == 0 and len(ch.index[SCOPE]) == 10
    await _until(ch, vi.READY)
    assert sorted(ch.index[SCOPE]) == sorted(_doc(3) + _doc(4) + _doc(5))


async def test_a_dead_row_in_a_build_older_than_seven_days_rebuilds(ch: _CH) -> None:
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601, ready_at=docs.DEAD_ROWS_SECONDS - 10)
    ch.add(1, live=False)

    await build.run_once()
    assert ch.written() == [vi.READY]  # two dead rows in a build under seven days old
    ch.elapse(20)
    ch.audit_due()
    await build.run_once()

    assert ch.written()[1] == vi.BUILDING and ch.builds[1][1]["phase"] == vi.PHASE_DROP


@pytest.mark.parametrize("days", [30, 0])
async def test_a_pass_reads_the_ttl_merge_period_only_where_rows_expire(ch: _CH, days: int) -> None:
    """A pass reads the index table's `merge_with_ttl_timeout` only when a namespace it
    builds has rows that expire, and its audit counts the rows past their expiry by twice
    that: a period until ClickHouse picks the TTL merge and one for the merge to run,
    which builds the merged part's graph (the fake checks the count's `grace`)."""
    ch.days = days
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601, stamped=True, **_MERGED)

    await build.run_once()

    assert ch.written() == [vi.READY]
    counted = [sql for _, sql, _, _ in ch.calls if sql in COUNTS]
    read = [sql for _, sql, _, _ in ch.calls if sql == table_settings.ENGINE_SQL]
    assert counted and len(read) == (1 if days else 0)


async def test_rows_a_ttl_merge_left_past_their_expiry_rebuild(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a namespace whose rows expire, the audit counts the index rows a TTL merge was
    due to remove, which are no dead rows. With none the index stays ready; with any it
    is built again, its graph serving meanwhile, and the build copies no chunk past its
    expiry."""
    reasons = _counted(monkeypatch)
    ch.days = 30
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601, stamped=True, **_MERGED)

    await build.run_once()
    assert ch.written() == [vi.READY] and reasons == []
    ch.overdue.update(_doc(1))  # no TTL merge removed their chunks either
    ch.audit_due()
    await build.run_once()

    assert reasons == [vi.BEGAN_EXPIRED] and ch.written()[1:] == [vi.BUILDING]
    # The graph serves until the build moves its own parts in: the keyed read drops a
    # candidate whose chunk a TTL merge removed.
    assert ch.state().serving_graph() is not None and ch.state().detail[vi.STAMPED] is True
    await _until(ch, vi.READY, passes=12)
    assert sorted(ch.index[SCOPE]) == sorted(_doc(2) + _doc(3) + _doc(4) + _doc(5))
    assert ch.state().detail["dead"] == 0 and reasons == [vi.BEGAN_EXPIRED]


@pytest.mark.parametrize("walk", ["audit", "catch_up"])
async def test_a_walk_goes_on_from_counts_a_release_before_expiry_wrote(ch: _CH, walk: str) -> None:
    """A row the release before `expired` wrote in the middle of a counting walk, of a
    ready index's audit or of a catch-up, holds the counts it knew of: the walk goes on
    from its cursor and adds its own counts to them."""
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    if walk == "audit":
        ch.ready(audited_at=3601)
    else:
        ch.swapped()
    detail = json.loads(ch.rows[SCOPE]["build_detail"])
    old = {"cursor": "doc://001", "counted": {"n": 2, "keys": 2, "dead": 1}}
    ch.rows[SCOPE]["build_detail"] = json.dumps(detail | old)

    await _until(ch, vi.READY)

    counted = [p["after"] for _, sql, p, _ in ch.calls if sql in COUNTS]
    assert counted[0] == "doc://001" and ch.state().detail["dead"] == 1


async def test_rows_that_expire_while_the_build_runs_wait_for_their_parts_ttl_merge(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The catch-up right after the swap, and every audit until the parts it moved in are
    twice the TTL merge period and an audit period old, call the index ready whatever
    expired while the build ran: ClickHouse may pick the partition's next TTL merge a
    period after the one before the swap, then run it, and a build begun at once would
    begin again after each long one. An audit after that builds again for any row
    left."""
    reasons = _counted(monkeypatch)
    ch.days = 30
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.swapped()
    detail = json.loads(ch.rows[SCOPE]["build_detail"])
    ch.rows[SCOPE]["build_detail"] = json.dumps({**detail, vi.STAMPED: True})
    ch.overdue.update(_doc(1))

    await _until(ch, vi.READY)
    assert reasons == [] and ch.state().detail[vi.SERVING] == vi.HNSW
    ch.times[SCOPE][vi.READY_AT] = (2 * ch.ttl_timeout + vi.AUDIT_SECONDS - 1) * 1000
    ch.audit_due()
    await build.run_once()
    assert reasons == [] and ch.written()[-1] == vi.READY
    assert ch.state().ages_ms[vi.AUDITED_AT] == 0  # audited: the count waits for the period
    ch.times[SCOPE][vi.READY_AT] = (2 * ch.ttl_timeout + vi.AUDIT_SECONDS) * 1000
    ch.audit_due()
    await build.run_once()
    assert reasons == [vi.BEGAN_EXPIRED] and ch.state().serving_graph() is not None


@pytest.mark.parametrize("days", [30, 0])
async def test_a_build_begun_before_index_rows_carried_their_chunks_time_is_built_again(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, days: int
) -> None:
    """A build begun while a process below the migration from which index rows carry
    their chunk's time is live writes no `stamped`: such a process wrote rows that hold
    the time of their insert. In a namespace whose rows expire it is built again once no
    such process is live, once, and its graph serves meanwhile; in one whose rows never
    expire it stays ready."""
    reasons = _counted(monkeypatch)
    ch.below_stamped = True
    ch.add(1, 2)
    ch.method(vi.HNSW)
    await _until(ch, vi.READY)
    assert vi.STAMPED not in ch.state().detail and reasons == [vi.RESET_SET]
    ch.days = days
    ch.elapse(60)
    await build.run_once()
    assert ch.state().build == vi.READY  # a process below the migration is still live

    ch.below_stamped = False
    ch.elapse(60)
    await build.run_once()
    if not days:
        assert ch.state().build == vi.READY and reasons == [vi.RESET_SET]
        return
    assert reasons == [vi.RESET_SET, vi.BEGAN_UNSTAMPED] and ch.state().build == vi.BUILDING
    assert ch.state().serving_graph() is not None and ch.state().detail[vi.STAMPED] is True
    await _until(ch, vi.READY, passes=12)
    ch.elapse(60)
    await build.run_once()
    assert ch.state().build == vi.READY and reasons == [vi.RESET_SET, vi.BEGAN_UNSTAMPED]


async def test_a_stale_index_begun_before_rows_carried_their_chunks_time_catches_up_first(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An index with no `stamped` mark that nobody vouched for in ten minutes catches up
    before it is built again: the build then keeps its graph serving, where one begun at
    once would turn the namespace's searches to the scan until it ends."""
    reasons = _counted(monkeypatch)
    ch.days = 30
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(age_s=vi.STAMP_FRESH_SECONDS + 1)

    await build.run_once()  # the catch-up walk finds nothing missing
    assert ch.written() == [vi.READY] and reasons == []
    ch.elapse(60)
    await build.run_once()
    assert reasons == [vi.BEGAN_UNSTAMPED] and ch.state().build == vi.BUILDING
    assert ch.state().serving_graph() is not None and ch.state().detail[vi.STAMPED] is True


def _counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reasons: list[str] = []
    monkeypatch.setattr(engine, "_count_build", lambda spec, reason: reasons.append(reason))
    return reasons


async def test_a_build_begun_on_a_restore_reset_is_counted_as_a_restore(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom reconcile` asks every document index to be built again with the reason
    `restore`: the build that answers counts itself under it."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready(reset=5)
    ch._row(SCOPE).update(reset=9, reset_reason=vi.RESET_RESTORE)
    await build.run_once()
    assert ch.written()[0] == vi.BUILDING
    assert reasons == [vi.RESET_RESTORE]


async def test_a_purge_request_newer_than_the_build_rebuilds_at_the_audit(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge request is answered by the next audit: one written before the build
    began is already answered, and one after it begins the build again. A request
    written while that build runs is answered by the next audit's rebuild."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready()  # began 700 s ago, audited 600 s ago
    ch._row(SCOPE)["purge_age_ms"] = 800_000

    ch.audit_due()
    await build.run_once()
    assert ch.written() == [vi.READY] and reasons == []

    ch._row(SCOPE)["purge_age_ms"] = 100_000  # after the build began
    await build.run_once()  # the audit is not due: the index stays ready
    assert ch.written() == [vi.READY, vi.READY] and reasons == []

    ch.audit_due()
    await build.run_once()
    assert ch.written()[2] == vi.BUILDING and reasons == [vi.BEGAN_PURGE]
    ch._row(SCOPE)["purge_age_ms"] = 0  # a second request while it runs
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()
    assert _drops(ch) == 1
    await _until(ch, vi.READY)
    assert reasons == [vi.BEGAN_PURGE]
    ch.audit_due()
    await build.run_once()
    assert reasons == [vi.BEGAN_PURGE, vi.BEGAN_PURGE]


async def test_a_windowed_purge_rebuilds_at_the_first_audit_after_its_window(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A windowed request newer than the build's start waits for its `due_at`: an audit
    before it leaves the index ready, the first one after it begins the build again. A
    `due_at` that does not read counts as passed."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready()  # began 700 s ago
    ch._row(SCOPE)["purge_due_age_ms"] = 100_000
    ch._row(SCOPE)["purge_due_past_ms"] = -60_000  # its window closes in a minute

    ch.audit_due()
    await build.run_once()
    assert ch.written() == [vi.READY] and reasons == []

    ch._row(SCOPE)["purge_due_past_ms"] = 1
    ch.audit_due()
    await build.run_once()
    assert ch.written()[1] == vi.BUILDING and reasons == [vi.BEGAN_PURGE]


async def test_a_windowed_purge_on_a_failed_index_waits_for_its_window(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    reasons = _counted(monkeypatch)
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.blind_index = True
    await _until(ch, vi.FAILED, step_s=120)
    ch._row(SCOPE)["purge_due_age_ms"] = 0
    ch._row(SCOPE)["purge_due_past_ms"] = -1000
    ch.elapse(vi.AUDIT_SECONDS)
    await build.run_once()
    assert ch.state().build == vi.FAILED and reasons == [vi.RESET_SET]
    ch._row(SCOPE)["purge_due_past_ms"] = None  # unreadable: closed
    await build.run_once()
    assert ch.state().build == vi.BUILDING and reasons == [vi.RESET_SET, vi.BEGAN_PURGE]


async def test_a_purge_request_on_a_failed_index_drops_its_partitions(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed index is never audited, and writers still copy rows into it: a purge
    request newer than its build's start begins the build again once that start is an
    audit period old, and the turn after the hold drops the partition."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2, 3)
    ch.method(vi.HNSW)
    ch.blind_index = True
    await _until(ch, vi.FAILED, step_s=120)
    assert _drops(ch) == 0 and not ch.staging.get(SCOPE)  # the failure dropped its rows
    ch.index[SCOPE] = list(ch.chunks[SCOPE])  # the writers' copies
    ch._row(SCOPE)["purge_age_ms"] = 0

    await build.run_once()  # the build began under an audit period ago
    assert ch.state().build == vi.FAILED and reasons == [vi.RESET_SET]

    ch.elapse(vi.AUDIT_SECONDS)
    await build.run_once()
    assert ch.state().build == vi.BUILDING and reasons == [vi.RESET_SET, vi.BEGAN_PURGE]
    ch.elapse(vi.SEARCH_HOLD_SECONDS)
    await build.run_once()
    assert _drops(ch) == 1 and not ch.index.get(SCOPE)


async def test_dead_rows_over_the_bound_count_a_worn_build(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    reasons = _counted(monkeypatch)
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601)
    ch.add(1, 2, live=False)
    await build.run_once()
    assert ch.written()[0] == vi.BUILDING and reasons == [vi.BEGAN_WORN]


async def test_turning_off_drops_after_the_wait(ch: _CH) -> None:
    """A namespace turned to `brute_force` keeps its partitions until every writer
    has read the method and no fill statement can still commit."""
    ch.add(1)
    ch.ready(fill_started_at=3600)
    ch.method(vi.BRUTE_FORCE, age_s=89)

    assert await build.run_once() == {"waiting": 1, "swept": 0}
    assert _drops(ch) == 0 and ch.builds == []
    ch.elapse(1)
    ch.times[SCOPE][vi.FILL_STARTED_AT] = 119_000
    await build.run_once()
    assert _drops(ch) == 0  # a fill statement may still commit
    ch.elapse(1)
    await build.run_once()

    assert _drops(ch) == 1 and ch.index[SCOPE] == []
    assert ch.builds == [(vi.OFF, {}, [])]
    # Off is where it stays: the next pass reads the state and nothing else.
    held = len(ch.calls)
    await build.run_once()
    assert _build_statements(ch, held) == [S.build_states, repo.INDEXED_NAMED, STAGED]


async def test_turning_off_waits_out_the_searches_whatever_a_write_may_take(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that read the method as `hnsw` reads the index for a cache period and
    a candidate read more: the partitions stay that long after the method row, also
    where a write's time limit is set shorter than that read's."""
    monkeypatch.setattr(engine, "whole_after_ms", lambda: 0)
    ch.add(1)
    ch.ready()
    ch.method(vi.BRUTE_FORCE, age_s=vi.SEARCH_HOLD_SECONDS - 1)

    assert await build.run_once() == {"waiting": 1, "swept": 0}
    assert _drops(ch) == 0
    ch.elapse(1)
    await build.run_once()
    assert _drops(ch) == 1 and ch.builds == [(vi.OFF, {}, [])]


def _switched(ch: _CH, target: str, value: str = vi.QUEUED, *, age_s: float = 0) -> None:
    """The namespace's graph moved to `target` `age_s` ago, as `methods.switch` writes
    the move: its `build` row first, which names the target and keeps the graph serving,
    with the graph's figures, reset, model and width, vouched for when the move began;
    then the `method` row."""
    graph = {"rows": len(ch.index[SCOPE]), "estimate": 5}
    detail = {"method": target, vi.SERVING: vi.HNSW, vi.GRAPH: graph}
    detail |= {"reset": 0, "model": MODEL, "width": WIDTH}
    ms = int(age_s * 1000)
    ch.times[SCOPE] = dict.fromkeys((vi.QUEUED_AT, vi.STARTED_AT, vi.GRAPH_VERIFIED_AT), ms)
    ch._row(SCOPE).update(build=value, build_detail=json.dumps(detail), build_age_ms=ms)
    ch.method(target, age_s=age_s)


def _moved(ch: _CH, target: str, value: str = vi.QUEUED, *, age_s: float = 60) -> None:
    """The namespace's ready graph moved to `target` `age_s` ago (`_switched`)."""
    ch.ready()
    _switched(ch, target, value, age_s=age_s)


async def test_a_move_keeps_its_graph_serving_until_its_check_passes_then_drops_it(
    ch: _CH,
) -> None:
    """A move of a ready graph to `exact` keeps the graph serving: its turn vouches for
    it as for a build's graph, the check in the same pass finds recall 1 and writes the
    move `ready` with `exact` serving, audited. The graph's partitions stay until no
    search that read it serving can still read it, and the row then says `off`."""
    ch.add(1, 2, 3)
    _moved(ch, vi.EXACT)
    assert _readable(ch.state())

    await build.run_once()

    assert ch.written() == [vi.QUEUED, vi.READY]
    (_, vouched, stamps), (_, passed, ready_stamps) = ch.builds
    assert stamps == [vi.GRAPH_VERIFIED_AT] and vouched[vi.SERVING] == vi.HNSW
    assert vouched[vi.GRAPH]["rows"] == 6 and vi.WARM in vouched
    assert (passed["method"], passed[vi.SERVING], passed["recall"]) == ("exact", "exact", 1.0)
    assert ready_stamps == [vi.READY_AT]
    assert ch.audits == [
        (
            engine.METHOD_SERVING_EVENT,
            SCOPE,
            {"index": "chunk_vectors", "method": "exact", "recall": 1.0, "moved_from": "hnsw"},
        )
    ]
    assert not _readable(ch.state()) and _drops(ch) == 0

    await build.run_once()
    assert _drops(ch) == 0 and ch.written()[-1] == vi.READY  # a search may still read it
    ch.elapse(3600)
    await build.run_once()

    assert _drops(ch) == 1 and ch.index[SCOPE] == []
    assert ch.builds[-1] == (vi.OFF, {}, [])


async def test_a_failed_move_turns_from_its_graph_an_audit_period_on_and_drops_it(
    ch: _CH,
) -> None:
    """A move whose check failed keeps the graph it moved from serving for an audit
    period from the move's start, as a failed build does: no pass audits that graph
    meanwhile. Searches then scan, and once none can still read the graph its
    partitions are dropped; the row stays `failed`, saying so, and nothing more is
    done."""
    ch.add(1, 2)
    _moved(ch, vi.CODES_FIRST, vi.FAILED, age_s=vi.AUDIT_SECONDS - 60)

    await build.run_once()
    assert ch.written() == [vi.FAILED] and ch.builds[-1][2] == [vi.GRAPH_VERIFIED_AT]
    assert _readable(ch.state())
    ch.elapse(60)
    await build.run_once()

    value, unserved, stamps = ch.builds[-1]
    assert (value, unserved[vi.SERVING], stamps) == (
        vi.FAILED,
        vi.BRUTE_FORCE,
        [vi.GRAPH_UNSERVED_AT],
    )
    assert vi.GRAPH not in unserved and not _readable(ch.state()) and _drops(ch) == 0
    ch.elapse(3600)
    await build.run_once()

    assert _drops(ch) == 1 and ch.index[SCOPE] == []
    value, dropped, stamps = ch.builds[-1]
    assert (value, dropped["method"], stamps) == (vi.FAILED, vi.CODES_FIRST, [vi.DROPPED_AT])
    held = len(ch.builds)
    await build.run_once()
    assert len(ch.builds) == held and _drops(ch) == 1


@pytest.mark.parametrize("why", ["switched_off", "reset", "beat"])
async def test_a_move_turns_from_its_graph_at_once_where_no_search_may_read_it(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """With every index switched off, a reset newer than the graph's, or a process below
    the migration that beat after the graph's kept stamp, though before the move began,
    the graph a move keeps stops serving in the next pass; the move is still checked."""
    ch.add(1)
    _moved(ch, vi.EXACT)
    if why == "reset":
        ch.reset(1)
    elif why == "beat":
        # The move kept a ready row vouched for 300 s ago; the process beat 120 s ago.
        ch.times[SCOPE][vi.GRAPH_VERIFIED_AT] = 300_000
        ch.below = (120_000, False)
    else:
        monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)

    await build.run_once()

    (value, unserved, stamps), (passed, *_rest) = ch.builds
    assert (value, unserved[vi.SERVING], stamps) == (
        vi.QUEUED,
        vi.BRUTE_FORCE,
        [vi.GRAPH_UNSERVED_AT],
    )
    assert passed == vi.READY


@pytest.mark.parametrize("target", [vi.EXACT, vi.IVF])
async def test_a_move_a_graph_pass_wrote_over_is_queued_again_with_the_scan_serving(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """A set that lands between a pass's state read and its `ready` write loses the
    move's row to that write: the `method` row names the target, the `build` row is the
    graph's. The next pass queues the move again, the scan serving, where a method
    turned off would drop the graph, and no `ivf` build begins over the graph's row.
    The move is then checked, and the graph dropped once it passed, from that row."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready()
    _during(ch, monkeypatch, WARM, lambda: _switched(ch, target))

    await build.run_once()

    assert ch.written() == [vi.READY] and ch.state().method == target
    assert ch.state().move() is None
    ch.builds.clear()
    ch.elapse(3600)
    outcome = await build.run_once()

    assert outcome[engine.REQUEUED] == 1 and not any(k.startswith("ivf.") for k in outcome)
    assert ch.builds == [
        (vi.QUEUED, {"method": target, vi.SERVING: vi.BRUTE_FORCE}, [vi.QUEUED_AT, vi.STARTED_AT])
    ]
    assert _drops(ch) == 0 and not _readable(ch.state())
    if target == vi.IVF:
        return  # the check of clusters reads the copy, which tests/unit/test_vector_method_move.py fakes
    await build.run_once()
    assert ch.written()[-1] == vi.READY and ch.state().detail[vi.SERVING] == vi.EXACT
    assert _drops(ch) == 0
    ch.elapse(3600)
    await build.run_once()

    assert _drops(ch) == 1 and ch.index[SCOPE] == []
    assert ch.builds[-1] == (vi.OFF, {}, [])


async def test_a_set_whose_method_row_is_still_to_come_is_left_to_it(ch: _CH) -> None:
    """A set writes the move's row before the `method` row: a pass that reads the two
    between those writes, the row a move to another method than the `method` row still
    names, leaves the row to the set. A set whose `method` row never came is queued
    again from the `method` row once no set can still be writing."""
    ch.add(1)
    ch.method(vi.EXACT)
    moved = {"method": vi.IVF, vi.SERVING: vi.EXACT}
    ch._row(SCOPE).update(build=vi.QUEUED, build_detail=json.dumps(moved), build_age_ms=0)
    ch.times[SCOPE] = {vi.QUEUED_AT: 0, vi.STARTED_AT: 0}

    outcome = await build.run_once()

    assert engine.REQUEUED not in outcome and ch.written() == []
    ch.elapse(3600)
    await build.run_once()
    assert ch.builds == [
        (vi.QUEUED, {"method": vi.EXACT, vi.SERVING: vi.BRUTE_FORCE}, [vi.QUEUED_AT, vi.STARTED_AT])
    ]


@pytest.mark.parametrize("serving", [vi.HNSW, vi.CODES_FIRST])
async def test_a_memory_namespace_set_to_a_scan_is_turned_off_whatever_its_build_row_names(
    monkeypatch: pytest.MonkeyPatch, serving: str
) -> None:
    """The memory build checks no move. A memory namespace set to `exact`, from its graph
    or from the coded scan, holds a `build` row that names `exact` with what served
    beside it, which reads as a move (`vi.move_of`): once every writer and search read
    the method, the pass drops its partitions and writes `off`, as for any method turned
    off."""
    held = vi.IndexState(
        ORG,
        NS,
        vi.EXACT,
        3_600_000,
        0,
        False,
        vi.QUEUED,
        3_600_000,
        {"method": vi.EXACT, vi.SERVING: serving},
        {vi.QUEUED_AT: 3_600_000},
    )
    assert held.move() == vi.Move(vi.EXACT, serving)
    dropped: list[tuple[str, str]] = []
    written: list[tuple[str, str]] = []

    async def build_states(spec: vi.IndexSpec, **_: Any) -> list[vi.IndexState]:
        assert spec == MEMORY_INDEX
        return [held]

    async def fill_wait_seconds(*_: Any, **__: Any) -> int:
        return 0

    async def write_build(spec: vi.IndexSpec, org: str, ns: str, value: str, **kw: Any) -> None:
        written.append((value, kw["detail"]))

    async def drop(org: str, ns: str) -> int:
        dropped.append((org, ns))
        return 1

    async def no_org_refused() -> list[str]:
        return []

    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    monkeypatch.setattr(index_state, "build_states", build_states)
    monkeypatch.setattr(index_state, "fill_wait_seconds", fill_wait_seconds)
    monkeypatch.setattr(index_state, "write_build", write_build)
    monkeypatch.setattr(engine.org_registry, "work_refused", no_org_refused)
    hooks = replace(memory_build.MEMORY.hooks, drop=drop, check_stop=lambda: None)
    plane = replace(memory_build.MEMORY, hooks=replace(hooks, resume_cursor=lambda: "9e99"))

    assert await engine.run_once(plane) == {vi.OFF: 1}
    assert dropped == [(ORG, NS)] and written == [(vi.OFF, "{}")]


async def test_the_sweep_drops_the_graph_rows_an_earlier_release_left_under_an_ivf_build(
    ch: _CH,
) -> None:
    """The release before this one took a queued move to `ivf` for its own build and left
    the graph's rows in the index table. The hourly sweep drops them once the `ivf`
    build's row is old enough that no writer or search still reads the graph under the
    move's; a row written just now, or a move's, keeps them. A namespace whose index
    holds no row costs no partition read: the sweep's one read of the index table's
    namespaces, which finds the orphans, finds those that hold rows."""
    ch.add(1, 2)
    ch.ready()
    ch.method(vi.IVF)
    clustering = {"method": vi.IVF, "reset": 0, "model": MODEL, "rows": 4, "phase": "fill"}
    ch._row(SCOPE).update(build=vi.CLUSTERING, build_detail=json.dumps(clustering))
    ch._row(SCOPE)["build_age_ms"] = 0

    assert await engine.sweep(build.DOCUMENTS, [ch.state()]) == 0
    _moved(ch, vi.IVF, age_s=3600)
    assert await engine.sweep(build.DOCUMENTS, [ch.state()]) == 0
    assert _drops(ch) == 0 and ch.index[SCOPE]

    ch._row(SCOPE).update(build=vi.CLUSTERING, build_detail=json.dumps(clustering))
    assert await engine.sweep(build.DOCUMENTS, [ch.state()]) == 1
    assert ch.index[SCOPE] == []
    held = len(ch.calls)
    assert await engine.sweep(build.DOCUMENTS, [ch.state()]) == 0
    assert [sql for _, sql, _, _ in ch.calls[held:] if "_partition_id" in sql] == []
    assert len(ch.statements(repo.INDEXED_NAMED)) == 4


@pytest.mark.parametrize("method", [vi.EXACT, vi.CODES_FIRST])
async def test_a_class_scan_word_turns_the_index_off(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A class's scan words take its namespace off the graph as `brute_force` does: the
    class build checks no move, so once every writer and search read the method, the
    pass drops the ready graph's partitions and writes `off`."""
    plane = class_index_build.PLANES["code"]
    held = vi.IndexState(
        ORG, NS, method, 3_600_000, 0, False, vi.READY, 3_600_000, {}, {vi.READY_AT: 3_600_000}
    )
    dropped: list[tuple[str, str]] = []
    written: list[tuple[str, str]] = []

    async def build_states(spec: vi.IndexSpec, **_: Any) -> list[vi.IndexState]:
        assert spec == plane.spec
        return [held]

    async def fill_wait_seconds(*_: Any, **__: Any) -> int:
        return 0

    async def write_build(spec: vi.IndexSpec, org: str, ns: str, value: str, **kw: Any) -> None:
        written.append((value, kw["detail"]))

    async def drop(org: str, ns: str) -> int:
        dropped.append((org, ns))
        return 1

    async def no_org_refused() -> list[str]:
        return []

    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    monkeypatch.setattr(index_state, "build_states", build_states)
    monkeypatch.setattr(index_state, "fill_wait_seconds", fill_wait_seconds)
    monkeypatch.setattr(index_state, "write_build", write_build)
    monkeypatch.setattr(engine.org_registry, "work_refused", no_org_refused)
    hooks = replace(plane.hooks, drop=drop, check_stop=lambda: None)
    plane = replace(plane, hooks=replace(hooks, resume_cursor=lambda: "9e99"))

    assert await engine.run_once(plane) == {vi.OFF: 1}
    assert dropped == [(ORG, NS)] and written == [(vi.OFF, "{}")]


async def test_an_erased_writes_reset_rebuilds_an_index_turned_on_again_before_its_drop(
    ch: _CH,
) -> None:
    """A write that an erasure overtook leaves its index row in a namespace whose
    method was turned off and whose partitions the build has still to drop, and writes
    a reset. Turned on again before that drop, the namespace holds a `ready` row that
    names an older reset than the newest: the pass vouches for nothing and begins a
    build, whose drop removes the row."""
    erased = ("doc://erased", 0, 1)
    ch.add(1, 2)
    ch.ready()
    ch.index[SCOPE].append(erased)  # the overtaken write's row; its chunk is gone
    ch.method(vi.BRUTE_FORCE, age_s=0)
    ch.reset(7)  # the overtaken write's

    assert await build.run_once() == {"waiting": 1, "swept": 0}
    assert ch.builds == [] and _drops(ch) == 0  # a search may still read the index
    ch.elapse(60)
    ch.method(vi.HNSW, age_s=0)
    await build.run_once()

    assert ch.written() == [vi.BUILDING] and not _vouched(ch.state())
    assert ch.builds[0][1]["reset"] == 7 and ch.builds[0][1]["phase"] == vi.PHASE_DROP
    await _until(ch, vi.READY, step_s=120)
    assert _drops(ch) == 1 and erased not in ch.index[SCOPE]
    assert sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2))


async def test_a_partition_with_no_method_row_is_dropped(ch: _CH) -> None:
    """Hourly: index rows of a namespace with no state row are dropped. A `build` row
    with no `method` row or reset beside it, which a build wrote after an erasure deleted
    the state, asks for no graph: the pass takes it to `off` through a drop once no
    search reads it, and the sweep then deletes the `off` row."""
    ch.add(1)
    ch.index[SCOPE] = _doc(1)  # what a build wrote after an erasure deleted the state
    gone = (ORG, "gone")
    ch.rows[gone] = {**ch._row(gone), "build": vi.BUILDING}
    ch.index[gone] = _doc(3)
    ch.index[(ORG, "kept")] = _doc(2)
    ch.method(vi.BRUTE_FORCE, scope=(ORG, "kept"))
    ch.rows[(ORG, "kept")]["build"] = vi.OFF

    assert await build.run_once() == {"building": 1, "swept": 1}

    assert ch.index == {SCOPE: [], gone: _doc(3), (ORG, "kept"): _doc(2)}
    left = ch.state(gone).detail
    assert left["phase"] == vi.PHASE_DROP and "method" not in left
    ch.elapse(vi.SEARCH_HOLD_SECONDS + vi.STATE_CACHE_SECONDS + 60)
    assert await build.run_once() == {"off": 1, "swept": 0}
    assert ch.index == {SCOPE: [], gone: [], (ORG, "kept"): _doc(2)}
    assert await build.run_once() == {"swept": 1}
    assert gone not in ch.rows
    assert [c[2] for c in ch.calls if c[0] == "delete"] == [{"org": ORG, "ns": "gone"}]


def _asked(ch: _CH, *, method: str = "") -> None:
    """What the build's discovery writes for a namespace with no `method` override
    (`method` '' or `default`): a reset with the reason `auto`, then a `queued` row that
    names `hnsw`."""
    detail = json.dumps({"method": vi.HNSW, vi.SERVING: vi.BRUTE_FORCE})
    ch._row(SCOPE).update(
        method=method, reset=1, reset_reason=vi.RESET_AUTO, build=vi.QUEUED, build_detail=detail
    )


@pytest.mark.parametrize("method", ["", vi.DEFAULT])
async def test_a_graph_of_the_class_default_is_built_once_it_is_asked_for(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A namespace with no override whose graph a reset and a `queued` row naming `hnsw`
    ask for is built as one set to `hnsw` is while the documents default is `hnsw`: every
    row the build writes names `hnsw`, so its graph stays asked for, and its count and
    its audit row name the reset's reason."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2)
    _asked(ch, method=method)

    await _until(ch, vi.READY, step_s=120)

    assert reasons == [vi.RESET_AUTO]
    assert {d.get("method") for _, d, _ in ch.builds} == {vi.HNSW}
    assert ch.audits[-1][2]["reason"] == vi.RESET_AUTO
    assert sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2))
    ch.elapse(60)
    await build.run_once()
    assert ch.written()[-1] == vi.READY and ch.state().asks_graph()


async def test_the_audit_row_names_why_the_build_began(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build begun with no reset of its own, here over a graph of another model, is
    counted and audited with the reason it began for, not that of the namespace's
    newest reset, which the discovery wrote long before."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2)
    _asked(ch)
    other = {"reset": 1, "model": "another-model", "width": WIDTH, "method": vi.HNSW}
    ch._row(SCOPE).update(build=vi.READY, build_detail=json.dumps(other))

    await _until(ch, vi.READY, step_s=120)

    assert reasons == [vi.BEGAN_STALE]
    assert ch.audits[-1][2]["reason"] == vi.BEGAN_STALE
    assert "began" not in ch.state().detail


async def test_a_graph_of_the_class_default_is_turned_off_once_the_default_moves(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the documents default is no longer `hnsw`, the build drops the graph of a
    namespace with no override as it drops one whose method was turned off: a row that
    names no method, so no search or write reads the graph, then the drop and `off`."""
    ch.add(1, 2)
    _asked(ch)
    await _until(ch, vi.READY, step_s=120)
    monkeypatch.setattr(settings, "vector_method_default_documents", "codes_first")

    await build.run_once()

    state = ch.state()
    assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_DROP)
    assert not state.asks_graph() and ch.index[SCOPE]
    ch.elapse(vi.SEARCH_HOLD_SECONDS + vi.STATE_CACHE_SECONDS + 60)
    await build.run_once()
    assert ch.state().build == vi.OFF and ch.index[SCOPE] == []


async def test_a_graph_of_the_class_default_is_turned_off_below_its_gate(ch: _CH) -> None:
    """A cleared `hnsw` override whose ready graph its build row names stays asked for
    and built, but while a process below `vi.DEFAULT_GRAPH_MIGRATION` is live, which
    reads that graph as none and copies no index row into it, the pass turns it off as
    that process does: a row that names no method, so no search or write reads the graph,
    then the drop and `off`. Nothing asks for the graph again once none is live."""
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.reset(1)
    await _until(ch, vi.READY, step_s=120)
    ch.method(vi.DEFAULT)
    ch.elapse(60)
    await build.run_once()
    assert ch.written()[-1] == vi.READY and ch.state().asks_graph()

    ch.below_default = True
    ch.elapse(60)
    await build.run_once()

    state = ch.state()
    assert (state.build, state.detail["phase"]) == (vi.BUILDING, vi.PHASE_DROP)
    assert not state.asks_graph() and ch.index[SCOPE]
    gates = [p["later"] for _, sql, p, _ in ch.calls if "FROM loom.instances" in sql]
    assert gates[-1] == vi.DEFAULT_GRAPH_MIGRATION
    ch.elapse(vi.SEARCH_HOLD_SECONDS + vi.STATE_CACHE_SECONDS + 60)
    await build.run_once()
    assert ch.state().build == vi.OFF and ch.index[SCOPE] == []
    fills = len(ch.statements(repo.FILL_STAGING))
    ch.below_default = False
    ch.elapse(60)
    await build.run_once()
    assert ch.state().build == vi.OFF and len(ch.statements(repo.FILL_STAGING)) == fills


@pytest.mark.parametrize("method", ["", vi.HNSW])
async def test_a_beat_below_the_default_graph_gate_since_its_stamp_rebuilds_its_graph(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A process below `vi.DEFAULT_GRAPH_MIGRATION` that came and went between two passes
    leaves none live, so the pass builds a graph of the class default, but that process
    read the graph as none and copied no index row into it: once it beat after the ready
    row, the pass begins the build again, as a search stops reading the graph. A graph
    a `method` row of `hnsw` asks for takes index rows from such a process, and stays
    ready."""
    reasons = _counted(monkeypatch)
    ch.add(1, 2)
    _asked(ch, method=method)
    await _until(ch, vi.READY, step_s=120)
    reasons.clear()
    ch.elapse(60)
    ch.default_beat_ms = 30_000  # the row is 60 s old

    await build.run_once()

    if method:
        assert ch.written()[-1] == vi.READY and reasons == []
    else:
        assert ch.written()[-1] == vi.BUILDING and reasons == [vi.BEGAN_STALE]
        assert ch.state().detail["phase"] == vi.PHASE_DROP
    assert ch.state().asks_graph()


async def test_a_graph_build_row_with_no_reset_asks_for_nothing(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `queued` row naming `hnsw` with no reset beside it, as a pass leaves behind an
    erasure that deleted the namespace's state, begins no build: the pass drops what it
    may hold."""
    reasons = _counted(monkeypatch)
    ch.add(1)
    _asked(ch)
    ch._row(SCOPE).update(reset=0, reset_reason="")

    await build.run_once()

    assert ch.written() == [vi.BUILDING] and reasons == []
    assert ch.state().detail["phase"] == vi.PHASE_DROP and ch.statements(repo.FILL_STAGING) == []


async def test_a_pass_with_no_indexed_namespace_is_the_state_read(ch: _CH) -> None:
    """No namespace's method is `hnsw`: the pass is one read of the state table, and
    once an hour a read of the index table's and the staging table's partitions, beside
    the upkeep's read of its own rows."""
    ch.method(vi.BRUTE_FORCE, scope=(ORG, "plain"))
    ch.rows[(ORG, "plain")]["build"] = vi.OFF
    now = 1_000_000.0

    for last_sweep, expected in (
        (now - 60, [S.build_states]),
        (now - 3600, [S.build_states, repo.INDEXED_NAMED, STAGED]),
        ("", [S.build_states, repo.INDEXED_NAMED, STAGED]),
    ):
        ch.calls.clear()
        ctx = pass_context.begin(build.WORKER, resume_cursor=str(last_sweep))
        try:
            with pytest.MonkeyPatch.context() as m:
                m.setattr(engine.time, "time", lambda: now)
                assert await build.run_once() in ({}, {"swept": 0})
        finally:
            pass_context.clear()
        assert _build_statements(ch) == expected
        slots = [set(p["slots"]) for _, sql, p, _ in ch.calls if sql == _UPKEEP_SLOTS]
        assert slots == [_UPKEEP_SLOT_NAMES]
        # The cursor names the last sweep: a pass that does not sweep sets none, and
        # the supervisor keeps the one it holds.
        assert ctx.cursor == ("" if len(expected) == 1 else str(int(now)))
    # It read neither the budget nor the graphs, and records neither for the gauges.
    levels = budget.levels()[DOCUMENT_INDEX.index_name]
    assert (levels.limit, levels.used, levels.loaded) == (None, None, 0)


async def test_the_worker_issues_only_inserts_and_partition_drops_on_the_index_table(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a whole life (build, audit, rebuild, turning off, the sweep) every
    statement that changes `loom.chunk_vectors` or its staging table is a fill's
    `INSERT`, the erasure step's `DROP PARTITION ID`, the staging table's graph build
    or the move of a staging partition in: never a row delete, an update or a merge
    request."""
    _batch(monkeypatch, 2)
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    await _until(ch, vi.READY)
    ch.add(1, 2, live=False)
    ch.add(6)
    ch.audit_due()
    await build.run_once()  # the audit, which starts a rebuild
    assert ch.state().build == vi.BUILDING
    await _until(ch, vi.READY)
    ch.elapse(120)
    ch.method(vi.BRUTE_FORCE)
    await build.run_once()
    ch.index[(ORG, "orphan")] = _doc(9)
    await build.run_once()

    changing = re.compile(r"\b(INSERT INTO|ALTER TABLE|DELETE FROM|OPTIMIZE TABLE|TRUNCATE)\b")
    issued = {
        sql
        for kind, sql, _, _ in ch.calls
        if kind == "execute" and "loom.chunk_vectors" in sql and changing.search(sql)
    }
    assert issued == {
        repo.FILL,
        repo.FILL_STAGING,
        MATERIALIZE,
        REPLACE,
        steps_index_vectors.DROP_PARTITION,
        steps_index_vectors.STAGING_DROP_PARTITION,
    }
    assert repo.FILL.startswith("INSERT INTO loom.chunk_vectors ")
    assert repo.FILL_STAGING.startswith("INSERT INTO loom.chunk_vectors_staging ")
    assert " MATERIALIZE INDEX embedding_hnsw IN PARTITION ID " in MATERIALIZE
    assert MATERIALIZE.startswith("ALTER TABLE loom.chunk_vectors_staging ")
    assert " REPLACE PARTITION ID {pid:String} FROM " in REPLACE
    for drop in (steps_index_vectors.DROP_PARTITION, steps_index_vectors.STAGING_DROP_PARTITION):
        assert "DROP PARTITION ID" in drop
    assert ch.index == {SCOPE: [], (ORG, "orphan"): []} and not any(ch.staging.values())
    # And no module of the build names a row delete, a mutation or a merge of the table.
    for path in (
        "server/knowledge/store/vector_index.py",
        "server/knowledge/app/vector_index_build.py",
        "server/knowledge/workers/vector_index.py",
        "server/core/vectors/index/build.py",
        "server/core/vectors/index/state.py",
    ):
        text = (ROOT / path).read_text()
        assert not re.search(
            r"(DELETE\s+FROM|OPTIMIZE\s+TABLE|TRUNCATE(\s+TABLE)?|UPDATE)\s+"
            r"loom\.chunk_vectors(_staging)?\b",
            text,
        ), path
        assert not re.search(r"ALTER\s+TABLE\s+\S+\s+(DELETE|UPDATE)\b", text), path


def test_the_fill_statement_carries_its_time_limit_and_builds_no_graph() -> None:
    """A drop waits 120 s from a fill start, which is stamped before the statement
    begins: the statement is stopped with time to spare, and it names a row limit."""
    assert vi.FILL_TIME_LIMIT_SECONDS == 120
    assert repo.FILL_SETTINGS["max_execution_time"] == 100 < vi.FILL_TIME_LIMIT_SECONDS
    # the pick of the chunks to fill, whose vectors are read from their copy rows
    assert "LIMIT {rows:UInt32}) AS k ON " in repo.FILL
    assert repo.FILL_SETTINGS["materialize_skip_indexes_on_insert"] == 0
    assert "SETTINGS" not in repo.CANDIDATES  # 26.4 refuses a bound parameter there


# --- the statements, on clickhouse-local ---

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
_USE = ["USE loom"]


class _Local:
    """The tables kept under `path`, each statement a clickhouse-local run. With the
    chunks it keeps their copy, which the view fills as each chunk is inserted."""

    def __init__(self, path: Path, *tables: str) -> None:
        self.path = path
        copy = [ddl("chunk_ivf"), COPYING_CHUNKS] if "chunks" in tables else []
        setup = ["SET enable_quantized_codec = 1", *(ddl(t) for t in tables), *copy]
        run(setup, "SELECT 1", path=path)

    def run(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return run(_USE, sql, params, path=self.path)


_CHUNK = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, embedding_model, "
    "embedding_dim, embedding, doc_version, doc_superseded_at, agent, user_id, session_id) "
    "SELECT 'o', {ns:String}, {uri:String}, 0, 'text', {model:String}, {dim:UInt16}, "
    f"if({{stored:Bool}}, {VECTOR}, []), {{v:UInt64}}, "
    "if({superseded:Bool}, now(), NULL), 'a1', 'u1', 's1'"
)
_RETIRE = (
    "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
    "doc_version, superseded_at) SELECT 'o', 'docs', 'm', {uri:String}, 1, now()"
)
_INDEXED = (
    "SELECT source_uri, doc_version, agent, user_id, session_id, length(embedding) AS width "
    "FROM loom.chunk_vectors WHERE org = 'o' ORDER BY source_uri, doc_version"
)


@needs_clickhouse
def test_the_fill_copies_live_chunks_of_the_index_width_only(tmp_path: Path) -> None:
    """Only a live chunk of the namespace, the model and the index's width, inside the
    range, with no index row yet, is copied, once, with its identity columns."""
    ch = _Local(tmp_path, "chunks", "chunk_supersessions", "chunk_vectors")

    def chunk(uri: str, **over: Any) -> None:
        row = {"ns": "docs", "model": "m", "dim": 3072, "stored": True, "v": 1, "superseded": False}
        ch.run(_CHUNK, uri=uri, **{**row, **over})

    chunk("doc://b-live")
    chunk("doc://c-twice")
    chunk("doc://c-twice")  # the key in two chunk rows: one index row
    chunk("doc://d-retired")
    ch.run(_RETIRE, uri="doc://d-retired")
    chunk("doc://e-superseded", superseded=True)
    chunk("doc://f-other-model", model="m2")
    chunk("doc://g-other-width", dim=1536)
    chunk("doc://i-other-namespace", ns="other")
    chunk("doc://j-indexed")
    chunk("doc://k-new-version", v=1, superseded=True)
    chunk("doc://k-new-version", v=2)
    chunk("doc://z-past-the-range")
    span = {"org": "o", "ns": "docs", "model": "m", "dim": 3072}
    ch.run(repo.FILL, **span, after="doc://i", upto="doc://j-indexed", rows=9)  # one indexed row
    assert [r["source_uri"] for r in ch.run(_INDEXED)] == ["doc://j-indexed"]

    lacking = ch.run(repo.MISSING, **span, after="doc://a", upto="doc://y")
    # A statement copies at most `rows` of them; the next one copies the rest.
    ch.run(repo.FILL, **span, after="doc://a", upto="doc://y", rows=2)
    assert len(ch.run(_INDEXED)) == 3
    assert int(ch.run(repo.MISSING, **span, after="doc://a", upto="doc://y")[0]["n"]) == 1
    ch.run(repo.FILL, **span, after="doc://a", upto="doc://y", rows=2)

    assert int(lacking[0]["n"]) == 3
    indexed = [
        {**r, "doc_version": int(r["doc_version"]), "width": int(r["width"])}
        for r in ch.run(_INDEXED)
    ]
    assert indexed == [
        {"source_uri": uri, "doc_version": v, "agent": "a1", "user_id": "u1"}
        | {"session_id": "s1", "width": 3072}
        for uri, v in (
            ("doc://b-live", 1),
            ("doc://c-twice", 1),
            ("doc://j-indexed", 1),
            ("doc://k-new-version", 2),
        )
    ]
    # Run again, it copies nothing.
    assert int(ch.run(repo.MISSING, **span, after="doc://a", upto="doc://y")[0]["n"]) == 0
    ch.run(repo.FILL, **span, after="doc://a", upto="doc://y", rows=9)
    assert len(ch.run(_INDEXED)) == 4
    # The retired document's row would be a dead row; the counts say so.
    ch.run(_RETIRE, uri="doc://b-live")
    scope = {"org": "o", "ns": "docs", "model": "m"}
    counts = ch.run(repo.COUNTS, **scope, after="doc://a", upto="doc://j")[0]
    assert {k: int(v) for k, v in counts.items()} == {"n": 2, "keys": 2, "dead": 1, "expired": 0}
    # The range with no end holds what follows; a row of the key a second time, and a
    # row whose chunk is gone, are counted there.
    ch.run(_TURNED, ns="docs", model="m", uri="doc://k-new-version", v=2, turn=0.0)
    ch.run(_TURNED, ns="docs", model="m", uri="doc://zz-no-chunk", v=1, turn=0.0)
    counts = ch.run(repo.COUNTS_TAIL, **scope, after="doc://j")[0]
    assert {k: int(v) for k, v in counts.items()} == {"n": 4, "keys": 3, "dead": 1, "expired": 0}
    (end,) = ch.run(repo.BATCH_END, org="o", ns="docs", model="m", after="doc://d", n=3)
    assert (end["upto"], int(end["n"])) == ("doc://g-other-width", 3)


# An index row whose vector is `turn` away from the first axis: the larger, the farther
# from a vector along that axis.
_TURNED = (
    "INSERT INTO loom.chunk_vectors (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, embedding) SELECT 'o', {ns:String}, {model:String}, {uri:String}, 0, "
    "{v:UInt64}, arrayMap(i -> toFloat32(multiIf(i = 0, 1, i = 1, {turn:Float32}, 0)), "
    "range(3072)) SETTINGS materialize_skip_indexes_on_insert = 0"
)
_TURNED_STAGING = _TURNED.replace("INTO loom.chunk_vectors ", "INTO loom.chunk_vectors_staging ")


@needs_clickhouse
def test_the_nearest_keys_are_the_live_candidates_each_once_without_the_own_chunk(
    tmp_path: Path,
) -> None:
    """Of a vector's candidates the statement keeps the keys nearest first, each once,
    without a retired version and without the chunk the vector came from; a retired
    row still takes one of the candidates, so fewer of them leave fewer keys. The
    recall check reads the staging table, which holds the same rows here as the index
    table a search reads."""
    ch = _Local(tmp_path, "chunk_supersessions", "chunk_vectors", "chunk_vectors_staging")
    held = [
        ("doc://own", 2, 0.0),
        ("doc://own", 1, 0.0),  # the version before it, retired
        ("doc://a", 1, 0.1),
        ("doc://a", 1, 0.1),  # the key in two index rows: kept once
        ("doc://b-retired", 1, 0.2),
        ("doc://c", 1, 0.3),
        ("doc://d", 1, 0.4),
    ]
    # The namespace's rows go into each table with one insert. They are one part, which
    # no merge touches, so the part holds no graph and the candidates are the exact
    # nearest.
    for table in ("chunk_vectors", "chunk_vectors_staging"):
        ch.run(
            f"INSERT INTO loom.{table} (org, namespace, embedding_model, source_uri, "
            "chunk_idx, doc_version, embedding) SELECT 'o', 'docs', 'm', r.1, 0, r.2, "
            "arrayMap(i -> toFloat32(multiIf(i = 0, 1, i = 1, r.3, 0)), range(3072)) "
            f"FROM (SELECT arrayJoin({held!r}) AS r) "
            "SETTINGS materialize_skip_indexes_on_insert = 0"
        )
    ch.run(_RETIRE, uri="doc://own")
    ch.run(_RETIRE, uri="doc://b-retired")
    for other in ({"ns": "other", "model": "m"}, {"ns": "docs", "model": "m2"}):
        for turned in (_TURNED, _TURNED_STAGING):
            ch.run(turned, uri="doc://other", v=1, turn=0.0, **other)
    asked = {"org": "o", "ns": "docs", "idx": ["docs"], "model": "m"}
    own = {"of_uri": "doc://own", "of_idx": 0, "of_v": 2}

    def nearest(c: int, k: int) -> list[tuple[str, int]]:
        rows = ch.run(repo.NEAREST_KEYS_STAGING, **asked, **own, c=c, k=k)
        assert all(int(r["chunk_idx"]) == 0 for r in rows)
        return [(r["source_uri"], int(r["doc_version"])) for r in rows]

    assert nearest(160, 20) == [("doc://a", 1), ("doc://c", 1), ("doc://d", 1)]
    assert nearest(160, 2) == [("doc://a", 1), ("doc://c", 1)]
    # Four candidates are the two versions of the own chunk and the key held twice.
    assert nearest(4, 20) == [("doc://a", 1)]
    flagged = ch.run(repo.CANDIDATES_OF_STORED, **asked, **own, c=160)
    assert len(flagged) == 7 and sum(int(r["retired"]) for r in flagged) == 2
    assert flagged[0]["source_uri"] == "doc://own" and float(flagged[0]["distance"]) < 1e-6
    # The same rows as the candidate statement returns for that vector sent to it, from
    # the index table.
    sent = ch.run(repo.CANDIDATES, **asked, q=[1.0] + [0.0] * 3071, c=160)
    assert [(r["source_uri"], r["doc_version"], r["retired"]) for r in sent] == [
        (r["source_uri"], r["doc_version"], r["retired"]) for r in flagged
    ]
    # A key the table does not hold fails the statement: its vector reads as an empty
    # one, which no stored vector can be compared with.
    gone = {"of_uri": "doc://gone", "of_idx": 0, "of_v": 1, "c": 160, "k": 20}
    with pytest.raises(AssertionError, match="must have equal sizes"):
        ch.run(repo.NEAREST_KEYS_STAGING, **asked, **gone)
    # With no row to compare, the statement is sound and returns nothing: ClickHouse
    # analyzes it on a table that holds no row of the key.
    nowhere = {**asked, "ns": "none", "idx": ["none"]}
    assert ch.run(repo.NEAREST_KEYS_STAGING, **nowhere, **gone) == []
    # So a check reads how many of the keys it kept the namespace's staging rows hold: a
    # key in two rows once, and not one of another namespace, model or version.
    kept = [("doc://a", 0, 1), ("doc://c", 0, 1), ("doc://c", 0, 2), ("doc://other", 0, 1)]
    scope = {"org": "o", "ns": "docs", "model": "m"}
    held = ch.run(repo.HELD_KEYS_STAGING, **scope, keys=kept + [("doc://gone", 0, 1)])
    assert int(held[0]["n"]) == 2
    # The sample is a row per staging row: the key in two rows comes twice, side by side.
    drawn = [r["source_uri"] for r in ch.run(repo.SAMPLE_STAGING, **scope, n=30)]
    assert len(drawn) == 7 and drawn.count("doc://a") == 2
    assert drawn[drawn.index("doc://a") + 1] == "doc://a"


@needs_clickhouse
def test_chunks_of_one_vector_order_by_key_in_the_index_and_in_the_exact_scan(
    tmp_path: Path,
) -> None:
    """One text under thirty addresses is thirty chunks at distance zero from each
    other. Both statements break the tie by key, so the twenty keys kept of the
    candidates hold the exact ten, whichever chunk the vector came from."""
    ch = _Local(tmp_path, "chunks", "chunk_supersessions", "chunk_vectors_staging")
    ch.run(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
        "embedding_model, embedding_dim, embedding, doc_version) SELECT 'o', 'docs', "
        f"concat('doc://copy/', leftPad(toString(number), 2, '0')), 0, 'text', 'm', 3072, {VECTOR}, 1 "
        "FROM numbers(30)"
    )
    scope = {"org": "o", "ns": "docs", "model": "m"}
    ch.run(repo.FILL_STAGING, **scope, dim=3072, after="", upto="doc://z", rows=100)
    uris = [f"doc://copy/{n:02d}" for n in range(30)]

    for own in (uris[0], uris[17], uris[29]):
        of = {"of_uri": own, "of_idx": 0, "of_v": 1}
        kept = ch.run(repo.NEAREST_KEYS_STAGING, **scope, idx=["docs"], **of, c=160, k=20)
        exact = ch.run(repo.EXACT_NEIGHBOURS_STAGING, **scope, dim=3072, **of, k=10)
        others = [uri for uri in uris if uri != own]
        assert [r["source_uri"] for r in exact] == others[:10]
        assert [r["source_uri"] for r in kept] == others[:20]
        # Both statements return the distance, and it is the same number in both.
        assert {float(r["distance"]) for r in kept} == {float(r["distance"]) for r in exact}
    nearest = repo.NEAREST_KEYS_STAGING
    assert nearest.startswith("SELECT source_uri, chunk_idx, doc_version, distance FROM ")
    assert nearest.endswith(
        "ORDER BY distance ASC, source_uri, chunk_idx, doc_version "
        "LIMIT 1 BY source_uri, chunk_idx, doc_version LIMIT {k:UInt32}"
    )
    assert repo.EXACT_NEIGHBOURS_STAGING.endswith(
        "ORDER BY distance ASC, source_uri, chunk_idx, doc_version "
        "LIMIT 1 BY source_uri, chunk_idx, doc_version LIMIT {k:UInt32}"
    )


@needs_clickhouse
def test_more_copies_of_one_vector_than_candidates_still_find_every_neighbour(
    tmp_path: Path,
) -> None:
    """One text under thirty addresses, read with twelve candidates: which twelve of
    the thirty the read returns is ClickHouse's choice, and the exact scan names the
    ten smallest keys of them all. The kept keys are at the exact neighbours' distance,
    so the check counts every neighbour found, whichever copies came back."""
    ch = _Local(tmp_path, "chunks", "chunk_supersessions", "chunk_vectors_staging")
    scope = {"org": "o", "ns": "docs", "model": "m"}
    # Two parts, the larger addresses first: the read does not meet the keys in order.
    for first in (15, 0):
        ch.run(
            "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
            "embedding_model, embedding_dim, embedding, doc_version) SELECT 'o', 'docs', "
            "concat('doc://copy/', leftPad(toString(number + {first:UInt32}), 2, '0')), 0, "
            f"'text', 'm', 3072, {VECTOR}, 1 FROM numbers(15)",
            first=first,
        )
        ch.run(repo.FILL_STAGING, **scope, dim=3072, after="", upto="doc://z", rows=100)
    uris = [f"doc://copy/{n:02d}" for n in range(30)]

    def keyed(rows: list[dict[str, Any]]) -> dict[tuple[str, int, int], float]:
        return {repo._key(r): float(r["distance"]) for r in rows}

    for own in (uris[0], uris[17], uris[29]):
        of = {"of_uri": own, "of_idx": 0, "of_v": 1}
        kept = keyed(ch.run(repo.NEAREST_KEYS_STAGING, **scope, idx=["docs"], **of, c=12, k=20))
        exact = keyed(ch.run(repo.EXACT_NEIGHBOURS_STAGING, **scope, dim=3072, **of, k=10))
        assert [key[0] for key in exact] == [uri for uri in uris if uri != own][:10]
        # Twelve candidates, the vector's own chunk among them or not.
        assert len(kept) in (11, 12) and (own, 0, 1) not in kept
        assert vi.neighbours_found(kept, exact) == (10, 10)


@needs_clickhouse
def test_the_exact_scan_names_a_key_once_at_its_nearest_row(tmp_path: Path) -> None:
    """`loom.chunks`, and so its copy, can hold one key in two live rows. The exact scan
    names the key once, at the distance of its nearer row, and the neighbour that follows
    takes the place the second row would have had. So a key the index does not return is a
    neighbour missed, whatever lies at the distance of its farther row."""
    ch = _Local(tmp_path, "chunks", "chunk_supersessions", "chunk_vectors_staging")
    held = [
        ("doc://own", 0.0),
        ("doc://a", 0.1),
        ("doc://k-twice", 0.2),
        ("doc://b", 0.3),
        ("doc://k-twice", 0.35),  # the key's second live row, farther
        ("doc://x", 0.35),  # another chunk at that distance
        ("doc://z", 0.5),
    ]
    ch.run(
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
        "embedding_model, embedding_dim, embedding, doc_version) "
        "SELECT 'o', 'docs', r.1, 0, 'text', 'm', 3072, "
        "arrayMap(i -> toFloat32(multiIf(i = 0, 1, i = 1, r.2, 0)), range(3072)), 1 "
        f"FROM (SELECT arrayJoin({held!r}) AS r)"
    )
    asked = {"org": "o", "ns": "docs", "model": "m", "dim": 3072}
    ch.run(repo.FILL_STAGING, **asked, after="", upto="doc://zz", rows=100)
    own = {"of_uri": "doc://own", "of_idx": 0, "of_v": 1}

    rows = ch.run(repo.EXACT_NEIGHBOURS_STAGING, **asked, **own, k=4)

    assert [r["source_uri"] for r in rows] == ["doc://a", "doc://k-twice", "doc://b", "doc://x"]
    exact = repo._distances(rows)
    twice, b = exact[("doc://k-twice", 0, 1)], exact[("doc://b", 0, 1)]
    assert exact[("doc://a", 0, 1)] < twice < b < exact[("doc://x", 0, 1)]
    # An index that returns every neighbour but the key held twice missed one of four.
    found = {key: distance for key, distance in exact.items() if key[0] != "doc://k-twice"}
    assert vi.neighbours_found(found, exact) == (3, 4)


def test_the_recall_check_filters_the_rows_the_candidate_statement_returned() -> None:
    """The candidate statement is the subquery, as it is: its `WHERE` holds
    partition-key columns only, and the retired rows leave after its `LIMIT`. A filter
    inside it would be applied after the graph and return a short page."""
    staged = repo.CANDIDATES_OF_STORED.replace("loom.chunk_vectors ", "loom.chunk_vectors_staging ")
    assert staged.count("loom.chunk_vectors_staging ") == 2
    assert f" FROM ({staged}) WHERE NOT retired " in repo.NEAREST_KEYS_STAGING
    after_scope = repo.CANDIDATES.split("AND embedding_model = {model:String} ")[1]
    assert after_scope == "ORDER BY distance ASC LIMIT {c:UInt32}"
    # The build's read is that statement with a stored vector as its reference, taken
    # by a scalar subquery: the text after the reference is the candidate statement's.
    # The subquery is an aggregate, which has a value where no row holds the key.
    head, reference = "WITH (SELECT any(CAST(embedding AS Array(Float32))) ", "{q:Array(Float32)}"
    assert repo.CANDIDATES_OF_STORED.startswith(head)
    assert repo.CANDIDATES_OF_STORED.endswith(") AS q " + repo.CANDIDATES.replace(reference, "q"))
    for read in (repo.NEAREST_KEYS_STAGING, repo.EXACT_NEIGHBOURS_STAGING):
        assert reference not in read
    assert "embedding" not in repo.SAMPLE_STAGING.split(" FROM ")[0]


_INDEX_ROWS = (
    "INSERT INTO loom.chunk_vectors (org, namespace, embedding_model, source_uri, chunk_idx, "
    f"doc_version, embedding) SELECT 'o', 'docs', 'm', toString(number), 0, 1, {VECTOR} "
    "FROM numbers({n:UInt32}) SETTINGS materialize_skip_indexes_on_insert = {graph:UInt8}"
)


@needs_clickhouse
def test_the_rescoring_estimate_counts_a_part_without_a_graph_at_its_full_size(
    tmp_path: Path,
) -> None:
    """A part that holds a graph adds the rows a candidate read rescores from it, at
    most; a part written without one adds every row, since ClickHouse scans it."""
    ch = _Local(tmp_path, "chunk_vectors")
    ch.run(_INDEX_ROWS, n=5, graph=1)
    ch.run(_INDEX_ROWS, n=4, graph=0)
    ids = [r["partition_id"] for r in ch.run(repo.PARTITION_IDS, org="o", ns="docs", model="m")]
    assert len(ids) == 1

    parts = ch.run(repo.PARTS, table="chunk_vectors", ids=ids, graph_rows=2)[0]

    assert (int(parts["parts"]), int(parts["n"])) == (2, 9)
    assert int(parts["estimate"]) == 2 + 4 and sorted(parts["part_rows"]) == [4, 5]
    assert int(ch.run(repo.PARTS, table="chunk_vectors", ids=ids, graph_rows=9)[0]["estimate"]) == 9
    assert vi.RESCORED_ROWS_PER_GRAPH == 2560


_STATE_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, written_at) "
    "SELECT 'o', {ns:String}, {slot:String}, {value:String}, {detail:String}, "
    "now64(3) - toIntervalSecond({ago:Int32})"
)


@needs_clickhouse
def test_the_state_read_computes_every_age_and_a_write_carries_the_times(
    tmp_path: Path,
) -> None:
    """One row per namespace, each slot's newest row, with ClickHouse's own ages; a
    `build` row keeps the times of the row it replaces that the writer names, stamps
    the ones it asks for and lands as the newest."""
    ch = _Local(tmp_path, "chunk_vector_state")
    ch.run(_STATE_ROW, ns="docs", slot="method", value="hnsw", detail="{}", ago=100)
    ch.run(_STATE_ROW, ns="docs", slot="reset", value="", ago=50, detail='{"reason": "reembed"}')
    ch.run(
        _STATE_ROW,
        ns="erased",
        slot="reset",
        value="",
        ago=5,
        detail='{"drop": "pending", "reason": "erasure"}',
    )
    write = {"org": "o", "ns": "docs", "actor": "process:x"}

    ch.run(S.write_build, **write, value="building", detail='{"phase": "drop", "reset": 7}',
           keep=[], stamp=[vi.STARTED_AT, vi.FILL_STARTED_AT])  # fmt: skip
    ch.run(S.write_build, **write, value="building", detail='{"phase": "fill"}',
           keep=[vi.FILL_STARTED_AT, vi.STARTED_AT, vi.READY_AT], stamp=[vi.DROPPED_AT])  # fmt: skip

    states = {s.namespace: s for s in map(vi.index_state, ch.run(S.build_states))}
    assert set(states) == {"docs", "erased"}
    held = states["docs"]
    assert (held.method, held.build, held.reset_pending) == (vi.HNSW, vi.BUILDING, False)
    assert 99_000 <= held.method_age_ms < 160_000 and 0 <= held.build_age_ms < 60_000
    assert held.reset > 0
    assert {k: v for k, v in held.detail.items() if k not in vi.ROW_TIMES} == {"phase": "fill"}
    assert set(held.ages_ms) == {vi.STARTED_AT, vi.DROPPED_AT}
    assert 0 <= held.ages_ms[vi.DROPPED_AT] <= held.ages_ms[vi.STARTED_AT] < 60_000
    assert vi.FILL_STARTED_AT in held.detail  # carried: the drop of an erasure waits on it
    wait = ch.run(S.fill_wait, org="o", ns=["docs"])
    assert 60_000 < int(wait[0]["wait_ms"]) <= 120_000
    erased = states["erased"]
    assert (erased.method, erased.build, erased.reset_pending) == ("", "", True)
    assert erased.detail == {} and erased.ages_ms == {}
    one = vi.index_state(ch.run(S.build_state, org="o", ns="docs")[0])
    assert (one.reset, one.detail) == (held.reset, held.detail)
    assert ch.run(S.build_state, org="o", ns="none") == []
    # A write with nothing kept clears the times.
    ch.run(S.write_build, **write, value="off", detail="{}", keep=[], stamp=[])
    off = vi.index_state(ch.run(S.build_state, org="o", ns="docs")[0])
    assert (off.build, off.detail, off.ages_ms) == (vi.OFF, {}, {})


@needs_clickhouse
def test_the_indexed_namespaces_say_whether_each_holds_a_method_row(
    tmp_path: Path,
) -> None:
    ch = _Local(tmp_path, "chunk_vector_state", "chunk_vectors")
    rows = (
        "INSERT INTO loom.chunk_vectors (org, namespace, embedding_model, source_uri, chunk_idx, "
        f"doc_version, embedding) SELECT {{org:String}}, {{ns:String}}, 'm', 'u', 0, 1, {VECTOR} "
        "SETTINGS materialize_skip_indexes_on_insert = 0"
    )
    for org, ns in (("o", "indexed"), ("o", "off"), ("o", "orphan"), ("o2", "indexed")):
        ch.run(rows, org=org, ns=ns)
    ch.run(_STATE_ROW, ns="indexed", slot="method", value="hnsw", detail="{}", ago=1)
    ch.run(_STATE_ROW, ns="off", slot="method", value="brute_force", detail="{}", ago=1)
    ch.run(_STATE_ROW, ns="orphan", slot="build", value="building", detail="{}", ago=1)

    assert ch.run(repo.INDEXED_NAMED) == [
        {"org": "o", "namespace": "indexed", "named": True},
        {"org": "o", "namespace": "off", "named": True},
        {"org": "o", "namespace": "orphan", "named": False},
        {"org": "o2", "namespace": "indexed", "named": False},
    ]


async def test_the_budget_at_zero_drops_a_ready_index_after_the_wait(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the index turned off for the deployment a ready index gets no stamp. The
    pass writes a `building` row, which vouches for nothing, keeps the partitions
    while a search or a write that began before that row may still run and a fill
    statement can still commit, then drops them and writes `off`."""
    monkeypatch.setattr(settings, BUDGET, 0)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready(fill_started_at=3600)
    assert _vouched(ch.state())

    assert await build.run_once() == {vi.BUILDING: 1, "swept": 0}
    assert ch.builds == [(vi.BUILDING, {"phase": vi.PHASE_DROP}, [vi.STARTED_AT])]
    assert _drops(ch) == 0 and not _vouched(ch.state())
    ch.elapse(89)
    assert await build.run_once() == {"waiting": 1, "swept": 0}
    ch.elapse(1)
    ch.times[SCOPE][vi.FILL_STARTED_AT] = 119_000
    assert await build.run_once() == {"waiting": 1, "swept": 0}  # a fill may still commit
    assert _drops(ch) == 0
    ch.elapse(1)
    assert await build.run_once() == {vi.OFF: 1, "swept": 0}

    assert _drops(ch) == 1 and ch.index[SCOPE] == []
    assert ch.written() == [vi.BUILDING, vi.OFF] and ch.state().method == vi.HNSW
    # Off is where it stays: no fleet read, no fill, no stamp and no drop at a budget of 0.
    held = len(ch.calls)
    await build.run_once()
    issued = [sql for _, sql, _, _ in ch.calls[held:]]
    assert issued[:2] == [S.build_states, repo.INDEXED_NAMED] and _drops(ch) == 1
    assert not any("loom.instances" in sql or sql in (S.write_build, repo.FILL) for sql in issued)


async def test_the_budget_at_zero_waits_from_the_row_a_build_began_with(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that was waiting to drop wrote the row no search trusts already: the
    wait counts from it, and no second row is written."""
    monkeypatch.setattr(settings, BUDGET, 0)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.index[SCOPE] = _doc(1)
    ch.begun()  # 31 s ago

    assert await build.run_once() == {"waiting": 1, "swept": 0}
    assert ch.builds == [] and _drops(ch) == 0
    ch.elapse(59)
    assert await build.run_once() == {vi.OFF: 1, "swept": 0}
    assert _drops(ch) == 1 and ch.written() == [vi.OFF]


async def test_an_index_turned_on_again_is_built_from_an_empty_partition(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget unset again: a namespace whose method stayed `hnsw` is built again."""
    monkeypatch.setattr(settings, BUDGET, 0)
    ch.add(1, 2)
    ch.method(vi.HNSW)
    ch.ready()
    await _until(ch, vi.OFF)

    monkeypatch.setattr(settings, BUDGET, None)
    await _until(ch, vi.READY)

    assert sorted(ch.index[SCOPE]) == sorted(_doc(1) + _doc(2)) and _vouched(ch.state())


async def test_the_budget_at_zero_drops_again_what_a_late_writer_left(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hourly: index rows written after the drop, by a process that had not read the
    setting, are dropped. At any other budget an index that is off is left to its build."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.rows[SCOPE]["build"] = vi.OFF
    ch.index[SCOPE] = _doc(1)
    monkeypatch.setattr(settings, BUDGET, 0)

    assert await build.run_once() == {"swept": 0}

    assert _drops(ch) == 1 and ch.index[SCOPE] == [] and ch.builds == []


async def _life(ch: _CH) -> list[dict[str, int]]:
    """Five passes a minute apart: an index built from nothing to `ready`, one turned
    off, a `build` row whose `method` row is gone and index rows of a namespace with
    none."""
    ch.add(1, 2, 3)
    ch.method(vi.HNSW, age_s=0)
    ch.index[(ORG, "off")] = _doc(2)
    ch.method(vi.BRUTE_FORCE, scope=(ORG, "off"))
    ch.rows[(ORG, "off")]["build"] = vi.READY
    ch.rows[(ORG, "gone")] = {**ch._row((ORG, "gone")), "build": vi.BUILDING}
    ch.index[(ORG, "orphan")] = _doc(9)
    outcomes = []
    for _ in range(5):
        outcomes.append(await build.run_once())
        ch.elapse(60)
    return outcomes


async def test_a_namespace_that_holds_only_postings_rows_changes_no_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse's build state groups every slot, so a namespace that holds only
    postings rows is an all-empty state there; Postgres's build-slot reads leave it
    out. Every pass, its own reads and its sweep answer, read and write the same with
    or without those states."""
    without = _install(monkeypatch, _CH())
    outcomes = await _life(without)
    padded = _CH()
    for scope in ((ORG, "postings"), ("p", "postings")):
        padded._row(scope)
    _install(monkeypatch, padded)

    assert await _life(padded) == outcomes
    assert [c[:3] for c in padded.calls] == [c[:3] for c in without.calls]
    assert padded.builds == without.builds and padded.index == without.index
    assert without.state().build == vi.READY and outcomes[0]["swept"] == 1
    assert (ORG, "gone") not in without.rows
    assert padded.state((ORG, "off")).build == vi.OFF


@pytest.mark.parametrize("route", ["rebuild", "turned off", "disabled", "orphan", "late writer"])
async def test_each_drop_of_a_pass_is_inside_the_builds_journal_path(
    ch: _CH,
    monkeypatch: pytest.MonkeyPatch,
    census_guard: Callable[[Any], None],
    route: str,
) -> None:
    """A pass drops a namespace's partitions before it copies them again, once the
    method is turned off, once every index is turned off for the deployment, for a
    namespace with no `method` row and for what a late writer left, each time with the
    erasure step's own statement while the guard refuses a drop outside a journal path
    that holds the index table. Fails when a drop runs outside the build's path: the
    turn or the pass fails, and a server counts a governance bypass."""
    census_guard(ch)
    failures: list[str] = []
    hooks = replace(build.DOCUMENTS.hooks, note_failure=lambda e, what="": failures.append(what))
    monkeypatch.setattr(build, "DOCUMENTS", replace(build.DOCUMENTS, hooks=hooks))
    ch.add(1)
    ch.index[SCOPE] = _doc(1)
    if route in ("rebuild", "disabled"):
        ch.method(vi.HNSW)
        ch.begun()
        ch.elapse(60)
    elif route == "turned off":
        ch.ready(fill_started_at=3600)
        ch.method(vi.BRUTE_FORCE)
    elif route == "late writer":
        ch.method(vi.HNSW)
        ch.rows[SCOPE]["build"] = vi.OFF
    if route in ("disabled", "late writer"):
        monkeypatch.setattr(settings, BUDGET, 0)

    outcome = await build.run_once()

    assert failures == [] and "errors" not in outcome
    assert governance_journal.bypasses() == []
    assert _drops(ch) == 1
    # A rebuild copies the namespace's chunks again after its drop, into the staging table.
    assert ch.index[SCOPE] == []
    assert ch.staging.get(SCOPE, []) == (_doc(1) if route == "rebuild" else [])
    # Outside the build the guard refuses the same step's drop.
    ch.index[SCOPE] = _doc(1)
    with pytest.raises(GovernanceBypass, match="loom.chunk_vectors"):
        await build.DOCUMENTS.hooks.drop(ORG, NS)


@pytest.mark.parametrize(
    "plane",
    [build.DOCUMENTS, memory_build.MEMORY, memory_build.MEMORY_CHUNKS],
    ids=lambda p: p.spec.index_table,
)
async def test_a_build_drops_either_index_table_inside_its_journal_path(
    monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None], plane: engine.Plane
) -> None:
    """The document index and the memory indexes are dropped by the same build, each
    through its plane's erasure step, the staging table's partition first: every table
    is the build's path's."""
    drops = RecordingCH().on("_partition_id", [{"partition_id": "0af3", "n": 2}])
    drops.install(monkeypatch)
    census_guard(drops)

    await engine._drop(plane, ORG, NS)

    sent = drops.statements("DROP PARTITION ID", kind="execute")
    assert [s.sql.split(" DROP PARTITION ID ")[0] for s in sent] == [
        f"ALTER TABLE {plane.spec.staging_table}",
        f"ALTER TABLE {plane.spec.index_table}",
    ]
    assert all(s.params == {"partition_id": "0af3"} for s in sent)
    assert governance_journal.bypasses() == []
    assert governance_journal.REMOVAL_PATHS["vector_index.build"].tables == {
        table
        for spec in (
            build.DOCUMENTS.spec,
            memory_build.MEMORY.spec,
            memory_build.MEMORY_CHUNKS.spec,
            *CLASS_INDEXES.values(),
        )
        for table in (spec.index_table, spec.staging_table, spec.state_table)
    }


@pytest.mark.parametrize(
    "plane",
    [build.DOCUMENTS, memory_build.MEMORY, memory_build.MEMORY_CHUNKS],
    ids=lambda p: p.spec.index_table,
)
async def test_a_sweep_deletes_a_build_row_with_no_method_inside_the_builds_journal_path(
    monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None], plane: engine.Plane
) -> None:
    """An `off` build row with no `method` row beside it, which the build left of a row a
    build wrote behind an erasure of the namespace's state, is deleted by the sweep with
    the erasure step's own statement while the guard refuses a delete outside a journal
    path that holds the state table. Fails when the delete runs outside the build's path:
    the sweep raises, and a server counts a governance bypass."""
    sent = RecordingCH()
    sent.on(f"FROM {plane.spec.index_table} GROUP BY", [])  # no index rows
    sent.on(f"FROM {plane.spec.staging_table} GROUP BY", [])  # no staging rows
    sent.on("system.mutations", [{"is_done": 1}])
    sent.install(monkeypatch)
    census_guard(sent)
    left = vi.IndexState(ORG, NS, "", 0, 0, False, vi.OFF, 0, {}, {})

    assert await engine.sweep(plane, [left]) == 1

    [delete] = sent.statements("DELETE FROM", kind="execute")
    assert f"DELETE FROM {plane.spec.state_table}" in delete.sql
    # The index's own build row: the chunk index's shares the memory index's table.
    assert "slot = {slot:String}" in delete.sql
    assert delete.params["slot"] == plane.spec.slot(vi.BUILD)
    assert governance_journal.bypasses() == []
    # Outside the sweep the guard refuses the same step's delete.
    with pytest.raises(GovernanceBypass, match=plane.spec.state_table):
        await plane.hooks.delete_build_row(ORG, NS)


# -- the warm-ups: every replica loads a ready index's graphs before searches read it --


def _warm(ch: _CH, scope: tuple[str, str] = SCOPE) -> dict[str, Any]:
    """The replicas' entries the namespace's `build` row holds."""
    return dict(ch.state(scope).detail.get(vi.WARM) or {})


def _two_replicas(ch: _CH, *, second_started: float = 0) -> None:
    ch.replica_starts = [
        {"replica": "ch-1", "started": 0},
        {"replica": "ch-2", "started": second_started},
    ]


async def test_a_ready_index_is_warmed_on_every_replica_each_pass(ch: _CH) -> None:
    """The pass that vouches sends one candidate read to every replica, records each
    that answered at its own clock's time, and counts none cold."""
    _two_replicas(ch)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()

    await build.run_once()

    assert ch.written() == [vi.READY]
    assert _warm(ch) == {
        "ch-1": {"at": 1000.0, "cold": False},
        "ch-2": {"at": 1000.0, "cold": False},
    }
    (read,) = [c for c in ch.calls if c[1] == WARM]
    assert read[3]["skip_unavailable_shards"] == 1
    assert ch.scoped[WARM] == vi.VERIFY_READ_SECONDS
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {"ch-1": 0, "ch-2": 0}}

    # A replica still warm since its start keeps its entry.
    ch.elapse(60)
    await build.run_once()
    assert _warm(ch)["ch-1"] == {"at": 1000.0, "cold": False}


async def test_the_first_ready_row_holds_the_warm_up_of_every_replica(ch: _CH) -> None:
    """The parts a swap moved in are loaded nowhere: the pass that first writes `ready`
    warms them on every replica, so searches read the graph from that row on."""
    _two_replicas(ch)
    ch.add(1, 2)
    ch.method(vi.HNSW)

    await _until(ch, vi.READY)

    entries = _warm(ch)
    assert set(entries) == {"ch-1", "ch-2"} and not any(e["cold"] for e in entries.values())
    reps = (warm.ReplicaStart("ch-1", 0), warm.ReplicaStart("ch-2", 0))
    assert warm.is_warm(ch.state().detail, reps)


async def test_the_first_ready_row_warms_once_and_counts_a_silent_replica_once(ch: _CH) -> None:
    """The pass that first writes `ready` sends one warm-up read, the build's only one:
    no graph served before it. A replica that did not answer is counted cold once."""
    _two_replicas(ch)
    ch.warm_reaches = ["ch-1"]
    ch.add(1, 2)
    ch.method(vi.HNSW)

    await _until(ch, vi.READY)

    assert len(ch.statements(WARM)) == 1 and set(_warm(ch)) == {"ch-1"}
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {"ch-1": 0, "ch-2": 1}}


async def test_a_replica_that_does_not_answer_stays_cold_and_is_counted(ch: _CH) -> None:
    """A replica the warm-up did not reach has no entry, so searches scan, and the
    pass's gauge counts the index cold on it. The index is vouched for all the same."""
    _two_replicas(ch)
    ch.warm_reaches = ["ch-1"]
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()

    await build.run_once()

    assert ch.written() == [vi.READY] and _vouched(ch.state())
    assert set(_warm(ch)) == {"ch-1"}
    reps = (warm.ReplicaStart("ch-1", 0), warm.ReplicaStart("ch-2", 0))
    assert not warm.is_warm(ch.state().detail, reps)
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {"ch-1": 0, "ch-2": 1}}


async def test_a_restarted_replica_is_warmed_again_with_its_load_time(ch: _CH) -> None:
    """A replica that started after its entry reads cold; the next warm-up records it
    again with the time from its start, which a later re-warm after a miss keeps."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    await build.run_once()
    assert _warm(ch) == {"ch-1": {"at": 1000.0, "cold": False}}

    ch.replica_starts = [{"replica": "ch-1", "started": 1500}]
    warm.reset()  # the replicas' starts are kept for 5 s
    ch.elapse(600)
    await build.run_once()
    assert _warm(ch) == {"ch-1": {"at": 1600.0, "cold": False, "ms": 100_000}}

    # Its searches then missed the cache: the pass marks it cold and warms it again.
    ch.evicted = ["ch-1"]
    ch.elapse(60)
    await build.run_once()
    assert _warm(ch) == {"ch-1": {"at": 1660.0, "cold": False, "ms": 100_000}}


async def test_a_miss_on_a_replica_the_warm_up_does_not_reach_leaves_it_cold(ch: _CH) -> None:
    """A replica whose searches missed the cache is cold until a warm-up answers on it."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    await build.run_once()

    ch.evicted, ch.warm_reaches = ["ch-1"], []
    ch.elapse(60)
    await build.run_once()

    assert _warm(ch) == {"ch-1": {"at": 1000.0, "cold": True}}
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {"ch-1": 1}}


async def test_a_worn_index_rebuilt_while_it_serves_keeps_this_passs_cold_marks(
    ch: _CH,
) -> None:
    """The row a worn index's rebuild begins with carries the replicas as this pass's
    warm-up left them, not as the row before it held them: a replica the pass found
    missing the cache stays cold while the old graph serves."""
    ch.add(1, 2, 3, 4, 5)
    ch.method(vi.HNSW)
    ch.ready(audited_at=3601, warm={"ch-1": {"at": 500.0, "cold": False}})
    ch.add(1, 2, live=False)  # 4 of 10 rows dead: worn
    ch.evicted, ch.warm_reaches = ["ch-1"], []

    await build.run_once()

    state = ch.state()
    assert state.build == vi.BUILDING and state.serving_graph() is not None
    assert _warm(ch) == {"ch-1": {"at": 500.0, "cold": True}}


async def test_a_pass_past_its_budget_stamps_the_indexes_left_with_no_warm_up(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warm-up waits for its slowest replica: once the pass's budget is spent the turns
    after it send none and still write their stamps, and a replica the pass found missing
    the cache stays cold on their graphs until a later pass warms them."""
    clock = ManualClock()
    monkeypatch.setattr(engine.time, "monotonic", clock.monotonic)
    for name in ("a", "b"):
        scope = (ORG, name)
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)
        ch.ready(scope=scope, warm={"ch-1": {"at": 500.0, "cold": False}})
    ch.evicted, ch.searches = ["ch-1"], {(ORG, "a"): 5}
    ch.after_warm = lambda: clock.advance(engine.PASS_BUDGET_SECONDS + 1)

    await build.run_once()

    assert len([c for c in ch.calls if c[1] == WARM]) == 1
    assert ch.written() == [vi.READY, vi.READY]
    assert _warm(ch, (ORG, "a")) == {"ch-1": {"at": 1000.0, "cold": False}}
    assert _warm(ch, (ORG, "b")) == {"ch-1": {"at": 500.0, "cold": True}}
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {"ch-1": 1}}


async def test_a_warm_up_past_its_time_limit_or_an_unread_replica_list_still_vouches(
    ch: _CH, caplog: pytest.LogCaptureFixture
) -> None:
    """A warm-up read that passes its time limit changes no entry, and an unread replica
    list counts the index cold under `unread`, as every search reads it then: neither
    costs the index its stamp."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    await build.run_once()
    held = _warm(ch)

    ch.warm_reaches = RuntimeError("Code: 159. TIMEOUT_EXCEEDED")
    ch.elapse(60)
    ch.builds.clear()
    with caplog.at_level(logging.WARNING):
        await build.run_once()
    assert ch.written() == [vi.READY] and _warm(ch) == held
    assert "warm-up o/docs failed" in caplog.text

    ch.warm_reaches, ch.replica_starts = (
        None,
        RuntimeError("Code: 279. ALL_CONNECTION_TRIES_FAILED"),
    )
    warm.reset()
    ch.elapse(60)
    ch.builds.clear()
    await build.run_once()
    assert ch.written() == [vi.READY] and _warm(ch) == held
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {warm.UNREAD: 1}}


async def test_a_warm_up_that_fails_but_by_its_time_limit_marks_every_replica_cold(
    ch: _CH,
) -> None:
    """A graph whose warm-up read fails other than by its time limit, as on index files
    that cannot be read, would fail every search's read too: each replica's entry goes
    cold, so searches take the scan and the alert on cold indexes fires, and the index
    keeps its stamp. A later warm-up that answers warms it again."""
    _two_replicas(ch)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    await build.run_once()
    held = _warm(ch)

    ch.warm_reaches = RuntimeError("Code: 33. DB::Exception: Cannot read all data")
    ch.elapse(60)
    ch.builds.clear()
    await build.run_once()

    assert ch.written() == [vi.READY] and _vouched(ch.state())
    assert _warm(ch) == {replica: {**e, "cold": True} for replica, e in held.items()}
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {"ch-1": 1, "ch-2": 1}}

    ch.warm_reaches = None
    ch.elapse(60)
    await build.run_once()
    assert set(_warm(ch)) == {"ch-1", "ch-2"}
    assert not any(e["cold"] for e in _warm(ch).values())


@pytest.mark.parametrize(
    "error",
    [
        DatabaseError("Code: 202. DB::Exception: Too many simultaneous queries"),
        OverloadedError("every pooled connection was busy"),
        BackendUnavailableError("ClickHouse is unavailable"),
        ConnectionError("connection reset"),
        RuntimeError("Code: 210. DB::NetException: Connection refused"),
    ],
    ids=["too_many_queries", "busy_pool", "unavailable", "reset", "not_reached"],
)
async def test_a_warm_up_clickhouse_cannot_answer_now_leaves_every_entry(
    ch: _CH, error: Exception
) -> None:
    """A warm-up read that meets a busy ClickHouse, a busy pool or a server it does not
    reach says nothing of the index's files: every replica keeps its entry, so searches
    go on reading the graphs, the index keeps its stamp, and the next pass warms it."""
    _two_replicas(ch)
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    await build.run_once()
    held = _warm(ch)

    ch.warm_reaches = error
    ch.elapse(60)
    ch.builds.clear()
    await build.run_once()

    assert ch.written() == [vi.READY] and _vouched(ch.state())
    assert _warm(ch) == held and not any(e["cold"] for e in held.values())
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {"ch-1": 0, "ch-2": 0}}


async def test_a_warm_up_on_a_replica_the_list_lacks_leaves_the_list_unread(ch: _CH) -> None:
    """A warm-up answered on a server the replica list does not name: statements reach
    servers the list does not cover (a cluster the connected server does not know,
    behind a balancer), so the pass drops no entry by that list and counts every index
    it warms cold under `unread`."""
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()
    await build.run_once()
    assert _warm(ch) == {"ch-1": {"at": 1000.0, "cold": False}}

    for name in ("b", "c"):
        scope = (ORG, name)
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)
        ch.ready(scope=scope)
    ch.replica_starts = [{"replica": "ch-2", "started": 0}]
    ch.warm_reaches = ["ch-1"]
    warm.reset()
    ch.elapse(60)
    await build.run_once()

    assert _warm(ch) == {"ch-1": {"at": 1000.0, "cold": False}}
    assert _warm(ch, (ORG, "b")) == _warm(ch, (ORG, "c")) == {"ch-1": {"at": 1060.0, "cold": False}}
    assert warm.cold_scopes() == {DOCUMENT_INDEX.index_name: {warm.UNREAD: 3}}


async def test_only_an_index_searches_read_reports_its_cold_graphs_or_reads_its_searches(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The alert on cold indexes counts the graphs a search waits for: the memory index's
    are warmed, and no search reads them, so its pass neither counts them cold nor reads
    their searches to order its turns."""
    from server.memory.app import vector_index_build as memory_build

    assert build.DOCUMENTS.searched and not memory_build.MEMORY.searched
    monkeypatch.setattr(build, "DOCUMENTS", replace(build.DOCUMENTS, searched=False))
    _two_replicas(ch)
    ch.warm_reaches = ["ch-1"]
    ch.add(1)
    ch.method(vi.HNSW)
    ch.ready()

    await build.run_once()

    assert set(_warm(ch)) == {"ch-1"} and warm.cold_scopes() == {}
    assert ch.statements("FROM loom.agent_events") == []


async def test_cold_indexes_take_their_turn_first_the_most_searched_first(ch: _CH) -> None:
    """Among the indexes a search trusts, the ones some replica has not loaded go
    first, by their searches in the last hour, so the most read are warm soonest."""
    loaded = {vi.WARM: {"ch-1": {"at": 500, "cold": False}}}
    for name in ("a", "b", "c"):
        scope = (ORG, name)
        ch.add(1, scope=scope)
        ch.method(vi.HNSW, scope=scope)
        ch.ready(scope=scope, **(loaded if name == "a" else {}))
    ch.searches = {(ORG, "b"): 5, (ORG, "c"): 10}

    await build.run_once()

    assert [p["ns"] for p in ch.statements("INSERT INTO loom.chunk_vector_state")] == [
        "c",
        "b",
        "a",
    ]
    assert all(_warm(ch, (ORG, name)) for name in ("a", "b", "c"))
    # Once every index is warm on every replica the searches are not read.
    ch.calls.clear()
    ch.elapse(60)
    await build.run_once()
    assert ch.statements("FROM loom.agent_events") == []
