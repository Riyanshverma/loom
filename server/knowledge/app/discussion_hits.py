"""The `discussion` object a read serves for a meeting or chat document: the fields of its
turn map and, with include_turns, a page of its turns; and for each chunk, passage or
quote a read cites from one, the turns the cited text covers, with the labels agent text
prints for them (docs/architecture/discussion-contract.md).

A document's map is read by the key of the row the read answers, so a page always
describes the text served beside it; a cited text's map by the revision the text was
read as. Participant emails go to the namespace's admins only; each participant that holds
person keys is served the person address the reader's reach gives it.

A recording source's link is served only while its source's `recording_links` switch is
on (`links_allowed`): a read checks the switch, so turning it off takes the links out of
every answer at once, before the source's next pass blanks the stored ones.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from itertools import batched
from typing import TYPE_CHECKING, Any, Literal

from server.auth import authz, reach
from server.auth.authz import Role
from server.core import cursor_envelope
from server.core.background import gather_or_cancel
from server.core.ch import own_write_reads
from server.core.error_summary import error_summary
from server.knowledge.api.models_citations import CitationAnswer
from server.knowledge.api.models_discussion import (
    DiscussionDocument,
    DiscussionHit,
    DiscussionParticipant,
    LowConfidenceSpan,
    TranscribedByOut,
    Turn,
)
from server.knowledge.api.models_knowledge import _CitedChunk, _SearchHit
from server.knowledge.app import hit_documents
from server.knowledge.domain import discussion, hidden_text, media, source_fields
from server.knowledge.domain.discussion import CitedSpan
from server.knowledge.domain.source_controls import ControlsUnreadable, decode_controls
from server.knowledge.domain.sources import json_object
from server.knowledge.store import discussion_turns, source_controls
from server.knowledge.store import sources as sources_store
from server.memory.app import person_identity
from server.memory.domain.context_layout import escape_data, label_part
from server.memory.domain.person_identity import IDENTITIES_MAX, PersonIdentity
from server.memory.domain.served_label import TURN_SPEAKERS_SHOWN
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.store.documents import DocumentRow, PageDocument

INCLUDE_TURNS_PAST_TIME = (
    "include_turns reads the document as it is now; send it without known_as_of or revision"
)
INCLUDE_TURNS_WITH_LINES = (
    "include_turns serves char ranges in the whole document's text; send it without lines"
)
INCLUDE_TURNS_WITH_CHARS = (
    "include_turns serves char ranges in the whole document's text; send it without chars"
)
TURNS_CURSOR_ALONE = "turns_cursor needs include_turns: true"
# The budget shapes of a meeting or chat document's read (OP_SHAPE_BUDGETS_P99_MS): its
# turn map's header read after the row's, a page of turns, and either with the person
# lookup of its keyed participants after the map's read.
DISCUSSION_SHAPE = "discussion"
TURNS_SHAPE = "turns"
PERSONS_SHAPE = "persons"
_LAST_TURN = 1_000_000  # not a setting: past any map's turn count; a cursor past the end reads none
_RECORDING = "recording"

log = logging.getLogger(__name__)


def _served_range(start: int, end: int, base: int, limit: int | None) -> tuple[int, int]:
    """A char range of the document's text in a served text that starts at `base` of it,
    clipped to the served text's `limit` chars when it has one."""
    start, end = max(0, start - base), max(0, end - base)
    return (start, end) if limit is None else (min(start, limit), min(end, limit))


def wire_turn(t: discussion.Turn, *, base: int = 0, limit: int | None = None) -> Turn:
    """A turn as the wire serves it, its char range in a served text that starts at
    `base` of the document's text and holds `limit` chars (None: the whole text)."""
    char_start, char_end = _served_range(t.char_start, t.char_end, base, limit)
    return Turn(
        turn_id=t.turn_id,
        speaker=t.speaker,
        author_kind=t.author_kind,
        offset_start_ms=t.offset_start_ms,
        offset_end_ms=t.offset_end_ms,
        recording_file=t.recording_file,
        said_at=t.said_at,
        permalink=t.permalink,
        char_start=char_start,
        char_end=char_end,
        asr_confidence=t.asr_confidence,
    )


def _digest(row: DocumentRow) -> str:
    """What a turns cursor is bound to: the revision of the document it pages."""
    key = {"namespace": row.namespace, "source_uri": row.source_uri, "revision": row.revision}
    return cursor_envelope.filters_digest(key)


def _cursor(row: DocumentRow, index: int) -> str:
    return cursor_envelope.pack({"t": index}, _digest(row))


def turns_start(row: DocumentRow, cursor: str | None) -> int:
    """The index of the first turn `cursor` reads in `row`'s revision, 0 without one.
    CursorFiltersChangedError for a cursor of another revision: a document written since
    may have no map to page, so a caller checks it before any read of the document's."""
    if not cursor:
        return 0
    checks = {"t": cursor_envelope.whole_to(_LAST_TURN)}
    fields = cursor_envelope.unpack(
        cursor, checks, _digest(row), discussion.TURNS_CURSOR_CHARS, position="t"
    )
    return int(fields["t"])


def _source_time(date: str | None) -> datetime | None:
    """A served source date (`source_fields.served`) as a time: the item time of a
    discussion document."""
    return datetime.fromisoformat(date) if date else None


def row_source(row: DocumentRow) -> tuple[str | None, datetime | None]:
    """The link and source date `row`'s metadata serves (`source_fields.served`)."""
    meta = json_object(row.metadata)
    link, date = source_fields.served(
        meta.get(source_fields.LINK_KEY), meta.get(source_fields.DATE_KEY)
    )
    return link, _source_time(date)


def _served_turns(turns: Sequence[discussion.Turn], cuts: Sequence[tuple[int, int]]) -> list[Turn]:
    """`turns` as the wire serves them in the text a read serves of the document, which
    leaves `cuts` of the stored text out (`hidden_text.ranges_in_served`): each range
    moved left past the cuts before it and shrunk by one inside it, so `content[start:end]`
    is the turn's served text. A turn the cuts leave out whole is not served, as its text
    is not."""
    placed = hidden_text.ranges_in_served(cuts, [(t.char_start, t.char_end) for t in turns])
    return [
        wire_turn(replace(t, char_start=at[0], char_end=at[1]))
        for t, at in zip(turns, placed, strict=True)
        if at is not None
    ]


def _spans_in(
    tm: discussion.TurnMap,
    lo: int,
    hi: int,
    *,
    base: int = 0,
    limit: int | None = None,
    cuts: Sequence[tuple[int, int]] = (),
) -> list[LowConfidenceSpan]:
    """The low-confidence spans that share a char with `[lo, hi)` of the document's
    stored text, their ranges served as `wire_turn` serves a turn's in a text that
    leaves `cuts` of the stored text out, as `_served_turns` serves them; a span the cuts
    leave out whole is not served."""
    over = [s for s in tm.low_confidence if s[0] < hi and s[1] > lo]
    placed = hidden_text.ranges_in_served(cuts, [(a, b) for a, b, _, _ in over])
    spans = []
    for (_, _, score, offset), at in zip(over, placed, strict=True):
        if at is None:
            continue
        start, end = _served_range(*at, base, limit)
        spans.append(
            LowConfidenceSpan(
                char_start=start, char_end=end, asr_confidence=score, offset_ms=offset
            )
        )
    return spans


def kind_of(row: DocumentRow) -> discussion.Kind | Literal[""]:
    """`meeting` or `chat` for a discussion document, else ''."""
    return discussion.discussion_kind(json_object(row.metadata))


async def turn_map_of(org: str, row: DocumentRow, *, with_turns: bool) -> discussion.TurnMap | None:
    """The turn map of `row`'s revision, its turns only `with_turns`; None for none. As the
    row was read: a replica that has the row but not yet its map would read a revision
    just written as `section`. A failed read raises."""
    key = (row.namespace, row.source_uri, row.revision)
    with own_write_reads():
        found = await discussion_turns.turn_maps_many(org, [key], with_turns=with_turns)
    return found.get(key)


async def document_discussion(
    org: str,
    row: DocumentRow,
    tm: discussion.TurnMap | None,
    *,
    include_turns: bool,
    start: int = 0,
    persons: bool,
    holders: person_identity.HoldersMemo | None = None,
    cuts: Sequence[tuple[int, int]] = (),
) -> DiscussionDocument | None:
    """The meeting or chat fields of `row`'s revision from `tm`, its turn map as
    `turn_map_of` read it (with its turns for `include_turns`); with `include_turns`, the
    page of its turns from index `start` (`turns_start`) and where each turn a program
    wrote sits (`_machine_spans`), on the page or not, every range in the text the read
    serves, which leaves `cuts` of the stored text out (`_served_turns`). None for a
    document that is no meeting or chat; `section` with no turns for one whose revision
    has no map (`tm` None). With `persons`, the participants that hold person keys are
    served their person addresses (`_persons`, which does not raise), and an answer that
    looked any up is marked `_persons_read`, for its caller to price it as PERSONS_SHAPE
    in the request's context; a read whose `fields` leave the discussion out passes False
    and looks up none. `holders` is the memo of the call of several documents the read is
    an item of, None for a read of one."""
    kind = kind_of(row)
    if not kind:
        return None
    by = transcribed_by_out(media.transcribed_by_of(row.format, json_object(row.metadata)))
    if tm is None:
        return DiscussionDocument(
            kind=kind,
            title=row.title,
            time_precision="section",
            item_time=row_source(row)[1],
            transcribed_by=by,
        )
    page = tm.turns[start : start + discussion.TURNS_PAGE] if include_turns else ()
    after = start + len(page)
    admin = (
        bool(tm.emails())
        and not reach.narrowed()
        and bool(await authz.row_reach(org, row.namespace, Role.ADMIN))
    )
    keyed = [i for i, p in enumerate(tm.participants) if p.person_keys] if persons else []
    if keyed:
        link, found = await gather_or_cancel(
            _row_link(org, row, tm), _persons(org, tm, keyed, holders)
        )
        assert isinstance(link, str) and isinstance(found, list)
    else:  # no person to look up: the link alone, in this task
        link, found = await _row_link(org, row, tm), [None] * len(tm.participants)
    answer = DiscussionDocument(
        kind=kind,
        title=row.title,
        topic=tm.topic,
        item_time=tm.item_time,
        recording_link=link or None,
        recording_files=tm.recording_files,
        time_precision=tm.time_precision,
        confidence_available=tm.confidence_available,
        low_confidence_spans=_spans_in(tm, page[0].char_start, page[-1].char_end, cuts=cuts)
        if page
        else [],
        participants=[
            DiscussionParticipant(
                name=p.name, email=(p.email or None) if admin else None, person=person
            )
            for p, person in zip(tm.participants, found, strict=True)
        ],
        turns=_served_turns(page, cuts),
        next_turns_cursor=_cursor(row, after) if include_turns and after < len(tm.turns) else None,
        transcribed_by=by,
    )
    if include_turns:  # in the served text's offsets, as the answer's `range` counts
        machine = [(t.char_start, t.char_end) for t in tm.turns if tm.author_of(t)[1] is True]
        placed = hidden_text.ranges_in_served(cuts, machine)
        answer._machine_spans = tuple(r for r in placed if r is not None)
    answer._persons_read = bool(keyed)
    return answer


async def _persons(
    org: str,
    tm: discussion.TurnMap,
    keyed: Sequence[int],
    holders: person_identity.HoldersMemo | None,
) -> list[str | None]:
    """The person address for the reader (`person_identity.addresses`, through the call's
    `holders` memo when it has one) of each participant of `tm` at an index of `keyed`,
    those holding person keys, in chunks of IDENTITIES_MAX; None for any other. A failed
    lookup serves every person null and notes `person_unread`: the field is optional, and
    the discussion it rides on is served without it."""
    out: list[str | None] = [None] * len(tm.participants)
    try:
        for chunk in batched(keyed, IDENTITIES_MAX):
            found = await person_identity.addresses(
                org,
                [PersonIdentity(tm.participants[i].person_keys) for i in chunk],
                holders=holders,
            )
            for i, address in zip(chunk, found, strict=True):
                out[i] = address
    except Exception as e:  # noqa: BLE001 — a person lookup must not fail a discussion read
        degradations.partial("knowledge.get", "person_unread", error_summary(e))
        return [None] * len(tm.participants)
    return out


def transcribed_by_out(by: media.TranscribedBy | None) -> TranscribedByOut | None:
    """The wire form of a machine transcript's transcriber: its backend, model and what the
    transcript lacks."""
    if by is None:
        return None
    return TranscribedByOut(backend=by.backend, model=by.model, lost=list(by.lost))


async def _row_link(org: str, row: DocumentRow, tm: discussion.TurnMap) -> str:
    """The recording link `tm` stores, when `row`'s source lets its links be served
    (`links_allowed`); '' otherwise."""
    if not tm.recording_link:
        return ""
    source = discussion.link_source_of(row.namespace, json_object(row.metadata))
    if source is not None and source not in await links_allowed(org, [source]):
        return ""
    return tm.recording_link


async def _allowed_in(org: str, namespace: str, names: set[str]) -> set[tuple[str, str]]:
    """The pairs of `namespace` among `names` whose live source is a recording source
    with its `recording_links` switch on. The controls row is decoded with the live
    source's id, so a row a removed source left under a name added again answers off."""
    live, rows = await asyncio.gather(
        sources_store.list_sources(org, namespace),
        source_controls.read_controls(org, namespace, sorted(names)),
    )
    allowed = set()
    for src in live:
        row = rows.get(src.name)
        if src.name not in names or src.kind != _RECORDING or row is None:
            continue
        try:
            stored = decode_controls(row, kind=_RECORDING, source_id=src.source_id)
        except ControlsUnreadable:
            log.warning("unreadable controls row of source %r: its links stay off", src.name)
            continue
        if stored.controls.recording_links:
            allowed.add((namespace, src.name))
    return allowed


async def links_allowed(org: str, pairs: Iterable[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    """The pairs among `pairs` (`discussion.link_source_of`) whose recording links may be
    served: a live recording source of that name whose `recording_links` switch is on.
    Anything else is off: no live source of the name, one of another kind, no controls
    row, a row of another source id, an unreadable row, or a read that failed, which
    notes `knowledge: recording_links_unread`. Two reads for each namespace, side by
    side: its live sources and their controls."""
    wanted: dict[str, set[str]] = {}
    for namespace, name in pairs:
        if name:
            wanted.setdefault(namespace, set()).add(name)
    allowed: set[tuple[str, str]] = set()
    for namespace, names in sorted(wanted.items()):
        try:
            allowed |= await _allowed_in(org, namespace, names)
        except Exception as e:  # noqa: BLE001 — a failed read serves no link, never fails the read
            degradations.partial("knowledge", "recording_links_unread", e)
    return frozenset(allowed)


def _search_span(h: _SearchHit, *, narrow: bool) -> CitedSpan:
    """A search hit's text, placed by the chunk's recorded start: the part of the chunk a
    snippet serves (`hit_evidence.place_snippets`), else the whole chunk; a narrowed
    hit's sentence window within it too, with `narrow`. Its ranges are served in that
    text."""
    namespace, uri = hit_documents.stored_at(h)
    start = h._char_start
    lo, hi = h._snippet or (0, len(h.content))
    narrowed = None
    if narrow and start >= 0:
        a, b = max(lo, h.span_start), min(hi, h.span_end)
        narrowed = (start + a, start + b) if a < b else None
    return CitedSpan(
        namespace=namespace,
        source_uri=uri,
        revision=h.revision,
        doc_start=start + lo if start >= 0 else -1,
        doc_end=start + hi if start >= 0 else -1,
        narrow=narrowed,
        base=max(0, start) + lo,
        limit=hi - lo,
        kind=h._discussion_kind,
        title=h.title,
        source_link=h.source_link,
        item_time=_source_time(h.source_modified_at),
        link_source=h._link_source,
        transcribed_by=h._transcribed_by,
    )


def _span_of(h: Any, *, narrow: bool) -> CitedSpan | None:
    """Where the text `h` cites stands in its document: a search hit's chunk, a
    synthesized answer's cited chunk, a found quote. None for a hit that cites nothing
    placeable in a stored document."""
    if isinstance(h, _SearchHit):
        return _search_span(h, narrow=narrow)
    if isinstance(h, _CitedChunk | CitationAnswer):
        return h._cited
    return None


def _with_row(s: CitedSpan, row: PageDocument | None) -> CitedSpan:
    """`s` with what its live document row says: whether it is a meeting or chat ('' with
    no row: no `discussion`), and the title, link and date a hit read without document
    fields lacks."""
    if row is None:
        return replace(s, kind="")
    link, date = source_fields.served(row["source_link"], row["source_modified_at"])
    meta = json_object(row["metadata"])
    return replace(
        s,
        kind=discussion.discussion_kind(meta),
        link_source=discussion.link_source_of(s.namespace, meta),
        transcribed_by=media.transcribed_by_of(row["format"], meta),
        title=s.title or row["title"],
        source_link=s.source_link or link,
        item_time=s.item_time or _source_time(date),
    )


def _cited_ends(cited: Sequence[discussion.Turn]) -> tuple[discussion.Turn, ...]:
    """The first and last of `cited`, once each."""
    return tuple(cited[:1]) + tuple(cited[1:][-1:])


def _cited(turn_map: discussion.TurnMap, span: CitedSpan) -> tuple[discussion.Turn, ...]:
    """The turns the text `span` cites covers: its narrowed window's, else its own; none
    for a text with no place in the document."""
    lo, hi = span.narrow or (span.doc_start, span.doc_end)
    return turn_map.overlapping(lo, hi) if span.doc_start >= 0 else ()


def _with_authors(hit: _SearchHit, turn_map: discussion.TurnMap, span: CitedSpan, cap: int) -> None:
    """`hit`'s `locator` naming one author per passage the hit cites (`authors_of`), the
    first `cap`, and how many there are, and whether a program wrote one of those passages
    (`machine_authored`); unchanged for a hit that cites no turn."""
    if cited := _cited(turn_map, span):
        authors, total = discussion.authors_of(cited, cap)
        listed = [a.model_dump() for a in authors]
        hit.locator = {**(hit.locator or {}), "authors": listed, "authors_total": total}
        hit.machine_authored = any(turn_map.author_of(t)[1] is True for t in cited)


def hit_discussion(
    turn_map: discussion.TurnMap | None, span: CitedSpan, *, all_turns: bool, link_on: bool
) -> DiscussionHit:
    """The `discussion` of the text `span` cites: the turns it covers (all of them, up to
    `MAX_HIT_TURNS`, with `all_turns`, else the first and last), every speaker among them
    and where the first starts. With no map (a revision no map was written for) or no
    place in the text, the document's fields alone, at `section` precision without a
    map. The map's recording link only with `link_on` (`links_allowed`)."""
    kind = span.kind
    assert kind, "attach_discussion passes only spans of a meeting or chat"
    by = transcribed_by_out(span.transcribed_by)
    if turn_map is None:
        return DiscussionHit(
            kind=kind,
            title=span.title,
            item_time=span.item_time,
            time_precision="section",
            transcribed_by=by,
        )
    lo, hi = span.narrow or (span.doc_start, span.doc_end)
    cited = _cited(turn_map, span)
    listed = cited[: discussion.MAX_HIT_TURNS] if all_turns else _cited_ends(cited)
    first = cited[0] if cited else None
    offset = ""
    if first is not None and first.offset_start_ms is not None:
        offset = discussion.offset_text(
            first.offset_start_ms,
            turn_map.time_precision,
            file=first.recording_file,
            files=turn_map.recording_files,
        )
    return DiscussionHit(
        kind=kind,
        title=span.title,
        topic=turn_map.topic,
        item_time=turn_map.item_time or span.item_time,
        recording_link=(turn_map.recording_link if link_on else "") or None,
        recording_files=turn_map.recording_files,
        offset_text=offset,
        time_precision=turn_map.time_precision,
        confidence_available=turn_map.confidence_available,
        low_confidence_spans=_spans_in(turn_map, lo, hi, base=span.base, limit=span.limit)
        if cited
        else [],
        turns=[wire_turn(t, base=span.base, limit=span.limit) for t in listed],
        turn_count=len(cited),
        speakers=list(discussion.speakers_of(t.speaker for t in cited)[: discussion.MAX_HIT_TURNS]),
        turns_truncated=all_turns and len(cited) > discussion.MAX_HIT_TURNS,
        transcribed_by=by,
    )


async def _with_rows(
    org: str, spans: list[CitedSpan], rows: Mapping[tuple[str, str], PageDocument] | None
) -> list[CitedSpan]:
    """`spans` with each one whose document's metadata is not read yet (`kind` None)
    completed from its live row (`_with_row`): from `rows` when the caller read them, else
    one keyed read of the stored addresses, no text. A copy whose source passed the
    withhold bound is not read, so it gets none."""
    unread = sorted({(s.namespace, s.source_uri) for s in spans if s.kind is None})
    if not unread:
        return spans
    found = rows
    if found is None:
        found = {
            (r["namespace"], r["source_uri"]): r for r in await hit_documents.page_rows(org, unread)
        }
    return [
        _with_row(s, found.get((s.namespace, s.source_uri))) if s.kind is None else s for s in spans
    ]


async def attach_discussion(
    org: str,
    hits: Sequence[Any],
    *,
    include_turns: bool,
    narrow: bool = False,
    rows: Mapping[tuple[str, str], PageDocument] | None = None,
) -> None:
    """Set `discussion` on each of `hits` that cites a meeting or chat: search hits,
    synthesized answers' cited chunks and found quotes. One read of the documents a hit
    carries no metadata of (none when the caller passes the `rows` it read, by stored
    address), then one keyed read of the turn maps of every cited revision, and when a
    recording source's map holds a link, the reads of `links_allowed`. A search hit with
    no link takes its document's (a Meet export's Drive file) and, a meeting's, its
    recording's; a search hit's `locator` also names the author of each passage it cites,
    up to `knowledge_hit_authors_max`, and the hit says whether a program wrote one
    (`machine_authored`). With `narrow`, a narrowed search hit names the
    turns of its sentence window. A failed read raises: an answer without its speakers
    would misstate who said the text."""
    placed = [(h, s) for h in hits if (s := _span_of(h, narrow=narrow)) is not None]
    if not placed:
        return
    spans = await _with_rows(org, [s for _, s in placed], rows)
    cited = [(h, s) for (h, _), s in zip(placed, spans, strict=True) if s.kind]
    keys = [(s.namespace, s.source_uri, s.revision) for _, s in cited if s.revision]
    # Not under own_write_reads(), unlike a document read: hits are read with the
    # consistency of the search that found them, and a replica behind a revision just
    # written serves its hit at `section` precision, never another revision's turns.
    maps = await discussion_turns.turn_maps_many(org, keys)
    mapped = [
        (h, s, maps.get((s.namespace, s.source_uri, s.revision)) if s.revision else None)
        for h, s in cited
    ]
    linked = {
        s.link_source
        for _, s, tm in mapped
        if s.link_source is not None and tm is not None and tm.recording_link
    }
    links_on = await links_allowed(org, linked) if linked else frozenset()
    cap = settings.knowledge_hit_authors_max
    for h, s, tm in mapped:
        h.discussion = hit_discussion(
            tm,
            s,
            all_turns=include_turns or s.narrow is not None,
            link_on=s.link_source is None or s.link_source in links_on,
        )
        if isinstance(h, _SearchHit):
            if not h.source_link:
                h.source_link = s.source_link or h.discussion.recording_link
            if tm is not None:
                _with_authors(h, tm, s, cap)


def evidence_labels(
    d: DiscussionHit, *, source_link: str | None = None, printed_link: str = ""
) -> str:
    """The bracket labels of an agent text line cited from a meeting or chat:
    ` speaker=` (the cited text's speakers, `TURN_SPEAKERS_SHOWN` at most), ` at=` (the
    UTC time the first cited turn starts), ` offset=` (where it starts in a meeting's
    recording, `N/m:ss` in recording file N of several) and ` link=` (the recording, a
    chat's first cited message, else `source_link`), each left out when unknown, and
    `link=` when it is the `printed_link` the line prints elsewhere. Names and links go
    through `label_part`, so a name's own comma does not split it."""
    first = d.turns[0] if d.turns else None
    labels = []
    if d.speakers:
        names = ",".join(label_part(name) for name in d.speakers[:TURN_SPEAKERS_SHOWN])
        labels.append(f" speaker={names}")
    if first is not None and first.said_at is not None:
        labels.append(f" at={first.said_at.astimezone(UTC):%H:%M}Z")
    if d.kind == "meeting" and first is not None and first.offset_start_ms is not None:
        clock = discussion.clock_text(first.offset_start_ms)
        several = d.recording_files > 1 and first.recording_file >= 1
        labels.append(f" offset={first.recording_file}/{clock}" if several else f" offset={clock}")
    permalink = first.permalink if d.kind == "chat" and first is not None else ""
    link = d.recording_link or permalink or source_link or ""
    if link and link != printed_link:
        labels.append(f" link={label_part(link)}")
    return "".join(labels)


LOW_CONFIDENCE_LEAD = "Low-confidence words, check the recording: "


def _span_time(d: DiscussionHit, span: LowConfidenceSpan) -> str:
    """Where in the recording the span's words are said: its own offset, else the start
    of the listed turn that holds it, counted from that turn's file; '' when neither is
    known, or when the file is unknown in a meeting recorded in several."""
    turn = next((t for t in d.turns if t.char_start <= span.char_start < t.char_end), None)
    ms = span.offset_ms if span.offset_ms >= 0 else None
    if ms is None and turn is not None:
        ms = turn.offset_start_ms
    if ms is None or (turn is None and d.recording_files > 1):
        return ""
    file = turn.recording_file if turn is not None else 1
    return discussion.offset_text(ms, d.time_precision, file=file, files=d.recording_files)


def low_confidence_line(d: DiscussionHit, content: str) -> str:
    """The line agent text prints after a passage whose words the transcript's vendor
    heard with low confidence: `Low-confidence words, check the recording: Rusk at 12:40
    into the recording, ...`, each span's words read from `content` (the served text its
    ranges count in) as data; '' with no span."""
    words = []
    for span in d.low_confidence_spans:
        text = " ".join(content[span.char_start : span.char_end].split())
        if not text:
            continue
        at = _span_time(d, span)
        words.append(escape_data(f"{text} at {at}" if at else text))
    return LOW_CONFIDENCE_LEAD + ", ".join(words) if words else ""


def said_day(d: DiscussionHit) -> str:
    """When the cited text was said, ISO 8601 in UTC: the first cited turn's time, else
    the meeting's or chat's item time; '' when neither is known. A line prints its day."""
    first = d.turns[0] if d.turns else None
    at = first.said_at if first is not None and first.said_at is not None else d.item_time
    return at.astimezone(UTC).isoformat() if at is not None else ""


__all__ = [
    "DISCUSSION_SHAPE",
    "INCLUDE_TURNS_PAST_TIME",
    "INCLUDE_TURNS_WITH_CHARS",
    "INCLUDE_TURNS_WITH_LINES",
    "LOW_CONFIDENCE_LEAD",
    "PERSONS_SHAPE",
    "TURNS_CURSOR_ALONE",
    "TURNS_SHAPE",
    "attach_discussion",
    "document_discussion",
    "evidence_labels",
    "hit_discussion",
    "kind_of",
    "links_allowed",
    "low_confidence_line",
    "row_source",
    "said_day",
    "turns_start",
    "wire_turn",
]
