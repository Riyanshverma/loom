"""``POST /v1/assistant/chat/completions``: the assistant, as an OpenAI-compatible chat.

The caller's own Loom token (a dashboard session's, an SDK's, an agent's) asks one
question about the namespace `X-Loom-Namespace` names (the token's default namespace
when absent), with the earlier turns in `messages`; Loom stores no conversation. The
body's `loom` object takes the options `assistant.ask` takes as fields, and the audience
the answer is read for (`audience`, or the `X-Loom-Audience` header); any other key of
it is named as `loom.<key>` in `X-Loom-Ignored-Args` and in the answer's `ignored_args`.
The answer streams as chat-completion chunks (`stream: true`) or comes back whole, and
leaves one ledger row (`operation = assistant.ask`) carrying its model spend and the
answer's id as `run_id`, the id its tool calls are ledgered under. A trusted caller
acting as itself that names an upstream person in `X-Loom-Unmapped-Person` gets the row
filed under `user_id` `unmapped:<id>`, as an op call naming no user is. The route is
admitted as an op is: `assistant.ask`'s org and credential buckets once the token is
verified and the body parsed, its namespace bucket once the caller is authorized, then
one of the org's held slots, held until the response ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any, Final, NoReturn

import pydantic
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.requests import ClientDisconnect

from server.assistant.api.models import AskOptions
from server.assistant.api.models_chat import (
    ChatAnswerMessage,
    ChatAskOptions,
    ChatChoice,
    ChatCompletionAnswer,
    ChatLoomOptions,
    ChatUsage,
)
from server.assistant.app import outcomes, runtime
from server.assistant.domain.outcomes import validation_reason
from server.auth import agents, reach, unmapped_person
from server.auth.authz import ActedForRefused, check_acted_for
from server.auth.bearer import missing_bearer, verify_bearer_header
from server.auth.context import set_current_auth
from server.auth.gateway import effective_auth
from server.auth.jwt import AuthInfo
from server.core import (
    admission,
    fail_open,
    ratelimit,
    request_tail,
    request_work,
    shielded,
    tenant_slots,
)
from server.core.errors import (
    AudienceRequiredError,
    AuthInsufficientError,
    LoomServerError,
    ValidationError,
)
from server.core.listed_names import header_names, names_fit
from server.core.naming import sent_name_refusal
from server.core.ratelimit import admit_route
from server.core.request_ids import bind_request, request_id_from
from server.identity.app.caller_home import default_namespace
from server.identity.app.restricted_access import note_restricted_access
from server.identity.app.traffic_class_registry import classify, classify_cached
from server.identity.domain.read_scope import pinned_user
from server.observability import budget, cost_accumulator, genai, invocation, otel, sli
from server.observability.budgets import ledger_budget_ms
from server.observability.ledger import acting_party, emit_agent_event
from server.observability.metrics import record_auth_refusal
from server.observability.run_context import set_ledger_run
from server.observability.traffic_class import (
    bind_claimed_class,
    current_traffic_class,
    set_current_traffic_class,
)
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

router = APIRouter()

# The keys of the body's `loom` object the route reads: the answer's options and the
# audience. It names any other in the answer's `ignored_args` as `loom.<key>`, as an op
# names a key it does not read.
_LOOM_KEYS: Final = frozenset(ChatLoomOptions.model_fields)

# What a client that went away is recorded as: its own doing, not the server's.
_CLIENT_CLOSED = "HTTP_499"


def _refusal(e: BaseException) -> LoomServerError | HTTPException:
    """A refusal raised by a check the route shares with the op path, as Loom answers it
    there: an access refusal is AUTH_INSUFFICIENT, naming a refused acted-for subject as
    every op does, and an HTTP refusal stays as it is."""
    if isinstance(e, LoomServerError | HTTPException):
        return e
    log.debug("assistant refused: %s", e)
    if isinstance(e, ActedForRefused):
        return AuthInsufficientError(
            "the person this request acts for is refused", reason=ActedForRefused.reason
        )
    return AuthInsufficientError("the caller may not ask the assistant here", reason="no_read")


def _answered(refused: LoomServerError | HTTPException, request_id: str) -> HTTPException:
    """The route's refusal as its client reads it: the detail with its reason, outcome
    and next step (`outcomes.with_outcome`), the error's own headers (`Retry-After`) and
    the request id."""
    detail: Any
    headers: Mapping[str, str] | None
    if isinstance(refused, LoomServerError):
        status, detail, headers = refused.status_code, refused.to_detail(), refused.headers()
    else:
        status, detail, headers = refused.status_code, refused.detail, refused.headers
    if isinstance(detail, dict) and detail.get("code"):
        detail = outcomes.with_outcome(detail, status)
    return HTTPException(
        status, detail=detail, headers={**(headers or {}), "X-Request-Id": request_id}
    )


def _raise_failure(e: BaseException, request_id: str) -> NoReturn:
    """Raise what the route answers for `e` raised before its headers, from `e`: a
    refusal with its fields (`_answered`); a cancellation, a client that left or a failed
    required tail as it is, so their own handling runs; any other error as an internal
    error naming only the request id."""
    if isinstance(e, LoomServerError | HTTPException):
        raise _answered(e, request_id) from e
    if isinstance(e, ClientDisconnect | request_tail.RequiredTailError) or not isinstance(
        e, Exception
    ):
        raise e
    raise _answered(_internal(e, request_id), request_id) from e


def _internal(e: Exception, request_id: str) -> LoomServerError:
    """An error no check names, logged here, as the internal error its client reads: the
    request id alone, never the error's own text."""
    log.exception("assistant answer %s failed", request_id, exc_info=e)
    return LoomServerError(f"internal error; request_id={request_id}")


async def _bearer(request: Request) -> AuthInfo:
    """The caller, or its refusal: a refused credential, or none where auth is required."""
    # `op`: the route's rows count as assistant.ask's in the request metrics.
    # `route`: an audience-bound token's answer is read for its audience (`_reach`).
    auth = await verify_bearer_header(
        request.headers.get("Authorization"),
        acts_for_end_users=True,
        surface="op",
        serves_delegation=True,
        audience="route",
    )
    if auth is None and settings.auth_actually_required():
        raise missing_bearer(surface="op")  # a 401, so the dashboard signs in again
    return runtime.caller(auth)


async def _identified(request: Request) -> tuple[AuthInfo, str]:
    """The caller and the answer's request id: the caller's `X-Request-Id` when it is one
    short token, else a fresh one, bound to the request's log lines and ClickHouse
    statements before the credential is read, so a refused credential echoes it too."""
    request_id = request_id_from(request.headers.get("X-Request-Id"))
    bind_request(runtime.ASSISTANT_OP, request_id)
    try:
        return await _bearer(request), request_id
    except (LoomServerError, HTTPException) as e:
        raise _answered(e, request_id) from e


class _Row:
    """The answer's one ledger row, written once, when it ends however it ends; writing it
    ends the answer's call root (`call`) with the same outcome."""

    def __init__(
        self,
        auth: AuthInfo,
        org: str,
        namespace: str,
        request_id: str,
        call: invocation.OpenCall,
    ) -> None:
        self.auth, self.org, self.call = auth, org, call
        # `sent` is the header as it arrived. The row is filed under it only within the
        # bound a call may send, so the row of no refusal holds a name past it.
        self.sent = namespace
        self.namespace = "" if sent_name_refusal("namespace", namespace) else namespace
        self.request_id = request_id
        self.user_id = "-"  # `unmapped:<id>` for the upstream person the caller answers
        self.started = request_work.request_began()
        self.written = False
        self.work = request_work.begin()
        # The answer's reach once resolved, its audience included (`_reach`).
        self.reach: reach.Reach | None = None
        cost_accumulator.begin_op()  # the answer's spend lands on this row

    def write(self, error: BaseException | None) -> None:
        # The answer's reach, or before it resolved the token's alone, names the bot behind
        # the call and the audience on the row (`turn_identity`), as an op's row does, so
        # the answer's spend counts toward the bot's daily cost bound. Bound again here
        # because a streamed answer writes the row once the route has returned.
        answer_reach = self.reach or reach.for_token(self.auth, self.org)
        with request_work.bind(self.work), reach.rebound(answer_reach):
            self._write(error)

    def bind_identity(self, auth: AuthInfo, org: str, namespace: str) -> None:
        self.org, self.namespace = org, namespace
        genai.set_identity(
            org=org,
            namespace=namespace,
            session_id=auth.session_id,
            operation=runtime.ASSISTANT_OP,
            capture_level="off",
        )

    async def authorize(self, auth: AuthInfo, org: str, namespace: str) -> None:
        await runtime.authorize(auth, org, namespace)
        # Admitted as an op's gate admits (`gates.authorize`): the usage meter bills an
        # answer that ends, once, under this org.
        self.work.admitted = (org, namespace)

    def _write(self, error: BaseException | None) -> None:
        if self.written:
            return
        self.written = True
        if error is None:
            code = ""
        elif isinstance(error, LoomServerError):
            code = error.code
        elif isinstance(error, HTTPException):
            code = f"HTTP_{error.status_code}"
        elif isinstance(error, asyncio.CancelledError | ClientDisconnect):
            code = _CLIENT_CLOSED
        else:
            code = "INTERNAL_ERROR"
        try:
            slo_class, budget_ms = _sli()
            emit_agent_event(
                op_name=runtime.ASSISTANT_OP,
                identity={
                    "org": self.org,
                    "namespace": self.namespace or "-",
                    "agent": "-",
                    "user_id": self.user_id,
                    "session_id": "-",
                },
                request_id=self.request_id,
                latency_ms=request_work.ms_since(self.started),
                success=error is None,
                error_code=code,
                error=None if code == _CLIENT_CLOSED else error,
                impersonated_by=acting_party(self.auth),
                # The caller's own client asked: its tool calls are `loom-assistant`'s.
                subject=self.auth.subject,
                transport="http",
                slo_class=slo_class,
                budget_ms=budget_ms,
            )
        except Exception as e:  # noqa: BLE001 — ordinary telemetry stays best effort
            if self.work.mirror_marked:
                request_tail.fail_required()
                raise request_tail.RequiredTailError() from None
            log.debug("assistant answer: ledger row not written: %s", e)
        finally:
            self.call.end(error)


def _classed(auth: AuthInfo) -> AuthInfo | None:
    """The principal a request is classed as: none for the auth-off single user, which
    stands in for a request without a token and is classed as such a request is."""
    return None if runtime.single_user(auth) else auth


async def _classify(auth: AuthInfo, org: str, namespace: str, payload: Any) -> None:
    """The answer's traffic class, resolved as the op transport resolves it (the token's
    claim, the namespace's registry class, the request's hint), before its buckets are
    drawn and its row written."""
    try:
        cls, source = await classify(_classed(auth), org, namespace, payload)
    except Exception as e:  # noqa: BLE001 — FAILS OPEN: classification never refuses a call
        fail_open.note("traffic_class", runtime.ASSISTANT_OP, e)
        cls, source = "interactive", "default"
    set_current_traffic_class(cls, source)


def _sli() -> tuple[str, int]:
    """(SLO class, budget) as the op transport records them for `assistant.ask`
    (`transport._common.sli_columns`), so the route's rows and the op's fall in one."""
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME[runtime.ASSISTANT_OP]
    admin = op.required_role >= Role.ADMIN
    slo = sli.slo_class(op.name, writes=not op.read_only, admin=admin)
    return slo, ledger_budget_ms(op.name, op.budget_p99_ms)


class _Held:
    """What one admitted answer holds until its response ends: its answer slot in this
    web process (`runtime.Ticket`), one of the org's held slots, and its row. The answer
    carries the row's request id and the `loom` keys this build does not read."""

    def __init__(
        self,
        ticket: runtime.Ticket,
        row: _Row,
        slots: contextlib.ExitStack,
        ignored_args: list[str],
    ) -> None:
        self.ticket, self.row, self.slots = ticket, row, slots
        self.answer = runtime.Answer(
            ticket.answer_set,
            mirrored=ticket.mirrored,
            request_id=row.request_id,
            ignored_args=ignored_args,
        )
        self.finished = False  # the stream reached its end, or its error event

    async def close(self, error: BaseException | None) -> None:
        """Give everything back and write the row. The turn key is released first (a
        completed answer's key is ended by `turn_keys.complete`), and the rest is given
        back even when a cancel ends that release's wait."""
        try:
            await self.ticket.end_turn()
        finally:
            self.ticket.release()
            self.slots.close()
            # The answer's id from the answer itself: a streamed body runs in a task of
            # its own, whose context this row does not see.
            set_ledger_run(self.answer.run_id)
            self.row.write(error)


class _AnswerStream(StreamingResponse):
    """A streamed answer whose holds are given back however the response ends: its
    `__call__` runs in the request's task, so a client that leaves before the first
    chunk, which never starts the body, still releases them."""

    def __init__(self, body: AsyncIterator[bytes], held: _Held) -> None:
        super().__init__(
            body,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Request-Id": held.row.request_id,
                **_ignored_header(held.answer.ignored_args),
            },
        )
        self.held = held

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async with request_tail.streaming_scope():
            await self._serve(scope, receive, send)

    async def _serve(self, scope: Any, receive: Any, send: Any) -> None:
        # The body's task and the shielded close copy this context: the answer's spans,
        # and the row an answer that ends without `[DONE]` writes, are its root's.
        with self.held.row.call.current():
            error: BaseException | None = None
            try:
                await super().__call__(scope, receive, send)
            except BaseException as e:  # a disconnect cancels the response, or ends it
                error = e
                raise
            finally:
                if self.held.ticket.mirrored:
                    await shielded.to_its_end(self._close(error), name="assistant.stream.close")
                else:
                    await self._close(error)

    async def _close(self, error: BaseException | None) -> None:
        try:
            # Join producers before capturing final usage, including repeated cancellation.
            async with asyncio.timeout(request_tail.REQUIRED_STEP_TIMEOUT_S):
                await self.body_iterator.aclose()  # type: ignore[attr-defined]
        finally:
            if error is None and not self.held.finished:
                # ASGI 2.3 can absorb a disconnect without raising it to the response.
                error = asyncio.CancelledError()
            try:
                await self.held.close(error)
            except request_tail.RequiredTailError:
                if error is None:
                    raise


async def _body(request: Request) -> dict[str, Any]:
    try:
        payload = await admission.json_body(request)
    except ValueError as e:
        raise ValidationError("the body must be JSON") from e
    if not isinstance(payload, dict):
        raise ValidationError("the body must be a JSON object")
    return payload


# As the op transport refuses an unread argument name it cannot list
# (`arg_check.unlisted_names_refusal`), before anything is spent.
_UNLISTED_OPTIONS = (
    "the loom options hold keys this build does not read that are not valid UTF-8 or too "
    "long to list; remove or shorten them. Nothing ran"
)


def ask_options(raw: Any) -> tuple[AskOptions, str, list[str]]:
    """The body's `loom` object as the answer's options (`ChatAskOptions`), the audience it
    names ('': none) and the keys of it this build does not read, each as `loom.<key>`.
    Absent: the defaults. Not an object, an audience that is no string, a value an option
    refuses, or unread keys that cannot all be listed (`names_fit`): 422 `option_invalid`,
    or `namespaces_over_limit` for a namespace list past the wire's bound, as
    `assistant.ask` reads the same errors (`validation_reason`)."""
    if raw is None:
        return ChatAskOptions(), "", []
    if not isinstance(raw, dict):
        raise ValidationError("the loom options must be a JSON object", reason="option_invalid")
    audience = raw.get("audience")
    if not isinstance(audience, str | None):
        raise ValidationError("loom.audience: must be a string", reason="option_invalid")
    # Every key the route does not read, transport and identity names too: inside `loom`
    # they are options this build does not know.
    ignored = sorted(f"loom.{key}" for key in raw if key not in _LOOM_KEYS)
    if not names_fit(ignored):
        raise ValidationError(_UNLISTED_OPTIONS, reason="option_invalid")
    try:
        options = ChatAskOptions.model_validate(raw)
    except pydantic.ValidationError as e:
        first = e.errors()[0]
        name = ".".join(str(part) for part in first["loc"])
        reason = validation_reason(e.errors()) or "option_invalid"
        raise ValidationError(f"loom.{name}: {first['msg']}", reason=reason) from e
    return options, audience or "", ignored


def _ignored_header(ignored: list[str]) -> dict[str, str]:
    """`X-Loom-Ignored-Args` naming the `loom` keys the route did not read, each
    percent-encoded and joined with commas as an op's are; none when it read them all."""
    if not ignored:
        return {}
    return {"X-Loom-Ignored-Args": header_names(ignored)}


async def _reach(auth: AuthInfo, org: str, audience: str, header: str) -> reach.Reach:
    """The answer's reach, as the op gate resolves `assistant.ask`'s (`gates.audience`):
    the audience the body or the header names, or the token's bound one. A refusal is
    raised for the route to answer and ledger, an access refusal and a bot's missing
    audience counted in `loom.auth.refusals` too, but `audience_user_rows`, as the op
    gate counts them."""
    try:
        return await reach.resolve(
            auth, org, field=audience, header=header, content=True, pinned=bool(pinned_user(auth))
        )
    except (AuthInsufficientError, AudienceRequiredError) as e:
        if e.extra.get("reason") != "audience_user_rows":
            record_auth_refusal(e, transport="http", surface="op")
        raise


async def _opened(
    row: _Row,
    namespace: str,
    payload: dict[str, Any],
    options: AskOptions,
    audience: str,
    header: str,
    charge: ratelimit.CallerCharge,
    slots: contextlib.ExitStack,
) -> runtime.Ticket:
    """The answer opened under its reach, the audience the body's `loom` object or
    `header` names: authorized, classed, its namespace's bucket and the bot's daily cost
    drawn, the org's slot held in `slots` and its set read (`runtime.open_answer`)."""
    auth, org = row.auth, row.org
    answer_reach = row.reach = await _reach(auth, org, audience, header)
    # The gate reads the reach as it does on the op path: the home namespace and each
    # namespace of the answer set are admitted only where the audience reads them too.
    with reach.bound(answer_reach):
        await row.authorize(auth, org, namespace)
        await _classify(auth, org, namespace, payload)
        # The namespace's bucket once the caller is authorized and before any cost check,
        # as the op transport draws it; the org's held slot too, before a token is minted.
        admit_route(
            runtime.ASSISTANT_OP,
            namespace,
            org=org,
            actor=auth.subject,
            traffic_class=current_traffic_class(),
            org_tier=not charge.drew_org,
        )
        await budget.admit_bot_of(auth, org)  # the daily cost of a bot behind the call
        slots.enter_context(tenant_slots.hold(org))
        return await runtime.open_answer(
            auth,
            org,
            namespace,
            turn_key=options.turn_key,
            declared=options.namespaces,
            answer_reach=answer_reach,
        )


def _charge(
    auth: AuthInfo, namespace: str, payload: dict[str, Any], slots: contextlib.ExitStack
) -> ratelimit.CallerCharge:
    """The org's and the credential's buckets, before anything is read for the answer (its
    default namespace, its authorization), given back when `slots` closes before the
    answer opens (a refusal). Not `ratelimit.charged`: `slots` may close in another
    context than this one, and the answer's tool calls must not read this charge as
    theirs (`ratelimit.org_charged`)."""
    early_class, _source = classify_cached(_classed(auth), auth.org, namespace or None, payload)
    charge = ratelimit.charge_route(
        runtime.ASSISTANT_OP, auth, traffic_class=early_class, bot=agents.bot_of(auth)
    )
    slots.callback(charge.settle)
    return charge


def _sent_namespace(row: _Row) -> str:
    """The namespace the header names, refused past the bound a call may send
    (`naming.sent_name_refusal`) once the call is charged and before the name is
    authorized or bound: `no_read`, as no caller reads a namespace of that length. The
    row is filed under no such name (`_Row.sent`)."""
    if told := sent_name_refusal("namespace", row.sent):
        raise AuthInsufficientError(told, reason="no_read")
    return row.sent


def _effective_caller(request: Request, bearer: AuthInfo, row: _Row) -> AuthInfo:
    """Who the answer is for: the token's principal, or the person `X-Loom-On-Behalf-Of`
    names, bound to the request and to `row` (its auth, and its user for an unmapped
    person). A header the bearer may not send (`effective_auth`'s PermissionError) is
    raised as `_refusal` answers it; an org-wide token is refused
    (`runtime.refuse_org_wide`)."""
    try:
        auth = effective_auth(bearer, request.headers.get("X-Loom-On-Behalf-Of") or "")
    except PermissionError as e:
        raise _refusal(e) from e
    set_current_auth(auth)
    bind_claimed_class(auth)  # a refusal's row carries the token's class claim
    row.auth = auth
    # The root carries the caller's identity, which erasure of the trace store reads.
    otel.stamp_token_identity(auth, runtime.ASSISTANT_OP, row.request_id)
    runtime.refuse_org_wide(auth)  # before anything reads under the org
    # The upstream person a trusted caller acting as itself answers, who has no Loom
    # account, is the row's user on every later exit, so a user erasure of the id finds
    # it. Not before: an org-wide token's row is under no org, which no erasure reaches.
    if unmapped := unmapped_person.named(auth, request.headers.get(unmapped_person.HEADER)):
        row.user_id = unmapped
    return auth


@router.post("/v1/assistant/chat/completions")
async def chat_completions(request: Request) -> Any:
    """One answer from the Loom assistant. Body: OpenAI's chat request (`messages`,
    `stream`) and the answer's options and audience in `loom` (`ChatAskOptions`,
    `audience`); any `model`, `conversation_id`, system message, tool or file is ignored.
    The caller needs `viewer` on the namespace. Every response echoes the answer's
    request id, the caller's `X-Request-Id` when it is one short token."""
    bearer, request_id = await _identified(request)
    # An org-wide token's `*` is no org a row can name, as the op transport keeps it out.
    org_seen = "-" if bearer.org == "*" else bearer.org
    # The answer's one trace root, ended with its row however the answer ends.
    call = invocation.open_call(
        "assistant.chat",
        request.headers,
        runtime.ASSISTANT_OP,
        origin="chat",
        transport="http",
    )
    row = _Row(bearer, org_seen, request.headers.get("X-Loom-Namespace") or "", request_id, call)
    with call.current():
        return await _answer(request, row)


async def _answer(request: Request, row: _Row) -> Any:
    """`chat_completions` once its call root is current: refused, or answered whole or
    streamed."""
    bearer = row.auth
    slots = contextlib.ExitStack()
    try:
        auth = _effective_caller(request, bearer, row)
        admission.identify(auth.org)  # the org holds the body's bytes as they arrive
        payload = await _body(request)
        # Refused before anything is spent on the answer.
        options, audience, ignored = ask_options(payload.get("loom"))
        org = auth.org
        charge = _charge(auth, row.sent, payload, slots)
        namespace = _sent_namespace(row) or await default_namespace(auth, org)
        if not namespace:
            raise ValidationError("name a namespace (X-Loom-Namespace)")
        row.bind_identity(auth, org, namespace)
        messages = runtime.admitted_messages(payload.get("messages"))
        await check_acted_for(auth, org)
        header = request.headers.get(reach.AUDIENCE_HEADER) or ""
        ticket = await _opened(row, namespace, payload, options, audience, header, charge, slots)
        charge.kept = True  # the answer opened: the early charge is spent
        row.call.admitted(org, namespace)  # the root named `-` until the gate admitted it
    except (LoomServerError, HTTPException, PermissionError) as e:
        slots.close()
        refused = _refusal(e)
        row.write(refused)  # a refused answer leaves its row, as a refused op does
        raise _answered(refused, row.request_id) from e
    except BaseException as e:  # noqa: BLE001 — `_raise_failure` raises it, answered or as it is
        slots.close()
        # INTERNAL_ERROR as the op transport records it, or HTTP_499 for a cancellation.
        row.write(e)
        _raise_failure(e, row.request_id)
    held = _Held(ticket, row, slots, ignored)
    try:
        await note_restricted_access(
            auth, op=runtime.ASSISTANT_OP, org=org, namespace=namespace, transport="http"
        )
    except BaseException as e:  # noqa: BLE001 — `_raise_failure` raises it, answered or as it is
        await held.close(e)
        _raise_failure(e, row.request_id)
    # Only a streamed answer sends its steps and the end of its text while it runs (a whole
    # one sends neither).
    if payload.get("stream"):
        chunks = runtime.stream(ticket, messages, held.answer, progress=True, options=options)
        return _AnswerStream(_streamed(chunks, held), held)
    return await _whole(runtime.stream(ticket, messages, held.answer, options=options), held)


async def _streamed(chunks: AsyncIterator[bytes], held: _Held) -> AsyncIterator[bytes]:
    try:
        while True:
            # A disconnect can close this iterator from another task. Finish the
            # publication context before yielding control to the response sender.
            with request_tail.publication_group() as publication:
                try:
                    chunk = await anext(chunks)
                except StopAsyncIteration:
                    break
                publication.commit()
            if chunk == b"data: [DONE]\n\n":
                await chunks.aclose()  # type: ignore[attr-defined]
                await held.close(None)
                await request_tail.publish_current()
            yield chunk
    except (ClientDisconnect, request_tail.RequiredTailError):
        raise
    except Exception as e:  # noqa: BLE001 — a failure after the headers is an event, never a cut
        # Headers are sent: the error event and the row carry the failure, one no check
        # names as an internal error.
        failure = e if isinstance(e, LoomServerError) else _internal(e, held.row.request_id)
        await chunks.aclose()  # type: ignore[attr-defined]
        await held.close(e)
        await request_tail.settle_current()
        held.finished = True
        yield runtime.error_event(failure)
        return
    finally:
        await chunks.aclose()  # type: ignore[attr-defined]
    held.finished = True


async def _whole(chunks: AsyncIterator[bytes], held: _Held) -> JSONResponse:
    answer = held.answer
    error: BaseException | None = None
    try:
        with request_tail.publication_group() as publication:
            try:
                async for _ in chunks:
                    pass
            except BaseException as e:
                error = e
                raise
            finally:
                await held.close(error)
            publication.commit()
    except BaseException as e:  # noqa: BLE001 — `_raise_failure` raises it, answered or as it is
        _raise_failure(e, held.row.request_id)
    done = answer.completion
    assert done is not None, "an answer that ended passed its checks"
    # Built through the route's pinned answer, which leaves out `mirrored`, `audience`,
    # `live`, `screen_withheld` and `ignored_args` unless set.
    whole = ChatCompletionAnswer(
        mirrored=answer.mirrored,
        id=answer.run_id,
        object="chat.completion",
        # The model the answer ran on, not the one the settings name now.
        model=done.model,
        choices=[
            ChatChoice(
                index=0,
                message=ChatAnswerMessage(role="assistant", content="".join(answer.text)),
                finish_reason="stop",
            )
        ],
        citations=answer.citations,
        support=answer.support,
        unknown_names=answer.unknown_names,
        **runtime.read_echo(answer),
        searched=answer.searched,
        coverage=answer.coverage,
        wrapped_up=answer.wrapped_up,
        not_checked=answer.not_checked,
        history_used=answer.history_used,
        charts=answer.charts,
        charts_dropped=answer.charts_dropped,
        clarification=answer.clarification,
        usage=ChatUsage(
            prompt_tokens=answer.prompt_tokens,
            completion_tokens=answer.completion_tokens,
            total_tokens=answer.prompt_tokens + answer.completion_tokens,
        ),
        completion=done,
        screen_withheld=answer.screen_withheld,
        ignored_args=answer.ignored_args,
    )
    return JSONResponse(
        whole.model_dump(mode="json"),
        headers={"X-Request-Id": held.row.request_id, **_ignored_header(answer.ignored_args)},
    )


def attach(app: Any) -> None:
    app.include_router(router)
    from server.assistant.app import tools

    tools.set_app(app)
