"""The turn a mined decision's quote was said in, and how the quote's time reads
(`server.memory.domain.quote_turns`)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.knowledge.domain.discussion import Turn, TurnMap
from server.memory.domain import lineage
from server.memory.domain.quote_turns import (
    flag_quote,
    locate_quotes,
    precision_of,
    quote_link,
    quote_offset_text,
    said_time,
    section_window,
    section_window_text,
    turn_labels,
)

T0 = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
T2 = datetime(2026, 11, 3, 14, 20, tzinfo=UTC)

# Four paragraphs, one turn each; the text is the document's as stored.
PARAS = [
    "Ana: Morning, everyone.",
    "Ben: Budget first.",
    "Ana Ruiz: We ship the beta on Friday after the review.",
    "Ben: Agreed, and the docs go out with it.",
]
TEXT = "\n\n".join(PARAS)


def _turns(file_of: dict[int, int] | None = None) -> tuple[Turn, ...]:
    out, at = [], 0
    for n, para in enumerate(PARAS, start=1):
        file = (file_of or {}).get(n, 1)
        start = T2 if file == 2 else T0
        offset = 5_000 if file == 2 else n * 60_000
        out.append(
            Turn(
                turn_id=n,
                speaker=para.split(":", 1)[0],
                speaker_ref=-1,
                offset_start_ms=offset,
                offset_end_ms=offset + 30_000,
                said_at=start.replace(second=5) if file == 2 else start.replace(minute=n),
                char_start=at,
                char_end=at + len(para),
                permalink="",
                asr_confidence=None,
                recording_file=file,
            )
        )
        at += len(para) + 2
    return tuple(out)


def _map(turns: tuple[Turn, ...], files: int = 1) -> TurnMap:
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=T0,
        time_precision="turn",
        recording_start=T0,
        recording_link="https://zoom.us/rec/share/x",
        topic="Weekly",
        participants=(),
        turns=turns,
        low_confidence=(),
        confidence_available=False,
        recording_files=files,
    )


def test_a_quote_takes_its_turns_speaker_offsets_and_time():
    (q,) = locate_quotes(["We ship the beta on Friday"], TEXT, _map(_turns()))
    assert (q.turn_id, q.speaker) == (3, "Ana Ruiz")
    assert (q.offset_start_ms, q.offset_end_ms) == (180_000, 210_000)
    assert q.said_at == T0.replace(minute=3)
    assert q.recording_file == 1
    assert TEXT[q.char_start : q.char_end] == "We ship the beta on Friday"


def test_a_quote_spanning_turns_takes_the_first():
    (q,) = locate_quotes(["after the review. Ben: Agreed"], TEXT, _map(_turns()))
    assert q.turn_id == 3


def test_a_quote_not_in_the_text_has_no_turn_and_no_range():
    (q,) = locate_quotes(["We ship on Monday"], TEXT, _map(_turns()))
    assert (q.turn_id, q.char_start, q.char_end, q.speaker) == (None, None, None, "")


def test_a_quote_with_no_map_keeps_its_range_and_no_turn():
    (q,) = locate_quotes(["Budget first"], TEXT, None)
    assert q.turn_id is None
    assert TEXT[q.char_start : q.char_end] == "Budget first"


def test_at_most_six_quotes_outcome_first():
    quotes = [f"quote {n}" for n in range(7)]
    out = locate_quotes(quotes, TEXT, None)
    assert len(out) == lineage.QUOTES_MAX == 6
    assert out[0].text == "quote 0"


def test_a_long_quote_is_cut_as_an_edge_stores_it():
    long = ("word   " * 50 + "\n\n") * 3  # space runs and newlines, over 700 characters
    assert len(long) > 700
    (q,) = locate_quotes([long], TEXT, None)
    assert q.text == lineage.cut_quote(long)
    assert len(q.text) <= lineage.QUOTE_CHARS
    # The cut falls on a space here: none is kept, so the stored quote cuts to itself.
    assert not q.text.endswith(" ")
    assert lineage.cut_quote(q.text) == q.text


def test_a_quote_in_a_later_recording_file_counts_from_that_files_start():
    turn_map = _map(_turns({3: 2, 4: 2}), files=2)
    (first,) = locate_quotes(["Budget first"], TEXT, turn_map)
    (later,) = locate_quotes(["We ship the beta on Friday"], TEXT, turn_map)
    assert first.recording_file == 1
    assert (later.recording_file, later.offset_start_ms) == (2, 5_000)
    assert later.said_at == datetime(2026, 11, 3, 14, 20, 5, tzinfo=UTC)


def test_a_chat_quote_and_an_unmapped_one_name_no_file():
    chat = TurnMap(
        kind="chat",
        item_type="slack_thread",
        item_time=T0,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(),
        turns=tuple(
            Turn(
                turn_id=t.turn_id,
                speaker=t.speaker,
                speaker_ref=-1,
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=t.said_at,
                char_start=t.char_start,
                char_end=t.char_end,
                permalink=f"https://acme.slack.com/p{t.turn_id}",
                asr_confidence=None,
            )
            for t in _turns()
        ),
        low_confidence=(),
        confidence_available=False,
    )
    (q,) = locate_quotes(["Budget first"], TEXT, chat)
    assert (q.recording_file, q.permalink) == (0, "https://acme.slack.com/p2")
    assert locate_quotes(["Budget first"], TEXT, None)[0].recording_file == 0


def test_said_time_is_the_outcome_turns_else_the_item_time():
    (q,) = locate_quotes(["Budget first"], TEXT, _map(_turns()))
    assert said_time([q], T2) == T0.replace(minute=2)
    (none,) = locate_quotes(["Budget first"], TEXT, None)
    assert said_time([none], T2) == T2
    assert said_time([], T2) == T2


def test_a_section_heading_gives_a_window():
    assert section_window("Weekly/10:00–15:00: Let us") == (600_000, 900_000)
    assert section_window_text("Weekly/10:00–15:00: Let us") == "10:00–15:00"
    assert section_window_text("Weekly/Intro") == ""
    assert section_window("Intro") is None


def _q(**over: object) -> lineage.Quote:
    base: dict[str, object] = {
        "text": "x",
        "turn_id": 1,
        "speaker": "Ben",
        "offset_start_ms": 1_000,
        "offset_end_ms": 2_000,
        "said_at": None,
        "permalink": "",
    }
    return lineage.Quote(**{**base, **over})  # type: ignore[arg-type]


def test_precision_reads_from_the_turn():
    assert precision_of("meeting", _q(turn_id=None)) == "section"
    assert precision_of("chat", _q(offset_start_ms=None, offset_end_ms=None)) == "turn"
    assert precision_of("meeting", _q()) == "turn"
    assert precision_of("meeting", _q(offset_end_ms=None)) == "marker"


@pytest.mark.parametrize("origin", ["email", "issue"])
def test_a_message_of_an_email_or_issue_thread_reads_and_links_as_a_chat_message(origin):
    """Fails when a quote of an email or issue thread loses its message's link, or reads
    as a time marker, as a quote of an unknown origin does."""
    assert precision_of(origin, _q(offset_start_ms=None, offset_end_ms=None)) == "turn"
    msg = "https://mail.example.com/t/1"
    assert quote_link(origin, permalink=msg, recording_link="", source_link="") == (msg, "chat")
    assert quote_link(origin, permalink="", recording_link="", source_link="x") == ("", "")


def test_quote_link_by_origin():
    links = {
        "permalink": "https://slack/p",
        "recording_link": "https://zoom/r",
        "source_link": "https://drive/f",
    }
    assert quote_link("chat", **links) == ("https://slack/p", "chat")
    assert quote_link("chat", **{**links, "permalink": ""}) == ("", "")
    assert quote_link("meeting", **links) == ("https://zoom/r", "recording")
    # A recording whose link is not kept links its transcript, and says so.
    assert quote_link("meeting", **{**links, "recording_link": ""}) == (
        "https://drive/f",
        "transcript",
    )
    assert quote_link("meeting", permalink="", recording_link="", source_link="") == ("", "")
    assert quote_link("document", **links) == ("", "")


@pytest.mark.parametrize(
    ("ms", "precision", "file", "files", "text"),
    [
        (5_000, "turn", 2, 2, "0:05 into recording 2 of 2"),
        (754_000, "turn", 1, 1, "12:34 into the recording"),
        (5_000, "turn", 2, 0, "0:05 into recording 2"),
        (754_000, "marker", 0, 0, "12:34 into the meeting"),
        (None, "turn", 1, 1, ""),
        (754_000, "section", 1, 1, ""),
    ],
)
def test_quote_offset_text_names_the_file(ms, precision, file, files, text):
    assert quote_offset_text(ms, precision, file=file, files=files) == text


def _labels(**over: object) -> str:
    base: dict[str, object] = {
        "speaker": "Ben",
        "said_at": datetime(2026, 11, 3, 14, 12, tzinfo=UTC),
        "offset_ms": 754_000,
        "origin": "meeting",
        "precision": "turn",
        "link": "https://zoom.us/rec/share/x",
    }
    return turn_labels(**{**base, **over})  # type: ignore[arg-type]


def test_turn_labels_escape_and_print_each_part_with_its_value():
    assert _labels() == (
        " date=2026-11-03 speaker=Ben at=14:12Z offset=12:34 link=https://zoom.us/rec/share/x"
    )
    assert " speaker=Ana%20Ruiz%3Dx" in _labels(speaker="Ana Ruiz=x")
    assert "offset=" not in _labels(origin="chat")
    assert "link=" not in _labels(link="")
    assert "at=" not in _labels(said_at=None) and "date=" not in _labels(said_at=None)
    assert (
        _labels(speaker="")
        == " date=2026-11-03 at=14:12Z offset=12:34 link=https://zoom.us/rec/share/x"
    )


@pytest.mark.parametrize(
    ("ms", "file", "files", "offset"),
    [
        (5_000, 2, 2, " offset=2/0:05"),
        (754_000, 1, 2, " offset=1/12:34"),
        (5_000, 2, 0, " offset=2/0:05"),
        (754_000, 1, 1, " offset=12:34"),
        (754_000, 0, 0, " offset=12:34"),
    ],
)
def test_turn_labels_name_the_recording_file_of_several(ms, file, files, offset):
    assert offset in _labels(offset_ms=ms, file=file, files=files)


def _quote_n(n: int) -> lineage.Quote:
    return lineage.Quote(
        text=f"quote {n}",
        turn_id=n,
        speaker="Ben",
        offset_start_ms=n * 1_000,
        offset_end_ms=None,
        said_at=None,
        permalink="",
    )


def _flag_on(field: str, quote_index: int | None) -> lineage.CheckFlag:
    return lineage.CheckFlag(
        category="number",
        text="18",
        field=field,
        quote_index=quote_index,
        char_start=0,
        char_end=2,
        offset_ms=None,
        said_at=None,
        suggestion="",
    )


@pytest.mark.parametrize(
    ("field", "index", "taken"),
    [
        ("quote", 3, 3),
        ("quote", 0, 0),
        ("quote", 4, 0),  # past the quotes
        ("quote", None, 0),
        ("outcome", 3, 0),  # another field names the outcome quote's time
        ("reasoning", None, 0),
    ],
)
def test_a_flag_takes_its_own_quote_else_the_outcome_quote(field, index, taken):
    quotes = [_quote_n(n) for n in range(4)]
    assert flag_quote(_flag_on(field, index), quotes) is quotes[taken]


def test_a_flag_without_quotes_has_none():
    assert flag_quote(_flag_on("quote", 0), []) is None
