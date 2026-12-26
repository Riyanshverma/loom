"""Use observed links to find both files requested in a question about a call."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loom.file_selection import _WHERE, _ordered_anchors, _parts, _root
from loom.pointers import implementation_path

if TYPE_CHECKING:
    from loom.file_catalog import _Declaration


@dataclass(frozen=True, slots=True)
class Link:
    caller: _Declaration
    target: _Declaration
    kind: str


def _index(position: Any, rows: Sequence[Any]) -> bool:
    return type(position) is int and 0 <= position < len(rows)


def read_links(
    files: list[Mapping[str, Any]], declarations: list[list[_Declaration]]
) -> tuple[Link, ...]:
    """A missing or inconsistent link section leaves the ordinary catalog intact."""
    result: list[Link] = []
    remaining = 4096
    for i, file in enumerate(files):
        rows = file.get("links")
        if not isinstance(rows, list) or len(rows) > remaining:
            return ()
        remaining -= len(rows)
        seen: set[tuple[int, int, int, str]] = set()
        for row in rows:
            if not isinstance(row, list) or len(row) != 4:
                return ()
            a, j, b, kind = row
            if (
                not _index(j, files)
                or j == i
                or not _index(a, declarations[i])
                or not _index(b, declarations[j])
                or kind not in ("calls", "inherits")
                or files[i]["declarations"][a]["tier"] != "treesitter"
                or files[j]["declarations"][b]["tier"] != "treesitter"
                or (a, j, b, kind) in seen
            ):
                return ()
            seen.add((a, j, b, kind))
            caller, target = declarations[i][a], declarations[j][b]
            if any(d.qualified.rsplit("::", 1)[-1] != d.name for d in (caller, target)):
                return ()
            if kind == "calls" and caller.kind not in ("method", "function", "fixture"):
                return ()
            if kind == "inherits" and (
                caller.kind not in ("class", "struct", "interface")
                or target.kind
                not in ("class", "struct", "interface", "enum", "type", "trait", "record")
            ):
                return ()
            if implementation_path(caller.path) and implementation_path(target.path):
                result.append(Link(caller, target, kind))
    return tuple(result)


_OTHER_INTENT = re.compile(
    r"\b(?:tests?|testing|fixtures?|examples?|docs?|documentation|guides?|tutorials?|manuals?)\b",
    re.I,
)
_TYPE = re.compile(r"\b(?:inherits?|inheritance|extends?|base (?:class|type)|subclass)\b", re.I)
_MULTIPLE = re.compile(r"\b(?:trace|both|between|handoff|which (?:source )?files)\b", re.I)
_COMMON = frozenset(
    "where when does from with that what which this into these both "
    "will calls called implementation implemented trace find locate give show tell "
    "list file files function method class base type inherits extends defined declared "
    "uses using call caller callee invokes handoff between source".split()
)


def _plain(text: str) -> str:
    # Arguments describe the call site. They cannot identify the other file.
    depth = 0
    words: list[str] = []
    for char in text.replace("::", "."):
        if char == "(":
            depth += 1
        elif char == ")":
            if not depth:
                return ""
            depth -= 1
            if depth == 0:
                words.append(" ")
        elif depth:
            if char in "\"'`":
                return ""
        elif char != "`":
            words.append(char)
    return "" if depth else " ".join("".join(words).split())


def _terms(text: str) -> set[str]:
    # Names on one side cannot corroborate the other. Keep separate
    # mentions of the same words in the description.
    actions: set[str] = set()
    # Strip a qualified name before a second mention can remove just its suffix.
    for name in sorted(_ordered_anchors(text), key=len, reverse=True):
        identifier = re.escape(name)
        # "Find both files" gives no topic. In "how does X find a packet",
        # find describes the operation whose other end we are looking for.
        action = re.search(
            rf"\b(?:does|do|did|can|could|will|would)\s+{identifier}\s+(find|locate|show|list|trace)\b",
            text,
            re.I,
        )
        if action:
            actions.add(_root(action[1]))
        text = re.sub(r"(?<!\w)" + identifier + r"(?!\w)", " ", text)
    # One spelling per source word. A single past tense like "released" is one clue.
    return actions | {
        word[:-2] if len(word) >= 6 and word.endswith("ed") else _root(word)
        for word in re.findall(r"\b[A-Za-z]{4,}\b", text.lower())
        if word not in _COMMON
    }


def _supports(row: _Declaration, words: set[str], required: set[str]) -> bool:
    # Two separate words must point to the same owner or function.
    for name in (row.name, *row.qualified.split("::")[1:-1]):
        hit = {w for w in _parts(name) & words if len(w) >= 4}
        if len(hit) >= 2 and hit & required:
            return True
    return False


def _matches(row: _Declaration, anchor: str) -> bool:
    return row.name == anchor.rsplit(".", 1)[-1] and (
        "." + row.qualified.replace("::", ".")
    ).endswith("." + anchor)


def _evidence(query: str, clauses: list[str], name: str) -> tuple[set[str], set[str]]:
    words = _terms(query)
    if len(clauses) != 3:
        return words, words
    # For two locations, terms solely on the named side cannot explain the other.
    sides = [name in _ordered_anchors(c) for c in clauses[1:]]
    if sides.count(True) != 1:
        return set(), set()
    opposite = clauses[1 + sides.index(False)]
    if re.match(r"\s+it\s+(?:implemented|defined|declared|located)\b", opposite, re.I):
        return words, words
    return words, _terms(opposite)


_FORWARD = re.compile(
    r"(?:@\s+(?:calls?|invokes?|uses?|creates?|instantiates?|delegates? to|"
    r"inherits?|extends?|subclasses?)\b|"
    r"\b(?:called|invoked|used|created|instantiated|extended|inherited) by @|"
    r"\b(?:calls?|invocations?) (?:to [^@?!]+ )?from @|"
    r"\b(?:caller|subclass|derived (?:type|class))\s+@|"
    r"\b(?:callee|base (?:class|type)) of @|"
    r"\b(?:it (?:calls|invokes|extends|uses)|its (?:\w+\s+){0,4}(?:callee|base (?:class|type)))\b)",
    re.I,
)
_BACKWARD = re.compile(
    r"(?:@\s+(?:(?:is|was|gets)\s+)?(?:called|used|invoked|extended|instantiated)\b|"
    r"\b(?:calls?|invokes?|extends?|uses?|inherits? from|derived from|subclasses?)\s+@|"
    r"\b(?:calls?|invocations?) (?:from [^@?!]+ )?to @|"
    r"\b(?:callee|base (?:type|class))\s+@|"
    r"\b(?:caller|subclass|derived (?:type|class)) of @|"
    r"\b(?:its (?:\w+\s+){0,4}(?:caller|subclass|derived (?:type|class))|"
    r"that (?:calls|invokes|extends|uses) it)\b)",
    re.I,
)


_DIRECTION = re.compile(
    r"\b(?:call(?:s|er|ee|ed|ing)?|invok(?:e[sd]?|ing)|invocations?|us(?:e[sd]?|ing)|"
    r"extend(?:s|ed|ing)?|inherit(?:s|ed|ing)?|subclass(?:es)?|base (?:class|type))\b",
    re.I,
)


def _roles(query: str, name: str) -> tuple[bool, bool]:
    # The order of the questions and the direction of the dependency can differ.
    text = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", "@", query.replace("@", " "))
    clauses = _WHERE.split(text)
    if len(clauses) == 3 and "@" in clauses[1] and "@" not in clauses[2]:
        # In a follow-up question "it" can be either the caller or the callee.
        follow = re.sub(r"\bit\b", "@", clauses[2], flags=re.I)
        text = text.removesuffix(clauses[2]) + follow
    forward, backward = bool(_FORWARD.search(text)), bool(_BACKWARD.search(text))
    if not (forward or backward) and _DIRECTION.search(text):
        # A request names a relationship whose direction we cannot establish.
        return True, True
    return forward, backward


def _fits_sides(
    pair: tuple[str, str],
    sides: tuple[tuple[str, ...], ...],
    candidates: dict[str, set[str]],
) -> bool:
    return all(
        path in candidates.get(name, ())
        for path, names in zip(pair, sides, strict=False)
        for name in names
    )


def connected(
    query: str,
    anchors: tuple[str, ...],
    owners: Mapping[str, tuple[_Declaration, ...]],
    links: tuple[Link, ...],
) -> tuple[str, ...]:
    """Require a named endpoint, independent support and one file pair."""
    if not links or len(anchors) > 3 or _OTHER_INTENT.search(query):
        return ()
    query = _plain(query)
    if not query or _ordered_anchors(query) != anchors:
        return ()
    clauses = _WHERE.split(query)
    if len(clauses) > 3 or len(clauses) < 3 and not _MULTIPLE.search(query):
        return ()
    if not anchors:
        if len(clauses) != 3:
            return ()
        # "Where does persist ... and where are the locks released?"
        bare = re.match(r"\s+([A-Za-z]{4,})\b", clauses[1])
        if not bare or bare[1].lower() in _COMMON:
            return ()
        anchors = (bare[1],)
        second = _terms(clauses[2])
        clues = {bare[1]: (second, second)}
    else:
        clues = {name: _evidence(query, clauses, name) for name in anchors}
    candidates = {
        name: {d.path for d in owners.get(name.rsplit(".", 1)[-1], ()) if _matches(d, name)}
        for name in anchors
    }
    if not all(candidates.values()):
        return ()
    fixed = {name for name, paths in candidates.items() if len(paths) == 1}
    if not fixed:
        return ()
    kind = "inherits" if _TYPE.search(query) else "calls"
    roles = {name: _roles(query, name) for name in fixed}
    sides = tuple(_ordered_anchors(part) for part in clauses[1:]) if len(clauses) == 3 else ()
    second_side = sides[1] if sides else ()
    pairs: set[tuple[str, str]] = set()
    for link in links:
        source, target = link.caller, link.target
        if link.kind != kind:
            continue
        paths = {source.path, target.path}
        if not all(paths & choices for choices in candidates.values()):
            continue
        for named, other in ((source, target), (target, source)):
            for name in fixed:
                if not _matches(named, name) or not _supports(other, *clues[name]):
                    continue
                forward, backward = roles[name]
                if (forward and named is target) or (backward and named is source):
                    continue
                if len({d.path for d in owners.get(other.name, ())}) != 1:
                    return ()
                # Reverse edges between the same files confirm the same pair.
                pair = (other.path, named.path) if name in second_side else (named.path, other.path)
                if _fits_sides(pair, sides, candidates):
                    pairs.add(pair)
    return next(iter(pairs)) if len(pairs) == 1 else ()
