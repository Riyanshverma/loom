"""A document vector search through a namespace's vector index
(`server/knowledge/app/vector_index_read.py`): which namespaces a request reads through
their index, the candidate statement and the keyed read, the filtered read and its
refill, the fallback to the scan, and what the answer says ranked it.

A defect these fail on: a search that reads an index no fresh `ready` row vouches for,
one of another reset, model or width, or one stamped before a process below the
migration beat; an oversized, past-time or brute-force request sent to an index, or a
filtered one whose filters keep too few of its rows; a graph read that asks for more
candidates than the ceiling, or that the engine's cap would turn into a scan; a filtered
read that is refilled more than once, past the rescoring bound or by reading again the
keys it read, served short or before it read every key its refill added, or that names
`filtered` when only label removals filtered it; label removals weighed by anything but a count of the chunk rows they
leave; a retired version sent to the keyed read; a short page
served as whole; a failed or slow index read that fails the search or is tried again at
once; two lists merged out of distance order; an answer that does not name the method
or the reason; a fallback counted against a provider; a distance that differs between
the two tables; an index that lost rows since its build counted them served as a whole
page; a rescoring bound checked for fewer candidates than the read asks for, or raised
by removals that were not read; a fleet read for every org; and a graph read before
every replica has loaded it, a slow graph read named anything but `cold`, or a graph
the request could not read when warm named `cold`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server.core import instances, label_scope, leg_work, naming, request_work
from server.core.ch import class_timeout_s, sequential_reads_var
from server.core.errors import BackendTimeoutError
from server.core.past_time import record_bound_ns
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods, warm
from server.core.vectors.index import state as index_state
from server.knowledge.app import coverage_tally, search, vector_index_read
from server.knowledge.app.search import HybridSearchQuery, hybrid_search
from server.knowledge.domain import vector_index as docs
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.docset import DocSetFilter
from server.knowledge.domain.kinds import created_date_kinds
from server.knowledge.domain.live_chunks import live_copy_at_sql
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import source_candidates
from server.knowledge.store.vector_copy import COPY_TABLE, KEYED_ROWS
from server.observability import degradations, provider_health
from server.settings import settings as live
from tests.unit.clickhouse_local import CLICKHOUSE, COPIED_CHUNKS, ddl, run
from tests.unit.clock_fake import ManualClock

ORG, MODEL, WIDTH = "acme", "m", 8
S = index_state.sql(DOCUMENT_INDEX)
NOTE = "knowledge: vector_index_fallback ({})"
# The path a namespace whose graph does not serve a read takes.
SCAN = methods.class_scan("documents")
# The reason a namespace that follows the class default, `hnsw`, is scanned while no
# graph is asked for: the build's discovery has not found it past the graph minimum.
BELOW = vi.SKIP_BELOW_MIN
# The scan of a namespace the copy holds: its copy ranks, and the keyed read takes the
# chunks of the page.
SCANNED = ["ranked", "keyed"]
# The same under a filter: the count of the keys it ranks first.
KEYED_SCAN = ["counted", *SCANNED]
# The cluster's one replica, started at its clock's 100 s, and the build's warm-up of a
# graph on it at 200 s.
REPLICA = warm.ReplicaStart("ch-1", 100.0)
WARMED = {"ch-1": {"at": 200.0, "cold": False}}


def _state(namespace: str = "docs", *, detail: dict[str, Any] | None = None, **over: Any):
    """A namespace's state as the search reads it: `hnsw`, with a `ready` row of the
    newest reset, the model and the width, written twenty seconds ago, whose graphs the
    one replica has loaded."""
    held = {"reset": 7, "model": MODEL, "width": WIDTH, "estimate": 2560, vi.WARM: WARMED}
    held |= detail or {}
    row = {
        "org": ORG,
        "namespace": namespace,
        "method": vi.HNSW,
        "method_age_ms": 3_600_000,
        "reset": 7,
        "reset_pending": 0,
        "build": vi.READY,
        "build_age_ms": 20_000,
        "build_detail": json.dumps(held),
        **over,
    }
    return vi.index_state(row)


class _CH:
    """Answers the filter count, the candidate statement, the keyed read and the scan,
    and records each with its parameters and settings. The scan's ranking over the copy
    (`vector_copy.ranked`, `ranked`) returns the rows the scan of the chunks would,
    those of a run's addresses for a run of a keyed ranking, and the count of the keys a
    keyed ranking would hold (`counted`) the rows the scope holds, or one past
    `KEYED_ROWS` with `keys_overflow`. The end of a run of a keyed ranking (`run_end`) is
    the first of `runs` past the run before, in namespace "kb", or none past the last.
    The rewrite leg's distances from the query, read at the keys (`measured`), are those
    of `measured`."""

    def __init__(
        self,
        *,
        candidates: list[dict[str, Any]] | None = None,
        live: list[tuple[str, str, int, int]] | None = None,
        scan: list[dict[str, Any]] | None = None,
        candidate_error: Exception | None = None,
        clustered: list[dict[str, Any]] | None = None,
        clustered_error: Exception | None = None,
        matches: int = 0,
        refill: list[dict[str, Any]] | None = None,
        keys_overflow: bool = False,
        runs: list[str] | None = None,
        measured: dict[tuple[str, str, int, int], float] | None = None,
    ) -> None:
        self.candidates = candidates or []
        # What a second candidate statement returns, as a wider search finds it; None: the
        # first's.
        self.refill = refill
        # The last address of each run but the last a keyed ranking of too many keys is
        # cut into.
        self.runs = runs or []
        # Each key's distance from the query, as its copy row gives it.
        self.measured = measured or {}
        # The count before a keyed ranking finds more keys than the ranking may hold.
        self.keys_overflow = keys_overflow
        self.live = live
        self.scan = scan or []
        self.candidate_error = candidate_error
        self.clustered = clustered or []
        self.clustered_error = clustered_error
        self.matches = matches
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, Any] | None]] = []
        # The time limit each clustered read ran under, in seconds.
        self.clustered_limits: list[float] = []

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        params = params or {}
        if "SELECT count() AS n FROM (SELECT 1 FROM loom.chunks" in sql:
            self.calls.append(("counted", sql, params, settings))
            held = len(self.scan if self.live is None else self.live)
            return [{"n": KEYED_ROWS + 1 if self.keys_overflow else held}]
        if "LIMIT 1 OFFSET {past:" in sql:
            self.calls.append(("run_end", sql, params, settings))
            after = params.get("run_after", "")
            return [{"namespace": "kb", "source_uri": end} for end in self.runs if end > after][:1]
        if "FROM loom.chunk_ivf" in sql and "n" in params:
            self.calls.append(("ranked", sql, params, settings))
            rows = [r for r in self.scan if r["namespace"] in params["nss"]]
            if "FROM loom.chunks" in sql and self.live is not None:
                rows = [r for r in rows if source_candidates.version_key(r) in self.live]
            after, last = params.get("run_after", ""), params.get("run_last", "\uffff")
            rows = [r for r in rows if after < r["source_uri"] <= last]
            return sorted(rows, key=lambda r: r["distance"])[: params["n"]]
        if "FROM loom.chunk_ivf" in sql and "keys" in params:
            self.calls.append(("measured", sql, params, settings))
            return [
                {**_scanned(uri, d, ns), "chunk_idx": idx, "doc_version": version}
                for ns, uri, idx, version in params["keys"]
                if (d := self.measured.get((ns, uri, idx, version))) is not None
            ]
        if "FROM loom.chunk_ivf" in sql:
            self.calls.append(("clustered", sql, params, settings))
            self.clustered_limits.append(class_timeout_s("read"))
            if self.clustered_error is not None:
                raise self.clustered_error
            return [r for r in self.clustered if r["namespace"] in params["nss"]][: params["c"]]
        if sql.startswith("SELECT count() AS n FROM loom.chunks"):
            self.calls.append(("count", sql, params, settings))
            return [{"n": self.matches}]
        if "FROM loom.chunk_vectors" in sql:
            self.calls.append(("candidates", sql, params, settings))
            if self.candidate_error is not None:
                raise self.candidate_error
            again = self.refill is not None and self.kinds().count("candidates") > 1
            held = self.refill if again else self.candidates
            asked = [c for c in held if c["namespace"] in params["idx"]]
            return asked[: params["c"]]
        if "IN {keys:" in sql:
            self.calls.append(("keyed", sql, params, settings))
            held = params["keys"] if self.live is None else self.live
            return [_chunk(*key) for key in params["keys"] if key in held]
        self.calls.append(("scan", sql, params, settings))
        rows = [r for r in self.scan if r["namespace"] in params["nss"]]
        return sorted(rows, key=lambda r: r["distance"])[: params["top_k"]]

    def kinds(self) -> list[str]:
        return [kind for kind, *_ in self.calls]

    def of(self, kind: str) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
        (found,) = [call[1:] for call in self.calls if call[0] == kind]
        return found


def _chunk(namespace: str, uri: str, idx: int = 0, version: int = 1) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "chunk_idx": idx,
        "doc_version": version,
        "revision": 0,
        "content": f"text of {uri}",
        "context": "",
        "tags": [],
        "chunk_metadata": "{}",
        "ingested_at": None,
        "agent": "writer",
        "session_id": "-",
        "source_class": "asserted",
    }


def _candidate(uri: str, distance: float, *, namespace: str = "docs", retired: int = 0, v: int = 1):
    return {
        "namespace": namespace,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": v,
        "distance": distance,
        "retired": retired,
    }


def _scanned(uri: str, distance: float, namespace: str = "docs") -> dict[str, Any]:
    return {**_chunk(namespace, uri), "distance": distance}


def _q(**over: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespaces": ("docs",),
        "embedding_model": MODEL,
        "query_vec": [0.5] * WIDTH,
        "top_k": 10,
    }
    return HybridSearchQuery(**{**base, **over})


@pytest.fixture
def replicas(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The replicas `warm.replicas` answers: the one replica, or what a test puts here
    (`None`: the read failed)."""
    held: list[Any] = [(REPLICA,)]

    async def read(*, ch: Any = None) -> Any:
        return held[0]

    monkeypatch.setattr(warm, "replicas", read)
    return held


@pytest.fixture(autouse=True)
def _clean(replicas: list[Any]) -> Any:
    index_state.reset_cache()
    vector_index_read.reset_skips()
    degradations.begin()
    yield
    index_state.reset_cache()
    vector_index_read.reset_skips()
    degradations.begin()


class _StateNow:
    """The org's `copy/documents` rows as a read of the state finds them now: those the
    cached state holds, of `MODEL`, until a test sets `rows`. Counts the reads, and
    records the one namespace each asked for (None for the org's rows)."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] | None = None
        self.reads = 0
        self.asked: list[str | None] = []

    async def read_slots(
        self, spec: Any, slots: Any, *, org: Any = None, namespace: Any = None, **kw: Any
    ) -> Any:
        assert (spec, list(slots), org, kw) == (DOCUMENT_INDEX, ["copy/documents"], ORG, {})
        self.reads += 1
        self.asked.append(namespace)
        if self.rows is None:
            _until, held = index_state._cache[(DOCUMENT_INDEX, ORG)]
            rows = [
                _copy_row(r["namespace"], r["value"])
                for r in held.rows
                if r["slot"] == "copy/documents"
            ]
        else:
            rows = self.rows
        return [r for r in rows if namespace in (None, r["namespace"])]


def _copy_row(namespace: str, value: str, model: str = MODEL, total: int = 0) -> dict[str, Any]:
    """A `copy/documents` row as a read of the state gives it: the model and total of its
    detail beside its value."""
    return {
        "namespace": namespace,
        "slot": "copy/documents",
        "value": value,
        "detail": {"model": model, "total": total},
        "model": model,
        "total": total,
    }


@pytest.fixture(autouse=True)
def state_now(monkeypatch: pytest.MonkeyPatch) -> _StateNow:
    now = _StateNow()
    monkeypatch.setattr(index_state, "read_slots", now.read_slots)
    return now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    return clock


def _slots(*states: vi.IndexState) -> index_state._State:
    """The org's state rows as the method of a namespace is read from them: its `method`
    and `build` slots, and whether its graph is asked for."""
    rows = [
        {"namespace": s.namespace, "slot": slot, "value": value}
        for s in states
        for slot, value in (("method", s.method), ("build", s.build))
    ]
    asked = frozenset(s.namespace for s in states if s.asks_graph())
    return index_state._State(rows, frozenset(s.namespace for s in states), WIDTH, asked)


def _hold(
    *states: vi.IndexState,
    below_age_ms: int = 10**12,
    default_age_ms: int | None = None,
    read_ago_s: float = 0.0,
) -> None:
    """Put the org's state in the process's caches, as a read `read_ago_s` ago found it,
    with the newest beat below the migration `below_age_ms` ago and below
    `vi.DEFAULT_GRAPH_MIGRATION` `default_age_ms` ago, by default no later."""
    now = time.monotonic()
    default_ms = below_age_ms if default_age_ms is None else default_age_ms
    index_state._cache[(DOCUMENT_INDEX, ORG)] = (math.inf, _slots(*states))
    index_state._fleet[DOCUMENT_INDEX] = (now, instances.Below(below_age_ms, default_ms, None))
    index_state._verified[(DOCUMENT_INDEX, ORG)] = index_state.Verified(
        {s.namespace: s for s in states}, below_age_ms, default_ms, now - read_ago_s
    )


def _hold_clustered(
    *namespaces: str, copy: str = vi.READY, generation: str = "", method: str = vi.IVF
) -> None:
    """Put `method` rows (`ivf` by default) for `namespaces` in the org's cached state,
    with their copy row and, given one, their serving generation."""
    rows = []
    for ns in namespaces:
        rows += [
            {"namespace": ns, "slot": "method", "value": method},
            {"namespace": ns, "slot": "build", "value": vi.READY},
            _copy_row(ns, copy),
            {"namespace": ns, "slot": "generation", "value": generation},
        ]
    _until, held = index_state._cache[(DOCUMENT_INDEX, ORG)]
    index_state._cache[(DOCUMENT_INDEX, ORG)] = (
        math.inf,
        index_state._State([*held.rows, *rows], held.indexed, WIDTH),
    )


async def _search(q: HybridSearchQuery, ch: _CH) -> tuple[list[Any], vector_index_read.Report]:
    with vector_index_read.reporting() as report:
        hits = await hybrid_search(q, ch=ch)  # type: ignore[arg-type]
    return hits, report


async def test_a_ready_stamped_namespace_is_read_through_the_index(clock: ManualClock) -> None:
    """The leg issues the candidate statement and then the keyed read on `loom.chunks`,
    and returns the rows in distance order, each with the candidate's distance."""
    _hold(_state())
    near = [_candidate("doc://b", 0.1), _candidate("doc://c", 0.2), _candidate("doc://a", 0.3)]
    ch = _CH(candidates=near)

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["candidates", "keyed"]
    sql, params, settings = ch.of("candidates")
    assert "ORDER BY distance ASC LIMIT {c:UInt32}" in sql
    assert params == {"org": ORG, "idx": ["docs"], "model": MODEL, "q": [0.5] * WIDTH, "c": 80}
    assert settings == {
        "vector_search_with_rescoring": 1,
        "hnsw_candidate_list_size_for_search": 256,
        "max_limit_for_vector_search_queries": 80,
        "max_execution_time": 1.0,
        "timeout_overflow_mode": "throw",
    }
    sql, params, _ = ch.of("keyed")
    assert "FROM loom.chunks WHERE org = {org:String} AND (namespace = {ls_t0:String})" in sql
    assert "embedding_dim > 0" in sql and "loom.chunk_supersessions" in sql
    assert params["org"] == ORG and params["ls_t0"] == "docs" and params["model"] == MODEL
    assert params["keys"] == sorted(("docs", f"doc://{d}", 0, 1) for d in "abc")
    assert "q" not in params and "top_k" not in params
    assert [(h.source_uri, h.distance) for h in hits] == [
        ("doc://b", 0.1),
        ("doc://c", 0.2),
        ("doc://a", 0.3),
    ]
    assert hits[0].score == pytest.approx(0.9) and hits[0].content == "text of doc://b"
    assert report.vector_methods() == ["hnsw"] and report.vector_index_skipped() == []
    assert degradations.current() == []


async def test_an_unread_state_takes_the_scan_and_says_brute_force() -> None:
    """With no state to read, a search is the one statement on `loom.chunks`, and no
    reason: the scan is the method an unread state serves."""
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == SCANNED and [h.source_uri for h in hits] == ["doc://a"]
    assert report.vector_methods() == ["brute_force"] and report.vector_index_skipped() == []


class _Timed(_CH):
    """Answers as `_CH` does, each statement noting a response summary of `ms` server
    time into the leg it runs in."""

    def __init__(self, ms: float, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.ms = ms
        self.comments: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.comments.append(leg_work.comment_word())
        leg_work.note({"read_bytes": 4096, "elapsed_ns": int(self.ms * 1e6)})
        return await super().query_all(sql, params, **kw)


@pytest.mark.parametrize(("ms", "tier"), [(149.0, "warm"), (150.0, "cold")])
async def test_the_report_names_the_vector_reads_tier(
    settings_override, ms: float, tier: str
) -> None:
    """Fails when a vector leg run is not kept in the report, when its statements do not
    name the leg, or when a statement at the threshold is not cold."""
    settings_override(vector_cold_read_ms=150)
    ch = _Timed(ms, scan=[_scanned("doc://a", 0.4)])

    _, report = await _search(_q(), ch)

    [work] = report.legs
    assert (work.leg, work.statements, work.read_bytes) == ("knowledge_vector", 2, 8192)
    assert ch.comments == [f"leg:knowledge_vector:{work.search}"] * 2
    assert report.tier() == tier
    assert vector_index_read.Report().tier() is None


async def test_a_search_that_records_no_ranking_still_names_the_tier(settings_override) -> None:
    """Fails when a vector search sent with `record=False`, the rewrite leg's, whose hits
    rank the answer beside the vector leg's, leaves its run out of the report's tier, or
    when its statements stop naming the leg."""
    settings_override(vector_cold_read_ms=150)
    ch = _Timed(150.0, scan=[_scanned("doc://a", 0.4)])

    with vector_index_read.reporting() as report:
        await hybrid_search(_q(), ch=ch, record=False)  # type: ignore[arg-type]

    [work] = report.legs
    assert report.tier() == "cold" and report.vector_methods() == []
    assert ch.comments == [f"leg:knowledge_vector:{work.search}"] * 2


async def test_the_literal_leg_names_the_tier_too(settings_override) -> None:
    """Fails when the literal leg, whose scan ranks rows by distance and whose matches can
    lead the answer, leaves its run out of the report's tier: a cold literal read would
    answer warm."""
    settings_override(vector_cold_read_ms=150)
    ch = _Timed(150.0, scan=[_scanned("doc://a", 0.4)])

    with vector_index_read.reporting() as report:
        await search.literal_scan(_q(literals=("parseconfig",)), ch=ch)

    [work] = report.legs
    assert work.leg == "knowledge_literal" and work.statements
    assert report.tier() == "cold" and report.vector_methods() == []


@pytest.mark.parametrize("codes", [True, False])
async def test_the_scan_is_named_as_it_reads(monkeypatch: pytest.MonkeyPatch, codes: bool) -> None:
    """The scan reads codes first only where they apply: with the codes switched off it
    sends none, and the answer names it `exact`, not the class's `codes_first`."""
    monkeypatch.setattr(live, "vector_search_quantized_codes", codes)
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    sql, _params, _settings = ch.of("ranked")
    method = SCAN if codes else "exact"
    assert ("vector_search_use_quantized_codes" in sql) == (method == "codes_first")
    assert report.ranked == {"docs": method}


async def test_a_namespace_with_no_method_row_takes_the_class_default(clock: ManualClock) -> None:
    """A namespace the state holds no row of takes `vector_method_default_documents`:
    `hnsw`, whose graph no build begins below the graph minimum, so the scan ranks it
    and names `below_min_size`."""
    _hold(_state("wiki"))
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    assert ch.kinds() == SCANNED and report.ranked == {"docs": SCAN}
    assert report.vector_index_skipped() == [("docs", BELOW)]


async def test_a_mirror_of_the_class_default_is_scanned_with_no_reason(clock: ManualClock) -> None:
    """A mirror that follows the class default, `hnsw`, gets no graph whatever its size:
    the scan ranks it, and the answer names no reason, as it names none of a namespace
    whose class default no build reads."""
    mirror = "acl-" + "0" * 24
    _hold(_state("wiki"))
    ch = _CH(scan=[_scanned("doc://a", 0.4, namespace=mirror)])

    _hits, report = await _search(_q(namespaces=(mirror,)), ch)

    assert ch.kinds() == SCANNED and report.ranked == {mirror: SCAN}
    assert report.vector_index_skipped() == []


async def test_a_leg_outside_a_report_records_nothing_and_notes_nothing(clock: ManualClock) -> None:
    """A caller that keeps no report gets the leg and no note in its answer."""
    _hold(_state(build_age_ms=700_000))
    await hybrid_search(_q(), ch=_CH(scan=[_scanned("doc://a", 0.4)]))  # type: ignore[arg-type]
    assert degradations.current() == []


@pytest.mark.parametrize(
    ("over", "below_age_ms", "read_ago_s", "reason"),
    [
        ({"build": vi.BUILDING}, 10**12, 0.0, "building"),
        ({"build": vi.FAILED}, 10**12, 0.0, "building"),
        ({"reset": 8}, 10**12, 0.0, "building"),  # the row names an older reset
        ({"reset_pending": 1}, 10**12, 0.0, "building"),
        ({"detail": {"model": "another"}}, 10**12, 0.0, "building"),
        ({"detail": {"width": WIDTH * 2}}, 10**12, 0.0, "building"),
        ({"build_age_ms": 600_001}, 10**12, 0.0, "unverified"),
        ({"build_age_ms": 590_000}, 10**12, 20.0, "unverified"),  # stale since it was read
        ({}, 10_000, 0.0, "unverified"),  # a process below the migration beat after it
    ],
)
async def test_an_index_no_row_vouches_for_is_not_read(
    clock: ManualClock, over: dict[str, Any], below_age_ms: int, read_ago_s: float, reason: str
) -> None:
    """The search is the scan, the answer names the namespace and the reason, and only
    `unverified` is noted in `degraded`."""
    _hold(_state(**over), below_age_ms=below_age_ms, read_ago_s=read_ago_s)
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == SCANNED and [h.source_uri for h in hits] == ["doc://a"]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", reason)]
    noted = [NOTE.format(reason)] if reason == "unverified" else []
    assert degradations.current() == noted


async def test_a_graph_of_the_class_default_waits_for_the_beat_below_its_own_gate(
    clock: ManualClock,
) -> None:
    """A server below `vi.DEFAULT_GRAPH_MIGRATION` copies no index row into a graph asked
    for with no `hnsw` method row: a search reads that graph only once its row vouches for
    it after the newest beat of such a server, as it reads any graph only after the beat
    of a server below the index's migration. A graph whose `method` row says `hnsw`, whose
    rows that server writes, is read."""
    default = _state(method="", detail={"method": vi.HNSW})
    assert default.asks_default_graph() and default.build_age_ms == 20_000
    _hold(default, default_age_ms=10_000)
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    assert ch.kinds() == SCANNED and report.vector_index_skipped() == [("docs", "unverified")]
    for state, beat_ms in ((_state(), 10_000), (default, 30_000)):
        _hold(state, default_age_ms=beat_ms)
        _hits, report = await _search(_q(), _CH(candidates=[_candidate("doc://a", 0.1)]))
        assert report.vector_methods() == ["hnsw"], state.method


async def test_a_stamp_at_the_edge_of_ten_minutes_is_still_read(clock: ManualClock) -> None:
    _hold(_state(build_age_ms=600_000))
    _hits, report = await _search(_q(), _CH(candidates=[_candidate("doc://a", 0.1)]))
    assert report.vector_methods() == ["hnsw"]


async def test_an_unreadable_fleet_is_a_scan_that_says_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed: the method is `hnsw` and the fleet cannot be read, so no index is."""
    index_state._cache[(DOCUMENT_INDEX, ORG)] = (math.inf, _slots(_state()))

    async def unreadable(*_: Any, **__: Any) -> Any:
        raise ConnectionError("no fleet")

    monkeypatch.setattr(index_state.instances, "read_below_both", unreadable)
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    assert ch.kinds() == SCANNED and report.vector_index_skipped() == [("docs", "unverified")]
    assert degradations.current() == [NOTE.format("unverified")]


async def test_the_search_state_is_read_once_and_kept(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """The fleet is read once for the process and each org's state once, the beat
    before the states, with the first searches of a cache period; a later search reads
    neither. Once the period has passed the next search reads the fleet again, and each
    org's state with its own next search: no state outlasts the beat it was read
    beside."""
    orgs = (ORG, "another-org")
    for org in orgs:
        index_state._cache[(DOCUMENT_INDEX, org)] = (math.inf, _slots(_state(org=org)))
    reads: list[str] = []

    async def below(_ch: Any, migration: int, later: int) -> instances.Below:
        reads.append(f"below {migration} {later}")
        return instances.Below(10**12, 10**12, None)

    async def states(spec: vi.IndexSpec, org: str) -> list[vi.IndexState]:
        # a `building` row or a reset another replica just took is in the read
        assert sequential_reads_var.get()
        reads.append(f"states {org}")
        return [_state(org=org)]

    async def searched(org: str) -> None:
        ch = _CH(candidates=[_candidate("doc://a", 0.1)])
        _hits, report = await _search(_q(org=org), ch)
        assert report.vector_methods() == ["hnsw"]

    monkeypatch.setattr(index_state.instances, "read_below_both", below)
    monkeypatch.setattr(index_state, "org_build_states", states)
    fleet = f"below {DOCUMENT_INDEX.migration} {vi.DEFAULT_GRAPH_MIGRATION}"
    for _ in range(2):
        for org in orgs:
            await searched(org)
    assert reads == [fleet, f"states {ORG}", "states another-org"]

    clock.advance(vi.STATE_CACHE_SECONDS - 1)
    await searched(ORG)
    assert len(reads) == 3
    clock.advance(1)
    await searched("another-org")
    await searched("another-org")
    assert reads[3:] == [fleet, "states another-org"]
    await searched(ORG)
    assert reads[5:] == [f"states {ORG}"]


# Every field of the query: a filter on the chunks, or named here as none.
_NOT_A_FILTER = {
    "org",
    "namespaces",
    "embedding_model",
    "query_vec",
    "top_k",
    "tags_every",  # narrows only a search that names `tags`
    "created_kinds",  # how `dated` compares a row: narrows only a search that names `dated`
    "keys",
    "tokens",
    "idfs",
    "avgdl",
    "recent",
    "after",
    "list_all",  # a listing ordered by date: the lexical leg's scan, which reads no index
    "brute_force",
    "rows_after_fusion",  # when the lexical leg's rows are read; the vector leg reads its own
    "include_hidden",  # widens the scope past what an index holds: scanned, as a filter is
    "audience_withheld",  # namespaces an audience cut: ranked in a read of their own, unserved
    "literals",  # the literal leg's terms: that leg is a scan of its own, the others read none
    "literal_leg",  # marks the literal leg's scan, which reads no vector index
    "rewrite_vec",  # the rewrite leg's vector: its statement ranks by it, as by `query_vec`
    "measured_from",  # the rewrite leg's statement measures a column from it, keeps every row
    "every_joined",  # which words of `every_token` its terms look up among a chunk's words
}
_FILTERS: dict[str, Any] = {
    "tags": ["policy"],
    "exclude_tags": ["draft"],
    "since_seconds": 3600,
    "dated": DateRange(datetime(2020, 1, 1, tzinfo=UTC), None),
    "created": DateRange(datetime(2020, 1, 1, tzinfo=UTC), None),
    "source_homes": (("team", "source:wiki"),),
    "kind_keys": ("ticket:eng-12",),
    "uri_prefixes": ["doc://a"],
    "session_ids": ["s-1"],
    "source_classes": ["asserted"],
    "formats": ["sql"],
    "block_types": ["paragraph"],
    "shared_only": True,
    "every_token": ["policy"],
    "docset": DocSetFilter(contains="policy excerpt"),
    "record_ns": record_bound_ns(datetime(2020, 1, 1, tzinfo=UTC)),
    "linked_docs": (("docs", "doc://a"),),
    "unlinked_docs": (("docs", "doc://b"),),
}


def _narrows(q: HybridSearchQuery) -> bool:
    """Whether the plan holds the request against an index: a reason of the request
    itself, or a filter it counts."""
    return bool(vector_index_read._request_reason(q) or search._filters(q)[0])


def test_every_field_of_the_query_is_a_filter_or_named_as_none() -> None:
    """A field added to the query is classified here before an index serves it: a
    filter the index read does not know would be applied after the graph."""
    fields = {f.name for f in dataclasses.fields(HybridSearchQuery)}
    assert fields == _NOT_A_FILTER | set(_FILTERS)
    assert not search.filtered(_q())
    assert not search.filtered(_q(created_kinds=created_date_kinds()))
    assert not _narrows(_q())
    assert not _narrows(_q(created_kinds=created_date_kinds()))
    for name, value in _FILTERS.items():
        assert _narrows(_q(**{name: value})), name
    # The literal leg's own scan filters on its terms; it never reads an index.
    assert _narrows(_q(literals=("X",), literal_leg=True))


@pytest.mark.parametrize(
    ("over", "method", "reason"),
    [
        ({"brute_force": True}, "exact", "requested"),
        ({"include_hidden": True}, SCAN, "filtered"),
        ({"record_ns": _FILTERS["record_ns"]}, SCAN, "version_resolved"),
        ({"top_k": 126}, SCAN, "page_size"),
    ],
)
async def test_a_request_the_index_cannot_answer_is_scanned(
    clock: ManualClock, over: dict[str, Any], method: str, reason: str
) -> None:
    """A request for brute force (the exact scan), a read of hidden passages (which no
    index holds), a read at a past time and a page over 125 rows are answered by the
    scan, with the reason and no note: that is how the method works. None of them
    counts a filter."""
    _hold(_state(detail={"rows": 1000}))
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=1000)

    _hits, report = await _search(_q(**over), ch)

    assert ch.kinds() in (SCANNED, KEYED_SCAN)
    assert report.ranked == {"docs": method} and report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", reason)]
    assert degradations.current() == []


async def test_a_read_that_counts_for_an_audience_keeps_the_index_of_its_page(
    clock: ManualClock,
) -> None:
    """The page's namespace is read through its index; the namespace the audience cut,
    which has none, is ranked in a scan of its own, which serves none of its rows and is
    recorded nowhere, and its documents at or nearer than the page's last hit are
    counted."""
    _hold(_state())
    near = [_candidate("doc://a", 0.1), _candidate("doc://b", 0.2), _candidate("doc://c", 0.3)]
    cut = [_scanned("doc://s1", 0.05, "cut"), _scanned("doc://s2", 0.3, "cut")]
    ch = _CH(candidates=near, scan=[*cut, _scanned("doc://s3", 0.31, "cut")])

    with coverage_tally.collect() as tally:
        hits, report = await _search(_q(top_k=3, audience_withheld=("cut",)), ch)

    assert sorted(ch.kinds()) == ["candidates", "keyed", "keyed", "ranked"]
    assert [h.source_uri for h in hits] == ["doc://a", "doc://b", "doc://c"]
    assert report.ranked == {"docs": vi.HNSW} and report.skipped == {}
    _sql, params, _settings = ch.of("ranked")
    assert params["nss"] == ["cut"]
    assert tally.withheld == {"audience": {("cut", "doc://s1"), ("cut", "doc://s2")}}


async def test_a_cut_namespace_with_an_index_is_ranked_through_it(clock: ManualClock) -> None:
    """The namespaces the audience cut are ranked as the page's are: one whose index the
    request may read is read through it, its keyed read selecting no text, so no scan of
    `loom.chunks` is sent, and that read is recorded nowhere."""
    _hold(_state(), _state("cut"))
    near = [_candidate("doc://a", 0.1), _candidate("doc://b", 0.2), _candidate("doc://c", 0.3)]
    cut = [_candidate(f"doc://s{n}", d, namespace="cut") for n, d in enumerate((0.05, 0.3, 0.31))]
    ch = _CH(candidates=[*near, *cut])

    with coverage_tally.collect() as tally:
        hits, report = await _search(_q(top_k=3, audience_withheld=("cut",)), ch)

    assert sorted(ch.kinds()) == ["candidates", "candidates", "keyed", "keyed"]
    assert [h.source_uri for h in hits] == ["doc://a", "doc://b", "doc://c"]
    assert report.ranked == {"docs": vi.HNSW} and report.skipped == {}
    [keyed] = [
        sql for kind, sql, params, _ in ch.calls if kind == "keyed" and params["nss"] == ["cut"]
    ]
    assert "content" not in keyed
    assert tally.withheld == {"audience": {("cut", "doc://s0"), ("cut", "doc://s1")}}
    assert degradations.current() == []


async def test_the_cut_read_through_an_index_counts_a_copy_whatever_its_state(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keyed read of a cut namespace reads no copy stamp and leaves no copy out, as
    the scan of one does: a copy whose source passed the bound after the plan was made is
    counted."""
    from server.knowledge.app import copy_freshness

    source = "11111111-1111-4111-8111-111111111111"
    asked: list[tuple[str, ...]] = []

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        asked.append(tuple(namespaces))
        # Each plan finds nothing withheld; any later read finds the source past the bound.
        if asked.count(tuple(namespaces)) == 1:
            return copy_freshness.Withheld()
        return copy_freshness.Withheld(pairs=frozenset((ns, source) for ns in namespaces))

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    _hold(_state(), _state("cut"))
    near = [_candidate("doc://a", 0.1), _candidate("doc://b", 0.2), _candidate("doc://c", 0.3)]
    copy = f"source-doc:{source}:page"
    cut = [_candidate(copy, 0.05, namespace="cut")]
    cut += [_candidate(f"doc://s{n}", d, namespace="cut") for n, d in enumerate((0.35, 0.4))]
    ch = _CH(candidates=[*near, *cut])

    with coverage_tally.collect() as tally:
        hits, _report = await _search(_q(top_k=3, audience_withheld=("cut",)), ch)

    assert [h.source_uri for h in hits] == ["doc://a", "doc://b", "doc://c"]
    assert asked.count(("cut",)) == 1, "the plan's read alone"
    [keyed] = [
        sql for kind, sql, params, _ in ch.calls if kind == "keyed" and params["nss"] == ["cut"]
    ]
    assert "wh_prefix" not in keyed
    assert tally.withheld == {"audience": {("cut", copy)}}


@pytest.mark.parametrize(
    ("over", "removals", "reads"),
    [
        ({"top_k": 2}, False, 1),
        ({"top_k": 54}, False, 1),
        ({"top_k": 55}, False, 2),
        ({"top_k": 125}, False, 3),
        ({"top_k": 125}, True, 3 + 16),
        ({"top_k": 125, "tags": ["policy"]}, False, 8),
        ({"top_k": 125, "tags": ["policy"]}, True, 8),
        ({"top_k": 126}, True, 0),
        ({"brute_force": True}, True, 0),
        ({"include_hidden": True}, True, 0),
    ],
)
def test_the_page_reads_count_the_groups_the_request_can_form(
    over: dict[str, Any], removals: bool, reads: int
) -> None:
    """What the cut read reserves in the pool for its graph reads (`search._cut_slots`),
    by what the request shows before its plan: with no filter, the plain group's keyed
    reads, one for each 64 keys, and under label removals eight for each of the two
    groups they form, which a short page sends to the rest of their candidates; under a
    filter, eight for the one group every leg shares; none when no graph may serve the
    request (a page past the ceiling, brute force, hidden chunks)."""
    assert vector_index_read.page_reads(_q(**over), removals=removals) == reads


@pytest.mark.parametrize(
    ("name", "value"), [(name, value) for name, value in _FILTERS.items() if name != "record_ns"]
)
async def test_a_filter_that_keeps_too_few_rows_is_scanned(
    clock: ManualClock, name: str, value: Any
) -> None:
    """Each filter is counted against the rows the build counted; one that keeps less
    than `vector_filter_postfilter_min_share` of them is answered by the scan, named
    `filtered`. The count stops at its time limit and reads no graph."""
    _hold(_state(detail={"rows": 1000}))
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=299)

    _hits, report = await _search(_q(**{name: value}), ch)

    assert ch.kinds() in (["count", *SCANNED], ["count", *KEYED_SCAN])
    sql, params, settings = ch.of("count")
    assert "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}" in sql
    assert "hidden = 0" in sql and (params["org"], params["ns"]) == (ORG, "docs")
    assert settings is not None
    assert (settings["max_execution_time"], settings["timeout_overflow_mode"]) == (0.25, "break")
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "filtered")
    ]
    assert degradations.current() == []


async def test_a_filter_count_is_kept_for_the_searches_that_send_the_same_filters(
    clock: ManualClock,
) -> None:
    """A second search with the same filter and values reads no count; another value
    is counted again."""
    _hold(_state(detail={"rows": 1000}))
    for tags in (["policy"], ["policy"], ["draft"]):
        await _search(_q(tags=tags), _CH(scan=[_scanned("doc://a", 0.4)], matches=10))
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=10)
    await _search(_q(tags=["draft"]), ch)
    assert ch.kinds() == KEYED_SCAN
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=10)
    await _search(_q(tags=["other"]), ch)
    assert ch.kinds() == ["count", *KEYED_SCAN]


def _filtered_index(live: int) -> _CH:
    """A namespace of 1,000 index rows whose filter keeps half of them, of which the
    `live` nearest pass the keyed read, and the scan's one row, which no graph read
    returns."""
    near = [_candidate(f"doc://{n:04d}", n / 10_000) for n in range(1000)]
    keep = [("docs", f"doc://{n:04d}", 0, 1) for n in range(live)] + [("docs", "doc://s", 0, 1)]
    return _CH(candidates=near, live=keep, scan=[_scanned("doc://s", 0.5)], matches=500)


async def test_a_filtered_read_takes_more_candidates_and_its_filters_on_the_keyed_read(
    clock: ManualClock,
) -> None:
    """A filter that keeps half the rows sends the read to the graph with
    `vector_filter_fetch_multiplier` times its candidates, and the keyed read takes the
    filter and the keys the share needs: the page and its spares, divided by it."""
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=1000)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert ch.kinds() == ["count", "candidates", "keyed"]
    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 800 and settings is not None
    assert settings["hnsw_candidate_list_size_for_search"] == 800
    sql, params, _settings = ch.of("keyed")
    assert "tags" in sql and len(params["keys"]) == (10 + docs.CANDIDATE_SPARE_KEYS) * 2
    assert len(hits) == 10 and report.ranked == {"docs": "hnsw"}
    assert report.vector_index_skipped() == []


async def test_a_filtered_read_past_the_ceiling_is_cut(clock: ManualClock) -> None:
    """No graph read asks for more candidates than `vector_index_candidate_ceiling`: a
    filtered read of 30 rows wants 2,400 and asks for 1,000, the engine's own cap sent
    beside them."""
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=1000)

    _hits, report = await _search(_q(tags=["policy"], top_k=30), ch)

    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 1000 and settings is not None
    assert settings["max_limit_for_vector_search_queries"] == 1000
    assert report.ranked == {"docs": "hnsw"}
    [applied] = report.applied()
    assert (applied.field, applied.requested, applied.served, applied.setting) == (
        "candidates",
        2400,
        1000,
        "vector_index_candidate_ceiling",
    )


async def test_a_short_filtered_page_is_refilled_once_then_scanned(clock: ManualClock) -> None:
    """A filtered read whose keys leave the page short reads the rest of its candidates,
    then asks the graph once more at the ceiling; still short, the namespace takes its
    scan, named `filtered`, with no note and no skip of its index."""
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=3)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert [params["c"] for kind, _sql, params, _s in ch.calls if kind == "candidates"] == [
        800,
        1000,
    ]
    assert ch.kinds()[-2:] == SCANNED and [h.source_uri for h in hits] == ["doc://s"]
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "filtered")
    ]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0


async def test_a_cut_read_that_falls_to_the_scan_names_no_cut(clock: ManualClock) -> None:
    """A filtered read of 30 rows cut at the ceiling whose page stays short is the scan's:
    the answer's `applied` names no cut."""
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=3)

    _hits, report = await _search(_q(tags=["policy"], top_k=30), ch)

    assert ch.of("candidates")[1]["c"] == 1000
    assert report.ranked == {"docs": SCAN} and report.applied() == []


@pytest.mark.parametrize(
    ("scope", "asked"),
    [
        (label_scope.LabelScope(targets=("docs",), unheld={"docs": ("acme/private",)}), 800),
        (label_scope.LabelScope(targets=("docs",), summary_unread=True), 80),
    ],
    ids=["half_hidden", "summary_unread"],
)
async def test_a_page_label_removals_leave_short_is_scanned_as_permission(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope, asked: int
) -> None:
    """A request with no filter whose label removals leave half the chunk rows, by a
    count under the label predicate, reads the graph post-filtered under it, at ten times
    its candidates; removals that were not read name no entry to count and read it at
    its own. A page that stays short at the ceiling falls to the scan, named
    `permission`, with no note and no skip of its index."""

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "scope", scoped)
    _hold(_state(detail={"rows": 1000}))
    ch = _filtered_index(live=3)

    hits, report = await _search(_q(), ch)

    counts = [sql for kind, sql, _params, _s in ch.calls if kind == "count"]
    assert len(counts) == len(scope.unheld)
    assert all("NOT hasAny(reach_removed, {kept_u0:Array(String)})" in sql for sql in counts)
    assert [params["c"] for kind, _sql, params, _s in ch.calls if kind == "candidates"] == [
        asked,
        1000,
    ]
    assert ch.kinds()[-2:] == SCANNED and [h.source_uri for h in hits] == ["doc://s"]
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "permission")
    ]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0


async def test_a_refill_that_fills_the_page_serves_it(clock: ManualClock) -> None:
    """The refill's page is whole when it is full: the graph serves it."""
    _hold(_state(detail={"rows": 1000}))
    near = [_candidate(f"doc://{n:04d}", n / 10_000) for n in range(1000)]
    keep = [("docs", f"doc://{n:04d}", 0, 1) for n in range(900, 1000)]
    ch = _CH(candidates=near, live=keep, matches=500)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert ch.kinds().count("candidates") == 2 and "ranked" not in ch.kinds()
    assert [h.source_uri for h in hits] == [f"doc://{n:04d}" for n in range(900, 910)]
    assert report.ranked == {"docs": "hnsw"} and report.vector_index_skipped() == []
    # The refill reads only the 200 keys the first read did not.
    keyed = [
        key for kind, _sql, params, _s in ch.calls if kind == "keyed" for key in params["keys"]
    ]
    assert len(keyed) == len(set(keyed)) == 1000


async def test_a_refill_reads_every_key_it_adds_before_it_serves_the_page(
    clock: ManualClock,
) -> None:
    """A refill reads every key it adds, not the page's share of its candidates: the
    five chunks the first read found sit at the 500th place, and a chunk that only the
    wider search returned, nearer than them but past the refill's first forty keys,
    takes its place on the page ahead of the farthest of them."""
    _hold(_state(detail={"rows": 1000}))
    first = [_candidate(f"doc://{n:04d}", n / 10_000) for n in range(1000)]
    # Five chunks near the top and one at the 100th place, which the first search missed.
    added = [_candidate(f"doc://new{n}", (n + 0.5) / 10_000) for n in range(5)]
    late = _candidate("doc://late", 100.5 / 10_000)
    wider = sorted([*first, *added, late], key=lambda c: c["distance"])
    found = [("docs", f"doc://{n:04d}", 0, 1) for n in range(500, 505)]
    keep = [
        *found,
        *(("docs", f"doc://new{n}", 0, 1) for n in range(5)),
        ("docs", "doc://late", 0, 1),
    ]
    ch = _CH(candidates=first, live=keep, matches=500, refill=wider)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert ch.kinds().count("candidates") == 2 and "ranked" not in ch.kinds()
    assert [h.source_uri for h in hits] == [
        *(f"doc://new{n}" for n in range(5)),
        "doc://late",
        *(f"doc://{n:04d}" for n in range(500, 504)),
    ]
    assert report.ranked == {"docs": "hnsw"} and report.vector_index_skipped() == []


async def test_a_refill_past_the_rescoring_bound_falls_to_the_scan_at_once(
    clock: ManualClock,
) -> None:
    """A filtered read whose planned candidates stay under the rescoring bound is not
    refilled where the ceiling would pass it: an estimate of 7,000 rescores 35,000 rows
    at 800 candidates and 43,750 at 1,000, so its short page falls to the scan, named
    `filtered`, after one graph read."""
    _hold(_state(detail={"rows": 1000, "estimate": 7_000}))
    ch = _filtered_index(live=3)

    hits, report = await _search(_q(tags=["policy"]), ch)

    assert [params["c"] for kind, _sql, params, _s in ch.calls if kind == "candidates"] == [800]
    assert ch.kinds()[-2:] == SCANNED and [h.source_uri for h in hits] == ["doc://s"]
    assert report.ranked == {"docs": SCAN} and report.vector_index_skipped() == [
        ("docs", "filtered")
    ]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0


async def test_the_graph_takes_its_candidate_list_from_the_setting(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`vector_hnsw_ef_search` sets the graph's candidate list, never under the count."""
    monkeypatch.setattr(live, "vector_hnsw_ef_search", 64)
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    await _search(_q(), ch)
    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 80 and settings is not None
    assert settings["hnsw_candidate_list_size_for_search"] == 80


def test_the_keyed_reads_of_a_page_are_one_for_each_64_keys() -> None:
    """What the cut read reserves in the pool for the keyed reads of each of its scans of
    complete copies (`search._cut_slots`)."""
    assert [source_candidates.keyed_reads(k) for k in (2, 54, 55, 125)] == [1, 1, 2, 3]


async def test_a_page_of_125_rows_asks_for_a_thousand_candidates(clock: ManualClock) -> None:
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    _hits, report = await _search(_q(top_k=125), ch)
    _sql, params, settings = ch.of("candidates")
    assert params["c"] == 1000 and settings is not None
    assert settings["hnsw_candidate_list_size_for_search"] == 1000
    assert report.vector_methods() == ["hnsw"]


async def test_a_small_page_asks_for_sixty_candidates(clock: ManualClock) -> None:
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    await _search(_q(top_k=3), ch)
    assert ch.of("candidates")[1]["c"] == 60


async def test_indexes_that_rescore_too_many_rows_are_scanned(clock: ManualClock) -> None:
    """The estimates of the request's indexes are summed against the bound; a row that
    holds no estimate counts as the bound."""
    half = vi.RESCORING_BOUND_ROWS // 2
    _hold(
        _state("docs", detail={"estimate": half}),
        _state("notes", detail={"estimate": half}),
        _state("wiki", detail={"estimate": None}),
    )
    scan = [_scanned("doc://a", 0.4), _scanned("doc://n", 0.5, "notes")]

    ch = _CH(scan=scan)
    _hits, report = await _search(_q(namespaces=("docs", "notes")), ch)
    assert ch.kinds() == SCANNED
    assert report.vector_index_skipped() == [("docs", "merging"), ("notes", "merging")]
    assert degradations.current() == []

    ch = _CH(scan=scan)
    _hits, report = await _search(_q(namespaces=("wiki",)), ch)
    # The copy holds no row of the namespace: its ranking returns no key to read.
    assert ch.kinds() == ["ranked"] and report.vector_index_skipped() == [("wiki", "merging")]

    ch = _CH(candidates=[_candidate("doc://a", 0.1)])
    _hits, report = await _search(_q(namespaces=("docs",)), ch)
    assert ch.kinds() == ["candidates", "keyed"] and report.vector_index_skipped() == []


@pytest.mark.parametrize(
    ("top_k", "estimate", "read"),
    [
        (20, 39_999, True),  # 160 candidates: the estimate as the build recorded it
        (45, 17_777, True),  # 360 candidates: 2.25 times the estimate, under the bound
        (45, 17_778, False),
        (125, 6_399, True),  # 1,000 candidates: 6.25 times the estimate
        (125, 6_400, False),
    ],
)
async def test_the_rescoring_bound_is_checked_for_the_reads_own_candidates(
    clock: ManualClock, top_k: int, estimate: int, read: bool
) -> None:
    """The build records the rows a read of 160 candidates rescores, and ClickHouse
    rescores a granule for each candidate: a read that asks for more candidates counts
    the estimate that many times over before it is held against the bound."""
    assert vi.candidate_count(20, live.vector_hnsw_rescore_multiplier) == vi.CANDIDATE_COUNT
    _hold(_state(detail={"estimate": estimate}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])

    _hits, report = await _search(_q(top_k=top_k), ch)

    assert ch.kinds() == (["candidates", "keyed"] if read else SCANNED)
    assert report.vector_index_skipped() == ([] if read else [("docs", "merging")])
    assert degradations.current() == []


async def test_unread_removals_leave_the_rescoring_bound_as_it_was(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removals that were not read add no candidates: a leg of 45 rows still asks for
    360, so an index whose estimate is under the bound at 360 is read through it."""

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(sorted(targets)), summary_unread=True)

    monkeypatch.setattr(label_scope, "scope", scoped)
    _hold(_state(detail={"estimate": 17_777}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])

    _hits, report = await _search(_q(top_k=45), ch)

    assert ch.of("candidates")[1]["c"] == 360
    assert report.ranked == {"docs": "hnsw"} and report.vector_index_skipped() == []


async def test_a_flagged_candidate_is_not_sent_to_the_keyed_read(clock: ManualClock) -> None:
    """A retired version and a key's second row are dropped before the keyed read."""
    _hold(_state())
    near = [
        _candidate("doc://old", 0.05, retired=1),
        _candidate("doc://a", 0.1),
        _candidate("doc://a", 0.1),
        _candidate("doc://b", 0.2),
    ]
    ch = _CH(candidates=near)

    hits, _report = await _search(_q(), ch)

    assert ch.of("keyed")[1]["keys"] == [("docs", "doc://a", 0, 1), ("docs", "doc://b", 0, 1)]
    assert [h.source_uri for h in hits] == ["doc://a", "doc://b"]


async def test_spare_keys_absorb_a_deleted_chunk(clock: ManualClock) -> None:
    """The keyed read takes ten keys beyond the page, so an index row whose chunk is
    gone costs one of them and the page is still the nearest live rows."""
    _hold(_state())
    near = [_candidate(f"doc://{n:02d}", n / 100) for n in range(60)]
    live = [("docs", f"doc://{n:02d}", 0, 1) for n in range(60) if n != 1]
    ch = _CH(candidates=near, live=live)

    hits, report = await _search(_q(top_k=3), ch)

    assert ch.kinds() == ["candidates", "keyed"]
    assert len(ch.of("keyed")[1]["keys"]) == 3 + docs.CANDIDATE_SPARE_KEYS
    assert [h.source_uri for h in hits] == ["doc://00", "doc://02", "doc://03"]
    assert report.vector_methods() == ["hnsw"] and report.vector_index_skipped() == []


async def test_a_short_page_runs_the_scan_and_says_failed(clock: ManualClock) -> None:
    """The index returned as many candidates as asked for and fewer live rows than the
    page among the keys read: nearer live chunks may lie beyond them, so the scan
    answers."""
    _hold(_state())
    near = [_candidate(f"doc://{n:02d}", n / 100) for n in range(60)]
    ch = _CH(
        candidates=near,
        live=[("docs", "doc://00", 0, 1), ("docs", "doc://59", 0, 1), ("docs", "doc://x", 0, 1)],
        scan=[_scanned("doc://00", 0.0), _scanned("doc://59", 0.59), _scanned("doc://x", 0.6)],
    )

    hits, report = await _search(_q(top_k=3), ch)

    assert ch.kinds() == ["candidates", "keyed", *SCANNED]
    assert ch.of("ranked")[1]["nss"] == ["docs"]
    assert [h.source_uri for h in hits] == ["doc://00", "doc://59", "doc://x"]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", "failed")]
    assert degradations.current() == [NOTE.format("failed")]


async def test_a_page_the_whole_index_cannot_fill_is_whole(clock: ManualClock) -> None:
    """Fewer candidates than asked for are the whole index when they are as many rows
    as its build counted: with every unflagged key read, a page shorter than the limit
    is the namespace's and no scan runs."""
    _hold(_state(detail={"rows": 2}))
    near = [_candidate("doc://a", 0.1), _candidate("doc://gone", 0.2)]
    ch = _CH(candidates=near, live=[("docs", "doc://a", 0, 1)])

    hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["candidates", "keyed"]
    assert [h.source_uri for h in hits] == ["doc://a"] and report.vector_methods() == ["hnsw"]


@pytest.mark.parametrize("returned", [0, 59])
async def test_an_index_that_lost_rows_runs_the_scan_and_says_failed(
    clock: ManualClock, returned: int
) -> None:
    """The index table loses rows only by a partition drop. A read that returns fewer
    candidates than it asked for, and fewer than the build counted when it vouched
    for the index, is of a partition that was dropped since, empty or being filled
    again: its rows are not the namespace's nearest, so the scan answers and no keyed
    read runs. Across namespaces the counts add up."""
    _hold(_state(detail={"rows": 5_000}), _state("notes", detail={"rows": 30}))
    near = [_candidate(f"doc://{n:02d}", n / 100) for n in range(returned)]
    scan = [_scanned("doc://00", 0.0), _scanned("doc://x", 0.6)]

    ch = _CH(candidates=near, scan=scan)
    hits, report = await _search(_q(top_k=3), ch)

    assert ch.kinds() == ["candidates", *SCANNED]
    assert [h.source_uri for h in hits] == ["doc://00", "doc://x"]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", "failed")]
    assert degradations.current() == [NOTE.format("failed")]

    # both namespaces of a request: fewer rows than the two builds counted together,
    # and with 59 returned more than either build counted alone
    vector_index_read.reset_skips()
    _hold(_state(detail={"rows": 40}), _state("notes", detail={"rows": 30}))
    ch = _CH(candidates=[_candidate("doc://n", 0.1, namespace="notes")] * 30 + near[:29], scan=scan)
    _hits, report = await _search(_q(top_k=3, namespaces=("docs", "notes")), ch)
    assert ch.kinds() == ["candidates", *SCANNED]
    assert report.vector_index_skipped() == [("docs", "failed"), ("notes", "failed")]


@pytest.mark.parametrize(
    "error",
    [BackendTimeoutError("read past its deadline"), RuntimeError("Code: 159. TIMEOUT_EXCEEDED")],
)
async def test_a_time_limit_runs_the_scan_names_it_cold_and_skips_the_index_for_30_s(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A candidate statement that passes `vector_index_read_timeout_ms`, in ClickHouse or
    in this process, is answered by the scan in the same request and named `cold`: no
    `degraded` note, the leg's tier and the request's ledger say it. The process then
    leaves the namespace's index alone for 30 s, as `cold`, and reads it again after."""
    monkeypatch.setattr(live, "vector_index_read_timeout_ms", 250)
    _hold(_state())
    slow = _CH(candidate_error=error, scan=[_scanned("doc://a", 0.4)])

    work = request_work.RequestWork()
    with request_work.bind(work):
        hits, report = await _search(_q(), slow)

    assert slow.kinds() == ["candidates", *SCANNED] and [h.source_uri for h in hits] == ["doc://a"]
    # The read's limit is the setting's, in ClickHouse, which throws past it.
    _sql, _params, sent = slow.of("candidates")
    assert sent is not None and sent["max_execution_time"] == 0.25
    assert sent["timeout_overflow_mode"] == "throw"
    assert report.vector_index_skipped() == [("docs", vi.SKIP_COLD)]
    assert degradations.current() == []
    assert work.vector_fallback == [vi.SKIP_COLD]
    assert report.tier() == "cold"
    assert warm.read_timeouts()[DOCUMENT_INDEX.index_name] >= 1

    clock.advance(vi.INDEX_SKIP_SECONDS - 1)
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.4)])
    _hits, report = await _search(_q(), ch)
    assert ch.kinds() == SCANNED and report.vector_index_skipped() == [("docs", vi.SKIP_COLD)]

    clock.advance(1)
    _hold(_state())
    _hits, report = await _search(_q(), ch)
    assert ch.kinds() == [*SCANNED, "candidates", "keyed"]
    assert report.vector_methods() == ["hnsw"] and report.vector_index_skipped() == []


async def test_a_failed_read_is_named_failed_and_noted(clock: ManualClock) -> None:
    """A read that fails for any reason but its time limit is `failed`, with the note."""
    _hold(_state())
    broken = _CH(candidate_error=RuntimeError("Code: 241. MEMORY_LIMIT_EXCEEDED"))
    broken.scan = [_scanned("doc://a", 0.4)]

    _hits, report = await _search(_q(), broken)

    assert report.vector_index_skipped() == [("docs", vi.SKIP_FAILED)]
    assert degradations.current() == [NOTE.format("failed")]
    assert report.tier() is None


@pytest.mark.parametrize(
    ("entries", "reps"),
    [
        # never warmed on the replica
        ({}, (REPLICA,)),
        # warmed before the replica's last start: it restarted since
        ({"ch-1": {"at": 50.0, "cold": False}}, (REPLICA,)),
        # warmed, then its searches missed the cache
        ({"ch-1": {"at": 200.0, "cold": True}}, (REPLICA,)),
        # warm on one replica of two
        (WARMED, (REPLICA, warm.ReplicaStart("ch-2", 100.0))),
        # the replicas could not be read, or none answered
        (WARMED, None),
    ],
)
async def test_a_graph_not_loaded_on_every_replica_reads_the_scan_as_cold(
    clock: ManualClock,
    replicas: list[Any],
    entries: dict[str, Any],
    reps: tuple[warm.ReplicaStart, ...] | None,
) -> None:
    """A search reads a graph only once every replica has loaded it since that replica
    started, with no cache miss since: otherwise the namespace takes its scan, named
    `cold`, and the index is not read at all. The status reads the same plan."""
    replicas[0] = reps
    _hold(_state(detail={vi.WARM: entries}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.4)])

    work = request_work.RequestWork()
    with request_work.bind(work):
        _hits, report = await _search(_q(), ch)

    assert ch.kinds() == SCANNED
    assert report.vector_index_skipped() == [("docs", vi.SKIP_COLD)]
    assert degradations.current() == [] and work.vector_fallback == [vi.SKIP_COLD]
    skip = vector_index_read.default_search_skip
    assert await skip(ORG, "docs", model=MODEL, width=WIDTH, ch=ch) == vi.SKIP_COLD  # type: ignore[arg-type]


async def test_a_graph_loaded_on_every_replica_is_read(
    clock: ManualClock, replicas: list[Any]
) -> None:
    """Every replica warmed since its start: the graph serves, and nothing is noted."""
    replicas[0] = (REPLICA, warm.ReplicaStart("ch-2", 150.0))
    both = {**WARMED, "ch-2": {"at": 151.0, "cold": False, "ms": 1000}}
    _hold(_state(detail={vi.WARM: both}))
    ch = _CH(candidates=[_candidate("doc://a", 0.1)])

    work = request_work.RequestWork()
    with request_work.bind(work):
        _hits, report = await _search(_q(), ch)

    assert ch.kinds() == ["candidates", "keyed"] and report.vector_index_skipped() == []
    assert work.vector_fallback == []


async def test_a_refusal_comes_before_cold(clock: ManualClock, replicas: list[Any]) -> None:
    """A graph that may not serve for another reason keeps that reason when it is also
    cold: an unverified index is `unverified`, whatever the replicas hold."""
    replicas[0] = None
    _hold(_state(build_age_ms=vi.STAMP_FRESH_SECONDS * 1000 + 1))
    ch = _CH(scan=[_scanned("doc://a", 0.4)])

    _hits, report = await _search(_q(), ch)

    assert report.vector_index_skipped() == [("docs", vi.SKIP_UNVERIFIED)]


async def test_a_withheld_source_or_a_failed_read_comes_before_cold(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, replicas: list[Any]
) -> None:
    """A namespace that scans whatever its graph holds keeps that reason when it is also
    cold: `cold` names only a scan the graph's warm-up would have spared."""
    from server.knowledge.app import copy_freshness

    left_out = [copy_freshness.Withheld(unread=frozenset({"docs"}))]

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return left_out[0]

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    replicas[0] = None
    _hold(_state())
    _hits, report = await _search(_q(), _CH(scan=[_scanned("doc://a", 0.4)]))
    assert report.vector_index_skipped() == [("docs", vi.SKIP_FILTERED)]

    # A read that failed skips the graph for 30 s, whether or not it is warm meanwhile.
    left_out[0], replicas[0] = copy_freshness.Withheld(), (REPLICA,)
    broken = _CH(candidate_error=RuntimeError("Code: 241. MEMORY_LIMIT_EXCEEDED"))
    broken.scan = [_scanned("doc://a", 0.4)]
    _hits, report = await _search(_q(), broken)
    replicas[0] = None
    _hold(_state())
    _hits, report = await _search(_q(), _CH(scan=[_scanned("doc://a", 0.4)]))
    assert report.vector_index_skipped() == [("docs", vi.SKIP_FAILED)]


@pytest.mark.parametrize("cause", ["unloaded", "timed_out"])
@pytest.mark.parametrize(
    ("over", "removed", "matches", "reason"),
    [
        ({"top_k": 126}, False, 1000, vi.SKIP_PAGE_SIZE),
        ({}, True, 299, vi.SKIP_PERMISSION),
        ({"tags": ["policy"]}, False, 299, vi.SKIP_FILTERED),
        ({"tags": ["policy"]}, False, 1000, vi.SKIP_COLD),
    ],
    ids=["page_size", "permission", "filtered", "read_when_warm"],
)
async def test_a_cold_graph_keeps_any_other_reason_the_request_gives(
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    replicas: list[Any],
    cause: str,
    over: dict[str, Any],
    removed: bool,
    matches: int,
    reason: str,
) -> None:
    """A graph the request could not read were it loaded on every replica keeps the
    reason it could not: a page past the candidate ceiling, or label removals or filters
    that keep less than `vector_filter_postfilter_min_share` of its rows. `cold`, from
    the replicas or from a read past its time limit, names only a scan the warm-up would
    have spared, and only then reaches the ledger and the leg's tier."""
    if cause == "unloaded":
        replicas[0] = None
    else:
        _hold(_state(detail={"rows": 1000}))
        slow = _CH(candidate_error=BackendTimeoutError("read past its deadline"))
        slow.scan = [_scanned("doc://a", 0.4)]
        await _search(_q(), slow)
    if removed:

        async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
            return label_scope.LabelScope(targets=("docs",), unheld={"docs": ("acme/private",)})

        monkeypatch.setattr(label_scope, "scope", scoped)
    _hold(_state(detail={"rows": 1000}))
    ch = _CH(scan=[_scanned("doc://a", 0.4)], matches=matches)

    work = request_work.RequestWork()
    with request_work.bind(work):
        _hits, report = await _search(_q(**over), ch)

    assert "candidates" not in ch.kinds()
    assert report.vector_index_skipped() == [("docs", reason)]
    cold = reason == vi.SKIP_COLD
    assert work.vector_fallback == ([vi.SKIP_COLD] if cold else [])
    assert (report.tier() == "cold") == cold


async def test_a_cold_graph_counts_towards_the_rescoring_bound(clock: ManualClock) -> None:
    """The graphs' rescored rows are held against the bound as if every graph were
    loaded: a cold graph whose rows, with a warm one's, pass it sends both to the scan
    as `merging`, the plan its warm-up would leave. Under the bound the cold one alone
    is `cold`, and the warm one is read through its graph."""
    half = vi.RESCORING_BOUND_ROWS // 2
    scan = [_scanned("doc://a", 0.4), _scanned("doc://n", 0.5, "notes")]
    both = _q(namespaces=("docs", "notes"))

    _hold(
        _state("docs", detail={"estimate": half}),
        _state("notes", detail={"estimate": half, vi.WARM: {}}),
    )
    _hits, report = await _search(both, _CH(scan=scan))
    assert report.vector_index_skipped() == [("docs", "merging"), ("notes", "merging")]

    under = half - 1
    _hold(
        _state("docs", detail={"estimate": under}),
        _state("notes", detail={"estimate": under, vi.WARM: {}}),
    )
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=scan)
    _hits, report = await _search(both, ch)
    assert report.vector_index_skipped() == [("notes", vi.SKIP_COLD)]
    assert report.ranked["docs"] == vi.HNSW and ch.of("candidates")[1]["idx"] == ["docs"]


@pytest.mark.parametrize(
    "error", [ConnectionError("gone"), BackendTimeoutError("read past its deadline")]
)
async def test_a_failed_keyed_read_runs_the_scan(clock: ManualClock, error: Exception) -> None:
    """A keyed read of the chunks that fails, even at a time limit, is no slow graph:
    `failed`, noted, and no graph read counted as timed out."""
    _hold(_state())

    class _Broken(_CH):
        async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
            # The index's keyed read fails; the scan's, which follows it, answers.
            if "IN {keys:" in sql and "keyed" not in self.kinds():
                self.calls.append(("keyed", sql, params, settings))
                raise error
            return await super().query_all(sql, params, settings=settings)

    ch = _Broken(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])
    timed_out = warm.read_timeouts()
    hits, report = await _search(_q(), ch)
    assert ch.kinds() == ["candidates", "keyed", *SCANNED] and len(hits) == 1
    assert report.vector_index_skipped() == [("docs", "failed")]
    assert degradations.current() == [NOTE.format("failed")]
    assert warm.read_timeouts() == timed_out


async def test_indexed_and_unindexed_namespaces_merge_by_distance(clock: ManualClock) -> None:
    """The indexed namespace is read through its index and the other by the scan of
    that namespace alone; the page is the nearest of both, and the answer names both
    methods."""
    _hold(_state("docs"), _state("notes", method=vi.BRUTE_FORCE))
    ch = _CH(
        candidates=[_candidate("doc://a", 0.1), _candidate("doc://c", 0.3)],
        scan=[_scanned("doc://b", 0.2, "notes"), _scanned("doc://d", 0.4, "notes")],
    )

    hits, report = await _search(_q(namespaces=("docs", "notes"), top_k=3), ch)

    assert sorted(ch.kinds()) == ["candidates", "keyed", "keyed", "ranked"]
    assert ch.of("ranked")[1]["nss"] == ["notes"] and ch.of("candidates")[1]["idx"] == ["docs"]
    assert [(h.namespace, h.source_uri) for h in hits] == [
        ("docs", "doc://a"),
        ("notes", "doc://b"),
        ("docs", "doc://c"),
    ]
    assert report.vector_methods() == ["brute_force", "hnsw"]
    assert report.vector_index_skipped() == []


async def test_a_deeper_fetch_of_a_namespace_replaces_what_the_first_recorded(
    clock: ManualClock,
) -> None:
    """A search that fetches a deeper page serves that page alone, so the answer names
    what ranked it: a first page read through the index and a deeper one the scan
    ranked is `brute_force` with the reason, and the reverse is `hnsw` with none."""
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])

    with vector_index_read.reporting() as report:
        await hybrid_search(_q(top_k=100), ch=ch)  # type: ignore[arg-type]
        assert report.vector_methods() == ["hnsw"]
        await hybrid_search(_q(top_k=200), ch=ch)  # type: ignore[arg-type]
    assert report.vector_methods() == ["brute_force"]
    assert report.vector_index_skipped() == [("docs", "page_size")]

    with vector_index_read.reporting() as report:
        await hybrid_search(_q(top_k=200), ch=ch)  # type: ignore[arg-type]
        await hybrid_search(_q(top_k=100), ch=ch)  # type: ignore[arg-type]
    assert report.vector_methods() == ["hnsw"]
    assert report.vector_index_skipped() == []


async def test_the_rewrite_leg_leaves_the_report_to_the_vector_leg(clock: ManualClock) -> None:
    """The rewrite leg runs beside the vector leg and ranks by another vector, so its
    read records nothing: when its index read fails and the vector leg's did not, the
    answer still names the vector leg's method, with no skip and no note, whichever leg
    ends last."""
    _hold(_state())
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.4)])

    with vector_index_read.reporting() as report:
        await hybrid_search(_q(), ch=ch)  # type: ignore[arg-type]
        ch.candidate_error = TimeoutError("1 s")
        rewritten = _q(rewrite_vec=[0.25] * WIDTH)
        (hit,) = await search.rewrite_search(rewritten, ch=ch)  # type: ignore[arg-type]

    assert ch.kinds() == ["candidates", "keyed", "candidates", *SCANNED]
    assert ch.calls[2][2]["q"] == [0.25] * WIDTH and hit.source_uri == "doc://a"
    assert report.vector_methods() == ["hnsw"] and report.vector_index_skipped() == []
    assert degradations.current() == []


async def test_the_rewrite_leg_reads_its_distances_as_many_at_once_as_its_rows() -> None:
    """A rewrite page past one batch of keys reads each key's distance from its copy row
    beside its chunk row, `_READS_AT_ONCE` statements of each at a time: fewer leave the
    page waiting on the distances."""
    at_once = vector_index_read._READS_AT_ONCE
    keys = [("docs", f"doc://{i}", 0, 1) for i in range(source_candidates.KEYED_BATCH * 10)]
    open_now = {"copy": 0, "chunks": 0}
    peak = dict(open_now)

    class Reads:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            table = "copy" if f"FROM {COPY_TABLE} " in sql else "chunks"
            open_now[table] += 1
            peak[table] = max(peak[table], open_now[table])
            await asyncio.sleep(0)
            open_now[table] -= 1
            return []

    q = _q(measured_from=[0.25] * WIDTH)
    await vector_index_read._hit_rows(q, keys, ["org = {org:String}"], {}, Reads())  # type: ignore[arg-type]
    assert peak == {"copy": at_once, "chunks": at_once}


async def test_the_fallback_note_stays_out_of_provider_health(clock: ManualClock) -> None:
    """One namespace's index does not mark the deployment: the note is in `degraded`
    and no provider's failures count it."""
    _hold(_state(build_age_ms=700_000))
    # The state is the process's: a record another test left would age between two
    # reads, so the search starts from none.
    provider_health.reset()

    await _search(_q(), _CH(scan=[_scanned("doc://a", 0.4)]))

    assert degradations.current() == [NOTE.format("unverified")]
    assert provider_health.status() == {"degraded": False, "providers": {}}


def test_the_answer_carries_the_methods_and_the_skipped_namespaces(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """`knowledge.search` copies the request's report to its answer, sends
    `brute_force` to the leg, and answers an empty method list in lexical mode."""
    import asyncio
    from types import SimpleNamespace

    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import knowledge_search as handler

    async def embed(_text: str) -> list[float]:
        return [0.5] * WIDTH

    monkeypatch.setattr(
        handler, "get_embedder", lambda: SimpleNamespace(model_name=MODEL, embed=embed)
    )
    ch = _CH(candidates=[_candidate("doc://a", 0.1)], scan=[_scanned("doc://a", 0.1)])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def no_documents(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def no_marks(*_: Any, **__: Any) -> Any:
        return handler.hit_marks.ServedPage({}, {})

    monkeypatch.setattr(handler.hit_documents, "fill", no_documents)
    monkeypatch.setattr(handler.hit_marks, "read", no_marks)
    _hold(_state())
    asked = KnowledgeSearchInput(
        org=ORG, namespace="docs", query="deploys", namespace_scope="this", search_mode="semantic"
    )

    out = asyncio.run(handler.handle_knowledge_search(asked))
    assert out.vector_methods == ["hnsw"] and out.vector_index_skipped == []
    assert [hit.source_uri for hit in out.results] == ["doc://a"]

    out = asyncio.run(
        handler.handle_knowledge_search(asked.model_copy(update={"brute_force": True}))
    )
    assert out.vector_methods == ["brute_force"]
    assert [(s.namespace, s.reason) for s in out.vector_index_skipped] == [("docs", "requested")]
    assert out.model_dump()["vector_index_skipped"] == [
        {"namespace": "docs", "reason": "requested"}
    ]

    out = asyncio.run(
        handler.handle_knowledge_search(asked.model_copy(update={"search_mode": "lexical"}))
    )
    assert out.vector_methods == [] and out.vector_index_skipped == []


async def test_a_clustered_namespace_is_read_through_its_copy(clock: ManualClock) -> None:
    """With no serving centroids the copy is read whole, as one cluster, within the
    time limit of a search's index read, and the keyed read gives the hits; the
    namespace is ranked `ivf` beside an indexed one."""
    _hold(_state())
    _hold_clustered("kb")
    ch = _CH(
        candidates=[_candidate("doc://a", 0.2)],
        clustered=[_candidate("doc://k", 0.1, namespace="kb")],
    )

    hits, report = await _search(_q(namespaces=("docs", "kb")), ch)

    assert [(h.namespace, h.source_uri, h.distance) for h in hits] == [
        ("kb", "doc://k", 0.1),
        ("docs", "doc://a", 0.2),
    ]
    assert report.ranked == {"docs": vi.HNSW, "kb": vi.IVF}
    sql, params, _ = ch.of("clustered")
    assert "ORDER BY distance ASC LIMIT {c:UInt32}" in sql
    assert "cid IN" not in sql and "cids" not in params
    assert ch.clustered_limits == [vi.SEARCH_READ_SECONDS]
    assert params["nss"] == ["kb"] and "ranked" not in ch.kinds()
    assert report.applied() == []


async def test_an_ivf_default_reads_no_namespace_through_clusters(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documents default is reported only: with it at `ivf`, a namespace with no
    `method` row, or a cleared one, is ranked by the scan and named in no skip, and one
    whose row says `ivf` keeps its clustered read. A cleared one is scanned in its
    copy."""

    monkeypatch.setattr(live, "vector_method_default_documents", vi.IVF)
    _hold()
    _hold_clustered("kb")
    _hold_clustered("wiki", method="default")
    ch = _CH(
        clustered=[
            _candidate("doc://k", 0.1, namespace="kb"),
            _candidate("doc://w", 0.4, namespace="wiki"),
        ],
        scan=[_scanned("doc://d", 0.3, "docs")],
    )

    hits, report = await _search(_q(namespaces=("docs", "kb", "wiki")), ch)

    assert [h.source_uri for h in hits] == ["doc://k", "doc://d", "doc://w"]
    assert report.ranked == {"docs": SCAN, "kb": vi.IVF, "wiki": SCAN}
    assert report.vector_index_skipped() == []
    assert sorted(params["nss"] for kind, _sql, params, _ in ch.calls if kind == "clustered") == [
        ["kb"],
        ["wiki"],
    ]
    assert ch.of("ranked")[1]["nss"] == ["docs"]


async def test_a_probe_set_past_the_scan_threshold_is_clamped_and_named(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probes are the setting's or the build's, the larger; those whose rows would
    pass the threshold are cut, the fresh tier and the emptied clusters always read, and
    the answer's `applied` names the clamp."""
    from server.core.vectors.index import ivf
    from server.knowledge.app import ivf_routers

    cents = ivf.Centroids(
        generation=3,
        matrix=ivf.unit_rows(np.eye(4, WIDTH, dtype=np.float32)),
        ids=np.asarray([11, 12, 13, 14], dtype=np.uint32),
        sizes={0: 100, 11: 1_000, 12: 1_000, 13: 1_000, 14: 1_000},
        band=64,
        empty=(15,),
        probes=4,
    )

    async def centroids(*_: Any, **__: Any) -> ivf.Centroids:
        return cents

    monkeypatch.setattr(ivf_routers, "centroids", centroids)
    monkeypatch.setattr(live, "vector_ivf_probes", 2)
    monkeypatch.setattr(live, "vector_method_threshold_documents", 2_500)
    _hold()
    _hold_clustered("kb", generation="3")
    ch = _CH(clustered=[_candidate("doc://k", 0.1, namespace="kb")])

    hits, report = await _search(_q(namespaces=("kb",), query_vec=[1.0] + [0.0] * 7), ch)

    assert [h.source_uri for h in hits] == ["doc://k"]
    _sql, params, _ = ch.of("clustered")
    assert params["cids"] == [0, 15, 11, 12]
    assert report.clamped == {"kb": (4, 2)}
    [applied] = report.applied()
    assert (applied.field, applied.requested, applied.served, applied.setting) == (
        "probes",
        4,
        2,
        "vector_method_threshold_documents",
    )


async def test_a_failed_clustered_read_is_scanned_and_skipped_for_a_while(
    clock: ManualClock,
) -> None:
    _hold()
    _hold_clustered("kb")
    ch = _CH(clustered_error=RuntimeError("timeout"), scan=[_scanned("doc://k", 0.3, "kb")])

    hits, report = await _search(_q(namespaces=("kb",)), ch)

    assert [h.source_uri for h in hits] == ["doc://k"]
    assert ch.kinds() == ["clustered", *SCANNED]
    assert report.ranked == {"kb": SCAN}
    assert report.vector_index_skipped() == [("kb", vi.SKIP_FAILED)]

    ch = _CH(
        clustered=[_candidate("doc://k", 0.1, namespace="kb")],
        scan=[_scanned("doc://k", 0.3, "kb")],
    )
    _hits, report = await _search(_q(namespaces=("kb",)), ch)
    assert "clustered" not in ch.kinds()
    assert report.vector_index_skipped() == [("kb", vi.SKIP_FAILED)]
    clock.advance(vi.INDEX_SKIP_SECONDS + 1)
    await _search(_q(namespaces=("kb",)), ch)
    assert "clustered" in ch.kinds()


async def test_a_refused_request_is_scanned(clock: ManualClock) -> None:
    """Each `ivf` namespace the scan ranks is named with its reason, as an `hnsw` one
    is."""
    # The scan of a request the clusters refuse ranks the copy's rows.
    _hold()
    _hold_clustered("kb")
    ch = _CH(scan=[_scanned("doc://k", 0.3, "kb")])
    _hits, report = await _search(_q(namespaces=("kb",), brute_force=True), ch)
    assert ch.kinds() == ["ranked", "keyed"]
    assert report.vector_index_skipped() == [("kb", vi.SKIP_REQUESTED)]


async def test_a_clustered_namespace_with_a_withheld_source_is_scanned_and_named_filtered(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The term that leaves a withheld copy out would cut a clustered page short as it
    cuts a graph's: the scan ranks that namespace, `filtered`, from its copy
    under that term, and the one beside it with nothing withheld keeps its clustered
    read."""
    from server.knowledge.app import copy_freshness

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(unread=frozenset({"kb"}))

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    _hold()
    _hold_clustered("kb", "wiki")
    ch = _CH(
        clustered=[_candidate("doc://w", 0.2, namespace="wiki")],
        scan=[_scanned("doc://k", 0.3, "kb")],
    )

    hits, report = await _search(_q(namespaces=("kb", "wiki")), ch)

    assert {(h.namespace, h.source_uri) for h in hits} == {("kb", "doc://k"), ("wiki", "doc://w")}
    assert report.vector_index_skipped() == [("kb", vi.SKIP_FILTERED)]
    assert report.ranked == {"kb": SCAN, "wiki": vi.IVF}
    assert ch.of("clustered")[1]["nss"] == ["wiki"]
    sql, params, _ = ch.of("ranked")
    assert params["nss"] == ["kb"] and params["wh_unread"] == ["kb"]
    assert "namespace IN {wh_unread:Array(String)}" in sql


def test_the_reference_names_every_reason_and_method() -> None:
    """The reasons and methods an answer can carry are the ones its fields describe."""
    page = (
        Path(__file__).resolve().parents[2] / "docs/reference/operations/knowledge.md"
    ).read_text()
    for word in (*vi.SKIP_REASONS, vi.BRUTE_FORCE, vi.HNSW, vi.IVF):
        assert f"`{word}`" in page, word
    assert vi.NOTED_SKIPS < set(vi.SKIP_REASONS)


# --- the two statements, on clickhouse-local ---

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


class _Local:
    """The tables kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        tables = ("chunks", "chunk_supersessions", "chunk_vectors", "chunk_ivf")
        run(["SET enable_quantized_codec = 1", *(ddl(t) for t in tables)], "SELECT 1", path=path)

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
        return run(["USE loom"], sql, params, path=self.path)


_VECTOR = "arrayMap(i -> toFloat32(cityHash64(number, i) % 2000) / 1000 - 1, range(3072))"
_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, embedding_model, "
    "embedding_dim, embedding, doc_version, agent, user_id, session_id) "
    f"SELECT 'o', 'docs', concat('doc://', toString(number)), 0, 'text', 'm', 3072, {_VECTOR}, "
    "1, 'a1', 'u1', 's1' FROM numbers(12)"
)
_INDEX_ROWS = (
    "INSERT INTO loom.chunk_vectors (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, agent, user_id, session_id, embedding) "
    "SELECT org, namespace, embedding_model, source_uri, chunk_idx, doc_version, agent, user_id, "
    "session_id, embedding FROM loom.chunks SETTINGS materialize_skip_indexes_on_insert = 0"
)
_RETIRE = (
    "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
    "doc_version, superseded_at) SELECT 'o', 'docs', 'm', 'doc://3', 1, now()"
)


@needs_clickhouse
async def test_the_same_key_has_the_same_distance_from_both_tables(tmp_path: Path) -> None:
    """The index table stores each chunk's vector as its copy row does, so the read
    through the index and the scan of the copy give one page: the same keys, in the same
    order, at the same distances, without the retired version."""
    ch = _Local(tmp_path)
    for statement in (_CHUNKS, COPIED_CHUNKS, _INDEX_ROWS, _RETIRE):
        await ch.query_all(statement)
    asked = _q(org="o", query_vec=[math.sin(i) for i in range(3072)], top_k=5, embedding_model="m")

    leg = vector_index_read.LegPlan("docs", "hnsw", count=vi.CANDIDATE_FLOOR)
    read = await vector_index_read.page(asked, vector_index_read.Plan((leg,)), ch)  # type: ignore[arg-type]
    scanned = await hybrid_search(asked, ch=ch)  # type: ignore[arg-type]

    through = read.hits
    assert not read.fell and len(scanned) == 5
    assert [h.source_uri for h in through] == [h.source_uri for h in scanned]
    assert "doc://3" not in {h.source_uri for h in through}
    for index_hit, scan_hit in zip(through, scanned, strict=True):
        assert index_hit.distance == pytest.approx(scan_hit.distance, abs=1e-6)
        assert dataclasses.replace(index_hit, distance=0.0, score=0.0) == dataclasses.replace(
            scan_hit, distance=0.0, score=0.0
        )


@needs_clickhouse
def test_the_org_state_read_is_one_row_a_namespace_of_that_org(tmp_path: Path) -> None:
    """The search's state read returns the org's namespaces only, each with its newest
    rows and their ages by ClickHouse's clock."""
    run([ddl("chunk_vector_state")], "SELECT 1", path=tmp_path)
    insert = (
        "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, actor, "
        "written_at) SELECT {org:String}, 'docs', {slot:String}, {value:String}, "
        "{detail:String}, 't', now64(3) - toIntervalSecond({ago:UInt32})"
    )
    detail = json.dumps({"reset": 0, "model": "m", "width": 8})
    for org, slot, value, held, ago in (
        ("o", "method", "hnsw", "", 90),
        ("o", "build", "ready", detail, 30),
        ("other", "method", "hnsw", "", 0),
    ):
        row = {"org": org, "slot": slot, "value": value, "detail": held, "ago": ago}
        run(["USE loom"], insert, row, path=tmp_path)
    rows = run(["USE loom"], S.org_build_states, {"org": "o"}, path=tmp_path)
    (state,) = [vi.index_state(row) for row in rows]
    assert (state.org, state.namespace, state.method, state.build) == ("o", "docs", "hnsw", "ready")
    assert 30_000 <= state.build_age_ms < 90_000
    assert not state.refusal(model="m", width=8, below_age_ms=10**12)
    assert state.refusal(model="m", width=8, below_age_ms=state.build_age_ms) == "unverified"


async def test_the_keyed_read_leaves_out_a_withheld_sources_copies(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read through an index serves a copy the scan would withhold: the
    keyed read on `loom.chunks` carries the term and its values, also for a source that
    passed the bound after the plan was made."""
    from server.knowledge.app import copy_freshness

    source = "11111111-1111-4111-8111-111111111111"
    held = copy_freshness.Withheld(pairs=frozenset({("docs", source)}))
    # What the plan is answered, then what the keyed read is.
    answers = [copy_freshness.Withheld(), held]

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        assert (org, tuple(namespaces)) == (ORG, ("docs",))
        return answers.pop(0)

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    _hold(_state())
    near = [_candidate(f"source-doc:{source}:page", 0.1), _candidate("doc://b", 0.2)]
    ch = _CH(candidates=near, live=[("docs", "doc://b", 0, 1)])

    hits, report = await _search(_q(), ch)

    assert [h.source_uri for h in hits] == ["doc://b"] and not answers
    assert report.vector_methods() == ["hnsw"]
    sql, params, _settings = ch.of("keyed")
    assert "NOT (startsWith(source_uri, {wh_prefix:String}) AND (" in sql
    assert params["wh_pairs"] == [("docs", source)] and params["wh_prefix"] == "source-doc:"


@pytest.mark.parametrize(
    "held",
    [
        {"pairs": frozenset({("docs", "11111111-1111-4111-8111-111111111111")})},
        {"unread": frozenset({"docs"})},
        # A native source past its deletion bound, and withhold cards that were not read.
        {"org": ORG, "tagged": frozenset({("docs", "source:wiki")})},
        {"org": ORG, "unread_native": frozenset({"docs"})},
    ],
)
async def test_a_namespace_with_a_withheld_source_is_scanned_as_a_filtered_request_is(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, held: dict[str, Any]
) -> None:
    """Fails when a namespace that holds a withheld source, or whose stamps or withhold
    cards could not be read, is read through its index: the term would cut the graph's
    page short, so the scan ranks it under the term, the reason is `filtered`, no read of
    the index is counted as failed, and a namespace beside it with nothing withheld keeps
    its index."""
    from server.knowledge.app import copy_freshness

    left_out = copy_freshness.Withheld(**held)

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return left_out

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    _hold(_state(), _state("wiki"))
    near = [_candidate("doc://w", 0.3, namespace="wiki")]
    ch = _CH(candidates=near, scan=[_scanned("doc://b", 0.2)])

    hits, report = await _search(_q(namespaces=("docs", "wiki")), ch)

    assert [(h.namespace, h.source_uri) for h in hits] == [("docs", "doc://b"), ("wiki", "doc://w")]
    assert report.vector_index_skipped() == [("docs", vi.SKIP_FILTERED)]
    assert report.ranked == {"docs": SCAN, "wiki": "hnsw"}
    assert ch.of("candidates")[1]["idx"] == ["wiki"]
    # The keyed read of the ranked copy rows leaves the withheld documents out.
    assert ch.kinds() == ["candidates", "keyed", *SCANNED]
    assert ch.of("ranked")[1]["nss"] == ["docs"]
    _rank, (sql, params, _settings) = [
        call[1:] for call in ch.calls if call[2].get("nss") == ["docs"]
    ]
    assert left_out.sql({}) in sql
    assert degradations.current() == [] and len(vector_index_read._skips) == 0


async def test_a_namespace_the_label_condition_narrows_is_counted_or_scanned(
    clock: ManualClock,
) -> None:
    """Fails when a graph whose rows the label condition leaves out is read without a
    count of the rows the caller may read, or when a clustered namespace with rows left
    out is read through its clusters: the probed clusters are the query's nearest
    whatever the caller may see in them. The graph whose readable rows fall under
    `vector_filter_postfilter_min_share` is scanned as `permission`, the clustered one as
    `filtered`, and a namespace beside them with nothing left out keeps its graph. The
    index status plans for any reader and names neither."""
    from server.core.label_scope import LabelScope

    removed = ("r#0:default_label",)

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"docs": removed, "kb": removed})

    label_scope.install(loader)
    _hold(_state(detail={"rows": 1000}), _state("wiki"))
    _hold_clustered("kb")
    near = [_candidate("doc://w", 0.3, namespace="wiki")]
    scan = [_scanned("doc://b", 0.2), _scanned("doc://k", 0.25, "kb")]
    ch = _CH(candidates=near, scan=scan, matches=100)

    hits, report = await _search(_q(namespaces=("docs", "kb", "wiki")), ch)

    assert [(h.namespace, h.source_uri) for h in hits] == [
        ("docs", "doc://b"),
        ("kb", "doc://k"),
        ("wiki", "doc://w"),
    ]
    assert report.vector_index_skipped() == [
        ("docs", vi.SKIP_PERMISSION),
        ("kb", vi.SKIP_FILTERED),
    ]
    assert report.ranked == {"docs": SCAN, "kb": SCAN, "wiki": vi.HNSW}
    assert ch.of("candidates")[1]["idx"] == ["wiki"]
    # The copy's ranking applies the label condition before it ranks.
    sql, params, _settings = ch.of("ranked")
    assert "hasAny(reach_removed" in sql and list(removed) in params.values()
    assert params["nss"] == ["docs", "kb"]
    assert degradations.current() == [] and len(vector_index_read._skips) == 0
    status = vector_index_read.default_search_skip
    assert await status(ORG, "docs", model=MODEL, width=WIDTH, ch=ch) == ""  # type: ignore[arg-type]


# --- A namespace served by a scan, read through its copy ---


def _hold_copied(
    *namespaces: str, copy: str = vi.READY, method: str = "", model: str = MODEL, total: int = 0
) -> None:
    """Put a `copy/documents` row of `model` that counts `total` rows for each of
    `namespaces` in the org's cached state, and a `method` row when `method` names one:
    with none, a namespace is read as the class's scan."""
    rows = []
    for ns in namespaces:
        rows.append(_copy_row(ns, copy, model, total))
        if method:
            rows.append({"namespace": ns, "slot": "method", "value": method})
    _until, held = index_state._cache[(DOCUMENT_INDEX, ORG)]
    index_state._cache[(DOCUMENT_INDEX, ORG)] = (
        math.inf,
        index_state._State([*held.rows, *rows], held.indexed, WIDTH),
    )


async def test_a_scanned_namespace_with_a_complete_copy_rescores_from_the_copy(
    clock: ManualClock, state_now: _StateNow
) -> None:
    """One codes-first statement over the copy ranks, and only the hits' rows are read
    from the chunks; the answer names the namespace `brute_force`, as a scan. A statement
    short of its candidates holds every row of its copies the request may see, so no
    state is read again."""
    _hold()
    _hold_copied("kb", "kc")
    ch = _CH(
        clustered=[
            _candidate("doc://k", 0.1, namespace="kb"),
            _candidate("doc://c", 0.2, namespace="kc"),
        ]
    )

    hits, report = await _search(_q(namespaces=("kb", "kc")), ch)

    assert [(h.namespace, h.source_uri, h.distance) for h in hits] == [
        ("kb", "doc://k", 0.1),
        ("kc", "doc://c", 0.2),
    ]
    assert ch.kinds() == ["clustered", "keyed"] and state_now.reads == 0
    sql, params, _ = ch.of("clustered")
    # the keys the keyed read takes, and no more: the rest would only be rescored
    assert params["nss"] == ["kb", "kc"] and params["c"] == 10 + docs.CANDIDATE_SPARE_KEYS
    assert "vector_search_use_quantized_codes = 1" in sql
    assert "cid IN" not in sql and "user_id" not in sql
    assert report.ranked == {"kb": SCAN, "kc": SCAN}
    assert report.vector_index_skipped() == [("kb", BELOW), ("kc", BELOW)]


async def test_a_namespace_served_exact_reads_its_copy_at_full_precision(
    clock: ManualClock,
) -> None:
    _hold()
    _hold_copied("kb", method="exact")
    ch = _CH(clustered=[_candidate("doc://k", 0.1, namespace="kb")])

    hits, _report = await _search(_q(namespaces=("kb",)), ch)

    assert [h.source_uri for h in hits] == ["doc://k"]
    sql, _params, _ = ch.of("clustered")
    # no codes flag; the scan's thread split alone
    assert sql.endswith(
        "SETTINGS merge_tree_min_rows_for_concurrent_read = "
        f"{live.vector_scan_concurrent_read_min_rows}"
    )


async def test_a_shared_only_request_reads_the_copy_with_its_one_term(
    clock: ManualClock,
) -> None:
    """`shared_only` is the one filter the copy applies itself: the rows written for no
    one user."""
    _hold()
    _hold_copied("kb")
    ch = _CH(clustered=[_candidate("doc://k", 0.1, namespace="kb")])

    await _search(_q(namespaces=("kb",), shared_only=True), ch)

    sql, _params, _ = ch.of("clustered")
    assert "user_id = '-'" in sql
    _keyed_sql, keyed, _ = ch.of("keyed")
    assert "user_id = '-'" in _keyed_sql and keyed["nss"] == ["kb"]


@pytest.mark.parametrize(
    "over",
    [
        *(
            {name: value}
            for name, value in _FILTERS.items()
            if name not in ("shared_only", "record_ns")
        ),
        {"brute_force": True},
        {"include_hidden": True},
        {"top_k": 126},
        {"shared_only": True, "top_k": 126},
        {"shared_only": True, "include_hidden": True},
    ],
)
async def test_a_request_the_copy_page_cannot_answer_is_ranked_from_the_copy_by_its_scan(
    clock: ManualClock, over: dict[str, Any]
) -> None:
    """A filter the copy does not hold, hidden chunks, brute force or a page past the
    candidate bound is no page of the copy: its scan ranks the copy rows, under the
    request's scope where the copy carries every column it reads (the user, the session,
    the address) and among the chunk keys the scope selects, once a count finds no more
    of them than `KEYED_ROWS`, where a filter reads another, and reads no chunk's
    vector."""
    _hold()
    _hold_copied("kb")
    ch = _CH(scan=[_scanned("doc://k", 0.3, "kb")])

    q = _q(namespaces=("kb",), **over)
    with vector_index_read.reporting() as report:
        hits = await hybrid_search(q, ch=ch)  # type: ignore[arg-type]

    keyed = bool(set(over) - set(_CARRIED) - {"include_hidden", "brute_force", "top_k"})
    assert ch.kinds() == ["counted"] * keyed + ["ranked", "keyed"]
    assert [h.source_uri for h in hits] == ["doc://k"]
    sql, params, _sent = ch.of("ranked")
    assert ("FROM loom.chunks" in sql) is keyed
    assert params["n"] == q.top_k + docs.CANDIDATE_SPARE_KEYS
    assert not re.search(r"\bembedding\b(?!_)", ch.of("keyed")[0])
    if not keyed:
        assert "hidden = 0" in sql or over.get("include_hidden")
        for name, term in _CARRIED.items():
            assert (term in sql) is (name in over), name
    assert report.ranked == {"kb": "exact" if q.brute_force else SCAN}


# The filters a copy row carries the columns of, and a term each renders on them.
_CARRIED = {
    "shared_only": "user_id = '-'",
    "session_ids": "session_id IN {sessions:Array(String)}",
    "uri_prefixes": "startsWith(source_uri, {pfx0:String})",
    "linked_docs": "(namespace, source_uri) IN",
    "unlinked_docs": "(namespace, source_uri) NOT IN",
}


def test_the_filters_a_copy_row_carries_render_on_the_copy_alone() -> None:
    """Fails when a filter on a column the copy rows carry renders among those they do not
    (`_uncarried_filters`), whose keys a scan would then read from the chunks, or another
    filter renders among those the copy rows apply (`_carried_filters`), which would
    select other rows than the chunks' scope."""
    for name, term in _CARRIED.items():
        alone = _q(**{name: _FILTERS[name]})
        (carried,), _ = search._carried_filters(alone)
        assert term in carried and search._uncarried_filters(alone) == ([], {}), name
    for name in _FILTERS.keys() - _CARRIED.keys() - {"record_ns"}:
        alone = _q(**{name: _FILTERS[name]})
        assert search._carried_filters(alone) == ([], {}), name
        assert search._uncarried_filters(alone)[0], name


def _broad(live: list[tuple[str, str, int, int]]) -> _CH:
    """A namespace of 300 copy rows, nearest first, whose keyed ranking under a filter
    would hold more keys than `KEYED_ROWS`; the filter holds the chunks of `live`."""
    near = [_scanned(f"doc://{i:03d}", i / 1000, "kb") for i in range(300)]
    return _CH(scan=near, live=live, keys_overflow=True)


def _hit_fields(sql: str) -> bool:
    """Whether a keyed read takes the hit columns, not the key alone."""
    return "content, context" in sql


async def test_a_broad_filter_ranks_a_window_of_the_copy_rows_and_keeps_what_it_holds(
    clock: ManualClock,
) -> None:
    """A filter whose keys outnumber `KEYED_ROWS` sends no keyed ranking: it ranks the
    copy rows under the rest of its scope, `_WINDOW` times the page and its spare keys
    deep, reads the window's keys under the filter a page's keyed reads at a time until
    the page and its spare keys are held, and then the hit columns of those alone. The
    page is the filtered scan's."""
    _hold()
    _hold_copied("kb")
    held = [("kb", f"doc://{i:03d}", 0, 1) for i in range(0, 300, 5)]
    ch = _broad(live=held)

    hits, _report = await _search(_q(namespaces=("kb",), tags=["policy"], top_k=2), ch)

    assert [h.source_uri for h in hits] == ["doc://000", "doc://005"]
    assert ch.kinds() == ["counted", "ranked", "keyed", "keyed"]
    window, bound, sent = ch.of("ranked")
    assert "FROM loom.chunks" not in window and "hasAny(tags" not in window
    count = 2 + docs.CANDIDATE_SPARE_KEYS
    assert bound["n"] == count * search._WINDOW and not sent
    walked, read = [call[1:] for call in ch.calls if call[0] == "keyed"]
    # One round of 64 window keys holds 13 of the filter's rows: no second round.
    assert len(walked[1]["keys"]) == 64 and not _hit_fields(walked[0])
    assert len(read[1]["keys"]) == count and _hit_fields(read[0])
    assert all("hasAny(tags" in sql for sql, _params, _sent in (walked, read))


async def test_a_broad_filter_the_window_falls_short_of_ranks_its_keys_a_run_at_a_time(
    clock: ManualClock,
) -> None:
    """A window that holds fewer of the filter's rows than the page and its spare keys,
    and has more copy rows past it, is no answer: every key of the window is read, and the
    copy rows of every key the filter selects are ranked a run of addresses at a time,
    each run's ranking holding its own keys alone. The page is the filtered scan's, and no
    chunk's vector is read."""
    _hold()
    _hold_copied("kb")
    ch = _broad(live=[("kb", "doc://003", 0, 1), ("kb", "doc://250", 0, 1)])
    ch.runs = ["doc://149"]

    hits, _report = await _search(_q(namespaces=("kb",), tags=["policy"], top_k=2), ch)

    assert [h.source_uri for h in hits] == ["doc://003", "doc://250"]
    count = 2 + docs.CANDIDATE_SPARE_KEYS
    window, *runs = [call for call in ch.calls if call[0] == "ranked"]
    assert window[2]["n"] == count * search._WINDOW and "FROM loom.chunks" not in window[1]
    walked = [call for call in ch.calls if call[0] == "keyed"][:-1]
    assert sum(len(params["keys"]) for _kind, _sql, params, _sent in walked) == window[2]["n"]
    assert ch.kinds()[-5:] == ["run_end", "ranked", "run_end", "ranked", "keyed"]
    for _kind, sql, params, _sent in [call for call in ch.calls if call[0] == "run_end"]:
        assert "hasAny(tags" in sql and "q" not in params
    assert [(params.get("run_after"), params.get("run_last")) for _k, _s, params, _ in runs] == [
        (None, "doc://149"),
        ("doc://149", None),
    ]
    for _kind, sql, params, _sent in runs:
        assert "FROM loom.chunks" in sql and "hasAny(tags" in sql and params["n"] == count
    assert "scan" not in ch.kinds()


async def test_a_broad_filter_s_page_the_runs_leave_short_ranks_the_runs_deeper(
    clock: ManualClock,
) -> None:
    """Fails when a broad filter whose runs ranking left the page short (here a key the
    copy holds a row of again and again) sends its window first again, 16 times as deep,
    whose keyed reads would hold too few as well: the ranking sent again ranks the keys
    the filter selects a run at a time, `_WINDOW` times as deep, and reads no key twice."""
    _hold()
    _hold_copied("kb")
    count = 2 + docs.CANDIDATE_SPARE_KEYS
    ch = _broad(live=[("kb", "doc://003", 0, 1)])
    ch.scan += [_scanned("doc://003", 0.003, "kb")] * count

    hits, _report = await _search(_q(namespaces=("kb",), tags=["policy"], top_k=2), ch)

    assert [h.source_uri for h in hits] == ["doc://003"]
    ranked = [at for at, call in enumerate(ch.calls) if call[0] == "ranked"]
    assert [(ch.calls[at][2]["n"], "FROM loom.chunks" in ch.calls[at][1]) for at in ranked] == [
        (count * search._WINDOW, False),
        (count, True),
        (count * search._WINDOW, True),
    ]
    read = [p["keys"] for kind, _sql, p, _ in ch.calls[ranked[1] :] if kind == "keyed"]
    assert read == [[("kb", "doc://003", 0, 1)]]
    assert degradations.current() == []


async def test_a_key_the_copy_holds_twice_leaves_the_page_whole(clock: ManualClock) -> None:
    """Fails when a key whose copy row was written again before the first one's delete
    applied takes two places of the scan's ranking (here a brute-force one) and leaves
    the page short: the ranking reads spare rows past the page, and the key is served
    once."""
    _hold()
    _hold_copied("kb")
    near = [_scanned("doc://a", 0.1, "kb"), _scanned("doc://b", 0.2, "kb")]
    ch = _CH(scan=[near[0], *near, _scanned("doc://c", 0.3, "kb")])

    hits, _report = await _search(_q(namespaces=("kb",), top_k=2, brute_force=True), ch)

    assert [h.source_uri for h in hits] == ["doc://a", "doc://b"]
    assert ch.kinds() == ["ranked", "keyed"]
    assert ch.of("keyed")[1]["keys"] == [("kb", f"doc://{x}", 0, 1) for x in "abc"]


async def test_a_copy_row_whose_chunk_the_scope_dropped_leaves_the_page_whole(
    clock: ManualClock,
) -> None:
    """Fails when a copy row whose chunk the scope no longer holds (an erasure deleted it
    before its copy rows) takes a place of the page: the page is the next
    chunks', top_k of them."""
    _hold()
    _hold_copied("kb")
    near = [_scanned(f"doc://{x}", d, "kb") for x, d in (("a", 0.1), ("gone", 0.15), ("b", 0.2))]
    ch = _CH(scan=near, live=[("kb", "doc://a", 0, 1), ("kb", "doc://b", 0, 1)])

    hits, _report = await _search(_q(namespaces=("kb",), top_k=2, brute_force=True), ch)

    assert [h.source_uri for h in hits] == ["doc://a", "doc://b"]
    assert ch.kinds() == ["ranked", "keyed"]


async def test_a_copy_page_left_short_while_the_copy_held_more_ranks_the_copy_deeper(
    clock: ManualClock,
) -> None:
    """Fails when a ranking that returned every row it asked for, all of whose chunks the
    scope dropped, serves a short page or scans the chunks' vectors, or when the deeper
    ranking reads a key the first one read again: the copy is ranked again `_WINDOW`
    times as deep, and only its new keys are read. The page is whole once the ranking
    holds every row, so no note is added."""
    _hold()
    _hold_copied("kb")
    gone = [_scanned(f"doc://gone{i:02d}", i / 100, "kb") for i in range(12)]
    ch = _CH(scan=[*gone, _scanned("doc://k", 0.5, "kb")], live=[("kb", "doc://k", 0, 1)])

    hits, _report = await _search(_q(namespaces=("kb",), top_k=2, brute_force=True), ch)

    assert [h.source_uri for h in hits] == ["doc://k"]
    assert ch.kinds() == ["ranked", "keyed", "ranked", "keyed"]
    count = 2 + docs.CANDIDATE_SPARE_KEYS
    ranked = [call[2]["n"] for call in ch.calls if call[0] == "ranked"]
    assert ranked == [count, count * search._WINDOW]
    first, deeper = [call[2]["keys"] for call in ch.calls if call[0] == "keyed"]
    assert len(first) == count and deeper == [("kb", "doc://k", 0, 1)]
    assert degradations.current() == []


async def test_a_page_the_deeper_ranking_leaves_short_is_served_short_with_a_note(
    clock: ManualClock,
) -> None:
    """Fails when a scan whose copy rows are all of chunks the scope dropped ranks the copy
    deeper without end, reading the chunk rows of every key ranked: past one ranking
    deeper the page is served short, and `degraded` names it."""
    _hold()
    _hold_copied("kb")
    gone = [_scanned(f"doc://gone{i:03d}", i / 1000, "kb") for i in range(400)]
    ch = _CH(scan=[*gone, _scanned("doc://k", 0.5, "kb")], live=[("kb", "doc://k", 0, 1)])

    hits, _report = await _search(_q(namespaces=("kb",), top_k=2, brute_force=True), ch)

    assert hits == []
    count = 2 + docs.CANDIDATE_SPARE_KEYS
    ranked = [call[2]["n"] for call in ch.calls if call[0] == "ranked"]
    assert ranked == [count, count * search._WINDOW]
    read = [key for call in ch.calls if call[0] == "keyed" for key in call[2]["keys"]]
    assert len(read) == len(set(read)) == ranked[-1]
    assert "scan" not in ch.kinds()
    assert degradations.current() == [f"knowledge: {search.COPY_PAGE_SHORT}"]


class _ShadowedScan(_CH):
    """A copy beside a readable shadow: the copy holds no shadow's rows, and a
    scan of the chunks reads the namespaces its condition names, under `live`."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        params = params or {}
        if "SELECT count() AS n" in sql:
            return await super().query_all(sql, params, **kw)
        if "FROM loom.chunk_ivf" in sql and "n" in params:
            self.calls.append(("ranked", sql, params, kw.get("settings")))
            rows = [r for r in self.scan if not naming.is_shadow(r["namespace"])]
            return sorted(rows, key=lambda r: r["distance"])[: params["n"]]
        if "FROM loom.chunks" in sql and "IN {keys:" not in sql:
            self.calls.append(("scan", sql, params, kw.get("settings")))
            named = {v for v in params.values() if isinstance(v, str)}
            rows = [
                r
                for r in self.scan
                if r["namespace"] in named
                and (self.live is None or source_candidates.version_key(r) in self.live)
            ]
            return sorted(rows, key=lambda r: r["distance"])[: params["top_k"]]
        return await super().query_all(sql, params, **kw)


def _shadow_readable(monkeypatch: pytest.MonkeyPatch, target: str) -> str:
    """Let the request read a label set of `target`'s derived shadow, and name it."""
    from server.core import label_scope

    shadow = naming.shadow_of(target)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    return shadow


async def test_a_scan_of_a_complete_copy_scans_a_readable_shadow_beside_it(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request the copy page refuses, over a namespace beside its readable
    shadow, which has no copy: the scan ranks the namespace's copy rows, the
    shadow's chunks are scanned alone, and the two merge by distance. Fails when the
    shadow turns the namespace's ranking onto the chunks' vectors."""
    shadow = _shadow_readable(monkeypatch, "kb")
    _hold()
    _hold_copied("kb")
    near = [_scanned("doc://a", 0.1, "kb"), _scanned("doc://d", 0.15, shadow)]
    ch = _ShadowedScan(scan=[*near, _scanned("doc://c", 0.3, "kb")])

    hits, report = await _search(_q(namespaces=("kb",), top_k=2, brute_force=True), ch)

    assert [(h.namespace, h.source_uri) for h in hits] == [("kb", "doc://a"), (shadow, "doc://d")]
    assert sorted(ch.kinds()) == ["keyed", "ranked", "scan"]
    assert "FROM loom.chunks" not in ch.of("ranked")[0]
    _sql, scanned, _ = ch.of("scan")
    assert shadow in scanned.values() and "kb" not in scanned.values()
    assert report.ranked == {"kb": "exact"}


async def test_a_copy_page_left_short_beside_a_readable_shadow_ranks_the_copy_deeper(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page the copy ranking left short beside a readable shadow scans the
    chunks' vectors, or serves the shadow's chunk twice: the copy is ranked deeper, and
    the shadow is scanned once beside it."""
    shadow = _shadow_readable(monkeypatch, "kb")
    _hold()
    _hold_copied("kb")
    gone = [_scanned(f"doc://gone{i:02d}", i / 100, "kb") for i in range(12)]
    near = [_scanned("doc://d", 0.005, shadow), _scanned("doc://k", 0.5, "kb")]
    live = [source_candidates.version_key(r) for r in near]
    ch = _ShadowedScan(scan=[*gone, *near], live=live)

    hits, _report = await _search(_q(namespaces=("kb",), top_k=3, brute_force=True), ch)

    assert [(h.namespace, h.source_uri) for h in hits] == [(shadow, "doc://d"), ("kb", "doc://k")]
    # The deeper ranking returns no key the first one did not, so no key is read again.
    assert sorted(ch.kinds()) == ["keyed", "ranked", "ranked", "scan"]
    _sql, scanned, _ = ch.of("scan")
    assert shadow in scanned.values() and "kb" not in scanned.values()


async def test_the_audience_count_ranks_a_complete_copy_and_scans_a_readable_shadow(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audience count's scan of a namespace ranks its copy rows and scans its
    readable shadow's chunks alone beside them, merged by distance."""
    shadow = _shadow_readable(monkeypatch, "cut")
    _hold()
    _hold_copied("cut")
    near = [_scanned("doc://a", 0.1, "cut"), _scanned("doc://d", 0.15, shadow)]
    ch = _ShadowedScan(scan=[*near, _scanned("doc://c", 0.3, "cut")])

    hits = await search._cut_scan(_q(namespaces=("cut",), top_k=2), ch)  # type: ignore[arg-type]

    assert [(h.namespace, h.source_uri) for h in hits] == [("cut", "doc://a"), (shadow, "doc://d")]
    assert sorted(ch.kinds()) == ["keyed", "ranked", "scan"]
    _sql, scanned, _ = ch.of("scan")
    assert shadow in scanned.values() and "cut" not in scanned.values()


async def test_a_past_time_over_a_complete_copy_ranks_the_copy_rows_live_then(
    clock: ManualClock,
) -> None:
    """A search at a past time ranks the copy rows live then, under its scope, and reads
    the hits' rows at their keys under that scope: no clusters, no scan of the chunks'
    vectors, no set of the chunks' keys, and a key the scope no longer holds is
    dropped."""
    _hold()
    _hold_copied("kb")
    near = [_scanned("doc://k", 0.1, "kb"), _scanned("doc://gone", 0.2, "kb")]
    ch = _CH(scan=near, live=[("kb", "doc://k", 0, 1)])

    hits, report = await _search(_q(namespaces=("kb",), record_ns=_FILTERS["record_ns"]), ch)

    assert ch.kinds() == ["ranked", "keyed"]
    sql, params, _ = ch.of("ranked")
    assert sql.startswith(
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance FROM loom.chunk_ivf "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND embedding_model = {model:String} AND "
    )
    # The copy rows' own liveness at the past time decides, and no copy cluster is read.
    assert live_copy_at_sql(namespace="ns_at", model="model") in sql
    assert "FROM loom.chunks" not in sql and "cid" not in sql
    assert "ORDER BY distance ASC LIMIT {n:UInt32}" in sql
    assert params["nss"] == ["kb"] and params["n"] == 10 + docs.CANDIDATE_SPARE_KEYS
    keyed_sql, keyed, _ = ch.of("keyed")
    assert not re.search(r"\bembedding\b(?!_)", keyed_sql) and "q" not in keyed
    assert keyed["keys"] == [("kb", "doc://gone", 0, 1), ("kb", "doc://k", 0, 1)]
    assert [(h.source_uri, h.distance) for h in hits] == [("doc://k", 0.1)]
    assert report.ranked == {"kb": SCAN}


async def test_a_past_time_over_a_complete_copy_ranks_only_the_copy_rows_the_caller_reads(
    clock: ManualClock,
) -> None:
    """Fails when a ranking of the copy rows leaves out the caller's label condition: a
    copy row carries its chunk's label columns, so the condition that leaves a labelled
    chunk out of the caller's scan of the chunks leaves its copy row out of the ranking,
    and the keyed read of the hits applies it again."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"kb": ("team#0:restricted",)})

    label_scope.install(loader)
    _hold()
    _hold_copied("kb")
    ch = _CH(scan=[_scanned("doc://k", 0.1, "kb")])

    await _search(_q(namespaces=("kb",), record_ns=_FILTERS["record_ns"]), ch)

    for kind in ("ranked", "keyed"):
        sql, params, _ = ch.of(kind)
        assert "hasAny(reach_removed" in sql and ["team#0:restricted"] in params.values(), kind
    assert "FROM loom.chunks" not in ch.of("ranked")[0]


async def test_the_rewrite_leg_over_a_complete_copy_measures_the_query_from_the_copy_row(
    clock: ManualClock,
) -> None:
    """The rewrite leg's scan of a filtered request ranks the copy rows by the rewrite's
    vector and measures each one's distance from the query's on the same copy row: the
    keyed read of the chunks reads no vector and binds neither."""
    _hold()
    _hold_copied("kb")
    ch = _CH(scan=[{**_scanned("doc://k", 0.2, "kb"), "query_distance": 0.35}])

    (hit,) = await search.rewrite_search(
        _q(namespaces=("kb",), tags=["policy"], rewrite_vec=[0.25] * WIDTH),
        ch=ch,  # type: ignore[arg-type]
    )

    assert ch.kinds() == ["counted", "ranked", "keyed"]
    assert not {"q", "from_q"} & set(ch.of("counted")[1])
    sql, params, _ = ch.of("ranked")
    assert "cosineDistance(embedding, {from_q:Array(Float32)}) AS query_distance" in sql
    assert params["q"] == [0.25] * WIDTH and params["from_q"] == [0.5] * WIDTH
    keyed_sql, keyed, _ = ch.of("keyed")
    assert not re.search(r"\bembedding\b(?!_)", keyed_sql)
    assert not {"q", "from_q"} & set(keyed)
    assert (hit.source_uri, hit.distance, hit.query_distance) == ("doc://k", 0.2, 0.35)


async def test_the_rewrite_leg_reads_a_complete_copys_page_measuring_the_query_on_the_copy(
    clock: ManualClock,
) -> None:
    """Fails when the rewrite leg's page of the copy measures each hit's distance
    from the query on the chunk row, which reads the chunks' vectors: the keyed read takes
    the hit columns alone, the copy rows of its keys give each one's distance, read
    beside, and a key the copy holds no row of is left out."""
    _hold()
    _hold_copied("kb")
    near = [_candidate("doc://k", 0.1, namespace="kb"), _candidate("doc://x", 0.2, namespace="kb")]
    ch = _CH(clustered=near, measured={("kb", "doc://k", 0, 1): 0.35})

    (hit,) = await search.rewrite_search(
        _q(namespaces=("kb",), rewrite_vec=[0.25] * WIDTH),
        ch=ch,  # type: ignore[arg-type]
    )

    assert sorted(ch.kinds()) == ["clustered", "keyed", "measured"]
    keyed_sql, keyed, _ = ch.of("keyed")
    assert not re.search(r"\bembedding\b(?!_)", keyed_sql) and "from_q" not in keyed
    measured_sql, measured, _ = ch.of("measured")
    assert "FROM loom.chunk_ivf" in measured_sql and measured["q"] == [0.5] * WIDTH
    assert measured["keys"] == [("kb", "doc://k", 0, 1), ("kb", "doc://x", 0, 1)]
    assert (hit.source_uri, hit.distance, hit.query_distance) == ("doc://k", 0.1, 0.35)


async def test_a_cut_namespace_with_a_complete_copy_is_counted_from_its_copy_rows(
    clock: ManualClock,
) -> None:
    """The scan that ranks a namespace the audience cut, to count its documents, ranks
    its copy's rows and reads no chunk's vector. It reads their keys under the
    cut's scope, the key alone: a key the copy holds twice is counted once, and a copy
    row whose chunk the scope no longer holds (an erasure deleted it before its copy
    rows) is not counted."""
    _hold(_state())
    _hold_copied("cut")
    near = [_candidate("doc://a", 0.1), _candidate("doc://b", 0.2), _candidate("doc://c", 0.3)]
    s1 = _scanned("doc://s1", 0.05, "cut")
    cut = [_scanned("doc://gone", 0.01, "cut"), s1, s1, _scanned("doc://s2", 0.35, "cut")]
    live = [("docs", f"doc://{x}", 0, 1) for x in "abc"]
    live += [("cut", "doc://s1", 0, 1), ("cut", "doc://s2", 0, 1)]
    ch = _CH(candidates=near, scan=cut, live=live)

    with coverage_tally.collect() as tally:
        hits, _report = await _search(_q(top_k=3, audience_withheld=("cut",)), ch)

    assert sorted(ch.kinds()) == ["candidates", "keyed", "keyed", "ranked"]
    assert [h.source_uri for h in hits] == ["doc://a", "doc://b", "doc://c"]
    sql, params, _ = ch.of("ranked")
    assert params["nss"] == ["cut"] and "FROM loom.chunks" not in sql
    (counted,) = [call for call in ch.calls if call[0] == "keyed" and call[2]["nss"] == ["cut"]]
    _kind, keyed_sql, keyed, _sent = counted
    assert keyed["keys"] == [("cut", f"doc://{x}", 0, 1) for x in ("gone", "s1", "s2")]
    assert not _hit_fields(keyed_sql)
    assert tally.withheld == {"audience": {("cut", "doc://s1")}}


class _Uncopied(_CH):
    """`_CH` whose copy holds no row of `cut`, a namespace whose copy is still filling."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        rows = await super().query_all(sql, params, **kw)
        if self.calls[-1][0] == "ranked":
            return [r for r in rows if r["namespace"] != "cut"]
        return rows


async def test_the_literal_leg_scans_a_cut_namespaces_readable_shadow_beside_the_copy(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the literal leg's scan of the copies leaves out the readable shadow
    of a namespace the audience cut, whose chunks no copy holds: the shadow's rows would
    go uncounted. It is scanned on the chunks beside the copy's ranking."""
    shadow = _shadow_readable(monkeypatch, "cut")
    _hold()
    _hold_copied("kb", "cut")
    ch = _ShadowedScan(scan=[_scanned("doc://k", 0.1, "kb"), _scanned("doc://d", 0.05, shadow)])
    q = _q(namespaces=("kb",), literals=("herons",), audience_withheld=("cut",), top_k=2)

    await search.literal_scan(q, ch=ch)  # type: ignore[arg-type]

    assert "ranked" in ch.kinds()
    _sql, scanned, _ = ch.of("scan")
    assert shadow in scanned.values() and "kb" not in scanned.values()


# The columns a copy ranking returns: the key and the distance.
_RANKED = ("namespace", "source_uri", "chunk_idx", "doc_version", "distance")


class _Counted(_ShadowedScan):
    """`_ShadowedScan` whose copy ranking returns the columns a copy row gives alone
    (`_RANKED`), and whose reads of the chunks that select the held columns give a row of
    `cut`, the namespace the audience cut, as held."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        rows = await super().query_all(sql, params, **kw)
        if self.calls[-1][0] == "ranked":
            return [{column: r[column] for column in _RANKED} for r in rows]
        if "AS held" in sql:
            return [_with_held(r) for r in rows]
        return rows


def _with_held(row: dict[str, Any]) -> dict[str, Any]:
    """`row` with the columns a counted read selects: held, as the audience's, in `cut`."""
    held = int(row["namespace"] == "cut")
    return {**row, "held": held, "stale": 0, "aud_held": held}


async def test_a_counted_scan_of_a_complete_copy_reads_what_it_holds_from_the_chunk_rows(
    clock: ManualClock,
) -> None:
    """Fails when the scan of the copies that counts what it withholds takes the held
    columns from the copy rows, which carry none, ranks the copy rows without the rows it
    counts, or ranks no more rows than it serves, which the held rows could crowd out:
    it ranks twice the page under the scope without the term that leaves them out, reads
    the held columns from the chunk rows at the ranked keys, and counts the held row
    ranked ahead of its last hit alone."""
    _hold()
    _hold_copied("kb", "cut")
    ch = _Counted(
        scan=[
            _scanned("doc://s1", 0.05, "cut"),
            _scanned("doc://k1", 0.1, "kb"),
            _scanned("doc://k2", 0.3, "kb"),
            _scanned("doc://s2", 0.4, "cut"),
        ]
    )
    q = _q(namespaces=("kb",), audience_withheld=("cut",), top_k=2)

    with coverage_tally.collect() as tally:
        hits = await search._scan(q, ch)  # type: ignore[arg-type]

    assert [h.source_uri for h in hits] == ["doc://k1", "doc://k2"]
    assert ch.kinds() == ["ranked", "keyed"]
    ranked_sql, ranked, _ = ch.of("ranked")
    assert ranked["n"] == 2 * 2 + docs.CANDIDATE_SPARE_KEYS
    assert set(ranked["nss"]) == {"kb", "cut"}
    assert "aud_wh" not in ranked_sql and "AS held" not in ranked_sql
    keyed_sql, _keyed, _ = ch.of("keyed")
    assert "AS held" in keyed_sql and "AS aud_held" in keyed_sql
    assert "NOT has({aud_wh" not in keyed_sql
    assert tally.withheld == {"audience": {("cut", "doc://s1")}}


async def test_a_held_row_behind_the_page_a_shadow_merged_into_is_not_counted(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the scan of the copies counts a held row its copy ranking holds
    ahead of its own last row but that ranks behind the page's last hit once the readable
    shadow's chunks are merged in: only the held rows at or nearer than that hit count."""
    shadow = _shadow_readable(monkeypatch, "kb")
    _hold()
    _hold_copied("kb", "cut")
    ch = _Counted(
        scan=[
            _scanned("doc://k1", 0.1, "kb"),
            _scanned("doc://s0", 0.12, "cut"),
            _scanned("doc://d", 0.15, shadow),
            _scanned("doc://s1", 0.2, "cut"),
            _scanned("doc://k2", 0.3, "kb"),
        ]
    )
    q = _q(namespaces=("kb",), audience_withheld=("cut",), top_k=2)

    with coverage_tally.collect() as tally:
        hits = await search._scan(q, ch)  # type: ignore[arg-type]

    assert [(h.namespace, h.source_uri) for h in hits] == [("kb", "doc://k1"), (shadow, "doc://d")]
    assert sorted(ch.kinds()) == ["keyed", "ranked", "scan"]
    assert "AS held" in ch.of("scan")[0]
    assert tally.withheld == {"audience": {("cut", "doc://s0")}}


async def test_a_failed_copy_ranking_fails_the_scan_with_no_read_of_the_chunks_vectors(
    clock: ManualClock,
) -> None:
    """Fails when a failed statement of the scan's copy ranking is answered by a scan of
    the chunks' vectors: the copy is that read's one source of vectors, and the search
    fails with it, as it fails with a failed scan of the chunks."""
    _hold()
    _hold_copied("kb")

    class _FailedRanking(_CH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            rows = await super().query_all(sql, params, **kw)
            if self.calls[-1][0] == "ranked":
                raise RuntimeError("copy part unreadable")
            return rows

    ch = _FailedRanking(scan=[_scanned("doc://k", 0.3, "kb")])

    with pytest.raises(RuntimeError, match="unreadable"):
        await _search(_q(namespaces=("kb",), brute_force=True), ch)

    assert ch.kinds() == ["ranked"]


async def test_a_ready_copy_of_another_model_is_not_read(clock: ManualClock) -> None:
    """A copy's count is of the model it counted: a query of another one, as after an
    embedding rebuild until the copy is counted again, is ranked by the scan, which reads
    the copy's rows of the query's model."""
    _hold()
    _hold_copied("kb", model="m0")
    ch = _CH(scan=[_scanned("doc://k", 0.3, "kb")])

    hits, report = await _search(_q(namespaces=("kb",)), ch)

    assert ch.kinds() == SCANNED and [h.source_uri for h in hits] == ["doc://k"]
    assert report.vector_index_skipped() == [("kb", BELOW)]


@pytest.mark.parametrize(("default", "codes"), [("exact", False), ("codes_first", True)])
async def test_a_namespace_with_no_method_row_reads_its_copy_as_the_documents_default(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch, default: str, codes: bool
) -> None:
    """A namespace with no `method` row is ranked by the documents default, through its
    copy as through `loom.chunks`: at full precision under `exact`, codes first under
    `codes_first`, and named as it reads."""
    monkeypatch.setattr(live, "vector_method_default_documents", default)
    _hold()
    _hold_copied("kb")
    ch = _CH(clustered=[_candidate("doc://k", 0.1, namespace="kb")])

    _hits, report = await _search(_q(namespaces=("kb",)), ch)

    sql, _params, _ = ch.of("clustered")
    assert ("vector_search_use_quantized_codes = 1" in sql) is codes
    assert report.ranked == {"kb": default} and report.vector_index_skipped() == []


async def test_a_short_or_failed_copy_page_scans_and_says_failed(clock: ManualClock) -> None:
    """A full candidate list whose keys the chunks no longer hold is no page: the scan
    answers, the namespace is named skipped for `failed`, and its copy's candidate list is
    not read again for a while, each search meanwhile naming it skipped for `failed` too."""
    _hold()
    _hold_copied("kb")
    full = [_candidate(f"doc://{i:03d}", i / 1000, namespace="kb") for i in range(60)]
    ch = _CH(clustered=full, live=[("kb", "doc://k", 0, 1)], scan=[_scanned("doc://k", 0.3, "kb")])

    hits, report = await _search(_q(namespaces=("kb",)), ch)

    assert [h.source_uri for h in hits] == ["doc://k"]
    assert ch.kinds()[0] == "clustered" and ch.kinds()[-2:] == SCANNED
    assert report.vector_index_skipped() == [("kb", vi.SKIP_FAILED)]

    # Every scan while it is skipped ranks the copy's rows with no candidate list.
    ch = _CH(clustered=full, scan=[_scanned("doc://k", 0.3, "kb")])
    _hits, report = await _search(_q(namespaces=("kb",)), ch)
    assert ch.kinds() == SCANNED
    assert report.vector_index_skipped() == [("kb", vi.SKIP_FAILED)]

    _hold()
    _hold_copied("kc")
    ch = _CH(clustered_error=RuntimeError("timeout"), scan=[_scanned("doc://c", 0.3, "kc")])
    hits, report = await _search(_q(namespaces=("kc",)), ch)
    assert [h.source_uri for h in hits] == ["doc://c"]
    assert ch.kinds() == ["clustered", *SCANNED]
    assert report.vector_index_skipped() == [("kc", vi.SKIP_FAILED)]


async def test_an_hnsw_namespace_whose_graph_is_building_reads_its_copy(
    clock: ManualClock,
) -> None:
    """The scan that serves a graph still to build reads the copy once it is complete;
    the answer still says why the index was skipped."""
    _hold(_state(build=vi.BUILDING))
    _hold_copied("docs")
    ch = _CH(clustered=[_candidate("doc://a", 0.1)])

    hits, report = await _search(_q(), ch)

    assert [h.source_uri for h in hits] == ["doc://a"]
    assert ch.kinds() == ["clustered", "keyed"]
    assert report.ranked == {"docs": SCAN}
    assert report.vector_index_skipped() == [("docs", vi.SKIP_BUILDING)]


async def test_the_copy_read_carries_the_requests_label_term(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With 30 rows the reader may not see nearest the query and 20 it may, the copy's
    own statement leaves the 30 out, so a top-10 page is whole from the copy and holds
    none of them, and the answer names the namespace as it names one with nothing left
    out. With nothing to leave out the statement names no label column."""
    from server.core import label_scope

    unheld: dict[str, tuple[str, ...]] = {"kb": ("team:x",)}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld=dict(unheld))

    monkeypatch.setattr(label_scope, "_loader", loader)
    hidden = [
        {**_candidate(f"doc://h{i:02d}", i / 1000, namespace="kb"), "reach_removed": ["team:x"]}
        for i in range(30)
    ]
    shown = [
        {**_candidate(f"doc://s{i:02d}", 0.1 + i / 1000, namespace="kb"), "reach_removed": []}
        for i in range(20)
    ]

    class _Labelled(_CH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            if "FROM loom.chunk_ivf" in sql and "hasAny(reach_removed" in sql:
                self.calls.append(("clustered", sql, params, kw.get("settings")))
                return [r for r in self.clustered if not r["reach_removed"]][: params["c"]]
            return await super().query_all(sql, params, **kw)

    _hold()
    _hold_copied("kb")
    ch = _Labelled(clustered=hidden + shown)

    hits, report = await _search(_q(namespaces=("kb",)), ch)

    assert [h.source_uri for h in hits] == [f"doc://s{i:02d}" for i in range(10)]
    assert ch.kinds() == ["clustered", "keyed"]
    sql, _params, _ = ch.of("clustered")
    assert "hasAny(reach_removed" in sql
    assert report.ranked == {"kb": SCAN} and report.vector_index_skipped() == [("kb", BELOW)]

    unheld.clear()
    plain = _CH(clustered=shown)
    await _search(_q(namespaces=("kb",)), plain)
    sql, _params, _ = plain.of("clustered")
    assert "reach_removed" not in sql and "label_set_id" not in sql


async def test_a_readable_shadow_beside_a_copy_is_scanned_and_ranked_once(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace read through its copy beside its readable shadow: the copy's statement
    names no shadow, so the shadow's chunk comes from the scan of the shadow alone, once,
    and the target's from the copy. A copy statement that named the shadow would rank
    the chunk twice and serve fewer distinct chunks."""
    from server.core import label_scope

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={"kb~derived": (7,)})

    class _Shadowed(_CH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            if "FROM loom.chunk_ivf" in sql:
                # a copy row of every name the statement binds, as a stray shadow row would
                self.calls.append(("clustered", sql, params, kw.get("settings")))
                named = {v for v in params.values() if isinstance(v, str)} | set(params["nss"])
                return [r for r in self.clustered if r["namespace"] in named][: params["c"]]
            return await super().query_all(sql, params, **kw)

    monkeypatch.setattr(label_scope, "_loader", loader)
    _hold()
    _hold_copied("kb")
    ch = _Shadowed(
        clustered=[
            _candidate("doc://k", 0.1, namespace="kb"),
            _candidate("doc://d", 0.15, namespace="kb~derived"),
        ],
        scan=[_scanned("doc://d", 0.15, namespace="kb~derived")],
    )

    hits, report = await _search(_q(namespaces=("kb",)), ch)

    assert [(h.namespace, h.source_uri) for h in hits] == [
        ("kb", "doc://k"),
        ("kb~derived", "doc://d"),
    ]
    sql, params, _ = ch.of("clustered")
    assert "label_set_id" not in sql and "kb~derived" not in params.values()
    sql, params, _ = ch.of("scan")
    assert "kb~derived" in params.values() and "label_set_id IN" in sql
    assert report.ranked == {"kb": SCAN}


async def test_a_shadow_beside_a_copy_is_scanned_as_its_namespace_s_scan_reads(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The readable shadows of the namespaces read through their copy are scanned as each
    namespace's own scan reads, one statement per scan: beside an `exact` namespace at
    full precision, beside a `codes_first` one codes first. Read so whether the copy is
    complete or not, a shadow's chunks rank the same."""
    from server.core import label_scope

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {f"{t}~derived": (7,) for t in targets or ()}
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", loader)
    _hold()
    _hold_copied("ke", method="exact")
    _hold_copied("kc", method="codes_first")
    ch = _CH(
        clustered=[
            _candidate("doc://e", 0.1, namespace="ke"),
            _candidate("doc://c", 0.2, namespace="kc"),
        ],
        scan=[
            _scanned("doc://de", 0.15, namespace="ke~derived"),
            _scanned("doc://dc", 0.25, namespace="kc~derived"),
        ],
    )

    hits, _report = await _search(_q(namespaces=("ke", "kc")), ch)

    assert [h.source_uri for h in hits] == ["doc://e", "doc://de", "doc://c", "doc://dc"]
    scans = {
        shadow: sql
        for kind, sql, params, _ in ch.calls
        if kind == "scan"
        for shadow in params.values()
        if isinstance(shadow, str) and shadow.endswith("~derived")
    }
    assert scans.keys() == {"ke~derived", "kc~derived"}
    assert "vector_search_use_quantized_codes" not in scans["ke~derived"]
    assert "vector_search_use_quantized_codes = 1" in scans["kc~derived"]


async def test_a_namespace_with_a_withheld_source_is_scanned_not_read_in_its_copy(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keyed read alone leaves a withheld copy out, so the copy's shortlist would
    hold its rows: the scan ranks that namespace, named in no skip, as a namespace the
    scan serves never is, from the copy rows under the term that leaves the withheld
    copies out, and the one beside it with nothing withheld reads its copy."""
    from server.knowledge.app import copy_freshness

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(unread=frozenset({"kb"}))

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    _hold()
    _hold_copied("kb", "wiki")
    ch = _CH(
        clustered=[_candidate("doc://w", 0.2, namespace="wiki")],
        scan=[_scanned("doc://k", 0.3, "kb")],
    )

    hits, report = await _search(_q(namespaces=("kb", "wiki")), ch)

    assert [(h.namespace, h.source_uri) for h in hits] == [("wiki", "doc://w"), ("kb", "doc://k")]
    assert ch.of("clustered")[1]["nss"] == ["wiki"]
    sql, params, _ = ch.of("ranked")
    assert params["nss"] == ["kb"] and params["wh_unread"] == ["kb"]
    assert "namespace IN {wh_unread:Array(String)}" in sql
    assert report.ranked == {"kb": SCAN, "wiki": SCAN}
    assert report.vector_index_skipped() == [("kb", BELOW), ("wiki", BELOW)]


async def test_a_plan_reads_the_copies_models_only_where_it_may_read_a_ready_one(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audience cut reads no copy and a request for brute force reads none: neither
    plan reads what the copies' rows say of their vectors or routes a namespace to a copy,
    where the page's plan of a counted copy routes it there."""
    _hold()
    _hold_copied("kb")
    read: list[str] = []
    real = index_state.slot_vectors

    async def slot_vectors(spec: Any, org: str) -> Any:
        read.append(org)
        return await real(spec, org)

    monkeypatch.setattr(index_state, "slot_vectors", slot_vectors)
    q = _q(namespaces=("kb",))
    ch: Any = _CH()

    assert not (await vector_index_read.plan(q, ch, copies=False)).routed()
    brute = await vector_index_read.plan(_q(namespaces=("kb",), brute_force=True), ch)
    assert not brute.routed()
    assert read == []
    assert (await vector_index_read.plan(q, ch)).copied(exact=False) == ("kb",)
    assert read == [ORG]


async def test_the_copies_a_request_reads_whole_hold_at_most_the_scan_threshold(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of a whole copy runs under the clustered read's time limit, which holds
    for as many rows as that read's probes are cut to: a copy that counts more rows than
    the scan threshold is scanned, and so is each namespace, in the request's order,
    whose copy would take the copies read together past it. The scan ranks them as it
    did before their copies were complete, named in no skip."""
    monkeypatch.setattr(live, "vector_method_threshold_documents", 10_000)
    _hold()
    _hold_copied("edge", total=10_000)
    _hold_copied("big", total=10_001)
    _hold_copied("kb", total=6_000)
    _hold_copied("kc", total=5_000)
    _hold_copied("kd", total=4_000)
    ch: Any = _CH()

    edge = await vector_index_read.plan(_q(namespaces=("edge",)), ch)
    assert edge.copied(exact=False) == ("edge",)
    plan = await vector_index_read.plan(_q(namespaces=("big", "kb", "kc", "kd")), ch)
    assert (plan.copied(exact=False), plan.copied(exact=True)) == (("kb", "kd"), ())
    assert [leg.skipped for leg in plan.legs] == [BELOW] * 4
