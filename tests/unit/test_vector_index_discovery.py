"""The build's discovery of the document namespaces past the graph minimum
(`server/knowledge/app/vector_index_discovery.py`): on clickhouse-local over the
production tables, and under the Postgres authority over its fake state table."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core import ch as ch_module
from server.core import org_registry
from server.core.vectors.index import budget, methods, pg_state
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES, VectorClass
from server.knowledge.app import vector_index_discovery as discovery
from server.knowledge.domain.sources import FIRST_FULL_KEY, KnowledgeSource
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import sources
from server.knowledge.store import vector_index as repo
from server.memory.app import class_index_build
from server.memory.app import vector_index_build as memory_vector_index_build
from server.memory.domain.vector_index import INDEX_SPECS, state_spec
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec
from tests.unit.clock_fake import ManualClock
from tests.unit.pg_state_fake import FakePg

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, MODEL = "acme", "m"
ACTOR = DOCUMENT_INDEX.actor
SHADOW, MIRROR = "big~derived", "acl-" + "0" * 24
QUEUED_DETAIL = {"method": vi.HNSW, vi.SERVING: "codes_first"}
# The budget's own weighing and the state's read of an org's builds, before a case's
# fixture replaces them.
WEIGH = budget.weigh
BUILD_STATES = index_state.org_build_states


class Sources:
    """The active sources of each namespace, and the sync state of each, by name: whether
    it records its first full listing. `fail` makes the state read raise. `weight` is
    the memory budget the discovery weighs graphs against, room for every graph unless a
    test sets one. `others` is the org's build states of the memory index and of each
    class index, whose state is ClickHouse's, and `graph_rows` the rows each of their
    graphs holds once built, by (class, namespace)."""

    def __init__(self) -> None:
        self.listed: dict[str, dict[str, bool]] = {}
        self.fail = False
        self.asked: list[list[str]] = []
        self.weight = budget.Weight(1 << 50, 0, 0, 0)
        self.others: dict[vi.IndexSpec, list[vi.IndexState]] = {}
        self.graph_rows: dict[tuple[str, str], int] = {}

    async def active_in(self, org: str, namespaces: list[str], **_: Any) -> list[KnowledgeSource]:
        assert org == ORG
        self.asked.append(list(namespaces))
        return [
            KnowledgeSource(org=org, namespace=ns, name=name, kind="web", source_id=f"{ns}/{name}")
            for ns in namespaces
            for name in self.listed.get(ns, {})
        ]

    async def states_of(
        self, org: str, ids: dict[tuple[str, str], str], **_: Any
    ) -> dict[tuple[str, str], dict[str, str]]:
        if self.fail:
            raise ConnectionError("down")
        out = {}
        for ns, name in ids:
            detail = {FIRST_FULL_KEY: "2031-06-01 00:00:00"} if self.listed[ns][name] else {}
            out[(ns, name)] = {"state_value": "", "detail": json.dumps(detail)}
        return out


@pytest.fixture(autouse=True)
def held(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Every org takes work, every live server runs the staging migration, the graph
    minimum is two chunks, and the sources and the budget are the test's."""
    discovery.reset()
    held = Sources()

    async def refused() -> list[str]:
        return []

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == vi.DEFAULT_GRAPH_MIGRATION
        return True

    async def width(spec: vi.IndexSpec, **_: Any) -> int:
        return 3

    async def weigh(org: str, ns: str, own_table: str, **_: Any) -> budget.Weight:
        assert (org, ns, own_table) == (ORG, methods.ORG_WIDE, DOCUMENT_INDEX.index_table)
        return held.weight

    async def build_states(spec: vi.IndexSpec, org: str, **kw: Any) -> list[vi.IndexState]:
        if spec != DOCUMENT_INDEX:
            return held.others.get(spec, [])
        return await BUILD_STATES(spec, org, **kw)

    async def memory_rows(org: str, namespace: str) -> int:
        assert org == ORG
        return held.graph_rows[("memory", namespace)]

    async def class_rows(cls: str, org: str, namespace: str) -> int:
        assert org == ORG
        return held.graph_rows[(cls, namespace)]

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(index_state, "declared_width", width)
    monkeypatch.setattr(budget, "weigh", weigh)
    monkeypatch.setattr(index_state, "org_build_states", build_states)
    monkeypatch.setattr(memory_vector_index_build, "graph_rows", memory_rows)
    monkeypatch.setattr(class_index_build, "graph_rows", class_rows)
    monkeypatch.setattr(settings, "knowledge_vector_index_min_chunks", 2)
    monkeypatch.setattr(sources, "active_sources_in", held.active_in)
    monkeypatch.setattr(sources, "read_states_of", held.states_of)
    yield held
    discovery.reset()
    index_state._cache.clear()


def _chunk(ns: str, idx: int, **over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": ns,
        "source_uri": "doc://a",
        "chunk_idx": idx,
        "content": f"chunk {idx}",
        "doc_version": 1,
        "embedding_model": MODEL,
        "embedding_dim": 3,
        "embedding": [0.5, 0.5, 0.5],
        **over,
    }


async def _deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """An org's chunks and its state: two chunks each in the namespaces past the minimum,
    one in `small`, a hidden one of the two in `hidden`, and another model's in `other`;
    an admin's scan in `set`, an admin's graph in `graph`, a graph a pass is dropping in
    `dropping`, and `off` and `queued` rows that ask for nothing in `off` and `stale`."""
    ch = KeptCH(
        tmp_path,
        ddl_less_vector_codec("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_vector_state"),
    )
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(discovery, "get_client", lambda: ch)
    past = ("bare", "listed", "pending", "set", "graph", "dropping", "off", "stale", SHADOW, MIRROR)
    rows = [_chunk(ns, i) for ns in past for i in (0, 1)]
    rows += [_chunk("small", 0), _chunk("hidden", 0), _chunk("hidden", 1, hidden=1)]
    rows += [_chunk("other", i, embedding_model="other") for i in (0, 1)]
    await ch.insert("loom.chunks", rows)
    spec = DOCUMENT_INDEX
    await index_state.write_method(spec, ORG, "set", vi.CODES_FIRST, actor="user:ada")
    await index_state.write_method(spec, ORG, "graph", vi.HNSW, actor="user:ada")
    drop = json.dumps({"phase": vi.PHASE_DROP})
    await index_state.write_build(spec, ORG, "dropping", vi.BUILDING, detail=drop, actor=ACTOR)
    await index_state.write_build(spec, ORG, "off", vi.OFF, detail="{}", actor=ACTOR)
    # A queued row of a namespace whose reset an erasure deleted: it asks for nothing.
    queued = json.dumps(QUEUED_DETAIL)
    await index_state.write_build(spec, ORG, "stale", vi.QUEUED, detail=queued, actor=ACTOR)
    await _marked(ORG)
    return ch


async def _marked(org: str) -> None:
    """The upgrade's marker of the org."""
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        methods.ORG_WIDE,
        methods.UPGRADE_SLOT,
        "done",
        detail="{}",
        actor=ACTOR,
    )


def _listed(waiting: list[str], over: list[str] | None = None) -> dict[str, list[str]]:
    """The detail of the org's row that lists `waiting` and `over`."""
    return {vi.WAITING: waiting, vi.OVER_BUDGET: over or []}


async def _rows(ch: KeptCH, slot: str) -> dict[str, tuple[str, dict[str, Any]]]:
    rows = await ch.query_all(
        "SELECT namespace, value, detail FROM loom.chunk_vector_state FINAL "
        "WHERE org = {org:String} AND slot = {slot:String}",
        {"org": ORG, "slot": slot},
    )
    return {r["namespace"]: (r["value"], json.loads(r["detail"])) for r in rows}


async def _pass() -> dict[str, int]:
    return await discovery.run_once(
        model=lambda: MODEL, check_stop=lambda: None, note_failure=_noted
    )


def _noted(e: BaseException, what: str) -> None:
    raise AssertionError(f"{what}: {e}")


@needs_clickhouse
async def test_the_discovery_queues_each_settled_namespace_past_the_minimum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: Sources
) -> None:
    """A namespace that follows the class default, holds the minimum's live chunks of the
    model and whose every active source has listed in full, or that has none, gets a
    reset with the reason `auto` and a `queued` row naming `hnsw`; the org's row lists
    the one whose source has not. A namespace under the minimum, counted past it only
    with its hidden or other model's chunks, with a method of its own or a build row of
    its own, a shadow and a mirror get nothing."""
    ch = await _deployment(tmp_path, monkeypatch)
    held.listed = {"listed": {"wiki": True, "drive": True}, "pending": {"wiki": True, "x": False}}

    assert await _pass() == {"discovery.orgs": 1, "discovery.queued": 4}

    queued = sorted(["bare", "listed", "off", "stale"])
    resets = await _rows(ch, vi.RESET)
    assert resets == dict.fromkeys(queued, ("", {"reason": vi.RESET_AUTO}))
    builds = await _rows(ch, vi.BUILD)
    for ns in queued:
        value, detail = builds[ns]
        assert value == vi.QUEUED and detail.items() >= QUEUED_DETAIL.items(), ns
        assert vi.QUEUED_AT in detail, ns
    assert builds["dropping"][0] == vi.BUILDING
    assert set(builds) == {*queued, "dropping"}
    assert await _rows(ch, methods.DISCOVERY_SLOT) == {"": ("done", _listed(["pending"]))}
    # Of the namespaces past the minimum, the sources of those it could queue were read.
    assert held.asked == [sorted(["bare", "listed", "off", "pending", "stale"])]

    values = await index_state.fresh_slot_values(DOCUMENT_INDEX, ORG)
    assert values.graphs == {*queued, "graph"} and values.waiting == {"pending"}
    found = {
        ns: methods.method_from(values, ns, "documents")
        for ns in ("bare", "pending", "small", "hidden")
    }
    assert {ns: (m.phase, m.reason) for ns, m in found.items()} == {
        "bare": ("queued", "not_built"),
        "pending": ("queued", "backfill_pending"),
        "small": ("below_minimum", "below_min_size"),
        "hidden": ("below_minimum", "below_min_size"),
    }

    # The org's row is an hour from due: the next pass reads no chunk, and this process
    # reads the orgs again only when it is.
    monkeypatch.setattr(repo, "namespace_sizes", _unread)
    assert await _pass() == {}
    monkeypatch.setattr(discovery, "due", _unread)
    assert await _pass() == {}


@needs_clickhouse
async def test_a_namespace_is_queued_once_its_last_source_has_listed_in_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: Sources
) -> None:
    """The discovery an hour later queues a namespace whose source finished its first full
    listing since, and lists none as waiting; a namespace it queued before asks for its
    graph and is not queued again."""
    ch = await _deployment(tmp_path, monkeypatch)
    held.listed = {"pending": {"x": False}}
    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(4, False)
    resets = await _rows(ch, vi.RESET)

    held.listed = {"pending": {"x": True}}
    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(1, False)

    assert await _rows(ch, methods.DISCOVERY_SLOT) == {"": ("done", _listed([]))}
    after = await _rows(ch, vi.RESET)
    assert after == {**resets, "pending": ("", {"reason": vi.RESET_AUTO})}


@needs_clickhouse
async def test_an_unread_source_state_queues_nothing_and_writes_no_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: Sources
) -> None:
    """Source states that cannot be read leave no namespace known to wait for its
    back-fill: the turn queues nothing and keeps the org's earlier row and its lists. The
    org is still due, and takes its turn again after `RETRY_SECONDS`, as one whose turn
    failed does."""
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(discovery.time, "monotonic", clock.monotonic)
    ch = await _deployment(tmp_path, monkeypatch)
    held.listed = {"listed": {"wiki": True}, "pending": {"x": False}}
    held.fail = True

    assert await _pass() == {"discovery.errors": 1}
    assert await _rows(ch, vi.RESET) == {}
    assert await _rows(ch, methods.DISCOVERY_SLOT) == {}
    clock.advance(discovery.RETRY_SECONDS - 1)
    assert await _pass() == {}

    held.fail = False
    clock.advance(1)
    assert await _pass() == {"discovery.orgs": 1, "discovery.queued": 4}
    assert await _rows(ch, methods.DISCOVERY_SLOT) == {"": ("done", _listed(["pending"]))}
    held.fail = True
    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(0, True)
    assert await _rows(ch, methods.DISCOVERY_SLOT) == {"": ("done", _listed(["pending"]))}


@needs_clickhouse
async def test_the_statements_count_the_namespaces_they_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every chunk row of the model counts towards the first read, hidden or not; only
    live visible ones towards the second. Mirrors and shadows are no namespace's."""
    await _deployment(tmp_path, monkeypatch)
    sized = await repo.namespace_sizes(ORG, model=MODEL, rows=2)
    assert sized == sorted(
        ["bare", "dropping", "graph", "hidden", "listed", "off", "pending", "set", "stale"]
    )
    assert await repo.namespace_sizes(ORG, model="other", rows=2) == ["other"]
    assert await repo.namespace_sizes(ORG, model=MODEL, rows=3) == []
    past = await repo.namespaces_past(ORG, ["hidden", "small", "bare"], model=MODEL, rows=2)
    assert past == {"bare": 2}
    assert await repo.namespaces_past(ORG, ["hidden", "small"], model=MODEL, rows=1) == {
        "hidden": 1,
        "small": 1,
    }
    assert await repo.namespaces_past(ORG, [], model=MODEL, rows=0) == {}


# --- When an org is due ---


@needs_clickhouse
async def test_an_org_is_due_with_its_upgrade_marker_and_an_hour_after_its_last_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org waits for the upgrade's marker; one discovered is due again an hour after
    its row, and with none due the wait is the time left of the soonest."""
    ch = KeptCH(tmp_path, ddl("chunk_vector_state"))
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(discovery, "get_client", lambda: ch)
    await _marked("a")
    await _marked("b")
    for org in ("b", "c"):  # `c` has no marker yet
        await index_state.write_slot(
            DOCUMENT_INDEX,
            org,
            methods.ORG_WIDE,
            methods.DISCOVERY_SLOT,
            discovery.DISCOVERED,
            detail="{}",
            actor=ACTOR,
        )

    found = await discovery.due()

    assert found is not None and found.orgs == ["a"]
    assert discovery.INTERVAL_SECONDS - 60 < found.wait_s <= discovery.INTERVAL_SECONDS


async def test_nothing_is_due_off_the_class_default_or_below_its_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the documents default not `hnsw`, or a live server below the gate of the
    graphs of the class default, no state is read and nothing is due."""
    monkeypatch.setattr(index_state, "slot_ages", _unread)
    monkeypatch.setattr(settings, "vector_method_default_documents", "codes_first")
    assert await discovery.due() is None
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")

    async def below(ch: Any, migration: int) -> bool:
        assert migration == vi.DEFAULT_GRAPH_MIGRATION > DOCUMENT_INDEX.staging_migration
        return False

    monkeypatch.setattr(machines, "fleet_at", below)
    assert await discovery.due() is None
    assert await _pass() == {}


# --- Under the Postgres authority ---


async def test_under_postgres_the_discovery_writes_the_rows_a_read_takes_for_a_graph(
    monkeypatch: pytest.MonkeyPatch, held: Sources
) -> None:
    """The reset, the queued row and the org's row land in Postgres, and the cached state
    reads the queued namespace as asking for its graph and the other as waiting."""
    db = FakePg(lambda: 1_000).install(monkeypatch)
    db.put(ORG, "graph", vi.METHOD, vi.HNSW)

    async def sized(org: str, *, model: str, rows: int, **_: Any) -> list[str]:
        assert (org, model, rows) == (ORG, MODEL, 2)
        return ["graph", "pending", "settled"]

    counted: list[tuple[list[str], int]] = []

    async def past(
        org: str, namespaces: list[str], *, model: str, rows: int, **_: Any
    ) -> dict[str, int]:
        assert (org, model) == (ORG, MODEL)
        counted.append((namespaces, rows))
        return dict.fromkeys(namespaces, 2)

    monkeypatch.setattr(repo, "namespace_sizes", sized)
    monkeypatch.setattr(repo, "namespaces_past", past)
    held.listed = {"pending": {"x": False}, "settled": {"y": True}}

    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(1, False)

    # The namespaces past the minimum, then the graph asked for that loads nothing yet,
    # which the budget weighs at its live chunks.
    assert counted == [(["pending", "settled"], 2), (["graph"], 1)]

    assert db.statements(pg_state.WRITE_RESET) == [pg_state.WRITE_RESET]
    assert db.rows[(ORG, "settled", vi.RESET)]["detail"] == {"reason": vi.RESET_AUTO}
    build = db.rows[(ORG, "settled", vi.BUILD)]
    assert build["value"] == vi.QUEUED and build["detail"].items() >= QUEUED_DETAIL.items()
    assert build["actor"] == ACTOR
    org_row = db.rows[(ORG, methods.ORG_WIDE, methods.DISCOVERY_SLOT)]
    assert (org_row["value"], org_row["detail"]) == ("done", _listed(["pending"]))
    values = await index_state.fresh_slot_values(DOCUMENT_INDEX, ORG)
    assert values.graphs == {"graph", "settled"} and values.waiting == {"pending"}
    # An embedding rebuild asks every graph to be built again, the class default's too.
    await index_state.request_reset_every_index(DOCUMENT_INDEX, vi.RESET_REEMBED, actor=ACTOR)
    reasons = {
        ns: r["detail"]["reason"] for (_, ns, slot), r in db.rows.items() if slot == vi.RESET
    }
    assert reasons == {"graph": vi.RESET_REEMBED, "settled": vi.RESET_REEMBED}


async def test_the_waiting_list_is_cut_at_its_bound(
    monkeypatch: pytest.MonkeyPatch, held: Sources
) -> None:
    db = FakePg().install(monkeypatch)
    names = [f"ns{i:04d}" for i in range(discovery.LISTED_MAX + 5)]

    async def sized(*_: Any, **__: Any) -> list[str]:
        return names

    async def past(org: str, namespaces: list[str], **_: Any) -> dict[str, int]:
        return dict.fromkeys(namespaces, 2)

    monkeypatch.setattr(repo, "namespace_sizes", sized)
    monkeypatch.setattr(repo, "namespaces_past", past)
    held.listed = {ns: {"x": False} for ns in names}

    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(0, False)

    listed = db.rows[(ORG, methods.ORG_WIDE, methods.DISCOVERY_SLOT)]["detail"][vi.WAITING]
    assert listed == names[: discovery.LISTED_MAX]


async def test_the_discovery_queues_the_graphs_the_memory_budget_fits_the_largest_first(
    monkeypatch: pytest.MonkeyPatch, held: Sources
) -> None:
    """Each settled namespace's graph is weighed against the memory budget beside the
    graphs a search may load and those queued before it, the largest first. One that does
    not fit is not queued, so it fills no staging copy to wait held: the org's row lists
    it over the budget, which the cached state reads as reason `over_budget`, never below
    the minimum. Once the budget has room, the next discovery queues it."""
    db = FakePg().install(monkeypatch)
    live = {"big": 4_000, "mid": 3_000, "small": 1_000}

    async def sized(*_: Any, **__: Any) -> list[str]:
        return sorted(live)

    async def past(org: str, namespaces: list[str], **_: Any) -> dict[str, int]:
        return {ns: live[ns] for ns in namespaces}

    monkeypatch.setattr(repo, "namespace_sizes", sized)
    monkeypatch.setattr(repo, "namespaces_past", past)
    need = {ns: budget.graph_model_bytes([n], 3) for ns, n in live.items()}
    assert need["small"] < need["mid"] < need["big"]
    # Room beside the loaded graphs for `big`, then `small`, and not `mid` too.
    loaded = 1 << 20
    held.weight = budget.Weight(loaded + need["big"] + need["small"], loaded, loaded, 0)

    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(2, False)

    queued = {ns for (_, ns, slot), r in db.rows.items() if slot == vi.BUILD}
    assert queued == {"big", "small"}
    org_row = db.rows[(ORG, methods.ORG_WIDE, methods.DISCOVERY_SLOT)]
    assert org_row["detail"] == _listed([], ["mid"])
    values = await index_state.fresh_slot_values(DOCUMENT_INDEX, ORG)
    assert (values.graphs, values.waiting, values.over_budget) == ({"big", "small"}, set(), {"mid"})
    state = methods.method_from(values, "mid", "documents")
    assert (state.serving, state.phase, state.reason, state.graph_skip()) == (
        "codes_first",
        "queued",
        "over_budget",
        None,
    )

    held.weight = budget.Weight(1 << 50, 0, 0, 0)
    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(1, False)
    assert db.rows[(ORG, "mid", vi.BUILD)]["value"] == vi.QUEUED
    assert db.rows[(ORG, methods.ORG_WIDE, methods.DISCOVERY_SLOT)]["detail"] == _listed([])


async def test_a_graph_queued_an_hour_before_weighs_until_it_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org's graphs asked for that load nothing yet weigh at their live chunks beside
    the loaded graphs, those the discovery queued an hour before among them: the next
    discovery queues no graph they would leave waiting held, though it would fit beside
    the loaded graphs alone. A graph that is ready counts once, at the figure its build
    recorded."""
    db = FakePg().install(monkeypatch)
    live = {"big": 4_000, "mid": 3_000, "small": 1_000}

    async def sized(*_: Any, **__: Any) -> list[str]:
        return sorted(live)

    async def past(org: str, namespaces: list[str], **_: Any) -> dict[str, int]:
        return {ns: live[ns] for ns in namespaces}

    async def weigh(org: str, ns: str, own_table: str, *, specs: Any, **kw: Any) -> Any:
        # The memory index's state is ClickHouse's: only the documents' graphs are held.
        assert specs == INDEX_SPECS
        return await WEIGH(org, ns, own_table, specs=[DOCUMENT_INDEX], **kw)

    monkeypatch.setattr(repo, "namespace_sizes", sized)
    monkeypatch.setattr(repo, "namespaces_past", past)
    monkeypatch.setattr(budget, "weigh", weigh)
    need = {ns: budget.graph_model_bytes([n], 3) for ns, n in live.items()}
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", need["big"] + need["small"])

    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(2, False)
    # An hour later both are still queued, and `mid` alone would fit.
    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(0, False)
    assert (ORG, "mid", vi.BUILD) not in db.rows
    org_row = db.rows[(ORG, methods.ORG_WIDE, methods.DISCOVERY_SLOT)]
    assert org_row["detail"] == _listed([], ["mid"])

    # `big` is ready at the figure its build recorded, and the budget holds all three.
    ready = {**db.rows[(ORG, "big", vi.BUILD)]["detail"], vi.GRAPH_BYTES: need["big"]}
    db.put(ORG, "big", vi.BUILD, vi.READY, ready)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", sum(need.values()))
    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(1, False)
    assert db.rows[(ORG, "mid", vi.BUILD)]["value"] == vi.QUEUED


@pytest.mark.parametrize(
    ("build", "reason", "fits"),
    [
        # A failed build loads nothing until a newer reset begins it again.
        (vi.FAILED, vi.RECALL_CHECK_FAILED, True),
        # A held build loads once the budget has room, and so does one the release before
        # this one failed for the index cache.
        (vi.HELD, "", False),
        (vi.FAILED, vi.CACHE_TOO_SMALL, False),
        (vi.BUILDING, "", False),
    ],
)
async def test_only_a_graph_its_build_can_still_load_weighs_before_it_loads(
    monkeypatch: pytest.MonkeyPatch, held: Sources, build: str, reason: str, fits: bool
) -> None:
    """A first build of the org that is building or held, never ready, weighs at its live
    chunks beside the next namespace past the minimum; a failed one weighs nothing, so
    it keeps no namespace whose graph fits the budget over it."""
    db = FakePg().install(monkeypatch)
    live = {"broken": 4_000, "mid": 3_000}
    detail = {"method": vi.HNSW, **({"reason": reason} if reason else {})}
    db.put(ORG, "broken", vi.METHOD, vi.HNSW)
    db.put(ORG, "broken", vi.BUILD, build, detail)

    async def sized(*_: Any, **__: Any) -> list[str]:
        return sorted(live)

    async def past(org: str, namespaces: list[str], **_: Any) -> dict[str, int]:
        return {ns: live[ns] for ns in namespaces}

    monkeypatch.setattr(repo, "namespace_sizes", sized)
    monkeypatch.setattr(repo, "namespaces_past", past)
    need = {ns: budget.graph_model_bytes([n], 3) for ns, n in live.items()}
    # Room for `mid` alone, not beside `broken`.
    held.weight = budget.Weight(need["mid"], 0, 0, 0)

    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(int(fits), False)
    org_row = db.rows[(ORG, methods.ORG_WIDE, methods.DISCOVERY_SLOT)]
    assert org_row["detail"] == _listed([], [] if fits else ["mid"])


@pytest.mark.parametrize("cls", ["memory", *CLASS_INDEXES])
async def test_a_graph_of_another_index_still_to_load_weighs_beside_the_document_graphs(
    monkeypatch: pytest.MonkeyPatch, held: Sources, cls: VectorClass
) -> None:
    """The org's memory graphs and class graphs asked for that load nothing yet share the
    budget with its document graphs: each weighs at the rows its build copies, at the
    width its index declares, so the discovery queues no document graph that would leave
    one waiting held. A graph a search may load is the budget's own figure, and a failed
    one weighs nothing."""
    db = FakePg().install(monkeypatch)

    async def sized(*_: Any, **__: Any) -> list[str]:
        return ["docs"]

    async def past(org: str, namespaces: list[str], **_: Any) -> dict[str, int]:
        return dict.fromkeys(namespaces, 3_000)

    def graph(ns: str, build: str, **ages: int) -> vi.IndexState:
        return vi.IndexState(
            org=ORG,
            namespace=ns,
            method=vi.HNSW,
            method_age_ms=0,
            reset=7,
            reset_pending=False,
            build=build,
            build_age_ms=0,
            detail={"method": vi.HNSW},
            ages_ms=dict(ages),
        )

    monkeypatch.setattr(repo, "namespace_sizes", sized)
    monkeypatch.setattr(repo, "namespaces_past", past)
    held.graph_rows = {(cls, "notes"): 3_000}
    need = budget.graph_model_bytes([3_000], 3)
    held.weight = budget.Weight(need, 0, 0, 0)
    spec = state_spec(cls)
    held.others[spec] = [
        graph("notes", vi.QUEUED),
        graph("ready", vi.READY),
        graph("again", vi.BUILDING, **{vi.READY_AT: 1_000}),
        graph("broken", vi.FAILED),
    ]

    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(0, False)
    org_row = db.rows[(ORG, methods.ORG_WIDE, methods.DISCOVERY_SLOT)]
    assert org_row["detail"] == _listed([], ["docs"])

    # The graph is ready: the budget's own figure weighs it, and the documents' graph
    # fits beside the others.
    held.others[spec][0] = graph("notes", vi.READY)
    assert await discovery.discover(ORG, model=MODEL) == discovery.Discovered(1, False)


async def test_under_postgres_the_due_orgs_are_read_with_no_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lists the org's row holds are read with its state alone, never to find the
    orgs that are due."""
    hour_ms = int(discovery.INTERVAL_SECONDS * 1000)
    now_ms = 10 * hour_ms
    db = FakePg(lambda: now_ms).install(monkeypatch)
    for org in ("a", "b"):
        db.put(org, methods.ORG_WIDE, methods.UPGRADE_SLOT, "done")
    listed = _listed([f"ns{i}" for i in range(discovery.LISTED_MAX)])
    half = now_ms - hour_ms // 2
    db.put("b", methods.ORG_WIDE, methods.DISCOVERY_SLOT, discovery.DISCOVERED, listed, half)

    assert await discovery.due() == discovery.Due(["a"], hour_ms / 2000)
    assert db.statements(pg_state.SLOT_AGES, pg_state.SLOT_ROWS) == [pg_state.SLOT_AGES]


# --- The pass ---


async def test_an_org_that_takes_no_work_or_whose_turn_fails_waits_for_a_later_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One org's failure is noted and the others are discovered; a stop asked for ends
    the pass before the next org."""
    turns: list[str] = []
    noted: list[str] = []

    async def due() -> discovery.Due:
        return discovery.Due(["a", "b"], 0.0)

    async def discover(org: str, *, model: str) -> discovery.Discovered:
        turns.append(org)
        if org == "a":
            raise RuntimeError("unreadable")
        return discovery.Discovered(2, False)

    monkeypatch.setattr(discovery, "due", due)
    monkeypatch.setattr(discovery, "discover", discover)
    out = await discovery.run_once(
        model=lambda: MODEL,
        check_stop=lambda: None,
        note_failure=lambda e, what: noted.append(what),
    )
    assert out == {"discovery.errors": 1, "discovery.queued": 2, "discovery.orgs": 1}
    assert (turns, noted) == (["a", "b"], ["vector index discovery"])

    class Stop(Exception):
        pass

    def stop() -> None:
        if turns:
            raise Stop

    turns.clear()
    discovery.reset()  # `a` no longer waits out its retry
    with pytest.raises(Stop):
        await discovery.run_once(
            model=lambda: MODEL, check_stop=stop, note_failure=lambda e, what: None
        )
    assert turns == ["a"]


async def test_an_org_whose_turn_failed_waits_then_takes_its_turn_after_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The due orgs take their turns in the order `due` gives. One whose turn failed is
    left out for `RETRY_SECONDS`, then takes its turn after every other, so a count that
    keeps failing never spends the pass before them; discovered, it is in order again."""
    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(discovery.time, "monotonic", clock.monotonic)
    turns: list[str] = []
    failing = {"a"}

    async def due() -> discovery.Due:
        return discovery.Due(["a", "b", "c"], 0.0)

    async def discover(org: str, *, model: str) -> discovery.Discovered:
        turns.append(org)
        if org in failing:
            raise TimeoutError("the count timed out")
        return discovery.Discovered(1, False)

    async def turned() -> list[str]:
        turns.clear()
        await discovery.run_once(
            model=lambda: MODEL, check_stop=lambda: None, note_failure=lambda e, what: None
        )
        return list(turns)

    monkeypatch.setattr(discovery, "due", due)
    monkeypatch.setattr(discovery, "discover", discover)
    assert await turned() == ["a", "b", "c"]
    clock.advance(discovery.RETRY_SECONDS - 1)
    assert await turned() == ["b", "c"]
    clock.advance(1)
    assert await turned() == ["b", "c", "a"]
    failing.clear()
    clock.advance(discovery.RETRY_SECONDS)
    assert await turned() == ["b", "c", "a"]
    assert await turned() == ["a", "b", "c"]


async def test_the_due_orgs_come_oldest_row_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """An org with no row of the discovery comes first, then the oldest row; an org with
    no upgrade marker, or whose row is under an hour old, is not due."""

    async def slot_ages(spec: vi.IndexSpec, slots: Any, **_: Any) -> list[dict[str, Any]]:
        hour_ms = discovery.INTERVAL_SECONDS * 1000
        marked = [
            {"org": org, "slot": methods.UPGRADE_SLOT, "value": "done", "age_ms": 0}
            for org in ("new", "older", "old", "recent", "none")
        ]
        aged = {"older": 3 * hour_ms, "old": 2 * hour_ms, "recent": hour_ms - 1, "unmarked": 0}
        found = [
            {"org": org, "slot": methods.DISCOVERY_SLOT, "value": "done", "age_ms": age}
            for org, age in aged.items()
        ]
        return [*marked, *found, {**found[0], "org": "none", "value": ""}]

    monkeypatch.setattr(index_state, "slot_ages", slot_ages)
    found = await discovery.due()
    assert found is not None and found.orgs == ["new", "none", "older", "old"]


def _unnamed() -> str:
    raise AssertionError("the model is read for an org's turn alone")


async def test_an_unread_discovery_costs_the_builds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass answers its error and reads no embedder model; with every index turned
    off it reads nothing; with no org due it waits the time it was told."""
    noted: list[str] = []

    async def unreadable() -> None:
        raise ConnectionError("down")

    monkeypatch.setattr(discovery, "due", unreadable)
    out = await discovery.run_once(
        model=_unnamed, check_stop=lambda: None, note_failure=lambda e, what: noted.append(what)
    )
    assert (out, noted) == ({"discovery.errors": 1}, ["vector index discovery"])

    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert budget.switched_off()
    assert await discovery.run_once(model=_unnamed, check_stop=_unnamed, note_failure=_noted) == {}
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)

    async def none_due() -> discovery.Due:
        return discovery.Due([], 600.0)

    monkeypatch.setattr(discovery, "due", none_due)
    assert await discovery.run_once(model=_unnamed, check_stop=_unnamed, note_failure=_noted) == {}
    monkeypatch.setattr(discovery, "due", _unread)
    assert await discovery.run_once(model=_unnamed, check_stop=_unnamed, note_failure=_noted) == {}


async def _unread(*_: Any, **__: Any) -> Any:
    raise AssertionError("read")
