"""Wire models of a meeting's or chat's turns (docs/architecture/discussion-contract.md).

Char ranges count Unicode code points of the text they are in, never UTF-16 units or
bytes."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, PrivateAttr

from server.core.content_tag import CONTENT


class Turn(BaseModel):
    """One turn of a meeting or chat: one speaker's contiguous speech, or one message."""

    turn_id: int = Field(description="The turn's number in this revision of the document, from 1.")
    speaker: Annotated[str, CONTENT] = Field(
        default="",
        description="The speaker's label as the transcript or chat shows it; '' when the store "
        "gives none.",
    )
    author_kind: Literal["", "person", "bot", "agent"] = Field(
        default="",
        description="Who wrote the turn: person, bot (an integration, app or webhook account) or "
        "agent; '' when unknown, as for a meeting.",
    )
    offset_start_ms: int | None = Field(
        default=None,
        description="Milliseconds from the start of the recording file the turn is in "
        "(recording_file); null for chat and when only the 5-minute section is known.",
    )
    offset_end_ms: int | None = Field(
        default=None,
        description="Milliseconds from the start of the same recording file to the turn's end; "
        "null for chat and at marker precision.",
    )
    recording_file: int = Field(
        default=0,
        description="Which recording file the turn is in, from 1, when a meeting was stopped and "
        "started (each file plays from 0:00); 1 for a single recording; 0 for chat and Meet "
        "exports.",
    )
    said_at: datetime | None = Field(
        default=None,
        description="When it was said, UTC: the message time for chat, the recording start plus "
        "the offset for a meeting whose start is known; null otherwise.",
    )
    permalink: str = Field(
        default="", description="The message's link in the store, for chat; '' otherwise."
    )
    char_start: int = Field(
        description="Where the turn starts in code points of the served text: a search hit's "
        "content, knowledge.get's whole served text, else the stored text; clipped to it."
    )
    char_end: int = Field(description="Where the turn ends (exclusive), counted as char_start is.")
    asr_confidence: float | None = Field(
        default=None,
        description="The vendor's confidence for the turn, 0 to 1; null when the format has none.",
    )


class LowConfidenceSpan(BaseModel):
    """Words a transcript's vendor heard with low confidence."""

    char_start: int = Field(
        description="Where the low-confidence words start, counted as a turn's char_start."
    )
    char_end: int = Field(description="Where they end (exclusive).")
    asr_confidence: float = Field(description="The vendor's lowest confidence among them, 0 to 1.")
    offset_ms: int = Field(
        default=-1,
        description="Milliseconds from the recording's start to the first low-confidence word; "
        "-1 when unknown.",
    )


class DiscussionParticipant(BaseModel):
    """A person who took part in a meeting or chat."""

    name: Annotated[str, CONTENT] = Field(description="The participant's display name.")
    email: Annotated[str | None, CONTENT] = Field(
        default=None,
        description="The participant's email; served to namespace admins only, null for anyone "
        "else and when the store gives none.",
    )
    person: str | None = Field(
        default=None,
        description="This participant's person address for you (entity:<kind>/<key>); null when "
        "no record you can read holds its identifiers, too many do, or the lookup failed.",
    )


class TranscribedByOut(BaseModel):
    """The transcriber that wrote a machine transcript, and what the transcript lacks."""

    backend: str = Field(
        description="The transcriber's backend: local, or openai_compatible for a remote endpoint."
    )
    model: str = Field(description="The speech model's name as the transcriber declares it.")
    lost: list[str] = Field(
        default_factory=list,
        description="What this machine transcript lacks: any of speakers, word_times, "
        "word_confidence and visual.",
    )


class _DiscussionFields(BaseModel):
    kind: Literal["meeting", "chat"] = Field(
        description="meeting for a transcript; chat for a Slack thread or channel-day, an "
        "issue with its comments, or an email thread."
    )
    title: str = Field(default="", description="The document's title.")
    topic: Annotated[str, CONTENT] = Field(
        default="", description="The meeting's topic as the store names it; '' when unknown."
    )
    item_time: datetime | None = Field(
        default=None,
        description="When the meeting started or the thread's last message was sent, UTC; the "
        "store's last-modified time for a Meet export.",
    )
    recording_link: str | None = Field(
        default=None,
        description="A link to the recording with no passcode in it, which opens at its start; "
        "null when none is kept.",
    )
    recording_files: int = Field(
        default=0,
        description="How many recording files the meeting's transcript was read from: more than "
        "1 when the recording was stopped and started, and each file plays from 0:00; 0 for "
        "chat and Meet exports.",
    )
    time_precision: Literal["turn", "marker", "section"] = Field(
        description="turn: per-turn times; marker: the nearest time marker (a Meet export); "
        "section: only the 5-minute section is known."
    )
    confidence_available: bool = Field(
        default=False, description="Whether the transcript format carried confidence scores."
    )
    low_confidence_spans: list[LowConfidenceSpan] = Field(
        default_factory=list,
        description="Words below the deployment's confidence threshold, counted as turn char "
        "ranges are; empty when the format has no confidence.",
    )
    transcribed_by: TranscribedByOut | None = Field(
        default=None,
        description="The transcriber that wrote a machine transcript (backend, model, and what "
        "it lacks); null for a store's or an uploaded transcript.",
    )


class DiscussionHit(_DiscussionFields):
    """Who said the text a read cites from a meeting or chat, and when."""

    offset_text: str = Field(
        default="",
        description="Where the first cited turn starts, as a person reads it ('12:34 into the "
        "recording', or '0:05 into recording 2 of 2' for a meeting recorded in several "
        "files); '' without an offset.",
    )
    turns: list[Turn] = Field(
        default_factory=list,
        description="The first and last cited turns; every cited turn, up to 20, with "
        "include_turns or narrow_spans.",
    )
    turn_count: int = Field(default=0, description="How many turns the cited text covers.")
    speakers: Annotated[list[str], CONTENT] = Field(
        default_factory=list,
        description="Who speaks in the cited text: each distinct speaker label of the cited "
        "turns in the order they first speak, at most 20; empty when the turns name none.",
    )
    turns_truncated: bool = Field(
        default=False,
        description="With include_turns or narrow_spans, true when over 20 turns are cited "
        "and `turns` lists 20; without them false, `turns` holding the first and last cited "
        "turns.",
    )


class DiscussionDocument(_DiscussionFields):
    """A meeting's or chat's fields on a document read."""

    participants: list[DiscussionParticipant] = Field(
        default_factory=list,
        description="The meeting's participants; emails to namespace admins only.",
    )
    turns: list[Turn] = Field(
        default_factory=list,
        description="This page of the document's turns, 200 at most, with include_turns; empty "
        "without it.",
    )
    next_turns_cursor: str | None = Field(
        default=None,
        description="Send as turns_cursor to read the next 200 turns; null on the last page.",
    )
    # Where each turn a program wrote, as the turn map stores the author
    # (`TurnMap.author_of`), sits in the text the read serves, on the page or not; a turn
    # the read leaves out whole is not listed. Not served: the answer's `machine_authored`
    # reads them.
    _machine_spans: tuple[tuple[int, int], ...] = PrivateAttr(default=())
    # Whether the read looked up its participants' person addresses, which prices it as its
    # own budget shape; never served.
    _persons_read: bool = PrivateAttr(default=False)


__all__ = [
    "DiscussionDocument",
    "DiscussionHit",
    "DiscussionParticipant",
    "LowConfidenceSpan",
    "TranscribedByOut",
    "Turn",
]
