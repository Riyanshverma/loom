"""What a namespace viewer reads of `knowledge.vector_search_status`
(`server/knowledge/app/vector_search_option.py`, `rules.redact`): every scope's method,
phase, reason, progress, recall and warnings, the sizes of the documents whole-namespace
scope alone, no agent id, and none of the refusals, partitions or the band of the coded
copy, which name the deployment's state.

A defect these fail on: an agent id read through a scope's name or the order of the
scopes, a field a later change adds shown to a viewer before it is named, a size of a
private or agent scope read by a viewer, and a caller whose admin check could not be
verified read as an admin.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.vectors.index import methods
from server.core.vectors.index.classes import VECTOR_CLASSES
from server.knowledge.api.models_vector_search import (
    ScopeStatus,
    ScopeWarning,
    VectorIvfStatus,
    VectorSearchStatusInput,
)
from server.knowledge.app import vector_search_option as option
from server.knowledge.domain import vector_search_option as rules
from server.settings import settings
from tests.unit.vector_search_world import NS, ORG, World, install

AGENTS = ("agent:bot-alpha", "agent:bot-beta")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install(monkeypatch)


def _full(scope: str) -> ScopeStatus:
    """A scope with every field away from its default."""
    when = datetime(2026, 12, 1, tzinfo=UTC)
    return ScopeStatus(
        scope=scope,
        label="Private",
        configured="ivf",
        serving="codes_first",
        phase="building",
        source="override",
        reason="clustering",
        detail="Clustering.",
        progress=40,
        recall=0.97,
        clusters=512,
        generation=3,
        fresh_rows=900,
        recentre_due=True,
        rows=5_000_000,
        indexed_rows=4_000_000,
        dead_share=0.1,
        parts=12,
        partitions=8,
        memory_bytes=1 << 20,
        memory_counted_by="observed",
        storage_bytes=1 << 30,
        budget_limit="parts",
        built_at=when,
        verified_at=when,
        ivf=VectorIvfStatus(
            clusters_capped_by="router",
            probes=16,
            codes_multiplier=4,
            checked_recall_strict=0.9,
            band=24,
            band_held_by="acme/other",
        ),
        refused={"hnsw": "Refused."},
        warnings=[ScopeWarning(code="cold_load", text="A warning.")],
    )


def test_every_field_is_walked_against_the_viewer_rule() -> None:
    """A scope other than documents' whole namespace keeps its id, label and the viewer
    fields; documents' whole namespace keeps its sizes too. Neither keeps the band.
    Every field of the model is walked, so one a later change adds is read hidden
    until the rule names it."""
    defaults = ScopeStatus(
        scope="", configured="exact", serving="exact", phase="ready", source="default"
    )
    for cls, scope in (("memory", "private"), ("documents", "")):
        full = _full(scope)
        (seen,) = option._redacted(cls, [full])
        whole = cls == "documents"
        for name in ScopeStatus.model_fields:
            value, kept = getattr(seen, name), getattr(full, name)
            if name == "ivf" and not whole:
                assert value is None
            elif name == "ivf":
                assert value is not None and (value.band, value.band_held_by) == (0, "")
                block = value.model_dump(exclude={"band", "band_held_by"})
                assert block == kept.model_dump(exclude={"band", "band_held_by"})
            elif name in {"scope", "label"} | rules.VIEWER_FIELDS:
                assert value == kept, (cls, name)
            elif whole and name in rules.WHOLE_DOCUMENTS_FIELDS:
                assert value == kept, (cls, name)
            elif name in {"configured", "serving", "phase", "source"}:
                pytest.fail(f"{name} is required and must be a viewer field")
            else:
                assert value == getattr(defaults, name), (cls, name)


def test_a_viewer_reads_no_size_of_a_scope_other_than_documents_whole_namespace() -> None:
    (seen,) = option._redacted("memory", [_full("private")])
    hidden = ("rows", "partitions", "memory_bytes", "clusters", "storage_bytes")
    assert all(getattr(seen, name) is None for name in hidden)
    assert seen.refused == {} and seen.ivf is None
    # It keeps what tells it why the scope serves what it does.
    assert seen.progress == 40 and [w.code for w in seen.warnings] == ["cold_load"]
    (whole,) = option._redacted("documents", [_full("")])
    assert (whole.rows, whole.clusters, whole.memory_bytes) == (5_000_000, 512, 1 << 20)
    assert whole.ivf is not None and whole.ivf.band == 0
    assert (whole.parts, whole.partitions, whole.fresh_rows, whole.refused) == (
        None,
        None,
        None,
        {},
    )


def test_agent_scopes_are_numbered_by_a_keyed_hash() -> None:
    labels = rules.agent_labels([*AGENTS, "private", ""], key=b"k1")
    assert sorted(labels.values()) == ["agent#1", "agent#2"] and set(labels) == set(AGENTS)
    other = rules.agent_labels([*AGENTS], key=b"another key")
    assert sorted(other.values()) == ["agent#1", "agent#2"]
    # The order follows the key, not the ids: some key numbers them the other way.
    orders = set()
    for n in range(16):
        labels = rules.agent_labels(AGENTS, key=bytes([n]))
        orders.add(tuple(labels[a] for a in AGENTS))
    assert len(orders) == 2
    assert all("#" not in s for s in AGENTS) and not rules.valid_scope("memory", "agent#1")


async def _status(**asked: Any) -> Any:
    return await option.handle_vector_search_status(
        VectorSearchStatusInput(org=ORG, namespace=NS, **asked)
    )


def _memory_scopes(world: World) -> None:
    for scope in ("private", "shared", *AGENTS):
        method = "codes_first" if scope != "shared" else "exact"
        world.memory_slots[(NS, methods.slot("method", "memory", scope))] = method
    world.present = frozenset({"documents", "memory"})


@pytest.mark.parametrize("admin", [False, None])
async def test_a_viewers_status_names_no_agent(world: World, admin: bool | None) -> None:
    """A viewer, and a caller whose admin check could not be verified, read the agent
    scopes as `agent#1` and `agent#2`, and nothing of the budget."""
    _memory_scopes(world)
    world.admin = admin
    answer = await _status()

    assert "bot-alpha" not in answer.model_dump_json()
    assert "bot-beta" not in answer.model_dump_json()
    memory = next(c for c in answer.classes if c.vector_class == "memory")
    assert [s.scope for s in memory.scopes] == ["", "agent#1", "agent#2", "private", "shared"]
    assert all(s.refused == {} and s.rows is None and s.partitions is None for s in memory.scopes)
    assert answer.org_budget is None
    documents = next(c for c in answer.classes if c.vector_class == "documents")
    assert documents.scopes[0].refused == {} and documents.scopes[0].parts is None
    assert [c.vector_class for c in answer.classes] == list(VECTOR_CLASSES)


async def test_a_viewer_reads_the_agent_scopes_in_the_order_of_their_labels(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer's list holds `agent#1` before `agent#2` whichever agent each names, so
    the list's order says nothing of the ids: some key numbers the two ids in their
    order, some the other way round, and the scopes follow their labels under both."""
    # One agent's scope holds an override and the other's clears it: they tell the
    # two apart without their ids.
    slots = world.slots_of("conversations")
    for agent, method in zip(AGENTS, ("exact", "default"), strict=True):
        slots[(NS, methods.slot("method", "conversations", agent))] = method
    world.admin = False
    sources = set()
    for n in range(16):
        monkeypatch.setattr(settings, "jwt_secret", f"key-{n}")
        (block,) = (await _status(vector_class="conversations")).classes
        assert [s.scope for s in block.scopes] == ["", "agent#1", "agent#2"]
        sources.add(tuple(s.source for s in block.scopes[1:]))
    assert sources == {("override", "default"), ("default", "override")}


async def test_an_admin_reads_the_agent_ids(world: World) -> None:
    _memory_scopes(world)
    answer = await _status()
    memory = next(c for c in answer.classes if c.vector_class == "memory")
    assert {s.scope for s in memory.scopes} == {"", "private", "shared", *AGENTS}
    assert answer.org_budget is not None
