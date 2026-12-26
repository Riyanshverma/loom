"""State gauges for Loom — the observable gauges `otel.py` registers once the
MeterProvider exists, and the in-process levels some of them read.

Levels, not events: OTel observable gauges invoke a callback at export time,
so they cost nothing on the request path. Any callback that touches ClickHouse
is cached and never produces inline (`_TTLCache`); the probes behind them are
`otel_probes`. The cardinality rules of `metrics.py` hold here too.
"""

from __future__ import annotations

import bisect
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from server.core.diagnostics import public_only
from server.observability.metrics import _short_label
from server.settings import settings as _settings

log = logging.getLogger(__name__)

# Current failure streak per worker, written by the supervisor after every
# pass and read by the `loom.worker.consecutive_failures` gauge callback. A
# plain dict under a lock, not a CH probe: the supervisor already knows the
# number, and a gauge that needs a round-trip to report "the worker is down"
# would go dark exactly when CH is the thing that is down.
_worker_failure_streaks: dict[str, int] = {}
_worker_failure_lock = threading.Lock()
# Failures a pass noted and survived (`pass_context.note_failure`),
# per worker, for the most recent completed pass.
_worker_partial_failures: dict[str, int] = {}
# When each worker's repair walk over loom.memory began (Unix seconds), set at every step
# (`server/memory/workers/repair_walk.py`); a stalled walk shows as a growing age.
_repair_walk_started: dict[str, float] = {}
# The steps `after_write.schedule` queued on this process (not detached), most after a
# request's answer, that have not ended, each by its task with its step's name and when it
# was queued (monotonic seconds); a step that falls behind shows as a growing age.
_steps_running: dict[object, tuple[str, float]] = {}
# The names of the steps this process has queued: one with none running reads 0, since a
# pushed series that stops keeps its last age.
_steps_seen: set[str] = set()
# The age of the oldest privacy removal not yet purged and when it was read (Unix
# seconds), set at each pass of `knowledge_document_purge`
# (`server/knowledge/workers/document_purge.py`).
_purge_lag: list[tuple[float, float]] = []
# A process reports the lag for this long after its pass read it: one whose worker moved
# to another process stops reporting a stale age.
_LAG_FRESH_S = 3600.0  # not a setting: past a pass interval and its deadline
# How far the conversation embedding repair's last walk trailed the end of its window, and
# when it walked (Unix seconds), set at each pass of `conversation_embed_repair`
# (`server/knowledge/workers/conversation_embed_repair.py`) and reported the way the purge
# lag is.
_conversation_embed_lag: list[tuple[float, float]] = []
# The labelled outputs of every org that wait for review, the age of the oldest and when
# they were read (Unix seconds), set at each pass of `label_upkeep`
# (`server/memory/workers/label_upkeep.py`); reported for `LABELLED_BACKLOG_FRESH_S` after
# it, which also bounds how long that worker keeps an unfinished sweep.
_labelled_backlog: list[tuple[int, float, float]] = []
LABELLED_BACKLOG_FRESH_S = 3600.0  # not a setting: past a pass interval and its deadline
# By format (audio, video): the age of the oldest open job of the format waiting for its
# transcript, whether a route declared the format, when they were read (Unix seconds) and
# for how long after that the process reports them, set by the knowledge_transcribe pass
# (`server/knowledge/workers/transcribe.py`): one whose worker stopped or moved to another
# process stops reporting a stale age.
_stt_queue_age: dict[str, tuple[float, bool, float, float]] = {}
# The card owners the catalogue leg left with copies not yet given their card's tags, and
# when its pass counted them (Unix seconds), set at each pass of
# `knowledge_source_governance` (`server/knowledge/app/catalog_leg.py`) and reported as
# long as the purge lag.
_tags_pending: list[tuple[int, float]] = []
# The revocation purge entries past their due time, and when the revocation leg's pass
# counted them (Unix seconds), set and reported as the pending tags.
_revocation_overdue: list[tuple[int, float]] = []
# The active sources whose newest card probe flags their card, and when the catalogue
# leg's pass counted them (Unix seconds), set and reported as the pending tags.
_cards_probe_failing: list[tuple[int, float]] = []
# The active rolling sources whose oldest copy waits past its re-derive age, and when the
# governance pass's rolling leg counted them (Unix seconds), set and reported as the
# pending tags (`server/knowledge/app/rolling_sweep.py`).
_rolling_overdue: list[tuple[int, float]] = []
# The current source extractor versions whose audit is below the precision floor, and when
# the governance pass counted them (Unix seconds), set at each pass of
# `knowledge_source_governance` (`server/knowledge/app/link_audits.py`) and reported as long
# as the purge lag, so a stopped worker neither keeps the alert firing nor silences it
# for good.
_extractors_below_floor: list[tuple[int, float]] = []
# (unit, orgs at or past the near share of a limit, when the pass counted them (Unix
# seconds)), set by `org_usage_recount` (`server/identity/workers/org_usage_recount.py`) and
# reported as long as the purge lag.
_quota_near: list[tuple[str, int, float]] = []
# The decision cascade's lags and when its pass read them (Unix seconds), set at each pass
# of `decision_cascade` (`server/memory/app/decision_cascade.py`), keyed by gauge name:
# the oldest gone document a mined decision still answers for, and the longest wait of a
# decision removed for privacy for its purge.
_lineage_lags: dict[str, tuple[float, float]] = {}
CASCADE_LAG = "loom.decision.cascade.lag_s"
DECISION_PURGE_LAG = "loom.decision.purge.lag_s"
# (compiler tier, scope) -> the summed last runs of the entries this process runs it on
# (`compiler_tier.run_tier`): scope `all`, and `active` for the entries run in 7 days.
_code_tier_sweeps: dict[tuple[str, str], float] = {}
_code_tier_sweep_lock = threading.Lock()
# A workers pod's mirror disk in Postgres mode (`mirrors._publish_mirror_bytes`): heir ->
# the used bytes that member would take were this pod lost, `all` -> the bytes used; and the
# disk's size, None until measured. Empty on every other process.
_code_mirror_bytes: dict[str, int] = {}
_code_mirror_disk: int | None = None
_code_mirror_lock = threading.Lock()
# The shipped-index apply's backlog as this process's last `code_paths_apply` pass read it:
# the ready batches (capped), how long the oldest has waited in seconds (None for none),
# and when it was read (Unix seconds). None on a process that runs no such pass.
_code_paths_apply: tuple[int, float | None, float] | None = None
# A reading is exported this long after it was read: two of the worker's passes at their
# longest, interval and deadline. Older, its process has stopped applying.
_PATHS_APPLY_FRESH_S = 2 * (60 + 900)  # not a setting: follows the worker's pass bounds

# The live erasure sagas failed or in progress, by (scope type, state): their count and
# the seconds since the oldest one's request, and when the erasure_recovery pass read them
# (Unix seconds), set at each pass (`server/erasure/workers/recovery.py`) and reported as
# long as the purge lag.
_erasure_sagas: dict[tuple[str, str], tuple[int, float]] = {}
_erasure_sagas_at = 0.0
# The scope types and states the saga gauges report, each with its zero; a scope type the
# pass read beside these is reported too.
ERASURE_SCOPE_TYPES = ("user_id", "namespace", "namespace_list", "session", "speaker")
ERASURE_SAGA_STATES = ("failed", "in_progress")

# Per supervised worker: when its last pass that ended ok or idle finished (Unix
# seconds) and its objective, the longest it may go without one (`status_store.
# stall_bound_s`), set by the supervisor at start and after each clean pass and cleared
# when it stops the worker. The age is computed at scrape, so a worker that stops passing
# still crosses its objective.
_worker_success: dict[str, tuple[float, float]] = {}


@dataclass(frozen=True, slots=True)
class SourceFreshness:
    """The sources' freshness by kind, as the sync pass last published it."""

    # The oldest last success among the counted sources of each kind (Unix seconds).
    oldest_by_kind: Mapping[str, float]
    # Each counted source's deadline, its last success plus its bound (Unix seconds),
    # sorted: how many have passed is read at scrape.
    deadlines_by_kind: Mapping[str, tuple[float, ...]]


# Set by the sync pass (`source_freshness.publish`) and cleared when this process stops
# running it; None exports no series. Replaced whole and never changed in place, so the
# callbacks read it without a lock.
_source_freshness: SourceFreshness | None = None

# When the next compaction pass is due, an interval after the start of the last one with
# no failed mask (Unix seconds), from the pass's last look
# (`server/erasure/workers/reclaim.py`), and the monotonic time that reading stops being
# reported.
_compaction_due = 0.0
_compaction_due_until = 0.0

# The approved live operations of ready registrations whose last golden-parameter probe
# failed, from the probe phase of the live_registration_check pass
# (`server/live/workers/checks.py`), and the monotonic time that reading stops being
# reported.
_live_probe_failing = 0
_live_probe_failing_until = 0.0

# The security canary's newest round as each server process's Health snapshot last read it
# (`server/insights/app/security_canary.py`): its checks that failed or did not run (None
# with the canary off), when the newest round that passed started (Unix seconds, None
# when none did), and the monotonic time the reading stops being reported, under their lock.
_canary_lock = threading.Lock()
_canary_failing: int | None = None
_canary_last_pass: float | None = None
_canary_until = 0.0

# (table, rows queued, seconds the oldest queued row has waited or None) of each table a
# process batches after a read's answer; `read_batch` registers its reader, which this
# module may not import.
QueueLevels = Callable[[], Iterable[tuple[str, int, float | None]]]
_queue_readers: list[QueueLevels] = []


class _TTLCache:
    """Single-value cache so gauge callbacks don't hammer — or wait on — ClickHouse.

    The metric reader exports every 3s. Gauge callbacks that query CH would
    otherwise issue ~20 queries/minute each, forever, to populate a number
    that changes slowly. Backlogs and row counts are fine to see at 30s
    resolution.

    The refresh is stale-while-revalidate in a background thread, never inline.
    The producer behind the state gauges is a multi-join FINAL query against CH
    Cloud that routinely takes longer than the reader's 2.5s export timeout, and
    the callback runs inside `collect()` — producing inline would mean a
    `MetricsTimeoutError` and a dropped export cycle (all instruments, not just
    the gauges) on every cache expiry.
    `get()` returns the last value immediately (None before the first refresh
    lands, and while the producer's `reads_here` says this process does not export it:
    a census off the lease, `_census_only`, or a worker's reading gone stale; observers
    must render it as "no observation", not 0) and
    kicks off at most one refresh once the TTL has lapsed.
    """

    def __init__(self, ttl_s: float, producer: Callable[[], Any]) -> None:
        self._ttl = ttl_s
        self._producer = producer
        # Whether this process exports the producer's value: a census's lease check
        # (`otel_probes._census_only`), or the freshness of a reading a worker holds.
        self._reads_here: Callable[[], bool] | None = getattr(producer, "reads_here", None)
        self._value: Any = None
        self._fetched_at = 0.0
        self._refreshing = False
        self._lock = threading.Lock()

    def _refresh(self) -> None:
        failed = False
        try:
            v = self._producer()
        except Exception as e:  # noqa: BLE001 — never let telemetry break anything
            log.debug("gauge producer failed: %s", e)
            v, failed = None, True
        with self._lock:
            # A failed probe keeps the last reading; a None answer (off the lease) clears it.
            if not failed:
                self._value = v
            # Failures back off for one TTL; skipped censuses remain due.
            skipped = v is None and not failed
            self._fetched_at = 0.0 if skipped else time.monotonic()
            self._refreshing = False

    def get(self) -> Any:
        start = False
        with self._lock:
            # A value this process does not export (a census another process takes, a
            # stale reading) is dropped, whatever it read before. In memory, no ClickHouse.
            # Once it exports again, the first read is never fetched and refreshes at once.
            if self._reads_here is not None and not self._reads_here():
                self._value, self._fetched_at = None, 0.0
                return None
            # "Never fetched" is always due: monotonic() counts from boot, so on
            # a host up for less than one TTL (a fresh CI runner, a container
            # started right after a reboot) `now - 0.0 >= ttl` is false and a
            # 15-minute cache would take no first refresh.
            never = self._fetched_at <= 0.0
            if not self._refreshing and (
                never or (time.monotonic() - self._fetched_at) >= self._ttl
            ):
                self._refreshing = start = True
            value = self._value
        if start:
            threading.Thread(target=self._refresh, name="loom-gauge-refresh", daemon=True).start()
        return value


# A census probe returns {key: [(value, {attr: val}), ...]}: one series per bounded
# attribute set (a tier, a table), never per tenant.
CodeSeries = dict[str, list[tuple[float, dict[str, str]]]]


# The storage housekeeping readings, one series per table
# (`loom.table`, a closed list in otel_probes.STORAGE_TABLES) or per refreshable view
# (`loom.view`). Each row names the threshold an operator DROP step waits on.
_STORAGE_GAUGES: tuple[tuple[str, str, str, str], ...] = (
    (
        "loom.ch.table.rows_per_mark",
        "storage_rows_per_mark",
        "sum(rows) / sum(marks) over the active parts of a table ("
        "index_granularity = 256): granularity lands on merge, "
        "so parts written at a coarser granularity read higher until they merge",
        "1",
    ),
    (
        "loom.ch.table.active_parts",
        "storage_active_parts",
        "Active parts of a housekept table",
        "1",
    ),
    (
        "loom.ch.table.wide_parts",
        "storage_wide_parts",
        "Active Wide parts of a table (parts from 128 MiB are written Wide on their next merge)",
        "1",
    ),
    (
        "loom.ch.table.patch_parts",
        "storage_patch_parts",
        "Active patch parts per table; the live vector table must read 0",
        "1",
    ),
    (
        "loom.ch.table.bytes_on_disk",
        "storage_bytes_on_disk",
        "Bytes on disk of the active parts of a housekept table — what a "
        "DROP TABLE of the dead twin gives back",
        "By",
    ),
    (
        "loom.ch.view_refresh.scheduled",
        "storage_view_refresh_scheduled",
        "1 while a refreshable view is Scheduled with no exception, else 0",
        "1",
    ),
    (
        "loom.ch.view_refresh.age_s",
        "storage_view_refresh_age_s",
        "Seconds since a refreshable view's last successful refresh; over 120 "
        "on a one-minute view is a stalled refresh",
        "s",
    ),
    (
        "loom.sli.degraded_namespaces",
        "sli_degraded_namespaces",
        "Namespaces over 10% server faults or slow successes in 15 minutes, "
        "by reason, with at least 20 requests or 20 successes respectively",
        "{namespace}",
    ),
    (
        "loom.sli.degraded_orgs",
        "sli_degraded_orgs",
        "Organizations over 10% server faults or slow successes in 15 minutes, "
        "by reason, with at least 20 requests or 20 successes respectively",
        "{organization}",
    ),
    (
        "loom.sli.namespace_check_time",
        "sli_namespace_check_time",
        "Unix time of the last successful namespace health check",
        "s",
    ),
    (
        "loom.sli.rollup_lag_s",
        "sli_rollup_lag_s",
        "Seconds loom_telemetry.sli_minute's mark trailed now at the last storage "
        "probe (every five minutes, on the workers-lease holder): about 70 to 130 "
        "when current; more is a rollup catching up, whose newest minutes read empty",
        "s",
    ),
    (
        "loom.sli.rollup_missed_rows",
        "sli_rollup_missed_rows",
        "Ledger request rows of the last day the SLI rollup's mark passed before "
        "their insert committed, so loom_telemetry.sli_minute never counts them "
        "(storage probe, every five minutes); above 0 the SLIs undercount",
        "1",
    ),
    (
        "loom.cost.rollup_missed_rows",
        "cost_rollup_missed_rows",
        "Ledger rows the cost rollup will never count: rows of the last two days its "
        "month's mark passed before their insert committed, and rows taken in the last "
        "day dated before the two months it folds (storage probe, every five minutes). "
        "Affects cost.summary and dashboards, not budgets, which read "
        "loom.agent_spend_hourly",
        "1",
    ),
    (
        "loom.knowledge.entity_catalog_held_partitions",
        "entity_catalog_held",
        "Entity catalogue partitions held by the removal guard across the deployment; 0 when none",
        "{partition}",
    ),
    (
        "loom.budget.rollup_missed_usd",
        "budget_rollup_missed_usd",
        "Paid ledger spend (USD) of the three hours before loom.agent_spend_hourly's "
        "mark whose insert committed after the mark had passed it, so the cost-cap "
        "reads never count it (storage probe, every five minutes); above 0 the caps "
        "undercount",
        "USD",
    ),
)


def _register_storage_gauges(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """Storage housekeeping gauges. No probe, no gauges.
    Cached five minutes: system.parts metadata, moving on merges."""
    if probe is None:
        return
    cache = _TTLCache(300.0, probe)
    for name, key, description, unit in _STORAGE_GAUGES:
        meter.create_observable_gauge(
            name=name,
            callbacks=[_cached_series(cache, key)],
            description=description,
            unit=unit,
        )


def _register_slack_follow_gauge(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """The Slack sources' follow lag. No probe, no gauge. Cached five minutes."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.knowledge.slack_follow_lag_seconds",
        callbacks=[_cached_series(_TTLCache(300.0, probe), "slack_follow_lag_s")],
        description="Seconds since the oldest follow-the-store time of the active Slack "
        "sources, by check (walk: slack_changes_reflected_at; recent_replies: "
        "slack_reply_edits_reflected_at), and the seconds the longest waiting followed "
        "channel has waited for its notice past knowledge_source_pending_notice_incident_days "
        "(notice_overdue: 0 inside it, no point when none waits); nothing while source sync "
        "is off, nor under the Postgres authority outside the process that runs the source "
        "sync worker or without its fresh reading",
        unit="s",
    )


def _register_unshare_gauge(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """How far past its unshare bound the furthest page store source is. No probe, no
    gauge. Cached five minutes."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.knowledge.unshare_pass_overdue_seconds",
        callbacks=[_cached_series(_TTLCache(300.0, probe), "unshare_overdue_s")],
        description="Seconds the page store source furthest past its unshare bound is past "
        "it; 0 when every one is inside its bound",
        unit="s",
    )


def _register_requalify_gauge(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """The worker sources whose qualification lost a word. No probe, no gauge. Cached
    five minutes."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.source.requalify_sources",
        callbacks=[_cached_series(_TTLCache(300.0, probe), "requalify_sources")],
        description="Active sources assigned to a worker subject whose last qualification "
        "run no longer proves a capability word an earlier run under the same spec proved, "
        "as their newest catalogue contract row says",
        unit="{source}",
    )


def _register_recording_stall_gauge(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """How long the recording sources that read by scope have advanced no window. No
    probe, no gauge. Cached five minutes."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.knowledge.recording_window_stall_ratio",
        callbacks=[_cached_series(_TTLCache(300.0, probe), "recording_window_stall")],
        description="The longest time since an active recording source that reads by scope "
        "listed a window to its end (window_advanced_at), in "
        "knowledge_source_sync_full_interval_seconds; nothing while source sync is off, when "
        "no such source holds a time, or under the Postgres authority",
        unit="1",
    )


def _register_permission_recheck_gauge(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """The share of permission rechecks that could not be checked live, by source kind.
    No probe, no gauge. Cached five minutes."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.knowledge.permission_recheck_unavailable_ratio",
        callbacks=[_cached_series(_TTLCache(300.0, probe), "permission_recheck_unavailable")],
        description="Share of the last 15 minutes' live permission rechecks "
        "(recheck_permissions) that could not be checked, so their hits were served as last "
        "synced, by source kind; no point for a kind with fewer than 20 rechecks, nor "
        "outside the process that holds the supervisor lease",
        unit="1",
    )


def _register_agent_trust_gauges(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """The workload trusts' deployment totals. No probe, no gauges. Cached five minutes."""
    if probe is None:
        return
    cache = _TTLCache(300.0, probe)
    for name, key, description, unit in (
        (
            "loom.auth.trust_agents",
            "agent_trust_agents",
            "Live agents of the active workload trusts (a released one does not count), "
            "as each trust's --max-agents counts them",
            "{agent}",
        ),
        (
            "loom.auth.trusts",
            "agent_trusts",
            "Active workload trusts with an agent claim",
            "{trust}",
        ),
        (
            "loom.auth.trusts_at_cap",
            "agent_trusts_at_cap",
            "Active workload trusts that have made their --max-agents; every new agent of "
            "such a trust is refused",
            "{trust}",
        ),
        (
            "loom.auth.trusts_surging",
            "agent_trusts_surging",
            "Active workload trusts that made LOOM_OTEL_TRUST_SURGE_AGENTS agents or more in "
            "the last LOOM_OTEL_TRUST_SURGE_WINDOW_S seconds: a leaked issuer key or a "
            "runaway control plane",
            "{trust}",
        ),
    ):
        meter.create_observable_gauge(
            name=name, callbacks=[_cached_series(cache, key)], description=description, unit=unit
        )


def _register_index_cache_gauges(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """The document index reads of the last ten minutes and their vector index cache
    misses, per ClickHouse replica. No probe, no gauges. Cached one minute."""
    if probe is None:
        return
    cache = _TTLCache(60.0, probe)
    meter.create_observable_gauge(
        name="loom.vector_index.document_reads",
        callbacks=[_cached_series(cache, "document_index_reads")],
        description="Statements of the last 10 minutes that read the document vector index "
        "(loom.chunk_vectors) for an op, not for its build, by ClickHouse replica",
        unit="{read}",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.document_cache_misses",
        callbacks=[_cached_series(cache, "document_index_cache_misses")],
        description="VectorSimilarityIndexCacheMisses of those statements, by ClickHouse "
        "replica: one graph a part, so a read misses once for each part whose graph the "
        "replica did not hold",
        unit="{miss}",
    )


def _register_backup_gauges(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """Each table group's age from its newest restorable backup, and its recovery point,
    which `LoomBackupOld` compares. No probe, no gauges; a group with no backup row has no
    series. Cached one minute."""
    if probe is None:
        return
    cache = _TTLCache(60.0, probe)
    meter.create_observable_gauge(
        name="loom.backup.point_age_seconds",
        callbacks=[_cached_series(cache, "backup_point_age_seconds")],
        description="Seconds since the newest restorable backup of a table group: its newest "
        "completed point at the newest migration head every group has one at, else its "
        "oldest point of any status",
        unit="s",
    )
    meter.create_observable_gauge(
        name="loom.backup.recovery_point_seconds",
        callbacks=[_cached_series(cache, "backup_recovery_point_seconds")],
        description="The recovery point of a table group: the most data a restore of its "
        "newest restorable backup may lose",
        unit="s",
    )


def _register_restore_drill_gauge(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """Whether the newest restore drill failed, which `LoomRestoreDrillFailed` reads. No
    probe, no gauge; a deployment with no drill row has no series. Cached one minute."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.restore_drill.failed",
        callbacks=[_cached_series(_TTLCache(60.0, probe), "restore_drill_failed")],
        description="1 when the newest restore drill recorded in loom.backup_points failed, "
        "0 when it passed; no point while none is recorded",
        unit="1",
    )


def _register_replica_gauges(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """The ClickHouse replicas that are not active, which `LoomReplicaDown` reads. No
    probe, no gauge. Cached 30 seconds."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.clickhouse.replicas_inactive",
        callbacks=[_cached_series(_TTLCache(30.0, probe), "replicas_inactive")],
        description="ClickHouse replicas of the read receipts' table that Keeper does not "
        "count active: 0 on one server and on shared storage; no point when the layout "
        "cannot be read",
        unit="{replica}",
    )


def _register_search_leg_gauges(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """Each search leg's searches of the last ten minutes and the median and 95th
    percentile of their ClickHouse CPU seconds. No probe, no gauges. Cached one minute."""
    if probe is None:
        return
    cache = _TTLCache(60.0, probe)
    meter.create_observable_gauge(
        name="loom.search.leg_cpu_seconds",
        callbacks=[_cached_series(cache, "search_leg_cpu_seconds")],
        description="ClickHouse CPU seconds one search spent in a leg over the last 10 "
        "minutes, by leg and quantile (0.5|0.95), from every replica's query log",
        unit="s",
    )
    meter.create_observable_gauge(
        name="loom.search.leg_searches",
        callbacks=[_cached_series(cache, "search_leg_searches")],
        description="Searches whose statements read in a leg over the last 10 minutes, by leg",
        unit="{search}",
    )


def _register_decision_strata_gauge(meter: Any, probe: Callable[[], CodeSeries] | None) -> None:
    """The decision strata below the quality gate, per origin. No probe, no gauge. Cached
    five minutes: a report moves it, at an admin's request."""
    if probe is None:
        return
    meter.create_observable_gauge(
        name="loom.decision.stratum.below_gate",
        callbacks=[_cached_series(_TTLCache(300.0, probe), "decision_strata_below_gate")],
        description="Namespaces whose open decision stratum task's latest report has a "
        "figure below the decision quality gate for this `origin`; 0 for an origin none has",
        unit="{namespace}",
    )


def _cached_series(cache: _TTLCache | None, key: str) -> Callable[[Any], Any]:
    """A gauge callback reading one attributed series out of a TTL cache."""

    def _cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        data = (cache.get() if cache is not None else None) or {}
        return [Observation(v, attributes=a) for v, a in data.get(key, [])]

    return _cb


def _level_reading(cache: _TTLCache, key: str) -> Callable[[Any], Any]:
    """A gauge callback reading one unattributed level out of the state probe's cache."""

    def _cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        data = cache.get() or {}
        v = data.get(key)
        return [Observation(v)] if v is not None else []

    return _cb


# When this process started, for the audit verify lag before any progress row exists.
_PROCESS_STARTED = time.time()


def _audit_verify_lag_reading(cache: _TTLCache) -> Callable[[Any], Any]:
    """Seconds since the oldest audit window the verifier has yet to verify, read from
    its durable progress row, so every process reports it whichever one runs the
    verifier, or none does. With no progress row, the seconds since this process
    started; nothing while the verifier is off or before the first reading."""

    def _cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        if not _settings.audit_verifier_enabled:
            return []
        data = cache.get() or {}
        if "audit_verify_open_since" not in data:
            return []
        since = data["audit_verify_open_since"] or _PROCESS_STARTED
        return [Observation(max(time.time() - since, 0.0))]

    return _cb


def _register_backlog_gauges(meter: Any, _reading: Callable[[str], Callable[[Any], Any]]) -> None:
    """Embedding backlog and vector table rows, from the state probe."""
    meter.create_observable_gauge(
        name="loom.embed.pending",
        callbacks=[_reading("embed_pending")],
        description="Live memories that get an embedding and have no vector yet "
        "(episodic, profile and high memories never do) — worker backlog",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.vectors.stored_rows",
        callbacks=[_reading("vectors_stored_rows")],
        description="Rows in the active parts of loom.memory_embeddings, unmerged "
        "versions and tombstoned rows included, as a brute-force scan reads them; "
        "from the parts' metadata",
        unit="{row}",
    )


def _register_process_gauges(meter: Any) -> None:
    """File descriptors, the ClickHouse slot gate, the usage meter's unlanded age, the
    event loop's lag and, under the Postgres authority, the Postgres connections of this
    process; no store is touched."""

    # Process descriptors: fd exhaustion otherwise first shows as every
    # embedding pass failing. Each process
    # reports its own count against its soft limit, so a leak reads as a
    # rising line hours before EMFILE. No store is touched.
    def _fd_cb(which: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            open_fds, limit = process_fd_reading()
            value = open_fds if which == "open" else limit
            if value < 0:
                return []
            return [Observation(value)]

        return _cb

    meter.create_observable_gauge(
        name="loom.process.open_fds",
        callbacks=[_fd_cb("open")],
        description="Open file descriptors in this server process; a rising "
        "line is a leak, EMFILE follows when it meets loom.process.fd_limit",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.process.fd_limit",
        callbacks=[_fd_cb("limit")],
        description="Soft file-descriptor limit of this server process",
        unit="1",
    )

    # The disk under the data directory (var/: the code mirrors and checkouts).
    # A repository repack can fill it, and then every write on the host fails;
    # free bytes against total is the alarm's input.
    def _disk_cb(which: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            free, total = data_disk_reading()
            value = free if which == "free" else total
            if value < 0:
                return []
            return [Observation(value, attributes={"loom.disk.path": "var"})]

        return _cb

    meter.create_observable_gauge(
        name="loom.host.disk.free_bytes",
        callbacks=[_disk_cb("free")],
        description="Bytes free to the server on the disk that holds var/; "
        "at zero every write on the host fails",
        unit="By",
    )
    meter.create_observable_gauge(
        name="loom.host.disk.total_bytes",
        callbacks=[_disk_cb("total")],
        description="Size of the disk that holds var/",
        unit="By",
    )

    # The ClickHouse slot gate of this process — one semaphore the size of the connection
    # pool. `waiters` above zero for more than a moment is the process running out of
    # connections; `overloaded_total` counts the statements refused with 503 OVERLOADED
    # before they were sent (no pool slot, or no share slot within the class deadline);
    # `timeouts_total` the statements cut at their class deadline; `share_in_use` and
    # `share_waiters` the pool's share (`bulk_share()`). Cumulative counters read as gauges
    # so a panel can `delta()` them; no store is touched.
    def _pool_cb(key: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            from server.core.ch import pool_reading

            return [Observation(int(pool_reading().get(key, 0)))]

        return _cb

    for key, desc in (
        ("in_use", "Pooled ClickHouse connections in use by this process"),
        ("waiters", "Statements waiting for a ClickHouse pool slot in this process"),
        ("share_in_use", "Slots of the pool's share in use by this process"),
        ("share_waiters", "Statements waiting for a slot of the pool's share in this process"),
        ("overloaded_total", "Statements refused with 503 OVERLOADED (cumulative)"),
        ("timeouts_total", "Statements cut at their class deadline (cumulative)"),
    ):
        meter.create_observable_gauge(
            name=f"loom.ch.pool.{key}",
            callbacks=[_pool_cb(key)],
            description=desc,
            unit="1",
        )

    # The process admission pools (server/core/admission.py): what each holds, the
    # requests each refused (cumulative, by reason; too_large is a 413), and the request
    # pool's refusals by the op's class (cumulative, by criticality).
    def _admission_cb(key: str, label: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            from server.core.admission import reading

            return [Observation(n, attributes={label: name}) for name, n in reading()[key].items()]

        return _cb

    meter.create_observable_gauge(
        name="loom.admission.in_use",
        callbacks=[_admission_cb("in_use", "pool")],
        description="What this process's admission pools hold, by pool: requests, held "
        "calls and uploads in flight, body and upload bytes reserved",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.admission.refused_total",
        callbacks=[_admission_cb("refused_total", "reason")],
        description="Requests this process refused with 429 SERVER_BUSY, by the pool that "
        "refused them (requests includes batch and background requests refused at their "
        "share of the pool) or tenant_reserve when the pool's tenant reserve refused the org, "
        "or with 413 for a body larger than its pool less the tenant reserve (too_large); "
        "cumulative",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.admission.shed_total",
        callbacks=[_admission_cb("shed_total", "criticality")],
        description="Requests this process's request pool refused with 429 SERVER_BUSY, by "
        "their op's class: batch and background past their share of the pool, interactive "
        "when it was full; cumulative",
        unit="1",
    )

    # Idempotency key outcomes by op (server/core/idempotency.py), cumulative.
    def _replays_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core.idempotency import outcomes

        return [
            Observation(n, attributes={"loom.operation": op, "result": result})
            for (op, result), n in outcomes().items()
        ]

    meter.create_observable_gauge(
        name="loom.idempotent.replays_total",
        callbacks=[_replays_cb],
        description="Calls sent with an idempotency key, by op and result: replayed (the "
        "stored answer served), committed (an answer rebuilt from what an earlier send "
        "committed), conflict, in_progress, refused (the store did not answer) or "
        "store_failed (an answer not kept, so a resend runs again); cumulative",
        unit="1",
    )

    def _unlanded_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.observability import usage_meter

        return [Observation(round(usage_meter.unlanded_s(), 1))]

    meter.create_observable_gauge(
        name="loom.meter.unlanded_s",
        callbacks=[_unlanded_cb],
        description="Age, seconds, of this process's oldest usage-meter increment no "
        "flush has landed; 0 when every increment has landed",
        # an annotation unit: an OTLP-to-Prometheus export names it loom_meter_unlanded_s
        unit="{second}",
    )

    def _loop_lag_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.observability import loop_lag

        worst = loop_lag.take_worst_ms()
        return [] if worst is None else [Observation(round(worst, 1))]

    meter.create_observable_gauge(
        name="loom.event_loop.lag_ms",
        callbacks=[_loop_lag_cb],
        description="The longest a timer on this server process's event loop ran late "
        "since the last export: the wait a request sees before its time starts",
        unit="ms",
    )
    # Under the ClickHouse authority too: an erasure reaches a pre-copy's Postgres.
    if _settings.pg_dsn:
        _register_pg_pool_gauges(meter)
        _register_scan_pool_gauges(meter)


def _register_config_changed_gauge(meter: Any) -> None:
    """When the deployment last changed its build or a live setting: LoomAnswerQualityShift
    reads a rise in answers that are unsupported or failed a citation or name check only
    within a day of it. Both inputs are in memory; no store is touched. A process with no
    live read of the instance rows observes nothing, so its own start never reads as a
    change."""

    def _config_changed_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core import instances, runtime_overrides

        build_s = instances.build_started_s()
        if build_s is None:
            return []
        settings_s = runtime_overrides.newest_version_ns(runtime_overrides.SETTING) / 1e9
        return [Observation(max(build_s, settings_s))]

    meter.create_observable_gauge(
        name="loom.config.changed_at_seconds",
        callbacks=[_config_changed_cb],
        description="Unix time of the last change of the build or of a live setting: the "
        "first start of this build among the live processes, or the newest settings "
        "override set or cleared, whichever is later; nothing from a process with no live "
        "read of the instance rows",
        unit="s",
    )


def _register_pg_pool_gauges(meter: Any) -> None:
    """This process's Postgres connections (server/core/pg.py): the pool, the sessions
    it opens outside it by class, and the refusals of each with 503 OVERLOADED. A
    connect that fails is an outage, counted with POSTGRES_UNAVAILABLE, never here.
    Each process exports its own series under its service.instance.id (host:pid)."""

    def _pool_cb(key: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            from server.core.pg import pool_reading

            return [Observation(int(pool_reading()[key]))]

        return _cb

    for key, desc in (
        (
            "in_use",
            "Pooled Postgres connections in use by this process, excluding the latch proof "
            "connection",
        ),
        ("idle", "Pooled Postgres connections open and idle in this process"),
        (
            "size",
            "Pooled Postgres connections open in this process, including the latch proof "
            "and heartbeat connections",
        ),
        (
            "max",
            "Most pooled Postgres connections this process opens, excluding the latch proof "
            "and heartbeat connections",
        ),
        ("waiters", "Tasks waiting for a pooled Postgres connection in this process"),
        (
            "latch_proof_in_use",
            "Pooled Postgres connections this process's mirror latch proofs hold",
        ),
        (
            "latch_proof_max",
            "Pooled Postgres connections a serving process opens beside loom.pg.pool.max "
            "for its mirror latch proofs",
        ),
        ("heartbeat_in_use", "Pooled Postgres connections this process's heartbeat holds"),
        (
            "heartbeat_max",
            "Pooled Postgres connections a serving process opens beside loom.pg.pool.max "
            "for its instance heartbeat",
        ),
    ):
        meter.create_observable_gauge(
            name=f"loom.pg.pool.{key}", callbacks=[_pool_cb(key)], description=desc, unit="1"
        )

    def _dedicated_cb(key: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            from server.core.pg import pool_reading

            return [
                Observation(counts[key], attributes={"class": name})
                for name, counts in pool_reading()["dedicated"].items()
            ]

        return _cb

    meter.create_observable_gauge(
        name="loom.pg.dedicated.in_use",
        callbacks=[_dedicated_cb("in_use")],
        description="Postgres sessions this process holds open outside the pool, by class",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.pg.dedicated.max",
        callbacks=[_dedicated_cb("max")],
        description="Most Postgres sessions this process opens outside the pool, by class",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.pg.dedicated.idle_locks",
        callbacks=[_dedicated_cb("idle_locks")],
        description="Idle source lock sessions this process keeps for the next source "
        "write, counted in loom.pg.dedicated.in_use, by class",
        unit="1",
    )

    def _overloaded_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core.pg import pool_reading

        return [
            Observation(count, attributes={"kind": kind})
            for kind, count in pool_reading()["overloaded_total"].items()
        ]

    meter.create_observable_gauge(
        name="loom.pg.overloaded_total",
        callbacks=[_overloaded_cb],
        description="Waits for a pooled Postgres connection or a dedicated session that ran "
        "out, by kind (cumulative): a request's wait answers 503 OVERLOADED; proof counts "
        "retirement proofs that waited past their deadline",
        unit="1",
    )


def _register_scan_pool_gauges(meter: Any) -> None:
    """The cell's pool of search scan slots (server/core/scan_slots.py): each process
    exports the pool rows it holds, so their sum over the processes is the cell's."""

    def _pool_held_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core.scan_slots import pool_held

        return [Observation(pool_held())]

    def _pool_size_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        return [Observation(int(_settings.memory_search_cell_pool_slots))]

    meter.create_observable_gauge(
        name="loom.search.pool_slots_held",
        callbacks=[_pool_held_cb],
        description="Rows of the cell's pool of search scan slots this process holds",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.search.pool_slots",
        callbacks=[_pool_size_cb],
        description="Rows in the cell's pool of search scan slots "
        "(LOOM_MEMORY_SEARCH_CELL_POOL_SLOTS)",
        unit="1",
    )


def _register_rerank_gauges(meter: Any) -> None:
    """The skip share of a rerank endpoint's calls above which the LoomRerankSkipping
    alert fires: the setting in force, so the alert follows a live change."""

    def _share_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        return [Observation(float(_settings.knowledge_search_rerank_skip_incident_share))]

    meter.create_observable_gauge(
        name="loom.rerank.skip_incident_share",
        callbacks=[_share_cb],
        description="Share of a rerank endpoint's calls over 15 minutes that may time out or "
        "fail before LoomRerankSkipping fires (LOOM_KNOWLEDGE_SEARCH_RERANK_SKIP_INCIDENT_SHARE)",
        unit="1",
    )


def _register_read_batch_gauges(meter: Any) -> None:
    """The rows waiting in the process's read batch and the wait of the oldest, by table:
    process memory only, read from each `add_queue_reader` reader."""

    def depth(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        return [Observation(n, {"table": table}) for table, n, _age in _queue_levels()]

    def age(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        return [
            Observation(waited, {"table": table})
            for table, _n, waited in _queue_levels()
            if waited is not None
        ]

    meter.create_observable_gauge(
        name="loom.read_batch.queue_depth",
        callbacks=[depth],
        description="Rows waiting in the process's read batch, by table",
        unit="{row}",
    )
    meter.create_observable_gauge(
        name="loom.read_batch.queue_age_s",
        callbacks=[age],
        description="Seconds the oldest row waiting in the process's read batch has waited, "
        "by table; absent for a table with nothing queued",
        unit="s",
    )


def _queue_levels() -> list[tuple[str, int, float | None]]:
    """Every registered reader's levels; a reader that fails reports nothing."""
    out: list[tuple[str, int, float | None]] = []
    for reader in _queue_readers:
        try:
            out.extend(reader())
        except Exception:  # noqa: BLE001 — telemetry must never fail the export
            continue
    return out


def _register_store_gauges(meter: Any, _reading: Callable[[str], Callable[[Any], Any]]) -> None:
    """Mutations, patch parts, the audit checkpoint chain and the vector index."""
    meter.create_observable_gauge(
        name="loom.ch.mutations_pending",
        callbacks=[_reading("mutations_pending")],
        description="Unfinished ClickHouse mutations — a stuck ALTER shows here",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.memory_embeddings.patch_parts",
        callbacks=[_reading("memory_embeddings_patch_parts")],
        description="Active patch parts on loom.memory_embeddings: "
        "one switches the fact leg's codes-first read off; the read-side gate "
        "follows this count, so non-zero means a writer UPDATEs the table "
        "or a rebuild has not run",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.audit.checkpoint_lag_windows",
        callbacks=[_reading("audit_checkpoint_lag_windows")],
        description="One-hour windows the audit checkpoint chain has yet to seal; "
        "rising = sealer stalled, falling = backfill",
        unit="1",
    )
    # The HNSW index's two ledgers: what it costs (adds)
    # against what it serves (searches), plus the share of recent vector
    # reads that opened it. Per replica; see _probe_state.
    meter.create_observable_gauge(
        name="loom.vector_index.searches_total",
        callbacks=[_reading("usearch_searches_total")],
        description="Cumulative usearch searches on the probed replica; flat while "
        "tenant-filtered reads pre-filter past the index",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.adds_total",
        callbacks=[_reading("usearch_adds_total")],
        description="Cumulative vectors added to usearch graphs on the probed "
        "replica — the build cost the index charges on inserts and merges",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.reads_indexed_ratio",
        callbacks=[_reading("vector_reads_indexed_ratio")],
        description="Share of the last 30 min of memory_embeddings vector reads "
        "that opened the HNSW index (0 = brute force served them all)",
        unit="1",
    )

    def _failed_builds_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core.vectors.index.build import failed_builds

        return [
            Observation(n, attributes={"index": index, "reason": reason})
            for (index, reason), n in failed_builds().items()
        ]

    meter.create_observable_gauge(
        name="loom.vector_index.failed_builds_total",
        callbacks=[_failed_builds_cb],
        description="Vector index builds this process wrote as failed, by index table and "
        "reason (cumulative): recall_check_failed below the recall floor",
        unit="{build}",
    )

    def _cold_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core.vectors.index.warm import cold_scopes

        return [
            Observation(n, attributes={"index": index, "replica": replica})
            for index, by in cold_scopes().items()
            for replica, n in by.items()
        ]

    def _timeouts_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core.vectors.index.warm import read_timeouts

        return [Observation(n, attributes={"index": k}) for k, n in read_timeouts().items()]

    meter.create_observable_gauge(
        name="loom.vector_index.cold_scopes",
        callbacks=[_cold_cb],
        description="Vector indexes a search may read whose graphs a ClickHouse replica has "
        "not loaded since it started or dropped from its cache, by index table and replica, "
        "as this process's last build pass found them; their searches scan until it loads them. "
        "Replica unread counts every one of a pass that could not read the replica list",
        unit="{index}",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.read_timeouts_total",
        callbacks=[_timeouts_cb],
        description="Searches whose read of a vector index graph passed "
        "vector_index_read_timeout_ms and were answered by the scan, by index table "
        "(cumulative)",
        unit="{read}",
    )
    _register_vector_budget_gauges(meter)


def _latest_level(name: str) -> Any:
    """The deployment-wide level `name` (`limit` or `used`) as the build pass that read
    it here last found it, None when none did lately. A pass of an index with no
    namespace to build reads neither, and leaves them to the other index's pass."""
    from server.core.vectors.index.budget import levels

    found = [v for v in levels().values() if getattr(v, name) is not None]
    return getattr(max(found, key=lambda v: v.at), name) if found else None


def _register_vector_budget_gauges(meter: Any) -> None:
    """The vector index memory budget, as this process's build passes last read it: a
    process that runs no build pass reports none."""
    from opentelemetry.metrics import Observation

    def _budget_cb(_options: Any) -> Any:
        limit = _latest_level("limit")
        return [] if limit is None else [Observation(limit)]

    def _used_cb(_options: Any) -> Any:
        used = _latest_level("used")
        return [] if used is None else [Observation(used)]

    def _loaded_cb(_options: Any) -> Any:
        from server.core.vectors.index.budget import levels

        return [Observation(v.loaded, attributes={"index": k}) for k, v in levels().items()]

    def _waiting_cb(_options: Any) -> Any:
        from server.core.vectors.index.budget import levels

        return [
            Observation(n, attributes={"index": k, "state": state})
            for k, v in levels().items()
            for state, n in (("queued", v.queued), ("held", v.held))
        ]

    def _disagreed_cb(_options: Any) -> Any:
        from server.core.vectors.index.budget import disagreed

        return [Observation(n, attributes={"index": k}) for k, n in disagreed().items()]

    meter.create_observable_gauge(
        name="loom.vector_index.budget_bytes",
        callbacks=[_budget_cb],
        description="The vector index memory budget: vector_index_memory_budget_bytes, or 80% "
        "of the replica's vector index cache while it is unset; 0 with every index off",
        unit="By",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.budget_used_bytes",
        callbacks=[_used_cb],
        description="The loaded bytes of every vector index graph a search may load, as the "
        "builds counted them; above loom.vector_index.budget_bytes new builds are held",
        unit="By",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.loaded_bytes",
        callbacks=[_loaded_cb],
        description="The loaded bytes of one index table's graphs, by index table",
        unit="By",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.builds_waiting",
        callbacks=[_waiting_cb],
        description="Vector index builds waiting after the last pass, by index table and "
        "state: queued for a build slot, held for room in the memory budget",
        unit="{build}",
    )
    meter.create_observable_gauge(
        name="loom.vector_index.loaded_bytes_disagreed_total",
        callbacks=[_disagreed_cb],
        description="Vector index cache growths a build measured outside the band of its "
        "block model, which kept the model (cumulative), by index table",
        unit="{build}",
    )

    def _fresh_cb(_options: Any) -> Any:
        from server.core.vectors.index.budget import fresh_rows

        return [Observation(n, attributes={"class": k}) for k, n in fresh_rows().items()]

    meter.create_observable_gauge(
        name="loom.vector_ivf.fresh_rows",
        callbacks=[_fresh_cb],
        description="The largest fresh tier of a clustered coded copy at the last count: rows "
        "of no cluster, which every search of the namespace reads, by vector class",
        unit="{row}",
    )


def _register_integrity_gauges(meter: Any, _reading: Callable[[str], Callable[[Any], Any]]) -> None:
    """Invariants of the stored data, from the state probe."""
    # --- invariants ------------------------------------------------------
    #
    # These answer "is the data self-consistent", not "how much work is
    # queued". Each description says whether ordinary data reads 0; where it
    # does, a non-zero value is a bug that has already happened.
    meter.create_observable_gauge(
        name="loom.integrity.divergent_entities",
        callbacks=[_reading("divergent_entities")],
        description="Memories whose entities differ between loom.memory and "
        "loom.memory_embeddings — one copy is wrong and which reader you are "
        "decides what you see. Reads above 0 on ordinary data until the entity "
        "extractor's heal copies the entities onto the search documents a write "
        "could not see yet.",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.integrity.orphan_vectors",
        callbacks=[_reading("orphan_vectors")],
        description="Embedded vectors whose memory row is gone — search can "
        "return a hit that resolves to nothing. Should be 0.",
        unit="1",
    )
    # Erasure residue, and the edges deletes keep: only erasure removes entity edges.
    meter.create_observable_gauge(
        name="loom.integrity.orphan_graph_namespaces",
        callbacks=[_reading("orphan_graph_namespaces")],
        description="Namespaces holding entity edges with no live memory and "
        "no live knowledge chunk. Reads above 0 on ordinary data once a "
        "namespace's memories and documents are all deleted: only erasure "
        "removes edges, so an erasure that stopped before its graph step counts too.",
        unit="1",
    )
    # Registry census: live memory with no owner row.
    # Both read 0 only when every namespace holding live rows has a
    # loom.namespaces row (owner, kind, retention policy).
    meter.create_observable_gauge(
        name="loom.integrity.live_ns_unregistered",
        callbacks=[_reading("live_ns_unregistered")],
        description="Namespaces holding live memory rows with no loom.namespaces "
        "row — no owner, kind or retention policy. Should be 0.",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.integrity.live_rows_unregistered",
        callbacks=[_reading("live_rows_unregistered")],
        description="Live memory rows in namespaces with no loom.namespaces row. Should be 0.",
        unit="1",
    )

    # Row-level invariants. `loom integrity-repair` reads
    # the same statements and re-emits the dim-0 rows.
    meter.create_observable_gauge(
        name="loom.integrity.dim0_with_vector",
        callbacks=[_reading("dim0_with_vector")],
        description="Embedding rows holding a vector with embedding_dim = 0 — "
        "stored, embedded, and excluded by every search leg's dim predicate. "
        "Should be 0; `loom integrity-repair --apply` re-emits them.",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.integrity.tombstone_status_drift",
        callbacks=[_reading("tombstone_status_drift")],
        description="Memory rows with tombstoned_at set and status != tombstoned "
        "— dead to readers, alive to anything grouping by status. "
        "Reads above 0 on ordinary data: the expiry sweep's and memory.clear's "
        "tombstones keep the row's status.",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.integrity.active_past_valid_to",
        callbacks=[_reading("active_past_valid_to")],
        description="Active memory rows whose own valid_to has passed. "
        "Reads above 0 on ordinary data: nothing retires a row when its valid_to passes.",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.integrity.high_with_embedding",
        callbacks=[_reading("high_with_embedding")],
        description="Live high-sensitivity memory rows that still have a live "
        "embedding row — a high value one similarity query away. "
        "Should be 0.",
        unit="1",
    )
    # Read from the relink worker's last pass, which links what it finds.
    meter.create_observable_gauge(
        name="loom.integrity.graph_facts_unlinked",
        callbacks=[_reading("graph_facts_unlinked")],
        description="Graph facts the last relink pass found with no row link at their "
        "memory's current value, and linked, plus the row links it found without their "
        "row's sort key, and keyed. Should be 0 from the pass after.",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.integrity.census_walk_seconds",
        callbacks=[_reading("census_walk_seconds")],
        description="How long the integrity census's last finished walk over every "
        "org took: an invariant that reads 0 was read within the last two walks",
        unit="s",
    )


# The fleet tier-lag gauges the code probe exports, one series per tier the
# deployment runs (zeros included), counted over the entries with no tenant-owned
# failing record on the tier.
_CODE_LAG_GAUGES: tuple[tuple[str, str, str, str], ...] = (
    (
        "loom.code.tiers_behind",
        "code_tiers_behind",
        "Entries running a tier whose lag, counted by the ingest pass against the tip it "
        "last fetched, is above LOOM_CODE_STALE_AFTER_COMMITS",
        "{entry}",
    ),
    (
        "loom.code.tiers_measured",
        "code_tiers_measured",
        "Entries running a tier whose lag is known (fetched within two ingest passes, "
        "each LOOM_CODE_INGEST_INTERVAL_SECONDS plus LOOM_CODE_INGEST_MAX_PASS_SECONDS, "
        "and counted against that tip)",
        "{entry}",
    ),
    (
        "loom.code.tiers_unmeasured",
        "code_tiers_unmeasured",
        "Entries running a tier whose lag is not known: not fetched within two ingest "
        "passes, not counted yet, or a count that failed",
        "{entry}",
    ),
    (
        "loom.code.tiers_behind_orgs",
        "code_tiers_behind_orgs",
        "Distinct orgs among the entries loom.code.tiers_behind counts",
        "{org}",
    ),
    (
        "loom.code.tiers_unmeasured_orgs",
        "code_tiers_unmeasured_orgs",
        "Distinct orgs among the entries loom.code.tiers_unmeasured counts",
        "{org}",
    ),
    (
        "loom.code.entries_with_stale_files",
        "code_entries_with_stale_files",
        "Entries whose last content reconciliation found more stale paths than one "
        "reconcile pass heals (LOOM_CODE_RECONCILE_HEAL_PER_PASS): drift outpaces repair",
        "{entry}",
    ),
)


def _register_code_plane_gauges(meter: Any, series: Callable[[str], Callable[[Any], Any]]) -> None:
    """The fleet code-plane counts of the code probe, and the repo config's errors."""
    for name, key, description, unit in _CODE_LAG_GAUGES:
        meter.create_observable_gauge(
            name=name, callbacks=[series(key)], description=description, unit=unit
        )

    # A configuration error is a state: it is logged once per process and
    # this gauge carries whether it still holds.
    def _repos_config_errors_cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.observability.state_inputs import state_inputs

        n = state_inputs().repos_config_errors()
        return [Observation(n)] if n is not None else []

    meter.create_observable_gauge(
        name="loom.code.repos_config_errors",
        callbacks=[_repos_config_errors_cb],
        description="Conditions in LOOM_CODE_REPOS_JSON this process could not "
        "use at its last configured_repos() call: invalid JSON (the scalar "
        "single-repo fallback is in force), a nameless entry, a duplicate "
        "namespace. 0 = the configuration parsed clean; no observation = "
        "not evaluated yet in this process. Each condition is logged once.",
        unit="1",
    )


def _register_worker_gauges(meter: Any) -> None:
    """Supervised worker failures and walks, the ages of after-write steps, what the
    workers' passes last read, and the Langfuse breaker; no store is touched."""

    def _streaks(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _worker_failure_lock:
            items = list(_worker_failure_streaks.items())
        return [Observation(n, attributes={"worker": w}) for w, n in items]

    meter.create_observable_gauge(
        name="loom.worker.consecutive_failures",
        callbacks=[_streaks],
        description="Current run of consecutive failed passes per "
        "supervised worker (0 = healthy). The supervisor logs DEGRADED "
        "at 3; this is the alertable form of that line.",
        unit="1",
    )

    def _partials(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _worker_failure_lock:
            items = list(_worker_partial_failures.items())
        return [Observation(n, attributes={"worker": w}) for w, n in items]

    meter.create_observable_gauge(
        name="loom.worker.partial_failures",
        callbacks=[_partials],
        description="Failures the most recent completed pass noted and "
        "survived (pass_context.note_failure), per supervised worker. "
        "0 = the last pass was clean.",
        unit="1",
    )

    meter.create_observable_gauge(
        name="loom.repair.walk_age_seconds",
        callbacks=[_repair_walk_ages],
        description="Seconds since the current walk of a repair scan over loom.memory "
        "began, per worker (embedding_worker, entity_extractor). It grows past the "
        "walk's usual length when the walk stalls.",
        unit="s",
    )

    meter.create_observable_gauge(
        name="loom.after_write.oldest_step_seconds",
        callbacks=[_oldest_steps],
        description="Age of this process's oldest unfinished step of each kind that "
        "after_write.schedule queued (not detached), from its queueing; 0 for a step it "
        "queued before with none running.",
        unit="s",
    )

    _register_governance_gauges(meter)
    _register_document_purge_gauge(meter)
    _register_transcription_gauge(meter)
    _register_embed_repair_gauge(meter)
    _register_quota_gauge(meter)
    _register_source_governance_gauges(meter)
    _register_decision_cascade_gauges(meter)
    _register_erasure_gauges(meter)
    _register_live_and_credential_gauges(meter)

    # Breaker state needs no CH round-trip, so it gets its own callback.
    def _breaker(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        try:
            from server.observability.langfuse_scores import circuit_status

            state = circuit_status().get("state", "CLOSED")
        except Exception:  # noqa: BLE001 — breaker read must not fail export
            return []
        # 0 CLOSED (healthy) / 1 HALF_OPEN (probing) / 2 OPEN (dropping)
        code = {"CLOSED": 0, "HALF_OPEN": 1, "OPEN": 2}.get(state, 0)
        return [Observation(code)]

    meter.create_observable_gauge(
        name="loom.langfuse.breaker",
        callbacks=[_breaker],
        description="Langfuse score-POST breaker: 0=closed 1=half-open 2=open",
        unit="1",
    )


def _register_governance_gauges(meter: Any) -> None:
    """The labelled outputs waiting for review, as the `label_upkeep` pass last read them,
    each reported for an hour after that pass by its process."""

    meter.create_observable_gauge(
        name="loom.governance.labelled_awaiting_review",
        callbacks=[_labelled_backlog_items],
        description="Labelled outputs waiting for review (labelled_output worklist items) "
        "across every org, as the label_upkeep pass last read them. Reported for an hour "
        "after that pass, by its process.",
        unit="1",
    )

    meter.create_observable_gauge(
        name="loom.governance.labelled_awaiting_review_oldest_s",
        callbacks=[_labelled_backlog_age],
        description="Seconds the oldest labelled output has waited for review, as the "
        "label_upkeep pass last read it, aged since. 0 with none. Reported for an hour "
        "after that pass, by its process.",
        unit="s",
    )


def _register_document_purge_gauge(meter: Any) -> None:
    """The privacy purge's lag, as the `knowledge_document_purge` pass last read it."""

    meter.create_observable_gauge(
        name="loom.knowledge.purge.lag_s",
        callbacks=[_aged_lag(_purge_lag)],
        description="Seconds since the oldest document removed for privacy and not yet "
        "purged left every read, as the knowledge_document_purge pass last read it, aged "
        "since. 0 with none. Reported for an hour after that pass, by its process.",
        unit="s",
    )


def _register_transcription_gauge(meter: Any) -> None:
    """The age of the transcription queue, as the `knowledge_transcribe` pass last read
    it."""

    meter.create_observable_gauge(
        name="loom.knowledge.stt.queue_age_seconds",
        callbacks=[_stt_queue_age_reading],
        description="Seconds since the oldest job of an audio or video format still waiting "
        "for its transcript was queued, as the knowledge_transcribe pass last read it, aged "
        "since, by format (audio, video) and route: up when a route the format can go to "
        "declared it at that reading, down when none did or none could be read. 0 with none; "
        "mirrors, quota, spend and source_busy waits in force and the jobs of an org the "
        "passes refuse left out. Reported by its process until two of the pass's longest "
        "gaps between readings have passed, ten minutes at least.",
        unit="s",
    )


def _register_embed_repair_gauge(meter: Any) -> None:
    """The conversation embedding repair's lag, as the `conversation_embed_repair` pass
    last left it."""

    meter.create_observable_gauge(
        name="loom.conversation.embed_repair_lag_seconds",
        callbacks=[_aged_lag(_conversation_embed_lag)],
        description="Seconds the conversation embedding repair's last walk trailed the "
        "newest turn it takes (five minutes old), aged since; 0 when it caught up. Reported "
        "for an hour after that pass, by its process.",
        unit="s",
    )


def _register_quota_gauge(meter: Any) -> None:
    """The orgs near their limits, as the `org_usage_recount` pass last counted them."""

    meter.create_observable_gauge(
        name="loom.quota.orgs_near",
        callbacks=[_quota_near_orgs],
        description="Orgs holding 80% or more of their memories or documents limit under the "
        "Postgres authority, by unit, as the org_usage_recount pass last counted them. "
        "Reported for an hour after that pass, by its process.",
        unit="{org}",
    )


def _register_source_governance_gauges(meter: Any) -> None:
    """What the `knowledge_source_governance` pass last counted, each reported for an hour
    after that pass by its process."""

    meter.create_observable_gauge(
        name="loom.knowledge.revocation_purge_overdue",
        callbacks=[_revocation_overdue_entries],
        description="Rolling sources whose credential was revoked and whose copies are not "
        "all purged by their rolling_revocation_purge_s bound, as the "
        "knowledge_source_governance pass last counted them. Reported for an hour after "
        "that pass, by its process.",
        unit="{source}",
    )

    meter.create_observable_gauge(
        name="loom.source.tags_pending",
        callbacks=[_tags_pending_owners],
        description="Sources and repository document sets whose copies do not all carry "
        "their card's tags yet, as the knowledge_source_governance pass last left them; "
        "mirrored sources are not counted. Reported for an hour after that pass, by its "
        "process.",
        unit="{owner}",
    )

    meter.create_observable_gauge(
        name="loom.catalog.cards_probe_failing",
        callbacks=[_cards_probe_failing_sources],
        description="Active sources whose card's examples last failed or rely on a field "
        "their last complete listing lacked, as the knowledge_source_governance pass "
        "last counted them. Reported for an hour after that pass, by its process.",
        unit="{source}",
    )

    meter.create_observable_gauge(
        name="loom.knowledge.rolling_overdue_sources",
        callbacks=[_rolling_overdue_sources],
        description="Active rolling sources whose oldest copy waits past its re-derive age, "
        "as the knowledge_source_governance pass last counted them; each such copy is "
        "removed at its window less a day. Reported for an hour after that pass, by its "
        "process.",
        unit="{source}",
    )

    meter.create_observable_gauge(
        name="loom.extractors.below_floor",
        callbacks=[_extractors_below_floor_versions],
        description="Current source extractor versions whose audited precision's Wilson "
        "lower bound is below knowledge_extractor_precision_floor, so their links serve as "
        "leads, as the knowledge_source_governance pass last counted them. Reported for an "
        "hour after that pass, by its process.",
        unit="{version}",
    )


def _register_decision_cascade_gauges(meter: Any) -> None:
    """The `decision_cascade` pass's lags as it last read them, aged since."""

    meter.create_observable_gauge(
        name=CASCADE_LAG,
        callbacks=[_lineage_lag(CASCADE_LAG)],
        description="Seconds the decision cascade is behind: the oldest document that left "
        "every read while a decision mined from it is still served unjudged, a namespace "
        "left with work since, or a namespace a pass did not reach since its last visit. "
        "As the decision_cascade pass last read it, aged since; 0 with none.",
        unit="s",
    )

    meter.create_observable_gauge(
        name=DECISION_PURGE_LAG,
        callbacks=[_lineage_lag(DECISION_PURGE_LAG)],
        description="Seconds the oldest mined decision removed for privacy has waited for its "
        "purge since it left every read, as the decision_cascade pass last read it, aged "
        "since. 0 with none.",
        unit="s",
    )


def _register_erasure_gauges(meter: Any) -> None:
    """What the compaction and `erasure_recovery` passes in the workers-lease holder last
    left."""

    # Set by the compaction pass in the lease holder; past two hours, a table's mask keeps
    # failing or passes fail before the end of their tables, so masked rows, erased ones
    # among them, may outlive the pass in the tables' parts.
    meter.create_observable_gauge(
        name="loom.erasure.compaction_overdue_seconds",
        callbacks=[_compaction_overdue],
        description="Seconds past erasure_compaction_interval_hours since the start of the "
        "last compaction pass in which no table's mask failed, or since the first look "
        "before any pass went through its tables; 0 while on time",
        unit="s",
    )

    # Set by the erasure_recovery pass in the lease holder: a saga recorded failed waits
    # for an operator (or its next attempt), and one in progress past a day is overdue.
    meter.create_observable_gauge(
        name="loom.erasure.sagas",
        callbacks=[_erasure_saga_counts],
        description="Erasure sagas of the last 89 days recorded failed or in progress, by "
        "scope type and state, as the erasure_recovery pass last read them. Reported for "
        "an hour after that pass, by its process while it holds the workers' lease.",
        unit="1",
    )
    meter.create_observable_gauge(
        name="loom.erasure.saga_oldest_in_flight_seconds",
        callbacks=[_erasure_oldest_in_flight],
        description="Seconds since the request of the oldest erasure saga still in "
        "progress, by scope type, as the erasure_recovery pass last read it, aged since; "
        "0 with none. Reported for an hour after that pass, by its process while it "
        "holds the workers' lease.",
        unit="s",
    )


def _register_live_and_credential_gauges(meter: Any) -> None:
    """What the `live_registration_check` and `credential_upkeep` passes in the
    workers-lease holder last counted."""

    # Set by the live_registration_check pass in the lease holder; an annotation unit, so
    # the series keeps its name.
    meter.create_observable_gauge(
        name="loom.live.probe_failing_operations",
        callbacks=[_live_probe_failing_reading],
        description="Approved live operations of ready live sources whose last "
        "golden-parameter probe failed, as the live_registration_check pass last counted "
        "them. Reported for ten minutes after that pass, by the workers-lease holder.",
        unit="{operation}",
    )

    # Set by the credential_upkeep pass in the lease holder, each hour.
    from server.observability import credential_age

    meter.create_observable_gauge(
        name="loom.credentials.overdue",
        callbacks=[credential_age.reading],
        description="Stored credentials older than credential_max_age_days, by kind, as "
        "the credential_upkeep pass last counted them; the age counts from the owning "
        "scope's last rotation, which a reseal keeps. Reported for two hours after that "
        "pass, by the workers-lease holder; 0 for every kind while the setting is 0",
        unit="{credential}",
    )


def _register_success_gauges(meter: Any) -> None:
    """The age of each supervised worker's last clean pass beside its objective, and
    the sources' freshness by kind, each computed at scrape."""

    def _success_ages(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        now = time.time()
        with _worker_failure_lock:
            items = list(_worker_success.items())
        return [Observation(max(now - at, 0.0), {"worker": w}) for w, (at, _) in items]

    def _success_objectives(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _worker_failure_lock:
            items = list(_worker_success.items())
        return [Observation(objective, {"worker": w}) for w, (_, objective) in items]

    meter.create_observable_gauge(
        name="loom.worker.success_age_seconds",
        callbacks=[_success_ages],
        description="Seconds since the supervised worker's last pass that ended ok or "
        "idle finished, in the process that runs it; the process start when none is "
        "recorded.",
        unit="s",
    )
    meter.create_observable_gauge(
        name="loom.worker.success_objective_seconds",
        callbacks=[_success_objectives],
        description="The longest the supervised worker may go without a pass that ends ok "
        "or idle: three waits, or one wait and one whole pass when that is longer.",
        unit="s",
    )
    meter.create_observable_gauge(
        name="loom.knowledge.source.success_age_seconds",
        callbacks=[_source_success_age],
        description="Seconds since the oldest last successful sync turn among the unpaused "
        "sources of a kind, or since registration for one that never succeeded, as the "
        "sync pass last published them, aged since.",
        unit="s",
    )
    meter.create_observable_gauge(
        name="loom.knowledge.source.behind",
        callbacks=[_sources_behind],
        description="Unpaused sources of a kind whose last successful sync turn is older "
        "than their freshness bound, the sync interval times "
        "knowledge_source_age_objective_factor.",
        unit="{source}",
    )


def health_problem_series(problems: list[dict[str, Any]]) -> list[tuple[int, dict[str, str]]]:
    """One point per open `/v1/health` problem, a code's `:<detail>` split into a label of
    its own so every label stays bounded: `job`, a setting name, for
    `job_model_key_missing`, and `provider`, cut, for any other."""
    out: list[tuple[int, dict[str, str]]] = []
    for p in problems:
        code, _, detail = str(p.get("code", "")).partition(":")
        attrs = {"code": code, "severity": str(p.get("severity", ""))}
        if detail and code == "job_model_key_missing":
            attrs["job"] = detail
        elif detail:
            attrs["provider"] = detail[:32]
        out.append((1, attrs))
    return out


def code_tier_series(
    counts: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[tuple[int, dict[str, str]]]]:
    """The fleet tier gauges' points from `tier_health.fleet_counts`: per tier the
    deployment runs, its entries and orgs, the failing entries per (kind, owner,
    severity) with their zeros, and the orgs with an operator or shared failure."""
    out: dict[str, list[tuple[int, dict[str, str]]]] = {
        "entries": [],
        "orgs": [],
        "failing": [],
        "failing_orgs": [],
    }
    for tier, c in sorted(counts.items()):
        attrs = {"tier": tier}
        out["entries"].append((int(c["entries"]), attrs))
        out["orgs"].append((int(c["orgs"]), attrs))
        out["failing_orgs"].append((int(c["failing_orgs"]), attrs))
        for (kind, owner, severity), n in sorted(c["failing"].items()):
            labels = {**attrs, "kind": kind, "owner": owner, "severity": severity}
            out["failing"].append((int(n), labels))
    return out


def _register_code_tier_gauges(meter: Any) -> None:
    """The code-index tiers as this process last read them, and the memory links that
    trail their repositories; in-process, no store read, so every replica exports the
    same counts and rules reduce across instances with max."""

    def _points(series: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            try:
                from server.observability.state_inputs import state_inputs

                counts = state_inputs().code_tier_counts()
                points = code_tier_series(counts)[series] if counts is not None else []
            except Exception:  # noqa: BLE001 — a gauge reading must not fail export
                return []
            return [Observation(v, attributes=a) for v, a in points]

        return _cb

    meter.create_observable_gauge(
        name="loom.code.tiers_failing",
        callbacks=[_points("failing")],
        description=(
            "Entries the `code_tier_failing` health problem reports failing, per `tier`, "
            "error `kind`, its `owner` (tenant, operator or shared) and `severity` (warn, "
            "error); 0 for every kind and severity of a tier the deployment runs"
        ),
        # an annotation unit: an OTLP-to-Prometheus export names it loom_code_tiers_failing
        unit="{entry}",
    )

    def _sweeps(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _code_tier_sweep_lock:
            items = list(_code_tier_sweeps.items())
        return [Observation(s, attributes={"tier": t, "scope": scope}) for (t, scope), s in items]

    meter.create_observable_gauge(
        name="loom.code.tier_sweep_seconds",
        callbacks=[_sweeps],
        description=(
            "Seconds one sweep of a compiler `tier` takes on this process: the last runs "
            "of the entries it runs, summed; `scope` all, or active for the entries that "
            "ran in the last 7 days. A tier waits at most a sweep for an entry's run"
        ),
        unit="s",
    )

    meter.create_observable_gauge(
        name="loom.code.paths_apply_pending",
        callbacks=[_paths_apply_pending],
        description=(
            "Shipped-index batches ready to apply (every part uploaded, or begun), every "
            "namespace's, up to 1,000, as this process's last code_paths_apply pass read them"
        ),
        unit="{batch}",
    )
    meter.create_observable_gauge(
        name="loom.code.paths_apply_lag_seconds",
        callbacks=[_paths_apply_lag],
        description=(
            "Seconds the oldest ready shipped-index batch has waited since its last part "
            "arrived, as this process's last code_paths_apply pass read it; 0 with none"
        ),
        unit="s",
    )

    def _mirror_bytes(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _code_mirror_lock:
            items = list(_code_mirror_bytes.items())
        return [Observation(b, attributes={"heir": heir}) for heir, b in items]

    def _mirror_disk(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        disk = _code_mirror_disk
        return [] if disk is None else [Observation(disk)]

    meter.create_observable_gauge(
        name="loom.code.mirror_bytes",
        callbacks=[_mirror_bytes],
        description=(
            "Bytes used on the disk a workers pod keeps its git mirrors on in Postgres mode: "
            "`all` for the total, and by `heir` the share the pod that would take them were "
            "this one lost would hold, split by mirror size so checkouts count too. A pod's "
            "peak after a loss is its total plus the most one peer hands it"
        ),
        unit="By",
    )
    meter.create_observable_gauge(
        name="loom.code.mirror_disk_bytes",
        callbacks=[_mirror_disk],
        description=(
            "Size of the disk a workers pod keeps its git mirrors on in Postgres mode: its "
            "claim, which grows online"
        ),
        unit="By",
    )
    meter.create_observable_gauge(
        name="loom.code.tier_entries",
        callbacks=[_points("entries")],
        description=(
            "Configured entries that run a tier: fetch and ingest every entry this "
            "deployment indexes itself, a compiler tier the entries its worker owns"
        ),
        unit="{entry}",
    )
    meter.create_observable_gauge(
        name="loom.code.tier_orgs",
        callbacks=[_points("orgs")],
        description="Distinct orgs with an entry that runs a tier",
        unit="{org}",
    )
    meter.create_observable_gauge(
        name="loom.code.tiers_failing_orgs",
        callbacks=[_points("failing_orgs")],
        description=(
            "Distinct orgs with an entry failing a tier at warn or error with a kind the "
            "operator or both sides can cause (owner operator or shared)"
        ),
        unit="{org}",
    )

    def _links(which: str) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            try:
                from server.observability.state_inputs import state_inputs

                behind, repos = state_inputs().code_link_counts()
            except Exception:  # noqa: BLE001 — a gauge reading must not fail export
                return []
            value = behind if which == "behind" else repos
            return [Observation(value)] if value is not None else []

        return _cb

    meter.create_observable_gauge(
        name="loom.memory.code_link_repos_behind",
        callbacks=[_links("behind")],
        description=(
            "Repositories whose memory links have trailed their indexed head for longer "
            "than a link pass may take (the `memory_links_behind` health problem's count)"
        ),
        unit="{repository}",
    )
    meter.create_observable_gauge(
        name="loom.memory.code_link_repos",
        callbacks=[_links("repos")],
        description=(
            "Indexed code namespaces the memory link pass follows: an upper bound of the "
            "repositories holding a live link"
        ),
        unit="{repository}",
    )

    def _anchors(which: int) -> Callable[[Any], Any]:
        def _cb(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            try:
                from server.observability.state_inputs import state_inputs

                value = state_inputs().doc_anchor_counts()[which]
            except Exception:  # noqa: BLE001 — a gauge reading must not fail export
                return []
            return [Observation(value)] if value is not None else []

        return _cb

    meter.create_observable_gauge(
        name="loom.knowledge.anchor_repos_behind",
        callbacks=[_anchors(0)],
        description=(
            "Repositories whose document anchors have trailed their indexed head for longer "
            "than an anchor pass may take (the `document_anchors_behind` health problem's count)"
        ),
        unit="{repository}",
    )
    meter.create_observable_gauge(
        name="loom.knowledge.anchor_repos_failing",
        callbacks=[_anchors(1)],
        description="Repositories whose last document anchor pass failed",
        unit="{repository}",
    )
    meter.create_observable_gauge(
        name="loom.knowledge.anchor_mark_lag_p95_seconds",
        callbacks=[_anchors(2)],
        description=(
            "95th percentile of the seconds from the index reaching a commit to the marks "
            "it raised, over this process's last 512"
        ),
        unit="s",
    )


def _register_health_gauges(meter: Any) -> None:
    """This process's health problems and its lost ledger and audit rows; in-process only."""

    def _problems(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        try:
            from server.health import health_problems

            series = health_problem_series(health_problems())
        except Exception:  # noqa: BLE001 — a health read must not fail export
            return []
        return [Observation(v, attributes=a) for v, a in series]

    # A fake provider fallback, a revocation list that never loaded or a
    # drifted configuration is a problem on one process; this makes each one
    # alertable without polling every replica's /v1/health.
    meter.create_observable_gauge(
        name="loom.health.problems",
        callbacks=[_problems],
        description=(
            "Open /v1/health problems on this process, by code and severity: 1 while "
            "open; a resolved problem stops reporting, so alert on a window of at "
            "least the gauge heartbeat plus one export interval (two intervals "
            "without a heartbeat)"
        ),
        unit="1",
    )

    def _dropped(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.observability.events import get_emitter

        stats = get_emitter().stats()
        return [
            Observation(stats["dropped_queue_full"], attributes={"reason": "queue_full"}),
            Observation(stats["dropped_flush_failed"], attributes={"reason": "flush_failed"}),
            Observation(stats["dropped_batch_repeat"], attributes={"reason": "batch_repeat"}),
        ]

    # Rows lost here are missing from loom.agent_events and from every SLI
    # rolled up from it, so the SLIs read better than the service was.
    meter.create_observable_counter(
        name="loom.ledger.dropped",
        callbacks=[_dropped],
        description="Ledger rows this process lost since it started, by reason",
        unit="1",
    )

    def _cache_evictions(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.core.ttl_cache import evictions

        return [Observation(n, attributes={"cache": name}) for name, n in evictions()]

    # A count that keeps rising means a cache drops entries requests still read: its
    # cap, or a holder's share of it (transport.mcp_agents), is below this process's
    # working set (raise the cap in process_cache_entries).
    meter.create_observable_counter(
        name="loom.cache.evictions",
        callbacks=[_cache_evictions],
        description=(
            "Live entries a process cache dropped for its cap, or for a holder's share of it "
            "(transport.mcp_agents), since start, by cache"
        ),
        unit="1",
    )

    def _limiter_errors(outcome: str) -> Callable[[Any], Any]:
        def observe(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            from server.core.limiter_errors import totals

            return [
                Observation(n, attributes={"op": op})
                for (op, met), n in totals().items()
                if met == outcome
            ]

        return observe

    # Rate limiter errors by op (a closed set) and outcome under ratelimit_on_error, one at
    # each gate a call meets one at: an admitted call ran unmetered there, a refused one
    # answered 503.
    for outcome in ("admitted", "refused"):
        meter.create_observable_counter(
            name=f"loom.ratelimit.{outcome}_on_error",
            callbacks=[_limiter_errors(outcome)],
            description=f"Rate limiter errors at which the call was {outcome}, one per gate "
            "it met, since start, by op",
            unit="1",
        )

    def _retention(name: str) -> Callable[[Any], Any]:
        def observe(_options: Any) -> Any:
            from opentelemetry.metrics import Observation

            from server.storage.retention_state import readings

            return [Observation(v, attributes=dict(k)) for k, v in readings(name).items()]

        return observe

    # Read from the retention workers' last passes in the lease holder; untenanted, per
    # table. A process that stops running them stops reporting after three passes.
    for name, description, unit in (
        ("restamp_pending_pairs", "Retention changes a table has not restamped yet", "1"),
        (
            "restamp_oldest_change_time_seconds",
            "When the oldest retention change a table has not restamped was made, once it is "
            "older than two of its restamp intervals (Unix seconds; 0 until then or with none)",
            "s",
        ),
        ("restamp_orgs_waiting", "Orgs with a retention change a table has not restamped", "1"),
        ("recalc_pending_pairs", "Retention lowerings a table has not recalculated yet", "1"),
        ("patch_bytes", "Uncompressed bytes of a table's lightweight-update patch parts", "By"),
        ("hold_entries", "Lengthened namespaces and orgs a table's TTL holds, by kind", "1"),
        (
            "hold_unapplied_namespaces",
            "Lengthened namespaces and orgs missing from a table's installed TTL",
            "1",
        ),
        ("backfill_pending_tables", "Retention stamps whose backfill has not finished", "1"),
        (
            "ttl_unapplied",
            "1 when the last reconcile pass could not install a table's planned TTL, else 0",
            "1",
        ),
    ):
        meter.create_observable_gauge(
            name=f"loom.retention.{name}",
            callbacks=[_retention(name)],
            description=description,
            unit=unit,
        )
    # Read from the fold worker's last pass in the lease holder, per table.
    for name, description, unit in (
        (
            "rows_unfolded",
            "Rows of a table's lightweight-update patch parts written after the last fold "
            "of their partition",
            "{row}",
        ),
        (
            "oldest_unfolded_age_seconds",
            "Seconds since the oldest patch part of a table that no fold covers was "
            "written; 0 once every one is folded",
            "s",
        ),
    ):
        meter.create_observable_gauge(
            name=f"loom.patch.{name}",
            callbacks=[_retention(f"patch_{name}")],
            description=description,
            unit=unit,
        )
    meter.create_observable_counter(
        name="loom.retention.patch_refusals",
        callbacks=[_retention("patch_refusals")],
        description="Lightweight restamps ClickHouse refused for patch size since start",
        unit="1",
    )

    def _audit_dropped(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.observability import audit

        by_event_type = audit.stats()["by_event_type"]
        return [Observation(n, attributes={"event_type": t}) for t, n in by_event_type.items()]

    # An audit write that raises (a fail-open one, or a `memory.set` receipt after its
    # row) leaves the verifier nothing to report, so this count and its log line are its
    # only trace. An upper bound on the rows missing: an insert that raised may have
    # landed, and the projection repair writes an owed `memory.auto_supersede` record later.
    meter.create_observable_counter(
        name="loom.audit.dropped",
        callbacks=[_audit_dropped],
        description="Audit rows this process could not write, by event type",
        unit="1",
    )

    def _batch_repeats(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        from server.observability.events import get_emitter

        return [Observation(get_emitter().stats()["batch_repeats"])]

    # A caller sets this by sending a batch of its own refused calls, so it is
    # no loss and stays out of loom.ledger.dropped.
    meter.create_observable_counter(
        name="loom.ledger.batch_repeats",
        callbacks=[_batch_repeats],
        description="A caller's refusal rows an MCP batch did not write again, since start",
        unit="1",
    )


def register_state_gauges(
    meter: Any,
    *,
    ch_probe: Callable[[], dict[str, Any]],
    code_probe: Callable[[], CodeSeries] | None = None,
    storage_probe: Callable[[], CodeSeries] | None = None,
    agent_trusts_probe: Callable[[], CodeSeries] | None = None,
    index_cache_probe: Callable[[], CodeSeries] | None = None,
    slack_follow_probe: Callable[[], CodeSeries] | None = None,
    unshare_probe: Callable[[], CodeSeries] | None = None,
    requalify_probe: Callable[[], CodeSeries] | None = None,
    recording_stall_probe: Callable[[], CodeSeries] | None = None,
    permission_recheck_probe: Callable[[], CodeSeries] | None = None,
    backup_probe: Callable[[], CodeSeries] | None = None,
    restore_drill_probe: Callable[[], CodeSeries] | None = None,
    replicas_probe: Callable[[], CodeSeries] | None = None,
    search_leg_probe: Callable[[], CodeSeries] | None = None,
    decision_strata_probe: Callable[[], CodeSeries] | None = None,
) -> None:
    """Register observable gauges for system state.

    Backlogs and breaker state are levels, and they cannot be derived from
    event counters.

    `ch_probe` returns a dict of level readings; it is wrapped in a 30s TTL
    cache, refreshed off the export thread, so the 3s export interval turns
    into neither CH load nor export timeouts.

    `code_probe` feeds the fleet code-tier lag counts and the stale-files count:
    one read of the small code_index_state table, on its own one-minute cache.

    `index_cache_probe` feeds the document index reads and their cache misses, per
    ClickHouse replica, from one `system.query_log` read on the lease holder.

    `permission_recheck_probe` feeds the share of permission rechecks that failed, by
    source kind, from the rechecks' audit rows, on the lease holder.

    `backup_probe` feeds each table group's backup age and recovery point, from one read
    of `loom.backup_points` on the lease holder.

    `restore_drill_probe` feeds whether the newest restore drill failed, from its status
    in `loom.backup_points` on the lease holder.

    `replicas_probe` feeds the ClickHouse replicas that are not active, from
    `system.replicas` on the lease holder.

    `search_leg_probe` feeds the searches and the CPU per search of each search leg, from
    one `system.query_log` read over every replica on the lease holder.

    `decision_strata_probe` feeds the decision strata below the quality gate, per origin,
    from one `loom.decision_strata` read on the lease holder.
    """
    try:
        cache = _TTLCache(30.0, ch_probe)
        reading = partial(_level_reading, cache)

        code_cache = _TTLCache(60.0, code_probe) if code_probe is not None else None
        _series = partial(_cached_series, code_cache)

        _register_storage_gauges(meter, storage_probe)
        _register_agent_trust_gauges(meter, agent_trusts_probe)
        _register_slack_follow_gauge(meter, slack_follow_probe)
        _register_unshare_gauge(meter, unshare_probe)
        _register_requalify_gauge(meter, requalify_probe)
        _register_recording_stall_gauge(meter, recording_stall_probe)
        _register_permission_recheck_gauge(meter, permission_recheck_probe)
        _register_index_cache_gauges(meter, index_cache_probe)
        _register_backup_gauges(meter, backup_probe)
        _register_restore_drill_gauge(meter, restore_drill_probe)
        _register_replica_gauges(meter, replicas_probe)
        _register_search_leg_gauges(meter, search_leg_probe)
        _register_decision_strata_gauge(meter, decision_strata_probe)
        _register_backlog_gauges(meter, reading)
        _register_process_gauges(meter)
        _register_config_changed_gauge(meter)
        _register_read_batch_gauges(meter)
        _register_rerank_gauges(meter)
        _register_store_gauges(meter, reading)
        meter.create_observable_gauge(
            name="loom.audit.verify_lag_seconds",
            callbacks=[_audit_verify_lag_reading(cache)],
            description="Seconds since the oldest audit window the verifier has yet to "
            "verify; grows while the verifier is behind, stalled or not running",
            unit="s",
        )
        _register_integrity_gauges(meter, reading)
        _register_code_plane_gauges(meter, _series)
        _register_worker_gauges(meter)
        _register_success_gauges(meter)
        _register_health_gauges(meter)
        _register_code_tier_gauges(meter)
        _register_security_canary_gauges(meter)
        _register_governance_journal_gauges(meter)
        log.info("loom state gauges registered")
    except Exception as e:  # noqa: BLE001 — gauge wiring must not stop startup
        log.warning("state gauge registration failed: %s", e)


def _register_governance_journal_gauges(meter: Any) -> None:
    """The governance outbox's drain, as this process's drainer passes last left it: a
    process that holds no journal lease, waits for the genesis, has no journal store or
    may no longer run passes reports no reading, so `LoomGovernanceJournalFailing` has no
    series without a store. The straggler and refused-write counts are this process's own
    since it started."""
    from opentelemetry.metrics import Observation

    def _drained(name: str) -> Callable[[Any], Any]:
        def cb(_options: Any) -> Any:
            from server.workers import governance_journal_drainer as drainer
            from server.workers import leader

            # A process whose workers lease went stale runs no more passes: the holder's
            # reading counts, until the supervisor's stop drops this one's. `fresh`, not
            # `held`: a workers child, where the drainer runs by default, never holds it.
            lease = leader.current()
            if lease is not None and not lease.fresh():
                return []
            state = drainer.state()
            return [Observation(int(getattr(state, name)))] if state.measured else []

        return cb

    def _stragglers_cb(_options: Any) -> Any:
        from server.workers import governance_journal_drainer as drainer

        state = drainer.state()
        return [Observation(state.stragglers_total)] if state.configured else []

    def _failed_cb(_options: Any) -> Any:
        from server.core import governance_journal

        if governance_journal.store() is None:
            return []
        return [
            Observation(governance_journal.FAILED[effect], attributes={"effect": effect})
            for effect in ("restrictive", "widening")
        ]

    meter.create_observable_gauge(
        name="loom.governance.outbox_undrained",
        callbacks=[_drained("undrained")],
        description="Governance outbox rows committed after the journal's watermark, as "
        "the drainer's last pass counted them",
        unit="{row}",
    )
    meter.create_observable_gauge(
        name="loom.governance.outbox_oldest_undrained_seconds",
        callbacks=[_drained("oldest_undrained_seconds")],
        description="Seconds the oldest governance outbox row has waited for the journal, "
        "a straggler appended late included; above 60 the store is down or the drainer "
        "does not run",
        unit="s",
    )
    meter.create_observable_gauge(
        name="loom.governance.journal_lag_seconds",
        callbacks=[_drained("lag_seconds")],
        description="The longest a record of the drainer's last pass with appends waited "
        "between its commit and its append",
        unit="s",
    )
    meter.create_observable_counter(
        name="loom.governance.outbox_stragglers",
        callbacks=[_stragglers_cb],
        description="Outbox rows this process's drainer found behind its hold-back and "
        "appended late, since it started: a replica lagged past its measured delay",
        unit="{row}",
    )
    meter.create_observable_counter(
        name="loom.governance.outbox_failed",
        callbacks=[_failed_cb],
        description="Governance outbox writes this process saw refused since it started, by "
        "effect; each refusal refused its change",
        unit="{write}",
    )


def process_fd_reading() -> tuple[int, int]:
    """(open descriptors, soft limit) for this process; -1 for what cannot be
    read (a non-Linux host has no /proc/self/fd). Pure enough to test: it
    reads the kernel, never the store."""
    open_fds = -1
    limit = -1
    try:
        open_fds = len(os.listdir("/proc/self/fd"))
    except Exception:  # noqa: BLE001 — absent /proc is not an error worth raising
        pass
    try:
        import resource

        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        limit = int(soft) if soft != resource.RLIM_INFINITY else -1
    except Exception:  # noqa: BLE001 — a gauge reading never raises
        pass
    return open_fds, limit


def data_disk_reading(path: str = "var") -> tuple[int, int]:
    """(bytes free to an unprivileged writer, total bytes) of the disk holding
    `path` (the working directory's when `path` is absent); -1 for what cannot
    be read. Reads the kernel, never the store."""
    target = path if os.path.isdir(path) else "."
    try:
        st = os.statvfs(target)
    except Exception:  # noqa: BLE001 — a gauge reading never raises
        return -1, -1
    return int(st.f_bavail * st.f_frsize), int(st.f_blocks * st.f_frsize)


def add_queue_reader(reader: QueueLevels) -> None:
    """Report the levels `reader` returns on `loom.read_batch.queue_depth` and
    `loom.read_batch.queue_age_s` at each export. Read at export time, so it reads
    process memory only."""
    _queue_readers.append(reader)


def set_worker_consecutive_failures(name: str, count: int) -> None:
    """Publish a worker's current failure streak for the gauge. Never raises."""
    try:
        with _worker_failure_lock:
            _worker_failure_streaks[_short_label(name)] = max(0, int(count))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_worker_success(name: str, finished: float | None, objective_s: float) -> None:
    """Publish when a worker's last pass that ended ok or idle finished (Unix seconds;
    None: none is recorded, so the process start) and its objective. Never raises."""
    at = _PROCESS_STARTED if finished is None else float(finished)
    try:
        with _worker_failure_lock:
            _worker_success[_short_label(name)] = (at, float(objective_s))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def clear_worker_success(name: str) -> None:
    """Stop exporting a worker's success age: this process runs it no more, or not while
    it is held for an LLM."""
    with _worker_failure_lock:
        _worker_success.pop(_short_label(name), None)


def start_worker_success(name: str, at: float, objective_s: float) -> None:
    """Publish a worker's success age from `at` (Unix seconds) unless one is exported: a
    worker whose hold for an LLM ended starts a new age then. Never raises."""
    try:
        with _worker_failure_lock:
            _worker_success.setdefault(_short_label(name), (float(at), float(objective_s)))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_source_freshness(
    oldest_by_kind: Mapping[str, float], deadlines_by_kind: Mapping[str, tuple[float, ...]]
) -> None:
    """Publish the sources' freshness by kind: the oldest last success, and each counted
    source's deadline, sorted (Unix seconds)."""
    global _source_freshness
    _source_freshness = SourceFreshness(dict(oldest_by_kind), dict(deadlines_by_kind))


def clear_source_freshness() -> None:
    """Stop exporting the sources' freshness: this process runs no more sync passes."""
    global _source_freshness
    _source_freshness = None


def _source_success_age(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    snapshot, now = _source_freshness, time.time()
    if snapshot is None:
        return []
    return [
        Observation(max(now - at, 0.0), {"kind": kind})
        for kind, at in snapshot.oldest_by_kind.items()
    ]


def _sources_behind(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    snapshot, now = _source_freshness, time.time()
    if snapshot is None:
        return []
    # The deadlines are sorted: those before now have passed.
    return [
        Observation(bisect.bisect_left(deadlines, now), {"kind": kind})
        for kind, deadlines in snapshot.deadlines_by_kind.items()
    ]


def worker_consecutive_failures() -> dict[str, int]:
    """Snapshot of the streaks (tests, admin views)."""
    with _worker_failure_lock:
        return dict(_worker_failure_streaks)


def set_worker_partial_failures(name: str, count: int) -> None:
    """Publish how many leg failures a worker's latest pass noted. Never raises."""
    try:
        with _worker_failure_lock:
            _worker_partial_failures[_short_label(name)] = max(0, int(count))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_repair_walk_started(worker: str, started: float) -> None:
    """Publish when a worker's current repair walk began. Never raises."""
    try:
        with _worker_failure_lock:
            _repair_walk_started[_short_label(worker)] = float(started)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


@public_only
def note_step_queued(task: object, step: str) -> None:
    """Publish that `after_write.schedule` just queued the step `task`, unless private work
    queued it. Never raises."""
    try:
        with _worker_failure_lock:
            name = _short_label(step)
            _steps_running[task] = (name, time.monotonic())
            _steps_seen.add(name)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def note_step_ended(task: object) -> None:
    """Publish that `task` ended. Never raises."""
    try:
        with _worker_failure_lock:
            _steps_running.pop(task, None)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_purge_lag(lag_s: float) -> None:
    """Publish the age of the oldest privacy removal still to purge. Never raises."""
    try:
        with _worker_failure_lock:
            _purge_lag[:] = [(float(lag_s), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_conversation_embed_lag(lag_s: float) -> None:
    """Publish how far the conversation embedding repair walk trails the newest turn it
    takes. Never raises."""
    try:
        with _worker_failure_lock:
            _conversation_embed_lag[:] = [(float(lag_s), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_labelled_backlog(items: int, oldest_s: float) -> None:
    """Publish the labelled outputs waiting for review and the age of the oldest. Never
    raises."""
    try:
        with _worker_failure_lock:
            _labelled_backlog[:] = [(int(items), float(oldest_s), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _labelled_backlog_items(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        held = list(_labelled_backlog)
    now = time.time()
    return [Observation(n) for n, _, at in held if now - at <= LABELLED_BACKLOG_FRESH_S]


def _labelled_backlog_age(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        held = list(_labelled_backlog)
    now = time.time()
    return [
        Observation(age + max(0.0, now - at) if age > 0 else 0.0)
        for _, age, at in held
        if now - at <= LABELLED_BACKLOG_FRESH_S
    ]


def set_stt_queue_age(fmt: str, age_s: float, *, route_up: bool, fresh_s: float) -> None:
    """Publish the age of the oldest open job of `fmt` (audio or video) waiting for its
    transcript, with whether a route declared the format, reported for `fresh_s` after now.
    Never raises."""
    try:
        with _worker_failure_lock:
            _stt_queue_age[str(fmt)] = (float(age_s), bool(route_up), time.time(), float(fresh_s))
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_tags_pending(owners: int) -> None:
    """Publish how many card owners the catalogue leg left pending. Never raises."""
    try:
        with _worker_failure_lock:
            _tags_pending[:] = [(int(owners), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_revocation_overdue(entries: int) -> None:
    """Publish how many revocation purge entries are past their due time. Never raises."""
    try:
        with _worker_failure_lock:
            _revocation_overdue[:] = [(int(entries), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_cards_probe_failing(sources: int) -> None:
    """Publish how many active sources the catalogue leg counted with a failing card probe.
    Never raises."""
    try:
        with _worker_failure_lock:
            _cards_probe_failing[:] = [(int(sources), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_rolling_overdue(sources: int) -> None:
    """Publish how many active rolling sources the governance pass counted overdue. Never
    raises."""
    try:
        with _worker_failure_lock:
            _rolling_overdue[:] = [(int(sources), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_extractors_below_floor(versions: int) -> None:
    """Publish how many current extractor versions the governance pass counted below the
    precision floor. Never raises."""
    try:
        with _worker_failure_lock:
            _extractors_below_floor[:] = [(int(versions), time.time())]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_quota_near(counts: Mapping[str, int]) -> None:
    """Publish how many orgs are near a limit in each unit. Never raises."""
    try:
        at = time.time()
        with _worker_failure_lock:
            _quota_near[:] = [(unit, int(n), at) for unit, n in counts.items()]
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_compaction_due(due: float, *, fresh_for: float) -> None:
    """Record when the next compaction pass is due, an interval after the start of the last
    one in which no table's mask failed, or after the first look until a pass has gone
    through its tables (Unix seconds), reported for `fresh_for` seconds. Never raises."""
    global _compaction_due, _compaction_due_until
    try:
        with _worker_failure_lock:
            _compaction_due = float(due)
            _compaction_due_until = time.monotonic() + float(fresh_for)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_live_probe_failing_operations(count: int, *, fresh_for: float) -> None:
    """Record how many approved live operations failed their last probe, reported for
    `fresh_for` seconds. Never raises."""
    global _live_probe_failing, _live_probe_failing_until
    try:
        with _worker_failure_lock:
            _live_probe_failing = int(count)
            _live_probe_failing_until = time.monotonic() + float(fresh_for)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_security_canary(
    failing: int | None, last_pass_at: float | None, *, fresh_for: float
) -> None:
    """Record the security canary's failing checks (None with the canary off) and when its
    newest passing round started (Unix seconds, None when none did), reported for
    `fresh_for` seconds. Never raises."""
    global _canary_failing, _canary_last_pass, _canary_until
    try:
        with _canary_lock:
            _canary_failing = None if failing is None else int(failing)
            _canary_last_pass = None if last_pass_at is None else float(last_pass_at)
            _canary_until = time.monotonic() + float(fresh_for)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _canary_reading(which: str) -> Callable[[Any], Any]:
    def _cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _canary_lock:
            if time.monotonic() >= _canary_until:
                return []
            value = _canary_failing if which == "failing" else _canary_last_pass
        return [] if value is None else [Observation(value)]

    return _cb


def _register_security_canary_gauges(meter: Any) -> None:
    meter.create_observable_gauge(
        name="loom.security_canary.failing_checks",
        callbacks=[_canary_reading("failing")],
        description="Checks of the security canary's newest round that failed or did not "
        "run; 0 while security_canary_org is empty, absent with the canary off",
        unit="{check}",
    )
    meter.create_observable_gauge(
        name="loom.security_canary.last_pass_timestamp",
        callbacks=[_canary_reading("last_pass")],
        description="Unix seconds at which the newest security canary round whose every "
        "check passed started; absent when none did within the canary's read window (two "
        "intervals, a round and an hour)",
        unit="s",
    )


def _aged_lag(levels: list[tuple[float, float]]) -> Callable[[Any], Any]:
    """A callback reporting the lag a pass last published in `levels`, aged since, for
    `_LAG_FRESH_S` after it published; a lag of 0 stays 0."""

    def cb(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _worker_failure_lock:
            items = list(levels)
        now = time.time()
        return [
            Observation(lag + max(0.0, now - at) if lag > 0 else 0.0)
            for lag, at in items
            if now - at <= _LAG_FRESH_S
        ]

    return cb


def _stt_queue_age_reading(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_stt_queue_age.items())
    now = time.time()
    return [
        Observation(
            age + max(0.0, now - at) if age > 0 else 0.0,
            attributes={"format": fmt, "route": "up" if up else "down"},
        )
        for fmt, (age, up, at, fresh_s) in items
        if now - at <= fresh_s
    ]


def _tags_pending_owners(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_tags_pending)
    now = time.time()
    return [Observation(n) for n, at in items if now - at <= _LAG_FRESH_S]


def _revocation_overdue_entries(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_revocation_overdue)
    now = time.time()
    return [Observation(n) for n, at in items if now - at <= _LAG_FRESH_S]


def _cards_probe_failing_sources(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_cards_probe_failing)
    now = time.time()
    return [Observation(n) for n, at in items if now - at <= _LAG_FRESH_S]


def _rolling_overdue_sources(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_rolling_overdue)
    now = time.time()
    return [Observation(n) for n, at in items if now - at <= _LAG_FRESH_S]


def _extractors_below_floor_versions(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_extractors_below_floor)
    now = time.time()
    return [Observation(n) for n, at in items if now - at <= _LAG_FRESH_S]


def _quota_near_orgs(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_quota_near)
    now = time.time()
    return [
        Observation(n, attributes={"unit": unit})
        for unit, n, at in items
        if now - at <= _LAG_FRESH_S
    ]


def set_lineage_lag(gauge: str, lag_s: float) -> None:
    """Publish one of the decision cascade's lags (`CASCADE_LAG`, `DECISION_PURGE_LAG`).
    Never raises."""
    try:
        with _worker_failure_lock:
            _lineage_lags[gauge] = (max(0.0, float(lag_s)), time.time())
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _lineage_lag(gauge: str) -> Any:
    def observe(_options: Any) -> Any:
        from opentelemetry.metrics import Observation

        with _worker_failure_lock:
            got = _lineage_lags.get(gauge)
        if got is None:
            return []
        lag, at = got
        now = time.time()
        if now - at > _LAG_FRESH_S:
            return []
        return [Observation(lag + max(0.0, now - at) if lag > 0 else 0.0)]

    return observe


def set_erasure_sagas(states: Iterable[tuple[str, str, int, float]]) -> None:
    """Publish the live sagas failed or in progress: (scope type, state, count, seconds
    since the oldest one's request). A pair absent reads 0. Never raises."""
    global _erasure_sagas_at
    try:
        with _worker_failure_lock:
            _erasure_sagas.clear()
            for scope_type, state, n, age_s in states:
                _erasure_sagas[(scope_type, state)] = (int(n), max(0.0, float(age_s)))
            _erasure_sagas_at = time.time()
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def _erasure_saga_readings() -> (
    tuple[dict[tuple[str, str], tuple[int, float]], list[str], float] | None
):
    """The last pass's readings, the scope types to report (the known ones, then any other
    the pass read) and how long ago it read them; None once stale, or once this process
    lost the workers' lease: the holder's pass reads the sagas now, and a former holder's
    last reading (a saga failed then, or one in flight aging on) would hold the alert."""
    from server.workers import leader

    lease = leader.current()
    if lease is not None and not lease.held:
        return None
    with _worker_failure_lock:
        readings, at = dict(_erasure_sagas), _erasure_sagas_at
    since = time.time() - at
    if not at or since > _LAG_FRESH_S:
        return None
    scopes = list(dict.fromkeys([*ERASURE_SCOPE_TYPES, *(scope for scope, _ in readings)]))
    return readings, scopes, max(0.0, since)


def _erasure_saga_counts(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    if (read := _erasure_saga_readings()) is None:
        return []
    readings, scopes, _ = read
    return [
        Observation(
            readings.get((scope, state), (0, 0.0))[0],
            attributes={"scope_type": scope, "state": state},
        )
        for scope in scopes
        for state in ERASURE_SAGA_STATES
    ]


def _erasure_oldest_in_flight(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    if (read := _erasure_saga_readings()) is None:
        return []
    readings, scopes, since = read
    out = []
    for scope in scopes:
        n, age = readings.get((scope, "in_progress"), (0, 0.0))
        out.append(Observation(age + since if n else 0.0, attributes={"scope_type": scope}))
    return out


def _compaction_overdue(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    from server.workers import leader

    # A process that lost the workers' lease no longer runs the pass, and the holder's
    # reading is the one that counts.
    lease = leader.current()
    if lease is not None and not lease.held:
        return []
    with _worker_failure_lock:
        if time.monotonic() >= _compaction_due_until:
            return []
        due = _compaction_due
    return [Observation(max(0.0, time.time() - due))]


def _live_probe_failing_reading(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    from server.workers import leader

    # A process that lost the workers' lease no longer runs the pass.
    lease = leader.current()
    if lease is not None and not lease.held:
        return []
    with _worker_failure_lock:
        if time.monotonic() >= _live_probe_failing_until:
            return []
        failing = _live_probe_failing
    return [Observation(failing)]


def _oldest_steps(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    now = time.monotonic()
    with _worker_failure_lock:
        running = list(_steps_running.values())
        ages = dict.fromkeys(_steps_seen, 0.0)
    for step, queued in running:
        ages[step] = max(ages[step], now - queued)
    return [Observation(age, attributes={"step": s}) for s, age in ages.items()]


def _repair_walk_ages(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    with _worker_failure_lock:
        items = list(_repair_walk_started.items())
    now = time.time()
    return [Observation(max(0.0, now - t), attributes={"worker": w}) for w, t in items]


def set_code_tier_sweep(tier: str, *, all_s: float, active_s: float) -> None:
    """Publish a compiler tier's sweep seconds on this process. Never raises."""
    try:
        with _code_tier_sweep_lock:
            _code_tier_sweeps[(tier, "all")] = float(all_s)
            _code_tier_sweeps[(tier, "active")] = float(active_s)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def set_code_paths_apply_backlog(pending: int, oldest_s: float | None) -> None:
    """Publish the shipped-index apply's backlog: the ready batches and how long the oldest
    has waited (None for none). Never raises."""
    global _code_paths_apply
    try:
        _code_paths_apply = (int(pending), oldest_s, time.time())
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def clear_code_paths_apply_backlog() -> None:
    """Stop exporting the backlog: this process runs no more apply passes."""
    global _code_paths_apply
    _code_paths_apply = None


def _paths_apply_reading() -> tuple[int, float | None, float] | None:
    held = _code_paths_apply
    if held is None or time.time() - held[2] > _PATHS_APPLY_FRESH_S:
        return None
    return held


def _paths_apply_pending(_options: Any) -> Any:
    from opentelemetry.metrics import Observation

    held = _paths_apply_reading()
    return [] if held is None else [Observation(held[0])]


def _paths_apply_lag(_options: Any) -> Any:
    """The oldest batch's wait as read, plus the time since the read."""
    from opentelemetry.metrics import Observation

    held = _paths_apply_reading()
    if held is None:
        return []
    _, oldest, at = held
    return [Observation(0.0 if oldest is None else oldest + max(0.0, time.time() - at))]


def clear_code_tier_sweeps() -> None:
    """Stop exporting the sweeps: this process runs no more tier passes."""
    with _code_tier_sweep_lock:
        _code_tier_sweeps.clear()


def set_code_mirror_bytes(by_heir: dict[str, int], *, used: int, disk: int) -> None:
    """Publish a workers pod's used mirror disk bytes by heir and in total, and the disk's
    size. Never raises."""
    global _code_mirror_disk
    try:
        with _code_mirror_lock:
            _code_mirror_bytes.clear()
            _code_mirror_bytes.update({**by_heir, "all": int(used)})
            _code_mirror_disk = int(disk)
    except Exception:  # noqa: BLE001 — telemetry must never fail the caller
        pass


def code_mirror_bytes() -> tuple[dict[str, int], int | None]:
    """Snapshot of the mirror gauges (tests)."""
    with _code_mirror_lock:
        return dict(_code_mirror_bytes), _code_mirror_disk


def code_tier_sweeps() -> dict[tuple[str, str], float]:
    """Snapshot of the sweep gauge (tests)."""
    with _code_tier_sweep_lock:
        return dict(_code_tier_sweeps)


def worker_partial_failures() -> dict[str, int]:
    """Snapshot of the partial-failure gauge (tests, admin views)."""
    with _worker_failure_lock:
        return dict(_worker_partial_failures)
