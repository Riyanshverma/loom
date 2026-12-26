"""knowledge.list / get / outline: reads of a namespace's documents (a list also reads
several), `document_chunks`, a document's served chunks in order (knowledge.synthesize
and `loom decisions extract` read through it), and `document_heads`, the stored hash of
each live document (stewardship reads a document target's head through it).

Every text these reads serve leaves out the passages the original file hid
(`hidden_text.served` for a document's text, the `hidden` flag for its chunks), unless
a person asks for them with `include_hidden` (`document_rules.require_person`)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from server.code.domain import units
from server.core import audit_label, ifc, invisible_chars, label_scope, pg
from server.core.cursors import (
    decode_bound_cursor,
    decode_cursor,
    encode_bound_cursor,
    encode_cursor,
)
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.errors import (
    CursorOrderChangedError,
    LimitExceededError,
    PastTimeUnsupportedError,
    ReplyBudgetTooSmallError,
    ValidationError,
)
from server.core.evidence import Authority, SyncedFrom, TextRange, clean_iso
from server.core.read_envelope import (
    PAGE_MARGIN_CHARS,
    Cut,
    NextCall,
    ReplyBudget,
    Units,
    current_budget,
    reply_digest,
)
from server.core.tag_sql import list_tag_filter
from server.embedding import get_embedder
from server.knowledge.api.models_anchors import DraftOut, MarkOut, ReplacesOut
from server.knowledge.api.models_discussion import DiscussionDocument
from server.knowledge.api.models_knowledge import (
    GET_NARROW,
    DocumentPassage,
    FetchItemOut,
    HiddenPassageOut,
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeListInput,
    KnowledgeListOutput,
    KnowledgeOutlineInput,
    KnowledgeOutlineOutput,
    Unfurled,
    UnfurledRange,
    UnfurledSection,
    _KnowledgeListEntry,
    _OutlineEntry,
)
from server.knowledge.app import (
    anchor_views,
    copy_freshness,
    decision_mark_reads,
    discussion_hits,
    document_rules,
    drafts,
    facet_reads,
    fetch_items,
    field_masking,
    fresh_reads,
    hidden_reads,
    item_labels,
    item_links_read,
    legal_holds,
    lifecycle,
    link_targets,
    links_derived,
    links_read,
    list_living,
    marks_read,
    pg_serving,
    source_publication,
    synced_from,
)
from server.knowledge.app.code_readers import readable_repo, repo_display_names
from server.knowledge.app.document_rules import ReaderDoc, text_owner_of
from server.knowledge.app.list_living import Living, Selection, StaleBound
from server.knowledge.app.marks_read import PageMarks
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.source_corpus import LostCorpus, Proofs
from server.knowledge.app.source_list_proofs import ListProofs
from server.knowledge.domain import (
    doc_lines,
    document_review,
    entity_options,
    fetch_page,
    hidden_text,
    list_filters,
    list_order,
    mark_notes,
    provenance,
    rolling,
    section_split,
    source_fields,
    unfurl,
)
from server.knowledge.domain.addresses import parse_entity
from server.knowledge.domain.chunk_metadata import read_structure
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.date_range import date_range
from server.knowledge.domain.document_access import public_tags, source_id
from server.knowledge.domain.document_review import NO_RULES, ReviewRules
from server.knowledge.domain.frontmatter import Frontmatter, read_frontmatter
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.list_order import Position
from server.knowledge.domain.mark_notes import ServedReplacer
from server.knowledge.domain.sources import json_object
from server.knowledge.domain.text_owner import as_noted, text_owner
from server.knowledge.store import document_parses
from server.memory.app import labels as write_labels
from server.memory.app.read_receipts import note_document, row_label
from server.memory.domain import prompt_fence
from server.memory.domain.provenance import fenced_class
from server.memory.domain.read_receipts import ReceiptedDocument
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape, note_costlier_budget_shape
from server.operations.read_projection import FETCH_ALWAYS
from server.operations.read_projection import resolve as _resolve_projection
from server.operations.reply_shape import REPLY_CHARS_WIRE_MAX
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.copy_freshness import Withheld
    from server.knowledge.domain.discussion import TurnMap
    from server.knowledge.store.documents import DocumentHead, DocumentListRow, DocumentRow
    from server.memory.domain.corpus_synthesis import CorpusChunk

_LIST_ALWAYS = frozenset({"namespace", "source_uri"})
# The source class (which the MCP fence reads), a topic, a link, a date, anchor and
# decision warnings, the properties, the living fields, a replacer and the protection
# come with a list row whatever `fields` names: a reader that asked for one by name
# would get a 422 from a replica still on a build without it. A projected row carries no
# key for one that holds null or the value of a document without it, given here (`[]`
# for `open_drafts`: no draft waits; `""` for `source_class`, which every row names, so
# its key always comes); `properties` is `{}`, not None, for a document parsed with no
# property. A held document's `on_hold` and `hold_ids` come with its row the same way,
# from the row's serializer (`_KnowledgeListEntry._project`): they are set once the
# projection is fixed.
_LIST_WHEN_SET: Mapping[str, object] = {
    "source_class": "",
    "topic": "",
    "source_link": None,
    "source_modified_at": None,
    "anchor_warnings": 0,
    "decision_warnings": 0,
    "properties": None,
    "text_owner": None,
    "marks": [],
    "tracks_code_in": [],
    "steward": None,
    "responsible": None,
    "hidden_checked": None,
    "holds_hidden_text": False,
    "hidden_new_since_review": False,
    "hidden_reviewed_by": "",
    "replaced_by": None,
    "protected": None,
    "protected_by": None,
    "protected_at": None,
    "protected_prefix": None,
    "open_drafts": [],
}
# The orders of a list: a cursor reads back only in the one it was made in.
_ORDERS = ("ingested", "recent", list_living.STALE_SINCE)
# The refusals of a `chars` read.
CHARS_WITH_LINES = "send chars or lines, not both"
BAD_CHARS = "chars.end must be at least chars.start"
BAD_RESUME = (
    "knowledge.get reads on by reply_offset and reply_set alone; send the cut.next it "
    "returned, unchanged"
)
# The refusals of a call that names no document, or `items` beside a field that reads
# one document.
SOURCE_URI_REQUIRED = "source_uri or items is required"
ITEMS_WITH_SOURCE_URI = (
    "items reads each document as current and whole or by its own range; send {names} on "
    "a single-document call"
)
FRESH_PAST_TIME = "`fresh` reads the source now; send it without `known_as_of` or `revision`"
Key = tuple[str, str]  # (namespace, source_uri)
# What the continuation of a read at a past time counts on each form of its answer: the
# text's characters, or the passages of an earlier ingestion.
_PAST_UNITS: Mapping[str, Literal["chars", "passages"]] = {
    "exact": "chars",
    "identified": "passages",
}
# The fields a continuation of a read at a past time sends: without them it reads from
# the start.
_CONTINUATION = ("reply_offset", "reply_set", "reply_unit")


async def rolling_window(
    org: str, namespace: str, metadata: Mapping[str, Any]
) -> rolling.Rolling | None:
    """The window a document's copy is under (`rolling.document_rolling`): its
    `source_terms` stamp, or for an unstamped Drive copy its source's, the one its
    `source_name` names in `namespace`. The source is read only when the copy may be
    rolling (`rolling.may_be_rolling`); a failed read raises."""
    if not rolling.may_be_rolling(metadata):
        return None
    from server.knowledge.store import sources as source_store

    name = str(metadata.get("source_name") or "")
    src = await source_store.get_source(org, namespace, name) if name else None
    return rolling.document_rolling(metadata, src)


async def document_tally(org: str, namespace: str) -> tuple[int, datetime | None]:
    """How many current documents the namespace holds, and the newest ingest."""
    from server.knowledge.store import documents as documents_repo

    return await documents_repo.current_document_tally(org, namespace)


async def document_counts_by_writer(
    org: str, namespace: str, *, not_by: Sequence[str]
) -> tuple[int, int]:
    """How many current documents the namespace holds, and how many of them no actor in
    `not_by` wrote."""
    from server.knowledge.store import documents as documents_repo

    return await documents_repo.current_document_counts_by_writer(org, namespace, not_by=not_by)


async def shared_document_count(org: str, namespace: str) -> int:
    """How many current documents of the namespace are written for no one user."""
    from server.knowledge.store import documents as documents_repo

    return await documents_repo.shared_document_count(org, namespace)


async def own_document_counts(org: str, namespace: str) -> tuple[int, int]:
    """How many current documents the namespace itself holds that the request reads, and
    how many of them carry no removal entry, which every reader of it reads."""
    from server.knowledge.store import documents as documents_repo

    return await documents_repo.own_document_counts(org, namespace)


async def has_shared_document(org: str, namespace: str) -> bool:
    """Whether the namespace holds a current document written for no one user."""
    from server.knowledge.store import documents as documents_repo

    return await documents_repo.shared_document_exists(org, namespace)


async def document_heads(
    org: str, namespace: str, source_uris: list[str]
) -> dict[str, DocumentHead]:
    """Each live document's row version, stored `content_sha256`, user and revision,
    read where its last write is and without its title or text; a source with no live
    document is absent, and so is a document a read leaves out: a copy of an assigned
    source nobody verified within the bound, a document of a native source withheld
    past its deletion bound, or one whose newest row the label condition leaves out
    (`documents.label_hidden`), which answers as missing, as `knowledge.get` answers it."""
    from server.knowledge.store import documents as documents_repo

    heads = await served_heads(org, namespace, source_uris)
    hidden = await documents_repo.label_hidden(org, namespace, list(source_uris), own_write=True)
    return {uri: head for uri, head in heads.items() if uri not in hidden}


async def document_heads_split(
    org: str, namespace: str, source_uris: list[str], *, noted: bool = False
) -> tuple[dict[str, DocumentHead], set[str]]:
    """The live heads among `source_uris` of `namespace`, a target, as `document_heads`
    reads them, and apart from them the sources the label condition hides, each judged by
    its rows under the target and under its derived shadow (`documents.label_split`): a
    read that names its targets, as stewardship does, leaves a hidden one out as one it
    holds nothing for, never as a missing one, after the document is deleted, moved or
    stored in the shadow too. A head is served only when the condition keeps its own row.

    `noted`, for a call whose audit row names its targets' addresses (a stewardship
    assign or review): each row the condition keeps of those a source is judged by is
    noted for the request's audit rows that name its address (`audit_label.note`), so the
    audit row is listed only to the readers of its label."""
    from server.knowledge.store import documents as documents_repo

    heads = await served_heads(org, namespace, source_uris)
    uris = list(source_uris)
    kept, hidden = await documents_repo.label_split(org, namespace, uris, own_write=True)
    if noted:
        _note_kept(org, kept)
    own = {uri for uri, rows in kept.items() if any(r["namespace"] == namespace for r in rows)}
    return {uri: head for uri, head in heads.items() if uri in own}, hidden


async def note_documents(org: str, namespace: str, source_uris: list[str]) -> None:
    """The note of `document_heads_split` with `noted`, with no head read: for a call
    whose audit row names the addresses and that reads none of their heads (a stewardship
    assign that finds nothing stored and changes nothing)."""
    from server.knowledge.store import documents as documents_repo

    kept, _ = await documents_repo.label_split(org, namespace, source_uris, own_write=True)
    _note_kept(org, kept)


def _note_kept(org: str, kept: Mapping[str, Sequence[dict[str, Any]]]) -> None:
    """Note each row of `kept`, by address, each under its own name, for the request's
    audit rows that name its address."""
    for uri, rows in kept.items():
        for row in rows:
            audit_label.note({**row, "org": org, "source_uri": uri})


async def served_heads(org: str, namespace: str, source_uris: list[str]) -> dict[str, DocumentHead]:
    """The live heads among `source_uris` of `namespace` no copy or native source rule
    withholds, read without a title or a text, before any label is judged: a caller that
    judges no label reads every head, one the label condition hides from it included."""
    from server.knowledge.store import documents as documents_repo

    served = await copy_freshness.served(org, namespace, source_uris)
    return await documents_repo.document_heads(org, namespace, served, own_write=True)


async def document_counts(org: str, namespaces: list[str]) -> dict[str, int]:
    """Current document metadata counts for namespaces the caller already authorized."""
    from server.core.ch import own_write_reads
    from server.knowledge.store import documents as documents_repo

    with own_write_reads():
        return await documents_repo.current_document_counts(org, namespaces)


# ============================================================
# knowledge.list — paginated curation listing
# ============================================================


async def ordinary_source_uris(org: str, namespace: str, uris: set[str]) -> set[str]:
    """Currently live ordinary sources in a namespace already authorized by the caller."""
    from server.core.ch import sequential_reads
    from server.knowledge.store.documents import ordinary_live_source_uris

    served = await copy_freshness.served(org, namespace, sorted(uris))
    with sequential_reads():
        return await ordinary_live_source_uris(org, namespace, served)


@dataclass(frozen=True)
class ListRequest:
    input: KnowledgeListInput
    namespaces: tuple[str, ...]
    cursor: Position | None
    # The `repo` filter's repository; `repo_unknown` when `repo` names none the caller
    # reads (the namespaces are then empty).
    repo_id: str = ""
    repo_unknown: bool = False
    stale_after: StaleBound | None = None  # the stale_since order's cursor
    # `has_open_draft` and `my_drafts`, resolved; None when neither is sent
    drafts: drafts.ListSelection | None = None
    # With `protected`: the review rules of `namespaces`, whose prefixes the filter keeps
    rules: Mapping[str, ReviewRules] | None = None

    def protected_term(self, params: dict[str, Any]) -> str:
        """The `protected` filter's term over the listed namespaces' prefixes; '' without
        the filter."""
        from server.knowledge.store import documents as documents_repo

        if self.rules is None:
            return ""
        pairs = [(ns, p.prefix) for ns, r in self.rules.items() for p in r.protected_prefixes]
        return documents_repo.protected_term(params, pairs)

    def under_prefix(self, namespace: str, uri: str) -> bool:
        """Whether a protected prefix of `namespace` covers `uri`: the `protected` filter's
        rule for a mirrored copy, which holds no protection of its own."""
        rules = (self.rules or {}).get(namespace, NO_RULES)
        return document_review.covering_prefix(uri, rules.protected_prefixes) is not None


async def resolve_list(input: KnowledgeListInput) -> ListRequest:
    """Resolve authorized namespaces and the bound cursor before composing read plans.
    `protected` reads the namespaces' rules here, refusing 503 `rules_unread` when it
    cannot: a list of the documents agents must not write never leaves a prefix out."""
    date_range(input.since, input.until)  # refuses `until` earlier than `since`
    list_living.refuse_unpaired(input)
    list_living.refuse_bad_rests_on(input)
    input = input.model_copy(deep=True)
    repo_id, namespaces = "", []
    if input.repo:
        ref = await readable_repo(input.org, input.repo)
        if ref is None:
            return ListRequest(input, (), None, repo_unknown=True)
        repo_id = ref.repo_id
        namespaces = await marks_read.repo_namespaces(input.org, repo_id, op="knowledge.list")
    else:
        namespaces = await readable_namespaces(input.org, input.namespace, input.namespaces)
    selection = await drafts.list_selection(
        input.org, namespaces, has_open_draft=input.has_open_draft, my_drafts=input.my_drafts
    )
    rules = await document_rules.rules_for_many(input.org, namespaces) if input.protected else None
    request = ListRequest(input, tuple(namespaces), None, repo_id, drafts=selection, rules=rules)
    if not input.cursor:
        return request
    if input.order == list_living.STALE_SINCE:
        after = _stale_position(input.cursor, input.org, namespaces, repo_id)
        return replace(request, stale_after=after)
    cursor = _list_position(input.cursor, input.org, namespaces, input.order, repo_id)
    return replace(request, cursor=cursor)


@dataclass(frozen=True)
class ListFacts:
    """What the rows of a list page carry beside their columns: the ordinary rows'
    (`list_facts`), and the topics of the page's transcripts (`_list_topics`)."""

    # what the live rows' parse records add to them (`list_parses`)
    parsed: document_parses.PageParses = field(default_factory=document_parses.PageParses)
    # the live document that replaces a row
    replaced_by: Mapping[Key, ServedReplacer] = field(default_factory=dict)
    # namespace -> its review rules, whose prefixes cover rows and word an agent's notes
    rules: Mapping[str, ReviewRules] = field(default_factory=dict)
    # with a draft filter: the drafts the list answers
    drafts: Sequence[DraftOut] = ()
    # the topic of each transcript row whose turn map names one, by its listed address
    topics: Mapping[Key, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _ListRenderer:
    request: ListRequest
    facts: ListFacts = field(default_factory=ListFacts)
    living: Living | None = None
    stale_cursor: str | None = None  # the stale_since order's cursor past the page
    # The held set of each namespace of the page the caller administers; None when the
    # rows carry no hold fields.
    held: Mapping[str, HeldSet] | None = None

    def render(
        self,
        ordinary: list[DocumentListRow],
        mirrored: list[DocumentListRow],
        stop: Position | None = None,
    ) -> KnowledgeListOutput:
        """The page of `ordinary` and `mirrored` rows; with `stop`, where the mirror was
        read down to (`source_listing.Listing`), a short page continues from there."""
        request, short = self.request, self.stale_cursor
        if stop is not None:
            input = request.input
            short = _cursor_at(
                stop, input.org, list(request.namespaces), input.order, request.repo_id
            )
        output = _list_output(
            self.selected(ordinary, mirrored, stop), request, self.facts, self.living, short
        )
        if self.held is not None:
            for r in output.rows:
                r.on_hold, r.hold_ids = legal_holds.document_hold_fields(
                    self.held.get(r.namespace), r.source_uri, r.tags or ()
                )
        return output

    def selected(
        self,
        ordinary: list[DocumentListRow],
        mirrored: list[DocumentListRow],
        stop: Position | None = None,
    ) -> list[DocumentListRow]:
        order = self.request.input.order

        def position(row: DocumentListRow) -> Position:
            return list_order.position(order, row, row["namespace"], row["source_uri"])

        raw_rows = list(ordinary)
        if mirrored:
            families = {(row["namespace"], row["source_uri"]) for row in ordinary}
            raw_rows.extend(
                row for row in mirrored if (row["namespace"], row["source_uri"]) not in families
            )
            # Two pages already in the list's order, merged by the position each was
            # read in.
            raw_rows.sort(key=position, reverse=True)
            raw_rows = raw_rows[: self.request.input.limit + 1]
        if stop is not None:
            # No mirrored copy below `stop` was read: the page ends there.
            raw_rows = [row for row in raw_rows if position(row) >= stop]
        return raw_rows


@dataclass
class CheckedList:
    output: KnowledgeListOutput
    proofs: ListProofs | None
    marked: bool
    _renderer: _ListRenderer
    _ordinary: list[DocumentListRow]
    lost: bool = False
    _failed: bool = field(default=False, init=False)
    _checking: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def _fallback(self) -> KnowledgeListOutput:
        if self._failed:
            raise LostCorpus()
        if self.proofs is not None:
            source_publication.discard(self.proofs)
            self.proofs, self.lost = None, True
            try:
                self.output = self._renderer.render(self._ordinary, [])
            except BaseException:
                self._failed = True
                raise
        return self.output

    async def ordinary(self) -> KnowledgeListOutput:
        async with self._checking:
            with private_work() if self.marked else nullcontext():
                return self._fallback()

    async def current(self) -> KnowledgeListOutput:
        """Return the renewed page or one complete ordinary page with its own cursor."""
        async with self._checking:
            with private_work() if self.marked else nullcontext():
                if self._failed:
                    raise LostCorpus()
                if self.proofs is not None:
                    try:
                        await self.proofs.check()
                    except LostCorpus:
                        return self._fallback()
                return self.output


async def handle_knowledge_list(input: KnowledgeListInput) -> KnowledgeListOutput:
    output = await _knowledge_list(input)
    await field_masking.mask_list(input.org, output)
    return output


async def _knowledge_list(input: KnowledgeListInput) -> KnowledgeListOutput:
    fault = list_filters.combination_fault(_set_fields(input))
    if fault is not None:
        raise ValidationError(
            list_filters.combination_message(*fault),
            reason="filter_combination",
            fields=list(fault),
        )
    if input.deleted_only:
        from server.knowledge.app import deleted_documents  # it imports this module

        return await deleted_documents.list_deleted(input)
    if input.delimiter is not None:
        from server.knowledge.app import list_directory

        listed = await list_directory.list_directory(input)
        await legal_holds.fill_document_rows(input.org, listed.rows)
        return listed
    checked = await checked_knowledge_list(input)
    source_publication.retain(checked.proofs)
    return checked.output


def _set_fields(input: KnowledgeListInput) -> frozenset[str]:
    """The request's fields that hold a value other than their default: an `order` sent
    as the default is not a filter."""
    fields = type(input).model_fields
    return frozenset(
        name
        for name in input.model_fields_set
        if getattr(input, name) != fields[name].get_default(call_default_factory=True)
    )


async def checked_knowledge_list(input: KnowledgeListInput) -> CheckedList:
    from server.knowledge.app import source_access

    request = await resolve_list(input)
    # A stale, `mine`, `rests_on`, hidden-text or drafts list lists the namespaces' own
    # documents: no mirrored leg (a mirrored copy holds no drafts and links no decision).
    if (
        input.stale
        or input.mine
        or input.rests_on
        or list_living.hidden_filters(input)
        or input.has_open_draft
        or input.my_drafts
    ):
        return await run_checked_list(request, ReadPlan(input.org))
    plan = await source_access.prepare(input.org, list(request.namespaces))
    return await run_checked_list(request, plan)


async def run_checked_list(
    request: ListRequest, plan: ReadPlan, *, living: bool = True
) -> CheckedList:
    """The checked list `request` asks for under `plan`. `living` False reads none of the
    rows' living fields (where the text is changed, marks, stewards, `checked`): for an
    in-process caller that serves none of them."""
    from server.core.ch import own_write_reads
    from server.knowledge.app import source_listing

    input = request.input
    if input.org != plan.org:
        raise ValueError("document read scope changed")
    # Whatever the mirror plan does: the copies of an assigned source nobody verified
    # within the bound, and the documents of a native source withheld past its deletion
    # bound, are left out of the namespaces' own documents.
    withheld = await copy_freshness.withheld(input.org, request.namespaces)
    selection = await list_living.select(
        input, request.namespaces, repo_id=request.repo_id, unknown=request.repo_unknown
    )
    if request.drafts is not None:
        selection = replace(selection, drafts=partial(request.drafts.term, input.org))
    if request.rules is not None:
        selection = replace(selection, protected=request.protected_term)
    with private_work() if plan.marked else nullcontext():
        with own_write_reads():  # a document added a call ago
            ordinary, stale_cursor = await _ordinary_rows(request, selection, withheld)
            facts = await list_facts(
                input.org,
                ordinary,
                request.namespaces,
                request.drafts,
                input.uri_prefix,
                rules=request.rules,
            )
        proofs, mirrored, stop = None, [], None
        if plan.marked:
            listing = await source_listing.collect(
                plan,
                input,
                namespaces=list(request.namespaces),
                cursor=request.cursor,
                covered=request.under_prefix if request.rules is not None else None,
            )
            mirrored, stop = listing.rows, listing.stop
            proofs = listing.proofs if listing.proofs.mirrored else None
        renderer = _ListRenderer(request, facts, stale_cursor=stale_cursor)
        merged = renderer.selected(ordinary, mirrored, stop)
        # The page's rows, and those of the ordinary page a lost mirror falls back to.
        topics = await _list_topics(input.org, [*merged, *ordinary[: input.limit]])
        renderer = replace(renderer, facts=replace(facts, topics=topics))
        if living:
            served = _servable(ordinary, merged, input.limit)
            # The page's namespaces, and those of the ordinary page a lost mirror falls
            # back to: at most one admin check and one held set each.
            places = [r["namespace"] for r in (*merged, *ordinary[: input.limit])]
            renderer = replace(
                renderer,
                living=await list_living.read_living(input.org, served, selection),
                held=await legal_holds.admin_held_sets(input.org, places),
            )
        if proofs is not None:
            mirrored_rows = {id(row) for row in mirrored}
            proofs = proofs.selected(
                {
                    (row["namespace"], row["source_uri"])
                    for row in merged
                    if id(row) in mirrored_rows
                }
            )
            if not proofs.mirrored:
                proofs = None
        output = renderer.render(ordinary, mirrored, stop)
        lost = False
        if proofs is not None:
            try:
                await proofs.check()
            except LostCorpus:
                proofs, lost = None, True
                output = renderer.render(ordinary, [])
        return CheckedList(output, proofs, plan.marked, renderer, ordinary, lost=lost)


async def _list_topics(org: str, rows: Sequence[DocumentListRow]) -> dict[Key, str]:
    """The topic of each transcript among `rows` whose turn map names one, by its listed
    address, read from the map of the row's revision where it is stored (a source's copy
    in its mirror). One read for the page; none without a transcript row. A failed read
    lists no topic, and `degraded` names `knowledge.list: topics_unread`."""
    from server.knowledge.store import discussion_turns

    wanted: dict[Key, tuple[str, str, int]] = {}
    for r in rows:
        fmt = r.get("stored_format", r.get("ingested_format"))
        if fmt == "transcript" and "revision" in r:
            key = (r["namespace"], r["source_uri"])
            wanted[key] = (*r.get("stored_at", key), r["revision"])
    if not wanted:
        return {}
    try:
        found = await discussion_turns.topics(org, list(wanted.values()))
    except Exception as e:  # noqa: BLE001 — a topic is a label: a failed read must not fail the list
        degradations.partial("knowledge.list", "topics_unread", error_summary(e))
        return {}
    return {key: found[at] for key, at in wanted.items() if at in found}


def _servable(
    ordinary: list[DocumentListRow], merged: list[DocumentListRow], limit: int
) -> list[DocumentListRow]:
    """The rows a page of `limit` can serve: the merged page's, and the namespaces' own
    page's, served in its place when the mirrored leg is lost."""
    own = ordinary[:limit]
    listed = {id(row) for row in own}
    return [*own, *(row for row in merged[:limit] if id(row) not in listed)]


async def _ordinary_rows(
    request: ListRequest, selection: Selection, withheld: Withheld
) -> tuple[list[DocumentListRow], str | None]:
    """The namespaces' own rows of the page (one more than `limit` by time), and for the
    stale_since order the cursor past them."""
    # served: hidden_text.served — `list_entries` cuts each preview (`hidden_text.preview`)
    from server.knowledge.store import documents as documents_repo

    input, namespaces = request.input, list(request.namespaces)
    if selection.nothing:
        return [], None
    if input.order == list_living.STALE_SINCE:
        addresses, cursor = await list_living.stale_since_page(
            input,
            namespaces,
            selection,
            after=request.stale_after,
            withheld=withheld,
            scope=_cursor_scope(input.org, namespaces, list_living.STALE_SINCE, request.repo_id),
        )
        at = await documents_repo.list_rows_at(
            input.org, addresses, include_superseded=input.include_superseded
        )
        return list_living.in_order(at, addresses), cursor
    rows = await documents_repo.list_with_chunk_counts(
        input.org,
        namespaces,
        include_superseded=input.include_superseded,
        tag_filter=list_tag_filter(input.tags, every=input.tags_every),
        tags_none=input.tags_none,
        dated=date_range(input.since, input.until),
        uri_prefixes=list(input.uri_prefix) if input.uri_prefix else None,
        uri_contains=input.uri_contains,
        order=input.order,
        cursor=request.cursor,
        limit=input.limit + 1,
        exclude_replaced=input.exclude_replaced,
        exclude=selection.exclude(input.org, namespaces, withheld.sql),
        property_equals=input.property_equals,
        hidden=list_living.hidden_filters(input),
    )
    return rows, None


async def list_facts(
    org: str,
    rows: list[DocumentListRow],
    namespaces: Sequence[str],
    selection: drafts.ListSelection | None = None,
    uri_prefixes: Sequence[str] = (),
    *,
    rules: Mapping[str, ReviewRules] | None = None,
) -> ListFacts:
    """What the parse records of the live rows of `rows` add to them (`list_parses`),
    each row's replacer, the review rules of `namespaces` (`rules` when the request read
    them) and, with a draft filter, the drafts it lists under `uri_prefixes`, in
    concurrent reads."""
    parsed, replacers, read, listed = await asyncio.gather(
        list_parses(org, rows),
        links_read.replacers(org, [(r["namespace"], r["source_uri"]) for r in rows]),
        (
            document_rules.rules_for_reader(org, namespaces, op="knowledge.list")
            if rules is None
            else asyncio.sleep(0, rules)
        ),
        selection.drafts(org, uri_prefixes) if selection is not None else asyncio.sleep(0, []),
    )
    return ListFacts(parsed, replacers, read, listed)


async def list_parses(org: str, rows: list[DocumentListRow]) -> document_parses.PageParses:
    """What the parse records of the live rows of `rows` add to them, read whatever
    `fields` names (`_LIST_WHEN_SET`): the anchor warning counts, of the warnings each
    outline serves the caller, and the properties."""
    live = [r for r in rows if r["superseded_at"] is None]
    heads = {(r["namespace"], r["source_uri"]): (r["content_sha256"], r["version"]) for r in live}
    parsed = await document_parses.page_parses(org, heads, warnings=True)
    return await anchor_views.warning_counts(org, parsed)


def _list_output(
    raw_rows: list[DocumentListRow],
    request: ListRequest,
    facts: ListFacts,
    living: Living | None = None,
    short_cursor: str | None = None,
) -> KnowledgeListOutput:
    """The answer for `raw_rows` (one more than a page by time); a page no longer than
    the limit continues from `short_cursor` (a stale_since page's cursor, or where the
    mirror was read down to)."""
    input = request.input
    page = raw_rows[: input.limit]
    next_cursor = short_cursor
    if page and len(raw_rows) > input.limit:
        next_cursor = _list_cursor(
            page[-1], input.org, list(request.namespaces), input.order, request.repo_id
        )
    keys = [list_living.stored_at(r) for r in page]
    output = KnowledgeListOutput(
        rows=list_entries(page, input, facts, living),
        next_cursor=next_cursor,
        checked=living.checked(keys) if living is not None else [],
        mine_note=living.selection.mine_note if living is not None else "",
        drafts=list(facts.drafts),
    )
    if input.order != list_living.STALE_SINCE:
        output._row_cursor = lambda i: _list_cursor(
            page[i], input.org, list(request.namespaces), input.order, request.repo_id
        )
    return output


def list_resume(args: Mapping[str, Any], out: KnowledgeListOutput, kept: int) -> NextCall | None:
    """The `knowledge.list` call that reads the rows after the first `kept` of `out`, for a
    reply cut to its budget; None when the rows have no cursor or none was kept."""
    if out._row_cursor is None or kept < 1:
        return None
    return NextCall(op="knowledge.list", arguments={**args, "cursor": out._row_cursor(kept - 1)})


def list_entries(
    page: list[DocumentListRow],
    input: KnowledgeListInput,
    facts: ListFacts,
    living: Living | None = None,
) -> list[_KnowledgeListEntry]:
    """The answer rows of `page`, in its order, each kept to the fields `input` names, with
    what `facts` (`list_facts`) adds to them and what `living` read of their marks."""
    served = [source_fields.served(r.get("source_link"), r.get("source_modified_at")) for r in page]
    rows = [
        _KnowledgeListEntry(
            namespace=r["namespace"],
            source_uri=r["source_uri"],
            title=r["title"] or "",
            source_class=fenced_class(r["source_class"]),
            topic=facts.topics.get((r["namespace"], r["source_uri"]), ""),
            description=r.get("description") or "",
            tags=list(r["tags"]),
            ingested_at=r["ingested_at"],
            chunk_count=int(r["chunk_count"]),
            superseded=r["superseded_at"] is not None,
            has_blob=bool(r.get("blob_path") or ""),
            blob_size=int(r.get("blob_size") or 0),
            blob_content_type=r.get("blob_content_type") or "",
            original_filename=r.get("original_filename") or "",
            **_hidden_fields(r),
            source_link=link,
            source_modified_at=date,
            anchor_warnings=facts.parsed.anchor_warnings.get((r["namespace"], r["source_uri"]), 0),
            decision_warnings=facts.parsed.decision_warnings.get(
                (r["namespace"], r["source_uri"]), 0
            ),
            properties=facts.parsed.properties.get((r["namespace"], r["source_uri"])),
            replaced_by=links_read.replaced_by_out(
                facts.replaced_by.get((r["namespace"], r["source_uri"]))
            ),
            **(living.fields(r, facts.rules) if living is not None else {}),
            **_row_protection(r, facts.rules.get(r["namespace"], NO_RULES)),
        )
        for r, (link, date) in zip(page, served, strict=True)
    ]
    for row, r in zip(rows, page, strict=True):
        row._receipt = ReceiptedDocument(
            *list_living.stored_at(r), r.get("revision", 0), r.get("source_id", "")
        )
    return projected(rows, input.fields)


def projected(
    rows: list[_KnowledgeListEntry], fields: list[str] | None
) -> list[_KnowledgeListEntry]:
    """`rows`, each kept to the caller's `fields` and the fields that ride when set."""
    keep = _resolve_projection(_KnowledgeListEntry, fields, always=_LIST_ALWAYS)
    if keep is not None:
        for e in rows:
            e._projection = keep | {
                f for f, unset in _LIST_WHEN_SET.items() if getattr(e, f) not in (None, unset)
            }
    return rows


def _hidden_fields(r: DocumentListRow) -> dict[str, Any]:
    """A list row's preview, cut at the first passage its text hides from readers, and its
    hidden-text fields. The spans are not verified: a list reads no text past the
    preview."""
    hidden_json = r.get("hidden_json") or ""
    spans = hidden_text.spans_of(hidden_json)
    visible = r.get("hidden_visible") or []
    reviewed_by = r.get("hidden_visible_by") or ""
    checked_format = hidden_text.rendering_of(
        r.get("format") or "", {"ingested_format": r.get("ingested_format") or ""}
    )
    reviewed = r.get("hidden_reviewed") or []
    return {
        "content_preview": hidden_text.preview(
            r.get("content_preview") or "", hidden_json, visible
        ).strip(),
        "hidden_checked": bool(r.get("hidden_checked")) if checked_format else None,
        "holds_hidden_text": any(s.reason in hidden_text.DETECTED for s in spans),
        "hidden_new_since_review": bool(reviewed_by)
        and bool(hidden_text.new_since_review(spans, reviewed)),
        "hidden_reviewed_by": reviewed_by,
    }


def _row_protection(row: DocumentListRow, rules: ReviewRules) -> dict[str, Any]:
    """A list row's protection fields, none for a document no one protected and no
    prefix covers; a mirrored copy's row stores no protection of its own."""
    by = row.get("protected_by") or ""
    covering = document_review.covering_prefix(row["source_uri"], rules.protected_prefixes)
    if not by and covering is None:
        return {}
    return {
        "protected": True,
        "protected_by": by,
        "protected_at": row.get("protected_at"),
        "protected_prefix": covering.prefix if covering is not None else None,
    }


def _list_cursor(
    last: DocumentListRow,
    org: str,
    namespaces: list[str],
    order: str = "ingested",
    repo_id: str = "",
) -> str:
    """Position after `last` in a list in `order`. By write time: the plain `<ts>|<uri>`
    cursor for one namespace, else a bound one; a build without `order` issues and reads
    both. By date: a bound one for any number of namespaces, whose scope names the
    order. A `repo` list's is bound to the repository (`_cursor_scope`)."""
    at: datetime = cast("dict[str, Any]", last)[list_order.keys(order)[0]]
    return _cursor_at((at, last["namespace"], last["source_uri"]), org, namespaces, order, repo_id)


def _cursor_at(
    position: Position, org: str, namespaces: list[str], order: str, repo_id: str = ""
) -> str:
    """`_list_cursor` of the row at `position`."""
    at, namespace, uri = position
    if order == "ingested" and len(namespaces) == 1 and not repo_id:
        return encode_cursor(at, uri)
    return encode_bound_cursor(
        _cursor_scope(org, namespaces, order, repo_id), at, json.dumps([namespace, uri])
    )


def _list_position(
    cursor: str, org: str, namespaces: list[str], order: str = "ingested", repo_id: str = ""
) -> Position:
    """`_list_cursor` read back, for the same namespaces and `order`. A cursor made under
    another order names a place in another list: it is refused as that, never read as a
    place in this one. A cursor that names no order is one by write time."""
    try:
        return _read_cursor(cursor, org, namespaces, order, repo_id)
    except ValidationError:
        _refuse_other_order(cursor, org, namespaces, order, repo_id)
        raise


def _stale_position(cursor: str, org: str, namespaces: list[str], repo_id: str) -> StaleBound:
    """A stale_since cursor read back, refused as `_list_position` refuses one."""
    try:
        return _read_stale_cursor(cursor, org, namespaces, repo_id)
    except ValidationError:
        _refuse_other_order(cursor, org, namespaces, list_living.STALE_SINCE, repo_id)
        raise


def _refuse_other_order(
    cursor: str, org: str, namespaces: list[str], order: str, repo_id: str
) -> None:
    """CURSOR_ORDER_CHANGED when `cursor` reads back under another order of this list."""
    if any(_reads_in(cursor, org, namespaces, o, repo_id) for o in _ORDERS if o != order):
        raise CursorOrderChangedError("Start again without a cursor to change the order.")


def list_cursor_reads(cursor: str, org: str, namespaces: list[str]) -> bool:
    """Whether `cursor` is one of a list of these namespaces, in any order."""
    return any(_reads_in(cursor, org, namespaces, order) for order in _ORDERS)


def _reads_in(cursor: str, org: str, namespaces: list[str], order: str, repo_id: str = "") -> bool:
    """Whether `cursor` reads back as one of this list in `order`."""
    with suppress(ValidationError):
        if order == list_living.STALE_SINCE:
            _read_stale_cursor(cursor, org, namespaces, repo_id)
        else:
            _read_cursor(cursor, org, namespaces, order, repo_id)
        return True
    return False


def _read_cursor(
    cursor: str, org: str, namespaces: list[str], order: str, repo_id: str = ""
) -> Position:
    if order == "ingested" and len(namespaces) == 1 and not repo_id:
        at, uri = decode_cursor(cursor)
        return at, namespaces[0], uri
    at, extra = decode_bound_cursor(cursor, _cursor_scope(org, namespaces, order, repo_id))
    namespace, uri = json.loads(extra)
    return at, namespace, uri


def _read_stale_cursor(cursor: str, org: str, namespaces: list[str], repo_id: str) -> StaleBound:
    scope = _cursor_scope(org, namespaces, list_living.STALE_SINCE, repo_id)
    return list_living.read_stale_cursor(cursor, scope)


def _cursor_scope(org: str, namespaces: list[str], order: str, repo_id: str = "") -> list[str]:
    """What a bound cursor holds for: the op, in its order when that is not the default,
    the org, and the namespaces listed or, for a `repo` list, the repository. A `repo`
    list derives and gates its namespaces again on every page, so its cursor holds while
    they change."""
    op = "knowledge.list" if order == "ingested" else f"knowledge.list:{order}"
    if repo_id:
        return [f"{op}:repo", org, repo_id]
    return [op, org, *sorted(namespaces)]


async def handle_knowledge_outline(input: KnowledgeOutlineInput) -> KnowledgeOutlineOutput:
    """A document's current admitted sections, including chunks awaiting embedding; the
    chunks whose text the original hid are left out unless a person asked for them."""
    # served: hidden_text.served
    from server.core.ch import own_write_reads
    from server.knowledge.app import source_access, source_documents
    from server.knowledge.store import chunks as knowledge_repo
    from server.knowledge.store import documents as documents_repo

    if input.include_hidden:  # before any read
        document_rules.require_person("include_hidden")
    plan = await source_access.prepare(input.org, [input.namespace])
    doc = None
    # A withheld document is not read: the outline goes on as for an address that holds
    # nothing.
    if not await copy_freshness.hidden(input.org, input.namespace, input.source_uri):
        with own_write_reads():
            doc = await documents_repo.get_one(input.org, input.namespace, input.source_uri)
    if doc is not None and not await label_scope.admits_row(input.org, input.namespace, doc):
        doc = None
    if doc is not None:
        listed, anchors, marks = await asyncio.gather(
            knowledge_repo.list_for_doc(
                input.org,
                input.namespace,
                input.source_uri,
                embedding_model=get_embedder().model_name,
            ),
            anchor_views.read(doc),
            _outline_marks(doc),
        )
        rows, _ = await pg_serving.keep_served(input.org, listed)
        shown = [r for r in rows if input.include_hidden or not r.hidden]
        chunks = [_outline_chunk(r.chunk_idx, r.content, r.chunk_metadata) for r in shown]
        labels = {r.chunk_idx: r.hidden_reason for r in shown if r.hidden_reason}
        output = _outline_output(input, doc.title or "", doc.source_class, chunks, labels)
        output.hidden_omitted = len(rows) - len(shown)
        output = await anchor_views.outline(output, doc, chunks, anchors, marks)
        await field_masking.mask_outline(input.org, output, (doc.namespace, doc.source_uri))
        return output
    if not plan.marked:
        return KnowledgeOutlineOutput(found=False, source_uri=input.source_uri)
    checked = await source_documents.get(plan, input.namespace, input.source_uri)
    if checked is None:
        return KnowledgeOutlineOutput(found=False, source_uri=input.source_uri)
    admitted = await source_documents.chunks(plan, checked, model=get_embedder().model_name)
    if admitted is None:
        return KnowledgeOutlineOutput(found=False, source_uri=input.source_uri)
    kept = [item for item in admitted if input.include_hidden or not item.row["hidden"]]
    chunks = [
        _outline_chunk(
            int(item.admitted.candidate["chunk_idx"]),
            str(item.row["content"] or ""),
            str(item.row["chunk_metadata"] or "{}"),
        )
        for item in kept
    ]
    labels = {
        int(item.admitted.candidate["chunk_idx"]): str(item.row["hidden_reason"])
        for item in kept
        if item.row["hidden_reason"]
    }
    from server.knowledge.app.source_search_proofs import SearchProofs

    output = _outline_output(
        input, checked.row.title or "", checked.row.source_class, chunks, labels
    )
    output.hidden_omitted = len(admitted) - len(kept)
    await field_masking.mask_outline(
        input.org, output, (checked.row.namespace, checked.row.source_uri)
    )
    source_publication.retain_document(plan, checked)
    source_publication.retain(
        SearchProofs(
            plan,
            get_embedder().model_name,
            tuple(item.admitted for item in admitted),
            embedded_only=False,
        )
    )
    return output


async def _outline_marks(doc: DocumentRow) -> list[tuple[str, MarkOut]]:
    """The open marks of the live `doc` as served to the caller, each with its section
    key; none when the read failed, after a degradation note."""
    key = (doc.namespace, doc.source_uri)
    try:
        page = await marks_read.marks_for(doc.org, [key], tracking=False)
    except Exception as e:  # noqa: BLE001 — a failed marks read leaves the marks out, never fails the outline
        degradations.partial("knowledge.outline", "marks_unread", error_summary(e))
        return []
    served = marks_read.served(page)[key]
    if not served.marks:
        return []
    owner = text_owner_of(doc, uri=doc.source_uri, repo_names=page.names)
    verdicts = await document_rules.read_verdicts(
        doc.org,
        [ReaderDoc(doc.namespace, doc.source_uri, owner.kind, doc.protected_by)],
        actor=document_rules.review_actor(),
        op="knowledge.outline",
    )
    mode = mark_notes.write_mode(owner, verdicts.get(key, "publish"))
    # Over MCP the notes name a copied path by its field, which the reply fences.
    fenced = current_budget().fences_copied_text
    noted = as_noted(owner, fenced_class(doc.source_class), fenced=fenced)
    outs = marks_read.mark_outs(served, owner=noted, mode=mode)
    return [(m.section_key, out) for m, out in zip(served.marks, outs, strict=True)]


def _outline_chunk(idx: int, content: str, metadata: str) -> Chunk:
    meta = read_structure(metadata)
    return Chunk(
        idx=idx,
        text=content,
        section_path=meta.section_path,
        section_depth=meta.section_depth,
        section_idx=meta.section_idx,
        char_start=meta.char_start,
    )


def _outline_output(
    input: KnowledgeOutlineInput,
    title: str,
    source_class: str,
    chunks: list[Chunk],
    labels: Mapping[int, str],
) -> KnowledgeOutlineOutput:
    """The outline of `chunks` of a document that stores `source_class`, named as the
    class its text is read by (`fenced_class`); in `section_content`, a chunk the original
    hid (`labels`: chunk index -> reason) is led by its label on a line of its own."""
    from server.knowledge.domain.chunking import outline

    by_idx = {c.idx: c for c in chunks}
    entries = [
        _OutlineEntry(
            path=e["path"],
            title=e["title"],
            depth=e["depth"],
            chunk_idxs=e["chunk_idxs"],
            chars=sum(len(by_idx[i].text) for i in e["chunk_idxs"] if i in by_idx),
        )
        for e in outline(chunks)
    ]
    section_content: str | None = None
    section_idxs: list[int] = []
    if input.section_path:
        want = tuple(input.section_path)
        for c in chunks:
            if c.section_path == want or (
                input.include_children and c.section_path[: len(want)] == want
            ):
                section_idxs.append(c.idx)
        if section_idxs:
            section_content = "\n\n".join(
                f"{hidden_text.label(labels[i])}\n{by_idx[i].text}"
                if i in labels
                else by_idx[i].text
                for i in section_idxs
            )
    return KnowledgeOutlineOutput(
        found=True,
        source_uri=input.source_uri,
        title=title,
        source_class=fenced_class(source_class),
        structured=bool(entries),
        chunk_count=len(chunks),
        sections=entries,
        section_content=section_content,
        section_chunk_idxs=section_idxs,
    )


async def handle_knowledge_get(input: KnowledgeGetInput) -> KnowledgeGetOutput:
    """Fetch an ordinary document or one current, admitted source copy, whole or the
    `chars` or `lines` asked, a page at a time past the reply budget (`_fit_page`); with
    `known_as_of` or `revision`, the namespace's own document as recorded then
    (`past_time.get_past`), paged the same way when that is its text, and a passage at a
    time when it is the passages of an earlier ingestion (`_fit_passages`). A meeting or
    chat document answers its `discussion`, with a page of turns when `include_turns`. The
    address of a catalogue card of the namespace the reader is shown answers the card
    (`catalog_fetch`); any other is a document's. A call that names `items` answers each
    as such a read (`fetch_items`). An entity address answers the entity record the
    reader may read there (`entity_fetch`). With `fresh`, each document served is read
    from its source too (`fresh_reads`)."""
    from server.knowledge.app import catalog_fetch, entity_fetch

    _check_call(input)
    keep = fetch_projection(input)
    if input.items is not None:
        return await _items_answer(input, keep)
    if parse_entity(input.source_uri) is not None:
        return await entity_fetch.fetch_entity(input, keep)
    address = catalog_fetch.card_of(input)
    # The card is read before its refused fields are checked: an address that names no
    # card the reader is shown is a document's, which takes them.
    card = await catalog_fetch.get(input, address) if address is not None else None
    if card is not None:
        await item_labels.label_answer(input.org, card, input.namespace)
        return _card_answer(card, input, keep)
    if input.include_hidden:  # before any read
        document_rules.require_person("include_hidden")
    past = input.known_as_of is not None or input.revision is not None
    check_document(input, past=past)
    if past:  # marks describe the document now: a read of the past carries none
        return await _past_answer(input, keep)
    if (alone := await _graph_alone(input, keep)) is not None:
        return alone
    return await _current_answer(input, keep)


async def _current_answer(
    input: KnowledgeGetInput, keep: frozenset[str] | None
) -> KnowledgeGetOutput:
    """Read the current document and the marks, rules and drafts that apply to it."""
    from server.knowledge.app import source_access

    key = (input.namespace, input.source_uri)
    persons = keep is None or "discussion" in keep  # a discussion left out looks up no person
    # Beside the row's read: the namespace's own document is the usual answer.
    marks_task = asyncio.create_task(_marks(input.org, key))
    rules_task = asyncio.create_task(
        document_rules.rules_for_reader(input.org, [input.namespace], op="knowledge.get")
    )
    drafts_task = asyncio.create_task(
        drafts.get_reads(
            input.org,
            input.namespace,
            input.source_uri,
            mine=input.draft == "mine",
            draft_id=input.draft_id,
        )
    )
    # The plan is awaited first even when the own document is found: it may mark the call
    # mirrored. Under Postgres the own read waits for it, so the two never hold connections
    # of the smaller pool (`pg_pool_max_size`) at once.
    own_task = None if pg.enabled() else asyncio.create_task(_ordinary_get_row(input))
    try:
        plan = await source_access.prepare(input.org, [input.namespace])
        own = await own_task if own_task is not None else await _ordinary_get_row(input)
        row, output, mirrored = await _fetched(input, plan, own)
        _price_turn_read(input, row)
        # A stale cursor is refused here, before any read the gather or `fresh` starts.
        start = discussion_hits.turns_start(row, input.turns_cursor) if row is not None else 0
        reads = None if mirrored else await _draft_reads(drafts_task)  # a copy holds none
        # The turn map is read beside the marks or the replacers, and a live document's
        # source evidence beside the marks, not after them.
        if row is not None and row.superseded_at is None:
            stored = (row.namespace, row.source_uri)  # a mirrored copy's marks are its own
            here = row.namespace == input.namespace
            page, rules, (output.discussion, turn_map), evidence, _, facets = await asyncio.gather(
                _page_marks(input.org, stored, marks_task if stored == key else None),
                _review_rules(input.org, row.namespace, rules_task if here else None),
                _discussion(input, row, start, persons=persons, cuts=output._hidden_cuts),
                _source_evidence(input, row, output.metadata or {}, mirrored=mirrored),
                _verify_own(input, row, output, mirrored),
                _facets(input, row, output),
            )
            output.synced_from, output.authority = evidence
            _without_machine_text(input, output, row, turn_map)  # before the marks' lines
            # judged and explained over the text the answer serves, its cut turns left out
            output.facets, output.facet_explain = facet_reads.item_facets(
                facets, row, output._hidden_cuts
            )
            _living(output, row, await _cut_hints(input.org, output, row, page), rules, reads)
        else:  # a deleted address names its replacer, as after a rename; it has no marks
            _drop(marks_task)
            _drop(rules_task)
            replacers, (output.discussion, turn_map), _ = await asyncio.gather(
                links_read.replacers(input.org, [key]),
                _discussion(input, row, start, persons=persons, cuts=output._hidden_cuts),
                _verify_own(input, row, output, mirrored),
            )
            _without_machine_text(input, output, row, turn_map)
            output.replaced_by = links_read.replaced_by_out(replacers.get(key))
        _price_person_read(input, output.discussion)
        if not mirrored:  # a mirrored copy holds no drafts
            await _drafts(input.org, output, row, reads)
        if row is not None and row.namespace == input.namespace:  # a mirrored copy is held by none
            await legal_holds.fill_document_rows(input.org, [output], namespace=row.namespace)
        if row is not None:  # from where the row is stored: a copy's mirror, a shadow
            await item_labels.label_answer(input.org, output, row.namespace)
        output._projection = keep  # before the graph and the page are measured
        output = await _fit_answer(input, row, output)
        # After the page, which it reads: `true` is shorter than `false`, so it still fits.
        output.machine_authored = item_labels.served_by_machine(output)
        return output
    finally:
        _drop(marks_task)
        _drop(rules_task)
        _drop(drafts_task)
        _drop(own_task)


async def _past_answer(input: KnowledgeGetInput, keep: frozenset[str] | None) -> KnowledgeGetOutput:
    """The namespace's own document as recorded at `known_as_of` or `revision`
    (`past_time.get_past`), projected to `keep`, paged by characters when that is its text
    and a passage at a time when it is the passages of an earlier ingestion. `links` and
    `explain` are named in `ignored_args`: links and facets are read as they stand now."""
    from server.knowledge.app import past_time

    output = await past_time.get_past(input)
    await item_labels.label_answer(input.org, output, input.namespace)
    # Only the namespace's own document is read at a past time; masked before it is paged.
    await field_masking.mask_document(input.org, output, (input.namespace, input.source_uri))
    ignored: list[str] = []
    if input.links is not None:
        ignored.append("links")
    if input.explain is not None:
        ignored.append("explain")
    if ignored:
        output.ignored_args = ignored
    output._projection = keep
    unit = _PAST_UNITS.get(output.as_recorded)
    if unit is not None and input.reply_unit not in (None, unit):
        # The document was written again between two pages and the answer changed
        # form: the continuation counts nothing of it, so the read starts again.
        output.set_changed = True
        input = input.model_copy(update=dict.fromkeys(_CONTINUATION))
    if unit == "chars":
        _fit_page(output, input)
    elif unit == "passages":
        _fit_passages(output, input)
    output.machine_authored = item_labels.served_by_machine(output)  # as a live read's
    return output


async def _fit_answer(
    input: KnowledgeGetInput, row: DocumentRow | None, output: KnowledgeGetOutput
) -> KnowledgeGetOutput:
    """`output` with the live `row`'s links when `input.links` asks for them (`_links`),
    masked (`field_masking.mask_document`), then paged (`_fit_page`): last, so the page is
    measured with every other field the answer carries and cut from the masked text."""
    if input.links is not None and row is not None and row.superseded_at is None:
        await _links(input, row, output)
    # A deleted address's drafts are the address's own.
    held = row if row is not None else input
    await field_masking.mask_document(input.org, output, (held.namespace, held.source_uri))
    _fit_page(output, input)
    return output


async def _links(input: KnowledgeGetInput, row: DocumentRow, output: KnowledgeGetOutput) -> None:
    """The served item's links in `output.graph`, as `input.links` asks
    (`item_links_read.read_links`), cut to what the reply budget leaves (`graph_room`).
    How the read served the request is noted first, so the graph is measured beside it:
    a depth served otherwise in `applied`, the options this build does not serve in
    `ignored_args` and the namespaces it leaves unread in `namespaces_unread_count`. With
    `links.derived`, the links the namespace's derived rules compute from the item join
    the graph (`links_derived.add`). The request is priced as the budget shape of the
    depth it walked (`item_links_read.budget_shape`), or as that of the derived rules'
    walk when they walk, unless the read noted a shape priced higher before it (`fresh`,
    or `persons` for a discussion whose participants it looked up), which it keeps."""
    walk = await item_links_read.read_links(input, row, call=_repeated(input))
    note_costlier_budget_shape("knowledge.get", item_links_read.budget_shape(walk))
    walk = await links_derived.add(input, walk)
    item_links_read.note_walk(output, walk, input)
    output.graph = item_links_read.answer_graph(walk, graph_room(output, input))


async def _graph_alone(
    input: KnowledgeGetInput, keep: frozenset[str] | None
) -> KnowledgeGetOutput | None:
    """The answer of a read with `links` whose `fields` ask for the graph alone
    (`item_links_read.graph_only`), as a cut graph's `next` does, of the live item at its
    address the reader may read: whether it is found, its address, namespace and source
    class, and its walk, with no document read, so no text, mark, rule or discussion is
    read only to be left out, nor the drafts, which say which answer it is only for an
    item held as a draft. None where the whole read answers: for any other read, for one
    that asks for a draft (`draft`, `draft_id`) or reads its source (`fresh`), and where
    the walk finds no such item (`found: false`, `replaced_by` for a renamed address, the
    drafts of an item held as a draft). Before every live replica reads the link tables
    the walk finds none, and the whole read answers a live document with an empty graph.
    The request is priced as `_links` prices it, and carries the derived links it does."""
    if input.links is None or not item_links_read.graph_only(input.fields):
        return None
    if input.draft is not None or input.draft_id is not None or input.fresh:
        return None
    walk = await item_links_read.read_links(input, call=_repeated(input))
    note_costlier_budget_shape("knowledge.get", item_links_read.budget_shape(walk))
    if not walk.seeds:
        return None
    walk = await links_derived.add(input, walk)
    output = KnowledgeGetOutput(
        found=True,
        source_uri=input.source_uri,
        namespace=input.namespace,
        source_class=walk.seeds[0].source_class,
    )
    await item_labels.label_answer(input.org, output, walk.seeds[0].namespace)
    output._projection = keep
    item_links_read.note_walk(output, walk, input)
    room = graph_room(output, input)
    output.graph = item_links_read.answer_graph(walk, room, graph_only=True)
    await field_masking.mask_document(input.org, output, (input.namespace, input.source_uri))
    return output


# What the `graph` key takes in a reply beside its value.
_GRAPH_KEY_CHARS: Final = len(', "graph": ')


def graph_room(output: KnowledgeGetOutput, input: KnowledgeGetInput) -> item_links_read.Room | None:
    """What the reply budget leaves `output`'s graph once every other field `fields` keeps
    is measured as the reply sends it (`_sent_chars`) with the room a page leaves
    (`read_envelope.PAGE_MARGIN_CHARS`), and with text the least page of it
    (`fetch_page.PAGE_MIN_CHARS`), so the graph never leaves the text no room; None with no
    budget. An answer without text keeps that room only where the transport counts what it
    adds (`ReplyBudget.sent_adds`, MCP): over HTTP it is measured as dumped, every null
    with it, and adds no hint. The rest is measured without a graph, whose key the room
    then holds (`_GRAPH_KEY_CHARS`): an empty graph is a value MCP leaves out. A graph's
    share of the reply is its own measure (`item_links_read.graph_chars`): as dumped, of
    which MCP leaves more out, with each continuation as the reply names it, which over
    MCP can be longer than its dump."""
    budget = current_budget()
    if budget.chars is None:
        return None
    bare = output.model_copy(update={"graph": None})  # a graph that is None is not dumped
    served, keep = output._served, output._projection
    if served is None or (keep is not None and "content" not in keep):
        margin = PAGE_MARGIN_CHARS if budget.sent_adds is not None else 0
        rest = budget.chars - _sent_chars(bare, budget) - margin
    else:
        req = _page_request(input, served.text)
        text = _without_text(bare, input, req, budget)
        rest = budget.chars - text - PAGE_MARGIN_CHARS - fetch_page.PAGE_MIN_CHARS
    room = rest - _GRAPH_KEY_CHARS
    return item_links_read.Room(
        room,
        lambda graph: item_links_read.graph_chars(graph, output.source_class, budget),
        budget.cut_reason,
    )


def room_left(output: KnowledgeGetOutput) -> int | None:
    """What the reply budget leaves beside `output`, measured as the reply sends it
    (`_sent_chars`), keeping the room a page leaves (`read_envelope.PAGE_MARGIN_CHARS`),
    which also holds what an item of a read of several adds to its answer; negative when
    `output` does not fit, None with no budget."""
    budget = current_budget()
    if budget.chars is None:
        return None
    return budget.chars - _sent_chars(output, budget) - PAGE_MARGIN_CHARS


async def _fetched(
    input: KnowledgeGetInput, plan: ReadPlan, own: DocumentRow | None
) -> tuple[DocumentRow | None, KnowledgeGetOutput, bool]:
    """The row `knowledge.get` answers and its output: `own`, the namespace's own document
    (`_ordinary_get_row`), else, where a mirror is marked, the source's admitted copy; and
    whether it is a copy. With `fresh`, a copy is read from its source before it is retained
    or receipted, and one the source no longer lets its reader open answers as no document
    (the namespace's own document is read from its source beside the reads that fill its
    answer, `_verify_own`). The own document is noted; a copy is receipted from the answer
    (`_source_copy`)."""
    from server.knowledge.app import source_documents

    if own is not None or not plan.marked:
        if own is not None:
            note_document(
                own.namespace,
                input.source_uri,
                revision=own.revision,
                doc_version=own.version,
                **row_label(own),
            )
        output = _get_output(own, input.source_uri, include_hidden=input.include_hidden, paged=True)
        if own is not None:
            output.label = await write_labels.view_of(input.org, own)
        return own, output, False
    checked = await source_documents.get(plan, input.namespace, input.source_uri)
    if checked is None:
        return None, _get_output(None, input.source_uri), False
    row = checked.row
    output = _get_output(
        row,
        input.source_uri,
        mirrored=True,
        namespace=checked.admitted.namespace,
        include_hidden=input.include_hidden,
        paged=True,
    )
    if input.fresh:
        # A stale cursor is refused before the source is read, as before any other read.
        discussion_hits.turns_start(row, input.turns_cursor)
        if not await fresh_reads.verify(input.org, input.namespace, row, output, mirrored=True):
            return None, _get_output(None, input.source_uri), False
    source_publication.retain_document(plan, checked)
    output._source_copy = ReceiptedDocument(
        row.namespace, row.source_uri, row.revision, source_id(row.source_uri, row.tags)
    )
    return row, output, True


async def _source_evidence(
    input: KnowledgeGetInput, row: DocumentRow, metadata: dict[str, Any], *, mirrored: bool
) -> tuple[SyncedFrom | None, Authority]:
    """Where the copy the live `row` holds came from, with `metadata` its parsed metadata,
    and how the admin of the namespace it is read in (a mirrored copy's too) graded that
    source, as a search hit of the document says them (`synced_from.of_document`,
    `lifecycle.read_source_grade`). A document no source wrote reads nothing more, nor does
    a repository's file, whose `repo:` name no source can carry: both are `unrated`."""
    found = await synced_from.of_document(
        input.org, input.namespace, input.source_uri, row, metadata, mirrored=mirrored
    )
    if found is None or not found.name or found.kind == source_fields.REPO_FILE_KIND:
        return found, "unrated"
    grade = await lifecycle.read_source_grade(
        input.org, input.namespace, found.name, op="knowledge.get"
    )
    return found, grade


def _without_machine_text(
    input: KnowledgeGetInput,
    output: KnowledgeGetOutput,
    row: DocumentRow | None,
    turn_map: TurnMap | None,
) -> None:
    """With `machine_authored: exclude`, leave the text bots or agents wrote out of
    `output`'s: the turns of a meeting or chat they wrote, by its `turn_map` (read with its
    turns, `_discussion`), a turn that states no kind taking the document's
    (`row.author_kind`), or the whole text of a document one of them wrote that has no
    map to cut by (another document, a map that is missing or unread); `machine_omitted`
    counts the turns, or 1 for a whole document. A cut that reaches the frontmatter
    serves only what the rest of it declares (`_cut_frontmatter`)."""
    served = output._served
    if input.machine_authored != "exclude" or row is None or served is None:
        return
    if turn_map is not None:
        ranges = provenance.machine_turns(turn_map, row.author_kind)
    elif ifc.machine_authored(row.author_kind):
        ranges = [(0, len(row.content))]
    else:
        return
    if not ranges:
        return
    served = provenance.without_ranges(served, ranges)
    output._served, output._hidden_cuts = served, served.cuts
    output.content, output.body_total = served.text, len(served.text)
    output.line_count = doc_lines.line_count(served.text)
    output.machine_omitted = len(ranges) if turn_map is not None else 1
    output.unfurled = _unfurled_out(row, served.cuts)
    cut = _cut_frontmatter(row.content, served.cuts)
    if cut is not None:
        output._cut_frontmatter = cut
        if output.properties is not None:  # a mirrored copy serves none
            output.properties = dict(cut.properties)


def _cut_frontmatter(content: str, cuts: Sequence[tuple[int, int]]) -> Frontmatter | None:
    """The frontmatter an answer that leaves `cuts` (stored-text offsets, in order) out
    serves: read from `content` with each cut blanked, as the parse reads it with every
    passage a default read cuts blanked (`hidden_text.cut_ranges`), so a cut line declares
    nothing; None when no cut reaches into the stored frontmatter, its `---` lines
    included, which is then served whole. Only the start the frontmatter is read from is
    blanked (`hidden_text.frontmatter_text`): nothing when a cut takes its opening line,
    as of a document a machine wrote."""
    body = section_split.frontmatter_end(content)
    # The newline that ends the closing line is no part of it: a passage just past the
    # frontmatter is cut with the line break before it.
    end = body - 1 if body and content[body - 1] == "\n" else body
    if not any(start < end for start, _ in cuts):
        return None
    return read_frontmatter(hidden_text.frontmatter_text(content, cuts))


async def _verify_own(
    input: KnowledgeGetInput, row: DocumentRow | None, output: KnowledgeGetOutput, mirrored: bool
) -> None:
    """With `fresh`, the namespace's own document `row` read from its source, run beside the
    reads that fill its answer; a mirrored copy's was read before it was served
    (`_fetched`)."""
    if input.fresh and row is not None and not mirrored:
        await fresh_reads.verify(input.org, input.namespace, row, output, mirrored=False)


async def _draft_reads(started: asyncio.Task[drafts.GetReads]) -> drafts.GetReads | None:
    """The drafts reads `started` beside the row's; None, after a degradation note, when
    they failed."""
    try:
        return await started
    except Exception as e:  # noqa: BLE001 — a failed drafts read leaves the drafts out, never fails the get
        degradations.partial("knowledge.get", "drafts_unread", error_summary(e))
        return None


async def _drafts(
    org: str, output: KnowledgeGetOutput, row: DocumentRow | None, reads: drafts.GetReads | None
) -> None:
    """Set the live revision's change note and publisher, and the drafts of the
    namespace's document at the address the caller is served, against its live head, from
    `reads`; the drafts stay null when those reads failed, after a degradation note."""
    if row is not None and row.superseded_at is None:
        output.change_note = row.change_note
        output.published_by = row.published_by
    if reads is None:
        return
    owner = output.text_owner
    source = owner.source_name if owner is not None and owner.kind == "source" else ""
    try:
        served = await reads.served(org, row, synced_from=source)
    except Exception as e:  # noqa: BLE001 — a failed drafts read leaves the drafts out, never fails the get
        degradations.partial("knowledge.get", "drafts_unread", error_summary(e))
        return
    output.your_draft, output.draft, output.drafts = served.your_draft, served.draft, served.drafts


async def _discussion(
    input: KnowledgeGetInput,
    row: DocumentRow | None,
    start: int,
    *,
    persons: bool,
    cuts: Sequence[tuple[int, int]],
) -> tuple[DiscussionDocument | None, TurnMap | None]:
    """The meeting or chat fields of the row the read answers, its turns from `start`
    with `include_turns`, each range in the text the answer serves, which leaves `cuts`
    of the stored text out (its hidden passages), and the turn map they come from, read
    with its turns for `machine_authored: exclude` too (`_without_machine_text` cuts by
    them); (None, None) without a row or for a document that is no meeting or chat. Its
    participants' person addresses are looked up only with `persons`, when `fields` keep
    the discussion, through the holders memo of the call of several documents the read is
    an item of. A failed map read fails a read that asked for turns, which an answer
    without them would misstate; any other read answers with neither, and `degraded`
    names `discussion_unread`."""
    if row is None or not discussion_hits.kind_of(row):
        return None, None
    with_turns = input.include_turns or input.machine_authored == "exclude"
    try:
        turn_map = await discussion_hits.turn_map_of(input.org, row, with_turns=with_turns)
        found = await discussion_hits.document_discussion(
            input.org,
            row,
            turn_map,
            include_turns=input.include_turns,
            start=start,
            persons=persons,
            holders=input._person_holders,
            cuts=cuts,
        )
    except Exception as e:  # a failed map read must not fail a get that asked for no turns
        if input.include_turns:
            raise
        degradations.partial("knowledge.get", "discussion_unread", error_summary(e))
        return None, None
    return found, turn_map


async def _facets(
    input: KnowledgeGetInput, row: DocumentRow, output: KnowledgeGetOutput
) -> facet_reads.FacetsRead | None:
    """The served row's facet values, with what explains them when asked, and what judges
    them when `output` leaves hidden passages out or `_without_machine_text` may cut the
    row's text: with `exclude`, a meeting's or chat's turns, or a machine's whole text
    (`facet_reads.read_facets`). A failed read answers without them, and `degraded` names
    `facets_unread`."""
    cut = bool(output._hidden_cuts) or (
        input.machine_authored == "exclude"
        and bool(discussion_hits.kind_of(row) or ifc.machine_authored(row.author_kind))
    )
    try:
        return await facet_reads.read_facets(
            row, explain=input.explain == "facets", leaves_text_out=cut
        )
    except Exception as e:  # noqa: BLE001 — a failed facet read must not fail the get
        degradations.partial("knowledge.get", "facets_unread", error_summary(e))
        return None


def _price_turn_read(input: KnowledgeGetInput, row: DocumentRow | None) -> None:
    """Note the budget shape of a read of a meeting or chat document, which reads its turn
    map: `turns` with `include_turns`, else `discussion`. Any other read keeps the op's
    budget. Noted in the request's context: the gathered map read runs in a task, with its
    own."""
    if row is not None and discussion_hits.kind_of(row) and not input.fresh:
        note_budget_shape(
            discussion_hits.TURNS_SHAPE if input.include_turns else discussion_hits.DISCUSSION_SHAPE
        )


def _price_person_read(input: KnowledgeGetInput, found: DiscussionDocument | None) -> None:
    """Note `persons` for a discussion read that looked up its participants' person
    addresses, with or without turns: the lookup's statements outweigh a page of turns.
    A read with `fresh` keeps its shape, as `_price_turn_read` leaves it. Noted here, after
    the gathered read, for `_price_turn_read`'s reason; a call of several documents lifts
    it from each item's read (`fetch_items`)."""
    if found is not None and found._persons_read and not input.fresh:
        note_budget_shape(discussion_hits.PERSONS_SHAPE)


async def _items_answer(
    input: KnowledgeGetInput, keep: frozenset[str] | None
) -> KnowledgeGetOutput:
    """The answer of a call that names `items`, each read as a read of one document is
    (`fetch_items`) and projected to `keep`."""
    if input.include_hidden:  # before any item is read
        document_rules.require_person("include_hidden")
    return await fetch_items.handle_items(input, _item_answer, keep)


async def _item_answer(input: KnowledgeGetInput) -> KnowledgeGetOutput:
    """One item of a call that names `items`, read as a read of one document is, but an
    entity address answers its record alone (`entity_fetch`)."""
    from server.knowledge.app import entity_fetch

    if parse_entity(input.source_uri) is not None:
        return await entity_fetch.fetch_entity(input, fetch_projection(input), item=True)
    return await handle_knowledge_get(input)


def fetch_projection(input: KnowledgeGetInput) -> frozenset[str] | None:
    """The fields a `knowledge.get` answer keeps (`read_projection.resolve`), refusing an
    unknown name before any read, alike for every address. The names are an item's, a
    read of one document's and `deferred`, which every item keeps: a call of several reads
    each item as a call of one with the same `fields`."""
    return _resolve_projection(FetchItemOut, input.fields, always=FETCH_ALWAYS)


def _check_call(input: KnowledgeGetInput) -> None:
    """Refuse, before any read, the documents a call names (`check_items`) and `fresh`
    where no read serves it (`check_fresh`); price a read with `fresh`, which waits on its
    sources, as its own shape."""
    check_items(input)
    check_fresh(input)
    if input.fresh:
        note_budget_shape(fresh_reads.FRESH_SHAPE)


def check_items(input: KnowledgeGetInput) -> None:
    """Refuse a call that names no document, one that names `items` beside a field of a
    read of one document, one that names more than `knowledge_fetch_max_items` (with
    `links`, `knowledge_links_traverse_max_seeds`), an item's range a read of one
    document refuses and a range on an entity address's item, before any read. A
    catalogue card's item is checked once its namespace is (`fetch_items.handle_items`)."""
    if input.items is None:
        if not input.source_uri:
            raise ValidationError(SOURCE_URI_REQUIRED, reason="source_uri_required")
        return
    sent = [name for name, value in _single_document_fields(input) if value]
    if sent:
        raise ValidationError(
            ITEMS_WITH_SOURCE_URI.format(names=", ".join(sent)),
            reason="items_with_source_uri",
            fields=sent,
        )
    # With `links` every item seeds the graph, and those past the documents one call
    # reads are deferred.
    count = len(input.items)
    if input.links is not None:
        if count > (seeds := settings.knowledge_links_traverse_max_seeds):
            raise LimitExceededError(
                field="items", setting="knowledge_links_traverse_max_seeds", limit=seeds, sent=count
            )
    elif count > (limit := settings.knowledge_fetch_max_items):
        raise LimitExceededError(
            field="items", setting="knowledge_fetch_max_items", limit=limit, sent=count
        )
    for item in input.items:
        one = fetch_items.item_input(input, item)
        if parse_entity(item.source_uri) is not None:
            entity_options.refuse_document_fields(one, entity_options.ITEM_REFUSED)
        _check_lines(one)
        _check_chars(one)


def check_fresh(input: KnowledgeGetInput) -> None:
    """Refuse `fresh` at a past time, and over more documents than
    `knowledge_fetch_fresh_max_items`, before any read. It records nothing: a card write
    checks an example's call with it (`catalog_probe.check_before_read`)."""
    if not input.fresh:
        return
    if input.known_as_of is not None or input.revision is not None:
        raise PastTimeUnsupportedError(FRESH_PAST_TIME)
    sent = 1 if input.items is None else len(input.items)
    limit = settings.knowledge_fetch_fresh_max_items
    if sent > limit:
        raise LimitExceededError(
            field="fresh", setting="knowledge_fetch_fresh_max_items", limit=limit, sent=sent
        )


def _single_document_fields(input: KnowledgeGetInput) -> tuple[tuple[str, bool], ...]:
    """Whether the call sends each field that only a read of one document takes."""
    return (
        ("source_uri", bool(input.source_uri)),
        ("lines", input.lines is not None),
        ("chars", input.chars is not None),
        ("known_as_of", input.known_as_of is not None),
        ("revision", input.revision is not None),
        ("include_turns", input.include_turns),
        ("turns_cursor", input.turns_cursor is not None),
        ("draft", input.draft is not None),
        ("draft_id", input.draft_id is not None),
        ("reply_offset", input.reply_offset is not None),
        ("reply_set", input.reply_set is not None),
        ("reply_unit", input.reply_unit is not None),
    )


def check_document(input: KnowledgeGetInput, *, past: bool) -> None:
    """Refuse, before any read, what a read of one document cannot serve of the turns,
    `lines`, `chars` and `machine_authored` it names; `past` when it names `known_as_of`
    or `revision`."""
    _check_turns(input, past=past)
    _check_lines(input)
    _check_chars(input)
    _check_machine(input, past=past)


def _check_lines(input: KnowledgeGetInput) -> None:
    """Refuse a range of `lines` `doc_lines.check_range` refuses."""
    if input.lines is not None:
        doc_lines.check_range(input.lines.start, input.lines.end)


def _check_chars(input: KnowledgeGetInput) -> None:
    """Refuse `chars` with `lines` and ending before it starts, and a continuation into a
    cut item, which a read of one document never names: neither a text nor a passage is
    clipped."""
    if input.reply_item_offset:
        raise ValidationError(BAD_RESUME, reason="bad_resume")
    if input.chars is None:
        return
    if input.lines is not None:
        raise ValidationError(CHARS_WITH_LINES, reason="chars_with_lines")
    if input.chars.end is not None and input.chars.end < input.chars.start:
        raise ValidationError(BAD_CHARS, reason="bad_chars")


def _check_machine(input: KnowledgeGetInput, *, past: bool) -> None:
    """Refuse `machine_authored: exclude` at a past time, which serves the text whole, and
    with `include_turns`, whose turn ranges count the text the cut shortens."""
    if input.machine_authored != "exclude":
        return
    if past:
        raise PastTimeUnsupportedError(provenance.EXCLUDE_PAST_TIME)
    if input.include_turns:
        raise ValidationError(provenance.EXCLUDE_WITH_TURNS, reason="include_turns_with_exclude")


def _check_turns(input: KnowledgeGetInput, *, past: bool) -> None:
    """Refuse a request for turns the read cannot serve: at a past time, with `lines` or
    `chars` (turn ranges count the whole text) and a cursor without `include_turns`."""
    if not input.include_turns and input.turns_cursor is None:
        return
    if past:
        raise PastTimeUnsupportedError(discussion_hits.INCLUDE_TURNS_PAST_TIME)
    if input.lines is not None:
        raise ValidationError(
            discussion_hits.INCLUDE_TURNS_WITH_LINES, reason="include_turns_with_lines"
        )
    if input.chars is not None and input.include_turns:
        raise ValidationError(
            discussion_hits.INCLUDE_TURNS_WITH_CHARS, reason="include_turns_with_chars"
        )
    if not input.include_turns:
        raise ValidationError(discussion_hits.TURNS_CURSOR_ALONE, reason="turns_cursor_alone")


def _drop(task: asyncio.Task[Any] | None) -> None:
    """Cancel a read no answer awaits; a finished one's error is retrieved, unread."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    elif not task.cancelled():
        task.exception()


async def _marks(org: str, stored: tuple[str, str]) -> PageMarks:
    """The marks read of a get, with the documents it replaces, the one that replaces it
    and the decisions it rests on: its answer names no tracking section, so none is
    read."""
    return await marks_read.marks_for(
        org, [stored], tracking=False, replaces=True, replaced_by=True, rests_on=True
    )


async def _review_rules(
    org: str, namespace: str, started: asyncio.Task[dict[str, ReviewRules]] | None
) -> ReviewRules:
    """The review rules of `namespace`, where the document is stored: from the read
    `started` beside the row's, else read now (`rules_for_reader`)."""
    if started is not None:
        return (await started)[namespace]
    return (await document_rules.rules_for_reader(org, [namespace], op="knowledge.get"))[namespace]


async def _page_marks(
    org: str, stored: tuple[str, str], started: asyncio.Task[PageMarks] | None
) -> PageMarks | None:
    """The marks of the document stored at `stored`: from the read `started` beside the
    row's, else read now; None when the read failed, after a degradation note."""
    try:
        return await started if started is not None else await _marks(org, stored)
    except Exception as e:  # noqa: BLE001 — a failed marks read leaves the marks out, never fails the get
        degradations.partial("knowledge.get", "marks_unread", error_summary(e))
        return None


async def _cut_hints(
    org: str, output: KnowledgeGetOutput, row: DocumentRow, page: PageMarks | None
) -> PageMarks | None:
    """`page` with the namespace hints of the Rests on list the answer serves when it cuts
    the frontmatter (`_cut_frontmatter`, either cut): the marks read looked them up by the
    record, before the cut was known (`decision_mark_reads.served_hints`). Only for a
    list `_living` serves, from a record of this text."""
    fm = output._cut_frontmatter
    if page is None or page.rests_on is None or fm is None:
        return page
    # `page` is `marks_for` of this key alone (`_page_marks`), which holds it, as in `_living`.
    index = page.docs[(row.namespace, row.source_uri)].index
    if marks_read.trusted_index(index, row.content_sha256, row.version) is None:
        return page
    hints = await decision_mark_reads.served_hints(
        org, page.rests_on, fm.decisions, page.hints, doc_namespace=row.namespace
    )
    return replace(page, hints=hints)


def _living(
    output: KnowledgeGetOutput,
    row: DocumentRow,
    page: PageMarks | None,
    rules: ReviewRules,
    reads: drafts.GetReads | None,
) -> None:
    """Set where the document's text is changed, its protection under `rules`, the line on
    how the caller changes it and, when its marks were read, its open marks with each
    section's heading line, each telling a writer to leave a section an open draft of the
    document changes (from `reads`), and, when its links were read too, the decisions it
    rests on (from a parse record of its text), the documents it was built from, the
    documents it replaces and the one that replaces it. When the answer leaves part of
    the frontmatter out, the decisions and the documents it replaces are those the
    frontmatter it serves declares (`_cut_frontmatter`), with those a write's field
    named: a record parsed with text the answer cuts names more."""
    owner = text_owner(
        source_uri=row.source_uri,
        tags=row.tags,
        metadata=json_object(row.metadata),
        actor=row.actor,
        fmt=row.format,
        ingestion_id=row.ingestion_id,
        source_link=output.source_link or "",
        repo_names=page.names if page is not None else repo_display_names(row.org),
        namespace=row.namespace,
        content_sha256=row.content_sha256,
    )
    covering = document_review.covering_prefix(row.source_uri, rules.protected_prefixes)
    output.protected = bool(row.protected_by) or covering is not None
    output.protected_by = row.protected_by
    output.protected_at = row.protected_at
    output.protected_prefix = covering.prefix if covering is not None else None
    reader = ReaderDoc(row.namespace, row.source_uri, owner.kind, row.protected_by)
    verdict = document_rules.reader_verdict(reader, rules, actor=document_rules.review_actor())
    mode = mark_notes.write_mode(owner, verdict)
    output.text_owner = owner
    # Over MCP the notes name a copied path by its field, which the reply fences.
    fenced = current_budget().fences_copied_text
    noted = as_noted(owner, fenced_class(row.source_class), fenced=fenced)
    output.write_note = mark_notes.get_line(noted, mode, revision=row.revision)
    if page is None:
        return
    key = (row.namespace, row.source_uri)
    doc = marks_read.served(page)[key]
    index = doc.trusted(row.content_sha256, row.version)
    raw = page.docs[key].marks
    cleared = (
        reads.cleared(drafts.live_of(row), [r.mark for r in raw]) if reads else frozenset[str]()
    )
    lines = marks_read.section_lines(row.content, index, hidden=output._hidden_cuts)
    output.stale_sections = marks_read.mark_outs(
        doc, owner=noted, mode=mode, draft_clears=lambda m: m.mark_id in cleared, lines=lines
    )
    fm = output._cut_frontmatter
    if page.rests_on is not None and index is not None:  # read from a record of this text
        decided = next((r.mark for r in raw if r.mark.cause == "decision" and r.mark.open), None)
        rests_on = (
            page.rests_on if fm is None else page.rests_on.served(fm.decisions, row.namespace)
        )
        output.rests_on = decision_mark_reads.rests_on_out(
            rests_on, decided, page.decisions, doc_namespace=row.namespace, hints=page.hints
        )
    if doc.sources is not None:  # the links were read
        output.derived_from = links_read.derived_from_out(doc.sources)
        output.replaced_by = links_read.replaced_by_out(doc.replaced_by)
        output.replaces = list(doc.replaces) if fm is None else _replaces_served(doc, fm, row)


def _replaces_served(
    doc: marks_read.ServedDocumentMarks, fm: Frontmatter, row: DocumentRow
) -> list[ReplacesOut]:
    """The documents `doc` replaces as far as the frontmatter an answer serves (`fm`)
    declares them: each a write's `replaces` field named, and each the frontmatter named
    whose address an entry of `fm` names (`link_targets.parsed`, as the parse planned it)."""
    key = (row.namespace, row.source_uri)
    named = {link_targets.parsed(key, raw, row.tags) for _, raw in fm.links}
    return [r for r in doc.replaces if r.declared_by == "field" or r._target in named]


async def document_copy(
    org: str, namespace: str, source_uri: str, copy: str | None = None, *, publish: bool
) -> tuple[DocumentRow, str] | None:
    """The document at `source_uri` as `knowledge.get` reads it, and the copy it was read
    in: '' for the namespace's own, else a mirrored copy's `<mirror>/<source id>`. With
    `copy`, that copy alone is read, so another document that later appears at the same
    address never stands in for it. `publish` retains a mirrored copy's proof for a
    response that serves what the read found, as a get does."""
    from server.knowledge.app import source_access, source_documents

    plan = await source_access.prepare(org, [namespace])
    if not copy:
        row = await _ordinary_get_row(
            KnowledgeGetInput(org=org, namespace=namespace, source_uri=source_uri)
        )
        if row is not None:
            return row, ""
        if copy == "":
            return None
    if not plan.marked:
        return None
    pair = _copy_pair(source_uri, copy) if copy else None
    checked = await source_documents.get(plan, namespace, source_uri, copy=pair)
    if checked is None:
        return None
    if publish:
        source_publication.retain_document(plan, checked)
    mirror, uri = checked.row.namespace, checked.row.source_uri
    return checked.row, f"{mirror}/{uri.rpartition('#')[2]}"


def _copy_pair(source_uri: str, copy: str) -> tuple[str, str]:
    """A mirrored copy's (mirror, source URI) pair from the name `document_copy` gives it."""
    mirror, _, source = copy.partition("/")
    return mirror, f"{source_uri}#{source}"


async def known_documents(
    org: str, namespace: str, targets: list[tuple[str, str]], *, publish: bool
) -> set[tuple[str, str]]:
    """The (source URI, copy) pairs among `targets`, copies named as `document_copy` names
    them, that the caller may know of: the namespace's own document, deleted ones included,
    as `knowledge.get` serves them to every reader, and a mirrored copy the caller's access
    list admits now, read once for all of them (`source_documents.admitted_copies`). No
    text is read or served. `publish` retains the admitted copies' proofs for a response
    that serves their addresses, so access that ends before it is sent refuses it."""
    from server.knowledge.app import source_access, source_documents
    from server.knowledge.store import documents as documents_repo

    wanted = list(dict.fromkeys(targets))
    plan = await source_access.prepare(org, [namespace])
    own = await copy_freshness.served(org, namespace, [uri for uri, copy in wanted if not copy])
    known = {(uri, "") for uri in await documents_repo.known_uris(org, namespace, own)}
    pairs = {_copy_pair(uri, copy): (uri, copy) for uri, copy in wanted if copy}
    if plan.marked and pairs:
        admitted = await source_documents.admitted_copies(plan, namespace, list(pairs))
        if publish:
            source_publication.retain(Proofs(plan, tuple(admitted)))
        known |= {pairs[(i.candidate["namespace"], i.candidate["source_uri"])] for i in admitted}
    return known


async def ordinary_get(input: KnowledgeGetInput) -> KnowledgeGetOutput:
    """Read an ordinary document for mining without preparing a mirror leg."""
    return _get_output(await _ordinary_get_row(input), input.source_uri)


async def _ordinary_get_row(input: KnowledgeGetInput) -> DocumentRow | None:
    """The namespace's own document at the address; None for an address that holds
    nothing, and for a copy of an assigned source nobody verified within the bound or a
    document of a native source withheld past its deletion bound, which is not read."""
    # served: hidden_text.served
    from server.knowledge.app import source_claims

    if await copy_freshness.hidden(input.org, input.namespace, input.source_uri):
        return None
    # A get right after an add must see it. The keyed reads are the ones writes share, so
    # the label condition is applied to the rows they return: the newest the request
    # admits, under the namespace or its derived shadow.
    return await source_claims.served_document(
        input.org,
        input.namespace,
        input.source_uri,
        include_superseded=input.include_superseded,
    )


# What `readable_heads` answers of a mirrored copy, as of a namespace's own document.
_LABEL_COLUMNS = ("namespace", "input_namespaces", "reach_removed")


async def readable_heads(
    org: str, namespace: str, source_uris: Sequence[str]
) -> list[dict[str, Any]]:
    """The namespace and label columns (`documents.head_reach`) of the live documents
    `knowledge.get` serves the caller at `source_uris`, read together and without noting
    them as served (a write's label reads them, `server.memory.app.labels`): the
    namespace's own, else the admitted copy of a mirror the namespace marks; an address
    that holds neither is left out. Raises `StampsUnread` when what the namespace withholds
    could not be read (`copy_freshness.served` with `strict`), and `LabelStateUnavailable`
    when a mirror's check could not be read, so a document the caller may read is never
    answered as missing."""
    # not served: the label reads the rows' namespace and label columns
    from server.auth.namespace_labels import LabelStateUnavailable
    from server.knowledge.app import source_access, source_documents
    from server.knowledge.store import documents as documents_repo

    served = await copy_freshness.served(org, namespace, source_uris, strict=True)
    heads = await documents_repo.head_reach(org, namespace, served)
    scope = await label_scope.scope(org, [namespace])
    found = {u: r for u, r in heads.items() if label_scope.admits(r, scope)}
    missing = [u for u in source_uris if u not in found]
    if missing:
        plan = await source_access.prepare(org, [namespace])
        if plan.marked:
            for uri in missing:
                checked = await source_documents.get(plan, namespace, uri)
                if checked is None and (plan.failed or plan.unread):
                    raise LabelStateUnavailable("A mirrored copy's access check could not be read.")
                if checked is not None:
                    found[uri] = {c: getattr(checked.row, c) for c in _LABEL_COLUMNS}
    return list(found.values())


def missing_answer(source_uri: str) -> KnowledgeGetOutput:
    """The answer of an address that holds nothing the reader may read, `source_uri` as
    sent: a missing document, an unreadable one and an entity address no readable record
    answers alike."""
    return KnowledgeGetOutput(found=False, source_uri=source_uri)


def _get_output(
    row: DocumentRow | None,
    source_uri: str,
    *,
    mirrored: bool = False,
    namespace: str = "",
    include_hidden: bool = False,
    paged: bool = False,
) -> KnowledgeGetOutput:
    """The answer of a read of `row`, held in `namespace` (a mirrored copy's, which is
    the reader's; '' for the row's own): the one place a row's text is served, without the
    passages the original hid unless `include_hidden` (a person's read), with the
    `properties` of the frontmatter that text holds (`_cut_frontmatter`). The text is
    whole; with `paged`, `_fit_page` serves the span and page asked and lists the passages
    and counts the controls of that page alone."""
    if row is None:
        return missing_answer(source_uri)
    s = hidden_reads.served(
        row.content, row.hidden_json, row.hidden_visible, op="knowledge.get", include=include_hidden
    )
    metadata = json_object(row.metadata)
    link, date = source_fields.served(
        metadata.get(source_fields.LINK_KEY), metadata.get(source_fields.DATE_KEY)
    )
    extraction = json.loads(row.coverage) if row.coverage else None
    cut = _cut_frontmatter(row.content, s.cuts)
    output = KnowledgeGetOutput(
        found=True,
        source_uri=source_uri,
        namespace=namespace or row.namespace,
        body_total=len(s.text),
        line_count=doc_lines.line_count(s.text),
        title=row.title,
        description=row.description,
        content=s.text,
        properties=None
        if mirrored
        else dict((read_frontmatter(row.content) if cut is None else cut).properties),
        tags=public_tags(row.tags) if mirrored else row.tags,
        metadata=metadata,
        ingested_at=row.ingested_at,
        superseded=row.superseded_at is not None,
        doc_id=row.doc_id,
        revision=row.revision,
        source_class=fenced_class(row.source_class),
        author_kind=row.author_kind,
        evidence_class=row.evidence_class,
        format=row.format or None,
        parser=row.parser or None,
        coverage=extraction,
        extraction=extraction,
        content_sha256=row.content_sha256 or None,
        source_link=link,
        source_modified_at=date,
        created_at=clean_iso(metadata.get(source_fields.CREATED_KEY)),
        hidden_omitted=s.omitted,
        hidden_note=mark_notes.hidden_omitted_note(s.omitted),
        bidi_controls=0 if paged else len(invisible_chars.BIDI.findall(s.text)),
        hidden_passages=[] if paged else _passages_out(s.passages),
        unfurled=_unfurled_out(row, s.cuts),
    )
    output._hidden_cuts, output._cut_frontmatter = s.cuts, cut
    output._served = s
    return output


def _unfurled_out(row: DocumentRow, cuts: Sequence[tuple[int, int]]) -> Unfurled | None:
    """The sections `row`'s write quoted, each range over the whole served text (`cuts`
    the ranges of the stored text it leaves out), and the links it skipped. A section the
    cuts leave out whole is not named: the reader is served none of its page. None when
    the row stores none, a value of other text, or nothing is left to name."""
    sec = unfurl.Sections.from_json(row.unfurl_json, row.content) if row.unfurl_json else None
    if sec is None:
        return None
    shown = [
        UnfurledSection(url=x.url, fetched_at=x.fetched_at, range=UnfurledRange(start=a, end=b))
        for x, (a, b) in zip(sec.sections, unfurl.served_ranges(sec.ranges(), cuts), strict=True)
        if a < b
    ]
    if not shown and not sec.skipped:
        return None
    return Unfurled(sections=shown, skipped=dict(sec.skipped))


def _passages_out(passages: Sequence[hidden_text.ServedPassage]) -> list[HiddenPassageOut]:
    return [
        HiddenPassageOut(
            passage_sha256=p.passage_sha256,
            reason=p.reason,
            label=p.label,
            place=p.place,
            start=p.start,
            end=p.end,
            excluded=p.excluded,
        )
        for p in passages
    ]


def _card_answer(
    card: KnowledgeGetOutput, input: KnowledgeGetInput, keep: frozenset[str] | None
) -> KnowledgeGetOutput:
    """The answer of `card`, the catalogue card the read addresses, once the fields a card
    refuses are checked: projected to `keep` and paged as a document's answer is. `links`
    is named in `ignored_args`: no link names a card."""
    from server.knowledge.app import catalog_fetch

    catalog_fetch.check(input)
    _check_lines(input)
    _check_chars(input)
    if input.fresh:  # Loom's own description of a source: no upstream holds it
        fresh_reads.unbound(card)
    if input.links is not None:
        card.ignored_args = ["links"]
    card._projection = keep
    _fit_page(card, input)
    return card


def _fit_page(output: KnowledgeGetOutput, input: KnowledgeGetInput) -> None:
    """Serve in `output` the page of the span the read asks for (`chars`, `lines`, else
    the whole text) from `reply_offset`, cut to what the reply budget leaves once every
    other field is filled: its text, its passages, the `range` it covers, whether the
    pages read cover the whole text and, for a cut, the `cut.next` that reads on. With no
    budget, or `fields` that leave `content` out, the page is the rest of the span. An
    answer with no text is left as it is.
    Raises `ReplyBudgetTooSmallError` when the budget leaves the page less than the least
    page (`fetch_page.PAGE_MIN_CHARS`) and the rest of the span does not fit (`_planned`)."""
    served = output._served
    if served is None:
        return
    text, total = served.text, len(served.text)
    req = _page_request(input, text)
    if input.reply_set is not None and input.reply_set != fetch_page.version_digest(
        output.doc_id or "", text
    ):
        output.set_changed = True
    budget = current_budget()
    page = _planned(text, req, budget, output, input)
    output.content = page.content
    output.hidden_passages = _passages_out(_in_span(served.passages, page))
    output.bidi_controls = len(invisible_chars.BIDI.findall(page.content))
    output.range = _served_range(text, page)
    output.complete = req.start == 0 and page.end == total and not output.set_changed
    output.evidence = "complete" if output.complete else "partial"
    if page.end < req.end:
        # A chain keeps naming the text its first page read, so every later page of a
        # changed document says so.
        first = input.reply_set or fetch_page.version_digest(output.doc_id or "", text)
        output.truncated = True
        output.cut = Cut(
            reason=budget.cut_reason,
            remaining=req.end - page.end,
            next=_next_call(input, page.end - req.start, first, "chars"),
        )


def _planned(
    text: str,
    req: fetch_page.PageRequest,
    budget: ReplyBudget,
    output: KnowledgeGetOutput,
    input: KnowledgeGetInput,
) -> fetch_page.Page:
    """The page of `req` in `text` that `budget` leaves room for once every other field of
    `output` is measured, what that takes held in `output._beside_page`; with no budget,
    or none of the text served, the rest of the span. A room below the least page
    (`fetch_page.PAGE_MIN_CHARS`) is refused unless the rest of the span fits it: pages of
    a few words would take a call each."""
    keep = output._projection
    if budget.chars is None or (keep is not None and "content" not in keep):
        return fetch_page.plan_page(text, req, None)
    assert budget.bound_by is not None  # a budget that holds chars names what set it
    without = _without_text(output, input, req, budget)
    output._beside_page = without + PAGE_MARGIN_CHARS
    room = budget.chars - output._beside_page
    try:
        page = fetch_page.plan_page(text, req, room)
    except fetch_page.PageTooSmall:
        page = None
    if page is None or (page.end < req.end and room < fetch_page.PAGE_MIN_CHARS):
        raise ReplyBudgetTooSmallError(
            min_reply_chars=budget.chars - room + fetch_page.PAGE_MIN_CHARS,
            bound_by=budget.bound_by,
            chars=budget.chars,
            narrow=GET_NARROW,
        )
    return page


def _page_request(input: KnowledgeGetInput, text: str) -> fetch_page.PageRequest:
    """The span the read asks for of `text`, each end stopped at the text's end, and how
    far earlier pages read it. Only a `lines` read finds the text's line feeds."""
    offset, total = input.reply_offset or 0, len(text)
    if input.chars is not None:
        end = total if input.chars.end is None else min(input.chars.end, total)
        return fetch_page.PageRequest(min(input.chars.start, total), end, offset=offset)
    if input.lines is not None:
        feeds = doc_lines.line_feeds(text)
        start, end = doc_lines.line_span(feeds, total, input.lines.start, input.lines.end)
        return fetch_page.PageRequest(start, end, by_lines=True, offset=offset)
    return fetch_page.PageRequest(0, total, offset=offset)


def _served_range(text: str, page: fetch_page.Page) -> TextRange:
    """Where the page lies in `text`, its first and last lines numbered by
    `doc_lines.line_at`; no lines for a page of no text."""
    if page.end <= page.start:
        return TextRange(char_start=page.start, char_end=page.end)
    first = doc_lines.line_at(text, page.start)
    return TextRange(
        char_start=page.start,
        char_end=page.end,
        line_start=first,
        line_end=doc_lines.line_at(text, page.end - 1, page.start, first),
    )


# The one character the skeleton of a page holds for its text (`_without_text`): a blank
# text is not fenced, and this one is, as the page's text will be.
_TEXT_STAND_IN = "x"


def _without_text(
    output: KnowledgeGetOutput,
    input: KnowledgeGetInput,
    req: fetch_page.PageRequest,
    budget: ReplyBudget,
) -> int:
    """What the answer takes without its text, as `budget` sends it (`_sent_chars`): with
    every passage of the span at its offset in the text, and the longest `range`, count of
    controls and `cut` the read can name, none of them empty; a document copied from
    outside Loom with the fence its text sits in; and the line that says what the markers
    mean when the text the page can serve holds a marker, as a Loom-written text can,
    which the stand-in does not. The `cut` names a `reply_chars` at the widest a call may
    send, whether or not the call sent one, so the least budget a refusal names serves the
    call when it is sent back as `reply_chars`."""
    total = output.body_total or 0
    lines = max(output.line_count or 0, 1)
    served = output._served
    # The page starts where earlier pages stopped (`fetch_page.plan_page`) and ends by the
    # span's end.
    page = served.text[req.start + req.offset : req.end] if served is not None else ""
    marked = prompt_fence.has_fence(page)
    passages = served.passages if served is not None else ()
    input = input.model_copy(update={"reply_chars": REPLY_CHARS_WIRE_MAX})
    skeleton = output.model_copy(
        update={
            "content": _TEXT_STAND_IN,
            "hidden_passages": _passages_out(
                [p for p in passages if p.end > req.start and p.start < req.end]
            ),
            "range": TextRange(char_start=total, char_end=total, line_start=lines, line_end=lines),
            "bidi_controls": total,
            "complete": False,
            "evidence": "partial",
            "truncated": True,
            "set_changed": True,
            "cut": Cut(
                reason="transport_ceiling",
                remaining=total,
                next=_next_call(input, total, "0" * fetch_page.DIGEST_CHARS, "chars"),
            ),
        }
    )
    return _sent_chars(skeleton, budget, noted=marked) - len(_TEXT_STAND_IN)


def _sent_chars(output: KnowledgeGetOutput, budget: ReplyBudget, *, noted: bool = False) -> int:
    """`output` as `units.reply_chars` measures a reply written as `budget` sends it
    (`ReplyBudget.as_sent`: over MCP, without the empty values it leaves out and with what
    the reply adds from the request; knowledge.get's own trims there only leave more out),
    with the lines MCP's text block writes before the JSON (`units.text_block_chars`): a
    document copied from outside Loom measured fenced, with the line that says what the
    markers mean, as with `noted`, and any read at another time with its coverage
    sentence's line. The room a page leaves (`read_envelope.PAGE_MARGIN_CHARS`) holds the
    mentor's hint and a note or `include_per_item` count taken after the page is planned."""
    sent = budget.as_sent(output.model_dump(mode="json"))
    return units.text_block_chars(sent, budget, output.history_coverage, noted=noted)


def _repeated(input: KnowledgeGetInput) -> dict[str, Any]:
    """The fields of `input` a continuation repeats, its text's or its links': those every
    continuation sends again (`fetch_items.carried_arguments`) and those that select the
    same span."""
    fields = fetch_items.carried_arguments(input)
    if input.chars is not None:
        fields["chars"] = input.chars.model_dump()
    if input.lines is not None:
        fields["lines"] = input.lines.model_dump()
    return fields


def _next_call(
    input: KnowledgeGetInput, offset: int, digest: str, unit: Literal["chars", "passages"]
) -> NextCall:
    """The call that reads on from `offset` `unit`s into the span (characters) or the
    passages: the same address, the fields `_repeated` names, and the digest of what this
    page read. A read at a past time also names the instant and the unit, since the answer
    there can change form between pages (`KnowledgeGetInput.reply_unit`). It carries no
    `fresh`: the first page answered what the source holds now, and later pages read the
    stored copy alone."""
    arguments: dict[str, Any] = {
        "source_uri": input.source_uri,
        "namespace": input.namespace,
        **_repeated(input),
    }
    # Every page of a read at a past time reads the same instant.
    if input.known_as_of is not None:
        arguments["known_as_of"] = input.known_as_of.isoformat()
    if input.revision is not None:
        arguments["revision"] = input.revision
    if input.known_as_of is not None or input.revision is not None:
        arguments["reply_unit"] = unit
    arguments.update(reply_offset=offset, reply_set=digest)
    return NextCall(op="knowledge.get", arguments=arguments)


def _fit_passages(output: KnowledgeGetOutput, input: KnowledgeGetInput) -> None:
    """Serve in `output`, a read at a past time held as passages of an earlier ingestion,
    the passages from `reply_offset` on that the reply budget leaves room for once every
    other field is filled, and for a cut the `cut.next` that reads on: `reply_offset` counts
    passages, and `reply_set` digests the passages read. A continuation whose `reply_set`
    names other passages, or a page of the text the read answered before the document was
    written again, counts nothing of these: they are served from the first, with
    `set_changed`, and the pages after count from there. With no budget, or `fields` that
    leave `passages` out, the page is every passage from the offset. A passage is never
    clipped: one that alone overflows refuses with `ReplyBudgetTooSmallError`. The rest
    of the answer is measured as the reply sends it (`_sent_chars`), and each passage as
    `_passage_chars` measures it. The passages are digested only for a `reply_set` to
    compare or a cut to name."""
    budget = current_budget()
    if budget.chars is None and input.reply_offset is None:
        return  # nothing to cut, skip or compare
    held = output.passages or []
    digest = _passages_digest(held) if input.reply_set is not None else None
    changed = digest is not None and input.reply_set != digest
    if changed:
        output.set_changed = True
    offset = 0 if changed else input.reply_offset or 0
    rest = output.passages = held[offset:]
    keep = output._projection
    if budget.chars is None or not rest or (keep is not None and "passages" not in keep):
        return
    assert budget.bound_by is not None  # a budget that holds chars names what set it
    # The `cut` names a `reply_chars` at its widest, as `_without_text` says why.
    widest = input.model_copy(update={"reply_chars": REPLY_CHARS_WIRE_MAX})
    skeleton = output.model_copy(
        update={
            "passages": [],
            "truncated": True,
            "set_changed": True,
            "cut": Cut(
                reason="transport_ceiling",
                dropped=len(rest),
                next=_next_call(
                    widest, offset + len(rest), "0" * fetch_page.DIGEST_CHARS, "passages"
                ),
            ),
        }
    )
    used = _sent_chars(skeleton, budget) + PAGE_MARGIN_CHARS
    k = 0
    for chars in _passage_chars(rest, output.source_class, budget):
        used += chars
        if used > budget.chars:
            break
        k += 1
    if k == 0:
        raise ReplyBudgetTooSmallError(
            min_reply_chars=used,
            bound_by=budget.bound_by,
            chars=budget.chars,
            narrow=(),
        )
    if k < len(rest):
        output.passages = rest[:k]
        output.truncated = True
        output.cut = Cut(
            reason=budget.cut_reason,
            dropped=len(rest) - k,
            next=_next_call(input, offset + k, digest or _passages_digest(held), "passages"),
        )


def _passage_chars(
    passages: Sequence[DocumentPassage], source_class: str | None, budget: ReplyBudget
) -> Iterator[int]:
    """What each of `passages`, of a document of `source_class`, adds to a reply sent as
    `budget` sends it, with the separator before it, as `units.reply_chars` measures it:
    its dump, of which MCP's lean only leaves more out. When the transport fences copied
    text (`ReplyBudget.fences_copied_text`, MCP), a passage of a document copied from
    outside Loom is measured as the reply fences it, and the first passage the reply fences
    or whose text holds a marker brings the line that says what the markers mean
    (`units.note_chars`)."""
    noted = False
    for passage in passages:
        sent: Any = passage.model_dump(mode="json")
        note = 0
        if budget.fences_copied_text:
            held = {"source_class": source_class or "", "passages": [sent]}
            fenced, count = prompt_fence.fence_untrusted(held, prompt_fence.new_nonce())
            sent = fenced["passages"][0]
            note = 0 if noted else units.note_chars(sent, count)
            noted = noted or bool(note)
        yield units.reply_chars(sent) + 2 + note


def _passages_digest(passages: Sequence[DocumentPassage]) -> str:
    """The `reply_set` that names a read's passages, as its continuation compares them."""
    return reply_digest(Units(None, "", [p.model_dump(mode="json") for p in passages]))


def _in_span(
    passages: Sequence[hidden_text.ServedPassage], page: fetch_page.Page
) -> list[hidden_text.ServedPassage]:
    """The passages that lie in the page's part of the text, cut to it, at their offsets
    in its content."""
    out = []
    for p in passages:
        if p.end <= page.start or p.start >= page.end:
            continue
        a, b = page.at(max(p.start, page.start)), page.at(min(p.end, page.end))
        if a < b:
            out.append(dataclasses.replace(p, start=a, end=b))
    return out


async def document_chunks(
    org: str, namespace: str, source_uri: str, *, include_hidden: bool = False
) -> list[CorpusChunk]:
    """`served_chunks`' chunks alone."""
    return (await served_chunks(org, namespace, source_uri, include_hidden=include_hidden))[0]


async def served_chunks(
    org: str, namespace: str, source_uri: str, *, include_hidden: bool = False
) -> tuple[list[CorpusChunk], int]:
    """The document's served chunks for the current embedding model, in document order, each
    with its section path, the revision it was written as and its locator; and how many
    chunks the original hid were left out. A chunk the original hid is read only with
    `include_hidden` (a person's read), and any chunk with a hidden-text reason is led by
    its label for the model. Empty for a document chunked under another model, until
    `loom rechunk`, and for a copy of an assigned source nobody verified within the bound
    or a document of a native source withheld past its deletion bound."""
    # served: hidden_text.served
    from server.knowledge.store import chunks as knowledge_repo

    if await copy_freshness.hidden(org, namespace, source_uri):
        return [], 0

    listed = await knowledge_repo.list_for_doc(
        org, namespace, source_uri, embedding_model=get_embedder().model_name
    )
    rows, _ = await pg_serving.keep_served(org, listed)  # as the outline's
    for r in rows:
        # The call's audit rows name a labelled document only to the readers of its label.
        audit_label.note(r)
    shown = [r for r in rows if include_hidden or not r.hidden]
    out = [
        corpus_chunk(source_uri, r.chunk_idx, r.content, r.chunk_metadata, r.hidden_reason)
        for r in shown
    ]
    return out, len(rows) - len(shown)


def corpus_chunk(
    source_uri: str,
    idx: int,
    content: object,
    chunk_metadata: object,
    hidden_reason: str,
    *,
    stored_at: tuple[str, str] | None = None,
) -> CorpusChunk:
    """One chunk as a model reads it: its text, led by its hidden-text label when the
    original hid it, and where its stored text stands in the document's text.
    `stored_at`: a mirrored copy's mirror row (`CorpusChunk.stored_at`)."""
    from server.memory.domain.corpus_synthesis import CorpusChunk

    meta = read_structure(chunk_metadata)
    text = str(content or "")
    start = meta.start
    return CorpusChunk(
        source_uri=source_uri,
        idx=int(idx),
        text=f"{hidden_text.label(hidden_reason)}\n{text}" if hidden_reason else text,
        section_path=meta.section_path,
        revision=meta.revision,
        locator=meta.locator,
        stored_at=stored_at,
        char_start=start,
        char_end=start + len(text) if start >= 0 else -1,
    )
