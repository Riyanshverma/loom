"""Learnings review queue — human-in-the-loop promotion of seeder
candidates into the institutional shared zone."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD
from server.operations.reply_shape import ReplyResume

LearningStatus = Literal["pending", "promoted", "rejected"]
ReviewDecision = Literal["promote", "reject", "rewrite"]
# What a review decided: a rewritten draft is stored under the status `rejected`.
# Empty for a pending entry of the list, and in the answer of a build that does not
# serve the field.
ListedDecision = Literal["", "promoted", "rejected", "rewritten"]


class LearningsListInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    status: LearningStatus | None = None  # None = pending
    # At most this many candidates, 1-500, newest proposal first.
    limit: int = Field(default=50, ge=1, le=500)
    source_kind: str | None = None  # None = all seeders


class _LearningEntry(BaseModel):
    candidate_id: str
    memory_key: str
    memory_type: str
    proposed_value: Annotated[Any, CONTENT]
    # Supporters behind the candidate; for `assistant_turn`, the distinct end users.
    supporter_count: int
    # `assistant_turn` only (0 otherwise): distinct (user, session) pairs that
    # stated the rule.
    supporter_sessions: int = 0
    # `assistant_turn` only (0 otherwise): distinct principals that wrote its
    # supporter rows. One token can send many user_ids.
    supporter_writers: int = 0
    confidence_avg: float
    supporters: list[str]
    rationale: Annotated[str, CONTENT]
    source_kind: str = "memory_supporters"
    # The gap id or query-history group that produced a definition draft, the gap a
    # `curator_draft` answers, or `<live source id>/<12 hex of the statement shape>` for a
    # `live_operation`; empty otherwise.
    source_resource_id: str = ""
    # The server's hash of `proposed_value` for a `curator_draft`, and for a pending
    # `live_operation` whose `proposed_value` carries the `golden_params` its approval
    # would add, read from the newest kept run; '' otherwise. Echo it as
    # `approved_sha256` to `learnings.review`; never compute it.
    content_sha256: str = ""
    # `curator_draft` only (null otherwise): where the draft's text comes from, as a
    # pointer: the `kind`, `key`, `version` and `sha256` of the shared document it
    # cites, the keys to `recheck`, the `run_id` of the pass that drafted it and the
    # draft it is a `redraft_of`. Never a quote or a passage.
    evidence: dict[str, Any] | None = None
    # The agent an `assistant_turn` candidate is a rule for, and the agent the fact of an
    # accepted `curator_draft` is stored under; '' for other producers.
    agent: str = ""
    status: LearningStatus
    proposed_at: datetime
    decided_at: datetime | None = None
    decided_by: str = ""
    decision_reason: Annotated[str, CONTENT] = ""
    # What was decided; '' while pending. `rewritten`, for a `curator_draft` only: its
    # reviewer wrote the fact in their own text, and `status` is `rejected`.
    decision: ListedDecision = ""
    # The fact a rewritten `curator_draft` left, for `memory.get_by_id`; '' otherwise.
    memory_id: str = ""


class LearningsListOutput(AudienceEcho):
    # Candidates with the requested status in `namespace`, newest proposal first.
    rows: list[_LearningEntry]


PromotionDestination = Literal["memory", "knowledge", "both"]


class LearningsReviewInput(BaseModel):
    org: str
    namespace: str
    # The queued candidate to decide; one unknown in `namespace` answers 404.
    candidate_id: str
    # `promote` writes it to `destination` and marks it promoted, `reject` only marks it
    # rejected, and `rewrite` stores `value` as the reviewer's own fact and closes the
    # draft. `rewrite` is for a `curator_draft` only (422 otherwise): the fact keeps the
    # draft's citation, and the draft's text is never served. A decided `curator_draft`
    # takes no other decision (409).
    decision: ReviewDecision
    # Why; stored as `decision_reason` and carried into the promoted row's provenance.
    # Empty on `rewrite`, and never text that begins `rewritten:` (422). The ledger row
    # keeps only its length.
    reason: Annotated[str, LEDGER_WITHHELD] = ""
    # On `rewrite`: the reviewer's text of the fact, at most 2,000 characters, not blank
    # and not the draft's own text (422). Refused on `promote` and `reject` (422). It is
    # written as a `memory.set` value is, so the ledger row keeps only its length.
    value: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=2000)
    # Where a promotion lands: 'memory', 'knowledge' or 'both', but query_history,
    # knowledge_gap and curator_draft candidates allow only 'memory', and a live_operation,
    # approved into its live source's spec, takes none (422); unset is 'knowledge' for an
    # assistant_turn rule and 'memory' otherwise.
    destination: PromotionDestination | None = None
    # Promotion label for other candidates (default 'learnings-reviewer'); query_history,
    # knowledge_gap, curator_draft and live_operation use the authenticated actor instead,
    # and the audit subject always records the authenticated actor.
    approver: str = "learnings-reviewer"
    # To promote or rewrite a `curator_draft`, or to promote a `live_operation`: the
    # `content_sha256` `learnings.list` served for it, so the text or the golden
    # parameters decided on are the ones read. Empty or another hash answers 409
    # PRECONDITION_FAILED and changes nothing; ignored for every other candidate and on
    # `reject`.
    approved_sha256: str = ""


class LearningsReviewOutput(BaseModel):
    # The candidate, echoed.
    candidate_id: str
    # The status the candidate holds after this call: `rejected` after a rewrite.
    new_status: LearningStatus
    # What the candidate's review decided; read this for the outcome. Every answer
    # of this build sets it. It is empty only from a build that does not serve it,
    # and `new_status` then says what was stored.
    decision: ListedDecision = ""
    # After a rewrite: the fact that holds the reviewer's text; '' otherwise.
    memory_id: str = ""
    # True when this call wrote memory: `loom.shared` for a supporters candidate, a
    # namespace row for a seeder, the agent's `user_id` '-' row for a bot's rule.
    # False after a rewrite, which promotes nothing.
    promoted_to_shared: bool = False
    # True when this call upserted the candidate as a knowledge document.
    promoted_to_knowledge: bool = False
    # source_uri the knowledge doc was upserted under (for later knowledge.delete).
    knowledge_source_uri: str = ""
    # When this call ran (UTC), also on a repeat that changed nothing.
    decided_at: datetime
    report_id: str = Field(
        default="",
        description=(
            "For an accepted or rewritten `curator_draft` whose source is a problem "
            "report: the report's id. Resolve the report with "
            "`knowledge.reports.update`, `action` `resolve`, `resolution_kind` `memory`, "
            "`resolution_key` the draft's `memory_key` and `resolution_agent` the "
            "draft's `agent`. Empty for every other candidate and for a rejection."
        ),
    )


# Per-namespace pending/promoted/rejected counts + approve-ratio for the
# Health view's Extraction Quality panel.
class LearningsQualityInput(ReplyResume):
    org: str
    namespace: str | None = None  # None = org-wide rollup
    # Only candidates from this producer; None counts every producer. The default
    # counts the conversation seeder, the extraction quality the Health panel reports;
    # `assistant_turn` is a bot's rules about itself, not extraction quality.
    source_kind: str | None = "conversation_seeder"


class LearningsQualityRow(BaseModel):
    namespace: str
    pending: int
    promoted: int
    rejected: int
    approve_ratio: float  # promoted / (promoted + rejected); 0 when no decisions


class LearningsQualityOutput(BaseModel):
    # One row per namespace the caller may see, most pending first; empty without access.
    rows: list[LearningsQualityRow]
