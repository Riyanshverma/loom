"""Ontology notes: what a memory write tells its writer about the terms it used that the
namespace's vocabulary does not hold as written. A note never refuses a write: each text
says what was stored and that nothing needs retrying.

A verb is compared in the form triples store it (`lemma_relation`) against the relation
map; a type by its name or alias in the vocabulary's comparison space (`key_text`)
against the type tree. A namespace with no accepted verb and no accepted type (`cold`)
gets no notes.

Pure: the write handlers load the snapshot and call `for_write` once per write or entry,
with one `Suggested` per request, so a batch that repeats a spelling compares it with the
vocabulary once.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Final, Literal, NamedTuple, Protocol

from server.identity.domain.relation_map import RelationMap
from server.identity.domain.type_tree import TypeTree
from server.identity.domain.vocabulary_fold import char_mask, key_text
from server.memory.domain.graph_quality import (
    MAX_TRIPLES_PER_ROW,
    canonical_entity_text,
    stored_triple,
)

NoteKind = Literal["relation_verb", "entity_type"]
NoteReason = Literal[
    "alias",
    "unregistered",
    "pending",
    "retired",
    "type_unregistered",
    "type_pending",
    "type_ambiguous",
    "entity_not_named",
    "endpoint_type",
]

# not a setting: how far a suggestion may be from the spelling, in edits of its key; a
# spelling more edits from a term is another word, not a misspelling of it
SUGGEST_EDITS_MAX: Final = 2
# How many accepted types a `type_unregistered` text names.
TYPES_NAMED: Final = 3

# The suggestions one request made, by kind and `key_text` of the spelling ("" for none).
Suggested = dict[tuple[NoteKind, str], str]
# A triple the writer keeps, as written and as `stored_triple` stores it.
Kept = tuple[Sequence[str], tuple[str, str, str]]

_TEXT: Final[Mapping[NoteReason, str]] = {
    "alias": "{name} is an alias of {canonical}; stored as {canonical}. Nothing to do.",
    "unregistered": (
        "{name} is not a relation in this namespace's vocabulary; the fact was stored as "
        "written. Nothing to do."
    ),
    "pending": "{name} is pending in this namespace; the fact was stored. Nothing to do.",
    "retired": (
        "{name} is retired in this namespace; the fact was stored as written. Nothing to do."
    ),
    "type_unregistered": (
        "{name} is not an entity type here; the memory was stored, the type was not.{named}"
    ),
    "type_pending": (
        "{type} is pending; an admin accepts it. The memory was stored, the type was not."
    ),
    "type_ambiguous": "{name} is an alias of {among}; the memory was stored, the type was not.",
    "entity_not_named": (
        "entity_types names {name}, which this memory does not mention in entities or "
        "relations; its type was not stored. Add {name} to entities to type it."
    ),
    "endpoint_type": (
        "{name} expects {expected} as its {end}; {entity} is typed {actual}. The fact was "
        "stored; if {entity} is not {expected}, check the verb. Nothing needs retrying."
    ),
}


class SnapshotView(Protocol):
    """What the notes read of a namespace's ontology snapshot."""

    @property
    def relation_map(self) -> RelationMap: ...

    @property
    def types(self) -> TypeTree: ...

    @property
    def cold(self) -> bool: ...

    def relation_state(self, spelling: str, stored: str) -> Literal["pending", "retired"] | None:
        """`stored`: the spelling's stored form (`lemma_relation`), which the caller has."""
        ...


@dataclass(frozen=True, slots=True)
class Note:
    kind: NoteKind
    # the verb, type or entity as the write spelled it
    name: str
    reason: NoteReason
    # the registered verb the fact was stored under; "" when nothing was stored under one
    stored_as: str
    text: str
    # the closest accepted term to `name`; "" for none
    suggest: str = ""


class WriteNotes(NamedTuple):
    notes: list[Note]
    # canonical entity name -> the accepted type the write gave it
    types: dict[str, str]


def relation_notes(
    snap: SnapshotView, verbs: Sequence[tuple[str, str]], suggested: Suggested | None = None
) -> list[Note]:
    """A note for each of `verbs` (a verb as written, and its stored form, `lemma_relation`)
    the vocabulary does not hold as written, once per stored form (naming its first
    spelling): a forward alias (`alias`, stored under its verb), a pending or retired
    relation, or none (`unregistered`). A name or an inverse spelling draws none, nor does
    a form two accepted verbs claim, or an alias of a verb whose name's form is one (stored
    as written, `RelationMap.fold_for_write`): both are in the vocabulary, and the snapshot
    build logs the collision."""
    if snap.cold:
        return []
    rmap = snap.relation_map
    first: dict[str, str] = {}
    for v, stored in verbs:
        first.setdefault(stored, " ".join(v.split()))
    notes: list[Note] = []
    for stored, verb in first.items():
        if stored in rmap.collisions:
            continue
        hit = rmap.resolve(stored)
        if hit is not None:
            if hit.via == "alias" and rmap.fold_for_write(stored) != stored:
                text = _TEXT["alias"].format(name=verb, canonical=hit.canonical)
                notes.append(Note("relation_verb", verb, "alias", hit.canonical, text))
            continue
        reason: NoteReason = snap.relation_state(verb, stored) or "unregistered"
        hint = suggest(snap, "relation_verb", verb, suggested) if reason == "unregistered" else ""
        notes.append(Note("relation_verb", verb, reason, "", _TEXT[reason].format(name=verb), hint))
    return notes


def type_notes(
    snap: SnapshotView,
    given: Mapping[str, str],
    named: Collection[str],
    suggested: Suggested | None = None,
) -> tuple[dict[str, str], list[Note]]:
    """The types of `given` (entity -> type spelling) that resolve to an accepted type, by
    canonical entity name, and a note for each pair that does not: an entity outside
    `named` (`entity_not_named`), a pending type, an alias two types claim, or no type.
    Of two spellings of one entity, the first by spelling gives its type."""
    if snap.cold or not given:
        return {}, []
    tree = snap.types
    resolved: dict[str, str] = {}
    notes: list[Note] = []
    for entity, spelling in sorted(given.items()):
        name = canonical_entity_text(entity)
        if name not in named:
            text = _TEXT["entity_not_named"].format(name=entity)
            notes.append(Note("entity_type", entity, "entity_not_named", "", text))
            continue
        hit = tree.resolve(spelling)
        if hit.state == "accepted":
            resolved.setdefault(name, hit.name)
        elif hit.state == "pending":
            text = _TEXT["type_pending"].format(type=hit.name)
            notes.append(Note("entity_type", spelling, "type_pending", "", text))
        elif hit.state == "ambiguous":
            text = _TEXT["type_ambiguous"].format(name=spelling, among=_alias_of(hit.among))
            notes.append(Note("entity_type", spelling, "type_ambiguous", "", text))
        else:
            first = list(islice(tree.accepted, TYPES_NAMED))
            include = f" Accepted types include {', '.join(first)}." if first else ""
            text = _TEXT["type_unregistered"].format(name=spelling, named=include)
            hint = suggest(snap, "entity_type", spelling, suggested)
            notes.append(Note("entity_type", spelling, "type_unregistered", "", text, hint))
    return resolved, notes


def endpoint_notes(
    snap: SnapshotView, triples: Sequence[Kept], types: Mapping[str, str]
) -> list[Note]:
    """A note for each end of a written triple (as written and as stored) whose type its
    verb's endpoint list does not admit, where the verb lists an `entity:<type>` token at
    that end and the end has a type in `types` (canonical entity name -> type). An
    item-only list, or the bare `entity` class, gives no note. An inverse spelling reads
    the verb from its other end, and its fact is stored under the inverse."""
    if snap.cold or not types:
        return []
    rmap, tree = snap.relation_map, snap.types
    notes: list[Note] = []
    for (_, verb, _), (subject, stored_verb, obj) in triples:
        hit = rmap.resolve(stored_verb)
        if hit is None:
            continue
        rel = rmap.defs[hit.canonical]
        froms, tos = (
            (rel.to_types, rel.from_types) if hit.is_inverse else (rel.from_types, rel.to_types)
        )
        stored_as = hit.inverse if hit.is_inverse else hit.canonical
        for end, entity, listed in (("subject", subject, froms), ("object", obj, tos)):
            kinds = [t.removeprefix("entity:") for t in listed if t.startswith("entity:")]
            actual = types.get(entity)
            if actual is None or not kinds or "entity" in listed:
                continue
            # A token names its type in lower case; the tree reads it as any spelling.
            if any(actual in tree.expand(tree.resolve(k).name or k) for k in kinds):
                continue
            written = " ".join(verb.split())
            text = _TEXT["endpoint_type"].format(
                name=written, expected=_either(kinds), end=end, entity=entity, actual=actual
            )
            notes.append(Note("relation_verb", written, "endpoint_type", stored_as, text))
    return notes


def named_set(entities: Iterable[str], relations: Iterable[Sequence[str]]) -> frozenset[str]:
    """The entities a write names, canonical: its `entities` (two characters or more, as
    the row stores them) and the ends of each triple the writer keeps."""
    return _named(entities, filter(None, (stored_triple(*t) for t in relations)))


def suggest(
    snap: SnapshotView, kind: NoteKind, spelling: str, suggested: Suggested | None = None
) -> str:
    """The accepted term of `kind` closest to `spelling`: one whose name or alias folds as
    it does (`key_text`), else the name within SUGGEST_EDITS_MAX edits of its key, the
    fewest edits, then the shorter, then by name; "" for none. A type spelling that folds
    as an accepted type's name or alias resolves to it, so only the edits are left. Read
    from, and added to, `suggested` when given."""
    key = key_text(spelling)
    if not key:
        return ""
    if suggested is None:
        return _closest(snap, kind, key)
    if (kind, key) not in suggested:
        suggested[kind, key] = _closest(snap, kind, key)
    return suggested[kind, key]


def for_write(
    snap: SnapshotView,
    *,
    relations: Sequence[Sequence[str]],
    given: Mapping[str, str] | None,
    entities: Sequence[str],
    suggested: Suggested | None = None,
) -> WriteNotes:
    """The notes of one write (or bulk entry) of `relations` (subject, verb, object as
    written), `given` types (entity -> type spelling) and `entities`, and the types that
    resolved, for the type rows. Triples the writer drops (`stored_triple`), and those past
    the first `MAX_TRIPLES_PER_ROW` it keeps, draw no note: a note says what was stored.
    Each verb read is stemmed once. `suggested`: the suggestions the request made, shared
    by its writes."""
    if snap.cold:
        return WriteNotes([], {})
    # A bulk entry's `relations` are unbounded: with no types, only the triples the writer
    # stores are read. Types read the ends of every triple it keeps (`named_set`).
    each = ((t, s) for t in relations if (s := stored_triple(*t)) is not None)
    kept: list[Kept] = list(each if given else islice(each, MAX_TRIPLES_PER_ROW))
    graphed = kept[:MAX_TRIPLES_PER_ROW]
    notes = relation_notes(snap, [(t[1], s[1]) for t, s in graphed], suggested)
    types: dict[str, str] = {}
    typed: list[Note] = []
    if given:
        named = _named(entities, (s for _, s in kept))
        types, typed = type_notes(snap, given, named, suggested)
    # A triple stated twice draws its endpoint note once.
    ends = endpoint_notes(snap, graphed, types)
    every = dict.fromkeys([*notes, *typed, *ends])
    return WriteNotes(list(every), types)


def _named(entities: Iterable[str], stored: Iterable[tuple[str, str, str]]) -> frozenset[str]:
    """`named_set` of triples already in their stored form."""
    named = {name for e in entities if len(name := canonical_entity_text(str(e))) >= 2}
    for subject, _, obj in stored:
        named.update((subject, obj))
    return frozenset(named)


def _closest(snap: SnapshotView, kind: NoteKind, key: str) -> str:
    """`suggest` for a spelling of key `key`, read from the snapshot."""
    if kind == "entity_type":
        keys: Mapping[str, tuple[str, int]] = snap.types.accepted
    else:
        # The vocabulary's keys are folded once per snapshot (`RelationMap.by_key`).
        rmap = snap.relation_map
        if (name := rmap.by_key.get(key)) is not None:
            return name
        keys = rmap.name_keys
    chars = char_mask(key)
    best: tuple[int, int, str] | None = None
    for name, (theirs, their_chars) in keys.items():
        # Keys within SUGGEST_EDITS_MAX edits differ in at most twice as many bits of their
        # `char_mask`: one XOR rules out most of a large vocabulary before an edit count.
        if (chars ^ their_chars).bit_count() > 2 * SUGGEST_EDITS_MAX:
            continue
        edits = _edits_within(key, theirs, SUGGEST_EDITS_MAX)
        if edits is not None and (best is None or (edits, len(name), name) < best):
            best = (edits, len(name), name)
    return "" if best is None else best[2]


def _alias_of(among: Sequence[str]) -> str:
    """`both a and b`, or `a, b and c`."""
    if len(among) == 2:
        return f"both {among[0]} and {among[1]}"
    return f"{', '.join(among[:-1])} and {among[-1]}"


def _either(kinds: Sequence[str]) -> str:
    """`a service`, or `a service or an account`."""
    return " or ".join(f"{'an' if k[:1] in ('a', 'e', 'i', 'o') else 'a'} {k}" for k in kinds)


def _edits_within(a: str, b: str, limit: int) -> int | None:
    """The Levenshtein distance of `a` and `b` when it is at most `limit`; None past it.
    A row whose smallest cell is past `limit` ends the count: no later row is smaller."""
    if abs(len(a) - len(b)) > limit:
        return None
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        diagonal, row[0] = row[0], i
        for j, cb in enumerate(b, start=1):
            diagonal, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, diagonal + (ca != cb))
        if min(row) > limit:
            return None
    return row[-1] if row[-1] <= limit else None
