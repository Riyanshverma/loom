"""The service-level columns a request's ledger row carries.

`slo_class` groups operations the way their SLOs are set, `status_class` says whose fault a
failure was, and `budget_ms` is the `latency_ms` the request was allowed: the budget its
Loom time is judged by plus its waits on model providers and live sources
(`budgets.ledger_budget_ms`).

`loom_telemetry.sli_minute` rolls the rows up per minute for SLO dashboards and alerts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from server.observability.events import AgentEvent

# Ops that rank results against a query (most embed it), build a recall
# bundle from such a ranking, or answer with the LLM over what they retrieved
# or were named (memory.ask, knowledge.synthesize) carry the search SLO: an
# embedder or LLM outage burns it, not the read SLO of the point reads. A
# read by key alone is not one.
_SEARCH_OPS = frozenset(
    {
        "memory.search",
        "memory.search_trace",
        "memory.ask",
        "memory.brief",
        "memory.stack",
        "memory.demonstrate",
        "knowledge.search",
        "knowledge.synthesize",
        "search.query",
        "conversation.search",
        "context.pack",
        "memory.recall",
        "procedure.match",
        "decision.precedents",
        "namespace.search_categories",
        "tracker.similar",
        "tracker.duplicate_check",
    }
)

# Refusals a transport records by code alone, counted as the caller's: MCP's
# refusals before dispatch (server.transport.mcp_ledger.emit_token_refusal) and the
# transports' other literal codes. Each is a refusal the caller caused: a 4xx
# on HTTP (IDEMPOTENT_IN_PROGRESS a 503 with Retry-After, for a retried key
# still running), an `isError` result on MCP. HANDLER_HTTP_ERROR is not one:
# its status is the handler's, read from the exception recorded with it.
CLIENT_CODES = frozenset(
    {
        "CLIENT_DISCONNECTED",
        "IDEMPOTENT_CONFLICT",
        "IDEMPOTENT_IN_PROGRESS",
        "NAMESPACE_NOT_ACCESSIBLE",
        "OP_NOT_ON_MCP",
        "ORG_MISMATCH",
        "POLICY_FORBIDDEN",
        "UNKNOWN_ARGUMENT",
        "UNKNOWN_NAMESPACE",
        "UNKNOWN_OP",
    }
)


def counts_toward_sli(event: AgentEvent) -> bool:
    """Whether `sli_minute` counts the row: a request of a registered op, not a marked
    one, and not in a mirror's or a code store's namespace. The view's WHERE
    (schemas/migrations/106) applies every condition but the code store's name; the
    emitter stores no row of either reserved form."""
    from server.core.naming import is_reserved_name

    return (
        event.kind == "request"
        and event.slo_class != ""
        and not event.mirror_marked
        and not is_reserved_name(event.namespace)
    )


def slo_class(name: str, *, writes: bool, admin: bool) -> str:
    """`code`, `search`, `admin`, `write` or `read`, first match wins.
    `writes` is any op that is not read-only (some write at the viewer floor,
    such as `namespace.restore`); `admin` comes from the op's required role."""
    if name.startswith("code."):
        return "code"
    if name in _SEARCH_OPS:
        return "search"
    if admin:
        return "admin"
    return "write" if writes else "read"


def row_status(
    success: bool, error_code: str, error: BaseException | str | None, *, server_fault: bool
) -> str:
    """The `status_class` a ledger row is written with: the server's when the
    writer knows it was (`server_fault`), else `status_class`."""
    return "server" if server_fault else status_class(success, error_code, error)


def status_class(success: bool, error_code: str, error: BaseException | str | None) -> str:
    """`ok`, `client` (a 4xx, or a retried idempotency key still running) or `server`.
    A failure whose status is unknown counts against the server."""
    if success:
        return "ok"
    # A policy denial no enforcing rule made is a write refused because the
    # policy could not be evaluated (fail closed): the server's failure.
    decision = getattr(error, "decision", None)
    if decision is not None and not decision.enforcing_rules:
        return "server"
    # So is an access refusal made because a read it needed failed (a grant,
    # an account, a classification: server.auth.fail_closed), whatever error
    # it was raised as.
    cause = error if isinstance(error, BaseException) else None
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:  # a chain can loop
        if getattr(cause, "unverified", False):
            return "server"
        seen.add(id(cause))
        cause = cause.__cause__ or (None if cause.__suppress_context__ else cause.__context__)
    status = getattr(error, "status_code", None) if isinstance(error, BaseException) else None
    if not isinstance(status, int):
        from server.core.errors import coded_statuses

        status = coded_statuses().get(error_code)
    if status is None and (error_code in CLIENT_CODES or error_code.startswith("HTTP_4")):
        status = 400
    return "client" if status is not None and 400 <= status < 500 else "server"
