"""The Loom assistant, asked as this agent's token: `stream` yields an answer as it is
written, `ask` returns it whole. Both send `POST /v1/assistant/chat/completions` with the
agent's namespace; the server checks each citation the answer writes against Loom, as
the caller, when the answer ends. An answer that began is never resent: asking again
is a new answer, with its own spend. `namespaces` names more namespaces for the answer to
read beside its own, `audience` the reader it is written for: the answer reads only
what that reader may also read, `live=False` runs no live operation, and `charts=False`
offers the answer no chart. `citation_retry=True` gives a citation or name that fails
its check one correction turn, which voids the text yielded so far: `progress=True`
yields an `AssistantTextRetry` there, and the answer's text holds only what follows.
`require_quotes=True` refuses an answer whose doc, memory or live citation carries no
verified quote. With `clarify=True` an answer to a question with two or more readings may
ask which one is meant, in place of answering (`AssistantAnswer.clarification`).

    question = "When are deploys frozen?"
    async for event in agent.assistant.stream(question, citation_retry=True, progress=True):
        if isinstance(event, AssistantText):
            print(event.text, end="")
        elif isinstance(event, AssistantTextRetry):  # the text so far is void
            print()
        elif isinstance(event, AssistantAnswer):  # last
            print(event.support, [c.text for c in event.citations if c.verified])

The answer's `completion` says how it ran: its cost (None when unknown, never 0 for
unknown), time, usage, ids and the client's outcome.

`feedback` labels an answer's run (`AssistantAnswer.run_id`) once its completion says it
takes one (`AssistantCompletion.feedback_recorded`).
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from loom._not_applied import AUDIENCE_HEADER, missing_fields, not_applied_error
from loom.errors import LoomError, _set_sdk_class, from_response
from loom.transport import ASSISTANT_ROUTE, merge_caller_headers

if TYPE_CHECKING:
    from loom.agent import Agent

# How long one read waits by default: the answer is silent while one tool call runs.
DEFAULT_READ_TIMEOUT_S = 300.0

# The fields of the request's `loom` object, each with the field of the answer only a
# server that applied it sends.
_APPLIED = {"namespaces": "namespaces_read", "audience": "audience", "live": "live"}
# What the answer's last event echoes of what it read.
_ECHO = ("namespaces_read", "namespaces_unread_count", "audience", "live")
# The citation kinds that carry a quote: under `require_quotes`, one of them without a
# quote shows the server did not apply the option.
_QUOTED_KINDS = frozenset({"doc", "memory", "live"})
FEEDBACK_ROUTE = "/v1/assistant.feedback.submit"


@dataclass(frozen=True)
class AssistantCitation:
    """One citation the answer wrote: `memory`, `doc`, `help`, `code`, `sql` or `live`, its
    text, whether Loom verified it, why not, the memory key, document source, documentation
    page, code path or live operation it names (`ref`), and a verified help citation's
    section anchor.

    A verified citation also carries what the item of the read it matched holds: its
    `title`, `link`, the `date` to show and which one it is (`date_kind`, `created` or
    `modified`), `modified_at`, `created_at`, when its source last confirmed the copy
    (`synced_at`), its lifecycle `status`, its source's `authority`, whether the read
    covered it whole (`complete`), where the passage sits (`origin`), its `namespace`,
    the `source` that wrote it and that source's kind (`source_kind`), whether it is a
    discussion (`discussion`, `chat` or `meeting`) and the discussion's `topic`, such as a
    channel, its `tags` and the passage of it a provider citation points at, else the
    start of its text (`snippet`); a
    `sql` citation of an `insights.query` read adds the statement's `sql_digest` and the
    document sets it read (`doc_sets`, each a dict: `name`, the set's filters as the op
    applied them, `predicate`, `contains_whole`, `query`, `match`, `tags`, `tags_every`,
    `prefix`, `sources`, `kinds` and `window`, then `documents`, `truncated` and `cut`).
    A verified `live` citation carries the call it names: its `operation`, that
    operation's title when the answer offered it (`operation_title`), the digest of the
    operation and its bound parameters (`parameter_digest`), when the rows were read
    (`fetched_at`), how many its reply carried (`row_count`), the live `source` it ran on
    and whether it answered every row (`complete`). A citation of a part of a composite
    read names it as `<namespace>/composite/<name>#<part>`, and its `parameter_digest` is
    the composite's approved digest. A `doc`, `memory` or `live` citation
    may end with a `quote`, as written; a verified one's quote is in the text of the item
    it matched.
    Each is empty where the read carried none, and from an older server.

    A verified citation of a decision carries `decision`, the server's dict: `origin`,
    `source_title`, `speaker`, `said_at`, `offset_ms`, `recording_file`, the
    `decision_maker` and `owner` with their `_basis` and `_resolved` fields, `version` and
    `line`, the one line to show for it; its `title` is the title of the source the
    decision's quote is from, its `link` the quote's link at the quote's offset, and its
    `modified_at`, and so its `date` (`date_kind` `modified`), the decision's `said_at`.
    None for any other citation, and from an older server.

    A citation stays hashable: the hash leaves out `origin`, `doc_sets` and `decision`,
    which hold dicts."""

    kind: str
    text: str
    verified: bool
    reason: str = ""
    ref: str = ""
    anchor: str = ""
    title: str = ""
    link: str = ""
    date: str = ""
    date_kind: str = ""
    modified_at: str = ""
    created_at: str = ""
    synced_at: str = ""
    status: str = ""
    authority: str = ""
    complete: bool = False
    origin: dict[str, Any] | None = field(default=None, hash=False)
    namespace: str = ""
    source: str = ""
    source_kind: str = ""
    discussion: str = ""
    topic: str = ""
    tags: tuple[str, ...] = ()
    snippet: str = ""
    sql_digest: str = ""
    doc_sets: tuple[dict[str, Any], ...] = field(default=(), hash=False)
    operation: str = ""
    operation_title: str = ""
    parameter_digest: str = ""
    fetched_at: str = ""
    row_count: int | None = None
    decision: dict[str, Any] | None = field(default=None, hash=False)
    quote: str = ""


@dataclass(frozen=True)
class AssistantNotChecked:
    """A call the answer asked for after it wrapped up, which was not sent: its `op` and
    the `label` its step would have had, such as "Searching memories"."""

    op: str
    label: str


@dataclass(frozen=True)
class AssistantStep:
    """One step of the answer: the op it called ("" for a step the server took itself,
    such as starting the answer's text), whether it succeeded, who started it (`origin`:
    `host_context`, `model_tool` or `host`), how long it took (`duration_ms`), its `phase`
    (such as `searching`, `reading` or `answering`), and its `label`, one line of at most
    80 characters such as "Searching Issues, Wiki" or "A read failed". An
    `insights.query` or `knowledge.query` step also carries the `statement` it ran: for
    `insights.query` the SQL with one comment line per document set leading it, for
    `knowledge.query` the statement its plan compiled to; "" on any other step and from
    an older server."""

    op: str
    ok: bool
    origin: str
    duration_ms: int
    phase: str
    label: str
    statement: str = ""


@dataclass(frozen=True)
class AssistantUsage:
    """The tokens of an answer's model turns, summed: input read uncached, output, input
    read from and written to the provider's cache, and reasoning (None unless every turn
    reported a count)."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int | None = None


@dataclass(frozen=True)
class AssistantCompletion:
    """How the answer ran: what it cost in USD (`cost_usd`, None when unknown, never 0 for
    unknown) and how sure that cost is (`cost_status`: `reported`, `estimated` or
    `unknown`; a value this SDK does not know reads as `unknown`), how long it took
    (`duration_ms`) and waited to start (`queue_ms`), its `usage`, model turns (`steps`)
    and tool calls, its `run_id`, `model` and `request_id`, and the client's `outcome`:
    `ok`, `ok_partial`, `ok_unsupported`, `no_answer` or `needs_choice`.
    `turn_key_checked` is whether the request's turn key was checked: False when the
    server could not check it and answered anyway, None when the request sent no key or
    the server does not read keys. `effort_applied` is whether a model turn was sent with a
    reasoning effort (False from an older server). `feedback_recorded` is whether the run
    takes a label (`AssistantClient.feedback`): None from a server that does not say, which
    predates answer feedback; `feedback_note_chars` the characters a label's note may hold
    then, 0 when the run takes none."""

    cost_usd: float | None
    cost_status: str
    duration_ms: int
    queue_ms: int
    usage: AssistantUsage
    steps: int
    tool_calls: int
    run_id: str
    model: str
    request_id: str
    outcome: str
    turn_key_checked: bool | None = None
    effort_applied: bool = False
    feedback_recorded: bool | None = None
    feedback_note_chars: int = 0


@dataclass(frozen=True)
class AssistantHistoryUsed:
    """What the answer did with the earlier messages sent in `history` to fit the
    server's history budget: how many the model read, whole or cut (`read`), how many
    were left out, and how many of those read were cut. The counts cover the messages
    that hold text; one with none is dropped and in no count."""

    read: int = 0
    left_out: int = 0
    cut: int = 0


@dataclass(frozen=True)
class AssistantChart:
    """One chart the answer declared over the rows of one of its own query results:
    its `title` (ending " (lower bound)" when a count it plots is at least the one
    shown), its `mark` (`bar`, `line`, `point` or `arc`), the result columns on `x` and
    `y` and the one that splits the rows into series (`color`, None for one series), the
    digest of the result it plots (`receipt`, as a citation or the query's own result
    names it), how many rows it plots (`points`), and `spec`, a Vega-Lite v5 spec whose
    inline values are those rows, unchanged."""

    title: str
    mark: str
    x: str
    y: str
    color: str | None
    receipt: str
    points: int
    lower_bound: bool
    spec: dict[str, Any] = field(hash=False)


@dataclass(frozen=True)
class ChartDropped:
    """A chart the answer declared and left out: its `title` and the `reason`, such as
    `unknown_receipt`, `missing_column` or `too_many_points`."""

    title: str
    reason: str


@dataclass(frozen=True)
class AssistantChoice:
    """One reading of an ambiguous question: its short `label` and the whole question it
    asks (`value`), to send as the next question when the person picks it."""

    label: str
    value: str


@dataclass(frozen=True)
class AssistantClarification:
    """What an answer asks in place of answering: one `question`, its `choices` in order
    and the index of the recommended one (`recommended`)."""

    question: str
    choices: tuple[AssistantChoice, ...]
    recommended: int


@dataclass(frozen=True)
class AssistantText:
    """The next piece of the answer's text."""

    text: str


@dataclass(frozen=True)
class AssistantProgress:
    """The steps the answer took so far, at each of its progress events; yielded by
    `stream(progress=True)` only."""

    steps: tuple[AssistantStep, ...]


@dataclass(frozen=True)
class AssistantTextRetry:
    """The text yielded so far is void: the answer writes it again, and the answer's
    text holds only what follows. Yielded by `stream(progress=True)` only."""


@dataclass(frozen=True)
class AssistantAnswer:
    """The whole answer: its text, its id (the `run_id` of its ledger rows), the
    model, its checked citations, its token usage and how far it rests on what Loom
    holds (`support`): `supported`, `unsupported`, `unchecked` or `none`, as
    docs/architecture/assistant.md#support defines them; a value this SDK does not know,
    or none from an older server, reads as `unchecked`; and the op and LOOM_* names it
    wrote that the server neither serves nor documents (`unknown_names`).

    `steps`: what it did, oldest first, each with its label (`AssistantStep`): every
    step, the server's own (`origin` `host`) included, so a streamed answer that made no
    call still has its answering step. Empty only from an older server, whose steps carry
    no label. Keep those with `origin != "host"` for the calls alone. `steps_cut`: `steps`
    lists only the run's first steps.

    `searched`: what its searches covered, one entry per distinct set of filters, such as
    "all sources" or "team-wiki (kind wiki; created since 2026-01-01)". `coverage`: the
    union of its searches' coverage blocks (`complete`, `legs`, `sources`, `summary` and
    the rest), None when it made no search that reports one. Both are empty, and None,
    from an older server.

    `completion`: how it ran (`AssistantCompletion`), None from an older server.
    `ignored_args`: the options sent that the server did not read, such as `loom.colour`;
    the answer stands without them. A server that predates options sends no completion,
    so with `completion` None the options sent may not have been read.

    `wrapped_up`: the answer was asked to finish from what it held before a budget ran
    out, so its reading stopped early; `not_checked` lists the calls it asked for after
    that, which were not sent (`AssistantNotChecked`). False and empty from an older
    server.

    `history_used`: what the answer did with the earlier messages to fit its history
    budget (`AssistantHistoryUsed`); None from a server that predates fitting, which
    reads no `name` or `speaker` and refuses a history over its context bound.

    `namespaces_read`: the namespaces it read, its own first, then each one of its set
    (those named, or its namespace's default answer set) its caller (and its `audience`)
    may read; `namespaces_unread_count`: how many of the set it left out, never which;
    `audience`: the audience it was written for, as the server reads it (stripped and
    lower-cased), or ''; `live`: the `live` option it applied, None when none was sent.
    Each is empty from an older server.

    `charts`: the charts it declared over its own query results (`AssistantChart`), in
    the order it declared them; `charts_dropped`: those it left out, each with why
    (`ChartDropped`). The text is the same either way. Both are empty from an older
    server and when `charts=False` was sent.

    `screen_withheld`: why the outbound screen withheld an answer written for an audience
    wider than its asker, `block` (it held what the org keeps out of shared conversations)
    or `unavailable` (the screen could not run), with no text, citation, chart or
    clarification; '' when it did not, and from an older server.

    `clarification`: under `clarify=True`, what the answer asks in place of answering a
    question with two or more readings (`AssistantClarification`); its `text` is then the
    question with the numbered choices, its `support` `none` and its outcome
    `needs_choice`. None for an answer, for one that is malformed, and from a server that
    predates the option."""

    text: str
    run_id: str
    model: str = ""
    citations: tuple[AssistantCitation, ...] = ()
    prompt_tokens: int = 0
    completion_tokens: int = 0
    support: str = "unchecked"
    unknown_names: tuple[str, ...] = ()
    steps: tuple[AssistantStep, ...] = ()
    steps_cut: bool = False
    searched: tuple[str, ...] = ()
    coverage: dict[str, Any] | None = field(default=None, hash=False)
    completion: AssistantCompletion | None = None
    ignored_args: tuple[str, ...] = ()
    wrapped_up: bool = False
    not_checked: tuple[AssistantNotChecked, ...] = ()
    history_used: AssistantHistoryUsed | None = None
    namespaces_read: tuple[str, ...] = ()
    namespaces_unread_count: int = 0
    audience: str = ""
    live: bool | None = None
    charts: tuple[AssistantChart, ...] = ()
    charts_dropped: tuple[ChartDropped, ...] = ()
    screen_withheld: str = ""
    clarification: AssistantClarification | None = None

    @property
    def verified(self) -> tuple[AssistantCitation, ...]:
        """The citations Loom verified."""
        return tuple(c for c in self.citations if c.verified)


@dataclass
class _Reading:
    text: list[str] = field(default_factory=list)
    run_id: str = ""
    model: str = ""
    citations: tuple[AssistantCitation, ...] = ()
    prompt_tokens: int = 0
    completion_tokens: int = 0
    support: str = "unchecked"
    unknown_names: tuple[str, ...] = ()
    steps: tuple[AssistantStep, ...] = ()
    steps_cut: bool = False
    searched: tuple[str, ...] = ()
    coverage: dict[str, Any] | None = None
    completion: AssistantCompletion | None = None
    ignored_args: tuple[str, ...] = ()
    wrapped_up: bool = False
    not_checked: tuple[AssistantNotChecked, ...] = ()
    history_used: AssistantHistoryUsed | None = None
    charts: tuple[AssistantChart, ...] = ()
    charts_dropped: tuple[ChartDropped, ...] = ()
    # What the answer echoed of what it read, as the server sent it.
    echo: dict[str, Any] = field(default_factory=dict)
    screen_withheld: str = ""
    clarification: AssistantClarification | None = None

    def answer(self) -> AssistantAnswer:
        read, unread = self.echo.get("namespaces_read"), self.echo.get("namespaces_unread_count")
        return AssistantAnswer(
            "".join(self.text),
            self.run_id,
            self.model,
            self.citations,
            self.prompt_tokens,
            self.completion_tokens,
            self.support,
            self.unknown_names,
            self.steps,
            self.steps_cut,
            self.searched,
            self.coverage,
            self.completion,
            self.ignored_args,
            self.wrapped_up,
            self.not_checked,
            self.history_used,
            tuple(str(n) for n in read) if isinstance(read, list) else (),
            _int(unread),
            str(self.echo.get("audience") or ""),
            live if isinstance(live := self.echo.get("live"), bool) else None,
            self.charts,
            self.charts_dropped,
            self.screen_withheld,
            self.clarification,
        )


def _citation(c: dict[str, Any]) -> AssistantCitation:
    def text(key: str) -> str:
        return str(c.get(key, ""))

    origin, tags, doc_sets = c.get("origin"), c.get("tags"), c.get("doc_sets")
    rows, decision = c.get("row_count"), c.get("decision")
    return AssistantCitation(
        text("kind"),
        text("text"),
        c.get("verified") is True,
        text("reason"),
        text("ref"),
        text("anchor"),
        title=text("title"),
        link=text("link"),
        date=text("date"),
        date_kind=text("date_kind"),
        modified_at=text("modified_at"),
        created_at=text("created_at"),
        synced_at=text("synced_at"),
        status=text("status"),
        authority=text("authority"),
        complete=c.get("complete") is True,
        origin=origin if isinstance(origin, dict) else None,
        namespace=text("namespace"),
        source=text("source"),
        source_kind=text("source_kind"),
        discussion=text("discussion"),
        topic=text("topic"),
        tags=tuple(str(t) for t in tags) if isinstance(tags, list) else (),
        snippet=text("snippet"),
        sql_digest=text("sql_digest"),
        doc_sets=tuple(d for d in doc_sets if isinstance(d, dict))
        if isinstance(doc_sets, list)
        else (),
        operation=text("operation"),
        operation_title=text("operation_title"),
        parameter_digest=text("parameter_digest"),
        fetched_at=str(c.get("fetched_at") or ""),
        row_count=rows if isinstance(rows, int) and not isinstance(rows, bool) else None,
        decision=decision if isinstance(decision, dict) else None,
        quote=text("quote"),
    )


def _citations(raw: Any) -> tuple[AssistantCitation, ...]:
    return tuple(_citation(c) for c in raw or [] if isinstance(c, dict))


def _steps(raw: Any) -> tuple[AssistantStep, ...]:
    """The steps with a label; an older server's carry none, and are left out."""
    return tuple(
        AssistantStep(
            str(s.get("op", "")),
            s.get("ok") is True,
            str(s.get("origin", "")),
            _int(s.get("duration_ms")),
            str(s.get("phase", "")),
            s["label"],
            s["statement"] if isinstance(s.get("statement"), str) else "",
        )
        for s in (raw if isinstance(raw, list) else [])
        if isinstance(s, dict) and isinstance(s.get("label"), str)
    )


def _not_checked(raw: Any) -> tuple[AssistantNotChecked, ...]:
    return tuple(
        AssistantNotChecked(str(n.get("op", "")), n["label"])
        for n in (raw if isinstance(raw, list) else [])
        if isinstance(n, dict) and isinstance(n.get("label"), str)
    )


# The statuses of a known cost; any other reads as `unknown`, with no cost.
_KNOWN_COSTS = ("reported", "estimated")


def _completion(raw: Any) -> AssistantCompletion | None:
    """The completion `loom.done` carried; None when it holds none."""
    if not isinstance(raw, dict):
        return None
    usage = raw["usage"] if isinstance(raw.get("usage"), dict) else {}
    cost, status = raw.get("cost_usd"), raw.get("cost_status")
    cost_usd: float | None = None
    if (
        status in _KNOWN_COSTS
        and isinstance(cost, int | float)
        and not isinstance(cost, bool)
        and math.isfinite(cost)
    ):
        cost_usd = float(cost)
    reasoning = usage.get("reasoning")
    checked, recorded = raw.get("turn_key_checked"), raw.get("feedback_recorded")
    return AssistantCompletion(
        cost_usd=cost_usd,
        cost_status=str(status) if cost_usd is not None else "unknown",
        duration_ms=_int(raw.get("duration_ms")),
        queue_ms=_int(raw.get("queue_ms")),
        usage=AssistantUsage(
            _int(usage.get("input")),
            _int(usage.get("output")),
            _int(usage.get("cache_read")),
            _int(usage.get("cache_write")),
            _int(reasoning) if reasoning is not None else None,
        ),
        steps=_int(raw.get("steps")),
        tool_calls=_int(raw.get("tool_calls")),
        run_id=str(raw.get("run_id") or ""),
        model=str(raw.get("model") or ""),
        request_id=str(raw.get("request_id") or ""),
        outcome=str(raw.get("outcome") or ""),
        turn_key_checked=checked if isinstance(checked, bool) else None,
        effort_applied=raw.get("effort_applied") is True,
        feedback_recorded=recorded if isinstance(recorded, bool) else None,
        feedback_note_chars=_int(raw.get("feedback_note_chars")),
    )


def _cut_off(what: str, request_id: str) -> LoomError:
    """A stream that ended before its end: `dependency`, as a response cut off is, and
    not retryable, since the answer may have run."""
    err = LoomError(f"{ASSISTANT_ROUTE}: {what}")
    err.request_id = request_id
    _set_sdk_class(err, "dependency", False)
    return err


def _history_used(raw: Any) -> AssistantHistoryUsed | None:
    """The counts `loom.citations` carried; None when it holds none."""
    if not isinstance(raw, dict):
        return None
    return AssistantHistoryUsed(
        _int(raw.get("read")), _int(raw.get("left_out")), _int(raw.get("cut"))
    )


def _chart(raw: Any) -> AssistantChart | None:
    """The chart a `loom.chart` event carried; None for one that is malformed."""
    if not isinstance(raw, dict):
        return None
    names = ("title", "mark", "x", "y", "receipt")
    text = {k: v for k in names if isinstance(v := raw.get(k), str)}
    color, points, spec = raw.get("color"), raw.get("points"), raw.get("spec")
    if (
        len(text) < len(names)
        or not (color is None or isinstance(color, str))
        or not isinstance(points, int)
        or isinstance(points, bool)
        or not isinstance(spec, dict)
    ):
        return None
    return AssistantChart(
        text["title"],
        text["mark"],
        text["x"],
        text["y"],
        color,
        text["receipt"],
        points,
        raw.get("lower_bound") is True,
        spec,
    )


def _charts_dropped(raw: Any) -> tuple[ChartDropped, ...]:
    return tuple(
        ChartDropped(d["title"], d["reason"])
        for d in (raw if isinstance(raw, list) else [])
        if isinstance(d, dict)
        and isinstance(d.get("title"), str)
        and isinstance(d.get("reason"), str)
    )


def _clarification(raw: Any) -> AssistantClarification | None:
    """The clarification `loom.citations` carried; None for none and for one that is
    malformed: no question, a choice without a label and a value, or a recommended index
    that names no choice."""
    if not isinstance(raw, dict) or not isinstance(question := raw.get("question"), str):
        return None
    listed, recommended = raw.get("choices"), raw.get("recommended")
    if not isinstance(listed, list) or not listed:
        return None
    if not all(
        isinstance(c, dict) and isinstance(c.get("label"), str) and isinstance(c.get("value"), str)
        for c in listed
    ):
        return None
    if (
        not isinstance(recommended, int)
        or isinstance(recommended, bool)
        or not 0 <= recommended < len(listed)
    ):
        return None
    return AssistantClarification(
        question, tuple(AssistantChoice(c["label"], c["value"]) for c in listed), recommended
    )


def _messages(question: str, history: Sequence[Mapping[str, str]] | None) -> list[dict[str, str]]:
    return [*(dict(m) for m in history or []), {"role": "user", "content": question}]


def _options(
    answer_chars: int | None,
    turn_key: str | None,
    history_budget_chars: int | None,
    effort: str,
    namespaces: Sequence[str] | None,
    audience: str | None,
    live: bool | None,
    charts: bool | None,
    citation_retry: bool,
    require_quotes: bool,
    clarify: bool,
) -> dict[str, Any]:
    """The answer's options the request sets, and the audience it is read for, for its
    `loom` object. Charts are on by default, so only `charts=False` is sent, and the two
    citation options and `clarify` are off by default, so each is sent only when set."""
    named = {
        "answer_chars": answer_chars,
        "turn_key": turn_key,
        "history_budget_chars": history_budget_chars,
        "effort": effort or None,
        "namespaces": None if namespaces is None else list(namespaces),
        "audience": audience or None,
        "live": live,
        "charts": False if charts is False else None,
        "citation_retry": citation_retry or None,
        "require_quotes": require_quotes or None,
        "clarify": clarify or None,
    }
    return {k: v for k, v in named.items() if v is not None}


class AssistantClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    def _headers(
        self,
        namespace: str | None,
        on_behalf_of: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
        audience: str | None = None,
    ) -> dict[str, str]:
        own: dict[str, str] = {}
        if ns := namespace or self._agent.namespace:
            own["X-Loom-Namespace"] = ns
        if on_behalf_of:
            own["X-Loom-On-Behalf-Of"] = on_behalf_of
        if audience:
            # In the header too: a server a release behind skips the `loom` object's
            # audience and would answer for the caller alone, but refuses an audience
            # header before it answers.
            own[AUDIENCE_HEADER] = audience
        return merge_caller_headers(extra_headers or {}, own)

    async def stream(
        self,
        question: str,
        *,
        history: Sequence[Mapping[str, str]] | None = None,
        namespace: str | None = None,
        answer_chars: int | None = None,
        turn_key: str | None = None,
        history_budget_chars: int | None = None,
        effort: Literal["", "low", "medium", "high"] = "",
        namespaces: Sequence[str] | None = None,
        audience: str | None = None,
        live: bool | None = None,
        charts: bool | None = None,
        citation_retry: bool = False,
        require_quotes: bool = False,
        clarify: bool = False,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
        request_id: str | None = None,
        on_behalf_of: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
        progress: bool = False,
    ) -> AsyncIterator[AssistantText | AssistantProgress | AssistantTextRetry | AssistantAnswer]:
        """The answer to `question` about `namespace` (default: this agent's), with
        the earlier turns in `history` (`{"role": "user" | "assistant", "content"}`,
        each with an optional display `name` of at most 64 characters and a `speaker`:
        `asker`, `person` or `bot` for a user message, `assistant` for an assistant
        one; both are labels the model reads as data, never identity or authority):
        an `AssistantText` for each piece as it is written, then one `AssistantAnswer`.
        The server fits `history` into a budget counted in UTF-8 bytes, keeping the
        first user message and the newest whole ones (`AssistantAnswer.history_used`);
        `history_budget_chars` lowers that budget, in bytes. `answer_chars`: about how
        many characters the answer should be, a hint the model is told, never a cut.
        `effort`: how hard the model reasons (`low`, `medium` or `high`) where its
        provider takes an effort; '' uses the deployment's effort, and a request may ask
        more or less. `turn_key`: the client's key for this question (1 to 128 of A-Z,
        a-z, 0-9, `.`, `_`, `:` and `-`); a second request with it while the answer runs,
        or within the server's window after it completed, raises `AnswerAlreadyStarted`
        with that answer's `run_id`. `namespaces` names more namespaces to read (one the
        caller cannot read is left out and counted); None reads the namespace's default
        answer set and [] the namespace alone; `audience` (`group:<id>`, `everyone`,
        `public` or `user:<person>`) narrows what it reads to what that reader may read
        too. It goes in the `X-Loom-Audience` header as well as the body, so it must be
        printable ASCII: for a person whose address is not, send `user:<handle>`.
        `live=False` runs no live operation, and `charts=False` offers the answer no chart
        (`AssistantAnswer.charts`). `citation_retry=True` gives a citation or name that
        fails its check one correction turn, which voids the text so far
        (`AssistantTextRetry` below). `require_quotes=True` refuses an answer whose
        doc, memory or live citation carries no verified quote. `clarify=True` lets an
        answer to a question with two or more readings ask which one is meant, in place of
        answering (`AssistantAnswer.clarification`); a server that predates the option
        answers as usual. A refusal before the answer starts raises its typed error; a
        failure once it has started (The native assistant failing, the answer limit)
        raises the same way, after the text written so far. A server that did not apply
        `namespaces`, `audience`, `live` or `require_quotes` (a doc, memory or live
        citation without a quote) raises `NotAppliedError` once the answer ends, in place
        of the answer.

        `request_id` is sent as `X-Request-Id` when it is 1 to 64 letters, digits, `.`,
        `_` or `-`, else a new uuid is. `on_behalf_of` names the person a trusted caller
        asks for (`X-Loom-On-Behalf-Of`). `extra_headers` are more headers for the
        request; one named like a header the SDK sets, the transport's defaults and
        `X-Loom-Session-Protection` among them, in any letter case, is left out, and one
        that a request cannot carry, or an `Authorization`, is refused before anything is
        sent.

        `progress=True` also yields an `AssistantProgress` at each progress event, and an
        `AssistantTextRetry` when the answer voids its text so far and writes it again.
        The pieces yielded before a retry still came as `AssistantText`; the answer's
        `text` holds only the text written after the last retry."""
        body: dict[str, Any] = {"stream": True, "messages": _messages(question, history)}
        options = _options(
            answer_chars,
            turn_key,
            history_budget_chars,
            effort,
            namespaces,
            audience,
            live,
            charts,
            citation_retry,
            require_quotes,
            clarify,
        )
        if options:
            body["loom"] = options
        reading = _Reading()
        complete = False
        async with self._agent.transport.stream(
            ASSISTANT_ROUTE,
            json=body,
            headers=self._headers(namespace, on_behalf_of, extra_headers, audience),
            read_timeout_s=read_timeout_s,
            request_id=request_id,
        ) as resp:
            # The id the server echoed, else the one sent: every error below carries it.
            rid = resp.headers.get("X-Request-Id") or resp.request.headers["X-Request-Id"]
            async for line in resp.aiter_lines():
                if line == "data: [DONE]":
                    complete = True
                    continue
                if complete or not line.startswith("data: "):
                    continue
                try:
                    event = json.loads(line[6:])
                except ValueError:
                    continue  # not JSON: skipped, as the server does
                if not isinstance(event, dict):
                    continue
                if isinstance(event.get("error"), dict):
                    error = event["error"]
                    # A build that sent no status: the answer failed upstream, as a 503.
                    raise from_response(
                        {"detail": error}, _int(error.get("status")) or 503, request_id=rid
                    )
                text = _read(event, reading)
                if text:
                    yield AssistantText(text)
                elif progress and (shown := _progress(event)) is not None:
                    yield shown
        if not reading.run_id:
            raise _cut_off("the stream ended before the answer began", rid)
        if not complete:
            raise _cut_off("the stream ended before completion", rid)
        missing = missing_fields(_APPLIED, options, reading.echo)
        if require_quotes and any(
            c.kind in _QUOTED_KINDS and not c.quote for c in reading.citations
        ):
            missing.append("require_quotes")
        if missing:
            unapplied = not_applied_error(ASSISTANT_ROUTE, missing, stored=False)
            unapplied.request_id = rid
            raise unapplied
        yield reading.answer()

    async def ask(
        self,
        question: str,
        *,
        history: Sequence[Mapping[str, str]] | None = None,
        namespace: str | None = None,
        answer_chars: int | None = None,
        turn_key: str | None = None,
        history_budget_chars: int | None = None,
        effort: Literal["", "low", "medium", "high"] = "",
        namespaces: Sequence[str] | None = None,
        audience: str | None = None,
        live: bool | None = None,
        charts: bool | None = None,
        citation_retry: bool = False,
        require_quotes: bool = False,
        clarify: bool = False,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
        request_id: str | None = None,
        on_behalf_of: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> AssistantAnswer:
        """`stream`, whole: the `AssistantAnswer` once the answer ends."""
        async for event in self.stream(
            question,
            history=history,
            namespace=namespace,
            answer_chars=answer_chars,
            turn_key=turn_key,
            history_budget_chars=history_budget_chars,
            effort=effort,
            namespaces=namespaces,
            audience=audience,
            live=live,
            charts=charts,
            citation_retry=citation_retry,
            require_quotes=require_quotes,
            clarify=clarify,
            read_timeout_s=read_timeout_s,
            request_id=request_id,
            on_behalf_of=on_behalf_of,
            extra_headers=extra_headers,
        ):
            if isinstance(event, AssistantAnswer):
                return event
        raise AssertionError("unreachable: stream ends with an answer or raises")

    async def feedback(self, run_id: str, label: str, *, note: str | None = None) -> dict[str, Any]:
        """Label one answer by its run id: `correct`, `partly_correct`, `wrong`, `unsure`, or
        `retracted` to withdraw your label. The label is stored under the person the token
        stands for (or acts for), replaces your earlier label on the run, and answers 404 for
        a run you cannot read."""
        body: dict[str, Any] = {"org": self._agent.org, "run_id": run_id, "label": label}
        if note:
            body["note"] = note
        out: dict[str, Any] = await self._agent.transport.post(FEEDBACK_ROUTE, body)
        return out


def _read(event: dict[str, Any], reading: _Reading) -> str:
    """Fold one chunk into `reading`; the text it adds. Any other `loom.*` event, such
    as one a newer server sends, adds nothing and changes nothing."""
    kind = event.get("object")
    if kind == "loom.citations":
        reading.citations = _citations(event.get("citations"))
        reading.support = _support(event.get("support"))
        names = event.get("unknown_names")
        reading.unknown_names = tuple(str(n) for n in names) if isinstance(names, list) else ()
        reading.steps = _steps(event.get("steps"))
        reading.steps_cut = event.get("steps_cut") is True
        searched, coverage = event.get("searched"), event.get("coverage")
        reading.searched = (
            tuple(s for s in searched if isinstance(s, str)) if isinstance(searched, list) else ()
        )
        reading.coverage = coverage if isinstance(coverage, dict) else None
        reading.wrapped_up = event.get("wrapped_up") is True
        reading.not_checked = _not_checked(event.get("not_checked"))
        reading.history_used = _history_used(event.get("history_used"))
        reading.charts_dropped = _charts_dropped(event.get("charts_dropped"))
        reading.echo = {k: event[k] for k in _ECHO if k in event}
        reading.clarification = _clarification(event.get("clarification"))
        return ""
    if kind == "loom.chart":
        # One chart per event, in the order the answer declared them.
        if (chart := _chart(event.get("chart"))) is not None:
            reading.charts = (*reading.charts, chart)
        return ""
    if kind == "loom.text_retry":
        # The corrected text follows: no earlier piece is part of the answer.
        reading.text.clear()
        return ""
    if kind == "loom.done":
        # How the answer ran, which the answer carries: no event of its own.
        reading.completion = _completion(event.get("completion"))
        ignored = event.get("ignored_args")
        reading.ignored_args = tuple(str(a) for a in ignored) if isinstance(ignored, list) else ()
        withheld = event.get("screen_withheld")
        reading.screen_withheld = withheld if isinstance(withheld, str) else ""
        return ""
    if isinstance(kind, str) and kind.startswith("loom."):
        # The steps so far while the answer streams, which the answer carries; the end of
        # its text; or an event this SDK does not know.
        return ""
    reading.run_id = reading.run_id or str(event.get("id") or "")
    reading.model = reading.model or str(event.get("model") or "")
    usage = event.get("usage")
    if isinstance(usage, dict):
        reading.prompt_tokens = _int(usage.get("prompt_tokens"))
        reading.completion_tokens = _int(usage.get("completion_tokens"))
    text = ""
    for choice in event.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            text += delta["content"]
    reading.text.append(text)
    return text


def _progress(event: dict[str, Any]) -> AssistantProgress | AssistantTextRetry | None:
    """What `stream(progress=True)` yields for an event that adds no text, if anything."""
    kind = event.get("object")
    if kind == "loom.step":
        return AssistantProgress(_steps(event.get("steps")))
    if kind == "loom.text_retry":
        return AssistantTextRetry()
    return None


_SUPPORTS = ("supported", "unsupported", "unchecked", "none")


def _support(value: Any) -> str:
    """The answer's support as the server sent it; an unknown or missing value is
    `unchecked`."""
    return value if isinstance(value, str) and value in _SUPPORTS else "unchecked"


def _int(value: Any) -> int:
    """A count the server sent, or 0 when it is not one."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):  # Infinity is JSON to json.loads
        return 0


__all__ = [
    "AssistantAnswer",
    "AssistantChart",
    "AssistantChoice",
    "AssistantCitation",
    "AssistantClarification",
    "AssistantClient",
    "AssistantCompletion",
    "AssistantHistoryUsed",
    "AssistantProgress",
    "AssistantStep",
    "AssistantText",
    "AssistantTextRetry",
    "AssistantUsage",
    "ChartDropped",
]
