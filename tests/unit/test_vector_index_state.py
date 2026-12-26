"""The state of a namespace's document vector index (`loom.chunk_vector_state`): who
writes each slot, which row of a slot is the one read, and the statements that write
and read it, run on clickhouse-local against the table as schemas/schema.sql has it.

A defect these fail on: a second writer of a slot, a state write outside the store
module, a state write that leaves a column of the table to its default, a method that
an older row turns back on, a second reset that ClickHouse drops as a duplicate of the
first, a reset or a method that loses to an older one written by a clock that is ahead,
a budget that counts the graph of an index never ready, held or turned off, an erasure
that drops a partition while a fill statement can still commit, and a fleet gate that
names another migration. Under the Postgres authority (`pg_state`): a reset that locks
its rows in the database's collation order, a computed state, stamp or wait that
differs from what ClickHouse's statement gives on the same rows, a detail value
Postgres refuses, a statement sent for a name Postgres cannot store, a Postgres
statement that writes a slot it does not name, a caller of the document index's org
state that reads more than its namespace, slot and value columns, and a read of the
rows that hold one value that answers a row a newer one replaced.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import budget, pg_state
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.domain import vector_index as docs
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, KeptCH, ddl, run
from tests.unit.pg_state_fake import FakePg
from tests.unit.schema_ddl import column_names, columns

ROOT = Path(__file__).resolve().parents[2]
S = index_state.sql(DOCUMENT_INDEX)

# Each slot's writer, and the only modules under server/ that may call it. The purge slots'
# Postgres statements, `write_purge` and `write_purge_due`, have names of their own: core's
# state module sends the document index's purge requests to them under its authority.
SLOT_WRITERS: dict[str, dict[str, set[str]]] = {
    # the switch of a scope's method, which the op that sets it calls, and the upgrade,
    # which writes one for a namespace from before the staging build that holds none;
    # core's state module sends the document index's to Postgres under its authority
    vi.METHOD: {
        "write_method": {
            "server/core/vectors/index/methods.py",
            "server/core/vectors/index/state.py",
        },
        "write_unset_methods": {
            "server/core/vectors/index/state.py",
            "server/knowledge/app/vector_index_upgrade.py",
        },
    },
    vi.RESET: {
        # the statements, called by the app module that owns the slot
        "write_reset": {"server/core/vectors/index/state.py"},
        "write_reset_every_index": {"server/core/vectors/index/state.py"},
        "write_restore_reset": {"server/core/vectors/index/state.py"},
        # an erasure's step, a write, a move or a restore that raced an erasure, and the
        # switch of a method to a graph and the build's discovery of a namespace past the
        # graph minimum, which write it before the queued build row
        "request_reset": {
            "server/core/vectors/index/methods.py",
            "server/erasure/app/saga_steps.py",
            "server/knowledge/app/chunk_writes.py",
            "server/knowledge/app/vector_index_discovery.py",
        },
        # the embedding rebuild's publication
        "request_reset_every_index": {"server/insights/app/provider_rebuild_backend.py"},
        # `loom reconcile` after a restore
        "request_restore_reset": {"server/knowledge/app/restore_reconcile.py"},
    },
    # the index build, which alone says what an index is and writes the check of a move
    # to a scan or to clusters (`build.rewrite`), the switch of a method, which queues its
    # build before the method row, and the build's discovery, which queues the graph of a
    # namespace past the graph minimum; core's state module sends the document index's to
    # Postgres under its authority
    vi.BUILD: {
        "write_build": {
            "server/core/vectors/index/build.py",
            "server/core/vectors/index/methods.py",
            "server/core/vectors/index/state.py",
            "server/knowledge/app/vector_index_discovery.py",
            "server/knowledge/app/vector_ivf_build.py",
        }
    },
    # a redaction, a refusal cleanup and the erasure of rows labelled with an erased
    # namespace that deleted search documents or documents with vectors, and the purges of
    # documents and decisions asked to finish now
    vi.PURGE: {
        "request_purge": {
            "server/erasure/app/hold_waits.py",
            "server/erasure/app/label_reach.py",
            "server/memory/store/redaction.py",
            "server/memory/store/refusals.py",
            "server/knowledge/store/document_purge.py",
            "server/memory/store/decision_purge.py",
        },
        "write_purge": {"server/core/vectors/index/state.py"},
    },
    # the automatic purges of documents and decisions, which share a window's rebuild
    vi.PURGE_DUE: {
        "request_purge_within": {
            "server/knowledge/store/document_purge.py",
            "server/memory/store/decision_purge.py",
        },
        "write_purge_due": {"server/core/vectors/index/state.py"},
    },
}
# The module that renders every statement on a state table, and the one that renders the
# document index's statements on its Postgres table.
STORE = "server/core/vectors/index/state.py"
PG_STORE = "server/core/vectors/index/pg_state.py"


def _sources() -> dict[str, str]:
    return {
        str(p.relative_to(ROOT)): p.read_text() for p in sorted((ROOT / "server").rglob("*.py"))
    }


def test_each_slot_has_its_writers() -> None:
    """Only the listed modules call each slot's writer (a name covers the writer of either
    store where `pg_state` names it as `state` does, and a slot lists a Postgres writer of
    another name under its own), every statement that writes the table is rendered by core's
    state module (in Postgres, by its Postgres module), and none of them writes another
    slot."""
    sources = _sources()
    assert set(SLOT_WRITERS) == set(vi.SLOTS)
    for writers in SLOT_WRITERS.values():
        for name, allowed in writers.items():
            call = re.compile(rf"(?<![\w.])(?:\w+\.)*{name}\(")
            callers = {
                path
                for path, text in sources.items()
                if any(
                    call.search(line) and not line.lstrip().startswith(("async def ", "def "))
                    for line in text.splitlines()
                )
            }
            assert callers == allowed, name
    writing = {
        path
        for path, text in sources.items()
        if re.search(r"INSERT\s+INTO\s+loom\.chunk_vector_state\b", text)
        or re.search(r"""insert\(\s*["']loom\.chunk_vector_state["']""", text)
    }
    assert writing == {PG_STORE}
    inserts = {
        S.write_method: vi.METHOD,
        S.write_unset_methods: vi.METHOD,
        S.write_reset: vi.RESET,
        S.write_reset_every_index: vi.RESET,
        S.write_build: vi.BUILD,
        S.write_purge: vi.PURGE,
        S.write_purge_due: vi.PURGE_DUE,
    }
    assert all(s.startswith("INSERT INTO loom.chunk_vector_state ") for s in inserts)
    assert len(inserts) == (ROOT / STORE).read_text().count('f"INSERT INTO {t} ')
    for statement, slot in inserts.items():
        # the slot is a literal of the statement, and the version is ClickHouse's clock
        written = statement.split(" FROM ")[0]
        assert f", '{slot}', " in written and "now64(3)" in statement
        assert not any(f"'{other}'" in written for other in vi.SLOTS if other != slot)
    # Postgres: one statement per slot, and the postings' two (tests/unit/
    # test_chunk_terms_worker.py pins their slots); none takes the slot as a parameter.
    # Beside them, the boot's copy inserts the rows ClickHouse held.
    pg_inserts = {
        pg_state.WRITE_METHOD: vi.METHOD,
        pg_state.WRITE_UNSET_METHODS: vi.METHOD,
        pg_state.WRITE_RESET: vi.RESET,
        pg_state.WRITE_RESET_EVERY_INDEX: vi.RESET,
        pg_state.WRITE_RESTORE_RESET: vi.RESET,
        pg_state.WRITE_BUILD: vi.BUILD,
        pg_state.WRITE_PURGE: vi.PURGE,
        pg_state.WRITE_PURGE_DUE: vi.PURGE_DUE,
    }
    statements = {
        v
        for name, v in vars(pg_state).items()
        if not name.startswith("_") and isinstance(v, str) and v.startswith("INSERT INTO ")
    }
    layered = {pg_state.WRITE_TERMS, pg_state.WRITE_TERMS_RESET}
    assert statements == set(pg_inserts) | layered | {pg_state.COPY_ROWS}
    for statement, slot in pg_inserts.items():
        written = statement.split(" FROM ")[0]
        assert f", '{slot}', " in written and "clock_timestamp()" in statement
        assert not any(f"'{other}'" in written for other in vi.SLOTS if other != slot)


def test_the_fleet_gate_names_its_migration_file() -> None:
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.chunk_vector_state\b")
    files = [
        f.name
        for f in sorted((ROOT / "schemas" / "migrations").glob("*.sql"))
        if creates.search(f.read_text())
    ]
    assert files == [f"{DOCUMENT_INDEX.migration:03d}_chunk_vector_state.sql"]


def test_the_indexed_namespaces_are_those_whose_method_row_says_hnsw() -> None:
    rows = [
        {"namespace": "a", "slot": "method", "value": "hnsw"},
        {"namespace": "b", "slot": "method", "value": "brute_force"},
        {"namespace": "c", "slot": "reset", "value": "hnsw"},  # another slot's value
        {"namespace": "d", "slot": "build", "value": "ready"},
    ]
    assert vi.indexed_namespaces(rows) == frozenset({"a"})
    assert vi.indexed_namespaces([]) == frozenset()


def _move_row(ns: str, value: str, target: str, serving: str, **detail: Any) -> dict[str, Any]:
    """A move's `build` row as ClickHouse's state read returns it, its detail as text."""
    held = {"method": target, vi.SERVING: serving, **detail}
    return {"namespace": ns, "slot": vi.BUILD, "value": value, "detail": json.dumps(held)}


def test_a_move_that_keeps_its_graph_serving_keeps_its_namespace_indexed() -> None:
    """Writers copy rows into the graph a move to a scan or to clusters keeps serving
    until its check passes, as into a graph a build keeps serving; a move whose
    searches scan meanwhile takes none."""
    graph = {vi.GRAPH: {"rows": 10}}
    rows = [
        {"namespace": "kept", "slot": "method", "value": "exact"},
        _move_row("kept", vi.QUEUED, "exact", vi.HNSW, **graph),
        {"namespace": "scanned", "slot": "method", "value": "ivf"},
        _move_row("scanned", vi.QUEUED, "ivf", vi.BRUTE_FORCE),
        {"namespace": "passed", "slot": "method", "value": "ivf"},
        _move_row("passed", vi.READY, "ivf", "ivf", **graph),
    ]
    assert vi.indexed_namespaces(rows) == frozenset({"kept"})


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
def test_a_move_is_read_from_its_build_row_alone(store: str) -> None:
    """A `build` row names a move while it holds the method it moves from, or once its
    check passed, by the detail ClickHouse's read returns or the columns Postgres's
    selects; a failed move whose partitions were dropped says so. A graph build's row,
    an `ivf` build's and another slot's are none."""

    def row(value: str, detail: dict[str, Any], slot: str = vi.BUILD) -> dict[str, Any]:
        out: dict[str, Any] = {"namespace": "a", "slot": slot, "value": value}
        if store == "postgres":
            return out | {
                "target": detail.get("method"),
                "serving": detail.get(vi.SERVING),
                "dropped": vi.DROPPED_AT in detail,
            }
        return out | {"detail": json.dumps(detail)}

    moving = {"method": "codes_first", vi.SERVING: vi.HNSW}
    assert vi.row_move(row(vi.QUEUED, moving)) == vi.Move("codes_first", vi.HNSW)
    assert vi.row_move(row(vi.FAILED, moving)) == vi.Move("codes_first", vi.HNSW)
    passed = {"method": "codes_first", vi.SERVING: "codes_first"}
    assert vi.row_move(row(vi.READY, passed)) == vi.Move("codes_first", "codes_first")
    assert vi.row_move(row(vi.QUEUED, passed)) is None  # a failed build set again
    assert vi.row_move(row(vi.BUILDING, moving)) is None
    assert vi.row_move(row(vi.QUEUED, {"method": vi.HNSW, vi.SERVING: "exact"})) is None
    assert vi.row_move(row(vi.READY, {"method": vi.IVF, "generation": 3})) is None
    assert vi.row_move(row(vi.QUEUED, moving, slot=vi.METHOD)) is None
    assert not vi.move_dropped(row(vi.FAILED, moving))
    assert vi.move_dropped(row(vi.FAILED, {**moving, vi.DROPPED_AT: "2031-03-04 06:00:00.000"}))


def test_a_move_leaves_its_partitions_to_the_build_until_it_dropped_them() -> None:
    """An erasure's raced write leaves its index rows to the build's drop while one is to
    come: of a method turned off and not yet `off`, of any move until a failed one's
    partitions were dropped, and of an `ivf` namespace only while its row is the move's.
    A namespace whose method is `hnsw`, or with no `method` row, has none to come."""

    def to_come(method: str | None, build: dict[str, Any] | None) -> bool:
        rows: list[dict[str, Any]] = []
        if method is not None:
            rows.append({"namespace": "a", "slot": vi.METHOD, "value": method})
        if build is not None:
            rows.append({**build, "namespace": "a"})
        rows.append({"namespace": "b", "slot": vi.METHOD, "value": "exact"})
        return vi.drop_to_come(rows, "a")

    built = {"slot": vi.BUILD, "detail": "{}"}
    assert to_come("exact", None) and to_come("exact", {**built, "value": vi.READY})
    assert not to_come("exact", {**built, "value": vi.OFF})
    assert not to_come(vi.HNSW, {**built, "value": vi.READY}) and not to_come(None, None)
    assert not to_come(vi.IVF, None) and not to_come(vi.IVF, {**built, "value": vi.READY})
    assert to_come(vi.IVF, _move_row("a", vi.QUEUED, "ivf", vi.HNSW))
    assert to_come(vi.IVF, _move_row("a", vi.READY, "ivf", "ivf"))
    assert to_come("codes_first", _move_row("a", vi.FAILED, "codes_first", vi.BRUTE_FORCE))
    dropped = {vi.DROPPED_AT: "2031-03-04 06:00:00.000"}
    assert not to_come("codes_first", _move_row("a", vi.FAILED, "codes_first", "x", **dropped))
    assert not to_come(vi.IVF, _move_row("a", vi.FAILED, "ivf", vi.BRUTE_FORCE, **dropped))


def test_a_move_keeps_a_graph_a_search_may_read_with_when_it_was_vouched_for() -> None:
    """What a move keeps of the graph it moves from: of a fresh ready row, its figures,
    warm-ups and its write time as the store stamps one; of a graph a build or a move
    keeps serving, that graph's figures with its stamp and start. Nothing of a graph of
    an older reset, with an erasure's drop to come, or vouched for over ten minutes
    ago."""
    written = datetime(2031, 3, 4, 6, 0, 0, 123456)
    ready = {"reset": 2, "model": "m", "width": 4, "rows": 9, "estimate": 5, vi.WARM: {"r": "t"}}
    row = {"org": "o", "namespace": "a", "method": vi.HNSW, "reset": 2, "build": vi.READY}
    row |= {"build_detail": json.dumps(ready), "build_age_ms": 30_000}
    row["build_written_at"] = written
    kept = vi.kept_graph(vi.index_state(row))
    assert kept == {
        "reset": 2,
        "model": "m",
        "width": 4,
        vi.GRAPH: {"rows": 9, "estimate": 5},
        vi.WARM: {"r": "t"},
        vi.GRAPH_VERIFIED_AT: "2031-03-04 06:00:00.123",
    }
    assert vi.kept_graph(vi.index_state({**row, "reset": 3})) == {}
    assert vi.kept_graph(vi.index_state({**row, "reset_pending": 1})) == {}
    stale = {**row, "build_age_ms": (vi.STAMP_FRESH_SECONDS + 1) * 1000}
    assert vi.kept_graph(vi.index_state(stale)) == {}

    stamp = "2031-03-04 05:59:00.000"
    serving = {"method": "exact", vi.SERVING: vi.HNSW, vi.GRAPH: {"rows": 7}, "reset": 2}
    serving |= {vi.GRAPH_VERIFIED_AT: stamp, vi.STARTED_AT: "2031-03-04 05:00:00.000"}
    moved = {**row, "build": vi.QUEUED, "build_detail": json.dumps(serving)}
    moved |= {"graph_verified_at_age_ms": 60_000}
    assert vi.kept_graph(vi.index_state(moved)) == {
        "reset": 2,
        vi.GRAPH: {"rows": 7},
        vi.GRAPH_VERIFIED_AT: stamp,
        vi.STARTED_AT: "2031-03-04 05:00:00.000",
    }
    old = {**moved, "graph_verified_at_age_ms": (vi.STAMP_FRESH_SECONDS + 1) * 1000}
    assert vi.kept_graph(vi.index_state(old)) == {}


def test_a_time_is_written_as_the_state_store_stamps_one() -> None:
    assert vi.stamp_text(datetime(2031, 3, 4, 6, 0, 0, 9000)) == "2031-03-04 06:00:00.009"
    aware = datetime(2031, 3, 4, 7, 0, 0, tzinfo=timezone(timedelta(hours=1)))
    assert vi.stamp_text(aware) == "2031-03-04 06:00:00.000"
    assert vi.stamp_ms(vi.stamp_text(datetime(2031, 3, 4, 6, 0, 0, 9000))) is not None


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

_METHOD_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, written_at) "
    "SELECT {org:String}, {ns:String}, 'method', {value:String}, "
    "now64(3) + toIntervalSecond({at:Int32})"
)
_BUILD_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, written_at) "
    "SELECT {org:String}, {ns:String}, 'build', 'building', {detail:String}, now64(3)"
)
_FILL_STARTED = "SELECT toString(now64(3, 'UTC') - toIntervalSecond({ago:Int32})) AS t"


class _Local:
    """The table kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        run([ddl("chunk_vector_state")], "SELECT 1", path=path)

    def run(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return run([], sql, params, path=self.path)

    def state(self, org: str = "o") -> dict[tuple[str, str], dict[str, Any]]:
        return {(r["namespace"], r["slot"]): r for r in self.run(S.state, org=org)}


@needs_clickhouse
def test_the_newest_row_of_a_slot_wins(tmp_path: Path) -> None:
    """A method set to `hnsw` and then to `brute_force` reads `brute_force`, whatever
    order the rows were inserted in; another org's rows are not read."""
    ch = _Local(tmp_path)
    ch.run(_METHOD_ROW, org="o", ns="a", value="brute_force", at=0)
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=-60)  # older, inserted later
    ch.run(_METHOD_ROW, org="o", ns="b", value="brute_force", at=-60)
    ch.run(_METHOD_ROW, org="o", ns="b", value="hnsw", at=0)
    ch.run(_METHOD_ROW, org="other", ns="a", value="hnsw", at=0)

    rows = ch.run(S.state, org="o")
    assert sorted((r["namespace"], r["value"]) for r in rows) == [
        ("a", "brute_force"),
        ("b", "hnsw"),
    ]
    assert vi.indexed_namespaces(rows) == frozenset({"b"})


@needs_clickhouse
def test_a_repeated_reset_lands_with_a_newer_time(tmp_path: Path) -> None:
    """Two resets with the same reason are two requests: the second is not dropped as
    a duplicate of the first, and its time is ClickHouse's, later than the first's."""
    ch = _Local(tmp_path)
    reset = {"org": "o", "ns": ["a", "b"], "detail": '{"reason": "erasure"}', "actor": "x"}
    ch.run(S.write_reset, **reset)
    first = ch.state()
    assert set(first) == {("a", "reset"), ("b", "reset")}
    assert first[("a", "reset")]["value"] == ""
    assert first[("a", "reset")]["detail"] == '{"reason": "erasure"}'

    ch.run(S.write_reset, **reset)
    second = ch.state()
    for key in first:
        assert second[key]["written_at"] > first[key]["written_at"], key
    (count,) = ch.run("SELECT count() AS n FROM loom.chunk_vector_state WHERE org = 'o'")
    assert int(count["n"]) == 4


@needs_clickhouse
def test_an_erasures_pending_drop_is_found_until_its_second_reset(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    reset = {"org": "o", "ns": ["a", "b"], "actor": "process:erasure"}
    ch.run(S.write_reset, **reset, detail='{"drop": "pending", "reason": "erasure"}')
    ch.run(S.write_reset, org="o", ns=["c"], actor="w", detail='{"reason": "erasure"}')
    assert [r["namespace"] for r in ch.run(S.pending_drops, org="o")] == ["a", "b"]
    assert ch.run(S.pending_drops, org="other") == []

    # No other request is written over a drop that is still to come: the erasure's
    # resume finds its namespaces by the row, and its second reset is the later one.
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    ch.run(S.write_reset, org="o", ns=["a", "c"], actor="w", detail='{"reason": "erasure"}')
    ch.run(S.write_reset_every_index, detail='{"reason": "reembed"}', actor="r")
    assert [r["namespace"] for r in ch.run(S.pending_drops, org="o")] == ["a", "b"]
    (count,) = ch.run(
        "SELECT count() AS n FROM loom.chunk_vector_state "
        "WHERE org = 'o' AND namespace = 'c' AND slot = 'reset'"
    )
    assert int(count["n"]) == 2  # the namespace with no drop to come took its row

    ch.run(S.write_reset, **reset, detail='{"drop": "done", "reason": "erasure"}')
    assert ch.run(S.pending_drops, org="o") == []
    ch.run(S.write_reset_every_index, detail='{"reason": "reembed"}', actor="r")
    assert ch.state()[("a", "reset")]["detail"] == '{"reason": "reembed"}'


_RESET_AHEAD = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, detail, actor, written_at) "
    "SELECT {org:String}, arrayJoin({ns:Array(String)}), 'reset', {detail:String}, 'ahead', "
    "now64(3) + toIntervalHour(1)"
)


@needs_clickhouse
def test_a_reset_replaces_one_written_by_a_clock_that_is_ahead(tmp_path: Path) -> None:
    """The replica that runs a reset can be behind the one that wrote the slot's newest
    row. The later request still wins: an erasure's second reset ends its pending drop,
    and a rebuild's reset is the one read after it."""
    ch = _Local(tmp_path)
    pending, done = (
        '{"drop": "pending", "reason": "erasure"}',
        '{"drop": "done", "reason": "erasure"}',
    )
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    ch.run(_RESET_AHEAD, org="o", ns=["a", "b"], detail=pending)
    ch.run(_RESET_AHEAD, org="other", ns=["c"], detail=pending)  # another org's slot
    ahead = ch.state()[("a", "reset")]["written_at"]

    ch.run(S.write_reset, org="o", ns=["a", "b", "c"], actor="x", detail=done)

    assert ch.run(S.pending_drops, org="o") == []
    state = ch.state()
    assert {state[(ns, "reset")]["detail"] for ns in ("a", "b", "c")} == {done}
    assert state[("a", "reset")]["written_at"] > ahead
    assert state[("c", "reset")]["written_at"] < ahead  # no reset before it: the clock's time
    assert [r["namespace"] for r in ch.run(S.pending_drops, org="other")] == ["c"]

    ch.run(S.write_reset_every_index, detail='{"reason": "reembed"}', actor="r")
    after = ch.state()[("a", "reset")]
    assert after["detail"] == '{"reason": "reembed"}'
    assert after["written_at"] > state[("a", "reset")]["written_at"]


def test_a_state_write_names_every_column_of_the_table() -> None:
    """Under `FINAL` the newest row of a slot is served whole, so a write that left a
    column out would land that column's default over the value the slot held. The one
    column left to its default is the document table's `vector_class`: every slot these
    statements write is a bare name, the documents class's, which is that default, and
    the memory table has no such column."""
    named = re.findall(r"\w+", index_state._STATE_COLUMNS)
    assert named == column_names("memory_vector_state")
    assert named == [c for c in column_names("chunk_vector_state") if c != "vector_class"]
    declared = columns("chunk_vector_state")["vector_class"]
    assert declared == "LowCardinality(String) DEFAULT 'documents'"
    for statement in (S.write_method, S.write_reset, S.write_reset_every_index):
        assert statement.startswith(
            f"INSERT INTO loom.chunk_vector_state {index_state._STATE_COLUMNS} "
        )


def test_the_index_columns_are_listed_once() -> None:
    """The batch insert and the statements that copy inside ClickHouse name the same
    columns, in the table's order, the copies with the retention stamps after them: a
    copy within a namespace copies them, a revision copy gives them."""
    stamped = [*docs.INDEX_COLUMNS, *STAMP_COLUMNS]
    assert stamped == column_names("chunk_vectors") and docs.INDEX_COLUMNS[-1] == "created_at"
    assert repo._COPIED == ", ".join(stamped)
    copies = (repo.FILL_VERSIONS, repo.FILL_VERSIONS_UNEXPIRED)
    given = (repo.COPY_REVISION, repo.COPY_REVISION_SHOWN, repo.COPY_REVISIONS)
    for statement in (*copies, *given):
        assert statement.startswith(f"INSERT INTO loom.chunk_vectors ({repo._COPIED}) ")
    for statement in given:
        assert f"c.embedding, {repo._GIVEN} FROM loom.chunk_ivf AS c " in statement


@needs_clickhouse
def test_an_embedding_rebuild_resets_every_namespace_whose_method_is_hnsw(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    ch.run(_METHOD_ROW, org="o", ns="b", value="hnsw", at=-60)
    ch.run(_METHOD_ROW, org="o", ns="b", value="brute_force", at=0)  # turned off since
    ch.run(_METHOD_ROW, org="p", ns="a", value="hnsw", at=0)

    ch.run(S.write_reset_every_index, detail='{"reason": "reembed"}', actor="r")

    resets = ch.run(
        "SELECT org, namespace, detail, actor FROM loom.chunk_vector_state FINAL "
        "WHERE slot = 'reset' ORDER BY org, namespace"
    )
    assert resets == [
        {"org": "o", "namespace": "a", "detail": '{"reason": "reembed"}', "actor": "r"},
        {"org": "p", "namespace": "a", "detail": '{"reason": "reembed"}', "actor": "r"},
    ]


@needs_clickhouse
async def test_the_rows_holding_a_value_are_read_with_their_model_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest row of the slot in each namespace, where it holds the value, with the
    model its detail names: in ClickHouse and in Postgres alike."""
    rows = [
        ("o", "a", "copy/documents", vi.BACKFILLING, '{"model": "m1", "cursor": "x"}', -60),
        ("o", "a", "copy/documents", vi.READY, '{"model": "m1"}', 0),  # ready since
        ("o", "b", "copy/documents", vi.READY, '{"model": "m1"}', -60),
        ("o", "b", "copy/documents", vi.BACKFILLING, '{"model": "m1"}', 0),
        ("p", "c", "copy/documents", vi.BACKFILLING, "{}", 0),
        ("p", "c", "generation", vi.BACKFILLING, '{"model": "m1"}', 0),
    ]
    ch = _Local(tmp_path)
    for org, ns, slot, value, detail, at in rows:
        ch.run(
            "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, "
            "written_at) SELECT {org:String}, {ns:String}, {slot:String}, {value:String}, "
            "{detail:String}, now64(3) + toIntervalSecond({at:Int32})",
            org=org,
            ns=ns,
            slot=slot,
            value=value,
            detail=detail,
            at=at,
        )
    held = [("o", "b", "m1"), ("p", "c", "")]
    kept = KeptCH(tmp_path)
    found = await index_state.models_holding(
        DOCUMENT_INDEX, "copy/documents", vi.BACKFILLING, ch=kept
    )
    assert sorted(found) == held

    db = FakePg().install(monkeypatch)
    for org, ns, slot, value, detail, _at in sorted(rows, key=lambda r: r[-1]):
        db.put(org, ns, slot, value, json.loads(detail))
    found = await index_state.models_holding(DOCUMENT_INDEX, "copy/documents", vi.BACKFILLING)
    assert sorted(found) == held
    assert db.statements() == [pg_state.MODELS_HOLDING]


@needs_clickhouse
async def test_a_search_reads_each_copys_model_and_rows_from_the_org_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of an org's state gives each row's model and total beside its value, in
    ClickHouse and in Postgres alike, so a search reads what a copy holds with no other
    detail of its row: the model it was filled with, and the rows by which the search
    bounds the copies it reads whole. A row whose detail names no model gives none."""
    rows = [
        ("o", "a", "copy/documents", vi.READY, '{"model": "m1", "total": 12, "copied": 11}'),
        ("o", "b", "copy/documents", vi.BACKFILLING, '{"model": "m1", "cursor": "x"}'),
        ("o", "c", vi.METHOD, vi.HNSW, "{}"),
        ("p", "d", "copy/documents", vi.READY, '{"model": "m2", "total": 3}'),
    ]
    want = {
        ("a", "copy/documents"): index_state.SlotVectors("m1", 12),
        ("b", "copy/documents"): index_state.SlotVectors("m1", 0),
    }
    ch = _Local(tmp_path)
    for org, ns, slot, value, detail in rows:
        ch.run(
            "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, "
            "written_at) SELECT {org:String}, {ns:String}, {slot:String}, {value:String}, "
            "{detail:String}, now64(3)",
            org=org,
            ns=ns,
            slot=slot,
            value=value,
            detail=detail,
        )
    read = await index_state.read_state(DOCUMENT_INDEX, "o", ch=KeptCH(tmp_path))
    assert index_state._State(read, frozenset(), 0).vectors == want

    db = FakePg().install(monkeypatch)
    for org, ns, slot, value, detail in rows:
        db.put(org, ns, slot, value, json.loads(detail))
    read = await index_state.read_state(DOCUMENT_INDEX, "o")
    assert index_state._State(read, frozenset(), 0).vectors == want
    assert db.statements() == [pg_state.STATE]


@needs_clickhouse
def test_the_wait_is_what_is_left_of_the_fill_limit(tmp_path: Path) -> None:
    """On ClickHouse's clock: nothing with no build row, nothing when the last fill
    started longer ago than a fill statement may run, the rest of the limit otherwise,
    and the whole limit when the fill start cannot be read."""
    ch = _Local(tmp_path)

    def wait(*namespaces: str) -> float:
        (row,) = ch.run(S.fill_wait, org="o", ns=list(namespaces))
        return int(row["wait_ms"] or 0) / 1000

    def build(namespace: str, ago: int | None, raw: str = "") -> None:
        started = raw or ch.run(_FILL_STARTED, ago=ago)[0]["t"]
        detail = json.dumps({vi.FILL_STARTED_AT: started} if ago != -1 else {})
        ch.run(_BUILD_ROW, org="o", ns=namespace, detail=detail)

    assert wait("a", "b") == 0.0  # no build row at all
    build("idle", -1)  # a build that never filled
    assert wait("idle") == 0.0
    build("old", vi.FILL_TIME_LIMIT_SECONDS + 60)
    assert wait("old") == 0.0
    build("recent", 80)
    assert 30.0 <= wait("recent") <= 40.0
    assert 30.0 <= wait("old", "recent", "idle") <= 40.0  # the longest of the scope
    assert wait("old") == 0.0  # another namespace's fill is not waited for
    build("garbled", None, raw="not a time")
    assert wait("garbled") == float(vi.FILL_TIME_LIMIT_SECONDS)
    ch.run(_BUILD_ROW, org="other", ns="old", detail=ch.state()[("recent", "build")]["detail"])
    assert wait("old") == 0.0  # another org's build of the same namespace name


_METHOD_AHEAD = _METHOD_ROW.replace("toIntervalSecond({at:Int32})", "toIntervalHour({at:Int32})")


@needs_clickhouse
def test_a_method_set_replaces_the_one_held_whatever_clock_wrote_it(tmp_path: Path) -> None:
    """The op's `method` row is newer than the row the namespace holds, also one a
    replica whose clock is ahead wrote, and a method set twice is two rows: the second
    is not dropped as a duplicate of the first. Another namespace's and another org's
    rows are neither read nor replaced."""
    ch = _Local(tmp_path)
    ch.run(_METHOD_AHEAD, org="o", ns="a", value="hnsw", at=1)
    ch.run(_METHOD_AHEAD, org="other", ns="a", value="hnsw", at=1)
    ahead = ch.state()[("a", "method")]["written_at"]

    ch.run(S.write_method, org="o", ns="a", value="brute_force", actor="user:ada")
    ch.run(S.write_method, org="o", ns="b", value="hnsw", actor="user:ada")

    state = ch.state()
    assert state[("a", "method")]["value"] == "brute_force"
    assert state[("b", "method")]["value"] == "hnsw"
    assert state[("a", "method")]["written_at"] > ahead > state[("b", "method")]["written_at"]
    assert ch.state("other")[("a", "method")]["value"] == "hnsw"
    ch.run(S.write_method, org="o", ns="a", value="brute_force", actor="user:ada")
    written = ch.run(
        "SELECT value, actor, detail FROM loom.chunk_vector_state "
        "WHERE org = 'o' AND namespace = 'a' AND slot = 'method' ORDER BY written_at"
    )
    assert written == [
        {"value": "hnsw", "actor": "", "detail": "{}"},
        {"value": "brute_force", "actor": "user:ada", "detail": "{}"},
        {"value": "brute_force", "actor": "user:ada", "detail": "{}"},
    ]


_GRAPH_ROW = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, written_at) "
    "SELECT {org:String}, {ns:String}, 'build', {value:String}, {detail:String}, now64(3)"
)


@needs_clickhouse
def test_the_ready_graphs_are_the_ready_indexes_of_every_namespace(tmp_path: Path) -> None:
    """The room in the memory budget that is taken: the graphs of the namespaces whose
    method is `hnsw` and whose index is ready, or has been and is catching up, in every
    org, each under its own key. An index that was never ready, a held one and one whose
    method was turned off take none."""
    ch = _Local(tmp_path)
    ready_at = ch.run(_FILL_STARTED, ago=60)[0]["t"]

    def index(org: str, ns: str, value: str, graph: int, *, was_ready: bool = False) -> None:
        detail: dict[str, Any] = {"graph_bytes": graph}
        if was_ready:
            detail[vi.READY_AT] = ready_at
        ch.run(_METHOD_ROW, org=org, ns=ns, value="hnsw", at=0)
        ch.run(_GRAPH_ROW, org=org, ns=ns, value=value, detail=json.dumps(detail))

    def graphs() -> dict[tuple[str, str, str], int]:
        states = [vi.index_state(r) for r in ch.run(S.build_states)]
        return budget.ready_graphs(DOCUMENT_INDEX, states)

    assert graphs() == {}  # an empty table holds no graph
    index("o", "mine", "ready", 1)
    index("p", "mine", "ready", 100)  # another org's index shares the cache
    index("o", "catching-up", "building", 1000, was_ready=True)
    index("o", "building", "building", 10_000)
    index("o", "held", "held", 50_000)
    index("o", "failed", "failed", 100_000)
    index("o", "off", "ready", 1_000_000)
    ch.run(_METHOD_ROW, org="o", ns="off", value="brute_force", at=1)
    table = DOCUMENT_INDEX.index_table
    assert graphs() == {
        (table, "o", "mine"): 1,
        (table, "p", "mine"): 100,
        (table, "o", "catching-up"): 1000,
    }


@needs_clickhouse
def test_a_graph_a_build_keeps_serving_is_read_and_counted_in_place_of_its_own(
    tmp_path: Path,
) -> None:
    """A worn index built again keeps its graph serving: the state read flags its build
    row (`SlotValues.serving_graphs`), the set op's sums count that graph's recorded
    figure in place of the build's own, and the pass's room counts it and, once the
    budget admitted the build, the build's own graphs beside it. A build whose searches
    scan meanwhile is neither flagged nor counted."""
    ch = _Local(tmp_path)
    graph = {"rows": 10, vi.GRAPH_BYTES: 30}
    merging = {vi.STAGING: True, "phase": vi.PHASE_MERGE, vi.GRAPH_BYTES: 7}
    serving = {**merging, vi.SERVING: vi.HNSW, vi.GRAPH: graph}

    def index(ns: str, value: str, detail: dict[str, Any]) -> None:
        ch.run(_METHOD_ROW, org="o", ns=ns, value="hnsw", at=0)
        ch.run(_GRAPH_ROW, org="o", ns=ns, value=value, detail=json.dumps(detail))

    def room() -> dict[str, int]:
        states = [vi.index_state(r) for r in ch.run(S.build_states)]
        return {ns: n for (_, _, ns), n in budget.ready_graphs(DOCUMENT_INDEX, states).items()}

    index("serving", vi.BUILDING, serving)
    index("held", vi.HELD, {**serving, vi.GRAPH: {**graph, vi.GRAPH_BYTES: 40}})
    index("scanning", vi.BUILDING, {**merging, vi.SERVING: vi.BRUTE_FORCE})
    index("ready", vi.READY, {vi.SERVING: vi.HNSW, vi.GRAPH_BYTES: 100})

    values = index_state.SlotValues.of_rows(ch.run(S.state, org="o"))
    assert values.serving_graphs == {("serving", vi.BUILD), ("held", vi.BUILD)}
    (held,) = ch.run(S.graph_bytes_held, org="o", ns="serving")
    assert (int(held["org_bytes"]), int(held["namespace_bytes"])) == (170, 30)
    assert room() == {"serving": 30, "held": 40, "ready": 100}
    index("serving", vi.BUILDING, {**serving, "phase": vi.PHASE_VERIFY})  # admitted
    assert room() == {"serving": 37, "held": 40, "ready": 100}


@needs_clickhouse
def test_a_graph_a_move_keeps_serving_is_read_and_counted(tmp_path: Path) -> None:
    """A move away from a graph keeps it serving until its check passes: the state read
    names the move and flags the graph, and the set op's sums count it though the
    `method` row no longer says `hnsw`. A move whose check passed counts nothing: the
    build drops the graph once no search reads it."""
    ch = _Local(tmp_path)
    graph = {"rows": 10, vi.GRAPH_BYTES: 30}
    held = {"method": "exact", vi.SERVING: vi.HNSW, vi.GRAPH: graph}
    ch.run(_METHOD_ROW, org="o", ns="moving", value="exact", at=0)
    ch.run(_GRAPH_ROW, org="o", ns="moving", value=vi.QUEUED, detail=json.dumps(held))
    passed = {"method": "ivf", vi.SERVING: "ivf", vi.GRAPH: graph}
    ch.run(_METHOD_ROW, org="o", ns="moved", value="ivf", at=0)
    ch.run(_GRAPH_ROW, org="o", ns="moved", value=vi.READY, detail=json.dumps(passed))

    values = index_state.SlotValues.of_rows(ch.run(S.state, org="o"))
    assert values.serving_graphs == {("moving", vi.BUILD)}
    assert values.moves == {("moving", vi.BUILD): vi.Move("exact", vi.HNSW)}
    (bytes_held,) = ch.run(S.graph_bytes_held, org="o", ns="moving")
    assert (int(bytes_held["org_bytes"]), int(bytes_held["namespace_bytes"])) == (30, 30)


@needs_clickhouse
def test_a_graph_of_the_class_default_is_asked_for_by_its_reset_and_build_row(
    tmp_path: Path,
) -> None:
    """With no `method` override, a reset and a build row naming `hnsw` ask for the
    namespace's graph (`vi.asks_graph`): the state read, the embedding rebuild's reset
    and the budget's sums take it as they take an `hnsw` method row. A build row with no
    reset, as a pass leaves one behind an erasure, one that names no method, and one
    beside a scan's method row ask for nothing."""
    ch = _Local(tmp_path)
    graph = json.dumps({"method": "hnsw", vi.GRAPH_BYTES: 10})
    ch.run(_METHOD_ROW, org="o", ns="set", value="hnsw", at=0)
    ch.run(_GRAPH_ROW, org="o", ns="set", value="ready", detail=json.dumps({vi.GRAPH_BYTES: 1}))
    for ns in ("auto", "cleared", "left", "other", "scan"):
        detail = json.dumps({vi.GRAPH_BYTES: 100}) if ns == "other" else graph
        ch.run(_GRAPH_ROW, org="o", ns=ns, value="ready", detail=detail)
    ch.run(_METHOD_ROW, org="o", ns="cleared", value="default", at=0)
    ch.run(_METHOD_ROW, org="o", ns="scan", value="codes_first", at=0)
    reset = {"org": "o", "detail": '{"reason": "auto"}', "actor": "x"}
    ch.run(S.write_reset, ns=["auto", "cleared", "other", "scan"], **reset)

    asked = {"set", "auto", "cleared"}
    rows = ch.run(S.state, org="o")
    assert vi.indexed_namespaces(rows) == asked
    assert index_state.SlotValues.of_rows(rows).graphs == asked
    assert {s.namespace for s in map(vi.index_state, ch.run(S.build_states)) if s.asks_graph()} == (
        asked
    )
    (held,) = ch.run(S.graph_bytes_held, org="o", ns="auto")
    assert (int(held["org_bytes"]), int(held["namespace_bytes"])) == (21, 10)
    ch.run(S.write_reset_every_index, detail='{"reason": "reembed"}', actor="r")
    reembedded = {
        ns for (ns, slot), r in ch.state().items() if slot == vi.RESET and "reembed" in r["detail"]
    }
    assert reembedded == asked


@needs_clickhouse
def test_the_build_state_holds_when_the_build_row_was_written(tmp_path: Path) -> None:
    ch = _Local(tmp_path)
    ch.run(_METHOD_ROW, org="o", ns="a", value="hnsw", at=0)
    (row,) = ch.run(S.build_state, org="o", ns="a")
    assert vi.index_state(row).build_written_at is None

    ch.run(_BUILD_ROW, org="o", ns="a", detail="{}")
    (row,) = ch.run(S.build_state, org="o", ns="a")
    written = ch.state()[("a", "build")]["written_at"]
    assert str(vi.index_state(row).build_written_at)[:19] == str(written)[:19]


# --- The state under the Postgres authority ---

NOW_MS = 1_800_000_000_000


def test_a_postgres_reset_locks_its_rows_in_the_byte_order_of_the_key() -> None:
    """Two resets that share rows take their row locks in one order whatever the
    database's collation, so they queue instead of deadlocking; a held reset is kept
    by containment, which is never NULL (tests/integration/test_chunk_vector_state_pg.py
    runs both). The restore reset alone is written over a pending drop, and resets the
    `ivf` indexes too: their centroids are in ClickHouse and their `generation` rows in
    Postgres."""
    assert 'ORDER BY ns COLLATE "C"' in pg_state.WRITE_RESET
    every = pg_state.WRITE_RESET_EVERY_INDEX
    restore = pg_state.WRITE_RESTORE_RESET
    unless_pending = (
        " WHERE EXCLUDED.detail ? 'drop' OR NOT t.detail @> "
        '\'{"drop": "pending", "reason": "erasure"}\'::jsonb'
    )
    for sql in (every, restore):
        assert 'ORDER BY b.org COLLATE "C", b.namespace COLLATE "C"' in sql
    for sql in (pg_state.WRITE_RESET, every):
        assert sql.endswith(unless_pending)
    assert "b.value IN ('hnsw')) " in every
    assert "b.value IN ('hnsw', 'ivf')) " in restore
    assert every.replace("('hnsw')", "('hnsw', 'ivf')") == restore + unless_pending


@needs_clickhouse
def test_a_stamp_reads_as_clickhouse_reads_it() -> None:
    stamps = [
        "2026-03-04 05:06:07.089",  # toString(now64(3, 'UTC')), what every writer stamps
        "2026-03-04 05:06:07",
        "2026-03-04T05:06:07.089Z",
        "",
        "garbage",
        "2026-13-04 05:06:07",
    ]
    rows = run(
        [],
        "SELECT v, toUnixTimestamp64Milli(parseDateTime64BestEffortOrNull(v, 3, 'UTC')) AS ms "
        "FROM (SELECT arrayJoin({vals:Array(String)}) AS v)",
        {"vals": stamps},
    )
    clickhouse = {r["v"]: None if r["ms"] is None else int(r["ms"]) for r in rows}
    assert {v: vi.stamp_ms(v) for v in stamps} == clickhouse
    assert clickhouse["2026-03-04 05:06:07.089"] is not None
    assert vi.stamp_ms(17) is None and vi.stamp_ms(None) is None


@needs_clickhouse
def test_the_graph_bytes_read_as_clickhouse_reads_them() -> None:
    """The whole number the build writes, and values neither store counts."""
    values = [
        "12",
        "0",
        "-3",
        "-3.5",
        '"abc"',
        "true",
        "null",
        "[1]",
        "18446744073709551615",
        "18446744073709551616",  # past an unsigned 64-bit integer
    ]
    rows = run(
        [],
        "SELECT v, JSONExtractUInt(concat('{\"graph_bytes\": ', v, '}'), 'graph_bytes') AS n "
        "FROM (SELECT arrayJoin({vals:Array(String)}) AS v)",
        {"vals": values},
    )
    clickhouse = {r["v"]: int(r["n"]) for r in rows}
    assert {v: vi.graph_bytes(json.loads(v)) for v in values} == clickhouse
    assert vi.graph_bytes(None) == 0  # a build row without the key
    # ClickHouse would read 12 from each; no writer writes either.
    assert vi.graph_bytes("12") == vi.graph_bytes(12.7) == 0


@needs_clickhouse
def test_a_pending_drop_reads_as_clickhouse_reads_it() -> None:
    """A missing or non-string `reason` or `drop` is not pending."""
    details = [
        {"reason": vi.RESET_ERASURE, "drop": vi.DROP_PENDING},
        {"reason": vi.RESET_ERASURE, "drop": vi.DROP_PENDING, "by": "x"},
        {"reason": vi.RESET_ERASURE},
        {"drop": vi.DROP_PENDING},
        {"reason": vi.RESET_ERASURE, "drop": "done"},
        {"reason": [vi.RESET_ERASURE], "drop": vi.DROP_PENDING},
        {"reason": vi.RESET_ERASURE, "drop": None},
        {},
    ]
    texts = [json.dumps(d) for d in details]
    rows = run(
        [],
        f"SELECT detail, {index_state._PENDING_DETAIL} AS pending "
        "FROM (SELECT arrayJoin({vals:Array(String)}) AS detail)",
        {"vals": texts},
    )
    clickhouse = {r["detail"]: bool(r["pending"]) for r in rows}
    assert {t: vi.reset_pending(d) for t, d in zip(texts, details, strict=True)} == clickhouse
    assert [vi.reset_pending(d) for d in details] == [True, True] + [False] * 6


def _ago(ms: int) -> str:
    """A stamp `ms` before NOW_MS, as a writer stamps one."""
    return vi.from_epoch_ms(NOW_MS - ms).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def test_the_postgres_rows_read_as_the_build_state() -> None:
    detail = {"reset": NOW_MS - 4_000, "graph_bytes": 7, vi.STARTED_AT: _ago(3_000)}
    pending = {"reason": vi.RESET_ERASURE, "drop": vi.DROP_PENDING}
    rows = [
        {"slot": vi.METHOD, "value": vi.HNSW, "detail": {}, "written_ms": NOW_MS - 5_000},
        {"slot": vi.RESET, "value": "", "detail": pending, "written_ms": NOW_MS - 4_000},
        {"slot": vi.BUILD, "value": vi.BUILDING, "detail": detail, "written_ms": NOW_MS - 1_000},
        {"slot": vi.PURGE, "value": "", "detail": {}, "written_ms": NOW_MS - 2_500},
        {
            "slot": vi.PURGE_DUE,
            "value": "",
            "detail": {"due_at": _ago(-60_000)},
            "written_ms": NOW_MS - 1_500,
        },
    ]
    other = {"slot": vi.RESET, "value": "", "detail": {"reason": 5}, "written_ms": NOW_MS - 2_000}
    unread = {"slot": vi.PURGE_DUE, "value": "", "detail": {"due_at": "x"}, "written_ms": NOW_MS}
    raw = [{"org": "o", "namespace": "a", **r} for r in rows]
    raw.append({"org": "o", "namespace": "b", **other})
    raw.append({"org": "o", "namespace": "c", **unread})
    a, b, c = (vi.index_state(r) for r in vi.build_rows(raw, NOW_MS))

    assert a == vi.IndexState(
        org="o",
        namespace="a",
        method=vi.HNSW,
        method_age_ms=5_000,
        reset=NOW_MS - 4_000,
        reset_pending=True,
        build=vi.BUILDING,
        build_age_ms=1_000,
        detail=detail,
        ages_ms={vi.STARTED_AT: 3_000},
        build_written_at=vi.from_epoch_ms(NOW_MS - 1_000),
        reset_reason=vi.RESET_ERASURE,
        purge_age_ms=2_500,
        purge_due_age_ms=1_500,
        purge_due_past_ms=-60_000,  # the window closes in a minute
    )
    assert b == vi.IndexState("o", "b", "", 0, NOW_MS - 2_000, False, "", 0, {}, {})
    # a close that is no time: the request is read, its close is not
    assert (c.purge_age_ms, c.purge_due_age_ms, c.purge_due_past_ms) == (None, 0, None)
    assert vi.build_rows([], NOW_MS) == []


def test_the_fill_wait_is_what_is_left_of_the_limit_since_the_newest_start() -> None:
    assert vi.fill_wait_ms([], NOW_MS, 60) == 0
    assert vi.fill_wait_ms([_ago(10_000)], NOW_MS, 60) == 50_000
    assert vi.fill_wait_ms([_ago(100_000), _ago(10_000)], NOW_MS, 60) == 50_000
    assert vi.fill_wait_ms([_ago(100_000)], NOW_MS, 60) == 0
    assert vi.fill_wait_ms([_ago(-5_000)], NOW_MS, 60) == 60_000  # a clock that is ahead
    # a start that is no time waits the whole limit
    assert vi.fill_wait_ms(["garbage", _ago(100_000)], NOW_MS, 60) == 60_000
    assert vi.fill_wait_ms([""], NOW_MS, 60) == 60_000


def test_a_detail_keeps_text_postgres_cannot_store_and_refuses_such_a_key() -> None:
    """A cursor or a sampled key copies a chunk key, which may hold a NUL character or
    a lone surrogate: each goes in base64 and comes back exactly."""
    held = {
        "cursor": "doc://a\x00b",
        "sampled": [["k\ud800", 1, 1], ["k", 2, 1]],
        "n": 3,
        "nested": {"c": "\x00", "d": None},
    }
    kept = pg_state.encoded(json.dumps(held))
    text = json.dumps(kept)
    assert "\\u0000" not in text and "\\ud800" not in text  # what jsonb refuses
    assert kept["n"] == 3 and kept["sampled"][1] == ["k", 2, 1]
    assert pg.restore_text(kept) == held
    for refused in ("[1]", '"x"', '{"a\\u0000": 1}', '{"x": [{"\\ud800": 1}]}'):
        with pytest.raises(ValueError):
            pg_state.encoded(refused)


async def test_a_name_postgres_cannot_store_has_no_state_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def record(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", record)
    monkeypatch.setattr(pg, "execute", record)
    monkeypatch.setattr(pg, "execute_in_transaction", record)
    bad = "a\x00b"
    assert await pg_state.read_state(bad) == []
    assert await pg_state.org_build_states(bad) == []
    assert await pg_state.build_state("o", bad) == vi.index_state({"org": "o", "namespace": bad})
    assert await pg_state.pending_drops(bad) == []
    assert await pg_state.fill_wait_seconds(bad, None, slot=vi.BUILD, limit_s=60) == 0.0
    assert await pg_state.fill_wait_seconds("o", [bad], slot=vi.BUILD, limit_s=60) == 0.0
    assert await pg_state.read_slots([vi.BUILD], org="o", namespace=bad) == ([], 0)
    await pg_state.write_method(bad, "ns", vi.HNSW, actor="a")
    await pg_state.write_reset("o", [bad], detail="{}", actor="a")
    await pg_state.write_build("o", bad, vi.BUILDING, detail="{}", actor="a")
    await pg_state.write_terms(bad, "ns", "filling", detail="{}", actor="a")
    await pg_state.write_terms_reset("o", bad, actor="a")
    assert sent == []
    with pytest.raises(ValueError):
        await pg_state.read_slots([vi.BUILD], namespace="a")  # a namespace of no org
    assert sent == []

    # the storable names are reset once each, and an actor Postgres cannot store is blank
    await pg_state.write_reset("o", [bad, "b", "b"], detail='{"reason": "x"}', actor="\ud800")
    assert sent == [(pg_state.WRITE_RESET, ("o", ["b"], {"reason": "x"}, ""))]


async def test_a_shadow_keeps_no_build_method_or_slot_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A derived shadow is scanned beside its target, never indexed, clustered or copied:
    each state writer refuses one before any statement, on either authority. A write that
    empties a shadow's slot row, keeping and stamping nothing, passes, so a row a build
    that does not know shadows wrote can be cleared."""
    sent: list[str] = []

    class _Client:
        async def execute(self, sql: str, **_: Any) -> None:
            sent.append(sql)

    async def pg_write(*args: Any, **_: Any) -> None:
        sent.append("postgres")

    monkeypatch.setattr(index_state, "_default_client", _Client)
    for name in ("write_build", "write_method", "write_slot"):
        monkeypatch.setattr(pg_state, name, pg_write)
    shadow = "docs~derived"
    for authority in (False, True):
        monkeypatch.setattr(index_state, "in_postgres", lambda spec, on=authority: on)
        with pytest.raises(ValueError, match="derived shadow"):
            await index_state.write_build(
                DOCUMENT_INDEX, "o", shadow, vi.BUILDING, detail="{}", actor="a"
            )
        with pytest.raises(ValueError, match="derived shadow"):
            await index_state.write_method(DOCUMENT_INDEX, "o", shadow, vi.HNSW, actor="a")
        with pytest.raises(ValueError, match="derived shadow"):
            await index_state.write_slot(
                DOCUMENT_INDEX, "o", shadow, "copy/documents", vi.READY, detail="{}", actor="a"
            )
        with pytest.raises(ValueError, match="derived shadow"):
            await index_state.write_slot(
                DOCUMENT_INDEX, "o", shadow, "copy/documents", "", detail='{"a": 1}', actor="a"
            )
        for kept in ({"keep": ["generation"]}, {"stamp": ["checked_at"]}):
            with pytest.raises(ValueError, match="derived shadow"):
                await index_state.write_slot(
                    DOCUMENT_INDEX,
                    "o",
                    shadow,
                    "copy/documents",
                    "",
                    detail="{}",
                    actor="a",
                    **kept,
                )
    assert sent == []
    for authority in (False, True):
        monkeypatch.setattr(index_state, "in_postgres", lambda spec, on=authority: on)
        await index_state.write_slot(
            DOCUMENT_INDEX, "o", shadow, "copy/documents", "", detail="{}", actor="a"
        )
    assert len(sent) == 2 and sent[1] == "postgres"


@needs_clickhouse
def test_the_copy_backfill_lists_no_shadow() -> None:
    """`COPY_NAMESPACES`, the back-fill's walk order and the upgrade check's list, names
    every namespace holding live vectors of the model but a derived shadow, whose chunks
    the copy never holds."""
    rows = [("docs", "a", "m"), ("docs", "b", "m"), ("docs~derived", "a", "m"), ("wiki", "a", "x")]
    insert = (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, embedding_model, "
        "embedding_dim, embedding) VALUES "
        + ", ".join(
            f"('o', '{ns}', '{uri}', 0, '{model}', 3072, arrayWithConstant(3072, 0.5))"
            for ns, uri, model in rows
        )
    )
    got = run([EMBEDDINGS[0], ddl("chunks"), insert], vi.COPY_NAMESPACES, {"model": "m"})
    assert [(r["namespace"], int(r["n"])) for r in got] == [("docs", 2)]


async def test_the_document_callers_of_the_org_state_read_its_three_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres's read of an org's state returns namespace, slot and value: every caller of
    the document index's cached or fresh rows (the state, the indexed namespaces, the
    pending drop and a purge request's method check) answers on them as on ClickHouse's
    rows, which also hold each detail and version."""
    full = [
        {"namespace": "a", "slot": vi.METHOD, "value": vi.HNSW},
        {"namespace": "a", "slot": vi.BUILD, "value": vi.READY, "detail": '{"model": "m"}'},
        {"namespace": "b", "slot": vi.METHOD, "value": vi.BRUTE_FORCE},
        {"namespace": "b", "slot": vi.BUILD, "value": vi.READY},
        {"namespace": "c", "slot": vi.METHOD, "value": vi.BRUTE_FORCE},
        {"namespace": "c", "slot": vi.BUILD, "value": vi.OFF},
        {"namespace": "d", "slot": vi.RESET, "value": "", "detail": '{"reason": "erasure"}'},
        {"namespace": "e", "slot": "terms", "value": "ready", "detail": '{"suspects": [1]}'},
        # an `ivf` namespace's build owns the `build` row, and it holds no graph
        {"namespace": "f", "slot": vi.METHOD, "value": vi.IVF},
        {"namespace": "f", "slot": vi.BUILD, "value": vi.CLUSTERING},
    ]
    for r in full:
        r.update(detail=r.get("detail", "{}"), written_at="2026-03-04 05:06:07.089")
    narrow = [{k: r[k] for k in ("namespace", "slot", "value")} for r in full]

    async def answers(rows: list[dict[str, Any]]) -> Any:
        state = index_state._State(rows, vi.indexed_namespaces(rows), 0)

        async def cached(spec: Any, org: str, *, fresh: bool = False) -> index_state._State:
            return state

        monkeypatch.setattr(index_state, "_state", cached)
        drops = {ns: vi.drop_to_come(rows, ns) for ns in "abcdef"}
        purges = {ns: await index_state._has_method(DOCUMENT_INDEX, "o", ns) for ns in "abcdef"}
        return state.indexed, state.values, drops, purges

    got = await answers(narrow)
    assert got == await answers(full)
    assert got[2] == dict.fromkeys("abcdef", False) | {"b": True}
    # a purge request is written for a namespace with a method row
    assert got[3] == dict.fromkeys("abcdef", False) | dict.fromkeys("abcf", True)


def test_only_the_memory_indexes_read_the_build_targets() -> None:
    """`build_targets` reads each build row's detail, which Postgres's read of an org's
    state leaves out: only `index_targets` calls it on the org's rows, of the index's own
    `build` row, and only for the memory indexes and the class indexes, whose state stays
    in ClickHouse. A document caller would find no target, so no document write would get
    an index row."""
    call = re.compile(r"(?<![\w.])(?:\w+\.)*(index_targets|build_targets)\((\w*)")
    calls = {
        (path, m.group(1), m.group(2))
        for path, text in _sources().items()
        for line in text.splitlines()
        if not line.lstrip().startswith(("async def ", "def "))
        for m in call.finditer(line)
    }
    assert calls == {
        ("server/core/vectors/index/state.py", "build_targets", "state"),
        ("server/memory/store/vector_index.py", "index_targets", "MEMORY_INDEX"),
        ("server/core/vectors/index/class_index.py", "index_targets", "index"),
        ("server/memory/store/chunk_vector_index.py", "index_targets", "MEMORY_CHUNK_INDEX"),
    }
    index_targets = (ROOT / STORE).read_text().split("async def index_targets(")[1]
    assert "build_targets(state.rows, spec.slot(BUILD))" in index_targets.split("\nasync def ")[0]


def test_a_search_reads_no_namespace_that_holds_only_postings_rows() -> None:
    """ClickHouse's build state groups every slot, so a namespace that holds only
    postings rows is an all-empty state; Postgres's build-slot reads leave it out. A
    search asks the same of either."""
    ready = vi.index_state(
        {"org": "o", "namespace": "a", "method": vi.HNSW, "build": vi.READY, "build_detail": "{}"}
    )
    empty = [vi.index_state({"org": "o", "namespace": ns}) for ns in ("p", "q")]
    without = index_state.Verified({"a": ready}, 0, 0, 0.0)
    padded = index_state.Verified({s.namespace: s for s in [ready, *empty]}, 0, 0, 0.0)
    for ns in ("a", "p", "q", "z"):
        assert padded.indexed(ns) == without.indexed(ns) == (ns == "a")
    assert padded.refusal("a", model="m", width=4) == without.refusal("a", model="m", width=4)
