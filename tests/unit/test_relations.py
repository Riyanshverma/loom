"""The relation registry's pure rules: spelling folds, the registration check, the index
over the seed, link normalisation, attribute parsing and the authority settle."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from server.identity.domain import relations, type_tree
from server.identity.domain.relations import (
    AttributeDef,
    Normalised,
    Refusal,
    RelationDef,
    RelationIndex,
    check_attributes,
    check_definition,
    fold,
    from_row,
    index,
    normalise,
    settle_authority,
    unknown_text,
)

SEED = index([])


def _check(
    rel: RelationDef, others: relations.RelationIndex = SEED, *, most: int | None = 16
) -> Refusal | None:
    return check_definition(
        rel, relations.spelled_by(others.relations.values()), attributes_max=most
    )


@pytest.mark.parametrize(
    ("spelling", "folded"),
    [("Fixed by", "fixed_by"), ("fixed-by", "fixed_by"), ("  FIXES ", "fixes"), ("a - b", "a_b")],
)
def test_an_upstream_spelling_folds_to_a_relation_name(spelling: str, folded: str) -> None:
    assert fold(spelling) == folded


@pytest.mark.parametrize(
    ("rel", "refusal"),
    [
        (RelationDef("Fixes", inverse="x"), Refusal("relation_name", "name", "Fixes")),
        (
            RelationDef("closes", from_types=("item", "thing")),
            Refusal("relation_endpoint", "from_types[1]", "thing"),
        ),
        (
            RelationDef("closes", to_types=("entity:Person",)),
            Refusal("relation_endpoint", "to_types[0]", "entity:Person"),
        ),
        (
            RelationDef("closes", direction=("item:change", "")),
            Refusal("relation_direction", "direction", "item:change"),
        ),
        (
            RelationDef("closes", direction=("item:change", "item:issue->item")),
            Refusal("relation_direction", "direction", "item:change->item:issue->item"),
        ),
        (
            RelationDef("closes", from_types=("entity",), direction=("item:change", "item:issue")),
            Refusal("relation_direction", "direction", "item:change->item:issue"),
        ),
        (
            RelationDef("closes", inverse="Closed By"),
            Refusal("relation_name", "inverse", "Closed By"),
        ),
        (
            RelationDef("closes", aliases=("shuts", "9lives")),
            Refusal("relation_name", "aliases[1]", "9lives"),
        ),
    ],
)
def test_a_bad_definition_is_refused_with_its_field(rel: RelationDef, refusal: Refusal) -> None:
    assert _check(rel) == refusal


@pytest.mark.parametrize(
    ("attributes", "field", "detail"),
    [
        ((AttributeDef("Sev", "keyword"),), "attributes[0].name", "is not an attribute name"),
        (
            (AttributeDef("sev", "keyword"), AttributeDef("sev", "number")),
            "attributes[1].name",
            "repeats the attribute sev",
        ),
        ((AttributeDef("sev", "colour"),), "attributes[0].type", "is not one of keyword"),
        ((AttributeDef("sev", "enum"),), "attributes[0].enum", "is empty"),
        ((AttributeDef("sev", "keyword", ("a",)),), "attributes[0].enum", "lists values"),
        (
            (AttributeDef("sev", "enum", tuple(f"v{i}" for i in range(33))),),
            "attributes[0].enum",
            "lists 33 values, more than 32",
        ),
        (
            (AttributeDef("sev", "enum", ("ok", "x" * 65)),),
            "attributes[0].enum[1]",
            "is not 1 to 64",
        ),
    ],
)
def test_a_bad_attribute_is_refused_with_its_path(
    attributes: tuple[AttributeDef, ...], field: str, detail: str
) -> None:
    refused = _check(RelationDef("closes", attributes=attributes))
    assert refused is not None
    assert (refused.reason, refused.field) == ("relation_attribute", field)
    assert refused.detail.startswith(detail)


def test_more_attributes_than_the_setting_are_refused() -> None:
    rel = RelationDef(
        "closes", attributes=tuple(AttributeDef(f"a{i}", "keyword") for i in range(3))
    )
    assert _check(rel, most=3) is None
    assert _check(rel, most=2) == Refusal("relation_attributes_max", "attributes", "3")
    # No limit: the call keeps the stored attributes.
    assert _check(rel, most=None) is None


def test_a_stemmed_memory_verb_without_relation_fields_passes() -> None:
    assert _check(RelationDef("manag_by")) is None
    assert _check(RelationDef("Works At " + "x" * 190)) is None
    # A memory verb may share a seed spelling: it registered before relations existed.
    assert _check(RelationDef("causes")) is None


def test_an_alias_another_relation_spells_is_refused_naming_it() -> None:
    assert _check(RelationDef("triggers", aliases=("sets_off", "causes"))) == Refusal(
        "relation_alias_conflict", "aliases[1]", "causes", "caused_by"
    )
    # The name and the inverse are spellings too, whatever the other relation's status.
    retired = index([RelationDef("closes", inverse="closed_by", status="tombstoned")])
    assert _check(RelationDef("shuts", inverse="closes"), retired) == Refusal(
        "relation_alias_conflict", "inverse", "closes", "closes"
    )
    assert _check(RelationDef("fixed_by", inverse="fixes_up")) == Refusal(
        "relation_alias_conflict", "name", "fixed_by", "fixes"
    )


def test_a_clash_names_the_first_own_spelling_then_its_first_holder_by_name() -> None:
    others = index(
        [
            RelationDef("z_rel", inverse="z_rel_by", aliases=("alpha",)),
            RelationDef("b_rel", inverse="b_rel_by", aliases=("beta",)),
            RelationDef("a_rel", inverse="a_rel_by", aliases=("beta",)),
        ]
    )
    # alpha comes first among the new relation's spellings, whoever holds beta
    both = RelationDef("new_rel", inverse="new_rel_by", aliases=("alpha", "beta"))
    assert _check(both, others) == Refusal(
        "relation_alias_conflict", "aliases[0]", "alpha", "z_rel"
    )
    # of the relations that spell beta, a_rel comes first by name
    beta = RelationDef("new_rel", inverse="new_rel_by", aliases=("beta",))
    assert _check(beta, others) == Refusal("relation_alias_conflict", "aliases[0]", "beta", "a_rel")


def test_an_override_of_a_seed_relation_does_not_conflict_with_the_seed_entry() -> None:
    assert (
        _check(RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue")))
        is None
    )


def test_an_entry_of_a_seed_name_is_checked_with_the_seed_fields_it_takes() -> None:
    # `blocks` overridden without `blocked_by`, which another relation then took: following
    # the seed again would spell `blocked_by` twice.
    others = index(
        [RelationDef("blocks", inverse="stopped_by"), RelationDef("halts", aliases=("blocked_by",))]
    )
    assert _check(RelationDef("blocks", description="ours"), others) == Refusal(
        "relation_alias_conflict", "inverse", "blocked_by", "halts"
    )
    assert _check(RelationDef("blocks"), SEED) is None


@pytest.mark.parametrize("status", ["accepted", "pending", "tombstoned"])
def test_a_memory_verb_yields_the_spelling_another_relation_holds(status: str) -> None:
    verb = RelationDef("fixed_by", status=status)
    # Alone with the seed: `fixed_by` stays the inverse of `fixes`.
    ix = index([verb])
    assert ix.spellings["fixed_by"] == ("fixes", True)
    assert normalise(
        ix, "fixed_by", "item:issue", "item:change", "issue/1", "change/9"
    ) == Normalised("fixes", "change/9", "issue/1", True, ix.relations["fixes"])
    # Beside an override of `fixes` registered after it: neither claim is dropped, and
    # the override is saved with its own inverse.
    override = RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))
    assert _check(override, index([verb])) is None
    for rows in ([verb, override], [override, verb]):
        assert index(rows).spellings["fixed_by"] == ("fixes", True)
    # A spelling no relation with fields holds is the memory verb's own.
    assert index([RelationDef("manag_by", status=status)]).spellings["manag_by"] == (
        "manag_by",
        False,
    )


def test_a_memory_verb_never_drops_a_spelling(caplog: pytest.LogCaptureFixture) -> None:
    override = RelationDef("fixes", inverse="fixed_by")
    with caplog.at_level(logging.WARNING):
        ix = index([RelationDef("fixed_by"), override, RelationDef("related_to")])
    assert ix.spellings["fixed_by"] == ("fixes", True)
    assert ix.spellings["related_to"] == ("references", False)
    assert caplog.records == []


def test_an_alias_that_is_the_relations_own_inverse_is_refused() -> None:
    assert _check(RelationDef("closes", inverse="closed_by", aliases=("closed_by",))) == Refusal(
        "relation_alias_conflict", "aliases[0]", "closed_by", "closes"
    )


def _row(name: str, **fields: object) -> dict[str, object]:
    return {
        "kind": "relation_verb",
        "name": name,
        "status": "accepted",
        "description": "",
        "cardinality": "",
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        **fields,
    }


def test_a_stored_row_parses_into_its_definition() -> None:
    row = _row(
        "fixes",
        inverse="fixed_by",
        direction="item:change->item:issue",
        authority_class="strong",
        from_types=["item:change"],
        to_types=["item:issue"],
        attributes=json.dumps([{"name": "sev", "type": "enum", "enum": ["low"], "required": True}]),
        aliases=["closes"],
        cardinality="many",
        status="pending",
    )
    assert from_row(row) == RelationDef(
        "fixes",
        inverse="fixed_by",
        direction=("item:change", "item:issue"),
        authority_class="strong",
        from_types=("item:change",),
        to_types=("item:issue",),
        attributes=(AttributeDef("sev", "enum", ("low",), True),),
        aliases=("closes",),
        cardinality="many",
        status="pending",
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"attributes": "not json"},
        {"attributes": json.dumps([{"name": "sev", "type": "colour"}])},
        {"attributes": json.dumps({"name": "sev"})},
        {"direction": "item:change"},
        {"authority_class": "absolute"},
    ],
)
def test_a_row_this_build_cannot_parse_is_none(fields: dict[str, object]) -> None:
    assert from_row(_row("fixes", **fields)) is None


def test_attributes_round_trip_through_the_stored_json() -> None:
    attributes = (
        AttributeDef("sev", "enum", ("low", "high"), True),
        AttributeDef("at", "datetime"),
    )
    stored = relations.attributes_json(attributes)
    assert json.loads(stored) == [
        {"name": "sev", "type": "enum", "enum": ["low", "high"], "required": True},
        {"name": "at", "type": "datetime"},
    ]
    assert from_row(_row("x", attributes=stored)) == RelationDef("x", attributes=attributes)


def test_the_index_merges_the_seed_under_the_namespace() -> None:
    override = RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))
    ix = index([override, RelationDef("closes", aliases=("shuts",))])
    assert ix.get("fixes") == override
    assert ix.get("closes") is not None and ix.spellings["shuts"] == ("closes", False)
    assert ix.get("blocks") == relations.seed_entry("blocks")
    assert ix.inverse_of("fixes") == "fixed_by" and ix.inverse_of("nothing") == ""
    assert set(ix.relations) == {d.name for d in relations.seed()} | {"closes"}


def test_an_entry_of_a_seed_name_without_relation_fields_takes_the_seeds() -> None:
    ix = index([RelationDef("mentions", status="pending", description="ours", cardinality="many")])
    seed = relations.seed_entry("mentions")
    assert seed is not None
    assert ix.get("mentions") == RelationDef(
        "mentions",
        inverse=seed.inverse,
        authority_class="lead",
        from_types=seed.from_types,
        to_types=seed.to_types,
        status="pending",
        description="ours",
        cardinality="many",
        origin="namespace",
    )


def test_a_tombstoned_seed_name_retires_the_seed_relation() -> None:
    ix = index([RelationDef("backport_of", status="tombstoned")])
    assert normalise(ix, "backports", "item", "item", "a", "b") == Refusal(
        "relation_retired", "relation", "backport_of"
    )


def test_a_namespace_spelling_shadows_the_seeds() -> None:
    ix = index([RelationDef("triggers", aliases=("causes",))])
    assert ix.spellings["causes"] == ("triggers", False)
    assert ix.spellings["caused_by"] == ("caused_by", False)


def test_a_spelling_two_namespace_entries_claim_is_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        ix = index(
            [RelationDef("closes", aliases=("shuts",)), RelationDef("ends", aliases=("shuts",))]
        )
    assert "shuts" not in ix.spellings
    assert ix.spellings["closes"] == ("closes", False) and ix.spellings["ends"] == ("ends", False)
    assert normalise(ix, "shuts", "item", "item", "a", "b") == Refusal(
        "relation_unknown", "relation", "shuts"
    )
    assert [r.message for r in caplog.records] == [
        "relation spelling shuts is claimed by closes and ends; links under it are refused (spellings dropped: 1)"
    ]


def test_an_entry_this_build_cannot_read_refuses_its_name_and_the_seeds_spellings() -> None:
    # A `fixes` row a later build wrote is never read as the seed's `fixes`, and a memory
    # verb does not take a spelling the row may hold.
    ix = index([RelationDef("fixed_by")], unreadable=["fixes", "closes"])
    assert ix.get("fixes") is None and ix.get("blocks") == relations.seed_entry("blocks")
    for spelling in ("fixes", "Fixed by", "closes"):
        assert normalise(ix, spelling, "item", "item", "a", "b") == Refusal(
            "relation_unknown", "relation", spelling
        )
    assert ix.spellings["blocked_by"] == ("blocks", True)


_RULE = '{"path":[{"direction":"out","optional":false,"relation":"fixes"}],"project":""}'


def test_a_stored_row_reads_its_derived_rule() -> None:
    assert from_row(_row("affects", derived_json=_RULE)) == RelationDef("affects", derived=_RULE)
    assert from_row(_row("affects")) == RelationDef("affects")


def test_a_derived_rule_claims_its_name_and_is_served_as_stored() -> None:
    ix = index([RelationDef("affects", derived=_RULE), RelationDef("blocks", derived=_RULE)])
    assert ix.spellings["affects"] == ("affects", False)
    # A seed name taken by a rule keeps none of the seed's fields or spellings.
    assert ix.relations["blocks"] == RelationDef("blocks", derived=_RULE)
    assert "blocked_by" not in ix.spellings
    # The names no links read reads a row under, built once with the index.
    assert ix.derived_names == ("affects", "blocks") and index(()).derived_names == ()


def test_a_derived_rule_and_a_relation_may_not_share_a_spelling() -> None:
    assert _check(RelationDef("related_to", derived=_RULE)) == Refusal(
        "relation_alias_conflict", "name", "related_to", "references"
    )
    ruled = index([RelationDef("affects", derived=_RULE)])
    assert _check(RelationDef("closes", aliases=("affects",)), ruled) == Refusal(
        "relation_alias_conflict", "aliases[0]", "affects", "affects"
    )
    assert _check(RelationDef("affects", derived=_RULE), ruled) is None


def test_a_link_under_a_derived_rule_is_refused() -> None:
    ix = index([RelationDef("affects", derived=_RULE)])
    assert normalise(ix, "Affects", "item", "item", "a", "b") == Refusal(
        "derived_relation", "relation", "affects"
    )


def test_a_namespace_without_relation_verbs_shares_the_seed_index() -> None:
    assert index([]) is SEED and index([RelationDef("closes")]) is not SEED
    assert set(SEED.relations) == {d.name for d in relations.seed()}


def test_the_inverse_spelling_swaps_the_ends() -> None:
    ix = index([RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))])
    assert normalise(
        ix, "fixed_by", "item:issue", "item:change", "issue/1", "change/9"
    ) == Normalised("fixes", "change/9", "issue/1", True, ix.relations["fixes"])


def test_a_forward_spelling_stated_against_the_direction_is_swapped() -> None:
    ix = index([RelationDef("fixes", inverse="fixed_by", direction=("item:change", "item:issue"))])
    n = normalise(ix, "Fixes", "item:issue", "item:change", "issue/1", "change/9")
    assert isinstance(n, Normalised)
    assert (n.from_address, n.to_address, n.swapped) == ("change/9", "issue/1", True)
    # An end of unknown kind fits either way, so the link stays as stated.
    n = normalise(ix, "fixes", "item", "item", "a", "b")
    assert isinstance(n, Normalised) and not n.swapped


def test_an_alias_resolves_to_its_relation() -> None:
    n = normalise(SEED, "related to", "item:page", "item:issue", "a", "b")
    assert isinstance(n, Normalised) and (n.relation, n.swapped) == ("references", False)


def test_an_unknown_or_pending_spelling_is_unknown() -> None:
    assert normalise(SEED, "frobnicates", "item", "item", "a", "b") == Refusal(
        "relation_unknown", "relation", "frobnicates"
    )
    pending = index([RelationDef("closes", status="pending")])
    assert normalise(pending, "closes", "item", "item", "a", "b") == Refusal(
        "relation_unknown", "relation", "closes"
    )


def test_equal_ends_are_a_self_link() -> None:
    assert normalise(SEED, "blocks", "item", "item", "a", "a") == Refusal("self_link", "to", "a")


def test_an_end_outside_the_relations_types_is_refused() -> None:
    assert normalise(
        SEED, "parent_of", "item:issue", "entity:error_code", "i/1", "entity:error_code/62"
    ) == Refusal("endpoint_type", "to", "entity:error_code")
    n = normalise(SEED, "mentions", "item:page", "entity:person", "p/1", "entity:person/ada")
    assert isinstance(n, Normalised) and n.relation == "mentions"


def test_an_entity_end_fits_a_list_naming_a_type_above_it() -> None:
    below = {"service": frozenset({"microservice"})}
    assert relations.allowed("entity:microservice", ("entity:service",), below)
    assert not relations.allowed("entity:service", ("entity:microservice",), below)
    assert not relations.allowed("entity:microservice", ("entity:service",))
    # an item list naming a kind spelled as an entity type admits no entity end
    assert not relations.allowed("entity:microservice", ("item:service",), below)
    ix = replace(
        index(
            [
                RelationDef(
                    "runs_on",
                    direction=("entity:service", "entity:host"),
                    from_types=("entity:service",),
                    to_types=("entity:host",),
                )
            ]
        ),
        subtypes=below,
    )
    stated = normalise(ix, "runs_on", "entity:host", "entity:microservice", "h", "m")
    assert isinstance(stated, Normalised)
    assert (stated.from_address, stated.to_address, stated.swapped) == ("m", "h", True)
    assert normalise(ix, "runs_on", "entity:person", "entity:host", "p", "h") == Refusal(
        "endpoint_type", "from", "entity:person"
    )


def test_an_end_of_the_listed_type_passes_only_as_listed_whether_or_not_it_has_a_subtype() -> None:
    # `entity:sales_orders` and the alias `entity:deal` fold to Sales Order's keys, yet only
    # the listed token passes for Sales Order itself, before and after it gets a subtype; a
    # subtype passes under any spelling that finds it.
    sales = type_tree.TypeEntry("Sales Order", "accepted", ("deal",))
    rush = type_tree.TypeEntry("Rush Order", "accepted", parent="Sales Order")
    listed = ("entity:sales_order",)
    flat = type_tree.endpoint_subtypes(type_tree.build([sales]))
    tree = type_tree.endpoint_subtypes(type_tree.build([sales, rush]))
    for below in (flat, tree):
        assert relations.allowed("entity:sales_order", listed, below)
        assert not relations.allowed("entity:sales_orders", listed, below)
        assert not relations.allowed("entity:deal", listed, below)
    assert relations.allowed("entity:rush_orders", listed, tree)
    assert not relations.allowed("entity:rush_orders", listed, flat)


def test_an_item_of_unknown_kind_passes_an_item_kind_list_but_not_an_entity_one() -> None:
    ix = index([RelationDef("closes", from_types=("item:issue",), to_types=("entity:person",))])
    assert isinstance(normalise(ix, "closes", "item", "entity:person", "a", "b"), Normalised)
    assert normalise(ix, "closes", "item:issue", "item", "a", "b") == Refusal(
        "endpoint_type", "to", "item"
    )
    assert normalise(ix, "closes", "entity:person", "entity:person", "a", "b") == Refusal(
        "endpoint_type", "from", "entity:person"
    )


_TYPED = RelationDef(
    "rates",
    attributes=(
        AttributeDef("label", "keyword"),
        AttributeDef("level", "enum", ("low", "high")),
        AttributeDef("score", "number"),
        AttributeDef("at", "datetime"),
        AttributeDef("open", "boolean"),
        AttributeDef("ref", "address"),
        AttributeDef("owner", "keyword", required=True),
    ),
)


@pytest.mark.parametrize(
    ("name", "value", "text"),
    [
        ("label", "  urgent ", "urgent"),
        ("level", "high", "high"),
        ("score", 3, "3"),
        ("score", 3.0, "3"),
        ("score", "-12", "-12"),
        ("score", 0.25, "0.25"),
        ("score", "1e3", "1000"),
        ("at", "2026-03-04T05:06:07.891234+02:00", "2026-03-04T03:06:07.891Z"),
        ("at", datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC), "2026-03-04T05:06:07.000Z"),
        (
            "at",
            datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=-1))),
            "2026-03-04T06:06:07.000Z",
        ),
        ("at", "2026-03-04", "2026-03-04T00:00:00.000Z"),
        ("open", True, "true"),
        ("open", " FALSE ", "false"),
        ("ref", " https://example.com/x ", "https://example.com/x"),
    ],
)
def test_each_attribute_type_parses_to_canonical_text(name: str, value: object, text: str) -> None:
    assert check_attributes(_TYPED, {name: value, "owner": "ops"}) == {name: text, "owner": "ops"}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("label", "   "),
        ("label", 7),
        ("label", "x" * 513),
        ("level", "medium"),
        ("score", True),
        ("score", "abc"),
        ("score", float("nan")),
        ("score", "inf"),
        ("at", "yesterday"),
        ("at", 1700000000),
        ("open", "yes"),
        ("ref", "x" * 2049),
    ],
)
def test_a_value_not_of_its_type_is_refused(name: str, value: object) -> None:
    refused = check_attributes(_TYPED, {name: value, "owner": "ops"})
    assert isinstance(refused, Refusal) and (refused.reason, refused.field) == (
        "attribute_type",
        f"attributes.{name}",
    )


def test_an_undeclared_or_missing_attribute_is_refused() -> None:
    assert check_attributes(_TYPED, {"colour": "red", "owner": "ops"}) == Refusal(
        "attribute_unknown", "attributes.colour", "colour"
    )
    assert check_attributes(_TYPED, {"label": "x"}) == Refusal(
        "attribute_missing", "attributes.owner", "owner"
    )


@pytest.mark.parametrize(
    ("authority_class", "policy_matched", "basis", "ceiling", "settled"),
    [
        ("lead", True, "declared", "", "lead"),
        ("", True, "stated", "", "strong"),
        ("strong", False, "declared", "", "strong"),
        ("strong", False, "stated", "", "lead"),
        ("strong", True, "declared", "lead", "lead"),
    ],
)
def test_the_authority_settles_by_ceiling_class_policy_and_basis(
    authority_class: str, policy_matched: bool, basis: str, ceiling: str, settled: str
) -> None:
    rel = RelationDef("fixes", authority_class=authority_class)
    assert (
        settle_authority(rel, policy_matched=policy_matched, basis=basis, ceiling=ceiling)
        == settled
    )  # type: ignore[arg-type]


def test_unknown_text_names_the_registered_relations() -> None:
    def text(names: list[str]) -> str:
        defs = {n: RelationDef(n) for n in names}
        defs["gone"] = RelationDef("gone", status="tombstoned")
        return unknown_text("shuts", RelationIndex(defs, {}))

    assert text(["closes", "blocks", "after"]) == (
        "relation shuts is not registered here. Registered: after, blocks, closes "
        "(namespace.list_ontology)."
    )
    many = text([f"r{i:02d}" for i in range(20)])
    assert many.endswith("r13, r14, r15 and 4 more (namespace.list_ontology).")
    assert "r16" not in many and "gone" not in many
    assert text([]).endswith("Registered: none (namespace.list_ontology).")
    # A writer is not offered a decision relation, which it is refused; a read, which
    # reads them, is.
    reserved = [d.name for d in relations.seed() if d.reserved]
    written = unknown_text("shuts", SEED, writable=True)
    assert "fixes" in written and not any(n in written for n in reserved)
    read = unknown_text("shuts", SEED)
    assert all(n in read for n in ("decided_in", "fixes", "restates"))


# --- the decision relations -------------------------------------------------------------

_D = "decision:eng/decision%3Aab12"


@pytest.mark.parametrize(
    ("spelling", "start", "end", "relation"),
    [
        ("decided_in", ("item", "kb://docs/a.md"), ("item:decision", _D), "decided_in"),
        ("supersedes", ("item:decision", f"{_D}/2"), ("item:decision", f"{_D}/1"), "supersedes"),
        ("restates", ("item:decision", _D), ("item:decision", "decision:ops/k"), "restates"),
        ("Revised by", ("item:decision", "decision:ops/k"), ("item:decision", _D), "revises"),
    ],
)
def test_a_decision_relation_is_written_only_by_decision_lineage(
    spelling: str, start: tuple[str, str], end: tuple[str, str], relation: str
) -> None:
    (from_end, from_address), (to_end, to_address) = start, end
    assert normalise(SEED, spelling, from_end, to_end, from_address, to_address) == Refusal(
        "relation_reserved", "relation", relation
    )
    n = normalise(SEED, spelling, from_end, to_end, from_address, to_address, lineage=True)
    assert isinstance(n, Normalised) and n.relation == relation and n.definition.reserved


def test_decided_from_a_decision_to_an_item_is_stored_as_decided_in() -> None:
    n = normalise(SEED, "decided_from", "item:decision", "item", _D, "kb://a.md", lineage=True)
    assert isinstance(n, Normalised)
    assert (n.relation, n.from_address, n.to_address, n.swapped) == (
        "decided_in",
        "kb://a.md",
        _D,
        True,
    )
    assert relations.reserved_text("supersedes") == (
        "relation supersedes is written only by Loom, from decision lineage; use another "
        "relation, registered under a name of your own"
    )


def test_a_namespace_entry_may_not_give_a_decision_relation_relation_fields() -> None:
    reserved = Refusal("relation_reserved", "name", "revises")
    assert _check(RelationDef("revises", inverse="revised_by")) == reserved
    assert _check(RelationDef("revises", derived=_RULE)) == reserved
    assert _check(RelationDef("revises", status="pending", aliases=("changes",))) == reserved
    # A memory verb of the name passes: judged as sent, never with the seed's fields.
    assert _check(RelationDef("supersedes", description="A newer memory replaces it.")) is None
    # Another relation may not take a decision relation's spelling.
    assert _check(RelationDef("replaces", aliases=("superseded_by",))) == Refusal(
        "relation_alias_conflict", "aliases[0]", "superseded_by", "supersedes"
    )


def test_a_namespace_row_of_a_decision_relation_can_be_retired_or_cleared_not_restored() -> None:
    stored = RelationDef(
        "supersedes", inverse="superseded_by", to_types=("item",), status="tombstoned"
    )
    assert _check(stored) is None  # a Retire carries the stored fields
    assert _check(RelationDef("supersedes")) is None  # every relation field cleared
    assert _check(replace(stored, status="accepted")) == Refusal(
        "relation_reserved", "name", "supersedes"
    )


def test_a_namespace_relation_named_as_a_decision_relations_inverse_can_be_retired() -> None:
    """Fails when a relation an earlier build stored under an inverse the seed now holds
    can be neither edited away nor retired: the retire is its way out."""
    stored = RelationDef("revised_by", inverse="amended_by", status="tombstoned")
    assert relations.spells_reserved("Revised by") and not relations.is_reserved("revised_by")
    assert _check(stored) is None
    assert _check(replace(stored, status="accepted")) == Refusal(
        "relation_alias_conflict", "name", "revised_by", "revises"
    )


def test_a_relation_listing_a_decision_relations_spelling_can_be_retired_not_kept_live() -> None:
    """Fails when a relation an earlier build stored with a decision relation's inverse as
    its own inverse or an alias cannot be retired with its stored fields, as Structure's
    Retire sends it, or when an edit that keeps the spelling passes."""
    stored = RelationDef("amends", inverse="revised_by")
    assert _check(replace(stored, status="tombstoned")) is None
    assert _check(stored) == Refusal("relation_alias_conflict", "inverse", "revised_by", "revises")
    assert _check(replace(stored, inverse="amended_by")) is None
    # A retire is still refused a spelling another namespace relation holds.
    others = index([RelationDef("changes", inverse="changed_by")])
    retired = RelationDef("amends", aliases=("changed_by",), status="tombstoned")
    assert _check(retired, others) == Refusal(
        "relation_alias_conflict", "aliases[0]", "changed_by", "changes"
    )


@pytest.mark.parametrize(
    ("rel", "shadowed"),
    [
        (RelationDef("supersedes", inverse="replaced_by"), True),
        (RelationDef("revised_by", to_types=("item",)), True),
        (RelationDef("amends", inverse="revised_by"), True),
        (RelationDef("amends", aliases=("Superseded by",)), True),
        (RelationDef("supersedes", derived=_RULE), True),
        (RelationDef("supersedes", description="A memory verb."), False),
        (RelationDef("restated_by"), False),
        (RelationDef("amends", inverse="amended_by"), False),
    ],
)
def test_a_relation_is_shadowed_when_it_shares_a_decision_relations_spelling(
    rel: RelationDef, shadowed: bool
) -> None:
    assert relations.shadowed(rel) is shadowed


@pytest.mark.parametrize(
    "rows",
    [
        [RelationDef("supersedes", inverse="replaced_by", to_types=("item",))],
        [RelationDef("supersedes")],
        [RelationDef("supersedes", inverse="replaced_by", status="tombstoned")],
        [],
    ],
    ids=["relation_fields", "empty", "tombstoned", "unreadable"],
)
def test_the_index_keeps_the_seed_decision_relation_over_any_namespace_row(
    rows: list[RelationDef],
) -> None:
    ix = index(rows, unreadable=() if rows else ("supersedes",))
    assert ix.relations["supersedes"] == relations.seed_entry("supersedes")
    assert ix.spellings["supersedes"] == ("supersedes", False)
    assert ix.spellings["superseded_by"] == ("supersedes", True)
    assert "replaced_by" not in ix.spellings


def test_a_namespace_relation_named_as_a_decision_relation_is_left_out_with_its_spellings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a relation an earlier build stored under a decision relation's inverse
    keeps its inverse or aliases: a writer naming one would store rows under the decision
    relation's spelling."""
    rows = [
        RelationDef("revised_by", inverse="amended_by", aliases=("amends",)),
        RelationDef("revises", inverse="x"),
        RelationDef("superseded_by"),
    ]
    with caplog.at_level(logging.WARNING):
        ix = index(rows, unreadable=("restated_by",))
    assert "revised_by" not in ix.relations and "superseded_by" not in ix.relations
    assert ix.spellings["revised_by"] == ("revises", True)
    assert ix.spellings["superseded_by"] == ("supersedes", True)
    assert ix.spellings["restated_by"] == ("restates", True)
    assert not {"amends", "amended_by", "x"} & ix.spellings.keys()
    assert normalise(ix, "amends", "item", "item", "kb://a.md", "kb://b.md") == Refusal(
        "relation_unknown", "relation", "amends"
    )
    assert [r.message for r in caplog.records] == [
        "relation revised_by spells a decision relation; the link registry ignores the "
        "namespace row",
    ]


def test_a_decision_relations_spelling_wins_over_a_namespace_inverse_or_alias(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a namespace relation that lists a decision relation's spelling keeps
    it, as a spelling or as the inverse a link to it reads under, or when the override is
    logged as two claims that refuse links under it."""
    rows = [
        RelationDef("amends", inverse="revised_by", aliases=("changes",)),
        RelationDef("replaces", aliases=("revised_by",)),
    ]
    with caplog.at_level(logging.WARNING):
        ix = index(rows)
    assert ix.spellings["revised_by"] == ("revises", True)
    assert ix.spellings["amends"] == ix.spellings["changes"] == ("amends", False)
    assert ix.spellings["replaces"] == ("replaces", False)
    assert (ix.relations["amends"].inverse, ix.relations["amends"].aliases) == ("", ("changes",))
    assert ix.inverse_of("amends") == "" and ix.relations["replaces"].aliases == ()
    assert [r.message for r in caplog.records] == [
        "relation amends lists a decision relation's spelling as its inverse or an alias; "
        "links under that spelling read the decision relation",
    ]
