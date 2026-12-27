"""Answer-owned calls through the existing authenticated MCP transport."""

from __future__ import annotations

import asyncio
import functools
import itertools
import json
import math
import time
from collections.abc import Coroutine, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import KW_ONLY, dataclass, field
from typing import Any, Final, Literal, NamedTuple

import httpx

from server.assistant.app import sink
from server.assistant.app.charts import CHART_TOOL
from server.assistant.app.clarify import CLARIFY_TOOL
from server.assistant.domain import budgets, context, live_cites
from server.assistant.domain.budgets import WRAPPED_UP_CODE, WRAPPED_UP_TEXT
from server.assistant.domain.live_cites import LIVE_OP
from server.assistant.domain.recoverable import (
    PAGE_EXPIRED_CODE,
    Recoverable,
    classify,
    handle_expired,
    load_refusal,
)
from server.assistant.domain.repeat import (
    WIDEN_FIELD,
    hit_ids,
    repeat_key,
    sent_key,
    unseen,
    widen_key,
)
from server.assistant.domain.searched import page_handle
from server.auth import audience_label, reach
from server.clients._http import new_client
from server.core import request_work, shielded
from server.core.errors import (
    AssistantUpstreamError,
    AuthInsufficientError,
    LoomServerError,
    RateLimitedError,
    error_class,
)
from server.core.read_envelope import RESUME_ARGS, LegCoverage
from server.identity.domain.read_scope import keeps_audience
from server.live.api.models import LiveCallIn
from server.live.app.query import parse_address, parse_source
from server.llm import endpoint_posture
from server.llm.customer import ModelCallsDisabled
from server.observability import metrics
from server.observability.cost_accumulator import CostWatch, watch_costs
from server.operations.base import Operation, nested_unmarked
from server.operations.toolsets import (
    ASSISTANT_DROPPED_ARGS,
    ASSISTANT_FORCED_ARGS,
    ASSISTANT_OP_INPUTS,
    ASSISTANT_SET_MEMBER_OPS,
    ASSISTANT_SET_SEARCH_OPS,
    assistant_ops,
    cap_assistant_lists,
    capped_list_properties,
    namespace_from_connection,
)
from server.settings import settings

_app: Any = None

# What a call of an op without an `ASSISTANT_OP_INPUTS` row may name, from the model or
# the host's plan. A name in it that the MCP listing hides (`MCP_HIDDEN`) is accepted and
# not offered to the model (`Tools.descriptors`).
_INPUTS = frozenset(
    {
        "query",
        "question",
        "memory_key",
        "name",
        "symbol_id",
        "path",
        "section",
        "anchor",
        "source_uri",
        "sql",
        "top_k",
        "limit",
        "agent",
        "user_id",
        "session_id",
        "include_body",
        "include_history",
        "include_examples",
        "lead",
        "kinds",
    }
)
# What a call of an op whose answer holds content may not name under a narrowed audience:
# the audience's gate serves no one user's rows (`gates._audience_read_scope`).
_USER_ROWS = frozenset({"user_id"})
# What a cut result's `cut.next` names so the model can read on: accepted as it is sent on
# an op whose input declares it, and never offered to the model. `reply_chars` is always
# the host's bound (`Tools.prepare`); `page` reads the hits a cut search reply left out,
# `cursor` the rows after those a cut `knowledge.list` reply kept, and the `reply_*`
# position the rest of any other cut reply.
_CONTINUED = frozenset({"reply_chars", *RESUME_ARGS, "page", "cursor"})
# What a code read's call carries that the host or the connection set, so the `cut.next`
# of its cut reply repeats it: the code plane's namespace and the memory home its lessons
# read, which the connection fills, and the token budget the host sets (`Tools.prepare`).
_CODE_SET = frozenset({"namespace", "lesson_namespaces", "token_budget"})
# The reply budget a call is sent with is the result bound less this many characters: the
# most the MCP transport adds after fitting: ignored_args, request_id, a degraded note.
RESULT_HEADROOM_CHARS: Final = 512

# The read of a page of an earlier call's stored result that a cut live result's `next`
# names, in place of calls: accepted as it is sent and never offered, as `_CONTINUED` is.
_LIVE_PAGE: Final = frozenset({"handle", "offset", "limit", "format"})
# The input the host sets on every live request that runs calls: how long it may wait.
_LIVE_DEADLINE: Final = "deadline_ms"
# The keys of an ad hoc statement on a live source: an answer runs approved operations,
# and ad hoc SQL where a live source of its set runs it (`Tools.live_sql`), never
# PromQL. A call carrying a key it does not run is refused before the rest of its keys
# are checked, and the call the model is offered holds none of them (`_offered_calls`).
_AD_HOC_KEYS: Final = frozenset({"source", "sql", "promql"})
_PROMQL_KEYS: Final = frozenset({"promql"})
_CALL_KEYS: Final = frozenset(LiveCallIn.model_fields)
# What the model reads of one call of `live.query`, in place of `LiveCallIn`'s own
# description, which names the PromQL queries an answer never runs: an approved
# operation's, or with ad hoc SQL a statement's too.
_NAMED_CALL: Final = (
    "One call of an approved operation: its `op`, <namespace>/<live source>/<operation>, "
    "and its typed `params`."
)
_SQL_CALL: Final = (
    f"{_NAMED_CALL} Or one read-only SQL statement, `sql`, on a live source, `source` as "
    "<namespace>/<live source>, which runs only where its admin turned ad hoc SQL on."
)
# Why a live call holding an ad hoc key the answer does not run is refused, unsent.
_NAMED_ONLY: Final = Recoverable("NAMED_OPERATIONS_ONLY", "this answer runs named operations only")
_PROMQL_NOT_RUN: Final = Recoverable(
    "PROMQL_NOT_RUN", "this answer runs operations and SQL, not PromQL"
)
# not a setting: the least time worth sending a live call in, before the answer's
# wrap-up threshold; with less left, the call is refused
LIVE_MIN_DEADLINE_MS: Final = 1000
# The refusal of a chart declaration past the tool budget, uncounted: it spends nothing,
# so it never ends the answer as an op call past the budget does.
_NO_CALLS_LEFT: Final = Recoverable("TOOL_BUDGET", "the answer has no tool calls left")


def set_app(app: Any) -> None:
    global _app
    _app = app


@dataclass
class Receipt:
    op: str
    arguments: dict[str, Any]
    result: dict[str, Any]
    origin: str
    duration_ms: int
    cost_usd: float = 0.0
    _: KW_ONLY
    # The (org, namespace) pairs whose stored text `result` may hold beyond the answer's
    # namespace, and the kinds of record whose namespace the call named, noted inside the
    # call (`endpoint_posture.watch_quotes`).
    quoted: frozenset[tuple[str, str]] = frozenset()
    quoted_records: frozenset[endpoint_posture.RecordKind] = frozenset()
    # How many items of the result its answer's audience may not read
    # (`sink.withheld_items`): above zero, `result` is `withheld_result`'s and nothing the
    # call answered reached the model.
    withheld: int = 0


def withheld_result(withheld: int) -> dict[str, Any]:
    """What the model and the receipt read of a result withheld for the answer's audience:
    how many of its items the audience may not read, and none of its content."""
    return {"withheld_for_audience": withheld}


# What became of a call: it answered (`ok`), was refused in a way the model can correct
# (`recoverable`), repeated an earlier call (`repeat`) or came after the answer began
# wrapping up (`wrapped_up`). Only an answered call has a receipt.
CallOutcome = Literal["ok", "recoverable", "repeat", "wrapped_up"]


@dataclass
class CallRecord:
    """One tool call of an answer: its id, its op and arguments (as sent, or as asked for
    a call that was not sent), who asked for it, its outcome, the result the model is
    shown, a recoverable refusal's code, how long it ran, what it cost, the receipt of a
    call that answered, and the coverage leg a refusal marks with no receipt to hold it (a
    live request refused for load, `Recoverable.leg`)."""

    call_id: str
    op: str
    arguments: dict[str, Any]
    origin: str
    outcome: CallOutcome
    result: dict[str, Any] = field(default_factory=dict)
    code: str = ""
    duration_ms: int = 0
    cost_usd: float = 0.0
    receipt: Receipt | None = None
    leg: LegCoverage | None = None


class Sent(NamedTuple):
    """The call that sent a request first, and the key of the search it runs or
    continues (its own request's key for any other call)."""

    call_id: str
    search: str


class Widest(NamedTuple):
    """The widest width a widenable search answered at, the call that asked for it, and
    every hit the search's calls returned."""

    width: int
    call_id: str
    hits: frozenset[str]


@dataclass
class Prepared:
    """A call that passed every check and is ready to send: its record (outcome and
    result filled when it ran), the tool name, its repeat key, the key of the search it
    runs or continues, whether its send ended, answered or refused as the model can
    correct (`Tools.dispatch`), and what the host adds to its arguments as it sends them:
    a live request's `deadline_ms`, which shrinks as the answer runs, so it is in no key."""

    record: CallRecord
    tool: str
    key: str
    search: str
    ended: bool = False
    timing: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Refusal:
    """A tool's `isError` answer: its structured body (None when it is no object) and its
    text."""

    body: dict[str, Any] | None
    text: str


# What a tool answers a request with: its structured result, or its refusal.
Reply = dict[str, Any] | Refusal
# A tool's reply with its result's label (`_meta.ifc`); None for a refusal or for a
# result that serves no labelled item, as any result of an op that labels none.
LabelledReply = tuple[Reply, dict[str, Any] | None]


@functools.cache
def _contentless_ops() -> frozenset[str]:
    """The assistant ops whose answer holds no stored content
    (`Operation.returns_content`)."""
    return frozenset(op.name for op in assistant_ops() if not op.returns_content)


def reads_content(op: str) -> bool:
    """Whether a call of `op` may answer stored content: a memory row, a document, a code
    file, a live result. An op the assistant toolset does not list counts as one."""
    return op not in _contentless_ops()


def _refused_under_audience(op: Operation) -> bool:
    """Whether the gate refuses a call of `op` under a token bound to a narrowed audience:
    an op whose answer holds content reads for the audience (`gates.audience`), and one
    that cannot keep its answer inside the audience's read scope is refused
    (`gates._audience_read_scope`)."""
    return op.returns_content and not keeps_audience(op.name)


class Tools:
    def __init__(
        self,
        org: str,
        namespace: str,
        token: str,
        run_id: str,
        members: tuple[str, ...] = (),
        *,
        destination: reach.Audience = reach.SELF,
        repeat_results: bool = False,
        ends: float = math.inf,
        live: bool | None = None,
    ) -> None:
        """`destination`: the audience the answer's token is bound to, spelled as the
        token carries it, when it narrows what the asker reads; `reach.SELF` for an answer
        to its asker alone. A result it may not read is withheld (`dispatch`). `ends`: the
        loop time the answer is cut at. `live`: the request's `live` option, which every
        `search.query` call carries when it is set."""
        self.org, self.namespace, self.token, self.run_id = org, namespace, token, run_id
        # The answer's set, the home namespace first: what its token reads.
        self.members = members or (namespace,)
        self.destination = destination
        self.narrowed = destination.kind != "self"
        # Whether a repeat carries the result it repeats: where the provider may clear old
        # tool results from its context, the model may no longer see it.
        self.repeat_results = repeat_results
        self.ends = ends
        self.live = live
        # Each offered live operation's title, by address, which its calls carry, whether
        # a live source of the answer's set runs ad hoc SQL, which its calls are then
        # offered, and whether it offers approved composite reads, which `live.query`'s
        # description then says how to call and cite: set with the offer, from the
        # answer's catalogue (`agent._mode`).
        self.live_titles: dict[str, str] = {}
        self.live_sql = False
        self.live_composites = False
        # The model is not handed a tool that always refuses: SQL without a ClickHouse
        # user per statement to run it as, or an op the audience's gate refuses.
        sql = settings.ch_users_per_statement()
        ops = assistant_ops()
        self.operations = {
            op.mcp_tool_name: op
            for op in ops
            if (sql or op.name != "insights.query")
            and not (self.narrowed and _refused_under_audience(op))
        }
        self._tool_names = {op.name: op.mcp_tool_name for op in ops}
        # Every call in the order it ran, a turn's chart declarations after its op calls,
        # and the receipts of those that answered.
        self.calls: list[CallRecord] = []
        self.receipts: list[Receipt] = []
        # The calls the tool budget counts: those sent, each call of a live request, and a
        # live request refused before it is sent.
        self.calls_used = 0
        # Each request's repeat key, mapped to the call that sent it first. A key is held
        # from the moment its call passes its checks; a call the op refused as the model
        # can correct holds its `repeat.sent_key` instead.
        self.seen: dict[str, Sent] = {}
        # The repeat keys of the chart declarations refused since the answer last held a
        # new query result (`hold_refusal`, `recheck`).
        self.refusals: list[str] = []
        # Each page handle a reply's `cut.next` named, mapped to the key of the search it
        # continues: a page call carries no filters to key that search by. A live call's
        # handle maps to the key of the request that stored it.
        self.pages: dict[str, str] = {}
        # Each live handle, mapped to the `cite` marker of the call whose rest it stores.
        self.handle_cites: dict[str, str] = {}
        # The signature of each call a reply named to read on (`_next_calls`): its
        # `cut.next`, a live call's own included, its graph's and each graph node's. Such a
        # call may name an input outside the tool's bounded schema.
        self.handed: set[str] = set()
        # Each widenable search without its width, mapped to the widest call of it.
        self.widths: dict[str, Widest] = {}
        # The ids of the answer's JSON-RPC requests.
        self._ids = itertools.count(1)

    def name_of(self, op: str) -> str:
        """The tool name an assistant op is called by, as the MCP listing names it."""
        return self._tool_names[op]

    def counts(self, name: str, args: Mapping[str, Any]) -> int:
        """The tool calls a call of tool `name` with `args` counts once it is sent: one per
        call of a live request (`_counted`), else one."""
        op = self.operations.get(name)
        return _counted(args) if op is not None and op.name == LIVE_OP else 1

    def inputs(self, op: Operation) -> frozenset[str]:
        """What a call of `op` may name: its `ASSISTANT_OP_INPUTS` row, else the shared
        set. Under a narrowed audience an op whose answer holds content takes no
        `user_id`, which the audience's gate refuses."""
        inputs = ASSISTANT_OP_INPUTS.get(op.name, _INPUTS)
        return inputs - _USER_ROWS if self.narrowed and op.returns_content else inputs

    def allowed(self, op: str) -> tuple[str, ...]:
        """The namespaces a call of `op` may name: any of the answer's set for an op that
        reads one namespace of it, the home namespace for every other op."""
        return self.members if op in ASSISTANT_SET_MEMBER_OPS else (self.namespace,)

    def forced(self, op: str) -> dict[str, object]:
        """The arguments a call of `op` carries whatever the model sent: the op's own, and
        on a search of the set the whole set, so that one call reads all of it
        (`search.query` reads only the names it lists; `knowledge.search` reads its home
        `namespace` once, listed or not), and on `search.query` the request's `live`
        option when it is set, which decides whether it reads live sources too."""
        out = dict(ASSISTANT_FORCED_ARGS.get(op, {}))
        if op in ASSISTANT_SET_SEARCH_OPS and len(self.members) > 1:
            out["namespaces"] = list(self.members)
        if op == "search.query" and self.live is not None:
            out["live"] = self.live
        return out

    def _hidden(self, op: str) -> set[str]:
        """What a call of `op` may name that the model is not offered: the scope, the
        consumer, and the arguments the connection drops or forces. A call may name one:
        `org` and `namespace` are checked, a forced input is overwritten, `run_id` is
        dropped, and a live request's `deadline_ms` is the host's (`prepare`)."""
        hidden = {"org", "namespace", "consumer", *ASSISTANT_DROPPED_ARGS, *self.forced(op)}
        if op == LIVE_OP:
            hidden.add(_LIVE_DEADLINE)
        return hidden

    def _offered(self, op: Operation, schema: dict[str, Any]) -> dict[str, Any]:
        """The properties of `op`'s input `schema` the model is offered: the task's useful
        inputs (`inputs`), without provider overrides, secondary synthesis knobs or a
        shared input the MCP listing hides (`MCP_HIDDEN`), which a call may still name; an
        op's own `ASSISTANT_OP_INPUTS` row is offered whole, without the listing's mark.
        Over a set, a member read is offered the set's namespaces. Validation still uses
        the registry model."""
        listed = op.name in ASSISTANT_OP_INPUTS
        inputs, hidden = self.inputs(op), self._hidden(op.name)
        offered = capped_list_properties(
            op.name,
            {
                k: {f: x for f, x in v.items() if f != "x-mcp-hidden"}
                for k, v in schema.get("properties", {}).items()
                if k not in hidden and k in inputs and (listed or not v.get("x-mcp-hidden"))
            },
        )
        if len(allowed := self.allowed(op.name)) > 1:
            # In set order, so the same set offers the same bytes.
            offered["namespace"] = {
                "type": "string",
                "enum": list(allowed),
                "default": self.namespace,
                "description": (
                    "The namespace of this answer's set to read; the home namespace when omitted."
                ),
            }
        return offered

    def descriptors(self, names: AbstractSet[str]) -> list[dict[str, Any]]:
        """The offered tools among `names`, in registry order, so the same names give the
        same descriptors, byte for byte; `live.query`'s says how to call and cite a
        composite read when the answer offers one (`live_composites`)."""
        tools: list[dict[str, Any]] = []
        for name, op in self.operations.items():
            if op.name not in names:
                continue
            schema = op.input_model.model_json_schema()
            schema["properties"] = self._offered(op, schema)
            # A member read that names no `namespace` reads home (`prepare`), so the
            # model may leave it out.
            schema["required"] = [
                k
                for k in schema.get("required", [])
                if k in schema["properties"] and k != "namespace"
            ]
            schema = nested_unmarked(schema)
            if op.name == LIVE_OP:
                schema["$defs"] = _offered_calls(schema["$defs"], sql=self.live_sql)
                described = (
                    context.LIVE_SQL_DESCRIPTION if self.live_sql else context.LIVE_DESCRIPTION
                )
                if self.live_composites:
                    described += f" {context.COMPOSITE_DESCRIPTION}"
            else:
                described = context.description(op.name, over_a_set=len(self.members) > 1)
            tools.append(
                {
                    "type": "function",
                    "function": {"name": name, "description": described, "parameters": schema},
                }
            )
        return tools

    def code_scope(self) -> tuple[str, str]:
        """The (org, namespace) a code read finds its text in: the default code namespace
        a call naming none reads, in the answer's org (`prepare` sends no namespace);
        `endpoint_posture.UNNAMED` where that default is refused or not read yet."""
        from server.code.domain.index.repos import RegistryUnread, default_code_namespace
        from server.core.errors import ValidationError
        from server.llm.endpoint_posture import UNNAMED

        try:
            return self.org, default_code_namespace(self.org) or UNNAMED
        except (RegistryUnread, ValidationError):
            return self.org, UNNAMED

    def prepare(
        self, call_id: str, name: str, raw: dict[str, Any], *, origin: str, wrapped: bool
    ) -> Prepared | CallRecord:
        """The call checked, in this order, without awaiting. A call outside the answer's
        plan ends it: an unknown tool, a change of the answer's scope, an input outside the
        tool's schema and a list over its cap. Once the answer is `wrapped` up any other
        call is refused, uncounted; a repeat of a call already sent is answered with that
        call's id (`_repeat_of`), uncounted; past the tool budget the answer ends; a live
        request is then checked before it is sent (`_live_refusal`). A call that passes
        holds its repeat key and is counted, a live request once per call. Returns the call
        to send, or the record of one that is not sent. A host declaration is checked as
        `_declaration` says."""
        if name in (CHART_TOOL, CLARIFY_TOOL):
            return self._declaration(CallRecord(call_id, name, raw, origin, "ok"))
        op = self.operations.get(name)
        if op is None:
            raise AssistantUpstreamError(
                "this answer cannot call that tool", reason="tool_outside_plan"
            )
        code = op.name.startswith("code.")
        # A call a reply's `cut.next` named (`_next_calls`) is sent with every argument it
        # carries, which the server built from a call this answer made (what the input's
        # validators set included), and a code read without what the host and the
        # connection set on the call it continues, which they set again. Any other call is
        # checked as sent: an argument outside the tool's schema is refused, and another
        # namespace changes the scope.
        handed = _signature(name, raw) in self.handed
        reset = _CODE_SET if code and handed else frozenset()
        dropped = ASSISTANT_DROPPED_ARGS | reset
        if "org" in raw and raw["org"] != self.org:
            raise AssistantUpstreamError(
                "a tool cannot change this answer's scope", reason="tool_outside_plan"
            )
        namespace = raw.get("namespace", self.namespace)
        if "namespace" not in reset and namespace not in (allowed := self.allowed(op.name)):
            # Names only what the tool may read, never the namespace the model sent.
            raise AssistantUpstreamError(
                "a tool named a namespace outside this answer's set; it may read "
                + ", ".join(allowed),
                reason="namespace_not_in_set",
            )
        live = op.name == LIVE_OP
        continued = (
            _CONTINUED | (_LIVE_PAGE if live else set())
        ) & op.input_model.model_fields.keys()
        # An input the schema does not offer is outside the plan: copied text can name one
        # as readily as a tool.
        if not handed and set(raw) - self.inputs(op) - continued - self._hidden(op.name):
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="tool_outside_plan"
            )
        raw = _live_inputs(raw, self.inputs(op)) if live else raw
        args = {k: v for k, v in raw.items() if k not in dropped}
        if _connection_namespace(op.name):
            args.pop("namespace", None)
        if code:
            # Code estimates four characters per token. Leave half the result for metadata.
            args["token_budget"] = settings.assistant_max_tool_result_chars // 8
        # A list the call left out is sent as an empty one, so the receipt records it. More
        # values than the schema offers are outside the plan too.
        if cap_assistant_lists(op.name, args) is not None:
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="tool_outside_plan"
            )
        record = CallRecord(call_id, op.name, raw, origin, "ok")
        if wrapped:
            return _refused(record, "wrapped_up", Recoverable(WRAPPED_UP_CODE, WRAPPED_UP_TEXT))
        # A long answer comes back cut within the result bound, with the call that reads
        # on. The bound replaces any `reply_chars` the call names, a `cut.next`'s
        # included, so the model never raises it.
        args.pop("reply_chars", None)
        if op.read_only and "reply_chars" in op.input_model.model_fields:
            args["reply_chars"] = settings.assistant_max_tool_result_chars - RESULT_HEADROOM_CHARS
        args.update(self.forced(op.name))
        args.update(
            {
                k: v
                for k, v in (("org", self.org), ("namespace", namespace))
                if k in op.input_model.model_fields
                and (k != "namespace" or not _connection_namespace(op.name))
            }
        )
        record.arguments = args
        width_key = widen_key(op.name, args, _default_width(op))
        # A search sends one request whether it names its op's default width or none.
        key = repeat_key(op.name, {**args, WIDEN_FIELD: width_key[1]} if width_key else args)
        if (first := self.seen.get(key) or self.seen.get(sent_key(op.name, args))) is not None:
            record.outcome, record.result = "repeat", self._repeat_of(first.call_id)
            return record
        # A repeat costs nothing, so the budget is checked only for a call that is sent.
        if self.calls_used >= settings.assistant_max_tool_calls:
            raise AssistantUpstreamError(
                "the answer exceeded its tool budget", reason="tool_budget"
            )
        timing: dict[str, int] = {}
        counted = 1
        if live:
            checked = self._live_checked(record, args, key)
            if isinstance(checked, CallRecord):
                return checked
            counted, timing = checked
        handle = _live_handle(args) if live else page_handle(args)
        search = self.pages.get(handle, key) if handle else key
        self.seen[key] = Sent(call_id, search)
        self.calls_used += counted
        return Prepared(record, name, key, search, timing=timing)

    def _declaration(self, record: CallRecord) -> Prepared | CallRecord:
        """A host declaration (`charts.CHART_TOOL`, or a `clarify.CLARIFY_TOOL` call the
        answer refused) checked: it calls no op and spends nothing, so no scope, schema or
        wrap-up check applies, and past the tool budget it is refused unrun and uncounted
        (`_NO_CALLS_LEFT`), never ending the answer. As an op call, a repeat of an identical
        one is answered with that call's id, uncounted; any other is counted. The host runs
        it, never `dispatch`, and holds the key of a chart it refused only until the answer
        holds a new query result (`hold_refusal`)."""
        key = repeat_key(record.op, record.arguments)
        if (first := self.seen.get(key)) is not None:
            record.outcome, record.result = "repeat", self._repeat_of(first.call_id)
            return record
        if self.calls_used >= settings.assistant_max_tool_calls:
            metrics.record_assistant_recoverable(_NO_CALLS_LEFT.code)
            return _refused(record, "recoverable", _NO_CALLS_LEFT)
        self.seen[key] = Sent(record.call_id, key)
        self.calls_used += 1
        return Prepared(record, record.op, key, key)

    def hold_refusal(self, p: Prepared) -> None:
        """Hold a refused declaration's repeat key until `recheck`: until then the same
        declaration sent again repeats its refusal, uncounted, as nothing it is checked
        against has changed."""
        self.refusals.append(p.key)

    def recheck(self) -> None:
        """Free the repeat keys of the declarations refused so far, so each one sent again
        is checked again and counted: the answer holds a new query result, which may be
        what it names or change the rows it names."""
        for key in self.refusals:
            self.seen.pop(key, None)
        self.refusals.clear()

    def _live_checked(
        self, record: CallRecord, args: dict[str, Any], key: str
    ) -> tuple[int, dict[str, int]] | CallRecord:
        """A live request checked before it is sent (`_live_refusal`): the tool calls it
        counts and what the host adds as it sends it, or the record of its refusal. Refused
        unsent, it counts as one call, held by what it sent, as a refusal of the op is, so
        only an identical resend repeats it; `loom.assistant.recoverable` counts it once the
        answer keeps its record (`agent._send_checked`)."""
        # Read once: the refusal and the deadline sent judge the same time left.
        left_ms = self._live_time_ms()
        if refusal := self._live_refusal(args, left_ms):
            self.seen[sent_key(record.op, args)] = Sent(record.call_id, key)
            self.calls_used += 1
            return _refused(record, "recoverable", refusal)
        # A page read of a stored result runs nothing upstream and takes no deadline.
        timing = {} if "handle" in args else {_LIVE_DEADLINE: _live_deadline_ms(left_ms)}
        return _counted(args), timing

    def _live_time_ms(self) -> int | None:
        """The time a live request may use: what is left before the answer's wrap-up
        threshold, `assistant_wrap_up_share` of its time budget (`agent._projection`),
        past which it is asked to answer from what it holds; None for an answer with no
        end."""
        if math.isinf(self.ends):
            return None
        now = asyncio.get_running_loop().time()
        spent = budgets.time_spent(self.ends, now, settings.assistant_answer_ttl_s)
        return int(spent.left(settings.assistant_wrap_up_share) * 1000)

    def _live_refusal(self, args: Mapping[str, Any], left_ms: int | None) -> Recoverable | None:
        """Why a `live.query` request is refused before it is sent, as the model reads it,
        or None to send it; `left_ms` is the time it may use. A call runs an approved
        operation (`op`), or ad hoc SQL on a live source (`source` and `sql`) where a live
        source of the answer's set runs it (`live_sql`), which the live plane runs only
        where the source admits it; one with an ad hoc key the answer does not run is
        refused, and so is one that names neither an operation nor a source. Two checks
        end the answer instead: a call with a key no live call takes (`tool_outside_plan`),
        and a call of a namespace outside the answer's set (`namespace_not_in_set`). A read
        of a stored result's page holds no calls, and counts as one."""
        entries = live_cites.calls(args)
        not_run, refusal = (
            (_PROMQL_KEYS, _PROMQL_NOT_RUN) if self.live_sql else (_AD_HOC_KEYS, _NAMED_ONLY)
        )
        if any(not_run & c.keys() for c in entries):
            return refusal
        if any(set(c) - _CALL_KEYS for c in entries):
            raise AssistantUpstreamError(
                "a tool requested an input outside its bounded schema", reason="tool_outside_plan"
            )
        if not all(map(_names_a_target, entries)):
            source = ", or a source with its sql" if self.live_sql else ""
            return Recoverable("OP_OR_SOURCE", f"each live call names an op{source}")
        # An address that does not parse is sent on: the live plane answers it not_found,
        # with the operations it may have meant.
        named = {namespace for c in entries for namespace in _namespaces(c)}
        if not named.issubset(self.members):
            # Names only what the answer may read, never the namespace the model sent.
            raise AssistantUpstreamError(
                "a tool named a namespace outside this answer's set; it may read "
                + ", ".join(self.members),
                reason="namespace_not_in_set",
            )
        if not _runs_or_pages(args):
            # The live handler would refuse it for inputs the host set.
            return Recoverable(
                "CALLS_OR_PAGE", "send calls, or a cut result's next arguments as they came"
            )
        left, counted = settings.assistant_max_tool_calls - self.calls_used, _counted(args)
        if counted > left:
            # Counted after the refusal's own call.
            rest = left - 1
            return Recoverable(
                "TOOL_BUDGET", f"the answer has {rest} tool call{'' if rest == 1 else 's'} left"
            )
        if counted > (most := settings.live_query_max_calls):
            return Recoverable("TOO_MANY_CALLS", f"a live request holds at most {most} calls")
        if left_ms is not None and left_ms < LIVE_MIN_DEADLINE_MS:
            return Recoverable("NO_TIME_LEFT", "no time is left for a live operation")
        return None

    def _live_answered(
        self, result: dict[str, Any], args: Mapping[str, Any], search: str
    ) -> dict[str, Any]:
        """A live request's result as its receipt and the model read it: each call and
        composite part that answered takes its `cite` marker, after the result bounds,
        which hold the result as it came, so the receipt and the model read the same marked
        calls; a page read's calls take the marker of the call or part whose stored rows
        they read, and a call of an offered operation its title. Each handle a call or part
        names is kept with the request that stored it, `search`, which its expiry frees to
        run again (`dispatch`), and each call's own `cut.next`, a page read or a capped
        reduction's wider plan, is sent with every argument it carries, as a reply's is
        (`handed`)."""
        paged = self.handle_cites.get(_live_handle(args), "")
        result = live_cites.annotate(result, self.live_titles, paged=paged)
        for call in live_cites.citable_calls(result):
            self.handed.update(_next_calls(call))
            if named := live_cites.handle_id(call):
                self.pages.setdefault(named, search)
                if cite := call.get("cite"):
                    self.handle_cites.setdefault(named, cite)
        return result

    def _repeat_of(self, call_id: str) -> dict[str, Any]:
        """What a repeat of call `call_id` answers: its id, and with `repeat_results` the
        result that call gave once it is kept (a call of the same turn is not yet, and its
        result is sent in the same turn as the repeat)."""
        if self.repeat_results:
            for earlier in self.calls:
                if earlier.call_id == call_id:
                    return {"repeat_of": call_id, "result": earlier.result}
        return {"repeat_of": call_id}

    async def dispatch(self, p: Prepared) -> CallRecord:
        """Send a prepared call and fill its record: a receipt of what it answered, or a
        recoverable refusal, either of which ends its send (`Prepared.ended`). A whole live
        request refused for load is recoverable too (`recoverable.load_refusal`): its
        record holds the `live` leg it marks, and the same request may be sent again. Any
        other refusal ends the answer (`_ending`)."""
        record, started = p.record, time.monotonic()
        live = record.op == LIVE_OP

        # The tool's cost and its waits on model providers are the answer's too.
        async def requested() -> tuple[LabelledReply, CostWatch, endpoint_posture.Quotes, set[str]]:
            with (
                watch_costs() as watch,
                request_work.watch_provider_waits(),
                endpoint_posture.watch_quotes() as quoted,
                audience_label.watch_refined_labelled() as labelled,
            ):
                answered = await self._request(p.tool, {**record.arguments, **p.timing})
            return answered, watch, quoted, labelled

        (reply, ifc), watch, quoted, labelled = await _isolated(requested())
        if watch.unknown:
            raise AssistantUpstreamError(
                "an assistant tool used an unpriced model", reason="tool_failed"
            )
        record.duration_ms = int((time.monotonic() - started) * 1000)
        record.cost_usd = watch.cost_usd
        if isinstance(reply, Refusal):
            refusal = classify(reply.body, reply.text, op=record.op)
            if refusal is None:
                raise _ending(reply.body or {})
            metrics.record_assistant_recoverable(refusal.code)
            if refusal.leg is not None:
                # Refused for load: it may pass later, so it is no completed request.
                self.seen.pop(p.key, None)
            elif refusal.code == PAGE_EXPIRED_CODE or (live and handle_expired(reply.body)):
                # An expired page names its search to run again, whose pages may carry the
                # same handles while its hits have not changed (`search_pages.store_page`):
                # neither the search nor any of its pages is a completed request any more.
                # An expired live handle frees the request that stored it the same way.
                self.seen = {k: v for k, v in self.seen.items() if v.search != p.search}
            else:
                # The repeat key folds a value the op refuses, a blank `since` say, into
                # the key of the call without it: held by what it sent, the refused call
                # is repeated only by an identical resend, and its correction is sent.
                self.seen.pop(p.key, None)
                self.seen[sent_key(record.op, record.arguments)] = Sent(record.call_id, p.search)
            p.ended = True
            return _refused(record, "recoverable", refusal)
        withheld = await self._withheld(p.tool, reply, ifc, labelled)
        if withheld:
            # Nothing of it reaches the model: no content, quote, page or call to read on.
            result: dict[str, Any] = withheld_result(withheld)
            quoted = endpoint_posture.Quotes()
        else:
            result = self._live_answered(reply, record.arguments, p.search) if live else reply
            self.handed.update(_next_calls(result))
            if parked := _next_page(result):
                self.pages[parked] = p.search
        record.outcome, record.result = "ok", result
        record.receipt = Receipt(
            record.op,
            record.arguments,
            result,
            record.origin,
            record.duration_ms,
            record.cost_usd,
            quoted=frozenset(quoted.scopes),
            quoted_records=frozenset(quoted.records),
            withheld=withheld,
        )
        p.ended = True
        return record

    async def _withheld(
        self,
        tool: str,
        reply: dict[str, Any],
        ifc: dict[str, Any] | None,
        labelled: AbstractSet[str],
    ) -> int:
        """How many items of `tool`'s structured `reply`, labelled `ifc`, the answer's
        destination may not read (`sink.withheld_items`), `labelled` naming the namespaces
        whose `labelled` label its read refined for the destination; 0 for an answer to its
        asker alone, which checks nothing."""
        if not self.narrowed:
            return 0
        op = self.operations[tool]
        found = await sink.withheld_items(
            self.org,
            op.name,
            ifc,
            reply.get("audience"),
            self.destination,
            content_op=op.returns_content,
            labelled=labelled,
        )
        return found.withheld

    def commit(self, records: Sequence[CallRecord]) -> None:
        """Keep `records` and the receipts of those that answered, in call order, a wider
        search's result first cut to the hits no earlier call of its search returned, in
        an earlier turn or the same one (`_widened`)."""
        for record in records:
            self.calls.append(record)
            if record.receipt is not None:
                self._widened(record, record.receipt)
                self.receipts.append(record.receipt)

    def _widened(self, record: CallRecord, receipt: Receipt) -> None:
        """Leave out of a search's result the hits the earlier calls of its search returned
        when it is wider than all of them, with `widens`, the widest earlier call, and
        `already_returned`, how many it left out, then add its hits to its search's.
        Commits run in call order, so calls sent together widen as calls sent one by one. A
        result withheld for the answer's audience holds no hits and widens nothing: the
        model reads its count alone."""
        if receipt.withheld:
            return
        op = self.operations[self.name_of(record.op)]
        if (width_key := widen_key(op.name, record.arguments, _default_width(op))) is None:
            return
        base, width = width_key
        if (earlier := self.widths.get(base)) is not None and earlier.width < width:
            shown, removed = unseen(record.result, earlier.hits)
            record.result = {**shown, "widens": earlier.call_id, "already_returned": removed}
            receipt.result = record.result
        widest = earlier or Widest(0, "", frozenset())
        if width > widest.width:
            widest = widest._replace(width=width, call_id=record.call_id)
        self.widths[base] = widest._replace(hits=widest.hits | hit_ids(record.result))

    async def read_op(
        self, op: str, body: dict[str, Any], *, max_bytes: int
    ) -> tuple[dict[str, Any], int]:
        """`op`'s answer to `body` and its size in bytes, posted to `/v1/<op>` under the
        answer's token and run: a read the host makes for itself, which the model is never
        offered and which leaves no receipt. A refusal, an answer over `max_bytes` or one
        that is no object raises."""

        async def requested() -> httpx.Response:
            async with self._client() as client:
                return await client.post(f"/v1/{op}", json=body)

        response = await _isolated(requested())
        if response.status_code != 200:
            raise AssistantUpstreamError("an assistant read was refused", reason="tool_failed")
        if len(response.content) > max_bytes:
            raise AssistantUpstreamError(
                "an assistant read exceeded its response bound", reason="result_bound"
            )
        try:
            answer = response.json()
        except ValueError as e:
            raise AssistantUpstreamError(
                "an assistant read returned a malformed answer", reason="tool_failed"
            ) from e
        if not isinstance(answer, dict):
            raise AssistantUpstreamError(
                "an assistant read returned a malformed answer", reason="tool_failed"
            )
        return answer, len(response.content)

    def _client(self) -> httpx.AsyncClient:
        """A client of the server's own app, under the answer's token and run."""
        return new_client(
            transport=httpx.ASGITransport(app=_app, raise_app_exceptions=False),
            # A host the auth-off DNS-rebinding check accepts (`server.main.web_refusal`), and
            # loopback, which the egress check never refuses.
            base_url="http://localhost",
            headers={
                "Authorization": f"Bearer {self.token}",
                "X-Loom-Run-Id": self.run_id,
                "Accept": "application/json, text/event-stream",
            },
        )

    async def _request(self, name: str, arguments: dict[str, Any]) -> LabelledReply:
        """The tool's structured answer, or its refusal (`isError`), with the result's
        label (`_meta.ifc`), which is no model text and is kept apart from what the model
        reads. A failed request, a JSON-RPC error, a malformed envelope and an answer over
        either size bound end the answer: an oversized result never enters its context."""
        async with self._client() as client:
            response = await client.post(
                "/mcp?toolset=assistant",
                json={
                    "jsonrpc": "2.0",
                    "id": next(self._ids),
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
        if response.status_code != 200:
            raise AssistantUpstreamError("an assistant tool was refused", reason="tool_failed")
        if len(response.content) > settings.assistant_max_tool_result_chars * 4:
            raise AssistantUpstreamError(
                "a tool exceeded its response bound", reason="result_bound"
            )
        try:
            envelope = response.json()
            if (error := envelope.get("error")) is not None:
                # A whole live request refused for load is the model's to read.
                body = error.get("data") if isinstance(error, dict) else None
                if self.operations[name].name == LIVE_OP and load_refusal(body):
                    return Refusal(body, ""), None
                raise AssistantUpstreamError(
                    "an assistant tool failed or was refused", reason="tool_failed"
                )
            result = envelope["result"]
            if result.get("isError"):
                body = result.get("structuredContent")
                return Refusal(body if isinstance(body, dict) else None, _text_of(result)), None
            structured = result["structuredContent"]
            if not isinstance(structured, dict):
                raise ValueError("not an object")
            if (
                len(json.dumps(structured, ensure_ascii=False))
                > settings.assistant_max_tool_result_chars
            ):
                raise AssistantUpstreamError(
                    "a tool exceeded its response bound", reason="result_bound"
                )
            # The result's own label is no model text, and the bound above leaves it out.
            return structured, _result_label(result)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            raise AssistantUpstreamError(
                "an assistant tool returned a malformed result", reason="tool_failed"
            ) from e


async def _isolated[T](request: Coroutine[Any, Any, T]) -> T:
    """`request`'s result, awaited in a child task. An ASGI request binds fresh auth, work
    and cost context, and the task keeps its ContextVars from replacing the answer's after
    the request returns. However the wait ends, the task is joined, cancelled first if it
    is still running."""
    task = asyncio.create_task(request)
    try:
        return await task
    finally:

        async def joined() -> None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        await shielded.to_its_end(joined(), name="assistant.tool.close")


def _connection_namespace(op: str) -> bool:
    """Whether the connection, not the call, names `op`'s namespace. A code read reads
    MCP's configured plane target under the caller's grants: a memory namespace would
    point it at another, empty index. `loom_search` reads the answer token's one
    namespace (`namespace_from_connection`)."""
    return op.startswith("code.") or namespace_from_connection(op)


def _signature(op: str, arguments: dict[str, Any]) -> str:
    """The key a call is compared by to those a reply's `cut.next` named."""
    return json.dumps([op, arguments], sort_keys=True, separators=(",", ":"))


def _cut_next(result: dict[str, Any]) -> dict[str, Any]:
    """`result`'s `cut.next`, {} for none."""
    cut = result.get("cut")
    then = cut.get("next") if isinstance(cut, dict) else None
    return then if isinstance(then, dict) else {}


def _next_calls(result: dict[str, Any]) -> Iterator[str]:
    """The signature of each call `result` names to read on: its `cut.next`, and a links
    read's `cut.next` of its graph and of each node of it, which may ask for the graph
    alone (`fields`)."""
    graph = result.get("graph")
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    for part in (result, graph, *(nodes if isinstance(nodes, list) else ())):
        then = _cut_next(part) if isinstance(part, dict) else {}
        tool, arguments = then.get("tool"), then.get("arguments")
        if isinstance(tool, str) and isinstance(arguments, dict):
            yield _signature(tool, arguments)


def _default_width(op: Operation) -> Any:
    """The width (`repeat.WIDEN_FIELD`) a call of `op` naming none searches at, None for
    an op without one."""
    width = op.input_model.model_fields.get(WIDEN_FIELD)
    return None if width is None else width.default


def _next_page(result: dict[str, Any]) -> str:
    """The page handle `result`'s `cut.next` names, '' for none."""
    arguments = _cut_next(result).get("arguments")
    handle = arguments.get("page") if isinstance(arguments, dict) else None
    return handle if isinstance(handle, str) else ""


def _offered_calls(defs: dict[str, Any], *, sql: bool) -> dict[str, Any]:
    """`live.query`'s nested models with each call an approved operation's, its `op`
    required, or with `sql` an ad hoc SQL statement's too: no ad hoc key the host refuses
    (`_AD_HOC_KEYS`)."""
    call = defs[LiveCallIn.__name__]
    refused = _PROMQL_KEYS if sql else _AD_HOC_KEYS
    offered = {
        **call,
        "description": _SQL_CALL if sql else _NAMED_CALL,
        "properties": {k: v for k, v in call["properties"].items() if k not in refused},
    }
    if not sql:
        offered["required"] = ["op"]
    return {**defs, LiveCallIn.__name__: offered}


def _result_label(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """A tool result's label, its `_meta.ifc`; None for a result that serves no labelled
    item, as any result of an op that labels none (`result_labels.op_meta`)."""
    meta = result.get("_meta")
    ifc = meta.get("ifc") if isinstance(meta, dict) else None
    return ifc if isinstance(ifc, dict) else None


def _text_of(result: Mapping[str, Any]) -> str:
    """The text blocks of a tool result, joined."""
    return " ".join(
        str(c.get("text") or "") for c in result.get("content") or [] if isinstance(c, dict)
    )


def _live_inputs(raw: Mapping[str, Any], offered: AbstractSet[str]) -> dict[str, Any]:
    """`raw` without `deadline_ms`, which the host sets, and without any offered input or
    page input sent as null: a model filling in defaults may send one, and a null `handle`
    is no page read."""
    return {
        k: v
        for k, v in raw.items()
        if k != _LIVE_DEADLINE and (v is not None or k not in offered | _LIVE_PAGE)
    }


def _names_a_target(call: Mapping[str, Any]) -> bool:
    """Whether a live call names an operation or a live source as text. A call that names
    both, or a source without a statement, is sent on: the live plane refuses its shape
    as an input the model can correct."""
    return isinstance(call.get("op"), str) or isinstance(call.get("source"), str)


def _namespaces(call: Mapping[str, Any]) -> set[str]:
    """The namespaces a live call names: its operation's and its live source's, those
    that parse."""
    op, source = call.get("op"), call.get("source")
    found = set()
    if isinstance(op, str) and (address := parse_address(op)):
        found.add(address[0])
    if isinstance(source, str) and (parsed := parse_source(source)):
        found.add(parsed[0])
    return found


def _runs_or_pages(args: Mapping[str, Any]) -> bool:
    """Whether a `live.query` request runs calls or reads a page of a stored result, and
    not both: calls with no page input, or a `handle` with no calls."""
    paged = _LIVE_PAGE & args.keys()
    if "calls" in args:
        return bool(args["calls"]) and not paged
    return "handle" in paged


def _counted(args: Mapping[str, Any]) -> int:
    """The tool calls a `live.query` request counts: one per call, and one for a request
    without a list of calls."""
    calls = args.get("calls")
    return max(1, len(calls)) if isinstance(calls, list) else 1


def _live_handle(args: Mapping[str, Any]) -> str:
    """The handle a `live.query` page read names, '' for none."""
    handle = args.get("handle")
    return handle if isinstance(handle, str) else ""


def _live_deadline_ms(left_ms: int | None) -> int:
    """The longest a live request may wait: `live_query_deadline_s`, and never past the
    answer's wrap-up threshold, `left_ms` away (None for no end)."""
    most = max(1, int(settings.live_query_deadline_s * 1000))
    return most if left_ms is None else min(most, left_ms)


def _refused(record: CallRecord, outcome: CallOutcome, refusal: Recoverable) -> CallRecord:
    record.outcome, record.result, record.code = outcome, refusal.result(), refusal.code
    record.leg = refusal.leg
    return record


def _ending(body: Mapping[str, Any]) -> LoomServerError:
    """The error a refusal the model cannot correct ends the answer with. Fixed text only:
    a body's message never reaches the caller."""
    code, status = body.get("code"), body.get("status")
    if code == "RATE_LIMITED" or status == 429:
        wait = body.get("retry_after_s")
        return RateLimitedError(
            "a tool call was rate limited",
            retry_after_s=wait if type(wait) is int and wait > 0 else 1,
        )
    if code == "MODEL_CALLS_DISABLED":
        return ModelCallsDisabled("model calls are switched off for this answer's org")
    category = body.get("category")
    if category is None and isinstance(code, str):
        category, _ = error_class(code, status if isinstance(status, int) else 0)
    if category == "auth":
        return AuthInsufficientError(
            "a tool call was refused for this answer's access", reason="subject_refused"
        )
    return AssistantUpstreamError("an assistant tool failed or was refused", reason="tool_failed")
