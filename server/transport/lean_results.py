"""An MCP tool result carries the answer, not the ranking.

An operation's full output as `structuredContent` carries, for
`loom_search`, the per-hit score components, the reader's instruction
paragraph, the retrieval work and cost estimates, the plan string, and every
empty field of every hit: `loom_search` responses of p50 ~3.5k / p90 ~9k
tokens, about 7k tokens of JSON for a one-word answer. `structuredContent` is
meant for clients that want typed access, but Claude Code hands it to the
model too.

`lean(payload)` strips the diagnostic keys at every depth and drops empty
values (None, "", [], {}), leaving hits, their content, counts, paging,
abstain flags and confidence; a memory's `said_by` and `stage` stay only on an
undecided one. A document hit leaves out each evidence value that says no more than its
documented default (`lean_evidence`), and each value of its `discussion` at its default
and a title the hit carries (`lean_discussion`); a decision hit, each value of its
confirmation and its `quote` at its default and what its quote says again
(`lean_decision`). `explain=true` on the call keeps everything.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import lru_cache, partial
from types import MappingProxyType
from typing import Any, get_args

from pydantic import BaseModel

from server.code.api.models_grep import CodeGrepOutput
from server.code.api.models_search import CodeSearchOutput
from server.core import request_work
from server.core.ifc import DEFAULT_LABEL, UNTRUSTED_CLASSES
from server.core.invisible_chars import json_literal
from server.core.naming import SENTINEL
from server.core.nesting import MAX_NESTING, nests_past
from server.core.read_envelope import Coverage
from server.knowledge.api.models_discussion import DiscussionHit, Turn
from server.knowledge.app.hit_evidence import is_default_next
from server.knowledge.domain import mark_notes
from server.memory.api.models_loom_search import TRACKER_ITEM_LISTS, DecisionQuoteHit
from server.memory.domain import prompt_fence
from server.memory.domain.lineage import citation_prefix
from server.memory.domain.review_state import Confirmation
from server.observability.assistant_call import assistant_call
from server.observability.degradations import on_response
from server.observability.invocation import SDK_CALLER, declared

# Ranking and accounting detail the model never acts on. `explanation` is
# the per-hit provenance note the text block already folds into `why`.
# Kept on purpose: `version` (a write receipt clients read back — the MCP
# integration suite does), `trace_run_id` (the plugin's capture hook
# stashes it with the returned paths), paging and abstain fields.
DIAGNOSTIC_KEYS: frozenset[str] = frozenset(
    {
        "score_components",
        "explanation",
        "score_explanation",
        "calibration_explanation",
        "reader_instructions",
        "reader_block",  # duplicated by content.text's memory section
        "retrieval_work",
        "retrieval_cost_estimate",
        "retrieval_plan",
        "recipe",
        "route_agreement",
        "fallback_rounds_used",
        "fallback_budget_exhausted",
        "fallback_elapsed_ms",
        "rank_score_raw",
        "distance",
        "body_hash",
        "embedding_model",
        "chunk_share",
        "page_offset",
        "candidates_total",
        "reinforcement",
        "graph_seeds",
        "graph_neighbors_added",
        "triples_extracted_from_query",
        "triples_matched",
        "set_expansion_phrases",
        "top_k_ceiling",
        "pending_extraction",
        "derived_aggregate",
        # Per-hit bookkeeping the reader never acts on (otherwise a memory
        # hit carries ~15 fields for a one-word answer).
        "temporal_confidence",
        "verified",
        "about_other",
        "session_id",
        "lexical_score",
        "span_start",
        "span_end",
        "span_similarity",
        "siblings_folded",
        "chunk_idx",
        "section_path",
    }
)

# Flags kept only when set: a row served short says so (`body_truncated`), which nothing
# else says for a row whose `next` is empty (a shared row whose copy no read returned or
# that the same search at the largest body budget does not serve whole, and under
# search.query any shared row); every other hit leaves it off. A conversation section
# whose words ranking scored only the newest months says so (`lexical_truncated`).
KEEP_WHEN_SET: frozenset[str] = frozenset({"body_truncated", "lexical_truncated"})

# Keys whose empty value still carries meaning to a reader (a list that is
# empty says "none"), so they survive the empty-value drop.
KEEP_EMPTY: frozenset[str] = frozenset(
    {
        "results",
        "definitions",
        "declarations",
        "candidates",
        "hits",
        "matches",
        "files",
        "memories",
        "runs",
        "repos",
    }
)


def _empty(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


# A memory's speaker and stage (`memory_stage`): only an undecided memory asks something of
# the reader, so a decided or unlabelled one sends neither. Keyed on `said_by`, so another
# object's own `stage` (a decision record's) stays.
_STAGE_KEYS = frozenset({"said_by", "stage"})


# The validity an update answers (`MemoryValiditySpan`): a null bound says the memory is open
# on that side, and a missing `span` says the server ignored the bounds it was sent.
_SPAN_KEYS = frozenset({"valid_at", "valid_to"})


def _drops_stage(payload: dict[str, Any]) -> bool:
    return "said_by" in payload and payload.get("stage") != "undecided"


def _has_memory_address(row: dict[str, Any]) -> bool:
    """A projected memory.get can omit the ID. A miss or unchanged read has no writer."""
    if row.get("unchanged"):
        return False
    return bool(
        row.get("memory_key")
        or (row.get("target_kind") == "memory" and row.get("target_key"))
        or (row.get("found") and ("unchanged" in row or row.get("memory_id")))
    )


def lean(payload: Any, *, top: bool = False) -> Any:
    """The trimmed copy of `payload`: diagnostic keys removed at every depth, a
    KEEP_WHEN_SET flag kept only when true, empty values dropped (except the KEEP_EMPTY
    collections), order kept.
    At the `top` level an empty list survives whatever its key: `inbox.list`
    with no inboxes must not answer `{}`, or the model cannot tell "none" from
    "broken", and an update's `span` keeps its null bounds. A non-empty `degraded` is kept
    at the top only: a section's copy repeats the request's notes, which the top one
    carries (`on_response`)."""
    if isinstance(payload, dict):
        out: dict[str, Any] = {}
        drop_stage = _drops_stage(payload)
        for k, v in payload.items():
            if (
                k in DIAGNOSTIC_KEYS
                or (k == "degraded" and not (top and v))
                or (k in KEEP_WHEN_SET and v is not True)
                or (drop_stage and k in _STAGE_KEYS)
            ):
                continue
            if k == "agent" and v == "" and _has_memory_address(payload):
                out[k] = v
                continue
            if top and k == "span" and isinstance(v, dict) and v.keys() == _SPAN_KEYS:
                out[k] = v
                continue
            lv = lean(v)
            if _empty(lv) and k not in KEEP_EMPTY and not (top and isinstance(v, list)):
                continue
            out[k] = lv
        return out
    if isinstance(payload, list):
        return [lean(x) for x in payload]
    return payload


@lru_cache(maxsize=1024)
def coverage_field(output_model: Any) -> str | None:
    """The output field typed as the shared coverage block (`read_envelope.Coverage`), or
    None. Found by type: other outputs have a `coverage` field of their own (an
    extraction report, a level, a ratio), and those are not this block. The block answers
    for another time exactly when its `clock` is set: `search.query` answers a block on
    every request."""
    fields = getattr(output_model, "model_fields", None) or {}
    for name, info in fields.items():
        if info.annotation is Coverage or Coverage in get_args(info.annotation):
            return str(name)
    return None


def keep_coverage(output_model: Any, full: Any, leaned: Any) -> Any:
    """`leaned` with the coverage block of `full` whole: its empty `gaps` says the answer
    is complete and its null fields say what was not asked, so none is trimmed."""
    name = coverage_field(output_model)
    if name is None or not isinstance(full, dict) or not isinstance(leaned, dict):
        return leaned
    block = full.get(name)
    return {**leaned, name: block} if isinstance(block, dict) else leaned


def tool_text(output_model: Any, leaned: Any) -> str:
    """The text block of a tool result: the result as JSON, after where a read that found
    nothing looked (`searched`) and the coverage sentence, each when the answer carries it,
    so a reader of the text alone sees them first.
    The text of an item copied from outside Loom or read live is fenced with a nonce drawn
    for the call (`prompt_fence.fence_untrusted`), and the sentence that says what the
    fence means comes before the JSON, as it does when the answer holds a line its op
    fenced already (`prompt_fence.has_fence`); `structuredContent` is fenced only
    for a client whose model reads it (`fence_structured`). Non-ASCII text is written as
    itself, as `structuredContent` carries it, except what renders as nothing or breaks a
    line (`json_literal`)."""
    fenced, count = prompt_fence.fence_untrusted(leaned, prompt_fence.new_nonce())
    separators = (",", ":") if output_model is CodeSearchOutput else None
    text = json_literal(fenced, default=str, separators=separators)
    name = coverage_field(output_model)
    block = leaned.get(name) if name and isinstance(leaned, dict) else None
    summary = block.get("summary") if isinstance(block, dict) else None
    looked = leaned.get("searched") if isinstance(leaned, dict) else None
    # The list an assistant's answer has under the same name is no sentence.
    lines = [looked] if isinstance(looked, str) else []
    if count or prompt_fence.has_fence(text):
        lines.append(prompt_fence.UNTRUSTED_NOTE)
    if summary:
        lines.append(summary)
    return "\n".join([*lines, text])


def lean_result(payload: Any, arguments: dict[str, Any] | None) -> Any:
    """`payload` trimmed unless the caller asked to explain. A non-dict
    payload passes through unchanged."""
    if not isinstance(payload, dict) or _explained(arguments):
        return payload
    return lean(payload, top=True)


def sent_form(output_model: Any, arguments: dict[str, Any] | None) -> Callable[[Any], Any] | None:
    """How an MCP reply to a call with `arguments` writes the JSON-mode dump of an answer
    of `output_model` before it sends it, for a handler that measures its own answer
    (`ReplyBudget.as_sent`): `answer_as_sent`; None for a call that keeps the full output,
    whose answer is sent as dumped."""
    return None if _explained(arguments) else partial(answer_as_sent, output_model)


def answer_as_sent(output_model: Any, answer: Any) -> Any:
    """`answer`, the JSON-mode dump of an answer of `output_model`, as the reply writes it
    before an op's own trims (`mcp_op_result`): its empty values dropped (`lean`) and its
    coverage block whole (`keep_coverage`). An answer that nests arrays and objects past
    `MAX_NESTING` holds a value no write bounded, which the transport may serve cut for
    its depth with every null kept (`arg_check.served`): it is returned as it is."""
    if not isinstance(answer, dict) or nests_past(answer, MAX_NESTING):
        return answer
    return keep_coverage(output_model, answer, lean(answer, top=True))


def _explained(arguments: dict[str, Any] | None) -> bool:
    """Whether the call keeps the full output: it asked to explain, or it came through the
    assistant toolset, whose answers cite the identities, versions and attestations the
    trimmed shape drops."""
    return assistant_call() or bool(arguments and arguments.get("explain"))


def structured_grep(
    payload: dict[str, Any], answer: Any, arguments: dict[str, Any]
) -> dict[str, Any]:
    """An SDK can use the name of a structured reader but pass only text to its model."""
    if (
        _explained(arguments)
        or declared("caller_type") == SDK_CALLER
        or not isinstance(answer, CodeGrepOutput)
    ):
        return payload
    from server.transport.code_lean import grep_definition_lines

    return grep_definition_lines(payload, answer)


def search_reply_is_places(arguments: dict[str, Any] | None) -> bool:
    """Whether a `code.search` call is answered with places: it asked for neither the
    full output nor source."""
    from server.transport.code_lean import search_as_places

    return not _explained(arguments) and search_as_places(arguments)


# What an MCP client reads of a context.pack. The op's
# output carries the same text three times — `rendered`, `sections{}` and
# `blocks[].rendered` — plus per-section accounting (`section_meta`, the
# stable-prefix hash, fill ratios) that only a harness placing cache
# breakpoints acts on, and that harness calls /v1/context.pack (the plugin
# hooks do). Untrimmed, a pack of tokens_estimate ~1,000 costs ~3,600
# response tokens over MCP.
PACK_KEEP: tuple[str, ...] = ("rendered", "truncated", "use_guidance", "audience")


def lean_pack(payload: Any) -> Any:
    """The MCP shape of a context.pack: the rendered bundle once, the citations of its
    blocks (deduplicated, in pack order), guidance for rendered items, `truncated` and
    the `audience` echo when set, and the memory search's abstain / retrieval_risk
    verdict, which the decisions entry carries alone when every hit is a decision.
    """
    if not isinstance(payload, dict) or "rendered" not in payload:
        return payload
    out: dict[str, Any] = {k: payload[k] for k in PACK_KEEP if payload.get(k)}
    out.setdefault("rendered", payload.get("rendered", ""))
    cites: list[str] = []
    for b in payload.get("blocks") or []:
        for c in (b.get("citations") or []) if isinstance(b, dict) else []:
            if c not in cites:
                cites.append(c)
    if cites:
        out["citations"] = cites
    meta = payload.get("section_meta") or {}
    # Both entries carry the verdict of the one search behind them. The decisions entry
    # has it also when the memories entry is absent or holds only the not-an-entity lines.
    decisions = meta.get("decisions") or {}
    verdict = decisions if "abstain" in decisions else meta.get("memories") or {}
    for k in ("abstain", "retrieval_risk"):
        if verdict.get(k):
            out[k] = verdict[k]
    return out


# A membership row's value when it says nothing (nearly every row is active,
# not inherited and private). The model reads what differs; the dashboard (HTTP) keeps
# the whole row.
_MEMBERSHIP_DEFAULTS: dict[str, Any] = {
    "status": "active",
    "inherited": False,
    "is_new": False,
    # Not judged. A missing `in_sessions` is never read as taken up.
    "in_sessions": None,
    "visibility": "private",
    "kind": "memory",
    "pending_role": None,
    "token_role": None,
    "pending_since": None,
    "pending_admins": [],
}
MEMBERSHIP_DESCRIPTION_CHARS = 80
_CODE_DESC_RE = re.compile(r"^Code index of (.+?)\s*\(read-only reference data\)\s*$")


def lean_memberships(
    payload: Any, asked: Callable[[dict[str, Any]], bool] = lambda _row: False
) -> Any:
    """namespace.list_mine rows without default-valued fields, descriptions
    clipped; the namespace and role always stay. Where the answer read the token's roles
    (`token_roles_read`), a row whose `token_role` was `asked` (`token_role_asked`) and is
    null says `none`: the token holds no role there, which a dropped null would leave a
    model to read as a row nobody asked about."""
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        return payload
    read = payload.get("token_roles_read") is True
    rows = []
    for r in payload["rows"]:
        if not isinstance(r, dict):
            rows.append(r)
            continue
        row = {
            k: v
            for k, v in r.items()
            if k not in _MEMBERSHIP_DEFAULTS or v != _MEMBERSHIP_DEFAULTS[k]
        }
        if read and r.get("token_role") is None and asked(r):
            row["token_role"] = "none"
        desc = row.get("description")
        if isinstance(desc, str):
            # the generated code-namespace text ("Code index of R @ B (read-only
            # reference data)") says only repo and branch
            m = _CODE_DESC_RE.match(desc)
            desc = m.group(1) if m else desc
            if len(desc) > MEMBERSHIP_DESCRIPTION_CHARS:
                desc = desc[:MEMBERSHIP_DESCRIPTION_CHARS].rstrip() + "…"
            row["description"] = desc
        if isinstance(row.get("joined_at"), str):
            row["joined_at"] = row["joined_at"][:10]  # the day is what "new here" needs
        rows.append(row)
    return {**payload, "rows": rows}


def token_role_asked(row: dict[str, Any]) -> bool:
    """Whether this request's namespace.list_mine asks the token's own role on `row`
    (`asks_token_role`)."""
    from server.auth import context as auth_context
    from server.identity.app.namespace_membership import asks_token_role

    auth = auth_context.current_auth()
    if auth is None:
        return False
    return asks_token_role(auth, str(row.get("role", "")), str(row.get("status", "active")))


def _with_ignored_args(op_name: str, out: Any, arguments: dict[str, Any] | None) -> Any:
    """The keys the op did not read, on the structured
    result — Claude Code hands the model structuredContent only."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import _note, attach, ignored_block
    from server.transport.epoch_nulls import scrub

    op = OPERATIONS_BY_NAME.get(op_name)
    if op is not None:
        out = scrub(op.output_model, out)  # a zero date is "never"
    block = ignored_block(op, arguments) if op is not None else {}
    if block and op is not None:
        _note(op, block["ignored_args"])
    return attach(out, block)


# The memory.for_file fields the MCP result leaves out: `printed` and the documents
# fields repeat lines of `rendered`, for a reader that takes lines out and for the
# plugins' own block; the anchored symbols and the documents-off notice only the plugins
# print.
_FOR_FILE_NOT_IN_MCP = frozenset(
    {
        "printed",
        "documents",
        "documents_header",
        "documents_more",
        "documents_rendered",
        "document_marks",
        "document_marks_header",
        "document_marks_more",
        "anchored_symbols",
        "anchored_more",
        "repository_documents",
    }
)


def mcp_op_result(
    op_name: str,
    result: Any,
    arguments: dict[str, Any] | None,
    hint: tuple[str, str] | None,
    *,
    toolset: str | None = None,
    trim: bool = True,
    reads_by_address: bool = True,
) -> Any:
    """The structured result an MCP `tools/call` returns for a registry op: the lean
    shape, a knowledge.search hit trimmed by `lean_document_hit` (`reads_by_address`
    false keeps its default `next`) with a label every hit carries stated once
    (`factor_label`) unless the answer serves live items, whose label it would read as, a
    knowledge.get answer without its default evidence values (`drop_evidence_defaults`)
    and it and each of its items without its label's defaults (`lean_label`), a
    memory.search answer whose hits leave out the default label and whose label shared by
    every hit is stated once on the answer (`lean_labels`), a context.pack cut to its
    bundle, a memory.for_file without the rows its `rendered` already prints, and the
    mentor hint as a key — unless the payload already carries it (a pack renders the same
    line in its `<mentor>` section). An explained document hit or fetched document keeps
    every field but its `_meta` (`without_item_meta`). `trim` false keeps the empty values
    `lean` drops: an answer cut for its depth holds a null where each array or object
    was."""
    out = lean_result(result, arguments) if trim else result
    if op_name in ("knowledge.search", "knowledge.get") and trim and _explained(arguments):
        out = without_item_meta(op_name, out)
    elif op_name == "knowledge.search" and trim:
        for hit in out.get("results") or []:  # the lean copy's, not the answer's
            if isinstance(hit, dict):
                lean_document_hit(hit, reads_by_address=reads_by_address)
        # A label stated on the answer would read as its live items' too.
        if not _serves_live(out.get("live")):
            factor_label(out)
    elif op_name == "knowledge.get" and trim and isinstance(out, dict):
        for item in [out, *(out.get("items") or [])]:  # the lean copy's
            if isinstance(item, dict):
                lean_label(item)
    elif op_name == "memory.search" and trim and not _explained(arguments):
        lean_labels(out)
    if op_name == "knowledge.get" and trim and isinstance(out, dict):
        drop_evidence_defaults(out)  # the lean copy's, as for a hit
    if op_name == "context.pack":
        out = lean_pack(out)
    if op_name == "memory.for_file" and isinstance(out, dict):
        out = {k: v for k, v in out.items() if k not in _FOR_FILE_NOT_IN_MCP}
    if op_name == "namespace.list_mine":
        out = lean_memberships(out, token_role_asked)
    if op_name == "tracker.duplicate_check" and not _explained(arguments):
        out = lean_dupcheck(out)
    if op_name.startswith("code.") and not _explained(arguments):
        from server.transport.code_lean import lean_code
        from server.transport.mcp_tools import listed_tool_names

        followups: frozenset[str] = frozenset()
        if op_name == "code.grep" and (arguments or {}).get("include_body") is False:
            # Both are code tools, which the listing of code tools alone keeps:
            # the toolset decides, whatever the URL's profile.
            candidates = {"loom_code_read", "loom_code_edit_context"}
            followups = frozenset(candidates.intersection(listed_tool_names(toolset)))
        elif op_name == "code.search":
            followups = frozenset({"loom_code_symbol"} & listed_tool_names(toolset))
        out = lean_code(op_name, out, arguments, followups=followups)
    # The request's fallbacks at the top, after the lean pass dropped the sections'
    # copies (`lean`).
    out = on_response(_with_ignored_args(op_name, out, arguments))
    if hint is not None and isinstance(out, dict):
        if hint[1] not in str(out.get("rendered") or ""):
            # A key, not another line before the JSON of content[0].text.
            out = {**out, "hint": hint[1], "hint_code": hint[0]}
    return out


# What a worklist kind's entry says of the kind and not of what waits: the same text in
# every answer, which a call that names no kind answers for every kind.
WORKLIST_KIND_TEXT: frozenset[str] = frozenset(
    {"reason", "settle_op", "settle_role", "listing_role"}
)


def other_kinds_as_counts(answer: dict[str, Any]) -> dict[str, Any]:
    """A worklist answer that lists rows, with each kind it lists no row of as its counts:
    that kind's entry leaves out its text (`WORKLIST_KIND_TEXT`) and each count that is null,
    and keeps `kind`, `total`, `truncated`, `capped` and each of `groups_total`,
    `open_conflicts` and `paused_reason` that is set. A kind's text is about 500 characters,
    and for every kind together it takes the room the listed rows need under the tool
    result bound. The entry of a kind the answer lists rows of is whole, and so is an
    answer that lists no rows."""
    listed = {row.get("kind") for key in ("items", "entries") for row in answer.get(key) or []}
    if not listed:
        return answer
    kinds = [
        kind
        if kind.get("kind") in listed
        else {k: v for k, v in kind.items() if k not in WORKLIST_KIND_TEXT and v is not None}
        for kind in answer.get("kinds") or []
    ]
    return {**answer, "kinds": kinds}


def fit_worklist(answer: dict[str, Any], bound: int) -> dict[str, Any]:
    """A worklist answer an assistant connection returns, cut toward `bound` characters as
    `Tools._request` measures a result: its listed rows dropped from the end until it fits
    or none is left, and the kind of a dropped row marked truncated, so every kind's total
    still says how many wait. `limit` bounds the rows, not a row's own fields: an upstream
    change, or the open drafts of a stale section's document. A cut is noted as the span of
    the rows the reply carries, which the fit narrows and the ledger row counts
    (`request_work.note_reply_carried`)."""
    rows_key = "entries" if answer.get("entries") else "items"
    rows = list(answer.get(rows_key) or [])
    held = len(rows)
    out = {**answer, rows_key: rows}
    cut: set[str] = set()
    while rows and len(json.dumps(out, ensure_ascii=False)) > bound:
        cut.add(str(rows.pop().get("kind")))
        out["kinds"] = [
            {**k, "truncated": True} if k.get("kind") in cut else k
            for k in answer.get("kinds") or []
        ]
    if len(rows) < held:
        request_work.note_reply_carried("namespace.worklist", {rows_key: (0, len(rows), held)})
    return out


def fit_for_assistant(op_name: str, answer: Any) -> Any:
    """`answer` as the connection returns it: on an assistant connection a
    `namespace.worklist` answer with the kinds it lists no row of as counts
    (`other_kinds_as_counts`), then cut to `assistant_max_tool_result_chars`
    (`fit_worklist`); any other as given. A served answer and its idempotent replay both
    pass through it."""
    if op_name != "namespace.worklist" or not assistant_call() or not isinstance(answer, dict):
        return answer
    from server.settings import settings

    return fit_worklist(other_kinds_as_counts(answer), settings.assistant_max_tool_result_chars)


# What a duplicate check tells the model. About half of an untrimmed
# `loom_tracker_duplicate_check` answer is the fit's statistics, the
# thresholds, per-leg timings and top lists, per-namespace legs and each
# item's feature vector; a model's answer cites the verdict, the items and
# `nearest`, never those.
DUPCHECK_DROP: frozenset[str] = frozenset(
    # The rerank block is operator telemetry; its reading rides each
    # `nearest` row (`rerank: {label, confidence}`).
    {"fit", "fit_at", "thresholds", "query", "legs", "by_namespace", "rerank"}
)
DUPCHECK_ITEM_DROP: frozenset[str] = frozenset({"features", "relation_recorded"})


def lean_dupcheck(payload: Any) -> Any:
    """The verdict and what it rests on: items (without feature vectors),
    closest, nearest, needs, the namespaces read, epistemic and availability, and
    the degraded legs' reasons."""
    if not isinstance(payload, dict):
        return payload
    out = {k: v for k, v in payload.items() if k not in DUPCHECK_DROP}
    # only the legs that dropped: which one and why
    legs = out.pop("leg_status", None)
    down = [
        {k: r.get(k) for k in ("name", "namespace", "reason", "message", "retried") if r.get(k)}
        for r in legs or []
        if isinstance(r, dict) and r.get("status") == "degraded"
    ]
    if down:
        out["leg_status"] = down
    for key in ("items", "closest"):
        rows = out.get(key)
        if isinstance(rows, list):
            out[key] = [
                {k: v for k, v in r.items() if k not in DUPCHECK_ITEM_DROP}
                if isinstance(r, dict)
                else r
                for r in rows
            ]
    return out


# Fields a memory hit ships that the model never acts on in a loom_search
# answer (~90 tokens per hit). `rank_score` stays (the order's reason), as do
# `memory_type`, dates that say WHEN the fact holds, and the key and excerpt
# (the answer).
SEARCH_HIT_DROP: frozenset[str] = frozenset({"similarity", "status", "source_class", "version"})
# The values of those a hit keeps: the class `fence_structured` fences a copied hit by, and
# the status of a replaced fact, which stands when its successor could not be read.
SEARCH_HIT_SAID: Mapping[str, frozenset[str]] = {
    "source_class": UNTRUSTED_CLASSES,
    "status": frozenset({"superseded"}),
}
# What a memory hit of a search at another time keeps beside the rest: the version
# served, when it was recorded, what happened to the key since, how its similarity was
# measured and why a hit has no text. An absent value is kept: it is part of the answer.
PAST_TIME_HIT_KEEP: tuple[str, ...] = (
    "version",
    "recorded_at",
    "since",
    "superseded_at",
    "matched_on",
    "withheld",
)


def _explained_search(payload: dict[str, Any], why: Callable[[dict[str, Any]], str]) -> Any:
    """`explain=true` is the lean shape plus one `why` per
    memory hit (the provenance note and the signed score components, the
    same string the text block prints), not the whole debug payload: the
    ~700-token reader paragraph, the reader block that repeats the hits and
    the retrieval estimates would be 4x the lean answer for a client that
    reads `structuredContent` only (Claude Code)."""
    mem = payload.get("memory")
    hits = mem.get("results") if isinstance(mem, dict) else None
    notes = [why(h) if isinstance(h, dict) else "" for h in (hits or [])]
    out = lean(payload, top=True)
    lean_hits = (out.get("memory") or {}).get("results") or []
    for h, note in zip(lean_hits, notes, strict=False):
        if note and isinstance(h, dict):
            h["why"] = note
    return out


# What a knowledge hit carries into loom_search. `score` is the fusion score and the
# order already carries the ranking (fused, or a reranker's when `reranked_by` is
# set); `source` is always "knowledge" in the knowledge section; `tags` are
# ingestion metadata (~8% of the section's tokens, read by no consumer); `bodies="full"`
# / `"unit"` keep the tags, `"none"` drops the chunk text too. The chunk text
# itself stays whole by default: a 300-char window lost the answer in 30% of
# relevant hits, and the best window policy saved less than the follow-up
# knowledge.get it forced would cost.
KNOWLEDGE_HIT_DROP: tuple[str, ...] = ("score", "source")

# The evidence values of a document hit that say no more than their documented default
# (docs/reference/read-envelope.md#evidence-fields): a passage a search found, from a
# source no admin graded, in the fused order.
EVIDENCE_DEFAULTS: Mapping[str, Any] = MappingProxyType(
    {"evidence": "discovery", "authority": "unrated", "ranked_by": "fusion"}
)


def drop_evidence_defaults(answer: dict[str, Any]) -> None:
    """Delete in place each EVIDENCE_DEFAULTS value `answer`, a document hit or a
    `knowledge.get` answer, holds."""
    for key, value in EVIDENCE_DEFAULTS.items():
        if answer.get(key) == value:
            del answer[key]


def lean_evidence(hit: dict[str, Any], *, reads_by_address: bool = True) -> None:
    """Trim a document hit's evidence in place: the EVIDENCE_DEFAULTS values, a
    `current` lifecycle status, and a `next` that is the default read of the hit's whole
    document (`hit_evidence.is_default_next`) where the reader was told to make that read
    from the hit's address (`reads_by_address`: the `loom_search` description says so,
    and a compact-shaped profile sends none of it but its first paragraph). A `next`
    naming any other call or other arguments stays. The passages' authors are named once
    each, by name; `authors_total` still counts the passages. `ref`, `matched_by` and
    `text_range` stay: a reader passes them back."""
    drop_evidence_defaults(hit)
    guidance = hit.get("use_guidance")
    lifecycle = guidance.get("lifecycle") if isinstance(guidance, dict) else None
    if isinstance(lifecycle, dict) and lifecycle.get("status") == "current":
        del lifecycle["status"]
    if reads_by_address and is_default_next(hit.get("next"), hit):
        del hit["next"]
    locator = hit.get("locator")
    if isinstance(locator, dict) and isinstance(authors := locator.get("authors"), list):
        names = (a.get("name") for a in authors if isinstance(a, dict))
        locator["authors"] = list(dict.fromkeys(name for name in names if name))


def _defaults(model: type[BaseModel]) -> Mapping[str, Any]:
    """The default of each optional field of `model`."""
    return MappingProxyType(
        {
            name: field.get_default(call_default_factory=True)
            for name, field in model.model_fields.items()
            if not field.is_required()
        }
    )


_DISCUSSION_DEFAULTS = _defaults(DiscussionHit)
_TURN_DEFAULTS = _defaults(Turn)
_QUOTE_DEFAULTS = _defaults(DecisionQuoteHit)
# The defaults of a decision's confirmation but its state, which every decision hit names.
_CONFIRMATION_DEFAULTS = MappingProxyType(
    {k: v for k, v in _defaults(Confirmation).items() if k != "state"}
)


def lean_discussion(hit: dict[str, Any]) -> None:
    """Trim a meeting's or chat's `discussion` on a document hit in place: each field at
    its model default, in the block and in each cited turn, so a client that fills a
    missing field from its declared default reads the value the server holds, and a
    `title` equal to the hit's, whose `""` default no listed schema declares
    (`mcp_schemas.collapse_nullable`)."""
    block = hit.get("discussion")
    if not isinstance(block, dict):
        return
    _drop_matching(block, _DISCUSSION_DEFAULTS)
    if "title" in block and block["title"] == hit.get("title"):
        del block["title"]
    for turn in block.get("turns") or []:
        if isinstance(turn, dict):
            _drop_matching(turn, _TURN_DEFAULTS)


def lean_decision(hit: dict[str, Any]) -> None:
    """Trim a decision hit of `loom_search` in place: each value of its `confirmation` but
    the state at its default (no service check, no stale review, no evidence asked for),
    and its `quote` (`lean_quote`)."""
    confirmation = hit.get("confirmation")
    if isinstance(confirmation, dict):
        _drop_matching(confirmation, _CONFIRMATION_DEFAULTS)
    lean_quote(hit)


def lean_quote(hit: dict[str, Any]) -> None:
    """Trim a decision hit's `quote` in place: each field at its model default (no
    recording file, no offset, no link), so a client that fills a missing field from its
    declared default reads the value the server holds, and the offset its `offset_text`
    says ("12:34 into recording 2 of 2"), whose null default no listed schema declares
    (`mcp_schemas.collapse_nullable`). The hit leaves out its `source_resource_id` where
    it cites the document the quote's `next` reads and its section heading adds nothing:
    the heading is empty, or `offset_text` places the decision closer. A document's
    heading, or the time window of a meeting quote with no turn, stays: it is the only
    place the hit names inside the document."""
    quote = hit.get("quote")
    if not isinstance(quote, dict):
        return
    _drop_matching(quote, _QUOTE_DEFAULTS)
    if quote.get("offset_text"):
        quote.pop("offset_start_ms", None)
    args = (quote.get("next") or {}).get("arguments")
    if not args:
        return
    cited = citation_prefix(str(args.get("namespace", "")), str(args.get("source_uri", "")))
    rid = str(hit.get("source_resource_id", ""))
    if rid == cited or (rid.startswith(cited) and quote.get("offset_text")):
        del hit["source_resource_id"]


def _drop_matching(item: dict[str, Any], values: Mapping[str, Any]) -> None:
    """Delete each key of `item` whose value equals the one `values` gives for it."""
    for key in [k for k, v in item.items() if k in values and values[k] == v]:
        del item[key]


def lean_document_hit(hit: dict[str, Any], *, reads_by_address: bool = True) -> None:
    """Trim a document hit of `loom_search` or `knowledge.search` in place for MCP: its
    evidence values at their default (`lean_evidence`; `reads_by_address` false keeps the
    default `next`, since a compact-shaped profile never reads that a hit without `next`
    is read by its address), its `discussion`'s defaults and repeated title
    (`lean_discussion`), a false `noise`, since only a noise label reaches the model, and
    its label's defaults (`lean_label`)."""
    lean_evidence(hit, reads_by_address=reads_by_address)
    lean_discussion(hit)
    if not hit.get("noise"):
        hit.pop("noise", None)
    lean_label(hit)


def lean_label(item: dict[str, Any]) -> None:
    """Trim a hit's or fetch's information-flow label in place: a document's `_meta`,
    which the tool result's `_meta` carries (`result_labels`), and its defaults, the
    audience label `members` and a false `machine_authored`. Only the item's own: a
    continuation's `machine_authored` argument is a read option, kept whatever it says."""
    item.pop("_meta", None)
    if item.get("audience_label") == DEFAULT_LABEL:
        del item["audience_label"]
    if item.get("machine_authored") is False:
        del item["machine_authored"]


def without_item_meta(op_name: str, answer: Any) -> Any:
    """A copy of a `knowledge.search` answer (or a search's knowledge section) or a
    `knowledge.get` answer with no item's `_meta`, which repeats the item's label fields
    and which the tool result's own `_meta` carries (`result_labels`); the answer itself,
    whose labels that is built from, is unchanged."""
    if not isinstance(answer, dict):
        return answer
    if op_name == "knowledge.get" and "items" not in answer:
        return _without_meta(answer)
    key = "items" if op_name == "knowledge.get" else "results"
    listed = answer.get(key)
    if not isinstance(listed, list):
        return answer
    return {**answer, key: [_without_meta(item) for item in listed]}


def _without_meta(item: Any) -> Any:
    """A copy of `item`, a dumped document hit or fetched document, without its `_meta`."""
    return {k: v for k, v in item.items() if k != "_meta"} if isinstance(item, dict) else item


def _serves_live(section: Any) -> bool:
    """Whether `section`, a `knowledge.search` answer's `live` section, serves an item: a
    hit or a row of a live source's operation."""
    return isinstance(section, dict) and bool(section.get("results") or section.get("op_results"))


# The lists of a section, or of an answer, whose items are hits that each carry an
# audience label: every section's `results`, a duplicate check's `closest` and `nearest`
# beside them (`TRACKER_ITEM_LISTS`), and a memory answer's rows taken up from other
# namespaces and the caller's own private notes.
LABELLED_HIT_LISTS: tuple[str, ...] = (*TRACKER_ITEM_LISTS, "taken_up_results", "private_results")

# The `loom_search` sections whose hits carry an audience label, besides `knowledge`,
# whose hits `lean_knowledge_hits` trims with their evidence.
LABELLED_SECTIONS: tuple[str, ...] = (
    "memory",
    "conversations",
    "profile",
    "tracker",
    "catalog",
    "live",
)


def labelled_hits(section: Any) -> list[dict[str, Any]]:
    """The hits of `section` that carry an audience label, list by list
    (`LABELLED_HIT_LISTS`); [] for anything but a section."""
    if not isinstance(section, dict):
        return []
    lists = (section.get(key) for key in LABELLED_HIT_LISTS)
    return [h for hits in lists if isinstance(hits, list) for h in hits if isinstance(h, dict)]


def factor_label(section: dict[str, Any]) -> None:
    """State the audience label every hit of `section` carries once, as the section's
    `audience_label`, and leave it off the hits; with mixed labels each hit keeps its
    own. A hit that names none then reads the section's label, or `members` when the
    section names none: one with `members` among others names none (`lean_label`), so
    the section can state no other. Every list of hits counts (`LABELLED_HIT_LISTS`), so
    a section's label holds for each of its hits; a section that also serves rows of live
    sources' operations, which carry none, states no label, which would read as theirs."""
    hits = labelled_hits(section)
    labels = {h.get("audience_label") for h in hits}
    if len(hits) < 2 or len(labels) != 1 or None in labels or section.get("op_results"):
        return
    section["audience_label"] = labels.pop()
    for h in hits:
        del h["audience_label"]


def lean_labels(section: Any) -> None:
    """Trim the labels of a section's hits in place: each hit's default label
    (`lean_label`), then a label every hit carries stated once (`factor_label`)."""
    if not isinstance(section, dict):
        return
    for h in labelled_hits(section):
        lean_label(h)
    factor_label(section)


def lean_knowledge_hits(
    section: Any,
    bodies: Any,
    home_ns: str = "",
    *,
    explained: bool = False,
    reads_by_address: bool = True,
) -> None:
    """Trim loom_search's knowledge hits in place. A hit is trimmed by `lean_document_hit`
    (`reads_by_address` false keeps its default `next`), its `_meta` among what it leaves
    out; an `explained` call's hit leaves out its `_meta` but none of its evidence or label
    fields, and the tool result's `_meta` carries its label (`result_labels`). A hit
    keeps its namespace unless that is `home_ns` and the hit keeps a `next`. A label
    every hit carries is stated once on the section (`factor_label`)."""
    if not isinstance(section, dict):
        return
    mode = str(bodies or "excerpt")  # unset leans as excerpt: no tags
    for h in section.get("results") or []:
        if not isinstance(h, dict):
            continue
        if explained:
            h.pop("_meta", None)
        else:
            lean_document_hit(h, reads_by_address=reads_by_address)
        for k in KNOWLEDGE_HIT_DROP:
            h.pop(k, None)
        if not h.get("hidden"):
            h.pop("hidden", None)  # only a hidden-text label reaches the model
        if h.get("discussion") is None:
            h.pop("discussion", None)  # only a meeting's or chat's hit carries one
        if mode not in ("full", "unit"):
            h.pop("tags", None)
        if mode == "none":
            h.pop("content", None)
        # A hit without `next` is read whole by its address, so it keeps its namespace: a
        # read that names none lands in the caller's default, which need not be the
        # namespace the search addressed.
        if home_ns and "next" in h and str(h.get("namespace") or "") == home_ns:
            h.pop("namespace", None)
        anchors = h.get("stale_anchors")
        if isinstance(anchors, list) and len(anchors) > mark_notes.NAMED:
            # the first anchors and how many more: the note already names what changed
            h["stale_anchors_more"] = len(anchors) - mark_notes.NAMED
            h["stale_anchors"] = anchors[: mark_notes.NAMED]
    if not explained:
        factor_label(section)


def lean_conversation_hits(section: Any, bodies: Any, home_ns: str = "") -> None:
    """Trim loom_search's conversation hits in place: the
    per-turn `msg_id` (the `ref` reads around the turn and the `thread_id` opens the
    thread; 13% of the section's tokens), the `source` and `match` the ranking used,
    `deletable` (the leg never computes it), `ts` to the minute, the home namespace.
    `bodies="full"` / `"unit"` keep the msg_id; unset leans as excerpt."""
    if not isinstance(section, dict):
        return
    keep_ids = str(bodies or "excerpt") in ("full", "unit")
    for h in section.get("results") or []:
        if not isinstance(h, dict):
            continue
        if not keep_ids:
            h.pop("msg_id", None)
        h.pop("source", None)
        h.pop("match", None)
        h.pop("deletable", None)
        ts = h.get("ts")
        if isinstance(ts, datetime):  # the payload's timestamps are unconverted
            h["ts"] = ts.strftime("%Y-%m-%d %H:%M")
        if home_ns and str(h.get("namespace") or "") == home_ns:
            h.pop("namespace", None)


def lean_catalog_hits(section: Any, home_ns: str, *, reads_by_address: bool) -> None:
    """Trim the catalogue hits in place: `evidence`, which every one holds as
    `discovery`, a `next` that reads the card at the hit's own address and namespace
    where the reader was told to read a hit by its address (`reads_by_address`), and
    `namespace` when it is the caller's home namespace and the hit keeps its `next`,
    which names it."""
    hits = section.get("results") if isinstance(section, dict) else None
    for h in hits if isinstance(hits, list) else ():
        if not isinstance(h, dict):
            continue
        if h.get("evidence") == "discovery":
            h.pop("evidence")
        if reads_by_address and is_default_next(h.get("next"), h):
            del h["next"]
        if home_ns and "next" in h and h.get("namespace") == home_ns:
            h.pop("namespace")


def lean_search_result(
    payload: Any,
    arguments: dict[str, Any] | None,
    home_ns: str = "",
    why: Callable[[dict[str, Any]], str] | None = None,
    *,
    reads_by_address: bool = True,
) -> Any:
    """`lean_result` for `loom_search`: the structured memory hits drop
    `similarity` (rank_score carries the order), `status` (kept on a
    replaced fact), `source_class` (kept on a hit copied from outside Loom, whose text
    `fence_structured` fences by it), `version` (a write receipt, not a read),
    `created_at` when the row carries a `valid_at` or `temporal_anchor` and no
    `code_state` (the day a memory that names code was written), `user_id` when
    it is the placeholder of a row no user wrote, and
    `namespace` when it is the caller's home namespace; the memory section
    drops its zero counters, and a decision hit its confirmation's and its quote's
    default values and what its quote says again (`lean_decision`). `explain=true` adds a
    `why` per hit to that shape when `why` is given, and keeps every decision field. The
    coverage block stays whole, and an answer for another time (a block with `clock`)
    keeps `PAST_TIME_HIT_KEEP` on each memory hit. A knowledge hit is trimmed by
    `lean_knowledge_hits`, for a reader told to read a hit by its address with
    `reads_by_address`, and every other section's labels by `lean_labels`, unless
    `explain=true`. The full answer the assistant toolset reads keeps every field but
    each document hit's `_meta` (`without_item_meta`)."""
    explain = bool(arguments and arguments.get("explain"))
    if explain and why is not None and isinstance(payload, dict):
        out: Any = _explained_search(payload, why)
    else:
        out = lean_result(payload, arguments)
    if not isinstance(out, dict):
        return out
    if out is payload:
        knowledge = out.get("knowledge")
        if isinstance(knowledge, dict) and knowledge.get("results"):
            # The full answer, as the assistant toolset reads it: a copy whose document
            # hits leave out only their `_meta`, which the tool result's `_meta` carries.
            return {**out, "knowledge": without_item_meta("knowledge.search", knowledge)}
        return out
    bodies = (arguments or {}).get("bodies")
    lean_knowledge_hits(
        out.get("knowledge"),
        bodies,
        home_ns,
        explained=explain,
        reads_by_address=reads_by_address,
    )
    lean_conversation_hits(out.get("conversations"), bodies, home_ns)
    lean_catalog_hits(out.get("catalog"), home_ns, reads_by_address=reads_by_address)
    if not explain:
        for name in LABELLED_SECTIONS:
            lean_labels(out.get(name))
    # The answer carries its coverage block whole.
    coverage = payload.get("coverage") if isinstance(payload, dict) else None
    if coverage is not None:
        out["coverage"] = coverage
    mem = out.get("memory")
    if not isinstance(mem, dict):
        return out
    past = isinstance(coverage, dict) and coverage.get("clock") is not None
    full_hits = (payload.get("memory") or {}).get("results") or [] if past else []
    # A private note is trimmed as a memory hit is. An answer for another time has none.
    for i, h in enumerate([*(mem.get("results") or []), *(mem.get("private_results") or [])]):
        if not isinstance(h, dict):
            continue
        for k in SEARCH_HIT_DROP:
            if h.get(k) not in SEARCH_HIT_SAID.get(k, ()):
                h.pop(k, None)
        if not explain:
            lean_decision(h)
        if i < len(full_hits):
            for k in PAST_TIME_HIT_KEEP:
                h[k] = full_hits[i].get(k)
        if (h.get("valid_at") or h.get("temporal_anchor")) and not h.get("code_state"):
            h.pop("created_at", None)
        if h.get("user_id") == SENTINEL:
            h.pop("user_id", None)
        if home_ns and str(h.get("namespace") or "") == home_ns:
            h.pop("namespace", None)
    for k in ("bodies_returned", "bodies_elided", "tokens_returned", "scratchpad_blocks"):
        if k in mem and not mem[k]:
            mem.pop(k, None)
    return out


# Clients whose model reads the whole CallToolResult — Codex calls MCP tools
# from its code-mode script and prints the result object, so the model reads
# `content.text` AND `structuredContent`, paying for the answer twice. For
# these the text block is a pointer and the typed half carries the answer (the
# half Claude Code already reads alone). Errors keep both: they are short and a
# client may surface only the text.
SINGLE_CHANNEL_AGENTS: frozenset[str] = frozenset({"codex"})
STRUCTURED_POINTER = "Result in structuredContent."
# Clients whose model reads `structuredContent`: Claude Code hands its model that half
# alone, and a single-channel client prints it. Other clients parse it, so theirs is left
# as the op answers it.
STRUCTURED_READERS: frozenset[str] = frozenset({"claude-code", *SINGLE_CHANNEL_AGENTS})


def fence_structured(resp: dict[str, Any], agent: str) -> dict[str, Any]:
    """A `tools/call` answer for a client whose model reads `structuredContent`
    (`STRUCTURED_READERS`): that half with the text of each item copied from outside Loom
    or read live fenced under a nonce drawn for the call, as the text block is
    (`tool_text`); the MCP primer says what the fence means. Unchanged otherwise. The
    `full` profile's `outputSchema` bounds the length of no field a fence lengthens
    (`mcp_schemas.full_descriptor`)."""
    result = resp.get("result")
    if agent not in STRUCTURED_READERS or not isinstance(result, dict) or result.get("isError"):
        return resp
    nonce = prompt_fence.new_nonce()
    fenced, count = prompt_fence.fence_untrusted(result.get("structuredContent"), nonce)
    return {**resp, "result": {**result, "structuredContent": fenced}} if count else resp


def single_channel(resp: dict[str, Any], agent: str, *, caller_type: str = "") -> dict[str, Any]:
    """Drop the duplicate text block of a `tools/call` answer for a client
    that reads the whole result (`SINGLE_CHANNEL_AGENTS`), keeping the note on the fence
    of a text block which fenced an item (`tool_text`), its first line or the one after
    `searched`, whichever block that is: a mirror-marked `loom_search` answer's flag block
    comes first. A call that declares the `sdk` caller type (`SDK_CALLER`) keeps its text
    whatever agent its connection names: an SDK's toolset helper hands its model the text
    alone."""
    if agent not in SINGLE_CHANNEL_AGENTS or caller_type == SDK_CALLER:
        return resp
    result = resp.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        return resp
    if not result.get("structuredContent") or not isinstance(result.get("content"), list):
        return resp
    content = [c for c in result["content"] if isinstance(c, dict)]
    if any(c.get("type") != "text" for c in content):
        return resp  # images / resources ride only in content
    note = prompt_fence.UNTRUSTED_NOTE
    fenced = any(note in str(c.get("text", "")).split("\n", 2)[:2] for c in content)
    text = f"{note}\n{STRUCTURED_POINTER}" if fenced else STRUCTURED_POINTER
    return {**resp, "result": {**result, "content": [{"type": "text", "text": text}]}}
