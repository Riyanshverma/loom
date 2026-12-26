"""The lineage of mined decisions as the memory plane serves it: the edge the extractor
writes for each decision it records, the frozen rule over a row and its edge, the
document a citation names, and what a removal of documents would do to their decisions
(docs/architecture/decision-lineage.md). Other planes read lineage through here, never
through the store."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, Literal

from fastapi import HTTPException

from server.auth.authz import row_in_scope
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import ValidationError
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_crud import MemoryRestoreInput, MemoryRestoreOutput
from server.memory.app import decision_causes
from server.memory.app.decisions import has_outcome
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    DECIDABLE_STATUSES,
    ERASURE_CAUSE,
    EXTRACTOR_AGENT,
    FLAGS_MAX,
    MARKABLE_STATES,
    MEMORY_RESTORE_WINDOW,
    QUOTES_MAX,
    CheckFlag,
    LineageEdge,
    MemoryKey,
    Quote,
    cut_quote,
    frozen_reason,
    is_pr_address,
    item_time_of,
    item_type_of,
    origin_of,
    own_edges,
    parse_citation,
    pick_cited,
    quote_sha256,
    source_name_of,
)
from server.memory.domain.trust import attests, row_content_sha256
from server.memory.store import MemoryRow, memory_rows_by_identity_keys, records
from server.memory.store import decision_sources as store
from server.observability import audit, degradations
from server.operations.base import Role

log = logging.getLogger(__name__)

# not a setting: a removal preview names at most this many documents (one dialog's page)
REMOVAL_EFFECTS_MAX = 1000
RESTORE_DECISIONS_MAX: Final = 200  # not a setting: a request's bound
RESTORE_CONCURRENCY: Final = 8  # not a setting: memory.restore calls at once
RESTORABLE_IDS_MAX: Final = 50  # not a setting: the ids one deleted document's row names
# The edge states a removal acts on: the others are not served.
_SERVED_EDGES = ("live", "kept")

DocRef = tuple[str, str]  # (doc_namespace, source_uri)


def memory_key_of(row: MemoryRow) -> MemoryKey:
    """The row's decision key: its identity without the org, as an edge names it."""
    return (row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)


def served(row: MemoryRow) -> bool:
    """Not tombstoned, and in a status the cascade judges."""
    return row.tombstoned_at is None and row.status in DECIDABLE_STATUSES


def fresh_edge(
    org: str,
    row: MemoryRow,
    *,
    doc_namespace: str,
    source_uri: str,
    section: str,
    doc_revision: int,
    doc_metadata: Mapping[str, Any],
    quotes: Sequence[Quote],
    check_flags: Sequence[CheckFlag],
    widened: bool = False,
) -> LineageEdge:
    """The `live` edge of an extractor row just written from a document: origin
    (`origin_of`, `widened` once every live server serves the email and issue origins),
    item type and time from `doc_metadata`, the source name from its `_tags` and the
    uploader from its `_user_id` ('' when absent), `judged_version` the row's version, at
    most QUOTES_MAX quotes and FLAGS_MAX flags, each quote cut, and the outcome hash taken
    from the first quote as cut. The caller passes it to `record_mined`."""
    cut = tuple(replace(q, text=cut_quote(q.text)) for q in quotes[:QUOTES_MAX])
    return LineageEdge(
        org=org,
        key=memory_key_of(row),
        doc_namespace=doc_namespace,
        source_uri=source_uri,
        memory_id=row.memory_id,
        section=section,
        doc_revision=doc_revision,
        origin=origin_of(doc_metadata, widened=widened),
        item_type=item_type_of(doc_metadata),
        item_time=item_time_of(doc_metadata),
        quotes=cut,
        outcome_quote_sha256=quote_sha256(cut[0].text) if cut else "",
        check_flags=tuple(check_flags[:FLAGS_MAX]),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        source_name=source_name_of(list(doc_metadata.get("_tags") or ())),
        judged_version=row.version,
        doc_user_id=str(doc_metadata.get("_user_id") or ""),
    )


def differs(stored: LineageEdge, fresh: LineageEdge, *, placed: bool = False) -> bool:
    """A live edge of the row says other than what the extractor just mined; its check
    flags too, so a re-mine gives an edge written before flags were found its flags. With
    `placed` (a placement's edge), the versions it supports and its stance too."""
    said = (
        stored.section,
        stored.doc_revision,
        stored.quotes,
        stored.source_name,
        stored.check_flags,
    ) != (fresh.section, fresh.doc_revision, fresh.quotes, fresh.source_name, fresh.check_flags)
    return said or (
        placed and (stored.record_ids, stored.stance) != (fresh.record_ids, fresh.stance)
    )


def edge_wanted(
    stored: LineageEdge | None, row: MemoryRow, fresh: LineageEdge, *, placed: bool = False
) -> bool:
    """Whether the row's edge at this address is to be written as `fresh`: none is stored
    (None), or the stored one may be replaced and names another row (an earlier
    incarnation's), is retired while the row is served, or is live and says other than
    what was just mined (`differs`, with `placed` for a placement's edge). A refused or
    erasure-marked edge stays, and so does the row's own kept edge (`left_as_stored`)."""
    if stored is None:
        return True
    if left_as_stored(stored, row):
        return False
    if stored.memory_id != row.memory_id or stored.state == "retired":
        return True
    return stored.state == "live" and differs(stored, fresh, placed=placed)


def left_as_stored(stored: LineageEdge, row: MemoryRow) -> bool:
    """Whether a fresh edge of `row` leaves the stored edge at its address as it is: a
    refused or erasure-marked edge (`replaceable`), the row's own kept edge, and its
    retired edge while the row is not served."""
    if not replaceable(stored):
        return True
    if stored.memory_id != row.memory_id:
        return False
    return stored.state == "kept" or (stored.state == "retired" and not served(row))


def stored_at(edges: Sequence[LineageEdge], ref: DocRef) -> LineageEdge | None:
    """The stored edge at a document's address; a deleted edge names no address."""
    return next((e for e in edges if e.address == ref and e.state != "deleted"), None)


def replaceable(stored: LineageEdge) -> bool:
    """Whether a fresh edge may replace the stored one at its address: neither a refused
    edge nor an erasure-marked one, which keeps its stamp."""
    return stored.state != "refused" and stored.cause != ERASURE_CAUSE


async def record_mined(
    org: str,
    mined: Sequence[tuple[MemoryRow, LineageEdge]],
    *,
    form: store.RewriteForm = "plain",
) -> list[LineageEdge]:
    """Write the `live` edge of each row the extractor just wrote from a document, paired
    with its `fresh_edge`: one read of the rows' edges, one insert of the edges where none
    is stored at the address, and one rewrite, read back, per slice of the stored edges
    `edge_wanted` replaces, each over the version read. The `lineage` form (the fresh
    edges carry their said time and speaker, once every live server keeps one record per
    mined decision) rewrites a stored edge's lineage columns too, which it keeps
    otherwise. The `placed` form (a placement's edges, which name the version they
    support) rewrites those and a stored edge's versions and stance, so a document that
    now states a decision otherwise supports its change alone; another form rewrites them
    only on an earlier incarnation's edge, which supports none of the row's versions. An
    edge at another address is never touched. Answers the fresh edges whose rewrite did
    not land: the stored edge moved since the read (an erasure stamp, which stays, or
    another writer's rewrite); a stored edge `edge_wanted` keeps is neither written nor
    answered. Raises what a read or a write raises."""
    if not mined:
        return []
    stored = await store.edges_of_decisions(org, [fresh.key for _row, fresh in mined])
    new: list[LineageEdge] = []
    rewrites: list[tuple[LineageEdge, int]] = []
    for row, fresh in mined:
        at = stored_at(stored.get(fresh.key, ()), fresh.address)
        if at is None:
            new.append(fresh)
        elif edge_wanted(at, row, fresh, placed=form == "placed"):
            rewrites.append((fresh, at.version))
    await store.write_edges(new)
    return await store.rewrite_edges(rewrites, form=form)


def frozen_by(
    row: MemoryRow,
    edge: LineageEdge | None,
    *,
    content_author: str | None,
    outcome_tag: bool = True,
) -> str:
    """Why the row stays when its document leaves (`lineage.frozen_reason`), or ''. An
    edge naming another row is an earlier incarnation's and reads as none. With
    `outcome_tag` False the row's outcome tag is not read, so the later reasons are: for
    a caller that reads the outcome from the decision's record. `content_author` None:
    the author was not found, so every reason but "edited" is judged."""
    kept_by = edge.kept_by if edge is not None and edge.memory_id == row.memory_id else ""
    tags = row.tags if outcome_tag else [t for t in row.tags if t != OUTCOME_KNOWN_TAG]
    return frozen_reason(
        pinned=row.pinned,
        verified_by=row.verified_by,
        verified_sha256=row.verified_sha256,
        current_sha256=row_content_sha256(row),
        tags=tags,
        content_author=content_author,
        edge_kept_by=kept_by,
    )


def decision_frozen_reason(
    row: MemoryRow,
    record: dict[str, Any],
    edge: LineageEdge | None,
    *,
    content_author: str | None,
) -> str:
    """Why a person or a process stands behind the extractor's decision `row` at its
    current version, or '': pinned or attested first; `outcome` when its record `record`
    holds one, read from the record rather than the row's tag, since recording the outcome
    rewrote the row's text and the lineage rule would read its writer as an edit;
    `unknown` when the author of its current content was not read, which leaves the
    decision as it is; else the lineage frozen rule over the row and `edge` (edited,
    restored)."""
    if row.pinned:
        return "pinned"
    if attests(row.verified_by, row.verified_sha256, row_content_sha256(row)):
        return "attested"
    if has_outcome(record):
        return "outcome"
    if content_author is None:
        return "unknown"
    return frozen_by(row, edge, content_author=content_author, outcome_tag=False)


async def cited_heads(
    org: str, rows: Sequence[MemoryRow]
) -> tuple[dict[str, DocRef | None], dict[DocRef, HeadFacts]]:
    """key → the document each row's citation names (None: unparsable), and the head of
    each named document that has one: one head read per cited namespace over every
    candidate a citation may name, so a heading holding a `#` resolves as it is stored."""
    parsed = {row.memory_key: parse_citation(row.source_resource_id) for row in rows}
    wanted: dict[str, set[str]] = defaultdict(set)
    for got in parsed.values():
        if got is not None:
            wanted[got[0]].update(got[1])
    found = {ns: await document_state.head_facts(org, ns, uris) for ns, uris in wanted.items()}
    cited: dict[str, DocRef | None] = {}
    heads: dict[DocRef, HeadFacts] = {}
    for key, got in parsed.items():
        if got is None:
            cited[key] = None
            continue
        ns, candidates = got
        ref = cited[key] = (ns, pick_cited(candidates, found[ns]))
        if ref[1] in found[ns]:
            heads[ref] = found[ns][ref[1]]
    return cited, heads


async def removal_effects(
    org: str, doc_namespace: str, uris: Sequence[str]
) -> dict[str, tuple[int, int]]:
    """uri → (unfrozen, frozen): the served decisions mined from it that its removal would
    retire or delete, and those it would keep as "source gone". A key with another live
    document, an unknown author, an earlier incarnation's edge here, or a namespace the
    caller may not read counts in neither."""
    if len(uris) > REMOVAL_EFFECTS_MAX:
        raise ValueError(f"at most {REMOVAL_EFFECTS_MAX} documents per removal preview")
    counts = dict.fromkeys(uris, (0, 0))
    called = set(uris)
    mined: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in await store.edges_of_documents(org, doc_namespace, list(called)):
        if e.state in _SERVED_EDGES:
            mined[e.key].append(e)
    readable = {
        ns: await row_in_scope(org, ns, Role.VIEWER) for ns in sorted({k[0] for k in mined})
    }
    heads = await _heads(org, [k for k in mined if readable[k[0]]], include_tombstoned=False)
    frozen = await _frozen_alone(org, doc_namespace, called, mined, heads)
    for k, is_frozen in frozen.items():
        for uri in {e.source_uri for e in mined[k]}:
            unfrozen, kept = counts[uri]
            counts[uri] = (unfrozen, kept + 1) if is_frozen else (unfrozen + 1, kept)
    return counts


async def _heads(
    org: str, keys: Collection[MemoryKey], *, include_tombstoned: bool
) -> dict[MemoryKey, MemoryRow]:
    """The extractor's head of each key that has one."""
    found = await memory_rows_by_identity_keys(
        [(org, *k) for k in keys], sequential=True, include_tombstoned=include_tombstoned
    )
    return {k6[1:]: row for k6, row in found.items()}


async def _frozen_alone(
    org: str,
    doc_namespace: str,
    called: set[str],
    mined: Mapping[MemoryKey, Sequence[LineageEdge]],
    heads: Mapping[MemoryKey, MemoryRow],
) -> dict[MemoryKey, bool]:
    """key → whether its row is frozen, for each key of `mined` (its edges to the `called`
    documents) that a removal of those documents decides: a served head whose edges there
    are all its own and that no live document outside the call holds. A key whose author
    was not read is absent."""
    standing = {k: row for k, row in heads.items() if k in mined and served(row)}
    elsewhere = await _live_elsewhere(org, doc_namespace, called, standing)
    by_ns: dict[str, list[MemoryRow]] = defaultdict(list)
    for k, row in standing.items():
        if k not in elsewhere and all(e.memory_id == row.memory_id for e in mined[k]):
            by_ns[k[0]].append(row)
    out: dict[MemoryKey, bool] = {}
    for ns, rows in sorted(by_ns.items()):
        authors = await store.content_authors(
            org, ns, [(r.memory_key, row_content_sha256(r)) for r in rows]
        )
        for row in rows:
            author = authors.get(row.memory_key)
            if author is None:
                continue
            k = memory_key_of(row)
            edge = next((e for e in mined[k] if e.state == "kept"), mined[k][0])
            out[k] = frozen_by(row, edge, content_author=author) != ""
    return out


def _in_call(edge: LineageEdge, doc_namespace: str, called: set[str]) -> bool:
    return edge.doc_namespace == doc_namespace and edge.source_uri in called


async def _live_elsewhere(
    org: str, doc_namespace: str, called: set[str], heads: Mapping[MemoryKey, MemoryRow]
) -> set[MemoryKey]:
    """The keys whose row also cites a live document outside the call, or a merged PR's
    description (`decision_causes.is_pr_description`)."""
    if not heads:
        return set()
    every = await store.edges_of_decisions(org, list(heads))
    other: dict[MemoryKey, list[DocRef]] = {}
    for k, edges in every.items():
        refs = [
            e.address
            for e in own_edges(heads[k].memory_id, edges)
            if e.state != "deleted" and not _in_call(e, doc_namespace, called)
        ]
        if refs:
            other[k] = refs
    cited = {ref for refs in other.values() for ref in refs}
    by_ns: dict[str, set[str]] = defaultdict(set)
    for ns, uri in cited:
        by_ns[ns].add(uri)
    facts: dict[DocRef, HeadFacts] = {}
    for ns, uris in sorted(by_ns.items()):
        found = await document_state.head_facts(org, ns, uris)
        facts.update(((ns, uri), f) for uri, f in found.items())
    # Records only where a PR's description can be: an address of its shape with no row.
    records = await decision_causes.removal_records(
        org, [ref for ref in cited if is_pr_address(ref[1]) and ref not in facts]
    )
    live = {
        ref
        for ref in cited
        if not decision_causes.is_gone(facts, ref)
        or decision_causes.is_pr_description(facts, records, ref)
    }
    return {k for k, refs in other.items() if any(ref in live for ref in refs)}


@dataclass(frozen=True, slots=True)
class CascadeTally:
    """Decisions the cascade retired, deleted or kept after their document was removed."""

    retired: int = 0
    deleted: int = 0
    kept: int = 0


@dataclass(frozen=True, slots=True)
class SourceTally:
    """Decisions with a live edge to a source's documents, by what a removal would do."""

    unfrozen: int = 0
    frozen: int = 0


@dataclass(frozen=True, slots=True)
class RestorableCounts:
    """What a restore of one deleted document brings back: the decisions the cascade
    retired for it (any age), those a restore now restores (`ids`, at most
    RESTORABLE_IDS_MAX), and when the first of those stops being restorable."""

    retired: int = 0
    restorable: int = 0
    until: datetime | None = None
    ids: tuple[str, ...] = ()


def _tally(counts: Mapping[str, int]) -> CascadeTally:
    return CascadeTally(
        retired=counts.get("retired", 0),
        deleted=counts.get("deleted", 0),
        kept=counts.get("kept", 0),
    )


async def cascade_counts(org: str, namespace: str) -> CascadeTally:
    """Extractor decisions of `namespace` retired, deleted or kept, from their edges (one
    per edge)."""
    return _tally(await store.cascade_counts(org, namespace))


async def cascade_by_source(org: str, namespace: str, source_name: str) -> CascadeTally:
    """The same, for edges to that source's documents in `namespace`."""
    return _tally(await store.cascade_counts(org, namespace, source_name=source_name))


async def cascade_by_sources(
    org: str, namespace: str, names: Sequence[str]
) -> dict[str, CascadeTally]:
    """`cascade_by_source` for several sources at once; a name with no edge answers
    CascadeTally()."""
    found = await store.cascade_by_sources(org, namespace, names)
    return {name: _tally(found.get(name, {})) for name in names}


async def source_decisions(org: str, namespace: str, source_name: str) -> SourceTally:
    """Decisions with a live edge to the source's documents (approximate: an edit by a
    person is not read)."""
    unfrozen, frozen = await store.source_decisions(org, namespace, source_name)
    return SourceTally(unfrozen=unfrozen, frozen=frozen)


MARK_PAGE: Final = 10_000  # not a setting: the edges one read of a source's edges answers


@dataclass(slots=True)
class Marked:
    """What `mark_source` did: the edges it stamped, the addresses a hold left unstamped
    (sorted), whether it stamped every edge (False when an edge was rewritten since its
    read or `stop` ended the pages early), and the keyset position its pages reached: past
    the last page whose every edge was written, where the next call resumes, so it reads
    no page stamped whole again."""

    marked: int = 0
    held: list[str] = field(default_factory=list)
    complete: bool = True
    after: tuple[str, str] = ("", "")


async def mark_source(
    org: str,
    namespace: str,
    source_name: str,
    *,
    cause: str,
    pass_id: str,
    held: Callable[[str], bool],
    uris: Sequence[str] | None = None,
    after: tuple[str, str] = ("", ""),
    stop: Callable[[], bool] | None = None,
) -> Marked:
    """Stamp `cause`, a privacy cause, on the markable edges (`MARKABLE_STATES`) of the
    extractor's decisions in `namespace` citing `source_name`'s documents of the namespace
    that carry no privacy cause yet and whose address `held` does not cover: every such
    edge past the keyset position `after`, a page of `MARK_PAGE` at a time until a page
    is written short or `stop` answers true between two pages, or with `uris` those of
    these addresses alone.
    The stamp is the decision cascade's own phase-1 mark: state, `kept_by`, `changed_at`
    and the judged version stay, and the cascade then decides each decision by its rules,
    purging an unfrozen one and keeping one a person stood behind. ValueError for a cause
    that is no privacy cause."""
    if cause not in PRIVACY_CAUSES:
        raise ValueError(f"not a privacy cause: {cause!r}")
    out = Marked()
    kept: set[str] = set()

    async def stamp(edges: Sequence[LineageEdge]) -> None:
        groups: dict[tuple[str, str], list[LineageEdge]] = defaultdict(list)
        for e in edges:
            if e.state not in MARKABLE_STATES or e.cause in PRIVACY_CAUSES:
                continue
            if held(e.source_uri):
                kept.add(e.source_uri)
            else:
                groups[(e.state, e.kept_by)].append(e)
        for (state, kept_by), group in sorted(groups.items()):
            written = await store.set_edge_state(
                group, state=state, cause=cause, kept_by=kept_by, pass_id=pass_id
            )
            out.marked += written
            out.complete = out.complete and written == len(group)

    if uris is not None:
        found = await store.edges_of_documents(org, namespace, uris, namespace=namespace)
        await stamp([e for e in found if e.source_name == source_name])
    else:
        out.after = after
        while page := await store.edges_of_source(
            org, namespace, source_name, after=out.after, limit=MARK_PAGE
        ):
            await stamp(page)
            if not out.complete:
                break  # an edge rewritten since its read: the next call reads this page again
            out.after = (page[-1].key[4], page[-1].source_uri)
            if len(page) < MARK_PAGE:
                break
            if stop is not None and stop():
                out.complete = False
                break
    out.held = sorted(kept)
    return out


async def _readable(org: str, namespaces: Collection[str]) -> set[str]:
    """The namespaces the caller may read: a count never names a decision it may not."""
    return {
        ns
        for ns in sorted(namespaces)
        if await row_in_scope(org, ns, Role.VIEWER, hides_answer=False)
    }


async def restorable_counts(
    org: str, doc_namespace: str, deleted: Mapping[str, datetime]
) -> dict[str, RestorableCounts]:
    """uri → what restoring that deleted document (`deleted`: uri → when it was deleted)
    brings back, over the decisions in namespaces the caller may read and the edges
    their current row was mined from: its `retired` edges (any age; those retired within
    MEMORY_RESTORE_WINDOW are restorable) and the `live` edges of the served unfrozen rows
    the cascade will retire for it (restorable until the deletion plus the window). An
    earlier incarnation's edge restores nothing, a frozen row is kept rather than
    retired, and an edge marked for privacy is purged: none of them counts."""
    if not deleted:
        return {}
    edges = [
        e
        for e in await store.edges_of_documents(org, doc_namespace, list(deleted))
        if e.state in ("retired", "live") and e.cause not in PRIVACY_CAUSES
    ]
    readable = await _readable(org, {e.key[0] for e in edges})
    heads = await _heads(
        org, {e.key for e in edges if e.key[0] in readable}, include_tombstoned=True
    )
    own = [e for e in edges if e.key in heads and heads[e.key].memory_id == e.memory_id]
    live: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in own:
        if e.state == "live":
            live[e.key].append(e)
    frozen = await _frozen_alone(org, doc_namespace, set(deleted), live, heads)
    now = utc_now()
    by_uri: dict[str, list[tuple[LineageEdge, datetime | None]]] = defaultdict(list)
    for e in own:
        # ClickHouse answers naive UTC times; every time here is compared aware.
        if e.state == "retired":
            end = as_aware_utc(e.changed_at) + MEMORY_RESTORE_WINDOW if e.changed_at else None
            by_uri[e.source_uri].append((e, end if end is not None and end > now else None))
        elif frozen.get(e.key) is False:
            end = as_aware_utc(deleted[e.source_uri]) + MEMORY_RESTORE_WINDOW
            by_uri[e.source_uri].append((e, end))
    out: dict[str, RestorableCounts] = {}
    for uri, got in by_uri.items():
        ends = [end for _e, end in got if end is not None]
        out[uri] = RestorableCounts(
            retired=sum(e.state == "retired" for e, _end in got),
            restorable=len(ends),
            until=min(ends, default=None),
            ids=tuple(sorted(e.memory_id for e, end in got if end is not None))[
                :RESTORABLE_IDS_MAX
            ],
        )
    return out


RestoreOutcome = Literal["restored", "replaced", "expired", "deferred"]


async def restore_for_document(
    org: str, doc_namespace: str, source_uri: str
) -> tuple[int, int, int]:
    """(restored, replaced, expired) of the decisions the cascade retired for this
    document, counted for readable decision namespaces only (every one is restored). Reads
    only `retired` edges (never a refused one) and skips those with their own privacy
    cause, which the cascade purges. An earlier incarnation's edge counts `replaced`:
    memory.restore restores the key's head, a later row mined from another document. A
    restore that failed counts in none: its edge stays `retired` and the lineage worker
    revives the row (R3)."""
    edges = [
        e
        for e in await store.edges_of_documents(org, doc_namespace, [source_uri])
        if e.state == "retired" and e.cause not in PRIVACY_CAUSES
    ][:RESTORE_DECISIONS_MAX]
    if not edges:
        return 0, 0, 0
    readable = await _readable(org, {e.key[0] for e in edges})
    heads = await _heads(org, {e.key for e in edges}, include_tombstoned=True)
    sem = asyncio.Semaphore(RESTORE_CONCURRENCY)
    versions: dict[MemoryKey, int] = {}

    async def one(e: LineageEdge) -> RestoreOutcome:
        head = heads.get(e.key)
        if head is None or str(head.memory_id) != e.memory_id:
            return "replaced"  # an earlier edge, or the row is gone
        async with sem:
            try:
                return await _restore_one(org, e, versions)
            except Exception as err:  # noqa: BLE001 — one decision's failure must not fail the others
                log.warning("restore of decision %s failed: %s", e.memory_id, err)
                degradations.partial("knowledge.restore", "decisions_deferred", err)
                return "deferred"

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(one(e)) for e in edges]
    results = [t.result() for t in tasks]
    restored = [e for e, r in zip(edges, results, strict=True) if r == "restored"]
    # Conditional on each edge's read version: one stamped since the read stays as
    # stored, and the cascade judges it.
    await store.set_edge_state(
        restored, state="live", judged_version={e.key: versions.get(e.key, 0) for e in restored}
    )
    await _audit_restored(org, restored)
    counted = [r for e, r in zip(edges, results, strict=True) if e.key[0] in readable]
    return counted.count("restored"), counted.count("replaced"), counted.count("expired")


async def _restore_one(org: str, e: LineageEdge, versions: dict[MemoryKey, int]) -> RestoreOutcome:
    """memory.restore of the edge's row, unless another writer holds a live record of
    the key (restoring would serve the decision twice) or the row's text was refused
    since."""
    ns, key = e.key[0], e.key[4]
    if await other_writer(org, ns, key):
        return "replaced"
    out = await restore_row(org, ns, key)
    if out is None:
        return "replaced"  # its text was deleted or blacklisted, or its key is pinned
    if out.expired:
        return "expired"
    # Restored here, or found live under the same row (another restore got there first).
    if out.restored or (out.memory_id == e.memory_id and not out.redacted):
        versions[e.key] = int(out.version or 0)
        return "restored"
    return "replaced"


async def other_writer(org: str, namespace: str, memory_key: str) -> bool:
    """Another identity holds a live decision record under the key, so restoring the
    extractor's row would serve the decision twice."""
    writer = await records.live_writer_record(org, namespace, memory_key)
    return writer is not None and (writer.agent, writer.user_id, writer.session_id) != (
        EXTRACTOR_AGENT,
        "-",
        "-",
    )


async def restore_row(org: str, namespace: str, memory_key: str) -> MemoryRestoreOutput | None:
    """memory.restore of the extractor's row of the key; None when it is refused: its text
    by a deletion's content refusal or a blacklist pattern, each a 422, or the row beside
    the pinned one that holds its key (409 PINNED_CONFLICT)."""
    from server.memory.app.restore import handle_memory_restore

    try:
        return await handle_memory_restore(
            MemoryRestoreInput(
                org=org,
                namespace=namespace,
                agent=EXTRACTOR_AGENT,
                user_id="-",
                session_id="-",
                memory_key=memory_key,
            )
        )
    except ValidationError:
        return None
    except HTTPException as e:
        pinned = isinstance(e.detail, dict) and e.detail.get("code") == "PINNED_CONFLICT"
        if e.status_code != 422 and not pinned:
            raise
        return None


async def _audit_restored(org: str, edges: Sequence[LineageEdge]) -> None:
    """One `decision.cascade` row per decision namespace, action `restored`."""
    from server.memory.app.provenance import writer_actor

    by_ns: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in edges:
        by_ns[e.key[0]].append(
            {
                "memory_id": e.memory_id,
                "action": "restored",
                "reason": "source_restored",
                "cause": e.cause,
                "address_sha256": address_sha256(e.source_uri),
                "doc_namespace": e.doc_namespace,
                "pass_id": "",
            }
        )
    for ns, subjects in sorted(by_ns.items()):
        await audit.emit_many(
            "decision.cascade",
            org=org,
            namespace=ns,
            actor=writer_actor(CASCADE_ACTOR),
            subjects=subjects,
        )
