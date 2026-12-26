"""`knowledge.get` serves a meeting's or chat's `discussion`, and with `include_turns` a
page of 200 turns at a time; it refuses turns it cannot place in the text it serves. Each
participant that holds person keys is served its person address, and a failed lookup
serves none and keeps the discussion."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import reach
from server.auth.authz import Role
from server.core.ch import sequential_reads_active
from server.core.errors import (
    CursorFiltersChangedError,
    PastTimeUnsupportedError,
    ValidationError,
)
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import (
    discussion_hits,
    document_reads,
    document_rules,
    fetch_items,
    fresh_reads,
    item_links_read,
    links_derived,
    source_access,
)
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.hidden_text import HiddenSpan, passage_sha256, spans_json
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow
from server.memory.domain.person_identity import IDENTITIES_MAX
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit.person_records import Rec, install
from tests.unit.principals import acting_as, principal

WHEN = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)


def _row(**over: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "source_uri": "zoom://m/1",
        "doc_id": "d1",
        "title": "Weekly",
        "content": "x" * 5000,
        "version": 3,
        "revision": 2,
        "ingested_at": WHEN,
        "metadata": json.dumps({"ingested_format": "transcript"}),
    }
    return DocumentRow(**(base | over))


def _map(n: int) -> TurnMap:
    turns = tuple(
        Turn(i, "Ana", 0, i * 1000, None, None, i * 10, i * 10 + 5, "", None, 1)
        for i in range(1, n + 1)
    )
    people = (Participant("Ana Ruiz", "ana@acme.com", ""), Participant("Ben", "", ""))
    return TurnMap(
        "meeting",
        "meeting_transcript",
        WHEN,
        "turn",
        WHEN,
        "",
        "Weekly",
        people,
        turns,
        ((12, 14, 0.4, 2000),),
        True,
        1,
    )


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "maps": {("team", "zoom://m/1", 2): _map(450)},
        "reads": [],
        "sequential": [],
        "fail": None,
        "admin": True,
    }

    async def turn_maps_many(org: str, keys: Any, *, with_turns: bool = True, **_: Any) -> Any:
        state["reads"].append((list(keys), with_turns))
        state["sequential"].append(sequential_reads_active())
        if state["fail"] is not None:
            raise state["fail"]
        found = {k: state["maps"][k] for k in keys if k in state["maps"]}
        if with_turns:
            return found
        # A read of the header columns alone, as the store's: no turn, no low-confidence span.
        return {k: replace(tm, turns=(), low_confidence=()) for k, tm in found.items()}

    async def row_reach(org: str, ns: str, role: Any) -> bool | None:
        return state["admin"]

    monkeypatch.setattr(discussion_hits.discussion_turns, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(discussion_hits.authz, "row_reach", row_reach)
    return state


def _discussion(row: DocumentRow, *, include_turns: bool = True, cursor: str | None = None) -> Any:
    start = discussion_hits.turns_start(row, cursor)

    async def read() -> Any:
        tm = await discussion_hits.turn_map_of("acme", row, with_turns=include_turns)
        return await discussion_hits.document_discussion(
            "acme", row, tm, include_turns=include_turns, start=start, persons=True
        )

    return asyncio.run(read())


def test_turns_come_200_a_page_until_the_last(stored: dict[str, Any]) -> None:
    pages, cursor = [], None
    for _ in range(4):
        d = _discussion(_row(), cursor=cursor)
        pages.append([t.turn_id for t in d.turns])
        cursor = d.next_turns_cursor
        if cursor is None:
            break
    else:
        pytest.fail("the turns cursor did not end")
    assert [len(p) for p in pages] == [200, 200, 50]
    assert pages[1][0] == 201 and pages[2][-1] == 450
    assert d.time_precision == "turn" and d.recording_files == 1
    # Read as the row is: a replica with the row but not yet its map would read `section`.
    assert stored["sequential"] == [True, True, True]


def test_a_read_of_the_turns_places_each_turn_a_program_wrote(stored: dict[str, Any]) -> None:
    """Fails when a turn of a participant stored non-human, or one stored as a bot's, is
    left out, when a person's is placed, or when a later page of turns leaves out one of
    an earlier page: the text served does not follow the pages of turns, and an answer's
    `machine_authored` reads the places (`TurnMap.author_of`). A read without the turns
    reads no author and places none."""
    turns = list(_map(450).turns)
    turns[1] = replace(turns[1], speaker="Notes app", speaker_ref=1)
    turns[2] = replace(turns[2], author_kind="bot")
    app = Participant("Notes app", "", "", non_human=True)
    people = (Participant("Ana Ruiz", "ana@acme.com", ""), app)
    stored["maps"][("team", "zoom://m/1", 2)] = replace(
        _map(450), participants=people, turns=tuple(turns)
    )
    placed = tuple((t.char_start, t.char_end) for t in turns[1:3])
    first = _discussion(_row())
    assert first._machine_spans == placed
    assert _discussion(_row(), cursor=first.next_turns_cursor)._machine_spans == placed
    assert _discussion(_row(), include_turns=False)._machine_spans == ()


def test_without_include_turns_no_turn_is_read(stored: dict[str, Any]) -> None:
    d = _discussion(_row(), include_turns=False)
    assert d.turns == [] and d.next_turns_cursor is None
    assert d.low_confidence_spans == []
    assert stored["reads"] == [([("team", "zoom://m/1", 2)], False)]


def test_a_cursor_after_a_rewrite_starts_again(stored: dict[str, Any]) -> None:
    cursor = _discussion(_row()).next_turns_cursor
    stored["maps"][("team", "zoom://m/1", 3)] = _map(450)
    with pytest.raises(CursorFiltersChangedError):
        _discussion(_row(revision=3), cursor=cursor)


def test_a_cursor_after_a_rewrite_without_a_map_is_refused_too(stored: dict[str, Any]) -> None:
    # The new revision has no map (an older build wrote it): no empty page answers.
    cursor = _discussion(_row()).next_turns_cursor
    stored["reads"].clear()
    with pytest.raises(CursorFiltersChangedError):
        _discussion(_row(revision=3), cursor=cursor)
    assert stored["reads"] == []


def test_emails_go_to_namespace_admins_only(stored: dict[str, Any]) -> None:
    assert [p.email for p in _discussion(_row()).participants] == ["ana@acme.com", None]
    for refused in (False, None):
        stored["admin"] = refused
        assert [p.email for p in _discussion(_row()).participants] == [None, None]


def test_a_read_narrowed_to_an_audience_answers_no_participant_email(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read narrowed to an audience answers a participant's address, or asks
    the gate for the admin role to decide it, or when a namespace admin's read for itself
    alone answers no address."""
    asked: list[tuple[Any, ...]] = []

    async def row_reach(*args: Any) -> bool:
        asked.append(args)
        return True

    monkeypatch.setattr(discussion_hits.authz, "row_reach", row_reach)
    audience = reach.Audience("group", name="g", sent="group:g")
    with reach.bound(reach.Reach(org="acme", audience=audience)):
        narrowed = _discussion(_row())
    assert [p.email for p in narrowed.participants] == [None, None]
    assert [p.name for p in narrowed.participants] == ["Ana Ruiz", "Ben"]
    assert asked == []
    assert [p.email for p in _discussion(_row()).participants] == ["ana@acme.com", None]
    assert asked == [("acme", "team", Role.ADMIN)]


def test_a_page_lists_the_low_confidence_words_in_its_turns(stored: dict[str, Any]) -> None:
    (span,) = _discussion(_row()).low_confidence_spans
    assert (span.char_start, span.char_end, span.asr_confidence, span.offset_ms) == (
        12,
        14,
        0.4,
        2000,
    )


_HEADING = "# 00:00–00:05: notes"


def _transcript(
    stored: dict[str, Any], parts: Sequence[tuple[str, bool]], hidden: Sequence[str]
) -> DocumentRow:
    """A meeting whose text is the heading and `parts` joined as a transcript joins its
    paragraphs, each `(text, is_turn)`, with each of `hidden` (text the transcript holds
    once) marked as a comment the write-path screen hid; its turn map, one turn per turn
    paragraph, in `stored`."""
    content = "\n\n".join([_HEADING, *(text for text, _ in parts)])
    spans = []
    for h in hidden:
        at = content.index(h)
        spans.append(HiddenSpan(passage_sha256(h), "markup_comment", "", at, at + len(h)))
    turns: list[Turn] = []
    at = len(_HEADING) + 2
    for text, is_turn in parts:
        if is_turn:
            n = len(turns) + 1
            turns.append(Turn(n, "", -1, None, None, None, at, at + len(text), "", None, 0))
        at += len(text) + 2
    key = ("team", "zoom://m/1", 2)
    stored["maps"][key] = replace(_map(0), turns=tuple(turns), low_confidence=())
    return _row(
        content=content, hidden_json=spans_json(sorted(spans, key=lambda s: s.start), checked=True)
    )


def _turn_texts(out: Any) -> dict[int, str]:
    """Each served turn's text, sliced from the answer's `content` by its range."""
    return {t.turn_id: out.content[t.char_start : t.char_end] for t in out.discussion.turns}


@pytest.mark.parametrize(
    ("parts", "hidden", "texts"),
    [
        pytest.param(
            [("Ana: first point", True), ("<!-- aside -->", False), ("Ben: second", True)],
            ["<!-- aside -->"],
            {1: "Ana: first point", 2: "Ben: second"},
            id="before_a_turn",
        ),
        pytest.param(
            [("Ana: first <!-- hush --> point", True), ("Ben: second", True)],
            ["<!-- hush -->"],
            {1: "Ana: first  point", 2: "Ben: second"},
            id="inside_a_turn",
        ),
        pytest.param(
            [("Ana: first point", True), ("<!-- all of it -->", True), ("Ben: second", True)],
            ["<!-- all of it -->"],
            {1: "Ana: first point", 3: "Ben: second"},
            id="covering_a_turn",
        ),
        pytest.param(
            [("Ana: first point", True), ("Ben: second", True)],
            [],
            {1: "Ana: first point", 2: "Ben: second"},
            id="no_hidden_passage",
        ),
    ],
)
def test_each_turn_range_slices_its_served_text_from_the_content(
    stored: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    parts: list[tuple[str, bool]],
    hidden: list[str],
    texts: dict[int, str],
) -> None:
    """Fails when a turn's range counts the stored text while `content` leaves a hidden
    passage out: a passage before a turn moves it left, one inside it shrinks it, and a
    turn a passage covers whole is not served, as its text is not. A text with no hidden
    passage serves the map's ranges as they are."""
    _plain_get(monkeypatch, _transcript(stored, parts, hidden))
    out = _get(include_turns=True)
    assert out.hidden_omitted == len(hidden)
    assert _turn_texts(out) == texts


def test_a_hidden_turn_leaves_the_turns_cursor_counting_the_map_s_turns(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the cursor counts the turns a page serves rather than the map's: turn 5
    is a hidden comment, so the first page serves 199 turns, and the second still starts
    at turn 201."""
    comment = "<!-- off the record -->"
    parts = [(comment if i == 5 else f"Ana: point {i}", True) for i in range(1, 451)]
    _plain_get(monkeypatch, _transcript(stored, parts, [comment]))
    pages, cursor = [], None
    for _ in range(4):
        out = _get(include_turns=True, turns_cursor=cursor)
        pages.append([t.turn_id for t in out.discussion.turns])
        cursor = out.discussion.next_turns_cursor
        if cursor is None:
            break
    else:
        pytest.fail("the turns cursor did not end")
    assert [len(p) for p in pages] == [199, 200, 50]
    assert 5 not in pages[0] and pages[1][0] == 201 and pages[2][-1] == 450


def test_a_person_s_read_with_the_hidden_passages_serves_the_map_s_ranges(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    parts = [("Ana: first point", True), ("<!-- all of it -->", True), ("Ben: second", True)]
    row = _transcript(stored, parts, ["<!-- all of it -->"])
    _plain_get(monkeypatch, row)
    # A person's call over HTTP: `test_hidden_refusals.py` covers who may send the field.
    monkeypatch.setattr(document_rules, "require_person", lambda *_, **__: None)
    out = _get(include_turns=True, include_hidden=True)
    assert out.content == row.content
    assert _turn_texts(out) == {1: "Ana: first point", 2: "<!-- all of it -->", 3: "Ben: second"}


def test_low_confidence_words_and_a_program_s_turns_count_the_served_text(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a low-confidence span keeps its stored range past a hidden passage, when
    one inside a passage is served, or when a program's turn the read leaves out whole
    still marks the answer `machine_authored`: none of its text is served."""
    parts = [("Ana: first point", True), ("<!-- all of it -->", True), ("Ben: second", True)]
    row = _transcript(stored, parts, ["<!-- all of it -->"])
    key = ("team", "zoom://m/1", 2)
    tm = stored["maps"][key]
    hush, second = row.content.index("all of it"), row.content.index("second")
    turns = (tm.turns[0], replace(tm.turns[1], author_kind="bot"), tm.turns[2])
    low = ((hush, hush + 3, 0.2, -1), (second, second + 6, 0.4, -1))
    stored["maps"][key] = replace(tm, turns=turns, low_confidence=low)
    _plain_get(monkeypatch, row)
    out = _get(include_turns=True)
    (span,) = out.discussion.low_confidence_spans
    assert out.content[span.char_start : span.char_end] == "second"
    assert out.discussion._machine_spans == ()
    assert out.machine_authored is False


def test_other_documents_answer_no_discussion_and_unmapped_ones_section(
    stored: dict[str, Any],
) -> None:
    assert _discussion(_row(metadata="{}")) is None
    stored["maps"].clear()
    d = _discussion(
        _row(
            metadata=json.dumps(
                {"ingested_format": "transcript", "source_modified_at": "2026-11-03T14:00:00Z"}
            )
        )
    )
    assert (d.kind, d.time_precision, d.turns, d.title) == ("meeting", "section", [], "Weekly")
    assert d.item_time == WHEN


def _get(**over: Any) -> Any:
    body = KnowledgeGetInput(org="acme", namespace="team", source_uri="zoom://m/1", **over)
    return asyncio.run(document_reads.handle_knowledge_get(body))


def test_turns_are_refused_where_they_cannot_be_placed(stored: dict[str, Any]) -> None:
    with pytest.raises(PastTimeUnsupportedError):
        _get(include_turns=True, revision=1)
    with pytest.raises(PastTimeUnsupportedError):
        _get(turns_cursor="c", known_as_of="2026-11-03T14:00:00Z")
    with pytest.raises(ValidationError) as lines:
        _get(include_turns=True, lines={"start": 1, "end": 2})
    assert lines.value.to_detail()["reason"] == "include_turns_with_lines"
    with pytest.raises(ValidationError) as alone:
        _get(turns_cursor="c")
    assert alone.value.to_detail()["reason"] == "turns_cursor_alone"
    assert stored["reads"] == []  # refused before any read


def test_lines_alone_serve_their_slice_beside_the_discussion(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "# 00:00–00:05: hi\n\nAna: hi\n\nBen: yes"
    plan = SimpleNamespace(marked=False)
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=plan))
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=_row(content=text)))
    out = _get(lines={"start": 3, "end": 3})
    assert (out.content, out.line_count) == ("Ana: hi", 5)
    assert out.discussion.time_precision == "turn" and out.discussion.turns == []
    assert stored["reads"] == [([("team", "zoom://m/1", 2)], False)]  # no turn array read


async def test_a_discussion_read_is_priced_as_its_own_shape(
    stored: dict[str, Any], looked_up: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    shapes = (
        discussion_hits.DISCUSSION_SHAPE,
        discussion_hits.TURNS_SHAPE,
        discussion_hits.PERSONS_SHAPE,
    )
    budgeted = {
        *shapes,
        fetch_items.ITEMS_SHAPE,
        fetch_items.ITEMS_PERSONS_SHAPE,
        fresh_reads.FRESH_SHAPE,
        item_links_read.LINKS_SHAPE,
        item_links_read.WALK_SHAPE,
        links_derived.DERIVED_SHAPE,
    }
    assert set(OP_SHAPE_BUDGETS_P99_MS["knowledge.get"]) == budgeted
    plan = SimpleNamespace(marked=False)
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=plan))

    async def priced(row: DocumentRow, **over: Any) -> tuple[str, int | None]:
        """The shape a get of `row` is priced as, and how many turns it served."""
        monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))
        note_budget_shape("")
        body = KnowledgeGetInput(org="acme", namespace="team", source_uri="zoom://m/1", **over)
        out = await document_reads.handle_knowledge_get(body)
        return current_budget_shape(), len(out.discussion.turns) if out.discussion else None

    plain = _row(metadata="{}")
    assert await priced(plain) == ("", None)
    assert await priced(plain, include_turns=True) == ("", None)  # no map: the op's budget
    assert await priced(_row()) == (discussion_hits.DISCUSSION_SHAPE, 0)
    assert await priced(_row(), include_turns=True) == (discussion_hits.TURNS_SHAPE, 200)
    links_read = AsyncMock(return_value=item_links_read.LinkWalk(seeds=[]))
    monkeypatch.setattr(item_links_read, "read_links", links_read)
    assert await priced(_row(), links={}) == (item_links_read.LINKS_SHAPE, 0)
    assert looked_up["calls"] == []
    # participants that hold person keys add their lookup, which outweighs a page of turns
    _people(stored, ADA, BEN)
    assert await priced(_row()) == (discussion_hits.PERSONS_SHAPE, 0)
    assert await priced(_row(), include_turns=True) == (discussion_hits.PERSONS_SHAPE, 200)
    assert len(looked_up["calls"]) == 2
    # with `links` too, noted after the lookup, the read is held to the larger budget
    assert await priced(_row(), links={}) == (discussion_hits.PERSONS_SHAPE, 0)
    links_read.return_value = item_links_read.LinkWalk(seeds=[], depth=2)
    assert await priced(_row(), links={"depth": 2}) == (item_links_read.WALK_SHAPE, 0)
    assert len(looked_up["calls"]) == 4
    # `fields` that leave the discussion out look up no person
    assert await priced(_row(), fields=["content"]) == (discussion_hits.DISCUSSION_SHAPE, 0)
    assert len(looked_up["calls"]) == 4
    # a read with `fresh` waits on its source, and keeps that shape beside its lookup and
    # its links
    monkeypatch.setattr(fresh_reads, "verify", AsyncMock(return_value=True))
    assert await priced(_row(), fresh=True) == (fresh_reads.FRESH_SHAPE, 0)
    assert await priced(_row(), fresh=True, links={"depth": 2}) == (fresh_reads.FRESH_SHAPE, 0)
    assert len(looked_up["calls"]) == 6


async def test_an_items_call_whose_reads_look_up_persons_is_priced_as_its_own_shape(
    stored: dict[str, Any], looked_up: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each item's read looks up its own participants, and the call lifts each lookup
    from the read's answer into the request's context."""
    uris = [f"zoom://m/{n}" for n in range(1, 4)]
    rows = {uri: _row(source_uri=uri) for uri in uris}
    _plain_get(monkeypatch, _row())
    monkeypatch.setattr(documents, "get_one", AsyncMock(side_effect=lambda *a, **_: rows[a[2]]))

    async def priced(**over: Any) -> tuple[str, list[list[str | None]]]:
        """The shape a call of the three documents is priced as, and each item's persons."""
        note_budget_shape("")
        named = [{"source_uri": uri} for uri in uris]
        body = KnowledgeGetInput.model_validate(
            {"org": "acme", "namespace": "team", "items": named, **over}
        )
        out = await document_reads.handle_knowledge_get(body)
        persons = [[p.person for p in i.discussion.participants] for i in out.items or []]
        return current_budget_shape(), persons

    for uri in uris:  # maps whose participants hold no keys: no lookup
        stored["maps"][("team", uri, 2)] = _map(20)
    assert await priced() == (fetch_items.ITEMS_SHAPE, [[None, None]] * 3)
    assert looked_up["calls"] == []
    for uri in uris:
        key = ("team", uri, 2)
        stored["maps"][key] = dataclasses.replace(stored["maps"][key], participants=(ADA, BEN, CY))
    looked_up["answers"] = {("k-ada",): "entity:person/u01"}
    shape, persons = await priced()
    assert shape == fetch_items.ITEMS_PERSONS_SHAPE
    assert persons == [["entity:person/u01", None, None]] * 3
    assert looked_up["calls"] == [[("k-ada",), ("k-cy", "k-cy2")]] * 3
    # `fields` that leave the discussion out look up no person, and the call keeps its shape
    looked_up["calls"].clear()
    shape, _ = await priced(fields=["content"])
    assert (shape, looked_up["calls"]) == (fetch_items.ITEMS_SHAPE, [])


def _plain_get(monkeypatch: pytest.MonkeyPatch, row: DocumentRow) -> None:
    """A get of `row`, the namespace's own document, with no copy to look for."""
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))


def test_a_stale_cursor_is_refused_before_the_reads_beside_the_map(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _discussion(_row()).next_turns_cursor
    stored["reads"].clear()
    _plain_get(monkeypatch, _row(revision=3))
    started: list[str] = []

    async def page_marks(*args: Any) -> None:
        started.append("marks")

    async def review_rules(*args: Any) -> Any:
        started.append("rules")

    monkeypatch.setattr(document_reads, "_page_marks", page_marks)
    monkeypatch.setattr(document_reads, "_review_rules", review_rules)
    with pytest.raises(CursorFiltersChangedError):
        _get(include_turns=True, turns_cursor=cursor)
    assert started == [] and stored["reads"] == []


def test_a_failed_map_read_leaves_discussion_out_of_a_get_without_turns(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _plain_get(monkeypatch, _row())
    stored["fail"] = RuntimeError("ClickHouse is unavailable")
    degradations.begin()
    out = _get()
    assert out.found and out.content == "x" * 5000 and out.discussion is None
    assert any(n.startswith("knowledge.get: discussion_unread") for n in degradations.current())
    # A get that asked for the turns is not answered as a meeting without any.
    with pytest.raises(RuntimeError):
        _get(include_turns=True)


ADA = Participant("Ada Lima", "ada@example.com", "U01", person_keys=("k-ada",))
BEN = Participant("Ben", "", "")
CY = Participant("Cy", "", "U03", person_keys=("k-cy", "k-cy2"))


def _people(stored: dict[str, Any], *participants: Participant) -> None:
    key = ("team", "zoom://m/1", 2)
    stored["maps"][key] = dataclasses.replace(stored["maps"][key], participants=participants)


@pytest.fixture
def looked_up(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The person lookup the discussion read makes: each call's identities, and the
    address each key set answers."""
    state: dict[str, Any] = {"calls": [], "answers": {}, "fail": None}

    async def addresses(org: str, identities: Any, **_: Any) -> list[str | None]:
        state["calls"].append([i.keys for i in identities])
        if state["fail"] is not None:
            raise state["fail"]
        return [state["answers"].get(i.keys) for i in identities]

    monkeypatch.setattr(discussion_hits.person_identity, "addresses", addresses)
    return state


def test_a_participant_holding_keys_is_served_its_person_address(
    stored: dict[str, Any], looked_up: dict[str, Any]
) -> None:
    _people(stored, ADA, BEN, CY)
    looked_up["answers"] = {("k-ada",): "entity:person/u01"}
    d = _discussion(_row())
    assert [(p.name, p.person) for p in d.participants] == [
        ("Ada Lima", "entity:person/u01"),
        ("Ben", None),
        ("Cy", None),
    ]
    assert looked_up["calls"] == [[("k-ada",), ("k-cy", "k-cy2")]]
    # the email stays the namespace admins' alone
    assert [p.email for p in d.participants] == ["ada@example.com", None, None]
    stored["admin"] = False
    assert [p.email for p in _discussion(_row()).participants] == [None, None, None]


def test_a_map_with_no_keys_makes_no_lookup(
    stored: dict[str, Any], looked_up: dict[str, Any]
) -> None:
    d = _discussion(_row())
    assert [p.person for p in d.participants] == [None, None]
    assert looked_up["calls"] == []


def test_a_failed_lookup_serves_every_person_null_and_keeps_the_discussion(
    stored: dict[str, Any], looked_up: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _people(stored, ADA, CY)
    looked_up["answers"] = {("k-ada",): "entity:person/u01"}
    looked_up["fail"] = RuntimeError("ClickHouse is unavailable")
    _plain_get(monkeypatch, _row())
    degradations.begin()
    with_turns = _get(include_turns=True)
    assert [t.turn_id for t in with_turns.discussion.turns][:2] == [1, 2]
    assert [p.person for p in with_turns.discussion.participants] == [None, None]
    without = _get()
    assert without.discussion is not None and without.discussion.participants[0].name == "Ada Lima"
    assert [p.person for p in without.discussion.participants] == [None, None]
    assert any(n.startswith("knowledge.get: person_unread") for n in degradations.current())
    assert not any("discussion_unread" in n for n in degradations.current())


def test_a_failed_link_check_cancels_the_lookup_beside_it(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _people(stored, ADA, BEN)
    started = asyncio.Event()
    cancelled: list[bool] = []

    async def addresses(org: str, identities: Any, **_: Any) -> list[str | None]:
        started.set()
        try:
            await asyncio.Event().wait()  # nothing sets it: only a cancel ends the lookup
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        raise AssertionError("the lookup ended without a cancel")

    async def row_link(org: str, row: DocumentRow, tm: TurnMap) -> str:
        await started.wait()
        raise RuntimeError("the source controls are unreadable")

    monkeypatch.setattr(discussion_hits.person_identity, "addresses", addresses)
    monkeypatch.setattr(discussion_hits, "_row_link", row_link)
    degradations.begin()
    with pytest.raises(RuntimeError, match="source controls"):
        _discussion(_row())
    # the link check's error escapes once the lookup has stopped, which notes no failure
    assert cancelled == [True]
    assert not any("person_unread" in n for n in degradations.current())


def test_keyed_participants_are_looked_up_in_chunks_of_one_call(
    stored: dict[str, Any], looked_up: dict[str, Any]
) -> None:
    keyed = [Participant(f"P{i}", "", f"U{i}", person_keys=(f"k-{i}",)) for i in range(600)]
    plain = [Participant(f"Q{i}", "", "") for i in range(400)]
    _people(
        stored, *[p for pair in zip(keyed[:400], plain, strict=True) for p in pair], *keyed[400:]
    )
    looked_up["answers"] = {p.person_keys: f"entity:person/u{i}" for i, p in enumerate(keyed)}
    d = _discussion(_row(), include_turns=False)
    assert [len(c) for c in looked_up["calls"]] == [IDENTITIES_MAX, 600 - IDENTITIES_MAX]
    served = {p.name: p.person for p in d.participants}
    assert served["P599"] == "entity:person/u599" and served["P0"] == "entity:person/u0"
    assert all(served[f"Q{i}"] is None for i in range(400))


def test_three_stamped_participants_cost_two_statements(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    people = install(monkeypatch)
    people.kinds = [("people", "person")]
    people.reach = {"people": True}
    keys = ("k-ada",)
    people.records += [
        Rec("people", "u01", "stream:chat", 0, keys),
        Rec("people", "m01", "stream:meetings", 1, keys),
        Rec("people", "t01", "stream:tracker", 2, (*keys, "k-ada-old")),
    ]
    _people(
        stored,
        dataclasses.replace(ADA, person_keys=keys),
        dataclasses.replace(CY, person_keys=keys),
        Participant("Ana", "", "T01", person_keys=("k-ada-old",)),
    )
    with acting_as(principal("viewer", namespaces=("team", "people"))):
        d = _discussion(_row(), include_turns=False)
    assert [p.person for p in d.participants] == ["entity:person/u01"] * 3
    # the holders of both keys, then the decisions between them; the holders hold no key
    # one hop on, so there is no second holders read
    assert [len(people.holders_reads()), len(people.decisions_reads())] == [1, 1]
    assert len(people.ch.calls) == 2


DAN = Participant("Dan", "", "U04", person_keys=("k-dan",))


async def test_a_call_of_meetings_reads_each_key_s_holders_once(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each item's lookup reads again the holders of keys another item of the
    call read, or when an item is served a person its read alone would not serve: the
    holders of a key do not depend on the item, the address an item serves does."""
    people = install(monkeypatch)
    people.ch.strict = False  # the read's other statements find no row
    people.kinds = [("people", "person")]
    people.reach = {"people": True}
    people.records += [
        Rec("people", "u01", "stream:chat", 0, ("k-ada",)),
        Rec("people", "u03", "stream:chat", 1, ("k-cy", "k-cy2")),
        Rec("people", "u04", "stream:chat", 2, ("k-dan",)),
    ]
    # two meetings of one key set, a third of another that shares Ada's key
    met = {"zoom://m/1": (ADA, BEN, CY), "zoom://m/2": (ADA, CY), "zoom://m/3": (ADA, DAN)}
    rows = {uri: _row(source_uri=uri) for uri in met}
    for uri, participants in met.items():
        stored["maps"][("team", uri, 2)] = dataclasses.replace(_map(20), participants=participants)
    _plain_get(monkeypatch, _row())
    monkeypatch.setattr(documents, "get_one", AsyncMock(side_effect=lambda *a, **_: rows[a[2]]))

    async def discussions(**over: Any) -> list[dict[str, Any]]:
        """Each document's discussion: read in one call of the three, else each alone."""
        body = KnowledgeGetInput(org="acme", namespace="team", **over)
        out = await document_reads.handle_knowledge_get(body)
        found = out.items if out.items is not None else [out]
        return [i.discussion.model_dump() for i in found]

    with acting_as(principal("viewer", namespaces=("team", "people"))):
        alone = [(await discussions(source_uri=uri))[0] for uri in met]
        alone_reads = people.holders_reads()
        people.ch.calls.clear()
        called = await discussions(items=[{"source_uri": uri} for uri in met])
    assert called == alone
    assert [[p["person"] for p in d["participants"]] for d in called] == [
        ["entity:person/u01", None, "entity:person/u03"],
        ["entity:person/u01", "entity:person/u03"],
        ["entity:person/u01", "entity:person/u04"],
    ]
    assert len(alone_reads) == 3  # each read alone reads its own keys' holders
    # one holders statement for each key set, binding each key once, whichever item asks
    # first; the decisions between each item's holders are still its own
    reads = people.holders_reads()
    bound = sorted(k for read in reads for k in read["keys"])
    assert (len(reads), bound) == (2, ["k-ada", "k-cy", "k-cy2", "k-dan"])
    assert len(people.decisions_reads()) == 3
