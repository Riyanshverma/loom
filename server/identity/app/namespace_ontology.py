"""namespace.register_ontology + namespace.list_ontology.

Operator/admin surface for typed entity/relation registration and the team vocabulary
an entry carries: usage notes, code refs (`server/identity/app/code_refs.py`), an entity
type's aliases and a relation verb's transitive flag. The statements are in
`server/identity/store/ontology.py`. A namespace's entries are read once per namespace
and cached (`load_snapshot`): the extraction prompt offers the accepted entity types and
verbs (`offerable`), the facts reads' types and type filters and a memory write's
types take the accepted types from the snapshot's type tree (`types`), link
writers and readers read the relation registry, the seed vocabulary merged under the
namespace's relation verbs (`load_relations`), and the cardinality of stored triples
(`load_relation_cardinality`) and a closure walk read the relation map, the verbs memory
facts use in the form triples store them: the namespace's own, and the seed relations it
uses for memory facts and does not hide (`relation_map`, built by `ontology_layers.derive`).
A memory write folds an alias into its verb's stored form, judges its closes on that map's
cardinality, and answers its ontology notes from the snapshot (`snapshot_or_none`): the
relation map, the type tree (`types`) and the pending and retired verbs (`relation_state`).

A register holds the namespace's vocabulary claim (`ontology_lease`) from its read to its
insert, so two saves of one namespace take turns and each checks the rows the other
stored. It reads those rows from ClickHouse (`store.read_layers`), never from the cached
snapshot, and refuses a spelling another verb of the namespace already claims in stored
form. Each entry carries a digest of its stored fields (`ontology_hash`): a save sent with
`if_match_sha256` over a term changed since it was read is refused naming who changed it.

A relation verb may instead be a derived rule (`derived`), a relation computed at read
from a path of stored ones (`server/knowledge/domain/derived_rules.py`). A decision
relation (`relations.is_reserved`) is Loom's: a namespace row of the name serves memory
verbs alone, the list answers it with the seed's relation fields, which links read, and
the register answers it as stored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import time
from collections import ChainMap, Counter, defaultdict
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import cached_property
from hashlib import sha256
from typing import Any, Final, Literal, NamedTuple

from server.auth import authz, machines
from server.auth.fail_closed import answered_unverified
from server.code.app.repo_scope import repositories_by_id
from server.code.domain.anchor import names_symbol
from server.code.domain.index.repos import RegistryUnread
from server.core.ch import get_client, query_step_tag, sequential_reads
from server.core.datetimes import ago, iso_utc_ms, naive_utc_now_seconds, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.log_every import LogEvery
from server.core.repo_base import _CHClient
from server.core.ttl_cache import TtlCache
from server.identity.api.models_namespace_catalog import (
    RELATION_FIELDS,
    AppliedFile,
    ExtractionOffer,
    NamespaceListOntologyInput,
    NamespaceListOntologyOutput,
    NamespaceRegisterOntologyInput,
    NamespaceRegisterOntologyOutput,
    TermWarning,
    VocabularyDelivery,
    _OntologyDerivedRule,
    _OntologyDerivedStep,
    _OntologyEntry,
    _OntologyRef,
    _RelationAttribute,
)
from server.identity.app import code_refs, ontology_lease, ontology_refs, vocabulary
from server.identity.app.code_refs import ResolvedRef
from server.identity.domain import (
    ontology_hash,
    ontology_layers,
    ontology_offer,
    relation_map,
    relations,
    type_tree,
)
from server.identity.domain.code_refs import shown_ref, split_stored
from server.identity.domain.ontology_layers import (
    RESERVED,
    SEED_BY_NAME,
    OntologySnapshot,
    Refused,
    counts_live,
    is_hidden,
    memory_fact_def,
    refs_live,
    served_description,
    served_status,
    term_of,
)
from server.identity.domain.ontology_refs import STALE_SHOWN
from server.identity.domain.relation_map import Collision, RelationMap
from server.identity.domain.relations import AttributeDef, RelationDef, RelationIndex
from server.identity.domain.vocabulary import (
    CODE_REFS_MAX,
    DESCRIPTION_CHARS,
    DESCRIPTION_WIRE_MAX,
    VOCABULARY_MIGRATION,
    Delivery,
    delivery_of,
    kept,
)
from server.identity.domain.vocabulary_fold import key_text
from server.identity.store import ontology as store
from server.identity.store import ontology_files as files_store
from server.identity.store import ontology_refs as refs_store
from server.identity.store.ontology_refs import RefRow
from server.knowledge.domain import derived_rules, facet_counts
from server.knowledge.domain.addresses import KIND_RE
from server.knowledge.domain.entity_catalog import ENTITY_CATALOG_MIGRATION
from server.memory.app import type_filter
from server.memory.domain.entity_kinds import (
    ENTITY_RECORDS_MIGRATION,
    EntitySpec,
    LiveBinding,
    stored_spec,
    validate_spec,
)
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# The update time a seed entry answers: it was never registered here, and older clients
# read the field as a time.
_SEED_UPDATED_AT = datetime(1970, 1, 1)
_SECOND = timedelta(seconds=1)

# A kind as a person reads it, in a sentence.
KIND_WORD = {"entity_type": "entity type", "relation_verb": "relation", "attribute": "attribute"}

_TEXT = {
    "relation_fields_on_kind": (
        "Not registered: inverse, direction, authority_class, from_types, to_types and "
        "attributes apply to a relation only."
    ),
    "transitive_on_kind": (
        "Not registered: transitive applies to a relation only; {kind_word} {name} is not one."
    ),
    "parent_on_kind": (
        "Not registered: parent_type applies to an entity type only; {kind_word} {name} is not one."
    ),
    "parent_type_unknown": (
        "Not registered: no accepted or pending entity type {parent} in {namespace} to be "
        "{name}'s parent type; register or restore {parent} first, or choose another parent "
        "type."
    ),
    # The same refusal of a retired type, which a parent type at any status satisfies.
    "parent_type_unknown_retired": (
        "Not registered: no entity type {parent} in {namespace} to be {name}'s parent type; "
        "register {parent} first, or choose another parent type."
    ),
    "parent_type_cycle": "Not registered: {chain} would make {name} its own parent type.",
    "parent_type_depth": (
        "Not registered: {chain} would put {n} parent types above {leaf}; a type has at most {max}."
    ),
    "parent_type_pending": (
        "Not registered: {name}'s parent type {parent} is pending; accept {parent} first."
    ),
    "type_has_children": (
        "Not registered: {parent} is the parent type of {children}; choose another parent "
        "type for {them} first, or retire {them} too."
    ),
    # The same refusal of a move to pending, which only accepted subtypes block.
    "type_has_children_pending": (
        "Not registered: {parent} is the parent type of {children}; choose another parent "
        "type for {them} first, or move {them} to pending too."
    ),
    "aliases_on_attribute": (
        "Not registered: an attribute takes no aliases; register another spelling as an "
        "attribute of its own."
    ),
    "description_too_long": (
        "Not registered: a description holds at most {max} characters; this one has {n}."
    ),
    "code_refs_max": "Not registered: at most {max} code refs; this term would hold {n}{hidden}.",
    "alias_taken": "Not registered: alias {alias} is already {held} of {kind_word} {other}.",
    "alias_kept": (
        "Not registered: {name} would serve {source} alias {alias}, which is already {held} "
        "of {kind_word} {other}; remove {removed} from {name} in the same write: in "
        "Structure, or by sending `aliases: {rest}`{by_set}{or_fix}."
    ),
    "alias_last_field": (
        "Not registered: {name} would serve {source} alias {alias}, which is already {held} "
        "of {kind_word} {other}; with no alias {name} would have no relation field set and "
        "would follow the seed relation, which serves {seed}; remove every alias of {name} "
        "and set another relation field or alias in the same write: in Structure, or by "
        "sending `aliases: []` with another relation field, or another alias in "
        "`aliases`{or_fix}."
    ),
    "alias_seed": (
        "Not registered: with no other relation field set, {name} follows the seed "
        "relation and serves its alias {alias}, which is already {held} of {kind_word} "
        "{other}; keep another relation field or alias of {name} set{or_fix}."
    ),
    "alias_taken_name": (
        "Not registered: {name} is already an alias of {kind_word} {other}; edit {other} "
        "instead, or remove that alias from it first: in Structure, or with `{set}` (add "
        "`--remove-alias {alias}` to remove it)."
    ),
    "alias_taken_name_retire": (
        "Not registered: {name} is already an alias of {kind_word} {other}; edit {other} "
        "instead, or retire it first: in Structure, or with `{set}` or `{retire}`."
    ),
    "name_taken": (
        "Not registered: {name} matches the same words as {kind_word} {other}; edit {other} "
        "instead, or retire it first: in Structure, or with `{set}` or `{retire}`."
    ),
    "name_unreadable": (
        "Not registered: {name} matches the same words as {held} of relation {other}, whose "
        "stored relation fields this server cannot read; register another name, or change "
        "{other} once every server runs a build that reads them."
    ),
    "relation_unreadable": (
        "Not registered: the stored relation fields of {name} are in a form this server "
        "cannot read; send all seven relation fields to replace them."
    ),
    "relation_name": "Not registered: {field} is not a relation name ({rule}): {detail}.",
    "relation_endpoint": (
        "Not registered: {field} is not an endpoint type (item, item:<kind>, entity or "
        "entity:<kind>): {detail}."
    ),
    "relation_direction": (
        "Not registered: direction is '' or '<from type>-><to type>', each within "
        "from_types and to_types: {detail}."
    ),
    "relation_attribute": "Not registered: {field} {detail}.",
    "relation_attributes_max": (
        "Not registered: {detail} attributes is more than "
        "knowledge_relation_attributes_max ({max})."
    ),
    "relation_alias_conflict": (
        "Not registered: {detail} is already a spelling of the relation {other}."
    ),
    "relations_max": (
        "Not saved: the namespace holds {count} relations, the most "
        "knowledge_relations_max ({max}) allows. Retire or hide one, or ask an operator to "
        "raise the limit."
    ),
    "ontology_entries_max": (
        "Not saved: {namespace} holds {count} live terms, the limit "
        "(namespace_ontology_entries_max); retire terms first, or ask an operator to raise "
        "the limit."
    ),
    "derived_relation_fields": (
        "Not registered: a derived rule takes no inverse, direction, authority_class, "
        "from_types, to_types, attributes or aliases."
    ),
    "relation_kind_change_to_derived": (
        "Not registered: {name} is a stored relation and cannot become a derived rule; "
        "tombstone it first."
    ),
    "relation_kind_change_seed": (
        "Not registered: {name} is a seed relation and cannot become a derived rule; "
        "choose another name."
    ),
    "relation_kind_change_to_stored": (
        "Not registered: {name} is a derived rule and cannot become a stored relation; "
        "tombstone it first."
    ),
    "unknown_facet": (
        "Not registered: derived.project names no facet field a source of this namespace "
        "declares: {field}. Declared: {fields}."
    ),
    "relation_reserved": (
        "Not registered: {detail} is a decision relation that Loom writes from decision "
        "lineage, so a namespace cannot give it relation fields. Register your relation "
        "under another name."
    ),
    "relation_spelling_taken": (
        "Not registered: {spelling} would be stored as the same verb as {holder}; choose "
        "another spelling."
    ),
    "relation_spelling_seed": (
        "Not registered: {name} takes the {role} {spelling} from the seed, and {spelling} "
        "would be stored as the same verb as {holder}; {free}, or {way}."
    ),
    "relation_name_unstorable": (
        "Not registered: {spelling} would be stored as '{stored}', and a stored verb needs two "
        "characters or more."
    ),
    "relation_name_copula": (
        "Not registered: {spelling} would be stored as '{stored}'. Use instance_of or kind_of, "
        "or set a parent type on the entity type."
    ),
    "ontology_entry_moved": (
        "{name} changed since it was read{by}; read it again or send the new sha256"
    ),
    "inherited_term_hide": (
        "Not registered: {name} comes from the seed, and a register does not change its "
        'status; hide it in {namespace} with namespace.set_inherited_ontology {{action: "hide"}}.'
    ),
    "inherited_term_reserved": (
        "Not registered: {name} is a decision relation that Loom writes from decision "
        "lineage, which {namespace} cannot hide, and a register does not change its status."
    ),
    "inherited_term_show": (
        "Not registered: {name} comes from the seed and is hidden in {namespace}, and a "
        "register does not change its status; show it with namespace.set_inherited_ontology "
        '{{action: "show"}}.'
    ),
    "name_inherited": (
        "Not registered: {name} matches the same words as {holder}; hide {other} in "
        '{namespace} with namespace.set_inherited_ontology {{action: "hide"}} if {namespace} '
        "does not use it, or choose another name."
    ),
    "alias_inherited": (
        "Not registered: alias {alias} is {held} of the seed relation {other}; hide {other} "
        'in {namespace} with namespace.set_inherited_ontology {{action: "hide"}}{copy}.'
    ),
    "name_reserved": (
        "Not registered: {name} matches the same words as {holder}, a decision relation "
        "that Loom writes from decision lineage, which {namespace} cannot hide; choose "
        "another name."
    ),
    "alias_reserved": (
        "Not registered: alias {alias} is {held} of the decision relation {other}, which "
        "Loom writes from decision lineage and {namespace} cannot hide; choose another alias."
    ),
}
# The spelling a refusal names and what it is to the verb holding it: a name is the verb.
_HOLDER_WORDS = {
    "name": "the relation {verb}",
    "alias": "{spelling}, an alias of {verb}",
    "inverse": "{spelling}, the inverse of {verb}",
}
# The forms of "be": a spelling that starts with one, as `is_a`, names a parent type, and
# the triple writer drops the copula; instance_of and kind_of say the same in a verb it keeps.
_COPULAS = frozenset({"am", "are", "be", "been", "being", "is", "was", "were"})
# How a seed relation's save leaves out a spelling it takes from the seed, by its role;
# "bare" when the spelling is the seed's only relation field, as the inverse of `caused_by`:
# a save left with no relation field follows the seed again (`relations.inherited`).
_SEED_WAY_OUT = {
    "inverse": "give {name} an inverse of its own ('' for none)",
    "alias": "send {name} its aliases without {spelling}",
    "bare": (
        "give {name} another {role}; with no {role}, it follows the seed unless another "
        "relation field is set"
    ),
}


async def require_registry_fleet() -> None:
    """A relation field is stored only once every live replica runs the registry
    migration: an older build's register would write the row without them."""
    await machines.require_fleet(get_client(), relations.RELATION_REGISTRY_MIGRATION)


async def require_derived_fleet() -> None:
    """A derived rule is stored only once every live replica runs its migration: an older
    build's register would rewrite the row as a plain relation."""
    await machines.require_fleet(get_client(), derived_rules.DERIVED_RULES_MIGRATION)


async def require_layer_fleet() -> None:
    """A status of `ontology_layers.RESERVED` is stored only once every live replica runs
    the layer migration: an older build reads it as not accepted, so its links would refuse
    the seed relation in the namespace."""
    await machines.require_fleet(get_client(), ontology_layers.ONTOLOGY_LAYER_MIGRATION)


async def handle_namespace_register_ontology(
    input: NamespaceRegisterOntologyInput,
) -> NamespaceRegisterOntologyOutput:
    from server.auth.context import current_auth

    auth = current_auth()
    actor = auth.subject if auth is not None and auth.subject else ""
    sent = input.relation_fields()
    _refuse_misplaced(input, sent)
    _check_entity(input)
    if sent and input.kind == "relation_verb":
        await require_registry_fleet()
    if input.derived is not None:
        await require_derived_fleet()
    if input.entity is not None:
        # Uncached: an older build's register would write the row without the spec.
        await machines.require_fleet(get_client(), ENTITY_RECORDS_MIGRATION)
    if input.vocabulary_fields():
        # Uncached, as the registry's gate: a build before the columns would drop them.
        await machines.require_fleet(get_client(), VOCABULARY_MIGRATION)
    if input.code_refs is not None:
        await code_refs.require_code_refs_writable()
    if input.parent_type:
        # Uncached, as the registry's gate: a build before the column would drop it.
        await machines.require_fleet(get_client(), type_tree.ONTOLOGY_TYPES_MIGRATION)
    declared = await _declared_facets(input)
    async with ontology_lease.scope_lease(input.org, input.namespace):
        write = await _guarded_write(input, sent, actor, declared)
    return await _answer(write.input, write, actor)


@dataclass(frozen=True, slots=True)
class _Write:
    # the register as it applies (`_layered`, `_binding_kept`)
    input: NamespaceRegisterOntologyInput
    stored: dict[str, Any] | None  # the entry before the call
    row: dict[str, Any]  # the entry after it: the row written, or `stored` when none was
    refs: Refs
    live: list[RefRow]  # the stored entry's live ref rows
    written: bool


async def _guarded_write(
    input: NamespaceRegisterOntologyInput,
    sent: dict[str, Any],
    actor: str,
    declared: Mapping[str, facet_counts.DeclaredField],
) -> _Write:
    """The register's read, checks and insert, under the scope's claim. A row equal to the
    stored entry is not written, so the retry of a save that landed is answered, never
    refused; then the preconditions (409), then the checks, over the rows read here and
    never the cached snapshot, which can miss another replica's write. A seed relation's
    status change is refused after the preconditions too. A live binding set or changed
    is checked last, under the namespace's live sources claim, held through the insert.
    `declared` is the facet fields a rule may project (`_declared_facets`)."""
    org, ns = input.org, input.namespace
    with sequential_reads():
        with query_step_tag("ontology.layers"):
            keys = [(input.kind, input.name)]
            if input.parent_type:
                # at any status: a retire may name a retired parent type (`_check_types`)
                keys.append(("entity_type", input.parent_type))
            rows = await store.read_layers(org, ns, keys=keys, chars=DESCRIPTION_CHARS)
        layers = LayersView(rows)
        stored = layers.stored(input.kind, input.name)
        live = await live_rows(org, ns, stored)
    input = _binding_kept(input, stored)
    input, status = _layered(input, stored)
    if isinstance(status, Refused):
        # No retry of a landed save asks for a hide or a show, so none is answered here: a
        # save sent before another admin hid or showed the relation is told who changed it
        # (409), not refused for a status the person never chose.
        view = await ref_view(org, list((stored or {}).get("code_refs") or ()), admin=True)
        check_precondition(input.name, input.if_match_sha256, stored, view)
        raise _inherited_term(input, status)
    if status in RESERVED and (stored is None or stored["status"] not in RESERVED):
        await require_layer_fleet()
    _check_description(input, stored)
    candidate = _candidate_of(input, stored, sent, layers, declared)
    refs = await _final_refs(input, stored, live)
    row = _row(input, status, stored, candidate, refs.final, actor)
    if stored is not None and same_row(stored, row):
        return _Write(input, stored, stored, refs, live, written=False)
    check_precondition(input.name, input.if_match_sha256, stored, refs.view)
    _check_row(input, status, stored, row, candidate, sent, layers)
    binding = binding_set(input, stored)
    async with (
        nullcontext() if binding is None else _live_binding_checked(org, ns, input.name, binding)
    ):
        await store.insert_entry(row)
    forget_rows(org, ns, [row])
    return _Write(input, stored, row, refs, live, written=True)


def _candidate_of(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    sent: dict[str, Any],
    layers: LayersView,
    declared: Mapping[str, facet_counts.DeclaredField],
) -> RelationDef:
    """The relation definition a write of `input` stores; a bare one for another kind."""
    if input.kind != "relation_verb":
        return RelationDef(input.name)
    if input.derived is None:
        return _candidate(input, stored, sent)
    return _derived_candidate(input, stored, layers.terms.link_defs(), declared)


def _check_row(
    input: NamespaceRegisterOntologyInput,
    status: str,
    stored: Mapping[str, Any] | None,
    row: Mapping[str, Any],
    candidate: RelationDef,
    sent: dict[str, Any],
    layers: LayersView,
) -> None:
    """The checks of a row a write stores at `status`, against the rows of `layers`."""
    relation = input.kind == "relation_verb"
    if relation:
        _check_definition(candidate, layers, attributes_sent="attributes" in sent)
        claims = status in ("accepted", "pending")
        _check_spellings(candidate, stored, layers, sent, claims=claims)
        check_count(stored, status, layers)
    check_entries(input.namespace, stored, status, layers)
    _check_names(input, stored, candidate if relation else None, layers)
    if input.kind == "entity_type":
        _check_types(input, stored, row, layers)


def checked_row(
    input: NamespaceRegisterOntologyInput,
    status: str,
    stored: Mapping[str, Any] | None,
    layers: LayersView,
    refs: list[str],
    actor: str,
    declared: Mapping[str, facet_counts.DeclaredField],
) -> dict[str, Any]:
    """The row a register of `input` stores at `status` over `layers`, with the code refs
    `refs`, after every check a register runs but its precondition and its live binding
    check: what an apply writes for each term (`ontology_plan_apply`), which compares its
    own `expect` instead and checks a binding under the claim it holds to its insert.
    `declared` is the facet fields a rule may project (`declared_facets`), which the
    caller reads once for every row it checks."""
    sent = input.relation_fields()
    check_shape(input)
    _check_description(input, stored)
    candidate = _candidate_of(input, stored, sent, layers, declared)
    row = _row(input, status, stored, candidate, refs, actor)
    _check_row(input, status, stored, row, candidate, sent, layers)
    return row


def check_shape(input: NamespaceRegisterOntologyInput) -> None:
    """Refuses a field sent to a kind that takes none, and an entity spec the kind's
    rules refuse, as a register does before any read."""
    _refuse_misplaced(input, input.relation_fields())
    _check_entity(input)


def stated_row(
    input: NamespaceRegisterOntologyInput, status: str, refs: list[str]
) -> dict[str, Any]:
    """The row a register of `input` stores at `status` in a namespace that holds no entry
    of the term, a derived rule as sent: how a file states a term, which a plan compares
    with the stored one (`ontology_plan_apply`). Every field is taken as sent."""
    check_shape(input)
    candidate = RelationDef(input.name)
    if input.kind == "relation_verb" and input.derived is None:
        candidate = _candidate(input, None, input.relation_fields())
    elif input.derived is not None:
        rule = json.dumps(input.derived.model_dump(), sort_keys=True, separators=(",", ":"))
        candidate = RelationDef(input.name, derived=rule)
    return _row(input, status, None, candidate, refs, "")


def forget_rows(org: str, namespace: str, rows: Iterable[Mapping[str, Any]]) -> None:
    """Drop what the written `rows` of the scope change from this process's caches."""
    forget(org, namespace)
    for row in rows:
        if row["kind"] == "entity_type":
            _kind_namespaces.pop((org, str(row["name"])), None)
            _person_kinds.pop(org, None)


def _layered(
    input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None
) -> tuple[NamespaceRegisterOntologyInput, str | Refused]:
    """The register as it applies to the term, and the status its row stores. An own
    term's as sent. A seed relation's status is `ontology_layers.register_status`: a stored
    row keeps its status, and a status sent that differs from the one the list serves is
    Refused, which `_inherited_term` words. The one change a register makes is accepting a
    pending copy; a first register sent `pending` stores one, and the seed relation does
    not apply while it is stored. The input then carries the status the list serves, as
    every check reads it; its description and cardinality, when
    not sent, are the stored row's, so a save of other fields never clears them. The row
    stores only what the namespace sets: the seed's description sent back, as every client
    re-sends the one the list serves, is stored empty, so the row keeps following the
    seed's (`ontology_layers.served_description`)."""
    if not seed_name(input.kind, input.name):
        return input, input.status
    sent = input.status if "status" in input.model_fields_set else None
    status = ontology_layers.register_status(stored["status"] if stored else None, sent)
    if isinstance(status, Refused):
        return input, status
    update: dict[str, Any] = {"status": served_status(status, seed=True)}
    for name in ("description", "cardinality"):
        if stored is not None and name not in input.model_fields_set:
            update[name] = str(stored.get(name) or "")
    if "description" in input.model_fields_set and (
        input.description == SEED_BY_NAME[input.name].description
    ):
        update["description"] = ""
    return input.model_copy(update=update), status


def _inherited_term(input: NamespaceRegisterOntologyInput, why: Refused) -> ValidationError:
    """The refusal of a register that sends a seed relation a status asking for a hide or a
    show, naming that action; a decision relation's hide names none, as none is taken."""
    key = f"inherited_term_{why.action}"
    if why.action == "hide" and relations.is_reserved(input.name):
        key = "inherited_term_reserved"
    text = _TEXT[key].format(name=input.name, namespace=input.namespace)
    return ValidationError(text, reason="inherited_term", field="status", action=why.action)


def seed_name(kind: str, name: str) -> bool:
    """Whether the term is a seed relation's: one every namespace inherits."""
    return kind == "relation_verb" and name in SEED_BY_NAME


def _row(
    input: NamespaceRegisterOntologyInput,
    status: str,
    stored: Mapping[str, Any] | None,
    candidate: RelationDef,
    refs: list[str],
    actor: str,
) -> dict[str, Any]:
    """The row a register stores at `status`: what it was sent, over the stored entry's
    fields it was not sent. A seed relation's relation fields equal to the seed's are
    stored at their defaults, so the row follows the seed (`ontology_layers.follows_seed`)."""
    now = naive_utc_now_seconds()
    # `version` is the second of `updated_at`: a change in the same second still wins, and
    # under the scope's claim the later of two writes holds the higher one whatever the
    # hosts' clocks.
    updated_at = now if stored is None else max(now, to_naive_utc(stored["updated_at"]) + _SECOND)
    seed = relations.seed_entry(input.name) if input.kind == "relation_verb" else None
    return {
        "org": input.org,
        "namespace": input.namespace,
        "kind": input.kind,
        "name": input.name,
        "status": status,
        "description": input.description,
        "cardinality": input.cardinality if input.kind in ("relation_verb", "attribute") else "",
        "created_by": actor,
        # Carried, so it is when the entry was first registered.
        "created_at": now if stored is None else stored["created_at"],
        "updated_at": updated_at,
        **relation_columns(ontology_layers.follows_seed(candidate)),
        **_vocabulary_columns(input, stored, refs, seed),
        "entity_spec": _entity_spec(input, stored),
        "parent_type": kept(input.parent_type, (stored or {}).get("parent_type"), ""),
        # carried, as `created_at`: what last set the term from a file or a starter
        "source": str((stored or {}).get("source") or ""),
    }


async def _answer(
    input: NamespaceRegisterOntologyInput, write: _Write, actor: str
) -> NamespaceRegisterOntologyOutput:
    """The register's answer, once the claim is released: the entry's ref rows are written
    after it, under their own leases, so no request holds two claims."""
    org, ns = input.org, input.namespace
    after = write.live
    live_after = input.status == "accepted"
    key = (org, ns, input.kind, input.name)
    if write.written and await write_ref_rows(
        key, live_after, write.stored, write.refs, write.live, actor
    ):
        with sequential_reads():
            after = await live_rows(org, ns, write.row)
    previous: _OntologyEntry | None = None
    seed = relations.seed_entry(input.name) if input.kind == "relation_verb" else None
    if write.stored is not None:
        delivery = delivery_for([write.stored], unfiltered=False)
        previous = served_entry(write.stored, write.refs.view, delivery, write.live)
    elif seed is not None:
        previous = seed_served(seed)
    entry = served_entry(
        write.row, write.refs.view, delivery_for([write.row], unfiltered=False), after
    )
    return NamespaceRegisterOntologyOutput(
        registered=True,
        org=org,
        namespace=ns,
        kind=input.kind,
        name=input.name,
        status=input.status,
        previous=previous,
        entry=entry,
        sha256=entry.sha256,
        written=write.written,
        layer_effect=ontology_layers.layer_effect(term_of(write.row)),
    )


def check_precondition(
    name: str, if_match_sha256: str | None, stored: Mapping[str, Any] | None, refs: RefView
) -> None:
    """The 409 of a save whose `if_match_sha256` no longer names the stored entry, naming
    who changed the entry and when; the digest now held rides in `current_sha256`, so a
    client that shows the change can save over it without another read."""
    if if_match_sha256 is None:
        return
    now = ontology_hash.ABSENT
    if stored is not None:
        now = entry_sha256(stored, shown_refs(stored.get("code_refs") or (), refs)[1])
    if if_match_sha256 == now:
        return
    held = stored or {}
    by = str(held.get("created_by") or "")
    at = held.get("updated_at")
    said = ""
    if by and at is not None:
        gone = int((naive_utc_now_seconds() - to_naive_utc(at)).total_seconds())
        said = f": {by} changed it {ago(max(gone, 0))}"
    raise PreconditionFailedError(
        _TEXT["ontology_entry_moved"].format(name=name, by=said),
        reason="ontology_entry_moved",
        current_sha256=now,
        changed_by=by,
        changed_at=iso_utc_ms(at) or None,
    )


def _check_description(
    input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None
) -> None:
    """A new or changed description over the bound is refused; a stored one is accepted
    back unchanged whatever its length, so a status write that re-sends it never fails."""
    n = len(input.description)
    if n > DESCRIPTION_WIRE_MAX and input.description != (stored or {}).get("description"):
        text = _TEXT["description_too_long"].format(max=DESCRIPTION_WIRE_MAX, n=n)
        raise ValidationError(text, reason="description_too_long", count=n)


def _check_entity(input: NamespaceRegisterOntologyInput) -> None:
    """An entity spec only on an entity type whose name an entity address can hold, and
    only one the spec checks take: the first refusal answers, every one in `refusals`."""
    if "entity" not in input.model_fields_set:
        return
    if input.kind != "entity_type":
        raise ValidationError(
            "entity is accepted only for entity_type", reason="field_not_allowed", field="entity"
        )
    if input.entity is None:
        return
    if not KIND_RE.fullmatch(input.name):
        raise ValidationError(
            "an entity kind's name is lower-case letters, digits and underscores, starting "
            "with a letter, at most 64 characters",
            reason="kind_name_invalid",
            field="name",
        )
    refusals = validate_spec(input.entity)
    if refusals:
        first = refusals[0]
        raise ValidationError(
            first.message,
            reason=first.reason,
            field=first.field,
            refusals=[
                {"field": r.field, "reason": r.reason, "message": r.message} for r in refusals
            ],
        )


def _stored_binding(stored: Mapping[str, Any] | None) -> LiveBinding | None:
    held = stored_spec(str((stored or {}).get("entity_spec") or ""))
    return held.live if held is not None else None


def _binding_kept(
    input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None
) -> NamespaceRegisterOntologyInput:
    """`input` with the stored kind's live binding when its spec leaves `live` out, so a
    save of the spec from a client that does not edit the binding keeps it; `live: null`
    clears it."""
    entity = input.entity
    if entity is None or "live" in entity.model_fields_set:
        return input
    held = _stored_binding(stored)
    if held is None:
        return input
    return input.model_copy(update={"entity": entity.model_copy(update={"live": held})})


def binding_set(
    input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None
) -> LiveBinding | None:
    """The live binding a write of `input` sets or changes; None for none and for the
    stored one, which was checked when it was set: one gone stale since, its source
    removed or its operation changed, never stops a save of the kind's other fields."""
    live = input.entity.live if input.entity is not None else None
    return None if live is None or live == _stored_binding(stored) else live


@asynccontextmanager
async def _live_binding_checked(
    org: str, namespace: str, kind: str, binding: LiveBinding
) -> AsyncIterator[None]:
    """Hold the namespace's live sources claim from the check of `binding` through the
    kind's write."""
    async with live_sources_claim(org, namespace):
        await check_binding(org, namespace, kind, binding)
        yield


@asynccontextmanager
async def live_sources_claim(org: str, namespace: str) -> AsyncIterator[None]:
    """Hold the namespace's live sources claim, once every live replica keeps a binding
    (503 `rollout_incomplete` before), from the check of a live binding a write sets
    through the kind's insert. `live.source.approve` checks the bindings to its spec's
    operations under the same claim, and each keeps it while an insert it sent is
    unanswered, until that insert can no longer land, so neither write lands on a check
    that read the state before the other. Taken inside the ontology lease, which no live
    source write takes."""
    # Lazy: the live plane imports this module to read entity kinds.
    from server.live.app import registrations

    # Uncached: an older build's write would rewrite the kind without its binding.
    await machines.require_fleet(get_client(), ENTITY_CATALOG_MIGRATION)
    async with registrations.writing(org, namespace, settle_writes=True):
        yield


async def check_binding(org: str, namespace: str, kind: str, binding: LiveBinding) -> None:
    """422 `live_binding_invalid` for a binding whose operation the entity kind's records
    cannot call with their key."""
    # Lazy, as `live_sources_claim`'s import.
    from server.live.app import catalogues

    problem = await catalogues.binding_problem(org, namespace, kind, binding)
    if problem is not None:
        raise ValidationError(problem, reason="live_binding_invalid", field="entity.live")


def _entity_spec(input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None) -> str:
    """The spec the row stores: the one sent, '' for an explicit null, else the stored
    text as it is, so a register that sends no spec (a status or description change, an
    older client) keeps one, fields a later build added included."""
    if "entity" not in input.model_fields_set:
        return str((stored or {}).get("entity_spec") or "")
    return input.entity.model_dump_json() if input.entity is not None else ""


class Preview(NamedTuple):
    """What `preview_entry` answers."""

    row: dict[str, Any]  # the vocabulary fields, at the status the list would serve
    view: RefView  # how the caller sees the refs
    live: list[RefRow]  # the stored entry's live ref rows
    # on a seed relation: whether the saved row would follow the seed or copy it
    layer_effect: Literal["follows", "copies"] | None


async def preview_entry(
    input: NamespaceRegisterOntologyInput, *, status: str | None, description: str | None
) -> Preview:
    """The vocabulary fields of the row a register of `input` would store, how the caller
    sees its refs, the stored entry's live ref rows, and whether a seed relation's row
    would follow the seed or copy it: `status` and `description` None keep the stored
    ones, and the register's own checks of status, fields, names and refs run, with the
    same refusals. Nothing is written. The relation fields sent make the relation
    verb the register would store, whose aliases the name check reads: one left with every
    field at its default follows the seed and serves the seed's. Their definition checks
    run at the register alone. A relation verb whose stored fields this build cannot read
    is refused, as a register that does not send all seven is."""
    sent = input.relation_fields()
    _refuse_misplaced(input, sent)
    org, ns = input.org, input.namespace
    with sequential_reads():
        stored = await store.read_entry(org, ns, input.kind, input.name)
        held = stored or {}
        update: dict[str, Any] = {
            "description": (held.get("description") or "") if description is None else description
        }
        # A seed relation's status left out keeps its layer state (`_layered`).
        if status is not None or not seed_name(input.kind, input.name):
            update["status"] = status or held.get("status") or "accepted"
        input, stored_status = _layered(input.model_copy(update=update), stored)
        if isinstance(stored_status, Refused):
            raise _inherited_term(input, stored_status)
        rows = []
        if sent or _name_checked(input, stored):
            rows = await store.read_snapshot(org, ns, chars=DESCRIPTION_CHARS)
        live = await live_rows(org, ns, stored)
    _check_description(input, stored)
    relation = None
    columns: dict[str, Any] = {}
    effect = None
    if input.kind == "relation_verb":
        relation = _candidate(input, stored, sent)
        # the relation fields the row would store, which give the line its inverse
        columns = relation_columns(ontology_layers.follows_seed(relation))
        if seed_name(input.kind, input.name):
            after = {"kind": input.kind, "name": input.name, "status": stored_status, **columns}
            effect = ontology_layers.layer_effect(term_of(after))
    _check_names(input, stored, relation, LayersView(rows))
    refs = await _final_refs(input, stored, live)
    row = {
        "kind": input.kind,
        "name": input.name,
        "status": input.status,
        "description": input.description,
        "aliases": list(dict.fromkeys(kept(input.aliases, held.get("aliases"), []))),
        "usage_notes": kept(input.usage_notes, held.get("usage_notes"), ""),
        "code_refs": refs.final,
        "transitive": kept(input.transitive, held.get("transitive"), False),
        "parent_type": kept(input.parent_type, held.get("parent_type"), ""),
        **columns,
    }
    return Preview(row, refs.view, live, effect)


def delivery_for(rows: Iterable[Mapping[str, Any]], *, unfiltered: bool) -> Delivery:
    """Which of `rows` agents are told; the entry cap is checked only when `rows` holds
    every accepted entry of the namespace (`unfiltered`)."""
    return delivery_of(
        rows,
        section_tokens=settings.vocabulary_section_tokens,
        entries_max=settings.vocabulary_entries_max if unfiltered else None,
    )


def _refuse_misplaced(input: NamespaceRegisterOntologyInput, sent: Mapping[str, Any]) -> None:
    """A field the entry's kind does not take, refused before anything is read: transitive
    off a relation verb, a parent type off an entity type, aliases on an attribute, and the
    other relation fields off a relation verb (an entity type's aliases are other names of
    the type)."""
    if input.transitive is not None and input.kind != "relation_verb":
        text = _TEXT["transitive_on_kind"].format(kind_word=KIND_WORD[input.kind], name=input.name)
        raise ValidationError(text, reason="transitive_on_kind")
    if input.parent_type is not None and input.kind != "entity_type":
        text = _TEXT["parent_on_kind"].format(kind_word=KIND_WORD[input.kind], name=input.name)
        raise ValidationError(text, reason="parent_on_kind", field="parent_type")
    if input.aliases is not None and input.kind == "attribute":
        raise ValidationError(_TEXT["aliases_on_attribute"], reason="aliases_on_attribute")
    allowed = "aliases" if input.kind == "entity_type" else ""
    if input.kind != "relation_verb" and (set(sent) - {allowed} or input.derived is not None):
        raise ValidationError(_TEXT["relation_fields_on_kind"], reason="relation_fields_on_kind")
    if input.derived is not None and sent:
        raise ValidationError(_TEXT["derived_relation_fields"], reason="derived_relation_fields")


@dataclass(frozen=True)
class LayersView:
    """What a write checks: the rows read for it (a register's `store.read_layers`, under
    the scope's claim). Never cached: a write that checked the snapshot cache could miss
    another replica's write, which `forget` drops from the writer's process alone."""

    rows: list[dict[str, Any]]
    # The entity types an apply's plan adds, which a retire it checks may name as a parent
    # type before their rows are written (`_check_types`); none for a register.
    types_added: frozenset[str] = frozenset()

    @cached_property
    def terms(self) -> ontology_layers.Terms:
        """The rows merged over the seed relations (`ontology_layers.merge`)."""
        return ontology_layers.merge(self.rows)

    @cached_property
    def memory_fact_defs(self) -> list[RelationDef]:
        """The relations memory facts use and the pending ones: the spellings a write
        keeps free (`spelling_claims`)."""
        return self.terms.memory_fact_defs()

    @cached_property
    def spelling_claims(self) -> relation_map.SpellingClaims:
        """The stored forms `memory_fact_defs` claim, which a relation's spellings may not
        take (`_check_spellings`)."""
        return relation_map.spelling_claims(self.memory_fact_defs)

    @cached_property
    def holders(self) -> list[Mapping[str, Any]]:
        """The row of each term that applies, its name and aliases held against a new
        name: a seed relation the namespace stores no row of as a row of no relation field,
        which serves the seed's (`row_aliases`). A seed relation's row is marked `seed`."""
        return [h for t in self.terms.accepted() if (h := holder_row(t)) is not None]

    @cached_property
    def holder_words(self) -> dict[_TermKey, HolderWords]:
        """The words each holder holds, by (kind, name): folded once per view, however many
        names a write checks."""
        return {(str(r["kind"]), str(r["name"])): holder_words(r) for r in self.holders}

    @cached_property
    def words_held(self) -> _WordsHeld:
        """The words every holder holds, indexed once per view: what each write checks its
        name and aliases against (`_check_names`)."""
        held = _WordsHeld()
        for key, words in self.holder_words.items():
            held.add(key, words)
        return held

    @cached_property
    def live(self) -> Counter[str]:
        """The rows that count toward the namespace's limits, by kind (`counts_live`)."""
        return Counter(str(r["kind"]) for r in self.rows if counts_live(r["status"]))

    @cached_property
    def live_types(self) -> dict[str, type_tree.TypeEntry]:
        """The live entity types (accepted and pending) by name, which the parent type
        checks read (`_check_types`)."""
        return {t.name: t for r in self.rows if (t := live_type(r)) is not None}

    @cached_property
    def type_children(self) -> dict[str, set[str]]:
        """The live entity types naming each type as their parent type, by its name."""
        return type_tree.children_of(self.live_types.values())

    @cached_property
    def defs(self) -> list[RelationDef]:
        """The relation verbs among `rows` this build can read, parsed on first use: a row
        it cannot read is warned of once per write, and not by a preview that never reads
        them, which the dashboard sends at each change of a create dialog's form."""
        defs, unread = _relation_defs(self.rows)
        _warn_unread(unread)
        return defs

    @cached_property
    def spelled_by(self) -> relations.SpelledBy:
        """The spellings of every relation the registry serves over `defs`, the seed's
        included (`relations.index`): what a relation's definition is checked against
        (`_definition_refusal`). An entry this build cannot read keeps the seed entry of
        its name here, so no new spelling takes one of the seed's."""
        return relations.spelled_by(relations.index(self.defs).relations.values())

    def stored(self, kind: str, name: str) -> dict[str, Any] | None:
        """The namespace's row of the term, any status; None when it holds none."""
        return next((r for r in self.rows if (r["kind"], r["name"]) == (kind, name)), None)


def entry_sha256(row: Mapping[str, Any], declared: Sequence[str]) -> str:
    """The digest of a stored entry as a reader sees it: `declared`, the id forms of the
    refs it can read (`shown_refs`), and how many others the row stores. The list and the
    precondition both digest through here, so a save sending back what the list served
    matches. Two readers with different repository reads can get different digests, which
    can only make a precondition refuse."""
    hidden = len(row.get("code_refs") or ()) - len(declared)
    return ontology_hash.term_sha256(ontology_hash.row_fields(row, declared, hidden))


def same_row(stored: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """Whether `row` stores the term as `stored` holds it: every field a digest covers is
    equal, every code ref included. The digest sorts its sets, but the list serves the
    aliases and endpoint types in stored order, and the delivered line prints the aliases
    so: a new order is a change. The code refs are compared as a set, since the register
    appends the refs its writer cannot read after those it sent (`_final_refs`)."""
    before = ontology_hash.row_fields(stored, stored.get("code_refs") or ())
    after = ontology_hash.row_fields(row, row["code_refs"])
    return ontology_hash.form(before) == ontology_hash.form(after) and all(
        before[k] == after[k] for k in ("aliases", "from_types", "to_types")
    )


async def live_rows(org: str, ns: str, entry: Mapping[str, Any] | None) -> list[RefRow]:
    """The entry's live ref rows, those of refs it no longer stores included (a register
    tombstones them); no read for an entry that stores no ref."""
    if not entry or not entry.get("code_refs"):
        return []
    return await refs_store.for_entry(org, ns, str(entry["kind"]), str(entry["name"]))


def _name_checked(input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None) -> bool:
    """Whether the write checks the entry's own name: a new entry not written retired, or
    one never accepted that this write accepts. A retired entry matches no words, so a
    draft can always be rejected and is checked once accepted; the status change of an
    entry accepted before is not checked, so a collision stored before the check never
    blocks a retire or a restore."""
    if input.status == "tombstoned":
        return False
    return stored is None or (input.status == "accepted" and not stored.get("ever_accepted", 1))


def _check_names(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    relation: RelationDef | None,
    layers: LayersView,
) -> None:
    """The aliases the entry serves once written, and its name where `_name_checked`,
    against the names and aliases of every other term of any kind that applies, a seed
    relation the namespace stores no row of included (`LayersView.holders`), the aliases
    on both sides as the list serves them (`_served_aliases`), compared in the
    vocabulary's one space (`key_text`): two terms that fold alike would match the same
    words in every prompt and file, whichever was written first. A seed relation holding
    the word is named with the hide that frees it (`other_origin: seed`), and a decision
    relation, which no hide frees, with none (`other_reserved`). The aliases are checked
    with the name and on a write that sends aliases or relation fields, which decide them.
    `relation` is the relation verb the write stores, None for another kind. A write that
    stores the entry retired checks nothing."""
    named = _name_checked(input, stored)
    if input.status == "tombstoned" or not (named or input.relation_fields()):
        return
    others = _Others(layers.words_held, (input.kind, input.name))
    # The aliases the row will serve, which need not be the ones sent: a relation verb that
    # follows the seed serves the seed's, so a refusal names the alias as well as its index
    # among these, and says how to fix an alias the write did not send.
    served = relations.inherited(relation) if relation is not None else None
    own = _served_aliases(kept(input.aliases, (stored or {}).get("aliases"), []), served)
    for i, alias in enumerate(own):
        hit = others.holder(key_text(alias))
        if hit is None:
            continue
        theirs, other = hit
        words = {"alias": alias, **_held_words(theirs, other)}
        if alias in (input.aliases or ()) and _reserved(other):
            text = _TEXT["alias_reserved"].format(**words, namespace=input.namespace)
        elif alias in (input.aliases or ()) and other.get("seed"):
            copy = f", or save a copy of {other['name']} without it" if theirs else ""
            text = _TEXT["alias_inherited"].format(**words, namespace=input.namespace, copy=copy)
        elif alias in (input.aliases or ()):
            text = _TEXT["alias_taken"].format(**words)
        else:
            template, extra = _unsent_alias(input, stored, relation, alias, own, others, layers)
            text = _TEXT[template].format(**words, **extra)
        raise ValidationError(
            text, reason="alias_taken", field=f"aliases[{i}]", alias=alias, **_who(other)
        )
    if not named:
        return
    key = key_text(input.name)
    # Retiring a readable holder leaves the word held by a relation this build cannot read,
    # so that relation is named first.
    unreadable = others.unreadable_holder(key)
    hit = unreadable or others.holder(key)
    if hit is None:
        return
    theirs, other = hit
    if unreadable is not None:
        text = _TEXT["name_unreadable"].format(name=input.name, **_held_words(theirs, other))
    elif other.get("seed"):
        holder = f"the seed relation {other['name']}"
        if theirs is not None:
            holder = f"{theirs}, an alias of {holder}"
        key = "name_reserved" if _reserved(other) else "name_inherited"
        text = _TEXT[key].format(
            name=input.name, holder=holder, other=other["name"], namespace=input.namespace
        )
    elif theirs is None:
        commands = _commands(other, input.namespace)
        text = _TEXT["name_taken"].format(name=input.name, **commands, **_other(other))
    else:
        # Name the removal only when `other` alone holds the word and `_frees` says it frees
        # it; else `other`'s retire, which frees all its words. If another term holds the
        # word too, the refusal after this fix names it.
        template = "alias_taken_name"
        if others.count(key) > 1 or not _frees(theirs, other, input.name, own, layers):
            template = "alias_taken_name_retire"
        commands = _commands(other, input.namespace)
        text = _TEXT[template].format(
            name=input.name, alias=shlex.quote(theirs), **commands, **_other(other)
        )
    reason = "name_taken" if theirs is None else "alias_taken"
    raise ValidationError(text, reason=reason, field="name", **_who(other))


# A word another term holds: the alias holding it (None for the name) and that term's row.
_Holding = tuple[str | None, Mapping[str, Any]]
_TermKey = tuple[str, str]


class HolderWords(NamedTuple):
    """The words one term that applies holds (`LayersView.holder_words`)."""

    row: Mapping[str, Any]
    # each word it holds, by `key_text`, with the alias holding it (None for its name):
    # the name first, then the first alias that folds to each other word
    words: Mapping[str, str | None]
    unreadable: bool  # a relation this build cannot read (`_unreadable`)


@dataclass(frozen=True)
class _WordsHeld:
    """The words the terms that apply hold, by `key_text`, each with every term holding it
    (`LayersView.words_held`). A plan takes a term out and puts it back as it writes it
    (`PlanView.put`), and a check leaves the written term out by lookup (`_Others`), so
    neither indexes every term again."""

    by_word: dict[str, dict[_TermKey, HolderWords]] = field(default_factory=dict)

    def add(self, key: _TermKey, words: HolderWords) -> None:
        """Count in the words of the term `key`, which holds none here."""
        for word in words.words:
            self.by_word.setdefault(word, {})[key] = words

    def remove(self, key: _TermKey, words: HolderWords) -> None:
        """Take out the words `add` counted in for the term `key`."""
        for word in words.words:
            holders = self.by_word[word]
            del holders[key]
            if not holders:
                del self.by_word[word]


class _Others(NamedTuple):
    """The words every term that applies but `own` holds (`_check_names`)."""

    held: _WordsHeld
    own: _TermKey

    def holder(self, word: str) -> _Holding | None:
        """The other term that holds `word` first, by its name before an alias and then by
        (kind, name); None when no other term holds it."""
        holders = self._holders(word)
        first = min(holders, key=lambda h: (h[1].words[word] is not None, h[0]), default=None)
        return None if first is None else (first[1].words[word], first[1].row)

    def unreadable_holder(self, word: str) -> _Holding | None:
        """The first by (kind, name) of the relations this build cannot read that hold
        `word`; None when none does."""
        holders = [h for h in self._holders(word) if h[1].unreadable]
        first = min(holders, key=lambda h: h[0], default=None)
        return None if first is None else (first[1].words[word], first[1].row)

    def _holders(self, word: str) -> list[tuple[_TermKey, HolderWords]]:
        return [(k, h) for k, h in self.held.by_word.get(word, {}).items() if k != self.own]

    def count(self, word: str) -> int:
        """How many other terms hold `word`, a term counted once however many of its words
        fold to it: retiring that term frees them all, and `_frees` says whether removing
        one alias does."""
        holders = self.held.by_word.get(word, {})
        return len(holders) - (self.own in holders)


def holder_row(t: ontology_layers.Term) -> Mapping[str, Any] | None:
    """The row a term that applies holds its words by (`LayersView.holders`); None for one
    that does not apply."""
    if t.status != "accepted":
        return None
    row = t.row or {"kind": t.kind, "name": t.name, "status": "accepted"}
    return {**row, "seed": True} if t.origin == "seed" else row


def holder_words(row: Mapping[str, Any]) -> HolderWords:
    words: dict[str, str | None] = {key_text(row["name"]): None}
    for alias in row_aliases(row):
        words.setdefault(key_text(alias), alias)
    return HolderWords(row, words, _unreadable(row))


def _unsent_alias(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    relation: RelationDef | None,
    alias: str,
    own: tuple[str, ...],
    others: _Others,
    layers: LayersView,
) -> tuple[str, dict[str, str]]:
    """The key of the refusal text for `alias` and the words that text adds. `alias` is one
    of `own`, the aliases the term serves after the write; the write did not send it, and
    another term holds it. `relation` is the relation verb the write stores, None for
    another kind. `others` names the holder of each folded word another term holds and how
    many other terms hold it (`_check_names`); `layers` holds the namespace's rows. The
    first fix changes no other term: the same write sending `rest`, the aliases of `own` no
    other term holds, with another relation field or alias set when that write would follow
    the seed and serve an alias another term holds (`_still_held`). The second has the
    holder give `alias` up: by removing it where that frees the term (`_frees`), by
    retiring otherwise, or by hiding a seed relation, which a namespace never retires; a
    decision relation, which it never hides either, gets no other. It is named only when no
    other alias of `own` is held and `others` counts one term for `alias`, so that one
    command frees every alias of `own` other terms hold. It is never named for a relation
    this build cannot read (`_unreadable`), whose `set` and `retire` this server refuses."""
    key = key_text(alias)
    # `rest` leaves out every alias another term holds, so the same write sending it is not
    # refused for the next one.
    rest = [a for a in own if others.holder(key_text(a)) is None]
    also_held = [a for a in own if a not in rest and key_text(a) != key]
    or_fix = ""
    hit = others.holder(key)
    assert hit is not None  # the caller found `alias` held
    theirs, other = hit
    if not also_held and others.count(key) == 1 and not _unreadable(other):
        commands = _commands(other, input.namespace)
        fix = command = ""
        if theirs is not None and _frees(theirs, other, input.name, own, layers):
            fix = f"remove the alias from {other['name']}"
            command = f"{commands['set']} --remove-alias {shlex.quote(theirs)}"
        elif not other.get("seed"):
            fix, command = f"retire {other['name']}", commands["retire"]
        elif not _reserved(other):  # a seed relation is hidden, never retired
            fix, command = f"hide {other['name']} in {input.namespace}", commands["hide"]
        if fix:  # none for a decision relation, which is neither hidden nor retired
            or_fix = f"; or {fix}: in Structure, or with `{command}`"
    words = {"name": input.name, "or_fix": or_fix}
    # The write keeps the stored aliases only when it sends none.
    stored_alias = input.aliases is None and alias in ((stored or {}).get("aliases") or ())
    source = "its stored" if stored_alias else "the seed relation's"
    seed_alias = None if relation is None else _still_held(input, stored, rest, others)
    if relation is not None and seed_alias is not None:
        if not relation.has_relation_fields():
            return "alias_seed", words
        # The write as sent keeps only aliases other terms hold as its relation fields, and
        # without them the seed it would follow serves `seed_alias`: named unless it is
        # `alias`.
        served = "it too"
        if seed_alias != alias:
            seed_hit = others.holder(key_text(seed_alias))
            assert seed_hit is not None  # `_still_held` found it held
            seed_words = _held_words(*seed_hit)
            served = "{alias}, already {held} of {kind_word} {other}".format(
                alias=seed_alias, **seed_words
            )
        return "alias_last_field", {**words, "source": source, "seed": served}
    by_set = ""
    # `loom ontology set` sends no relation field but aliases, so only such a write can be
    # one it sent: added to it, `--remove-alias` sends `rest` and keeps every other field.
    # Another client makes such a write too, so the clause says when it applies.
    if set(input.relation_fields()) <= {"aliases"}:
        flags = " ".join(f"--remove-alias {shlex.quote(a)}" for a in own if a not in rest)
        by_set = (
            f", or, if `loom ontology set` sent this write, by adding `{flags}` to that command"
        )
    removed = "the alias"
    if also_held:
        removed = f"it and every other alias another term holds ({', '.join(also_held)})"
    return "alias_kept", {
        **words,
        "source": source,
        "removed": removed,
        "rest": json.dumps(rest, ensure_ascii=False),
        "by_set": by_set,
    }


def _still_held(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    rest: list[str],
    others: _Others,
) -> str | None:
    """The first alias whose folded form another term holds (`others`) that the relation verb
    serves when the same write sends `rest` as its aliases beside the relation fields it
    sends; None for none. `rest` holds none, so only a relation that write stores
    (`_candidate`) with no relation field set serves one: it follows the seed relation and
    serves the seed's."""
    after = _candidate(input, stored, {**input.relation_fields(), "aliases": rest})
    held = relations.inherited(after).aliases
    return next((a for a in held if others.holder(key_text(a)) is not None), None)


def _frees(
    theirs: str,
    other: Mapping[str, Any],
    name: str,
    own: Iterable[str],
    layers: LayersView,
) -> bool:
    """Whether removing the alias `theirs` from `other`, as `loom ontology set
    --remove-alias` does, frees the term `name`, which serves the aliases `own`: the
    register of `other` that the removal makes passes its definition and name checks over
    the namespace's `layers`, and `other` then serves no alias that folds as one of the
    term's words, which would refuse the term again. A word of a third term that folds as
    `theirs` is left to the callers, which count the terms holding it (`_Others.count`). The
    callers never pass a relation this build cannot read (`_unreadable`). Another kind serves
    its other stored aliases. A relation verb is stored as `_candidate` builds it, over the
    fields it serves: one of a seed relation's name left with no relation field follows
    that seed, spelling its inverse and aliases; any other becomes a memory verb that
    serves no alias."""
    rel = _served_relation(other)
    left = tuple(a for a in _served_aliases(other.get("aliases"), rel) if a != theirs)
    if rel is not None:
        after = replace(rel, aliases=left)
        if _definition_refusal(after, layers, attributes_max=None) is not None:
            return False
        left = relations.inherited(after).aliases
    keys = {key_text(a) for a in left}
    if keys & {key_text(name), *map(key_text, own)}:
        return False
    # The removal's name check compares `left` with the words of every other accepted term
    # as stored, the refused term's included (`_check_names`).
    others = _Others(layers.words_held, (other["kind"], other["name"]))
    return not any(others.count(k) for k in keys)


def _unreadable(row: Mapping[str, Any]) -> bool:
    """Whether `row` is a relation verb this build cannot parse (`relations.from_row`): a
    register of it that sends fewer than all seven relation fields is refused
    `relation_unreadable` (`_candidate`), so no refusal names a `loom ontology set` or
    `retire` of it."""
    return row["kind"] == "relation_verb" and relations.from_row(row) is None


def _held_words(theirs: str | None, other: Mapping[str, Any]) -> dict[str, str]:
    """The words that say how `other` holds a word: as its name, or as its alias `theirs`."""
    return {"held": "the name" if theirs is None else "an alias", **_other(other)}


def _other(row: Mapping[str, Any]) -> dict[str, str]:
    return {"kind_word": KIND_WORD.get(row["kind"], row["kind"]), "other": row["name"]}


def _who(row: Mapping[str, Any]) -> dict[str, Any]:
    """The detail that names the entry a refusal points at, `other_origin: seed` when it
    is a seed relation, which a hide frees rather than a retire, and `other_reserved` when
    it is a decision relation, which nothing frees."""
    seed: dict[str, Any] = {"other_origin": "seed"} if row.get("seed") else {}
    if _reserved(row):
        seed["other_reserved"] = True
    return {"other_kind": row["kind"], "other": row["name"], **seed}


def _reserved(row: Mapping[str, Any]) -> bool:
    """Whether a word's holder (`_Others.holder`) is a decision relation, which no hide frees."""
    return bool(row.get("seed")) and relations.is_reserved(str(row["name"]))


def _commands(row: Mapping[str, Any], namespace: str) -> dict[str, str]:
    """The `loom ontology` commands that edit, retire and hide the entry `row`, each value
    quoted for a shell: a name may hold a space."""
    tail = ["--kind", row["kind"], "--namespace", namespace]
    return {
        verb: shlex.join(["loom", "ontology", verb, row["name"], *tail])
        for verb in ("set", "retire", "hide")
    }


@dataclass(frozen=True, slots=True)
class RefView:
    """What a reader may see of an entry's code refs: the repositories it may read, every
    configured repository's owner/name by id, and whether it is an admin of the
    namespace, the only reader told a ref is unresolved. `unread`: the registry or a
    grant could not be read, so a repository left out may be one the reader reads."""

    readable: frozenset[str] = frozenset()
    names: Mapping[str, str] = field(default_factory=dict)
    admin: bool = False
    unread: bool = False

    def repository(self, repo_id: str) -> str | None:
        """The owner/name of a repository the reader may read; None for any other."""
        return self.names.get(repo_id) if repo_id in self.readable else None


@dataclass(frozen=True, slots=True)
class Refs:
    final: list[str]  # the refs the entry stores after the write, id form
    view: RefView  # how the writer sees them, and the refs stored before
    resolved: list[ResolvedRef] = field(default_factory=list)  # the sent refs, resolved


async def _final_refs(
    input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None, live: Sequence[RefRow]
) -> Refs:
    """The refs the entry stores after the write: those sent, resolved, then the stored
    ones the writer cannot read, which a write never drops; the stored ones when none are
    sent. A sent ref equal to a stored one whose live row is not Missing is kept as
    stored, unresolved."""
    org, ns = input.org, input.namespace
    stored_refs = list((stored or {}).get("code_refs") or [])
    if input.code_refs is None:
        return Refs(stored_refs, await ref_view(org, stored_refs, admin=True))
    resolved = []
    if input.code_refs:
        shown = {r["declared"]: r["shown_state"] for r in live}
        resolved = await code_refs.resolve_refs(
            org, ns, input.code_refs, stored={ref: shown.get(ref, "") for ref in stored_refs}
        )
    sent = [r.stored for r in resolved]
    view = await ref_view(org, [*stored_refs, *sent], admin=True)
    hidden = [r for r in stored_refs if split_stored(r)[0] not in view.readable]
    final = list(dict.fromkeys([*sent, *hidden]))
    if len(final) > CODE_REFS_MAX:
        clause = f", {len(hidden)} of them in repositories you cannot read" if hidden else ""
        text = _TEXT["code_refs_max"].format(max=CODE_REFS_MAX, n=len(final), hidden=clause)
        raise ValidationError(text, reason="code_refs_max", count=len(final), hidden=len(hidden))
    return Refs(final, view, resolved)


def ref_rows_move(stored: Mapping[str, Any] | None, final: Sequence[str], live_after: bool) -> bool:
    """Whether a write moves the entry's ref rows: it holds a ref before or after (`final`),
    and its refs or whether they are followed (`live_after`, `ontology_layers.refs_live`)
    changed."""
    before = (stored or {}).get("code_refs") or []
    was_live = stored is not None and refs_live(str(stored["status"]))
    return bool(final or before) and (set(final) != set(before) or live_after != was_live)


async def write_ref_rows(
    key: tuple[str, str, str, str],
    live_after: bool,
    stored: Mapping[str, Any] | None,
    refs: Refs,
    live: Sequence[RefRow],
    actor: str,
) -> bool:
    """Make the ref rows of the entry `key` (org, namespace, kind, name) follow a write
    when its refs or whether they are followed (`live_after`, `ontology_layers.refs_live`)
    changed: in every code namespace of the refs before and after and of its live rows,
    under their leases, or left owed when one is held (`write_entry_rows`). True when
    rows were written or left owed; a write that changes no row takes no lease."""
    org, ns, kind, name = key
    if not ref_rows_move(stored, refs.final, live_after):
        return False
    before = list((stored or {}).get("code_refs") or [])
    affected = {r["code_namespace"] for r in live}
    try:
        affected |= set(ontology_refs.trunks_of(org, [*refs.final, *before]).values())
    except RegistryUnread as e:  # the hourly reconcile writes the rows of these refs
        degradations.partial("identity", "repo_registry_unread", e)
    await ontology_refs.write_entry_rows(
        org, ns, kind, name, resolved=refs.resolved, actor=actor, affected=affected
    )
    return True


def _vocabulary_columns(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    refs: list[str],
    seed: RelationDef | None,
) -> dict[str, Any]:
    """The vocabulary columns of the row: a field not sent keeps the stored value, an
    entity type's aliases among them; `ever_accepted` is 1 once the entry was accepted,
    which a seed relation was before the namespace first stores it."""
    held = stored or {}
    if input.status == "accepted":
        ever = 1
    elif stored is None:
        ever = int(seed is not None and seed.status == "accepted")
    else:  # a row a build before the column wrote reads 1: its history is unknown
        ever = int(held.get("ever_accepted", 1))
    columns = {
        "usage_notes": kept(input.usage_notes, held.get("usage_notes"), ""),
        "code_refs": refs,
        "transitive": int(kept(input.transitive, held.get("transitive"), False)),
        "ever_accepted": ever,
    }
    if input.kind == "entity_type":
        aliases = kept(input.aliases, held.get("aliases"), [])
        columns["aliases"] = list(dict.fromkeys(aliases))
    return columns


async def ref_view(org: str, refs: Sequence[str], *, admin: bool = False) -> RefView:
    """How the caller sees `refs`: the repositories among theirs it may read, and the
    org's repository names. No read for no refs. An unread registry leaves every ref
    unreadable, and a grant read that failed leaves its repository so, so each counts as
    hidden (closed); both are noted, so a client that sends the list back knows it is
    short."""
    if not refs:
        return RefView(admin=admin)
    try:
        names = {rid: r.name for rid, r in repositories_by_id(org).items()}
    except RegistryUnread as e:
        degradations.partial("identity", "repo_registry_unread", e)
        return RefView(admin=admin, unread=True)
    readable = await code_refs.readable_repo_ids(org, (split_stored(r)[0] for r in refs))
    unread = answered_unverified()
    if unread:
        degradations.partial("identity", "repo_gate_unverified")
    return RefView(readable, names, admin, unread)


def _candidate(
    input: NamespaceRegisterOntologyInput, stored: Mapping[str, Any] | None, sent: dict[str, Any]
) -> RelationDef:
    """The entry a call that sends the relation fields `sent` stores, under the call's
    name, status, description and cardinality. Without a relation field it keeps the
    stored ones, so an entry at their defaults goes on following the seed. Each one sent
    replaces its own over the fields the list serves for the name: the stored entry's, or
    the seed's when the entry follows it or the namespace has none, which this call then
    copies. A stored entry this build cannot read is replaced only by a call that sends
    all seven relation fields. A stored derived rule is kept when no field is sent;
    sending one refuses unless the rule is retired, which it then replaces."""
    base = RelationDef(input.name)
    if stored is not None:
        parsed = relations.from_row(stored)
        if parsed is None and len(sent) < len(RELATION_FIELDS):
            raise ValidationError(
                _TEXT["relation_unreadable"].format(name=input.name), reason="relation_unreadable"
            )
        base = parsed or base
    if sent:
        if base.derived and base.status != "tombstoned":
            text = _TEXT["relation_kind_change_to_stored"].format(name=input.name)
            raise ValidationError(text, reason="relation_kind_change", field=next(iter(sent)))
        base = relations.inherited(replace(base, derived=""))
    changed: dict[str, Any] = {}
    for name, value in sent.items():
        if name == "direction":
            value = relations.split_direction(value)
        elif name == "attributes":
            value = tuple(AttributeDef(a.name, a.type, tuple(a.enum), a.required) for a in value)
        elif isinstance(value, list):
            value = tuple(value)
        changed[name] = value
    return replace(
        base,
        name=input.name,
        status=input.status,
        description=input.description,
        cardinality=input.cardinality,
        **changed,
    )


def _derived_candidate(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    defs: list[RelationDef],
    declared: Mapping[str, facet_counts.DeclaredField],
) -> RelationDef:
    """The derived rule this call stores, with no relation fields, under the call's name,
    status, description and cardinality. A seed relation's name, or a live relation's, is
    a stored relation and refuses; so does a path `derived_rules.parse` refuses over the
    seed and the namespace's relations `defs`, at the status they serve, but its own, and
    a facet to project that is not among the `declared` ones. A decision relation's name
    takes no live rule."""
    derived = input.derived
    assert derived is not None
    if input.status != "tombstoned" and relations.is_reserved(input.name):
        raise _refusal(relations.Refusal("relation_reserved", "name", input.name))
    live = stored is not None and stored["status"] != "tombstoned"
    if seed_name(input.kind, input.name):
        # A seed relation is hidden, never retired, so its name never frees.
        text = _TEXT["relation_kind_change_seed"].format(name=input.name)
        raise ValidationError(text, reason="relation_kind_change", field="derived")
    if live and not (stored or {}).get("derived_json"):
        text = _TEXT["relation_kind_change_to_derived"].format(name=input.name)
        raise ValidationError(text, reason="relation_kind_change", field="derived")
    steps = [derived_rules.Step(s.relation, s.direction, s.optional) for s in derived.path]
    rule = derived_rules.parse(
        input.name,
        steps,
        derived.project,
        relations.index([d for d in defs if d.name != input.name]),
        max_path=settings.knowledge_derived_rule_max_path,
    )
    if rule.project:
        _check_project(rule.project, declared)
    return RelationDef(
        input.name,
        status=input.status,
        description=input.description,
        cardinality=input.cardinality,
        derived=derived_rules.to_json(rule),
    )


async def _declared_facets(
    input: NamespaceRegisterOntologyInput,
) -> Mapping[str, facet_counts.DeclaredField]:
    """The facet fields the namespace's sources declare, for a rule that projects one;
    none for any other register. Read before the scope's claim: the fields are the
    sources', which the claim does not guard, and a read under it would hold every other
    register of the namespace behind it."""
    if input.derived is None or not input.derived.project:
        return {}
    return await declared_facets(input.org, input.namespace)


async def declared_facets(org: str, namespace: str) -> Mapping[str, facet_counts.DeclaredField]:
    """The facet fields the namespace's sources declare, which a derived rule that
    projects one is checked against (`_check_project`)."""
    # Imported where it is called: it reaches the document write path, which loads this
    # module's relation registry.
    from server.knowledge.app import facet_reads

    return await facet_reads.declared(org, [namespace])


def _check_project(field: str, declared: Mapping[str, facet_counts.DeclaredField]) -> None:
    """Refuses a facet to project that no source of the namespace declares, so a
    misspelt one is refused here rather than projecting nothing. The refusal names the
    declared fields in `declared` and `declared_more`, as a search's does."""
    if field not in declared:
        shown, more = facet_counts.declared_named(declared)
        text = _TEXT["unknown_facet"].format(field=field, fields=", ".join(shown) or "none")
        raise ValidationError(
            text,
            reason="unknown_facet",
            field="derived.project",
            declared=shown,
            declared_more=more,
        )


def _check_definition(candidate: RelationDef, layers: LayersView, *, attributes_sent: bool) -> None:
    """Refuses a definition the registry does not take, checked against the namespace's
    other relations and the seed (`LayersView.spelled_by`). The attribute limit holds for
    attributes the call sends, so an entry stored with more before the limit was lowered
    can still be retired."""
    limit = settings.knowledge_relation_attributes_max if attributes_sent else None
    refused = _definition_refusal(candidate, layers, attributes_max=limit)
    if refused is not None:
        raise _refusal(refused, limit)


def _refusal(refused: relations.Refusal, limit: int | None = None) -> ValidationError:
    """A registry refusal as the register answers it, in its `_TEXT` words."""
    text = _TEXT[refused.reason].format(
        field=refused.field,
        detail=refused.detail,
        other=refused.other,
        max=limit,
        rule=relations.NAME_RULE,
    )
    return ValidationError(text, reason=refused.reason, field=refused.field)


def _definition_refusal(
    candidate: RelationDef, layers: LayersView, *, attributes_max: int | None
) -> relations.Refusal | None:
    """The first refusal of `candidate` against the seed and the namespace's relations but
    its own (`relations.check_definition`, which leaves out a spelling of its own name),
    or None."""
    return relations.check_definition(candidate, layers.spelled_by, attributes_max=attributes_max)


def _check_spellings(
    candidate: RelationDef,
    stored: Mapping[str, Any] | None,
    layers: LayersView,
    sent: Mapping[str, Any],
    *,
    claims: bool,
) -> None:
    """A relation verb whose name, inverse or alias the triple writer would store as one
    character, as the spelling of another verb memory facts use or of a pending one
    (`LayersView.spelling_claims`), or as one form read from both ends is refused: neither
    verb would read that form. A spelling the stored term already claims is not checked
    again, so a collision stored before this check never blocks an edit; one restored from
    retired is checked whole. A row that claims no spelling once written (`claims` false:
    retired, hidden, or a seed relation memory facts do not use) checks nothing.
    An inverse or alias a seed relation's save takes from the seed, in a relation field
    the save does not send (`sent`) or in every field of a save left following the seed,
    is checked too, and its refusal says so: the first save of `fixes` that sends no
    inverse, as one of a description or aliases alone, stores the seed's `fixed_by`."""
    if not claims:
        return
    before = None
    if stored and stored["status"] in ("accepted", "pending"):
        before = _served_relation(stored)
    known = {spelling for spelling, _inverse in before.spellings()} if before else set()
    served = relations.inherited(candidate)
    hit = layers.spelling_claims.collides(served, known=known)
    if hit is None:
        return
    words: dict[str, Any] = {"spelling": hit.spelling, "stored": hit.stored}
    if hit.reason == "relation_name_unstorable":
        copula = relations.fold(hit.spelling).partition("_")[0] in _COPULAS
        text = _TEXT["relation_name_copula" if copula else hit.reason].format(**words)
        raise ValidationError(text, reason=hit.reason, field=hit.field, **words)
    holder = _HOLDER_WORDS[hit.role or "name"].format(verb=hit.other, spelling=hit.other_spelling)
    if hit.other == candidate.name:  # two of its own spellings, read from both ends
        holder = f"{hit.other_spelling}, its own {hit.role}"
    origin = "seed" if seed_name("relation_verb", hit.other) else "namespace"
    text = _TEXT[hit.reason].format(holder=holder, **words)
    # The spelling is the seed's, which the request never sent, when the save leaves the
    # entry following the seed, or leaves out the field that holds it and takes the fields
    # it leaves out from the seed: say where it comes from and how to store the term
    # without it.
    field_name = hit.field.partition("[")[0]  # `aliases[2]` is in the field `aliases`
    seeded = served is not candidate or (
        field_name not in sent and _takes_seed(candidate.name, stored)
    )
    if field_name != "name" and seeded:
        role, way = _seed_way_out(served, hit)
        free = _freed_by(hit.other, origin, layers)
        text = _TEXT["relation_spelling_seed"].format(
            name=candidate.name, role=role, holder=holder, free=free, way=way, **words
        )
    # A decision relation takes no hide, so a client names none (`_who`).
    reserved = origin == "seed" and relations.is_reserved(hit.other)
    raise ValidationError(
        text,
        reason=hit.reason,
        field=hit.field,
        other_kind="relation_verb",
        other=hit.other,
        other_origin=origin,
        other_spelling=hit.other_spelling,
        **({"other_reserved": True} if reserved else {}),
        **words,
    )


def _freed_by(other: str, origin: str, layers: LayersView) -> str:
    """What frees a spelling the relation `other` holds in stored form (`_check_spellings`).
    A seed relation holds it while memory facts use it or as a pending copy, and a hide
    frees it in both, as a retire frees the namespace's own verb; a decision relation takes
    no hide, so Stop using frees the one and follow drops the copy."""
    if origin != "seed":
        return f"retire {other}"
    if not relations.is_reserved(other):
        return f"hide {other}"
    term = layers.terms.get("relation_verb", other)
    copy = memory_fact_def(term) if term is not None else None
    if copy is not None and copy.status == "pending":
        return f"drop the pending copy of {other} with follow"
    return f"stop using {other} for memory facts"


def _takes_seed(name: str, stored: Mapping[str, Any] | None) -> bool:
    """Whether a save of the relation `name` takes each relation field it does not send
    from the seed (`_candidate`): a seed name with no stored entry, or with one that has no
    relation field of its own."""
    if relations.seed_entry(name) is None:
        return False
    if stored is None:
        return True
    held = relations.from_row(stored)
    return held is not None and not held.has_relation_fields()


def _seed_way_out(served: RelationDef, hit: Collision) -> tuple[str, str]:
    """The role of the seed spelling `hit` refuses in `served`, the relation a save stores,
    and how that save leaves the spelling out: by its own value of the field, or, when
    `served` has no other relation field, by another spelling or another field, since a
    save left with none follows the seed again."""
    if hit.field == "inverse":
        role, left = "inverse", replace(served, inverse="")
    else:
        role, left = (
            "alias",
            replace(served, aliases=tuple(a for a in served.aliases if a != hit.spelling)),
        )
    way = _SEED_WAY_OUT[role if left.has_relation_fields() else "bare"]
    return role, way.format(name=served.name, spelling=hit.spelling, role=role)


def check_count(stored: Mapping[str, Any] | None, status: str, layers: LayersView) -> None:
    """A relation whose row becomes live at the stored `status` past
    `knowledge_relations_max` is refused; an edit or a retire of a live one is not. Memory
    verbs count, as they share the kind, and so does every seed relation's row that is not
    hidden (`ontology_layers.counts_live`), whether a register or a set_inherited action
    stores it."""
    if not counts_live(status) or (stored is not None and counts_live(stored["status"])):
        return
    limit = settings.knowledge_relations_max
    live = layers.live["relation_verb"]
    if live >= limit:
        raise ValidationError(
            _TEXT["relations_max"].format(count=live, max=limit),
            reason="relations_max",
            count=live,
            limit=limit,
        )


def check_entries(
    namespace: str, stored: Mapping[str, Any] | None, status: str, layers: LayersView
) -> None:
    """A term whose row becomes live at the stored `status` past
    `namespace_ontology_entries_max` is refused, whatever its kind; an edit or a retire of
    a live one is not. Every row that is not hidden counts (`counts_live`), a seed
    relation's included, as every replica caches each one."""
    if not counts_live(status) or (stored is not None and counts_live(stored["status"])):
        return
    limit = settings.namespace_ontology_entries_max
    live = sum(layers.live.values())
    if live >= limit:
        raise entries_refusal(namespace, live, limit)


def entries_refusal(namespace: str, live: int, limit: int) -> ValidationError:
    """The refusal of a write past `namespace_ontology_entries_max`."""
    text = _TEXT["ontology_entries_max"].format(namespace=namespace, count=f"{live:,}")
    return ValidationError(text, reason="ontology_entries_max", count=live, limit=limit)


_LIVE_TYPE: Final = ("accepted", "pending")


def live_type(row: Mapping[str, Any]) -> type_tree.TypeEntry | None:
    """The entity type a row stores as the parent type checks read it; None for a row of
    another kind or a type that is not live."""
    if row["kind"] != "entity_type" or row["status"] not in _LIVE_TYPE:
        return None
    return type_tree.TypeEntry(
        str(row["name"]), str(row["status"]), parent=row.get("parent_type") or ""
    )


# The subtypes a `type_has_children` text names before it counts the rest.
_CHILDREN_LISTED: Final = 5


def _check_types(
    input: NamespaceRegisterOntologyInput,
    stored: Mapping[str, Any] | None,
    row: Mapping[str, Any],
    layers: LayersView,
) -> None:
    """An entity type's parent type, over the live entity types read with the row written
    (`type_tree.check_parent`), when the write sets it or changes the type's status: a
    chain cut before the check, as by an older build's retire, never blocks another edit.
    A retire that sets a parent type is refused one the namespace holds no entity type of,
    at any status, that the apply's plan does not add either, or one that loops
    (`type_tree.check_loop`). A type that leaves the live types is refused while a live
    type names it as its parent type, and one that becomes pending, by a demote or a
    restore, while an accepted type does (`type_tree.check_retire`)."""
    # The view's live types and their subtypes by parent type, read once per view rather
    # than per write; the walks down never step onto the type itself, so its stored link to
    # its parent type never counts.
    live, children = layers.live_types, layers.type_children
    before = str(stored["status"]) if stored is not None else ""
    status, parent = str(row["status"]), str(row["parent_type"])
    moved = parent != str((stored or {}).get("parent_type") or "")
    written = type_tree.TypeEntry(input.name, status, parent=parent)
    types: Mapping[str, type_tree.TypeEntry] = ChainMap({input.name: written}, live)
    refused = None
    if status in _LIVE_TYPE:
        if before != status or moved:
            refused = type_tree.check_parent(types, children, input.name)
    elif parent and moved:
        # A retired type may name a parent type that is retired too, as an exported subtree
        # does; the restore that makes the type live checks its parent type in full. The
        # register reads the parent type's row at any status. An apply takes one its plan
        # adds before the add is written: the add may take a name the retire frees, so the
        # retire goes first (`ontology_plan.write_order`).
        if layers.terms.get("entity_type", parent) is None and parent not in layers.types_added:
            refused = type_tree.Refusal("parent_type_unknown")
        else:
            refused = type_tree.check_loop(types, input.name)
    if refused:
        raise _type_refusal(input, refused, parent, status)
    if status not in (before, "accepted"):
        # A pending parent type holds no accepted subtype; a retired one, none at all. A
        # restore to pending is checked too: an older build's retire may have left
        # accepted subtypes naming the type.
        accepted_only = status in _LIVE_TYPE
        if refused := type_tree.check_retire(
            types, children, (input.name,), accepted_only=accepted_only
        ):
            raise _type_refusal(input, refused, parent, status)


def _type_refusal(
    input: NamespaceRegisterOntologyInput,
    refused: type_tree.Refusal,
    parent: str,
    status: str,
) -> ValidationError:
    """The refusal of `_check_types`, placed on the field it names, with the chain or the
    subtypes it names in `detail`; `status` is the one the write leaves the type at."""
    words = {"name": input.name, "namespace": input.namespace, "parent": parent}
    text_key: str = refused.reason
    detail: dict[str, Any] = {"field": "parent_type"}
    if refused.reason == "parent_type_pending":  # the CLI offers to accept both
        detail["parent"] = parent
    if refused.reason == "parent_type_unknown" and status not in _LIVE_TYPE:
        text_key = "parent_type_unknown_retired"
    if refused.chain:
        detail["chain"] = list(refused.chain)
        words |= {
            "chain": " > ".join(refused.chain),
            "n": str(len(refused.chain) - 1),
            "leaf": refused.chain[-1],
            "max": str(type_tree.MAX_ABOVE),
        }
    if refused.children:
        shown = list(refused.children[:_CHILDREN_LISTED])
        if more := len(refused.children) - len(shown):
            shown.append(f"{more} more")
        named = shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} and {shown[-1]}"
        them = "it" if len(refused.children) == 1 else "them"
        words |= {"parent": refused.parent, "children": named, "them": them}
        detail = {"field": "status", "children": list(refused.children)}
        if status == "pending":  # only accepted subtypes block it, so they may go pending too
            text_key = "type_has_children_pending"
    text = _TEXT[text_key].format(**words)
    return ValidationError(text, reason=refused.reason, **detail)


def relation_columns(rel: RelationDef) -> dict[str, Any]:
    """The stored relation columns of a definition, each list without repeats: the checks
    ran on the lists as sent, so a refusal named the request's path."""
    return {
        "inverse": rel.inverse,
        "direction": relations.direction_text(rel.direction),
        "authority_class": rel.authority_class,
        "from_types": list(dict.fromkeys(rel.from_types)),
        "to_types": list(dict.fromkeys(rel.to_types)),
        "attributes": relations.attributes_json(rel.attributes),
        "aliases": list(dict.fromkeys(rel.aliases)),
        "derived_json": rel.derived,
    }


def _relation_defs(rows: Iterable[Mapping[str, Any]]) -> tuple[list[RelationDef], list[str]]:
    """The relation verbs among stored rows as definitions at the status links read them
    (a seed relation's row that applies is accepted, a hidden one retired:
    `ontology_layers.served_status`), and the names of those this build cannot parse,
    which the caller warns of (`_warn_unread`)."""
    defs: list[RelationDef] = []
    unread: list[str] = []
    for r in rows:
        if r["kind"] != "relation_verb":
            continue
        d = term_of(r).relation
        if d is None:
            unread.append(str(r["name"]))
        else:
            defs.append(d)
    return defs, unread


def _warn_unread(unread: Sequence[str], *, reads: int | None = None) -> None:
    """One warning for relation entries this build cannot parse, when there are any; from
    a caller that warns at most once an interval, with how many of its reads met such
    entries since its last line (`reads`, this one included)."""
    if not unread:
        return
    since = "" if reads is None else f"; {reads} read(s) met such entries since the last line"
    log.warning(
        "%d relation entries cannot be read and are left out, links under them are "
        "refused (first: %s%s)",
        len(unread),
        unread[0],
        since,
    )


# `load_relations_of` reads uncached on a request, so the entries a later release wrote
# are warned of once a minute at most, as a cached snapshot warns once per build.
_UNREAD_OF = LogEvery(60.0)


def _relation_wire(rel: RelationDef) -> dict[str, Any]:
    """The relation fields as an entry serves them, the attributes as objects, and a
    derived rule's path; an empty one for a rule this build cannot read, which is still
    a rule: no step may follow it."""
    derived = None
    if rel.derived:
        rule = derived_rules.from_json(rel.name, rel.derived)
        derived = _OntologyDerivedRule(path=[]) if rule is None else _derived_wire(rule)
    return {
        "inverse": rel.inverse,
        "direction": relations.direction_text(rel.direction),
        "authority_class": rel.authority_class,
        "from_types": list(rel.from_types),
        "to_types": list(rel.to_types),
        "attributes": [
            _RelationAttribute(name=a.name, type=a.type, enum=list(a.enum), required=a.required)
            for a in rel.attributes
        ],
        "aliases": list(rel.aliases),
        "derived": derived,
    }


def _derived_wire(rule: derived_rules.DerivedRule) -> _OntologyDerivedRule:
    steps = [
        _OntologyDerivedStep(relation=s.relation, direction=s.direction, optional=s.optional)
        for s in rule.path
    ]
    return _OntologyDerivedRule(path=steps, project=rule.project)


def shown_refs(refs: Iterable[str], view: RefView) -> tuple[list[str], list[str]]:
    """The refs in repositories `view` reads, in display and in id form, in order."""
    shown: list[str] = []
    declared: list[str] = []
    for ref in refs:
        repo_id, path, symbol = split_stored(ref)
        if name := view.repository(repo_id):
            shown.append(shown_ref(name, path, symbol))
            declared.append(ref)
    return shown, declared


def served_entry(
    row: Mapping[str, Any],
    view: RefView,
    delivery: Delivery,
    live: Sequence[RefRow] = (),
    warnings: Sequence[tuple[str, str]] = (),
) -> _OntologyEntry:
    """A stored entry as the register answers it, and the list once `_listed`: at the
    status every reader reads (`ontology_layers.served_status`) with its layer state, a
    relation verb with its relation fields, an entry of a seed name with every one at its
    default taking the seed's, an entity type with its aliases, the code refs in
    repositories `view` reads,
    in display and in id form, each with its state from the entry's `live` rows (the
    others only counted, and only said to be stale), whether agents are told it, and the
    (code, text) of its `warnings`. A relation verb of a decision relation's name is
    `reserved`, and a live relation that loses spellings to a decision relation is
    `shadowed`."""
    fields = _kind_fields(row)
    refs = list(row.get("code_refs") or ())
    shown, declared = shown_refs(refs, view)
    stale = stale_rows(row, live)
    term = term_of(row)
    status = term.status
    return _OntologyEntry(
        kind=str(row["kind"]),
        name=str(row["name"]),
        status=status,
        origin=term.origin,
        copy_of=term.copy_of,
        hidden=term.hidden,
        memory_facts=term.memory_facts,
        memory_facts_own=term.memory_facts_own,
        warnings=[TermWarning(code=c, text=t) for c, t in warnings],
        description=served_description(row),
        cardinality=str(row.get("cardinality") or ""),
        created_by=str(row.get("created_by") or ""),
        updated_at=row["updated_at"],
        usage_notes=str(row.get("usage_notes") or ""),
        code_refs=shown,
        code_refs_declared=declared,
        code_refs_hidden=len(refs) - len(declared),
        transitive=bool(row.get("transitive")),
        refs=ref_states(row, live, view),
        possibly_stale=bool(stale),
        stale_hidden=any(view.repository(r["repo_id"]) is None for r in stale),
        rejected=term.origin == "namespace"
        and status == "tombstoned"
        and not row.get("ever_accepted", 1),
        delivered=(str(row["kind"]), str(row["name"])) in delivery.delivered,
        sha256=entry_sha256(row, declared),
        reserved=row["kind"] == "relation_verb" and relations.is_reserved(str(row["name"])),
        shadowed=_shadowed(row),
        source=str(row.get("source") or ""),
        **fields,
    )


def stale_rows(entry: Mapping[str, Any], live: Iterable[RefRow]) -> list[RefRow]:
    """The live rows of an accepted entry (`ontology_layers.refs_live`) that read renamed,
    changed or missing, of refs it still stores: a row of a ref removed or of an entry
    retired a moment ago (by a register whose rows follow it) flags nothing."""
    if not refs_live(str(entry["status"])):
        return []
    held = set(entry.get("code_refs") or ())
    return [r for r in live if r["declared"] in held and r["shown_state"] in STALE_SHOWN]


def ref_states(
    entry: Mapping[str, Any], live: Iterable[RefRow], view: RefView
) -> list[_OntologyRef]:
    """An accepted entry's refs in repositories `view` reads, in the entry's order, each
    with the state of its live row; a ref with no row yet reads pending. None for an
    entry not accepted (`ontology_layers.refs_live`), whose refs are not followed."""
    if not refs_live(str(entry["status"])):
        return []
    by_ref = {r["declared"]: r for r in live}
    out: list[_OntologyRef] = []
    for ref in entry.get("code_refs") or ():
        repo_id, path, symbol = split_stored(ref)
        if (name := view.repository(repo_id)) is None:
            continue
        shown = shown_ref(name, path, symbol)
        if (r := by_ref.get(ref)) is None:
            out.append(_OntologyRef(ref=shown, declared=ref, state="pending"))
            continue
        state = r["shown_state"]
        moved = state in ("current", "renamed", "changed") and (
            r["path"] != path
            or (bool(symbol) and not names_symbol(symbol, r["qualified_name"], path))
        )
        stale = state in STALE_SHOWN
        # the stored words, checked by the model
        fields = {
            "ref": shown,
            "declared": ref,
            # nothing a reader who is not an admin can do completes the check
            "state": "current" if state == "unresolved" and not view.admin else state,
            "now": shown_ref(name, r["path"], r["qualified_name"]) if moved else "",
            "change": r["change_kind"] if state == "changed" else "",
            "commit": r["last_change_commit"] if stale else "",
            "signature_before": r["baseline_signature"] if stale else "",
            "signature_now": r["checked_signature"] if stale else "",
            "members_before": r["members_before"],
            "members_now": r["members_now"],
            "since": r["state_since"],
            "confirmed_by": r["confirmed_by"],
            "confirmed_at": r["confirmed_at"],
            "confirmed_note": r["confirmed_note"],
        }
        out.append(_OntologyRef.model_validate(fields))
    return out


def _kind_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """The fields an entry serves by its kind: a relation verb's relation fields, the
    seed's where the entry follows it, an entity type's spec and parent type, and the
    aliases of any kind (`_served_aliases`)."""
    rel = _served_relation(row)
    fields = _relation_wire(rel) if rel is not None else {}
    if row["kind"] == "entity_type":
        fields["entity"] = stored_spec(str(row.get("entity_spec") or ""))
        fields["parent_type"] = str(row.get("parent_type") or "")
    return {**fields, "aliases": list(_served_aliases(row.get("aliases"), rel))}


def _served_relation(row: Mapping[str, Any]) -> RelationDef | None:
    """A relation verb row as the registry serves it, the seed's fields where it follows
    the seed (`relations.inherited`); None for another kind and for a row this build
    cannot parse (`relations.from_row`)."""
    if row["kind"] != "relation_verb" or (rel := relations.from_row(row)) is None:
        return None
    return relations.inherited(rel)


def _served_aliases(aliases: Iterable[str] | None, rel: RelationDef | None) -> tuple[str, ...]:
    """The aliases an entry serves, from its stored `aliases` and `rel`, its relation as
    the registry serves it (`_served_relation`): a relation verb serves its relation's, the
    seed's where it follows the seed; any other entry, a relation row this build cannot
    parse included, its stored ones. The list serves these (`_kind_fields`), the `names`
    filter finds a term by them, and a register compares them (`_check_names`): a client
    checks a new name with the filter before it saves, and a register refuses a name only
    for a term the filter finds."""
    return rel.aliases if rel is not None else tuple(aliases or ())


def row_aliases(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The aliases a stored row serves (`_served_aliases`)."""
    return _served_aliases(row.get("aliases"), _served_relation(row))


def _folds_to(wanted: set[str], name: str, aliases: Iterable[str]) -> bool:
    """Whether the name or one of the aliases folds to a key of `wanted` (`key_text`). A
    filter: two entries that fold alike are both kept, and the client chooses."""
    return any(key_text(n) in wanted for n in (name, *aliases))


def seed_served(rel: RelationDef) -> _OntologyEntry:
    return _OntologyEntry(
        kind="relation_verb",
        name=rel.name,
        status=rel.status,
        description=rel.description,
        cardinality=rel.cardinality,
        created_by="",
        updated_at=_SEED_UPDATED_AT,
        origin="seed",
        reserved=rel.reserved,
        memory_facts=False,
        **_relation_wire(rel),
    )


def _listed(entry: _OntologyEntry) -> _OntologyEntry:
    """A stored entry as the list serves it. Links read a decision relation as the seed's
    whatever its row stores, so that row is listed with the seed's relation fields; its
    status, layer state, own fields and digest stay the row's, so a change sent back over
    it names the row it changes (`check_precondition`)."""
    if not entry.reserved:
        return entry
    return entry.model_copy(update=_relation_wire(SEED_BY_NAME[entry.name]))


def _shadowed(row: Mapping[str, Any]) -> bool:
    """Whether a namespace row is a live relation that loses spellings to a decision
    relation (`relations.shadowed`): named as one, which links no longer read at all, or
    listing one as its inverse or an alias. Structure lists a decision relation's row with
    the seed's relation fields (`_listed`), so the flag is how the admin sees the row's
    own."""
    if row["kind"] != "relation_verb" or is_hidden(str(row["status"])):
        return False
    rel = relations.from_row(row)
    return rel is not None and relations.shadowed(rel)


async def _listed_rows(
    org: str, ns: str, entries: Sequence[Mapping[str, Any]]
) -> dict[tuple[str, str], list[RefRow]]:
    """(kind, name) -> live ref rows, in one read of the namespace's, when any of the
    accepted `entries` (`ontology_layers.refs_live`) stores refs; only an accepted entry's
    rows are live."""
    if not any(refs_live(str(e["status"])) and e.get("code_refs") for e in entries):
        return {}
    by_entry: dict[tuple[str, str], list[RefRow]] = defaultdict(list)
    for r in await refs_store.for_namespace(org, ns):
        by_entry[(r["kind"], r["name"])].append(r)
    return by_entry


async def handle_namespace_list_ontology(
    input: NamespaceListOntologyInput,
) -> NamespaceListOntologyOutput:
    """List the namespace's vocabulary: its own terms and the seed relations, each at the
    status every reader reads it with its layer state and warnings, by kind and then name;
    with `names`, those with one of the names or aliases, compared in `key_text` space.
    The filters apply to the merged view, whose statuses a stored status alone does not
    give; the read leaves out only the rows no filtered answer needs (`read_entries`)."""
    rows, files = await asyncio.gather(
        store.read_entries(input.org, input.namespace, kind=input.kind, status=input.status),
        listed_files(input.org, input.namespace, input.files_source, "namespace.list_ontology"),
    )
    snap = ontology_layers.derive(_BASE, rows)
    warned = ontology_layers.term_warnings(snap)
    wanted = {key_text(n) for n in input.names}
    terms = [
        t
        for t in snap.terms.by_key.values()
        if input.kind in (None, t.kind)
        and input.status in (None, t.status)
        and input.origin in (None, t.origin)
    ]
    # Filtered by name before the view, so a lookup of one term checks only the
    # repositories of its own refs.
    shown = [
        t.row
        for t in terms
        if t.row is not None and (not wanted or _folds_to(wanted, t.name, row_aliases(t.row)))
    ]
    seeds = [
        t.relation
        for t in terms
        if t.row is None
        and t.relation is not None
        and (not wanted or _folds_to(wanted, t.name, t.relation.aliases))
    ]
    # A list of every accepted entry decides the entry cap (a seed relation with no row is
    # never told); under a kind, the seed origin or another status it is not checked, and
    # the answer says nothing of the namespace's delivery.
    unfiltered = (
        input.origin != "seed" and input.kind is None and input.status in (None, "accepted")
    )
    delivery = delivery_for(rows, unfiltered=unfiltered)
    view, counted = await asyncio.gather(
        ref_view(input.org, [ref for r in shown for ref in r.get("code_refs") or ()]),
        _type_counts(input, snap.types.accepted),
    )
    live = await _listed_rows(input.org, input.namespace, shown)
    if any(r["shown_state"] == "unresolved" for rows in live.values() for r in rows):
        admin = await authz.row_in_scope(input.org, input.namespace, Role.ADMIN, hides_answer=False)
        view = replace(view, admin=admin)
    entries = [
        _listed(served_entry(r, view, delivery, live.get(key, ()), warned.get(key, ())))
        for r in shown
        for key in [(str(r["kind"]), str(r["name"]))]
    ]
    entries += [seed_served(d) for d in seeds]
    entries.sort(key=lambda e: (e.kind, e.name))
    return NamespaceListOntologyOutput(
        entries=entries,
        org=input.org,
        namespace=input.namespace,
        derived_max_path=settings.knowledge_derived_rule_max_path,
        delivery=VocabularyDelivery(
            enabled=delivery.enabled, deliverable=delivery.deliverable, capped=delivery.capped
        )
        if unfiltered
        else None,
        extraction=ExtractionOffer(
            types_accepted=len(snap.types.accepted),
            offered_per_input=ontology_offer.OFFERED_ONTOLOGY_NAMES,
        ),
        section_warnings=[
            TermWarning(code=c, text=t)
            for c, t in ontology_layers.section_warnings(snap, input.namespace)
        ],
        type_counts=counted,
        files=files[0] if files else [],
        files_truncated=files[1] if files else False,
    )


async def listed_files(
    org: str, namespace: str, source: str | None, op: str
) -> tuple[list[AppliedFile], bool] | None:
    """The applied versions of the namespace's ontology files, latest first, at most
    `FILES_LISTED`, and whether more were applied; with `source`, that one. None when the
    read fails, noted as `<op>: files_unread` so a caller tells nothing recorded from
    nothing read."""
    try:
        with query_step_tag("ontology.files"):
            rows = await files_store.files(org, namespace, source=source)
    except Exception as e:  # noqa: BLE001 — the answer stands without the applied files
        degradations.partial(op, "files_unread", error_summary(e))
        return None
    listed = [applied_file(r) for r in rows[: files_store.FILES_LISTED]]
    return listed, len(rows) > files_store.FILES_LISTED


def applied_file(row: Mapping[str, Any]) -> AppliedFile:
    """One applied version as the wire serves it."""
    return AppliedFile(
        source=str(row["source"]),
        commit=str(row["commit_sha"]),
        at=row["applied_at"],
        by=str(row["applied_by"]),
        terms_written=int(row["terms_written"]),
    )


async def _type_counts(
    input: NamespaceListOntologyInput, accepted: Collection[str]
) -> dict[str, int] | None:
    """The entities of each of `accepted` when the list asks for `counts`, else None."""
    if not input.counts:
        return None
    return await type_filter.type_counts(input.org, input.namespace, accepted)


def register_audit_subject(
    input: NamespaceRegisterOntologyInput, response: dict[str, Any]
) -> dict[str, Any]:
    """Before and after of the entry, never its free text, a code path or a writer's name:
    loom.audit_log outlives erasures. The description and usage notes as their length
    alone, since a hash of a short text confirms a guess of it, the attributes as their
    shape and a digest, and the code refs as their count
    and a digest of the id forms the writer reads beside the count of the others. A write
    never changes the refs its writer cannot read, so an equal digest means the refs were
    kept, and none of a repository the writer may not read can be guessed from it.
    `written` is false for a save of the term as it stood, which stored nothing."""
    return {
        "kind": input.kind,
        "name": input.name,
        "before": audited_entry(response.get("previous")),
        "after": audited_entry(response.get("entry")),
        "written": bool(response.get("written", True)),
    }


def audited_entry(entry: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    description = str(entry.get("description") or "")
    notes = str(entry.get("usage_notes") or "")
    declared = sorted(entry.get("code_refs_declared") or [])
    hidden = int(entry.get("code_refs_hidden") or 0)
    attributes = list(entry.get("attributes") or [])
    shape = [
        [a["name"], a["type"], bool(a.get("required")), len(a.get("enum") or [])]
        for a in attributes
    ]
    canonical = relations.attributes_json(
        AttributeDef(a["name"], a["type"], tuple(a.get("enum") or ()), bool(a.get("required")))
        for a in attributes
    )
    return {
        "status": entry.get("status", ""),
        # The entry's own verdict: a term accepted once and retired from pending is retired,
        # not rejected, which the two statuses alone cannot tell.
        "rejected": bool(entry.get("rejected")),
        "cardinality": entry.get("cardinality", ""),
        "origin": entry.get("origin", "namespace"),
        "reserved": bool(entry.get("reserved")),
        "shadowed": bool(entry.get("shadowed")),
        # a seed relation's layer state, which set_inherited_ontology changes alone
        "copy_of": entry.get("copy_of"),
        "hidden": bool(entry.get("hidden")),
        "memory_facts": entry.get("memory_facts"),
        "memory_facts_own": bool(entry.get("memory_facts_own")),
        "inverse": entry.get("inverse", ""),
        "direction": entry.get("direction", ""),
        "authority_class": entry.get("authority_class", ""),
        "from_types": list(entry.get("from_types") or []),
        "to_types": list(entry.get("to_types") or []),
        "aliases": list(entry.get("aliases") or []),
        "parent_type": entry.get("parent_type", ""),
        "attributes": shape,
        "attributes_sha256": sha256(canonical.encode()).hexdigest(),
        "description_chars": len(description),
        "usage_notes_chars": len(notes),
        "code_refs_count": len(declared) + hidden,
        "code_refs_sha256": sha256("\n".join([*declared, f"hidden={hidden}"]).encode()).hexdigest(),
        "transitive": bool(entry.get("transitive")),
        "entity_sha256": _spec_digest(entry.get("entity")),
        # relation and facet names only, as stored
        "derived": _canonical(entry["derived"]) if entry.get("derived") else "",
    }


def _spec_digest(spec: Mapping[str, Any] | None) -> str:
    """The sha256 of an entity spec's canonical JSON; '' for none."""
    if spec is None:
        return ""
    return sha256(_canonical(spec).encode()).hexdigest()


def _canonical(value: Mapping[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


# The snapshot of every namespace with no row: the seed relations, none used for memory
# facts. Built once per process.
_BASE: Final = ontology_layers.build_base()

# (org, namespace) -> (loaded_at_monotonic, snapshot), kept the TTL read at the put; the
# setting is live, so a reader checks the age too.
_ontology_cache: TtlCache[tuple[str, str], tuple[float, OntologySnapshot]] = TtlCache(
    lambda: settings.namespace_ontology_cardinality_ttl_s,
    # `LOOM_PROCESS_CACHE_ENTRIES` sizes caches by name; renaming this one would drop an
    # operator's configured size.
    name="identity.ontology_cardinality",
    maxsize=50_000,
)
# Moved by each registration: a snapshot read under way across one is not kept. One count
# for every namespace: a registration is rare, and a read it voids costs one more read.
_registrations = 0


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's snapshot and void the reads under way, and move the
    namespace's vocabulary generation."""
    global _registrations
    _registrations += 1
    _ontology_cache.pop((org, namespace), None)
    vocabulary.forget(org, namespace)


async def load_snapshot(org: str, namespace: str, *, fresh: bool = False) -> OntologySnapshot:
    """The namespace's entries, cached per process (`namespace_ontology_cardinality_ttl_s`);
    register_ontology drops the entry so a fresh registration reaches this process's next
    read. `fresh` reads past the cached entry, for a check that must see a registration
    another replica made. A failed read raises and is not cached, so the next call reads
    again."""
    key = (org, namespace)
    now = time.monotonic()
    hit = None if fresh else _ontology_cache.get(key)
    if hit is not None and now - hit[0] < settings.namespace_ontology_cardinality_ttl_s:
        return hit[1]
    registrations = _registrations
    # Sequential: the read after a registration may reach a replica its insert has not.
    with sequential_reads():
        rows = await store.read_snapshot(org, namespace, chars=DESCRIPTION_CHARS)
    snapshot = ontology_layers.derive(_BASE, rows)
    _warn_of(org, namespace, snapshot)
    if _registrations == registrations:
        _ontology_cache.put(key, (now, snapshot), started=now)
    return snapshot


def _warn_of(org: str, namespace: str, snapshot: OntologySnapshot) -> None:
    """One warning per snapshot build for each problem nothing else shows, so a line
    repeats about once per `namespace_ontology_cardinality_ttl_s` per process, and on every
    build that races a register or another miss: relation rows this build cannot read
    (links under them are refused), stored forms two verbs claim (the map leaves them out:
    they declare no cardinality and a closure over one is refused), and entity specs this
    build cannot read (the kind is left out, as one with no spec: no record of it is
    written, and resolution reads only the alias rows it has)."""
    if unread := snapshot.terms.unreadable:
        log.warning(
            "%d relation entries cannot be read and are left out, links under them are "
            "refused (first: %s)",
            len(unread),
            unread[0],
        )
    if collisions := snapshot.relation_map.collisions:
        stored, names = min(collisions.items())
        log.warning(
            "relation_lemma_collision in %s/%s: the stored form %s is claimed more than once, "
            "by %s; it declares no cardinality and a closure over it is refused (forms left "
            "out: %d)",
            org,
            namespace,
            stored,
            " and ".join(names),
            len(collisions),
        )
    if snapshot.unread_specs:
        log.warning(
            "the entity specs of kinds %s in %s/%s cannot be read by this build; the kinds "
            "are left out",
            ", ".join(sorted(snapshot.unread_specs)),
            org,
            namespace,
        )


async def load_relations(org: str, namespace: str) -> RelationIndex:
    """The namespace's relation registry: the seed merged under its relation verbs, every
    status kept, so a retired relation still renders stored links."""
    return (await load_snapshot(org, namespace)).relations


async def load_relations_of(org: str, namespaces: Iterable[str]) -> dict[str, RelationIndex]:
    """The relation registry of each of `namespaces`, from one statement that reads only
    their relation verbs: one that registers none holds the seed alone. It holds the
    relations' names, spellings and fields but no type tree (`subtypes` is empty), so it
    serves a lookup by name and never a link's endpoint check, which `load_relations`
    serves. Not cached, for a check over the many namespaces of a fan-out, which the
    per-namespace snapshots would read one statement each. A failed read raises."""
    order = sorted(set(namespaces))
    if not order:
        return {}
    # Sequential: the read after a registration may reach a replica its insert has not.
    with sequential_reads():
        rows = await store.read_relation_verbs(org, order)
    held: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        held[str(r["namespace"])].append(r)
    out = dict.fromkeys(order, _BASE.shared.relations)
    unread: list[str] = []
    for ns, verbs in held.items():
        defs, unreadable = _relation_defs(verbs)
        out[ns] = relations.index(defs, unreadable=unreadable)
        unread += unreadable
    if unread and (since := _UNREAD_OF.count()) is not None:
        _warn_unread(unread, reads=since[""])
    return out


async def load_entity_kinds(
    org: str, namespace: str, *, fresh: bool = False
) -> Mapping[str, EntitySpec]:
    """The namespace's entity kinds: its accepted entity types with a spec, by name,
    cached as the ontology is, or read past the cache when `fresh`. A failed read raises."""
    return (await load_snapshot(org, namespace, fresh=fresh)).entity_kinds


async def entity_kind(
    org: str, namespace: str, kind: str, *, fresh: bool = False
) -> EntitySpec | None:
    """The spec of entity kind `kind` in the namespace, read past the cache when `fresh`;
    None when it is none."""
    return (await load_entity_kinds(org, namespace, fresh=fresh)).get(kind)


# not a setting: the namespaces of one entity kind a resolution reads
KIND_NAMESPACES_MAX = 100
# (org, kind) -> (namespaces, capped); a register of the kind drops its entry.
_kind_namespaces: TtlCache[tuple[str, str], tuple[tuple[str, ...], bool]] = TtlCache(
    lambda: settings.namespace_ontology_cardinality_ttl_s,
    name="identity.entity_kind_namespaces",
    maxsize=10_000,
)


async def kind_namespaces(org: str, kind: str) -> tuple[str, ...]:
    """The namespaces of the org with an accepted spec for entity kind `kind`, by name:
    every alias row an address of the kind can hit lives in one of them. Cached per
    process for `namespace_ontology_cardinality_ttl_s`; past KIND_NAMESPACES_MAX the first
    ones, noted `entity_namespaces_capped`. A failed read raises and is not cached."""
    key = (org, kind)
    hit = _kind_namespaces.get(key)
    if hit is None:
        started, generation = time.monotonic(), _kind_namespaces.generation
        with sequential_reads():
            names = await store.entity_kind_namespaces(org, kind, limit=KIND_NAMESPACES_MAX + 1)
        hit = (tuple(names[:KIND_NAMESPACES_MAX]), len(names) > KIND_NAMESPACES_MAX)
        _kind_namespaces.put(key, hit, started=started, generation=generation)
    if hit[1]:
        degradations.partial("identity", "entity_namespaces_capped")
    return hit[0]


async def kind_namespace_pages(
    org: str, kind: str, namespaces: Sequence[str] | None = None
) -> AsyncIterator[tuple[str, ...]]:
    """Every namespace of `kind_namespaces`, or of those among `namespaces`, read now,
    past the process cache and with no cut, in pages of KIND_NAMESPACES_MAX by name: for
    a decision, such as an erasure's, that a stale or cut list must not steer. A failed
    read raises."""
    after = ""
    while True:
        page = await store.entity_kind_namespaces(
            org, kind, limit=KIND_NAMESPACES_MAX, after=after, namespaces=namespaces
        )
        if page:
            yield tuple(page)
        if len(page) < KIND_NAMESPACES_MAX:
            return
        after = page[-1]


# org -> ((namespace, kind) of each person kind, capped); a register of a kind drops it.
_person_kinds: TtlCache[str, tuple[tuple[tuple[str, str], ...], bool]] = TtlCache(
    lambda: settings.namespace_ontology_cardinality_ttl_s,
    name="identity.person_kinds",
    maxsize=10_000,
)


async def person_kinds(org: str) -> tuple[tuple[str, str], ...]:
    """(namespace, kind) of each accepted entity kind of the org whose records are people
    (`EntitySpec.person`), by namespace and kind: where a person's records can live.
    Cached per process for `namespace_ontology_cardinality_ttl_s`; past
    KIND_NAMESPACES_MAX the first ones, noted `entity_namespaces_capped`. A failed read
    raises and is not cached."""
    hit = _person_kinds.get(org)
    if hit is None:
        started, generation = time.monotonic(), _person_kinds.generation
        with sequential_reads():
            rows = await store.person_kind_specs(org, limit=KIND_NAMESPACES_MAX + 1)
        found = tuple(
            (ns, kind)
            for ns, kind, raw in rows[:KIND_NAMESPACES_MAX]
            if (spec := stored_spec(raw)) is not None and spec.person
        )
        hit = (found, len(rows) > KIND_NAMESPACES_MAX)
        _person_kinds.put(org, hit, started=started, generation=generation)
    if hit[1]:
        degradations.partial("identity", "entity_namespaces_capped")
    return hit[0]


async def next_entity_namespace(
    org: str, namespace: str, refused: Collection[str], *, ch: _CHClient | None = None
) -> tuple[str, str] | None:
    """The first `(org, namespace)` after (`org`, `namespace`) holding an entity kind,
    leaving out the orgs `refused` lists; None past the last."""
    return await store.next_entity_namespace(org, namespace, refused, ch=ch)


async def snapshot_or_none(org: str, namespace: str) -> OntologySnapshot | None:
    """The namespace's snapshot for a memory write, or None when it cannot be read, noted
    `identity: ontology_unread` on the answer: a write is never refused for its vocabulary,
    so it proceeds with no alias folded, the seed list's cardinality and no notes. The
    handler's read and its triple projection's note one entry: the provider is the
    vocabulary's plane, not the op."""
    try:
        return await load_snapshot(org, namespace)
    except Exception as e:  # noqa: BLE001 — a vocabulary read never blocks a write
        degradations.partial("identity", "ontology_unread", e)
        log.warning("the ontology of %s/%s is unread: %s", org, namespace, error_summary(e))
        return None


async def relation_map_or_identity(org: str, namespace: str) -> RelationMap:
    """The namespace's relation map for a triple write, its repair, a follow, an Undo or a
    settle; the identity map when the snapshot is unread (`snapshot_or_none`), so the verbs
    are stored and read as stated and judged on the seed list's cardinality."""
    snap = await snapshot_or_none(org, namespace)
    return snap.relation_map if snap else relation_map.IDENTITY


async def load_relation_cardinality(org: str, namespace: str) -> Mapping[str, str]:
    """{stored form: "one" | "many"} declared for the namespace's verbs, each name and
    alias in the form triples store it (`RelationMap.cardinality`), read before the seed
    list by the judges of stored triples that compare no two forms of a verb (a replay's
    recorded closes, a merged fact); the interval repair, an Undo and a settle read the
    map itself (`relation_map_or_identity`). Empty when the read fails, so the caller
    falls through to its seed list, never to a guess."""
    try:
        snapshot = await load_snapshot(org, namespace)
    except Exception:  # noqa: BLE001 — a cardinality read never blocks a write
        return {}
    return snapshot.relation_map.cardinality()
