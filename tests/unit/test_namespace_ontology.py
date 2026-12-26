"""namespace.register_ontology and namespace.list_ontology over the relation registry:
the relation fields wait for the fleet, keep their stored values when left out, pass the
registry's checks and limits, reach `load_relations` at once, and are audited before and
after; the list merges the seed under the namespace's entries and serves each code ref
with the state of its live row, and a register hands its rows to the refs writer when
its refs or its acceptance changed."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines
from server.auth import context as auth_ctx
from server.core import instances
from server.core.ch import current_query_tag, query_tag, sequential_reads_active
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.core.log_every import LogEvery
from server.identity.api.models_namespace_catalog import (
    NamespaceListOntologyInput,
    NamespaceRegisterOntologyInput,
    OntologyKind,
)
from server.identity.api.models_namespace_tune import NamespaceTuneInput, TuneEvidence
from server.identity.api.models_ontology_inherited import NamespaceSetInheritedOntologyInput
from server.identity.app import (
    code_refs,
    namespace_tune_ontology,
    ontology_inherited,
    ontology_lease,
    ontology_refs,
)
from server.identity.app import namespace_ontology as onto
from server.identity.app.namespace_tune import TuneRun
from server.identity.domain import ontology_layers, ontology_offer, relation_map, relations
from server.identity.domain.type_tree import TypeLookup
from server.identity.domain.vocabulary import (
    CODE_REFS_MIGRATION,
    DESCRIPTION_CHARS,
    VOCABULARY_MIGRATION,
)
from server.identity.store import ontology as store
from server.identity.store import ontology_files as files_store
from server.memory.domain.graph_quality import lemma_relation
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.claims_fake import memory_claims
from tests.unit.ontology_refs_fake import RefsTable
from tests.unit.ontology_refs_fake import row as ref_row
from tests.unit.test_cli_curator import _wired
from tests.unit.test_cli_ontology import REGISTER, SET_INHERITED, _sent
from tests.unit.test_cli_ontology import Server as CliServer
from tests.unit.test_cli_ontology import _run as _cli

_KEY = ("org", "namespace", "kind", "name")
T0 = datetime(2026, 5, 1, 12, 0, 0)
# Every relation field at its default, as Follow the seed sends them.
SEED_DEFAULTS: dict[str, Any] = {
    "inverse": "",
    "direction": "",
    "authority_class": "",
    "from_types": [],
    "to_types": [],
    "attributes": [],
    "aliases": [],
}


def _selected(sql: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` with only the columns the statement's SELECT names, as ClickHouse answers
    them: a read that leaves a column out never sees it."""
    named = set(re.findall(r"\w+", sql.split(" FROM ", 1)[0]))
    return [{k: v for k, v in r.items() if k in named} for r in rows]


class Ontology:
    """loom.namespace_ontology over RecordingCH: each key answers its newest
    `updated_at`, the later insert on a tie, as FINAL does, with the columns each read
    selects."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch = RecordingCH()
        self.verb_reads: list[bool] = []
        self.ch.on("AND name = {name:String}", self._entry)
        self.ch.on("IN {keys:Array(Tuple(String, String))}", self._layers)
        self.ch.on("leftUTF8(description", self._snapshot)
        self.ch.on("kind = 'relation_verb' ORDER BY namespace", self._verbs)
        self.ch.on("FROM loom.namespace_ontology FINAL", self._entries)
        self.ch.on("FROM loom.ontology_files FINAL", self._files)
        self.ch.install(monkeypatch, "server.identity.app.namespace_ontology")

    def final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in self.ch.inserted("namespace_ontology"):
            key = tuple(row[k] for k in _KEY)
            if key not in newest or row["updated_at"] >= newest[key]["updated_at"]:
                newest[key] = row
        return sorted(newest.values(), key=lambda r: (r["kind"], r["name"]))

    def _scoped(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            r for r in self.final() if (r["org"], r["namespace"]) == (params["org"], params["ns"])
        ]

    def _entry(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return _selected(
            sql,
            [
                r
                for r in self._scoped(params)
                if (r["kind"], r["name"]) == (params["kind"], params["name"])
            ],
        )

    def _snapshot(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return _selected(
            sql,
            [
                r
                | {
                    "description": r["description"][: params["chars"]]
                    if r["kind"] == "entity_type"
                    else ""
                }
                for r in self._scoped(params)
                if r["status"] in ("accepted", "pending") or r["kind"] == "relation_verb"
            ],
        )

    def _verbs(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The relation verbs of the namespaces a list parameter (`namespaces`,
        `namespaces_1`, ...) names, each with its namespace; `verb_reads` notes whether
        each read was sequential."""
        self.verb_reads.append(sequential_reads_active())
        names = {ns for k, v in params.items() if k.startswith("namespaces") for ns in v}
        return _selected(
            sql,
            [
                r
                for r in self.final()
                if r["org"] == params["org"]
                and r["namespace"] in names
                and r["kind"] == "relation_verb"
            ],
        )

    def _layers(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        keys = {tuple(k) for k in params["keys"]}
        cut = params["chars"]
        return _selected(
            sql,
            [
                r
                | {
                    "description": r["description"]
                    if (r["kind"], r["name"]) in keys
                    else r["description"][:cut]
                    if r["kind"] == "entity_type"
                    else ""
                }
                for r in self._scoped(params)
                if r["status"] in ("accepted", "pending")
                or r["kind"] == "relation_verb"
                or (r["kind"], r["name"]) in keys
            ],
        )

    def _files(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """loom.ontology_files: the newest row per source, latest first, cut at `limit`."""
        newest: dict[str, dict[str, Any]] = {}
        for row in self.ch.inserted("ontology_files"):
            if (row["org"], row["namespace"]) != (params["org"], params["ns"]):
                continue
            if params.get("source", row["source"]) != row["source"]:
                continue
            held = newest.get(row["source"])
            if held is None or row["applied_at"] >= held["applied_at"]:
                newest[row["source"]] = row
        rows = sorted(newest.values(), key=lambda r: r["applied_at"], reverse=True)
        return _selected(sql, rows[: params["limit"]])

    def _entries(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return _selected(
            sql,
            [
                r
                for r in self._scoped(params)
                if (r["kind"], r["status"]) == ("entity_type", "accepted")
                or (
                    params.get("kind", r["kind"]) == r["kind"]
                    and (
                        r["kind"] == "relation_verb"
                        or params.get("status", r["status"]) == r["status"]
                    )
                )
            ],
        )


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Ontology:
    onto._ontology_cache.clear()
    # The scope's claim, held in process memory: the fake has no lease table.
    memory_claims(monkeypatch)

    async def no_facts(*_: Any, **__: Any) -> dict[str, int]:
        return {}

    # A memory-facts action counts stored facts, which the fake holds none of.
    monkeypatch.setattr(ontology_inherited.namespace_tune, "relation_form_counts", no_facts)
    return Ontology(monkeypatch)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The migrations the gates were asked about, cached or not; every live replica runs
    this build."""
    asked: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return True

    async def fleet_at_cached(migration: int) -> bool:
        return await fleet_at(None, migration)

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    return asked


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    now = [T0]
    monkeypatch.setattr(onto, "naive_utc_now_seconds", lambda: now[0])
    monkeypatch.setattr(ontology_inherited, "naive_utc_now_seconds", lambda: now[0])
    return now


class RefRows(RefsTable):
    """loom.ontology_code_refs as the registry's handlers read it, no row until a test
    puts one, and each call of the refs writer a register makes: the entry, the refs it
    resolved and the code namespaces it names."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.writes: list[tuple[str, list[str], list[str]]] = []
        monkeypatch.setattr(ontology_refs, "write_entry_rows", self._write)

    async def _write(
        self, org: str, ns: str, kind: str, name: str, *, resolved: Any, affected: Any, **_: Any
    ) -> None:
        assert (org, ns) == ("acme", "eng")
        self.writes.append((f"{kind}/{name}", [r.stored for r in resolved], sorted(affected)))


@pytest.fixture(autouse=True)
def ref_rows(monkeypatch: pytest.MonkeyPatch) -> RefRows:
    return RefRows(monkeypatch)


@pytest.fixture(autouse=True)
def admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth_ctx, "current_auth", lambda: SimpleNamespace(subject="admin@example.com")
    )


def _register(**fields: Any) -> Any:
    body = {"org": "acme", "namespace": "eng", "kind": "relation_verb", **fields}
    return onto.handle_namespace_register_ontology(NamespaceRegisterOntologyInput(**body))


def _inherited(action: str, **fields: Any) -> Any:
    """namespace.set_inherited_ontology of a seed relation in acme/eng."""
    body = {"org": "acme", "namespace": "eng", "kind": "relation_verb", "action": action}
    return ontology_inherited.handle_namespace_set_inherited_ontology(
        NamespaceSetInheritedOntologyInput(**{**body, **fields})
    )


async def _list(**fields: Any) -> list[Any]:
    body = {"org": "acme", "namespace": "eng", **fields}
    return (await onto.handle_namespace_list_ontology(NamespaceListOntologyInput(**body))).entries


async def test_a_relation_field_on_another_kind_is_refused(
    table: Ontology, fleet: list[int]
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(kind="entity_type", name="service", inverse="x")
    assert refused.value.extra["reason"] == "relation_fields_on_kind"
    assert table.ch.inserted("namespace_ontology") == [] and fleet == []


async def test_before_the_fleet_runs_the_registry_a_relation_field_waits(
    table: Ontology, clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind(_ch: Any, migration: int) -> bool:
        assert migration == relations.RELATION_REGISTRY_MIGRATION
        return False

    monkeypatch.setattr(machines, "fleet_at", behind)
    with pytest.raises(OverloadedError) as waiting:
        await _register(name="fixes", inverse="fixed_by")
    assert (waiting.value.status_code, waiting.value.message) == (503, machines.ROLLOUT_INCOMPLETE)
    assert waiting.value.extra["retry_after_s"] == 30
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    assert table.ch.inserted("namespace_ontology") == []
    # A registration without relation fields is still served.
    out = await _register(kind="entity_type", name="service")
    assert out.registered and len(table.final()) == 1


async def test_a_registration_stores_every_relation_field(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    out = await _register(
        name="fixes",
        description="A change resolves an issue.",
        inverse="fixed_by",
        direction="item:change->item:issue",
        authority_class="strong",
        from_types=["item:change", "item:change"],
        to_types=["item:issue"],
        attributes=[{"name": "sev", "type": "enum", "enum": ["low", "high"], "required": True}],
        aliases=["closes"],
    )
    # A seed name's first row follows the seed's memory-facts use: a status N-1 cannot read.
    layer = ontology_layers.ONTOLOGY_LAYER_MIGRATION
    assert fleet == [relations.RELATION_REGISTRY_MIGRATION, layer]
    [row] = table.ch.inserted("namespace_ontology")
    assert row == {
        "org": "acme",
        "namespace": "eng",
        "kind": "relation_verb",
        "name": "fixes",
        "status": "follows",
        "description": "A change resolves an issue.",
        "cardinality": "",
        "created_by": "admin@example.com",
        "created_at": T0,
        "updated_at": T0,
        "inverse": "fixed_by",
        "direction": "item:change->item:issue",
        "authority_class": "strong",
        "from_types": ["item:change"],
        "to_types": ["item:issue"],
        "attributes": '[{"name":"sev","type":"enum","enum":["low","high"],"required":true}]',
        "aliases": ["closes"],
        "usage_notes": "",
        "code_refs": [],
        "transitive": 0,
        "ever_accepted": 1,
        "entity_spec": "",
        "derived_json": "",
        "parent_type": "",
        "source": "",
    }
    assert out.previous is not None and out.previous.origin == "seed"
    assert (out.previous.inverse, out.previous.created_by) == ("fixed_by", "")
    assert out.entry is not None and out.layer_effect == "copies"
    assert (out.entry.origin, out.entry.copy_of, out.entry.status) == ("seed", "seed", "accepted")
    assert out.entry.aliases == ["closes"] and out.entry.memory_facts is False
    assert out.entry.attributes[0].model_dump() == {
        "name": "sev",
        "type": "enum",
        "enum": ["low", "high"],
        "required": True,
    }


async def test_fields_left_out_keep_their_stored_values(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(
        name="closes", inverse="closed_by", from_types=["item:change"], aliases=["shuts"]
    )
    clock[0] = T0 + timedelta(minutes=5)
    out = await _register(name="closes", description="now described")
    [row] = table.final()
    assert (row["inverse"], row["from_types"], row["aliases"]) == (
        "closed_by",
        ["item:change"],
        ["shuts"],
    )
    assert (row["description"], row["created_at"], row["updated_at"]) == (
        "now described",
        T0,
        T0 + timedelta(minutes=5),
    )
    assert out.previous is not None and out.previous.description == ""
    assert fleet == [relations.RELATION_REGISTRY_MIGRATION]  # the second call sent none


async def test_a_relation_field_on_a_seed_name_copies_the_seeds_other_fields(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="fixes", direction="item:change->item:issue")
    [row] = table.final()
    assert (row["inverse"], row["direction"], row["from_types"], row["to_types"]) == (
        "fixed_by",
        "item:change->item:issue",
        ["item"],
        ["item"],
    )
    # Without one, an entry of a seed name stays at the defaults and follows the seed.
    await _register(name="mentions", description="ours")
    [mentions] = [r for r in table.final() if r["name"] == "mentions"]
    assert (mentions["authority_class"], mentions["from_types"]) == ("", [])
    # Every field sent at its default follows the seed again.
    defaults = {"inverse": "", "direction": "", "authority_class": "", "from_types": []}
    defaults |= {"to_types": [], "attributes": [], "aliases": []}
    out = await _register(name="fixes", **defaults)
    assert table.final()[0]["direction"] == ""
    assert out.entry is not None and out.entry.inverse == "fixed_by"


async def test_a_second_change_in_the_same_second_still_wins(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="closes", inverse="closed_by")
    await _register(name="closes", inverse="shut_by")
    rows = table.ch.inserted("namespace_ontology")
    assert [r["updated_at"] for r in rows] == [T0, T0 + timedelta(seconds=1)]
    assert table.final()[0]["inverse"] == "shut_by"


async def test_a_bad_definition_is_refused_with_its_text(table: Ontology, fleet: list[int]) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(name="triggers", aliases=["sets_off", "causes"])
    assert (
        refused.value.message
        == "Not registered: causes is already a spelling of the relation caused_by."
    )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "relation_alias_conflict",
        "aliases[1]",
    )
    with pytest.raises(ValidationError) as refused:
        await _register(name="closes", to_types=["item", "thing"])
    assert refused.value.message == (
        "Not registered: to_types[1] is not an endpoint type (item, item:<kind>, entity or "
        "entity:<kind>): thing."
    )
    # A repeated value stays in the list the checks read, so the path is the request's.
    with pytest.raises(ValidationError) as refused:
        await _register(name="closes", aliases=["shuts", "shuts", "Bad"])
    assert refused.value.extra["field"] == "aliases[2]"
    assert table.ch.inserted("namespace_ontology") == []


@pytest.mark.parametrize("status", ["accepted", "pending", "tombstoned"])
async def test_a_memory_verb_of_an_inverse_spelling_keeps_the_relation_off_memory_facts_until_retired(
    table: Ontology, fleet: list[int], clock: list[datetime], status: str
) -> None:
    # Links read `fixed_by` as the inverse of `fixes` whatever the memory verb's status. In
    # memory facts both store as `fix_by`, so while the memory verb is live memory facts
    # cannot use the relation: the triple writer could not tell its facts from the inverse's.
    await _register(name="fixed_by", status=status)
    # A seed relation memory facts do not use claims no stored form: its copy registers.
    fixes = {"name": "fixes", "inverse": "fixed_by", "direction": "item:change->item:issue"}
    assert (await _register(**fixes)).registered
    ix = await onto.load_relations("acme", "eng")
    assert ix.spellings["fixed_by"] == ("fixes", True)
    assert ix.relations["fixes"].direction == ("item:change", "item:issue")
    if status != "tombstoned":
        with pytest.raises(ValidationError) as refused:
            await _inherited("use_for_memory_facts", name="fixes")
        extra = refused.value.extra
        assert (extra["reason"], extra["field"], extra["other"]) == (
            "relation_spelling_taken",
            "action",
            "fixed_by",
        )
        assert refused.value.message == (
            "Not changed: fixes would store its inverse fixed_by as eng's fixed_by does; "
            "retire eng's fixed_by and register the verb under another name, or keep fixes "
            "unused."
        )
        clock[0] += timedelta(seconds=5)
        await _register(name="fixed_by", status="tombstoned")
    assert (await _inherited("use_for_memory_facts", name="fixes")).written
    snap = await onto.load_snapshot("acme", "eng")
    assert snap.relation_map.by_stored["fix_by"] == ("fixes", True)


# `caused_by`'s inverse is its seed's only relation field: a save that sends `inverse: ""`
# alone has no relation field and follows the seed again, so the refusal asks for another
# inverse or another field.
_BARE = "another inverse; with no inverse, it follows the seed unless another relation field is set"


@pytest.mark.parametrize(
    ("verb", "spelling", "relation", "field", "way", "way_out"),
    [
        (
            "fixed_by",
            "fixed_by",
            "fixes",
            "inverse",
            "an inverse of its own ('' for none)",
            {"inverse": ""},
        ),
        # The alias `backports` itself is a word the seed relation holds; `backported` is
        # another word stored as the same verb.
        ("backported", "backports", "backport_of", "aliases[0]", "", {"aliases": []}),
        ("causes", "causes", "caused_by", "inverse", _BARE, {"inverse": "effect_of"}),
        (
            "causes",
            "causes",
            "caused_by",
            "inverse",
            _BARE,
            {"inverse": "", "from_types": ["item"]},
        ),
        # `member_of`'s seed holds attributes too, so a save may clear its inverse alone.
        (
            "has_member",
            "has_member",
            "member_of",
            "inverse",
            "an inverse of its own ('' for none)",
            {"inverse": "holds"},
        ),
    ],
    ids=["fixes", "backport_of", "caused_by-new-inverse", "caused_by-other-field", "member_of"],
)
async def test_a_seed_spelling_a_memory_verb_holds_is_refused_naming_where_it_comes_from(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    verb: str,
    spelling: str,
    relation: str,
    field: str,
    way: str,
    way_out: dict[str, Any],
) -> None:
    # A pending copy claims the stored forms of its spellings, as a relation memory facts
    # use does. A first save of one that sends no relation field stores the seed's inverse
    # and aliases, one of which the memory verb holds: the caller never sent it.
    await _register(name=verb)
    with pytest.raises(ValidationError) as refused:
        await _register(name=relation, description="Ours.", status="pending")
    role = "inverse" if field == "inverse" else "alias"
    named = f"give {relation} {way}" if way else f"send {relation} its aliases without {spelling}"
    assert refused.value.message == (
        f"Not registered: {relation} takes the {role} {spelling} from the seed, and {spelling} "
        f"would be stored as the same verb as the relation {verb}; retire {verb}, or {named}."
    )
    extra = refused.value.extra
    assert (extra["reason"], extra["field"], extra["other"]) == (
        "relation_spelling_taken",
        field,
        verb,
    )
    # The way out the refusal names lands.
    assert (
        await _register(name=relation, description="Ours.", status="pending", **way_out)
    ).written


async def test_a_seed_spelling_a_seed_relation_holds_names_its_hide(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when the refusal of a seed spelling another seed relation holds names its
    retire, which a register refuses for a seed relation: a hide frees the spelling."""
    # `cause` is stored as `causes` is, the inverse of `caused_by`, which memory facts do not
    # use yet: the copy of `blocks` that memory facts use claims it.
    await _inherited("use_for_memory_facts", name="blocks")
    clock[0] += timedelta(seconds=5)
    await _register(name="blocks", aliases=["cause"])
    with pytest.raises(ValidationError) as refused:
        await _register(name="caused_by", description="Ours.", status="pending")
    assert refused.value.message == (
        "Not registered: caused_by takes the inverse causes from the seed, and causes would be "
        "stored as the same verb as cause, an alias of blocks; hide blocks, or give caused_by "
        f"{_BARE}."
    )
    extra = refused.value.extra
    assert (extra["other"], extra["other_origin"]) == ("blocks", "seed")
    clock[0] += timedelta(seconds=5)
    await _inherited("hide", name="blocks")
    assert (await _register(name="caused_by", description="Ours.", status="pending")).written


async def test_a_seed_inverse_sent_empty_with_no_other_field_is_refused_again(
    table: Ontology, fleet: list[int]
) -> None:
    # `inverse: ""` alone leaves `caused_by` with no relation field, so it follows the seed
    # and its inverse `causes` again: the refusal names another inverse, not ''.
    await _register(name="causes")
    with pytest.raises(ValidationError) as refused:
        await _register(name="caused_by", description="Ours.", inverse="", status="pending")
    assert refused.value.extra["field"] == "inverse"
    assert refused.value.message.endswith(f"or give caused_by {_BARE}.")
    assert [r["name"] for r in table.ch.inserted("namespace_ontology")] == ["causes"]
    # Following the seed, memory facts do not use it: it claims no stored form.
    assert (await _register(name="caused_by", description="Ours.", inverse="")).written


async def test_a_seed_spelling_in_a_field_the_save_leaves_out_is_refused_as_the_seeds(
    table: Ontology, fleet: list[int]
) -> None:
    # A first save of `fixes` as a pending copy that sends only aliases, as `loom ontology
    # set --add-alias --status pending` does, takes the seed's inverse `fixed_by`, which the
    # caller never sent.
    await _register(name="fixed_by")
    copy = {"name": "fixes", "aliases": ["resolves"], "status": "pending"}
    with pytest.raises(ValidationError) as refused:
        await _register(**copy)
    assert refused.value.message == (
        "Not registered: fixes takes the inverse fixed_by from the seed, and fixed_by would be "
        "stored as the same verb as the relation fixed_by; retire fixed_by, or give fixes an "
        "inverse of its own ('' for none)."
    )
    assert refused.value.extra["field"] == "inverse"
    # The same spelling sent is the caller's own.
    with pytest.raises(ValidationError) as refused:
        await _register(**copy, inverse="fixed_by")
    assert refused.value.message == (
        "Not registered: fixed_by would be stored as the same verb as the relation fixed_by; "
        "choose another spelling."
    )
    assert (await _register(**copy, inverse="")).written


async def test_a_memory_verb_keeps_registering_without_relation_fields(
    table: Ontology, fleet: list[int]
) -> None:
    out = await _register(name="manag_by", cardinality="one")
    assert out.registered and out.previous is None and fleet == []
    assert table.final()[0]["attributes"] == "[]"


async def test_more_attributes_than_the_setting_are_refused(
    table: Ontology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_relation_attributes_max", 2)
    attributes = [{"name": f"a{i}", "type": "keyword"} for i in range(3)]
    with pytest.raises(ValidationError) as refused:
        await _register(name="closes", attributes=attributes)
    assert refused.value.extra["reason"] == "relation_attributes_max"
    assert refused.value.message == (
        "Not registered: 3 attributes is more than knowledge_relation_attributes_max (2)."
    )
    assert (await _register(name="closes", attributes=attributes[:2])).registered


async def test_a_relation_stored_past_a_lowered_attribute_limit_is_still_retired_and_accepted(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    attributes = [{"name": f"a{i}", "type": "keyword"} for i in range(3)]
    await _register(name="rates", inverse="rated_by", attributes=attributes)
    monkeypatch.setattr(settings, "knowledge_relation_attributes_max", 2)
    for status in ("tombstoned", "accepted"):
        clock[0] += timedelta(seconds=5)
        await _register(name="rates", status=status)
        [row] = table.final()
        assert (row["status"], len(json.loads(row["attributes"]))) == (status, 3)
    # An edit of another field keeps the stored attributes too.
    assert (await _register(name="rates", inverse="rated_in")).registered
    # Sending the stored attributes back changes nothing, so nothing is written; sending
    # others holds them to the limit.
    assert not (await _register(name="rates", attributes=attributes)).written
    with pytest.raises(ValidationError) as refused:
        await _register(name="rates", attributes=attributes[::-1])
    assert refused.value.extra["reason"] == "relation_attributes_max"


async def test_a_new_relation_past_the_limit_is_refused_but_an_edit_or_retire_is_not(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_relations_max", 16)
    for i in range(15):
        await _register(name=f"verb_{i}")
    await _register(name="closes", inverse="closed_by")
    with pytest.raises(ValidationError) as refused:
        await _register(name="opens")
    assert refused.value.extra == {"reason": "relations_max", "count": 16, "limit": 16}
    assert refused.value.message.startswith("Not saved: the namespace holds 16 relations")
    clock[0] += timedelta(seconds=5)
    await _register(name="closes", description="edited")
    await _register(name="closes", status="tombstoned")
    assert (await _register(name="opens")).registered
    # Restoring the retired one would make 17 live.
    with pytest.raises(ValidationError):
        await _register(name="closes")


async def test_a_new_live_term_past_the_entries_limit_is_refused_but_an_edit_is_not(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "namespace_ontology_entries_max", 3)
    await _register(kind="entity_type", name="customer")
    await _register(kind="entity_type", name="draft", status="pending")
    await _register(name="closes")
    with pytest.raises(ValidationError) as refused:
        await _register(kind="attribute", name="tier")
    assert refused.value.extra == {"reason": "ontology_entries_max", "count": 3, "limit": 3}
    assert refused.value.message.startswith("Not saved: eng holds 3 live terms")
    clock[0] += timedelta(seconds=5)
    await _register(kind="entity_type", name="customer", description="edited")
    await _register(kind="entity_type", name="draft", status="tombstoned")
    assert (await _register(kind="attribute", name="tier")).registered


async def test_a_register_reaches_load_relations_at_once(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    before = await onto.load_relations("acme", "eng")
    assert "shuts" not in before.spellings and before.get("fixes") == relations.seed_entry("fixes")
    await _register(name="closes", aliases=["shuts"])
    after = await onto.load_relations("acme", "eng")
    assert after.spellings["shuts"] == ("closes", False)


async def test_the_registries_of_many_namespaces_read_in_one_statement_as_each_alone(
    table: Ontology, fleet: list[int]
) -> None:
    """`load_relations_of` reads the relation verbs of every namespace in one sequential
    statement, and builds each registry as `load_relations` does, a retired relation
    kept: one that registers none holds the seed."""
    await _register(name="closes", aliases=["shuts"])
    await _register(name="tracks", status="tombstoned")

    many = await onto.load_relations_of("acme", ["eng", "ops", "eng"])
    none = await onto.load_relations_of("acme", [])

    assert table.verb_reads == [True]
    assert set(many) == {"eng", "ops"} and none == {}
    assert many["eng"] == await onto.load_relations("acme", "eng")
    assert many["eng"].spellings["shuts"] == ("closes", False)
    assert (rel := many["eng"].get("tracks")) is not None and rel.status == "tombstoned"
    assert many["ops"] == relations.index(())


async def test_a_snapshot_read_under_way_across_a_register_is_not_kept(
    table: Ontology, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read answers its own caller, and the next read sees the registration."""
    read = store.read_snapshot
    registered = False

    async def register_after_first(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal registered
        rows = await read(*args, **kwargs)
        if not registered:
            registered = True  # the register's own snapshot read comes back through here
            await _register(name="works_at", cardinality="one")
        return rows

    monkeypatch.setattr(store, "read_snapshot", register_after_first)
    assert (await onto.load_snapshot("acme", "eng")).offerable == ontology_offer.NOTHING
    assert await onto.load_relation_cardinality("acme", "eng") == {"work_at": "one"}


async def test_the_read_after_a_register_sees_an_insert_another_replica_holds(
    table: Ontology, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse replica the insert has not reached yet answers it only to a
    sequentially consistent read."""
    read = store.read_snapshot

    async def lagging(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = await read(*args, **kwargs)
        return rows if sequential_reads_active() else []

    monkeypatch.setattr(store, "read_snapshot", lagging)
    await _register(name="works_at", cardinality="one")
    assert await onto.load_relation_cardinality("acme", "eng") == {"work_at": "one"}


def _stored(name: str, **fields: Any) -> dict[str, Any]:
    """A relation_verb row as a later build may have stored it."""
    return {
        "org": "acme",
        "namespace": "eng",
        "kind": "relation_verb",
        "name": name,
        "status": "accepted",
        "description": "",
        "cardinality": "",
        "created_by": "admin@example.com",
        "created_at": T0,
        "updated_at": T0,
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        **fields,
    }


async def test_an_entry_this_build_cannot_read_refuses_links_under_its_seed_spellings(
    table: Ontology,
) -> None:
    row = _stored("fixes", status="tombstoned", authority_class="absolute")
    await table.ch.insert("loom.namespace_ontology", [row])
    ix = await onto.load_relations("acme", "eng")
    for spelling in ("fixes", "fixed_by"):
        assert relations.normalise(ix, spelling, "item", "item", "a", "b") == relations.Refusal(
            "relation_unknown", "relation", spelling
        )


async def test_an_entry_this_build_cannot_read_is_replaced_only_with_all_seven_fields(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    colour = json.dumps([{"name": "sev", "type": "colour"}])
    await table.ch.insert("loom.namespace_ontology", [_stored("rates", attributes=colour)])
    six = {"inverse": "rated_by", "direction": "", "authority_class": "", "from_types": []}
    six |= {"to_types": [], "aliases": []}
    for fields in ({}, six):
        with pytest.raises(ValidationError) as refused:
            await _register(name="rates", status="tombstoned", **fields)
        assert refused.value.extra["reason"] == "relation_unreadable"
        assert refused.value.message == (
            "Not registered: the stored relation fields of rates are in a form this server "
            "cannot read; send all seven relation fields to replace them."
        )
    assert len(table.ch.inserted("namespace_ontology")) == 1
    attributes = [{"name": "sev", "type": "keyword"}]
    out = await _register(name="rates", status="tombstoned", attributes=attributes, **six)
    [row] = table.final()
    assert (row["status"], row["inverse"], row["attributes"]) == (
        "tombstoned",
        "rated_by",
        '[{"name":"sev","type":"keyword"}]',
    )
    assert out.previous is not None and out.previous.attributes == []


async def test_a_register_warns_once_of_a_relation_it_cannot_read(
    table: Ontology, fleet: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    # The checks read the relation verbs the register parsed once, so the one read warns once.
    colour = json.dumps([{"name": "sev", "type": "colour"}])
    await table.ch.insert("loom.namespace_ontology", [_stored("rates", attributes=colour)])
    with caplog.at_level(logging.WARNING, logger=onto.log.name):
        assert (await _register(name="works_at", inverse="employs")).written
    assert [r.getMessage() for r in caplog.records if "cannot be read" in r.msg] == [
        "1 relation entries cannot be read and are left out, links under them are refused "
        "(first: rates)"
    ]


async def test_reads_of_many_registries_warn_of_entries_they_cannot_read_once_a_minute(
    table: Ontology,
    fleet: list[int],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when every uncached read warns once per namespace: a relation check over a
    fan-out runs on every request, while the rows a later release wrote stay. Fails too
    when the line once the minute is over leaves out the reads held back since the last."""
    every = LogEvery(60.0)
    monkeypatch.setattr(onto, "_UNREAD_OF", every)
    colour = json.dumps([{"name": "sev", "type": "colour"}])
    rows = [
        _stored("rates", attributes=colour),
        _stored("rates", attributes=colour, namespace="ops"),
    ]
    await table.ch.insert("loom.namespace_ontology", rows)
    with caplog.at_level(logging.WARNING, logger=onto.log.name):
        for _ in range(3):
            many = await onto.load_relations_of("acme", ["eng", "ops"])
        assert every.logged_at is not None
        every.logged_at -= 61.0
        await onto.load_relations_of("acme", ["eng", "ops"])
    line = (
        "2 relation entries cannot be read and are left out, links under them are refused "
        "(first: rates; {} read(s) met such entries since the last line)"
    )
    assert [r.getMessage() for r in caplog.records if "cannot be read" in r.msg] == [
        line.format(1),
        line.format(3),
    ]
    assert "rates" not in many["eng"].spellings and "rates" not in many["ops"].spellings


async def test_a_preview_whose_checks_read_no_relation_verb_warns_of_none(
    table: Ontology, fleet: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    # The dashboard previews each change of a create dialog's form (namespace.try_ontology).
    colour = json.dumps([{"name": "sev", "type": "colour"}])
    await table.ch.insert("loom.namespace_ontology", [_stored("rates", attributes=colour)])
    term = NamespaceRegisterOntologyInput(
        org="acme", namespace="eng", kind="entity_type", name="customer"
    )
    with caplog.at_level(logging.WARNING, logger=onto.log.name):
        row, _view, _live, _effect = await onto.preview_entry(
            term, status=None, description="Pays us."
        )
    assert (row["name"], row["description"]) == ("customer", "Pays us.")
    assert [r for r in caplog.records if "cannot be read" in r.msg] == []


async def test_the_extraction_offer_never_holds_seed_relations(
    table: Ontology, fleet: list[int]
) -> None:
    await _register(kind="entity_type", name="service", description="x" * 300)
    await _register(name="works_at", cardinality="one")
    await _register(name="closed", status="tombstoned")
    offerable = (await onto.load_snapshot("acme", "eng")).offerable
    assert offerable.types == (
        ontology_offer.OfferedType("service", "x" * DESCRIPTION_CHARS, (), ""),
    )
    assert offerable.verbs == ("works_at",)
    index = await onto.load_relations("acme", "eng")
    assert index.get("closed") is not None and index.get("mentions") is not None


async def test_the_list_merges_the_seed_under_the_namespace(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="fixes", inverse="fixed_by", direction="item:change->item:issue")
    await _inherited("hide", name="backport_of")
    await _register(name="mentions", description="ours")
    await _register(kind="entity_type", name="service")
    await _register(name="works_at")
    listed = {(e.kind, e.name): e for e in await _list(status=None)}
    seed = {d.name for d in relations.seed()}
    assert {n for k, n in listed if k == "relation_verb"} == seed | {"works_at"}
    # A stored row of a seed name is the seed relation's, a copy where it sets a field.
    fixes = listed[("relation_verb", "fixes")]
    assert (fixes.origin, fixes.copy_of, fixes.memory_facts) == ("seed", "seed", False)
    assert fixes.direction == "item:change->item:issue"
    blocks = listed[("relation_verb", "blocks")]
    assert (blocks.origin, blocks.created_by, blocks.updated_at) == (
        "seed",
        "",
        datetime(1970, 1, 1),
    )
    # A namespace entry of a seed name with no relation fields serves the seed's.
    mentions = listed[("relation_verb", "mentions")]
    assert (mentions.origin, mentions.copy_of, mentions.authority_class, mentions.description) == (
        "seed",
        None,
        "lead",
        "ours",
    )
    accepted = await _list()
    assert ("relation_verb", "backport_of") not in {(e.kind, e.name) for e in accepted}
    retired = await _list(status="tombstoned")
    assert [(e.name, e.origin, e.hidden) for e in retired] == [("backport_of", "seed", True)]
    assert {e.name for e in await _list(origin="seed")} == seed - {"backport_of"}
    assert [e.name for e in await _list(origin="namespace", kind="relation_verb")] == ["works_at"]
    assert [e.name for e in await _list(kind="entity_type")] == ["service"]
    assert await _list(origin="seed", kind="entity_type") == []
    names = [(e.kind, e.name) for e in await _list(status=None)]
    assert names == sorted(names)


def test_the_audit_subject_holds_before_and_after_without_free_text() -> None:
    previous = {
        "kind": "relation_verb",
        "name": "fixes",
        "status": "accepted",
        "description": "seed text",
        "created_by": "",
        "origin": "seed",
        "inverse": "fixed_by",
        "attributes": [],
    }
    entry = previous | {
        "description": "Ours, with a note.",
        "created_by": "admin@example.com",
        "origin": "namespace",
        "aliases": ["closes"],
        "attributes": [{"name": "sev", "type": "enum", "enum": ["low", "high"], "required": True}],
    }
    subject = onto.register_audit_subject(
        NamespaceRegisterOntologyInput(
            org="acme", namespace="eng", kind="relation_verb", name="fixes"
        ),
        {"previous": previous, "entry": entry},
    )
    assert (subject["kind"], subject["name"], subject["before"]["origin"]) == (
        "relation_verb",
        "fixes",
        "seed",
    )
    after = subject["after"]
    assert after["attributes"] == [["sev", "enum", True, 2]] and after["aliases"] == ["closes"]
    assert after["description_chars"] == len("Ours, with a note.")
    # The description's length, and no hash of it, which would confirm a guess.
    assert "description_sha256" not in after and len(after["attributes_sha256"]) == 64
    text = repr(subject)
    assert "admin@example.com" not in text and "Ours, with" not in text and "high" not in text
    assert "created_by" not in after and "updated_at" not in after
    assert (
        onto.register_audit_subject(
            NamespaceRegisterOntologyInput(
                org="acme", namespace="eng", kind="entity_type", name="svc"
            ),
            {"previous": None, "entry": entry},
        )["before"]
        is None
    )


# The team vocabulary fields: usage notes, code refs, an entity type's aliases and a
# relation's transitive flag.

READ = "aaaaaaaaaa"  # a repository the caller reads
HIDDEN = "bbbbbbbbbb"  # one it cannot


class Refs:
    """The code registry and the resolver as the register reads them: each sent ref is
    resolved by its text, `<owner/name>:<path>[#<symbol>]` or the id form."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.names = {READ: "acme/billing", HIDDEN: "acme/secret"}
        self.readable = {READ}
        self.resolved: list[tuple[list[str], dict[str, str]]] = []
        self.checked: list[str] = []  # each repository id whose readability was asked
        monkeypatch.setattr(onto, "repositories_by_id", self._by_id)
        monkeypatch.setattr(ontology_refs, "repositories_by_id", self._by_id)
        monkeypatch.setattr(code_refs, "readable_repo_ids", self._readable)
        monkeypatch.setattr(code_refs, "resolve_refs", self._resolve)
        monkeypatch.setattr(code_refs, "ref_defaults", self._defaults)
        monkeypatch.setattr(code_refs, "resolve_ref", self._resolve_one)

    async def _defaults(self, _org: str, _ns: str, _texts: Any) -> list[Any]:
        return []

    async def _resolve_one(self, org: str, text: str, _defaults: Any) -> Any:
        """A plan's ref, resolved one at a time: recorded as a list of one."""
        [ref] = await self._resolve(org, "", [text], stored={})
        return ref

    def _by_id(self, _org: str) -> dict[str, Any]:
        return {
            rid: SimpleNamespace(name=name, code_namespace=f"code-{rid}")
            for rid, name in self.names.items()
        }

    async def _readable(self, _org: str, ids: Any) -> frozenset[str]:
        ids = list(ids)
        self.checked += ids
        return frozenset(i for i in ids if i in self.readable)

    async def _resolve(
        self, _org: str, _ns: str, texts: list[str], *, stored: dict[str, str]
    ) -> list[Any]:
        self.resolved.append((list(texts), dict(stored)))
        ids = {name: rid for rid, name in self.names.items()}
        out = []
        for text in texts:
            repo, _, rest = text.partition(":")
            rid = ids.get(repo, repo)
            out.append(SimpleNamespace(stored=f"{rid}:{rest}", repo_id=rid))
        return out


@pytest.fixture
def refs(monkeypatch: pytest.MonkeyPatch) -> Refs:
    return Refs(monkeypatch)


def _entity(**fields: Any) -> Any:
    return _register(kind="entity_type", **fields)


async def _held(table: Ontology, name: str, status: str = "accepted", **fields: Any) -> None:
    """An entity type stored as a namespace may hold one from before seed relations held
    their words: beside a seed relation's alias, which a register refuses."""
    ever = int(status != "pending")
    row = _stored(name, kind="entity_type", status=status, ever_accepted=ever, **fields)
    await table.ch.insert("loom.namespace_ontology", [row | {"usage_notes": "", "code_refs": []}])
    onto.forget("acme", "eng")


async def _registered_all(table: Ontology, terms: list[dict[str, Any]]) -> None:
    """Registers each of `terms` in order; one marked `held` is stored as `_held` does,
    and `{"hide": name}` hides that seed relation."""
    for fields in terms:
        if "hide" in fields:
            await _inherited("hide", name=fields["hide"])
        elif fields.get("held"):
            rest = {k: v for k, v in fields.items() if k not in ("held", "kind")}
            await _held(table, **rest)
        else:
            await _register(**fields)


async def test_a_vocabulary_field_waits_for_the_fleet_only_when_sent(
    table: Ontology, clock: list[datetime], refs: Refs, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []

    async def behind(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(machines, "fleet_at", behind)
    fields: dict[str, Any]
    for fields in (
        {"usage_notes": "x"},
        {"code_refs": []},
        {"aliases": ["client"]},
    ):
        with pytest.raises(OverloadedError) as waiting:
            await _entity(name="customer", **fields)
        assert waiting.value.extra["reason"] == "rollout_incomplete"
    with pytest.raises(OverloadedError):
        await _register(name="depends_on", transitive=True)
    assert asked == [VOCABULARY_MIGRATION] * 4
    assert table.ch.inserted("namespace_ontology") == []
    # A write without one is served, and asks nothing.
    await _entity(name="customer", description="A paying account.")
    assert len(table.final()) == 1 and len(asked) == 4


async def test_a_code_refs_write_waits_for_the_code_refs_gate(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cached: list[int] = []

    async def behind(migration: int) -> bool:
        cached.append(migration)
        return False

    monkeypatch.setattr(instances, "fleet_at_cached", behind)
    with pytest.raises(OverloadedError) as waiting:
        await _entity(name="customer", code_refs=[])
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    # The refs table's migration is the later one: only a build with it writes the rows.
    assert CODE_REFS_MIGRATION > VOCABULARY_MIGRATION
    assert cached == [CODE_REFS_MIGRATION] and table.ch.inserted("namespace_ontology") == []
    assert refs.resolved == []
    # Other vocabulary fields pass the uncached gate alone.
    await _entity(name="customer", usage_notes="Excludes test accounts.")
    assert cached == [CODE_REFS_MIGRATION] and len(table.final()) == 1


@pytest.mark.parametrize("kind", ["entity_type", "relation_verb", "attribute"])
async def test_the_vocabulary_fields_are_stored_and_kept_by_a_status_only_write(
    table: Ontology, fleet: list[int], clock: list[datetime], refs: Refs, kind: str
) -> None:
    fields: dict[str, Any] = {
        "usage_notes": "Excludes test accounts (is_test).",
        "code_refs": ["acme/billing:models/customer.py#Customer", "acme/billing:models/a.py"],
    }
    if kind == "relation_verb":
        fields["transitive"] = True
    if kind != "attribute":
        fields["aliases"] = ["client"]
    out = await _register(kind=kind, name="customer", **fields)
    assert out.entry is not None
    assert (out.entry.usage_notes, out.entry.transitive) == (
        fields["usage_notes"],
        kind == "relation_verb",
    )
    assert out.entry.code_refs == fields["code_refs"]
    assert out.entry.code_refs_declared == [
        f"{READ}:models/customer.py#Customer",
        f"{READ}:models/a.py",
    ]
    for status in ("tombstoned", "accepted"):
        clock[0] += timedelta(seconds=5)
        await _register(kind=kind, name="customer", status=status)
        [row] = table.final()
        assert row["usage_notes"] == fields["usage_notes"]
        assert row["code_refs"] == [f"{READ}:models/customer.py#Customer", f"{READ}:models/a.py"]
        assert row["transitive"] == (kind == "relation_verb")
        assert row["aliases"] == fields.get("aliases", [])
    # One resolution: the status writes sent no refs.
    assert len(refs.resolved) == 1
    # "" clears the notes, [] the refs, and a sent flag replaces the stored one.
    clock[0] += timedelta(seconds=5)
    cleared: dict[str, Any] = {"usage_notes": "", "code_refs": []}
    if kind == "relation_verb":
        cleared["transitive"] = False
    await _register(kind=kind, name="customer", **cleared)
    [row] = table.final()
    assert (row["usage_notes"], row["code_refs"], row["transitive"]) == ("", [], 0)


async def test_a_field_the_kind_does_not_take_is_refused_with_its_text(
    table: Ontology, fleet: list[int]
) -> None:
    cases: list[tuple[dict[str, Any], str, str]] = [
        (
            {"kind": "entity_type", "name": "customer", "transitive": True},
            "transitive_on_kind",
            "Not registered: transitive applies to a relation only; entity type customer is "
            "not one.",
        ),
        (
            {"kind": "attribute", "name": "plan", "aliases": ["tier"]},
            "aliases_on_attribute",
            "Not registered: an attribute takes no aliases; register another spelling as an "
            "attribute of its own.",
        ),
        (
            {"kind": "entity_type", "name": "customer", "inverse": "x"},
            "relation_fields_on_kind",
            "Not registered: inverse, direction, authority_class, from_types, to_types and "
            "attributes apply to a relation only.",
        ),
    ]
    for fields, reason, text in cases:
        with pytest.raises(ValidationError) as refused:
            await _register(**fields)
        assert (refused.value.extra["reason"], refused.value.message) == (reason, text)
    assert table.ch.inserted("namespace_ontology") == [] and fleet == []


async def test_an_entity_types_aliases_are_listed_and_found_by_the_names_filter(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _entity(name="customer", aliases=["client", "Account Holder"])
    [entry] = await _list(kind="entity_type")
    assert entry.aliases == ["client", "Account Holder"]
    for name in ("Customers", "clients", "account_holders", "AccountHolder"):
        assert [e.name for e in await _list(names=[name])] == ["customer"]
    assert await _list(names=["custmer"]) == []


async def test_the_names_filter_keeps_every_entry_that_folds_alike(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _entity(name="customers", status="tombstoned")
    await _entity(name="customer")
    # A relation of the name and the seed relations the filter leaves out.
    listed = await _list(names=["Customer"], status=None)
    assert [(e.kind, e.name, e.status) for e in listed] == [
        ("entity_type", "customer", "accepted"),
        ("entity_type", "customers", "tombstoned"),
    ]
    assert [e.name for e in await _list(names=["blocks"], status=None)] == ["blocks"]


async def test_the_names_filter_checks_only_the_repositories_of_the_terms_it_keeps(
    table: Ontology, fleet: list[int], clock: list[datetime], refs: Refs
) -> None:
    await _entity(name="customer", code_refs=["acme/billing:models/customer.py"])
    await _entity(name="invoice", code_refs=["acme/secret:models/invoice.py"])
    refs.checked.clear()
    [entry] = await _list(names=["Customers"])
    assert entry.code_refs == ["acme/billing:models/customer.py"]
    assert refs.checked == [READ]
    # Without the filter every term's repositories are checked.
    refs.checked.clear()
    assert [e.name for e in await _list(kind="entity_type")] == ["customer", "invoice"]
    assert sorted(refs.checked) == [READ, HIDDEN]


async def test_ever_accepted_decides_what_a_retired_entry_restores_as(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    async def write(status: str) -> Any:
        clock[0] += timedelta(seconds=5)
        out = await _entity(name="invoice", status=status)
        return out.entry, table.final()[0]["ever_accepted"]

    entry, ever = await write("pending")
    assert ever == 0 and not entry.rejected
    entry, ever = await write("tombstoned")
    assert ever == 0 and entry.rejected  # a pending entry retired: rejected
    entry, ever = await write("accepted")
    assert ever == 1 and not entry.rejected
    for status in ("pending", "tombstoned"):
        entry, ever = await write(status)
        assert ever == 1 and not entry.rejected  # once accepted, retired, never rejected
    # A new entry written retired was never accepted.
    out = await _entity(name="draft", status="tombstoned")
    assert out.entry is not None and out.entry.rejected


async def test_the_audit_subject_carries_the_entrys_verdict(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when the audit row of a retire from pending leaves the verdict to the two
    statuses: a term accepted once, moved back to pending and retired is no rejection, as
    the list says (`rejected` from `ever_accepted`)."""
    input = NamespaceRegisterOntologyInput(
        org="acme", namespace="eng", kind="entity_type", name="invoice"
    )

    async def verdict(status: str) -> tuple[str, bool]:
        clock[0] += timedelta(seconds=5)
        out = await _entity(name="invoice", status=status)
        after = onto.register_audit_subject(input, out.model_dump())["after"]
        return after["status"], after["rejected"]

    assert [await verdict(s) for s in ("pending", "tombstoned")] == [
        ("pending", False),
        ("tombstoned", True),
    ]
    assert [await verdict(s) for s in ("accepted", "pending", "tombstoned")] == [
        ("accepted", False),
        ("pending", False),
        ("tombstoned", False),
    ]


@pytest.mark.parametrize(
    ("kind", "name"), [("entity_type", "incident"), ("relation_verb", "escalates")]
)
async def test_a_name_stored_retired_is_audited_as_rejected(
    table: Ontology, fleet: list[int], kind: OntologyKind, name: str
) -> None:
    """Fails when a name stored retired with no entry before it, as Tune's Reject stores a
    draft, is audited without the verdict both histories word as "Rejected"."""
    out = await _register(kind=kind, name=name, status="tombstoned")
    input = NamespaceRegisterOntologyInput(org="acme", namespace="eng", kind=kind, name=name)
    subject = onto.register_audit_subject(input, out.model_dump())
    assert subject["before"] is None
    assert (subject["after"]["status"], subject["after"]["rejected"]) == ("tombstoned", True)


async def test_a_row_written_before_the_column_restores_as_accepted(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    row = _stored("draft", kind="entity_type", status="pending")
    await table.ch.insert("loom.namespace_ontology", [row])
    clock[0] = T0 + timedelta(minutes=1)
    out = await _entity(name="draft", status="tombstoned")
    assert out.entry is not None and not out.entry.rejected
    assert table.final()[0]["ever_accepted"] == 1


async def test_a_seed_relation_is_hidden_never_retired(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # A register does not change a seed relation's status: the refusal names the hide.
    with pytest.raises(ValidationError) as refused:
        await _register(name="blocks", status="tombstoned")
    assert refused.value.extra["reason"] == "inherited_term"
    assert refused.value.extra["action"] == "hide"
    assert table.ch.inserted("namespace_ontology") == []
    out = await _inherited("hide", name="blocks")
    assert out.previous.origin == "seed" and out.written
    assert table.final()[0]["status"] == "tombstoned_follows"
    assert table.final()[0]["ever_accepted"] == 1
    [listed] = await _list(names=["blocks"], status=None)
    assert (listed.status, listed.origin, listed.hidden, listed.rejected) == (
        "tombstoned",
        "seed",
        True,
        False,
    )
    # A relation of no seed's name, retired as it is first stored, was never accepted.
    out = await _register(name="unblocks", status="tombstoned")
    assert out.entry is not None and out.entry.rejected


async def test_a_register_that_accepts_a_pending_copy_waits_for_the_layer_fleet(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when accepting a pending seed copy stores `follows`, which an older build reads
    as not accepted, before every live process runs the layer migration."""
    layer = ontology_layers.ONTOLOGY_LAYER_MIGRATION
    await _register(name="blocks", status="pending", inverse="unblocked_by")
    assert layer not in fleet  # every build reads `pending`
    ready = [False]

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return ready[0] or migration != layer

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    clock[0] += timedelta(seconds=5)
    with pytest.raises(OverloadedError) as waiting:
        await _register(name="blocks", status="accepted")
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    assert table.final()[0]["status"] == "pending"
    ready[0] = True
    assert (await _register(name="blocks", status="accepted")).written
    assert table.final()[0]["status"] == "follows"


def test_the_cli_hides_a_seed_relation_the_namespace_stores_no_row_of(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The list serves `blocks` with the digest `absent`, which the hide sends back.
    command = "loom ontology hide blocks --kind relation_verb --namespace eng"
    _cli_register(monkeypatch, tmp_path, capsys, command)
    assert table.final()[0]["status"] == "tombstoned_follows"


async def test_a_draft_that_folds_as_an_accepted_name_is_rejected_and_checked_once_accepted(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _entity(name="customer", aliases=["client"])
    for name in ("Customers", "clients"):
        out = await _entity(name=name, status="tombstoned")
        assert out.entry is not None and out.entry.rejected
    # Brought back pending, the name is not checked; accepted, it is.
    clock[0] += timedelta(minutes=1)
    await _entity(name="Customers", status="pending")
    for name, reason in (("Customers", "name_taken"), ("clients", "alias_taken")):
        with pytest.raises(ValidationError) as refused:
            await _entity(name=name)
        assert (refused.value.extra["reason"], refused.value.extra["other"]) == (
            reason,
            "customer",
        )


async def test_a_new_name_that_folds_as_an_accepted_one_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _entity(name="customer")
    for kind in ("entity_type", "relation_verb"):
        with pytest.raises(ValidationError) as refused:
            await _register(kind=kind, name="Customers")
        assert refused.value.message == (
            "Not registered: Customers matches the same words as entity type customer; edit "
            "customer instead, or retire it first: in Structure, or with `loom ontology set "
            "customer --kind entity_type --namespace eng` or `loom ontology retire customer "
            "--kind entity_type --namespace eng`."
        )
        assert refused.value.extra == {
            "reason": "name_taken",
            "field": "name",
            "other_kind": "entity_type",
            "other": "customer",
        }
    # A status-only write of an entry that folds alike, and a new name beside a pending or
    # retired one, are not refused.
    await table.ch.insert(
        "loom.namespace_ontology", [_stored("Customer", kind="entity_type", ever_accepted=1)]
    )
    clock[0] += timedelta(minutes=1)
    assert (await _entity(name="Customer", status="tombstoned")).registered
    await _entity(name="customer", status="pending")
    assert (await _entity(name="customers")).registered


async def test_an_alias_that_folds_as_another_terms_name_or_alias_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _entity(name="order", aliases=["purchase order"])
    await _register(name="closes", aliases=["shuts"])
    with pytest.raises(ValidationError) as refused:
        await _entity(name="invoice", aliases=["bill", "Orders"])
    assert refused.value.message == (
        "Not registered: alias Orders is already the name of entity type order."
    )
    assert refused.value.extra == {
        "reason": "alias_taken",
        "field": "aliases[1]",
        "alias": "Orders",
        "other_kind": "entity_type",
        "other": "order",
    }
    with pytest.raises(ValidationError) as refused:
        await _entity(name="invoice", aliases=["shut"])
    assert refused.value.message == (
        "Not registered: alias shut is already an alias of relation closes."
    )
    with pytest.raises(ValidationError) as refused:
        await _entity(name="Purchase-Orders")
    assert refused.value.message == (
        "Not registered: Purchase-Orders is already an alias of entity type order; edit order "
        "instead, or remove that alias from it first: in Structure, or with `loom ontology set "
        "order --kind entity_type --namespace eng` (add `--remove-alias 'purchase order'` to "
        "remove it)."
    )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == ("alias_taken", "name")
    # The term's own aliases sent again are not another's.
    assert (await _entity(name="order", aliases=["purchase order", "PO"])).registered


async def test_a_relation_that_follows_the_seed_is_checked_with_the_seeds_aliases(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # Stored with its description alone, `references` follows the seed and serves the seed's
    # alias `related_to`: the names filter finds it by that alias, and a register refuses a
    # name or an alias that folds as it, as the dashboard's name check does before the save.
    await _register(name="references", description="Ours.")
    found = await _list(names=["RelatedTo"], origin="seed", status=None)
    assert [(e.name, e.aliases) for e in found] == [("references", ["related_to"])]
    with pytest.raises(ValidationError) as refused:
        await _entity(name="RelatedTo")
    assert refused.value.message == (
        "Not registered: RelatedTo matches the same words as related_to, an alias of the seed "
        "relation references; hide references in eng with namespace.set_inherited_ontology "
        '{action: "hide"} if eng does not use it, or choose another name.'
    )
    extra = refused.value.extra
    assert (extra["reason"], extra["other"], extra["other_origin"]) == (
        "alias_taken",
        "references",
        "seed",
    )
    with pytest.raises(ValidationError) as refused:
        await _entity(name="invoice", aliases=["related to"])
    assert refused.value.message == (
        "Not registered: alias related to is an alias of the seed relation references; hide "
        'references in eng with namespace.set_inherited_ontology {action: "hide"}, or save a '
        "copy of references without it."
    )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "alias_taken",
        "aliases[0]",
    )
    # A seed relation the namespace never stored holds its words too, until it is hidden.
    found = await _list(names=["Backport"], status=None)
    assert [(e.name, e.origin, e.sha256) for e in found] == [("backport_of", "seed", "absent")]
    with pytest.raises(ValidationError) as refused:
        await _entity(name="Backport")
    assert refused.value.extra["reason"] == "alias_taken"
    await _inherited("hide", name="backport_of")
    assert (await _entity(name="Backport")).registered


# The tails of the refusals of `related_to`, held by the entity type `RelatedTo` as its name:
# the fix that changes no other term, then the one that retires `RelatedTo`. The first names
# the `loom ontology set` flag only for a write `set` can make, one that sends no relation
# field but aliases: `set` cannot send the others.
RETIRE_RELATED_TO_COMMAND = "loom ontology retire RelatedTo --kind entity_type --namespace eng"
RETIRE_RELATED_TO = f"retire RelatedTo: in Structure, or with `{RETIRE_RELATED_TO_COMMAND}`."
SAME_WRITE = (
    "remove the alias from references in the same write: in Structure, or by sending "
    f"`aliases: []`; or {RETIRE_RELATED_TO}"
)
SAME_SET = (
    "remove the alias from references in the same write: in Structure, or by sending "
    "`aliases: []`, or, if `loom ontology set` sent this write, by adding `--remove-alias "
    f"related_to` to that command; or {RETIRE_RELATED_TO}"
)
SEED_SERVED = (
    "Not registered: references would serve the seed relation's alias related_to, which is "
    "already the name of entity type RelatedTo; "
)
SEED_KEPT = f"{SEED_SERVED}{SAME_WRITE}"
SEED_KEPT_SET = f"{SEED_SERVED}{SAME_SET}"
STORED_KEPT = (
    "Not registered: references would serve its stored alias related_to, which is already "
    f"the name of entity type RelatedTo; {SAME_WRITE}"
)
# A write that leaves `references` serving only aliases other terms hold as its relation
# fields: with no alias the term would follow the seed and serve an alias another term holds,
# so the same write also sets another relation field. The fix on `RelatedTo` is named only
# while no other alias the write serves is held (`STORED_BOTH_LAST`).
LAST_FIELD_FIX = (
    "remove every alias of references and set another relation field or alias in the same "
    "write: in Structure, or by sending `aliases: []` with another relation field, or another "
    "alias in `aliases`"
)
LAST_FIELD = (
    "alias related_to, which is already the name of entity type RelatedTo; with no alias "
    "references would have no relation field set and would follow the seed relation, which "
    f"serves it too; {LAST_FIELD_FIX}"
)
STORED_LAST = (
    f"Not registered: references would serve its stored {LAST_FIELD}; or {RETIRE_RELATED_TO}"
)
STORED_BOTH_LAST = f"Not registered: references would serve its stored {LAST_FIELD}."
SEED_LAST = (
    f"Not registered: references would serve the seed relation's {LAST_FIELD}; or "
    f"{RETIRE_RELATED_TO}"
)
# The refusals of `invoice`, stored pending with the aliases `unpaid bill` and `overdue`,
# when a write accepts it beside the accepted `Unpaid Bills`, and beside `Overdue` too: the
# same write keeps `overdue` where no other term holds it, and with `overdue` held too the
# message names it and no fix on `Unpaid Bills`, which alone would not let the write register.
RETIRE_UNPAID_BILLS_COMMAND = (
    "loom ontology retire 'Unpaid Bills' --kind entity_type --namespace eng"
)
RETIRE_UNPAID_BILLS = f"retire Unpaid Bills: in Structure, or with `{RETIRE_UNPAID_BILLS_COMMAND}`."
INVOICE_HELD = (
    "Not registered: invoice would serve its stored alias unpaid bill, which is already the "
    "name of entity type Unpaid Bills; "
)
INVOICE_KEPT = (
    f"{INVOICE_HELD}remove the alias from invoice in the same write: in Structure, or by "
    'sending `aliases: ["overdue"]`, or, if `loom ontology set` sent this write, by adding '
    f"`--remove-alias 'unpaid bill'` to that command; or {RETIRE_UNPAID_BILLS}"
)
INVOICE_BOTH_TAKEN = (
    f"{INVOICE_HELD}remove it and every other alias another term holds (overdue) from invoice "
    "in the same write: in Structure, or by sending `aliases: []`, or, if `loom ontology set` "
    "sent this write, by adding `--remove-alias 'unpaid bill' --remove-alias overdue` to that "
    "command."
)
SEED_FOLLOWED = (
    "Not registered: with no other relation field set, references follows the seed relation "
    "and serves its alias related_to, which is already the name of entity type RelatedTo; "
    f"keep another relation field or alias of references set; or {RETIRE_RELATED_TO}"
)


async def test_a_write_is_checked_with_the_aliases_the_term_serves_after_it(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # The other order of the test above: with `RelatedTo` accepted first, a write that
    # stores `references` following the seed, so serving the seed's `related_to`, is
    # refused though it sends no alias, whether it sends a description or a relation field.
    # The refusal names that alias, which the request does not hold, where it comes from and
    # how to remove it.
    await _held(table, "RelatedTo")
    taken = {
        "reason": "alias_taken",
        "field": "aliases[0]",
        "alias": "related_to",
        "other_kind": "entity_type",
        "other": "RelatedTo",
    }
    for fields, message in (
        ({"description": "Ours."}, SEED_KEPT_SET),
        ({"inverse": "cited_by"}, SEED_KEPT),
    ):
        with pytest.raises(ValidationError) as refused:
            await _register(name="references", **fields)
        assert refused.value.message == message
        assert refused.value.extra == taken
    assert [r["name"] for r in table.final()] == ["RelatedTo"]
    # Its own aliases in place of the seed's register it, and so does none at all; a write
    # that then makes it follow the seed again is refused, whether it clears the last
    # relation fields or sends all seven at their defaults, an empty alias list included.
    # The term does not serve the alias before that write, so the fix is to keep it off the
    # seed or to retire the other term, not to remove an alias it does not have.
    assert (await _register(name="references", aliases=["cites"])).registered
    assert (await _register(name="references", aliases=[])).registered
    for defaults in ({"inverse": "", "from_types": []}, SEED_DEFAULTS):
        with pytest.raises(ValidationError) as refused:
            await _register(name="references", **defaults)
        assert refused.value.message == SEED_FOLLOWED
        assert refused.value.extra == taken
    assert (await _register(name="references", from_types=[])).registered
    # An entity type accepted from pending is checked with the aliases it stores, and the
    # aliases the refusal names for the same write are the others it stores.
    await _entity(name="invoice", aliases=["unpaid bill", "overdue"], status="pending")
    await _entity(name="Unpaid Bills")
    with pytest.raises(ValidationError) as refused:
        await _entity(name="invoice")
    assert refused.value.message == INVOICE_KEPT
    assert (await _entity(name="invoice", aliases=["overdue"])).registered
    [row] = [r for r in table.final() if r["name"] == "invoice"]
    assert (row["status"], row["aliases"]) == ("accepted", ["overdue"])


def _cli_register(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    noted: str = "",
) -> None:
    """Runs a `loom ontology` command against the terms the list serves, and sends the
    register or the inherited-term action it makes to its handler, in the namespace the
    command names. `noted` is what the command prints on standard error: the other terms
    its name matches."""
    listed = asyncio.run(_list(status=None))
    wire = _wired(monkeypatch, tmp_path, CliServer(*(e.model_dump(mode="json") for e in listed)))
    argv = shlex.split(command)[2:]
    code, _, err = _cli(capsys, *argv, "--apply")
    assert (code, err) == (0, noted)
    namespace = argv[argv.index("--namespace") + 1]
    op, sent = [(o, b) for o, b in wire.sent if o in (REGISTER, SET_INHERITED)][-1]
    body = {**_sent(sent), "org": "acme", "namespace": namespace}
    if op == SET_INHERITED:
        handled = ontology_inherited.handle_namespace_set_inherited_ontology(
            NamespaceSetInheritedOntologyInput(**body)
        )
    else:
        handled = onto.handle_namespace_register_ontology(NamespaceRegisterOntologyInput(**body))
    asyncio.run(handled)


# `references` stored with its own relation fields and no alias, so serving none; and
# stored with the seed's alias as its only relation field, so that removing the alias
# leaves it following the seed.
OWN_FIELDS: dict[str, Any] = {"aliases": []}
ONLY_ALIAS: dict[str, Any] = {"inverse": "", "from_types": [], "aliases": ["related_to"]}

# A write refused for an alias it did not send: the term stored before it, the term holding
# the alias, the write, the refusal's message, and the fields the message tells the same
# write to send.
REMOVED: dict[str, Any] = {"aliases": []}
KEEP_INVERSE: dict[str, Any] = {"inverse": "cited_by"}
REMOVED_AND_INVERSE: dict[str, Any] = {"aliases": [], "inverse": "cited_by"}
UNSENT_ALIAS = pytest.mark.parametrize(
    ("stored", "other", "fields", "message", "fix"),
    [
        # The same write without the seed's alias keeps its other relation fields set, and
        # so registers; `loom ontology set` makes only the one that sends no relation field.
        (None, {"name": "RelatedTo"}, {"description": "Ours."}, SEED_KEPT_SET, REMOVED),
        (None, {"name": "RelatedTo"}, {"inverse": "cited_by"}, SEED_KEPT, REMOVED),
        # The write leaves no relation field set, so the term follows the seed and serves
        # its alias: keeping another field set works, or retiring the other term, or
        # removing the alias from it, whether the term follows the seed or holds its own
        # fields before.
        (None, {"name": "RelatedTo"}, SEED_DEFAULTS, SEED_FOLLOWED, KEEP_INVERSE),
        (OWN_FIELDS, {"name": "RelatedTo"}, SEED_DEFAULTS, SEED_FOLLOWED, KEEP_INVERSE),
        (
            OWN_FIELDS,
            {"name": "Citation", "aliases": ["related to"]},
            {"inverse": "", "from_types": []},
            "Not registered: with no other relation field set, references follows the seed "
            "relation and serves its alias related_to, which is already an alias of entity "
            "type Citation; keep another relation field or alias of references set; or remove "
            "the alias from Citation: in Structure, or with `loom ontology set Citation --kind "
            "entity_type --namespace eng --remove-alias 'related to'`.",
            KEEP_INVERSE,
        ),
        # The write leaves the alias as the term's only relation field, copied from the seed
        # or stored: removing it alone leaves the term following the seed, so the same write
        # also sets another field, which `loom ontology set` cannot send.
        (
            None,
            {"name": "RelatedTo"},
            {"inverse": "", "from_types": []},
            SEED_LAST,
            REMOVED_AND_INVERSE,
        ),
        (
            {**ONLY_ALIAS, "status": "pending"},
            {"name": "RelatedTo"},
            {"inverse": "", "status": "accepted"},
            STORED_LAST,
            REMOVED_AND_INVERSE,
        ),
        # A pending copy with the alias as its only relation field, saved with another one,
        # serves the alias it stores; the same write without it keeps that other field set.
        # `loom ontology set`, which cannot send that field, is not named: its
        # `--remove-alias` alone would leave the term following the seed.
        (
            {**ONLY_ALIAS, "status": "pending"},
            {"name": "RelatedTo"},
            {"inverse": "cited_by"},
            STORED_KEPT,
            REMOVED,
        ),
    ],
)


@UNSENT_ALIAS
async def test_the_same_write_a_refusal_of_an_unsent_alias_names_registers(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    stored: dict[str, Any] | None,
    other: dict[str, Any],
    fields: dict[str, Any],
    message: str,
    fix: dict[str, Any],
) -> None:
    if stored is not None:
        await _register(name="references", **stored)
    await _held(table, **other)
    with pytest.raises(ValidationError) as refused:
        await _register(name="references", **fields)
    assert refused.value.message == message
    # Where the message names more than the alias's removal, the removal alone is refused;
    # with what it names, the same write registers and serves no alias.
    if fix != REMOVED:
        with pytest.raises(ValidationError):
            await _register(name="references", **{**fields, **REMOVED})
    assert (await _register(name="references", **{**fields, **fix})).registered
    [row] = [r for r in table.final() if r["name"] == "references"]
    assert row["aliases"] == []


@UNSENT_ALIAS
def test_the_command_a_refusal_of_an_unsent_alias_names_lets_the_write_register(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    stored: dict[str, Any] | None,
    other: dict[str, Any],
    fields: dict[str, Any],
    message: str,
    fix: dict[str, Any],
) -> None:
    if stored is not None:
        asyncio.run(_register(name="references", **stored))
    asyncio.run(_held(table, **other))
    with pytest.raises(ValidationError) as refused:
        asyncio.run(_register(name="references", **fields))
    assert refused.value.message == message
    command = refused.value.message.rsplit("`", 2)[1]
    _cli_register(monkeypatch, tmp_path, capsys, command)
    assert asyncio.run(_register(name="references", **fields)).registered


# `references` stored pending with aliases as its only relation field, every one held by
# another term, while `RelatedTo` holds the seed's alias: the refused alias is its own `foo`
# and the seed serves another one, or is the seed's `related_to` and the term stores `foo`
# beside it. With no alias the term would follow the seed and serve `related_to`.
HELD_FOO = (
    "Not registered: references would serve its stored alias foo, which is already the name "
    "of entity type Foo; with no alias references would have no relation field set and would "
    "follow the seed relation, which serves related_to, already the name of entity type "
    f"RelatedTo; {LAST_FIELD_FIX}; or retire Foo: in Structure, or with `loom ontology retire "
    "Foo --kind entity_type --namespace eng`."
)


@pytest.mark.parametrize(
    ("aliases", "message"), [(["foo"], HELD_FOO), (["related_to", "foo"], STORED_BOTH_LAST)]
)
async def test_a_relation_with_only_aliases_others_hold_is_told_to_set_another_field(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    aliases: list[str],
    message: str,
) -> None:
    await _register(name="references", **{**ONLY_ALIAS, "aliases": aliases}, status="pending")
    await _entity(name="Foo")
    await _entity(name="RelatedTo")
    accept = {"name": "references", "status": "accepted"}
    with pytest.raises(ValidationError) as refused:
        await _register(**accept, inverse="")
    assert refused.value.message == message
    # The aliases removed alone leave the term following the seed, refused for its alias;
    # with another relation field set too, the same write registers. An accepted copy
    # follows the seed's memory-facts use, which is not used.
    with pytest.raises(ValidationError) as refused:
        await _register(**accept, inverse="", **REMOVED)
    assert refused.value.message == SEED_FOLLOWED
    assert (await _register(**accept, **REMOVED_AND_INVERSE)).registered
    [row] = [r for r in table.final() if r["name"] == "references"]
    assert (row["status"], row["aliases"], row["inverse"]) == ("follows", [], "cited_by")


# The `--remove-alias` flags a refusal names for the `loom ontology set` command that sent
# the write, and the aliases it names for the same write.
SET_FLAGS = re.compile(
    r"if `loom ontology set` sent this write, by adding `(--remove-alias [^`]+)`"
)
SENT_ALIASES = re.compile(r"by sending `aliases: (\[[^`]*\])`")
INVOICE: dict[str, Any] = {
    "kind": "entity_type",
    "name": "invoice",
    "aliases": ["unpaid bill", "overdue"],
    "status": "pending",
}
UNPAID_BILLS: dict[str, Any] = {"kind": "entity_type", "name": "Unpaid Bills"}
OVERDUE: dict[str, Any] = {"kind": "entity_type", "name": "Overdue"}
ACCEPT_INVOICE = "loom ontology set invoice --kind entity_type --namespace eng --status accepted"

# A write `loom ontology set` makes, refused for an alias it did not send: the terms
# registered before it, the write and the command that sends it, the refusal's message,
# and what the term stores once the same write removes the aliases the message names.
SET_WRITE = pytest.mark.parametrize(
    ("before", "write", "command", "message", "stored"),
    [
        # A description written to `references`, which follows the seed: the seed's alias.
        (
            [{"kind": "entity_type", "name": "RelatedTo", "held": True}],
            {"name": "references", "description": "Ours."},
            "loom ontology set references --kind relation_verb --namespace eng --description Ours.",
            SEED_KEPT_SET,
            {"description": "Ours.", "aliases": [], "inverse": "referenced_by"},
        ),
        # `invoice` accepted from pending: one of the two aliases it stores, the other kept.
        (
            [INVOICE, UNPAID_BILLS],
            {"kind": "entity_type", "name": "invoice"},
            ACCEPT_INVOICE,
            INVOICE_KEPT,
            {"status": "accepted", "aliases": ["overdue"]},
        ),
        # Both held by other terms: the same write removes both.
        (
            [INVOICE, UNPAID_BILLS, OVERDUE],
            {"kind": "entity_type", "name": "invoice"},
            ACCEPT_INVOICE,
            INVOICE_BOTH_TAKEN,
            {"status": "accepted", "aliases": []},
        ),
    ],
)


@SET_WRITE
def test_the_flags_a_refusal_names_added_to_the_set_command_that_sent_the_write_let_it_register(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    before: list[dict[str, Any]],
    write: dict[str, Any],
    command: str,
    message: str,
    stored: dict[str, Any],
) -> None:
    asyncio.run(_registered_all(table, before))
    with pytest.raises(ValidationError) as refused:
        asyncio.run(_register(**write))
    assert refused.value.message == message
    named = SET_FLAGS.search(message)
    assert named is not None
    _cli_register(monkeypatch, tmp_path, capsys, f"{command} {named[1]}")
    [row] = [r for r in table.final() if r["name"] == write["name"]]
    assert {k: row[k] for k in stored} == stored


@SET_WRITE
async def test_the_aliases_a_refusal_names_sent_in_the_same_write_let_it_register(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    before: list[dict[str, Any]],
    write: dict[str, Any],
    command: str,
    message: str,
    stored: dict[str, Any],
) -> None:
    await _registered_all(table, before)
    with pytest.raises(ValidationError) as refused:
        await _register(**write)
    assert refused.value.message == message
    named = SENT_ALIASES.search(message)
    assert named is not None
    assert (await _register(**write, aliases=json.loads(named[1]))).registered
    [row] = [r for r in table.final() if r["name"] == write["name"]]
    assert {k: row[k] for k in stored} == stored


# `references` stored pending with `related_to` and `foo` as its only relation field, each
# held by another term.
BOTH_HELD: list[dict[str, Any]] = [
    {"name": "references", **ONLY_ALIAS, "aliases": ["related_to", "foo"], "status": "pending"},
    {"kind": "entity_type", "name": "Foo"},
    {"kind": "entity_type", "name": "RelatedTo"},
]
# `references` stored pending with `related_to` as its only relation field, and the
# accepted terms that hold that word: `RelatedTo` and `Related-To` both as their name
# (`Related-To` is accepted while `RelatedTo` is retired, and the restore of a term accepted
# before checks no name), `Citation` as two of its aliases, and `RelatedTo` as its name and
# its alias. A term holding the word twice counts once: its retire frees both.
STORED_PENDING: dict[str, Any] = {"name": "references", **ONLY_ALIAS, "status": "pending"}
HELD_TWICE: list[dict[str, Any]] = [
    STORED_PENDING,
    {"kind": "entity_type", "name": "RelatedTo"},
    {"kind": "entity_type", "name": "RelatedTo", "status": "tombstoned"},
    {"kind": "entity_type", "name": "Related-To"},
    {"kind": "entity_type", "name": "RelatedTo", "status": "accepted"},
]
CITATION_ALIASED_TWICE: dict[str, Any] = {
    "kind": "entity_type",
    "name": "Citation",
    "aliases": ["related to", "Related-To"],
}
RELATED_TO_ALIASED: dict[str, Any] = {
    "kind": "entity_type",
    "name": "RelatedTo",
    "aliases": ["related to"],
}
ALIASED_TWICE: list[dict[str, Any]] = [STORED_PENDING, CITATION_ALIASED_TWICE]
NAMED_AND_ALIASED: list[dict[str, Any]] = [STORED_PENDING, RELATED_TO_ALIASED]
SET_CITATION_COMMAND = "loom ontology set Citation --kind entity_type --namespace eng"
RETIRE_CITATION_COMMAND = "loom ontology retire Citation --kind entity_type --namespace eng"
# The same write without the alias registers. STORED_HELD_TWICE names the holder that sorts
# first; STORED_ALIASED_TWICE also names the retire of `Citation`, which alone holds the word.
STORED_REMOVED = (
    "remove the alias from references in the same write: in Structure, or by sending `aliases: []`"
)
STORED_HELD_TWICE = (
    "Not registered: references would serve its stored alias related_to, which is already "
    f"the name of entity type Related-To; {STORED_REMOVED}."
)
STORED_ALIASED_TWICE = (
    "Not registered: references would serve its stored alias related_to, which is already "
    f"an alias of entity type Citation; {STORED_REMOVED}; or retire Citation: in Structure, "
    f"or with `{RETIRE_CITATION_COMMAND}`."
)
# `Unpaid Bills` folds as the alias `unpaid bill` of the entity type `invoice`, so the
# command that retires it names `invoice` too.
INVOICE_NOTED = "also matches: invoice (pending)\n"
# `Citation` stored pending with the alias `related_to`, then `references` stored holding
# that alias. Stored with only a description, `references` follows the seed and serves its
# `related_to`; removing that alias copies the seed's other relation fields, so the message
# names the removal. Stored with `inverse` and `from_types` cleared, the seed's alias it
# copied is its only relation field: without it `references` follows the seed, which serves
# `related_to` again, so the message names the retire of `references` instead.
CITATION_PENDING: dict[str, Any] = {
    "kind": "entity_type",
    "name": "Citation",
    "aliases": ["related_to"],
    "status": "pending",
    "held": True,
}
SEED_FOLLOWED_BY_COPY: dict[str, Any] = {"name": "references", "description": "Ours."}
SEED_ALIAS_LEFT: dict[str, Any] = {"name": "references", "inverse": "", "from_types": []}
ACCEPT_CITATION: dict[str, Any] = {"kind": "entity_type", "name": "Citation"}
SET_REFERENCES_COMMAND = "loom ontology set references --kind relation_verb --namespace eng"
REMOVE_FROM_REFERENCES_COMMAND = f"{SET_REFERENCES_COMMAND} --remove-alias related_to"
# A seed relation is hidden, never retired.
HIDE_REFERENCES_COMMAND = "loom ontology hide references --kind relation_verb --namespace eng"
HIDE_REFERENCES = f"hide references in eng: in Structure, or with `{HIDE_REFERENCES_COMMAND}`"
CITATION_HELD = (
    "Not registered: Citation would serve its stored alias related_to, which is already an "
    "alias of relation references; remove the alias from Citation in the same write: in "
    "Structure, or by sending `aliases: []`, or, if `loom ontology set` sent this write, by "
    "adding `--remove-alias related_to` to that command; or "
)
CITATION_FREED = (
    f"{CITATION_HELD}remove the alias from references: in Structure, or with "
    f"`{REMOVE_FROM_REFERENCES_COMMAND}`."
)
CITATION_RETIRED = f"{CITATION_HELD}{HIDE_REFERENCES}."
# A term stored pending with the alias `cites`, then a relation stored with that alias as its
# only relation field, which follows its seed once it gives `cites` up. `blocks` then serves
# no alias and `references` serves the seed's `related_to`, so the message names the removal
# unless the term would serve `related_to` too, as its name or another alias, or a third
# term holds it, which refuses the removal: then it names the retire of `references`.
CITES_PENDING: dict[str, Any] = {**CITATION_PENDING, "aliases": ["cites"]}
CITES_TWICE_PENDING: dict[str, Any] = {**CITATION_PENDING, "aliases": ["cites", "related_to"]}
RELATED_TO_CITES_PENDING: dict[str, Any] = {**CITES_PENDING, "name": "RelatedTo"}
# Registered, it accepts `RelatedTo`, the pending one or a new one.
RELATED_TO: dict[str, Any] = {"kind": "entity_type", "name": "RelatedTo"}
BLOCKS_ONLY_ALIAS: dict[str, Any] = {
    "name": "blocks",
    "inverse": "",
    "from_types": [],
    "to_types": [],
    "aliases": ["cites"],
}
REFERENCES_ONLY_CITES: dict[str, Any] = {**SEED_ALIAS_LEFT, "aliases": ["cites"]}
REMOVE_FROM_BLOCKS_COMMAND = (
    "loom ontology set blocks --kind relation_verb --namespace eng --remove-alias cites"
)
REMOVE_CITES_FROM_REFERENCES_COMMAND = f"{SET_REFERENCES_COMMAND} --remove-alias cites"


def _cites_held(name: str, holder: str, rest: str, fix: str) -> str:
    """The refusal of the alias `cites`, stored by the term `name` and held by `holder`, a
    kind and a name: the same write sending `rest`, then `fix`."""
    return (
        f"Not registered: {name} would serve its stored alias cites, which is already an alias "
        f"of {holder}; remove the alias from {name} in the same write: in Structure, "
        f"or by sending `aliases: {rest}`, or, if `loom ontology set` sent this write, by "
        f"adding `--remove-alias cites` to that command; or {fix}."
    )


CITES_FREED = _cites_held(
    "Citation",
    "relation blocks",
    "[]",
    f"remove the alias from blocks: in Structure, or with `{REMOVE_FROM_BLOCKS_COMMAND}`",
)
REFERENCES_CITES_FREED = _cites_held(
    "Citation",
    "relation references",
    "[]",
    "remove the alias from references: in Structure, or with "
    f"`{REMOVE_CITES_FROM_REFERENCES_COMMAND}`",
)
REFERENCES_CITES_RETIRED = _cites_held("Citation", "relation references", "[]", HIDE_REFERENCES)
CITES_TWICE_RETIRED = _cites_held(
    "Citation", "relation references", '["related_to"]', HIDE_REFERENCES
)
RELATED_TO_CITES_RETIRED = _cites_held("RelatedTo", "relation references", "[]", HIDE_REFERENCES)


# A write refused for an alias it did not send, the command that has the term holding that
# alias give it up and what it prints on standard error, the refusal's message, and the
# alias the same write is refused for once that command ran: another one the write serves
# that another term holds, the same one when another word holds it too or the other term
# serves it again, or None when it registers. The message names the command only when it
# frees every alias the write serves that another term holds; in each case here whose
# message names it, the write then registers.
@pytest.mark.parametrize(
    ("before", "write", "command", "noted", "message", "then"),
    [
        (
            [INVOICE, UNPAID_BILLS],
            {"kind": "entity_type", "name": "invoice"},
            RETIRE_UNPAID_BILLS_COMMAND,
            INVOICE_NOTED,
            INVOICE_KEPT,
            None,
        ),
        (
            [INVOICE, UNPAID_BILLS, OVERDUE],
            {"kind": "entity_type", "name": "invoice"},
            RETIRE_UNPAID_BILLS_COMMAND,
            INVOICE_NOTED,
            INVOICE_BOTH_TAKEN,
            "overdue",
        ),
        (
            BOTH_HELD,
            {"name": "references", "inverse": "", "status": "accepted"},
            RETIRE_RELATED_TO_COMMAND,
            "",
            STORED_BOTH_LAST,
            "foo",
        ),
        (
            HELD_TWICE,
            {"name": "references", "inverse": "cited_by"},
            "loom ontology retire Related-To --kind entity_type --namespace eng",
            "also matches: RelatedTo (accepted)\n",
            STORED_HELD_TWICE,
            "related_to",
        ),
        (
            ALIASED_TWICE,
            {"name": "references", "inverse": "cited_by"},
            f"{SET_CITATION_COMMAND} --remove-alias 'related to'",
            "",
            STORED_ALIASED_TWICE,
            "related_to",
        ),
        (
            ALIASED_TWICE,
            {"name": "references", "inverse": "cited_by"},
            RETIRE_CITATION_COMMAND,
            "",
            STORED_ALIASED_TWICE,
            None,
        ),
        (
            NAMED_AND_ALIASED,
            {"name": "references", "inverse": "cited_by"},
            RETIRE_RELATED_TO_COMMAND,
            "",
            STORED_KEPT,
            None,
        ),
        (
            [CITATION_PENDING, SEED_FOLLOWED_BY_COPY],
            ACCEPT_CITATION,
            REMOVE_FROM_REFERENCES_COMMAND,
            "",
            CITATION_FREED,
            None,
        ),
        (
            [CITATION_PENDING, SEED_ALIAS_LEFT],
            ACCEPT_CITATION,
            REMOVE_FROM_REFERENCES_COMMAND,
            "",
            CITATION_RETIRED,
            "related_to",
        ),
        (
            [CITATION_PENDING, SEED_ALIAS_LEFT],
            ACCEPT_CITATION,
            HIDE_REFERENCES_COMMAND,
            "",
            CITATION_RETIRED,
            None,
        ),
        (
            [CITES_PENDING, BLOCKS_ONLY_ALIAS],
            ACCEPT_CITATION,
            REMOVE_FROM_BLOCKS_COMMAND,
            "",
            CITES_FREED,
            None,
        ),
        (
            [CITES_PENDING, REFERENCES_ONLY_CITES],
            ACCEPT_CITATION,
            REMOVE_CITES_FROM_REFERENCES_COMMAND,
            "",
            REFERENCES_CITES_FREED,
            None,
        ),
        (
            [CITES_PENDING, REFERENCES_ONLY_CITES, RELATED_TO],
            ACCEPT_CITATION,
            HIDE_REFERENCES_COMMAND,
            "",
            REFERENCES_CITES_RETIRED,
            None,
        ),
        (
            [CITES_TWICE_PENDING, REFERENCES_ONLY_CITES],
            ACCEPT_CITATION,
            REMOVE_CITES_FROM_REFERENCES_COMMAND,
            "",
            CITES_TWICE_RETIRED,
            "related_to",
        ),
        (
            [RELATED_TO_CITES_PENDING, REFERENCES_ONLY_CITES],
            RELATED_TO,
            HIDE_REFERENCES_COMMAND,
            "",
            RELATED_TO_CITES_RETIRED,
            None,
        ),
    ],
)
def test_a_refusal_names_the_fix_on_another_term_only_when_it_frees_every_held_alias(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    before: list[dict[str, Any]],
    write: dict[str, Any],
    command: str,
    noted: str,
    message: str,
    then: str | None,
) -> None:
    asyncio.run(_registered_all(table, before))
    with pytest.raises(ValidationError) as refused:
        asyncio.run(_register(**write))
    assert refused.value.message == message
    assert (f"`{command}`" in message) == (then is None)
    _cli_register(monkeypatch, tmp_path, capsys, command, noted)
    if then is None:
        assert asyncio.run(_register(**write)).registered
        return
    with pytest.raises(ValidationError) as refused:
        asyncio.run(_register(**write))
    assert refused.value.extra["alias"] == then


# The refusal of a new entity type `RelatedTo`, whose name the seed relation `references`
# holds as its alias `related_to`, names the hide that frees it. Removing the alias frees it
# too where `references` then copies the seed's other relation fields; where the alias is its
# only relation field, `references` then follows the seed, which serves `related_to` again.
RELATED_TO_NAME_HELD = (
    "Not registered: RelatedTo matches the same words as related_to, an alias of the seed "
    "relation references; hide references in eng with namespace.set_inherited_ontology "
    '{action: "hide"} if eng does not use it, or choose another name.'
)
# A term that holds the word as its name and as an alias is refused `name_taken`, which
# names its retire, and one holding it as two aliases is told its retire, as removing one
# frees nothing. With `related to` an alias of both `Citation` and `Source` (`Citation`
# retired while `Source` took it, then restored), neither removal frees it, so the refusal
# names the retire of `Citation`, as `name_taken` does for a name two terms hold, and then
# the removal from `Source`. With `related to` the name of `RelatedTo` and an alias of
# `Citation` (`RelatedTo` retired while `Citation` took it, then restored), the refusal is
# `name_taken` for `RelatedTo`, as a name comes before an alias, and then the removal from
# `Citation`.
RELATED_DASH_TO: dict[str, Any] = {"kind": "entity_type", "name": "Related-To"}
SET_RELATED_TO_COMMAND = "loom ontology set RelatedTo --kind entity_type --namespace eng"
RELATED_DASH_TO_NAME_TAKEN = (
    "Not registered: Related-To matches the same words as entity type RelatedTo; edit "
    f"RelatedTo instead, or retire it first: in Structure, or with `{SET_RELATED_TO_COMMAND}` "
    f"or `{RETIRE_RELATED_TO_COMMAND}`."
)
RELATED_TO_CITATION_RETIRED = (
    "Not registered: RelatedTo is already an alias of entity type Citation; edit Citation "
    f"instead, or retire it first: in Structure, or with `{SET_CITATION_COMMAND}` or "
    f"`{RETIRE_CITATION_COMMAND}`."
)
# `references` hidden, so that the entity types below may hold its alias `related_to`.
HIDDEN_REFERENCES: dict[str, Any] = {"hide": "references"}
ALIASED_BY_TWO: list[dict[str, Any]] = [
    {"kind": "entity_type", "name": "Citation", "aliases": ["related to"]},
    {"kind": "entity_type", "name": "Citation", "status": "tombstoned"},
    {"kind": "entity_type", "name": "Source", "aliases": ["related to"]},
    {"kind": "entity_type", "name": "Citation", "status": "accepted"},
]
RELATED_TO_SOURCE_FREED = (
    "Not registered: RelatedTo is already an alias of entity type Source; edit Source instead, "
    "or remove that alias from it first: in Structure, or with `loom ontology set Source "
    "--kind entity_type --namespace eng` (add `--remove-alias 'related to'` to remove it)."
)
NAMED_AND_ALIASED_APART: list[dict[str, Any]] = [
    RELATED_TO,
    {**RELATED_TO, "status": "tombstoned"},
    {"kind": "entity_type", "name": "Citation", "aliases": ["related to"]},
    {**RELATED_TO, "status": "accepted"},
]
RELATED_DASH_TO_CITATION_FREED = (
    "Not registered: Related-To is already an alias of entity type Citation; edit Citation "
    f"instead, or remove that alias from it first: in Structure, or with `{SET_CITATION_COMMAND}` "
    "(add `--remove-alias 'related to'` to remove it)."
)
CITATION_NOTED = "also matches: Citation (accepted)\n"


# The terms stored before, the new term, its refusal, the command run and what it prints on
# standard error, and the new term's refusal after it, None when it registers.
@pytest.mark.parametrize(
    ("before", "write", "message", "command", "noted", "then"),
    [
        (
            [SEED_FOLLOWED_BY_COPY],
            RELATED_TO,
            RELATED_TO_NAME_HELD,
            REMOVE_FROM_REFERENCES_COMMAND,
            "",
            None,
        ),
        (
            [SEED_ALIAS_LEFT],
            RELATED_TO,
            RELATED_TO_NAME_HELD,
            HIDE_REFERENCES_COMMAND,
            "",
            None,
        ),
        (
            [SEED_ALIAS_LEFT],
            RELATED_TO,
            RELATED_TO_NAME_HELD,
            REMOVE_FROM_REFERENCES_COMMAND,
            "",
            RELATED_TO_NAME_HELD,
        ),
        (
            [HIDDEN_REFERENCES, RELATED_TO_ALIASED],
            RELATED_DASH_TO,
            RELATED_DASH_TO_NAME_TAKEN,
            RETIRE_RELATED_TO_COMMAND,
            "",
            None,
        ),
        (
            [HIDDEN_REFERENCES, CITATION_ALIASED_TWICE],
            RELATED_TO,
            RELATED_TO_CITATION_RETIRED,
            RETIRE_CITATION_COMMAND,
            "",
            None,
        ),
        (
            [HIDDEN_REFERENCES, *ALIASED_BY_TWO],
            RELATED_TO,
            RELATED_TO_CITATION_RETIRED,
            RETIRE_CITATION_COMMAND,
            "",
            RELATED_TO_SOURCE_FREED,
        ),
        (
            [HIDDEN_REFERENCES, *NAMED_AND_ALIASED_APART],
            RELATED_DASH_TO,
            RELATED_DASH_TO_NAME_TAKEN,
            RETIRE_RELATED_TO_COMMAND,
            CITATION_NOTED,
            RELATED_DASH_TO_CITATION_FREED,
        ),
    ],
)
def test_a_name_another_term_holds_as_an_alias_is_told_the_fix_that_frees_it(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    before: list[dict[str, Any]],
    write: dict[str, Any],
    message: str,
    command: str,
    noted: str,
    then: str | None,
) -> None:
    asyncio.run(_registered_all(table, before))
    with pytest.raises(ValidationError) as refused:
        asyncio.run(_register(**write))
    assert refused.value.message == message
    _cli_register(monkeypatch, tmp_path, capsys, command, noted)
    if then is None:
        assert asyncio.run(_register(**write)).registered
        return
    with pytest.raises(ValidationError) as refused:
        asyncio.run(_register(**write))
    assert refused.value.message == then


# `foo` spells the seed's alias `related_to` as its inverse, which no relation spells while
# `references` holds only `cites`; without `cites`, `references` follows the seed and spells
# it too, so the definition check refuses that removal. `Zine`, retired while `Paper` took
# its alias `article` and then restored (a restore checks no word), holds `article` beside
# `Paper`, so the name check refuses the removal of `cites` from `Paper`.
FOO_SPELLS_RELATED_TO: dict[str, Any] = {"name": "foo", "inverse": "related_to"}
CITES_TERM: dict[str, Any] = {"kind": "entity_type", "name": "Cites"}
CITES_NAME_RETIRED = (
    "Not registered: Cites matches the same words as cites, an alias of the seed relation "
    "references; hide references in eng with namespace.set_inherited_ontology "
    '{action: "hide"} if eng does not use it, or choose another name.'
)
PAPER_BESIDE_ZINE: list[dict[str, Any]] = [
    {"kind": "entity_type", "name": "Zine", "aliases": ["article"]},
    {"kind": "entity_type", "name": "Zine", "status": "tombstoned"},
    {"kind": "entity_type", "name": "Paper", "aliases": ["cites", "article"]},
    {"kind": "entity_type", "name": "Zine", "status": "accepted"},
]
RETIRE_PAPER_COMMAND = "loom ontology retire Paper --kind entity_type --namespace eng"
PAPER_CITES_RETIRED = _cites_held(
    "Citation",
    "entity type Paper",
    "[]",
    f"retire Paper: in Structure, or with `{RETIRE_PAPER_COMMAND}`",
)


# The aliases `loom ontology set --remove-alias cites` sends for `references` and `Paper`.
REFERENCES_WITHOUT_CITES: dict[str, Any] = {"name": "references", "aliases": []}
PAPER_WITHOUT_CITES: dict[str, Any] = {
    "kind": "entity_type",
    "name": "Paper",
    "aliases": ["article"],
}


# The terms stored before, the write, its refusal, the register that removes the word from
# the term holding it, the reason that register is refused for, and the retire of that term,
# after which the write registers.
@pytest.mark.parametrize(
    ("before", "write", "message", "remove", "reason", "retire"),
    [
        (
            [CITES_PENDING, REFERENCES_ONLY_CITES, FOO_SPELLS_RELATED_TO],
            ACCEPT_CITATION,
            REFERENCES_CITES_RETIRED,
            REFERENCES_WITHOUT_CITES,
            "relation_alias_conflict",
            HIDE_REFERENCES_COMMAND,
        ),
        (
            [REFERENCES_ONLY_CITES, FOO_SPELLS_RELATED_TO],
            CITES_TERM,
            CITES_NAME_RETIRED,
            REFERENCES_WITHOUT_CITES,
            "relation_alias_conflict",
            HIDE_REFERENCES_COMMAND,
        ),
        (
            [CITES_PENDING, *PAPER_BESIDE_ZINE],
            ACCEPT_CITATION,
            PAPER_CITES_RETIRED,
            PAPER_WITHOUT_CITES,
            "alias_taken",
            RETIRE_PAPER_COMMAND,
        ),
    ],
)
def test_a_removal_its_own_checks_refuse_is_not_named(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    before: list[dict[str, Any]],
    write: dict[str, Any],
    message: str,
    remove: dict[str, Any],
    reason: str,
    retire: str,
) -> None:
    asyncio.run(_registered_all(table, before))
    with pytest.raises(ValidationError) as refused:
        asyncio.run(_register(**write))
    assert refused.value.message == message
    with pytest.raises(ValidationError) as removal:
        asyncio.run(_register(**remove))
    assert removal.value.extra["reason"] == reason
    _cli_register(monkeypatch, tmp_path, capsys, retire)
    assert asyncio.run(_register(**write)).registered


# `rates`, stored by a later build in a form this build cannot parse, holds the alias `cites`.
# A register of `rates` that sends fewer than all seven relation fields is refused
# `relation_unreadable`, so neither `loom ontology set rates` nor `loom ontology retire rates`
# frees a word it holds, and no refusal names one: the refusal of the alias `cites` that
# `Citation` stores names only the fix on `Citation`, and those of the names `Cites` and
# `Rate` name no command.
UNREADABLE_RATES = _stored("rates", authority_class="absolute", aliases=["cites"])
CITATION_HELD_BY_UNREADABLE = (
    "Not registered: Citation would serve its stored alias cites, which is already an alias "
    "of relation rates; remove the alias from Citation in the same write: in Structure, or by "
    "sending `aliases: []`, or, if `loom ontology set` sent this write, by adding "
    "`--remove-alias cites` to that command."
)
UNREADABLE_RATES_REFUSALS = (
    (
        ACCEPT_CITATION,
        CITATION_HELD_BY_UNREADABLE,
        {"reason": "alias_taken", "field": "aliases[0]", "alias": "cites"},
    ),
    (
        CITES_TERM,
        "Not registered: Cites matches the same words as an alias of relation rates, whose "
        "stored relation fields this server cannot read; register another name, or change "
        "rates once every server runs a build that reads them.",
        {"reason": "alias_taken", "field": "name"},
    ),
    (
        {"kind": "entity_type", "name": "Rate"},
        "Not registered: Rate matches the same words as the name of relation rates, whose "
        "stored relation fields this server cannot read; register another name, or change "
        "rates once every server runs a build that reads them.",
        {"reason": "name_taken", "field": "name"},
    ),
)


async def test_no_refusal_names_a_command_on_a_relation_this_build_cannot_read(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(**CITES_PENDING)
    await table.ch.insert("loom.namespace_ontology", [UNREADABLE_RATES])
    for write, message, detail in UNREADABLE_RATES_REFUSALS:
        with pytest.raises(ValidationError) as refused:
            await _register(**write)
        assert refused.value.message == message
        assert refused.value.extra == {**detail, "other": "rates", "other_kind": "relation_verb"}
    for fields in ({"aliases": []}, {"status": "tombstoned"}):
        with pytest.raises(ValidationError) as refused:
            await _register(name="rates", **fields)
        assert refused.value.extra["reason"] == "relation_unreadable"


async def test_a_name_refusal_names_a_relation_this_build_cannot_read_before_a_readable_holder(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """`Paper` sorts before `rates` and holds `cites` too, but retiring it would not free the
    name on this server, so the refusal names `rates`."""
    await _register(kind="entity_type", name="Paper", aliases=["cites"])
    await table.ch.insert("loom.namespace_ontology", [UNREADABLE_RATES])
    _, message, detail = UNREADABLE_RATES_REFUSALS[1]
    with pytest.raises(ValidationError) as refused:
        await _register(**CITES_TERM)
    assert refused.value.message == message
    assert refused.value.extra == {**detail, "other": "rates", "other_kind": "relation_verb"}


async def test_a_name_a_readable_term_holds_as_its_name_names_the_unreadable_relation(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """`rates` holds `cites` as an alias, so the refusal is `alias_taken` on it, not
    `name_taken` on the entity type `Cites`, whose retire would leave the name held."""
    await _register(kind="entity_type", name="Cites")
    await table.ch.insert("loom.namespace_ontology", [UNREADABLE_RATES])
    with pytest.raises(ValidationError) as refused:
        await _register(kind="entity_type", name="CITES")
    assert refused.value.extra == {
        "reason": "alias_taken",
        "field": "name",
        "other": "rates",
        "other_kind": "relation_verb",
    }


async def test_the_list_the_names_filter_and_a_register_read_the_same_aliases(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # Rows of every kind, two as a later build may store them: an attribute with aliases,
    # and a relation whose fields this build cannot parse, which serves its stored aliases.
    later = [
        _stored("closes", authority_class="absolute", aliases=["shuts"]),
        _stored("severity", kind="attribute", aliases=["sev"]),
    ]
    await table.ch.insert("loom.namespace_ontology", later)
    await _entity(name="order", aliases=["purchase order"])
    await _register(name="references", description="Ours.")
    listed = {e.name: e.aliases for e in await _list(status=None)}
    for name, alias, spelling in (
        ("order", "purchase order", "Purchase-Orders"),
        ("references", "related_to", "RelatedTo"),
        ("closes", "shuts", "Shut"),
        ("severity", "sev", "SEV"),
        # a seed relation the namespace stores no row of
        ("backport_of", "backports", "Backport"),
    ):
        assert listed[name] == [alias]
        found = await _list(names=[spelling], status=None)
        assert [e.name for e in found] == [name]
        with pytest.raises(ValidationError) as refused:
            await _entity(name=spelling)
        assert (refused.value.extra["reason"], refused.value.extra["other"]) == (
            "alias_taken",
            name,
        )


async def test_a_new_or_changed_description_over_the_cap_is_refused(
    table: Ontology, fleet: list[int]
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _entity(name="customer", description="x" * 4001)
    assert refused.value.message == (
        "Not registered: a description holds at most 4000 characters; this one has 4001."
    )
    assert refused.value.extra == {"reason": "description_too_long", "count": 4001}
    assert (await _entity(name="customer", description="x" * 4000)).registered


async def test_retiring_an_entry_whose_stored_description_is_over_the_cap(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    long = "y" * 6000
    row = _stored("customer", kind="entity_type", description=long, ever_accepted=1)
    await table.ch.insert("loom.namespace_ontology", [row])
    for status in ("tombstoned", "accepted", "pending", "accepted"):
        clock[0] += timedelta(minutes=1)
        assert (await _entity(name="customer", description=long, status=status)).registered
    with pytest.raises(ValidationError) as refused:
        await _entity(name="customer", description=long + "z")
    assert refused.value.extra["reason"] == "description_too_long"


async def test_refs_the_writer_cannot_read_are_kept_and_counted(
    table: Ontology, fleet: list[int], clock: list[datetime], refs: Refs, ref_rows: RefRows
) -> None:
    hidden = f"{HIDDEN}:src/secret.py#Secret"
    row = _stored("customer", kind="entity_type", code_refs=[f"{READ}:a.py", hidden])
    await table.ch.insert("loom.namespace_ontology", [row])
    [entry] = await _list(kind="entity_type")
    assert (entry.code_refs, entry.code_refs_declared, entry.code_refs_hidden) == (
        ["acme/billing:a.py"],
        [f"{READ}:a.py"],
        1,
    )
    assert "secret" not in entry.model_dump_json()
    # A write replaces the refs it can read and keeps the others; a stored ref sent back is
    # handed to the resolver with the state of its live row ('' with none), which keeps
    # one that is not Missing unread.
    ref_rows.put(ref_row(f"{READ}:a.py", shown_state="changed"))
    clock[0] += timedelta(minutes=1)
    # The listed digest counts the hidden ref as the save's check does, so it saves.
    out = await _entity(
        name="customer",
        code_refs=[f"{READ}:a.py", "acme/billing:b.py"],
        if_match_sha256=entry.sha256,
    )
    assert refs.resolved[-1] == (
        [f"{READ}:a.py", "acme/billing:b.py"],
        {f"{READ}:a.py": "changed", hidden: ""},
    )
    assert table.final()[0]["code_refs"] == [f"{READ}:a.py", f"{READ}:b.py", hidden]
    assert out.entry is not None and out.entry.code_refs_hidden == 1
    # Clearing the refs it can read keeps the hidden one.
    clock[0] += timedelta(minutes=1)
    await _entity(name="customer", code_refs=[])
    assert table.final()[0]["code_refs"] == [hidden]
    # The count holds the hidden refs too.
    clock[0] += timedelta(minutes=1)
    with pytest.raises(ValidationError) as refused:
        await _entity(name="customer", code_refs=[f"acme/billing:{i}.py" for i in range(8)])
    assert refused.value.message == (
        "Not registered: at most 8 code refs; this term would hold 9, 1 of them in "
        "repositories you cannot read."
    )
    assert refused.value.extra == {"reason": "code_refs_max", "count": 9, "hidden": 1}


async def test_an_unread_registry_lists_every_ref_as_hidden(
    table: Ontology, fleet: list[int], refs: Refs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.domain.index.repos import RegistryUnread

    row = _stored("customer", kind="entity_type", code_refs=[f"{READ}:a.py"])
    await table.ch.insert("loom.namespace_ontology", [row])

    def unread(_org: str) -> dict[str, Any]:
        raise RegistryUnread("down")

    monkeypatch.setattr(onto, "repositories_by_id", unread)
    [entry] = await _list(kind="entity_type")
    assert (entry.code_refs, entry.code_refs_hidden) == ([], 1)


async def test_a_grant_read_that_failed_lists_its_ref_as_hidden_and_says_so(
    table: Ontology, fleet: list[int], refs: Refs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ref may be one the caller reads: a client that sends the list back must know
    it is short, as when the registry is unread."""
    from server.auth import fail_closed
    from server.core import request_work
    from server.observability import degradations

    row = _stored("customer", kind="entity_type", code_refs=[f"{READ}:a.py"])
    await table.ch.insert("loom.namespace_ontology", [row])

    async def unverified(_org: str, _ids: Any) -> frozenset[str]:
        fail_closed.note_answered_unverified()
        return frozenset()

    monkeypatch.setattr(code_refs, "readable_repo_ids", unverified)
    degradations.begin()
    with request_work.bind(request_work.begin()):
        [entry] = await _list(kind="entity_type")
    assert (entry.code_refs, entry.code_refs_hidden) == ([], 1)
    assert degradations.current() == ["identity: repo_gate_unverified"]


async def test_the_audit_digests_the_refs_without_naming_them(
    table: Ontology, fleet: list[int], clock: list[datetime], refs: Refs
) -> None:
    hidden = f"{HIDDEN}:src/secret.py"
    row = _stored("customer", kind="entity_type", code_refs=[f"{READ}:a.py", hidden])
    await table.ch.insert("loom.namespace_ontology", [row])
    clock[0] += timedelta(minutes=1)
    input = NamespaceRegisterOntologyInput(
        org="acme", namespace="eng", kind="entity_type", name="customer", usage_notes="Notes."
    )
    out = await onto.handle_namespace_register_ontology(input)
    subject = onto.register_audit_subject(input, out.model_dump())
    before, after = subject["before"], subject["after"]
    assert before["code_refs_sha256"] == after["code_refs_sha256"]
    assert (after["code_refs_count"], after["usage_notes_chars"]) == (2, len("Notes."))
    assert "usage_notes_sha256" not in before and "usage_notes_sha256" not in after
    text = repr(subject)
    assert "a.py" not in text and "secret" not in text and "Notes." not in text


async def test_the_relation_map_holds_the_accepted_verbs_in_their_stored_form(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="depends_on", transitive=True, inverse="needed_by")
    await _register(name="part_of", transitive=True, status="pending")
    await _register(name="blocks")
    # A seed relation's row reaches the map only while memory facts use it.
    assert "blocks" not in (await onto.load_snapshot("acme", "eng")).relation_map.defs
    await _inherited("use_for_memory_facts", name="blocks")
    rmap = (await onto.load_snapshot("acme", "eng")).relation_map
    assert dict(rmap.by_stored) == {
        "depend_on": ("depends_on", False),
        "need_by": ("depends_on", True),
        # a namespace entry of a seed name takes the seed's spellings
        "block": ("blocks", False),
        "block_by": ("blocks", True),
    }
    assert rmap.defs["depends_on"].transitive and not rmap.defs["blocks"].transitive
    # The other readers of the snapshot answer as before.
    offerable = (await onto.load_snapshot("acme", "eng")).offerable
    assert offerable.verbs == ("blocks", "depends_on")
    index = await onto.load_relations("acme", "eng")
    assert index.relations["depends_on"].transitive and not index.relations["blocks"].transitive
    # A relation field sent later keeps the flag.
    clock[0] += timedelta(minutes=1)
    await _register(name="depends_on", inverse="required_by")
    assert table.final()[1]["transitive"] == 1


async def test_a_seed_relation_reaches_the_relation_map_only_while_memory_facts_use_it(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    snapshot = await onto.load_snapshot("acme", "eng")
    assert "caused_by" in snapshot.relations.relations  # links read the seed
    assert not snapshot.relation_map.by_stored
    await _register(name="caused_by", cardinality="one")
    following = await onto.load_snapshot("acme", "eng")
    assert not following.relation_map.by_stored and following.cold
    assert following.relations.relations["caused_by"].status == "accepted"
    await _inherited("use_for_memory_facts", name="caused_by")
    rmap = (await onto.load_snapshot("acme", "eng")).relation_map
    assert rmap.resolve("caus") == relation_map.Resolved(  # `causes` as stored
        "caused_by", "causes", is_inverse=True, via="inverse"
    )


async def test_the_snapshot_holds_the_types_and_verb_states_a_write_is_noted_against(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    assert (await onto.load_snapshot("acme", "eng")).cold
    await _register(kind="entity_type", name="service", aliases=["svc"])
    await _register(kind="entity_type", name="vendor", status="pending")
    await _register(name="renews_on", status="pending", aliases=["renewed_on"])
    await _register(name="owned_by", status="tombstoned")
    snapshot = await onto.load_snapshot("acme", "eng")
    # An accepted type warms the namespace, though it accepts no verb.
    assert not snapshot.cold and not snapshot.relation_map.defs
    assert snapshot.types.resolve("SVC") == TypeLookup("accepted", "service")
    assert snapshot.types.resolve("vendors") == TypeLookup("pending", "vendor")
    # By the spelling's key or its stored form, the name's or an alias's.
    states = [
        snapshot.relation_state(v, lemma_relation(v))
        for v in ("Renews On", "renewed", "owned by", "owns")
    ]
    assert states == ["pending", None, "retired", None]
    assert snapshot.relation_state("renewed on", lemma_relation("renewed on")) == "pending"
    # The stored form is the caller's, not stemmed again.
    assert snapshot.relation_state("zz", lemma_relation("renews on")) == "pending"


async def test_a_verb_state_is_read_by_key_and_by_stored_form_apart(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # Fails when one map holds both kinds of key: "found by" keys as `found_by`, the
    # stored form of "founded by", and is stored as `find_by`, another verb.
    await _register(name="founded_by", status="pending")
    eng = await onto.load_snapshot("acme", "eng")
    assert eng.relation_state("found by", lemma_relation("found by")) is None
    assert eng.relation_state("Founded By", lemma_relation("Founded By")) == "pending"
    # The other way round: "founded by" is stored as `found_by`, the key of "found by".
    await _register(namespace="ops", name="found_by", status="pending")
    ops = await onto.load_snapshot("acme", "ops")
    assert ops.relation_state("founded by", lemma_relation("founded by")) is None
    assert ops.relation_state("found by", lemma_relation("found by")) == "pending"


async def test_an_unread_snapshot_leaves_a_write_unnoted_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(org: str, namespace: str) -> onto.OntologySnapshot:
        raise RuntimeError("TIMEOUT")

    monkeypatch.setattr(onto, "load_snapshot", down)
    with onto.degradations.scoped() as noted:
        # A write's handler and its triple projection each read the snapshot: the answer
        # names the unread vocabulary once.
        assert await onto.snapshot_or_none("acme", "eng") is None
        assert await onto.snapshot_or_none("acme", "eng") is None
    assert noted == ["identity: ontology_unread (RuntimeError)"]


async def test_a_declared_cardinality_covers_the_verbs_aliases_in_their_stored_form(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # `founded_by` is stored `found_by`, which a stem of it again would turn to `find_by`.
    await _register(name="founded_by", cardinality="one", aliases=["started_by"])
    await _register(name="manages", cardinality="many", inverse="managed_by")
    assert await onto.load_relation_cardinality("acme", "eng") == {
        "found_by": "one",
        "start_by": "one",
        "manag": "many",
    }


async def test_an_entry_of_a_seed_name_declares_its_cardinality_for_the_seeds_aliases(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # An entry with no relation field takes the seed's aliases, so `references` covers
    # the `related_to` facts tracker rows store; its inverse `referenced_by` declares none.
    await _register(name="references", cardinality="one")
    assert await onto.load_relation_cardinality("acme", "eng") == {}
    await _inherited("use_for_memory_facts", name="references")
    assert await onto.load_relation_cardinality("acme", "eng") == {
        "refer": "one",
        "relat_to": "one",
    }


async def test_a_fresh_snapshot_read_sees_another_replicas_registration(
    table: Ontology,
) -> None:
    # Fails when a check that must see every registration, such as the one that keeps a
    # spec from giving a bound operation an audience, is served this process's cache.
    assert "renews_on" not in (await onto.load_snapshot("acme", "eng")).relations.relations
    # Another replica's register: this process's cached snapshot is not dropped.
    await table.ch.insert("loom.namespace_ontology", [_stored("renews_on")])
    assert "renews_on" not in (await onto.load_snapshot("acme", "eng")).relations.relations
    assert "renews_on" in (await onto.load_snapshot("acme", "eng", fresh=True)).relations.relations


async def test_a_stored_form_two_verbs_claim_is_logged_once_per_snapshot_build(
    table: Ontology, fleet: list[int], clock: list[datetime], caplog: pytest.LogCaptureFixture
) -> None:
    # Fails when the declarations a collision voids go unreported: the writer falls back
    # to its seed list for the form, and nothing else says so. Two verb drafts, each a
    # stored form, where `found_by` stems again to `find_by`.
    await _register(name="find_by", cardinality="one")
    # Stored before a register refused a spelling another verb's form holds.
    await table.ch.insert("loom.namespace_ontology", [_stored("found_by", cardinality="one")])
    with caplog.at_level(logging.WARNING, logger=onto.log.name):
        assert await onto.load_relation_cardinality("acme", "eng") == {}
        await onto.load_snapshot("acme", "eng")  # from the cache: no second line
    (line,) = [r.getMessage() for r in caplog.records if "relation_lemma_collision" in r.msg]
    assert line == (
        "relation_lemma_collision in acme/eng: the stored form find_by is claimed more than "
        "once, by find_by and found_by; it declares no cardinality and a closure over it is "
        "refused (forms left out: 1)"
    )


async def test_a_relation_this_build_cannot_read_declares_no_cardinality(
    table: Ontology,
) -> None:
    # What a later build's entry says is unknown here, as links read it, so the writer
    # takes its seed list for the verb, as when the ontology read fails.
    row = _stored("founded_by", authority_class="absolute", cardinality="one")
    await table.ch.insert("loom.namespace_ontology", [row])
    assert await onto.load_relation_cardinality("acme", "eng") == {}


async def test_transitive_alone_leaves_a_seed_name_on_the_seeds_relation_fields(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    assert not relations.RelationDef("x", transitive=True).has_relation_fields()
    await _register(name="parent_of", transitive=True)
    served = (await onto.load_relations("acme", "eng")).relations["parent_of"]
    seed = relations.seed_entry("parent_of")
    assert seed is not None and served.transitive
    assert (served.inverse, served.from_types) == (seed.inverse, seed.from_types)
    [listed] = [e for e in await _list(kind="relation_verb") if e.name == "parent_of"]
    assert listed.transitive and listed.inverse == seed.inverse


# --- the decision relations ---------------------------------------------------------


async def test_relation_fields_on_a_decision_relation_are_refused_and_nothing_is_stored(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(name="decided_in", inverse="decided_by")
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "relation_reserved",
        "name",
    )
    assert refused.value.message == (
        "Not registered: decided_in is a decision relation that Loom writes from decision "
        "lineage, so a namespace cannot give it relation fields. Register your relation under "
        "another name."
    )
    rule = {"path": [{"relation": "fixes", "direction": "out"}], "project": ""}
    with pytest.raises(ValidationError) as derived:
        await _register(name="revises", derived=rule)
    assert derived.value.extra["reason"] == "relation_reserved"
    assert table.ch.inserted("namespace_ontology") == []


async def test_a_decision_relations_row_is_stored_and_answered_as_stored(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when the register answers, and so audits, the seed entry in place of the row
    it stored, when the row takes the decision relation's fields, when the row reads as
    shadowed and so is offered to drop, or when memory facts read it before the namespace
    chooses that."""
    out = await _register(name="restates", description="A memory says another again.")
    [row] = table.final()
    assert (row["name"], row["inverse"], row["status"]) == ("restates", "", "follows")
    assert out.entry is not None and out.previous is not None
    assert (out.entry.origin, out.entry.reserved, out.entry.shadowed) == ("seed", True, False)
    assert (out.entry.description, out.entry.inverse) == ("A memory says another again.", "")
    assert (out.previous.origin, out.previous.inverse) == ("seed", "restated_by")
    assert out.previous.reserved and not out.previous.shadowed
    # The list answers the seed entry for the name.
    [seed] = await _list(names=["restates"])
    assert (seed.origin, seed.to_types, seed.shadowed) == ("seed", ["item:decision"], False)

    async def verbs() -> tuple[str, ...]:
        return (await onto.load_snapshot("acme", "eng")).offerable.verbs

    assert await verbs() == ()
    # Memory facts read the row once the namespace chooses it; links read the seed relation.
    clock[0] += timedelta(minutes=1)
    await _inherited("use_for_memory_facts", name="restates")
    assert await verbs() == ("restates",)
    index = await onto.load_relations("acme", "eng")
    assert index.relations["restates"] == relations.seed_entry("restates")
    subject = onto.register_audit_subject(
        NamespaceRegisterOntologyInput(
            org="acme", namespace="eng", kind="relation_verb", name="restates"
        ),
        out.model_dump(),
    )
    before, after = subject["before"], subject["after"]
    assert before["reserved"] and after["reserved"]
    assert after["description_chars"] == len("A memory says another again.")


async def test_the_list_serves_the_decision_relations_as_reserved_seed_entries(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    listed = {e.name: e for e in await _list(kind="relation_verb", status=None)}
    decision = ["decided_in", "supersedes", "restates", "revises"]
    assert [(listed[n].origin, listed[n].reserved, listed[n].shadowed) for n in decision] == [
        ("seed", True, False)
    ] * 4
    assert listed["decided_in"].inverse == "decided_from"
    assert listed["decided_in"].direction == "item->item:decision"
    assert not listed["fixes"].reserved
    assert {e.name for e in await _list(origin="seed")} >= set(decision)


async def test_a_namespace_relation_of_a_decision_relations_name_reads_as_shadowed(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a row stored before the name was reserved is listed in place of the
    seed entry, or when a plain memory verb of the name or a retired row reads as
    shadowed."""
    await table.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("supersedes", inverse="replaced_by", to_types=["item"]),
            _stored("revises", description="A memory verb."),
            _stored("restates", inverse="said_again_by", status="tombstoned"),
        ],
    )

    async def served() -> dict[str, Any]:
        return {e.name: e for e in await _list(kind="relation_verb", status=None)}

    listed = await served()
    assert (listed["supersedes"].origin, listed["supersedes"].shadowed) == ("seed", True)
    assert listed["supersedes"].inverse == "superseded_by"
    assert not listed["revises"].shadowed and not listed["restates"].shadowed
    # Every row of a seed relation's name is the seed's term: none lists as the namespace's.
    assert [e.name for e in await _list(origin="namespace", status=None)] == []

    # Drop the copy as Structure does: follow, over the row's digest the list served, keeps
    # the row's status.
    assert listed["supersedes"].copy_of == "seed"
    clock[0] += timedelta(minutes=1)
    digest = listed["supersedes"].sha256
    assert (await _inherited("follow", name="supersedes", if_match_sha256=digest)).written
    newest = [r for r in table.final() if r["name"] == "supersedes"]
    assert [(r["status"], r["inverse"]) for r in newest] == [("accepted", "")]
    listed = await served()
    assert (listed["supersedes"].status, listed["supersedes"].shadowed) == ("accepted", False)
    # Giving it relation fields again is refused.
    clock[0] += timedelta(minutes=1)
    with pytest.raises(ValidationError) as again:
        await _register(name="supersedes", inverse="replaced_by")
    assert again.value.extra["reason"] == "relation_reserved"


async def test_a_namespace_relation_named_as_a_decision_relations_inverse_reads_as_shadowed(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a relation an earlier build stored under a decision relation's inverse,
    whose name links now read as the decision relation, keeps its other spellings or is
    listed with nothing to say so, or when its retire is refused for the spelling the
    seed now holds."""
    await table.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("revised_by", inverse="amended_by", aliases=["amends"]),
            _stored("restated_by", description="A memory verb."),
        ],
    )
    listed = {e.name: e for e in await _list(kind="relation_verb", status=None)}
    own = listed["revised_by"]
    assert (own.origin, own.reserved, own.shadowed) == ("namespace", False, True)
    assert not listed["restated_by"].shadowed and not listed["revises"].shadowed
    index = await onto.load_relations("acme", "eng")
    assert index.spellings["revised_by"] == ("revises", True)
    assert not {"amended_by", "amends"} & index.spellings.keys()

    clock[0] += timedelta(minutes=1)
    with pytest.raises(ValidationError) as edit:
        await _register(name="revised_by", description="Changed.")
    assert edit.value.extra["reason"] == "relation_alias_conflict"
    out = await _register(name="revised_by", status="tombstoned")
    assert out.entry is not None and (out.entry.status, out.entry.shadowed) == (
        "tombstoned",
        False,
    )
    [retired] = [e for e in await _list(status="tombstoned") if e.name == "revised_by"]
    assert retired.inverse == "amended_by"


async def test_a_relation_listing_a_decision_relations_spelling_reads_as_shadowed(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a relation an earlier build stored with a decision relation's inverse as
    its own inverse is listed with nothing to say so, keeps that inverse for links to it,
    or cannot be retired as Structure retires a row."""
    await table.ch.insert("loom.namespace_ontology", [_stored("amends", inverse="revised_by")])
    [own] = await _list(names=["amends"])
    assert (own.origin, own.reserved, own.shadowed, own.inverse) == (
        "namespace",
        False,
        True,
        "revised_by",
    )
    index = await onto.load_relations("acme", "eng")
    assert index.inverse_of("amends") == "" and index.spellings["revised_by"] == ("revises", True)

    clock[0] += timedelta(minutes=1)
    with pytest.raises(ValidationError) as edit:
        await _register(name="amends", description="Changed.")
    assert edit.value.extra["reason"] == "relation_alias_conflict"
    out = await _register(name="amends", status="tombstoned")
    assert out.entry is not None and (out.entry.status, out.entry.shadowed) == (
        "tombstoned",
        False,
    )
    clock[0] += timedelta(minutes=1)
    fixed = await _register(name="amends", inverse="amended_by")
    assert fixed.entry is not None and (fixed.entry.inverse, fixed.entry.shadowed) == (
        "amended_by",
        False,
    )


async def test_a_memory_verb_of_a_decision_relations_name_stays_transitive(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="supersedes", transitive=True)
    clock[0] += timedelta(minutes=1)
    await _inherited("use_for_memory_facts", name="supersedes")
    rmap = (await onto.load_snapshot("acme", "eng")).relation_map
    assert rmap.by_stored["supersed"] == ("supersedes", False)
    assert rmap.defs["supersedes"].transitive


async def test_a_decision_relations_row_lists_its_memory_facts_use_and_digest(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when the list answers the seed entry for a decision relation the namespace
    stores a row of: Use then reads as unused, and a change sent back with the digest
    the list served is refused as moved."""
    await _inherited("use_for_memory_facts", name="supersedes")
    [listed] = await _list(names=["supersedes"])
    assert (listed.origin, listed.reserved, listed.memory_facts, listed.memory_facts_own) == (
        "seed",
        True,
        True,
        True,
    )
    assert listed.sha256 != "absent" and listed.created_by == "admin@example.com"
    # Links read the seed's relation fields, which the row does not store.
    assert (listed.inverse, listed.to_types) == ("superseded_by", ["item:decision"])
    clock[0] += timedelta(minutes=1)
    stopped = await _inherited(
        "stop_using_for_memory_facts", name="supersedes", if_match_sha256=listed.sha256
    )
    assert stopped.written
    [listed] = await _list(names=["supersedes"])
    assert (listed.memory_facts, listed.memory_facts_own) == (False, True)
    assert listed.sha256 == stopped.entry.sha256


def test_the_cli_stops_memory_facts_use_of_a_decision_relation(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The command sends back the digest the list serves for the row Use stored.
    asyncio.run(_inherited("use_for_memory_facts", name="supersedes"))
    clock[0] += timedelta(minutes=1)
    command = "loom ontology set supersedes --no-memory-facts --namespace eng"
    _cli_register(monkeypatch, tmp_path, capsys, command)
    assert table.final()[0]["status"] == "unused"


async def test_a_decision_relations_retired_row_is_shown_again_and_never_hidden(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a row of a decision relation's name an earlier build retired, which
    reads hidden, cannot be shown, or when a decision relation can be hidden."""
    retired = _stored("restates", status="tombstoned", derived_json="")
    await table.ch.insert("loom.namespace_ontology", [retired])
    [listed] = await _list(names=["restates"], status=None)
    assert (listed.status, listed.hidden, listed.reserved) == ("tombstoned", True, True)
    clock[0] += timedelta(minutes=1)
    shown = await _inherited("show", name="restates", if_match_sha256=listed.sha256)
    assert shown.written and (shown.entry.status, shown.entry.hidden) == ("accepted", False)
    # Memory facts use it again, as before the retire.
    assert (await onto.load_snapshot("acme", "eng")).offerable.verbs == ("restates",)
    clock[0] += timedelta(minutes=1)
    with pytest.raises(ValidationError) as refused:
        await _inherited("hide", name="restates")
    assert refused.value.extra["reason"] == "relation_reserved"
    assert refused.value.message == (
        "Not changed: restates is a decision relation that Loom writes from decision lineage, "
        "so eng cannot hide it; it can drop a copy of its fields with follow, and choose its "
        "memory-facts use."
    )
    assert table.final()[0]["status"] == "accepted"


async def test_a_word_a_decision_relation_holds_is_refused_naming_no_hide(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a refusal over a decision relation tells the admin to hide it, which
    namespace.set_inherited_ontology refuses."""
    with pytest.raises(ValidationError) as name:
        await _entity(name="Supersedes")
    assert name.value.message == (
        "Not registered: Supersedes matches the same words as the seed relation supersedes, "
        "a decision relation that Loom writes from decision lineage, which eng cannot hide; "
        "choose another name."
    )
    assert name.value.extra == {
        "reason": "name_taken",
        "field": "name",
        "other_kind": "relation_verb",
        "other": "supersedes",
        "other_origin": "seed",
        "other_reserved": True,
    }
    with pytest.raises(ValidationError) as alias:
        await _entity(name="ruling", aliases=["revises"])
    assert alias.value.message == (
        "Not registered: alias revises is the name of the decision relation revises, which "
        "Loom writes from decision lineage and eng cannot hide; choose another alias."
    )
    assert alias.value.extra["other_reserved"] is True
    with pytest.raises(ValidationError) as status:
        await _register(name="decided_in", status="tombstoned")
    assert (status.value.extra["reason"], status.value.extra["action"]) == (
        "inherited_term",
        "hide",
    )
    assert status.value.message == (
        "Not registered: decided_in is a decision relation that Loom writes from decision "
        "lineage, which eng cannot hide, and a register does not change its status."
    )
    # A seed relation that is no decision relation keeps the hide that frees its name.
    with pytest.raises(ValidationError) as seed:
        await _entity(name="Blocks")
    assert "hide blocks" in seed.value.message and "other_reserved" not in seed.value.extra
    assert table.ch.inserted("namespace_ontology") == []


async def test_a_spelling_a_decision_relations_row_holds_is_refused_naming_no_hide(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a refusal over the spellings of a decision relation's row, which an
    earlier build stored with an alias, names a hide of it as the way out, or does not
    mark the holder `other_reserved`, which a client reads to name no hide."""
    # Removing the alias leaves the row an inverse, which a decision relation's name
    # refuses, so no command on the row frees the alias.
    legacy = {"inverse": "replaced_by", "aliases": ["related_to"], "derived_json": ""}
    await table.ch.insert("loom.namespace_ontology", [_stored("supersedes", **legacy)])
    # A save that follows the seed serves its alias, which the row holds as words.
    with pytest.raises(ValidationError) as words:
        await _register(name="references", description="Ours.")
    assert words.value.message == (
        "Not registered: references would serve the seed relation's alias related_to, which "
        "is already an alias of relation supersedes; remove the alias from references in the "
        "same write: in Structure, or by sending `aliases: []`, or, if `loom ontology set` "
        "sent this write, by adding `--remove-alias related_to` to that command."
    )
    # A copy that drops its own fields takes the seed's alias, whose stored form the row
    # holds while memory facts use it.
    copy = _stored("references", inverse="cited_by", derived_json="")
    await table.ch.insert("loom.namespace_ontology", [copy])
    clock[0] += timedelta(minutes=1)
    with pytest.raises(ValidationError) as form:
        await _register(name="references", inverse="")
    assert "; stop using supersedes for memory facts, or " in form.value.message
    assert "hide" not in form.value.message
    # The holder is marked as one no hide frees, as a name or alias refusal marks it.
    assert (form.value.extra["other"], form.value.extra["other_reserved"]) == ("supersedes", True)


async def test_a_seed_change_over_a_decision_relations_spelling_names_no_hide(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when namespace.set_inherited_ontology, refusing a change over a spelling a
    decision relation holds, names a hide of it as the way out."""
    await table.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("supersedes", status="pending", aliases=["related_to"], derived_json=""),
            _stored("mentions", status="tombstoned_follows", aliases=["restates"], derived_json=""),
        ],
    )
    with pytest.raises(ValidationError) as pending:
        await _inherited("use_for_memory_facts", name="references")
    assert pending.value.message == (
        "Not changed: references would store its alias related_to as supersedes does, a "
        "pending copy in eng; drop that copy with follow first, or keep references unused."
    )
    with pytest.raises(ValidationError) as words:
        await _inherited("show", name="mentions")
    assert words.value.message == (
        "Not changed: mentions would match the same words (restates) as the decision "
        "relation restates in eng, which is never hidden; keep mentions hidden."
    )


async def test_a_register_hands_its_rows_to_the_writer_only_when_its_refs_or_acceptance_change(
    table: Ontology, fleet: list[int], clock: list[datetime], refs: Refs, ref_rows: RefRows
) -> None:
    """Fails when a register that changes no row takes the repositories' leases, or when
    one whose refs or acceptance changed leaves out a code namespace a row lives in."""
    customer = f"{READ}:models/customer.py#Customer"
    await _entity(name="customer", code_refs=["acme/billing:models/customer.py#Customer"])
    assert ref_rows.writes == [("entity_type/customer", [customer], [f"code-{READ}"])]
    # Notes, aliases, the same status and the same refs sent back change no row.
    fields: dict[str, Any]
    for fields in (
        {"usage_notes": "The payer."},
        {"aliases": ["client"]},
        {"status": "accepted"},
        {"code_refs": [customer]},
    ):
        clock[0] += timedelta(seconds=5)
        await _entity(name="customer", **fields)
    assert len(ref_rows.writes) == 1
    # Retired: the rows follow, in the code namespace of each ref and of each live row.
    ref_rows.put(ref_row(customer, code_namespace="code-old"))
    clock[0] += timedelta(seconds=5)
    await _entity(name="customer", status="tombstoned")
    assert ref_rows.writes[-1] == ("entity_type/customer", [], [f"code-{READ}", "code-old"])
    # An entry that stores no ref, before or after, has no row to write.
    await _entity(name="invoice", usage_notes="A bill.")
    assert len(ref_rows.writes) == 2


class Lister:
    """Whether the lister is an admin of the namespace, and each time the list asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.admin = False
        self.asked: list[tuple[str, str, Role, bool]] = []
        monkeypatch.setattr(authz, "row_in_scope", self._row_in_scope)

    async def _row_in_scope(self, org: str, ns: str, role: Role, *, hides_answer: bool) -> bool:
        self.asked.append((org, ns, role, hides_answer))
        return self.admin


@pytest.fixture
def lister(monkeypatch: pytest.MonkeyPatch) -> Lister:
    return Lister(monkeypatch)


async def test_the_list_serves_each_ref_with_the_state_of_its_live_row(
    table: Ontology, refs: Refs, ref_rows: RefRows, lister: Lister
) -> None:
    """Fails when a ref reads another state than its live row's, when what changed is
    served for a ref that is not stale, when a reader who is not an admin is told a ref
    is unresolved, or when a ref in a repository the reader cannot read is named."""
    members = f"{READ}:models/customer.py#Customer"
    head = f"{READ}:models/customer.py#save"
    renamed = f"{READ}:models/a.py#load"
    unfound = f"{READ}:models/b.py#B"
    waiting = f"{READ}:models/c.py"
    secret = f"{HIDDEN}:src/secret.py#Secret"
    stored = [members, head, renamed, unfound, waiting, secret]
    row = _stored("customer", kind="entity_type", code_refs=stored)
    await table.ch.insert("loom.namespace_ontology", [row])
    ref_rows.put(
        ref_row(
            members,
            shown_state="changed",
            change_kind="members",
            last_change_commit="1" * 40,
            baseline_signature="class Customer:",
            checked_signature="class Customer:",
            members_before=["plan: str"],
            members_now=["tier: str"],
            confirmed_by="ann@example.com",
            confirmed_at=T0,
            confirmed_note="still the payer",
        ),
        ref_row(
            head,
            shown_state="changed",
            change_kind="signature",
            last_change_commit="2" * 40,
            baseline_signature="def save(self):",
            checked_signature="def save(self, force):",
        ),
        ref_row(renamed, shown_state="renamed", qualified_name="models.a::load_all"),
        ref_row(unfound, shown_state="unresolved"),
        ref_row(secret, shown_state="changed", code_namespace=f"code-{HIDDEN}"),
        # a row of a ref the entry no longer stores flags nothing
        ref_row(f"{READ}:models/old.py", shown_state="missing"),
    )
    [entry] = await _list(kind="entity_type")
    served = {r.declared: r for r in entry.refs}
    assert [r.declared for r in entry.refs] == stored[:-1]
    assert {d: r.state for d, r in served.items()} == {
        members: "changed",
        head: "changed",
        renamed: "renamed",
        unfound: "current",  # only an admin is told
        waiting: "pending",  # no row yet
    }
    assert (served[members].change, served[members].commit) == ("members", "1" * 40)
    assert (served[members].members_before, served[members].members_now) == (
        ["plan: str"],
        ["tier: str"],
    )
    assert (served[members].confirmed_by, served[members].confirmed_note) == (
        "ann@example.com",
        "still the payer",
    )
    assert (served[head].change, served[head].signature_before, served[head].signature_now) == (
        "signature",
        "def save(self):",
        "def save(self, force):",
    )
    assert served[renamed].now == "acme/billing:models/a.py#models.a::load_all"
    assert (served[unfound].change, served[unfound].commit, served[unfound].now) == ("", "", "")
    assert (entry.possibly_stale, entry.stale_hidden, entry.code_refs_hidden) == (True, True, 1)
    assert "secret" not in entry.model_dump_json()
    assert lister.asked == [("acme", "eng", Role.ADMIN, False)]
    lister.admin = True
    [entry] = await _list(kind="entity_type")
    assert [r.state for r in entry.refs if r.declared == unfound] == ["unresolved"]


async def test_a_list_with_no_unresolved_ref_asks_no_role_and_a_retired_entry_flags_nothing(
    table: Ontology, refs: Refs, ref_rows: RefRows, lister: Lister
) -> None:
    """Fails when the list asks for the reader's role with no unresolved ref to word, or
    when an entry that is not accepted is served states or flagged."""
    ref = f"{READ}:models/customer.py#Customer"
    await table.ch.insert(
        "loom.namespace_ontology",
        [
            _stored("customer", kind="entity_type", code_refs=[ref]),
            _stored("invoice", kind="entity_type", status="tombstoned", code_refs=[ref]),
        ],
    )
    ref_rows.put(ref_row(ref, shown_state="changed"))
    ref_rows.put(ref_row(ref, name="invoice", shown_state="missing"))
    customer, invoice = await _list(kind="entity_type", status=None)
    assert (customer.possibly_stale, [r.state for r in customer.refs]) == (True, ["changed"])
    assert (invoice.possibly_stale, invoice.refs) == (False, [])
    assert lister.asked == []


async def _listed(**fields: Any) -> Any:
    body = {"org": "acme", "namespace": "eng", **fields}
    return await onto.handle_namespace_list_ontology(NamespaceListOntologyInput(**body))


async def _applied(source: str, commit: str, at: datetime) -> None:
    await files_store.record(
        files_store.applied_row(
            "acme",
            "eng",
            source=source,
            commit=commit,
            plan_sha256="0" * 64,
            terms_written=2,
            applied_by="ci",
            applied_at=at,
        )
    )


async def test_the_list_serves_the_applied_files_latest_first(
    table: Ontology, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = datetime(2026, 1, 5, 12)
    await _applied("acme/shop:ontology.yaml", "aaa111", at)
    await _applied("acme/ops:ontology.yaml", "bbb222", at + timedelta(minutes=1))
    await _applied("acme/shop:ontology.yaml", "ccc333", at + timedelta(minutes=2))
    out = await _listed()
    assert [(f.source, f.commit, f.by, f.terms_written) for f in out.files] == [
        ("acme/shop:ontology.yaml", "ccc333", "ci", 2),
        ("acme/ops:ontology.yaml", "bbb222", "ci", 2),
    ]
    assert not out.files_truncated
    one = await _listed(files_source="acme/ops:ontology.yaml")
    assert [f.commit for f in one.files] == ["bbb222"]
    monkeypatch.setattr(files_store, "FILES_LISTED", 1)
    cut = await _listed()
    assert [f.commit for f in cut.files] == ["ccc333"] and cut.files_truncated


async def test_a_list_whose_files_were_not_read_says_so(
    table: Ontology, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import degradations

    async def unread(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise ConnectionError("down")

    monkeypatch.setattr(files_store, "files", unread)
    degradations.begin()
    out = await _listed()
    assert out.files == [] and out.entries
    assert degradations.current() == ["namespace.list_ontology: files_unread (ConnectionError)"]


async def test_a_filtered_list_counts_the_accepted_entity_types(table: Ontology) -> None:
    """Fails when a list filtered to another kind or status serves its extraction offer,
    or an entity type its warnings, without the accepted entity types the filter leaves
    out of its entries."""
    await _held(table, "customer", aliases=["client"])
    await _held(table, "account", aliases=["client"])
    await _held(table, "lead", status="pending")
    verbs = await _listed(kind="relation_verb")
    assert verbs.extraction is not None and verbs.extraction.types_accepted == 2
    pending = await _listed(status="pending")
    assert [e.name for e in pending.entries] == ["lead"]
    assert pending.extraction is not None and pending.extraction.types_accepted == 2
    types = await _listed(kind="entity_type")
    assert {e.name: [w.code for w in e.warnings] for e in types.entries} == {
        "account": ["alias_ambiguous"],
        "customer": ["alias_ambiguous"],
    }


async def test_a_list_with_counts_counts_every_accepted_entity_type(
    table: Ontology, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counts miss an accepted type the filter leaves out of the entries,
    or are read for a list that did not ask for them."""
    from server.memory.app import type_filter

    asked: list[tuple[str, str, list[str]]] = []

    async def counts(org: str, namespace: str, accepted: Any) -> dict[str, int]:
        asked.append((org, namespace, sorted(accepted)))
        return {"account": 0, "customer": 7}

    monkeypatch.setattr(type_filter, "type_counts", counts)
    await _held(table, "customer")
    await _held(table, "account")
    await _held(table, "lead", status="pending")
    out = await _listed(kind="entity_type", status="pending", counts=True)
    assert out.type_counts == {"account": 0, "customer": 7}
    assert asked == [("acme", "eng", ["account", "customer"])]
    assert (await _listed()).type_counts is None and len(asked) == 1


async def test_the_list_says_which_entries_agents_are_told(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 250)
    monkeypatch.setattr(settings, "vocabulary_entries_max", 5000)
    await _entity(name="customer", usage_notes="Excludes test accounts.")
    await _entity(name="invoice", usage_notes="Totals exclude tax.")
    await _entity(name="draft", usage_notes="Not yet.", status="pending")
    await _entity(name="plain", description="No notes, no refs.")
    out = await _listed(status=None, kind=None, origin="namespace")
    told = {e.name: e.delivered for e in out.entries}
    assert told == {"customer": True, "invoice": True, "draft": False, "plain": False}
    accepted = await _listed(origin="namespace")
    assert accepted.delivery is not None
    assert accepted.delivery.model_dump() == {"enabled": True, "deliverable": 2, "capped": 0}
    # past the cap, in kind and name order: the later one is not told
    monkeypatch.setattr(settings, "vocabulary_entries_max", 1)
    capped = await _listed(origin="namespace")
    assert {e.name: e.delivered for e in capped.entries} == {
        "customer": True,
        "invoice": False,
        "plain": False,
    }
    assert capped.delivery is not None and capped.delivery.capped == 1
    # a list of some entries checks no cap and says nothing of the namespace's delivery
    some = await _listed(kind="entity_type")
    assert some.delivery is None and all(e.delivered for e in some.entries if e.usage_notes)
    # delivery off: no entry is told
    monkeypatch.setattr(settings, "vocabulary_section_tokens", 0)
    off = await _listed(origin="namespace")
    assert off.delivery is not None and off.delivery.enabled is False
    assert not any(e.delivered for e in off.entries)


def _as(monkeypatch: pytest.MonkeyPatch, subject: str) -> None:
    """Make the following calls `subject`'s."""
    monkeypatch.setattr(auth_ctx, "current_auth", lambda: SimpleNamespace(subject=subject))


async def _read_term(kind: str, name: str) -> Any:
    [entry] = [e for e in await _list(status=None) if (e.kind, e.name) == (kind, name)]
    return entry


async def test_a_save_over_a_term_changed_since_it_was_read_is_refused_naming_who(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    out = await _entity(name="customer", description="Pays us.")
    read = await _read_term("entity_type", "customer")
    assert read.sha256 == out.sha256 == out.entry.sha256 and len(read.sha256) == 64
    _as(monkeypatch, "ann@example.com")
    clock[0] += timedelta(minutes=1)
    changed = await _entity(name="customer", description="Pays us.", usage_notes="Not test.")
    assert changed.previous.sha256 == read.sha256 != changed.sha256
    _as(monkeypatch, "bob@example.com")
    clock[0] += timedelta(minutes=12)
    with pytest.raises(PreconditionFailedError) as moved:
        await _entity(name="customer", description="Pays us yearly.", if_match_sha256=read.sha256)
    assert moved.value.message == (
        "customer changed since it was read: ann@example.com changed it 12 min ago; read it "
        "again or send the new sha256"
    )
    assert moved.value.extra == {
        "reason": "ontology_entry_moved",
        "current_sha256": changed.sha256,
        "changed_by": "ann@example.com",
        "changed_at": "2026-05-01T12:01:00.000Z",
    }
    assert [r["created_by"] for r in table.final()] == ["ann@example.com"]
    # The digest the refusal carries saves over the change.
    saved = await _entity(
        name="customer",
        description="Pays us yearly.",
        if_match_sha256=moved.value.extra["current_sha256"],
    )
    assert saved.written and table.final()[0]["usage_notes"] == "Not test."


async def test_a_term_the_namespace_sets_nothing_of_is_absent(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    blocks = await _read_term("relation_verb", "blocks")
    assert (blocks.origin, blocks.sha256) == ("seed", "absent")
    assert (await _entity(name="customer", if_match_sha256="absent")).written
    # A second create from the same read finds the term stored.
    with pytest.raises(PreconditionFailedError) as moved:
        await _entity(name="customer", status="pending", if_match_sha256="absent")
    assert moved.value.extra["reason"] == "ontology_entry_moved"
    # A save of a seed relation the namespace never stored creates its row.
    saved = await _register(name="blocks", description="Ours.", if_match_sha256="absent")
    assert saved.written and saved.previous.sha256 == "absent"


async def test_the_precondition_answers_a_landed_save_before_it_compares_the_digest(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    out = await _register(name="blocks", description="Ours.")
    stale = "0" * 64
    # The retry of a save that landed is answered, whatever digest it carries.
    again = await _register(name="blocks", description="Ours.", if_match_sha256=stale)
    assert (again.written, again.sha256, again.entry.sha256) == (False, out.sha256, out.sha256)
    assert again.previous == again.entry and len(table.ch.inserted("namespace_ontology")) == 1
    with pytest.raises(PreconditionFailedError) as moved:
        await _register(name="blocks", description="Mine.", if_match_sha256=stale)
    assert moved.value.extra["current_sha256"] == out.sha256
    assert len(table.ch.inserted("namespace_ontology")) == 1
    saved = await _register(name="blocks", description="Mine.", if_match_sha256=out.sha256)
    assert saved.written


async def test_a_save_over_a_seed_relation_hidden_since_it_was_read_is_told_who_hid_it(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a save sent before another admin hid the relation is refused
    `inherited_term` for the status it sends back, a show it never asked for, rather than
    told the relation changed since it was read."""
    read = await _read_term("relation_verb", "blocks")
    _as(monkeypatch, "ann@example.com")
    hidden = await _inherited("hide", name="blocks", if_match_sha256=read.sha256)
    _as(monkeypatch, "bob@example.com")
    clock[0] += timedelta(minutes=1)
    stale = {"name": "blocks", "description": "Ours.", "status": "accepted"}
    with pytest.raises(PreconditionFailedError) as moved:
        await _register(**stale, if_match_sha256=read.sha256)
    assert moved.value.extra["reason"] == "ontology_entry_moved"
    assert moved.value.extra["changed_by"] == "ann@example.com"
    assert moved.value.extra["current_sha256"] == hidden.entry.sha256
    # Over the digest held now, the status sent asks for a show.
    with pytest.raises(ValidationError) as refused:
        await _register(**stale, if_match_sha256=hidden.entry.sha256)
    assert (refused.value.extra["reason"], refused.value.extra["action"]) == (
        "inherited_term",
        "show",
    )
    # Left out, the relation stays hidden and the edit lands.
    saved = await _register(name="blocks", description="Ours.", if_match_sha256=hidden.entry.sha256)
    assert saved.written
    assert (table.final()[0]["status"], table.final()[0]["description"]) == (
        "tombstoned_follows",
        "Ours.",
    )


def _draft_writes(name: str) -> tuple[Any, Any]:
    """The accept and the reject of a tune draft of entity type `name`, as the register
    reads each."""
    run = TuneRun(NamespaceTuneInput(org="acme", namespace="eng"))
    draft = namespace_tune_ontology.ontology_draft(
        run,
        "entity_type",
        name,
        "",
        title="t",
        rationale="r",
        evidence=TuneEvidence(),
        limits="",
        refs=[],
    )
    assert draft.reject is not None
    accept, reject = (
        NamespaceRegisterOntologyInput(**write.args) for write in (draft.apply, draft.reject)
    )
    return accept, reject


async def test_a_tune_draft_is_refused_over_an_entry_stored_since_and_a_repeat_writes_nothing(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept or a reject sent from drafts read earlier stores over the entry
    another admin registered since: both writes name the state the draft was read at."""
    accept, reject = _draft_writes("customer")
    _as(monkeypatch, "ann@example.com")
    await _entity(name="customer", status="pending", description="Pays us.")
    _as(monkeypatch, "bob@example.com")
    clock[0] += timedelta(minutes=1)
    for write in (accept, reject):
        with pytest.raises(PreconditionFailedError) as moved:
            await onto.handle_namespace_register_ontology(write)
        assert (moved.value.extra["reason"], moved.value.extra["changed_by"]) == (
            "ontology_entry_moved",
            "ann@example.com",
        )
    (held,) = table.final()
    assert (held["status"], held["description"], held["created_by"]) == (
        "pending",
        "Pays us.",
        "ann@example.com",
    )
    assert len(table.ch.inserted("namespace_ontology")) == 1
    # A name the namespace stores nothing of: the accept lands, its repeat writes nothing,
    # and a reject after it is refused over the accepted entry.
    accept, reject = _draft_writes("vendor")
    assert (await onto.handle_namespace_register_ontology(accept)).written
    assert (await onto.handle_namespace_register_ontology(accept)).written is False
    with pytest.raises(PreconditionFailedError) as moved:
        await onto.handle_namespace_register_ontology(reject)
    assert moved.value.extra["changed_by"] == "bob@example.com"
    assert [(r["name"], r["status"]) for r in table.final()] == [
        ("customer", "pending"),
        ("vendor", "accepted"),
    ]
    assert len(table.ch.inserted("namespace_ontology")) == 2


async def test_the_audit_row_of_a_save_that_wrote_nothing_says_so(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when a save of the term as it stood is audited as a change: its before and
    after are equal, which both histories would word "Changed"."""
    input = NamespaceRegisterOntologyInput(
        org="acme", namespace="eng", kind="entity_type", name="customer"
    )
    saved = await _entity(name="customer", description="Pays.")
    clock[0] += timedelta(seconds=5)
    again = await _entity(name="customer", description="Pays.")
    subjects = [onto.register_audit_subject(input, out.model_dump()) for out in (saved, again)]
    assert [s["written"] for s in subjects] == [True, False]
    assert subjects[1]["before"] == subjects[1]["after"]


async def test_a_save_that_only_reorders_aliases_or_endpoint_types_is_written(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # The list and the delivered line show them in stored order; the digest sorts them.
    out = await _entity(name="customer", aliases=["client", "account"])
    moved = await _entity(name="customer", aliases=["account", "client"])
    assert moved.written and moved.entry.aliases == ["account", "client"]
    assert moved.sha256 == out.sha256
    await _register(name="closes", from_types=["item:change", "item"], to_types=["item", "entity"])
    turned = await _register(
        name="closes", from_types=["item", "item:change"], to_types=["entity", "item"]
    )
    assert turned.written
    assert (turned.entry.from_types, turned.entry.to_types) == (
        ["item", "item:change"],
        ["entity", "item"],
    )
    assert len(table.ch.inserted("namespace_ontology")) == 4


async def test_two_saves_of_one_term_take_turns_and_both_fields_survive(
    table: Ontology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails without the scope's claim: both saves would read the row before either insert,
    # and the later insert would drop the other's field.
    await _entity(name="customer")
    read = store.read_layers
    held: list[bool] = []

    async def slow_read(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0.01)
        return await read(*args, **kw)

    async def insert(row: dict[str, Any]) -> None:
        held.append(ontology_lease.lease_name("acme", "eng") in claims.held)
        await table.ch.insert("loom.namespace_ontology", [row])

    claims = memory_claims(monkeypatch)
    monkeypatch.setattr(store, "read_layers", slow_read)
    monkeypatch.setattr(store, "insert_entry", insert)
    await asyncio.gather(
        _entity(name="customer", usage_notes="Excludes test accounts."),
        _entity(name="customer", aliases=["client"]),
    )
    [row] = table.final()
    assert (row["usage_notes"], row["aliases"]) == ("Excludes test accounts.", ["client"])
    assert held == [True, True]


async def test_the_rows_a_save_checks_are_read_sequentially_under_their_own_tag(
    table: Ontology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    read = store.read_layers
    seen: list[tuple[bool, str]] = []

    async def noted(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        seen.append((sequential_reads_active(), current_query_tag()))
        return await read(*args, **kw)

    monkeypatch.setattr(store, "read_layers", noted)
    with query_tag("namespace.register_ontology"):
        await _entity(name="customer")
    assert seen == [(True, "namespace.register_ontology ontology.layers")]


async def test_a_save_while_another_holds_the_scope_writes_nothing(
    table: Ontology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = memory_claims(monkeypatch)
    monkeypatch.setattr(ontology_lease, "REGISTER_WAIT_S", 0.05)
    claims.held.add(ontology_lease.lease_name("acme", "eng"))
    with pytest.raises(OverloadedError):
        await _entity(name="customer")
    # Another namespace's vocabulary is another claim.
    await onto.handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(org="acme", namespace="ops", kind="entity_type", name="x")
    )
    assert [r["namespace"] for r in table.ch.inserted("namespace_ontology")] == ["ops"]


async def test_a_save_checks_the_rows_it_reads_not_a_warm_snapshot(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _entity(name="customer")
    await onto.load_snapshot("acme", "eng")
    # Another replica's register, which this process's cache has not seen.
    row = _stored("client", kind="entity_type", aliases=["buyer"])
    await table.ch.insert("loom.namespace_ontology", [row | {"usage_notes": "", "code_refs": []}])
    with pytest.raises(ValidationError) as refused:
        await _entity(name="vendor", aliases=["buyer"])
    assert (refused.value.extra["reason"], refused.value.extra["other"]) == (
        "alias_taken",
        "client",
    )


async def test_a_spelling_stored_as_another_verbs_or_as_no_verb_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # A seed relation claims the stored forms of its spellings while memory facts use it.
    await _register(name="member_of", inverse="has_member")
    await _inherited("use_for_memory_facts", name="member_of")
    with pytest.raises(ValidationError) as refused:
        await _register(name="member")
    assert refused.value.message == (
        "Not registered: member would be stored as the same verb as has_member, the inverse of "
        "member_of; choose another spelling."
    )
    assert refused.value.extra == {
        "reason": "relation_spelling_taken",
        "field": "name",
        "spelling": "member",
        "stored": "member",
        "other_kind": "relation_verb",
        "other": "member_of",
        "other_origin": "seed",
        "other_spelling": "has_member",
    }
    with pytest.raises(ValidationError) as refused:
        await _register(name="is_a", status="pending")
    assert refused.value.message == (
        "Not registered: is_a would be stored as 'a'. Use instance_of or kind_of, or set a "
        "parent type on the entity type."
    )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "relation_name_unstorable",
        "name",
    )
    with pytest.raises(ValidationError) as refused:
        await _register(name="owns", inverse="owned_by", aliases=["own_by"])
    assert refused.value.message.endswith(
        "same verb as own_by, its own alias; choose another spelling."
    )
    await _register(name="watches", aliases=["monitors"])
    with pytest.raises(ValidationError) as refused:
        await _register(name="monitor")
    assert refused.value.message == (
        "Not registered: monitor would be stored as the same verb as monitors, an alias of "
        "watches; choose another spelling."
    )
    assert (refused.value.extra["other"], refused.value.extra["other_origin"]) == (
        "watches",
        "namespace",
    )
    assert sorted(r["name"] for r in table.final()) == ["member_of", "watches"]


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        (
            {"name": "is"},
            "is would be stored as ''. Use instance_of or kind_of, or set a parent type on the "
            "entity type.",
        ),
        (
            {"name": "has"},
            "has would be stored as '', and a stored verb needs two characters or more.",
        ),
        (
            {"name": "tags", "aliases": ["x"]},
            "x would be stored as 'x', and a stored verb needs two characters or more.",
        ),
    ],
    ids=["copula", "auxiliary", "one-character-alias"],
)
async def test_an_unstorable_spelling_names_instance_of_only_for_a_copula(
    table: Ontology, fleet: list[int], fields: dict[str, Any], said: str
) -> None:
    # instance_of and kind_of say what a copula (`is_a`) says; a spelling that is only short
    # once stored gets no advice that does not fit it.
    with pytest.raises(ValidationError) as refused:
        await _register(**fields)
    assert refused.value.message == f"Not registered: {said}"
    assert refused.value.extra["reason"] == "relation_name_unstorable"
    assert table.ch.inserted("namespace_ontology") == []


async def test_a_collision_stored_before_the_check_blocks_no_edit_and_a_restore_is_checked(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="find_by")
    await table.ch.insert("loom.namespace_ontology", [_stored("found_by")])
    # Each verb keeps its edits and its retire, its stored spellings not checked again.
    assert (await _register(name="found_by", description="Ours.")).written
    clock[0] += timedelta(seconds=5)
    await _register(name="find_by", status="tombstoned")
    # Brought back, it is checked whole: `found_by` holds its form now.
    clock[0] += timedelta(seconds=5)
    with pytest.raises(ValidationError) as refused:
        await _register(name="find_by")
    assert (refused.value.extra["reason"], refused.value.extra["other"]) == (
        "relation_spelling_taken",
        "found_by",
    )
    # A pending verb holds its forms too.
    await _register(name="depends_on", status="pending")
    with pytest.raises(ValidationError):
        await _register(name="depend_on")
