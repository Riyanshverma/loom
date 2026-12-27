"""Operations over the wire models in `server.memory.api.models_learnings`."""

from __future__ import annotations

from server.memory.api.models_learnings import (
    LearningsListInput,
    LearningsListOutput,
    LearningsQualityInput,
    LearningsQualityOutput,
    LearningsReviewInput,
    LearningsReviewOutput,
)
from server.memory.app.learnings import (
    handle_learnings_list,
    handle_learnings_quality,
    handle_learnings_review,
    learnings_review_audit_subject,
)
from server.memory.app.read_receipts import records_receipts
from server.operations.base import Operation, Role

learnings_list = Operation(
    name="learnings.list",
    maturity="experimental",
    input_model=LearningsListInput,
    output_model=LearningsListOutput,
    # The handler notes only the records whose values a proposed live operation lists as
    # its golden parameters, and those are its receipts. No gate migration: an older
    # release lists such a draft as stored, with no record's values to receipt.
    handler=records_receipts()(handle_learnings_list),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

learnings_review = Operation(
    name="learnings.review",
    maturity="experimental",
    input_model=LearningsReviewInput,
    output_model=LearningsReviewOutput,
    handler=handle_learnings_review,
    idempotent=True,  # second 'promote' on already-promoted is a no-op
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=learnings_review_audit_subject,
    # Promoting a proposed live operation runs its live source's golden check (up to 60 s)
    # and the spec writes around it before the review's own claim.
    client_timeout_s=120,
)


learnings_quality = Operation(
    name="learnings.quality",
    maturity="experimental",
    input_model=LearningsQualityInput,
    output_model=LearningsQualityOutput,
    handler=handle_learnings_quality,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


OPERATIONS: list[Operation] = [learnings_list, learnings_review, learnings_quality]
