"""Per-request work bag: what one request cost in ClickHouse and Postgres, where its
wall went, and which legs it could not run.

`agent_events` says how long a request took and what its LLM calls cost. This bag adds what
the request read from ClickHouse, the statements it ran on pooled Postgres connections and
its wait for them, its waits on model providers and live upstreams, the stages measured by
code spans and `memory.ask`, and which legs were skipped because the service lacks a table
this build reads. Those facts otherwise sit in `system.query_log` on whichever replica ran
the statement and in log lines, one of them not readable by the loom login.

This module is the request-scoped place those facts accumulate. The transport binds a fresh
bag at op start (next to the cost accumulator and the degradation notes); the ClickHouse
client, the Postgres pool, code spans, the ask service, the provider clients, the live
broker and the schema guard write into it. `event_args` flattens it onto the ledger row.
It also carries one authorization outcome the row's `status_class` reads:
`answered_unverified`, set by `server.auth.fail_closed` when the request hid a row because
a read the check needed failed.
The bag also holds the wall of each traced span (`timed`, fed by `otel.traced` and the
fences' admission and release) and when the request's first durable write returned
(`note_accepted`), which `loom.write_trace` records. A step the request runs after its
answer charges its spans, statements and provider waits to a `StepWork` of its own
(`begin_step`); its statements also count in the bag, its waits do not.
While a history policy mode judges calls, the bag holds the call the transport's gate
judged, its arguments included, only until the call ends (`drop_policy_call`), and its
repr leaves that call out.
Beside the bag, a content read collects the namespaces its reply serves from (`Served`,
`collect_served`), which the transport records as the run's reads before the reply leaves.
Like the cost accumulator, nothing is recorded when no bag is bound (a publication lane, a
test) — a long-lived task never accumulates across requests. A worker pass binds a fresh bag
of its own (`server.workers.supervisor`). Accounting helpers are best effort. A new
marked-event claim refuses without a marked logical call and a live required request tail.
"""

from __future__ import annotations

import asyncio
import contextvars
import secrets
import time
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from server.core import label_scope, naming
from server.core.diagnostics import codes_only
from server.core.label_scope import ItemRef

if TYPE_CHECKING:
    from server.core.fresh import RecheckOutcome
    from server.core.read_envelope import Applied

_MAX_SKIPPED = 16
_MAX_VECTOR_FALLBACKS = 4  # not a setting: the reasons one ledger row names
_MAX_MARKED = 10  # not a setting: marked sections one ledger row names
_MAX_DOCUMENT_SECTIONS = 3  # not a setting: the covering rows one file read prints
_SECTION_URI_CHARS = 160  # not a setting: a longer source URI is cut, its section key kept
_MAX_TRAIL_KEYS = 8  # not a setting: an answer's trail has five figures
_TRAIL_VALUE_CHARS = 32  # not a setting: a trail figure is a count or a closed word
# How a call's idempotency key can answer it, each named on its ledger row
# (`note_idempotent_replay`, `out_idempotent_replay`).
IDEMPOTENT_ANSWERS = frozenset({"replayed", "committed", "refused"})


@dataclass
class RequestWork:
    began: float = field(default_factory=time.perf_counter)
    last_mark: float = field(default_factory=time.perf_counter)
    # Ask-side stage partition: wall charged to named stages
    # from one origin, the way `StageClock` does for memory.search.
    stage_ms: dict[str, float] = field(default_factory=dict)
    # Exclusive time per observed code span, those of in-process calls included: a code
    # lead leg's time is under its name and again under its op's own spans. Concurrent
    # spans can overlap.
    code_stage_ms: dict[str, float] = field(default_factory=dict)
    # The wall of each timed span (`timed`: the OTel spans, the write fences' admission and
    # release), summed over the spans of one name. Spans nest and run concurrently, so the
    # walls overlap. loom.write_trace reads them (`server.observability.write_trace`).
    span_ms: dict[str, float] = field(default_factory=dict)
    # The `perf_counter()` at which the request's first durable write returned
    # (`note_accepted`); None until one did.
    accepted_at: float | None = None
    # loom.write_trace's rows of the steps the request ran after its answer that ended
    # before its own ledger row was emitted; None once it was, whether or not that row
    # brought a trace row (`write_trace.record_answer`).
    trace_steps: list[dict[str, Any]] | None = field(default_factory=list, repr=False)
    # The org, namespace, operation and request id of the request's own loom.write_trace
    # row, once recorded: a step that ends later is filed with them.
    trace_scope: dict[str, str] | None = None
    # ClickHouse cost from the response summary header, summed per request.
    ch_statements: int = 0
    ch_read_rows: int = 0
    ch_read_bytes: int = 0
    ch_elapsed_ms: float = 0.0
    # Those of `ch_statements` sent by a step the request left running after its answer
    # (`StepWork`): loom.write_trace counts them on the step's row, not the request's.
    step_statements: int = 0
    # Statements refused OVERLOADED before they were sent (no pool or share slot, a
    # best-effort lane full, which the request may still answer 200) or by ClickHouse short
    # of memory. A lower bound: the stream and heartbeat gates are not counted.
    ch_refused: int = 0
    # The pool's share (`ch.bulk_share()`): the longest one statement waited for a share
    # slot, a refused wait included (a maximum: a sum over a fan-out says nothing of the
    # queue), and the most share slots the request held at once.
    ch_share_wait_ms: float = 0.0
    ch_share_in_use: int = 0
    ch_share_peak: int = 0
    # For `query_id = <request_id>:<n>:<nonce>`: the nonce keeps two requests
    # with one caller id from sending a query_id ClickHouse is still running.
    ch_seq: int = 0
    ch_nonce: str = field(default_factory=lambda: secrets.token_hex(4))
    # Statements on pooled Postgres connections, their time, and the time spent getting
    # a connection (docs/architecture/storage-authority.md#pooled-connections).
    pg_statements: int = 0
    pg_elapsed_ms: float = 0.0
    pg_wait_ms: float = 0.0
    # Identifier injection: rows the exact reads put in the
    # synthesis pool, facts and verbatim chunks.
    injected_facts: int = 0
    injected_chunks: int = 0
    # Schema guard: tables a pending migration creates that a
    # leg of this request tried to read; the leg continued without them.
    schema_skipped: list[str] = field(default_factory=list)
    # Why a vector leg read a namespace's scan in place of the graph its method names
    # (`note_vector_fallback`): `cold`, a graph not loaded on every replica or read too
    # slowly. Each reason once.
    vector_fallback: list[str] = field(default_factory=list)
    # Each hit a knowledge search render ranked, by its (namespace, source_uri,
    # chunk_idx): `namespace|source_uri#section_key` of the stored document and the
    # section whose open mark ranked it lower (the URI cut at _SECTION_URI_CHARS), None
    # when no mark did. A later render of a hit replaces an earlier one's.
    lowered_hits: dict[tuple[str, str, int], str | None] = field(default_factory=dict)
    # Those of them the reply served, at most _MAX_MARKED: the stale-hit joins read them
    # from the ledger.
    marked_sections: list[str] = field(default_factory=list)
    # The covering sections a memory.for_file answer's documents part printed, as
    # `namespace|source_uri#section_key` with the URI cut at _SECTION_URI_CHARS: the hook
    # metrics read them from the ledger.
    document_sections: list[str] = field(default_factory=list)
    # An assistant answer's quality trail (`server.assistant.domain.trail`): the `out_*`
    # figures its ledger row carries, noted once its checks ran; a later note replaces it.
    answer_trail: dict[str, str] = field(default_factory=dict)
    # The request answered as if refused because a read the check needed
    # failed (`row_in_scope`'s found=False; server.auth.fail_closed): its
    # row is the server's.
    answered_unverified: bool = False
    # The (org, namespace) the gate admitted this call against, defaults
    # resolved (a code op naming none runs in the code namespace): the ledger
    # row's tenant where the request named none. The namespace is "-" unless the
    # gate checked the caller's role on it.
    admitted: tuple[str, str] | None = None
    # The (org, namespace) a handler's check admitted the caller on as the namespace
    # of the row the call acts on (`note_row_namespace`); None again once the call
    # answers that the row is not there (`drop_row_namespace`).
    row_namespace: tuple[str, str] | None = None
    # The (org, namespace) the rows the call leaves are filed in, whatever namespace it
    # names (`file_in`); None for every call that names no private note.
    filed_in: tuple[str, str] | None = None
    # The checks that admitted the calling principal on a namespace while the call's
    # handler ran (`note_handler_check`): (org, namespace) to the name and rank of the
    # highest role admitted. None until a handler starts; `noting_handler_checks` only
    # while one runs.
    handler_checks: dict[tuple[str, str], tuple[str, int]] | None = None
    noting_handler_checks: bool = False
    # The call the transport's gate judged, with the labels its ledger row is filed under
    # (`keep_policy_call`), for the handler that finds the namespace of the row the call
    # acts on and asks the gate there. It holds the call's arguments: kept out of the
    # repr, and None again once the call ends (`drop_policy_call`).
    policy_call: object | None = field(default=None, repr=False)
    # The agent of the MCP connection the call came over, for a call that names no agent
    # or names the connection's (`note_connection_agent`): the agent its ledger row is
    # filed under, whatever the op. None over HTTP and for a call that names another.
    connection_agent: str | None = None
    # The arguments the transport clamped before validation, each as the `applied` entry
    # the reply names it with (`note_argument_clamp`).
    argument_clamps: list[Applied] = field(default_factory=list)
    # The agent the transports' gate counts this call under for a `breadth_within` leaf
    # keyed by agent (`note_exposed_agent`): the agent the call's exposure rows are filed
    # under, whatever agent its handler hands the read it makes. None where no gate
    # judged a call (a worker, a pipeline).
    exposed_agent: str | None = None
    # The namespaces the call's handler served from (`collect_served`), which its stored
    # answer keeps for a replay's record; None until a handler collects them.
    served: Served | None = None
    # The call was answered from a stored idempotent result: no handler ran, so the usage
    # meter does not bill it again (`server.observability.usage_meter`).
    replayed: bool = False
    # How the call's idempotency key answered it (`idempotency.note`): `replayed` (the
    # stored answer), `committed` (rebuilt from what an earlier send committed) or
    # `refused` (the store did not answer); "" for none.
    idempotent_replay: str = ""
    # The writer rule (`bot` or `person`) and kind of the write's computed label
    # (`note_writer`); "" for a call that computed none. A rollback check reads who
    # wrote under the bot rule from the ledger.
    writer_rule: str = ""
    writer_kind: str = ""
    # The outbound screen the request ran (`note_screen`): its verdict (`pass`, `redact`,
    # `block` or `unavailable`), its spans as `<kind>:<count>` comma-joined, and the
    # revision of the term list it ran under; '' when none ran. Never the text or a term.
    screen_verdict: str = ""
    screen_spans: str = ""
    screen_revision: str = ""
    # The reply budget the call ran under, in characters, None for none; and its cut as
    # `<reason>:<dropped>:<clipped>`, followed by `:<live>:<true|false>` when it left out
    # live hits (`reply_budget.ledger_cut`), "" when the reply was not cut (`note_reply`).
    reply_chars: int | None = None
    reply_cut: str = ""
    # The op whose reply carries less of its answer, and each list it carries less of, as
    # (first, end, held): the answer's items the reply carries any of and all it held
    # (`note_reply_carried`, `narrow_reply_carried`); empty when it carries all of it. The
    # ledger row counts them, and the read receipts follow the transport's cut as noted,
    # before the fit narrows it.
    reply_carried_op: str = ""
    reply_carried: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    # Milliseconds the gates waited on what the op's budget does not price (the comment
    # above `OP_BUDGETS_P99_MS` lists them). The budget the request is judged by gains them
    # (`budgets.judged_budget_ms`).
    gate_wait_ms: float = 0.0
    # Waits on model providers (embedders, LLMs, rerankers) and on live upstreams (a
    # leg's call and its wait for a slot, the renewals of its hits), which the request's
    # Loom time leaves out (`budgets.loom_ms`): `provider_calls` are the calls in flight
    # now, `provider_since` is when the first of them started, and `provider_wait_ms` is
    # the time at least one was in flight, so calls that overlap count once.
    provider_calls: int = 0
    provider_since: float = 0.0
    provider_wait_ms: float = 0.0
    # Mutable with the bag: a child leg marks its parent request even when it admits
    # nothing. Diagnostic suppression must not hide this authorization state.
    mirror_marked: bool = False
    mirror_event_registered: bool = False
    # The transport answered the call with an error in place of its result
    # (`withhold_answer`): a step run once the response ended reads its call's answer as
    # not delivered (`request_tail.after_response`).
    answer_withheld: bool = False
    # The request wrote, removed or acted on a labelled row (`note_labelled_row`): its
    # ledger row keeps no payload.
    labelled_noted: bool = False
    # The call resends one whose stored answer touched a labelled row
    # (`note_labelled_repeat`): its ledger row keeps no argument whatever it touched.
    labelled_repeat: bool = False
    # The call may repeat one that touched a labelled row and nothing told whether it did
    # (`note_repeat_unknown`, `note_key_read`). Its ledger row keeps no argument unless
    # the org it is filed under holds no labelled row (`labels_possible`).
    repeat_unknown: bool = False
    # Whether `labels_org` may hold a labelled row (`note_org_labels`); None until read,
    # which counts as a yes, as it does for a row filed under another org.
    labels_possible: bool | None = None
    labels_org: str = ""
    # The counts made once a request (`count_once`): a search's scoped and wider passes
    # reach the same count, which the first of them makes.
    counted: set[str] = field(default_factory=set)
    # The permission rechecks' outcomes (`recheck_outcomes`), by (reader, bot, namespace,
    # source_uri). Authorization state: out of the repr, and no ledger projection reads it.
    rechecks: dict[tuple[str, str, str, str], RecheckOutcome] = field(
        default_factory=dict, repr=False
    )
    # What the caller reads of an org's code (`code.app.source.readable_code`), None where it
    # is not known, so that the call and its refusal look it up once.
    readable_code: dict[tuple[str, str, str], Any] = field(default_factory=dict, repr=False)
    # The private notes the call's texts are compared with (`memory.app.private_echo`), by
    # (org, namespace, person), read once; None where they could not be read.
    private_notes: dict[tuple[str, str, str], Any] = field(default_factory=dict, repr=False)
    # The audience label lookup of each (org, namespace) a reply of the request named
    # (`audience_label_lookups`): a namespace keeps its first label in every task of the
    # request, a search's sections included, and a lookup in flight is awaited, not made
    # again. Each holds a lookup task and its labels: kept out of the repr.
    audience_labels: dict[tuple[str, str], asyncio.Future[Any]] = field(
        default_factory=dict, repr=False
    )
    # The live legs the request ran, in the order the broker answered them
    # (`note_live_legs`). A leg holds parameters and items: kept out of the repr.
    live_legs: list[Any] = field(default_factory=list, repr=False)
    # An assistant answer's ledger facts (`server.assistant.app.ledger_facts`): counts,
    # states and codes, never text, each flattened onto the row as `out_<key>`.
    answer_facts: dict[str, str] = field(default_factory=dict)
    # What the handler adds to its call's audit row beyond its answer (`note_audit`).
    audit_notes: dict[str, Any] = field(default_factory=dict, repr=False)
    # The labels of the labelled rows the request or pass wrote or acted on, by (org,
    # target, identifier): an audit row whose subject names the identifier carries them
    # (`server.core.audit_label`).
    row_labels: dict[tuple[str, str, str], list[dict[str, Any]]] = field(
        default_factory=dict, repr=False
    )
    # Unique to this bag, the request or worker pass it was bound for, as the key of state
    # only its own calls share (`share_key`). It equals only itself, and no other object can
    # be it while a key holds it. Not an init field: no caller can pass another bag's key,
    # and a copy (`dataclasses.replace`) gets its own.
    share_key: object = field(default_factory=object, init=False, compare=False, repr=False)

    def mark(self, name: str) -> float:
        now = time.perf_counter()
        ms = (now - self.last_mark) * 1000.0
        self.last_mark = now
        self.stage_ms[name] = round(float(self.stage_ms.get(name, 0.0)) + ms, 1)
        return ms

    def provider_wait_ms_at(self, now: float) -> float:
        """The time waited on model providers up to the `perf_counter()` reading `now`, a
        wait still in flight included. Read without a lock: a torn read is one sample."""
        in_flight = now - self.provider_since if self.provider_calls > 0 else 0.0
        return self.provider_wait_ms + in_flight * 1000.0

    def partition(self) -> dict[str, float]:
        """The stages marked so far plus `total` (wall since the bag was
        bound); empty when nothing was marked."""
        if not self.stage_ms:
            return {}
        out = dict(self.stage_ms)
        out["total"] = round((time.perf_counter() - self.began) * 1000.0, 1)
        return out


_current: contextvars.ContextVar[RequestWork | None] = contextvars.ContextVar(
    "loom_request_work", default=None
)


_http_owner: contextvars.ContextVar[RequestWork | None] = contextvars.ContextVar(
    "loom_http_request_work_owner", default=None
)
_HTTP_OWNER_KEY = "loom.request_work_owner"
# When the request's time began: what its budget and its ledger row's latency count from.
_request_began: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "loom_request_began", default=None
)


@contextmanager
def http_owner(scope: MutableMapping[str, Any]) -> Iterator[None]:
    """Own HTTP marks across middleware tasks and fresh logical operation bags. The
    outermost ASGI layer enters it, so the owner's start is the request's start."""
    owner = RequestWork()
    scope[_HTTP_OWNER_KEY] = owner
    owner_token = _http_owner.set(owner)
    began_token = _request_began.set(owner.began)
    local_token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(local_token)
        _request_began.reset(began_token)
        _http_owner.reset(owner_token)


def request_began() -> float:
    """The `perf_counter()` a request's budget, its ledger row's `latency_ms` and its
    `budget.violated` row count from: the outermost ASGI layer's stamp (`http_owner`), or,
    in an MCP batch, where the last entry that wrote a timed row ended
    (`restart_request_clock`); now outside an HTTP request."""
    began = _request_began.get()
    return time.perf_counter() if began is None else began


def ms_since(began: float) -> int:
    """Whole milliseconds since the `perf_counter()` reading `began`."""
    return int((time.perf_counter() - began) * 1000)


def in_request() -> bool:
    """Whether this context runs inside an HTTP request (`http_owner`), not a worker pass or
    a CLI process."""
    return _request_began.get() is not None


def restart_request_clock() -> None:
    """Start the time of an MCP batch's next entries now, once an entry's row holds the time
    so far. Outside an HTTP request there is nothing to restart."""
    if _request_began.get() is not None:
        _request_began.set(time.perf_counter())


def http_owner_bag() -> RequestWork | None:
    """The bag of the HTTP request this context runs in (`http_owner`), which a mark on any
    of its logical calls marks too; None outside an HTTP request."""
    return _http_owner.get()


def http_mirror_marked(scope: Mapping[str, Any] | None = None) -> bool:
    owner = _http_owner.get() if scope is None else scope.get(_HTTP_OWNER_KEY)
    return isinstance(owner, RequestWork) and owner.mirror_marked


def begin() -> RequestWork:
    """Bind a fresh bag to the current context and return it."""
    bag = RequestWork()
    _current.set(bag)
    return bag


@contextmanager
def bind(bag: RequestWork | None) -> Iterator[None]:
    """Restore a logical owner's bag when a stream closes in another context; None binds no
    bag, for work a request starts that is the process's, not its own."""
    token = _current.set(bag)
    try:
        yield
    finally:
        _current.reset(token)


def current() -> RequestWork | None:
    return None if codes_only() else _current.get()


def share_key() -> object | None:
    """The key unique to the bag bound to this context (`RequestWork.share_key`), read also
    under private work, where `current` hides the bag; None where none is bound."""
    bag = _current.get()
    return bag.share_key if bag is not None else None


def age_s() -> float:
    """Seconds since the transport bound this request's bag, which it does before the
    token check; 0 outside a request."""
    bag = _current.get()
    return time.perf_counter() - bag.began if bag is not None else 0.0


@contextmanager
def gate_wait() -> Iterator[None]:
    """Count the time inside as a gate's wait the op's budget does not price
    (`gate_wait_ms`), also when the awaited call raises."""
    bag, began = _current.get(), time.perf_counter()
    try:
        yield
    finally:
        if bag is not None:
            bag.gate_wait_ms += (time.perf_counter() - began) * 1000.0


def gate_wait_ms() -> int:
    """The gates' waits this request made that its op's budget does not price; 0 outside a
    request."""
    bag = _current.get()
    return int(bag.gate_wait_ms) if bag is not None else 0


# The bag of a request whose nested requests' provider waits are its own as well
# (`watch_provider_waits`).
_provider_watch: contextvars.ContextVar[RequestWork | None] = contextvars.ContextVar(
    "loom_provider_wait_watch", default=None
)


@contextmanager
def watch_provider_waits() -> Iterator[None]:
    """Count the provider waits of the requests made inside, each with a bag of its own, in
    the current bag too: an assistant answer's tool calls wait on models for the answer."""
    token = _provider_watch.set(_current.get())
    try:
        yield
    finally:
        _provider_watch.reset(token)


@contextmanager
def provider_wait() -> Iterator[None]:
    """Count the time inside as a wait on a model provider (an embedder, an LLM, a
    reranker) or on a live upstream (a leg's call, its wait for a slot or for the call an
    identical leg makes, the renewal of its hits), also when the call raises, in the
    request's bag, or in the step's own work while a step the request left after its answer
    runs (`begin_step`), and in the bag watching it (`watch_provider_waits`). Waits that
    overlap count once in each."""
    step = _step.get()
    own: RequestWork | StepWork | None = step if step is not None else _current.get()
    bags = [bag for bag in (own, _provider_watch.get()) if bag is not None]
    if len(bags) == 2 and bags[0] is bags[1]:
        bags.pop()
    began = time.perf_counter()
    for bag in bags:
        if bag.provider_calls == 0:
            bag.provider_since = began
        bag.provider_calls += 1
    try:
        yield
    finally:
        ended = time.perf_counter()
        for bag in bags:
            bag.provider_calls -= 1
            if bag.provider_calls == 0:
                bag.provider_wait_ms += (ended - bag.provider_since) * 1000.0


def provider_wait_ms() -> int:
    """The time this request has waited on model providers, a wait still in flight up to
    now included; 0 outside a request."""
    bag = _current.get()
    return int(bag.provider_wait_ms_at(time.perf_counter())) if bag is not None else 0


def admitted_scope() -> tuple[str, str] | None:
    """Keep verified ledger attribution available when diagnostics hide the bag."""
    bag = _current.get()
    return bag.admitted if bag is not None else None


def note_row_namespace(org: str, namespace: str) -> None:
    """Note the (org, namespace) a handler's check just admitted the caller on as the
    namespace of the row this call acts on. Called only where that check passed
    (`authz.row_in_scope`, the lookups of `id_namespace`, the writer check of
    `code.draft_doc` and the admin check of an update in `namespace.register`); a later
    note replaces an earlier one. The namespace also counts as one the reply serves from
    (`note_served`)."""
    note_served(namespace)
    bag = _current.get()
    if bag is not None:
        bag.row_namespace = (org, namespace)


@dataclass
class Served:
    """The namespaces a content read's reply serves an item from, a shadow row's under its
    target, which the run's record of its reads takes (`server.memory.app.run_reads`),
    with what the rows' label columns add. `label_sets`: the `(shadow, label_set_id)` of
    each shadow row served; `removals`: the `<ns>#<inc>` of each removal a served row
    carries. A row noted without its label columns falls back on what any row of its
    namespace could carry: a shadow row's on every set the request may read there
    (`fallback_shadows`), a target row's on its target's removals (`fallback_targets`).
    `unknown`: a served item's namespace could not be read, so the record fails closed.
    `admitted`: each shadow the request's label scopes let in, with the sets they admit
    there; the reply names their targets. `capped`: each of them whose statements judged
    its sets in SQL, with the entries the request holds, which every set served there is
    made of. `items`: each mirrored document served (`note_served_item`)."""

    namespaces: set[str] = field(default_factory=set)
    unknown: bool = False
    label_sets: set[tuple[str, int]] = field(default_factory=set)
    removals: set[str] = field(default_factory=set)
    fallback_shadows: set[str] = field(default_factory=set)
    fallback_targets: set[str] = field(default_factory=set)
    admitted: dict[str, set[int]] = field(default_factory=dict)
    capped: dict[str, set[str]] = field(default_factory=dict)
    items: set[ItemRef] = field(default_factory=set)


# The running content read's served namespaces; None outside one. A note mutates the set and
# never sets the variable, so every task the handler starts shares it.
_served: contextvars.ContextVar[Served | None] = contextvars.ContextVar(
    "loom_served_namespaces", default=None
)


@contextmanager
def collect_served() -> Iterator[Served]:
    """Collect the namespaces the handler inside serves from, starting from none. Kept
    whatever the diagnostics and receipt settings say: the run's record decides labels.
    The request keeps them past the block, for its stored answer (`served_namespaces`)."""
    served = Served()
    bag = _current.get()
    if bag is not None:
        bag.served = served
    token = _served.set(served)
    try:
        yield served
    finally:
        _served.reset(token)


def note_served(namespace: str) -> None:
    """Note a namespace the running content read serves an item from, without the label
    columns of its row (`note_served_row`); nothing outside `collect_served` or for an
    empty name."""
    note_served_row(namespace, label_set_id=None, reach_removed=None)


def note_served_row(
    namespace: str, *, label_set_id: int | None, reach_removed: Iterable[str] | None
) -> None:
    """Note one served row with the label columns its statement selected, None for one it
    did not: a shadow row adds its label set, or without one its shadow's fallback, and a
    row adds the `<ns>#<inc>` of each of its removals, or without them a target row its
    target's fallback."""
    served = _served.get()
    if served is None or not namespace:
        return
    shadow = naming.is_shadow(namespace)
    served.namespaces.add(naming.target_of(namespace))
    if shadow:
        if label_set_id:
            served.label_sets.add((namespace, int(label_set_id)))
        else:
            served.fallback_shadows.add(namespace)
    if reach_removed is not None:
        served.removals.update(label_scope.removal_holder(str(e)) for e in reach_removed)
    elif not shadow:
        served.fallback_targets.add(namespace)


def note_served_item(mirror: str, source_uri: str) -> None:
    """Note a mirrored document the running content read serves, by its mirror and source
    URI; nothing outside `collect_served` or for an empty one. Only a served document is
    noted: a read that counts or checks an item without serving it notes nothing."""
    served = _served.get()
    if served is not None and mirror and source_uri:
        served.items.add(ItemRef(mirror, source_uri))


def note_admitted(
    shadows: Mapping[str, Iterable[int]], capped: Mapping[str, Iterable[str]]
) -> None:
    """Note the shadows a label scope of the running content read lets in, with the label
    sets it admits in each, and those whose sets its statements judge in SQL (`capped`),
    with the entries the request holds."""
    served = _served.get()
    if served is None:
        return
    for shadow, ids in shadows.items():
        served.admitted.setdefault(shadow, set()).update(ids)
    for shadow, entries in capped.items():
        served.admitted.setdefault(shadow, set())
        served.capped.setdefault(shadow, set()).update(entries)


def note_served_unknown() -> None:
    """Note that a served item's namespace could not be read."""
    served = _served.get()
    if served is not None:
        served.unknown = True


def served_unknown() -> bool:
    """Whether this request's handler served an item whose namespace could not be read
    (`note_served_unknown`); False outside a request."""
    bag = _current.get()
    return bag is not None and bag.served is not None and bag.served.unknown


def served_namespaces() -> list[str]:
    """The namespaces this request's handler noted it served from (`collect_served`),
    sorted; none when it collected none, or outside a request."""
    bag = _current.get()
    return sorted(bag.served.namespaces) if bag is not None and bag.served is not None else []


def served_items() -> list[ItemRef]:
    """The mirrored documents this request's handler noted it served (`note_served_item`),
    sorted; none when it collected none, or outside a request."""
    bag = _current.get()
    return sorted(bag.served.items) if bag is not None and bag.served is not None else []


def drop_row_namespace() -> None:
    """Drop the pair `note_row_namespace` kept. Called where a call addressed by a row's
    id answers that the row is not there after a check noted the namespace that holds
    the id: its ledger row is filed as the row of an id no namespace holds."""
    bag = _current.get()
    if bag is not None:
        bag.row_namespace = None


def row_namespace() -> tuple[str, str] | None:
    """The pair `note_row_namespace` kept for this request; None when no handler check
    noted one, when `drop_row_namespace` dropped it, or outside a request."""
    bag = _current.get()
    return bag.row_namespace if bag is not None else None


def file_in(org: str, namespace: str) -> None:
    """File the ledger, audit and budget rows of this call in (org, namespace), "-" for no
    namespace: a team reads its own rows, so a call about a person's private note leaves
    them in that person's namespace. A later call replaces an earlier one."""
    bag = _current.get()
    if bag is not None:
        bag.filed_in = (org, namespace)


def filed_in() -> tuple[str, str] | None:
    """The pair `file_in` kept for this request; None for a call filed as it is addressed."""
    bag = _current.get()
    return bag.filed_in if bag is not None else None


@contextmanager
def handler_checks_noted() -> Iterator[None]:
    """Keep each check that admits the calling principal on a namespace while the handler
    inside runs (`note_handler_check`), starting from none. What was kept stays readable
    once the handler has answered or failed (`handler_checks`); a check made after it
    keeps nothing."""
    bag = _current.get()
    if bag is not None:
        bag.handler_checks, bag.noting_handler_checks = {}, True
    try:
        yield
    finally:
        if bag is not None:
            bag.noting_handler_checks = False


# Set inside `handler_checks_unnoted`, for the task and those it starts.
_checks_unnoted: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "handler_checks_unnoted", default=False
)


@contextmanager
def handler_checks_unnoted() -> Iterator[None]:
    """Keep no check made inside (`note_handler_check`), in this task and the tasks it
    starts: a check that decides which rows of another namespace a read may show (a
    label set's), which a repeat of the call need not hold."""
    token = _checks_unnoted.set(True)
    try:
        yield
    finally:
        _checks_unnoted.reset(token)


def note_handler_check(org: str, namespace: str, role: str, rank: int) -> None:
    """Keep that a check admitted the calling principal on (org, namespace) at the role
    named `role`, whose rank is `rank`: the highest role per pair. Nothing while no
    handler runs, or inside `handler_checks_unnoted`. It is kept also while diagnostics
    hide the bag: the stored answer of the call records it."""
    bag = _current.get()
    if bag is None or not bag.noting_handler_checks or bag.handler_checks is None:
        return
    if _checks_unnoted.get():
        return
    held = bag.handler_checks.get((org, namespace))
    if held is None or held[1] < rank:
        bag.handler_checks[(org, namespace)] = (role, rank)


def handler_checks() -> dict[tuple[str, str], tuple[str, int]]:
    """What `note_handler_check` kept for this request's handler: (org, namespace) to the
    name and rank of the highest role admitted. Empty when no check was kept or outside a
    request."""
    bag = _current.get()
    return dict(bag.handler_checks or {}) if bag is not None else {}


def keep_policy_call(call: object) -> None:
    """Keep the call the transport's gate judged, with the labels its ledger row is filed
    under, until the call ends (`drop_policy_call`)."""
    bag = _current.get()
    if bag is not None:
        bag.policy_call = call


def drop_policy_call() -> None:
    """Drop what `keep_policy_call` kept. Each transport calls it where a call ends,
    served, refused or failed: the bag is shared with the tasks the request deferred, and
    none of them holds the call's arguments past the call."""
    bag = _current.get()
    if bag is not None:
        bag.policy_call = None


def policy_call() -> object | None:
    """What `keep_policy_call` kept for this request, also when diagnostics hide the bag;
    None when the gate kept no call, once the call ended, or outside a request."""
    bag = _current.get()
    return bag.policy_call if bag is not None else None


def note_connection_agent(agent: str) -> None:
    """Note the agent of the MCP connection this call came over. The transport calls it
    for a call that names no agent, or the connection's own: the call's ledger row is
    filed under it."""
    bag = _current.get()
    if bag is not None:
        bag.connection_agent = agent


def connection_agent() -> str | None:
    """What `note_connection_agent` kept for this request, also when diagnostics hide
    the bag; None over HTTP, for a call that names another agent, or outside a request."""
    bag = _current.get()
    return bag.connection_agent if bag is not None else None


def note_argument_clamp(entry: Applied) -> None:
    """Note an argument the transport served otherwise than sent, as the `applied` entry
    the reply names it with; nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.argument_clamps.append(entry)


def argument_clamps() -> list[Applied]:
    """What `note_argument_clamp` kept for this request, in order; empty outside one."""
    bag = _current.get()
    return list(bag.argument_clamps) if bag is not None else []


def note_exposed_agent(agent: str) -> None:
    """Note the agent the transports' gate counts this call under for a `breadth_within`
    leaf keyed by agent: the call's exposure rows are filed under it."""
    bag = _current.get()
    if bag is not None:
        bag.exposed_agent = agent


def exposed_agent() -> str | None:
    """What `note_exposed_agent` kept for this request, also when diagnostics hide the
    bag; None where no gate judged a call, or outside a request."""
    bag = _current.get()
    return bag.exposed_agent if bag is not None else None


def mark_replayed() -> None:
    """Note that the call is answered from a stored idempotent result."""
    bag = _current.get()
    if bag is not None:
        bag.replayed = True


def replayed() -> bool:
    bag = _current.get()
    return bag is not None and bag.replayed


def note_writer(rule: str, kind: str) -> None:
    """Note the writer rule and kind of a label the call computed for its write, which
    its ledger row carries; nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.writer_rule, bag.writer_kind = rule, kind


def note_screen(verdict: str, spans: str, revision: str) -> None:
    """Note the outbound screen the call ran, for its ledger row: its verdict, its span
    kinds with their counts and its term list's revision; nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.screen_verdict, bag.screen_spans, bag.screen_revision = verdict, spans, revision


def note_idempotent_replay(outcome: str) -> None:
    """Note how the call's idempotency key answered it, for its ledger row."""
    bag = _current.get()
    if bag is not None:
        bag.idempotent_replay = outcome


def note_reply(chars: int | None, cut: str = "") -> None:
    """Note the call's reply budget and how its reply was cut, for its ledger row."""
    bag = _current.get()
    if bag is not None:
        bag.reply_chars, bag.reply_cut = chars, cut


def note_reply_carried(op_name: str, carried: Mapping[str, tuple[int, int, int]]) -> None:
    """Note the lists of `op_name`'s answer that the call's reply carries less of, each as
    (first, end, held): those the transport shortened before the fit (MCP's `code.search`
    places and lessons, an assistant connection's `namespace.worklist` rows). The ledger row
    reads the note once the fit has narrowed it (`reply_carried`). The read receipts take
    the note as it stands before the fit and follow what the fit keeps
    (`mcp_outcome._answer_kept`)."""
    bag = _current.get()
    if bag is not None:
        bag.reply_carried_op, bag.reply_carried = op_name, dict(carried)


def narrow_reply_carried(op_name: str, carried: Mapping[str, tuple[int, int, int]]) -> None:
    """Narrow what `note_reply_carried` noted of `op_name`'s answer by the fit's spans of
    the items the reply carries any of (`reply_budget.Fitted.carried`, never the receipts'
    `Fitted.kept`): a span of a list the transport shortened first counts within the items
    that cut left, and a span of any other list is noted as it is."""
    bag = _current.get()
    if bag is None:
        return
    prior = bag.reply_carried if bag.reply_carried_op == op_name else {}
    noted = dict(prior)
    for path, (first, end, held) in carried.items():
        if (cut := prior.get(path)) is not None:
            first, end, held = cut[0] + first, cut[0] + end, cut[2]
        noted[path] = (first, end, held)
    bag.reply_carried_op, bag.reply_carried = op_name, noted


def reply_carried(op_name: str) -> dict[str, tuple[int, int, int]]:
    """The lists of `op_name`'s answer that the call's reply carried less of, each as
    (first, end, held); empty for a reply that carried all of it, or a row of another op."""
    bag = _current.get()
    if bag is None or bag.reply_carried_op != op_name:
        return {}
    return bag.reply_carried


def count_once(name: str) -> bool:
    """Whether this is the request's first `count_once(name)`: a count that several
    passes of one request reach is made once. True each time outside a request."""
    bag = _current.get()
    if bag is None:
        return True
    if name in bag.counted:
        return False
    bag.counted.add(name)
    return True


def recheck_outcomes() -> dict[tuple[str, str, str, str], RecheckOutcome] | None:
    """The permission recheck outcomes this request holds, None outside a request. It
    ignores `codes_only`, as `count_once` does: the outcomes are authorization state that
    a render in private work must reuse, and nothing public reads them."""
    bag = _current.get()
    return bag.rechecks if bag is not None else None


def audience_label_lookups() -> dict[tuple[str, str], asyncio.Future[Any]]:
    """The request's audience label lookups by (org, namespace)
    (`audience_label.audience_labels`), kept under private work too: a label is part of
    the reply, not a diagnostic. A fresh dict outside a request."""
    bag = _current.get()
    return bag.audience_labels if bag is not None else {}


def note_live_legs(legs: Iterable[Any]) -> None:
    """Add the results of the live legs a broker run answered to the request's record.
    Kept under private work too: it is what the request read, not a diagnostic."""
    bag = _current.get()
    if bag is not None:
        bag.live_legs.extend(legs)


def live_legs() -> tuple[Any, ...]:
    """The live legs this request ran so far, in order; () outside a request."""
    bag = _current.get()
    return tuple(bag.live_legs) if bag is not None else ()


def note_audit(**fields: Any) -> None:
    """Keep `fields` for the call's audit row, which its op's `audit_subject` reads
    (`audit_notes`): what the call did that its answer does not show the caller. Names and
    flags only: `loom.audit_log` is not covered by erasure. Nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.audit_notes.update(fields)


def audit_notes() -> dict[str, Any]:
    """What `note_audit` kept for this call; empty outside a request."""
    bag = _current.get()
    return dict(bag.audit_notes) if bag is not None else {}


def row_labels() -> dict[tuple[str, str, str], list[dict[str, Any]]] | None:
    """The labels of the rows this request or pass noted (`audit_label.note`) by (org,
    target, identifier), as a mapping it may add to; None outside a request or pass."""
    bag = _current.get()
    return bag.row_labels if bag is not None else None


def note_labelled_row() -> None:
    """Note that this request wrote, removed or acted on a labelled row
    (`audit_label.note`); nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.labelled_noted = True


def touched_labelled() -> bool:
    """Whether this request wrote, removed or was served a row that not every reader of
    its namespace reads: a labelled row it noted (`note_labelled_row`), or a served row
    of a derived shadow or carrying a removal, or one whose namespace could not be read
    (`Served`). False outside a request."""
    bag = _current.get()
    if bag is None:
        return False
    served = bag.served
    return bag.labelled_noted or (
        served is not None
        and bool(served.unknown or served.label_sets or served.fallback_shadows or served.removals)
    )


def note_labelled_repeat() -> None:
    """Note that the call resends one whose stored answer touched a labelled row: its
    arguments are that call's, so its ledger row keeps none. Nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.labelled_repeat = True


def note_repeat_unknown() -> None:
    """Note that the call may repeat one that touched a labelled row, which nothing it ran
    can tell: it was sent with an idempotency key on an op that replays, whose store has
    not answered yet (`gates.key_sent`, until `note_key_read`), or it was refused as a
    repeat of a call whose answer is not known: an idempotency key whose first request
    still runs or was sent with other arguments, an assistant turn key whose answer runs
    or completed. Nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.repeat_unknown = True


def note_key_read() -> None:
    """Note that the call's idempotency key was read, or is not one the store reads
    (`gates.idempotency_check`): what it holds decides the ledger row from here."""
    bag = _current.get()
    if bag is not None:
        bag.repeat_unknown = False


def wants_org_labels(org: str) -> bool:
    """Whether the call's ledger row withholds its arguments on an unknown repeat alone
    and `org` is not the org last read for labelled rows (`note_org_labels`): a token's
    org read as its key was noted is read again for another org the call acts in."""
    bag = _current.get()
    if bag is None or not bag.repeat_unknown:
        return False
    return bag.labels_possible is None or bag.labels_org != org


def note_org_labels(org: str, possible: bool) -> None:
    """Note whether `org` may hold a labelled row (`namespace_labels.may_hold_labelled_rows`),
    in place of any org read before; nothing outside a request."""
    bag = _current.get()
    if bag is not None:
        bag.labels_possible, bag.labels_org = possible, org


def args_withheld(org: str) -> bool:
    """Whether the call's ledger row, filed under `org`, keeps no argument: it touched a
    labelled row (`touched_labelled`), it resends one that did (`note_labelled_repeat`),
    or it may repeat one that did and nothing told (`repeat_unknown`) unless `org` was read
    as holding no labelled row (`note_org_labels`): an org not read, or read as another
    org than the row's, counts as a yes."""
    bag = _current.get()
    if bag is None:
        return False
    read_none = bag.labels_possible is False and bag.labels_org == org
    unknown = bag.repeat_unknown and not read_none
    return bag.labelled_repeat or unknown or touched_labelled()


def bound() -> bool:
    """Whether a request bag is bound, so that `mark_mirrored` would mark it."""
    return _current.get() is not None


def mark_mirrored() -> bool:
    """Mark a leg; False means no outer request bag exists and it must serve no mirror."""
    bag = _current.get()
    if bag is None:
        return False
    bag.mirror_marked = True
    owner = _http_owner.get()
    if owner is not None:
        owner.mirror_marked = True
    return True


def mirror_marked() -> bool:
    bag = _current.get()
    return bag is not None and bag.mirror_marked


def withhold_answer() -> None:
    """Note that the call's result does not go out, as its transport answers an error in
    its place (an MCP batch entry told to send its call alone)."""
    bag = _current.get()
    if bag is not None:
        bag.answer_withheld = True


def answer_withheld() -> bool:
    bag = _current.get()
    return bag is not None and bag.answer_withheld


def flag_response(body: dict[str, Any]) -> dict[str, Any]:
    """Place the server-owned privacy flag before a marked logical call's fields."""
    if not mirror_marked():
        return body
    return {"mirrored": True, **{k: v for k, v in body.items() if k != "mirrored"}}


def marked_event_pending() -> bool:
    """A raw logical mark still owes its one required event registration."""
    bag = _current.get()
    return bag is not None and bag.mirror_marked and not bag.mirror_event_registered


def claim_marked_event() -> bool:
    """Claim once; a new claim requires a marked call and a live required tail.

    Raise RequiredTailError when a new claim lacks either lifetime.
    """
    from server.core import request_tail

    bag = _current.get()
    if bag is None or not bag.mirror_marked:
        raise request_tail.RequiredTailError()
    if bag.mirror_event_registered:
        return False
    if not request_tail.required_active():
        raise request_tail.RequiredTailError()
    bag.mirror_event_registered = True
    return True


@dataclass
class StepWork:
    """The spans, statements and provider waits of a step a request left running after its
    answer (`server.memory.app.after_write.schedule`), kept apart from the request's own.
    Its statements also count in the request's bag, which notes them in `step_statements`
    for the trace row to subtract."""

    span_ms: dict[str, float] = field(default_factory=dict)
    ch_statements: int = 0
    # Provider waits during the step, counted here instead of on the request's bag.
    provider_calls: int = 0
    provider_since: float = 0.0
    provider_wait_ms: float = 0.0


_step: contextvars.ContextVar[StepWork | None] = contextvars.ContextVar(
    "loom_request_step", default=None
)


def begin_step() -> StepWork:
    """Charge the running task's spans, statements and provider waits to a step of its own
    from here on; its statements also count in the request's bag (`StepWork`). Called inside
    the task, whose context is its own copy of the request's."""
    step = StepWork()
    _step.set(step)
    return step


def running_step() -> StepWork | None:
    """The step the running task charges its work to (`begin_step`), or None."""
    return _step.get()


def leave_work() -> None:
    """Count what the running task sends from here on in no request's or step's work. Called
    inside the task, whose context is its own copy of the request's."""
    _current.set(None)
    _step.set(None)


@contextmanager
def timed(name: str) -> Iterator[None]:
    """Add the block's wall to `span_ms[name]` of the running step (`begin_step`), else of
    the bound bag; nothing with no bag bound."""
    bag = current()
    if bag is None:
        yield
        return
    step = _step.get()
    spans = step.span_ms if step is not None else bag.span_ms
    began = time.perf_counter()
    try:
        yield
    finally:
        spans[name] = spans.get(name, 0.0) + (time.perf_counter() - began) * 1000.0


def note_accepted() -> None:
    """Stamp the return of the request's durable write: its first one, so a `memory.set`
    that then supersedes the peers its own row refines is stamped when its own row landed.
    No bag bound, or a write of a step it left after its answer (`begin_step`): nothing
    happens."""
    bag = current()
    if bag is not None and bag.accepted_at is None and _step.get() is None:
        bag.accepted_at = time.perf_counter()


def mark_stage(name: str) -> None:
    """Charge the wall since the previous mark (or the bag's start) to
    `name`. No bag bound: nothing happens."""
    bag = current()
    if bag is None:
        return
    try:
        bag.mark(str(name))
    except Exception:  # noqa: BLE001 — telemetry never fails a request
        pass


def note_ch_summary(summary: Any) -> dict[str, Any]:
    """Fold one statement's response summary (`X-ClickHouse-Summary`:
    `read_rows`, `read_bytes`, `elapsed_ns`, `query_id`) into the bound bag.
    Returns the parsed numbers (`read_rows`, `read_bytes`, `elapsed_ms`,
    `query_id`) for the caller's span, or {} when the summary is empty or
    unreadable — a Cloud response without the header is a null reading, not
    an error. Never raises."""
    if codes_only():
        return {}
    try:
        if not isinstance(summary, dict) or not summary:
            return {}
        rows = summary_int(summary.get("read_rows"))
        nbytes = summary_int(summary.get("read_bytes"))
        elapsed_ns = summary_int(summary.get("elapsed_ns"))
        qid = str(summary.get("query_id") or "")
        if rows is None and nbytes is None and elapsed_ns is None:
            return {}
        parsed: dict[str, Any] = {
            "read_rows": rows or 0,
            "read_bytes": nbytes or 0,
            "elapsed_ms": round((elapsed_ns or 0) / 1e6, 3),
        }
        if qid:
            parsed["query_id"] = qid
        bag = current()
        if bag is not None:
            bag.ch_statements += 1
            bag.ch_read_rows += parsed["read_rows"]
            bag.ch_read_bytes += parsed["read_bytes"]
            bag.ch_elapsed_ms += parsed["elapsed_ms"]
            if (step := _step.get()) is not None:
                step.ch_statements += 1
                bag.step_statements += 1
        return parsed
    except Exception:  # noqa: BLE001 — an unreadable summary is a null reading
        return {}


def note_ch_refused() -> None:
    """Count one of the request's statements refused OVERLOADED."""
    bag = current()
    if bag is not None:
        bag.ch_refused += 1


def note_share_wait(ms: float) -> None:
    """Keep the longest wait of one of the request's statements for a share slot."""
    bag = current()
    if bag is not None:
        bag.ch_share_wait_ms = max(bag.ch_share_wait_ms, round(ms, 1))


def note_share_held(delta: int) -> None:
    """A share slot taken (+1) or released (-1) by one of the request's statements."""
    bag = current()
    if bag is not None:
        bag.ch_share_in_use += delta
        bag.ch_share_peak = max(bag.ch_share_peak, bag.ch_share_in_use)


def note_pg_statement(ms: float) -> None:
    """Count one pooled Postgres statement that took `ms`."""
    bag = current()
    if bag is not None:
        bag.pg_statements += 1
        bag.pg_elapsed_ms += ms


def note_pg_wait(ms: float) -> None:
    """Add one wait for a pooled Postgres connection, whether or not it got one."""
    bag = current()
    if bag is not None:
        bag.pg_wait_ms += ms


def next_query_seq() -> tuple[int, str] | None:
    """The request's next statement number and its nonce, or None when no bag is
    bound (a publication lane, a test)."""
    bag = current()
    if bag is None:
        return None
    bag.ch_seq += 1
    return bag.ch_seq, bag.ch_nonce


def note_injected(*, facts: int = 0, chunks: int = 0) -> None:
    bag = current()
    if bag is None:
        return
    bag.injected_facts += max(0, int(facts))
    bag.injected_chunks += max(0, int(chunks))


def note_vector_fallback(reason: str) -> None:
    """Note that a vector leg of the request read a scan in place of a graph, for
    `reason`; nothing outside a request."""
    bag = current()
    if bag is None or not reason or reason in bag.vector_fallback:
        return
    if len(bag.vector_fallback) < _MAX_VECTOR_FALLBACKS:
        bag.vector_fallback.append(reason)


def note_schema_skipped(table: str) -> None:
    bag = current()
    if bag is None or not table:
        return
    name = str(table)
    if name not in bag.schema_skipped and len(bag.schema_skipped) < _MAX_SKIPPED:
        bag.schema_skipped.append(name)


def _section_entry(namespace: str, source_uri: str, section_key: str) -> str:
    return f"{namespace}|{source_uri[:_SECTION_URI_CHARS]}#{section_key}"


def note_lowered_hit(
    served: tuple[str, str, int], stored: tuple[str, str], section_key: str | None
) -> None:
    """A knowledge search render ranked the hit `served` (namespace, source_uri,
    chunk_idx), whose document is stored at `stored`, lower for an open mark on
    `section_key`; None when no mark did. The reply names it only if it serves it
    (`note_served_hits`): a render can be discarded or trimmed."""
    bag = current()
    if bag is None:
        return
    bag.lowered_hits[served] = None if section_key is None else _section_entry(*stored, section_key)


def note_served_hits(served: Iterable[tuple[str, str, int]]) -> None:
    """The hits a knowledge reply serves, by (namespace, source_uri, chunk_idx): each one
    its last render ranked lower for an open mark is named once on the request's row."""
    bag = current()
    if bag is None:
        return
    for key in served:
        entry = bag.lowered_hits.get(key)
        if entry is None or entry in bag.marked_sections:
            continue
        if len(bag.marked_sections) == _MAX_MARKED:
            return
        bag.marked_sections.append(entry)


def note_document_section(namespace: str, source_uri: str, section_key: str) -> None:
    """A covering section a file read's documents part printed."""
    bag = current()
    if bag is None:
        return
    entry = _section_entry(namespace, source_uri, section_key)
    if entry not in bag.document_sections and len(bag.document_sections) < _MAX_DOCUMENT_SECTIONS:
        bag.document_sections.append(entry)


def note_answer_trail(args: Mapping[str, str]) -> None:
    """An assistant answer's trail figures, for its ledger row: `out_*` keys only, at most
    `_MAX_TRAIL_KEYS`, each value cut at `_TRAIL_VALUE_CHARS`."""
    bag = current()
    if bag is None:
        return
    kept = [(k, v) for k, v in args.items() if k.startswith("out_")]
    bag.answer_trail = {k: v[:_TRAIL_VALUE_CHARS] for k, v in kept[:_MAX_TRAIL_KEYS]}


def summary_int(v: Any) -> int | None:
    """A number of a statement's response summary, which sends each as a string; None
    when it is missing or not a number."""
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


__all__ = [
    "RequestWork",
    "admitted_scope",
    "argument_clamps",
    "begin",
    "connection_agent",
    "count_once",
    "current",
    "drop_policy_call",
    "drop_row_namespace",
    "exposed_agent",
    "file_in",
    "filed_in",
    "keep_policy_call",
    "mark_stage",
    "next_query_seq",
    "note_answer_trail",
    "note_argument_clamp",
    "note_ch_refused",
    "note_ch_summary",
    "note_connection_agent",
    "note_document_section",
    "note_exposed_agent",
    "note_injected",
    "note_lowered_hit",
    "note_pg_statement",
    "note_pg_wait",
    "note_row_namespace",
    "note_schema_skipped",
    "note_screen",
    "note_served_hits",
    "note_share_held",
    "note_share_wait",
    "policy_call",
    "row_namespace",
    "summary_int",
]
