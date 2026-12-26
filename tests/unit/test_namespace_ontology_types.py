# ruff: noqa: F811 — the table, fleet and clock fixtures are imported and named in signatures
"""Parent types through `namespace.register_ontology` and `namespace.list_ontology`: a
non-empty parent type waits for every live replica to store the column, is stored and
kept by a write that leaves it out, joins the term's digest, and is refused on another
kind, unknown, looping, nested past three levels or pending under an accepted type, and
on a retire only unknown at every status or looping; a type that live types name as
their parent type is not retired or made pending, nor restored past three levels or as
pending above an accepted type; the list serves each type's parent type and warns of a
chain cut anyway; and a link's entity end fits an endpoint list naming a type above it."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.identity.app import namespace_ontology as onto
from server.identity.domain import relations
from server.identity.domain.relations import Normalised, Refusal
from server.identity.domain.type_tree import ONTOLOGY_TYPES_MIGRATION
from tests.unit.test_namespace_ontology import (  # noqa: F401 — the fixtures
    Ontology,
    _held,
    _inherited,
    _list,
    _register,
    admin,
    clock,
    fleet,
    ref_rows,
    table,
)


def _type(name: str, **fields: Any) -> Any:
    return _register(kind="entity_type", name=name, **fields)


async def _refused(**fields: Any) -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        await _type(**fields)
    return refused.value


async def test_a_parent_type_is_stored_kept_cleared_and_digested(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _type("service")
    bare = await _type("microservice")
    clock[0] += timedelta(seconds=5)
    out = await _type("microservice", parent_type="service")
    assert out.entry is not None and out.entry.parent_type == "service"
    assert ONTOLOGY_TYPES_MIGRATION in fleet
    # The digest covers the parent type.
    assert out.sha256 != bare.sha256
    clock[0] += timedelta(seconds=5)
    kept = await _type("microservice", description="One deployable.")
    assert kept.entry is not None and kept.entry.parent_type == "service"
    listed = {e.name: e.parent_type for e in await _list(kind="entity_type")}
    assert listed == {"microservice": "service", "service": ""}
    clock[0] += timedelta(seconds=5)
    fleet.clear()
    cleared = await _type("microservice", parent_type="")
    assert cleared.entry is not None and cleared.entry.parent_type == ""
    # Clearing it asks no gate: an older build stores the row as it.
    assert ONTOLOGY_TYPES_MIGRATION not in fleet
    stored = {r["name"]: r["parent_type"] for r in table.final()}
    assert stored == {"microservice": "", "service": ""}


async def _sourced(table: Ontology, kind: str, name: str, source: str) -> dict[str, Any]:
    """The stored row of `name` again a second later with `source`, as a file or a starter
    import would write it; the row."""
    [row] = [r for r in table.final() if (r["kind"], r["name"]) == (kind, name)]
    row = row | {"source": source, "updated_at": row["updated_at"] + timedelta(seconds=1)}
    await table.ch.insert("loom.namespace_ontology", [row])
    onto.forget("acme", "eng")
    return row


async def test_a_register_and_a_memory_facts_action_keep_the_stored_source(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a write rewrites a term without the `source` stored on it, which no
    build writes yet: every write keeps the stored value, so a later import's label
    survives an edit by hand."""
    await _type("service")
    typed = await _sourced(table, "entity_type", "service", "file:types.yaml@abc")
    clock[0] += timedelta(seconds=5)
    await _type("service", description="One deployable unit.")
    [edited] = [r for r in table.final() if r["name"] == "service"]
    assert edited == typed | {"description": "One deployable unit.", "updated_at": clock[0]}
    await _inherited("use_for_memory_facts", name="blocks")
    seed = await _sourced(table, "relation_verb", "blocks", "starter:eng@1")
    clock[0] += timedelta(seconds=5)
    await _inherited("stop_using_for_memory_facts", name="blocks")
    [moved] = [r for r in table.final() if r["name"] == "blocks"]
    assert moved == seed | {"status": "unused", "updated_at": clock[0]}


async def test_a_parent_type_waits_for_the_fleet(
    table: Ontology, clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []

    async def behind(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return migration != ONTOLOGY_TYPES_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", behind)
    await _type("service")
    with pytest.raises(OverloadedError) as waiting:
        await _type("microservice", parent_type="service")
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    assert asked == [ONTOLOGY_TYPES_MIGRATION]
    assert [r["name"] for r in table.final()] == ["service"]


@pytest.mark.parametrize(
    ("kind", "word"), [("relation_verb", "relation"), ("attribute", "attribute")]
)
async def test_a_parent_type_on_another_kind_is_refused(
    table: Ontology, fleet: list[int], kind: str, word: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(kind=kind, name="owns", parent_type="")
    assert refused.value.extra == {"reason": "parent_on_kind", "field": "parent_type"}
    assert refused.value.message == (
        f"Not registered: parent_type applies to an entity type only; {word} owns is not one."
    )
    assert table.ch.inserted("namespace_ontology") == [] and fleet == []


async def test_an_unknown_looping_too_deep_or_pending_parent_type_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    unknown = await _refused(name="microservice", parent_type="service")
    assert unknown.extra == {"reason": "parent_type_unknown", "field": "parent_type"}
    # The same words fit a retired parent type, which a restore brings back.
    words = (
        "Not registered: no accepted or pending entity type {parent} in eng to be "
        "microservice's parent type; register or restore {parent} first, or choose another "
        "parent type."
    )
    assert unknown.message == words.format(parent="service")
    await _type("legacy", status="tombstoned")
    retired = await _refused(name="microservice", parent_type="legacy")
    assert retired.extra == unknown.extra
    assert retired.message == words.format(parent="legacy")
    for name, parent in (
        ("system", ""),
        ("component", "system"),
        ("service", "component"),
        ("microservice", "service"),
    ):
        await _type(name, parent_type=parent)
    clock[0] += timedelta(seconds=5)
    loop = await _refused(name="system", parent_type="microservice")
    assert loop.extra == {
        "reason": "parent_type_cycle",
        "field": "parent_type",
        "chain": ["system", "component", "service", "microservice", "system"],
    }
    # Top first, as every chain: microservice would be system's parent type.
    assert loop.message == (
        "Not registered: system > component > service > microservice > system would make "
        "system its own parent type."
    )
    deep = await _refused(name="lambda", parent_type="microservice")
    assert deep.extra == {
        "reason": "parent_type_depth",
        "field": "parent_type",
        "chain": ["system", "component", "service", "microservice", "lambda"],
    }
    assert deep.message == (
        "Not registered: system > component > service > microservice > lambda would put 4 "
        "parent types above lambda; a type has at most 3."
    )
    await _type("draft", status="pending")
    pending = await _refused(name="ticket", parent_type="draft")
    assert pending.extra == {
        "reason": "parent_type_pending",
        "field": "parent_type",
        "parent": "draft",
    }
    assert pending.message == (
        "Not registered: ticket's parent type draft is pending; accept draft first."
    )
    # A pending type may wait under a pending parent type.
    out = await _type("ticket", parent_type="draft", status="pending")
    assert out.entry is not None and out.entry.parent_type == "draft"
    assert {r["name"] for r in table.final()} == {
        "legacy",
        "system",
        "component",
        "service",
        "microservice",
        "draft",
        "ticket",
    }


async def test_a_retire_that_sets_a_parent_type_refuses_an_unknown_name_or_a_loop(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a retire stores a parent type the namespace holds no entity type of, or
    one that loops, or when it refuses a parent type that is retired too, as an exported
    subtree names one: the restore that makes the type live checks the rest. A retire that
    keeps the stored parent type checks nothing, as a chain cut since never blocks it."""
    await _type("service")
    await _type("microservice", parent_type="service")
    await _type("legacy", status="tombstoned")
    clock[0] += timedelta(seconds=5)
    unknown = await _refused(name="microservice", parent_type="missing", status="tombstoned")
    assert unknown.extra == {"reason": "parent_type_unknown", "field": "parent_type"}
    # No restore can help: any entity type of the name would do.
    assert unknown.message == (
        "Not registered: no entity type missing in eng to be microservice's parent type; "
        "register missing first, or choose another parent type."
    )
    loop = await _refused(name="service", parent_type="microservice", status="tombstoned")
    assert loop.extra["reason"] == "parent_type_cycle"
    retired = await _type("microservice", status="tombstoned")
    assert retired.entry is not None and retired.entry.parent_type == "service"
    clock[0] += timedelta(seconds=5)
    moved = await _type("microservice", parent_type="legacy", status="tombstoned")
    assert moved.entry is not None and moved.entry.parent_type == "legacy"
    clock[0] += timedelta(seconds=5)
    restore = await _refused(name="microservice", status="accepted")
    assert restore.extra == {"reason": "parent_type_unknown", "field": "parent_type"}


async def test_a_save_the_name_and_parent_checks_both_refuse_is_told_of_the_name(
    table: Ontology, fleet: list[int]
) -> None:
    # The names are checked before the hierarchy, as for every kind.
    await _type("service")
    both = await _refused(name="microservice", aliases=["service"], parent_type="missing")
    assert both.extra["reason"] == "alias_taken"


async def test_a_parent_type_with_live_subtypes_is_not_retired_or_made_pending(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _type("service")
    await _type("microservice", parent_type="service")
    await _type("daemon", parent_type="service", status="pending")
    clock[0] += timedelta(seconds=5)
    retire = await _refused(name="service", status="tombstoned")
    assert retire.extra == {
        "reason": "type_has_children",
        "field": "status",
        "children": ["daemon", "microservice"],
    }
    assert retire.message == (
        "Not registered: service is the parent type of daemon and microservice; choose "
        "another parent type for them first, or retire them too."
    )
    # A pending parent type holds no accepted subtype, so the subtype may go pending too.
    demote = await _refused(name="service", status="pending")
    assert demote.extra["children"] == ["microservice"]
    assert demote.message == (
        "Not registered: service is the parent type of microservice; choose another parent "
        "type for it first, or move it to pending too."
    )
    await _type("microservice", status="tombstoned")
    clock[0] += timedelta(seconds=5)
    out = await _type("service", status="pending")
    assert out.entry is not None and out.entry.status == "pending"
    clock[0] += timedelta(seconds=5)
    assert (await _refused(name="service", status="tombstoned")).extra["children"] == ["daemon"]
    await _type("daemon", parent_type="")
    clock[0] += timedelta(seconds=5)
    gone = await _type("service", status="tombstoned")
    assert gone.entry is not None and gone.entry.status == "tombstoned"


async def test_a_restore_of_a_parent_type_is_checked_against_the_subtypes_naming_it(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # An older build retired `system`, and three levels were registered below `component`
    # since: the chain was cut at `system`, so none of them was refused.
    await _held(table, "system", status="tombstoned")
    for name, parent in (
        ("component", "system"),
        ("service", "component"),
        ("microservice", "service"),
        ("lambda", "microservice"),
    ):
        await _held(table, name, parent_type=parent)
    clock[0] += timedelta(seconds=5)
    deep = await _refused(name="system")
    assert deep.extra == {
        "reason": "parent_type_depth",
        "field": "parent_type",
        "chain": ["system", "component", "service", "microservice", "lambda"],
    }
    assert deep.message == (
        "Not registered: system > component > service > microservice > lambda would put 4 "
        "parent types above lambda; a type has at most 3."
    )
    await _type("lambda", parent_type="")
    clock[0] += timedelta(seconds=5)
    # A pending type holds no accepted subtype, whether a demote or a restore makes it so.
    pending = await _refused(name="system", status="pending")
    assert pending.extra == {
        "reason": "type_has_children",
        "field": "status",
        "children": ["component"],
    }
    assert pending.message == (
        "Not registered: system is the parent type of component; choose another parent "
        "type for it first, or move it to pending too."
    )
    out = await _type("system")
    assert out.entry is not None and out.entry.status == "accepted"
    assert [r["status"] for r in table.final() if r["name"] == "system"] == ["accepted"]


async def test_a_refusal_lists_five_subtypes_and_counts_the_rest(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _type("service")
    for i in range(7):
        await _type(f"s{i}", parent_type="service")
    clock[0] += timedelta(seconds=5)
    refused = await _refused(name="service", status="tombstoned")
    assert refused.message.startswith(
        "Not registered: service is the parent type of s0, s1, s2, s3, s4 and 2 more; "
    )
    assert len(refused.extra["children"]) == 7


async def test_an_edit_of_a_type_whose_chain_is_already_cut_is_not_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # An older build retired `service` under `microservice`: the list warns, and an edit
    # that leaves the parent type and status alone still saves.
    await _held(table, "microservice", parent_type="service")
    await _held(table, "service", status="tombstoned")
    [entry] = await _list(kind="entity_type")
    assert [w.code for w in entry.warnings] == ["parent_type_chain_broken"]
    assert entry.warnings[0].text.startswith(
        "microservice's parent type service is not an accepted entity type"
    )
    clock[0] += timedelta(seconds=5)
    out = await _type("microservice", description="One deployable.")
    assert out.entry is not None and out.entry.parent_type == "service"


async def test_a_links_entity_end_fits_a_list_naming_a_type_above_it(
    table: Ontology, fleet: list[int]
) -> None:
    await _type("service")
    await _type("microservice", parent_type="service")
    await _register(name="runs_on", from_types=["entity:service"], to_types=["entity:host"])
    ix = await onto.load_relations("acme", "eng")
    stated = relations.normalise(ix, "runs_on", "entity:microservice", "entity:host", "m", "h")
    assert isinstance(stated, Normalised) and stated.relation == "runs_on"
    assert relations.normalise(ix, "runs_on", "entity:person", "entity:host", "p", "h") == Refusal(
        "endpoint_type", "from", "entity:person"
    )
