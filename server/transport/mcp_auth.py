"""MCP request authentication and the pre-dispatch access screen: bearer
verification, the per-mode auth rule, the 401 / 503 answers with their
`WWW-Authenticate` challenge, and the org / namespace screen of an
authenticated `tools/call`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import Request, Response

from server.auth import authz, bot_flags
from server.auth.authz import ActedForRefused, may_act_in_org
from server.auth.context import caller_org
from server.auth.fanout import knowledge_search_reads_collections
from server.code.app.source import resolve_code_source, unbound_connection
from server.code.domain.scope import set_code_scope
from server.core.errors import (
    ORG_REFUSED,
    LoomServerError,
    UnknownBranchError,
    WrongCellError,
    classified,
    unverified_class,
)
from server.core.listed_names import NAME_NOT_SHOWN, quoted_name, shown_name
from server.core.naming import RESERVED_REFUSED, is_reserved_name, present
from server.core.nesting import MAX_NESTING, nests_past
from server.identity.app.namespace_membership import kept_from
from server.memory.domain.request_repo import (
    set_request_branch,
    set_request_client,
    set_request_lineage,
    set_request_repo,
    set_request_repos,
)
from server.observability.consumer import ASSISTANT_CONSUMER
from server.operations.base import Role
from server.operations.toolsets import namespace_from_connection
from server.transport.arg_check import SEARCH_NAMESPACE_DROPPED
from server.transport.code_answers import unknown_namespace
from server.transport.mcp_config import (
    _TRANSPORT_ERROR_ID,
    INVALID_REQUEST,
    TOOL_EXEC_FAILED,
    _err,
    _ok,
)
from server.transport.mcp_op import invalid_request_id
from server.transport.mcp_schemas import set_tool_loading
from server.transport.namespace_resolve import UNKNOWN_NAMESPACE

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo, TokenError


async def _may_read(auth: AuthInfo, org: str, ns: str) -> tuple[bool, bool]:
    """(allowed, unverified): `gates.may_read`, the one check both transports make."""
    from server.transport import gates

    return await gates.may_read(auth, org, ns)


# Where a person asks for a memory namespace's grant in the dashboard, in the namespace
# refusals only (access_refusal words a code or tracker index's refusal).
DASHBOARD_REQUEST = (
    "(namespace picker → Find public namespaces to join; for a private namespace, "
    "search its exact name on the Namespaces in your org page)"
)
# The next step for a namespace the token may not read. A namespace that does not exist
# is refused alike, so the step is the same for both and confirms neither.
NAMESPACE_NEXT = (
    "Call namespace.list_accessible (through loom_op) to check which namespaces "
    "this token can read and its role in each. A scoped token may have less "
    "access than the memberships shown by namespace.list_mine"
)


def _not_accessible_result(
    tool_name: Any,
    auth: Any,
    ns: str,
    *,
    org: str,
    assistant: bool = False,
    unverified: bool = False,
    away: bool = False,
    role: Role = Role.VIEWER,
) -> dict[str, Any]:
    """A namespace the token may not read in `org`, the org the call acts in (a code or
    tracker index's refusal names it), refused to a call needing `role`. `assistant`: the
    connection is the assistant toolset, which reaches no loom_op and whose loom_search
    reads only the connection's default namespace, the first the token names and may read,
    so neither is suggested.
    `away`: the call acts in an org other than the caller's, where no default fills an
    omitted namespace, so omitting it is not suggested.
    `unverified`: the check itself failed (a grant could not be read), so a collection's
    refusal asks for no grant: the caller may hold one and should retry. A plain
    namespace's refusal is the same either way."""
    from server.transport import access_refusal as ar

    if ar.is_plane_tool(str(tool_name or "")):
        # One answer whether or not the check ran: a restricted code namespace is refused
        # before the grant read that fails.
        noted = authz.wielding_admits(auth, role, org, ns)
        return ar.mcp_result(ar.refusal(auth, org, ns, noted=noted))
    if is_reserved_name(ns):
        # No grant admits a mirror's or a code store's name, so no advice could work: the
        # gate's reason, as HTTP gives it. The form is fixed, so naming it confirms nothing.
        return _refusal_body(RESERVED_REFUSED, ns, auth, org, role)
    from server.auth import sharing

    # Someone else's personal collection takes no grant: no advice could work. Any other
    # collection is shared by grants, never joined; the words are the same whether or not
    # it exists.
    collection = sharing.is_collection(ns)
    noun = "collection" if collection else "namespace"
    not_listed = f"{noun} {ns!r} is not in your accessible list."
    if sharing.is_personal(ns):
        return _refusal_body(not_listed, ns, auth, org, role)
    if unverified and collection:
        return _refusal_body(
            not_listed, ns, auth, org, role, **unverified_class("NAMESPACE_NOT_ACCESSIBLE", True)
        )
    creator = ""
    if collection:
        # A delegated token's creator needs the role too, as the gate says.
        if getattr(auth, "creator", None):
            creator = " This token's creator must be active and hold a grant on it too."
        # A token its own claim caps is told both what it needs, from the token alone (what
        # its grants reach on a collection it cannot see would confirm the collection).
        needs = sharing.claim_cap(auth, org, ns, Role.VIEWER)
        if needs:
            return _refusal_body(
                f"collection {ns!r} is not in your accessible list: {needs}, and"
                f" {quoted_name(getattr(auth, 'subject', ''))} must hold a grant of at least viewer"
                f" on it or a collection above it (directly, through a group or to everyone)."
                f"{creator}",
                ns,
                auth,
                org,
                role,
            )
    msg = not_listed
    grant = f"a grant from the dashboard {DASHBOARD_REQUEST}"
    omit = "Omit the namespace argument to use your default namespace"
    if assistant:
        if collection:
            msg += (
                f" Ask the collection's admin for a grant on it or a collection above it.{creator}"
            )
        elif away:
            msg += f" Request {grant}."
        else:
            msg += f" {omit}, or request {grant}."
    elif collection:
        # Never "omit the namespace": a write meant for the collection would land in the
        # default namespace instead.
        msg += (
            " Ask the collection's admin for a grant on it or a collection above it; the op "
            f"collection.list (through loom_op) lists the collections you can read.{creator}"
        )
    else:
        msg += f" Next: {NAMESPACE_NEXT}."
        if away:
            msg += f" Request {grant}.{creator}"
        else:
            reads = (
                "your namespaces and the collections you can read"
                if knowledge_search_reads_collections()
                else "your namespaces"
            )
            msg += f" {omit} (loom_search reads {reads}), or request {grant}.{creator}"
        return _refusal_body(msg, ns, auth, org, role, next=NAMESPACE_NEXT)
    return _refusal_body(msg, ns, auth, org, role)


def _refusal_body(
    msg: str, ns: str, auth: AuthInfo | None, org: str, role: Role, **extra: Any
) -> dict[str, Any]:
    """The screen's refusal in `org` of a call needing `role` on a namespace the caller
    cannot read. The screen gets a yes or no from the gate, not its message, so it says
    itself when the token holds a `platform_admin` it does not wield
    (`authz.wielding_admits`): from the token and the name alone, so the answer is the same
    whether or not the namespace exists, and never above a read."""
    msg = authz.unwielded_note(msg, authz.wielding_admits(auth, role, org, ns), auth)
    body = {"error": msg, "code": "NAMESPACE_NOT_ACCESSIBLE", "namespace": ns, **extra}
    return {"content": [{"type": "text", "text": msg}], "isError": True, "structuredContent": body}


def _ledger_refusal(
    tool_name: Any,
    auth: AuthInfo,
    *,
    error_code: str,
    org: str = "",
    server_fault: bool = False,
    consumer: str = "",
) -> None:
    from server.transport.mcp_ledger import emit_token_refusal
    from server.transport.mcp_op import TOOLS_BY_NAME

    op = TOOLS_BY_NAME.get(str(tool_name or ""))
    if op is not None:
        emit_token_refusal(
            op.name,
            auth,
            error_code=error_code,
            org=org,
            server_fault=server_fault,
            consumer=consumer,
        )


async def _plane_namespace(
    tool_name: Any,
    auth: Any,
    ns: str,
    org: str,
    *,
    role: Role = Role.VIEWER,
    given_unverified: bool = False,
) -> tuple[str | dict[str, Any] | None, bool]:
    """For a code/tracker tool's inaccessible `namespace`: the namespace it
    resolves to (and the resolution noted for the result),
    the unknown name's answer when it names nothing, or None when it
    exists (the caller refuses as before). A repository's name the caller
    cannot read is refused on the real namespace; a commit-hash near miss
    resolves only to a namespace the caller reads. A restricted or closed namespace the
    listings keep from the caller (`namespace_membership.kept_from`) counts as no name:
    given or matched, the call is answered as if it were not configured, but only on reads
    that all ran: where the gate's check or `kept_from`'s read on such a name failed, no other
    name is tried and the call gets the unknown name's answer as the server's. Beside
    it, whether that refusal was made because a read it needed failed. `org`: the org
    the call acts in, where the name resolves; one the token may not act in, or none
    (the resolver reads an empty org as every org), resolves nothing, so every name is
    refused on the name as given. `role`: the one the call needs. `given_unverified`:
    whether the gate's check on `ns` itself could not run."""
    from server.code.domain.index.repos import registry_unread
    from server.transport import access_refusal as ar
    from server.transport import namespace_resolve as nr
    from server.transport.mcp_op import TOOLS_BY_NAME

    if not ar.is_plane_tool(str(tool_name or "")):
        return None, False
    if is_reserved_name(ns):
        return None, False  # a mirror's or a code store's name: refused as given, as on HTTP
    if not org or not may_act_in_org(auth, org):
        return None, False  # another org's names are not this token's to confirm or list
    if registry_unread() and str(tool_name or "").startswith("loom_code_"):
        return None, False  # which code names exist is not known yet: refuse as before
    known = nr.known_namespaces(org)
    # A write that did nothing stays an error; a read of no index is a plain answer.
    op = TOOLS_BY_NAME.get(str(tool_name or ""))
    code_read = op is not None and op.name.startswith("code.") and op.read_only
    # Each configured name the gate refuses is checked against the listings before it
    # answers, and one they keep from the caller leaves `known`, so the next match is
    # the one an unconfigured name would get. Only refused names are read for.
    # ponytail: one candidate at a time, so a short name matching k hidden branches makes
    # k gate, directory-row and standing reads in turn; read the rows and the standing of
    # every `nr.match` candidate in one statement each if refusals show up in the latency.
    kept: set[str] = set()

    async def told_of(name: str) -> tuple[bool, bool]:
        """Whether the caller is told of `name`, and whether a read that decided it
        failed. A name it is kept from leaves `known`."""
        hidden, failed = await kept_from(auth, org, name)
        if hidden:
            kept.add(name)
            del known[name]
        return not hidden, failed

    async def unknown(unverified: bool, unchecked: set[str]) -> tuple[dict[str, Any] | None, bool]:
        if registry_unread():
            return None, False  # a code name not listed yet is no unknown name: refuse as before
        naming = await authz.naming_predicate(auth, org)
        names = [
            s
            for s in nr.suggestable(org, naming, trackers=not code_read)
            if s not in unchecked and s not in kept
        ]
        # A code read of a repository no index holds must not be sent to another one: it
        # is offered the names near its own, else the connection's own repository, which
        # `names` leaves out where it is restricted or closed, for its members too.
        near = nr.suggest(ns, names, fill=not code_read)
        if code_read and not near and not unbound_connection():
            source = await resolve_code_source(org, "", auth)
            if source.basis == "scope" and source.namespace not in unchecked | kept:
                near = [source.namespace]
        if code_read:
            return unknown_namespace(ns, near), unverified
        return nr.unknown_result(ns, near, org), unverified

    if ns in known:
        told, failed = await told_of(ns)
        if told:
            return None, False
        if failed or given_unverified:
            return await unknown(True, set())  # a read failed: no other name is tried
    branches = nr.default_branches(org)
    while to := nr.match(ns, known, default_branch=branches):
        allowed, unverified = await _may_read(auth, org, to)
        if allowed:
            nr.RESOLVED.set({"from": ns, "to": to})
            return to, False
        told, failed = await told_of(to)
        if told:
            refused = _not_accessible_result(
                tool_name, auth, to, unverified=unverified, org=org, role=role
            )
            return refused, unverified
        if failed or unverified:
            return await unknown(True, set())  # a read failed: no other name is tried
    # The same name with a longer or shorter commit hash. Only what the caller reads
    # counts, so a namespace it cannot read neither resolves nor changes the answer.
    checks = {c: await _may_read(auth, org, c) for c in nr.revision_matches(ns, known)}
    near = [c for c, (allowed, _) in checks.items() if allowed]
    # A check that could not run leaves the matches unknown: the call resolves to none,
    # and the refusal, the one an unconfigured name gets, names no unchecked match.
    unchecked = {c for c, (_, unverified) in checks.items() if unverified}
    if len(near) == 1 and not unchecked:
        nr.RESOLVED.set({"from": ns, "to": near[0]})
        return near[0], False
    return await unknown(bool(unchecked), unchecked)


async def _verify_bearer(request: Request) -> AuthInfo | None:
    """Verify the JWT on an MCP request.

    The token comes from the ``Authorization`` header only, under the ``Bearer``
    or ``DPoP`` scheme. A token in the URL is never read: request lines land in
    proxy and access logs, so a URL credential would be written to disk in the clear.

    Returns AuthInfo on success, None when the request carries no
    credential. Raises TokenError on a malformed or invalid one (the caller
    answers 401), and PermissionError for an end-user token (403: it is valid,
    and a 401 would make the client drop it).
    """
    # The checkout's code namespace, when the client's headers
    # helper named one; applied to namespace-less code.* calls. Read here, on
    # the same per-request path that reads the bearer.
    set_code_scope(request.headers.get("x-loom-code-scope"))
    # The checkout's repository and the coding-agent client: a memory the repository's
    # instruction file already carries for that client is left out of what is served.
    set_request_repo(request.headers.get("x-loom-repo"))
    set_request_client(request.headers.get("x-loom-client"))
    # And its line of work, which serves a session- or branch-scoped memory on it.
    set_request_lineage(request.headers.get("x-loom-lineage"))
    set_request_branch(request.headers.get("x-loom-branch"))
    # Every repository the checkout answers to: another's memories are not served there.
    set_request_repos(request.headers.get("x-loom-repo-ids"))
    # Whether the client asks for no tool schema loaded upfront (a plugin connection).
    set_tool_loading(request.headers.get("x-loom-tool-loading"))
    from server.auth.bearer import bearer_token
    from server.auth.gateway import is_end_user
    from server.auth.jwt import authenticate_token

    token = bearer_token(request.headers.get("authorization"))
    if token is None:
        return None
    auth = await authenticate_token(token)
    if is_end_user(auth):
        # An end user's service calls the HTTP API, which maps `@me` and its downloads.
        raise PermissionError("an end-user token calls the HTTP API (/v1/<op>), not MCP")
    return auth


def _requires_auth(method: str, mode: str) -> bool:
    """Whether `method` requires a verified bearer under the given auth mode.

    `mode` is one of:
      - "required":       every method requires a bearer (default).
      - "discovery_only": initialize / tools/list / ping are open; tools/call needs auth.
      - "open":           no method requires auth (trusted-network only).
    """
    if mode == "open":
        return False
    if mode == "discovery_only":
        return method == "tools/call"
    # "required" (default) — every observable method needs a bearer: the listings, the
    # handshake, `server/discover` (so it is never answered unauthenticated while
    # `initialize` is gated), the prompt and the primer resource. Only notifications,
    # which carry no answer, pass.
    return not method.startswith("notifications/")


def _oauth_challenge_header(request: Request) -> str:
    """`WWW-Authenticate` value pointing a native MCP connector at the
    protected-resource metadata, so it can discover the authorization server and
    start the browser OAuth sign-in. Same base as the discovery route
    (`server.auth.oauth.issuer`) so the advertised URL can't drift: on an org host its
    own metadata."""
    from server.auth.oauth import issuer

    prm = f"{issuer(request)}/.well-known/oauth-protected-resource"
    return f'Bearer resource_metadata="{prm}"'


def _effective_auth_mode() -> str:
    """`mcp_auth_mode`, collapsed to "open" when the deployment runs without auth."""
    from server.settings import settings

    return settings.mcp_auth_mode if settings.auth_actually_required() else "open"


def _echo_request_id(payload: Any) -> str | int:
    """Id for a transport-level JSON-RPC error frame.

    MCP narrows `JSONRPCError.id` to string | number, so the reference
    TypeScript SDK's `JSONRPCMessageSchema.parse` rejects an `id: null` frame
    with a zod union error and the client never shows our message. Echo the
    first id of the payload an answer can return (`invalid_request_id`); fall
    back to the transport's own when it holds none (a notification, a body that
    isn't JSON-RPC at all, or ids the rule refuses).
    """
    reqs = payload if isinstance(payload, list) else [payload]
    for req in reqs:
        if isinstance(req, dict) and "id" in req and not invalid_request_id(req):
            rid: str | int = req["id"]
            return rid
    return _TRANSPORT_ERROR_ID


def _first_method_requiring_auth(payload: Any, mode: str) -> str | None:
    """The first method in the payload that `mode` gates, as the words the refusal names it
    by (the method when it can be listed, else `the request`), or None."""
    reqs = payload if isinstance(payload, list) else [payload]
    for req in reqs:
        method = req.get("method", "") if isinstance(req, dict) else ""
        if _requires_auth(str(method or ""), mode):
            return shown_name(method) or "the request"
    return None


def _bearer_challenge(
    request: Request, *, invalid_token_reason: str | None, needs_proof: bool = False
) -> str:
    """RFC 6750 `WWW-Authenticate` value for an MCP 401.

    Always carries `realm="loom"`. A present-but-invalid token adds
    `error="invalid_token"` + `error_description` (RFC 6750 §3.1); a missing
    token adds no error code. With OAuth on, the `resource_metadata` pointer
    stays so a native connector can still discover the authorization server.
    `needs_proof`: a token bound to a proof key was sent without a valid proof, so a
    `DPoP` challenge (RFC 9449) follows the bearer one.
    """
    from server.auth import dpop
    from server.settings import settings

    params = ['realm="loom"']
    if settings.oauth_enabled:
        params.append(_oauth_challenge_header(request).removeprefix("Bearer "))
    if invalid_token_reason is not None:
        # quoted-string: printable, no quotes or backslashes.
        desc = "".join(ch for ch in invalid_token_reason if ch.isprintable() and ch not in '"\\')
        params.append('error="invalid_token"')
        params.append(f'error_description="{desc}"')
    challenge = "Bearer " + ", ".join(params)
    return f"{challenge}, {dpop.CHALLENGE}" if needs_proof else challenge


def _reject_unauthenticated(
    request: Request,
    response: Response,
    payload: Any,
    *,
    message: str,
    refused: TokenError | None = None,
) -> dict[str, Any]:
    """401 + `WWW-Authenticate` + a JSON-RPC error frame whose id is never null, its
    `data` naming the refusal's `reason` (`missing` with no token) as HTTP's 401 does.

    An authentication failure is an HTTP-level fact — the MCP Authorization
    spec has invalid or expired tokens answered with 401 — and does not depend
    on whether this deployment runs an authorization server.
    """
    from server.observability.metrics import auth_refusal_reason

    if refused is None:  # a refused token was counted by _token_refused
        _record_refusal(None, payload)
    from server.auth.dpop import PROOF_REASONS

    reason = auth_refusal_reason(refused)
    response.status_code = 401
    response.headers["WWW-Authenticate"] = _bearer_challenge(
        request,
        invalid_token_reason=None if refused is None else f"{reason}: {refused}",
        needs_proof=reason in PROOF_REASONS,
    )
    detail = {"code": "AUTH_INVALID", "message": message, "reason": reason}
    return _err(_echo_request_id(payload), INVALID_REQUEST, message, classified(detail, 401))


def _record_refusal(error: BaseException | None, payload: Any) -> None:
    """One `loom.auth.refusals` tick per tools/call with an `id` the refused POST carried
    (`op`: each would have written a counted ledger row), or one `other` tick for a POST
    with none (initialize, tools/list, ping, a message with no `id`, a session's DELETE)."""
    from server.observability.metrics import record_auth_refusal

    messages = payload if isinstance(payload, list) else [payload]
    calls = sum(
        1 for m in messages if isinstance(m, dict) and "id" in m and m.get("method") == "tools/call"
    )
    if calls:
        record_auth_refusal(error, transport="mcp", surface="op", n=calls)
    else:
        record_auth_refusal(error, transport="mcp")


def _not_on_mcp(response: Response, payload: Any, error: PermissionError) -> dict[str, Any]:
    """The 403 for a valid token MCP does not serve (an end-user token)."""
    _record_refusal(error, payload)
    response.status_code = 403
    return _err(
        _echo_request_id(payload),
        INVALID_REQUEST,
        "an end-user token calls the HTTP API (/v1/<op>), not MCP",
    )


def _audience_header_refused(
    request: Request, response: Response, payload: Any
) -> dict[str, Any] | None:
    """The 403 `audience_unsupported` for a request whose `X-Loom-Audience` names an
    audience; None for one that sends none. One connection serves many turns, so a tool
    call names its audience in its own `audience` argument: the header is refused, never
    read as every turn's audience nor left out of an answer for the caller alone."""
    from server.auth.bearer import audience_unsupported
    from server.auth.reach import header_names_audience

    if not header_names_audience(request.headers):
        return None
    refused = audience_unsupported(
        "MCP takes an audience in a tool call's `audience` argument, not the "
        "X-Loom-Audience header: send the request without the header"
    )
    _record_refusal(refused, payload)
    response.status_code = 403
    return _err(
        _echo_request_id(payload),
        INVALID_REQUEST,
        refused.message,
        classified(refused.to_detail(), 403),
    )


def _served_without_token(request: Request, error: TokenError) -> bool:
    """Whether open mode serves a request whose bearer failed verification as one with no
    token, so a client with a mis-templated header still works: not a bearer this process
    cannot judge yet (`AuthUnavailable`), not a person SCIM refuses, and not an answer
    token or one delegated from one (`claims_answer_token`). A bearer it cannot judge may
    be a valid narrowed token, a bot's or one pinned to a user or to namespaces: served
    with no token its call would run unnarrowed; refused, it retries until the process
    judges it, as on HTTP. The revocation list and the keyring are read at boot and
    refreshed in every auth mode, so a mis-templated header is refused only until a read
    lands. An answer's tool calls read under its viewer token for one namespace; served
    with no token they would read any namespace the call names, so that bearer is
    refused."""
    from server.auth.answer_tokens import claims_answer_token
    from server.auth.bearer import bearer_token
    from server.auth.jwt import AuthUnavailable, TokenError

    if isinstance(error, AuthUnavailable) or error.reason == "provisioning":
        return False
    try:
        token = bearer_token(request.headers.get("authorization"))
    except TokenError:
        return True
    return token is None or not claims_answer_token(token)


def _token_refused(
    request: Request, response: Response, payload: Any, error: TokenError
) -> dict[str, Any]:
    """The answer to a bearer that failed verification. A revocation list that has
    not loaded yet is a 503 + Retry-After: the token may be good, and a 401 would
    make the client discard it and re-authenticate. A bot whose flags this server
    cannot enforce is answered the same, with its reason."""
    from server.auth.bearer import unavailable_reason
    from server.auth.jwt import AuthUnavailable

    _record_refusal(error, payload)
    if isinstance(error, AuthUnavailable):
        response.status_code = 503
        response.headers["Retry-After"] = str(error.retry_after_s)
        said = {"code": "AUTH_UNAVAILABLE", "message": str(error), **unavailable_reason(error)}
        data = classified(said, 503)
        return _err(_echo_request_id(payload), TOOL_EXEC_FAILED, str(error), data)
    return _reject_unauthenticated(
        request, response, payload, message=f"unauthenticated: {error}", refused=error
    )


async def _screen_tool_call(
    req: dict[str, Any], auth: AuthInfo, *, consumer: str = ""
) -> dict[str, Any] | None:
    """The pre-dispatch screen of an authenticated `tools/call`: the call's
    `org` must be one the token may act in (ORG_MISMATCH), and a `namespace`
    the gate would not let it read is refused (NAMESPACE_NOT_ACCESSIBLE) — a
    code/tracker tool's resolves to the namespace it names, rewritten into
    the arguments in place. Returns the
    refusal response, or None to dispatch. A malformed `params` /
    `arguments` passes through: `_dispatch_request` answers it. `consumer`: the one the
    connection names, which a refusal row carries below a token's claim."""
    from server.transport import namespace_resolve as nr
    from server.transport.mcp_op import TOOLS_BY_NAME

    # The resolution note and the dropped namespace are this call's: a batch runs its
    # entries in one task, so the previous entry's would otherwise reach this result.
    nr.RESOLVED.set(None)
    SEARCH_NAMESPACE_DROPPED.set(False)
    params = req.get("params")
    args = params.get("arguments") if isinstance(params, dict) else None
    if not isinstance(params, dict) or not isinstance(args, dict):
        return None
    # A blank or "-" org or namespace names none, as the gates read it.
    req_org = present(args.get("org"))
    req_ns = present(args.get("namespace"))
    # loom_search (`namespace_from_connection`) addresses the caller's home and reads its
    # own memory namespaces (`server.auth.fanout`), so strip any namespace arg rather than
    # reject the call, and let the handler run with defaults. The answer names it in
    # `ignored_args`, so the caller knows it searched elsewhere.
    tool_name = params.get("name")
    op = TOOLS_BY_NAME.get(str(tool_name or ""))
    if op is not None and namespace_from_connection(op.name) and req_ns:
        args.pop("namespace", None)
        req_ns = None
        SEARCH_NAMESPACE_DROPPED.set(True)

    # The one cross-org rule (a token that wields platform_admin acts in any org).
    if req_org and not may_act_in_org(auth, req_org):
        # result-with-isError, not a JSON-RPC error frame (clients
        # drop conversation state on those) — so the agent reads
        # the message and can recover. Ledgered in the token's org, never
        # the one the call named.
        _ledger_refusal(tool_name, auth, error_code="ORG_MISMATCH", consumer=consumer)
        msg = authz.unwielded_note(
            f"token org {quoted_name(auth.org)} != request org {quoted_name(req_org)}",
            authz.wielding_admits(auth),
            auth,
        )
        return _ok(
            req.get("id"),
            {
                "content": [{"type": "text", "text": msg}],
                "isError": True,
                "structuredContent": {"error": msg, "code": "ORG_MISMATCH"},
            },
        )
    target_org = req_org or auth.org
    if not req_ns:
        return None
    from server.transport.mcp_identity import acting_org

    if op is not None and bot_flags.refuses_op(auth, op):
        # A grants-only bot's call outside the grant ops, which the op gate refuses
        # whatever it names: no namespace is read for it, so a namespace that exists is
        # answered as one that does not.
        return None
    if op is not None and nests_past(args.get("namespace"), MAX_NESTING):
        # A namespace nested too deep is no name to screen: dispatch refuses it by name
        # before validation (`named_argument_error`), as HTTP does before its gates, and
        # no step before that rewrites a namespace the call names.
        return None
    acting = acting_org(op, args, auth) if op is not None else req_org
    # The namespace is read in the org the handler runs in, as the gate reads it: the one
    # the defaults fill in (an org-wide token's sign-up org), or a plane's.
    read_org = acting or target_org
    # No default fills an omitted namespace outside the caller's own org.
    away = acting not in (None, caller_org(auth))

    # A tool that is no op (`loom_activate`, an unknown name) is screened as a read.
    role = op.required_role if op is not None else Role.VIEWER
    try:
        return await _screen_namespace(
            req, tool_name, args, auth, target_org, read_org, req_ns, consumer, away=away, role=role
        )
    except ActedForRefused as e:
        # The subject's refusal, answered as the op gate's (no namespace, index reason or
        # note) and recorded in the org the call acts in.
        from server.transport.gates import ROLE_REFUSAL_CODE
        from server.transport.mcp_call import forbidden_result

        _ledger_refusal(
            tool_name, auth, error_code=ROLE_REFUSAL_CODE, org=target_org, consumer=consumer
        )
        return _ok(req.get("id"), await forbidden_result(op, e, auth, target_org, req_ns))
    except (WrongCellError, *ORG_REFUSED) as e:
        # Another cell's org, or one the org registry refuses, as a tool result: escaping,
        # it would answer a bare HTTP error with no JSON-RPC frame and lose the batch's
        # other answers.
        from server.transport.mcp_refusals import refusal_result

        _ledger_refusal(tool_name, auth, error_code=e.code, org=target_org, consumer=consumer)
        return _ok(req.get("id"), refusal_result(e))
    except LoomServerError as e:
        # A read the check could not make past its cache (a 503): counted
        # against the server, then raised.
        _ledger_refusal(tool_name, auth, error_code=e.code, org=target_org, consumer=consumer)
        raise


async def _branch_namespace(
    req: dict[str, Any],
    tool_name: Any,
    args: dict[str, Any],
    auth: AuthInfo,
    target_org: str,
    org: str,
    req_ns: str,
    consumer: str,
    *,
    role: Role,
) -> str | dict[str, Any] | None:
    """For the `namespace` of a tool that may name a branch (`nr.names_branch`) spelled
    `<repository>@<branch>` (as `gates.with_branch_name` reads it on every transport):
    the namespace of that branch, written into `args`; the UNKNOWN_BRANCH result,
    ledgered, for a branch the caller cannot read; the refusal of the name given,
    ledgered as the server's, when a read check could not run; None for any other name.
    `org` is the one the branch resolves in, `gates.org_for_op`'s, as on HTTP."""
    from server.transport import namespace_resolve as nr
    from server.transport.mcp_op import TOOLS_BY_NAME

    op = TOOLS_BY_NAME.get(str(tool_name or ""))
    if "@" not in req_ns or op is None or not nr.names_branch(op.name):
        return None

    async def readable(ns: str) -> tuple[bool, bool]:
        return await _may_read(auth, org, ns)

    async def hidden(ns: str) -> tuple[bool, bool]:
        return await kept_from(auth, org, ns)

    try:
        to = await nr.resolve_branch(org, req_ns.strip(), readable, hidden)
    except UnknownBranchError as e:
        from server.transport.mcp_refusals import refusal_result

        _ledger_refusal(tool_name, auth, error_code=e.code, org=target_org, consumer=consumer)
        return _ok(req.get("id"), refusal_result(e))
    except ActedForRefused:
        raise  # the subject's, which the screen answers
    except PermissionError:
        refusal = _not_accessible_result(
            tool_name, auth, req_ns, org=org, unverified=True, role=role
        )
        code = str(refusal["structuredContent"]["code"])
        _ledger_refusal(
            tool_name, auth, error_code=code, org=target_org, server_fault=True, consumer=consumer
        )
        return _ok(req.get("id"), refusal)
    if to:
        args["namespace"] = to
    return to


async def _screen_namespace(
    req: dict[str, Any],
    tool_name: Any,
    args: dict[str, Any],
    auth: AuthInfo,
    target_org: str,
    read_org: str,
    req_ns: str,
    consumer: str,
    *,
    away: bool,
    role: Role,
) -> dict[str, Any] | None:
    """The screen's namespace check: None when the caller may read `req_ns`
    (or the code/tracker index it resolves to, written into `args`), else
    the refusal, ledgered in `target_org`. `read_org`: the org the call acts in, where
    its branch resolves and its namespace is read (a code or tracker call that omits
    `org` acts in its plane's, as on HTTP). `away`: the call acts in an org other than
    the caller's. `role`: the one the call needs, which decides a refusal's note.
    A name that cannot be listed (`shown_name`) is refused first, on any tool, before the
    branch, the grants or the registry are read."""
    if shown_name(req_ns) is None:
        # No namespace has such a name, so no role admits the call and no next step
        # applies: fixed words and no `namespace` field, which confirm nothing.
        msg = f"namespace {NAME_NOT_SHOWN} is not in your accessible list."
        code = "NAMESPACE_NOT_ACCESSIBLE"
        _ledger_refusal(tool_name, auth, error_code=code, org=target_org, consumer=consumer)
        content = [{"type": "text", "text": msg}]
        body = {"error": msg, "code": code}
        return _ok(req.get("id"), {"content": content, "isError": True, "structuredContent": body})
    # A call in no org has no branch to resolve, as `gates.with_branch_name` reads it.
    branch: str | dict[str, Any] | None = None
    if read_org:
        branch = await _branch_namespace(
            req, tool_name, args, auth, target_org, read_org, req_ns, consumer, role=role
        )
    if isinstance(branch, dict):
        return branch  # UNKNOWN_BRANCH
    req_ns = branch or req_ns
    allowed, given_unverified = await _may_read(auth, read_org, req_ns)
    if not allowed:
        # A code/tracker tool's `namespace` that is not a namespace resolves
        # to one or says so — never the claim text meant for a real refusal.
        resolved, resolved_unverified = await _plane_namespace(
            tool_name, auth, req_ns, read_org, role=role, given_unverified=given_unverified
        )
        if isinstance(resolved, str):  # a namespace the caller may read
            args["namespace"] = resolved
            return None
        # The refusal to answer, and whether the check that made it was unverified.
        if isinstance(resolved, dict):  # on the name it resolved to, or an unknown name
            refusal, unverified = resolved, resolved_unverified
        else:  # on the name given
            refusal = _not_accessible_result(
                tool_name,
                auth,
                req_ns,
                assistant=consumer == ASSISTANT_CONSUMER,
                unverified=given_unverified,
                away=away,
                org=read_org,
                role=role,
            )
            unverified = given_unverified
        # A code read of an unknown name is answered with no `code` (`code_answers`).
        code = str(refusal["structuredContent"].get("code") or UNKNOWN_NAMESPACE)
        # The org the token may act in, as HTTP records the same refusal.
        _ledger_refusal(
            tool_name,
            auth,
            error_code=code,
            org=target_org,
            server_fault=unverified,
            consumer=consumer,
        )
        return _ok(req.get("id"), refusal)
    # Readable: the op's own gate enforces the role it requires.
    return None
