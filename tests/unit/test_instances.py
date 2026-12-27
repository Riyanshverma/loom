"""loom.instances: each process's heartbeat row, the live replica count the rate
limiter divides by, and the beat's drift check and leader publish."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import deployment_config as dc
from server.core import election_fence, instances, org_registry, pg, pg_instances, ratelimit
from server.core.background import create_deferred_task
from server.core.ch import _heartbeat_slot_var
from server.core.election_fence import NO_TERM
from server.core.ratelimit import Limit, Limiter
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

# The term `leader.leading_term()` gives an `auto` process that leads the deployment under
# ClickHouse-only, as here: fenced, with no token, since only a Postgres take draws one.
_LEADING = NO_TERM


class _Ch:
    """Holds instance rows by key, as KeeperMap does, and the config row."""

    def __init__(self, live: list[dict[str, Any]] | None = None) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.extra_live = live or []
        self.executed: list[str] = []
        self.read: list[str] = []
        self.config: dict[str, Any] | None = None

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.read.append(sql)
        if "system.tables" in sql:
            return {"engine": "KeeperMap"}
        if self.config is None:
            return None
        import json

        return {"value": json.dumps(self.config), "published_by": "", "published_at": ""}

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        assert params is not None
        self.read.append(sql)
        mine = [
            {**r, "last_stopped": r["stopped"]}
            for r in self.rows.values()
            if r["deployment"] == params["dep"] and not r["stopped"]
        ]
        return mine + self.extra_live

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        if table == instances.TABLE:
            for r in rows:
                self.rows[r["instance_id"]] = r
        elif table == instances.CELL_TABLE:
            raise AssertionError("a cell row went to ClickHouse")
        else:
            self.config = json.loads(str(rows[0]["value"]))

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        self.executed.append(sql)


# The instance row's columns in the order the beat's upsert binds them.
_UPSERTED = tuple(name for name, _ in pg_instances._BEAT_COLUMNS)


class _Postgres:
    """The Postgres authority: a beat's transactions land their upserts in `rows` (the
    instance rows) and `cells`, the live read reads `rows`, and the pooled statements outside
    a transaction (the leader's sweeps) are recorded in `pooled`. `placed` holds, for each
    transaction, read and pooled statement in turn, whether it ran on the heartbeat place.
    With `fail_beat` set every transaction is refused, as a Postgres that is down refuses
    one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.cells: dict[str, dict[str, Any]] = {}
        self.transactions: list[list[str]] = []
        self.reads: list[str] = []
        self.pooled: list[tuple[Any, ...]] = []
        self.placed: list[tuple[str, bool]] = []
        self.fail_beat = False
        monkeypatch.setattr(settings, "storage_authority", "postgres")

        @contextlib.asynccontextmanager
        async def transaction() -> AsyncIterator[Any]:
            self.placed.append(("transaction", pg._HEARTBEAT.held.get()))
            if self.fail_beat:
                raise pg.PostgresUnavailableError("down")
            sent: list[str] = []
            self.transactions.append(sent)

            async def execute(sql: str, *args: Any) -> str:
                assert not _heartbeat_slot_var.get(), "the beat took a ClickHouse slot"
                sent.append(sql)
                if sql == pg_instances._UPSERT:
                    self.rows[args[0]] = dict(zip(_UPSERTED, args, strict=True))
                elif sql == instances._UPSERT_CELL:
                    instance_id, cell, mode, fingerprint = args
                    self.cells[instance_id] = {
                        "cell": cell,
                        "tenancy_mode": mode,
                        "fingerprint": json.loads(fingerprint),
                    }
                return "OK"

            yield SimpleNamespace(execute=execute)

        async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
            self.placed.append(("read", pg._HEARTBEAT.held.get()))
            self.reads.append(sql)
            assert sql == pg_instances._LIVE, sql
            every, deployment, _window_s = args
            return [
                {**r, "last_stopped": r["stopped"]}
                for r in self.rows.values()
                if not r["stopped"] and (every or r["deployment"] == deployment)
            ]

        async def pooled(sql: str, *args: Any) -> str:
            self.placed.append(("pooled", pg._HEARTBEAT.held.get()))
            self.pooled.append((sql, *args))
            return "DELETE 0"

        monkeypatch.setattr(pg, "transaction", transaction)
        monkeypatch.setattr(pg, "fetch", fetch)
        monkeypatch.setattr(pg, "execute", pooled)


async def _its_tasks() -> None:
    """Wait for the Postgres tasks a beat started (the leader's sweeps)."""
    await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))


def _beat(ch: Any, term: election_fence.Term | None = None) -> None:
    """One beat, then the tasks it started."""

    async def run() -> None:
        await instances.tick(ch, term=term)
        await _its_tasks()

    asyncio.run(run())


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    instances._reset_for_tests()
    monkeypatch.setattr(settings, "deployment", True)
    monkeypatch.setattr(settings, "replica_count", 1)
    monkeypatch.setattr(settings, "web_workers", 1)
    monkeypatch.setitem(dc.STATE, "drift", [])
    yield
    instances._reset_for_tests()


def test_a_beat_writes_this_process_row_with_its_fingerprints() -> None:
    ch = _Ch()
    asyncio.run(instances.tick(ch, term=None))
    row = ch.rows[instances.instance_id()]
    assert row["deployment"] == 1 and row["stopped"] == 0
    assert row["build_commit"] == settings.build_commit
    assert row["config_fp"] == dc.fingerprints(settings)["config_fp"]
    assert {"settings_fp", "keys_fp", "started_at", "host", "pid"} <= set(row)
    assert row["serving"] == 1 and row["schema_version"] == instances.schema_version() > 0


def test_a_postgres_beat_is_one_transaction_and_one_read_on_the_heartbeat_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One transaction upserts the instance row and the cell row, committed after the local
    flush, so a stalled synchronous standby holds no beat; then one read of the live rows.
    Both take the heartbeat connection and no ClickHouse slot, and no ClickHouse statement
    names loom.instances."""
    postgres = _Postgres(monkeypatch)
    ch = _Ch()
    _beat(ch)
    assert postgres.transactions == [
        [org_registry.LOCAL_COMMIT, pg_instances._UPSERT, instances._UPSERT_CELL]
    ]
    assert postgres.reads == [pg_instances._LIVE]
    assert postgres.placed == [("transaction", True), ("read", True)]
    mine = postgres.rows[instances.instance_id()]
    assert mine == {**instances.row(), "started_at": mine["started_at"]}
    assert mine["serving"] == 1 and mine["stopped"] == 0
    cell = instances.cell_row()
    assert postgres.cells[instances.instance_id()] == {
        "cell": cell["cell"],
        "tenancy_mode": cell["tenancy_mode"],
        "fingerprint": json.loads(cell["fingerprint"]),
    }
    assert [r["instance_id"] for r in instances.live_rows()] == [instances.instance_id()]
    assert ch.rows == {} and not [sql for sql in ch.read if instances.TABLE in sql]
    assert postgres.pooled == []


def test_a_postgres_stop_marks_the_row_stopped_on_the_heartbeat_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    postgres = _Postgres(monkeypatch)
    ch = _Ch()
    _beat(ch)
    asyncio.run(instances.stop(ch))
    assert postgres.transactions[-1] == [org_registry.LOCAL_COMMIT, pg_instances._UPSERT]
    assert postgres.placed[-1] == ("transaction", True)
    assert postgres.rows[instances.instance_id()]["stopped"] is True
    assert asyncio.run(instances.read_live(ch)) == []


def test_the_beat_holds_its_place_for_its_own_statements_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the beat reads the workers lease, checks or publishes the configuration
    on the heartbeat connection, or when a sweep it starts inherits the place: those take
    request places, so the heartbeat connection stays free for the next beat."""
    postgres = _Postgres(monkeypatch)
    on_place: dict[str, bool] = {}

    def noting(name: str) -> Any:
        async def call(*_: Any, **__: Any) -> None:
            on_place[name] = pg._HEARTBEAT.held.get()

        return call

    def readers(_term: Any) -> None:
        create_deferred_task(noting("readers")(), name="test-readers")

    monkeypatch.setattr(instances, "_on_beat", noting("on_beat"))
    monkeypatch.setattr(dc, "check", noting("check"))
    monkeypatch.setattr(dc, "publish", noting("publish"))
    monkeypatch.setattr(instances.org_registry, "sweep_readers", readers)
    _beat(_Ch(), election_fence.Term(7))
    assert on_place == dict.fromkeys(("on_beat", "check", "publish", "readers"), False)
    assert postgres.placed == [
        ("transaction", True),
        ("read", True),
        ("pooled", False),
        ("pooled", False),
    ]


def test_the_next_beat_carries_a_changed_mode_and_the_first_cell_state_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    postgres = _Postgres(monkeypatch)
    mode, marked = ["recording"], [None]
    monkeypatch.setattr(instances.cell, "reported_mode", lambda: mode[0])
    monkeypatch.setattr(instances.cell, "marked", lambda: marked[0])
    ch = _Ch()
    _beat(ch)
    row = postgres.cells[instances.instance_id()]
    assert (row["tenancy_mode"], row["fingerprint"]["marked"]) == ("recording", None)
    mode[0], marked[0] = "enforced", True
    _beat(ch)
    row = postgres.cells[instances.instance_id()]
    assert (row["tenancy_mode"], row["fingerprint"]["marked"]) == ("enforced", True)


def test_a_failed_postgres_beat_leaves_the_rest_of_the_beat_to_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The beat still checks the configuration and starts the reader sweep; with no live
    rows read the leader neither publishes nor sweeps. The next beat writes the row."""
    postgres = _Postgres(monkeypatch)
    postgres.fail_beat = True
    ran: list[str] = []

    async def check(_ch: Any) -> None:
        ran.append("check")

    async def publish(_ch: Any, **_: Any) -> None:
        ran.append("publish")

    monkeypatch.setattr(dc, "check", check)
    monkeypatch.setattr(dc, "publish", publish)
    monkeypatch.setattr(instances.org_registry, "sweep_readers", lambda _t: ran.append("readers"))
    ch = _Ch()
    _beat(ch, _LEADING)
    assert ran == ["check", "readers"] and postgres.rows == postgres.cells == {}
    assert postgres.pooled == [] and instances.live_rows() == []
    postgres.fail_beat = False
    _beat(ch)
    assert instances.instance_id() in postgres.rows and instances.instance_id() in postgres.cells


def test_the_leader_sweeps_old_rows_in_postgres_in_its_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both tables' sweeps, in a task the beat starts, fenced by the leader's term; no
    ClickHouse ALTER."""
    postgres = _Postgres(monkeypatch)
    ch = _Ch()
    _beat(ch, election_fence.Term(7))
    assert postgres.pooled == [
        (pg_instances._PRUNE, instances.PRUNE_AFTER_S, False, 7),
        (instances._SWEEP_CELL_ROWS, instances.PRUNE_AFTER_S, False, 7),
    ]
    assert ch.executed == []


def test_one_failing_postgres_sweep_leaves_the_other_to_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    postgres = _Postgres(monkeypatch)
    sent: list[str] = []

    async def pooled(sql: str, *args: Any) -> str:
        sent.append(sql)
        if sql == pg_instances._PRUNE:
            raise pg.PostgresUnavailableError("down")
        return "DELETE 0"

    monkeypatch.setattr(pg, "execute", pooled)
    _beat(_Ch(), election_fence.Term(7))
    assert sent == [pg_instances._PRUNE, instances._SWEEP_CELL_ROWS]
    assert postgres.transactions  # the beat itself was written


def test_the_recent_read_binds_attach_time_on_postgres_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`since` is the time attach read on Postgres (step 4), bound beside the live window
    and the boot allowance; tests/integration/test_instances_pg.py runs the statement."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    sent: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, *args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    assert asyncio.run(instances.read_recent(window_s=60, since=at)) == []
    live_s, boot_s = instances.live_window_s(), instances.boot_allowance_s()
    assert sent == [(pg_instances._RECENT, live_s, boot_s, 60, at)]


class _Rows:
    """A Postgres connection of the beat's own: the instance rows, the cell rows and what it
    sent, through pg's own pool and transaction code."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.sent: list[str] = []

    def is_closed(self) -> bool:
        return False

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append(sql)
        if sql == pg_instances._UPSERT:
            self.rows[args[0]] = dict(zip(_UPSERTED, args, strict=True))
        return "OK"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
        return [{**r, "last_stopped": r["stopped"]} for r in self.rows.values()]

    def transaction(self) -> Any:
        class Tx:
            async def start(self) -> None:
                pass

            async def commit(self) -> None:
                pass

            async def rollback(self) -> None:
                pass

        return Tx()


class _Pool:
    def __init__(self, conn: _Rows) -> None:
        self.conn = conn
        self.out = 0

    async def acquire(self, *, timeout: float) -> _Rows:  # noqa: ASYNC109 — asyncpg's API
        self.out += 1
        return self.conn

    async def release(self, conn: _Rows, *, timeout: float) -> None:  # noqa: ASYNC109
        self.out -= 1


def test_a_full_request_pool_never_holds_a_postgres_beat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the beat waits for a request place, as the earlier pooled cell beat did:
    with every request place held for four beat intervals a request answers 503, and each
    beat still writes the row and reads it live on the heartbeat connection."""
    import weakref

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "deployment", False)
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(settings, "pg_acquire_wait_ms", 20)
    monkeypatch.setattr(settings, "instance_heartbeat_seconds", 0.05)
    monkeypatch.setattr(pg, "_pool_places_by_loop", weakref.WeakKeyDictionary())
    conn = _Rows()
    pool = _Pool(conn)

    async def opened() -> _Pool:
        return pool

    monkeypatch.setattr(pg, "_pool_for_loop", opened)

    async def run() -> None:
        leave, entered = asyncio.Event(), [asyncio.Event() for _ in range(2)]

        async def hold(i: int) -> None:
            async with pg.connection():
                entered[i].set()
                await leave.wait()

        holders = [asyncio.create_task(hold(i)) for i in range(2)]
        await asyncio.gather(*(e.wait() for e in entered))
        try:

            async def request() -> None:
                pg.answer_request()
                await pg.fetch("SELECT 1")

            with pytest.raises(pg.PgPoolBusyError):
                await asyncio.create_task(request())
            for _ in range(4):
                conn.sent.clear()
                await asyncio.sleep(settings.instance_heartbeat_seconds)
                await instances.tick(_Ch(), term=None)
                assert conn.sent[1:3] == [pg_instances._UPSERT, instances._UPSERT_CELL]
                assert conn.sent[-1] == pg_instances._LIVE
                assert [r["instance_id"] for r in instances.live_rows()] == [
                    instances.instance_id()
                ]
                assert pg.pool_reading()["in_use"] == 2
        finally:
            leave.set()
            await asyncio.gather(*holders)

    asyncio.run(run())


def test_the_copy_reads_the_keepermap_without_final_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A KeeperMap refuses FINAL and holds one row a key; the pages go by instance id."""
    from server.core import mode_steps

    monkeypatch.setattr(instances, "_COPY_PAGE", 2)
    keys = ["a", "b", "c"]
    reads: list[tuple[str, dict[str, Any]]] = []

    class _Keeper:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            reads.append((sql, params))
            ids = [k for k in keys if k > params["after"]][: params["n"]]
            return [{**instances.row(), "instance_id": k, "heartbeat_at": "t"} for k in ids]

    copied: list[list[str]] = []

    async def copy_rows(_conn: Any, found: list[dict[str, Any]]) -> int:
        copied.append([r["instance_id"] for r in found])
        return len(found)

    monkeypatch.setattr(pg_instances, "copy_rows", copy_rows)

    async def run() -> list[Any]:
        step = instances.copy_step(_Keeper())
        cursors: list[Any] = []
        after = None
        while True:
            page: mode_steps.Page = await step.page(after)
            if page.insert is not None:
                await page.insert(object())
            cursors.append(page.last)
            if page.last is None:
                return cursors
            after = page.last

    assert asyncio.run(run()) == ["b", None]
    assert copied == [["a", "b"], ["c"]]
    assert [p["after"] for _, p in reads] == ["", "b"]
    for sql, _ in reads:
        assert "FINAL" not in sql and "ORDER BY instance_id" in sql
        assert sql.startswith(f"SELECT {', '.join(pg_instances.COLUMNS)} FROM {instances.TABLE} ")


def test_a_clickhouse_only_beat_sends_no_cell_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    touched: list[str] = []

    def postgres(name: str) -> Any:
        # Records the call itself, so a transaction never entered counts too.
        def call(*_a: Any, **_k: Any) -> Any:
            touched.append(name)
            raise AssertionError(f"pg.{name} called under ClickHouse-only")

        return call

    for name in ("transaction", "execute", "fetch", "fetchrow", "fetchval", "heartbeat_place"):
        monkeypatch.setattr(pg, name, postgres(name))
    ch = _Ch()
    _beat(ch, _LEADING)
    assert touched == [] and list(ch.rows) == [instances.instance_id()]
    assert not any("cell_heartbeats" in sql for sql in ch.executed)


@pytest.mark.parametrize("why", ["draining", "drifted"])
def test_a_draining_or_drifted_process_takes_no_rate_limit_share(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """It answers no traffic, so the live replicas' shares leave it out."""
    if why == "draining":
        monkeypatch.setattr("server.core.readiness.draining", lambda: True)
    else:
        monkeypatch.setattr(dc, "drifted", lambda: True)
    assert instances.row(stopped=False)["serving"] == 0


def test_a_stopped_process_stops_counting() -> None:
    ch = _Ch()
    asyncio.run(instances.tick(ch, term=None))
    assert asyncio.run(instances.read_live(ch))
    asyncio.run(instances.stop(ch))
    assert asyncio.run(instances.read_live(ch)) == []


def test_a_fleet_that_cannot_be_read_is_read_again_after_one_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gate asked on every request adds no failing read a request while the heartbeats
    cannot be read, or name no live replica."""
    reads: list[str] = []
    answers: list[Any] = [RuntimeError("store down"), [], [{"schema_version": 5}]]

    async def read_live(ch: Any) -> list[dict[str, Any]]:
        reads.append("read")
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    now = [100.0]
    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(instances.time, "monotonic", lambda: now[0])
    beat = float(settings.instance_heartbeat_seconds)
    for _ in range(2):  # a failed read, then one that names no live replica
        assert [asyncio.run(instances.live_replicas_at(None, 5)) for _ in range(3)] == [None] * 3
        assert len(reads) == 1
        reads.clear()
        now[0] += beat
    assert asyncio.run(instances.live_replicas_at(None, 5)) is True


def test_the_rows_below_a_migration_are_those_every_row_at_it_waits_for() -> None:
    rows = [
        {"host": "h1", "schema_version": 5},
        {"host": "h2", "schema_version": 4},
        {"host": "h3", "schema_version": None},
    ]
    assert [r["host"] for r in instances.rows_below(rows, 5)] == ["h2", "h3"]
    assert not instances.every_row_at(rows, 5)
    assert instances.rows_below(rows[:1], 5) == [] and instances.every_row_at(rows[:1], 5)


def test_the_replica_count_is_the_live_hosts() -> None:
    """Three hosts live: each one's cap is a third, though the setting says 1."""
    others = [
        {"instance_id": f"i{n}", "host": f"h{n}", "config_fp": "", "serving": 1} for n in (1, 2)
    ]
    asyncio.run(instances.tick(_Ch(others), term=None))
    assert instances.live_hosts() == 3
    assert ratelimit.replica_count() == 3
    assert ratelimit.effective_divisor(shared=True) == 3


def test_two_workers_of_one_host_are_one_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "web_workers", 2)
    twin = [{"instance_id": "w2", "host": instances._host(), "config_fp": "", "serving": 1}]
    asyncio.run(instances.tick(_Ch(twin), term=None))
    assert ratelimit.replica_count() == 1
    assert ratelimit.effective_replicas() == 2


def test_a_workers_host_that_serves_no_traffic_is_not_a_replica() -> None:
    """One web host and one workers-only host: the web host keeps its whole cap."""
    workers = [{"instance_id": "w", "host": "workers-host", "config_fp": "", "serving": 0}]
    asyncio.run(instances.tick(_Ch(workers), term=None))
    assert instances.live_hosts() == 1
    assert ratelimit.effective_divisor(shared=True) == 1
    assert ratelimit.effective_divisor(shared=False) == 1


def test_a_process_that_serves_no_traffic_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "serves_traffic", False)
    ch = _Ch()
    asyncio.run(instances.tick(ch, term=None))
    assert ch.rows[instances.instance_id()]["serving"] == 0
    assert instances.live_hosts() is None  # nothing serving was read: the setting counts


def test_each_beat_names_the_lease_the_process_contends_for_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contends = ["workers_supervisor"]
    monkeypatch.setattr(instances, "_workers_lease", lambda: contends[0])
    ch = _Ch()
    asyncio.run(instances.tick(ch, term=None))
    assert ch.rows[instances.instance_id()]["workers_lease"] == "workers_supervisor"
    contends[0] = ""  # it gave the lease up, or began draining
    asyncio.run(instances.tick(ch, term=None))
    assert ch.rows[instances.instance_id()]["workers_lease"] == ""


def test_the_setting_is_the_floor_and_the_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "replica_count", 4)
    assert ratelimit.replica_count() == 4  # never read
    asyncio.run(instances.tick(_Ch(), term=None))
    assert ratelimit.replica_count() == 4  # one live host, floored
    read_at, rows = instances._live or (0.0, [])
    instances._live = (read_at - instances.live_window_s() - 1, rows * 9)
    assert instances.live_hosts() is None  # stale: the setting again
    assert ratelimit.replica_count() == 4


def test_outside_the_deployment_the_setting_alone_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "deployment", False)
    others = [{"instance_id": "x", "host": "elsewhere", "config_fp": "", "serving": 1}]
    asyncio.run(instances.tick(_Ch(others), term=None))
    assert ratelimit.replica_count() == 1


def test_live_buckets_follow_a_replica_joining(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ratelimit_shared", "off")
    lim = Limiter()
    lim.set_namespace_limit("ns", "memory", Limit(capacity=100, rate=10))
    assert lim.check("ns", "memory.set").limit == 100
    bucket = lim._ns_buckets[("", "ns", "memory")]
    assert bucket.rate == 10
    monkeypatch.setattr(instances, "live_hosts", lambda: 2)
    res = lim.check("ns", "memory.set")
    assert bucket.rate == 5  # the rate is shared, the capacity is each replica's
    assert res.limit == 100


@pytest.mark.parametrize("shared", ["off", "on"])
def test_a_one_request_limit_stays_usable_when_a_replica_joins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, shared: str
) -> None:
    """A 1/1 limit keeps its one-request burst when a replica joins, refilled at
    half the rate."""
    now = [1000.0]
    monkeypatch.setattr(settings, "ratelimit_shared", shared)
    monkeypatch.setattr(settings, "ratelimit_shared_path", str(tmp_path / "rl"))
    monkeypatch.setattr(settings, "web_workers", 1)
    lim = Limiter(clock=lambda: now[0])
    lim.set_namespace_limit("ns", ratelimit.op_class_for("memory.set"), Limit(capacity=1, rate=1))
    assert lim.check("ns", "memory.set").allowed
    monkeypatch.setattr(instances, "live_hosts", lambda: 2)
    admitted = 0
    for _ in range(600):  # ten minutes, one request a second
        now[0] += 1.0
        admitted += lim.check("ns", "memory.set").allowed
    assert admitted >= 290  # half the rate, one per two seconds


def test_a_beat_flags_drift_and_the_leader_replaces_only_a_snapshot_it_agrees_with() -> None:
    ch = _Ch()
    stored = dc.snapshot(settings.model_copy(update={"embedding_dim": 7}))
    ch.config = stored
    asyncio.run(instances.tick(ch, term=None))
    assert any("LOOM_EMBEDDING_DIM" in p for p in dc.drift())
    # A drifted leader keeps the deployment's snapshot: `loom deployment publish` replaces it.
    asyncio.run(instances.tick(ch, term=_LEADING))
    assert ch.config == stored and dc.drift()
    # The leader sweeps old instance keys. The cell rows are Postgres rows, and nothing
    # writes ClickHouse's loom.cell_heartbeats, so no sweep of it runs in either mode.
    assert any("loom.instances DELETE" in sql for sql in ch.executed)
    assert not any("cell_heartbeats" in sql for sql in ch.executed)
    # No other live instance runs the stored one: the leader adopts its own.
    ch.config = {**dc.snapshot(settings), "note": "another build's snapshot"}
    asyncio.run(instances.tick(ch, term=_LEADING))
    assert ch.config == dc.snapshot(settings) and dc.drift() == []


def test_a_failed_beat_never_raises() -> None:
    class _Down(_Ch):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise ConnectionError("down")

    asyncio.run(instances.tick(_Down(), term=_LEADING))
    asyncio.run(instances.stop(_Down()))


def test_a_forked_worker_gets_its_own_id(monkeypatch: pytest.MonkeyPatch) -> None:
    first = instances.instance_id()
    monkeypatch.setattr(instances.os, "getpid", lambda: -1)
    assert instances.instance_id() != first


def test_the_boot_beat_and_the_stop_carry_the_heartbeat_tag() -> None:
    """They run in the lifespan's context: tagged for the call only."""
    from server.core.ch import current_query_tag

    tags: list[str] = []

    class _Tagged(_Ch):
        async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
            tags.append(current_query_tag())
            await super().insert(table, rows, **kw)

    async def _boot_and_stop() -> str:
        ch = _Tagged()
        task = await instances.start(ch, lambda: None, label="t")
        task.cancel()
        await instances.stop(ch)
        return current_query_tag()

    assert asyncio.run(_boot_and_stop()) == ""
    assert tags and set(tags) == {instances.QUERY_TAG}


def test_a_failing_beat_read_is_logged_once_and_the_beat_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    checked: list[bool] = []

    async def fails(_ch: Any) -> None:
        raise TimeoutError()

    async def quiet(*_: Any, **__: Any) -> Any:
        return []

    async def check(_ch: Any) -> None:
        checked.append(True)

    monkeypatch.setattr(instances, "_on_beat", fails)
    monkeypatch.setattr(instances, "beat", quiet)
    monkeypatch.setattr(instances, "read_live", quiet)
    monkeypatch.setattr(dc, "check", check)
    with caplog.at_level("WARNING"):
        asyncio.run(instances.tick(object(), term=None))
    assert checked == [True]
    (failed,) = [r.getMessage() for r in caplog.records if "beat read failed" in r.getMessage()]
    assert "TimeoutError" in failed


def test_a_beat_that_missed_clickhouse_runs_no_beat_read(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[bool] = []

    async def read(_ch: Any) -> None:
        reads.append(True)

    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("Code: 210. Connection refused")

    async def quiet(*_: Any, **__: Any) -> Any:
        return None

    monkeypatch.setattr(instances, "_on_beat", read)
    monkeypatch.setattr(instances, "beat", down)
    monkeypatch.setattr(dc, "check", quiet)
    asyncio.run(instances.tick(object(), term=None))
    assert reads == []


def test_the_lifespan_reads_the_workers_lease_on_each_beat() -> None:
    # The other lifespan wiring tests read the source too: running the lifespan needs a server.
    import inspect

    from server import main

    assert "on_beat=boot.refresh_instance_state" in inspect.getsource(main.lifespan)


def test_tick_and_stop_keep_beating_when_the_request_pool_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Heartbeat writes and live reads use their own reserved slot beside the pool, so a
    saturated request pool cannot starve liveness or move the `loom.ch.pool.*` gauges."""
    import server.core.ch as ch_mod
    from server.core.errors import OverloadedError

    class _Result:
        column_names = ("instance_id", "schema_version", "serving", "host")
        result_rows = [("another-process", 121, 1, "replica-b")]

    class _Driver:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def query(self, sql: str, **_: Any) -> Any:
            self.sent.append(" ".join(sql.split())[:28])
            return _Result()

        async def insert(self, table: str, data: Any, **_: Any) -> None:
            self.sent.append(f"INSERT {table}")

    monkeypatch.setattr(settings, "deployment", False)
    monkeypatch.setattr(settings, "ch_pool_maxsize", 2)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 20)
    monkeypatch.setattr(settings, "instance_heartbeat_seconds", 0.05)

    async def _run() -> None:
        client = ch_mod.CHClient()
        driver = _Driver()
        client._client = driver  # type: ignore[assignment]
        await instances.tick(client, term=None)
        assert len(instances.live_rows()) == 1

        # Hold every request pool slot.
        for _ in range(settings.ch_pool_maxsize):
            assert await client._acquire_slot("request read", "-")
        try:
            reading_before = ch_mod.pool_reading()
            # A regular request statement still hits 503 OVERLOADED when the pool is full.
            with pytest.raises(OverloadedError):
                await client.query_all("SELECT 1")
            reading_after_request = ch_mod.pool_reading()
            assert (
                reading_after_request["overloaded_total"] == reading_before["overloaded_total"] + 1
            )

            # Heartbeat ticks still write and read live rows past the 3-beat window without
            # disturbing pool gauges.
            for _ in range(3):
                driver.sent.clear()
                await asyncio.sleep(settings.instance_heartbeat_seconds + 0.02)
                await instances.tick(client, term=None)
                assert len(instances.live_rows()) == 1
                assert f"INSERT {instances.TABLE}" in driver.sent
                assert ch_mod.pool_reading() == reading_after_request

            # Shutdown stop beat also succeeds while the request pool is full.
            driver.sent.clear()
            await instances.stop(client)
            assert f"INSERT {instances.TABLE}" in driver.sent
            assert ch_mod.pool_reading() == reading_after_request
        finally:
            for _ in range(settings.ch_pool_maxsize):
                client._release_slot("-")

    asyncio.run(_run())


def test_configuration_read_overlap_does_not_starve_heartbeat_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment configuration read held open while the request pool is idle uses the
    request pool, never the single heartbeat permit, so overlapping liveness writes land."""
    import server.core.ch as ch_mod

    class _Result:
        def __init__(self, cols: tuple[str, ...], rows: list[tuple[Any, ...]]) -> None:
            self.column_names = cols
            self.result_rows = rows

    config_entered = asyncio.Event()
    release_config = asyncio.Event()

    class _Driver:
        def __init__(self) -> None:
            self.inserts: list[str] = []

        async def query(self, sql: str, **_: Any) -> Any:
            if "loom.deployment_config" in sql:
                config_entered.set()
                await release_config.wait()
                return _Result(("value", "published_by", "published_at"), [])
            return _Result(
                ("instance_id", "schema_version", "serving", "host"),
                [("another-process", 121, 1, "replica-b")],
            )

        async def insert(self, table: str, data: Any, **_: Any) -> None:
            self.inserts.append(table)

    monkeypatch.setattr(settings, "deployment", True)
    monkeypatch.setattr(settings, "ch_pool_maxsize", 4)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 30)

    async def _run() -> None:
        client = ch_mod.CHClient()
        driver = _Driver()
        client._client = driver  # type: ignore[assignment]

        # Hold a deployment configuration read open across a tick and a stop write.
        config_task = asyncio.create_task(instances.publish_config(client))
        await asyncio.wait_for(config_entered.wait(), timeout=2.0)
        try:
            # Disable deployment check inside tick so tick itself does not also block on
            # the held deployment_config read while we assert the heartbeat write lands.
            monkeypatch.setattr(settings, "deployment", False)
            await instances.tick(client, term=None)
            assert instances.TABLE in driver.inserts
            assert len(instances.live_rows()) == 1

            driver.inserts.clear()
            await instances.stop(client)
            assert instances.TABLE in driver.inserts
        finally:
            release_config.set()
            await config_task

    asyncio.run(_run())


def test_stale_publish_config_read_does_not_clobber_newer_live_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older concurrent `read_live` (e.g. from `publish_config`) finishing after a newer
    heartbeat `read_live` must not replace `_live` with its stale snapshot."""
    stale_started = asyncio.Event()
    release_stale = asyncio.Event()
    calls = 0

    class _RacingCh(_Ch):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                stale_started.set()
                await release_stale.wait()
                return []  # stale empty snapshot
            return [{"instance_id": "fresh", "host": "replica-b", "serving": 1}]

    monkeypatch.setattr(settings, "deployment", False)

    async def _run() -> None:
        ch = _RacingCh()
        publish_task = asyncio.create_task(instances.publish_config(ch))
        await asyncio.wait_for(stale_started.wait(), timeout=2.0)
        try:
            await instances.tick(ch, term=None)
            assert [r["instance_id"] for r in instances.live_rows()] == ["fresh"]
        finally:
            release_stale.set()
            await publish_task
        # Stale empty result from publish_config must not overwrite the newer tick's snapshot.
        assert [r["instance_id"] for r in instances.live_rows()] == ["fresh"]

    asyncio.run(_run())


def test_the_build_started_when_its_first_live_process_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first start of this build among the live rows, read from ClickHouse's UTC string
    or Postgres's datetime; another build's rows are not this build's change. With no row
    of this build, no live read (the workers child, a process before its first beat) or a
    read older than the live window there is no start: the process's own is no change."""
    monkeypatch.setattr(settings, "build_commit", "abc123")
    now = datetime.now(UTC)
    first = (now - timedelta(hours=2)).replace(microsecond=250000)
    rows = [
        {"build_commit": "abc123", "started_at": first.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]},
        {"build_commit": "abc123", "started_at": now - timedelta(hours=1)},
        {"build_commit": "old999", "started_at": now - timedelta(days=30)},
        {"build_commit": "abc123", "started_at": None},
    ]
    monkeypatch.setattr(instances, "_live", (time.monotonic(), rows))
    assert instances.build_started_s() == first.timestamp()
    monkeypatch.setattr(instances, "_live", (time.monotonic(), rows[2:]))
    assert instances.build_started_s() is None
    monkeypatch.setattr(instances, "_live", None)
    assert instances.build_started_s() is None
    stale = time.monotonic() - instances.live_window_s() - 1
    monkeypatch.setattr(instances, "_live", (stale, rows))
    assert instances.build_started_s() is None


class _Beats:
    """`loom.instances` on clickhouse-local, its columns in a MergeTree, holding `rows`
    (`VALUES` of its id, schema version, last beat and stopped flag)."""

    def __init__(self, rows: str = "") -> None:
        table = ddl("instances").replace(
            "ENGINE = KeeperMap('/loom/instances')\nPRIMARY KEY instance_id",
            "ENGINE = MergeTree ORDER BY instance_id",
        )
        self.setup = [table]
        if rows:
            columns = "(instance_id, schema_version, heartbeat_at, stopped)"
            self.setup.append(f"INSERT INTO loom.instances {columns} VALUES {rows}")

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        [row] = run(self.setup, sql, params)
        return row


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_one_read_of_the_processes_answers_every_migration_up_to_the_later_one() -> None:
    """The read keeps the processes below the later migration: the newest beat below
    each of the two, stopped processes included, and the lowest schema version of a live
    one, which answers whether one below any migration up to the later one is live. With
    no such process both beats are as old as the epoch and none is live."""
    empty = await instances.read_below_both(_Beats(), 155, 457)
    assert empty.lowest_live is None and empty.age_ms == empty.later_age_ms > 10**12
    assert not empty.live(457)

    beats = _Beats(
        "('old', 100, now64(3) - INTERVAL 1 HOUR, 1), ('n1', 450, now64(3), 0), "
        "('gone', 444, now64(3) - INTERVAL 1 MINUTE, 1), ('n', 457, now64(3), 0)"
    )
    below = await instances.read_below_both(beats, 155, 457)

    assert 3_600_000 <= below.age_ms < 3_700_000 and below.later_age_ms < 60_000
    assert below.lowest_live == 450
    assert [below.live(m) for m in (155, 444, 450, 451, 457)] == [False] * 3 + [True] * 2
    age_ms, live = await instances.read_below(beats, 445)
    assert 60_000 <= age_ms < 3_600_000 and not live


def test_two_migrations_named_out_of_order_are_refused_before_any_read() -> None:
    """The read of the processes below two migrations keeps only those below the later
    one: a caller that names the later one first is refused, with nothing read."""
    ch = _Ch()
    with pytest.raises(ValueError, match="comes before"):
        asyncio.run(instances.read_below_both(ch, 444, 155))
    assert ch.read == []
