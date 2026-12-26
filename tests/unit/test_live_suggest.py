"""A refused ad hoc statement offers the live source's operations, those reading the
tables it names first, the proven queries over those tables, and an excerpt of the schema
of the tables it most likely meant, within fixed bounds, and only the proven queries the
bound leaves listed are served; an operation the caller's audience excludes is never
offered."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.live.api.models import ProvenQueryOut
from server.live.app import query, registrations
from server.live.domain import outcomes, schema_text, sqltext, suggest
from server.live.domain.guard import GuardRefusal
from server.live.domain.model import Operation, Spec
from server.live.domain.proven import ProvenParam
from tests.fixtures.live.clickhouse import ch_operation, clickhouse_registration, source_row
from tests.fixtures.live.registrations import reach


def _op(op_id: str, sql: str = "", **kw: Any) -> Operation:
    return replace(ch_operation(op_id), body={"sql": sql} if sql else {}, **kw)


def _asked(sql: str) -> suggest.Asked:
    """What `sql` names, read once as a call reads it."""
    return suggest.asked(sql, sqltext.lex_or_empty(sql), "db")


def test_a_statement_is_read_for_its_tables_and_words() -> None:
    named = _asked("SELECT service FROM daily JOIN db.events USING day -- error_rate")
    assert named.tables == ("db.daily", "db.events")
    assert {"service", "error_rate", "error", "rate", "daily"} <= named.words
    # Text the lexer refuses still has words, and names no table.
    assert _asked("SELECT 'open FROM db.daily").tables == ()


def _ranked(sql: str, ops: list[Operation]) -> list[str]:
    tables = suggest.operation_tables(ops, "db")
    return [op.id for op in suggest.rank_operations(_asked(sql), ops, tables)]


def test_table_overlap_ranks_before_words_and_the_id_breaks_ties() -> None:
    ops = [
        _op("z_errors", "SELECT 1 FROM db.daily", title="Errors by service"),
        _op("b_daily", "SELECT 1 FROM db.daily"),
        _op("a_daily", "SELECT 1 FROM db.daily"),
        _op("events", "SELECT 1 FROM db.events", title="Event rows"),
    ]
    sql = "SELECT service, count() AS errors FROM daily GROUP BY service"
    assert _ranked(sql, ops) == ["z_errors", "a_daily", "b_daily", "events"]


def test_a_view_operation_reads_its_view() -> None:
    ops = [
        _op("a_other", "SELECT 1 FROM daily JOIN db.events USING day"),
        replace(_op("b_view"), body={"view": "Recent"}),
    ]
    assert suggest.operation_tables(ops, "db") == {
        "a_other": frozenset({"db.daily", "db.events"}),
        "b_view": frozenset({"db.recent"}),
    }
    assert _ranked("SELECT * FROM db.recent", ops)[0] == "b_view"


def test_excerpt_tables_take_the_named_then_the_first_operations_then_the_rest() -> None:
    objects = ["db.events", "db.daily", "db.Accounts"]
    first = frozenset({"db.daily"})
    assert suggest.excerpt_tables(_asked("SELECT 1 FROM db.accounts"), first, objects) == [
        "db.Accounts",
        "db.daily",
    ]
    assert suggest.excerpt_tables(_asked("SELECT 1"), (), objects) == ["db.Accounts", "db.daily"]
    assert suggest.excerpt_tables(_asked("SELECT 1 FROM db.private"), (), []) == []


def test_a_postgres_statement_and_operation_are_read_in_postgres_s_dialect() -> None:
    """An operation's `$1` lexes, and an unqualified name is in `public`, not in the
    database the source connects to."""
    ops = [
        _op("a_items", "SELECT id FROM public.items WHERE id = $1"),
        _op("b_orders", "SELECT id, note FROM orders WHERE id = $1"),
    ]
    sql = "SELECT note FROM orders; SELECT 1"
    named = suggest.asked(sql, sqltext.lex_or_empty(sql, "postgres"), "app", "postgres")
    assert named.tables == ("public.orders",)
    tables = suggest.operation_tables(ops, "app", "postgres")
    assert tables == {
        "a_items": frozenset({"public.items"}),
        "b_orders": frozenset({"public.orders"}),
    }
    assert [op.id for op in suggest.rank_operations(named, ops, tables)] == ["b_orders", "a_items"]
    objects = ["public.items", "public.orders"]
    first = tables["b_orders"]
    assert suggest.excerpt_tables(named, first, objects) == ["public.orders", "public.items"]


def _object(name: str, columns: int, comment: str = "") -> schema_text.ObjectSchema:
    return schema_text.ObjectSchema(
        object=name,
        comment="One row per request. Kept for a week.",
        columns=tuple(
            schema_text.ColumnSchema(f"c{i}", "String", comment or f"column {i}")
            for i in range(columns)
        ),
    )


def test_an_excerpt_shows_the_first_sentence_and_bounded_columns() -> None:
    obj = _object("db.events", 45, comment="x | " + "y" * 200)
    text = schema_text.excerpt(
        obj, max_columns=suggest.EXCERPT_COLUMNS_MAX, comment_chars=suggest.EXCERPT_COMMENT_CHARS
    )
    lines = text.split("\n")
    assert lines[0] == "Table db.events: One row per request."
    assert lines[1:3] == ["| column | type | comment |", "| --- | --- | --- |"]
    assert len(lines) == 3 + suggest.EXCERPT_COLUMNS_MAX + 1
    assert lines[-1] == "… and 5 more columns"
    comment = lines[3].split(" | ")[2].removesuffix(" |")
    assert comment.startswith("x \\| y") and comment.endswith("…")
    assert len(comment.replace("\\|", "|")) == suggest.EXCERPT_COMMENT_CHARS


def test_a_rewrite_stays_within_its_bound_cutting_columns_then_a_table_then_operations() -> None:
    small = [_object("db.events", 3), _object("db.daily", 3)]
    ops = [{"op": f"team/events/op{i}", "title": "t"} for i in range(3)]
    whole = suggest.bounded_rewrite({"text": "x", "rule": "syntax"}, ops, small)
    assert len(whole["operations"]) == 3 and len(whole["excerpt"]) == 2
    assert "… and" not in "".join(whole["excerpt"])

    wide = [_object("db.events", 200, "c" * 80), _object("db.daily", 200, "c" * 80)]
    cut = suggest.bounded_rewrite({"text": "x", "rule": "syntax"}, ops, wide)
    assert len(json.dumps(cut, ensure_ascii=False, separators=(",", ":"))) <= 4000
    assert len(cut["operations"]) == 3
    assert cut["excerpt"][0].startswith("Table db.events: ")
    assert "more columns" in cut["excerpt"][0]

    long = [{"op": "x" * 1500, "title": "t"} for _ in range(3)]
    fewer = suggest.bounded_rewrite({"text": "x", "rule": None}, long, wide)
    assert len(fewer["operations"]) == 2
    assert fewer["excerpt"] == [
        "Table db.events: One row per request.\n… and 200 more columns",
        "Table db.daily: One row per request.\n… and 200 more columns",
    ]

    longest = [{"op": "x" * 1940, "title": "t"} for _ in range(3)]
    least = suggest.bounded_rewrite({"text": "x", "rule": None}, longest, wide)
    assert (len(least["operations"]), least["excerpt"]) == (2, [])


def test_proven_queries_are_cut_after_the_excerpt_and_before_operations() -> None:
    wide = [_object("db.events", 200, "c" * 80), _object("db.daily", 200, "c" * 80)]
    ops = [{"op": f"team/events/op{i}", "title": "t"} for i in range(3)]
    proven = [{"statement": f"SELECT {i} FROM db.events", "memory_key": f"k{i}"} for i in range(3)]
    base = {"text": "x", "rule": "syntax"}
    whole = suggest.bounded_rewrite(base, ops, wide, proven=proven)
    assert len(json.dumps(whole, ensure_ascii=False, separators=(",", ":"))) <= 4000
    assert (len(whole["operations"]), whole["proven_queries"]) == (3, proven)
    assert whole["excerpt"]
    # The excerpt is cut before a proven query goes, then they go from the last, the
    # operations kept; one too long alone never shows.
    long = [{"statement": "x" * 1200, "memory_key": f"k{i}"} for i in range(3)]
    cut = suggest.bounded_rewrite(base, ops, wide, proven=long)
    assert len(cut["proven_queries"]) == 3 and len(cut["excerpt"]) == 1
    longer = [{"statement": "x" * 1300, "memory_key": f"k{i}"} for i in range(3)]
    too_long = {"statement": "x" * 4000, "memory_key": "k9"}
    fewer = suggest.bounded_rewrite(base, ops, wide, proven=[*longer, too_long])
    assert len(fewer["operations"]) == 3
    assert [q["memory_key"] for q in fewer["proven_queries"]] == ["k0", "k1"]
    # A first query under the bound alone, but not beside the rewrite's other keys, is
    # left out alone: the shorter ones after it still show.
    crowded = {"statement": "x" * 3960, "memory_key": "k8"}
    after = suggest.bounded_rewrite(base, [], [], proven=[crowded, *proven])
    assert [q["memory_key"] for q in after["proven_queries"]] == ["k0", "k1", "k2"]
    # None lists no key; an empty list says none ran over the tables.
    assert "proven_queries" not in suggest.bounded_rewrite(base, ops, wide)
    assert suggest.bounded_rewrite(base, ops, wide, proven=[])["proven_queries"] == []


@pytest.fixture
def spec(monkeypatch: pytest.MonkeyPatch) -> list[Operation]:
    """The operations of the active spec `suggestion_rewrite` reads."""
    ops: list[Operation] = []

    async def active_spec(_: Any) -> Spec:
        return Spec("spec-1", "team", "events", {op.id: op for op in ops})

    monkeypatch.setattr(registrations, "active_spec", active_spec)
    return ops


async def test_an_operation_the_audience_excludes_is_never_offered(
    spec: list[Operation],
) -> None:
    spec += [
        _op("a_hidden", "SELECT 1 FROM db.events", audience=("subject:bob@example.com",)),
        _op("b_open", "SELECT 1 FROM db.events"),
    ]
    row = source_row(clickhouse_registration())
    rewrite = await query.suggestion_rewrite(
        row,
        _asked("SELECT * FROM db.events"),
        reach(),
        GuardRefusal("required_filter", "db.events", "day"),
    )
    assert [o["op"] for o in rewrite["operations"]] == ["team/events/b_open"]
    assert rewrite["operations"][0]["example"] == {
        "op": "team/events/b_open",
        "params": {"service": "api"},
    }
    assert rewrite["rule"] == "required_filter"
    assert rewrite["text"].startswith("Reads of db.events must filter on day")
    assert rewrite["excerpt"][0].startswith("Table db.events")


def _proven(
    key: str, statement: str = "SELECT count() FROM db.events WHERE day = {p1:String}"
) -> tuple[Any, ProvenQueryOut]:
    """A proven query over db.events, offered with a record at `key`."""
    query_out = ProvenQueryOut(
        statement=statement,
        params=[ProvenParam(name="p1", type="String")],
        example={"p1": "2026-11-02"},
        tables=["db.events"],
        memory_key=key,
    )
    return SimpleNamespace(memory_key=key), query_out


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The keys of the records each refusal served, as `note_shared_served` notes them."""
    noted: list[list[str]] = []
    monkeypatch.setattr(
        query.proven,
        "note_shared_served",
        lambda op, org, ns, rows: noted.append([r.memory_key for r in rows]),
    )
    return noted


async def test_a_refused_statement_offers_the_proven_queries_over_the_tables_it_names(
    spec: list[Operation], served: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refusal of a ClickHouse statement leaves out the proven queries over
    the source's tables it names, or when a statement the switches refuse lists them."""
    asked: list[list[str]] = []
    offered = _proven("proven_query:events:0a1b2c3d4e5f:6a7b8c9d0e1f")

    async def examples(row: Any, tables: list[str]) -> list[Any]:
        asked.append(tables)
        return [offered]

    monkeypatch.setattr(query.proven, "examples", examples)
    row = source_row(clickhouse_registration())
    refusal = GuardRefusal("required_filter", "db.events", "day")
    named = _asked("SELECT * FROM db.events JOIN db.other USING (id)")
    rewrite = await query.suggestion_rewrite(row, named, reach(), refusal)
    assert rewrite["proven_queries"] == [offered[1].model_dump(mode="json")]
    assert asked == [["db.events"]] and served == [[offered[0].memory_key]]
    disabled = await query.suggestion_rewrite(row, named, reach(), None)
    assert "proven_queries" not in disabled and len(asked) == 1 and len(served) == 1


async def test_a_proven_query_the_rewrite_s_bound_leaves_out_is_never_served(
    spec: list[Operation], served: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record whose proven query the rewrite's bound cut is noted as served:
    the request's read receipts and exposure ledger would name a record the caller never
    read."""
    long = "SELECT count() FROM db.events WHERE day = {p1:String} AND note = '" + "x" * 1500
    offered = [_proven(f"k{i}", f"{long}{i}'") for i in range(3)]

    async def examples(row: Any, tables: list[str]) -> list[Any]:
        return offered

    monkeypatch.setattr(query.proven, "examples", examples)
    refusal = GuardRefusal("required_filter", "db.events", "day")
    named = _asked("SELECT * FROM db.events")
    rewrite = await query.suggestion_rewrite(
        source_row(clickhouse_registration()), named, reach(), refusal
    )
    listed = [q["memory_key"] for q in rewrite["proven_queries"]]
    assert listed == ["k0", "k1"] and served == [listed]


async def test_a_spec_s_statements_are_read_once_per_digest(
    spec: list[Operation], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every refusal ranks the spec's operations by the tables they read, which are read
    from their statements once per digest, however many refusals ask at once."""
    spec.append(_op("a_open", "SELECT 1 FROM db.events"))
    reads: list[int] = []

    def operation_tables(
        ops: Any, database: str, dialect: sqltext.Dialect
    ) -> dict[str, frozenset[str]]:
        reads.append(len(ops))
        return real(ops, database, dialect)

    real = suggest.operation_tables
    monkeypatch.setattr(suggest, "operation_tables", operation_tables)
    row = source_row(clickhouse_registration())

    async def refused() -> dict[str, Any]:
        return await query.suggestion_rewrite(row, _asked("SELECT * FROM db.events"), reach(), None)

    rewrites = [*await asyncio.gather(*(refused() for _ in range(3))), await refused()]
    assert {o["op"] for r in rewrites for o in r["operations"]} == {"team/events/a_open"}
    assert reads == [1]


async def test_no_open_operation_says_so_and_still_shows_the_schema(
    spec: list[Operation],
) -> None:
    spec.append(_op("a_hidden", audience=("subject:bob@example.com",)))
    row = source_row(clickhouse_registration())
    rewrite = await query.suggestion_rewrite(row, _asked("SELECT 1"), reach(), None)
    assert rewrite["operations"] == []
    assert rewrite["rule"] is None
    assert rewrite["text"].endswith("No named operation of this live source is open to you.")
    assert len(rewrite["excerpt"]) == 1


async def test_a_spec_that_cannot_be_read_leaves_the_sentence_and_the_excerpt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def active_spec(_: Any) -> Spec:
        raise ConnectionError("store down")

    monkeypatch.setattr(registrations, "active_spec", active_spec)
    row = source_row(clickhouse_registration())
    rewrite = await query.suggestion_rewrite(row, _asked("SELECT 1"), reach(), None)
    assert rewrite["operations"] == []
    # Nothing is known of the operations, so the sentence claims none.
    assert rewrite["text"] == outcomes.SQL_DISABLED
    assert rewrite["excerpt"][0].startswith("Table db.events")
