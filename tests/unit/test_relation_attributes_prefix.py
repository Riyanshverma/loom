"""An attribute family (`field.*`) of a relation: a link may carry any of its members,
`field.<member>`, each of the family's type, while a name neither declared nor a member is
still refused; a relation that declares a family caps a link's attributes, its members
counted; and only the seed relation of its name declares one."""

from __future__ import annotations

import dataclasses

from server.identity.domain import relations
from server.identity.domain.relation_seed import SEED

MEMBER_OF = next(r for r in SEED if r.name == "member_of")
REFERENCES = next(r for r in SEED if r.name == "references")


def test_a_family_admits_its_members() -> None:
    got = relations.check_attributes(
        MEMBER_OF, {"status": "Done", "field.PVTF_x": "3", "field.PVTSSF-a_1": "Q1"}
    )
    assert got == {"status": "Done", "field.PVTF_x": "3", "field.PVTSSF-a_1": "Q1"}


def test_a_name_outside_the_family_is_still_unknown() -> None:
    for name in ("colour", "field.", "field.a.b", "fields.x"):
        refused = relations.check_attributes(MEMBER_OF, {name: "red"})
        assert isinstance(refused, relations.Refusal)
        assert refused.reason == "attribute_unknown"


def test_the_cap_counts_a_familys_members() -> None:
    attrs = {"status": "Done", "field.a": "1", "field.b": "2"}
    refused = relations.check_attributes(MEMBER_OF, attrs, attributes_max=2)
    assert isinstance(refused, relations.Refusal) and refused.reason == "attributes_max"
    assert relations.check_attributes(MEMBER_OF, attrs, attributes_max=3) == attrs


def test_a_relation_without_a_family_keeps_its_rules() -> None:
    refused = relations.check_attributes(REFERENCES, {"field.a": "1"}, attributes_max=0)
    assert isinstance(refused, relations.Refusal) and refused.reason == "attribute_unknown"


def _rest(name: str) -> relations.SpelledBy:
    every = relations.index([]).relations
    return relations.spelled_by(d for n, d in every.items() if n != name)


def test_only_the_seed_relation_of_its_name_declares_a_family() -> None:
    copy = dataclasses.replace(MEMBER_OF, origin="namespace")
    assert relations.check_definition(copy, _rest("member_of"), attributes_max=16) is None
    own = dataclasses.replace(MEMBER_OF, name="belongs_in", inverse="", origin="namespace")
    refused = relations.check_definition(own, _rest("belongs_in"), attributes_max=16)
    assert refused is not None
    assert (refused.reason, refused.field) == ("relation_attribute", "attributes[1].name")
    required = dataclasses.replace(
        MEMBER_OF,
        attributes=(relations.AttributeDef("field.*", "keyword", required=True),),
        origin="seed",
    )
    refused = relations.check_definition(required, _rest("member_of"), attributes_max=16)
    assert refused is not None and refused.field == "attributes[0].required"
