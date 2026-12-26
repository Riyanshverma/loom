"""Parked reference lists: the hits a reply budget cut from a relevance search
(`search.query`, `knowledge.search`, `conversation.search`) or the candidates it cut from
a `code.bisect_candidates` answer, kept by reference and served on a later page.

A cut reply's continuation names a page, `page/<sha>@<offset>`, of one parked list: a
version 3 blob in `loom.context_blobs` under the request's org, namespace and identity
(`search_pages.store_page`), bound to the digest of who asked (`principal_of`). A
knowledge, conversation, tracker or catalogue ref holds the hit's address alone; a memory
ref holds the row a `memory.search` page parks (`search_pages.parked_row`), since a chunk
hit and a hit with no row identity have no key to read again.

A page runs no retrieval. Each ref is read again by its key through its own plane's app,
under the caller's current access and the scope the fresh search would read with: a
document chunk at its parked version (`knowledge.app.parked_reads`), a memory row under
`memory.search`'s own page checks (`output.serve_parked_rows`), a conversation turn by its
ref, a tracker record by its number (`tracker.app.parked_reads`) and a catalogue card by
its key, as the caller is shown it now (`catalog_section.serve_parked`), and a bisect's
candidate by its PR number where the bisect read it (`code.app.parked_reads`). A ref that
fails is counted `withheld.changed_since_page`; the others are served in parked order. A
section whose read raises is listed `unavailable`, or `refused` when the caller may not
read it, and its refs are not counted. Under a reply budget a page reads its refs in two
bounded windows (`serve_page`), and names the refs after them as the rest of its list. A
handle that is unknown, expired, of another version or another op, or parked for another
principal gets one expired answer, so none tells whether a page exists.

A dumped knowledge hit has lost a mirrored copy's stored address, and a tracker record
the org it was read in. Each render of a document hit or a tracker record notes its
address in the request's ref book (`note`), which the transport binds before the handler
runs (`ref_book`) when the call has a budget, and which a page's own reads leave alone;
the parker reads the book, never a hit's text. What the answer set on a document hit
beside its chunk (what ranked it, its folded siblings, its glossary name, its span) is
parked from the hit as served. A record of a duplicate check is noted with the check's
reading of it, which a page cannot compute again either.

A `search.query` ordered by date lists past its `top_k`: its knowledge section's
`cut.next` names a version 4 blob that holds the `knowledge.search` cursor of the next
documents, the digest of the scope the first page read and when it was read
(`RecentNote`), and the refs of the hits a reply budget cut from the page, if any. Its
page serves those refs as a version 3 page does, then the documents after the cursor up
to `top_k` (`search_query_recent_page`), and says whether the listing changed since the
first page (`set_changed`). A cut of such a page parks its dropped hits beside the next
cursor, so the reply names one continuation. A cut of a search ordered by date that
searched no documents parks a version 4 blob too, with no cursor, so only a build that
reads a search by date serves its page: an older build, which reads no version 4 blob,
answers it as expired. The page of a query with no word sends that empty `query`, which
an older build refuses at validation instead, before any blob is read.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, NamedTuple, TypedDict

from pydantic import BaseModel, TypeAdapter

from server.auth import reach
from server.auth.context import current_auth, principal_of
from server.auth.fanout import named_scope
from server.auth.gateway import personal_namespace
from server.code.api.models_history import (
    CodeBisectCandidatesInput,
    CodeBisectCandidatesOutput,
)
from server.core.ch import get_client, query_step_tag
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError, LoomServerError, error_code
from server.core.read_envelope import (
    SERVED_STATES,
    Applied,
    Coverage,
    Cut,
    LegCoverage,
    NextCall,
    coverage_add_leg,
    coverage_withhold,
    current_budget,
    finish_coverage,
)
from server.core.request_work import mirror_marked
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import READ_SCOPE_KEY, stored_read_scope
from server.knowledge.api.models_conversations import (
    ConversationSearchInput,
    ConversationSearchOutput,
    _ConversationHit,
)
from server.knowledge.api.models_docset import shaping_arguments
from server.knowledge.api.models_facets import FacetFieldCounts
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import hit_copies, links_expand
from server.knowledge.app.conversations import read_turns_around
from server.knowledge.app.facet_reads import Counted
from server.knowledge.app.session_search import excerpt_needles
from server.knowledge.domain.conversations import label_turn
from server.knowledge.domain.search_order import Order
from server.knowledge.domain.session_refs import parse_ref
from server.live.app import broker, handles
from server.memory.api.models_loom_search import LiveSearchHit, SearchInput, SearchOutput
from server.memory.api.models_search import MemorySearchInput, TypeCheck
from server.memory.app import search_pages
from server.memory.app.loom_search.fanout import (
    conversation_words,
    memory_section,
    memory_shaping,
)
from server.memory.app.loom_search.plan import Named, knowledge_input, named_set
from server.memory.app.loom_search.section_audience import label_issues, label_sections
from server.memory.app.search.hit_labels import label_memory_hits
from server.memory.app.search.output import (
    REFILL_PER_MISSING_HIT,
    parked_rows_output,
    parked_type_check,
    serve_parked_rows,
)
from server.memory.domain.cut_mark import SEARCH_QUERY_LARGER_BUDGET_NEXT
from server.memory.domain.search_types import RecentNote
from server.observability import degradations, metrics
from server.observability.capture_consent import narrow_to
from server.settings import settings
from server.tracker.app import parked_reads as tracker_reads

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.knowledge.api.models_live_search import KnowledgeLiveHit
    from server.knowledge.app.knowledge_search import SearchRequest
    from server.knowledge.app.repo_docs import RepoSearchRequest
    from server.knowledge.app.source_access import ReadPlan

log = logging.getLogger(__name__)

PAGE_VERSION_REFS: Final = 3
# A listing of a search ordered by date: parked refs and the cursor of the next documents.
PAGE_VERSION_RECENT: Final = 4
# Ends the query tag of each statement a page runs (`query_step_tag`).
PAGE_TAG: Final = "search.page"
# The sections whose hits a cut parks, in the order a `search.query` reply serves them,
# then a bisect's candidates. Live hits are never parked: they follow these, and a cut
# stores the ones it left out as a live handle (`park_live`).
PARKABLE: Final = ("memory", "knowledge", "conversations", "tracker", "catalog", "code")
# The columns of a live handle's row of one live hit a cut left out: its place in the
# answer's live list, the hit as served, its `source_class`, by which a page read fences
# the hit's title and text as the search reply did (`prompt_fence.fence_untrusted`), and
# the source it came from.
LIVE_HIT_COLUMNS: Final = (
    ("rank", "UInt64"),
    "id",
    "title",
    "url",
    "provider",
    "content",
    "source_class",
    "source_namespace",
    "source_name",
)
# The arguments of a cut search that the read of its live handle repeats as sent
# (`live_next`), beside the audience the request named.
_LIVE_CONTINUED: Final = frozenset({"org", "reply_chars"})
# The call arguments a parked list leaves out: the page itself, and the budget, which each
# page call sends again.
_NOT_CONTINUED: Final = frozenset({"page", "reply_chars"})
# The fields of a tracker record that address it in its org.
_TRACKER_KEYS: Final = ("namespace", "kind", "number")
# What a duplicate check read in a record beside the record itself, which a page cannot
# compute again: parked with the record's ref. A linked fix is parked without its title,
# which the page reads again.
_READING: Final = (
    "relation",
    "confidence",
    "why",
    "links",
    "fixed_in",
    "fixed_in_source",
    "backported_to",
)
# The time fields of an answer at another time, whose rows a page, read today, cannot
# serve.
_AT_ANOTHER_TIME: Final = ("as_of", "known_as_of")
# A narrowed document hit's span, parked as offsets in the chunk it narrows.
_SPAN_FIELDS: Final = ("span_start", "span_end", "span_similarity")
# The facet counts a knowledge section answers as JSON, read back as the models
# `Counted.counts` declares; the page's output validates either.
_FACET_COUNTS: Final = TypeAdapter(dict[str, FacetFieldCounts] | None)
# The refs a page reads at first under a budget, at the least: a hit the first answer
# clipped to its budget and the ones after it, so a page does not serve them one at a time.
# not a setting: a floor under the window the budget sizes
FIRST_WINDOW_MIN_REFS: Final = 4


class ParkedRef(TypedDict, total=False):
    section: str  # one of PARKABLE
    ns: str  # the namespace the caller read the hit in
    card: list[str]  # catalog: the card's [type, index key, item key]
    uri: str  # knowledge: the source_uri served
    stored: list[str]  # knowledge: [namespace, source_uri] of a mirrored copy's row
    chunk: int
    doc_version: int
    revision: int  # knowledge: the revision the chunk was written at
    row: dict[str, Any]  # memory: the hit as `search_pages.parked_row` stores it
    span_at: list[float]  # knowledge: a narrowed hit's `_SPAN_FIELDS`
    ranked_by: str  # knowledge: what ordered the hit in a ranked answer
    siblings_folded: int  # knowledge: the chunks of its section folded into the hit
    glossary_name: str  # knowledge: the definition's name that brought the hit in
    alternates: list[ParkedRef]  # knowledge: the refs of the copies folded into the hit
    why: str  # knowledge: why an alternate folded into its hit
    item: str  # conversations: the turn's ref; tracker: the record's number; code: the PR number
    msg: str  # conversations: the turn's msg_id ('' for evidence)
    kind: str  # tracker: issue or pr; code: pr
    org: str  # tracker: the org the record was read in
    verdict: str  # tracker: the verdict of the duplicate check that served the record
    # tracker: that check's reading of the record (`_READING`); code: the candidate as the
    # bisect served it
    reading: dict[str, Any]
    tracker: str  # code: the tracker namespace the candidate was read from, '' for the ledger
    # code: the tracker the bisect read the candidate's `named_cause_by` from, the one bound
    # to the code namespace
    causes_in: str
    matched_by: list[str]


@dataclass
class RefBook:
    """The internal address of each hit a request rendered, by section and key."""

    notes: dict[tuple[str, Hashable], ParkedRef] = field(default_factory=dict)


# The book of the request in flight; None outside a call the transport parks for.
_BOOK: ContextVar[RefBook | None] = ContextVar("loom_parked_ref_book", default=None)


@contextmanager
def ref_book() -> Iterator[RefBook]:
    """Bind a fresh ref book for the block. The transport binds one around a call whose
    op parks: a section runs as a child task with a copy of the context, so it notes into
    this one shared book and never binds its own."""
    book = RefBook()
    token = _BOOK.set(book)
    try:
        yield book
    finally:
        _BOOK.reset(token)


@contextmanager
def _unnoted() -> Iterator[None]:
    """No book for the block: a page's reads note nothing, since a cut of the page
    continues in the list it was read from (`park`)."""
    token = _BOOK.set(None)
    try:
        yield
    finally:
        _BOOK.reset(token)


def noting() -> bool:
    """Whether the request has a book to note into: a renderer builds no ref without one."""
    return _BOOK.get() is not None


def note(section: str, key: Hashable, ref: ParkedRef) -> None:
    """Record `ref`, the internal address of the hit `key` of `section`, in the bound book;
    nothing without one."""
    book = _BOOK.get()
    if book is not None:
        book.notes[(section, key)] = ref


def section_ref(section: str, hit: Any) -> Hashable | None:
    """The key a served hit of `section` is noted under: a document or catalogue hit's
    `ref`, a tracker record's namespace, kind and number; None for a hit of any other
    section, which needs no note."""
    if section == "tracker":
        return _record_key(hit)
    if section not in ("knowledge", "catalog"):
        return None
    ref = _field(hit, "ref")
    return ref if isinstance(ref, str) and ref else None


def _record_key(record: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """A tracker record's namespace ("" for a record that names none), kind and number;
    None for one with no number."""
    namespace, kind, number = (record.get(k) for k in _TRACKER_KEYS)
    return (str(namespace or ""), str(kind or ""), str(number)) if number else None


def note_records(org: str, section: Mapping[str, Any]) -> None:
    """Note each record of a tracker section read in `org`: its number and kind in its
    tracker namespace, under that org; a record that names no namespace is not noted. A
    record of a duplicate check's verdict is noted with the verdict and the check's
    reading of it. Nothing with no book bound."""
    if not noting():
        return
    verdict = "" if section.get("mode") == "search" else str(section.get("verdict") or "")
    for record in section.get("results") or []:
        key = _record_key(record)
        if key is None or not key[0]:
            continue
        ref = ParkedRef(section="tracker", org=org, ns=key[0], item=key[2], kind=key[1])
        if verdict:
            ref["verdict"], ref["reading"] = verdict, _reading(record)
        note("tracker", key, ref)


def _reading(record: Mapping[str, Any]) -> dict[str, Any]:
    """The duplicate check's reading of `record` (`_READING`), its linked fixes without
    their titles."""
    reading = {k: record[k] for k in _READING if k in record}
    if "links" in reading:
        reading["links"] = [
            {k: v for k, v in link.items() if k != "title"} for link in reading["links"]
        ]
    return reading


def chunk_ref(
    namespace: str,
    source_uri: str,
    chunk: int,
    doc_version: int,
    revision: int,
    stored_at: tuple[str, str] | None,
) -> ParkedRef:
    """The ref of a document hit served in `namespace` at `source_uri`: its chunk key, and
    for a mirrored copy the row that stores it (`stored_at`). What the answer set on the
    hit is taken from the hit as served when it is parked (`_shown`)."""
    ref = ParkedRef(
        section="knowledge",
        ns=namespace,
        uri=source_uri,
        chunk=int(chunk),
        doc_version=int(doc_version),
        revision=int(revision),
    )
    if stored_at is not None:
        ref["stored"] = list(stored_at)
    return ref


def catalog_ref(namespace: str, card_type: str, card_key: str, item_key: str) -> ParkedRef:
    """The ref of a catalogue hit of the card `card_key` of `namespace`, an item's line
    with its `item_key`. How it matched is taken from the hit as served when it is
    parked."""
    return ParkedRef(section="catalog", ns=namespace, card=[card_type, card_key, item_key])


# ------------------------------------------------------------------------------ parking


def _served_items(op: str, result: Any) -> list[tuple[str, Any]]:
    """The items of `result` as the reply serves them, each with its section: a memory hit
    as its search model, any other as the handler answered it, in the order the reply
    shape's paths count them. No items of an answer that is no output model, such as a
    stored answer replayed, which parks nothing."""
    if op == "knowledge.search":
        if not isinstance(result, KnowledgeSearchOutput):
            return []
        return [("knowledge", hit) for hit in result.results]
    if op == "conversation.search":
        if not isinstance(result, ConversationSearchOutput):
            return []
        return [("conversations", hit) for hit in result.hits]
    if op == "code.bisect_candidates":
        if not isinstance(result, CodeBisectCandidatesOutput):
            return []
        return [("code", hit) for hit in result.candidates]
    if not isinstance(result, SearchOutput):
        return []
    rows = (result.memory or {}).get("results") or []
    models = list(result._memory_hits)
    out: list[tuple[str, Any]] = [
        ("memory", models[i] if i < len(models) else None) for i in range(len(rows))
    ]
    for section in PARKABLE[1:-1]:
        value = getattr(result, section, None) or {}
        out += [(section, hit) for hit in value.get("results") or []]
    return out


def _ref_of(
    section: str, hit: Any, input: BaseModel, book: RefBook | None, result: Any = None
) -> ParkedRef | None:
    """The ref a dropped hit of `result`, the answer cut, parks as; None for one that
    cannot be read again by key."""
    if hit is None:
        return None
    if section == "code":
        return _candidate_ref(hit, result)
    if section == "memory":
        return ParkedRef(
            section="memory", row=_memory_row(hit, result, getattr(input, "namespace", ""))
        )
    if section == "conversations":
        # A page reads a turn again under the caller's reach, which cannot keep it to one
        # user, so a read scoped below the namespace parks none rather than a page that
        # would serve nothing (`_serve_section`).
        if not _field(hit, "ref") or request_scope().narrowed:
            return None
        return ParkedRef(
            section=section,
            ns=str(_field(hit, "namespace") or getattr(input, "namespace", "")),
            item=str(_field(hit, "ref")),
            msg=str(_field(hit, "msg_id") or ""),
            matched_by=[str(_field(hit, "match") or "")],
        )
    key = section_ref(section, hit)
    noted = book.notes.get((section, key)) if book is not None and key is not None else None
    if noted is None:
        return None
    ref = ParkedRef(**noted)
    if section == "knowledge":
        ref.update(_shown(hit))
        if alternates := _parked_alternates(hit, book):
            ref["alternates"] = alternates
    elif section == "catalog":
        ref["matched_by"] = [str(m) for m in _field(hit, "matched_by") or ()]
    return ref


def _memory_row(hit: Any, result: SearchOutput, addressed: str) -> dict[str, Any]:
    """The row a memory hit of `result` parks as (`search_pages.parked_row`). A row of the
    namespace the memory search was addressed to names none, and under a named set that
    leaves the request's namespace (`addressed`) out that is the set's first name, which
    the row then names: a page, addressed to the request's namespace, reads, checks and
    labels the row in the one it names. A row of the request's namespace names none, as
    on the first page, and so does one of an answer that names no home, such as a page
    parked again."""
    row = search_pages.parked_row(hit)
    home = result._memory_home
    if not row.get("namespace") and home and home != addressed:
        row["namespace"] = home
    return row


def _candidate_ref(hit: Any, result: Any) -> ParkedRef | None:
    """The ref of a bisect's candidate: its PR number and the place it was read from
    (`_read_in`), with the candidate as served, whose ranking and marks a page cannot
    compute again, and for one a later PR names as the cause, the tracker that named it.
    None for one with no number, or of an answer that names no place for it."""
    number = int(_field(hit, "pr_number") or 0)
    read_in: Mapping[int, str] = getattr(result, "_read_in", None) or {}
    if not number or number not in read_in:
        return None
    ref = ParkedRef(
        section="code", item=str(number), kind="pr", tracker=read_in[number], reading=dict(hit)
    )
    if _field(hit, "named_cause_by"):
        ref["causes_in"] = str(getattr(result, "tracker_namespace", "") or "")
    return ref


def _parked_alternates(hit: Any, book: RefBook | None) -> list[ParkedRef]:
    """The refs of a document hit's `alternates`, each with why it folded, which a page
    reads again with the hit under the caller's access then; one the book holds no ref of
    is left out."""
    out: list[ParkedRef] = []
    for alt in _field(hit, "alternates") or ():
        noted = book.notes.get(("knowledge", _field(alt, "ref"))) if book is not None else None
        if noted is not None:
            out.append(ParkedRef(**noted, why=str(_field(alt, "why"))))
    return out


def _shown(hit: Any) -> ParkedRef:
    """What the answer set on a served document hit beside its chunk, which a page cannot
    compute again: how it matched, what ranked it, the chunks of its section folded into
    it, the glossary name that brought it in and the span it was narrowed to, each when
    set. A later pass of the search notes a chunk it reads again, so these come from the
    hit, not the book."""
    shown = ParkedRef(matched_by=[str(m) for m in _field(hit, "matched_by") or ()])
    if ranked_by := _field(hit, "ranked_by"):
        shown["ranked_by"] = str(ranked_by)
    if folded := _field(hit, "siblings_folded"):
        shown["siblings_folded"] = int(folded)
    if glossary_name := _field(hit, "glossary_name"):
        shown["glossary_name"] = str(glossary_name)
    if span := _span(hit):
        shown["span_at"] = span
    return shown


def _span(hit: Any) -> list[float]:
    """A narrowed document hit's span as offsets in its chunk and its similarity, which a
    page cuts from the chunk again; empty for a hit not narrowed."""
    span = [float(_field(hit, name) or 0) for name in _SPAN_FIELDS]
    return span if span[1] > span[0] else []


def _field(hit: Any, name: str) -> Any:
    """The field `name` of a served hit, a dumped one or its model."""
    return hit.get(name) if isinstance(hit, Mapping) else getattr(hit, name, None)


def continued(input: BaseModel, names: Sequence[str] | None = None) -> dict[str, Any]:
    """The arguments of the call a page continues, as sent: those its pages read with. A
    search over named namespaces keeps the readable ones alone (`names`), so no page
    stores or checks again a name the caller cannot read or that does not exist."""
    sent = input.model_dump(mode="json", exclude_unset=True)
    arguments = {k: v for k, v in sent.items() if k not in _NOT_CONTINUED}
    if names is not None:
        arguments["namespaces"] = list(names)
    return arguments


# Per op, the fields beside the query a build validates a call by, which a page carries
# as the first call sent them, so a build that takes no `page` answers it, naming `page` in
# `ignored_args`, rather than refusing it: a `conversation.search` names a query, a phrase,
# a window or a thread.
_VALIDATED_BY: Final[Mapping[str, tuple[str, ...]]] = {
    "conversation.search": ("phrase", "since", "until", "thread_id"),
}


def _next(op: str, input: Asked, handle: str) -> NextCall:
    """The call that reads the page `handle`: the handle, the budget, how the transport
    shapes the hits (`fields`, a table), what any build validates the call by (the query,
    every field the op's input requires and the op's `_VALIDATED_BY`) and the `audience`
    the request named by its argument, header or token (`reach.sent_argument`), whose
    reach the page is stored under. The list holds the first call's other arguments."""
    required = [name for name, field in type(input).model_fields.items() if field.is_required()]
    named = ("org", "namespace", "query", *required, *_VALIDATED_BY.get(op, ()), "reply_chars")
    sent = input.model_dump(mode="json", include=set(named))
    # A query may be empty: a search ordered by date that names a literal needs no word.
    arguments = {name: sent[name] for name in named if sent.get(name) is not None}
    arguments.update(reach.sent_argument())
    if isinstance(input, (SearchInput, KnowledgeSearchInput)):
        arguments.update(shaping_arguments(input))
    return NextCall(op=op, arguments={"page": handle, **arguments})


async def park(
    *, op: str, auth: AuthInfo | None, input: Asked, result: Any, kept: int, dropped: int
) -> NextCall | None:
    """Park the `dropped` items a cut left out after the first `kept` of `result`, the
    handler's answer to `input`, and return the call that reads them; None when none of
    them can be read again by key, or the answer is at another time, whose rows a page read
    today cannot serve. A list that cannot be stored raises: the fit cuts the reply with no
    `next`, saying so in `degraded` (`reply_budget.CUT_NEXT_DROPPED`). A page continues in
    its own list, writing nothing: at the first item the cut left out, or with none left
    out at the first ref the page did not read (None when it read the list to its end)."""
    if any(getattr(input, name, None) for name in _AT_ANOTHER_TIME):
        return None
    page: tuple[str, list[int], int | None] | None = getattr(result, "_parked_page", None)
    if page is not None:
        blob_key, at, end = page
        start = at[kept] if dropped else end
        if start is None:
            return None
        return _next(op, input, search_pages.make_handle(blob_key, start))
    refs = _dropped_refs(op, input, result, kept, dropped)
    if not refs:
        return None
    blob = {
        "v": PAGE_VERSION_REFS,
        "op": op,
        "args": continued(input, getattr(result, "_named", None)),
        "repo": getattr(result, "_repo_namespace", ""),
        "kept": kept,
        "refs": refs,
    }
    checked: TypeCheck | None = getattr(result, "_memory_type_check", None)
    if checked is not None and any(ref.get("section") == "memory" for ref in refs):
        # As a cut of a `memory.search` answer parks it (`memory_search_parker`).
        blob["type_check"] = checked.model_dump(mode="json")
    return _next(op, input, await _store(auth, input, blob))


def _dropped_refs(
    op: str, input: BaseModel, result: Any, kept: int, dropped: int
) -> list[ParkedRef] | None:
    """The refs of the `dropped` items a cut left out after the first `kept` of `result`
    that can be read again by key; None when the items are not the answer that was cut."""
    if not dropped:
        return []
    items = _served_items(op, result)
    if len(items) != kept + dropped:
        return None
    book = _BOOK.get()
    return [
        ref
        for section, hit in items[kept:]
        if (ref := _ref_of(section, hit, input, book, result)) is not None
    ]


async def _store(auth: AuthInfo | None, input: BaseModel, blob: dict[str, Any]) -> str:
    """Store the parked list `blob` under the identity of `input`, the call answered
    (`search_pages.page_owner`), bound to who asked (`principal_of`) and the request's read
    scope; the handle of its first item. The blob holds the call's version (`v`), op,
    arguments as sent (`args`), the repository namespace a code scope added to the
    documents searched, whose refs a page reads as that leg searched them (`repo`, "" for
    none), the items the answer kept within its budget (`kept`), which size a page's
    first window (`_first_window`), and beside the memory rows of a typed search the
    check of its own pass (`type_check`), which a page answers again."""
    content = json.dumps(
        {
            **blob,
            "principal": principal_of(auth),
            READ_SCOPE_KEY: stored_read_scope(request_scope()),
            "kept_chars": current_budget().chars,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    key = await search_pages.store_page(
        get_client(),
        **search_pages.page_owner(input),
        content=content,
        summary="search parked references",
    )
    return search_pages.make_handle(key, 0)


def _recent_blob(note: RecentNote, refs: list[ParkedRef], kept: int) -> dict[str, Any]:
    """One version 4 blob: `refs`, the hits a reply budget cut from a page of the listing
    `note` continues (empty when nothing was cut), the items the page kept, and the
    listing's cursor, digest and listed time."""
    return {
        "v": PAGE_VERSION_RECENT,
        "op": "search.query",
        "args": note.args,
        "repo": note.repo,
        "kept": kept,
        "refs": refs,
        "cursor": note.cursor,
        "scope": note.scope,
        "listed_at": note.listed_at.isoformat(),
    }


async def continue_listing(call: SearchInput, knowledge: dict[str, Any], note: RecentNote) -> None:
    """Set the knowledge section `knowledge` of a page of the listing `note` continues,
    answering `call`, to name the page of its next documents (`cut`), when any follow.
    Written here, not at a budget cut, so a call with no budget pages too; a cut of the
    reply parks its own blob with the same cursor and leaves this one to expire. A blob
    that cannot be stored fails the read, which would otherwise say the listing ended."""
    if note.cursor is None:
        return
    handle = await _store(current_auth(), call, _recent_blob(note, [], 0))
    next_call = _listing_next(call, handle, note)
    knowledge["cut"] = Cut(reason="limit", next=next_call).model_dump(exclude_none=True)


def _listing_next(call: SearchInput, handle: str, note: RecentNote) -> NextCall:
    """The call that reads the page `handle` of the listing `note` continues (`_next`),
    with the `expand` its first call sent. The page expands the documents it lists past
    its cursor under the stored `expand`, and a reply budget builds the fetch of a hit's
    shed linked items from the call's own arguments (`links_expand.shed_linked`), so the
    call carries it as it carries `fields`."""
    next_call = _next("search.query", call, handle)
    expand = note.args.get("expand")
    if expand is None:
        return next_call
    return next_call.model_copy(update={"arguments": {**next_call.arguments, "expand": expand}})


def parker(op: str) -> Callable[[Any, AuthInfo | None, BaseModel], Any]:
    """The transport's parker factory for `op`: over the handler's answer, the caller and
    the input the handler ran on. A page of a listing ordered by date (`_recent`) parks
    its dropped hits with the listing's cursor (`_recent_blob`); asked with nothing
    dropped it names nothing, since the answer names the rest of the listing itself. A
    list that cannot be stored raises, as in `park`: the reply cut with no `next` then
    keeps the listing's own continuation (`knowledge.cut`), which names its next documents."""

    def factory(result: Any, auth: AuthInfo | None, input: BaseModel) -> Any:
        assert isinstance(input, Asked)  # `PARKERS` names a parker for the searches alone

        async def park_dropped(dropped: list[Any], kept: int) -> NextCall | None:
            note = getattr(result, "_recent", None)
            if not isinstance(note, RecentNote) or not isinstance(input, SearchInput):
                return await park(
                    op=op, auth=auth, input=input, result=result, kept=kept, dropped=len(dropped)
                )
            if not dropped and not kept:
                return None
            refs = _dropped_refs(op, input, result, kept, len(dropped))
            if refs is None or (not refs and note.cursor is None):
                return None
            blob = _recent_blob(note, refs, kept)
            return _listing_next(input, await _store(auth, input, blob), note)

        return park_dropped

    return factory


def live_parker(op: str) -> Callable[[Any, AuthInfo | None, BaseModel], Any]:
    """The transport's parker factory for the live hits a cut of `op`'s answer left out,
    over the handler's answer, the caller and the input the handler ran on: it stores them
    as one live handle (`park_live`), read by position in the answer's live list."""

    def factory(result: Any, auth: AuthInfo | None, input: BaseModel) -> Any:
        # `LIVE_PARKERS` names a live parker for the relevance searches alone.
        assert isinstance(input, SearchInput | KnowledgeSearchInput)

        async def park_dropped(dropped: list[Any], kept: int) -> NextCall | None:
            hits = _live_hits(op, result)
            if not dropped or len(hits) != kept + len(dropped):
                return None  # not the answer that was cut
            return await park_live(hits[kept:], start=kept, auth=auth, input=input)

        return park_dropped

    return factory


def _live_hits(op: str, result: Any) -> list[LiveSearchHit | KnowledgeLiveHit]:
    """The live hits of `result`, `op`'s answer, in the order its reply serves them; none
    of an answer that is no output model, such as a stored answer replayed."""
    answer = KnowledgeSearchOutput if op == "knowledge.search" else SearchOutput
    live = result.live if isinstance(result, answer) else None
    return list(live.results) if live is not None else []


async def park_live(
    hits: Sequence[LiveSearchHit | KnowledgeLiveHit],
    *,
    start: int,
    auth: AuthInfo | None,
    input: SearchInput | KnowledgeSearchInput,
) -> NextCall | None:
    """Store `hits`, the live hits of the answer to `input` from its `start`-th on, as one
    live handle that only the caller's principal set pages (`handles.read`), until
    `live_handle_ttl_s`; the `live.query` call that pages it. Each row is filed under the
    namespace its source is registered in, so that namespace's erasure removes it, and
    under the call's identity and the caller's actor, so the caller's does; a hit that
    names no source is not stored. None, with the cut's counts left whole and its
    `degraded` naming the missing handle (`reply_budget.LIVE_HANDLE_UNSTORED`), when no
    hit names a namespace (`@me` of a caller who is no end user), the caller's reach
    cannot be read, or the handle is refused (`handles.store` counts the refusal) or fails
    to store (logged). No live hit, text or locator, enters a parked list."""
    live_reach = broker.request_reach(auth)
    if live_reach.unreadable:
        return None
    org = input.org
    rows: dict[str, list[dict[str, Any]]] = {}
    for rank, hit in enumerate(hits, start):
        source = hit.source
        if source is not None and (namespace := _live_namespace(auth, org, source.namespace)):
            rows.setdefault(namespace, []).append(
                {
                    "rank": rank,
                    "id": hit.id,
                    "title": hit.title,
                    "url": hit.url,
                    "provider": hit.provider,
                    "content": hit.content,
                    "source_class": hit.source_class,
                    "source_namespace": source.namespace,
                    "source_name": source.name,
                }
            )
    if not rows:
        return None
    # `KnowledgeSearchInput` declares no agent.
    agent = input.agent if isinstance(input, SearchInput) else ""
    owner = handles.owner_of(live_reach, agent=agent or "-")
    held = handles.HandleRows(rows_by_namespace=rows, columns=LIVE_HIT_COLUMNS)
    try:
        [ref] = await handles.store(org, [held], owner=owner, ttl_s=settings.live_handle_ttl_s)
    except Exception as e:  # noqa: BLE001 — an unstored live handle drops the continuation, never the reply
        log.warning("search cut: live handle not stored: %s", type(e).__name__)
        return None
    if ref is None:
        return None
    sent = input.model_dump(mode="json", include=set(_LIVE_CONTINUED), exclude_unset=True)
    return live_next(sent, ref.handle_id, ref.rows_total)


def _live_namespace(auth: AuthInfo | None, org: str, named: str) -> str:
    """The namespace a live hit's source is registered in, from the name the answer gives
    it (`@me` read as the caller's personal collection); "" for none."""
    try:
        return personal_namespace(auth, org, named)
    except ValueError:
        return ""


def live_next(call: Mapping[str, Any], handle: str, rows: int) -> NextCall:
    """The `live.query` call that reads the `rows` rows of the live handle `handle`, for the
    search whose arguments as sent are `call`: all of them, in its org, within its
    `reply_chars` when it sent one, and for the audience the request named by its argument,
    header or token (`reach.sent_argument`), whose principal set the handle is stored
    under. It pages objects, the default, whatever the search's `format`: each build of a
    rolling upgrade fences a page of objects by its rows' class (rolling upgrades, rule
    661). The parker and the transport's placeholder (`reply_budget`) both build it here."""
    arguments: dict[str, Any] = {"handle": handle, "offset": 0, "limit": rows}
    if org := call.get("org"):
        arguments = {"org": org, **arguments}
    if (reply_chars := call.get("reply_chars")) is not None:
        arguments["reply_chars"] = reply_chars
    arguments.update(reach.sent_argument())
    return NextCall(op="live.query", arguments=arguments)


# ------------------------------------------------------------------------------ serving


# The first call a parked list continues, as its op validates it.
Asked = SearchInput | KnowledgeSearchInput | ConversationSearchInput | CodeBisectCandidatesInput
# Each op whose cut parks references, with the input its first call is validated as.
_ASKED: Final[Mapping[str, type[Asked]]] = {
    "search.query": SearchInput,
    "knowledge.search": KnowledgeSearchInput,
    "conversation.search": ConversationSearchInput,
    "code.bisect_candidates": CodeBisectCandidatesInput,
}
# What a section's read of its refs gives: each surviving hit with its ref's index, in
# parked order, how many of the refs failed, and the request options it served otherwise
# than the first call sent (the answer's `applied`).
SectionPage = tuple[list[tuple[int, Any]], int, list[Applied]]


@dataclass
class PageAnswer:
    """What a page serves: each section's surviving hits with the index of their ref in
    the list, in parked order, how many of the refs it read failed, the verdict of the
    duplicate check whose records it serves ("" for a general tracker search), the index
    of the first ref it did not read (None when it read the list to its end), the leg of
    each section whose read raised (`_unread_leg`), whose refs are not counted failed,
    the options its sections served otherwise than sent, and the `type_check` its memory
    section answers (`parked_type_check`, None for a list parked without one)."""

    blob_key: str
    served: dict[str, list[tuple[int, Any]]]
    failed: int
    verdict: str = ""
    end: int | None = None
    unread: dict[str, LegCoverage] = field(default_factory=dict)
    applied: list[Applied] = field(default_factory=list)
    type_check: TypeCheck | None = None

    def hits(self, section: str) -> list[Any]:
        return [hit for _, hit in self.served.get(section, [])]

    def at(self) -> list[int]:
        """The index of each served hit's ref, in the order the reply serves them."""
        return sorted(i for hits in self.served.values() for i, _ in hits)

    def parked_page(self) -> tuple[str, list[int], int | None]:
        """Where a cut of this page continues in its list (`park`)."""
        return self.blob_key, self.at(), self.end


async def read_page(
    op: str, org: str, namespace: str, handle: str
) -> search_pages.ParkedPage | None:
    """The page `handle` names, of any version, for `op`'s reader, which dispatches on it."""
    with query_step_tag(PAGE_TAG):
        return await search_pages.read_page(
            get_client(), org, namespace, handle, version=None, op=op
        )


async def serve_page(*, op: str, found: search_pages.ParkedPage | None) -> PageAnswer | None:
    """The page `found` (as read for `op`) served under the caller's current access; None
    for the expired answer: no page, one of another version or op, or one parked for
    another principal. Under a reply budget the page reads its refs in two windows at
    most: about as many as fit its budget (`_first_window`), then
    `REFILL_PER_MISSING_HIT` for each of them that failed, as a `memory.search` page
    refills. The refs after those are left to the next page. With no budget it reads
    every ref."""
    if found is None:
        return None
    blob_key, offset, blob = found
    if (
        blob.get("v") != PAGE_VERSION_REFS
        or blob.get("op") != op
        or blob.get("principal") != principal_of(current_auth())
    ):
        return None
    refs: list[ParkedRef] = list(blob.get("refs") or [])
    asked = _asked(op, blob.get("args") or {})
    # A page carries text from each namespace its refs name, as the search did: the
    # request's capture is narrowed to theirs in each org (`build_plan`).
    for org, namespaces in _namespaces(asked, refs[offset:]).items():
        await narrow_to(org, namespaces)
    verdict = next((str(ref["verdict"]) for ref in refs if ref.get("verdict")), "")
    answer = PageAnswer(blob_key, {}, 0, verdict)
    first = _first_window(blob, len(refs))
    start = offset
    # The refs of a search over named namespaces are read again over those the caller
    # still reads, as that search read them.
    names = (await named_set(asked)).readable if isinstance(asked, SearchInput) else None
    with query_step_tag(PAGE_TAG), _unnoted(), named_scope(asked.org, names):
        for refill in (False, True):
            missing = first - len(answer.at())
            if start >= len(refs) or missing <= 0:
                break
            end = min(len(refs), start + (REFILL_PER_MISSING_HIT * missing if refill else first))
            await _serve_window(op, asked, blob, [(i, refs[i]) for i in range(start, end)], answer)
            start = end
        # Read as its rows were: over the names a named set's reader still reads.
        answer.type_check = await parked_type_check(
            asked.org, asked.namespace, blob.get("type_check")
        )
    answer.end = start if start < len(refs) else None
    return answer


def _first_window(blob: Mapping[str, Any], total: int) -> int:
    """How many of the `total` refs of `blob` a page reads at first: as many as the first
    answer kept, scaled by the page's budget against the one they were kept within, and
    no fewer than `FIRST_WINDOW_MIN_REFS`; all of them with no budget."""
    chars = current_budget().chars
    if chars is None:
        return total
    kept, within = int(blob.get("kept") or 0), int(blob.get("kept_chars") or 0)
    scaled = math.ceil(kept * chars / within) if within else kept
    return max(FIRST_WINDOW_MIN_REFS, scaled)


async def _serve_window(
    op: str,
    asked: Asked,
    blob: Mapping[str, Any],
    window: list[tuple[int, ParkedRef]],
    answer: PageAnswer,
) -> None:
    """Serve the refs of `window`, each with its index, into `answer`, the sections at
    once. A section whose read raises gets its leg (`_unread_leg`), and is not read again
    in a later window."""
    by_section: dict[str, list[tuple[int, ParkedRef]]] = {}
    for i, ref in window:
        by_section.setdefault(str(ref.get("section") or ""), []).append((i, ref))
    names = [s for s in PARKABLE if s in by_section and s not in answer.unread]
    outcomes = await asyncio.gather(
        *(_serve_section(s, asked, blob, by_section[s]) for s in names),
        return_exceptions=True,
    )
    answer.failed += sum(len(refs) for s, refs in by_section.items() if s not in PARKABLE)
    for name, outcome in zip(names, outcomes, strict=True):
        if isinstance(outcome, Exception):
            answer.unread[name] = _unread_leg(op, name, outcome)
            continue
        if isinstance(outcome, BaseException):
            raise outcome  # a cancellation is not a section that failed
        hits, missed, applied = outcome
        answer.served.setdefault(name, []).extend(hits)
        answer.failed += missed
        answer.applied += [entry for entry in applied if entry not in answer.applied]


def _unread_leg(op: str, section: str, error: Exception) -> LegCoverage:
    """The leg of `section` when its read raised `error`: `refused` when it refused the
    caller, as the search it continues does, with no note; else `unavailable` with the
    error's code, as a search's failed section is, noted in `degraded`."""
    if isinstance(error, AuthInsufficientError):
        return LegCoverage(leg=section, state="refused", reason="not_permitted")
    degradations.partial(op, "page_section_unread", error)
    return LegCoverage(leg=section, state="unavailable", reason=error_code(error))


def _namespaces(asked: Asked, refs: Sequence[ParkedRef]) -> dict[str, list[str]]:
    """The namespaces a page of `refs` reads, by org: the one the search addressed and
    each a ref or a document hit's alternate was served in, in the request's org; a
    tracker record's in the org it was read in."""
    named: dict[str, set[str]] = {asked.org: {asked.namespace}}
    for one in (each for ref in refs for each in (ref, *(ref.get("alternates") or ()))):
        namespace = one.get("ns") or (one.get("row") or {}).get("namespace") or ""
        named.setdefault(str(one.get("org") or asked.org), set()).add(str(namespace))
    return {at: sorted(namespaces - {""}) for at, namespaces in named.items()}


def _asked(op: str, args: Mapping[str, Any]) -> Asked:
    """The first call of a parked list as `op` took it, from the arguments it parked."""
    return _ASKED.get(op, SearchInput).model_validate(args)


async def _serve_section(
    section: str, asked: Asked, blob: Mapping[str, Any], refs: list[tuple[int, ParkedRef]]
) -> SectionPage:
    if section == "code":
        # Only a bisect's list parks a candidate, and it parks nothing else.
        assert isinstance(asked, CodeBisectCandidatesInput)
        from server.code.app import parked_reads as code_reads

        hits, missed = await code_reads.serve_parked_candidates(asked.org, asked.namespace, refs)
        return hits, missed, []
    assert not isinstance(asked, CodeBisectCandidatesInput)
    if section == "knowledge":
        from server.knowledge.app import parked_reads

        return await parked_reads.serve_parked_chunks(
            _knowledge_input(asked, blob), refs, repo_namespace=str(blob.get("repo") or "")
        )
    # Only a `search.query` list parks a hit of another section, and of the two others
    # a `conversation.search` list parks its turns.
    assert not isinstance(asked, KnowledgeSearchInput)
    if section == "memory":
        assert isinstance(asked, SearchInput)
        hits, missed = await _serve_memory(asked, blob, refs)
    elif section == "catalog":
        hits, missed = await _serve_catalog(_knowledge_input(asked, blob), refs)
    elif request_scope().narrowed:
        # As the fresh `search.query`: a read scoped below the namespace gets neither. A
        # `conversation.search` under one parks no turn (`_ref_of`).
        hits, missed = [], len(refs)
    elif section == "conversations":
        hits, missed = await _serve_conversations(asked, refs)
    else:
        assert isinstance(asked, SearchInput)
        hits, missed = await tracker_reads.serve_parked_records(refs)
        await _label_records(refs, hits)
    return hits, missed, []


async def _label_records(refs: list[tuple[int, ParkedRef]], records: list[tuple[int, Any]]) -> None:
    """Label each served tracker record in the org its ref was read in (`label_issues`),
    which a record does not name."""
    org_of = {i: str(ref.get("org") or "") for i, ref in refs}
    by_org: dict[str, list[dict[str, Any]]] = {}
    for i, record in records:
        by_org.setdefault(org_of[i], []).append(record)
    for org, held in by_org.items():
        await label_issues(org, held)


async def _serve_catalog(
    asked: KnowledgeSearchInput, refs: list[tuple[int, ParkedRef]]
) -> tuple[list[tuple[int, Any]], int]:
    """Each parked card read again as the caller is shown it now, in the namespaces the
    fresh search read (`catalog_section.scope`): the knowledge scope of `asked`, under its
    `sources` and `kinds`, which narrow the namespaces before their limit applies. As on a
    continued listing, a source gone since selects nothing instead of being refused."""
    from server.knowledge.app import catalog_section
    from server.knowledge.app.knowledge_search import resolve_scope

    read = await resolve_scope(asked, refuse=False)
    return await catalog_section.serve_parked(asked.org, frozenset(read.namespaces), refs)


def _knowledge_input(asked: Asked, blob: Mapping[str, Any]) -> KnowledgeSearchInput:
    """The `knowledge.search` input the fresh search `asked`, parked in `blob`, ran its
    documents with, in the order it was served in: by date for a listing's page, else by
    relevance, the one order a `search.query` that parks a list of another version
    serves its documents in. The order rule is not run again: a first call an older
    build served may hold no word and no filter."""
    if isinstance(asked, KnowledgeSearchInput):
        return asked
    # Only a `search.query` list parks a document beside its other sections.
    assert isinstance(asked, SearchInput)
    order: Order = "recent" if blob.get("v") == PAGE_VERSION_RECENT else "relevance"
    return knowledge_input(asked, asked.namespace_scope or "all_mine", order=order)


async def _serve_memory(
    asked: SearchInput, blob: Mapping[str, Any], refs: list[tuple[int, ParkedRef]]
) -> tuple[list[tuple[int, Any]], int]:
    rows = [dict(ref.get("row") or {}) for _, ref in refs]
    shaped = MemorySearchInput(
        org=asked.org,
        namespace=asked.namespace,
        agent="*",
        query=asked.query,
        tags=list(asked.tags),
        tags_every=asked.tags_every,
        exclude_tags=list(asked.exclude_tags),
        recipe=asked.recipe,
        short_summaries=True,
        reviewed_only=asked.reviewed_only,
        **memory_shaping(asked),
    )
    shaped._larger_budget_next = SEARCH_QUERY_LARGER_BUDGET_NEXT
    shaped._names_replaced = True
    served, missed = await serve_parked_rows(shaped, rows, read_scope=blob.get(READ_SCOPE_KEY))
    return [(refs[at][0], hit) for at, hit in served], missed


async def _serve_conversations(
    asked: SearchInput | ConversationSearchInput, refs: list[tuple[int, ParkedRef]]
) -> tuple[list[tuple[int, Any]], int]:
    """Each parked turn read again by its ref, as `conversation.get` reads one with no
    window: in the namespace that holds its session, under the caller's reach there. One
    read of the caller's fan-out, reach and labels serves every turn
    (`read_turns_around`). Its excerpt is centred on the first call's words, as the
    search centred it, and a turn of a namespace that records no conversations is
    labelled `personal`, as a search labels it (`label_turn`)."""
    addressed = asked.namespace
    words = (
        (asked.query, asked.phrase)
        if isinstance(asked, ConversationSearchInput)
        else conversation_words(asked)
    )
    reads = await read_turns_around(
        asked.org,
        addressed,
        [parse_ref(str(ref.get("item") or "")) for _, ref in refs],
        window=0,
        max_chars=settings.conversation_search_excerpt_chars,
        needles=excerpt_needles(*words),
    )
    served: list[tuple[int, Any]] = []
    for (i, ref), read in zip(refs, reads, strict=True):
        turn = next((t for t in read.turns if t.ref == ref.get("item")), None)
        if not read.found or turn is None or (read.namespace or addressed) != ref.get("ns"):
            continue
        hit = _ConversationHit(
            ref=turn.ref,
            thread_id=read.thread_id,
            msg_id=str(ref.get("msg") or ""),
            said=turn.said,
            ts=turn.ts,
            title=read.title,
            by=turn.by,
            content_excerpt=turn.content,
            namespace="" if read.namespace == addressed else read.namespace,
            source=read.source or "conversation",
            match=_match(ref),
            deletable=read.deletable,
        ).model_dump()
        label_turn(hit, read._recorded)
        served.append((i, hit))
    return served, len(refs) - len(served)


def _match(ref: ParkedRef) -> Any:
    """How the first answer matched a parked turn (`_ConversationHit.match`)."""
    match = (ref.get("matched_by") or ["lexical"])[0]
    return match if match in ("lexical", "semantic", "both") else "lexical"


def page_coverage(answer: PageAnswer, *, view: Any) -> Coverage:
    """The coverage of a page: one leg per section it read refs of, searched, or as its
    read ended when it raised (`PageAnswer.unread`), and the refs that failed as
    `changed_since_page`."""
    cov = Coverage(complete=True, summary="")
    for section in PARKABLE:
        hits = len(answer.served.get(section, ()))
        if (leg := answer.unread.get(section)) is not None:
            coverage_add_leg(cov, leg.model_copy(update={"hits": hits}))
        elif section in answer.served:
            coverage_add_leg(cov, LegCoverage(leg=section, state="searched", hits=hits))
    coverage_withhold(cov, "changed_since_page", answer.failed)
    empty = not any(answer.served.values())
    return finish_coverage(cov, empty=empty, view=view)


def expired_coverage(leg: str, *, view: Any) -> Coverage:
    """The coverage of the expired answer: its one leg found no page to serve."""
    cov = Coverage(complete=False, summary="")
    coverage_add_leg(cov, LegCoverage(leg=leg, state="not_found", hits=0))
    return finish_coverage(cov, empty=True, view=view)


async def search_query_page(
    input: SearchInput, found: search_pages.ParkedPage
) -> SearchOutput | None:
    """`search.query`'s answer to a version 3 page; None for the expired answer."""
    answer = await serve_page(op="search.query", found=found)
    if answer is None:
        return None
    sections = await _page_sections(input, answer)
    coverage = page_coverage(answer, view=input.coverage)
    metrics.record_coverage("search.query", coverage)
    out = SearchOutput.model_validate({**sections, "coverage": coverage, "applied": answer.applied})
    out._memory_hits = answer.hits("memory")
    out._parked_page = answer.parked_page()
    return out


async def _page_sections(input: SearchInput, answer: PageAnswer) -> dict[str, Any]:
    """The sections of a `search.query` page that serves `answer`'s hits, each hit with
    its audience label as this request reads it, as a fresh search labels its hits: a
    document's, a catalogue card's and a tracker record's from its read, the record's in
    the org it was read in (`_label_records`), a memory's (`label_memory_hits`) and every
    other's (`label_sections`) from a lookup over the namespaces they are stored in,
    which a parked memory row names (`_memory_row`)."""
    from server.knowledge.app import parked_reads

    memory, documents = answer.hits("memory"), answer.hits("knowledge")
    await label_memory_hits(input.org, input.namespace, memory)
    results = [hit.model_dump() for hit in documents]
    knowledge: dict[str, Any] = {
        "results": results,
        "code_note": parked_reads.served_note(documents),
    }
    if folded := hit_copies.dumped_folds(results):
        knowledge["dedupe_collapsed"] = folded
    sections: dict[str, Any] = {
        "memory": memory_section(
            parked_rows_output(memory, answer.type_check).model_dump(),
            input.query,
            input.namespace,
        ),
        "knowledge": knowledge,
        "profile": {},
        "conversations": {"results": answer.hits("conversations")},
    }
    if catalog := answer.hits("catalog"):
        sections["catalog"] = {"results": catalog}
    if tracker := answer.hits("tracker"):
        # A duplicate check's records keep its verdict, over the trackers they come from.
        sections["tracker"] = (
            {
                "verdict": tracker_reads.served_verdict(answer.verdict, tracker),
                "namespaces": sorted({record["namespace"] for record in tracker}),
                "results": tracker,
            }
            if answer.verdict
            else {"mode": "search", "results": tracker}
        )
    await label_sections(input.org, sections, namespace=input.namespace)
    return sections


async def search_query_recent_page(
    input: SearchInput, found: search_pages.ParkedPage
) -> SearchOutput | None:
    """`search.query`'s answer to a version 4 page, a page of a listing ordered by date;
    None for the expired answer: one of another op, or parked for another principal.

    It serves the parked refs (`_served_refs`), then the documents after the listing's
    cursor (`_listed_on`), and names the page of the next ones when any follow. Every
    page answers the facet counts of the whole filter set at its top level, as the first
    does. `set_changed` says whether the scope digests otherwise than on the first page
    or a document it lists was written since (`parked_reads.written_since`); absent when
    that cannot be told."""
    blob_key, _, blob = found
    if (
        blob.get("v") != PAGE_VERSION_RECENT
        or blob.get("op") != "search.query"
        or blob.get("principal") != principal_of(current_auth())
    ):
        return None
    args = dict(blob.get("args") or {})
    asked = SearchInput.model_validate(args)
    cursor = blob.get("cursor")
    note = RecentNote(
        cursor if isinstance(cursor, str) else None,
        str(blob.get("scope") or ""),
        datetime.fromisoformat(str(blob.get("listed_at"))),
        args,
        str(blob.get("repo") or ""),
    )
    # The refs and the documents past the cursor are read over the names of a named set
    # the caller still reads, checked once for both.
    named = await named_set(asked)
    answer = await _served_refs(asked, blob_key, blob, named.readable)
    sections = await _page_sections(input, answer)
    listed = await _listed_on(asked, answer, note, named)
    if listed.section is not None:
        sections["knowledge"] = _joined(sections["knowledge"], listed.section)
    applied = [*answer.applied, *(a for a in listed.applied if a not in answer.applied)]
    coverage = _listing_coverage(
        answer, listed.coverage, listed.counted, listed.expanded, view=input.coverage
    )
    metrics.record_coverage("search.query", coverage)
    if listed.note.cursor is not None:
        await continue_listing(input, sections["knowledge"], listed.note)
    out = SearchOutput.model_validate(
        {
            **sections,
            "coverage": coverage,
            "applied": applied,
            "set_changed": listed.changed,
            "facet_counts": listed.counted.counts,
        }
    )
    out._memory_hits = answer.hits("memory")
    out._recent = listed.note
    return out


async def _served_refs(
    asked: SearchInput,
    blob_key: str,
    blob: Mapping[str, Any],
    names: tuple[str, ...] | None,
) -> PageAnswer:
    """The refs of the listing's page `blob` read again as a version 3 page reads them,
    all in one window, over a named set's readable names `names`, and kept in the book,
    so a cut of this page parks them again beside the cursor. No window is needed: they
    are the hits a reply budget cut from one page of the listing, at most the `top_k` of
    each section a search by date serves (knowledge and conversations), and a cut of this
    page parks the ones it leaves out instead of naming where its own list continues, as
    a version 3 page does."""
    refs: list[ParkedRef] = list(blob.get("refs") or [])
    for org, namespaces in _namespaces(asked, refs).items():
        await narrow_to(org, namespaces)
    answer = PageAnswer(blob_key, {}, 0)
    if refs:
        with query_step_tag(PAGE_TAG), named_scope(asked.org, names):
            await _serve_window("search.query", asked, blob, list(enumerate(refs)), answer)
    return answer


class _ListedOn(NamedTuple):
    """What a listing's page read past its cursor (`_listed_on`): the note of where the
    listing continues, the knowledge section it listed and that run's coverage (None
    when it did not run), whether the listing changed since its first page (None when
    that cannot be told), the options the run or the counts read alone served otherwise
    than sent, and the facet counts of the whole filter set: the run's, or read alone
    when it did not run."""

    note: RecentNote
    section: dict[str, Any] | None = None
    coverage: Coverage | None = None
    changed: bool | None = None
    applied: tuple[Applied, ...] = ()
    counted: Counted = Counted()
    expanded: LegCoverage | None = None


async def _listed_on(
    asked: SearchInput, answer: PageAnswer, note: RecentNote, named: Named
) -> _ListedOn:
    """The documents after the cursor of the listing `note` continues, when it has one
    and the refs `answer` served left room in the knowledge section's `top_k`: the
    knowledge section runs from the cursor under the first call's arguments `asked`, its
    `recheck_permissions` included, over the scope the caller reads now (a named set's
    readable names, `named`, checked once for the page), and its cursor is the next
    page's. With `expand`, the documents it lists carry their linked items as on the
    first page (`_expanded_on`); the parked refs carry none. When it does not run the
    listing keeps its cursor, and the facet counts the first call asked for are read
    alone (`_counted_alone`), a `facet_values` past its ceiling named in `applied` as on
    the first page. When it fails the listing ends there, its coverage naming the leg that
    failed: a next page from the same cursor would repeat the failure, and the caller
    searches again. A source the first call named that is gone selects nothing
    (`build_plan`'s `continued`) and changes the scope's digest. Nothing is read for a
    first call that searched no documents, whose note holds neither a cursor nor a scope."""
    from server.knowledge.app.repo_docs import RepoSearchRequest
    from server.memory.app.loom_search.fanout import SERVED_APPLIED, search_sections
    from server.memory.app.loom_search.handler import expanding_for
    from server.memory.app.loom_search.plan import build_plan
    from server.memory.app.loom_search.sections import BudgetDeadline

    if note.cursor is None and not note.scope:
        return _ListedOn(note)
    room = asked.top_k - len(answer.served.get("knowledge", ()))
    # The page rechecks the top of what it lists as the first did: a hit an earlier page
    # left out as revoked after its last kept row is read again here.
    leg = asked.model_copy(update={"top_k": max(room, 1), "sections": ["knowledge"], "live": False})
    plan = await build_plan(leg, cursor=note.cursor, continued=True, named=named)
    section: dict[str, Any] | None = None
    coverage: Coverage | None = None
    applied: tuple[Applied, ...] = ()
    counted = Counted()
    expanded: LegCoverage | None = None
    if note.cursor is not None and room > 0:
        expanding = await expanding_for(leg, plan)
        payload, coverage = await search_sections(plan, BudgetDeadline())
        section = payload["knowledge"]
        # A page in date order sets `next_cursor`, None at the listing's end; a failed
        # run sets none.
        note = note._replace(cursor=section.pop("next_cursor", None))
        # The search's counts answer the request, not its section; their leg is in
        # `coverage`.
        counted = Counted(_FACET_COUNTS.validate_python(section.pop("facet_counts", None)))
        applied = tuple(payload.get(SERVED_APPLIED, []))
        expanded = await _expanded_on(asked, expanding, section)
        applied += tuple(expanding.applied) if expanding is not None else ()
    elif asked.facet_counts and plan.knowledge is not None:
        prepared, read = plan.knowledge
        counted = await _counted_alone(prepared, read)
        if isinstance(prepared, RepoSearchRequest):
            applied = prepared.base.facets.applied
    changed = None
    if plan.knowledge is not None and isinstance(plan.knowledge[0], RepoSearchRequest):
        changed = await _changed(plan.knowledge[0].base, plan.knowledge[1], note)
    return _ListedOn(note, section, coverage, changed, applied, counted, expanded)


async def _expanded_on(
    asked: SearchInput, expanding: links_expand.Expanding | None, section: dict[str, Any]
) -> LegCoverage | None:
    """The linked items of the hits a listing's page lists past its cursor, added last
    as the first page adds them, so none moves, adds or drops a hit, and their leg."""
    with private_work() if mirror_marked() else nullcontext():
        return await links_expand.decorate(
            asked.org,
            asked.namespace,
            expanding,
            section.get("results") or [],
            op="search.query",
        )


async def _counted_alone(prepared: RepoSearchRequest | Exception, read: ReadPlan) -> Counted:
    """The facet counts of a listing's page whose knowledge section does not run, read
    with no search over the section's scope `prepared` under its source access `read`
    (`knowledge_search.counted_alone`). A scope that could not be prepared, or a count
    read refused, leaves them unread and the page served, as a knowledge section that
    fails does: the error's code is the reason of their `unavailable` leg."""
    from server.knowledge.app.knowledge_search import counted_alone

    if isinstance(prepared, Exception):
        return _counts_unavailable(prepared)
    try:
        return await counted_alone(prepared.base, read)
    except LoomServerError as refused:  # the refusal `facet_reads.joined` raises
        return _counts_unavailable(refused)


def _counts_unavailable(error: Exception) -> Counted:
    """The facet counts of a page that could not read them: none, and their leg
    `unavailable` under `error`'s code."""
    return Counted(
        leg=LegCoverage(leg="facet_counts", state="unavailable", reason=error_code(error))
    )


def _joined(served: dict[str, Any], listed: dict[str, Any]) -> dict[str, Any]:
    """The knowledge section of a listing's page: the hits its refs served (`served`),
    then those the section `listed` past the cursor, with the section's other fields and
    the copies folded into them all."""
    joined = {**listed, "results": [*served["results"], *(listed.get("results") or [])]}
    if served["results"] and not listed.get("code_note"):
        joined["code_note"] = served.get("code_note", "")
    if folded := hit_copies.dumped_folds(joined["results"]):
        joined["dedupe_collapsed"] = folded
    else:
        joined.pop("dedupe_collapsed", None)
    return joined


async def _changed(request: SearchRequest, read: ReadPlan, note: RecentNote) -> bool | None:
    """Whether the listing `note` continues changed since its first page, as the search
    `request` reads it now under the source access `read`: its scope digests otherwise,
    or a document it lists was written since; None when the check could not read."""
    from server.knowledge.app import parked_reads

    if parked_reads.scope_digest(request) != note.scope:
        return True
    try:
        with query_step_tag(PAGE_TAG):
            return await parked_reads.written_since(request, read, note.listed_at)
    except Exception as error:  # noqa: BLE001 — the page is served without the check
        degradations.partial("search.query", "set_changed_unread", error)
        return None


def _listing_coverage(
    answer: PageAnswer,
    fresh: Coverage | None,
    counted: Counted,
    expanded: LegCoverage | None,
    *,
    view: Any,
) -> Coverage:
    """The coverage of a listing's page: that of the knowledge section's run past the
    cursor (`fresh`, None when it did not run), its knowledge leg counting the refs'
    hits too, and a leg per other section whose refs it read, as a version 3 page names
    them (`page_coverage`); then the leg of its facet counts, the run's or that of those
    read alone (`counted`), when they left something out, and the run's `links_expand`
    leg (`expanded`) when it expanded its hits. A run that served keeps its
    leg when the read of the knowledge refs raised, `partial` for the refs it left
    unread. When the page answers counts, `facet_counts_scope` says they cover the
    filters."""
    cov = Coverage(complete=True, summary="") if fresh is None else fresh.model_copy(deep=True)
    knowledge = next((leg for leg in cov.legs if leg.leg == "knowledge"), None)
    counting = next((leg for leg in cov.legs if leg.leg == "facet_counts"), counted.leg)
    cov.legs = []
    for section in PARKABLE:
        hits = len(answer.served.get(section, ()))
        unread = answer.unread.get(section)
        if section == "knowledge" and knowledge is not None and knowledge.state in SERVED_STATES:
            update: dict[str, Any] = {"hits": hits + (knowledge.hits or 0)}
            if unread is not None and knowledge.state == "searched":
                update |= {"state": "partial", "reason": unread.reason}
            coverage_add_leg(cov, knowledge.model_copy(update=update))
        elif unread is not None:
            coverage_add_leg(cov, unread.model_copy(update={"hits": hits}))
        elif section == "knowledge" and knowledge is not None:
            coverage_add_leg(cov, knowledge.model_copy(update={"hits": hits}))
        elif section in answer.served:
            coverage_add_leg(cov, LegCoverage(leg=section, state="searched", hits=hits))
    if counting is not None:
        coverage_add_leg(cov, counting)
    if expanded is not None:
        coverage_add_leg(cov, expanded)
    coverage_withhold(cov, "changed_since_page", answer.failed)
    empty = not any(leg.hits for leg in cov.legs)
    out = finish_coverage(cov, empty=empty, view=view)
    if counted.counts is not None:
        out.facet_counts_scope = "filters"
    return out


__all__ = [
    "PAGE_VERSION_RECENT",
    "PAGE_VERSION_REFS",
    "PARKABLE",
    "PageAnswer",
    "ParkedRef",
    "RefBook",
    "catalog_ref",
    "chunk_ref",
    "continue_listing",
    "continued",
    "expired_coverage",
    "note",
    "note_records",
    "noting",
    "page_coverage",
    "park",
    "parker",
    "read_page",
    "ref_book",
    "search_query_page",
    "search_query_recent_page",
    "section_ref",
    "serve_page",
]
