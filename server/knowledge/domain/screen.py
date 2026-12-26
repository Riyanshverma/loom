"""The screen every document write runs before its text is chunked or embedded.

One pass over the text as received, in order:

1. Tag characters outside the flag sequences are removed (`invisible_chars`).
2. A link whose signature the detector reads as a credential loses its signature query
   parameters (`strip_link_signature`), so a stored link grants nothing by itself, and a
   link that held only a signature then reads as an ordinary link. One whose signature
   values the detector does not read as a credential (a word, a template, a value under
   the detector's length floor) is kept as written.
3. The credential detector (`sensitivity.high_kind_spans`) reads the result. A value an
   allow pattern matches whole is kept. Each span is keyed by `span_key`, an HMAC under
   the deployment's hold key, never a plain hash: a key is no dictionary oracle for a
   short secret. A held value's placeholder carries `ref`, a hash of the key and the
   document, so no placeholder links two documents' values.
4. Per span, a person's earlier decision (`released`, `purged`, `held`) decides, else
   the policy: `redact` masks it (`MASK_TEMPLATE`), `hold` replaces it with a
   placeholder (`HELD_TEMPLATE`) and keeps the value aside, `refuse` stores nothing.
5. Masking can join neighbouring text into a new shape, so the result is read again, up
   to `MASK_PASSES_MAX` times, and what still reads as a credential is held.
6. HTML and Markdown comments, elements their markup hides, and each held placeholder
   become hidden spans of the stored text (`hidden_text`), which default reads leave
   out. The comment that opens a marker line (`section_split.marker_lines`) is Loom's
   own markup, which the anchor parse reads, and is left as it is.
7. Bidirectional controls are counted and kept.

Every edit is recorded against the text as received (`Edits`), so a hidden span or a
turn map of that text maps onto the stored one. Pure and deterministic: the same text,
policy, allow patterns and decisions give the same bytes, and no step reads anything but
the detector, so screening makes no outbound call.

The outbound screen (`screen_outbound`) is the other direction: what an answer bound for
an audience wider than its asker may carry. The email, phone and card detectors and an
org's admin terms (literal, case-insensitive, word-bounded) each find spans whose action
is `redact` or `block`; overlapping spans join, `block` wins, and a blocked text has no
redacted form at all, so nothing of it leaves. An address a destination links by is read
by the terms and the email detector alone (`ADDRESS_DETECTORS`), and a number an answer
shows, such as a chart's value or a citation's page, by the terms and the card detector
alone (`NUMBER_DETECTORS`).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any, Final, Literal, NamedTuple

from server.core import invisible_chars
from server.knowledge.domain import hidden_text, section_split
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.hidden_text import HiddenSpan
from server.memory.domain import sensitivity

Policy = Literal["redact", "hold", "refuse"]
POLICIES: Final[tuple[Policy, ...]] = ("redact", "hold", "refuse")
MASK_TEMPLATE: Final = "[secret removed: {kind}]"
# A held value's placeholder names its held row by `ref`, so any later text of the
# document (a rewrite, a rechunk, a draft's publish) says which held values it keeps.
HELD_TEMPLATE: Final = "[secret held: {kind} {ref}]"
# not a setting: the hex characters of a placeholder's reference (`ref`), which tell the
# values of one document apart
REF_CHARS: Final = 8
# A held chunk's `embed_last_error`: no vector on purpose, which no rebuild fills.
HELD_UNEMBEDDED: Final = "unembedded by design: secret held"
DETECTOR_ERROR: Final = "detector_error"
MASK_PASSES_MAX: Final = 3  # not a setting: re-reads of masked text before a residue is held
COMMENT_CHARS_MAX: Final = 20_000  # not a setting: the longest comment or element one span takes
# not a setting: the wire bounds of a source's allow patterns, which a stored row is read
# against (a lower bound would make stored patterns unreadable)
ALLOW_PATTERNS_MAX: Final = 50
ALLOW_PATTERN_CHARS_MAX: Final = 200  # not a setting: see ALLOW_PATTERNS_MAX

Decision = Literal["held", "released", "purged"]
# A person's decision on a detected value, by its `span_key`.
Decisions = Mapping[str, Decision]

_URL = re.compile(r"https?://[^\s<>\"')\]]{1,4096}")
_SIGNATURE_PARAM = re.compile(
    r"(?i)^(?:x-[a-z0-9]+-(?:signature|credential|security-token|date|expires|signedheaders"
    r"|algorithm)|sig|signature|se|sp|sv|sr|skoid|sktid|token|access_token)$"
)
_PLACEHOLDER = re.compile(rf"\[secret held: ([a-z_]{{1,40}}) ([0-9a-f]{{{REF_CHARS}}})\]")
_HTML_COMMENT_OPEN = "<!--"
_HTML_COMMENT_CLOSE = "-->"
_MARKDOWN_COMMENT = re.compile(rf"^\[//\]: # \(.{{0,{COMMENT_CHARS_MAX}}}\)[ \t]*$", re.MULTILINE)
# An opening or closing tag: (closing slash, name, attributes, self-closing slash).
_TAG = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]{0,31})((?:\s[^<>]{0,2000}?)?)(/?)>")
_HIDING_ATTRS = re.compile(
    r"""(?ix)
    (?:^|\s)hidden(?=[\s/=]|$)
    | aria-hidden\s*=\s*["']?\s*true
    | style\s*=\s*["'][^"']*?
      (?:display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d]*[1-9])
        |opacity\s*:\s*0(?![.\d]*[1-9]))
    """
)
# Elements with no content and no close tag.
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)


@dataclass(frozen=True)
class SecretSpan:
    kind: str
    start: int  # in the text as received, before any edit
    end: int
    # HMAC-SHA-256 of the received text's span under the hold key, hex; '' for a value
    # screened without a key (a title).
    match_hmac: str
    # The reference its placeholder carries (`ref`); '' for a value screened without a key.
    ref: str = ""


@dataclass(frozen=True)
class Edit:
    start: int  # in the text as received
    end: int
    replacement: str


class _Index(NamedTuple):
    """Where each edit of an `Edits` stands, for a bisect: on the received text (`starts`,
    `ends`), on the edited text (`at`, `end_at`), and how much longer the edited text is
    before each edit (`grown`, one entry past the last edit)."""

    starts: list[int]
    ends: list[int]
    at: list[int]
    end_at: list[int]
    # On the edited text, where a position stops being before the edit for side `end`: a
    # deletion's own position, which side `end` keeps before it, counts one past.
    end_past: list[int]
    grown: list[int]


@dataclass(frozen=True)
class Edits:
    """Sorted, disjoint edits of one received text, each over at least one character. A
    position maps either way in O(log n), by a bisect over `_index`, so mapping every
    span, turn and held value of a text stays O(n log n)."""

    items: tuple[Edit, ...] = ()

    @cached_property
    def _index(self) -> _Index:
        starts, ends, at, end_at, end_past, grown = [], [], [], [], [], [0]
        for e in self.items:
            starts.append(e.start)
            ends.append(e.end)
            at.append(e.start + grown[-1])
            end_at.append(at[-1] + len(e.replacement))
            end_past.append(end_at[-1] + (not e.replacement))
            grown.append(grown[-1] + len(e.replacement) - (e.end - e.start))
        return _Index(starts, ends, at, end_at, end_past, grown)

    def apply(self, text: str) -> str:
        parts: list[str] = []
        pos = 0
        for e in self.items:
            parts += (text[pos : e.start], e.replacement)
            pos = e.end
        parts.append(text[pos:])
        return "".join(parts)

    def position(self, pos: int, *, side: Literal["start", "end"]) -> int:
        """`pos` of the received text in the edited text. Inside an edit: its start for
        side `start`, its replacement's end for side `end`."""
        ix = self._index
        i = bisect_right(ix.ends, pos)  # the edits wholly before `pos`
        if i < len(self.items) and ix.starts[i] < pos:
            return ix.at[i] if side == "start" else ix.end_at[i]
        return pos + ix.grown[i]

    def received(self, pos: int, *, side: Literal["start", "end"]) -> int:
        """`pos` of the edited text in the received text; inside a replacement: the
        edit's start for side `start`, its end for side `end`."""
        ix = self._index
        if side == "start":
            i = bisect_right(ix.end_at, pos)
            if i < len(self.items) and ix.at[i] <= pos:
                return self.items[i].start
        else:
            i = bisect_right(ix.end_past, pos)
            if i < len(self.items) and ix.at[i] < pos:
                return self.items[i].end
        return pos - ix.grown[i]

    def then(self, edited: str, new: Sequence[tuple[int, int, str]]) -> Edits:
        """These edits, then `new` (sorted, disjoint, each over at least one character of
        `edited`, the text these edits make) as one list on the received text. Each run of
        edits that overlap on `edited` becomes one edit over their union: a new edit that
        touches an earlier one's replacement takes it in."""
        if not new:
            return self
        # (start, end) on `edited`, then the old edit, or None and the new replacement.
        items: list[tuple[int, int, Edit | None, str]] = [(a, b, None, rep) for a, b, rep in new]
        shift = 0
        for e in self.items:
            at = e.start + shift
            items.append((at, at + len(e.replacement), e, ""))
            shift += len(e.replacement) - (e.end - e.start)
        # By start; at one start an old deletion first, so it stays apart from what follows.
        items.sort(key=lambda x: (x[0], x[1] > x[0]))
        out: list[Edit] = []
        shift = 0  # how much longer `edited` is than the received text before the group
        i = 0
        while i < len(items):
            group = [items[i]]
            lo, hi = items[i][0], items[i][1]
            i += 1
            while i < len(items) and items[i][0] < hi:
                group.append(items[i])
                hi = max(hi, items[i][1])
                i += 1
            olds = [e for _, _, e, _ in group if e is not None]
            grown = sum(len(e.replacement) - (e.end - e.start) for e in olds)
            if len(olds) == len(group):  # an old edit no new one touches
                out += olds
            else:
                parts: list[str] = []
                pos = lo
                for a, b, old, rep in group:
                    if old is None:
                        parts += (edited[pos:a], rep)
                        pos = b
                parts.append(edited[pos:hi])
                out.append(Edit(lo - shift, hi - shift - grown, "".join(parts)))
            shift += grown
        return Edits(tuple(out))

    def spans(self, spans: Sequence[HiddenSpan], edited: str) -> tuple[HiddenSpan, ...]:
        """`spans` of the received text on `edited`, the text these edits make: each
        span's passage hash computed again (`hidden_text.merged`); a span an edit
        swallowed whole is dropped."""
        out: list[HiddenSpan] = []
        for s in spans:
            start = self.position(s.start, side="start")
            end = self.position(s.end, side="end")
            if not self._swallowed(s.start, s.end) and start < end:
                out.append(replace(s, start=start, end=end))
        return hidden_text.merged(edited, out)

    def turn_map(self, tm: TurnMap) -> TurnMap:
        """`tm`, a map of the received text, with every turn's range and every
        low-confidence range on the edited text."""
        if not self.items:
            return tm
        turns = tuple(
            replace(
                t,
                char_start=self.position(t.char_start, side="start"),
                char_end=self.position(t.char_end, side="end"),
            )
            for t in tm.turns
        )
        low = tuple(
            (self.position(s, side="start"), self.position(e, side="end"), score, ms)
            for s, e, score, ms in tm.low_confidence
        )
        return replace(tm, turns=turns, low_confidence=low)

    def _swallowed(self, start: int, end: int) -> bool:
        i = bisect_right(self._index.starts, start) - 1
        return i >= 0 and self.items[i].start <= start and end <= self.items[i].end


NO_EDITS = Edits()


@dataclass(frozen=True)
class ScreenResult:
    text: str  # the text to store
    edits: Edits  # the received text to `text`
    masked: tuple[SecretSpan, ...]
    held: tuple[SecretSpan, ...]
    # Each held value's placeholder in `text`, aligned with `held`.
    held_places: tuple[tuple[int, int], ...]
    # On `text`: comments, hidden elements and every held placeholder, sorted and apart.
    hidden_spans: tuple[HiddenSpan, ...]
    tag_chars_removed: int
    tag_runs_removed: int
    bidi_controls: int
    refused: tuple[str, ...]  # the kinds found, when the refuse policy met a detection
    links_unsigned: int = 0  # links that lost a signature parameter


def span_key(hold_key: bytes, span: str) -> str:
    """A detected value's key: HMAC-SHA-256 under the deployment's hold key, hex."""
    return hmac.new(hold_key, span.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def mask(kind: str) -> str:
    return MASK_TEMPLATE.format(kind=kind)


def document_key(org: str, namespace: str, source_uri: str) -> str:
    """The document a held value's reference is scoped to (`ref`)."""
    return f"{org}\0{namespace}\0{source_uri}"


def ref(match_hmac: str, document: str) -> str:
    """The reference a held value's placeholder carries: a prefix of a hash of its key and
    its document (`document_key`). The same value has another reference in every other
    document, so a placeholder links no two documents' values, and a guess written into
    one document tells nothing of a value another holds."""
    return hashlib.sha256(f"{document}\0{match_hmac}".encode()).hexdigest()[:REF_CHARS]


def placeholder(span: SecretSpan) -> str:
    """The text a held value leaves in its place."""
    return HELD_TEMPLATE.format(kind=span.kind, ref=span.ref)


def held_unembedded(embed_last_error: object) -> bool:
    """Whether a chunk row has no vector because it holds a held value's placeholder."""
    return str(embed_last_error or "").startswith(HELD_UNEMBEDDED)


def strip_link_signature(url: str) -> str:
    """`url` without the query parameters that sign it (a signature, a signing
    credential, its date and expiry, a shared-access token), by name, the rest in order;
    `url` itself when it has none. A parameter sent with no value is kept: it grants
    nothing. The form a link's address is keyed by; the screen strips a link in a text
    only when the detector reads a credential in one of these values (`_unsigned_links`)."""
    return _stripped(url, credential_only=False)


def _stripped(url: str, *, credential_only: bool) -> str:
    """`strip_link_signature(url)`; with `credential_only`, `url` itself unless the
    detector reads a credential in the value of a signature parameter (it reads `url`
    only when one has a value)."""
    q = url.find("?")
    if q < 0:
        return url
    h = url.find("#", q)
    end = h if h >= 0 else len(url)
    kept: list[str] = []
    signed: list[tuple[int, int]] = []  # each signature parameter's value, in `url`
    at = q + 1
    for p in url[q + 1 : end].split("&"):
        name, _, value = p.partition("=")
        if value and _SIGNATURE_PARAM.match(name):
            signed.append((at + len(name) + 1, at + len(p)))
        else:
            kept.append(p)
        at += len(p) + 1
    if not signed or (
        credential_only
        and not any(
            s < ve and vs < e for s, e, _ in sensitivity.high_kind_spans(url) for vs, ve in signed
        )
    ):
        return url
    rest = "&".join(kept)
    return url[:q] + (f"?{rest}" if rest else "") + url[end:]


@dataclass(frozen=True)
class Detected:
    """A received text through the screen's first three steps: its tag characters removed
    and its signed links unsigned (`text`, by `edits`), and what the detector found there."""

    received: str
    text: str
    edits: Edits
    spans: tuple[tuple[int, int, str], ...]  # on `text`, merged, each with its kind
    tag_chars_removed: int
    tag_runs_removed: int
    links_unsigned: int


def detect(text: str) -> Detected:
    """Steps 1 to 3 of the screen: what a caller reads before it needs the hold key and
    the document's decisions, which only a found value does."""
    tags = list(invisible_chars.TAGS_OUTSIDE_FLAGS.finditer(text))
    edits = NO_EDITS.then(text, [(m.start(), m.end(), "") for m in tags])
    cur = edits.apply(text)
    links = _unsigned_links(cur)
    edits = edits.then(cur, links)
    cur = edits.apply(text)
    return Detected(
        received=text,
        text=cur,
        edits=edits,
        spans=tuple(_merged_kinds(sensitivity.high_kind_spans(cur))),
        tag_chars_removed=sum(m.end() - m.start() for m in tags),
        tag_runs_removed=len(tags),
        links_unsigned=len(links),
    )


def scan(
    text: str,
    *,
    policy: Policy,
    allow: Sequence[Any] = (),
    decisions: Decisions | None = None,
    hidden_reasons: bool = True,
    fmt: str = "",
    hold_key: bytes | None,
    document: str = "",
) -> ScreenResult:
    """The screen of one received text (module docstring): `screened(detect(text))`."""
    return screened(
        detect(text),
        policy=policy,
        allow=allow,
        decisions=decisions,
        hidden_reasons=hidden_reasons,
        fmt=fmt,
        hold_key=hold_key,
        document=document,
    )


def screened(
    d: Detected,
    *,
    policy: Policy,
    allow: Sequence[Any] = (),
    decisions: Decisions | None = None,
    hidden_reasons: bool = True,
    fmt: str = "",
    hold_key: bytes | None,
    document: str = "",
) -> ScreenResult:
    """Steps 4 to 7 of the screen of `d`. `allow`: compiled RE2 patterns whose whole match
    keeps a value. `hidden_reasons` false, before every replica knows the screen's hidden
    reasons: `hold` masks, no hidden span is made and a residue masks its whole line.
    `fmt` `code:<lang>`: comments are content. `hold_key` None keys no value, for a screen
    that holds nothing and reads no decision (`hidden_reasons` false, no `decisions`): a
    mask needs no key. `document` (`document_key`): what a keyed value's reference is
    scoped to. A refusal returns at once with `text` as received."""
    if hold_key is None and (hidden_reasons or decisions):
        raise ValueError("a screen that may hold or decide a value keys it under the hold key")
    text, edits, cur = d.received, d.edits, d.text
    decided = decisions or {}
    masked: list[SecretSpan] = []
    held: list[SecretSpan] = []
    refused: list[str] = []
    marks: list[tuple[int, int, str]] = []
    for s, e, kind in d.spans:
        if any(p.fullmatch(cur[s:e]) for p in allow):
            continue
        span = _span(text, edits, s, e, kind, hold_key, document)
        decision = decided.get(span.match_hmac)
        if decision == "released":
            continue
        if decision is None and policy == "refuse":
            refused.append(kind)
            continue
        hold = (decision == "held" or (decision is None and policy == "hold")) and hidden_reasons
        (held if hold else masked).append(span)
        marks.append((s, e, placeholder(span) if hold else mask(kind)))
    if refused:
        return replace(_unchanged(d), refused=tuple(sorted(set(refused))))
    edits = edits.then(cur, marks)
    cur = edits.apply(text)
    for passes in range(MASK_PASSES_MAX + 1):
        residue = _residue(cur, text, edits, allow, decided, hold_key, document) if marks else []
        if not residue:
            break
        last = passes == MASK_PASSES_MAX
        if last and not hidden_reasons:
            edits = edits.then(cur, _lines_masked(cur, [(s, e, k) for s, e, k, _ in residue]))
            cur = edits.apply(text)
            break
        marks = []
        for s, e, kind, span in residue:
            hold = hidden_reasons and (last or policy == "hold")
            (held if hold else masked).append(span)
            marks.append((s, e, placeholder(span) if hold else mask(kind)))
        edits = edits.then(cur, marks)
        cur = edits.apply(text)
    return ScreenResult(
        text=cur,
        edits=edits,
        masked=tuple(masked),
        held=tuple(held),
        held_places=tuple(_place(cur, edits, s) for s in held),
        hidden_spans=hidden_spans(cur, fmt) if hidden_reasons else (),
        tag_chars_removed=d.tag_chars_removed,
        tag_runs_removed=d.tag_runs_removed,
        bidi_controls=len(invisible_chars.BIDI.findall(cur)),
        refused=(),
        links_unsigned=d.links_unsigned,
    )


def _residue(
    cur: str,
    text: str,
    edits: Edits,
    allow: Sequence[Any],
    decided: Decisions,
    hold_key: bytes | None,
    document: str,
) -> list[tuple[int, int, str, SecretSpan]]:
    """What the detector still finds in `cur` after a masking pass, keyed, without the
    values the first pass kept: one an allow pattern matches whole, or one released."""
    out: list[tuple[int, int, str, SecretSpan]] = []
    for s, e, kind in _merged_kinds(sensitivity.high_kind_spans(cur)):
        if any(p.fullmatch(cur[s:e]) for p in allow):
            continue
        span = _span(text, edits, s, e, kind, hold_key, document)
        if decided.get(span.match_hmac) != "released":
            out.append((s, e, kind, span))
    return out


def _span(
    text: str, edits: Edits, s: int, e: int, kind: str, hold_key: bytes | None, document: str
) -> SecretSpan:
    """A value found at [s, e) of the edited text, on the received `text`, keyed and
    referenced in `document`; unkeyed for a `hold_key` of None (`screened`)."""
    if hold_key == b"":
        raise ValueError("a found value is keyed under the deployment's hold key")
    r0, r1 = edits.received(s, side="start"), edits.received(e, side="end")
    if not hold_key:
        return SecretSpan(kind, r0, r1, "")
    return _keyed(kind, r0, r1, text[r0:r1], hold_key, document)


def _keyed(
    kind: str, start: int, end: int, value: str, hold_key: bytes, document: str
) -> SecretSpan:
    """`value` found at [start, end), keyed under `hold_key` and referenced in `document`."""
    if not document:
        raise ValueError("a held value's reference is scoped to its document")
    key = span_key(hold_key, value)
    return SecretSpan(kind, start, end, key, ref(key, document))


def placeholders(text: str) -> dict[str, list[tuple[int, int]]]:
    """Each held value's placeholders in `text`, by the reference they carry (`ref`)."""
    out: dict[str, list[tuple[int, int]]] = {}
    for m in _PLACEHOLDER.finditer(text):
        out.setdefault(m.group(2), []).append(m.span())
    return out


def held_on_error(
    text: str, *, hidden_reasons: bool, hold_key: bytes, document: str
) -> ScreenResult:
    """The screen of a text the detector failed on: the whole text held as one value of
    kind `detector_error`, its placeholder stored in its place. Fail closed: nothing of
    the text is stored readable. A caller before the hidden reasons may be written
    refuses the text instead (`hidden_reasons` false raises)."""
    if not hidden_reasons:
        raise ValueError("a text the detector failed on is refused before the screen's gate")
    if not text:
        return ScreenResult("", NO_EDITS, (), (), (), (), 0, 0, 0, ())
    if not hold_key:
        raise ValueError("a held text is keyed under the deployment's hold key")
    span = _keyed(DETECTOR_ERROR, 0, len(text), text, hold_key, document)
    stored = placeholder(span)
    hidden = HiddenSpan(
        hidden_text.passage_sha256(stored), hidden_text.HELD, DETECTOR_ERROR, 0, len(stored)
    )
    edits = Edits((Edit(0, len(text), stored),))
    return ScreenResult(stored, edits, (), (span,), ((0, len(stored)),), (hidden,), 0, 0, 0, ())


def _unchanged(d: Detected) -> ScreenResult:
    """The result that stores nothing: the received text as it is."""
    return ScreenResult(
        text=d.received,
        edits=NO_EDITS,
        masked=(),
        held=(),
        held_places=(),
        hidden_spans=(),
        tag_chars_removed=d.tag_chars_removed,
        tag_runs_removed=d.tag_runs_removed,
        bidi_controls=0,
        refused=(),
        links_unsigned=0,
    )


def _unsigned_links(text: str) -> list[tuple[int, int, str]]:
    """An edit per link of `text` that loses its signature parameters: one the detector
    reads a credential in."""
    out: list[tuple[int, int, str]] = []
    for m in _URL.finditer(text):
        url = m.group()
        if (stripped := _stripped(url, credential_only=True)) != url:
            out.append((m.start(), m.end(), stripped))
    return out


def _merged_kinds(
    spans: Sequence[tuple[int, int, str]],
) -> list[tuple[int, int, str]]:
    """Sorted spans with each run of overlapping ones one span, of the first one's kind."""
    out: list[tuple[int, int, str]] = []
    for s, e, kind in sorted(spans):
        if out and s < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e), out[-1][2])
        else:
            out.append((s, e, kind))
    return out


def _lines_masked(text: str, spans: Sequence[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """An edit masking the whole line of each span, lines joined where spans share one."""
    out: list[tuple[int, int, str]] = []
    for s, e, kind in spans:
        start = text.rfind("\n", 0, s) + 1
        end = text.find("\n", e)
        end = len(text) if end < 0 else end
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end), out[-1][2])
        else:
            out.append((start, end, mask(kind)))
    return out


def _place(text: str, edits: Edits, span: SecretSpan) -> tuple[int, int]:
    """Where `span`'s placeholder stands in `text`: inside the stored range its received
    range maps to, which a merged edit may widen."""
    lo = edits.position(span.start, side="start")
    hi = edits.position(span.end, side="end")
    stored = placeholder(span)
    at = text.find(stored, lo, hi)
    if at < 0:  # a later mask took the placeholder in: the first one after its start
        at = text.find(stored, lo)
    return at, at + len(stored)


def hidden_spans(text: str, fmt: str) -> tuple[HiddenSpan, ...]:
    """The hidden spans of stored `text`: its comments except those that open its marker
    lines (none in code), the elements its markup hides, and every held placeholder,
    merged where they overlap."""
    found: list[tuple[int, int, str, str]] = []
    if not fmt.startswith("code:"):
        comments = _outside_markers(text, _comments(text))
        found += [(s, e, "markup_comment", "comment") for s, e in comments]
    found += _hidden_elements(text)
    found += [
        (m.start(), m.end(), hidden_text.HELD, m.group(1)) for m in _PLACEHOLDER.finditer(text)
    ]
    # Unhashed: `merged` hashes each span it returns once, so nested elements cost no more.
    return hidden_text.merged(text, [HiddenSpan("", r, place, s, e) for s, e, r, place in found])


def _comments(text: str) -> list[tuple[int, int]]:
    """HTML comments of at most COMMENT_CHARS_MAX characters, and Markdown reference
    comments (`[//]: # (...)` on a line of its own). Each comment opening is paired with
    the first close after it by a search over the sorted closes, so the work stays
    linear in the text however many openings go unclosed."""
    closes: list[int] = []
    at = text.find(_HTML_COMMENT_CLOSE)
    while at >= 0:
        closes.append(at)
        at = text.find(_HTML_COMMENT_CLOSE, at + 1)
    out: list[tuple[int, int]] = []
    pos = 0
    while closes and (start := text.find(_HTML_COMMENT_OPEN, pos)) >= 0:
        i = bisect_left(closes, start + len(_HTML_COMMENT_OPEN))
        if i == len(closes):
            break
        end = closes[i] + len(_HTML_COMMENT_CLOSE)
        if end - start - 7 > COMMENT_CHARS_MAX:
            pos = start + len(_HTML_COMMENT_OPEN)
            continue
        out.append((start, end))
        pos = end
    out += [m.span() for m in _MARKDOWN_COMMENT.finditer(text)]
    out.sort()
    return out


def _outside_markers(text: str, comments: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """`comments` without the one that opens each marker line (`section_split.marker_lines`),
    which the anchor parse reads. A second comment on the line, or one opened above it and
    closed on it, is still hidden, as HTML reads it."""
    if not comments or "loom:" not in text:  # no marker line: skip the line split
        return comments
    opens = {at + line.index("<!--") for at, line in section_split.marker_lines(text)}
    return [c for c in comments if c[0] not in opens]


def _hidden_elements(text: str) -> list[tuple[int, int, str, str]]:
    """Each element whose opening tag hides it (`hidden`, `aria-hidden="true"`, or a
    style of `display: none`, `visibility: hidden`, a zero font size or opacity), up to
    the close tag that pairs with it, when the element takes at most COMMENT_CHARS_MAX
    characters. A void or self-closed element is its tag alone. One pass over the tags:
    an opening waits on a stack of its name for the close that pairs with it, and one
    with no hiding opening under it is not kept, so the work stays linear in the text
    however many openings go unclosed."""
    out: list[tuple[int, int, str, str]] = []
    waiting: dict[str, list[tuple[int, bool]]] = {}
    for m in _TAG.finditer(text):
        closing, name, attrs, closed = m.group(1), m.group(2).lower(), m.group(3), m.group(4)
        stack = waiting.get(name)
        if closing:
            if stack:
                start, hides = stack.pop()
                if hides and m.end() - start <= COMMENT_CHARS_MAX:
                    out.append((start, m.end(), "invisible_markup", name))
            continue
        hides = bool(attrs) and _HIDING_ATTRS.search(attrs) is not None
        if closed or name in _VOID:
            if hides:
                out.append((m.start(), m.end(), "invisible_markup", name))
        elif hides or stack:
            waiting.setdefault(name, []).append((m.start(), hides))
    return out


# ---- The outbound screen ----

Action = Literal["redact", "block"]
ACTIONS: Final[tuple[Action, ...]] = ("redact", "block")
DetectorKind = Literal["email", "phone", "card"]
DETECTOR_KINDS: Final[tuple[DetectorKind, ...]] = ("email", "phone", "card")
# The detectors that read an address a destination links by (a key, a link, a
# namespace): the phone and card detectors match a long run of digits, which in an
# address is most often an id.
ADDRESS_DETECTORS: Final[tuple[DetectorKind, ...]] = ("email",)
# The detectors that read a number an answer shows (a chart's value, a citation's page or
# offset): the phone detector matches any run of 10 to 13 digits, which a byte count, a row
# count or a timestamp often is.
NUMBER_DETECTORS: Final[tuple[DetectorKind, ...]] = ("card",)
_DETECTOR_SPANS: Final[Mapping[DetectorKind, Callable[[str], Iterable[tuple[int, int]]]]] = {
    "email": sensitivity.email_spans,
    "phone": sensitivity.phone_spans,
    "card": sensitivity.card_spans,
}
SpanKind = Literal["email", "phone", "card", "term", "classifier"]
Verdict = Literal["pass", "redact", "block"]
OUTBOUND_MASK: Final = "[removed: {kind}]"
# not a setting: the wire's bound on a term (`models_content_screen`); the matcher reads no
# farther, so a lower value would leave longer stored terms unmatched
TERM_MAX_CHARS: Final = 256
# The migration that creates the terms table: no term is written, and no canary probe of
# the screen sent, before every live process runs it (`machines.fleet_at`).
SCREEN_TERMS_MIGRATION: Final = 455
# A detector's action is stored as a term row with this id and no term.
DETECTOR_ID_PREFIX: Final = "detector:"
_DETECTOR_IDS: Final[Mapping[str, DetectorKind]] = {
    DETECTOR_ID_PREFIX + k: k for k in DETECTOR_KINDS
}
_WORD = re.compile(r"\w+")
_WORD_CHAR = re.compile(r"\w")


@dataclass(frozen=True, slots=True)
class ScreenTerm:
    term_id: str
    term: str
    action: Action


@dataclass(frozen=True)
class TermList:
    """An org's terms and detector actions (`build_terms`). `detectors` holds every kind,
    `redact` unless a row set another action. `revision` names the list a screen ran
    under: the first 12 hex characters of SHA-256 over its sorted `<id>:<action>` lines,
    a detector's included, so an equal list has an equal revision whatever order its rows
    came in. `index` maps a term's first word, case-folded, to the case-folded text of
    the terms that start with it, sorted, and `folded` maps that text to its term: a
    word of a text that starts terms is read on, one word at a time, only while some of
    them start with what was read, however many terms share the word, whatever their
    lengths."""

    terms: tuple[ScreenTerm, ...]
    detectors: Mapping[DetectorKind, Action]
    revision: str
    index: Mapping[str, tuple[str, ...]]
    folded: Mapping[str, ScreenTerm]


@dataclass(frozen=True, slots=True)
class OutboundVerdict:
    """What the outbound screen found in one text: `block` when any span blocks, `redact`
    when spans were found and none blocks, else `pass`; the (start, end, kind) of each
    span once overlapping ones joined; and the text with each span masked
    (`OUTBOUND_MASK`), '' under `block` and the text itself under `pass`."""

    verdict: Verdict
    spans: tuple[tuple[int, int, SpanKind], ...]
    redacted: str


def term_problem(term: str) -> str:
    """'' for a term the screen takes once stripped, else why it is refused, which never
    quotes the term: empty, over `TERM_MAX_CHARS`, holding a control character (a tab
    included, which the term file's form reserves), or starting or ending with a
    character that is no part of a word, since a term matches whole words only."""
    term = term.strip()
    if not term:
        return "the term is empty"
    if len(term) > TERM_MAX_CHARS:
        return f"the term is longer than {TERM_MAX_CHARS} characters"
    if any(unicodedata.category(c) == "Cc" for c in term):
        return "the term holds a control character"
    if not (_WORD_CHAR.match(term) and _WORD_CHAR.match(term[-1])):
        return "the term must start and end with a letter, a digit or an underscore"
    return ""


def term_id(term: str) -> str:
    """The id of `term`: the first 24 hex characters of SHA-256 over it stripped and
    case-folded, so two spellings that match the same text are one term."""
    return hashlib.sha256(term.strip().casefold().encode()).hexdigest()[:24]


def build_terms(rows: Sequence[Mapping[str, Any]]) -> TermList:
    """The term list of an org's live rows (`term_id`, `term`, `action`): a row whose id
    is `detector:<kind>` sets that detector's action. An action this build does not know
    reads as `block`, so a list a newer build wrote never screens less."""
    detectors: dict[DetectorKind, Action] = dict.fromkeys(DETECTOR_KINDS, "redact")
    terms: list[ScreenTerm] = []
    for row in rows:
        tid, raw = str(row["term_id"]), str(row["action"])
        action: Action = "redact" if raw == "redact" else "block"
        if tid.startswith(DETECTOR_ID_PREFIX):
            if (kind := _DETECTOR_IDS.get(tid)) is not None:
                detectors[kind] = action
        elif term := str(row["term"]):
            terms.append(ScreenTerm(tid, term, action))
    folded = {t.term.casefold(): t for t in terms}
    by_first: dict[str, list[str]] = {}
    for fold, t in folded.items():
        if first := _WORD.match(t.term):
            by_first.setdefault(first.group().casefold(), []).append(fold)
    index = {first: tuple(sorted(folds)) for first, folds in by_first.items()}
    revision = term_revision(((t.term_id, t.action) for t in terms), detectors)
    return TermList(tuple(terms), detectors, revision, index, folded)


def term_revision(
    terms: Iterable[tuple[str, Action]], detectors: Mapping[DetectorKind, Action]
) -> str:
    """The revision of a list of `terms`, each (term id, action), under `detectors`
    (`TermList.revision`), without indexing it."""
    lines = sorted(
        [f"{tid}:{action}" for tid, action in terms]
        + [f"{DETECTOR_ID_PREFIX}{k}:{a}" for k, a in detectors.items()]
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:12]


NO_TERMS: Final = build_terms(())


def screen_outbound(
    text: str,
    terms: TermList,
    *,
    detectors: Collection[DetectorKind] = DETECTOR_KINDS,
    deadline: float | None = None,
) -> OutboundVerdict:
    """What `text` may not carry to an audience wider than its asker: the spans of
    `detectors` (`ADDRESS_DETECTORS` for an address, `NUMBER_DETECTORS` for a number),
    then at each word one span over the longest of `terms` that starts there, which
    blocks when any term matched there blocks. A term matches literally after case
    folding and ends at a word boundary, so `secret` does not match `secretary`. A word
    that starts no term costs one lookup, and one that does at most the words of the
    longest term that starts with it (`TermList.index`). A term whose folding changes its
    length (`ß`) matches only text of the same length. Raises `TimeoutError` once
    `time.monotonic()` passes `deadline` (None: never), checked at each word that starts
    a term, so a screen past its timeout stops instead of running on in its thread."""
    spans: list[tuple[int, int, SpanKind, Action]] = [
        (s, e, kind, terms.detectors[kind])
        for kind in detectors
        for s, e in _DETECTOR_SPANS[kind](text)
    ]
    if index := terms.index:
        for m in _WORD.finditer(text):
            if (folds := index.get(m.group().casefold())) is None:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("the outbound screen passed its deadline")
            if (span := _term_span(text, m.start(), folds, terms.folded)) is not None:
                spans.append(span)
    merged = _merged(spans)
    if not merged:
        return OutboundVerdict("pass", (), text)
    found = tuple((s, e, k) for s, e, k, _ in merged)
    if any(a == "block" for *_, a in merged):
        return OutboundVerdict("block", found, "")
    parts, prev = [], 0
    for s, e, kind, _ in merged:
        parts += [text[prev:s], OUTBOUND_MASK.format(kind=kind)]
        prev = e
    parts.append(text[prev:])
    return OutboundVerdict("redact", found, "".join(parts))


def _term_span(
    text: str, start: int, folds: Sequence[str], folded: Mapping[str, ScreenTerm]
) -> tuple[int, int, SpanKind, Action] | None:
    """The span of the longest term of `folds` (case-folded, sorted) that starts at `start`
    in `text` and ends at a word end, blocking when any term matched there blocks, or
    None. It reads one word more at a time and stops at the first word end where no term
    starts with the text read: the first term not below that text (`folds[lo]`) does not."""
    longest, lo = 0, 0
    action: Action = "redact"
    for word in _WORD.finditer(text, start):
        end = word.end()
        if end - start > TERM_MAX_CHARS:
            break
        read = text[start:end].casefold()
        lo = bisect_left(folds, read, lo)
        if lo == len(folds) or not folds[lo].startswith(read):
            break
        if folds[lo] == read and len((t := folded[read]).term) == end - start:
            longest = end
            action = "block" if t.action == "block" else action
    return (start, longest, "term", action) if longest else None


def classifier_block(text: str) -> OutboundVerdict:
    """The verdict on `text` of a classifier that blocked its answer: one span over the
    whole text, and nothing to send."""
    return OutboundVerdict("block", ((0, len(text), "classifier"),), "")


def _merged(
    spans: list[tuple[int, int, SpanKind, Action]],
) -> list[tuple[int, int, SpanKind, Action]]:
    """`spans` in text order with overlapping ones joined: a joined span blocks when any
    of its parts does, and takes the kind of its first part with that action."""
    out: list[tuple[int, int, SpanKind, Action]] = []
    for s, e, kind, action in sorted(spans, key=lambda x: (x[0], -x[1])):
        if out and s < out[-1][1]:
            ps, pe, pkind, paction = out[-1]
            if action == "block" and paction != "block":
                pkind, paction = kind, action
            out[-1] = (ps, max(pe, e), pkind, paction)
        else:
            out.append((s, e, kind, action))
    return out


__all__ = [
    "ACTIONS",
    "ADDRESS_DETECTORS",
    "ALLOW_PATTERNS_MAX",
    "ALLOW_PATTERN_CHARS_MAX",
    "DETECTOR_ERROR",
    "DETECTOR_ID_PREFIX",
    "DETECTOR_KINDS",
    "HELD_TEMPLATE",
    "HELD_UNEMBEDDED",
    "MASK_TEMPLATE",
    "NO_TERMS",
    "NUMBER_DETECTORS",
    "OUTBOUND_MASK",
    "POLICIES",
    "REF_CHARS",
    "SCREEN_TERMS_MIGRATION",
    "TERM_MAX_CHARS",
    "Action",
    "Decisions",
    "Detected",
    "DetectorKind",
    "Edit",
    "Edits",
    "OutboundVerdict",
    "Policy",
    "ScreenResult",
    "ScreenTerm",
    "SecretSpan",
    "SpanKind",
    "TermList",
    "Verdict",
    "build_terms",
    "classifier_block",
    "detect",
    "document_key",
    "held_on_error",
    "held_unembedded",
    "hidden_spans",
    "mask",
    "placeholder",
    "placeholders",
    "ref",
    "scan",
    "screened",
    "screen_outbound",
    "span_key",
    "strip_link_signature",
    "term_id",
    "term_problem",
    "term_revision",
]
