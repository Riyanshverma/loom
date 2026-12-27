"""Shared plumbing for the code.* handlers: kill switch, namespace
defaulting, calibration resolution and fire-and-forget trace logging. The
code plane's span helpers live in `server.code.app.spans`."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Coroutine, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict

from server.code.app import shipments
from server.code.app.call_identity import code_call_identity
from server.code.app.shipments import ShipmentWatch
from server.code.app.spans import (
    current_otel_ids,
    set_code_span_attributes,
)
from server.core.background import create_deferred_task
from server.core.ch import sequential_reads, sequential_reads_var
from server.core.diagnostics import public_diagnostics
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError, ValidationError, caller_text
from server.core.relative_paths import without_dot_slashes
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.observability.consumer import current_consumer
from server.settings import settings

logger = logging.getLogger(__name__)

_TRACE_TASKS: set[asyncio.Task[None]] = set()


def repo_relative(path: str) -> str:
    """A path as the index stores it: `./src/x` and `/src/x` → `src/x`, and
    `.github/workflows/ci.yml` KEPT. `str.lstrip("./")` would strip characters, not a
    prefix, and eat the dot of every dot-directory path."""
    p = path.strip().replace("\\", "/")
    p = without_dot_slashes(p)
    return p.lstrip("/")


def tier_of(rows: list[Any]) -> str:
    """Bounded tier summary for a result set: 'scip' when every row is
    compiler-indexed, 'treesitter' when none is, 'mixed' otherwise, '' for
    no rows. Rows may be dicts or objects with a `tier` attribute."""
    tiers: set[str] = set()
    for r in rows:
        t = r.get("tier") if isinstance(r, dict) else getattr(r, "tier", "")
        tiers.add(str(t or ""))
    tiers.discard("")
    if not tiers:
        return ""
    if tiers == {"scip"}:
        return "scip"
    if "scip" not in tiers:
        return "treesitter"
    return "mixed"


def risk_for(rows: list[Any]) -> str:
    """Retrieval-risk convention for structural (graph/symbol) answers:
    nothing -> 'abstain'; every row compiler-indexed -> 'low'; any
    parser-tier row -> 'medium' (name-resolved edges can be wrong)."""
    if not rows:
        return "abstain"
    return "low" if tier_of(rows) == "scip" else "medium"


if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig
    from server.code.domain.index.state import IndexState
    from server.code.store.index import CodeRepo


def require_code_intel() -> None:
    """Kill switch (rollback level 1): every code.* handler but `code.repo.remove` and
    `code.repo.remove_all` calls this first."""
    if not settings.code_intel_enabled:
        raise PreconditionFailedError(
            "code intelligence is disabled on this deployment (LOOM_CODE_INTEL_ENABLED=false)"
        )


def plane_org_for(op_name: str) -> str:
    """The org an op is authorized against — and its handler reads — when the
    body names none. code.* defaults to the code plane (its handler's
    `resolve_code_identity`). Every other op, tracker.* among them (a tracker
    namespace belongs to one org), returns "", and an absent org is the verified
    token's own single org (`server.transport.gates.resolve_org`)."""
    return str(settings.code_org) if op_name.startswith("code.") else ""


# The gate's refusal of the default code namespace for this request, if any: the
# handler then refuses to default too, never reading a namespace the gate did not check.
_GATE_DEFAULT_REFUSED: ContextVar[Exception | None] = ContextVar(
    "code_gate_default_refused", default=None
)


def plane_namespace_for(op_name: str, org: str | None = None) -> str:
    """The namespace a code.* op in `org` (default: the code org) is authorized
    against — and its handler reads — when the body names none: the deployment's
    code namespace (`repos.default_code_namespace`, which may refuse it). "" for
    every other op."""
    if not op_name.startswith("code."):
        return ""
    from server.code.domain.index.repos import default_code_namespace

    return default_code_namespace(org or str(settings.code_org))


def note_gate_default_refused(refused: Exception | None) -> None:
    """What the request gate decided about the default namespace, for this request's
    handler (`resolve_code_identity`); the gate sets it on every call."""
    _GATE_DEFAULT_REFUSED.set(refused)


def gate_default_refused() -> Exception | None:
    """The request gate's refusal of the default namespace for this request, if any."""
    return _GATE_DEFAULT_REFUSED.get()


# The most code namespaces a refusal names; `code.repos` lists the rest.
NAMESPACES_NAMED = 20


def name_a_namespace(
    readable: Sequence[str] | None = None, *, shown: int = NAMESPACES_NAMED
) -> str:
    """What a code call that names no namespace is told to do: name one of `readable`,
    the code namespaces its caller reads (the first `shown`, then how many more), or,
    with none or where they were not read (None), find one in `code.repos`."""
    if not readable:
        return "name the code namespace to read (code.repos lists them)"
    more = len(readable) - shown
    rest = f" and {more} more; code.repos lists them" if more > 0 else ""
    named = ", ".join(readable[:shown])
    return f"name one of the code namespaces you can read: {named}{rest}"


def namespaces_field(readable: Sequence[str] | None) -> dict[str, list[str]]:
    """The `namespaces` the body of such a refusal carries: the first `NAMESPACES_NAMED` of
    `readable`, possibly none; the message may give fewer. No field where the names were
    not read (None): an empty list would say the caller reads none."""
    return {} if readable is None else {"namespaces": list(readable[:NAMESPACES_NAMED])}


class NoCodeNamespaceError(ValidationError):
    """A code call in `org` names no namespace and the deployment sets no default. Its
    body lists as `namespaces` the code namespaces the caller reads there, where they
    were read. A handler does not know them and raises it without: the transport that
    answers it reads them, within the caller's budget (`gates.handler_refusal`), and may
    say in its own words what to do (`remedy`)."""

    def __init__(
        self, org: str, readable: Sequence[str] | None = None, *, remedy: str = ""
    ) -> None:
        super().__init__(
            "no code namespace given and this deployment sets no default "
            f"(LOOM_CODE_NAMESPACE); {remedy or name_a_namespace(readable)}",
            **namespaces_field(readable),
        )
        self.org = org


def resolve_code_identity(org: str, namespace: str) -> tuple[str, str]:
    """Default empty org/namespace to the deployment's code namespace so a
    caller on a personal namespace lands on the indexed repo without knowing
    its name. Explicit values pass through (authz already ran on them). A
    deployment that sets no default (LOOM_CODE_ORG / LOOM_CODE_NAMESPACE empty)
    refuses a request naming none: a read of namespace "" answers nothing."""
    from server.code.domain.index.repos import default_code_namespace

    org = org or settings.code_org
    if not namespace and (refused := gate_default_refused()) is not None:
        raise refused  # the gate checked no namespace: a registry read since changes nothing
    namespace = namespace or default_code_namespace(org)
    if org and not namespace:
        raise NoCodeNamespaceError(org)
    if not org:
        missing = "org" if namespace else "org and namespace"
        raise ValidationError(
            f"no code {missing} given and this deployment sets no default (LOOM_CODE_ORG); "
            f"{name_a_namespace()}"
        )
    return org, namespace


async def resolve_code_thresholds(org: str, ns: str) -> tuple[float, float, float]:
    """(abstain_threshold, noise_floor, confident_similarity): the last is the cosine
    of a confident hit, the top of the scale `retrieval_confidence` is read on.
    Per-namespace calibration when present (code.calibrate seeds it), else the
    embedder's boot calibration, else the scalar fallbacks."""
    from server.memory.app.embedder_calibration import (
        effective_abstain_threshold,
        effective_noise_floor,
        effective_rerank_skip_above,
        resolve_calibration,
    )

    calibration = await resolve_calibration(org, ns)
    return (
        effective_abstain_threshold(settings.memory_search_abstain_threshold, calibration),
        effective_noise_floor(settings.memory_search_min_similarity, calibration),
        effective_rerank_skip_above(settings.llm_rerank_skip_above, calibration),
    )


def new_trace_run_id() -> str:
    return uuid.uuid4().hex


def freshness_status(lag: int, stale: bool) -> str:
    """One word an agent can read without arithmetic:
    `fresh` (at the tip), `behind` (trails by a few merged commits, under the
    stale threshold), `stale` (over it), `unknown` (no watermark or the clone
    was unreadable, lag -1). A block whose `stale_reason` is `shipment_unfinished`
    says `stale` whatever its lag (`index_as_of`)."""
    if lag < 0:
        return "unknown"
    if stale:
        return "stale"
    return "fresh" if lag == 0 else "behind"


# (org, ns) -> (as_of block, the failed lag read's text or ""). The block is one point
# read of code_index_state plus a cached rev-list, and a code.search fan-out asks for it
# once per namespace per call. 30 s per namespace per worker; code.refresh and the
# ingest pass invalidate it when git_head moves. Only entries this deployment indexes
# are kept: an external entry's block is built from the call's own state reads
# (`server.code.app.shipments`).
_AS_OF_CACHE: TtlCache[tuple[str, str], tuple[dict[str, Any], str]] = TtlCache(
    30.0, name="code.as_of", maxsize=2000
)


def invalidate_index_as_of(org: str, ns: str) -> None:
    _AS_OF_CACHE.pop((org, ns))


# (org, ns) whose failed freshness read was logged in the last 30 s. A failed read is not
# cached, and a fan-out, a handler and its trace write each read the block, so one failing
# store would otherwise log a line per read.
_AS_OF_UNREAD_LOGGED: TtlCache[tuple[str, str], bool] = TtlCache(
    30.0, name="code.as_of_unread_logged", maxsize=2000
)


# (org, ns) -> (note, failed read's text or ""). Sixty seconds per namespace; the count
# behind it is `table_counts`' fingerprint-cached scan, held a minute while the entry is
# building and ten otherwise (code_context). Only entries this deployment indexes.
_COVERAGE_NOTE_CACHE: TtlCache[tuple[str, str], tuple[str, str]] = TtlCache(
    60.0, name="code.coverage_note", maxsize=256
)


def coverage_note_text(coverage: float) -> str:
    """The sentence code.search carries below the ready threshold; "" at or
    above it."""
    from server.code.app.index.bootstrap import is_searchable

    if is_searchable(coverage):
        return ""
    return f"lexical only until embeddings finish ({int(coverage * 100)}% embedded)"


async def embedding_coverage_note(repo: CodeRepo, org: str, ns: str) -> str:
    """The note "lexical only until embeddings finish (41% embedded)" while the
    namespace's vector leg covers less than the ready threshold of its chunks, ""
    otherwise. Fail-open to "": a note must never sink a served answer. For an entry
    another Loom instance indexes it comes from the counts its last shipment published,
    in the call's state read after its index reads ("" before that read)."""
    if shipments.external(org, ns):
        rnd = shipments.current(org)
        state = rnd.after.get(ns) if rnd is not None else None
        return _shipped_coverage_note(state)
    hit = _COVERAGE_NOTE_CACHE.get((org, ns))
    if hit is None:
        hit = await _coverage_note(repo, org, ns)
        _COVERAGE_NOTE_CACHE.put((org, ns), hit)
    if hit[1]:  # each answer served from a failed read names it
        degradations.partial("code_index", "coverage_note_unread", hit[1])
    return hit[0]


def _shipped_coverage_note(state: IndexState | None) -> str:
    """The note from the published `table_counts` row in `state`; "" without one."""
    from server.code.app.index_status import coverage_fields
    from server.code.store.index import parse_shared_counts

    counts = parse_shared_counts((state or {}).get("table_counts"))
    if counts is None:
        return ""
    return coverage_note_text(float(coverage_fields(counts)["embedding_coverage"]))


async def _coverage_note(repo: CodeRepo, org: str, ns: str) -> tuple[str, str]:
    note = ""
    try:
        from server.code.app.index_status import _counts_max_age_s, coverage_fields
        from server.code.store.index import counts_fingerprint

        state = await repo.all_state(org, ns)
        counts = await repo.table_counts(
            org,
            ns,
            fingerprint=counts_fingerprint(state),
            max_age_s=_counts_max_age_s(state),
            shared_state=state.get("table_counts"),
        )
        note = coverage_note_text(float(coverage_fields(counts)["embedding_coverage"]))
    except Exception as e:  # noqa: BLE001 — the note is advisory
        logger.debug("code coverage note unavailable for %s/%s: %s", org, ns, e)
        return note, caller_text(e)
    return note, ""


async def index_as_of(
    repo: CodeRepo, org: str, ns: str, *, since: ShipmentWatch | None = None
) -> dict[str, Any]:
    """Provenance + freshness block for conversational responses: which
    branch/commit the index reflects, when it got there, how many merged
    commits it trails the fetched tip by (`lag_commits`, -1 unknown), one
    `stale` bool an agent can gate on before trusting a hit, and `status`
    (fresh | behind | stale | unknown) — the freshness envelope in one word.
    Cached answers are hash-verified against THIS state on every hit, so
    'current as of git_head' is truthful for them too. Served from a 30 s
    per-namespace cache. Fail-open: provenance must never sink a served
    answer.

    An entry another Loom instance indexes is built, uncached, from the call's newest
    state read (`server.code.app.shipments`), and is stale while a shipment is half
    applied or, with `since`, when one was applied after that earlier read."""
    if not shipments.external(org, ns):
        return await _local_as_of(repo, org, ns)
    try:
        if since is not None and since.unread:
            return {}  # noted where the state was read
        rnd = shipments.current(org)
        if rnd is not None and rnd.covers(ns):
            state = rnd.latest(ns)
            if state is None:
                return {}  # noted where the read failed
        else:
            with sequential_reads():
                state = await repo.all_state(org, ns)
        return _shipped_as_of(org, ns, state, since)
    except Exception as err:  # noqa: BLE001 — unknown freshness, not an error
        _as_of_unread(org, ns, err)
        return {}


def _shipped_as_of(
    org: str, ns: str, state: IndexState, since: ShipmentWatch | None
) -> dict[str, Any]:
    """The block of an entry another Loom instance indexes, from its state rows alone:
    no mirror is read, and its lag is the one its last shipment carried."""
    from server.code.domain.index.repos import repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    now = shipments.watch_of(state)
    unfinished = now.unfinished or (since is not None and since.moved(now))
    head = state.get("git_head") or {}
    commit = str(head.get("value") or "")
    if not commit and not now.unfinished:
        return {}
    lag = -1 if now.unfinished or cfg is None else _published_lag(state, cfg, commit)
    stale = unfinished or lag > settings.code_stale_after_commits
    updated = head.get("updated_at")
    block: dict[str, Any] = {
        "branch": cfg.git_branch if cfg else "",
        "commit": commit,
        "indexed_at": updated.isoformat() if isinstance(updated, datetime) else "",
        "lag_commits": lag,
        "stale": stale,
        "status": "stale" if unfinished else freshness_status(lag, stale),
    }
    if unfinished:
        block["stale_reason"] = shipments.SHIPMENT_UNFINISHED
    if failing := failing_tiers(state, cfg, ingest_lag=lag):
        block["failing_tiers"] = failing
    set_code_span_attributes(lag_commits=lag, stale=stale)
    return block


async def _local_as_of(repo: CodeRepo, org: str, ns: str) -> dict[str, Any]:
    """`index_as_of` of an entry this deployment indexes: cached 30 s per namespace."""
    generation = _AS_OF_CACHE.generation
    hit = _AS_OF_CACHE.get((org, ns))
    if hit is not None:
        block = dict(hit[0])
        if hit[1]:  # each answer served from a failed lag read names it
            degradations.partial("git_mirror", "lag_unknown", hit[1])
        if block:
            set_code_span_attributes(lag_commits=block["lag_commits"], stale=block["stale"])
        return block
    try:
        state = await repo.all_state(org, ns)
        head = state.get("git_head") or {}
        commit = str(head.get("value") or "")
        if not commit:
            return {}
        from server.code.app.index.mirrors import present_dir
        from server.code.domain.index.repos import repo_for_namespace

        cfg = repo_for_namespace(org, ns)
        updated = head.get("updated_at")
        lag_failure = ""
        if cfg is None:
            lag = -1
        elif await present_dir(cfg):
            lag, lag_failure = await _lag_commits_cached(cfg, commit)
            if lag_failure:
                degradations.partial("git_mirror", "lag_unknown", lag_failure)
        else:
            lag = _published_lag(state, cfg, commit)
        fetched = (state.get("clone_head") or {}).get("updated_at")
        unfetched = mirror_fetch_overdue(fetched, indexed_at=updated)
        stale = lag > settings.code_stale_after_commits or unfetched
        # Freshness on the span wherever as_of is emitted (search, ask, grep):
        # "was the index stale when it served this" joins latency and quality.
        set_code_span_attributes(lag_commits=lag, stale=stale)
        block = {
            "branch": cfg.git_branch if cfg else "",
            "commit": commit,
            "indexed_at": updated.isoformat() if updated is not None else "",
            "lag_commits": lag,
            "stale": stale,
            "status": freshness_status(lag, stale),
        }
        if unfetched:  # the lag above is against a stale mirror
            block["stale_reason"] = "mirror_not_fetched"
            block["fetched_at"] = fetched.isoformat() if isinstance(fetched, datetime) else ""
        if failing := failing_tiers(state, cfg, ingest_lag=lag):
            # A failing tier stops moving: what it answers may trail the head, and why.
            block["failing_tiers"] = failing
        # An ingest or refresh may have invalidated this head during the read.
        _AS_OF_CACHE.put((org, ns), (block, lag_failure), generation=generation)
        return dict(block)
    except Exception as err:  # noqa: BLE001 — unknown freshness, not an error
        _as_of_unread(org, ns, err)
        return {}


def _as_of_unread(org: str, ns: str, err: Exception) -> None:
    """Note a freshness read that failed, and log it once per namespace per 30 s."""
    # The note names only a non-Loom error's type; this line keeps its ClickHouse code
    # or SQLSTATE.
    # Where diagnostics are not public the line is dropped: it keeps no key.
    if public_diagnostics() and (org, ns) not in _AS_OF_UNREAD_LOGGED:
        _AS_OF_UNREAD_LOGGED.put((org, ns), True)
        logger.warning("code index freshness of %s/%s unread: %s", org, ns, error_summary(err))
    degradations.partial("code_index", "as_of_unread", err)


@dataclass
class AsOfAcross:
    """An answer's `as_of` block, made by `after` once the answer's reads of index rows
    are done. `watch` is the state of an entry another Loom instance indexes as read
    before those reads; None for an entry indexed here. `others`: further namespaces the
    answer reads (`also`). Made by `start` (`as_of_watch`)."""

    repo: CodeRepo
    org: str
    ns: str
    watch: ShipmentWatch | None
    others: list[str] = field(default_factory=list, compare=False)
    # an entry indexed here: its block, started beside the answer's reads
    _early: asyncio.Future[dict[str, Any]] | None = field(
        default=None, init=False, compare=False, repr=False
    )
    _early_generation: int | None = field(default=None, init=False, compare=False, repr=False)
    # the sequential-reads flag as the read-your-writes window found it; None when the
    # window is not open
    _window: bool | None = field(default=None, init=False, compare=False, repr=False)
    _made: dict[str, Any] | None = field(default=None, init=False, compare=False, repr=False)

    @classmethod
    async def start(cls, repo: CodeRepo, org: str, ns: str, *, beside: bool = False) -> AsOfAcross:
        """Call before an answer's first read of index rows, and await `after()` on the
        result once its last read is done. For an entry another Loom instance indexes this
        reads its state (once per call). `beside`: for an entry indexed here, start the
        block now, beside the answer's reads; it is cached 30 s, never raises, and stops
        when the task that started it ends first (`_beside`)."""
        rnd = await shipments.begin(repo, org, [ns])
        if rnd is None or not rnd.covers(ns):
            across = cls(repo, org, ns, None)
            if beside:
                across._early_generation = _AS_OF_CACHE.generation
                across._early = _beside(index_as_of(repo, org, ns))
            return across
        across = cls(repo, org, ns, rnd.watch(ns))
        if rnd.recent(ns):
            across._window = sequential_reads_var.get()
            sequential_reads_var.set(True)
        return across

    @property
    def applied(self) -> str | None:
        """The shipment applied last before the answer's reads; None for an entry indexed
        here. What outlives the call (a memo, a pool) is kept under it, since a complete
        snapshot of the head's own commit leaves the head where it was."""
        return self.watch.applied if self.watch is not None else None

    @property
    def applied_after(self) -> str | None:
        """The shipment applied last by the call's newest state read."""
        if self.watch is None:
            return None
        rnd = shipments.current(self.org)
        state = rnd.latest(self.ns) if rnd is not None else None
        return shipments.watch_of(state).applied if state is not None else self.applied

    async def also(self, ns: str) -> None:
        """Read the state of another namespace the answer reads, before its rows are read;
        `after` then marks the block stale when a shipment was applied to it."""
        if ns == self.ns or ns in self.others or not shipments.external(self.org, ns):
            return
        await shipments.begin(self.repo, self.org, [ns])
        self.others.append(ns)

    def end_window(self) -> None:
        """Turn the read-your-writes window off, as `after` does: for an answer that ends
        without a block."""
        if self._window is not None:
            sequential_reads_var.set(self._window)
            self._window = None

    async def after(self, *, settled: bool = False, one_build: bool = False) -> dict[str, Any]:
        """The block, made once: one state read of this namespace and the `also` ones,
        unless a fan-out reads them itself (`shipments.Round.reads_after`). `settled`: the
        answer has read no index row since the call's last state read (a build at one head
        reads the state after its rows, `at_stable_head`), so the block is made from that
        read; a namespace not read after yet is still read. `one_build`: the answer serves
        one build at one head and no row read before it, so the block is judged from the
        read that build started from, which a retry moves on; otherwise from the call's
        first read."""
        if self._made is None:
            self._made = await self._make(settled, one_build)
        return dict(self._made)

    async def _make(self, settled: bool, one_build: bool) -> dict[str, Any]:
        self.end_window()
        rnd = shipments.current(self.org)
        pending = [
            ns
            for ns in (self.ns, *self.others)
            if rnd is not None and rnd.covers(ns) and not (settled and ns in rnd.after)
        ]
        if rnd is not None and pending and rnd.reads_after():
            await rnd.settle(pending)
        if self.watch is not None:
            since = self.watch
            if one_build and rnd is not None and rnd.covers(self.ns):
                since = rnd.watch(self.ns)  # a retried build drops its attempt's rows
            block = await index_as_of(self.repo, self.org, self.ns, since=since)
        elif self._early is not None:
            block = await self._early
            # The cached head can expire or change while the answer is being read.
            live = _AS_OF_CACHE.get((self.org, self.ns))
            # An empty read before the first publication leaves no cache entry.
            if live is None:
                changed = bool(block) or self._early_generation != _AS_OF_CACHE.generation
            else:
                changed = block != live[0]
            if changed:
                block = await index_as_of(self.repo, self.org, self.ns)
        else:
            block = await index_as_of(self.repo, self.org, self.ns)
        if not block or rnd is None:
            return block
        for ns in self.others:
            since, later = rnd.watch(ns), shipments.watch_of(rnd.latest(ns))
            if since.unread or later.unread:
                return {}  # noted where the state was read
            if since.moved(later):
                block["stale"], block["stale_reason"] = True, shipments.SHIPMENT_UNFINISHED
                block["status"] = "stale"
        return block


# What every answer calls before its first read of index rows.
as_of_watch = AsOfAcross.start


def _beside(block: Coroutine[Any, Any, dict[str, Any]]) -> asyncio.Future[dict[str, Any]]:
    """`block` run beside the current task, and cancelled when that task ends first: the
    answer it was started for was cut, failed, or returned without it."""
    early = asyncio.ensure_future(block)
    task = asyncio.current_task()
    if task is None:
        return early

    def stop(_task: object) -> None:
        early.cancel()

    task.add_done_callback(stop)
    early.add_done_callback(lambda _early: task.remove_done_callback(stop))
    return early


async def fan_out_blocks(
    rnd: shipments.Round | None, namespaces: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """A fan-out's state read after its members' reads, in one statement, and the block
    of each externally indexed member made from it. {} without such members."""
    shipped = [ns for ns in namespaces if rnd is not None and rnd.covers(ns)]
    if rnd is None or not shipped:
        return {}
    await rnd.settle(shipped)
    return {ns: await index_as_of(rnd.repo, rnd.org, ns, since=rnd.watch(ns)) for ns in shipped}


def rebased_as_of(provisional: dict[str, Any], block: dict[str, Any]) -> dict[str, Any]:
    """A fan-out member's block from the fan-out's read after (`block`), keeping the memo
    replay fields of the block the member made (`provisional`)."""
    out = dict(block)
    if "memo_commit" in provisional:
        memo = str(provisional.get("memo_commit") or "")
        out["memo_commit"], out["memo_age_s"] = memo, provisional.get("memo_age_s", 0)
        out["memo_stale"] = bool(memo and out.get("commit") and memo != out.get("commit"))
    return out


def failing_tiers(
    state: IndexState, cfg: RepoConfig | None, *, ingest_lag: int = -1
) -> list[dict[str, Any]]:
    """The entry's failing tiers from their health records: tier, kind, failing_since, the
    failed passes in a row, the fix, and for a tier with a watermark how many commits
    that watermark trails the fetched tip by: `ingest_lag` (the block's own count) for the
    parser tier, the published count for a compiler tier; -1 unknown. A tier switched off
    on Lite is left out (`switched_off_tiers`)."""
    from server.code.app.index.tier_health import switched_off_tiers
    from server.code.app.index_status import published_clone_head, published_lags
    from server.code.domain.index import tier_health

    tip = published_clone_head(state, cfg.git_branch) if cfg else ""
    off = switched_off_tiers()
    out: list[dict[str, Any]] = []
    for tier, health in tier_health.from_state(state).items():
        if not health.failing or tier in off:
            continue
        row: dict[str, Any] = {
            "tier": tier,
            "kind": health.kind,
            "failing_since": health.failing_since,
            "failed_passes": health.failed_passes,
            "fix": health.fix,
        }
        if tier == "ingest":
            row["lag_commits"] = ingest_lag
        elif key := tier_health.WATERMARK_FOR_TIER.get(tier):
            mark = str((state.get(key) or {}).get("value") or "")
            row["lag_commits"] = published_lags(state, {key: mark}, tip)[key] if mark else -1
        out.append(row)
    return out


def fetch_freshness(
    fetched_at: Any, now: datetime | None = None, *, indexed_at: Any = None, external: bool = False
) -> tuple[str, bool]:
    """The mirror's last fetch as ISO-8601 UTC ('' when the `clone_head` row is missing)
    and whether it is overdue by `mirror_fetch_overdue`'s rule: what `code.index_status`
    and `code.repos` carry so a client's freshness verdict sees a stalled mirror. For an
    entry another Loom instance indexes (`external`) the time is when its last shipment
    was applied, and it is never overdue."""
    overdue = mirror_fetch_overdue(fetched_at, now, indexed_at=indexed_at, external=external)
    if not isinstance(fetched_at, datetime):
        return "", overdue
    ts = fetched_at if fetched_at.tzinfo else fetched_at.replace(tzinfo=UTC)
    return ts.isoformat(), overdue


def mirror_fetch_overdue(
    fetched_at: Any, now: datetime | None = None, *, indexed_at: Any = None, external: bool = False
) -> bool:
    """The entry's mirror has not fetched for longer than
    `code_fetch_stale_after_seconds`. `fetched_at` is the `clone_head` row's `updated_at`
    (UTC, naive from ClickHouse). Every pass that fetches writes that row, so an entry
    without it has an index no pass ever fetched for (a backfill with no poller and no
    `code.refresh`): `indexed_at`, the `git_head` row's `updated_at`, stands in as the
    last moment the mirror is known to have matched its remote. With neither there is no
    index to be stale.

    Never for an entry another Loom instance indexes (`external`): this deployment keeps
    no mirror of it and fetches nothing, and a quiet repository ships nothing. Such an
    index is stale by how far the remote tip was ahead at its last shipment."""
    if external:
        return False
    limit = int(settings.code_fetch_stale_after_seconds)
    at = fetched_at if isinstance(fetched_at, datetime) else indexed_at
    if limit <= 0 or not isinstance(at, datetime):
        return False
    ts = at if at.tzinfo else at.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - ts).total_seconds() > limit


# (git_dir, branch, git_head) -> (lag, failed read's text or ""). One rev-list per
# minute per repo instead of one subprocess per search call.
_LAG_CACHE: TtlCache[tuple[str, str, str], tuple[int, str]] = TtlCache(
    60.0, name="code.lag", maxsize=64
)


def _published_lag(state: Any, cfg: Any, git_head: str) -> int:
    """A host without the mirror has no clone to count with: the lag another process
    published for this same index head and clone tip, else -1 (unknown). An entry
    another Loom instance indexes has the lag its last shipment carried (`published_lags`)."""
    from server.code.app.index_status import published_clone_head, published_lags
    from server.code.domain.index.repos import externally_indexed

    tip = published_clone_head(state, cfg.git_branch)
    marks = {"git_head": git_head}
    return published_lags(state, marks, tip, shipped=externally_indexed(cfg))["git_head"]


async def _lag_commits_cached(cfg: Any, git_head: str) -> tuple[int, str]:
    """(lag, the failed read's text or ""); `index_as_of` names a failure on each
    answer it serves from one."""
    from server.code.app.index import gitrepo

    key = (cfg.git_dir, cfg.git_branch, git_head)
    hit = _LAG_CACHE.get(key)
    if hit is None:
        try:
            tip = await gitrepo.head_sha(cfg.git_dir, cfg.git_branch)
            hit = (await gitrepo.commit_count_between(cfg.git_dir, git_head, tip), "")
        except Exception as e:  # noqa: BLE001 — clone unreadable here: unknown, not stale
            from server.code.app.index_status import _commit_missing

            # A head the clone does not hold yet is unknown, not a failed read.
            missing = await _commit_missing(gitrepo, cfg.git_dir, (git_head,))
            hit = (-1, "" if missing else caller_text(e))
        _LAG_CACHE.put(key, hit)
    return hit


def path_coverage(cfg: RepoConfig | None, path_prefix: str) -> tuple[bool, tuple[str, ...]]:
    """Is `path_prefix` inside (or an ancestor of) the indexed path prefixes?
    Returns (covered, indexed_prefixes). Empty prefix == whole index ==
    covered; an ancestor such as "src" of "src/" is covered too (the index
    simply holds more than was asked for)."""
    prefixes = tuple(cfg.path_prefixes) if cfg is not None else ()
    p = repo_relative(path_prefix or "")
    if not p or not prefixes:
        return True, prefixes
    p_slash = p if p.endswith("/") else p + "/"
    for pre in prefixes:
        if p_slash.startswith(pre) or pre.startswith(p_slash):
            return True, prefixes
    return False, prefixes


def schedule_code_trace(
    *,
    org: str,
    ns: str,
    op: str,
    query: str,
    route: str,
    returned_ids: list[str],
    returned_paths: list[str],
    returned_scores: list[float],
    top_k: int,
    tokens_returned: int,
    abstain: bool,
    retrieval_risk: str,
    embedding_model: str,
    started_monotonic: float,
    trace_run_id: str,
    consumer: str = "",
    agent: str = "-",
    user_id: str = "-",
    returned_via: list[str] | None = None,
    lexical_ranks: list[int] | None = None,
    vector_ranks: list[int] | None = None,
    chunks_matched: int = 0,
    path_prefix: str = "",
    verdict: str = "",
    stage_ms: dict[str, int] | None = None,
    reason: str = "",
    args: dict[str, Any] | None = None,
    error_code: str = "",
    error_text: str = "",
    as_of: dict[str, Any] | None = None,
) -> None:
    """Fire-and-forget insert into loom.code_search_trace (async_insert, never on the
    read path's latency).

    The row is decidable after the fact: `as_of_commit` / `lag_commits` are the index's
    git_head and its lag behind the fetched tip when the op answered, read off the 30 s
    per-namespace `index_as_of` cache INSIDE the write task, never on the request path
    (`as_of` passes a block the handler already holds; `{}` skips the read, for rows that
    name no index). `reason` is why a structural answer is empty beyond `verdict`
    (verify's claim reason, impact's and callers' epistemic causes). `args` is the argument
    set that changes the answer (`answer_args`), stored as compact JSON of at most
    `ARGS_JSON_CAP` bytes; path-shaped values become counts on a restricted namespace.
    `error_code` / `error_text` mark a request that failed (the 422 path writes one through
    `schedule_code_trace_validation_failure`), the text bounded and redacted the same way
    as `agent_events.args.error`.

    `stage_ms` is the op's stage wall: whole milliseconds per stage, the same numbers the
    response carries as `retrieval_work.stage_ms_<stage>`, so "why was THIS call slow" is
    answered from the row; `{}` when the op keeps no wall.

    `verdict` names why a structural op's answer is empty (`no_indexed_paths` /
    `no_seeds_in_hunks` / `no_static_callers` are answers; `not_covered` / `no_match` are
    the abstains), '' when rows were returned. `consumer` falls back to the request's
    resolved consumer (the request ContextVar: the explicit tag, else the token's subject
    class) so a caller that omits the field is attributable in this ledger the way it is
    in `agent_events`.

    chunks_matched / path_prefix are what code.grep's chunk statement returned before the
    line filter and the scope it ran under: abstain=1 with chunks_matched=0 is the
    statement finding nothing INSIDE path_prefix ('' = the whole namespace), the shape a
    recount over the same scope can call wrong. Other ops leave both at their defaults.

    returned_via / lexical_ranks / vector_ranks are aligned with returned_ids: which leg
    found each served unit and where each leg ranked it.

    The row carries the OTel trace/span ids of the request it describes and the span
    carries `loom.code.trace_run_id`, so a HyperDX waterfall and a code_search_trace row
    resolve to each other from either side.

    The session, client, actor and origin are the request's (`code_call_identity`), read
    here, on the request path, before the deferred write."""
    otel_trace_id, otel_span_id = current_otel_ids()
    set_code_span_attributes(trace_run_id=trace_run_id)
    if not settings.code_trace_log_enabled:
        return
    ident = code_call_identity()

    # A read of a restricted namespace stores the query's digest and no returned paths /
    # scope; ids, scores and counts stay so the ledger still measures the plane.
    redacted = 0
    from server.identity.app.namespace_classification import is_restricted_cached

    if is_restricted_cached(org, ns):
        from server.identity.app.restricted_access import digest_text

        query = digest_text(query)
        returned_paths = []
        path_prefix = ""
        redacted = 1

    row = {
        "org": org,
        "namespace": ns,
        "agent": agent or "-",
        "user_id": user_id or "-",
        "op": op,
        "query": query[:2000],
        "route": route,
        "returned_ids": returned_ids[:50],
        "returned_paths": returned_paths[:50],
        "returned_scores": [round(s, 4) for s in returned_scores[:50]],
        "top_k": top_k,
        "result_count": len(returned_ids),
        "tokens_returned": tokens_returned,
        "abstain": 1 if abstain else 0,
        "retrieval_risk": retrieval_risk,
        "embedding_model": embedding_model,
        "latency_ms": int((time.monotonic() - started_monotonic) * 1000),
        "trace_run_id": trace_run_id,
        "consumer": consumer or current_consumer(),
        "otel_trace_id": otel_trace_id,
        "otel_span_id": otel_span_id,
        "returned_via": [str(v)[:16] for v in (returned_via or [])[:50]],
        "lexical_ranks": [max(0, min(int(r), 65535)) for r in (lexical_ranks or [])[:50]],
        "vector_ranks": [max(0, min(int(r), 65535)) for r in (vector_ranks or [])[:50]],
        "chunks_matched": max(0, min(int(chunks_matched or 0), 4_294_967_295)),
        "path_prefix": str(path_prefix or "")[:1000],
        "verdict": str(verdict or "")[:32],
        "redacted": redacted,
        "stage_ms": {
            str(k)[:32]: max(0, min(int(v), 4_294_967_295)) for k, v in (stage_ms or {}).items()
        },
        "reason": str(reason or "")[:64],
        "args_json": bounded_args_json(args, redacted=bool(redacted)),
        "error_code": str(error_code or "")[:32],
        "error_text": bounded_error_text(error_text),
        **{c: getattr(ident, c) for c in _TRACE_IDENTITY_COLS},
    }
    if as_of is not None:
        row.update(as_of_columns(as_of))

    async def _write() -> None:
        try:
            if "as_of_commit" not in row:
                # The row is telemetry, not the answer: its read must not add to `degraded`.
                with degradations.scoped():
                    row.update(as_of_columns(await _trace_as_of(org, ns)))
            from server.core import write_deadline
            from server.core.ch import get_client

            cols = TRACE_COLUMNS
            # The driver's insert skips CHClient's deadline check, so it is made here.
            write_deadline.check("a code search trace insert")
            await get_client().client.insert(
                "loom.code_search_trace",
                [[row[c] for c in cols]],
                column_names=cols,
                settings={"async_insert": 1, "wait_for_async_insert": 0},
            )
        except Exception as e:  # noqa: BLE001 — telemetry must never fail a request
            logger.debug("code trace write failed: %s", e)

    loop = asyncio.get_running_loop()
    # The set holds only live tasks of the running loop. A task whose loop is
    # gone (a test's asyncio.run() closing with the write still pending, an
    # unawaited call in a sync test) can never complete or be discarded by its
    # callback, and a later gather of the set from a new loop raises "future
    # belongs to a different loop" (random-order unit suite).
    for stale in [t for t in _TRACE_TASKS if t.done() or t.get_loop() is not loop]:
        _TRACE_TASKS.discard(stale)
    task = create_deferred_task(_write())
    _TRACE_TASKS.add(task)
    task.add_done_callback(_TRACE_TASKS.discard)


_TRACE_COLS = [
    "org",
    "namespace",
    "agent",
    "user_id",
    "op",
    "query",
    "route",
    "returned_ids",
    "returned_paths",
    "returned_scores",
    "top_k",
    "result_count",
    "tokens_returned",
    "abstain",
    "retrieval_risk",
    "embedding_model",
    "latency_ms",
    "trace_run_id",
    "consumer",
    "otel_trace_id",
    "otel_span_id",
]
# What code.grep's chunk statement returned and the scope it ran under.
_TRACE_GREP_COLS = ["chunks_matched", "path_prefix"]
# Why a structural op's answer is empty.
_TRACE_VERDICT_COLS = ["verdict"]
# Per-hit provenance aligned with returned_ids.
_TRACE_VIA_COLS = ["returned_via", "lexical_ranks", "vector_ranks"]
# The row was written for a restricted namespace (query digested, paths
# and scope dropped).
_TRACE_RESTRICTED_COLS = ["redacted"]
# The op's stage wall, whole ms per stage.
_TRACE_STAGE_COLS = ["stage_ms"]
# The index commit the op answered from and its lag, the abstain reason,
# the answer-changing arguments, the error.
_TRACE_DECIDABLE_COLS = [
    "as_of_commit",
    "lag_commits",
    "reason",
    "args_json",
    "error_code",
    "error_text",
]
# Who made the call: the `CallIdentity` fields, stamped from the request.
_TRACE_IDENTITY_COLS = ["session_id", "client", "actor", "origin"]
# Every column the insert sends, in order.
TRACE_COLUMNS: list[str] = (
    _TRACE_COLS
    + _TRACE_GREP_COLS
    + _TRACE_VERDICT_COLS
    + _TRACE_VIA_COLS
    + _TRACE_RESTRICTED_COLS
    + _TRACE_STAGE_COLS
    + _TRACE_DECIDABLE_COLS
    + _TRACE_IDENTITY_COLS
)


# ---------------------------------------------------------------------------
# The columns that make a trace row decidable after the fact.
# ---------------------------------------------------------------------------

# `args_json` bound: the argument set is a handful of scalars and short
# lists; a body that does not fit is trimmed largest-value-first, never cut
# mid-JSON, so `JSONExtract*` on the column always parses.
ARGS_JSON_CAP = 1024
# List arguments the row stores as a count: their entries are ids or paths
# the answer already carries (returned_ids / returned_paths), not knobs.
_COUNTED_LIST_ARGS = frozenset({"exclude_unit_ids", "files", "exclude_authors", "namespaces"})
# Path-shaped arguments: dropped to their count on a restricted namespace (those rows
# store no paths).
_PATH_ARGS = frozenset({"path_globs", "exclude_globs", "files", "path_prefix", "track_path"})
_ARG_STR_CAP = 200
_ARG_LIST_CAP = 20


def answer_args(inp: Any, *names: str, **extra: Any) -> dict[str, Any]:
    """The argument set that changes an op's answer, read off its validated
    input: `names` are attributes to copy (None, '' and [] = unset, dropped;
    a list of ids/paths in `_COUNTED_LIST_ARGS` becomes `<name>_n`), `extra`
    are effective values the handler resolved (a default the request left
    to the server). Bounded per value; never raises."""
    out: dict[str, Any] = {}
    for name in names:
        try:
            v = getattr(inp, name, None) if not isinstance(inp, dict) else inp.get(name)
        except Exception:  # noqa: BLE001 — trace args are best-effort
            continue
        if v is None or v == "" or (isinstance(v, (list, tuple, set)) and not v):
            continue
        if isinstance(v, (list, tuple, set)):
            if name in _COUNTED_LIST_ARGS:
                out[f"{name}_n"] = len(v)
            else:
                out[name] = [str(x)[:_ARG_STR_CAP] for x in list(v)[:_ARG_LIST_CAP]]
        elif isinstance(v, (bool, int, float)):
            out[name] = v
        else:
            out[name] = str(v)[:_ARG_STR_CAP]
    for k, v in extra.items():
        if v is not None:
            out[k] = v
    return out


def bounded_args_json(args: dict[str, Any] | None, *, redacted: bool = False) -> str:
    """`args` as compact, key-sorted JSON of at most ARGS_JSON_CAP bytes:
    '' for none; path-shaped values reduced to counts when `redacted`; an
    oversized body drops its largest values first and says so with
    `"_trimmed": n`. Always valid JSON or ''; never raises."""
    if not args:
        return ""
    import json

    try:
        body = dict(args)
        if redacted:
            for k in [k for k in body if k in _PATH_ARGS]:
                v = body.pop(k)
                body[f"{k}_n"] = len(v) if isinstance(v, (list, tuple)) else (1 if v else 0)
        text = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
        trimmed = 0
        while len(text.encode("utf-8")) > ARGS_JSON_CAP and body:
            biggest = max(body, key=lambda k: len(json.dumps(body[k], default=str)))
            body.pop(biggest)
            trimmed += 1
            body["_trimmed"] = trimmed
            text = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
        return text if len(text.encode("utf-8")) <= ARGS_JSON_CAP else ""
    except Exception:  # noqa: BLE001 — a ledger column never fails a request
        return ""


def bounded_error_text(text: str) -> str:
    """The trace row's `error_text`: first line, quoted spans redacted, at most 200
    characters, the same bound as `agent_events.args.error`, so the two ledgers agree."""
    if not text:
        return ""
    from server.observability.event_args import bounded_error

    return bounded_error(str(text))[1]


def as_of_columns(block: dict[str, Any] | None) -> dict[str, Any]:
    """`{as_of_commit, lag_commits}` from an `index_as_of` block; the unknown
    row ('' / -1) when the block is empty or malformed."""
    try:
        commit = str((block or {}).get("commit") or "")[:64]
        lag = int((block or {}).get("lag_commits", -1))
    except Exception:  # noqa: BLE001 — the unknown row
        commit, lag = "", -1
    return {"as_of_commit": commit, "lag_commits": max(-1, min(lag, 2_147_483_647))}


async def _trace_as_of(org: str, ns: str) -> dict[str, Any]:
    """The index's as_of block for a trace row, from the 30 s per-namespace
    cache (`index_as_of`); one point read per namespace per 30 s at most,
    inside the write task. Fail-open to the unknown block. An entry another Loom instance
    indexes reads nothing here: its block comes from the call's state reads, if any."""
    try:
        from server.code.store.index import CodeRepo

        if shipments.external(org, ns):
            rnd = shipments.current(org)
            if rnd is None or not rnd.covers(ns):
                return {}
        return await index_as_of(CodeRepo(), org, ns)
    except Exception:  # noqa: BLE001 — the unknown block
        return {}


# Body keys a 422 row copies into args_json: the knobs the validation could
# have refused, as the caller sent them (bounded by answer_args).
_VALIDATION_ARG_KEYS = (
    "mode",
    "regex",
    "case_sensitive",
    "path_globs",
    "exclude_globs",
    "langs",
    "exclude_unit_ids",
    "include_ambiguous",
    "depth",
    "top_k",
    "limit",
    "max_nodes",
    "kind",
    "per_hop_limit",
    "offset",
    "files",
    "summary_only",
    "path_prefix",
    "at_commit",
)


def schedule_code_trace_validation_failure(
    op_name: str, row_args: dict[str, Any], errors: list[dict[str, Any]], filed: dict[str, str]
) -> None:
    """The 422 path's trace row: a code.* request pydantic refused leaves a row with
    `error_code = VALIDATION_FAILED`, the failing field in `error_text`, and the knobs it
    sent in `args_json`, so a request retried unchanged is diagnosable from the ledger.
    The query is stored as its digest (the request was never authorized). `filed` is the
    identity the refusal's ledger row is filed under and `row_args` the arguments that
    row is built from (the transport's `ledger_arguments`), never the call's own body:
    the trace names the org, namespace, agent and user the ledger row names, whole, and
    holds no argument of a call that row holds none of. Never raises."""
    if not str(op_name).startswith("code.") or not isinstance(row_args, dict):
        return
    from server.auth import tenancy

    # Refused before the org was checked: on a cell, no row for an org it does not hold.
    if not tenancy.attributable(filed["org"]):
        return
    try:
        from server.identity.app.restricted_access import digest_text
        from server.observability.consumer import explicit_consumer
        from server.observability.event_args import validation_error_text

        query = str(
            row_args.get("query")
            or row_args.get("pattern")
            or row_args.get("name")
            or row_args.get("symbol_id")
            or row_args.get("subject")
            or ""
        )
        diff = row_args.get("diff")
        extra = {"diff_bytes": len(diff)} if isinstance(diff, str) and diff else {}
        schedule_code_trace(
            org=filed["org"],
            ns=filed["namespace"],
            op=str(op_name),
            query=digest_text(query) if query else "",
            route="validation_failed",
            returned_ids=[],
            returned_paths=[],
            returned_scores=[],
            top_k=0,
            tokens_returned=0,
            abstain=True,
            retrieval_risk="error",
            embedding_model="",
            started_monotonic=time.monotonic(),
            trace_run_id=new_trace_run_id(),
            consumer=explicit_consumer(row_args),
            agent=filed["agent"],
            user_id=filed["user_id"],
            args=answer_args(row_args, *_VALIDATION_ARG_KEYS, **extra),
            error_code="VALIDATION_FAILED",
            error_text=validation_error_text(errors),
            as_of={},
        )
    except Exception:
        logger.debug("code trace 422 row not written", exc_info=True)


class UnitProvenance(TypedDict):
    returned_via: list[str]
    lexical_ranks: list[int]
    vector_ranks: list[int]


def unit_provenance(units: list[Any]) -> UnitProvenance:
    """The three aligned provenance arrays for a served unit list — typed so
    `**unit_provenance(...)` binds exactly these keywords of
    `schedule_code_trace`."""
    return {
        "returned_via": [str(getattr(u, "via", "") or "") for u in units],
        "lexical_ranks": [int(getattr(u, "lexical_rank", 0) or 0) for u in units],
        "vector_ranks": [int(getattr(u, "vector_rank", 0) or 0) for u in units],
    }


# ---------------------------------------------------------------------------
# Shunt counters. The plugin's loom-code-shunt hook reports its decisions via
# code.outcome (actions shunt_hit / shunt_pass, tokens_saved); the table row
# is the durable counter, and these OTel counters put the same numbers next
# to latency in the metrics store. Instruments are created lazily on the
# global MeterProvider otel.py installs (a no-op meter when metrics are off)
# so this stays out of metrics.py's init path. Attributes: decision only.
# ---------------------------------------------------------------------------

_SHUNT_COUNTER: Any = None
_SHUNT_TOKENS_COUNTER: Any = None


def record_code_shunt(
    *,
    decision: str,
    count: int,
    tokens_saved: int,
    reason: str = "",
) -> None:
    """Add to `loom.code.shunt` (attrs decision=hit|pass, reason = the pass reason from
    the fixed vocabulary or '') and `loom.code.shunt_tokens_saved` (hit: kept out; pass:
    let in). Never raises."""
    global _SHUNT_COUNTER, _SHUNT_TOKENS_COUNTER
    try:
        from opentelemetry import metrics as _metrics

        if _SHUNT_COUNTER is None:
            meter = _metrics.get_meter("loom.code")
            _SHUNT_COUNTER = meter.create_counter(
                name="loom.code.shunt",
                description="loom-code-shunt hook decisions, by decision (hit|pass)",
                unit="1",
            )
            _SHUNT_TOKENS_COUNTER = meter.create_counter(
                name="loom.code.shunt_tokens_saved",
                description="Estimated tokens the shunt kept out of the model's context",
                unit="1",
            )
        attrs = {
            "decision": decision if decision in ("hit", "pass") else "other",
            "reason": (reason or "")[:32],  # closed set: SHUNT_PASS_REASONS | unattributed | ''
        }
        _SHUNT_COUNTER.add(max(1, int(count)), attributes=attrs)
        if tokens_saved > 0:
            _SHUNT_TOKENS_COUNTER.add(int(tokens_saved), attributes=attrs)
    except Exception:  # noqa: BLE001 — metrics never fail an op
        pass


def reset_shunt_counters_for_tests() -> None:
    global _SHUNT_COUNTER, _SHUNT_TOKENS_COUNTER, _OUTCOME_COUNTER
    _SHUNT_COUNTER = _SHUNT_TOKENS_COUNTER = _OUTCOME_COUNTER = None


_OUTCOME_COUNTER: Any = None


def record_code_outcome(*, action: str, reason: str) -> None:
    """Add to `loom.code.outcome` (attrs action = the retrieval outcome, reason = the
    fell_back_grep / ignored reason from OUTCOME_REASONS or ''). The table row stays the
    durable counter. Never raises."""
    global _OUTCOME_COUNTER
    try:
        from opentelemetry import metrics as _metrics

        if _OUTCOME_COUNTER is None:
            _OUTCOME_COUNTER = _metrics.get_meter("loom.code").create_counter(
                name="loom.code.outcome",
                description="code.outcome retrieval outcomes, by action and reason",
                unit="1",
            )
        _OUTCOME_COUNTER.add(
            1,
            attributes={
                "action": (action or "")[:32],
                "reason": (reason or "")[:32],  # closed set: OUTCOME_REASONS | ''
            },
        )
    except Exception:  # noqa: BLE001 — metrics never fail an op
        pass


_OVERLAY_COUNTER: Any = None


def record_code_overlay(*, kind: str, outcome: str) -> None:
    """Add to `loom.code.overlay` (attrs kind = pr | working, outcome = hit, answered from a
    kept parse; built; partial, built with a changed file left on its index rows; refused, a
    working tree of another repository). Never raises."""
    global _OVERLAY_COUNTER
    try:
        from opentelemetry import metrics as _metrics

        if _OVERLAY_COUNTER is None:
            _OVERLAY_COUNTER = _metrics.get_meter("loom.code").create_counter(
                name="loom.code.overlay",
                description="Changed files read over the code index, by kind and outcome",
                unit="1",
            )
        _OVERLAY_COUNTER.add(1, attributes={"kind": kind, "outcome": outcome})
    except Exception:  # noqa: BLE001 — metrics never fail an op
        pass


_HOOK_EVENTS_COUNTER: Any = None


def record_hook_events(
    client: str, *, decisions: Mapping[str, int], dropped: Mapping[str, int]
) -> None:
    """Add to `loom.code.hook_events` the events one `code.hook_events` call stored, by
    decision, and those it dropped, as decision `dropped` with the dropped reason. Every
    attribute comes from a closed set: `client` a hook client id or `unknown`, `decision`
    one of DECISIONS or `dropped`, `reason` one of DROPPED_REASONS or ''. The table row
    stays the durable counter. Never raises."""
    global _HOOK_EVENTS_COUNTER
    try:
        from opentelemetry import metrics as _metrics

        if _HOOK_EVENTS_COUNTER is None:
            _HOOK_EVENTS_COUNTER = _metrics.get_meter("loom.code").create_counter(
                name="loom.code.hook_events",
                description="Code hook events posted, by client, decision and dropped reason",
                unit="1",
            )
        counts = [((d, ""), n) for d, n in decisions.items()]
        counts += [(("dropped", r), n) for r, n in dropped.items()]
        for (decision, reason), n in counts:
            attrs = {"client": client, "decision": decision, "reason": reason}
            _HOOK_EVENTS_COUNTER.add(n, attributes=attrs)
    except Exception:  # noqa: BLE001 — metrics never fail an op
        pass


_CONNECTIONS_COUNTER: Any = None


def record_code_connection(client: str, binding: str) -> None:
    """Add one to `loom.code.connections`: an MCP connection that lists code tools, by
    `client` (a `CallIdentity.client`) and `binding`, where its code reads that name no
    namespace are sent: `bound` (the repository the connection names, whether or not the
    caller may read it), `defaulted` (the one repository its caller reads, or the
    deployment's default, which a connection that says nothing of where it works takes only
    where its caller reads it) or `refused`. Never raises."""
    global _CONNECTIONS_COUNTER
    try:
        from opentelemetry import metrics as _metrics

        if _CONNECTIONS_COUNTER is None:
            _CONNECTIONS_COUNTER = _metrics.get_meter("loom.code").create_counter(
                name="loom.code.connections",
                description="MCP connections that list code tools, by client and binding",
                unit="1",
            )
        _CONNECTIONS_COUNTER.add(1, attributes={"client": client, "binding": binding})
    except Exception:  # noqa: BLE001 — metrics never fail a handshake
        pass


_ASK_CACHE_COUNTERS: dict[str, Any] = {}


def cache_outcome_label(cache: str) -> str:
    """The bounded label of a code.ask cache outcome: `reused_from:<ns>`
    counts as `reused`."""
    return "reused" if (cache or "").startswith("reused_from:") else (cache or "miss")[:16]


def record_code_ask_cache(*, cache: str, saved_ms: int = 0, saved_usd: float = 0.0) -> None:
    """Add to `loom.code.ask_cache` (attr outcome = hit | miss | stale | guarded |
    key_mismatch | negative | reused | bypassed) and, on a served entry, to
    `loom.code.ask_cache_saved_ms` / `loom.code.ask_cache_saved_usd`: the stored synthesis
    wall and cost the hit did not pay. Never raises."""
    try:
        from opentelemetry import metrics as _metrics

        if not _ASK_CACHE_COUNTERS:
            meter = _metrics.get_meter("loom.code")
            _ASK_CACHE_COUNTERS["outcome"] = meter.create_counter(
                name="loom.code.ask_cache",
                description="code.ask answer-cache outcomes, by outcome",
                unit="1",
            )
            _ASK_CACHE_COUNTERS["ms"] = meter.create_counter(
                name="loom.code.ask_cache_saved_ms",
                description="synthesis wall a served code.ask cache entry saved",
                unit="ms",
            )
            _ASK_CACHE_COUNTERS["usd"] = meter.create_counter(
                name="loom.code.ask_cache_saved_usd",
                description="synthesis cost a served code.ask cache entry saved",
                unit="USD",
            )
        attrs = {"outcome": cache_outcome_label(cache)}
        _ASK_CACHE_COUNTERS["outcome"].add(1, attributes=attrs)
        if saved_ms > 0:
            _ASK_CACHE_COUNTERS["ms"].add(int(saved_ms), attributes=attrs)
        if saved_usd > 0:
            _ASK_CACHE_COUNTERS["usd"].add(float(saved_usd), attributes=attrs)
    except Exception:  # noqa: BLE001 — metrics never fail an op
        pass
