# ruff: noqa: F811 — the table, fleet and clock fixtures are imported and named in signatures
"""namespace.apply_ontology and namespace.plan_ontology through their handlers over the
fake table: an apply writes its terms, files one audit row per written term and records
its file version, one millisecond past a stored version ahead of the clock; a record that
fails answers 503 `files_unrecorded` with the terms stored, and a re-run records it;
`keep_source` keeps each term's recorded source, and a commit sent with no source leaves
each written row's `file:`; a term in a tracker namespace, an own
term's memory-facts use and a term past the entries limit are refused rows; a stored code
ref removed between the plan's read and the claim is resolved under the claim; and a plan
whose file versions were not read answers no last applied version and says so; a term
listing more code refs than a register takes, or a file with more terms naming new refs
than a namespace holds, is refused before any ref is read, a ref many terms list is
resolved once and refuses each of them, a ref read that fails stops the other workers,
an apply counts the term rows it stored, and only a plan reads the stored facts its rows'
spellings count; a live binding an apply sets is checked as a register checks it, under the
live sources claim once every live replica keeps one, a stored one it keeps is not checked
again, and a plan checks a binding for a namespace admin alone, under no audience; a term
a merge takes past the code refs a register takes names refs the caller cannot read only
when it holds some; an apply that leaves a term out records no file version, so the next
three-way plan still plans the term; a base's ref takes its id form from its repository
alone, so one written as a path, or whose code is gone, is removed when the file drops or
replaces it, one in no repository the caller reads stays text, and a base's terms do not
count against the refs bound; a file's ref that names a stored ref in another form is not
read in the index; the facet fields a derived rule projects are read once per plan,
before the claim when the file states the rule; a file of retired subtypes, under a
type it adds or one retired too, applies to an empty namespace; a retire under a type the
file adds is written before every add, so the add may take its names, and `skip` keeps it
when the add is refused; a hide of a seed relation the namespace stores no row of is
written before a term that takes its words; tune drafts' rejects sent as one file with
`create_only` store, column for column, the rows their registers store; an export at the
document bound applies back, while one past it is refused with how to apply it in parts,
each of which applies back; a part's base cut from the earlier whole version applies a
term that moved between parts, and retires once what no part holds; and parts whose
writes need each other's apply in passes with `on_refusal: skip` until a pass refuses no
term. A prune with no base sent again with the same `expect` is refused
`changed_since_preview`, and planned again it steps its seed relations again."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines, reach
from server.code.app.repo_scope import Repository
from server.core.errors import (
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.api.models_ontology_files import (
    NamespaceApplyOntologyInput,
    NamespaceApplyOntologyOutput,
    NamespaceExportOntologyInput,
    NamespacePlanOntologyInput,
    NamespacePlanOntologyOutput,
)
from server.identity.app import code_refs, namespace_kinds, ontology_files, ontology_lease
from server.identity.app import namespace_ontology as onto
from server.identity.app import ontology_plan_apply as opa
from server.identity.domain import ontology_doc, ontology_offer, relation_map, relations
from server.identity.store import ontology_files as files_store
from server.knowledge.app import facet_reads
from server.knowledge.domain.entity_catalog import ENTITY_CATALOG_MIGRATION
from server.live.app import catalogues
from server.memory.domain.entity_kinds import LiveBinding
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit.claims_fake import memory_claims
from tests.unit.test_namespace_ontology import (  # noqa: F401 — the fixtures
    HIDDEN,
    READ,
    T0,
    Ontology,
    RefRows,
    Refs,
    _register,
    admin,
    clock,
    fleet,
    ref_rows,
    refs,
    table,
)

SOURCE = "acme/shop:ontology.yaml"


def _doc(*terms: dict[str, Any]) -> str:
    """A loom-ontology/1 JSON document of `terms`, each an entity type unless it says."""
    listed = [{"kind": "entity_type", **t} for t in terms]
    return json.dumps({"format": "loom-ontology/1", "terms": listed})


async def _apply(document: str, **fields: Any) -> NamespaceApplyOntologyOutput:
    body = {"org": "acme", "namespace": "eng", "document": document, "format": "json"}
    return await opa.handle_namespace_apply_ontology(
        NamespaceApplyOntologyInput(**{**body, **fields})
    )


async def _plan(document: str, **fields: Any) -> NamespacePlanOntologyOutput:
    body = {"org": "acme", "namespace": "eng", "document": document, "format": "json"}
    return await opa.handle_namespace_plan_ontology(
        NamespacePlanOntologyInput(**{**body, **fields})
    )


@pytest.fixture(autouse=True)
def audited(table: Ontology, monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit rows land in the fake table, as the terms do."""
    table.ch.install(monkeypatch, "server.observability.audit")


@pytest.fixture
def ms_clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """The clock an apply's file record reads."""
    now = [T0]
    monkeypatch.setattr(opa, "naive_utc_now_ms", lambda: now[0])
    return now


def _stored(table: Ontology) -> dict[str, dict[str, Any]]:
    return {r["name"]: r for r in table.final()}


def _files(table: Ontology) -> list[dict[str, Any]]:
    return table.ch.inserted("ontology_files")


async def test_an_apply_writes_its_terms_audits_each_and_records_the_file(
    table: Ontology, fleet: list[int], clock: list[datetime], ms_clock: list[datetime]
) -> None:
    await _register(kind="entity_type", name="customer", description="old")
    document = _doc({"name": "customer", "description": "new"}, {"name": "invoice"})
    out = await _apply(document, source=SOURCE, commit="3f2a1c9")
    assert (out.applied.written, out.totals) == (2, {"add": 1, "change": 1})
    stored = _stored(table)
    assert stored["customer"]["description"] == "new"
    assert {r["source"] for r in stored.values()} == {f"file:{SOURCE}@3f2a1c9"}
    audited = [json.loads(r["subject"]) for r in table.ch.inserted("audit_log")]
    assert [(s["name"], s["action"], s["status_before"], s["status_after"]) for s in audited] == [
        ("customer", "change", "accepted", "accepted"),
        ("invoice", "add", "", "accepted"),
    ]
    assert {(s["source_class"], s["commit"]) for s in audited} == {("file", "3f2a1c9")}
    # Neither a label a writer chose nor a digest that would confirm a guess of the text.
    digests = (hashlib.sha256(document.encode()).hexdigest(), out.plan_sha256)
    assert all(SOURCE not in json.dumps(s) for s in audited)
    assert not any(d in json.dumps(s) for s in audited for d in digests)
    [record] = _files(table)
    assert (record["source"], record["commit_sha"], record["terms_written"]) == (
        SOURCE,
        "3f2a1c9",
        2,
    )
    assert (record["applied_by"], record["applied_at"]) == ("admin@example.com", T0)
    summary = opa.apply_audit_subject(
        NamespaceApplyOntologyInput(org="acme", namespace="eng", document=document),
        out.model_dump(mode="json"),
    )
    assert (summary["action"], summary["written"], summary["skipped"]) == ("apply", 2, 0)
    assert summary["totals"] == {"add": 1, "change": 1}


async def test_the_file_record_moves_past_a_stored_one_ahead_of_the_clock(
    table: Ontology, fleet: list[int], clock: list[datetime], ms_clock: list[datetime]
) -> None:
    ahead = T0 + timedelta(minutes=5, microseconds=250_000)
    await files_store.record(
        files_store.applied_row(
            "acme",
            "eng",
            source=SOURCE,
            commit="aaaaaaa",
            plan_sha256="",
            terms_written=0,
            applied_by="ci",
            applied_at=ahead,
        )
    )
    await _apply(_doc({"name": "customer"}), source=SOURCE, commit="bbbbbbb")
    assert [r["applied_at"] for r in _files(table)][1:] == [ahead + timedelta(milliseconds=1)]
    # a clock past the stored row writes its own time, to the millisecond
    ms_clock[0] = ahead + timedelta(seconds=1)
    await _apply(_doc({"name": "customer"}), source=SOURCE, commit="ccccccc")
    assert _files(table)[-1]["applied_at"] == ahead + timedelta(seconds=1)
    listed = await files_store.files("acme", "eng", source=SOURCE)
    assert [f["commit_sha"] for f in listed] == ["ccccccc"]


async def test_a_record_that_fails_says_the_terms_were_written_and_a_rerun_records_it(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    ms_clock: list[datetime],
    refs: Refs,
    ref_rows: RefRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise ConnectionError("down")

    record = files_store.record
    monkeypatch.setattr(files_store, "record", down)
    document = _doc({"name": "customer", "code_refs": ["acme/billing:models/customer.py#Customer"]})
    with pytest.raises(BackendUnavailableError) as unrecorded:
        await _apply(document, source=SOURCE, commit="3f2a1c9")
    assert unrecorded.value.extra["reason"] == "files_unrecorded"
    assert unrecorded.value.message.startswith("The terms were applied;")
    assert list(_stored(table)) == ["customer"] and _files(table) == []
    # the written term has its ref rows, which the re-run, writing no term, would not write
    assert ref_rows.writes == [
        ("entity_type/customer", [f"{READ}:models/customer.py#Customer"], [f"code-{READ}"])
    ]
    monkeypatch.setattr(files_store, "record", record)
    again = await _apply(document, source=SOURCE, commit="3f2a1c9")
    assert (again.applied.written, again.totals) == (0, {"same": 1})
    assert [(r["commit_sha"], r["terms_written"]) for r in _files(table)] == [("3f2a1c9", 0)]


async def test_a_record_that_fails_is_still_said_when_the_ref_rows_fail_too(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    ms_clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the ref rows' error replaces `files_unrecorded`: whatever fails after the
    terms are written, the caller learns they were, and that a re-run records the file."""
    refs_down = ConnectionError("refs down")

    async def down(*_: Any, **__: Any) -> None:
        raise ConnectionError("down")

    async def refs_fail(*_: Any, **__: Any) -> bool:
        raise refs_down

    monkeypatch.setattr(files_store, "record", down)
    monkeypatch.setattr(onto, "write_ref_rows", refs_fail)
    document = _doc({"name": "customer", "code_refs": ["acme/billing:models/customer.py#Customer"]})
    with pytest.raises(BackendUnavailableError) as unrecorded:
        await _apply(document, source=SOURCE, commit="3f2a1c9")
    assert unrecorded.value.extra["reason"] == "files_unrecorded"
    assert unrecorded.value.__cause__ is refs_down
    assert list(_stored(table)) == ["customer"] and _files(table) == []


async def test_an_apply_changing_every_term_builds_each_index_once(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a file that changes stored terms indexes the namespace again per term:
    the words each term holds, the relations' spellings and the stored forms they claim are
    built once per plan and moved in place as each term is checked, so a change of every
    term of a full namespace grows with the terms, not their square."""
    types = [{"name": f"type{i}", "aliases": [f"kind{i}"]} for i in range(20)]
    verbs = [
        {"kind": "relation_verb", "name": f"verb{i}", "inverse": f"verb{i}_by"} for i in range(20)
    ]
    await _apply(_doc(*types, *verbs))
    built: Counter[str] = Counter()
    for module, name in (
        (onto, "_WordsHeld"),
        (relations, "spelled_by"),
        (relation_map, "spelling_claims"),
    ):
        monkeypatch.setattr(module, name, _counted(built, name, getattr(module, name)))
    clock[0] += timedelta(seconds=5)
    out = await _apply(_doc(*({**t, "description": "new"} for t in [*types, *verbs])))
    assert (out.applied.written, out.totals) == (40, {"change": 40})
    assert built == {"_WordsHeld": 1, "spelled_by": 1, "spelling_claims": 1}


def _counted(built: Counter[str], name: str, real: Any) -> Any:
    def call(*args: Any, **kwargs: Any) -> Any:
        built[name] += 1
        return real(*args, **kwargs)

    return call


# Tune drafts rejected while `order` was stored since the drafts were read.
_REJECTED: list[dict[str, Any]] = [
    {
        "kind": "entity_type",
        "name": "customer",
        "description": "One row per paying customer.",
        "code_refs": [f"{READ}:models/customer.py#Customer"],
    },
    {"kind": "relation_verb", "name": "manag_by", "description": ""},
    {"kind": "entity_type", "name": "order", "description": ""},
]


async def _rejected_one_by_one() -> None:
    """Each draft's reject as the tune card sends it: a register, refused once the name is
    stored."""
    *new, stored = _REJECTED
    for draft in new:
        await _register(status="tombstoned", if_match_sha256="absent", **draft)
    with pytest.raises(PreconditionFailedError):
        await _register(status="tombstoned", if_match_sha256="absent", **stored)


async def _rejected_as_one_file() -> None:
    """The rejects the dashboard holds as the page goes, sent as one apply."""
    document = _doc(*({**draft, "status": "retired"} for draft in _REJECTED))
    await _apply(document, mode="create_only", on_refusal="skip", keep_source=True)


async def _stored_after(
    send: Callable[[], Awaitable[None]], table: Ontology, ref_rows: RefRows
) -> tuple[list[dict[str, Any]], list[tuple[str, list[str], list[str]]]]:
    """The rows and ref rows `send` leaves in a namespace that stored `order` alone, after
    the fake table and the namespace's cached vocabulary are emptied: a second send does
    not see the first's rows."""
    table.ch.calls.clear()
    ref_rows.writes.clear()
    onto.forget("acme", "eng")
    await _register(kind="entity_type", name="order", description="Stored since.")
    await send()
    return table.final(), list(ref_rows.writes)


async def test_tune_rejects_sent_as_one_file_store_the_rows_their_registers_store(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    ref_rows: RefRows,
) -> None:
    """Fails when the apply the dashboard sends as the page goes stores a held reject
    otherwise than its register: any column of a row, the write times included since the
    clock stands still, or its ref rows. Both store a new term retired, never accepted,
    with its description, code refs and no source, and leave a name stored since as it
    is."""
    registered = await _stored_after(_rejected_one_by_one, table, ref_rows)
    applied = await _stored_after(_rejected_as_one_file, table, ref_rows)
    assert applied == registered
    rows, writes = registered
    stored = {
        r["name"]: (r["status"], r["description"], r["code_refs"], r["ever_accepted"], r["source"])
        for r in rows
    }
    assert stored == {
        "customer": (
            "tombstoned",
            "One row per paying customer.",
            _REJECTED[0]["code_refs"],
            0,
            "",
        ),
        "manag_by": ("tombstoned", "", [], 0, ""),
        "order": ("accepted", "Stored since.", [], 1, ""),
    }
    assert writes == [("entity_type/customer", _REJECTED[0]["code_refs"], [f"code-{READ}"])]


async def test_keep_source_keeps_each_term_s_recorded_source(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _apply(_doc({"name": "customer"}), source=SOURCE, commit="3f2a1c9")
    clock[0] += timedelta(seconds=5)
    out = await _apply(
        _doc({"name": "customer", "description": "edited"}, {"name": "invoice"}),
        keep_source=True,
    )
    assert out.applied.written == 2
    stored = _stored(table)
    assert (stored["customer"]["source"], stored["invoice"]["source"]) == (
        f"file:{SOURCE}@3f2a1c9",
        "",
    )
    audited = [json.loads(r["subject"]) for r in table.ch.inserted("audit_log")][-2:]
    assert {s["source_class"] for s in audited} == {""}
    with pytest.raises(ValidationError) as refused:
        await _apply(_doc({"name": "customer"}), keep_source=True, source=SOURCE)
    assert refused.value.extra["field"] == "keep_source"


async def test_a_commit_sent_without_a_source_leaves_each_row_s_source_file(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """A commit names a version of a labelled file: alone, the rows say `file:`, the audit
    keeps the commit, and no version is recorded."""
    await _apply(_doc({"name": "customer"}), commit="3f2a1c9")
    assert _stored(table)["customer"]["source"] == "file:"
    [audited] = [json.loads(r["subject"]) for r in table.ch.inserted("audit_log")]
    assert (audited["source_class"], audited["commit"]) == ("file", "3f2a1c9")
    assert _files(table) == []


async def test_an_apply_reads_no_fact_counts_and_its_plan_reads_them_once(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The counts are the plan's to show: an apply that read them after the claim would
    count facts it did not see, and note their failure under the plan op's name."""
    asked: list[list[str]] = []

    async def counts(*_: Any, forms: list[str], **__: Any) -> dict[str, int]:
        asked.append(forms)
        return {f: 3 for f in forms}

    monkeypatch.setattr(opa.namespace_tune, "relation_form_counts", counts)
    await _apply(_doc({"kind": "relation_verb", "name": "opens"}))
    assert asked == []
    clock[0] += timedelta(seconds=5)
    document = _doc({"kind": "relation_verb", "name": "opens", "aliases": ["launches"]})
    [planned] = (await _plan(document)).rows
    assert len(asked) == 1 and "3 stored facts" in planned.consequence
    [applied] = (await _apply(document)).rows
    assert len(asked) == 1 and "stored facts" not in applied.consequence


async def test_a_tracker_namespace_refuses_every_term_but_relations(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def tracker(_org: str, **_: Any) -> dict[str, str]:
        return {"eng": "tracker"}

    monkeypatch.setattr(namespace_kinds, "kind_map", tracker)
    document = _doc({"name": "customer"}, {"kind": "relation_verb", "name": "opens"})
    plan = {r.name: r for r in (await _plan(document)).rows}
    refusal = plan["customer"].refusal
    assert plan["customer"].action == "refused" and refusal is not None
    assert (refusal.reason, refusal.field) == ("kind_not_used", "kind")
    assert refusal.text.startswith("Not applied: eng is a tracker namespace")
    assert plan["opens"].action == "add"
    out = await _apply(document, on_refusal="skip")
    assert [t.name for t in out.applied.skipped] == ["customer"]
    assert list(_stored(table)) == ["opens"]


async def test_an_own_term_s_memory_facts_use_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    document = _doc({"kind": "relation_verb", "name": "opens", "memory_facts": True})
    [row] = (await _plan(document)).rows
    assert row.action == "refused" and row.refusal is not None
    assert (row.refusal.reason, row.refusal.field) == ("memory_facts_seed_only", "memory_facts")
    with pytest.raises(ValidationError) as refused:
        await _apply(document)
    assert refused.value.extra["reason"] == "plan_refused"
    assert table.ch.inserted("namespace_ontology") == []


async def test_a_term_past_the_entries_limit_is_refused_and_nothing_is_written(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "namespace_ontology_entries_max", 2)
    document = _doc({"name": "account"}, {"name": "customer"}, {"name": "invoice"})
    plan = {r.name: r for r in (await _plan(document)).rows}
    refusal = plan["invoice"].refusal
    assert [plan[n].action for n in ("account", "customer")] == ["add", "add"]
    assert plan["invoice"].action == "refused" and refusal is not None
    assert refusal.reason == "ontology_entries_max"
    # eng holds none of them yet: the rows before it reach the limit, named without the
    # setting, since a client shows a row's refusal as it is
    assert refusal.text == (
        "Not applied: eng would hold more than 2 live terms, the limit; retire terms first, or "
        "ask an operator to raise the limit."
    )
    with pytest.raises(ValidationError) as refused:
        await _apply(document)
    assert refused.value.extra["reason"] == "plan_refused"
    assert [r["name"] for r in refused.value.extra["rows"]] == ["invoice"]
    assert table.ch.inserted("namespace_ontology") == []


async def test_a_stored_ref_removed_before_the_claim_is_resolved_under_it(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref = "acme/billing:models/customer.py#Customer"
    await _register(kind="entity_type", name="customer", code_refs=[ref])
    lease = opa.ontology_lease.scope_lease

    @asynccontextmanager
    async def raced(org: str, namespace: str, *, apply: bool = False) -> AsyncIterator[None]:
        if apply:  # a register drops the ref after the apply read it as stored
            clock[0] += timedelta(seconds=5)
            await _register(kind="entity_type", name="customer", code_refs=[])
        async with lease(org, namespace, apply=apply):
            yield

    monkeypatch.setattr(opa.ontology_lease, "scope_lease", raced)
    refs.resolved.clear()
    out = await _apply(_doc({"name": "customer"}, {"name": "invoice", "code_refs": [ref]}))
    assert out.applied.written == 1
    assert _stored(table)["invoice"]["code_refs"] == [f"{READ}:models/customer.py#Customer"]
    assert [texts for texts, _ in refs.resolved] == [[ref]]


async def test_an_apply_reads_the_ref_rows_only_of_terms_whose_refs_or_liveness_moved(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    ref_rows: RefRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an apply reads the live ref rows of every written term that holds refs:
    one that rewrites only descriptions would make a read per term, after the claim, for
    rows that cannot change."""
    ref = "acme/billing:models/customer.py#Customer"
    await _apply(
        _doc({"name": "customer", "code_refs": [ref]}, {"name": "invoice", "code_refs": [ref]})
    )
    read: list[str] = []
    live_rows = onto.live_rows

    async def counted(org: str, ns: str, entry: dict[str, Any] | None) -> Any:
        read.append(str((entry or {}).get("name")))
        return await live_rows(org, ns, entry)

    monkeypatch.setattr(onto, "live_rows", counted)
    ref_rows.writes.clear()
    edits = (
        ({"code_refs": [ref], "description": "new"}, {"code_refs": [ref], "description": "new"}),
        ({"code_refs": [ref], "description": "new"}, {"code_refs": [], "description": "new"}),
        ({"code_refs": [ref], "description": "new", "status": "retired"}, {"description": "new"}),
    )
    for customer, invoice in edits:
        clock[0] += timedelta(seconds=5)
        out = await _apply(_doc({"name": "customer", **customer}, {"name": "invoice", **invoice}))
        assert out.applied.written >= 1
    # the description edit reads none, the dropped refs and the retire one each
    assert read == ["invoice", "customer"]
    assert [entry for entry, _, _ in ref_rows.writes] == [
        "entity_type/invoice",
        "entity_type/customer",
    ]


async def test_a_plan_whose_file_versions_were_not_read_says_so(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise ConnectionError("down")

    monkeypatch.setattr(files_store, "files", unread)
    degradations.begin()
    out = await _plan(_doc({"name": "customer"}), source=SOURCE)
    assert out.last_applied is None and out.totals == {"add": 1}
    assert degradations.current() == ["namespace.plan_ontology: files_unread (ConnectionError)"]


async def test_a_plan_answers_how_many_types_extraction_offers_per_input(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a plan answers another offer size than extraction's."""
    await _register(kind="entity_type", name="service")
    out = await _plan(_doc({"name": "customer"}))
    assert out.offered_per_input == ontology_offer.OFFERED_ONTOLOGY_NAMES
    assert out.types_accepted == 1


async def test_a_file_of_retired_subtypes_applies_to_an_empty_namespace(
    table: Ontology, fleet: list[int], clock: list[datetime], ms_clock: list[datetime]
) -> None:
    """Fails when an apply checks a retired type's parent type before the row that adds
    it, or refuses a parent type that is retired too: the export of a namespace holding a
    retired subtype, or a subtree retired with its subtypes, would not apply elsewhere. A
    parent type no row names is still refused."""
    document = _doc(
        {"name": "service"},
        {"name": "microservice", "parent_type": "service", "status": "retired"},
        {"name": "legacy", "status": "retired"},
        {"name": "daemon", "parent_type": "legacy", "status": "retired"},
    )
    out = await _apply(document)
    assert (out.applied.written, out.totals) == (4, {"add": 4})
    stored = {name: (r["status"], r["parent_type"]) for name, r in _stored(table).items()}
    assert stored == {
        "daemon": ("tombstoned", "legacy"),
        "legacy": ("tombstoned", ""),
        "microservice": ("tombstoned", "service"),
        "service": ("accepted", ""),
    }
    orphan = _doc({"name": "worker", "parent_type": "missing", "status": "retired"})
    row = {r.name: r for r in (await _plan(orphan)).rows}["worker"]
    assert row.action == "refused" and row.refusal is not None
    assert (row.refusal.reason, row.refusal.field) == ("parent_type_unknown", "parent_type")


async def test_an_apply_retires_a_type_under_the_parent_type_that_takes_its_alias(
    table: Ontology, fleet: list[int], clock: list[datetime], ms_clock: list[datetime]
) -> None:
    """Fails when a retire under a parent type the apply adds waits for that add while the
    add takes a name the retire frees: `service` is refused `alias_taken`, and `svc`
    `parent_type_unknown`. Such a file is the export of a namespace that renamed `svc`,
    applied to one that still holds it."""
    await _register(kind="entity_type", name="svc")
    document = _doc(
        {"name": "svc", "parent_type": "service", "status": "retired"},
        {"name": "service", "aliases": ["svc"]},
        {"name": "legacy_worker", "parent_type": "service", "status": "retired"},
    )
    out = await _apply(document)
    assert (out.applied.written, out.totals) == (3, {"add": 2, "change": 1})
    stored = {name: (r["status"], r["parent_type"]) for name, r in _stored(table).items()}
    assert stored == {
        "legacy_worker": ("tombstoned", "service"),
        "service": ("accepted", ""),
        "svc": ("tombstoned", "service"),
    }


async def test_a_skipped_add_leaves_the_retire_under_it_written(
    table: Ontology, fleet: list[int], clock: list[datetime], ms_clock: list[datetime]
) -> None:
    """Fails when the retire of `svc` under `service` is refused, or held back, once a check
    refuses the add of `service` after it: the retire is checked first, so `skip` keeps it,
    and the restore that makes `svc` live refuses the missing parent type."""
    await _register(kind="entity_type", name="svc")
    await _register(kind="entity_type", name="team", aliases=["crew"])
    document = _doc(
        {"name": "svc", "parent_type": "service", "status": "retired"},
        {"name": "service", "aliases": ["svc", "crew"]},
    )
    out = await _apply(document, on_refusal="skip")
    assert [t.name for t in out.applied.skipped] == ["service"]
    stored = _stored(table)
    assert "service" not in stored
    assert (stored["svc"]["status"], stored["svc"]["parent_type"]) == ("tombstoned", "service")
    clock[0] += timedelta(seconds=5)
    with pytest.raises(ValidationError) as restore:
        await _register(kind="entity_type", name="svc", parent_type="service", status="accepted")
    assert restore.value.extra == {"reason": "parent_type_unknown", "field": "parent_type"}


async def test_an_apply_retires_every_type_before_the_parent_types_it_adds(
    table: Ontology, fleet: list[int], clock: list[datetime], ms_clock: list[datetime]
) -> None:
    """Fails when the retire of `old`, which sorts first and names the added `service`,
    brings `service` in before the retire of `svc` frees the alias `service` takes."""
    await _register(kind="entity_type", name="old")
    await _register(kind="entity_type", name="svc")
    document = _doc(
        {"name": "old", "parent_type": "service", "status": "retired"},
        {"name": "svc", "parent_type": "legacy", "status": "retired"},
        {"name": "legacy"},
        {"name": "service", "aliases": ["svc"]},
    )
    out = await _apply(document)
    assert (out.applied.written, out.totals) == (4, {"add": 2, "change": 2})
    stored = {name: (r["status"], r["parent_type"]) for name, r in _stored(table).items()}
    assert stored == {
        "legacy": ("accepted", ""),
        "old": ("tombstoned", "service"),
        "service": ("accepted", ""),
        "svc": ("tombstoned", "legacy"),
    }


async def test_an_apply_hides_a_seed_relation_with_no_row_before_a_term_takes_its_words(
    table: Ontology, fleet: list[int], clock: list[datetime], ms_clock: list[datetime]
) -> None:
    """Fails when an apply checks a term that takes a seed relation's name or alias before
    the hide that frees them, for a seed relation the namespace stores no row of: the
    attribute `references` is refused `name_taken`, and the entity type `link`
    `alias_taken` by `related_to`, as both kinds sort before relation verbs."""
    document = _doc(
        {"kind": "relation_verb", "name": "references", "hide": "seed"},
        {"kind": "attribute", "name": "references"},
        {"name": "link", "aliases": ["related_to"]},
    )
    out = await _apply(document)
    assert (out.applied.written, out.totals) == (3, {"add": 3})
    stored = {(r["kind"], r["name"]): (r["status"], r["aliases"]) for r in table.final()}
    assert stored == {
        ("attribute", "references"): ("accepted", []),
        ("entity_type", "link"): ("accepted", ["related_to"]),
        ("relation_verb", "references"): ("tombstoned_follows", []),
    }


def _no_ref_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read a ref or the namespace's rows would cost fails the test."""

    async def read(*_: Any, **__: Any) -> Any:
        raise AssertionError("read before the document was checked")

    for name in ("resolve_refs", "resolve_ref", "ref_defaults"):
        monkeypatch.setattr(opa.code_refs, name, read)
    monkeypatch.setattr(opa.store, "read_entries", read)


async def test_a_term_listing_more_refs_than_a_register_takes_is_refused_before_any_read(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the plan resolves a term's refs, or reads the namespace's rows, before it
    refuses a term that lists more than a register takes: each ref costs index reads."""
    _no_ref_read(monkeypatch)
    many = [f"acme/billing:models/m{i}.py" for i in range(9)]
    document = _doc({"name": "customer"}, {"name": "invoice", "code_refs": many})
    with pytest.raises(ValidationError) as refused:
        await _plan(document)
    assert (refused.value.extra["reason"], refused.value.extra["document"]) == (
        "document_invalid",
        "file",
    )
    assert refused.value.message == (
        "Not applied: term 2: code_refs lists 9 refs; a term holds at most 8"
    )
    with pytest.raises(ValidationError) as in_base:
        await _plan(_doc({"name": "invoice"}), base=document)
    assert in_base.value.extra["document"] == "base"


class _Resolver:
    """`code_refs.resolve_ref` over a fake index that holds every path but `gone.py` and
    `missing.py`, with acme/billing the namespace's one repository, which a ref that names
    none resolves in; each text asked is recorded, and each read of the default
    repositories."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[str] = []
        self.defaults = 0
        monkeypatch.setattr(opa.code_refs, "resolve_ref", self._one)
        monkeypatch.setattr(opa.code_refs, "ref_defaults", self._defaults)

    async def _defaults(self, *_: Any) -> list[Any]:
        self.defaults += 1
        return [Repository(READ, "acme/billing", f"code-{READ}")]

    async def _one(self, _org: str, text: str, _defaults: Any) -> Any:
        self.asked.append(text)
        repo, _, path = text.rpartition(":")
        if path in ("gone.py", "missing.py"):
            raise ValidationError(
                f"Not registered: code ref 1 {text}: {path} is not in {repo}.",
                reason="ref_path_missing",
                path=path,
            )
        return SimpleNamespace(stored=f"{READ}:{path}", repo_id=READ)


async def test_a_ref_many_terms_list_is_resolved_once_and_refuses_each_of_them(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a text is resolved once per term that lists it, when the default
    repositories are read per ref, or when a term is refused at another term's first
    failing ref rather than its own."""
    resolver = _Resolver(monkeypatch)
    a, gone, missing = (f"acme/billing:{p}" for p in ("a.py", "gone.py", "missing.py"))
    document = _doc(
        {"name": "customer", "code_refs": [a, gone]},
        {"name": "invoice", "code_refs": [gone]},
        {"name": "account", "code_refs": [missing, gone]},
        {"name": "order", "code_refs": [a]},
    )
    rows = {r.name: r for r in (await _plan(document)).rows}
    assert sorted(resolver.asked) == sorted([a, gone, missing])
    assert resolver.defaults == 1
    said = {n: r.refusal.text for n, r in rows.items() if r.action == "refused" and r.refusal}
    assert said == {
        "customer": f"Not applied: code ref 1 {gone}: gone.py is not in acme/billing.",
        "invoice": f"Not applied: code ref 1 {gone}: gone.py is not in acme/billing.",
        "account": f"Not applied: code ref 1 {missing}: missing.py is not in acme/billing.",
    }
    assert {r.refusal.reason for r in rows.values() if r.refusal} == {"ref_path_missing"}
    assert rows["order"].action == "add"


async def test_a_ref_the_base_writes_in_another_form_is_removed_or_replaced_by_the_file(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    ref_rows: RefRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a ref the base writes otherwise than the stored display form, such as a
    path in the namespace's repository, stays text: the merge can then never remove the
    stored ref, so a ref the file dropped is kept and one it replaced is added to. Fails
    too when the base's refs are read in the index, where a ref whose code is gone, the
    usual reason to drop it, would stay text the same way."""
    resolver = _Resolver(monkeypatch)
    stored = ["acme/billing:billing.py#Invoice", "acme/billing:gone.py"]
    await _register(kind="entity_type", name="invoice", code_refs=stored)
    base = _doc({"name": "invoice", "code_refs": ["billing.py#Invoice", "gone.py"]})
    [dropped] = (await _plan(_doc({"name": "invoice"}), base=base)).rows
    # the result leaves out an empty list, as a term leaves out a field at its default
    assert dropped.action == "change"
    assert [(f.field, f.base, f.result) for f in dropped.fields] == [("code_refs", stored, None)]
    replaced = _doc({"name": "invoice", "code_refs": ["billing.py#Bill"]})
    [row] = (await _plan(replaced, base=base)).rows
    assert [(f.field, f.result) for f in row.fields] == [("code_refs", ["billing.py#Bill"])]
    assert resolver.asked == ["billing.py#Bill"]
    assert (await _apply(replaced, base=base)).applied.written == 1
    assert _stored(table)["invoice"]["code_refs"] == [f"{READ}:billing.py#Bill"]


async def test_a_base_ref_in_no_repository_the_caller_reads_stays_text_and_is_read_once(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a base's ref in a repository the caller cannot read, or one that does
    not parse, refuses the file, or when a base's ref is looked up again when the plan runs
    over the rows its read took."""
    _Resolver(monkeypatch)
    looked: list[list[str]] = []
    stored_forms = code_refs.stored_forms

    async def counted(org: str, texts: list[str], defaults: Any) -> dict[str, str]:
        looked.append(list(texts))
        return await stored_forms(org, texts, defaults)

    gated: list[str] = []

    async def readable(_org: str, repo: str) -> Repository | None:
        """acme/secret is configured, in a repository the caller cannot read."""
        gated.append(repo)
        return None

    monkeypatch.setattr(code_refs, "stored_forms", counted)
    monkeypatch.setattr(code_refs, "readable_kept_repository", readable)
    await _register(kind="entity_type", name="invoice", code_refs=["acme/billing:billing.py"])
    texts = ["billing.py", "acme/secret:x.py", "a.py#X#Y"]
    base = _doc({"name": "invoice", "code_refs": texts})
    [row] = (await _plan(_doc({"name": "invoice", "code_refs": ["billing.py"]}), base=base)).rows
    assert row.action == "same"
    assert looked == [texts]
    assert gated == ["acme/secret"]


async def test_a_stored_ref_the_file_writes_in_another_form_is_not_read_in_the_index(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a file's ref that names a stored ref otherwise than in its display form,
    here as a path in the namespace's repository, is resolved in the index: once its code
    moved, the term would be refused where a register keeps the stored ref."""
    resolver = _Resolver(monkeypatch)
    await _register(kind="entity_type", name="invoice", code_refs=["acme/billing:gone.py"])
    [row] = (await _plan(_doc({"name": "invoice", "code_refs": ["gone.py"]}))).rows
    assert row.action == "same"
    edited = _doc({"name": "invoice", "description": "Billed work.", "code_refs": ["gone.py"]})
    assert (await _apply(edited)).applied.written == 1
    assert _stored(table)["invoice"]["code_refs"] == [f"{READ}:gone.py"]
    assert resolver.asked == []


async def test_more_terms_naming_new_refs_than_a_namespace_holds_are_refused_before_a_read(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a file Loom could not hold whole has its refs resolved, when a ref the
    namespace already stores counts toward the bound, in its display form or another, or
    when a base's refs, which read no index, count toward it."""
    stored = ["acme/billing:models/customer.py", "acme/billing:models/account.py"]
    for name, ref in zip(("customer", "account"), stored, strict=True):
        await _register(kind="entity_type", name=name, code_refs=[ref])
    monkeypatch.setattr(settings, "namespace_ontology_entries_max", 2)
    resolver = _Resolver(monkeypatch)
    terms = [
        {"name": "customer", "code_refs": [stored[0]]},
        {"name": "account", "code_refs": ["models/account.py"]},
    ]
    terms += [{"name": n, "code_refs": [f"acme/billing:{n}.py"]} for n in ("invoice", "order")]
    await _plan(_doc(*terms))
    assert sorted(resolver.asked) == ["acme/billing:invoice.py", "acme/billing:order.py"]
    resolver.asked.clear()
    refund = {"name": "refund", "code_refs": ["acme/billing:refund.py"]}
    with pytest.raises(ValidationError) as refused:
        await _plan(_doc(*terms, refund))
    extra = refused.value.extra
    assert (extra["reason"], extra["field"]) == ("ontology_entries_max", "code_refs")
    assert (extra["count"], extra["limit"]) == (3, 2)
    assert refused.value.message == (
        "Not applied: 3 terms of the file name code refs eng does not store, past the 2 terms "
        "a namespace holds; apply the file in parts."
    )
    assert resolver.asked == []
    # a base's refs are only compared: however many terms name them, none is resolved
    await _plan(_doc(*terms), base=_doc(*terms, refund))
    assert sorted(resolver.asked) == ["acme/billing:invoice.py", "acme/billing:order.py"]


async def test_an_apply_counts_the_term_rows_it_stored(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[int] = []
    monkeypatch.setattr(opa.metrics, "record_ontology_apply_terms_written", counted.append)
    document = _doc({"name": "customer"}, {"name": "invoice"})
    await _apply(document)
    clock[0] += timedelta(seconds=5)
    assert (await _apply(document)).applied.written == 0
    assert counted == [2]


async def test_a_ref_read_that_fails_stops_the_other_workers(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the workers go on resolving a failed plan's refs after it answered."""
    asked: list[str] = []

    async def one(_org: str, text: str, _defaults: Any) -> Any:
        asked.append(text)
        await asyncio.sleep(0)
        if text.endswith("/m0.py"):
            raise ConnectionError("index down")
        return SimpleNamespace(stored=f"{READ}:{text}", repo_id=READ)

    monkeypatch.setattr(opa.code_refs, "resolve_ref", one)
    terms = [{"name": f"t{i}", "code_refs": [f"acme/billing:models/m{i}.py"]} for i in range(40)]
    with pytest.raises(ConnectionError):
        await _plan(_doc(*terms))
    for _ in range(len(terms)):  # turns enough for workers left running to ask every ref
        await asyncio.sleep(0)
    assert len(asked) < len(terms) // 2


# An entity kind whose records a live source's operation reads by their key.
ENTITY: dict[str, Any] = {
    "key_pattern": "[a-z][a-z0-9-]{1,62}",
    "names": ["title"],
    "live": {"registration": "billing", "operation": "invoice", "key_param": "key"},
}
# The claim every write of the namespace's live sources holds.
LIVE_CLAIM = "live.sources/acme/eng"
AUDIENCE = (
    "entity kind invoice: operation invoice has an audience; every reader of the kind's "
    "records is handed its live binding"
)


def _binding_problems(monkeypatch: pytest.MonkeyPatch, said: list[str | None]) -> list[str]:
    """`catalogues.binding_problem` answering `said[0]`; the kinds it was asked about."""
    asked: list[str] = []

    async def binding_problem(org: str, ns: str, kind: str, binding: LiveBinding) -> str | None:
        asked.append(kind)
        return said[0]

    monkeypatch.setattr(catalogues, "binding_problem", binding_problem)
    return asked


async def test_a_live_binding_an_apply_sets_is_checked_under_the_live_sources_claim(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    ms_clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an apply stores a live binding a register refuses, or checks it outside
    the claim `live.source.approve` checks the bindings to its operations under."""
    claims = memory_claims(monkeypatch)
    held: list[bool] = []
    asked = _binding_problems(monkeypatch, [AUDIENCE])
    claimed = catalogues.binding_problem

    async def under_claim(org: str, ns: str, kind: str, binding: LiveBinding) -> str | None:
        held.append(LIVE_CLAIM in claims.held)
        return await claimed(org, ns, kind, binding)

    monkeypatch.setattr(catalogues, "binding_problem", under_claim)
    document = _doc({"name": "invoice", "entity": ENTITY}, {"name": "customer"})
    with pytest.raises(ValidationError) as refused:
        await _apply(document)
    [row] = refused.value.extra["rows"]
    assert (row["name"], row["action"]) == ("invoice", "refused")
    assert row["refusal"] == {
        "reason": "live_binding_invalid",
        "field": "entity.live",
        "text": f"Not applied: {AUDIENCE}",
    }
    assert table.ch.inserted("namespace_ontology") == []
    assert asked == ["invoice"] and held == [True] and not claims.held
    assert ENTITY_CATALOG_MIGRATION in fleet
    out = await _apply(document, on_refusal="skip")
    assert [t.name for t in out.applied.skipped] == ["invoice"]
    assert list(_stored(table)) == ["customer"] and not claims.held


async def test_an_apply_that_sets_a_live_binding_waits_for_the_fleet(
    table: Ontology, clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an apply stores a binding while an older build would rewrite the kind
    without it."""

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration != ENTITY_CATALOG_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    asked = _binding_problems(monkeypatch, [None])
    with pytest.raises(OverloadedError) as waiting:
        await _apply(_doc({"name": "invoice", "entity": ENTITY}))
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    assert table.ch.inserted("namespace_ontology") == [] and asked == []
    # a kind with no binding does not wait
    assert (await _apply(_doc({"name": "customer"}))).applied.written == 1


async def test_a_stored_binding_an_apply_keeps_is_not_checked_again(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    ms_clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an apply that leaves a kind's stored binding as it is checks it again, so
    one gone stale since refuses every apply of the file, or waits on the live sources
    claim."""
    claims = memory_claims(monkeypatch)
    said: list[str | None] = [None]
    asked = _binding_problems(monkeypatch, said)
    await _apply(_doc({"name": "invoice", "entity": ENTITY}))
    assert asked == ["invoice"]
    said[0] = "entity kind invoice: live binding names registration billing, which is gone"
    del fleet[:], asked[:], claims.taken[:]
    clock[0] = T0.replace(minute=1)
    out = await _apply(_doc({"name": "invoice", "description": "A bill.", "entity": ENTITY}))
    assert (out.applied.written, out.totals) == (1, {"change": 1})
    assert json.loads(_stored(table)["invoice"]["entity_spec"])["live"] == ENTITY["live"]
    assert asked == [] and LIVE_CLAIM not in claims.taken
    assert ENTITY_CATALOG_MIGRATION not in fleet


async def test_a_plan_checks_a_live_binding_for_a_namespace_admin_alone(
    table: Ontology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a plan tells a caller who cannot administer the namespace, or an audience
    an admin plans for, about an operation an audience may hide from them, or does not show
    an admin the binding an apply refuses; or when a plan takes the live sources claim."""
    claims = memory_claims(monkeypatch)
    admin = [True]

    async def row_in_scope(org: str, ns: str, role: Role, **_: Any) -> bool:
        assert (org, ns, role) == ("acme", "eng", Role.ADMIN)
        return admin[0]

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    asked = _binding_problems(monkeypatch, [AUDIENCE])
    document = _doc({"name": "invoice", "entity": ENTITY})
    [row] = (await _plan(document)).rows
    assert row.action == "refused" and row.refusal is not None
    assert (row.refusal.reason, row.refusal.field) == ("live_binding_invalid", "entity.live")
    admin[0] = False
    [row] = (await _plan(document)).rows
    assert (row.action, row.refusal) == ("add", None)
    # an audience reads as a viewer at most, so an admin's plan for one leaves it out too
    admin[0] = True
    group = reach.Audience("group", name="support", sent="group:support")
    with reach.bound(reach.Reach(org="acme", audience=group)):
        [row] = (await _plan(document)).rows
    assert (row.action, row.refusal) == ("add", None)
    assert asked == ["invoice"] and LIVE_CLAIM not in claims.taken
    assert ENTITY_CATALOG_MIGRATION not in fleet


async def test_a_merge_past_the_code_refs_bound_names_hidden_refs_only_when_some_are(
    table: Ontology, fleet: list[int], clock: list[datetime], refs: Refs
) -> None:
    """Fails when a term the three-way merge takes past the code refs a register takes is
    said to hold refs in repositories the caller cannot read when it holds none."""
    texts = [f"acme/billing:models/m{i}.py" for i in range(9)]
    await _register(kind="entity_type", name="customer", code_refs=texts[:7])
    base = _doc({"name": "customer", "code_refs": texts[:4]})
    # Loom added three refs since the base, the file two others: nine in all
    document = _doc({"name": "customer", "code_refs": [*texts[:4], *texts[7:]]})
    [row] = (await _plan(document, base=base)).rows
    assert row.action == "refused" and row.refusal is not None
    assert (row.refusal.reason, row.refusal.text) == (
        "code_refs_max",
        "Not applied: customer would hold 9 code refs; the limit is 8.",
    )
    # a ref the caller cannot read is kept by the write, and named
    refs.readable.add(HIDDEN)
    await _register(kind="entity_type", name="order", code_refs=["acme/secret:a.py", *texts[:7]])
    refs.readable.discard(HIDDEN)
    rows = (await _plan(_doc({"name": "order", "code_refs": texts[:8]}))).rows
    [row] = [r for r in rows if r.name == "order"]
    assert row.refusal is not None and row.refusal.text == (
        "Not applied: order would hold 9 code refs, 1 of them in repositories you cannot "
        "read; the limit is 8."
    )


async def test_an_apply_that_leaves_a_term_out_records_no_version_and_the_next_plan_plans_it(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    ms_clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an apply that skipped a refused change, or applied `only` some terms,
    records its commit: the next three-way plan, whose base is the file at the commit
    recorded, would read the change left out as applied and plan it `same`."""
    said: list[str | None] = [None]
    _binding_problems(monkeypatch, said)
    first = _doc({"name": "customer"}, {"name": "invoice"})
    assert (await _apply(first, source=SOURCE, commit="aaaaaaa")).applied.recorded
    clock[0] = ms_clock[0] = T0.replace(minute=1)
    said[0] = AUDIENCE
    second = _doc(
        {"name": "customer", "description": "A buyer."}, {"name": "invoice", "entity": ENTITY}
    )
    out = await _apply(second, source=SOURCE, commit="bbbbbbb", on_refusal="skip")
    assert [t.name for t in out.applied.skipped] == ["invoice"]
    assert (out.applied.written, out.applied.recorded) == (1, False)
    only = [{"kind": "entity_type", "name": "customer"}]
    out = await _apply(second, source=SOURCE, commit="bbbbbbb", only=only)
    assert (out.applied.written, out.applied.recorded) == (0, False)
    listed = await files_store.files("acme", "eng", source=SOURCE)
    assert [f["commit_sha"] for f in listed] == ["aaaaaaa"]
    # the next run takes the version recorded before as its base, and still plans the change
    said[0] = None
    planned = await _plan(second, base=first, source=SOURCE)
    assert {r.name: r.action for r in planned.rows} == {"customer": "same", "invoice": "change"}
    assert planned.last_applied is not None and planned.last_applied.commit == "aaaaaaa"


async def test_the_facets_a_rule_projects_are_read_once_per_plan_before_the_claim(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the facet fields are read for each row that projects one, or under the
    scope's claim for a rule the file states, which holds every other register of the
    namespace behind the apply; and when a projecting rule a merge keeps from Loom, which
    the file does not state, is checked against no fields."""
    claims = memory_claims(monkeypatch)
    held: list[bool] = []

    async def declared(org: str, namespaces: list[str]) -> dict[str, Any]:
        held.append(ontology_lease.lease_name(org, namespaces[0]) in claims.held)
        return {"team": object()}

    monkeypatch.setattr(facet_reads, "declared", declared)
    path = {"path": [{"relation": "fixes", "direction": "out"}]}
    projecting = {"kind": "relation_verb", "derived": {**path, "project": "team"}}
    out = await _apply(_doc({**projecting, "name": "affects"}, {**projecting, "name": "reaches"}))
    assert (out.applied.written, held) == (2, [False])
    # Loom projects a facet the base and the file do not, and the file edits the rule
    held.clear()
    plain = {"kind": "relation_verb", "name": "affects", "derived": {**path, "project": ""}}
    edited = _doc({**plain, "description": "Issues a change reaches."})
    [row] = [r for r in (await _plan(edited, base=_doc(plain))).rows if r.name == "affects"]
    assert (row.action, held) == ("change", [False])


async def test_an_export_at_the_document_bound_applies_back_and_one_past_it_in_parts(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an export at the document bound does not apply back, or when the refusal
    of one past it does not say how to apply it. The bound is lowered to the export's size,
    where the export plans every term `same`; a byte lower it is refused, and its parts,
    each a run of its terms under the file's head, apply back, each planning its own terms
    `same` and leaving the others untouched."""
    names = ("customer", "invoice", "order", "refund")
    for name in names:
        await _register(kind="entity_type", name=name, description=f"A {name} of the shop.")
    exported = await ontology_files.handle_namespace_export_ontology(
        NamespaceExportOntologyInput(org="acme", namespace="eng")
    )
    text = exported.document
    monkeypatch.setattr(ontology_doc, "MAX_BYTES", len(text.encode()))
    planned = await _plan(text, format="yaml")
    assert {r.name: r.action for r in planned.rows} == dict.fromkeys(names, "same")
    assert (await _apply(text, format="yaml")).applied.written == 0
    bound = len(text.encode()) - 1
    monkeypatch.setattr(ontology_doc, "MAX_BYTES", bound)
    with pytest.raises(ValidationError) as caught:
        await _apply(text, format="yaml")
    extra = caught.value.extra
    assert (extra["reason"], extra["size"], extra["limit"]) == (
        "document_too_large",
        bound + 1,
        bound,
    )
    assert "; split it into parts of at most " in caught.value.message
    head, *terms = re.split(r"(?m)^(?=  - kind: )", text)
    assert len(terms) == len(names)
    for held, run in ((names[:2], terms[:2]), (names[2:], terms[2:])):
        part = head + "".join(run)
        planned = await _plan(part, format="yaml")
        actions = {r.name: r.action for r in planned.rows}
        assert actions == {n: "same" if n in held else "untouched" for n in names}
        assert (await _apply(part, format="yaml")).applied.written == 0


def _cut(terms: list[dict[str, Any]], *names: str) -> str:
    """A part: the document of the terms of `terms` named `names`."""
    return _doc(*(t for t in terms if t["name"] in names))


async def test_a_part_s_base_cut_from_the_earlier_whole_version_follows_a_moved_term(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a term that moved to another part between two versions is retired by the
    part it left or conflicts in the part it joined, under the documented base: the
    earlier version, all its parts, cut to the terms the part holds now, and in one part
    also the earlier terms no part holds now, which that part alone retires."""
    v1 = [{"name": n, "description": f"A {n} of the shop."} for n in ("customer", "invoice")]
    v1 += [{"name": n, "description": f"A {n} of the shop."} for n in ("order", "refund")]
    for part in (_cut(v1, "customer", "invoice"), _cut(v1, "order", "refund")):
        assert (await _apply(part)).applied.written == 2
    # an edit made in Loom since, which only Loom changed
    said = {"description": "A invoice of the shop.", "usage_notes": "Billed monthly."}
    await _register(kind="entity_type", name="invoice", **said)
    # v2: customer grew, so invoice moved to the second part with a new description, and
    # refund left the file
    v2 = [
        {"name": "customer", "description": "A paying account, with its plan and its seats."},
        {"name": "invoice", "description": "A bill sent to a customer."},
        {"name": "order", "description": "A order of the shop."},
    ]
    first, second = _cut(v2, "customer"), _cut(v2, "invoice", "order")
    # each part's earlier part as its base retires invoice from the first part, and plans
    # it both_added in the second
    naive = await _plan(first, base=_cut(v1, "customer", "invoice"), prune=True)
    assert {r.name: r.action for r in naive.rows}["invoice"] == "retire"
    naive = await _plan(second, base=_cut(v1, "order", "refund"))
    [row] = [r for r in naive.rows if r.name == "invoice"]
    assert (row.action, row.cause) == ("conflict", "both_added")
    # the documented bases: v1 cut to each part's terms, refund in the first alone
    out = await _apply(first, base=_cut(v1, "customer", "refund"), prune=True)
    assert out.totals == {"change": 1, "retire": 1, "untouched": 2}
    out = await _apply(second, base=_cut(v1, "invoice", "order"), prune=True)
    assert out.totals == {"change": 1, "same": 1, "untouched": 2}
    stored = _stored(table)
    assert stored["invoice"]["description"] == "A bill sent to a customer."
    assert stored["invoice"]["usage_notes"] == "Billed monthly."
    assert stored["customer"]["description"] == v2[0]["description"]
    assert (stored["refund"]["status"], stored["order"]["status"]) == ("tombstoned", "accepted")


async def _in_passes(parts: list[str]) -> list[list[str]]:
    """The terms each pass refuses, applying `parts` in turn with `on_refusal: skip` until
    a pass refuses no term."""
    refused_by_pass: list[list[str]] = []
    while not refused_by_pass or refused_by_pass[-1]:
        refused: list[str] = []
        for part in parts:
            out = await _apply(part, on_refusal="skip")
            refused += [t.name for t in out.applied.skipped]
        refused_by_pass.append(refused)
        assert len(refused_by_pass) <= len(parts)
    return refused_by_pass


async def test_parts_whose_writes_need_each_other_apply_in_passes_until_none_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a part whose term needs another part's write first is not refused alone,
    or when applying the parts in turn with `on_refusal: skip` until a pass refuses no term
    does not land a parent chain split over three parts, the child first."""
    chain = [
        {"name": "a_leaf", "parent_type": "b_mid"},
        {"name": "b_mid", "parent_type": "c_root"},
        {"name": "c_root"},
    ]
    assert await _in_passes([_doc(term) for term in chain]) == [["a_leaf", "b_mid"], ["a_leaf"], []]
    stored = _stored(table)
    assert {n: (r["status"], r["parent_type"]) for n, r in stored.items()} == {
        "a_leaf": ("accepted", "b_mid"),
        "b_mid": ("accepted", "c_root"),
        "c_root": ("accepted", ""),
    }


async def test_an_alias_moved_to_a_term_of_an_earlier_part_lands_in_the_second_pass(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when an alias the file moves from a term of the second part to a term of the
    first is not refused alone in the first pass, while the term that holds it in Loom
    still does, or does not land once the second part freed it."""
    await _apply(_doc({"name": "customer"}, {"name": "invoice", "aliases": ["bill"]}))
    parts = [_doc({"name": "customer", "aliases": ["bill"]}), _doc({"name": "invoice"})]
    [row] = [r for r in (await _plan(parts[0])).rows if r.name == "customer"]
    assert row.refusal is not None and row.refusal.reason == "alias_taken"
    assert await _in_passes(parts) == [["customer"], []]
    stored = _stored(table)
    assert (list(stored["customer"]["aliases"]), list(stored["invoice"]["aliases"])) == (
        ["bill"],
        [],
    )


def _seed_state(table: Ontology, name: str) -> tuple[Any, ...]:
    """A seed relation's stored row as a prune moves it: its status, its relation fields
    and its usage notes."""
    row = _stored(table)[name]
    return (row["status"], row["inverse"], list(row["aliases"]), row["usage_notes"])


async def test_a_prune_sent_again_with_its_base_leaves_a_followed_copy_as_it_left_it(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a prune applied again under the same base, as a pass of a file in parts
    or the rerun `files_unrecorded` asks for, steps a seed copy it already followed on to
    a follow without its usage notes: the second apply writes nothing, and the namespace
    holds what one apply left."""
    copy = {"kind": "relation_verb", "name": "references", "copy_of": "seed"}
    copy |= {"inverse": "cites", "usage_notes": "Only for citations."}
    base = _doc({"name": "customer"}, copy)
    assert (await _apply(base)).applied.written == 2
    dropped = _doc({"name": "customer"})
    first = await _apply(dropped, base=base, prune=True)
    assert (first.applied.written, first.totals["follow"]) == (1, 1)
    once = _seed_state(table, "references")
    assert once == ("follows", "", [], "Only for citations.")
    again = await _apply(dropped, base=base, prune=True)
    assert (again.applied.written, "follow" in again.totals) == (0, False)
    assert _seed_state(table, "references") == once


async def test_a_dropped_hide_applied_three_times_shows_once(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when each apply of a prune under the same base moves a dropped hide a step
    further: shown as a copy, then followed, then followed without its usage notes."""
    hide = {"kind": "relation_verb", "name": "blocks", "hide": "seed"}
    hide |= {"inverse": "held_up_by", "usage_notes": "Only for work items."}
    base = _doc({"name": "customer"}, hide)
    assert (await _apply(base)).applied.written == 2
    dropped = _doc({"name": "customer"})
    first = await _apply(dropped, base=base, prune=True)
    assert (first.applied.written, first.totals["show"]) == (1, 1)
    once = _seed_state(table, "blocks")
    # shown as a copy: a seed row that follows the seed with relation fields of its own
    assert once == ("follows", "held_up_by", [], "Only for work items.")
    for _ in range(2):
        again = await _apply(dropped, base=base, prune=True)
        assert again.applied.written == 0
        assert _seed_state(table, "blocks") == once


async def test_a_prune_with_no_base_retried_with_the_same_expect_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when an apply that prunes with no base, sent again with the plan's `expect` as
    the rerun `files_unrecorded` asks for, steps the seed copy it already followed a step
    further: the retry is refused 422 `changed_since_preview` and writes nothing, and a
    fresh plan steps the copy again."""
    copy = {"kind": "relation_verb", "name": "references", "copy_of": "seed"}
    copy |= {"inverse": "cites", "usage_notes": "Only for citations."}
    assert (await _apply(_doc({"name": "customer"}, copy))).applied.written == 2
    dropped = _doc({"name": "customer"})
    expect = [e.model_dump() for e in (await _plan(dropped, prune=True)).expect]
    first = await _apply(dropped, prune=True, expect=expect)
    assert (first.applied.written, first.totals["follow"]) == (1, 1)
    once = _seed_state(table, "references")
    with pytest.raises(ValidationError) as retried:
        await _apply(dropped, prune=True, expect=expect)
    assert retried.value.status_code == 422
    assert retried.value.extra["reason"] == "plan_refused"
    rows = [(r["kind"], r["name"], r["action"], r["cause"]) for r in retried.value.extra["rows"]]
    assert rows == [("relation_verb", "references", "conflict", "changed_since_preview")]
    assert _seed_state(table, "references") == once
    again = await _apply(dropped, prune=True)
    # the fresh plan steps the followed copy on: a follow without its usage notes
    assert (again.applied.written, again.totals) == (1, {"change": 1, "same": 1})
    assert _seed_state(table, "references") == ("follows", "", [], "")
