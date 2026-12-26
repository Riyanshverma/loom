"""`context_layout.trim_kept`: a section's text cut to its budget, and how many of the
text's leading characters the cut keeps, by which a section counts the blocks it served
(`context_pack._PackState.put`). A count too low leaves a served block out of the run's
record; one too high counts a block the cut left out."""

from __future__ import annotations

from server.memory.domain import prompt_fence
from server.memory.domain.context_layout import trim_kept

NONCE = "0" * prompt_fence.NONCE_CHARS
CLOSE = f"\n<</data {NONCE}>>"
MARK = "\n...[truncated]"
# The room trim_kept keeps for its mark past a budget of 20 characters.
MARK_ROOM = 16


def _fenced(body: str) -> tuple[str, int, int]:
    """A lead line, then `body` fenced as data; where the fence's opening marker starts,
    and where its text starts."""
    text = "Lead line.\n" + prompt_fence.fence_block("data", "notes", body, NONCE)
    start = text.index("<<data")
    return text, start, text.index("\n", start) + 1


def test_a_budget_of_20_or_less_keeps_that_many_characters_with_no_mark() -> None:
    text = "abcdefghij" * 5
    assert trim_kept(text, 12) == (text[:12], 12)


def test_a_fence_no_text_of_which_fits_is_left_out_from_its_opening_marker() -> None:
    """Fails when the count names a place past the opening marker, which counts a block of
    the fence the cut left out."""
    text, start, opened = _fenced("x" * 200)
    assert trim_kept(text, opened + 5 + MARK_ROOM) == (text[:start].rstrip() + MARK, start)


def test_a_fence_cut_inside_is_closed_and_counts_the_text_it_keeps() -> None:
    """Fails when the count stops at the opening marker, which leaves the blocks the fence
    kept out of the run's record, or counts the closing marker the cut added."""
    text, _, opened = _fenced("x" * 200)
    kept, at = trim_kept(text, opened + 50 + len(CLOSE) + MARK_ROOM)
    assert at == opened + 50
    assert kept == text[:at] + CLOSE + MARK
