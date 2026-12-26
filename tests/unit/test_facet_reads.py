"""knowledge.get and an item's facets (`facet_reads`): the values by field, the explain
entries with their spans and excerpts, and the answer without them. A defect these fail
on: a read of an item no source's sync wrote or before the writers run, a span or an
excerpt of another revision's text or of a passage the answer leaves out, no span or
excerpt for a value a derive of the served revision left in place, a span or an excerpt
of a later revision's value beside a record of the served one, the values read before
the record or without the writes before them, a span that counts the passages or the
machine-written text the answer leaves out, a value served from text the answer leaves
out (a hidden passage, a machine-written turn or document under `exclude`, a value of a
revision no derive of the served one gave), of an input the build does not know, or
derived from such a value (as its recorded sources name it, whatever the read or the
derive's cap left of its input field) or from sources it does not name, an explain entry
sent without `explain`, a failed facet read failing the get, and an answer that carries
empty facet keys."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch
from server.knowledge.api.models_knowledge import KnowledgeFacetExplain, KnowledgeGetInput
from server.knowledge.app import document_reads, drafts, facet_reads, item_links_write
from server.knowledge.app import source_access as access
from server.knowledge.domain import facets
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import document_facets, documents
from server.knowledge.store.document_facets import FacetsRecord, ItemFacet
from server.observability import degradations
from server.settings import settings
from tests.unit.test_facets import item, rule, run

URI = "https://tracker.example.com/acme/41"
TEXT = "Severity: SEV-2 and more."


def _row(**over: Any) -> documents.DocumentRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "eng",
        "source_uri": URI,
        "doc_id": "22222222-2222-4222-8222-222222222222",
        "content": TEXT,
        "title": "[P1] Checkout fails",
        "tags": ["source:tickets"],
        "actor": SYNC_WORKER_ACTOR,
        "version": 10,
        "revision": 3,
        "content_sha256": "a" * 64,
        "ingested_at": datetime(2026, 12, 1, tzinfo=UTC),
    }
    return documents.DocumentRow(**(fields | over))


SEV = ItemFacet("severity", "SEV-2", "keyword", "sev", 3, {"input": "text", "span": [10, 15]})
PRI = ItemFacet(
    "priority", "High", "enum", "pri", 3, {"input": "title", "span": [1, 3], "entry": 0}
)
# A derived value an earlier build wrote: its explain names no sources to judge it by.
TOOK = ItemFacet(
    "took", "86400", "duration", "took", 3, {"input": "derived", "inputs": ["opened", "closed"]}
)
CURRENT = FacetsRecord(3, "current", "facets=0123456789abcdef;links=fedcba9876543210", 0)


async def _item_facets(
    row: documents.DocumentRow, *, explain: bool, cuts: list[tuple[int, int]] | None = None
) -> tuple[facet_reads.Facets | None, list[KnowledgeFacetExplain] | None]:
    """A fetch's two steps: the read, then the answer over the served text's `cuts`."""
    read = await facet_reads.read_facets(row, explain=explain, leaves_text_out=bool(cuts))
    return facet_reads.item_facets(read, row, cuts or ())


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str, int]]:
    """The writers run, and the item holds SEV, PRI and TOOK; each read's (org,
    namespace, address, limit)."""
    reads: list[tuple[str, str, str, int]] = []

    async def item_facets(org: str, ns: str, uri: str, *, limit: int) -> list[ItemFacet]:
        reads.append((org, ns, uri, limit))
        return [PRI, SEV, TOOK]

    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", item_facets)
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))
    return reads


async def test_the_values_come_by_field_without_explain(
    stored: list[tuple[str, str, str, int]],
) -> None:
    by_field, explained = await _item_facets(_row(), explain=False)
    assert by_field == {"priority": ["High"], "severity": ["SEV-2"], "took": ["86400"]}
    assert explained is None
    assert stored == [("acme", "eng", URI, settings.knowledge_facets_per_item_max)]


async def test_each_value_is_explained_with_its_excerpt(
    stored: list[tuple[str, str, str, int]],
) -> None:
    _, explained = await _item_facets(_row(), explain=True)
    assert [e.model_dump() for e in explained or ()] == [
        {
            "field": "priority",
            "value": "High",
            "type": "enum",
            "rule_id": "pri",
            "input": "title",
            "span": (1, 3),
            "excerpt": "P1",
            "entry": 0,
        },
        {
            "field": "severity",
            "value": "SEV-2",
            "type": "keyword",
            "rule_id": "sev",
            "input": "text",
            "span": (10, 15),
            "excerpt": "SEV-2",
        },
        {
            "field": "took",
            "value": "86400",
            "type": "duration",
            "rule_id": "took",
            "input": "derived",
            "inputs": ["opened", "closed"],
        },
    ]


async def test_no_span_or_excerpt_of_another_revision(
    stored: list[tuple[str, str, str, int]],
) -> None:
    """Revision 4 is served whole and no derive of it confirmed the values read from 3:
    their spans index 3's title and text, which this answer does not serve."""
    _, newer = await _item_facets(_row(revision=4), explain=True)
    assert [(e.span, e.excerpt) for e in newer or ()] == [(None, None)] * 3
    assert (newer or [])[0].entry == 0  # what does not index the text stays


async def test_no_value_of_a_passage_the_answer_leaves_out(
    stored: list[tuple[str, str, str, int]],
) -> None:
    """A passage over SEV's text is left out: SEV is not served, in `facets` or in an
    entry. Fails when the value comes back without its span or excerpt. TOOK goes too:
    it names no sources to judge it by."""
    by_field, hidden = await _item_facets(_row(), explain=True, cuts=[(12, 20)])
    assert by_field == {"priority": ["High"]}
    assert [(e.field, e.span, e.excerpt) for e in hidden or ()] == [
        ("priority", (1, 3), "P1"),  # the title is served whole
    ]
    plain, _ = await _item_facets(_row(), explain=False, cuts=[(12, 20)])
    assert plain == by_field
    # A cut before the value leaves it, its span moved onto the served text.
    by_field, explained = await _item_facets(_row(), explain=True, cuts=[(0, 4)])
    assert by_field is not None and by_field["severity"] == ["SEV-2"]
    assert [e.span for e in explained or ()][1] == (6, 11)


def _stored(res: facets.FacetResult) -> list[ItemFacet]:
    """`res`'s values as the item-keyed read returns them once a derive of revision 3 wrote
    them: by field, then value, each explain through its stored JSON."""
    rows = [
        ItemFacet(
            v.field, v.value, v.type, v.rule_id, 3, json.loads(facets.explain_text(v.explain))
        )
        for v in res.values
    ]
    return sorted(rows, key=lambda r: (r.field, r.value))


def _holding(monkeypatch: pytest.MonkeyPatch, rows: list[ItemFacet]) -> None:
    """The writers run and the item holds `rows`, which the read returns up to its limit."""

    async def item_facets(org: str, ns: str, uri: str, *, limit: int) -> list[ItemFacet]:
        return rows[:limit]

    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", item_facets)
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))


# Five people's severities and a bot's last; the bot's turn is the one `exclude` cuts.
FIVE = "Ana: SEV-1\n\nBen: SEV-2\n\nCal: SEV-3\n\nDee: SEV-4\n\nBot: SEV-5"
BOT_TURN = (FIVE.index("Bot:"), len(FIVE))
FIRST = rule("first", "first", "keyword", {"kind": "derived", "op": "first_of", "inputs": ["sev"]})
SEVERITY = rule("sev", "sev", "keyword", {"kind": "capture", "pattern": r"SEV-\d", "first": False})


async def test_a_copy_of_a_value_the_derive_capped_is_judged_by_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`first` copies all five severities, then the item's cap of 8, in profile order,
    keeps `first`'s five and `sev`'s first three: the bot's SEV-5 is stored only as a
    copy. Fails when the copy is served under the cut of the bot's turn because `sev`'s
    rows are all served, rather than judged by the span it was copied from."""
    res = run(item(text=FIVE), FIRST, SEVERITY, limit=8)
    assert [v.value for v in res.values if v.field == "sev"] == ["SEV-1", "SEV-2", "SEV-3"]
    _holding(monkeypatch, _stored(res))
    row = _row(content=FIVE)
    by_field, _ = await _item_facets(row, explain=False, cuts=[BOT_TURN])
    assert by_field == {
        "first": ["SEV-1", "SEV-2", "SEV-3", "SEV-4"],
        "sev": ["SEV-1", "SEV-2", "SEV-3"],
    }
    by_field, _ = await _item_facets(row, explain=False)
    assert by_field is not None and by_field["first"][-1] == "SEV-5"


async def test_a_copy_of_a_value_the_read_cut_off_is_judged_by_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The item holds all ten values, and a read limit of 8, by field then value, cuts
    `sev` off after SEV-3. Fails when the bot's SEV-5, read only as `first`'s copy, is
    served under the cut of the bot's turn."""
    _holding(monkeypatch, _stored(run(item(text=FIVE), FIRST, SEVERITY, limit=64)))
    monkeypatch.setattr(settings, "knowledge_facets_per_item_max", 8)
    by_field, _ = await _item_facets(_row(content=FIVE), explain=False, cuts=[BOT_TURN])
    assert by_field == {
        "first": ["SEV-1", "SEV-2", "SEV-3", "SEV-4"],
        "sev": ["SEV-1", "SEV-2", "SEV-3"],
    }


async def test_a_derived_value_is_judged_by_the_values_it_was_computed_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`first` copies `severity`, `copy` copies `first`, `owner` takes `team` from the
    metadata when no `assignee` is set, and `took` spans `opened` in the metadata and
    `closed` in the text. With a cut over the text's SEV-2 and date: fails when a derived
    value serves the text its source was left out for (through a chain too), or when one
    whose sources the answer serves goes, an empty first input of `first_of` included."""
    text = "Severity: SEV-2, closed 2026-12-02."
    rules = (
        rule("sev", "severity", "keyword", {"kind": "capture", "pattern": r"SEV-\d"}),
        rule("closed", "closed", "datetime", {"kind": "capture", "pattern": r"\d{4}-\d\d-\d\d"}),
        rule("opened", "opened", "datetime", {"kind": "field", "path": "opened"}),
        rule("team", "team", "keyword", {"kind": "field", "path": "team"}),
        rule(
            "first",
            "first",
            "keyword",
            {"kind": "derived", "op": "first_of", "inputs": ["severity"]},
        ),
        rule("copy", "copy", "keyword", {"kind": "derived", "op": "first_of", "inputs": ["first"]}),
        rule(
            "owner",
            "owner",
            "keyword",
            {"kind": "derived", "op": "first_of", "inputs": ["assignee", "team"]},
        ),
        rule(
            "took",
            "took",
            "duration",
            {"kind": "derived", "op": "duration", "inputs": ["opened", "closed"]},
        ),
    )
    res = run(item(text=text, opened="2026-12-01", team="billing"), *rules)
    _holding(monkeypatch, _stored(res))
    row = _row(content=text)
    whole, _ = await _item_facets(row, explain=False)
    assert whole is not None and set(whole) == {r.field for r in rules}
    at, on = text.index("SEV-2"), text.index("2026")
    sev, date = (at, at + 5), (on, on + 10)
    by_field, _ = await _item_facets(row, explain=False, cuts=[sev, date])
    assert by_field == {
        "opened": ["2026-12-01T00:00:00.000Z"],
        "owner": ["billing"],
        "team": ["billing"],
    }
    by_field, _ = await _item_facets(row, explain=False, cuts=[sev])  # the date served
    assert by_field is not None and by_field["took"] == ["86400"] and "copy" not in by_field


async def test_a_derived_value_that_names_no_sources_is_left_out_beside_a_cut(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOOK was written by an earlier build, before its item's next derive records where
    it came from. Fails when it is served beside a cut, or left out with nothing cut;
    sources that are no list are judged as none."""
    by_field, _ = await _item_facets(_row(), explain=False, cuts=[(20, 25)])
    assert by_field == {"priority": ["High"], "severity": ["SEV-2"]}
    by_field, _ = await _item_facets(_row(), explain=False)
    assert by_field is not None and by_field["took"] == ["86400"]
    named = {**TOOK.explain, "sources": [{"input": "metadata.opened"}]}
    for explain, kept in ((named, True), ({**named, "sources": named["sources"][0]}, False)):
        _holding(monkeypatch, [PRI, SEV, TOOK._replace(explain=explain)])
        by_field, _ = await _item_facets(_row(), explain=False, cuts=[(20, 25)])
        assert (by_field is not None and "took" in by_field) is kept, explain


async def test_a_value_of_an_input_the_build_does_not_know_is_left_out_beside_a_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later build's rule read `summary` from an input this build does not know, with a
    span that names no cut. Fails when it is served beside a cut, where this build cannot
    tell what it read; with nothing cut it is served."""
    later = ItemFacet(
        "summary", "Checkout", "keyword", "sum", 3, {"input": "description", "span": [0, 8]}
    )
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", AsyncMock(return_value=[PRI, later]))
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=CURRENT))
    by_field, explained = await _item_facets(_row(), explain=True, cuts=[(20, 25)])
    assert by_field == {"priority": ["High"]}
    assert [e.field for e in explained or ()] == ["priority"]
    by_field, explained = await _item_facets(_row(), explain=True)
    assert by_field == {"priority": ["High"], "summary": ["Checkout"]}
    assert [(e.field, e.input) for e in explained or ()][1] == ("summary", "description")


async def test_a_value_no_derive_of_the_served_revision_gave_is_left_out_beside_a_cut(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revision 4 hides a passage, and its derive failed and waits for the catch-up: the
    item still holds SEV, read from revision 3's text, whose offsets say nothing of what 4
    hides. Fails when SEV is served before a derive of 4 confirms it, or when the plain
    read does not read the record that would."""
    edited = _row(revision=4)
    record = AsyncMock(return_value=CURRENT._replace(state="pending"))
    monkeypatch.setattr(document_facets, "facets_record", record)
    by_field, _ = await _item_facets(edited, explain=False, cuts=[(20, 25)])
    assert by_field == {"priority": ["High"]}
    record.assert_awaited_once()
    record.return_value = CURRENT._replace(revision=4)  # the catch-up's derive of 4
    by_field, _ = await _item_facets(edited, explain=False, cuts=[(20, 25)])
    assert by_field is not None and by_field["severity"] == ["SEV-2"]
    # Served whole, the read judges nothing and reads no record.
    record.reset_mock()
    record.return_value = CURRENT._replace(state="pending")
    by_field, _ = await _item_facets(edited, explain=False)
    assert by_field is not None and by_field["severity"] == ["SEV-2"]
    record.assert_not_awaited()


async def test_a_value_a_derive_of_the_served_revision_left_in_place_keeps_its_excerpt(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEV was written at revision 3; revision 4 edits the text after it, and the derive of
    4 gave it again unchanged, so it kept its row and that row's revision."""
    edited = _row(revision=4, content=f"{TEXT} A note below.")
    current = CURRENT._replace(revision=4)
    record = AsyncMock(return_value=current)
    monkeypatch.setattr(document_facets, "facets_record", record)
    _, explained = await _item_facets(edited, explain=True)
    assert [(e.span, e.excerpt) for e in explained or ()] == [
        ((1, 3), "P1"),
        ((10, 15), "SEV-2"),
        (None, None),
    ]
    record.assert_awaited_once_with("acme", "eng", URI, count="facet:rule_unknown")
    for unconfirmed in (
        current._replace(counted=1),  # a stored rule the derive did not read: its values stay
        current._replace(state="pending"),
        current._replace(revision=3),
        current._replace(profile_digest="facets=;links=fedcba9876543210"),
    ):
        record.return_value = unconfirmed
        _, explained = await _item_facets(edited, explain=True)
        assert [(e.span, e.excerpt) for e in explained or ()] == [(None, None)] * 3, unconfirmed
    record.reset_mock()
    await _item_facets(edited, explain=False)
    record.assert_not_awaited()


async def test_a_value_of_a_later_revision_than_the_one_served_has_no_span_or_excerpt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The text served is revision 3. A derive of revision 4 lands after the item's read:
    the values' read sees its SEV at 4, while the record, read before it, still says
    current at 3. Fails when that record lets SEV's span, of revision 4's text, index or
    quote revision 3's."""
    later = SEV._replace(revision=4, explain={"input": "text", "span": [0, 8]})
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", AsyncMock(return_value=[PRI, later]))
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=CURRENT))
    _, explained = await _item_facets(_row(), explain=True)
    assert [(e.span, e.excerpt) for e in explained or ()] == [((1, 3), "P1"), (None, None)]


async def test_an_explaining_read_reads_the_record_then_the_values_after_their_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A derive of the served revision moved SEV's span and wrote it, then its record.
    Fails when the values are read before the record, or either on a replica behind the
    writes acknowledged before it: the record could name that derive while the values
    still hold SEV at its old span, which would quote the wrong text."""
    reads: list[tuple[str, bool]] = []

    async def record(*_: Any, **__: Any) -> FacetsRecord:
        reads.append(("record", ch.sequential_reads_active()))
        return FacetsRecord(3, "current", "facets=0123456789abcdef", 0)

    async def values(*_: Any, **__: Any) -> list[ItemFacet]:
        reads.append(("values", ch.sequential_reads_active()))
        return [SEV]

    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "facets_record", record)
    monkeypatch.setattr(document_facets, "item_facets", values)
    await _item_facets(_row(), explain=True)
    assert reads == [("record", True), ("values", True)]
    reads.clear()
    await _item_facets(_row(), explain=False, cuts=[(20, 25)])  # judged by the record
    assert reads == [("record", True), ("values", True)]
    reads.clear()
    await _item_facets(_row(), explain=False)  # no excerpt and no cut: one plain read
    assert reads == [("values", False)]


async def test_a_text_span_indexes_the_text_the_answer_serves(
    stored: list[tuple[str, str, str, int]],
) -> None:
    cuts = [(0, 4), (6, 9), (20, 25)]  # two passages left out before the value, one after
    _, explained = await _item_facets(_row(), explain=True, cuts=cuts)
    pri, sev = explained or ()  # TOOK goes: it names no sources to judge it by
    served = "".join(TEXT[a:b] for a, b in [(4, 6), (9, 20)])
    assert sev.span is not None and (sev.span, sev.excerpt) == ((3, 8), "SEV-2")
    assert served[slice(*sev.span)] == "SEV-2"
    assert pri.span == (1, 3)  # the title is served whole


async def test_an_item_no_source_wrote_or_before_the_writers_run_reads_nothing(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's edit of a synced item keeps its tags; a build without facets leaves its
    facet values live. Fails when the read tells a sync's item by its tags alone and
    serves those values for the text the person wrote."""
    assert await _item_facets(_row(tags=[]), explain=True) == (None, None)
    edited = _row(actor="ada@example.com")
    assert await _item_facets(edited, explain=True) == (None, None)
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=False))
    assert await _item_facets(_row(), explain=True) == (None, None)
    assert stored == []


async def test_an_item_with_no_facet_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", AsyncMock(return_value=[]))
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))
    assert await _item_facets(_row(), explain=True) == (None, None)


def _get(monkeypatch: pytest.MonkeyPatch, row: documents.DocumentRow) -> None:
    monkeypatch.setattr(access, "prepare", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))
    monkeypatch.setattr(drafts, "get_reads", AsyncMock(return_value=None))


async def test_the_get_returns_and_explains_the_facets(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _get(monkeypatch, _row())
    inp = {"org": "acme", "namespace": "eng", "source_uri": URI}
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp))
    wire = out.model_dump()
    assert wire["facets"] == {"priority": ["High"], "severity": ["SEV-2"], "took": ["86400"]}
    assert "facet_explain" not in wire
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp, explain="facets"))
    assert [(e.field, e.rule_id, e.excerpt) for e in out.facet_explain or ()] == [
        ("priority", "pri", "P1"),
        ("severity", "sev", "SEV-2"),
        ("took", "took", None),
    ]


async def test_a_document_a_machine_wrote_serves_no_value_of_its_text_under_exclude(
    stored: list[tuple[str, str, str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot wrote the item and the read excludes machine text: none of its text is
    served, and no value read from it. Fails when SEV, read from the text, comes back in
    `facets` or an entry, or when the title's value, which the answer serves, goes."""
    _get(monkeypatch, _row(author_kind="bot"))
    inp = {"org": "acme", "namespace": "eng", "source_uri": URI}
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(**inp, explain="facets", machine_authored="exclude")
    )
    assert out.content == "" and out.machine_omitted == 1
    assert out.facets == {"priority": ["High"]}
    spans = {e.field: (e.span, e.excerpt) for e in out.facet_explain or ()}
    assert spans == {"priority": ((1, 3), "P1")}
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(**inp, machine_authored="exclude")
    )
    assert out.facets == {"priority": ["High"]}
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp))  # demote
    assert out.facets is not None and out.facets["severity"] == ["SEV-2"]


CHAT = "Ana: SEV-2 here\n\nBot: SEV-1 now"
SLACK = '{"source_kind": "slack"}'  # a chat document's metadata


def _chat_turn(n: int, line: str, kind: str) -> Turn:
    start = CHAT.index(line)
    return Turn(n, line[:3], -1, None, None, None, start, start + len(line), "", None, 0, kind)


CHAT_MAP = TurnMap(
    kind="chat",
    item_type="slack_thread",
    item_time=None,
    time_precision="turn",
    recording_start=None,
    recording_link="",
    topic="",
    participants=(),
    turns=(_chat_turn(1, "Ana: SEV-2 here", "person"), _chat_turn(2, "Bot: SEV-1 now", "bot")),
    low_confidence=(),
    confidence_available=False,
)


def _said(value: str, **over: Any) -> ItemFacet:
    at = CHAT.index(value)
    explain = {"input": "text", "span": [at, at + len(value)]}
    return ItemFacet("severity", value, "keyword", "sev", 3, explain)._replace(**over)


async def test_a_chat_serves_no_value_of_a_bot_turn_under_exclude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's turn says SEV-2 and a bot's SEV-1. Fails when a read that cuts the bot's
    turn serves SEV-1, or `first`, copied from it; or when its plain read does not read
    the record that confirms a value of revision 2 for revision 3, or serves that value
    without it."""
    bot = _said("SEV-1")
    derived = {"input": "derived", "inputs": ["severity"], "sources": [bot.explain]}
    first = ItemFacet("first", "SEV-1", "keyword", "first", 3, derived)
    found = [first, bot, _said("SEV-2")]

    async def discussion(
        _input: Any, _row: Any, _start: int, *, persons: bool, cuts: Any
    ) -> tuple[None, TurnMap]:
        return None, CHAT_MAP

    _get(monkeypatch, _row(content=CHAT, metadata=SLACK))
    monkeypatch.setattr(document_reads, "_discussion", discussion)
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", AsyncMock(return_value=found))
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=CURRENT))
    inp = {"org": "acme", "namespace": "eng", "source_uri": URI}
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(**inp, explain="facets", machine_authored="exclude")
    )
    assert "SEV-1" not in out.content and out.machine_omitted == 1
    assert out.facets == {"severity": ["SEV-2"]}
    assert [(e.value, e.span, e.excerpt) for e in out.facet_explain or ()] == [
        ("SEV-2", (5, 10), "SEV-2")
    ]
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp))  # demote
    assert out.facets == {"first": ["SEV-1"], "severity": ["SEV-1", "SEV-2"]}
    # SEV-2 was written at revision 2 and the derive of 3 gave it again: only the record,
    # which the plain read reads for the cut, says so.
    older = [_said("SEV-2", revision=2)]
    monkeypatch.setattr(document_facets, "item_facets", AsyncMock(return_value=older))
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(**inp, machine_authored="exclude")
    )
    assert out.facets == {"severity": ["SEV-2"]}
    pending = CURRENT._replace(state="pending")
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=pending))
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(**inp, machine_authored="exclude")
    )
    assert out.facets is None


async def test_the_get_judges_its_values_where_its_answer_may_leave_text_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read that leaves hidden passages out, or whose text `exclude` may cut
    (a meeting's or chat's turns, a machine's whole text), reads its values without the
    record that judges them, or when an `exclude` read of a document it cuts nothing of
    pays for that record."""
    asked: list[bool] = []

    async def read_facets(
        row: documents.DocumentRow, *, explain: bool, leaves_text_out: bool = False
    ) -> None:
        asked.append(leaves_text_out)

    monkeypatch.setattr(facet_reads, "read_facets", read_facets)
    row, chat, bot = _row(), _row(content=CHAT, metadata=SLACK), _row(author_kind="bot")
    plain = KnowledgeGetInput(org="acme", namespace="eng", source_uri=URI)
    exclude = plain.model_copy(update={"machine_authored": "exclude"})
    hidden = document_reads._get_output(row, URI)
    hidden._hidden_cuts = ((12, 20),)
    await document_reads._facets(plain, row, hidden)
    for inp, read in ((plain, row), (plain, bot), (exclude, row), (exclude, chat), (exclude, bot)):
        await document_reads._facets(inp, read, document_reads._get_output(read, URI))
    assert asked == [True, False, False, False, True, True]


async def test_a_read_of_the_past_names_explain_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a read at a past time drops `explain` without a word: its caller could
    not tell an item with no facet from facets left unread."""
    from server.knowledge.api.models_knowledge import KnowledgeGetOutput
    from server.knowledge.app import past_time

    async def get_past(inp: Any) -> KnowledgeGetOutput:
        return KnowledgeGetOutput(found=True, source_uri=inp.source_uri)

    monkeypatch.setattr(past_time, "get_past", get_past)
    inp = {"org": "acme", "namespace": "eng", "source_uri": URI, "revision": 1}
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp, explain="facets"))
    assert out.ignored_args == ["explain"] and out.facet_explain is None
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp, links={}))
    assert out.ignored_args == ["links"]
    out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**inp))
    assert out.ignored_args is None


async def test_a_failed_facet_read_leaves_the_facets_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _get(monkeypatch, _row())
    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(
        document_facets, "item_facets", AsyncMock(side_effect=ConnectionError("cut off"))
    )
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))
    degradations.begin()
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org="acme", namespace="eng", source_uri=URI, explain="facets")
    )
    assert out.found and out.content == TEXT
    wire = out.model_dump()
    assert "facets" not in wire and "facet_explain" not in wire
    assert "knowledge.get: facets_unread (ConnectionError)" in degradations.current()


async def test_a_block_value_names_its_block_and_author_and_a_dictionary_its_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block = ItemFacet(
        "outcome", "fixed", "keyword", "outcome", 3,
        {"input": "text", "span": [0, 8], "author": "ada@example.com", "block": "verdict@2"},
    )  # fmt: skip
    named = ItemFacet(
        "error_name", "Disk full", "keyword", "names", 3,
        {"input": "derived", "inputs": ["error_code"], "dataset": "kb://acme/codes.csv#t1",
         "snapshot": "77"},
    )  # fmt: skip

    async def item_facets(org: str, ns: str, uri: str, *, limit: int) -> list[ItemFacet]:
        return [block, named]

    monkeypatch.setattr(item_links_write, "links_open", AsyncMock(return_value=True))
    monkeypatch.setattr(document_facets, "item_facets", item_facets)
    monkeypatch.setattr(document_facets, "facets_record", AsyncMock(return_value=None))
    _, explained = await _item_facets(_row(), explain=True)
    first, second = explained or []
    assert (first.block, first.author, first.excerpt) == ("verdict@2", "ada@example.com", TEXT[:8])
    assert (second.dataset, second.snapshot) == ("kb://acme/codes.csv#t1", "77")
    assert "block" not in second.model_dump() and "dataset" not in first.model_dump()
