"""An ad hoc call `{source, sql}` resolves without a read upstream: a source the caller
cannot read answers as a missing operation, a source whose ad hoc SQL is off and a
statement whose text breaks a guard rule are refused with the operations to use and a
schema excerpt, and anything else runs as a leg that sends the target's plan of the
statement first, judges it, and only then runs the statement, marked `generated`, in a
reply an answer's checks keep as a proven query when the answer cites it."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Coroutine
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.assistant.app import agent, evidence, runtime
from server.assistant.app.tools import Receipt
from server.assistant.domain import live_cites
from server.assistant.domain.answer_set import AnswerSet
from server.clients import upstream_draw
from server.core import read_envelope, upstream_budget
from server.core.errors import ValidationError
from server.core.read_envelope import ReplyBudget
from server.live.api.models import CALL_SHAPE, LiveCallIn, LiveQueryInput
from server.live.app import broker, handles, query, registrations
from server.live.app.engines import clickhouse
from server.live.domain import digests, jsonrows, outcomes, sqltext
from server.live.domain.guard import GuardRefusal
from server.live.domain.model import (
    EngineAnswer,
    Estimate,
    Leg,
    LegContext,
    LegResult,
    LegStats,
    Limits,
    Registration,
    SourceRow,
    Spec,
)
from server.settings import settings
from tests.fixtures.live.clickhouse import (
    HANG,
    ScriptedClient,
    ch_operation,
    clickhouse_registration,
    compact,
    source_row,
)
from tests.fixtures.live.handles import MemoryHandles
from tests.fixtures.live.registrations import ScriptedReach, reach
from tests.unit.test_live_clickhouse_runner import client as client  # the fixture

TREES = Path(__file__).resolve().parents[1] / "fixtures" / "live" / "query_trees"
# The runner's own read of its row, which the `client` fixture replaces.
LEG_ROW = registrations.leg_row
OP = ch_operation()
REG = clickhouse_registration()
COUNT = "SELECT count() AS n FROM db.events WHERE day = today()"


@pytest.fixture(autouse=True)
def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "live_sql_enabled", True)
    monkeypatch.setattr(settings, "live_sql_approval_role", "admin")


# ---- the call path


class SqlEngine:
    """An ad hoc runner that answers the count rows `values` under the leg's `max_rows`
    (one row by default), or what the test scripts."""

    def __init__(self) -> None:
        self.legs: list[Leg] = []
        self.answer: EngineAnswer | None = None
        self.values: list[list[Any]] = [[3]]

    async def __call__(self, leg: Leg, ctx: LegContext, /) -> EngineAnswer:
        self.legs.append(leg)
        if self.answer is not None:
            return self.answer
        builder = jsonrows.TableBuilder(
            [("n", "UInt64")],
            fields=None,
            max_bytes=1 << 20,
            max_rows=leg.max_rows,
            reserve=broker.reserve_result_bytes,
        )
        for raw in self.values:
            if not builder.add(raw):
                break
        return EngineAnswer(
            table=builder.build(exact=builder.stopped is None),
            bytes=builder.bytes,
            stats=LegStats(elapsed_ms=1, upstream_calls=2),
        )


@pytest.fixture
def engine() -> SqlEngine:
    return SqlEngine()


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> ScriptedReach:
    who = reach(hidden=False)
    monkeypatch.setattr(query, "current_auth", lambda: None)
    monkeypatch.setattr(broker, "request_reach", lambda auth: who)
    return who


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch, engine: SqlEngine) -> dict[tuple[str, str], SourceRow]:
    """The stored rows by (namespace, name), each enabled by a namespace admin, `OP`
    approved on each."""
    held = {
        (ns, "events"): source_row(clickhouse_registration(namespace=ns), ad_hoc_sql=30)
        for ns in ("team", "hidden")
    }

    async def row(org: str, namespace: str, name: str, *, fresh: bool = False) -> Any:
        return held.get((namespace, name))

    async def active_spec(reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {OP.id: OP})

    monkeypatch.setattr(registrations, "row", row)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    monkeypatch.setattr(
        query.engines,
        "adapter",
        lambda e: (
            SimpleNamespace(
                runner=None, adhoc_runner=engine, adhoc_field="sql", dialect="clickhouse"
            )
            if e == "clickhouse"
            else None
        ),
    )
    return held


async def _ask(**call: Any) -> Any:
    out = await query.handle_live_query(LiveQueryInput(org="acme", calls=[LiveCallIn(**call)]))
    [answer] = out.calls
    return answer


async def test_a_statement_runs_as_a_generated_leg(
    caller: ScriptedReach, rows: dict[Any, SourceRow], engine: SqlEngine
) -> None:
    call = await _ask(source="team/events", sql=COUNT)
    assert (call.status, call.op, call.generated) == ("ok", "team/events", True)
    assert call.statement_digest == digests.statement_digest(COUNT)
    assert call.operation_digest is None
    assert call.rows == [{"n": 3}]
    [leg] = engine.legs
    assert (leg.kind, leg.statement, leg.operation, leg.named) == ("sql", COUNT, None, True)


async def test_an_ad_hoc_result_is_receipted_and_its_handle_holds_no_statement(
    caller: ScriptedReach,
    rows: dict[Any, SourceRow],
    engine: SqlEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = MemoryHandles().install(monkeypatch)
    monkeypatch.setattr(handles, "utc_now", held.now)
    engine.values = [[i] for i in range(3_000)]
    sent = LiveCallIn(source="team/events", sql=COUNT, max_rows=2_000, format="table")
    with read_envelope.bind_budget(ReplyBudget(chars=4_000, bound_by="call")):
        out = await query.handle_live_query(
            LiveQueryInput(org="acme", calls=[sent], handle_ttl_s=60)
        )
    [call] = out.calls
    assert call.receipt is not None
    assert (call.receipt.op, call.receipt.params) == ("team/events", {})
    assert call.receipt.rows == 2_000
    [leg] = engine.legs
    assert leg.max_rows == 2_000
    # The rows past the reply are stored, with neither the statement nor its digest.
    assert call.cut is not None and call.cut.next is not None and call.handle is not None
    head, *_ = held.of(call.handle.id)
    assert (head["op_address"], head["call"], head["digest"]) == ("team/events", "", "")
    # Expired, the handle names no call that makes it again, even to the caller that made it.
    held.skew = timedelta(seconds=61)
    with pytest.raises(ValidationError) as expired:
        await query.handle_live_query(LiveQueryInput(org="acme", handle=call.handle.id))
    assert expired.value.extra["reason"] == "handle_expired"
    assert "next" not in expired.value.extra


async def test_two_statements_that_answer_the_same_rows_have_two_receipts(
    caller: ScriptedReach, rows: dict[Any, SourceRow], engine: SqlEngine
) -> None:
    """Fails when an ad hoc receipt leaves its statement out: a citation of the result of
    one statement would then match the result of another that read the same rows."""
    other = "SELECT count() AS n FROM db.events WHERE day = yesterday()"
    first = await _ask(source="team/events", sql=COUNT)
    second = await _ask(source="team/events", sql=other)
    assert first.rows == second.rows == [{"n": 3}]
    assert first.receipt is not None and second.receipt is not None
    assert first.receipt.params_digest == digests.statement_digest(COUNT)
    assert second.receipt.params_digest == digests.statement_digest(other)
    assert first.receipt.digest != second.receipt.digest
    # The same statement again: the same receipt.
    again = await _ask(source="team/events", sql=COUNT)
    assert again.receipt is not None and again.receipt.digest == first.receipt.digest


async def test_an_answer_keeps_the_statement_it_cites_from_the_live_reply_and_no_other(
    caller: ScriptedReach,
    rows: dict[Any, SourceRow],
    engine: SqlEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the reply the live handler answers stops carrying what an answer's checks
    bind a cited statement by (its source address, `generated`, an answered status and
    the statement's digest): every answer would then keep no proven query, and no other
    test would fail. The call the answer does not cite is not kept, and what both read is
    handed on."""
    other = "SELECT count() AS n FROM db.events WHERE day = yesterday()"
    sent = [{"source": "team/events", "sql": COUNT}, {"source": "team/events", "sql": other}]
    arguments = {"org": "acme", "calls": sent}
    out = await query.handle_live_query(LiveQueryInput.model_validate(arguments))
    result = live_cites.annotate(out.model_dump(mode="json"))
    cited, uncited = live_cites.calls(result)
    assert cited["cite"] != uncited["cite"]
    kept: list[tuple[list[str], frozenset[str]]] = []
    tasks: list[Coroutine[Any, Any, Any]] = []

    async def keep(org: str, run_id: str, statements: Any, reads: frozenset[str]) -> None:
        kept.append(([s.sql for s in statements], reads))

    async def nothing(*_: Any) -> list[str]:
        return []

    monkeypatch.setattr(runtime.live_proven, "keep", keep)
    monkeypatch.setattr(runtime, "create_deferred_task", lambda coro, *, name: tasks.append(coro))
    monkeypatch.setattr(runtime.citation_rows, "fill", nothing)
    answer_set = AnswerSet("team", ("team",))
    ticket = runtime.Ticket(
        org="acme",
        namespace="team",
        token="t",
        slot=1,
        asker="",
        answer_set=answer_set,
        reader_digest="reader",
    )
    for text in (f"Three events today {cited['cite']}.", "Three events today."):
        state = agent.State(receipts=[Receipt(live_cites.LIVE_OP, arguments, result, "model", 1)])
        state.checked = evidence.check(text, state.receipts, unknown_names=[], require_quotes=False)
        answer = runtime.Answer(
            run_id=state.run_id, text=[text], state=state, answer_set=answer_set
        )
        await runtime._verify(ticket, answer, require_quotes=False)
        for task in tasks:
            await task
        tasks.clear()
    # The answer that cites nothing keeps nothing.
    assert kept == [([COUNT], {"team/events"})]


@pytest.mark.parametrize("source", ["hidden/events", "team/nothing", "team", "team/composite"])
async def test_a_source_the_caller_cannot_read_answers_as_a_missing_operation(
    caller: ScriptedReach, rows: dict[Any, SourceRow], engine: SqlEngine, source: str
) -> None:
    call = await _ask(source=source, sql=COUNT)
    missing = await _ask(op="team/nothing/daily")
    assert (call.status, call.reason, call.source) == ("not_found", "unknown_operation", None)
    assert call.rewrite == {**missing.rewrite, "text": f"No operation {source} that you can read."}
    assert (call.generated, call.statement_digest) == (False, None)
    assert engine.legs == []


async def test_a_source_whose_ad_hoc_sql_is_off_names_operations_and_its_schema(
    caller: ScriptedReach,
    rows: dict[Any, SourceRow],
    engine: SqlEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows[("team", "events")] = replace(rows[("team", "events")], ad_hoc_sql=0)
    off = await _ask(source="team/events", sql=COUNT)
    monkeypatch.setattr(settings, "live_sql_enabled", False)
    rows[("team", "events")] = replace(rows[("team", "events")], ad_hoc_sql=40)
    assert (await _ask(source="team/events", sql=COUNT)).model_dump() == off.model_dump()
    assert (off.status, off.reason, off.generated) == ("refused", "sql_disabled", True)
    assert off.statement_digest == digests.statement_digest(COUNT)
    assert off.rewrite is not None
    assert off.rewrite["text"] == outcomes.SQL_DISABLED
    assert off.rewrite["rule"] is None
    assert off.rewrite["operations"] == [
        {
            "op": "team/events/daily",
            "title": OP.title,
            "params": [{"name": "service", "type": "string", "required": True}],
            "example": {"op": "team/events/daily", "params": {"service": "api"}},
        }
    ]
    # The excerpt names the table's schema card, where the whole schema is.
    assert off.rewrite["excerpt"][0].startswith(
        "Table db.events\nSchema card: live-card:events:db.events\n| column | type | comment |"
    )
    assert engine.legs == []


@pytest.mark.parametrize(
    ("field", "value"),
    [("params", {"day": "x"}), ("fields", ["n"]), ("reduce", {"group_by": ["n"]})],
)
async def test_params_fields_or_reduce_with_a_statement_are_refused(
    caller: ScriptedReach, rows: dict[Any, SourceRow], field: str, value: Any
) -> None:
    call = await _ask(source="team/events", sql=COUNT, **{field: value})
    assert (call.status, call.reason) == ("refused", "param_invalid")
    assert (call.generated, call.statement_digest) == (True, digests.statement_digest(COUNT))
    assert call.rewrite["param"] == field
    assert call.rewrite["text"].startswith(f"Ad hoc SQL takes no {field}")


async def test_a_text_that_breaks_a_rule_sends_nothing_and_logs_only_the_rule(
    caller: ScriptedReach,
    rows: dict[Any, SourceRow],
    engine: SqlEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="server.live.app.query")
    call = await _ask(source="team/events", sql="SELECT 1; DROP TABLE secret_table")
    assert (call.status, call.reason, call.generated) == ("refused", "sql_refused", True)
    assert call.rewrite["rule"] == "multiple_statements"
    assert call.rewrite["text"] == outcomes.GUARD_SENTENCES["multiple_statements"]
    assert call.rewrite["operations"][0]["op"] == "team/events/daily"
    assert engine.legs == []
    assert "refused: multiple_statements, source src-team-events" in caplog.text
    assert "secret_table" not in caplog.text


async def test_a_format_clause_is_refused_with_the_call_s_format_field(
    caller: ScriptedReach, rows: dict[Any, SourceRow], engine: SqlEngine
) -> None:
    call = await _ask(source="team/events", sql=f"{COUNT} FORMAT JSON")
    assert (call.reason, call.rewrite["rule"]) == ("sql_refused", "format_clause")
    assert call.rewrite["text"] == (
        "Remove the FORMAT clause: choose the reply format with the call's format field."
    )
    assert engine.legs == []


async def test_a_describe_names_only_an_allowed_table(
    caller: ScriptedReach, rows: dict[Any, SourceRow], engine: SqlEngine
) -> None:
    call = await _ask(source="team/events", sql="DESCRIBE db.private_notes")
    assert (call.status, call.reason) == ("refused", "sql_refused")
    assert call.rewrite["rule"] == "table_not_allowed"
    assert call.rewrite["text"] == (
        "db.private_notes is not one of this live source's tables. Allowed: db.events."
    )
    assert engine.legs == []
    # An unqualified name is read in the source's database.
    assert (await _ask(source="team/events", sql="DESCRIBE events")).status == "ok"


async def test_a_guard_refusal_from_the_leg_carries_its_rewrite(
    caller: ScriptedReach,
    rows: dict[Any, SourceRow],
    engine: SqlEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="server.live.app.query")
    engine.answer = clickhouse.guard_refused(GuardRefusal("required_filter", "db.events", "day"))
    call = await _ask(source="team/events", sql="SELECT count() FROM db.events")
    assert "refused: required_filter, source src-team-events" in caplog.text
    assert (call.status, call.reason, call.generated) == ("refused", "sql_refused", True)
    assert call.statement_digest == digests.statement_digest("SELECT count() FROM db.events")
    assert call.rewrite["rule"] == "required_filter"
    assert "must filter on day" in call.rewrite["text"]
    assert call.rewrite["operations"][0]["op"] == "team/events/daily"
    assert call.rewrite["excerpt"][0].startswith("Table db.events")
    assert call.stats is not None and call.stats.upstream_calls == 1


async def test_a_source_that_is_not_ready_is_registration_refused(
    caller: ScriptedReach, rows: dict[Any, SourceRow], engine: SqlEngine
) -> None:
    rows[("team", "events")] = replace(rows[("team", "events")], check_state="pending")
    call = await _ask(source="team/events", sql=COUNT)
    assert (call.status, call.reason) == ("unavailable", "registration_refused")
    # Marked as the same refusal from the leg is.
    assert (call.generated, call.statement_digest) == (True, digests.statement_digest(COUNT))
    assert engine.legs == []


async def test_a_source_held_for_its_tier_runs_no_statement(
    caller: ScriptedReach,
    rows: dict[Any, SourceRow],
    engine: SqlEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an ad hoc statement reaches a source whose tier differs from the
    deployment's with no override for the pair."""
    monkeypatch.setattr(settings, "environment_tier", "staging")
    rows[("team", "events")] = replace(rows[("team", "events")], tier="production")
    call = await _ask(source="team/events", sql=COUNT)
    assert (call.status, call.reason) == ("unavailable", "tier_mismatch")
    assert call.rewrite == {"text": outcomes.TIER_MISMATCH.format(name="events")}
    assert (call.generated, call.statement_digest) == (True, digests.statement_digest(COUNT))
    assert engine.legs == []


@pytest.mark.parametrize(
    "call",
    [
        {},
        {"op": "team/events/daily", "source": "team/events", "sql": COUNT},
        {"op": "team/events/daily", "sql": COUNT},
        {"source": "team/events"},
        {"sql": COUNT},
    ],
)
def test_a_call_names_an_operation_or_a_source_with_a_statement(call: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError, match=CALL_SHAPE):
        LiveCallIn(**call)


# ---- the leg


def _plan(case: str) -> bytes:
    """The guard statement's body: the captured plan of `case`, one line per row."""
    lines = (TREES / f"{case}.26.12.txt").read_text().rstrip("\n").split("\n")
    return compact([("explain", "String")], *[[line] for line in lines])


ANSWER = compact([("n", "UInt64")], ["3"])


def _sql_leg(statement: str, reg: Registration = REG, *, estimate_only: bool = False) -> Leg:
    """The leg a call resolves: the statement as the guard's text rules passed it."""
    lexed = sqltext.check(statement)
    assert isinstance(lexed, sqltext.Lexed)
    return Leg(
        id="c0",
        registration=reg,
        kind="sql",
        runner=clickhouse.run_sql_leg,
        statement=statement,
        lexed=lexed,
        named=True,
        estimate_only=estimate_only,
    )


async def _run(
    statement: str, reg: Registration = REG, *, estimate_only: bool = False
) -> LegResult:
    leg = _sql_leg(statement, reg, estimate_only=estimate_only)
    [result] = await broker.run([leg], time.monotonic() + 5, reach())
    return result


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch, client: ScriptedClient) -> list[SourceRow]:
    """The row each leg reads, which a test may replace: `db.events` must filter on
    `day`."""
    held = [source_row(REG, required_filters_json='{"db.events": "day"}')]

    async def leg_row(_: Any) -> SourceRow:
        return held[0]

    monkeypatch.setattr(registrations, "leg_row", leg_row)
    return held


async def test_a_guarded_select_sends_its_plan_and_estimate_then_runs(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    client.bodies = [_plan("filter_where"), ANSWER]
    result = await _run(COUNT + ";")
    assert result.state == "searched"
    assert result.table is not None and result.table.rows == ((3,),)
    assert (result.operation_id, result.digest) == ("adhoc", digests.statement_digest(COUNT + ";"))
    assert result.stats is not None and result.stats.upstream_calls == 3
    assert result.estimate == Estimate.unestimated(Limits().estimate_max_rows)
    guard, run = client.calls
    [estimate] = client.queries
    assert guard["sql"] == "EXPLAIN QUERY TREE " + COUNT
    assert estimate["sql"] == "EXPLAIN ESTIMATE " + COUNT
    assert run["sql"] == COUNT
    for sent, part in ((guard, "_guard"), (estimate, "_estimate"), (run, "_run")):
        assert sent["settings"]["query_id"].endswith(part)
        assert sent["parameters"] == {}
        assert json.loads(sent["settings"]["log_comment"])["op"] == "team/events/adhoc"


def _ceiling(stored: list[SourceRow], ceiling: int, *, attested: bool) -> None:
    """The source's estimate ceiling, `db.events` attested free of row policies or not."""
    limits = {"max_execution_s": 60.0, "estimate_max_rows": ceiling}
    stored[0] = replace(
        stored[0],
        limits_json=json.dumps(limits),
        attested_objects=("db.events",) if attested else (),
    )


@pytest.mark.parametrize(("attested", "rows"), [(True, 5_000), (False, None)])
async def test_a_query_over_the_ceiling_is_refused_before_it_runs(
    client: ScriptedClient, stored: list[SourceRow], attested: bool, rows: int | None
) -> None:
    _ceiling(stored, 1_000, attested=attested)
    client.bodies = [_plan("filter_where"), ANSWER]
    client.estimate = [{"database": "db", "table": "events", "parts": 1, "rows": 5_000, "marks": 1}]
    result = await _run(COUNT)
    assert (result.state, result.reason) == ("refused", "estimate_over_budget")
    assert result.estimate is not None and result.estimate.rows == rows
    assert (
        result.rewrite is not None
        and "this live source's ceiling of 1,000" in result.rewrite["text"]
    )
    assert result.stats is not None and result.stats.upstream_calls == 2
    assert [c["sql"] for c in client.calls] == ["EXPLAIN QUERY TREE " + COUNT]


async def test_a_query_with_estimate_only_answers_its_estimate_once_its_plan_passed(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    _ceiling(stored, 1_000, attested=True)
    client.bodies = [_plan("filter_where"), ANSWER]
    client.estimate = [{"database": "db", "table": "events", "parts": 2, "rows": 300, "marks": 4}]
    result = await _run(COUNT, estimate_only=True)
    assert (result.state, result.table) == ("searched", None)
    assert result.estimate == Estimate(300, 4, 2, 1_000, True, False)
    assert result.stats is not None and result.stats.upstream_calls == 2
    assert [c["sql"] for c in client.calls] == ["EXPLAIN QUERY TREE " + COUNT]


@pytest.mark.parametrize(
    "statement", ["DESCRIBE db.events", "SHOW TABLES", "EXPLAIN ESTIMATE " + COUNT]
)
async def test_describe_estimate_only_sends_nothing(
    client: ScriptedClient, stored: list[SourceRow], statement: str
) -> None:
    """A form other than a SELECT or WITH query has no estimate: asked for it alone, it
    answers that before anything is sent, a plan included."""
    result = await _run(statement, estimate_only=True)
    assert (result.state, result.table) == ("searched", None)
    assert result.estimate == Estimate.unestimated(Limits().estimate_max_rows)
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert client.calls == [] and client.queries == []


@pytest.mark.parametrize(
    ("case", "rule"),
    [
        ("filter_only_projected", "required_filter"),
        ("table_not_allowed", "table_not_allowed"),
        ("table_function", "table_function"),
    ],
)
async def test_a_plan_the_guard_refuses_runs_nothing_more(
    client: ScriptedClient, stored: list[SourceRow], case: str, rule: str
) -> None:
    client.bodies = [_plan(case), ANSWER]
    result = await _run("SELECT count() FROM db.events")
    assert (result.state, result.reason) == ("refused", "sql_refused")
    assert result.detail["rule"] == rule
    assert len(client.calls) == 1
    assert result.stats is not None and result.stats.upstream_calls == 1


async def test_a_plan_is_read_no_further_than_its_first_refusal(
    client: ScriptedClient, stored: list[SourceRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan is judged as it arrives: the bytes after the refused line are neither
    read nor reserved."""
    taken: list[int] = []
    monkeypatch.setattr(broker, "reserve_result_bytes", lambda n: taken.append(n) or True)
    lines = (TREES / "table_not_allowed.26.12.txt").read_text().rstrip("\n").split("\n")
    lines += [
        "  WHERE",
        *[f"    CONSTANT id: {9 + i}, constant_value: UInt64_1" for i in range(500)],
    ]
    client.bodies = [compact([("explain", "String")], *[[line] for line in lines]), ANSWER]
    result = await _run("SELECT count() FROM db.events")
    assert result.detail["rule"] == "table_not_allowed"
    refused = next(i for i, line in enumerate(lines) if "db.private_notes" in line)
    assert sum(taken) == sum(len(line.encode()) + 1 for line in lines[: refused + 1])


@pytest.mark.parametrize(
    ("error", "rule", "subject", "pos"),
    [
        ("Code: 497. DB::Exception: reader: Not enough privileges.", "access_denied", "", 0),
        (
            "Code: 62. DB::Exception: Syntax error: failed at position 37 (FROM): FROM "
            "db.events. Unmatched parentheses: '(' at position 32 is never closed. "
            "(SYNTAX_ERROR)",
            "syntax",
            "a syntax error",
            17,
        ),
        (
            "Code: 47. DB::Exception: Unknown expression identifier `service`",
            "unknown_identifier",
            "service",
            0,
        ),
        (
            "Code: 60. DB::Exception: Unknown table 'db.secret'",
            "unknown_identifier",
            outcomes.UNDECLARED_NAME,
            0,
        ),
        ("Code: 396. DB::Exception: Limit for result exceeded", "too_complex", "", 0),
        ("Code: 168. DB::Exception: AST is too big", "too_complex", "", 0),
        # The statement's own error, of no upstream class: its rewrite names the rule.
        ("Code: 43. DB::Exception: Illegal types of arguments", "unparsed", "", 0),
    ],
)
async def test_a_target_error_on_the_plan_names_its_rule(
    client: ScriptedClient, stored: list[SourceRow], error: str, rule: str, subject: str, pos: int
) -> None:
    client.bodies = [DatabaseError(error)]
    result = await _run("SELECT count(day FROM db.events")
    assert (result.state, result.reason) == ("refused", "sql_refused")
    assert (result.detail["rule"], result.detail["subject"], result.detail["pos"]) == (
        rule,
        subject,
        str(pos),
    )
    assert len(client.calls) == 1


@pytest.mark.parametrize("prefix", ["", "EXPLAIN ESTIMATE "])
async def test_a_syntax_error_s_byte_names_the_character_it_falls_on(
    client: ScriptedClient, stored: list[SourceRow], prefix: str
) -> None:
    """The target counts bytes in the plan statement; the refusal counts characters of
    the statement as it was sent."""
    sql = f"{prefix}SELECT 'été' AS note, count(day FROM db.events"
    body = sql.removeprefix(prefix)
    at = len(f"EXPLAIN QUERY TREE {body[: body.index('FROM')]}".encode()) + 1
    client.bodies = [
        DatabaseError(f"Code: 62. DB::Exception: Syntax error: failed at position {at}")
    ]
    result = await _run(sql)
    assert (result.detail["rule"], result.detail["pos"]) == ("syntax", str(sql.index("FROM")))


async def test_a_plan_cut_by_the_users_result_bound_is_too_complex(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    client.bodies = [[_plan("filter_where"), b"__exception__\nCode: 396. DB::Exception: Limit\n"]]
    result = await _run(COUNT)
    assert (result.state, result.reason, result.detail["rule"]) == (
        "refused",
        "sql_refused",
        "too_complex",
    )


async def test_a_limit_on_the_plan_is_an_upstream_error(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    client.bodies = [DatabaseError("Code: 241. DB::Exception: Memory limit (total) exceeded")]
    result = await _run(COUNT)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.detail == {"class": "limit", "identifier": ""}
    assert result.stats is not None and result.stats.upstream_calls == 1


async def test_a_failed_run_counts_its_plan_and_estimate_statements_too(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    client.bodies = [_plan("filter_where"), DatabaseError("Code: 43. DB::Exception: Illegal")]
    result = await _run(COUNT)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.stats is not None and result.stats.upstream_calls == 3


async def test_a_failed_estimate_counts_its_plan_statement_too(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    client.bodies = [_plan("filter_where"), ANSWER]
    client.estimate = DatabaseError("Code: 241. DB::Exception: Memory limit (total) exceeded")
    result = await _run(COUNT)
    assert (result.state, result.reason, result.detail["class"]) == (
        "unavailable",
        "upstream_error",
        "limit",
    )
    assert result.stats is not None and result.stats.upstream_calls == 2
    assert len(client.calls) == 1


@pytest.mark.parametrize(("down_on", "sent"), [(2, 1), (3, 2)])
async def test_a_budget_store_down_on_a_later_draw_counts_the_statements_before_it(
    client: ScriptedClient,
    stored: list[SourceRow],
    monkeypatch: pytest.MonkeyPatch,
    down_on: int,
    sent: int,
) -> None:
    """The estimate's draw is the second, the run's the third."""
    draws: list[None] = []

    async def down_later(*_: Any, **__: Any) -> None:
        draws.append(None)
        if len(draws) == down_on:
            raise upstream_budget.Unavailable("the budget store did not answer")

    monkeypatch.setattr(upstream_draw, "draw", down_later)
    client.bodies = [_plan("filter_where"), ANSWER]
    result = await _run(COUNT)
    assert (result.state, result.reason) == ("unavailable", None)
    assert result.stats is not None and result.stats.upstream_calls == sent
    assert len(client.calls) + len(client.queries) == sent
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_repeated_column_name_is_told_apart(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    """Rows are keyed by column name, so a name the header repeats takes a suffix no other
    column has, and every value stays in its row."""
    header = [("n", "UInt64"), ("n", "UInt64"), ("n_2", "String"), ("n", "UInt64")]
    client.bodies = [_plan("filter_where"), compact(header, ["1", "2", "x", "3"])]
    result = await _run(COUNT)
    assert result.table is not None
    assert result.table.columns == (
        ("n", "UInt64"),
        ("n_3", "UInt64"),
        ("n_2", "String"),
        ("n_4", "UInt64"),
    )
    assert result.table.rows == ((1, 2, "x", 3),)


async def test_a_plan_is_held_within_what_the_process_may_hold(
    client: ScriptedClient, stored: list[SourceRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan's bytes count against the process's live results like rows do: with no
    room left the call is skipped after its plan statement, and nothing more runs."""
    monkeypatch.setattr(broker, "reserve_result_bytes", lambda n: False)
    client.bodies = [_plan("filter_where"), ANSWER]
    result = await _run(COUNT)
    assert (result.state, result.reason) == ("skipped", "budget")
    assert result.stats is not None and result.stats.upstream_calls == 1
    assert len(client.calls) == 1


def test_plan_bytes_are_utf8_reserved_once_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    taken: list[int] = []
    monkeypatch.setattr(broker, "reserve_result_bytes", lambda n: taken.append(n) or True)
    plan = clickhouse._PlanBytes()
    # A line still being read reserves its bytes, which the whole line then uses.
    assert plan.room(10) and plan.take("é" * 4)
    assert (taken, plan.size) == ([10], 9)
    assert plan.take("abc") and (taken, plan.size) == ([10, 3], 13)
    monkeypatch.setattr(clickhouse, "GUARD_TREE_MAX_BYTES", 16)
    assert not plan.take("abc") and plan.stopped == "too_complex"
    assert plan.size == 13


async def test_an_ad_hoc_statements_own_failures_leave_the_breaker_closed(
    client: ScriptedClient, stored: list[SourceRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error the target answered with a code and a cut at the deadline whose kill the
    target confirmed are the statement's own: three of either leave closed the breaker
    that the source's named operations share."""
    monkeypatch.setattr(settings, "live_breaker_failures", 3)
    thrown = DatabaseError("Code: 395. DB::Exception: Value passed to 'throwIf' is non-zero")
    client.bodies = [_plan("filter_where"), thrown] * 3
    failed = [await _run(COUNT) for _ in range(3)]
    assert {(r.state, r.reason, r.detail["class"]) for r in failed} == {
        ("unavailable", "upstream_error", "other")
    }

    async def draw(*_: Any, **__: Any) -> None:
        return None

    # A short deadline leaves no wait for the upstream budget, which is not under test.
    monkeypatch.setattr(upstream_draw, "draw", draw)
    client.bodies = [_plan("filter_where"), HANG] * 3
    for _ in range(3):
        [cut] = await broker.run([_sql_leg(COUNT)], time.monotonic() + 0.6, reach())
        assert (cut.state, cut.reason) == ("cut_off", "deadline")
        assert cut.stats is not None and cut.stats.upstream_calls == 3
        # Killed at its deadline by its query id, as an operation's statement is.
        assert cut.stats.cancel_confirmed is True
    assert len(client.kills()) == 3
    assert broker._breaker(REG).state == "CLOSED"


async def test_a_target_that_does_not_connect_opens_the_breaker(
    client: ScriptedClient, stored: list[SourceRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure that names no code, here a client start-up that timed out, is the
    target's, whatever statement met it."""
    monkeypatch.setattr(settings, "live_breaker_failures", 3)

    async def stalled(target: Any, **kw: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(clickhouse.remote_clickhouse, "client", stalled)
    failed = [await _run(COUNT) for _ in range(3)]
    assert {r.detail["class"] for r in failed} == {"timeout"}
    assert (await _run(COUNT)).reason == "breaker_open"


@pytest.mark.parametrize(
    ("bodies", "calls"),
    [
        pytest.param([HANG], 1, id="plan-hangs"),
        pytest.param([_plan("filter_where"), HANG], 3, id="run-hangs-kill-unanswered"),
    ],
)
async def test_a_target_that_stops_answering_opens_the_breaker(
    client: ScriptedClient,
    stored: list[SourceRow],
    monkeypatch: pytest.MonkeyPatch,
    bodies: list[Any],
    calls: int,
) -> None:
    """A target that takes a statement and never answers is cut at the leg's deadline
    before the client's own read timeout: a plan statement cut there, or a run statement
    whose kill goes unanswered, is the target's failure, and three open the breaker."""
    monkeypatch.setattr(settings, "live_breaker_failures", 3)

    async def draw(*_: Any, **__: Any) -> None:
        return None

    # A short deadline leaves no wait for the upstream budget, which is not under test.
    monkeypatch.setattr(upstream_draw, "draw", draw)
    client.bodies = bodies * 3
    client.kill_error = TimeoutError()
    for _ in range(3):
        [cut] = await broker.run([_sql_leg(COUNT)], time.monotonic() + 0.6, reach())
        assert (cut.state, cut.reason) == ("cut_off", "deadline")
        assert cut.stats is not None and cut.stats.upstream_calls == calls
        assert not cut.stats.cancel_confirmed
    assert broker._breaker(REG).state == "OPEN"
    assert (await _run(COUNT)).reason == "breaker_open"


async def test_explain_estimate_answers_only_over_attested_tables(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    estimate = "EXPLAIN ESTIMATE " + COUNT
    client.bodies = [_plan("filter_where")]
    result = await _run(estimate)
    assert (result.reason, result.detail["rule"], result.detail["subject"]) == (
        "sql_refused",
        "table_not_attested",
        "db.events",
    )
    stored[0] = replace(stored[0], attested_objects=("db.events",))
    client.calls.clear()
    client.bodies = [_plan("filter_where"), ANSWER]
    assert (await _run(estimate)).state == "searched"
    assert [c["sql"] for c in client.calls] == ["EXPLAIN QUERY TREE " + COUNT, estimate]


async def test_a_describe_runs_as_written_without_a_plan(
    client: ScriptedClient, stored: list[SourceRow]
) -> None:
    client.bodies = [compact([("name", "String"), ("type", "String")], ["day", "Date"])]
    result = await _run("DESCRIBE db.events")
    assert result.state == "searched"
    assert [c["sql"] for c in client.calls] == ["DESCRIBE db.events"]


@pytest.mark.parametrize("change", [{"deleted": True}, {"generation": REG.generation + 1}])
async def test_sql_leg_reads_its_own_generation(
    client: ScriptedClient, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    newer = replace(source_row(REG), **change)

    async def row(org: str, namespace: str, name: str, *, fresh: bool = False) -> SourceRow:
        return newer

    monkeypatch.setattr(registrations, "row", row)
    monkeypatch.setattr(registrations, "leg_row", LEG_ROW)
    result = await _run(COUNT)
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert client.calls == []
