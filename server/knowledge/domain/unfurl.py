"""Unfurled links: the pages that links in a source's items point to, quoted after the
item's text (docs/features/knowledge.md#unfurling-links-to-allowlisted-hosts).

A namespace admin names the hosts a source unfurls from (`knowledge_source_controls.
unfurl_json`, `StoredUnfurl`). When the source writes an item, each http(s) link in its
text is skipped when it looks like a capability URL, when its host is not listed, or past
the per-item limit; the rest are fetched (`server.knowledge.app.unfurl`) and each fetched
text is appended after the item text as a Markdown block quote headed by its URL and the
time it was read. The item text itself is never changed, so its hidden passages, turn map
and description keep their offsets. The sections' ranges over the stored text are kept in
`documents.unfurl_json` (`Sections`): the chunks inside a section are external text, and
the links read from it are leads. Pure: no I/O.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from itertools import accumulate
from typing import Any, Final, Literal
from urllib.parse import parse_qsl, urlsplit

from server.core.errors import BadConfigError
from server.core.hashing import sha256_text
from server.settings.catalog import ascii_host

# The migration that adds both columns: no option is stored, and no section written,
# until every live replica runs it (schemas/migrations/432_unfurl.sql).
UNFURL_MIGRATION: Final = 432
UNFURL_HOSTS_MAX: Final = 20  # not a setting: the per-source host list's bound
KEY_PATTERNS_MAX: Final = 16  # not a setting: the per-source pattern list's bound
KEY_PATTERN_CHARS: Final = 200  # not a setting: one pattern's bound
LINKS_SCANNED_MAX: Final = 1_000  # not a setting: distinct links read per item; the rest are left
BODY_BYTES_PER_CHAR: Final = 4  # bytes read per kept character (UTF-8's widest)

Side = Literal["start", "end"]
CapabilityReason = Literal["", "fragment", "query_key", "userinfo", "key_pattern"]
Outcome = Literal["fetched", "capability_url", "not_allowlisted", "over_limit", "failed"]
OUTCOMES: Final[tuple[Outcome, ...]] = (
    "fetched",
    "capability_url",
    "not_allowlisted",
    "over_limit",
    "failed",
)
HEADER: Final = "> Unfurled from {url} at {at}"
_SECTION_SEP: Final = "\n\n"  # before each section: after the item's text or the last section
_STORED_V: Final = 1
_TIME_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"
_URL = re.compile(r"https?://[^\s<>\"'`)\]]{1,4096}", re.IGNORECASE)
_TRAILING = ".,;:!?"
# A fragment that names a place on the page; any other may carry a key.
_ANCHOR = re.compile(r"[A-Za-z0-9._-]{1,64}")
# A substring, on purpose: apikey, accesstoken, sessionid and authorization carry a key under
# a name no whole-word rule matches. The cost is a page not quoted (author, keyword), counted
# capability_url.
_KEY_NAME = re.compile(
    r"sig|signature|token|key|secret|password|auth|credential|session", re.IGNORECASE
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BLANK_RUN = re.compile(r"\n{3,}")


class Carry(Enum):
    """A write's quoted sections left out: the head's, as the write's text leaves them
    (`carried`). A writer that names them, None included, states the text's sections."""

    HEAD = "head"


CARRY: Final = Carry.HEAD


@dataclass(frozen=True, slots=True)
class StoredUnfurl:
    """A source's unfurl option as stored: its hosts, its limits (None takes the
    deployment's setting) and the RE2 patterns of its capability URLs."""

    hosts: tuple[str, ...]
    per_item: int | None = None
    timeout_s: int | None = None
    max_chars: int | None = None
    key_patterns: tuple[str, ...] = ()

    def json(self) -> str:
        return json.dumps(
            {
                "v": _STORED_V,
                "hosts": list(self.hosts),
                "per_item": self.per_item,
                "timeout_s": self.timeout_s,
                "max_chars": self.max_chars,
                "key_patterns": list(self.key_patterns),
            },
            sort_keys=True,
        )


@dataclass(frozen=True, slots=True)
class UnfurlConfig:
    """What one item write applies: the source's hosts, and each limit as the lower of the
    source's and the deployment's."""

    hosts: frozenset[str]
    per_item: int
    timeout_s: int
    max_chars: int
    key_patterns: tuple[str, ...] = ()

    def linked_from(self, text: str, skip: Sequence[tuple[int, int]] = ()) -> bool:
        """Whether `text` links to one of the hosts outside its `skip` ranges (the passages
        no reader sees, `links_in`): only then may a write of it fetch."""
        return any(host_of(url) in self.hosts for url in links_in(text, skip))


@dataclass(frozen=True, slots=True)
class Section:
    url: str
    fetched_at: datetime  # UTC, whole seconds
    start: int  # code points into the stored text
    end: int


@dataclass(frozen=True, slots=True)
class UnfurlMark:
    """The section one chunk is cut from."""

    url: str
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class Sections:
    """The quoted sections of one stored text. `item_sha256`: the hash of the item's own
    text the sections were appended to (`append`), which the writer's unchanged check
    compares (a worker's put, a sync turn's reconversion); `content_sha256`: `sha256_text`
    of the stored text the ranges are over; `skipped`: the links not quoted, by outcome."""

    item_sha256: str
    content_sha256: str
    sections: tuple[Section, ...]
    skipped: Mapping[str, int] = field(default_factory=dict)

    def ranges(self) -> tuple[tuple[int, int], ...]:
        return tuple((s.start, s.end) for s in self.sections)

    def json(self, *, row_sha256: str) -> str:
        """The stored value, bound to the row whose `content_sha256` column is
        `row_sha256`."""
        return json.dumps(
            {
                "v": _STORED_V,
                "item_sha256": self.item_sha256,
                "content_sha256": self.content_sha256,
                "row_sha256": row_sha256,
                "sections": [
                    {
                        "url": s.url,
                        "fetched_at": time_text(s.fetched_at),
                        "start": s.start,
                        "end": s.end,
                    }
                    for s in self.sections
                ],
                "skipped": dict(sorted(self.skipped.items())),
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str, content: str) -> Sections | None:
        """The sections `raw` stores over `content`; None when it does not parse, is of
        another version, was written over other text, or holds a range out of the text or
        overlapping another: a value an older build carried over new text is ignored."""
        value = _parsed(raw)
        if value is None or value.get("content_sha256") != sha256_text(content):
            return None
        try:
            sections = tuple(
                Section(
                    url=str(s["url"]),
                    fetched_at=datetime.strptime(str(s["fetched_at"]), _TIME_FORMAT).replace(
                        tzinfo=UTC
                    ),
                    start=_int(s["start"]),
                    end=_int(s["end"]),
                )
                for s in value["sections"]
            )
            item = str(value["item_sha256"])
        except (KeyError, TypeError, ValueError):
            return None
        last = 0
        for s in sections:
            if not last <= s.start < s.end <= len(content):
                return None
            last = s.end
        skipped = value.get("skipped")
        counts = (
            {str(k): v for k, v in skipped.items() if type(v) is int and v > 0}
            if isinstance(skipped, dict)
            else {}
        )
        return cls(item, str(value["content_sha256"]), sections, counts)

    @staticmethod
    def item_for(raw: str, row_sha256: str) -> str | None:
        """The `item_sha256` of `raw` when it is bound to the row whose `content_sha256`
        column is `row_sha256`, else None: a value carried over other text, or a title
        edited since, is not the row's. Reads no text."""
        value = _parsed(raw)
        if value is None or not row_sha256 or value.get("row_sha256") != row_sha256:
            return None
        item = value.get("item_sha256")
        return item if isinstance(item, str) and item else None

    def item_text(self, content: str) -> str:
        """The item's own text in `content`, the stored text: what comes before the first
        section and the blank line that opens it, when one does (an edit can keep a section
        whose header it removed with none before it); all of it when no page was quoted."""
        if not self.sections:
            return content
        start = self.sections[0].start
        sep = start - len(_SECTION_SEP)
        return content[: sep if sep >= 0 and content.startswith(_SECTION_SEP, sep) else start]

    def remapped(self, position: Callable[[int, Side], int], content: str) -> Sections:
        """The sections over `content`, an edit of the text they were cut over, each edge
        moved by `position(offset, side)`; a section the edit swallowed is dropped."""
        moved = (
            Section(s.url, s.fetched_at, position(s.start, "start"), position(s.end, "end"))
            for s in self.sections
        )
        kept = tuple(s for s in moved if s.start < s.end)
        return Sections(self.item_sha256, sha256_text(content), kept, self.skipped)

    def edited(self, old: str, new: str) -> Sections | None:
        """These sections, cut over `old`, over `new`, an edit of it that comes with no edit
        map (a speaker erasure's rewrite, a person's edit of the served text). The edit is
        taken as one change, the text between the longest prefix and suffix the two share
        (`_changed`), so edits in several places are one change from the first to the last.
        A section before the change is kept as it was, and one after it moves by the change
        in length. One the change reaches into keeps its start when that is before the
        change, else starts where its header, which names its page, stands in the changed
        text, and is dropped when its header is gone, as when a writer sends new text
        without the pages. It ends where its text ends after the change, else at the blank
        line before the next kept section or at the end of the change, and the section
        before a dropped one, when it runs through the change, takes in what is left of that
        one. With no such section, what is left of a dropped one after the change stays a
        section of its page: the text the two share at their ends cannot tell a page's rest
        from text a writer's new text happens to end with, and the doubt keeps it external.
        None when none is kept. The sections record no `item_sha256`: the text they follow
        is no longer the one they were quoted for."""
        start, old_end, new_end = _changed(old, new)
        shift = new_end - old_end
        kept: list[Section] = []
        for s in self.sections:
            if s.end <= start:
                kept.append(s)
                continue
            if s.start >= old_end:
                kept.append(replace(s, start=s.start + shift, end=s.end + shift))
                continue
            at = s.start
            if at >= start:  # the change reaches its header: found again, or gone
                header = _header(s.url, s.fetched_at)
                lo = max(start, kept[-1].start + 1) if kept else start
                at = new.find(header, lo, new_end + len(header) - 1)
            end = s.end + shift if s.end > old_end else new_end
            if at < 0:
                if kept and kept[-1].end >= new_end:
                    kept[-1] = replace(kept[-1], end=max(kept[-1].end, end))
                elif end > new_end:
                    kept.append(replace(s, start=new_end, end=end))
                continue
            if kept and kept[-1].end > at:  # the section before ran to the end of the change
                sep = at - len(_SECTION_SEP)
                opens = sep > kept[-1].start and new.startswith(_SECTION_SEP, sep)
                kept[-1] = replace(kept[-1], end=sep if opens else at)
            kept.append(replace(s, start=at, end=end))
        if not kept:
            return None
        return Sections("", sha256_text(new), tuple(kept), self.skipped)

    def stated(self, content: str) -> frozenset[str]:
        """The links of the item's own text in `content`: what comes before the first
        section."""
        return frozenset(links_in(content[: self.sections[0].start if self.sections else 0]))

    def named(self, content: str) -> Sections | None:
        """These sections over `content` less each one whose page the text there no longer
        names: its header line no longer opens it and the item's own text no longer links
        it. A block an edit left under its header stays the page's whatever became of the
        link; what is left of one whose header and link are both gone, as a tail the
        writer's new text merely shares with a page, is the writer's. None when none is
        left."""
        stated = self.stated(content)
        kept = tuple(
            s
            for s in self.sections
            if s.url in stated or content.startswith(_header(s.url, s.fetched_at), s.start)
        )
        if not kept:
            return None
        return replace(self, sections=kept) if len(kept) < len(self.sections) else self

    def cut_unlinked(self, content: str, was: frozenset[str]) -> tuple[str, Sections | None]:
        """`content`, the text these sections are over, with the block of each section
        whose link `was` (the links the item's own text stated before a rewrite) holds and
        the item's own text no longer states cut, with the blank line that opens it, so
        neither the page nor its URL is left; and the sections left over what is left,
        None when none is. A section whose link the text before did not state either, a
        block an edit left under its header (`named`), is no removed link's and stays."""
        gone = was - self.stated(content)
        if not any(s.url in gone for s in self.sections):
            return content, self
        parts: list[str] = []
        kept: list[Section] = []
        pos = cut = last = 0  # pos: the text kept up to; last: the previous section's end
        for s in self.sections:
            if s.url not in gone:
                kept.append(replace(s, start=s.start - cut, end=s.end - cut))
            else:
                sep = s.start - len(_SECTION_SEP)
                start = sep if sep >= last and content.startswith(_SECTION_SEP, sep) else s.start
                parts.append(content[pos:start])
                cut += s.end - start
                pos = s.end
            last = s.end
        parts.append(content[pos:])
        text = "".join(parts)
        if not kept:
            return text, None
        return text, Sections(self.item_sha256, sha256_text(text), tuple(kept), self.skipped)


def _changed(old: str, new: str) -> tuple[int, int, int]:
    """`new` against `old` as one change: where it starts, and where it ends in `old` and
    in `new`, between the longest prefix and the longest suffix, past the prefix, the two
    share."""
    start = _shared(old, new, min(len(old), len(new)), tail=False)
    tail = _shared(old, new, min(len(old), len(new)) - start, tail=True)
    return start, len(old) - tail, len(new) - tail


def _shared(a: str, b: str, most: int, *, tail: bool) -> int:
    """The length of the longest prefix, or with `tail` suffix, `a` and `b` share, at most
    `most`: a bisection whose compares are slices, run in C, each over the characters not
    yet known to match."""
    lo, hi = 0, most
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if tail:
            same = a[len(a) - mid : len(a) - lo] == b[len(b) - mid : len(b) - lo]
        else:
            same = a[lo:mid] == b[lo:mid]
        lo, hi = (mid, hi) if same else (lo, mid - 1)
    return lo


def _parsed(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(value, dict) or value.get("v") != _STORED_V:
        return None
    return value


def _int(value: object) -> int:
    if type(value) is not int:
        raise TypeError("not an integer")
    return value


def _limit(value: object) -> int | None:
    if value is None:
        return None
    return _int(value)


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise TypeError("not a list of strings")
    return tuple(value)


def stored_of(raw: str) -> StoredUnfurl | None:
    """The option `raw` stores; None for '' and for any value this build does not read,
    which unfurls nothing. Never raises."""
    value = _parsed(raw)
    if value is None:
        return None
    try:
        return StoredUnfurl(
            hosts=_strings(value["hosts"]),
            per_item=_limit(value.get("per_item")),
            timeout_s=_limit(value.get("timeout_s")),
            max_chars=_limit(value.get("max_chars")),
            key_patterns=_strings(value.get("key_patterns", [])),
        )
    except (KeyError, TypeError):
        return None


def limit_in_force(stored: int | None, setting: int) -> int:
    """A source's limit as it applies: its own, at most the setting; the setting when it
    names none."""
    return setting if stored is None else max(0, min(stored, setting))


def effective(
    stored: StoredUnfurl | None, *, per_item_max: int, timeout_max: int, max_chars_max: int
) -> UnfurlConfig | None:
    """What a write applies of `stored`: None when there is no option, no host or a
    per-item limit of 0. A setting lowered later binds every source at once."""
    if stored is None or not stored.hosts:
        return None
    per_item = limit_in_force(stored.per_item, per_item_max)
    if per_item <= 0:
        return None
    return UnfurlConfig(
        hosts=frozenset(stored.hosts),
        per_item=per_item,
        timeout_s=max(1, limit_in_force(stored.timeout_s, timeout_max)),
        max_chars=max(1, limit_in_force(stored.max_chars, max_chars_max)),
        key_patterns=stored.key_patterns,
    )


def host_of(url: str) -> str:
    """The URL's host as a host list names it (`ascii_host`); '' when it does not parse."""
    try:
        return ascii_host(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def links_in(text: str, skip: Sequence[tuple[int, int]] = ()) -> list[str]:
    """The distinct http(s) links of `text` in order, trailing punctuation dropped, at most
    `LINKS_SCANNED_MAX`. A link that starts inside a `skip` range (a passage no reader
    sees; ranges may nest or overlap) is left out, so it is never acted on."""
    ranges = sorted(skip)
    starts = [a for a, _ in ranges]
    reach = list(accumulate((b for _, b in ranges), max))  # the furthest end so far
    out: list[str] = []
    seen: set[str] = set()
    for m in _URL.finditer(text):
        i = bisect_right(starts, m.start()) - 1
        if i >= 0 and m.start() < reach[i]:
            continue
        url = m.group().rstrip(_TRAILING)
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= LINKS_SCANNED_MAX:
            break
    return out


def capability_reason(url: str, key_patterns: Sequence[Any]) -> CapabilityReason:
    """Why `url` may carry a key and is never requested; '' when it does not: user
    information, a fragment that is not a plain anchor, a query parameter whose name holds
    a key word (`_KEY_NAME`), or a match of one of the source's compiled `key_patterns`. A
    URL that does not parse has no host and is never requested either."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if "@" in parts.netloc:
        return "userinfo"
    if parts.fragment and not _ANCHOR.fullmatch(parts.fragment):
        return "fragment"
    if any(_KEY_NAME.search(name) for name, _ in parse_qsl(parts.query, keep_blank_values=True)):
        return "query_key"
    if any(p.search(url) for p in key_patterns):
        return "key_pattern"
    return ""


def clean_text(text: str, max_chars: int) -> str:
    """A fetched page's text as it is quoted: newlines as `\\n`, no control character, at
    most one blank line in a row, trimmed and cut to `max_chars` code points."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _BLANK_RUN.sub("\n\n", _CONTROL.sub("", text)).strip()
    return text[:max_chars]


def time_text(at: datetime) -> str:
    """A page's read time as every stored form of it writes it (the header, the stored
    sections, a chunk's metadata): UTC to the second, with `Z`."""
    return at.strftime(_TIME_FORMAT)


def _header(url: str, at: datetime) -> str:
    """The line a section opens with: its page's URL and when it was read."""
    return HEADER.format(url=url, at=time_text(at))


def quote_block(url: str, at: datetime, text: str) -> str:
    """`text` as a Markdown block quote under its header line (`_header`)."""
    lines = [_header(url, at), ">"]
    lines += [f"> {line}" if line else ">" for line in text.split("\n")]
    return "\n".join(lines)


def append(
    item_text: str,
    fetched: Sequence[tuple[str, datetime, str]],
    *,
    item_sha256: str,
    skipped: Mapping[str, int],
) -> tuple[str, Sections]:
    """`item_text` with each fetched (url, time, text) quoted after it, in item order, and
    the sections' ranges. The item text is kept as it is."""
    parts = [item_text]
    size = len(item_text)
    sections: list[Section] = []
    for url, at, text in fetched:
        block = quote_block(url, at, text)
        start = size + len(_SECTION_SEP)
        parts += (_SECTION_SEP, block)
        size = start + len(block)
        sections.append(Section(url, at, start, size))
    content = "".join(parts)
    return content, Sections(item_sha256, sha256_text(content), tuple(sections), dict(skipped))


def ranges_of(row: Any) -> list[tuple[int, int]]:
    """A document row's section ranges over its text; none when it stores none or a value
    of other text."""
    raw = getattr(row, "unfurl_json", "")
    if not raw:
        return []
    sections = Sections.from_json(raw, row.content)
    return list(sections.ranges()) if sections is not None else []


def carried(head: Any, content: str) -> Sections | None:
    """The sections of `head` over `content`, a write's text: all of them when it sends
    the head's own text again (a reindex, a rechunk, a resend), else as an edit with no
    edit map leaves them (`Sections.edited`), each kept only while the text still names
    its page, by its header line or a link in the item's own text (`Sections.named`);
    None for none. A writer whose edit has a map moves the head's sections through it
    instead (`Sections.remapped`), and a source's write states its own (`CARRY`)."""
    if head is None or not getattr(head, "unfurl_json", ""):
        return None
    sections = Sections.from_json(head.unfurl_json, head.content)
    if sections is None or head.content == content:
        return sections
    moved = sections.edited(head.content, content)
    return moved.named(content) if moved is not None else None


def rewritten(sections: Sections, old: str, new: str) -> tuple[str, Sections | None]:
    """`new`, a rewrite of `old` that removed or relabelled passages of the item's own
    text (a speaker erasure, a retention cut, an attribution opt-out), with `sections`,
    those of `old`, moved onto it (`Sections.edited`) and the page of each whose link the
    item's own text in `old` stated and the passages left no longer state cut
    (`Sections.cut_unlinked`): neither the page nor the URL a removed passage wrote
    outlives that passage, and a page `old` did not link is not the rewrite's to cut.
    Answers the text and the sections left, None for none."""
    if new == old:
        return new, sections
    moved = sections.edited(old, new)
    if moved is None:
        return new, None
    return moved.cut_unlinked(new, sections.stated(old))


def marks_for(
    sections: Sections | None, spans: Sequence[tuple[int, int]]
) -> list[UnfurlMark | None] | None:
    """Each chunk span's section (the first it overlaps), or None outside every section;
    None when there is no section. The chunker cuts at every section edge, so a chunk is
    wholly inside one or outside all."""
    if sections is None or not sections.sections:
        return None
    out: list[UnfurlMark | None] = []
    for a, b in spans:
        hit = next((s for s in sections.sections if a < s.end and s.start < b), None)
        out.append(UnfurlMark(hit.url, hit.fetched_at) if hit is not None else None)
    return out


def _served_at(cuts: Sequence[tuple[int, int]]) -> Callable[[int], int]:
    """The map of an offset into the stored text to the text a read serves with `cuts`
    (ranges of the stored text, in order and apart) left out: moved left by what the cuts
    before it removed, so an offset inside a cut lands where the cut was made. Each offset
    bisects the cuts, so a page of offsets reads them once."""
    starts = [a for a, _ in cuts]
    removed = list(accumulate((b - a for a, b in cuts), initial=0))  # before each cut, and all

    def at(pos: int) -> int:
        i = bisect_right(starts, pos) - 1  # the last cut that starts at or before `pos`
        if i < 0:
            return pos
        start, end = cuts[i]
        return start - removed[i] if pos < end else pos - removed[i + 1]

    return at


def served_ranges(
    ranges: Sequence[tuple[int, int]], cuts: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    """`ranges` over the text a read serves, with `cuts` (ranges of the stored text, in
    order and apart) left out: each edge moves left by what the cuts before it removed,
    so a range a cut overlaps shrinks by the overlap."""
    at = _served_at(cuts)
    return [(at(a), at(b)) for a, b in ranges]


def served_json(row: Any, text: str, cuts: Sequence[tuple[int, int]]) -> str:
    """The `unfurl_json` of a document row rebased onto `text`, what a read serves of its
    stored text with `cuts` left out (`served_ranges`): the value a copy of the row that
    holds `text` stores, so its sections are read over that text; '' when the row stores
    none over its own."""
    sections = Sections.from_json(getattr(row, "unfurl_json", ""), row.content)
    if sections is None:
        return ""
    at = _served_at(cuts)
    moved = sections.remapped(lambda pos, _side: at(pos), text)
    return moved.json(row_sha256=row.content_sha256)


def complement(ranges: Sequence[tuple[int, int]], length: int) -> list[tuple[int, int]]:
    """The gaps of `[0, length)` between the sorted `ranges`."""
    out: list[tuple[int, int]] = []
    pos = 0
    for a, b in sorted(ranges):
        if a > pos:
            out.append((pos, a))
        pos = max(pos, b)
    if pos < length:
        out.append((pos, length))
    return out


def not_unfurlable(name: str) -> BadConfigError:
    """The refusal of an unfurl option on a source that takes none (`sources.takes_unfurl`):
    the reason retention and rules answer, the text unfurl's."""
    return BadConfigError(
        "Unfurl applies to a source Loom syncs into the namespace, or one assigned to a "
        f"worker subject whatever its access; source {name!r} is neither.",
        reason="not_governable",
    )
