"""What a proven query record keeps: only a cited call that ran an ad hoc statement, whose
request text has the digest the live plane answered for it; the addresses an answer's
live calls read rows under, which decide whether it keeps any; its key names the source,
the shape and the answer's run by a tag; its tags name the source and its tables,
bounded; and its value is a closed shape."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.live.domain import digests
from server.live.domain.proven import (
    TABLE_TAGS_MAX,
    CitedStatement,
    ProvenValue,
    cited_statements,
    proven_tables,
    read_addresses,
    record_key,
    record_tags,
    run_tag,
    table_tags,
)

SQL = "SELECT sku, count() AS n\nFROM shop.orders GROUP BY sku"
SOURCE = "acme-shop/orders"


def _pair(**reply: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    request = {"source": SOURCE, "sql": SQL}
    answered = {
        "id": "c0",
        "op": SOURCE,
        "generated": True,
        "status": "ok",
        "statement_digest": digests.statement_digest(SQL),
        "columns": [["sku", "String"], ["n", "UInt64"]],
        "as_of": "2026-11-02T10:00:00+00:00",
    }
    return request, {**answered, **reply}


def test_a_cited_ad_hoc_call_is_kept_with_what_it_ran() -> None:
    (kept,) = cited_statements([_pair()])
    assert kept == CitedStatement(
        namespace="acme-shop",
        source_name="orders",
        sql=SQL,
        statement_digest=digests.statement_digest(SQL),
        columns=(("sku", "String"), ("n", "UInt64")),
        as_of=datetime(2026, 11, 2, 10, tzinfo=UTC),
    )
    # A partial answer ran too; an unreadable time or column is left out.
    (partial,) = cited_statements([_pair(status="partial", as_of="soon", columns=[["a"]])])
    assert (partial.as_of, partial.columns) == (None, ())


@pytest.mark.parametrize(
    "reply",
    [
        {"generated": False},
        {"generated": "true"},
        {"status": "refused"},
        {"status": "cut_off"},
        # The request's text is not what ran.
        {"statement_digest": digests.statement_digest("SELECT 1")},
        # Another source answered the call.
        {"op": "acme-shop/other"},
    ],
)
def test_a_call_whose_reply_does_not_bind_the_request_s_text_is_not_kept(
    reply: dict[str, Any],
) -> None:
    assert cited_statements([_pair(**reply)]) == []


@pytest.mark.parametrize(
    "request_",
    [
        {"op": "acme-shop/orders/top", "sql": SQL},
        {"source": SOURCE},
        {"source": SOURCE, "sql": 7},
        {"source": "orders", "sql": SQL},
    ],
)
def test_a_request_that_sent_no_statement_on_a_source_is_not_kept(
    request_: dict[str, Any],
) -> None:
    _, reply = _pair(op=request_.get("source", SOURCE))
    assert cited_statements([(request_, reply)]) == []


def test_the_addresses_read_are_those_of_every_call_that_carries_rows() -> None:
    """Fails when a call whose reply carries rows is left out of what the answer read, so
    a result read as one person or for an operation's own audience could go unchecked:
    an operation's, an ad hoc statement's, a page read's and a cut call's count, a
    refusal's do not, and one with no address counts as ''."""
    replies = [
        {"op": "acme-shop/tickets/open", "status": "ok"},
        {"op": SOURCE, "status": "partial", "generated": True},
        {"op": "acme-shop/tickets/daily", "status": "cut_off"},
        {"op": "acme-shop/tickets/gone", "status": "not_found"},
        {"op": "acme-shop/mine/inbox", "status": "skipped"},
        {"op": "acme-shop/tickets/slow", "status": "refused"},
        {"status": "ok"},
    ]
    assert read_addresses(replies) == {
        "acme-shop/tickets/open",
        SOURCE,
        "acme-shop/tickets/daily",
        "",
    }
    assert read_addresses([]) == frozenset()


def test_a_key_names_the_source_the_shape_and_a_tag_of_the_run() -> None:
    shape = "ab" * 32
    key = record_key("orders", shape, "assistant-0123")
    assert key == f"proven_query:orders:{'ab' * 6}:{run_tag('assistant-0123')}"
    assert "assistant-0123" not in key and len(run_tag("x")) == 12
    assert record_key("orders", shape, "assistant-0124") != key


def test_tags_name_the_source_then_its_tables_lower_cased_and_bounded() -> None:
    assert record_tags("orders", ["Shop.Orders", "shop.items", "shop.orders"]) == [
        "live-source:orders",
        "live-table:shop.items",
        "live-table:shop.orders",
    ]
    many = [f"db.t{n:02}" for n in range(40)]
    assert len(table_tags(many)) == TABLE_TAGS_MAX
    tags = record_tags("orders", many)
    assert len(tags) == TABLE_TAGS_MAX and tags[0] == "live-source:orders"


def test_the_proven_tables_are_the_source_s_objects_the_statement_names() -> None:
    named = ["shop.orders", "shop.items", "system.one"]
    assert proven_tables(named, ["Shop.Orders", "shop.items"]) == ["shop.items", "shop.orders"]


def test_a_value_is_a_closed_shape() -> None:
    value = {
        "statement": "SELECT 1 FROM shop.orders WHERE id = {p1:Int64}",
        "params": [{"name": "p1", "type": "Int64"}],
        "example": {"p1": 7},
        "statement_digest": "a" * 64,
        "shape": "b" * 64,
        "tables": ["shop.orders"],
        "registration": SOURCE,
        "source_id": "s1",
        "columns": [["1", "UInt8"]],
        "as_of": None,
        "run": "c" * 12,
    }
    assert ProvenValue.model_validate(value).engine == "clickhouse"
    for wrong in (
        {"extra": 1},
        {"params": [{"name": "p0", "type": "Int64"}]},
        {"params": [{"name": "p1", "type": "Date"}]},
        {"tables": []},
        {"shape": "short"},
        {"engine": "postgres"},
        # The answer's run id, where the value holds its tag alone.
        {"run": "assistant-0123"},
    ):
        with pytest.raises(ValidationError):
            ProvenValue.model_validate({**value, **wrong})
