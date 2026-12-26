"""Loom Lite: the chDB backend (`server.core.chdb`) and the settings it refuses
(`loom lite`'s supervisor: test_lite_launcher.py)."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import tempfile
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import clickhouse_connect
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, ProgrammingError
from clickhouse_connect.driver.external import ExternalData
from pydantic import ValidationError

from server.core import bm25, ch, chdb
from server.core.ch_errors import is_throw_if_refusal
from server.observability.problems import COMPILER_TIER_SWITCHES
from server.settings import Settings
from tests.unit.test_word_split import TEXTS


@pytest.mark.parametrize(
    ("overrides", "refusal"),
    [
        (
            {"storage_authority": "postgres", "pg_dsn": "postgresql:///loom"},
            "LOOM_STORAGE_AUTHORITY=postgres",
        ),
        ({"cell": "c1"}, "LOOM_CELL"),
        ({"replica_count": 2}, "LOOM_REPLICA_COUNT"),
        # chDB has no second compute for insights.query.
        ({"ch_analyst_host": "analyst.example.com"}, "LOOM_CH_ANALYST_HOST"),
        ({"web_workers": 2}, "set LOOM_WEB_WORKERS=1"),
        # auto workers in the deployment run in a child process by default (Lite's
        # default, on, runs them in the server's)
        ({"deployment": True, "background_workers": "auto"}, "set LOOM_WORKERS_PROCESS=inline"),
        # chDB runs every statement as its one user.
        ({"ch_reader_user": "loom_reader"}, "LOOM_CH_READER_USER"),
    ],
)
def test_chdb_refuses_a_team_or_a_second_process(overrides: dict[str, Any], refusal: str) -> None:
    Settings(_env_file=None, **overrides)  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match=refusal):
        Settings(_env_file=None, storage="chdb", **overrides)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("overrides", "identity"),
    [
        ({}, "single-user"),
        # Sign-in turned on: people sign up in the dashboard, with no gateway in front.
        ({"auth_required": True}, "trust-network"),
        ({"auth_required": True, "self_signup": "off"}, "gateway"),  # the setting wins
        ({"deployment": True, "workers_process": "inline"}, "single-user"),
    ],
)
def test_chdb_takes_one_user_with_or_without_sign_in(
    overrides: dict[str, Any], identity: str
) -> None:
    s = Settings(_env_file=None, storage="chdb", **overrides)  # type: ignore[call-arg]
    assert s.effective_identity_provider() == identity


def test_lite_keeps_the_copy_rule_schedule_at_its_interval() -> None:
    """A pass with due rules left comes back after the worker's 900 seconds under chDB,
    where requests and workers share one process; the variable still wins."""

    def behind(**over: Any) -> int:
        return Settings(_env_file=None, **over).copy_rule_runs_behind_interval_seconds  # type: ignore[call-arg]

    assert behind() == 60
    assert behind(storage="chdb") == 900
    assert behind(storage="chdb", copy_rule_runs_behind_interval_seconds=120) == 120
    # Above the worker's interval a behind mark would lengthen the wait.
    with pytest.raises(ValidationError):
        behind(copy_rule_runs_behind_interval_seconds=901)


def test_lite_runs_no_compiler_tier() -> None:
    s = Settings(_env_file=None, storage="chdb")  # type: ignore[call-arg]
    assert not any(getattr(s, switch) for switch in COMPILER_TIER_SWITCHES)
    assert s.code_ingest_enabled and s.code_crossref_enabled  # no indexer binary needed


@pytest.mark.parametrize("overrides", [{}, {"storage_authority": "postgres"}])
def test_a_server_keeps_every_compiler_tier_default(overrides: dict[str, Any]) -> None:
    s = Settings(_env_file=None, **overrides)  # type: ignore[call-arg]
    assert all(getattr(s, switch) for switch in COMPILER_TIER_SWITCHES)


def test_a_lite_user_turns_one_compiler_tier_back_on(monkeypatch: pytest.MonkeyPatch) -> None:
    def on(**over: Any) -> list[str]:
        s = Settings(_env_file=None, storage="chdb", **over)  # type: ignore[call-arg]
        return [switch for switch in COMPILER_TIER_SWITCHES if getattr(s, switch)]

    monkeypatch.setenv("LOOM_CODE_SCIP_PY_DELTA_ENABLED", "true")
    assert on() == ["code_scip_py_delta_enabled"]
    monkeypatch.delenv("LOOM_CODE_SCIP_PY_DELTA_ENABLED")
    assert on(code_scip_delta_enabled=True) == ["code_scip_delta_enabled"]


def test_prepare_persists_the_system_database_once(tmp_path: Path) -> None:
    options = chdb.prepare(tmp_path)
    system_sql = tmp_path / "metadata" / "system.sql"
    first = system_sql.read_text()
    assert first.startswith("ATTACH DATABASE _ UUID '") and "ENGINE = Atomic" in first
    assert options == {"embedded_keeper": 1, "config-file": str(tmp_path / "loom-lite.xml")}
    assert "<query_log>" in Path(options["config-file"]).read_text()
    chdb.prepare(tmp_path)
    assert system_sql.read_text() == first


def test_lite_sets_the_merge_and_schedule_pools_to_16(tmp_path: Path) -> None:
    config = ElementTree.parse(chdb.prepare(tmp_path)["config-file"]).getroot()
    assert config.findtext("background_pool_size") == "16"
    assert config.findtext("background_schedule_pool_size") == "16"


class _Engine:
    """Answers the capability probes as an engine with `server_uuid` would."""

    def __init__(self, server_uuid: str) -> None:
        self.server_uuid = server_uuid

    def query(self, sql: str) -> Any:
        rows = {"serverUUID()": [(self.server_uuid,)], "zookeeper_connection": [(1,)]}
        found = next((r for key, r in rows.items() if key in sql), [("running", "ä")])
        return type("Result", (), {"result_rows": found})()


def test_capabilities_refuse_an_engine_without_a_server_uuid() -> None:
    chdb.require_capabilities(_Engine("6f1d1b8e-3f7a-4c2b-9d4e-0a1b2c3d4e5f"))
    with pytest.raises(chdb.ChdbUnavailable, match="reports no server UUID"):
        chdb.require_capabilities(_Engine("00000000-0000-0000-0000-000000000000"))


class _Refusing:
    """An engine whose first probe fails with text that quotes a statement."""

    def query(self, sql: str) -> Any:
        raise RuntimeError("Code: 46. Unknown function stem: SELECT secret FROM other.rows")


def _installed(monkeypatch: pytest.MonkeyPatch, release: str | None) -> None:
    """chdb-core `release` installed, or (None) no chdb-core distribution at all."""
    import importlib.metadata

    def version(name: str) -> str:
        assert name == "chdb-core"
        if release is None:
            raise importlib.metadata.PackageNotFoundError(name)
        return release

    monkeypatch.setattr(importlib.metadata, "version", version)


def test_a_refused_capability_probe_names_the_fix_and_keeps_no_engine_text(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed(monkeypatch, "26.13.0")
    with caplog.at_level("ERROR"), pytest.raises(chdb.ChdbUnavailable) as refused:
        chdb.require_capabilities(_Refusing())
    assert "lacks stem() or lowerUTF8() (RuntimeError;" in refused.value.reason
    # A release above the floor can lack it too: the refusal names the one installed.
    assert "chdb-core 26.13.0 is installed, and that release breaks Loom" in refused.value.reason
    assert "'chdb-core==<release>'" in refused.value.reason
    assert "secret" not in refused.value.reason and str(refused.value) == refused.value.reason
    assert "SELECT secret FROM other.rows" in caplog.text


@pytest.mark.parametrize(
    ("release", "fix"),
    [
        ("26.11.2", "chdb-core 26.11.2 is installed: pip install 'chdb-core>={floor}'"),
        ("{floor}rc1", "chdb-core {floor}rc1 is installed: pip install 'chdb-core>={floor}'"),
        ("{floor}.dev0", "chdb-core {floor}.dev0 is installed: pip install 'chdb-core>={floor}'"),
        (None, "the chdb module here is not chdb-core's: pip install 'chdb-core>={floor}'"),
        ("{floor}", "chdb-core {floor} is installed, and that release breaks Loom: install"),
        ("{floor}.post1", "chdb-core {floor}.post1 is installed, and that release breaks Loom"),
        # A pre-release of a release above the floor is above it.
        ("{next}rc1", "chdb-core {next}rc1 is installed, and that release breaks Loom: install"),
        ("27.1.0", "chdb-core 27.1.0 is installed, and that release breaks Loom: install"),
    ],
)
def test_the_engine_fix_says_only_what_the_installed_release_needs(
    monkeypatch: pytest.MonkeyPatch, release: str | None, fix: str
) -> None:
    floor = chdb.MIN_CHDB_CORE
    *line, patch = floor.split(".")
    names = {"floor": floor, "next": ".".join([*line, str(int(patch) + 1)])}
    _installed(monkeypatch, release and release.format(**names))
    said = chdb._engine_fix()
    assert said.startswith(fix.format(**names))
    # Each case says its own fix alone.
    assert ("chdb-core==<release>" in said) == ("breaks Loom" in fix)
    assert ("pip install" in said) != ("breaks Loom" in fix)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("Code: 76. DB::Exception: Cannot lock file /x/status", "(such as Loom Lite) has"),
        ("Unknown option 'embedded_keeper'", "has no embedded Keeper"),
        ("Bad option: Unknown option", "has no embedded Keeper"),
    ],
)
def test_a_failed_start_the_engine_explains_is_refused_in_looms_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, said: str
) -> None:
    _installed(monkeypatch, "26.11.2")
    refusal = chdb._start_refusal(RuntimeError(text), tmp_path)
    assert refusal is not None and said in refusal.reason
    assert text not in refusal.reason


def test_a_failed_start_of_another_kind_is_left_to_its_own_error(tmp_path: Path) -> None:
    assert chdb._start_refusal(RuntimeError("Code: 241. Memory limit exceeded"), tmp_path) is None


def test_an_engine_error_with_keeper_in_the_url_keeps_its_own_cause(tmp_path: Path) -> None:
    failure = ProgrammingError(
        f"Unable to open the chdb engine at '{tmp_path}?embedded_keeper=1': "
        "Code: 241. Memory limit exceeded"
    )
    assert chdb._start_refusal(failure, tmp_path) is None


def test_a_failed_start_keeps_its_own_error_unless_the_engine_names_a_known_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = "Code: 241. Memory limit exceeded"

    def refuse(**_: Any) -> Any:
        raise RuntimeError(said)

    monkeypatch.setitem(sys.modules, "chdb", types.ModuleType("chdb"))
    monkeypatch.setattr(chdb.settings, "chdb_path", str(tmp_path))
    monkeypatch.setattr(clickhouse_connect, "get_client", refuse)
    with pytest.raises(RuntimeError, match="Code: 241") as other:
        chdb.sync_client()
    assert other.traceback[-1].name == "refuse"
    said = "Code: 76. DB::Exception: Cannot lock file"
    with pytest.raises(chdb.ChdbUnavailable, match=r"\(such as Loom Lite\) has") as locked:
        chdb.sync_client()
    assert locked.value.__suppress_context__


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("query", {}),
        ("query", {"external_data": ExternalData(data=b"1", file_name="x", structure="k UInt8")}),
        ("raw_query", {}),
        ("command", {}),
        ("command", {"external_data": ExternalData(data=b"1", file_name="x", structure="k UInt8")}),
        ("raw_stream", {}),
    ],
)
async def test_a_statement_sent_as_another_user_is_refused_before_the_engine(
    method: str, kwargs: dict[str, Any]
) -> None:
    # chDB ignores a login: the statement would run with the engine's one user's rights.
    client = chdb.AsyncChdbClient(size=1)
    client._client = lambda: pytest.fail("the engine was reached")  # type: ignore[method-assign]
    login = {"transport_settings": {"Authorization": "Basic YW5hbHlzdDpw"}}
    with pytest.raises(chdb.ChdbUnavailable, match="one ClickHouse user"):
        await getattr(client, method)("SELECT 1", **kwargs, **login)


async def test_a_guarded_insert_carries_its_callers_query_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # So a cancelled caller's insert is killed, and the carry finds it while it runs.
    client = chdb.AsyncChdbClient(size=1)
    seen: dict[str, Any] = {}

    async def run(fn: Any, executor: Any = None, statement: Any = None) -> None:
        seen.update(statement=statement, settings=fn.args[-1])

    monkeypatch.setattr(client, "_run", run)
    await client.fenced_insert(
        "loom.t",
        [[1]],
        column_names=["k"],
        column_type_names=["UInt8"],
        condition="1",
        settings={"query_id": "loom-carry/p1/q1"},
    )
    assert seen["statement"].query_id == "loom-carry/p1/q1"
    assert seen["settings"][chdb.QUERY_ID] == "loom-carry/p1/q1"


async def test_a_query_reads_its_external_data_as_temporary_tables() -> None:
    # chDB takes no external data: each file is a temporary table of the connection while
    # the statement runs, dropped after it, and the connection goes back to the pool.
    class Conn:
        def __init__(self) -> None:
            self.sent: list[tuple[str, bytes | None]] = []

        def command(self, sql: str, data: bytes | None = None, **_: Any) -> str:
            self.sent.append((sql, data))
            return ""

        def query(self, sql: str, **_: Any) -> str:
            self.sent.append((sql, None))
            return "rows"

    client = chdb.AsyncChdbClient(size=1)
    conn = Conn()
    client._client = lambda: conn  # type: ignore[method-assign]
    tables = ExternalData(
        file_name="listed", data=b'{"u": "a"}', fmt="JSONEachRow", structure=["u String"]
    )
    tables.add_file(file_name="wanted", data=b'{"s": "b"}', fmt="JSONEachRow", structure="s String")
    got = await client.query("SELECT 1 FROM listed, wanted", external_data=tables)
    assert got == "rows"
    assert conn.sent == [
        ("CREATE TEMPORARY TABLE `listed` (u String)", None),
        ("INSERT INTO `listed` FORMAT JSONEachRow", b'{"u": "a"}'),
        ("CREATE TEMPORARY TABLE `wanted` (s String)", None),
        ("INSERT INTO `wanted` FORMAT JSONEachRow", b'{"s": "b"}'),
        ("SELECT 1 FROM listed, wanted", None),
        ("DROP TEMPORARY TABLE IF EXISTS `listed`", None),
        ("DROP TEMPORARY TABLE IF EXISTS `wanted`", None),
    ]
    assert list(client._idle) == [conn]


class _Recording:
    """A chDB connection that records each statement's text and settings."""

    def __init__(
        self,
        on_insert: Any = None,
        on_create: Any = None,
        fail: dict[str, Exception] | None = None,
        on_close: Any = None,
    ) -> None:
        self.sent: list[tuple[str, dict[str, Any] | None]] = []
        self._on_insert = on_insert
        self._on_create = on_create
        # The first word of each statement that raises, and what it raises.
        self._fail = fail or {}
        # Run before the close, as a chDB connection's close waits for its running statement.
        self._on_close = on_close
        self.closed = False
        self.shut = threading.Event()

    def command(self, sql: str, settings: dict[str, Any] | None = None) -> str:
        self.sent.append((sql, settings))
        if sql.startswith("CREATE") and self._on_create:
            self._on_create()
        if (error := self._fail.get(sql.split(" ", 1)[0])) is not None:
            raise error
        return f"ran {sql}"

    def close(self) -> None:
        if self._on_close:
            self._on_close()
        self.closed = True
        self.shut.set()

    def insert(
        self, table: str, data: Any, settings: dict[str, Any] | None = None, **_: Any
    ) -> None:
        self.sent.append((f"insert {table}", settings))
        if self._on_insert:
            self._on_insert()


@pytest.mark.parametrize("cancelled_while_staging", [False, True])
def test_every_statement_of_a_guarded_insert_carries_its_id(cancelled_while_staging: bool) -> None:
    # A kill or the carry looks for the id in system.processes: staging the rows under no
    # id would hide the step that runs longest, and the INSERT could start after a cancel.
    client = chdb.AsyncChdbClient(size=1)
    settings, query_id = chdb._with_query_id({"query_id": "loom-carry/p1/q1"})
    statement = chdb._Statement(query_id)
    conn = _Recording(lambda: setattr(statement, "cancelled", cancelled_while_staging))
    client._client = lambda: conn  # type: ignore[method-assign]
    client._fenced_insert(statement, "loom.t", [[1]], ["k"], ["UInt8"], "1", settings)
    staged = [sql for sql, _ in conn.sent if "INSERT INTO loom.t" not in sql]
    assert staged[:2] == [
        "CREATE TEMPORARY TABLE _loom_fenced_rows (`k` UInt8)",
        "insert _loom_fenced_rows",
    ]
    assert any("INSERT INTO loom.t" in sql for sql, _ in conn.sent) is not cancelled_while_staging
    for sql, sent in conn.sent:
        if not sql.startswith("DROP"):
            assert sent is not None and sent[chdb.QUERY_ID] == "loom-carry/p1/q1", sql


def test_a_guarded_insert_cancelled_while_its_table_is_made_stages_nothing() -> None:
    # The kill matched the CREATE and stopped there: the staging insert must not run,
    # and the table is dropped so the connection goes back to the pool without it.
    client = chdb.AsyncChdbClient(size=1)
    settings, query_id = chdb._with_query_id({})
    statement = chdb._Statement(query_id)
    conn = _Recording(on_create=lambda: setattr(statement, "cancelled", True))
    client._client = lambda: conn  # type: ignore[method-assign]
    assert (
        client._fenced_insert(statement, "loom.t", [[1]], ["k"], ["UInt8"], "1", settings) is None
    )
    assert [sql.split(" (")[0] for sql, _ in conn.sent] == [
        "CREATE TEMPORARY TABLE _loom_fenced_rows",
        "DROP TEMPORARY TABLE IF EXISTS _loom_fenced_rows",
    ]


def test_a_guarded_insert_whose_create_fails_drops_the_table_and_reuses_the_connection() -> None:
    # A CREATE killed once it ran may have made the table: the DROP still runs, and the
    # caller sees the CREATE's own error.
    client = chdb.AsyncChdbClient(size=1)
    settings, query_id = chdb._with_query_id({})
    created = DatabaseError("CREATE failed")
    conn = _Recording(fail={"CREATE": created})
    client._client = lambda: conn  # type: ignore[method-assign]
    with pytest.raises(DatabaseError) as raised:
        client._fenced_insert(
            chdb._Statement(query_id), "loom.t", [[1]], ["k"], ["UInt8"], "1", settings
        )
    assert raised.value is created
    assert conn.sent[-1][0] == "DROP TEMPORARY TABLE IF EXISTS _loom_fenced_rows"
    assert list(client._idle) == [conn]
    assert not conn.closed


def test_a_connection_whose_drop_fails_is_closed_and_never_reused() -> None:
    # It may still hold the staged table, which the next caller's CREATE would meet.
    client = chdb.AsyncChdbClient(size=1)
    settings, query_id = chdb._with_query_id({})
    conn = _Recording(fail={"DROP": DatabaseError("DROP failed")})
    client._open.append(conn)
    client._client = lambda: conn  # type: ignore[method-assign]
    client._fenced_insert(
        chdb._Statement(query_id), "loom.t", [[1]], ["k"], ["UInt8"], "1", settings
    )
    assert conn.closed
    assert conn not in client._idle
    assert conn not in client._open


@pytest.mark.parametrize("drop_fails", [False, True])
def test_a_close_while_a_statement_runs_closes_its_connection_and_keeps_its_error(
    drop_fails: bool,
) -> None:
    # The close takes the connection while the statement runs on it: the caller sees the
    # statement's own failure, and the closed connection is never handed out again.
    client = chdb.AsyncChdbClient(size=1)
    settings, query_id = chdb._with_query_id({})
    inserted = DatabaseError("INSERT failed")
    fail = {"INSERT": inserted, **({"DROP": DatabaseError("DROP failed")} if drop_fails else {})}
    conn = _Recording(on_create=client._force_close, fail=fail)
    client._open.append(conn)
    client._client = lambda: conn  # type: ignore[method-assign]
    with pytest.raises(DatabaseError) as raised:
        client._fenced_insert(
            chdb._Statement(query_id), "loom.t", [[1]], ["k"], ["UInt8"], "1", settings
        )
    assert raised.value is inserted
    assert conn.shut.wait(10)
    assert conn not in client._idle
    assert conn not in client._open


async def test_a_statement_that_ends_after_a_close_returns_its_result() -> None:
    client = chdb.AsyncChdbClient(size=1)
    conn = _Recording(on_create=client._force_close)
    client._open.append(conn)
    client._client = lambda: conn  # type: ignore[method-assign]
    assert await client.command("CREATE TABLE t (k UInt8)") == "ran CREATE TABLE t (k UInt8)"
    assert conn.shut.wait(10)
    assert list(client._idle) == [] and client._open == []


def test_a_force_close_returns_while_a_connection_waits_for_its_statement() -> None:
    # A chDB connection's close waits for the statement running on it, and server.core.ch
    # force-closes a channel on the event loop: the loop must not wait with it.
    client = chdb.AsyncChdbClient(size=1)
    statement_ended = threading.Event()
    conn = _Recording(on_close=lambda: statement_ended.wait(10))
    client._open.append(conn)
    client._force_close()
    assert not conn.closed
    statement_ended.set()
    assert conn.shut.wait(10)


def test_no_connection_is_opened_after_a_close(monkeypatch: pytest.MonkeyPatch) -> None:
    # A statement queued before the close can start after it: it must not open a
    # connection that nothing would close.
    client = chdb.AsyncChdbClient(size=1)
    monkeypatch.setattr(chdb, "sync_client", lambda **_: pytest.fail("opened after the close"))
    client._force_close()
    with pytest.raises(ProgrammingError, match="closed"):
        client._client()


def test_a_connection_opened_while_the_client_closes_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = chdb.AsyncChdbClient(size=1)
    conn = _Recording()

    def sync_client(**_: Any) -> _Recording:
        client._force_close()
        return conn

    monkeypatch.setattr(chdb, "sync_client", sync_client)
    with pytest.raises(ProgrammingError, match="closed"):
        client._client()
    assert conn.shut.wait(10)
    assert client._open == [] and list(client._idle) == []


async def test_a_statement_after_a_close_fails_as_on_a_closed_client() -> None:
    client = chdb.AsyncChdbClient(size=1)
    await client.close()
    for _ in range(2):  # the refusal holds no slot of the one there is
        with pytest.raises(ProgrammingError, match="closed"):
            await client.command("SELECT 1")


async def test_a_statement_waiting_for_a_slot_when_the_client_closes_fails_as_closed() -> None:
    client = chdb.AsyncChdbClient(size=1)
    started, release = threading.Event(), threading.Event()
    conn = _Recording(on_create=lambda: (started.set(), release.wait(10)))
    client._open.append(conn)
    client._client = lambda: conn  # type: ignore[method-assign]
    running = asyncio.create_task(client.command("CREATE TABLE t (k UInt8)"))
    assert await asyncio.to_thread(started.wait, 10)
    waiting = asyncio.create_task(client.command("SELECT 1"))
    await asyncio.sleep(0)
    client._force_close()
    release.set()
    assert await running == "ran CREATE TABLE t (k UInt8)"
    with pytest.raises(ProgrammingError, match="closed"):
        await waiting
    assert not client._gate.locked()


async def test_a_close_closes_every_connection_and_raises_a_failed_one() -> None:
    client = chdb.AsyncChdbClient(size=1)
    failed = RuntimeError("close failed")

    def fail() -> None:
        raise failed

    first, second = _Recording(on_close=fail), _Recording()
    client._open.extend([first, second])
    with pytest.raises(RuntimeError) as raised:
        await client.close()
    assert raised.value is failed
    assert second.closed and not first.closed


def test_a_failed_close_after_a_force_close_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    client = chdb.AsyncChdbClient(size=1)

    def fail() -> None:
        raise RuntimeError("close failed")

    conn = _Recording(on_close=fail)
    client._open.append(conn)
    with caplog.at_level("WARNING", logger="server.core.chdb"):
        client._force_close()
        for thread in threading.enumerate():
            if thread.name == "chdb-close":
                thread.join(10)
    assert [r.getMessage() for r in caplog.records] == [
        "could not close a chDB connection: close failed"
    ]


async def test_a_cancelled_close_still_closes_every_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The connection's close waits, as for a running statement, while close() is cancelled:
    # the close still finishes, and its thread ends without an error.
    errors: list[Any] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    release = threading.Event()
    client = chdb.AsyncChdbClient(size=1)
    conn = _Recording(on_close=lambda: release.wait(10))
    client._open.append(conn)
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    client._force_close()  # as server.core.ch's disconnect does after a cut-short close
    release.set()
    assert conn.shut.wait(10)
    for thread in threading.enumerate():
        if thread.name == "chdb-close":
            thread.join(10)
    assert errors == []


def test_lite_runs_no_sql_access_and_hands_ask_ai_no_sql_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from server.assistant.app.agent import _named
    from server.assistant.app.tools import Tools
    from server.assistant.domain import context, instructions
    from server.core.errors import AnalysisUnavailableError
    from server.insights.api.models_analysis import InsightsQueryInput
    from server.insights.app import analysis

    monkeypatch.setattr(analysis.settings, "storage", "chdb")
    with pytest.raises(AnalysisUnavailableError, match="full server"):
        asyncio.run(
            analysis.handle_insights_query(
                InsightsQueryInput(org="o", namespace="n", sql="SELECT 1")
            )
        )
    tools = Tools("o", "n", "t", "r")
    assert "insights.query" not in {op.name for op in tools.operations.values()}
    # Nor told to call it: a model that did would fail the whole answer.
    assert "loom_insights_query" not in instructions.for_tools(_named(tools, context.ROSTER))
    monkeypatch.setattr(analysis.settings, "storage", "clickhouse")
    tools = Tools("o", "n", "t", "r")
    assert "insights.query" in {op.name for op in tools.operations.values()}
    assert "loom_insights_query" in instructions.for_tools(_named(tools, context.ROSTER))


_REAL_ENGINE = pytest.mark.skipif(
    importlib.util.find_spec("chdb") is None, reason="chdb-core is not installed"
)
# A crash's insert file, left in the directory's temporary files before the engine opens.
_LEFT_BEHIND = "tmpcrash.native"


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """The data directory of every test here that opens the engine: chDB runs one engine
    per process, so they share it. The temporary directory it sets is restored."""
    path = tmp_path_factory.mktemp("lite")
    (path / "tmp").mkdir(mode=0o755)
    (path / "tmp" / _LEFT_BEHIND).write_bytes(b"a memory's text")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(chdb.settings, "storage", "chdb")
        patch.setattr(chdb.settings, "chdb_path", str(path))
        patch.setattr(chdb, "_temp_dir", None)
        patch.setattr(tempfile, "tempdir", tempfile.tempdir)
        yield path


async def _running(client: chdb.AsyncChdbClient, marker: str) -> list[tuple[Any, ...]]:
    """`Settings['loom_query_id']` of each other running statement whose text has `marker`."""
    result = await client.query(
        "SELECT Settings['loom_query_id'] FROM system.processes "
        "WHERE initial_query_id != currentQueryID() AND position(query, {m:String}) > 0",
        parameters={"m": marker},
    )
    return list(result.result_rows)


@_REAL_ENGINE
def test_the_engine_runs_the_pools_its_config_sets(engine: Path) -> None:
    rows = (
        chdb.sync_client()
        .query(
            "SELECT name, value FROM system.server_settings "
            "WHERE name IN ('background_pool_size', 'background_schedule_pool_size')"
        )
        .result_rows
    )
    assert dict(rows) == {"background_pool_size": "16", "background_schedule_pool_size": "16"}


@_REAL_ENGINE
def test_the_engine_splits_unspaced_text_as_the_query_side_does(engine: Path) -> None:
    """Fails when the engine's `icu` tokenizer, which the term views and
    `chunks.unspaced_words` run on Lite, finds other words in a text of Chinese, Japanese,
    Thai, Lao, Khmer or Myanmar than icu4py finds on the query side, or is missing: a query
    word would be no term Lite's views counted, or an insert of such text would fail."""
    client = chdb.sync_client()
    try:
        rows = client.query(
            f"SELECT x, {bm25.words_sql('x')} FROM (SELECT arrayJoin({{t:Array(String)}}) AS x)",
            parameters={"t": TEXTS},
        ).result_rows
    finally:
        client.close()
    assert {text: list(words) for text, words in rows} == {
        text: [text[start:end] for start, end in bm25.word_spans(text)] for text in TEXTS
    }


@_REAL_ENGINE
async def test_async_client_round_trips_through_the_engine(engine: Path) -> None:
    client = chdb.AsyncChdbClient(size=2, client_settings={"session_timezone": "UTC"})
    try:
        await client.command("CREATE TABLE t (k UInt64, s String) ENGINE = MergeTree ORDER BY k")
        await client.insert("t", [[1, "a"], [2, "b"]], column_names=["k", "s"])
        result = await client.query("SELECT s FROM t WHERE k = {k:UInt64}", parameters={"k": 2})
        assert result.result_rows == [("b",)]
        # An ALTER returns before its mutation ends, as on a ClickHouse server.
        result = await client.query("SELECT getSetting('mutations_sync')")
        assert result.result_rows == [(0,)]
        stream = await client.raw_stream("SELECT k FROM t ORDER BY k FORMAT TSV")
        with stream:
            assert b"".join([chunk async for chunk in stream]) == b"1\n2\n"
        # External data, which chDB does not take, as the embedding rebuild sends it;
        # twice, so the second finds the first's table gone from the reused connection.
        await client.command("CREATE TABLE u (k UInt64, s String) ENGINE = MergeTree ORDER BY k")
        for text in ("x", "y"):
            updates = ExternalData(
                file_name="updates",
                data=f'{{"k": 2, "s": "{text}"}}'.encode(),
                fmt="JSONEachRow",
                structure=["k UInt64", "s String"],
            )
            await client.command(
                "INSERT INTO u SELECT t.k, updates.s FROM t INNER JOIN updates ON t.k = updates.k",
                external_data=updates,
            )
        result = await client.query("SELECT k, s FROM u ORDER BY s")
        assert result.result_rows == [(2, "x"), (2, "y")]
        # A read of external data, as a source's keyed copy read sends it, read-only as a
        # read cut by its caller is sent: the connection's next write is not refused.
        for text in ("y", "z"):
            listed = ExternalData(
                file_name="listed",
                data=f'{{"s": "{text}"}}'.encode(),
                fmt="JSONEachRow",
                structure=["s String"],
            )
            result = await client.query(
                "SELECT k FROM u WHERE s IN (SELECT s FROM listed)",
                settings={"readonly": 2},
                external_data=listed,
            )
            assert result.result_rows == ([(2,)] if text == "y" else [])
            await client.command("INSERT INTO u VALUES (3, 'w')")
        # A guarded batch lands only while its guard holds, judged as its statement
        # starts; twice each, so the staged rows never outlive their statement.
        for k in (10, 11):
            await client.fenced_insert(
                "t",
                [[k, "fenced"]],
                column_names=["k", "s"],
                column_type_names=["UInt64", "String"],
                condition="throwIf(1 = 0, 'refused') = 0",
                settings={"max_execution_time": 5},
            )
        for k in (12, 13):
            with pytest.raises(Exception, match="late send"):
                await client.fenced_insert(
                    "t",
                    [[k, "late"]],
                    column_names=["k", "s"],
                    column_type_names=["UInt64", "String"],
                    condition="throwIf(1 = 1, 'late send') = 0",
                    settings={},
                )
        # The engine refuses under Loom's own guards as `server.core.ch` reads a server's
        # refusal: a column the batch's lists lack (the fence) and a past deadline.
        refusals = [
            (
                ch._fenced_condition("default.t", frozenset({"k"}), time.time() + 60),
                lambda e: is_throw_if_refusal(e, ch.FENCE_MESSAGE),
            ),
            (ch._fenced_condition("default.t", None, 0.0), lambda e: ch.late_send(e, "w")),
        ]
        for condition, refused_by_its_guard in refusals:
            with pytest.raises(DatabaseError) as refused:
                await client.fenced_insert(
                    "t",
                    [[14, "refused"]],
                    column_names=["k", "s"],
                    column_type_names=["UInt64", "String"],
                    condition=condition,
                    settings={},
                )
            assert refused_by_its_guard(refused.value), refused.value
        result = await client.query("SELECT k, s FROM t WHERE k >= 10 ORDER BY k")
        assert result.result_rows == [(10, "fenced"), (11, "fenced")]
    finally:
        await client.close()


def test_every_client_counts_what_it_wrote_and_one_whose_driver_cannot_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without chDB: `sync_client` replaces each client's query and insert summaries, and
    closes a client whose driver lacks one before refusing it. Fails when `sync_client`
    stops replacing them, which brings back 0 written rows on Lite, or leaves the refused
    client holding the engine open."""

    class _Result:
        def rows_written(self) -> int:
            return 7

        def bytes_written(self) -> int:
            return 56

    class _Client:
        def __init__(self, backend: Any) -> None:
            self._backend = backend
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def driver_summary(result: Any) -> dict[str, str]:
        return {"read_rows": "0"}

    with_summaries = types.SimpleNamespace(_summary=driver_summary, _insert_summary=driver_summary)
    backends = iter([with_summaries, types.SimpleNamespace()])
    made: list[_Client] = []

    def connect(**_: Any) -> _Client:
        made.append(_Client(next(backends)))
        return made[-1]

    monkeypatch.setitem(sys.modules, "chdb", types.ModuleType("chdb"))
    monkeypatch.setattr(chdb.settings, "chdb_path", str(tmp_path))
    monkeypatch.setattr(clickhouse_connect, "get_client", connect)
    monkeypatch.setattr(chdb, "_keep_temporary_files_in", lambda path: None)
    client = chdb.sync_client()
    assert client._backend._summary(_Result())["written_rows"] == "7"
    assert client._backend._insert_summary(_Result())["written_rows"] == "7"
    assert not made[-1].closed
    with pytest.raises(chdb.ChdbUnavailable, match="clickhouse-connect=="):
        chdb.sync_client()
    assert made[-1].closed


def _summarize(result: Any) -> dict[str, Any]:
    return {"read_rows": "0"}


@pytest.mark.parametrize(
    ("client", "lacks"),
    [
        (
            types.SimpleNamespace(_backend=types.SimpleNamespace(_summary=_summarize)),
            "ChdbBackend._insert_summary",
        ),
        (
            types.SimpleNamespace(_backend=types.SimpleNamespace(_insert_summary=_summarize)),
            "ChdbBackend._summary",
        ),
        (
            types.SimpleNamespace(_backend=types.SimpleNamespace()),
            "ChdbBackend._summary and ChdbBackend._insert_summary",
        ),
        (types.SimpleNamespace(), "ChdbClient._backend"),
    ],
    ids=["no insert summary", "no summary", "neither summary", "no backend"],
)
def test_a_driver_without_the_summaries_lite_replaces_is_refused_naming_the_release(
    client: Any, lacks: str
) -> None:
    """Fails when a clickhouse-connect release whose chDB client lacks a summary Loom
    replaces, or the `_backend` it reaches them through, stops Lite with a bare
    AttributeError, which the preflight does not catch, starts it with one of the driver's
    counts left in place, or is refused without naming what it lacks or the release to
    install."""
    with pytest.raises(chdb.ChdbUnavailable) as refused:
        chdb._count_rows_written(client)
    assert str(refused.value) == (
        f"this clickhouse-connect's chDB client lacks {lacks}, which Loom uses to count the "
        "rows a statement wrote: "
        f"pip install 'clickhouse-connect=={chdb.LOCKED_CLICKHOUSE_CONNECT}'"
    )


def test_the_replaced_summaries_keep_the_drivers_read_keys_and_add_what_was_written() -> None:
    """Without chDB: a query's and an insert's summary keep what the driver's query summary
    maps and add the result's `rows_written()` and `bytes_written()` as a server's summary
    carries them, strings. Fails when the wrap drops the read counts, reads the written
    counts from anything but the result, or leaves an insert's summary to the driver,
    which counts the rows it read."""

    class _Backend:
        @staticmethod
        def _summary(result: Any) -> dict[str, Any]:
            return {"read_rows": str(result.read), "elapsed_ns": "5"}

        @staticmethod
        def _insert_summary(result: Any) -> dict[str, Any]:
            return {"written_rows": str(result.read)}

    class _Result:
        read = 3

        def rows_written(self) -> int:
            return 7

        def bytes_written(self) -> int:
            return 56

    client = types.SimpleNamespace(_backend=_Backend())
    chdb._count_rows_written(client)
    expected = {"read_rows": "3", "elapsed_ns": "5", "written_rows": "7", "written_bytes": "56"}
    assert client._backend._summary(_Result()) == expected
    assert client._backend._insert_summary(_Result()) == expected


@_REAL_ENGINE
async def test_execute_returns_the_rows_a_statement_wrote_on_the_engine(engine: Path) -> None:
    """`CHClient.execute` on Lite returns the rows a statement wrote, its materialized
    views' rows included, as a server's summary counts them: a retraction sizes its next
    page from that count (`item_links.next_page`). An insert sent as data reports the rows
    it wrote too."""
    sync = chdb.sync_client()
    sync.command("CREATE DATABASE IF NOT EXISTS loom")
    client = ch.CHClient()
    await client.connect()
    tables = ["loom.written_mv", "loom.written", "loom.written_copy"]
    try:
        for table in ("loom.written", "loom.written_copy"):
            await client.execute(f"CREATE TABLE {table} (k UInt64) ENGINE = MergeTree ORDER BY k")
        insert = "INSERT INTO loom.written SELECT number FROM numbers({n:UInt64})"
        assert await client.execute(insert, {"n": 7}, dedup=False) == 7
        assert await client.execute(insert, {"n": 0}, dedup=False) == 0
        sent = sync.insert("loom.written", [[1], [2]], column_names=["k"])
        assert (sent.written_rows, sent.written_bytes()) == (2, 16)
        await client.execute(
            "CREATE MATERIALIZED VIEW loom.written_mv TO loom.written_copy "
            "AS SELECT k FROM loom.written"
        )
        assert await client.execute(insert, {"n": 5}, dedup=False) == 10
        assert await client.execute("INSERT INTO loom.written VALUES (1), (2)") == 4
        assert await client.execute("ALTER TABLE loom.written DELETE WHERE k = 1") == 0
    finally:
        for table in tables:
            await client.execute(f"DROP TABLE IF EXISTS {table} SYNC")
        await client.disconnect()
        sync.close()


@pytest.mark.parametrize("storage", ["clickhouse", "chdb"])
def test_a_late_send_is_a_backend_unavailable_error_of_its_own_type(
    storage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its type tells it apart in a log line; its code, status and detail are unchanged.
    The refusal reads as the store raises it: the server's through the HTTP driver, the
    engine's on chDB (the `engine` fixture sets the storage for the module's later tests)."""
    from server.core.errors import BackendUnavailableError
    from tests.unit.ch_fake import chdb_error, server_error

    monkeypatch.setattr(chdb.settings, "storage", storage)
    refusal = server_error if storage == "clickhouse" else chdb_error
    late = ch.late_send(refusal(f"{ch.DEADLINE_MESSAGE}: while executing throwIf"), "w")
    assert isinstance(late, ch.LateSendError) and isinstance(late, BackendUnavailableError)
    assert late.status_code == 503
    assert late.to_detail() == {
        "code": "BACKEND_UNAVAILABLE",
        "message": "w reached the server too late; retry",
        "operation": "",
        "outcome_unknown": False,
        "retry_after_s": 1,
    }
    assert ch.late_send(refusal("another refusal: while executing throwIf"), "w") is None


async def _until_none_running(client: chdb.AsyncChdbClient, marker: str) -> list[Any]:
    """What still runs with `marker` once it ended, or after 5 s."""
    for _ in range(100):
        if not (running := await _running(client, marker)):
            break
        await asyncio.sleep(0.05)
    return running


@_REAL_ENGINE
async def test_a_stream_reaches_its_caller_while_its_statement_runs(engine: Path) -> None:
    """The statement's own settings hold, and the first chunk arrives before the engine
    has produced the rest, as on a server."""
    client = chdb.AsyncChdbClient(size=2)
    marker = "numbers(10000000)"
    try:
        stream = await client.raw_stream(
            f"SELECT number, getSetting('log_comment') FROM {marker} FORMAT TSV",
            settings={"log_comment": "lite.stream", "max_execution_time": 60},
        )
        async with stream:
            first = await anext(aiter(stream))
            assert first.startswith(b"0\tlite.stream\n1\tlite.stream\n")
            assert len(first) < 1 << 24  # one block, not the ~150 MB whole
            assert len(await _running(client, marker)) == 1
        assert await _until_none_running(client, marker) == []
        # The settings stayed with the stream's own connection.
        result = await client.query("SELECT getSetting('log_comment')")
        assert result.result_rows == [("",)]
    finally:
        await client.close()


@_REAL_ENGINE
async def test_a_cancelled_stream_reader_never_blocks_the_event_loop(engine: Path) -> None:
    """Each engine block reaches the reader as it is produced, and a reader cancelled
    while a read is in flight closes its stream without the loop waiting on that read."""
    client = chdb.AsyncChdbClient(size=2)
    marker = "sleepEachRow(1)"
    sql = f"SELECT {marker}, number FROM numbers(60) SETTINGS max_block_size = 1 FORMAT TSV"
    loop = asyncio.get_running_loop()
    read_one = asyncio.Event()
    gaps: list[float] = []

    async def read() -> None:
        stream = await client.raw_stream(sql)
        async with stream:
            async for _ in stream:
                read_one.set()

    async def tick() -> None:
        last = loop.time()
        while True:
            await asyncio.sleep(0.01)
            now = loop.time()
            gaps.append(now - last)
            last = now

    reader = asyncio.create_task(read())
    ticker: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(read_one.wait(), 5)
        await asyncio.sleep(0.1)  # the next read waits on the engine's next block
        ticker = asyncio.create_task(tick())
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
        await asyncio.sleep(0.05)
        assert gaps and max(gaps) < 0.5
        assert await _until_none_running(client, marker) == []
    finally:
        reader.cancel()
        if ticker is not None:
            ticker.cancel()
        await client.close()


@_REAL_ENGINE
async def test_a_statement_cancelled_before_it_starts_is_killed_once_it_shows(
    engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller cancelled while its call opens a connection: the kill finds nothing to
    kill (NOTHING_TO_KILL) and looks again until the statement shows and is killed."""
    client = chdb.AsyncChdbClient(size=2)
    marker = "sleepEachRow(0.2)"
    sql = f"SELECT {marker} FROM numbers(300) SETTINGS max_block_size = 1"
    held, release = threading.Event(), threading.Event()
    take = client._client

    def holding_client() -> Any:
        connection = take()
        if not held.is_set():
            held.set()
            release.wait(10)
        return connection

    monkeypatch.setattr(client, "_client", holding_client)
    task = asyncio.create_task(client.query(sql, settings={"query_id": "req-2:1:abc"}))
    try:
        assert await asyncio.to_thread(held.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)  # the kill has found nothing to kill, more than once
        release.set()
        ended: list[tuple[Any, ...]] = []
        for _ in range(100):
            await client.command("SYSTEM FLUSH LOGS")
            result = await client.query(
                "SELECT exception_code FROM system.query_log "
                "WHERE Settings['loom_query_id'] = {id:String} AND type != 'QueryStart'",
                parameters={"id": "'req-2:1:abc'"},
            )
            if ended := list(result.result_rows):
                break
            await asyncio.sleep(0.05)
        # 394: QUERY_WAS_CANCELLED, long before the statement's own 60 s.
        assert ended == [(394,)]
    finally:
        release.set()
        await client.close()


class _QueryOne:
    """The `query_one` that `running_queries` calls, over the chDB client."""

    def __init__(self, client: chdb.AsyncChdbClient) -> None:
        self.client = client

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        result = await self.client.query(sql, parameters=params)
        rows = result.result_rows
        return dict(zip(result.column_names, rows[0], strict=True)) if rows else None


async def _counted(client: chdb.AsyncChdbClient) -> int | None:
    """This process's running statements as the provider-switch drain counts them on chDB."""
    from server.core.provider_process import process_identity
    from server.insights.store import provider_participants as pp

    return await pp.running_queries(process_identity(), ch=_QueryOne(client))  # type: ignore[arg-type]


@_REAL_ENGINE
async def test_a_cancelled_callers_statement_is_killed(
    engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It runs under the caller's query id, counts as this process's running statement
    for the provider-switch drain, and stops when its caller stops waiting."""

    monkeypatch.setattr(chdb.settings, "storage", "chdb")
    client = chdb.AsyncChdbClient(size=2)
    marker = "sleepEachRow(0.2)"
    sql = f"SELECT {marker} FROM numbers(300) SETTINGS max_block_size = 1"
    task = asyncio.create_task(client.query(sql, settings={"query_id": "req-1:1:abc"}))
    try:
        for _ in range(100):
            if running := await _running(client, marker):
                break
            await asyncio.sleep(0.05)
        assert running == [("'req-1:1:abc'",)]
        assert await _counted(client) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _until_none_running(client, marker) == []
        assert await _counted(client) == 0
    finally:
        await client.close()


@_REAL_ENGINE
async def test_inserts_write_their_temporary_files_inside_the_data_directory(
    engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner-only, and emptied of what a crash left once the engine holds the directory:
    never in the system's temporary directory, where erasure does not reach."""
    removed: list[Path] = []
    unlink = os.unlink

    def spy(path: Any, *args: Any, **kwargs: Any) -> None:
        removed.append(Path(path))
        unlink(path, *args, **kwargs)

    client = chdb.AsyncChdbClient(size=1)
    try:
        await client.command(
            "CREATE TABLE temporary_files (k UInt64, s String) ENGINE = MergeTree ORDER BY k"
        )
        monkeypatch.setattr(os, "unlink", spy)
        await client.insert("temporary_files", [[1, "a memory's text"]], column_names=["k", "s"])
        monkeypatch.undo()
        result = await client.query("SELECT k, s FROM temporary_files")
        assert result.result_rows == [(1, "a memory's text")]
    finally:
        await client.close()
    tmp = engine / "tmp"
    assert [p.parent for p in removed if p.suffix == ".native"] == [tmp]
    assert tmp.stat().st_mode & 0o777 == 0o700
    assert not (tmp / _LEFT_BEHIND).exists()


@_REAL_ENGINE
def test_a_boot_copies_rows_a_rebuild_finds_in_the_old_layout(engine: Path, tmp_path: Path) -> None:
    """Lite ships no rebuild tool, so its boot copies the rows of a table a migration
    rebuilds (`-- loom: rebuild-if-empty`) and comes up on the target layout."""
    from server.core.schema import migrate, table_rebuild

    chdb.sync_client().command("CREATE DATABASE IF NOT EXISTS loom")
    ch = migrate.client()
    ch.command(
        "CREATE TABLE loom.rebuilt (k String, path String, version UInt64) "
        "ENGINE = ReplacingMergeTree(version) PARTITION BY k ORDER BY (k, path)"
    )
    ch.command("INSERT INTO loom.rebuilt VALUES ('a', 'x', 1), ('a', 'y', 1), ('b', 'x', 2)")
    path = tmp_path / "999_unpartitioned.sql"
    path.write_text(
        "-- loom: rebuild-if-empty rebuilt\n\nCREATE TABLE loom.rebuilt\n(\n"
        "    `k` String,\n    `path` String,\n    `version` UInt64\n)\n"
        "ENGINE = ReplacingMergeTree(version)\nORDER BY (k, path);\n"
    )
    migrate._apply_file(ch, path, dry=False)
    assert table_rebuild.live_layout(ch, "rebuilt") == table_rebuild.Layout("k, path", "")
    rows = ch.query("SELECT k, path, version FROM loom.rebuilt ORDER BY k, path").result_rows
    assert rows == [("a", "x", 1), ("a", "y", 1), ("b", "x", 2)]
    assert table_rebuild.live_layout(ch, "rebuilt_rebuild") is None


@_REAL_ENGINE
def test_the_embedding_dim_index_is_built_for_the_parts_lite_already_has(engine: Path) -> None:
    """The migration's MATERIALIZE runs on the engine as the boot runs it, waited on in
    system.mutations, and the scan for stubs then skips the granules without a stub."""
    from server.core.paths import MIGRATIONS_DIR
    from server.core.schema import migrate

    chdb.sync_client().command("CREATE DATABASE IF NOT EXISTS loom")
    ch = migrate.client()
    ch.command(
        "CREATE TABLE loom.memory_embeddings (memory_key String, embedding_dim UInt16) "
        "ENGINE = ReplacingMergeTree ORDER BY memory_key SETTINGS index_granularity = 1024"
    )
    try:
        ch.command(
            "INSERT INTO loom.memory_embeddings SELECT leftPad(toString(number), 6, '0'), "
            "if(number % 20000 = 0, 0, 768) FROM numbers(100000)"
        )
        path = MIGRATIONS_DIR / "173_memory_embeddings_dim_index.sql"
        migrate._run_file(
            ch, path, nlp_ok=migrate._nlp_available(ch), coded=False, sync=migrate.sync_policy(ch)
        )
        done = ch.query(
            "SELECT is_done FROM system.mutations WHERE database = 'loom' "
            "AND table = 'memory_embeddings' AND command LIKE '%MATERIALIZE INDEX embedding_dim_minmax%'"
        ).result_rows
        assert done == [(1,)]
        plan = ch.query(
            "EXPLAIN indexes = 1 SELECT memory_key FROM loom.memory_embeddings "
            "PREWHERE embedding_dim = 0"
        ).result_rows
        lines = [str(r[0]).strip() for r in plan]
        after = lines[lines.index("Name: embedding_dim_minmax") :]
        # The 5 stubs sit in 5 of the part's 98 granules.
        assert next(x for x in after if x.startswith("Granules:")) == "Granules: 5/98", lines
    finally:
        ch.command("DROP TABLE IF EXISTS loom.memory_embeddings SYNC")


class _LiteReads:
    """The reads the store functions make, over a client of the engine."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.client.command(sql, parameters=params or {})

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return list(self.client.query(sql, parameters=params or {}).named_results())

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


class _Recorded:
    """Records the statement a store read sends, and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []


@_REAL_ENGINE
async def test_the_repair_walk_reaches_every_old_key_on_the_engine(
    engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loom Lite runs the walk of the entity extractor over loom.memory with the engine's
    client: every unentitied key of three orgs that still holds its value is queued once,
    a slice at a time, and a superseded one never; a walk resumed from a stored count finds
    its key again; and the slice range prunes the primary index there too, on
    loom.memory_embeddings as well, whose sort key puts scope and model before the memory
    key."""
    from server.memory import store as memory_repo
    from server.memory.domain.repair_walk import KeySlice
    from server.memory.store import entities, key_slices
    from server.memory.workers import entity_extractor
    from server.workers import pass_context

    chdb.sync_client().command("CREATE DATABASE IF NOT EXISTS loom")
    client = _LiteReads(chdb.sync_client())
    await client.execute(
        "CREATE TABLE loom.memory (org String, namespace String, agent String, "
        "user_id String, session_id String, memory_key String, memory_type String, "
        "entities Array(String), sensitivity String, status String DEFAULT 'active', "
        "version UInt64, created_at DateTime, "
        "tombstoned_at Nullable(DateTime64(3)), redacted_at Nullable(DateTime64(3)), "
        "reach_removed Array(String)) "
        "ENGINE = ReplacingMergeTree(version) "
        "ORDER BY (org, namespace, agent, user_id, session_id, memory_key) "
        "SETTINGS index_granularity = 16"
    )
    try:
        await client.execute(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "memory_type, entities, version, created_at) SELECT concat('o', toString(number % 3)), "
            "'n', 'a', '-', '-', leftPad(toString(number), 4, '0'), "
            "if(number % 10 = 0, 'semantic', 'episodic'), [], 1, now() - INTERVAL 1 DAY "
            "FROM numbers(600)"
        )
        # Unentitied but retired: the walk passes it and queues nothing for it.
        await client.execute(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "memory_type, entities, status, version, created_at) VALUES "
            "('o0', 'n', 'a', '-', '-', '0600', 'semantic', [], 'superseded', 1, "
            "now() - INTERVAL 1 DAY)"
        )

        async def next_org(after: str, **kw: Any) -> str | None:
            return await key_slices.next_memory_org(after, ch=client, **kw)

        async def slice_end(org: str, after: Any, **kw: Any) -> Any:
            return await key_slices.slice_end(org, after, ch=client, **kw)

        async def keys(**kw: Any) -> list[dict[str, Any]]:
            return await entities.find_unentitied_keys(ch=client, **kw)

        async def passed(*args: Any) -> int:
            return await key_slices.agent_keys_through(*args, ch=client)

        monkeypatch.setattr(memory_repo, "next_memory_org", next_org)
        monkeypatch.setattr(memory_repo, "slice_end", slice_end)
        monkeypatch.setattr(memory_repo, "find_unentitied_keys", keys)
        monkeypatch.setattr(memory_repo, "agent_keys_through", passed)
        monkeypatch.setattr(entity_extractor.settings, "repair_slice_rows", 70)
        queued: list[tuple[str, str]] = []
        cursor, steps = "", 0
        while not cursor.startswith("[") or "," in cursor:  # `[started]`: the walk ended
            ctx = pass_context.begin("entity_extractor", resume_cursor=cursor)
            try:
                await entity_extractor._fill_backlog(
                    entity_extractor.EntityExtractorConfig(), frozenset()
                )
            finally:
                cursor = ctx.cursor or cursor
                pass_context.clear()
            queued += [(k["org"], k["memory_key"]) for k in entity_extractor._backlog_keys]
            entity_extractor._backlog_keys.clear()
            steps += 1
            assert steps < 50
        expected = [(f"o{n % 3}", f"{n:04}") for n in range(0, 600, 10)]
        assert sorted(queued) == sorted(expected)
        # 200 rows an org, 201 in o0: slices of 70, 70 and the rest; then the end
        assert steps == 3 * 3 + 1
        # o1 holds the keys of n % 3 == 1: its 70th is 1 + 3 * 69
        assert await key_slices.agent_key_at("o1", "n", "a", 70, ch=client) == (
            "n",
            "a",
            "-",
            "-",
            "0208",
        )
        assert (
            await key_slices.agent_keys_through("o1", None, ("n", "a", "-", "-", "0208"), ch=client)
            == 70
        )
        assert await key_slices.agent_key_at("o1", "n", "a", 201, ch=client) is None

        params: dict[str, Any] = {}
        where = key_slices.slice_where(
            KeySlice("o1", ("n", "a", "-", "-", "0100"), ("n", "a", "-", "-", "0300")),
            params,
        )
        plan = await client.query_all(
            f"EXPLAIN indexes = 1 SELECT memory_key FROM loom.memory WHERE 1{where}", params
        )
        lines = [str(next(iter(r.values()))).strip(" │├└─") for r in plan]
        granules = lines[lines.index("PrimaryKey") :]
        selected, total = (
            next(x for x in granules if x.startswith("Granules:")).split()[1].split("/")
        )
        assert int(selected) < int(total) / 3, lines  # within one org's third of the table

        # Two models' vectors of every key of o1, sorted by scope and model before the key:
        # a slice of a tenth of the org's keys reads about a tenth of its granules.
        await client.execute(
            "CREATE TABLE loom.memory_embeddings (org String, namespace String, agent String, "
            "user_id String, session_id String, scope String, embedding_model String, "
            "memory_key String, version UInt64, tombstoned_at Nullable(DateTime64(3))) "
            "ENGINE = ReplacingMergeTree(version) ORDER BY (org, namespace, agent, user_id, "
            "session_id, scope, embedding_model, memory_key) SETTINGS index_granularity = 16"
        )
        await client.execute(
            "INSERT INTO loom.memory_embeddings SELECT org, namespace, agent, user_id, "
            "session_id, 'private', model, memory_key, 1, NULL FROM loom.memory "
            "ARRAY JOIN ['m1', 'm2'] AS model WHERE org = 'o1'"
        )
        recording = _Recorded()
        await memory_repo.find_orphans_in_slice(
            batch_size=10,
            key_slice=KeySlice("o1", ("n", "a", "-", "-", "0100"), ("n", "a", "-", "-", "0160")),
            ch=recording,
        )
        sql, params = recording.calls[0]
        # The embedding side on its own: in the join, the memory side's key range can carry
        # across the equality conditions and hide a loose bound here.
        inner = sql.split("LEFT ANTI JOIN (", 1)[1].split(") AS e", 1)[0]
        plan = await client.query_all(f"EXPLAIN indexes = 1 {inner}", params)
        lines = [str(next(iter(r.values()))).strip(" │├└─") for r in plan]
        embeddings = lines[lines.index("ReadFromMergeTree (loom.memory_embeddings)") :]
        granules = embeddings[embeddings.index("PrimaryKey") :]
        selected, total = (
            next(x for x in granules if x.startswith("Granules:")).split()[1].split("/")
        )
        assert int(selected) < int(total) / 3, lines
    finally:
        await client.execute("DROP TABLE IF EXISTS loom.memory_embeddings SYNC")
        await client.execute("DROP TABLE IF EXISTS loom.memory SYNC")
        client.client.close()


@_REAL_ENGINE
async def test_the_sign_in_state_sweep_deletes_expired_keys_on_the_embedded_keeper(
    engine: Path,
) -> None:
    """Loom Lite keeps sign-in state in the engine's own Keeper: the sweep's read and its
    strict IN-list DELETEs work there, deleting the expired keys and keeping a fresh one."""
    from server.auth import claims

    chdb.sync_client().command("CREATE DATABASE IF NOT EXISTS loom")
    client = _LiteReads(chdb.sync_client())
    await client.execute(
        "CREATE TABLE loom.signin_sweep (claim_key String, value String, expires_at UInt32) "
        "ENGINE = KeeperMap('/loom/tests/signin_sweep', 1000) PRIMARY KEY claim_key"
    )

    class _OwnTable(_LiteReads):
        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            await super().execute(
                sql.replace("loom.oauth_signin_state", "loom.signin_sweep"), params
            )

        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            sql = sql.replace("loom.oauth_signin_state", "loom.signin_sweep")
            return await super().query_all(sql, params)

    try:
        now = int(time.time())
        await client.execute(
            "INSERT INTO loom.signin_sweep SELECT concat('old:', toString(number)), 'x', "
            f"{now - 60} FROM numbers(600)"
        )
        await client.execute(f"INSERT INTO loom.signin_sweep VALUES ('new:0', 'y', {now + 600})")
        done = await claims.sweep_keys(_OwnTable(client.client), stop_at=time.monotonic() + 450)
        assert done == claims.Swept(
            expired_seen=600, batches_deleted=2, batches_voided=0, reads=1, stopped_short=0
        )
        rows = await client.query_all("SELECT claim_key FROM loom.signin_sweep")
        assert [r["claim_key"] for r in rows] == ["new:0"]
    finally:
        await client.execute("DROP TABLE IF EXISTS loom.signin_sweep SYNC")
        client.client.close()


_KEY = "org String, namespace String, agent String, user_id String, session_id String"
# The columns of each table the integrity census reads, in the tables' own sort order.
_CENSUS_TABLES = {
    "memory": f"{_KEY}, memory_key String, value String, version UInt64, "
    "created_at DateTime DEFAULT now(), tombstoned_at Nullable(DateTime64(3)), "
    "status String DEFAULT 'active', valid_to Nullable(DateTime64(3)), "
    "sensitivity String DEFAULT '', entities Array(String), "
    "memory_type String DEFAULT 'semantic') ENGINE = ReplacingMergeTree(version) "
    "ORDER BY (org, namespace, agent, user_id, session_id, memory_key",
    "memory_embeddings": f"{_KEY}, scope String DEFAULT 'private', embedding_model String, "
    "memory_key String, embedding_dim UInt16, embedding Array(Float32), "
    "entities Array(String), tombstoned_at Nullable(DateTime64(3)), version UInt64) "
    "ENGINE = ReplacingMergeTree(version) ORDER BY (org, namespace, agent, user_id, "
    "session_id, scope, embedding_model, memory_key",
    "entity_edges": "org String, namespace String, entity_a String, entity_b String) "
    "ENGINE = MergeTree ORDER BY (org, namespace, entity_a, entity_b",
    "namespaces": "org String, namespace String, updated_at DateTime DEFAULT now()) "
    "ENGINE = ReplacingMergeTree(updated_at) ORDER BY (org, namespace",
    "chunks": "org String, namespace String, embedding_model String, source_uri String, "
    "doc_version UInt32, doc_superseded_at Nullable(DateTime64(3))) "
    "ENGINE = MergeTree ORDER BY (org, namespace, embedding_model, source_uri",
    "chunk_supersessions": "org String, namespace String, embedding_model String, "
    "source_uri String, doc_version UInt32) ENGINE = MergeTree ORDER BY (org, namespace",
    "worker_status": "pass_id UUID, worker String, instance_label String, process String, "
    "build_commit String, pass_started DateTime64(3), pass_finished DateTime64(3), "
    "status String, interval_s Float32, detail String, version UInt64) "
    "ENGINE = ReplacingMergeTree(version) ORDER BY (worker, instance_label, pass_started",
}


@_REAL_ENGINE
def test_the_integrity_census_walks_every_org_on_the_engine(
    engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loom Lite runs the integrity census's walk with the engine's client: a breach in
    each of two orgs, an org holding only entity edges, and the walk's state rows."""
    from server.observability import integrity_census

    client = chdb.sync_client()
    client.command("CREATE DATABASE IF NOT EXISTS loom")
    try:
        for table, columns in _CENSUS_TABLES.items():
            client.command(f"CREATE TABLE loom.{table} ({columns})")
        client.command(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "value, version) VALUES ('o1', 'n', 'a', '-', '-', 'k1', 'v', 1), "
            "('o1', 'n', 'a', '-', '-', 'k2', 'v', 1), ('o2', 'm', 'a', '-', '-', 'k', 'v', 1)"
        )
        client.command(
            "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
            "memory_key, embedding_model, embedding_dim, version) VALUES "
            "('o1', 'n', 'a', '-', '-', 'gone', 'm1', 3, 1), "
            "('o2', 'm', 'a', '-', '-', 'k', 'm1', 3, 1)"
        )
        client.command(
            "INSERT INTO loom.entity_edges (org, namespace, entity_a, entity_b) "
            "VALUES ('o3', 'g', 'x', 'y')"
        )
        client.command("INSERT INTO loom.namespaces (org, namespace) VALUES ('o2', 'm')")
        monkeypatch.setattr(integrity_census.settings, "repair_slice_rows", 1)
        integrity_census.forget()
        walk = integrity_census.step(client)
        for _ in range(30):
            if walk is None or walk.org is None:
                break
            integrity_census.forget()  # every step from the stored row
            walk = integrity_census.step(client)
        assert walk is not None and walk.last is not None
        assert walk.last["orphan_vectors"] == 1  # o1's vector of a gone key
        assert walk.last["live_ns_unregistered"] == 1  # o1's namespace n
        assert walk.last["live_rows_unregistered"] == 2
        assert walk.last["orphan_graph_namespaces"] == 1  # o3's g
        assert walk.last["embed_pending"] == 2  # o1's two keys
    finally:
        for table in _CENSUS_TABLES:
            client.command(f"DROP TABLE IF EXISTS loom.{table} SYNC")
        client.close()


@_REAL_ENGINE
async def test_a_receipt_step_marks_what_it_deletes_through_the_servers_client(
    engine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loom Lite runs an erasure's receipt step through `CHClient` on the engine: a read
    of the markers finds the receipt that inserts never mark and stops the step before
    its delete, and the step run again marks every receipt it deletes and deletes them."""
    from server.erasure.store import removal_markers, steps_ledgers
    from server.insights.domain.audit_chain import AUDIT_CHAIN_MIGRATION, MARKERS, RECEIPT_TABLES
    from tests.unit.clickhouse_local import ddl, migration

    monkeypatch.setattr(removal_markers, "MARK_RETRY_S", 0.0)
    chdb.sync_client().command("CREATE DATABASE IF NOT EXISTS loom")
    client = ch.CHClient()
    await client.connect()
    tables = [*RECEIPT_TABLES, MARKERS, "loom._migrations", "loom._migration_lease"]
    try:
        for table in (*RECEIPT_TABLES, MARKERS):
            await client.execute(ddl(table.removeprefix("loom.")))
        for statement in migration("000_migrations.sql"):
            await client.execute(statement)
        await client.execute(
            "INSERT INTO loom._migrations (filename, checksum, applied_at) "
            "VALUES ({f:String}, {c:String}, now() - 60)",
            {"f": f"{AUDIT_CHAIN_MIGRATION}_audit_chain_receipts.sql", "c": "0" * 64},
        )
        for table in RECEIPT_TABLES:
            # stamped before the step starts, so its check reads every one of them
            await client.execute(
                f"INSERT INTO {table} (ts, org, namespace, kind, item_key, operation) "
                "SELECT now() - 30 + number, 'acme', 'team', 'memory', concat({t:String}, "
                "toString(number)), 'memory.get' FROM numbers(3)",
                {"t": table},
            )
        execute = client.execute

        async def _all_but_one(sql: str, params: Any = None, **kw: Any) -> Any:
            if sql.startswith(f"INSERT INTO {MARKERS}"):
                sql += " AND item_key NOT LIKE '%0'"
            return await execute(sql, params, **kw)

        monkeypatch.setattr(client, "execute", _all_but_one)
        with pytest.raises(removal_markers.MarkersShort, match=": 1$"):
            await steps_ledgers.delete_read_receipts_by_namespace("acme", "team", ch=client)
        monkeypatch.setattr(client, "execute", execute)
        assert await steps_ledgers.delete_read_receipts_by_namespace("acme", "team", ch=client) == 6
        marks = await client.query_one(
            f"SELECT uniqExact(record_hash) AS n, count() AS rows FROM {MARKERS}"
        )
        assert marks == {"n": 6, "rows": 8}  # the first run's two, then all six
        for table in RECEIPT_TABLES:
            assert await client.query_one(f"SELECT count() AS n FROM {table}") == {"n": 0}
    finally:
        for table in tables:
            await client.execute(f"DROP TABLE IF EXISTS {table} SYNC")
        await client.disconnect()
