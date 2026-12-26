"""The usage meter (server/observability/usage_meter.py): what it counts, under which org
and day, and how a process's running totals reach `loom.usage_meter` once each. CH-free:
a fake client takes the flushes."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import textwrap
import uuid
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.ch import current_query_tag
from server.llm import customer
from server.observability import cost_accumulator, ledger, metrics, sli, usage_meter
from server.operations.base import Role
from tests.unit.schema_ddl import column_names

DAY = date(2030, 5, 17)


class _CH:
    """Takes inserts; `fail` makes the next ones raise, `lose_answer` makes the next one
    land and then raise, and `during` runs inside the next insert, before it answers."""

    def __init__(self, during: Any = None) -> None:
        self.inserts: list[dict[str, Any]] = []
        self.fail = False
        self.lose_answer = False
        self.during = during

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        if self.fail:
            raise ConnectionError("ClickHouse is away")
        self.inserts.append(
            {"table": table, "rows": rows, "settings": settings, "tag": current_query_tag()}
        )
        if self.lose_answer:
            self.lose_answer = False
            raise TimeoutError("read timed out")
        during, self.during = self.during, None
        if during is not None:
            during()

    def landed(self) -> dict[tuple[str, date, str], int]:
        """argMax(value, version) per key, as billing reads one process's rows."""
        best: dict[tuple[str, date, str], tuple[int, int]] = {}
        for insert in self.inserts:
            for r in insert["rows"]:
                key = (r["org"], r["day"], r["meter"])
                if key not in best or r["version"] > best[key][0]:
                    best[key] = (r["version"], r["value"])
        return {k: v for k, (_, v) in best.items()}


class _Counts:
    def __init__(self) -> None:
        self.lost: list[tuple[str, int]] = []
        self.unmetered: list[str] = []
        self.unattributed: list[tuple[str, int]] = []


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> list[date]:
    """The meter's clock, settable: `today[0]`."""
    clock = [DAY]
    monkeypatch.setattr(usage_meter, "_today", lambda: clock[0])
    return clock


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> _Counts:
    seen = _Counts()
    monkeypatch.setattr(metrics, "record_meter_lost", lambda r, n: seen.lost.append((r, n)))
    monkeypatch.setattr(metrics, "record_meter_unmetered", seen.unmetered.append)
    monkeypatch.setattr(
        metrics, "record_meter_unattributed", lambda r, n: seen.unattributed.append((r, n))
    )
    return seen


def _auth(
    org: str = "acme", *, subject: str = "sa:bot", consumer: str = "", roles: tuple[Role, ...] = ()
) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=("shop",),
        roles=roles,
        is_service_account=True,
        consumer=consumer,
    )


@pytest.fixture
def request_bag() -> Any:
    """A request admitted for (acme, shop) by an acme token."""
    bag = request_work.begin()
    bag.admitted = ("acme", "shop")
    set_current_auth(_auth())
    yield bag
    set_current_auth(None)
    request_work._current.set(None)


def _row(**over: Any) -> Any:
    base = {"kind": "request", "status_class": "ok", "slo_class": "write", "org": "acme"}
    return SimpleNamespace(**{**base, **over})


def _totals() -> dict[tuple[str, date, str], int]:
    return {k: t.value for k, t in usage_meter._totals.items()}


class _OwnCH:
    """The client `flush_final` makes for itself: its inserts go to `rows`, or raise."""

    rows: list[dict[str, Any]] = []
    fail = False

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        if self.fail:
            raise ConnectionError("ClickHouse is away")
        self.rows.extend(rows)


@pytest.fixture
def own_ch(monkeypatch: pytest.MonkeyPatch) -> type[_OwnCH]:
    from server.core import ch as ch_module

    class _Fresh(_OwnCH):
        rows: list[dict[str, Any]] = []

    monkeypatch.setattr(ch_module, "CHClient", _Fresh)
    return _Fresh


# -- the meter set ----------------------------------------------------------


def test_the_meters_are_the_five_request_classes_and_two_spend_meters() -> None:
    assert len(usage_meter.METERS) == 7
    assert not any("bytes" in m or "token" in m for m in usage_meter.METERS)
    classes = {
        sli.slo_class(name, writes=writes, admin=admin)
        for name in ("code.search", "memory.search", "memory.get")
        for writes in (True, False)
        for admin in (True, False)
    }
    assert {f"requests.{c}" for c in classes} == set(usage_meter.REQUEST_METERS)


# -- totals and flushes -----------------------------------------------------


async def test_a_thousand_calls_leave_one_total_per_key(today: list[date]) -> None:
    for _ in range(1000):
        usage_meter.add("acme", "requests.read", 1)
    assert _totals() == {("acme", DAY, "requests.read"): 1000}
    ch = _CH()
    assert await usage_meter.flush(ch)
    (insert,) = ch.inserts
    assert insert["table"] == "loom.usage_meter"
    assert [r["value"] for r in insert["rows"]] == [1000]
    # Every row carries every column: under FINAL an omitted one would land its default.
    assert list(insert["rows"][0]) == column_names("usage_meter")


async def test_a_flush_writes_only_changed_keys_under_a_higher_version(
    today: list[date],
) -> None:
    ch = _CH()
    usage_meter.add("acme", "requests.read", 1)
    usage_meter.add("beta", "requests.read", 1)
    await usage_meter.flush(ch)
    usage_meter.add("acme", "requests.read", 2)
    await usage_meter.flush(ch)
    first, second = ch.inserts
    assert [(r["org"], r["value"]) for r in second["rows"]] == [("acme", 3)]
    assert second["rows"][0]["version"] > first["rows"][0]["version"]
    # Nothing changed: no insert at all.
    await usage_meter.flush(ch)
    assert len(ch.inserts) == 2


async def test_a_failed_flush_is_superseded_by_the_next_one(today: list[date]) -> None:
    ch = _CH()
    usage_meter.add("acme", "requests.write", 1)
    ch.fail = True
    assert not await usage_meter.flush(ch)
    usage_meter.add("acme", "requests.write", 1)
    ch.fail = False
    assert await usage_meter.flush(ch)
    assert ch.landed() == {("acme", DAY, "requests.write"): 2}


async def test_a_retried_flush_landing_late_loses_to_the_later_one(today: list[date]) -> None:
    ch = _CH()
    usage_meter.add("acme", "requests.read", 1)
    await usage_meter.flush(ch)
    early = ch.inserts[-1]
    usage_meter.add("acme", "requests.read", 4)
    await usage_meter.flush(ch)
    ch.inserts.append(early)  # the first flush's retry, landing after the second
    assert ch.landed() == {("acme", DAY, "requests.read"): 5}


async def test_an_increment_made_while_a_flush_is_out_waits_for_the_next(
    today: list[date], monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(usage_meter.time, "monotonic", lambda: clock[0])

    def during() -> None:
        clock[0] = 1010.0
        usage_meter.add("acme", "requests.read", 2)
        clock[0] = 1020.0  # the insert answers

    ch = _CH(during)
    usage_meter.add("acme", "requests.read", 1)
    assert await usage_meter.flush(ch)
    assert _totals() == {("acme", DAY, "requests.read"): 3}
    clock[0] = 1030.0
    # The increment no flush holds waits from the landing it missed.
    assert usage_meter.unlanded_s() == 10.0
    assert await usage_meter.flush(ch)
    first, second = ch.inserts
    assert [r["value"] for r in second["rows"]] == [3]
    assert second["rows"][0]["version"] > first["rows"][0]["version"]
    assert usage_meter.unlanded_s() == 0.0


async def test_an_increment_before_midnight_while_a_flush_is_out_keeps_its_day(
    today: list[date],
) -> None:
    key = ("acme", DAY, "requests.read")

    def during() -> None:
        usage_meter.add("acme", "requests.read", 2)  # still the old day
        today[0] = DAY + timedelta(days=1)  # the insert answers after midnight

    ch = _CH(during)
    usage_meter.add("acme", "requests.read", 1)
    assert await usage_meter.flush(ch)
    # The flush that landed was taken before the increment: the day's key stays.
    assert _totals() == {key: 3}
    assert usage_meter.unlanded_s() > 0
    assert await usage_meter.flush(ch)
    first, second = ch.inserts
    assert second["rows"][0]["version"] > first["rows"][0]["version"]
    assert ch.landed() == {key: 3}
    assert not _totals()  # landed after its day ended


async def test_the_loop_flushes_under_its_tag_with_the_async_insert_settings(
    today: list[date], monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(usage_meter, "_interval", lambda: 0.01)
    usage_meter.add("acme", "requests.read", 1)
    task = asyncio.get_running_loop().create_task(usage_meter._run())
    for _ in range(100):
        await asyncio.sleep(0.01)
        if ch.inserts:
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    insert = ch.inserts[0]
    assert insert["tag"] == "usage_meter.flush"
    assert insert["settings"] == {"async_insert": 1, "wait_for_async_insert": 1}


def test_the_interval_follows_a_live_change(settings_override: Any) -> None:
    settings_override(usage_meter_flush_interval_s=15.0)
    assert usage_meter._interval() == 15.0
    settings_override(usage_meter_flush_interval_s=120.0)
    assert usage_meter._interval() == 120.0


async def test_the_insert_reaches_the_driver_with_async_insert_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import ch as ch_module

    sent: dict[str, Any] = {}

    class _Driver:
        async def insert(self, table: str, data: Any, **kw: Any) -> Any:
            sent.update(kw["settings"])

    client = ch_module.CHClient()
    client._client = _Driver()  # type: ignore[assignment]

    async def _types(table: str, columns: list[str]) -> list[str]:
        return ["String"] * len(columns)

    async def _guard(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(client, "_column_type_names", _types)
    monkeypatch.setattr(client, "_guard_schema", _guard)
    usage_meter.add("acme", "requests.read", 1)
    assert await usage_meter.flush(client)
    assert sent["async_insert"] == 1 and sent["wait_for_async_insert"] == 1


async def test_the_shutdown_drain_flushes(today: list[date]) -> None:
    ch = _CH()
    usage_meter.add("acme", "requests.read", 1)
    await usage_meter.drain(ch)
    assert ch.landed() == {("acme", DAY, "requests.read"): 1}


_LOST_PREFIX = "usage_meter: final flush failed: "


async def test_a_failed_final_flush_counts_its_increments_lost(
    today: list[date], counts: _Counts, caplog: pytest.LogCaptureFixture
) -> None:
    ch = _CH()
    ch.fail = True
    usage_meter.add("acme", "requests.read", 1)
    usage_meter.add("acme", "requests.read", 1)
    usage_meter.add("acme", "provider.cost_nano_usd", 700)
    with caplog.at_level(logging.ERROR, logger=usage_meter.log.name):
        await usage_meter.drain(ch)
    assert counts.lost == [("final_flush", 3)]
    (line,) = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert line.startswith(_LOST_PREFIX)
    record = json.loads(line.removeprefix(_LOST_PREFIX))
    assert record["org"] == "acme" and uuid.UUID(record["process"])
    assert record["totals"] == {f"{DAY} requests.read": 2, f"{DAY} provider.cost_nano_usd": 700}
    # Counted once: a second final flush finds nothing pending.
    await usage_meter.drain(ch)
    assert counts.lost == [("final_flush", 3)]


def _logged(caplog: pytest.LogCaptureFixture) -> dict[tuple[str, date, str], int]:
    """The largest running total the ERROR lines logged per key, parsed from their text as
    billing reads them."""
    logged: dict[tuple[str, date, str], int] = {}
    for r in caplog.records:
        if r.levelno == logging.ERROR:
            record = json.loads(r.getMessage().removeprefix(_LOST_PREFIX))
            for day_meter, value in record["totals"].items():
                day, meter = day_meter.split(" ")
                key = (record["org"], date.fromisoformat(day), meter)
                logged[key] = max(logged.get(key, 0), value)
    return logged


async def test_billing_adds_exactly_the_share_no_flush_landed(
    today: list[date], counts: _Counts, caplog: pytest.LogCaptureFixture
) -> None:
    """A flush whose answer is lost lands silently; the lines' running totals less the
    process's landed rows is what was lost, whichever flush landed."""
    ch = _CH()
    usage_meter.add("acme", "requests.read", 1)
    usage_meter.add("beta", "requests.read", 1)
    assert await usage_meter.flush(ch)  # lands and says so
    usage_meter.add("acme", "requests.read", 2)
    ch.lose_answer = True
    assert not await usage_meter.flush(ch)  # lands, but the client hears a timeout
    usage_meter.add("acme", "requests.read", 4)
    usage_meter.add("beta", "requests.read", 16)
    ch.fail = True
    assert not await usage_meter.flush(ch)  # never sent
    usage_meter.add("acme", "requests.read", 8)
    with caplog.at_level(logging.ERROR, logger=usage_meter.log.name):
        await usage_meter.drain(ch)  # never sent either
    landed = ch.landed()
    correction = {k: max(0, v - landed.get(k, 0)) for k, v in _logged(caplog).items()}
    assert correction == {
        ("acme", DAY, "requests.read"): 4 + 8,
        ("beta", DAY, "requests.read"): 16,
    }
    assert {k: v + correction[k] for k, v in landed.items()} == _totals()


async def test_a_final_flush_that_hangs_is_cut_and_counted_lost(
    today: list[date],
    counts: _Counts,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import events

    class _Hangs(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None):
            await asyncio.Event().wait()  # accepted the connection, never answers

    monkeypatch.setattr(events, "SHUTDOWN_DRAIN_S", 0.05)
    usage_meter.add("acme", "requests.read", 1)
    with caplog.at_level(logging.ERROR, logger=usage_meter.log.name):
        await usage_meter.drain(_Hangs())
    assert counts.lost == [("final_flush", 1)]
    assert any("final flush failed" in r.getMessage() for r in caplog.records)
    # The lifespan's own budget cancels the drains first: counted lost all the same.
    monkeypatch.setattr(events, "SHUTDOWN_DRAIN_S", 60.0)
    usage_meter.add("acme", "requests.read", 1)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(usage_meter.drain(_Hangs()), 0.05)
    assert counts.lost == [("final_flush", 1), ("final_flush", 1)]


async def test_a_drain_cancelled_while_the_loop_stops_counts_lost(
    today: list[date], counts: _Counts
) -> None:
    async def slow_to_stop() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.Event().wait()

    usage_meter._task = asyncio.create_task(slow_to_stop())
    await asyncio.sleep(0)
    usage_meter.add("acme", "requests.read", 1)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(usage_meter.drain(_CH()), 0.05)
    assert counts.lost == [("final_flush", 1)]


def _points(memory: Any) -> dict[tuple[str, str], int]:
    """(metric, reason) -> value of every point the reader holds, zeros included."""
    data = memory.get_metrics_data()
    return {
        (metric.name, p.attributes["reason"]): p.value
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        for p in metric.data.data_points
    }


async def test_the_meters_metrics_start_at_zero_and_export_a_lost_final_flush(
    today: list[date], monkeypatch: pytest.MonkeyPatch
) -> None:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    memory = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[memory])
    for name in ("_meter_lost", "_meter_unattributed", "_meter_unmetered"):
        monkeypatch.setattr(metrics, name, None)
    try:
        metrics._init_usage_meter_instruments(provider.get_meter("test"))
        zeros = {
            **{("loom.meter.lost_total", r): 0 for r in usage_meter.LOST_REASONS},
            **{
                ("loom.meter.unattributed_cost_nano_usd", r): 0
                for r in usage_meter.UNATTRIBUTED_REASONS
            },
            **{("loom.meter.unmetered_requests", r): 0 for r in usage_meter.UNMETERED_REASONS},
        }
        assert _points(memory) == zeros

        ch = _CH()
        ch.fail = True
        usage_meter.add("acme", "requests.read", 1)
        await usage_meter.drain(ch)
        assert _points(memory) == {**zeros, ("loom.meter.lost_total", "final_flush"): 1}
    finally:
        provider.shutdown()


def test_a_final_flush_that_hangs_at_exit_is_cut_and_counted_lost(
    own_ch: type[_OwnCH],
    counts: _Counts,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import events

    async def hangs(*_: Any, **__: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(own_ch, "insert", hangs)
    monkeypatch.setattr(events, "SHUTDOWN_DRAIN_S", 0.05)
    usage_meter.add("acme", "requests.read", 1)
    with caplog.at_level(logging.WARNING, logger=usage_meter.log.name):
        usage_meter.flush_final()
    assert counts.lost == [("final_flush", 1)]
    lines = [r.getMessage() for r in caplog.records]
    assert any("final flush timed out" in line for line in lines)
    assert any("final flush failed" in line for line in lines)


_SCRIPT = """
import json
from server.core import ch


class Printing:
    async def connect(self): pass

    async def disconnect(self): pass

    async def insert(self, table, rows, settings=None):
        print(json.dumps(rows, default=str))


ch.CHClient = Printing
from server.observability import usage_meter

usage_meter.add("acme", "requests.read", 2)
"""


def test_a_script_that_exits_normally_lands_its_totals_through_the_atexit_hook() -> None:
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(root)}
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_SCRIPT)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    (rows,) = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("[")]
    assert [(r["org"], r["meter"], r["value"]) for r in rows] == [("acme", "requests.read", 2)]


def test_flush_final_lands_on_a_client_of_its_own(own_ch: type[_OwnCH]) -> None:
    usage_meter.add("acme", "requests.read", 1)
    usage_meter.flush_final()
    assert [r["value"] for r in own_ch.rows] == [1]
    usage_meter.flush_final()  # nothing left: no second insert
    assert len(own_ch.rows) == 1


def test_flush_final_warns_of_no_org_spend_once_without_an_exporter(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, counts: _Counts
) -> None:
    from server.observability import otel

    monkeypatch.setattr(otel, "_metrics_started", False)
    usage_meter.count_spend(0.000002, estimated=False)
    with caplog.at_level(logging.WARNING, logger=usage_meter.log.name):
        usage_meter.flush_final()
        usage_meter.flush_final()  # the atexit hook, after dispatch's final flush
    (line,) = [r.getMessage() for r in caplog.records if "no org" in r.getMessage()]
    assert "2000" in line


@pytest.mark.parametrize("fail", [False, True])
def test_a_cli_command_lands_its_spend_through_dispatchs_final_flush(
    own_ch: type[_OwnCH], counts: _Counts, caplog: pytest.LogCaptureFixture, fail: bool
) -> None:
    from server.cli import dispatch

    own_ch.fail = fail

    def command(args: argparse.Namespace) -> int:
        cost_accumulator.report_charge("gpt-4o", 0.5)
        return 3

    args = argparse.Namespace(cmd="demo-cmd", org="acme", func=command)
    with caplog.at_level(logging.ERROR, logger=usage_meter.log.name):
        assert dispatch._dispatch(args) == 3  # the command's own code either way
    if fail:
        assert own_ch.rows == [] and counts.lost == [("final_flush", 1)]
        assert any("final flush failed" in r.getMessage() for r in caplog.records)
    else:
        assert [(r["org"], r["meter"], r["value"]) for r in own_ch.rows] == [
            ("acme", "provider.cost_nano_usd", 500_000_000)
        ]


# -- days -------------------------------------------------------------------


async def test_a_landed_day_that_ended_leaves_memory(today: list[date]) -> None:
    ch = _CH()
    usage_meter.add("acme", "requests.read", 1)
    today[0] = DAY + timedelta(days=1)
    usage_meter.add("acme", "requests.read", 1)
    await usage_meter.flush(ch)
    assert set(_totals()) == {("acme", DAY + timedelta(days=1), "requests.read")}


async def test_failed_flushes_keep_every_day_and_report_the_oldest(
    today: list[date], monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _CH()
    ch.fail = True
    clock = [1000.0]
    monkeypatch.setattr(usage_meter.time, "monotonic", lambda: clock[0])
    for d in range(4):
        today[0] = DAY + timedelta(days=d)
        usage_meter.add("acme", "requests.read", 1)
        await usage_meter.flush(ch)
        clock[0] += 86_400
    assert {k[1] for k in _totals()} == {DAY + timedelta(days=d) for d in range(4)}
    assert usage_meter.unlanded_s() == 4 * 86_400
    ch.fail = False
    await usage_meter.flush(ch)
    assert usage_meter.unlanded_s() == 0.0


def test_an_increment_counts_under_the_process_clock_day(
    today: list[date], request_bag: Any
) -> None:
    # The event was stamped 23:59:59.9; it is counted after midnight.
    today[0] = DAY + timedelta(days=1)
    usage_meter.count_request(_row(ts="2030-05-17T23:59:59.900Z"))
    assert _totals() == {("acme", DAY + timedelta(days=1), "requests.write"): 1}


async def test_a_dropped_day_is_never_made_again(today: list[date], counts: _Counts) -> None:
    ch = _CH()
    usage_meter.add("acme", "requests.read", 5)
    today[0] = DAY + timedelta(days=1)
    await usage_meter.flush(ch)
    assert not _totals()
    today[0] = DAY  # the clock stepped back across midnight
    usage_meter.add("acme", "requests.read", 1)
    assert counts.lost == [("dropped_day", 1)]
    assert not _totals()
    await usage_meter.flush(ch)
    assert ch.landed() == {("acme", DAY, "requests.read"): 5}


# -- what a request row bills -------------------------------------------------


def test_an_admitted_ok_request_bills_its_class(request_bag: Any, counts: _Counts) -> None:
    usage_meter.count_request(_row(slo_class="search"))
    assert list(_totals().values()) == [1]
    assert next(iter(_totals()))[::2] == ("acme", "requests.search")
    assert counts.unmetered == []


@pytest.mark.parametrize(
    "row",
    [
        _row(status_class="client"),
        _row(status_class="server"),
        _row(slo_class=""),
        _row(kind="service"),
    ],
)
def test_refused_failed_and_unclassed_rows_count_nowhere(
    request_bag: Any, counts: _Counts, row: Any
) -> None:
    usage_meter.count_request(row)
    assert not _totals() and counts.unmetered == []


def test_unbilled_ok_rows_are_counted_by_reason(request_bag: Any, counts: _Counts) -> None:
    usage_meter.count_request(_row(org="beta"))
    request_bag.replayed = True
    usage_meter.count_request(_row())
    request_bag.replayed = False
    set_current_auth(_auth(consumer="loom-assistant"))
    usage_meter.count_request(_row())
    set_current_auth(_auth("beta", roles=(Role.PLATFORM_ADMIN,)))  # a platform admin of beta
    usage_meter.count_request(_row())
    set_current_auth(_auth("*"))  # an org-wide token, acting outside the signup org
    usage_meter.count_request(_row())
    request_bag.admitted = None
    usage_meter.count_request(_row())
    assert counts.unmetered == [
        "org_mismatch",
        "replay",
        "answer_token",
        "other_org",
        "other_org",
        "no_admission",
    ]
    assert not _totals()


def _ledgered(*_: Any, success: bool, **__: Any) -> None:
    """The transport's ledger row, as the meter's hook sees it."""
    usage_meter.count_request(_row(status_class="ok" if success else "client"))


def _stored(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.idempotency import CacheHit
    from server.transport import gates

    async def check(*_: Any, **__: Any) -> gates.Replay:
        return gates.Replay(hit=CacheHit(200, {"ok": True}, {}))

    monkeypatch.setattr(gates, "idempotency_check", check)


async def test_an_http_replay_is_not_billed(
    request_bag: Any, counts: _Counts, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.transport import http

    _stored(monkeypatch)
    monkeypatch.setattr(http, "_emit_event", _ledgered)
    replay = await http._idempotency_gate(
        SimpleNamespace(name="memory.set"),  # type: ignore[arg-type]
        SimpleNamespace(headers={"Idempotency-Key": "k"}),  # type: ignore[arg-type]
        SimpleNamespace(headers={}),  # type: ignore[arg-type]
        http._HttpCall(request_id="r"),
        None,  # type: ignore[arg-type]
        {},
    )
    assert replay.hit is not None
    assert counts.unmetered == ["replay"] and not _totals()


async def test_an_mcp_replay_is_not_billed(
    request_bag: Any, counts: _Counts, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.transport import mcp_call
    from server.transport.next_render import mcp_listing

    _stored(monkeypatch)
    monkeypatch.setattr(mcp_call, "_emit_mcp_event", _ledgered)
    monkeypatch.setattr(mcp_call, "keep_coverage", lambda model, body, lean: body)
    monkeypatch.setattr(mcp_call, "tool_text", lambda model, body: "ok")
    call = SimpleNamespace(
        req_id=1,
        op=SimpleNamespace(name="memory.set", output_model=None),
        arguments={},
        auth=None,
        target=None,
        input_obj=None,
        request_id="r",
        stamped_run=False,
        toolset=None,
        listing=lambda: mcp_listing(None, None),
    )
    response, _, _ = await mcp_call._idempotency_gate(call, "memory.set", "k")  # type: ignore[arg-type]
    assert response is not None and response["result"]["_meta"] == {"idempotentReplay": True}
    assert counts.unmetered == ["replay"] and not _totals()


def _event(**over: Any) -> Any:
    from datetime import UTC, datetime

    from server.observability.events import AgentEvent

    base: dict[str, Any] = {
        "ts": datetime.now(UTC),
        "org": "acme",
        "namespace": "shop",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "operation": "memory.set",
        "request_id": "r",
        "latency_ms": 1,
        "success": True,
        "error_code": "",
        "kind": "request",
        "slo_class": "write",
        "status_class": "ok",
    }
    return AgentEvent(**{**base, **over})


def test_an_emitted_and_a_held_row_count_once(
    request_bag: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted: list[Any] = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=emitted.append))
    monkeypatch.setattr("server.auth.tenancy.attributable", lambda org: True)
    assert ledger._dispatch_event(_event())
    ledger.set_event_hold(lambda e: True)
    try:
        assert ledger._dispatch_event(_event())
    finally:
        ledger.set_event_hold(None)
    assert len(emitted) == 1
    assert _totals() == {("acme", usage_meter._today(), "requests.write"): 2}


def test_a_second_marked_event_of_one_request_counts_nothing(
    request_bag: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("server.auth.tenancy.attributable", lambda org: True)
    monkeypatch.setattr(request_work, "claim_marked_event", lambda: False)
    assert not ledger._dispatch_event(_event(mirror_marked=True))
    assert not _totals()


def test_a_marked_request_is_metered(request_bag: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import request_tail

    monkeypatch.setattr("server.auth.tenancy.attributable", lambda org: True)
    monkeypatch.setattr(request_work, "claim_marked_event", lambda: True)
    monkeypatch.setattr(request_tail, "defer_required", lambda commit: True)
    assert ledger._dispatch_event(_event(mirror_marked=True))
    assert list(_totals().values()) == [1]


# -- what a model call bills ---------------------------------------------------


def test_spend_bills_the_org_a_job_names(counts: _Counts) -> None:
    with customer.for_org("acme"):
        cost_accumulator.report_charge("gpt-4o", 0.5)
    assert _totals() == {("acme", usage_meter._today(), "provider.cost_nano_usd"): 500_000_000}


def test_spend_in_a_request_bills_its_admitted_org(request_bag: Any) -> None:
    cost_accumulator.report_llm("gpt-4o", 1000, 1000)
    ((org, _, meter),) = _totals()
    assert (org, meter) == ("acme", "provider.cost_nano_usd")


def test_spend_with_no_org_and_system_spend_are_unattributed(counts: _Counts) -> None:
    cost_accumulator.report_charge("gpt-4o", 0.000001)
    with customer.system():
        cost_accumulator.report_charge("gpt-4o", 0.000002)
    assert counts.unattributed == [("no_org", 1000), ("system", 2000)]
    assert not _totals()


def test_spend_by_a_token_acting_in_another_org_is_unattributed(
    request_bag: Any, counts: _Counts
) -> None:
    set_current_auth(_auth("platform"))
    cost_accumulator.report_charge("gpt-4o", 0.000001)
    assert counts.unattributed == [("other_org", 1000)]
    assert not _totals()


def test_estimated_spend_adds_to_both_spend_meters() -> None:
    from server.observability import provider_budget

    with customer.for_org("acme"):
        cost_accumulator.report_llm("gpt-4o", 1000, 0)
        reported = _totals()[("acme", usage_meter._today(), "provider.cost_nano_usd")]
        assert ("acme", usage_meter._today(), "provider.cost_estimated_nano_usd") not in _totals()
        cost_accumulator.report_charge("gpt-4o", 0.25, estimated=True)
        cost_accumulator.report_embed("gemini-embedding-001", 1000, estimated=True)
        budget = provider_budget.Budget(allowance=1.0)
        budget.sends.append(provider_budget.Send("gpt-4o", 0.125))
        budget.report_unknown()
    totals = _totals()
    estimated = 250_000_000 + 150_000 + 125_000_000
    assert totals[("acme", usage_meter._today(), "provider.cost_estimated_nano_usd")] == estimated
    assert totals[("acme", usage_meter._today(), "provider.cost_nano_usd")] == (
        reported + estimated
    )


def _spend() -> tuple[int, int]:
    totals = _totals()
    day = usage_meter._today()
    return (
        totals.get(("acme", day, "provider.cost_nano_usd"), 0),
        totals.get(("acme", day, "provider.cost_estimated_nano_usd"), 0),
    )


def test_the_assistants_charge_for_a_call_with_no_usage_is_estimated() -> None:
    from server.assistant.app import agent
    from server.llm import agent as models

    generation = SimpleNamespace(record_accounting=lambda **_: None)
    # Sent, and failed before its usage arrived: charged its reservation.
    turn = models.Turn()
    turn.mark_sent()
    with customer.for_org("acme"):
        agent._account(agent.State(), turn, "gpt-4o", 0.25, generation)
    assert _spend() == (250_000_000, 250_000_000)


def test_vertex_charges_an_unreported_reply_as_estimated() -> None:
    pytest.importorskip("google.auth")
    from server.llm import vertex

    generation = SimpleNamespace(record_accounting=lambda **_: None)
    with customer.for_org("acme"):
        vertex._report_unreported(
            generation,
            "gpt-4o",  # any priced model: an unpriced one is charged 0
            {"contents": "a question"},
            100,
        )
    cost, estimated = _spend()
    assert cost == estimated > 0


# -- the process key -------------------------------------------------------------


def test_the_process_key_is_a_uuid_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import instances

    key = usage_meter._process()
    assert uuid.UUID(key).version == 4
    assert key == str(uuid.UUID(instances.instance_id()))
    # Same hostname:pid after a container restart: a new uuid4 all the same.
    monkeypatch.setattr(instances, "_process", None)
    assert usage_meter._process() != key


def _in_a_child(adds: int, own_ch: type[_OwnCH]) -> list[dict[str, Any]]:
    """Fork; the child adds `adds` to the parent's key, runs the final flush it would run
    at exit, and sends back the rows it wrote, its lock's sameness and whether it started
    empty."""
    parent_lock = usage_meter._lock
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # the child
        try:
            seen = {"same_lock": usage_meter._lock is parent_lock, "empty": not usage_meter._totals}
            if adds:
                usage_meter.add("acme", "requests.read", adds)
            usage_meter.flush_final()
            os.write(write, json.dumps({**seen, "rows": own_ch.rows}, default=str).encode())
        finally:
            os._exit(0)
    os.close(write)
    os.waitpid(pid, 0)
    with os.fdopen(read) as pipe:
        sent = json.load(pipe)
    assert (sent["same_lock"], sent["empty"]) == (False, True)
    return sent["rows"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_a_forked_child_starts_with_none_of_its_parents_totals(
    today: list[date], own_ch: type[_OwnCH]
) -> None:
    usage_meter.add("acme", "requests.read", 5)
    assert _in_a_child(0, own_ch) == []  # added nothing: no row
    (child,) = _in_a_child(2, own_ch)
    assert child["value"] == 2 and child["process"] != usage_meter._process()
    ch = _CH()
    assert asyncio.run(usage_meter.flush(ch))
    (parent,) = ch.inserts[0]["rows"]
    assert parent["value"] == 5
    # Billing's read: argMax(value, version) per process, then the sum.
    newest: dict[str, tuple[int, int]] = {}
    for r in [parent, child]:
        if r["process"] not in newest or r["version"] > newest[r["process"]][0]:
            newest[r["process"]] = (r["version"], r["value"])
    assert sum(value for _, value in newest.values()) == 7
