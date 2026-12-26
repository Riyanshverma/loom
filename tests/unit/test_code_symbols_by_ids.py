"""`symbols_by_ids` discovers its keys through the id-keyed
side table and reads the main table by full sort key, returning the live,
scip-preferred rows; `symbols_by_keys` takes the (qualified_name, symbol_id) keys a
caller holds and reads no side table."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store import index as m


class _CH:
    def __init__(self, side_rows: list[dict[str, Any]], main_rows: list[dict[str, Any]]) -> None:
        self.side_rows, self.main_rows = side_rows, main_rows
        self.statements: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.statements.append(" ".join(sql.split()))
        self.params.append(dict(params or {}))
        assert "FROM loom.code_symbols FINAL" in sql
        if "keys" in (params or {}):  # both tiers of each (qualified_name, symbol_id)
            pairs = {tuple(k) for k in (params or {})["keys"]}
            return [r for r in self.main_rows if (r["qualified_name"], r["symbol_id"]) in pairs]
        ids = set((params or {}).get("ids") or [])
        keys = {
            (r["tier"], r["qualified_name"], r["symbol_id"])
            for r in self.side_rows
            if r["symbol_id"] in ids
        }
        return [
            r for r in self.main_rows if (r["tier"], r["qualified_name"], r["symbol_id"]) in keys
        ]


def _repo(ch: _CH) -> m.CodeRepo:
    repo = m.CodeRepo.__new__(m.CodeRepo)
    repo._ch = ch  # type: ignore[attr-defined]
    return repo


MAIN = [
    {"tier": "treesitter", "qualified_name": "a.b::F", "symbol_id": "s1", "kind": "function"},
    {"tier": "scip", "qualified_name": "a.b::F", "symbol_id": "s1", "kind": "function"},
    {"tier": "treesitter", "qualified_name": "a.b::G", "symbol_id": "s2", "kind": "function"},
]
SIDE = [
    {"tier": "treesitter", "qualified_name": "a.b::F", "symbol_id": "s1"},
    {"tier": "scip", "qualified_name": "a.b::F", "symbol_id": "s1"},
    {"tier": "treesitter", "qualified_name": "a.b::G", "symbol_id": "s2"},
    {"tier": "treesitter", "qualified_name": "a.b::H", "symbol_id": "s3"},
]


@pytest.mark.asyncio
async def test_keys_come_from_the_side_table_and_rows_by_full_key() -> None:
    ch = _CH(SIDE, MAIN)
    rows = await _repo(ch).symbols_by_ids("o", "n", ["s1", "s2", "missing"])
    assert {(r["tier"], r["symbol_id"]) for r in rows} == {("scip", "s1"), ("treesitter", "s2")}
    (sql,) = ch.statements
    assert (
        "(tier, qualified_name, symbol_id) IN ( SELECT tier, qualified_name, symbol_id FROM loom.code_symbol_ids"
        in sql
    )
    assert sql.count("org = {org:String} AND namespace = {ns:String}") == 2
    assert "symbol_id IN {ids:Array(String)}" in sql
    assert "tombstoned_at IS NULL" in sql


@pytest.mark.asyncio
async def test_empty_input_skips_the_query_and_missing_ids_return_no_rows() -> None:
    ch = _CH(SIDE, MAIN)
    repo = _repo(ch)
    assert await repo.symbols_by_ids("o", "n", ["nope"]) == []
    assert await repo.symbols_by_ids("o", "n", []) == []
    assert len(ch.statements) == 1


@pytest.mark.asyncio
async def test_unranked_ids_preserve_both_tiers_in_the_same_reads() -> None:
    ch = _CH(SIDE, MAIN)
    rows = await _repo(ch).symbols_by_ids("o", "n", ["s1"], collapse=False)
    assert {row["tier"] for row in rows} == {"scip", "treesitter"}
    assert len(ch.statements) == 1


@pytest.mark.asyncio
async def test_keys_a_caller_holds_read_the_sort_key_and_no_side_table() -> None:
    ch = _CH(SIDE, MAIN)
    repo = _repo(ch)
    keys = [("a.b::F", "s1"), ("a.b::G", "s2"), ("a.b::F", "s1"), ("a.b::H", "s3")]
    rows = await repo.symbols_by_keys("o", "n", keys)
    assert {(r["tier"], r["symbol_id"]) for r in rows} == {("scip", "s1"), ("treesitter", "s2")}
    (sql,) = ch.statements
    assert "code_symbol_ids" not in sql and "SELECT *" not in sql
    assert (
        "tier IN ('treesitter', 'scip') AND (qualified_name, symbol_id) IN"
        " {keys:Array(Tuple(String, String))}"
    ) in sql
    assert "tombstoned_at IS NULL" in sql
    assert ch.params[0]["keys"] == [("a.b::F", "s1"), ("a.b::G", "s2"), ("a.b::H", "s3")]
    assert await repo.symbols_by_keys("o", "n", []) == []
    assert len(ch.statements) == 1
