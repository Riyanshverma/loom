"""Wire models of `assistant.ask`, one question to the Loom assistant answered whole, of
`assistant.feedback.submit`, a label on an answer's run, of `assistant.feedback.list`, the
labelled answers of a namespace, and of `assistant.feedback.close`, an admin settling a
label that waits as an answer report."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from server.assistant.domain.citation_fields import CITATION_TAGS_MAX, SNIPPET_CHARS, DateKind
from server.assistant.domain.feedback import (
    MAX_LIST_LIMIT,
    MAX_NOTE_CHARS,
    RUN_ID_PATTERN,
    AnswerLabel,
    EffectiveKind,
    LabelerKind,
)
from server.assistant.domain.fitting import Speaker, default_speaker
from server.assistant.domain.limits import (
    MAX_HISTORY,
    MAX_MESSAGE_CHARS,
    MAX_NAME_CHARS,
    TURN_KEY_MAX,
    TURN_KEY_PATTERN,
)
from server.assistant.domain.outcomes import AnswerOutcome
from server.assistant.domain.steps import LABEL_MAX
from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput, Coverage
from server.knowledge.api.models_docset import DateBasis
from server.knowledge.api.models_knowledge import NamedNamespaces
from server.memory.api.models_trust import Origin
from server.memory.domain.decision_schema import Basis
from server.operations.arguments import PerItemInput

# What one request carries: the chat route holds its messages to the same bounds.

# A message's speaker label, which a chat route message carries as well.
MessageSpeaker = Annotated[
    Speaker | None,
    Field(
        description=(
            "Who said it, an untrusted label: asker (the default for user), person, bot, "
            "or assistant (the default and only value for assistant)."
        )
    ),
]


class AssistantMessage(BaseModel):
    role: Literal["user", "assistant"] = Field(
        ..., description="Who said it: the caller (`user`) or the assistant."
    )
    content: str = Field(
        ...,
        max_length=MAX_MESSAGE_CHARS,
        description="What was said, as text, at most 20,000 characters.",
    )
    name: str = Field(
        default="",
        max_length=MAX_NAME_CHARS,
        description=(
            f"A display name for who said it, at most {MAX_NAME_CHARS} characters: an untrusted "
            "label the model sees inside the history fence, never identity or authority; '' "
            "for none."
        ),
    )
    speaker: MessageSpeaker = None

    @model_validator(mode="after")
    def _speaker_fits_role(self) -> Self:
        if self.speaker is None:
            self.speaker = default_speaker(self.role)
        elif (self.speaker == "assistant") != (self.role == "assistant"):
            raise ValueError("speaker assistant goes with role assistant only")
        return self


class AssistantHistoryUsed(BaseModel):
    """What the answer did with the caller's earlier messages to fit its history budget.

    The counts cover the earlier user and assistant messages that hold text: a message
    dropped before fitting, one with no text or on the chat route a system or tool
    message, is in no count."""

    read: int = Field(
        default=0, ge=0, description="Earlier messages with text the model read, whole or cut."
    )
    left_out: int = Field(
        default=0, ge=0, description="Earlier messages with text left out to fit the budget."
    )
    cut: int = Field(default=0, ge=0, description="Messages read only up to a cut mark.")


# A reasoning effort; '' takes the deployment's default.
Effort = Literal["", "low", "medium", "high"]


class AskOptions(BaseModel):
    """What one answer may be asked for beyond its question.

    `assistant.ask` takes each option as a top-level field, the chat route in its `loom`
    body object. Every default leaves the answer as it would be without the option. The
    audience is no option: the op takes it as its `audience` field and the chat route as
    `loom.audience`, each read once by the request's reach."""

    answer_chars: int | None = Field(
        default=None,
        ge=1,
        description=(
            "About how many characters (not bytes) the answer should be, a hint the model is "
            "told and never a cut; none by default."
        ),
    )
    # Declared to clients and checked when the answer opens, not here: every string out of
    # shape is refused with one reason (`turn_key_invalid`), which a model error lacks. A
    # value that is not a string is the model's own refusal, as any option's wrong type is.
    turn_key: str | None = Field(
        default=None,
        description=(
            "A client key (1-128 of A-Z, a-z, 0-9, '.', '_', ':', '-') under which a repeat "
            "while this answer runs, or within the turn-key window after it completes, is "
            "refused with its run id; none by default."
        ),
        json_schema_extra={
            "pattern": f"^{TURN_KEY_PATTERN}$",
            "maxLength": TURN_KEY_MAX,
            "minLength": 1,
        },
    )
    history_budget_chars: int | None = Field(
        default=None,
        ge=1000,
        le=1_000_000,
        description=(
            "Most UTF-8 bytes (not characters) of earlier messages the answer keeps; it can "
            "only lower the deployment's history share; none by default."
        ),
    )
    effort: Effort = Field(
        default="",
        description=(
            "How hard the model reasons: low, medium or high, sent where the provider takes "
            "one; '' (the default) takes the deployment's assistant_reasoning_effort."
        ),
    )
    # At most 100 on the wire, the ceiling of `assistant_max_namespaces`, whose value the
    # answer checks when it opens (`namespaces_over_limit`).
    namespaces: NamedNamespaces | None = Field(
        default=None,
        description=(
            "Namespaces to read besides the home namespace (`@me`: your personal "
            "collection); omitted reads its default answer set, [] the home namespace only."
        ),
    )
    live: bool | None = Field(
        default=None,
        description=(
            "Live data in this answer: null offers the named live operations and approved "
            "composite reads of the namespaces it reads, when they hold any; true also has "
            "its searches read their live sources; false does neither."
        ),
    )
    charts: bool = Field(
        default=True,
        description=(
            "Charts in this answer: false offers no chart tool; true (the default) lets the "
            "answer declare charts over the rows of its own queries."
        ),
    )
    citation_retry: bool = Field(
        default=True,
        description=(
            "Give the answer one turn to fix a citation or name that fails its check; true "
            "by default."
        ),
    )
    require_quotes: bool = Field(
        default=False,
        description=(
            "Refuse the answer when a doc, memory or live citation carries no verified "
            "quote; false by default."
        ),
    )
    clarify: bool = Field(
        default=False,
        description=(
            "Let the answer ask the person to choose between up to three readings of an "
            "ambiguous question instead of answering."
        ),
    )


# The options of a request that sets none; shared, so never mutated.
NO_OPTIONS: Final = AskOptions()


class _AskFields(PerItemInput, AudienceInput):
    org: str
    namespace: str
    question: str = Field(
        ...,
        min_length=1,
        max_length=MAX_MESSAGE_CHARS,
        description=(
            "The question about this namespace, answered as the caller, at most 20,000 characters."
        ),
    )
    history: list[AssistantMessage] = Field(
        default_factory=list,
        max_length=MAX_HISTORY,
        description=(
            "Earlier turns of the conversation, oldest first, at most 50; empty by default. "
            "Loom fits them into a budget of UTF-8 bytes and stores none."
        ),
    )


# Pydantic lists the fields of the last base first: the question and its history, then
# the options, so every option follows the fields a caller must fill.
class AssistantAskInput(AskOptions, _AskFields):
    pass


class DocSetWindow(BaseModel):
    """The dates a document set kept its documents between."""

    since: str = Field(default="", description="The earliest date kept, ISO UTC; '' for none.")
    until: str = Field(default="", description="The latest date kept, ISO UTC; '' for none.")
    date: DateBasis = Field(
        default="modified", description="The date compared: modified or created."
    )


class CitationDocSet(BaseModel):
    """One document set that a sql citation's statement read.

    It holds every filter of the set as the op applied it, each empty or false when not
    sent, and what the statement's answer reported the set held."""

    name: str = Field(description="The set's name: the statement read it as `docs_<name>`.")
    predicate: str = Field(
        default="", description="The literal text its documents hold (`contains`); '' for none."
    )
    contains_whole: bool = Field(
        default=False, description="True when `predicate` matched whole identifiers only."
    )
    query: str = Field(
        default="", description="The words its documents hold (`query`); '' for none."
    )
    match: Literal["any", "all"] = Field(
        default="any", description="With `query`: any word kept a document, or all of them."
    )
    tags: list[str] = Field(
        default_factory=list,
        description="The tags its documents carry: one of them, or each with `tags_every`.",
    )
    tags_every: bool = Field(
        default=False, description="True when its documents carry every tag of `tags`."
    )
    prefix: list[str] = Field(
        default_factory=list,
        description="The address prefixes its documents start with (`uri_prefix`).",
    )
    sources: list[str] = Field(
        default_factory=list, description="The sources its documents came from; empty for all."
    )
    kinds: list[str] = Field(
        default_factory=list,
        description="The kinds of source its documents came from; empty for all.",
    )
    window: DocSetWindow | None = Field(
        default=None, description="The dates its documents fall between; null for no date filter."
    )
    documents: int = Field(default=0, ge=0, description="How many documents it held.")
    truncated: bool = Field(
        default=False, description="True when more documents matched than it held."
    )
    cut: str = Field(
        default="", description="Why it held fewer: cap or deadline; '' when it held every match."
    )


class CitationDecision(BaseModel):
    """The decision a verified memory citation names, as the read it matched served it."""

    origin: Origin = Field(
        description="Where the decision came from: meeting, chat, document or recorded."
    )
    source_title: Annotated[str, CONTENT] = Field(
        default="",
        description="The title of the source the decision's quote is from, on one line.",
    )
    speaker: Annotated[str, CONTENT] = Field(
        default="", description="Who said the decision's quote, as the source labels them."
    )
    said_at: str = Field(
        default="",
        description="When the quote was said, else when the decision was made, ISO UTC.",
    )
    offset_ms: int | None = Field(
        default=None,
        ge=0,
        description="Milliseconds into the recording where the quote starts; null for none.",
    )
    recording_file: int = Field(
        default=0,
        ge=0,
        description=(
            "The recording file `offset_ms` counts from, 1-based, when there are several; "
            "0 for one file or none, and for file 1 when only a search hit gives the quote."
        ),
    )
    decision_maker: Annotated[str, CONTENT] = Field(
        default="", description="Who made the decision, as its row names them."
    )
    decision_maker_basis: Basis | None = Field(
        default=None,
        description=(
            "How the decision maker is known: stated, field, asserted, reviewed or self; "
            "field and asserted are leads no person confirmed. Null with no decision maker."
        ),
    )
    decision_maker_resolved: bool = Field(
        default=False,
        description=(
            "Whether the decision maker resolved to a person the reader can read; the line "
            "quotes a name that did not."
        ),
    )
    owner: Annotated[str, CONTENT] = Field(
        default="", description="Who carries the decision out, as its row names them."
    )
    owner_basis: Basis | None = Field(
        default=None,
        description=(
            "How the owner is known: stated, field, asserted or reviewed; field and asserted "
            "are leads no person confirmed. Null with no owner."
        ),
    )
    owner_resolved: bool = Field(
        default=False,
        description=(
            "Whether the owner resolved to a person the reader can read; the line quotes a "
            "name that did not."
        ),
    )
    version: str = Field(
        default="", description="The memory version the citation names, as a decimal string."
    )
    line: Annotated[str, CONTENT] = Field(
        default="",
        description=(
            "The line every client shows; each name and title in it is folded to NFKC, "
            "without double quotes, semicolons or their look-alikes, and cut to 80 characters."
        ),
    )


class AssistantCitation(BaseModel):
    """One citation an answer wrote, as Loom checked it when the answer ended."""

    kind: Literal["memory", "doc", "help", "code", "sql", "live"]
    # The citation as the answer wrote it.
    text: str
    # True when the answer's own tool calls read the memory key or ran the statement, or
    # the document or this build's documentation page holds the section, or a code
    # result returned the cited path and line span, or one live call of the answer
    # answered (`ok` or `partial`) under the cited receipt digest.
    verified: bool = False
    # Why it is not verified ('' when it is).
    reason: str = ""
    # The quote it ends with (`| "<quote>"`), as written, which the parse bounds
    # (`citations.QUOTE_PARSE_CHARS`); '' for none. A verified citation's quote is in the
    # text of the item it matched; one a provider citation span verified carries the read
    # text the span cites. It sets no length bound: an MCP answer fences it, and a fenced
    # string runs longer than the text it holds.
    quote: str = ""
    # The memory key, document source, documentation page or code path it names, the
    # operation of a verified live citation ('' for sql).
    ref: Annotated[str, CONTENT] = ""
    # For a verified help citation, the section's anchor on its rendered page; '' for the
    # whole page and for every other kind.
    anchor: str = ""
    # The fields below are copied from the item of the read a verified citation matched;
    # each is '', empty or false on an unverified or help citation, and where that read
    # carried none.
    title: str = Field(
        default="",
        description=(
            "The cited item's title; for a decision, the title of the source its quote is "
            "from, which a `search.query` hit serves."
        ),
    )
    link: str = Field(
        default="",
        description=(
            "The item's https link at its source; for a decision, its quote's link, at the "
            "quote's offset when the read places the quote on the recording it opens."
        ),
    )
    date: str = Field(
        default="",
        description=(
            "The date to show, ISO UTC: the modified date (for a decision, its said time), "
            "else the created one."
        ),
    )
    date_kind: DateKind = Field(
        default="",
        description=(
            "Which date `date` is: created, modified (for a decision, its said time), or '' "
            "for none."
        ),
    )
    modified_at: str = Field(
        default="",
        description=(
            "When the item last changed at its source, ISO UTC; for a decision, its "
            "`decision.said_at`."
        ),
    )
    created_at: str = Field(
        default="", description="When the item was created at its source, ISO UTC."
    )
    synced_at: str = Field(
        default="", description="When its source last confirmed the copy current, ISO UTC."
    )
    status: str = Field(
        default="", description="The item's lifecycle status, such as current or archived."
    )
    authority: str = Field(
        default="", description="How far readers may rely on the item's source, as graded."
    )
    complete: bool = Field(
        default=False,
        description=(
            "True when the read covered the cited item completely; for live, when the call "
            "answered ok with every row, not truncated."
        ),
    )
    origin: Annotated[dict[str, Any] | None, CONTENT] = Field(
        default=None, description="Where the cited passage sits in its item (its locator)."
    )
    namespace: str = Field(default="", description="The namespace the read found the item in.")
    source: str = Field(
        default="",
        description="The name of the source that wrote the item, or the live source a call ran on.",
    )
    source_kind: str = Field(default="", description="The kind of that source, such as wiki.")
    discussion: Literal["", "chat", "meeting"] = Field(
        default="",
        description="chat or meeting when the cited document is a discussion; '' otherwise.",
    )
    topic: Annotated[str, CONTENT] = Field(
        default="",
        description="A discussion's topic as its store names it, such as a channel; '' when none.",
    )
    tags: Annotated[list[str], CONTENT] = Field(
        default_factory=list,
        max_length=CITATION_TAGS_MAX,
        description="The item's tags, at most 20.",
    )
    snippet: str = Field(
        default="",
        max_length=SNIPPET_CHARS,
        description=(
            "The passage of the cited item that a provider citation points at, else the "
            "start of its text, at most 200 characters."
        ),
    )
    sql_digest: str = Field(
        default="",
        description=(
            "For sql: the digest of the statement an insights.query read ran; '' for a "
            "knowledge.query read."
        ),
    )
    doc_sets: list[CitationDocSet] = Field(
        default_factory=list,
        description=(
            "For sql: the document sets an insights.query statement read, in name order; "
            "empty for a knowledge.query read."
        ),
    )
    # Live citations only ('' or null otherwise), from the call the citation verified
    # against: what the rows answered, never the rows.
    operation: str = Field(
        default="",
        description=(
            "For live: the operation, as <namespace>/<live source>/<operation>; for a part of "
            "a composite read, <namespace>/composite/<name>#<part>."
        ),
    )
    operation_title: str = Field(
        default="",
        description=(
            "For live: the operation's title, when the answer offered the operation; '' otherwise."
        ),
    )
    parameter_digest: str = Field(
        default="",
        description=(
            "For live: the digest of the operation and its bound parameters; for a part of a "
            "composite read, the composite's approved digest, which covers no parameters."
        ),
    )
    fetched_at: datetime | None = Field(
        default=None, description="For live: when the live source read the rows."
    )
    row_count: int | None = Field(
        default=None, ge=0, description="For live: how many rows the call's reply carried."
    )
    decision: CitationDecision | None = Field(
        default=None,
        description=(
            "For a citation of a decision, where it came from, its quote, who decided it and "
            "owns it, and the line to show; null for any other."
        ),
    )


# How sure an answer's cost is: every part reported by its provider, some of it an estimate
# (a send whose usage never came back is booked at its reservation), or not known at all.
CostStatus = Literal["reported", "estimated", "unknown"]


class AssistantUsage(BaseModel):
    """The tokens of an answer's model turns, summed."""

    input: int = Field(ge=0, description="Input tokens the provider read uncached.")
    output: int = Field(ge=0, description="Output tokens, reasoning included.")
    cache_read: int = Field(ge=0, description="Input tokens read from the provider's cache.")
    cache_write: int = Field(ge=0, description="Input tokens written to the provider's cache.")
    reasoning: int | None = Field(
        default=None,
        ge=0,
        description="Reasoning tokens; null unless every model turn reported a count.",
    )


class AssistantCompletion(BaseModel):
    """How an answer ran: its cost, time, usage, steps, tool calls, ids and outcome, and
    whether its run takes a label.

    Sent once the answer ended and its checks passed."""

    cost_usd: float | None = Field(
        ge=0,
        description=(
            "What the answer cost in USD: its model turns as priced, its tool calls as they "
            "reported, and every estimate; null when not known, never 0 for unknown."
        ),
    )
    cost_status: CostStatus = Field(
        description="reported, estimated (part of the cost is a reservation) or unknown."
    )
    duration_ms: int = Field(ge=0, description="From the answer's start to its end.")
    queue_ms: int = Field(
        ge=0,
        description="From the request's arrival to the answer's start, its admission included.",
    )
    usage: AssistantUsage
    steps: int = Field(ge=0, description="The answer's model turns.")
    tool_calls: int = Field(
        ge=0,
        description=(
            "The tool calls its tool budget counted: host context, each call of a live "
            "request and calls refused as the model can correct; not repeats or calls "
            "refused after the wrap-up."
        ),
    )
    run_id: str = Field(description="The answer's id: its tool calls' run_id on the ledger.")
    model: str = Field(description="The model that answered.")
    request_id: str = Field(description="The request's id, as its response header echoes it.")
    turn_key_checked: bool | None = Field(
        default=None,
        description=(
            "Whether the request's turn key was checked against the answers running and "
            "completed under it: false when the check could not run and the answer ran "
            "anyway; null when the request sent no key."
        ),
    )
    effort_applied: bool = Field(
        default=False,
        description="Whether a model turn was sent with a reasoning effort; false where none was.",
    )
    outcome: AnswerOutcome = Field(
        description=(
            "What a client does with the answer: ok, ok_partial, ok_unsupported, no_answer or "
            "needs_choice, in the vocabulary of an error's detail.outcome."
        )
    )
    feedback_recorded: bool = Field(
        default=False,
        description="Whether the answer's record was stored, so its run takes a label.",
    )
    feedback_note_chars: int = Field(
        default=0,
        ge=0,
        description=(
            "Characters a feedback note may hold now (answer_feedback_note_chars); 0 when the "
            "run takes no label or the server takes no note."
        ),
    )

    @model_validator(mode="after")
    def _unknown_is_null(self) -> Self:
        if (self.cost_usd is None) != (self.cost_status == "unknown"):
            raise ValueError("cost_usd is null exactly when cost_status is unknown")
        return self


# The most calls an answer lists as not checked.
NOT_CHECKED_MAX: Final = 64  # not a setting: the wire bound of an answer's `not_checked`


class AssistantNotChecked(BaseModel):
    """A call an answer asked for after it began wrapping up, which was not sent."""

    op: str = Field(..., max_length=64, description="The op it would have called.")
    label: str = Field(
        ...,
        max_length=LABEL_MAX,
        description=(
            "Its step's one-line label, from catalogue names and fixed words, such as "
            "'Searching Wiki'."
        ),
    )


# not a setting: the wire bound of a chart's declared title, which the `loom_chart`
# schema states, and that schema is one constant so the provider's cached prefix never moves
CHART_TITLE_MAX: Final = 120
# not a setting: the wire bound of a column a chart names, which that schema states
CHART_COLUMN_MAX: Final = 64
# not a setting: the wire bound of the receipt digest a chart names, which that schema states
CHART_RECEIPT_MAX: Final = 100
# What a chart's title ends with when its counts are lower bounds.
LOWER_BOUND_NOTE: Final = " (lower bound)"

ChartMark = Literal["bar", "line", "point", "arc"]
# Why a chart an answer declared was left out: a refusal of its declaration, or
# `screened`, for a chart the outbound screen masked anything in.
DropReason = Literal[
    "unknown_receipt",
    "missing_column",
    "non_numeric",
    "too_many_points",
    "too_many_series",
    "too_many_charts",
    "rows_cut",
    "screened",
]


class AssistantChart(BaseModel):
    """A chart an answer declared over the rows of one of its own query results."""

    title: str = Field(
        max_length=CHART_TITLE_MAX + len(LOWER_BOUND_NOTE),
        description="The chart's title, ending ' (lower bound)' when `lower_bound` is true.",
    )
    mark: ChartMark = Field(description="How the rows are drawn: bar, line, point or arc.")
    x: Annotated[str, CONTENT] = Field(
        max_length=CHART_COLUMN_MAX,
        description="The result column on the x axis; an arc's slices.",
    )
    y: Annotated[str, CONTENT] = Field(
        max_length=CHART_COLUMN_MAX,
        description="The result column of numbers on the y axis; an arc's angles.",
    )
    color: Annotated[str | None, CONTENT] = Field(
        default=None,
        max_length=CHART_COLUMN_MAX,
        description="The result column that splits the rows into series; null for one series.",
    )
    receipt: str = Field(
        max_length=CHART_RECEIPT_MAX,
        description=(
            "The digest of the query result the chart plots, as the answer read it: an "
            "insights.query sql_digest, a live call's receipt.digest, or a knowledge.query "
            "loom_receipt."
        ),
    )
    points: int = Field(ge=0, description="The rows plotted, nulls included.")
    lower_bound: bool = Field(
        description=(
            "True when a document set or dataset the result read was cut, or its live call "
            "answered partial: its counts are at least those shown."
        )
    )
    spec: Annotated[dict[str, Any], CONTENT] = Field(
        description=(
            "A Vega-Lite v5 spec whose inline values are the result's rows, in order and "
            "unchanged; it names no URL, dataset or transform."
        )
    )


class ChartDropped(BaseModel):
    """A chart an answer declared and left out, with why."""

    title: str = Field(max_length=CHART_TITLE_MAX, description="The title it was declared with.")
    reason: DropReason = Field(
        description=(
            "Why it was left out: unknown_receipt, missing_column, non_numeric, "
            "too_many_points, too_many_series, too_many_charts, rows_cut, or screened (the "
            "outbound screen masked something in it, for an audience wider than the asker)."
        )
    )


# Why the outbound screen withheld an answer for an audience wider than its asker: `block`
# (it found what the org keeps out of a shared audience) or `unavailable` (it could not
# run); '' when it did not.
ScreenWithheld = Literal["", "block", "unavailable"]


# The wire bounds of a clarification's question, of a choice's label (the button's text)
# and value (the question the choice asks), and of its choices.
CLARIFY_QUESTION_MAX: Final = 300  # not a setting: the tool's schema, the same on every turn
CHOICE_LABEL_MAX: Final = 60  # not a setting: the tool's schema, the same on every turn
CHOICE_VALUE_MAX: Final = 300  # not a setting: the tool's schema, the same on every turn
CHOICES_MAX: Final = 3  # not a setting: the tool's schema, the same on every turn


class ClarificationChoice(BaseModel):
    """One reading of an ambiguous question, shown as one button."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    label: Annotated[str, CONTENT] = Field(
        min_length=1, max_length=CHOICE_LABEL_MAX, description="The choice's short label."
    )
    value: Annotated[str, CONTENT] = Field(
        min_length=1,
        max_length=CHOICE_VALUE_MAX,
        description="The whole question this choice asks, sent as the next question.",
    )


class Clarification(BaseModel):
    """What an answer asks in place of answering a question with two or more readings."""

    # Its texts are stripped before their checks: a blank one is refused, and two labels or
    # values that differ only in outer spaces are the same.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: Annotated[str, CONTENT] = Field(
        min_length=1, max_length=CLARIFY_QUESTION_MAX, description="The question to the person."
    )
    choices: list[ClarificationChoice] = Field(
        min_length=2, max_length=CHOICES_MAX, description="Two or three readings, in order."
    )
    recommended: int = Field(
        ge=0, le=CHOICES_MAX - 1, description="The index of the recommended choice."
    )

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.recommended >= len(self.choices):
            raise ValueError("recommended must be the index of a choice")
        if len({c.label.casefold() for c in self.choices}) < len(self.choices):
            raise ValueError("each choice needs a label of its own")
        if len({c.value for c in self.choices}) < len(self.choices):
            raise ValueError("each choice needs a question of its own")
        return self


class AssistantAskOutput(AudienceEcho):
    mirrored: bool = Field(
        default=False,
        description=(
            "True when this answer is private to the caller's protected session; false by default."
        ),
    )
    # The assistant's answer, with its citations as the agent wrote them.
    answer: str = ""
    # The answer's id: the run its tool calls are ledgered under (agent_events.run_id).
    run_id: str = ""
    # The model that answered.
    model: str = ""
    # Each citation in `answer`, checked when the answer ended.
    citations: list[AssistantCitation] = Field(default_factory=list)
    # How far the answer rests on what Loom holds: supported, unsupported, unchecked or none
    # (no claim, such as a greeting or an abstention); default unchecked.
    support: str = "unchecked"
    # Op names the answer writes in backticks, and LOOM_* names anywhere in it, that this
    # build neither serves nor documents: names it may have invented.
    unknown_names: list[str] = Field(default_factory=list)
    searched: list[str] = Field(
        default_factory=list,
        description=(
            "What the answer's searches covered, one entry per distinct set of filters: "
            "the sources named, else 'all sources', then the other filters in parentheses."
        ),
    )
    coverage: Coverage | None = Field(
        default=None,
        description=(
            "The union of the coverage blocks of the answer's searches; null when it made "
            "no search that reports one."
        ),
    )
    wrapped_up: bool = Field(
        default=False,
        description=(
            "True when the answer was asked to finish from the evidence it held before a "
            "hard budget ended it; false by default."
        ),
    )
    not_checked: list[AssistantNotChecked] = Field(
        default_factory=list,
        max_length=NOT_CHECKED_MAX,
        description=(
            "The calls the answer asked for after it began wrapping up, which were not "
            "sent, in call order, at most 64; empty by default."
        ),
    )
    history_used: AssistantHistoryUsed = Field(
        default_factory=AssistantHistoryUsed,
        description=(
            "How many earlier messages with text the model read, whole or cut, how many were "
            "left out to fit the history budget, and how many it read were cut."
        ),
    )
    charts: list[AssistantChart] = Field(
        default_factory=list,
        description="The charts the answer declared over its query results, in order.",
    )
    charts_dropped: list[ChartDropped] = Field(
        default_factory=list,
        description="The charts it declared and left out, each once, with why.",
    )
    clarification: Clarification | None = Field(
        default=None,
        description=(
            "What the answer asks in place of answering, under the clarify option: a "
            "question, its choices and the recommended one; null for an answer."
        ),
        examples=[
            {
                "question": "Which deploys do you mean?",
                "choices": [
                    {"label": "Production", "value": "When do production deploys freeze?"},
                    {"label": "Staging", "value": "When do staging deploys freeze?"},
                ],
                "recommended": 0,
            }
        ],
    )
    completion: AssistantCompletion | None = Field(
        default=None,
        description="How the answer ran: its cost, time, usage, ids and outcome.",
    )
    # The namespaces this answer read, the home namespace first: exactly what its token
    # holds. Null from a build that reads the home namespace alone.
    namespaces_read: list[str] | None = None
    # The namespaces of the answer's set (those named, or the home namespace's default set)
    # left out: unknown, unreadable, outside the audience or not delegable, counted
    # together and never named.
    namespaces_unread_count: int | None = Field(default=None, ge=0)
    # The `live` option this answer applied; null when the request left it unset.
    live: bool | None = None
    screen_withheld: ScreenWithheld = Field(
        default="",
        description=(
            "Why the outbound screen withheld the answer, for an audience wider than the "
            "asker: block (it holds what the org keeps out of shared conversations) or "
            "unavailable (the screen could not run); '' when it did not. A withheld answer "
            "has no text, citation or chart."
        ),
    )


class AssistantFeedbackSubmitInput(BaseModel):
    org: str
    run_id: str = Field(
        ...,
        pattern=RUN_ID_PATTERN,
        examples=["assistant-0123456789abcdef0123456789abcdef"],
        description="The answer's run id: `run_id` on assistant.ask, `id` on the chat stream.",
    )
    label: AnswerLabel = Field(
        ...,
        description=(
            "correct, partly_correct, wrong, unsure, or retracted to withdraw your label."
        ),
    )
    note: str = Field(
        "",
        max_length=MAX_NOTE_CHARS,
        description=(
            "Your note on what the answer should have said, at most "
            "answer_feedback_note_chars characters (2,000 by default); empty by default."
        ),
    )


class AssistantFeedbackSubmitOutput(BaseModel):
    # The answer's run id, as sent.
    run_id: str
    # The label stored.
    label: AnswerLabel
    # person or automation, from the credential.
    labeler_kind: LabelerKind
    # When the server stored the label.
    recorded_at: datetime
    # Review drafts (knowledge reports on the items the answer cited) this submit filed or
    # found, whatever their state, on the items still at their cited version in a
    # namespace the labeler reads; 0 for any label but a person's wrong.
    drafts_opened: int = 0
    # True when the label waits for the home namespace's admins as an answer report.
    answer_report: bool = False


class AssistantFeedbackListInput(PerItemInput, AudienceInput):
    org: str
    namespace: str
    since: datetime | None = Field(
        None,
        description=(
            "Answers finished at or after this time; default 30 days before `until`, or "
            "answer_feedback_retention_days before it when `run_id` or `open_only` is set."
        ),
    )
    until: datetime | None = Field(
        None, description="Answers finished before this time; default now."
    )
    labels: list[Literal["correct", "partly_correct", "wrong", "unsure"]] = Field(
        default_factory=list,
        max_length=4,
        description="Effective labels to keep; empty keeps every labelled answer.",
    )
    labeler_kind: EffectiveKind | None = Field(
        None, description="Keep answers whose effective label is of this kind; default any."
    )
    run_id: str = Field(
        "",
        pattern=f"^(?:{RUN_ID_PATTERN[1:-1]})?$",
        description=(
            "One answer's run; empty for every run. With a run id, `since` defaults to the "
            "retention window, so the run is found however old it is."
        ),
    )
    include_notes: bool = Field(
        False,
        description=(
            "Return notes; a note shows only when you read every namespace the answer read, "
            "otherwise its label comes with note_withheld."
        ),
    )
    open_only: bool = Field(
        False,
        description=(
            "Only answers with a waiting answer report; `since` then defaults to the "
            "retention window."
        ),
    )
    limit: int = Field(50, ge=1, le=MAX_LIST_LIMIT, description="Answers per page, at most 200.")
    cursor: str = Field(
        "", max_length=512, description="next_cursor of the previous page; empty for the first."
    )


class AnswerLabelItem(BaseModel):
    label: str
    # The person's folded name, the token's principal for automation, or `judge:` and the
    # judge's fingerprint.
    labeler: str
    labeler_kind: EffectiveKind
    # When the label was stored. A judge label carries its answer's record time instead,
    # which the erasure census counts it by.
    recorded_at: datetime
    # The online judge's fingerprint in force when the label was stored; '' for none.
    fingerprint: str = ""
    # The labeler's note; '' when there is none, when notes were not asked for, or when it
    # is withheld.
    note: Annotated[str, CONTENT] = ""
    # True when the label has a note you may not read: you do not read every namespace the
    # answer read.
    note_withheld: bool = False
    # True once an admin closed the label; a newer label from the same labeler reopens it.
    closed: bool = False
    # True when this label waits for the home namespace's admins as an answer report: a
    # person's label other than correct, with a note, not closed.
    waiting: bool = False


class EffectiveLabel(BaseModel):
    label: str
    labeler_kind: EffectiveKind


class AnswerCitedItem(BaseModel):
    kind: Literal["document", "memory"]
    # The namespace that holds the item; always one you read.
    namespace: str
    # The document's address or the memory key.
    key: str
    # The document revision or memory version the answer cited; 0 when unknown.
    version: int


class AnswerFeedbackItem(BaseModel):
    run_id: str
    # When the answer finished.
    answered_at: datetime
    # The label the answer counts: a person's latest outranks automation's, which outranks
    # the online judge's.
    effective: EffectiveLabel
    # The latest label of each labeler, newest first.
    labels: list[AnswerLabelItem]
    # The items the answer cited in namespaces you read, in citation order; empty when its
    # record is gone.
    cited_items: list[AnswerCitedItem] = Field(default_factory=list)
    # The items it cited in namespaces you do not read, counted and never named.
    cited_hidden: int = 0
    # How many namespaces the answer read, its own included; never named.
    namespaces_read_count: int = 0


class AssistantFeedbackListOutput(AudienceEcho):
    # The labelled answers of this page, newest first.
    items: list[AnswerFeedbackItem] = Field(default_factory=list)
    # Pass as `cursor` for the next page; '' on the last.
    next_cursor: str = ""


class AssistantFeedbackCloseInput(BaseModel):
    org: str
    run_id: str = Field(..., pattern=RUN_ID_PATTERN, description="The answer's run id.")
    labeler: str = Field(
        ...,
        min_length=1,
        max_length=320,
        description="The labeler of the label to close, as the list and the worklist name it.",
    )


class AssistantFeedbackCloseOutput(BaseModel):
    # False when that labeler's label on the run is not a waiting answer report: not a
    # person's wrong, partly_correct or unsure with a note, or already closed.
    closed: bool
