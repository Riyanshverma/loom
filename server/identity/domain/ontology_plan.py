"""The plan of a `loom-ontology/1` file against a namespace's vocabulary: per term, what an
apply would do (docs/features/ontology-files.md#plan-and-apply).

Each term compares three versions: Loom's (the namespace's stored entry, as the caller
reads it), the file's, and the base's: the version of the file Loom last applied, sent as
`base`, or, term by term, the `meta.sha256` a file exported with meta carries. With a base,
a field only the file changed takes the file's value, a field only Loom changed keeps
Loom's, and one both changed to different values is a conflict on that field, which
`take_file` resolves for the whole term; set fields merge per element and never conflict.
Without one, a term the file sets differently is a change. `keep_loom` keeps Loom's version
of a term whatever the file or a prune would change in it.

The writes run in `write_order`: retires, hides and alias removals free names before the
edits, follows and shows that may take them, and the creates come last. `plan_sha256`
digests the plan, so an apply can say it wrote what a plan previewed.

Pure.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any, Final, Literal

from server.identity.domain import ontology_hash
from server.identity.domain.ontology_doc import Key, Layer, TermEntry

Action = Literal[
    "same",
    "add",
    "change",
    "kept",
    "conflict",
    "retire",
    "follow",
    "hide",
    "show",
    "refused",
    "untouched",
]
Cause = Literal["", "changed_in_loom", "both_added", "changed_since_preview"]
Mode = Literal["create_update", "create_only"]

# The actions whose rows `expect` leaves out: an apply writes nothing for them.
UNWRITTEN: Final = frozenset({"same", "kept", "untouched"})
# A term's state beside its fields, compared as fields are.
_STATE: Final = ("layer", "status", "memory_facts")
# The relation fields a follow of a seed relation drops (`ontology_layers.cleared`).
_RELATION_KEYS: Final = frozenset(
    {"inverse", "direction", "authority_class", "from_types", "to_types", "attributes", "aliases"}
)
_LAYER_MOVES: Final[Mapping[str, Action]] = {"follow": "follow", "hide": "hide"}
# A term's state as an own accepted term holds it.
_STATE_DEFAULTS: Final[Mapping[str, Any]] = {
    "layer": "own",
    "status": "accepted",
    "memory_facts": None,
}
_UNSET: Final = object()


@dataclass(frozen=True, slots=True)
class Refusal:
    reason: str
    field: str
    text: str


@dataclass(frozen=True, slots=True)
class FieldChange:
    """One field a row changes or conflicts on: its value in each version and the one the
    apply writes (None: the field at its default, or a term that version lacks)."""

    field: str
    base: Any
    loom: Any
    file: Any
    result: Any
    conflict: bool = False


@dataclass(frozen=True, slots=True)
class Options:
    mode: Mode = "create_update"
    prune: bool = False
    take_file: frozenset[Key] = frozenset()
    keep_loom: frozenset[Key] = frozenset()
    # the terms a plan may write; None: every term
    only: frozenset[Key] | None = None
    retarget: bool = False
    # the file names another scope: base and meta are dropped, and a prune is refused
    # unless `retarget`
    scope_mismatch: bool = False


@dataclass(frozen=True, slots=True)
class Planned:
    key: Key
    action: Action
    cause: Cause = ""
    base: TermEntry | None = None
    loom: TermEntry | None = None
    file: TermEntry | None = None
    # the entry the row stores: on a conflict the file's, as if `take_file` named it; None
    # for a row that stores nothing
    result: TermEntry | None = None
    fields: tuple[FieldChange, ...] = ()
    refusal: Refusal | None = None
    # planned because a prune drops a term the file does not list
    pruned: bool = False

    @property
    def writes(self) -> bool:
        """Whether an apply stores this row."""
        return self.result is not None and self.action not in ("conflict", "refused", *UNWRITTEN)


def loom_sha256(entry: TermEntry | None) -> str:
    """The digest the list serves for Loom's version of a term: what `expect` holds."""
    if entry is None:
        return ontology_hash.ABSENT
    return ontology_hash.term_sha256(entry.stored_form())


def plan(
    base: Mapping[Key, TermEntry] | None,
    loom: Mapping[Key, TermEntry],
    file: Mapping[Key, TermEntry],
    opts: Options,
) -> list[Planned]:
    """One row per term of `base`, `loom` and `file`, by key."""
    if opts.scope_mismatch:
        base = None
        file = {k: replace(e, meta_sha256="") for k, e in file.items()}
    keys = sorted({*loom, *file, *(base or {})})
    return [_planned(k, base, loom.get(k), file.get(k), opts) for k in keys]


def _planned(
    key: Key,
    base: Mapping[Key, TermEntry] | None,
    loom: TermEntry | None,
    file: TermEntry | None,
    opts: Options,
) -> Planned:
    b = base.get(key) if base is not None else None
    if opts.only is not None and key not in opts.only:
        return Planned(key, "untouched", base=b, loom=loom, file=file)
    if file is not None and loom is not None and file.canonical() == loom.canonical():
        return Planned(key, "same", base=b, loom=loom, file=file)
    if file is None:
        if loom is None or not opts.prune or (base is not None and b is None):
            # a term the file never listed, or one Loom added since the base: never pruned
            return Planned(key, "untouched", base=b, loom=loom, file=file)
        if b is not None and loom.layer != b.layer:
            # Loom holds the row at another layer than the base's, moved by an earlier
            # apply of this prune or in Loom since the base: that move wins over the
            # prune with no conflict, so a prune sent again writes nothing.
            return Planned(key, "untouched", base=b, loom=loom, file=file)
        reset = _reset(key, b, loom, opts)
        if key in opts.keep_loom and reset.action != "untouched":
            return Planned(key, "kept", base=b, loom=loom)
        return reset
    if loom is None:
        return _row(key, "add", b, loom, file, file)
    if opts.mode == "create_only" or key in opts.keep_loom:
        return Planned(key, "kept", base=b, loom=loom, file=file)
    if base is not None:
        if b is None:
            return _conflict(key, b, loom, file, set(_differing(loom, file)), "both_added", opts)
        return _three_way(key, b, loom, file, opts)
    if file.meta_sha256:
        if loom_sha256(loom) == file.meta_sha256:
            return _row(key, "change", None, loom, file, _kept_hidden(file, loom))
        if loom_sha256(_kept_hidden(file, loom)) == file.meta_sha256:
            return Planned(key, "kept", base=None, loom=loom, file=file)
        differing = set(_differing(loom, file))
        return _conflict(key, None, loom, file, differing, "changed_in_loom", opts)
    return _row(key, "change", None, loom, file, _kept_hidden(file, loom))


def _values(entry: TermEntry | None) -> dict[str, Any]:
    if entry is None:
        return {}
    return {
        "layer": entry.layer,
        "status": entry.status,
        "memory_facts": entry.memory_facts,
        **entry.fields,
    }


def _differing(a: TermEntry, b: TermEntry) -> Iterable[str]:
    va, vb = _values(a), _values(b)
    return (k for k in sorted({*va, *vb}) if va.get(k) != vb.get(k))


def _three_way(key: Key, b: TermEntry, loom: TermEntry, file: TermEntry, opts: Options) -> Planned:
    vb, vl, vf = _values(b), _values(loom), _values(file)
    out: dict[str, Any] = {}
    conflicts: set[str] = set()
    for name in sorted({*vb, *vl, *vf}):
        base_v, loom_v, file_v = vb.get(name), vl.get(name), vf.get(name)
        if file_v == loom_v or file_v == base_v:
            out[name] = loom_v
        elif loom_v == base_v:
            out[name] = file_v
        elif name in ontology_hash.SETS:
            out[name] = _set_merge(base_v, loom_v, file_v)
        else:
            conflicts.add(name)
            out[name] = file_v
    if conflicts and key not in opts.take_file:
        return _conflict(key, b, loom, file, conflicts, "changed_in_loom", opts)
    result = _entry(loom, out)
    if result.canonical() == loom.canonical():
        return Planned(key, "kept", base=b, loom=loom, file=file)
    return _row(key, "change", b, loom, file, result)


def _set_merge(base: Any, loom: Any, file: Any) -> list[Any] | None:
    """`(loom ∪ (file − base)) − (base − file)`: what either side added is added, what
    either removed is removed."""
    was, kept, sent = (set(_texts(v)) for v in (base, loom, file))
    merged = sorted((kept | (sent - was)) - (was - sent))
    return merged or None


def _texts(value: Any) -> list[Any]:
    return list(value or ())


def _conflict(
    key: Key,
    b: TermEntry | None,
    loom: TermEntry,
    file: TermEntry,
    conflicts: set[str],
    cause: Cause,
    opts: Options,
) -> Planned:
    """A term both sides changed: the file's values with `take_file`, else a conflict
    planned as the file's."""
    result = _kept_hidden(file, loom)
    if key in opts.take_file:
        return _row(key, "change", b, loom, file, result)
    fields = _changes(b, loom, file, result, conflicts)
    return Planned(key, "conflict", cause, b, loom, file, result, fields)


def _entry(loom: TermEntry, values: Mapping[str, Any]) -> TermEntry:
    """The entry `values` set over Loom's: a follow of a seed relation holds no relation
    field of its own."""
    layer: Layer = values.get("layer") or loom.layer
    fields = {
        k: v
        for k, v in values.items()
        if k not in _STATE
        and v not in (None, "", False, [])
        and not (layer == "follow" and k in _RELATION_KEYS)
    }
    return TermEntry(
        loom.kind,
        loom.name,
        layer,
        loom.layer_of if layer != "own" else "",
        values.get("status") or loom.status,
        values.get("memory_facts"),
        fields,
        loom.code_refs_hidden,
    )


def _kept_hidden(file: TermEntry, loom: TermEntry | None) -> TermEntry:
    """The file's entry as an apply stores it: with Loom's code refs the caller cannot read,
    which a write never drops."""
    if loom is None or not loom.code_refs_hidden:
        return file
    return replace(file, code_refs_hidden=loom.code_refs_hidden)


def _reset(key: Key, b: TermEntry | None, loom: TermEntry, opts: Options) -> Planned:
    """A prune of a term the file no longer lists: an own term is retired, a copy of a seed
    relation follows the seed again, a hide shows, and a follow drops its own fields and
    its memory-facts use; refused when the file names another scope and `retarget` is not
    sent."""
    values = _values(loom)
    action: Action = "change"
    if loom.layer == "own":
        values["status"], action = "retired", "retire"
    elif loom.layer == "copy_of":
        values.update(layer="follow", memory_facts=None, status="accepted")
        action = "follow"
    elif loom.layer == "hide":
        values["layer"] = "copy_of" if loom.status == "pending" or _copies(loom) else "follow"
        action = "show"
    else:
        values = {"layer": "follow", "status": "accepted", "memory_facts": None}
    result = _entry(loom, values)
    if result.canonical() == loom.canonical():
        return Planned(key, "untouched", base=b, loom=loom)
    row = replace(_row(key, action, b, loom, None, result), pruned=True)
    if opts.scope_mismatch and not opts.retarget:
        text = (
            "Not applied: this file was exported from another scope, so a prune would retire "
            "terms it never listed; send retarget to prune anyway."
        )
        return replace(row, action="refused", refusal=Refusal("scope_mismatch", "prune", text))
    return row


def _copies(entry: TermEntry) -> bool:
    return any(k in _RELATION_KEYS for k in entry.fields)


def _row(
    key: Key,
    action: Action,
    b: TermEntry | None,
    loom: TermEntry | None,
    file: TermEntry | None,
    result: TermEntry,
) -> Planned:
    """A row that writes `result`, its action named by what it changes over Loom's: a move
    of the layer alone is a follow, a hide or a show (a follow drops the copy's relation
    fields with it), and an own term's move to retired alone a retire."""
    if action == "change" and loom is not None:
        moved = set(_differing(loom, result))
        dropped = _RELATION_KEYS if result.layer == "follow" else frozenset()
        if "layer" in moved and moved - {"layer"} <= dropped:
            action = "show" if loom.layer == "hide" else _LAYER_MOVES.get(result.layer, action)
        elif moved == {"status"} and result.layer == "own" and result.status == "retired":
            action = "retire"
    return Planned(key, action, "", b, loom, file, result, _changes(b, loom, file, result, set()))


def _changes(
    b: TermEntry | None,
    loom: TermEntry | None,
    file: TermEntry | None,
    result: TermEntry,
    conflicts: set[str],
) -> tuple[FieldChange, ...]:
    """The fields on which the versions differ, Loom's and the result's always compared (a
    term Loom lacks holds no field), the base's and the file's when sent."""
    versions = [(b, b is not None), (loom, True), (file, file is not None), (result, True)]
    held = [(_values(e), present) for e, present in versions]
    out = []
    for name in sorted({k for values, _ in held for k in values}):
        if loom is None and _STATE_DEFAULTS.get(name, _UNSET) == _values(result).get(name):
            continue  # a new term's state at its default says nothing
        values = [v.get(name) for v, _ in held]
        shown = (v for v, (_, present) in zip(values, held, strict=True) if present)
        seen = {json.dumps(v, sort_keys=True) for v in shown}
        if len(seen) > 1:
            base, loom_v, file_v, result_v = values
            out.append(FieldChange(name, base, loom_v, file_v, result_v, name in conflicts))
    return tuple(out)


def apply_expect(rows: Sequence[Planned], expect: Mapping[Key, str] | None) -> list[Planned]:
    """The plan an apply writes once compared with the `expect` its preview answered: None
    compares nothing. Otherwise a term the plan acts on whose digest in Loom is no longer
    the expected one, and a row the plan would write that `expect` does not list (a term
    Loom changed after a preview that found it the same), becomes a conflict
    `changed_since_preview`. A row that writes nothing stays as it is: a retry of an apply
    that landed plans its terms `same` over digests its own write moved."""
    if expect is None:
        return list(rows)
    out = []
    for row in rows:
        if row.action in UNWRITTEN:
            out.append(row)
            continue
        now = loom_sha256(row.loom)
        listed = expect.get(row.key)
        if (listed is not None and listed != now) or (listed is None and row.writes):
            moved = replace(row, action="conflict", cause="changed_since_preview")
            out.append(replace(moved, result=row.result or row.file, refusal=None))
        else:
            out.append(row)
    return out


def expect_of(rows: Iterable[Planned]) -> list[tuple[Key, str]]:
    """What an apply sends to write exactly this plan: Loom's digest of every term the plan
    acts on."""
    return [(r.key, loom_sha256(r.loom)) for r in rows if r.action not in UNWRITTEN]


def plan_sha256(rows: Iterable[Planned]) -> str:
    """The digest of a plan: each term's action and the entry it writes, by key. A plan
    and the apply that re-plans it under the scope's claim digest alike when nothing moved."""
    listed = [
        [r.key[0], r.key[1], r.action, r.result.canonical() if r.result is not None else None]
        for r in sorted(rows, key=lambda r: r.key)
    ]
    text = json.dumps(listed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(text.encode()).hexdigest()


def _removes_alias(row: Planned) -> bool:
    before = set((row.loom.fields.get("aliases") if row.loom else None) or ())
    after = set((row.result.fields.get("aliases") if row.result else None) or ())
    return bool(before - after)


def _frees_names(row: Planned) -> bool:
    """Whether the row lets go of names a term holds: it hides a seed relation, or leaves a
    stored term retired, whatever else it changes, or an edit drops an alias. A hide of a
    seed relation the namespace stores no row of is planned as an add, yet the seed holds
    its name and aliases until it; an add of an own term holds none, retired or not."""
    result = row.result
    if result is None:
        return False
    if result.layer == "hide":
        return True
    if row.loom is None:
        return False
    return result.status == "retired" or (row.action == "change" and _removes_alias(row))


def write_order(rows: Iterable[Planned]) -> list[Planned]:
    """The rows an apply stores, in the order it checks and writes them: the rows that free
    names (retires, hides, alias removals), then edits, follows and shows, then creates, so
    a name a row frees is free for the rows after it. Each check reads the rows before it,
    so an entity type goes after the parent type the same plan makes live, and a type that
    leaves the live types or goes pending goes after the rows that move or retire its
    subtypes. A retired type waits for no parent type: its check takes one the plan adds
    before the add is written, so its retire frees names before any add takes them."""

    def group(r: Planned) -> int:
        if _frees_names(r):
            return 0
        return 2 if r.action == "add" else 1

    ordered = sorted((r for r in rows if r.writes), key=lambda r: (group(r), r.key))
    types = {r.key[1]: r for r in ordered if r.key[0] == "entity_type"}
    # the types the plan writes, by the parent type Loom holds for each
    subtypes: dict[str, list[Planned]] = {}
    for t in types.values():
        if t.loom is not None:
            subtypes.setdefault(_parent(t.loom), []).append(t)

    def first(r: Planned) -> list[Planned]:
        if r.key[0] != "entity_type" or r.result is None:
            return []
        rows: list[Planned] = []
        if r.result.status in _LIVE and (p := types.get(_parent(r.result))) is not None:
            rows.append(p)
        # as register's check: a type that leaves the live types, or goes pending
        if r.loom is not None and r.result.status not in (r.loom.status, "accepted"):
            rows += subtypes.get(r.key[1], [])
        return rows

    out: list[Planned] = []
    done: set[Key] = set()
    for top in ordered:
        # Depth first, each row after the rows `first` names, skipping a row already on
        # the path: with a stack, as a file may state a chain of parent types deeper than
        # recursion goes.
        path = {top.key}
        stack = [(top, iter(first(top)))]
        while stack:
            r, before = stack[-1]
            nxt = next((b for b in before if b.key not in done and b.key not in path), None)
            if nxt is not None:
                path.add(nxt.key)
                stack.append((nxt, iter(first(nxt))))
                continue
            stack.pop()
            path.discard(r.key)
            if r.key not in done:
                done.add(r.key)
                out.append(r)
    return out


_LIVE: Final = ("accepted", "pending")


def _parent(entry: TermEntry) -> str:
    return str(entry.fields.get("parent_type") or "")


def type_delta(row: Planned) -> Literal[-1, 0, 1]:
    """What writing the row as planned (a conflict as the file's) does to the number of
    accepted entity types."""
    if row.key[0] != "entity_type" or row.result is None:
        return 0
    before = row.loom is not None and row.loom.status == "accepted"
    after = row.result.status == "accepted"
    return 1 if after and not before else -1 if before and not after else 0
