"""The cheap health summary of a namespace, for the moments the agent listens.

An `advisories` field on the `memory.set` response and `namespace.audit` (an op the agent
has to choose to call) sit where a misbehaving agent never looks; a namespace can collect
thousands of exact-key gets and double-encoded values without the agent hearing of it. This
module is the store telling it: the four audit checks that are cheap and decisive —
`exact_key_store`, `double_encoded_values`, `unembedded_rows`, `coordination_as_memory` —
run over the two summary reads they need, reduced to counts, shares and remedies (no
samples), stored for the deployment (`stored_advice`) and cached per (org, namespace) for
`settings.namespace_health_ttl_seconds` (past it the old answer serves, up to twice that
age, while one process's background audit replaces it), and rendered as one compact block
that `context.pack` places after the profile section when the namespace is unhealthy. A
healthy namespace renders nothing. A pack narrowed to one user or session has no block: the
checks count every user's rows and calls.

The audit's own SQL runs; nothing is duplicated here. A failed refresh keeps
the answer it was to replace until that answer is twice the TTL old; a failure
with no answer to keep returns None and is remembered briefly, so a pack never
pays for it twice in a row. Nothing raises.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from server.core.datetimes import naive_utc_now
from server.core.errors import caller_text
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.memory.app import stored_advice
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The four checks: each one is one read (the ledger, or a FINAL-scoped read
# of loom.memory / loom.memory_embeddings), and each one critical or warning
# says the namespace is being used as something other than a memory. The
# index-row scan, the versions read and the shape checks that only cost
# storage stay in the full op. `hash_shaped_queries` is not here: the
# ledger's `args['query']` is a redaction (`sha256:<16 hex>/<length>`,
# server/observability/event_args.py), never the query text, so that check
# reads 100 % on every namespace.
HEALTH_CHECKS: tuple[str, ...] = (
    "exact_key_store",
    "double_encoded_values",
    "unembedded_rows",
    "coordination_as_memory",
)
# The summary reads the four checks take their populations from (live and
# searchable rows; gets and searches). The embeddings summary is not needed.
HEALTH_SUMMARY_STEPS: tuple[str, ...] = ("summary_live", "summary_ledger")
# The severities of the findings a summary keeps.
HEALTH_SEVERITIES: tuple[str, ...] = ("critical", "warning")

# The pack block: one line per finding, hard-capped in characters.
RENDER_CHARS = 400
_TAIL = "Run `namespace.audit` for samples; `loom-optimize` reworks it with redirects."
# The health in `loom.stored_advice`. Raise the number when a body's fields or checks change
# or a check's rule version does; a test pins the shape and the versions to it.
KIND = "namespace_health/1"


@dataclass(frozen=True)
class HealthFinding:
    code: str
    severity: str  # critical | warning
    count: int
    share: float  # 0..1 of the population the check looked at
    remedy: str


@dataclass(frozen=True)
class NamespaceHealth:
    criticals: int
    warnings: int
    findings: tuple[HealthFinding, ...] = field(default_factory=tuple)
    computed_at: datetime = field(default_factory=lambda: naive_utc_now())

    @property
    def unhealthy(self) -> bool:
        """Worth a line in the pack: one critical, or two warnings."""
        return self.criticals >= 1 or self.warnings >= 2


class _Entry(NamedTuple):
    """One namespace's cached answer. Past `due` it still serves until its replacement lands,
    at most until it is twice the TTL old (a failure: for twice its own life); then it is
    gone and the next caller starts the audit."""

    health: NamespaceHealth | None
    failure: str  # why `health` is None, or ""
    due: float  # monotonic time the next audit runs
    computed: float  # monotonic start of the audit `health` comes from


_cache: TtlCache[tuple[str, str], _Entry] = TtlCache(
    lambda: 2 * settings.namespace_health_ttl_seconds,
    name="memory.namespace_health",
    maxsize=2048,
)
_computing: SingleFlight[tuple[str, str], _Entry] = SingleFlight()


def reset_cache() -> None:
    _cache.clear()


class _Unanswered(Exception):
    """A check could not run: the health is unknown."""


def _health(body: dict[str, Any], computed_at: datetime) -> NamespaceHealth:
    """The stored body's health; a body of another shape raises KeyError or TypeError."""
    findings = tuple(HealthFinding(**f) for f in body["findings"])
    return NamespaceHealth(
        criticals=sum(1 for f in findings if f.severity == "critical"),
        warnings=sum(1 for f in findings if f.severity == "warning"),
        findings=findings,
        computed_at=computed_at,
    )


async def _compute(org: str, namespace: str, window_seconds: int) -> stored_advice.Computed:
    """The audit's critical and warning findings, as the stored body: always whole, as a
    check that could not run raises `_Unanswered`."""
    from server.identity.api.models_namespace_catalog import NamespaceAuditInput
    from server.identity.app import namespace_audit as na

    inp = NamespaceAuditInput(
        org=org, namespace=namespace, window_seconds=int(window_seconds), sample_limit=0
    )
    audit = await na.new_audit(inp)
    await na.run_checks(audit, HEALTH_CHECKS, summary_steps=HEALTH_SUMMARY_STEPS)
    if audit.rules.skipped:
        # A check that could not run leaves the answer unknown; a "healthy" built from zero
        # counts would be stored for an hour and be wrong.
        raise _Unanswered("; ".join(audit.rules.skipped))
    findings = [
        HealthFinding(
            code=f.code,
            severity=f.severity,
            count=int(f.count),
            share=float(f.share),
            remedy=f.remedy,
        )
        for f in audit.findings
        if f.severity in HEALTH_SEVERITIES
    ]
    return {"findings": [asdict(f) for f in findings]}, True


async def namespace_health(
    org: str,
    namespace: str,
    *,
    window_seconds: int = 7 * 86400,
) -> NamespaceHealth | None:
    """The deployment's health of (org, namespace), cached in the process; None when the
    TTL is 0 (the section is off), or when a lookup failed with no earlier answer to keep
    and its failure is still remembered. Past due, the cached answer serves while one audit
    replaces it, until it is twice the TTL old; a namespace with no answer it may serve
    waits, on that same audit. Never raises."""
    ttl = int(settings.namespace_health_ttl_seconds)
    if ttl <= 0:
        return None
    key = (str(org), str(namespace))
    hit = _cache.get(key)
    if hit is None or time.monotonic() >= hit.due:
        audit = functools.partial(_audit, key, hit, window_seconds, ttl)
        # Every pack of the namespace reads its answer: no caller's context.
        if hit is None:
            hit = await _computing.run(key, audit, context=contextvars.Context())
        else:
            _computing.start(key, audit, context=contextvars.Context())
    if hit.failure:
        # every pack served from the remembered failure says so
        degradations.partial("context.pack", "namespace_health_dropped", hit.failure)
    return hit.health


async def _audit(
    key: tuple[str, str], stale: _Entry | None, window_seconds: int, ttl: int
) -> _Entry:
    """Cache one namespace's health, the deployment's stored one or one computed now
    (`stored_advice.get`, which serves a stored one after an audit failed). A failure is due
    again after at most `memory_namespace_health_failure_ttl_s`: it keeps the `stale` health
    it was to replace while that health is younger than twice the TTL, or else is cached as
    None with its reason."""
    from server.auth.context import org_quota_key
    from server.core.ch import set_query_tag, set_quota_key

    org, namespace = key
    set_query_tag("memory.namespace_health")
    set_quota_key(org_quota_key(org))
    started = time.monotonic()
    retry_s = min(ttl, settings.memory_namespace_health_failure_ttl_s)
    advice_key = stored_advice.AdviceKey(
        org, namespace, KIND, agent="", window_seconds=window_seconds
    )
    compute = functools.partial(_compute, org, namespace, window_seconds)
    try:
        advice = await stored_advice.get(advice_key, compute, _health, ttl_s=ttl, retry_s=retry_s)
    except _Unanswered as exc:
        log.warning("namespace_health %s/%s: %s", org, namespace, exc)
        failure = "a check could not run"
    except Exception as exc:  # noqa: BLE001 — advisory; the pack must not fail on it
        log.warning("namespace_health %s/%s failed: %s", org, namespace, exc)
        failure = caller_text(exc)
    else:
        entry = _Entry(advice.value, "", started + advice.keep_s, started - advice.age_s)
        _cache.put(key, entry, ttl_s=2 * ttl - advice.age_s, fresh_s=advice.keep_s, started=started)
        return entry
    if stale is not None and stale.health is not None:
        left = stale.computed + 2 * ttl - started
        if left > 0:  # a kept answer still ends at twice the TTL from its own audit
            entry = _Entry(stale.health, "", started + retry_s, stale.computed)
            _cache.put(key, entry, ttl_s=min(2 * retry_s, left), fresh_s=retry_s, started=started)
            return entry
    entry = _Entry(None, failure, started + retry_s, started)
    _cache.put(key, entry, ttl_s=2 * retry_s, fresh_s=retry_s, started=started)
    return entry


def _first_clause(remedy: str) -> str:
    """The first clause of a remedy: up to its first `;` or sentence end,
    parenthetical dropped."""
    text = remedy.strip()
    cut = len(text)
    for sep in (";", ". ", " — "):
        i = text.find(sep)
        if 0 < i < cut:
            cut = i
    clause = text[:cut].rstrip(". ")
    open_ = clause.find(" (")
    if open_ > 0 and clause.endswith(")"):
        clause = clause[:open_]
    return clause


def render_health(namespace: str, health: NamespaceHealth, *, cap: int = RENDER_CHARS) -> str:
    """The pack block, or "" when the namespace is healthy. Criticals first,
    then by share; findings are dropped from the end until the block fits
    `cap`, and the tail naming the op and the skill is always kept."""
    if not health.unhealthy:
        return ""
    head = f"Namespace {namespace}: {health.criticals} critical, {health.warnings} warning"
    ordered = sorted(
        health.findings, key=lambda f: (f.severity != "critical", -f.share, -f.count, f.code)
    )
    items = [f"{f.code}: {f.count} ({f.share:.0%}) → {_first_clause(f.remedy)}" for f in ordered]
    while True:
        body = f"{head} — {'; '.join(items)}. {_TAIL}" if items else f"{head}. {_TAIL}"
        if len(body) <= cap or not items:
            break
        items.pop()
    return body[:cap]
