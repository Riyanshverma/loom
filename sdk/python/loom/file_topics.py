"""Match a question to one file using only names in the pinned listing."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

from loom.file_selection import _incidental_file, _needs_context, _parts, _root, _spelling


def _terms(words: Iterable[str]) -> tuple[str, ...]:
    return tuple(w for w in words if len(w) >= 4 and w not in ("from", "with", "into"))


@dataclass(frozen=True, slots=True)
class Topic:
    path: str
    size_bytes: int | None
    loc: int
    stem: str
    directories: frozenset[str]
    names: frozenset[str]
    types: frozenset[tuple[str, str]]
    simple: frozenset[str]
    families: frozenset[tuple[str, str]]
    compounds: frozenset[tuple[str, ...]]
    rivals: frozenset[str]
    owners: frozenset[str]
    members: tuple[tuple[frozenset[str], frozenset[str]], ...]


def _families(types: set[str], methods: dict[str, set[str]]) -> frozenset[tuple[str, str]]:
    """At least three distinct variants on the same declared type."""
    result: set[tuple[str, str]] = set()
    for owner in types:
        name = owner.split("::")[-1]
        if not name.isalpha() or len(name) < 4:
            continue
        variants = {
            _spelling(method, all_words=True)
            for method in methods.get(owner, set())
            if not method.startswith("_")
        }
        actions = Counter(parts[0] for parts in variants if len(parts) >= 2 and len(parts[0]) >= 4)
        result.update((_root(name), action) for action, count in actions.items() if count >= 3)
    return frozenset(result)


def _compact(name: str) -> str:
    # Use substrings only to reject a suggestion. Both WorkPacket and
    # work_packet can compete with a question that spells it workpacket.
    return re.sub("[^a-z]", "", name.lower())


def topic(
    path: str, declarations: Iterable[tuple[str, str, str]], *, size_bytes: int | None, loc: int
) -> Topic:
    file = PurePosixPath(path)
    directories = frozenset(t for part in file.parent.parts for t in _parts(part))
    functions: dict[str, set[str]] = defaultdict(set)
    names: set[str] = set()
    types: set[tuple[str, str]] = set()
    simple: set[str] = set()
    declared: set[str] = set()
    compounds = set()
    # Short words such as API can rule out a match even when they cannot
    # establish one on their own.
    rivals = {_compact(file.stem)}
    owners: set[str] = set()
    for name, qualified, kind in declarations:
        parts = qualified.split("::")
        # The complete spelling matters for a type with several capitals.
        # A different language or tier may describe it with a different kind.
        owners.add(_root(_compact(name)))
        rivals.add(_compact(name))
        names.update(_parts(name))
        for owner in parts[1:-1]:
            owners.add(_root(_compact(owner)))
            names.update(_parts(owner))
            # Joining an unrelated type and a method can invent a name.
            # The owner collision check handles another definition on the same type.
            rivals.add(_compact(owner))
        if kind in ("method", "function") and len(parts) > 2:
            functions[qualified.rsplit("::", 1)[0]].add(name)
        if kind in ("class", "struct", "interface"):
            declared.add(qualified)
        if kind in ("method", "function", "class", "struct", "interface", "enum"):
            terms = _spelling(name, all_words=True)
            if name.isalpha() and len(name) >= 4:
                simple.add(name.lower())
            if len(set(_terms(terms))) >= 2:
                if len(terms) == 2 and kind in ("class", "struct", "interface", "enum"):
                    types.add((terms[0], terms[1]))
                compounds.add(terms)
    members = tuple(
        (frozenset(_parts(k.rsplit("::", 1)[-1])), frozenset(name.lower() for name in v))
        for k, v in functions.items()
        if len(v) >= 2
    )
    return Topic(
        path,
        size_bytes,
        loc,
        file.stem.strip("_").lower(),
        directories,
        frozenset(names),
        frozenset(types),
        frozenset(simple),
        _families(declared, functions),
        frozenset(compounds),
        frozenset(rivals),
        frozenset(owners),
        members,
    )


def _pair(first: str, second: str, left: str, right: str) -> bool:
    """Allow an abbreviation and an inflection in their original order."""
    return (
        first != second
        and left != right
        and len(left) >= 4
        and len(right) >= 4
        and (left.startswith(first) or first.startswith(left))
        and right[:5] == second[:5]
    )


def _declared(
    module: Topic, terms: set[str], pairs: list[tuple[str, str]], rivals: set[str]
) -> bool:
    # Two different phrases on the same topic, or one two-part declaration.
    overlaps = set()
    for name in module.compounds:
        matched = frozenset(name) & terms
        if len(matched) >= 2:
            # A longer name in another file can cover the same pair.
            rivals.add(module.path)
            overlaps.add(matched)
        if len(name) == 2 and any(_pair(name[0], name[1], a, b) for a, b in pairs):
            return True
    return len(overlaps) >= 2 and len(set().union(*overlaps)) >= 3


def _sibling(modules: tuple[Topic, ...], words: set[str]) -> tuple[str, ...]:
    """A method and a more specific version on the same type, such as send and _do_send."""
    matches = [m for m in modules if m.simple & words]
    if len(matches) != 1:
        return ()
    module = matches[0]
    for _, methods in module.members:
        for verb in methods & module.simple & words:
            if any(name.endswith("_" + verb) and name.strip("_") != verb for name in methods):
                return (module.path,)
    return ()


def _supports(words: list[str], module: Topic) -> bool:
    # One word names the file and the other occurs in a declaration.
    first, second = words
    for a, b in ((first, second), (second, first)):
        if _root(a) == _root(b) or not _terms((_root(b),)) or _root(b) == _root(module.stem):
            continue
        if (
            _root(a) == _root(module.stem) or (len(module.stem) >= 5 and a.startswith(module.stem))
        ) and _root(b) in module.names:
            return True
    return False


def _variants(modules: tuple[Topic, ...], terms: set[str]) -> dict[str, set[tuple[str, str]]]:
    """The same word cannot name the type and the action."""
    groups: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for module in modules:
        for owner, action in module.families:
            if owner in terms:
                for word in terms - {owner}:
                    if action in (word, word.removesuffix("ation")):
                        groups[module.path].add((owner, word))
                        groups[module.path].add((owner, action))
    return groups


def _rival(
    module: Topic, subjects: set[tuple[str, str]], terms: set[str], phrases: list[tuple[str, str]]
) -> bool:
    """Check the same two words in either order and accept longer names as rivals."""
    if any(left in name and right in name for name in module.rivals for left, right in subjects):
        return True
    return _declared(module, terms, phrases, set())


def match(modules: tuple[Topic, ...], query: str) -> tuple[str, ...]:
    """Check competing filenames and directories before suggesting a declaration."""
    # A module can name the subject without implementing the condition on it.
    # Leave those questions to source passages or the live index.
    if _needs_context(query):
        return ()
    words = re.findall(r"[a-zA-Z]{3,}", query.lower())
    roots = {_root(word) for word in words}
    adjacent = list(zip(words, words[1:], strict=False))
    pairs = {a + _root(b) for a, b in adjacent}
    directories: set[str] = set()
    competing: set[str] = set()
    winner = ""
    pair = re.fullmatch(r"[a-zA-Z]{3,} [a-zA-Z]{3,}", query)
    for module in modules:
        stem = module.stem
        if module.directories & roots:
            directories.add(module.path)
        if stem.removesuffix("e") in pairs:
            competing.add(module.path)
        if not stem.isascii() or not stem.isalpha() or len(stem) < 3:
            continue
        key = _root(stem)
        if any(len(root) >= 5 and key.startswith(root) for root in roots):
            competing.add(module.path)
        if key in roots or (len(stem) >= 4 and any(w.startswith(stem) for w in words)):
            competing.add(module.path)
            if (
                key in module.names or (pair and _supports(words, module))
            ) and not _incidental_file(query, stem):
                winner = module.path
    terms = set(_terms(roots))
    phrases = [
        (_root(a), _root(b))
        for a, b in re.findall(r"\b([a-z]{4,})[ \t]+(?=([a-z]{4,})\b)", query.lower())
    ]
    # A complete type name can be more specific than its first word as
    # a directory. Another declaration can still own the same phrase.
    named = {m.path for m in modules if m.types.intersection(phrases)}
    if named:
        alternatives = {m.path for m in modules if _declared(m, terms, phrases, competing)}
        return tuple(named) if len(named) == 1 and competing | alternatives <= named else ()
    competing.update(directories)
    if winner:
        if competing != {winner}:
            return ()
        if pair:
            subject = {(_root(words[0]), _root(words[1]))}
            if _variants(modules, terms).keys() - {winner} or any(
                m.path != winner and _rival(m, subject, terms, phrases) for m in modules
            ):
                return ()
        return (winner,)
    exact = set(words)
    # A pair of operations named on one type is more specific than a
    # compound containing only two words of the question.
    methods = {
        m.path
        for m in modules
        if any(owner & terms and len(names & exact) >= 2 for owner, names in m.members)
    }
    if not (methods or competing) and (families := _variants(modules, terms)):
        if len(families) != 1:
            return ()
        path, pairs_found = next(iter(families.items()))
        owners = {owner for owner, _ in pairs_found}
        for module in modules:
            if module.path != path and (
                owners & module.owners or _rival(module, pairs_found, terms, phrases)
            ):
                return ()
        return (path,)
    hits = methods or {m.path for m in modules if _declared(m, terms, phrases, competing)}
    if not (hits or competing) and len(terms) >= 2:
        return _sibling(modules, {w.removesuffix("s") for w in words})
    return tuple(hits) if len(hits) == 1 and competing <= hits else ()
