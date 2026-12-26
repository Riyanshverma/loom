"""`type_tree`: a spelling resolves to the accepted type it names by its name or an alias,
in the vocabulary's comparison space; to a pending type where no accepted one holds it;
to several where two accepted types claim it; else to none. A type expands to the types
below it, at most three levels down; a broken chain reads as cut; a register refuses a
parent type that is unknown, loops, nests too deep or is pending under an accepted type,
a retire of a type live types name as their parent type, and a retire's parent type that
loops."""

from __future__ import annotations

from server.identity.domain import type_tree
from server.identity.domain.type_tree import TypeEntry, TypeLookup

TREE = type_tree.build(
    [
        TypeEntry("account", "accepted", ("client",)),
        TypeEntry("customer", "accepted", ("client", "patron")),
        TypeEntry("service", "accepted", ("svc",)),
        TypeEntry("ticket", "pending", ("issue",)),
        TypeEntry("patron", "pending"),
        TypeEntry("team", "tombstoned"),
    ]
)


def test_a_name_or_alias_resolves_in_any_spelling() -> None:
    assert TREE.resolve("Services") == TypeLookup("accepted", "service")
    assert TREE.resolve("SVC") == TypeLookup("accepted", "service")
    assert TREE.resolve("patron") == TypeLookup("accepted", "customer")


def test_an_alias_two_accepted_types_claim_names_both() -> None:
    assert TREE.resolve("Clients") == TypeLookup("ambiguous", among=("account", "customer"))
    assert "client" not in TREE.by_key


def test_a_pending_type_resolves_where_no_accepted_type_holds_its_spelling() -> None:
    assert TREE.resolve("issues") == TypeLookup("pending", "ticket")
    # `patron` is an accepted type's alias: the accepted type answers.
    assert "patron" not in TREE.pending


def test_a_retired_or_unknown_type_resolves_to_none() -> None:
    assert TREE.resolve("team") == TypeLookup("unknown")
    assert TREE.resolve("") == TypeLookup("unknown")


def test_the_accepted_types_by_name_and_a_flat_expansion() -> None:
    assert list(TREE.accepted) == ["account", "customer", "service"]
    assert TREE.expand("service") == frozenset({"service"})
    assert not TREE.empty
    assert type_tree.EMPTY.empty
    assert type_tree.build([TypeEntry("ticket", "pending")]).empty


# ─── Parent types ──────────────────────────────────────────────────────────


def _types(*entries: TypeEntry) -> dict[str, TypeEntry]:
    return {e.name: e for e in entries}


def _indexed(
    types: dict[str, TypeEntry],
) -> tuple[dict[str, TypeEntry], dict[str, set[str]]]:
    """The types and their `children_of` index, as the write checks take them."""
    return types, type_tree.children_of(types.values())


HIERARCHY = type_tree.build(
    [
        TypeEntry("component", "accepted"),
        TypeEntry("service", "accepted", parent="component"),
        TypeEntry("microservice", "accepted", parent="service"),
        TypeEntry("lambda", "accepted", parent="microservice"),
        TypeEntry("person", "accepted"),
    ]
)


def test_a_type_expands_to_itself_and_every_type_below_it() -> None:
    assert HIERARCHY.expand("component") == {"component", "service", "microservice", "lambda"}
    assert HIERARCHY.expand("microservice") == {"microservice", "lambda"}
    assert HIERARCHY.expand("person") == {"person"}
    assert HIERARCHY.admits("service", "lambda")
    assert not HIERARCHY.admits("lambda", "service")
    assert HIERARCHY.chain("lambda") == ("lambda", "microservice", "service", "component")
    assert HIERARCHY.parent == {
        "service": "component",
        "microservice": "service",
        "lambda": "microservice",
    }
    assert not HIERARCHY.broken


def test_endpoint_subtypes_key_each_type_as_a_spelling_resolves() -> None:
    # An endpoint token names a type in lower case: the map is keyed, and holds, the
    # `key_text` of each name and alias that resolves to one type, so `entity:sales_order`
    # finds Sales Order and `entity:rush` its subtype by its alias. Sales Order's own keys
    # are left out of its value: its end passes only as listed.
    tree = type_tree.build(
        [
            TypeEntry("Sales Order", "accepted", ("deal",)),
            TypeEntry("Rush Order", "accepted", ("rush", "deal"), parent="Sales Order"),
            TypeEntry("Refund", "accepted"),
        ]
    )
    # `deal`, which two types claim, resolves to neither and keys nothing.
    assert dict(type_tree.endpoint_subtypes(tree)) == {"sale_order": {"rush_order", "rush"}}
    assert not type_tree.endpoint_subtypes(type_tree.build([TypeEntry("Refund", "accepted")]))


def test_a_chain_broken_anyway_reads_as_cut_where_it_breaks() -> None:
    tree = type_tree.build(
        [
            TypeEntry("orphan", "accepted", parent="retired"),
            TypeEntry("waiting", "accepted", parent="draft"),
            TypeEntry("draft", "pending"),
            TypeEntry("a", "accepted", parent="b"),
            TypeEntry("b", "accepted", parent="a"),
            TypeEntry("c", "accepted", parent="a"),
            *(TypeEntry(f"l{i}", "accepted", parent=f"l{i - 1}" if i else "") for i in range(6)),
        ]
    )
    assert tree.broken == {
        "orphan": "parent",
        "waiting": "parent",
        "a": "cycle",
        "b": "cycle",
        "l4": "deep",
        "l5": "deep",
    }
    # A type on a cycle reads as top-level; the type below it keeps its link.
    assert "a" not in tree.parent and "b" not in tree.parent
    assert tree.expand("a") == {"a", "c"}
    # A type more than three levels down is a subtype of the three types nearest above only.
    assert tree.expand("l0") == {"l0", "l1", "l2", "l3"}
    assert tree.expand("l1") == {"l1", "l2", "l3", "l4"}
    # Its chain still names every type above it, so a warning can show the whole of it.
    assert tree.chain("l5") == ("l5", "l4", "l3", "l2", "l1", "l0")
    assert tree.chain("c") == ("c", "a")


def test_the_fingerprint_moves_when_a_type_moves_and_not_otherwise() -> None:
    entries = [
        TypeEntry("component", "accepted"),
        TypeEntry("service", "accepted", ("svc",), parent="component"),
    ]
    same = type_tree.build([*reversed(entries), TypeEntry("ticket", "pending")])
    assert same.fingerprint == type_tree.build(entries).fingerprint
    for moved in (
        [entries[0], entries[1]._replace(parent="")],
        [*entries, TypeEntry("person", "accepted")],
        entries[:1],
    ):
        assert type_tree.build(moved).fingerprint != type_tree.build(entries).fingerprint


def test_a_parent_type_is_a_live_type_of_the_namespace() -> None:
    types = _types(TypeEntry("service", "accepted", parent="component"))
    assert type_tree.check_parent(*_indexed(types), "service") == type_tree.Refusal(
        "parent_type_unknown"
    )
    assert (
        type_tree.check_parent(*_indexed(_types(TypeEntry("service", "accepted"))), "service")
        is None
    )


def test_a_parent_type_that_leads_back_to_the_type_is_refused_with_the_loop() -> None:
    types = _types(
        TypeEntry("component", "accepted", parent="microservice"),
        TypeEntry("service", "accepted", parent="component"),
        TypeEntry("microservice", "accepted", parent="service"),
    )
    assert type_tree.check_parent(*_indexed(types), "component") == type_tree.Refusal(
        "parent_type_cycle", chain=("component", "service", "microservice", "component")
    )
    selfish = _types(TypeEntry("service", "accepted", parent="service"))
    assert type_tree.check_parent(*_indexed(selfish), "service") == type_tree.Refusal(
        "parent_type_cycle", chain=("service", "service")
    )


def test_a_retired_types_parent_type_is_refused_a_loop_alone() -> None:
    types = _types(
        TypeEntry("system", "accepted"),
        TypeEntry("component", "accepted", parent="system"),
        TypeEntry("service", "accepted", parent="component"),
        TypeEntry("microservice", "accepted", parent="service"),
        TypeEntry("legacy", "tombstoned", parent="microservice"),
    )
    # Four parent types above it, and below a parent type that is not live: the restore
    # that makes it live checks those.
    assert type_tree.check_loop(types, "legacy") is None
    types["legacy"] = types["legacy"]._replace(parent="retired_too")
    assert type_tree.check_loop(types, "legacy") is None
    # The loop runs through the type the write retires.
    types["system"] = types["system"]._replace(parent="microservice")
    types["microservice"] = types["microservice"]._replace(status="tombstoned")
    assert type_tree.check_loop(types, "microservice") == type_tree.Refusal(
        "parent_type_cycle",
        chain=("microservice", "system", "component", "service", "microservice"),
    )


def test_a_parent_type_that_puts_more_than_three_above_a_type_is_refused() -> None:
    # Moving `service` under `system` puts four parent types above `lambda`, two levels down.
    types = _types(
        TypeEntry("system", "accepted"),
        TypeEntry("component", "accepted", parent="system"),
        TypeEntry("service", "accepted", parent="component"),
        TypeEntry("microservice", "accepted", parent="service"),
        TypeEntry("lambda", "accepted", parent="microservice"),
    )
    assert type_tree.check_parent(*_indexed(types), "service") == type_tree.Refusal(
        "parent_type_depth", chain=("system", "component", "service", "microservice", "lambda")
    )
    assert type_tree.check_parent(*_indexed(types), "component") == type_tree.Refusal(
        "parent_type_depth", chain=("system", "component", "service", "microservice", "lambda")
    )
    # A top-level type with subtypes four levels down, as a restore brings back.
    assert type_tree.check_parent(*_indexed(types), "system") == type_tree.Refusal(
        "parent_type_depth", chain=("system", "component", "service", "microservice", "lambda")
    )
    del types["lambda"]
    assert type_tree.check_parent(*_indexed(types), "service") is None
    assert type_tree.check_parent(*_indexed(types), "system") is None


def test_an_accepted_type_takes_an_accepted_parent_type() -> None:
    types = _types(
        TypeEntry("component", "pending"), TypeEntry("service", "accepted", parent="component")
    )
    assert type_tree.check_parent(*_indexed(types), "service") == type_tree.Refusal(
        "parent_type_pending"
    )
    types["service"] = types["service"]._replace(status="pending")
    assert type_tree.check_parent(*_indexed(types), "service") is None


def test_a_retire_of_a_parent_type_names_its_children_unless_the_write_moves_them() -> None:
    types = _types(
        TypeEntry("service", "accepted"),
        TypeEntry("microservice", "accepted", parent="service"),
        TypeEntry("daemon", "pending", parent="service"),
        TypeEntry("person", "accepted"),
    )
    assert type_tree.check_retire(*_indexed(types), ["service"]) == type_tree.Refusal(
        "type_has_children", parent="service", children=("daemon", "microservice")
    )
    assert type_tree.check_retire(
        *_indexed(types), ["service", "microservice"]
    ) == type_tree.Refusal("type_has_children", parent="service", children=("daemon",))
    assert (
        type_tree.check_retire(*_indexed(types), ["service"], also=["daemon", "microservice"])
        is None
    )
    assert type_tree.check_retire(*_indexed(types), ["person"]) is None
    # A move to pending is held by the accepted subtypes alone.
    assert type_tree.check_retire(*_indexed(types), ["service"], accepted_only=True) == (
        type_tree.Refusal("type_has_children", parent="service", children=("microservice",))
    )
