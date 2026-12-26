"""How a namespace's vocabulary lays its own rows of `loom.namespace_ontology` over the
seed relations Loom ships (docs/architecture/team-vocabulary.md#seed-relations), by
`(kind, name)`.

A namespace row over a seed relation's name holds what the namespace sets of it: its own
fields (description, usage notes, code refs, cardinality, transitive) and, in a copy, the
seven relation fields. Its status holds two states at once: whether the relation applies
in the namespace, and whether memory facts use it, so that its aliases fold into it and
its inverse reads its facts from the other end (`relation_map`):

| Status | Applies | Memory facts use it |
| --- | --- | --- |
| no row, `follows` | yes | no: the seed's default |
| `accepted` | yes | yes, set here by Use for memory facts |
| `unused` | yes | no, set here by Stop using for memory facts |
| `pending` | a pending copy | no |
| `tombstoned_follows`, `tombstoned`, `tombstoned_unused` | hidden | as before the hide |
| `tombstoned_pending` | a hidden pending copy | no |

Show restores the hidden status's live one: `follows`, `accepted`, `unused`, `pending`.

Links read the three live states as accepted and the hidden ones as retired. A relation
the namespace registers itself is used for memory facts while accepted and has no such
state. Only Use, Stop using and Inherit memory-facts use change it (`transition`); a
register keeps it (`register_status`). The three refuse a pending copy, hidden or not, which
a register accepts or a follow drops first (a hidden one is shown first): any status they
stored would make the unreviewed copy apply once shown. Memory extraction offers a seed
relation only while memory facts use it and it applies, as the relation map holds it.

A build that predates these statuses reads each of `RESERVED` as not accepted, so they are
written only once every live process runs `ONTOLOGY_LAYER_MIGRATION`.

Pure. `namespace_ontology` reads the rows and builds each namespace's snapshot over the
seed's base (`derive`); a namespace with no row gets the base's own snapshot.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple

from server.identity.domain import ontology_hash, ontology_offer, relation_map, relations, type_tree
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES, Offerable
from server.identity.domain.relation_map import RelationMap
from server.identity.domain.relation_seed import SEED
from server.identity.domain.relations import RelationDef, RelationIndex
from server.identity.domain.type_tree import MAX_ABOVE, TypeEntry, TypeTree
from server.identity.domain.vocabulary_fold import key_text
from server.memory.domain.entity_kinds import EntitySpec, stored_spec

# schemas/migrations/398_ontology_layer_gate.sql: the first build that reads the statuses
# of `RESERVED` over seed relation names.
ONTOLOGY_LAYER_MIGRATION: Final = 398
RESERVED: Final = frozenset(
    {"follows", "unused", "tombstoned_follows", "tombstoned_unused", "tombstoned_pending"}
)
SEED_BY_NAME: Final[Mapping[str, RelationDef]] = MappingProxyType({d.name: d for d in SEED})

ServedStatus = Literal["accepted", "pending", "tombstoned"]
RelationState = Literal["pending", "retired"]
Action = Literal[
    "follow",
    "hide",
    "show",
    "use_for_memory_facts",
    "stop_using_for_memory_facts",
    "inherit_memory_facts",
]
MEMORY_FACTS_ACTIONS: Final = frozenset(
    {"use_for_memory_facts", "stop_using_for_memory_facts", "inherit_memory_facts"}
)

# What Hide stores over each live status, and what Show restores: the state it replaced.
_HIDDEN: Final = {
    "follows": "tombstoned_follows",
    "accepted": "tombstoned",
    "unused": "tombstoned_unused",
    "pending": "tombstoned_pending",
}
_SHOWN: Final = {v: k for k, v in _HIDDEN.items()}
# The status each memory-facts action stores, over a live row and over a hidden one.
_USE: Final = {
    "use_for_memory_facts": ("accepted", "tombstoned"),
    "stop_using_for_memory_facts": ("unused", "tombstoned_unused"),
    "inherit_memory_facts": ("follows", "tombstoned_follows"),
}


def is_hidden(status: str) -> bool:
    """Whether a row's status turns its term off in the namespace: retired, or hidden."""
    return status.startswith("tombstoned")


def refs_live(status: str) -> bool:
    """Whether a row's code refs are followed and its notes delivered: an accepted term,
    or a seed relation's row that applies (`follows`, `unused`), which links read as
    accepted."""
    return status in ("accepted", "follows", "unused")


def counts_live(status: str) -> bool:
    """Whether a row counts toward the namespace's limits: any row but a hidden one."""
    return not is_hidden(status)


def served_status(status: str, *, seed: bool) -> ServedStatus:
    """A stored status as the list and every reader of the vocabulary read it. A status
    of `RESERVED` over a name that is no seed relation (a later build's) reads retired:
    not accepted, as an older build reads it."""
    if is_hidden(status) or (status in RESERVED and not seed):
        return "tombstoned"
    return "pending" if status == "pending" else "accepted"


def served_description(row: Mapping[str, Any]) -> str:
    """A stored row's description as every reader serves it. A seed relation's row stores
    only what the namespace sets (a hide or a memory-facts choice sets no text), so an
    empty description is the seed's, and follows later changes to it. The seed sets no
    cardinality or usage notes."""
    text = str(row.get("description") or "")
    seed = SEED_BY_NAME.get(str(row["name"])) if row["kind"] == "relation_verb" else None
    return text or (seed.description if seed is not None else "")


@dataclass(frozen=True, slots=True)
class Term:
    """One term of the merged view: a seed relation, or a row of the namespace."""

    kind: str
    name: str
    status: ServedStatus
    origin: Literal["namespace", "seed"]
    # a seed relation whose namespace row sets a relation field, or a pending copy of one
    copy_of: Literal["seed"] | None = None
    hidden: bool = False
    # seed relations only: whether memory facts use its aliases and inverse here; for a
    # hidden one, once shown
    memory_facts: bool | None = None
    # set here by Use or Stop using (a row `accepted`, `unused` or their hidden states)
    memory_facts_own: bool = False
    # the namespace's stored row of the term; None for a seed relation it sets nothing of
    row: Mapping[str, Any] | None = None
    # a relation verb's stored fields at its served status (the seed's for a seed relation
    # with no row); None for another kind and for a row this build cannot parse
    relation: RelationDef | None = None


@dataclass(frozen=True, slots=True)
class Terms:
    by_key: Mapping[tuple[str, str], Term]
    # the relation rows this build cannot parse, by name: links under them are refused
    unreadable: tuple[str, ...] = ()

    def get(self, kind: str, name: str) -> Term | None:
        return self.by_key.get((kind, name))

    def accepted(self, kind: str | None = None) -> Iterator[Term]:
        """The terms that apply, by kind and then name."""
        for key in sorted(self.by_key):
            t = self.by_key[key]
            if t.status == "accepted" and kind in (None, t.kind):
                yield t

    def link_defs(self) -> list[RelationDef]:
        """The namespace's relation rows at their served status, for `relations.index`,
        which merges the seed under them: a seed relation's live row reads accepted, a
        hidden one retired."""
        return [t.relation for t in self.by_key.values() if t.row is not None and t.relation]

    def memory_fact_defs(self) -> list[RelationDef]:
        """The relations memory facts read (`relation_map.build`), and the pending ones,
        whose spellings a write keeps free (`relation_map.spelling_claims`), as the index
        serves them (`memory_fact_def`)."""
        return [d for t in self.by_key.values() if (d := memory_fact_def(t)) is not None]


def memory_fact_def(t: Term) -> RelationDef | None:
    """The term's relation as `Terms.memory_fact_defs` lists it, as the index serves it
    (`relations.inherited`): the namespace's own but its derived rules, whose names compute
    links at read, and a seed relation's row only while memory facts use it and it applies,
    or as a pending copy. None for any other term."""
    if t.row is None or t.relation is None or t.relation.derived:
        return None
    if t.origin == "namespace" or t.status == "pending" or (t.memory_facts and not t.hidden):
        return relations.inherited(t.relation)
    return None


def _seed_term(seed: RelationDef) -> Term:
    """A seed relation the namespace stores no row of: it applies, and memory facts do not
    use it."""
    return Term("relation_verb", seed.name, "accepted", "seed", memory_facts=False, relation=seed)


def term_of(row: Mapping[str, Any]) -> Term:
    """The term a stored row makes: an own term, or a seed relation's row."""
    kind, name, status = str(row["kind"]), str(row["name"]), str(row["status"])
    seed = kind == "relation_verb" and name in SEED_BY_NAME
    served = served_status(status, seed=seed)
    parsed = relations.from_row(row) if kind == "relation_verb" else None
    rel = replace(parsed, status=served) if parsed is not None else None
    if not seed:
        return Term(kind, name, served, "namespace", row=row, relation=rel)
    before_hide = _SHOWN.get(status, status)
    copied = before_hide == "pending" or (rel is not None and rel.has_relation_fields())
    return Term(
        kind,
        name,
        served,
        "seed",
        copy_of="seed" if copied else None,
        hidden=is_hidden(status),
        memory_facts=before_hide == "accepted",
        memory_facts_own=before_hide in ("accepted", "unused"),
        row=row,
        relation=rel,
    )


def merge(rows: Iterable[Mapping[str, Any]]) -> Terms:
    """The merged view of a namespace's stored `rows` (one per key) over the seed."""
    by_key = {("relation_verb", d.name): _seed_term(d) for d in SEED}
    unreadable: list[str] = []
    for row in rows:
        term = term_of(row)
        if term.kind == "relation_verb" and term.relation is None:
            unreadable.append(term.name)
        by_key[(term.kind, term.name)] = term
    return Terms(MappingProxyType(by_key), tuple(unreadable))


# The terms of a namespace with no row: the seed relations alone.
SEED_TERMS: Final = merge(())


@dataclass(frozen=True, slots=True)
class OntologySnapshot:
    """What every reader of a namespace's vocabulary reads, built from one statement."""

    # links: the seed merged under the namespace's relation rows, every status kept
    relations: RelationIndex
    # the relations memory facts use, in their stored form (`Terms.memory_fact_defs`)
    relation_map: RelationMap
    # every term with its layer state
    terms: Terms = field(default_factory=lambda: SEED_TERMS)
    # the accepted and pending entity types, by name and alias
    types: TypeTree = type_tree.EMPTY
    # the accepted entity types whose spec this build reads: the namespace's entity kinds
    entity_kinds: Mapping[str, EntitySpec] = field(default_factory=dict)
    # entity types whose spec this build cannot read, left out of `entity_kinds`
    unread_specs: tuple[str, ...] = ()
    # what memory extraction may offer (`ontology_offer.offer`)
    offerable: Offerable = ontology_offer.NOTHING
    # each spelling of the namespace's pending and retired verbs -> its state, by
    # `key_text` and by stored form apart: one spelling's key may be another's stored
    # form ("found by" keys as `found_by`, the stored form of "founded by"). Pending first
    # where both claim one.
    states_by_key: Mapping[str, RelationState] = field(default_factory=dict)
    states_by_stored: Mapping[str, RelationState] = field(default_factory=dict)

    @property
    def cold(self) -> bool:
        """Whether the namespace accepts no entity type and memory facts use no verb: a
        write gets no notes."""
        return not self.relation_map.defs and self.types.empty

    def relation_state(self, spelling: str, stored: str) -> RelationState | None:
        """Whether a verb spelled `spelling`, by `key_text` or by its stored form `stored`
        (`lemma_relation`, which the caller has), is one of the namespace's pending or
        retired verbs; None for neither."""
        return self.states_by_key.get(key_text(spelling)) or self.states_by_stored.get(stored)


@dataclass(frozen=True, slots=True)
class OrgBase:
    """What every namespace shares: the seed relations as a namespace with no row reads
    them. `shared` is that namespace's snapshot, one object for every such namespace."""

    shared: OntologySnapshot


def build_base() -> OrgBase:
    """The seed's base: memory facts use no seed relation by default, so the relation map
    is the identity."""
    return OrgBase(
        OntologySnapshot(
            relations=relations.index(()), relation_map=relation_map.IDENTITY, terms=SEED_TERMS
        )
    )


def derive(base: OrgBase, rows: Iterable[Mapping[str, Any]]) -> OntologySnapshot:
    """The snapshot of a namespace whose stored rows are `rows`, one per key, over `base`;
    the base's own with none."""
    rows = list(rows)
    if not rows:
        return base.shared
    terms = merge(rows)
    links = terms.link_defs()
    # A derived rule is no memory verb: its state says nothing of a fact's verb.
    stated = [relations.inherited(d) for d in links if not d.derived]
    kinds, unread = _entity_kinds(terms)
    types = type_tree.build(
        TypeEntry(
            t.name,
            t.status,
            tuple(t.row.get("aliases") or ()),
            str(t.row.get("parent_type") or ""),
        )
        for t in terms.by_key.values()
        if t.kind == "entity_type" and t.row is not None
    )
    index = relations.index(links, unreadable=terms.unreadable)
    if types.subtypes:
        # A link's `entity:<type>` end passes an endpoint list naming a type above it.
        index = replace(index, subtypes=type_tree.endpoint_subtypes(types))
    return OntologySnapshot(
        terms=terms,
        relations=index,
        relation_map=relation_map.build(terms.memory_fact_defs()),
        types=types,
        entity_kinds=MappingProxyType(kinds),
        unread_specs=unread,
        offerable=_offerable(terms, types),
        states_by_key=_relation_states(stated, key_text),
        states_by_stored=_relation_states(stated, relation_map.stored_form),
    )


def _offerable(terms: Terms, types: TypeTree) -> Offerable:
    """What memory extraction may offer: the accepted entity types, each with its parent type
    as the tree links it, and the verbs memory facts use, the namespace's own but its
    derived rules, whose names compute links at read, and a seed relation only while memory
    facts use it and it applies, so a row of another state (`follows`, `unused`) offers
    nothing, as no row does. A verb matches by its served aliases (the seed's where its row
    follows the seed)."""
    return ontology_offer.build(
        (
            (
                t.name,
                served_description(t.row),
                tuple(t.row.get("aliases") or ()),
                types.parent.get(t.name, ""),
            )
            for t in terms.accepted("entity_type")
            if t.row is not None
        ),
        (
            (t.name, relations.inherited(t.relation).aliases if t.relation else ())
            for t in terms.accepted("relation_verb")
            if t.row is not None
            and not t.row.get("derived_json")
            and (t.origin == "namespace" or t.memory_facts)
        ),
    )


def _entity_kinds(terms: Terms) -> tuple[dict[str, EntitySpec], tuple[str, ...]]:
    """The accepted entity types' specs by kind, and the kinds whose spec this build
    cannot read, which are left out, as a type with no spec: no record of one is written."""
    kinds: dict[str, EntitySpec] = {}
    unread: list[str] = []
    for t in terms.accepted("entity_type"):
        raw = str((t.row or {}).get("entity_spec") or "")
        if not raw:
            continue
        if (spec := stored_spec(raw)) is not None:
            kinds[t.name] = spec
        else:
            unread.append(t.name)
    return kinds, tuple(unread)


def _relation_states(
    defs: Iterable[RelationDef], keyed: Callable[[str], str]
) -> Mapping[str, RelationState]:
    """Each spelling of the pending and retired verbs among `defs`, by `keyed` of it
    (`key_text` or the stored form), with its state; a key both claim reads as pending."""
    states: dict[str, RelationState] = {}
    for d in defs:
        state: RelationState | None = (
            "pending" if d.status == "pending" else "retired" if d.status == "tombstoned" else None
        )
        if state is None:
            continue
        for spelling, _ in d.spellings():
            if (key := keyed(spelling)) and states.get(key) != "pending":
                states[key] = state
    return MappingProxyType(states)


# ─── Writes ────────────────────────────────────────────────────────────────


class Refused(NamedTuple):
    """Why a change of a seed relation is refused."""

    reason: Literal["inherited_term", "not_copied", "not_hidden", "pending_copy"]
    # inherited_term: the set_inherited action the status sent asks for
    action: Literal["hide", "show", ""] = ""


def register_status(stored: str | None, sent: ServedStatus | None) -> str | Refused:
    """The status a register of a seed relation's name stores, from the stored row's
    status (None for no row) and the status sent (None when left out). A stored row keeps
    its status, and a status sent that differs from the one the list serves asks for a hide
    or a show (`inherited_term`). The one status a register changes is a pending copy's,
    which it accepts: the row then follows the seed and applies. A new row follows the
    seed's default, or, sent `pending`, is a pending copy: while it is stored the seed
    relation does not apply in the namespace, so a link under one of its names is refused,
    until a register accepts the copy or a follow drops it."""
    if stored is None:
        if sent in (None, "accepted"):
            return "follows"
        return "pending" if sent == "pending" else Refused("inherited_term", "hide")
    served = served_status(stored, seed=True)
    if sent is None or sent == served:
        return stored
    if stored == "pending" and sent == "accepted":
        return "follows"
    return Refused("inherited_term", "show" if served == "tombstoned" else "hide")


_CLEARED: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "inverse": "",
        "direction": None,
        "authority_class": "",
        "from_types": (),
        "to_types": (),
        "attributes": (),
        "aliases": (),
    }
)


def cleared(rel: RelationDef) -> RelationDef:
    """`rel` with every relation field at its default: it follows the seed of its name."""
    return replace(rel, **_CLEARED)


def follows_seed(candidate: RelationDef) -> RelationDef:
    """A seed relation's definition as a register stores it: relation fields equal to the
    seed's are left at their defaults, so a copy edited back to the seed's fields follows
    the seed again. Any other relation as it is."""
    seed = SEED_BY_NAME.get(candidate.name)
    if seed is None or not candidate.has_relation_fields():
        return candidate
    same = all(getattr(candidate, f) == getattr(seed, f) for f in _CLEARED)
    return cleared(candidate) if same else candidate


def inherited_fields(kind: str, name: str) -> dict[str, Any] | None:
    """The shared fields, as they are now, of the term a namespace inherits under the key:
    a seed relation's description and relation fields, each at its default left out, as
    a document holds them (`ontology_doc`); None for a key that names no inherited term."""
    seed = SEED_BY_NAME.get(name) if kind == "relation_verb" else None
    if seed is None:
        return None
    return ontology_hash.form(
        {
            "aliases": list(seed.aliases),
            "description": seed.description,
            "cardinality": seed.cardinality,
            "transitive": seed.transitive,
            "inverse": seed.inverse,
            "direction": relations.direction_text(seed.direction),
            "authority_class": seed.authority_class,
            "from_types": list(seed.from_types),
            "to_types": list(seed.to_types),
            "attributes": json.loads(relations.attributes_json(seed.attributes)),
        }
    )


def layer_effect(term: Term | None) -> Literal["follows", "copies"] | None:
    """Whether a seed relation's row follows the seed's relation fields or copies them;
    None for an own term."""
    if term is None or term.origin != "seed":
        return None
    return "copies" if term.copy_of else "follows"


class Moved(NamedTuple):
    """What an action stores: the row's new status, and whether its relation fields are
    cleared so that it follows the seed's."""

    status: str
    follow: bool = False


def transition(term: Term, action: Action) -> Moved | Refused | None:
    """What `action` does to the seed relation `term`; None when the term already has the
    asked state, so nothing is stored. Each action changes one state: follow drops the
    relation fields, hide and show turn the relation off and on here, and the memory-facts
    actions set whether memory facts use it, on a live row or a hidden one. A pending copy
    does not apply yet, so the memory-facts actions refuse it, hidden or not, until a
    register accepts it."""
    status = str(term.row["status"]) if term.row is not None else None
    hidden = status is not None and is_hidden(status)
    if action == "follow":
        if hidden or term.copy_of is None or status is None:
            return Refused("not_copied")
        return Moved("follows" if status == "pending" else status, follow=True)
    if action == "hide":
        return None if hidden else Moved(_HIDDEN[status or "follows"])
    if action == "show":
        return Moved(_SHOWN[status]) if status in _SHOWN else Refused("not_hidden")
    if status in ("pending", "tombstoned_pending"):
        # Any status stored here would make the unreviewed copy apply, at once or once shown.
        return Refused("pending_copy")
    live, off = _USE[action]
    wanted = off if hidden else live
    if status == wanted or (status is None and action == "inherit_memory_facts"):
        return None
    return Moved(wanted)


def folds(rel: RelationDef) -> list[tuple[str, bool]]:
    """(spelling, inverse) of each spelling a seed relation's memory-facts use reads as the
    relation besides its name: its aliases, and its inverse, read from the other end."""
    out = [(a, False) for a in rel.aliases]
    if rel.inverse and rel.inverse != rel.name:
        out.append((rel.inverse, True))
    return out


# ─── Warnings ──────────────────────────────────────────────────────────────

# What a cut chain of parent types says, by why it is cut (`type_tree.Broken`).
_BROKEN: Final = {
    "parent": (
        "{name}'s parent type {parent} is not an accepted entity type, so {name} reads as a "
        "top-level type, and relations whose endpoint types name {parent} leave it out. "
        "Accept or restore {parent}, or choose another parent type."
    ),
    "cycle": (
        "{name}'s parent types lead back to {name} through {parent}, so {name} reads as a "
        "top-level type. Choose another parent type for one of the types on that loop."
    ),
    "deep": (
        "{chain} puts more than 3 parent types above {name}, so relations whose endpoint "
        "types name a type above {top} leave it out. Choose another parent type."
    ),
}


def term_warnings(snap: OntologySnapshot) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """(code, text) of each problem of a term, by key, read from the snapshot's structures
    and folding nothing: verbs whose spellings are stored as one verb
    (`relation_lemma_collision`), entity types that share a spelling (`alias_ambiguous`),
    and entity types whose chain of parent types is cut (`parent_type_chain_broken`)."""
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for name, why in sorted(snap.types.broken.items()):
        term = snap.terms.get("entity_type", name)
        chain = snap.types.chain(name)
        text = _BROKEN[why].format(
            name=name,
            parent=str((term.row or {}).get("parent_type") or "") if term else "",
            chain=" > ".join(reversed(chain)),
            # the highest type the tree still counts it below (`expand`)
            top=chain[: MAX_ABOVE + 1][-1],
        )
        out.setdefault(("entity_type", name), []).append(("parent_type_chain_broken", text))
    for stored, names in sorted(snap.relation_map.collisions.items()):
        for name in dict.fromkeys(names):
            others = [n for n in names if n != name]
            whom = " and ".join(others) if others else "another of its own spellings"
            text = (
                f"{name} and {whom} are stored as the same verb, {stored}: memory facts read "
                "that verb under neither name. Change one of the spellings."
            )
            out.setdefault(("relation_verb", name), []).append(("relation_lemma_collision", text))
    for spelling, names in sorted(snap.types.ambiguous.items()):
        for name in names:
            rest = " and ".join(n for n in names if n != name)
            text = (
                f"{name} and {rest} both answer to {spelling}: a write naming it types the "
                "entity as neither. Remove the alias from one of them."
            )
            out.setdefault(("entity_type", name), []).append(("alias_ambiguous", text))
    return out


def section_warnings(snap: OntologySnapshot, namespace: str) -> list[tuple[str, str]]:
    """(code, text) of a problem of the namespace's vocabulary as a whole: more accepted
    entity types than memory extraction offers per input (`types_over_offer`)."""
    accepted = len(snap.types.accepted)
    if accepted <= OFFERED_ONTOLOGY_NAMES:
        return []
    text = (
        f"Extraction offers up to {OFFERED_ONTOLOGY_NAMES} types per input, those the input "
        f"names first. {namespace} accepts {accepted}. Retire types you don't need, or add "
        "aliases that inputs use, so the right ones come first."
    )
    return [("types_over_offer", text)]
