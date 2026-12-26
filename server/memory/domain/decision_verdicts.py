"""How a person erasure judges a decision, version by version, and rewrites the records of
one it keeps (docs/architecture/speaker-erasure.md, "Decisions version by version"). Pure:
no I/O.

A version (or a proposal) quotes the person when, through a source the erasure
removes the person's words from, one of its quotes is a turn of theirs in the map of the
revision its edge cites, a quote names one of their labels as its speaker, the source's
speaker keys hold one of the person's keys, or any of its texts holds a run of the
person's words (`speaker_match.quoted_runs`). It names them when its owner or decision
maker holds one of the person's keys, or, not quoting, a text or a quoted name names them
(`speaker_match.names_person`). A decision whose current version quotes the person is
`quoting`; one named in any version, or by a stored record holding one of their keys, is
`naming`; one only an earlier version or a proposal quotes is `scrub_only`.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import names_person, quoted_runs
from server.knowledge.domain.discussion import normalize_name
from server.memory.domain import decision_versions
from server.memory.domain.decision_people import People
from server.memory.domain.decision_schema import REF_FIELDS, SCRUBBED_FIELDS
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import LineageEdge, MemoryKey, Quote

Judgement = Literal["quoting", "naming", "scrub_only", ""]


@dataclass(frozen=True, slots=True)
class PersonWords:
    """The person's words in the documents of `namespace` one page reads, which the erasure
    removes: address -> their runs of words and their labels, (address, revision) -> their
    turn ids in the map of that revision; and the person's keys."""

    namespace: str
    runs: Mapping[str, Collection[tuple[str, ...]]]
    labels: Mapping[str, frozenset[str]]
    turn_ids: Mapping[tuple[str, int], frozenset[int]]
    person_keys: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Cited:
    """One source a version cites: its address, the revision its quotes were read at (None
    for a proposal's), its speaker keys, and the quotes supporting the version."""

    namespace: str
    source_uri: str
    revision: int | None
    speaker_keys: tuple[str, ...]
    quotes: tuple[Quote, ...]


def _own_quotes(quotes: Sequence[Quote], version_id: str) -> tuple[Quote, ...]:
    """The quotes supporting `version_id`: those tagged it, and those tagged no version."""
    return tuple(q for q in quotes if not q.record_id or q.record_id == version_id)


def version_texts(v: VersionRead) -> list[str]:
    """Every text of a version a run of words or a name may sit in: its record's texts and
    due date as its source words it, which a scrub empties (`SCRUBBED_FIELDS`), the quoted
    names of its owner and decision maker, and the quotes supporting it."""
    people = [r.name for r in (v.people.owner, v.people.decision_maker) if r is not None]
    quotes = [q.text for e in v.edges for q in _own_quotes(e.quotes, v.version_id)]
    texts = [*v.texts.values(), v.people.due_text, *people, *quotes]
    return [t for t in texts if t.strip()]


def quotes(texts: Sequence[str], cited: Sequence[Cited], words: PersonWords) -> bool:
    """Whether a version quotes the person through one of `cited` the erasure removes
    their words from (a source of `words`): a quote is their turn in the map of the
    revision cited or names one of their labels, the source's speaker keys hold one of
    their keys, or a text holds one of their runs of words there. Another of the person's
    items never counts."""
    erased = [c for c in cited if c.namespace == words.namespace and c.source_uri in words.runs]
    for c in erased:
        # A proposal's quotes cite no revision, so no turn of a map.
        turns: frozenset[int] = frozenset()
        if c.revision is not None:
            turns = words.turn_ids.get((c.source_uri, c.revision), frozenset())
        labels = words.labels.get(c.source_uri, frozenset())
        for q in c.quotes:
            if q.turn_id is not None and q.turn_id in turns:
                return True
            if q.speaker and normalize_name(q.speaker) in labels:
                return True
        if words.person_keys.intersection(c.speaker_keys):
            return True
    runs = set().union(*(words.runs[c.source_uri] for c in erased)) if erased else set()
    return bool(quoted_runs(texts, runs))


def links(people: People, person_keys: Collection[str]) -> bool:
    """Whether the owner or the decision maker holds one of the person's keys."""
    return any(
        ref is not None and not set(person_keys).isdisjoint(ref.keys)
        for ref in (people.owner, people.decision_maker)
    )


@dataclass(frozen=True, slots=True)
class Verdict:
    """One version or proposal of a decision, as the erasure judges it."""

    version_id: str
    quotes: bool
    names: bool  # by key, or, not quoting, by a text or a quoted name
    links: bool  # by key
    current: bool = False
    proposal: bool = False
    memory_versions: tuple[int, ...] = ()


def verdict(
    v: VersionRead, *, quoted: bool, person_keys: Collection[str], needles: Needles
) -> Verdict:
    """`v` judged: `quoted` says whether it quotes the person (`quotes`)."""
    linked = links(v.people, person_keys)
    named = linked or (not quoted and names_person(version_texts(v), needles))
    return Verdict(
        v.version_id,
        quotes=quoted,
        names=named,
        links=linked,
        current=v.current,
        proposal=v.proposal,
        memory_versions=v.memory_versions,
    )


def judge(verdicts: Sequence[Verdict], *, held: bool) -> Judgement:
    """A decision's judgement: `quoting` when its current version quotes the person;
    else `naming` when a stored record holds one of their keys (`held`) or any version or
    proposal names them; else `scrub_only` when an earlier version or a proposal quotes
    them; else '' (untouched). Naming is judged before an earlier version's quote, so a
    decision one run keeps is never purged by the next: the scrub and the clear never make
    a version quote or name the person."""
    current = next((v for v in verdicts if v.current), None)
    earlier = [v for v in verdicts if not v.current]
    if current is not None and current.quotes:
        return "quoting"
    if held or any(v.names for v in verdicts):
        return "naming"
    if any(v.quotes for v in earlier):
        return "scrub_only"
    return ""


@dataclass(frozen=True, slots=True)
class Judged:
    """A decision's judgement and what keeping it changes: each earlier version that
    quotes the person (record id -> the memory versions holding its text), each pending
    proposal that quotes or links them, and whether a stored record holds their keys;
    with the ids of every version and proposal that quotes them, and whether it has a
    record version at all (one with none is judged on its row's record by the caller)."""

    judgement: Judgement
    by_field: bool = False  # a stored record or a proposal links the person
    scrub: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    proposals: tuple[str, ...] = ()
    clear: bool = False
    quoted: frozenset[str] = frozenset()
    versioned: bool = True

    def purged(self, include_naming: bool) -> bool:
        """Whether the erasure deletes the decision with every version and copy."""
        return self.judgement == "quoting" or (include_naming and self.judgement == "naming")


@dataclass(frozen=True, slots=True)
class Kept:
    """A kept decision's recorded changes: its earlier versions to scrub (record id -> the
    memory versions holding its text), its proposals to delete, and whether its
    people fields lose the person's keys."""

    key: MemoryKey
    scrub: Mapping[str, Sequence[int]] = field(default_factory=dict)
    proposals: Sequence[str] = ()
    clear: bool = False

    def merged(self, j: Judged) -> Kept:
        """What `j` changes on the decision, added to these changes: a judgement never
        drops one."""
        scrub = dict(self.scrub)
        for rid, versions in j.scrub.items():
            scrub[rid] = tuple(sorted({*scrub.get(rid, ()), *versions}))
        proposals = tuple(sorted({*self.proposals, *j.proposals}))
        return Kept(self.key, scrub, proposals, self.clear or j.clear)

    def written(self, *, purged: bool) -> Kept:
        """What the erasure writes of these changes: all of them, or for a decision it
        purges, whose purge takes its own versions and proposals, the people clear alone."""
        return Kept(self.key, clear=self.clear) if purged else self


def _scrubbed(v: Verdict) -> bool:
    """Whether keeping the decision scrubs `v`: an earlier version quoting the person."""
    return v.quotes and not v.current and not v.proposal


def outcome(verdicts: Sequence[Verdict], *, held: bool) -> Judged:
    """The decision's judgement and what keeping it changes: its earlier quoting versions
    with the memory versions no kept version holds, its quoting or linking proposals, and
    whether its keys are cleared (`held`)."""
    proposals = tuple(v.version_id for v in verdicts if v.proposal and (v.quotes or v.links))
    # A memory version goes to every record stating its text, so a scrubbed version that
    # states the text of one kept as written (the current one, whose memory versions hold
    # the live head, or another earlier one) shares its memory versions: those stay, and
    # the scrub empties the scrubbed record alone.
    kept = {m for v in verdicts if not _scrubbed(v) for m in v.memory_versions}
    return Judged(
        judge(verdicts, held=held),
        by_field=held or any(v.links for v in verdicts if v.proposal),
        scrub={
            v.version_id: tuple(m for m in v.memory_versions if m not in kept)
            for v in verdicts
            if _scrubbed(v)
        },
        proposals=proposals,
        clear=held,
        quoted=frozenset(v.version_id for v in verdicts if v.quotes),
        versioned=bool(verdicts),
    )


def _cited(v: VersionRead, edges: Sequence[LineageEdge], active_id: str | None) -> list[Cited]:
    """The sources `v` cites among `edges` (a proposal: its own source)."""
    if v.proposal:
        return [
            Cited(e.doc_namespace, e.source_uri, None, e.speaker_keys, e.quotes) for e in v.edges
        ]
    return [
        Cited(
            e.doc_namespace,
            e.source_uri,
            e.doc_revision,
            e.speaker_keys,
            _own_quotes(e.quotes, v.version_id),
        )
        for e in edges
        if decision_versions.supports(e, v.version_id, active_id=active_id)
    ]


def quoted_ids(
    versions: Sequence[VersionRead], edges: Sequence[LineageEdge], words: PersonWords
) -> frozenset[str]:
    """The record and proposal ids of `versions` that quote the person through the page's
    `edges` (the key's edges from the documents of `words`)."""
    active = next((v.version_id for v in versions if v.status == "active"), None)
    return frozenset(
        v.version_id for v in versions if quotes(version_texts(v), _cited(v, edges, active), words)
    )


def judged_versions(
    versions: Sequence[VersionRead],
    quoted: Collection[str],
    *,
    held: bool,
    person_keys: Collection[str],
    needles: Needles,
) -> Judged:
    """A decision judged over its `versions` (proposals included), `quoted` naming
    the ids that quote the person on any page."""
    return outcome(
        [
            verdict(v, quoted=v.version_id in quoted, person_keys=person_keys, needles=needles)
            for v in versions
        ],
        held=held,
    )


def kept_record(
    record: Mapping[str, object], *, scrub: bool, person_keys: Collection[str]
) -> dict[str, object]:
    """A kept decision's record rewritten: with `scrub`, its texts emptied and marked
    scrubbed; always, the person's keys out of its owner and decision maker refs. Its
    names, groups, bases, status and said time stay. A ref with a `keys` list, as
    `decision_people.to_record` writes it, loses the person's keys; one of any other shape
    stays as stored, since no reader finds a key in it (`decision_people` reads its name
    alone, the stored people-field match no key)."""
    out = dict(record)
    if scrub:
        out.update({f: "" for f in SCRUBBED_FIELDS if out.get(f)})
        out["scrubbed"] = True
    gone = set(person_keys)
    for name in REF_FIELDS:
        ref = _json_object(out.get(name))
        keys = ref.get("keys") if ref is not None else None
        if ref is None or not isinstance(keys, list):
            continue
        ref["keys"] = [k for k in keys if k not in gone]
        out[name] = json.dumps(ref, separators=(",", ":"), sort_keys=True)
    return out


def _json_object(raw: object) -> dict[str, object] | None:
    """`raw` as a JSON object; None for a value that is no JSON text of an object."""
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
