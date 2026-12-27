"""`assistant.ask`: the runtime's whole answer, as an op."""

from __future__ import annotations

from server.assistant.api.models import AssistantAskInput, AssistantAskOutput
from server.assistant.app import runtime
from server.auth import reach
from server.auth.context import current_auth
from server.core import request_work
from server.core.logging_config import request_id_var


async def handle_assistant_ask(inp: AssistantAskInput) -> AssistantAskOutput:
    auth = runtime.caller(current_auth(), inp.org)
    # Each earlier message with its labels (`name`, `speaker`), which the answer fences.
    messages = [m.model_dump() for m in inp.history] + [{"role": "user", "content": inp.question}]
    # The input carries the answer's options (`AskOptions`) as its own fields. The gate
    # bound the request's reach, its audience included, auth off too: it is None only
    # outside a bound request. The gate echoes the audience on the answer.
    answer = await runtime.ask(
        auth,
        inp.org,
        inp.namespace,
        messages,
        options=inp,
        request_id=request_id_var.get() or "",
        answer_reach=reach.current(),
    )
    done = answer.completion
    assert done is not None, "an answer that returned passed its checks"
    read = answer.answer_set
    # The answer's tool calls note what they serve in requests of their own, so the
    # reply notes its whole set as the run's reads (`run_reads.record_reply`): its text
    # may hold an item of any namespace of the set.
    for namespace in read.namespaces:
        request_work.note_served(namespace)
    return AssistantAskOutput(
        mirrored=answer.mirrored,
        answer="".join(answer.text),
        run_id=answer.run_id,
        citations=answer.citations,
        support=answer.support,
        unknown_names=answer.unknown_names,
        searched=answer.searched,
        coverage=answer.coverage,
        wrapped_up=answer.wrapped_up,
        not_checked=answer.not_checked,
        history_used=answer.history_used,
        charts=answer.charts,
        charts_dropped=answer.charts_dropped,
        clarification=answer.clarification,
        # The model the answer ran on, as its completion names it, not the one the
        # settings name now.
        model=done.model,
        completion=done,
        namespaces_read=list(read.namespaces),
        namespaces_unread_count=read.unread_count,
        live=answer.live,
        screen_withheld=answer.screen_withheld,
    )
