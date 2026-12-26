"""The recount of the label removal summary (`server/memory/workers/label_upkeep.py`,
`server/memory/store/label_removals.py`): each entry due a count is counted over every
table whose rows carry it, estimated by its head rows, and written back whole, cleared
only at no row; a failed count, or an unfinished erasure that may reach the target, leaves
the target's entries as they were, and the target rests; a cleared entry rows carry
again, and one rows carry that the summary lacks, are repaired and counted; a pass starts
at the org the last one did not finish.

The summary's `est_rows` and `cleared` decide no read: the predicate applies every lapsed
entry, cleared or not (tests/unit/test_label_lapse.py)."""

from __future__ import annotations

import logging
import math
import re
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import grant_cache, label_scope, pg
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.label_scope import SummaryEntry
from server.core.naming import shadow_of
from server.erasure.store import steps_pg
from server.knowledge.domain.item_links import ENDS_TABLE
from server.memory.store import label_removals as store
from server.memory.store import label_sets
from server.memory.workers import label_upkeep
from server.workers import pass_context
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.schema_ddl import column_names, engine, tables

ORG = "acme"
WAITED = sequential_quorum_insert_settings()


@dataclass
class _CH(RecordingCH):
    """A recording client that keeps the settings each statement was sent with."""

    sent: list[tuple[str, dict[str, Any] | None]] = field(default_factory=list)

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
        self.sent.append((sql, kw.get("settings")))
        return await super().query_all(sql, params, **kw)

    async def insert(self, table: str, rows: Any, settings: Any = None, **kw: Any) -> None:
        self.sent.append((table, settings))
        await super().insert(table, rows, settings, **kw)


def _entry(**over: Any) -> dict[str, Any]:
    row = {
        "namespace": "t",
        "removed_namespace": "n",
        "incarnation": 0,
        "rule": "everyone",
        "est_rows": 0,
        "cleared": 0,
        "counted_at": naive_utc_now(),
        "actor": "sa:writer",
    }
    return {**row, **over}


def _counts(table: str, n: int, *, heads: int | None = None) -> Any:
    """Answer a count of `table` with `n` rows for every entry asked, `heads` of them
    head rows (all of them by default)."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if table not in sql:
            return []
        held = n if heads is None else heads
        return [{"entry": e, "heads": held, "carried": n} for e in params["entries"]]

    return answer


@dataclass
class _Ledger:
    """The unfinished erasures the ledger answers, and each read of it."""

    unfinished: list[dict[str, Any]] = field(default_factory=list)
    asked: list[tuple[Any, ...]] = field(default_factory=list)


@pytest.fixture(autouse=True)
def no_rest() -> Iterator[None]:
    """No target rests from an earlier test."""
    label_upkeep._resting.clear()
    yield
    label_upkeep._resting.clear()


@pytest.fixture(autouse=True)
def ledger(monkeypatch: pytest.MonkeyPatch) -> _Ledger:
    """No unfinished erasure, unless a test adds one."""
    held = _Ledger()

    async def unfinished_reaching(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        held.asked.append((*args, kw))
        return list(held.unfinished)

    monkeypatch.setattr(label_upkeep.ledger_reads, "unfinished_reaching", unfinished_reaching)
    return held


def _world(
    monkeypatch: pytest.MonkeyPatch,
    *candidates: dict[str, Any],
    carried: int = 0,
    heads: int | None = None,
) -> _CH:
    repaired: list[int] = []
    moved: list[tuple[str, str]] = []

    async def changed(org: str, subjects: Any = None, *, kind: str = "") -> None:
        moved.append((org, kind))

    monkeypatch.setattr(label_upkeep, "record_label_summary_repaired", repaired.append)
    monkeypatch.setattr(grant_cache, "changed", changed)
    ch = _CH(strict=False)
    ch.repaired = repaired  # type: ignore[attr-defined]
    ch.moved = moved  # type: ignore[attr-defined]
    ch.on("ORDER BY counted_at", list(candidates))
    ch.on("AND namespace IN {names:Array(String)}", list(candidates))
    ch.on("SELECT entry, count() AS n", _counts("loom.memory FINAL", carried, heads=heads))
    ch.install(monkeypatch)
    return ch


async def test_an_entry_rows_carry_is_never_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an entry whose estimate was lowered to 0 is cleared while a row still
    carries it, twice over: its estimate is repaired to the count instead."""
    for _ in range(2):
        ch = _world(monkeypatch, _entry(est_rows=0), carried=1)
        out = await label_upkeep.recount_pass(ORG)
        [written] = ch.inserted("label_removals")
        assert (written["est_rows"], written["cleared"]) == (1, 0)
        assert (out["entries"], out["cleared"], out["repaired"]) == (1, 0, 0)


@pytest.mark.parametrize(
    ("heads", "carried", "est_rows"),
    [
        pytest.param(1, 51, 1, id="a-document-and-its-chunks"),
        pytest.param(0, 4, 4, id="dependent-rows-alone"),
    ],
)
async def test_an_entry_is_estimated_by_the_head_rows_that_carry_it(
    monkeypatch: pytest.MonkeyPatch, heads: int, carried: int, est_rows: int
) -> None:
    """Fails when a head's dependent rows (its chunks, embeddings, fields) are counted as
    rows of their own beside it, which a revoke's preview would show as rows it hides; or
    when an entry only dependent rows carry is cleared or estimated at 0, which reads as
    not counted yet."""
    ch = _world(monkeypatch, _entry(est_rows=0), carried=carried, heads=heads)
    await label_upkeep.recount_pass(ORG)
    [written] = ch.inserted("label_removals")
    assert (written["est_rows"], written["cleared"]) == (est_rows, 0)
    [sql] = [sql for sql, _ in ch.sent if "count() AS n" in sql]
    for table in store.counted_tables():
        head = int(table in label_scope.LABELLED_TABLES)
        assert f"SELECT entry, count() AS n, {head} AS head\nFROM {table}" in sql


async def test_an_entry_no_row_carries_is_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a clear leaves every process holding the entry live: a write that carries
    it then writes no summary entry, and the clear stands while the write's row carries
    the entry."""
    ch = _world(monkeypatch, _entry(est_rows=5), carried=0)
    out = await label_upkeep.recount_pass(ORG)
    [written] = ch.inserted("label_removals")
    assert (written["est_rows"], written["cleared"], written["actor"]) == (0, 1, "sa:writer")
    assert out["cleared"] == 1
    assert ch.moved == [(ORG, namespace_labels.REMOVALS)]  # type: ignore[attr-defined]


async def test_clears_in_many_targets_of_an_org_move_its_watermark_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass moves the org's removal watermark once per target it clears in:
    each move makes every process read the org's whole summary again, and under the
    Postgres authority holds the org's memory commits behind its policy lock."""
    targets = ("t1", "t2", "t3")
    ch = _world(monkeypatch, *(_entry(namespace=t, est_rows=5) for t in targets), carried=0)
    out = await label_upkeep.recount_pass(ORG)
    assert sorted(r["namespace"] for r in ch.inserted("label_removals")) == list(targets)
    assert out["cleared"] == 3
    assert ch.moved == [(ORG, namespace_labels.REMOVALS)]  # type: ignore[attr-defined]


async def test_a_watermark_move_that_fails_is_a_failed_leg_of_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a move of the org's removal watermark that keeps failing leaves no mark
    on the pass: the clears stand and the worker's status shows nothing wrong."""
    ch = _world(monkeypatch, _entry(est_rows=5), carried=0)

    async def changed(org: str, subjects: Any = None, *, kind: str = "") -> None:
        raise TimeoutError("Code: 159. Timeout exceeded")

    monkeypatch.setattr(grant_cache, "changed", changed)
    ctx = pass_context.begin(label_upkeep.WORKER)
    try:
        out = await label_upkeep.recount_pass(ORG)
    finally:
        pass_context.clear()
    assert len(ch.inserted("label_removals")) == 1 and out["cleared"] == 1
    assert ctx.count == 1
    assert ctx.failures[0][:2] == ("label summary clears", "TimeoutError")


@pytest.mark.parametrize("rebuild", [True, False], ids=["a-rebuild", "a-daily-count"])
async def test_a_count_that_adds_an_entry_and_clears_one_moves_the_watermark_once(
    monkeypatch: pytest.MonkeyPatch, rebuild: bool
) -> None:
    """Fails when a target's count that adds one entry and clears another moves the org's
    removal watermark twice: the added entry's move follows the write, so it covers the
    clear too."""
    old = naive_utc_now() - timedelta(days=2)
    ch = _world(monkeypatch, _entry(est_rows=4, counted_at=old), carried=0)

    def carried(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        n = {"m#3:public": 2}
        if "loom.memory FINAL" not in sql:
            return []
        return [{"entry": e, "heads": n[e], "carried": n[e]} for e in params["entries"] if e in n]

    route = type(ch._routes[0])
    ch._routes[:0] = [
        route("SELECT DISTINCT entry", lambda sql, _: [{"entry": "m#3:public"}], None),
        route("SELECT entry, count() AS n", carried, None),
    ]
    if rebuild:
        out = await label_upkeep.rebuild_target(ORG, "t")
    else:
        out = await label_upkeep.recount_pass(ORG)
    assert (out["cleared"], out["added"]) == (1, 1)
    assert ch.moved == [(ORG, namespace_labels.REMOVALS)]  # type: ignore[attr-defined]


async def test_a_recheck_of_a_fresh_clear_that_finds_no_row_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a recheck of an entry a count cleared minutes ago writes it again: the
    write would land over a re-open a labelled write made since, and keep the entry due
    at every pass."""
    fresh = naive_utc_now() - timedelta(minutes=5)
    ch = _world(monkeypatch, _entry(cleared=1, counted_at=fresh), carried=0)
    out = await label_upkeep.recount_pass(ORG)
    assert ch.inserted("label_removals") == []
    assert (out["entries"], out["cleared"]) == (0, 0)
    assert ch.moved == []  # type: ignore[attr-defined]
    # A day on, the daily count writes the clear again: the passes within RECHECK_SECONDS
    # count it once more, each writing nothing while no row carries it, then it waits a day.
    old = naive_utc_now() - timedelta(days=2)
    ch = _world(monkeypatch, _entry(cleared=1, counted_at=old), carried=0)
    await label_upkeep.recount_pass(ORG)
    [written] = ch.inserted("label_removals")
    assert (written["cleared"], written["counted_at"] > old) == (1, True)


async def test_a_failed_count_leaves_the_entries(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a count that timed out writes anything for its target, or stops the
    pass before the next target."""
    ch = _world(monkeypatch, _entry(namespace="t1"), _entry(namespace="t2"))

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if params["t"] == "t1":
            raise TimeoutError("Code: 159. Timeout exceeded")
        return _counts("loom.memory ", 2)(sql, params)

    ch._routes[-1].answer = answer
    with caplog.at_level(logging.WARNING):
        out = await label_upkeep.recount_pass(ORG)
    assert [r["namespace"] for r in ch.inserted("label_removals")] == ["t2"]
    assert out["stopped"] == 1
    assert "label summary recount of t1 stopped; entries left as they were" in caplog.text


@pytest.mark.parametrize("why", ["failed", "erasing"])
async def test_a_target_left_as_it_was_rests(
    monkeypatch: pytest.MonkeyPatch, ledger: _Ledger, why: str
) -> None:
    """Fails when a target whose count failed, or that an unfinished erasure may reach, is
    taken again at the next pass: each try may take most of a pass, and its entries, the
    oldest counted, would take the place of every entry due after them."""
    ch = _world(monkeypatch, _entry(namespace="t1"), _entry(namespace="t2"), carried=1)
    if why == "erasing":
        ledger.unfinished.append(
            {"erasure_id": "e1", "scope_type": "namespace", "scope_value": "t1"}
        )
    else:

        def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if params["t"] == "t1":
                raise TimeoutError("Code: 159. Timeout exceeded")
            return _counts("loom.memory ", 1)(sql, params)

        ch._routes[-1].answer = answer
    for org in (ORG, ORG, "beta"):
        await label_upkeep.recount_pass(org)
    due_reads = [c.params["skip"] for c in ch.calls if "ORDER BY counted_at" in c.sql]
    # The next pass leaves `t1` out of the org's due read, and no other org's.
    assert due_reads == [[], ["t1"], []]


async def test_a_pass_starts_at_the_org_the_last_one_did_not_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when every pass starts at the first org by name: the orgs before one whose
    counts outlast a pass would keep it, and every org after it, from being counted. A
    pass cut inside an org starts the next one at the org after it."""
    began: list[tuple[str, str]] = []
    room = iter([math.inf, math.inf, 0.0])

    async def work_refused() -> set[str]:
        return set()

    async def orgs(*, refused: Any) -> list[str]:
        return ["acme", "beta", "gamma"]

    async def recount(org: str) -> Counter[str]:
        began.append((org, pass_context.current_cursor()))
        return Counter(entries=1)

    monkeypatch.setattr(label_upkeep.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(label_upkeep.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(store, "orgs", orgs)
    monkeypatch.setattr(label_upkeep, "recount_pass", recount)
    monkeypatch.setattr(label_upkeep.pass_context, "time_left", lambda: next(room))
    ctx = pass_context.begin(label_upkeep.WORKER, resume_cursor="beta")
    try:
        out = await label_upkeep._pass()
    finally:
        pass_context.clear()
    assert began == [("beta", "gamma"), ("gamma", "acme")]
    # Cut before `acme`, which the next pass starts at.
    assert (out["left"], ctx.cursor) == (1, "acme")
    # An org gone since is passed over for the next one by name.
    assert label_upkeep._from(["acme", "beta", "gamma"], "b") == ["beta", "gamma", "acme"]


@pytest.mark.parametrize(
    "age",
    [
        pytest.param(timedelta(minutes=5), id="a-fresh-clear-a-row-landed-after"),
        pytest.param(timedelta(days=2), id="a-day-old-clear"),
    ],
)
async def test_a_cleared_entry_carried_again_is_reopened(
    monkeypatch: pytest.MonkeyPatch, age: timedelta
) -> None:
    """Fails when a cleared entry that rows carry stays cleared: a revoke's dry run then
    leaves its target out. A fresh clear's recheck finds the row a write that took the
    entry as live stored after the count that cleared it."""
    ch = _world(monkeypatch, _entry(cleared=1, counted_at=naive_utc_now() - age), carried=3)
    out = await label_upkeep.recount_pass(ORG)
    [written] = ch.inserted("label_removals")
    assert (written["est_rows"], written["cleared"]) == (3, 0)
    assert out["repaired"] == 1 and ch.repaired == [1]  # type: ignore[attr-defined]


async def test_an_entry_rows_carry_and_the_summary_lacks_is_added(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = naive_utc_now() - timedelta(days=2)
    ch = _world(monkeypatch, _entry(est_rows=4, counted_at=old), carried=2)
    ch._routes.insert(
        0,
        type(ch._routes[0])(
            "SELECT DISTINCT entry",
            lambda sql, _: (
                [{"entry": "n#0:everyone"}, {"entry": "m#3:public"}, {"entry": "x"}]
                if "loom.memory\n" in sql
                else []
            ),
            None,
        ),
    )
    out = await label_upkeep.recount_pass(ORG)
    written = {
        (r["removed_namespace"], r["incarnation"], r["rule"]): r
        for r in ch.inserted("label_removals")
    }
    assert set(written) == {("n", 0, "everyone"), ("m", 3, "public")}
    added = written["m", 3, "public"]
    assert (added["est_rows"], added["cleared"], added["actor"]) == (2, 0, label_upkeep.ACTOR)
    assert out["repaired"] == 1 and ch.repaired == [1]  # type: ignore[attr-defined]
    # Every process reads the summary again, so the added entry hides its rows everywhere.
    assert ch.moved == [(ORG, namespace_labels.REMOVALS)]  # type: ignore[attr-defined]


async def test_a_recount_that_adds_or_clears_no_entry_moves_no_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass that only re-counts entries every process already holds, or
    re-opens one, makes every process read the summary again."""
    old = naive_utc_now() - timedelta(days=2)
    ch = _world(monkeypatch, _entry(cleared=1, counted_at=old), carried=3)
    await label_upkeep.recount_pass(ORG)
    assert ch.moved == []  # type: ignore[attr-defined]


async def test_an_org_whose_due_entries_cannot_be_read_leaves_the_others(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when one org's failed read of its due entries ends the pass for every org
    after it."""
    monkeypatch.setattr(label_upkeep, "record_label_summary_repaired", lambda n: None)

    async def work_refused() -> set[str]:
        return set()

    async def orgs(*, refused: Any) -> list[str]:
        return ["acme", "beta"]

    async def candidates(org: str, **_: Any) -> list[Any]:
        if org == "acme":
            raise TimeoutError("Code: 159. Timeout exceeded")
        return [label_scope.summary_entry(_entry(est_rows=0))]

    async def count(org: str, target: str, entries: Any) -> dict[str, int]:
        return dict.fromkeys(entries, 1)

    async def write(org: str, entries: Any) -> None:
        written.extend((org, e.target) for e in entries)

    written: list[tuple[str, str]] = []
    monkeypatch.setattr(label_upkeep.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(label_upkeep.org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(store, "orgs", orgs)
    monkeypatch.setattr(store, "candidates", candidates)
    monkeypatch.setattr(store, "count_carriers", count)
    monkeypatch.setattr(store, "write_entries", write)
    with caplog.at_level(logging.WARNING):
        out = await label_upkeep._pass()
    assert written == [("beta", "t")]
    assert (out["entries"], out["stopped"]) == (1, 1)
    assert "label summary recount of org acme stopped" in caplog.text


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "left"),
    [
        pytest.param("namespace", "t", True, id="the-target"),
        pytest.param("namespace_list", "not a list", True, id="an-unreadable-list"),
        pytest.param("namespace", "other", False, id="another-namespace"),
    ],
)
async def test_a_target_an_unfinished_erasure_may_reach_is_left_as_it_was(
    monkeypatch: pytest.MonkeyPatch, ledger: _Ledger, scope_type: str, scope_value: str, left: bool
) -> None:
    """Fails when the recount writes the entries of a target an erasure deletes, read
    before or during it: the write would bring them back once the erasure ran. The
    ledger is asked after the count, for the erasures unfinished since the entries were
    read."""
    ledger.unfinished.append(
        {"erasure_id": "e1", "scope_type": scope_type, "scope_value": scope_value}
    )
    before = int(time.time())
    ch = _world(monkeypatch, _entry(), carried=1)
    out = await label_upkeep.recount_pass(ORG)
    assert bool(ch.inserted("label_removals")) is not left
    assert out["erasing"] == int(left)
    [(org, target, user, since, margin, kw)] = ledger.asked
    assert (org, target, user, kw) == (ORG, "t", "", {"skip_abandoned": True})
    assert before <= since <= int(time.time()) and margin > 0


def test_a_recount_is_no_write_an_erasure_replay_counts() -> None:
    """Fails when an erasure replay dates the summary's writes by `counted_at`, which every
    recount moves: a node holding an erased namespace's entries would then count them as
    writes after the erasure and refuse to run it again."""
    assert "loom.label_removals" not in steps_pg._WRITE_TIMES


async def test_a_rebuild_counts_every_entry_held_and_adds_every_one_carried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rebuild leaves out an entry the summary holds or one the target's rows
    carry that it lacks."""
    ch = _world(monkeypatch, _entry(est_rows=4), carried=2)
    ch._routes.insert(
        0,
        type(ch._routes[0])(
            "SELECT DISTINCT entry",
            lambda sql, _: [{"entry": "n#0:everyone"}, {"entry": "m#3:public"}],
            None,
        ),
    )
    out = await label_upkeep.rebuild_target(ORG, "t")
    written = {
        (r["removed_namespace"], r["rule"]): r["est_rows"] for r in ch.inserted("label_removals")
    }
    assert written == {("n", "everyone"): 2, ("m", "public"): 2}
    assert (out["entries"], out["repaired"]) == (2, 1)


@pytest.mark.parametrize("bound", ["summary", "rows"])
async def test_a_rebuild_at_a_read_bound_refuses_with_nothing_written(
    monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """Fails when a rebuild whose read of the summary, or of the entries the rows carry,
    met its bound recounts the part it read."""
    ch = _world(monkeypatch, _entry(est_rows=4), carried=2)
    if bound == "summary":
        many = [_entry(removed_namespace=f"n{i}") for i in range(namespace_labels.ENTRIES_READ_MAX)]
        ch._routes.insert(
            0, type(ch._routes[0])("AND namespace IN {names:Array(String)}", many, None)
        )
        refusal: type[Exception] = namespace_labels.LabelStateUnavailable
    else:
        many = [{"entry": f"n{i}#0:everyone"} for i in range(store.CARRIED_MAX)]
        ch._routes.insert(0, type(ch._routes[0])("SELECT DISTINCT entry", many, None))
        refusal = store.CarriedPastBound
    with pytest.raises(refusal):
        await label_upkeep.rebuild_target(ORG, "t")
    assert ch.inserted("label_removals") == []


async def test_the_reads_and_the_write_take_their_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a written entry is not a waited insert, or a count may run unbounded or
    read a replica behind."""
    ch = _world(monkeypatch, _entry(), carried=1)
    await label_upkeep.recount_pass(ORG)
    sent = dict(ch.sent)
    assert sent[store.REMOVALS] == WAITED
    # One statement counts the target over every table, so its time bound is the count's.
    [count] = [s for sql, s in ch.sent if "count() AS n" in sql]
    assert count and count["max_execution_time"] == 120
    assert count["select_sequential_consistency"] == 1
    [sql] = [sql for sql, _ in ch.sent if "count() AS n" in sql]
    assert all(f"FROM {table}" in sql for table in store.counted_tables())


async def test_a_written_entry_carries_every_column(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the summary gains a column a writer's row does not set, the recount's
    or a labelled write's: a re-insert would land its default over the value the entry
    held."""
    columns = set(label_sets.REMOVAL_COLUMNS)
    assert columns == set(column_names("label_removals")) - {"version"}
    ch = RecordingCH().install(monkeypatch)
    entry = SummaryEntry("t", "n", 0, "everyone", 1, False, naive_utc_now(), "sa:x")
    await store.write_entries(ORG, [entry])
    await label_sets.insert_removals(ORG, "t", [(("n", 0, "everyone"), None)], actor="sa:x")
    recounted, written = ch.inserted("label_removals")
    assert set(recounted) == set(written) == columns


_FIELDS = (
    "INSERT INTO loom.memory_record_fields (org, namespace, schema_name, record_id,"
    " field_name, field_type, reach_removed) SELECT '{org}', 't', 's', generateUUIDv4(),"
    " toString(number), 'string', ['{entry}'] FROM numbers({n})"
)


# A facet row, a derived row, of the target carrying `{entry}`.
_FACET = (
    "INSERT INTO loom.document_facets (org, namespace, field, value, source_uri, value_type,"
    " rule_id, revision, actor, source_class, reach_removed) VALUES ('{org}', 't', 'f', 'v',"
    " 'u2', 'keyword', 'r', 1, 'sa:writer', 'derived', ['{entry}'])"
)


def _carrying_setup() -> list[str]:
    """Every counted table, where a document and three field rows carry one entry, two
    field rows alone carry another and a facet row alone a third."""
    return [
        "SET enable_quantized_codec = 1",
        *(ddl(t.removeprefix("loom.")) for t in store.counted_tables()),
        "INSERT INTO loom.documents (org, namespace, source_uri, reach_removed)"
        f" VALUES ('{ORG}', 't', 'u1', ['n#0:everyone'])",
        _FIELDS.format(org=ORG, entry="n#0:everyone", n=3),
        _FIELDS.format(org=ORG, entry="m#1:public", n=2),
        _FACET.format(org=ORG, entry="d#0:everyone"),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_count_tells_head_rows_from_dependent_ones_against_the_tables() -> None:
    """Run against every counted table. Fails when the statement does not run, counts a
    dependent or derived row as a head row, or leaves out an entry only a derived row
    carries, which a count would then clear while the row still carries it."""
    params = {
        "org": ORG,
        "t": "t",
        "shadow": shadow_of("t"),
        "entries": ["n#0:everyone", "m#1:public", "d#0:everyone"],
    }
    rows = run(_carrying_setup(), store.count_sql(store.counted_tables()), params)
    assert {r["entry"]: (int(r["heads"]), int(r["carried"])) for r in rows} == {
        "n#0:everyone": (1, 4),
        "m#1:public": (0, 2),
        "d#0:everyone": (0, 1),
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_read_of_what_a_target_carries_finds_an_entry_only_a_derived_row_carries() -> None:
    """Run against every counted table. Fails when the daily read of the entries a
    target's rows carry leaves out one only a derived row carries: the summary would never
    gain it, and the row would be read as if its removal held."""
    params = {"org": ORG, "t": "t", "shadow": shadow_of("t"), "cap": store.CARRIED_MAX}
    rows = run(_carrying_setup(), store.carried_sql(store.counted_tables()), params)
    assert {r["entry"] for r in rows} == {"n#0:everyone", "m#1:public", "d#0:everyone"}


# A version of head `k`; the version a test writes carries `{entry}`.
_VERSION = (
    "INSERT INTO loom.memory_versions (org, namespace, memory_key, version, reach_removed)"
    " VALUES ('{org}', 't', 'k', {version}, {removed})"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_entry_only_an_earlier_version_carries_is_counted_and_read() -> None:
    """Run against every counted table, where head `k` no longer carries an entry its
    second version, stored twice, does, as a rollback to the first version leaves it.
    Fails when the count clears the entry, counts the version as a head row or counts it
    twice, or when the read of what a target carries leaves it out: history and as-of
    reads serve the version under the entry, so a revoke dry run would omit the target."""
    setup = [
        *_carrying_setup(),
        f"INSERT INTO loom.memory (org, namespace, memory_key) VALUES ('{ORG}', 't', 'k')",
        _VERSION.format(org=ORG, version=1, removed="[]"),
        _VERSION.format(org=ORG, version=2, removed="['v#0:everyone']"),
        _VERSION.format(org=ORG, version=2, removed="['v#0:everyone']"),
        _VERSION.format(org=ORG, version=3, removed="[]"),
    ]
    tables = store.counted_tables()
    count = {"org": ORG, "t": "t", "shadow": shadow_of("t"), "entries": ["v#0:everyone"]}
    rows = run(setup, store.count_sql(tables), count)
    assert [(r["entry"], int(r["heads"]), int(r["carried"])) for r in rows] == [
        ("v#0:everyone", 0, 1)
    ]
    carried = {"org": ORG, "t": "t", "shadow": shadow_of("t"), "cap": store.CARRIED_MAX}
    assert "v#0:everyone" in {r["entry"] for r in run(setup, store.carried_sql(tables), carried)}


def test_a_count_reads_every_table_whose_rows_carry_removals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a table whose schema has `reach_removed` is in neither the tables a
    count reads nor those it leaves out for a stated reason (`_UNCOUNTED`), or when the
    count and `loom reconcile` read different tables: a table added later would carry
    entries a count never sees, and a count would clear one its rows still carry."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    carrying = {f"loom.{t}" for t in tables() if "reach_removed" in column_names(t)}
    assert label_sets.CARRYING_TABLES == carrying
    assert set(store.counted_tables()) == carrying - store._UNCOUNTED
    # The link ends, which `item_links` counts.
    assert store._UNCOUNTED == {ENDS_TABLE}


async def test_under_the_postgres_authority_its_tables_are_counted_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count reads ClickHouse's copy of a table Postgres holds, leaves out
    the document or thread heads Postgres holds, or counts a thread head, a derived row, as
    a head row; or when the read of what a target carries leaves those heads out."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    answers = {
        "loom.memory_current": [{"entry": "n#0:everyone", "n": 2}],
        "loom.knowledge_heads": [{"entry": "n#0:everyone", "n": 1}],
        "loom.conversation_threads": [
            {"entry": "n#0:everyone", "n": 5},
            {"entry": "d#0:everyone", "n": 3},
        ],
    }
    asked: list[str] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        asked.append(sql)
        return next((rows for t, rows in answers.items() if f"FROM {t}," in sql), [])

    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    ch = _CH(strict=False)
    ch.install(monkeypatch)
    counted = await store.count_carriers(ORG, "t", ["n#0:everyone", "d#0:everyone"])
    assert counted == {"n#0:everyone": 3, "d#0:everyone": 3}
    [sql] = [sql for sql, _ in ch.sent if "count() AS n" in sql]
    for held in store._PG_HELD:
        assert re.search(rf"FROM {re.escape(held)}\b", sql) is None
    assert await store.distinct_carried(ORG, "t") == {"n#0:everyone", "d#0:everyone"}
    for held in ("loom.knowledge_heads", "loom.conversation_threads"):
        assert sum(f"FROM {held}," in sql for sql in asked) == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_due_read_takes_new_old_and_freshly_cleared_entries() -> None:
    """Run against the table. Fails when the due read leaves out an entry no count has
    estimated, one last counted a day ago, cleared or not, or one a count cleared within
    `RECHECK_SECONDS`; or takes one counted since with its estimate, or a clear older than
    the recheck and younger than a day."""
    entries = {
        "new": "0, 0, now64(3)",
        "estimated": "4, 0, now64(3) - INTERVAL 1 HOUR",
        "day_old": "4, 0, now64(3) - INTERVAL 2 DAY",
        "fresh_clear": "0, 1, now64(3) - INTERVAL 5 MINUTE",
        "settled_clear": f"0, 1, now64(3) - INTERVAL {store.RECHECK_SECONDS + 60} SECOND",
        "day_old_clear": "0, 1, now64(3) - INTERVAL 2 DAY",
    }
    setup = [
        ddl("label_removals"),
        *(
            "INSERT INTO loom.label_removals (org, namespace, removed_namespace, incarnation,"
            f" rule, est_rows, cleared, counted_at) VALUES ('{ORG}', 't', '{n}', 0,"
            f" 'everyone', {values})"
            for n, values in entries.items()
        ),
    ]
    params = {"org": ORG, "cap": store.RECOUNT_ENTRIES_PER_PASS, "skip": []}
    due = {r["removed_namespace"] for r in run(setup, store._CANDIDATES_SQL, params)}
    assert due == {"new", "day_old", "fresh_clear", "day_old_clear"}


@pytest.mark.parametrize("table", sorted(store.counted_tables()))
def test_a_count_reads_final_exactly_on_a_replacing_table(table: str) -> None:
    """Fails when a count leaves FINAL off a ReplacingMergeTree table (it would count old
    versions, and never clear) or sets it on a MergeTree one."""
    replacing = engine(table.removeprefix("loom.")) == "ReplacingMergeTree"
    assert (f"{table} FINAL" in store._count_sql(table)) is replacing
