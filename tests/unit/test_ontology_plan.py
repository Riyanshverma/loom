"""The plan of a loom-ontology/1 file: two-way and three-way decisions, prune, `expect`,
the digest and the write order (`server.identity.domain.ontology_plan`)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from server.identity.domain import ontology_plan as op
from server.identity.domain.ontology_doc import Key, TermEntry


def term(
    name: str, kind: str = "entity_type", status: Any = "accepted", **fields: Any
) -> TermEntry:
    return TermEntry(kind, name, "own", "", status, None, fields)


def keyed(*entries: TermEntry) -> dict[Key, TermEntry]:
    return {(e.kind, e.name): e for e in entries}


def rows(
    loom: list[TermEntry],
    file: list[TermEntry],
    base: list[TermEntry] | None = None,
    **opts: Any,
) -> dict[str, op.Planned]:
    planned = op.plan(
        keyed(*base) if base is not None else None, keyed(*loom), keyed(*file), op.Options(**opts)
    )
    return {p.key[1]: p for p in planned}


def test_two_way_file_values_win_and_loom_only_terms_stay():
    got = rows(
        [term("customer", description="old"), term("order"), term("refund")],
        [term("customer", description="new"), term("order"), term("invoice")],
    )
    assert {n: p.action for n, p in got.items()} == {
        "customer": "change",
        "invoice": "add",
        "order": "same",
        "refund": "untouched",
    }
    change = got["customer"]
    assert change.result is not None and change.result.fields["description"] == "new"
    assert [(f.field, f.loom, f.result) for f in change.fields] == [("description", "old", "new")]


def test_two_way_keep_loom_keeps_loom_values():
    got = rows(
        [term("a", description="x")], [term("a", description="y")], keep_loom={("entity_type", "a")}
    )
    assert got["a"].action == "kept" and not got["a"].writes


def test_keep_loom_keeps_a_change_a_meta_file_or_a_base_would_make():
    exported = term("a", description="d0")
    meta_file = [replace(term("a", description="file"), meta_sha256=op.loom_sha256(exported))]
    assert rows([exported], meta_file)["a"].action == "change"
    kept = rows([exported], meta_file, keep_loom={("entity_type", "a")})["a"]
    assert kept.action == "kept" and not kept.writes
    base = [term("a", description="d0", usage_notes="u0")]
    loom = [term("a", description="d0", usage_notes="u-loom")]
    file = [term("a", description="d-file", usage_notes="u0")]
    assert rows(loom, file, base=base)["a"].action == "change"
    merged = rows(loom, file, base=base, keep_loom={("entity_type", "a")})["a"]
    assert merged.action == "kept" and not merged.writes


def test_keep_loom_keeps_a_term_a_prune_would_retire():
    keep = {("entity_type", "b")}
    got = rows([term("a"), term("b"), term("c", status="retired")], [term("a")], prune=True)
    assert (got["b"].action, got["c"].action) == ("retire", "untouched")
    kept = rows(
        [term("a"), term("b"), term("c", status="retired")],
        [term("a")],
        prune=True,
        keep_loom=keep | {("entity_type", "c")},
    )
    # a term the prune leaves as it is stays untouched
    assert (kept["b"].action, kept["c"].action) == ("kept", "untouched")
    assert not kept["b"].writes


def test_create_only_adds_and_keeps_every_held_term():
    got = rows(
        [term("a", description="x")], [term("a", description="y"), term("b")], mode="create_only"
    )
    assert (got["a"].action, got["b"].action) == ("kept", "add")


def test_prune_retires_a_term_the_file_dropped():
    got = rows([term("a"), term("b")], [term("a")], prune=True)
    assert got["b"].action == "retire" and got["b"].pruned
    assert got["b"].result is not None and got["b"].result.status == "retired"


def test_prune_with_base_spares_a_term_loom_added_since():
    got = rows(
        [term("a"), term("b"), term("c")], [term("a")], base=[term("a"), term("b")], prune=True
    )
    assert (got["b"].action, got["c"].action) == ("retire", "untouched")


def test_prune_of_a_file_from_another_scope_is_refused_unless_retargeted():
    refused = rows([term("a"), term("b")], [term("a")], prune=True, scope_mismatch=True)["b"]
    assert refused.action == "refused" and refused.refusal is not None
    assert refused.refusal.reason == "scope_mismatch"
    retargeted = rows(
        [term("a"), term("b")], [term("a")], prune=True, scope_mismatch=True, retarget=True
    )
    assert retargeted["b"].action == "retire"


def test_prune_of_a_seed_copy_follows_the_seed_again():
    copy = TermEntry(
        "relation_verb", "member_of", "copy_of", "seed", "accepted", True, {"inverse": "employs"}
    )
    got = op.plan(None, keyed(copy), {}, op.Options(prune=True))
    assert got[0].action == "follow"
    assert got[0].result is not None and got[0].result.layer == "follow"
    assert "inverse" not in got[0].result.fields


def _seed(layer: Any, memory_facts: bool | None = None, **fields: Any) -> TermEntry:
    """The seed relation `blocks` as a namespace's row holds it."""
    return TermEntry("relation_verb", "blocks", layer, "seed", "accepted", memory_facts, fields)


def _pruned(base: TermEntry | None, loom: TermEntry) -> TermEntry:
    """Loom's row after an apply of a file that dropped it, with `prune`."""
    [row] = op.plan(keyed(base) if base else None, keyed(loom), {}, op.Options(prune=True))
    return row.result if row.writes and row.result is not None else loom


def test_a_prune_with_base_steps_only_a_row_loom_holds_at_the_base_s_layer():
    """Fails when a prune steps a seed row Loom holds at another layer than the base's, or
    a prune sent again does not end where one apply ended: a copy Loom hid since the base
    (its relation fields kept), or a follow Loom copied since, would show and then drop
    the inverse, or follow and then drop the usage notes."""
    copied = _seed("copy_of", inverse="held_up_by")
    followed = _seed("follow", usage_notes="Only for work items.")
    for base, loom in (
        (copied, _seed("hide", inverse="held_up_by")),
        (followed, _seed("copy_of", inverse="held_up_by", usage_notes="Only for work items.")),
    ):
        once = _pruned(base, loom)
        assert (once, _pruned(base, once)) == (loom, loom)
    # at the base's layer the prune steps once, and a prune sent again writes nothing
    once = _pruned(copied, copied)
    assert (once.layer, once.fields) == ("follow", {})
    assert _pruned(copied, once) == once


def test_a_prune_with_base_leaves_a_follow_loom_moved_to_with_its_memory_facts():
    """Fails when a prune of a copy the base lists with memory facts on drops the memory
    facts of the follow Loom moved it to since: the row is Loom's."""
    base = _seed("copy_of", memory_facts=True, inverse="held_up_by")
    loom = _seed("follow", memory_facts=True)
    [row] = op.plan(keyed(base), keyed(loom), {}, op.Options(prune=True))
    assert (row.action, row.writes) == ("untouched", False)


def test_a_prune_with_no_base_still_steps_a_row_sent_again():
    """With no base nothing tells a prune sent again from a first one: a copy follows, then
    drops its own fields."""
    once = _pruned(None, _seed("copy_of", inverse="held_up_by", usage_notes="u"))
    assert (once.layer, once.fields) == ("follow", {"usage_notes": "u"})
    assert _pruned(None, once).fields == {}


def test_three_way_takes_the_side_that_changed_a_field():
    base = [term("a", description="d0", usage_notes="u0")]
    loom = [term("a", description="d0", usage_notes="u-loom")]
    file = [term("a", description="d-file", usage_notes="u0")]
    got = rows(loom, file, base=base)["a"]
    assert got.action == "change"
    assert got.result is not None
    assert (got.result.fields["description"], got.result.fields["usage_notes"]) == (
        "d-file",
        "u-loom",
    )


def test_three_way_keeps_a_term_only_loom_changed():
    got = rows(
        [term("a", description="loom")],
        [term("a", description="d0")],
        base=[term("a", description="d0")],
    )
    assert got["a"].action == "kept"


def test_three_way_conflict_and_its_resolutions():
    base, loom, file = (
        [term("a", description="d0")],
        [term("a", description="loom")],
        [term("a", description="file")],
    )
    conflict = rows(loom, file, base=base)["a"]
    assert (conflict.action, conflict.cause) == ("conflict", "changed_in_loom")
    assert [(f.field, f.conflict) for f in conflict.fields] == [("description", True)]
    assert not conflict.writes
    taken = rows(loom, file, base=base, take_file={("entity_type", "a")})["a"]
    assert taken.action == "change" and taken.result is not None
    assert taken.result.fields["description"] == "file"
    kept = rows(loom, file, base=base, keep_loom={("entity_type", "a")})["a"]
    assert kept.action == "kept"


def test_three_way_merges_set_fields_by_element():
    base = [term("a", aliases=["x", "y"])]
    loom = [term("a", aliases=["x", "y", "loom"])]
    file = [term("a", aliases=["file", "x"])]
    got = rows(loom, file, base=base)["a"]
    assert got.action == "change" and got.result is not None
    assert got.result.fields["aliases"] == ["file", "loom", "x"]


def test_a_term_added_on_both_sides_differently_conflicts():
    got = rows([term("a", description="loom")], [term("a", description="file")], base=[])["a"]
    assert (got.action, got.cause) == ("conflict", "both_added")


def test_meta_sha256_serves_as_the_base_of_its_term():
    exported = term("a", description="d0")
    file = [replace(term("a", description="file"), meta_sha256=op.loom_sha256(exported))]
    assert rows([exported], file)["a"].action == "change"
    moved = rows([term("a", description="loom")], file)["a"]
    assert (moved.action, moved.cause) == ("conflict", "changed_in_loom")


def test_only_leaves_every_other_term_untouched():
    got = rows(
        [term("a", description="x"), term("b", description="x")],
        [term("a", description="y"), term("b", description="y")],
        only=frozenset({("entity_type", "a")}),
    )
    assert (got["a"].action, got["b"].action) == ("change", "untouched")


def test_apply_expect_compares_only_when_sent():
    planned = op.plan(
        None, keyed(term("a", description="x")), keyed(term("a", description="y")), op.Options()
    )
    assert op.apply_expect(planned, None) == planned
    expect = dict(op.expect_of(planned))
    assert op.apply_expect(planned, expect) == planned
    moved = op.apply_expect(planned, {("entity_type", "a"): "other"})[0]
    assert (moved.action, moved.cause) == ("conflict", "changed_since_preview")
    unlisted = op.apply_expect(planned, {})[0]
    assert (unlisted.action, unlisted.cause) == ("conflict", "changed_since_preview")


def test_a_retried_apply_with_the_same_expect_writes_nothing_and_refuses_nothing():
    loom, file = keyed(term("a", description="x")), keyed(term("a", description="y"))
    first = op.plan(None, loom, file, op.Options())
    expect = dict(op.expect_of(first))
    landed = {r.key: r.result for r in first if r.result is not None}
    retry = op.apply_expect(op.plan(None, landed, file, op.Options()), expect)
    assert [(r.action, r.cause) for r in retry] == [("same", "")]
    # a three-way merge's retry plans the term kept, Loom holding the merged fields
    base = keyed(term("a", description="d0", usage_notes="u0"))
    loom = keyed(term("a", description="d0", usage_notes="u-loom"))
    file = keyed(term("a", description="d-file", usage_notes="u0"))
    first = op.plan(base, loom, file, op.Options())
    expect = dict(op.expect_of(first))
    landed = {r.key: r.result for r in first if r.result is not None}
    retry = op.apply_expect(op.plan(base, landed, file, op.Options()), expect)
    assert [(r.action, r.cause) for r in retry] == [("kept", "")]


def test_expect_of_names_only_the_rows_an_apply_acts_on():
    planned = op.plan(
        None,
        keyed(term("a"), term("b")),
        keyed(term("a"), term("b", description="y"), term("c")),
        op.Options(),
    )
    assert [k for k, _ in op.expect_of(planned)] == [("entity_type", "b"), ("entity_type", "c")]
    assert dict(op.expect_of(planned))[("entity_type", "c")] == "absent"


def test_plan_sha256_follows_the_actions_and_entries():
    one = op.plan(None, keyed(term("a")), keyed(term("a", description="y")), op.Options())
    again = op.plan(None, keyed(term("a")), keyed(term("a", description="y")), op.Options())
    other = op.plan(None, keyed(term("a")), keyed(term("a", description="z")), op.Options())
    assert op.plan_sha256(one) == op.plan_sha256(again) != op.plan_sha256(other)


def _order(loom: list[TermEntry], file: list[TermEntry], **opts: Any) -> list[str]:
    planned = op.plan(None, keyed(*loom), keyed(*file), op.Options(**opts))
    return [f"{p.action}:{p.key[1]}" for p in op.write_order(planned)]


def test_write_order_frees_names_before_taking_them():
    loom = [term("client", aliases=["buyer"]), term("old")]
    file = [term("client"), term("buyer"), term("zeta", description="z")]
    assert _order(loom, file, prune=True) == [
        "change:client",
        "retire:old",
        "add:buyer",
        "add:zeta",
    ]


def test_write_order_frees_a_name_a_retire_with_other_changes_lets_go_of():
    loom = [term("buyer"), term("customer", description="old")]
    file = [
        term("buyer", aliases=["customer"]),
        term("customer", description="new", status="retired"),
    ]
    assert _order(loom, file) == ["change:customer", "change:buyer"]


def test_write_order_puts_a_parent_type_before_its_new_subtype():
    file = [term("a_child", parent_type="z_parent"), term("z_parent")]
    assert _order([], file) == ["add:z_parent", "add:a_child"]


def test_write_order_puts_no_parent_type_before_a_retired_subtype():
    # A retire's check takes a parent type the plan adds as held, so a retired add sorts
    # by its name alone.
    file = [term("a_child", parent_type="z_parent", status="retired"), term("z_parent")]
    assert _order([], file) == ["add:a_child", "add:z_parent"]


def test_write_order_retires_a_type_before_the_parent_type_it_names_takes_its_names():
    # `svc` is retired under `service`, which takes `svc` as an alias: the retire frees it
    # before the add.
    file = [term("svc", parent_type="service", status="retired"), term("service", aliases=["svc"])]
    assert _order([term("svc")], file) == ["change:svc", "add:service"]
    # Every retire goes before every add, whatever the names: `old` sorts before `svc` and
    # names `service`, which takes `svc`.
    loom = [term("old"), term("svc")]
    file = [
        term("old", parent_type="service", status="retired"),
        term("svc", parent_type="legacy", status="retired"),
        term("legacy"),
        term("service", aliases=["svc"]),
    ]
    assert _order(loom, file) == ["change:old", "change:svc", "add:legacy", "add:service"]


def test_write_order_puts_a_retired_add_with_the_adds():
    # An add frees no name, retired or not.
    loom = [term("b", description="old")]
    file = [term("a_old", status="retired"), term("b", description="new")]
    assert _order(loom, file) == ["change:b", "add:a_old"]


def test_write_order_hides_a_seed_relation_the_namespace_stores_no_row_of_first():
    # The plan reads stored rows alone, so the hide is an add, yet the unstored seed
    # relation holds `references` and `related_to` until it, and the terms that take them
    # sort before it: attributes and entity types sort before relation verbs.
    hide = TermEntry("relation_verb", "references", "hide", "seed", "accepted", None, {})
    file = [hide, term("references", kind="attribute"), term("link", aliases=["related_to"])]
    planned = op.plan(None, {}, keyed(*file), op.Options())
    assert [(p.action, *p.key) for p in op.write_order(planned)] == [
        ("add", "relation_verb", "references"),
        ("add", "attribute", "references"),
        ("add", "entity_type", "link"),
    ]


def test_write_order_retires_subtypes_before_their_parent():
    loom = [term("a_parent"), term("b_child", parent_type="a_parent")]
    file = [
        term("a_parent", status="retired"),
        term("b_child", parent_type="a_parent", status="retired"),
    ]
    assert _order(loom, file) == ["retire:b_child", "retire:a_parent"]


def test_write_order_detaches_subtypes_before_retiring_their_parent():
    loom = [term("a_parent"), term("b_child", parent_type="a_parent")]
    file = [term("a_parent", status="retired"), term("b_child")]
    assert _order(loom, file) == ["change:b_child", "retire:a_parent"]


def test_write_order_puts_each_parent_type_first_down_a_chain_deeper_than_recursion_goes():
    # t0000's parent type is t0001, and so on: the order is the chain read from its top
    names = [f"t{i:04d}" for i in range(3_000)]
    file = [term(n, parent_type=p) for n, p in zip(names, names[1:], strict=False)]
    file.append(term(names[-1]))
    assert _order([], file) == [f"add:{n}" for n in reversed(names)]


def test_write_order_retires_a_cycle_of_types_once_each():
    loom = [term("a", parent_type="b"), term("b", parent_type="a")]
    file = [
        term("a", parent_type="b", status="retired"),
        term("b", parent_type="a", status="retired"),
    ]
    assert _order(loom, file) == ["retire:b", "retire:a"]


def test_write_order_leaves_out_rows_that_store_nothing():
    loom = [term("a", description="loom")]
    file = [term("a", description="file"), term("b")]
    planned = op.plan(keyed(term("a", description="d0")), keyed(*loom), keyed(*file), op.Options())
    assert [p.key[1] for p in op.write_order(planned)] == ["b"]


def test_type_delta_counts_accepted_entity_types():
    planned = rows(
        [term("gone"), term("waiting", status="pending")],
        [
            term("new"),
            term("held", status="pending"),
            term("waiting"),
            term("verb", kind="relation_verb"),
        ],
        prune=True,
    )
    deltas = {n: op.type_delta(p) for n, p in planned.items()}
    assert deltas == {"gone": -1, "held": 0, "new": 1, "verb": 0, "waiting": 1}
