"""The entity types of a namespace as a write resolves them and a filter expands them: a
spelling, by its name or an alias in the vocabulary's comparison space
(`vocabulary_fold.key_text`), resolves to the accepted type it names, a pending one,
several (an alias two types claim) or none; and a type expands to itself and the types
below it (docs/architecture/team-vocabulary.md#parent-types).

A type may name one parent type, an entity type of the namespace. At most `MAX_ABOVE`
parent types stand above a type, and no type is above itself: a register refuses a parent
type that would break either (`check_parent`), and a retire of a type that live types name
as their parent (`check_retire`). On a retire that sets a parent type, the tree checks only
for a loop (`check_loop`); the register also refuses a name the namespace holds no entity
type of at any status (`namespace_ontology._check_types`), and the restore that makes the
type live runs `check_parent` in full. A chain broken anyway (a parent type retired by a
build that predates parent types, a pending parent type of an accepted type) reads as cut
where it breaks: a type whose parent type is not accepted, and every type on a cycle, reads
as top-level, and a type more than `MAX_ABOVE` levels down is a subtype of the three types
nearest above it only. Each such type is `broken`, which the list warns of.

A non-empty parent type is stored only once every live replica runs
`ONTOLOGY_TYPES_MIGRATION`: an older build's register would store the row without it.

Pure. `ontology_layers.derive` builds one tree per ontology snapshot from the namespace's
accepted and pending entity types.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple

from server.identity.domain.vocabulary_fold import char_mask, key_text

# schemas/migrations/409_ontology_types.sql: the first build that stores `parent_type`
# and `source`.
ONTOLOGY_TYPES_MIGRATION: Final = 409
# The parent types that may stand above a type: four levels.
# not a setting: the depth a register enforces and every reader expands to; replicas must agree
MAX_ABOVE: Final = 3

# Why a type's chain of parent types is cut: its parent type is no accepted type, the
# chain loops back to it, or more than MAX_ABOVE parent types stand above it.
Broken = Literal["parent", "cycle", "deep"]

# The one empty mapping every tree without parent types shares.
_NONE: Final[Mapping[str, Any]] = MappingProxyType({})


class TypeEntry(NamedTuple):
    name: str
    status: str  # accepted | pending; any other status is left out
    aliases: tuple[str, ...] = ()
    # the name of its parent type; '' for a top-level type
    parent: str = ""


class TypeLookup(NamedTuple):
    state: Literal["accepted", "pending", "ambiguous", "unknown"]
    # the type named: accepted or pending; "" for the other states
    name: str = ""
    # the accepted types an ambiguous spelling names, by name
    among: tuple[str, ...] = ()


class Refusal(NamedTuple):
    """Why a write's parent type, or its retire, is refused."""

    reason: Literal[
        "parent_type_unknown",
        "parent_type_cycle",
        "parent_type_depth",
        "parent_type_pending",
        "type_has_children",
    ]
    # parent_type_cycle, parent_type_depth: the chain of types it names, top first
    chain: tuple[str, ...] = ()
    # type_has_children: the retired type and its live subtypes, by name
    parent: str = ""
    children: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TypeTree:
    # accepted type -> key_text of its name and its `char_mask`, by name: what a note's
    # suggestion compares an unknown type with
    accepted: Mapping[str, tuple[str, int]]
    # key_text of an accepted type's name or alias -> the type; ambiguous keys absent
    by_key: Mapping[str, str]
    # key -> the accepted types claiming it, by name
    ambiguous: Mapping[str, tuple[str, ...]]
    # key_text of a pending type's name or alias -> the type, where no accepted one holds it
    pending: Mapping[str, str]
    # accepted type -> its accepted parent type, for each type below another; a type whose
    # parent type is not accepted, or that is on a cycle, reads as top-level and is absent
    parent: Mapping[str, str] = _NONE
    # accepted type -> itself and every type below it, up to MAX_ABOVE levels down, for
    # each type with a subtype
    subtypes: Mapping[str, frozenset[str]] = _NONE
    # accepted type -> why its chain is cut, for each type whose chain is
    broken: Mapping[str, Broken] = _NONE
    # XOR of each accepted type's hash with its parent type's: moves when a type is
    # accepted, retired or given another parent type. In-process only.
    fingerprint: int = 0

    @property
    def empty(self) -> bool:
        """Whether no entity type is accepted."""
        return not self.accepted

    def resolve(self, spelling: str) -> TypeLookup:
        """The type `spelling` names by its name or an alias, accepted types first."""
        key = key_text(spelling)
        if (name := self.by_key.get(key)) is not None:
            return TypeLookup("accepted", name)
        if (among := self.ambiguous.get(key)) is not None:
            return TypeLookup("ambiguous", among=among)
        if (name := self.pending.get(key)) is not None:
            return TypeLookup("pending", name)
        return TypeLookup("unknown")

    def expand(self, name: str) -> frozenset[str]:
        """The types a filter or an endpoint list naming `name` admits: the type and its
        subtypes."""
        return self.subtypes.get(name) or frozenset((name,))

    def chain(self, name: str) -> tuple[str, ...]:
        """The type, its parent type and every type above it as `parent` links them, past
        MAX_ABOVE too. `parent` holds no cycle, so the walk ends at a top-level type."""
        out = [name]
        while above := self.parent.get(out[-1]):
            out.append(above)
        return tuple(out)

    def admits(self, allowed: str, actual: str) -> bool:
        """Whether a filter or an endpoint list naming `allowed` admits type `actual`."""
        return actual == allowed or actual in self.subtypes.get(allowed, ())


def build(entries: Iterable[TypeEntry]) -> TypeTree:
    """The tree of the accepted and pending entries. O(T · MAX_ABOVE) for T accepted types."""
    accepted: dict[str, tuple[str, int]] = {}
    claims: dict[str, set[str]] = {}
    pending_claims: dict[str, str] = {}
    declared: dict[str, str] = {}
    for e in sorted(entries):
        keys = {key_text(e.name), *map(key_text, e.aliases)} - {""}
        if e.status == "accepted":
            name_key = key_text(e.name)
            accepted[e.name] = (name_key, char_mask(name_key))
            for key in keys:
                claims.setdefault(key, set()).add(e.name)
            if e.parent:
                declared[e.name] = e.parent
        elif e.status == "pending":
            for key in keys:
                pending_claims.setdefault(key, e.name)
    by_key = {key: next(iter(names)) for key, names in claims.items() if len(names) == 1}
    ambiguous = {key: tuple(sorted(names)) for key, names in claims.items() if len(names) > 1}
    parent, broken = _links(declared, accepted)
    subtypes: dict[str, set[str]] = {}
    for name in parent:
        above, steps = name, 0
        while steps < MAX_ABOVE and (above := parent.get(above, "")):
            subtypes.setdefault(above, {above}).add(name)
            steps += 1
        if above in parent:  # a parent type past the third
            broken.setdefault(name, "deep")
    fingerprint = 0
    for name in accepted:
        fingerprint ^= hash((name, parent.get(name, "")))
    return TypeTree(
        accepted=MappingProxyType(accepted),
        by_key=MappingProxyType(by_key),
        ambiguous=MappingProxyType(ambiguous),
        pending=MappingProxyType({k: n for k, n in pending_claims.items() if k not in claims}),
        parent=MappingProxyType(parent) if parent else _NONE,
        subtypes=MappingProxyType({k: frozenset(v) for k, v in subtypes.items()})
        if subtypes
        else _NONE,
        broken=MappingProxyType(broken) if broken else _NONE,
        fingerprint=fingerprint,
    )


def _links(
    declared: Mapping[str, str], accepted: Collection[str]
) -> tuple[dict[str, str], dict[str, Broken]]:
    """Each accepted type's link to its accepted parent type, and the types whose link is
    cut: a parent type that is not accepted, or a cycle. Each type has one parent type, so
    a walk up from any type ends at a top-level type or runs into one cycle: every type is
    walked once. O(T)."""
    parent: dict[str, str] = {}
    broken: dict[str, Broken] = {}
    for name, above in declared.items():
        if above in accepted:
            parent[name] = above
        else:
            broken[name] = "parent"
    walked: set[str] = set()
    for start in parent:
        path: list[str] = []
        on_path: set[str] = set()
        name = start
        while name in parent and name not in walked:
            walked.add(name)
            path.append(name)
            on_path.add(name)
            name = parent[name]
        if name in on_path:  # the walk came back onto itself: the rest of `path` is a cycle
            for looped in path[path.index(name) :]:
                broken[looped] = "cycle"
    for name, why in broken.items():
        if why == "cycle":
            del parent[name]
    return parent, broken


# The tree of a namespace with no entity type.
EMPTY: Final = build(())


def endpoint_subtypes(tree: TypeTree) -> Mapping[str, frozenset[str]]:
    """`tree.subtypes` keyed as `resolve` reads a spelling, without the type itself: each key
    of an accepted type with a subtype (`by_key`: its name and aliases) -> the keys of every
    type below it. A link's endpoint token names a type in lower case (`entity:sales_order`
    for `Sales Order`), so `relations.allowed` finds both types by these keys. The type's
    own keys are left out: an end of the listed type passes only as listed, whether or not
    the type has a subtype."""
    if not tree.subtypes:
        return _NONE
    keys_of: dict[str, list[str]] = {}
    for key, name in tree.by_key.items():
        keys_of.setdefault(name, []).append(key)
    below_keys = {
        name: frozenset(k for below in types if below != name for k in keys_of.get(below, ()))
        for name, types in tree.subtypes.items()
    }
    return MappingProxyType(
        {key: below_keys[name] for key, name in tree.by_key.items() if name in below_keys}
    )


# ─── Writes ────────────────────────────────────────────────────────────────


def children_of(types: Iterable[TypeEntry]) -> dict[str, set[str]]:
    """The types naming each type as their parent type, by its name: the index
    `check_parent` and `check_retire` walk down."""
    out: dict[str, set[str]] = {}
    for t in types:
        if t.parent:
            out.setdefault(t.parent, set()).add(t.name)
    return out


def check_parent(
    types: Mapping[str, TypeEntry], children: Mapping[str, Collection[str]], name: str
) -> Refusal | None:
    """The refusal of `name`'s parent type, or None. `types` holds the live entity types
    (accepted and pending) by name, `name` as the write leaves it, and `children` their
    `children_of` index: the parent type is one of them; the type is not above itself; at
    most MAX_ABOVE parent types stand above it and above its deepest subtype; and an
    accepted type's parent type is accepted. O(depth) up the chain and O(subtypes) down."""
    entry = types[name]
    above: list[str] = []
    if entry.parent:
        if entry.parent not in types:
            return Refusal("parent_type_unknown")
        above = _above(types, name)
        if above[-1] == name:
            return Refusal("parent_type_cycle", chain=(*reversed(above), name))
    # A top-level type too: live subtypes may already name a type a restore brings back.
    below = _deepest(children, name)
    if len(above) + len(below) > MAX_ABOVE:
        return Refusal("parent_type_depth", chain=(*reversed(above), name, *below))
    if entry.parent and entry.status == "accepted" and types[entry.parent].status == "pending":
        return Refusal("parent_type_pending")
    return None


def check_loop(types: Mapping[str, TypeEntry], name: str) -> Refusal | None:
    """`parent_type_cycle` when `name`'s parent type is one of `types` and the parent types
    above it lead back to `name`, else None: what a retire that sets a parent type checks.
    `types` holds the live entity types by name, `name` as the write leaves it. A parent
    type that is not live, the depth and a pending parent type are checked by the restore
    that makes the type live (`check_parent`)."""
    if types[name].parent not in types:
        return None
    above = _above(types, name)
    if above[-1] != name:
        return None
    return Refusal("parent_type_cycle", chain=(*reversed(above), name))


def _above(types: Mapping[str, TypeEntry], name: str) -> list[str]:
    """`name`'s parent type, one of `types`, and the types above it, nearest first, up to
    `name` itself or a cut: a parent type `types` does not hold, or a loop above `name`."""
    above = [types[name].parent]
    while above[-1] != name:
        over = types[above[-1]].parent
        if not over or over not in types or over in above:
            break
        above.append(over)
    return above


def _deepest(children: Mapping[str, Collection[str]], name: str) -> tuple[str, ...]:
    """The longest chain of `name`'s subtypes in `children`, nearest first, read no further
    than one level past what MAX_ABOVE allows; `name` is never its own subtype."""

    def down(at: str, seen: frozenset[str]) -> tuple[str, ...]:
        best: tuple[str, ...] = ()
        if len(seen) > MAX_ABOVE + 1:
            return best
        for child in sorted(children.get(at, ())):
            if child not in seen:
                path = (child, *down(child, seen | {child}))
                if len(path) > len(best):
                    best = path
        return best

    return down(name, frozenset((name,)))


def check_retire(
    types: Mapping[str, TypeEntry],
    children: Mapping[str, Collection[str]],
    names: Collection[str],
    also: Collection[str] = (),
    *,
    accepted_only: bool = False,
) -> Refusal | None:
    """`type_has_children` when a live type of `types` (an accepted one, `accepted_only`)
    names one of `names`, the types a write retires, as its parent type, unless `names` or
    `also` (the same write's reparents) holds it; None otherwise. `children` is the
    `children_of` index of `types`. The first such type by name is named, with its
    children."""
    kept = {*names, *also}
    for name in sorted(names):
        held = tuple(
            sorted(
                c
                for c in children.get(name, ())
                if c not in kept and (not accepted_only or types[c].status == "accepted")
            )
        )
        if held:
            return Refusal("type_has_children", parent=name, children=held)
    return None
