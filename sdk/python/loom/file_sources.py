"""Supplement a declaration catalog with word positions from the caller's checkout."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import pairwise
from math import log
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from loom.file_selection import (
    _DEFINITION_REQUEST,
    _EXCLUSION,
    _QUESTION_START,
    _checked_files,
    _ordered_anchors,
    _root,
    repository_path,
)
from loom.file_topics import Topic
from loom.pointers import (
    _DEFINITION_SOURCE,
    _LANE_SOURCE,
    DOC_WORDS,
    TEST_WORDS,
    implementation_path,
)

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_FILE_BYTES = 256 * 1024
_TOTAL_BYTES = 4 * 1024 * 1024
_FILE_TERMS = 65_536
_TOTAL_TERMS = 524_288
_VOCABULARY = 65_536
_WINDOW = 48
_LEAD = 4 / 3
_MAX_PARTS = 4  # Each part can require a pass over the matching positions.
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
_IDENTIFIER = re.compile(r"\w+")
_SPELLED = re.compile(r"_|[a-z0-9][A-Z]|[A-Z][A-Z][a-z]|[a-zA-Z][0-9]|^[A-Z]+$")
_COMMON = frozenset(
    """about above after again all already am an any are as at back be because been before
    being below but by can could did do does doing down during each else even ever every
    file find first for from function get gets getting go had has have having he her here
    him his how if in into is it its itself just last like locate make makes may me method
    might module more most must my no now of off on once one only other our out over own
    same say see she should so some such than that the their them then there these they
    this those through to too under until up use used using very want was we were what
    when where which while who why will with within would you your implementation code
    place and or methods functions modules both between""".split()
)
_SKIP = (
    TEST_WORDS
    | DOC_WORDS
    | frozenset(
        """across also although barring between call called caller callers calls dependencies
        despite examples except excepting exclude excluding files follow handoff implementations
        instead lest locations modules neither never no nor not otherwise paths separate specs
        then unless versus whether without""".split()
    )
)
_REQUEST = re.compile(r"\b(?:find|how|identify|locate|show|what|where|which|who|why)\b", re.I)
_AUXILIARY = r"\b(?:can|could|did|do|does|may|might|must|should|will|would)"
_SUBJECT = re.compile(rf"{_AUXILIARY}\s+(?:(?:an?|the)\s+)?(\w+)", re.I)
_RECORD_SUBJECT = re.compile(rf"({_AUXILIARY})\s+(?:an?|the)(?=\s+\w+\s+record\b)", re.I)
_PRONOUN = re.compile(rf"(?i:{_AUXILIARY})\s+I(?=\s+[a-z])")
_ARTICLE = re.compile(r"^A(?=\s+(?!(?:is|was|has)\b)[a-z])")
# A noun can name a target anywhere in a request. A matching reference is not a declaration.
_DECLARATION_NOUN = re.compile(
    r"\b(?:class(?:es)?|propert(?:y|ies)|alias(?:es)?"
    rf"|(?:a|an|the)\s+(?:(?!{_AUXILIARY}\b)\w+\s+)*records?"
    r"|records?(?=\s+(?:on|in|for|of|named)\b|[.?]?$)"
    r"|(?:function|func|fn|def|method|procedure|routine|subroutine|helper|callable|callback|handler"
    r"|constructor|destructor|accessor|getter|setter|struct|structure|interface|protocol|enum"
    r"|enumeration|type|typedef|trait|union|fixture|module|namespace|member|attribute|field"
    r"|variable|var|constant|const|macro|symbol|identifier)s?)\b",
    re.I,
)
_DEFINITION = re.compile(
    r"\b(?:defin(?:e[ds]?|ing|itions?)|declar(?:e[ds]?|ing|ations?)|implement(?:s|ed|ing|ations?)?)\b",
    re.I,
)
_DEFINITION_TARGET = re.compile(
    _DEFINITION_REQUEST.format(name=r"[a-z_]\w*") + r"(?=\s+(?:for|in|with|when)\b|[.?]?$)",
    re.I,
)
_SEPARATOR = re.compile(
    r"(?:,\s*)?\b(?:and|or|plus|while|when|whenever|once|until|if|since|because|as\s+soon\s+as"
    r"|assuming|provided|given|in\s+(?:the\s+)?(?:case|event)|on\s+condition|as\s+long\s+as"
    r"|as\s+well\s+as|as|alongside|(?:along|together)\s+with|in\s+addition\s+to|for"
    # "to retry" introduces another action. "to the balance" names its object.
    r"|to(?!\s+(?:a|an|the)\b))\b|,",
    re.I,
)
_TEMPORAL = re.compile(r"\b(?:before|after|during|on|upon)\b", re.I)
_MULTIPLE = re.compile(
    r"(?:^|[.!]\s+|\b(?:please|you)\s+)trace\b"
    r"|\bboth\b.*\band\b"
    r"|\b(?:and|or)\s+(?:the\s+)?(?:code|definition|implementation|trace)\b"
    r"|\b(?:find|locate|identify|show|include|give)\b.*\b(?:and|or)\b",
    re.I,
)


def _digest(term: str) -> bytes:
    # The index outlives the supplied text. Keep neither source words nor the query.
    return sha256(term.encode()).digest()


def _terms(text: str) -> Iterator[bytes]:
    for match in _WORD.finditer(text):
        word = match[0].lower()
        if len(word) < 2 or word in _COMMON:
            continue
        # Match prose such as "entries skipped" to entry and skip in code.
        if len(word) > 4 and word.endswith("ies"):
            root = word[:-3] + "y"
        elif len(word) > 5 and word.endswith(("ed", "ing")):
            root = word[:-2] if word.endswith("ed") else word[:-3]
            if root[-1] == root[-2] and root[-1] in "bdgmnprt":
                root = root[:-1]
        else:
            root = _root(word)
        yield _digest(root)


def _stages(query: str) -> tuple[str, str] | None:
    """Two location requests, or a trace from one operation to another."""
    if (
        len(query) > 256
        # A call or quoted literal can name a target absent from both files.
        # Accept ordinary prose and apostrophes within words.
        or not re.fullmatch(r"(?:[a-zA-Z0-9_ ,.?-]|(?<=[A-Za-z])['’](?=[A-Za-z]))+", query)
        or "?" in query[:-1]
        or _EXCLUSION.search(query)
        or _DEFINITION.search(query)
        or re.search(
            r"\b(?:not|cannot|never|no|neither|nor|unless|instead|except|excluding)\b|n['’]t\b"
            r"|\b(?:and|or)\s+(?:which|why|who|how|what)\b",
            query,
            re.I,
        )
        or (TEST_WORDS | DOC_WORDS).intersection(re.findall("[a-z]+", query.lower()))
    ):
        return None
    locations = list(re.finditer(r"(?<!\.)(?<!::)\bwhere\s+", query, re.I))
    # A preceding sentence may describe the problem. A follow-up asks for
    # another answer even if only the last sentence ends in a question mark.
    steps = query[locations[0].start() :] if locations else query
    if any(_QUESTION_START.match(s.strip()) for s in re.split(r"[.!;]\s+", steps)[1:]):
        return None
    if locations:
        if len(locations) != 2 or not re.search(r"\band\s+$", query[: locations[1].start()], re.I):
            return None
        return query[: locations[1].start()], query[locations[1].end() :]
    trace = re.fullmatch(
        r"(?:please\s+)?(?:trace|follow)\s+(.+?)\s+from\s+(.+?)\s+(?:to|through)\s+(.+)",
        query,
        re.I,
    )
    if trace:
        return trace[1] + " " + trace[2], trace[3]
    return None


def _question(query: str) -> bool:
    """Only a single prose request, with at most one explicit identifier."""
    return (
        re.fullmatch(r"[a-zA-Z0-9_ ,.'-]+\??", query) is not None
        and not _MULTIPLE.search(query)
        # "Does the checkout record" has a verb. "The refund record" names a type.
        and not _DECLARATION_NOUN.search(_RECORD_SUBJECT.sub(r"\1", query))
        and not re.search(r"'\w+'|n't\b|\b(?:test\w*|document\w*|docstring\w*)\b", query, re.I)
        and len(_REQUEST.findall(query)) <= 1
        and _SKIP.isdisjoint(re.findall("[a-z]+", query.lower()))
    )


def _parts(query: str) -> tuple[list[tuple[bytes, ...]], set[bytes]]:
    parts = []
    # "Does the queue store ..." requires the queue, even when only the
    # action and the object occur in this checkout.
    modifiers = {w for subject in _SUBJECT.findall(query) for w in _terms(subject)}
    # The target of a definition request must stand on its own. The verb is
    # verified against declaration metadata, not words in a source passage.
    if _DEFINITION_TARGET.match(query):
        query = _DEFINITION.sub(" ", query)
    for item in _SEPARATOR.split(query):
        head, *tail = _TEMPORAL.split(item)
        parts.append(tuple(_terms(head)))
        for text in tail:
            words = tuple(_terms(text))
            # A single event like "after rollback" qualifies the preceding action.
            # It must occur in the source but need not distinguish the file alone.
            if len(text.split()) == len(words) == 1:
                modifiers.update(words)
                parts[-1] += words
            else:
                parts.append(words)
    return parts, modifiers


def source_paths(modules: tuple[Topic, ...]) -> tuple[str, ...]:
    """Check metadata before the caller supplies any file content."""
    total = 0
    for module in modules:
        size = module.size_bytes
        if (
            size is None
            or not 0 <= size <= _FILE_BYTES
            or not 1 <= module.loc <= size + 1
            or not repository_path(module.path.casefold())
            or not implementation_path(module.path.casefold())
            or not (_DEFINITION_SOURCE.search(module.path) or _LANE_SOURCE.search(module.path))
        ):
            return ()
        total += size
    return tuple(m.path for m in modules) if total <= _TOTAL_BYTES else ()


@dataclass(frozen=True, slots=True, repr=False)
class _Document:
    path: str
    length: int
    positions: Mapping[bytes, tuple[int, ...]]
    names: frozenset[bytes]


def _document(module: Topic, text: str, names: set[str], remaining: int) -> _Document | None:
    if type(text) is not str or len(text) > _FILE_BYTES or "\x00" in text:
        return None
    try:
        if len(text.encode()) != module.size_bytes or text.count("\n") + 1 != module.loc:
            return None
    except UnicodeEncodeError:
        return None
    positions: dict[bytes, list[int]] = defaultdict(list)
    length = 0
    for token in _IDENTIFIER.finditer(text):
        start = length
        for term in _terms(token[0]):
            if length >= remaining or length >= _FILE_TERMS:
                return None
            positions[term].append(length)
            length += 1
        # Keep exact spellings out of the word counts. They can veto a match.
        if start < length and _SPELLED.search(token[0]):
            positions[_digest("@" + token[0])].append(start)
    return _Document(
        module.path,
        length,
        MappingProxyType({key: tuple(indices) for key, indices in positions.items()}),
        frozenset(term for name in names for term in _terms(name) if term in positions),
    )


def source_catalog(
    catalog: FileCatalog, sources: Mapping[str, str], expected_commit: str
) -> SourceCatalog | None:
    if expected_commit != catalog.commit or not isinstance(sources, Mapping):
        return None
    paths = catalog.source_paths
    if not paths or len(sources) != len(paths) or set(sources) != set(paths):
        return None
    # Stem original spellings like source and prose. Topic names are already shortened.
    names: dict[str, set[str]] = defaultdict(set)
    declarations: dict[tuple[bytes, ...], set[str]] = defaultdict(set)
    for name, rows in catalog._owners.items():
        key = tuple(_terms(name))
        for row in rows:
            names[row.path].add(name)
            names[row.path].update(row.qualified.split("::")[1:-1])
            if 1 <= len(key) <= 4:
                declarations[key].add(row.path)
    total = 0
    documents = []
    frequency: Counter[bytes] = Counter()
    for module in catalog._modules:
        doc = _document(module, sources[module.path], names[module.path], _TOTAL_TERMS - total)
        if doc is None:
            return None
        total += doc.length
        frequency.update(doc.positions.keys())
        if len(frequency) > _VOCABULARY:
            return None
        documents.append(doc)
    count = len(documents)
    weights = {w: log((count + 1) / (n + 0.5)) for w, n in frequency.items()}
    unique = frozenset(w for w, n in frequency.items() if n == 1)
    owners = MappingProxyType({k: frozenset(paths) for k, paths in declarations.items()})
    return SourceCatalog(
        catalog, tuple(documents), MappingProxyType(weights), unique, max(1, total / count), owners
    )


def _passage(
    positions: dict[bytes, tuple[int, ...]],
    weights: Mapping[bytes, float],
    adjacent: set[tuple[bytes, bytes]],
    exact: tuple[int, ...],
    span: int,
) -> tuple[float, int, float, bool]:
    """Count each distinct term once per window and each ordered pair once per file."""
    hits = sorted((index, w) for w, indices in positions.items() for index in indices)
    counts: Counter[bytes] = Counter()
    pairs = set()
    left = width = 0
    supported = not span
    current = best = 0.0
    for j, (index, term) in enumerate(hits):
        while index - hits[left][0] >= _WINDOW:
            old = hits[left][1]
            counts[old] -= 1
            if not counts[old]:
                del counts[old]
                current -= weights[old]
            left += 1
        if not counts[term]:
            current += weights[term]
        counts[term] += 1
        if current > best + 1e-9:
            best, width, supported = current, len(counts), not span
        # An explicit name must fit in full within a strongest window.
        if not supported and current >= best - 1e-9:
            stop = bisect_right(exact, index - span + 1)
            supported = stop > 0 and exact[stop - 1] > index - _WINDOW
        if j and hits[j - 1][0] == index - 1 and (pair := (hits[j - 1][1], term)) in adjacent:
            pairs.add(pair)
    phrase = sum(
        (weights[left_word] + weights[right_word]) / 2 for left_word, right_word in sorted(pairs)
    )
    return round(best, 8), width, phrase, supported


@dataclass(frozen=True, slots=True)
class _Match:
    doc: _Document
    document: float
    passage: float
    score: float
    lead: float
    supported: bool


@dataclass(frozen=True, slots=True)
class SourceCatalog:
    """Caller-owned word positions for one FileCatalog. Discard both together."""

    catalog: FileCatalog
    _documents: tuple[_Document, ...] = field(repr=False)
    _weights: Mapping[bytes, float] = field(repr=False)
    _unique: frozenset[bytes] = field(repr=False)
    _average: float = field(repr=False)
    _owners: Mapping[tuple[bytes, ...], frozenset[str]] = field(repr=False)

    def _match(
        self,
        doc: _Document,
        terms: list[bytes],
        adjacent: set[tuple[bytes, bytes]],
        literal: bytes,
        span: int,
    ) -> _Match:
        positions = {term: doc.positions[term] for term in terms if term in doc.positions}
        # BM25 discounts repeated words and normalizes for file length.
        k = 1.2 * (0.35 + 0.65 * doc.length / self._average)
        document = sum(self._weights[w] * 2.2 * len(v) / (len(v) + k) for w, v in positions.items())
        passage, width, phrase, supported = _passage(
            positions, self._weights, adjacent, doc.positions.get(literal, ()), span
        )
        names = sum(self._weights[w] for w in positions if w in doc.names)
        lead = 0.0
        if len(positions) * 2 >= len(terms):
            if len(positions) >= 5 and width >= 3:
                lead = _LEAD
            elif (
                len(positions) >= 3
                and width >= 2
                and phrase
                and not self._unique.isdisjoint(positions)
            ):
                lead = 2
        return _Match(doc, document, passage, document + passage + names + phrase, lead, supported)

    def _supports_part(self, part: tuple[bytes, ...], winner: _Document) -> bool:
        """One well-supported clause must not hide an unrelated or ambiguous request."""
        terms = set(part)
        covered = len(terms & winner.positions.keys())
        if covered < min(2, len(terms)) or covered * 2 < len(terms):
            return False
        adjacent = {(a, b) for a, b in pairwise(part) if a != b}

        def score(doc: _Document) -> float:
            positions = {w: doc.positions[w] for w in terms if w in doc.positions}
            window, _, phrase, _ = _passage(positions, self._weights, adjacent, (), 0)
            return round(window + phrase, 8)

        support = score(winner)
        return all(support > score(doc) for doc in self._documents if doc is not winner)

    def _supports_names(
        self, query: str, terms: list[bytes], anchor: str, winner: _Document
    ) -> bool:
        names = set()
        if anchor:
            # A reference can repeat every word in a missing declaration.
            context = winner.positions.keys() & set(terms)
            if len(context.difference(_terms(anchor))) < 2:
                return False
            names.add(anchor)
        for word in re.finditer(r"\b[A-Z][A-Za-z0-9]*\b", query):
            name = word[0]
            if name in self.catalog._owners:
                names.add(name)
            if not word.start() and name.istitle():
                continue
            if any(term not in winner.positions for term in _terms(name)):
                return False
            if name.lower() not in _COMMON and len(name) > 1:
                names.add(name)
        definition = _DEFINITION.findall(query)
        if definition:
            # A declaration mentioned as context cannot stand in for the requested name.
            target = _DEFINITION_TARGET.match(query)
            if len(definition) != 1 or target is None:
                return False
            names.add(target[1] or target[2])
        for name in names:
            rows = self.catalog._matches(name)
            if (definition and not rows) or any(d.path != winner.path for d in rows):
                return False
        return True

    def _owner(
        self, best: _Match, rivals: list[_Match], parts: list[tuple[bytes, ...]], terms: list[bytes]
    ) -> bool:
        """Separate an implementation from callers with similar source passages."""
        if best.lead != _LEAD or any(best.passage * _LEAD <= r.passage for r in rivals):
            return False
        matches: dict[str, set[tuple[bytes, ...]]] = defaultdict(set)
        unique = False
        for part in parts:
            for i in range(len(part)):
                for n in range(1, min(4, len(part) - i) + 1):
                    key = part[i : i + n]
                    owners = self._owners.get(key, frozenset())
                    if len(owners) == 1 and best.doc.path in owners:
                        unique = True
                    for path in owners:
                        matches[path].add(key)
        if (
            not unique
            or len(matches[best.doc.path]) < 2
            or len(best.doc.names.intersection(terms)) < 3
        ):
            return False

        def score(doc: _Document) -> float:
            whole = {w for key in matches[doc.path] for w in key}
            return sum(
                self._weights[w] * ((w in doc.names) + (w in whole))
                for w in terms
                if w in doc.positions
            )

        support = score(best.doc)
        return all(support > _LEAD * score(r.doc) for r in rivals)

    def _corroborated(self, pair: tuple[_Document, _Document], stages: tuple[str, str]) -> bool:
        """Both operations need support. An unrelated edge cannot establish a handoff."""
        left, right = (set(_terms(stage)) for stage in stages)

        def supports(doc: _Document, part: set[bytes], other: set[bytes]) -> bool:
            hits = part & doc.positions.keys()
            return len(hits) >= 2 and bool(hits - other)

        orders = (pair, pair[::-1])
        if not any(supports(a, left, right) and supports(b, right, left) for a, b in orders):
            return False
        terms = left | right
        if any(doc.names.isdisjoint(terms) for doc in pair):
            return False
        # Without a relevant link, require each file to add a word that
        # cannot be explained by the other file.
        if all((a.positions.keys() & terms) - b.positions.keys() for a, b in orders):
            return True
        paths = {doc.path for doc in pair}
        for link in self.catalog._links:
            if {link.caller.path, link.target.path} != paths:
                continue
            # Include the declaring type but not the file path. A shared
            # word in the module name cannot establish a call.
            caller, target = (
                set(_terms(d.qualified.split("::", 1)[-1])) for d in (link.caller, link.target)
            )
            for x, y in ((caller, target), (target, caller)):
                a, b = x & left, y & right
                if a and b and len(a | b) >= 2:
                    return True
        return False

    def _preview_pair(
        self, query: str, org: str, namespace: str, preview: Mapping[str, Any]
    ) -> tuple[str, ...]:
        """Confirm a live pair without introducing any file outside the preview."""
        catalog = self.catalog
        if org != catalog.org or namespace != catalog.namespace or not (stages := _stages(query)):
            return ()
        files = _checked_files(namespace, preview)
        if len(files) < 2 or preview["as_of"]["commit"] != catalog.commit:
            return ()
        paths = tuple(files)[:2]
        if any(row.get("via") != "both" for row in preview["results"] if row["path"] in paths):
            return ()
        if files.keys() - {doc.path for doc in self._documents}:
            return ()
        words = tuple(_terms(query))
        terms = sorted(set(words))
        adjacent = {(a, b) for a, b in pairwise(words) if a != b}
        ranked = sorted(
            (self._match(doc, terms, adjacent, b"", 0) for doc in self._documents),
            key=lambda m: -m.score,
        )
        if len(ranked) > 2 and round(ranked[1].score, 8) <= round(ranked[2].score, 8):
            return ()
        pair = ranked[0].doc, ranked[1].doc
        if {d.path for d in pair} != set(paths) or not self._corroborated(pair, stages):
            return ()
        anchors = set(_ordered_anchors(query))
        anchors.update(
            name for name in re.findall(r"\b[A-Z]\w*\b", query) if name in catalog._owners
        )
        for name in anchors:
            # A declaration outside the pair can own a named operation.
            owners = catalog._matches(name)
            if ("." in name and not owners) or any(d.path not in paths for d in owners):
                return ()
            for part in name.split("."):
                if _SPELLED.search(part) and all(
                    _digest("@" + part) not in d.positions for d in pair
                ):
                    return ()
        return paths

    def shortlist(self, query: str, *, expected_commit: str) -> tuple[str, ...]:
        """Use the original catalog first, then require agreement on one source path."""
        if type(query) is not str or expected_commit != self.catalog.commit:
            return ()
        query = query.strip()
        paths = self.catalog.shortlist(query, expected_commit=expected_commit)
        if paths or len(query) > 256 or not query.isprintable() or not _question(query):
            return paths
        parts, modifiers = _parts(query)
        terms = sorted({term for part in parts for term in part})
        anchors = set(_ordered_anchors(query))
        # Exempt only the grammatical occurrence. A later "when I is set" still counts.
        prose = _PRONOUN.sub(lambda m: m[0][:-1] + "i", _ARTICLE.sub("a", query))
        anchors.update(word for word in _IDENTIFIER.findall(prose) if _SPELLED.search(word))
        if len(terms) < 3 or not all(parts) or len(parts) > _MAX_PARTS or len(anchors) > 1:
            return ()
        anchor = next(iter(anchors), "")
        literal = _digest("@" + anchor) if anchor else b""
        span = max(1, len(tuple(_terms(anchor)))) if anchor else 0
        adjacent = {(a, b) for part in parts for a, b in pairwise(part) if a != b}
        matches = [self._match(doc, terms, adjacent, literal, span) for doc in self._documents]
        best = max(matches, key=lambda m: m.score)
        rivals = [m for m in matches if m is not best]
        if not best.lead or any(
            best.document <= r.document or best.score <= r.score for r in rivals
        ):
            return ()
        if not best.supported or not modifiers.issubset(best.doc.positions):
            return ()
        # A strong passage cannot explain a term found only in other files.
        if any(w in self._weights and w not in best.doc.positions for w in terms):
            return ()
        if not self._supports_names(prose, terms, anchor, best.doc):
            return ()
        if len(parts) > 1 and any(not self._supports_part(part, best.doc) for part in parts):
            return ()
        if all(
            best.passage >= r.passage and best.score > best.lead * r.score for r in rivals
        ) or self._owner(best, rivals, parts, terms):
            return (best.doc.path,)
        return ()
