"""The seed vocabulary passes the check a registration does, no spelling or inverse
repeats across it, and the decision relations are reserved for decision lineage."""

from __future__ import annotations

import pytest

from server.identity.domain import relations
from server.identity.domain.relation_seed import SEED
from server.knowledge.domain.addresses import DECISION_END

# A board's status and its declared fields' values, keyed by field id (`field.<id>`).
_ATTRIBUTES = {
    "member_of": (
        relations.AttributeDef("status", "keyword"),
        relations.AttributeDef("field.*", "keyword"),
    )
}


@pytest.mark.parametrize("rel", SEED, ids=lambda r: r.name)
def test_every_seed_relation_passes_the_registration_check(rel: relations.RelationDef) -> None:
    others = relations.index([]).relations
    rest = relations.spelled_by(d for n, d in others.items() if n != rel.name)
    assert relations.check_definition(rel, rest, attributes_max=2) is None
    direction = ("item", DECISION_END) if rel.name == "decided_in" else None
    assert (rel.origin, rel.status, rel.direction, rel.cardinality) == (
        "seed",
        "accepted",
        direction,
        "",
    )
    assert rel.attributes == _ATTRIBUTES.get(rel.name, ())
    assert rel.description and "\n" not in rel.description


def test_the_seed_names_the_fifteen_relations() -> None:
    assert [r.name for r in SEED] == [
        "references",
        "duplicate_of",
        "parent_of",
        "blocks",
        "fixes",
        "reverts",
        "backport_of",
        "caused_by",
        "mentions",
        "member_of",
        "moved_to",
        "decided_in",
        "supersedes",
        "restates",
        "revises",
    ]


def test_the_decision_relations_are_reserved_with_their_inverses_ends_and_class() -> None:
    decisions = {"decided_in", "supersedes", "restates", "revises"}
    assert {r.name for r in SEED if r.reserved} == decisions
    assert {r.name for r in SEED if relations.is_reserved(r.name)} == decisions
    decision = (DECISION_END,)
    assert DECISION_END == "item:decision"
    shapes = {
        r.name: (r.inverse, r.from_types, r.to_types, r.authority_class) for r in SEED if r.reserved
    }
    assert shapes == {
        "decided_in": ("decided_from", ("item",), decision, "strong"),
        "supersedes": ("superseded_by", decision, decision, "strong"),
        "restates": ("restated_by", decision, decision, "strong"),
        "revises": ("revised_by", decision, decision, "strong"),
    }


def test_no_spelling_repeats_and_every_inverse_is_unique() -> None:
    spellings = [relations.fold(s) for r in SEED for s, _inverse in r.spellings()]
    assert len(spellings) == len(set(spellings))
    inverses = [r.inverse for r in SEED]
    assert all(inverses) and len(inverses) == len(set(inverses))
    assert len(relations.index([]).spellings) == len(spellings)


def test_the_stored_tracker_spellings_are_aliases() -> None:
    ix = relations.index([])
    assert ix.spellings["related_to"] == ("references", False)
    assert ix.spellings["backports"] == ("backport_of", False)
