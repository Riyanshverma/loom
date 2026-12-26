"""Text an original file hid from its readers, and what each read serves of it.

An extractor marks the blocks a reader of the original does not see (white text, a
hidden run, invisible PDF text) with `attrs.hidden_text = {reason, place}`; a hidden
PPTX slide or XLSX sheet keeps its boolean `attrs.hidden`. The renderers join an
artifact's blocks through `join_parts`, which records each marked block's span over the
joined text, and a document row stores those spans (`hidden_json`) beside its text.
Default reads serve the text without the passages a detected reason hid (`served`); a
hidden slide or sheet is served, labelled. Spans are verified against the text at every
read, and a document whose spans do not verify serves as if it held none.

Offsets are code points of the stored text, end exclusive. Pure: no I/O.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from server.knowledge.domain import section_split, unfurl

if TYPE_CHECKING:
    from server.knowledge.domain.extract.artifact import Locator

# A line `section_split.frontmatter_block` opens or closes a frontmatter with.
_RULE_LINE = re.compile(r"^---\r*$", re.MULTILINE)
LABELLED_ONLY: frozenset[str] = frozenset({"hidden_slide", "hidden_sheet"})  # served, labelled
# The reasons an extractor marks a block with (`docs/reference/extractor-contract.md`), and
# the only ones an extractor's response may carry (`validate.parse_artifact`'s default).
EXTRACTED: frozenset[str] = frozenset(
    {
        "vanish",
        "spec_vanish",
        "web_hidden",
        "low_contrast",
        "tiny_font",
        "hidden_attribute",
        "display_none",
        "visibility_hidden",
        "font_size_zero",
        "opacity_zero",
        "color_matches_background",
        "render_mode_invisible",
    }
)
# The write-path screen's reasons (`server/knowledge/domain/screen.py`): each write
# computes them again and drops them from its base (`screening.combined`).
SCREEN_REASONS: frozenset[str] = frozenset({"markup_comment", "invisible_markup", "secret_held"})
# The reasons default reads leave out of what they serve, and the blocks of an artifact
# the server stored may carry.
DETECTED: frozenset[str] = EXTRACTED | SCREEN_REASONS
# A held secret's placeholder: never served to agents, and no person shows it to them (it
# holds no text of the value, which is sealed apart).
HELD = "secret_held"
COMMENT = "markup_comment"  # an HTML comment's passage, which the screen marks
REASONS: frozenset[str] = DETECTED | LABELLED_ONLY
CHECKED_FORMATS: tuple[str, ...] = ("docx", "html", "pdf")
PLACE_CHARS_MAX = 200  # not a setting: the contract's bound on `place`
VISIBLE_MAX = 1_000  # not a setting: entries one `hidden_visible` holds
# The migration that adds `hidden_visible`: every live replica runs it before a person's
# choice or a recheck is written, so no older build drops or republishes them.
HIDDEN_VISIBLE_MIGRATION = 231
SEPARATOR = "\n\n"  # what both renderers join parts with, and what `served` removes
_LABELS: Mapping[str, str] = {
    "vanish": "hidden text",
    "spec_vanish": "hidden text",
    "web_hidden": "hidden on the web",
    "low_contrast": "white text",
    "tiny_font": "tiny text",
    "hidden_attribute": "hidden element",
    "display_none": "hidden element",
    "visibility_hidden": "hidden element",
    "font_size_zero": "zero-size text",
    "opacity_zero": "transparent text",
    "color_matches_background": "white text",
    "render_mode_invisible": "invisible text",
    "markup_comment": "comment",
    "invisible_markup": "invisible markup",
    "secret_held": "held secret",
    "hidden_slide": "hidden slide",
    "hidden_sheet": "hidden sheet",
}
_SPAN_KEYS = frozenset({"passage_sha256", "reason", "place", "start", "end"})


@dataclass(frozen=True)
class HiddenSpan:
    passage_sha256: str
    reason: str
    place: str
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "end": self.end,
            "passage_sha256": self.passage_sha256,
            "place": self.place,
            "reason": self.reason,
            "start": self.start,
        }


@dataclass(frozen=True)
class Part:
    """One rendered block, as a renderer joins it."""

    text: str
    reason: str = ""  # '' visible
    place: str = ""
    key: str = ""  # the block id (structural chunks map to it)


@dataclass(frozen=True)
class Rendered:
    content: str
    spans: tuple[HiddenSpan, ...]
    marks: Mapping[str, tuple[str, str]]  # block id -> (reason, passage_sha256)
    # block id -> where its text starts in `content`, for each block joined
    starts: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class HiddenMarks:
    """What a write stores of its text's hidden passages."""

    spans: tuple[HiddenSpan, ...]
    checked: bool

    def ranges(self) -> list[tuple[int, int]]:
        return [(s.start, s.end) for s in self.spans]

    def json(self) -> str:
        return spans_json(self.spans, checked=self.checked)


@dataclass(frozen=True)
class ChunkMark:
    reason: str = ""
    passage: str = ""
    hidden: int = 0


VISIBLE = ChunkMark()


@dataclass(frozen=True)
class ServedPassage:
    passage_sha256: str
    reason: str
    label: str
    place: str
    start: int
    end: int
    excluded: bool


@dataclass(frozen=True)
class Served:
    text: str
    omitted: int  # passages left out
    passages: tuple[ServedPassage, ...]  # those present in `text`, offsets into it
    stale: bool  # the stored spans did not verify: `text` is the stored text
    # The ranges of the stored text left out (each passage with its separator), in order.
    cuts: tuple[tuple[int, int], ...] = ()


def passage_sha256(text: str) -> str:
    """A passage's hash: `section_split.body_sha256` (NFC, whitespace collapsed), so the
    same text extracted again hashes the same."""
    return section_split.body_sha256(text)


def label(reason: str) -> str:
    """What a read prints beside a passage the original hid; a reason a later build
    stored reads as hidden text."""
    return f"[hidden in the original: {_LABELS.get(reason, 'hidden text')}]"


def check_block_attrs(
    attrs: Mapping[str, Any], kind: str, reasons: Collection[str]
) -> tuple[str, str] | None:
    """The (attrs key, rule) a block's hidden-text attrs break, None when they hold: a
    `hidden_text` that is not an object of exactly `reason` and `place`, a reason not in
    `reasons`, a place that is not a string of at most PLACE_CHARS_MAX characters, or a
    hidden heading (its text would title the sections under it)."""
    if "hidden_text" not in attrs:
        return None
    mark = attrs["hidden_text"]
    if not isinstance(mark, dict) or set(mark) != {"reason", "place"}:
        return "hidden_text", "is not an object of reason and place"
    reason, place = mark["reason"], mark["place"]
    if not isinstance(reason, str) or reason not in reasons:
        return "hidden_text.reason", f"{str(reason)[:40]!r} is not a reason this artifact may carry"
    if not isinstance(place, str) or len(place) > PLACE_CHARS_MAX:
        return "hidden_text.place", f"is not a string of at most {PLACE_CHARS_MAX} characters"
    if kind == "heading":
        return "hidden_text", "marks a heading; hidden text is a paragraph"
    return None


def block_mark(fmt: str, attrs: Mapping[str, Any], locator: Locator) -> tuple[str, str] | None:
    """(reason, place) of a block the original hid; None for a visible one."""
    mark = attrs.get("hidden_text")
    if isinstance(mark, dict):
        return str(mark["reason"]), str(mark["place"])
    if attrs.get("hidden") is True:
        if fmt == "pptx":
            return "hidden_slide", f"slide {locator.page_start}"
        if fmt == "xlsx":
            return "hidden_sheet", f"sheet {locator.sheet}"
    return None


def join_parts(parts: Sequence[Part]) -> Rendered:
    """The parts with text joined by SEPARATOR, a span over exactly each marked part's
    text, each marked part's (reason, passage hash) by its key, and where each keyed
    part's text starts."""
    pieces: list[str] = []
    spans: list[HiddenSpan] = []
    marks: dict[str, tuple[str, str]] = {}
    starts: dict[str, int] = {}
    at = 0
    for p in parts:
        if not p.text.strip():
            continue
        if pieces:
            pieces.append(SEPARATOR)
            at += len(SEPARATOR)
        if p.key:
            starts[p.key] = at
        if p.reason:
            sha = passage_sha256(p.text)
            spans.append(HiddenSpan(sha, p.reason, p.place, at, at + len(p.text)))
            if p.key:
                marks[p.key] = (p.reason, sha)
        pieces.append(p.text)
        at += len(p.text)
    return Rendered("".join(pieces), tuple(spans), marks, starts)


def spans_json(spans: Sequence[HiddenSpan], *, checked: bool) -> str:
    """`hidden_json`: '' when not checked and no span, else the spans as a JSON list,
    keys sorted."""
    if not checked and not spans:
        return ""
    return json.dumps([s.to_dict() for s in spans], sort_keys=True, separators=(",", ":"))


def _load(hidden_json: str) -> list[HiddenSpan] | None:
    """The spans `hidden_json` holds; None when it is not a list of well-formed spans."""
    if not hidden_json or hidden_json == "[]":
        return []
    try:
        raw = json.loads(hidden_json)
    except ValueError:
        return None
    if not isinstance(raw, list):
        return None
    out: list[HiddenSpan] = []
    for d in raw:
        if not isinstance(d, dict) or set(d) != _SPAN_KEYS:
            return None
        sha, reason, place = d["passage_sha256"], d["reason"], d["place"]
        start, end = d["start"], d["end"]
        if not (isinstance(sha, str) and isinstance(reason, str) and isinstance(place, str)):
            return None
        if type(start) is not int or type(end) is not int:
            return None
        out.append(HiddenSpan(sha, reason, place, start, end))
    return out


def spans_of(hidden_json: str) -> list[HiddenSpan]:
    """The spans `hidden_json` holds; [] for '', '[]' or a value that is not a list of
    well-formed spans."""
    return _load(hidden_json) or []


def verified(content: str, spans: Sequence[HiddenSpan]) -> bool:
    """Whether every span lies in `content`, in order and apart, with a known reason, and
    the text it covers hashes to its passage hash."""
    last, length = 0, len(content)
    for s in spans:
        placed = last <= s.start < s.end <= length and s.reason in REASONS
        if not placed or passage_sha256(content[s.start : s.end]) != s.passage_sha256:
            return False
        last = s.end
    return True


def merged(content: str, spans: Sequence[HiddenSpan]) -> tuple[HiddenSpan, ...]:
    """`spans` over `content` sorted, each run of overlapping ones one span over their
    union, named by a held placeholder among them, else by the first: in order and apart,
    as `verified` takes them. Each span's passage hash is computed over `content`, once
    per span returned, so the hashing stays linear in the text however the spans nest."""
    runs: list[tuple[int, int, HiddenSpan]] = []  # start, end, the span that names it
    for s in sorted(spans, key=lambda s: (s.start, s.end)):
        if runs and s.start < runs[-1][1]:
            start, end, name = runs[-1]
            named = s if s.reason == HELD and name.reason != HELD else name
            runs[-1] = (start, max(end, s.end), named)
        else:
            runs.append((s.start, s.end, s))
    return tuple(
        HiddenSpan(passage_sha256(content[start:end]), name.reason, name.place, start, end)
        for start, end, name in runs
    )


def excluded(span: HiddenSpan, visible: Collection[str] = ()) -> bool:
    """Whether default reads leave the passage out: a detected reason, not a hidden slide
    or sheet, whose passage no person shows to agents (`visible`); a held secret's
    placeholder always."""
    if span.reason == HELD:
        return True
    return span.reason not in LABELLED_ONLY and span.passage_sha256 not in visible


def cut_ranges(spans: Sequence[HiddenSpan]) -> list[tuple[int, int]]:
    """The ranges of `spans` a default read leaves out while no person shows a passage
    (`excluded`): the most any read cuts. A parse, which has no reader, reads a
    frontmatter with them blanked, so its record holds nothing a read leaves out."""
    return [(s.start, s.end) for s in spans if excluded(s)]


def holds_hidden_text(hidden_json: str, visible: Collection[str] = ()) -> bool:
    """Whether a row's original holds a passage default reads leave out, so only a person
    downloads its bytes. Unverified: those bytes do not change with the text. Spans that
    cannot be read count as such a passage."""
    spans = _load(hidden_json)
    return spans is None or any(excluded(s, visible) for s in spans)


def _passage(s: HiddenSpan, start: int, *, excluded: bool) -> ServedPassage:
    end = start + s.end - s.start
    return ServedPassage(s.passage_sha256, s.reason, label(s.reason), s.place, start, end, excluded)


def _without(
    content: str, spans: Sequence[HiddenSpan], visible: Collection[str]
) -> tuple[str, tuple[tuple[int, int], ...], tuple[ServedPassage, ...]]:
    """`content` with every excluded span cut out together with one separator beside it
    (the one before it while that one is still in the text, else the one after it), the
    ranges cut, and the kept spans re-offset into the result. One pass."""
    out: list[str] = []
    cuts: list[tuple[int, int]] = []
    kept: list[ServedPassage] = []
    pos = removed = 0
    sep = len(SEPARATOR)
    for s in spans:
        if not excluded(s, visible):
            kept.append(_passage(s, s.start - removed, excluded=False))
            continue
        cut, end = s.start, s.end
        if cut - sep >= pos and content[cut - sep : cut] == SEPARATOR:
            cut -= sep
        elif content[end : end + sep] == SEPARATOR:
            end += sep
        out.append(content[pos:cut])
        cuts.append((cut, end))
        removed += end - cut
        pos = end
    out.append(content[pos:])
    return "".join(out), tuple(cuts), tuple(kept)


def served(
    content: str, hidden_json: str, visible: Collection[str] = (), *, include: bool = False
) -> Served:
    """The text one read serves of a document: with `include` (a person's opt-in) the
    stored text, every passage listed; else the stored text without its excluded
    passages, the labelled ones listed. Spans that do not verify serve the stored text,
    no passage listed, `stale` set."""
    spans = _load(hidden_json)
    if spans is None or not verified(content, spans):
        return Served(content, 0, (), True)
    if include:
        passages = tuple(_passage(s, s.start, excluded=excluded(s, visible)) for s in spans)
        return Served(content, 0, passages, False)
    return served_spans(content, spans, visible)


def served_spans(
    content: str, spans: Sequence[HiddenSpan], visible: Collection[str] = ()
) -> Served:
    """`served` of `content` for `spans` already verified against it (a write's marks, a
    row's `row_spans`): the text without its excluded passages, the others listed."""
    text, cuts, kept = _without(content, spans, visible)
    return Served(text, len(cuts), kept, False, cuts)


def cut_points(cuts: Sequence[tuple[int, int]]) -> tuple[int, ...]:
    """Where each of `cuts` of the stored text (in order) falls in the served text that
    leaves them out: the place the text either side of it joins."""
    out: list[int] = []
    removed = 0
    for a, b in cuts:
        out.append(a - removed)
        removed += b - a
    return tuple(out)


def stored_span(cuts: Sequence[tuple[int, int]], start: int, end: int) -> tuple[int, int]:
    """A span of a served text, which leaves `cuts` of the stored text out (in order), as
    offsets into the stored text: each end moved past the cuts before it, so a span
    across the place a cut was made covers the cut."""
    at = _stored_at(cuts, start, past=True)
    return at, max(at, _stored_at(cuts, end, past=False))


def ranges_in_served(
    cuts: Sequence[tuple[int, int]], ranges: Sequence[tuple[int, int]]
) -> list[tuple[int, int] | None]:
    """Each of `ranges` of the stored text in the served text that leaves `cuts` of it
    out (`unfurl.served_ranges`), so that the served text's `[start:end]` is what the read
    serves of the range. None for a range the cuts leave out whole, of which the read
    serves nothing; an empty range stays one. It undoes `stored_span` for a range no cut
    overlaps."""
    served = unfurl.served_ranges(ranges, cuts)
    return [
        None if start < end and at == to else (at, to)
        for (start, end), (at, to) in zip(ranges, served, strict=True)
    ]


def _stored_at(cuts: Sequence[tuple[int, int]], pos: int, *, past: bool) -> int:
    """Offset `pos` of a served text in the stored text; a cut made exactly there is
    passed over when `past` (the character at `pos` follows it), else not."""
    shift = 0
    for a, b in cuts:
        at = a - shift  # where the cut was made in the served text
        if at > pos or (at == pos and not past):
            break
        shift += b - a
    return pos + shift


def served_slice(
    body: str, hidden_json: str, visible: Collection[str] = (), *, offset: int
) -> Served:
    """`served` of `body`, a section's slice of the stored text from code point
    `offset`: the excluded spans over it removed, each verified against it. A span
    crossing the slice's edge does not verify: a record parsed with the spans blanked
    puts no section's edge inside a passage, but one parsed from the text with its
    passages in (an older build's) can. Spans that do not verify serve the stored slice,
    `stale` set."""
    spans = _load(hidden_json)
    if spans is None:
        return Served(body, 0, (), True)
    end = offset + len(body)
    over = [
        replace(s, start=s.start - offset, end=s.end - offset)
        for s in spans
        if s.start < end and s.end > offset
    ]
    if not verified(body, over):
        return Served(body, 0, (), True)
    text, cuts, kept = _without(body, over, visible)
    return Served(text, len(cuts), kept, False, cuts)


def labelled(s: Served) -> str:
    """`s.text` with each passage it lists led by its label on a line of its own, as a
    chunk with a label is led by it."""
    parts: list[str] = []
    pos = 0
    for p in s.passages:
        parts += (s.text[pos : p.start], p.label, "\n")
        pos = p.start
    parts.append(s.text[pos:])
    return "".join(parts)


def without_hidden(content: str, spans: Sequence[HiddenSpan]) -> tuple[str, int]:
    """`content` without the excluded `spans` (already verified), and how many."""
    text, cuts, _ = _without(content, spans, ())
    return text, len(cuts)


def blank_ranges(text: str, ranges: Sequence[tuple[int, int]]) -> str:
    """`text` with every character of `ranges` (sorted by start; one may lie inside
    another, as a held value inside a quoted section) but the newline replaced by a space:
    offsets and line numbers kept."""
    if not ranges:
        return text
    parts: list[str] = []
    pos = 0
    for first, end in ranges:
        start = max(first, pos)
        if end <= start:
            continue
        parts += (text[pos:start], "".join(c if c == "\n" else " " for c in text[start:end]))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def frontmatter_text(text: str, ranges: Sequence[tuple[int, int]]) -> str:
    """The start of `text` with `ranges` (in order and apart) blanked that a frontmatter
    is read from (`section_split.frontmatter_block`): through the first `---` line after
    the opening one that no range touches, as a blanked line is no `---` line; '' when
    the text opens no frontmatter so blanked. `read_frontmatter` of it equals that of the
    whole text blanked, and only the ranges before its end are blanked. Each `---` line
    is checked against the ranges by bisection, not one range at a time."""
    ends = [e for _, e in ranges]

    def touched(start: int, end: int) -> bool:
        i = bisect_right(ends, start)  # the first range that ends past `start`
        return i < len(ends) and ranges[i][0] < end

    first = text.find("\n")
    if first < 0 or touched(0, first) or text[:first].lstrip("\ufeff").rstrip("\r") != "---":
        return ""
    close = next((m for m in _RULE_LINE.finditer(text, first + 1) if not touched(*m.span())), None)
    if close is None:
        return ""
    end = min(close.end() + 1, len(text))
    return blank_ranges(text[:end], [(s, min(e, end)) for s, e in ranges if s < end])


def shape_changed(
    text: str, before: Sequence[tuple[int, int]], after: Sequence[tuple[int, int]]
) -> bool:
    """Whether hiding `after` in place of `before` changes the section split of `text`:
    a hidden passage that holds a heading, a fence or a marker line. The split reads
    the text the chunker reads (`chunking.chunk_document`)."""
    unmarked = section_split.blank_markers(text)

    def split(ranges: Sequence[tuple[int, int]]) -> list[tuple[Any, ...]]:
        sections = section_split.detect_sections(blank_ranges(unmarked, ranges))
        return [(s.path, s.depth, s.start, s.end) for s in sections]

    return split(before) != split(after)


def new_since_review(spans: Sequence[HiddenSpan], reviewed: Collection[str]) -> list[str]:
    """The detected passages of `spans` no person has reviewed, in order, unique; a held
    secret's placeholder is not one (no person shows it)."""
    seen = set(reviewed)
    out: list[str] = []
    for s in spans:
        if s.reason in DETECTED and s.reason != HELD and s.passage_sha256 not in seen:
            seen.add(s.passage_sha256)
            out.append(s.passage_sha256)
    return out


def row_spans(row: Any) -> list[HiddenSpan]:
    """A document row's stored spans when they verify against its text, else none."""
    spans = spans_of(row.hidden_json)
    return spans if verified(row.content, spans) else []


def row_ranges(row: Any) -> list[tuple[int, int]]:
    """The ranges a document row's parse record and sections are computed with
    (`row_spans`), and its quoted sections (`unfurl.ranges_of`), which open no heading
    and name nothing. Its chunks were cut with the same ranges as `apart`, unless they
    were re-flagged in place by a recheck that left the section split as it was."""
    return sorted({*((s.start, s.end) for s in row_spans(row)), *unfurl.ranges_of(row)})


def row_shape(row: Any) -> str:
    """A document row's text with its `row_ranges` blanked: what the parse reads
    headings, markers and names in, so hidden text opens no section and names nothing."""
    return blank_ranges(row.content, row_ranges(row))


def mark_for(reason: str, passage: str, visible: Collection[str] = ()) -> ChunkMark:
    """The mark of a chunk cut from one block: hidden when the reason is detected and no
    person shows its passage; a held secret's always."""
    if not reason:
        return VISIBLE
    shown = passage in visible and reason != HELD
    return ChunkMark(reason, passage, int(reason in DETECTED and not shown))


def chunk_marks(
    ranges: Sequence[tuple[int, int] | None],
    spans: Sequence[HiddenSpan],
    visible: Collection[str] = (),
) -> list[ChunkMark]:
    """Per chunk (its (start, end) in the text, or None when not located): the first span
    it overlaps names its reason and passage, a held secret's placeholder before any
    other, so a chunk that holds one is never embedded; it is hidden when it overlaps any
    excluded span (a chunk mixing visible and hidden text is left out). A chunk not
    located may hold any passage: a held placeholder names it, else the first excluded
    span, else the first detected one, and it is hidden when any span is excluded. So a
    chunk marked without a reason holds no detected passage (`reflagged` relies on it)."""
    ends = [s.end for s in spans]
    named = (
        next((s for s in spans if s.reason == HELD), None)
        or next((s for s in spans if excluded(s, visible)), None)
        or next((s for s in spans if s.reason in DETECTED), None)
    )
    unlocated = (
        VISIBLE
        if named is None
        else ChunkMark(named.reason, named.passage_sha256, int(excluded(named, visible)))
    )
    out: list[ChunkMark] = []
    for r in ranges:
        if r is None:
            out.append(unlocated)
            continue
        start, end = r
        i = bisect_right(ends, start)
        over = []
        while i < len(spans) and spans[i].start < end:
            over.append(spans[i])
            i += 1
        if not over:
            out.append(VISIBLE)
            continue
        hidden = int(any(excluded(s, visible) for s in over))
        first = next((s for s in over if s.reason == HELD), over[0])
        out.append(ChunkMark(first.reason, first.passage_sha256, hidden))
    return out


def stored(content: str, hidden_json: str, checked: int) -> HiddenMarks | None:
    """The marks a row of `content` stores: its spans and its checked flag when they
    verify; None when they do not, or when it holds no span and was not checked."""
    spans = _load(hidden_json)
    if spans is None or not verified(content, spans):
        return None
    if not spans and not checked:
        return None
    return HiddenMarks(tuple(spans), bool(checked))


def reflagged(
    content: str,
    spans: Sequence[HiddenSpan],
    chunks: Sequence[tuple[str, ChunkMark]],
    visible: Collection[str],
) -> list[ChunkMark]:
    """The marks of a revision's stored chunks, each (text, mark), once a person shows the
    passages of `visible`: a chunk keeps its reason and passage, and is hidden while its
    own passage or any of `spans` its text overlaps where it is found in `content` is
    excluded, one not found overlapping every span (`chunk_marks`). A chunk may hold
    several passages (a recheck re-flags an older cut that packed them together) but
    stores one. A chunk stored without a reason holds no detected passage: it stays
    served."""
    found = chunk_marks(locate(content, [text for text, _ in chunks]), spans, visible)
    out: list[ChunkMark] = []
    for (_, stored), seen in zip(chunks, found, strict=True):
        own = mark_for(stored.reason, stored.passage, visible)
        out.append(ChunkMark(own.reason, own.passage, 1) if own.reason and seen.hidden else own)
    return out


def locate(content: str, texts: Sequence[str]) -> list[tuple[int, int] | None]:
    """Each chunk text's (start, end) in `content`, in chunk order: searched from one
    past the previous chunk's start (windows overlap), then from 0; None when absent."""
    out: list[tuple[int, int] | None] = []
    after = 0
    for t in texts:
        at = content.find(t, after)
        if at < 0:
            at = content.find(t)
        if at < 0:
            out.append(None)
            continue
        out.append((at, at + len(t)))
        after = at + 1
    return out


def carried(prior: Any, content: str) -> HiddenMarks | None:
    """The marks a write of `content` keeps from `prior`, the live head it replaces: its
    stored marks when the text is the same; None otherwise."""
    if prior is None or prior.superseded_at is not None or prior.content != content:
        return None
    return stored(content, prior.hidden_json, prior.hidden_checked)


def without_screen(marks: HiddenMarks | None) -> HiddenMarks | None:
    """`marks` without the write-path screen's spans (`SCREEN_REASONS`), which each write
    finds again: an extraction's alone, as it marked them. None when no span is left and
    none was checked, as `stored` answers."""
    if marks is None:
        return None
    spans = tuple(s for s in marks.spans if s.reason not in SCREEN_REASONS)
    if not spans and not marks.checked:
        return None
    return marks if len(spans) == len(marks.spans) else HiddenMarks(spans, marks.checked)


def rendering_of(fmt: str, metadata: Mapping[str, Any]) -> Literal["blocks", "markdown"] | None:
    """How a document's text was rendered from an extraction that may have checked it:
    `blocks` for an ingested file, `markdown` for a synced one; None for text no
    extraction checks."""
    if fmt in CHECKED_FORMATS:
        return "blocks"
    if fmt == "" and metadata.get("ingested_format") in CHECKED_FORMATS:
        return "markdown"
    return None


def preview(text: str, hidden_json: str, visible: Collection[str] = ()) -> str:
    """A list preview (a prefix of the stored text) cut at the first excluded passage
    that starts inside it."""
    for s in spans_of(hidden_json):
        if s.start >= len(text):
            break
        if excluded(s, visible):
            return text[: s.start].rstrip()
    return text
