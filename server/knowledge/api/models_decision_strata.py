"""Wire models of `knowledge.suites.decision_sample` and `knowledge.suites.decision_label`
(handlers in server/knowledge/app/decision_strata.py and decision_labels.py, the rule, the
gold shape and the labels' agreement in server/knowledge/domain/decision_strata.py)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from server.core.input_bounds import ClosedModel
from server.knowledge.domain.decision_strata import SEED_MAX, Origin


class SampleRuleIn(BaseModel):
    # The origins drawn, each by its own share; empty draws all five.
    origins: list[Origin] = Field(default_factory=list, max_length=5)
    # Mined decisions drawn per origin for the precision sample (0-500).
    precision_per_origin: int = Field(default=100, ge=0, le=500)
    # Documents drawn per origin for the labelling sample (0-200).
    documents_per_origin: int = Field(default=30, ge=0, le=200)
    # Whether each sampled document's set takes up to three documents linked to it.
    linked: bool = True
    # The item-time window, at most 366 days; unset, the 90 days before `until`.
    since: AwareDatetime | None = None
    # The window's end; unset, now.
    until: AwareDatetime | None = None
    # Source names of the namespace to draw from; empty draws every source that is not
    # rolling and either mines decisions or is mirrored. A rolling source is never drawn.
    sources: list[str] = Field(default_factory=list, max_length=32)
    # The seed of the draw's hash order (0 to 2^53 - 1); set it to repeat an earlier draw,
    # unset draws one.
    seed: int | None = Field(default=None, ge=0, le=SEED_MAX)


class DecisionSampleInput(BaseModel):
    """Draw, read, report on or close a namespace's measurement task of mined decisions."""

    org: str
    namespace: str
    # `draw` a new task (refused while one is open), `get` a task with its stored report,
    # `report` to compute and store the task's figures, `close` it.
    action: Literal["draw", "get", "report", "close"]
    # With `get`, `report` or `close`, the task; '' names the open task, else the newest
    # closed one.
    task_id: str = Field(default="", max_length=64)
    # With `draw` only: the rule the task is drawn by; unset takes every default.
    rule: SampleRuleIn | None = None
    # With `get`: also list the sampled items your own read admits, a page at a time.
    include_items: bool = False
    # Items per page (1-100).
    limit: int = Field(default=50, ge=1, le=100)
    # The `next_cursor` of the page before.
    cursor: str = Field(default="", max_length=64)

    @model_validator(mode="after")
    def _fields_of_their_action(self) -> DecisionSampleInput:
        if self.rule is not None and self.action != "draw":
            raise ValueError("`rule` is sent with the `draw` action only")
        if self.task_id and self.action == "draw":
            raise ValueError("`task_id` is sent with `get` or `close` only; a draw makes one")
        return self


class OriginProgress(BaseModel):
    # Mined decisions drawn for the precision sample, and those a person's review stands on
    # (confirmed, corrected or marked wrong).
    precision_drawn: int = 0
    precision_reviewed: int = 0
    # Documents drawn for the labelling sample.
    documents_drawn: int = 0
    # Documents a link of a sampled document joined to its set.
    linked_drawn: int = 0
    # Items a labeller holds, items both labellers labelled, and items a third labeller
    # adjudicated.
    claimed: int = 0
    labelled_twice: int = 0
    adjudicated: int = 0
    # Items whose address holds no live document now.
    left: int = 0
    # How many fewer than the rule asked the draw found.
    short: int = 0


class SampledItemOut(BaseModel):
    # The item's id within its task.
    item_id: str
    # `precision`: a mined decision; `labelling`: a document.
    item_kind: Literal["precision", "labelling"]
    # Where the item's words were said.
    origin: Origin
    # The task's namespace, also for an item read through its own list.
    namespace: str
    # `namespace`: every admin of the namespace reads the item; `per_item`: only a reader
    # its own access list admits.
    access: Literal["namespace", "per_item"]
    # The document's address; for a decision, the address of the item it was first mined
    # from.
    source_uri: str
    # The document's revision live at the draw; for a decision, the one it was first
    # mined from.
    revision: int
    # The set the item is claimed with: a sampled document's item id for it and its
    # linked documents, else the item's own id.
    set_id: str
    # The mined decision's memory id; '' for a document.
    memory_id: str = ""
    # The mined decision's memory key; '' for a document.
    memory_key: str = ""


class FigureOut(BaseModel):
    # The items the figure counts as hits, and the items it counts.
    hits: int = 0
    n: int = 0
    # hits / n and its Wilson 95% interval; null over no items.
    value: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    # `pass`; `fail`, below the gate; `too_few`, over fewer than 30 items, which never
    # alerts; `not_measured`, a people figure no review can correct yet, which never alerts.
    state: Literal["pass", "fail", "too_few", "not_measured"] = "too_few"


class OriginFigures(BaseModel):
    # From the reviewed precision sample: mined decisions a person kept, and among them the
    # decision makers, owners and due dates a person kept.
    decision_precision: FigureOut = Field(default_factory=FigureOut)
    maker_precision: FigureOut = Field(default_factory=FigureOut)
    owner_precision: FigureOut = Field(default_factory=FigureOut)
    due_precision: FigureOut = Field(default_factory=FigureOut)
    # From the labelled documents: gold decisions a mined decision found, and gold owners
    # it named.
    decision_recall: FigureOut = Field(default_factory=FigureOut)
    owner_recall: FigureOut = Field(default_factory=FigureOut)
    # From the linked sets whose every document has settled gold (two agreeing labels or
    # an adjudication): item pairs a mined decision joined that state one decision, and
    # such pairs it joined.
    lineage_precision: FigureOut = Field(default_factory=FigureOut)
    lineage_recall: FigureOut = Field(default_factory=FigureOut)


class SourceFigures(BaseModel):
    decision_precision: FigureOut = Field(default_factory=FigureOut)
    decision_recall: FigureOut = Field(default_factory=FigureOut)


class DecisionSampleOutput(BaseModel):
    # '' with state `none`.
    task_id: str = ""
    # `none`: the namespace has no task.
    state: Literal["open", "closed", "none"]
    # The rule the task was drawn by, every default filled in.
    rule: SampleRuleIn | None = None
    # The rule as one sentence a person can check.
    rule_text: str = ""
    # When the task was drawn (UTC).
    drawn_at: datetime | None = None
    # Each drawn origin's progress.
    origins: dict[str, OriginProgress] = Field(default_factory=dict)
    # With `include_items`: the page's items your own read admits, by reference.
    items: list[SampledItemOut] = Field(default_factory=list)
    # The page's items your read does not admit.
    hidden_items: int = 0
    # Pass as `cursor` for the next page; '' on the last.
    next_cursor: str = ""
    # The task's latest report, as `report` computed it: every figure per drawn origin
    # with its interval and state; empty before the first report.
    figures: dict[str, OriginFigures] = Field(default_factory=dict)
    # The latest report's decision precision and recall per source.
    by_source: dict[str, SourceFigures] = Field(default_factory=dict)
    # The origins with a figure below the gate in the latest report.
    below_gate: list[str] = Field(default_factory=list)
    # When the latest report was computed (UTC); null before the first.
    reported_at: datetime | None = None
    # The origins Loom ships decision mining on for, whose public stratum passed the gate.
    public_default_origins: list[str] = Field(default_factory=list)


# A label holds references only: spans, pointers and dates, never an item's words. Each of
# its objects refuses a key it does not declare, so a text sent beside them is refused, not
# dropped.


class SpanIn(ClosedModel):
    # The 1-based turn of the item's turn map; 0 for an item with no turn map.
    turn: int = Field(default=0, ge=0, le=100_000)
    # Characters [start, end) of the turn's text, or of the item's text at turn 0; both -1
    # (the default) mark the whole turn, which for a person means its speaker.
    start: int = Field(default=-1, ge=-1, le=10_000_000)
    end: int = Field(default=-1, ge=-1, le=10_000_000)


class PointerIn(ClosedModel):
    # Another item of the same set, which states the same decision at `span`.
    item_id: str = Field(max_length=64)
    span: SpanIn


class GoldDecisionIn(ClosedModel):
    # The decision's reference within the label: 1 to 40 of a-z, 0-9, _ and -.
    ref: str = Field(pattern=r"^[a-z0-9_-]{1,40}$")
    # Where the item states or confirms the decision (1-8 spans).
    support: list[SpanIn] = Field(min_length=1, max_length=8)
    # Where the item names who decided, and who carries it out; unset when it names no one.
    maker: SpanIn | None = None
    owner: SpanIn | None = None
    # The due date the item states, as a calendar date; unset when it states none.
    due: date | None = None
    # Where other items of the set state the same decision (at most 8).
    same_as: list[PointerIn] = Field(default_factory=list, max_length=8)


class DecisionLabelInput(BaseModel):
    """Claim, read, label, adjudicate or give back the sampled items of a namespace's
    decision sample, as a labeller."""

    org: str
    namespace: str
    # The task; '' (the default) names the namespace's open task.
    task_id: str = Field(default="", max_length=64)
    # `list` your claimed items, `claim` new ones, `get` one, `label` it, `adjudicate` two
    # labels of it that disagree, or `release` its set.
    action: Literal["list", "claim", "get", "label", "adjudicate", "release"]
    # With `list` and `claim`: documents to label, or mined decisions to review.
    item_kind: Literal["labelling", "precision"] = "labelling"
    # With `claim`: how many sets (documents) or items (decisions) to take (1-10).
    count: int = Field(default=5, ge=1, le=10)
    # With `list`: sets per page (1-50).
    limit: int = Field(default=20, ge=1, le=50)
    # With `list` and `claim`: the `next_cursor` of the call before, to read on from where
    # it stopped.
    cursor: str = Field(default="", max_length=64)
    # Required with `get`, `label`, `adjudicate` and `release`: the item.
    item_id: str = Field(default="", max_length=64)
    # With `label` and `adjudicate`: the item's gold decisions (at most 50); a refusal
    # names the first decision that does not validate.
    decisions: list[GoldDecisionIn] = Field(default_factory=list, max_length=50, fail_fast=True)
    # With `label` and `adjudicate`: the revision each item the decisions are read from
    # was read at, by item id, as `get` and `list` answer it: the item's own, and that of
    # every item a `same_as` pointer names (at most 8).
    revisions: dict[str, int] = Field(default_factory=dict, max_length=8, fail_fast=True)
    # With `label` and `adjudicate`: the version of the label or adjudication it replaces,
    # 0 for the first; a label is replaced only until the item's other label is in.
    if_version: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _item_with_item_actions(self) -> DecisionLabelInput:
        if self.action not in ("list", "claim") and not self.item_id:
            raise ValueError(f"`item_id` is required with the `{self.action}` action")
        return self


class LabelItemOut(SampledItemOut):
    # Where the item stands for you: `claimed`, `labelled` (your label is in), `agreed`,
    # `needs_adjudication`, `adjudicated`, `reviewed` (a decision with a person's standing
    # review) or `drifted` (its document changed after it was labelled; out of every
    # figure).
    state: Literal[
        "claimed",
        "labelled",
        "agreed",
        "needs_adjudication",
        "adjudicated",
        "reviewed",
        "drifted",
    ]
    # The turns of the item's pinned revision; 0 for an item with no turn map.
    turns: int = 0
    # With `get`, `label` and `adjudicate`: your label, or the item's adjudication when you
    # hold its set to adjudicate.
    label: list[GoldDecisionIn] = Field(default_factory=list)
    # The version of that label or adjudication; 0 before the first.
    label_version: int = 0
    # To the adjudicator, while the item needs adjudication: the two labels, in their order.
    other_labels: list[list[GoldDecisionIn]] = Field(default_factory=list)


class DecisionLabelOutput(BaseModel):
    # The task acted on; '' with `task_state` `none`.
    task_id: str = ""
    # `none`: the namespace has no open task and none was named.
    task_state: Literal["open", "closed", "none"]
    # The items the action read or claimed, by reference.
    items: list[LabelItemOut] = Field(default_factory=list)
    # With `claim`: it took nothing and read every set left past `cursor`, so nothing there
    # is left that you may take now.
    none_left: bool = False
    # Pass as `cursor` to read on, '' once nothing is left: with `list`, the next page;
    # with `claim`, the sets past the one it stopped at.
    next_cursor: str = ""
