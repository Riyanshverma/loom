"""Per-(namespace, op-class) token bucket rate limiter.

A draw that names no namespace (a session end, a handshake, a lookup, a poll, an
observation) draws a `Slot` in the namespace's place: a bucket of one kind of call and
one caller, in a tier of its own that no namespace's name can reach.

Configured caps target the deployment-wide rate; each replica's bucket refills at
`configured rate / replicas`, where replicas is the hosts with a live serving
`loom.instances` row (`replica_count()`), floored at LOOM_REPLICA_COUNT, and keeps the
configured capacity (`_scale_for_replicas`).

Within one replica the web workers share one table: a
memory-mapped file under /tmp holds the buckets for every process of a
`uvicorn --workers N` server, so a keep-alive client pinned to one worker
sees the whole per-replica rate, not 1/N of it. When the table cannot be
opened, or the server runs one worker, buckets live in this process and
the rate is divided by the worker count too;
`/v1/health` reports which (`ratelimit.backend`).

Bucket fill is per host on purpose: it refills in seconds, and a ClickHouse
round trip per request is the wrong trade. The admin overrides are the
deployment's and live in loom.runtime_overrides (`adopt`).
"""

from __future__ import annotations

import contextvars
import functools
import json
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from server.core import bot_quota, limiter_errors
from server.core.bot_quota import BOT_TIERS, DAY_S, BotQuota, BotTier
from server.core.errors import RateLimitedError, error_kind
from server.core.limiter_errors import PersonRead
from server.settings import settings

if TYPE_CHECKING:
    from server.core.ratelimit_shared import SharedBucketStore

log = logging.getLogger("loom.ratelimit")

# Op-class resolution: ops sharing a class share a token bucket. Derived from
# the dotted prefix (total coverage by construction); overrides catch ops the
# prefix rule would misfile.
_OP_CLASS_OVERRIDES: dict[str, str] = {
    # A read; the prefix rule would file it under the write-shaped add bucket.
    "knowledge.search": "knowledge.search",
    # A read too, and a scan of up to four datasets: its own bucket, so searches and
    # queries never spend each other's budget.
    "knowledge.query": "knowledge.query",
    # Cheap high-volume telemetry — rides the big memory bucket, not the
    # read-shaped code bucket.
    "code.outcome": "memory",
    # One call embeds and conflict-checks up to 200 items: its own bucket, sized like
    # knowledge.add, so an import never spends the namespace's memory budget.
    "memory.import": "memory.import",
    # Up to a statement's time cap of ClickHouse each: its own bucket, so analysis
    # never spends the budget of the ops filed under default.
    "insights.query": "insights.query",
    # One call runs up to live_query_max_calls statements on other databases: its own
    # bucket, so live reads never spend the budget of the ops filed under default.
    "live.query": "live.query",
    # One model-backed answer each, its tool calls a handful of reads: its own bucket,
    # so answers never spend the budget of the ops filed under default.
    "assistant.ask": "assistant.ask",
    # A read, but one call reads up to 50 documents and holds the interpreter for the
    # compared form of up to 2 MiB of text: its own bucket, which is the request's
    # namespace's whatever its references name, so checks never spend the budget of the
    # namespace's other knowledge reads.
    "knowledge.citations.check": "knowledge.citations.check",
    # One call can queue a mutation that rewrites every part of `loom.skills` holding a
    # row of the skill, and a part holds every org's skills: its own bucket, sized by
    # that rewrite and not by the request.
    "skill.delete": "skill.delete",
    # A worker subject's reads (its poll for a turn, a page of what its source holds, a
    # renewal of its turn's upstream share) and its writes (an upload, a commit, a page of
    # a source's users and groups): their own buckets, so a fleet of workers never spends
    # a namespace's knowledge.add budget, and a poll storm never refuses a commit.
    "knowledge.source.worker.claim": "source.worker.poll",
    "knowledge.source.worker.stored": "source.worker.poll",
    "knowledge.source.worker.renew": "source.worker.poll",
    "knowledge.source.worker.put": "source.worker.write",
    "knowledge.source.worker.put_batch": "source.worker.write",
    "knowledge.source.worker.commit": "source.worker.write",
    "knowledge.source.worker.put_identities": "source.worker.write",
    # A client's reports of its run's live state: their own bucket, so reports never
    # spend the budget of the ops filed under default (the run's own begin and close
    # among them), and a report storm stops at its own limit.
    "run.progress": "run.progress",
    # An ontology file's plan and apply parse a document of up to 2 MiB (about 0.6 s of
    # libyaml holding the interpreter at the bound) and check every term it names: their
    # own bucket, so a CI run and an admin's review never spend the namespace's other
    # budgets, and a parse storm stops at its own limit.
    "namespace.plan_ontology": "ontology.file",
    "namespace.apply_ontology": "ontology.file",
}

# Exact-key memory reads: one primary-key lookup each, and the shape an agent that uses loom
# as a key-value store issues in bursts (hundreds of `memory.get` a minute beside a couple
# of `memory.set`). They draw from their own bucket so a read storm never spends the budget
# the namespace's writes and searches need, and a write burst never refuses a read.
# `memory.list` (pages a store) and `memory.search` (an embedding call plus two legs) stay
# in `memory`: neither is one lookup.
_EXACT_KEY_READS: frozenset[str] = frozenset(
    {
        "memory.get",
        "memory.bulk_get",
        "memory.history",
        "memory.lineage",
        "memory.provenance",
        "memory.related",
        "memory.backlinks",
        "working_memory.get",
        "working_memory.render",
    }
)

# Knowledge reads other than search, query and a citation check: a document, a listing, a
# job's status. A dashboard page or an agent polling an ingest issues several in a row,
# which the write-shaped knowledge.add bucket (burst 10) would refuse, and a read burst
# would then refuse the namespace's next write. knowledge.inspect,
# knowledge.schema_checks.list and knowledge.dedup_list stay in knowledge.add: each reads
# the whole namespace (knowledge.dedup_list groups every live document, and on request
# every live chunk, by content hash), so the tight bucket bounds it. knowledge.grep stays
# there too: it scans the text of the documents of the namespaces it names. Every op named
# here is `read_only` except twelve that change nothing and read above the viewer floor:
# the three knowledge.suites reads, knowledge.gaps.list, knowledge.query_history.list,
# knowledge.source.worker_profiles, knowledge.source.push_status,
# knowledge.source.worker_assign_preview and knowledge.access.explain, which an admin
# asks of one person after another (admin); knowledge.corrections.get and
# knowledge.corrections.list (writer); and knowledge.source.worker_resources (writer),
# where a person pages and searches an account several times in a row, and the worker
# channel's four slots bound each call. With the preview here, a dialog that previews
# before each save leaves the bucket the assignment itself draws on full.
_KNOWLEDGE_READS: frozenset[str] = frozenset(
    {
        "knowledge.access.explain",
        "knowledge.catalog",
        "knowledge.composite.list",
        "knowledge.corrections.get",
        "knowledge.corrections.list",
        "knowledge.covering",
        "knowledge.dataset_get",
        "knowledge.formats",
        "knowledge.gaps.list",
        "knowledge.get",
        "knowledge.ingest_status",
        "knowledge.list",
        "knowledge.outline",
        "knowledge.query_history.list",
        "knowledge.reads",
        "knowledge.reports.get",
        "knowledge.reports.list",
        "knowledge.schema_checks.get",
        "knowledge.source.inspect",
        "knowledge.source.list",
        "knowledge.source.live",
        "knowledge.source.locate",
        "knowledge.source.parse_links",
        "knowledge.source.push_status",
        "knowledge.source.worker_accounts",
        "knowledge.source.worker_assign_preview",
        "knowledge.source.worker_capabilities",
        "knowledge.source.worker_profiles",
        "knowledge.source.worker_resources",
        "knowledge.suites.get",
        "knowledge.suites.list",
        "knowledge.suites.results",
        "knowledge.vector_search_status",
    }
)


def op_class_for(op_name: str) -> str:
    """Resolve an operation to its rate-limit bucket class (total coverage)."""
    override = _OP_CLASS_OVERRIDES.get(op_name)
    if override is not None:
        return override
    if op_name in _EXACT_KEY_READS:
        return "memory.read"
    if op_name in _KNOWLEDGE_READS:
        return "knowledge.read"
    prefix = op_name.split(".", 1)[0]
    if prefix in ("memory", "conversation"):
        return "memory"
    if prefix == "knowledge":
        return "knowledge.add"
    if prefix == "code":
        return "code"
    return "default"


@dataclass
class Limit:
    """A token-bucket configuration: `capacity` burst, refilled at `rate` tokens/sec."""

    capacity: float
    rate: float  # tokens per second


# Per-namespace defaults: burst capacity, sustained rate (tokens per second).
DEFAULT_LIMITS: dict[str, Limit] = {
    "memory": Limit(capacity=100, rate=17),  # 1000/min sustained
    # Exact-key reads: ~3000/min sustained, burst 300. The
    # observed peak was 761 gets in one minute from one agent; a get is one
    # primary-key read, so the cap is bounded by fairness, not by cost.
    "memory.read": Limit(capacity=300, rate=50),
    "knowledge.search": Limit(capacity=20, rate=3),  # ~200/min
    "knowledge.query": Limit(capacity=20, rate=3),  # ~200/min
    "knowledge.add": Limit(capacity=10, rate=2),  # ~100/min (embedding is downstream-limited)
    "knowledge.read": Limit(capacity=50, rate=10),  # ~600/min, as default: no embedding call
    # Sized by the interpreter time of a call at its bounds, not by its statements, so
    # that one caller at the sustained rate holds the interpreter for well under half of
    # each second: the compared form of the 2 MiB one call may read took about 0.2 s in
    # bench/knowledge_citations_cost.py, a fifth of each second at this rate. One call
    # carries up to 50 citations.
    "knowledge.citations.check": Limit(capacity=10, rate=1),  # ~60/min
    "memory.import": Limit(capacity=10, rate=2),  # each call up to 200 embedded items
    # Read-shaped code-intelligence ops; agents burst on session start.
    "code": Limit(capacity=60, rate=10),  # ~600/min
    # One SQL statement per call, each up to the analysis time cap.
    "insights.query": Limit(capacity=20, rate=3),  # ~180/min
    # Up to live_query_max_calls legs per call, each sending up to three upstream
    # statements (an ad hoc query's plan, estimate and run) plus a kill at its deadline
    # or a retry, each bounded by its live source's limits and the target's own quota.
    "live.query": Limit(capacity=20, rate=3),  # ~180/min
    # One answer per call, each held to the assistant's budget share and its
    # per-process limit; the bucket bounds a burst of asks before those apply.
    "assistant.ask": Limit(capacity=10, rate=1),  # ~60/min
    # One mutation per delete. The burst covers an administrator who removes several
    # revisions in a row; the sustained rate keeps queued rewrites of the table apart.
    "skill.delete": Limit(capacity=10, rate=1 / 60),  # 1/min
    # One worker subject's polls: an agent's draw on its own namespace, any other
    # subject's on a slot of its own. A claim skips the gate's namespace check, so its
    # handler draws these buckets, not the transport; a fleet shares the org's
    # (`DEFAULT_ORG_LIMITS`).
    "source.worker.poll": Limit(capacity=20, rate=2),
    # A turn commits a checkpoint every few seconds at most and ends within its bound.
    "source.worker.write": Limit(capacity=40, rate=0.5),
    # Two point reads and one batched insert each: a namespace's clients may send 50 a
    # second, about five reports a minute from each of 600 sessions. The org's bucket,
    # three times that, stays under the 250 a second one replica served, and 500 a second
    # ran out of its ClickHouse connections (docs/architecture/run-coordination.md).
    "run.progress": Limit(capacity=100, rate=50),
    # A review is a plan, a re-plan and an apply (2 to 4 tokens), so two admins and a CI
    # run fit the burst; one parse every 5 s sustained keeps a 2 MiB file's parse to about
    # an eighth of a replica's second per namespace.
    "ontology.file": Limit(capacity=12, rate=1 / 5),
    "default": Limit(capacity=50, rate=10),
}

# Per-org defaults: 3× the per-namespace caps — bounds total fan-out so a
# tenant with many namespaces can't sustain N× a single namespace's baseline.
DEFAULT_ORG_LIMITS: dict[str, Limit] = {
    op_class: Limit(capacity=lim.capacity * 3, rate=lim.rate * 3)
    for op_class, lim in DEFAULT_LIMITS.items()
}
# One org is a fleet of worker subjects spread over many namespace buckets: its buckets
# are sized by the fleet, not by three namespaces. 40 polls a second serve 24,000
# workers that each poll every ten minutes.
DEFAULT_ORG_LIMITS["source.worker.poll"] = Limit(capacity=200, rate=40)
DEFAULT_ORG_LIMITS["source.worker.write"] = Limit(capacity=200, rate=20)

# A `skill.delete` queues a rewrite of the one table that holds every org's skills and
# answers before the rewrite runs, so no in-flight cap bounds a burst of them: each
# replica's copy of its buckets divides the capacity as well as the rate.
_DIVIDED_CAPACITY = frozenset({"skill.delete"})

# Per-actor tier: one verified token subject cannot spend a
# namespace's whole budget on its own. Keyed per (namespace, actor, op-class)
# — a service token that legitimately spans many namespaces keeps a budget in
# each — and sized as a FRACTION of that namespace's limit
# (LOOM_RATELIMIT_ACTOR_FRACTION). The default fraction is 1.0, which means
# the tier is neutral: no actor bucket is created, headers and 429s are
# byte-identical to the two-tier limiter. An operator who wants a guarantee
# that a second credential always has budget sets it to 0.6 (or lower). A
# memory-extraction attack needs only a few dozen prompts, so a rate limit is
# not the control — the exposure ledger
# and the read scope are — but the tier is what makes one credential's sweep
# legible next to its peers' traffic. Explicit set_actor_limit overrides
# always create a bucket, whatever the fraction.


def actor_fraction() -> float:
    try:
        frac = float(settings.ratelimit_actor_fraction)
    except Exception:  # noqa: BLE001 — an unusable fraction falls back to the neutral tier
        return 1.0
    return frac if frac > 0 else 1.0


def subject_fraction() -> float:
    """LOOM_RATELIMIT_SUBJECT_FRACTION: a credential's share of its org's bucket."""
    return float(settings.ratelimit_subject_fraction)


def caller_org(auth: Any) -> str | None:
    """The org a verified token acts in, or None for none or a wildcard-org token (`*`)."""
    org = str(getattr(auth, "org", "") or "").strip() if auth is not None else ""
    return org if org and org != "*" else None


def caller_credential(auth: Any) -> str | None:
    """The credential a call's subject bucket is keyed on: a delegation token's bot
    (`act`), the end-user issuer (`impersonated_by`) when there is one, else the bearer's
    subject. None with no token, and for a trusted caller (`LOOM_TRUSTED_CALLERS`)."""
    if auth is None:
        return None
    credential = str(
        getattr(auth, "act", "")
        or getattr(auth, "impersonated_by", "")
        or getattr(auth, "subject", "")
        or ""
    )
    if not credential or credential in settings.trusted_callers_set:
        return None
    return credential


@dataclass(frozen=True, slots=True)
class Slot:
    """What a draw that names no namespace passes `Limiter.check` in the namespace's
    place: one kind of call (`kind`, a literal at its one call site) and its caller, the
    verified token's org claim and subject (both '' where the draw has no caller, or no
    token). A request cannot name one: the limiter picks the tier from the type and never
    from a text, so no namespace's name builds a slot's key and no slot spends a
    namespace's bucket. A slot is sized at the namespace default of its draw's op class:
    no override sizes it and it has no setting of its own, and the replica share and a
    carved-out class's fraction apply as to a namespace's bucket. It has no actor
    share."""

    kind: str
    org_claim: str = ""
    subject: str = ""

    def key(self, org: str, op_class: str) -> tuple[str, ...]:
        """The slot's bucket key in `org`, the org its draw is charged in: the one form
        the per-process map and the host-shared table both build theirs from."""
        return (org, self.kind, self.org_claim, self.subject, op_class)


def caller_slot(kind: str, auth: Any) -> Slot:
    """The slot of `kind` of a verified token's caller: its org claim and its subject,
    whatever end user it is pinned to. The callers with no token share one."""
    if auth is None:
        return Slot(kind)
    return Slot(kind, str(getattr(auth, "org", "") or ""), str(getattr(auth, "subject", "") or ""))


# Trust-domain tier: the agents of one workload trust (`sa:<trust>:<agent>`) are a fleet
# that polls and writes from as many namespaces as it has agents, so the namespace tier
# bounds one agent and the org's bucket is the only one the fleet shares. For the two
# worker classes the org's limit is therefore divided, in equal parts, among the trust
# domains of the org that made an attempt in the last GROUP_ACTIVE_SECONDS: one domain's
# fleet cannot take the part of another's. A domain alone in its org has the whole
# limit, in a bucket drawn only together with the org's, so it is admitted as an org
# with no such tier admits it. The callers name the group from the verified token
# (`server.auth.agents.trust_of`); an empty group, no org and every other class draw
# no such bucket.
GROUP_CLASSES: frozenset[str] = frozenset({"source.worker.poll", "source.worker.write"})
# Long enough that a domain between two polls of a turn stays counted, short enough
# that a finished import returns its share within a minute.
GROUP_ACTIVE_SECONDS = 60.0  # not a setting: the share has no control but the org's limit

# Cap to prevent unbounded growth from misbehaving tenants. Past it the least recently
# used bucket goes first.
MAX_BUCKETS = 10_000


def _lru_get[V](buckets: dict[tuple[str, ...], V], key: tuple[str, ...]) -> V | None:
    """The bucket (or other entry) at `key`, moved to the end of the eviction order."""
    bucket = buckets.pop(key, None)
    if bucket is not None:
        buckets[key] = bucket
    return bucket


def _lru_put[V](buckets: dict[tuple[str, ...], V], key: tuple[str, ...], bucket: V) -> None:
    """Store a new entry, evicting the least recently used one at MAX_BUCKETS."""
    if len(buckets) >= MAX_BUCKETS:
        buckets.pop(next(iter(buckets)))
    buckets[key] = bucket


# Traffic classes. `production` and `interactive` draw from
# the base bucket of every tier — the key the two-tier limiter always used and
# the one the operator's caps (`admin/ratelimit.set`, the defaults) bound — so
# a request that carries no class (a direct caller, a test) and a request
# from an unregistered namespace (interactive) pay the base cap; a class is
# never a way around a configured cap. Only `bench` is
# carved out: its own bucket, keyed with the class, sized as
# LOOM_RATELIMIT_CLASS_FRACTIONS["bench"] of the base cap (absent = 1.0). A
# bench sweep that empties its bucket has touched nothing production draws
# from; production's share is reserved by construction, not by arithmetic.
CARVED_CLASSES: frozenset[str] = frozenset({"bench"})
_CLASS_FRACTIONS_RAW: str | None = None
_CLASS_FRACTIONS: dict[str, float] = {}


def class_fractions() -> dict[str, float]:
    """`ratelimit_class_fractions` parsed; re-parsed only when the raw string
    changes. A malformed map is logged once and read as empty (every class
    at the base cap) — a bad override must not take the limiter down."""
    global _CLASS_FRACTIONS_RAW, _CLASS_FRACTIONS
    raw = str(settings.ratelimit_class_fractions)
    if raw == _CLASS_FRACTIONS_RAW:
        return _CLASS_FRACTIONS
    parsed: dict[str, float] = {}
    if raw.strip():
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("not a JSON object")
            for cls, value in obj.items():
                frac = float(value)
                if not frac > 0:
                    raise ValueError(f"{cls!r}: fraction must be > 0, got {value!r}")
                parsed[str(cls).strip().lower()] = frac
        except (ValueError, TypeError) as exc:
            log.warning("LOOM_RATELIMIT_CLASS_FRACTIONS ignored: %s", exc)
            parsed = {}
    _CLASS_FRACTIONS_RAW = raw
    _CLASS_FRACTIONS = parsed
    return parsed


def bucket_class(traffic_class: str | None) -> str:
    """The class component of a bucket key: the class for a carved-out class
    (`bench`), '' for every other — production, interactive and an
    unclassified check all draw from the base bucket."""
    cls = str(traffic_class or "").strip().lower()
    return cls if cls in CARVED_CLASSES else ""


def _scale_for_class(limit: Limit, traffic_class: str) -> Limit:
    """A carved-out class's bucket: the base limit × its fraction, the
    capacity floored at one token so a tiny fraction still admits a request."""
    cls = bucket_class(traffic_class)
    if not cls:
        return limit
    frac = class_fractions().get(cls, 1.0)
    if frac == 1.0:
        return limit
    return Limit(capacity=max(1.0, limit.capacity * frac), rate=limit.rate * frac)


def _scale_for_replicas(
    base: Limit, op_class: str, *, shared: bool = False, divide_capacity: bool = False
) -> Limit:
    """Divide a deployment-wide rate by the processes that hold separate copies
    of the bucket: replicas × web workers with per-process buckets, replicas
    alone when the workers share one table.

    Each copy keeps the configured capacity: requests reach the copies at random,
    and a divided burst would refuse a caller inside its rate. A class in
    `_DIVIDED_CAPACITY`, or `divide_capacity`, divides the capacity too, never
    under one token.
    """
    n = effective_divisor(shared=shared)
    if n == 1:
        return base
    capacity = base.capacity
    if divide_capacity or op_class in _DIVIDED_CAPACITY:
        capacity = max(1.0, capacity / n)
    return Limit(capacity=capacity, rate=base.rate / n)


class TokenBucket:
    __slots__ = ("_clock", "capacity", "last_refill", "limit_of", "rate", "tokens")

    def __init__(
        self,
        limit: Limit,
        *,
        clock: Callable[[], float] = time.monotonic,
        limit_of: Callable[[], Limit | None] | None = None,
    ) -> None:
        # `clock` is injectable for tests. MUST be monotonic: refill math
        # assumes elapsed >= 0; a backward jump leaks tokens.
        self._clock = clock
        # What the bucket's limit is now: asked again when the replica count moves.
        self.limit_of = limit_of
        self.capacity = limit.capacity
        self.rate = limit.rate
        self.tokens = limit.capacity  # start full
        self.last_refill = clock()

    def _refill(self) -> None:
        now = self._clock()
        elapsed = now - self.last_refill
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
        self.last_refill = now

    def try_acquire(self, cost: float = 1.0) -> bool:
        self._refill()
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False

    def give_back(self, cost: float = 1.0) -> None:
        self._refill()
        self.tokens = min(self.capacity, self.tokens + cost)

    def seconds_until_available(self, cost: float = 1.0) -> float:
        self._refill()
        if self.tokens >= cost:
            return 0.0
        return (cost - self.tokens) / max(self.rate, 1e-9)


# The bucket that refused a call, as a 429 names it in `detail.tier`: a namespace's, a
# slot's (a draw that names no namespace), the org's, an actor's within a namespace, a
# credential's subject, an agent's trust domain's share of the org's, or a bot's own rate
# or rolling daily requests (`server.core.bot_quota`).
RateTier = Literal[
    "namespace",
    "slot",
    "org",
    "actor",
    "subject",
    "trust_domain",
    "bot_rate",
    "bot_daily_requests",
]
# A shared-table key's first component (`_shared_key`), and the tier each names.
_KeyPrefix = Literal[
    "ns", "slot", "org", "actor", "subject", "group", "bot_rate", "bot_daily_requests", "named"
]
_KEY_TIERS: dict[_KeyPrefix, RateTier] = {
    "ns": "namespace",
    "slot": "slot",
    "org": "org",
    "actor": "actor",
    "subject": "subject",
    "group": "trust_domain",
    "bot_rate": "bot_rate",
    "bot_daily_requests": "bot_daily_requests",
    # A handler's own limit on one caller (`Limiter.check_named`).
    "named": "subject",
}


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a rate-limit check, rich enough to populate X-RateLimit-* headers."""

    allowed: bool
    retry_after_s: float  # 0.0 if allowed
    limit: float  # bucket capacity
    remaining: float  # tokens left after acquire (or before refusal)
    reset_s: float  # seconds until bucket is full again
    tier: RateTier | None = None  # the bucket that refused; None when allowed


def replica_count() -> int:
    """Replicas sharing the deployment-wide cap: the hosts with a live serving
    instance row (`server.core.instances`), never fewer than LOOM_REPLICA_COUNT, and
    that setting alone while the rows are unread or stale."""
    from server.core.instances import live_hosts
    from server.settings import settings as _s

    floor = max(1, int(_s.replica_count))
    live = live_hosts()
    return floor if live is None else max(floor, live)


def effective_replicas() -> int:
    """Processes sharing the deployment-wide cap: replicas × uvicorn workers
    per replica. Each process with its own buckets refills at the configured
    rate / this."""
    from server.settings import settings as _s

    return replica_count() * max(1, int(_s.web_workers))


def effective_divisor(*, shared: bool) -> int:
    """What one bucket's rate is divided by: the replica count when the
    replica's workers share a table, every process otherwise."""
    return replica_count() if shared else effective_replicas()


def _resize(buckets: dict[tuple[str, ...], TokenBucket]) -> None:
    """Size each live bucket to the limit its key has now, keeping its fill."""
    for b in buckets.values():
        limit = b.limit_of() if b.limit_of is not None else None
        if limit is not None:
            b.capacity, b.rate = limit.capacity, limit.rate
            b.tokens = min(b.tokens, b.capacity)


def _shared_key(prefix: _KeyPrefix, *parts: str, cls: str) -> str:
    """A bucket's key in the host-shared table: its tier's prefix, its parts, then the
    carved-out traffic class when there is one."""
    return "\0".join((prefix, *parts, cls) if cls else (prefix, *parts))


def _wants_table(mode: str, workers: int) -> bool:
    """Whether LOOM_RATELIMIT_SHARED puts this server's buckets in a shared table."""
    return mode == "on" or (mode == "auto" and workers > 1)


class Limiter:
    """Two-tier in-process registry: per-namespace AND per-org buckets.

    A request must pass BOTH buckets:
      - the namespace bucket bounds one tenant's namespace
      - the org bucket bounds the tenant's collective fan-out across all
        their namespaces

    The more restrictive of the two determines `allowed` and `retry_after_s`.
    Headers reflect the bottleneck bucket so the client sees what's
    actually limiting them.

    Lookup precedence for either tier:
      1. Override (per-namespace or per-org).
      2. Class default in DEFAULT_LIMITS / DEFAULT_ORG_LIMITS.
      3. `*_LIMITS["default"]`.

    A draw that names no namespace passes a `Slot` in the namespace's place: its
    bucket is the caller's own, in a tier of its own, at the namespace tier's class
    default with no override, and the org bucket is drawn with it as with a namespace's.

    Overrides survive `reset()`; admin policy outlives test hygiene.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        # Forwarded to every TokenBucket so a test can drive check() off one clock.
        self._clock = clock
        # Bucket keys are (org, namespace, op_class) for the namespace tier,
        # (org, namespace, actor, op_class) for the actor tier and
        # (org, op_class) for the org tier — plus the traffic class as a
        # trailing element for the non-production classes, so a bench sweep
        # never touches production's bucket.
        self._ns_buckets: dict[tuple[str, ...], TokenBucket] = {}
        # `Slot.key`: (org, kind, org claim, subject, op_class). A map of its own, so
        # no namespace's name is a key of it.
        self._slot_buckets: dict[tuple[str, ...], TokenBucket] = {}
        self._org_buckets: dict[tuple[str, ...], TokenBucket] = {}
        self._ns_overrides: dict[tuple[str, str], Limit] = {}
        self._org_overrides: dict[tuple[str, str], Limit] = {}
        self._actor_buckets: dict[tuple[str, ...], TokenBucket] = {}
        self._actor_overrides: dict[tuple[str, str, str], Limit] = {}
        # (org or '*', credential, op_class): the credential's share of its org's bucket.
        self._subject_buckets: dict[tuple[str, ...], TokenBucket] = {}
        # (org, group, op_class): a trust domain's share of its org's bucket.
        self._group_buckets: dict[tuple[str, ...], TokenBucket] = {}
        # (org, bot) -> the bot's own quota (`ratelimit.subject`), and (org, bot, tier) ->
        # its buckets, drawn in every op class and traffic class alike.
        self._bot_quotas: dict[tuple[str, str], BotQuota] = {}
        self._bot_buckets: dict[tuple[str, ...], TokenBucket] = {}
        # (org, key): a handler's own limit, keyed as the handler names it (`check_named`).
        self._named_buckets: dict[tuple[str, ...], TokenBucket] = {}
        # (org, op_class), keyed as the buckets are -> group -> when the group last made
        # an attempt, on the limiter's clock. This process's own record under both
        # backends, rebuilt from traffic: it sizes a share and admits nothing by itself.
        self._group_seen: dict[tuple[str, ...], dict[str, float]] = {}
        # Override rows already warned about (skipped or raised), said once per row.
        self._warned_rows: set[tuple[str, tuple[str, ...], str]] = set()
        # Host-shared table. Resolved lazily from settings on
        # first use and re-resolved when the governing settings change, so a
        # test that flips them gets the backend it asked for.
        self._shared: SharedBucketStore | None = None
        self._shared_key: tuple[object, ...] | None = None
        self._shared_reason: str = "not resolved yet"
        # The divisor this process's buckets were sized with; a change in the
        # live replica count resizes them (`_follow_divisor`).
        self._divisor = 0
        # The subject fraction the subject buckets were sized at (`_follow_subject_fraction`).
        self._subject_fraction = 0.0

    # -- backend selection ---------------------------------

    def _store(self) -> SharedBucketStore | None:
        """The host-shared table, chosen once per setting: a table that cannot be
        opened leaves this process on its own buckets until a restart (the
        overrides, unlike the buckets, look for their directory again)."""
        mode = str(settings.ratelimit_shared)
        path = str(settings.ratelimit_shared_path)
        slots = int(settings.ratelimit_shared_slots)
        workers = max(1, int(settings.web_workers))
        key = (mode, path, slots, workers)
        if key == self._shared_key:
            return self._shared
        if self._shared is not None:
            try:
                self._shared.close()
            except Exception:  # noqa: BLE001 — closing the old table never blocks reopening
                pass
            self._shared = None
        self._shared_key = key
        if not _wants_table(mode, workers):
            self._shared_reason = (
                "off by LOOM_RATELIMIT_SHARED" if mode == "off" else "single web worker"
            )
            return None
        try:
            # The shared table also needs POSIX locks at import time.
            from server.core.ratelimit_shared import SharedBucketStore as _Store
            from server.core.ratelimit_shared import default_path

            target = path or default_path()
            self._shared = _Store(target, slots, clock=self._clock)
        except Exception as e:  # noqa: BLE001 — fall back, say so in health
            # `/v1/health` shows the reason without a token: the error's kind.
            log.warning(
                "rate limiter: the shared table is unavailable: %s: %s", type(e).__name__, e
            )
            self._shared_reason = f"shared table unavailable ({error_kind(e)}); per-process buckets"
            return None
        self._shared_reason = "shared table"  # `/v1/health` shows it: no host path
        return self._shared

    # -- overrides kept in loom.runtime_overrides --------------------------

    def adopt(self, snapshot: dict[str, dict[tuple[str, ...], Any]]) -> None:
        """Take the deployment's namespace, org and bot overrides (a
        `runtime_overrides.load()` snapshot) and resize the live buckets whose
        limit changed. A bot quota keyed other than (org, bot), or that
        `bot_quota.parse_quota` refuses, is warned about once and leaves the bot to the
        defaults."""
        from server.core import runtime_overrides as ro

        def warn_once(kind: str, k: tuple[str, ...], v: Any, note: str) -> None:
            row = (kind, k, repr(v))
            if row not in self._warned_rows:
                self._warned_rows.add(row)
                log.warning("rate limiter: override %s %s (%r): %s", kind, k, v, note)

        def limits(kind: str) -> dict[tuple[str, str], Limit]:
            out: dict[tuple[str, str], Limit] = {}
            for k, v in snapshot.get(kind, {}).items():
                try:
                    lim = Limit(float(v["capacity"]), float(v["rate"]))
                    usable = len(k) == 2 and lim.capacity > 0 and lim.rate >= 0
                except (KeyError, TypeError, ValueError):
                    usable = False
                if not usable:
                    warn_once(kind, k, v, "unusable; skipped")
                    continue
                if lim.capacity < 1:
                    # A call costs one token, so a smaller bucket would refuse every call.
                    # An N-1 replica, or an earlier release, can store one; it applies at
                    # one token so the row still throttles.
                    warn_once(kind, k, v, "capacity below the one token a call costs; raised to 1")
                    lim = Limit(1.0, lim.rate)
                out[(k[0], k[1])] = lim
            return out

        ns, org = limits(ro.RATELIMIT_NAMESPACE), limits(ro.RATELIMIT_ORG)
        for key, lim in ns.items():
            if self._ns_overrides.get(key) != lim:
                self._apply_override(self._ns_buckets, key, lim, skip=1)
        for key, lim in org.items():
            if self._org_overrides.get(key) != lim:
                self._apply_override(self._org_buckets, key, lim)
        for key in self._ns_overrides.keys() - ns.keys():
            self._restore_default(self._ns_buckets, key, DEFAULT_LIMITS, skip=1)
        for key in self._org_overrides.keys() - org.keys():
            self._restore_default(self._org_buckets, key, DEFAULT_ORG_LIMITS)
        changed = org != self._org_overrides
        self._ns_overrides, self._org_overrides = ns, org
        if changed:
            _resize(self._subject_buckets)  # a share of the org's limit
        quotas: dict[tuple[str, str], BotQuota] = {}
        for k, v in snapshot.get(ro.RATELIMIT_SUBJECT, {}).items():
            quota = bot_quota.parse_quota(v) if len(k) == 2 else None
            if quota is None:
                warn_once(ro.RATELIMIT_SUBJECT, k, v, "unusable; the defaults apply")
                continue
            quotas[(k[0], k[1])] = quota
        if quotas != self._bot_quotas:
            self._bot_quotas = quotas
            _resize(self._bot_buckets)

    @property
    def shared_active(self) -> bool:
        """True when this process's buckets live in the host-shared table."""
        return self._store() is not None

    def backend_status(self) -> dict[str, object]:
        """For /v1/health: which backend holds the buckets and what one rate is divided by."""
        store = self._store()
        out: dict[str, object] = {
            "backend": "shared" if store is not None else "per-process",
            "reason": self._shared_reason,
            "divisor": effective_divisor(shared=store is not None),
            "replica_count": replica_count(),
            "replica_count_floor": max(1, int(settings.replica_count)),
            "web_workers": max(1, int(settings.web_workers)),
            # The non-production classes' share of the base cap.
            "class_fractions": dict(class_fractions()),
        }
        if store is not None:
            # `/v1/health` answers without a token: the table's host path stays out.
            out.update({k: v for k, v in store.status().items() if k != "path"})
        return out

    def _ns_limit_for(self, namespace: str, op_class: str, traffic_class: str = "") -> Limit:
        return self._class_limit_for(
            op_class, traffic_class, self._ns_overrides.get((namespace, op_class))
        )

    def _class_limit_for(
        self, op_class: str, traffic_class: str = "", override: Limit | None = None
    ) -> Limit:
        """The namespace tier's limit of `op_class`: `override`, else the class default,
        divided over replicas and scaled for a carved-out traffic class. A slot's limit
        is this with no override."""
        base = (
            override
            if override is not None
            else DEFAULT_LIMITS.get(
                op_class,
                DEFAULT_LIMITS["default"],
            )
        )
        return _scale_for_class(
            _scale_for_replicas(base, op_class, shared=self.shared_active), traffic_class
        )

    def _org_limit_for(self, org: str, op_class: str, traffic_class: str = "") -> Limit:
        ov = self._org_overrides.get((org, op_class))
        base = (
            ov
            if ov is not None
            else DEFAULT_ORG_LIMITS.get(
                op_class,
                DEFAULT_ORG_LIMITS["default"],
            )
        )
        return _scale_for_class(
            _scale_for_replicas(base, op_class, shared=self.shared_active), traffic_class
        )

    def _actor_limit_for(
        self, namespace: str, actor: str, op_class: str, traffic_class: str = ""
    ) -> Limit | None:
        """The actor's limit inside `namespace`: an explicit override, else the
        namespace's own limit scaled by the actor fraction; None when the
        fraction is 1.0 and nothing is overridden (the tier stays out of the
        way — no bucket, no header change)."""
        ov = self._actor_overrides.get((namespace, actor, op_class))
        if ov is not None:
            return _scale_for_class(
                _scale_for_replicas(ov, op_class, shared=self.shared_active), traffic_class
            )
        frac = actor_fraction()
        if frac >= 1.0:
            return None
        # already replica- and class-scaled
        ns = self._ns_limit_for(namespace, op_class, traffic_class)
        return Limit(capacity=max(1.0, ns.capacity * frac), rate=ns.rate * frac)

    def _subject_limit_for(self, org: str, op_class: str, traffic_class: str = "") -> Limit:
        """A credential's share of its org's limit (already replica- and class-scaled)."""
        base = self._org_limit_for(org, op_class, traffic_class)
        frac = subject_fraction()
        if frac >= 1.0:
            return base
        return Limit(capacity=max(1.0, base.capacity * frac), rate=base.rate * frac)

    @staticmethod
    def _key(*parts: str, traffic_class: str) -> tuple[str, ...]:
        cls = bucket_class(traffic_class)
        return (*parts, cls) if cls else parts

    def _actor_bucket(
        self, org: str, namespace: str, actor: str, op_class: str, traffic_class: str = ""
    ) -> TokenBucket | None:
        key = self._key(org, namespace, actor, op_class, traffic_class=traffic_class)
        bucket = _lru_get(self._actor_buckets, key)
        if bucket is None:
            limit = self._actor_limit_for(namespace, actor, op_class, traffic_class)
            if limit is None:
                return None
            bucket = TokenBucket(
                limit,
                clock=self._clock,
                limit_of=functools.partial(
                    self._actor_limit_for, namespace, actor, op_class, traffic_class
                ),
            )
            _lru_put(self._actor_buckets, key, bucket)
        return bucket

    def _bucket(
        self,
        buckets: dict[tuple[str, ...], TokenBucket],
        key: tuple[str, ...],
        limit_of: Callable[[], Limit],
    ) -> TokenBucket:
        bucket = _lru_get(buckets, key)
        if bucket is None:
            bucket = TokenBucket(limit_of(), clock=self._clock, limit_of=limit_of)
            _lru_put(buckets, key, bucket)
        return bucket

    def _ns_bucket(
        self, org: str, namespace: str, op_class: str, traffic_class: str = ""
    ) -> TokenBucket:
        # Keyed on (org, namespace): two orgs' same-named namespaces are two
        # tenants and never share a budget. Overrides stay keyed on the name.
        return self._bucket(
            self._ns_buckets,
            self._key(org, namespace, op_class, traffic_class=traffic_class),
            functools.partial(self._ns_limit_for, namespace, op_class, traffic_class),
        )

    def _slot_bucket(
        self, org: str, slot: Slot, op_class: str, traffic_class: str = ""
    ) -> TokenBucket:
        return self._bucket(
            self._slot_buckets,
            self._key(*slot.key(org, op_class), traffic_class=traffic_class),
            functools.partial(self._class_limit_for, op_class, traffic_class),
        )

    def _org_bucket(self, org: str, op_class: str, traffic_class: str = "") -> TokenBucket:
        return self._bucket(
            self._org_buckets,
            self._key(org, op_class, traffic_class=traffic_class),
            functools.partial(self._org_limit_for, org, op_class, traffic_class),
        )

    def _subject_bucket(
        self, org: str, credential: str, op_class: str, traffic_class: str = ""
    ) -> TokenBucket:
        return self._bucket(
            self._subject_buckets,
            self._key(org, credential, op_class, traffic_class=traffic_class),
            functools.partial(self._subject_limit_for, org, op_class, traffic_class),
        )

    def _group_active(self, org: str, group: str, op_class: str, traffic_class: str = "") -> int:
        """Record an attempt of `group` in `op_class`, before it is judged, and count
        the groups of `org` that made one in the last GROUP_ACTIVE_SECONDS, this one
        included. A carved-out traffic class is counted apart, as its buckets are
        apart: its domains divide its own limit and take no part of production's."""
        now = self._clock()
        key = self._key(org, op_class, traffic_class=traffic_class)
        seen = _lru_get(self._group_seen, key)
        if seen is None:
            seen = {}
            _lru_put(self._group_seen, key, seen)
        seen[group] = now
        for name in [g for g, at in seen.items() if now - at > GROUP_ACTIVE_SECONDS]:
            del seen[name]
        return len(seen)

    def _group_limit(self, org: str, op_class: str, traffic_class: str, active: int) -> Limit:
        """One of `active` equal parts of the org's limit (already replica- and
        class-scaled), the capacity never under one token."""
        base = self._org_limit_for(org, op_class, traffic_class)
        if active <= 1:
            return base
        return Limit(capacity=max(1.0, base.capacity / active), rate=base.rate / active)

    def _group_bucket(
        self, org: str, group: str, op_class: str, traffic_class: str = ""
    ) -> TokenBucket:
        """The trust domain's bucket, sized to its share as it is now: the number of
        active domains moves, so the share is set at every check, the fill kept and
        capped at the new size."""
        share = self._group_limit(
            org, op_class, traffic_class, self._group_active(org, group, op_class, traffic_class)
        )
        key = self._key(org, group, op_class, traffic_class=traffic_class)
        return self._sized_bucket(self._group_buckets, key, share)

    def _sized_bucket(
        self, buckets: dict[tuple[str, ...], TokenBucket], key: tuple[str, ...], share: Limit
    ) -> TokenBucket:
        """The bucket at `key`, sized to `share`: a new one full, else its fill kept and
        capped at the new size."""
        bucket = _lru_get(buckets, key)
        if bucket is None:
            bucket = TokenBucket(share, clock=self._clock)
            _lru_put(buckets, key, bucket)
        else:
            bucket.capacity, bucket.rate = share.capacity, share.rate
            bucket.tokens = min(bucket.tokens, bucket.capacity)
        return bucket

    def _group_entry(self, org: str, group: str, op_class: str, cls: str) -> tuple[str, Limit]:
        """The trust domain's bucket in the host-shared table, at its share as this
        process counts the active domains."""
        active = self._group_active(org, group, op_class, cls)
        share = self._group_limit(org, op_class, cls, active)
        return _shared_key("group", org, group, op_class, cls=cls), share

    def bot_quota(self, org: str, bot: str) -> BotQuota:
        """The bot's quota as this process adopted it; `bot_quota.DEFAULT` for none."""
        return self._bot_quotas.get((org, bot), bot_quota.DEFAULT)

    def set_bot_quota(self, org: str, bot: str, quota: BotQuota | None) -> None:
        """Install the bot's quota in this process, or with None remove it; its live
        buckets take the new size and keep their fill."""
        quotas = dict(self._bot_quotas)
        if quota is None:
            quotas.pop((org, bot), None)
        else:
            quotas[(org, bot)] = quota
        self._bot_quotas = quotas
        _resize(self._bot_buckets)

    def _bot_limit(self, org: str, bot: str, tier: BotTier) -> Limit | None:
        """The bot's own bucket of `tier` as its quota sizes it now, or None when the quota
        sets no such bound. Each process's copy refills at its share of the rate, as every
        tier's does. Unlike the other tiers, the daily bucket divides its size too, so the
        copies together hold one day's requests rather than one day's each: a client pinned
        to one copy is refused past that copy's share, and a bound below the number of
        copies still admits one request a copy. No traffic class scales either: the quota
        is the bot's in each."""
        quota = self._bot_quotas.get((org, bot))
        if quota is None:
            return None
        if tier == "bot_rate":
            if quota.rate_per_s is None:
                return None
            return _scale_for_replicas(
                Limit(quota.capacity, quota.rate_per_s), "default", shared=self.shared_active
            )
        if quota.daily_requests <= 0:
            return None
        day = float(quota.daily_requests)
        return _scale_for_replicas(
            Limit(day, day / DAY_S), "default", shared=self.shared_active, divide_capacity=True
        )

    def _bot_bucket(self, org: str, bot: str, tier: BotTier) -> TokenBucket | None:
        limit = self._bot_limit(org, bot, tier)
        if limit is None:
            return None
        key = (org, bot, tier)
        bucket = _lru_get(self._bot_buckets, key)
        if bucket is None:
            bucket = TokenBucket(
                limit,
                clock=self._clock,
                limit_of=functools.partial(self._bot_limit, org, bot, tier),
            )
            _lru_put(self._bot_buckets, key, bucket)
        return bucket

    def check(
        self,
        namespace: str | Slot,
        op_name: str,
        *,
        org: str | None = None,
        actor: str | None = None,
        traffic_class: str = "",
        org_tier: bool = True,
        group: str = "",
    ) -> CheckResult:
        """Try to acquire one token from the namespace bucket AND (if provided)
        the org and actor buckets. If any bucket is empty, none is decremented —
        prevents leaking a token from a looser bucket while being throttled.
        Headers in the result reflect the binding bucket. When all are
        consumed (success), they reflect whichever has the smallest remaining
        fraction (the next request will likely hit that one first).

        `actor` is the verified token subject: a third tier,
        per (namespace, actor), so one credential cannot consume a namespace's
        whole budget. Sized by LOOM_RATELIMIT_ACTOR_FRACTION of the namespace
        limit; at the default 1.0 no actor bucket exists and behaviour is
        identical to the two-tier limiter. Anonymous requests (auth off) carry
        no actor and pay only the first two tiers.

        `traffic_class` selects the bucket of every tier:
        `bench` draws from its own, sized by LOOM_RATELIMIT_CLASS_FRACTIONS;
        production, interactive and an unclassified check draw from the base
        bucket the configured caps bound. A refusal in one class's bucket
        spends nothing in another's.

        `org_tier=False` keys the namespace bucket on `org` but leaves the org bucket
        out: the request's early charge (`check_caller`) already drew it.

        `group` is the trust domain of the calling agent (`GROUP_CLASSES`): its share
        of the org's bucket is drawn with the org tier, last, so a tie reads as an
        earlier tier's. Ignored with no org, for an empty group and in any other class.

        A `Slot` for `namespace` is a draw that names no namespace: the slot's bucket
        stands where the namespace's would, the other tiers are drawn as for a namespace,
        and `actor` is ignored, since a slot is one caller's.
        """
        op_class = op_class_for(op_name)
        cls = bucket_class(traffic_class)
        share_of = org if org_tier and group and op_class in GROUP_CLASSES else None
        store = self._store()
        if store is not None:
            return self._check_shared(
                store,
                namespace,
                op_class,
                org=org,
                actor=actor,
                traffic_class=cls,
                org_tier=org_tier,
                group=group if share_of else "",
            )
        self._follow_divisor()
        buckets: list[tuple[RateTier, TokenBucket]]
        if isinstance(namespace, Slot):
            buckets = [("slot", self._slot_bucket(org or "", namespace, op_class, cls))]
        else:
            buckets = [("namespace", self._ns_bucket(org or "", namespace, op_class, cls))]
        if org and org_tier:
            buckets.append(("org", self._org_bucket(org, op_class, cls)))
        if actor and not isinstance(namespace, Slot):
            ab = self._actor_bucket(org or "", namespace, actor, op_class, cls)
            if ab is not None:
                buckets.append(("actor", ab))
        if share_of:
            buckets.append(("trust_domain", self._group_bucket(share_of, group, op_class, cls)))
        return self._acquire(buckets)

    def check_caller(
        self,
        org: str | None,
        credential: str | None,
        op_name: str,
        *,
        traffic_class: str = "",
        group: str = "",
        bot: str = "",
    ) -> CheckResult | None:
        """The early charge, made from the token before any gate work: one token from the
        org bucket, the credential's subject bucket, for an agent's worker call its trust
        domain's (`group`, as `check` takes it) and, for a call a bot makes in `org`, the
        bot's own rate and daily buckets where its quota sets them (`bot`), all or none.
        `org` is None for a wildcard-org token, whose subject key names '*' and whose org
        bucket the namespace tier draws once the target org is authorized. None when no
        tier applies (no token)."""
        op_class = op_class_for(op_name)
        cls = bucket_class(traffic_class)
        share_of = org if group and op_class in GROUP_CLASSES else None
        # The org whose quota of `bot` the call draws: '' when no bot with a quota is behind it.
        bot_org = org if org and bot and (org, bot) in self._bot_quotas else ""
        bot_tiers: tuple[BotTier, ...] = BOT_TIERS if bot_org else ()
        store = self._store()
        if store is not None:
            entries: list[tuple[str, Limit]] = []
            if org:
                entries.append(self._org_entry(org, op_class, cls))
            if credential:
                entries.append(
                    (
                        _shared_key("subject", org or "*", credential, op_class, cls=cls),
                        self._subject_limit_for(org or "*", op_class, cls),
                    )
                )
            if share_of:
                entries.append(self._group_entry(share_of, group, op_class, cls))
            for tier in bot_tiers:
                limit = self._bot_limit(bot_org, bot, tier)
                if limit is not None:
                    entries.append((_shared_key(tier, bot_org, bot, cls=""), limit))
            return self._acquire_shared(store, entries) if entries else None
        self._follow_divisor()
        self._follow_subject_fraction()
        buckets: list[tuple[RateTier, TokenBucket]] = []
        if org:
            buckets.append(("org", self._org_bucket(org, op_class, cls)))
        if credential:
            buckets.append(("subject", self._subject_bucket(org or "*", credential, op_class, cls)))
        if share_of:
            buckets.append(("trust_domain", self._group_bucket(share_of, group, op_class, cls)))
        for tier in bot_tiers:
            own = self._bot_bucket(bot_org, bot, tier)
            if own is not None:
                buckets.append((tier, own))
        return self._acquire(buckets) if buckets else None

    def refund(self, org: str, op_name: str, *, traffic_class: str = "", group: str = "") -> None:
        """Give back the org token an early charge took, and the token of the trust
        domain it drew with it (`group`), each capped at its bucket's size, for a call
        refused before its handler ran. A bucket evicted since is left alone."""
        op_class = op_class_for(op_name)
        cls = bucket_class(traffic_class)
        grouped = bool(group) and op_class in GROUP_CLASSES
        store = self._store()
        if store is not None:
            key, lim = self._org_entry(org, op_class, cls)
            store.refund(key, lim.capacity, lim.rate)
            if grouped:
                # The share as it was last counted: a refund is no attempt.
                seen = self._group_seen.get(self._key(org, op_class, traffic_class=cls), ())
                active = len(seen)
                share = self._group_limit(org, op_class, cls, active)
                store.refund(
                    _shared_key("group", org, group, op_class, cls=cls), share.capacity, share.rate
                )
            return
        bucket = self._org_buckets.get(self._key(org, op_class, traffic_class=cls))
        if bucket is not None:
            bucket.give_back()
        if grouped:
            part = self._group_buckets.get(self._key(org, group, op_class, traffic_class=cls))
            if part is not None:
                part.give_back()

    @staticmethod
    def _acquire(tiers: list[tuple[RateTier, TokenBucket]]) -> CheckResult:
        """One token from every bucket, or from none; a refusal names the tier of the
        bucket that refused."""
        buckets = [b for _tier, b in tiers]

        def _result(i: int, *, allowed: bool, wait: float) -> CheckResult:
            b = buckets[i]
            return CheckResult(
                allowed=allowed,
                retry_after_s=wait,
                limit=b.capacity,
                remaining=b.tokens,
                reset_s=(b.capacity - b.tokens) / max(b.rate, 1e-9),
                tier=None if allowed else tiers[i][0],
            )

        waits = [b.seconds_until_available() for b in buckets]
        if any(w > 0 for w in waits):
            # The bottleneck is the longest wait; earlier tiers win ties so a
            # namespace-wide throttle reads as such in the headers.
            i = max(range(len(buckets)), key=lambda j: (waits[j], -j))
            return _result(i, allowed=False, wait=waits[i])
        for b in buckets:
            b.try_acquire()
        i = min(
            range(len(buckets)),
            key=lambda j: (buckets[j].tokens / max(buckets[j].capacity, 1), j),
        )
        return _result(i, allowed=True, wait=0.0)

    def _follow_divisor(self) -> None:
        """Resize the live per-process buckets when the replica count moved
        (a replica joined or left) to the limit their key has now: each keeps its
        fill, capped at the new size.
        The shared table is sized on every check and needs none of this."""
        n = effective_divisor(shared=False)
        if n == self._divisor:
            return
        old, self._divisor = self._divisor, n
        if not old:
            return
        for buckets in (
            self._ns_buckets,
            self._slot_buckets,
            self._org_buckets,
            self._actor_buckets,
            self._subject_buckets,
            self._bot_buckets,
        ):
            _resize(buckets)

    def _follow_subject_fraction(self) -> None:
        """Resize the live subject buckets when LOOM_RATELIMIT_SUBJECT_FRACTION changed."""
        frac = subject_fraction()
        if frac != self._subject_fraction:
            self._subject_fraction = frac
            _resize(self._subject_buckets)

    def _check_shared(
        self,
        store: SharedBucketStore,
        namespace: str | Slot,
        op_class: str,
        *,
        org: str | None,
        actor: str | None,
        traffic_class: str = "",
        org_tier: bool = True,
        group: str = "",
    ) -> CheckResult:
        """The same tiers, acquired together in the host-shared table.
        Keys carry the tier name so a namespace and an org with the same
        spelling never share a bucket and no namespace's name spells a slot's key,
        the org so two orgs' same-named namespaces never share one, and the traffic
        class as a trailing component for the carved-out class (`bench`)."""
        cls = bucket_class(traffic_class)
        o = org or ""
        entries: list[tuple[str, Limit]]
        if isinstance(namespace, Slot):
            entries = [
                (
                    _shared_key("slot", *namespace.key(o, op_class), cls=cls),
                    self._class_limit_for(op_class, cls),
                )
            ]
        else:
            entries = [
                (
                    _shared_key("ns", o, namespace, op_class, cls=cls),
                    self._ns_limit_for(namespace, op_class, cls),
                )
            ]
        if org and org_tier:
            entries.append(self._org_entry(org, op_class, cls))
        if actor and not isinstance(namespace, Slot):
            al = self._actor_limit_for(namespace, actor, op_class, cls)
            if al is not None:
                entries.append((_shared_key("actor", o, namespace, actor, op_class, cls=cls), al))
        if org and group:  # `check` names a group only where the tier applies
            entries.append(self._group_entry(org, group, op_class, cls))
        return self._acquire_shared(store, entries)

    def check_named(self, org: str, key: str, limit: Limit) -> CheckResult:
        """One token from the bucket `key` names in `org`, sized at `limit` across the
        deployment: each copy of the bucket (one a replica in the host-shared table when
        it is active, else one a process) holds its share of the capacity and the rate,
        never under one token. Raises when the limiter cannot be read: a handler whose
        limit protects something refuses then, where `admit_route` admits."""
        # Such a limit makes probing cost something, so its burst too is divided among the
        # copies, never the whole limit at each: a caller whose calls all reach one copy is
        # refused past that copy's share.
        store = self._store()
        if store is not None:
            share = _scale_for_replicas(limit, "default", shared=True, divide_capacity=True)
            return self._acquire_shared(store, [(_shared_key("named", org, key, cls=""), share)])
        # The limit is a live setting and the replica count moves: the bucket is sized to
        # both at every check.
        share = _scale_for_replicas(limit, "default", divide_capacity=True)
        bucket = self._sized_bucket(self._named_buckets, (org, key), share)
        return self._acquire([("subject", bucket)])

    def _org_entry(self, org: str, op_class: str, cls: str) -> tuple[str, Limit]:
        return _shared_key("org", org, op_class, cls=cls), self._org_limit_for(org, op_class, cls)

    @staticmethod
    def _acquire_shared(store: SharedBucketStore, entries: list[tuple[str, Limit]]) -> CheckResult:
        res = store.check([(k, lim.capacity, lim.rate) for k, lim in entries])
        key, lim = entries[res.binding]
        remaining = res.remaining[res.binding]
        return CheckResult(
            allowed=res.allowed,
            retry_after_s=res.retry_after_s,
            limit=lim.capacity,
            remaining=remaining,
            reset_s=(lim.capacity - remaining) / max(lim.rate, 1e-9),
            tier=None if res.allowed else _KEY_TIERS[cast(_KeyPrefix, key.split("\0", 1)[0])],
        )

    def set_namespace_limit(self, namespace: str, op_class: str, limit: Limit) -> None:
        """Install a per-namespace override for one op_class."""
        self._ns_overrides[(namespace, op_class)] = limit
        # The namespace's buckets in every org (key element 0 is the org).
        self._apply_override(self._ns_buckets, (namespace, op_class), limit, skip=1)

    def clear_namespace_limit(self, namespace: str, op_class: str) -> None:
        self._ns_overrides.pop((namespace, op_class), None)
        self._restore_default(self._ns_buckets, (namespace, op_class), DEFAULT_LIMITS, skip=1)

    def set_org_limit(self, org: str, op_class: str, limit: Limit) -> None:
        """Install a per-org override for one op_class. Bounds the total
        fan-out across all of the org's namespaces for this op class."""
        self._org_overrides[(org, op_class)] = limit
        self._apply_override(self._org_buckets, (org, op_class), limit)
        _resize(self._subject_buckets)

    def clear_org_limit(self, org: str, op_class: str) -> None:
        self._org_overrides.pop((org, op_class), None)
        self._restore_default(self._org_buckets, (org, op_class), DEFAULT_ORG_LIMITS)
        _resize(self._subject_buckets)

    def set_actor_limit(self, namespace: str, actor: str, op_class: str, limit: Limit) -> None:
        """Install a per-(namespace, actor) override for one op_class. Creates
        the actor bucket even when the deployment fraction is 1.0."""
        self._actor_overrides[(namespace, actor, op_class)] = limit
        self._apply_override(self._actor_buckets, (namespace, actor, op_class), limit, skip=1)

    def _apply_override(
        self,
        buckets: dict[tuple[str, ...], TokenBucket],
        base: tuple[str, ...],
        limit: Limit,
        *,
        skip: int = 0,
    ) -> None:
        """Resize the live bucket(s) an override reaches: the base key, which ends
        with the op class, and every class-suffixed key on it, sized as a fresh
        bucket would be: the replica share of the override, times a carved-out
        class's fraction. `skip` leading key elements (the org) are not part of
        what the override names."""
        self._follow_divisor()
        share = _scale_for_replicas(limit, op_class=base[-1], shared=self.shared_active)
        for full_key, existing in buckets.items():
            key = full_key[skip:]
            if key[: len(base)] != base or len(key) > len(base) + 1:
                continue
            cls = key[len(base)] if len(key) > len(base) else ""
            # As a fresh bucket would be: the replica share, then the class's.
            scaled = _scale_for_class(share, cls)
            existing.capacity = scaled.capacity
            existing.rate = scaled.rate
            existing.tokens = min(existing.tokens, scaled.capacity)

    def _restore_default(
        self,
        buckets: dict[tuple[str, ...], TokenBucket],
        base: tuple[str, ...],
        defaults: dict[str, Limit],
        *,
        skip: int = 0,
    ) -> None:
        """Resize the live bucket(s) a cleared override reached to the default
        limit for its op class (`base[-1]`), keeping the tokens left: clearing
        an override does not refill a throttled tenant's bucket."""
        limit = defaults.get(base[-1], defaults["default"])
        self._apply_override(buckets, base, limit, skip=skip)

    def reset(self) -> None:
        """Test hook. Clears bucket state but keeps overrides — admin policy
        is not test data."""
        self._ns_buckets.clear()
        self._slot_buckets.clear()
        self._org_buckets.clear()
        self._actor_buckets.clear()
        self._subject_buckets.clear()
        self._group_buckets.clear()
        self._named_buckets.clear()
        self._group_seen.clear()
        self._bot_buckets.clear()
        if self._shared is not None:
            self._shared.reset()

    def reset_all(self) -> None:
        """Test hook. Clears both buckets and overrides."""
        self._ns_buckets.clear()
        self._slot_buckets.clear()
        self._org_buckets.clear()
        self._actor_buckets.clear()
        self._subject_buckets.clear()
        self._group_buckets.clear()
        self._named_buckets.clear()
        self._group_seen.clear()
        self._bot_buckets.clear()
        self._ns_overrides.clear()
        self._org_overrides.clear()
        self._actor_overrides.clear()
        self._bot_quotas = {}
        if self._shared is not None:
            self._shared.reset()


_limiter = Limiter()


def get_limiter() -> Limiter:
    return _limiter


def admit_route(
    op_name: str,
    namespace: str | Slot,
    *,
    org: str,
    actor: str | None,
    label: str = "",
    traffic_class: str = "",
    org_tier: bool = True,
    group: str = "",
    person_read: PersonRead = None,
) -> None:
    """The rate-limit buckets of `op_name`, drawn for a route that serves it outside
    the op dispatcher, as the transports draw them for the op in `traffic_class` (''
    for a route that does not classify its calls): RATE_LIMITED when one is empty. A
    limiter that fails meets `ratelimit_on_error`, counted under the op and logged under
    `label` (the route) or the op, `person_read` telling whether the call is a person's own
    interactive read (`server.auth.agents.person_read`). `org_tier=False` when the
    request's early charge drew the org bucket. `group` is the trust domain of a calling
    agent, whose share is drawn with the org tier (`Limiter.check`). A route that names no
    namespace passes its `Slot`."""
    try:
        rl = get_limiter().check(
            namespace,
            op_name,
            org=org,
            actor=actor or None,
            traffic_class=traffic_class,
            org_tier=org_tier,
            group=group,
        )
    except Exception as e:  # noqa: BLE001 — the limiter failed: ratelimit_on_error decides
        limiter_errors.on_limiter_error("route", op_name, e, person_read=person_read, label=label)
        return
    if not rl.allowed:
        wait = max(1, int(rl.retry_after_s + 0.99))
        raise RateLimitedError("rate limit exceeded; retry later", retry_after_s=wait, tier=rl.tier)


def admit_route_org(
    op_name: str,
    auth: Any,
    org: str,
    *,
    label: str = "",
    traffic_class: str = "",
    person_read: PersonRead = None,
) -> None:
    """The org bucket of `op_name` for a route call that names no namespace, when the
    request's early charge did not draw it (a wildcard-org token, or an early charge
    whose limiter failed and that `ratelimit_on_error` admitted): RATE_LIMITED when it is
    empty. Nothing with auth off; a limiter that fails meets `ratelimit_on_error` as
    `admit_route`'s does."""
    if auth is None or not org or org_charged():
        return
    try:
        rl = get_limiter().check_caller(org, None, op_name, traffic_class=traffic_class)
    except Exception as e:  # noqa: BLE001 — the limiter failed: ratelimit_on_error decides
        limiter_errors.on_limiter_error(
            "route_org", op_name, e, person_read=person_read, label=label
        )
        return
    if rl is not None and not rl.allowed:
        wait = max(1, int(rl.retry_after_s + 0.99))
        raise RateLimitedError("rate limit exceeded; retry later", retry_after_s=wait, tier=rl.tier)


@dataclass(slots=True)
class CallerCharge:
    """One request's early charge (`Limiter.check_caller`). When the call is refused before
    its handler starts, `settle` gives back the org token and the trust domain's (`group`),
    but only when the charge also drew a subject token: the subject token and a bot's own
    tokens, never given back, pay for the gate work the refused call caused. A charge with
    no credential (a trusted caller) keeps its org token. Once the handler starts, or a
    stored answer is replayed, it is kept."""

    org: str | None
    credential: str | None
    op_name: str
    traffic_class: str
    # None: no tier applied, or the limiter failed and `ratelimit_on_error` admitted the call
    result: CheckResult | None
    kept: bool = False
    group: str = ""
    bot: str = ""  # the bot whose own buckets the charge drew with the others

    @property
    def refused(self) -> bool:
        return self.result is not None and not self.result.allowed

    @property
    def retry_after_s(self) -> int:
        return max(1, int(self.result.retry_after_s + 0.99)) if self.result is not None else 1

    @property
    def tier(self) -> RateTier | None:
        """The bucket that refused the charge, or None."""
        return self.result.tier if self.result is not None else None

    @property
    def drew_org(self) -> bool:
        """Whether this charge took a token from the org bucket."""
        return bool(self.org) and self.result is not None and self.result.allowed

    def refusal(self, message: str) -> RateLimitedError:
        """The 429 of a refused charge: a bot's own bucket names the bot and its bound
        (`bot_quota.bot_refusal`); any other tier says `message`."""
        wait, tier = self.retry_after_s, self.tier
        if tier is not None and self.org and self.bot:
            quota = get_limiter().bot_quota(self.org, self.bot)
            if (named := bot_quota.bot_refusal(tier, self.bot, quota, wait)) is not None:
                return named
        return RateLimitedError(message, retry_after_s=wait, tier=tier)

    def settle(self) -> None:
        """Give back the org token of a call refused before its handler started."""
        org = self.org if self.drew_org else None
        if org is None or self.kept or not self.credential:
            return
        try:
            get_limiter().refund(
                org, self.op_name, traffic_class=self.traffic_class, group=self.group
            )
        except Exception as e:  # noqa: BLE001 — a lost refund costs the org one token, never the call
            limiter_errors.note("early", self.op_name, e)


_CHARGE: contextvars.ContextVar[CallerCharge | None] = contextvars.ContextVar(
    "loom_caller_charge", default=None
)


def charge_caller(
    op_name: str,
    *,
    org: str | None,
    credential: str | None,
    traffic_class: str = "",
    group: str = "",
    bot: str = "",
    person_read: PersonRead = None,
) -> CallerCharge:
    """Draw the early charge for a call to `op_name`, with the share of the calling
    agent's trust domain (`group`) and the own buckets of the bot behind it (`bot`). A
    limiter that fails meets `ratelimit_on_error`, `person_read` telling whether the call
    is a person's own interactive read; an admitted call's charge holds no result."""
    try:
        result = get_limiter().check_caller(
            org, credential, op_name, traffic_class=traffic_class, group=group, bot=bot
        )
    except Exception as e:  # noqa: BLE001 — the limiter failed: ratelimit_on_error decides
        limiter_errors.on_limiter_error("early", op_name, e, person_read=person_read)
        result = None
    return CallerCharge(org, credential, op_name, traffic_class, result, group=group, bot=bot)


@contextmanager
def charged(charge: CallerCharge) -> Iterator[CallerCharge]:
    """`charge` as the running request's for the block; its org token is given back when
    the block ends before `keep_charge`."""
    token = _CHARGE.set(charge)
    try:
        yield charge
    finally:
        _CHARGE.reset(token)
        charge.settle()


def keep_charge() -> None:
    """The running request's handler started (or its stored answer is replayed): its
    early charge is kept."""
    charge = _CHARGE.get()
    if charge is not None:
        charge.kept = True


def org_charged() -> bool:
    """Whether the running request's early charge drew its org bucket, so a later draw
    leaves the org tier out."""
    charge = _CHARGE.get()
    return charge is not None and charge.drew_org


def charge_route(
    op_name: str,
    auth: Any,
    *,
    traffic_class: str = "",
    bot: str = "",
    person_read: PersonRead = None,
) -> CallerCharge:
    """The early charge for a route served outside the op dispatcher, from its verified
    token and the bot behind it (`server.auth.agents.bot_of`): RATE_LIMITED when the org,
    the credential's or the bot's own bucket is empty."""
    charge = charge_caller(
        op_name,
        org=caller_org(auth),
        credential=caller_credential(auth),
        traffic_class=traffic_class,
        bot=bot,
        person_read=person_read,
    )
    if charge.refused:
        raise charge.refusal("rate limit exceeded; retry later")
    return charge
