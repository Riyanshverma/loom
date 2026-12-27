"""The agent_events ledger row: one per served request, and the rows a
service writes for work it finished after the request answered.

`emit_agent_event` drains the request's cost accumulator and work bag,
projects the allow-listed arguments, and stamps the attribution columns
(subject, consumer, traffic class, run, trace id) from the request context
both transports publish, so a caller outside a request resolves them the same
way.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from server.core.event_source import ARGS_WITHHELD
from server.core.naming import SENTINEL
from server.core.operation_privacy import PRIVATE_STATUSES
from server.observability import write_trace
from server.observability.event_args import is_count, namespace_is_restricted, redact_args
from server.observability.events import AgentEvent, for_this_cell, get_emitter

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims

log = logging.getLogger(__name__)

# The mentor hint the current response carries (`out_hint_code`); the
# transports set it per call, '' when none.
_hint_code_var: ContextVar[str] = ContextVar("loom_mentor_hint", default="")


# Takes an event the request must commit before it answers (the policy witness,
# installed by the transports); None or False: the event is queued.
_event_hold: Callable[[AgentEvent], bool] | None = None


def set_event_hold(hold: Callable[[AgentEvent], bool] | None) -> None:
    global _event_hold
    _event_hold = hold


def set_hint_context(code: str) -> None:
    _hint_code_var.set(code or "")


def current_hint_code() -> str:
    return _hint_code_var.get()


def run_id_of(raw_args: dict[str, Any] | None, declared: Container[str]) -> str:
    """The run a request names, as the ledger column stores it.

    Identity-class, so project_args strips it from `args`; it rides its own
    column instead. Only a string or int is accepted, bounded, '-' (the
    SDK's "no run" sentinel) and whitespace count as no run.

    `declared` is the fields of the op's input. A `run_id` the input has no
    field for names no run: the request's receipts read the input
    (`ledger_run_for`), and the row names the run they name. An op whose
    `run_id` names the run it reads (`RUN_ID_NAMES_RUN_READ`) is the
    exception: the row names the run read, and its receipts the run bound to
    the request.

    A request that names no run of its own takes the transport-bound ledger
    run (the MCP session's implicit run, or the SDK's ambient
    run sent as `X-Loom-Run-Id`) — a label for the row, never a filter."""
    from server.observability.run_context import clean_run_id, current_ledger_run

    raw = (raw_args or {}).get("run_id") if "run_id" in declared else None
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return current_ledger_run()
    return clean_run_id(str(raw)) or current_ledger_run()


@dataclass(frozen=True, slots=True)
class TurnIdentity:
    """The turn a call served: the ledger's turn columns."""

    prompt_id: str = ""
    tool_call_id: str = ""
    # The bot behind the call, by its name, and the principal its answer reached; ''
    # outside a bound request, and the audience '' until the reach records it
    # (`Reach.recorded`).
    bot: str = ""
    audience: str = ""


def turn_identity() -> TurnIdentity:
    """The turn the call in flight serves, as its caller declared it: the ids
    `invocation` kept after checking each against `naming.DECLARED_ID`, so a malformed
    id reads '' and never fails the call; and, from the request's bound reach, the bot
    behind the call (`agents.bot_of`, the one its read receipts and its quota name) and,
    once the reach records it, the audience its answer reached (`Audience.wire`). ''
    outside a call."""
    from server.auth import reach
    from server.observability import invocation

    bound = reach.current()
    return TurnIdentity(
        prompt_id=invocation.declared("prompt_id"),
        tool_call_id=invocation.declared("tool_call_id"),
        bot=bound.bot if bound is not None else "",
        audience=bound.audience.wire() if bound is not None and bound.recorded else "",
    )


def current_trace_id() -> str:
    """The active OTel trace id as 32 hex chars, '' when none. It fills
    `agent_events.trace_id`: the same id the trace backend uses, one join key
    across ClickHouse and the traces."""
    try:
        from opentelemetry import trace as _trace

        _ctx = _trace.get_current_span().get_span_context()
        if _ctx and _ctx.is_valid:
            return format(_ctx.trace_id, "032x")
    except Exception:  # noqa: BLE001 — a missing trace id must not drop the event
        pass
    return ""


def acting_party(auth: AuthorizationClaims | None) -> str:
    """What a ledger row's `impersonated_by` records for `auth`: the caller acting for its
    subject (a trusted caller, an end user's issuer), or the bot a delegation token reads
    as the person for; '' for a principal acting as itself, and with no token."""
    return "" if auth is None else auth.impersonated_by or auth.act


def _current_subject() -> str:
    """The verified subject of the request being served, '' outside one."""
    from server.auth.context import current_auth as _current_auth

    auth = _current_auth()
    return str(getattr(auth, "subject", "") or "") if auth is not None else ""


def _attribution_fields(
    raw_args: dict[str, Any] | None, consumer: str | None, traffic_class: str | None
) -> dict[str, str]:
    """The ledger's attribution columns for one event.

    `consumer`: a caller's explicit value wins; else a token claim binds the
    tag (`claimed`), the request's own field is `self-reported`, the subject
    class is `class`. The transport's ContextVar carries the resolution it
    made; a caller outside one (a test, a worker) resolves here from the same
    three inputs. `traffic_class`: the class the transport resolved (claim →
    namespace row → hint → interactive), or `current_traffic_class()` outside a
    request (`background` where a worker pass or a command bound it)."""
    consumer_source = ""
    if consumer is None:
        from server.auth.context import current_auth as _current_auth
        from server.observability.consumer import (
            claimed_consumer,
            current_consumer,
            current_consumer_source,
            explicit_consumer,
            resolve_consumer_and_source,
        )

        _auth = _current_auth()
        if claimed_consumer(_auth) or explicit_consumer(raw_args) or not current_consumer():
            consumer, consumer_source = resolve_consumer_and_source(raw_args, _auth)
        else:
            consumer, consumer_source = current_consumer(), current_consumer_source()
    if traffic_class is None:
        from server.observability.traffic_class import current_traffic_class

        traffic_class = current_traffic_class()
    return {
        "consumer": consumer or "",
        "consumer_source": consumer_source,
        "traffic_class": traffic_class or "",
    }


def _dispatch_event(event: AgentEvent) -> bool:
    # Deliver the captured row through required, policy-witness or queued work. The usage
    # meter counts it once, where it is delivered: a second marked event of one request is
    # not, and EventEmitter.emit drops some rows (private namespaces) that still bill.
    if event.kind == "request" and event.mirror_marked:
        from server.core import request_tail, request_work
        from server.core.diagnostics import private_work
        from server.observability.events import write_marked_request_event

        if not request_work.claim_marked_event():
            return False

        async def commit_marked_event() -> None:
            with private_work():
                await write_marked_request_event(event)

        try:
            if not request_tail.defer_required(commit_marked_event):
                raise request_tail.RequiredTailError()
        except BaseException:  # failed registration stays fatal even after its claim
            request_tail.fail_required()
            raise
    elif _event_hold is None or not _event_hold(event):
        get_emitter().emit(event)
    _meter(event)
    return True


def _meter(event: AgentEvent) -> None:
    from server.observability import usage_meter

    try:
        usage_meter.count_request(event)
    except Exception:  # metering never fails the request
        log.exception("usage_meter: a request row was not counted")


def _payload_free_args(op_name: str, withheld: bool, result: Any) -> dict[str, str] | None:
    """What a row that keeps no payload keeps of its call, or None for a row that keeps
    its payload. A payload-free op's row keeps only its closed outcome status and the
    measurements `PRIVATE_MEASURES` names for it (`_private_args`); no such op has a
    `memory_key` field, so one in the body is unread. So does a request's row whose
    arguments are `withheld` (`request_work.args_withheld`): one that wrote, removed or
    was served a labelled row is filed under the target, whose every reader reads the
    ledger, and its key, ids, URIs and hashes name that row; one refused before anything
    could tell repeats a call that may have touched one. Such a row says so
    (`ARGS_WITHHELD`), so a history policy leaf that compares arguments counts it as a
    call it may ask about."""
    from server.operations.registry import retains_no_payload

    if not (withheld or retains_no_payload(op_name)):
        return None
    return ({ARGS_WITHHELD: "true"} if withheld else {}) | _private_args(op_name, result)


def _private_args(op_name: str, result: Any) -> dict[str, str]:
    """What a payload-free op's row keeps of its result: its closed `status` as
    `out_status`, and the measurements `PRIVATE_MEASURES` names for the op."""
    status = _read(result, "status")
    out = {"out_status": status} if isinstance(status, str) and status in PRIVATE_STATUSES else {}
    if (measure := PRIVATE_MEASURES.get(op_name)) is not None:
        out.update(measure(result))
    return out


def _read(result: Any, name: str) -> Any:
    """A field of a handler's result, a dict or a model alike, None when absent."""
    return result.get(name) if isinstance(result, dict) else getattr(result, name, None)


# not a setting: the most call results a `live.query` answer holds is its input's bound on
# `calls` (`server.live.api.models.CALLS_WIRE_MAX`, which a unit test pins it to).
_LIVE_CALLS_MAX: Final = 256
# not a setting: the parts of composite calls one `live.query` row lists
_COMPOSITE_PARTS_MAX: Final = 32
# The statuses of a `live.query` call and of a composite call's part
# (`server.live.api.models.CallStatus`, which a unit test pins this to).
CALL_STATUSES: Final = frozenset(
    {"ok", "partial", "cut_off", "rate_limited", "refused", "unavailable", "not_found", "skipped"}
)


def _live_query_measures(result: Any) -> dict[str, str]:
    """`out_calls`, the number of call results of a `live.query` answer;
    `out_upstream_calls`, the statements or requests its calls sent upstream (each call's
    `stats.upstream_calls`, 0 for a cached answer, a page of a stored result or a refused
    call); and `out_format`, the sorted distinct formats of the calls that returned rows
    joined by `,` ('' when none did). A call's format is read from the shape of its rows:
    one text is csv, a list of arrays is table and a list of objects is objects. Nothing
    when `calls` is not a list of at most `_LIVE_CALLS_MAX` results. An answer with a
    composite call adds the measurements of its parts (`_composite_measures`)."""
    calls = _read(result, "calls")
    if not isinstance(calls, list) or len(calls) > _LIVE_CALLS_MAX:
        return {}
    formats = {
        fmt
        for call in calls
        if is_count(count := _read(call, "row_count")) and count > 0
        if (fmt := _rows_format(_read(call, "rows")))
    }
    upstream = sum(
        sent for call in calls if is_count(sent := _read(_read(call, "stats"), "upstream_calls"))
    )
    return {
        "out_calls": str(len(calls)),
        "out_upstream_calls": str(upstream),
        "out_format": ",".join(sorted(formats)),
        **_composite_measures(calls),
    }


def _composite_measures(calls: list[Any]) -> dict[str, str]:
    """The parts of an answer's composite calls, in call order: `out_composite_parts`,
    `<status>:<milliseconds>` of each of the first `_COMPOSITE_PARTS_MAX`, joined by `,`;
    `out_composite_part_states` (`_part_states`). A status outside `CALL_STATUSES` reads
    `other`. A part's id and its composite's name stay off the row, as a call's address
    does. Nothing when no call has parts."""
    parts = _composite_parts(calls)
    if not parts:
        return {}
    shown = [
        f"{_part_status(part)}:{ms if is_count(ms := _read(part, 'elapsed_ms')) else 0}"
        for part in parts[:_COMPOSITE_PARTS_MAX]
    ]
    return {
        "out_composite_parts": ",".join(shown),
        "out_composite_part_states": _part_states(parts),
    }


def composite_part_states(results: Iterable[Any]) -> str:
    """`out_composite_part_states` over the composite calls of the `live.query` answers
    `results` (`_part_states`); '' when they ran none: a `live.query` row's, and an
    answer's over its requests."""
    return _part_states(
        part
        for result in results
        if isinstance(calls := _read(result, "calls"), list)
        for part in _composite_parts(calls)
    )


def _composite_parts(calls: list[Any]) -> list[Any]:
    """Every part of the composite calls among `calls`, in call order."""
    return [
        part
        for call in calls
        if isinstance(listed := _read(call, "parts"), list)
        for part in listed
    ]


def _part_status(part: Any) -> str:
    """A part's status, `other` for one outside `CALL_STATUSES`."""
    status = _read(part, "status")
    return status if isinstance(status, str) and status in CALL_STATUSES else "other"


def _part_states(parts: Iterable[Any]) -> str:
    """`<status>=<count>` over `parts` (`_part_status`), sorted by status and joined by
    `,`."""
    states = Counter(map(_part_status, parts))
    return ",".join(f"{s}={n}" for s, n in sorted(states.items()))


def _rows_format(rows: Any) -> str:
    if isinstance(rows, str):
        return "csv"
    if isinstance(rows, list) and rows:
        first = rows[0]
        if isinstance(first, list):
            return "table"
        if isinstance(first, Mapping):
            return "objects"
    return ""


# What a payload-free op's row keeps beside its status, by op: fixed words and counts
# derived from the answer's shape, which name nothing a namespace holds. An op without
# an entry keeps its status alone.
PRIVATE_MEASURES: Final[Mapping[str, Callable[[Any], dict[str, str]]]] = {
    "live.query": _live_query_measures,
}


def _error_args(error: BaseException | str, *, keep_error_message: bool) -> dict[str, str]:
    """A failed call's error, bounded: its class, its message where kept, and a refusal's
    label of its own (a grants-only bot's, `bot_flags`)."""
    from server.observability.event_args import bounded_error

    cls, message = bounded_error(error)
    out = {"error_class": cls}
    if message and keep_error_message:
        out["error"] = message
    if refusal := getattr(error, "ledger_refusal", None):
        out["refusal"] = str(refusal)
    return out


def _judged_call_read(op_name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
    """`raw_args` as the row of a call of `op_name` reads them. A `policy.check` call
    holds under `args` the arguments of the call it judges: they are read as the row of
    that call reads them, so without its credential and its `LEDGER_HIDDEN` fields, and
    without the keys the server reads only of the call it serves (`event_args.held_args`).
    They are left out when `operation` names no op, an op whose row keeps no argument
    (`retains_no_payload`) or `policy.check` itself, whose `args` hold a call in turn
    that no model reads and no rule judges, and when they are no object or cannot be
    read. Of the arguments `policy.check` does not declare, only a key the server reads
    of any op stays (`event_args.declared_args`), whatever its value: the projection of
    the row keeps it only with a value the server reads there (`event_args.read_args`).
    An `operation` that names no op is left out too. A judged call sent under another
    name than `args`, beside `operation` or as its value lands there, and what stays of
    `operation` is the name of an op."""
    if op_name != "policy.check":
        return raw_args
    from server.observability.event_args import declared_args, held_args
    from server.operations.registry import OPERATIONS_BY_NAME

    declared = declared_args(raw_args, OPERATIONS_BY_NAME[op_name].input_model)
    named, judged = declared.get("operation"), declared.get("args")
    op = OPERATIONS_BY_NAME.get(named) if isinstance(named, str) else None
    left_out = {"args"} if op is not None else {"args", "operation"}
    rest = {key: value for key, value in declared.items() if key not in left_out}
    if op is None or op.retains_no_payload or named == op_name or not isinstance(judged, dict):
        return rest
    try:
        return {**rest, "args": held_args(judged, op.input_model)}
    except Exception:  # noqa: BLE001 — the row is written, without what could not be read
        return rest


# The field of an answer that hashes the text of the call: a capture's
# `extract_prompt_keys`, each the SHA-256 of a rendered prompt that holds the transcript.
# An answer's `content_sha256` is kept for `skill.get` alone (`event_args.project_result`).
_TEXT_HASH_RESULT: Final = "extract_prompt_keys"


def _request_args(
    op_name: str, identity: dict[str, Any], raw_args: dict[str, Any] | None
) -> tuple[dict[str, str], bool]:
    """The `args` map of the row of a call of `op_name` from the call's arguments, and
    whether the row keeps no hash of the call's text from the answer
    (`_TEXT_HASH_RESULT`): when it withholds a text by its mark (`event_args.WITHHELD_KEY`),
    or when a restricted namespace's redaction left out a text such a mark withholds."""
    from server.observability.event_args import WITHHELD_KEY, project_args, withholds_text
    from server.operations.registry import OPERATIONS_BY_NAME

    if not raw_args:
        return {}, False
    op = OPERATIONS_BY_NAME.get(op_name)
    model = op.input_model if op is not None else None
    judged = _judged_call_read(op_name, raw_args)
    # A request addressed at a restricted namespace
    # leaves no text in the ledger — identifiers and the digest stay.
    redacted = redact_args(
        judged, str(identity.get("org") or ""), str(identity.get("namespace") or "")
    )
    args = project_args(redacted or {}, model)
    if WITHHELD_KEY in args:
        return args, True
    # `redact_args` answers a call it redacts with a copy, without the texts it removed.
    return args, redacted is not judged and model is not None and withholds_text(judged, model)


def emit_agent_event(
    *,
    op_name: str,
    identity: dict[str, Any],
    request_id: str,
    latency_ms: int,
    success: bool,
    error_code: str,
    memory_key: str = "",
    impersonated_by: str = "",
    raw_args: dict[str, Any] | None = None,
    kind: str = "request",
    result: Any = None,
    error: BaseException | str | None = None,
    keep_error_message: bool = True,
    keep_result_names: bool = True,
    answered: BaseException | None = None,
    consumer: str | None = None,
    traffic_class: str | None = None,
    subject: str | None = None,
    transport: str = "",
    slo_class: str = "",
    budget_ms: int = 0,
    server_fault: bool = False,
) -> None:
    """Drain the op-scoped cost accumulator and emit one AgentEvent.

    `subject`: the verified token subject the row
    is attributed to. None resolves it from the request's auth context, so
    both transports agree without passing it; '' outside a request.

    `consumer`: the client the request spoke for, its own
    ledger column. None resolves it here — the request's `consumer` argument,
    else the request-scoped value the transport published, else the verified
    token's subject class — so both transports agree without passing it.

    `error`: the exception a failed request ended with. Its
    class name and a bounded, quote-redacted first line ride the row as
    `args.error_class` / `args.error`, so an INTERNAL_ERROR is attributable
    from the ledger without a trace lookup. Ignored on success. `keep_error_message`
    False leaves the line out and keeps the class: the row of a call no check placed in
    a namespace, or filed in another namespace than its handler's check noted, whose
    refusal can name one (`server.transport._common.ledger_keeps_error_message`).
    `keep_result_names` False keeps, of the answer's identifier entries, the keys a row
    no check placed keeps of its arguments
    (`server.transport._common.ledger_keeps_result_names`).
    `answered`: the exception the caller was answered with, when `error` is a shortened
    copy of it (a transport's note for a handler's HTTPException). The request metrics read
    its code; None reads `error`.

    `transport`, `slo_class`, `budget_ms`: the SLI columns a transport fills
    (`server.observability.sli`); the row's `status_class` is derived here.
    `server_fault`: the row is the server's failure whatever its code says: a
    refusal recorded without its exception, or an answer given as if refused
    because a read could not be made (`row_in_scope`'s found=False).

    Absent accumulator → zero cost/token attribution. `raw_args` is the
    request's argument object; only its allow-listed projection reaches the
    row (event_args.project_args). Never the text, and nothing of a field the
    op marks as carrying a credential or `LEDGER_HIDDEN` (`event_args.read_args`),
    nor more than the length of one its `LedgerWithheld` mark withholds, nor then a
    hash of the call's text the answer holds (`_TEXT_HASH_RESULT`).
    """
    from server.observability.consumer import startup_recall

    # The startup recall an MCP `initialize` runs is not a call the client made: a row of
    # it would read as the caller's own pack to every reader that grades, bills or gates
    # on the ledger. Its read receipts record what it served.
    if startup_recall():
        return
    from server.core import request_work
    from server.observability import cost_accumulator, sli
    from server.observability.event_args import RESULT_PREFIX, project_result
    from server.observability.token_estimate import estimate_value
    from server.operations.registry import OPERATIONS_BY_NAME

    # A client's ids, as `run_id` is: a payload-free row keeps them, so they are read
    # before its arguments are dropped.
    turn = turn_identity()
    # A name no op has declares no `run_id`: its row takes the run bound to the request.
    op = OPERATIONS_BY_NAME.get(op_name)
    run_id = run_id_of(raw_args, op.input_model.model_fields if op is not None else ())
    # The error still sets a payload-free row's status class (`_payload_free_args`). A row
    # of another kind, such as a verdict a request emits on the side, carries only closed
    # fields of its own.
    withheld = kind == "request" and request_work.args_withheld(identity["org"])
    private_args = _payload_free_args(op_name, withheld, result)
    private = private_args is not None
    if private:
        raw_args = result = None
        memory_key = ""
    acc = cost_accumulator.current()
    args, unhashed = _request_args(op_name, identity, raw_args)
    if acc is not None and acc.cost_estimated:
        args.update(out_cost_estimated="true", out_model_usage_status="unknown")
    # A row with no request arguments of its own still names what it
    # returned: the deferred consistency verdict is such a
    # row, and its `out_consistency` is the label every analysis groups by.
    if result is not None:
        # The items of the answer the reply carried (`request_work.reply_carried`): a cut
        # reply's, a continued page's, the places an MCP `code.search` reply lists, or the
        # rows an assistant connection's `namespace.worklist` reply keeps.
        carried = request_work.reply_carried(op_name)
        projected_result = project_result(
            result, op_name=op_name, names=keep_result_names, carried=carried
        )
        if unhashed:
            projected_result.pop(RESULT_PREFIX + _TEXT_HASH_RESULT, None)
        args.update(projected_result)
        if success and op_name.startswith("code."):
            from server.observability.code_response import record_response_counts

            record_response_counts(projected_result)
    _add_request_facts(args, identity, private=private, withheld=withheld)
    # The mentor hint this response carried, so "was the
    # hinted op called later in the session" is one query per code.
    _hint = current_hint_code()
    if _hint and "out_hint_code" not in args:
        args["out_hint_code"] = _hint
    args.update(private_args or {})
    if not success and error is not None and not private:
        args.update(_error_args(error, keep_error_message=keep_error_message))
    trace_id = current_trace_id()
    attribution = _attribution_fields(raw_args, consumer, traffic_class)
    if subject is None:
        subject = _current_subject()
    if attribution["consumer_source"]:
        args["consumer_source"] = attribution["consumer_source"]

    from server.core.request_work import mirror_marked

    event = AgentEvent(
        ts=datetime.now(UTC),
        trace_id=trace_id,
        org=identity["org"],
        namespace=identity["namespace"],
        agent=identity["agent"],
        user_id=identity["user_id"],
        session_id=identity["session_id"],
        run_id=run_id,
        prompt_id=turn.prompt_id,
        tool_call_id=turn.tool_call_id,
        bot=turn.bot,
        audience=turn.audience,
        operation=op_name,
        request_id=request_id,
        latency_ms=latency_ms,
        success=success,
        error_code=error_code,
        memory_key=memory_key,
        impersonated_by=impersonated_by,
        subject=subject,
        kind=kind,
        args=args,
        upstream_cost_usd=(acc.cost_usd if acc else 0.0),
        embedding_tokens=(acc.embed_tokens if acc else 0),
        input_tokens=(acc.llm_input_tokens if acc else 0),
        output_tokens=(acc.llm_output_tokens if acc else 0),
        # The model existing readers group by; `cost_by_model` books each one's share.
        model=(acc.dominant_model() if acc else ""),
        llm_calls=(acc.llm_calls if acc else 0),
        unpriced_calls=(acc.unpriced_calls if acc else 0),
        cost_by_model=(acc.breakdown() if acc else []),
        consumer=attribution["consumer"],
        # What the agent has to read, from the result both
        # transports already hand this function; 0 on failure.
        response_tokens=(estimate_value(result) if success else 0),
        traffic_class=attribution["traffic_class"],
        transport=transport,
        slo_class=slo_class,
        status_class=sli.row_status(success, error_code, error, server_fault=server_fault),
        budget_ms=budget_ms,
        mirror_marked=mirror_marked(),
    )
    if _dispatch_event(filed := for_this_cell(event)):
        if sli.counts_toward_sli(event):
            _record_request(event, error if answered is None else answered)
        _record_cost_metrics(op_name, acc, success)
    _record_write_trace(filed)


def _record_write_trace(event: AgentEvent) -> None:
    """The loom.write_trace row of a request's own ledger row as this cell files it
    (`events.for_this_cell`), so none for an org the cell does not attribute, nor for
    another kind of row, such as a verdict a request emits on the side."""
    if event.kind != "request":
        return
    write_trace.record_answer(
        operation=event.operation,
        org=event.org,
        namespace=event.namespace,
        request_id=event.request_id,
        latency_ms=event.latency_ms,
        success=event.success,
    )


def _record_request(event: AgentEvent, error: BaseException | str | None) -> None:
    """Tick the request metrics for a row `sli_minute` counts, so the two agree. The
    error code is the one MCP answers the failure under (`errors.wire_code`)."""
    from server.core.errors import wire_code
    from server.observability import otel

    otel.record_op(
        event.operation,
        transport=event.transport,
        slo_class=event.slo_class,
        status_class=event.status_class,
        duration_ms=event.latency_ms,
        budget_ms=event.budget_ms,
        error_code="" if event.success else wire_code(error, event.error_code),
    )


def _add_request_facts(
    args: dict[str, str], identity: dict[str, Any], *, private: bool, withheld: bool
) -> None:
    """Add the request's work bag, the labels its client declared and the source it proved,
    after the arguments are projected so a payload-free row keeps them. A label is never a
    grant: the MCP listing (`toolset`), the host event of a hook's call and what started
    its recall. The recall's cause can name a file or a command, so a payload-free
    (`private`) row, a restricted namespace's and one under no org or namespace keep none.
    A row whose arguments are `withheld` keeps only the closed work columns."""
    from server.observability import invocation

    org, namespace = identity["org"], identity["namespace"]
    _add_request_work(args, withheld=withheld)
    for key in ("toolset", "hook_event", "recall_trigger"):
        if value := invocation.declared(key):
            args[key] = value
    placed = not private and SENTINEL not in (org, namespace)
    cause = invocation.declared("recall_cause") if placed else ""
    if cause and not namespace_is_restricted(org, namespace):
        args["recall_cause"] = cause
    _add_source(args)


def _add_request_work(args: dict[str, str], *, withheld: bool) -> None:
    """The request's own work bag — ClickHouse rows and bytes from every statement's
    response summary, identifier injection counts, legs skipped under schema skew, the
    pooled Postgres statements and wait, and observed ask or code stages when the result
    carries no partition of its own. A row emitted inside a step the request left after its
    answer (`request_work.begin_step`) takes the step's provider wait. A row whose
    arguments are `withheld` keeps only the closed columns (`private_work_columns`): a
    section, a cut or an answer fact can name the labelled row its request touched."""
    try:
        from server.core import request_work as _request_work
        from server.observability.event_args import (
            private_work_columns,
            request_work_columns,
            request_work_stage_columns,
        )

        _bag = _request_work.current()
        if _bag is not None and withheld:
            args.update(private_work_columns(request_work_columns(_bag)))
        elif _bag is not None:
            args.update(request_work_columns(_bag))
            if "out_stage_ms" not in args:
                args.update(request_work_stage_columns(_bag))
        step = _request_work.running_step()
        if step is not None:
            args.pop("out_provider_wait_ms", None)
            if step.provider_wait_ms > 0:
                args["out_provider_wait_ms"] = f"{step.provider_wait_ms:.1f}"
    except Exception:  # noqa: BLE001 — telemetry never drops the event
        pass


def _add_source(args: dict[str, str]) -> None:
    """The source the request proved (`source_context.note`), unless its arguments
    already name one."""
    from server.core import source_context

    if "source_id" not in args:
        args.update(source_context.ledger_args())


def _record_cost_metrics(op_name: str, acc: Any, success: bool) -> None:
    """Same numbers as OTel counters, so spend trends live beside latency and retrieval
    quality instead of only in agent_events. Both transports reach here, so this covers
    HTTP and MCP in one place. Never raises."""
    try:
        from server.observability import metrics as _metrics

        if not success and acc is not None and acc.cost_usd > 0:
            _metrics.record_paid_error(op_name)
        _metrics.record_cost(
            op_name,
            cost_usd=(acc.cost_usd if acc else 0.0),
            embed_tokens=(acc.embed_tokens if acc else 0),
            llm_input_tokens=(acc.llm_input_tokens if acc else 0),
            llm_output_tokens=(acc.llm_output_tokens if acc else 0),
        )
    except Exception:  # noqa: BLE001 — cost metrics must never fail a request
        pass


def _capture_interrupted_call(metadata: dict[str, Any], began: float) -> bool:
    from server.core import request_tail, request_work

    try:
        if not request_work.marked_event_pending():
            return False
        emit_agent_event(
            **metadata,
            latency_ms=request_work.ms_since(began),
            success=False,
            error_code="REQUEST_INTERRUPTED",
        )
    except BaseException:  # noqa: BLE001 — required capture failure retains no private exception
        request_tail.fail_required()
        raise request_tail.RequiredTailError() from None
    return True


@contextmanager
def required_call_exit(
    *,
    op_name: str,
    identity: dict[str, Any],
    request_id: str,
    run_id: str,
    transport: str,
    slo_class: str = "",
    budget_ms: int = 0,
    impersonated_by: str = "",
) -> Iterator[None]:
    """Capture pending marked spend on exit; the outer request tail owns settlement.

    REQUEST_INTERRUPTED is a constant ledger failure, never a new wire error.
    Keep only resolved attribution, not private arguments, results or exceptions.
    """
    from server.core import request_work
    from server.core.request_tail import RequiredTailError

    metadata: dict[str, Any] = {
        "op_name": op_name,
        "identity": dict(identity),
        "request_id": request_id,
        "raw_args": {"run_id": run_id},
        "transport": transport,
        "slo_class": slo_class,
        "budget_ms": budget_ms,
        "impersonated_by": impersonated_by,
    }
    # Timed as the success row is, from the request's start.
    began = request_work.request_began()
    try:
        yield
    except BaseException:  # preserve primary control while retaining mandatory failure
        try:
            _capture_interrupted_call(metadata, began)
        except BaseException:  # noqa: BLE001 — the capture helper already latched required failure
            pass
        raise
    else:
        if _capture_interrupted_call(metadata, began):
            raise RequiredTailError() from None
