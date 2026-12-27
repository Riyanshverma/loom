"""A namespace's vector search method per class and scope as its admin sets it
(`server/knowledge/app/vector_search_option.py`): what `knowledge.vector_search_set`
writes, weighs and refuses, and what `knowledge.vector_search_status` answers.

A defect these fail on: a refusal with another status, reason or sentence, or one that an
unreadable fact lets through; a refused or dry-run call that writes a row; a `method` row
written before the build row that keeps the old method serving, or a graph queued with no
reset before it; a set that plans from, or answers with, state rows read without
sequential consistency, or plans from a state that could not be read; a method set again
that writes, or a failed build set again that is not queued; `brute_force` or `default`
served as another method than the class's scan or default, or not named in `applied`; a
memory set that writes the documents row; a class without its default, or a class that
lists scopes where the namespace holds none of its vectors; a dry run's answer with
another class; a deployment share shown to anyone but a platform admin; a budget refusal
answered as a deployment state, or one of a router of no bytes; a move from a graph to
a scan or to clusters that does not keep the graph serving until its check passes, or a
failed one that does not name its recall; a dry run that prices a build no change starts, or another table's
parts; a set that reads the budget again for its answer, or a failed write that leaves the
cached state; a graph that follows the class default reported as coming; a status field
left outside its one home; a scope listed for the memory chunk index, which no setting
names; a reason without its sentence, or a sentence that names a method by its id; a
status whose `serving` disagrees with what a search does; and a copy whose progress is
another figure than the one the CLI and the dashboard print.
"""

from __future__ import annotations

import json
import re
import string
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.code.domain.index.repos import RegistryUnread
from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.core.schema import preflight
from server.core.schema.vector_codec_ddl import CODED_TABLES
from server.core.vectors import codes_state
from server.core.vectors.index import budget, methods, warm
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import (
    CLASS_INDEX_MIGRATION,
    CLASS_INDEXES,
    VECTOR_CLASSES,
)
from server.knowledge.api.models_vector_search import (
    DryRun,
    ScopeStatus,
    VectorSearchSetInput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app import (
    copy_freshness,
    knowledge_search,
    search,
    vector_index_read,
    vector_ivf_build,
)
from server.knowledge.app import vector_search_option as option
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.observability import degradations
from server.settings import VECTOR_BUDGET_SETTING, VECTOR_ORG_SHARE_SETTING, settings
from tests.unit.vector_search_world import GIB, MIB, MODEL, NS, ORG, WIDTH, Embedder, World, install

# The state reads themselves, before `install` replaces them with the world's.
_SLOT_VALUES, _NAMESPACE_SLOTS = index_state.slot_values, index_state.namespace_slots
_FRESH_SLOT_VALUES = index_state.fresh_slot_values
# The real gate, which `install` replaces for the tests not about it.
_IS_WARM = warm.is_warm


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install(monkeypatch)


async def _set(method: str = vi.HNSW, **asked: Any) -> Any:
    body = {"org": ORG, "namespace": NS, "method": method, **asked}
    return await option.handle_vector_search_set(VectorSearchSetInput(**body))


async def _status(**asked: Any) -> VectorSearchStatusOutput:
    return await option.handle_vector_search_status(
        VectorSearchStatusInput(org=ORG, namespace=NS, **asked)
    )


def _scope(
    answer: VectorSearchStatusOutput, cls: str = "documents", scope: str = ""
) -> ScopeStatus:
    block = next(c for c in answer.classes if c.vector_class == cls)
    return next(s for s in block.scopes if s.scope == scope)


async def _refused(world: World, error: type[Exception], reason: str, **asked: Any) -> Any:
    """The call is refused with `error` and `reason`, as a dry run and as a write, and
    writes no row."""
    for dry_run in (True, False):
        with pytest.raises(error) as refused:
            await _set(**{**asked, "dry_run": dry_run})
        assert refused.value.extra["reason"] == reason  # type: ignore[attr-defined]
    assert world.written == []
    return refused.value


# --- What a set writes ---


async def test_setting_hnsw_writes_a_reset_and_a_queued_build_then_the_method(
    world: World,
) -> None:
    """The build row goes first and names the method and what serves until it is built,
    so no pass finds `hnsw` without a build, and a reset before it leaves a `ready` row
    a pass already under way stamps vouching for nothing; the answer is the status after
    it."""
    world.row["method"] = "codes_first"
    answer = await _set()

    assert world.wrote() == [
        (NS, vi.RESET, ""),
        (NS, vi.BUILD, vi.QUEUED),
        (NS, vi.METHOD, vi.HNSW),
    ]
    assert world.written[0][4] == {"reason": vi.RESET_SET}
    assert world.written[1][4] == {"method": "hnsw", "serving": "codes_first"}
    assert {w[5] for w in world.written} == {"user:ada"}
    assert answer.changed is True and answer.applied == []
    scope = _scope(answer)
    assert (scope.configured, scope.serving, scope.source) == ("hnsw", "codes_first", "override")
    assert scope.phase == "queued" and answer.dry_run is not None


async def test_hnsw_over_the_hnsw_default_queues_a_build_first(world: World) -> None:
    """The documents default is `hnsw`, which no build reads: a row that newly names
    `hnsw` queues a build before it, so no `ready` row an earlier build left is stamped
    beside it."""
    world.indexed(vi.READY)
    world.row["method"] = vi.DEFAULT
    answer = await _set()
    assert world.wrote() == [
        (NS, vi.RESET, ""),
        (NS, vi.BUILD, vi.QUEUED),
        (NS, vi.METHOD, vi.HNSW),
    ]
    assert answer.changed and _scope(answer).source == "override"
    # The same row again writes nothing.
    world.written.clear()
    world.row["method"] = vi.HNSW
    assert (await _set()).changed is False and world.wrote() == []


async def test_a_dry_run_writes_nothing_and_answers_every_figure(world: World) -> None:
    world.row["method"] = "codes_first"
    answer = await _set(dry_run=True)

    assert world.written == [] and answer.changed is False
    assert answer.dry_run is not None
    assert set(answer.dry_run.model_fields_set) >= set(DryRun.model_fields) - {
        "dead_row_rebuild_seconds",
        "p95_ms",
        "cpu_ms_per_search",
        "deployment_share",
        "clusters",
    }
    assert (answer.dry_run.method, answer.dry_run.parts, answer.dry_run.partitions) == (
        "hnsw",
        1,
        1,
    )
    assert answer.dry_run.memory_bytes > 0 and answer.dry_run.build_seconds > 0
    # A dry run answers its own class alone.
    assert [c.vector_class for c in answer.classes] == ["documents"]
    assert _scope(answer).configured == "codes_first"


async def test_setting_the_configured_method_again_writes_nothing(world: World) -> None:
    world.indexed(vi.READY)
    answer = await _set()
    assert (answer.changed, world.written) == (False, [])


async def test_a_failed_build_set_again_is_queued_once(world: World) -> None:
    world.indexed(vi.FAILED, reason=vi.RECALL_CHECK_FAILED, checked_recall=0.91)

    answer = await _set()

    assert world.wrote() == [(NS, vi.RESET, ""), (NS, vi.BUILD, vi.QUEUED)]
    assert answer.changed is True


async def test_a_set_on_the_release_befores_state_writes_the_new_method(world: World) -> None:
    """A namespace the release before set to `brute_force`, with an `off` build: the
    stored word reads as the scan, so `codes_first` changes no method and writes the
    row alone, and `hnsw` queues its build."""
    world.row.update(method=vi.BRUTE_FORCE, build=vi.OFF, build_detail="{}")

    answer = await _set("codes_first")
    assert world.wrote() == [(NS, vi.METHOD, "codes_first")] and answer.changed

    world.written.clear()
    await _set(vi.HNSW)
    assert world.wrote() == [
        (NS, vi.RESET, ""),
        (NS, vi.BUILD, vi.QUEUED),
        (NS, vi.METHOD, vi.HNSW),
    ]


@pytest.mark.parametrize(
    ("cls", "coded", "served"),
    [("documents", True, "codes_first"), ("other", False, "exact")],
)
async def test_brute_force_is_the_classs_scan_named_in_applied(
    world: World, cls: str, coded: bool, served: str
) -> None:
    """`brute_force` is the scan method of the class's base column: `exact` where it
    carries no codec. The word stored is that method."""
    columns = {f"loom.{t}.{c}" for t, (cols, _) in CODED_TABLES.items() for c in cols}
    codes_state.set_coded(columns if coded else columns - {"loom.categories.embedding"})
    try:
        answer = await _set(vi.BRUTE_FORCE, vector_class=cls)
    finally:
        codes_state.reset()

    assert [(a.field, a.requested, a.served) for a in answer.applied] == [
        ("method", "brute_force", served)
    ]
    assert (world.wrote()[-1][1], world.wrote()[-1][2]) == (methods.slot("method", cls), served)


async def test_a_memory_set_writes_the_bare_memory_row(world: World) -> None:
    answer = await _set("exact", vector_class="memory")

    assert [(w[0], w[2], w[3]) for w in world.written] == [
        (MEMORY_INDEX.state_table, vi.BUILD, vi.QUEUED),
        (MEMORY_INDEX.state_table, vi.METHOD, "exact"),
    ]
    assert _scope(answer, "memory").configured == "exact"


async def test_hnsw_for_memory_queues_the_namespace_graph(world: World) -> None:
    """Memory serves `hnsw` on its namespace-wide scope: the set resets and queues the
    graph's build in the memory state table before the method row, as for documents."""
    answer = await _set(vi.HNSW, vector_class="memory")

    assert [(w[0], w[2], w[3]) for w in world.written] == [
        (MEMORY_INDEX.state_table, vi.RESET, ""),
        (MEMORY_INDEX.state_table, vi.BUILD, vi.QUEUED),
        (MEMORY_INDEX.state_table, vi.METHOD, vi.HNSW),
    ]
    assert _scope(answer, "memory").configured == "hnsw"


async def test_a_memory_graph_is_priced_by_the_rows_its_build_copies(world: World) -> None:
    """A dry run states the bytes of the value and key rows the graph would hold, and a
    graph past the budget is refused as a documents graph is."""
    world.memory_rows = 600_000
    dry = (await _set(vi.HNSW, vector_class="memory", dry_run=True)).dry_run
    assert dry is not None and dry.memory_bytes > 0 and dry.storage_bytes > 0
    assert dry.build_seconds > 0
    world.weight = budget.Weight(limit=dry.memory_bytes, deployment=MIB, org=0, own=0)
    refused = await _refused(world, ValidationError, "budget_exceeded", vector_class="memory")
    assert rules.size(dry.memory_bytes) in refused.message


async def test_a_memory_graph_waits_for_every_server_to_write_key_rows(world: World) -> None:
    """A set that queues a memory graph waits for the index's migration, and a scan
    for the method slots alone."""
    world.fleet_runs = MEMORY_INDEX.migration - 1
    assert methods.METHOD_SLOTS_MIGRATION <= world.fleet_runs
    with pytest.raises(OverloadedError) as refused:
        await _set(vi.HNSW, vector_class="memory")
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert world.written == []
    assert (await _set(vi.HNSW, vector_class="memory", dry_run=True)).changed is False
    assert (await _set("exact", vector_class="memory")).changed is True
    # The documents graph is built of rows every such process writes.
    assert (await _set(vi.HNSW)).changed is True


@pytest.mark.parametrize("cls", ["memory", *CLASS_INDEXES])
async def test_a_method_the_class_is_not_served_is_unavailable(world: World, cls: str) -> None:
    refused = await _refused(
        world, ValidationError, "method_unavailable", method="ivf", vector_class=cls
    )
    assert refused.message == f"The {cls} class cannot use {rules.words('ivf')} yet."


async def test_default_clears_the_override_and_follows_the_class_default(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`default` stores the word `default`, names the class default in `applied`, and the
    scope reads the class default from then on, a later change of it included."""
    world.indexed(vi.READY, method=vi.HNSW)

    answer = await _set(vi.DEFAULT, vector_class="documents")

    # The default is `hnsw`, the method configured: the row alone is written, and the
    # graph, whose build row names `hnsw`, stays asked for.
    assert world.wrote() == [(NS, vi.METHOD, "default")]
    assert [(a.requested, a.served) for a in answer.applied] == [("default", "hnsw")]
    scope = _scope(answer)
    assert (scope.configured, scope.source) == ("hnsw", "default")
    assert vi.index_state(world.row).asks_graph()
    # The documents default's graph is built: the dry run prices it as a set of `hnsw`.
    dry = answer.dry_run
    assert dry is not None and dry.method == "hnsw" and dry.memory_bytes > 0
    assert "default_not_built" not in [w.code for w in dry.warnings]
    monkeypatch.setattr(settings, "vector_method_default_documents", "exact")
    later = await methods.method_for(ORG, NS, "documents", spec=DOCUMENT_INDEX)
    assert (later.configured, later.source) == ("exact", "default")


async def test_default_over_a_ready_hnsw_override_waits_for_the_gate_of_its_graph(
    world: World,
) -> None:
    """Clearing an `hnsw` override whose graph is ready queues no build but keeps that
    graph asked for, which a server below the gate of the graphs of the class default
    reads as none and turns off: the set waits for every server to run that gate, and
    writes nothing until then. A dry run is not refused."""
    world.indexed(vi.READY, method=vi.HNSW)
    world.fleet_runs = vi.DEFAULT_GRAPH_MIGRATION - 1
    assert methods.METHOD_SLOTS_MIGRATION <= world.fleet_runs

    with pytest.raises(OverloadedError) as waits:
        await _set(vi.DEFAULT)

    assert waits.value.extra["reason"] == "rollout_incomplete" and world.written == []
    assert (await _set(vi.DEFAULT, dry_run=True)).changed is False
    world.fleet_runs = vi.DEFAULT_GRAPH_MIGRATION
    assert (await _set(vi.DEFAULT)).changed is True
    assert world.wrote() == [(NS, vi.METHOD, "default")]
    assert vi.index_state(world.row).asks_graph()


async def test_default_over_a_scan_queues_the_graph_of_the_documents_default(
    world: World,
) -> None:
    """Clearing a scan's override queues the documents default's graph at once, below
    the graph minimum too: a reset, then a `queued` row naming `hnsw`, which ask for it
    with no `method` override, then the `method` row."""
    world.row.update(method=vi.EXACT, build="", build_detail="{}")
    world.chunks = 1_000

    answer = await _set(vi.DEFAULT)

    assert world.wrote() == [
        (NS, vi.RESET, ""),
        (NS, vi.BUILD, vi.QUEUED),
        (NS, vi.METHOD, "default"),
    ]
    assert world.written[0][4] == {"reason": vi.RESET_SET}
    # What serves until the graph is built: the scan the namespace read before.
    assert world.written[1][4] == {"method": "hnsw", "serving": vi.EXACT}
    assert vi.index_state(world.row).asks_graph()
    assert answer.changed is True
    scope = _scope(answer)
    assert (scope.configured, scope.source, scope.phase) == ("hnsw", "default", "queued")
    dry = answer.dry_run
    assert dry is not None and dry.method == "hnsw" and dry.memory_bytes > 0
    assert "below_min_size" in [w.code for w in dry.warnings]
    # Asked for: `default` again writes nothing.
    world.written.clear()
    assert (await _set(vi.DEFAULT)).changed is False and world.written == []


@pytest.mark.parametrize("stored", ["", vi.DEFAULT])
@pytest.mark.parametrize("waiting", [False, True])
async def test_default_over_the_documents_default_leaves_its_graph_to_the_discovery(
    world: World, stored: str, waiting: bool
) -> None:
    """`default` on a namespace that follows the documents default with no graph asked
    for, below the graph minimum or past it while its back-fill settles, queues no
    build, whatever the budget and the gate of the graphs of the class default: it
    writes the `method` row where it changes, the namespace stays on its scan for the
    discovery to queue its graph past the minimum, and the dry run prices that scan."""
    world.row.update(method=stored, build="", build_detail="{}")
    world.chunks = 1_000
    world.waiting = {NS} if waiting else set()
    world.weight = budget.Weight(limit=GIB, deployment=GIB - MIB, org=0, own=0)
    world.fleet_runs = vi.DEFAULT_GRAPH_MIGRATION - 1

    answer = await _set(vi.DEFAULT)

    assert world.wrote() == ([] if stored else [(NS, vi.METHOD, "default")])
    assert not vi.index_state(world.row).asks_graph()
    assert answer.changed is (stored == "")
    scope = _scope(answer)
    reason = "backfill_pending" if waiting else "below_min_size"
    assert (scope.configured, scope.source, scope.reason) == ("hnsw", "default", reason)
    dry = answer.dry_run
    assert dry is not None and dry.method == "hnsw" and dry.memory_bytes == 0
    codes = [w.code for w in dry.warnings]
    assert codes[0] == "default_not_built" and "below_min_size" not in codes, codes


async def test_default_that_queues_a_graph_is_refused_as_hnsw_and_waits_for_its_gate(
    world: World,
) -> None:
    """A set of `default` that queues the documents default's graph is weighed against
    the budget and refused as a set of `hnsw`, and waits for every server to run the
    gate of the graphs of the class default, below which a server turns the graph off."""
    world.row.update(method=vi.EXACT, build="", build_detail="{}")
    world.weight = budget.Weight(limit=GIB, deployment=GIB - MIB, org=0, own=0)
    refused = await _refused(world, ValidationError, "budget_exceeded", method=vi.DEFAULT)
    assert VECTOR_BUDGET_SETTING in refused.message
    world.weight = budget.Weight(100 * GIB, 0, 0, 0)
    world.fleet_runs = vi.DEFAULT_GRAPH_MIGRATION - 1
    with pytest.raises(OverloadedError) as waits:
        await _set(vi.DEFAULT)
    assert waits.value.extra["reason"] == "rollout_incomplete" and world.written == []
    world.fleet_runs = vi.DEFAULT_GRAPH_MIGRATION
    await _set(vi.DEFAULT)
    assert vi.index_state(world.row).asks_graph()


@pytest.mark.parametrize("build", [vi.QUEUED, vi.BUILDING, vi.HELD, vi.READY])
async def test_hnsw_over_the_documents_defaults_graph_writes_the_method_row_alone(
    world: World, build: str
) -> None:
    """An explicit `hnsw` on a namespace whose documents default's graph is asked for,
    queued, building, held or ready, writes no reset and no queued row: the build goes on
    over the same reset, and a ready graph keeps serving. The budget is not weighed."""
    world.indexed(build, method=vi.HNSW)
    world.row.update(method="")
    world.weight = budget.Weight(limit=GIB, deployment=GIB, org=0, own=0)

    answer = await _set(vi.HNSW)

    assert world.wrote() == [(NS, vi.METHOD, "hnsw")]
    assert answer.changed is True
    state = vi.index_state(world.row)
    assert (state.build, state.reset, state.asks_graph()) == (build, 7, True)
    now = await methods.method_for(ORG, NS, "documents", spec=DOCUMENT_INDEX)
    serving = vi.HNSW if build == vi.READY else vi.CODES_FIRST
    assert (now.configured, now.source, now.serving) == ("hnsw", "override", serving)


@pytest.mark.parametrize("method", [vi.HNSW, vi.EXACT])
async def test_a_set_over_the_documents_defaults_graph_waits_for_its_gate(
    world: World, method: str
) -> None:
    """From a `method` row of `hnsw` over a ready graph of the documents default, or of a
    scan whose move keeps it serving, searches and the build wait out only the beat below
    the index's migration for that graph. A server below the gate of the graphs of the
    class default reads the graph as none and copies no index row into it, so the set
    waits for every server to run that gate, and writes nothing until then. A dry run is
    not refused."""
    world.indexed(vi.READY, method=vi.HNSW)
    world.row.update(method="")
    world.fleet_runs = vi.DEFAULT_GRAPH_MIGRATION - 1
    assert DOCUMENT_INDEX.migration <= world.fleet_runs

    with pytest.raises(OverloadedError) as waits:
        await _set(method)

    assert waits.value.extra["reason"] == "rollout_incomplete" and world.written == []
    assert (await _set(method, dry_run=True)).changed is False
    world.fleet_runs = vi.DEFAULT_GRAPH_MIGRATION
    assert (await _set(method)).changed is True
    assert world.wrote()[-1] == (NS, vi.METHOD, method)


# --- A namespace the upgrade kept on its scan ---

KEPT_TEXT = (
    "Kept on compressed scan by the upgrade although past the minimum size; choose the "
    "class default (HNSW) to adopt it."
)


def _kept(world: World) -> None:
    """The upgrade wrote the namespace's `method` row: the scan it served."""
    world.row["method"] = vi.CODES_FIRST
    world.upgraded.add((NS, vi.METHOD))


async def test_a_kept_namespace_past_the_minimum_warns_until_the_default_is_set(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The status names the upgrade as the source and, from the graph minimum's chunks
    on, says how to adopt the class default; `default` queues its build, and the scope
    then follows it with no warning."""
    _kept(world)
    monkeypatch.setattr(settings, "knowledge_vector_index_min_chunks", world.chunks)
    scope = _scope(await _status())
    assert (scope.configured, scope.serving, scope.source) == (
        "codes_first",
        "codes_first",
        "upgrade",
    )
    assert [(w.code, w.text) for w in scope.warnings] == [("kept_by_upgrade", KEPT_TEXT)]

    answer = await _set(vi.DEFAULT)

    assert world.wrote() == [
        (NS, vi.RESET, ""),
        (NS, vi.BUILD, vi.QUEUED),
        (NS, vi.METHOD, "default"),
    ]
    scope = _scope(answer)
    assert (scope.configured, scope.source, scope.warnings) == ("hnsw", "default", [])


async def test_a_kept_namespace_warns_only_past_the_minimum_under_an_indexed_default(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _kept(world)
    monkeypatch.setattr(settings, "knowledge_vector_index_min_chunks", world.chunks + 1)
    scope = _scope(await _status())
    assert (scope.source, scope.warnings) == ("upgrade", [])
    monkeypatch.setattr(settings, "knowledge_vector_index_min_chunks", 0)
    monkeypatch.setattr(settings, "vector_method_default_documents", "exact")
    assert _scope(await _status()).warnings == []
    monkeypatch.setattr(settings, "vector_method_default_documents", "ivf")
    assert [w.code for w in _scope(await _status()).warnings] == ["kept_by_upgrade"]


async def test_an_admins_scan_carries_no_upgrade_warning(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.row["method"] = vi.CODES_FIRST
    monkeypatch.setattr(settings, "knowledge_vector_index_min_chunks", 0)
    scope = _scope(await _status())
    assert (scope.source, scope.warnings) == ("override", [])


async def test_setting_the_kept_method_makes_it_the_admins(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is written again with no detail and no build: the source is `override`,
    and the warning leaves."""
    _kept(world)
    monkeypatch.setattr(settings, "knowledge_vector_index_min_chunks", 0)
    answer = await _set(vi.CODES_FIRST)
    assert world.wrote() == [(NS, vi.METHOD, vi.CODES_FIRST)]
    assert world.written[0][4] == {} and answer.changed is True
    scope = _scope(answer)
    assert (scope.configured, scope.source, scope.warnings) == ("codes_first", "override", [])
    # Set again, it is the admin's already: nothing is written.
    assert (await _set(vi.CODES_FIRST)).changed is False and len(world.written) == 1


async def test_an_agent_scope_writes_its_own_slots(world: World) -> None:
    await _set("exact", vector_class="conversations", scope="agent:bot-1")
    state = CLASS_INDEXES["conversations"].state_table
    assert [w[:4] for w in world.written] == [
        (state, NS, "build/conversations/agent:bot-1", vi.QUEUED),
        (state, NS, "method/conversations/agent:bot-1", "exact"),
    ]


# --- The classes with a graph table of their own ---


@pytest.mark.parametrize("cls", list(CLASS_INDEXES))
async def test_hnsw_for_a_class_queues_its_graph_in_the_classs_own_state(
    world: World, cls: str
) -> None:
    """Each class with a graph table of its own keeps its rows in its own state table,
    under the bare names its build reads: the set resets and queues the build there
    before the method row, as for documents, and no row of the chunk state is written.
    The scan serves until the build is ready, and the graph then."""
    answer = await _set(vi.HNSW, vector_class=cls)

    state = CLASS_INDEXES[cls].state_table
    assert [(w[0], w[2], w[3]) for w in world.written] == [
        (state, vi.RESET, ""),
        (state, vi.BUILD, vi.QUEUED),
        (state, vi.METHOD, vi.HNSW),
    ]
    assert world.slots == {} and "method" not in world.row
    scope = _scope(answer, cls)
    assert (scope.configured, scope.serving, scope.phase, scope.source) == (
        "hnsw",
        methods.class_scan(cls),
        "queued",
        "override",
    )
    world.slots_of(cls)[(NS, vi.BUILD)] = vi.READY
    (block,) = (await _status(vector_class=cls)).classes
    assert (block.scopes[0].serving, block.scopes[0].phase) == ("hnsw", "ready")


async def test_a_class_reads_no_slot_of_the_chunk_state(world: World) -> None:
    """A class's method is read from its own state table alone: a row of the class in
    the chunk state, under the name it took there, is no row of the class."""
    world.slots[(NS, "method/code/")] = "exact"
    world.slots_of("code")[(NS, vi.METHOD)] = vi.CODES_FIRST
    (code,) = (await _status(vector_class="code")).classes
    assert (code.scopes[0].configured, code.scopes[0].source) == ("codes_first", "override")


async def test_a_class_graph_waits_for_every_server_to_write_its_index_rows(
    world: World,
) -> None:
    """A set that queues a class graph waits for the class tables' migration, since a
    process below it writes base rows without their index rows; a scan for the method
    slots alone."""
    world.fleet_runs = CLASS_INDEX_MIGRATION - 1
    with pytest.raises(OverloadedError) as refused:
        await _set(vi.HNSW, vector_class="code")
    assert refused.value.extra["reason"] == "rollout_incomplete" and world.written == []
    assert (await _set("exact", vector_class="code")).changed is True


@pytest.mark.parametrize("cls", list(CLASS_INDEXES))
async def test_a_class_graph_is_priced_by_the_rows_its_build_copies(
    world: World, cls: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run states the bytes of the rows the graph would hold, and a graph past the
    budget or the org's share of it is refused as a documents graph is."""
    world.class_rows[cls] = 600_000
    dry = (await _set(vi.HNSW, vector_class=cls, dry_run=True)).dry_run
    assert dry is not None and dry.memory_bytes > 0 and dry.storage_bytes > 0
    assert dry.build_seconds > 0
    world.weight = budget.Weight(limit=dry.memory_bytes, deployment=MIB, org=0, own=0)
    refused = await _refused(world, ValidationError, "budget_exceeded", vector_class=cls)
    assert rules.size(dry.memory_bytes) in refused.message
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.1)
    world.weight = budget.Weight(limit=10 * GIB, deployment=GIB, org=GIB, own=0)
    await _refused(world, ValidationError, "org_share_exceeded", vector_class=cls)
    # A namespace with no row of the class holds no graph's bytes.
    world.class_rows[cls] = 0
    world.weight = budget.Weight(limit=GIB, deployment=0, org=0, own=0)
    dry = (await _set(vi.HNSW, vector_class=cls, dry_run=True)).dry_run
    assert dry is not None and dry.memory_bytes < MIB


async def test_hnsw_on_an_agent_scope_is_unavailable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One build fills every agent's partition of the namespace's conversation graph, and
    none fills one agent's alone: `hnsw` on an agent's scope is refused, and a scan or a
    cleared override is not."""
    refused = await _refused(
        world,
        ValidationError,
        "method_unavailable",
        vector_class="conversations",
        scope="agent:bot-1",
    )
    assert refused.message == rules.AGENT_GRAPH
    monkeypatch.setattr(settings, "vector_method_default_conversations", vi.HNSW)
    answer = await _set(vi.DEFAULT, vector_class="conversations", scope="agent:bot-1")
    scope = _scope(answer, "conversations", "agent:bot-1")
    assert answer.changed and (scope.configured, scope.source) == ("hnsw", "default")


async def test_an_agent_scope_reads_the_namespaces_conversation_graph(world: World) -> None:
    """An agent's scope with no row of its own reads the namespace's graph once it is
    built, and one set to a scan reads its scan."""
    spec = CLASS_INDEXES["conversations"]
    await _set(vi.HNSW, vector_class="conversations")
    world.slots_of("conversations")[(NS, vi.BUILD)] = vi.READY
    agent = await methods.method_for(ORG, NS, "conversations", "agent:bot-1", spec=spec)
    assert (agent.configured, agent.serving) == ("hnsw", "hnsw")
    await _set("exact", vector_class="conversations", scope="agent:bot-1")
    agent = await methods.method_for(ORG, NS, "conversations", "agent:bot-1", spec=spec)
    assert (agent.configured, agent.serving) == ("exact", "exact")


async def test_a_code_branchs_scope_is_labelled_with_its_repository_and_branch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code class's whole-namespace scope of a namespace that indexes a branch reads
    `<repository>@<branch>`, the name both ops take for it, a viewer's too; no other
    scope, and no namespace that indexes none, carries a label."""
    branch = SimpleNamespace(repo="acme/webapp", git_branch="main")
    monkeypatch.setattr(option, "repo_for_namespace", lambda org, ns: branch)
    world.present = frozenset({"documents", "code"})
    world.admin = False
    labels = {c.vector_class: [s.label for s in c.scopes] for c in (await _status()).classes}
    assert labels["code"] == ["acme/webapp@main"] and labels["documents"] == [""]

    def unread(org: str, ns: str) -> None:
        raise RegistryUnread("not read yet")

    for found in (lambda org, ns: None, unread):
        monkeypatch.setattr(option, "repo_for_namespace", found)
        (code,) = (await _status(vector_class="code")).classes
        assert code.scopes[0].label == ""


# --- Refusals ---


@pytest.mark.parametrize(
    ("cls", "scope"),
    [
        ("documents", "agent:bot-1"),
        ("memory", "private"),
        ("conversations", "agent:"),
        ("code", "x"),
    ],
)
async def test_a_scope_the_class_does_not_take_is_invalid(
    world: World, cls: str, scope: str
) -> None:
    refused = await _refused(world, ValidationError, "invalid_scope", vector_class=cls, scope=scope)
    assert refused.message.startswith(f"{scope} is not a scope of the {cls} class, which takes")


@pytest.mark.parametrize("version", ["26.8.12.3", "26.4.3.1"])
async def test_a_clickhouse_replica_below_looms_floor_is_not_eligible(
    world: World, version: str
) -> None:
    world.version = version
    refused = await _refused(world, PreconditionFailedError, "not_eligible")
    assert refused.message == preflight.floor_refusal(version)


@pytest.mark.parametrize(
    ("change", "method", "sentence"),
    [
        ({"version": RuntimeError("down")}, "hnsw", rules.VERSION_UNREAD),
        ({"weight": RuntimeError("down")}, "hnsw", rules.BUDGET_UNREAD),
        ({"weight": RuntimeError("down")}, "ivf", rules.BUDGET_UNREAD),
    ],
)
async def test_a_deployment_state_refuses_a_graph_or_clusters(
    world: World, change: dict[str, Any], method: str, sentence: str
) -> None:
    for name, value in change.items():
        setattr(world, name, value)
    refused = await _refused(world, PreconditionFailedError, "not_eligible", method=method)
    assert refused.message == sentence


async def test_an_access_mirror_is_not_eligible(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(option, "is_reserved_name", lambda ns: True)
    for method in ("hnsw", "ivf"):
        refused = await _refused(world, PreconditionFailedError, "not_eligible", method=method)
        assert refused.message == rules.RESERVED


@pytest.mark.parametrize(
    ("method", "build"),
    [("", ""), ("codes_first", vi.OFF), (vi.BRUTE_FORCE, vi.OFF), (vi.IVF, vi.FAILED)],
)
async def test_clusters_are_set_where_no_graph_is_in_place(
    world: World, method: str, build: str
) -> None:
    world.row.update(method=method, build=build, build_detail="{}")
    answer = await _set(vi.IVF)
    assert answer.changed and (NS, vi.BUILD, vi.QUEUED) in world.wrote()
    assert _scope(answer).refused == {}


@pytest.mark.parametrize("target", [vi.IVF, "exact"])
async def test_a_move_from_a_graph_keeps_it_serving_until_its_check_passes(
    world: World, target: str
) -> None:
    """A set of a scan or of clusters over a ready graph is no refusal: the queued row
    names the target, keeps the graph's figures, its reset, model and width and the time
    its ready row vouched for it, and the status says the graph serves until the
    index worker's check passes."""
    world.indexed(vi.READY, rows=900, partition_rows={"0": 900}, warm={"r1": "x"})
    world.row["build_written_at"] = datetime(2031, 3, 4, 6, 0, 0, 123000)

    answer = await _set(target)

    assert answer.changed
    _table, ns, slot, value, detail, _actor = world.written[-2]
    assert (ns, slot, value) == (NS, vi.BUILD, vi.QUEUED)
    assert detail == {
        "method": target,
        vi.SERVING: vi.HNSW,
        "reset": 7,
        "model": MODEL,
        "width": WIDTH,
        vi.GRAPH: {"rows": 900, "estimate": 2560, "partition_rows": {"0": 900}},
        vi.WARM: {"r1": "x"},
        vi.GRAPH_VERIFIED_AT: "2031-03-04 06:00:00.123",
    }
    assert world.wrote()[-1] == (NS, vi.METHOD, target)
    scope = _scope(answer)
    assert (scope.configured, scope.serving, scope.phase, scope.reason) == (
        target,
        "hnsw",
        "queued",
        "moving",
    )
    assert scope.refused == {}
    assert "serves until it passes" in scope.detail


async def test_a_move_from_a_stale_graph_keeps_none(world: World) -> None:
    """A graph no pass vouched for in the last ten minutes serves no search: a move away
    from it keeps nothing of it, and names the scan as what serves meanwhile."""
    world.indexed(vi.READY, age_s=vi.STAMP_FRESH_SECONDS + 60)
    world.row["build_written_at"] = datetime(2031, 3, 4, 6, 0, 0)

    await _set(vi.IVF)

    _table, _ns, _slot, value, detail, _actor = world.written[-2]
    assert (value, detail) == (vi.QUEUED, {"method": vi.IVF, vi.SERVING: vi.BRUTE_FORCE})


async def test_a_failed_move_keeps_the_method_it_moves_from_and_names_its_recall(
    world: World,
) -> None:
    """A move whose recall check failed keeps what it moved from serving, and the status
    names the check's recall and the floor it missed; setting it again queues it."""
    world.row.update(
        method=vi.IVF,
        build=vi.FAILED,
        build_detail=json.dumps(
            {
                "method": vi.IVF,
                vi.SERVING: "exact",
                "recall": 0.81,
                "reason": vi.RECALL_CHECK_FAILED,
            }
        ),
    )
    scope = _scope(await _status())
    assert (scope.configured, scope.serving, scope.phase, scope.reason, scope.recall) == (
        "ivf",
        "exact",
        "failed",
        vi.RECALL_CHECK_FAILED,
        0.81,
    )
    assert scope.detail == "The recall check measured 0.81 (needs 0.95); exact scan keeps serving."
    assert scope.generation is None

    answer = await _set(vi.IVF)
    assert answer.changed
    _table, _ns, _slot, value, detail, _actor = world.written[-1]
    assert (value, detail) == (vi.QUEUED, {"method": vi.IVF, vi.SERVING: "exact"})


async def test_a_scan_is_never_refused_by_a_deployment_state(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.indexed(vi.READY)
    world.version, world.weight = RuntimeError("down"), RuntimeError("down")
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)

    answer = await _set("codes_first")

    assert world.wrote() == [(NS, vi.BUILD, vi.QUEUED), (NS, vi.METHOD, "codes_first")]
    assert answer.dry_run is not None and answer.dry_run.org_share is None


async def test_a_write_waits_for_every_server_to_read_the_slots(world: World) -> None:
    """A dry run is answered; a write is refused with the fleet gate's one refusal."""
    world.fleet = False
    assert (await _set(dry_run=True)).changed is False
    with pytest.raises(OverloadedError) as refused:
        await _set()
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert world.written == []


async def test_a_graph_past_the_budget_names_the_setting_and_its_own_need(world: World) -> None:
    world.weight = budget.Weight(limit=GIB, deployment=GIB - MIB, org=0, own=0)
    refused = await _refused(world, ValidationError, "budget_exceeded")
    assert (
        VECTOR_BUDGET_SETTING in refused.message
        and "move another scope off a graph" in refused.message
    )
    need = reference.dry_run(
        "hnsw",
        reference.Scope("documents", "", 300_000, 0, WIDTH, "b1", 32, 0, 40, 0.2, None, 0, 0),
        budget=None,
        platform_admin=False,
        part_budget=2500,
        min_chunks=200_000,
        scan_rows=2_200_000,
        scan_setting="x",
        target_cluster_rows=10_000,
    ).memory_bytes
    assert rules.size(need) in refused.message
    # Nothing of the deployment's own use is named.
    assert rules.size(GIB - MIB) not in refused.message and "1023" not in refused.message


async def test_a_graph_past_the_orgs_share_names_its_setting(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.1)
    world.weight = budget.Weight(limit=10 * GIB, deployment=GIB, org=GIB, own=0)
    refused = await _refused(world, ValidationError, "org_share_exceeded")
    assert VECTOR_ORG_SHARE_SETTING in refused.message and "is 0.1)" in refused.message


@pytest.mark.parametrize("method", ["hnsw", "ivf"])
async def test_at_budget_zero_a_graph_or_clusters_are_switched_off(
    world: World, method: str
) -> None:
    world.weight = budget.Weight(limit=0, deployment=0, org=0, own=0)
    refused = await _refused(world, ValidationError, "budget_exceeded", method=method)
    assert refused.message == rules.SWITCHED_OFF
    assert "off a graph" not in refused.message


async def test_a_build_past_the_budget_is_no_refused_entry_of_the_status(world: World) -> None:
    """A budget refusal depends on the change: the status's `refused` holds the
    deployment states alone, and the set answers the 422."""
    world.weight = budget.Weight(limit=GIB, deployment=GIB, org=0, own=0)
    assert _scope(await _status()).refused == {}
    await _refused(world, ValidationError, "budget_exceeded")
    assert not hasattr(rules, "BUDGET_REFUSAL")


async def test_refused_holds_the_deployment_states_of_each_method(world: World) -> None:
    world.version = RuntimeError("down")
    assert _scope(await _status()).refused == {"hnsw": rules.VERSION_UNREAD}
    world.weight = RuntimeError("down")
    assert _scope(await _status()).refused == {
        "hnsw": rules.VERSION_UNREAD,
        "ivf": rules.BUDGET_UNREAD,
    }


async def test_a_namespace_whose_chunks_expire_takes_hnsw(world: World) -> None:
    """Index rows expire with their chunks: a chunk retention refuses nothing, and the
    status counts the chunks not past their expiry, the ones an index holds, while the
    coded copy counts every live chunk, which it holds until a TTL merge removes it."""
    world.ttl_days, world.chunks, world.expired = 30, 250_000, 1_000
    world.row.update(method="codes_first", build=vi.OFF, build_detail="{}")

    assert _scope(await _status()).refused == {}
    answer = await _set()

    assert answer.changed and world.wrote()[-1] == (NS, vi.METHOD, vi.HNSW)
    assert _scope(answer).rows == 249_000
    copy = answer.classes[0].vector_copy
    assert copy is not None and (copy.copied, copy.total) == (250_000, 250_000)


async def test_a_dry_run_says_when_the_graphs_rows_expire(world: World) -> None:
    """A graph of a namespace whose chunks expire warns that its rows expire with them,
    the window, the TTL merge grace and the audit period each in one unit; without a
    window no warning, and no grace is read."""
    world.ttl_days = 30
    answer = await _set(dry_run=True)

    assert answer.dry_run is not None
    [warning] = [w for w in answer.dry_run.warnings if w.code == "index_rows_expire"]
    assert warning.setting is None
    assert warning.text == reference.INDEX_ROWS_EXPIRE.format(
        window="30 days", grace="8 h", audit="1 h"
    )
    assert world.written == []

    world.ttl_days = 0
    answer = await _set(dry_run=True)
    assert answer.dry_run is not None
    assert "index_rows_expire" not in {w.code for w in answer.dry_run.warnings}
    world.ttl_days = 30
    answer = await _set("codes_first", dry_run=True)
    assert answer.dry_run is not None
    assert "index_rows_expire" not in {w.code for w in answer.dry_run.warnings}


def test_the_methods_and_scopes_are_closed() -> None:
    for word in ("HNSW", "", "graph"):
        with pytest.raises(pydantic.ValidationError):
            VectorSearchSetInput(org=ORG, namespace=NS, method=word)  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError):
        VectorSearchSetInput(org=ORG, namespace=NS, method="ivf", vector_class="files")  # type: ignore[arg-type]
    asked = VectorSearchSetInput(org=ORG, namespace=NS, method="ivf")
    assert (asked.vector_class, asked.scope, asked.dry_run) == ("documents", "", False)


# --- The dry run's shares ---


async def test_only_a_platform_admin_reads_the_deployments_share(world: World) -> None:
    world.weight = budget.Weight(limit=GIB, deployment=GIB * 9 // 10, org=0, own=0)
    # A small graph of its own, so the budget passes 80% and not 100%.
    world.chunks = 1000
    answer = await _set(dry_run=True)
    assert answer.dry_run is not None and answer.dry_run.deployment_share is None
    warned = {w.code: w for w in answer.dry_run.warnings}
    assert warned["budget_share"].text == reference.BUDGET_MOST
    assert not re.search(r"\d", warned["budget_share"].text)

    world.platform = True
    answer = await _set(dry_run=True)
    assert answer.dry_run is not None and answer.dry_run.deployment_share is not None
    warned = {w.code: w for w in answer.dry_run.warnings}
    assert re.search(r"\d+%", warned["budget_share"].text)
    assert warned["budget_share"].setting == VECTOR_BUDGET_SETTING


@pytest.mark.parametrize("rows", [1000, 0])
async def test_a_router_of_no_bytes_is_refused_by_a_budget_of_zero_alone(
    world: World, rows: int
) -> None:
    """An `ivf` scope below the class's threshold trains no router, so ready graphs past
    the budget refuse it nothing; a budget of 0 switches it off. So with a graph of no
    rows."""
    world.chunks = rows
    world.weight = budget.Weight(limit=GIB, deployment=2 * GIB, org=2 * GIB, own=0)
    dry = (await _set(vi.IVF, dry_run=True)).dry_run
    assert dry is not None and (dry.memory_bytes, dry.clusters) == (0, None)
    if not rows:
        assert (await _set(vi.HNSW, dry_run=True)).dry_run is not None
    world.weight = budget.Weight(limit=0, deployment=0, org=0, own=0)
    refused = await _refused(world, ValidationError, "budget_exceeded", method=vi.IVF)
    assert refused.message == rules.SWITCHED_OFF


async def test_a_change_to_clusters_counts_the_copy_tables_parts_alone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graph's parts are in another table than the coded copy's: a change to clusters
    adds the clusters' parts to the copy table's, whatever the graph table holds, and a
    graph built again replaces its own parts in its table."""
    monkeypatch.setattr(settings, "vector_method_threshold_documents", 100_000)
    world.row.update(method="codes_first", build=vi.OFF, build_detail="{}")
    world.parts = {**world.parts, "parts": 30}
    dry = (await _set(vi.IVF, dry_run=True)).dry_run
    assert dry is not None and dry.table_parts == world.table_parts + 8
    world.indexed(vi.FAILED, reason=vi.RECALL_CHECK_FAILED)
    dry = (await _set(vi.HNSW, dry_run=True)).dry_run
    assert dry is not None and dry.table_parts == world.table_parts - 30 + 1


async def test_a_set_reads_the_budget_and_the_deployment_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer of a set reuses the budget and the deployment states the set read, which
    no write changes, and a dry run, which answers its own class alone, reads no other
    class's presence. The deployment states are read only for a graph or clusters, or an
    answer that holds the documents class's refusals."""
    calls: list[str] = []
    weigh, present, version = (
        budget.weigh,
        methods.classes_present,
        preflight.oldest_replica_version,
    )

    def counted(name: str, read: Any) -> Any:
        async def call(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return await read(*args, **kwargs)

        return call

    monkeypatch.setattr(budget, "weigh", counted("weigh", weigh))
    monkeypatch.setattr(methods, "classes_present", counted("present", present))
    monkeypatch.setattr(preflight, "oldest_replica_version", counted("version", version))
    world.row["method"] = "codes_first"

    await _set(dry_run=True)
    assert calls == ["weigh", "version"]
    calls.clear()
    await _set()
    assert calls == ["weigh", "version", "present"]
    calls.clear()
    await _set("exact", vector_class="memory", dry_run=True)
    assert calls == ["weigh"]
    calls.clear()
    await _set("exact", vector_class="memory")
    assert calls == ["weigh", "present", "version"]


async def test_a_write_that_fails_part_way_drops_the_cached_state(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each row is live once written: a set whose `method` write fails after its build
    row was written drops the process's cached state all the same, so the next read
    plans from the rows the table holds."""
    forgotten: list[tuple[vi.IndexSpec, str]] = []

    async def down(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(index_state, "forget", lambda spec, org: forgotten.append((spec, org)))
    monkeypatch.setattr(index_state, "write_method", down)
    world.row["method"] = "codes_first"

    with pytest.raises(RuntimeError):
        await _set()

    assert world.wrote() == [(NS, vi.RESET, ""), (NS, vi.BUILD, vi.QUEUED)]
    assert forgotten == [(DOCUMENT_INDEX, ORG)]


async def test_a_set_reads_the_state_with_sequential_consistency(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan reads the scope's rows now, and the answer of a write the rows it wrote,
    each with sequential consistency: a call rarely lands on the replica that took the
    write before it. A set planned from an older row would answer `changed: false` and
    write nothing."""
    from server.core import ch

    reads: list[bool] = []

    async def read_state(spec: vi.IndexSpec, org: str, **_: Any) -> list[dict[str, Any]]:
        reads.append(sequential_reads_active())
        held = world.values(spec).items()
        return [{"namespace": n, "slot": k, "value": v, "detail": "{}"} for (n, k), v in held]

    monkeypatch.setattr(index_state, "slot_values", _SLOT_VALUES)
    monkeypatch.setattr(index_state, "fresh_slot_values", _FRESH_SLOT_VALUES)
    monkeypatch.setattr(index_state, "namespace_slots", _NAMESPACE_SLOTS)
    monkeypatch.setattr(index_state, "read_state", read_state)
    monkeypatch.setattr(ch, "get_client", lambda: object())
    world.row["method"] = "codes_first"

    answer = await _set()

    assert answer.changed and _scope(answer).configured == "hnsw"
    assert len(reads) >= 2 and all(reads)


async def test_a_state_clickhouse_does_not_answer_refuses_the_set_with_its_error(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, in ClickHouse mode, the planner's read of a state the store did not
    answer is taken for a state with no rows or turned into another error: a set would
    plan from nothing. `fresh_slot_values` raises the client's own error, the cached
    `slot_values` reads the same failure as no state (None), and the set raises the error
    and writes no row."""
    from clickhouse_connect.driver.exceptions import OperationalError

    from server.core import ch

    failure = OperationalError("Error HTTPConnectionPool: connection refused")

    class Down:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
            raise failure

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(index_state, "slot_values", _SLOT_VALUES)
    monkeypatch.setattr(index_state, "fresh_slot_values", _FRESH_SLOT_VALUES)
    monkeypatch.setattr(index_state, "_default_client", lambda: Down())
    monkeypatch.setattr(ch, "get_client", lambda: object())
    assert not index_state.in_postgres(DOCUMENT_INDEX)

    with pytest.raises(OperationalError) as raised:
        await index_state.fresh_slot_values(DOCUMENT_INDEX, ORG)
    assert raised.value is failure
    assert await index_state.slot_values(DOCUMENT_INDEX, ORG) is None

    world.row["method"] = "codes_first"
    with pytest.raises(OperationalError) as refused:
        await _set()
    assert refused.value is failure
    assert world.written == []


# --- What the status lists ---


async def test_every_class_carries_its_default_and_the_present_ones_their_scopes(
    world: World,
) -> None:
    world.present = frozenset({"documents", "memory"})
    answer = await _status()

    assert [c.vector_class for c in answer.classes] == list(VECTOR_CLASSES)
    assert [c.default for c in answer.classes] == ["hnsw"] + ["codes_first"] * 6
    listed = {c.vector_class: [s.scope for s in c.scopes] for c in answer.classes}
    assert listed == {
        "documents": [""],
        "memory": [""],
        **{c: [] for c in VECTOR_CLASSES[2:]},
    }


async def test_an_empty_namespace_lists_no_scope_but_the_class_asked_for(world: World) -> None:
    world.present = frozenset()
    assert all(not c.scopes for c in (await _status()).classes)
    # A status that names a class answers that class alone, with its scopes.
    asked = await _status(vector_class="tracker")
    assert [(c.vector_class, [s.scope for s in c.scopes]) for c in asked.classes] == [
        ("tracker", [""])
    ]
    # An unread existence read lists every class's scopes: none is taken for empty.
    world.present = RuntimeError("down")
    world.slots_of("conversations")[(NS, "method/conversations/agent:bot-1")] = "exact"
    listed = {c.vector_class: [s.scope for s in c.scopes] for c in (await _status()).classes}
    assert listed["conversations"] == ["", "agent:bot-1"]
    assert all(listed[c] == [""] for c in VECTOR_CLASSES if c != "conversations")


async def test_a_status_that_names_a_class_reads_no_other_class(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status that names a class answers that class alone, with its scopes, and skips
    the read of which classes the namespace holds."""
    asked: list[str] = []

    async def classes_present(org: str, ns: str, **_: Any) -> frozenset[str]:
        asked.append(ns)
        return frozenset({"documents"})

    monkeypatch.setattr(methods, "classes_present", classes_present)
    answer = await _status(vector_class="memory")
    assert [(c.vector_class, [s.scope for s in c.scopes]) for c in answer.classes] == [
        ("memory", [""])
    ]
    assert asked == []
    # Without a class, the status reads it once.
    assert len((await _status()).classes) == len(VECTOR_CLASSES) and asked == [NS]


async def test_the_memory_chunk_index_rows_list_no_scope(world: World) -> None:
    """The memory chunk index keeps its own `build` row in the memory state, and follows
    the namespace's memory method: no setting names it, so the status lists no scope of
    it beside the memory scope that row's index follows."""
    world.memory_slots[(NS, vi.METHOD)] = vi.HNSW
    world.memory_slots[(NS, MEMORY_CHUNK_INDEX.slot(vi.BUILD))] = vi.READY
    answer = await _status(vector_class="memory")
    assert [(c.vector_class, [s.scope for s in c.scopes]) for c in answer.classes] == [
        ("memory", [""])
    ]


async def test_a_class_default_change_is_read_at_the_next_status(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `codes_first` class lists its tables whose column the last probe found without
    a codec."""
    codes_state.set_coded(
        {f"loom.{t}.{c}" for t, (cols, _) in CODED_TABLES.items() for c in cols}
        - {"loom.categories.embedding"}
    )
    try:
        answer = await _status()
    finally:
        codes_state.reset()
    assert {c.vector_class: c.exact_tables for c in answer.classes}["other"] == [
        "categories",
        "query_nodes",
    ]
    monkeypatch.setattr(settings, "vector_method_default_code", "exact")
    code = next(c for c in (await _status()).classes if c.vector_class == "code")
    assert (code.default, code.exact_tables) == ("exact", [])


async def test_the_status_has_no_flat_field(world: World) -> None:
    """Every fact of the documents status lives in its one home: the class or the
    scope."""
    world.indexed(vi.READY, dead=30, checked_recall=0.99, ready_at="2031-03-04 05:06:07.089")
    world.row["build_written_at"] = datetime(2031, 3, 4, 6, 0, 0)
    world.parts = {
        "parts": 3,
        "n": 300,
        "estimate": 9,
        "disk_bytes": 5678,
        "part_rows": [300],
        "partitions": 1,
    }
    answer = await _status()

    assert set(VectorSearchStatusOutput.model_fields) == {
        "classes",
        "can_change_defaults",
        "org_budget",
    }
    block = answer.classes[0]
    assert (block.embedding_model, block.embedding_dim) == (MODEL, WIDTH)
    scope = _scope(answer)
    assert (scope.configured, scope.serving, scope.phase, scope.reason) == (
        "hnsw",
        "hnsw",
        "ready",
        "",
    )
    assert (scope.rows, scope.indexed_rows, scope.dead_share, scope.parts) == (300_000, 300, 0.1, 3)
    assert (scope.storage_bytes, scope.recall, scope.partitions) == (5678, 0.99, 1)
    assert scope.built_at == datetime(2031, 3, 4, 5, 6, 7, 89000, tzinfo=UTC)
    assert scope.verified_at == datetime(2031, 3, 4, 6, 0, 0, tzinfo=UTC)


# --- The documents namespace-wide scope's reasons ---


async def test_a_graph_that_follows_the_class_default_waits_for_the_graph_minimum(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documents default is `hnsw`: a namespace that follows it with no graph asked
    for says its graph is built on its own past the graph minimum, or once its sources'
    first full listings end while the discovery's row lists it waiting, never that one is
    coming or ready, with no progress, build time, verification or recall from a build
    row an earlier graph left. Once a reset and a build row naming `hnsw` ask for it, the
    graph reports as a set one does."""
    scope = _scope(await _status())
    assert (scope.configured, scope.serving, scope.source, scope.phase) == (
        "hnsw",
        "codes_first",
        "default",
        "below_minimum",
    )
    assert scope.reason == rules.REASON_BELOW_MIN and scope.progress is None
    assert scope.detail == (
        "This namespace holds fewer chunks than a graph pays off from "
        "(knowledge_vector_index_min_chunks); compressed scan serves, and the graph is "
        "built on its own once the namespace passes that size."
    )
    world.waiting.add(NS)
    scope = _scope(await _status())
    assert (scope.reason, scope.phase) == (rules.REASON_BACKFILL_PENDING, "queued")
    assert scope.detail == (
        "This namespace is past the graph minimum (knowledge_vector_index_min_chunks); "
        "compressed scan serves until each of its sources has completed its first full "
        "listing, and the graph is built on its own then."
    )
    world.waiting.clear()
    world.parts = {**world.parts, "n": 123_456}
    for build in (vi.BUILDING, vi.READY):
        world.indexed(
            build, phase=vi.PHASE_FILL, checked_recall=0.99, ready_at="2031-03-04 05:06:07.089"
        )
        world.row.update(method=vi.DEFAULT, build_written_at=datetime(2031, 3, 4, 6, 0, 0))
        scope = _scope(await _status())
        assert (scope.reason, scope.serving, scope.phase, scope.progress) == (
            rules.REASON_BELOW_MIN,
            "codes_first",
            "below_minimum",
            None,
        ), build
        assert (scope.recall, scope.built_at, scope.verified_at) == (None, None, None), build
    # Asked for: the graph's own build row says what serves.
    world.indexed(vi.READY, method=vi.HNSW, checked_recall=0.99)
    world.row.update(method="")
    scope = _scope(await _status())
    assert (scope.configured, scope.source, scope.serving, scope.phase, scope.reason) == (
        "hnsw",
        "default",
        "hnsw",
        "ready",
        "",
    )
    assert scope.recall == 0.99
    # With every index switched off, that is what the status says.
    world.row.update(build_detail="{}")
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    scope = _scope(await _status())
    assert (scope.reason, scope.phase) == (rules.REASON_DISABLED, "below_minimum")


@pytest.mark.parametrize("method", ["", vi.DEFAULT])
async def test_clusters_that_follow_the_class_default_say_the_scope_is_scanned(
    world: World, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A search reads clusters only for a `method` row that names `ivf`: a scope that
    follows an `ivf` default is scanned, with no generation, clusters, recall or phase
    from the rows an earlier `ivf` method left."""
    monkeypatch.setattr(settings, "vector_method_default_documents", vi.IVF)
    measured = {"method": vi.IVF, "recall": 0.98, "recall_strict": 0.97}
    world.row.update(method=method, build=vi.CLUSTERING, build_detail=json.dumps(measured))
    world.slots[(NS, "generation")] = "3:a1"
    world.generation = [{"slot": "generation", "value": "3:a1", "detail": {"clusters": 220}}]
    scope = _scope(await _status())
    assert (scope.configured, scope.serving, scope.source, scope.phase) == (
        "ivf",
        "codes_first",
        "default",
        "queued",
    )
    assert scope.reason == rules.REASON_DEFAULT_NOT_BUILT and scope.progress is None
    assert (scope.generation, scope.clusters, scope.recall, scope.ivf) == (None, None, None, None)
    assert scope.detail == (
        "No build begins for a scope that follows the class default, IVF; compressed scan "
        "serves until IVF is set for it."
    )
    # With every index switched off, a set of `ivf` begins no build either.
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    scope = _scope(await _status())
    assert (scope.reason, scope.serving, scope.phase) == (
        rules.REASON_DISABLED,
        "codes_first",
        "queued",
    )
    assert scope.detail.startswith("Graph and cluster indexes are switched off")


async def test_a_move_to_the_clusters_default_keeps_the_graph_serving_until_it_passes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleared override while the documents default is `ivf` is a move to `ivf`: until
    its check passes, the status names the graph it keeps serving and the move's phase,
    never the scan a scope that follows the default reads once the move passed; a failed
    one names its recall while the graph still serves."""
    monkeypatch.setattr(settings, "vector_method_default_documents", vi.IVF)
    moving = {
        "method": vi.IVF,
        vi.SERVING: vi.HNSW,
        "reset": 7,
        "model": MODEL,
        "width": WIDTH,
        vi.GRAPH: {"rows": 900, "estimate": 2560},
    }
    world.row.update(method=vi.DEFAULT, build=vi.QUEUED, build_detail=json.dumps(moving))
    scope = _scope(await _status())
    assert (scope.configured, scope.source, scope.serving, scope.phase, scope.reason) == (
        "ivf",
        "default",
        "hnsw",
        "queued",
        "moving",
    )

    failed = {**moving, "recall": 0.81, "reason": vi.RECALL_CHECK_FAILED}
    world.row.update(build=vi.FAILED, build_detail=json.dumps(failed))
    scope = _scope(await _status())
    assert (scope.serving, scope.phase, scope.reason, scope.recall) == (
        "hnsw",
        "failed",
        vi.RECALL_CHECK_FAILED,
        0.81,
    )
    assert scope.detail == "The recall check measured 0.81 (needs 0.95); HNSW keeps serving."


def _default_search() -> search.HybridSearchQuery:
    """The vector leg of a search that sets no field but its query."""
    return search.HybridSearchQuery(
        org=ORG,
        namespaces=(NS,),
        embedding_model=MODEL,
        query_vec=[0.0] * WIDTH,
        top_k=knowledge_search.default_vector_leg_rows(ORG, NS),
    )


@pytest.mark.parametrize(
    ("build", "over", "reason", "phase"),
    [
        (vi.READY, {}, "", "ready"),
        (vi.READY, {"age_s": 601}, "unverified", "ready"),
        (vi.READY, {"estimate": vi.RESCORING_BOUND_ROWS}, "merging", "ready"),
        (vi.READY, {"model": "another"}, "building", "ready"),
        (vi.BUILDING, {"phase": vi.PHASE_FILL}, "building", "building"),
        (vi.FAILED, {"reason": vi.CACHE_TOO_SMALL}, "held", "held"),
        (vi.HELD, {"reason": vi.REASON_BUDGET, "limit": "x"}, "held", "held"),
        (vi.QUEUED, {"limit": "x"}, "queued", "queued"),
    ],
)
async def test_the_scope_serves_the_graph_when_the_read_path_does(
    world: World, build: str, over: dict[str, Any], reason: str, phase: str
) -> None:
    """The scope serves `hnsw` when the search's own plan reads the graph for a search
    that sets only its query, and the reason is that plan's, in the status's words."""
    world.indexed(build, **over)
    plan = await vector_index_read.plan(_default_search(), object())

    scope = _scope(await _status())

    assert (scope.serving == "hnsw") is (plan.leg(NS).method == "hnsw") is (reason == "")
    assert (scope.reason, scope.phase) == (reason, phase)
    assert scope.detail == rules.detail(reason, serving=scope.serving, limit=over.get("limit", ""))
    assert scope.budget_limit == over.get("limit", "")


_SERVING_GRAPH = {vi.SERVING: vi.HNSW, vi.GRAPH: {"rows": 290_000, "estimate": 2560}}


@pytest.mark.parametrize(
    ("phase", "serving", "indexed", "progress"),
    [
        # Before its drop runs, a build has copied nothing, whatever either table holds.
        (vi.PHASE_DROP, {}, 290_000, 0),
        (vi.PHASE_DROP, _SERVING_GRAPH, 290_000, 0),
        (vi.PHASE_FILL, {}, 7, 41),
        (vi.PHASE_VERIFY, {}, 7, 41),
        # A worn rebuild keeps its old graph in the index table until the swap.
        (vi.PHASE_FILL, _SERVING_GRAPH, 290_000, 41),
        (vi.PHASE_MATERIALIZE, _SERVING_GRAPH, 290_000, 41),
        (vi.PHASE_REPLACE, _SERVING_GRAPH, 290_000, 41),
        # From the swap on, the index table holds the build's rows.
        (vi.PHASE_CATCH_UP, {}, 290_000, 96),
    ],
)
async def test_a_build_reports_its_progress_in_whole_percent(
    world: World, phase: str, serving: dict[str, Any], indexed: int, progress: int
) -> None:
    """A build counts the rows it copied: none before its drop runs, the staging table's
    from its fill until its swap, whatever the index table holds meanwhile, and the
    index table's from then on."""
    world.indexed(vi.BUILDING, phase=phase, staging=True, **serving)
    world.parts = {**world.parts, "n": indexed}
    world.staged = 123_456
    scope = _scope(await _status())
    assert scope.progress == progress and str(progress) not in scope.detail


@pytest.mark.parametrize(
    ("held", "reason"),
    [
        (copy_freshness.Withheld(unread=frozenset({NS})), "filtered"),
        (copy_freshness.Withheld(pairs=frozenset({("other", "s1")})), ""),
    ],
)
async def test_a_withheld_source_is_the_reason_of_a_ready_graph(
    world: World, monkeypatch: pytest.MonkeyPatch, held: copy_freshness.Withheld, reason: str
) -> None:
    world.indexed(vi.READY)

    async def withheld(org: str, namespaces: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return held

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    scope = _scope(await _status())
    assert (scope.reason, scope.serving == "hnsw") == (reason, not reason)


async def test_a_graph_of_another_width_than_the_embedders_is_not_served(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.indexed(vi.READY)
    assert _scope(await _status()).serving == "hnsw"

    class Narrow(Embedder):
        dim = WIDTH // 3

    monkeypatch.setattr(option, "get_embedder", lambda: Narrow())
    vector_index_read.reset_skips()
    scope = _scope(await _status())
    assert (scope.serving, scope.reason, scope.verified_at) == ("codes_first", "building", None)


async def test_the_budget_at_zero_reports_the_graph_switched_off(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    world.weight = budget.Weight(0, 0, 0, 0)
    world.indexed(vi.READY)

    answer = await _status()

    scope = _scope(answer)
    assert (scope.serving, scope.reason) == ("codes_first", "disabled")
    assert scope.detail == rules.detail("disabled", serving="codes_first")
    assert answer.org_budget is not None and answer.org_budget.memory_share is None


async def test_a_failed_recall_check_names_the_measure_and_the_serving_method(world: World) -> None:
    world.indexed(vi.FAILED, reason=vi.RECALL_CHECK_FAILED, checked_recall=0.912)
    scope = _scope(await _status())
    assert scope.reason == vi.RECALL_CHECK_FAILED
    assert scope.detail == (
        "The recall check measured 0.91 (needs 0.95); compressed scan keeps serving."
    )


async def test_a_failed_graph_mutation_names_the_mutation_and_the_set_that_retries_it(
    world: World,
) -> None:
    world.indexed(vi.FAILED, reason=vi.MATERIALIZE_FAILED)
    scope = _scope(await _status())
    assert (scope.serving, scope.phase, scope.reason) == (
        "codes_first",
        "failed",
        vi.MATERIALIZE_FAILED,
    )
    assert scope.detail == (
        "ClickHouse could not build the graph: the mutation that builds it was killed or "
        "still failed an hour after it was created (system.mutations says why); compressed "
        "scan keeps serving. Setting HNSW again builds the graph again."
    )


@pytest.mark.parametrize("reason", vi.GRAPH_FAIL_REASONS)
async def test_a_failed_rebuild_whose_old_graph_still_serves_says_why_it_failed(
    world: World, reason: str
) -> None:
    """A worn rebuild that failed keeps the graph it was to replace serving for an audit
    period from its start: the scope serves that graph, failed, with the reason."""
    world.row["graph_verified_at_age_ms"] = 20_000
    world.indexed(
        vi.FAILED,
        reason=reason,
        checked_recall=0.912,
        serving=vi.HNSW,
        graph={"estimate": 2560, "rows": 300_000},
    )
    scope = _scope(await _status())
    assert (scope.serving, scope.phase, scope.reason) == ("hnsw", "failed", reason)
    assert "; HNSW keeps serving." in scope.detail


async def test_a_held_rebuild_whose_old_graph_still_serves_names_what_holds_it(
    world: World,
) -> None:
    """A worn rebuild held for the memory budget keeps the graph it is to replace
    serving: the scope serves that graph, held, with the sentence and the setting that
    hold the rebuild."""
    limit = "vector_index_memory_budget_bytes"
    world.row["graph_verified_at_age_ms"] = 20_000
    world.indexed(
        vi.HELD,
        reason=vi.REASON_BUDGET,
        limit=limit,
        serving=vi.HNSW,
        graph={"estimate": 2560, "rows": 300_000},
    )
    scope = _scope(await _status())
    assert (scope.serving, scope.phase, scope.reason, scope.budget_limit) == (
        "hnsw",
        "held",
        vi.HELD,
        limit,
    )
    assert scope.detail == rules.detail(vi.HELD, serving="hnsw", limit=limit)
    assert scope.detail.startswith("The build is held: its loaded bytes would pass")


async def test_a_row_of_the_release_before_reports_the_namespaces_own_model(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that failed for the index cache under the release before records the sum
    of every org's graphs: the status reports the block model of the namespace's own
    parts in its place."""
    deployment = 9_876_543_210
    world.indexed(vi.FAILED, reason=vi.CACHE_TOO_SMALL, cache_bytes=1000, graph_bytes=deployment)
    world.parts = {**world.parts, "parts": 2, "n": 500, "part_rows": [300, 200]}
    monkeypatch.setattr(budget, "graph_model_bytes", lambda rows, dim: 4321)

    scope = _scope(await _status())

    assert (scope.memory_bytes, scope.memory_counted_by) == (4321, budget.BLOCK_CAPACITY)
    assert str(deployment) not in (await _status()).model_dump_json()


# --- ivf ---


async def test_an_ivf_scope_read_as_one_cluster_says_so(world: World) -> None:
    world.row.update(
        method=vi.IVF,
        build=vi.READY,
        build_detail=json.dumps({"method": vi.IVF, "reason": "one_cluster"}),
    )
    scope = _scope(await _status())
    assert (scope.configured, scope.serving, scope.phase) == ("ivf", "ivf", "ready")
    assert (scope.generation, scope.clusters, scope.reason) == (0, None, "one_cluster")
    assert "2,200,000 rows (vector_method_threshold_documents)" in scope.detail


async def test_an_ivf_scope_reports_its_generation_and_band(world: World) -> None:
    world.row.update(method=vi.IVF, build=vi.READY, build_detail=json.dumps({"method": vi.IVF}))
    served = {
        "clusters": 220,
        "probes": 128,
        "codes_multiplier": 100,
        "fresh_rows": 12,
        "recall": 0.97,
        "recall_strict": 0.96,
    }
    world.generation = [
        {"slot": "generation", "value": "3:a1", "detail": served},
        {"slot": "table/documents", "value": "loom.chunk_ivf", "detail": {"band": 64}},
    ]
    scope = _scope(await _status())
    assert (scope.generation, scope.clusters, scope.recall, scope.fresh_rows) == (3, 220, 0.97, 12)
    assert scope.partitions == 8 and scope.memory_bytes == 220 * WIDTH * 4
    assert scope.ivf is not None
    assert (scope.ivf.probes, scope.ivf.codes_multiplier, scope.ivf.band) == (128, 100, 64)
    assert scope.ivf.checked_recall_strict == 0.96 and scope.detail == ""


async def test_an_ivf_scope_reports_when_its_upkeep_is_due(world: World) -> None:
    """The upkeep is due with an oversized cluster, or a cluster a delete took rows from
    that is not re-centred yet."""
    world.row.update(method=vi.IVF, build=vi.READY, build_detail=json.dumps({"method": vi.IVF}))
    served = {"clusters": 4, "fresh_rows": 12, "trained_at": "2026-05-01 00:00:00.000"}
    counted = {"fresh_rows": 40, "oversized": 0, "counted_at": "2026-05-01 01:00:00.000"}
    upkeep = {"slot": "maintenance", "value": "", "detail": counted}
    recentre = {"slot": "recentre", "value": "", "detail": {}}
    world.generation = [{"slot": "generation", "value": "3:a1", "detail": served}, upkeep, recentre]
    world.oldest = 3
    scope = _scope(await _status())
    assert (scope.fresh_rows, scope.recentre_due) == (40, False)
    counted["oversized"] = 1
    assert _scope(await _status()).recentre_due is True
    counted["oversized"], recentre["value"] = 0, "[7]"
    assert _scope(await _status()).recentre_due is True


async def test_an_ivf_scope_a_user_erasure_emptied_reports_no_recall(world: World) -> None:
    """A user erasure empties the `generation` row and leaves the build `ready` until the
    next pass: its recall was measured on the deleted generation, so none is reported.
    A failed check's recall is reported over the same row."""
    measured = {"method": vi.IVF, "recall": 0.981, "recall_strict": 0.975}
    world.row.update(method=vi.IVF, build=vi.READY, build_detail=json.dumps(measured))
    world.generation = [{"slot": "generation", "value": "", "detail": {"ids": [1, 4]}}]
    scope = _scope(await _status())
    assert scope.ivf is not None and (scope.generation, scope.phase) == (0, "ready")
    assert (scope.recall, scope.ivf.checked_recall_strict) == (None, None)

    failed = {**measured, "reason": vi.RECALL_CHECK_FAILED}
    world.row.update(build=vi.FAILED, build_detail=json.dumps(failed))
    scope = _scope(await _status())
    assert scope.ivf is not None and (scope.recall, scope.ivf.checked_recall_strict) == (
        0.981,
        0.975,
    )


@pytest.mark.parametrize(
    ("build", "detail", "reason", "said"),
    [
        (vi.FAILED, {"reason": vi.RECALL_CHECK_FAILED}, vi.RECALL_CHECK_FAILED, "recall check"),
        (vi.FAILED, {"reason": vi.DELETES_UNAPPLIED}, vi.DELETES_UNAPPLIED, "for an hour"),
        (vi.VERIFYING, {"unapplied_deletes": 1200}, "deletes_pending", "apply 1,200 deletes"),
        (vi.CLUSTERING, {"unapplied_deletes": 8}, "deletes_pending", "apply 8 deletes"),
        (vi.CLUSTERING, {}, "", ""),
    ],
)
async def test_an_ivf_build_says_why_it_failed_or_what_it_waits_for(
    world: World, build: str, detail: dict[str, Any], reason: str, said: str
) -> None:
    world.row.update(
        method=vi.IVF, build=build, build_detail=json.dumps({"method": vi.IVF, **detail})
    )
    scope = _scope(await _status())
    assert (scope.phase, scope.reason) == (build, reason)
    assert said in scope.detail and bool(scope.detail) == bool(said)


async def test_a_failed_ivf_build_says_what_its_searches_read(world: World) -> None:
    """A failed retrain leaves the generation that served: the sentence names it, and a
    namespace that served none is read as one cluster."""
    failed = {"method": vi.IVF, "reason": vi.RECALL_CHECK_FAILED, "recall": 0.81}
    world.row.update(method=vi.IVF, build=vi.FAILED, build_detail=json.dumps(failed))
    scope = _scope(await _status())
    assert scope.detail.endswith("searches read its coded copy as one cluster.")

    world.generation = [{"slot": "generation", "value": "3:a1", "detail": {"clusters": 220}}]
    scope = _scope(await _status())
    assert scope.generation == 3
    assert scope.detail == (
        f"The clusters' recall check measured 0.81 (needs {vi.RECALL_FLOOR_METHOD:.2f}); "
        "searches read the clusters of generation 3."
    )


async def test_a_scope_of_another_method_has_no_ivf_block(world: World) -> None:
    world.row["method"] = "codes_first"
    assert _scope(await _status()).ivf is None


# --- The coded copy ---


def _copy_row(value: str, **detail: Any) -> dict[str, Any]:
    return {"slot": "copy/documents", "value": value, "detail": detail}


async def test_the_copy_lives_on_its_class_ready_with_the_namespaces_rows(world: World) -> None:
    """Every chunk vector of the namespace is in its copy: the block says `ready` and
    counts the live chunk rows, with the times its row of the serving model records."""
    world.generation = [
        _copy_row(
            vi.READY,
            model=MODEL,
            started_at="2026-12-01 10:00:00.000",
            ready_at="2026-12-01 11:00:00.000",
        )
    ]
    block = (await _status()).classes[0].vector_copy
    assert block is not None
    assert (block.state, block.copied, block.total, block.progress) == (
        vi.READY,
        world.chunks,
        world.chunks,
        100,
    )
    assert block.started_at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert block.ready_at == datetime(2026, 12, 1, 11, tzinfo=UTC)
    assert block.reason == ""


async def test_a_copy_counted_for_another_model_has_no_times_and_none_without_rows(
    world: World,
) -> None:
    world.generation = [_copy_row(vi.READY, model="other", started_at="2026-12-01 10:00:00.000")]
    block = (await _status()).classes[0].vector_copy
    assert block is not None and (block.state, block.total) == (vi.READY, world.chunks)
    assert block.started_at is None and block.ready_at is None
    world.chunks = 0
    assert (await _status()).classes[0].vector_copy is None


# --- The org's budget ---


async def test_org_budget_is_an_admins_and_sums_the_orgs_graphs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_index_memory_org_share_max", 0.5)
    world.weight = budget.Weight(limit=10 * GIB, deployment=8 * GIB, org=2 * GIB, own=0)
    answer = await _status()
    assert answer.org_budget is not None and answer.org_budget.memory_share == 0.4
    assert answer.org_budget.parts_share is None
    world.admin = False
    assert (await _status()).org_budget is None
    world.admin, world.weight = True, RuntimeError("down")
    assert (await _status()).org_budget is None


async def test_weigh_sums_the_orgs_graphs_of_every_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """The budget reads one sum per index of the deployment, the org's and the
    namespace's: another org's graphs count toward the deployment alone."""
    from server.core.vectors.index import state as index_state

    held = {
        DOCUMENT_INDEX.index_table: vi.HeldBytes(deployment=10, org=4, namespace=1),
        MEMORY_INDEX.index_table: vi.HeldBytes(deployment=6, org=2, namespace=2),
    }

    async def graph_bytes_held(spec: vi.IndexSpec, org: str, ns: str, **_: Any) -> vi.HeldBytes:
        return held[spec.index_table]

    async def limit_bytes(**_: Any) -> int:
        return 100

    monkeypatch.setattr(index_state, "graph_bytes_held", graph_bytes_held)
    monkeypatch.setattr(budget, "limit_bytes", limit_bytes)
    weight = await budget.weigh(
        ORG, NS, DOCUMENT_INDEX.index_table, specs=(DOCUMENT_INDEX, MEMORY_INDEX)
    )
    assert weight == budget.Weight(limit=100, deployment=16, org=6, own=1)
    assert rules.memory_share(100, 0.5, weight.org) == 0.12
    assert rules.memory_share(0, 0.5, weight.org) is None


# --- The sentences ---


def _placeholders(template: str) -> set[str]:
    return {f for _, f, _, _ in string.Formatter().parse(template) if f}


_TEMPLATES = [
    *rules.DETAIL.values(),
    *rules.IVF_FAILED.values(),
    rules.QUEUED_FOR_PASS,
    rules.HELD_UNNAMED,
    rules.HELD_FOR_SLOT,
    rules.INVALID_SCOPE,
    rules.METHOD_UNAVAILABLE,
    rules.BUDGET_EXCEEDED,
    rules.SWITCHED_OFF,
    rules.ORG_SHARE_EXCEEDED,
    rules.VERSION_UNREAD,
    rules.RESERVED,
    rules.BUDGET_UNREAD,
    reference.BELOW_MIN_SIZE,
    reference.BUDGET_SHARE,
    reference.BUDGET_MOST,
    reference.ORG_SHARE,
    reference.PART_BUDGET,
    reference.COLD_LOAD,
    reference.NO_REFERENCE,
    rules.ONE_CLUSTER,
    reference.SCOPED_GRAPH,
    reference.DEFAULT_NOT_BUILT,
    reference.INDEX_ROWS_EXPIRE,
]
_METHOD_ID = re.compile(r"codes_first|\bhnsw\b|\bivf\b")


@pytest.mark.parametrize("method", ["exact", "codes_first", "hnsw", "ivf"])
def test_no_sentence_names_a_method_by_its_id(method: str) -> None:
    for template in _TEMPLATES:
        facts = {f: "x" for f in _placeholders(template)}
        for key in ("serving", "configured", "method", "default"):
            if key in facts:
                facts[key] = rules.words(method)
        text = template.format_map(facts)
        assert not _METHOD_ID.search(text), text


def test_every_reason_a_scope_can_carry_has_its_sentence() -> None:
    reasons = set(methods.Reason.__args__)  # type: ignore[attr-defined]
    reasons |= {
        vi.SKIP_BUILDING,
        vi.SKIP_MERGING,
        vi.SKIP_PAGE_SIZE,
        vi.SKIP_FILTERED,
        vi.SKIP_UNVERIFIED,
        vi.RECALL_CHECK_FAILED,
        vi.MATERIALIZE_FAILED,
        vi.QUEUED,
        vi.HELD,
        rules.REASON_ERASURE,
        rules.REASON_FLEET,
        rules.REASON_DISABLED,
        rules.REASON_DEFAULT_NOT_BUILT,
        vector_ivf_build.ONE_CLUSTER,
        vi.DELETES_UNAPPLIED,
        rules.REASON_DELETES_PENDING,
    }
    for reason in reasons:
        assert rules.detail(reason, serving="codes_first", limit="x"), reason
    # A failed `ivf` build's reason also has the sentence that says what its searches read.
    for reason in rules.IVF_FAILED:
        assert rules.detail(reason, read="x").endswith("; searches read x."), reason


@pytest.mark.parametrize(
    ("limit", "said"),
    [
        ("vector_index_memory_budget_bytes", "its loaded bytes would pass"),
        ("vector_index_builds_in_flight", "fit the vector index memory budget"),
        ("", "queued for the index worker's next pass"),
    ],
)
def test_a_waiting_builds_sentence_says_what_holds_it(limit: str, said: str) -> None:
    reason = vi.QUEUED if not limit else vi.HELD
    assert said in rules.detail(reason, serving="codes_first", limit=limit)


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(45, "45 s"), (12 * 60, "12 min"), (4 * 3600, "4 h"), (7 * 86400, "7 days"), (86400, "1 day")],
)
def test_a_duration_is_one_rounded_unit(seconds: int, text: str) -> None:
    assert rules.duration_text(seconds) == text


def test_a_reason_names_what_keeps_a_graph_from_serving(world: World) -> None:
    world.indexed(vi.READY)
    index = vi.index_state({**world.row, "reset_pending": 1})
    said = rules.not_serving(
        index, vi.SKIP_UNVERIFIED, disabled=False, fleet_ready=True, below_age_ms=None
    )
    assert said == "erasure"
    assert rules.not_serving(index, "", disabled=False, fleet_ready=True, below_age_ms=None) == ""


# --- Each replica's hold of the graphs ---

_RESTARTED = {"at": 1_700_000_100.0, "cold": False, "ms": 41_500}
_WARM_ON_TWO = {vi.WARM: {"ch-b": {"at": 1_700_000_000.0, "cold": False}, "ch-a": _RESTARTED}}


def _two_replicas(monkeypatch: pytest.MonkeyPatch, reps: Any) -> None:
    """The real gate, over the replicas `reps` (None: the read failed)."""

    async def replicas(*, ch: Any = None) -> Any:
        return reps

    monkeypatch.setattr(warm, "replicas", replicas)
    monkeypatch.setattr(warm, "is_warm", _IS_WARM)


async def test_the_scope_lists_each_replica_by_place_or_by_host_for_a_platform_admin(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every replica in host-name order, warm with when and its load time after a
    restart. Host names are the deployment's: a platform admin reads them, anyone else
    each replica's place."""
    from tests.unit.principals import acting_as, principal

    reps = (warm.ReplicaStart("ch-a", 1_699_999_000.0), warm.ReplicaStart("ch-b", 1.0))
    _two_replicas(monkeypatch, reps)
    world.indexed(vi.READY, **_WARM_ON_TWO)

    with acting_as(principal("viewer", org=ORG, namespaces=[NS])):
        scope = _scope(await _status())
    assert (scope.serving, scope.phase, scope.reason) == ("hnsw", "ready", "")
    assert [(r.replica, r.warm, r.warmup_seconds) for r in scope.replicas] == [
        ("1", True, 41.5),
        ("2", True, None),
    ]
    assert scope.replicas[0].warmed_at == datetime.fromtimestamp(1_700_000_100, UTC)

    with acting_as(principal("platform_admin", org="*", namespaces=["*"])):
        scope = _scope(await _status())
    assert [r.replica for r in scope.replicas] == ["ch-a", "ch-b"]


@pytest.mark.parametrize(
    ("reps", "expected"),
    [
        # ch-b restarted after its warm-up
        (("ch-a", 1_699_999_000.0, "ch-b", 1_700_000_050.0), [("1", True), ("2", False)]),
        # a third replica never warmed
        (("ch-a", 1.0, "ch-b", 1.0, "ch-c", 1.0), [("1", True), ("2", True), ("3", False)]),
        # the replicas could not be read: the recorded ones, none of them warm
        (None, [("1", False), ("2", False)]),
    ],
)
async def test_a_replica_that_has_not_loaded_the_graphs_holds_the_scope_warming(
    world: World, monkeypatch: pytest.MonkeyPatch, reps: Any, expected: list[Any]
) -> None:
    """A ready graph a search would read but for a cold replica is in phase `warming`,
    with the reason's sentence, and the replica that is not warm is named."""
    starts = None
    if reps is not None:
        starts = tuple(warm.ReplicaStart(reps[i], reps[i + 1]) for i in range(0, len(reps), 2))
    _two_replicas(monkeypatch, starts)
    world.indexed(vi.READY, **_WARM_ON_TWO)

    scope = _scope(await _status())

    assert (scope.serving, scope.phase, scope.reason) == (
        "codes_first",
        "warming",
        rules.REASON_WARMING,
    )
    assert scope.detail == rules.detail(rules.REASON_WARMING, serving="codes_first")
    assert [(r.replica, r.warm) for r in scope.replicas] == expected


@pytest.mark.parametrize(
    ("reps", "noted"),
    [
        (None, ["knowledge: vector_replicas_unread"]),
        ((warm.ReplicaStart("ch-a", 1.0), warm.ReplicaStart("ch-b", 1.0)), []),
    ],
)
async def test_an_unread_replica_list_is_named_in_degraded(
    world: World, monkeypatch: pytest.MonkeyPatch, reps: Any, noted: list[str]
) -> None:
    """Fails when the status lists the recorded replicas, none warm, for a replica list it
    could not read without saying so in `degraded`, or notes a list it read."""
    _two_replicas(monkeypatch, reps)
    world.indexed(vi.READY, **_WARM_ON_TWO)
    degradations.begin()

    scope = _scope(await _status())

    assert [r.replica for r in scope.replicas] == ["1", "2"]
    assert degradations.current() == noted


async def test_a_rebuild_whose_old_graph_a_replica_has_not_loaded_keeps_its_phase(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The graph a worn rebuild keeps serving, cold on a replica, is read by no search:
    the scope names `warming` and keeps the rebuild's phase and progress."""
    restarted = (warm.ReplicaStart("ch-a", 1.0), warm.ReplicaStart("ch-b", 1_700_000_050.0))
    _two_replicas(monkeypatch, restarted)
    world.row["graph_verified_at_age_ms"] = 20_000
    world.indexed(vi.BUILDING, phase=vi.PHASE_FILL, staging=True, **_SERVING_GRAPH, **_WARM_ON_TWO)
    world.staged = 123_456

    scope = _scope(await _status())

    assert (scope.serving, scope.phase, scope.reason, scope.progress) == (
        "codes_first",
        "building",
        rules.REASON_WARMING,
        41,
    )
    assert [(r.replica, r.warm) for r in scope.replicas] == [("1", True), ("2", False)]


async def test_a_graph_no_search_can_read_lists_no_replicas(world: World) -> None:
    world.indexed(vi.BUILDING, phase=vi.PHASE_FILL, **_WARM_ON_TWO)

    scope = _scope(await _status())

    assert (scope.phase, scope.reason, scope.replicas) == ("building", "building", [])
