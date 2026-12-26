"""A request whose label scope leaves out rows of a namespace reads none of its entity
graph (`graph_support.withheld`): the graph keeps the entities, names and edges a build
that does not run migration 420 projected from rows that carry removals, and no graph read
tests a removal. Each read of the graph answers such a request as if the namespace's graph
were empty, and sends no statement for it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.api.models_facts import (
    FactsListInput,
    FactsPathInput,
    FactsRelatedInput,
    FactsTraverseInput,
)
from server.memory.api.models_search import MemorySearchInput
from server.memory.api.models_temporal import MemoryBacklinksInput
from server.memory.app import facts, graph_entities, graph_support
from server.memory.app import identity as identity_app
from server.memory.app.search import ann_entity_boosts, graph
from tests.unit.ch_fake import RecordingCH, identity_has_time
from tests.unit.test_identity import _ch

_LAPSED = pytest.param(({"n": ("m#0:r",)}, False), id="lapsed-removal")
_UNREAD = pytest.param(({}, True), id="removals-unread")


def _hiding(monkeypatch: pytest.MonkeyPatch, unheld: dict[str, Any], unread: bool) -> None:
    """A loader whose scope leaves out rows of `n`: a removal of it lapsed (`unheld`), or the
    removals could not be read (`unread`, which leaves out rows of `n` alone here)."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if unread and "n" not in (targets or ()):
            return LabelScope(targets=targets)
        return LabelScope(targets=targets, unheld=unheld, summary_unread=unread)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture(params=[_LAPSED, _UNREAD])
def hiding(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    _hiding(monkeypatch, *request.param)


class _NoReads:
    """A client that fails every statement: a withheld read sends none."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"a withheld graph read sent {sql[:80]!r}")


async def test_withheld_names_the_namespaces_whose_rows_the_scope_leaves_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose rows the scope leaves out reads its graph, or when one
    whose rows it leaves none of reads none. A worker or auth off has no loaded scope and
    hides no row."""
    assert await graph_support.withheld("o", ["n", "plain"]) == frozenset()
    _hiding(monkeypatch, {"n": ("m#0:r",)}, False)
    assert await graph_support.withheld("o", ["plain", "n", "n"]) == {"n"}
    assert await graph_support.withheld("o", ["plain"]) == frozenset()
    assert await graph_support.withheld("o", []) == frozenset()


@pytest.mark.usefixtures("hiding")
async def test_a_withheld_namespace_serves_no_fact_walk_or_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `facts.list`, `facts.related`, `facts.traverse` or `facts.path` reads the
    graph, or the walk's memo, for a request that reads none of the namespace's graph."""

    async def never(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("a withheld graph read reached the graph")

    for name in ("_reads_own_graph_writes", "_remembered_walk", "_facts_path"):
        monkeypatch.setattr(facts, name, never)
    listed = await facts.handle_facts_list(FactsListInput(org="o", namespace="n"))
    assert listed.rows == [] and listed.identity is None
    related = await facts.handle_facts_related(
        FactsRelatedInput(org="o", namespace="n", entity="Alice's")
    )
    assert (related.entity, related.related) == ("alice", [])
    walked = await facts.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="Alice")
    )
    assert (walked.seed, walked.nodes, walked.seed_community_id) == ("alice", [], None)
    path = await facts.handle_facts_path(
        FactsPathInput(org="o", namespace="n", entity_a="Alice", entity_b="Acme")
    )
    assert (path.entity_a, path.entity_b, path.found, path.path) == ("alice", "acme", False, [])


@pytest.mark.usefixtures("hiding")
async def test_a_withheld_namespace_ranks_no_hub_or_entity() -> None:
    """Fails when `memory.outline`'s hubs or `namespace.summary`'s entities are ranked for
    a request that reads none of the namespace's graph."""
    ch = _NoReads()
    assert await graph_entities.hubs(ch, org="o", namespace="n", limit=5) == []
    assert await graph_entities.top_entities(ch, org="o", namespace="n", limit=5, keep=bool) == []


@pytest.mark.usefixtures("hiding")
async def test_a_withheld_namespace_lists_no_memory_by_a_shared_entity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `memory.backlinks` lists the memories sharing an entity with the key for a
    request that reads none of the namespace's graph; its other parts are read."""
    from server.memory.app import curation

    ch = RecordingCH(strict=False)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await curation.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace="n", agent="a", memory_key="k", limit=5)
    )
    assert out.related == []
    assert ch.statements("loom.operator_edges")
    assert not ch.statements("loom.entity_edge_memories")


async def test_a_search_neither_walks_matches_nor_boosts_a_withheld_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when graph mode walks a namespace a removal of which lapsed for the request,
    takes it into another namespace's walk, matches its relations, or boosts rows by its
    entity vectors; the other namespace is walked, matched and boosted."""
    from server.memory.app import retrieval

    _hiding(monkeypatch, {"n": ("m#0:r",)}, False)

    walks: list[tuple[str, list[str]]] = []
    matches: list[str] = []
    scopes: list[list[str]] = []

    async def neighbors(*_a: Any, namespace: str, **kw: Any) -> list[str]:
        walks.append((namespace, kw["accessible_namespaces"]))
        return []

    async def matched(*_a: Any, namespace: str, **_kw: Any) -> list[str]:
        matches.append(namespace)
        return []

    async def extracted(query: str, **_kw: Any) -> list[tuple[str, str, str]]:
        return [("alice", "work_at", "acme")]

    async def synonyms(verb: str, **_kw: Any) -> list[str]:
        return [verb]

    async def aliases(org: str, ns: str, verb_sets: Any) -> Any:
        return verb_sets

    async def embedded(embedder: Any, entity: str, work: Any) -> list[float]:
        return [0.1]

    class _Vectors:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            scopes.append(list(params["namespaces"]))
            return []

    from server.memory.app import search_llm

    monkeypatch.setattr(retrieval, "fetch_graph_neighbors", neighbors)
    monkeypatch.setattr(retrieval, "fetch_triple_matched_memories", matched)
    monkeypatch.setattr(search_llm, "extract_query_triples_llm", extracted)
    monkeypatch.setattr(search_llm, "expand_verb_synonyms", synonyms)
    monkeypatch.setattr(graph, "_with_aliases", aliases)
    monkeypatch.setattr(graph, "get_client", lambda: RecordingCH(strict=False))
    monkeypatch.setattr("server.core.ch.get_client", lambda: RecordingCH(strict=False))
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", query="q", search_mode="graph"),
        actual_work={},
        llm_free=False,
        search_budget=SimpleNamespace(note_llm_call=lambda n: None),
        effective_entity_filter=["alice"],
        entity_filter_by_ns={},
        identity_by_ns={},
        namespaces=["n", "plain"],
        query_anchor_iso=None,
        obs_date=None,
        graph_paths_by_ns={},
        graph_expanded_by_ns={},
        query_triples=[],
        triple_matched_by_ns={},
    )
    await graph._run_graph_expansion(ctx)  # type: ignore[arg-type]
    await graph._run_triple_matching(ctx)  # type: ignore[arg-type]
    assert walks == [("plain", ["plain"])]
    assert ctx.graph_expanded_by_ns == {"n": [], "plain": []}
    assert matches == ["plain"]

    monkeypatch.setattr(ann_entity_boosts, "get_client", lambda: _Vectors())
    monkeypatch.setattr(ann_entity_boosts, "bounded_embed", embedded)
    await ann_entity_boosts._ann_entity_boosts(
        org="o",
        namespaces=["n", "plain"],
        agent="a",
        user_id=None,
        query_entities=["alice"],
        # the read of one namespace asks the class index under the query's model
        embedder=SimpleNamespace(model_name="m"),
    )
    assert scopes == [["plain"]]


@pytest.mark.usefixtures("hiding")
async def test_a_withheld_namespaces_identity_answers_names_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the alias map or the decisions of a withheld namespace are read, so an
    identity block or a search's bound names list a name only rows the request may not read
    hold, or when a strict read (`entity.decide`) decides on that empty view instead of
    raising. A namespace the scope leaves nothing out of gathers as before."""
    identity_has_time(monkeypatch)
    ch = _ch({"tom": "thomas"})
    withheld = await identity_app.resolve("o", "n", ["tom"], op="test.read", ch=ch)
    assert withheld.degraded and withheld.matching("tom") == ("tom",)
    assert ch.calls == []
    plain = await identity_app.resolve("o", "plain", ["tom"], op="test.read", ch=ch)
    assert plain.matching("tom") == ("tom", "thomas")
    with pytest.raises(identity_app.IdentityUnavailable):
        await identity_app.resolve_stored("o", "n", ["tom"], strict=True, op="test.read", ch=ch)
