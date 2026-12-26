"""An assistant answer's quality trail (`server.assistant.domain.trail`): its support grade,
abstention and failed checks as closed words, and its words and long sentences counted
over its prose alone."""

from __future__ import annotations

from typing import get_args, get_type_hints

import pytest

from server.assistant.domain import citations
from server.assistant.domain.trail import LONG_SENTENCE_WORDS, TRAIL_KEYS, trail_args

# One citation of each kind `citations.parse` reads, as an answer writes it.
_CITED = {
    "memory": "[memory:owner@example.com@v3]",
    "doc": "[doc:notes/plan.md § Plan > Dates, revision 2]",
    "help": "[help:features/setup.md § Install]",
    "code": "[code:src/app.py:9]",
    "sql": "```sql\nSELECT count() FROM events\n```",
    # A quote's words are the read's, never the answer's prose.
    "live": '[live:0123456789ab | "Seven orders shipped late this week"]',
}


def _words(n: int) -> str:
    return " ".join(["word"] * n)


def _trail(
    answer: str,
    *,
    support: str = "supported",
    abstained: bool = False,
    check_failed: bool = False,
) -> dict[str, str]:
    return trail_args(answer, support=support, abstained=abstained, check_failed=check_failed)


def test_the_keys_are_the_trail_keys_and_the_flags_are_closed_words() -> None:
    trail = _trail("Yes.", support="unsupported", abstained=True, check_failed=True)
    assert tuple(trail) == TRAIL_KEYS
    assert trail == {
        "out_support": "unsupported",
        "out_abstain": "true",
        "out_check_failed": "true",
        "out_words": "1",
        "out_long_sentences": "0",
    }


@pytest.mark.parametrize("grade", ["supported", "unsupported", "unchecked", "none"])
def test_a_known_grade_is_kept(grade: str) -> None:
    assert _trail("Yes.", support=grade)["out_support"] == grade


@pytest.mark.parametrize("grade", ["", "partly", "Supported"])
def test_an_unknown_grade_reads_unchecked(grade: str) -> None:
    assert _trail("Yes.", support=grade)["out_support"] == "unchecked"


def test_a_sentence_is_long_past_the_bar_and_not_at_it() -> None:
    assert LONG_SENTENCE_WORDS == 30
    over, at = _words(31) + ".", _words(30) + "."
    assert _trail(over)["out_long_sentences"] == "1"
    assert _trail(at)["out_long_sentences"] == "0"
    both = _trail(f"{over} {at} {over}")
    assert (both["out_words"], both["out_long_sentences"]) == ("92", "2")
    # !, ? and a line break end a sentence too.
    ended = f"{_words(20)}! {_words(20)}? {_words(20)}\n{_words(20)}"
    assert _trail(ended)["out_long_sentences"] == "0"


def test_list_items_headings_and_table_rows_end_where_their_line_does() -> None:
    bullets = f"- {_words(20)}\n- {_words(20)}"
    assert (_trail(bullets)["out_words"], _trail(bullets)["out_long_sentences"]) == ("40", "0")
    numbered = f"1. {_words(20)}\n2) {_words(20)}\n\n10. {_words(3)}"
    # An ordinal is no word.
    assert (_trail(numbered)["out_words"], _trail(numbered)["out_long_sentences"]) == ("43", "0")
    table = "## Heading\n| a | b |\n| --- | --- |\n" + f"| {_words(20)} | {_words(20)} |\n" * 2
    assert _trail(table)["out_long_sentences"] == "2"
    assert _trail(table)["out_words"] == str(1 + 2 + 80)


def test_fenced_code_and_citations_are_not_prose() -> None:
    code = f"Run this.\n```python\n{_words(200)}\n```\nThen `inline_name` works."
    assert _trail(code)["out_words"] == str(2 + 3)
    unclosed = f"Run this.\n```\n{_words(200)}"
    assert _trail(unclosed)["out_words"] == "2"
    cited = (
        "It is weekly [memory:release-policy@v7], per [doc:notes/a.md § Plan > Dates, "
        "revision 3], [help:features/x.md § X] and [code:src/app.py:9]."
    )
    assert _trail(cited)["out_words"] == str(len("It is weekly per and".split()))


def test_no_kind_of_citation_counts_as_prose() -> None:
    """A citation form `citations.parse` learns is left out of the words too: this fails
    until it has a case here."""
    assert set(_CITED) == set(get_args(get_type_hints(citations.Citation)["kind"]))
    for kind, cited in _CITED.items():
        assert [c.kind for c in citations.parse(cited)] == [kind]
        assert _trail(f"It holds.\n{cited}\nThat is all.")["out_words"] == "5", kind


def test_a_word_joined_by_an_apostrophe_or_a_hyphen_counts_once() -> None:
    assert _trail("Don't run end-to-end tests on it’s own.")["out_words"] == "7"
