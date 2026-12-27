"""A citation's quote verifies only in the text of the item that verifies the citation,
folded, within its length bounds; every other failure says which check it failed, and
`require_quotes` holds doc, memory and live citations to a quote. The items an answer's
record keeps read the quoted marker too."""

from __future__ import annotations

from typing import Any

import pytest

from server.assistant.app import evidence
from server.assistant.app.tools import Receipt
from server.assistant.domain import live_cites
from server.assistant.domain.citations import parse
from server.assistant.domain.corrections import REASON_TEXT
from server.observability import metrics
from tests.unit._assistant_script import citations_of

REFUND = "Refunds take five business days once the parcel is back."


def _receipt(op: str, result: dict[str, Any], **arguments: Any) -> Receipt:
    return Receipt(op, arguments, result, "model_tool", 1)


def _match(text: str, receipts: list[Receipt], *, require_quotes: bool = False) -> evidence.Match:
    (citation,) = parse(text)
    return evidence.match(citation, evidence.Pool.of(receipts), require_quotes=require_quotes)


def _search(*hits: dict[str, Any]) -> Receipt:
    return _receipt("knowledge.search", {"results": list(hits)}, namespace="support")


def _hit(section: str, content: str, **extra: Any) -> dict[str, Any]:
    return {"source_uri": "guides/refunds.md", "section": section, "content": content, **extra}


POLICY = _search(_hit("Policy", "**Refunds** take five   business\nDAYS once the parcel is back."))


def test_a_quote_differing_in_case_whitespace_and_emphasis_verifies_and_a_changed_word_does_not():
    found = _match(f'[doc:guides/refunds.md § Policy | "{REFUND}"]', [POLICY])
    assert found.failure is None and found.node is POLICY.result["results"][0]
    changed = REFUND.replace("five", "six")
    assert _match(f'[doc:guides/refunds.md § Policy | "{changed}"]', [POLICY]).failure == (
        "quote_not_found"
    )


def test_a_quote_copied_across_a_line_break_of_a_json_result_verifies():
    r"""A tool result reaches the model as JSON, so a line break it copies is `\n`, and a
    backslash `\\`; a backslash that starts no JSON escape is read as written."""
    receipt = _search(_hit("Policy", "Refunds take five business\ndays at C:\\parcels once back."))
    for quote in (
        r"Refunds take five business\ndays",
        r"business\ndays at C:\\parcels",
        r"days at C:\parcels once back",
    ):
        cited = f'[doc:guides/refunds.md § Policy | "{quote}"]'
        assert _match(cited, [receipt]).failure is None, quote
    changed = r"Refunds take six business\ndays"
    assert _match(f'[doc:guides/refunds.md § Policy | "{changed}"]', [receipt]).failure == (
        "quote_not_found"
    )


def test_a_quote_copied_from_plain_text_keeps_backslashes_that_read_as_json_escapes():
    r"""A search result's text can reach the model as it is, so a quote may copy its
    backslashes as they stand, even where each starts a JSON escape (`\n`, `\t`)."""
    receipt = _search(_hit("Policy", r"Returns are logged under C:\new\table every night."))
    quoted = r'[doc:guides/refunds.md § Policy | "logged under C:\new\table every night"]'
    assert _match(quoted, [receipt]).failure is None
    changed = quoted.replace("every", "each")
    assert _match(changed, [receipt]).failure == "quote_not_found"


@pytest.mark.parametrize("length", [19, 601])
def test_a_quote_outside_its_length_bounds_fails_whatever_the_text_holds(length: int):
    quote = "a" * length
    receipt = _search(_hit("Policy", quote))
    assert _match(f'[doc:guides/refunds.md § Policy | "{quote}"]', [receipt]).failure == (
        "quote_length"
    )


def test_a_section_no_result_returned_and_an_unread_source_each_say_so():
    assert _match("[doc:guides/refunds.md § Exchanges]", [POLICY]).failure == (
        "section_not_returned"
    )
    assert _match("[doc:guides/other.md § Policy]", [POLICY]).failure == "not_read"
    cited, unread = citations_of(
        "[doc:guides/refunds.md § Exchanges] [doc:guides/other.md]", [POLICY]
    )
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["section_not_returned"])
    assert unread.reason == REASON_TEXT["not_read"] == "this answer did not read this source"


def test_require_quotes_fails_a_quoteless_doc_citation_and_passes_help_and_code():
    assert _match("[doc:guides/refunds.md § Policy]", [POLICY], require_quotes=True).failure == (
        "quote_required"
    )
    help_page = _receipt(
        "help.get",
        {"found": True, "path": "guides/tokens.md", "text": "Mint one.", "truncated": False},
    )
    found = _match("[help:guides/tokens.md]", [help_page], require_quotes=True)
    assert (found.failure, found.help) == (None, ("guides/tokens.md", ""))
    unit = _receipt(
        "code.symbol",
        {"definitions": [{"path": "app.py", "start_line": 8, "end_line": 9, "body": "a\nb\n"}]},
    )
    assert _match("[code:app.py:9]", [unit], require_quotes=True).failure is None


def test_a_memory_value_object_is_quoted_by_its_json_text():
    value = {"window_days": 30, "note": "refunds close after thirty days"}
    receipt = _receipt(
        "memory.search",
        {"results": [{"memory_key": "refunds/window", "version": 3, "value": value}]},
    )
    found = _match('[memory:refunds/window@v3 | "refunds close after thirty days"]', [receipt])
    assert found.failure is None and found.node is receipt.result["results"][0]
    assert _match(
        '[memory:refunds/window@v2 | "refunds close after thirty days"]', [receipt]
    ).failure == ("not_read")


def _ticket_call(ticket: str, **fields: Any) -> dict[str, Any]:
    """A live call that answered with one ticket waiting on the courier."""
    return {
        "id": "c1",
        "op": "support/tickets/status",
        "source": {"namespace": "support", "name": "tickets"},
        "status": "ok",
        "rows": [{"ticket": ticket, "state": "waiting on the courier pickup"}],
        "row_count": 1,
        **fields,
    }


# A call's receipt digest, and the marker that cites it.
DIGEST = "0123456789ab" + "c" * 52
CITE = "[live:0123456789ab]"


def test_a_live_quote_matches_the_rows_of_the_call_it_names():
    call = _ticket_call("T-1", receipt={"digest": DIGEST})
    receipt = _receipt("live.query", live_cites.annotate({"calls": [call]}))
    found = _match('[live:0123456789ab | "T-1 waiting on the courier pickup"]', [receipt])
    assert found.failure is None and found.receipt is receipt
    (cited,) = citations_of('[live:0123456789ab | "T-1 waiting on the courier"]', [receipt])
    assert (cited.verified, cited.operation, cited.quote) == (
        True,
        "support/tickets/status",
        "T-1 waiting on the courier",
    )
    missed = _match('[live:0123456789ab | "T-2 waiting on the courier pickup"]', [receipt])
    assert missed.failure == "quote_not_found"


def test_a_live_quote_matches_a_csv_call_and_a_table_call_with_its_constants():
    csv = _ticket_call(
        "T-1", receipt={"digest": DIGEST}, rows="ticket,state\nT-1,waiting on the courier pickup\n"
    )
    receipt = _receipt("live.query", live_cites.annotate({"calls": [csv]}))
    found = _match('[live:0123456789ab | "T-1,waiting on the courier pickup"]', [receipt])
    assert (found.failure, found.node) == (None, receipt.result["calls"][0])
    table = _ticket_call(
        "T-1",
        receipt={"digest": DIGEST},
        rows=[["T-1", "waiting on the courier pickup"]],
        constants={"queue": "returns desk at the east depot", "open": True},
    )
    receipt = _receipt("live.query", live_cites.annotate({"calls": [table]}))
    for quote in ("T-1 waiting on the courier pickup", "returns desk at the east depot true"):
        assert _match(f'[live:0123456789ab | "{quote}"]', [receipt]).failure is None, quote
    missed = _match('[live:0123456789ab | "returns desk at the west depot"]', [receipt])
    assert missed.failure == "quote_not_found"


def test_a_live_quote_matches_the_rows_of_the_page_reads_that_carry_the_calls_marker():
    ran = _receipt(
        "live.query",
        live_cites.annotate({"calls": [_ticket_call("T-1", receipt={"digest": DIGEST})]}),
    )
    # A page read of the call's stored result: its call has no receipt of its own.
    page = {"calls": [_ticket_call("T-9", id="c2")]}
    read = _receipt("live.query", live_cites.annotate(page, paged=CITE))
    quoted = '[live:0123456789ab | "T-9 waiting on the courier pickup"]'
    found = _match(quoted, [ran, read])
    # The citation names the call that ran, which the page's rows are part of.
    assert (found.failure, found.receipt) == (None, ran)
    assert found.node is ran.result["calls"][0]
    other = _receipt("live.query", live_cites.annotate(page, paged="[live:fedcba987654]"))
    assert _match(quoted, [ran, other]).failure == "quote_not_found"


def test_a_grep_line_holds_a_quote_of_its_document():
    line = {"source_uri": "guides/refunds.md", "line": 4, "text": REFUND}
    receipt = _receipt("knowledge.grep", {"lines": [line]})
    assert _match(f'[doc:guides/refunds.md | "{REFUND}"]', [receipt]).node is line


def test_a_read_of_an_earlier_revision_holds_a_quote_of_its_passages():
    passages = [
        {"chunk_idx": i, "content": text, "section_path": ["Policy"], "revision": 2}
        for i, text in enumerate(["Refunds need the order number.", REFUND])
    ]
    # An earlier ingestion's document: its text is in its passages, its content null.
    read = {
        "found": True,
        "source_uri": "guides/refunds.md",
        "revision": 2,
        "content": None,
        "as_recorded": "identified",
        "passages": passages,
    }
    receipt = _receipt("knowledge.get", read, source_uri="guides/refunds.md", revision=2)
    found = _match(f'[doc:guides/refunds.md, revision 2 | "{REFUND}"]', [receipt])
    assert (found.failure, found.node) == (None, read)
    changed = REFUND.replace("five", "six")
    assert _match(f'[doc:guides/refunds.md, revision 2 | "{changed}"]', [receipt]).failure == (
        "quote_not_found"
    )


def test_the_matched_item_is_the_one_holding_the_quote_not_the_first_hit():
    first = _search(_hit("Policy", "Refunds need the order number.", title="Refunds, part 1"))
    second = _search(_hit("Policy", REFUND, title="Refunds, part 2", chunk_idx=4))
    found = _match(f'[doc:guides/refunds.md § Policy | "{REFUND}"]', [first, second])
    assert (found.receipt, found.node) == (second, second.result["results"][0])
    (cited,) = citations_of(f'[doc:guides/refunds.md § Policy | "{REFUND}"]', [first, second])
    assert (cited.verified, cited.title, cited.quote) == (True, "Refunds, part 2", REFUND)
    # Without a quote the first hit verifies it.
    assert _match("[doc:guides/refunds.md § Policy]", [first, second]).receipt is first


def test_cited_items_read_the_version_and_the_node_of_a_quoted_marker():
    memory = _receipt(
        "memory.get",
        {"found": True, "memory_key": "a@b.org", "version": 12, "value": f"Note: {REFUND}"},
        namespace="support",
        memory_key="a@b.org",
    )
    other = _search(_hit("Setup", "Install it from the admin page.", chunk_idx=1))
    holding = _search(_hit("Setup", f"First: {REFUND}", chunk_idx=7))
    text = (
        f'Done [memory:a@b.org@v12 | "{REFUND}"] and [doc:guides/refunds.md § Setup | "{REFUND}"].'
    )
    checked = evidence.check(text, [memory, other, holding], unknown_names=[], require_quotes=False)
    delivered = {c.text for c in checked.citations}
    items = evidence.cited_items(checked, home="support", delivered=delivered)
    assert [(i.kind, i.item_key, i.version, i.chunk_idx) for i in items] == [
        ("memory", "a@b.org", 12, -1),
        ("document", "guides/refunds.md", 0, 7),
    ]
    # The items are the ones the check matched: the record matches nothing again.
    assert [node for _, _, node in checked.matched] == [
        memory.result,
        holding.result["results"][0],
    ]
    (doc,) = [c for c in parse(text) if c.kind == "doc"]
    assert evidence.match(doc, evidence.Pool.of([other]), require_quotes=False).failure == (
        "quote_not_found"
    )


def test_a_check_lists_failures_and_counts_each_quote_by_result(monkeypatch):
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_quote_check", counted.append)

    text = (
        f'[doc:guides/refunds.md § Policy | "{REFUND}"] '
        '[doc:guides/refunds.md § Policy | "too short"] '
        "[doc:guides/other.md] [doc:guides/refunds.md § Policy]"
    )
    checked = evidence.check(text, [POLICY], unknown_names=[], require_quotes=True)
    assert [c.verified for c in checked.citations] == [True, False, False, False]
    assert checked.failures == [
        ('[doc:guides/refunds.md § Policy | "too short"]', "quote_length"),
        ("[doc:guides/other.md]", "not_read"),
        ("[doc:guides/refunds.md § Policy]", "quote_required"),
    ]
    assert sorted(counted) == ["found", "length", "required"]
    assert not checked.ok
