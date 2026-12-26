"""What a read serves of a classed field to a caller whose access does not include the
class: its cells read `masked`, and so does every spelling of a value the item holds under
it in the item's text; a read whose masking cannot be decided refuses."""

from __future__ import annotations

import dataclasses
import types
import typing
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth import authz, field_access, reach, sharing
from server.core import label_scope
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.core.evidence import TextRange
from server.core.field_classes import EVERY, MASKED, Declaration, Held, OrgClasses
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis
from server.knowledge.api.models_anchors import DraftOut
from server.knowledge.api.models_citations import (
    CitationAnswer,
    KnowledgeCitationsCheckInput,
    KnowledgeCitationsCheckOutput,
)
from server.knowledge.api.models_discussion import DiscussionDocument, DiscussionHit, Turn
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.api.models_grep import GrepLine
from server.knowledge.api.models_knowledge import (
    DatasetOut,
    KnowledgeDatasetGetInput,
    KnowledgeDatasetGetOutput,
    KnowledgeFacetExplain,
    KnowledgeGetOutput,
    KnowledgeIngestStatusInput,
    KnowledgeIngestStatusOutput,
    KnowledgeListOutput,
    KnowledgeOutlineOutput,
    KnowledgeSynthesizeInput,
    _CitedChunk,
    _KnowledgeListEntry,
    _SearchHit,
)
from server.knowledge.api.models_links import Graph, GraphEdge, GraphNode
from server.knowledge.app import (
    citations,
    copy_freshness,
    datasets,
    discussion_hits,
    facet_reads,
    field_masking,
    ingest,
    ingest_jobs,
    item_labels,
    sources,
    synthesize,
)
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain.discussion import CitedSpan
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.facet_counts import DeclaredField
from server.knowledge.domain.grep_match import CUT, LINE_CHARS_MAX
from server.knowledge.domain.hidden_text import Served
from server.knowledge.store import datasets as datasets_store
from server.knowledge.store import document_facets, mirrors
from server.knowledge.store import documents as documents_store
from server.knowledge.store import field_classes as store
from server.knowledge.store import sources as sources_store
from server.live.app import broker
from server.live.domain.jsonrows import rows_sha256
from server.live.domain.model import LegResult, ResultTable
from server.memory.domain.corpus_synthesis import CorpusChunk
from server.memory.domain.read_receipts import ReceiptedDocument
from server.operations.base import Role
from server.operations.content import content_names
from server.operations.registry import ALL_OPERATIONS
from server.settings import settings
from tests.unit._field_class_world import ClassedWorld, classed_world
from tests.unit.principals import acting_as, over_http, principal

ORG = "acme"
DECLARED = [Declaration("support", "customer", "customer_id", "facet:tickets/customer")]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> ClassedWorld:
    return classed_world(monkeypatch, DECLARED)


def _hit(content: str, ns: str = "support", uri: str = "t/1", **kw: Any) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content=content,
        tags=kw.pop("tags", []),
        distance=0.1,
        similarity=0.9,
        namespace=ns,
        **kw,
    )


# --------------------------------------------------------------------------- the plan


async def test_a_name_is_hidden_where_it_is_declared_and_the_caller_lacks_the_class(
    world: ClassedWorld,
) -> None:
    masking = await field_masking.masking_for(ORG, ["support", "sales"])
    assert masking.names("support") == {"customer": "customer_id"}
    assert masking.names("sales") == {}
    world.held["support"] = EVERY
    assert (await field_masking.masking_for(ORG, ["support"])).empty()


async def test_a_mirror_reads_its_namespaces_declarations_and_a_shadow_its_targets(
    world: ClassedWorld,
) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    masking = await field_masking.masking_for(ORG, [mirror, "support~derived"])
    assert masking.names(mirror) == masking.names("support~derived") == {"customer": "customer_id"}


async def test_an_org_with_no_declaration_masks_nothing_and_reads_nothing(
    world: ClassedWorld,
) -> None:
    world.declared = []
    hits = [_hit("Order for ACME-7")]
    await field_masking.mask_search_hits(ORG, hits)
    assert hits[0].content == "Order for ACME-7" and world.reads == []


async def test_a_class_granted_in_one_namespace_leaves_another_masked(world: ClassedWorld) -> None:
    world.declared.append(Declaration("sales", "customer", "customer_id", "facet:deals/customer"))
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    world.value("t/1", "ACME-7")
    world.value("s/1", "ACME-7", ns="sales")
    granted, other = _hit("Order for ACME-7"), _hit("Order for ACME-7", ns="sales", uri="s/1")
    await field_masking.mask_search_hits(ORG, [granted, other])
    assert granted.content == "Order for ACME-7"
    assert other.content == f"Order for {MASKED}"


async def test_one_orgs_declarations_and_mirror_owners_never_answer_for_another(
    monkeypatch: pytest.MonkeyPatch, _no_field_classes: Any
) -> None:
    from server.core import grant_cache

    mirror = "acl-0123456789abcdef01234567"
    declared = {
        ORG: DECLARED,
        "globex": [Declaration("sales", "customer", "customer_id", "facet:deals/customer")],
    }
    owners_read: list[list[tuple[str, str]]] = []

    async def declarations(org: str, **_: Any) -> list[Declaration]:
        return list(declared.get(org, ()))

    async def owners_of(keys: Any, **_: Any) -> dict[tuple[str, str], str]:
        owners_read.append(list(keys))
        return {k: "support" for k in keys if k[0] == ORG}

    async def held(org: str, namespace: str) -> Held:
        return Held(False)

    # The cached lookup itself, which the suite replaces with one that declares nothing.
    monkeypatch.setattr(field_masking, "org_classes", _no_field_classes)
    monkeypatch.setattr(store, "declarations", declarations)
    monkeypatch.setattr(mirrors, "owners_of", owners_of)
    monkeypatch.setattr(field_access, "held", held)
    grant_cache.clear()
    field_masking._MIRROR_OWNERS.clear()
    try:
        acme = await field_masking.masking_for(ORG, ["support", mirror])
        globex = await field_masking.masking_for("globex", ["support", mirror, "sales"])
    finally:
        grant_cache.clear()
        field_masking._MIRROR_OWNERS.clear()
    assert acme.names("support") == acme.names(mirror) == {"customer": "customer_id"}
    assert globex.names("support") == globex.names(mirror) == {}
    assert globex.names("sales") == {"customer": "customer_id"}
    assert owners_read == [[(ORG, mirror)], [("globex", mirror)]]


async def test_a_masked_answer_leaves_no_value_for_its_ledger_row(world: ClassedWorld) -> None:
    """The ledger row keeps identifiers of the answer (`project_result`: a fetch's `tags`),
    and the masking changes the answer before the transport projects it. A read receipt
    names items by address and revision, and a knowledge read writes no search trace."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
    from server.memory.app.read_receipts import knowledge_items
    from server.observability.event_args import project_result

    world.value("t/1", "ACME-7")
    out = _fetched("Ticket for ACME-7.")
    out.tags = ["customer:ACME-7"]
    assert "ACME-7" in str(project_result(out, op_name="knowledge.get")), "the control"
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert "ACME-7" not in str(project_result(out, op_name="knowledge.get"))
    hits = [_hit("Order for ACME-7", tags=["customer:ACME-7"], title="ACME-7")]
    await field_masking.mask_search_hits(ORG, hits)
    search = KnowledgeSearchOutput(results=hits, embedding_model="m")
    assert "ACME-7" not in str(project_result(search, op_name="knowledge.search"))
    receipts = knowledge_items(SimpleNamespace(namespace="support"), search)
    assert receipts and "ACME-7" not in repr(receipts)


# --------------------------------------------------------------------------- search


async def test_a_search_hit_masks_the_items_values_in_its_text_and_moves_its_span(
    world: ClassedWorld,
) -> None:
    world.value("t/1", "ACME-7")
    content = "Ticket for ACME-7. The order shipped late."
    hit = _hit(
        content,
        title="ACME-7 escalation",
        tags=["customer:ACME-7"],
        span="The order shipped late.",
        span_start=19,
        span_end=len(content),
    )
    other = _hit("ACME-7 in sales", ns="sales", uri="s/1")
    await field_masking.mask_search_hits(ORG, [hit, other])
    assert hit.content == f"Ticket for {MASKED}. The order shipped late."
    assert hit.content[hit.span_start : hit.span_end] == hit.span == "The order shipped late."
    assert hit.title == f"{MASKED} escalation" and hit.tags == [f"customer:{MASKED}"]
    assert other.content == "ACME-7 in sales"  # its namespace declares nothing
    (items, pairs, limit) = world.reads[0]
    assert items == [("support", "t/1")] and pairs == [("support", "customer")]
    assert ("customer_id", "search", 3) in world.counted


async def test_a_hits_facets_read_a_hidden_field_as_masked_in_their_declared_shape(
    world: ClassedWorld,
) -> None:
    """Fails when a hidden field's cell reads a bare MASKED, which no typed client of
    `facets` (a field to its values) decodes, or another field's value keeps the hidden
    one in its text."""
    world.value("t/1", "ACME-7")
    hit = _hit("Ticket", facets={"customer": ["ACME-7"], "component": ["A", "ACME-7 tier"]})
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.facets == {"customer": [MASKED], "component": ["A", f"{MASKED} tier"]}
    hit.model_dump(mode="json", warnings="error")  # the declared type, serialized
    assert ("customer_id", "search", 2) in world.counted  # the cell and the other value


async def test_a_mirrored_hit_is_masked_under_the_address_that_stores_it(
    world: ClassedWorld,
) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    world.value("t/1#src", "ACME-7", ns=mirror)
    hit = _hit("ACME-7 called")
    hit._stored_at = (mirror, "t/1#src")
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.content == f"{MASKED} called"


async def test_a_parked_page_masks_its_hits_as_the_search_did(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import parked_reads
    from server.knowledge.app.search import ChunkHit

    world.value("t/1", "ACME-7")

    async def readable(org: str, namespace: str, namespaces: list[str]) -> set[str]:
        return set(namespaces)

    async def own(input: Any, model: str, refs: Any) -> dict[int, ChunkHit]:
        return {
            i: ChunkHit("support", ref["uri"], 0, "Ticket for ACME-7.", [], 0.1) for i, ref in refs
        }

    async def dressed(input: Any, hits: list[Any], **_: Any) -> list[Any]:
        return hits

    monkeypatch.setattr(parked_reads, "readable_subset", readable)
    monkeypatch.setattr(parked_reads, "_own_chunks", own)
    monkeypatch.setattr(parked_reads, "dressed_hits", dressed)
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    asked = KnowledgeSearchInput(org=ORG, namespace="support", query="ticket")
    served, failed, _ = await parked_reads.serve_parked_chunks(
        asked, [(0, {"ns": "support", "uri": "t/1"})]
    )
    assert [hit.content for _, hit in served] == [f"Ticket for {MASKED}."] and failed == 0


async def test_values_past_one_reads_bound_mask_every_text_of_the_item_whole(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_facets_per_item_max", 0)
    world.value("t/1", "ACME-7")
    world.value("t/1", "ACME-8")
    hit = _hit("Nothing here names a value", title="A title")
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.content == MASKED and hit.title == MASKED


async def test_an_unread_declaration_list_or_item_value_refuses_the_read(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def capped(org: str, **_: Any) -> list[Declaration]:
        raise store.DeclarationsCapped

    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(store, "declarations", capped)
    with pytest.raises(field_masking.FieldClassesUnavailable) as refused:
        await field_masking._load(ORG)
    assert refused.value.extra["reason"] == "field_classes_unavailable"
    assert refused.value.extra["retry_after_s"] == 5
    monkeypatch.setattr(store, "declarations", down)
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking._load(ORG)
    monkeypatch.setattr(store, "item_values", down)
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await field_masking.mask_search_hits(ORG, [_hit("ACME-7")])


# --------------------------------------------------------------------------- fetch


def _fetched(text: str) -> KnowledgeGetOutput:
    out = KnowledgeGetOutput(
        found=True,
        source_uri="t/1",
        title="ACME-7 escalation",
        content=text,
        content_sha256="0" * 64,
        body_total=len(text),
        metadata={"customer": "ACME-7", "owner": {"note": "for ACME-7"}, "n": 3},
        properties={"customer": "ACME-7", "summary": "ACME-7 waits"},
        facets={"customer": ["ACME-7"], "priority": ["high"]},
        facet_explain=[
            KnowledgeFacetExplain(
                field="customer",
                value="ACME-7",
                type="keyword",
                rule_id="customer",
                input="text",
                span=(11, 17),
                excerpt="for ACME-7",
            ),
            KnowledgeFacetExplain(
                field="priority", value="high", type="enum", rule_id="p", input="title"
            ),
        ],
    )
    out._served = Served(text=text, omitted=0, passages=(), stale=False)
    return out


async def test_a_fetch_masks_its_cells_and_text_and_drops_the_text_digest(
    world: ClassedWorld,
) -> None:
    world.value("t/1", "ACME-7")
    out = _fetched("Ticket for ACME-7.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == f"Ticket for {MASKED}." and out._served is not None
    assert out._served.text == out.content and out.body_total == len(out.content)
    assert out.content_sha256 is None
    assert out.title == f"{MASKED} escalation"
    assert out.metadata == {"customer": MASKED, "owner": {"note": f"for {MASKED}"}, "n": 3}
    assert out.properties == {"customer": MASKED, "summary": f"{MASKED} waits"}
    assert out.facets == {"customer": [MASKED], "priority": ["high"]}
    assert out.facet_explain is not None
    hidden, shown = out.facet_explain
    assert (hidden.value, hidden.span, hidden.excerpt) == (MASKED, None, None)
    assert shown.value == "high"
    # Content, title, two metadata and two properties texts, and the hidden field's one
    # cell, in `facets` and its explanation alike.
    assert world.counted == [("customer_id", "fetch", 7)]


async def test_a_fetch_whose_text_holds_no_value_keeps_its_digest(world: ClassedWorld) -> None:
    out = _fetched("Ticket text.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == "Ticket text." and out.content_sha256 == "0" * 64
    assert out.facets == {"customer": [MASKED], "priority": ["high"]}


@pytest.mark.parametrize(("past_start", "machine"), [(0, False), (1, True)])
async def test_a_program_turn_moves_with_the_masked_text_a_page_counts(
    world: ClassedWorld, past_start: int, machine: bool
) -> None:
    """A masked value shorter than the one it replaces comes before the bot's turn. A page
    of the masked text that ends at the turn's start serves none of it, and one that ends a
    character past its start serves part of it, so only that page is machine-authored."""
    world.value("t/1", "ACME-1234")
    text = "Ana: ACME-1234 is late.\nBot: Filed it."
    bot = text.index("Bot")
    out = _fetched(text)
    out.discussion = DiscussionDocument(
        kind="chat",
        time_precision="turn",
        turns=[
            Turn(turn_id=1, speaker="Ana", char_start=0, char_end=bot - 1),
            Turn(turn_id=2, speaker="Bot", author_kind="bot", char_start=bot, char_end=len(text)),
        ],
    )
    out.discussion._machine_spans = ((bot, len(text)),)
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == f"Ana: {MASKED} is late.\nBot: Filed it." and out.discussion
    turn = out.discussion.turns[1]
    assert out.content[turn.char_start : turn.char_end] == "Bot: Filed it."
    out.range = TextRange(char_start=0, char_end=turn.char_start + past_start)
    assert item_labels.served_by_machine(out) is machine


def _draft(title: str, content: str) -> DraftOut:
    at = datetime(2030, 1, 2, tzinfo=UTC)
    return DraftOut(
        draft_id="d1",
        namespace="support",
        source_uri="t/1",
        title=title,
        author="agent:writer",
        author_kind="agent",
        session_id="-",
        base_revision=1,
        content_sha256="1" * 64,
        state="open",
        created_at=at,
        updated_at=at,
        content=content,
    )


# --------------------------------------------------------------------------- list


async def test_a_lists_drafts_are_masked_and_unhashed_under_their_own_address(
    world: ClassedWorld,
) -> None:
    """Fails when a list serves a draft's title or notes, or the hash of its text, where a
    fetch of the draft's address masks them."""
    world.value("t/1", VALUE)
    held = _draft(f"{VALUE} follow-up", "")
    held.note = f"{VALUE} asked twice"
    other = held.model_copy(update={"source_uri": "t/2", "title": f"{VALUE} elsewhere"})
    row = _KnowledgeListEntry(
        namespace="support",
        source_uri="t/1",
        title=f"{VALUE} escalation",
        tags=[],
        ingested_at=datetime(2030, 1, 2, tzinfo=UTC),
        chunk_count=1,
        superseded=False,
    )
    out = KnowledgeListOutput(rows=[row], drafts=[held, other])
    await field_masking.mask_list(ORG, out)
    masked, kept = out.drafts
    assert (masked.title, masked.note) == (f"{MASKED} follow-up", f"{MASKED} asked twice")
    assert masked.content_sha256 == ""
    # t/2 holds no value: its draft is served as it stands.
    assert (kept.title, kept.content_sha256) == (f"{VALUE} elsewhere", "1" * 64)
    assert held.title == f"{VALUE} follow-up"  # a copy: a cache may share the draft
    assert row.title == f"{MASKED} escalation"
    assert len(world.reads) == 1  # the rows and the drafts in one read


async def test_a_list_row_is_masked_under_the_address_that_stores_it(world: ClassedWorld) -> None:
    world.value("t/1", "ACME-7")
    row = _KnowledgeListEntry(
        namespace="support",
        source_uri="t/1",
        title="ACME-7 escalation",
        content_preview="Ticket for ACME-7",
        tags=["ACME-7"],
        ingested_at=datetime(2030, 1, 2, tzinfo=UTC),
        chunk_count=1,
        superseded=False,
        properties={"customer": "ACME-7"},
    )
    row._receipt = ReceiptedDocument("support", "t/1", 1)
    await field_masking.mask_list_rows(ORG, [row])
    assert row.title == f"{MASKED} escalation" and row.content_preview == f"Ticket for {MASKED}"
    assert row.tags == [MASKED] and row.properties == {"customer": MASKED}


# --------------------------------------------------------------------------- live


def _leg(table: ResultTable, ns: str = "support") -> LegResult:
    return LegResult(
        id="l1",
        namespace=ns,
        registration_id="r1",
        source_name="db",
        engine="clickhouse",
        operation_id="op",
        credential_mode="service",
        state="ok",  # type: ignore[arg-type]
        reason=None,
        rows=len(table.rows),
        bytes=0,
        locators=(),
        table=table,
    )


async def test_a_live_row_masks_hidden_cells_and_the_rows_own_values_elsewhere(
    world: ClassedWorld,
) -> None:
    rows = (("ACME-7", "ACME-7 called", {"customer": "ACME-9", "x": 1}),)
    table = ResultTable(
        columns=(("customer", "String"), ("note", "String"), ("extra", "JSON")),
        rows=rows,
        total=1,
        total_exact=True,
        rows_sha256=rows_sha256(rows),
    )
    (out,) = await field_masking.mask_live_results([(ORG, _leg(table))])
    assert out.table is not None
    assert out.table.rows == ((MASKED, f"{MASKED} called", {"customer": MASKED, "x": 1}),)
    # A list keeps its shape, under a hidden column as under a hidden key.
    listed = ((["ACME-7", "ACME-8"], "y", {"customer": ["ACME-9", "ACME-8"]}),)
    (out,) = await field_masking.mask_live_results(
        [(ORG, _leg(dataclasses.replace(table, rows=listed)))]
    )
    assert out.table is not None
    assert out.table.rows == (([MASKED], "y", {"customer": [MASKED]}),)
    assert out.table.rows_sha256 == rows_sha256(out.table.rows)
    (untouched,) = await field_masking.mask_live_results([(ORG, _leg(table, ns="sales"))])
    assert untouched.table is table


# --------------------------------------------------------------------------- facets

COUNTED = {
    "customer": DeclaredField(frozenset({"keyword"})),
    "component": DeclaredField(frozenset({"keyword"})),
}


async def test_a_facet_filter_on_a_hidden_field_is_refused_and_a_count_of_it_is_served(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search keeps the items a filter on a hidden field selects, which would
    confirm the value, or refuses a count of the field, a filter where the caller reads
    the class, or one in a namespace that hides nothing."""

    async def declared(org: str, namespaces: Any, **_: Any) -> dict[str, DeclaredField]:
        return COUNTED

    monkeypatch.setattr(facet_reads, "declared", declared)
    with pytest.raises(AuthInsufficientError) as refused:
        await facet_reads.resolve(ORG, ["sales", "support"], {"customer": "ACME-7"}, None, None)
    assert refused.value.extra == {"reason": "field_class_not_granted", "field": "customer"}
    assert "customer_id" in refused.value.message and "support" in refused.value.message
    assert "ACME-7" not in refused.value.message
    ask = await facet_reads.resolve(ORG, ["support"], {"component": "A"}, ["customer"], None)
    assert ask.count_fields == ("customer",) and [f.field for f in ask.filters] == ["component"]
    await facet_reads.resolve(ORG, ["sales"], {"customer": "ACME-7"}, None, None)
    # A source filter keeps the items of the namespaces its sources are registered in.
    await facet_reads.resolve(
        ORG, ["sales", "support"], {"customer": "ACME-7"}, None, None, sources={("sales", "crm")}
    )
    with pytest.raises(AuthInsufficientError):
        await facet_reads.resolve(
            ORG,
            ["sales", "support"],
            {"customer": "ACME-7"},
            None,
            None,
            sources={("sales", "crm"), ("support", "tickets")},
        )
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await facet_reads.resolve(ORG, ["support"], {"customer": "ACME-7"}, None, None)


async def test_the_source_list_marks_a_declared_field_hidden_from_the_caller(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.source.list` does not mark a declared field whose class the
    caller lacks in the namespace, so a client offers a filter the search refuses, marks
    one the caller reads, or answers declared fields whose masking could not be read."""

    async def declared(org: str, namespaces: Any, **_: Any) -> dict[str, DeclaredField]:
        return COUNTED

    async def unread(org: str, storage: Any) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(facet_reads, "declared", declared)
    marked = [(f.field, f.masked) for f in await sources._facet_fields(ORG, "support") or ()]
    assert marked == [("component", False), ("customer", True)]
    assert not any(f.masked for f in await sources._facet_fields(ORG, "sales") or ())
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    assert not any(f.masked for f in await sources._facet_fields(ORG, "support") or ())
    monkeypatch.setattr(field_masking, "masking_for", unread)
    assert await sources._facet_fields(ORG, "support") is None


async def test_facet_counts_group_a_hidden_field_under_masked_where_it_is_stored(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counts statement is not told which (storage namespace, field) pairs
    to count under MASKED, a mirror's copy among them, or the masking goes uncounted."""
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    sent: list[list[tuple[str, str]]] = []

    async def count_set(q: Any, plan: Any) -> facet_reads.CountSet:
        return facet_reads.CountSet(["x"], {}, (mirror,), None)

    async def counts(*_: Any, masked: Any = (), **__: Any) -> list[dict[str, Any]]:
        sent.append(list(masked))
        return [
            {"part": "v", "field": "customer", "value": MASKED, "n": 2, "pairs": 2,
             "distinct_values": 1, "f": 2},
            {"part": "t", "field": "", "value": "", "n": 3, "pairs": 0, "distinct_values": 0,
             "f": 0},
        ]  # fmt: skip

    monkeypatch.setattr(facet_reads, "count_set", count_set)
    monkeypatch.setattr(document_facets, "counts", counts)
    q = HybridSearchQuery(
        org=ORG, namespaces=("sales", "support"), embedding_model="m", query_vec=[], top_k=1
    )
    ask = facet_reads.FacetAsk(count_fields=("customer", "component"), count_values=5)
    got = await facet_reads.counts(q, ask, None)
    assert sent == [[(mirror, "customer"), ("support", "customer")]]
    assert got.counts["customer"].values[0].value == MASKED
    assert world.counted == [("customer_id", "aggregate", 1)]  # once per statement
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await facet_reads.counts(q, ask, None)
    assert sent[1] == [] and len(world.counted) == 1


# --------------------------------------------------------------------------- declarations


async def test_a_rule_giving_a_field_another_class_in_the_namespace_is_refused(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule that gives a field a second class in the namespace is stored, when
    the source that holds the first may not change it, or when a refusal names a rule of a
    removed source, which keeps its class, without saying so and how to replace it."""
    live = ["tickets"]

    async def declarations(org: str, **_: Any) -> list[Declaration]:
        return DECLARED

    async def active_names_in(org: str, namespaces: list[str], **_: Any) -> list[str]:
        assert namespaces == ["support"]
        return live

    monkeypatch.setattr(store, "declarations", declarations)
    monkeypatch.setattr(sources_store, "active_names_in", active_names_in)
    adding = [Declaration("support", "customer", "contact", "facet:crm/c")]
    with pytest.raises(ValidationError) as refused:
        await field_masking.check_declarations(ORG, adding, replacing="facet:crm/")
    assert refused.value.extra["reason"] == "field_class_conflict"
    assert refused.value.extra["classes"] == ["contact", "customer_id"]
    assert refused.value.message.endswith("or change facet:tickets/customer first.")
    live.clear()
    with pytest.raises(ValidationError) as removed:
        await field_masking.check_declarations(ORG, adding, replacing="facet:crm/")
    assert "facet:tickets/customer, a rule of the removed source 'tickets'" in (
        removed.value.message
    )
    assert removed.value.message.endswith(
        "or add a source named 'tickets' again: its first profile replaces the rules the "
        "removed one left."
    )
    # The source that holds the first declaration may change it.
    await field_masking.check_declarations(ORG, adding, replacing="facet:tickets/")


# --------------------------------------------------------------------------- every field

VALUE = "ACME-7"
SAID = f"{VALUE} said so"


def _filled[M: BaseModel](kind: type[M], path: tuple[type, ...] = ()) -> M:
    """`kind` built unchecked with every string, at any depth, reading SAID, and every
    nested model naming the item ("support", "t/1"), so each content field the census
    knows holds the item's value."""
    fields = {}
    for name, info in kind.model_fields.items():
        if name == "namespace":
            fields[name] = "support"
        elif name in ("source_uri", "address"):
            fields[name] = "t/1"
        else:
            fields[name] = _sample(info.annotation, (*path, kind))
    return kind.model_construct(**fields)


def _sample(t: Any, path: tuple[type, ...]) -> Any:
    origin, args = typing.get_origin(t), typing.get_args(t)
    if origin is typing.Annotated:
        return _sample(args[0], path)
    if origin in (types.UnionType, typing.Union):
        options = [a for a in args if a is not type(None)]
        found = [s for a in options if (s := _sample(a, path)) is not None]
        return next(
            (s for s in found if not isinstance(s, int | float)), found[0] if found else None
        )
    if origin is typing.Literal:
        return args[0]
    if origin in (list, set, frozenset, tuple, Sequence):
        if origin is tuple and args and args[-1] is not Ellipsis:
            return tuple(_sample(a, path) for a in args)
        item = _sample(args[0], path) if args else SAID
        return [] if item is None else [item]
    if origin in (dict, Mapping):
        return {"note": _sample(args[1], path) if args else SAID}
    if isinstance(t, type) and issubclass(t, BaseModel):
        return None if t in path else _filled(t, path)
    if t is str or t is Any or t is object:
        return SAID
    if t is bool:
        return False
    if t in (int, float):
        return 0
    if t is datetime:
        return datetime(2030, 1, 2, tzinfo=UTC)
    if isinstance(t, typing.TypeAliasType):
        return _sample(t.__value__, path)
    return None


def _unmasked(m: Any, at: str = "") -> list[str]:
    """Where a content field of `m`, at any depth, still holds VALUE."""
    out: list[str] = []
    if isinstance(m, BaseModel):
        kind = type(m)
        text = content_names(kind) | field_masking._ITEM_TEXT.get(kind, frozenset())
        for name in kind.model_fields:
            v = getattr(m, name, None)
            if name in text:
                out += [f"{at}.{name}" for s in _strings(v) if VALUE.lower() in s.lower()]
            out += _unmasked(v, f"{at}.{name}")
    elif isinstance(m, list | tuple):
        for i, v in enumerate(m):
            out += _unmasked(v, f"{at}[{i}]")
    elif isinstance(m, dict):
        for k, v in m.items():
            out += _unmasked(v, f"{at}[{k}]")
    return out


def _strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, list | tuple):
        return [s for x in v for s in _strings(x)]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    return []


@pytest.mark.parametrize(
    "kind",
    [KnowledgeGetOutput, _SearchHit, _KnowledgeListEntry, GrepLine, KnowledgeOutlineOutput],
)
async def test_every_content_field_an_answer_serves_is_masked(
    world: ClassedWorld, kind: type[BaseModel]
) -> None:
    world.value("t/1", VALUE)
    answer = _filled(kind)
    assert _unmasked(answer)  # the sample reaches content fields
    if isinstance(answer, KnowledgeGetOutput):
        await field_masking.mask_document(ORG, answer, ("support", "t/1"))
    elif isinstance(answer, _SearchHit):
        await field_masking.mask_search_hits(ORG, [answer])
    elif isinstance(answer, _KnowledgeListEntry):
        await field_masking.mask_list_rows(ORG, [answer])
    elif isinstance(answer, GrepLine):
        await field_masking.mask_grep_lines(ORG, [answer])
    else:
        assert isinstance(answer, KnowledgeOutlineOutput)
        await field_masking.mask_outline(ORG, answer, ("support", "t/1"))
    assert _unmasked(answer) == []


async def test_a_linked_node_is_masked_by_its_own_items_values(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    world.value("t/2", "ACME-9")
    seed = GraphNode(address="t/1", title=f"{VALUE} escalation", kind="doc", state="live", hop=0)
    seed._stored_at = ("support", "t/1")
    linked = GraphNode(address="t/2", title="ACME-9 and ACME-7", kind="doc", state="live", hop=1)
    linked._stored_at = ("support", "t/2")
    out = _fetched("Ticket text.")
    out.graph = Graph(nodes=[seed, linked], edges=[])
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.graph is not None
    masked_seed, masked_linked = out.graph.nodes
    assert masked_seed.title == f"{MASKED} escalation"
    # Each node by its own item's values: ACME-7 is no value of t/2.
    assert masked_linked.title == f"{MASKED} and ACME-7"
    assert seed.title == f"{VALUE} escalation"  # a copy: a cache may share the node


async def test_the_graph_of_several_documents_masks_each_node_and_edge_by_its_own_item(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    world.value("t/2", "ACME-9")
    one = GraphNode(address="t/1", title=f"{VALUE} escalation", kind="doc", state="live", hop=0)
    one._stored_at = ("support", "t/1")
    two = GraphNode(address="t/2", title="ACME-9 and ACME-7", kind="doc", state="live", hop=0)
    two._stored_at = ("support", "t/2")
    edge = GraphEdge(
        from_="t/2",
        to="t/1",
        relation="mentions",
        direction="out",
        authority="strong",
        basis="stated",
        asserters=["stated:text"],
        attributes={"note": "ACME-9 and ACME-7"},
        hop=1,
    )
    out = KnowledgeGetOutput(found=True, source_uri="")
    out.graph = Graph(nodes=[one, two], edges=[edge])
    await field_masking.mask_graph(ORG, out)
    assert out.graph is not None
    assert [n.title for n in out.graph.nodes] == [f"{MASKED} escalation", f"{MASKED} and ACME-7"]
    # An edge by the item it is from: ACME-7 is no value of t/2.
    assert out.graph.edges[0].attributes == {"note": f"{MASKED} and ACME-7"}
    assert one.title == f"{VALUE} escalation"  # a copy: a cache may share the node


def _derived_edge(to: str, values: list[str], end: tuple[str, str] | None) -> GraphEdge:
    edge = GraphEdge(
        from_="c/1",
        to=to,
        relation="fix_lines",
        direction="out",
        authority="strong",
        basis="inferred",
        asserters=[],
        hop=1,
        derived=True,
        via=[],
        projected={"customer": values},
    )
    edge._projected_from = end
    return edge


def _derived_graph(*edges: GraphEdge) -> KnowledgeGetOutput:
    """An answer read in `eng` whose derived links reach `ops/i/9` and `eng/c/2`."""
    nodes = []
    for ns, uri in (("eng", "c/1"), ("ops", "i/9"), ("eng", "c/2")):
        node = GraphNode(address=uri, namespace=ns, title="Item", kind="doc", state="live", hop=0)
        node._stored_at = (ns, uri)
        nodes.append(node)
    out = KnowledgeGetOutput(found=True, source_uri="c/1", namespace="eng", content="Change.")
    out.graph = Graph(nodes=nodes, edges=list(edges))
    return out


@pytest.mark.parametrize("several", [False, True], ids=["fetch", "several_documents"])
async def test_a_derived_links_projected_values_are_masked_by_the_end_they_were_read_from(
    world: ClassedWorld, several: bool
) -> None:
    """The path starts in `eng`, which classes nothing, and ends in `ops`, which classes
    `customer`: the end's values read masked there, and the values of an end in `eng`
    read as stored, whichever item the edge is from."""
    world.declared = [Declaration("ops", "customer", "customer_id", "facet:incidents/customer")]
    world.value("i/9", VALUE, ns="ops")
    out = _derived_graph(
        _derived_edge("i/9", [VALUE], ("ops", "i/9")),
        _derived_edge("c/2", ["ACME-1"], ("eng", "c/2")),
    )
    if several:
        await field_masking.mask_graph(ORG, out)
    else:
        await field_masking.mask_document(ORG, out, ("eng", "c/1"))
    assert out.graph is not None
    assert [e.projected for e in out.graph.edges] == [
        {"customer": [MASKED]},
        {"customer": ["ACME-1"]},
    ]


@pytest.mark.parametrize("several", [False, True], ids=["fetch", "several_documents"])
async def test_a_derived_links_projected_values_from_an_unknown_end_are_withheld(
    world: ClassedWorld, several: bool
) -> None:
    world.declared = [Declaration("ops", "customer", "customer_id", "facet:incidents/customer")]
    world.value("i/9", VALUE, ns="ops")
    out = _derived_graph(_derived_edge("i/9", [VALUE], None))
    if several:
        await field_masking.mask_graph(ORG, out)
    else:
        await field_masking.mask_document(ORG, out, ("eng", "c/1"))
    assert out.graph is not None and out.graph.edges[0].projected is None


async def test_the_drafts_of_an_address_that_holds_no_document_are_masked(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    out = KnowledgeGetOutput(found=False, source_uri="t/1")
    out.drafts = [_draft(f"{VALUE} follow-up", f"Call {VALUE} back.")]
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.drafts is not None
    (d,) = out.drafts
    assert (d.title, d.content) == (f"{MASKED} follow-up", f"Call {MASKED} back.")
    assert d.content_sha256 == ""  # a hash of the masked text would confirm a guess


async def test_a_model_naming_a_mirrored_copys_address_is_masked_by_the_copys_values(
    world: ClassedWorld,
) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    world.value("t/1#src", VALUE, ns=mirror)
    out = _fetched("Ticket text.")
    out.namespace = "support"
    seed = GraphNode(
        address="t/1",
        namespace="support",
        title=f"{VALUE} escalation",
        kind="doc",
        state="live",
        hop=0,
    )
    out.graph = Graph(nodes=[seed], edges=[])
    await field_masking.mask_document(ORG, out, (mirror, "t/1#src"))
    assert out.graph is not None and out.graph.nodes[0].title == f"{MASKED} escalation"


async def test_every_draft_of_an_item_that_holds_a_value_drops_its_hash(
    world: ClassedWorld,
) -> None:
    """One draft is served with its text by `draft_id` and in `drafts` without it: a hash
    kept on either would confirm a value guessed into the masked text."""
    world.value("t/1", VALUE)
    out = _fetched("Ticket text.")
    out.draft = _draft("Draft", "Nothing classed.")
    out.drafts = [_draft("Draft", "")]
    shared = out.drafts[0]
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.draft is not None and out.draft.content_sha256 == ""
    assert [d.content_sha256 for d in out.drafts] == [""]
    assert shared.content_sha256 == "1" * 64  # a copy: a cache may share the draft


async def test_a_draft_of_an_item_that_holds_no_value_keeps_its_hash(world: ClassedWorld) -> None:
    out = _fetched("Ticket text.")
    out.draft = _draft("Draft", "Nothing classed.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.facets == {"customer": [MASKED], "priority": ["high"]}
    assert out.draft is not None and out.draft.content_sha256 == "1" * 64


async def test_a_fetch_whose_title_alone_holds_a_value_drops_the_text_digest(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    out = _fetched("Ticket text.")
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.content == "Ticket text." and out.title == f"{MASKED} escalation"
    assert out.content_sha256 is None


async def test_a_fetch_moves_a_kept_facets_text_span_into_the_masked_text(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    text = "For ACME-7: priority high."
    out = _fetched(text)
    out.facet_explain = [
        KnowledgeFacetExplain(
            field="priority",
            value="high",
            type="enum",
            rule_id="p",
            input="text",
            span=(text.index("high"), text.index("high") + 4),
        )
    ]
    await field_masking.mask_document(ORG, out, ("support", "t/1"))
    assert out.facet_explain is not None and out.content is not None
    (e,) = out.facet_explain
    assert e.span is not None and out.content[e.span[0] : e.span[1]] == "high"


async def test_a_search_hit_whose_item_may_be_masked_serves_no_text_range(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    hit = _hit("A chunk with nothing classed.", text_range=TextRange(char_start=40, char_end=69))
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.text_range is None
    placed = TextRange(char_start=0, char_end=8)
    plain = _hit("A chunk.", ns="sales", uri="s/1", text_range=placed)
    await field_masking.mask_search_hits(ORG, [plain])
    assert plain.text_range == placed


async def test_a_span_outside_the_chunk_is_counted_once(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    hit = _hit(f"Order for {VALUE} shipped", span=f"for {VALUE}", span_start=0, span_end=3)
    await field_masking.mask_search_hits(ORG, [hit])
    assert hit.span == f"for {MASKED}"
    assert hit.content[hit.span_start : hit.span_end] == hit.span
    assert world.counted == [("customer_id", "search", 1)]


async def test_a_grep_line_and_its_context_are_masked(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    line = GrepLine(
        namespace="support",
        source_uri="t/1",
        line=2,
        text=f"Customer {VALUE}",
        context_before=[f"{VALUE} called"],
        context_after=["Nothing here"],
    )
    await field_masking.mask_grep_lines(ORG, [line])
    assert line.text == f"Customer {MASKED}" and line.context_before == [f"{MASKED} called"]
    assert line.context_after == ["Nothing here"]
    assert world.counted == [("customer_id", "grep", 2)]


async def test_a_grep_line_cut_around_its_match_masks_the_value_the_cut_splits(
    world: ClassedWorld,
) -> None:
    """A line past LINE_CHARS_MAX is served cut, with CUT on each cut side: a value the
    cut splits is masked in part past the mark, and an uncut line's ends are whole."""
    world.value("t/1", "alice@example.com")
    world.value("t/1", "ACME-7")
    kept = "x" * (LINE_CHARS_MAX - len("ice@example.com, ") - len(", ACM"))
    line = GrepLine(
        namespace="support",
        source_uri="t/1",
        line=1,
        text=f"{CUT}ice@example.com, {kept}, ACM{CUT}",
        context_before=["ACM is a word here"],
    )
    await field_masking.mask_grep_lines(ORG, [line])
    assert line.text == f"{CUT}{MASKED}, {kept}, {MASKED}{CUT}"
    assert line.context_before == ["ACM is a word here"]


async def test_an_outline_masks_its_title_and_section_text(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    out = KnowledgeOutlineOutput(
        found=True,
        source_uri="t/1",
        title=f"{VALUE} runbook",
        section_content=f"Call {VALUE} first.",
    )
    await field_masking.mask_outline(ORG, out, ("support", "t/1"))
    assert (out.title, out.section_content) == (f"{MASKED} runbook", f"Call {MASKED} first.")


async def test_a_download_masks_the_text_and_refuses_an_original_with_a_value(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    item = await field_masking.item_masking(ORG, ("support", "t/1"))
    assert item is not None and item.value_classes == {"customer_id"}
    assert item.text(f"Call {VALUE}") == f"Call {MASKED}"
    refused = field_masking.original_refused(item)
    assert refused.status_code == 403 and refused.extra["reason"] == "field_class_not_granted"
    assert '"customer_id"' in refused.message
    # An item that holds no value under a hidden name serves its original.
    clean = await field_masking.item_masking(ORG, ("support", "t/2"))
    assert clean is not None and not clean.value_classes
    world.held["support"] = EVERY
    assert await field_masking.item_masking(ORG, ("support", "t/1")) is None


async def test_texts_kept_unmasked_are_masked_as_new_lists(world: ClassedWorld) -> None:
    world.value("t/1", VALUE)
    kept = [f"{VALUE} notes", "Plain"]
    (masked, other) = await field_masking.mask_texts(
        ORG, [(("support", "t/1"), kept), (("sales", "s/1"), ["ACME-7"])], "list"
    )
    assert masked == [f"{MASKED} notes", "Plain"] and other == ["ACME-7"]
    assert kept == [f"{VALUE} notes", "Plain"]
    assert world.counted == [("customer_id", "list", 1)]


async def test_a_live_run_whose_masking_cannot_be_read_serves_no_rows(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(field_masking, "mask_live_results", down)
    rows = (("ACME-7",),)
    table = ResultTable(
        columns=(("customer", "String"),),
        rows=rows,
        total=1,
        total_exact=True,
        rows_sha256=rows_sha256(rows),
    )
    leg = SimpleNamespace(registration=SimpleNamespace(org=ORG))
    empty = dataclasses.replace(_leg(table), id="l2", table=None, rows=0)
    (refused, kept) = await broker._masked([leg, leg], [_leg(table), empty])  # type: ignore[list-item]
    assert (refused.state, refused.reason, refused.retry_after_s) == (
        "unavailable",
        "reach_unverified",
        5.0,
    )
    assert refused.table is None and refused.rows == 0
    assert kept is empty


# Every knowledge op a viewer or a writer calls that returns content either masks, refuses
# where a class is hidden from the caller, or is named in the limits; so does each op of
# another plane that serves knowledge items: the analysis of the documents table and of
# document sets, and a file read's documents part.
KNOWLEDGE_READS_ELSEWHERE = {"insights.query", "memory.for_file"}
MASKING_OPS = {
    "memory.for_file",
    "knowledge.search",
    "knowledge.get",
    "knowledge.list",
    "knowledge.grep",
    "knowledge.outline",
    "knowledge.source.live",
    "knowledge.synthesize",
    "knowledge.ingest_status",
    "knowledge.dataset_get",
    "knowledge.dataset_approve",
    "knowledge.covering",
    "knowledge.citations.check",
    "knowledge.update_metadata",
    "knowledge.draft_decide",
    *(f"knowledge.corrections.{verb}" for verb in ("open", "get", "cancel", "checkpoint", "close")),
}
# Each read that refuses, with the arguments its input needs beside org and namespace.
# `knowledge.query` first reads which of its items the caller reads (`_live_items`).
REFUSING_READS: dict[str, dict[str, Any]] = {
    "knowledge.inspect": {},
    "knowledge.dedup_list": {},
    "knowledge.links.audit": {"action": "sample", "source": "tickets", "extractor": "ticket_refs"},
    "knowledge.source.inspect": {"name": "tickets"},
    "knowledge.source.held": {"name": "tickets"},
    "knowledge.query": {"datasets": [{"source_uri": "t/1", "dataset_id": "d1"}]},
    "insights.query": {"sql": "SELECT title FROM documents"},
}


def test_every_knowledge_op_below_admin_masks_refuses_or_is_named_as_a_limit() -> None:
    """Every knowledge op a viewer or a writer calls that returns content, a read or a
    write, audited or not, and each op of another plane that serves knowledge items,
    masks, refuses (`test_a_read_that_cannot_mask_refuses_where_a_class_is_hidden`) or is
    named in the limits operators restrict a namespace by: a namespace admin reads every
    class."""
    doc = (Path(__file__).resolve().parents[2] / "docs/architecture/sharing.md").read_text()
    limits = doc[doc.index("Limits, each served as it stands:") :]
    limits = limits[: limits.index("\n#")]
    unnamed = [
        op.name
        for op in ALL_OPERATIONS
        if (op.name.startswith("knowledge.") or op.name in KNOWLEDGE_READS_ELSEWHERE)
        and op.required_role <= Role.WRITER
        and op.returns_content
        and op.name not in MASKING_OPS | REFUSING_READS.keys()
        and f"`{op.name}`" not in limits
    ]
    assert unnamed == []


def _live_items(
    monkeypatch: pytest.MonkeyPatch, *, absent: Sequence[str] = (), hidden: Sequence[str] = ()
) -> None:
    """The namespace's documents as `knowledge.query` reads them before any dataset row,
    `absent` holding none live and `hidden` left out by the label condition; a dataset row
    read fails the test."""

    async def served(_org: str, _ns: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    async def live_versions(_org: str, _ns: str, uris: Any, **_: Any) -> dict[str, int]:
        return {u: 1 for u in uris if u not in absent}

    async def label_hidden(_org: str, _ns: str, uris: Any, **_: Any) -> set[str]:
        return set(uris) & set(hidden)

    async def at_version(*_: Any, **__: Any) -> Any:
        raise AssertionError("a dataset row was read")

    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(documents_store, "live_versions", live_versions)
    monkeypatch.setattr(documents_store, "label_hidden", label_hidden)
    monkeypatch.setattr(datasets_store, "at_version", at_version)


@pytest.mark.parametrize("op", sorted(REFUSING_READS))
async def test_a_read_that_cannot_mask_refuses_where_a_class_is_hidden(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Refused before any read of the items' text or rows, none of which the test stubs.
    Each is called as a person over HTTP, which a sample of the links audit needs."""
    _live_items(monkeypatch)
    world.value("t/1", VALUE)
    (declared,) = [o for o in ALL_OPERATIONS if o.name == op]
    body = declared.input_model.model_validate(
        {"org": ORG, "namespace": "support", **REFUSING_READS[op]}
    )
    person = principal(
        "admin", org=ORG, namespaces=("support",), subject="ci", service_account=False
    )
    with acting_as(person), over_http(), pytest.raises(AuthInsufficientError) as refused:
        await declared.handler(body)
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert "customer_id" in refused.value.message


async def test_a_caller_who_reads_the_class_or_an_item_with_no_value_is_not_refused(
    world: ClassedWorld,
) -> None:
    world.value("t/1", VALUE)
    await field_masking.refuse_classed_items(ORG, [("support", "t/2")], "knowledge.query")
    await field_masking.refuse_hidden(ORG, ["sales"], "knowledge.inspect")
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    await field_masking.refuse_classed_items(ORG, [("support", "t/1")], "knowledge.query")


async def test_each_field_class_refusal_names_the_grants_that_may_lack_the_class(
    world: ClassedWorld,
) -> None:
    """Fails when a `field_class_not_granted` refusal says the caller's grant lacks the
    class, or names a value: a request reads a class only where each of its parties does,
    so each of the four names the grants that may lack it and not which one does."""
    world.value("t/1", VALUE)
    with pytest.raises(AuthInsufficientError) as hidden:
        await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    masking = await field_masking.masking_for(ORG, ["support"])
    with pytest.raises(AuthInsufficientError) as filtered:
        field_masking.refuse_hidden_filters(
            masking, [FacetPredicate(field="customer", values=(VALUE,))]
        )
    with pytest.raises(AuthInsufficientError) as computed:
        await field_masking.refuse_classed_items(ORG, [("support", "t/1")], "knowledge.query")
    item = await field_masking.item_masking(ORG, ("support", "t/1"))
    assert item is not None
    refusals = [hidden.value, filtered.value, computed.value, field_masking.original_refused(item)]
    grants = (
        "yours",
        "a bot or trusted caller the request runs through",
        "the audience it reads for",
    )
    for refused in refusals:
        assert refused.status_code == 403
        assert field_masking._GRANT_STEP in refused.message and "customer_id" in refused.message
        assert all(w in refused.message for w in grants)
        assert not any(w in refused.message for w in ("your access", "your grant", VALUE))
    assert [r.extra for r in refusals] == [
        {"reason": "field_class_not_granted"},
        {"reason": "field_class_not_granted", "field": "customer"},
        {"reason": "field_class_not_granted"},
        {"reason": "field_class_not_granted"},
    ]


async def test_a_read_that_masks_nothing_refuses_an_admin_whose_audience_lacks_a_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read that masks nothing serves an admin of the namespace a request
    narrowed to a group whose grants do not list a declared class, or refuses the admin's
    request for itself. `field_access.held` is the real one here: the gate admits the
    caller as admin, and the grants of the group's principals list no class."""

    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build(DECLARED)

    async def admitted(org: str, namespace: str, role: Role) -> bool:
        return True

    async def granted_classes(org: str, subjects: Any, namespace: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(field_masking, "org_classes", org_classes)
    monkeypatch.setattr(authz, "row_reach", admitted)
    monkeypatch.setattr(sharing, "granted_classes", granted_classes)
    group = reach.Reach(ORG, audience=reach.Audience("group", "g", "group:g"))
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
        with reach.bound(group), pytest.raises(AuthInsufficientError) as refused:
            await field_masking.refuse_hidden(ORG, ["support"], "knowledge.inspect")
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert "customer_id" in refused.value.message


async def test_an_analysis_is_refused_only_where_its_rows_can_serve_a_documents_title(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an analysis that names document sets, or whose statement spells the
    documents table, runs for a caller a class is hidden from, whose rows would serve the
    titles and tags unmasked; or when a statement over other tables, or a caller who reads
    the class, is refused."""
    ran: list[str] = []

    async def run(input: InsightsQueryInput) -> Any:
        ran.append(input.sql)

    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    monkeypatch.setattr(analysis, "_ready", True)
    monkeypatch.setattr(analysis, "_running", {})
    monkeypatch.setattr(analysis, "_run", run)
    sets = InsightsQueryInput(
        org=ORG, namespace="support", sql="SELECT title FROM docs_x", doc_sets={"x": DocSetSpec()}
    )
    with pytest.raises(AuthInsufficientError) as refused:
        await analysis.handle_insights_query(sets)
    assert refused.value.extra["reason"] == "field_class_not_granted"
    assert "doc_sets" in refused.value.message and ran == []
    # A Unicode quote opens a literal to ClickHouse, not to a scan of ASCII quotes, so
    # `--` inside one starts no comment: the statement reads every title.
    quoted = "SELECT \u2018--\u2019 AS x, title FROM documents"
    with pytest.raises(AuthInsufficientError):
        await analysis.handle_insights_query(
            InsightsQueryInput(org=ORG, namespace="support", sql=quoted)
        )
    other = "SELECT count() FROM memory WHERE namespace = 'support'"
    await analysis.handle_insights_query(
        InsightsQueryInput(org=ORG, namespace="support", sql=other)
    )
    world.held["support"] = Held(False, frozenset({"customer_id"}))
    await analysis.handle_insights_query(sets)
    assert ran == [other, sets.sql]


@pytest.mark.parametrize("unread", [{"absent": ["t/1"]}, {"hidden": ["t/1"]}])
async def test_a_query_over_an_item_the_caller_cannot_read_answers_it_absent(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch, unread: dict[str, list[str]]
) -> None:
    """Fails when a query that names a deleted document, or one the label condition hides,
    is refused for a value it held, which confirms the document exists and holds one."""
    _live_items(monkeypatch, **unread)
    world.value("t/1", VALUE)
    body = {"org": ORG, "namespace": "support", **REFUSING_READS["knowledge.query"]}
    (declared,) = [o for o in ALL_OPERATIONS if o.name == "knowledge.query"]
    with pytest.raises(NotFoundError):
        await declared.handler(declared.input_model.model_validate(body))


async def test_a_synthesis_is_refused_over_the_datasets_it_resolves_before_a_model(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a model reads the schema of a dataset whose item holds a value, or when
    a dataset the caller cannot read is refused for its value instead of not found."""
    world.value("t/1", VALUE)
    world.value("t/2", VALUE)

    async def dataset_get(input: KnowledgeDatasetGetInput) -> KnowledgeDatasetGetOutput:
        if input.source_uri == "t/2":  # a document the caller cannot read
            return KnowledgeDatasetGetOutput(found=False)
        found = DatasetOut(
            dataset_id="d1",
            source_uri="t/1",
            name="orders",
            revision=1,
            snapshot_id="s1",
            schema_state="approved",
            columns=[],
            row_count=2,
        )
        return KnowledgeDatasetGetOutput(found=True, revision=1, datasets=[found])

    monkeypatch.setattr(synthesize, "handle_knowledge_dataset_get", dataset_get)

    def body(uri: str) -> KnowledgeSynthesizeInput:
        return KnowledgeSynthesizeInput.model_validate(
            {
                "org": ORG,
                "namespace": "support",
                "task": "How many tickets?",
                "datasets": [{"source_uri": uri, "dataset_id": "d1"}],
            }
        )

    with pytest.raises(AuthInsufficientError) as refused:  # no model: `llm` is None
        await synthesize._calculate(body("t/1"), llm=None, model="")
    assert refused.value.extra["reason"] == "field_class_not_granted"
    with pytest.raises(NotFoundError):
        await synthesize._calculate(body("t/2"), llm=None, model="")


async def test_an_ingest_status_masks_the_files_name_under_its_item(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.value("t/1", VALUE)

    async def job(*_: Any) -> dict[str, Any]:
        return {"ingestion_id": "j"}

    async def not_cancelled(*_: Any) -> bool:
        return False

    monkeypatch.setattr(ingest_jobs, "get", job)
    monkeypatch.setattr(ingest_jobs, "cancel_requested", not_cancelled)
    monkeypatch.setattr(
        ingest,
        "_status",
        lambda *_: KnowledgeIngestStatusOutput(
            found=True, ingestion_id="j", source_uri="t/1", filename=f"{VALUE} export.csv"
        ),
    )
    out = await ingest.handle_knowledge_ingest_status(
        KnowledgeIngestStatusInput(
            org=ORG, namespace="support", ingestion_id="00000000-0000-4000-8000-000000000001"
        )
    )
    assert out.filename == f"{MASKED} export.csv"
    assert world.counted == [("customer_id", "ingest_status", 1)]


async def test_a_datasets_rows_are_masked_under_the_document_that_holds_them(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.value("t/1", VALUE)
    dataset = DatasetOut(
        dataset_id="d1",
        source_uri="t/1",
        name="orders",
        sheet=f"{VALUE} orders",
        revision=1,
        snapshot_id="s1",
        schema_state="approved",
        columns=[],
        row_count=2,
        rows=[{"customer": "ACME-9", "note": f"for {VALUE}"}, {"total": 3}],
    )

    async def no(*_: Any, **__: Any) -> bool:
        return False

    async def yes(*_: Any, **__: Any) -> bool:
        return True

    async def doc(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(version=1, revision=1)

    async def at_version(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"dataset_id": "d1"}]

    async def samples(*_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(copy_freshness, "hidden", no)
    monkeypatch.setattr(label_scope, "admits_row", yes)
    monkeypatch.setattr(documents_store, "get_one", doc)
    monkeypatch.setattr(datasets_store, "at_version", at_version)
    monkeypatch.setattr(datasets, "_samples", samples)
    monkeypatch.setattr(datasets, "_out", lambda *_: dataset)
    out = await datasets.handle_knowledge_dataset_get(
        KnowledgeDatasetGetInput(org=ORG, namespace="support", source_uri="t/1")
    )
    (got,) = out.datasets
    assert got.sheet == f"{MASKED} orders"
    assert got.rows == [{"customer": MASKED, "note": f"for {MASKED}"}, {"total": 3}]


async def test_a_found_citations_discussion_is_masked_under_the_item_that_stores_it(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.value("t/1", "Jane Doe")
    found = CitationAnswer(
        verdict="found",
        discussion=DiscussionHit(
            kind="meeting",
            time_precision="turn",
            title="Call with Jane Doe",
            turns=[Turn(turn_id=1, speaker="Jane Doe", char_start=0, char_end=8)],
            speakers=["Jane Doe"],
        ),
    )
    found._cited = _cited_span("t/1")
    output = KnowledgeCitationsCheckOutput(
        citations=[found, CitationAnswer(verdict="unchecked", reason="missing")],
        verdict_counts={},
        note="",
    )

    async def checked(*_: Any, **__: Any) -> KnowledgeCitationsCheckOutput:
        return output

    async def attached(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(citations, "check_citations", checked)
    monkeypatch.setattr(discussion_hits, "attach_discussion", attached)
    out = await citations.handle_knowledge_citations_check(
        KnowledgeCitationsCheckInput.model_construct(
            org=ORG, namespace="support", citations=[], include_turns=True
        )
    )
    discussion = out.citations[0].discussion
    assert discussion is not None
    assert (discussion.title, discussion.speakers) == (f"Call with {MASKED}", [MASKED])
    assert [t.speaker for t in discussion.turns] == [MASKED]


async def test_live_legs_of_one_namespace_read_its_masking_once(
    world: ClassedWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[tuple[str, list[str]]] = []
    masking_for = field_masking.masking_for

    async def counted(org: str, storage: Any) -> Any:
        read.append((org, list(storage)))
        return await masking_for(org, storage)

    monkeypatch.setattr(field_masking, "masking_for", counted)
    rows = (("ACME-7",),)
    table = ResultTable(
        columns=(("customer", "String"),),
        rows=rows,
        total=1,
        total_exact=True,
        rows_sha256=rows_sha256(rows),
    )
    legs = [(ORG, _leg(table)), (ORG, dataclasses.replace(_leg(table), id="l2"))]
    out = await field_masking.mask_live_results(legs)
    assert [r.table.rows for r in out if r.table is not None] == [((MASKED,),)] * 2
    assert read == [(ORG, ["support"])]


# --------------------------------------------------------------------------- synthesis


def _cited_span(uri: str) -> CitedSpan:
    return CitedSpan(
        namespace="support",
        source_uri=uri,
        revision=0,
        doc_start=0,
        doc_end=8,
        narrow=None,
        base=0,
        limit=None,
        kind=None,
        title="",
        source_link=None,
        item_time=None,
        link_source=None,
    )


async def test_a_synthesis_masks_each_chunk_before_a_model_reads_it(world: ClassedWorld) -> None:
    mirror = "acl-0123456789abcdef01234567"
    world.owners[(ORG, mirror)] = "support"
    world.value("t/1", VALUE)
    world.value("t/2#src", "BETA-2", ns=mirror)
    chunks = [
        CorpusChunk("t/1", 0, f"Ticket for {VALUE}, then ACM"),
        CorpusChunk("t/2", 0, "BETA-2 waits", stored_at=(mirror, "t/2#src")),
        CorpusChunk("s/1", 0, f"{VALUE} in sales"),
    ]
    first, mirrored, plain = await synthesize._unclassed(ORG, "support", chunks)
    assert first.text == f"Ticket for {MASKED}, then {MASKED}"  # a chunk is cut on both sides
    assert mirrored.text == f"{MASKED} waits"
    assert plain is chunks[2]  # its item holds no value
    assert world.counted == [("customer_id", "synthesize", 2)]  # one per text masked


async def test_a_cited_chunk_is_masked_under_the_item_that_stores_it(world: ClassedWorld) -> None:
    world.value("t/1", "Jane Doe")
    cited = _CitedChunk(
        source_uri="t/1",
        chunk_idx=0,
        locator={"key": "Jane Doe"},
        discussion=DiscussionHit(
            kind="meeting",
            time_precision="turn",
            turns=[Turn(turn_id=1, speaker="Jane Doe", char_start=0, char_end=8)],
            speakers=["Jane Doe"],
        ),
    )
    cited._cited = _cited_span("t/1")
    await field_masking.mask_cited_chunks(ORG, [cited])
    assert cited.locator == {"key": MASKED}
    assert cited.discussion is not None and cited.discussion.speakers == [MASKED]
    assert [t.speaker for t in cited.discussion.turns] == [MASKED]
