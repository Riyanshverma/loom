"""What applying one row of an ontology plan does, in one sentence: the text the plan
serves on each row, so the dashboard, the CLI and a CI summary say the same.

A sentence is chosen by the row's action and the class of the fields it changes, and
filled with the term's names, the namespace and, where a row adds an alias or an inverse
or turns on memory-facts use, how many stored facts read differently (`counts`, by stored
form; None when they could not be read, and the sentence then says "facts").

Pure.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from server.identity.domain import ontology_layers, relation_map, relations
from server.identity.domain.ontology_doc import TermEntry
from server.identity.domain.ontology_layers import SEED_BY_NAME
from server.identity.domain.ontology_plan import Planned
from server.identity.domain.relations import RelationDef

# A field's name in a sentence.
_FIELD_WORDS: Final = {
    "aliases": "aliases",
    "code_refs": "code refs",
    "from_types": "from types",
    "to_types": "to types",
    "memory_facts": "memory-facts use",
    "parent_type": "parent type",
    "usage_notes": "usage notes",
    "authority_class": "authority class",
}
_TEXT: Final = {
    "add_type": "Extraction offers it within a minute.",
    "add_pending": "Nothing changes until someone accepts it.",
    "add": "It applies in {namespace} within a minute.",
    "description": (
        "Extraction reads the new description within a minute; agents read it in new "
        "sessions when the term is delivered."
    ),
    "usage_notes": "Agents read the new notes in new sessions.",
    "parent_type": "Filters for {parent} include it.",
    "parent_cleared": "It becomes a top-level type.",
    "alias_added": "New facts written as {alias} are stored as {name}{counted}.",
    "alias_removed": (
        "New facts written as {alias} stay {alias}; relation={alias} no longer finds {name} facts."
    ),
    "inverse_added": "{facts} written as {inverse} will read as {name}, with their ends swapped.",
    "use": "{name} is used for memory facts in {namespace}{counted}.",
    "stop": "Facts keep their verb; relation={spelling} no longer reads {name} facts.",
    "stop_bare": "Memory facts no longer use {name} in {namespace}.",
    "copy": "Makes a copy for {namespace}; later changes to the seed's {name} no longer reach it.",
    "follow": "{namespace} uses the seed's fields again; {namespace}'s code refs stay.",
    "hide": "It stops applying in {namespace}.",
    "show": "It applies in {namespace} again, as it was before it was hidden.",
    "retire": "Extraction stops offering it; stored facts and types stay.",
    "kept": "Changed in Loom since the file's base; the file does not change it.",
    "kept_create_only": "Loom's kept: already in {namespace}.",
    "kept_choice": "Loom's version is kept.",
    "merged": "Applies the file's {theirs}; keeps Loom's {ours}.",
    "applies": "Applies the file's {theirs}.",
    "conflict": "Choose Loom's or the file's {fields}.",
}


def consequence(
    row: Planned,
    namespace: str,
    *,
    counts: Mapping[str, int] | None,
    create_only: bool = False,
    keep_loom: bool = False,
) -> str:
    """The sentence for `row`; '' for a row that changes nothing. `keep_loom`: the caller
    named the term in `keep_loom`."""
    words = {"name": row.key[1], "namespace": namespace}
    action = row.action
    if action in ("same", "untouched"):
        return ""
    if action == "refused":
        return row.refusal.text if row.refusal is not None else ""
    if action == "kept":
        return _TEXT[_kept(row, create_only, keep_loom)].format(**words)
    if action == "conflict":
        named = _listed([_word(f.field) for f in row.fields if f.conflict] or ["fields"])
        return _TEXT["conflict"].format(fields=named)
    if action in ("hide", "show", "retire"):
        return _TEXT[action].format(**words)
    if action == "follow":
        return _TEXT["follow"].format(**words)
    if action == "add":
        return _add(row, words, counts)
    return _change(row, words, counts)


def _kept(row: Planned, create_only: bool, keep_loom: bool) -> str:
    """Why Loom's version stays: `create_only`, the caller's choice, or a change made in
    Loom since the base or the file's `meta.sha256`."""
    if create_only:
        return "kept_create_only"
    since_base = row.base is not None or (row.file is not None and bool(row.file.meta_sha256))
    return "kept" if since_base and not keep_loom else "kept_choice"


def _add(row: Planned, words: dict[str, str], counts: Mapping[str, int] | None) -> str:
    result = row.result
    assert result is not None
    if result.status == "pending":
        return _TEXT["add_pending"]
    if row.key[0] == "entity_type":
        return _TEXT["add_type"]
    said = _relation_sentences(row, words, counts)
    return " ".join(said) if said else _TEXT["add"].format(**words)


def _change(row: Planned, words: dict[str, str], counts: Mapping[str, int] | None) -> str:
    """A change: whose values it applies when a base is compared, then what each changed
    field class does, or, for a term pending before and after, that nothing changes until
    someone accepts it: nothing reads a pending term."""
    changed = [f for f in row.fields if f.loom != f.result]
    said: list[str] = []
    loom, result = row.loom, row.result
    theirs = [_word(f.field) for f in changed if f.field not in ("layer", "status")]
    ours = [_word(f.field) for f in row.fields if row.base and f.result == f.loom != f.file]
    if loom is not None and result is not None and loom.status == result.status == "pending":
        if theirs:
            said.append(_applied(theirs, ours))
        return " ".join([*said, _TEXT["add_pending"]])
    if loom is not None and result is not None and loom.layer == "follow" != result.layer:
        said.append(_TEXT["copy"].format(**words))
    names = {f.field for f in changed}
    if "description" in names:
        said.append(_TEXT["description"])
    if "usage_notes" in names:
        said.append(_TEXT["usage_notes"])
    if "parent_type" in names and result is not None:
        parent = str(result.fields.get("parent_type") or "")
        key = "parent_type" if parent else "parent_cleared"
        said.append(_TEXT[key].format(parent=parent))
    said += _relation_sentences(row, words, counts)
    if theirs and (ours or not said):
        said.insert(0, _applied(theirs, ours))
    return " ".join(said)


def _applied(theirs: list[str], ours: list[str]) -> str:
    """Whose values a change applies: the file's `theirs`, and Loom's `ours` it keeps."""
    if ours:
        return _TEXT["merged"].format(theirs=_listed(theirs), ours=_listed(ours))
    return _TEXT["applies"].format(theirs=_listed(theirs))


def relation_forms(row: Planned) -> list[str]:
    """The stored forms whose fact counts the row's sentence names: the aliases and the
    inverse it adds to a relation, and the spellings a memory-facts use it turns on reads."""
    return [form for _spelling, _inverse, form in _spellings_read(row)]


def _spellings_read(row: Planned) -> list[tuple[str, bool, str]]:
    """(spelling, inverse, stored form) of each spelling the row starts reading as its
    relation: those it adds, or every one when the row turns memory facts' use of the
    relation on (an accept of an own relation, a use of a seed one); none when memory facts
    do not use the relation after the row."""
    if row.key[0] != "relation_verb" or row.result is None or not _uses(row.result):
        return []
    rel = _served(row.result)
    if rel is None:
        return []
    spelled = ontology_layers.folds(rel)
    if row.loom is not None and _uses(row.loom):
        before = _served(row.loom)
        had = set(ontology_layers.folds(before)) if before is not None else set()
        spelled = [s for s in spelled if s not in had]
    out, seen = [], {relation_map.stored_form(row.key[1])}
    for spelling, inverse in spelled:
        form = relation_map.stored_form(spelling)
        if form not in seen:
            seen.add(form)
            out.append((spelling, inverse, form))
    return out


def _relation_sentences(
    row: Planned, words: dict[str, str], counts: Mapping[str, int] | None
) -> list[str]:
    if row.key[0] != "relation_verb" or row.result is None:
        return []
    out: list[str] = []
    name = row.key[1]
    if name in SEED_BY_NAME and _uses(row.result) and not (row.loom and _uses(row.loom)):
        reads = [
            f"{_facts(counts, form)} written as {spelling} read as {name}"
            + (", the other way" if inverse else "")
            for spelling, inverse, form in _spellings_read(row)
        ]
        counted = f"; {'; '.join(reads)}" if reads else ""
        return [_TEXT["use"].format(**words, counted=counted)]
    if name in SEED_BY_NAME and row.loom is not None and _uses(row.loom) and not _uses(row.result):
        before = _served(row.loom)
        spellings = [s for s, _ in ontology_layers.folds(before)] if before else []
        if not spellings:
            return [_TEXT["stop_bare"].format(**words)]
        return [_TEXT["stop"].format(**words, spelling=spellings[0])]
    for spelling, inverse, form in _spellings_read(row):
        facts = _facts(counts, form)
        if inverse:
            # the sentence starts with `facts`, which is lowercase when nothing was counted
            first = facts[:1].upper() + facts[1:]
            out.append(_TEXT["inverse_added"].format(**words, facts=first, inverse=spelling))
            continue
        counted = "" if counts is None else f"; {facts} written as {spelling} read as {name}"
        out.append(_TEXT["alias_added"].format(**words, alias=spelling, counted=counted))
    # an alias memory facts did not read before the row changes nothing when it goes
    if row.loom is not None and _uses(row.loom):
        out += [_TEXT["alias_removed"].format(**words, alias=a) for a in _removed_aliases(row)]
    return out


def _removed_aliases(row: Planned) -> list[str]:
    before = set((row.loom.fields.get("aliases") if row.loom else None) or ())
    after = set((row.result.fields.get("aliases") if row.result else None) or ())
    return sorted(before - after)


def _served(entry: TermEntry | None) -> RelationDef | None:
    """The spellings a relation entry serves: its own, or the seed's for a seed relation
    that sets none (`relations.inherited`)."""
    if entry is None:
        return None
    rel = RelationDef(
        entry.name,
        inverse=str(entry.fields.get("inverse") or ""),
        aliases=tuple(entry.fields.get("aliases") or ()),
    )
    return relations.inherited(rel)


def _uses(entry: TermEntry) -> bool:
    """Whether memory facts read a relation's spellings, as `relation_map.build` folds
    them: an own relation's while it is accepted, a seed relation's while it is used and
    not hidden (a pending copy sets no use)."""
    if entry.layer == "own":
        return entry.status == "accepted"
    return bool(entry.memory_facts) and entry.layer != "hide"


def _facts(counts: Mapping[str, int] | None, form: str) -> str:
    if counts is None:
        return "facts"
    n = counts.get(form, 0)
    return f"{n} stored fact{'' if n == 1 else 's'}"


def _word(field: str) -> str:
    return _FIELD_WORDS.get(field, field.replace("_", " "))


def _listed(items: list[str]) -> str:
    items = list(dict.fromkeys(items))
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"
