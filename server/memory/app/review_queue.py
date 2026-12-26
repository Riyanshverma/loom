"""decision.review_queue: the decisions of a namespace mined from a meeting, a chat, an
email thread or an issue thread that wait for a person, newest discussion first, and with
`marked_wrong` the decisions whose mark stands, newest mark first
(docs/features/tasks-and-decisions.md, "Review queue").

A narrow key page orders, filters, counts and pages one row per decision
(`server/memory/store/review_queue.py`): S-Q1 judges "waits for a person" by the
attestation `verified_by` projects, S-Q2 lists the decisions with a reject record. Then one
round of keyed reads fetches what the page's rows show, and the review records decide
again: a row they read confirmed, or whose head moved, is dropped, so a page can be short
and `total` is an upper bound. The records and the heads are what a row's state and
actions are judged on, so a failed read of either fails the request; a failed read of the
items' facts, of the caller's roles or of the turns around a quote serves the rows without
what it decides, named in `degraded`.

A document in another namespace than the decision's serves its facts, links and turns only
to a caller who may read that namespace; its recorded participant emails decide only
whether the caller took part, and are never served.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final, NamedTuple, cast

from server.auth.authz import row_reach
from server.core.cursor_envelope import filters_digest
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import CursorFiltersChangedError, OverloadedError, ValidationError
from server.core.hashing import served_content_sha256
from server.knowledge.api.models_discussion import LowConfidenceSpan
from server.knowledge.app import discussion_reads
from server.knowledge.app.discussion_reads import ItemFacts
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import (
    DecisionReviewQueueInput,
    DecisionReviewQueueOutput,
    QueueItem,
    QueueQuote,
    QueueRow,
)
from server.memory.api.models_trust import Origin, QuoteOut
from server.memory.app.decision_people_resolve import served_addresses
from server.memory.app.decision_review import review_fleet_ready
from server.memory.app.decision_trust import (
    CitedDocs,
    ReviewChoice,
    TrustFields,
    caller_aliases,
    check_flags_out,
    cited_documents,
    cited_facts,
    decision_guidance,
    is_mined,
    own_edge,
    quote_out,
    review_choice,
    row_facts,
    skipped,
    source_gone_of,
)
from server.memory.app.decisions import parse_record_json
from server.memory.app.provenance import deciding_actor
from server.memory.domain import trust
from server.memory.domain.decision_people import People, PeopleAddresses, read_people
from server.memory.domain.lineage import (
    DISCUSSION_ORIGINS,
    EXTRACTOR_AGENT,
    LineageEdge,
    MemoryKey,
    Quote,
    parse_citation,
)
from server.memory.domain.provenance import copied_of
from server.memory.domain.review_copy import OPEN_TO_REVIEW
from server.memory.domain.review_state import (
    HASHED_ACTIONS,
    SENSITIVE,
    Confirmation,
    ReviewRecord,
    RowFacts,
    adopted,
    derive_confirmation,
    standing_reject,
)
from server.memory.domain.use_guidance import UseGuidance
from server.memory.store import decision_reviews, decision_sources
from server.memory.store import review_queue as store
from server.memory.store.reads import heads_by_ids
from server.memory.store.records import active_decision_records
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.operations.base import Role

_OP: Final = "decision.review_queue"
_ROLLOUT: Final = "not every replica reads decision reviews yet; retry once the rollout is done"
_FILTERS: Final = "marked_wrong lists by the mark: filter it by origin or memory_key only"
# The filters of the waiting view: the marked_wrong view lists by the mark, at every date.
# The tri-state ones filter when sent (`false` too), the others when set.
_WAITING_TRI: Final = ("has_check_flags", "needs_evidence")
_WAITING_SET: Final = ("source", "participant_mine", "source_uri")
_CHECKED: Final = ("confirmed", "corrected")
CONTEXT_CHARS: Final = 300  # not a setting: wire contract of turn_before and turn_after
MORE_QUOTES: Final = 5  # not a setting: wire contract of more_quotes
# not a setting: the most a page's guidance reads take, inside what the op's budget leaves
GUIDANCE_TIMEOUT_S: Final = 0.2

# (agent, user_id, session_id, memory_key): whose decision record a row reads.
_Writer = tuple[str, str, str, str]
# (doc_namespace, source_uri, revision): a turn map and the text it indexes.
_DocRevision = tuple[str, str, int]


def _writer(head: MemoryRow) -> _Writer:
    return (head.agent, head.user_id, head.session_id, head.memory_key)


class _Parts(NamedTuple):
    """A decision record's statement parts and its people fields."""

    outcome: str
    category: str
    scenario: str
    people: People = People()


@dataclass(slots=True)
class _Kept:
    """A page row the records left in, with what its served row is built from."""

    head: MemoryRow
    facts: RowFacts
    records: list[ReviewRecord]
    confirmation: Confirmation
    origin: str = "recorded"
    edge: LineageEdge | None = None
    cite: tuple[str, list[str]] | None = None
    page_time: datetime | None = None  # the time S-Q1 ordered it by

    @property
    def high(self) -> bool:
        """Its words are read only by id, audited: the list serves none of them."""
        return self.head.sensitivity == "high"


class _Grants(NamedTuple):
    """The caller's grants on the queue's namespace."""

    write: bool  # corrects, marks wrong and confirms any decision
    admin: bool  # marks wrong what another person confirmed, reopens another's mark


class _Facts(NamedTuple):
    """The facts of the document a mined row cites, and whether the caller may read it."""

    cited: ItemFacts | None
    readable: bool

    @property
    def shown(self) -> ItemFacts | None:
        """The facts the row's quote, item and check flags show: none of a document the
        caller may not read."""
        return self.cited if self.readable else None


class _Context(NamedTuple):
    """What every row of a page is built from beside its own head and records."""

    caller: str
    aliases: tuple[str, ...] | None  # None: the directory could not be read
    grants: _Grants | None  # None: the write or admin grant could not be read
    docs: CitedDocs
    parts: Mapping[_Writer, _Parts]
    maps: Mapping[_DocRevision, TurnMap]
    texts: Mapping[_DocRevision, str]
    marked: bool  # the marked_wrong view: the outcome is the head's statement
    facts: Mapping[str, _Facts]  # memory_id -> the facts of the document the row cites
    trust: Mapping[str, TrustFields]  # memory_id -> the row's trust fields
    guidance: Mapping[str, UseGuidance]  # memory_id -> its use guidance, where decided
    addresses: Mapping[str, PeopleAddresses]  # memory_id -> its persons' addresses


class _Page(NamedTuple):
    rows: list[QueueRow]
    total: int
    participant_items: int = 0
    older_total: int = 0
    last: tuple[datetime, str] | None = None  # the next page's position; None on the last


async def handle_decision_review_queue(
    input: DecisionReviewQueueInput,
) -> DecisionReviewQueueOutput:
    """The discussion decisions of `namespace` that wait for a person, newest item first;
    with marked_wrong, the decisions whose mark stands, newest mark first."""
    if input.marked_wrong:
        _check_mark_filters(input)
    if not await review_fleet_ready():
        raise OverloadedError(_ROLLOUT, retry_after_s=30)
    scope = (_OP, input.org, input.namespace)
    digest = filters_digest(input.model_dump(exclude={"cursor", "limit"}))
    after = _position(input.cursor, scope, digest)
    caller = trust.fold_principal(deciding_actor())
    aliases = await _aliases(input.org, caller)
    view = _marked if input.marked_wrong else _waiting
    page = await view(input, caller, aliases, after)
    cursor = (
        encode_bound_cursor(scope, page.last[0], f"{digest}|{page.last[1]}") if page.last else ""
    )
    return DecisionReviewQueueOutput(
        rows=page.rows,
        total=page.total,
        participant_items=page.participant_items,
        older_total=page.older_total,
        next_cursor=cursor,
        degraded=degradations.current(),
    )


def _check_mark_filters(input: DecisionReviewQueueInput) -> None:
    sent = [n for n in _WAITING_TRI if getattr(input, n) is not None]
    sent += [n for n in _WAITING_SET if getattr(input, n)]
    if sent:
        raise ValidationError(_FILTERS, reason="filters", fields=sent)


def _position(cursor: str, scope: Sequence[str], digest: str) -> tuple[datetime, str] | None:
    """The `(time, key)` position a cursor names; None for the first page. A cursor of
    other filters is refused: its position is in another list."""
    if not cursor:
        return None
    at, extra = decode_bound_cursor(cursor, scope)
    made_for, _, key = extra.partition("|")
    if made_for != digest:
        raise CursorFiltersChangedError(
            "Send the filters the cursor was made with, or start again without it."
        )
    return as_aware_utc(at), key


async def _aliases(org: str, caller: str) -> tuple[str, ...] | None:
    """The caller's lower-cased spellings, matched against the items' recorded emails;
    None when the directory cannot be read, which leaves every row without actions."""
    try:
        return tuple(await caller_aliases(org, caller))
    except Exception as e:  # noqa: BLE001 — a page degrades, never fails, on the directory
        degradations.partial("decision_trust", "roles_unread", e)
        return None


async def _waiting(
    input: DecisionReviewQueueInput,
    caller: str,
    aliases: tuple[str, ...] | None,
    after: tuple[datetime, str] | None,
) -> _Page:
    org, ns, limit = input.org, input.namespace, input.limit
    days = input.window_days
    f = store.QueueFilters(
        origins=(input.origin,) if input.origin else DISCUSSION_ORIGINS,
        since=utc_now() - timedelta(days=days) if days else None,
        source=input.source,
        source_uri=input.source_uri,
        memory_key=input.memory_key,
        has_check_flags=input.has_check_flags,
        needs_evidence=input.needs_evidence is True,
        participant_mine=input.participant_mine,
    )
    spellings = aliases or ()
    page = await store.queue_keys(org, ns, f, aliases=spellings, after=after, limit=limit)
    keys = page.rows[:limit]
    total, mine, older = page.total, page.participant_items, 0
    if not keys and after is not None:
        counts = await store.queue_keys(org, ns, f, aliases=spellings, after=None, limit=0)
        total, mine = counts.total, counts.participant_items
    elif not keys and f.since is not None:
        every = replace(f, since=None)
        older = (
            await store.queue_keys(org, ns, every, aliases=spellings, after=None, limit=0)
        ).total
    last = (keys[-1].item_time, keys[-1].memory_key) if len(page.rows) > limit else None
    rows = await _waiting_rows(input, caller, aliases, keys) if keys else []
    return _Page(rows, total, mine, older, last)


async def _waiting_rows(
    input: DecisionReviewQueueInput,
    caller: str,
    aliases: tuple[str, ...] | None,
    keys: Sequence[store.QueueKey],
) -> list[QueueRow]:
    """The served rows of a waiting page: one round of keyed reads, the rows the records
    and heads leave in, then the turns around their quotes."""
    org, ns = input.org, input.namespace
    cited: dict[str, set[str]] = {}
    for k in keys:
        cited.setdefault(k.doc_namespace, set()).add(k.source_uri)
    ids = [k.memory_id for k in keys]
    edges, heads, parts, read, docs, grants = await asyncio.gather(
        decision_sources.edges_of_decisions(org, [_mined_key(ns, k.memory_key) for k in keys]),
        heads_by_ids(org, ns, ids),
        _statement_parts(org, ns, [k.memory_key for k in keys]),
        decision_reviews.records_of(org, [(ns, mid) for mid in ids]),
        _documents(org, ns, cited),
        _grants(org, ns),
    )
    kept: list[_Kept] = []
    for k in keys:
        head = heads.get(k.memory_id)
        key_edges = edges.get(_mined_key(ns, k.memory_key), [])
        if head is None or head.status != "active" or _purge_pending(key_edges):
            continue
        # The edge the page row names, gone since (a cascade pass retired it): the row
        # would be judged on an item it no longer has, so it waits for the next read.
        edge = next(
            (
                e
                for e in key_edges
                if e.state == "live" and e.address == (k.doc_namespace, k.source_uri)
            ),
            None,
        )
        row = _fold(head, read) if edge is not None else None
        if row is None or row.confirmation.state in _CHECKED:
            continue
        if input.needs_evidence not in (None, row.confirmation.needs_evidence):
            continue
        row.origin, row.page_time, row.edge = k.origin, k.item_time, edge
        kept.append(row)
    return await _served(input, caller, aliases, kept, docs, parts, grants)


def _purge_pending(edges: Sequence[LineageEdge]) -> bool:
    """An edge of the key carries a privacy cause: the next cascade pass purges the
    decision, so it is never offered for review."""
    return any(e.state != "deleted" and e.cause in PRIVACY_CAUSES for e in edges)


async def _marked(
    input: DecisionReviewQueueInput,
    caller: str,
    aliases: tuple[str, ...] | None,
    after: tuple[datetime, str] | None,
) -> _Page:
    org, ns, limit, key = input.org, input.namespace, input.limit, input.memory_key
    page = await store.marked_keys(org, ns, memory_key=key, after=after, limit=limit)
    marks = page.rows[:limit]
    total = page.total
    if not marks and after is not None:
        total = (await store.marked_keys(org, ns, memory_key=key, after=None, limit=0)).total
    last = (marks[-1].marked_at, marks[-1].memory_id) if len(page.rows) > limit else None
    rows = await _marked_rows(input, caller, aliases, marks) if marks else []
    return _Page(rows, total, last=last)


async def _marked_rows(
    input: DecisionReviewQueueInput,
    caller: str,
    aliases: tuple[str, ...] | None,
    marks: Sequence[store.MarkedKey],
) -> list[QueueRow]:
    """The served rows of a marked_wrong page: the page names ids only, so the heads and
    records come first, then the edges, records and items of the rows they leave in."""
    org, ns = input.org, input.namespace
    ids = [m.memory_id for m in marks]
    heads, read = await asyncio.gather(
        heads_by_ids(org, ns, ids), decision_reviews.records_of(org, [(ns, mid) for mid in ids])
    )
    kept: list[_Kept] = []
    for m in marks:
        head = heads.get(m.memory_id)
        row = _fold(head, read) if head is not None and head.status == "rejected" else None
        if row is not None and standing_reject(row.records) is not None:
            kept.append(row)
    mined = [r for r in kept if is_mined(r.head)]
    cited: dict[str, set[str]] = {}
    for r in mined:
        r.cite = parse_citation(r.head.source_resource_id or "")
        if r.cite is not None:
            cited.setdefault(r.cite[0], set()).update(r.cite[1])
    keys: list[MemoryKey] = [_mined_key(ns, r.head.memory_key) for r in mined]
    edges, parts, docs, grants = await asyncio.gather(
        decision_sources.edges_of_decisions(org, keys),
        _statement_parts(org, ns, [r.head.memory_key for r in kept]),
        _documents(org, ns, cited),
        _grants(org, ns),
    )
    for r in mined:
        r.edge = own_edge(str(r.head.memory_id), edges.get(_mined_key(ns, r.head.memory_key), []))
        # A mined decision is never `recorded`, edge or none.
        r.origin = r.edge.origin if r.edge is not None else "document"
    shown = [r for r in kept if input.origin in (None, r.origin)]
    return await _served(input, caller, aliases, shown, docs, parts, grants)


def _mined_key(namespace: str, memory_key: str) -> MemoryKey:
    return (namespace, EXTRACTOR_AGENT, "-", "-", memory_key)


def _fold(head: MemoryRow, read: decision_reviews.RecordsRead) -> _Kept | None:
    """The row with its adopted records and the confirmation they fold to; None for a
    decision past the record limit, which is left out alone."""
    sha = served_content_sha256(head.value)
    facts = row_facts(head, current_sha256=sha)
    try:
        records = adopted(read.get(str(head.memory_id)), facts)
    except decision_reviews.RecordsTooMany:
        degradations.partial("decision_trust", "review_records_over_cap")
        return None
    confirmation = derive_confirmation(records, current_sha256=sha, head_actor=facts.head_actor)
    return _Kept(head, facts, records, confirmation)


async def _statement_parts(org: str, namespace: str, keys: Sequence[str]) -> dict[_Writer, _Parts]:
    """The outcome, category, scenario and people fields of the active decision record of
    every writer under `keys`."""
    if not keys:
        return {}
    found = await active_decision_records(org, namespace, sorted(set(keys)))
    out: dict[_Writer, _Parts] = {}
    for r in found:
        rec = parse_record_json(r.record_json)
        out[(*r.identity, r.memory_key)] = _Parts(
            str(rec.get("outcome") or ""),
            str(rec.get("category") or ""),
            str(rec.get("scenario") or ""),
            read_people(rec, writer_agent=r.identity[0]),
        )
    return out


async def _documents(org: str, namespace: str, cited: Mapping[str, set[str]]) -> CitedDocs:
    """The cited documents' facts and which of their namespaces the caller reads; a
    failed grant read withholds every other namespace's facts."""
    try:
        return await cited_documents(org, cited, {namespace}, with_facts=True, for_emails=True)
    except Exception as e:  # noqa: BLE001 — a page degrades, never fails, on a document read
        degradations.partial("decision_trust", "item_facts_unread", e)
        return CitedDocs({namespace}, {}, set(cited))


async def _grants(org: str, namespace: str) -> _Grants | None:
    """The caller's write and admin grants on the namespace; None when either cannot be
    read."""
    try:
        write, admin = await asyncio.gather(
            row_reach(org, namespace, Role.WRITER), row_reach(org, namespace, Role.ADMIN)
        )
    except Exception as e:  # noqa: BLE001 — a page degrades, never fails, on a role read
        degradations.partial("decision_trust", "roles_unread", e)
        return None
    if write is None or admin is None:
        degradations.partial("decision_trust", "roles_unread")
        return None
    return _Grants(write, admin)


async def _turn_context(
    org: str, wanted: Mapping[str, set[tuple[str, int]]]
) -> tuple[dict[_DocRevision, TurnMap], dict[_DocRevision, str]]:
    """The turn maps of the quoted revisions and the text each indexes, per document
    namespace side by side; nothing, named in `degraded`, when a read fails."""
    namespaces = sorted(wanted)
    try:
        found = await asyncio.gather(
            *(
                asyncio.gather(
                    discussion_reads.turn_maps(org, n, sorted(wanted[n])),
                    discussion_reads.turn_texts(org, n, sorted(wanted[n])),
                )
                for n in namespaces
            )
        )
    except Exception as e:  # noqa: BLE001 — a row without its turns is still a row to review
        degradations.partial("decision_trust", "turn_context_unread", e)
        return {}, {}
    maps: dict[_DocRevision, TurnMap] = {}
    texts: dict[_DocRevision, str] = {}
    for n, (by_pair, text_by_pair) in zip(namespaces, found, strict=True):
        maps.update({(n, *pair): m for pair, m in by_pair.items()})
        texts.update({(n, *pair): t for pair, t in text_by_pair.items()})
    return maps, texts


async def _served(
    input: DecisionReviewQueueInput,
    caller: str,
    aliases: tuple[str, ...] | None,
    kept: Sequence[_Kept],
    docs: CitedDocs,
    parts: Mapping[_Writer, _Parts],
    grants: _Grants | None,
) -> list[QueueRow]:
    """The rows `kept` as served, after one round of reads side by side: the turns around
    their quotes in the namespaces the caller reads, the addresses of the persons of the
    rows that serve them, and their use guidance's inputs within what the request's budget
    leaves, at most GUIDANCE_TIMEOUT_S."""
    wanted: dict[str, set[tuple[str, int]]] = {}
    for r in kept:
        e = r.edge
        if e is not None and e.quotes and not r.high and e.doc_namespace in docs.readable:
            wanted.setdefault(e.doc_namespace, set()).add((e.source_uri, e.doc_revision))
    facts: dict[str, _Facts] = {}
    trusted: dict[str, TrustFields] = {}
    people: dict[str, People] = {}
    for r in kept:
        mid = str(r.head.memory_id)
        facts[mid] = _facts_of(r, docs)
        trusted[mid] = _trust(r, facts[mid].shown)
        if not r.high and (part := parts.get(_writer(r.head))) is not None:
            people[mid] = part.people
    left = min(GUIDANCE_TIMEOUT_S, request_time_left_s(_OP))
    (maps, texts), guidance, addresses = await asyncio.gather(
        _turn_context(input.org, wanted) if wanted else skipped(({}, {})),
        decision_guidance(input.org, [r.head for r in kept], trusted, timeout_s=left, op=_OP),
        served_addresses(input.org, list(people.values())),
    )
    ctx = _Context(
        caller,
        aliases,
        grants,
        docs,
        parts,
        maps,
        texts,
        input.marked_wrong,
        facts,
        trusted,
        guidance,
        dict(zip(people, addresses, strict=True)),
    )
    return [_queue_row(r, ctx, include_quotes=input.include_quotes) for r in kept]


def _facts_of(r: _Kept, docs: CitedDocs) -> _Facts:
    """The facts of the document a mined row cites, and whether the caller may read it."""
    cited = cited_facts(r.edge, r.cite, docs.facts) if is_mined(r.head) else None
    return _Facts(cited, r.edge is None or r.edge.doc_namespace in docs.readable)


def _trust(r: _Kept, shown: ItemFacts | None) -> TrustFields:
    """The trust fields a row serves and its guidance is decided with: a high decision
    serves no check flags. A flag's offset names its recording file against the item's
    file count from the `shown` facts, unknown without them."""
    edge = r.edge
    if edge is None or r.high:
        flags = []
    else:
        files = shown.recording_files if shown is not None else 0
        flags = check_flags_out(edge, r.confirmation, files=files)
    return TrustFields(
        origin=r.origin,
        check_flags=flags,
        source_gone=source_gone_of(edge),
        confirmation=r.confirmation,
    )


def _queue_row(r: _Kept, ctx: _Context, *, include_quotes: bool) -> QueueRow:
    head, edge, high = r.head, r.edge, r.high
    # A rejected head's record may be gone: the marked view serves the statement as
    # memory.get_by_id does, and the record's category and scenario while it stands.
    parts = ctx.parts.get(_writer(head))
    if parts is None:
        parts = _Parts(_statement(head.value), "", "")
    elif ctx.marked:
        parts = parts._replace(outcome=_statement(head.value))
    mid = str(head.memory_id)
    cited = ctx.facts[mid]
    facts, readable, shown = cited.cited, cited.readable, cited.shown
    quote, more = (None, []) if edge is None else _quotes(edge, shown, readable, ctx, high=high)
    row = QueueRow(
        origin=cast(Origin, r.origin),
        confirmation=r.confirmation,
        check_flags=ctx.trust[mid].check_flags,
        memory_id=mid,
        namespace=head.namespace,
        memory_key=head.memory_key,
        source_class=copied_of(head.source_class),
        sensitivity=head.sensitivity or "",
        content_sha256="" if high else r.facts.current_sha256,
        version=int(head.version or 0),
        outcome="" if high else parts.outcome,
        category=parts.category,
        scenario="" if high else parts.scenario,
        item=_item(edge, shown, r.page_time),
        quote=quote,
        more_quotes_count=len(more),
        more_quotes=more if include_quotes else [],
        use_guidance=ctx.guidance.get(mid),
    )
    if not high:  # a high decision's people are its words, blanked as its outcome is
        row.set_people(parts.people, ctx.addresses.get(mid))
    doc_ns = edge.doc_namespace if edge is not None else r.cite[0] if r.cite else ""
    unread = r.origin in DISCUSSION_ORIGINS and doc_ns in ctx.docs.unread
    if ctx.aliases is None or ctx.grants is None or unread:
        return row  # a read that could not decide the actions offers none
    choice = review_choice(
        caller=ctx.caller,
        aliases=ctx.aliases,
        can_write=ctx.grants.write,
        is_admin=ctx.grants.admin,
        origin=r.origin,
        facts=facts,
        row=r.facts,
        records=r.records,
    )
    if high:
        choice = _without_hash(choice)
    row.review_actions, row.review_refusals = choice.actions, choice.refusals
    row.review_refusal_text, row.caller_participant = choice.refusal_text, choice.participant
    row.caller_review = choice.caller_review
    return row


def _without_hash(choice: ReviewChoice) -> ReviewChoice:
    """`choice` on a row served without its content hash (a high decision): each action
    naming the hash is refused, and its sentence sends the reader to the decision, whose
    audited read by id serves the hash and the actions."""
    held = [a for a in choice.actions if a in HASHED_ACTIONS]
    if not held:
        return choice
    return choice._replace(
        actions=[a for a in choice.actions if a not in held],
        refusals={**choice.refusals, **dict.fromkeys(held, SENSITIVE)},
        refusal_text={**choice.refusal_text, **dict.fromkeys(held, OPEN_TO_REVIEW)},
    )


def _statement(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _item(
    edge: LineageEdge | None, facts: ItemFacts | None, page_time: datetime | None
) -> QueueItem:
    """The meeting or conversation a row was mined from; its title, topic and links only
    from facts the caller may read."""
    if edge is None:
        return QueueItem(title="", source_uri="")
    when = edge.item_time or page_time
    if facts is None:
        return QueueItem(title="", source_uri=edge.source_uri, item_time=when)
    return QueueItem(
        title=facts.title,
        topic=facts.topic,
        item_time=facts.item_time or when,
        source_uri=edge.source_uri,
        source_name=facts.source_name,
        link=facts.recording_link or facts.source_link,
    )


def _quotes(
    edge: LineageEdge, facts: ItemFacts | None, readable: bool, ctx: _Context, *, high: bool
) -> tuple[QueueQuote | None, list[QuoteOut]]:
    """The outcome quote with its check-flag spans, low-confidence spans and the turns
    around it, and the other supporting quotes (at most MORE_QUOTES). A high decision's
    quotes hold its words: its outcome quote keeps only who said it, when and its link."""
    if not edge.quotes:
        return None, []
    first, *others = edge.quotes
    base = quote_out(edge.origin, edge.section, first, facts, doc_readable=readable)
    if high:
        return QueueQuote(**(base.model_dump() | {"text": ""})), []
    at = (edge.doc_namespace, edge.source_uri, edge.doc_revision)
    tmap, text = (ctx.maps.get(at), ctx.texts.get(at)) if readable else (None, None)
    before, after = _around(first, tmap, text)
    quote = QueueQuote(
        **base.model_dump(),
        check_spans=[
            (f.char_start, f.char_end)
            for f in edge.check_flags
            if f.field == "quote" and f.quote_index == 0
        ],
        low_confidence_spans=_low_confidence(first, tmap, text),
        turn_before=before,
        turn_after=after,
    )
    more = [
        quote_out(edge.origin, edge.section, q, facts, doc_readable=readable)
        for q in others[:MORE_QUOTES]
    ]
    return quote, more


def _low_confidence(q: Quote, tmap: TurnMap | None, text: str | None) -> list[LowConfidenceSpan]:
    """The turn map's low-confidence spans inside the quote, counted in `q.text`; none
    when the quote's document range cannot be mapped onto its text."""
    if tmap is None or q.char_start is None or q.char_end is None:
        return []
    start, end = q.char_start, q.char_end
    at = _quote_offsets(q, start, end, text)
    if at is None:
        return []
    spans = []
    for s, e, score, offset in tmap.low_confidence:
        if s < end and e > start:
            lo, hi = at[max(s, start) - start], min(at[min(e, end) - start], len(q.text))
            if lo < hi:
                spans.append(
                    LowConfidenceSpan(
                        char_start=lo, char_end=hi, asr_confidence=score, offset_ms=offset
                    )
                )
    return spans


def _quote_offsets(q: Quote, start: int, end: int, text: str | None) -> Sequence[int] | None:
    """For each offset of the document range `[start, end]`, the offset in `q.text`,
    which `lineage.cut_quote` cut from that range with each whitespace run collapsed to one
    space. A range as long as the text was neither collapsed nor cut; another needs the
    document's text at the quote's revision, and None when that is not at hand or does
    not read as the quote."""
    if end - start == len(q.text):
        return range(end - start + 1)
    if text is None:
        return None
    piece = text[start:end]
    if not " ".join(piece.split()).startswith(q.text):
        return None
    offsets, at, space = [], 0, False
    for ch in piece:
        offsets.append(at)
        if not ch.isspace():
            at, space = at + 1, False
        elif at and not space:  # the one space a run collapses to
            at, space = at + 1, True
    offsets.append(at)
    return offsets


def _around(q: Quote, tmap: TurnMap | None, text: str | None) -> tuple[str, str]:
    """The turn before and after the quote's, each "<speaker>: <text>"; '' without a turn
    map, or when the document was revised past the map's revision (no text)."""
    if tmap is None or text is None or q.turn_id is None:
        return "", ""
    turns = {t.turn_id: t for t in tmap.turns}
    return _line(turns.get(q.turn_id - 1), text), _line(turns.get(q.turn_id + 1), text)


def _line(turn: Turn | None, text: str) -> str:
    if turn is None:
        return ""
    words = " ".join(text[turn.char_start : turn.char_end].split())
    if turn.speaker and not words.startswith(f"{turn.speaker}:"):
        words = f"{turn.speaker}: {words}"
    return words if len(words) <= CONTEXT_CHARS else words[: CONTEXT_CHARS - 1] + "…"


__all__ = ["CONTEXT_CHARS", "MORE_QUOTES", "handle_decision_review_queue"]
