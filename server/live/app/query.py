"""`live.query`: calls to approved operations of a namespace's live sources, resolved
without a read upstream, run through the broker in parallel, and answered in request order.

Each call names `<namespace>/<live source>/<operation>`, or, where an admin turned ad hoc
text on, `source` `<namespace>/<live source>` with one `sql` statement or one `promql`
query. A statement passes the guard (its text, read once here off the event loop, then
the target's plan of it in the leg) before it runs; a query is read once here off the
event loop and given the live source's matchers. An address in a namespace the caller
cannot read, or the request's audience does not read, answers exactly as one that names
nothing (`not_found`), and the close matches a `not_found` call lists come only from
namespaces the caller and that audience read (`LiveReach.admits`). A refused call says
why in `reason` and how to fix it in `rewrite`, in fixed words that never hold upstream
text; a refused statement's lists the operations to use instead and an excerpt of the
tables' schema. The address `<namespace>/composite/<name>` in a namespace the caller
reads goes to the router registered for it, beside the legs.

The calls share the reply budget fairly (`_plan`): a call within its share answers
whole, and a larger one answers the whole rows that fit, with the rest stored as a
handle its `cut.next` pages (`handles`), but for a call a router runs `without_handles`,
whose cut names no `next`. A `handle` request reads such a page from Loom's
store, never upstream, under the same rules. Each call carries a receipt over every row
it read, whatever its format and however many rows the reply carries.

A call that sends `reduce` stores every row it read as its handle and answers the groups
the plan asks for, reduced in Loom's store; a `handle` request with `reduce` reduces a
stored handle the same way. Neither reads the upstream again, and the groups share the
reply budget as rows do.
"""

from __future__ import annotations

import asyncio
import bisect
import difflib
import functools
import heapq
import itertools
import logging
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple, Protocol, cast

from server.auth import reach as auth_reach
from server.auth.context import current_auth
from server.code.domain import units
from server.core import instances, read_envelope
from server.core.background import bounded_gather, gather_or_cancel
from server.core.datetimes import utc_now
from server.core.errors import ValidationError
from server.core.logging_config import request_id_var
from server.core.naming import validate_namespace_name
from server.core.read_envelope import (
    LEG_CHARS,
    PAGE_MARGIN_CHARS,
    Applied,
    Cut,
    CutReason,
    LegCoverage,
    NextCall,
    ReplyBudget,
)
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.live.api.models import (
    PAGE_LIMIT_DEFAULT,
    LiveCallEstimate,
    LiveCallIn,
    LiveCallResult,
    LiveCallSource,
    LiveCallStats,
    LiveHandleRef,
    LiveQueryInput,
    LiveQueryOutput,
    LiveReceipt,
    ReducePlan,
)
from server.live.api.models_sources import RESERVED_NAMES
from server.live.app import broker, engines, handles, proven, registration_tiers, registrations
from server.live.app import sources as source_handlers
from server.live.app.handles import (
    HandleExpired,
    HandleMeta,
    HandleMissing,
    HandleOrigin,
    HandleOwner,
    HandleRef,
    HandleRows,
    ReduceAnswer,
    ReduceStopped,
)
from server.live.app.reach import LiveReach
from server.live.domain import cards as schema_cards
from server.live.domain import (
    digests,
    fairshare,
    formats,
    jsonrows,
    outcomes,
    receipts,
    reduce,
    schema_text,
    sqltext,
    suggest,
)
from server.live.domain import promql as promql_text
from server.live.domain.formats import Format
from server.live.domain.guard import GuardRefusal
from server.live.domain.leg_identity import PERSON_MODES
from server.live.domain.model import (
    NAME_PATTERN,
    OPERATION_PATTERN,
    JsonValue,
    Leg,
    LegResult,
    Operation,
    Registration,
    ResultTable,
    Runner,
    SourceRow,
    Spec,
    op_mode,
)
from server.live.domain.proven import proven_tables
from server.live.domain.spec import (
    Bound,
    ParamRefusal,
    RangeRefusal,
    bind,
    completeness,
    window_of,
)
from server.live.store import sources
from server.live.store import specs as spec_store
from server.memory.domain import prompt_fence
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# The end of a request's wait kept for assembling and sending its answer.
# not a setting: a share of the caller's deadline
PUBLICATION_RESERVE_S: Final = 0.25
# not a setting: the close matches one not_found call lists at most
SUGGESTIONS_MAX: Final = 5
# not a setting: how alike an address or title must be to a requested one to be listed
_SUGGEST_CUTOFF: Final = 0.4
# not a setting: the namespaces, and the registrations in them, close matches come from
_NAMESPACES_MAX: Final = 10_000
_HEADS_MAX: Final = 1_000  # not a setting: as above
# not a setting: the operations one requested address is ranked against, about; past it,
# those of the live sources whose address is most like the requested one's
_RANKED_OPS: Final = 512
# not a setting: the distinct addresses of one request that are ranked for close matches
_RANKINGS_MAX: Final = 4
# not a setting: the comparisons a ranking makes between two turns it gives the event loop
_YIELD_EVERY: Final = 256
# not a setting: the reach reads of the suggestions' namespaces at once
_REACH_READS: Final = 32
# The requested address a sentence repeats, at most.
_OP_CHARS: Final = 256
_OPERATION: Final = re.compile(OPERATION_PATTERN)
_NAME: Final = re.compile(NAME_PATTERN)
# not a setting: the trims of the previews after the first fit, each by what the reply is
# over; past them every preview is emptied
_TRIMS: Final = 3
# A handle id and expiry at least as long as any a store names, for the measure of the
# reply before its handles are stored (`_plan`).
_PLACEHOLDER_ID: Final = "lh_" + "z" * 10 + "_" + "0" * 32
_PLACEHOLDER_EXPIRY: Final = datetime(9999, 12, 31, 23, 59, 59, 999_999, tzinfo=UTC)
# The wait a reduce call whose rows were not stored asks for: the fleet cache's refresh,
# after which a replica that finished its migration is seen. A store refused for the
# org's handle bytes, or one that failed, answers the same wait: no shorter one is known
# to free those bytes or bring the store back.
_UNSTORED_RETRY_S: Final = int(instances.FLEET_CACHE_S)
# The call options a reduction leaves out, since it reads the whole result.
_WHOLE_ONLY: Final = ("max_rows", "fields", "estimate_only")
# Each reason a live source serves nothing for, and the sentence that names it with the
# source's `{name}`.
_NOT_SERVING: Final[Mapping[str, str]] = {
    "registration_refused": outcomes.REGISTRATION_REFUSED,
    "tier_mismatch": outcomes.TIER_MISMATCH,
    "credential": outcomes.CREDENTIAL_UNREADABLE,
}
# (org, namespace, source name, spec digest, engine, database)
_SpecTablesKey = tuple[str, str, str, str, str, str]
# Each approved spec's operations' tables, by registration, digest, engine and database.
# A digest names fixed text, so an entry never goes stale.
# not a setting: a memory bound
_OP_TABLES: TtlCache[_SpecTablesKey, Mapping[str, frozenset[str]]] = TtlCache(
    math.inf, name="live.spec_tables", maxsize=1_000
)
_OP_TABLES_READS: SingleFlight[_SpecTablesKey, Mapping[str, frozenset[str]]] = SingleFlight()


class CompositeRouter(Protocol):
    """Answers a call addressed to a reserved registration name in a namespace the caller
    reads (`resolve` admits it first, and refuses a call that sends `reduce`); judges an
    operation's audience itself and answers `not_found(...)` for a name it cannot serve or
    a caller it does not admit. It runs under its call's share of the reply budget, and
    `alone_chars()` answers what the reply around its entry holds when the call is sent
    alone."""

    async def __call__(
        self,
        org: str,
        namespace: str,
        name: str,
        call: LiveCallIn,
        reach: LiveReach,
        deadline: float,
    ) -> LiveCallResult: ...


_ROUTERS: dict[str, CompositeRouter] = {}


def register_router(name: str, router: CompositeRouter) -> None:
    """Route the calls whose registration segment is the reserved `name` to `router`. A
    name that is not reserved, or one already routed, raises ValueError."""
    if name not in RESERVED_NAMES:
        raise ValueError(f"{name} is not a reserved live source name")
    if name in _ROUTERS:
        raise ValueError(f"the live source name {name} is routed already")
    _ROUTERS[name] = router


# False inside `without_handles`.
_STORES_HANDLES: ContextVar[bool] = ContextVar("live_query_stores_handles", default=True)


@contextmanager
def without_handles() -> Iterator[None]:
    """`live.query` in the block stores no handle: a call cut to the reply budget answers
    the rows that fit with no `next`, as when the store fails. A router runs a call so
    when its answer may be left out of the reply after it ran, which would leave the
    handle stored and never shown."""
    token = _STORES_HANDLES.set(False)
    try:
        yield
    finally:
        _STORES_HANDLES.reset(token)


# Measures what `alone_chars` answers for the router `_route` runs.
_ALONE: ContextVar[Callable[[], int]] = ContextVar("live_query_alone_chars")


def alone_chars() -> int:
    """What the reply to the routed call being answered holds besides the call's own entry
    when the call is sent alone, as `live.query` measures what routed calls share
    (`_envelope_chars`): under the id its answer carries, with the request's `applied`. A
    router whose entry needs `n` characters names `alone_chars() + n` as the `reply_chars`
    that serves it. Only inside a router's call."""
    return _ALONE.get()()


@dataclass(frozen=True, slots=True)
class _Routed:
    router: CompositeRouter
    namespace: str
    # The name the call addresses under the reserved registration segment.
    name: str


@dataclass(frozen=True, slots=True)
class _Planned:
    """A call that runs: its leg, the source the caller reads, the address it sent, its
    parameters as bound, the call itself, its reduction, checked against the
    operation's columns, and for an ad hoc statement the source's row its refusal's
    rewrite reads."""

    leg: Leg
    source: LiveCallSource
    op: str
    bound: Bound
    call: LiveCallIn
    reduction: reduce.Plan | None = None
    row: SourceRow | None = None


_Plan = _Planned | _Routed | LiveCallResult


def not_found(call_id: str, op: str) -> LiveCallResult:
    """The one answer for an address that names nothing the caller can read, whether
    missing or in a namespace the caller does not read; `rewrite` is filled once for every
    such call of the request."""
    return LiveCallResult(
        id=call_id,
        op=op,
        status="not_found",
        reason="unknown_operation",
        rewrite={"operations": []},
    )


def parse_address(op: str) -> tuple[str, str, str] | None:
    """(namespace, live source, operation) of `<namespace>/<live source>/<operation>`;
    None when a part is empty or not a valid name of its kind."""
    parts = op.rsplit("/", 2)
    if len(parts) != 3 or not all(parts):
        return None
    namespace, name, operation = parts
    if not _NAME.fullmatch(name):
        return None
    if name not in RESERVED_NAMES and not _OPERATION.fullmatch(operation):
        return None
    if name in RESERVED_NAMES and not _NAME.fullmatch(operation):
        return None
    try:
        validate_namespace_name(namespace)
    except ValueError:
        return None
    return namespace, name, operation


def _source(reg: Registration, op: Operation | None = None) -> LiveCallSource:
    """The source a call reads, under the mode a call of `op` runs with (`op_mode`)."""
    return LiveCallSource(
        namespace=reg.namespace,
        name=reg.source_name,
        engine=reg.engine,
        credential_mode=op_mode(op, reg),
    )


def _refused(
    call_id: str,
    op: str,
    source: LiveCallSource | None,
    reason: str,
    rewrite: dict[str, Any],
    **extra: Any,
) -> LiveCallResult:
    return LiveCallResult(
        id=call_id, op=op, source=source, status="refused", reason=reason, rewrite=rewrite, **extra
    )


def _reach_unverified(call_id: str, op: str) -> LiveCallResult:
    return LiveCallResult(
        id=call_id,
        op=op,
        status="unavailable",
        reason="reach_unverified",
        rewrite={"text": outcomes.REACH_UNVERIFIED},
    )


def _unavailable(
    call_id: str, op: str, source: LiveCallSource, reason: str, **extra: Any
) -> LiveCallResult:
    """The answer of a call on `source` that serves nothing for `reason`, a key of
    `_NOT_SERVING`, as the broker's classify step answers its legs."""
    return LiveCallResult(
        id=call_id,
        op=op,
        source=source,
        status="unavailable",
        reason=reason,
        rewrite={"text": _NOT_SERVING[reason].format(name=source.name)},
        **extra,
    )


def _bind_refusal(
    call_id: str,
    call: LiveCallIn,
    source: LiveCallSource,
    op: Operation,
    r: ParamRefusal | RangeRefusal,
) -> LiveCallResult:
    if isinstance(r, RangeRefusal):
        text = outcomes.range_text(r.param, r.pair, r.max_range_s, r.requested_s)
        return _refused(
            call_id, call.address, source, r.reason, {"text": text, "params": [r.param, r.pair]}
        )
    text = outcomes.param_invalid_text(r.param, r.schema, r.value, [p.name for p in op.params])
    rewrite = {"param": r.param, "schema": r.schema, "value": r.value, "text": text}
    return _refused(call_id, call.address, source, r.reason, rewrite)


async def resolve(
    org: str, call: LiveCallIn, call_id: str, reach: LiveReach, max_age_s: float | None
) -> _Plan:
    """The call's leg, its router, or its answer without a run; nothing is sent upstream."""
    if call.op is None and call.promql is not None:
        return await _resolve_promql(org, call, call_id, reach)
    if call.op is None:
        return await _resolve_sql(org, call, call_id, reach)
    address = parse_address(call.op)
    if address is None:
        return not_found(call_id, call.op)
    namespace, name, operation = address
    if reach.org != org and not reach.unreadable:
        return not_found(call_id, call.op)
    admitted = await reach.admits(namespace, Role.VIEWER)
    if admitted is None:
        return _reach_unverified(call_id, call.op)
    if not admitted:
        return not_found(call_id, call.op)
    if name in RESERVED_NAMES:
        router = _ROUTERS.get(name)
        if router is None:
            return not_found(call_id, call.op)
        if call.reduce is not None:
            # A router answers rows: a plan it would not apply is refused, not ignored.
            rewrite: dict[str, Any] = {
                "param": "reduce",
                "schema": None,
                "value": None,
                "text": outcomes.REDUCE_ROUTED.format(name=name),
            }
            return _refused(call_id, call.op, None, "param_invalid", rewrite)
        return _Routed(router, namespace, operation)
    head = await registrations.head(org, namespace, name)
    if head is None:
        return not_found(call_id, call.op)
    adapter = engines.adapter(head.engine)
    if adapter is None or adapter.runner is None:
        return _unavailable(call_id, call.op, _source(head), "registration_refused")
    spec = await registrations.active_spec(head)
    op = spec.operations.get(operation) if spec is not None else None
    if op is None or await reach.audience_admits(namespace, op.audience) is not True:
        return not_found(call_id, call.op)
    source = _source(head, op)
    reduction = None
    if call.reduce is not None:
        if extra := next((f for f in _WHOLE_ONLY if getattr(call, f) not in (None, False)), None):
            rewrite = {
                "param": extra,
                "schema": None,
                "value": getattr(call, extra),
                "text": outcomes.reduce_whole_text(extra),
            }
            return _refused(call_id, call.op, source, "param_invalid", rewrite)
        reduction = reduction_of(call.reduce)
        checked = reduce.resolve(reduction, op.columns)
        if isinstance(checked, reduce.ReduceRefusal):
            return _refused(call_id, call.op, source, "param_invalid", _reduce_rewrite(checked))
    fields = tuple(dict.fromkeys(call.fields)) if call.fields else None
    columns = [c for c, _ in op.columns]
    if fields is not None and (unknown := next((f for f in fields if f not in columns), None)):
        rewrite = {
            "param": "fields",
            "schema": {"columns": columns},
            "value": unknown,
            "text": outcomes.field_invalid_text(unknown, columns),
        }
        return _refused(call_id, call.op, source, "param_invalid", rewrite)
    bound = bind(op, call.params, utc_now(), limits=head.limits)
    if not isinstance(bound, Bound):
        return _bind_refusal(call_id, call, source, op, bound)
    leg = Leg(
        id=call_id,
        registration=head,
        kind="op",
        runner=adapter.runner,
        operation=op,
        params=bound.values,
        max_rows=call.max_rows,
        fields=fields,
        named=True,
        max_age_s=max_age_s,
        estimate_only=call.estimate_only,
    )
    return _Planned(leg, source, call.op, bound, call, reduction)


def reduction_of(plan: ReducePlan) -> reduce.Plan:
    """A wire plan as the reduction reads it."""
    return reduce.Plan(
        group_by=tuple(plan.group_by),
        aggregates=tuple(reduce.Aggregate(a.fn, a.column) for a in plan.aggregates),
        order=tuple(reduce.Order(o.column, o.desc) for o in plan.order),
        limit=plan.limit,
    )


def _reduce_rewrite(r: reduce.ReduceRefusal) -> dict[str, Any]:
    """A refused reduction as `param_invalid` names it: where in the plan (`reduce.<path>`),
    the value sent, the column names the field may take and the sentence."""
    return {
        "param": "reduce" if r.field == "reduce" else f"reduce.{r.field}",
        "schema": {"columns": list(r.available)},
        "value": r.value,
        "text": r.sentence,
    }


# ---- ad hoc SQL and PromQL

# An ad hoc call binds no parameters: its receipt and handle name the digest of none.
_NO_PARAMS_DIGEST: Final = digests.params_digest({})


def parse_source(source: str) -> tuple[str, str] | None:
    """(namespace, live source) of `<namespace>/<live source>`; None when a part is empty,
    not a valid name of its kind, or a reserved name."""
    namespace, _, name = source.rpartition("/")
    if not namespace or not _NAME.fullmatch(name) or name in RESERVED_NAMES:
        return None
    try:
        validate_namespace_name(namespace)
    except ValueError:
        return None
    return namespace, name


@dataclass(frozen=True, slots=True)
class _AdhocSource:
    """The live source an ad hoc call reads: its row and registration, the source as the
    call's answer names it, and what runs its text; `runner` None when ad hoc text is
    off on it."""

    row: SourceRow
    reg: Registration
    source: LiveCallSource
    runner: Runner | None


async def _adhoc_source(
    org: str,
    call: LiveCallIn,
    call_id: str,
    reach: LiveReach,
    text_field: str,
    adhoc: Mapping[str, Any],
) -> _AdhocSource | LiveCallResult:
    """The live source of an ad hoc call that sends `text_field`, or its answer with
    nothing sent: a source the caller cannot read answered as a missing operation, one
    whose engine takes other text (`param_invalid`), one held for its environment tier
    (`tier_mismatch`) and one that is not ready, the last three carrying `adhoc`."""
    address = call.address
    parsed = parse_source(address)
    if parsed is None or (reach.org != org and not reach.unreadable):
        return not_found(call_id, address)
    namespace, name = parsed
    admitted = await reach.admits(namespace, Role.VIEWER)
    if admitted is None:
        return _reach_unverified(call_id, address)
    row = await registrations.row(org, namespace, name) if admitted else None
    if row is None or row.deleted:
        return not_found(call_id, address)
    reg = row.registration()
    source = _source(reg)
    # An engine this build does not serve runs no ad hoc text: it reads as off below.
    adapter = engines.adapter(reg.engine)
    if adapter is not None and adapter.adhoc_field != text_field:
        text = outcomes.engine_text(text_field, reg.engine, adapter.adhoc_field)
        rewrite = {"param": text_field, "schema": None, "value": None, "text": text}
        return _refused(call_id, address, source, "param_invalid", rewrite, **adhoc)
    if registration_tiers.held(reg):
        return _unavailable(call_id, address, source, "tier_mismatch", **adhoc)
    if registrations.serving_state(reg, utc_now())[0] != "ready":
        return _unavailable(call_id, address, source, "registration_refused", **adhoc)
    runner = adapter.adhoc_runner if adapter is not None else None
    return _AdhocSource(row, reg, source, runner if source_handlers.ad_hoc_allowed(row) else None)


def _adhoc_fields(text: str) -> dict[str, Any]:
    """What an ad hoc call's refusal carries: `generated`, and the digest of the text
    the call wrote."""
    return {"generated": True, "statement_digest": digests.statement_digest(text)}


async def _resolve_sql(org: str, call: LiveCallIn, call_id: str, reach: LiveReach) -> _Plan:
    """An ad hoc call's leg, or its answer with nothing sent: `params`, `fields` or
    `reduce` refused, a source the caller cannot read, of another engine or not ready
    (`_adhoc_source`), one whose ad hoc SQL is off (`sql_disabled`), and a statement whose
    text breaks a guard rule or whose DESCRIBE or SHOW names a table the source does not
    allow (`sql_refused`)."""
    address, sql = call.address, call.sql or ""
    adhoc = _adhoc_fields(sql)
    for name in ("params", "fields", "reduce"):
        if getattr(call, name):
            text = outcomes.adhoc_field_text(name)
            rewrite = {"param": name, "schema": None, "value": None, "text": text}
            return _refused(call_id, address, None, "param_invalid", rewrite, **adhoc)
    found = await _adhoc_source(org, call, call_id, reach, "sql", adhoc)
    if isinstance(found, LiveCallResult):
        return found
    row, reg, source = found.row, found.reg, found.source
    dialect = engines.dialect_of(reg.engine)
    if found.runner is None:
        named = await asyncio.to_thread(_named, sql, row.database, dialect)
        rewrite = await suggestion_rewrite(row, named, reach, None)
        return _refused(call_id, address, source, "sql_disabled", rewrite, **adhoc)
    checked = await asyncio.to_thread(_checked, sql, row, dialect)
    if not isinstance(checked, sqltext.Lexed):
        refusal, named = checked
        _log_refusal(refusal, reg)
        rewrite = await suggestion_rewrite(row, named, reach, refusal)
        return _refused(call_id, address, source, "sql_refused", rewrite, **adhoc)
    leg = Leg(
        id=call_id,
        registration=reg,
        kind="sql",
        runner=found.runner,
        statement=sql,
        lexed=checked,
        max_rows=call.max_rows,
        named=True,
        estimate_only=call.estimate_only,
    )
    bound = Bound(values={}, resolved={}, digest=_NO_PARAMS_DIGEST)
    return _Planned(leg, source, address, bound, call, row=row)


# The leg kinds of a call that sent its own text: SQL or PromQL.
_ADHOC_KINDS: Final = frozenset({"sql", "promql"})


async def _resolve_promql(org: str, call: LiveCallIn, call_id: str, reach: LiveReach) -> _Plan:
    """An ad hoc PromQL call's leg, or its answer with nothing sent: `fields` or `reduce`
    refused, a source the caller cannot read, of another engine or not ready
    (`_adhoc_source`), one whose ad hoc queries are off (`sql_disabled`), parameters that
    do not bind through the fixed range or instant schema, and a query whose selectors or
    ranges cannot be read or that is too long with the live source's matchers
    (`sql_refused`). The query is read here, once and off the event loop: the leg's
    statement is the query with the matchers, which the runner sends, and its ranges are
    the ones the query holds, which the runner checks. A refusal carries the digest of
    the query as the call wrote it; a run, that of the query it sent."""
    address, text = call.address, call.promql or ""
    adhoc = _adhoc_fields(text)
    for name in ("fields", "reduce"):
        if getattr(call, name):
            text_of = outcomes.promql_field_text(name)
            rewrite = {"param": name, "schema": None, "value": None, "text": text_of}
            return _refused(call_id, address, None, "param_invalid", rewrite, **adhoc)
    found = await _adhoc_source(org, call, call_id, reach, "promql", adhoc)
    if isinstance(found, LiveCallResult):
        return found
    row, reg, source = found.row, found.reg, found.source
    if found.runner is None:
        named = await asyncio.to_thread(suggest.asked, text, (), "")
        rewrite = await suggestion_rewrite(row, named, reach, None, text=outcomes.PROMQL_DISABLED)
        return _refused(call_id, address, source, "sql_disabled", rewrite, **adhoc)
    fixed = promql_text.adhoc_operation(call.params, reg.limits)
    bound = bind(fixed, call.params, utc_now(), limits=reg.limits)
    if not isinstance(bound, Bound):
        refused = _bind_refusal(call_id, call, source, fixed, bound)
        return refused.model_copy(update=adhoc)
    matchers = engines.promql.options_of(row.engine_json).enforced_matchers
    try:
        injected = await asyncio.to_thread(promql_text.inject, text, matchers)
    except promql_text.PromqlUnreadable as e:
        log.info(
            "live ad hoc query refused: %s, source %s, request %s",
            e.rule,
            reg.source_id,
            request_id_var.get() or "",
        )
        named = await asyncio.to_thread(suggest.asked, text, (), "")
        rewrite = await suggestion_rewrite(
            row, named, reach, None, text=outcomes.PROMQL_UNREADABLE[e.rule], rule=e.rule
        )
        return _refused(call_id, address, source, "sql_refused", rewrite, **adhoc)
    leg = Leg(
        id=call_id,
        registration=reg,
        kind="promql",
        runner=found.runner,
        params=bound.values,
        statement=injected.text,
        ranges=injected.ranges,
        max_rows=call.max_rows,
        named=True,
        estimate_only=call.estimate_only,
    )
    return _Planned(leg, source, address, bound, call, row=row)


# Each reads the statement once, in Python, so a call runs it off the event loop: a
# statement near its bound takes tens of milliseconds.


def _named(sql: str, database: str, dialect: sqltext.Dialect) -> suggest.Asked:
    """What `sql` names, for a refusal's suggestions."""
    return suggest.asked(sql, sqltext.lex_or_empty(sql, dialect), database, dialect)


def _checked(
    sql: str, row: SourceRow, dialect: sqltext.Dialect
) -> sqltext.Lexed | tuple[GuardRefusal, suggest.Asked]:
    """`sql` as the guard's text rules pass it in the engine's `dialect`, else the rule it
    breaks, a DESCRIBE or SHOW of a table the source does not allow included, and what it
    names."""
    tokens = sqltext.lex(sql, dialect)
    lexed = sqltext.check(sql, tokens, dialect)
    if isinstance(lexed, GuardRefusal):
        refusal = lexed
    elif lexed.target is None or sqltext.qualify(lexed.target, row.database) in row.objects:
        return lexed
    else:
        refusal = GuardRefusal("table_not_allowed", lexed.target)
    held = () if isinstance(tokens, GuardRefusal) else tokens
    return refusal, suggest.asked(sql, held, row.database, dialect)


def _log_refusal(refusal: GuardRefusal, reg: Registration) -> None:
    """An ad hoc refusal's log line: its rule and ids, never the statement."""
    log.info(
        "live ad hoc statement refused: %s, source %s, request %s",
        refusal.rule,
        reg.source_id,
        request_id_var.get() or "",
    )


async def _operation_tables(row: SourceRow, spec: Spec) -> Mapping[str, frozenset[str]]:
    """The tables each operation of `spec`, the approved spec of `row`, reads, by id
    (`suggest.operation_tables`): read off the event loop once per digest, engine and
    database, as an ad hoc statement is, however many refusals ask."""
    key = (row.org, row.namespace, row.source_name, spec.digest, row.engine, row.database)
    if (hit := _OP_TABLES.get(key)) is not None:
        return hit
    ops = tuple(spec.operations.values())
    dialect = engines.dialect_of(row.engine)

    async def read() -> Mapping[str, frozenset[str]]:
        found = await asyncio.to_thread(suggest.operation_tables, ops, row.database, dialect)
        _OP_TABLES.put(key, found)
        return found

    return await _OP_TABLES_READS.run(key, read)


async def suggestion_rewrite(
    row: SourceRow,
    named: suggest.Asked,
    reach: LiveReach,
    refusal: GuardRefusal | None,
    *,
    text: str | None = None,
    rule: str | None = None,
) -> dict[str, Any]:
    """The `rewrite` of an ad hoc call refused `sql_disabled` (`refusal` None) or
    `sql_refused`, or with its own sentence and rule (`text`, `rule`: an ad hoc PromQL
    call's): the rule's sentence and name, the source's operations the caller's
    audience admits that best match what the statement names (`suggest.rank_operations`),
    for `sql_refused` the proven queries of a ClickHouse source over the source's tables
    the statement names (`proven.examples`), and an excerpt of the schema of the tables it
    most likely meant, each naming its schema card, within `suggest.REWRITE_MAX_CHARS`.
    Operations and proven queries are best effort: a store that fails while operations are
    read leaves the sentence, which then never says none is open to the caller, and the
    excerpt. The proven queries and the spec are read together, and the records of those
    the bound leaves listed are served (`proven.note_served`)."""
    reg = row.registration()
    refused = refusal is not None or rule is not None

    async def proven_queries() -> list[proven.Offer]:
        if refusal is None or row.engine != "clickhouse":
            return []
        return await proven.examples(row, proven_tables(named.tables, row.objects))

    offered, (spec, read) = await asyncio.gather(proven_queries(), _suggested_spec(reg))
    ops = [
        op
        for op in (spec.operations.values() if spec is not None else ())
        if await reach.audience_admits(row.namespace, op.audience) is True
    ]
    op_tables = await _operation_tables(row, spec) if spec is not None and ops else {}
    ranked = suggest.rank_operations(named, ops, op_tables)[: suggest.OPERATIONS_MAX]
    if text is not None:
        sentence = text
    elif refusal is None:
        sentence = outcomes.SQL_DISABLED
    else:
        sentence = outcomes.guard_text(
            refusal.rule,
            subject=refusal.subject,
            pos=refusal.pos,
            column=refusal.column,
            allowed=row.objects,
        )
    if read and not ranked:
        sentence += outcomes.NO_OPERATION_OPEN
    first = op_tables[ranked[0].id] if ranked else ()
    tables = suggest.excerpt_tables(named, first, row.objects)
    described = {o.object: o for o in schema_text.objects_from_json(row.objects_json)}
    prefix = f"{row.namespace}/{row.source_name}"
    rewrite = suggest.bounded_rewrite(
        {"text": sentence, "rule": rule or (refusal.rule if refusal is not None else None)},
        [_suggestion(f"{prefix}/{op.id}", op) for op in ranked],
        [described[t] for t in tables if t in described],
        {t: schema_cards.card_address(row.source_name, t) for t in tables},
        [q.model_dump(mode="json") for _, q in offered] if refused else None,
    )
    proven.note_served(row, offered, rewrite)
    return rewrite


async def _suggested_spec(reg: Registration) -> tuple[Spec | None, bool]:
    """The source's active spec for a refusal's suggestions, and whether it was read: a
    store that fails is logged and answers (None, False), and the refusal stands."""
    try:
        return await registrations.active_spec(reg), True
    except Exception as e:  # noqa: BLE001 — suggestions are best effort; the refusal stands
        log.warning("live ad hoc suggestions unread: %s", type(e).__name__)
        return None, False


async def _route(
    org: str,
    p: _Routed,
    call: LiveCallIn,
    reach: LiveReach,
    deadline: float,
    share: int | None,
    alone: Callable[[], int],
) -> LiveCallResult:
    token = _ALONE.set(alone)
    try:
        with read_envelope.budget_share(share):
            return await p.router(org, p.namespace, p.name, call, reach, deadline)
    finally:
        _ALONE.reset(token)


def _deadline_s(deadline_ms: int | None, applied: list[Applied]) -> float:
    """The request's wait: `deadline_ms`, at most `live_query_deadline_max_s` (a lowered
    one named in `applied`), or `live_query_deadline_s` when unset."""
    if deadline_ms is None:
        return settings.live_query_deadline_s
    ceiling = settings.live_query_deadline_max_s
    if deadline_ms / 1000 > ceiling:
        applied.append(
            Applied(
                field="deadline_ms",
                requested=deadline_ms,
                served=int(ceiling * 1000),
                setting="live_query_deadline_max_s",
            )
        )
        return ceiling
    return deadline_ms / 1000


def _handle_ttl_s(requested: int | None, applied: list[Applied]) -> float:
    """How long a handle this request stores lives: `handle_ttl_s`, at most
    `live_handle_ttl_s` (a longer one named in `applied`), or that setting when unset."""
    ceiling = settings.live_handle_ttl_s
    if requested is None:
        return ceiling
    if requested > ceiling:
        applied.append(
            Applied(
                field="handle_ttl_s",
                requested=requested,
                served=ceiling,
                setting="live_handle_ttl_s",
            )
        )
        return ceiling
    return requested


def _envelope_chars(
    request_id: str,
    ids: Sequence[str],
    calls: Sequence[LiveCallIn],
    applied: list[Applied],
    budget: ReplyBudget,
) -> int:
    """The reply with every call as its `not_found` answer and no rows, measured as the
    reply is fitted (`_measure`), with the room a page keeps (`_margin`): what routed
    calls share is what this leaves of the budget."""
    empty = [not_found(ids[i], c.address) for i, c in enumerate(calls)]
    out = LiveQueryOutput(
        request_id=request_id,
        calls=empty,
        applied=applied,
        coverage=_coverage(empty),
        truncated=True,
    )
    return _measure(out, budget) + _margin(budget)


async def handle_live_query(input: LiveQueryInput) -> LiveQueryOutput:
    request_id = request_id_var.get() or uuid.uuid4().hex
    if input.handle is not None:
        # The page's rows are held under this request's lease until the handler returns.
        with broker.result_lease():
            if input.reduce is not None:
                return await _handle_reduce(input, input.handle, input.reduce, request_id)
            return await _handle_page(input, input.handle, request_id)
    requested = input.calls or []
    cap = settings.live_query_max_calls
    if len(requested) > cap:
        raise ValidationError(
            f"a live.query request holds at most {cap} calls",
            reason="limit_exceeded",
            setting="live_query_max_calls",
            limit=cap,
        )
    applied: list[Applied] = []
    deadline = time.monotonic() + _deadline_s(input.deadline_ms, applied) - PUBLICATION_RESERVE_S
    ttl_s = _handle_ttl_s(input.handle_ttl_s, applied)
    reach = broker.request_reach(current_auth())
    ids = [c.id or f"c{i}" for i, c in enumerate(requested)]
    budget = read_envelope.current_budget()
    chars = budget.chars
    # The rows every call reads are held under this request's lease until the handler
    # returns.
    with broker.result_lease():
        plans = await asyncio.gather(
            *(
                resolve(input.org, c, ids[i], reach, input.max_age_s)
                for i, c in enumerate(requested)
            )
        )
        legs = [p.leg for p in plans if isinstance(p, _Planned)]
        routed = [(i, p) for i, p in enumerate(plans) if isinstance(p, _Routed)]
        share = (
            None
            if chars is None or not routed
            else max(0, chars - _envelope_chars(request_id, ids, requested, applied, budget))
            // len(requested)
        )
        # The first error cancels the legs and the other routers, and escapes once they
        # stopped, inside the lease.
        got = await gather_or_cancel(
            broker.run(legs, deadline, reach),
            *(
                _route(
                    input.org,
                    p,
                    requested[i],
                    reach,
                    deadline,
                    share,
                    functools.partial(
                        _envelope_chars, request_id, [ids[i]], [requested[i]], applied, budget
                    ),
                )
                for i, p in routed
            ),
        )
        leg_results = cast(list[LegResult], got[0])
        routed_results = dict(
            zip((i for i, _ in routed), cast(list[LiveCallResult], got[1:]), strict=True)
        )
        calls, done = await _assemble(plans, ids, iter(leg_results), routed_results, reach)
        owner = handles.owner_of(reach)
        calls, done = await _reductions(
            input.org, plans, calls, done, reach, owner, ttl_s, deadline
        )
        calls = await _render_not_found(input.org, calls, reach)
        out = LiveQueryOutput(request_id=request_id, calls=calls, applied=applied)
        stores = _STORES_HANDLES.get()
        fitted = await _plan(
            out,
            done,
            budget,
            store=(lambda cut: _store_handles(input.org, cut, owner, ttl_s)) if stores else None,
        )
        # Each leg at its call's place in the request: a call's id is the caller's label,
        # which another call's, or an automatic `c<i>`, can equal.
        placed = [i for i, p in enumerate(plans) if isinstance(p, _Planned)]
        fitted._live_legs = _served_legs(list(zip(placed, leg_results, strict=True)), done)
        return fitted


def _served_legs(
    legs: Sequence[tuple[int, LegResult]], done: Sequence[_Done]
) -> tuple[LegResult, ...]:
    """The legs the answer served from, for its read receipts, each with its call's place
    in the request (`_Done.at`): the leg of each call whose answer holds what it read
    (`done`, the calls the planner filled in), less one the reply budget refused
    (`reply_budget_too_small`). A call that answers none of its rows drops its leg: a
    reduction whose rows could not be stored (`unavailable: budget`), whose handle was
    gone (`not_found: handle_not_found`) or whose statement stopped. A call whose reply
    carries its first `inline` rows, the rest stored in a handle for its `next`, keeps
    every row its leg read: the handle holds them for this caller alone, and a page read
    or a reduction of it runs no leg and writes no receipt. A cut whose rows could not be
    stored keeps its first `inline` rows alone (`_first_rows`), as a reply cut of
    `search.query`'s live list does; a reduction's groups stand for every row its leg
    read. A leg that answered nothing writes no receipt either (`live_receipt_items`)."""
    filled = {d.at: d for d in done if d.refusal is None}
    served: list[LegResult] = []
    for at, leg in legs:
        d = filled.get(at)
        if d is None:
            continue
        whole = d.reduced is not None or d.handle is not None
        served.append(leg if whole else _first_rows(leg, d.table, d.inline))
    return tuple(served)


def _first_rows(leg: LegResult, table: ResultTable, n: int) -> LegResult:
    """`leg` serving only the first `n` rows of `table`, the rows it read, counting them
    and their bytes as the leg counted them (`ResultTable.sizes`), and the hits of those
    rows where it names one for each row; `leg` itself when `n` covers them."""
    rows = len(table.rows)
    if n >= rows:
        return leg
    locators = leg.locators[:n] if len(leg.locators) == rows else leg.locators
    return replace(leg, rows=n, bytes=sum(table.sizes[:n]), locators=locators)


# ---- answers


@dataclass(slots=True, eq=False)
class _Done:
    """A call that read rows, as the planner shares the reply budget by them."""

    # The call's position in the answer, and its answer without rows.
    at: int
    base: LiveCallResult
    table: ResultTable
    fmt: Format
    receipt: LiveReceipt | None = None
    # The namespace its rows were read in, and what a cut stores beside them; None for a
    # page read, which stores nothing.
    namespace: str = ""
    origin: HandleOrigin | None = None
    tried: bool = False
    # The handle `next` pages (a page read's own, or the one stored for a cut) and the
    # rows it holds, when known.
    handle_id: str = ""
    handle: LiveHandleRef | None = None
    held: int | None = None
    # The first row's position in the handle, whether rows past `table` are stored, what
    # a cut before them names, and the rows a `next` asks for at most.
    offset: int = 0
    more: bool = False
    more_reason: CutReason = "limit"
    page_limit: int = PAGE_LIMIT_DEFAULT
    # The call's max_rows stopped the read, or a reduction's limit its groups: a cut
    # whose next is `widen`.
    capped: bool = False
    widen: NextCall | None = None
    # The total the answer gives in place of `table`'s, and whether it is exact: a
    # reduction's input rows, or the rows an engine's own cut counted past those it
    # returned. A reduction's input handle, which the answer names whatever its cut.
    totals: tuple[int, bool] | None = None
    reduced: LiveHandleRef | None = None
    constants: dict[str, JsonValue] = field(default_factory=dict)
    # prefix[k]: the characters the first k rows add to the reply.
    prefix: list[int] = field(default_factory=lambda: [0])
    inline: int = 0
    refusal: dict[str, Any] | None = None


# Stores the rows of cut calls, a ref for each; None for rows not stored.
_Store = Callable[[Sequence[_Done]], Awaitable[Sequence[HandleRef | None]]]


async def _assemble(
    plans: Sequence[_Plan],
    ids: Sequence[str],
    leg_results: Iterator[LegResult],
    routed: Mapping[int, LiveCallResult],
    reach: LiveReach,
) -> tuple[list[LiveCallResult], list[_Done]]:
    """Every call's answer in request order, a routed call's under the call's own id, and
    the calls that read rows, which the planner fills in."""
    out: list[LiveCallResult] = []
    done: list[_Done] = []
    for i, plan in enumerate(plans):
        if isinstance(plan, LiveCallResult):
            out.append(plan)
        elif isinstance(plan, _Routed):
            out.append(routed[i].model_copy(update={"id": ids[i]}))
        else:
            r = next(leg_results)
            out.append(await _answer(plan, r, reach))
            if r.table is not None:
                done.append(_read(i, plan, r, r.table, out[-1]))
    return out, done


def _stats(r: LegResult) -> LiveCallStats | None:
    if r.stats is None:
        return None
    return LiveCallStats(
        elapsed_ms=r.stats.elapsed_ms,
        upstream_calls=r.stats.upstream_calls,
        rows_read=r.stats.rows_read,
        bytes_read=r.stats.bytes_read,
        cancel_confirmed=r.stats.cancel_confirmed,
    )


def _estimate(r: LegResult) -> LiveCallEstimate | None:
    e = r.estimate
    if e is None:
        return None
    return LiveCallEstimate(
        rows=e.rows,
        marks=e.marks,
        parts=e.parts,
        ceiling=e.ceiling,
        estimable=e.estimable,
        counts_withheld=e.counts_withheld,
        points=e.points,
    )


async def _answer(plan: _Planned, r: LegResult, reach: LiveReach) -> LiveCallResult:
    """A leg's result as its call's answer, without its rows. An answered window that
    ends inside the operation's ingestion lag is provisional, as of the leg's own read (a
    cached result's read included), and one that read no rows carries the empty-window
    hint. An ad hoc answer is marked `generated` with its statement's digest, and a
    statement the guard refused carries its rewrite."""
    leg = plan.leg
    if r.state == "not_found":
        return not_found(leg.id, plan.op)
    if r.state == "unavailable" and r.reason == "reach_unverified":
        return _reach_unverified(leg.id, plan.op)
    rewrite = _rewrite(leg.registration.source_name, r)
    if rewrite is not None and rewrite.get("class") == "unknown_identifier":
        rewrite = await _drifted(leg.registration, plan.row, rewrite)
    adhoc = leg.kind in _ADHOC_KINDS
    if adhoc and r.reason == "sql_refused" and plan.row is not None and leg.lexed is not None:
        refusal = GuardRefusal.of_detail(r.detail)
        _log_refusal(refusal, leg.registration)
        named = await asyncio.to_thread(
            suggest.asked,
            leg.lexed.statement,
            leg.lexed.tokens,
            plan.row.database,
            engines.dialect_of(leg.registration.engine),
        )
        rewrite = await suggestion_rewrite(plan.row, named, reach, refusal)
    answer = LiveCallResult(
        id=leg.id,
        op=plan.op,
        source=plan.source,
        status="ok" if r.state == "searched" else r.state,
        reason=r.reason,
        retry_after_s=r.retry_after_s,
        as_of=r.as_of if r.table is not None else None,
        stats=_stats(r),
        estimate=_estimate(r),
        operation_digest=r.digest if r.table is not None and not adhoc else None,
        rewrite=rewrite,
        generated=adhoc,
        statement_digest=r.digest if adhoc else None,
    )
    op = leg.operation
    if r.table is None or op is None:
        return answer
    update: dict[str, Any] = {}
    if r.as_of is not None and r.state in ("searched", "partial"):
        update["complete_through"], update["provisional"] = completeness(op, leg.params, r.as_of)
    if not r.table.rows and r.state == "searched" and window_of(op) is not None:
        update["hint"] = outcomes.EMPTY_WINDOW
    return answer.model_copy(update=update)


def _read(at: int, plan: _Planned, r: LegResult, table: ResultTable, base: LiveCallResult) -> _Done:
    """A call that read rows: its receipt over every row read, and what a cut stores. An
    ad hoc call binds no parameters, so its receipt names the digest of the statement it
    sent in their place: two statements that answer the same rows have two receipts. Its
    handle stores neither its statement nor its digest, so it names no call that makes it
    again. An engine's own cut (a series cap) counts rows it never returned: the call
    answers that total, and its handle stores the rows it holds as its total, so a page
    counts no row past them."""
    leg, bound, call = plan.leg, plan.bound, plan.call
    reg = leg.registration
    adhoc = leg.kind in _ADHOC_KINDS
    receipted = r.digest if adhoc else bound.digest
    digest = receipts.result_digest_of(plan.op, receipted, table.columns, table.rows_sha256)
    totals = None
    if table.total_exact and table.total > len(table.rows):
        totals = (table.total, True)
        table = replace(table, total=len(table.rows))
    return _Done(
        at=at,
        base=base,
        table=table,
        fmt=call.format,
        receipt=LiveReceipt(
            digest=digest,
            op=plan.op,
            params=bound.resolved,
            params_digest=receipted,
            rows=len(table.rows),
        ),
        namespace=reg.namespace,
        origin=HandleOrigin(
            source_id=reg.source_id,
            source_name=reg.source_name,
            op_address=plan.op,
            digest="" if adhoc else r.digest,
            params_digest=bound.digest,
            audience=leg.operation.audience if leg.operation is not None else (),
            call=None
            if adhoc
            else call.model_dump(mode="json", exclude={"id"}, exclude_defaults=True),
        ),
        held=len(table.rows),
        capped=r.state == "searched" and leg.max_rows is not None and not table.total_exact,
        totals=totals,
    )


def _rows_of(d: _Done) -> HandleRows:
    """Every row a call read, as its handle stores them."""
    assert d.origin is not None
    return HandleRows(
        rows_by_namespace={d.namespace: d.table.rows},
        columns=d.table.columns,
        origin=d.origin,
        rows_total=d.table.total,
        total_exact=d.table.total_exact,
        sizes=d.table.sizes,
    )


async def _store_handles(
    org: str,
    cut: Sequence[_Done],
    owner: HandleOwner,
    ttl_s: float,
    *,
    until: datetime | None = None,
) -> Sequence[HandleRef | None]:
    """Store every row each call read, a cut call's preview too, so its handle pages the
    whole result in order, for `ttl_s` and never past `until`. A store that fails answers
    no handle for any of them: a cut call then names no `next` and a reduce call answers
    `unavailable`, never failing the reply."""
    results = [_rows_of(d) for d in cut]
    try:
        return await handles.store(org, results, owner=owner, ttl_s=ttl_s, until=until)
    except Exception as e:  # noqa: BLE001 — an unstored handle drops the continuation, never the reply
        log.warning("live.query handle unstored: %s", type(e).__name__)
        degradations.partial("live.query", "live_handle_unstored", e)
        return [None] * len(cut)


async def _store_cuts(done: Sequence[_Done], store: _Store | None) -> None:
    """Store the rows of every cut call not stored yet, all at once; a call is tried
    once."""
    if store is None:
        return
    cut = [
        d
        for d in done
        if d.origin is not None
        and not d.tried
        and d.refusal is None
        and d.inline < len(d.table.rows)
    ]
    if not cut:
        return
    for d in cut:
        d.tried = True
    for d, ref in zip(cut, await store(cut), strict=True):
        if ref is not None:
            d.handle_id, d.handle = ref.handle_id, _handle_ref(ref)


def _handle_ref(ref: HandleRef) -> LiveHandleRef:
    return LiveHandleRef(
        id=ref.handle_id,
        expires_at=ref.expires_at,
        bytes=ref.bytes,
        rows_total=ref.rows_total if ref.total_exact else None,
        rows_total_at_least=None if ref.total_exact else ref.rows_total,
    )


def _placeholder_ref(table: ResultTable) -> LiveHandleRef:
    """The handle a store of `table` answers, with the longest id and expiry."""
    stored = handles.stored_bytes(table.sizes)
    ref = HandleRef(_PLACEHOLDER_ID, _PLACEHOLDER_EXPIRY, table.total, table.total_exact, stored)
    return _handle_ref(ref)


async def _plan(
    out: LiveQueryOutput, done: Sequence[_Done], budget: ReplyBudget, *, store: _Store | None
) -> LiveQueryOutput:
    """`out` with each call that read rows filled in, fitted to the reply budget.

    A call's need is what its rows add to the reply, from the sizes measured as they were
    read and, for a reply sent fenced, what the fence adds to each (`_add_fences`). The
    reply with no rows at all (the skeleton) is measured once, with each call that can
    store its rows answered as a cut whose handle and `next` are as long as any it is
    given, so the cuts never take the reply past the budget, and with the line that says
    what the fences mean when a row a reply can hold is fenced or holds a marker
    (`_needs_note`). A refusal's least budget counts that line too when a row a reply of
    that least can hold needs it, so the least serves the call's first row; a call that
    answers whole leaves that room unused. What the skeleton leaves is shared by
    `fairshare.allocate`. A call within its share answers whole; another answers the
    whole rows that fit its share, found by bisection, and `store` keeps all its rows for
    its `next`. A call whose first row needs more than all that is left answers
    `reply_budget_too_small`, and its share goes to the others. The filled reply is
    measured again, and what it is over taken from the largest previews; a routed call
    arrives fitted to its own share and is never cut."""
    reason = budget.cut_reason
    for d in done:
        if d.fmt == "table":
            d.constants = await asyncio.to_thread(formats.constants_of, d.table)
    if budget.chars is None:
        # No budget, as over HTTP with no reply_chars: whole, as live_result_max_bytes read it.
        for d in done:
            d.inline = len(d.table.rows)
        return await asyncio.to_thread(_fill, out, done, reason)
    for d in done:
        if d.fmt == "csv":
            sizes = await asyncio.to_thread(formats.row_sizes, d.table, d.fmt, d.constants)
        else:
            sizes = formats.row_sizes(d.table, d.fmt, d.constants)
        d.prefix = list(itertools.accumulate(sizes, initial=0))
    noted = False
    if budget.fences_copied_text:
        # A csv text names no class, so the transport sends it as written.
        if sent := [d for d in done if d.fmt != "csv"]:
            noted = await asyncio.to_thread(_add_fences, sent, budget.chars)
        # A row the fence leaves as written can still hold a marker, a csv cell's too.
        noted = noted or await asyncio.to_thread(_needs_note, done, budget.chars, fence=False)
    # The transport names what set every budget it binds; one that names nothing is the
    # call's, never a planner that raises.
    bound_by = budget.bound_by or "call"
    skeleton = _measure(
        _fill(out, done, reason, placeholder=store is not None), budget, noted=noted
    ) + _margin(budget)
    available = max(0, budget.chars - skeleton)
    for d in done:
        first = d.prefix[1] if len(d.prefix) > 1 else 0
        if first > available:
            least = skeleton + first
            # Sent back at `least`, the reply reaches rows this one did not, and a fenced
            # cell or a marker among them adds the line on the markers to the skeleton.
            if budget.fences_copied_text and not noted:
                if await asyncio.to_thread(_needs_note, done, least, fence=True):
                    least += units.NOTE_LINE_CHARS
            d.refusal = {
                "min_reply_chars": least,
                "bound_by": bound_by,
                "text": outcomes.REPLY_BUDGET_TOO_SMALL.format(
                    min_reply_chars=least, bound_by=bound_by
                ),
            }
    shares = fairshare.allocate([0 if d.refusal else d.prefix[-1] for d in done], available)
    for d, share in zip(done, shares, strict=True):
        if d.refusal is None:
            d.inline = bisect.bisect_right(d.prefix, share) - 1
    await _store_cuts(done, store)
    fitted = _fill(out, done, reason)
    over = _measure(fitted, budget) + _margin(budget) - budget.chars
    for _ in range(_TRIMS):
        if over <= 0:
            return fitted
        if not _trim(done, over):
            return fitted  # only routed calls or refusals hold what is over
        await _store_cuts(done, store)
        fitted = _fill(out, done, reason)
        over = _measure(fitted, budget) + _margin(budget) - budget.chars
    if over > 0:
        for d in done:
            d.inline = 0
        await _store_cuts(done, store)
        fitted = _fill(out, done, reason)
    return fitted


def _trim(done: Sequence[_Done], over: int) -> bool:
    """Take `over` characters of rows from the previews, the largest first, a whole row
    at a time; False when no call holds a row."""
    previews = sorted((d for d in done if d.inline), key=lambda d: -d.prefix[d.inline])
    for d in previews:
        if over <= 0:
            break
        held = d.prefix[d.inline]
        d.inline = max(0, bisect.bisect_right(d.prefix, held - over) - 1)
        over -= held - d.prefix[d.inline]
    return bool(previews)


def _measure(out: LiveQueryOutput, budget: ReplyBudget, *, noted: bool = False) -> int:
    """The reply by `units.reply_chars`, which is MCP's measure and bounds HTTP's: as
    dumped, which MCP's sent form only shortens, with what the transport adds after the
    handler. Over MCP that is what `ReplyBudget.sent_adds` writes from the request, each
    cut call's `next` as the listing names it (through `loom_op` 34 characters longer
    than its dump), the audience echoed, the keys the op does not read and the request's
    notes and `degraded` notes among it, and the coverage sentence on its own line
    before the JSON (`ReplyBudget.writes_coverage_line`); over HTTP, the `degraded`
    notes. Then the clamp of the call's `reply_chars` in `applied`. Over MCP the reply is
    measured as its text block is written (`units.text_block_chars`): fenced, as a page of
    a search cut's live hits is sent, with the line that says what the markers mean
    whenever the text holds a marker, a csv cell too; with `noted`, that line is counted
    though `out` holds no marker, as for the skeleton of a reply whose rows are fenced or
    hold one. The mentor's hint follows from the answer: the room `_margin` keeps holds
    it."""
    payload = out.model_dump(mode="json")
    if budget.sent_adds is not None:
        payload = budget.sent_adds(payload)
    elif notes := degradations.current():
        payload["degraded"] = notes
    if budget.clamped_from is not None:
        payload = read_envelope.with_clamp(payload, budget)
    return units.text_block_chars(payload, budget, out.coverage, noted=noted)


def _margin(budget: ReplyBudget) -> int:
    """The room a reply keeps beyond its measure (`read_envelope.PAGE_MARGIN_CHARS`): over
    MCP, for the mentor's hint and a note taken after the reply is planned; none over
    HTTP, which adds no hint."""
    return PAGE_MARGIN_CHARS if budget.sent_adds is not None else 0


def _reach(d: _Done, chars: int) -> int:
    """How many rows of call `d` a reply of `chars` can hold, and always the first, whose
    size a refusal names."""
    return max(1, bisect.bisect_right(d.prefix, chars) - 1)


def _written_cells(d: _Done, reach: int) -> dict[str, Any]:
    """The cells the transport's fence reads for the first `reach` rows of call `d`, as its
    answer writes them (`_entry`)."""
    rendered = formats.render(d.table, d.fmt, reach, d.constants)
    return {
        "columns": list(d.table.columns),
        "constants": rendered.constants,
        "rows": rendered.rows,
    }


class _Fenced(NamedTuple):
    """A call's first rows as its answer writes them, and their cells as the transport's
    fence writes them (`_fenced_cells`)."""

    rows: Any  # the rows as its answer writes them
    cells: Any  # the cells the fence reads for them (`_written_cells`), fenced
    fenced_count: int  # how many strings the fence fenced


def _fenced_cells(d: _Done, reach: int) -> _Fenced | None:
    """The first `reach` rows of call `d` as the transport's fence
    (`prompt_fence.fence_untrusted`) writes them; None, with nothing written, when they can
    hold no fenced cell (`prompt_fence.may_fence_rows`)."""
    names = [name for name, _ in d.table.columns]
    if not prompt_fence.may_fence_rows(names, itertools.islice(d.table.rows, reach)):
        return None
    written = _written_cells(d, reach)
    cells, count = prompt_fence.fence_untrusted(written, prompt_fence.new_nonce())
    return _Fenced(written["rows"], cells, count)


def _needs_note(done: Sequence[_Done], chars: int, *, fence: bool) -> bool:
    """Whether MCP writes the line that says what the markers mean for a call's rows that a
    reply of `chars` can hold (`_reach`), as its answer writes them
    (`lean_results.tool_text`): when they hold a data fence marker
    (`prompt_fence.has_fence`), as a cell that keeps text fenced earlier does, a csv text's
    cells included; with `fence`, also when the fence fences a cell of a call that is not
    csv, as `_add_fences` finds for the same rows (`_fenced_cells`)."""
    for d in done:
        reach = _reach(d, chars)
        found = _fenced_cells(d, reach) if fence and d.fmt != "csv" else None
        # A call the fence cannot change is read as written.
        cells, count = (found.cells, found.fenced_count) if found else (_written_cells(d, reach), 0)
        if units.note_chars(cells, count):
            return True
    return False


def _add_fences(done: Sequence[_Done], chars: int) -> bool:
    """Add to each call's row sizes (`_Done.prefix`) what the transport's fence
    (`prompt_fence.fence_untrusted`) adds to its rows as its answer writes them; whether
    it fences a cell of any call. A fence only adds, so a row whose unfenced prefix passes
    `chars` is never inlined and keeps its unfenced size: only the rows before it are
    written and fenced to be measured, and always the first, whose size a refusal names
    (`_reach`). A call whose rows can hold no fenced cell
    (`prompt_fence.may_fence_rows`) is not written at all (`_fenced_cells`)."""
    fenced = False
    for d in done:
        reach = _reach(d, chars)
        found = _fenced_cells(d, reach) if d.table.rows else None
        if found is None or not found.fenced_count:
            continue
        fenced = True
        adds = (
            0 if new is row else units.reply_chars(new) - units.reply_chars(row)
            for new, row in zip(found.cells["rows"], found.rows, strict=True)
        )
        added = list(itertools.accumulate(adds, initial=0))
        d.prefix = [size + added[min(k, reach)] for k, size in enumerate(d.prefix)]
    return fenced


def _fill(
    out: LiveQueryOutput, done: Sequence[_Done], reason: CutReason, *, placeholder: bool = False
) -> LiveQueryOutput:
    """`out` with each call of `done` holding its first `inline` rows; with `placeholder`,
    each cut that can store its rows names a handle as long as a stored one."""
    calls = list(out.calls)
    for d in done:
        calls[d.at] = _entry(d, reason, placeholder=placeholder)
    return out.model_copy(
        update={
            "calls": calls,
            "coverage": _coverage(calls),
            "truncated": any(c.truncated for c in calls),
        }
    )


def _entry(d: _Done, reason: CutReason, *, placeholder: bool = False) -> LiveCallResult:
    """A call's answer with its first `inline` rows: a cut short of its rows names the
    rest (`next`, when they are stored), and one its max_rows stopped says so. With
    `placeholder`, a cut that can store its rows names a handle and a `next` at least as
    long as any fill of the call stores and names."""
    if d.refusal is not None:
        return d.base.model_copy(
            update={"status": "refused", "reason": "reply_budget_too_small", "rewrite": d.refusal}
        )
    table, n = d.table, d.inline
    rendered = formats.render(table, d.fmt, n, d.constants)
    cut: Cut | None = None
    handle_id, handle = d.handle_id, d.handle
    if n < len(table.rows) or d.more:
        served = d.offset + n
        remaining = None if d.held is None else d.held - served
        if placeholder and d.origin is not None:
            # The longest id and expiry, and the furthest offset beside the most rows left.
            handle_id, handle = _PLACEHOLDER_ID, _placeholder_ref(table)
            served = d.offset + len(table.rows)
        nxt = None
        if handle_id:
            limit = d.page_limit if remaining is None else max(1, min(d.page_limit, remaining))
            arguments: dict[str, Any] = {"handle": handle_id, "offset": served, "limit": limit}
            if d.fmt != "objects":
                arguments["format"] = d.fmt
            # The handle is stored under the audience's principal set: its page asks for it.
            arguments.update(auth_reach.sent_argument())
            nxt = NextCall(op="live.query", arguments=arguments)
        cut = Cut(
            reason=reason if n < len(table.rows) else d.more_reason, remaining=remaining, next=nxt
        )
    elif d.capped:
        cut = Cut(reason="limit", next=d.widen)
    total, exact = d.totals or (table.total, table.total_exact)
    return d.base.model_copy(
        update={
            "columns": list(table.columns),
            "rows": rendered.rows,
            "constants": rendered.constants,
            "row_count": n,
            "rows_total": total if exact else None,
            "rows_total_at_least": None if exact else total,
            # An engine's own cut (`cut_off`) answers an exact total beyond its rows.
            "truncated": cut is not None or not exact or d.base.status == "cut_off",
            "cut": cut,
            "handle": d.reduced or (handle if cut is not None else None),
            "receipt": d.receipt,
        }
    )


async def _handle_page(input: LiveQueryInput, handle_id: str, request_id: str) -> LiveQueryOutput:
    """A page of a stored handle, read from Loom's store alone and fitted to the reply
    budget as a call is, with no new handle: a page cut short names the next offset of the
    same handle. An unknown handle and another caller's answer alike; an expired one is a
    tool error that names the call that made it, for the caller that did. Its rows count
    against the process's bound on live rows under the request's result lease, as a
    call's do: a window the bound cuts short names the next offset with `cut.reason: cap`,
    and one it grants no row of answers `skipped: budget`."""
    reach = broker.request_reach(current_auth())
    got = await handles.read(
        input.org,
        handle_id,
        reach,
        offset=input.offset,
        limit=input.limit,
        reserve=broker.reserve_result_bytes,
    )
    if isinstance(got, HandleMissing | HandleExpired):
        return _unreadable(got, request_id, "handle")
    if got.held_back and not got.rows:
        skipped = LiveCallResult(id="handle", op=got.op_address, status="skipped", reason="budget")
        return LiveQueryOutput(
            request_id=request_id, calls=[skipped], coverage=_coverage([skipped])
        )
    page = _Done(
        at=0,
        base=LiveCallResult(id="handle", op=got.op_address, status="ok"),
        table=ResultTable(
            columns=got.columns,
            rows=got.rows,
            total=got.rows_total,
            total_exact=got.total_exact,
            sizes=got.sizes,
        ),
        fmt=input.format,
        handle_id=handle_id,
        held=got.rows_total if got.total_exact else None,
        offset=got.offset,
        more=got.more,
        more_reason="cap" if got.held_back else "limit",
        page_limit=input.limit,
    )
    out = LiveQueryOutput(request_id=request_id, calls=[page.base])
    return await _plan(out, [page], read_envelope.current_budget(), store=None)


def _unreadable(
    got: HandleMissing | HandleExpired, request_id: str, call_id: str
) -> LiveQueryOutput:
    """The answer for a handle the caller may not read. An unknown one, another caller's
    or one out of its reach answers alike; an expired one raises the tool error that names
    its expiry, and for the caller that made it, the call that makes it again."""
    if isinstance(got, HandleExpired):
        at = got.expired_at.isoformat()
        again = {} if got.call is None else {"next": _again(got.call)}
        raise ValidationError(
            outcomes.HANDLE_EXPIRED.format(expired_at=at),
            reason="handle_expired",
            expired_at=at,
            **again,
        )
    missing = LiveCallResult(
        id=call_id,
        op="",
        status="not_found",
        reason="handle_not_found",
        rewrite={"text": outcomes.HANDLE_NOT_FOUND},
    )
    return LiveQueryOutput(request_id=request_id, calls=[missing], coverage=_coverage([missing]))


def _again(call: Mapping[str, Any]) -> dict[str, Any]:
    """The call that makes an expired handle's result again, as a `next` names it, for
    the audience the request named."""
    arguments = {"calls": [dict(call)], **auth_reach.sent_argument()}
    return NextCall(op="live.query", arguments=arguments).model_dump()


async def _drifted(
    reg: Registration, row: SourceRow | None, rewrite: dict[str, Any]
) -> dict[str, Any]:
    """An `unknown_identifier` rewrite that names the schema card listing the identifier
    as of the last check (`card`), when a table of the source held it then."""
    identifier = rewrite.get("identifier")
    if not identifier:
        return rewrite
    if row is None:
        row = await registrations.row(reg.org, reg.namespace, reg.source_name)
    if row is None:
        return rewrite
    obj = schema_cards.section_for(schema_text.objects_from_json(row.objects_json), str(identifier))
    if obj is None:
        return rewrite
    address = schema_cards.card_address(reg.source_name, obj)
    return {
        **rewrite,
        "card": address,
        "text": schema_cards.drift_text(str(identifier), address, obj),
    }


def _rewrite(name: str, r: LegResult) -> dict[str, Any] | None:
    """How to fix the leg's refusal: the runner's own keys, or those of the broker's
    reason."""
    if r.rewrite:
        return dict(r.rewrite)
    if r.reason == "upstream_error":
        cls = r.detail.get("class") or "other"
        identifier = r.detail.get("identifier") or None
        return {
            "class": cls,
            "identifier": identifier,
            "text": outcomes.upstream_error_text(name, cls, identifier),
        }
    if r.reason == "breaker_open":
        wait = r.retry_after_s or 0.0
        return {"text": outcomes.BREAKER_OPEN.format(name=name, retry_after_s=wait)}
    if (text := _NOT_SERVING.get(r.reason or "")) is not None:
        return {"text": text.format(name=name)}
    return None


def _coverage(calls: Sequence[LiveCallResult]) -> read_envelope.Coverage:
    """One leg per call, named by the live source it read (`live:<namespace>/<name>`), or
    by the address sent when it read none; a name that repeats is told apart by `#<n>`.
    A leg's hits are its call's rows, or the items a composite call's parts answered
    (`_hits`). Under an audience that narrows the read, a call skipped for it keeps its
    leg, which keeps the answer incomplete, and the summary names no such leg."""
    seen: dict[str, int] = {}
    legs: list[LegCoverage] = []
    for c in calls:
        base = f"live:{c.source.namespace}/{c.source.name}" if c.source else f"live:{c.op}"
        n = seen[base] = seen.get(base, 0) + 1
        tag = f"#{n}" if n > 1 else ""
        legs.append(
            LegCoverage(
                leg=base[: LEG_CHARS - len(tag)] + tag,
                state="searched" if c.status == "ok" else c.status,
                reason=c.reason,
                hits=_hits(c),
                ms=c.stats.elapsed_ms if c.stats is not None else None,
                retry_after_s=c.retry_after_s,
            )
        )
    return read_envelope.present_coverage(
        legs,
        empty=not any(leg.hits for leg in legs),
        view="summary",
        narrowed=auth_reach.narrowed(),
    )


def _hits(c: LiveCallResult) -> int | None:
    """The rows call `c` answered; for a composite call that ran its parts, the items they
    answered, which its own coverage legs count whether or not the reply keeps them."""
    if c.parts is None or c.coverage is None:
        return c.row_count
    return sum(leg.hits or 0 for leg in c.coverage.legs)


# ---- reductions


async def _reductions(
    org: str,
    plans: Sequence[_Plan],
    calls: Sequence[LiveCallResult],
    done: Sequence[_Done],
    reach: LiveReach,
    owner: HandleOwner,
    ttl_s: float,
    deadline: float,
) -> tuple[list[LiveCallResult], list[_Done]]:
    """`calls` and `done` once each reduce call's rows are replaced by its groups. Every
    row such a call read is stored as its handle, all in one insert, then reduced there,
    the reductions at once; a call that answers no groups leaves `done` for its answer in
    `calls`. The first error cancels the other reductions."""
    asked = [(d, plan) for d in done if (plan := _reduction(plans[d.at])) is not None]
    if not asked:
        return list(calls), list(done)
    stored = [d for d, _ in asked if d.table.rows]
    refs: dict[int, HandleRef | None] = {}
    if stored:
        held = await _store_handles(org, stored, owner, ttl_s)
        refs = dict(zip((d.at for d in stored), held, strict=True))
    answers = await gather_or_cancel(
        *(_reduced(org, d, plan, refs.get(d.at), reach, deadline) for d, plan in asked)
    )
    answered = list(calls)
    kept = {d.at: d for d in done}
    for (d, _), answer in zip(asked, answers, strict=True):
        if isinstance(answer, LiveCallResult):
            answered[d.at] = answer
            del kept[d.at]
        else:
            kept[d.at] = answer
    return answered, list(kept.values())


def _reduction(plan: _Plan) -> reduce.Plan | None:
    return plan.reduction if isinstance(plan, _Planned) else None


async def _reduced(
    org: str,
    d: _Done,
    plan: reduce.Plan,
    ref: HandleRef | None,
    reach: LiveReach,
    deadline: float,
) -> _Done | LiveCallResult:
    """A reduce call's groups over the handle its rows were stored as. A call that read no
    row answers the reduction of none, with no handle; one whose rows could not be stored
    answers `unavailable: budget` and drops them, never reducing them here instead; and
    one whose handle was erased or expired before it was reduced `handle_not_found`. The
    groups count past the process's bound on live rows: they stand for the rows the call
    read, which the request holds already, and the statement bounds their bytes."""
    if not d.table.rows:
        return _reduced_nothing(d, plan)
    if ref is None:
        return d.base.model_copy(
            update={
                "status": "unavailable",
                "reason": "budget",
                "retry_after_s": _UNSTORED_RETRY_S,
                "rewrite": {
                    "text": outcomes.REDUCE_UNSTORED.format(retry_after_s=_UNSTORED_RETRY_S)
                },
            }
        )
    m = HandleMeta.of(ref, _rows_of(d))
    got = await handles.reduce(org, m, reach, plan, deadline=deadline, reserve=_hold)
    if isinstance(got, HandleMissing | HandleExpired):
        return d.base.model_copy(
            update={
                "status": "not_found",
                "reason": "handle_not_found",
                "rewrite": {"text": outcomes.HANDLE_NOT_FOUND},
            }
        )
    # The call itself read the input: a handle of its groups stores it with its plan.
    return _reduce_answer(d.at, d.base, got, m, plan, d.fmt, m.origin.call)


def _hold(n: int) -> bool:
    """`handles.reduce`'s `reserve` for a call's groups: counted past the bound, granted."""
    broker.hold_result_bytes(n)
    return True


def _reduced_nothing(d: _Done, plan: reduce.Plan) -> _Done:
    """The reduction of a call that read no row: nothing is stored, so its receipt names
    the call's address and, as `params`, the call's bound parameters beside the plan,
    which tell apart two calls that read nothing."""
    assert d.receipt is not None
    resolved = reduce.resolve(plan, d.table.columns)
    assert not isinstance(resolved, reduce.ReduceRefusal)  # checked before the call ran
    table = jsonrows.table_of(resolved.columns, reduce.of_nothing(resolved), exact=True)
    params = {"params": d.receipt.params, "reduce": reduce.as_json(plan)}
    params_digest = digests.params_digest(params)
    receipt = LiveReceipt(
        digest=receipts.result_digest_of(
            d.base.op, params_digest, table.columns, table.rows_sha256
        ),
        op=d.base.op,
        params=params,
        params_digest=params_digest,
        rows=len(table.rows),
    )
    return _Done(
        at=d.at,
        base=d.base,
        table=table,
        fmt=d.fmt,
        receipt=receipt,
        held=len(table.rows),
        totals=(d.table.total, d.table.total_exact),
    )


def _reduce_answer(
    at: int,
    base: LiveCallResult,
    got: ReduceAnswer | reduce.ReduceRefusal | ReduceStopped,
    m: HandleMeta,
    plan: reduce.Plan,
    fmt: Format,
    reads_input: Mapping[str, Any] | None,
) -> _Done | LiveCallResult:
    """A reduction's answer: its groups as the call's rows, under the input's totals and
    handle, partial when the input is; groups past the plan's limit cut with a `next` that
    asks for more, in the same format, while more may be asked for. A stopped statement
    answers `cut_off`, and groups the process's bound refused `skipped: budget`, each with
    the input's handle; a refused plan answers `param_invalid`. `reads_input` is the call
    that reads the input's rows again, which a handle of the groups stores with this plan
    as its own; None when no one call does."""
    input_ref = _handle_ref(
        HandleRef(m.handle_id, m.expires_at, m.rows_total, m.total_exact, m.bytes)
    )
    if isinstance(got, reduce.ReduceRefusal):
        return base.model_copy(
            update={"status": "refused", "reason": "param_invalid", "rewrite": _reduce_rewrite(got)}
        )
    if isinstance(got, ReduceStopped):
        return base.model_copy(
            update={
                "status": "skipped" if got.reason == "budget" else "cut_off",
                "reason": got.reason,
                "rows_total": input_ref.rows_total,
                "rows_total_at_least": input_ref.rows_total_at_least,
                "truncated": True,
                "handle": input_ref,
            }
        )
    table = got.table
    plan_json = reduce.as_json(plan)
    widen = None
    if got.truncated and plan.limit < reduce.REDUCE_GROUPS_MAX:
        wider = {**plan_json, "limit": reduce.REDUCE_GROUPS_MAX}
        arguments: dict[str, Any] = {"handle": m.handle_id, "reduce": wider}
        if fmt != "objects":
            arguments["format"] = fmt
        arguments.update(auth_reach.sent_argument())
        widen = NextCall(op="live.query", arguments=arguments)
    if not m.total_exact:
        base = base.model_copy(update={"status": "partial"})
    scoped = len(m.scopes) == 1
    return _Done(
        at=at,
        base=base,
        table=table,
        fmt=fmt,
        receipt=LiveReceipt(
            digest=got.receipt_digest,
            op=handles.receipt_op(m.handle_id),
            params=plan_json,
            params_digest=got.plan_digest,
            rows=len(table.rows),
        ),
        namespace=m.scopes[0][0] if scoped else "",
        origin=_groups_origin(m, reads_input, plan_json, got.plan_digest) if scoped else None,
        held=len(table.rows),
        capped=got.truncated,
        widen=widen,
        totals=(m.rows_total, m.total_exact),
        reduced=input_ref,
    )


def _groups_origin(
    m: HandleMeta,
    reads_input: Mapping[str, Any] | None,
    plan_json: dict[str, Any],
    plan_digest: str,
) -> HandleOrigin:
    """What the handle of a group table cut to the reply budget stores beside its rows: the
    input's source and the operation audience of its one namespace, rechecked on every page,
    and the call that makes the input and its groups again: `reads_input` with this plan,
    reading the whole result. None without `reads_input`."""
    call = None
    if reads_input is not None:
        whole = {k: v for k, v in reads_input.items() if k not in _WHOLE_ONLY}
        call = {**whole, "reduce": plan_json}
    return replace(m.origin, params_digest=plan_digest, audience=m.scopes[0][1], call=call)


async def _handle_reduce(
    input: LiveQueryInput, handle_id: str, wire: ReducePlan, request_id: str
) -> LiveQueryOutput:
    """A reduction of a stored handle, from Loom's store alone, answered as one call
    `reduce` under the handle's operation address. An unknown handle, another caller's or
    one now out of the caller's reach answers as for a page read; an expired one is the
    same tool error. The request has `live_query_deadline_s`; a group table cut to the
    reply budget is stored as a handle of its own, which its `cut.next` pages, and which
    expires no later than the input."""
    deadline = time.monotonic() + settings.live_query_deadline_s - PUBLICATION_RESERVE_S
    reach = broker.request_reach(current_auth())
    m = await handles.meta(input.org, handle_id, reach)
    if not isinstance(m, HandleMeta):
        return _unreadable(m, request_id, "reduce")
    plan = reduction_of(wire)
    got = await handles.reduce(
        input.org, m, reach, plan, deadline=deadline, reserve=broker.reserve_result_bytes
    )
    if isinstance(got, HandleMissing | HandleExpired):
        return _unreadable(got, request_id, "reduce")
    base = LiveCallResult(
        id="reduce", op=m.origin.op_address, status="ok", operation_digest=m.origin.digest or None
    )
    # A stored call that sends `reduce` made either its handle's rows or their groups,
    # which the handle does not tell apart: a handle of these groups stores no call, never
    # one that answers other groups.
    made_by = m.origin.call
    reads_input = None if made_by is None or "reduce" in made_by else made_by
    answer = _reduce_answer(0, base, got, m, plan, input.format, reads_input)
    if isinstance(answer, LiveCallResult):
        return LiveQueryOutput(
            request_id=request_id,
            calls=[answer],
            coverage=_coverage([answer]),
            truncated=answer.truncated,
        )
    owner = handles.owner_of(reach)
    out = LiveQueryOutput(request_id=request_id, calls=[answer.base])
    return await _plan(
        out,
        [answer],
        read_envelope.current_budget(),
        store=lambda cut: _store_handles(
            input.org, cut, owner, settings.live_handle_ttl_s, until=m.expires_at
        ),
    )


# ---- close matches of a not_found call

# An operation the caller may call, by its address.
_Candidate = tuple[str, Operation]
# A live source the caller reads, by its `<namespace>/<name>`, with the operations of it
# the caller may call.
_Source = tuple[str, list[_Candidate]]


async def _candidates(org: str, reach: LiveReach) -> tuple[list[_Source], int]:
    """The live sources the caller reads with the operations it may call, the first by
    namespace and name, and how many it reads past those. Under an audience that narrows
    the read, an operation that reads a person's account (`connected` or `obo`) is not
    listed: its every call answers `skipped: audience` there (`broker._classify`). A source
    whose registration reads one is not read, nor counted among those past, unless its
    engine's operations each name their own mode (`engines.op_mode_engines`)."""
    if reach.unreadable or reach.org != org:
        return [], 0
    namespaces = await sources.ready_namespaces(org, limit=_NAMESPACES_MAX)
    verdicts = await bounded_gather(_REACH_READS, (reach.admits(ns) for ns in namespaces))
    admitted = [ns for ns, ok in zip(namespaces, verdicts, strict=True) if ok is True]
    narrowed = reach.narrowed
    heads, total = await sources.ready_heads(
        org,
        admitted,
        limit=_HEADS_MAX,
        skip_modes=sorted(PERSON_MODES) if narrowed else (),
        keep_engines=engines.op_mode_engines() if narrowed else (),
    )
    keys = [(str(h["namespace"]), str(h["source_name"]), str(h["active_spec"])) for h in heads]
    active = await spec_store.active_operations(org, keys)
    # One verdict per namespace and audience: most operations share an empty one.
    audiences: dict[tuple[str, tuple[str, ...]], bool] = {}
    out: list[_Source] = []
    for ns, name, _ in keys:
        ops: list[_Candidate] = []
        for a in active.get((ns, name), ()):
            op = a.operation
            # The registrations read are of no person's mode, or their operations name one.
            if narrowed and op.credential_mode in PERSON_MODES:
                continue
            seen = audiences.get((ns, op.audience))
            if seen is None:
                seen = audiences[(ns, op.audience)] = (
                    await reach.audience_admits(ns, op.audience) is True
                )
            if seen:
                ops.append((f"{ns}/{name}/{op.id}", op))
        if ops:
            out.append((f"{ns}/{name}", ops))
    return out, max(0, total - len(heads))


def _likeness(matcher: difflib.SequenceMatcher[str], text: str, floor: float) -> float:
    """How alike `text` is to the matcher's requested string; 0 when its cheap upper
    bounds already fall under `floor`."""
    matcher.set_seq1(text)
    if matcher.real_quick_ratio() < floor or matcher.quick_ratio() < floor:
        return 0.0
    return matcher.ratio()


async def _nearest_first(requested: str, found: Sequence[_Source]) -> list[_Source]:
    """`found` with the live sources whose `<namespace>/<name>` is most like the requested
    address's first, the earlier of two alike first."""
    matcher = difflib.SequenceMatcher()
    matcher.set_seq2(requested.rpartition("/")[0])
    near: list[float] = []
    for at, (prefix, _) in enumerate(found):
        if at % _YIELD_EVERY == 0:
            await asyncio.sleep(0)
        matcher.set_seq1(prefix)
        near.append(matcher.ratio())
    return [found[i] for i in sorted(range(len(found)), key=near.__getitem__, reverse=True)]


async def _ranked(requested: str, found: Sequence[_Source]) -> list[_Candidate]:
    """The operations most like `requested` by address or title, best first, at most
    `SUGGESTIONS_MAX` and each at least `_SUGGEST_CUTOFF` alike. Past `_RANKED_OPS`
    operations, only those of the live sources nearest the requested address are ranked,
    so a ranking costs about the same in any org; the event loop gets a turn every
    `_YIELD_EVERY` comparisons."""
    if sum(len(ops) for _, ops in found) > _RANKED_OPS:
        found = await _nearest_first(requested, found)
    chosen: list[_Candidate] = []
    for _, ops in found:
        if len(chosen) >= _RANKED_OPS:
            break
        chosen.extend(ops)
    matcher = difflib.SequenceMatcher()
    matcher.set_seq2(requested)
    # A min-heap of (likeness, -position, position): a later candidate only as alike as
    # one kept never displaces it, and once the heap is full only a candidate more alike
    # than its least is compared in full.
    top: list[tuple[float, int, int]] = []
    floor = _SUGGEST_CUTOFF
    for at, (address, op) in enumerate(chosen):
        if at % _YIELD_EVERY == 0:
            await asyncio.sleep(0)
        best = max(_likeness(matcher, address, floor), _likeness(matcher, op.title, floor))
        if best < floor:
            continue
        if len(top) < SUGGESTIONS_MAX:
            heapq.heappush(top, (best, -at, at))
        else:
            heapq.heappushpop(top, (best, -at, at))
        if len(top) == SUGGESTIONS_MAX:
            floor = top[0][0]
    return [chosen[at] for _, _, at in sorted(top, reverse=True)]


def _suggestion(address: str, op: Operation) -> dict[str, Any]:
    """A close match as a `not_found` call lists it: its parameters and an example call
    with the operation's golden parameters."""
    return {
        "op": address,
        "title": op.title,
        "params": [{"name": p.name, "type": p.type, "required": p.required} for p in op.params],
        "example": {"op": address, "params": dict(op.golden_params)},
    }


async def _render_not_found(
    org: str, calls: list[LiveCallResult], reach: LiveReach
) -> list[LiveCallResult]:
    """Fill the `rewrite` of every call whose operation is unknown: its sentence and close
    matches, ranked once for each address the request repeats and for the first
    `_RANKINGS_MAX` addresses only. A reduce call whose handle went keeps its own answer.
    Close matches are best effort: a store that fails while they are read leaves every
    call its sentence alone."""
    if not any(_unknown(c) for c in calls):
        return calls
    try:
        found, unsearched = await _candidates(org, reach)
    except Exception as e:  # noqa: BLE001 — close matches are best effort; the answered calls stand
        log.warning("live.query close matches unread: %s", type(e).__name__)
        found, unsearched = [], 0
    # None: an address past the first `_RANKINGS_MAX`, not ranked.
    ranked: dict[str, list[_Candidate] | None] = {}
    out: list[LiveCallResult] = []
    for c in calls:
        if not _unknown(c):
            out.append(c)
            continue
        requested = c.op[:_OP_CHARS]
        if requested not in ranked:
            ranked[requested] = (
                await _ranked(requested, found) if len(ranked) < _RANKINGS_MAX else None
            )
        matches = ranked[requested]
        text = outcomes.UNKNOWN_OPERATION.format(op=requested)
        if matches:
            text += outcomes.CLOSE_MATCHES.format(ops=", ".join(a for a, _ in matches))
        if matches is not None and unsearched:
            text += outcomes.NOT_SEARCHED.format(n=unsearched)
        rewrite = {"operations": [_suggestion(a, op) for a, op in matches or ()], "text": text}
        out.append(c.model_copy(update={"rewrite": rewrite, "source": None}))
    return out


def _unknown(c: LiveCallResult) -> bool:
    return (c.status, c.reason) == ("not_found", "unknown_operation")
