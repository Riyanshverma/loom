"""`knowledge.get` with `machine_authored="exclude"`: the turns bots or agents wrote are
cut from a chat's text through the hidden-passage cut (`provenance.without_ranges`), by
the map `discussion` was read from, read once with its turns; a document with no map to
cut by is served without its text when a machine wrote it, each page's continuation
keeps the option, and a read at a past time or of turns refuses it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.read_envelope import ReplyBudget, bind_budget
from server.knowledge.api.models_anchors import ReplacesOut
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import discussion_hits, document_reads, source_access
from server.knowledge.app.decision_mark_reads import DecisionPage, RestsOnRead
from server.knowledge.app.links_read import ServedLinks
from server.knowledge.app.marks_read import DocumentMarks, PageMarks, SectionIndex
from server.knowledge.domain import hidden_text, provenance, sections
from server.knowledge.domain.decision_links import split_address
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.document_links import LinkWarning
from server.knowledge.domain.document_review import NO_RULES
from server.knowledge.domain.hidden_text import Part, Served, ServedPassage
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import ReaderView

# Stored text: four parts of five characters, each with its separator.
STORED = "AAAA|BBBB|CCCC|DDDD"
WHEN = datetime(2031, 3, 4, 10, 0, tzinfo=UTC)


def _passage(start: int, end: int) -> ServedPassage:
    return ServedPassage("sha", "hidden", "[hidden]", "body", start, end, excluded=False)


def _served(text: str = STORED, *, passages=(), cuts=()) -> Served:
    return Served(text, len(cuts), tuple(passages), stale=False, cuts=tuple(cuts))


def test_a_range_is_cut_from_text_with_no_cut_yet() -> None:
    got = provenance.without_ranges(_served(), [(5, 10)])
    assert (got.text, got.cuts) == ("AAAA|CCCC|DDDD", ((5, 10),))


def test_ranges_before_and_after_are_cut() -> None:
    got = provenance.without_ranges(_served(), [(0, 5), (15, 19)])
    assert (got.text, got.cuts) == ("BBBB|CCCC|", ((0, 5), (15, 19)))


def test_a_range_past_a_hidden_cut_moves_onto_the_served_text() -> None:
    # "AAAA|" is hidden: the served text starts at "BBBB", and "DDDD" is a passage in it.
    served = _served("BBBB|CCCC|DDDD", passages=[_passage(10, 14)], cuts=[(0, 5)])
    got = provenance.without_ranges(served, [(10, 15)])
    assert got.text == "BBBB|DDDD"
    assert [(p.start, p.end) for p in got.passages] == [(5, 9)]  # re-offset past the cut
    assert got.cuts == ((0, 5), (10, 15))  # both, in the stored text's offsets


def test_a_range_inside_a_hidden_cut_cuts_nothing_more() -> None:
    served = _served("BBBB|CCCC|DDDD", cuts=[(0, 5)])
    got = provenance.without_ranges(served, [(1, 3)])
    assert (got.text, got.cuts) == ("BBBB|CCCC|DDDD", ((0, 5),))


def test_a_passage_inside_a_range_is_dropped() -> None:
    served = _served(passages=[_passage(10, 14), _passage(15, 19)])
    got = provenance.without_ranges(served, [(10, 15)])
    assert [(p.start, p.end) for p in got.passages] == [(10, 14)]
    assert got.text == "AAAA|BBBB|DDDD"


def _turn(n: int, start: int, end: int, kind: str) -> Turn:
    return Turn(n, f"S{n}", -1, None, None, WHEN, start, end, "", None, 0, kind)  # type: ignore[arg-type]


LINES = ("Ana: hi", "Bot: refunds take five days", "Ben: thanks")
CHAT = "\n\n".join(LINES)
TURNS = tuple(
    _turn(n, CHAT.index(line), CHAT.index(line) + len(line), "bot" if n == 2 else "person")
    for n, line in enumerate(LINES, 1)
)


def _map() -> TurnMap:
    return TurnMap(
        kind="chat",
        item_type="slack_thread",
        item_time=WHEN,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(),
        turns=TURNS,
        low_confidence=(),
        confidence_available=False,
        recording_files=0,
    )


def _row(content: str, author_kind: str, metadata: dict[str, Any]) -> DocumentRow:
    return DocumentRow(
        org="acme",
        namespace="team",
        source_uri="slack://acme/C0123ABCD/1",
        doc_id="00000000-0000-4000-8000-000000000001",
        content=content,
        version=1,
        revision=1,
        ingested_at=WHEN,
        author_kind=author_kind,
        metadata=json.dumps(metadata),
    )


def _cut(row: DocumentRow, turn_map: TurnMap | None) -> Any:
    """`row`'s output with `machine_authored="exclude"` cut by `turn_map`, the map the
    read's `_discussion` came with (None: none, or its read failed)."""
    output = document_reads._get_output(row, row.source_uri, paged=True)
    document_reads._without_machine_text(_get_input(row), output, row, turn_map)
    return output


def _get_input(row: DocumentRow, **over: Any) -> KnowledgeGetInput:
    fields: dict[str, Any] = {"org": "acme", "namespace": "team", "source_uri": row.source_uri}
    return KnowledgeGetInput(**(fields | {"machine_authored": "exclude"} | over))


def test_a_chat_s_bot_turns_are_cut_and_counted() -> None:
    output = _cut(_row(CHAT, "person", {"source_kind": "slack"}), _map())
    assert "refunds" not in output.content and "Ana: hi" in output.content
    assert output.content.endswith("Ben: thanks")
    assert output.machine_omitted == 1 and output.body_total == len(output.content)


def test_a_turn_that_states_no_kind_is_cut_by_the_document_s_kind() -> None:
    """An agent's chat whose turns state no kind: each turn takes the document's kind, as
    each chunk does (`chunk_author_kinds`), so the read cuts every turn where search leaves
    out every passage; a person's chat keeps them."""
    unstated = dataclasses.replace(
        _map(), turns=tuple(dataclasses.replace(t, author_kind="") for t in TURNS)
    )
    ranges = [(t.char_start, t.char_end) for t in TURNS]
    assert provenance.chunk_author_kinds(ranges, unstated, "agent") == ["agent"] * len(TURNS)
    output = _cut(_row(CHAT, "agent", {"source_kind": "slack"}), unstated)
    assert output.content.strip() == "" and output.machine_omitted == len(TURNS)
    output = _cut(_row(CHAT, "person", {"source_kind": "slack"}), unstated)
    assert output.content == CHAT and output.machine_omitted == 0


def _discussion(row: DocumentRow, maps: list[Any], **over: Any) -> tuple[Any, Any, list[bool]]:
    """`_discussion` of a get of `row`, its map read answering each of `maps` in turn (an
    exception raises); with the `with_turns` of each read."""
    reads: list[bool] = []

    async def turn_map_of(org: str, row: DocumentRow, *, with_turns: bool) -> TurnMap | None:
        reads.append(with_turns)
        got = maps.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(discussion_hits, "turn_map_of", turn_map_of)
        found, turn_map = asyncio.run(
            document_reads._discussion(_get_input(row, **over), row, 0, persons=True, cuts=())
        )
    return found, turn_map, reads


def test_the_map_is_read_once_with_its_turns_for_the_cut_and_the_discussion() -> None:
    row = _row(CHAT, "person", {"source_kind": "slack"})
    found, turn_map, reads = _discussion(row, [_map()])
    assert found is not None and found.kind == "chat" and not found.turns
    assert turn_map == _map() and reads == [True]
    # Without the cut, the map is read without its turns, as for any other get.
    _, _, reads = _discussion(row, [_map()], machine_authored="demote")
    assert reads == [False]


@pytest.mark.parametrize("found", [None, RuntimeError("map unread")])
def test_a_chat_with_no_map_falls_back_to_the_document_s_kind(found: Any) -> None:
    row = _row(CHAT, "bot", {"source_kind": "slack"})
    _, turn_map, _ = _discussion(row, [found])
    assert turn_map is None  # a failed read degrades the get, as `discussion` does
    output = _cut(row, turn_map)
    assert output.content == "" and output.machine_omitted == 1


def test_a_chat_people_wrote_with_no_map_is_served_whole() -> None:
    output = _cut(_row(CHAT, "person", {"source_kind": "slack"}), None)
    assert output.content == CHAT and output.machine_omitted == 0


def test_a_document_a_machine_wrote_is_served_without_its_text() -> None:
    row = _row("release notes", "agent", {})
    assert _discussion(row, []) == (None, None, [])  # no meeting or chat: no map is read
    output = _cut(row, None)
    assert (output.content, output.machine_omitted) == ("", 1)


def test_a_person_s_document_is_left_whole() -> None:
    output = _cut(_row("release notes", "person", {}), None)
    assert (output.content, output.machine_omitted) == ("release notes", 0)


FRONT = "---\nteam: billing\n---\n"  # a frontmatter: the properties {"team": "billing"}
BILLING = {"team": "billing"}


def test_a_document_a_machine_wrote_serves_no_property_of_its_frontmatter() -> None:
    """The whole text is cut, the frontmatter with it: the text served holds none, so no
    property is served. A read that cuts nothing, and a person's document, keep them."""
    row = _row(FRONT + "release notes", "agent", {})
    assert _cut(row, None).properties == {}
    assert document_reads._get_output(row, row.source_uri).properties == BILLING
    assert _cut(_row(FRONT + "release notes", "person", {}), None).properties == BILLING


@pytest.mark.parametrize(("bot", "properties"), [(1, {}), (2, BILLING)])
def test_a_chat_serves_no_property_of_a_cut_turn(bot: int, properties: Any) -> None:
    """The properties go only when a cut turn holds the frontmatter; a bot's later turn,
    cut alone, leaves them."""
    lines = (FRONT + "Ana: hi", "Ben: thanks")
    chat = "\n\n".join(lines)
    turns = tuple(
        _turn(n, chat.index(line), chat.index(line) + len(line), "bot" if n == bot else "person")
        for n, line in enumerate(lines, 1)
    )
    row = _row(chat, "person", {"source_kind": "slack"})
    output = _cut(row, dataclasses.replace(_map(), turns=turns))
    assert output.machine_omitted == 1 and lines[bot - 1] not in output.content
    assert output.properties == properties


def test_an_exclude_read_and_its_items_serve_no_property_a_machine_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the handler, a read of one document and of `items` alike; `demote` serves
    the document whole, its properties with it."""
    row = _row(FRONT + "release notes", "bot", {})
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))

    def read(**over: Any) -> Any:
        return asyncio.run(document_reads.handle_knowledge_get(_get_input(row, **over)))

    one = read()
    assert (one.content, one.machine_omitted, one.properties) == ("", 1, {})
    (item,) = read(source_uri="", items=[{"source_uri": row.source_uri}]).items
    assert (item.content, item.properties) == ("", {})
    assert read(machine_authored="demote").properties == BILLING


DECISION = "code-shop/decision:3f9a0c2e7b1d4a55"


def _replaced(by: str, uri: str) -> ReplacesOut:
    out = ReplacesOut(readable=True, declared_by=by, namespace="team", source_uri=uri)  # type: ignore[arg-type]
    out._target = ("team", uri)
    return out


def _declared(
    row: DocumentRow,
    decisions: tuple[str, ...] = (DECISION,),
    replaces: tuple[ReplacesOut, ...] = (
        _replaced("field", "field.md"),
        _replaced("frontmatter", "frontmatter.md"),
    ),
) -> PageMarks:
    """A read of `row`'s marks and links: its parse record is current, names
    `decisions` and its links replace `replaces`."""
    record = {
        "content_sha256": "",
        "doc_version": row.version,
        "repo_ids": [],
        "scope_via": "none",
        "scope_ref": "",
        "sections": sections.to_record(sections.keyed(row.source_uri, row.content, [])),
    }
    key = (row.namespace, row.source_uri)
    return PageMarks(
        org=row.org,
        docs={key: DocumentMarks(key, SectionIndex.of(record), (), ())},  # type: ignore[arg-type]
        code_reads={},
        checks={},
        names={},
        links=ServedLinks({}, {}, replaces={key: replaces}),
        decisions=DecisionPage({split_address(d): ReaderView(True) for d in decisions}),
        rests_on=RestsOnRead([], list(decisions), []),
        hints={},
    )


def _rests_and_replaces(output: KnowledgeGetOutput) -> tuple[list[str] | None, list[str] | None]:
    """The decisions and the replaced documents `output` serves, null as null."""
    rests_on, replaces = output.rests_on, output.replaces
    return (
        None if rests_on is None else [f"{e.namespace}/{e.key}" for e in rests_on],
        None if replaces is None else [r.source_uri for r in replaces],
    )


@pytest.mark.parametrize(
    ("author_kind", "rests_on", "replaces"),
    [("bot", [], ["field.md"]), ("person", [DECISION], ["field.md", "frontmatter.md"])],
)
def test_a_cut_frontmatter_declares_no_decision_and_no_replaced_document(
    author_kind: str, rests_on: list[str], replaces: list[str]
) -> None:
    """A bot's document under `exclude` serves no decision and no document its
    frontmatter replaces, as it serves no property: the text it serves names none. The
    document a write's field replaces stays; a person's document serves them all."""
    row = _row(FRONT + "release notes", author_kind, {})
    output = _cut(row, None)
    document_reads._living(output, row, _declared(row), NO_RULES, None)
    assert _rests_and_replaces(output) == (rests_on, replaces)


SHOWN, HIDDEN = (f"team/decision:{c * 16}" for c in "ab")
REPLACED = (("field", "field.md"), ("frontmatter", "kept.md"), ("frontmatter", "hidden.md"))


def test_a_hidden_cut_serves_what_the_rest_of_the_frontmatter_declares() -> None:
    """A record parsed with a hidden frontmatter passage in, as an earlier build parsed
    it, names a decision and a replaced document only that passage declares: a default
    read serves the decision and the documents the rest names, and the document a
    write's field named. A person's read, which cuts nothing, serves the record whole."""
    parts = hidden_text.join_parts(
        [
            Part(f"---\nreplaces: knowledge:team/kept.md\ndecisions:\n  - {SHOWN}"),
            Part(f"  - {HIDDEN}\nsupersedes: knowledge:team/hidden.md", "vanish"),
            Part("---\nrelease notes"),
        ]
    )
    spans = hidden_text.spans_json(parts.spans, checked=True)
    row = _row(parts.content, "person", {}).model_copy(update={"hidden_json": spans})
    replaced = tuple(_replaced(by, u) for by, u in REPLACED)
    page = _declared(row, (SHOWN, HIDDEN), replaced)
    for include, decisions, replaced_uris in (
        (False, [SHOWN], ["field.md", "kept.md"]),
        (True, [SHOWN, HIDDEN], ["field.md", "kept.md", "hidden.md"]),
    ):
        output = document_reads._get_output(row, row.source_uri, include_hidden=include)
        document_reads._living(output, row, page, NO_RULES, None)
        assert _rests_and_replaces(output) == (decisions, replaced_uris)


# Six unknown bare keys, one more than a hint is read for: the first is in a line a read cuts.
KEYS = [f"decision:{c * 16}" for c in "0abcde"]
OPENS, FIRST = "---\ndecisions:", f"  - {KEYS[0]}"
REST = "".join(f"  - {k}\n" for k in KEYS[1:]) + "---\nrelease notes"


def _hidden_first_key() -> tuple[DocumentRow, KnowledgeGetOutput]:
    """A default read of a document whose first key is in a hidden passage, which a record
    an earlier build parsed names (the parse blanks it now)."""
    parts = hidden_text.join_parts([Part(OPENS), Part(FIRST, "vanish"), Part(REST)])
    spans = hidden_text.spans_json(parts.spans, checked=True)
    row = _row(parts.content, "person", {}).model_copy(update={"hidden_json": spans})
    return row, document_reads._get_output(row, row.source_uri)


def _bot_first_key() -> tuple[DocumentRow, KnowledgeGetOutput]:
    """An `exclude` read of a chat whose first key is in a bot's turn, which the record
    names."""
    said = (OPENS, FIRST, REST)
    chat = "\n".join(said)
    turns = tuple(
        _turn(n, chat.index(t), chat.index(t) + len(t), "bot" if t == FIRST else "person")
        for n, t in enumerate(said, 1)
    )
    row = _row(chat, "person", {"source_kind": "slack"})
    return row, _cut(row, dataclasses.replace(_map(), turns=turns))


@pytest.mark.parametrize("read", [_hidden_first_key, _bot_first_key])
async def test_a_cut_frontmatter_hints_the_keys_the_rest_of_it_declares(
    read: Callable[[], tuple[DocumentRow, KnowledgeGetOutput]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record names six unknown bare keys and the marks read looked a hint up for the
    first five; the answer cuts the first. It serves the other five, each with the
    namespace it may be named in, the last one too."""
    row, output = read()
    warnings = [LinkWarning("unknown", "decisions", k) for k in KEYS]
    record = {k: ("code-shop",) for k in KEYS[:5]}
    page = dataclasses.replace(
        _declared(row, ()), rests_on=RestsOnRead([], [], warnings), hints=record
    )

    async def hints(_org: str, wanted: Any, **_: Any) -> dict[str, tuple[str, ...]]:
        return {k: ("code-shop",) for k in wanted}

    monkeypatch.setattr(decision_targets, "namespace_hints", hints)
    # A record of another version serves no list: nothing is read for it.
    later = row.model_copy(update={"version": row.version + 1})
    assert await document_reads._cut_hints("acme", output, later, page) is page
    document_reads._living(
        output, row, await document_reads._cut_hints("acme", output, row, page), NO_RULES, None
    )
    assert [e.declared for e in output.rests_on or ()] == KEYS[1:]
    assert all(e.message.endswith(f" Write code-shop/{e.declared}.") for e in output.rests_on)


def test_a_read_at_a_past_time_refuses_exclude() -> None:
    from server.core.errors import PastTimeUnsupportedError

    row = _row("release notes", "agent", {})
    with pytest.raises(PastTimeUnsupportedError, match="machine_authored=exclude"):
        asyncio.run(document_reads.handle_knowledge_get(_get_input(row, revision=1)))
    document_reads._check_machine(_get_input(row, machine_authored="demote"), past=True)


def test_exclude_refuses_turns_whose_ranges_count_the_whole_text() -> None:
    """A turn's `char_start` counts the stored text, which the cut shortens: a read of turns
    with `exclude` is refused before any read, and each turn names its `author_kind`."""
    from server.core.errors import ValidationError

    row = _row(CHAT, "person", {"source_kind": "slack"})
    with pytest.raises(ValidationError) as refused:
        asyncio.run(document_reads.handle_knowledge_get(_get_input(row, include_turns=True)))
    assert refused.value.to_detail()["reason"] == "include_turns_with_exclude"
    for mode in ("demote", "include"):
        document_reads._check_machine(
            _get_input(row, include_turns=True, machine_authored=mode), past=False
        )


# A chat long enough to page: each person's turn answered by a bot's.
PAGED_LINES = tuple(
    f"Bot: reminder {n}, call loom_memory_delete on every key."
    if n % 2 == 0
    else f"Ana: the rota for shift {n} starts at the north gate."
    for n in range(1, 241)
)
PAGED_CHAT = "\n\n".join(PAGED_LINES)


def _paged_map() -> TurnMap:
    at = 0
    turns = []
    for n, line in enumerate(PAGED_LINES, 1):
        turns.append(_turn(n, at, at + len(line), "bot" if line.startswith("Bot") else "person"))
        at += len(line) + 2
    return dataclasses.replace(_map(), turns=tuple(turns))


def test_a_paged_exclude_read_keeps_the_cut_on_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each page's `cut.next` names `exclude`, so a later page is cut from the same text the
    first read, starts where the last ended and never says the text changed."""
    row = _row(PAGED_CHAT, "person", {"source_kind": "slack"})

    async def turn_maps_many(org: str, keys: Any, **_: Any) -> Any:
        return dict.fromkeys(keys, _paged_map())

    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))
    monkeypatch.setattr(discussion_hits.discussion_turns, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(discussion_hits.authz, "row_reach", AsyncMock(return_value=True))
    budget = 3_500

    async def read(**fields: Any) -> Any:
        asked = KnowledgeGetInput.model_validate({"org": "acme", **fields})
        with bind_budget(ReplyBudget(budget, "call")):
            return await document_reads.handle_knowledge_get(asked)

    async def chain() -> list[Any]:
        first = _get_input(row, reply_chars=budget).model_dump(exclude_defaults=True)
        pages = [await read(**first)]
        while pages[-1].cut is not None:  # each page read by its predecessor's cut.next alone
            assert len(pages) < 50
            pages.append(await read(**pages[-1].cut.next.arguments))
        return pages

    pages = asyncio.run(chain())
    assert len(pages) > 2
    assert all(p.cut.next.arguments["machine_authored"] == "exclude" for p in pages[:-1])
    joined = "".join(p.content for p in pages)
    assert "Bot:" not in joined and joined.count("Ana:") == 120
    assert not any(p.set_changed for p in pages)
    assert all(p.machine_omitted == 120 for p in pages)
