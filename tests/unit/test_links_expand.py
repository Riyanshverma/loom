"""`expand.links` on `search.query` and `knowledge.search`: once the hits are ranked, each
knowledge hit carries the links of its item the caller may read, each built as
`knowledge.get` with `links` builds it, in one bounded read for the whole page, and the
expansion moves, adds and drops no hit."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
from collections.abc import Sequence
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as ModelError
from pydantic import create_model

from server.auth import fanout as auth_fanout
from server.auth.fanout import Fanout, Split
from server.core import diagnostics
from server.core.ch import current_query_tag, query_tag
from server.core.errors import PastTimeUnsupportedError, ValidationError
from server.core.label_scope import LabelScope
from server.core.read_envelope import (
    Coverage,
    LegCoverage,
    ReplyBudget,
    coverage_add_leg,
    finish_coverage,
)
from server.identity.domain import relations
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.api.models_links import ExpandRequest
from server.knowledge.app import item_links_read, knowledge_search, links_expand
from server.knowledge.app.item_links_read import disjoint
from server.knowledge.domain.derived_rules import DerivedRule, Step, to_json
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search import handler
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.reply_shape import ReplyShape
from server.settings import settings
from server.transport import reply_budget
from server.transport.arg_check import ignored_block
from tests.fixtures.links.link_world import AT, ORG, LinkWorld

P = "docs/p.md"
Q = "docs/q.md"
R = "docs/r.md"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld()
    w.doc(P, title="P")
    w.install(monkeypatch)

    async def every_replica(_migration: int) -> bool:
        return True

    async def fanned(org: str, namespace_scope: str | None, **_: Any) -> Fanout | None:
        """The caller's fan-out a knowledge search reads: the namespaces the reader reads."""
        if namespace_scope != "all_mine":
            return None
        return Fanout(org=org, namespaces=tuple(sorted(w.reach)), cap=len(w.reach))

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(ns for ns in names if ns != namespace)]

    monkeypatch.setattr(links_expand, "fleet_at_cached", every_replica)
    monkeypatch.setattr(links_expand, "load_relations", w.load_relations)
    monkeypatch.setattr(links_expand, "load_relations_of", w.load_relations_of)
    monkeypatch.setattr(auth_fanout, "fanout_to_search", fanned)
    monkeypatch.setattr(knowledge_search, "readable_namespaces", named)
    return w


def _hit(uri: str, *, ns: str = "pub", score: float = 0.6) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content=f"text of {uri}",
        tags=[],
        distance=1.0 - score,
        similarity=score,
        score=score,
        namespace=ns,
    )


async def _knowledge(
    monkeypatch: pytest.MonkeyPatch, hits: list[_SearchHit], **fields: Any
) -> dict[str, Any]:
    """The knowledge.search answer over a ranking that serves `hits`, dumped as on the
    wire."""

    async def ranked(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        return KnowledgeSearchOutput(
            results=[h.model_copy(deep=True) for h in hits], embedding_model="m"
        )

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ranked)
    inp = KnowledgeSearchInput(org=ORG, namespace="pub", query="q", coverage="full", **fields)
    out = await knowledge_search.handle_knowledge_search(inp)
    return out.model_dump(mode="json")


# The namespaces a search.query plan's knowledge section reads, the error resolving its
# scope raised, or None for a plan whose knowledge section does not run.
KnowledgeReads = Sequence[str] | Exception | None


async def _plan(
    request: SearchInput,
    *,
    parked: Any = None,
    served: Any = None,
    knowledge: KnowledgeReads = ("pub",),
) -> Any:
    """A search.query plan of `request` for what is held now, by relevance, with no named
    set of namespaces, whose knowledge section reads `knowledge`."""
    scope: Any = knowledge
    if knowledge is not None and not isinstance(knowledge, Exception):
        scope = SimpleNamespace(namespaces=list(knowledge))
    return SimpleNamespace(
        input=request,
        namespace=request.namespace,
        view="full",
        order="relevance",
        instants=None,
        named=None,
        repo_namespace="",
        unread_count=None,
        order_applied=None,
        live_applied=None,
        recheck_applied=None,
        knowledge=None if scope is None else (scope, None),
    )


async def _query(
    monkeypatch: pytest.MonkeyPatch,
    hits: list[dict[str, Any]],
    *,
    knowledge: KnowledgeReads = ("pub",),
    **fields: Any,
) -> dict[str, Any]:
    """The search.query answer whose knowledge section reads `knowledge` and serves
    `hits`, dumped as on the wire; a section that does not run or whose scope failed
    serves none."""

    async def sections(_plan: Any, _deadline: Any) -> tuple[dict[str, Any], Coverage]:
        cov = Coverage(complete=True, summary="")
        if knowledge is None or isinstance(knowledge, Exception):
            return {}, cov
        coverage_add_leg(cov, LegCoverage(leg="knowledge", state="searched", hits=len(hits)))
        return {"knowledge": {"results": [dict(h) for h in hits]}}, cov

    monkeypatch.setattr(handler, "build_plan", functools.partial(_plan, knowledge=knowledge))
    monkeypatch.setattr(handler, "search_sections", sections)
    monkeypatch.setattr(handler, "_record_gap_miss", lambda *_a: None)
    out = await handler.handle_search(SearchInput(org=ORG, namespace="pub", query="q", **fields))
    return out.model_dump(mode="json")


def _leg(answer: dict[str, Any]) -> dict[str, Any] | None:
    legs = answer["coverage"]["legs"]
    return next((leg for leg in legs if leg["leg"] == links_expand.LEG), None)


def _others(hit: dict[str, Any]) -> list[str]:
    return [item["node"]["address"] for item in hit.get("linked", [])]


def _without_linked(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in h.items() if k not in ("linked", "linked_cut")} for h in hits]


def _size(payload: dict[str, Any]) -> int:
    return reply_budget.HTTP_MEASURE.whole(payload)


async def _fit(
    answer: dict[str, Any],
    chars: int,
    *,
    op: str = "knowledge.search",
    args: Any = None,
    shape: ReplyShape | None = None,
) -> dict[str, Any]:
    """`answer` as the HTTP transport sends it under a budget of `chars`, by `op`'s reply
    shape unless `shape` is given."""
    shape = shape or OPERATIONS_BY_NAME[op].reply_shape
    assert shape is not None
    fitted = await reply_budget.fit_reply(
        answer,
        ReplyBudget(chars, "call"),
        op=op,
        args=args or {},
        shape=shape,
        measure=reply_budget.HTTP_MEASURE,
    )
    return fitted.payload


EXPAND: dict[str, Any] = {"links": {}}


# --- what a hit carries -------------------------------------------------------------------


async def test_expanded_target_in_unreadable_namespace_is_absent_and_uncounted(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc(R, ns="restricted")
    world.link(P, P, Q)
    world.link(P, P, R)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    [hit] = answer["results"]
    assert _others(hit) == [Q] and "linked_cut" not in hit
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 1)
    assert not answer["coverage"].get("withheld")


async def test_ranking_is_invariant_under_hidden_links(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc(R, ns="restricted")
    world.doc("docs/s.md")
    world.link(P, P, Q)
    world.link("docs/s.md", "docs/s.md", P)
    hits = [_hit(P, score=0.9), _hit("docs/s.md", score=0.5), _hit(Q, score=0.3)]

    plain = await _knowledge(monkeypatch, hits)
    without = await _knowledge(monkeypatch, hits, expand=EXPAND)
    world.link(P, P, R)  # a link to an item the reader may not read
    hidden = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert hidden["results"] == without["results"]
    assert _without_linked(without["results"]) == plain["results"]
    for key in ("truncated", "cut"):
        assert hidden.get(key) == without.get(key) == plain.get(key)
    assert [sorted(_others(h)) for h in hidden["results"]] == [[Q, "docs/s.md"], [P], [P]]


async def test_expansion_edge_equals_fetch_edge(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q, title="Q")
    world.doc("docs/s.md", title="S")
    world.link(P, P, Q, relation="fixes", asserter="field:fixes", basis="declared")
    world.link(P, P, Q, relation="fixes")
    world.link("docs/s.md", "docs/s.md", P, relation="mentions")
    world.link(P, P, "entity:error_code/62")

    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]
    graph = await world.get(P)

    assert [item["edge"] for item in hit["linked"]] == graph["edges"]
    assert [item["node"] for item in hit["linked"]] == graph["nodes"][1:]


async def test_a_node_reads_as_the_fetch_with_a_link_to_it_past_the_limit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q, revision=2)
    world.link(P, P, Q, attributes={"revision": "1"})
    world.link(P, P, Q, relation="mentions", at=AT + timedelta(minutes=1))

    expand = {"links": {"limit": 1}}
    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=expand))["results"]
    graph = await world.get(P)

    [item] = hit["linked"]
    assert item["edge"] == graph["edges"][0] and item["edge"]["relation"] == "mentions"
    assert item["node"] == graph["nodes"][1] and item["node"]["state"] == "revised"


async def test_each_hit_reads_relations_as_its_namespace_registers_them(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = "docs/a.md"
    world.reach.add("team")
    world.registries["team"] = relations.index(
        (relations.RelationDef("tracks", inverse="tracked_by"),)
    )
    world.doc(a, ns="team")
    world.doc(Q, ns="team")
    world.doc("docs/s.md")
    world.link(Q, Q, a, ns="team", relation="tracks")
    world.link(P, P, "docs/s.md")
    hits = [_hit(P), _hit(a, ns="team")]

    every = (await _knowledge(monkeypatch, hits, expand=EXPAND))["results"]
    expand = {"links": {"relations": ["tracked_by"]}}
    tracked = (await _knowledge(monkeypatch, hits, expand=expand))["results"]
    graph = await world.get(a, ns="team")

    assert [item["edge"] for item in every[1]["linked"]] == graph["edges"]
    assert graph["edges"][0]["relation"] == "tracked_by"  # the addressed namespace reads tracks
    assert _others(every[0]) == ["docs/s.md"]
    assert "linked" not in tracked[0] and _others(tracked[1]) == [Q]


async def test_a_hit_whose_namespace_lacks_a_relation_is_neither_placed_nor_scoped(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit that carries nothing is read anyway: its item placed by a head read
    and its namespace added to the scope's source plan and extractor checks, inside the
    op's remaining budget."""
    a, z = "docs/a.md", "docs/z.md"
    world.reach |= {"team", "zeta"}
    world.registries["team"] = relations.index(
        (relations.RelationDef("tracks", inverse="tracked_by"),)
    )
    world.doc(a, ns="team")
    world.doc(Q, ns="team")
    world.doc(z, ns="zeta")
    world.link(Q, Q, a, ns="team", relation="tracks")
    world.head_reads.clear()
    scope_for, also = item_links_read.scope_for, []

    async def scoped(org: str, namespace: str, **kw: Any) -> Any:
        also.append(sorted(kw.get("also", ())))
        return await scope_for(org, namespace, **kw)

    monkeypatch.setattr(item_links_read, "scope_for", scoped)
    expand = {"links": {"relations": ["tracked_by"]}}
    hits = [_hit(a, ns="team"), _hit(z, ns="zeta")]
    team, zeta = (await _knowledge(monkeypatch, hits, expand=expand))["results"]

    assert _others(team) == [Q] and "linked" not in zeta
    assert [ns for ns, _uris in world.head_reads if ns == "zeta"] == []
    assert also == [["team"]]


async def test_a_page_whose_namespaces_lack_the_relations_builds_no_scope(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an expansion none of whose hits' namespaces registers the relations sent
    still builds the links scope (its fan-out, source plan, label scope and audit
    downgrade) or reads links, or answers its leg otherwise than searched with no hit
    expanded."""
    z = "docs/z.md"
    world.reach |= {"team", "zeta"}
    world.registries["team"] = relations.index(
        (relations.RelationDef("tracks", inverse="tracked_by"),)
    )
    world.doc(z, ns="zeta")
    world.head_reads.clear()
    built: list[str] = []

    async def unbuilt(*_a: Any, **_k: Any) -> Any:
        built.append("scope")
        raise AssertionError("an expansion that follows no relation built a scope")

    monkeypatch.setattr(item_links_read, "scope_for", unbuilt)
    expand = {"links": {"relations": ["tracked_by"]}}
    answer = await _knowledge(monkeypatch, [_hit(z, ns="zeta")], expand=expand)

    [zeta] = answer["results"]
    assert "linked" not in zeta and built == [] and world.head_reads == []
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


async def test_expansion_and_fetch_read_the_same_authority_rows(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc("docs/b.md")
    world.link(P, P, Q, asserter="field:x", basis="declared")
    world.link(P, P, Q, asserter="stated:text", authority="lead")
    world.link(P, P, "docs/b.md", authority="lead")

    for authority in ("strong", "all"):
        expand = {"links": {"authority": authority}}
        [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=expand))["results"]
        graph = await world.get(P, authority=authority)
        assert [item["edge"] for item in hit["linked"]] == graph["edges"], authority
    assert [item["edge"]["asserters"] for item in hit["linked"]] == [
        ["field:x", "stated:text"],
        ["stated:text"],
    ]


async def test_relations_select_the_links_a_hit_carries(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.doc("docs/s.md")
    world.link(P, P, Q, relation="fixes")
    world.link(P, P, "docs/s.md", relation="mentions")

    expand = {"links": {"relations": ["fixes"]}}
    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=expand))["results"]

    assert _others(hit) == [Q]


async def test_rows_stored_under_a_rules_name_are_not_expanded(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A relation tombstoned before its name became a rule keeps the links stored under it.
    world.doc(Q)
    world.doc(R)
    world.link(P, P, Q, relation="fixes")
    world.link(P, P, R, relation="owned_by")
    owned_by = to_json(DerivedRule("owned_by", (Step("fixes", "out"),)))
    ix = relations.index([relations.RelationDef("owned_by", derived=owned_by)])

    async def load_relations(org: str, namespace: str) -> relations.RelationIndex:
        return ix

    monkeypatch.setattr(links_expand, "load_relations", load_relations)
    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]

    assert _others(hit) == [Q]


async def test_a_hit_without_readable_links_carries_no_field(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(Q, Q, "docs/s.md")  # Q's link ends at an item stored nowhere

    answer = await _knowledge(monkeypatch, [_hit(Q)], expand=EXPAND)

    assert "linked" not in answer["results"][0] and "linked_cut" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


# --- the limit and its cut ----------------------------------------------------------------


async def test_limit_above_setting_is_clamped_and_named(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = world.hub(P, 30)
    world.doc("docs/hidden.md", ns="restricted")
    world.link(P, P, "docs/hidden.md")

    answer = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"limit": 50}})

    [hit] = answer["results"]
    assert settings.knowledge_links_expand_max == 10
    assert _others(hit) == hub[::-1][:10]  # newest first, as the fetch's first page
    cut = hit["linked_cut"]
    assert (cut["reason"], cut["remaining"]) == ("limit", 20)
    assert cut["next"] == {
        "op": "knowledge.get",
        "arguments": {"namespace": "pub", "source_uri": P, "links": {}},
    }
    [applied] = answer["applied"]
    assert {k: v for k, v in applied.items() if v is not None} == {
        "field": "expand.links.limit",
        "requested": 50,
        "served": 10,
        "setting": "knowledge_links_expand_max",
    }


async def test_a_limit_within_the_setting_is_served_as_sent(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 5)

    expand = {"links": {"limit": 2, "relations": ["references"], "authority": "all"}}
    answer = await _knowledge(monkeypatch, [_hit(P)], expand=expand)

    [hit] = answer["results"]
    assert len(hit["linked"]) == 2 and hit["linked_cut"]["remaining"] == 3
    assert hit["linked_cut"]["next"]["arguments"]["links"] == {
        "relations": ["references"],
        "authority": "all",
    }
    assert not answer.get("applied")


async def test_setting_zero_skips_with_leg_not_configured(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_expand_max", 0)
    world.doc(Q)
    world.link(P, P, Q)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("skipped", "not_configured")
    assert world.pages == []


async def test_before_every_replica_reads_the_tables_nothing_is_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_yet(_migration: int) -> bool:
        return False

    monkeypatch.setattr(links_expand, "fleet_at_cached", not_yet)
    world.doc(Q)
    world.link(P, P, Q)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0] and world.pages == []
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


# --- one bounded read -------------------------------------------------------------------


async def test_one_end_read_for_a_page_of_hits(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = []
    for i in range(20):
        uri = f"docs/h{i:02d}.md"
        world.doc(uri)
        for j in range(3):
            world.doc(f"docs/h{i:02d}-{j}.md")
            world.link(uri, uri, f"docs/h{i:02d}-{j}.md")
        hits.append(_hit(uri, score=1.0 - i / 100))

    answer = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert [len(h["linked"]) for h in answer["results"]] == [3] * 20
    assert len(world.pages) == 1 and world.alias_reads == 1


async def test_hub_hit_reads_bounded_pages(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 5000)

    [hit] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]

    per_end = max(10, settings.knowledge_links_hub_degree) + 1
    assert world.pages and all(p.per_end == per_end for p in world.pages)
    assert sum(p.rows for p in world.pages) <= 2 * per_end
    assert len(hit["linked"]) == 10
    assert hit["linked_cut"]["reason"] == "limit" and "remaining" not in hit["linked_cut"]


async def test_an_item_whose_ends_the_reader_cannot_read_reads_as_without_them(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No cap on the pages tells the reader that rows it cannot read exist: the item is
    read to the end of its rows, and the answer is the one without them."""
    world.doc(Q)
    world.link(Q, Q, P)
    hits = [_hit(P), _hit(Q)]
    clear = await _knowledge(monkeypatch, hits, expand=EXPAND)
    per_end = max(10, settings.knowledge_links_hub_degree) + 1
    for i in range(6 * per_end):
        world.link(P, P, f"r/{i:05d}.md")  # an item stored where the reader reads nothing
    world.pages.clear()

    hidden = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert hidden["results"] == clear["results"]
    assert [_others(h) for h in hidden["results"]] == [[Q], [P]]
    leg, plain_leg = _leg(hidden), _leg(clear)
    assert leg is not None and plain_leg is not None
    assert (leg["state"], leg["hits"]) == (plain_leg["state"], plain_leg["hits"]) == ("searched", 2)
    assert len(world.pages) > 6


async def test_an_expansion_past_the_op_budget_is_cut_off(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(P, P, Q)
    ends = world.end_rows

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(5)
        return await ends(*args, **kwargs)

    monkeypatch.setattr(item_links_read.store, "end_rows", slow)
    monkeypatch.setattr(links_expand, "request_time_left_s", lambda _op: 0.01)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("cut_off", "deadline")


async def test_a_reads_own_timeout_within_the_budget_is_unavailable(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the op's budget running out cuts the expansion off: a read that times out on
    its own fails it, and the leg is unavailable."""

    async def timed_out(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError("the end read timed out")

    monkeypatch.setattr(item_links_read.store, "end_rows", timed_out)
    monkeypatch.setattr(links_expand, "request_time_left_s", lambda _op: 60.0)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("unavailable", "INTERNAL_ERROR")


async def test_two_items_of_one_address_are_each_expanded(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.reach.add("team")
    world.doc(P, ns="team")
    world.doc(Q)
    world.doc("docs/t.md", ns="team")
    world.link(P, P, Q)
    world.link(P, P, "docs/t.md", ns="team")

    hits = [_hit(P), _hit(P, ns="team")]
    answer = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert len(world.pages) == 2  # the second item reads apart: its keys are the first's
    assert world.alias_reads == 1
    for hit in answer["results"]:
        graph = await world.get(P, ns=hit["namespace"])
        assert [item["edge"] for item in hit["linked"]] == graph["edges"]
        assert sorted(_others(hit)) == [Q, "docs/t.md"]


def test_disjoint_batches_keep_items_sharing_a_key_apart() -> None:
    from server.knowledge.app.item_links_read import SeedRef

    a = SeedRef("pub", P, P, "pub", (1, 2))
    b = SeedRef("team", P, P, "team", (1,))
    c = SeedRef("pub", Q, Q, "pub", (3,))
    assert disjoint([a, b, c]) == [[a, c], [b]]


# --- mirrored copies ----------------------------------------------------------------------

SID = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f"
COPY = f"drive/notes#{SID}"
OTHER = f"drive/plan#{SID}"


def _mirrored(world: LinkWorld, *, admitted: bool) -> None:
    """A source registered in `team` whose mirror `acl-1` holds two copies, the first
    linking to the second; the first admitted to the reader when `admitted`."""
    world.reach.add("team")
    world.mirror_sources[("acl-1", SID)] = "team"
    world.doc(COPY, ns="acl-1", tags=(f"source-id:{SID}",), title="Notes")
    world.doc(OTHER, ns="acl-1", tags=(f"source-id:{SID}",), title="Plan")
    world.admitted.add(("acl-1", OTHER))
    if admitted:
        world.admitted.add(("acl-1", COPY))
    world.link(COPY, "drive/notes", "drive/plan", ns="acl-1")


@pytest.mark.parametrize("admitted", [True, False])
async def test_a_dumped_mirrored_hit_expands_only_through_an_admitted_copy(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    _mirrored(world, admitted=admitted)
    hit = {"namespace": "team", "source_uri": "drive/notes", "score": 0.6}

    answer = await _query(monkeypatch, [hit], expand=EXPAND)

    [served] = answer["knowledge"]["results"]
    assert _others(served) == (["drive/plan"] if admitted else [])


@pytest.mark.parametrize("admitted", [True, False])
async def test_a_search_hit_expands_where_its_item_is_stored(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    _mirrored(world, admitted=admitted)
    hit = _hit("drive/notes", ns="team")
    hit._stored_at = ("acl-1", COPY)

    [served] = (await _knowledge(monkeypatch, [hit], expand=EXPAND))["results"]

    if not admitted:  # the copy is checked again: the search's word is not taken for it
        assert "linked" not in served
        return
    [item] = served["linked"]
    assert (item["edge"]["from"], item["edge"]["to"]) == ("drive/notes", "drive/plan")
    assert (item["node"]["namespace"], item["node"]["title"]) == ("team", "Plan")


# --- label shadows ------------------------------------------------------------------------

SHADOW = "pub~derived"
REMOVAL = "pub#1:restricted"


def _shadowed(world: LinkWorld, monkeypatch: pytest.MonkeyPatch, *, shadow: bool) -> None:
    """`pub`'s own `P` carries a removal the reader does not hold and links to `Q`; with
    `shadow`, the reader's readable shadow of `pub` holds a `P` of its own, which links to
    the shadow's `docs/s.md`. A search shows either as `P` in `pub`."""
    world.doc(Q)
    world.heads[("pub", P)].reach_removed = (REMOVAL,)
    world.link(P, P, Q)
    if shadow:
        world.doc(P, ns=SHADOW, title="P, derived")
        world.doc("docs/s.md", ns=SHADOW)
        world.link(P, P, "docs/s.md", ns=SHADOW)
    readable = world.readable

    async def reach(org: str, targets: Any, **_: Any) -> set[tuple[str, str]]:
        targets = set(targets)
        return await readable(org, targets) | {t for t in targets if t[0] == SHADOW}

    async def scope(org: str, targets: Any) -> LabelScope:
        shadows = {SHADOW: (0,)} if shadow else {}
        return LabelScope(
            targets=tuple(sorted(targets or ())), unheld={"pub": (REMOVAL,)}, shadows=shadows
        )

    monkeypatch.setattr(item_links_read.link_targets, "readable", reach)
    monkeypatch.setattr(item_links_read.label_scope, "scope", scope)


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
@pytest.mark.parametrize("shadow", [True, False])
async def test_a_hit_expands_the_item_its_reader_may_read_at_its_address(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, op: str, shadow: bool
) -> None:
    """A hit that does not say where its item is stored expands the first item at its
    address the reader may read: the readable shadow's, never the namespace's own item
    whose removal the reader does not hold, whose links would show what it states."""
    _shadowed(world, monkeypatch, shadow=shadow)

    if op == "knowledge.search":
        [served] = (await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND))["results"]
    else:
        dumped = {"namespace": "pub", "source_uri": P, "score": 0.6}
        [served] = (await _query(monkeypatch, [dumped], expand=EXPAND))["knowledge"]["results"]

    assert _others(served) == (["docs/s.md"] if shadow else [])
    assert "linked_cut" not in served


# --- a reply budget -----------------------------------------------------------------------


async def test_a_reply_budget_gives_up_linked_items_before_any_hit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = []
    for i in range(5):
        uri = f"docs/h{i}.md"
        world.doc(uri)
        world.hub(uri, 10, prefix=f"t{i}")
        hits.append(_hit(uri, score=0.9 - i / 10))
    plain = await _knowledge(monkeypatch, hits)
    expanded = await _knowledge(monkeypatch, hits, expand=EXPAND)
    # What the expansion adds besides its linked items: the coverage leg.
    extra = _size({**expanded, "results": _without_linked(expanded["results"])}) - _size(plain)
    assert 0 < extra < 100

    for chars in (_size(plain), _size(plain) - 600, _size(plain) - 1200):
        cut = await _fit(plain, chars)
        shed = await _fit(expanded, chars + extra, args={"expand": EXPAND})
        assert shed["results"] == cut["results"], chars
        assert (shed.get("truncated"), shed.get("cut")) == (cut.get("truncated"), cut.get("cut"))
    assert cut["cut"]["dropped"] > 0  # the smallest budget left hits out of both


async def test_a_hit_that_gave_up_its_linked_items_keeps_the_fetch(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.hub(Q, 5, prefix="u")
    world.hub(P, 1)
    hits = [_hit(Q, score=0.9), _hit(P, score=0.5)]
    expand = {"links": {"limit": 2}}
    plain = await _knowledge(monkeypatch, hits)
    expanded = await _knowledge(monkeypatch, hits, expand=expand)
    args = {"expand": expand}
    held = expanded["results"][0]["linked_cut"]

    one = await _fit(expanded, _size(expanded) - 10, args=args)
    leaner = [links_expand.shed_linked(args, h, _http) for h in expanded["results"]]
    both = await _fit(expanded, _size({**expanded, "results": leaner}), args=args)

    assert "truncated" not in one and "truncated" not in both
    assert one["results"][0] == expanded["results"][0]  # the first hit keeps its items
    assert both["results"] == leaner
    assert _without_linked(both["results"]) == plain["results"]
    first, last = (h["linked_cut"] for h in both["results"])
    assert first == {**held, "reason": "reply_budget", "remaining": 5}
    assert last == {
        "reason": "reply_budget",
        "remaining": 1,
        "next": {
            "op": "knowledge.get",
            "arguments": {"namespace": "pub", "source_uri": P, "links": {}},
        },
    }


async def test_search_query_gives_up_linked_items_before_any_hit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 10)
    hits = [{"namespace": "pub", "source_uri": P, "score": 0.6, "content": "x" * 200}]
    plain = await _query(monkeypatch, hits)
    expanded = await _query(monkeypatch, hits, expand=EXPAND)
    extra = _size(
        {**expanded, "knowledge": {"results": _without_linked(expanded["knowledge"]["results"])}}
    ) - _size(plain)

    shed = await _fit(expanded, _size(plain) + extra, op="search.query", args={"expand": EXPAND})

    assert "truncated" not in shed
    assert shed["knowledge"]["results"] == plain["knowledge"]["results"]
    # The fit leaves the leg as the expansion answered it: the hit is still counted.
    leg = _leg(shed)
    assert leg is not None and leg == _leg(expanded)
    assert (leg["state"], leg["hits"]) == ("searched", 1)


def _http(call: Any) -> dict[str, Any]:
    return {"op": call.op, "arguments": call.arguments}


# --- search.query -------------------------------------------------------------------------


async def test_search_query_expands_its_knowledge_hits(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hub(P, 12)
    hits = [{"namespace": "pub", "source_uri": P, "score": 0.6}]

    plain = await _query(monkeypatch, hits)
    answer = await _query(monkeypatch, hits, expand={"links": {"limit": 20}})

    [hit] = answer["knowledge"]["results"]
    assert len(hit["linked"]) == 10 and hit["linked_cut"]["remaining"] == 2
    assert _without_linked(answer["knowledge"]["results"]) == plain["knowledge"]["results"]
    assert [a["field"] for a in answer["applied"]] == ["expand.links.limit"]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 1)


async def test_reply_without_expand_is_byte_identical(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(P, P, Q)

    answer = await _knowledge(monkeypatch, [_hit(P)])
    query = await _query(monkeypatch, [{"namespace": "pub", "source_uri": P, "score": 0.6}])

    assert "linked" not in answer["results"][0] and _leg(answer) is None
    assert "linked" not in query["knowledge"]["results"][0] and _leg(query) is None
    assert "applied" not in query and world.pages == []
    assert "linked" not in _hit(P).model_dump(mode="json")


# --- failure and refusal --------------------------------------------------------------------


async def test_failed_expansion_leaves_hits_and_marks_leg_unavailable(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc(Q)
    world.link(P, P, Q)
    hits = [_hit(P, score=0.9), _hit(Q, score=0.4)]
    plain = await _knowledge(monkeypatch, hits)

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the end read failed")

    monkeypatch.setattr(item_links_read.store, "end_rows", broken)
    answer = await _knowledge(monkeypatch, hits, expand=EXPAND)

    assert answer["results"] == plain["results"]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("unavailable", "INTERNAL_ERROR")
    assert answer["coverage"]["complete"] is False


async def test_a_failed_relation_check_runs_the_search_and_expands_no_hit(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relation check reads the registries of the namespaces the search reads before
    the search, for a name the addressed namespace lacks: one that fails refuses
    nothing, and the leg is unavailable with the hits as ranked."""
    world.doc(Q)
    world.link(P, P, Q, relation="fixes")
    world.reach.add("team")
    hits = [{"namespace": "pub", "source_uri": P, "score": 0.6}]
    plain = await _knowledge(monkeypatch, [_hit(P)])
    plain_query = await _query(monkeypatch, hits)
    load = world.load_relations_of

    async def failing(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        if "team" in namespaces:
            raise ConnectionError("the registry read failed")
        return await load(org, namespaces)

    monkeypatch.setattr(links_expand, "load_relations_of", failing)
    expand = {"links": {"relations": ["tracks"]}}  # a name `pub` does not register
    answer = await _knowledge(monkeypatch, [_hit(P)], expand=expand)
    query = await _query(monkeypatch, hits, knowledge=["pub", "team"], expand=expand)

    assert answer["results"] == plain["results"]
    assert query["knowledge"]["results"] == plain_query["knowledge"]["results"]
    for leg in (_leg(answer), _leg(query)):
        assert leg is not None and (leg["state"], leg["reason"]) == (
            "unavailable",
            "INTERNAL_ERROR",
        )
    assert world.pages == []


async def test_failed_expansion_names_the_leg_in_words(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the end read failed")

    monkeypatch.setattr(item_links_read.store, "end_rows", broken)

    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    summary = answer["coverage"]["summary"]
    assert "linked items" in summary and links_expand.LEG not in summary


def test_empty_expand_relations_is_refused() -> None:
    with pytest.raises(ModelError):
        KnowledgeSearchInput(
            org=ORG, namespace="pub", query="q", expand={"links": {"relations": []}}
        )
    with pytest.raises(ModelError):
        SearchInput(org=ORG, namespace="pub", query="q", expand={"links": {"limit": 101}})


async def test_a_relation_no_namespace_of_the_scope_registers_is_refused_before_the_search(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal turns on the namespaces the expansion may read, never on the hits that
    ranked: a name only a fan-out namespace without a hit registers is served."""
    world.reach.add("team")
    world.registries["team"] = relations.index((relations.RelationDef("tracks"),))
    searched: list[str] = []

    async def ranked(_input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        searched.append("knowledge.search")
        return KnowledgeSearchOutput(results=[_hit(P)], embedding_model="m")

    async def sections(_plan: Any, _deadline: Any) -> Any:
        searched.append("search.query")
        raise AssertionError("the search ran")

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ranked)
    monkeypatch.setattr(handler, "build_plan", _plan)
    monkeypatch.setattr(handler, "search_sections", sections)
    unknown = {"links": {"relations": ["shuts"]}}
    refusals = []
    for call in (
        knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(org=ORG, namespace="pub", query="q", expand=unknown)
        ),
        handler.handle_search(SearchInput(org=ORG, namespace="pub", query="q", expand=unknown)),
    ):
        with pytest.raises(ValidationError) as refused:
            await call
        refusals.append(refused.value)
    served = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"relations": ["tracks"]}})

    assert searched == []
    for refusal in refusals:
        assert refusal.extra == {"reason": "relation_unknown", "field": "expand.links.relations"}
        assert "registered here" in str(refusal)
    assert "linked" not in served["results"][0]  # `pub` registers no `tracks`
    leg = _leg(served)
    assert leg is not None and (leg["state"], leg["hits"]) == ("searched", 0)


async def test_a_relation_the_addressed_namespace_registers_reads_no_other_registry(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every registry holds the seed relations, so a name the addressed namespace
    registers is checked against its registry alone, however wide the fan-out, and the
    namespaces the search reads are not resolved for the check."""
    world.doc(Q)
    world.link(P, P, Q, relation="fixes")
    world.reach.update(f"team-{i}" for i in range(30))
    read: list[str] = []
    load, load_of = world.load_relations, world.load_relations_of

    async def recorded(org: str, namespace: str) -> relations.RelationIndex:
        read.append(namespace)
        return await load(org, namespace)

    async def recorded_of(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        read.extend(namespaces)
        return await load_of(org, namespaces)

    async def unresolved(_input: KnowledgeSearchInput) -> Any:
        raise AssertionError("the search scope was resolved")

    monkeypatch.setattr(links_expand, "load_relations", recorded)
    monkeypatch.setattr(links_expand, "load_relations_of", recorded_of)
    monkeypatch.setattr(knowledge_search, "_search_scope", unresolved)
    answer = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"relations": ["fixes"]}})

    assert set(read) == {"pub"}
    assert _others(answer["results"][0]) == [Q]


async def test_the_registries_of_the_searched_namespaces_are_read_in_one_statement(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name the addressed namespace lacks is looked up in the registries of the
    namespaces the search reads, all of them read together, whatever their number. The
    registry reads are tagged as the expansion's, the search's own scope read is not."""
    world.reach.update(f"team-{i}" for i in range(30))
    world.registries["team-29"] = relations.index((relations.RelationDef("tracks"),))
    batches: list[set[str]] = []
    tags: dict[str, str] = {}
    load_of = world.load_relations_of

    async def recorded_of(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        batches.append(set(namespaces))
        tags["registries"] = current_query_tag()
        return await load_of(org, namespaces)

    async def reads() -> list[str]:
        tags["scope"] = current_query_tag()
        return sorted(world.reach)

    monkeypatch.setattr(links_expand, "load_relations_of", recorded_of)
    expand = ExpandRequest.model_validate({"links": {"relations": ["tracks"]}})
    with query_tag("knowledge.search"):
        expanding = await links_expand.prepare(
            ORG, "pub", expand, op="knowledge.search", reads=reads
        )

    assert expanding is not None and expanding.failed is None
    assert batches == [{f"team-{i}" for i in range(30)}]
    assert tags == {"scope": "knowledge.search", "registries": links_expand.QUERY_TAG}


async def test_the_registries_of_the_hits_namespaces_are_read_a_bounded_few_at_once(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The expansion reads the registry of each namespace its hits are shown in, at most
    `_REGISTRY_READS_AT_ONCE` of them at once."""
    shown = [f"team-{i}" for i in range(3 * links_expand._REGISTRY_READS_AT_ONCE)]
    world.reach.update(shown)
    load = world.load_relations
    reading, most = 0, 0

    async def slow(org: str, namespace: str) -> relations.RelationIndex:
        nonlocal reading, most
        reading += 1
        most = max(most, reading)
        await asyncio.sleep(0.001)
        reading -= 1
        return await load(org, namespace)

    monkeypatch.setattr(links_expand, "load_relations", slow)
    answer = await _knowledge(monkeypatch, [_hit(P, ns=ns) for ns in shown], expand={"links": {}})

    leg = _leg(answer)
    assert leg is not None and leg["state"] == "searched"
    assert 1 < most <= links_expand._REGISTRY_READS_AT_ONCE


def _registered_only_in(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, ns: str
) -> tuple[str, str]:
    """A world where `ns`, which the reader reads, alone registers `tracks`, and its item
    `docs/a.md` tracks Q, while the links read's own fan-out is the addressed namespace
    alone, as an end user's is or a fan-out whose kinds leave `ns` out. The relation
    `tracks` and that item's address."""
    a = "docs/a.md"
    world.reach.add(ns)
    world.registries[ns] = relations.index((relations.RelationDef("tracks"),))
    world.doc(a, ns=ns)
    world.doc(Q, ns=ns)
    world.link(a, a, Q, ns=ns, relation="tracks")

    async def addressed_alone(org: str, namespace: str, scope: str, **_: Any) -> Split:
        return Split([namespace], [])

    monkeypatch.setattr(item_links_read, "namespaces_to_search", addressed_alone)
    return "tracks", a


async def test_an_end_user_naming_namespaces_is_checked_against_them(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An end user's links read reads the addressed namespace alone, but a search that
    names `namespaces` reads them: a relation only a named one registers is served
    there, as `knowledge.get` on the hit serves it."""
    relation, a = _registered_only_in(world, monkeypatch, "coll")
    monkeypatch.setattr(item_links_read, "is_end_user", lambda _auth: True)
    monkeypatch.setattr("server.auth.gateway.is_end_user", lambda _auth: True)

    expand = {"links": {"relations": [relation]}}
    answer = await _knowledge(monkeypatch, [_hit(a, ns="coll")], namespaces=["coll"], expand=expand)

    assert _others(answer["results"][0]) == [Q]


async def test_a_named_namespace_outside_the_fan_out_is_checked_against_its_registry(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named namespace the caller's fan-out leaves out, by its kind or past the cap,
    is read by the search, so a relation only it registers is served there."""
    relation, a = _registered_only_in(world, monkeypatch, "svc")

    expand = {"links": {"relations": [relation]}}
    answer = await _knowledge(monkeypatch, [_hit(a, ns="svc")], namespaces=["svc"], expand=expand)

    assert _others(answer["results"][0]) == [Q]


async def test_a_source_past_the_namespace_limit_is_checked_against_its_registry(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sources` reads a selected source in a namespace past the fan-out's limit in place
    of one that holds none, so a relation only that namespace registers is served on its
    hits."""
    relation, a = _registered_only_in(world, monkeypatch, "svc")
    world.reach.add("team")

    async def capped(org: str, namespace_scope: str | None, **_: Any) -> Fanout:
        return Fanout(org=org, namespaces=("pub", "team", "svc"), cap=1, ordered=True)

    monkeypatch.setattr(auth_fanout, "fanout_to_search", capped)
    expand = {"links": {"relations": [relation]}}
    answer = await _knowledge(
        monkeypatch,
        [_hit(a, ns="svc")],
        namespace_scope="all_mine",
        sources=["tickets"],
        expand=expand,
    )

    assert _others(answer["results"][0]) == [Q]


async def test_search_query_is_checked_against_what_its_knowledge_section_reads(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan's knowledge section reads the repository a code scope adds: a relation
    only the repository registers is served on its hits, and one it does not read is
    refused."""
    relation, a = _registered_only_in(world, monkeypatch, "repo")
    hits = [{"namespace": "repo", "source_uri": a, "score": 0.6}]
    expand = {"links": {"relations": [relation]}}

    answer = await _query(monkeypatch, hits, knowledge=["pub", "repo"], expand=expand)
    with pytest.raises(ValidationError) as refused:
        await _query(monkeypatch, hits, knowledge=["pub"], expand=expand)

    assert _others(answer["knowledge"]["results"][0]) == [Q]
    assert refused.value.extra["reason"] == "relation_unknown"


async def test_a_relation_check_past_the_op_budget_cuts_the_expansion_off(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check runs within the op's budget: past it, nothing is refused, the search
    runs, and the leg is cut off with no hit expanded and no end read."""
    world.reach.add("team")
    world.doc(Q)
    world.link(P, P, Q, relation="fixes")

    async def slow(org: str, namespaces: Any) -> dict[str, relations.RelationIndex]:
        await asyncio.sleep(5)
        raise AssertionError("the check outlived the budget")

    monkeypatch.setattr(links_expand, "load_relations_of", slow)
    monkeypatch.setattr(links_expand, "request_time_left_s", lambda _op: 0.01)
    answer = await _knowledge(monkeypatch, [_hit(P)], expand={"links": {"relations": ["tracks"]}})

    assert "linked" not in answer["results"][0]
    leg = _leg(answer)
    assert leg is not None and (leg["state"], leg["reason"]) == ("cut_off", "deadline")
    assert world.pages == []


@pytest.mark.parametrize("knowledge", [None, ConnectionError("the scope read failed")])
async def test_a_search_without_a_knowledge_section_checks_and_names_nothing(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch, knowledge: KnowledgeReads
) -> None:
    """No other section's hit carries linked items: a plan whose knowledge section does
    not run, or reads nothing as its scope failed, reads no registry, refuses no name,
    names no clamp and adds no leg."""
    read: list[str] = []

    async def recorded(org: str, namespace: str) -> relations.RelationIndex:
        read.append(namespace)
        return relations.index(())

    monkeypatch.setattr(links_expand, "load_relations", recorded)
    expand = {"links": {"relations": ["shuts"], "limit": 50}}
    answer = await _query(monkeypatch, [], knowledge=knowledge, expand=expand)

    assert read == []
    assert not any(a["field"].startswith("expand") for a in answer.get("applied", ()))
    assert _leg(answer) is None


async def test_the_reads_after_a_scope_that_marks_the_request_run_as_private_work(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope's source plan may be the first read to mark the request mirrored: the
    reads after it, and the note of a failure, run as private work from there."""
    world.doc(Q)
    world.link(P, P, Q)
    marked: list[bool] = []
    private: list[bool] = []
    scope_for, expand = item_links_read.scope_for, item_links_read.expand

    async def marking(*args: Any, **kwargs: Any) -> Any:
        scope = await scope_for(*args, **kwargs)
        marked.append(True)
        return scope

    async def expanding(*args: Any, **kwargs: Any) -> Any:
        private.append(diagnostics.codes_only())
        return await expand(*args, **kwargs)

    monkeypatch.setattr(item_links_read, "scope_for", marking)
    monkeypatch.setattr(item_links_read, "expand", expanding)
    monkeypatch.setattr(links_expand.request_work, "mirror_marked", lambda: bool(marked))
    answer = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the end read failed")

    def noted(*_a: Any, **_k: Any) -> None:
        private.append(diagnostics.codes_only())

    marked.clear()
    monkeypatch.setattr(item_links_read.store, "end_rows", broken)
    monkeypatch.setattr(links_expand.degradations, "partial", noted)
    failed = await _knowledge(monkeypatch, [_hit(P)], expand=EXPAND)

    assert _others(answer["results"][0]) == [Q]
    assert "linked" not in failed["results"][0]
    assert private == [True, True, True]
    assert not diagnostics.codes_only()


async def test_a_reply_without_linked_items_is_cut_as_without_a_shed_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply whose hits carry nothing to shed is cut as a shape without the hook cuts
    it."""
    hits = [_hit(f"docs/h{i}.md", score=0.9 - i / 10) for i in range(5)]
    plain = await _knowledge(monkeypatch, hits)
    shape = OPERATIONS_BY_NAME["knowledge.search"].reply_shape
    assert shape is not None and shape.shed is not None
    chars = _size(plain) - 300

    cut = await _fit(plain, chars)
    unshed = await _fit(plain, chars, shape=dataclasses.replace(shape, shed=None))

    assert cut == unshed
    assert cut["cut"]["dropped"] > 0


async def test_a_search_at_a_past_time_refuses_expand(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both ops refuse `expand` at a past time before they check its relations, so a name
    no namespace registers is refused as a past-time read, with no registry read."""
    read: list[str] = []

    async def recorded(org: str, namespace: str) -> relations.RelationIndex:
        read.append(namespace)
        return relations.index(())

    monkeypatch.setattr(links_expand, "load_relations", recorded)
    unknown = {"links": {"relations": ["shuts"]}}
    with pytest.raises(PastTimeUnsupportedError, match="expand"):
        await handler.handle_search(
            SearchInput(
                org=ORG, namespace="pub", query="q", as_of="2026-01-01T00:00:00Z", expand=unknown
            )
        )
    with pytest.raises(PastTimeUnsupportedError, match="expand"):
        await knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(
                org=ORG,
                namespace="pub",
                query="q",
                known_as_of="2026-01-01T00:00:00Z",
                expand=unknown,
            )
        )
    assert read == []


@pytest.mark.parametrize("name", ["search.query", "knowledge.search"])
def test_a_build_without_expand_names_it_ignored(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    fields: dict[str, Any] = {
        f: (info.annotation, info)
        for f, info in op.input_model.model_fields.items()
        if f != "expand"
    }
    before = create_model("Before", **fields)  # type: ignore[call-overload]
    args = {"org": ORG, "namespace": "pub", "query": "q", "expand": {"links": {}}}
    older = dataclasses.replace(op, input_model=before)

    assert ignored_block(older, args)["ignored_args"] == ["expand"]
    assert ignored_block(op, args) == {}


def test_the_expansion_leg_finishes_into_the_answer_coverage() -> None:
    cov = Coverage(complete=True, summary="")
    coverage_add_leg(cov, LegCoverage(leg="knowledge", state="searched", hits=1))
    coverage_add_leg(cov, LegCoverage(leg=links_expand.LEG, state="searched", hits=1))
    done = finish_coverage(cov, empty=False, view="full")
    assert done.complete and [leg.leg for leg in done.legs] == ["knowledge", links_expand.LEG]
