"""`loom deployment move`'s pure parts: the direction a move may take, its steps, the
target URL, the database its clients name, the tables each copy leaves out, the row hashes
and the Postgres copy order (server/cli/deployment_move.py, move_ch.py, move_pg.py), and the
scenario its gate seeds and verifies (scripts/gates/deployment_scenario.py). CH-free."""

from __future__ import annotations

import argparse
import asyncio
import base64
import importlib.util
import itertools
import json
import os
import re
import shlex
import struct
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext

from scripts.gates import deployment_scenario
from server import boot
from server.cli import authority_switch, move_ch, move_pg
from server.cli import deployment_move as dm
from server.cli.move_ch import Column, MoveRefused, Partition, ServerAddress, Table
from server.core import lite_command, moved_away, org_registry
from server.core.errors import SchemaPendingError
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.core.schema.status import created_tables
from server.settings import settings
from tests.unit.schema_ddl import columns, ddl, engine, schema_text, tables


def _endpoint(name: str) -> move_ch.Endpoint:
    return move_ch.Endpoint(name, "loom", lambda: None, "server")


def _side(shape: str, host: str = "a", pg: str = "") -> dm.Side:
    if shape == dm.LITE:
        return dm.Side(dm.LITE, _endpoint("lite"), None, "")
    address = ServerAddress(host, 8123, "loom", "", False, "loom")
    return dm.Side(shape, _endpoint(host), address, pg)


# ---- the target URL ----------------------------------------------------------------------


def test_a_cloud_url_takes_tls_port_8443_and_database_loom() -> None:
    a = move_ch.parse_clickhouse_url("https://default@abc.eu-west-1.aws.clickhouse.cloud", "pw")
    assert (a.host, a.port, a.secure, a.user, a.password, a.database) == (
        "abc.eu-west-1.aws.clickhouse.cloud",
        8443,
        True,
        "default",
        "pw",
        "loom",
    )


def test_a_url_password_wins_and_its_path_names_the_database() -> None:
    a = move_ch.parse_clickhouse_url("http://loom:s%40cret@localhost:18125/other", "env")
    assert (a.port, a.secure, a.password, a.database) == (18125, False, "s@cret", "other")


def test_a_bare_host_is_https() -> None:
    assert move_ch.parse_clickhouse_url("host.example").secure


@pytest.mark.parametrize(
    ("url", "printed"),
    [
        ("tcp://loom:hunter2@host:9000", "tcp:***@host:9000"),
        ("https://loom:hunter2@[::1:8443/loom", "https://loom:***@[::1:8443/loom"),
        ("https://loom:hunter2@host:port/loom", "https://loom:***@host:port/loom"),
        ("https://loom:hunter2@host:99999/loom", "https://loom:***@host:99999/loom"),
        ("loom:hunter2@host:port/loom", "loom:***@host:port/loom"),
        ("https://loom:hun@ter2@host:port/loom", "https://loom:***@host:port/loom"),
        ("loom:hun@ter2@[::1:8443", "loom:***@[::1:8443"),
        ("loom:hun://ter2@host:port/loom", "loom:***@host:port/loom"),
        ("https://loom:hun://ter2@host:port/loom", "https://loom:***@host:port/loom"),
        # User `loom`, password `//hunter2`.
        ("loom://hunter2@host:8443/loom", "loom:***@host:8443/loom"),
        ("HTTPS://loom:hunter2@host:port/loom", "HTTPS://loom:***@host:port/loom"),
    ],
)
def test_a_url_that_names_no_clickhouse_is_refused_without_its_password(
    url: str, printed: str
) -> None:
    with pytest.raises(MoveRefused) as e:
        move_ch.parse_clickhouse_url(url)
    assert str(e.value).endswith(f": {printed}")
    assert "hun" not in str(e.value).replace("https://", "")


def test_an_ipv6_host_is_described_in_brackets() -> None:
    a = move_ch.parse_clickhouse_url("https://loom@[::1]:8443/loom")
    assert a.host == "::1"
    assert a.describe() == "ClickHouse https://loom@[::1]:8443/loom"


@pytest.mark.parametrize(
    ("dsn", "printed"),
    [
        ("postgres://loom:hunter2@db:5432/loom", "postgres://loom:***@db:5432/loom"),
        (
            "postgres://loom@db/loom?sslmode=require&password=hunter2",
            "postgres://loom@db/loom?sslmode=require&password=***",
        ),
        ("host=db password=hunter2", "<the target's Postgres DSN>"),
    ],
)
def test_a_dsn_is_printed_without_its_password(dsn: str, printed: str) -> None:
    assert dm._masked_dsn(dsn) == printed


@pytest.mark.parametrize(
    "dsn",
    [
        "postgres://loom:hunter2@db:5432/loom",
        "postgres://loom@db:5432/loom?password=hunter2",
        "host=db port=5432 password=hunter2",
    ],
)
def test_a_move_records_where_postgres_is_and_no_credential(dsn: str) -> None:
    described = _side(dm.POSTGRES, pg=dsn).describe()
    assert "hunter2" not in described and "loom@" not in described
    assert described.endswith(("+ Postgres db:5432/loom", "+ Postgres (a DSN that names no host)"))


# ---- direction and steps -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (_side(dm.CLICKHOUSE), _side(dm.LITE)),
        (_side(dm.POSTGRES, pg="p"), _side(dm.CLICKHOUSE, "b")),
    ],
)
def test_no_move_goes_down(source: dm.Side, target: dm.Side) -> None:
    with pytest.raises(MoveRefused, match="down"):
        dm.check_direction(source, target)


def test_a_move_onto_its_own_stores_is_refused() -> None:
    with pytest.raises(MoveRefused, match="own stores"):
        dm.check_direction(_side(dm.CLICKHOUSE), _side(dm.CLICKHOUSE))
    with pytest.raises(MoveRefused, match="own stores"):
        dm.check_direction(_side(dm.POSTGRES, pg="p"), _side(dm.POSTGRES, pg="p"))


@pytest.mark.parametrize("release", [False, True])
def test_a_cell_refuses_a_move_and_a_release_before_it_reads_a_store(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], release: bool
) -> None:
    def no_store() -> dm.Side:
        raise AssertionError("a cell read its stores")

    monkeypatch.setattr(settings, "cell", "c1")
    monkeypatch.setattr(dm, "source_side", no_store)
    args = type("Args", (), {"release_source": release})()
    assert dm._cmd_move(args) == 1
    assert "moves with `loom cell`" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("source", "target", "steps"),
    [
        # Lite to a server, and a server to ClickHouse Cloud
        (_side(dm.LITE), _side(dm.CLICKHOUSE, "b"), (True, False, False)),
        (_side(dm.CLICKHOUSE), _side(dm.CLICKHOUSE, "b"), (True, False, False)),
        # Postgres added beside the deployment's own ClickHouse, or with a new one
        (_side(dm.CLICKHOUSE), _side(dm.POSTGRES, pg="p"), (False, False, True)),
        (_side(dm.LITE), _side(dm.POSTGRES, "b", pg="p"), (True, False, True)),
        # both stores to managed ones, or Postgres alone
        (_side(dm.POSTGRES, pg="p"), _side(dm.POSTGRES, "b", pg="q"), (True, True, False)),
        (_side(dm.POSTGRES, pg="p"), _side(dm.POSTGRES, pg="q"), (False, True, False)),
    ],
)
def test_each_move_takes_its_steps(
    source: dm.Side, target: dm.Side, steps: tuple[bool, bool, bool]
) -> None:
    dm.check_direction(source, target)
    s = dm.steps_for(source, target)
    assert (s.copy_clickhouse, s.copy_postgres, s.switch_authority) == steps


def test_a_child_step_runs_under_the_target_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_CHDB_PATH", "/data/lite")
    monkeypatch.setenv("LOOM_PG_DSN", "postgres://source")
    target = dm.Side(
        dm.POSTGRES,
        _endpoint("t"),
        ServerAddress("t.cloud", 8443, "default", "pw", True, "loom"),
        "postgres://target",
    )
    monkeypatch.setenv("LOOM_CH_ANALYST_HOST", "compute-2.source")
    steps = dm.Steps(copy_clickhouse=True, copy_postgres=False, switch_authority=True)
    env = dm._target_env(target, "postgres", steps)
    assert "LOOM_CHDB_PATH" not in env
    assert env["LOOM_CH_ANALYST_HOST"] == ""  # the source's second compute
    kept = dm.Steps(copy_clickhouse=False, copy_postgres=False, switch_authority=True)
    assert dm._target_env(target, "postgres", kept)["LOOM_CH_ANALYST_HOST"] == "compute-2.source"
    assert env["LOOM_STORAGE"] == "clickhouse"
    assert (env["LOOM_CH_HOST"], env["LOOM_CH_PORT"], env["LOOM_CH_SECURE"]) == (
        "t.cloud",
        "8443",
        "true",
    )
    assert env["LOOM_PG_DSN"] == "postgres://target"
    assert "LOOM_PG_DSN" not in dm._target_env(target, "clickhouse", steps)


# ---- the ClickHouse copy -----------------------------------------------------------------


def test_a_move_client_names_its_endpoint_s_database_for_the_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The move's source and target are not the database this process's settings name: a
    statement that names the `loom` alias reaches each endpoint's own database."""
    sent: list[str] = []

    class Driver:
        def query(self, sql: str, **_: Any) -> None:
            sent.append(sql)

    monkeypatch.setattr(settings, "ch_database", "acme-loom")
    on_loom = move_ch.connect(move_ch.Endpoint("a", "loom", Driver, "server"))
    on_loom.query("SELECT count() FROM loom.memory")
    on_loom.query("SELECT count() FROM `loom`.`memory`")
    on_other = move_ch.connect(move_ch.Endpoint("b", "other", Driver, "server"))
    on_other.query("SELECT count() FROM loom.memory")
    on_other.query("SELECT count() FROM `other`.`memory`")
    assert sent == [
        "SELECT count() FROM loom.memory",
        "SELECT count() FROM `loom`.`memory`",
        "SELECT count() FROM other.memory",
        "SELECT count() FROM `other`.`memory`",
    ]


def test_a_move_client_inserts_a_read_back_time_as_its_utc_instant_on_any_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move inserts rows it read back, whose times the driver answers naive (UTC by
    Loom's convention), and the driver encodes a naive time as the host's local time: on a
    host east of UTC a move's record, its suspended orgs and its staging rows would land
    hours early."""
    inserted: list[list[Any]] = []

    class Driver:
        def insert(self, table: str, data: list[list[Any]], **_: Any) -> None:
            inserted.extend(data)

    read_back = datetime(2026, 1, 1, 12, 0, 0, 250000)
    client = move_ch.connect(move_ch.Endpoint("a", "loom", Driver, "server"))
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        client.insert("loom.deployment_moves", [["m", read_back, [read_back], [0.5, 0.25]]])
        ch_type = get_from_name("DateTime64(3)")
        out = bytearray()
        at = inserted[0][1]
        ch_type.write_column([at], out, InsertContext("t", ["c"], [ch_type], [[at]]))
    finally:
        monkeypatch.undo()
        time.tzset()
    assert struct.unpack("<q", bytes(out[-8:]))[0] == 1767268800250
    assert inserted[0][2:] == [[read_back.replace(tzinfo=UTC)], [0.5, 0.25]]


# The migration runner's own tables, which the schema dump leaves out.
_RUNNER_TABLES = {"_migrations", "_migration_lock", "_provider_participants"}


def test_every_table_left_out_of_the_clickhouse_copy_exists_and_says_why() -> None:
    schema = tables()
    assert not set(move_ch.NOT_COPIED) - schema - _RUNNER_TABLES
    assert all(len(why) > 20 for why in move_ch.NOT_COPIED.values())
    # the deployment's content is copied
    assert {"memory", "memory_versions", "documents", "audit_log", "storage_authority"} <= (
        schema - set(move_ch.NOT_COPIED)
    )


class _Catalog:
    """A ClickHouse whose database holds `names`, each a ReplacingMergeTree of one column."""

    def __init__(self, *names: str) -> None:
        self.names = names

    def query(self, sql: str, parameters: object = None) -> Any:
        if "system.tables" in sql:
            rows = [(n, "ReplacingMergeTree", "", "org") for n in self.names]
        else:
            rows = [(n, "org", "LowCardinality(String)", "") for n in self.names]
        return type("Result", (), {"result_rows": rows})()


def test_a_table_rebuild_s_rollback_copy_and_twin_are_left_out_and_a_twin_refuses() -> None:
    src = _Catalog(
        "code_chunks", "code_chunks_pre_rebuild", "memory", "memory_rebuild", "notes_rebuild"
    )
    # A name that only ends like a twin, with no table beside it, is a table of its own.
    assert set(move_ch.inventory(src, "loom")) == {"code_chunks", "memory", "notes_rebuild"}
    assert move_ch.rebuild_copies(src, "loom") == {
        "code_chunks_pre_rebuild": move_ch.ROLLBACK,
        "memory_rebuild": move_ch.TWIN,
    }
    with pytest.raises(
        MoveRefused, match=r"a table rebuild runs on the source.*loom\.memory_rebuild"
    ):
        move_ch.refuse_rebuilding(src, "loom")
    # The rollback copy an upgrade's rebuild leaves stays on the source and refuses nothing.
    move_ch.refuse_rebuilding(_Catalog("code_chunks", "code_chunks_pre_rebuild"), "loom")


def test_staging_and_engine_tables_are_left_out() -> None:
    # A restore's, a move's or an absorb's staging table, and a refreshable view's inner one.
    src = _Catalog("memory", "_move_ab12_memory", "_restore_ab12_memory", ".inner_id.1234")
    assert set(move_ch.inventory(src, "loom")) == {"memory"}


def _table(name: str, *cols: tuple[str, str, str], engine: str = "MergeTree") -> Table:
    return Table(name, engine, tuple(Column(*c) for c in cols))


def test_the_row_hash_covers_every_stored_column_in_one_tuple() -> None:
    t = _table(
        "t",
        ("a", "String", ""),
        ("b", "Nullable(UInt64)", ""),
        ("j", "JSON", ""),
        ("s", "AggregateFunction(uniq, String)", ""),
        ("m", "UInt8", "MATERIALIZED"),
        ("x", "String", "ALIAS"),
    )
    assert move_ch.hash_expr(t.stored) == "sum(cityHash64(tuple(`a`, `b`, toString(`j`), `m`)))"
    assert move_ch.hash_expr(()) == "toUInt64(0)"


def test_a_read_with_final_hashes_each_aggregate_state_by_its_result() -> None:
    t = _table(
        "t",
        ("k", "String", ""),
        ("df", "AggregateFunction(uniqExact, UUID)", ""),
        ("q", "AggregateFunction(quantiles(0.5, 0.95), UInt32)", ""),
        ("s", "SimpleAggregateFunction(groupUniqArrayArray, Array(String))", ""),
        ("u", "AggregateFunction(groupUniqArray, String)", ""),
        ("hwm", "SimpleAggregateFunction(max, DateTime64(3))", ""),
        engine="AggregatingMergeTree",
    )
    assert move_ch.hash_expr(t.stored, final=True) == (
        "sum(cityHash64(tuple(`k`, finalizeAggregation(`df`), arraySort(`s`), "
        "arraySort(finalizeAggregation(`u`)), `hwm`)))"
    )
    assert move_ch.hash_expr(t.stored) == "sum(cityHash64(tuple(`k`, `s`, `hwm`)))"


# What a read with FINAL hashes of an aggregate's result: one result whatever the order of
# the merges, as `move_ch.row_hash` says, for sums over integers and decimals alone.
_EXACT_RESULTS = {"any", "anyLast", "count", "max", "min", "sum", "uniqExact"}
_SKETCHES = {"uniqCombined", "uniqCombined64"}
# Of each table that stores a sketch or an unhashed state, the column each write to it
# raises, with its function: a sketch may read the same after a row folds in.
_RAISED_BY_EACH_WRITE = {
    # Each event the roll-up folds counts.
    "agent_cost_rollup_daily": ("ops_state", "count"),
    # Each refresh folds versions past the mark, which no key's watermark exceeds.
    "memory_spelling_freq": ("ts_hwm", "max"),
    # Each written turn counts in its month's document row (term 0).
    "session_term_freq": ("rows", "sum"),
    # Each folded request counts.
    "loom_telemetry.sli_minute": ("requests", "sum"),
}
# The SLI roll-up's database, which a move and an absorb copy beside the schema.
_TELEMETRY_TABLES = {
    f"loom_telemetry.{n}"
    for n in re.findall(r"^CREATE TABLE IF NOT EXISTS loom_telemetry\.(\w+)", schema_text(), re.M)
}


def test_every_aggregate_the_schema_stores_reads_the_same_after_any_merge() -> None:
    """An absorb records a collapsing unit's rows as a read with FINAL sees them, and after
    its Postgres commit a unit whose rows read otherwise refuses once the source wrote to
    its partition (`consolidate_ch._after_commit`). Each function the schema stores gives
    one result whatever the order of the merges; a sum over floats would read differently
    after a merge. A table whose state may read the same after a write, a sketch or one
    left out of the hash, keeps a column each write raises."""
    classified = _EXACT_RESULTS | _SKETCHES | move_ch.UNHASHED_STATES | move_ch.SET_VALUED
    seen: set[str] = set()
    loose: set[str] = set()
    assert _TELEMETRY_TABLES
    for name in sorted(tables() | _TELEMETRY_TABLES):
        cols = columns(name)
        fns = {c: move_ch.aggregate_function(t) for c, t in cols.items()}
        for c, fn in fns.items():
            if fn is None:
                continue
            seen.add(fn)
            assert fn in classified, f"{name}.{c}: classify {fn} for move_ch.row_hash"
            if fn == "sum":
                assert "Float" not in cols[c], f"{name}.{c}: a float sum depends on merge order"
        if set(fns.values()) & (_SKETCHES | move_ch.UNHASHED_STATES):
            loose.add(name)
    assert move_ch.UNHASHED_STATES <= seen, "an unhashed state the schema no longer stores"
    assert loose == set(_RAISED_BY_EACH_WRITE), "name the column each write raises"
    for name, (column, fn) in _RAISED_BY_EACH_WRITE.items():
        assert move_ch.aggregate_function(columns(name)[column]) == fn, f"{name}.{column}"


def test_a_table_the_source_s_views_append_to_after_its_stop_sums_no_float() -> None:
    """The source's refreshable views append to their tables after its processes stop, so
    after the Postgres commit their marks rise in a partition whose rows only merged; a
    float a summing engine adds there would read differently after the merge, and the
    absorb would refuse a unit no one wrote to."""
    appended = set(
        re.findall(r"REFRESH EVERY [^\n]*? APPEND TO (loom(?:_telemetry)?\.\w+)", schema_text())
    )
    assert appended
    for name in appended:
        if engine(name).startswith(("SummingMergeTree", "AggregatingMergeTree")):
            floats = [c for c, t in columns(name).items() if "Float" in t]
            assert not floats, f"{name}: {floats}"


def test_the_clickhouse_schemas_must_store_the_same_columns() -> None:
    ours = {
        "a": _table("a", ("k", "String", "")),
        "kv": _table("kv", ("k", "String", ""), engine="KeeperMap('/x')"),
        "instances": _table("instances", ("h", "String", "")),
    }
    theirs = {"a": _table("a", ("k", "LowCardinality(String)", ""))}
    problems = move_ch.check_columns(ours, theirs)
    assert len(problems) == 1 and "loom.a stores other columns" in problems[0]
    assert move_ch.check_columns(ours, {"a": ours["a"]}) == []


def test_a_table_copied_whole_is_recorded_by_every_partition_s_part_set() -> None:
    a = {"1": Partition("1", "x", 2, 10), "2": Partition("2", "y", 3, 20)}
    whole = move_ch.part_sets(a)
    assert (whole.id, whole.rows, whole.bytes) == (move_ch.WHOLE, 5, 30)
    assert move_ch.part_sets(dict(reversed(list(a.items())))) == whole
    assert move_ch.part_sets({**a, "2": Partition("2", "z", 3, 20)}).parts != whole.parts
    assert not whole.masked
    assert move_ch.part_sets({**a, "2": Partition("2", "y", 3, 20, masked=True)}).masked


def test_a_lightweight_update_s_patch_part_counts_toward_the_partition_it_applies_to() -> None:
    """A patch part is listed under `patch-<hash>-<partition id>`: it is no partition to copy,
    and its name and number go to its partition, which a read then counts."""
    base = ["202612", ["202612_1_1_0"], 2, 100, 0, 1]
    patch = [
        "patch-9ecb3b0d0f3f5f3358e49a4106e7f690-202612",
        ["patch-9ecb-202612_3_3_0_2"],
        1,
        9,
        0,
        3,
    ]
    before = move_ch.partitions(_Listing([base]), "loom", "memory")
    after = move_ch.partitions(
        _Listing([base, patch, ["202611", ["202611_2_2_0"], 4, 50, 0, 2]]), "loom", "memory"
    )
    assert set(after) == {"202611", "202612"}
    p = after["202612"]
    assert (p.rows, p.bytes, p.mark, p.masked) == (2, 109, 3, True)
    assert p.parts != before["202612"].parts
    assert not before["202612"].masked and before["202612"].mark == 1
    assert not after["202611"].masked


class _Listing:
    """A ClickHouse whose system.parts holds `rows`, grouped by partition id."""

    def __init__(self, rows: list[list[Any]]) -> None:
        self.rows = rows

    def query(self, sql: str, parameters: dict[str, Any]) -> Any:
        assert "FROM system.parts" in sql and parameters == {"db": "loom", "t": "memory"}
        return _Rows(self.rows)


class _Counting:
    """A source whose count() answers `n` and records the statement."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def query(self, sql: str, parameters: dict[str, Any]) -> Any:
        self.sent.append((sql, parameters))
        return type("R", (), {"result_rows": [[self.n]]})()


def test_a_partition_a_lightweight_delete_masked_expects_the_rows_a_read_returns() -> None:
    # The parts store the deleted key's row until a merge; the stream reads none of it,
    # so the parts' stored count is not what the target receives.
    src = _Counting(0)
    masked = Partition("all", "x", 1, 10, masked=True)
    assert move_ch.readable_rows(src, "loom", "signing_keys", masked, "all") == 0
    assert src.sent == [
        ("SELECT count() FROM `loom`.`signing_keys` WHERE _partition_id = {p:String}", {"p": "all"})
    ]
    assert move_ch.readable_rows(_Counting(3), "loom", "t", masked, None) == 3
    plain = _Counting(99)
    assert move_ch.readable_rows(plain, "loom", "t", Partition("all", "x", 4, 10), "all") == 4
    assert plain.sent == []


class _Unhashed:
    """A source whose hash read raises `error` and whose count() answers 7."""

    def __init__(self, error: str) -> None:
        self.error = error

    def query(self, sql: str, parameters: dict[str, Any], settings: Any = None) -> Any:
        if "count()," in sql:
            raise RuntimeError(self.error)
        return _Rows([[7]])


def test_a_partition_whose_hash_takes_a_type_it_cannot_read_is_counted_alone() -> None:
    """Only ILLEGAL_TYPE_OF_ARGUMENT (43) leaves a partition counted without its hash: a
    code that starts with 43 is another error, raised as it is."""
    t = _table("t", ("k", "UInt64", ""))
    illegal = "Code: 43. DB::Exception: Illegal type (ILLEGAL_TYPE_OF_ARGUMENT)"
    counted = move_ch.tally(_Unhashed(illegal), "loom", t, "all", hashed=True)
    assert counted == move_ch.Tally(7, None)
    busy = "Code: 439. DB::Exception: Cannot schedule a task (CANNOT_SCHEDULE_TASK)"
    with pytest.raises(RuntimeError, match="Code: 439"):
        move_ch.tally(_Unhashed(busy), "loom", t, "all", hashed=True)


class _Rows:
    def __init__(self, rows: list[list[Any]]) -> None:
        self.result_rows = rows


class _Views:
    """A store's `system.tables` as `move_ch.telemetry_database` reads it: the refresh views
    named `sli_minute_refresh`, each with the ledger it folds."""

    def __init__(self, views: dict[str, str]) -> None:
        self.views = views

    def query(self, sql: str, parameters: Any = None, **_: Any) -> _Rows:
        assert "system.tables" in sql and parameters == {"v": "sli_minute_refresh"}
        return _Rows(
            [
                [db, f"CREATE MATERIALIZED VIEW {db}.sli_minute_refresh ... FROM {ledger} WHERE"]
                for db, ledger in self.views.items()
            ]
        )


@pytest.mark.parametrize(
    ("views", "database", "found"),
    [
        ({"loom_telemetry": "loom.agent_events"}, "loom", "loom_telemetry"),
        # Two schemas on one service, each with its own roll-up: a name that ends in
        # another's is not it.
        ({"loom_telemetry": "loom.agent_events", "b_t": "b.agent_events"}, "b", "b_t"),
        ({"t": "myloom.agent_events"}, "loom", None),
        ({"t": "loom.agent_events_v2"}, "loom", None),
        ({"t": "`team-a`.agent_events"}, "team-a", "t"),
        ({}, "loom", None),
    ],
)
def test_the_sli_roll_up_s_database_is_the_one_whose_view_folds_the_schema_s_ledger(
    views: dict[str, str], database: str, found: str | None
) -> None:
    assert move_ch.telemetry_database(_Views(views), database) == found


def test_two_sli_roll_ups_folding_one_ledger_refuse_and_name_both() -> None:
    views = _Views({"t2": "loom.agent_events", "t1": "loom.agent_events", "b_t": "b.agent_events"})
    with pytest.raises(move_ch.MoveRefused, match=r"of t1, t2 all fold loom's ledger"):
        move_ch.telemetry_database(views, "loom")


_ONE = {"t": "loom.agent_events"}
_TWO = {"t1": "loom.agent_events", "t2": "loom.agent_events"}


@pytest.mark.parametrize(
    ("there", "here", "refused"),
    [
        (_ONE, {}, "this deployment holds no SLI roll-up beside loom"),
        (_TWO, _ONE, "of t1, t2 all fold loom's ledger"),
        (_ONE, _TWO, "of t1, t2 all fold loom's ledger"),
        ({}, _TWO, "of t1, t2 all fold loom's ledger"),
        ({}, {}, None),
        ({}, _ONE, None),
        (_ONE, _ONE, None),
    ],
)
def test_an_absorb_refuses_an_sli_roll_up_it_has_nowhere_to_take_before_any_copy(
    there: dict[str, str], here: dict[str, str], refused: str | None
) -> None:
    from server.cli import instance_absorb as ia

    if refused is None:
        ia._check_roll_ups(_Views(there), "loom", _Views(here), "loom")
        return
    with pytest.raises(ia.AbsorbRefused, match=refused):
        ia._check_roll_ups(_Views(there), "loom", _Views(here), "loom")


class _Statements:
    """A driver that keeps the statements it was sent."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def query(self, sql: str, **_: Any) -> _Rows:
        self.sent.append(sql)
        return _Rows([])


@pytest.mark.parametrize("schema", ["loom", "team_b"])
def test_a_client_of_the_sli_roll_up_s_database_names_the_schema_s_records(schema: str) -> None:
    """The copy of the roll-up's database records in the schema's `move_partitions`: on a
    client of that database the `loom` alias still names the schema's."""
    driver = _Statements()
    endpoint = move_ch.Endpoint("x", schema, lambda: driver, "server")
    move_ch.recorded(move_ch.connect(move_ch.in_database(endpoint, "telemetry_b")), schema, "m")
    move_ch.connect(move_ch.in_database(endpoint, "telemetry_b")).query("SELECT 1 FROM loom.t")
    assert f"`{schema}`.move_partitions" in driver.sent[0]
    assert driver.sent[1] == f"SELECT 1 FROM {schema}.t"


class _Store:
    """A ClickHouse holding tables of rows in one partition each, read by the copy's
    statements: the part set, the tallies, and a stream that hands the target the rows the
    source holds as it is read."""

    def __init__(self, tables: dict[str, list[tuple[Any, ...]]]) -> None:
        self.tables = tables
        self.parts: dict[str, list[str]] = {t: [f"all_1_1_0_{t}"] for t in tables}
        self.sent: list[str] = []
        self.tallied: list[str] = []
        self.inserts: list[tuple[str, list[list[Any]]]] = []
        self.on_parts: list[Any] = []  # callables run as the part set is read, one a read
        self.feed: Any = None  # the source the target's insert reads, as it streams

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Rows:
        if "FROM system.parts" in sql:
            if self.on_parts:
                self.on_parts.pop(0)()
            t = parameters["t"]
            if not self.tables.get(t):
                return _Rows([])
            return _Rows([["all", self.parts[t], len(self.tables[t]), 10, 0, 1]])
        table = re.search(r"FROM `loom`\.`([^`]+)`", sql)
        assert table is not None, sql
        rows = self.tables.get(table.group(1), [])
        self.tallied.append(table.group(1))
        if sql.startswith("SELECT count(), "):
            return _Rows([[len(rows), sum(hash(r) & 0xFFFF for r in rows)]])
        return _Rows([[len(rows)]])

    def command(self, sql: str, parameters: Any = None, settings: Any = None) -> None:
        self.sent.append(sql)
        if sql.startswith("TRUNCATE TABLE"):
            self.tables[sql.split(".")[-1].strip("`")] = []

    def raw_stream(self, sql: str, **_: Any) -> Any:
        return type("S", (), {"read": lambda self, n: b"", "close": lambda self: None})()

    def raw_insert(self, *, table: str, insert_block: Any, **_: Any) -> Any:
        list(insert_block)
        rows = list(self.feed.tables["t"])
        self.tables[table.split(".")[-1].strip("`")] = rows
        return type("Summary", (), {"written_rows": len(rows)})()

    def insert(self, table: str, rows: list[list[Any]], **_: Any) -> None:
        self.inserts.append((table, rows))


def _copy_one(src: _Store, dst: _Store) -> move_ch.TableReport:
    table = Table("t", "MergeTree", (Column("a", "UInt64", ""),), "tuple()")
    clients = type("C", (), {"source": src, "target": dst})()
    dst.feed = src
    tr = move_ch.TableReport("t")
    options = move_ch.CopyOptions("m1", "r1")
    move_ch._copy_partition(
        clients, _endpoint("src"), _endpoint("dst"), table, "all", "_move_r1_t", options, tr
    )
    return tr


def test_a_copy_is_checked_in_staging_and_the_target_s_partition_is_not_read_back() -> None:
    # The target's own refreshable view appends to its table on its schedule, so a read of
    # the target's partition after the replace may hold more than the copy.
    src = _Store({"t": [(1,), (2,), (3,)]})
    dst = _Store({"t": [(9,)] * 5})
    tr = _copy_one(src, dst)
    assert "t" not in dst.tallied
    assert dst.tallied == ["_move_r1_t"]
    assert any("REPLACE PARTITION ID {p:String} FROM `loom`.`_move_r1_t`" in s for s in dst.sent)
    [(_, [record])] = dst.inserts
    read = move_ch.partitions(src, "loom", "t")["all"].parts
    assert record[:5] == ["m1", "t", "all", read, 3]
    assert (tr.partitions, tr.rows) == (1, 3)


def test_a_source_that_changed_while_it_was_read_and_checked_is_read_again() -> None:
    src = _Store({"t": [(1,), (2,)]})
    dst = _Store({"t": []})

    def appended() -> None:
        # A view of the source folds what it took last, after the stream and the check.
        src.tables["t"].append((3,))
        src.parts["t"] = ["all_1_2_1"]

    src.on_parts = [lambda: None, appended]
    tr = _copy_one(src, dst)
    assert sum(s.startswith("TRUNCATE TABLE") for s in dst.sent) == 2
    [(_, [record])] = dst.inserts
    assert record[4] == 3 and tr.rows == 3


def test_a_staging_copy_that_differs_from_the_source_is_refused_before_the_replace() -> None:
    src = _Store({"t": [(1,), (2,)]})
    dst = _Store({"t": []})

    class Short(_Store):
        def raw_insert(self, *, table: str, insert_block: Any, **_: Any) -> Any:
            list(insert_block)
            self.tables[table.split(".")[-1].strip("`")] = [(1,), (7,)]
            return type("Summary", (), {"written_rows": 2})()

    short = Short({"t": []})
    with pytest.raises(RuntimeError, match="the copy holds 2 rows"):
        _copy_one(src, short)
    assert not any("REPLACE PARTITION" in s for s in short.sent)
    assert short.inserts == [] and dst.inserts == []


def test_a_lite_store_s_running_refreshes_finish_then_every_view_stops() -> None:
    class Engine:
        def __init__(self) -> None:
            self.sent: list[str] = []

        def query(self, sql: str, **_: Any) -> _Rows:
            assert "system.view_refreshes" in sql
            return _Rows([["loom", "agent_cost_rollup_refresh"], ["loom_telemetry", "sli"]])

        def command(self, sql: str, **_: Any) -> None:
            self.sent.append(sql)
            if "agent_cost_rollup_refresh" in sql:
                raise RuntimeError("Code: 1001. the previous refresh failed")

    engine = Engine()
    move_ch.hold_views(engine)
    assert engine.sent == [
        "SYSTEM WAIT VIEW `loom`.`agent_cost_rollup_refresh`",
        "SYSTEM WAIT VIEW `loom_telemetry`.`sli`",
        "SYSTEM STOP VIEWS",
    ]


def test_the_lite_endpoint_holds_the_store_s_views_before_it_hands_out_a_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import chdb

    held: list[Any] = []
    client = object()
    monkeypatch.setattr(chdb, "sync_client", lambda **_: client)
    monkeypatch.setattr(move_ch, "hold_views", held.append)
    assert move_ch.lite_endpoint("/data/lite").driver() is client
    assert held == [client]


class _Refreshes:
    """A stopped server whose views fold what its processes took last after `lagging`
    reads of its refreshes."""

    def __init__(self, lagging: list[list[str]], fail: bool = False) -> None:
        self.lagging = lagging
        self.fail = fail
        self.sent: list[Any] = []

    def query(self, sql: str, parameters: Any = None, **_: Any) -> _Rows:
        if self.fail:
            raise RuntimeError("Code: 497. Not enough privileges")
        self.sent.append((sql, parameters))
        return _Rows([[v] for v in (self.lagging.pop(0) if self.lagging else [])])


def test_a_last_pass_waits_until_the_source_s_roll_ups_fold_what_it_took_last() -> None:
    client = _Refreshes([["agent_cost_rollup_refresh"], ["a"]])
    said: list[str] = []
    slept: list[float] = []
    behind = move_ch.settle_roll_ups(client, "loom", said.append, sleep=slept.append)
    assert behind == [] and len(slept) == 2
    assert said == [
        "  waiting for the source's roll-ups to fold its last rows: agent_cost_rollup_refresh"
    ]
    sql, params = client.sent[0]
    assert "APPEND TO" in sql and "max(heartbeat_at) FROM `loom`.instances" in sql
    assert params == {"dbs": ["loom"], "lag": move_ch.FOLD_LAG_S, "beat": 0}
    # The SLI roll-up's view is waited for beside the schema's, and a last beat in the
    # source's Postgres bounds the wait as one in its ClickHouse does.
    client = _Refreshes([])
    move_ch.settle_roll_ups(
        client, "loom", said.append, telemetry="loom_telemetry", beat_ms=1_700_000_000_000
    )
    assert "last_success_time < fromUnixTimestamp64Milli({beat:Int64})" in client.sent[0][0]
    assert client.sent[0][1] == {
        "dbs": ["loom", "loom_telemetry"],
        "lag": move_ch.FOLD_LAG_S,
        "beat": 1_700_000_000_000,
    }


def test_a_source_s_roll_ups_still_behind_at_the_deadline_are_named_and_the_copy_goes_on() -> None:
    client = _Refreshes([["v"]] * 3)
    assert move_ch.settle_roll_ups(client, "loom", lambda _: None, timeout_s=0) == ["v"]
    said: list[str] = []
    assert move_ch.settle_roll_ups(_Refreshes([], fail=True), "loom", said.append) == []
    assert said[0].startswith("  the source's view refreshes could not be read")


class _Ledger:
    """A stopped server whose ledger's newest row was taken at `newest` (ms) and whose
    ledger roll-ups read the (mark, floor) pairs of `marks`, one read after another, the
    last again."""

    def __init__(self, newest: int, marks: list[dict[str, tuple[int, int]]]) -> None:
        self.newest = newest
        self.marks = marks
        self.sent: list[Any] = []

    def query(self, sql: str, parameters: Any = None, **_: Any) -> _Rows:
        self.sent.append((sql, parameters))
        if "max(ingested_at)" in sql:
            return _Rows([[self.newest]])
        marks = self.marks.pop(0) if len(self.marks) > 1 else self.marks[0]
        return _Rows([[ms for pair in marks.values() for ms in pair]])


class _Clock:
    """Monotonic time that moves only as the wait sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


_HOUR = 3_600_000
_MINUTE = 60_000
_COST, _SPEND, _SLI = (
    "agent_cost_rollup_refresh",
    "agent_spend_hourly_refresh",
    "sli_minute_refresh",
)


def _marks(
    cost: int, spend: int, sli: int, floors: tuple[int, int] = (0, 0)
) -> dict[str, tuple[int, int]]:
    """Each view's mark, and the spend and SLI floors (the cost roll-up has none)."""
    return {_COST: (cost, 0), _SPEND: (spend, floors[0]), _SLI: (sli, floors[1])}


def _settle(client: _Ledger, timeout_s: float, **kw: Any) -> tuple[list[str], _Clock, list[str]]:
    clock, said = _Clock(), []
    behind = move_ch.settle_ledger(
        client,
        "loom",
        said.append,
        telemetry="loom_telemetry",
        timeout_s=timeout_s,
        sleep=clock.sleep,
        clock=lambda: clock.now,
        **kw,
    )
    return behind, clock, said


def test_a_last_pass_waits_while_the_ledger_roll_ups_gain_on_the_newest_row() -> None:
    """A refresh folds an hour of rows at most: a view three hours behind takes three,
    each moving the deadline on, and the wait names how far each view trails."""
    newest = 100 * _HOUR
    client = _Ledger(
        newest,
        [
            _marks(newest - 3 * _HOUR, newest, newest - _HOUR),
            _marks(newest - 2 * _HOUR, newest + _MINUTE, newest),
            _marks(newest - _HOUR, newest + 2 * _MINUTE, newest + _MINUTE),
            _marks(newest, newest + 3 * _MINUTE, newest + 2 * _MINUTE),
        ],
    )
    behind, clock, said = _settle(client, 4)
    assert behind == [] and len(clock.slept) == 3
    assert said == [
        "  waiting for the source's ledger roll-ups to fold its last rows: "
        "agent_cost_rollup_refresh (3h 0m behind), sli_minute_refresh (1h 0m behind)"
    ]
    # The newest row is looked for past the lowest mark only, once: the source is stopped.
    newest_reads = [p for sql, p in client.sent if "max(ingested_at)" in sql]
    assert newest_reads == [{"floor": newest - 3 * _HOUR}]
    marks_sql = client.sent[0][0]
    assert "`loom`.agent_cost_rollup_daily" in marks_sql
    assert "`loom_telemetry`.sli_minute" in marks_sql


def test_a_ledger_roll_up_that_stops_gaining_is_named_once_the_wait_runs_out() -> None:
    """The views that caught up write a higher mark each refresh, which is no gain of the
    one still behind: once it stops gaining, the wait runs out."""
    newest = 100 * _HOUR
    reads = [
        _marks(newest - _HOUR + min(i, 39) * _MINUTE, newest + i * _MINUTE, newest + i * _MINUTE)
        for i in range(200)
    ]
    behind, clock, said = _settle(_Ledger(newest, reads), 60)
    assert behind == [_COST]
    # Each gain moved the deadline on: 39 reads gained, then a minute without a gain.
    assert len(clock.slept) == 39 + 60 / move_ch._SETTLE_POLL_S
    # A line a minute while it waits.
    assert said[1:] and all(line.startswith("  still folding: agent_cost") for line in said[1:])
    assert len(said) - 1 == int(clock.now // 60)


def test_a_stalled_roll_up_below_its_floor_runs_the_wait_out_as_the_floor_rises() -> None:
    """A floor rises with the clock, so the spend roll-up's mark, read under it, rises at
    every read while its refresh writes none: only the mark a refresh writes is a gain."""
    newest = 100 * _HOUR
    floor = newest - 25 * _HOUR
    reads = [
        _marks(newest, 0, newest, floors=(floor + i * 5_000, newest - 31 * 24 * _HOUR))
        for i in range(100)
    ]
    behind, clock, _ = _settle(_Ledger(newest, reads), 60)
    assert behind == [_SPEND]
    assert len(clock.slept) == 60 / move_ch._SETTLE_POLL_S


def test_the_ledger_wait_ends_when_the_pass_is_stopped() -> None:
    newest = 100 * _HOUR
    stops = iter([False, False, True])
    behind, clock, _ = _settle(
        _Ledger(newest, [_marks(newest - _HOUR, newest, newest)]), 600, stop=lambda: next(stops)
    )
    assert behind == [_COST] and len(clock.slept) == 2


def test_a_source_without_an_sli_roll_up_waits_on_the_schema_s_ledger_roll_ups_alone() -> None:
    client = _Ledger(0, [{_COST: (5, 0), _SPEND: (5, 0)}])
    assert move_ch.settle_ledger(client, "loom", lambda _: None) == []
    assert "sli_minute" not in client.sent[0][0]
    assert set(move_ch.ledger_marks("loom", None)) == {_COST, _SPEND}


def _landing() -> Any:
    from server.cli import instance_absorb as ia

    source = move_ch.server_endpoint(ServerAddress("h", 8123, "loom", "", False, "team_a"))
    checked = ia._Checked(
        ("src", source), ("dst", source), None, "d", ["acme"],
        ia._Telemetry("team_a_telemetry", "loom_telemetry"),
    )  # fmt: skip
    return ia._Landing(checked, ["acme"], "absorb:d:*", None, None)  # type: ignore[arg-type]


def test_an_absorb_refuses_a_last_pass_whose_ledger_roll_ups_stay_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import instance_absorb as ia

    seen: list[Any] = []

    def settle(client: Any, db: str, say: Any, *, telemetry: str | None, stop: Any) -> list[str]:
        seen.append((client, db, telemetry, stop()))
        return [_COST]

    monkeypatch.setattr(move_ch, "settle_ledger", settle)
    monkeypatch.setattr(move_ch, "settle_roll_ups", lambda *a, **k: seen.append("roll-ups") or [])
    with pytest.raises(ia.AbsorbRefused, match="agent_cost_rollup_refresh have not folded"):
        _landing()._settle(lambda _: None, lambda: False)
    assert seen == [("src", "team_a", "team_a_telemetry", False)]


def test_an_absorb_stopped_while_it_waits_for_the_roll_ups_ends_to_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import instance_absorb as ia

    monkeypatch.setattr(move_ch, "settle_ledger", lambda *a, **k: [_COST])
    with pytest.raises(ia.AbsorbRefused, match="stopped part way; run it again to resume"):
        _landing()._settle(lambda _: None, lambda: True)


# ---- the Postgres copy -------------------------------------------------------------------


def _pg_tables() -> set[str]:
    text = "\n".join(p.read_text() for p in PG_MIGRATIONS_DIR.glob("*.sql"))
    return set(re.findall(r"CREATE (?:UNLOGGED )?TABLE (?:IF NOT EXISTS )?loom\.(\w+)", text))


def test_the_roll_up_wait_follows_the_appending_views_lag_and_schedule() -> None:
    """`FOLD_LAG_S` is the widest lag an appending view of the schema or of the SLI
    roll-up's database leaves to a later refresh, and `SETTLE_S` covers it and one refresh:
    a migration that widens a lag or slows a schedule fails here, as the last pass would
    stop waiting too soon."""
    lags: list[int] = []
    schedules: set[str] = set()
    views: set[str] = set()
    for stmt in re.split(r";\s*\n", schema_text()):
        m = re.search(
            r"CREATE MATERIALIZED VIEW (?:IF NOT EXISTS )?(loom(?:_telemetry)?\.\S+)\s+"
            r"REFRESH (EVERY [^\n]*?) APPEND TO",
            stmt,
        )
        if m:
            views.add(m.group(1))
            schedules.add(m.group(2))
            lags += [int(n) for n in re.findall(r"toIntervalSecond\((\d+)\)", stmt)]
    assert "loom_telemetry.sli_minute_refresh" in views
    assert lags and max(lags) == move_ch.FOLD_LAG_S
    assert schedules == {"EVERY 1 MINUTE"}
    assert move_ch.SETTLE_S >= move_ch.FOLD_LAG_S + 60


def test_every_postgres_table_left_out_exists() -> None:
    pg_tables = _pg_tables()
    assert not set(move_pg.NOT_COPIED) - pg_tables - {"pg_migrations"}
    assert not set(move_pg.CELL_TABLES) - pg_tables


def test_a_referenced_table_is_copied_in_an_earlier_round() -> None:
    refs = {"deliveries": {"revisions"}, "items": {"ledger"}, "parts": {"jobs"}}
    rounds = move_pg.levels(["deliveries", "revisions", "items", "ledger", "jobs", "parts"], refs)
    assert rounds == [["jobs", "ledger", "revisions"], ["deliveries", "items", "parts"]]


def test_a_reference_to_a_table_not_copied_orders_nothing() -> None:
    assert move_pg.levels(["a"], {"a": {"leases"}}) == [["a"]]


def test_a_foreign_key_cycle_is_refused() -> None:
    with pytest.raises(MoveRefused, match="cycle"):
        move_pg.levels(["a", "b"], {"a": {"b"}, "b": {"a"}})


def test_the_postgres_schemas_must_hold_the_same_columns() -> None:
    def t(name: str, *cols: str) -> move_pg.PgTable:
        return move_pg.PgTable(name, False, cols, False)

    source: dict[str, Any] = {
        "a": t("a", "x", "y"),
        "b": t("b", "x"),
        "leases": t("leases", "k"),
        "cell_first": t("cell_first", "k"),
    }
    problems = move_pg.check_columns(source, {"a": t("a", "x")})
    assert problems == [
        "a: columns differ (source only ['y'], target only [])",
        "b: not on the target (migrate it to this build)",
    ]


# ---- the records each store keeps --------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[list[Any]], list[str]]] = []

    def insert(
        self, table: str, rows: list[list[Any]], *, column_names: list[str], **_: Any
    ) -> None:
        self.inserts.append((table, rows, column_names))


def _columns(table: str) -> list[str]:
    return re.findall(r"^    `(\w+)` ", ddl(table), re.M)


def test_a_move_record_writes_every_column_of_loom_deployment_moves() -> None:
    client = _Recorder()
    source, target = _side(dm.LITE), _side(dm.POSTGRES, "b", pg="postgres://u:secret@db/loom")
    started = dm.datetime.now(dm.UTC)
    dm._write_move(
        client,
        "loom",
        move_id="m1",
        role="target",
        source=source,
        target=target,
        state="copying",
        started=started,
    )
    [(table, [row], names)] = client.inserts
    assert table == "loom.deployment_moves"
    assert names == _columns("deployment_moves")
    written = dict(zip(names, row, strict=True))
    assert (written["move_id"], written["role"], written["state"]) == ("m1", "target", "copying")
    assert (written["from_shape"], written["to_shape"]) == (dm.LITE, dm.POSTGRES)
    assert written["started_at"] == started and "secret" not in written["target"]


@pytest.mark.parametrize(
    ("database", "options", "name"),
    [
        ("loom", move_ch.CopyOptions("m1", "r"), "memory"),
        # The SLI roll-up's database is recorded in the schema's records, under its alias.
        (
            "telemetry_b",
            move_ch.CopyOptions("m1", "r", records="loom", alias="loom_telemetry"),
            "loom_telemetry.memory",
        ),
    ],
)
def test_a_copied_partition_record_writes_every_column_of_loom_move_partitions(
    database: str, options: move_ch.CopyOptions, name: str
) -> None:
    client = _Recorder()
    part = Partition("202612", "abc", 7, 100)
    target = move_ch.Endpoint("x", database, lambda: None, "server")
    move_ch._record(client, target, options, "memory", part, move_ch.Tally(7, 42))
    [(table, [row], names)] = client.inserts
    assert table == "loom.move_partitions"
    assert names == _columns("move_partitions")
    assert dict(zip(names, row[:-1], strict=False)) == {
        "move_id": "m1",
        "table_name": name,
        "partition_id": "202612",
        "source_parts": "abc",
        "rows": 7,
        "checksum": 42,
    }


class _MoveStore:
    """A store's `loom.deployment_moves`: what the move and the release read, and what
    they write, kept in order."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = [dict(_MOVE_ROW, **r) for r in rows]
        self.inserts: list[dict[str, Any]] = []
        self.insert_settings: list[dict[str, Any] | None] = []

    def query(self, sql: str, parameters: Any = None) -> Any:
        from server.identity.store.deployment_moves import MOVE_COLUMNS

        found = [r for r in self.rows if r["role"] == "source" and r["state"] == "moved"]
        assert "role = 'source' AND state = 'moved'" in sql
        return type("R", (), {"result_rows": [tuple(r[c] for c in MOVE_COLUMNS) for r in found]})

    def insert(
        self,
        table: str,
        rows: list[list[Any]],
        *,
        column_names: list[str],
        settings: dict[str, Any] | None = None,
    ) -> None:
        self.inserts.extend(dict(zip(column_names, r, strict=True)) for r in rows)
        self.insert_settings.append(settings)


_MOVE_ROW = {
    "move_id": "m1",
    "source": "",
    "target": "ClickHouse https://default@new:8443/loom",
    "from_shape": dm.CLICKHOUSE,
    "to_shape": dm.CLICKHOUSE,
    "started_at": dm.datetime(2000, 1, 1, tzinfo=dm.UTC),
    "updated_at": dm.datetime(2000, 1, 1, tzinfo=dm.UTC),
    "actor": "process:cli:op",
}


def _stores(
    monkeypatch: pytest.MonkeyPatch, source: dm.Side, there: _MoveStore, here: _MoveStore
) -> None:
    by_host = {source.clickhouse.describe: there}
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: by_host.get(ep.describe, here))
    monkeypatch.setattr(dm, "_moves", lambda client, database: [dict(r) for r in client.rows])
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: None)


class _Reached(Exception):
    """The run got past the source's checks to the target's."""


def _reach(monkeypatch: pytest.MonkeyPatch, target: dm.Side) -> None:
    """Name `target`, and stop the run where the checks of the target begin."""

    def reached(source: Any, named: Any) -> None:
        raise _Reached

    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    monkeypatch.setattr(dm, "check_direction", reached)


class _Records(_MoveStore):
    """A store whose move rows and authority record the move writes and reads back, one
    row per (move, role) and the last authority record, as `FINAL` reads them."""

    def __init__(self, *rows: dict[str, Any], authority: dict[str, Any] | None = None) -> None:
        super().__init__(*rows)
        self.authority = authority
        self.commands: list[tuple[str, Any, Any]] = []

    def insert(
        self,
        table: str,
        rows: list[list[Any]],
        *,
        column_names: list[str],
        settings: dict[str, Any] | None = None,
    ) -> None:
        super().insert(table, rows, column_names=column_names, settings=settings)
        for r in rows:
            row = dict(zip(column_names, r, strict=True))
            if table.endswith("storage_authority"):
                self.authority = row
                continue
            key = (row["move_id"], row["role"])
            self.rows = [x for x in self.rows if (x["move_id"], x["role"]) != key] + [row]

    marks = 0  # rows of `loom.authority_copy`

    def query(self, sql: str, parameters: Any = None) -> Any:
        if "max(epoch)" in sql:
            return SimpleNamespace(result_rows=[[(self.authority or {}).get("epoch")]])
        if "authority_copy" in sql:
            return SimpleNamespace(result_rows=[[self.marks]])
        return super().query(sql, parameters)

    def command(self, sql: str, parameters: Any = None, settings: Any = None) -> None:
        self.commands.append((sql, parameters, settings))
        self.rows = [r for r in self.rows if r["move_id"] not in parameters["m"]]


class _TargetTables:
    """A target ClickHouse's read of its content tables in `system.tables`: their row
    counts, or the error the read raises."""

    def __init__(self, rows: list[tuple[str, int]], error: Exception | None = None) -> None:
        self.rows, self.error = rows, error

    def query(self, sql: str, parameters: Any = None) -> Any:
        assert "system.tables" in sql
        if self.error is not None:
            raise self.error
        assert parameters["names"] == list(dm._CONTENT)
        return SimpleNamespace(result_rows=self.rows)


def _held_rows(held: dict[str, int]) -> Callable[[str, tuple[str, ...]], Awaitable[dict[str, int]]]:
    async def read(dsn: str, tables: tuple[str, ...]) -> dict[str, int]:
        assert dsn == "postgres://target"
        assert tables == dm._PG_CONTENT
        return held

    return read


@pytest.mark.parametrize(
    ("rows", "refusal"),
    [
        (
            [("memory", 5), ("namespaces", 0)],
            "the target ClickHouse holds another deployment ({'memory': 5})",
        ),
        ([("memory", 0)], ""),
    ],
    ids=["holds-memory", "empty"],
)
def test_a_move_refuses_a_target_clickhouse_that_holds_another_deployment(
    rows: list[tuple[str, int]], refusal: str
) -> None:
    """The copy replaces partitions and empties tables on the target ClickHouse, so one
    whose content tables hold rows is another deployment's, refused before anything is
    written; an empty table there holds none."""
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    steps = dm.steps_for(source, target)
    assert steps.copy_clickhouse and not steps.copy_postgres
    if refusal:
        with pytest.raises(MoveRefused, match=re.escape(refusal)):
            dm._check_targets(_TargetTables(rows), target, steps)
    else:
        dm._check_targets(_TargetTables(rows), target, steps)


@pytest.mark.parametrize(
    ("held", "refused"), [({"orgs": 1}, True), ({}, False)], ids=["orgs", "empty"]
)
def test_a_move_refuses_a_target_postgres_that_holds_another_deployment(
    held: dict[str, int], refused: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A switch to Postgres fills the target Postgres: one that holds an org, memory or
    a document head is another deployment's."""
    monkeypatch.setattr(dm.move_pg, "held_rows", _held_rows(held))
    source = _side(dm.CLICKHOUSE, "a")
    target = _side(dm.POSTGRES, "a", pg="postgres://target")
    steps = dm.steps_for(source, target)
    assert steps.switch_authority and not steps.copy_clickhouse
    if refused:
        with pytest.raises(
            MoveRefused,
            match=re.escape("the target Postgres holds another deployment ({'orgs': 1})"),
        ):
            dm._check_targets(object(), target, steps)
    else:
        dm._check_targets(object(), target, steps)


def test_a_move_whose_read_of_the_target_fails_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of the target's content tables that fails ends the run before the target is
    prepared, the move recorded or a row copied: the target may hold another deployment."""
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    failed = ConnectionResetError("the read of system.tables was cut off")
    by_host = {
        source.clickhouse.describe: _Views(_ONE),
        target.clickhouse.describe: _TargetTables([], failed),
    }
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: by_host[ep.describe])
    monkeypatch.setattr(dm, "_moves", lambda client, database: [])
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: None)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    monkeypatch.setattr(dm, "check_version", lambda side: None)
    monkeypatch.setattr(dm, "check_no_absorb", lambda side: None)
    monkeypatch.setattr(dm, "_check_stopped", lambda side: None)
    done: list[str] = []
    monkeypatch.setattr(dm, "_prepare_targets", lambda *a: done.append("prepared"))
    monkeypatch.setattr(dm, "_write_move", lambda *a, **k: done.append("recorded"))
    monkeypatch.setattr(dm, "_copy_clickhouse", lambda *a: done.append("copied"))
    args = type("Args", (), {"apply": True, "allow_live": False, "forget_deleted_orgs": False})()
    with pytest.raises(ConnectionResetError):
        dm._move(args)
    assert done == []


def test_a_move_refuses_a_source_whose_sli_roll_up_is_ambiguous_before_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    views = _Views(_TWO)
    by_host = {source.clickhouse.describe: views}
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: by_host.get(ep.describe, _MoveStore()))
    monkeypatch.setattr(dm, "_moves", lambda client, database: [])
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: None)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    monkeypatch.setattr(dm, "check_version", lambda side: None)
    monkeypatch.setattr(dm, "check_no_absorb", lambda side: None)
    monkeypatch.setattr(dm, "_check_targets", lambda *a: None)
    monkeypatch.setattr(dm, "_check_stopped", lambda side: None)
    prepared: list[Any] = []
    monkeypatch.setattr(dm, "_prepare_targets", lambda *a: prepared.append(a))
    args = type("Args", (), {"apply": True, "allow_live": False, "forget_deleted_orgs": False})()
    with pytest.raises(MoveRefused, match="of t1, t2 all fold loom's ledger"):
        dm._move(args)
    assert prepared == []


def test_a_move_refuses_a_target_whose_sli_roll_up_is_ambiguous_before_the_first_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target's migrations ran first, so its roll-ups are read once they did: before
    the move's record or any row is written there."""
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    by_host = {source.clickhouse.describe: _Views(_ONE), target.clickhouse.describe: _Views(_TWO)}
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: by_host[ep.describe])
    monkeypatch.setattr(dm, "_moves", lambda client, database: [])
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: None)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    monkeypatch.setattr(dm, "check_version", lambda side: None)
    monkeypatch.setattr(dm, "check_no_absorb", lambda side: None)
    monkeypatch.setattr(dm, "_check_targets", lambda *a: None)
    monkeypatch.setattr(dm, "_check_stopped", lambda side: None)
    done: list[str] = []
    monkeypatch.setattr(dm, "_prepare_targets", lambda *a: done.append("prepared"))
    monkeypatch.setattr(dm, "_write_move", lambda *a, **k: done.append("recorded"))
    monkeypatch.setattr(dm, "_copy_clickhouse", lambda *a: done.append("copied"))
    args = type("Args", (), {"apply": True, "allow_live": False, "forget_deleted_orgs": False})()
    with pytest.raises(MoveRefused, match="of t1, t2 all fold loom's ledger"):
        dm._move(args)
    assert done == ["prepared"]


def test_a_move_s_plan_marks_an_ambiguous_sli_roll_up_as_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: _Views(_TWO))
    monkeypatch.setattr(dm.move_ch, "inventory", lambda client, db: {})
    monkeypatch.setattr(dm, "_source_size", lambda client, db, names: (0, 0))
    args = type("Args", (), {"apply": False, "allow_live": False})()
    dm._print_plan(source, target, dm.steps_for(source, target), args)
    out = capsys.readouterr().out
    assert (
        "    3. ✗ copy every ClickHouse table: the SLI roll-ups of t1, t2 all fold loom's "
        "ledger: drop `sli_minute_refresh` in each database LOOM_CH_TELEMETRY_DATABASE does "
        "not name; --apply refuses"
    ) in out
    assert "could not be read" not in out


def test_a_pre_copy_plan_lists_only_what_the_pre_copy_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--allow-live` stops after the ClickHouse copy: its plan names no Postgres copy, no
    authority switch and no first boot step, which the run without it takes."""

    def unread(ep: Any) -> Any:
        raise OSError("down")

    monkeypatch.setattr(dm.move_ch, "connect", unread)
    live = type("Args", (), {"apply": False, "allow_live": True})()
    for source, target in [
        (_side(dm.CLICKHOUSE, "a"), _side(dm.POSTGRES, "b", "postgres://t")),
        (_side(dm.POSTGRES, "a", "postgres://s"), _side(dm.POSTGRES, "b", "postgres://t")),
    ]:
        dm._print_plan(source, target, dm.steps_for(source, target), live)
        out = capsys.readouterr().out
        assert out.splitlines()[1:] == [
            "    1. prepare the target ClickHouse: loom ch-setup and this build's migrations",
            "    2. copy every ClickHouse table (the source could not be read: down)",
            "    3. prepare the target Postgres: this build's migrations",
            "    4. stop: a pre-copy pass, which the run without --allow-live completes",
        ]


def test_a_move_that_keeps_the_clickhouse_refuses_a_pre_copy_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move to Postgres on the deployment's own ClickHouse copies no ClickHouse table, so
    `--allow-live` would record a pass that copied nothing: it refuses before the plan."""
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.POSTGRES, "a", "postgres://t")
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    monkeypatch.setattr(dm, "check_not_moved_away", lambda side: None)
    monkeypatch.setattr(dm, "check_unfinished", lambda source, target: None)
    monkeypatch.setattr(dm, "check_version", lambda side: None)
    monkeypatch.setattr(dm, "check_no_absorb", lambda side: None)
    monkeypatch.setattr(dm, "check_directory_settled", lambda side, **kw: None)
    args = type("Args", (), {"apply": False, "allow_live": True, "forget_deleted_orgs": False})()
    with pytest.raises(MoveRefused, match="this move keeps the ClickHouse"):
        dm._move(args)


def test_the_settings_after_a_move_clear_the_source_s_second_compute(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`LOOM_CH_ANALYST_HOST` names a compute on the source's storage: after a move to
    another ClickHouse the settings say to clear it, and on the same ClickHouse they keep
    it."""
    monkeypatch.setattr(settings, "ch_analyst_host", "compute-2.source")
    source = _side(dm.CLICKHOUSE, "a")
    for target, named in [
        (_side(dm.CLICKHOUSE, "b"), True),
        (_side(dm.POSTGRES, "a", "pg"), False),
    ]:
        dm._print_next(source, target, dm.steps_for(source, target))
        line = "  LOOM_CH_ANALYST_HOST=<empty, or a second compute on the target's storage>"
        assert (line in capsys.readouterr().out.splitlines()) is named


def test_the_settings_after_a_move_name_the_sealing_root(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stored credential opens only under the sealing root it was sealed under, so the
    settings after a move name the source's: Lite's root secret when Lite sealed under it
    (auth off and no sealing root, where Lite's child runs with one equal to it), a key
    manager's wrapped root, or none when the source had none, and its previous sealing
    root when it has one."""
    target = _side(dm.CLICKHOUSE, "b")
    root = "r" * 40
    monkeypatch.setattr(settings, "jwt_secret", root)
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    cases = [
        (dm.LITE, root, "  LOOM_SEALING_SECRET=<the same value as LOOM_JWT_SECRET, which"),
        (dm.LITE, "s" * 40, "  LOOM_SEALING_SECRET=<the same sealing root as the source>"),
        (dm.CLICKHOUSE, "s" * 40, "  LOOM_SEALING_SECRET=<the same sealing root as the source>"),
        (dm.CLICKHOUSE, "", None),
    ]
    for shape, sealing, line in cases:
        monkeypatch.setattr(settings, "sealing_secret", sealing)
        source = _side(shape, "a") if shape != dm.LITE else _side(dm.LITE)
        dm._print_next(source, target, dm.steps_for(source, target))
        named = [x for x in capsys.readouterr().out.splitlines() if "LOOM_SEALING" in x]
        assert [x.startswith(line) for x in named] == ([True] if line else []), (shape, named)
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "wrapped")
    dm._print_next(
        _side(dm.CLICKHOUSE, "a"), target, dm.steps_for(_side(dm.CLICKHOUSE, "a"), target)
    )
    out = capsys.readouterr().out
    assert "  LOOM_SEALING_KMS_KEY=<the same as the source's>" in out
    assert "  LOOM_SEALING_KMS_COMMAND=<the same as the source's>" in out
    # A source mid-reseal holds values only its previous sealing root opens.
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    monkeypatch.setattr(settings, "sealing_secret", "s" * 40)
    monkeypatch.setattr(settings, "sealing_secret_previous", "p" * 40)
    dm._print_next(
        _side(dm.CLICKHOUSE, "a"), target, dm.steps_for(_side(dm.CLICKHOUSE, "a"), target)
    )
    assert "  LOOM_SEALING_SECRET_PREVIOUS=<the same as the source's>" in capsys.readouterr().out


def test_the_settings_after_a_move_name_the_release_the_source_takes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A moved source refuses to serve its copy: the release named after a move from a Lite
    directory runs under Lite, with the Lite package's command and the `loom` CLI's, on that
    directory; after a server's under its own settings."""
    target = _side(dm.CLICKHOUSE, "b")
    monkeypatch.setattr(settings, "chdb_path", "~/.loom/lite")
    lite = "--move --release-source"
    for source, release in (
        (_side(dm.LITE), f"`clickhouse-loom-lite {lite}` (`loom lite {lite}` with the `loom` CLI)"),
        (_side(dm.CLICKHOUSE, "a"), "`loom deployment move --release-source`"),
    ):
        dm._print_next(source, target, dm.steps_for(source, target))
        assert f"{release} lets it serve again" in capsys.readouterr().out
    # A directory other than the default, which a release without `--path` would miss.
    data = tmp_path / "team lite"
    monkeypatch.setattr(settings, "chdb_path", str(data))
    dm._print_next(_side(dm.LITE), target, dm.steps_for(_side(dm.LITE), target))
    path = shlex.quote(str(data.resolve()))
    pathed = f"--move --path {path} --release-source"
    assert f"`clickhouse-loom-lite {pathed}` (`loom lite {pathed}`" in capsys.readouterr().out
    assert lite_command.lite_flags("~/.loom/lite") == ""


def test_a_lite_directory_moved_without_its_settings_is_named_in_the_lite_move(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`loom deployment move` refuses a Lite source run outside Loom Lite, whose settings and
    root secret are in the directory, and names the Lite move of that directory, `--path`
    included, which a directory set in a settings file needs: `loom lite` reads `--path`."""
    data = tmp_path / "team lite"
    monkeypatch.setattr(settings, "chdb_path", str(data))
    monkeypatch.setattr(dm, "source_side", lambda: _side(dm.LITE))
    monkeypatch.setattr(type(settings), "jwt_secret_is_dev_default", lambda self: True)
    monkeypatch.delenv(dm.PG_DSN_ENV, raising=False)
    path = f"--move --path {shlex.quote(str(data.resolve()))}"
    # A move that names a target Postgres is named as the Lite move to ClickHouse and
    # Postgres, which it asked for.
    for dsn, to in (
        (None, "--to-clickhouse URL"),
        ("postgres://pg/loom", "--to-clickhouse URL --to-postgres DSN"),
    ):
        with pytest.raises(dm.MoveRefused) as refused:
            dm._sides(argparse.Namespace(to_postgres=dsn))
        move = f"{path} {to}"
        assert f"with `clickhouse-loom-lite {move}` (`loom lite {move}` with the `loom` CLI)" in (
            str(refused.value)
        )


def test_a_lite_directory_on_windows_is_named_in_double_quotes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """cmd.exe passes single quotes through as part of an argument, so on Windows a
    directory with a space in its name is named in double quotes."""
    data = tmp_path / "team lite"
    monkeypatch.setattr(lite_command.sys, "platform", "win32")
    assert lite_command.lite_flags(str(data)) == f' --path "{data}"'


@pytest.mark.parametrize("fenced", [None, "copying"], ids=["missing", "still-copying"])
def test_a_rerun_after_the_target_recorded_the_move_writes_the_source_s_record_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fenced: str | None
) -> None:
    """The target recorded the move and the source's fence did not follow: the source's
    row is missing, or the `copying` row the move wrote first. Fails when a source row
    that is no fence counts as one."""
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    ours = {"source": source.describe(), "target": target.describe()}
    there = _MoveStore(*([{"role": "source", "state": fenced, **ours}] if fenced else []))
    here = _MoveStore({"role": "target", "state": "moved", **ours})
    _stores(monkeypatch, source, there, here)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    monkeypatch.setattr(dm, "check_version", lambda side: None)
    monkeypatch.setattr(dm, "check_no_absorb", lambda side: None)
    args = type("Args", (), {"apply": True, "allow_live": False, "forget_deleted_orgs": False})()
    assert dm._move(args) == 0
    (fence,) = there.inserts
    assert (fence["move_id"], fence["role"], fence["state"]) == ("m1", "source", "moved")
    assert here.inserts == []  # nothing copied again: the target refuses another deployment
    assert "the source's record is written now" in capsys.readouterr().out


def test_a_source_released_or_fenced_since_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    here = _MoveStore({"role": "target", "state": "moved", "source": source.describe()})
    for state in ("moved", "released"):
        _stores(monkeypatch, source, _MoveStore({"role": "source", "state": state}), here)
        assert dm._unfenced(here, target, source) is None


def test_a_release_keeps_where_the_move_went_and_when(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _side(dm.CLICKHOUSE, "a")
    there = _MoveStore({"role": "source", "state": "moved", "source": source.describe()})
    _stores(monkeypatch, source, there, _MoveStore())
    monkeypatch.setattr(dm, "source_side", lambda: source)
    assert dm._release_source() == 0
    assert "(it moved to ClickHouse https://default@new:8443/loom)" in capsys.readouterr().out
    (released,) = there.inserts
    assert released["state"] == "released"
    # Written before it says so: the next boot reads the row.
    assert there.insert_settings == [{"async_insert": 0}]
    for kept in ("move_id", "target", "from_shape", "to_shape", "started_at"):
        assert released[kept] == there.rows[0][kept]
    assert released["updated_at"] > there.rows[0]["updated_at"]
    # An absorb's fence: the release names the deployment that took the orgs, and what
    # follows by whether this deployment holds them back (`moved_away.orgs_held`).
    fence = {"move_id": "absorb:team-dep:*", "role": "source", "state": "moved"}
    _stores(monkeypatch, source, _MoveStore(fence), _MoveStore())
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    assert dm._release_source() == 0
    out = capsys.readouterr().out
    assert "but not the orgs absorbed into the deployment on ClickHouse https://default@new" in out
    assert "suspended here: delete them with org.delete to reuse these stores" in out
    assert "servers run with auth off serve those orgs too" in out
    assert "it moved to" not in out
    _stores(monkeypatch, source, _MoveStore(fence), _MoveStore())
    monkeypatch.setattr(org_registry, "gates_locally", lambda: False)
    assert dm._release_source() == 0
    unheld = capsys.readouterr().out
    assert "that deployment must no longer serve them" in unheld
    # The absorb suspended them here: only these settings say they serve.
    assert "Those orgs serve only under these settings (auth off, or the Postgres" in unheld
    # A Postgres authority absorb suspended nothing, whatever this process is set to.
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    postgres = {**fence, "from_shape": dm.POSTGRES}
    _stores(monkeypatch, source, _MoveStore(postgres), _MoveStore())
    assert dm._release_source() == 0
    out = capsys.readouterr().out
    assert "that deployment must no longer serve them" in out and "auth" not in out


@pytest.mark.parametrize("shape", [dm.CLICKHOUSE, dm.LITE])
def test_a_move_refuses_stores_a_move_or_an_absorb_left_behind(
    monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """Stores a finished move or an absorb fenced refuse a move as they refuse a boot,
    naming where the deployment went and the release, before the target is read: no
    process of them beats, so the check that the source stopped passes, and a second move
    would land another copy that serves. Stores released since move. Fails when `_sides`
    does not read the source's record."""

    class TargetRead(Exception):
        pass

    def target(args: Any, src: Any) -> Any:
        raise TargetRead

    source = _side(shape)
    at = dm.datetime(2030, 1, 2, 3, 4, 5)  # naive UTC, as the client reads a DateTime64
    there = _MoveStore({"role": "source", "state": "moved", "updated_at": at})
    _stores(monkeypatch, source, there, _MoveStore())
    monkeypatch.setattr(type(settings), "jwt_secret_is_dev_default", lambda self: False)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", target)
    release = (
        moved_away.lite_release(settings.chdb_path) if shape == dm.LITE else moved_away.RELEASE
    )
    with pytest.raises(dm.MoveRefused) as refused:
        dm._sides(argparse.Namespace(to_postgres=None))
    assert str(refused.value) == moved_away.refusal(
        "m1", _MOVE_ROW["target"], at, release, held=False
    )
    assert "new:8443/loom at 2030-01-02T03:04:05.000Z: these stores hold" in str(refused.value)
    # An absorb that took every org fenced them: the refusal names who serves the orgs,
    # and when a release keeps one deployment serving each, by whether this deployment
    # holds them back (`moved_away.orgs_held`).
    there.rows[0]["move_id"] = "absorb:team-dep:acme"
    with pytest.raises(dm.MoveRefused, match=r"^this deployment's orgs were absorbed into"):
        dm._sides(argparse.Namespace(to_postgres=None))
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    with pytest.raises(dm.MoveRefused, match=r"suspended in this deployment's directory"):
        dm._sides(argparse.Namespace(to_postgres=None))
    monkeypatch.setattr(org_registry, "gates_locally", lambda: False)
    with pytest.raises(dm.MoveRefused, match=r"Nothing here holds those orgs back"):
        dm._sides(argparse.Namespace(to_postgres=None))
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    there.rows[0]["from_shape"] = dm.POSTGRES
    with pytest.raises(dm.MoveRefused, match=r"Nothing here holds those orgs back"):
        dm._sides(argparse.Namespace(to_postgres=None))
    there.rows[0]["state"] = "released"
    with pytest.raises(TargetRead):
        dm._sides(argparse.Namespace(to_postgres=None))


def test_a_move_to_the_postgres_authority_reads_the_source_s_directory_before_it_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_sides` refuses a move that switches the authority while the source's own org
    directory holds an org that is not active, before anything is copied, as the switch it
    runs would: an org an absorb gave away would serve again, and a deleted org's tokens
    would until the operator says they are revoked. A move that keeps the authority reads
    no directory and refuses `--forget-deleted-orgs`, which answers the switch alone."""
    read: list[str] = []
    rows = [("initech", "suspended")]

    class Directory:
        def query(self, sql: str, parameters: Any = None) -> Any:
            read.append(sql)
            return SimpleNamespace(result_rows=rows)

    source = _side(dm.CLICKHOUSE, "a")
    monkeypatch.setattr(dm, "source_side", lambda: source)
    for name in (
        "check_not_moved_away",
        "check_unfinished",
        "check_direction",
        "check_version",
        "check_no_absorb",
    ):
        monkeypatch.setattr(dm, name, lambda *a: None)
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: Directory())
    args = argparse.Namespace(to_postgres=None, allow_live=False, forget_deleted_orgs=False)
    up = _side(dm.POSTGRES, "b", "postgresql://pg/loom")
    monkeypatch.setattr(dm, "target_side", lambda a, src: up)
    with pytest.raises(MoveRefused) as refused:
        dm._sides(args)
    assert str(refused.value).startswith(
        "this deployment's org directory holds initech (suspended), which the Postgres "
        "authority does not read"
    )
    assert str(refused.value).endswith("then move")
    assert read == [authority_switch.UNSETTLED_ORGS.format(database="`loom`")]
    # A deleted org's tokens would serve again: the move waits for the operator's word.
    rows[:] = [("gone", "deleted")]
    with pytest.raises(MoveRefused, match=r"then move with --forget-deleted-orgs$"):
        dm._sides(args)
    dm._sides(argparse.Namespace(**{**vars(args), "forget_deleted_orgs": True}))
    read.clear()
    across = _side(dm.CLICKHOUSE, "b")
    monkeypatch.setattr(dm, "target_side", lambda a, src: across)
    dm._sides(args)
    with pytest.raises(MoveRefused, match="which this move does not run"):
        dm._sides(argparse.Namespace(**{**vars(args), "forget_deleted_orgs": True}))
    assert read == []


def test_a_move_refuses_a_postgres_a_move_of_the_postgres_alone_left_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move of the Postgres alone records the next epoch in the ClickHouse both share
    and fences nothing in the Postgres it leaves. Stores named with that Postgres refuse a
    move before anything of the target is read, as a boot refuses the pair: the ClickHouse
    records epoch 2, the Postgres epoch 1. So do a Postgres of another deployment, one that
    records none, a ClickHouse that records no authority under Postgres, and a record of
    another authority than the configured one. The Postgres the servers use now moves.
    Fails when `check_unfinished` reads the moves table alone."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    _stores(monkeypatch, source, _MoveStore(), _MoveStore())
    monkeypatch.setattr(dm, "source_side", lambda: source)
    _reach(monkeypatch, _side(dm.POSTGRES, "b", pg="postgresql://loom@b/loom"))
    record: dict[str, Any] | None = {"authority": "postgres", "epoch": 2, "deployment_id": "d1"}
    held: dict[str, Any] | None = {"deployment_id": "d1", "epoch": 1}
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: record)

    async def postgres(dsn: str) -> dict[str, Any] | None:
        assert dsn == source.pg_dsn
        return held

    monkeypatch.setattr(dm, "_postgres_deployment", postgres)

    def refused() -> str:
        with pytest.raises(dm.MoveRefused) as got:
            dm._sides(argparse.Namespace(to_postgres=None))
        return str(got.value)

    why = refused()
    assert why == (
        "this deployment's Postgres records deployment d1 epoch 1, its ClickHouse deployment "
        "d1 epoch 2: a move of the Postgres alone leaves the Postgres it moved from at the "
        "epoch before; name the Postgres this deployment's servers use now"
    )
    # Another deployment's Postgres is no move's leftover.
    held = {"deployment_id": "d2", "epoch": 2}
    why = refused()
    assert "Postgres records deployment d2 epoch 2" in why and "a move of" not in why
    held = None
    assert "LOOM_PG_DSN names a database that records no authority" in refused()
    held, record = {"deployment_id": "d1", "epoch": 2}, None
    assert "this ClickHouse records no Postgres authority" in refused()
    record = {"authority": "clickhouse", "epoch": 1, "deployment_id": "d1"}
    assert "this deployment's memory authority is clickhouse (epoch 1)" in refused()
    record = {"authority": "postgres", "epoch": 2, "deployment_id": "d1"}
    with pytest.raises(_Reached):
        dm._sides(argparse.Namespace(to_postgres=None))

    # A ClickHouse deployment whose record names Postgres: its memory is there.
    plain = _side(dm.CLICKHOUSE)
    _stores(monkeypatch, plain, _MoveStore(), _MoveStore())
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: record)
    monkeypatch.setattr(dm, "source_side", lambda: plain)
    assert "this deployment's memory authority is postgres (epoch 2)" in refused()


@pytest.mark.parametrize(
    ("shape", "pg", "record", "held"),
    [
        (dm.CLICKHOUSE, "", {"authority": "migrating", "epoch": 1, "deployment_id": "d1"}, None),
        (dm.CLICKHOUSE, "", {"authority": "postgres", "epoch": 1, "deployment_id": "d1"}, None),
        (
            dm.POSTGRES,
            "postgresql://loom@old/loom",
            {"authority": "postgres", "epoch": 2, "deployment_id": "d1"},
            {"deployment_id": "d1", "epoch": 1},
        ),
    ],
    ids=["switch-frozen", "switch-done", "postgres-next-epoch"],
)
def test_a_move_that_keeps_its_clickhouse_resumes_past_the_record_it_wrote(
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    pg: str,
    record: dict[str, Any],
    held: dict[str, Any] | None,
) -> None:
    """A move that keeps the ClickHouse and stopped part way already wrote the record it
    moves to there, beside its target row of this source: a switch to Postgres frozen or
    done before its first boot steps, a move of the Postgres alone once the next epoch is
    in ClickHouse. Its rerun naming its target reaches the target, which resumes the move;
    once the move finished, the same record refuses. Fails when `check_unfinished` reads
    the record while a move of this source to the named target is unfinished."""
    source = _side(shape, pg=pg)
    began = _side(dm.POSTGRES, pg="postgresql://loom@b/loom")
    store = _MoveStore(
        {
            "role": "target",
            "source": source.describe(),
            "target": began.describe(),
            "state": "copying",
        }
    )
    _stores(monkeypatch, source, store, store)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    _reach(monkeypatch, began)
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: record)

    async def postgres(dsn: str) -> dict[str, Any] | None:
        return held

    monkeypatch.setattr(dm, "_postgres_deployment", postgres)
    with pytest.raises(_Reached):
        dm._sides(argparse.Namespace(to_postgres=None))
    store.rows[0]["state"] = "moved"
    with pytest.raises(dm.MoveRefused):
        dm._sides(argparse.Namespace(to_postgres=None))


def test_a_move_to_another_clickhouse_compares_the_source_s_records_on_its_rerun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move to another ClickHouse writes on the source only its own row, which records
    nothing of the authority: its rerun compares the source's records as a first run
    does, and a Postgres a move of the Postgres alone left behind is refused. Fails when
    any unfinished move of this source skips the comparison."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    began = _side(dm.POSTGRES, "y", pg="postgresql://loom@b/loom")
    store = _MoveStore(
        {
            "role": "source",
            "source": source.describe(),
            "target": began.describe(),
            "state": "copying",
        }
    )
    _stores(monkeypatch, source, store, _MoveStore())
    monkeypatch.setattr(dm, "source_side", lambda: source)
    _reach(monkeypatch, began)
    record = {"authority": "postgres", "epoch": 2, "deployment_id": "d1"}
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: record)

    async def postgres(dsn: str) -> dict[str, Any] | None:
        return {"deployment_id": "d1", "epoch": 1}

    monkeypatch.setattr(dm, "_postgres_deployment", postgres)
    with pytest.raises(MoveRefused, match="a move of the Postgres alone leaves the Postgres"):
        dm._sides(argparse.Namespace(to_postgres=None))
    record["epoch"] = 1
    with pytest.raises(_Reached):
        dm._sides(argparse.Namespace(to_postgres=None))


_OLD = "postgresql://loom@old/loom"


@pytest.mark.parametrize(
    ("source", "began", "named", "role"),
    [
        (
            _side(dm.CLICKHOUSE),
            _side(dm.POSTGRES, pg="postgresql://loom@b/loom"),
            _side(dm.POSTGRES, pg="postgresql://loom@c/loom"),
            "target",
        ),
        (
            _side(dm.POSTGRES, pg=_OLD),
            _side(dm.POSTGRES, pg="postgresql://loom@b/loom"),
            _side(dm.POSTGRES, pg="postgresql://loom@c/loom"),
            "target",
        ),
        (
            _side(dm.POSTGRES, pg=_OLD),
            _side(dm.POSTGRES, pg="postgresql://loom@b/loom"),
            _side(dm.POSTGRES, "y", pg="postgresql://loom@c/loom"),
            "target",
        ),
        (_side(dm.CLICKHOUSE), _side(dm.CLICKHOUSE, "y"), _side(dm.CLICKHOUSE, "z"), "source"),
        (_side(dm.LITE), _side(dm.CLICKHOUSE, "y"), _side(dm.CLICKHOUSE, "z"), "source"),
    ],
    ids=[
        "switch-other-postgres",
        "postgres-alone-other-postgres",
        "postgres-alone-other-clickhouse",
        "copy-other-clickhouse",
        "lite-other-clickhouse",
    ],
)
def test_a_run_naming_another_target_than_the_unfinished_move_is_refused(
    monkeypatch: pytest.MonkeyPatch, source: dm.Side, began: dm.Side, named: dm.Side, role: str
) -> None:
    """A move that stopped part way is recorded on the source's ClickHouse: its target's
    row when it keeps that ClickHouse, else the source's row, written before anything of
    the target. A run naming another target is refused, from the source's records alone,
    whatever ClickHouse it names: the move may have written the record it moves to, and
    its target may serve. The refusal names the abandon. The target the move began with
    goes on, and neither run takes the other's move for its own (`_resumed`, `_move_id`);
    a run cut off between the source's row and the target's goes on under the source's.
    Fails when the unfinished move is matched by its source alone, or read on the named
    target's ClickHouse."""
    store = _MoveStore(
        {
            "role": role,
            "source": source.describe(),
            "target": began.describe(),
            "state": "copying",
        }
    )
    elsewhere = _MoveStore()
    _stores(monkeypatch, source, store, elsewhere)
    monkeypatch.setattr(type(settings), "jwt_secret_is_dev_default", lambda self: False)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    _reach(monkeypatch, named)
    with pytest.raises(MoveRefused) as refused:
        dm._sides(argparse.Namespace(to_postgres=None))
    abandon = (
        lite_command.named(
            lite_command.lite_move(
                lite_command.lite_flags(settings.chdb_path), " --abandon --apply"
            )
        )
        if source.shape == dm.LITE
        else "`loom deployment move --abandon --apply`"
    )
    assert str(refused.value) == (
        f"a move of this deployment to {began.describe()} stopped part way: run it again "
        f"naming that target, which resumes it, or abandon it with {abandon}"
    )
    there = store if role == "target" else elsewhere
    assert dm._resumed(there, named, source) is None
    assert dm._move_id(named, source) != "m1"
    _reach(monkeypatch, began)
    with pytest.raises(_Reached):
        dm._sides(argparse.Namespace(to_postgres=None))
    assert dm._resumed(there, began, source) == ("m1" if role == "target" else None)
    assert dm._move_id(began, source) == "m1"


@pytest.mark.parametrize(
    ("stores", "postgres", "left", "taken"),
    [
        (1, 1, 1, False),
        (2, 1, 1, False),
        (2, 2, 1, True),
        (2, 2, None, False),
        (None, 1, 1, False),
        (2, None, 1, False),
    ],
    ids=["copied", "clickhouse-only", "both", "source-unrecorded", "no-record", "no-postgres"],
)
def test_the_moves_epoch_is_taken_once_both_targets_hold_it_and_the_source_does_not(
    monkeypatch: pytest.MonkeyPatch,
    stores: int | None,
    postgres: int | None,
    left: int | None,
    taken: bool,
) -> None:
    """The copy brings the source's authority record, so the two targets agree before the
    epoch moves too: only a target ClickHouse and Postgres at one epoch that the source's
    Postgres does not record show `_next_epoch` ran. A source that records none tells
    nothing."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    target = _side(dm.POSTGRES, pg="postgresql://loom@b/loom")

    def at(epoch: int | None) -> dict[str, Any] | None:
        return None if epoch is None else {"deployment_id": "d1", "epoch": epoch}

    record = at(stores)
    monkeypatch.setattr(
        dm, "_recorded_authority", lambda c, db: record and {**record, "authority": "postgres"}
    )

    async def held(dsn: str) -> dict[str, Any] | None:
        return {target.pg_dsn: at(postgres), source.pg_dsn: at(left)}[dsn]

    monkeypatch.setattr(dm, "_postgres_deployment", held)
    assert dm._epoch_taken(object(), source, target, at(postgres)) is taken


def _resume_stores(
    monkeypatch: pytest.MonkeyPatch, source: dm.Side, target: dm.Side
) -> tuple[_Records, _Records, dict[str, Any], list[Any]]:
    """The source's and target's stores of a move that copies both ClickHouse and Postgres,
    with what each records: the copies bring the source's authority record, `_next_epoch`
    gives the targets the next epoch, and every step run is listed. Each check of what
    either store records runs on them."""
    there = _Records(authority={"authority": "postgres", "epoch": 1, "deployment_id": "d1"})
    here = _Records()
    pg: dict[str, Any] = {
        source.pg_dsn: {"deployment_id": "d1", "epoch": 1},
        target.pg_dsn: None,
        "stop": "",
        "live": [],
    }
    ran: list[Any] = []
    stores = {source.clickhouse.describe: there, target.clickhouse.describe: here}
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: stores[ep.describe])
    monkeypatch.setattr(dm, "_moves", lambda client, database: [dict(r) for r in client.rows])
    monkeypatch.setattr(dm, "_recorded_authority", lambda c, db: c.authority and dict(c.authority))

    async def held(dsn: str) -> dict[str, Any] | None:
        return pg[dsn] and dict(pg[dsn])

    monkeypatch.setattr(dm, "_postgres_deployment", held)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    for name in (
        "check_version",
        "check_no_absorb",
        "check_directory_settled",
        "_check_stopped",
        "_check_targets",
    ):
        monkeypatch.setattr(dm, name, lambda *a, **kw: None)
    monkeypatch.setattr(dm, "_prepare_targets", lambda *a: None)
    monkeypatch.setattr(dm, "_print_next", lambda *a: None)
    monkeypatch.setattr(dm.move_ch, "telemetry_database", lambda client, database: None)

    def step(name: str) -> None:
        ran.append(name)
        if pg["stop"] == name:
            raise MoveRefused(f"stopped at {name}")

    def copy_clickhouse(*a: Any) -> None:
        step("copy clickhouse")
        here.authority = dict(there.authority or {})

    def copy_postgres(src: str, dst: str, **kw: Any) -> Any:
        step("copy postgres")
        pg[dst] = dict(pg[src])
        return SimpleNamespace(tables=[], rows=0, bytes=0, seconds=0.0, sequences=0)

    async def next_epoch(dsn: str, ch_epoch: int) -> tuple[str, int]:
        return pg[dsn]["deployment_id"], max(pg[dsn]["epoch"], ch_epoch) + 1

    async def set_epoch(dsn: str, epoch: int) -> None:
        pg[dsn]["epoch"] = epoch

    monkeypatch.setattr(dm, "_copy_clickhouse", copy_clickhouse)
    monkeypatch.setattr(dm.move_pg, "copy_all", copy_postgres)
    monkeypatch.setattr(dm.move_pg, "next_epoch_async", next_epoch)
    monkeypatch.setattr(dm.move_pg, "set_epoch_async", set_epoch)
    monkeypatch.setattr(dm, "_run", lambda argv, env, what: step(argv[0]))
    monkeypatch.setattr(dm.move_ch, "live_processes", lambda c, db, w: list(pg["live"]))
    monkeypatch.setattr(dm, "_on_postgres", lambda side, work: list(pg["live"]))
    return there, here, pg, ran


def _states(store: _Records) -> dict[str, str]:
    return {r["role"]: r["state"] for r in store.rows}


_ARGS = SimpleNamespace(
    apply=True, allow_live=False, parallel=4, verify="hash", forget_deleted_orgs=False
)


def test_a_move_stopped_after_its_epoch_resumes_copying_nothing_into_its_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move of both stores that stopped after `_next_epoch` left both targets at the
    next epoch, which the source's Postgres does not record: the targets are the
    deployment's, servers named with them start and beat there, and may write. A rerun
    naming them copies neither ClickHouse nor Postgres again, which would put the source's
    rows and authority record back over theirs, whatever beats there: it runs the first
    boot steps and the records. Fails when a resume copies whatever the targets record, or
    when it copies the ClickHouse before it reads them."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    target = _side(dm.POSTGRES, "b", pg="postgresql://loom@b/loom")
    there, here, pg, ran = _resume_stores(monkeypatch, source, target)
    pg["stop"] = "migrate"
    with pytest.raises(MoveRefused, match="stopped at migrate"):
        dm._move(_ARGS)  # type: ignore[arg-type]
    assert ran == ["copy clickhouse", "copy postgres", "migrate"]
    assert (here.authority or {})["epoch"] == pg[target.pg_dsn]["epoch"] == 2
    assert pg[source.pg_dsn]["epoch"] == 1
    assert _states(there) == {"source": "copying"}
    assert _states(here) == {"target": "copying"}
    ran.clear()
    pg["stop"], pg["live"] = "", [("h1", "server", "abc")]
    assert dm._move(_ARGS) == 0  # type: ignore[arg-type]
    assert ran == ["migrate"]
    assert _states(there) == {"source": "moved"}
    assert _states(here) == {"target": "moved"}


def test_a_move_stopped_before_its_epoch_copies_again_once_nothing_serves_its_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the epoch the copies brought the source's records, so servers named with the
    targets could start: a rerun copies into them again only while no process beats on
    either, and refuses before the first row otherwise. Fails when the stop check of the
    targets follows the ClickHouse copy."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    target = _side(dm.POSTGRES, "b", pg="postgresql://loom@b/loom")
    _, here, pg, ran = _resume_stores(monkeypatch, source, target)
    pg["stop"] = "copy postgres"
    with pytest.raises(MoveRefused, match="stopped at copy postgres"):
        dm._move(_ARGS)  # type: ignore[arg-type]
    ran.clear()
    pg["stop"], pg["live"] = "", [("h1", "server", "abc")]
    with pytest.raises(MoveRefused, match=r"^processes serve from the target.*h1 \(server"):
        dm._move(_ARGS)  # type: ignore[arg-type]
    assert ran == []
    pg["live"] = []
    assert dm._move(_ARGS) == 0  # type: ignore[arg-type]
    assert ran == ["copy clickhouse", "copy postgres", "migrate"]
    assert _states(here) == {"target": "moved"}


@pytest.mark.parametrize(
    ("held", "why"),
    [
        (
            {"deployment_id": "d2", "epoch": 1},
            "the target Postgres records deployment d2, and this deployment is d1: the move "
            "copies over no other deployment's",
        ),
        (
            ConnectionRefusedError(),
            "the move's target Postgres cannot be read (ConnectionRefusedError): bring it "
            "back, or abandon the move with `loom deployment move --abandon --apply`",
        ),
    ],
    ids=["another-deployment", "unreadable"],
)
def test_a_resume_refuses_a_target_postgres_of_another_deployment_or_out_of_reach(
    monkeypatch: pytest.MonkeyPatch, held: Any, why: str
) -> None:
    """A resume skips the check that the target holds no other deployment, and the record
    names the target Postgres by its address alone: one that records another deployment is
    refused before anything is copied into it, and one that cannot be read names the
    abandon. Fails when a resume copies into a target Postgres it did not read."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    target = _side(dm.POSTGRES, "b", pg="postgresql://loom@b/loom")
    _, _, pg, ran = _resume_stores(monkeypatch, source, target)
    pg["stop"] = "copy postgres"
    with pytest.raises(MoveRefused):
        dm._move(_ARGS)  # type: ignore[arg-type]
    ran.clear()
    pg["stop"] = ""

    async def other(dsn: str) -> dict[str, Any] | None:
        if dsn == source.pg_dsn:
            return {"deployment_id": "d1", "epoch": 1}
        if isinstance(held, Exception):
            raise held
        return dict(held)

    monkeypatch.setattr(dm, "_postgres_deployment", other)
    with pytest.raises(MoveRefused) as refused:
        dm._move(_ARGS)  # type: ignore[arg-type]
    assert str(refused.value) == why
    assert ran == []


@pytest.mark.parametrize(
    ("authority", "taken"),
    [(None, False), ("clickhouse", False), ("migrating", True), ("postgres", True)],
)
def test_a_switch_begun_on_the_target_clickhouse_takes_the_move_over(
    monkeypatch: pytest.MonkeyPatch, authority: str | None, taken: bool
) -> None:
    """A move to another ClickHouse and Postgres switches the target ClickHouse after its
    copy: once it records `migrating` or `postgres`, a resume copies the ClickHouse no more,
    which would bring the source's ClickHouse record back. A switch that keeps the
    ClickHouse copies none, and the switch resumes itself."""
    record = authority and {"authority": authority, "epoch": 2, "deployment_id": "d1"}
    monkeypatch.setattr(dm, "_recorded_authority", lambda client, database: record)
    source, target = _side(dm.CLICKHOUSE), _side(dm.POSTGRES, "b", pg="postgresql://b/loom")
    copied = dm.Steps(copy_clickhouse=True, copy_postgres=False, switch_authority=True)
    assert dm._taken_over(object(), source, target, copied, None) is taken
    kept = dm.Steps(copy_clickhouse=False, copy_postgres=False, switch_authority=True)
    assert dm._taken_over(object(), source, target, kept, None) is False


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql:///loom",
        "postgresql://?dbname=loom",
        "host=pg dbname=loom",
        "postgresql://loom@pg",
        "postgresql://loom@pg/?dbname=loom",
        "postgresql://loom@pg/loom?service=main",
        "postgresql://loom@pg:abc/loom",
        "postgresql://loom@[::1/loom",
    ],
    ids=[
        "no-host",
        "query-only",
        "key-value",
        "no-database",
        "empty-path",
        "service",
        "port-not-a-number",
        "bracket-unclosed",
    ],
)
def test_a_target_postgres_named_without_its_host_or_database_is_refused(dsn: str) -> None:
    """The move's records name a target Postgres by `host:port/database`, which tells a
    resume from a run into another database: a target DSN whose host or database the URL
    does not name is refused (asyncpg takes an empty path's database from the user, not
    from `dbname`), as is one that reads the rest from a service file, and one whose port
    or host does not parse, without a traceback. A local socket is named in the query."""
    source = _side(dm.CLICKHOUSE)
    named = argparse.Namespace(to_clickhouse=None, to_postgres=dsn)
    with pytest.raises(MoveRefused, match="name the target Postgres by a URL with its host"):
        dm.target_side(named, source)
    sides = [
        dm.target_side(
            argparse.Namespace(to_clickhouse=None, to_postgres=f"postgresql:///{db}?host=/run/pg"),
            source,
        )
        for db in ("loom_a", "loom_b")
    ]
    assert [s.describe().split(" + ")[1] for s in sides] == [
        "Postgres /run/pg:5432/loom_a",
        "Postgres /run/pg:5432/loom_b",
    ]


@pytest.mark.parametrize("pgport", ["5432,5433", "abc"], ids=["two-ports-one-host", "not-a-port"])
def test_a_pgport_the_driver_refuses_is_named_in_the_refusal(
    pgport: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """asyncpg reads `PGPORT` for the hosts of a URL, and refuses a value that is not a
    port or a list of another length than the hosts, even where each host gives its port:
    the refusal names it, not the URL, and the query port it offers takes its place."""
    monkeypatch.setenv("PGPORT", pgport)
    named = argparse.Namespace(to_clickhouse=None, to_postgres="postgresql://u@pg:5432/loom")
    with pytest.raises(MoveRefused, match=re.escape(f"PGPORT ({pgport}) is not a port")):
        dm.target_side(named, _side(dm.CLICKHOUSE))
    in_query = argparse.Namespace(
        to_clickhouse=None, to_postgres="postgresql:///loom?host=pg&port=5432"
    )
    side = dm.target_side(in_query, _side(dm.CLICKHOUSE))
    assert side.describe().endswith("+ Postgres pg:5432/loom")


def test_an_abandon_forgets_the_unfinished_moves_until_one_wrote_its_record_here(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A move of the Postgres alone whose target is gone stopped before its epoch: the
    abandon lists it, and with --apply deletes its row on the source's ClickHouse, after
    which a run may name another target. The row is this deployment's however its source
    was spelled when it was written (a user or host name changed since); an absorb's
    rows and finished moves are left. Once a move wrote its epoch there, the source's
    records disagree, and the abandon is refused: that move finishes with a run naming its
    target. Fails when the abandon deletes without --apply, deletes another row, matches
    the row by how the source is spelled now, or abandons a move that took the records
    over."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    began = _side(dm.POSTGRES, pg="postgresql://loom@b/loom")
    other = _side(dm.POSTGRES, pg="postgresql://loom@c/loom")
    store = _Records(
        {
            "role": "target",
            "source": "ClickHouse http://former-user@a:8123/loom + Postgres old:5432/loom",
            "target": began.describe(),
            "state": "copying",
        },
        {"move_id": "absorb:d2:acme", "role": "target", "state": "copying"},
        {"move_id": "m0", "role": "source", "state": "moved"},
        authority={"authority": "postgres", "epoch": 1, "deployment_id": "d1"},
    )
    _stores(monkeypatch, source, store, store)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "_recorded_authority", lambda c, db: dict(c.authority))
    held = {"deployment_id": "d1", "epoch": 1}

    async def postgres(dsn: str) -> dict[str, Any] | None:
        return held

    monkeypatch.setattr(dm, "_postgres_deployment", postgres)
    assert dm._abandon(False) == 0
    out = capsys.readouterr()
    assert f"the move m1 to {began.describe()}, last run 2000-01-01T00:00:00.000Z" in out.out
    assert "run again with --apply to abandon" in out.err
    assert store.commands == []
    with pytest.raises(MoveRefused, match="stopped part way"):
        dm.check_unfinished(source, other)

    store.authority = {"authority": "postgres", "epoch": 2, "deployment_id": "d1"}
    with pytest.raises(MoveRefused) as refused:
        dm._abandon(True)
    assert str(refused.value).startswith(
        f"the move to {began.describe()} already wrote the record it moves to on these "
        "stores (this deployment's Postgres records deployment d1 epoch 1"
    )
    assert str(refused.value).endswith("run it again naming that target, which finishes it")
    assert store.commands == []

    store.authority = {"authority": "postgres", "epoch": 1, "deployment_id": "d1"}
    assert dm._abandon(True) == 0
    ((sql, params, sent),) = store.commands
    assert sql == "DELETE FROM `loom`.deployment_moves WHERE move_id IN {m:Array(String)}"
    assert params == {"m": ["m1"]} and sent == {"lightweight_deletes_sync": 2}
    assert [r["move_id"] for r in store.rows] == ["absorb:d2:acme", "m0"]
    assert "✓ abandoned" in capsys.readouterr().out
    dm.check_unfinished(source, other)
    assert dm._abandon(True) == 0
    assert "nothing to abandon" in capsys.readouterr().out


def test_an_abandon_of_a_switch_refuses_while_its_copy_is_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A switch that adds Postgres beside the deployment's ClickHouse marks its copy
    before it freezes, and `loom authority switch --abort` keeps the mark: every erasure,
    redaction and purge then also updates a copy whose Postgres the abandon lets go. The
    abandon refuses while the mark stands, naming `loom authority migrate --abort`, which
    empties the copy and deletes the mark, and goes on once the mark is gone. Fails when
    an abandon of a switch reads no mark."""
    source = _side(dm.CLICKHOUSE)
    began = _side(dm.POSTGRES, pg="postgresql://loom@b/loom")
    store = _Records(
        {"role": "target", "target": began.describe(), "state": "copying"},
        authority={"authority": "clickhouse", "epoch": 3, "deployment_id": "d1"},
    )
    store.marks = 1
    _stores(monkeypatch, source, store, store)
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "_recorded_authority", lambda c, db: dict(c.authority))
    with pytest.raises(
        MoveRefused, match=r"^a switch to Postgres marked a copy .*`loom authority migrate --abort`"
    ):
        dm._abandon(True)
    assert store.commands == []
    store.marks = 0
    assert dm._abandon(True) == 0
    assert store.rows == []


def test_an_abandon_of_a_move_to_another_clickhouse_reads_no_authority_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move to another ClickHouse writes no authority record on the source, so its
    abandon does not compare the source's records: one that disagrees for another reason
    would name a rerun the same comparison refuses. Fails when every abandon reads the
    records."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    began = _side(dm.POSTGRES, "y", pg="postgresql://loom@b/loom")
    store = _Records({"role": "source", "target": began.describe(), "state": "copying"})
    _stores(monkeypatch, source, store, _Records())
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "_recorded_authority", lambda c, db: pytest.fail("records read"))
    assert dm._abandon(True) == 0
    assert store.rows == []


@pytest.mark.parametrize(
    "flags",
    [
        {"to_postgres": "postgresql://loom@b/loom"},
        {"to_clickhouse": "https://h"},
        {"allow_live": True},
        {"forget_deleted_orgs": True},
        {"release_source": True},
    ],
    ids=["to-postgres", "to-clickhouse", "allow-live", "forget-deleted-orgs", "release-source"],
)
def test_an_abandon_takes_no_target_or_other_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flags: dict[str, Any]
) -> None:
    """An abandon forgets every move of the deployment that stopped part way: a target it
    is given would be ignored, so it is refused, as Lite refuses it, before a store is
    read."""
    monkeypatch.setattr(dm, "source_side", lambda: pytest.fail("a store was read"))
    args = argparse.Namespace(
        **{
            "to_clickhouse": None,
            "to_postgres": None,
            "allow_live": False,
            "forget_deleted_orgs": False,
            "release_source": False,
            "abandon": True,
            "apply": True,
            **flags,
        }
    )
    if flags.get("release_source"):
        monkeypatch.setattr(dm, "_release_source", lambda: pytest.fail("released"))
    assert dm._cmd_move(args) == 1
    assert "--abandon goes without --to-clickhouse" in capsys.readouterr().err


@pytest.mark.parametrize(
    "flag",
    [
        {"to_clickhouse": "https://h"},
        {"to_postgres": "postgresql://loom@b/loom"},
        {"allow_live": True},
        {"forget_deleted_orgs": True},
        {"apply": True},
    ],
    ids=["to-clickhouse", "to-postgres", "allow-live", "forget-deleted-orgs", "apply"],
)
def test_a_release_takes_no_target_plan_or_switch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: dict[str, Any]
) -> None:
    """A release writes its records at once, with no target, plan or switch: a flag that
    names one would be ignored, so it is refused, as Lite refuses it, before it releases.
    `--parallel` and `--verify` keep their defaults and are not checked."""
    monkeypatch.setattr(dm, "_release_source", lambda: pytest.fail("released"))
    unset = dict.fromkeys(("to_clickhouse", "to_postgres"))
    off = dict.fromkeys(("allow_live", "forget_deleted_orgs", "apply"), False)
    args = argparse.Namespace(abandon=False, release_source=True, **{**unset, **off, **flag})
    assert dm._cmd_move(args) == 1
    assert "--release-source goes without --to-clickhouse" in capsys.readouterr().err


def test_an_abandoned_move_is_not_resumed_by_a_run_naming_its_target_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move of both stores stopped after its epoch, and was abandoned: its targets keep
    the next epoch and their own row. A run naming them again is no resume, which would
    find the targets took the move over and copy nothing, losing what the source took
    since: it is refused, naming the move whose copy the target holds. Fails when a
    resume is read from the target's row alone."""
    source = _side(dm.POSTGRES, pg="postgresql://loom@old/loom")
    target = _side(dm.POSTGRES, "b", pg="postgresql://loom@b/loom")
    there, here, pg, ran = _resume_stores(monkeypatch, source, target)
    pg["stop"] = "migrate"
    with pytest.raises(MoveRefused, match="stopped at migrate"):
        dm._move(_ARGS)  # type: ignore[arg-type]
    (moving,) = here.rows
    assert dm._abandon(True) == 0
    assert there.rows == [] and _states(here) == {"target": "copying"}
    ran.clear()
    pg["stop"] = ""
    with pytest.raises(MoveRefused) as refused:
        dm._move(_ARGS)  # type: ignore[arg-type]
    assert str(refused.value) == (
        f"the target ClickHouse holds what the move {moving['move_id']} from "
        f"{source.describe()} copied, which did not finish: an abandoned move, or another "
        "deployment's under way. Give the move an empty database"
    )
    assert ran == []


def test_a_move_whose_switch_began_on_the_target_resumes_without_a_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move of a ClickHouse deployment to another ClickHouse and Postgres switches the
    target ClickHouse after its copy. Stopped after the switch, its rerun copies the
    ClickHouse no more, which would bring the source's ClickHouse record back over the
    switch's, and runs the switch again (which answers that it is done), the first boot
    steps and the records. Fails when a resume copies the ClickHouse whatever the target
    records."""
    source = _side(dm.CLICKHOUSE)
    target = _side(dm.POSTGRES, "b", pg="postgresql://loom@b/loom")
    there, here, pg, ran = _resume_stores(monkeypatch, source, target)
    there.authority = {"authority": "clickhouse", "epoch": 1, "deployment_id": "d1"}
    switch = dm._run

    switched: list[list[str]] = []

    def run(argv: list[str], env: Any, what: str) -> None:
        if argv[0] == "authority":
            switched.append(argv)
            here.authority = {"authority": "postgres", "epoch": 3, "deployment_id": "d1"}
        switch(argv, env, what)

    monkeypatch.setattr(dm, "_run", run)
    pg["stop"] = "migrate"
    with pytest.raises(MoveRefused, match="stopped at migrate"):
        dm._move(_ARGS)  # type: ignore[arg-type]
    assert ran == ["copy clickhouse", "authority", "migrate"]
    ran.clear()
    pg["stop"] = ""
    # The operator's word that the deleted orgs' tokens are revoked reaches the switch.
    forget = SimpleNamespace(**{**vars(_ARGS), "forget_deleted_orgs": True})
    assert dm._move(forget) == 0  # type: ignore[arg-type]
    assert ran == ["authority", "migrate"]
    assert switched == [
        ["authority", "switch", "--apply"],
        ["authority", "switch", "--apply", "--forget-deleted-orgs"],
    ]
    assert (here.authority or {})["authority"] == "postgres"
    assert _states(there) == {"source": "moved"} and _states(here) == {"target": "moved"}


@pytest.mark.skipif(importlib.util.find_spec("chdb") is None, reason="chdb-core is not installed")
def test_an_abandon_deletes_the_rows_on_a_loom_lite_store(tmp_path: Path) -> None:
    """On a chDB store, as Loom Lite's abandon runs it: the lightweight delete with its
    parameter and setting removes the moves named, and leaves the others. Run in a child,
    since one process holds one chDB engine."""
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(
        """
        import sys
        from datetime import UTC, datetime
        from server.cli import deployment_move as dm, move_ch
        from server.core import chdb
        from tests.unit.schema_ddl import ddl

        chdb.sync_client(database="default").command("CREATE DATABASE IF NOT EXISTS loom")
        client = move_ch.connect(move_ch.lite_endpoint(sys.argv[1]))
        client.command(ddl("deployment_moves").rstrip(";"))
        at = datetime(2030, 1, 1, tzinfo=UTC)
        rows = [[m, "source", "a", "b", "clickhouse", "clickhouse", "copying", at, at, ""]
                for m in ("m1", "m2", "m3")]
        client.insert("loom.deployment_moves", rows, column_names=[
            "move_id", "role", "source", "target", "from_shape", "to_shape", "state",
            "started_at", "updated_at", "actor"])
        dm.forget_moves(client, "loom", ["m1", "m3"])
        left = client.query("SELECT move_id FROM loom.deployment_moves FINAL").result_rows
        print(sorted(r[0] for r in left))
        """
    )
    env = {
        **os.environ,
        "LOOM_STORAGE": "chdb",
        "LOOM_CHDB_PATH": str(tmp_path / "lite"),
        "PYTHONPATH": os.pathsep.join(sys.path),
    }
    done = subprocess.run(
        [sys.executable, "-P", "-c", script, str(tmp_path / "lite")],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "['m2']"


def test_the_recorded_authority_reads_the_record_or_none_where_the_table_is_missing() -> None:
    """The source's record is read from its own database; a store migrated before the
    table records none, and any other failure is raised."""

    class Store:
        def __init__(self, answer: list[dict[str, Any]] | Exception) -> None:
            self.answer, self.sql = answer, ""

        def query(self, sql: str) -> Any:
            self.sql = sql
            if isinstance(self.answer, Exception):
                raise self.answer
            return SimpleNamespace(named_results=lambda: iter(self.answer))

    row = {"authority": "postgres", "epoch": 3, "deployment_id": "d1"}
    store = Store([row])
    assert dm._recorded_authority(store, "team") == row
    assert "FROM `team`.storage_authority FINAL" in store.sql
    assert dm._recorded_authority(Store([]), "team") is None
    assert dm._recorded_authority(Store(Exception("Code: 60. Unknown table")), "team") is None
    with pytest.raises(Exception, match="Code: 241"):
        dm._recorded_authority(Store(Exception("Code: 241. Memory limit")), "team")


class _Moves:
    """A store's `loom.deployment_moves` as the boot's check reads it: a row, none, or a
    store migrated before the table existed."""

    def __init__(self, answer: dict[str, Any] | None | Exception) -> None:
        self.answer = answer

    async def query_one(self, sql: str) -> dict[str, Any] | None:
        assert "role = 'source' AND state = 'moved'" in sql
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_a_boot_refuses_stores_moved_away_from_and_names_where_they_went(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "ClickHouse https://default@new:8443/loom"
    moved = _Moves(
        {"move_id": "m1", "target": target, "from_shape": dm.CLICKHOUSE, "updated_at": "now"}
    )
    with pytest.raises(RuntimeError, match="moved to ClickHouse https://default@new:8443/loom"):
        asyncio.run(boot.refuse_moved_away(moved))
    # Stores an absorb of every org fenced: their orgs are served on the absorbing
    # deployment's stores, which this process is not pointed at.
    row = {"move_id": "absorb:team-dep:acme", "target": target, "updated_at": "now"}
    absorbed = _Moves({**row, "from_shape": dm.CLICKHOUSE})
    monkeypatch.setattr(org_registry, "gates_locally", lambda: True)
    refused = str(asyncio.run(moved_away.moved_refusal(absorbed)))
    assert refused.startswith(
        f"this deployment's orgs were absorbed into the deployment on {target}"
    )
    assert "Point this process" not in refused and moved_away.RELEASE in refused
    # Where this process gates orgs by its directory, the orgs are suspended here: reuse
    # deletes them here, and serving them here again waits until the other let them go.
    assert "those orgs suspended in this deployment's directory" in refused
    assert "to reuse these stores for other orgs, then delete those orgs here" in refused
    assert "(org.update, then org.delete there), then reactivate them here" in refused
    # Elsewhere nothing holds them back: with auth off, or where a Postgres authority
    # absorb suspended nothing, whatever this process is set to.
    pg_absorb = _Moves({**row, "from_shape": dm.POSTGRES})
    for gates, fenced in ((False, absorbed), (True, pg_absorb)):
        monkeypatch.setattr(org_registry, "gates_locally", lambda gates=gates: gates)
        unheld = str(asyncio.run(moved_away.moved_refusal(fenced)))
        assert f"(the Postgres authority, or auth off), so run {moved_away.RELEASE} only" in unheld
        assert "org.delete" not in unheld and "suspended" not in unheld
    # The shape the boot's read compares, which `server.core` cannot import.
    assert moved_away.POSTGRES_SHAPE == dm.POSTGRES
    # The release that lets the copy serve again: a Lite directory's runs under Lite.
    lite = moved_away.lite_release(settings.chdb_path)
    for storage, release in (("clickhouse", moved_away.RELEASE), ("chdb", lite)):
        monkeypatch.setattr(settings, "storage", storage)
        assert f"run {release} to serve" in str(asyncio.run(moved_away.moved_refusal(moved)))
    assert "`clickhouse-loom-lite --move --release-source" in lite

    # A store from before the table's migration: ClickHouse has no such table, or the
    # client's schema guard refuses the read.
    def pending(migration: str) -> SchemaPendingError:
        return SchemaPendingError(
            "loom.deployment_moves is created by pending migration",
            table="deployment_moves",
            migration=migration,
        )

    before = pending(moved_away.CREATED_BY)
    for serving in (_Moves(None), _Moves(Exception("Code: 60. Unknown table")), _Moves(before)):
        asyncio.run(boot.refuse_moved_away(serving))
    # A later file that creates the table again can be pending over a moved store: refused.
    with pytest.raises(SchemaPendingError):
        asyncio.run(moved_away.moved_refusal(_Moves(pending("999_deployment_moves_key.sql"))))
    with pytest.raises(Exception, match="Code: 241"):
        asyncio.run(moved_away.moved_refusal(_Moves(Exception("Code: 241. Memory limit"))))


def test_one_migration_creates_the_moves_table_the_boot_reads() -> None:
    """The boot takes a pending `loom.deployment_moves` for a store never moved only when
    the pending file is the one that creates it (`moved_away.CREATED_BY`). A file that
    created it again would be pending over stores that hold the table, whose boot read the
    client refuses and the check raises on: every boot over them would exit."""
    creators = [
        path.name
        for path in sorted(MIGRATIONS_DIR.glob("*.sql"))
        if "deployment_moves" in created_tables(path.name)
    ]
    assert creators == [moved_away.CREATED_BY], (
        f"{creators}: make `moved_away.moved_refusal` read a store that holds the table "
        "while a later file that creates it is pending, then list that file here"
    )


# ---- the scenario the gate seeds and verifies --------------------------------------------


class _Deployment(deployment_scenario.Api):
    """A deployment that keeps what the scenario writes in each org and namespace: a memory
    under its key with its versions, every other write as it was sent, which each listing,
    search and other read answers. A memory written in a run that read another namespace
    is kept in its namespace's derived shadow, which a keyed read of the namespace reads
    and a listing or search does not, as for a reader who holds every namespace; with
    `labels` off, as on a release without labels, it is kept in the namespace; with
    `serve_shadow` off, a keyed read does not find it there. A memory written before the
    deployment answered the caller a read or a write is refused unless it declares
    `labels`, as a bot's write that declares nothing after reading nothing is; with
    `labels` off it is kept."""

    def __init__(self) -> None:
        super().__init__("http://loom.test", "")
        self.memories: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.written: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # What each run read before a write named it, and each write after the change with
        # its run and that run's reads.
        self.read_in_run: dict[str, set[tuple[str, str]]] = {}
        self.after: list[tuple[tuple[str, str], str, set[tuple[str, str]]]] = []
        self.labels = True
        self.serve_shadow = True
        # Whether a read or a write has answered the caller, which its token's run records.
        self.answered = False
        self._ids = itertools.count(1)

    def call(self, op: str, body: dict[str, Any], *, timeout: float = 60, run: str = "") -> Any:
        if op == "memory.update_by_id":
            [row] = [r for r in self.memories.values() if r["memory_id"] == body["memory_id"]]
            row["versions"].append(body["value"])
            return {}
        scope = (body["org"], body["namespace"])
        key = (*scope, body.get("agent", ""), body.get("memory_key", ""))
        if run and op != "memory.set":
            self.read_in_run.setdefault(run, set()).add(scope)
        if op == "memory.set" and body["memory_key"].startswith("after-"):
            self.after.append((scope, run, set(self.read_in_run.get(run, ()))))
        if op in ("memory.set", "memory.pin"):
            if self.labels and not self.answered and body.get("labels") is None:
                raise deployment_scenario.ApiError(op, 422, '{"reason": "derivation_required"}')
            self.answered = True
            read = self.read_in_run.get(run, set()) if self.labels else set()
            names = sorted(n for o, n in read if (o, n) != scope)
            if names:
                key = (scope[0], f"{scope[1]}~derived", *key[2:])
            row = self.memories.setdefault(
                key, {"memory_id": f"m{next(self._ids)}", "versions": []}
            )
            row["versions"].append(body["value"])
            return {"memory_id": row["memory_id"], "input_namespaces": names}
        if op == "memory.delete":
            del self.memories[key]
            return {}
        if op in ("memory.get", "memory.history"):
            self.answered = True
            shadow = (key[0], f"{key[1]}~derived", *key[2:])
            if self.serve_shadow and key not in self.memories and shadow in self.memories:
                key = shadow
            if key not in self.memories:
                return {"found": False}
            row = self.memories[key]
            versions = row["versions"] if op == "memory.history" else row["versions"][-1:]
            return {"memory_id": row["memory_id"], "versions": versions}
        if op.endswith((".get", ".list", ".search")):
            self.answered = True
            held = [r["versions"][-1] for k, r in self.memories.items() if k[:2] == scope]
            return {"results": [*held, *self.written.get(scope, [])]}
        self.written.setdefault(scope, []).append(body)
        return {"run_id": f"r{next(self._ids)}", "task_id": f"t{next(self._ids)}"}

    def download(self, base: dict[str, str], source_uri: str) -> bytes | None:
        """The original file `knowledge.add` sent with the document."""
        for body in self.written.get((base["org"], base["namespace"]), []):
            if body.get("source_uri") == source_uri and "original_bytes_b64" in body:
                return base64.b64decode(body["original_bytes_b64"])
        return None

    def rename_org(self, old: str, new: str) -> None:
        """Every row of org `old` under org `new`, as a merge that renames the org. A merge
        reads an export, which leaves derived shadows out."""
        self.memories = {
            (new if k[0] == old else k[0], *k[1:]): r
            for k, r in self.memories.items()
            if not (k[0] == old and k[1].endswith("~derived"))
        }
        self.written = {(new if k[0] == old else k[0], k[1]): r for k, r in self.written.items()}


def _seeded(
    namespaces: tuple[str, ...] = ("team",), label_from: str = ""
) -> tuple[_Deployment, dict[str, Any]]:
    deployment = _Deployment()
    expected = deployment_scenario.seed(
        deployment,
        org="acme",
        tag="a",
        namespaces=list(namespaces),
        owner="owner@example.com",
        label_from=label_from,
    )
    return deployment, expected


def _answering(monkeypatch: pytest.MonkeyPatch, status: int, detail: object) -> list[str]:
    """Every request the scenario sends is answered `status` with `detail`; returns the ops."""
    import io
    import urllib.error

    sent: list[str] = []

    def urlopen(req: Any, timeout: float = 60) -> Any:
        sent.append(req.full_url.rsplit("/", 1)[-1])
        body = io.BytesIO(json.dumps({"detail": detail}).encode())
        raise urllib.error.HTTPError(req.full_url, status, "answer", {}, body)  # type: ignore[arg-type]

    monkeypatch.setattr(deployment_scenario.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(deployment_scenario.time, "sleep", lambda _s: None)
    return sent


def test_a_write_answered_committed_is_done_and_not_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Postgres-authority server answers 503 PUBLICATION_PENDING once the write commits
    # and its rows outrun the publish lease: a second send would be a second revision.
    pending = {"code": "PUBLICATION_PENDING", "committed": True, "retry_after_s": 1}
    sent = _answering(monkeypatch, 503, pending)
    api = deployment_scenario.Api("http://loom.test", "")
    assert api.call("memory.update_by_id", {"memory_id": "m"}) == deployment_scenario.PENDING
    assert api.retry("memory.set", {"memory_key": "k"}) == deployment_scenario.PENDING
    assert sent == ["memory.update_by_id", "memory.set"]


def test_a_503_that_committed_nothing_is_still_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _answering(monkeypatch, 503, {"code": "NOT_READY", "retryable": True})
    with pytest.raises(deployment_scenario.ApiError, match="HTTP 503"):
        deployment_scenario.Api("http://loom.test", "").call("memory.get", {})


def test_the_scenario_reads_back_every_seeded_item_under_the_org_a_merge_renamed() -> None:
    deployment, expected = _seeded(("team", "notes"))
    deployment.rename_org("acme", "merged")
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {"acme": "merged"}, report)
    # In each of the two namespaces: four memories, the deleted one, the history, the
    # pinned one, two searches, the refusal, the document and its original file, the
    # grant, the run, the task, the conversation, the procedure and a write after the change.
    assert (report.failures, report.passed) == ([], 2 * 18)
    # Each write after the change names a run of its own, which read its namespace alone:
    # a bot's write takes the label of what its run read, and a labelled write goes to the
    # namespace's derived shadow. With two namespaces, a run shared between them would
    # read both.
    scopes = [("merged", ns) for ns in expected["namespaces"]]
    assert [(scope, bool(run), read) for scope, run, read in deployment.after] == [
        (scope, True, {scope}) for scope in scopes
    ]


def test_a_memory_derived_from_another_namespace_reads_back_from_its_shadow() -> None:
    """A write in a run that read `team` is stored in the shadow of `notes`: the scenario
    records its label and reads it back by naming `notes`, and a move that left the shadow
    behind fails that check."""
    deployment, expected = _seeded(("team", "notes"), label_from="team")
    [[key, value, names]] = expected["namespaces"]["notes"]["labelled"]
    assert (key, names) == ("labelled-a-0", ["team"])
    assert "labelled" not in expected["namespaces"]["team"]
    assert deployment.memories["acme", "notes~derived", "agent-a", key]["versions"] == [value]
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {}, report)
    assert (report.failures, report.passed) == ([], 2 * 18 + 1)
    del deployment.memories["acme", "notes~derived", "agent-a", key]
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {}, report)
    assert report.failures == [
        "acme/notes (a): memory labelled-a-0, stored in its derived shadow, labelled ['team'], "
        "reads"
    ]


def test_a_derived_memory_added_after_the_seed_reads_back_beside_the_seed_s_own() -> None:
    """A deployment a release seeded holds its derived memory in the namespace itself and
    takes one in the shadow from this build after its upgrade (`scenario label`): the
    expectation keeps both, each under its own key."""
    deployment = _Deployment()
    deployment.labels = False
    expected = deployment_scenario.seed(
        deployment,
        org="acme",
        tag="a",
        namespaces=["team", "notes"],
        owner="owner@example.com",
        label_from="team",
    )
    deployment.labels = True
    deployment_scenario.add_labelled(deployment, expected, "notes", "team", required=True)
    held = expected["namespaces"]["notes"]["labelled"]
    assert [(key, names) for key, _, names in held] == [
        ("labelled-a-0", []),
        ("labelled-a-1", ["team"]),
    ]
    assert ("acme", "notes", "agent-a", "labelled-a-0") in deployment.memories
    assert ("acme", "notes~derived", "agent-a", "labelled-a-1") in deployment.memories
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {}, report)
    assert (report.failures, report.passed) == ([], 2 * 18 + 2)


class _Publishing(_Deployment):
    """A deployment that answers its first `pending` labelled writes still publishing."""

    pending = 3

    def call(self, op: str, body: dict[str, Any], *, timeout: float = 60, run: str = "") -> Any:
        answer = super().call(op, body, timeout=timeout, run=run)
        if op == "memory.set" and body["memory_key"].startswith("labelled-") and self.pending:
            self.pending -= 1
            return dict(deployment_scenario.PENDING)
        return answer


def test_a_labelled_write_answered_pending_is_written_again_to_judge_its_label() -> None:
    """A labelled write a Postgres-authority server committed and is still publishing
    answers no label: judged on that answer, a labelled memory would read as stored with
    none. It stays, and another under a key of its own is judged."""

    deployment = _Publishing()
    deployment.pending = 1
    expected = deployment_scenario.seed(
        deployment, org="acme", tag="a", namespaces=["team", "notes"], owner="owner@example.com"
    )
    deployment_scenario.add_labelled(deployment, expected, "notes", "team", required=True)
    held = expected["namespaces"]["notes"]["labelled"]
    assert [(key, names) for key, _, names in held] == [("labelled-a-0-1", ["team"])]
    assert ("acme", "notes~derived", "agent-a", "labelled-a-0") in deployment.memories
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {}, report)
    assert report.failures == []


def test_three_labelled_writes_answered_pending_add_nothing_unless_the_label_is_required() -> None:
    """Fails when a seed whose label is not required stops on three writes that answered
    still publishing, or expects one of them where no answer said it landed; with the label
    required, the step fails."""
    deployment = _Publishing()
    expected = deployment_scenario.seed(
        deployment, org="acme", tag="a", namespaces=["team", "notes"], owner="owner@example.com"
    )
    deployment_scenario.add_labelled(deployment, expected, "notes", "team")
    assert "labelled" not in expected["namespaces"]["notes"]
    deployment.pending = 3
    with pytest.raises(deployment_scenario.Unlabelled, match="three labelled writes .* pending"):
        deployment_scenario.add_labelled(deployment, expected, "notes", "team", required=True)
    assert "labelled" not in expected["namespaces"]["notes"]


def test_a_derived_memory_this_build_stores_unlabelled_fails_the_label_step() -> None:
    """`scenario label` runs on this build with sign-in on, where the memory must land in
    the shadow: one stored in the namespace itself would leave every later move without a
    shadow to carry."""
    deployment, expected = _seeded(("team", "notes"))
    deployment.labels = False
    with pytest.raises(deployment_scenario.Unlabelled, match=r"labelled-a-0 .* label \[\]"):
        deployment_scenario.add_labelled(deployment, expected, "notes", "team", required=True)
    assert "labelled" not in expected["namespaces"]["notes"]


def test_a_derived_memory_that_does_not_read_back_fails_the_label_step() -> None:
    deployment, expected = _seeded(("team", "notes"))
    deployment.serve_shadow = False
    with pytest.raises(deployment_scenario.Unlabelled, match="labelled-a-0 .* does not read back"):
        deployment_scenario.add_labelled(deployment, expected, "notes", "team", required=True)
    assert "labelled" not in expected["namespaces"]["notes"]


def test_a_seed_by_this_build_requires_its_derived_memory_in_the_shadow() -> None:
    """A deployment serving this checkout with sign-in on is seeded with
    `--require-label`: an unlabelled derived memory fails the seed, where the absorbs of
    its orgs would otherwise carry no shadow while every check passed."""
    deployment = _Deployment()
    deployment.labels = False
    with pytest.raises(deployment_scenario.Unlabelled, match=r"label \[\]"):
        deployment_scenario.seed(
            deployment,
            org="acme",
            tag="a",
            namespaces=["team", "notes"],
            owner="owner@example.com",
            label_from="team",
            require_label=True,
        )


_SEED_ARGS = ["seed", "--url", "http://a", "--org", "acme", "--tag", "a"]


def _seed_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, labels: bool
) -> tuple[int, Path]:
    """`scenario seed … --label-from team --require-label`, what the gate runs on a
    deployment serving this checkout with sign-in on, against a deployment that labels
    writes or not: its exit code and its expectation file."""
    deployment = _Deployment()
    deployment.labels = labels
    monkeypatch.setattr(deployment_scenario, "_api", lambda args: deployment)
    monkeypatch.setattr(deployment_scenario, "_wait_ready", lambda api: None)
    out = tmp_path / "exp-a.json"
    args = [*_SEED_ARGS, "--namespace", "team", "--namespace", "notes", "--out", str(out)]
    return deployment_scenario.main([*args, "--label-from", "team", "--require-label"]), out


def test_the_seed_command_with_require_label_records_the_memory_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, out = _seed_command(monkeypatch, tmp_path, labels=True)
    assert code == 0
    [[_, _, names]] = json.loads(out.read_text())["namespaces"]["notes"]["labelled"]
    assert names == ["team"]


def test_the_seed_command_with_require_label_refuses_a_memory_stored_unlabelled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--require-label` reaches the seed: a failure writes no expectation file and says
    why on stderr."""
    code, out = _seed_command(monkeypatch, tmp_path, labels=False)
    assert code == 1
    assert not out.exists()
    assert capsys.readouterr().err.startswith("seed: ")


def test_the_seed_command_refuses_require_label_without_label_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no `--label-from` no memory is derived, so `--require-label` would check
    nothing: the command refuses before it reaches the server."""
    monkeypatch.setattr(deployment_scenario, "_api", lambda args: pytest.fail("no server"))
    out = tmp_path / "exp-a.json"
    with pytest.raises(SystemExit) as exited:
        deployment_scenario.main([*_SEED_ARGS, "--out", str(out), "--require-label"])
    assert exited.value.code == 2
    assert "--require-label needs --label-from" in capsys.readouterr().err
    assert not out.exists()


def test_the_label_command_adds_the_derived_memory_to_the_expectation_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    deployment, expected = _seeded(("team", "notes"))
    monkeypatch.setattr(deployment_scenario, "_api", lambda args: deployment)
    monkeypatch.setattr(deployment_scenario, "_wait_ready", lambda api: None)
    path = tmp_path / "exp-a.json"
    path.write_text(json.dumps(expected))
    args = ["--url", "http://a", "--expect", str(path), "--namespace", "notes"]
    assert deployment_scenario.main(["label", *args, "--label-from", "team"]) == 0
    [[key, _, names]] = json.loads(path.read_text())["namespaces"]["notes"]["labelled"]
    assert (key, names) == ("labelled-a-0", ["team"])


def test_the_label_command_refuses_a_memory_stored_unlabelled_and_keeps_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deployment, expected = _seeded(("team", "notes"))
    deployment.labels = False
    monkeypatch.setattr(deployment_scenario, "_api", lambda args: deployment)
    monkeypatch.setattr(deployment_scenario, "_wait_ready", lambda api: None)
    path = tmp_path / "exp-a.json"
    path.write_text(json.dumps(expected))
    args = ["--url", "http://a", "--expect", str(path), "--namespace", "notes"]
    assert deployment_scenario.main(["label", *args, "--label-from", "team"]) == 1
    assert json.loads(path.read_text()) == expected
    assert capsys.readouterr().err.startswith("label: ")


def test_a_merged_source_holds_no_derived_memory() -> None:
    """A merge reads an export, which leaves derived shadows out, so a merged source seeded
    with one fails its check: the gate seeds it without (`label=False`)."""
    deployment, expected = _seeded(("team", "notes"), label_from="team")
    deployment.rename_org("acme", "merged")
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {"acme": "merged"}, report, merged=True)
    assert report.failures == [
        "merged/notes (a): memory labelled-a-0, stored in its derived shadow, labelled "
        "['team'], reads"
    ]


def test_the_gate_seeds_each_namespace_on_a_token_of_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bot's write takes the label of what its token read: one token that seeded `team`
    would have its writes in `notes` stored in the shadow of `notes`, which a reader of
    `notes` alone does not read, and the first facts of `notes`, which declare content
    from outside Loom, refused."""
    from scripts.gates import deployment_moves

    ran: list[tuple[str, str, str]] = []

    def scenario(mode: str, url: str, token: str, *args: str) -> None:
        ns, out = args[args.index("--namespace") + 1], Path(args[args.index("--out") + 1])
        label = args[args.index("--label-from") + 1] if "--label-from" in args else ""
        ran.append((token, ns, label + ("!" if "--require-label" in args else "")))
        out.write_text(json.dumps({"org": "acme", "tag": "a", "namespaces": {ns: {"n": ns}}}))

    monkeypatch.setattr(deployment_moves, "scenario", scenario)
    minted = iter(["first", "second"])
    out = tmp_path / "exp-a.json"
    deployment_moves.seed("http://a", lambda: next(minted), "--org", "acme", out=out)
    # `notes` takes a memory derived from `team`, which a move must carry in its shadow.
    assert ran == [("first", "team", ""), ("second", "notes", "team")]
    namespaces = {"team": {"n": "team"}, "notes": {"n": "notes"}}
    assert json.loads(out.read_text()) == {"org": "acme", "tag": "a", "namespaces": namespaces}
    # A merge's source, which holds no derived memory.
    ran.clear()
    minted = iter(["third", "fourth"])
    deployment_moves.seed("http://a", lambda: next(minted), "--org", "acme", out=out, label=False)
    assert ran == [("third", "team", ""), ("fourth", "notes", "")]
    # A deployment serving this checkout must store it in the shadow (`!`).
    ran.clear()
    minted = iter(["fifth", "sixth"])
    deployment_moves.seed(
        "http://a", lambda: next(minted), "--org", "acme", out=out, require_label=True
    )
    assert ran == [("fifth", "team", ""), ("sixth", "notes", "team!")]


def test_the_gate_derives_a_memory_into_the_second_namespace_of_a_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from scripts.gates import deployment_moves

    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(deployment_moves, "scenario", lambda *a: ran.append(a))
    exp = tmp_path / "exp-a.json"
    deployment_moves.derive("http://a", "token", exp)
    assert ran == [
        (
            "label",
            "http://a",
            "token",
            "--expect",
            str(exp),
            "--namespace",
            "notes",
            "--label-from",
            "team",
        )
    ]


def test_a_merged_org_is_checked_for_what_a_merge_carries_alone() -> None:
    deployment, expected = _seeded()
    deployment.rename_org("acme", "merged")
    for row in deployment.memories.values():
        del row["versions"][:-1]  # the merge lands each memory's live version alone
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {"acme": "merged"}, report, merged=True)
    # The eighteen checks but the grant, the run, the task, the conversation and the
    # procedure, which a merge leaves behind.
    assert (report.failures, report.passed) == ([], 13)
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {"acme": "merged"}, report)
    assert report.failures == ["merged/team (a): memory history of fact-a-0 keeps its revisions"]


def test_the_scenario_names_a_lost_value_and_an_undone_delete() -> None:
    deployment, expected = _seeded()
    deployment.memories["acme", "team", "agent-a", "fact-a-2"]["versions"] = ["another value"]
    undone = expected["namespaces"]["team"]["memories"]["fact-a-1"].replace("a1x", "a4x")
    deployment.memories["acme", "team", "agent-a", "fact-a-4"] = {
        "memory_id": "m0",
        "versions": [undone],
    }
    report = deployment_scenario.Report()
    deployment_scenario.verify(deployment, expected, {}, report)
    assert report.failures == [
        "acme/team (a): memory fact-a-2 reads its last value",
        "acme/team (a): deleted memory fact-a-4 stays deleted",
    ]


def test_a_source_still_serves_while_a_process_beats_in_its_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a process beats in Postgres, not in the ClickHouse
    process table, so the stop check reads both; a ClickHouse source reads no Postgres."""
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: None)
    monkeypatch.setattr(dm.move_ch, "live_processes", lambda client, database, window: [])
    read: list[str] = []

    def on_postgres(source: dm.Side, work: Any) -> Any:
        read.append(source.pg_dsn)
        return [("h1", "blue", "abc")]

    monkeypatch.setattr(dm, "_on_postgres", on_postgres)
    with pytest.raises(MoveRefused, match=r"the source still serves.*h1 \(blue, abc\)"):
        dm._check_stopped(_side(dm.POSTGRES, pg="postgresql://source/loom"))
    assert read == ["postgresql://source/loom"]
    dm._check_stopped(_side(dm.CLICKHOUSE))
    assert read == ["postgresql://source/loom"]


def test_the_clickhouse_stop_check_reads_the_processes_beating_in_the_window() -> None:
    """One read of the source's process table serves the move and the absorb: rows not
    stopped, beating within the window, sent in milliseconds."""
    sent: list[tuple[str, Any]] = []

    class Client:
        def query(self, sql: str, parameters: Any = None) -> Any:
            sent.append((sql, parameters))
            return SimpleNamespace(result_rows=[("h1", "blue", "abc")])

    assert move_ch.live_processes(Client(), "lo`om", 7.5) == [("h1", "blue", "abc")]
    ((sql, params),) = sent
    assert "FROM `lo``om`.instances WHERE stopped = 0" in sql
    assert "heartbeat_at > now64(3) - toIntervalMillisecond({w:UInt64})" in sql
    assert params == {"w": 7500}


def test_the_roll_ups_wait_past_the_source_s_last_postgres_beat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the source's processes last beat in its Postgres: the
    move and the absorb hand that beat to the roll-ups' wait, and a ClickHouse source 0."""
    import argparse
    import dataclasses

    seen: list[int] = []

    class Waited(Exception):
        pass

    def settle(*args: Any, beat_ms: int = -1, **kwargs: Any) -> list[str]:
        seen.append(beat_ms)
        raise Waited

    monkeypatch.setattr(move_ch, "settle_roll_ups", settle)
    monkeypatch.setattr(move_ch, "settle_ledger", lambda *a, **k: [])
    monkeypatch.setattr(dm.move_ch, "connect", lambda ep: None)
    monkeypatch.setattr(dm.move_ch, "telemetry_database", lambda client, db: None)
    monkeypatch.setattr(dm, "_on_postgres", lambda source, work: 1_700_000_000_000)
    args = argparse.Namespace(allow_live=False)
    for source in (_side(dm.POSTGRES, pg="postgresql://source/loom"), _side(dm.CLICKHOUSE)):
        with pytest.raises(Waited):
            dm._copy_clickhouse(source, _side(dm.POSTGRES, "b", pg="p"), "m", args)

    class Side:
        def last_beat_ms(self) -> int:
            return 1_600_000_000_000

    for side in (Side(), None):
        with pytest.raises(Waited):
            landing = _landing()
            landing.checked = dataclasses.replace(landing.checked, pg_side=side)
            landing._settle(lambda _: None, lambda: False)
    assert seen == [1_700_000_000_000, 0, 1_600_000_000_000, 0]


def test_a_move_refuses_while_an_absorb_begun_here_has_not_landed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move carries no absorb's record: on the new stores the absorb could neither land
    nor delete what it copied, and no claim would keep its orgs' names. The dry run
    refuses too, naming each absorb with its abandon; Loom Lite, where no absorb lands, is
    not read."""
    from server.core import absorbs_here

    begun = [absorbs_here.Unlanded("absorb:d2:*", ("acme",), "http://team-b:8123/loom")]
    read: list[tuple[str, str]] = []

    def unlanded_in(client: Any, database: str) -> list[absorbs_here.Unlanded]:
        read.append((client.describe, database))
        return list(begun)

    monkeypatch.setattr(move_ch, "connect", lambda endpoint: endpoint)
    monkeypatch.setattr(absorbs_here, "unlanded_in", unlanded_in)
    source, target = _side(dm.CLICKHOUSE, "a"), _side(dm.CLICKHOUSE, "b")
    monkeypatch.setattr(dm, "source_side", lambda: source)
    monkeypatch.setattr(dm, "target_side", lambda args, src: target)
    monkeypatch.setattr(dm, "check_not_moved_away", lambda side: None)
    monkeypatch.setattr(dm, "check_unfinished", lambda source, target: None)
    monkeypatch.setattr(dm, "check_version", lambda side: None)
    args = SimpleNamespace(apply=False, allow_live=False)
    with pytest.raises(MoveRefused) as refused:
        dm._move(args)  # type: ignore[arg-type]
    assert str(refused.value) == (
        "an absorb begun here has not landed: acme from deployment d2 (abandon: `loom "
        "instance absorb --abandon 'absorb:d2:*' --apply`). A move carries no absorb's "
        "record: land each with its last pass, or abandon it, then move"
    )
    begun.clear()
    dm.check_no_absorb(source)
    dm.check_no_absorb(
        dm.Side(dm.LITE, move_ch.Endpoint("lite", "loom", lambda: None, "chdb"), None, "")
    )
    assert read == [("a", "loom")] * 2
