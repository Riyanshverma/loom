"""Native answer orchestration: host context, bounded adaptive tools and model turns."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
import uuid
from collections import Counter
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal

import httpx

from server.assistant.api.models import NO_OPTIONS, AskOptions, Clarification
from server.assistant.app import catalogue, charts, clarify, prompt_cache, service
from server.assistant.app.catalogue import CatalogueRead
from server.assistant.app.search_results import documents
from server.assistant.app.tools import CallRecord, Prepared, Receipt, Tools
from server.assistant.domain import (
    budgets,
    composite_parts,
    context,
    corpus,
    corpus_context,
    corrections,
    fitting,
    instructions,
)
from server.assistant.domain.live_cites import LIVE_OP
from server.assistant.domain.receipts import QUERY_OPS, query_receipts
from server.assistant.domain.recoverable import LIVE_LEG
from server.assistant.domain.steps import Step, declaration_step, step_of
from server.assistant.domain.timings import untimed
from server.auth import reach
from server.code.app.history import holds_tracker_records
from server.core import cut_deadline, shielded
from server.core.ch import set_query_tag
from server.core.datetimes import utc_now
from server.core.errors import ANSWER_BOUNDS, AssistantUpstreamError
from server.core.read_envelope import LegCoverage
from server.live.app import engines
from server.llm import agent as models
from server.llm import endpoint_posture
from server.memory.domain import prompt_fence
from server.memory.domain.ask_record_keys import record_kind
from server.observability import cost_accumulator, genai, metrics, provider_budget
from server.settings import settings

if TYPE_CHECKING:
    from server.assistant.app.evidence import Checked

log = logging.getLogger(__name__)

# An answer id as `new_run_id` mints it.
RUN_ID = re.compile(r"assistant-[0-9a-f]{32}")
# The refusals a correction turn meets as any turn does: a bound of the answer, or a
# provider that refuses the request itself. Any other failure of its model call, such as a
# provider that fails the request or cannot be reached, or a model stream that fails once
# it began, ends the answer on its first text.
_REFUSES_CORRECTION: Final = frozenset({*ANSWER_BOUNDS, "provider_refused"})
# What a provider frame its route cannot read raises: a missing key, a value of the wrong
# type, a payload that is not JSON (`invalid_response`).
INVALID_FRAME: Final = (ValueError, KeyError, TypeError, AttributeError, IndexError)


def new_run_id() -> str:
    """A fresh answer id, `assistant-` and 32 hex digits (`RUN_ID`): its tool calls'
    `run_id`."""
    return "assistant-" + uuid.uuid4().hex


def invalid_response() -> AssistantUpstreamError:
    """The refusal of an answer whose provider sent a frame its route cannot read
    (`INVALID_FRAME`), or whose stream broke off: `model_failed`."""
    return AssistantUpstreamError(
        "the native assistant received an invalid provider response", reason="model_failed"
    )


def provider_refused(e: httpx.HTTPError) -> bool:
    """Whether the model provider's HTTP error `e` refuses the request itself (a parameter,
    a key, a model), which the same request meets again until the configuration changes: a
    4xx status but a timeout or a rate limit. Any other status, no connection or a broken
    stream is a failure the next request may not meet."""
    if not isinstance(e, httpx.HTTPStatusError):
        return False
    status = e.response.status_code
    return status < 500 and status not in (408, 429)


@dataclass
class State:
    run_id: str = field(default_factory=new_run_id)
    receipts: list[Receipt] = field(default_factory=list)
    # What the answer has done so far, as a person follows it: a step per tool call, and
    # the host's own (`runtime._stream`).
    steps: list[Step] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    # Input tokens the provider read from its prompt cache, and wrote to it (both
    # lifetimes), over the answer's model turns.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # The ceiling's figure: every tool send at the larger of its reservation and its
    # reported cost, which overstates what a reported send cost.
    spent: float = 0.0
    # What the answer cost, in parts: its reported model turns as priced, and the
    # reservations of the tool sends that reported no usage, which are estimates (a model
    # turn that reports none fails its answer). The tool calls' reported costs are on
    # their receipts.
    model_cost_usd: float = 0.0
    estimated_usd: float = 0.0
    # The reported turns' uncached input tokens, and their reasoning tokens while every
    # model turn reported a count (`reasoning_known`).
    uncached_input_tokens: int = 0
    reasoning_tokens: int = 0
    reasoning_known: bool = True
    # The reasoning effort the route sent the answer's turns with, '' when it sent none.
    effort: str = ""
    # The `perf_counter()` the answer started at, once its slot was taken.
    started: float = 0.0
    # The model the answer runs on, fixed when its loop starts: a live change of the model
    # applies from the next answer.
    model: str = ""
    turns: int = 0
    # The (org, namespace) pairs beyond the answer's own whose text its receipts hold:
    # each model turn is judged by them too (`endpoint_posture.carrying`).
    carried: set[tuple[str, str]] = field(default_factory=set)
    # The provider citation spans of the answer's text, unchecked until its checks run.
    spans: list[models.CitationSpan] = field(default_factory=list)
    # The last check of the answer's text; None until its final text is checked. Its quote
    # checks by result, summed over every check of its texts, how many correction turns it
    # ran (one at most), and why that turn ended on the first text: the reason it would
    # have refused the answer with, or `cannot_finish` (`_correction`; '' when it ran none
    # or its text was checked).
    checked: Checked | None = None
    quote_checks: Counter[str] = field(default_factory=Counter)
    corrections: int = 0
    correction_ended: str = ""
    # The answer's fence nonce: random, drawn once, so text a tool returned cannot know
    # the marker that closes the block it sits in (`prompt_fence.fence_untrusted`).
    nonce: str = field(default_factory=prompt_fence.new_nonce)
    # The loop time the answer is cut at (`runtime._stream`), declared to its tool calls.
    ends: float = math.inf
    # The catalogue the answer read before it planned, None before the read; whether its
    # namespace holds a document corpus; and the ops of its host plan, in order.
    catalogue: CatalogueRead | None = None
    corpus: bool = False
    planned: list[str] = field(default_factory=list)
    # Every tool call in the order it ran, each turn's host declarations after its op
    # calls, and the calls the tool budget counts: those sent (`Tools.calls_used`), never
    # a repeat or a call after the wrap-up.
    calls: list[CallRecord] = field(default_factory=list)
    calls_used: int = 0
    # The coverage legs the answer reports that no receipt holds, joined to its reads'
    # (`searched.coverage_union`): the live sources a `live: false` request left out, then
    # each live request refused for load, in call order (`CallRecord.leg`).
    extra_legs: list[LegCoverage] = field(default_factory=list)
    # Whether the answer was asked to finish from what it holds, and the budget that asked
    # (`budgets.WrapTrigger`, '' before); the model turns since with a call refused or a
    # host declaration the answer did not take (`_not_taken`); the longest model turn with
    # its tool round so far, in loop seconds.
    wrapped: bool = False
    wrap_up_trigger: str = ""
    refused_turns: int = 0
    longest_step_s: float = 0.0
    # What the answer did with the caller's earlier messages to fit its history budget;
    # None before it fitted them.
    history_used: fitting.HistoryUsed | None = None
    # The charts it declared over its query results and the receipts they may name; None
    # when it is offered no chart tool.
    charting: charts.Charting | None = None
    # What it asks in place of answering (`clarify`); None for an answer.
    clarification: Clarification | None = None

    @property
    def reasoning(self) -> int | None:
        """The reasoning tokens of the answer's model turns, None unless every turn was sent
        and reported a count: unknown, never 0."""
        return self.reasoning_tokens if self.reasoning_known and self.turns else None


@dataclass(frozen=True)
class _Voided:
    """An answer's first final text while its correction turn runs, with its check and how
    long its turn took: what the answer ends with when the correction cannot finish."""

    text: str
    checked: Checked
    took: float


@dataclass
class _Final:
    """The final text a run of model turns ended with, and the loop time its turn started."""

    text: str = ""
    started: float = 0.0


class _CannotFinish(Exception):
    """A correction turn that cannot finish: the answer ends with its first text."""


@dataclass(frozen=True)
class _Turns:
    """What each model turn of one answer is sent with, fixed before its first: the
    answer's tools and route, the descriptors of the tools it offers and their names, the
    host plan's call ids, the effort and thinking each turn asks for, whether the route may
    clear old tool results, whether it sends search results, and the digest of the cached
    prefix with the marker a route puts on it (None with caching off)."""

    tools: Tools
    definition: service.Definition
    descriptors: list[dict[str, Any]]
    offered: set[str]
    call_ids: set[str]
    effort: str
    thinking: str
    clearing: bool
    sends_search_results: bool
    digest: str
    marker: dict[str, str] | None


def _event(obj: str, state: State, **fields: Any) -> dict[str, Any]:
    return {"object": obj, "id": state.run_id, "choices": [], **fields}


def _end(state: State, definition: service.Definition) -> Iterator[dict[str, Any]]:
    """The answer's last chunks: the finish reason, then the usage of every turn."""
    yield _event(
        "chat.completion.chunk",
        state,
        model=definition.model,
        choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
    )
    yield _event(
        "chat.completion.chunk",
        state,
        usage={
            "prompt_tokens": state.input_tokens,
            "completion_tokens": state.output_tokens,
            "total_tokens": state.input_tokens + state.output_tokens,
        },
    )


def _restored(
    state: State, voided: _Voided, definition: service.Definition, ended: str
) -> Iterator[dict[str, Any]]:
    """The text of an answer whose correction turn cannot finish, for the reason `ended`
    (`State.correction_ended`): `loom.text_retry` again, which voids whatever the
    correction turn streamed, then the first text, which keeps its check."""
    state.checked, state.correction_ended = voided.checked, ended
    log.info(
        "assistant correction turn ended on the first text: run=%s reason=%s",
        state.run_id,
        ended,
    )
    yield _event("loom.text_retry", state)
    yield _content(state, definition, voided.text)


def _content(state: State, definition: service.Definition, text: str) -> dict[str, Any]:
    """A chunk of answer text the host writes, not the model: a first text sent again, or
    a clarification's (`clarify.text_of`)."""
    return _event(
        "chat.completion.chunk",
        state,
        model=definition.model,
        choices=[{"index": 0, "delta": {"content": text}}],
    )


# What a route with search results sends in place of a tool message's `content`, which
# holds the same text.
_RESULT_KEYS = frozenset({"search_results", "details"})
# The ops whose calls an answer sends one at a time, beside its other calls: each refuses
# a call past its org's few slots on the replica rather than queue it, with a rate refusal
# that ends the answer (`insights.query`, `ch_analysis_max_concurrent_per_org`).
_ONE_AT_A_TIME: Final = frozenset({"insights.query"})


def _size(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """The request's size in UTF-8 bytes, a tool message measured by its `content`."""
    sized = [
        {k: v for k, v in m.items() if k not in _RESULT_KEYS} if _RESULT_KEYS & m.keys() else m
        for m in messages
    ]
    return len(json.dumps([sized, tools], ensure_ascii=False).encode())


def _reservation(size: int, definition: service.Definition) -> float:
    """What a model turn of `size` request bytes is reserved at: UTF-8 bytes bound its
    token count, at the highest cache-write multiplier, plus a whole output."""
    return cost_accumulator.turn_cost_usd(
        definition.price_model,
        input_tokens=0,
        output_tokens=settings.assistant_max_output_tokens,
        cache_creation_1h_tokens=size,
    )


def _reserve(state: State, size: int, definition: service.Definition) -> float:
    if size > settings.assistant_max_context_bytes:
        raise AssistantUpstreamError(
            "the answer exceeded its context bound", reason="context_bound"
        )
    output = settings.assistant_max_output_tokens
    if state.input_tokens + state.output_tokens + size + output > settings.assistant_max_tokens:
        raise AssistantUpstreamError("the answer exceeded its token budget", reason="token_budget")
    if not definition.has_verified_price():
        raise AssistantUpstreamError(
            "the assistant model has no configured price", reason="model_failed"
        )
    reservation = _reservation(size, definition)
    if state.spent + reservation > settings.assistant_answer_ceiling_usd:
        raise AssistantUpstreamError(
            "the answer exhausted its model cost budget", reason="cost_ceiling"
        )
    return reservation


def _room(
    state: State,
    messages: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    definition: service.Definition,
    *,
    took: float,
) -> bool:
    """Whether the answer has room for one more model turn: a turn is left under
    `assistant_max_steps`, its request passes `_reserve`'s token, context and cost bounds,
    and a turn that takes `took` seconds ends before the answer's cut (`State.ends`)."""
    if state.turns >= settings.assistant_max_steps:
        return False
    if asyncio.get_running_loop().time() + took >= state.ends:
        return False
    try:
        _reserve(state, _size(messages, descriptors), definition)
    except AssistantUpstreamError:
        return False
    return True


def _projection(
    state: State, size: int, definition: service.Definition, now: float
) -> budgets.Projection:
    """Each hard budget of `state` before a model turn of `size` request bytes at loop
    time `now`, priced as `_reserve` prices it. The time budget runs on the loop clock the
    answer's deadline is cut at, and its next step is the longest so far."""
    ttl = float(settings.assistant_answer_ttl_s)
    tokens = state.input_tokens + state.output_tokens
    priced = definition.has_verified_price()
    return budgets.Projection(
        steps=budgets.Budget(state.turns, 1, settings.assistant_max_steps),
        tool_calls=budgets.Budget(state.calls_used, 1, settings.assistant_max_tool_calls),
        tokens=budgets.Budget(
            tokens, size + settings.assistant_max_output_tokens, settings.assistant_max_tokens
        ),
        context=budgets.Budget(0, size, settings.assistant_max_context_bytes),
        cost=budgets.Budget(
            state.spent,
            _reservation(size, definition) if priced else 0.0,
            settings.assistant_answer_ceiling_usd,
        ),
        time=budgets.time_spent(state.ends, now, ttl, state.longest_step_s),
    )


def _wrap_up(
    state: State, messages: list[dict[str, Any]], trigger: budgets.WrapTrigger
) -> dict[str, Any]:
    """Ask the model to finish from what it holds, once: a user message, which the routes
    send in the turn holding the tool results."""
    messages.append({"role": "user", "content": budgets.WRAP_UP_MESSAGE})
    state.wrapped, state.wrap_up_trigger = True, trigger
    metrics.record_assistant_wrap_up(trigger)
    log.info("assistant answer wrapping up run=%s trigger=%s", state.run_id, trigger)
    return _event("loom.wrap_up", state, trigger=trigger)


def _account(
    state: State,
    turn: models.Turn,
    model: str,
    reserve: float,
    generation: genai.ProviderCall,
) -> None:
    if not turn.sent:
        state.reasoning_known = False
        generation.record_not_sent(model)
        return
    usage = turn.reported_usage()
    if usage is None:
        # A failed in-flight request has unknown spend. Its failed answer row holds
        # the reservation estimate, never invented token counts or a free call.
        state.reasoning_known = False
        state.spent += reserve
        cost_accumulator.report_charge(model, reserve, estimated=True)
        generation.record_accounting(
            usage_status="unknown", price_model=model, estimated_cost=reserve
        )
        return
    generation.record_accounting(
        usage_status="reported", price_model=model, reasoning_tokens=usage.reasoning
    )
    state.input_tokens += usage.total_input
    state.output_tokens += usage.output
    state.cache_read_tokens += usage.cache_read
    state.cache_write_tokens += usage.cache_write_5m + usage.cache_write_1h
    state.uncached_input_tokens += usage.input
    if usage.reasoning is None:
        state.reasoning_known = False
    else:
        state.reasoning_tokens += usage.reasoning
    cost = cost_accumulator.turn_cost_usd(
        model,
        input_tokens=usage.input,
        output_tokens=usage.output,
        cache_read_tokens=usage.cache_read,
        cache_creation_5m_tokens=usage.cache_write_5m,
        cache_creation_1h_tokens=usage.cache_write_1h,
    )
    state.spent += cost
    state.model_cost_usd += cost
    cost_accumulator.report_llm(
        model,
        usage.input,
        usage.output,
        cache_read=usage.cache_read,
        cache_write_5m=usage.cache_write_5m,
        cache_write_1h=usage.cache_write_1h,
    )
    # Priced under the name the ledger row is booked under (`model`), not the served
    # model the span names, so the two agree.
    generation.record_usage(
        usage.total_input,
        usage.output,
        priced=cost_accumulator.is_priced_for(model, embedding=False),
        cached_input_tokens=usage.cache_read,
        cache_write_5m_tokens=usage.cache_write_5m,
        cache_write_1h_tokens=usage.cache_write_1h,
        price_model=model,
    )


async def _model(
    state: State,
    messages: list[dict[str, Any]],
    descriptors: list[dict[str, Any]],
    turn: models.Turn,
    definition: service.Definition,
    *,
    size: int,
) -> AsyncGenerator[dict[str, Any]]:
    """One model turn of `messages` and `descriptors`, a request of `size` bytes
    (`_size`), reserved and checked against the hard budgets before it is sent and after
    it ends."""
    reserve = _reserve(state, size, definition)
    state.turns += 1
    started = time.monotonic()
    with contextlib.ExitStack() as stack:
        # Bind attributes while opening the span so a mirrored stream can close from another task.
        with genai.generation_attrs(
            assistant_run_id=state.run_id,
            assistant_turn=str(state.turns),
            assistant_price_model=definition.price_model,
        ):
            gen = stack.enter_context(
                genai.provider_call(
                    provider=definition.provider, model=definition.model, attach=False
                )
            )
        stream = models.model_for(definition.provider, definition.model).stream(
            messages, descriptors, settings.assistant_max_output_tokens, turn
        )
        try:
            async with contextlib.aclosing(stream):
                while (text := await _next_text(stream, state.carried)) is not None:
                    yield {
                        "object": "chat.completion.chunk",
                        "id": state.run_id,
                        "model": definition.model,
                        "choices": [{"index": 0, "delta": {"content": text}}],
                    }
            turn.check()
            state.spans.extend(turn.citations)
        finally:
            if turn.sent:
                gen.sent(start_ns=turn.sent_ns)
                # Whatever the turn's outcome: a failed answer's row names the effort its
                # request carried.
                state.effort = turn.effort_sent or state.effort
            _account(state, turn, definition.price_model, reserve, gen)
    if state.spent > settings.assistant_answer_ceiling_usd:
        raise AssistantUpstreamError("the model exceeded its reserved cost", reason="cost_ceiling")
    if state.input_tokens + state.output_tokens > settings.assistant_max_tokens:
        raise AssistantUpstreamError("the model exceeded its token budget", reason="token_budget")
    if turn.usage is not None and turn.usage.output > settings.assistant_max_output_tokens:
        raise AssistantUpstreamError(
            "the model exceeded its output token cap", reason="output_token_cap"
        )
    yield _event(
        "loom.model",
        state,
        turn=state.turns,
        attempts=1,
        duration_ms=int((time.monotonic() - started) * 1000),
        usage_status="reported",
        reasoning_tokens=turn.usage.reasoning if turn.usage else None,
    )


async def _next_text(stream: AsyncIterator[str], carried: set[tuple[str, str]]) -> str | None:
    """The stream's next text, None at its end. The turn's request is sent inside, judged
    by the namespaces its receipts' text was read from; the block never spans a yield, so
    a stream another task closes leaves nothing set. A frame the provider's route cannot
    read is an invalid provider response (`invalid_response`), which a correction turn
    meets as any failure of its model stream (`_correction`)."""
    with endpoint_posture.carrying(carried):
        try:
            return await anext(stream, None)
        except INVALID_FRAME as e:
            raise invalid_response() from e


def _append(
    messages: list[dict[str, Any]],
    calls: list[models.ToolCall],
    records: list[CallRecord],
    *,
    nonce: str,
    vertex_parts: list[dict[str, Any]] | None = None,
    provider_blocks: list[dict[str, Any]] | None = None,
    sends_search_results: bool = False,
) -> None:
    """The model's tool calls and their results, each without the time its read took
    (`timings.untimed`) and with the text of each item copied from outside Loom or read
    live fenced with the answer's `nonce` (`prompt_fence.fence_untrusted`). A turn's
    provider parts (`vertex_parts`) and blocks (`provider_blocks`, its reasoning and the
    place of each call in it) ride on its message, for its route to send back.
    On a route that sends search results, a document read's message also carries the
    documents it read as `search_results`, the provider's own document blocks, and the
    rest of its result as `details`, both built from the fenced result; its `content`
    stays whole, for the context bound."""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [call.wire() for call in calls],
    }
    if vertex_parts is not None:
        message["vertex_parts"] = vertex_parts
    if provider_blocks is not None:
        message["provider_blocks"] = provider_blocks
    messages.append(message)
    for call, record in zip(calls, records, strict=True):
        fenced, _ = prompt_fence.fence_untrusted(untimed(record.result), nonce)
        tool_message: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": call.id,
            "content": json.dumps(fenced, ensure_ascii=False),
        }
        if sends_search_results:
            sent, details = documents(record.op, fenced)
            if sent:
                tool_message |= {"search_results": sent, "details": details}
        messages.append(tool_message)


async def _send_checked(
    tools: Tools, state: State, checked: Sequence[Prepared | CallRecord]
) -> list[CallRecord]:
    """The calls of one turn, each already through the tools' checks in call order
    (`Tools.prepare`): those that passed sent together (`_dispatch_all`), then every
    record kept in call order, whatever order the calls ended in, with a step for each
    call that was sent or refused as the model can correct, and the other namespaces whose
    text an answered call's result holds. A call the checks refused as the model can
    correct is counted in `loom.assistant.recoverable` here, as the dispatch counts one
    the op refused: its record is kept and shown to the model. When the batch ends the
    answer, the calls that ended first are kept all the same, so a failed answer's row
    names what they read; the call that failed and those cancelled are not."""
    state.calls_used = tools.calls_used
    for refused in checked:
        if isinstance(refused, CallRecord) and refused.outcome == "recoverable":
            metrics.record_assistant_recoverable(refused.code)
    prepared = [c for c in checked if isinstance(c, Prepared)]
    try:
        if prepared:
            await _dispatch_all(tools, state, prepared)
    finally:
        records = [
            c if isinstance(c, CallRecord) else c.record
            for c in checked
            if isinstance(c, CallRecord) or c.ended
        ]
        tools.commit(records)
        for record in records:
            _keep(tools, state, record)
    return records


def _keep(tools: Tools, state: State, record: CallRecord) -> None:
    if record.leg is not None:
        state.extra_legs.append(record.leg)
    if record.outcome in ("ok", "recoverable"):
        ok = record.outcome == "ok"
        state.steps.append(
            step_of(
                record.op,
                record.arguments,
                record.result if ok else None,
                ok=ok,
                origin=record.origin,
                duration_ms=record.duration_ms,
            )
        )
    if (receipt := record.receipt) is not None:
        if receipt.op.startswith("code."):
            state.carried.add(tools.code_scope())
        # What the result holds of other namespaces' stored text, noted where the call put
        # it in its answer or handed it to a model: records of a kind the call noted no
        # namespace for are of no single namespace, whatever else it noted.
        state.carried |= receipt.quoted
        if _records_held(receipt) - receipt.quoted_records:
            state.carried.add((tools.org, endpoint_posture.UNNAMED))


async def _dispatch_all(tools: Tools, state: State, prepared: Sequence[Prepared]) -> None:
    """Send `prepared`, each filling its record, at most `assistant_parallel_tool_calls`
    at a time and the calls of an op of `_ONE_AT_A_TIME` one at a time. Host context and
    model tools pass the same operation transport and spend checks: the spend gate once,
    before anything is sent, so a refused batch spends nothing, then one share of the
    answer's cost allowance for the whole batch. Each send reserves its cost from it with
    no wait between the check and the debit, so calls running together cannot overspend
    it; a send past it ends the answer, and the other calls are cancelled. The answer's
    admission bit and token are fixed before this work."""
    from server.assistant.app.runtime import _afford

    await _afford(tools.org, tools.namespace)
    limit = settings.assistant_parallel_tool_calls
    started = time.monotonic()
    with (
        provider_budget.limited(settings.assistant_answer_ceiling_usd - state.spent) as budget,
        # the answer's cut, which does not move: a search's wait for the local reranker's
        # slot ends before it, and no wait is taken for an inference that would end past it
        cut_deadline.cut_at(state.ends),
    ):
        try:
            await _bounded(tools, prepared, limit)
        finally:
            state.spent += budget.cost_usd
            state.estimated_usd += budget.estimated_usd
            log.info(
                "assistant tool calls sent run=%s calls=%d limit=%d duration_ms=%d",
                state.run_id,
                len(prepared),
                limit,
                int((time.monotonic() - started) * 1000),
            )


def _lane(prepared: Prepared) -> str:
    """The op whose other calls `prepared` waits for (`_ONE_AT_A_TIME`), '' for none."""
    op = prepared.record.op
    return op if op in _ONE_AT_A_TIME else ""


async def _bounded(tools: Tools, prepared: Sequence[Prepared], limit: int) -> None:
    """Send each of `prepared` (`Tools.dispatch`), at most `limit` at a time and one at a
    time among the calls of one `_lane` that is not ''. Once one fails, the first failure
    in call order among those that ended is raised, after every other send is cancelled
    and joined. Each send starts inside its own task, so one cancelled before it starts
    leaves no coroutine unawaited. Not `background.bounded_gather`, which makes every
    coroutine up front and joins unshielded: a repeated cancel of the answer would end the
    join before its sends' costs are counted."""
    gate = asyncio.Semaphore(limit)
    lanes = {name: asyncio.Lock() for name in map(_lane, prepared) if name}

    async def gated(p: Prepared) -> None:
        # Waits for its lane's lock before a slot, so a send waiting for the lock holds none.
        async with lanes.get(_lane(p), contextlib.nullcontext()), gate:
            await tools.dispatch(p)

    tasks = [asyncio.create_task(gated(p)) for p in prepared]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in tasks:
            # a send cancelled from within raises its CancelledError here, as a failure
            if task.done() and (error := task.exception()):
                raise error
    finally:

        async def joined() -> None:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        await shielded.to_its_end(joined(), name="assistant.tools.join")


def _records_held(receipt: Receipt) -> set[endpoint_posture.RecordKind | Literal["unknown"]]:
    """The kinds of record another namespace stores that a result holds beside the
    answer's own rows (`endpoint_posture.RecordKind`): `tracker` for a code search's
    history items with the tracker's, and for a search's tracker section, which reads
    trackers whatever namespace the search addresses; for a memory.ask answered from a
    record, the kind each of its keys names (`ask_record_keys.record_kind`), and
    `unknown`, which no call notes, for a key of no known form or an answer with no key."""
    if receipt.op == "code.search":
        # the predicate the search handler notes the tracker by
        return {"tracker"} if holds_tracker_records(receipt.result.get("history")) else set()
    if receipt.op == "search.query":
        # present only when the leg served records; a first page notes the trackers it
        # read (`tracker_leg._noted`), a later page none
        return {"tracker"} if receipt.result.get("tracker") else set()
    if receipt.op != "memory.ask" or receipt.result.get("source") != "record":
        return set()
    keys = receipt.result.get("memory_keys") or []
    return {record_kind(str(key)) or "unknown" for key in keys} or {"unknown"}


# The arguments that would name what a call reaches. No offered tool takes one and no
# host plan sends one, so a model turn that sends one copied it from a tool result: it is
# refused, so text a tool returned cannot point a call at another operation or address.
_ADDRESS_ARGS: Final = frozenset({"operation", "spec", "endpoint", "url"})


def _check_tool_cost(state: State) -> None:
    """Refuse a turn's tool calls once the answer spent its cost ceiling (`cost_ceiling`)."""
    if state.spent >= settings.assistant_answer_ceiling_usd:
        raise AssistantUpstreamError(
            "the answer exhausted its tool cost budget", reason="cost_ceiling"
        )


async def _host_context(
    tools: Tools,
    state: State,
    plan: context.Plan,
    messages: list[dict[str, Any]],
    sends_search_results: bool,
) -> AsyncGenerator[dict[str, Any]]:
    """The host plan's calls, sent together as a model turn's are (`_send_checked`), then
    each result appended to `messages` and announced as `loom.context`, in plan order. A
    recoverable refusal of a planned call is shown to the model like any result."""
    if not plan:
        return
    _check_tool_cost(state)
    calls = [
        models.ToolCall(f"host-context-{index}", tools.name_of(op), json.dumps(args))
        for index, (op, args) in enumerate(plan)
    ]
    checked = [
        tools.prepare(call.id, call.name, args, origin="host_context", wrapped=False)
        for call, (_, args) in zip(calls, plan, strict=True)
    ]
    records = await _send_checked(tools, state, checked)
    for call, record in zip(calls, records, strict=True):
        _show(tools, state, record)
        _append(
            messages, [call], [record], nonce=state.nonce, sends_search_results=sends_search_results
        )
        yield _event(
            "loom.context",
            state,
            operation=record.op,
            origin=record.origin,
            duration_ms=record.duration_ms,
            outcome=record.outcome,
        )


async def _tool_turn(
    tools: Tools,
    state: State,
    turn: models.Turn,
    messages: list[dict[str, Any]],
    offered: set[str],
    call_ids: set[str],
    share: float,
    sends_search_results: bool,
) -> AsyncGenerator[dict[str, Any]]:
    """The calls of one model turn: its op calls checked in call order and those that pass
    sent together (`_send_checked`), then its host declarations run in call order: a
    chart's (`_declare`), so one may name the result of a query sent beside it, and a
    refused clarification's (`_clarify_refused`). Each call is then announced as
    `loom.tool` in the order it ran, the declarations after the op calls as
    `State.calls` keeps them, and their results appended to `messages` in call order. The
    first op call that would take the tool calls past `share` of their budget, a live
    request by each of its calls (`Tools.counts`), is refused with the rest of the turn's
    op calls, and the wrap-up follows the results; a declaration spends nothing and is
    never refused for it. Once the answer was wrapping up, a turn with an op call refused
    for it, or with a host declaration the answer did not take, counts toward switching
    its tools off."""
    wrapped_before = state.wrapped
    _check_tool_cost(state)
    checked: list[Prepared | CallRecord] = []
    declared: list[tuple[str, str, dict[str, Any]]] = []
    pending: budgets.WrapTrigger | None = None
    for call in turn.calls:
        args = _arguments(call, offered, call_ids)
        if call.name in (charts.CHART_TOOL, clarify.CLARIFY_TOOL):
            declared.append((call.id, call.name, args))
            continue
        # A live request counts each of its calls, so one request cannot take the tool
        # calls past the share unasked.
        counted = tools.counts(call.name, args)
        more = budgets.Budget(tools.calls_used, counted, settings.assistant_max_tool_calls)
        if not (state.wrapped or pending) and more.crosses(share):
            pending = "tool_calls"
        wrapped = state.wrapped or pending is not None
        checked.append(
            tools.prepare(call.id, call.name, args, origin="model_tool", wrapped=wrapped)
        )
    records = await _send_checked(tools, state, checked)
    for record in records:
        _show(tools, state, record)
    records += [
        _declare(tools, state, call_id, args)
        if name == charts.CHART_TOOL
        else _clarify_refused(tools, state, call_id, args)
        for call_id, name, args in declared
    ]
    for event in _results(state, turn, messages, records, sends_search_results):
        yield event
    if wrapped_before and any(r.outcome == "wrapped_up" or _not_taken(r) for r in records):
        state.refused_turns += 1
    if pending:
        yield _wrap_up(state, messages, pending)


def _results(
    state: State,
    turn: models.Turn,
    messages: list[dict[str, Any]],
    records: list[CallRecord],
    sends_search_results: bool,
) -> list[dict[str, Any]]:
    """A model turn's calls and their `records` appended to `messages` (`_append`) in call
    order, and the `loom.tool` event of each record in the order it ran."""
    by_call = {r.call_id: r for r in records}
    _append(
        messages,
        turn.calls,
        [by_call[call.id] for call in turn.calls],
        nonce=state.nonce,
        vertex_parts=turn.vertex_parts,
        provider_blocks=turn.provider_blocks,
        sends_search_results=sends_search_results,
    )
    return [
        _event(
            "loom.tool",
            state,
            operation=record.op,
            origin=record.origin,
            duration_ms=record.duration_ms,
            outcome=record.outcome,
        )
        for record in records
    ]


def _retry(state: State, tools: Tools, text: str, checked: Checked) -> list[dict[str, Any]]:
    """The messages a correction turn adds for a final `text` whose check failed: the text
    back, and one message naming each failure, which invites a read when the answer is not
    wrapping up and a tool call, a turn to read and one to write are left."""
    reads = (
        not state.wrapped
        and state.turns + 2 <= settings.assistant_max_steps
        and tools.calls_used < settings.assistant_max_tool_calls
    )
    message = corrections.message(checked.failures, checked.unknown_names, reads=reads)
    return [{"role": "assistant", "content": text}, {"role": "user", "content": message}]


def _void(state: State, checked: Checked) -> dict[str, Any]:
    """The `loom.text_retry` event that voids the answer's text for its correction turn,
    which the answer counts. The voided text's provider spans cite nothing the answer
    keeps, and the log line holds the failure names and a count of unknown names, no
    citation or name text."""
    state.corrections += 1
    state.spans.clear()
    log.info(
        "assistant correction turn: run=%s failures=%s unknown_names=%d",
        state.run_id,
        ",".join(sorted({failure for _, failure in checked.failures})),
        len(checked.unknown_names),
    )
    return _event("loom.text_retry", state)


def _correction_calls(
    tools: Tools, state: State, turn: models.Turn, offered: set[str], call_ids: set[str]
) -> list[Prepared] | None:
    """A correction turn's calls through the tools' checks in call order (`Tools.prepare`),
    every one of them to be sent; None when one would not be: a host declaration, since
    the turn reads to fix a citation and draws or asks nothing, a call past the tool-call
    budget, a repeat of a request the answer sent, a call once the answer is wrapping up,
    or a live request refused before it is sent. All are checked before any is sent, and a
    call the answer refuses raises, as in any turn."""
    _check_tool_cost(state)
    prepared: list[Prepared] = []
    for call in turn.calls:
        args = _arguments(call, offered, call_ids)
        if call.name in (charts.CHART_TOOL, clarify.CLARIFY_TOOL):
            return None
        if tools.calls_used + tools.counts(call.name, args) > settings.assistant_max_tool_calls:
            return None
        checked = tools.prepare(
            call.id, call.name, args, origin="model_tool", wrapped=state.wrapped
        )
        if not isinstance(checked, Prepared):
            return None
        prepared.append(checked)
    return prepared


def _not_taken(record: CallRecord) -> bool:
    """Whether `record` is a host declaration the answer did not take: a chart declaration
    that drew no chart (refused, or a repeat), or any clarification, since a valid one ends
    the answer before its turn's calls run."""
    if record.op == clarify.CLARIFY_TOOL:
        return True
    return record.op == charts.CHART_TOOL and "chart" not in record.result


def _show(tools: Tools, state: State, record: CallRecord) -> None:
    """With charts offered, take a query result's receipts onto the answer's charting
    (`receipts.query_receipts`), which frees the declarations refused so far to be
    checked again (`Tools.recheck`), and show a `knowledge.query` result with the digest a
    chart names it by (`charts.annotate`): `record.result` is what the model reads, and
    what a repeat of the call carries. The receipt keeps the result as it came, which the
    citation checks and the ledger read."""
    receipt = record.receipt
    if state.charting is None or receipt is None or receipt.op not in QUERY_OPS:
        return
    found = query_receipts(receipt.op, receipt.arguments, receipt.result)
    if found:
        state.charting.add(found)
        tools.recheck()
    record.result = charts.annotate(receipt.op, record.result, found)


def _declare(tools: Tools, state: State, call_id: str, args: dict[str, Any]) -> CallRecord:
    """A chart declaration: checked as a tool call is (`Tools.prepare`), run by the host
    over the answer's charting (`charts.declare`) unless it repeats an earlier one, then
    kept with its step, whose words are fixed, never the declared title. A refused one
    holds its repeat key only until the answer holds a new query result
    (`Tools.hold_refusal`): sent again before, it repeats its refusal, uncounted; after,
    it is checked against what the answer then holds. It reads nothing, so it leaves no
    receipt: no support, citation or coverage counts it."""
    assert state.charting is not None, "a declaration is offered only with charts on"
    checked = tools.prepare(call_id, charts.CHART_TOOL, args, origin="model_tool", wrapped=False)
    state.calls_used = tools.calls_used
    if isinstance(checked, Prepared):
        record, started = checked.record, time.monotonic()
        record.result = charts.declare(args, state.charting)
        record.duration_ms = int((time.monotonic() - started) * 1000)
        ok = "error" not in record.result
        if not ok:
            tools.hold_refusal(checked)
        state.steps.append(
            declaration_step(charts.CHART_TOOL, ok=ok, duration_ms=record.duration_ms)
        )
    else:
        record = checked
    tools.commit([record])
    return record


def _clarify_refused(tools: Tools, state: State, call_id: str, args: dict[str, Any]) -> CallRecord:
    """A `loom_clarify` call that declares no valid clarification (the turn's first valid
    one ends the answer before any of its calls runs): checked as a declaration is
    (`Tools.prepare`), then answered with the refusal the model can correct
    (`clarify.declare`) and counted as one recoverable call. It adds no step: a
    clarification has none."""
    checked = tools.prepare(call_id, clarify.CLARIFY_TOOL, args, origin="model_tool", wrapped=False)
    state.calls_used = tools.calls_used
    if isinstance(checked, Prepared):
        record = checked.record
        refusal = clarify.declare(args)
        assert not isinstance(refusal, Clarification), "a valid declaration ends the answer"
        record.outcome, record.result, record.code = "recoverable", refusal, clarify.REFUSED_CODE
        metrics.record_assistant_recoverable(record.code)
    else:
        record = checked
    tools.commit([record])
    return record


def _descriptors(
    tools: Tools, roster: frozenset[str], options: AskOptions
) -> tuple[list[dict[str, Any]], charts.Charting | None]:
    """The tools an answer offers and its charting. The tools are its roster's,
    `live.query` among them when its set lists live operations (`_mode`); then, with a
    query op among them and its `charts` option on, `loom_chart`; then, with its
    `clarify` option on, `loom_clarify` last, so the op tools keep their order and each
    host declaration its place. The charting holds the chart limits read once for the
    answer; None when it offers no `loom_chart`."""
    descriptors = tools.descriptors(roster)
    limits = charts.ChartLimits.current()
    ops = {tools.operations[d["function"]["name"]].name for d in descriptors}
    charting = None
    if charts.offered(options.charts, limits, ops):
        descriptors, charting = [*descriptors, charts.chart_descriptor()], charts.Charting(limits)
    if options.clarify:
        descriptors = [*descriptors, clarify.descriptor()]
    return descriptors, charting


def _arguments(call: models.ToolCall, offered: set[str], seen: set[str]) -> dict[str, Any]:
    """The arguments of a model's tool call: refused for a tool outside the answer's
    offered set, fixed before any tool result existed, a reused call id, arguments that
    are no object, and an address argument (`_ADDRESS_ARGS`). A call outside the plan, a
    tool or an address, is what text a tool returned may have chosen: it ends the answer
    with `tool_outside_plan`, and nothing is sent for it, as `Tools.prepare` ends one naming
    an org or namespace other than the answer's own."""
    if call.name not in offered:
        raise AssistantUpstreamError(
            "the model requested a tool outside its context", reason="tool_outside_plan"
        )
    if call.id in seen:
        raise AssistantUpstreamError("the model reused a tool call id", reason="model_failed")
    try:
        arguments = json.loads(call.arguments)
        if not isinstance(arguments, dict):
            raise ValueError("not an object")
    except ValueError as e:
        raise AssistantUpstreamError(
            "the model returned malformed tool arguments", reason="model_failed"
        ) from e
    if _ADDRESS_ARGS.intersection(arguments):
        raise AssistantUpstreamError(
            "the model sent an address argument no offered tool takes", reason="tool_outside_plan"
        )
    seen.add(call.id)
    return arguments


def _history_item(message: Mapping[str, Any]) -> fitting.HistoryItem:
    """An earlier message, as `AssistantMessage` dumps it, as a `fitting.HistoryItem`."""
    return fitting.HistoryItem(
        message["role"], message["content"], message["name"], message["speaker"]
    )


def _messages(
    system: str,
    history: Sequence[fitting.HistoryItem | fitting.Omission],
    question: str,
    asker: str,
    options: AskOptions,
    now: datetime,
) -> list[dict[str, Any]]:
    """The answer's opening messages: its system block (with the tools, the prefix the
    provider caches), then one user message: the fitted `history`, the asker line, the
    question, any length hint, the quote rule of `require_quotes` and the current time
    (`now`), so none of them moves the cached prefix. The fitted history is fenced text
    that opens the question's message, not role turns, so the caller's assistant messages
    are data the model reads; one user message, because some chat templates refuse two in
    a row."""
    content = f"Caller context: {asker}\n\n{question}"
    if options.answer_chars is not None:
        # Clamped to the output bound, so a large hint never steers the answer past it.
        hint = min(options.answer_chars, settings.assistant_max_output_chars)
        content += f"\n\nWrite about {hint} characters."
    if options.require_quotes:
        content += f"\n\n{instructions.QUOTES_REQUIRED}"
    content += f"\n\n{corpus_context.time_line(now)}"
    if history:
        # Keyed by the question and the messages, so every turn of the answer sends the
        # same bytes, and a message's author, who lacks the server's secret, cannot know
        # the marker that closes its fence.
        said = (e.content for e in history if isinstance(e, fitting.HistoryItem))
        nonce = prompt_fence.new_nonce(question, *said)
        content = f"{fitting.render(history, nonce)}\n\n{content}"
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


async def _mode(
    tools: Tools,
    history: list[dict[str, Any]],
    state: State,
    *,
    reader_digest: str,
    mirrored: bool,
    live: bool,
) -> tuple[context.Plan, frozenset[str], str]:
    """The answer's host plan, the ops it is offered and its system block, as the
    catalogue of its set decides: in corpus mode the plan of the newest question alone
    (`corpus.plan`), then the corpus roster and system block (`_corpus_system`);
    otherwise `context`'s plan from the asker's questions, its roster, and the
    instructions for the tools of it the answer offers (`instructions.for_tools`) alone,
    followed by a line saying the catalogue could not be read when it could not. With
    `live`, the live operations its registration cards list (`context.live_offer`) and
    the approved composite reads it holds (`composite_parts.offered`) add `live.query` to
    the roster and their block to the system block (`context.live_block`), and each call
    of an operation carries its title; a call may be ad hoc SQL where a live source of
    the set runs it (`Tools.live_sql`), and `live.query`'s description says how to call
    and cite a composite read when one is offered (`Tools.live_composites`). The catalogue
    is read over every namespace of the set, home first, as `reader_digest` names the
    reader, under a token that reads mirrored documents when `mirrored`
    (`catalogue.read`). Records the catalogue, the mode and the plan's ops on `state`."""
    state.catalogue = await catalogue.read(
        tools, tools.members, reader_digest=reader_digest, mirrored=mirrored
    )
    state.corpus = catalogue.corpus_of(state.catalogue)
    # The asker's questions, the question last: a person's or a bot's message (an alert,
    # a pasted log) is history the model reads, never words the plan searches with.
    questions = [m["content"] for m in history[:-1] if m["speaker"] == "asker"]
    questions.append(history[-1]["content"])
    if state.corpus:
        plan = corpus.plan(questions[-1])
        roster, system = await _corpus_system(tools, state.catalogue)
    else:
        plan, roster = context.initial(questions), context.ROSTER
        instructed = instructions.for_tools(_named(tools, roster))
        unread = state.catalogue.failed
        system = f"{instructed}\n\n{corpus_context.CATALOGUE_UNREAD}" if unread else instructed
    # The operations and composites are the set's, never the question's, as the roster
    # is: the cards the answer's token reads, kept as the catalogue is, so the prefix
    # stays the same.
    cards = state.catalogue.cards
    offer = context.live_offer(cards, tools.members) if live else {}
    composites = composite_parts.offered(cards) if live else []
    if offer or composites:
        tools.live_titles = {a: t for a, op in offer.items() if (t := context.live_title(op))}
        ad_hoc = context.ad_hoc_engines(cards, tools.members)
        tools.live_sql = any(map(engines.runs_sql, ad_hoc))
        tools.live_composites = bool(composites)
        roster |= {LIVE_OP}
        block = context.live_block(
            offer,
            context_bytes=settings.assistant_max_context_bytes,
            nonce_of=prompt_fence.new_nonce,
            composites=composites,
        )
        system = f"{system}\n\n{block}"
    # An op the answer's token is not offered, one its audience's gate refuses, is not
    # planned either.
    plan = [(op, args) for op, args in plan if tools.name_of(op) in tools.operations]
    state.planned = [op for op, _ in plan]
    return plan, roster, system


def _named(tools: Tools, roster: frozenset[str]) -> dict[str, str]:
    """The tool name of each op of `roster` the answer offers, by op name: those the
    deployment's SQL setting and the answer's audience gate leave (`Tools.operations`).
    The system block names no other tool (`instructions.for_tools`,
    `instructions.corpus_block`)."""
    return {op.name: name for name, op in tools.operations.items() if op.name in roster}


async def _corpus_system(tools: Tools, read: CatalogueRead) -> tuple[frozenset[str], str]:
    """A corpus answer's roster, with facet counting when its namespace's sources declare
    facet fields (`catalogue.facet_fields`), and its system block: the instructions for the
    tools of the roster the answer offers (`instructions.for_tools`), the corpus block
    naming each of them as the answer offers it, the searchable cards of `read` and the
    facet fields within `assistant_catalog_chars` (or a line saying the fields could not
    be read), then the namespace's guide within `assistant_guide_chars`, or a line saying
    it could not be read. Nothing in it varies per question, the tools it names only with
    the answer's audience and whether its facet fields were read, and the catalogue only
    with what the caller may read. The catalogue's lines and the guide are fenced as data
    under headings that say so, each with a nonce drawn from the text it fences alone, so
    the block stays the same while they do."""
    # Read once: the guide is read and rendered under the same bound.
    bound = settings.assistant_guide_chars
    # The facet fields of the answer's own namespace alone, so no other namespace's reach
    # it; the two reads are independent, so a cold cache waits for one round trip.
    facet_fields, guide = await asyncio.gather(
        catalogue.facet_fields(tools.org, [tools.namespace]), _guide(tools, bound)
    )
    roster = corpus.roster(facets=bool(facet_fields))
    named = _named(tools, roster)
    searchable = [c for c in read.cards if c.get("type") in corpus.CORPUS_CARDS]
    parts = [
        instructions.for_tools(named),
        instructions.corpus_block(named),
        corpus_context.render_catalogue(
            searchable,
            settings.assistant_catalog_chars,
            more=read.more,
            nonce_of=prompt_fence.new_nonce,
            facet_fields=facet_fields,
        ),
    ]
    if guide is None:
        parts.append(corpus_context.GUIDE_UNREAD)
    elif block := corpus_context.render_guide(guide, bound, prompt_fence.new_nonce):
        parts.append(block)
    return roster, "\n\n".join(parts)


async def _guide(tools: Tools, bound: int) -> str | None:
    """The namespace's guide (`catalogue.guide`), None when it could not be read; '' and
    no read when `bound` is too small to hold a guide, 0 among them, so it is left out
    unnamed."""
    if bound < corpus_context.GUIDE_MIN_CHARS:
        return ""
    return await catalogue.guide(tools.org, tools.namespace)


async def run(
    org: str,
    namespace: str,
    token: str,
    asker: str,
    history: list[dict[str, Any]],
    state: State,
    *,
    reads_mirrors: bool = False,
    reader_digest: str,
    options: AskOptions = NO_OPTIONS,
    members: tuple[str, ...] = (),
    destination: reach.Audience = reach.SELF,
    check: Callable[[str], Awaitable[Checked]],
) -> AsyncGenerator[dict[str, Any]]:
    """The answer's host context, then its model turns and the tools they ask for, over
    `members`, the answer's set with `namespace` first (that namespace alone when empty).
    `history` is the caller's messages, the question last: the ones before it, each with
    the `name` and `speaker` `AssistantMessage` gives it, are fitted into the history
    budget (`fitting.fit`), the smaller of `history_budget_chars` and
    `assistant_history_share` of the context bound, and sent fenced at the start of the
    question's message, after the cached prefix; what was kept is recorded on `state`.
    The tools of an answer whose token `reads_mirrors` serve the set's mirrored
    documents under it, from whichever mirror holds them when they read, so its turns
    carry text no namespace names (`endpoint_posture.UNNAMED`). An answer whose token is
    bound to an audience that narrows what the asker reads, its `destination`, neither
    plans nor offers a read that audience's gate refuses, and its model reads no tool
    result the audience may not read (`Tools`). `reader_digest` names who
    the answer reads as, which keys the catalogue this process keeps (`catalogue.read`).
    An answer whose catalogue lists live operations it may run is offered `live.query`
    too (`_mode`), whose requests never wait past the answer's wrap-up threshold
    (`Tools.prepare`). Under `live: false` it is not, its searches read no live source
    and its coverage reports the live sources skipped, as the request filtered them out.
    With its `charts` option on, an answer offered a query op is offered `loom_chart`
    last, under the chart limits read when it starts (`charts`).
    `options` are the request's: a length hint ends the question, after the cached
    prefix, and the current time ends it after that; its effort, else the deployment's,
    is asked of every model turn on a route that takes one, as is the deployment's
    thinking (`assistant_thinking`).

    The namespace's catalogue decides the mode first (`_mode`): where it holds a document
    corpus, the answer plans from the newest question alone, is offered the corpus roster
    and is told how to search and read documents, which sources it can search and what
    the namespace's guide says, after the instructions; otherwise it plans and is offered
    tools as `context` says.

    Before a turn would take a hard budget past `assistant_wrap_up_share` of its limit,
    and when a call would take the tool calls past it, the model is asked once to answer
    from what it holds (`budgets`): the calls it asks for after that are refused unsent,
    and two turns of them switch its tools off for the next turn. The calls of one turn,
    and those of the host plan, are sent together (`_dispatch_all`).

    `check` checks the final text's citations and names (`State.checked`): a text that
    fails it gets one correction turn under `citation_retry` when the answer has room for
    one (`_answer`).

    With its `clarify` option on, the answer is offered `loom_clarify` last. A turn whose
    `loom_clarify` call declares a valid clarification ends the answer with it
    (`State.clarification`), at wrap-up too: none of the turn's other calls runs, though
    one outside the plan still ends the answer as `_arguments` says, the text it streamed
    is voided (`loom.text_retry`), and the answer's text is the clarification's
    (`clarify.text_of`), checked as any final text but with no correction turn. A
    correction turn's clarification that fails its check ends the answer on the first
    text. A call that declares none is answered with its refusal, counted as one
    recoverable call, and the turn's other calls run (`_clarify_refused`)."""
    set_query_tag("assistant.native")
    room = fitting.budget(
        options.history_budget_chars,
        settings.assistant_history_share,
        settings.assistant_max_context_bytes,
    )
    earlier, state.history_used = fitting.fit([_history_item(m) for m in history[:-1]], room)
    # One definition for the whole answer: its tool messages are shaped for its route,
    # so a live change of provider or model applies from the next answer.
    definition = service.current_definition()
    state.model = definition.model
    # Read once, so every turn asks the same. Where the provider may clear old tool
    # results from its context, a repeat carries the result it repeats, which the model
    # may no longer see.
    effort = options.effort or settings.assistant_reasoning_effort
    # Read once too, so a live change applies from the next answer and the turns of one
    # answer all ask the same.
    thinking = (
        settings.assistant_thinking if definition.provider in models.THINKING_PROVIDERS else ""
    )
    clearing = (
        settings.assistant_provider_compaction and definition.provider in models.CLEARING_PROVIDERS
    )
    tools = Tools(
        org,
        namespace,
        token,
        state.run_id,
        members,
        destination=destination,
        repeat_results=clearing,
        ends=state.ends,
        live=options.live,
    )
    state.receipts, state.calls = tools.receipts, tools.calls
    if options.live is False:
        state.extra_legs.append(LegCoverage(leg=LIVE_LEG, state="skipped", reason="filtered_out"))
    # Its tool results may hold any namespace of its set's text: each turn is judged by
    # them too.
    state.carried.update((org, ns) for ns in tools.members[1:])
    if reads_mirrors:
        state.carried.add((org, endpoint_posture.UNNAMED))
    sends_search_results = definition.provider in models.SEARCH_RESULT_PROVIDERS
    plan, roster, system = await _mode(
        tools,
        history,
        state,
        reader_digest=reader_digest,
        mirrored=reads_mirrors,
        live=options.live is not False,
    )
    messages = _messages(system, earlier, history[-1]["content"], asker, options, utc_now())
    # Built once and sent unchanged on every turn: the same tools in the same order.
    # Fixed here, before any tool result exists: nothing a result says adds a tool.
    descriptors, state.charting = _descriptors(tools, roster, options)
    offered = {t["function"]["name"] for t in descriptors}
    digest = prompt_cache.prefix_digest(
        f"{definition.provider}:{definition.model}", descriptors, system
    )
    # The marker a route that takes markers puts on the prefix, None with caching off.
    marker = models.cache_marker(definition.model)
    call_ids = {f"host-context-{index}" for index in range(len(plan))}
    # Host-owned retrieval happens before the first model request. No model must
    # choose to load context, and no secondary model is invoked to make the plan.
    async with contextlib.aclosing(
        _host_context(tools, state, plan, messages, sends_search_results)
    ) as events:
        async for event in events:
            yield event
    setup = _Turns(
        tools=tools,
        definition=definition,
        descriptors=descriptors,
        offered=offered,
        call_ids=call_ids,
        effort=effort,
        thinking=thinking,
        clearing=clearing,
        sends_search_results=sends_search_results,
        digest=digest,
        marker=marker,
    )
    async with contextlib.aclosing(
        _answer(setup, state, messages, citation_retry=options.citation_retry, check=check)
    ) as frames:
        async for frame in frames:
            yield frame


async def _check(state: State, check: Callable[[str], Awaitable[Checked]], text: str) -> Checked:
    """`text` checked (`check`) as the answer's last check, its quote checks added to the
    answer's (`State.quote_checks`)."""
    state.checked = checked = await check(text)
    state.quote_checks.update(checked.quote_results)
    return checked


async def _answer(
    setup: _Turns,
    state: State,
    messages: list[dict[str, Any]],
    *,
    citation_retry: bool,
    check: Callable[[str], Awaitable[Checked]],
) -> AsyncGenerator[dict[str, Any]]:
    """The answer's model turns (`_turns`), the check of their final text
    (`State.checked`), then its last chunks. When the check fails and `citation_retry` is
    on, the answer gets one correction turn if it has room for one (`_room`):
    `loom.text_retry` voids the text so far and the model writes the answer again from a
    message naming each failure (`_correction`). A clarification's text gets none."""
    final = _Final()
    async with contextlib.aclosing(_turns(setup, state, messages, final)) as frames:
        async for frame in frames:
            yield frame
    checked = await _check(state, check, final.text)
    took = asyncio.get_running_loop().time() - final.started
    retry = (
        []
        if checked.ok or not citation_retry or state.clarification is not None
        else _retry(state, setup.tools, final.text, checked)
    )
    if retry and _room(state, messages + retry, setup.descriptors, setup.definition, took=took):
        voided = _Voided(final.text, checked, took)
        yield _void(state, checked)
        messages += retry
        async with contextlib.aclosing(
            _correction(setup, state, messages, final, voided, check)
        ) as frames:
            async for frame in frames:
                yield frame
    for frame in _end(state, setup.definition):
        yield frame


async def _correction(
    setup: _Turns,
    state: State,
    messages: list[dict[str, Any]],
    final: _Final,
    voided: _Voided,
    check: Callable[[str], Awaitable[Checked]],
) -> AsyncGenerator[dict[str, Any]]:
    """The correction turn of the `voided` text, then the check of the text it writes,
    which is final. A correction turn that cannot finish (`_CannotFinish`), that the
    answer would refuse for what the model's stream or a tool returned, or whose provider
    fails the request or cannot be reached, ends the answer with its first text
    (`_restored`), naming the reason it would have refused the answer with, such as
    `tool_outside_plan`, or `cannot_finish`; a bound it meets anyway or a provider's
    refusal (`_REFUSES_CORRECTION`, `provider_refused`) still refuses the answer, as does
    any other error, such as a read refused for its rate or for the caller's access. A
    clarification it declares that fails its check, which the answer would refuse
    (`runtime._verify`), ends the answer with its first text too."""
    try:
        async with contextlib.aclosing(
            _turns(setup, state, messages, final, voided=voided)
        ) as frames:
            async for frame in frames:
                yield frame
    except _CannotFinish:
        ended = "cannot_finish"
    except AssistantUpstreamError as e:
        if e.extra["reason"] in _REFUSES_CORRECTION:
            raise
        ended = e.extra["reason"]
    except httpx.HTTPError as e:
        if provider_refused(e):
            raise
        ended = "model_failed"
    else:
        checked = await _check(state, check, final.text)
        if state.clarification is None or checked.ok:
            return
        # A clarification the answer would refuse: its first text stands.
        state.clarification = None
        ended = "unverified_citation" if checked.failures else "unknown_name"
    for frame in _restored(state, voided, setup.definition, ended):
        yield frame


async def _turns(
    setup: _Turns,
    state: State,
    messages: list[dict[str, Any]],
    final: _Final,
    *,
    voided: _Voided | None = None,
) -> AsyncGenerator[dict[str, Any]]:
    """Model turns and the tools they ask for, until one writes a final text, kept on
    `final`, or declares a clarification, whose text the host writes and keeps there in
    its place (`State.clarification`). Before a turn would take any hard budget past
    `assistant_wrap_up_share` of its limit, the answer is asked to finish from what it
    holds (`_wrap_up`); the hard checks still end a turn that does not fit. A correction
    turn (`voided`) is not asked, as its room was checked and its message says whether it
    may read, and reads through `_correction_reads`."""
    loop = asyncio.get_running_loop()
    share = settings.assistant_wrap_up_share
    for _ in range(settings.assistant_max_steps - state.turns):
        # Measured once per turn: the projection and the turn's own hard checks read it.
        size = _size(messages, setup.descriptors)
        if (
            voided is None
            and not state.wrapped
            and (
                trigger := budgets.wrap_up_due(
                    _projection(state, size, setup.definition, loop.time()), share
                )
            )
        ):
            yield _wrap_up(state, messages, trigger)
            size = _size(messages, setup.descriptors)
        step_started = loop.time()
        # Calls refused turn after turn switch the tools off for the next; the same tool
        # list is still sent, so the provider's cached prefix stays warm.
        turn = models.Turn(
            tools_off=state.refused_turns >= budgets.TOOLS_OFF_AFTER,
            effort=setup.effort,
            thinking=setup.thinking,
            clear_tool_results=setup.clearing,
        )
        # The first model call writes the prefix or waits for the answer writing it; the
        # host's reads before it never wait.
        gate = (
            prompt_cache.turn(
                setup.digest, prompt_cache.lifetime_s(setup.definition.provider, setup.marker)
            )
            if state.turns == 0 and setup.marker is not None
            else contextlib.nullcontext(None)
        )
        async with gate as started:
            turn.on_stream = started
            async with contextlib.aclosing(
                _model(state, messages, setup.descriptors, turn, setup.definition, size=size)
            ) as output:
                async for frame in output:
                    yield frame
        if not turn.calls:
            final.text, final.started = turn.text, step_started
            return
        asked = [c.arguments for c in turn.calls if c.name == clarify.CLARIFY_TOOL]
        if (
            asked
            and clarify.CLARIFY_TOOL in setup.offered
            and (clarification := clarify.first_valid(asked)) is not None
        ):
            # The answer asks in place of answering: none of the turn's calls runs, but each
            # is checked as `_tool_turn` checks it, so one outside the plan still ends the
            # answer.
            for call in turn.calls:
                _arguments(call, setup.offered, setup.call_ids)
            # The text streamed before the declaration is no part of the answer, and its
            # provider spans cite nothing in the clarification's text.
            state.spans.clear()
            if turn.text.strip():
                yield _event("loom.text_retry", state)
            state.clarification = clarification
            final.text, final.started = clarify.text_of(clarification), step_started
            yield _content(state, setup.definition, final.text)
            return
        if turn.text.strip():
            raise AssistantUpstreamError(
                "the model mixed answer text with tool requests", reason="model_failed"
            )
        if voided is not None:
            reads = _correction_reads(setup, state, turn, messages, voided)
        elif state.turns >= settings.assistant_max_steps:
            raise AssistantUpstreamError(
                "the answer exhausted its model step budget", reason="step_budget"
            )
        else:
            reads = _tool_turn(
                setup.tools,
                state,
                turn,
                messages,
                setup.offered,
                setup.call_ids,
                share,
                setup.sends_search_results,
            )
        async with contextlib.aclosing(reads) as events:
            async for event in events:
                yield event
        state.longest_step_s = max(state.longest_step_s, loop.time() - step_started)
    raise AssistantUpstreamError("the answer exhausted its model step budget", reason="step_budget")


async def _correction_reads(
    setup: _Turns,
    state: State,
    turn: models.Turn,
    messages: list[dict[str, Any]],
    voided: _Voided,
) -> AsyncGenerator[dict[str, Any]]:
    """The reads a correction turn asks for, their results appended to `messages`. The
    turn cannot finish (`_CannotFinish`) before any of them runs when it has no turn left
    to write in or one would not be sent (`_correction_calls`), and after them when they
    leave the next request no room (`_room`)."""
    prepared = (
        None
        if state.turns >= settings.assistant_max_steps
        else _correction_calls(setup.tools, state, turn, setup.offered, setup.call_ids)
    )
    if prepared is None:
        raise _CannotFinish
    records = await _send_checked(setup.tools, state, prepared)
    for record in records:
        _show(setup.tools, state, record)
    for event in _results(state, turn, messages, records, setup.sends_search_results):
        yield event
    if not _room(state, messages, setup.descriptors, setup.definition, took=voided.took):
        raise _CannotFinish
