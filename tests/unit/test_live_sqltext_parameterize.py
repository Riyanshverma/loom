"""`sqltext.parameterize`: each string and number literal of a query becomes a typed
parameter numbered in order of appearance, with the value it held; a literal the target
reads where it takes no parameter stays as written; comments go; two runs of one query
with other values share a shape; and a text that is no query, or holds a value no
parameter carries as written, is not parameterized."""

from __future__ import annotations

import pytest

from server.live.domain.sqltext import PARAMS_MAX, parameterize


def test_strings_and_numbers_become_typed_parameters_with_their_values() -> None:
    p = parameterize(
        "SELECT sku, count() AS n FROM shop.orders "
        "WHERE status = 'it''s paid' AND qty > 3 AND price < 9.5 AND id = 0x1F "
        "AND big = 9223372036854775808 GROUP BY sku"
    )
    assert p is not None
    assert p.statement == (
        "SELECT sku, count() AS n FROM shop.orders "
        "WHERE status = {p1:String} AND qty > {p2:Int64} AND price < {p3:Float64} "
        "AND id = {p4:Int64} AND big = {p5:UInt64} GROUP BY sku"
    )
    assert p.params == (
        ("p1", "String"),
        ("p2", "Int64"),
        ("p3", "Float64"),
        ("p4", "Int64"),
        ("p5", "UInt64"),
    )
    assert dict(p.example) == {
        "p1": "it's paid",
        "p2": 3,
        "p3": 9.5,
        "p4": 31,
        "p5": 9223372036854775808,
    }


def test_a_string_holds_its_value_as_the_target_reads_it() -> None:
    p = parameterize(r"SELECT 1 FROM t WHERE a = 'x\ty\'z' AND b = $tag$a 'b'$tag$ AND c = '\x41'")
    assert p is not None and dict(p.example) == {"p1": 1, "p2": "x\ty'z", "p3": "a 'b'", "p4": "A"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT x FROM t LIMIT 5, 10",
        "SELECT x FROM t LIMIT 5 OFFSET 10",
        "SELECT TOP 3 x FROM t",
        "SELECT x FROM t SAMPLE 1/10",
        "SELECT t.1 FROM t",
        "SELECT a, b FROM t GROUP BY 1, 2 ORDER BY 2 DESC",
        "SELECT CAST(x AS Decimal(18, 4)), y::Decimal(10, 2) FROM t",
        "SELECT x FROM t WHERE id = 007",
    ],
)
def test_a_literal_that_shapes_the_statement_stays_as_written(sql: str) -> None:
    p = parameterize(sql)
    assert p is not None and (p.statement, p.params) == (sql, ())


def test_a_value_after_a_kept_index_is_a_parameter() -> None:
    """Only a count's `,` or `/` continues it: the value after a tuple index is a value."""
    p = parameterize("SELECT t.1, 42, 7 / 2 FROM t LIMIT 5, 10")
    assert p is not None
    assert p.statement == "SELECT t.1, {p1:Int64}, {p2:Int64} / {p3:Int64} FROM t LIMIT 5, 10"


def test_a_number_in_an_expression_of_an_order_list_is_a_parameter() -> None:
    p = parameterize("SELECT a FROM t ORDER BY 1, a + 1")
    assert p is not None and p.statement == "SELECT a FROM t ORDER BY 1, a + {p1:Int64}"


def test_comments_and_a_trailing_semicolon_go_and_the_spacing_stays() -> None:
    p = parameterize("WITH 5 AS n -- the count\nSELECT n FROM t /* all */ WHERE a = 'x';")
    assert p is not None
    assert p.statement == "WITH {p1:Int64} AS n \nSELECT n FROM t  WHERE a = {p2:String}"


def test_two_runs_with_other_values_share_a_shape_and_another_list_length_does_not() -> None:
    a = parameterize("select x from t where a in ('a', 'b') and n > 1")
    b = parameterize("SELECT x FROM t WHERE a IN ('c', 'd') AND n > 99")
    c = parameterize("SELECT x FROM t WHERE a IN ('c') AND n > 99")
    other = parameterize("SELECT y FROM t WHERE a IN ('c', 'd') AND n > 99")
    assert a is not None and b is not None and c is not None and other is not None
    assert a.shape == b.shape
    assert len({a.shape, c.shape, other.shape}) == 3
    assert len(a.shape) == 64


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE TABLE t",
        "SHOW TABLES",
        "SELECT 'unclosed",
        "SELECT x FROM t WHERE a = {a:String}",
        # Past UInt64, past Float64, and bytes that are not UTF-8.
        "SELECT 18446744073709551616",
        "SELECT 1e999",
        r"SELECT '\xFF'",
    ],
)
def test_a_text_no_parameter_set_carries_is_not_parameterized(sql: str) -> None:
    assert parameterize(sql) is None


def test_a_query_with_more_literals_than_the_bound_is_not_parameterized() -> None:
    values = ", ".join(str(n) for n in range(1, PARAMS_MAX + 1))
    assert parameterize(f"SELECT x FROM t WHERE n IN ({values})") is not None
    assert parameterize(f"SELECT x FROM t WHERE n IN ({values}, 0)") is None
