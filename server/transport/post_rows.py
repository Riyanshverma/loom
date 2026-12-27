"""The rows a successful call leaves after its handler.

A budget violation when the call ran over its budget (a sampled drill-down per
namespace), the op's audit row when it declares one, and the idempotency replay row
when the call carried a key. They are independent, so they go out in one
concurrent round instead of three awaited writes in a row, and the call does not
wait for the audit row to land (`audit.emit_unawaited`). Both transports write
them through `post_handler_rows`. Each row is best-effort: a failure is logged
and never fails the call. Past the call's write deadline none is
started (`server.core.write_deadline`): the budget row goes to a queue its
own task sends, which no insert check would catch.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any

from server.core import request_tail, request_work, write_deadline
from server.core.naming import SENTINEL, present
from server.observability import audit
from server.operations.content_writes import WRITES

if TYPE_CHECKING:
    from server.core.idempotency import Scope
    from server.operations.base import Operation

log = logging.getLogger("server.transport.post_rows")

# The most checks a stored answer records. A repeat asks each one again before it is
# served, so the bound is the most gate checks a replay costs; a call past it stores no
# answer and its repeat runs. Raised, a replay costs more checks; lowered, more repeats
# run again.
# not a setting: it bounds what a replay costs, and no deployment gains from another value
MAX_HANDLER_CHECKS = 32


async def gather_best_effort(
    named: list[tuple[str, Awaitable[Any]]],
    *,
    op_name: str,
    transport: str = "http",
) -> None:
    """Await every row write at once; log (never raise) the ones that fail."""
    if not named:
        return
    results = await asyncio.gather(*(aw for _, aw in named), return_exceptions=True)
    for (what, _), res in zip(named, results, strict=True):
        if isinstance(res, BaseException):
            log.warning("%s %s failed for %s (non-fatal): %s", transport, what, op_name, res)


def _audit_namespace(op: Operation, input_obj: Any, response_body: Any, gated: str) -> str:
    """The audit row's namespace: the op's `audit_namespace`, else the gate's."""
    if op.audit_namespace is None:
        return gated
    try:
        return op.audit_namespace(input_obj, response_body) or gated
    except Exception:  # noqa: BLE001 — a namespace that cannot be read still gets an audit row
        return gated


def _recorded_namespace(op: Operation, org: str) -> str | None:
    """What the stored answer of a served call to `op`, admitted in `org`, records for the
    check of the row's namespace a repeat of its key is served on
    (`gates.idempotency_check`). "" for an op that is not addressed by a row's id
    (`row_scoped` false), whatever a handler it calls noted as the row's namespace: where
    the op names a namespace the gate checks, that check ran before the read, and the
    checks its handler made are recorded apart (`_recorded_checks`). For an op
    addressed by a row's id: the namespace its handler's check admitted the caller on as
    the one that holds the row (`request_work.row_namespace`), or "-" where it admitted
    the caller on none; "" outside a request, where no note can be read and "-" would be
    served with no check, and for a noted name no gate admits as it is written (blank,
    padded or "-"); None, which stores no answer, for a note of another org: the answer
    would be another org's row filed under this org."""
    if not op.row_scoped or not request_work.bound():
        return ""
    held = request_work.row_namespace()
    if held is None:
        return SENTINEL
    if held[0] != org:
        return None
    return held[1] if present(held[1]) == held[1] else ""


def _recorded_checks(op: Operation, org: str, row_namespace: str) -> dict[str, str] | None:
    """What the stored answer of a served call to `op`, admitted in `org`, records of the
    checks that admitted its handler on a namespace (`request_work.handler_checks`): each
    namespace with the name of the highest role admitted, which a repeat of the key asks
    again (`gates.idempotency_check`). Left out, because the repeat asks them anyway at
    the op's role: the namespace the role gate checked (`request_work.admitted_scope`)
    and `row_namespace`, the one the answer records as holding the row, each where the
    handler was admitted there at the op's role or a lower one. {} where nothing is left
    and outside a request. None, which stores no answer, for a check of another org (the
    repeat asks in the org the call is admitted in) and for more than
    `MAX_HANDLER_CHECKS`."""
    gated = request_work.admitted_scope()
    checks: dict[str, str] = {}
    for (noted_org, namespace), (role, rank) in request_work.handler_checks().items():
        asked_again = (noted_org, namespace) == gated or (
            noted_org == org and namespace == row_namespace
        )
        if asked_again and rank <= op.required_role:
            continue
        if noted_org != org:
            return None
        checks[namespace] = role
    return checks if len(checks) <= MAX_HANDLER_CHECKS else None


async def post_handler_rows(
    op: Operation,
    *,
    transport: str,
    request_id: str,
    org: str,
    namespace: str,
    agent: str,
    actor: str,
    input_obj: Any,
    elapsed_ms: int,
    response_body: Any,
    idem: tuple[Scope | None, str | None],
    replay_headers: dict[str, str],
) -> None:
    """The rows one successful call leaves, for either transport. `org` /
    `namespace` are the tenant the gate authorized (the request's, else the
    plane default a code.* / tracker.* op was admitted under); the audit and
    budget rows name it, or the namespace the call's rows are filed in
    (`request_work.filed_in`). `response_body` and `replay_headers` are what a
    replay of this call's idempotency key answers with."""
    from server.observability.budgets import judged_budget_ms, loom_ms
    from server.transport._common import emit_budget_violation, emit_op_audit

    if write_deadline.passed():
        log.warning("%s rows after %s not written: past its write deadline", transport, op.name)
        return
    if filed := request_work.filed_in():
        org, namespace = filed
    rows: list[tuple[str, Awaitable[Any]]] = []
    try:
        # Per consumer, then per op, then the declaration, plus the gates' own waits.
        budget = judged_budget_ms(op.name, op.budget_p99_ms)
    except Exception as e:  # noqa: BLE001 — the budget lookup never fails a call
        log.warning("%s budget lookup failed for %s (non-fatal): %s", transport, op.name, e)
        budget = None
    # The budget judges Loom time: the call's time less its waits on model providers and
    # live sources.
    loom = loom_ms(elapsed_ms)
    if budget is not None and loom > budget:
        rows.append(
            (
                "budget audit",
                emit_budget_violation(
                    op_name=op.name,
                    request_id=request_id,
                    org=org,
                    namespace=namespace,
                    agent=agent,
                    elapsed_ms=elapsed_ms,
                    loom_ms=loom,
                    budget_ms=budget,
                    transport=transport,
                ),
            )
        )
    if op.audit:
        rows.append(
            (
                "audit emit",
                emit_op_audit(
                    op_name=op.name,
                    request_id=request_id,
                    org=org,
                    namespace=_audit_namespace(op, input_obj, response_body, namespace),
                    actor=actor,
                    subject=audit.op_subject(op, input_obj, response_body),
                ),
            )
        )
    idem_scope, idem_body_hash = idem
    recorded = _recorded_namespace(op, org)
    checks = _recorded_checks(op, org, recorded) if recorded is not None else None
    # The gate gave no scope to a call with no key, a read-only op or one that keeps no
    # replay of the call. An answer rebuilt from what an earlier send committed is not
    # stored: each resend rebuilds it, and so is answered and counted as a committed
    # replay. A call that kept a publication proof stores none: its answer is checked
    # against the caller's access before each send, so its resend runs the handler. Nor
    # does a read that served an item whose namespace could not be read: a replay would
    # record what the answer keeps as the whole of what it served, so its resend runs the
    # handler, which records the run as incomplete again. A write stores its answer
    # anyway: running its resend would apply the write a second time, which costs more
    # than a replay that records less than the call read (the call marked its own run
    # incomplete).
    if (
        idem_scope is not None
        and idem_body_hash is not None
        and not request_work.replayed()
        and not request_tail.retains_publication()
        and (op.name in WRITES or not request_work.served_unknown())
        and recorded is not None
        and checks is not None
    ):
        from server.core import idempotency as _idempotency

        rows.append(
            (
                "idempotency store",
                _idempotency.store(
                    idempotency_key=idem_scope.key,
                    org=idem_scope.org,
                    subject=idem_scope.subject,
                    body_hash=idem_body_hash,
                    operation=op.name,
                    status_code=200,
                    response_body=response_body,
                    response_headers=replay_headers,
                    row_namespace=recorded,
                    handler_checks=checks,
                    served_namespaces=request_work.served_namespaces(),
                    served_items=request_work.served_items(),
                    touched_labelled=request_work.touched_labelled(),
                ),
            )
        )
    await gather_best_effort(rows, op_name=op.name, transport=transport)
