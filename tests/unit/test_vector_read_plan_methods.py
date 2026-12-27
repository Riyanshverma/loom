"""The read plan of a document vector search over each namespace's method
(`server/knowledge/app/vector_index_read.py:plan`), against a stubbed `method_from`, and
against the method state's own rows where the plan reads a default or fails to read it.

A defect these fail on: a namespace ranked by another path than its method; one whose
`hnsw` is the class default alone named `building`, though no build begins for it; a
state read once per namespace, so that an unreadable one costs a read and a warning
each; a scan named `codes_first` while it sends no codes; a brute-force request that
keeps a namespace off the exact scan; a past-time or hidden read, or one whose filters
or label removals keep too few of a graph's rows, sent to the graph; removals weighed
by anything but a count of the chunk rows they leave, the graph's own unit; a share at
the cut sent to the scan, or an unread one sent to the graph; a failed count warned of
under another reason than the one it scans for; an unread removal summary that sends
every graph to its scan, that over-fetches every graph read, or under which the filter
count counts rows the caller cannot read; a status that depends on its reader's
removals; a filter count kept under a value that changes at every search; a graph read
past the candidate ceiling, one it cut that the answer does not name, one the removals
alone widen that the answer names, which tells the caller a row is hidden, or one it did
not cut logged as cut; a facet filter whose count names a parameter it does not bind, so
that every faceted search takes the scan; groups of graph legs other than those the
audience cut reserves pool slots for; a page too large for any graph read through one;
and coverage that does not name each namespace's path and skip.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.past_time import record_bound_ns
from server.core.read_envelope import Applied, VectorLeg
from server.core.vectors import patch_parts
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.methods import MethodState
from server.knowledge.app import copy_freshness, vector_index_read
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain.docset import DocSetFilter, FacetPredicate
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_index as repo
from server.settings import settings
from tests.unit._warm_graphs import every_graph_warm

ORG, MODEL, WIDTH = "acme", "m", 8
ROWS = 1000
SCAN = methods.class_scan("documents")
# The method state's own readers and the filter count, which the `world` fixture stubs.
_METHOD_FROM = methods.method_from
_SLOT_VALUES = index_state.slot_values
_FILTER_MATCHES = repo.filter_matches


def _method(configured: str, serving: str | None = None, phase: str = "ready") -> MethodState:
    return MethodState(
        "documents",
        "",
        configured=configured,  # type: ignore[arg-type]
        serving=serving or configured,  # type: ignore[arg-type]
        phase=phase,  # type: ignore[arg-type]
        source="override",
        reason=None if (serving or configured) == configured else "not_built",
    )


def _index(namespace: str, rows: int = ROWS) -> vi.IndexState:
    """A graph a search may read: `ready` for the newest reset, the model and the width,
    written twenty seconds ago, over `rows` index rows."""
    held = {"reset": 1, "model": MODEL, "width": WIDTH, "estimate": 100, "rows": rows}
    return vi.index_state(
        {
            "org": ORG,
            "namespace": namespace,
            "method": vi.HNSW,
            "method_age_ms": 3_600_000,
            "reset": 1,
            "reset_pending": 0,
            "build": vi.READY,
            "build_age_ms": 20_000,
            "build_detail": json.dumps(held),
        }
    )


class _World:
    """What the plan reads: each namespace's method, the graphs' states, the label scope,
    the count of the chunk rows the request's filters keep (`counted`) and the count of
    those its label removals leave (`label_counted`)."""

    def __init__(self) -> None:
        self.methods: dict[str, MethodState] = {}
        self.matches: dict[str, int | Exception] = {}
        self.unheld: dict[str, tuple[str, ...]] = {}
        self.readable: dict[str, int] = {}
        self.rows: dict[str, int] = {}
        self.counted: list[str] = []
        self.label_counted: list[str] = []
        self.state_reads = 0

    def on(self, namespace: str, method: MethodState) -> None:
        self.methods[namespace] = method


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    w = _World()
    every_graph_warm(monkeypatch)

    async def slot_values(spec: Any, org: str) -> dict[tuple[str, str], str]:
        w.state_reads += 1
        return {}

    def method_from(values: Any, ns: str, cls: str, scope: str = "") -> Any:
        return w.methods[ns]

    async def verified_states(spec: Any, org: str) -> index_state.Verified:
        graphs = {
            ns: _index(ns, w.rows.get(ns, ROWS))
            for ns, m in w.methods.items()
            if m.serving == "hnsw"
        }
        return index_state.Verified(graphs, 10**12, 10**12, time.monotonic())

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(sorted(targets)), unheld=w.unheld)

    async def filter_matches(org: str, namespace: str, *, filters: list[str], **_: Any) -> int:
        labelled = any("NOT hasAny(reach_removed" in term for term in filters)
        if labelled and len(filters) == 1:
            w.label_counted.append(namespace)
            return w.readable.get(namespace, ROWS)
        w.counted.append(namespace)
        found = w.matches.get(namespace, ROWS)
        if isinstance(found, Exception):
            raise found
        # Under the removals too, the filters keep the same share of the rows they leave.
        return found * w.readable.get(namespace, ROWS) // ROWS if labelled else found

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(methods, "method_from", method_from)
    monkeypatch.setattr(index_state, "verified_states", verified_states)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(repo, "filter_matches", filter_matches)
    vector_index_read.reset_skips()
    yield w
    vector_index_read.reset_skips()


def _q(*namespaces: str, **over: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespaces": namespaces,
        "embedding_model": MODEL,
        "query_vec": [0.5] * WIDTH,
        "top_k": 10,
    }
    return HybridSearchQuery(**{**base, **over})


async def _plan(q: HybridSearchQuery) -> vector_index_read.Plan:
    return await vector_index_read.plan(q, object())  # type: ignore[arg-type]


def _paths(plan: vector_index_read.Plan) -> Mapping[str, tuple[str, str | None]]:
    return {leg.namespace: (leg.method, leg.skipped) for leg in plan.legs}


async def test_each_namespace_takes_the_path_of_its_method(world: _World) -> None:
    world.on("e", _method("exact"))
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))

    plan = await _plan(_q("e", "c", "h"))

    assert _paths(plan) == {"e": ("exact", None), "c": ("codes_first", None), "h": ("hnsw", None)}
    assert plan.by_method() == {"exact": ("e",), "codes_first": ("c",)}
    (graph,) = plan.graph()
    assert (graph.count, graph.fallback, graph.rows) == (80, None, ROWS)
    assert world.state_reads == 1


async def test_an_unreadable_state_is_read_once_for_every_namespace(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Against the method state's own reader: a search over many namespaces reads the
    org's slots once, so a state that cannot be read costs one statement and one
    warning, and every namespace takes its scan with no reason."""
    reads: list[str] = []

    async def read_state(spec: Any, org: str) -> list[dict[str, Any]]:
        reads.append(org)
        raise TimeoutError("state")

    monkeypatch.setattr(methods, "method_from", _METHOD_FROM)
    monkeypatch.setattr(index_state, "slot_values", _SLOT_VALUES)
    monkeypatch.setattr(index_state, "read_state", read_state)
    monkeypatch.setattr("server.core.ch.get_client", object)
    index_state.reset_cache()
    names = [f"n{i}" for i in range(50)]

    with caplog.at_level(logging.WARNING, logger=index_state.__name__):
        plan = await _plan(_q(*names))

    assert reads == [ORG]
    warned = [r for r in caplog.records if r.getMessage().startswith("vector index state")]
    assert len(warned) == 1
    assert set(_paths(plan).values()) == {(SCAN, None)}


@pytest.mark.parametrize("off", ["switch", "patch_parts"])
async def test_a_scan_that_sends_no_codes_is_named_exact(
    world: _World, monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    """With the codes switched off for the deployment, or patch parts on the copy a scan
    ranks (`loom.chunk_ivf`), a `codes_first` namespace and a graph sent to its scan read
    full precision: each is named `exact`, the path `search._scan` then takes. A graph
    read is unchanged."""
    if off == "switch":
        monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    else:
        patch_parts.set_reading(2, copy_repo.COPY_TABLE)
    world.on("c", _method("codes_first"))
    world.on("b", _method("hnsw", SCAN, "building"))
    world.on("h", _method("hnsw"))

    try:
        plan = await _plan(_q("c", "b", "h"))
    finally:
        patch_parts.reset()

    assert _paths(plan) == {"c": ("exact", None), "b": ("exact", "building"), "h": ("hnsw", None)}
    assert plan.by_method() == {"exact": ("c", "b")}


async def test_brute_force_takes_the_exact_scan_everywhere(world: _World) -> None:
    for ns, method in (("e", "exact"), ("c", "codes_first"), ("h", "hnsw")):
        world.on(ns, _method(method))

    plan = await _plan(_q("e", "c", "h", brute_force=True))

    assert set(_paths(plan).values()) == {("exact", "requested")}


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"record_ns": record_bound_ns(datetime(2020, 1, 1, tzinfo=UTC))}, "version_resolved"),
        ({"include_hidden": True}, "filtered"),
    ],
)
async def test_a_request_no_graph_holds_takes_the_scan(
    world: _World, over: dict[str, Any], reason: str
) -> None:
    """A past-time read and a read of hidden chunks are named on the graph namespace,
    and nothing is counted."""
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))

    plan = await _plan(_q("c", "h", **over))

    assert _paths(plan) == {"c": ("codes_first", None), "h": (SCAN, reason)}
    assert world.counted == []


async def test_a_graph_that_does_not_serve_names_why(world: _World) -> None:
    world.on("h", _method("hnsw", SCAN, "building"))
    assert _paths(await _plan(_q("h"))) == {"h": (SCAN, "building")}


async def test_a_namespace_whose_hnsw_is_the_default_alone_is_scanned_below_the_minimum(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against the method state's rows: a namespace with no `method` row takes the
    documents default, `hnsw`, whose graph no build begins below the graph minimum, and
    is scanned with `below_min_size`; one the discovery found past the minimum and
    waiting for its back-fill is scanned with no reason; one whose row says `hnsw` and
    whose build has not begun is `building`."""
    assert settings.vector_method_default_documents == "hnsw"

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return index_state.SlotValues({("set", "method"): "hnsw"}, waiting={"past"})

    monkeypatch.setattr(methods, "method_from", _METHOD_FROM)
    monkeypatch.setattr(index_state, "slot_values", slot_values)

    plan = await _plan(_q("plain", "past", "set"))

    assert _paths(plan) == {
        "plain": (SCAN, vi.SKIP_BELOW_MIN),
        "past": (SCAN, None),
        "set": (SCAN, "building"),
    }


@pytest.mark.parametrize(("kept", "graph"), [(290, False), (300, True), (310, True)])
async def test_a_filter_share_under_the_cut_takes_the_scan(
    world: _World, kept: int, graph: bool
) -> None:
    """At 0.29 of the graph's rows the filters send the namespace to its scan, named
    `filtered`; at the cut and above the graph serves it, post-filtered."""
    world.on("h", _method("hnsw"))
    world.matches["h"] = kept

    plan = await _plan(_q("h", tags=["policy"]))

    leg = plan.leg("h")
    if graph:
        assert (leg.method, leg.skipped) == ("hnsw", None)
        assert (leg.count, leg.fallback, leg.share) == (800, "filtered", kept / ROWS)
    else:
        assert (leg.method, leg.skipped) == (SCAN, "filtered")
    assert world.counted == ["h"]


async def test_an_unread_share_takes_the_scan(world: _World) -> None:
    world.on("h", _method("hnsw"))
    world.matches["h"] = TimeoutError("count")

    plan = await _plan(_q("h", tags=["policy"]))

    assert _paths(plan) == {"h": (SCAN, "filtered")}


async def test_a_count_past_the_builds_rows_plans_a_share_of_one(world: _World) -> None:
    """The count reads every version under the filters: a namespace grown since its
    build counts more than the build's rows, which plans the keyed read on every row."""
    world.on("h", _method("hnsw"))
    world.matches["h"] = 2 * ROWS

    leg = (await _plan(_q("h", tags=["policy"]))).leg("h")

    assert (leg.method, leg.fallback, leg.share, leg.count) == ("hnsw", "filtered", 1.0, 800)


async def test_a_since_filter_count_is_kept_for_the_next_search(world: _World) -> None:
    """`since_seconds` binds a cutoff counted back from now, a new value at every search:
    the count is kept by the request's `since_seconds`, so the next search that sends the
    same filters counts nothing, and one that sends another window counts again."""
    world.on("h", _method("hnsw"))

    for _ in range(2):
        await _plan(_q("h", since_seconds=3600))
    assert world.counted == ["h"]
    await _plan(_q("h", since_seconds=60))
    assert world.counted == ["h", "h"]


@pytest.mark.parametrize(
    ("readable", "path"),
    [
        (200, (SCAN, "permission")),  # 0.2 of the rows left
        (500, ("hnsw", None)),  # 0.5 left: read through the graph, post-filtered
    ],
)
async def test_label_removals_that_leave_too_few_rows_take_the_scan(
    world: _World, readable: int, path: tuple[str, str | None]
) -> None:
    """The share of the chunk rows the removals leave is counted and held against the
    cut before any filter is counted: a namespace they send to its scan takes no filter
    count, and the filter count of a graph read runs under the removals too, so the read
    plans on the share both leave."""
    world.on("h", _method("hnsw"))
    world.unheld = {"h": ("acme/private",)}
    world.readable = {"h": readable}
    world.matches = {"h": 800}

    plan = await _plan(_q("h", tags=["policy"]))

    assert _paths(plan) == {"h": path}
    assert world.label_counted == ["h"]
    if path[0] == "hnsw":
        leg = plan.leg("h")
        assert (leg.fallback, leg.share, leg.count) == ("filtered", 0.4, 800)
        assert world.counted == ["h"]
    else:
        assert world.counted == []


async def test_removals_are_weighed_by_the_chunk_rows_they_hide(world: _World) -> None:
    """A removal is weighed in the graph's unit. A namespace of 1,000 documents of 20
    chunks each is 20,000 index rows: a removal on 900 of the documents hides 18,000 of
    them, and sends the namespace to its scan, though it hides 900 heads of 20,000. One
    that the namespace's memories carry and none of its chunks hides no index row: the
    graph is read at its usual candidates."""
    rows = 20_000
    world.rows = {"h": rows}
    world.on("h", _method("hnsw"))
    world.unheld = {"h": ("acme/private",)}

    world.readable = {"h": rows - 18_000}
    assert _paths(await _plan(_q("h"))) == {"h": (SCAN, "permission")}

    vector_index_read.reset_skips()  # the count is kept a minute
    world.readable = {"h": rows}
    leg = (await _plan(_q("h"))).leg("h")
    assert (leg.method, leg.fallback, leg.share, leg.count) == ("hnsw", "permission", 1.0, 80)
    assert world.label_counted == ["h", "h"]


@pytest.mark.parametrize(
    ("scope", "readable", "share", "count"),
    [
        (label_scope.LabelScope(targets=("h",), summary_unread=True), ROWS, 1.0, 80),
        (label_scope.LabelScope(targets=("h",), unheld={"h": ("acme/private",)}), ROWS, 1.0, 80),
        (label_scope.LabelScope(targets=("h",), unheld={"h": ("acme/private",)}), 990, 0.99, 800),
    ],
    ids=["summary_unread", "none_hidden", "some_hidden"],
)
async def test_removals_alone_over_fetch_only_for_the_rows_they_hide(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    scope: label_scope.LabelScope,
    readable: int,
    share: float,
    count: int,
) -> None:
    """Removals that were not read (a failed read, or more than `label_removals_max`)
    name no entry to count: the graph is read post-filtered at the candidates it asks
    for with no removal, every row planned as kept, and the label predicate on the keyed
    read decides each row; no namespace is sent to its scan for them, nor counted as
    rescoring more. So is a removal whose count leaves every row. One that hides some
    asks for `vector_filter_fetch_multiplier` times the candidates."""
    world.on("h", _method("hnsw"))
    world.readable = {"h": readable}

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "scope", scoped)

    leg = (await _plan(_q("h"))).leg("h")

    assert (leg.method, leg.skipped, leg.fallback) == ("hnsw", None, "permission")
    assert (leg.share, leg.count) == (share, count)
    assert world.counted == []
    assert world.label_counted == ([] if scope.summary_unread else ["h"])


async def test_the_removal_count_reads_the_namespace_s_own_rows_under_its_entries(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count runs under the label condition of the namespace alone: its own rows,
    no shadow, less those carrying an entry the request does not hold."""
    asked: list[tuple[list[str], dict[str, Any]]] = []

    async def filter_matches(
        org: str, namespace: str, *, filters: list[str], params: dict[str, Any], **_: Any
    ) -> int:
        asked.append((filters, params))
        return ROWS

    monkeypatch.setattr(repo, "filter_matches", filter_matches)
    world.on("h", _method("hnsw"))
    world.on("w", _method("hnsw"))
    world.unheld = {"h": ("acme/private#0:everyone",)}

    await _plan(_q("h", "w"))

    ((filters, params),) = asked
    assert filters == [
        "(((namespace = {kept_t0:String}) AND NOT hasAny(reach_removed, {kept_u0:Array(String)})))"
    ]
    assert params == {"kept_t0": "h", "kept_u0": ["acme/private#0:everyone"]}


async def test_under_unread_removals_the_filter_count_reads_only_readable_rows(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the removals unread there is no entry to count, and the filter count runs
    under the label predicate that leaves out every row carrying an entry the request
    does not hold: a hidden row that matches the filters never decides the path."""
    asked: list[list[str]] = []

    async def filter_matches(org: str, namespace: str, *, filters: list[str], **_: Any) -> int:
        asked.append(filters)
        return ROWS

    async def scoped(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("h",), summary_unread=True)

    monkeypatch.setattr(repo, "filter_matches", filter_matches)
    monkeypatch.setattr(label_scope, "scope", scoped)
    world.on("h", _method("hnsw"))

    leg = (await _plan(_q("h", tags=["policy"]))).leg("h")

    assert (leg.method, leg.fallback, leg.count) == ("hnsw", "filtered", 800)
    ((*_tags, readable),) = asked
    assert readable == "((namespace = {kept_t0:String}) AND empty(reach_removed))"


@pytest.mark.parametrize(
    ("unheld", "failed", "reason"),
    [
        ({"h": ("acme/private",)}, "label", "permission"),
        ({}, "filters", "filtered"),
    ],
)
async def test_a_failed_share_count_names_the_reason_it_scans_for(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unheld: dict[str, tuple[str, ...]],
    failed: str,
    reason: str,
) -> None:
    """A removal count that fails sends the namespace to its scan as `permission`, and a
    filter count as `filtered`; the warning names the namespace and which."""

    async def filter_matches(org: str, namespace: str, *, filters: list[str], **_: Any) -> int:
        labelled_only = len(filters) == 1 and "reach_removed" in filters[0]
        if (failed == "label") == labelled_only:
            raise TimeoutError("count")
        return ROWS

    monkeypatch.setattr(repo, "filter_matches", filter_matches)
    world.on("h", _method("hnsw"))
    world.unheld = unheld

    with caplog.at_level(logging.WARNING, logger=vector_index_read.__name__):
        plan = await _plan(_q("h", tags=["policy"]))

    assert _paths(plan) == {"h": (SCAN, reason)}
    (warned,) = [r.getMessage() for r in caplog.records if "share count failed" in r.getMessage()]
    assert f"namespace h; scanned as {reason}:" in warned


async def test_the_status_plans_without_its_readers_removals(world: _World) -> None:
    """Removals the reader does not hold send that reader's search to the scan, and leave
    the index status, which says what the namespace serves whoever asks, serving."""
    world.on("h", _method("hnsw"))
    world.unheld = {"h": ("acme/private",)}
    world.readable = {"h": 200}

    assert _paths(await _plan(_q("h"))) == {"h": (SCAN, "permission")}
    unheld = await vector_index_read.plan(_q("h"), object(), removals=False)  # type: ignore[arg-type]
    assert (unheld.leg("h").method, unheld.leg("h").fallback) == ("hnsw", None)
    skip = await vector_index_read.default_search_skip(
        ORG,
        "h",
        model=MODEL,
        width=WIDTH,
        ch=object(),  # type: ignore[arg-type]
    )
    assert skip == ""
    assert world.label_counted == ["h"]


async def test_with_nothing_unheld_the_plan_is_unchanged(world: _World) -> None:
    world.on("h", _method("hnsw"))
    world.readable = {"h": 100}  # a count no removal the request lacks asks for

    leg = (await _plan(_q("h"))).leg("h")

    assert (leg.method, leg.fallback, leg.count, leg.share) == ("hnsw", None, 80, 1.0)
    assert world.label_counted == []


async def test_a_filtered_read_past_the_ceiling_is_cut(world: _World) -> None:
    """top_k 30 at a rescore multiplier of 8 is 240 candidates; the over-fetch of 10 asks
    for 2,400, which the ceiling cuts to 1,000, and the answer's `applied` names the cut
    once for both namespaces."""
    assert settings.vector_hnsw_rescore_multiplier == 8.0
    assert settings.vector_filter_fetch_multiplier == 10.0
    world.on("h", _method("hnsw"))
    world.on("w", _method("hnsw"))
    world.matches = {"h": 500, "w": 500}

    plan = await _plan(_q("h", "w", tags=["policy"], top_k=30))

    assert {leg.count for leg in plan.graph()} == {1000}
    assert {leg.fallback for leg in plan.graph()} == {"filtered"}
    with vector_index_read.reporting() as report:
        vector_index_read.record(plan)
    assert report.applied() == [
        Applied(
            field="candidates",
            requested=2400,
            served=1000,
            setting="vector_index_candidate_ceiling",
        )
    ]


@pytest.mark.parametrize(("ceiling", "cut"), [(800, False), (700, True)])
async def test_only_a_read_the_ceiling_cuts_is_logged_as_cut(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ceiling: int,
    cut: bool,
) -> None:
    """At top_k 10 a filtered read wants 800 candidates: a ceiling of exactly 800 cuts
    nothing and logs no cut; one of 700 cuts the read and says so at debug."""
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", ceiling)
    world.on("h", _method("hnsw"))
    world.matches = {"h": 500}

    with caplog.at_level(logging.DEBUG, logger=vector_index_read.__name__):
        leg = (await _plan(_q("h", tags=["policy"]))).leg("h")

    assert leg.count == min(800, ceiling)
    assert leg.capped == ((800, 700) if cut else None)
    cuts = [r for r in caplog.records if "to the ceiling of" in r.getMessage()]
    assert len(cuts) == cut


async def test_a_read_the_removals_alone_widen_names_no_cap(world: _World) -> None:
    """At top_k 30 a read under removals that hide some rows wants 2,400 candidates and
    asks for the ceiling's 1,000, as a filtered read does. Only the filtered read names
    the cap: under removals alone the entry would tell the caller that a row of the
    namespace is hidden from it."""
    world.on("h", _method("hnsw"))
    world.unheld = {"h": ("acme/private",)}
    world.readable = {"h": 990}

    alone = (await _plan(_q("h", top_k=30))).leg("h")
    filtered = (await _plan(_q("h", top_k=30, tags=["policy"]))).leg("h")

    assert (alone.count, alone.fallback, alone.capped) == (1000, "permission", None)
    assert (filtered.count, filtered.fallback, filtered.capped) == (
        1000,
        "filtered",
        (2400, 1000),
    )
    with vector_index_read.reporting() as report:
        vector_index_read.record(vector_index_read.Plan((alone,)))
    assert report.applied() == []


class _Bound:
    """Answers the filter count as ClickHouse does: a statement that names a parameter
    it was not sent is refused; any other counts `kept` rows."""

    def __init__(self, kept: int) -> None:
        self.kept = kept
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        if unset := set(re.findall(r"\{(\w+):", sql)) - set(params):
            raise RuntimeError(f"substitution {sorted(unset)} is not set")
        self.sent.append((sql, params))
        return [{"n": self.kept}]


async def test_a_facet_filter_is_counted_and_a_share_over_the_cut_reads_the_graph(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A facet term reads the facet rows of the statement's `nss`, which the count binds
    to the namespace: a facet filter that keeps half the rows reads the graph,
    post-filtered, rather than sending every faceted search to the scan."""
    monkeypatch.setattr(repo, "filter_matches", _FILTER_MATCHES)
    world.on("h", _method("hnsw"))
    ch = _Bound(kept=ROWS // 2)
    q = _q("h", docset=DocSetFilter(facets=(FacetPredicate("team", ("search",)),)))

    leg = (await vector_index_read.plan(q, ch)).leg("h")  # type: ignore[arg-type]

    assert (leg.method, leg.skipped, leg.fallback, leg.share) == ("hnsw", None, "filtered", 0.5)
    ((sql, params),) = ch.sent
    assert "namespace IN {nss:Array(String)}" in sql and params["nss"] == ["h"]


async def test_the_plan_forms_the_groups_the_pool_reserves_for(world: _World) -> None:
    """The audience cut reserves pool slots for the groups of graph legs its plan can
    form (`page_reads`): with no filter, the group nothing filters and one for each kind
    of removal, hiding no row and hiding some; a request's filters put every leg in
    one."""
    names = ("plain", "none_hidden", "some_hidden")
    for ns in names:
        world.on(ns, _method("hnsw"))
    world.unheld = {"none_hidden": ("acme/private",), "some_hidden": ("acme/private",)}
    world.readable = {"some_hidden": 990}

    unfiltered = await _plan(_q(*names))
    filtered = await _plan(_q(*names, tags=["policy"]))

    assert len(unfiltered.graph_groups()) == 1 + vector_index_read._REMOVAL_GROUPS
    assert [len(group) for group in filtered.graph_groups()] == [len(names)]


async def test_a_page_past_the_ceiling_takes_the_scan(world: _World) -> None:
    world.on("h", _method("hnsw"))
    assert _paths(await _plan(_q("h", top_k=200))) == {"h": (SCAN, "page_size")}


async def test_coverage_names_each_namespace_s_path_and_skip(world: _World) -> None:
    """Under a tag filter a `codes_first` namespace is scanned with no skip, a graph that
    keeps 0.31 of its rows is read through it, and one that keeps 0.29 is scanned,
    named `filtered`. Coverage names each one's path and skip."""
    world.on("c", _method("codes_first"))
    world.on("h", _method("hnsw"))
    world.on("w", _method("hnsw"))
    world.matches = {"h": 310, "w": 290}

    plan = await _plan(_q("c", "h", "w", tags=["policy"]))

    with vector_index_read.reporting() as report:
        vector_index_read.record(plan)
    assert report.vector_legs() == [
        VectorLeg(namespace="c", method="codes_first"),
        VectorLeg(namespace="h", method="hnsw"),
        VectorLeg(namespace="w", method=SCAN, skipped="filtered"),
    ]
    assert report.vector_methods() == sorted({vi.BRUTE_FORCE, "hnsw"})
