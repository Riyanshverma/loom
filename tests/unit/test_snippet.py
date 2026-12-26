"""The window a snippet serves of a passage (`server.knowledge.domain.snippet.window`):
around the literal, else the most query words, else the head, at most `chars` long, its
ends on whitespace and never inside a `\\r\\n` pair."""

from __future__ import annotations

import pytest

from server.knowledge.domain.snippet import Window, window
from tests.fixtures.read_surface import WHOLE_ID_NEEDLE

_WORDS = "lorem ipsum dolor sit amet "


def _filler(length: int) -> str:
    return (_WORDS * (length // len(_WORDS) + 1))[:length]


def _placed(text: str, at: int, part: str) -> str:
    """`text` with `part` written over it from offset `at`."""
    return text[:at] + part + text[at + len(part) :]


def _on_whitespace(text: str, w: Window) -> bool:
    return (w.start == 0 or text[w.start - 1].isspace()) and (
        w.end == len(text) or text[w.end].isspace()
    )


def _cut(text: str, chars: int, *, needles=(), whole=False, terms=()) -> Window:
    return window(text, chars=chars, needles=needles, whole=whole, terms=terms)


def test_a_needle_late_in_the_passage_is_in_the_window_whose_ends_are_on_whitespace():
    text = _placed(_filler(1_200), 899, f" {WHOLE_ID_NEEDLE} ")
    w = _cut(text, 300, needles=(WHOLE_ID_NEEDLE,))
    assert w.end - w.start <= 300
    assert w.start <= 900 and 900 + len(WHOLE_ID_NEEDLE) <= w.end
    assert _on_whitespace(text, w)


def test_the_needle_matches_in_any_case():
    text = _placed(_filler(1_200), 599, f" {WHOLE_ID_NEEDLE.upper()} ")
    w = _cut(text, 100, needles=(WHOLE_ID_NEEDLE,))
    assert w.start <= 600 < w.end


def test_a_whole_identifier_skips_the_decoy_that_extends_it():
    text = _placed(_filler(1_200), 199, f" {WHOLE_ID_NEEDLE}3 ")
    text = _placed(text, 899, f" {WHOLE_ID_NEEDLE} ")
    whole = _cut(text, 100, needles=(WHOLE_ID_NEEDLE,), whole=True)
    assert whole.start <= 900 < whole.end
    loose = _cut(text, 100, needles=(WHOLE_ID_NEEDLE,))
    assert loose.start <= 200 < loose.end


def test_without_a_needle_the_window_holds_the_most_query_words():
    text = _placed(_filler(1_200), 99, " kestrel ")
    text = _placed(text, 999, " osprey ")
    both = _cut(text, 1_000, terms=("kestrel", "osprey"))
    assert both.start <= 100 and 1_000 + len("osprey") <= both.end
    earlier = _cut(text, 300, terms=("kestrel", "osprey"))
    assert earlier.start <= 100 < earlier.end and earlier.end <= 1_000


def test_more_distinct_words_win_over_an_earlier_window():
    text = _placed(_filler(1_200), 99, " kestrel ")
    text = _placed(text, 699, " kestrel osprey ")
    w = _cut(text, 100, terms=("kestrel", "osprey"))
    assert w.start <= 700 and 715 <= w.end


def test_a_word_inside_unspaced_chinese_text_is_in_the_window():
    # Fullwidth punctuation ends no run, so the whole passage is one run of
    # `splitByNonAlpha`: the window finds the word as the lexical leg splits it.
    filler = "今天天气很好，我们一起去公园散步。"
    text = filler * 40 + "他们的研究发表在期刊上。" + filler * 10
    w = _cut(text, 100, terms=("研究",))
    assert w.end - w.start <= 100
    assert "研究" in text[w.start : w.end]


def test_no_query_word_gives_the_head():
    text = _filler(1_200)
    w = _cut(text, 300, terms=("kestrel",))
    assert w.start == 0 and 150 <= w.end <= 300
    assert _on_whitespace(text, w)


def test_a_needle_longer_than_the_window_gives_its_first_characters():
    needle = "q" * 500
    text = _placed(_filler(1_200), 400, needle)
    assert _cut(text, 300, needles=(needle,)) == Window(400, 700)


def test_a_short_text_is_served_whole():
    text = _filler(300)
    assert _cut(text, 300, needles=("nothing",)) == Window(0, 300)
    assert _cut(text, 4_000) == Window(0, 300)


@pytest.mark.parametrize("chars", range(40, 200, 7))
@pytest.mark.parametrize("at", [0, 37, 250, 611, 1_150])
def test_a_crlf_pair_is_never_split(chars: int, at: int):
    text = _placed("one line\r\n" * 130, at, WHOLE_ID_NEEDLE)
    for needles in ((WHOLE_ID_NEEDLE,), ()):
        w = _cut(text, chars, needles=needles)
        assert w.end - w.start <= chars
        assert text[w.start - 1 : w.start + 1] != "\r\n" or w.start == 0
        assert text[w.end - 1 : w.end + 1] != "\r\n"
