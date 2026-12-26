"""How a namespace's rows lay over the seed relations (`ontology_layers`): the status each
row serves, its term's layer state, the transitions of `namespace.set_inherited_ontology`,
the status a register stores over a seed relation's name, the snapshot over the seed's
base, and the warnings read from it."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain import ontology_layers as layers
from server.identity.domain import ontology_notes, relations
from server.identity.domain.ontology_layers import Moved, Refused, Term
from server.identity.domain.relations import RelationDef


def _row(name: str, status: str, kind: str = "relation_verb", **fields: Any) -> dict[str, Any]:
    return {
        "kind": kind,
        "name": name,
        "status": status,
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


@pytest.mark.parametrize(
    ("status", "seed", "served"),
    [
        ("accepted", True, "accepted"),
        ("follows", True, "accepted"),
        ("unused", True, "accepted"),
        ("pending", True, "pending"),
        ("tombstoned", True, "tombstoned"),
        ("tombstoned_follows", True, "tombstoned"),
        ("tombstoned_unused", True, "tombstoned"),
        ("tombstoned_pending", True, "tombstoned"),
        ("accepted", False, "accepted"),
        ("pending", False, "pending"),
        # a later build's status over a name that is no seed relation: not accepted
        ("follows", False, "tombstoned"),
        ("unused", False, "tombstoned"),
    ],
)
def test_each_stored_status_serves_one_of_three(status: str, seed: bool, served: str) -> None:
    assert layers.served_status(status, seed=seed) == served


@pytest.mark.parametrize(
    ("status", "live", "counts"),
    [
        ("accepted", True, True),
        ("follows", True, True),
        ("unused", True, True),
        ("pending", False, True),
        ("tombstoned", False, False),
        ("tombstoned_follows", False, False),
        ("tombstoned_unused", False, False),
        ("tombstoned_pending", False, False),
    ],
)
def test_which_rows_deliver_and_which_count(status: str, live: bool, counts: bool) -> None:
    assert layers.refs_live(status) is live
    assert layers.counts_live(status) is counts
    assert layers.is_hidden(status) is (not counts)


@pytest.mark.parametrize(
    ("status", "fields", "state"),
    [
        # (served status, copy_of, hidden, memory_facts, memory_facts_own)
        ("follows", {}, ("accepted", None, False, False, False)),
        ("accepted", {}, ("accepted", None, False, True, True)),
        ("unused", {}, ("accepted", None, False, False, True)),
        ("follows", {"inverse": "unblocked_by"}, ("accepted", "seed", False, False, False)),
        ("pending", {}, ("pending", "seed", False, False, False)),
        # hidden: memory-facts use as it is once shown
        ("tombstoned_follows", {}, ("tombstoned", None, True, False, False)),
        ("tombstoned", {}, ("tombstoned", None, True, True, True)),
        ("tombstoned_unused", {}, ("tombstoned", None, True, False, True)),
        # a hidden pending copy is a copy memory facts do not use, shown or not
        ("tombstoned_pending", {}, ("tombstoned", "seed", True, False, False)),
    ],
)
def test_a_seed_relations_row_serves_its_layer_state(
    status: str, fields: dict[str, Any], state: tuple[Any, ...]
) -> None:
    term = layers.term_of(_row("blocks", status, **fields))
    assert term.origin == "seed"
    assert (term.status, term.copy_of, term.hidden, term.memory_facts, term.memory_facts_own) == (
        state
    )
    assert term.relation is not None and term.relation.status == state[0]


def test_an_own_term_has_no_layer_state() -> None:
    term = layers.term_of(_row("depends_on", "accepted"))
    assert (term.origin, term.copy_of, term.hidden, term.memory_facts) == (
        "namespace",
        None,
        False,
        None,
    )
    assert layers.term_of(_row("depends_on", "follows")).status == "tombstoned"
    assert layers.term_of(_row("customer", "accepted", kind="entity_type")).relation is None


def test_the_seed_terms_apply_and_memory_facts_use_none() -> None:
    terms = layers.SEED_TERMS
    assert len(terms.by_key) == len(layers.SEED_BY_NAME)
    assert all(t.status == "accepted" and t.memory_facts is False for t in terms.by_key.values())
    assert terms.memory_fact_defs() == [] and terms.link_defs() == []


def test_a_row_takes_its_terms_place_and_one_this_build_cannot_read_is_named() -> None:
    terms = layers.merge(
        [_row("blocks", "accepted"), _row("rates", "accepted", authority_class="x")]
    )
    blocks = terms.get("relation_verb", "blocks")
    assert blocks is not None and blocks.row is not None
    assert terms.unreadable == ("rates",)
    assert [d.name for d in terms.link_defs()] == ["blocks"]


def test_memory_facts_read_own_relations_used_seed_rows_and_pending_copies() -> None:
    terms = layers.merge(
        [
            _row("depends_on", "accepted"),
            _row("blocks", "accepted"),
            _row("fixes", "follows"),
            _row("reverts", "unused"),
            _row("caused_by", "tombstoned"),
            _row("member_of", "pending"),
        ]
    )
    names = sorted(d.name for d in terms.memory_fact_defs())
    assert names == ["blocks", "depends_on", "member_of"]
    # as the index serves a row with no relation field: the seed's aliases and inverse
    blocks = next(d for d in terms.memory_fact_defs() if d.name == "blocks")
    assert blocks.inverse == "blocked_by"


def _term(status: str | None, *, copied: bool = False) -> Term:
    if status is None:
        return layers.SEED_TERMS.by_key[("relation_verb", "blocks")]
    fields = {"inverse": "unblocked_by"} if copied else {}
    return layers.term_of(_row("blocks", status, **fields))


@pytest.mark.parametrize(
    ("status", "copied", "action", "moved"),
    [
        # no row
        (None, False, "follow", Refused("not_copied")),
        (None, False, "hide", Moved("tombstoned_follows")),
        (None, False, "show", Refused("not_hidden")),
        (None, False, "use_for_memory_facts", Moved("accepted")),
        (None, False, "stop_using_for_memory_facts", Moved("unused")),
        (None, False, "inherit_memory_facts", None),
        # live rows
        ("follows", False, "follow", Refused("not_copied")),
        ("follows", True, "follow", Moved("follows", follow=True)),
        ("accepted", True, "follow", Moved("accepted", follow=True)),
        ("pending", False, "follow", Moved("follows", follow=True)),
        ("follows", False, "hide", Moved("tombstoned_follows")),
        ("accepted", False, "hide", Moved("tombstoned")),
        ("unused", False, "hide", Moved("tombstoned_unused")),
        ("pending", False, "hide", Moved("tombstoned_pending")),
        ("accepted", False, "show", Refused("not_hidden")),
        ("follows", False, "use_for_memory_facts", Moved("accepted")),
        ("accepted", False, "use_for_memory_facts", None),
        ("accepted", False, "stop_using_for_memory_facts", Moved("unused")),
        ("unused", False, "stop_using_for_memory_facts", None),
        ("follows", False, "inherit_memory_facts", None),
        ("accepted", False, "inherit_memory_facts", Moved("follows")),
        ("unused", False, "inherit_memory_facts", Moved("follows")),
        # a pending copy applies nowhere yet: a register accepts it, a follow drops it
        ("pending", True, "use_for_memory_facts", Refused("pending_copy")),
        ("pending", True, "stop_using_for_memory_facts", Refused("pending_copy")),
        ("pending", True, "inherit_memory_facts", Refused("pending_copy")),
        # hidden, it is shown back pending, and a memory-facts status would accept it then
        ("tombstoned_pending", True, "show", Moved("pending")),
        ("tombstoned_pending", True, "hide", None),
        ("tombstoned_pending", True, "follow", Refused("not_copied")),
        ("tombstoned_pending", True, "use_for_memory_facts", Refused("pending_copy")),
        ("tombstoned_pending", True, "stop_using_for_memory_facts", Refused("pending_copy")),
        ("tombstoned_pending", True, "inherit_memory_facts", Refused("pending_copy")),
        # hidden rows
        ("tombstoned_follows", True, "follow", Refused("not_copied")),
        ("tombstoned", False, "hide", None),
        ("tombstoned_follows", False, "show", Moved("follows")),
        ("tombstoned", False, "show", Moved("accepted")),
        ("tombstoned_unused", False, "show", Moved("unused")),
        ("tombstoned_follows", False, "use_for_memory_facts", Moved("tombstoned")),
        ("tombstoned", False, "stop_using_for_memory_facts", Moved("tombstoned_unused")),
        ("tombstoned_follows", False, "inherit_memory_facts", None),
        ("tombstoned_unused", False, "inherit_memory_facts", Moved("tombstoned_follows")),
    ],
)
def test_each_action_changes_one_state(
    status: str | None, copied: bool, action: Any, moved: Moved | Refused | None
) -> None:
    assert layers.transition(_term(status, copied=copied), action) == moved


@pytest.mark.parametrize("status", [None, "follows", "accepted", "unused", "pending"])
def test_show_gives_back_the_state_hide_replaced(status: str | None) -> None:
    """Fails when a hide stores a status two live states share: shown, a pending copy would
    come back accepted, unreviewed."""
    hidden = layers.transition(_term(status), "hide")
    assert isinstance(hidden, Moved)
    assert layers.transition(_term(hidden.status), "show") == Moved(status or "follows")


@pytest.mark.parametrize(
    ("stored", "sent", "status"),
    [
        (None, None, "follows"),
        (None, "accepted", "follows"),
        (None, "pending", "pending"),
        (None, "tombstoned", Refused("inherited_term", "hide")),
        ("accepted", None, "accepted"),
        ("unused", "accepted", "unused"),
        ("tombstoned_follows", None, "tombstoned_follows"),
        ("tombstoned_follows", "tombstoned", "tombstoned_follows"),
        ("pending", "accepted", "follows"),
        ("follows", "tombstoned", Refused("inherited_term", "hide")),
        ("follows", "pending", Refused("inherited_term", "hide")),
        ("tombstoned", "accepted", Refused("inherited_term", "show")),
        ("tombstoned_pending", None, "tombstoned_pending"),
        ("tombstoned_pending", "accepted", Refused("inherited_term", "show")),
    ],
)
def test_a_register_keeps_whether_a_stored_row_applies_or_is_used(
    stored: str | None, sent: Any, status: str | Refused
) -> None:
    """Fails when a register changes a stored row's status other than by accepting a
    pending copy, or when a new row sent `pending` is anything but a pending copy, the one
    row a register stores under which the seed relation stops applying."""
    assert layers.register_status(stored, sent) == status


def test_a_copy_edited_back_to_the_seeds_fields_follows_the_seed() -> None:
    seed = layers.SEED_BY_NAME["blocks"]
    assert not layers.follows_seed(seed).has_relation_fields()
    edited = RelationDef("blocks", inverse="unblocked_by", from_types=("item",))
    assert layers.follows_seed(edited) is edited
    own = RelationDef("depends_on", inverse="needed_by")
    assert layers.follows_seed(own) is own


def test_a_save_follows_or_copies_only_a_seed_relation() -> None:
    assert layers.layer_effect(None) is None
    assert layers.layer_effect(layers.term_of(_row("depends_on", "accepted"))) is None
    assert layers.layer_effect(_term("follows")) == "follows"
    assert layers.layer_effect(_term("follows", copied=True)) == "copies"


def test_a_namespace_with_no_row_shares_the_seeds_snapshot() -> None:
    base = layers.build_base()
    assert layers.derive(base, []) is base.shared
    assert base.shared.relation_map.identity and base.shared.cold


def test_memory_facts_read_a_seed_relation_only_once_used() -> None:
    base = layers.build_base()
    follows = layers.derive(base, [_row("backport_of", "follows")])
    assert "backport" not in follows.relation_map.by_stored
    used = layers.derive(base, [_row("backport_of", "accepted")])
    assert used.relation_map.by_stored["backport"] == ("backport_of", False)
    assert used.relation_map.by_stored["backport_as"] == ("backport_of", True)
    # hidden, links read it as retired and memory facts as before
    hidden = layers.derive(base, [_row("backport_of", "tombstoned")])
    assert "backport" not in hidden.relation_map.by_stored
    assert hidden.relation_state("backports", "backport") == "retired"
    assert hidden.relations.relations["backport_of"].status == "tombstoned"


def test_extraction_offers_the_accepted_rows_and_the_seed_relations_memory_facts_use() -> None:
    snap = layers.derive(
        layers.build_base(),
        [
            _row("customer", "accepted", kind="entity_type", description="A paying account."),
            _row("ledger", "pending", kind="entity_type"),
            _row("backport_of", "accepted"),
            _row("fixes", "follows", description="Ours."),
            _row("reverts", "unused"),
        ],
    )
    offerable = snap.offerable
    assert [(t.name, t.description) for t in offerable.types] == [("customer", "A paying account.")]
    assert offerable.verbs == ("backport_of",)
    # a seed relation's row that sets no alias matches by the seed's
    assert (offerable.type_aliases, offerable.verb_aliases) == (((),), (("backports",),))


@pytest.mark.parametrize(
    "status",
    [
        "follows",
        "unused",
        "tombstoned_follows",
        "tombstoned",
        "tombstoned_unused",
        "tombstoned_pending",
    ],
)
def test_a_row_of_another_state_offers_what_no_row_offers(status: str) -> None:
    """Fails when the row a state action leaves (Stop using, or Use and its Undo, or Hide
    and Show, over a relation with no row) changes what extraction offers."""
    own = _row("depends_on", "accepted")
    alone = layers.derive(layers.build_base(), [own])
    assert layers.derive(layers.build_base(), [own, _row("blocks", status)]).offerable == (
        alone.offerable
    )


def test_an_empty_description_of_a_seed_relations_row_is_the_seeds() -> None:
    seed = layers.SEED_BY_NAME["caused_by"].description
    assert layers.served_description(_row("caused_by", "accepted")) == seed
    assert layers.served_description(_row("caused_by", "unused", description="Why.")) == "Why."
    # an own verb, and a term of another kind under a seed name, keep theirs
    assert layers.served_description(_row("depends_on", "accepted")) == ""
    assert layers.served_description(_row("caused_by", "accepted", kind="entity_type")) == ""


def test_folds_are_the_aliases_then_the_inverse() -> None:
    rel = RelationDef("references", inverse="referenced_by", aliases=("related_to",))
    assert layers.folds(rel) == [("related_to", False), ("referenced_by", True)]
    assert layers.folds(RelationDef("near", inverse="near")) == []


def test_warnings_name_each_term_that_shares_a_stored_verb_or_a_type_spelling() -> None:
    snap = layers.derive(
        layers.build_base(),
        [
            _row("closes", "accepted", aliases=["shuts"]),
            _row("shut_down", "accepted", aliases=["shut"]),
            _row("order", "accepted", kind="entity_type", aliases=["purchase"]),
            _row("purchase", "accepted", kind="entity_type"),
        ],
    )
    warned = layers.term_warnings(snap)
    assert [c for c, _ in warned[("relation_verb", "closes")]] == ["relation_lemma_collision"]
    assert warned[("relation_verb", "shut_down")][0][1].startswith(
        "shut_down and closes are stored as the same verb, shut"
    )
    assert [c for c, _ in warned[("entity_type", "order")]] == ["alias_ambiguous"]
    assert ("relation_verb", "blocks") not in warned


def test_parent_types_reach_the_type_tree_and_the_links_endpoint_check() -> None:
    snap = layers.derive(
        layers.build_base(),
        [
            _row("service", "accepted", kind="entity_type"),
            _row("microservice", "accepted", kind="entity_type", parent_type="service"),
            _row("draft", "pending", kind="entity_type", parent_type="service"),
        ],
    )
    assert snap.types.expand("service") == {"service", "microservice"}
    assert dict(snap.relations.subtypes) == {"service": {"microservice"}}
    flat = layers.derive(layers.build_base(), [_row("service", "accepted", kind="entity_type")])
    assert not flat.relations.subtypes


def test_an_endpoint_token_names_a_parent_type_of_any_spelling_on_both_paths() -> None:
    # A type name need not be an identifier, and an endpoint token is one: the link check
    # and a write's endpoint note both read `entity:sales_order` as Sales Order, and the
    # link check takes a subtype's end under any spelling that folds as its name.
    snap = layers.derive(
        layers.build_base(),
        [
            _row("Sales Order", "accepted", kind="entity_type"),
            _row("Rush Order", "accepted", kind="entity_type", parent_type="Sales Order"),
            _row("Refund", "accepted", kind="entity_type", aliases=["Chargeback"]),
            _row(
                "fulfils",
                "accepted",
                from_types=["entity:sales_order", "entity:refund"],
                to_types=["entity:warehouse"],
            ),
        ],
    )
    for end in ("entity:rush_order", "entity:rush_orders", "entity:sales_order"):
        stated = relations.normalise(snap.relations, "fulfils", end, "entity:warehouse", "a", "b")
        assert isinstance(stated, relations.Normalised), end
    # The listed type itself passes only as listed, with a subtype (Sales Order) or without
    # one (Refund), and another type not at all.
    for end in ("entity:sales_orders", "entity:chargeback"):
        assert relations.normalise(
            snap.relations, "fulfils", end, "entity:warehouse", "a", "b"
        ) == relations.Refusal("endpoint_type", "from", end)
    typed = {"rush 1": "Rush Order", "acme": "Refund", "main": "warehouse"}
    notes = ontology_notes.for_write(
        snap,
        relations=[("rush 1", "fulfils", "main"), ("acme", "fulfils", "main")],
        given=typed,
        entities=[],
    ).notes
    assert [n.reason for n in notes if n.reason == "endpoint_type"] == []


def test_a_cut_chain_of_parent_types_warns_its_type() -> None:
    rows = [
        _row("svc", "pending", kind="entity_type"),
        _row("microservice", "accepted", kind="entity_type", parent_type="svc"),
        _row("a", "accepted", kind="entity_type", parent_type="b"),
        _row("b", "accepted", kind="entity_type", parent_type="a"),
        *(
            _row(f"l{i}", "accepted", kind="entity_type", parent_type=f"l{i - 1}" if i else "")
            for i in range(5)
        ),
    ]
    warned = layers.term_warnings(layers.derive(layers.build_base(), rows))
    assert warned[("entity_type", "microservice")] == [
        (
            "parent_type_chain_broken",
            "microservice's parent type svc is not an accepted entity type, so microservice "
            "reads as a top-level type, and relations whose endpoint types name svc leave it "
            "out. Accept or restore svc, or choose another parent type.",
        )
    ]
    assert warned[("entity_type", "a")] == [
        (
            "parent_type_chain_broken",
            "a's parent types lead back to a through b, so a reads as a top-level type. "
            "Choose another parent type for one of the types on that loop.",
        )
    ]
    assert warned[("entity_type", "l4")] == [
        (
            "parent_type_chain_broken",
            "l0 > l1 > l2 > l3 > l4 puts more than 3 parent types above l4, so relations "
            "whose endpoint types name a type above l1 leave it out. Choose another parent "
            "type.",
        )
    ]
    assert ("entity_type", "l3") not in warned and ("entity_type", "svc") not in warned


def test_more_accepted_types_than_extraction_offers_warn_the_section() -> None:
    rows = [_row(f"type{i:02}", "accepted", kind="entity_type") for i in range(21)]
    snap = layers.derive(layers.build_base(), rows)
    assert layers.section_warnings(snap, "eng") == [
        (
            "types_over_offer",
            "Extraction offers up to 20 types per input, those the input names first. eng "
            "accepts 21. Retire types you don't need, or add aliases that inputs use, so the "
            "right ones come first.",
        )
    ]
    assert layers.section_warnings(layers.derive(layers.build_base(), rows[:20]), "eng") == []


def test_the_inherited_fields_are_a_seed_relations_shared_fields_with_defaults_left_out() -> None:
    seed = layers.SEED_BY_NAME["decided_in"]
    assert layers.inherited_fields("relation_verb", "decided_in") == {
        "description": seed.description,
        "inverse": "decided_from",
        "direction": "item->item:decision",
        "authority_class": "strong",
        "from_types": ["item"],
        "to_types": ["item:decision"],
    }
    assert layers.inherited_fields("relation_verb", "references") == {
        "aliases": ["related_to"],
        "description": layers.SEED_BY_NAME["references"].description,
        "inverse": "referenced_by",
        "from_types": ["item"],
    }
    # A namespace inherits no entity type and no relation outside the seed.
    assert layers.inherited_fields("entity_type", "caused_by") is None
    assert layers.inherited_fields("relation_verb", "depends_on") is None
