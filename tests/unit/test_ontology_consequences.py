"""The sentence each plan row serves (`server.identity.domain.ontology_consequences`)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from server.identity.domain import ontology_consequences as oc
from server.identity.domain import ontology_plan as op
from server.identity.domain.ontology_doc import Key, TermEntry


def term(
    name: str, kind: str = "entity_type", status: Any = "accepted", **fields: Any
) -> TermEntry:
    return TermEntry(kind, name, "own", "", status, None, fields)


def keyed(*entries: TermEntry) -> dict[Key, TermEntry]:
    return {(e.kind, e.name): e for e in entries}


def said(
    loom: list[TermEntry],
    file: list[TermEntry],
    base: list[TermEntry] | None = None,
    *,
    counts: dict[str, int] | None = None,
    **opts: Any,
) -> str:
    rows = op.plan(
        keyed(*base) if base is not None else None, keyed(*loom), keyed(*file), op.Options(**opts)
    )
    written = [r for r in rows if r.action not in ("same", "untouched")]
    assert len(written) == 1, written
    return oc.consequence(
        written[0],
        "billing",
        counts=counts,
        create_only=opts.get("mode") == "create_only",
        keep_loom=written[0].key in opts.get("keep_loom", ()),
    )


def test_an_added_type_is_offered_and_a_pending_one_waits():
    assert said([], [term("invoice")]) == "Extraction offers it within a minute."
    assert said([], [term("invoice", status="pending")]) == (
        "Nothing changes until someone accepts it."
    )


def test_a_change_says_what_each_field_class_does():
    assert said([term("a", description="x")], [term("a", description="y")]).startswith(
        "Extraction reads the new description within a minute"
    )
    assert said([term("a", usage_notes="x")], [term("a", usage_notes="y")]) == (
        "Agents read the new notes in new sessions."
    )
    assert said([term("a")], [term("a", parent_type="party")]) == "Filters for party include it."
    assert said([term("a", parent_type="party")], [term("a")]) == "It becomes a top-level type."


def test_a_three_way_merge_names_both_sides():
    base = [term("a", description="d0", aliases=["x"])]
    loom = [term("a", description="d0", aliases=["x", "y"])]
    file = [term("a", description="d1", aliases=["x"])]
    assert said(loom, file, base).startswith(
        "Applies the file's description; keeps Loom's aliases. Extraction reads"
    )


def test_a_conflict_kept_and_retire_sentences():
    base, loom, file = (
        [term("a", description="d0")],
        [term("a", description="loom")],
        [term("a", description="file")],
    )
    assert said(loom, file, base) == "Choose Loom's or the file's description."
    assert said(loom, file, mode="create_only") == "Loom's kept: already in billing."
    assert said([term("a"), term("b")], [term("a")], prune=True) == (
        "Extraction stops offering it; stored facts and types stay."
    )


def test_a_kept_term_says_why_loom_s_version_stays():
    exported = term("a", description="d0")
    meta = op.loom_sha256(exported)
    moved = [term("a", description="loom")]
    unchanged_file = [replace(exported, meta_sha256=meta)]
    changed_file = [replace(term("a", description="file"), meta_sha256=meta)]
    assert said(moved, unchanged_file) == (
        "Changed in Loom since the file's base; the file does not change it."
    )
    assert said(moved, changed_file, mode="create_only") == "Loom's kept: already in billing."
    keep = {("entity_type", "a")}
    assert said([exported], changed_file, keep_loom=keep) == "Loom's version is kept."
    base = [term("a", description="d0")]
    assert said(moved, [term("a", description="file")], base, keep_loom=keep) == (
        "Loom's version is kept."
    )


def test_an_alias_of_a_relation_counts_the_facts_it_reads():
    loom = [term("pays", "relation_verb")]
    file = [term("pays", "relation_verb", aliases=["settles"])]
    row = op.plan(None, keyed(*loom), keyed(*file), op.Options())[0]
    (form,) = oc.relation_forms(row)
    assert said(loom, file, counts={form: 3}) == (
        "New facts written as settles are stored as pays; 3 stored facts written as settles "
        "read as pays."
    )
    assert said(loom, file) == "New facts written as settles are stored as pays."
    assert said(file, loom) == (
        "New facts written as settles stay settles; relation=settles no longer finds pays facts."
    )


def test_an_inverse_of_a_relation_says_the_facts_it_swaps_in_a_sentence():
    loom = [term("pays", "relation_verb")]
    file = [term("pays", "relation_verb", inverse="paid_by")]
    row = op.plan(None, keyed(*loom), keyed(*file), op.Options())[0]
    (form,) = oc.relation_forms(row)
    assert said(loom, file, counts={form: 2}) == (
        "2 stored facts written as paid_by will read as pays, with their ends swapped."
    )
    assert said(loom, file) == (
        "Facts written as paid_by will read as pays, with their ends swapped."
    )


def test_a_row_that_writes_nothing_says_nothing():
    row = op.plan(None, keyed(term("a")), keyed(term("a")), op.Options())[0]
    assert oc.consequence(row, "billing", counts=None) == ""


def test_a_change_to_a_pending_term_waits_for_its_accept() -> None:
    """Fails when a change to a term pending before and after says what memory facts,
    extraction or agents read: nothing reads a pending term, and `relation_map.build`
    folds no pending verb's spellings."""
    pending = term("pays", "relation_verb", status="pending")
    aliased = term("pays", "relation_verb", status="pending", aliases=["settles"])
    row = op.plan(None, keyed(pending), keyed(aliased), op.Options())[0]
    assert oc.relation_forms(row) == []
    assert said([pending], [aliased], counts={}) == (
        "Applies the file's aliases. Nothing changes until someone accepts it."
    )
    assert said([aliased], [pending]) == (
        "Applies the file's aliases. Nothing changes until someone accepts it."
    )
    described = term("invoice", status="pending", description="A bill.")
    assert said([term("invoice", status="pending")], [described]) == (
        "Applies the file's description. Nothing changes until someone accepts it."
    )


def test_accepting_a_pending_relation_names_each_spelling_it_turns_on() -> None:
    """Fails when the accept of a pending own verb reads as using its spellings already,
    and names none of them nor the facts they read."""
    pending = term(
        "pays", "relation_verb", status="pending", aliases=["settles"], inverse="paid_by"
    )
    accepted = replace(pending, status="accepted")
    row = op.plan(None, keyed(pending), keyed(accepted), op.Options())[0]
    forms = oc.relation_forms(row)
    assert len(forms) == 2
    assert said([pending], [accepted], counts=dict.fromkeys(forms, 2)) == (
        "New facts written as settles are stored as pays; 2 stored facts written as settles "
        "read as pays. 2 stored facts written as paid_by will read as pays, with their ends "
        "swapped."
    )
