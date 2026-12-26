"""Decisions as first-class records.

`decision.record` writes a typed `decision` record (built-in schema), a
searchable memory row under the same key, and causal edges to what led to it.
`decision.precedents` is semantic search over past decisions, optionally
within a category. `decision.outcome` records what actually happened and credits
the memories the deciding run used. `decision.review` is a person's
confirmation, correction or mark of a decision, or its withdrawal;
`decision.review_queue` lists the decisions mined from a meeting, a chat, an email
thread or an issue thread that wait for one, and the decisions marked wrong. Handlers:
server/memory/app/decision.py, server/memory/app/decision_review.py for decision.review
and server/memory/app/review_queue.py for decision.review_queue.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, model_validator
from pydantic_core import PydanticCustomError

from server.core.content_tag import CONTENT
from server.core.input_bounds import ClosedModel
from server.core.naming import SENTINEL
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.knowledge.api.models_discussion import LowConfidenceSpan
from server.knowledge.api.models_knowledge import NamedNamespaces
from server.memory.api.models_common import FileRefs, IdentityName, RecordTime
from server.memory.api.models_trust import (
    Confirmation,
    DecisionPeopleOut,
    DecisionTrustOut,
    QuoteOut,
)
from server.memory.api.models_upstream import NotLive, SettledNote
from server.memory.domain.decision_schema import Stage
from server.memory.domain.provenance import DeclaredSourceClass
from server.memory.domain.review_state import MAX_NOTE_CHARS, MAX_REASON_CHARS, CallerReview
from server.memory.domain.use_guidance import UseGuidance
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD, MCP_HIDDEN
from server.operations.reply_shape import ReplyChars, ReplyResume


class EvidenceRef(ClosedModel):
    """A stored meeting or chat turn that states who decided, who carries the decision out
    or when it is due, named by its document and its turn or its time in the recording."""

    # The namespace holding the document, one you can read; `@me` for your personal
    # collection; '' is the decision's.
    namespace: str = Field(default="", max_length=200)
    # The document, as knowledge.get names it.
    source_uri: str = Field(min_length=1, max_length=2048)
    # The turn (1-based, as a decision's quote names it); the turns either side are read
    # with it. Send this or `offset_ms`.
    turn: int | None = Field(default=None, ge=1)
    # Milliseconds into the recording; the turns said within 30 seconds of it are read.
    # Send this or `turn`.
    offset_ms: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _one_place(self) -> EvidenceRef:
        if (self.turn is None) == (self.offset_ms is None):
            raise PydanticCustomError(
                "evidence_ref_invalid", "an evidence reference names `turn` or `offset_ms`"
            )
        return self


class DecisionRecordInput(PerItemInput, AudienceInput):
    org: str
    namespace: str
    agent: str
    user_id: IdentityName = Field(default=SENTINEL)
    session_id: IdentityName = Field(default=SENTINEL)
    # The run this decision was made in (run.begin). Joins the decision to the
    # ledger and lets decision.outcome credit the memories the run used.
    run_id: str = Field(default=SENTINEL)
    # category + scenario identify the decision: re-deciding the same scenario
    # supersedes the earlier record (history keeps it).
    category: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=120)
    # The situation that needed deciding; `decision.precedents` matches a query against
    # the decision's statement, which opens with the scenario.
    scenario: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=2000)
    # Why this outcome was chosen.
    reasoning: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=4000)
    # What was decided.
    outcome: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=1000)
    # What was considered and not chosen — the field every "why not X"
    # question needs and most decision logs omit. The record keeps each one up to 300
    # characters, a longer one cut at a space (or between two CJK characters) and ending
    # in "…".
    alternatives: Annotated[list[str], LEDGER_WITHHELD] = Field(default_factory=list, max_length=10)
    # The decider's confidence, 0-1; 0 records none (the memory row and edges then
    # carry 1.0).
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    # "decided" (default), or "proposed" for an option put forward and not yet chosen or
    # built (a proposal, a plan, an action item); unrelated to memory.set's `proposed`, a
    # fact on trial. A proposed decision's statement reads "Proposed ..." instead of
    # "Decided ...", and its row is tagged `decision:proposed`; recording it again as
    # "decided", or recording its outcome with decision.outcome, drops both.
    stage: Stage = "decided"
    # Who decided, a person or an agent; "" records the calling `agent`. An email of
    # someone with a Loom account, or a person's address, links the person; other text is
    # kept as a name and is not linked. The server sets how it is known
    # (`people.decision_maker_basis`): a decision maker left out or equal to the caller is
    # `self`.
    decision_maker: str = Field(default="", max_length=200)
    # Who carries the decision out; "" records none. An email of someone with a Loom
    # account, or a person's address, links the person; other text is kept as a name and
    # is not linked.
    owner: str = Field(default="", max_length=200)
    # The date the owner committed to; null records none.
    due: date | None = None
    # Stored meeting or chat turns that state the decision maker, the owner or the due
    # date, at most 10: the only way a field is stored as `stated`. Each field is checked
    # against the turns you can read; one they do not state is stored as `asserted`. A
    # person signed in to their own session needs none: their fields are `reviewed`.
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=10)
    # What prompted the decision; never flagged. Each key becomes a `caused` edge
    # (memory.link) with this call as its evidence. Direction: cause → this decision.
    caused_by: list[str] = Field(default_factory=list, max_length=20)
    # What shaped the decision without causing it; never flagged. Each key becomes an
    # `influenced` edge.
    influenced_by: list[str] = Field(default_factory=list, max_length=20)
    # Memory keys of facts that must stay true for this decision to hold: when one
    # changes, the decision is flagged. Each becomes a `depends_on` edge from the
    # decision's key, written again (settling its note) when named again; an edge an
    # earlier call wrote stays until memory.link removes it.
    depends_on: list[str] = Field(default_factory=list, max_length=20)
    # Extra tags on the memory row, beside `decision` and `decision:category:<category>`;
    # a `decision:proposed` tag here is dropped (set it with `stage`).
    tags: list[str] = Field(default_factory=list, max_length=16)
    # Real-world time the decision took effect, between 1970 and 2106; None = now.
    valid_at: RecordTime | None = None
    # The repo files this decision governs (repo-relative path or bare filename);
    # memory.for_file serves it before an edit of them. Unset = detected from the
    # decision's text; a rewrite that detects none keeps the row's; [] clears.
    files: FileRefs | None = None
    # Declare that this decision was derived from other content (`derived`) or came
    # from outside (`external`, `imported`). The server decides every other
    # class from the token and the operation; a body may only downgrade.
    source_class: DeclaredSourceClass | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # The file path, document id or URL this decision was taken from, cited on its hits.
    source_resource_id: str = ""
    # How the person answered, `in_session` for a question your person answered in this
    # session (needs your own run in `run_id`); any other value is not stored as given.
    answered_via: str = Field(default="", max_length=32, json_schema_extra=MCP_HIDDEN)
    # Keys of decisions in this namespace that this one replaces, at most 5: each leaves
    # `superseded` with this decision as its successor, unless `supersedes_skipped` names
    # it; refused with stage `proposed` (422 `supersedes_proposed`).
    supersedes: list[str] = Field(default_factory=list, max_length=5)


class SupersedeSkipped(BaseModel):
    """A `supersedes` key left as it was, with why."""

    key: str
    # `unknown` (no live decision you can read at the key), `same_key` (the key this call
    # records) or `not_permitted` (a decision of another person or session, a pinned,
    # locked or more trusted one, or this decision waits for review).
    reason: Literal["unknown", "same_key", "not_permitted"]
    # The reason in words.
    message: str


class RestingDocumentOut(BaseModel):
    """A document resting on a decision, as you may read it."""

    namespace: str
    source_uri: str
    # Its title, else its source_uri.
    title: str
    # The document's class when it was copied from outside Loom (`imported` or
    # `external`): a synced or mirrored document's title is then fenced as data over MCP;
    # '' otherwise, and for one named by its source_uri.
    source_class: str = ""


class DecisionRecordOutput(AudienceEcho):
    # The decision's key, derived from category + scenario; pass it to
    # `decision.outcome` and `memory.chain`.
    memory_key: str
    # The id of the `decision` record version written.
    record_id: str
    # True when an active decision for the same category + scenario existed
    # and is now superseded by this one.
    superseded_prior: bool = False
    # How many `caused` / `influenced` edges were written; a failed link is skipped.
    edges_written: int = 0
    # The depends_on keys now linked.
    depends_on_linked: list[str] = Field(default_factory=list)
    # depends_on keys no memory has ever been written at, still linked: check them for a
    # typo. Such a key raises nothing until it is written, and its first write raises
    # nothing.
    depends_on_unknown: list[str] = Field(default_factory=list)
    # depends_on keys with memory history and no live row, still linked: rest on the
    # successor_key instead, where there is one.
    upstream_not_live: list[NotLive] = Field(default_factory=list)
    # A depends_on edge written raises a note when its upstream changes.
    watches_upstream: bool = False
    # Each upstream change this call cleared, with every row it cleared it on: a
    # depends_on edge written again clears its note on every row at the decision's key,
    # and new decision text clears every note on the decision's own row. A read in the
    # next few seconds may still show a note listed here.
    notes_settled: list[SettledNote] = Field(default_factory=list)
    # How the answer came, as stored: `in_session` when the call's run is the caller's own,
    # `mcp` over MCP, `agent_http` for a call whose consumer is `loom-cli-agent`; ''
    # otherwise.
    answered_via: str = ""
    # The person the decision is for, set by the server (the run's person for an
    # `in_session` decision); '' for anyone.
    addressed_to: str = ""
    # The `supersedes` keys superseded behind this decision, in the order sent; the same
    # call sent again answers them here again.
    superseded_keys: list[str] = Field(default_factory=list)
    # The `supersedes` keys not superseded, each with why.
    supersedes_skipped: list[SupersedeSkipped] = Field(default_factory=list)
    # Documents you can read that rest on a decision this call changed (one it superseded,
    # or this key when its claims changed). At most 20.
    resting_documents: list[RestingDocumentOut] = Field(default_factory=list)
    # How many you can read of the first 1000 documents resting on those decisions, in
    # (namespace, source_uri) order.
    resting_documents_total: int = 0
    # The people fields as stored, each with the basis the server set and each person's
    # address for you; a field not stored is left out, and `unlinked` names the persons
    # stored as a name alone. A basis sent in the request is never stored and is named in
    # `ignored_args`.
    people: DecisionPeopleOut = Field(default_factory=DecisionPeopleOut)
    # Request fields not applied: `answered_via` when it was not stored as sent, and
    # `decision_maker_basis`, `owner_basis` or `due_basis`, which the server sets.
    ignored_args: list[str] = Field(default_factory=list)
    # Reads that failed and what they left out, as "<plane>: <effect>" notes:
    # `decision_evidence: unread` when the evidence could not be read or checked, so no
    # field was stored as `stated`.
    degraded: list[str] = Field(default_factory=list)
    # Plain-text hint naming the follow-up operations.
    next: str = ""


class DecisionRow(DecisionTrustOut):
    memory_key: str
    # The namespace the decision is recorded in.
    namespace: str = ""
    # `imported` or `external` for a decision copied from outside Loom, `imported` too for
    # one whose row stores no class Loom knows, whose text MCP fences as data; '' otherwise.
    source_class: str = ""
    # The live row's id, content hash and version: feed memory.get_by_id without another
    # read. '' and 0 when the row was not read.
    memory_id: str = ""
    content_sha256: str = ""
    version: int = 0
    # The outcome quote and its turn; null when the decision has none (recorded, or its
    # edge holds no quote).
    quote: QuoteOut | None = None
    category: str = ""
    scenario: Annotated[str, CONTENT] = ""
    reasoning: Annotated[str, CONTENT] = ""
    outcome: Annotated[str, CONTENT] = ""
    alternatives: Annotated[list[str], CONTENT] = Field(default_factory=list)
    confidence: float | None = None
    run_id: str = ""
    realized_outcome: Annotated[str, CONTENT] = ""
    success: bool | None = None
    # When the decision was made, ISO 8601: its valid_at (for a mined decision, when its
    # source said it), else when it was recorded.
    made_at: str = ""
    # "proposed" when the decision was recorded as put forward, not yet chosen or built, and
    # no outcome is recorded.
    stage: Stage = "decided"
    # Precedent search only: cosine similarity of the decision's statement to the query.
    similarity: float = 0.0
    # How the answer came: `dashboard`, `cli` or `in_session` (a person answered), `mcp`,
    # `agent_http` or `http`; '' when not known.
    answered_via: str = ""
    # The person the decision was for (`human:…`); '' for anyone.
    addressed_to: str = ""
    # The question task this decision answers; '' for none.
    question_id: str = ""
    # The id of the record version this row reads; a later decision on the same key
    # supersedes it, and the version stays readable by this id.
    record_id: str = ""
    # How many of the decision's sources were folded past the lineage cap
    # (LOOM_MEMORY_DECISION_LINEAGE_MAX_SOURCES): kept as sources with their quotes
    # emptied, the first and the latest never among them; left out at 0.
    lineage_folded: int = 0

    def _left_out(self) -> list[str]:
        return [*super()._left_out(), *(() if self.lineage_folded else ("lineage_folded",))]


class DecisionPrecedentsInput(ReplyChars, PerItemInput, AudienceInput):
    org: str
    namespace: str
    agent: str = "*"
    # The scenario at hand, phrased as the deciding agent sees it.
    query: str = Field(min_length=1, max_length=2000)
    # Only decisions in this category (case-insensitive); "" searches every category.
    category: str = Field(default="", max_length=120)
    # At most this many precedents, 1-25.
    top_k: int = Field(default=5, ge=1, le=25)
    # Only decisions whose realized outcome is known (decision.outcome called).
    with_outcome_only: bool = False
    # Other namespaces to search besides `namespace`, each one you can read; up to 10.
    namespaces: Annotated[NamedNamespaces, Field(max_length=10)] = Field(default_factory=list)
    # A page an earlier answer's `cut.next` names: the precedents a reply budget left out
    # of it, each read again by key under the caller's access now, with no search. Empty
    # searches. An unknown or expired page answers no precedents, with `decision.precedents:
    # page_expired` in `degraded`.
    page: str = Field(default="", max_length=120, json_schema_extra=MCP_HIDDEN)


class DecisionPrecedentsOutput(AudienceEcho):
    # Active past decisions of every namespace searched, the most similar decision
    # statement first, `top_k` in all.
    precedents: list[DecisionRow]
    # The embedder the underlying memory search used; '' on a page.
    embedding_model: str = ""
    # The memory search hit each precedent was read from, in the same order: a reply
    # budget's cut parks those of the precedents it leaves out
    # (`search_pages.hit_list_parker`).
    _hits: list[Any] = PrivateAttr(default_factory=list)
    # On a page, the notes the page carried from the answer its hits were ranked in, which
    # a cut of the page parks again in place of the request's own; None for a first answer.
    _page_notes: list[str] | None = PrivateAttr(default=None)


class DecisionOutcomeInput(PerItemInput, AudienceInput):
    org: str
    namespace: str
    # The active decision to update; answers 404 when there is none, or when the record's
    # writer has no live decision row under the key.
    memory_key: str = Field(min_length=1)
    # What actually happened, stored on the decision record.
    realized_outcome: Annotated[str, LEDGER_WITHHELD] = Field(min_length=1, max_length=2000)
    # None keeps the record's verdict; True/False sets it and credits (or marks) the
    # deciding run's memories.
    success: bool | None = None
    agent: str = Field(default="*")


class DecisionOutcomeOutput(AudienceEcho):
    # The decision's key, echoed.
    memory_key: str
    # Always true: a missing decision answers 404 instead.
    updated: bool
    # memories credited through the run ledger (run.complete memories_used).
    memories_credited: int = 0
    # Documents you can read that rest on this decision, when the recorded outcome changed.
    # At most 20.
    resting_documents: list[RestingDocumentOut] = Field(default_factory=list)
    # How many you can read of the first 1000 documents resting on this decision, in
    # (namespace, source_uri) order.
    resting_documents_total: int = 0
    # Plain-text hint naming the documents that rest on this decision, '' when none.
    next: str = ""


class CorrectFields(BaseModel):
    # The decision's new outcome (1-1000 characters); unset keeps it.
    outcome: str | None = Field(default=None, min_length=1, max_length=1000)
    # The new reasoning (1-4000 characters); unset keeps it.
    reasoning: str | None = Field(default=None, min_length=1, max_length=4000)
    # The new rejected alternatives (at most 10, each kept to 300 characters); unset keeps
    # them.
    alternatives: list[str] | None = Field(default=None, max_length=10)
    # Must equal the current category: a correction keeps the decision's key. To change it,
    # record a new decision with decision.record (refused: key_change).
    category: str | None = Field(default=None, max_length=120)
    # Must equal the current scenario, as `category` (refused: key_change).
    scenario: str | None = Field(default=None, max_length=2000)


class DecisionReviewInput(BaseModel):
    org: str
    # The namespace the caller works in; the decision's own namespace is found from its id.
    namespace: str
    # The decision row's memory_id (memory.get_by_id, decision.precedents).
    memory_id: str = Field(min_length=1, max_length=64)
    # confirm: you confirm the decision as written (for a decision mined from a meeting, a
    # chat, an email thread or an issue thread: that the discussion decided it, not that
    # you agree); correct: edit the outcome, reasoning or alternatives and confirm; reject:
    # mark it wrong (it leaves search and is not mined again from this quote); withdraw:
    # undo your own confirmation or mark (a namespace admin also reopens a decision another
    # person marked wrong).
    action: Literal["confirm", "correct", "reject", "withdraw"]
    # The content_sha256 you read (64 hex); required for confirm, correct and reject,
    # ignored for withdraw.
    if_match_sha256: str = ""
    # correct only (refused with another action: fields): the fields you changed.
    fields: Annotated[CorrectFields | None, LEDGER_WITHHELD] = None
    # reject only (refused with another action: reason): why it is wrong (at most 500
    # characters), shown to writers of the namespace. It and the note are kept with a
    # review of a decision whose tier the call cannot tell, so the ledger row keeps only
    # their lengths.
    reason: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=MAX_REASON_CHARS)
    # A note kept with the review (at most 500 characters), shown to writers of the
    # namespace.
    note: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=MAX_NOTE_CHARS)


class DecisionReviewOutput(BaseModel):
    # False when no review record was written: a repeat of the same action by the same
    # caller (a confirm at the same content, the rejecter's or the withdrawer's retry),
    # which still finishes any write an earlier attempt left undone.
    changed: bool
    memory_id: str
    # The decision's namespace (the audit row is filed under it).
    namespace: str
    # The row's version and content hash after the action.
    version: int
    content_sha256: str
    # The decision's status: active, or rejected after a reject.
    status: str
    # The decision's confirmation after the action.
    confirmation: Confirmation
    # The review record written, or for a repeat the record that stands; '' when none.
    review_id: str = ""
    # Who that record names: `human:<subject>` for a person, `process:<subject>` for a
    # service account, whose confirm is recorded as a process's check.
    actor: str = ""
    # How many open check flags this confirm or correction marked as checked.
    check_flags_reviewed: int = 0
    # The content_sha256 the action was taken on (the hash you sent; for withdraw, the
    # row's hash when it was read).
    sha256_before: str = ""
    # True when one of your verified emails is among the recorded emails of the meeting's
    # attendees or of the people of the chat, email thread or issue thread.
    participant: bool = False
    # True when this withdraw reopened a decision marked wrong.
    reopened: bool = False
    # True when a namespace admin's withdraw undid another person's mark.
    as_admin: bool = False


class DecisionReviewQueueInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # meeting, chat, email or issue; unset lists every one of them (with marked_wrong,
    # every origin).
    origin: Literal["meeting", "chat", "email", "issue"] | None = None
    # Only decisions mined from this source's documents (its name); '' lists every source.
    source: str = Field(default="", max_length=200)
    # true: only decisions with check flags not yet checked; false: only those with none.
    has_check_flags: bool | None = None
    # true: only decisions a steward asked evidence for; false: only those without.
    needs_evidence: bool | None = None
    # Only decisions from meetings, chats, email threads and issue threads whose recorded
    # emails of the people in them include one of your verified emails.
    participant_mine: bool = False
    # Days back from now by the meeting's or conversation's time (0 lists every one;
    # default 30).
    window_days: int = Field(default=30, ge=0, le=3650)
    # Only decisions mined from the document at this address (a meeting's, a chat's, an
    # email thread's or an issue thread's source_uri); '' lists every one.
    source_uri: str = Field(default="", max_length=2048)
    # Only the decision under this memory_key (its one row; send window_days 0 to find it
    # at any date); '' lists every one.
    memory_key: str = Field(default="", max_length=512)
    # true: the decisions marked wrong whose mark stands, newest mark first, from every
    # origin (meetings, chats, email and issue threads, documents, recorded decisions),
    # instead of those waiting for review; only `origin`, `memory_key`, `include_quotes`,
    # `limit` and `cursor` apply, and no date window.
    marked_wrong: bool = False
    # Also answer up to 5 other supporting quotes of each decision.
    include_quotes: bool = False
    # Decisions per page (1-100, default 20).
    limit: int = Field(default=20, ge=1, le=100)
    # The `next_cursor` of the page before; '' reads the first page.
    cursor: str = Field(default="", max_length=512)


class QueueItem(BaseModel):
    # The meeting's or conversation's title; '' when its document cannot be read.
    title: str
    # The meeting's topic as its store names it; '' when unknown.
    topic: Annotated[str, CONTENT] = ""
    # When the meeting started or the conversation was held, UTC; null when unknown.
    item_time: datetime | None = None
    # The document's address; '' for a recorded decision.
    source_uri: str
    # The name of the source the document came from; '' when unknown.
    source_name: str = ""
    # The recording's share link, else the document's own link; '' when none is known.
    link: str = ""


class QueueQuote(QuoteOut):
    # Check-flag spans inside `text` ([start, end) character offsets).
    check_spans: list[tuple[int, int]] = Field(default_factory=list)
    # Low-confidence spans inside `text`, with the vendor's score and the offset from the
    # start of the quote's recording file (recording_file; -1 when unknown).
    low_confidence_spans: list[LowConfidenceSpan] = Field(default_factory=list)
    # The turn before and after the quote's turn, "<speaker>: <text>" cut to 300
    # characters; '' when unknown.
    turn_before: Annotated[str, CONTENT] = ""
    turn_after: Annotated[str, CONTENT] = ""


class QueueRow(DecisionTrustOut):
    # The decision row's id, which decision.review takes.
    memory_id: str
    # The decision's namespace, the one the queue lists.
    namespace: str
    # The decision's key; sent as memory_key, it lists this decision alone.
    memory_key: str
    # `imported` or `external` for a decision copied from outside Loom, `imported` too for
    # one whose row stores no class Loom knows, whose text MCP fences as data; '' otherwise.
    source_class: str = ""
    # '' | low | medium | high. A high decision's content_sha256, outcome, scenario and
    # decision_maker are '', its other people fields are left out, its check_flags and
    # more_quotes are empty, its quote keeps who said it, when and its link with text ''
    # and no turns or spans, and the reviews naming the hash are refused with reason
    # `sensitive`: its read by id (memory.get_by_id, audited) serves them.
    sensitivity: str = ""
    # The hash of the text read, which a review naming the hash sends back; '' for a
    # decision whose sensitivity is high.
    content_sha256: str
    # The decision row's version.
    version: int
    # What was decided; '' for a decision whose sensitivity is high.
    outcome: Annotated[str, CONTENT]
    # The decision record's category; '' when no record stands.
    category: str
    # The situation the decision applies to; '' when no record stands or for a decision
    # whose sensitivity is high.
    scenario: Annotated[str, CONTENT]
    # The meeting or conversation the decision was mined from.
    item: QueueItem
    # The outcome quote with its turn, check-flag spans and the turns around it; null for
    # a recorded decision.
    quote: QueueQuote | None = None
    # How many other supporting quotes the decision has (0-5), served with or without
    # include_quotes.
    more_quotes_count: int = 0
    # Those quotes, with include_quotes; empty for a decision whose sensitivity is high.
    more_quotes: list[QuoteOut] = Field(default_factory=list)
    # The review actions you may take on the decision (decision.review), in order.
    review_actions: list[str] = Field(default_factory=list)
    # For each action shown refused: why (writer_required, not_participant, sensitive, ...).
    review_refusals: dict[str, str] = Field(default_factory=dict)
    # For each action in review_refusals: the sentence to show beside it, written for you
    # and for where the decision came from. Names your own verified email when the refusal
    # is that you are not on the attendee list; never anyone else's.
    review_refusal_text: dict[str, str] = Field(default_factory=dict)
    # True when one of your verified emails is among the recorded emails of the meeting's
    # attendees or of the people of the chat, email thread or issue thread.
    caller_participant: bool = False
    # Your own standing review of this decision: confirm, correct (your edit, which you
    # confirmed) or reject (your mark); '' when none of yours stands.
    caller_review: CallerReview = ""
    # How to use the decision: follow, validate as a lead or recheck its source, with the
    # reasons. Set on every row; absent from an earlier server.
    use_guidance: UseGuidance | None = None


class DecisionReviewQueueOutput(AudienceEcho):
    # Newest meeting or conversation first; with marked_wrong, newest mark first.
    rows: list[QueueRow]
    # About how many decisions the filters select, all pages: an upper bound, since a
    # page drops the rows it finds confirmed or changed since the count was read.
    total: int
    # Of `total`, those from meetings, chats, email threads and issue threads you took part
    # in (matched by your verified emails); 0 with marked_wrong.
    participant_items: int
    # When a window is set and the first page holds nothing: about how many decisions the
    # same filters select outside the window (window_days 0 lists them); 0 otherwise.
    older_total: int = 0
    # Pass as `cursor` for the next page; '' on the last.
    next_cursor: str = ""
    # Reads that failed and what they left out, as "<plane>: <effect>" notes.
    degraded: list[str] = Field(default_factory=list)
