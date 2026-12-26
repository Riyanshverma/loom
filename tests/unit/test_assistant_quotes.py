"""A quote is compared with the text a read returned in a folded form: markup, runs of
whitespace and case do not decide whether the text holds it, and a quote is read both as
written and, copied from a JSON result, as the text it encodes. A quote verifies only
within its folded length bounds, against the text fields of one result node or the rows
of one live call in any format it answered in."""

from __future__ import annotations

import pytest

from server.assistant.domain.citation_fields import read_text
from server.assistant.domain.live_cites import call_text
from server.core.quotes import (
    QUOTE_MAX_CHARS,
    QUOTE_MIN_CHARS,
    fold,
    quote_forms,
    quote_in,
    unescaped,
)


def test_fold_removes_markup_keeps_a_link_label_collapses_whitespace_and_casefolds() -> None:
    text = (
        "**Refunds** take <b>five</b>\n\n business days; see [the policy](https://example.com/p)."
    )
    assert fold(text) == "refunds take five business days; see the policy."


def test_fold_reads_compatibility_forms_as_their_plain_letters() -> None:
    assert fold("ﬁnal  SALE") == "final sale"


@pytest.mark.parametrize("quote", ["", "   ", "**", "<b></b>"])
def test_an_empty_quote_is_in_no_text(quote: str) -> None:
    assert not quote_in(quote, "Refunds take five business days.")


@pytest.mark.parametrize(
    "quote",
    [
        "refunds take five business days",
        "Refunds   take\nfive Business days",
        "REFUNDS TAKE **five** business days",
    ],
)
def test_a_quote_that_differs_only_in_whitespace_case_or_markup_is_in(quote: str) -> None:
    assert quote_in(quote, "Policy:\n\nRefunds take five\tbusiness days.")


def test_a_quote_with_a_changed_word_is_not_in() -> None:
    assert not quote_in("Refunds take six business days", "Refunds take five business days.")


def test_a_quote_fits_by_its_folded_length() -> None:
    assert (QUOTE_MIN_CHARS, QUOTE_MAX_CHARS) == (20, 600)
    assert quote_forms("a" * 20) == {"a" * 20} and quote_forms("A" * 600) == {"a" * 600}
    assert quote_forms("a" * 19) == set() == quote_forms("a" * 601)
    # Markup and runs of whitespace do not count.
    assert quote_forms("**" + "a" * 18 + "**   ") == set()


def test_a_quote_has_its_written_and_its_json_decoded_forms_each_kept_when_it_fits() -> None:
    # Copied from plain text, a backslash is itself; read as JSON, `\n` and `\t` are escapes.
    assert quote_forms(r"Saved under C:\new\table") == {
        r"saved under c:\new\table",
        "saved under c: ew able",
    }
    assert quote_forms("Saved under the new table") == {"saved under the new table"}
    # Decoded, the four escapes are four letters: only the written form fits.
    assert quote_forms(r"\u0041" * 4) == {r"\u0041" * 4}


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        (r"five business\ndays", "five business\ndays"),
        (r"a\ttab and C:\\parcels", "a\ttab and C:\\parcels"),
        # A backslash that starts no JSON escape, or ends the quote, is as written.
        (r"C:\parcels and \d+", r"C:\parcels and \d+"),
        ("ends on a backslash \\", "ends on a backslash \\"),
        ("plain words", "plain words"),
    ],
)
def test_a_quote_is_read_as_the_json_string_body_it_was_copied_from(quote: str, text: str) -> None:
    assert unescaped(quote) == text


def test_read_text_joins_a_nodes_text_fields_its_passages_and_its_memory_value() -> None:
    node = {
        "content": "Refunds take five business days.",
        "snippet": "Refunds take five",
        "source_uri": "guides/refunds.md",
        "line": 4,
    }
    assert read_text(node) == "Refunds take five business days.\nRefunds take five"
    assert read_text({"value": "a plain value"}) == "a plain value"
    assert read_text({"value": {"b": 1, "a": "naïve"}}) == '{"a": "naïve", "b": 1}'
    assert read_text({"value": None, "title": "no text"}) == "null"
    assert read_text({"source_uri": "guides/refunds.md"}) == ""
    passages = [{"content": "First passage."}, {"content": None}, "x", {"content": "Second."}]
    assert read_text({"content": None, "passages": passages}) == "First passage.\nSecond."


def test_call_text_joins_each_rows_cells_by_a_space_and_rows_by_newlines() -> None:
    call = {"rows": [{"ticket": "T-1", "open": True}, {"ticket": "T-2", "note": None}]}
    assert call_text(call) == "T-1 true\nT-2 null"
    assert call_text({"rows": 3}) == "" and call_text({}) == ""


def test_call_text_reads_a_table_with_its_constants_and_a_csv_text_as_it_is() -> None:
    table = {
        "rows": [["T-1", "waiting on the courier"], ["T-2", 1.5]],
        "constants": {"queue": "returns", "open": True},
    }
    assert call_text(table) == "T-1 waiting on the courier\nT-2 1.5\nreturns true"
    csv = "ticket,state\nT-1,waiting on the courier pickup\n"
    assert call_text({"rows": csv, "constants": None}) == csv
