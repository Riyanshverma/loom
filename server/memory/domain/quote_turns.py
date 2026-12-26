"""The turns a mined decision's quotes were said in, and how a quote's time reads.

A quote is located in its document's text (`decision_extract.quote_range`) and takes the
turn holding its first character from the document's turn map: the speaker, offsets, said
time and permalink come from the map, never from the model. Offsets count from the start
of the turn's own recording file, so every printed offset names its file when the meeting
has several (`quote_offset_text`). Pure: no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final, Literal

from server.knowledge.domain.discussion import TimePrecision, TurnMap, clock_text, offset_text
from server.memory.domain.context_layout import label_part
from server.memory.domain.decision_extract import quote_range
from server.memory.domain.lineage import QUOTES_MAX, THREAD_ORIGINS, CheckFlag, Quote, cut_quote

# A transcript section heading `mm:ss–mm:ss: <first words>`
# (server/knowledge/domain/transcripts.py), at the start of a section path or after a `/`.
_SECTION_HEADING: Final = re.compile(r"(?:^|/)(\d+):(\d{2})–(\d+):(\d{2}):")
# What a quote's link opens: a meeting's recording, its transcript, or a message of a
# written thread (`chat`: a chat, email or issue thread's message).
LinkKind = Literal["recording", "transcript", "chat", ""]


def locate_quotes(
    quotes: Sequence[str], doc_text: str, turn_map: TurnMap | None
) -> tuple[Quote, ...]:
    """The first QUOTES_MAX quotes, outcome first, each cut as an edge stores it, with its
    character range in `doc_text` when it is found there and the turn holding its first
    character when the map has one (a quote spanning turns takes the first). Not found, or
    no map: no turn fields."""
    out = []
    for text in quotes[:QUOTES_MAX]:
        rng = quote_range(text, doc_text)
        hits = turn_map.overlapping(rng[0], rng[0] + 1) if rng and turn_map else ()
        turn = hits[0] if hits else None
        out.append(
            Quote(
                text=cut_quote(text),
                turn_id=turn.turn_id if turn else None,
                speaker=turn.speaker if turn else "",
                offset_start_ms=turn.offset_start_ms if turn else None,
                offset_end_ms=turn.offset_end_ms if turn else None,
                said_at=turn.said_at if turn else None,
                permalink=turn.permalink if turn else "",
                recording_file=turn.recording_file if turn else 0,
                char_start=rng[0] if rng else None,
                char_end=rng[1] if rng else None,
            )
        )
    return tuple(out)


def said_time(quotes: Sequence[Quote], item_time: datetime | None) -> datetime | None:
    """When a discussion decision was said: its outcome quote's turn time, else the item
    time."""
    return quotes[0].said_at if quotes and quotes[0].said_at else item_time


def precision_of(origin: str, quote: Quote) -> TimePrecision:
    """How precisely the quote's time is known: `section` without a turn, `turn` for a
    message of a written thread (chat, email or issue) or a meeting turn with an end
    offset, else `marker` (a Meet export's time markers give a start alone)."""
    if quote.turn_id is None:
        return "section"
    if origin in THREAD_ORIGINS or quote.offset_end_ms is not None:
        return "turn"
    return "marker"


def flag_quote(flag: CheckFlag, quotes: Sequence[Quote]) -> Quote | None:
    """The quote a check flag's time comes from: its own quote for a `quote` flag, else
    (and for an index past the quotes) the outcome quote; None without quotes."""
    if not quotes:
        return None
    i = flag.quote_index
    if flag.field == "quote" and i is not None and 0 <= i < len(quotes):
        return quotes[i]
    return quotes[0]


def section_window(section: str) -> tuple[int, int] | None:
    """`(start_ms, end_ms)` of the transcript section heading `section` names, or None."""
    m = _SECTION_HEADING.search(section)
    if m is None:
        return None
    start_m, start_s, end_m, end_s = map(int, m.groups())
    return (start_m * 60 + start_s) * 1000, (end_m * 60 + end_s) * 1000


def section_window_text(section: str) -> str:
    """`10:00–15:00` for a section heading with a time window, else ''."""
    window = section_window(section)
    return f"{clock_text(window[0])}–{clock_text(window[1])}" if window else ""


def quote_link(
    origin: str, *, permalink: str, recording_link: str, source_link: str
) -> tuple[str, LinkKind]:
    """Where a quote can be opened and what the link opens: the permalink of a written
    thread's message (`chat`, for a chat, email or issue thread); a meeting's recording
    link (`recording`), else the transcript's own link (`transcript`); `("", "")` when none
    is known."""
    if origin in THREAD_ORIGINS and permalink:
        return permalink, "chat"
    if origin == "meeting" and recording_link:
        return recording_link, "recording"
    if origin == "meeting" and source_link:
        return source_link, "transcript"
    return "", ""


def quote_offset_text(ms: int | None, precision: str, *, file: int, files: int) -> str:
    """How far into its recording a quoted turn starts, for people; '' without an offset.
    With the file count known (`files` ≥ 1), "0:05 into recording 2 of 2" for a later file
    of several; with it unknown, a later file still names its number ("0:05 into recording
    2"), so the position is never read on the first file's timeline."""
    if ms is None or precision not in ("turn", "marker"):
        return ""
    if files >= 1:
        return offset_text(ms, precision, file=file, files=files)
    if file >= 2:
        return f"{clock_text(ms)} into recording {file}"
    return offset_text(ms, precision)


def turn_labels(
    *,
    speaker: str,
    said_at: datetime | None,
    offset_ms: int | None,
    origin: str,
    precision: str,
    link: str,
    file: int = 0,
    files: int = 0,
) -> str:
    """` date=YYYY-MM-DD speaker=… at=HH:MMZ offset=m:ss link=…` for an agent's line, in
    the order a meeting's or chat's knowledge line prints them, each value escaped and each
    left out when unknown: `date=` and `at=` (read on that day) only with a said time;
    `offset=` only for a meeting at turn or marker precision, as `offset=N/m:ss` when the
    quote is in recording file N of several (or of an unknown count)."""
    said = said_at.astimezone(UTC) if said_at is not None else None
    parts = [f" date={said:%Y-%m-%d}"] if said is not None else []
    if speaker:
        parts.append(f" speaker={label_part(speaker)}")
    if said is not None:
        parts.append(f" at={said:%H:%M}Z")
    if origin == "meeting" and offset_ms is not None and precision in ("turn", "marker"):
        clock = clock_text(offset_ms)
        parts.append(f" offset={file}/{clock}" if files > 1 or file > 1 else f" offset={clock}")
    if link:
        parts.append(f" link={label_part(link)}")
    return "".join(parts)
