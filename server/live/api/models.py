"""`live.query`: a batch of calls to the approved operations of a namespace's live
sources, each named `<namespace>/<live source>/<operation>` as a catalogue hit shows it,
run in parallel and answered in request order, each with its own status."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    model_serializer,
    model_validator,
)

from server.core.content_tag import CONTENT
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import (
    Applied,
    AudienceEcho,
    AudienceInput,
    Coverage,
    Cut,
    Envelope,
)
from server.live.domain.formats import Format
from server.live.domain.model import LegResult
from server.live.domain.proven import ProvenParam
from server.live.domain.reduce import REDUCE_GROUPS_MAX
from server.operations.arguments import PerItemInput
from server.operations.base import MCP_HIDDEN
from server.operations.reply_shape import ReplyChars

# A parameter's value as JSON carries it: strict, so the text "10" never reaches an int
# parameter as 10, and is refused naming the parameter.
_ParamValue = StrictStr | StrictInt | StrictFloat | StrictBool | None
_ParamName = Annotated[str, Field(max_length=64)]

# not a setting: the most calls the wire takes, the maximum of `live_query_max_calls`
CALLS_WIRE_MAX = 256
# not a setting: the longest ad hoc statement or query the wire takes
ADHOC_WIRE_MAX = 65_536
# The refusal of a call that names neither an operation nor a live source with a
# statement or a query, or more than one.
CALL_SHAPE = "Send op, or source with sql or promql."
# not a setting: the longest deadline the wire takes, the maximum of
# `live_query_deadline_max_s`
DEADLINE_MS_WIRE_MAX = 600_000
# not a setting: the longest handle life the wire takes, the maximum of `live_handle_ttl_s`
HANDLE_TTL_S_WIRE_MAX = 86_400
# not a setting: the rows one page read answers at most, the wire's bound
PAGE_LIMIT_MAX: Final = 10_000
# not a setting: the rows a page read answers when it sends no limit, the wire's default
PAGE_LIMIT_DEFAULT: Final = 1_000
# not a setting: the furthest row a page read may start at, JSON's exact-integer range;
# the end of its window still binds as a UInt64
OFFSET_WIRE_MAX: Final = 2**53 - 1
# A handle id: `lh_`, its expiry in base 36 and 32 random hex.
HANDLE_ID_PATTERN: Final = r"^lh_([0-9a-z]{1,10})_[0-9a-f]{32}$"
_HandleId = Annotated[str, StringConstraints(pattern=HANDLE_ID_PATTERN)]
# The fields only a read of a handle takes, those only a run of calls takes, and those a
# reduction of a handle leaves out: it reads every row.
PAGE_FIELDS: Final = ("offset", "limit", "format", "reduce")
_CALL_FIELDS: Final = ("handle_ttl_s", "deadline_ms", "max_age_s")
_WINDOW_FIELDS: Final = ("offset", "limit")
# not a setting: the groups a reduction answers when its plan sends no limit
REDUCE_LIMIT_DEFAULT: Final = 1_000
# not a setting: the group columns and the aggregates one plan names at most, a wire bound
_REDUCE_COLUMNS_MAX: Final = 16
# not a setting: the order items one plan names at most, a wire bound
_REDUCE_ORDER_MAX: Final = 4
_ColumnName = Annotated[str, Field(min_length=1, max_length=256)]

CallStatus = Literal[
    "ok", "partial", "cut_off", "rate_limited", "refused", "unavailable", "not_found", "skipped"
]


class ReduceAggregate(ClosedModel):
    """One aggregate of a reduction, named in its result `count` for count() and
    `<fn>_<column>` otherwise."""

    # count, sum, min, max, avg or uniq (distinct values): sum and avg read numbers, min
    # and max numbers or text, count and uniq any column.
    fn: Literal["count", "sum", "min", "max", "avg", "uniq"]
    # The column it reads; count without one counts rows, with one its non-null values.
    column: _ColumnName | None = None


class ReduceOrder(ClosedModel):
    """One sort key of a reduction's groups."""

    # A group_by column or an aggregate's output name.
    column: _ColumnName
    # Largest first.
    desc: bool = False


class ReducePlan(ClosedModel):
    """Group and aggregate every row of a result in Loom's store, without reading its
    rows into the reply or the upstream again."""

    # The columns whose values make a group; none: one row over every row.
    group_by: list[_ColumnName] = Field(
        default_factory=list, max_length=_REDUCE_COLUMNS_MAX, fail_fast=True
    )
    # What each group answers.
    aggregates: list[ReduceAggregate] = Field(
        default_factory=list, max_length=_REDUCE_COLUMNS_MAX, fail_fast=True
    )
    # How the groups are sorted, before every group column ascending.
    order: list[ReduceOrder] = Field(
        default_factory=list, max_length=_REDUCE_ORDER_MAX, fail_fast=True
    )
    # The most groups answered, 1000 when unset; more answer truncated, with a cut.
    limit: int = Field(default=REDUCE_LIMIT_DEFAULT, ge=1, le=REDUCE_GROUPS_MAX)


class LiveCallIn(ClosedModel):
    """One call: an approved operation, or ad hoc SQL or PromQL on a live source.

    Ad hoc text runs only on a live source whose admin turned it on."""

    # A label echoed on the call's answer; c<position> when unset.
    id: Annotated[str, Field(max_length=64)] | None = None
    # The operation as a catalogue hit shows it: <namespace>/<live source>/<operation>.
    op: Annotated[str, Field(min_length=5, max_length=256)] | None = None
    # The live source an ad hoc statement runs on: <namespace>/<live source>.
    source: Annotated[str, Field(min_length=3, max_length=256)] | None = None
    # One read-only statement (SELECT, WITH, DESCRIBE, SHOW or EXPLAIN ESTIMATE) over the
    # source's tables, with its values written in, sent with `source` instead of `op`.
    sql: Annotated[str, Field(min_length=1, max_length=ADHOC_WIRE_MAX)] | None = None
    # One PromQL query on a PromQL live source, sent with `source` instead of `op`; the
    # source's enforced label matchers are added to every selector. A range query takes
    # params start, end and step, an instant one time or nothing.
    promql: Annotated[str, Field(min_length=1, max_length=ADHOC_WIRE_MAX)] | None = None
    # The operation's typed parameters, checked against its declaration: a JSON number for
    # an int, a time as now, now-1h or ISO 8601 with Z or an offset.
    params: dict[
        _ParamName,
        _ParamValue | Annotated[list[_ParamValue], Field(max_length=1000, fail_fast=True)],
    ] = Field(default_factory=dict, max_length=64, fail_fast=True)
    # The columns to return, in this order; every declared column when unset.
    fields: list[Annotated[str, Field(max_length=256)]] | None = Field(
        default=None, max_length=256, fail_fast=True
    )
    # Answer only what the call would read, its estimate, and read no data; default false.
    estimate_only: bool = False
    # The most rows to return; Loom reads one more to tell whether more exist. Every row
    # up to live_result_max_bytes when unset.
    max_rows: int | None = Field(default=None, ge=1)
    # How the rows are written: objects (the default, one object per row), table (one
    # array per row, the columns every row shares in constants) or csv (one text).
    format: Format = "objects"
    # Answer groups over the whole result, stored as the call's handle and reduced in
    # Loom's store, instead of its rows; not with max_rows, fields or estimate_only.
    reduce: ReducePlan | None = None

    @property
    def address(self) -> str:
        """What the call names: its operation, or an ad hoc call's live source."""
        return self.op or self.source or ""

    @model_validator(mode="after")
    def _one_target(self) -> LiveCallIn:
        sent = (
            self.op is not None,
            self.source is not None,
            self.sql is not None,
            self.promql is not None,
        )
        allowed = (
            (True, False, False, False),
            (False, True, True, False),
            (False, True, False, True),
        )
        if sent not in allowed:
            raise ValueError(CALL_SHAPE)
        return self


class LiveQueryInput(ReplyChars, PerItemInput, AudienceInput):
    org: str
    # The calls, run in parallel; at most live_query_max_calls. Not with handle.
    calls: list[LiveCallIn] | None = Field(
        default=None, min_length=1, max_length=CALLS_WIRE_MAX, fail_fast=True
    )
    # Read a page of an earlier call's stored result, as its cut's next names it, instead
    # of running calls.
    handle: _HandleId | None = None
    # The page's first row in the stored result, 0 when unset; with handle only.
    offset: int = Field(default=0, ge=0, le=OFFSET_WIRE_MAX)
    # The page's rows at most, 1000 when unset; with handle only.
    limit: int = Field(default=PAGE_LIMIT_DEFAULT, ge=1, le=PAGE_LIMIT_MAX)
    # How the page's rows are written, as a call's format; with handle only.
    format: Format = "objects"
    # Answer groups over every row of handle, reduced in Loom's store, instead of a page;
    # with handle only, and not with offset or limit.
    reduce: ReducePlan | None = None
    # Seconds a result this request stores stays readable, with calls only;
    # live_handle_ttl_s when unset, and never longer.
    handle_ttl_s: int | None = Field(
        default=None, ge=60, le=HANDLE_TTL_S_WIRE_MAX, json_schema_extra=MCP_HIDDEN
    )
    # Most milliseconds the request waits for its calls, with calls only;
    # live_query_deadline_s when unset, and at most live_query_deadline_max_s.
    deadline_ms: int | None = Field(
        default=None, ge=1, le=DEADLINE_MS_WIRE_MAX, json_schema_extra=MCP_HIDDEN
    )
    # The oldest cached result, in seconds, a call may be answered from, with calls only;
    # 0 reads the upstream. Unset: the operation's own cache time.
    max_age_s: float | None = Field(default=None, ge=0, json_schema_extra=MCP_HIDDEN)

    @model_validator(mode="after")
    def _calls_or_handle(self) -> Self:
        if (self.calls is None) == (self.handle is None):
            raise ValueError("send exactly one of calls and handle")
        sent = self.model_fields_set
        wrong = _CALL_FIELDS if self.handle is not None else PAGE_FIELDS
        if extra := [f for f in wrong if f in sent]:
            kind = "calls" if self.handle is not None else "handle"
            raise ValueError(f"{', '.join(extra)} goes only with {kind}")
        if self.reduce is not None and (extra := [f for f in _WINDOW_FIELDS if f in sent]):
            raise ValueError(f"reduce reads every row of the handle: drop {', '.join(extra)}")
        return self


class LiveCallSource(BaseModel):
    """The live source a call read."""

    namespace: str
    name: str
    engine: str
    credential_mode: str
    mode: Literal["live"] = "live"


class LiveCallStats(BaseModel):
    """What a call cost."""

    elapsed_ms: int
    # Statements or requests sent upstream; 0 for a cached answer.
    upstream_calls: int
    # Rows and bytes the upstream read, where it reports them; a ClickHouse source
    # reports neither.
    rows_read: int | None = None
    bytes_read: int | None = None
    # For a statement stopped at its deadline: whether the source confirmed it stopped.
    cancel_confirmed: bool | None = None


class LiveCallEstimate(BaseModel):
    """What a call would read, estimated by the source before it runs."""

    # Rows, marks and parts the statement would read; null unless every table it reads is
    # attested to have no row policy.
    rows: int | None = None
    marks: int | None = None
    parts: int | None = None
    # The most rows the call may read; a larger estimate refuses it.
    ceiling: int
    # False when the source gave no estimate: a table with no marks, or an operation kind
    # that has none.
    estimable: bool
    # The counts are withheld because a table read is not attested.
    counts_withheld: bool = False
    # A PromQL call's points per series, which `ceiling` then bounds; null for rows.
    points: int | None = None


class LiveHandleRef(BaseModel):
    """Where the rest of a cut result is stored, readable by the caller alone until
    `expires_at`: `cut.next` pages it."""

    id: str
    expires_at: datetime
    # Bytes of row JSON stored.
    bytes: int
    # Every row of the result, or, when the read stopped at a bound, at least this many.
    rows_total: int | None = None
    rows_total_at_least: int | None = None


class LiveReceipt(BaseModel):
    """What identifies a call's full result, however much of it the reply carries: a
    chart or a citation names `digest`."""

    # The sha256 of the operation address, the parameters' digest, the columns and every
    # row read, in order.
    digest: str
    # The operation address.
    op: str
    # The parameters as bound, relative times resolved.
    params: dict[str, Any]
    # The digest of `params`; an ad hoc call's, which binds none, is its `statement_digest`.
    params_digest: str
    # The rows the digest covers.
    rows: int


class ProvenQueryOut(BaseModel):
    """A statement that ran over the refused statement's tables, as a `sql_refused`
    rewrite's `proven_queries` lists it: its literals written `{pN:Type}`, the type of
    each and the value each held when it ran."""

    # The statement as it ran, each literal a typed parameter.
    statement: Annotated[str, CONTENT]
    params: list[ProvenParam]
    # The value each parameter held, by name.
    example: Annotated[dict[str, str | int | float], CONTENT]
    # The live source's tables it reads, as lower-case `db.table`.
    tables: Annotated[list[str], CONTENT]
    # When the live source read its rows.
    as_of: datetime | None = None
    # The key of its record, which memory.get reads in the source's namespace.
    memory_key: str


class CompositeRef(BaseModel):
    """The composite read a call ran: its name, the approved digest that served it, and
    what identifies its answer."""

    name: str
    digest: str
    # The sha256 of the composite, the digest, the bound parameters and each part's
    # receipt in order; null for a refused call.
    receipt: str | None = None


class CompositePart(BaseModel):
    """One part of a composite read's answer, in the declaration's order."""

    # The part's id in the declaration.
    id: str
    # search (search.query), fetch (knowledge.get), query (knowledge.query) or live
    # (live.query): the op it ran, in process under the caller's identity.
    kind: Literal["search", "fetch", "query", "live"]
    status: CallStatus
    # Why it did not answer ok, as a fixed lower-case reason; a part never carries a
    # message.
    reason: str | None = None
    # How to fix a refused part: the setting, its limit and what the part sent.
    rewrite: dict[str, Any] | None = None
    # What the part read: its op's own coverage, or one leg `part:<id>`.
    coverage: Coverage
    # The sha256 of its op, its id, its bound request and its whole result; null for a
    # part that answered nothing.
    receipt: str | None = None
    elapsed_ms: int = 0
    # A list a binding filled, cut to the most its op takes, by `<part>.<path>`.
    applied: list[Applied] = Field(default_factory=list)
    # Its op's answer in that op's own shape, less a coverage block that moved to
    # `coverage`; a live part's call answer less its id, status, reason and receipt. Null
    # for a part that answered nothing, or whose result the reply budget left out.
    result: Annotated[dict[str, Any] | None, CONTENT] = None
    # True: the reply budget left its result out; left out when false.
    truncated: bool = False

    @model_serializer(mode="wrap")
    def _drop_untruncated(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not data.get("truncated"):
            data.pop("truncated", None)
        return data


# A composite call's own fields, left out of every other call's answer.
_COMPOSITE_FIELDS: Final = ("composite", "params", "coverage", "parts")


class LiveCallResult(BaseModel):
    """One call's answer, in the request's order."""

    id: str
    # The address the call named, as it was sent: the operation's, or an ad hoc call's
    # live source.
    op: str
    # None when the address names nothing the caller can read.
    source: LiveCallSource | None = None
    status: CallStatus
    # Why the call did not answer ok: a fixed reason.
    reason: str | None = None
    # Seconds to wait before asking again (rate_limited, breaker_open).
    retry_after_s: float | None = None
    # The (name, type) of each column of the result, in order.
    columns: Annotated[list[tuple[str, str]] | None, CONTENT] = None
    # The rows the reply carries, in the call's format: one object per row (objects), one
    # array per row without the columns in constants (table), or one csv text.
    rows: list[Any] | str | None = None
    # A table's columns whose value every row shares, by name: put back at their places
    # in `columns`, they rebuild each row.
    constants: Annotated[dict[str, Any] | None, CONTENT] = None
    # Rows the reply carries.
    row_count: int = 0
    # Every row the operation answered, when the read ended.
    rows_total: int | None = None
    # Reading stopped at a bound before the last row: at least this many in all.
    rows_total_at_least: int | None = None
    # The reply carries fewer rows than the operation answered.
    truncated: bool = False
    # Where the rows were cut: `next` reads the rest from the handle.
    cut: Cut | None = None
    # The stored rest of a result cut to the reply budget, or the stored result a
    # reduction read.
    handle: LiveHandleRef | None = None
    # When the live source read the rows.
    as_of: datetime | None = None
    # Rows up to this time have all arrived at the source; later ones may still come.
    complete_through: datetime | None = None
    # The window ends after `complete_through`, so a later call may answer more rows.
    provisional: bool = False
    stats: LiveCallStats | None = None
    # What the call would read, estimated before it ran.
    estimate: LiveCallEstimate | None = None
    # A fixed hint for an answered call that read no rows over a time window.
    hint: str | None = None
    # The digest of the operation and its bound parameters.
    operation_digest: str | None = None
    # An ad hoc call's: the digest of its statement, whitespace collapsed.
    statement_digest: str | None = None
    # The call sent a statement the caller wrote instead of an operation.
    generated: bool = False
    # How to fix a refusal: fixed keys per reason, and a `text` sentence for a person. An
    # ad hoc refusal's `excerpt` holds the target's own table and column names and comments.
    rewrite: Annotated[dict[str, Any] | None, CONTENT] = None
    # What identifies the full result, in any format and however much of it is carried.
    receipt: LiveReceipt | None = None
    # A call of a composite read (<namespace>/composite/<name>): the composite and the
    # approved digest that ran; left out of any other call.
    composite: CompositeRef | None = None
    # A composite call's parameters as bound, defaults included.
    params: dict[str, Any] | None = None
    # A composite call's coverage: one leg `part:<id>` per part.
    coverage: Coverage | None = None
    # A composite call's parts, each its own answer, in the declaration's order.
    parts: list[CompositePart] | None = None

    @model_serializer(mode="wrap")
    def _drop_composite_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Any other call's answer is byte for byte the answer without them.
        data: dict[str, Any] = handler(self)
        for key in _COMPOSITE_FIELDS:
            if data.get(key, 0) is None:
                data.pop(key)
        return data


class LiveQueryOutput(Envelope, AudienceEcho):
    # The request's id, which every statement's query id and log comment carry.
    request_id: str
    # Each call's answer, in the request's order.
    calls: list[LiveCallResult]
    # The legs the request's calls ran, as the broker answered them: their read receipts.
    # Private, never on the wire.
    _live_legs: tuple[LegResult, ...] = PrivateAttr(default=())
