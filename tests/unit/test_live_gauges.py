"""The gauge of live operations failing their golden-parameter probe: one unlabelled value
from the check pass, reported until its reading goes stale and only by the process that
holds the workers' lease. It registers with the other worker gauges, each named once."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.observability import metrics_gauges
from server.workers import leader
from tests.unit.clock_fake import ManualClock


def test_the_failing_operations_report_one_value_until_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leader, "current", lambda: None)  # no lease: workers run anyway
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(metrics_gauges.time, "monotonic", clock.monotonic)
    metrics_gauges.set_live_probe_failing_operations(3, fresh_for=600.0)
    [reading] = metrics_gauges._live_probe_failing_reading(None)
    assert (reading.value, reading.attributes) == (3, None)
    clock.advance(599.0)
    assert metrics_gauges._live_probe_failing_reading(None)[0].value == 3
    clock.advance(1.0)
    assert metrics_gauges._live_probe_failing_reading(None) == []


def test_a_process_that_lost_the_lease_reports_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leader, "current", lambda: SimpleNamespace(held=False))
    metrics_gauges.set_live_probe_failing_operations(2, fresh_for=600.0)
    assert metrics_gauges._live_probe_failing_reading(None) == []


def _worker_gauges() -> list[dict[str, Any]]:
    """What `_register_worker_gauges` passes for each gauge it creates, in order."""
    created: list[dict[str, Any]] = []

    class Meter:
        def create_observable_gauge(self, **kw: Any) -> None:
            created.append(kw)

    metrics_gauges._register_worker_gauges(Meter())
    return created


def test_the_gauge_is_registered_unlabelled_by_operation() -> None:
    [gauge] = [g for g in _worker_gauges() if g["name"] == "loom.live.probe_failing_operations"]
    assert gauge["unit"] == "{operation}"
    assert gauge["callbacks"] == [metrics_gauges._live_probe_failing_reading]


def test_the_worker_gauges_are_each_registered_once() -> None:
    """Fails when a helper of `_register_worker_gauges` drops a gauge, or registers one
    twice."""
    names = [g["name"] for g in _worker_gauges()]
    assert sorted(names) == sorted(
        {
            "loom.worker.consecutive_failures",
            "loom.worker.partial_failures",
            "loom.repair.walk_age_seconds",
            "loom.after_write.oldest_step_seconds",
            "loom.governance.labelled_awaiting_review",
            "loom.governance.labelled_awaiting_review_oldest_s",
            "loom.knowledge.purge.lag_s",
            "loom.knowledge.stt.queue_age_seconds",
            "loom.conversation.embed_repair_lag_seconds",
            "loom.quota.orgs_near",
            "loom.knowledge.revocation_purge_overdue",
            "loom.source.tags_pending",
            "loom.catalog.cards_probe_failing",
            "loom.knowledge.rolling_overdue_sources",
            "loom.extractors.below_floor",
            "loom.decision.cascade.lag_s",
            "loom.decision.purge.lag_s",
            "loom.erasure.compaction_overdue_seconds",
            "loom.erasure.sagas",
            "loom.erasure.saga_oldest_in_flight_seconds",
            "loom.live.probe_failing_operations",
            "loom.credentials.overdue",
            "loom.langfuse.breaker",
        }
    )
