"""The assistant operations the registry serves; wire models are in models.py."""

from __future__ import annotations

from server.assistant.api.models import (
    AssistantAskInput,
    AssistantAskOutput,
    AssistantFeedbackCloseInput,
    AssistantFeedbackCloseOutput,
    AssistantFeedbackListInput,
    AssistantFeedbackListOutput,
    AssistantFeedbackSubmitInput,
    AssistantFeedbackSubmitOutput,
)
from server.assistant.app.ask import handle_assistant_ask
from server.assistant.app.feedback import (
    handle_assistant_feedback_close,
    handle_assistant_feedback_list,
    handle_assistant_feedback_submit,
)
from server.assistant.app.outcomes import with_outcome
from server.operations.base import Operation, Role

assistant_ask = Operation(
    name="assistant.ask",
    maturity="stable",
    contract=1,
    input_model=AssistantAskInput,
    output_model=AssistantAskOutput,
    handler=handle_assistant_ask,
    # Each call spends model budget: never resent.
    idempotent=False,
    required_role=Role.VIEWER,
    audit=False,
    # An answer read under the caller's access now: the idempotency cache never keeps it.
    replays=False,
    # Every refusal names its reason, the client's outcome and a next step, on both
    # transports, the transport's own refusals (rate, validation, the role gate) included.
    error_detail=with_outcome,
)

assistant_feedback_submit = Operation(
    name="assistant.feedback.submit",
    maturity="stable",
    contract=1,
    input_model=AssistantFeedbackSubmitInput,
    output_model=AssistantFeedbackSubmitOutput,
    handler=handle_assistant_feedback_submit,
    # One row per run and labeler: a retry replaces it with the same label.
    idempotent=True,
    required_role=Role.VIEWER,
    # The label row is the record; the audit log outlives an erasure of its labeler.
    audit=False,
    # The handler authorizes the answer's namespaces (`feedback.readable_answer`).
    row_scoped=True,
    # A viewer stores a label row.
    writes=True,
    # No stored answer: the asker and audience paths admit the caller on no namespace, so
    # a repeat runs and is decided again, where a stored answer would be served unchecked.
    replays=False,
)

assistant_feedback_list = Operation(
    name="assistant.feedback.list",
    maturity="experimental",
    input_model=AssistantFeedbackListInput,
    output_model=AssistantFeedbackListOutput,
    handler=handle_assistant_feedback_list,
    idempotent=True,
    # An admin of the answers' home namespace; each note and cited item is then decided
    # by what the caller reads.
    required_role=Role.ADMIN,
    audit=False,
    # A read under the caller's access now: the idempotency cache never keeps it.
    replays=False,
)

assistant_feedback_close = Operation(
    name="assistant.feedback.close",
    maturity="experimental",
    input_model=AssistantFeedbackCloseInput,
    output_model=AssistantFeedbackCloseOutput,
    handler=handle_assistant_feedback_close,
    # A second close answers closed: false.
    idempotent=True,
    required_role=Role.ADMIN,
    # The closed label row is the record; the audit log outlives an erasure of its labeler.
    audit=False,
    # The handler authorizes admin on the answer's home namespace, then the note's reach.
    row_scoped=True,
)

OPERATIONS: list[Operation] = [
    assistant_ask,
    assistant_feedback_submit,
    assistant_feedback_list,
    assistant_feedback_close,
]
