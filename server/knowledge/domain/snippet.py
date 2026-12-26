"""The part of a search hit's passage a snippet serves (`snippet_chars`). Pure: no I/O,
and no embedding call.

A snippet is at most `chars` characters of the passage: around the first match of the
request's literal (`contains`, as a whole identifier under `contains_whole`), else the
part that holds the most distinct query words, else the head. Its ends move inward to
whitespace when that keeps at least half of it and what anchored it, so a word is seldom
cut, and a `\\r\\n` pair is never split.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Sequence
from typing import Final, NamedTuple

from server.core.bm25 import word_spans
from server.knowledge.domain.docset import whole_identifier_bounds

# not a setting: the wire bound of `snippet_chars`
SNIPPET_MIN: Final = 40
# not a setting: the wire bound of `snippet_chars`
SNIPPET_MAX: Final = 4_000


class Window(NamedTuple):
    """A span of a passage's text: `start` included, `end` excluded."""

    start: int
    end: int


def window(
    text: str, *, chars: int, needles: Sequence[str], whole: bool, terms: Collection[str]
) -> Window:
    """The span of `text`, at most `chars` long, that a snippet serves: the whole text when
    it is no longer. Else the first match of any of `needles` (a whole identifier when
    `whole`), in any case, centred, and a match longer than `chars` its first `chars`
    characters; else the span holding the most distinct `terms` (lower-case words as the
    lexical leg splits them), the earliest on a tie; else the head."""
    if len(text) <= chars:
        return Window(0, len(text))
    match = _first_match(text, needles, whole)
    if match is not None and match.end - match.start >= chars:
        return Window(match.start, match.start + chars)
    keep = match or _densest(text, terms, chars) or Window(0, 0)
    return _snapped(text, _centred(keep, chars, len(text)), chars, keep)


def _first_match(text: str, needles: Sequence[str], whole: bool) -> Window | None:
    """Where the earliest match of any of `needles` lies in `text`, in any case; None
    when none matches."""
    found = (m for m in (_pattern(n, whole).search(text) for n in needles if n) if m)
    first = min(found, key=lambda m: m.start("n"), default=None)
    return None if first is None else Window(first.start("n"), first.end("n"))


def _pattern(needle: str, whole: bool) -> re.Pattern[str]:
    """`needle` as a case-insensitive pattern whose group `n` is the needle itself: within
    the bounds a whole identifier keeps (`whole_identifier_bounds`) when `whole`. It
    matches the text as stored, not `docset.whole_identifier_regex`'s lowered text, so
    an offset stays exact where `str.lower()` changes a character's length."""
    left, right = whole_identifier_bounds(needle) if whole else ("", "")
    return re.compile(f"{left}(?P<n>{re.escape(needle)}){right}", re.IGNORECASE)


def _densest(text: str, terms: Collection[str], chars: int) -> Window | None:
    """The span of `text`'s words that holds the most distinct `terms` and fits in `chars`,
    the earliest on a tie; None when no word is a term. Two pointers over the words that
    are terms, in one pass."""
    wanted = set(terms)
    if not wanted:
        return None
    hits = [
        (start, end, word)
        for start, end in word_spans(text)
        if (word := text[start:end].lower()) in wanted
    ]
    held: Counter[str] = Counter()
    best: tuple[int, Window] | None = None
    left = 0
    for i, (_, end, word) in enumerate(hits):
        held[word] += 1
        # A word longer than `chars` on its own leaves the span empty.
        while left <= i and end - hits[left][0] > chars:
            gone = hits[left][2]
            held[gone] -= 1
            if not held[gone]:
                del held[gone]
            left += 1
        if left <= i and (best is None or len(held) > best[0]):
            best = (len(held), Window(hits[left][0], end))
    return None if best is None else best[1]


def _centred(keep: Window, chars: int, length: int) -> Window:
    """A span of `chars` characters with `keep` in its middle, inside `[0, length)`."""
    start = keep.start - (chars - (keep.end - keep.start)) // 2
    start = max(0, min(start, length - chars))
    return Window(start, start + chars)


def _snapped(text: str, span: Window, chars: int, keep: Window) -> Window:
    """`span` with each end moved inward to the nearest whitespace when it would cut a
    word, as long as it keeps `keep` and at least half of `chars`; then never splitting
    a `\\r\\n` pair."""
    start, end = span
    floor = chars // 2
    if start > 0 and not text[start - 1].isspace():
        at = next((i for i in range(start, keep.start) if text[i].isspace()), None)
        if at is not None and end - (at + 1) >= floor:
            start = at + 1
    if end < len(text) and not text[end].isspace():
        inward = range(end - 1, max(keep.end, start) - 1, -1)
        at = next((i for i in inward if text[i].isspace()), None)
        if at is not None and at - start >= floor:
            end = at
    return _unsplit(text, Window(start, end), keep)


def _unsplit(text: str, span: Window, keep: Window) -> Window:
    """`span` without the half of a `\\r\\n` pair it splits at either end, where that
    leaves `keep` whole."""
    start, end = span
    if 0 < start < keep.start and text[start - 1 : start + 1] == "\r\n":
        start += 1
    if keep.end < end < len(text) and text[end - 1 : end + 1] == "\r\n":
        end -= 1
    return Window(start, end)


__all__ = ["SNIPPET_MAX", "SNIPPET_MIN", "Window", "window"]
