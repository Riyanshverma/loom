"""A `live.query` call is cited by the start of its own receipt digest: only a call that
answered (`ok` or `partial`) and carries a receipt gets a `cite` marker, a page read's
calls that answered take the marker of the call whose stored rows they read, a call of an
offered operation carries its title, the marks add a bounded number of characters to the
result, and a cited prefix matches the distinct digests that start with it, the same call
run twice being one. The calls are built as the live plane answers them, their digests
by its own `result_digest`."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.assistant.domain import live_cites
from server.live.api.models import (
    LiveCallResult,
    LiveCallSource,
    LiveQueryOutput,
    LiveReceipt,
)
from server.live.app.query import _coverage
from server.live.domain.receipts import result_digest
from server.transport.next_render import continuation_places, mcp_listing, render_nexts

STATUS = "acme-handbook/tickets/status"
COLUMNS = [("ticket", "String"), ("state", "String")]
ROWS = [{"ticket": "T-1", "state": "open"}]
# The digest of the operation and its bound parameters, as the live plane writes it.
PARAMS_DIGEST = "9f2c" * 16


def live_call(
    status: str = "ok",
    *,
    op: str = STATUS,
    rows: list[dict[str, Any]] | None = None,
    receipted: bool = True,
    **extra: Any,
) -> dict[str, Any]:
    """One call's answer as `live.query` serves it: a call that answered (`ok` or
    `partial`) with its receipt, whose digest the live plane's `result_digest` computes
    over the operation, its parameters' digest, the columns and the rows."""
    rows = ROWS if rows is None else rows
    answered = status in ("ok", "partial") and receipted
    digest = result_digest(op, PARAMS_DIGEST, COLUMNS, ([r[c] for c, _ in COLUMNS] for r in rows))
    receipt = LiveReceipt(
        digest=digest, op=op, params={}, params_digest=PARAMS_DIGEST, rows=len(rows)
    )
    source = LiveCallSource(
        namespace=op.split("/")[0], name="tickets", engine="clickhouse", credential_mode="service"
    )
    return LiveCallResult.model_validate(
        {
            "id": "c1",
            "op": op,
            "source": source,
            "status": status,
            "columns": COLUMNS,
            "rows": rows,
            "row_count": len(rows),
            "as_of": "2026-03-02T09:30:00Z",
            "operation_digest": PARAMS_DIGEST,
            "receipt": receipt if answered else None,
            **extra,
        }
    ).model_dump(mode="json")


def live_reply(*calls: dict[str, Any]) -> dict[str, Any]:
    """A `live.query` answer of `calls` as an answer's tools read it: with the coverage
    the live plane reports, one leg per call, and each continuation rendered for the
    assistant connection, `{tool, arguments}`."""
    answered = [LiveCallResult.model_validate(c) for c in calls]
    reply = LiveQueryOutput(request_id="r", calls=answered, coverage=_coverage(answered))
    listing = continuation_places("live.query")
    rendered = render_nexts(
        reply.model_dump(mode="json"), listing, lambda: mcp_listing("assistant", None)
    )
    assert isinstance(rendered, dict)
    return rendered


def _cite(call: dict[str, Any]) -> str:
    return f"[live:{call['receipt']['digest'][:12]}]"


@pytest.mark.parametrize(
    ("receipt", "digest"),
    [
        ({"digest": "AB" * 32}, "ab" * 32),
        (None, ""),
        ({}, ""),
        ({"digest": "zz" * 32}, ""),
        ({"digest": "ab" * 31}, ""),
        ({"digest": 7}, ""),
        ("ab" * 32, ""),
    ],
)
def test_a_digest_is_the_call_s_receipt_digest_lower_cased_else_none(
    receipt: Any, digest: str
) -> None:
    assert live_cites.digest({"receipt": receipt}) == digest


def test_a_digest_is_the_one_the_live_plane_computes_over_what_ran() -> None:
    call = live_call()
    rows = [[row[c] for c, _ in COLUMNS] for row in ROWS]
    assert live_cites.digest(call) == result_digest(STATUS, PARAMS_DIGEST, COLUMNS, rows)
    # Other rows read under the same operation and parameters are another digest.
    other = live_call(rows=[{"ticket": "T-1", "state": "closed"}])
    assert live_cites.digest(other) != live_cites.digest(call)


def test_only_a_call_that_answered_with_a_receipt_is_cited() -> None:
    ok, partial = live_call(), live_call("partial", op="acme-handbook/tickets/open")
    # An answer of no rows is cited too: the citation says the operation found none.
    empty = live_call(op="acme-handbook/tickets/closed", rows=[])
    unreceipted, limited = live_call(receipted=False), live_call("rate_limited")
    result = live_reply(ok, partial, empty, unreceipted, limited)
    marked = live_cites.calls(live_cites.annotate(result))
    assert [c.get("cite") for c in marked] == [_cite(ok), _cite(partial), _cite(empty), None, None]
    # The marks leave the receipt and the caller's result as they were.
    assert [live_cites.digest(c) for c in marked] == [live_cites.digest(c) for c in result["calls"]]
    assert all("cite" not in c for c in result["calls"])


def test_a_call_of_an_offered_operation_carries_its_title_outside_the_digest() -> None:
    status, other = live_call(), live_call(op="acme-handbook/tickets/open")
    result = live_reply(status, other, live_call("rate_limited"))
    marked = live_cites.calls(live_cites.annotate(result, {STATUS: "Ticket status"}))
    # A refused call of the operation carries its title too: a step may name it.
    assert [c.get("title") for c in marked] == ["Ticket status", None, "Ticket status"]
    assert live_cites.digest(marked[0]) == live_cites.digest(status)


def test_a_page_read_s_calls_that_answered_take_the_marker_of_the_call_they_read() -> None:
    stored = "[live:" + "a" * 12 + "]"
    page = live_call(receipted=False, id="handle")
    skipped = live_call("skipped", reason="budget")
    # A call with a receipt of its own keeps its own marker.
    own = live_call()
    result = live_reply(page, skipped, own)
    marked = live_cites.calls(live_cites.annotate(result, paged=stored))
    assert [c.get("cite") for c in marked] == [stored, None, _cite(own)]
    # The marker names no call a citation verifies against: that is the call it read.
    assert not live_cites.succeeded(marked[0])
    # Without the call it read, a page's calls take no marker.
    assert "cite" not in live_cites.calls(live_cites.annotate(result))[0]


@pytest.mark.parametrize(
    ("handle", "found"),
    [({"id": "lh_1", "expires_at": "x"}, "lh_1"), (None, ""), ({}, ""), ({"id": 7}, ""), ("h", "")],
)
def test_a_handle_id_is_that_of_the_handle_storing_the_call_s_rest(handle: Any, found: str) -> None:
    assert live_cites.handle_id({"handle": handle}) == found


def test_a_result_without_calls_is_left_as_it_is() -> None:
    result = {"error": {"code": "RATE_LIMITED", "message": "m"}}
    assert live_cites.annotate(result) is result
    assert live_cites.calls(result) == [] and live_cites.calls({"calls": "x"}) == []


def test_the_marks_add_at_most_31_characters_per_call_and_a_title_its_own() -> None:
    calls = [live_call(op=f"acme-handbook/tickets/op{i}") for i in range(10)]
    result = live_reply(*calls)
    added = len(json.dumps(live_cites.annotate(result))) - len(json.dumps(result))
    assert 0 < added <= 31 * len(calls)
    title = "Ticket status"
    titled = live_cites.annotate(result, {c["op"]: title for c in calls})
    each = len(json.dumps(title)) + len(', "title": ')
    assert len(json.dumps(titled)) - len(json.dumps(result)) <= (31 + each) * len(calls)


def test_a_prefix_matches_the_digests_it_starts_and_no_refused_call() -> None:
    first, second = live_call(), live_call(op="acme-handbook/tickets/open")
    pool = [first, second, live_call("rate_limited")]
    prefix = live_cites.digest(first)[:12]
    assert live_cites.matches(pool, prefix) == {live_cites.digest(first): first}
    shared = {"digest": prefix + "0" * 52}
    twin = {**live_call(op="acme-handbook/tickets/other"), "receipt": shared}
    # Two digests under one prefix: the citation names no one call.
    assert len(live_cites.matches([*pool, twin], prefix)) == 2
    assert live_cites.matches(pool, "f" * 12) == {}
    limited = {**live_call("rate_limited"), "receipt": {"digest": "c" * 64}}
    assert live_cites.matches([limited], "c" * 12) == {}


def test_the_same_call_run_twice_is_one_digest_and_the_first_call_is_kept() -> None:
    # The same operation, parameters and rows, read again later: the same receipt digest.
    first, again = live_call(), live_call(as_of="2026-03-02T09:31:00Z")
    found = live_cites.matches([first, again], live_cites.digest(first)[:12])
    assert list(found.values()) == [first]


def test_a_cited_call_is_paired_with_the_request_entry_at_its_place() -> None:
    """Fails when a citation's call is paired with another call of its request, when a
    reply whose id is not its call's is paired at all, or when a call cited twice, or by
    two prefixes of one digest, is listed twice."""
    sql = {"source": "acme-handbook/tickets", "sql": "SELECT 1"}
    named = {"op": STATUS, "id": "mine"}
    first = live_call(op="acme-handbook/tickets", id="c0", generated=True)
    second = live_call(id="mine", rows=[])
    request = ({"calls": [sql, named]}, {"calls": [first, second]})
    d1, d2 = first["receipt"]["digest"], second["receipt"]["digest"]
    pairs = live_cites.cited_calls([request], [d1[:12], d1, d2[:16], "f" * 12])
    assert pairs == [(sql, first), (named, second)]
    # A reply under another id than its call's, `c<place>` for one that sent none.
    moved = ({"calls": [sql]}, {"calls": [{**first, "id": "c1"}]})
    assert live_cites.cited_calls([moved], [d1[:12]]) == []
    # A page read holds no calls: its rows' marker names the call that stored them.
    page = ({"handle": "lh_x"}, {"calls": [first]})
    assert live_cites.cited_calls([page, request], [d1[:12]]) == [(sql, first)]
