"""The outcome of an MCP `tools/call` once the handler ran: span scope and
retrieval-quality telemetry, the success response and its
post-handler rows, the failure answer, and the mentor's hint.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable, Mapping
from functools import cache
from typing import TYPE_CHECKING, Any, Final, cast

from fastapi import HTTPException

from server.code.domain.units import reply_chars
from server.core import llm_free, request_work
from server.core.invisible_chars import json_literal
from server.core.naming import named, present
from server.core.read_envelope import lists_at, value_at, with_values
from server.memory.app import read_receipts, served_reads
from server.memory.domain import prompt_fence
from server.observability import degradations, genai
from server.operations.reply_shape import ReplyShape
from server.transport import mcp_tools, reply_budget, result_labels
from server.transport._common import http_exception_note, ledger_identity
from server.transport.arg_check import _note, attach, ignored_block, search_ignored_block, served
from server.transport.code_answers import with_source
from server.transport.lean_results import (
    fit_for_assistant,
    keep_coverage,
    mcp_op_result,
    structured_grep,
    tool_text,
)
from server.transport.mcp_config import TOOL_EXEC_FAILED, _err, _ok
from server.transport.mcp_identity import default_namespace_note
from server.transport.mcp_op import person_field_instead
from server.transport.mcp_runs import caller_session
from server.transport.mcp_tools import _emit_mcp_event
from server.transport.next_render import (
    Listing,
    Places,
    continuation_places,
    render_next,
    render_nexts,
)
from server.transport.reply_budget import CLIP_MARKER, Measure, fit_answer
from server.transport.reply_shaping import list_form, shaped

if TYPE_CHECKING:
    from server.core.idempotency import Scope
    from server.memory.api.models_loom_search import MemoryFilter
    from server.transport.mcp_call import _AdmittedCall

log = logging.getLogger("server.transport.mcp")

# Where a refusal holds a continuation: its `next`, when that is a call rather than a
# sentence (`render_nexts` serves text as it is).
_REFUSAL_NEXT: Places = {"next": {}}


def _record_success_telemetry(call: _AdmittedCall, result: Any) -> None:
    """Phase 9 of `_call_tool` (success path), once the reply is fitted: span scope and
    retrieval-quality metrics (the request tick is the ledger row's). Never raises —
    telemetry must not break a tool call."""
    op, input_obj, auth, request_id = call.op, call.input_obj, call.auth, call.request_id
    mcp_session_id, rl_ns, rl_org = call.mcp_session_id, call.rl_ns, call.rl_org
    # Retrieval quality, at parity with the HTTP transport: MCP calls `op.handler`
    # directly, so without this block every `loom.search.*` metric and Langfuse trace
    # would describe only the dashboard's HTTP traffic.
    try:
        from server.observability import metrics as _metrics
        from server.observability import otel as _otel

        # Scope the span before anything stamps loom.search.* onto it, so MCP
        # search spans carry loom.namespace and loom.operation and the
        # documented click-through (namespace + abstain) finds them.
        _otel.set_loom_attributes(
            **_span_identity(
                op,
                input_obj,
                auth,
                request_id,
                mcp_session_id,
                call.arguments,
                org=rl_org,
                namespace=rl_ns,
            ),
            capture_level=genai.current_capture_level(),
        )
        with llm_free.serving(op):  # an LLM-free read queues no judge
            _metrics.record_search_quality(
                op.name,
                namespace=rl_ns or "-",
                result=result,
                transport="mcp",
                org=rl_org or "",
                query=str(getattr(input_obj, "query", "") or ""),
            )
    except Exception as e:  # noqa: BLE001 — telemetry must never break a tool call
        log.debug("mcp otel emit failed for %s: %s", op.name, e)


# JS-safe integer coercion. The wire crosses through V8 clients, which
# silently truncate ints > 2^53 in JSON.parse — version IDs (time_ns-based)
# then mismatch the outputSchema and render as "Tool execution failed".
# Coerce to strings; only fires inside the MCP transport, so SDK / HTTP
# clients still get typed ints.
_JS_SAFE_INT_MAX = (1 << 53) - 1


def _coerce_bigints(o: Any) -> Any:
    if isinstance(o, int) and not isinstance(o, bool) and abs(o) > _JS_SAFE_INT_MAX:
        return str(o)
    if isinstance(o, dict):
        return {k: _coerce_bigints(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_coerce_bigints(v) for v in o]
    return o


def _hits(section: Any) -> list[Any] | None:
    """The hits of one section of a search answer; None for a shape that holds no list
    of them."""
    results = section.get("results") if isinstance(section, dict) else None
    return results if isinstance(results, list) else None


def found_nothing_usable(answer: Any) -> bool:
    """Whether a `loom_search` answered nothing its caller can rely on, which is when its
    result shows the request id of the call: a report with no target names that id
    (`knowledge.reports.submit`, `search`), and an MCP client reads no response header.

    Neither the memory section (no hit, or it abstains, and no private note) nor the
    knowledge section holds a usable hit; or the memory section's retrieval risk is high;
    or the answer is degraded. An answer whose shape is not the search's is false: a result
    with usable hits pays no token for it."""
    if not isinstance(answer, dict):
        return False
    memory = answer.get("memory")
    memory_hits, knowledge_hits = _hits(memory), _hits(answer.get("knowledge"))
    if not isinstance(memory, dict) or memory_hits is None or knowledge_hits is None:
        return False
    degraded = answer.get("degraded")
    if memory.get("retrieval_risk") == "high" or (isinstance(degraded, list) and degraded):
        return True
    used = memory_hits and memory.get("abstain") is not True
    return not (used or memory.get("private_results") or knowledge_hits)


# The code a search answers a page handle with that is unknown, expired, of a version
# this build does not read or parked for another caller.
PAGE_EXPIRED: Final = "page_expired"
# What a client reads of an expired page: what happened and the one call that helps.
PAGE_EXPIRED_TEXT: Final = (
    "This page is no longer available: it expired or belongs to another search. Run the "
    "search again without page to get fresh results."
)


def page_expired_result() -> dict[str, Any]:
    """The tool result of an expired page: an error a client shows its model, which names
    the fresh search to run, with the code in its structured block."""
    return {
        "content": [{"type": "text", "text": PAGE_EXPIRED_TEXT}],
        "isError": True,
        "structuredContent": {"abstain_code": PAGE_EXPIRED, "message": PAGE_EXPIRED_TEXT},
    }


# What a `_SentText` has not rendered or shaped yet.
_UNRENDERED: Final = object()


class _SentText:
    """The blocks of an MCP reply, rendered once per payload a fit measures: the structured
    content a payload is sent as (`shape`, `reply_shaping.shaped`) and its text (`render`,
    from the payload and that content). The reply sent reuses what the last measure
    rendered, which is the fitted payload's. `lead` is the length of the text blocks the
    reply sends before the text, `seed` a payload and the text already rendered of it,
    shaped only when it is measured or sent, and `fenced` says the structured content is
    sent fenced (`_AdmittedCall.fenced_structured`)."""

    def __init__(
        self,
        render: Callable[[Any, Any], str],
        shape: Callable[[Any], Any],
        *,
        lead: int = 0,
        seed: tuple[Any, str] | None = None,
        fenced: bool = False,
    ) -> None:
        self._render, self._shape, self._lead = render, shape, lead
        self.fenced = fenced
        self._payload: Any = _UNRENDERED
        self._text: str = ""
        self._sent: Any = _UNRENDERED
        if seed is not None:
            self._payload, self._text = seed

    def blocks(self, payload: Any) -> tuple[str, Any]:
        """The text of `payload` and the structured content it is sent as."""
        if payload is not self._payload:
            sent = self._shape(payload)
            self._payload, self._text, self._sent = payload, self._render(payload, sent), sent
        elif self._sent is _UNRENDERED:  # the seed, whose text came with it
            self._sent = self._shape(payload)
        return self._text, self._sent

    def measure(self, payload: Any) -> int:
        """What the reply of `payload` sends: the longer of its text blocks and its
        structured content as the client counts it (`reply_chars`): as it is shaped, then
        fenced as `lean_results.fence_structured` sends it when `fenced`. A fence lengthens
        each string it wraps, by as much under any nonce."""
        text, sent = self.blocks(payload)
        if self.fenced:
            sent, _ = prompt_fence.fence_untrusted(sent, prompt_fence.new_nonce())
        return max(self._lead + len(text), reply_chars(sent))


async def _search_answer(call: _AdmittedCall, result: Any) -> dict[str, Any]:
    """The `loom_search` tool's result: a text summary and the lean sections, rendered
    from the payload as the handler assembled it (its timestamps unconverted) for the
    namespace the call addressed, and fitted to the request's reply budget, both blocks
    measured; a cut answer's text names the cut (`_kept_hits`). The arguments it did not
    read are named in `ignored_args` and a text line. An answer that found nothing usable
    ends with the call's request id, as a text line and as a key. A marked call's flag,
    in the structured block and as a leading text block, is measured with the answer. The
    reading rule is due or not once for every render of the fit, and only the answer sent
    marks the session as having it."""
    from server.memory.api.models_loom_search import SearchInput, memory_filter

    full = result.model_dump()
    asked = call.input_obj
    narrowed = memory_filter(asked) if isinstance(asked, SearchInput) else None
    ignored = search_ignored_block(call.op, call.arguments)
    if ignored:
        _note(call.op, ignored["ignored_args"])
    session = caller_session(call.auth, call.mcp_session_id)
    rule_due = mcp_tools.reading_rule_due(session)
    shape = call.op.reply_shape
    if shape is not None:
        # The fit measures each hit whole, as the text summary prints it, so `fields` fits
        # no more hits: neither the cut's text nor a refusal offers it to narrow by.
        shape = dataclasses.replace(shape, narrow=tuple(n for n in shape.narrow if n != "fields"))
    # A marked call's flag leads the text as a block of its own.
    marked = request_work.mirror_marked()
    flag = [{"type": "text", "text": json.dumps({"mirrored": True})}] if marked else []

    def rendered(
        payload: dict[str, Any], cut: mcp_tools.SearchCut | None = None
    ) -> tuple[str, dict[str, Any]]:
        return _search_blocks(
            call, payload, ignored, instructions=rule_due, narrowed=narrowed, cut=cut
        )

    shown = full  # what the text `sent` rendered last was rendered from

    def text_of(payload: dict[str, Any]) -> str:
        nonlocal shown
        shown, cut = _kept_hits(full, payload, shape)
        return rendered(shown, cut)[0]

    text, structured = rendered(full)
    structured = request_work.flag_response(structured)
    sent = _SentText(
        lambda payload, _: text_of(payload),
        lambda payload: shaped(payload, call.op.name, asked),
        lead=sum(len(block["text"]) for block in flag),
        seed=(structured, text),
        fenced=call.fenced_structured,
    )
    # The text summary prints each hit from the hit whole, whatever `fields` and `format`
    # ask of the structured content: each hit is measured whole (`list_form`).
    fitted = await fit_answer(
        call.op,
        result,
        structured,
        input_obj=call.input_obj,
        auth=call.auth,
        measure=Measure(
            whole=sent.measure,
            ascii=True,
            form=list_form(call.op.name, asked, whole_hits=True),
            fenced=sent.fenced,
        ),
        render=lambda next_call: render_next(next_call, call.listing()),
        shape=shape,
    )
    text, structured = sent.blocks(fitted.payload)
    # Before the marking: a read whose receipts must be committed first and were not is
    # refused, and sends no rule. The receipts follow each kept hit whole, never the form
    # it is sent as.
    await read_receipts.flush_deferred(fitted.payload, dropped=fitted.dropped, kept=fitted.kept)
    if rule_due and mcp_tools.prints_reading_rule(shown["memory"]):
        mcp_tools.reading_rule_sent(session)
    answer: dict[str, Any] = {
        "content": [*flag, {"type": "text", "text": text}],
        "isError": False,
        "structuredContent": structured,
    }
    if meta := result_labels.search_meta(full, fitted.payload):
        answer["_meta"] = meta
    return request_work.flag_response(answer)


def _search_blocks(
    call: _AdmittedCall,
    payload: dict[str, Any],
    ignored: dict[str, Any],
    *,
    instructions: bool,
    narrowed: MemoryFilter | None,
    cut: mcp_tools.SearchCut | None = None,
) -> tuple[str, dict[str, Any]]:
    """The text and the structured block of a `loom_search` answer for `payload`, with
    nothing noted or marked: a fit renders them once per measure. `cut` is what the
    reply budget cut from the answer, for the text."""
    answer = mcp_tools.search_answer(
        payload,
        call.arguments,
        call.rl_ns,
        instructions=instructions,
        narrowed=narrowed,
        reads_by_address=call.reads_by_address(),
        cut=cut,
    )
    text: str = answer["content"][0]["text"]
    structured = render_nexts(
        degradations.on_response(_coerce_bigints(answer["structuredContent"])),
        continuation_places(call.op.name),
        call.listing,
    )
    if notes := structured.get("degraded"):
        # The text summary a client reads first says so too.
        text += "\nDegraded: " + "; ".join(notes) + "."
    if ignored:
        structured = attach(structured, ignored)
        text += f"\nIgnored arguments: {', '.join(ignored['ignored_args'])}."
    if found_nothing_usable(structured):
        # Both channels: a client may be served the text or the structure alone.
        text += f"\nRequest id: {call.request_id}"
        structured = {**structured, "request_id": call.request_id}
    return text, structured


def _answer_kept(
    kept: dict[str, tuple[int, int, int]], shortened: Mapping[str, tuple[int, int, int]]
) -> dict[str, tuple[int, int, int]]:
    """The fit's `kept`, of the reply's lists, as the answer's, for its read receipts: a
    list the transport shortened before the fit (`shortened`, as (first, end, held):
    `request_work.note_reply_carried`, MCP's `code.search` places and lessons or an
    assistant connection's `namespace.worklist` rows) holds the items of what that cut left
    that the fit kept, of every item the answer's list held, so an item the cut left out has
    no receipt either."""
    out = dict(kept)
    for path, (start, stop, held) in shortened.items():
        first, end, _ = kept.get(path, (0, stop - start, stop - start))
        out[path] = (start + first, start + end, held)
    return out


def _kept_hits(
    full: dict[str, Any], fitted: dict[str, Any], shape: ReplyShape | None
) -> tuple[dict[str, Any], mcp_tools.SearchCut | None]:
    """`full`, the handler's payload, holding only the hits `fitted` (its lean answer)
    kept at each of the shape's paths, with the text a cut clipped, and what the cut left
    out: what the text summary of the answer sent is rendered from. The lean pass keeps
    the hits of a section one for one, in order. A field rendered from a section the cut
    shortened or clipped in (`ReplyShape.derived`: the memory section's reader block,
    rendered from every memory hit whole) is left out, so the text prints the kept hits'
    own lines and no excerpt of a hit the reply does not carry, and so is a continuation
    the reply left out for the cut's `next` (`ReplyShape.replaced_by_next`). The text
    names the notes the reply does (`degraded`), the cut's own among them. An answer the
    fit did not cut is `full`, less what of its spare list (`ReplyShape.spare`) the reply
    had no room for."""
    if shape is None:
        return full, None
    for path, held in lists_at(full, shape.spare):
        served = value_at(fitted, path) or []
        if len(served) < len(held):
            full = with_values(full, {path: held[: len(served)]})
            if "degraded" in fitted:
                full["degraded"] = fitted["degraded"]
    cut = fitted.get("cut")
    if not isinstance(cut, dict):
        return full, None
    kept: dict[str, list[Any]] = {}
    left_out: dict[str, int] = {}
    cut_paths: list[str] = []
    for path, held in lists_at(full, shape.paths):
        served = dict(lists_at(fitted, (path,))).get(path, [])
        clips = [_clipped_text(lean) for lean in served[: len(held)]]
        kept[path] = [
            {**hit, **clip} if isinstance(hit, dict) else hit
            for hit, clip in zip(held, clips, strict=False)
        ]
        if len(served) < len(held):
            left_out[path.split(".")[0]] = len(held) - len(served)
        if len(served) < len(held) or any(clips):
            cut_paths.append(path)
    replaced = [path for path in shape.replaced_by_next if value_at(fitted, path) is None]
    left = [*reply_budget.derived_of(shape, cut_paths), *replaced]
    out = reply_budget.without(with_values(full, kept), left)
    if "degraded" in fitted:
        out["degraded"] = fitted["degraded"]
    return out, mcp_tools.SearchCut(cut, left_out, shape.narrow_for(full))


def _clipped_text(hit: Any) -> dict[str, Any]:
    """The text fields of a lean hit a cut clipped."""
    if not isinstance(hit, dict):
        return {}
    return {k: v for k, v in hit.items() if isinstance(v, str) and v.endswith(CLIP_MARKER)}


def reply_adds(call: _AdmittedCall) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """What an MCP reply to `call` adds to an answer from the request before it sends it,
    for a handler that fits its own answer (`ReplyBudget.sent_adds`), as `gates.handled`
    and `_success_response` add it: the `include_per_item` entry of a read the request
    counted by then (`gates._with_per_item_entry`), the audience echoed (`gates.echoed`),
    the keys the op does not read (`ignored_block`), the request's `degraded` notes taken
    by then, each continuation as the connection's listing names it (`render_nexts`) and
    the notes on the request (`_with_request_notes`). Not the mentor's hint, which follows
    from the answer: the room such a handler leaves holds it. The unknown keys are worked
    out once, on the first answer measured."""
    from server.transport import gates

    unknown = cache(lambda: ignored_block(call.op, call.arguments))
    places = continuation_places(call.op.name)
    applies = "applied" in call.op.output_model.model_fields

    def added(answer: dict[str, Any]) -> dict[str, Any]:
        out = gates._with_per_item_entry(answer) if applies else answer
        out = degradations.on_response(attach(gates.echoed(call.op, out), unknown()))
        noted = _with_request_notes(render_nexts(out, places, call.listing), call)
        return cast("dict[str, Any]", noted)  # each step keeps a dict a dict

    return added


def _with_request_notes(lean_dict: Any, call: _AdmittedCall) -> Any:
    """`lean_dict` with what an MCP reply says of the request beside the answer: the
    namespace an unknown name resolved to, the default namespace a call away from its home
    was served under, the privacy flag of a marked call and the repository a code read is
    about (`with_source`). A non-dict answer is returned as it is."""
    from server.transport.namespace_resolve import RESOLVED

    if not isinstance(lean_dict, dict):
        return lean_dict
    resolved = RESOLVED.get()
    if resolved:
        lean_dict = {**lean_dict, "namespace_resolved": resolved}
    lean_dict = request_work.flag_response({**lean_dict, **default_namespace_note()})
    return with_source(lean_dict, call.source)


async def _success_response(
    call: _AdmittedCall,
    result: Any,
    elapsed_ms: int,
    idem: tuple[Scope | None, str | None],
    mentor_hint: tuple[str, str] | None,
) -> dict[str, Any]:
    """Phase 8 of `_call_tool` (success path): the wire-safe full result,
    the post-handler rows (budget, audit, idempotency — they keep the full
    shape), then the lean result the client reads."""
    req_id, op, input_obj, arguments = call.req_id, call.op, call.input_obj, call.arguments
    auth, request_id, rl_ns, rl_org = call.auth, call.request_id, call.rl_ns, call.rl_org
    handled = result
    result, result_dict = served(result)  # cut and noted where the encoder cannot write it
    # `degraded` rides the stored replay and the `explain` shape as HTTP's body carries it.
    result_dict = degradations.on_response(_coerce_bigints(result_dict))
    if isinstance(result_dict, dict):
        result_dict = request_work.flag_response(result_dict)

    # Budget violation, audit and idempotency rows in one concurrent round,
    # not three awaited writes in a row.
    from server.transport import post_rows
    from server.transport._common import op_audit_actor

    await post_rows.post_handler_rows(
        op,
        transport="mcp",
        request_id=request_id,
        # The tenant the gate authorized, as HTTP records it: the input's,
        # else the plane default a code.* / tracker.* op was admitted under.
        org=rl_org or "-",
        namespace=rl_ns or "-",
        # The agent of the call's op ledger row: the one the arguments name, whether or
        # not the op's input has an agent field (without the field, only a string
        # within the row's bound). A call that names none, or its connection's, writes
        # the connection's agent, whatever the op; on a connection with no defaults it
        # writes "-".
        agent=ledger_identity(op.name, arguments)["agent"] or "-",
        actor=op_audit_actor(auth),
        input_obj=input_obj,
        elapsed_ms=elapsed_ms,
        response_body=result_dict,
        idem=idem,
        replay_headers={"X-Loom-Transport": "mcp"},
    )

    if isinstance(result_dict, dict) and result_dict.get("abstain_code") == PAGE_EXPIRED:
        return request_work.flag_response(_ok(req_id, page_expired_result()))
    if op.name == "search.query":
        return request_work.flag_response(_ok(req_id, await _search_answer(call, result)))

    # content[0].text is raw JSON — some clients parse it for display — except that
    # an answer about another time starts with its coverage sentence, and a read that
    # found nothing with where it looked (`tool_text`).
    # structuredContent mirrors the JSON for clients that prefer typed access. Both carry the
    # lean shape (hits and content, not ranking) unless the call said
    # explain=true; the ledger and idempotency store above keep the full one.
    # A cut answer is not trimmed: each null of the cut stays where its array or object
    # was, so what the client reads of the value is what HTTP serves. Each continuation
    # names a tool this connection lists, or `loom_op`.
    lean_dict = mcp_op_result(
        op.name,
        result_dict,
        arguments,
        mentor_hint,
        toolset=call.toolset,
        trim=result is handled,
        reads_by_address=call.reads_by_address(),
    )
    lean_dict = keep_coverage(op.output_model, result_dict, lean_dict)
    lean_dict = render_nexts(lean_dict, continuation_places(op.name), call.listing)
    lean_dict = _with_request_notes(lean_dict, call)
    lean_dict = fit_for_assistant(op.name, lean_dict)
    # The lists the lean shape and the assistant fit shortened, read before `fit_answer`
    # narrows them by what it carries: the receipts follow what it keeps (`_answer_kept`).
    shortened = request_work.reply_carried(op.name)

    # The text is the structured content as sent.
    sent = _SentText(
        lambda _, structured: tool_text(op.output_model, structured),
        lambda payload: shaped(payload, op.name, input_obj),
        fenced=call.fenced_structured,
    )
    # Activation has no continuation. A prefix of the rendered pack would
    # leave out pins just before their read receipts commit.
    whole_pack = op.name == "context.pack" and served_reads.embedding_pack()
    fitted = await fit_answer(
        op,
        handled,
        lean_dict,
        input_obj=input_obj,
        auth=auth,
        measure=Measure(
            whole=sent.measure,
            ascii=True,
            form=list_form(op.name, input_obj),
            fenced=sent.fenced,
        ),
        render=lambda next_call: render_next(next_call, call.listing()),
        shape=ReplyShape(kind="whole") if whole_pack else None,
    )
    # The receipts follow each kept hit whole, never the form it is sent as.
    kept = _answer_kept(fitted.kept, shortened)
    await read_receipts.flush_deferred(fitted.payload, dropped=fitted.dropped, kept=kept)
    # A cut can page the definitions independently of the hits that quote them.
    shown = fitted.payload
    if op.name == "code.grep" and call.fenced_structured and not fitted.cut:
        shown = structured_grep(shown, result, arguments)
    text, lean_dict = sent.blocks(shown)
    # A handler that answered from what an earlier send of the key committed says so. The
    # label lists the items kept, read whole as the receipts read them.
    meta = {"idempotentReplay": True} if request_work.replayed() else {}
    meta |= result_labels.op_meta(op.name, result_dict, fitted.payload) or {}
    return request_work.flag_response(
        _ok(
            req_id,
            request_work.flag_response(
                {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                    "structuredContent": lean_dict,
                    **({"_meta": meta} if meta else {}),
                }
            ),
        )
    )


def _handler_failed(
    e: BaseException,
    req_id: Any,
    name: str,
    op: Any,
    arguments: dict[str, Any],
    input_obj: Any,
    auth: Any,
    request_id: str,
    mcp_session_id: str,
    *,
    rl_ns: str | None,
    rl_org: str = "",
    elapsed_ms: int,
    listing: Callable[[], Listing] | None = None,
) -> dict[str, Any]:
    """The handler raised. A 4xx refusal (LOCKED, PINNED,
    a task state, BLACKLISTED, NOT_FOUND, 429 — not 401) is an `isError`
    result carrying its structured body, recorded under its own code; a call its `next`
    names is rendered for the connection's `listing`, as a reply's is, and an
    OP_NOT_ON_MCP refusal of a field only a person may give, by an op that declares such
    fields, says what to do instead as the transport's own check of it does
    (`person_field_instead`), unless it names its own. A 401 or a 5xx the server named (a
    LoomServerError such as OVERLOADED or BACKEND_TIMEOUT, or an HTTPException whose
    detail has a code) stays a JSON-RPC error that carries HTTP's body and is recorded
    under its code. An unexpected exception is
    logged with its traceback and returns guidance tied to the request id."""
    from server.core.errors import classified, handler_failure_detail
    from server.core.request_work import flag_response
    from server.transport.mcp_refusals import refusal_body, refusal_text, server_failure, step_of

    refused = refusal_body(e)
    if (
        refused is not None
        and refused["code"] == "OP_NOT_ON_MCP"
        and op.person_fields is not None
        and refused.get("fields")
        and "instead" not in refused
        and (instead := person_field_instead(op.name, refused["fields"][0]))
    ):
        refused["instead"] = instead
    failure = server_failure(e) if refused is None else None
    if failure is not None:
        status = failure["status"]
        failure = classified(handler_failure_detail(failure, status, op.idempotent), status)
    if refused is not None:
        if listing is not None:
            refused = render_nexts(refused, _REFUSAL_NEXT, listing)
        refused = flag_response(refused)
        log.info("mcp.refused %s request_id=%s: %s", op.name, request_id, refused.get("code"))
    elif failure is not None:  # the raiser logged its cause; no traceback for a named failure
        log.warning("mcp.failed %s request_id=%s: %s", op.name, request_id, failure["code"])
    else:
        # The exception can include SQL or credentials. Keep it in the server log.
        log.exception("mcp.internal_error %s request_id=%s: %s", op.name, request_id, e)
    error_code = str((refused or failure or {}).get("code") or "INTERNAL_ERROR")
    _emit_mcp_event(
        op.name,
        arguments,
        elapsed_ms,
        success=False,
        error_code=error_code,
        request_id=request_id,
        # A handler's HTTPException is recorded by its status and code, as over HTTP;
        # the request metrics read the code of the exception itself.
        error=http_exception_note(e) if isinstance(e, HTTPException) else e,
        answered=e,
    )
    try:
        from server.observability import otel as _otel

        # Scope the FAILING span too, so MCP errors filter by tenant.
        _otel.set_loom_attributes(
            **_span_identity(
                op,
                input_obj,
                auth,
                request_id,
                mcp_session_id,
                arguments,
                org=rl_org,
                namespace=rl_ns or "",
            ),
            capture_level=genai.current_capture_level(),
        )
    except Exception:  # noqa: BLE001 — telemetry must never mask the handler's error
        pass
    if refused is not None:
        return flag_response(
            _ok(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json_literal(refused)
                            if refused.get("mirrored") is True
                            else refusal_text(refused),
                        }
                    ],
                    "isError": True,
                    "structuredContent": refused,
                },
            )
        )
    if failure is None:
        guidance = "Share this request ID with your Loom administrator."
        failure = {"code": "INTERNAL_ERROR"}
        if not op.read_only:
            guidance = f"Check the saved state before retrying. {guidance}"
            failure["outcome_unknown"] = True
        failure["next"] = guidance
        message = f"Loom hit an internal error while running {op.name}. {guidance}"
    else:
        message = f"{op.name} failed. {refusal_text(failure)}"
        if failure["retryable"] and step_of(failure) is None:
            wait = failure.get("retry_after_s")
            message += " (retry later)" if wait is None else f" (retry after {wait} s)"
    return flag_response(
        _err(
            req_id,
            TOOL_EXEC_FAILED,
            f"{message} (request_id={request_id})",
            data=flag_response({**failure, "op": op.name, "tool": name, "request_id": request_id}),
        )
    )


def _emit_success(
    op: Any, arguments: dict[str, Any], elapsed_ms: int, request_id: str, result: Any
) -> None:
    """The success row of a tool call, written once its reply is fitted, so it carries the
    cut (`request_work.note_reply`) beside the mentor's hint (`_mentor_hint`)."""
    _emit_mcp_event(
        op.name,
        arguments,
        elapsed_ms,
        success=True,
        error_code="",
        request_id=request_id,
        result=result,
    )


def _mentor_hint(
    op_name: str,
    arguments: dict[str, Any],
    result: Any,
    mcp_session_id: str,
    namer: Callable[[str], str],
) -> tuple[str, str] | None:
    """The mentor's one hint for this call, its ops named by ``namer`` for the
    caller's listing, or None; the code is published on the request context
    for the ledger row. Never raises and never reads the store."""
    try:
        from server.insights.app import mentor as _mentor
        from server.observability.ledger import set_hint_context
        from server.transport import gates

        # The tenant the call's ledger row names. The mentor is handed that row's
        # namespace, which the gate checked or a handler's check noted: none for a call
        # no check admitted on a namespace, which is then told nothing.
        tenant = ledger_identity(op_name, arguments)
        hint = _mentor.call_hint(
            op_name,
            arguments,
            result,
            session_key=_mentor.session_key_for(mcp_session_id, {**arguments, **tenant}),
            org=present(tenant["org"]) or "",
            namespace=present(tenant["namespace"]) or "",
            agent=tenant["agent"] or "-",
            user_id=tenant["user_id"] or "-",
            scope_completes=gates.scope_completes,
        )
        set_hint_context("")
        if hint is None:
            return None
        # publish the code only after the text renders: a namer failure leaves the
        # row without a hint
        text = namer(hint[1])
        set_hint_context(hint[0])
        return hint[0], text
    except Exception:  # noqa: BLE001 — advice never fails a tool call
        return None


def _span_identity(
    op: Any,
    input_obj: Any,
    auth: Any,
    request_id: Any,
    mcp_session_id: str,
    arguments: dict[str, Any],
    *,
    org: str = "",
    namespace: str = "",
) -> dict[str, Any]:
    """Identity kwargs for `otel.set_loom_attributes` on the MCP path.

    `org` / `namespace` are the tenant the gate authorized (the input's, else
    a code.* / tracker.* op's plane default), as HTTP's span and capture
    consent read them; the input's own fields only when none is given.
    `agent`, `user_id` and `session_id` are the validated input's. A field the
    input lacks (`knowledge.get`'s has none of the three), and a user or a session
    the input leaves empty or "-", is the one the call's op ledger row names
    (`ledger_identity`): what `arguments` name (a field the op's input does not
    declare only as a string within the row's bound), the connection's agent for
    a call that names none, the conversation the client declared for a call that
    names no session, and for the bound token (`current_auth()`, one object with
    `auth` in a call) pinned to a user that user, whatever they name. A session the
    ledger row does not name either is the MCP connection's id.
    A user the ledger row leaves empty or "-" too falls back to `auth.subject`, as
    in transport/http.py — that fallback exists so federated tokens still tag
    traces with the real user; without it every MCP request from a federated-JWT
    agent would carry no `enduser.id`, and per-user trace filtering would cover
    HTTP traffic only.
    """
    # Only the ledger identity's agent, user and session are read: the tenant is the gate's.
    filed = ledger_identity(getattr(op, "name", "") or "", arguments)
    uid = str(getattr(input_obj, "user_id", None) or "")
    if not uid or uid == "-":
        uid = filed["user_id"]
    if (not uid or uid == "-") and auth is not None:
        uid = str(getattr(auth, "subject", "") or "")
    # The conversation is what an operator means by a session: the input's `session_id`,
    # which scopes memory, else the ledger row's, which is the conversation the client
    # declared when the call names none. `Mcp-Session-Id`, the transport connection, comes
    # last: it still groups one client's tool calls.
    sid = (
        named(getattr(input_obj, "session_id", None))
        or named(filed["session_id"])
        or str(mcp_session_id or "")
    )
    return {
        "op_name": getattr(op, "name", "") or "",
        "org": str(org or getattr(input_obj, "org", "") or "-"),
        "namespace": str(namespace or getattr(input_obj, "namespace", "") or "-"),
        "agent": str(getattr(input_obj, "agent", filed["agent"]) or "-"),
        "user_id": uid or None,
        "request_id": str(request_id or ""),
        "session_id": sid or None,
    }
