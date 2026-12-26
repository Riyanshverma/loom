"""The view a plan checks each row against follows every row it puts in place, as reading
and indexing the rows again would (`ontology_plan_apply.PlanView`)."""

from __future__ import annotations

from collections.abc import Callable
from functools import cached_property
from typing import Any

from server.identity.app import namespace_ontology as onto
from server.identity.app.ontology_plan_apply import PlanView
from server.identity.domain import relation_map, relations
from tests.unit._ontology_rows import stored_row


def test_the_words_held_and_live_counts_follow_each_row_put_in_place() -> None:
    view = PlanView(
        [
            stored_row("entity_type", "customer", aliases=["client"]),
            stored_row("relation_verb", "owns", inverse="owned_by", aliases=["has"]),
        ]
    )
    held = view.words_held
    puts = [
        # before customer by key: takes the alias customer held
        stored_row("entity_type", "buyer", aliases=["client", "purchaser"]),
        # a name holds a word before any alias does
        stored_row("attribute", "client"),
        # a relation this build cannot read
        stored_row("relation_verb", "zz_odd", attributes="{bad", aliases=["purchaser"]),
        # a pending term holds no word, but counts toward the limits
        stored_row("entity_type", "draft", status="pending", aliases=["has"]),
        # a term that held words changes them
        stored_row("entity_type", "customer", aliases=["patron"]),
        # a hidden seed relation holds no word and counts toward nothing
        stored_row("relation_verb", "fixes", status="tombstoned_follows"),
    ]
    for row in puts:
        view.put(row)
        # the one index, each term's words moved in place rather than every term's indexed
        # again
        assert view.words_held is held, row["name"]
        fresh = onto.LayersView([dict(r) for r in view.rows])
        assert held == fresh.words_held, row["name"]
        assert view.live == fresh.live, row["name"]
    others = onto._Others(held, ("entity_type", "nobody"))
    assert others.holder("client") == (None, view.rows[view.at[("attribute", "client")]])
    assert others.holder("purchaser")[1]["name"] == "buyer"
    assert others.unreadable_holder("purchaser")[1]["name"] == "zz_odd"
    assert others.unreadable_holder("client") is None
    # customer's old alias left the index with its put
    assert others.holder("patron")[1]["name"] == "customer"
    assert ("entity_type", "customer") not in held.by_word["client"]
    assert others.holder("has") is not None and view.live["entity_type"] == 3
    # a write's own term is left out by lookup: buyer's check of `client` meets the
    # attribute, and its own alias `purchaser` meets only the relation
    buyer = onto._Others(held, ("entity_type", "buyer"))
    assert buyer.holder("purchaser")[1]["name"] == "zz_odd" and buyer.count("purchaser") == 1


def test_the_merged_terms_and_live_types_follow_each_row_put_in_place() -> None:
    view = PlanView(
        [
            stored_row("entity_type", "component"),
            stored_row("entity_type", "service", parent_type="component"),
            stored_row("relation_verb", "service"),
        ]
    )
    terms, types, children = view.terms, view.live_types, view.type_children
    puts = [
        # moves under another parent type
        stored_row("entity_type", "service", parent_type="system"),
        stored_row("entity_type", "system", status="pending"),
        # a relation of the same name leaves the type as it is
        stored_row("relation_verb", "service", status="tombstoned"),
        # a retired type leaves the live types and its parent type's subtypes
        stored_row("entity_type", "service", status="tombstoned", parent_type="system"),
        stored_row("entity_type", "worker", parent_type="component"),
    ]
    for row in puts:
        view.put(row)
        fresh = onto.LayersView([dict(r) for r in view.rows])
        # the same objects, written in place rather than built again per row
        assert view.terms is terms and view.live_types is types, row["name"]
        assert view.type_children is children, row["name"]
        assert dict(view.terms.by_key) == dict(fresh.terms.by_key), row["name"]
        assert types == fresh.live_types, row["name"]
        assert {p: c for p, c in children.items() if c} == fresh.type_children, row["name"]
    assert children["component"] == {"worker"} and "service" not in types


def test_the_relations_spellings_follow_each_row_put_in_place() -> None:
    view = PlanView(
        [
            stored_row("relation_verb", "owns", inverse="owned_by", aliases=["has"]),
            # a seed relation's row that sets a relation field of its own
            stored_row("relation_verb", "fixes", inverse="fixed_by", aliases=["repairs"]),
        ]
    )
    spelled, claims = view.spelled_by, view.spelling_claims
    puts = [
        stored_row("relation_verb", "employs", inverse="employed_by"),
        # a relation's spellings change
        stored_row("relation_verb", "owns", inverse="owned_by", aliases=["holds"]),
        # a retired relation keeps its spellings in the registry, and claims no stored form
        stored_row("relation_verb", "employs", status="tombstoned", inverse="employed_by"),
        stored_row("relation_verb", "manages", status="pending", inverse="managed_by"),
        # a hidden seed relation
        stored_row("relation_verb", "fixes", status="tombstoned_follows"),
        # an entity type of a relation's name moves neither
        stored_row("entity_type", "owns"),
    ]
    for row in puts:
        view.put(row)
        fresh = PlanView([dict(r) for r in view.rows])
        # the same indexes, each relation moved in place rather than every one folded again
        assert view.spelled_by is spelled and view.spelling_claims is claims, row["name"]
        assert spelled == fresh.spelled_by, row["name"]
        assert _sorted(claims) == _sorted(fresh.spelling_claims), row["name"]
    assert set(spelled.by_fold["holds"]) == {"owns"} and "has" not in spelled.by_fold
    assert "employed_by" in spelled.by_fold and "employed_by" not in claims.by_stored


def _sorted(claims: relation_map.SpellingClaims) -> dict[str, list[relation_map.Spelled]]:
    return {form: sorted(spelled) for form, spelled in claims.by_stored.items()}


def _by_name(defs: list[relations.RelationDef]) -> dict[str, relations.RelationDef]:
    return {d.name: d for d in defs}


# Each cached property of the view, as compared with a fresh view's: `put` keeps it in
# place or drops it to be built again. A new one fails the first assertion below until
# `put` handles it and it is listed here.
_FOLLOWED: dict[str, Callable[[Any], Any]] = {
    "at": dict,
    "by_key": dict,
    "terms": lambda t: (dict(t.by_key), t.unreadable),
    "memory_fact_defs": _by_name,
    "spelling_claims": _sorted,
    "holders": list,
    "holder_words": dict,
    "words_held": lambda w: w.by_word,
    "live": lambda c: +c,
    "live_types": dict,
    "type_children": lambda c: {p: s for p, s in c.items() if s},
    "defs": _by_name,
    "spelled_by": lambda s: s.by_fold,
}


def test_every_cached_property_of_the_view_follows_each_row_put_in_place() -> None:
    cached = {
        name
        for cls in PlanView.__mro__
        for name, value in vars(cls).items()
        if isinstance(value, cached_property)
    }
    assert cached == set(_FOLLOWED)
    view = PlanView(
        [
            stored_row("entity_type", "component", aliases=["part"]),
            stored_row("entity_type", "service", parent_type="component"),
            stored_row("relation_verb", "owns", inverse="owned_by", aliases=["has"]),
            stored_row("relation_verb", "fixes", inverse="fixed_by", aliases=["repairs"]),
            stored_row("attribute", "tier"),
        ]
    )
    for name in _FOLLOWED:  # each built before the first put, so each must follow it
        getattr(view, name)
    puts = [
        stored_row("entity_type", "system", status="pending", aliases=["platform"]),
        stored_row("entity_type", "service", parent_type="system", aliases=["svc"]),
        stored_row("entity_type", "component", aliases=["module"]),
        stored_row("relation_verb", "employs", inverse="employed_by", aliases=["hires"]),
        stored_row("relation_verb", "owns", inverse="owned_by", aliases=["holds"]),
        stored_row("relation_verb", "fixes", status="tombstoned_follows"),
        stored_row("relation_verb", "employs", status="tombstoned", inverse="employed_by"),
        stored_row("entity_type", "service", status="tombstoned", parent_type="system"),
        stored_row("attribute", "tier", status="tombstoned"),
        stored_row("attribute", "region"),
    ]
    for row in puts:
        view.put(row)
        fresh = PlanView([dict(r) for r in view.rows])
        for name, compared in _FOLLOWED.items():
            assert compared(getattr(view, name)) == compared(getattr(fresh, name)), (
                row["name"],
                name,
            )
