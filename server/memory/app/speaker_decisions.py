"""The decisions mined from meetings and chats that quote or name one person: what a
person preview lists and a person erasure judges, version by version
(`server.memory.domain.decision_verdicts`; docs/architecture/speaker-erasure.md,
"Decisions version by version"), and what the erasure writes to the decisions it purges
or keeps. A quote is the person's turn in the map of the revision its edge cites (the
head's, or a version below the head a person erasure reads). Decisions copied into other
namespaces are found too: the caller decides which it may list.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from server.core import pg
from server.core.ch import decision_reads
from server.core.ifc import copied_class
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import names_person, quoted_runs
from server.knowledge.domain.discussion import normalize_name
from server.memory.app import curation, decision_purge, decision_versions_read
from server.memory.app import records as record_writes
from server.memory.app.decision_lineage import frozen_by, served
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import key_tags
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import alternatives
from server.memory.domain.decision_verdicts import (
    Cited,
    Judged,
    Kept,
    PersonWords,
    judged_versions,
    kept_record,
    quoted_ids,
    quotes,
    version_texts,
)
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import (
    DISCUSSION_ORIGINS,
    ERASURE_CAUSE,
    EXTRACTOR_AGENT,
    LineageEdge,
    MemoryKey,
)
from server.memory.domain.redaction_lineage import ERASURE_SCRUB_REASON
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    MemoryRow,
    find_history_target,
    insert_versions_over_heads,
    memory_rows_by_identity_keys,
    pg_memory,
    records,
)
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources as store
from server.memory.store.decision_purge import HeldRecord
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import build_memory_version_row, next_version, version_over
from server.settings import settings

_SERVED_EDGES = ("live", "kept")
_EPOCH = datetime(1970, 1, 1)
OUTCOME_CHARS = 200  # not a setting: wire contract of a listed outcome


@dataclass(frozen=True, slots=True)
class FoundDecision:
    key: MemoryKey  # (namespace, agent, user_id, session_id, memory_key)
    memory_id: str
    outcome: str  # the first OUTCOME_CHARS characters
    source_uri: str
    frozen_by: str  # why the row stays when its document leaves, '' when it does not
    quoting: bool  # its current version quotes the person, as far as this page tells
    naming: bool  # its current version does not quote them, and a version names them
    # The row's class when it was copied from outside Loom (`copied_class`), else ''.
    source_class: str = ""
    # The addresses of the judged documents its served edges cite: its own sources there.
    sources: tuple[str, ...] = ()
    # (address, text) of each of its quotes that is the person's turn or names their
    # label, which may hold fewer words than a run: what a record of it keeps of them.
    turn_quotes: tuple[tuple[str, str], ...] = ()
    # The person's runs of words the texts of its versions hold: what a record of it keeps
    # of them beside `turn_quotes`, as no preview may have recorded its sources' runs.
    runs: frozenset[tuple[str, ...]] = frozenset()
    # The record and proposal ids of its versions this page's documents quote the person in.
    quoted: frozenset[str] = frozenset()
    # False for a decision with no record version, judged on its row's record alone.
    versioned: bool = True


def _texts(record: dict[str, object], edges: Sequence[LineageEdge]) -> list[str]:
    """Every text of a decision a run of words may sit in: its record's fields and the
    quotes of its edges."""
    fields = [str(record.get(k) or "") for k in ("scenario", "reasoning", "outcome")]
    fields += alternatives(dict(record)) + [str(record.get("decision_maker") or "")]
    fields += [q.text for e in edges for q in e.quotes]
    return [t for t in fields if t.strip()]


def _turn_quotes(
    edges: Sequence[LineageEdge],
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[tuple[str, int], frozenset[int]],
) -> tuple[tuple[str, str], ...]:
    """(address, text) of each quote that is the person's turn in the map of the revision
    its edge cites, or names their label."""
    found: set[tuple[str, str]] = set()
    for e in edges:
        turns = person_turn_ids.get((e.source_uri, e.doc_revision), frozenset())
        labels = person_labels.get(e.source_uri, frozenset())
        found.update(
            (e.source_uri, q.text)
            for q in e.quotes
            if (q.turn_id is not None and q.turn_id in turns)
            or (q.speaker and normalize_name(q.speaker) in labels)
        )
    return tuple(sorted(found))


def by_namespace(keys: Iterable[MemoryKey]) -> dict[str, list[MemoryKey]]:
    """`keys` by their namespace, each namespace's in the order given."""
    out: dict[str, list[MemoryKey]] = defaultdict(list)
    for k in keys:
        out[k[0]].append(k)
    return dict(out)


async def _rows(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, MemoryRow]:
    found = await memory_rows_by_identity_keys([(org, *k) for k in keys])
    return {k6[1:]: row for k6, row in found.items() if served(row)}


async def _by_namespace(
    org: str, keys: Iterable[MemoryKey]
) -> AsyncIterator[tuple[str, list[MemoryKey], dict[MemoryKey, dict[str, object]]]]:
    """Per namespace of `keys`, in order: its keys, sorted, and key -> the parsed active
    record of each that has one. One record read a namespace."""
    for ns, found in sorted(by_namespace(keys).items()):
        active = await records.active_decision_records(org, ns, sorted({k[4] for k in found}))
        record_of = {
            (ns, *r.identity, r.memory_key): parse_record_json(r.record_json) for r in active
        }
        yield ns, sorted(found), record_of


async def find_decisions(
    org: str,
    doc_namespace: str,
    runs: Mapping[str, set[tuple[str, ...]]],
    *,
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[tuple[str, int], frozenset[int]],
    needles: Needles,
    person_keys: Collection[str] = (),
    edges: Sequence[LineageEdge] | None = None,
) -> list[FoundDecision]:
    """The served decisions mined from the documents of `runs` (address -> the person's
    runs of words in it) that this page finds quoting the person in a version or a
    proposal, or that name them in one, each with the ids quoting here (`quoted`): a caller
    judges a decision once over every page's ids (`judge_keys`). `person_turn_ids`:
    (address, revision) -> the person's turns in the map of that revision. `edges`: what
    `served_edges` answered for documents that include those of `runs`, when the caller
    read them already. One edge read unless given, one row read, then per namespace of the
    decisions one version read and one author read."""
    if edges is None:
        edges = await served_edges(org, doc_namespace, list(runs))
    words = PersonWords(doc_namespace, runs, person_labels, person_turn_ids, frozenset(person_keys))
    by_key: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in edges:
        if e.source_uri in runs:
            by_key[e.key].append(e)
    if not by_key:
        return []
    rows = await _rows(org, by_key)
    found: list[FoundDecision] = []
    for ns, keys in sorted(by_namespace(rows).items()):
        read = await decision_versions_read.versions(
            org, ns, sorted({k[4] for k in keys}), with_proposals=True
        )
        authors = await store.content_authors(
            org, ns, [(rows[k].memory_key, row_content_sha256(rows[k])) for k in keys]
        )
        for k in sorted(keys):
            found.extend(
                _judged(k, rows[k], by_key[k], authors.get(k[4]), read.get(k, []), words, needles)
            )
    return found


def _judged(
    key: MemoryKey,
    row: MemoryRow,
    edges: Sequence[LineageEdge],
    author: str | None,
    versions: Sequence[VersionRead],
    words: PersonWords,
    needles: Needles,
) -> list[FoundDecision]:
    current = next((v for v in versions if v.current), None)
    if versions:
        texts = [t for v in versions for t in version_texts(v)]
        quoted = quoted_ids(versions, edges, words)
        judgement = judged_versions(
            versions, quoted, held=False, person_keys=words.person_keys, needles=needles
        ).judgement
    else:
        # No record version (its writer holds no active record): every edge, as one version.
        texts = _texts({}, edges)
        cited = [
            Cited(e.doc_namespace, e.source_uri, e.doc_revision, e.speaker_keys, e.quotes)
            for e in edges
        ]
        quoted = frozenset()
        hit = quotes(texts, cited, words)
        judgement = "quoting" if hit else "naming" if names_person(texts, needles) else ""
    if not judgement:
        return []
    edge = next((e for e in edges if e.state == "kept"), edges[0])
    outcome_text = (current.texts.get("outcome") if current else "") or _value_text(row)
    person_runs = set().union(*(words.runs.get(e.source_uri, ()) for e in edges))
    return [
        FoundDecision(
            key=key,
            memory_id=row.memory_id,
            outcome=outcome_text[:OUTCOME_CHARS],
            source_uri=edge.source_uri,
            frozen_by=frozen_by(row, edge, content_author=author),
            quoting=judgement == "quoting",
            naming=judgement == "naming",
            source_class=copied_class(row.source_class),
            sources=tuple(sorted({e.source_uri for e in edges})),
            turn_quotes=_turn_quotes(edges, words.labels, words.turn_ids),
            runs=quoted_runs(texts, person_runs),
            quoted=quoted,
            versioned=bool(versions),
        )
    ]


async def texts_of(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, list[str]]:
    """key -> every text of each served decision of `keys` a run of words may sit in (its
    record's fields and the quotes of its served edges), as `find_decisions` judges one
    with no record version; a key no served row holds is in no answer. One row read, one
    edge read, then per namespace one record read."""
    rows = await _rows(org, keys)
    if not rows:
        return {}
    edges = await store.edges_of_decisions(org, sorted(rows))
    out: dict[MemoryKey, list[str]] = {}
    async for _ns, found, record_of in _by_namespace(org, rows):
        for k in found:
            serving = [e for e in edges.get(k, ()) if e.state in _SERVED_EDGES]
            out[k] = _texts(record_of.get(k, {}), serving)
    return out


async def every_text_of(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, list[str]]:
    """key -> every text of each served decision of `keys` a run of words may sit in, over
    every version and proposal it holds (`version_texts`), as a person erasure judges it;
    one with no record version as `texts_of` answers it. One row read, then per
    namespace one version read, and `texts_of` for those with none."""
    rows = await _rows(org, keys)
    out: dict[MemoryKey, list[str]] = {}
    whole: list[MemoryKey] = []
    for ns, found in sorted(by_namespace(rows).items()):
        read = await decision_versions_read.versions(
            org, ns, sorted({k[4] for k in found}), with_proposals=True
        )
        for k in found:
            if versions := read.get(k):
                out[k] = [t for v in versions for t in version_texts(v)]
            else:
                whole.append(k)
    return out | (await texts_of(org, whole) if whole else {})


async def citing_counts(
    org: str, doc_namespace: str, uris: Sequence[str], *, excluding: Collection[str]
) -> dict[str, int]:
    """address -> the served edges citing it whose decision is not in `excluding` (memory
    ids): the other decisions a retitle marks "source changed". One edge read."""
    if not uris:
        return {}
    counts: dict[str, int] = defaultdict(int)
    for e in await store.edges_of_documents(org, doc_namespace, sorted(set(uris))):
        if e.state in _SERVED_EDGES and e.memory_id not in excluding:
            counts[e.source_uri] += 1
    return dict(counts)


async def served_edges(org: str, doc_namespace: str, uris: Sequence[str]) -> list[LineageEdge]:
    """The served edges citing `uris` of `doc_namespace`. One edge read."""
    if not uris:
        return []
    edges = await store.edges_of_documents(org, doc_namespace, sorted(set(uris)))
    return [e for e in edges if e.state in _SERVED_EDGES]


def cited_revisions(edges: Sequence[LineageEdge]) -> dict[str, set[int]]:
    """address -> the revisions of it `edges` name, a revision not known (0) left out: the
    maps a speaker erasure judges the decisions mined from a version below a head by."""
    out: dict[str, set[int]] = defaultdict(set)
    for e in edges:
        if e.doc_revision > 0:
            out[e.source_uri].add(e.doc_revision)
    return dict(out)


async def cited_documents(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, str]:
    """key -> the address of the meeting or thread each decision cites in its own
    namespace, read from its edges in any state (a removed document's edge still names
    it), a served edge first, then the newest; a decision citing none is in no answer."""
    out: dict[MemoryKey, str] = {}
    for key, edges in (await store.edges_of_decisions(org, keys)).items():
        own = [e for e in edges if e.doc_namespace == key[0] and e.origin in DISCUSSION_ORIGINS]
        if own:
            best = max(own, key=lambda e: (e.state in _SERVED_EDGES, e.changed_at or _EPOCH))
            out[key] = best.source_uri
    return out


async def served_outcomes(
    org: str, keys: Collection[MemoryKey]
) -> dict[MemoryKey, tuple[str, str, str]]:
    """key -> (memory id, the outcome a listing shows, its `copied_class`) of each served
    decision of `keys`."""
    return {
        k: (row.memory_id, _value_text(row)[:OUTCOME_CHARS], copied_class(row.source_class))
        for k, row in (await _rows(org, keys)).items()
    }


async def served_keys(org: str, keys: Collection[MemoryKey]) -> set[MemoryKey]:
    """The decisions of `keys` a read serves a row of: those a preview can list
    (`served_outcomes`). One row read, a decision statement: a row it misses keeps its
    decision."""
    with decision_reads():
        return set(await _rows(org, keys))


def _value_text(row: MemoryRow) -> str:
    value = row.value
    if isinstance(value, dict):
        return str(value.get("outcome") or "")
    return value if isinstance(value, str) else ""


__all__ = [
    "OUTCOME_CHARS",
    "FoundDecision",
    "cited_documents",
    "cited_revisions",
    "citing_counts",
    "every_text_of",
    "find_decisions",
    "served_edges",
    "texts_of",
]


# ---- What a speaker erasure does to the decisions it found ----

PURGE_BATCH = 500  # not a setting: keys one purge_decisions call takes
# How long one purge waits on its own mutations before it answers the keys left. A key
# with history or entity rows takes two or three purge calls: the history and entity
# mutations are sent unwaited, and the history only once the entity rows are gone.
PURGE_SETTLE_S: Final = 30.0  # not a setting: the caller's next call purges the rest
PURGE_POLL_S: Final = 0.5  # not a setting: the wait between two reads of the mutations


async def purge(org: str, keys: Sequence[MemoryKey], *, erasure_id: str) -> list[MemoryKey]:
    """Every version and copy of these decisions, frozen ones included, in batches; the
    vectors are rebuilt at the next hourly audit. `purge_decisions` takes its own fence,
    so the caller holds none. Keys a call leaves unconfirmed (a mutation still running, a
    busy fence, a content send that may land) are purged again once the decision tables
    run no mutation, for up to `PURGE_SETTLE_S`. Idempotent. Answers the keys still
    unconfirmed: their heads are gone, so no read finds them again, and the caller keeps
    them for its next call."""
    left = sorted(set(keys))
    deadline = time.monotonic() + PURGE_SETTLE_S
    while left:
        done = 0
        for i in range(0, len(left), PURGE_BATCH):
            done += await decision_purge.purge_decisions(
                org,
                left[i : i + PURGE_BATCH],
                cause="erasure",
                pass_id=erasure_id,
                vectors="now",
                saga=erasure_id,
            )
        if done >= len(left):
            return []
        left = await _unconfirmed(org, left)
        if not left or not await _settled(deadline):
            break
    return left


async def _unconfirmed(org: str, keys: Sequence[MemoryKey]) -> list[MemoryKey]:
    """The keys with an edge left: a confirmed erasure purge deletes every edge of its key."""
    edges = await store.edges_of_decisions(org, keys)
    return sorted(k for k, found in edges.items() if any(e.state != "deleted" for e in found))


async def _settled(deadline: float) -> bool:
    """Wait until no decision table runs a mutation, a poll at a time; False once
    `deadline` passes first."""
    while (wait := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(PURGE_POLL_S, wait))
        if not await purge_store.unfinished_mutations():
            return True
    return False


async def residue(org: str, keys: Sequence[MemoryKey]) -> dict[str, int]:
    """What the recorded decision keys still hold, by census key: rows of `loom.memory`
    (every version), `loom.memory_versions` and `loom.decision_reviews`
    (`decisions:<table>`), edges not yet written deleted (`decisions:loom.decision_sources`)
    and, under the Postgres authority, its heads and revisions
    (`decisions:pg:memory_current`, `decisions:pg:memory_journal`). A key with nothing left
    counts nothing."""
    wanted = sorted(set(keys))
    by_ns: dict[str, list[str]] = defaultdict(list)
    for k in wanted:
        by_ns[k[0]].append(k[4])
    out: dict[str, int] = defaultdict(int)
    for ns, names in sorted(by_ns.items()):
        for start in range(0, len(names), PURGE_BATCH):
            for table, n in (
                await purge_store.rows_left(org, ns, names[start : start + PURGE_BATCH])
            ).items():
                out[f"decisions:{table}"] += n
    edges = await store.edges_of_decisions(org, wanted)
    out["decisions:loom.decision_sources"] += sum(
        1 for found in edges.values() for e in found if e.state in _SERVED_EDGES
    )
    if pg.enabled():
        for start in range(0, len(wanted), PURGE_BATCH):
            identities = [(org, *k) for k in wanted[start : start + PURGE_BATCH]]
            for table, n in (await pg_memory.key_rows_left(identities)).items():
                out[f"decisions:pg:{table}"] += n
    return {t: n for t, n in out.items() if n}


async def read_back(org: str, doc_namespace: str, uris: Sequence[str]) -> list[MemoryKey]:
    """The decisions read back from the change descriptions `uris` cite (`pr_citation`) in
    `doc_namespace`, in any namespace, while an edge serves them: a person erasure purges
    those of the changes the person authored."""
    if not uris:
        return []
    edges = await store.edges_of_documents(org, doc_namespace, uris)
    return sorted({e.key for e in edges if e.state in _SERVED_EDGES})


async def edge_clock() -> datetime:
    """The clock an edge's `changed_at` is stamped on (the store's), for a `since` that
    `late_edges` compares with it."""
    return await store.clock()


async def late_edges(
    org: str, doc_namespace: str, revisions: Mapping[str, int], since: datetime
) -> list[MemoryKey]:
    """The decisions mined, after `since`, from a document of `revisions` (address -> the
    revision the erasure rewrote) at or below that revision: an extraction that read the
    text before the rewrite. Whatever they quote, they go."""
    if not revisions:
        return []
    out: set[MemoryKey] = set()
    for e in await store.edges_of_documents(org, doc_namespace, sorted(revisions)):
        if e.state not in _SERVED_EDGES or e.changed_at is None:
            continue
        if e.doc_revision <= revisions[e.source_uri] and e.changed_at > since:
            out.add(e.key)
    return sorted(out)


# ---- What a person erasure does to the decisions it keeps ----

RECORD_PAGE: Final = 500  # not a setting: records one read of a kept decision holds
HOLDING_PAGE: Final = 500  # not a setting: decision keys one people-field page holds
JUDGE_PAGE: Final = 500  # not a setting: decisions whose versions one judging read holds
_FIRST_RECORD: Final = "00000000-0000-0000-0000-000000000000"


def purgeable(key: MemoryKey) -> bool:
    """Whether a decision is the extractor's, the one writer whose decisions an erasure
    purges with every version and copy; another writer's is kept and changed."""
    return key[1:4] == (EXTRACTOR_AGENT, "-", "-")


async def holding_pages(
    org: str, namespace: str, person_keys: Collection[str], *, limit: int
) -> AsyncIterator[list[MemoryKey]]:
    """The decisions of `namespace`, one per key and writer with a stored record, of any
    status or version, holding one of `person_keys` as its owner or decision maker, a page
    of `limit` at a time in (key, writer) order: no count of them stops the read."""
    after: MemoryKey | None = None
    while True:
        # Decision statements: a short page keeps the person's keys on a kept decision.
        with decision_reads():
            page = await purge_store.keys_holding(
                org, namespace, sorted(person_keys), after=after, limit=limit
            )
        if not page:
            return
        yield page
        if len(page) < limit:
            return
        after = page[-1]


async def decision_namespaces(org: str) -> list[str]:
    """The namespaces of `org` holding a decision record, but the mirrors and code stores.
    A decision statement: a namespace left out keeps the person's keys on its decisions."""
    with decision_reads():
        return await records.decision_namespaces(org)


# Which (key, record or proposal id) pairs of the versions read quote the person.
QuotedOf = Callable[
    [Mapping[MemoryKey, Sequence[VersionRead]]], Awaitable[Collection[tuple[MemoryKey, str]]]
]


def quoted_in(quoted: Mapping[MemoryKey, Collection[str]]) -> QuotedOf:
    """A `QuotedOf` answering from the ids each decision's pages found quoting."""

    async def quoted_of(
        read: Mapping[MemoryKey, Sequence[VersionRead]],
    ) -> set[tuple[MemoryKey, str]]:
        return {
            (k, v.version_id)
            for k, versions in read.items()
            for v in versions
            if v.version_id in quoted.get(k, ())
        }

    return quoted_of


async def judge_keys(
    org: str,
    keys: Collection[MemoryKey],
    quoted_of: QuotedOf,
    *,
    person_keys: Collection[str],
    needles: Needles,
) -> dict[MemoryKey, Judged]:
    """Each decision of `keys`, of any namespace, judged over every version and
    proposal it holds and over its stored records (`held`); `quoted_of` answers which of
    the versions read quote the person. JUDGE_PAGE keys of a namespace at a time, each
    page one version read and one people read, of which only the judgements are kept."""
    out: dict[MemoryKey, Judged] = {}
    for namespace, of in sorted(by_namespace(set(keys)).items()):
        ordered = sorted(of)
        for start in range(0, len(ordered), JUDGE_PAGE):
            page = ordered[start : start + JUDGE_PAGE]
            out |= await _judged_page(org, namespace, page, quoted_of, person_keys, needles)
    return out


async def _judged_page(
    org: str,
    namespace: str,
    page: Sequence[MemoryKey],
    quoted_of: QuotedOf,
    person_keys: Collection[str],
    needles: Needles,
) -> dict[MemoryKey, Judged]:
    names = sorted({k[4] for k in page})
    with decision_reads():
        read = await decision_versions_read.versions(org, namespace, names, with_proposals=True)
        held = await purge_store.holding_of(org, namespace, sorted(person_keys), names)
    # Each writer's decision on its own versions: another writer's at the key are not its.
    versions = {k: read.get(k, []) for k in page}
    by_key: dict[MemoryKey, set[str]] = defaultdict(set)
    for k, version_id in await quoted_of(versions):
        by_key[k].add(version_id)
    return {
        k: judged_versions(
            versions[k], by_key[k], held=k in held, person_keys=person_keys, needles=needles
        )
        for k in page
    }


async def restamp_kept(
    org: str, key: MemoryKey, scrubbed: Collection[str], *, person_keys: Collection[str]
) -> int:
    """A kept decision's records rewritten in place, each once, built from storage: each
    record of `key` in `scrubbed` of which a scrub left a row the census counts (its texts
    emptied, marked scrubbed), or one stored row of which holds one of the person's keys,
    those keys removed from its refs.
    The key's in-place rewrite (`records.restamp_records`) in its erasure form, which also
    deletes each record's lower versions and field rows, all of which may hold the texts
    or the keys: one call for the scrubbed records, which deletes every conflict row naming
    them, as a redaction of their text does, and one for the records whose keys alone go,
    which deletes only their owner and decision maker conflict rows whose side of theirs
    holds one of the keys, the only ones that hold what the rewrite removes: an open
    conflict that never held the person stays. Each change carries the version read, and
    keeps its stored status and validity. Answers the records left (moved since the
    read): the caller runs it again."""
    if not scrubbed and not person_keys:
        return 0
    ns, memory_key = key[0], key[4]
    changes: dict[str, record_writes.RecordChange] = {}
    after = _FIRST_RECORD
    while True:
        # Decision statements: a short page leaves a quote or a person key in place.
        with decision_reads():
            page: list[HeldRecord] = await purge_store.records_holding(
                org, ns, memory_key, sorted(person_keys), scrubbed, after=after, limit=RECORD_PAGE
            )
        for r in page:
            changes[r.record_id] = record_writes.RecordChange(
                kept_record(
                    parse_record_json(r.record_json),
                    scrub=r.record_id in scrubbed,
                    person_keys=person_keys,
                ),
                read_version=r.version,
            )
        if len(page) < RECORD_PAGE:
            break
        after = page[-1].record_id
    scrubs = {rid: c for rid, c in changes.items() if rid in scrubbed}
    clears = {rid: c for rid, c in changes.items() if rid not in scrubbed}
    landed = 0
    if scrubs:
        landed += await record_writes.restamp_records(
            org, ns, SCHEMA_NAME, memory_key, scrubs, scrub=True
        )
    if clears:
        landed += await record_writes.restamp_records(
            org, ns, SCHEMA_NAME, memory_key, clears, scrub=True, conflict_keys=person_keys
        )
    return len(changes) - landed


async def scrub_versions(
    org: str, key: MemoryKey, scrub: Mapping[str, Sequence[int]], *, redacted_by: str
) -> int:
    """Each scrubbed version's other places: its quotes, and the speaker of an edge that
    supports no other version, emptied on the key's edges under the erasure cause, which
    no later extraction replaces; and each memory version holding its text redacted as
    `memory.redact` leaves a version, the typed records `restamp_kept` scrubbed kept.
    A judgement leaves the memory versions any version it keeps as written holds, the
    current one's, which hold the live head, among them. Idempotent. Answers what it left,
    which the caller runs it again for: the edges the stamp left (one rewritten since its
    read), and a memory version `memory.redact` refuses as the row's live head, which
    only a head written since the judgement's read can be."""
    if not scrub:
        return 0
    # Decision statements: which record is active decides which quotes the stamp empties.
    with decision_reads():
        active = await records.active_decision_records(org, key[0], [key[4]])
    active_id = next((r.record_id for r in active if r.identity == key[1:4]), None)
    ids = sorted(scrub)
    await store.stamp_versions(org, key, ids, active_id=active_id, cause=ERASURE_CAUSE)
    with decision_reads():
        left = await store.unstamped(org, key, ids, active_id=active_id)
        targets = sorted({(key, v) for versions in scrub.values() for v in versions})
        memory_ids = await purge_store.version_ids(org, targets)
    for (_key, version), memory_id in sorted(memory_ids.items()):
        # A decision statement: a version it reads as absent or redacted is left as it is.
        with decision_reads():
            target = await find_history_target(org, memory_id, version)
        if target is None or target.redacted_at is not None:
            continue
        out = await curation.redact_version(
            org,
            target,
            version,
            memory_id=memory_id,
            reason=ERASURE_SCRUB_REASON,
            redacted_by=redacted_by,
            gated=False,
            stated_only=True,
        )
        if out.refused_head:
            left += 1
    return left


async def delete_proposals(org: str, key: MemoryKey, proposal_ids: Sequence[str]) -> int:
    """A kept decision's proposals that quote or link the person, deleted once the quotes
    of the edges supporting them are emptied under the erasure cause, as `scrub_versions`
    empties a scrubbed version's: a mined change stored as a proposal leaves its source's
    edge naming it. Answers the edges the stamp left (one rewritten since its read), with
    no proposal deleted, which the caller runs it again for."""
    if not proposal_ids:
        return 0
    await store.stamp_versions(org, key, proposal_ids, active_id=None, cause=ERASURE_CAUSE)
    with decision_reads():
        left = await store.unstamped(org, key, proposal_ids, active_id=None)
    if left:
        return left
    await purge_store.delete_proposals(org, key, proposal_ids)
    return 0


async def clear_people(org: str, key: MemoryKey, person_keys: Collection[str]) -> int:
    """The person's people tags out of every live row of the decision's key: one memory
    version over each head with the head's content and said time, so no decision version
    is added. Under the Postgres authority a head written since its read answers a
    contention, and the heads are read and written again. Answers the rows written."""
    tags = set(key_tags(sorted(set(person_keys))))
    # A decision statement: a row it misses keeps the person's tags.
    with decision_reads():
        idents = await purge_store.tagged_heads(org, key[0], [key[4]], sorted(person_keys))
    if not idents:
        return 0
    version = next_version()
    for _ in range(settings.pg_admission_rounds):
        # A decision statement too: a head it misses keeps the person's tags.
        with decision_reads():
            heads = await memory_rows_by_identity_keys(idents, sequential=True)
        rows, read = [], []
        for ident in idents:
            head = heads.get(ident)
            if head is None or tags.isdisjoint(head.tags or ()):
                continue
            kept = [t for t in head.tags or () if t not in tags]
            rows.append(
                build_memory_version_row(head, version=version_over(head, version), tags=kept)
            )
            read.append(head)
        try:
            await insert_versions_over_heads(rows, read)
            return len(rows)
        except AdmissionContendedError:
            continue
    raise AdmissionContendedError("a kept decision's heads kept changing")


async def kept_residue(
    org: str, namespace: str, kept: Sequence[Kept], *, person_keys: Collection[str]
) -> dict[str, int]:
    """What the kept decisions of `namespace` still hold, by census key, PURGE_BATCH of
    them a statement: their scrubbed versions' texts and deleted proposals
    (`decision_scrub:<table>`) and, for those whose people fields were cleared, the rows
    still holding one of the person's keys (`decision_people:<table>`); under the Postgres
    authority, the scrubbed memory versions' revisions there (`decision_scrub:pg:<table>`)
    and the live heads still holding a people tag of theirs
    (`decision_people:pg:memory_current`). A table with none is absent."""
    pkeys = sorted(set(person_keys))
    out: dict[str, int] = defaultdict(int)
    for start in range(0, len(kept), PURGE_BATCH):
        page = kept[start : start + PURGE_BATCH]
        held = sorted({(k.key, v) for k in page for versions in k.scrub.values() for v in versions})
        left = await purge_store.scrub_left(
            org,
            namespace,
            sorted({k.key[4] for k in page if k.scrub}),
            sorted({rid for k in page for rid in k.scrub}),
            held,
            sorted({(k.key, p) for k in page for p in k.proposals}),
        )
        cleared = sorted({k.key[4] for k in page if k.clear})
        for table, n in left.items():
            out[f"decision_scrub:{table}"] += n
        for table, n in (await purge_store.people_left(org, namespace, cleared, pkeys)).items():
            out[f"decision_people:{table}"] += n
        if not pg.enabled():
            continue
        ids = await purge_store.version_ids(org, held)
        revisions = [((org, *k), mid, v) for (k, v), mid in sorted(ids.items())]
        for table, n in (await pg_memory.text_left((), revisions)).items():
            out[f"decision_scrub:pg:{table}"] += n
        if cleared and pkeys:
            out["decision_people:pg:memory_current"] += await pg_memory.tagged_left(
                org, namespace, cleared, key_tags(pkeys)
            )
    return {t: n for t, n in out.items() if n}
