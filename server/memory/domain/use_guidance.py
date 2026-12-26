"""How an agent may use one authorized revision, given only the evidence it can read."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal, cast, get_args

from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer

from server.core.content_tag import CONTENT
from server.core.hashing import hash_text
from server.core.ifc import UNKNOWN
from server.memory.domain import proposal_review, record_kinds, trust
from server.memory.domain.definition_disputes import State
from server.memory.domain.event_refs import EventFreshness
from server.memory.domain.provenance import SOURCE_CLASSES
from server.memory.domain.redaction_lineage import is_content_hash

NextStep = Literal[
    "inspect_only",
    "clarify_dispute",
    "recheck_source",
    "obtain_review",
    "validate_lead",
    "follow_if_applicable",
]
Reason = Literal[
    "diagnostic_only",
    # An experiment's evidence or its writer showed this hypothesis wrong.
    "evidence_refuted",
    # The team set this aside; it was not shown wrong.
    "not_pursued",
    "dispute_unresolved",
    "source_recheck_needed",
    "code_recheck_needed",
    # A PR or issue the text calls unfinished merged or closed after it was written.
    "event_recheck_needed",
    # A memory the row rests on changed after the row was written or last confirmed.
    "upstream_recheck_needed",
    # A decision the document rests on changed after it was written or last confirmed.
    "decision_recheck_needed",
    "review_pending",
    "review_hash_mismatch",
    "required_evidence_unknown",
    "procedure_candidate",
    "human_review_current",
    "process_review_current",
    "no_attestation",
    "review_unknown",
    "source_asserted",
    "source_unchanged",
    "code_unchanged",
    "freshness_unknown",
    "dispute_unknown",
    # The row was put forward and never decided (`memory_stage`): served, never as a rule.
    "stage_undecided",
    # A live document replaces this one: read that one instead.
    "document_replaced",
    # Mined from a meeting or chat and confirmed by no person: a lead to check.
    "discussion_unconfirmed",
    # A word of a meeting decision to check against the recording that nobody checked.
    "check_flags_open",
    # The document a decision was mined from was removed, and a person keeps the decision.
    "source_removed",
    # The document's source or namespace is archived: read what replaces it.
    "source_archived",
]
Review = Literal["human", "process", "stale", "none", "unknown"]
Source = Literal["asserted", "extracted", "observed", "derived", "imported", "external", "unknown"]
# `not_syncing`: a document copy whose source needs a person, failed its last turn or
# was verified by nobody for more than a day.
SourceState = Literal["unchanged", "changed", "missing", "not_syncing", "not_applicable", "unknown"]
CodeState = Literal[
    "fresh", "moved", "changed", "unresolved", "missing", "not_applicable", "unknown"
]
Dispute = Literal["unresolved", "none", "unknown"]
# Whether a memory the row rests on (`depends_on`, `derived_from`) changed after the row
# was written or last confirmed; `not_applicable` for a row that rests on none.
UpstreamState = Literal["changed", "unchanged", "unknown", "not_applicable"]
# Whether a decision the document rests on changed after it was written or last
# confirmed: `outcome_recorded` when every change is an outcome recorded as working;
# `not_applicable` for a document with no open decision mark.
DecisionFreshness = Literal["changed", "outcome_recorded", "not_applicable"]
ProcedureState = Literal[
    "candidate", "exercised", "authored", "quarantined", "template", "not_applicable", "unknown"
]


class GuidanceLifecycle(BaseModel):
    # A memory row's status, or a document hit's `current`, `archived` or `superseded`
    # where its source's lifecycle was read (`unknown` where it was not).
    status: str
    procedure_status: ProcedureState
    review_requirement: Literal["pending", "none", "unknown"]
    # An archived document's archive date; left off the wire otherwise.
    archived_on: date | None = None
    # What replaces an archived document, as the reader reaches it: 'namespace/name' of a
    # source, 'namespace' of a namespace; left off the wire when none.
    preferred: list[str] | None = None

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for name in ("archived_on", "preferred"):
            if getattr(self, name) is None:
                data.pop(name, None)
        return data


class GuidanceFreshness(BaseModel):
    source: SourceState
    code: CodeState
    # `closed` when a PR or issue the text calls unfinished merged or closed after it was
    # written; left off the wire otherwise.
    event: EventFreshness = "not_applicable"
    # `changed` when a memory the row rests on changed after the row was written or last
    # confirmed; left off the wire for a row that rests on none.
    upstream: UpstreamState = "not_applicable"
    # `changed` when a decision the document rests on changed after it was written or
    # last confirmed, `outcome_recorded` when each such change records a working outcome;
    # left off the wire for a document with no open decision mark.
    decision: DecisionFreshness = "not_applicable"

    @model_serializer(mode="wrap")
    def _omit_not_applicable(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for name in ("event", "upstream", "decision"):
            if getattr(self, name) == "not_applicable":
                data.pop(name, None)
        return data


class OtherClaim(BaseModel):
    """Another live definition that holds a name of the served one."""

    memory_key: str
    memory_id: str
    version: int
    # The hash `memory.promote` and `conflicts.resolve` take as an approved hash.
    content_sha256: str
    actor: str  # the writer of the claim's head
    term: Annotated[str, CONTENT]  # as written
    applies_to: Annotated[dict[str, str], CONTENT]
    # The definition's `body`, cut at `OTHER_BODY_CHARS`; null when it is not a string,
    # when the comparison that lists it already carries `RESPONSE_BODIES` bodies, when
    # the search keeps reviewed rows only and no person other than the writer attested
    # the text.
    body: str | None
    # How the head's content entered memory: the row's class, or `imported` for a row
    # that stores none or one Loom does not know (`provenance.fenced_class`). A reader
    # fences as data the body of a claim whose class is `imported` or `external`.
    source_class: str = ""


class DefinitionDisputeDetail(BaseModel):
    """The other live definitions of a served definition's names, in its namespace."""

    state: State
    names: Annotated[list[str], CONTENT]  # folded, sorted, the first `DISPUTE_NAMES`
    applies_to: Annotated[dict[str, str], CONTENT]  # the scope the served definition declares
    others: list[OtherClaim]  # by key, the first `OTHER_CLAIMS`
    # A claim or a body was left out or cut, the namespace's definitions were not all
    # compared, or a definition changed during the read.
    incomplete: bool


# The bounds of one `DefinitionDisputeDetail`, and of the bodies one comparison carries:
# a search, a file read and a stack make one, a pack two, a code answer one for each
# file whose lessons it reads.
OTHER_CLAIMS = 3
OTHER_BODY_CHARS = 600
DISPUTE_NAMES = 8
RESPONSE_BODIES = 20


@dataclass(frozen=True, slots=True)
class DiscussionFacts:
    """What a decision's trust fields say of how far to rely on it
    (`decision_trust.facts_of`). Each fact names its own reason, so a guidance decided
    again reads them back from its reasons (`_discussion_in`)."""

    unconfirmed: bool  # mined from a discussion, and no person stands behind it
    flags_open: bool  # a check flag that no confirm or edit reviewed
    source_gone: bool  # its document left through a removal the cascade recorded


class UseGuidance(BaseModel):
    next_step: NextStep
    reasons: list[Reason]
    source_class: Source
    lifecycle: GuidanceLifecycle
    review: Review
    freshness: GuidanceFreshness
    dispute: Dispute
    # Set on a definition whose name another live definition of the namespace holds
    # with different text; left off the wire otherwise.
    definition_dispute: DefinitionDisputeDetail | None = None

    @model_serializer(mode="wrap")
    def _omit_no_dispute(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.definition_dispute is None:
            data.pop("definition_dispute", None)
        return data


def _review(row: Mapping[str, Any]) -> Review:
    if "verified_by" not in row or row["verified_by"] is None:
        return "unknown"
    if not row["verified_by"]:
        return "none"
    actor = str(row["verified_by"])
    if not trust.is_valid_actor(actor):
        return "unknown"
    stored = row.get("value")
    whole = isinstance(stored, str) and not row.get("value_truncated")
    current = trust.live_sha256(row.get("content_sha256"), stored if whole else None)
    attested = hash_text(row.get("verified_sha256"))
    if not is_content_hash(current) or not is_content_hash(attested):
        return "unknown"
    return trust.verification_state(actor, attested, current)


def guidance_for_row(
    row: Mapping[str, Any],
    *,
    code_state: str = "unknown",
    source_state: str = "unknown",
    procedure_status: str = "not_applicable",
    dispute: str = "unknown",
    stage: str = "",
    event_state: str = "not_applicable",
    upstream_state: str = "not_applicable",
    pursuit: record_kinds.Pursuit = "",
    discussion: DiscussionFacts | None = None,
) -> UseGuidance:
    """Project facts selected for the served revision. A missing column has unknown coverage.
    `stage` is the row's `memory_stage` value: an undecided row's reasons say so.
    `event_state` is `closed` when an event makes the revision out of date; an event that
    could not be read is `not_applicable`, so it never makes the guidance uncertain.
    `upstream_state` is the row's upstream state (`upstream.notes_for_rows`): `changed`
    asks for a recheck, `unknown` changes neither the step nor the reasons. `pursuit` is
    the row's `record_kinds.state_value`: a refuted or set-aside row is inspect-only.
    `discussion`: a decision's trust facts, None for any other row."""
    status = str(row.get("status") or row.get("status_text") or "unknown")
    origin = row.get("source_class")
    source = cast(Source, origin if origin in SOURCE_CLASSES else UNKNOWN)
    proc = cast(
        ProcedureState,
        procedure_status if procedure_status in get_args(ProcedureState) else "unknown",
    )
    lifecycle = GuidanceLifecycle(
        status=status,
        procedure_status=proc,
        review_requirement=(
            "pending"
            if proposal_review.pending_review(dict(row, status=status))
            else "none"
            if row.get("requires_review") is not None
            else "unknown"
        ),
    )
    if (
        source_state == "unknown"
        and source == "asserted"
        and row.get("source_trace") == ""
        and row.get("source_resource_id") == ""
    ):
        source_state = "not_applicable"
    freshness = GuidanceFreshness(
        source=cast(
            SourceState, source_state if source_state in get_args(SourceState) else "unknown"
        ),
        code=cast(CodeState, code_state if code_state in get_args(CodeState) else "unknown"),
        event=cast(
            EventFreshness,
            event_state if event_state in get_args(EventFreshness) else "not_applicable",
        ),
        upstream=cast(
            UpstreamState,
            upstream_state if upstream_state in get_args(UpstreamState) else "not_applicable",
        ),
    )
    dispute_state = cast(Dispute, dispute if dispute in get_args(Dispute) else "unknown")
    if status == "conflicted":
        dispute_state = "unresolved"
    return _decided(
        source,
        lifecycle,
        _review(row),
        freshness,
        dispute_state,
        undecided=stage == "undecided",
        pursuit=pursuit,
        discussion=discussion,
    )


# worst first: the order `worse_source_state` keeps
_SOURCE_WORST: tuple[SourceState, ...] = (
    "missing",
    "changed",
    "not_syncing",
    "unknown",
    "unchanged",
    "not_applicable",
)


def worse_source_state(a: SourceState, b: SourceState) -> SourceState:
    """The worse of two source states."""
    return min(a, b, key=_SOURCE_WORST.index)


def document_guidance(
    source_class: str,
    source_state: str = "",
    *,
    code_state: str = "not_applicable",
    built_from: SourceState | None = None,
    replaced: bool = False,
    decision: DecisionFreshness = "not_applicable",
) -> UseGuidance:
    """The guidance of a document hit, whose lifecycle and review are not read. With no
    `source_state` from a sync state, only a writer's own document (`asserted`) is known
    to have no source. `code_state`: the state of the code the hit's section describes
    (`not_applicable` for a section that tracks none). `built_from`: the state of the
    documents it was built from (None: built from none), the worse of it and a sync state
    when the document has both. `replaced`: a live document replaces it. `decision`: how
    the decisions it rests on changed."""
    state = source_state or ("not_applicable" if source_class == "asserted" else "unknown")
    if built_from is not None:
        synced = cast(SourceState, state) if state in get_args(SourceState) else "unknown"
        state = worse_source_state(built_from, synced) if source_state else built_from
    guidance = guidance_for_row(
        {"source_class": source_class}, code_state=code_state, source_state=state
    )
    if not replaced and decision == "not_applicable":
        return guidance
    lifecycle = (
        guidance.lifecycle.model_copy(update={"status": "superseded"})
        if replaced
        else guidance.lifecycle
    )
    return _decided(
        guidance.source_class,
        lifecycle,
        guidance.review,
        guidance.freshness.model_copy(update={"decision": decision}),
        guidance.dispute,
        undecided="stage_undecided" in guidance.reasons,
        replaced=replaced,
    )


def at_code_state(guidance: UseGuidance, code_state: CodeState) -> UseGuidance:
    """`guidance` as its other facts decide it with the code at `code_state`: what a reader
    serves for a revision whose links were checked against another branch than its answer's.
    A definition's dispute and the other claims it carries are no fact of the code: both
    are kept."""
    freshness = guidance.freshness.model_copy(update={"code": code_state})
    decided = _decided(
        guidance.source_class,
        guidance.lifecycle,
        guidance.review,
        freshness,
        guidance.dispute,
        undecided="stage_undecided" in guidance.reasons,
        replaced="document_replaced" in guidance.reasons,
        archived="source_archived" in guidance.reasons,
        pursuit=_pursuit_of(guidance.reasons),
        discussion=_discussion_in(guidance.reasons),
    )
    decided.definition_dispute = guidance.definition_dispute
    return decided


def _discussion_in(reasons: list[Reason]) -> DiscussionFacts:
    """The decision facts a guidance was decided with, read back from the reasons each
    one names: all false for a row that is no decision, as None decides it."""
    return DiscussionFacts(
        unconfirmed="discussion_unconfirmed" in reasons,
        flags_open="check_flags_open" in reasons,
        source_gone="source_removed" in reasons,
    )


def with_dispute(
    guidance: UseGuidance, dispute: Dispute, detail: DefinitionDisputeDetail | None
) -> UseGuidance:
    """`guidance` as its other facts decide it with its definition's dispute read as
    `dispute`, carrying `detail`. A conflicted row stays unresolved."""
    state: Dispute = "unresolved" if guidance.lifecycle.status == "conflicted" else dispute
    decided = _decided(
        guidance.source_class,
        guidance.lifecycle,
        guidance.review,
        guidance.freshness,
        state,
        undecided="stage_undecided" in guidance.reasons,
        replaced="document_replaced" in guidance.reasons,
        archived="source_archived" in guidance.reasons,
        pursuit=_pursuit_of(guidance.reasons),
        discussion=_discussion_in(guidance.reasons),
    )
    decided.definition_dispute = detail
    return decided


def with_lifecycle(
    guidance: UseGuidance, status: str, archived_on: date | None, preferred: list[str]
) -> UseGuidance:
    """`guidance` as its other facts decide it with a document's lifecycle read: `status`
    is `current`, `archived` or `superseded`; an archived document carries its date and
    what replaces it (`preferred`, as the reader reaches it), and its reason."""
    lifecycle = guidance.lifecycle.model_copy(
        update={"status": status, "archived_on": archived_on, "preferred": preferred or None}
    )
    decided = _decided(
        guidance.source_class,
        lifecycle,
        guidance.review,
        guidance.freshness,
        guidance.dispute,
        undecided="stage_undecided" in guidance.reasons,
        replaced="document_replaced" in guidance.reasons,
        archived=status == "archived",
        pursuit=_pursuit_of(guidance.reasons),
        discussion=_discussion_in(guidance.reasons),
    )
    decided.definition_dispute = guidance.definition_dispute
    return decided


def _pursuit_of(reasons: list[Reason]) -> record_kinds.Pursuit:
    """The `pursuit` a guidance was decided with, read back from its reasons."""
    if "evidence_refuted" in reasons:
        return "refuted"
    return "set_aside" if "not_pursued" in reasons else ""


def _decided(
    source: Source,
    lifecycle: GuidanceLifecycle,
    review: Review,
    freshness: GuidanceFreshness,
    dispute_state: Dispute,
    *,
    undecided: bool = False,
    replaced: bool = False,
    archived: bool = False,
    pursuit: record_kinds.Pursuit = "",
    discussion: DiscussionFacts | None = None,
) -> UseGuidance:
    """The step and its reasons for the projected facts: the first rule that applies decides.
    An `undecided` row adds its reason and leaves the step as the rules decide it; a
    `replaced` document is to be read again at its replacement, and its `superseded`
    status is a document's, not a retired memory row's; an `archived` document's source
    or namespace is archived, so it is to be read again at what replaces it; a refuted or
    set-aside row (`pursuit`) is read, never followed. A decision whose document the
    cascade recorded as removed (`discussion.source_gone`) has no source to recheck, so
    the later rules decide its step: a person's review at its current content follows it,
    and a changed code link or event still asks for a recheck. An unconfirmed meeting or
    chat decision, one with open check flags and one whose document is gone say so after
    the rules' reasons."""
    status, proc = lifecycle.status, lifecycle.procedure_status
    removed = discussion is not None and discussion.source_gone
    rules: list[tuple[bool, NextStep, Reason]] = [
        (
            (
                status in {"rejected", "withdrawn", "superseded", "duplicate", "retired"}
                and not (status == "superseded" and replaced)
            )
            or proc == "quarantined",
            "inspect_only",
            "diagnostic_only",
        ),
        (pursuit == "refuted", "inspect_only", "evidence_refuted"),
        (pursuit == "set_aside", "inspect_only", "not_pursued"),
        (dispute_state == "unresolved", "clarify_dispute", "dispute_unresolved"),
        (replaced, "recheck_source", "document_replaced"),
        (archived, "recheck_source", "source_archived"),
        (
            freshness.source in {"changed", "missing", "not_syncing"} and not removed,
            "recheck_source",
            "source_recheck_needed",
        ),
        (
            freshness.code in {"changed", "unresolved", "missing"},
            "recheck_source",
            "code_recheck_needed",
        ),
        # Never in the unknown rules below: a repository with no out-of-date checks keeps
        # the guidance it had.
        (freshness.event == "closed", "recheck_source", "event_recheck_needed"),
        (freshness.upstream == "changed", "recheck_source", "upstream_recheck_needed"),
        (freshness.decision == "changed", "recheck_source", "decision_recheck_needed"),
        (lifecycle.review_requirement == "pending", "obtain_review", "review_pending"),
        (review == "stale", "obtain_review", "review_hash_mismatch"),
        (
            status != "active"
            or lifecycle.review_requirement == "unknown"
            or proc == "unknown"
            or "unknown" in (freshness.code, freshness.source),
            "validate_lead",
            "required_evidence_unknown",
        ),
        (proc == "candidate", "validate_lead", "procedure_candidate"),
        (review == "human", "follow_if_applicable", "human_review_current"),
        (review == "process", "validate_lead", "process_review_current"),
        (review == "none", "validate_lead", "no_attestation"),
        (review == "unknown", "validate_lead", "review_unknown"),
    ]
    matched = [(step, reason) for applies, step, reason in rules if applies]
    reasons = [reason for _, reason in matched]
    if undecided:
        reasons.append("stage_undecided")
    if discussion is not None:
        if discussion.unconfirmed:
            reasons.append("discussion_unconfirmed")
        if discussion.flags_open:
            reasons.append("check_flags_open")
        if discussion.source_gone:
            reasons.append("source_removed")
    if source == "asserted":
        reasons.append("source_asserted")
    if freshness.source == "unchanged":
        reasons.append("source_unchanged")
    if freshness.code in {"fresh", "moved"}:
        reasons.append("code_unchanged")
    if "unknown" in (freshness.code, freshness.source):
        reasons.append("freshness_unknown")
    if dispute_state == "unknown":
        reasons.append("dispute_unknown")
    return UseGuidance(
        next_step=matched[0][0],
        reasons=reasons,
        source_class=source,
        review=review,
        lifecycle=lifecycle,
        freshness=freshness,
        dispute=dispute_state,
    )
