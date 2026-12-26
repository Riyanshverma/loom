# ruff: noqa: F811 — the table, fleet and clock fixtures are imported and named in signatures
"""The starter vocabularies: their terms and words, no spelling one shares with another
term of the starters or the seed, how a ref names a version, the list op, and plan and
apply with `starter`: every term added with the starter as its source, a second plan all
`same` or `kept`, a namespace's own term kept, `status: pending` writing the own terms
pending and the two seed relations accepted, a bulk Accept with `keep_source` keeping
each row's starter and leaving a term rejected since the list was read as it stands, the
audit subjects, and the refusals."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from server.core.errors import ValidationError
from server.identity.api.models_ontology_files import (
    NamespaceApplyOntologyInput,
    NamespaceApplyOntologyOutput,
    NamespaceExportOntologyInput,
    NamespaceListOntologyStartersInput,
    NamespacePlanOntologyInput,
    NamespacePlanOntologyOutput,
)
from server.identity.app import ontology_files
from server.identity.app import ontology_plan_apply as opa
from server.identity.domain import ontology_starters, relation_seed
from server.identity.domain.relation_map import stored_form
from server.identity.domain.vocabulary_fold import key_text
from tests.unit.test_namespace_ontology import (  # noqa: F401 — the fixtures
    Ontology,
    _register,
    admin,
    clock,
    fleet,
    table,
)

ENGINEERING = "starter:engineering@1"


def _terms(name: str) -> list[Any]:
    return list(ontology_starters.document(name, 1).terms.values())


def test_each_starter_holds_its_terms_and_its_two_seed_relations_follow_the_seed() -> None:
    engineering, customer = _terms("engineering"), _terms("customer")
    assert (len(engineering), len(customer)) == (15, 11)
    kinds = [(t.kind, t.layer) for t in engineering]
    assert kinds.count(("entity_type", "own")) == 8
    assert kinds.count(("relation_verb", "own")) == 5
    follows = [t for t in engineering if t.layer == "follow"]
    assert [(t.name, t.memory_facts, t.status) for t in follows] == [
        ("caused_by", True, "accepted"),
        ("member_of", True, "accepted"),
    ]
    assert [t.kind for t in customer].count("entity_type") == 7
    types = {t.name for t in [*engineering, *customer] if t.kind == "entity_type"}
    # within the 20 types one extraction input offers
    assert len(types) == 14
    # no usage notes or code refs: a starter tells agents nothing
    for t in [*engineering, *customer]:
        assert not {"usage_notes", "code_refs"} & set(t.values)
        assert t.values["description"]


def test_no_spelling_is_stored_as_another_verb_s_or_folds_onto_another_type_s() -> None:
    verbs: dict[str, set[str]] = {}
    types: dict[str, set[str]] = {}
    for name in ontology_starters.STARTERS:
        for t in _terms(name):
            if t.layer == "follow":
                continue  # the seed relation itself, checked below
            spellings = {t.name, *(t.values.get("aliases") or ())}
            if t.kind == "relation_verb":
                inverse = t.values.get("inverse")
                forms = [stored_form(s) for s in [*spellings, *([inverse] if inverse else [])]]
                assert len(set(forms)) == len(forms), t.name
                verbs.setdefault(t.name, set()).update(forms)
            else:
                types.setdefault(t.name, set()).update(key_text(s) for s in spellings)
    for r in relation_seed.SEED:
        spellings = [r.name, *r.aliases, *([r.inverse] if r.inverse else [])]
        verbs.setdefault(r.name, set()).update(stored_form(s) for s in spellings)
    for held in (verbs, types):
        owner: dict[str, str] = {}
        for name, forms in held.items():
            for form in forms:
                assert owner.setdefault(form, name) == name, (form, owner[form], name)


@pytest.mark.parametrize(
    ("ref", "resolved"),
    [
        ("engineering", ("engineering", 1)),
        ("customer@1", ("customer", 1)),
        ("engineering@2", None),
        ("ops", None),
    ],
)
def test_a_ref_names_a_shipped_version_and_a_bare_name_the_latest(
    ref: str, resolved: tuple[str, int] | None
) -> None:
    assert ontology_starters.resolve(ref) == resolved


async def test_the_list_names_each_starter_with_its_words_and_terms() -> None:
    out = await ontology_files.handle_namespace_list_ontology_starters(
        NamespaceListOntologyStartersInput()
    )
    listed = [(s.name, s.version, s.latest, s.title, len(s.terms)) for s in out.starters]
    assert listed == [
        ("engineering", 1, 1, "Engineering", 15),
        ("customer", 1, 1, "Customer", 11),
    ]
    assert out.starters[1].summary == (
        "Accounts, contacts, tickets, products, subscriptions, deals and policies"
    )
    account = out.starters[1].terms[0]
    assert (account.name, account.aliases, account.follow) == (
        "account",
        ["company", "client", "customer"],
        "",
    )
    assert [t.name for t in out.starters[0].terms if t.follow == "seed"] == [
        "caused_by",
        "member_of",
    ]


async def _plan(**fields: Any) -> NamespacePlanOntologyOutput:
    body = {"org": "acme", "namespace": "eng", **fields}
    return await opa.handle_namespace_plan_ontology(NamespacePlanOntologyInput(**body))


async def _apply(**fields: Any) -> NamespaceApplyOntologyOutput:
    body = {"org": "acme", "namespace": "eng", **fields}
    return await opa.handle_namespace_apply_ontology(NamespaceApplyOntologyInput(**body))


def _stored(table: Ontology) -> dict[str, dict[str, Any]]:
    return {r["name"]: r for r in table.final()}


@pytest.fixture(autouse=True)
def audited(table: Ontology, monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit rows land in the fake table, as the terms do."""
    table.ch.install(monkeypatch, "server.observability.audit")


async def test_a_starter_adds_every_term_with_itself_as_the_source(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    plan = await _plan(starter="engineering")
    assert (plan.version, plan.totals) == ("engineering@1", {"add": 15})
    assert plan.first_types is not None
    out = await _apply(starter="engineering", expect=plan.expect)
    assert (out.applied.written, out.applied.starter) == (15, "engineering@1")
    stored = _stored(table)
    assert {r["source"] for r in stored.values()} == {ENGINEERING}
    assert stored["caused_by"]["status"] == "accepted"
    audited = [json.loads(r["subject"]) for r in table.ch.inserted("audit_log")]
    assert {(s["source_class"], s["starter"]) for s in audited} == {("starter", "engineering@1")}
    input = NamespaceApplyOntologyInput(org="acme", namespace="eng", starter="engineering")
    summary = opa.apply_audit_subject(input, out.model_dump())
    assert (summary["source_class"], summary["starter"]) == ("starter", "engineering@1")
    clock[0] += timedelta(seconds=5)
    again = await _plan(starter="engineering@1")
    assert set(again.totals) <= {"same", "kept"}


@pytest.mark.parametrize(
    ("sources", "starter"),
    [
        ([], ""),
        ([ENGINEERING, ENGINEERING], "engineering@1"),
        (["file:acme/shop:ontology.yaml"], ""),
        ([ENGINEERING, "starter:customer@1"], ""),
    ],
)
def test_the_applied_starter_is_the_one_every_written_row_records(
    sources: list[str], starter: str
) -> None:
    written: Any = [SimpleNamespace(row={"source": s}) for s in sources]
    assert opa._written_starter(written) == starter


async def test_a_term_the_namespace_holds_is_kept(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(kind="entity_type", name="team", description="Our own teams.")
    clock[0] += timedelta(seconds=5)
    plan = await _plan(starter="engineering")
    team = next(r for r in plan.rows if r.name == "team")
    assert team.action == "kept"
    await _apply(starter="engineering", expect=plan.expect)
    assert _stored(table)["team"]["description"] == "Our own teams."


async def test_pending_writes_the_own_terms_pending_and_the_seed_relations_accepted(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    plan = await _plan(starter="engineering", status="pending")
    await _apply(starter="engineering", status="pending", expect=plan.expect)
    statuses = [r["status"] for r in _stored(table).values()]
    assert (statuses.count("pending"), statuses.count("accepted")) == (13, 2)
    stored = _stored(table)
    assert stored["caused_by"]["status"] == stored["member_of"]["status"] == "accepted"


async def test_a_bulk_accept_keeps_the_starter_on_every_row(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    plan = await _plan(starter="customer", status="pending")
    await _apply(starter="customer", status="pending", expect=plan.expect)
    clock[0] += timedelta(seconds=5)
    terms = yaml.safe_load(ontology_starters.STARTERS["customer"][1])["terms"]
    accepted = [{**t, "status": "accepted"} for t in terms]
    body = {
        "document": json.dumps({"format": "loom-ontology/1", "terms": accepted}),
        "format": "json",
        "only": [{"kind": t["kind"], "name": t["name"]} for t in terms],
        "keep_source": True,
    }
    accept = await _plan(**body)
    out = await _apply(**body, expect=accept.expect)
    assert (out.applied.written, out.applied.starter) == (11, "customer@1")
    stored = _stored(table)
    assert {(r["status"], r["source"]) for r in stored.values()} == {
        ("accepted", "starter:customer@1")
    }
    input = NamespaceApplyOntologyInput(org="acme", namespace="eng", **body)
    summary = opa.apply_audit_subject(input, out.model_dump())
    assert (summary["source_class"], summary["starter"]) == ("", "customer@1")
    # the renderers say "Accepted 11 terms from customer@1" only when the two counts agree
    assert (summary["written"], summary["accepted"]) == (11, 11)


async def test_a_bulk_accept_leaves_a_term_rejected_after_the_list_was_read(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """The dashboard's Accept all: the fresh export's pending terms sent accepted, any other
    sent as the export holds it, which plans `same` and writes nothing."""
    plan = await _plan(starter="customer", status="pending")
    await _apply(starter="customer", status="pending", expect=plan.expect)
    clock[0] += timedelta(seconds=5)
    await _register(kind="entity_type", name="deal", status="tombstoned")
    exported = await ontology_files.handle_namespace_export_ontology(
        NamespaceExportOntologyInput(org="acme", namespace="eng", format="json")
    )
    listed = {(t.kind, t.name) for t in _terms("customer")}
    terms = [
        {**t, "status": "accepted"} if t.get("status") == "pending" else t
        for t in json.loads(exported.document)["terms"]
        if (t["kind"], t["name"]) in listed
    ]
    body = {
        "document": json.dumps({"format": "loom-ontology/1", "terms": terms}),
        "format": "json",
        "only": [{"kind": k, "name": n} for k, n in sorted(listed)],
        "keep_source": True,
    }
    accept = await _plan(**body)
    assert next(r for r in accept.rows if r.name == "deal").action == "same"
    out = await _apply(**body, expect=accept.expect)
    assert out.applied.written == 10
    stored = _stored(table)
    assert stored["deal"]["status"] == "tombstoned"
    assert {r["status"] for n, r in stored.items() if n != "deal"} == {"accepted"}


@pytest.mark.parametrize(
    ("fields", "field", "reason", "said"),
    [
        (
            {"starter": "ops"},
            "starter",
            "starter_unknown",
            "no starter vocabulary ops. Starters: engineering, customer",
        ),
        (
            {"starter": "engineering@2"},
            "starter",
            "starter_unknown",
            "no starter vocabulary engineering@2",
        ),
        ({}, "document", "document_invalid", "send a document or a starter"),
        (
            {"starter": "customer", "document": "terms: []"},
            "starter",
            "document_invalid",
            "not both",
        ),
        (
            {"starter": "customer", "keep_source": True},
            "keep_source",
            "document_invalid",
            "without source",
        ),
        (
            {"starter": "customer", "base": "terms: []"},
            "base",
            "document_invalid",
            "only adds the terms",
        ),
        (
            {"starter": "customer", "prune": True},
            "prune",
            "document_invalid",
            "only adds the terms",
        ),
        (
            {"starter": "customer", "source": "x"},
            "source",
            "document_invalid",
            "only adds the terms",
        ),
        (
            {"starter": "customer", "commit": "3f2a1c9"},
            "commit",
            "document_invalid",
            "only adds the terms",
        ),
    ],
)
async def test_a_starter_sent_with_what_it_cannot_take_is_refused(
    table: Ontology, fields: dict[str, Any], field: str, reason: str, said: str
) -> None:
    for call in (_plan, _apply):
        with pytest.raises(ValidationError) as refused:
            await call(**fields)
        assert (refused.value.extra["field"], refused.value.extra["reason"]) == (field, reason)
        assert said in str(refused.value)
    assert table.final() == []
