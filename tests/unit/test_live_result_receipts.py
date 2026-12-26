"""A live call's receipt identifies its full result: the digest is the same in every format,
changes with any cell or column type, and anyone holding the rows recomputes it, from a
reply's rows parsed back from its JSON or from the pages of its handle."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from server.core import read_envelope
from server.core.read_envelope import ReplyBudget
from server.live.api.models import LiveCallIn, LiveQueryInput, LiveQueryOutput
from server.live.app import query
from server.live.app.engines.clickhouse import decode_row
from server.live.domain import digests as live_digests
from server.live.domain import receipts
from tests.fixtures.live.clickhouse import ch_operation
from tests.fixtures.live.handles import MemoryHandles, RowsEngine, serve

# Every column type of the fixture tables, and two rows of them as ClickHouse writes them
# in JSONCompactEachRow with ISO times.
_TYPED = (
    ("at", "DateTime"),
    ("at_ms", "DateTime64(3)"),
    ("day", "Date"),
    ("amount", "Decimal(18, 4)"),
    ("big", "UInt64"),
    ("wide", "Int128"),
    ("ratio", "Float64"),
    ("ok", "Bool"),
    ("uid", "UUID"),
    ("ip", "IPv4"),
    ("level", "Enum8('info' = 1, 'error' = 2)"),
    ("tags", "Array(String)"),
    ("counts", "Map(String, UInt8)"),
    ("note", "Nullable(String)"),
)
_LINES = (
    '["2026-01-01T00:00:00Z","2026-01-01T00:00:00.250Z","2026-01-01",12.5,'
    '"9007199254740993","-170141183460469231731687303715884105728",NaN,true,'
    '"7c9e6679-7425-40de-944b-e07fc1f90ae7","10.0.0.1","error",["a","b, c"],'
    '{"x":1,"y":2},null]',
    '["2026-01-01T00:00:01Z","2026-01-01T00:00:01.500Z","2026-01-01",0.0001,'
    '"18446744073709551615","42",0.25,false,'
    '"7c9e6679-7425-40de-944b-e07fc1f90ae7","10.0.0.2","info",[],{},"said \\"hi\\""]',
)
_COLUMNS = (("id", "UInt64"), ("pad", "String"))


def _raw(line: str) -> list[Any]:
    """A line as the ClickHouse engine parses it: numbers with a fraction as Decimal."""
    out = json.loads(line, parse_float=Decimal)
    assert isinstance(out, list)
    return out


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> MemoryHandles:
    return MemoryHandles().install(monkeypatch)


def _wire(out: LiveQueryOutput) -> dict[str, Any]:
    """The reply as a client parses it."""
    return json.loads(json.dumps(out.model_dump(mode="json")))


def _rows_of(call: dict[str, Any]) -> list[list[Any]]:
    """A reply call's rows in column order, a table's constants put back."""
    names = [name for name, _ in call["columns"]]
    if call["rows"] and isinstance(call["rows"][0], dict):
        return [[row[n] for n in names] for row in call["rows"]]
    constants = call.get("constants") or {}
    out = []
    for kept in call["rows"]:
        values = iter(kept)
        out.append([constants[n] if n in constants else next(values) for n in names])
    return out


def _recomputed(call: dict[str, Any], rows: list[list[Any]]) -> str:
    receipt = call["receipt"]
    columns = [(str(n), str(t)) for n, t in call["columns"]]
    return receipts.result_digest(receipt["op"], receipt["params_digest"], columns, rows)


async def test_digest_recomputes_from_reply_rows(
    monkeypatch: pytest.MonkeyPatch, held: MemoryHandles
) -> None:
    engine = RowsEngine(
        results={"typed": [_raw(line) for line in _LINES] * 3},
        decode=decode_row([t for _, t in _TYPED]),
    )
    serve(monkeypatch, engine, [ch_operation("typed", columns=_TYPED, params=())])
    calls = [
        LiveCallIn(op="team/events/typed", params={}, format=fmt, id=fmt)
        for fmt in ("objects", "table", "csv")
    ]
    out = _wire(await query.handle_live_query(LiveQueryInput(org="acme", calls=calls)))
    by_id = {c["id"]: c for c in out["calls"]}
    digests = {c["receipt"]["digest"] for c in by_id.values()}
    assert len(digests) == 1, "one result, one digest, whatever the format"
    for fmt in ("objects", "table"):
        call = by_id[fmt]
        rows = _rows_of(call)
        assert len(rows) == 6 and call["receipt"]["rows"] == 6
        assert _recomputed(call, rows) == call["receipt"]["digest"]
    # The values are the one row encoding: exact decimals and wide integers as text.
    first = _rows_of(by_id["objects"])[0]
    assert first[3] == "12.5" and first[4] == "9007199254740993" and first[6] is None
    assert by_id["table"]["constants"]["uid"] == "7c9e6679-7425-40de-944b-e07fc1f90ae7"


def test_the_digest_changes_with_any_cell_or_column_type() -> None:
    columns = [("id", "UInt64"), ("name", "String")]
    rows: list[list[Any]] = [[1, "a"], [2, "b"]]
    base = receipts.result_digest("team/events/daily", "p", columns, rows)
    assert base == receipts.result_digest("team/events/daily", "p", columns, [[1, "a"], [2, "b"]])
    changed = [
        receipts.result_digest("team/events/daily", "p", columns, [[1, "a"], [2, "c"]]),
        receipts.result_digest("team/events/daily", "p", columns, [[1, "a"], ["2", "b"]]),
        receipts.result_digest("team/events/daily", "p", columns, [[2, "b"], [1, "a"]]),
        receipts.result_digest("team/events/daily", "p", columns, [[1, "a"]]),
        receipts.result_digest(
            "team/events/daily", "p", [("id", "UInt32"), ("name", "String")], rows
        ),
        receipts.result_digest(
            "team/events/daily", "p", [("key", "UInt64"), ("name", "String")], rows
        ),
        receipts.result_digest("team/events/other", "p", columns, rows),
        receipts.result_digest("team/events/daily", "q", columns, rows),
    ]
    assert base not in changed and len(set(changed)) == len(changed)


def test_the_digest_of_a_named_call_and_of_an_ad_hoc_call_is_pinned() -> None:
    """Fails when the receipt digest of a call changes for the same result: a receipt an
    earlier answer cited, or one a client recomputes, would no longer match. A named call
    binds its parameters' digest; an ad hoc call its statement's."""
    columns = [("id", "UInt64"), ("name", "String")]
    bound = live_digests.params_digest({"day": "2026-11-02", "limit": 10})
    assert bound == "0ba09d7b258a42983612d2d5f2cf3e01f6652672ec0b1ac47ed8540db095ac15"
    named = receipts.result_digest("team/events/daily", bound, columns, [[1, "a"], [2, "b"]])
    assert named == "f7e9e77cc37108afada7a8e2bf373c8579e828e41a0738b54e98f9d6616cf4d7"
    statement = live_digests.statement_digest("SELECT count() AS n FROM db.events")
    assert statement == "d1e7d96341a1fe86149ea39f2701b8febae20c21847cea3f49fdbfd7cf6e875d"
    adhoc = receipts.result_digest("team/events", statement, [("n", "UInt64")], [[3]])
    assert adhoc == "6da6d787bcdd37098550e3e1bcbbe284fee003fe884f57253cde4440494e9f00"


@pytest.mark.parametrize("fmt", ["objects", "table"])
async def test_paged_rows_recompute_the_digest(
    monkeypatch: pytest.MonkeyPatch, held: MemoryHandles, fmt: str
) -> None:
    engine = RowsEngine(results={"daily": [[i, f"row {i} " + "x" * 150] for i in range(300)]})
    serve(monkeypatch, engine, [ch_operation(columns=_COLUMNS, params=())])
    with read_envelope.bind_budget(ReplyBudget(chars=12_000, bound_by="call")):
        first = _wire(
            await query.handle_live_query(
                LiveQueryInput(
                    org="acme", calls=[LiveCallIn(op="team/events/daily", params={}, format=fmt)]
                )
            )
        )
        [call] = first["calls"]
        assert call["truncated"] and call["cut"]["next"] is not None
        rows = _rows_of(call)
        nxt = call["cut"]["next"]
        while nxt is not None:
            page = _wire(
                await query.handle_live_query(LiveQueryInput(org="acme", **nxt["arguments"]))
            )
            [p] = page["calls"]
            rows.extend(_rows_of(p))
            nxt = (p.get("cut") or {}).get("next")
    assert len(rows) == 300
    assert _recomputed(call, rows) == call["receipt"]["digest"]
    # Altered data does not match.
    rows[150][1] = "altered"
    assert _recomputed(call, rows) != call["receipt"]["digest"]
