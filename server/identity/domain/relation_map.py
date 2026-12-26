"""The relation map: each accepted relation verb's spellings (its name, its inverse and its
aliases) in the form the triple writer stores them, so what the registry declares about a
verb (its cardinality, whether a closure walks it) reaches every triple stored under one
of its spellings.

The stored form is `lemma_relation`'s: `founded_by` and `founded by` are both `found_by`.
A stored form two verbs claim, or one verb in both orientations, is a collision: it is
left out of the map, so neither verb reads it and its triples are read as stored.

A register checks a new spelling against `spelling_claims` instead: every accepted or
pending verb's spellings by stored form, collisions included, since a pending verb's facts
would share the form once it is accepted.

Facts reads serve each stored form back under its registered name (`serve`,
`edge_reading`), and a read of one spelling reads the forms `forms` names: the verb's
name and aliases as stated, and its inverse with the ends swapped.

A write folds a forward alias into its verb's stored form (`fold_for_write`), so the
verb's facts share one form; an inverse spelling is stored as stated.

Pure. `ontology_layers.derive` builds one map per ontology snapshot from the namespace's
own relation verbs and the seed relations memory facts use that are not hidden
(`Terms.memory_fact_defs`), and the register builds the claims from the rows it read under
the scope's claim.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from types import MappingProxyType
from typing import Literal, NamedTuple

from server.identity.domain.relations import RelationDef
from server.identity.domain.vocabulary_fold import char_mask, key_text
from server.memory.domain.graph_quality import CARDINALITY_MANY, CARDINALITY_ONE, lemma_relation

Role = Literal["name", "alias", "inverse"]
# A verb's spelling with what it is to that verb: (verb name, spelling, role).
Spelled = tuple[str, str, Role]


@lru_cache(maxsize=65_536)
def stored_form(spelling: str) -> str:
    """A registry spelling as the triple writer stores it (`lemma_relation`). Memoised:
    every snapshot build stems the same few names again. The cache keeps each argument,
    so it takes only spellings a register stored (at most 200 characters, `NAME_RE` for a
    relation with fields); a spelling a caller sends is stemmed with `lemma_relation`."""
    return lemma_relation(spelling)


@dataclass(frozen=True, slots=True)
class Resolved:
    canonical: str  # the registered name
    inverse: str  # the registered inverse name; "" for none
    is_inverse: bool  # the spelling reads the relation from its other end
    via: Literal["name", "alias", "inverse"]


# What a facts read is anchored by: `subject` and `object` together (`pair`), one of them
# (`side`), `entity`, or nothing (`none`).
Anchor = Literal["pair", "side", "entity", "none"]


@dataclass(frozen=True, slots=True)
class Forms:
    """What a read of one relation spelling reads and serves (`RelationMap.forms`)."""

    fwd: frozenset[str]  # the stored forms read as stated
    bwd: frozenset[str]  # the stored forms read with the ends swapped; empty for none
    shown: str  # the registered name the rows are served under
    read_from: str  # the registered name the `bwd` facts are stored under

    @property
    def symmetric(self) -> bool:
        """A verb that is its own inverse reads the same forms both ways."""
        return self.fwd == self.bwd

    def read_by(self, anchor: Anchor) -> Forms:
        """The forms a read anchored by `anchor` reads: a symmetric verb read by `entity` or
        by no name reads its forms as stated only, since read the other way too each fact
        would be served twice, once from each end. A read that binds `subject` or `object`
        keeps both: it serves each fact from the end asked, however it is stored."""
        if self.symmetric and anchor in ("entity", "none"):
            return replace(self, bwd=frozenset())
        return self

    def trivial(self, anchor: Anchor) -> bool:
        """Whether the read (`read_by`) is the one statement over one stored form."""
        read = self.read_by(anchor)
        return len(read.fwd) == 1 and not read.bwd


@dataclass(frozen=True, slots=True)
class Collision:
    """Why a register refuses a relation verb's spelling (`SpellingClaims.collides`)."""

    reason: Literal["relation_spelling_taken", "relation_name_unstorable"]
    spelling: str  # the spelling refused
    field: str  # where the request holds it: name, inverse or aliases[i]
    stored: str  # the form the triple writer would store it in
    # relation_spelling_taken: the verb that holds the form, and its spelling stored so
    other: str = ""
    other_spelling: str = ""
    role: Role | None = None


@dataclass(frozen=True, slots=True)
class RelationMap:
    # stored form -> (registered name, whether the form reads the relation from its other end)
    by_stored: Mapping[str, tuple[str, bool]]
    # registered name -> the stored forms read as stated: its name's and its aliases'
    forward: Mapping[str, frozenset[str]]
    # the accepted definitions, by registered name
    defs: Mapping[str, RelationDef]
    # stored form -> the names of the verbs claiming it; in none of the maps above
    collisions: Mapping[str, tuple[str, ...]]
    # What a note's suggestion compares an unregistered verb with, built once per snapshot:
    # `key_text` of an accepted verb's name or alias -> the verb (the first verb's where
    # two fold alike), and each accepted verb -> `key_text` of its name and its `char_mask`
    by_key: Mapping[str, str]
    name_keys: Mapping[str, tuple[str, int]]
    # `cardinality()`, built once with the map: every write with relations reads it
    _cardinality: Mapping[str, str] = field(repr=False)
    # registered name -> the stored forms read with the ends swapped: its inverse's, or
    # for a verb that is its own inverse its `forward` forms
    backward: Mapping[str, frozenset[str]]
    # `inverse_stored()`, built once with the map
    _inverse_stored: frozenset[str] = field(repr=False)
    # An order-free hash of what the map serves, so a memo of a read keyed by it is not
    # reused once the map changes. In-process: `hash` of text is salted per process.
    fingerprint: int

    @property
    def identity(self) -> bool:
        """No accepted verb has a form in the map: every read serves the stored forms and
        runs the statement it runs without a registry."""
        return not self.by_stored

    def forms(self, stored: str) -> Forms | None:
        """What a read of the spelling stored as `stored` reads: named by the verb's name
        or an alias, its name and aliases as stated and its inverse swapped, served under
        its name; named by the inverse, the inverse as stated and the name and aliases
        swapped, served under the inverse. None for a form no accepted verb holds."""
        hit = self.by_stored.get(stored)
        if hit is None:
            return None
        name, is_inverse = hit
        inverse = self.defs[name].inverse
        fwd = self.forward.get(name, frozenset())
        bwd = self.backward.get(name, frozenset())
        if is_inverse:
            return Forms(bwd, fwd, inverse, name)
        return Forms(fwd, bwd, name, inverse)

    def display(self, stored: str, *, swapped: bool = False) -> str | None:
        """The registered name a row stored under `stored` reads as: the verb's name for
        its name and aliases, its inverse for the inverse form, and the other one of the
        two when the row's ends are `swapped`. None for a form outside the map, and for a
        swapped form whose verb registers no inverse."""
        hit = self.by_stored.get(stored)
        if hit is None:
            return None
        name, is_inverse = hit
        if is_inverse == swapped:
            return name
        return self.defs[name].inverse or None

    def alias_forms(self, stored: str) -> frozenset[str]:
        """The forms that state what `stored` states as stated: every form of the verb's
        name and aliases when `stored` is one of them, else `stored` alone. An inverse form
        has no alias form: its facts hold their ends the other way round."""
        hit = self.by_stored.get(stored)
        if hit is None or hit[1]:
            return frozenset((stored,))
        return self.forward[hit[0]]

    def inverse_stored(self) -> frozenset[str]:
        """Every inverse form of a verb that is not its own inverse: the facts a read of
        neighbours serves with their ends the other way round."""
        return self._inverse_stored

    # forward alias form -> the stored form of its verb's name, for `fold_for_write`
    _fold: Mapping[str, str] = field(repr=False)

    def resolve(self, stored: str) -> Resolved | None:
        """The accepted verb with a spelling stored as `stored` (`lemma_relation` of the
        spelling sent), with the orientation it reads; None for a form no accepted verb
        holds, or a collision."""
        hit = self.by_stored.get(stored)
        if hit is None:
            return None
        name, is_inverse = hit
        via: Literal["name", "alias", "inverse"] = (
            "inverse" if is_inverse else "name" if stored == stored_form(name) else "alias"
        )
        return Resolved(name, self.defs[name].inverse, is_inverse, via)

    def fold_for_write(self, stored: str) -> str:
        """The form a write stores `stored` under: a forward alias's verb's name in its
        stored form, so the verb's facts share one form; any other form unchanged. An
        inverse form is never folded: its triple has the other end as its subject."""
        return self._fold.get(stored, stored)

    def cardinality(self) -> Mapping[str, str]:
        """The declared cardinality of each stored form of an accepted verb's name and
        aliases. An inverse form is left out: cardinality holds per stored subject, and a
        triple stored under the inverse has the other end as its subject."""
        return self._cardinality


@dataclass(frozen=True, slots=True)
class SpellingClaims:
    """The stored forms a register's new spelling may not take (`spelling_claims`). A plan
    moves each verb it writes in place (`remove`, then `add`) rather than claim every verb's
    forms again."""

    # stored form -> the spellings of accepted or pending verbs stored so, collisions included
    by_stored: dict[str, list[Spelled]] = field(default_factory=dict)

    def add(self, d: RelationDef) -> None:
        """Claim the forms of `d`: none unless it is accepted or pending."""
        for form, spelled in _claimed(d):
            self.by_stored.setdefault(form, []).append(spelled)

    def remove(self, d: RelationDef) -> None:
        """Release the forms `add` claimed for `d`."""
        for form, spelled in _claimed(d):
            claims = self.by_stored[form]
            claims.remove(spelled)
            if not claims:
                del self.by_stored[form]

    def collides(self, candidate: RelationDef, *, known: Collection[str] = ()) -> Collision | None:
        """Why `candidate`, as the registry serves it, may not be stored, or None: a spelling
        stored as one character or none (the writer keeps no such verb), as a form another
        accepted or pending verb holds, or as a form `candidate` reads from both ends. The
        spellings in `known`, those the stored term already spells, are not checked again,
        so a collision stored before this check never blocks an edit of the term."""
        spelled = _fields(candidate)
        forms: dict[str, list[tuple[str, bool, str]]] = {}
        for spelling, is_inverse, at in spelled:
            forms.setdefault(stored_form(spelling), []).append((spelling, is_inverse, at))
        for spelling, is_inverse, at in spelled:
            if spelling in known:
                continue
            stored = stored_form(spelling)
            if len(stored) <= 1:
                return Collision("relation_name_unstorable", spelling, at, stored)
            # Read as stated and from the other end at once, the form has no orientation.
            twin = next((o for o in forms[stored] if o[1] != is_inverse), None)
            others = (c for c in self.by_stored.get(stored, ()) if c[0] != candidate.name)
            taken = (
                (candidate.name, twin[0], _role_at(twin[2]))
                if twin is not None
                else min(others, default=None)
            )
            if taken is not None:
                verb, other, role = taken
                return Collision("relation_spelling_taken", spelling, at, stored, verb, other, role)
        return None


def _fields(rel: RelationDef) -> list[tuple[str, bool, str]]:
    """(spelling, is_inverse, request path) of each of `rel`'s spellings, in the order of
    `RelationDef.spellings`: the name, the inverse when it has one of its own, then each
    alias."""
    spelled = rel.spellings()
    paths = ["name", "inverse"][: len(spelled) - len(rel.aliases)]
    paths += (f"aliases[{i}]" for i in range(len(rel.aliases)))
    return [(s, is_inverse, at) for (s, is_inverse), at in zip(spelled, paths, strict=True)]


def _role_at(at: str) -> Role:
    return "name" if at == "name" else "inverse" if at == "inverse" else "alias"


def build(defs: Iterable[RelationDef]) -> RelationMap:
    """The map of the accepted definitions among `defs`; the others claim nothing."""
    accepted = {d.name: d for d in defs if d.status == "accepted"}
    claims: dict[str, set[tuple[str, bool]]] = {}
    for d in accepted.values():
        for spelling, is_inverse in d.spellings():
            stored = stored_form(spelling)
            # One character or none stores no verb (`graph_quality.triple_kept`).
            if len(stored) > 1:
                claims.setdefault(stored, set()).add((d.name, is_inverse))
    by_stored: dict[str, tuple[str, bool]] = {}
    forward: dict[str, set[str]] = {}
    inverse: dict[str, set[str]] = {}
    collisions: dict[str, tuple[str, ...]] = {}
    for stored, claimants in claims.items():
        if len(claimants) > 1:
            collisions[stored] = tuple(sorted({name for name, _ in claimants}))
            continue
        ((name, is_inverse),) = claimants
        by_stored[stored] = (name, is_inverse)
        (inverse if is_inverse else forward).setdefault(name, set()).add(stored)
    declared = {
        stored: card
        for name, forms in forward.items()
        if (card := accepted[name].cardinality.strip().lower())
        in (CARDINALITY_ONE, CARDINALITY_MANY)
        for stored in forms
    }
    frozen = {name: frozenset(forms) for name, forms in forward.items()}
    backward = {name: frozenset(forms) for name, forms in inverse.items()}
    # A verb that is its own inverse claims no inverse form: it reads its forms both ways.
    backward.update({n: forms for n, forms in frozen.items() if accepted[n].inverse == n})
    fingerprint = 0
    for stored, (name, is_inverse) in by_stored.items():
        fingerprint ^= hash((stored, name, is_inverse, accepted[name].inverse))
    # A name whose own form is a collision folds nothing: its facts would land on a form
    # no verb reads.
    fold = {
        alias: target
        for name, forms in forward.items()
        if (target := stored_form(name)) in forms
        for alias in forms - {target}
    }
    by_key: dict[str, str] = {}
    name_keys: dict[str, tuple[str, int]] = {}
    for d in accepted.values():
        name_key = key_text(d.name)
        name_keys[d.name] = (name_key, char_mask(name_key))
        for spelling in (d.name, *d.aliases):
            if key := key_text(spelling):
                by_key.setdefault(key, d.name)
    return RelationMap(
        by_stored=MappingProxyType(by_stored),
        forward=MappingProxyType(frozen),
        defs=MappingProxyType(accepted),
        collisions=MappingProxyType(collisions),
        by_key=MappingProxyType(by_key),
        name_keys=MappingProxyType(name_keys),
        _cardinality=MappingProxyType(declared),
        backward=MappingProxyType(backward),
        _inverse_stored=frozenset(f for forms in inverse.values() for f in forms),
        fingerprint=fingerprint,
        _fold=MappingProxyType(fold),
    )


def spelling_claims(defs: Iterable[RelationDef]) -> SpellingClaims:
    """The forms the accepted and pending definitions among `defs` claim; the others claim
    none."""
    claims = SpellingClaims()
    for d in defs:
        claims.add(d)
    return claims


def _claimed(d: RelationDef) -> list[tuple[str, Spelled]]:
    """(stored form, spelling) of each form `d` claims: none unless accepted or pending."""
    if d.status not in ("accepted", "pending"):
        return []
    return [(stored_form(s), (d.name, s, _role_at(at))) for s, _is_inverse, at in _fields(d)]


# The map of a namespace with no accepted verb, and of a read whose snapshot failed.
IDENTITY = build(())


class Served(NamedTuple):
    """One stored row as a facts read serves it."""

    subject: str
    relation: str  # the registered name, or the stored form outside the map
    object: str
    swapped: bool  # the ends are the stored row's the other way round
    read_from: str | None  # on a swapped row, the registered name it is stored under


def serve(
    stored: str,
    subject: str,
    object: str,
    rmap: RelationMap,
    *,
    asked: Forms | None,
    anchor: Anchor,
) -> Served:
    """A row stored as `subject stored object`, read by the statement that reads stored
    rows, as served. `asked` is what `relation=` named when its read is that statement
    (`Forms.trivial`), else None. A form outside the map is served as stored. A row of the
    verb's name or an alias is served under the name; one of the inverse under the inverse
    name with its ends as stored when one end anchors the read (a swap would move the asked
    name to the other side), and else under the name with its ends swapped."""
    hit = rmap.by_stored.get(stored)
    if hit is None:
        return Served(subject, stored, object, False, None)
    if asked is not None:
        return Served(subject, asked.shown, object, False, None)
    name, is_inverse = hit
    if not is_inverse:
        return Served(subject, name, object, False, None)
    if anchor == "side":
        return Served(subject, rmap.defs[name].inverse, object, False, None)
    return Served(object, name, subject, True, rmap.display(stored))


def swapped(stored: str, rmap: RelationMap, *, asked: Forms | None, anchor: Anchor) -> bool:
    """Whether `serve` swaps the ends of a row stored under `stored`."""
    return serve(stored, "", "", rmap, asked=asked, anchor=anchor).swapped


def edge_reading(
    stored: str, rmap: RelationMap, asked: Sequence[Forms]
) -> tuple[str, bool, str | None] | None:
    """(the name served, whether the edge reads the other way, the registered name it is
    stored under when it does) for a walked edge stored under `stored`; None to serve it as
    stored. A walk over named relations (`asked`, their `forms`) serves each in the
    orientation asked; one over every typed edge serves the verb's name."""
    if asked:
        for forms in asked:
            if stored in forms.fwd:
                return forms.shown, False, None
        for forms in asked:
            if stored in forms.bwd:
                return forms.shown, True, forms.read_from
        return None
    hit = rmap.by_stored.get(stored)
    if hit is None:
        return None
    name, is_inverse = hit
    return (name, True, rmap.defs[name].inverse) if is_inverse else (name, False, None)
