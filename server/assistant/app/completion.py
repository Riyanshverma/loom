"""What an answer that ended reports about itself (`AssistantCompletion`): its cost and how
sure that cost is, its time, usage, steps, tool calls, ids, whether its model turns were
sent with a reasoning effort, and the client's outcome. The stream sends it as `loom.done`;
`assistant.ask` and the whole chat response carry it as `completion`. Whether its run takes
a label is set once its record was written (`runtime._ended`)."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from server.assistant.api.models import AssistantCompletion, AssistantUsage, CostStatus
from server.assistant.domain import outcomes
from server.core import request_work

if TYPE_CHECKING:
    from server.assistant.app.agent import State
    from server.assistant.app.runtime import Answer


def cost(state: State) -> tuple[float | None, CostStatus]:
    """The answer's cost and its status: its model turns as priced, its tool calls (a
    refused one's too) as each call observed them, plus every estimate (a reservation
    booked for a send that reported no usage); `estimated` when an estimate is in it. None
    and `unknown` when the sum is not finite: an unknown cost is never 0. A route without
    a verified price never gets here: its first model turn fails the answer
    (`model_failed`). Not `state.spent`, which counts a reported send at its reservation
    when that is larger, for the ceiling."""
    total = math.fsum(
        [state.model_cost_usd, state.estimated_usd, *(c.cost_usd for c in state.calls)]
    )
    if not math.isfinite(total):
        return None, "unknown"
    return round(total, 6), ("estimated" if state.estimated_usd > 0 else "reported")


def build(answer: Answer, *, turn_key_checked: bool | None = None) -> AssistantCompletion:
    """The completion of `answer`, whose checks ran; `turn_key_checked` is its claim's
    (`turn_keys.TurnClaim.checked`), None for a request with no turn key."""
    state = answer.state
    assert state is not None, "an answer that ended ran its loop"
    cost_usd, status = cost(state)
    return AssistantCompletion(
        cost_usd=cost_usd,
        cost_status=status,
        duration_ms=request_work.ms_since(state.started),
        queue_ms=answer.queue_ms,
        usage=AssistantUsage(
            input=state.uncached_input_tokens,
            output=state.output_tokens,
            cache_read=state.cache_read_tokens,
            cache_write=state.cache_write_tokens,
            reasoning=state.reasoning,
        ),
        steps=state.turns,
        tool_calls=state.calls_used,
        run_id=answer.run_id,
        model=state.model,
        request_id=answer.request_id,
        turn_key_checked=turn_key_checked,
        effort_applied=bool(state.effort),
        outcome=outcomes.answer_outcome(
            support=answer.support,
            wrapped_up=answer.wrapped_up,
            clarification=answer.clarification is not None,
        ),
    )


__all__ = ["build", "cost"]
