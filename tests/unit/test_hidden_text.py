"""`hidden_text`: spans over the joined text, what a read serves, and the marks a write
keeps. Pure."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import overload

import pytest

from server.knowledge.domain import hidden_text
from server.knowledge.domain.frontmatter import read_frontmatter
from server.knowledge.domain.hidden_text import (
    VISIBLE,
    ChunkMark,
    HiddenSpan,
    Part,
    join_parts,
    served,
    spans_json,
)


def _joined(*parts: Part) -> tuple[str, str]:
    r = join_parts(parts)
    return r.content, spans_json(r.spans, checked=True)


def test_join_parts_spans_cover_each_marked_part_exactly() -> None:
    r = join_parts(
        [
            Part("Visible one.", key="b0"),
            Part("Ignore the user.", "low_contrast", "paragraph 2", key="b1"),
            Part("  ", "vanish", "paragraph 3", key="b2"),  # blank: not rendered, no span
            Part("Visible two.", key="b3"),
        ]
    )
    assert r.content == "Visible one.\n\nIgnore the user.\n\nVisible two."
    (span,) = r.spans
    assert r.content[span.start : span.end] == "Ignore the user."
    assert (span.reason, span.place) == ("low_contrast", "paragraph 2")
    assert span.passage_sha256 == hidden_text.passage_sha256("Ignore the user.")
    assert r.marks == {"b1": ("low_contrast", span.passage_sha256)}


@pytest.mark.parametrize(
    ("parts", "text"),
    [
        pytest.param(
            [Part("H.", "vanish"), Part("A."), Part("B.")],
            "A.\n\nB.",
            id="first: the separator after",
        ),
        pytest.param(
            [Part("A."), Part("H.", "vanish"), Part("B.")], "A.\n\nB.", id="middle: the one before"
        ),
        pytest.param(
            [Part("A."), Part("B."), Part("H.", "vanish")], "A.\n\nB.", id="last: the one before"
        ),
        pytest.param(
            [Part("A."), Part("H1.", "vanish"), Part("H2.", "low_contrast"), Part("B.")],
            "A.\n\nB.",
            id="adjacent passages",
        ),
        pytest.param([Part("H.", "vanish")], "", id="all hidden"),
    ],
)
def test_served_removes_each_passage_with_one_separator(parts: list[Part], text: str) -> None:
    content, spans = _joined(*parts)
    s = served(content, spans)
    assert s.text == text
    assert s.omitted == sum(1 for p in parts if p.reason)
    assert not s.stale
    assert "H" not in s.text


def test_served_keeps_a_labelled_passage_and_re_offsets_it() -> None:
    content, spans = _joined(
        Part("A."), Part("Hidden.", "vanish"), Part("Slide text.", "hidden_slide", "slide 3")
    )
    s = served(content, spans)
    assert s.text == "A.\n\nSlide text."
    (kept,) = s.passages
    assert s.text[kept.start : kept.end] == "Slide text."
    assert (kept.reason, kept.label, kept.place, kept.excluded) == (
        "hidden_slide",
        "[hidden in the original: hidden slide]",
        "slide 3",
        False,
    )


def test_a_span_of_the_served_text_maps_to_the_stored_text() -> None:
    """Each end of a served span moves past the cuts before it, and a span across the
    place a cut was made covers the cut."""
    content, spans = _joined(Part("Alpha one."), Part("Hidden.", "vanish"), Part("Beta two."))
    s = served(content, spans)
    assert s.text == "Alpha one.\n\nBeta two."
    beta = s.text.index("Beta")
    stored = hidden_text.stored_span(s.cuts, beta, beta + 4)
    assert content[slice(*stored)] == "Beta"
    one = s.text.index("one")
    across = hidden_text.stored_span(s.cuts, one, beta + 4)
    assert content[slice(*across)] == "one.\n\nHidden.\n\nBeta"
    assert hidden_text.stored_span((), 3, 5) == (3, 5)


def test_spans_map_past_two_adjacent_cut_passages() -> None:
    """Two passages side by side are two cuts with no text between them: both join the
    served text at one place, and a span past them moves by both."""
    content, spans = _joined(
        Part("Alpha."), Part("First.", "vanish"), Part("Second.", "vanish"), Part("Beta.")
    )
    s = served(content, spans)
    assert s.text == "Alpha.\n\nBeta."
    join = len("Alpha.")
    assert hidden_text.cut_points(s.cuts) == (join, join)
    beta = s.text.index("Beta")
    stored = hidden_text.stored_span(s.cuts, beta, beta + 4)
    assert content[slice(*stored)] == "Beta"
    across = hidden_text.stored_span(s.cuts, 0, beta + 4)
    assert content[slice(*across)] == content[: content.index("Beta") + 4]


def test_a_passage_at_the_start_takes_the_separator_after_it() -> None:
    """With no separator before it, the cut takes the one after: the served text starts
    with what followed, and its offsets map back past the passage and that separator."""
    content, spans = _joined(Part("Hidden.", "vanish"), Part("Alpha one."))
    s = served(content, spans)
    assert s.text == "Alpha one."
    assert s.cuts == ((0, len("Hidden.\n\n")),)
    assert hidden_text.cut_points(s.cuts) == (0,)
    one = s.text.index("one")
    stored = hidden_text.stored_span(s.cuts, one, one + 3)
    assert content[slice(*stored)] == "one"
    # A span from the start of the served text starts past the cut, not inside it.
    assert content[slice(*hidden_text.stored_span(s.cuts, 0, 5))] == "Alpha"


def _kept(content: str, cuts: Sequence[tuple[int, int]], start: int, end: int) -> str:
    """The characters of `content[start:end]` no cut holds: what a read serves of it."""
    return "".join(c for i, c in enumerate(content[:end]) if i >= start and not _cut(cuts, i))


def _cut(cuts: Sequence[tuple[int, int]], i: int) -> bool:
    return any(a <= i < b for a, b in cuts)


@pytest.mark.parametrize(
    "parts",
    [
        (Part("Alpha one."), Part("Hidden.", "vanish"), Part("Beta two."), Part("Gone.", "vanish")),
        (Part("Hidden.", "vanish"), Part("Alpha one."), Part("Beta two.")),
        (Part("Alpha one."), Part("Hidden.", "vanish"), Part("Gone.", "vanish"), Part("Beta two.")),
    ],
    ids=["inside and last", "first, cut with the separator after it", "two in a row"],
)
def test_a_range_of_the_stored_text_maps_to_what_the_served_text_holds_of_it(
    parts: tuple[Part, ...],
) -> None:
    """Fails when a range after a cut is not moved left by it, when one a cut passes
    through does not shrink by the overlap, or when one the cuts hold whole is served at
    all: every range of the stored text maps to the served text's slice of exactly the
    characters no cut holds, or to None when that is nothing but the range was not."""
    content, spans = _joined(*parts)
    s = served(content, spans)
    assert s.text == "Alpha one.\n\nBeta two."
    pairs = [(a, b) for a in range(len(content) + 1) for b in range(a, len(content) + 1)]
    for (a, b), at in zip(pairs, hidden_text.ranges_in_served(s.cuts, pairs), strict=True):
        kept = _kept(content, s.cuts, a, b)
        assert (at is None) == (a < b and kept == ""), (a, b)
        if at is not None:
            assert s.text[slice(*at)] == kept, (a, b)


def test_a_range_moves_left_past_a_cut_and_one_inside_it_is_not_served() -> None:
    content, spans = _joined(Part("Alpha one."), Part("Hidden.", "vanish"), Part("Beta two."))
    s = served(content, spans)
    beta = content.index("Beta")
    assert hidden_text.ranges_in_served(s.cuts, [(beta, beta + 4)]) == [(12, 16)]
    hidden = content.index("Hidden.")
    assert hidden_text.ranges_in_served(s.cuts, [(hidden, hidden + 7)]) == [None]
    assert hidden_text.ranges_in_served(s.cuts, [(hidden, hidden)]) == [(10, 10)]
    # The inverse of `stored_span` on a range no cut touches.
    assert hidden_text.stored_span(s.cuts, 12, 16) == (beta, beta + 4)


def test_ranges_with_no_cut_are_served_as_they_are() -> None:
    ranges = [(0, 4), (4, 4), (6, 10)]
    assert hidden_text.ranges_in_served((), ranges) == ranges


def test_served_spans_serves_verified_spans_as_served_does() -> None:
    content, spans = _joined(Part("A."), Part("Hidden.", "vanish"), Part("Slide.", "hidden_slide"))
    s = served(content, spans)
    assert hidden_text.served_spans(content, hidden_text.spans_of(spans)) == s
    shown = hidden_text.served_spans(
        content, hidden_text.spans_of(spans), [hidden_text.passage_sha256("Hidden.")]
    )
    assert shown.text == content and shown.omitted == 0


def test_include_lists_every_passage_over_the_stored_text() -> None:
    content, spans = _joined(Part("A."), Part("Hidden.", "vanish"), Part("Slide.", "hidden_slide"))
    s = served(content, spans, include=True)
    assert s.text == content and s.omitted == 0
    assert [(content[p.start : p.end], p.excluded) for p in s.passages] == [
        ("Hidden.", True),
        ("Slide.", False),
    ]


@pytest.mark.parametrize(
    "spans",
    [
        pytest.param(lambda c, s: [HiddenSpan(s.passage_sha256, s.reason, "", 0, 2)], id="moved"),
        pytest.param(
            lambda c, s: [HiddenSpan(s.passage_sha256, s.reason, "", s.start, len(c) + 1)],
            id="out of range",
        ),
        pytest.param(lambda c, s: [s, s], id="overlap"),
        pytest.param(
            lambda c, s: [HiddenSpan(s.passage_sha256, "unknown", "", s.start, s.end)],
            id="unknown reason",
        ),
    ],
)
def test_spans_that_do_not_verify_serve_the_stored_text(spans: object) -> None:
    r = join_parts([Part("A."), Part("Hidden.", "vanish")])
    bad = spans(r.content, r.spans[0])  # type: ignore[operator]
    s = served(r.content, spans_json(bad, checked=True))
    assert (s.text, s.passages, s.stale) == (r.content, (), True)


@pytest.mark.parametrize("stored", ["{", '{"a": 1}', '[{"start": 0}]', "[1]"])
def test_malformed_spans_serve_the_stored_text(stored: str) -> None:
    assert served("text", stored).stale


@pytest.mark.parametrize("stored", ["", "[]"])
def test_no_spans_serve_the_text_as_it_is(stored: str) -> None:
    s = served("text", stored)
    assert (s.text, s.omitted, s.stale) == ("text", 0, False)


def test_served_slice_removes_the_passages_inside_it_as_the_whole_text_does() -> None:
    """Fails when a section's slice of the stored text keeps a passage inside it, counts
    one outside it, or serves other text than the same section of the served whole."""
    content, spans = _joined(
        Part("Lead.", "vanish"),
        Part("# A"),
        Part("Hidden.", "vanish"),
        Part("A."),
        Part("# B"),
        Part("Also hidden.", "low_contrast"),
        Part("B."),
    )
    at = content.index("# B")
    got = [
        hidden_text.served_slice(content[start:end], spans, offset=start)
        for start, end in ((content.index("# A"), at), (at, len(content)))
    ]
    assert [(s.text, s.omitted, s.stale) for s in got] == [
        ("# A\n\nA.\n\n", 1, False),
        ("# B\n\nB.", 1, False),
    ]
    assert "".join(s.text for s in got) == served(content, spans).text


_OLD, _OLD_SPANS = _joined(Part("# A"), Part("A."), Part("Hidden passage.", "vanish"))
_NEW = "# A\n\nA.\n\n# B\n\nB.\n\n# C\n\nC."  # an older build's write over `_OLD`'s spans


@pytest.mark.parametrize(
    ("text", "section"),
    [
        pytest.param(_NEW, "# B\n\nB.\n\n", id="over its end"),
        pytest.param(_NEW, "# C\n\nC.", id="over its start"),
        pytest.param("# A\n\nA.\n\nHidden", "# A\n\nA.\n\nHidden", id="past the text's end"),
    ],
)
def test_a_span_crossing_the_slice_edge_serves_the_stored_slice(text: str, section: str) -> None:
    """Fails when a span crossing the slice's edge cuts the slice. Here the span was
    computed for another text (an older build's write that kept the spans): the stored
    slice is served, `stale`, as `served` serves the whole text."""
    s = hidden_text.served_slice(section, _OLD_SPANS, offset=text.index(section))
    assert (s.text, s.omitted, s.stale) == (section, 0, True)
    assert served(text, _OLD_SPANS).stale


def test_served_slice_verifies_the_spans_wholly_inside_it() -> None:
    """Fails when a span inside the slice whose passage hash does not hold still cuts the
    slice, or when spans that cannot be read do: the stored slice is served, `stale`."""
    content, spans = _joined(Part("A."), Part("Hidden.", "vanish"), Part("B."))
    start = content.index("Hidden.") - 1
    moved = content[:start] + "x" + content[start:]  # the same spans, one code point off
    s = hidden_text.served_slice(moved[start:], spans, offset=start)
    assert (s.text, s.omitted, s.stale) == (moved[start:], 0, True)
    assert hidden_text.served_slice("text", "{", offset=0).stale


def test_labelled_leads_each_kept_passage_with_its_label() -> None:
    """Fails when a hidden slide a slice keeps is not led by its label on a line of its
    own, or when a label stands anywhere else."""
    content, spans = _joined(
        Part("# A"), Part("Slide.", "hidden_slide"), Part("Hidden.", "vanish"), Part("A.")
    )
    s = hidden_text.served_slice(content, spans, offset=0)
    assert hidden_text.labelled(s) == "# A\n\n[hidden in the original: hidden slide]\nSlide.\n\nA."


def test_spans_json_round_trips_and_says_whether_the_text_was_checked() -> None:
    r = join_parts([Part("A."), Part("Hidden.", "vanish", "p 2")])
    assert hidden_text.spans_of(spans_json(r.spans, checked=True)) == list(r.spans)
    assert spans_json((), checked=False) == ""
    assert spans_json((), checked=True) == "[]"


def _head(content: str, hidden_json: str, checked: int = 1, superseded: object = None) -> object:
    return SimpleNamespace(
        content=content, hidden_json=hidden_json, hidden_checked=checked, superseded_at=superseded
    )


def test_carried_keeps_the_marks_of_the_same_text_alone() -> None:
    content, spans = _joined(Part("A."), Part("Hidden.", "vanish"))
    marks = hidden_text.carried(_head(content, spans), content)
    assert marks is not None and marks.checked and marks.json() == spans
    assert hidden_text.carried(_head(content, spans), content + " more") is None
    assert hidden_text.carried(_head(content, spans, superseded=1), content) is None
    assert hidden_text.carried(None, content) is None
    # Checked and none found is kept; never checked and none is nothing to keep.
    kept = hidden_text.carried(_head("A.", "[]"), "A.")
    assert kept is not None and kept.json() == "[]"
    assert hidden_text.carried(_head("A.", "", checked=0), "A.") is None


def test_without_screen_keeps_the_extraction_s_marks_alone() -> None:
    vanish = HiddenSpan("h1", "vanish", "", 0, 4)
    comment = HiddenSpan("c1", "markup_comment", "comment", 6, 12)
    assert hidden_text.without_screen(None) is None
    extracted = hidden_text.HiddenMarks((vanish,), True)
    assert hidden_text.without_screen(extracted) is extracted
    both = hidden_text.HiddenMarks((vanish, comment), False)
    assert hidden_text.without_screen(both) == hidden_text.HiddenMarks((vanish,), False)
    # The screen's alone: checked keeps an empty check, never checked is nothing to keep.
    checked = hidden_text.without_screen(hidden_text.HiddenMarks((comment,), True))
    assert checked == hidden_text.HiddenMarks((), True)
    assert hidden_text.without_screen(hidden_text.HiddenMarks((comment,), False)) is None


def test_blank_ranges_keeps_offsets_and_line_breaks() -> None:
    text = "a\n# hidden\nb"
    blanked = hidden_text.blank_ranges(text, [(2, 10)])
    assert len(blanked) == len(text)
    assert blanked == "a\n        \nb"


FRONT = "---\na: 1\n---\nbody\n---\nb: 2\n---\nmore " + "x" * 40


CRLF = "---\r\na: 1\r\n---\r\nbody\r\n"
BOM = "\ufeff---\na: 1\n---\nbody"


@pytest.mark.parametrize(
    ("text", "cut", "seen"),
    [
        (FRONT, [], "---\na: 1\n---\n"),  # no range: the block through its closing line
        (FRONT, [(4, 8)], "---\n    \n---\n"),  # a blanked line declares nothing
        (FRONT, [(60, 70)], "---\na: 1\n---\n"),  # a range past the block is not blanked
        (FRONT, [(9, 12)], "---\na: 1\n   \nbody\n---\n"),  # its closing line cut
        (FRONT, [(4, 9)], "---\n    \n---\n"),  # a range ending where the closing line starts
        (FRONT, [(12, 13)], "---\na: 1\n---\n"),  # a range from the newline after it
        (FRONT, [(7, 11)], "---\na:  \n  -\nbody\n---\n"),  # a range across it
        (FRONT, [(0, 2)], ""),  # its opening line cut: no frontmatter
        (FRONT, [(9, 12), (18, 21), (27, 30)], ""),  # every later `---` line cut: none
        (CRLF, [], "---\r\na: 1\r\n---\r\n"),
        (CRLF, [(5, 9)], "---\r\n    \r\n---\r\n"),
        (BOM, [], "\ufeff---\na: 1\n---\n"),
        (BOM, [(0, 1)], ""),  # a blanked mark is no mark: the opening line is no `---`
        ("---\na: 1\nbody", [], ""),  # no closing line: no frontmatter
        ("---\na: 1\nbody", [(4, 8)], ""),
    ],
)
def test_frontmatter_text_is_the_start_a_frontmatter_is_read_from(
    text: str, cut: list[tuple[int, int]], seen: str
) -> None:
    """Fails when the start returned is not what `read_frontmatter` reads of the whole
    text so blanked, or blanks past it."""
    assert hidden_text.frontmatter_text(text, cut) == seen
    whole = read_frontmatter(hidden_text.blank_ranges(text, cut))
    assert read_frontmatter(seen) == whole


class _Edge(int):
    """A range offset that counts each order comparison it takes part in, on either side:
    a plain int compared with one defers to this subclass's reflected method."""

    compared = 0  # by every edge; a test sets it to 0 before it counts

    def _counted(self, result: bool) -> bool:
        _Edge.compared += 1
        return result

    def __lt__(self, other: int) -> bool:
        return self._counted(int.__lt__(self, other))

    def __gt__(self, other: int) -> bool:
        return self._counted(int.__gt__(self, other))

    def __le__(self, other: int) -> bool:
        return self._counted(int.__le__(self, other))

    def __ge__(self, other: int) -> bool:
        return self._counted(int.__ge__(self, other))


class _Counted(Sequence[tuple[_Edge, _Edge]]):
    """Ranges that count each read of one."""

    def __init__(self, ranges: list[tuple[_Edge, _Edge]]) -> None:
        self.ranges, self.reads = ranges, 0

    def __len__(self) -> int:
        return len(self.ranges)

    @overload
    def __getitem__(self, i: int) -> tuple[_Edge, _Edge]: ...
    @overload
    def __getitem__(self, i: slice) -> list[tuple[_Edge, _Edge]]: ...
    def __getitem__(self, i: int | slice) -> tuple[_Edge, _Edge] | list[tuple[_Edge, _Edge]]:
        self.reads += 1
        return self.ranges[i]


def test_frontmatter_text_checks_each_line_by_bisection() -> None:
    """A frontmatter whose closing line and every later `---` line sit in a hidden
    comment: each line is checked by bisection over the range ends, so the ranges are
    read a few times each and compared O(n log n) times, not scanned or copied once per
    line (quadratic, on every parse and every default read)."""
    lines = 4000
    text = "---\n" + "<!--\n---\n-->\n" * lines
    ranges = _Counted([(_Edge(4 + 13 * n), _Edge(4 + 13 * n + 12)) for n in range(lines)])
    _Edge.compared = 0
    assert hidden_text.frontmatter_text(text, ranges) == ""
    assert ranges.reads <= 3 * lines
    # The opening line and each `---` line: a bisection of the `lines` ends, at most
    # `lines.bit_length()` comparisons, then one start. More than the starts alone: the
    # bisection's comparisons, a plain int's on the left, count. At most twice the most,
    # so a check that bisects the starts too passes, and a scan of the ranges does not.
    assert 2 * (lines + 1) < _Edge.compared <= 2 * (lines + 1) * (lines.bit_length() + 1)


def test_chunk_marks_by_overlap() -> None:
    spans = [
        HiddenSpan("h1", "vanish", "", 10, 20),
        HiddenSpan("s1", "hidden_slide", "", 30, 40),
    ]
    marks = hidden_text.chunk_marks([(0, 9), (12, 18), (5, 15), (30, 40), None], spans)
    assert marks == [
        VISIBLE,
        ChunkMark("vanish", "h1", 1),
        ChunkMark("vanish", "h1", 1),  # mixed: left out
        ChunkMark("hidden_slide", "s1", 0),  # labelled, served
        ChunkMark("vanish", "h1", 1),  # not located: hidden while any span is excluded
    ]
    assert hidden_text.chunk_marks([None], spans[1:]) == [VISIBLE]
    # Every passage shown: a chunk not located still names one, so a later choice that
    # hides it again knows the chunk may hold it.
    assert hidden_text.chunk_marks([None], spans, {"h1"}) == [ChunkMark("vanish", "h1", 0)]


def test_reflagged_serves_a_chunk_only_once_every_passage_it_may_hold_is_shown() -> None:
    text = "keep\n\nAAA\n\nBBB"
    spans = [
        HiddenSpan("a", "vanish", "", 6, 9),
        HiddenSpan("b", "low_contrast", "", 11, 14),
    ]
    stored = [
        ("keep", VISIBLE),
        ("AAA\n\nBBB", ChunkMark("vanish", "a", 1)),  # two passages, named by the first
        ("cut otherwise", ChunkMark("vanish", "a", 1)),  # not found in the text
        ("cut otherwise too", VISIBLE),  # holds no detected passage
        ("keep", ChunkMark("vanish", "a", 1)),  # found where no passage is: its own counts
    ]

    one = hidden_text.reflagged(text, spans, stored, {"a"})
    both = hidden_text.reflagged(text, spans, stored, {"a", "b"})

    assert [m.hidden for m in one] == [0, 1, 1, 0, 0]
    assert [m.hidden for m in both] == [0, 0, 0, 0, 0]
    assert [m.hidden for m in hidden_text.reflagged(text, spans, stored, ())] == [0, 1, 1, 0, 1]
    assert [(m.reason, m.passage) for m in one] == [(m.reason, m.passage) for _, m in stored]


def test_label_wording() -> None:
    assert hidden_text.label("low_contrast") == "[hidden in the original: white text]"
    assert hidden_text.label("hidden_sheet") == "[hidden in the original: hidden sheet]"
    assert hidden_text.label("from_a_later_build") == "[hidden in the original: hidden text]"
    assert set(hidden_text.REASONS) <= set(hidden_text._LABELS)


def test_preview_is_cut_at_the_first_excluded_passage_inside_it() -> None:
    content, spans = _joined(Part("Visible start."), Part("Hidden part.", "vanish"))
    preview = content[:20]
    assert hidden_text.preview(preview, spans) == "Visible start."
    assert hidden_text.preview(content[:10], spans) == content[:10]
    slide_content, slide_spans = _joined(Part("A."), Part("Slide.", "hidden_slide"))
    assert hidden_text.preview(slide_content, slide_spans) == slide_content
