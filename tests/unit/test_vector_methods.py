"""The method of a vector class's scope as a reader resolves it from the state rows
(server/core/vectors/index/methods.py).

A defect these fail on: a renamed slot of the namespace-wide documents or memory scope,
which an older build would no longer read; a method this build does not serve, or a
value it does not know, served as itself instead of as the class's scan; a stored
`brute_force` or a cleared override read as anything but the scan and the class default;
`codes_first` sent to a table without a Quantized codec; a graph served before its build
is ready, or the scan served while a build keeps the graph it replaces serving; a move
to a scan or to clusters served before its check passed, by a graph its row keeps no
figures of, or a move checked for a scope no build checks; a build
the release before failed for the index cache read as failed rather than held; an unreadable state that serves anything but the scan; a scope that ignores the
namespace-wide row; a class default setting that admits a method the build cannot serve,
or one read once and kept; and a migration constant that names no file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import get_args

import pytest

from server.core.vectors import codes_state
from server.core.vectors.index import classes, methods, state
from server.core.vectors.index import domain as vi
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX, state_spec
from server.settings import Settings, settings

ROOT = Path(__file__).resolve().parents[2]
ORG, NS = "acme", "docs"
# The setting that holds each class's default.
DEFAULTS = {
    "documents": "vector_method_default_documents",
    "memory": "vector_method_default_memory",
    "code": "vector_method_default_code",
    "conversations": "vector_method_default_conversations",
    "entities": "vector_method_default_entities",
    "tracker": "vector_method_default_tracker",
    "other": "vector_method_default_other",
}


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """The org's state as `slot_values` answers it, by (namespace, slot). No probe yet:
    the codecs of `CODED_TABLES`."""
    held: dict[tuple[str, str], str] = {}

    async def slot_values(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        assert org == ORG
        return state.SlotValues(held)

    monkeypatch.setattr(state, "slot_values", slot_values)
    return held


@pytest.fixture(autouse=True)
def _fresh_codes() -> object:
    codes_state.reset()
    yield
    codes_state.reset()


async def _method(cls: classes.VectorClass = "documents", scope: str = "") -> methods.MethodState:
    return await methods.method_for(ORG, NS, cls, scope, spec=state_spec(cls))


def test_the_namespace_wide_scope_of_every_class_keeps_the_bare_names() -> None:
    """Each class's slots are rows of its own state table, so no two share a name."""
    assert methods.slot("method", "documents") == "method"
    assert methods.slot("build", "memory") == "build"
    assert methods.slot("reset", "documents") == vi.RESET
    assert methods.slot("purge_due", "memory") == vi.PURGE_DUE
    assert methods.slot("method", "code") == "method"
    assert methods.slot("build", "conversations") == "build"


def test_the_org_level_rows_keep_the_class_names() -> None:
    assert methods.slot("discovery", "documents") == methods.DISCOVERY_SLOT == vi.DISCOVERY
    assert methods.slot("upgrade", "documents") == methods.UPGRADE_SLOT == "upgrade/documents"


def test_other_scopes_are_qualified() -> None:
    assert methods.slot("method", "code", "repo@main") == "method/code/repo@main"
    assert methods.slot("method", "conversations", "agent:helper") == (
        "method/conversations/agent:helper"
    )
    assert methods.slot("build", "memory", "private") == "build/memory/private"
    assert methods.slot("method", "documents", "feature/x") == "method/documents/feature/x"
    assert methods.slot("table", "documents") == "table/documents"
    assert methods.slot("copy", "memory", "private") == "copy/memory"


async def test_no_row_reads_the_class_default(rows: dict[tuple[str, str], str]) -> None:
    documents = await _method("documents")
    assert (documents.configured, documents.source) == ("hnsw", "default")
    assert (documents.serving, documents.phase, documents.reason) == (
        "codes_first",
        "below_minimum",
        "below_min_size",
    )
    memory = await _method("memory")
    assert (memory.configured, memory.serving, memory.phase, memory.reason) == (
        "codes_first",
        "codes_first",
        "ready",
        None,
    )
    assert (memory.source, memory.table, memory.generation, memory.band, memory.fallback) == (
        "default",
        None,
        0,
        0,
        "exact",
    )


async def test_brute_force_reads_as_the_scan(rows: dict[tuple[str, str], str]) -> None:
    """A coded scanned column (the documents' copy) scans its codes first; a plain one scans
    exactly."""
    rows[(NS, "method")] = vi.BRUTE_FORCE
    coded = await _method("documents")
    assert (coded.configured, coded.serving, coded.source, coded.reason) == (
        "codes_first",
        "codes_first",
        "override",
        None,
    )
    codes_state.set_coded(set())
    plain = await _method("documents")
    assert (plain.configured, plain.serving, plain.reason) == ("exact", "exact", None)


async def test_codes_first_on_a_table_without_a_codec_reads_exactly(
    rows: dict[tuple[str, str], str],
) -> None:
    codes_state.set_coded({"loom.memory_embeddings.embedding"})
    assert (await _method("memory")).serving == "codes_first"
    codes_state.set_coded(set())
    plain = await _method("memory")
    assert (plain.configured, plain.serving, plain.reason) == ("exact", "exact", None)


async def test_ivf_serves_documents_at_its_generation(rows: dict[tuple[str, str], str]) -> None:
    """`ivf` always serves documents: as one cluster with no generation, through its
    clusters once a generation row names one. Its phase is its build row's."""
    rows[(NS, "method")] = "ivf"
    found = await _method("documents")
    assert (found.configured, found.serving, found.phase, found.generation) == (
        "ivf",
        "ivf",
        "queued",
        0,
    )
    assert (found.source, found.reason, found.table) == ("override", None, None)
    rows[(NS, "build")] = "clustering"
    rows[(NS, "generation")] = "4"
    found = await _method("documents")
    assert (found.serving, found.phase, found.generation) == ("ivf", "clustering", 4)
    rows[(NS, "build")] = "ready"
    rows[(NS, "generation")] = "not-a-number"
    found = await _method("documents")
    assert (found.phase, found.generation) == ("ready", 0)


async def test_a_method_another_class_does_not_serve_reads_as_the_scan(
    rows: dict[tuple[str, str], str],
) -> None:
    rows[(NS, "method")] = "ivf"
    code = await _method("code")
    assert (code.configured, code.serving, code.reason) == (
        "ivf",
        "codes_first",
        "method_not_served",
    )


async def test_an_unknown_value_is_the_scan(rows: dict[tuple[str, str], str]) -> None:
    rows[(NS, "method")] = "graph9"
    found = await _method("documents")
    assert (found.configured, found.serving, found.source, found.reason) == (
        "codes_first",
        "codes_first",
        "override",
        "unknown_method",
    )


async def test_hnsw_serves_only_when_built(rows: dict[tuple[str, str], str]) -> None:
    rows[(NS, "method")] = vi.HNSW
    rows[(NS, "build")] = vi.READY
    ready = await _method("documents")
    assert (ready.serving, ready.phase, ready.reason, ready.table) == (
        "hnsw",
        "ready",
        None,
        "loom.chunk_vectors",
    )
    rows[(NS, "build")] = vi.BUILDING
    building = await _method("documents")
    assert (building.serving, building.phase, building.reason, building.table) == (
        "codes_first",
        "building",
        "building",
        None,
    )
    rows[(NS, "build")] = vi.FAILED
    failed = await _method("documents")
    assert (failed.phase, failed.reason) == ("failed", "failed")
    for not_built in (vi.OFF, "verifying"):
        rows[(NS, "build")] = not_built
        queued = await _method("documents")
        assert (queued.phase, queued.reason) == ("queued", "not_built")
    del rows[(NS, "build")]
    missing = await _method("documents")
    assert (missing.serving, missing.phase, missing.reason) == (
        "codes_first",
        "queued",
        "not_built",
    )


@pytest.mark.parametrize(
    ("reason", "phase"),
    [(vi.CACHE_TOO_SMALL, "held"), (vi.RECALL_CHECK_FAILED, "failed"), (None, "failed")],
)
@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
async def test_a_build_the_release_before_failed_for_the_cache_reads_as_held(
    monkeypatch: pytest.MonkeyPatch, store: str, reason: str | None, phase: str
) -> None:
    """A `failed` build row that a build of the release before this one wrote for the
    index cache is a held graph still to build, whether the cached state read its
    detail (ClickHouse) or the reason alone (Postgres); one that failed for another
    reason stays failed."""
    build = {"namespace": NS, "slot": vi.BUILD, "value": vi.FAILED}
    if store == "postgres":
        build["reason"] = reason
    elif reason:
        build["detail"] = json.dumps({"reason": reason})
    read = state._State(
        [{"namespace": NS, "slot": vi.METHOD, "value": vi.HNSW}, build], frozenset({NS}), 0
    )

    async def slot_values(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        return read.values

    monkeypatch.setattr(state, "slot_values", slot_values)
    found = await _method("documents")
    assert (found.serving, found.phase) == ("codes_first", phase)
    assert found.reason == ("not_built" if phase == "held" else "failed")


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
@pytest.mark.parametrize("value", [vi.BUILDING, vi.HELD, vi.FAILED])
def test_a_build_that_keeps_its_graph_serving_serves_hnsw(store: str, value: str) -> None:
    """A worn index built again keeps its graph serving until the build moves its own
    parts in: the scope serves `hnsw` with the build's phase and no reason, whether the
    cached state read the row's detail (ClickHouse) or the flag Postgres's read selects.
    A build whose searches scan meanwhile serves the scan."""
    detail = {vi.SERVING: vi.HNSW, vi.GRAPH: {"rows": 10, vi.GRAPH_BYTES: 10}}
    serving = {"namespace": NS, "slot": vi.BUILD, "value": value}
    scanning = {"namespace": "other", "slot": vi.BUILD, "value": value}
    if store == "postgres":
        serving |= {"reason": None, "keeps_old_graph": True}
        scanning |= {"reason": None, "keeps_old_graph": False}
    else:
        serving["detail"] = json.dumps(detail)
        scanning["detail"] = json.dumps({**detail, vi.SERVING: vi.BRUTE_FORCE})
    method = {"slot": vi.METHOD, "value": vi.HNSW}
    rows = [{"namespace": NS, **method}, {"namespace": "other", **method}, serving, scanning]
    read = state._State(rows, frozenset({NS, "other"}), 0)
    assert read.values.serving_graphs == {(NS, vi.BUILD)}

    found = methods.method_from(read.values, NS, "documents")
    assert (found.serving, found.phase, found.reason, found.table) == (
        "hnsw",
        value,
        None,
        "loom.chunk_vectors",
    )
    other = methods.method_from(read.values, "other", "documents")
    assert (other.serving, other.phase, other.table) == ("codes_first", value, None)


def test_only_a_build_row_is_read_for_the_graph_it_keeps_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cached state is built on a request's path: a row of any other slot, a purge
    row that lists ids or a method row, is not parsed for the graph a build keeps
    serving, even with a detail that would say so."""
    detail = json.dumps({vi.SERVING: vi.HNSW, vi.GRAPH: {"rows": 10}})
    rows = [
        {"namespace": NS, "slot": slot, "value": "x", "detail": detail}
        for slot in (vi.METHOD, vi.PURGE, vi.RESET, "build/code/repo")
    ]
    parsed: list[str] = []
    loads = json.loads
    monkeypatch.setattr(vi.json, "loads", lambda text: parsed.append(text) or loads(text))

    read = state._State(rows, frozenset({NS}), 0)

    assert read.values.serving_graphs == frozenset() and parsed == []


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
def test_a_method_row_the_upgrade_wrote_reads_source_upgrade(store: str) -> None:
    """Whether the cached state read the row's detail (ClickHouse) or the flag Postgres's
    read selects. Any other writer's row is an override, a scope without a row of its own
    takes the source of the namespace row, and the word in another slot's detail names
    nothing."""
    kept = {"namespace": NS, "slot": vi.METHOD, "value": vi.CODES_FIRST}
    admin = {"namespace": "other", "slot": vi.METHOD, "value": vi.CODES_FIRST}
    build = {"namespace": NS, "slot": "build/documents/feature/x", "value": vi.QUEUED}
    if store == "postgres":
        kept |= {"reason": None, "by_upgrade": True}
        admin |= {"reason": None, "by_upgrade": False}
        build |= {"reason": None, "by_upgrade": False}
    else:
        kept["detail"] = json.dumps({vi.SOURCE: vi.UPGRADE})
        admin["detail"] = "{}"
        build["detail"] = json.dumps({vi.SOURCE: vi.UPGRADE})
    read = state._State([kept, admin, build], frozenset({NS, "other"}), 0)
    assert read.values.by_upgrade == {(NS, vi.METHOD)}

    found = methods.method_from(read.values, NS, "documents")
    assert (found.configured, found.serving, found.phase, found.source, found.reason) == (
        "codes_first",
        "codes_first",
        "ready",
        "upgrade",
        None,
    )
    assert methods.method_from(read.values, NS, "documents", "feature/x").source == "upgrade"
    assert methods.method_from(read.values, "other", "documents").source == "override"
    assert methods.method_from(read.values, "new", "documents").source == "default"


def _asking(ns: str, build: str = vi.QUEUED, *, method: str = "") -> list[dict[str, str]]:
    """A namespace's state rows, as the cached state reads them from ClickHouse: a reset
    and a `build` row of a graph's build, with `method` its method row's value."""
    out = [
        {"namespace": ns, "slot": vi.RESET, "value": "", "detail": "{}"},
        {"namespace": ns, "slot": vi.BUILD, "value": build, "detail": '{"method": "hnsw"}'},
    ]
    if method:
        out.append({"namespace": ns, "slot": vi.METHOD, "value": method, "detail": "{}"})
    return out


def test_a_graph_of_the_class_default_serves_once_it_is_asked_for() -> None:
    """A namespace that follows the documents default, `hnsw`, scans below the graph
    minimum, and past it while the discovery's row lists it waiting for its back-fill or
    for room in the memory budget; once a reset and a graph's build ask for its graph
    (`vi.asks_graph`), its build row gives its phase as an override's does. A cleared
    override reads the same."""
    discovery = {
        "namespace": "",
        "slot": vi.DISCOVERY,
        "value": "done",
        "detail": json.dumps({vi.WAITING: ["past"], vi.OVER_BUDGET: ["over"]}),
    }
    rows = [discovery, *_asking("queued"), *_asking("ready", vi.READY, method=vi.DEFAULT)]
    values = state.SlotValues.of_rows(rows)
    assert (values.waiting, values.over_budget) == ({"past"}, {"over"})
    assert values.graphs == {"queued", "ready"}
    found = {
        ns: methods.method_from(values, ns, "documents")
        for ns in ("new", "past", "over", "queued", "ready")
    }
    assert {ns: (m.serving, m.phase, m.reason) for ns, m in found.items()} == {
        "new": ("codes_first", "below_minimum", "below_min_size"),
        "past": ("codes_first", "queued", "backfill_pending"),
        "over": ("codes_first", "queued", "over_budget"),
        "queued": ("codes_first", "queued", "not_built"),
        "ready": ("hnsw", "ready", None),
    }
    assert {m.source for m in found.values()} == {"default"}
    assert {ns: found[ns].graph_skip() for ns in ("new", "past", "over", "queued")} == {
        "new": vi.SKIP_BELOW_MIN,
        "past": None,
        "over": None,
        "queued": vi.SKIP_BUILDING,
    }


@pytest.mark.parametrize(
    "ns", ["acl-" + "0" * 24, "crs-" + "0" * 24, "docs~derived"], ids=["mirror", "store", "shadow"]
)
async def test_a_reserved_namespace_reads_no_graph_minimum(
    monkeypatch: pytest.MonkeyPatch, ns: str
) -> None:
    """A mirror, a code store or a derived shadow that follows the documents default,
    `hnsw`, gets no graph from the discovery whatever its size: it reads
    `default_not_built`, which promises no build and which no search names, the
    discovery's row listing it or not, and a clear of the default queues nothing."""
    discovery = {
        "namespace": "",
        "slot": vi.DISCOVERY,
        "value": "done",
        "detail": json.dumps({vi.WAITING: [ns], vi.OVER_BUDGET: []}),
    }
    for rows in ([], [discovery]):
        values = state.SlotValues.of_rows(rows)
        found = methods.method_from(values, ns, "documents")
        assert (found.serving, found.phase, found.reason, found.source) == (
            "codes_first",
            "queued",
            "default_not_built",
            "default",
        )
        assert found.graph_skip() is None

    async def fresh(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        return state.SlotValues()

    monkeypatch.setattr(state, "fresh_slot_values", fresh)
    change = await methods.plan(ORG, ns, "documents", "", "hnsw", clear=True, spec=DOCUMENT_INDEX)
    assert change.unbuilt_default and not change.asks_default_graph
    assert (change.builds, change.asks_index, change.default_graph_gated) == (False,) * 3


def test_a_build_row_with_no_reset_asks_for_no_graph_of_the_class_default() -> None:
    """A graph's build row with no reset beside it, as a pass that wrote it behind an
    erasure of the namespace's state leaves it, or a build row of another method's
    build, asks for nothing: the namespace reads below the minimum."""
    leftover = [r for r in _asking("left") if r["slot"] == vi.BUILD]
    other = [
        {"namespace": "ivf", "slot": vi.RESET, "value": "", "detail": "{}"},
        {"namespace": "ivf", "slot": vi.BUILD, "value": vi.READY, "detail": "{}"},
    ]
    values = state.SlotValues.of_rows([*leftover, *other])
    assert values.graphs == frozenset()
    for ns in ("left", "ivf"):
        assert methods.method_from(values, ns, "documents").reason == "below_min_size", ns


def test_only_the_documents_namespace_scope_builds_its_class_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scope of another class, or a documents scope of its own, whose class default is
    `hnsw` has no build the default begins: it reads `default_not_built`, which no search
    names, whatever the namespace's graph."""
    monkeypatch.setattr(settings, "vector_method_default_memory", "hnsw")
    values = state.SlotValues.of_rows(_asking(NS, vi.READY))
    for cls, scope in (("memory", ""), ("memory", "private"), ("documents", "feature/x")):
        found = methods.method_from(values, NS, cls, scope)
        assert (found.serving, found.phase, found.reason) == (
            methods.class_scan(cls),
            "queued",
            "default_not_built",
        ), (cls, scope)
        assert found.graph_skip() is None
    assert methods.builds_default("documents", "", "hnsw")
    assert not methods.builds_default("documents", "", "ivf")
    assert not methods.builds_default("documents", "feature/x", "hnsw")
    assert not methods.builds_default("memory", "", "hnsw")


@pytest.mark.parametrize(
    ("cls", "scope"),
    [("memory", "private"), ("memory", "shared"), ("conversations", "agent:helper")],
)
def test_a_scope_of_the_class_default_reads_the_graph_its_namespace_build_fills(
    monkeypatch: pytest.MonkeyPatch, cls: classes.VectorClass, scope: str
) -> None:
    """A memory scope, or a conversation's agent scope, whose own row clears its override
    while the class default is `hnsw` reads the graph the namespace-wide `hnsw` row asks
    for, whose one build fills its partition: it serves once that build is ready and
    scans while it builds. With no namespace-wide `hnsw` row no build fills it."""
    monkeypatch.setattr(settings, f"vector_method_default_{cls}", "hnsw")

    def found(method: str, build: str) -> methods.MethodState:
        rows = {
            (NS, methods.slot("method", cls)): method,
            (NS, methods.slot("method", cls, scope)): vi.DEFAULT,
            (NS, methods.slot("build", cls)): build,
        }
        return methods.method_from(state.SlotValues(rows), NS, cls, scope)

    ready = found(vi.HNSW, vi.READY)
    assert (ready.configured, ready.serving, ready.phase, ready.source, ready.reason) == (
        "hnsw",
        "hnsw",
        "ready",
        "default",
        None,
    )
    building = found(vi.HNSW, vi.BUILDING)
    assert (building.serving, building.phase, building.reason) == (
        methods.class_scan(cls),
        "building",
        "building",
    )
    unbuilt = found(vi.DEFAULT, vi.READY)
    assert (unbuilt.serving, unbuilt.reason) == (methods.class_scan(cls), "default_not_built")


@pytest.mark.parametrize(("wide", "follows"), [(vi.HNSW, True), (vi.DEFAULT, False)])
async def test_a_cleared_scope_override_follows_the_graph_its_namespace_build_fills(
    monkeypatch: pytest.MonkeyPatch, wide: str, follows: bool
) -> None:
    """Clearing a memory scope's `exact` override while the class default and the
    namespace-wide row are `hnsw` queues no build, since the namespace's one build fills
    the scope's partition, and leaves the scope on that graph rather than on its scan
    (`unbuilt_default`), so its dry run prices the graph. With no namespace-wide `hnsw`
    row the scope stays on its scan. Either way only the `method` row is written."""
    monkeypatch.setattr(settings, "vector_method_default_memory", "hnsw")

    async def fresh(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        return state.SlotValues(
            {
                (NS, methods.slot("method", "memory")): wide,
                (NS, methods.slot("method", "memory", "private")): "exact",
            }
        )

    monkeypatch.setattr(state, "fresh_slot_values", fresh)
    change = await methods.plan(ORG, NS, "memory", "private", "hnsw", clear=True, spec=MEMORY_INDEX)
    assert (change.namespace_graph, change.unbuilt_default) == (follows, not follows)
    assert (change.builds, change.asks_index, change.writes_method) == (False, False, True)


@pytest.mark.parametrize(
    ("cls", "scope", "default", "builds", "asks"),
    [
        ("documents", "", "hnsw", True, True),
        ("documents", "feature/x", "hnsw", False, False),
        ("documents", "", "ivf", True, False),
        ("memory", "", "hnsw", False, False),
    ],
)
async def test_a_cleared_override_queues_only_a_built_class_default(
    monkeypatch: pytest.MonkeyPatch,
    cls: classes.VectorClass,
    scope: str,
    default: str,
    builds: bool,
    asks: bool,
) -> None:
    """Clearing an `exact` override queues the class default's graph, and asks for its
    index, only where a build reads that default (`methods.builds_default`), whatever the
    namespace's size. A clear to the documents default `ivf` queues the checked move a
    set of it queues, which asks for no clusters: no build reads the word `default` as
    clusters. Elsewhere it writes the word `default` alone, and the scope stays on its
    class's scan."""
    monkeypatch.setattr(settings, DEFAULTS[cls], default)

    async def fresh(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        return state.SlotValues({(NS, methods.slot("method", cls, scope)): "exact"})

    monkeypatch.setattr(state, "fresh_slot_values", fresh)
    change = await methods.plan(ORG, NS, cls, scope, default, clear=True, spec=state_spec(cls))
    assert (change.writes_method, change.builds, change.asks_index) == (True, builds, asks)
    assert change.unbuilt_default is not builds
    assert change.moves is (builds and not asks)


@pytest.mark.parametrize("stored", ["", vi.DEFAULT])
async def test_a_set_of_the_default_leaves_its_graph_to_the_discovery(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """A documents namespace that follows the class default, `hnsw`, with no `method` row
    or a cleared one: `default` queues no build while no graph is asked for, below the
    graph minimum, past it while its back-fill settles or while its graph would pass the
    memory budget, and leaves the scope on its scan (`unbuilt_default`): the discovery
    asks for the graph past the minimum. Once a reset and a graph's build ask for it,
    the graph is the default's, and `default` queues only a failed build again. The
    `method` row is written only where it changes."""
    method = [{"namespace": NS, "slot": vi.METHOD, "value": stored, "detail": "{}"}]
    held: list[dict[str, str]] = []

    def listed(key: str) -> dict[str, str]:
        return {
            "namespace": "",
            "slot": vi.DISCOVERY,
            "value": "done",
            "detail": json.dumps({key: [NS]}),
        }

    async def fresh(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        return state.SlotValues.of_rows([*(method if stored else []), *held])

    monkeypatch.setattr(state, "fresh_slot_values", fresh)
    for rows, reason, builds in (
        ([], "below_min_size", False),
        ([listed(vi.WAITING)], "backfill_pending", False),
        ([listed(vi.OVER_BUDGET)], "over_budget", False),
        (_asking(NS), "not_built", False),
        (_asking(NS, vi.FAILED), "failed", True),
    ):
        held[:] = rows
        change = await methods.plan(
            ORG, NS, "documents", "", "hnsw", clear=True, spec=DOCUMENT_INDEX
        )
        assert change.current.reason == reason
        assert change.unbuilt_default is (reason in methods.UNASKED), reason
        assert (change.builds, change.asks_index) == (builds, builds), reason
        assert change.writes_method is (stored == ""), reason


@pytest.mark.parametrize(
    ("rows", "reason", "builds"),
    [
        # No graph asked for: the set asks for it.
        ([], "below_min_size", True),
        (_asking(NS, vi.FAILED), "failed", True),
        # The class default's graph is asked for: the row confirms the method it serves.
        (_asking(NS), "not_built", False),
        (_asking(NS, vi.BUILDING), "building", False),
        (_asking(NS, vi.HELD), "not_built", False),
        (_asking(NS, vi.READY), None, False),
    ],
)
async def test_hnsw_over_the_class_defaults_graph_queues_it_only_where_none_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, str]], reason: str | None, builds: bool
) -> None:
    """An `hnsw` row over a documents namespace that follows the class default, `hnsw`,
    queues the graph's build while none is asked for, and again over a failed one; over a
    graph that is queued, building, held or ready it writes the `method` row alone, so the
    build goes on and a ready graph keeps serving."""

    async def fresh(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        return state.SlotValues.of_rows(rows)

    monkeypatch.setattr(state, "fresh_slot_values", fresh)
    change = await methods.plan(ORG, NS, "documents", "", "hnsw", clear=False, spec=DOCUMENT_INDEX)
    assert (change.current.source, change.current.reason) == ("default", reason)
    assert (change.builds, change.asks_index, change.writes_method) == (builds, builds, True)


@pytest.mark.parametrize(
    ("upgraded", "method", "clear", "writes", "builds"),
    [
        # The method the upgrade's row holds: the row is written again, the admin's.
        (True, "codes_first", False, True, False),
        (False, "codes_first", False, False, False),
        # The class default: the word `default`, and the graph's build.
        (True, "hnsw", True, True, True),
    ],
)
async def test_a_set_over_the_upgrades_row_makes_the_choice_the_admins(
    monkeypatch: pytest.MonkeyPatch,
    upgraded: bool,
    method: methods.Method,
    clear: bool,
    writes: bool,
    builds: bool,
) -> None:
    async def fresh(spec: vi.IndexSpec, org: str) -> state.SlotValues:
        held = {(NS, vi.METHOD): vi.CODES_FIRST}
        return state.SlotValues(held, by_upgrade=[(NS, vi.METHOD)] if upgraded else [])

    monkeypatch.setattr(state, "fresh_slot_values", fresh)
    change = await methods.plan(ORG, NS, "documents", "", method, clear=clear, spec=DOCUMENT_INDEX)
    assert (change.writes_method, change.builds, change.changed) == (writes, builds, writes)


def _moved(
    store: str, ns: str, value: str, target: str, serving: str, *, graph: bool = True
) -> dict[str, object]:
    """A `build` row of a move to `target` with `serving` serving meanwhile, as the cached
    state reads it from `store`: ClickHouse's with its detail, Postgres's with the
    columns its read selects. A move from `hnsw` keeps the graph's figures, unless not
    `graph`."""
    row: dict[str, object] = {"namespace": ns, "slot": vi.BUILD, "value": value}
    detail = {"method": target, vi.SERVING: serving}
    kept = serving == vi.HNSW and graph
    if kept:
        detail[vi.GRAPH] = {"rows": 10, vi.GRAPH_BYTES: 10}
    if store == "postgres":
        keeps = kept and value != vi.READY
        return row | {
            "reason": None,
            "keeps_old_graph": keeps,
            "target": target,
            "serving": serving,
        }
    return row | {"detail": json.dumps(detail)}


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
def test_a_move_serves_the_method_it_moves_from_until_its_check_passes(store: str) -> None:
    """A move of the documents namespace-wide scope to a scan or to clusters serves what
    its row names until the row is `ready`: the graph it keeps, a scan, or clusters at
    their generation, with the move's phase and the reason `moving`, then `failed` with
    the method moved from still serving. Once ready the target serves."""
    method = {"slot": vi.METHOD}
    rows = [
        {"namespace": "graph", **method, "value": vi.EXACT},
        _moved(store, "graph", vi.QUEUED, vi.EXACT, vi.HNSW),
        {"namespace": "scan", **method, "value": vi.IVF},
        _moved(store, "scan", vi.VERIFYING, vi.IVF, vi.EXACT),
        {"namespace": "clusters", **method, "value": vi.CODES_FIRST},
        _moved(store, "clusters", vi.FAILED, vi.CODES_FIRST, vi.IVF),
        {"namespace": "clusters", "slot": "generation", "value": "4"},
        {"namespace": "scan", "slot": "generation", "value": "3"},
        {"namespace": "done", **method, "value": vi.IVF},
        _moved(store, "done", vi.READY, vi.IVF, vi.IVF),
    ]
    values = state._State(rows, frozenset(), 0).values

    def served(ns: str) -> tuple[object, ...]:
        found = methods.method_from(values, ns, "documents")
        return found.configured, found.serving, found.phase, found.reason, found.generation

    assert served("graph") == ("exact", "hnsw", "queued", "moving", 0)
    assert methods.method_from(values, "graph", "documents").table == "loom.chunk_vectors"
    assert served("scan") == ("ivf", "exact", "verifying", "moving", 0)
    assert served("clusters") == ("codes_first", "ivf", "failed", "failed", 4)
    assert served("done") == ("ivf", "ivf", "ready", None, 0)


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
def test_a_move_from_a_graph_it_keeps_no_figures_of_serves_the_scan(store: str) -> None:
    """A row the release before this one wrote for a set from `hnsw` to a scan names
    `hnsw` serving and keeps no graph, which no search may read: the scan serves, as
    the read plan finds, and the status says so."""
    rows = [
        {"namespace": NS, "slot": vi.METHOD, "value": vi.EXACT},
        _moved(store, NS, vi.QUEUED, vi.EXACT, vi.HNSW, graph=False),
    ]
    values = state._State(rows, frozenset(), 0).values
    found = methods.method_from(values, NS, "documents")
    scan = methods.class_scan("documents")
    assert (found.serving, found.phase, found.reason, found.table) == (
        scan,
        "queued",
        "moving",
        None,
    )


def test_a_move_of_another_scope_or_a_target_already_serving_is_none() -> None:
    """Only the documents namespace-wide scope's moves are checked: another class's
    serves its target at once. A queued row whose target already serves, a failed build
    set again, holds no move; nor does a row that names another method than the
    `method` row, or a scan word that is not a method this build serves."""
    rows = [
        {"namespace": NS, "slot": "method/code/", "value": vi.CODES_FIRST},
        {
            "namespace": NS,
            "slot": "build/code/",
            "value": vi.QUEUED,
            "detail": json.dumps({"method": vi.CODES_FIRST, vi.SERVING: vi.EXACT}),
        },
        {"namespace": "again", "slot": vi.METHOD, "value": vi.IVF},
        _moved("clickhouse", "again", vi.QUEUED, vi.IVF, vi.IVF),
        {"namespace": "other", "slot": vi.METHOD, "value": vi.CODES_FIRST},
        _moved("clickhouse", "other", vi.QUEUED, vi.IVF, vi.EXACT),
        {"namespace": "scanned", "slot": vi.METHOD, "value": vi.IVF},
        _moved("clickhouse", "scanned", vi.FAILED, vi.IVF, vi.BRUTE_FORCE),
    ]
    values = state._State(rows, frozenset(), 0).values
    assert methods.method_from(values, NS, "code").serving == "codes_first"
    assert (NS, "build/code/") not in values.moves and ("again", vi.BUILD) not in values.moves
    again = methods.method_from(values, "again", "documents")
    assert (again.serving, again.reason) == ("ivf", None)
    assert methods.method_from(values, "other", "documents").serving == "codes_first"
    scanned = methods.method_from(values, "scanned", "documents")
    assert (scanned.serving, scanned.phase) == (methods.class_scan("documents"), "failed")


def test_configured_reads_a_stored_value_as_method_from_does() -> None:
    assert methods.configured(vi.DEFAULT, "documents") == methods.class_default("documents")
    assert methods.configured("", "memory") == methods.class_default("memory")
    assert methods.configured(vi.BRUTE_FORCE, "documents") == methods.class_scan("documents")
    assert methods.configured("graph9", "documents") == methods.class_scan("documents")
    codes_state.set_coded(set())
    assert methods.configured(vi.CODES_FIRST, "memory") == "exact"
    assert methods.configured(vi.IVF, "documents") == "ivf"


async def test_an_unreadable_state_serves_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(spec: vi.IndexSpec, org: str) -> None:
        return None

    monkeypatch.setattr(state, "slot_values", unreadable)
    for cls in classes.VECTOR_CLASSES:
        found = await _method(cls)
        assert found.configured == found.serving == methods.class_scan(cls), cls
        assert (found.phase, found.source, found.reason, found.table) == (
            "ready",
            "default",
            "state_unread",
            None,
        )


async def test_a_scope_without_its_own_row_takes_the_namespace_row(
    rows: dict[tuple[str, str], str],
) -> None:
    rows[(NS, "method")] = "exact"
    scoped = await _method("documents", "feature/x")
    assert (scoped.configured, scoped.source, scoped.scope) == ("exact", "override", "feature/x")
    rows[(NS, "method/documents/feature/x")] = "codes_first"
    assert (await _method("documents", "feature/x")).configured == "codes_first"
    # Memory's namespace-wide row is the bare slot of its own state table.
    rows[(NS, "method")] = "exact"
    assert (await _method("memory", "private")).configured == "exact"


async def test_a_cleared_override_reads_the_class_default_without_the_namespace_row(
    rows: dict[tuple[str, str], str],
) -> None:
    rows[(NS, "method")] = "exact"
    rows[(NS, "method/documents/feature/x")] = "default"
    cleared = await _method("documents", "feature/x")
    assert (cleared.configured, cleared.source, cleared.reason) == (
        "hnsw",
        "default",
        "default_not_built",
    )
    rows[(NS, "method")] = "default"
    assert (await _method("documents")).source == "default"


def test_each_class_reads_its_slots_from_its_own_state_table() -> None:
    assert state_spec("memory") is MEMORY_INDEX
    assert state_spec("documents") is DOCUMENT_INDEX
    for cls in classes.SHARED_GRAPH_CLASSES:
        assert state_spec(cls) is classes.CLASS_INDEXES[cls], cls


def test_the_migration_constant_names_the_file() -> None:
    named = (
        ROOT / "schemas" / "migrations" / f"{methods.METHOD_SLOTS_MIGRATION}_vector_state_class.sql"
    )
    assert named.is_file(), named
    assert "vector_class" in named.read_text()


def test_the_default_graph_gate_names_its_file() -> None:
    """The build, the discovery and a set over a graph of the class default wait for the
    gate's file, no earlier than the staging table's, and a search's stamp check waits out
    the beat below it: a renumber that misses the constant would wait on another."""
    migrations = ROOT / "schemas" / "migrations"
    (gate,) = migrations.glob("*_vector_default_graph_gate.sql")
    assert gate.name == f"{vi.DEFAULT_GRAPH_MIGRATION}_vector_default_graph_gate.sql"
    assert vi.DEFAULT_GRAPH_MIGRATION > DOCUMENT_INDEX.staging_migration


def test_each_default_setting_admits_only_served_methods() -> None:
    for cls in classes.VECTOR_CLASSES:
        field = Settings.model_fields[DEFAULTS[cls]]
        assert frozenset(get_args(field.annotation)) == methods.SERVED[cls], cls
        assert field.default in methods.SERVED[cls], cls
        assert set(methods.SERVED[cls]) <= set(methods.METHODS), cls


def test_the_class_defaults_of_a_fresh_deployment() -> None:
    assert {cls: methods.class_default(cls) for cls in classes.VECTOR_CLASSES} == {
        "documents": "hnsw",
        "memory": "codes_first",
        "code": "codes_first",
        "conversations": "codes_first",
        "entities": "codes_first",
        "tracker": "codes_first",
        "other": "codes_first",
    }


def test_class_default_reads_each_setting_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    for cls in classes.VECTOR_CLASSES:
        monkeypatch.setattr(settings, DEFAULTS[cls], "exact")
        assert methods.class_default(cls) == "exact", cls
        monkeypatch.undo()
        assert methods.class_default(cls) != "exact", cls


def test_the_scan_before_any_probe_follows_the_coded_tables() -> None:
    assert methods.scan_method("chunk_ivf") == "codes_first"
    assert methods.scan_method("loom.code_chunks_prefix") == "exact"
    assert methods.scan_method("events") == "exact"
    # a fresh install creates `chunks` plain, every vector but a mirror's and a shadow's
    # being in the copy
    assert methods.scan_method("chunks") == "exact"
    codes_state.set_coded({"loom.events.embedding"})
    assert methods.scan_method("events") == "codes_first"
    assert methods.scan_method("chunk_ivf") == "exact"
