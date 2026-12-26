"""A `search.query` ordered by date lists past its `top_k`: the knowledge section names
the page of its next documents, a version 4 list that holds the `knowledge.search`
cursor beside any refs a reply budget cut; its page serves those refs, then the
documents after the cursor, answers the facet counts of the whole filter set at its top
level, and says whether the listing changed since the first page."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import principal_of, set_current_auth
from server.auth.jwt import AuthInfo
from server.core.diagnostics import codes_only
from server.core.errors import (
    CursorFiltersChangedError,
    LimitExceededError,
    RateLimitedError,
    ValidationError,
)
from server.core.read_envelope import Applied, Coverage, LegCoverage, ReplyBudget, bind_budget
from server.knowledge.api.models_facets import FacetFieldCounts, FacetValueCount
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import facet_reads, parked_reads
from server.knowledge.app.knowledge_search import SearchRequest
from server.knowledge.app.repo_docs import RepoSearchRequest
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_candidates
from server.memory.api.models_loom_search import SearchInput, SearchOutput
from server.memory.app import search_pages
from server.memory.app.loom_search import fanout, handler, parked, plan
from server.memory.app.search_pages import PAGE_VERSION
from server.memory.domain.search_types import RecentNote
from server.observability import degradations
from server.operations.base import Role
from tests.unit._search_plan import plan_of

ORG, NS = "acme", "team"
LISTED = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
CURSOR = "cursor-after-page-one"


def _auth(subject: str = "alice") -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=(NS,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


@pytest.fixture(autouse=True)
def _caller() -> Any:
    set_current_auth(_auth())
    yield
    set_current_auth(None)


@pytest.fixture
def blobs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The lists parked, decoded, in place of the async insert."""
    stored: list[dict[str, Any]] = []

    async def store(ch: Any, **row: Any) -> str:
        stored.append({**row, "blob": json.loads(row["content"])})
        return search_pages.page_blob_key(row["content"])

    monkeypatch.setattr(search_pages, "store_page", store)
    monkeypatch.setattr(parked, "get_client", lambda: object())
    return stored


def _note(cursor: str | None = CURSOR, scope: str = "scope-1") -> RecentNote:
    args = {"org": ORG, "namespace": NS, "query": "", "kinds": ["wiki"], "top_k": 3}
    return RecentNote(cursor, scope, LISTED, args)


def _call(**fields: Any) -> SearchInput:
    return SearchInput(org=ORG, namespace=NS, query="", kinds=["wiki"], **fields)


def _document(ref: str, uri: str) -> dict[str, Any]:
    return {
        "ref": ref,
        "source_uri": uri,
        "chunk_idx": 0,
        "content": "the private text of the passage",
        "namespace": NS,
        "similarity": 0.0,
        "matched_by": [],
    }


async def test_a_listing_with_more_documents_names_the_page_of_the_next(
    blobs: list[dict[str, Any]],
) -> None:
    """Fails when a section whose listing continues names no page, the page is not a
    version 4 list holding the cursor, the scope's digest, when page one was read and the
    first call's arguments, or a listing at its end stores a list."""
    knowledge: dict[str, Any] = {"results": [_document("r1", "doc://a")]}
    await parked.continue_listing(_call(reply_chars=4000), knowledge, _note())
    [row] = blobs
    blob = row["blob"]
    assert (blob["v"], blob["op"]) == (parked.PAGE_VERSION_RECENT, "search.query")
    assert (blob["cursor"], blob["scope"], blob["refs"]) == (CURSOR, "scope-1", [])
    assert datetime.fromisoformat(blob["listed_at"]) == LISTED
    assert blob["args"]["kinds"] == ["wiki"] and blob["principal"] == principal_of(_auth())
    assert (row["org"], row["namespace"]) == (ORG, NS)
    cut = knowledge["cut"]
    assert cut["reason"] == "limit"
    assert cut["next"]["op"] == "search.query"
    handle = cut["next"]["arguments"]["page"]
    assert cut["next"]["arguments"] == {
        "page": handle,
        "org": ORG,
        "namespace": NS,
        "query": "",
        "reply_chars": 4000,
    }
    assert search_pages.parse_handle(handle) == (search_pages.page_blob_key(row["content"]), 0)
    # The call it names is one any build validates.
    SearchInput.model_validate(cut["next"]["arguments"])

    ended: dict[str, Any] = {"results": []}
    await parked.continue_listing(_call(), ended, _note(cursor=None))
    assert "cut" not in ended and len(blobs) == 1


def _listing_answer() -> SearchOutput:
    out = SearchOutput.model_validate(
        {
            "memory": {"results": []},
            "knowledge": {
                "results": [_document("r1", "doc://a"), _document("r2", "doc://b")],
                "cut": {"reason": "limit", "next": {"op": "search.query", "arguments": {}}},
            },
            "conversations": {"results": []},
        }
    )
    out._recent = _note()
    return out


async def test_a_cut_of_a_listing_parks_its_dropped_hits_beside_the_cursor(
    blobs: list[dict[str, Any]],
) -> None:
    """Fails when the parker of a listing asked with nothing dropped names a page (the
    answer names its own), or a cut parks the dropped document without the listing's
    cursor, so the reply would name two continuations or skip the hit."""
    answer = _listing_answer()
    call = _call(reply_chars=900)
    with parked.ref_book(), bind_budget(ReplyBudget(900, "call")):
        parked.note("knowledge", "r2", parked.chunk_ref(NS, "doc://b", 0, 4, 6, None))
        park = parked.parker("search.query")(answer, _auth(), call)
        assert await park([], 0) is None
        assert blobs == []
        next_call = await park([{"ref": "r2"}], 1)
    assert next_call is not None
    [row] = blobs
    blob = row["blob"]
    assert blob["v"] == parked.PAGE_VERSION_RECENT and blob["cursor"] == CURSOR
    [ref] = blob["refs"]
    assert (ref["section"], ref["uri"], ref["doc_version"]) == ("knowledge", "doc://b", 4)
    assert "private text" not in json.dumps(blob)
    assert (blob["kept"], blob["kept_chars"]) == (1, 900)


async def test_a_cut_of_a_listing_names_its_page_with_the_first_calls_expand(
    blobs: list[dict[str, Any]],
) -> None:
    """Fails when the page a reply budget parks from a listing's dropped hits is named
    without the `expand` the listing's first call sent (`_listing_next`): that page expands
    the documents it lists past the cursor under the stored `expand`, and its own reply
    budget builds the fetch of a hit's shed linked items from the call's arguments."""
    expand = {"links": {"relations": ["fixes"], "authority": "all"}}
    answer = _listing_answer()
    answer._recent = _note()._replace(args={**_note().args, "expand": expand})
    call = _call(reply_chars=900, expand=expand)
    with parked.ref_book(), bind_budget(ReplyBudget(900, "call")):
        parked.note("knowledge", "r2", parked.chunk_ref(NS, "doc://b", 0, 4, 6, None))
        park = parked.parker("search.query")(answer, _auth(), call)
        next_call = await park([{"ref": "r2"}], 1)
    assert next_call is not None and next_call.op == "search.query"
    [row] = blobs
    assert row["blob"]["v"] == parked.PAGE_VERSION_RECENT
    assert next_call.arguments["expand"] == expand
    handle = next_call.arguments["page"]
    assert search_pages.parse_handle(handle) == (search_pages.page_blob_key(row["content"]), 0)
    # The call it names is one any build validates.
    SearchInput.model_validate(next_call.arguments)


async def test_a_cut_of_a_listing_that_cannot_be_stored_keeps_the_listing_page(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A cut whose list cannot be stored is served with no `next`, and the reply keeps the
    knowledge section's page of the next documents and says in `degraded` that the hits
    it left out were not parked; the listing's own page, which names the rest of the
    listing, still fails the read. Fails when the store's failure fails the cut reply, or
    the reply reads as the listing's end apart from `cut.dropped`."""
    from server.memory.api.ops_loom_search import search
    from server.transport.reply_budget import CUT_NEXT_DROPPED, HTTP_MEASURE, fit_reply

    async def refused(*_: Any, **__: Any) -> str:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(search_pages, "store_page", refused)
    monkeypatch.setattr(parked, "get_client", lambda: object())
    answer = _listing_answer()
    payload = answer.model_dump(mode="json")
    budget = ReplyBudget(HTTP_MEASURE.whole(payload) - 1, "call")
    call = _call(reply_chars=budget.chars)
    assert search.reply_shape is not None
    with (
        parked.ref_book(),
        bind_budget(budget),
        caplog.at_level("WARNING", logger="server.transport.reply_budget"),
    ):
        parked.note("knowledge", "r2", parked.chunk_ref(NS, "doc://b", 0, 4, 6, None))
        fitted = await fit_reply(
            payload,
            budget,
            op="search.query",
            args=call.model_dump(mode="json", exclude_unset=True),
            shape=search.reply_shape,
            measure=HTTP_MEASURE,
            park=parked.parker("search.query")(answer, _auth(), call),
            result=answer,
        )
    reply = fitted.payload
    assert [hit["ref"] for hit in reply["knowledge"]["results"]] == ["r1"]
    assert reply["cut"]["dropped"] == 1 and "next" not in reply["cut"]
    assert reply["knowledge"]["cut"] == payload["knowledge"]["cut"]
    assert reply["degraded"] == [f"search.query: {CUT_NEXT_DROPPED} (RuntimeError)"]
    assert "insert refused" in caplog.text
    with pytest.raises(RuntimeError, match="insert refused"):
        await parked.continue_listing(_call(), {"results": []}, _note())


def _scoped(namespaces: tuple[str, ...] = (NS,), **fields: Any) -> SearchRequest:
    input = KnowledgeSearchInput(
        org=ORG, namespace=NS, query="", order="recent", kinds=["wiki"], **fields
    )
    source = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="team-wiki",
        kind="wiki",
        source_id="s-1",
        access="namespace",
    )
    selection = SourceSelection((source,), ((NS, "source:team-wiki"),), frozenset({NS}))
    return SearchRequest(input, namespaces, (), sources=selection)


def test_the_scope_digest_names_what_a_listing_reads() -> None:
    """Fails when the digest of a listing's scope is not stable, or does not change with
    the namespaces it reads, the sources selected, or the date basis and window."""
    digest = parked_reads.scope_digest(_scoped())
    assert digest == parked_reads.scope_digest(_scoped()) and len(digest) == 32
    others = [
        _scoped(namespaces=(NS, "other")),
        _scoped(date="created"),
        _scoped(since=LISTED),
        SearchRequest(_scoped().input, (NS,), ()),
    ]
    assert digest not in {parked_reads.scope_digest(o) for o in others}


def test_the_change_check_reads_one_row_written_after_the_listing() -> None:
    """Fails when the check's statement does not bound the write time first, so it reads
    partitions written before the listing; when it misses a row written later in the
    second the listing was read, which a write time of whole seconds stores as that
    second; when it bounds `ingested_at` too, which the copy of a document moved or
    re-tagged into the listing's scope keeps from its source row, so that write reads as
    no change; or when it reads more than one row."""
    sql, params = source_candidates.recent_statement(
        ["org = {org:String}"],
        {"org": ORG},
        page_k=1,
        written_after=LISTED.replace(microsecond=700_000),
        list_all=True,
    )
    prewhere = sql.split("PREWHERE", 1)[1].split("WHERE", 1)[0].strip()
    assert prewhere == "created_at >= {written:DateTime} AND 1"
    assert params["written"] == LISTED and params["page_k"] == 1


class _WrittenSince:
    """ClickHouse holding one document written since a listing's first page, in the
    facet state `state`: a statement reads it unless its facet term leaves that state
    out."""

    def __init__(self, state: str) -> None:
        self.state = state

    async def query_all(self, sql: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
        kept = params.get("fct0_v", [self.state])
        return [{"source_uri": "doc://new"}] if self.state in kept else []


async def test_the_change_check_reads_under_the_listings_facets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document written since a listing's first page changes the listing only when the
    listing's facet conditions keep it, as they keep its hits. Fails when the check reads
    its namespaces' documents without the facets, so a write the listing leaves out sets
    `set_changed`."""
    from server.knowledge.app import search

    closed = FacetPredicate("state", values=("closed",))
    request = dataclasses.replace(
        _scoped(facets={"state": "closed"}), facets=facet_reads.FacetAsk(filters=(closed,))
    )

    async def where(q: Any, ch: Any) -> tuple[list[str], dict[str, Any]]:
        return search._filters(q)

    async def changed(state: str) -> bool | None:
        monkeypatch.setattr(parked_reads, "get_client", lambda: _WrittenSince(state))
        return await parked_reads.written_since(request, ReadPlan(ORG), LISTED)

    monkeypatch.setattr(parked_reads.search, "_where", where)
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    assert await changed("open") is False
    assert await changed("closed") is True


def _blob(refs: list[dict[str, Any]], cursor: str | None = CURSOR) -> dict[str, Any]:
    return {
        "v": parked.PAGE_VERSION_RECENT,
        "op": "search.query",
        "principal": principal_of(_auth()),
        "args": _note().args,
        "refs": refs,
        "cursor": cursor,
        "scope": "scope-1",
        "listed_at": LISTED.isoformat(),
    }


class _Listing:
    """The fresh knowledge search a page runs from its cursor, and what it was asked; with
    `counted`, the facet counts it answers and the leg of what they left out."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        written: bool = False,
        counted: facet_reads.Counted | None = None,
    ) -> None:
        self.asked: list[tuple[SearchInput, str | None]] = []
        # The named sets the plan was handed, checked already.
        self.named: list[plan.Named | None] = []
        self.searched = 0
        self.request = RepoSearchRequest(_scoped(), None, "", 0.0)
        # The knowledge section's source access, which counts read alone take.
        self.read = ReadPlan(ORG)

        async def build(
            input: SearchInput,
            *,
            cursor: str | None = None,
            continued: bool = False,
            named: plan.Named | None = None,
            **_k: Any,
        ) -> Any:
            assert continued, "a page selects what is left of its sources, never refused"
            self.asked.append((input, cursor))
            self.named.append(named)
            return SimpleNamespace(knowledge=(self.request, self.read))

        async def search(plan_: Any, deadline: Any) -> tuple[dict[str, Any], Coverage]:
            self.searched += 1
            cov = Coverage(complete=True, summary="")
            cov.legs.append(LegCoverage(leg="knowledge", state="searched", hits=1))
            cov.trimmed["no_created_at"] = 2
            section = {"results": [_document("r9", "doc://z")], "next_cursor": "cursor-two"}
            if counted is not None and counted.counts is not None:
                section["facet_counts"] = {f: c.model_dump() for f, c in counted.counts.items()}
            if counted is not None and counted.leg is not None:
                cov.legs.append(counted.leg)
            return {"knowledge": section, fanout.SERVED_APPLIED: []}, cov

        async def written_since(request: Any, read: ReadPlan, listed_at: datetime) -> bool:
            assert listed_at == LISTED and read.org == ORG
            return written

        async def serve(section: str, asked: Any, blob: Any, refs: Any) -> Any:
            assert section == "knowledge"
            return (
                [
                    (i, SimpleNamespace(model_dump=lambda r=ref: _document("p", r["uri"])))
                    for i, ref in refs
                ],
                0,
                [],
            )

        async def narrow(org: str, namespaces: list[str]) -> None:
            return None

        monkeypatch.setattr(plan, "build_plan", build)
        monkeypatch.setattr(fanout, "search_sections", search)
        monkeypatch.setattr(parked_reads, "written_since", written_since)
        monkeypatch.setattr(parked_reads, "scope_digest", lambda request: "scope-1")
        monkeypatch.setattr(parked_reads, "served_note", lambda hits: "")
        monkeypatch.setattr(parked, "_serve_section", serve)
        monkeypatch.setattr(parked, "narrow_to", narrow)


def _ref(uri: str) -> dict[str, Any]:
    return {"section": "knowledge", "ns": NS, "uri": uri, "chunk": 0, "doc_version": 1}


async def test_a_page_serves_its_refs_then_the_documents_after_the_cursor(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a version 4 page leaves out its parked refs, runs the knowledge section
    from another position or for more than the room the refs left in `top_k`, loses the
    next cursor, or counts the refs and the fresh documents otherwise than served."""
    listing = _Listing(monkeypatch)
    page = await parked.search_query_recent_page(
        _call(page="page/x@0"), ("page/x", 0, _blob([_ref("doc://a"), _ref("doc://b")]))
    )
    assert page is not None
    [(leg, cursor)] = listing.asked
    assert cursor == CURSOR and leg.top_k == 1 and leg.sections == ["knowledge"]
    assert leg.kinds == ["wiki"] and not leg.live
    assert [h["source_uri"] for h in page.knowledge["results"]] == ["doc://a", "doc://b", "doc://z"]
    assert page.set_changed is False
    assert page._recent.cursor == "cursor-two" and page._recent.scope == "scope-1"
    assert page._recent.listed_at == LISTED
    assert page.coverage is not None
    [knowledge] = [leg for leg in page.coverage.legs if leg.leg == "knowledge"]
    assert knowledge.hits == 3
    assert page.coverage.trimmed == {"no_created_at": 2}
    # The next page continues from the fresh cursor, still dated from page one.
    [row] = blobs
    assert row["blob"]["cursor"] == "cursor-two" and row["blob"]["listed_at"] == LISTED.isoformat()
    cut = page.knowledge["cut"]
    assert cut.next is not None and cut.next.arguments["page"].startswith("page/")
    assert "set_changed" in page.model_dump(mode="json")


async def test_a_page_of_a_named_set_checks_its_names_once(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a page of a listing over named namespaces checks them again for the
    documents after the cursor, after checking them for its refs."""
    listing = _Listing(monkeypatch)
    checked: list[list[str]] = []

    async def readable_named(org: str, namespace: str, names: list[str]) -> Any:
        checked.append(names)
        return names, 0

    monkeypatch.setattr(plan, "readable_named", readable_named)
    blob = {**_blob([_ref("doc://a")]), "args": {**_note().args, "namespaces": [NS]}}
    page = await parked.search_query_recent_page(_call(), ("page/x", 0, blob))
    assert page is not None and listing.searched == 1
    assert checked == [[NS]]
    assert listing.named == [plan.Named((NS,), 0)]


async def test_a_later_page_of_the_listing_rechecks_as_the_first_call_asked(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when the knowledge section a version 4 page runs from its cursor rechecks
    no access: a hit the first page left out as revoked after its last kept hit sits past
    the cursor, and this page would serve it as last synced, unnamed."""
    listing = _Listing(monkeypatch)
    blob = _blob([])
    blob["args"] = {**blob["args"], "recheck_permissions": 3}
    page = await parked.search_query_recent_page(_call(page="page/x@0"), ("page/x", 0, blob))
    assert page is not None
    [(leg, cursor)] = listing.asked
    assert cursor == CURSOR and leg.recheck_permissions == 3


async def test_a_later_page_expands_the_documents_it_lists_past_the_cursor(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a page of a listing sent with `expand` serves the documents it lists
    past its cursor without their linked items, leaves out the expansion's leg or what
    it served otherwise than sent, or expands the parked refs."""
    _Listing(monkeypatch)
    clamp = Applied(field="expand.links.limit", requested=50, served=10, reason="clamped")
    prepared: list[Any] = []

    async def expanding_for(input: SearchInput, plan_: Any) -> Any:
        prepared.append(input.expand)
        return SimpleNamespace(applied=(clamp,))

    async def decorate(
        org: str, namespace: str, expanding: Any, hits: list[dict[str, Any]], **_: Any
    ) -> LegCoverage:
        for hit in hits:
            hit["linked"] = []
        return LegCoverage(leg="links_expand", state="searched", hits=len(hits))

    monkeypatch.setattr(handler, "expanding_for", expanding_for)
    monkeypatch.setattr(parked.links_expand, "decorate", decorate)
    blob = _blob([_ref("doc://a")])
    blob["args"] = {**blob["args"], "expand": {"links": {}}}
    page = await parked.search_query_recent_page(_call(page="page/x@0"), ("page/x", 0, blob))
    assert page is not None and len(prepared) == 1 and prepared[0] is not None
    linked = {h["source_uri"]: "linked" in h for h in page.knowledge["results"]}
    assert linked == {"doc://a": False, "doc://z": True}
    assert page.coverage is not None
    assert [(leg.leg, leg.hits) for leg in page.coverage.legs if leg.leg == "links_expand"] == [
        ("links_expand", 1)
    ]
    assert clamp in page.applied


# A linked item as the expansion serves it: an issue the hit's document fixes.
_LINKED: dict[str, Any] = {
    "edge": {
        "from": "doc://z",
        "to": "issues/1.md",
        "relation": "fixes",
        "direction": "out",
        "authority": "lead",
        "basis": "stated",
        "asserters": ["stated:text"],
        "hop": 1,
    },
    "node": {"address": "issues/1.md", "kind": "document", "state": "live", "hop": 1},
}


async def test_a_later_page_sheds_linked_items_under_the_first_calls_expand(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a listing's page names its next page without the `expand` its first call
    sent: the reply budget of that page builds the fetch of a hit's shed linked items from
    the call's own arguments, so the fetch would follow every relation at the default
    authority rather than the relations and authority the page expanded under."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import reply_budget

    _Listing(monkeypatch)
    expand = {"links": {"relations": ["fixes"], "authority": "all"}}

    async def expanding_for(input: SearchInput, plan_: Any) -> Any:
        return SimpleNamespace(applied=())

    async def decorate(
        org: str, namespace: str, expanding: Any, hits: list[dict[str, Any]], **_: Any
    ) -> LegCoverage:
        for hit in hits:
            hit["linked"] = [_LINKED]
        return LegCoverage(leg="links_expand", state="searched", hits=len(hits))

    monkeypatch.setattr(handler, "expanding_for", expanding_for)
    monkeypatch.setattr(parked.links_expand, "decorate", decorate)
    note = _note()._replace(args={**_note().args, "expand": expand})
    first: dict[str, Any] = {"results": [_document("r1", "doc://a")]}
    await parked.continue_listing(_call(reply_chars=4000, expand=expand), first, note)
    arguments = first["cut"]["next"]["arguments"]
    assert arguments["expand"] == expand
    [row] = blobs
    call = SearchInput.model_validate(arguments)
    key = search_pages.page_blob_key(row["content"])
    page = await parked.search_query_recent_page(call, (key, 0, row["blob"]))
    assert page is not None
    cut = page.knowledge["cut"]
    assert cut.next is not None and cut.next.arguments["expand"] == expand
    payload = page.model_dump(mode="json", exclude_none=True)
    shape = OPERATIONS_BY_NAME["search.query"].reply_shape
    assert shape is not None
    fitted = await reply_budget.fit_reply(
        payload,
        ReplyBudget(reply_budget.HTTP_MEASURE.whole(payload) - 10, "call"),
        op="search.query",
        args=call.model_dump(mode="json", exclude_unset=True),
        shape=shape,
        measure=reply_budget.HTTP_MEASURE,
    )
    [hit] = fitted.payload["knowledge"]["results"]
    assert "linked" not in hit
    assert hit["linked_cut"]["next"] == {
        "op": "knowledge.get",
        "arguments": {
            "namespace": NS,
            "source_uri": "doc://z",
            "links": {"relations": ["fixes"], "authority": "all"},
        },
    }


async def test_a_later_page_whose_link_filter_passes_its_bound_refuses_its_refs_too(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a later page of a link-filtered listing serves its parked refs, lists
    past its cursor or parks a page once the filters its plan compiles over the scope,
    under their bounds, refuse: the page answers that 422."""
    from server.knowledge.app import knowledge_search, link_filters
    from server.knowledge.app.link_filters import LinkFilterTerms

    real_plan = plan.build_plan
    listing = _Listing(monkeypatch)
    order: list[str] = []
    compiled: list[tuple[list[str], Any]] = []
    served_refs = parked._served_refs

    async def refs_first(*a: Any, **k: Any) -> Any:
        order.append("refs")
        return await served_refs(*a, **k)

    async def compile_link_filters(
        input: KnowledgeSearchInput, namespaces: list[str], selection: Any, *, among: Any = None
    ) -> LinkFilterTerms:
        order.append("compile")
        compiled.append((list(namespaces), among))
        if among is None:  # the bounded compile: the refs' alone reads no candidate
            raise ValidationError(
                "not_linked: more documents hold such a link than one filter reads",
                reason="limit_exceeded",
                field="not_linked",
            )
        return LinkFilterTerms(None, ())

    async def fan_out(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        return [namespace], []

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return None

    async def resolve(input: Any, *, refuse: bool = True) -> knowledge_search.SearchScope:
        return knowledge_search.SearchScope((NS,), ())

    async def unprepared(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a refused filter prepared the knowledge section")

    blob = _blob([_ref("doc://a")])
    blob["args"] = {**blob["args"], "not_linked": {"relations": ["fixes"], "direction": "in"}}

    async def read(op: str, org: str, namespace: str, handle: str) -> Any:
        return ("page/x", 0, blob)

    monkeypatch.setattr(plan, "build_plan", real_plan)
    monkeypatch.setattr(parked, "_served_refs", refs_first)
    monkeypatch.setattr(parked, "read_page", read)
    monkeypatch.setattr(link_filters, "compile_link_filters", compile_link_filters)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", fan_out)
    monkeypatch.setattr(plan, "repo_namespace_in_scope", nothing)
    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve)
    monkeypatch.setattr(plan, "_prepare_knowledge", unprepared)
    monkeypatch.setattr("server.observability.capture_consent.narrow_to", nothing)
    with pytest.raises(ValidationError) as refused:
        await handler.handle_search(_call(page="page/x@0"))
    assert refused.value.status_code == 422
    assert refused.value.to_detail()["field"] == "not_linked"
    assert order == ["refs", "compile"] and compiled == [([NS], None)]
    assert listing.searched == 0 and blobs == []


async def test_a_page_whose_refs_fill_top_k_keeps_the_cursor(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a page whose refs leave no room runs the search anyway, or names a
    next page that does not start at the same cursor."""
    listing = _Listing(monkeypatch)
    refs = [_ref(f"doc://{n}") for n in "abc"]
    page = await parked.search_query_recent_page(_call(), ("page/x", 0, _blob(refs)))
    assert page is not None and listing.searched == 0
    assert len(page.knowledge["results"]) == 3
    [row] = blobs
    assert row["blob"]["cursor"] == CURSOR and row["blob"]["refs"] == []


async def test_a_page_whose_run_past_the_cursor_fails_names_no_next_page(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a page whose knowledge run past the cursor failed parks the same cursor
    again and names it as the next page, so a caller following `cut.next` meets the
    failure on every page, or when its coverage does not name the leg unavailable."""
    _Listing(monkeypatch)

    async def failed(plan_: Any, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        cov = Coverage(complete=False, summary="")
        cov.legs.append(LegCoverage(leg="knowledge", state="unavailable", reason="TIMEOUT"))
        section = {"results": [], "error": "the search timed out"}
        return {"knowledge": section, fanout.SERVED_APPLIED: []}, cov

    monkeypatch.setattr(fanout, "search_sections", failed)
    page = await parked.search_query_recent_page(_call(), ("page/x", 0, _blob([])))
    assert page is not None and page.coverage is not None
    assert page._recent is not None and page._recent.cursor is None
    assert "cut" not in page.knowledge and blobs == []
    [knowledge] = [leg for leg in page.coverage.legs if leg.leg == "knowledge"]
    assert (knowledge.state, knowledge.hits) == ("unavailable", 0)


async def test_a_page_whose_refs_fail_keeps_the_documents_its_run_served(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """The read of a page's parked knowledge refs raises, and its run past the cursor
    serves. Fails when the coverage names the leg unavailable with no hit beside the
    documents the run served, or reads the page as complete."""
    _Listing(monkeypatch)

    async def raises(section: str, asked: Any, blob: Any, refs: Any) -> Any:
        raise RuntimeError("the keyed read failed")

    monkeypatch.setattr(parked, "_serve_section", raises)
    with degradations.scoped() as notes:
        page = await parked.search_query_recent_page(
            _call(), ("page/x", 0, _blob([_ref("doc://a")]))
        )
    assert page is not None and page.coverage is not None
    assert [h["source_uri"] for h in page.knowledge["results"]] == ["doc://z"]
    [knowledge] = [leg for leg in page.coverage.legs if leg.leg == "knowledge"]
    assert (knowledge.state, knowledge.hits) == ("partial", 1) and knowledge.reason
    assert page.coverage.complete is False
    assert any("page_section_unread" in note for note in notes)


async def test_a_page_of_a_listing_that_searched_no_documents_plans_no_search(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """A listing whose first page could not resolve its knowledge scope, so its list
    holds neither a cursor nor a scope. Fails when its page plans a search, a namespace
    fan-out and source access reads whose answer it cannot use, or says whether the
    listing changed."""
    _Listing(monkeypatch)

    async def no_plan(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a page with no cursor and no scope planned a search")

    monkeypatch.setattr(plan, "build_plan", no_plan)
    blob = {**_blob([_ref("doc://a")], cursor=None), "scope": ""}
    page = await parked.search_query_recent_page(_call(), ("page/x", 0, blob))
    assert page is not None and page.set_changed is None
    assert [h["source_uri"] for h in page.knowledge["results"]] == ["doc://a"]


async def test_a_page_says_when_its_listing_changed(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """Fails when a document written since the first page, or a scope that digests
    otherwise, leaves `set_changed` false."""
    _Listing(monkeypatch, written=True)
    page = await parked.search_query_recent_page(_call(), ("page/x", 0, _blob([])))
    assert page is not None and page.set_changed is True
    _Listing(monkeypatch)
    monkeypatch.setattr(parked_reads, "scope_digest", lambda request: "another")
    page = await parked.search_query_recent_page(_call(), ("page/x", 0, _blob([])))
    assert page is not None and page.set_changed is True


def _stored(monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]) -> None:
    """The lists `blobs` holds, read back by their handles as the store reads them."""
    stored = {search_pages.page_blob_key(row["content"]): row["blob"] for row in blobs}

    async def read(_ch: Any, org: str, namespace: str, handle: str, **_k: Any) -> Any:
        assert (org, namespace) == (ORG, NS)
        parsed = search_pages.parse_handle(handle)
        return None if parsed is None else (parsed[0], parsed[1], stored[parsed[0]])

    monkeypatch.setattr(search_pages, "read_page", read)


_COUNTS = {
    "component": FacetFieldCounts(
        values=[FacetValueCount(value="api", count=2)],
        other_count=0,
        distinct_values=1,
        missing=1,
    )
}
_COUNTED = facet_reads.Counted(
    _COUNTS, LegCoverage(leg="facet_counts", state="partial", reason="access_lists")
)


def _counting(refs: list[dict[str, Any]]) -> tuple[str, int, dict[str, Any]]:
    """A page of a listing that asked its components counted, holding `refs`."""
    blob = _blob(refs)
    blob["args"] = {**blob["args"], "facet_counts": ["component"]}
    return ("page/x", 0, blob)


def _counted_at_the_top(page: SearchOutput | None) -> None:
    assert page is not None and page.facet_counts == _COUNTS
    assert "facet_counts" not in page.knowledge
    assert page.coverage is not None and page.coverage.facet_counts_scope == "filters"
    counting = [leg for leg in page.coverage.legs if leg.leg == "facet_counts"]
    assert [(leg.state, leg.reason) for leg in counting] == [("partial", "access_lists")]


async def test_a_page_answers_the_counts_of_the_filter_set_at_its_top_level(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """A later page of a listing that asked facet counts answers those of the knowledge
    section run past the cursor at its top level, as the first page does, with their
    scope and the leg that says what they left out. Fails when a page leaves its counts
    inside the knowledge section, answers no scope or drops the leg."""
    listing = _Listing(monkeypatch, counted=_COUNTED)
    _counted_at_the_top(
        await parked.search_query_recent_page(_call(), _counting([_ref("doc://a")]))
    )
    assert listing.searched == 1


class _CountRead:
    """The count statement of `facet_reads.counts`, in place of its read: the query and
    the counts asked of it, and whether it ran in the private scope and on the org's scan
    slots (`scan_slots.counting`, recorded). It answers the counts and the leg of
    `_COUNTED`, or raises `refusal`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, refusal: Exception | None = None) -> None:
        from server.core import scan_slots
        from server.knowledge.app import knowledge_search

        self.asked: list[tuple[HybridSearchQuery, facet_reads.FacetAsk]] = []
        self.scopes: list[tuple[bool, str]] = []
        slots: ContextVar[str] = ContextVar("slots", default="")

        @contextmanager
        def counting(org: str) -> Iterator[None]:
            token = slots.set(org)
            try:
                yield
            finally:
                slots.reset(token)

        async def counts(q: HybridSearchQuery, ask: facet_reads.FacetAsk, plan: Any) -> Any:
            self.asked.append((q, ask))
            self.scopes.append((codes_only(), slots.get()))
            if refusal is not None:
                raise refusal
            return facet_reads.CountsRead(_COUNTS, "access_lists")

        monkeypatch.setattr(scan_slots, "counting", counting)
        monkeypatch.setattr(facet_reads, "counts", counts)
        monkeypatch.setattr(
            knowledge_search, "get_embedder", lambda: SimpleNamespace(model_name="m")
        )


def _filling(
    monkeypatch: pytest.MonkeyPatch, applied: tuple[Applied, ...] = ()
) -> tuple[_Listing, tuple[str, int, dict[str, Any]]]:
    """A listing of the wiki's closed items with their components counted, whose knowledge
    scope reads mirrors and whose count options were served otherwise than sent as
    `applied`, and a page of it whose three refs fill `top_k`."""
    closed = FacetPredicate("state", values=("closed",))
    ask = facet_reads.FacetAsk(
        filters=(closed,), count_fields=("component",), count_values=10, applied=applied
    )
    request = dataclasses.replace(_scoped(facets={"state": "closed"}), facets=ask)
    listing = _Listing(monkeypatch)
    listing.request = RepoSearchRequest(request, None, "", 0.0)
    listing.read = ReadPlan(ORG, marked=True)
    return listing, _counting([_ref(f"doc://{n}") for n in "abc"])


async def test_a_page_whose_refs_fill_top_k_reads_its_counts_alone(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """When the refs fill `top_k` the knowledge section does not run, and the page reads
    the counts alone (`knowledge_search.counted_alone`): one filters-only query at
    `top_k` 1 over the section's scope, its source filter's homes and facet conditions
    among the filters, in the private scope of a source access that reads mirrors and on
    the org's scan slots; then answers them at its top level with their scope and leg.
    Fails when the read leaves the source filter or the facets out, runs outside either
    scope, or the page answers no counts."""
    listing, found = _filling(monkeypatch)
    read = _CountRead(monkeypatch)
    _counted_at_the_top(await parked.search_query_recent_page(_call(), found))
    [(q, ask)] = read.asked
    assert listing.searched == 0 and read.scopes == [(True, ORG)]
    assert q.namespaces == (NS,) and q.source_homes == ((NS, "source:team-wiki"),)
    assert (q.top_k, q.list_all, q.docset.facets) == (1, True, ask.filters)
    assert ask is listing.request.base.facets


async def test_a_page_whose_counts_are_read_alone_names_facet_values_at_its_ceiling(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """When the refs fill `top_k` and the counts are read alone, a `facet_values` past its
    ceiling is named in the page's `applied`, as the first page names it. Fails when the
    page serves the counts at the ceiling and names nothing."""
    ceiling = Applied(
        field="facet_values", requested=50, served=10, setting="knowledge_facet_count_max_values"
    )
    listing, found = _filling(monkeypatch, applied=(ceiling,))
    _CountRead(monkeypatch)
    page = await parked.search_query_recent_page(_call(), found)
    assert page is not None and listing.searched == 0
    assert page.applied == [ceiling]


def _counts_unavailable(page: SearchOutput | None, code: str) -> None:
    """`page` served its three refs and no counts, and names why in its `facet_counts`
    leg."""
    assert page is not None and len(page.knowledge["results"]) == 3
    assert page.facet_counts is None
    assert page.coverage is not None and page.coverage.facet_counts_scope is None
    counting = [leg for leg in page.coverage.legs if leg.leg == "facet_counts"]
    assert [(leg.state, leg.reason) for leg in counting] == [("unavailable", code)]


async def test_a_page_whose_scope_cannot_be_prepared_names_its_counts_unavailable(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """When the refs fill `top_k` and the knowledge section's scope could not be prepared,
    as for a cursor made under other facets, the page serves its refs, answers no counts
    and names the leg `facet_counts` `unavailable` with the error's code. Fails when such
    a page drops the counts with no leg to say why, or reads them over no scope."""
    from server.knowledge.app import knowledge_search

    async def counted_alone(request: Any, read: Any) -> facet_reads.Counted:
        raise AssertionError("counted over a scope that was not prepared")

    monkeypatch.setattr(knowledge_search, "counted_alone", counted_alone)
    listing = _Listing(monkeypatch)
    listing.request = CursorFiltersChangedError("the cursor was made for other filters")
    refs = [_ref(f"doc://{n}") for n in "abc"]
    page = await parked.search_query_recent_page(_call(), _counting(refs))
    _counts_unavailable(page, "CURSOR_FILTERS_CHANGED")
    assert page is not None and page.set_changed is None and listing.searched == 0


async def test_a_page_whose_count_read_is_refused_names_its_counts_unavailable(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """When the refs fill `top_k` and the count read alone is refused, as when the org
    holds all its scan slots, the refusal reaches the page from the count task
    (`facet_reads.joined`), and the page serves its refs and names the leg
    `facet_counts` `unavailable` with the refusal's code, as a knowledge section run
    past the cursor fails alone. Fails when the refusal fails the whole page."""
    listing, found = _filling(monkeypatch)
    read = _CountRead(monkeypatch, RateLimitedError("the org holds all its search slots"))
    _counts_unavailable(await parked.search_query_recent_page(_call(), found), "RATE_LIMITED")
    assert listing.searched == 0 and len(read.asked) == 1


async def test_a_version_4_page_is_read_by_its_principal_alone(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """A listing's next page, parked by one caller and sent back through the handler.
    Fails when another caller is served it instead of `page_expired`, when its own
    caller is answered `page_expired`, or when a reader of version 3 pages serves it."""
    _Listing(monkeypatch)
    knowledge: dict[str, Any] = {"results": [_document("r1", "doc://a")]}
    await parked.continue_listing(_call(), knowledge, _note())
    _stored(monkeypatch, blobs)
    sent = SearchInput.model_validate(knowledge["cut"]["next"]["arguments"])
    set_current_auth(_auth("bob"))
    other = await handler.handle_search(sent)
    assert other.abstain_code == "page_expired" and not other.knowledge.get("results")
    set_current_auth(_auth())
    own = await handler.handle_search(sent)
    assert own.abstain_code != "page_expired"
    assert [h["source_uri"] for h in own.knowledge["results"]] == ["doc://z"]
    found = ("page/x", 0, _blob([]))
    assert await parked.serve_page(op="search.query", found=found) is None


def test_a_page_of_a_listing_drops_set_changed_when_unknown() -> None:
    """Fails when an answer that could not tell whether its listing changed carries
    `set_changed: null`."""
    assert "set_changed" not in SearchOutput().model_dump(mode="json")
    assert SearchOutput(set_changed=False).model_dump(mode="json")["set_changed"] is False


async def test_a_listing_s_next_call_reads_its_next_documents(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """The call a listing with no query word names in `knowledge.cut.next`, sent back as
    it stands. Fails when the search refuses it for naming no word and no filter (the
    filters are the parked call's), or answers anything but the documents after the
    cursor."""
    listing = _Listing(monkeypatch)
    knowledge: dict[str, Any] = {"results": [_document("r1", "doc://a")]}
    await parked.continue_listing(_call(), knowledge, _note())
    _stored(monkeypatch, blobs)
    arguments = knowledge["cut"]["next"]["arguments"]
    assert arguments["query"] == "" and "kinds" not in arguments
    page = await handler.handle_search(SearchInput.model_validate(arguments))
    assert "abstain_code" not in page.model_dump(mode="json")
    assert [h["source_uri"] for h in page.knowledge["results"]] == ["doc://z"]
    [(leg, cursor)] = listing.asked
    assert cursor == CURSOR and leg.kinds == ["wiki"] and leg.query == ""


async def test_a_cut_reply_of_a_listing_names_one_continuation(
    blobs: list[dict[str, Any]],
) -> None:
    """A listing's reply cut to a budget. Fails when the reply keeps the knowledge
    section's `cut` beside the top-level one, which would skip the dropped hit, or the
    top-level `cut.next` does not read a version 4 list holding the dropped hit's ref
    and the listing's cursor."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.reply_budget import HTTP_MEASURE, fit_reply

    op = OPERATIONS_BY_NAME["search.query"]
    assert op.reply_shape is not None
    answer = _listing_answer()
    # Passages long beside the reply's other fields, so the budget keeps one and no more.
    for hit in answer.knowledge["results"]:
        hit["content"] = "harbour pilot " * 200
    payload = answer.model_dump(mode="json")
    chars = len(json.dumps(payload)) - len(json.dumps(payload["knowledge"]["results"][1])) // 2
    call = _call(reply_chars=chars)
    with parked.ref_book(), bind_budget(ReplyBudget(chars, "call")):
        parked.note("knowledge", "r2", parked.chunk_ref(NS, "doc://b", 0, 4, 6, None))
        fitted = await fit_reply(
            payload,
            ReplyBudget(chars, "call"),
            op=op.name,
            args=call.model_dump(mode="json", exclude_unset=True),
            shape=op.reply_shape,
            measure=HTTP_MEASURE,
            park=parked.parker(op.name)(answer, _auth(), call),
            result=answer,
        )
    out = fitted.payload
    assert [h["source_uri"] for h in out["knowledge"]["results"]] == ["doc://a"]
    assert "cut" not in out["knowledge"]
    page = out["cut"]["next"]["arguments"]["page"]
    [row] = blobs
    assert search_pages.parse_handle(page) == (search_pages.page_blob_key(row["content"]), 0)
    assert row["blob"]["v"] == parked.PAGE_VERSION_RECENT and row["blob"]["cursor"] == CURSOR
    assert [ref["uri"] for ref in row["blob"]["refs"]] == ["doc://b"]


async def test_a_copy_written_since_the_first_page_changes_the_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing whose namespace wrote nothing since its first page, and whose mirror
    took one copy. Fails when only the namespace's own documents are read, so the
    listing reads as unchanged while a copy enters it; when the mirror's read is not
    bounded by the write time or not ended at the first copy the caller is admitted to;
    or when a mirror that could not be read answers unchanged instead of unknown."""
    statements: list[str] = []
    seen: list[tuple[str, int, datetime | None, tuple[tuple[str, str], ...]]] = []
    copies: list[list[object]] = [[object()]]

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            statements.append(sql)
            return []

    async def where(query: Any, ch: Any) -> tuple[list[str], dict[str, Any]]:
        return ["org = {org:String}"], {"org": ORG}

    async def collect(
        plan_: Any, query: Any, leg: str, *, limit: int, written_after: Any = None, **_k: Any
    ) -> list[object]:
        seen.append((leg, limit, written_after, query.source_homes))
        return copies[0]

    monkeypatch.setattr(parked_reads, "get_client", _CH)
    monkeypatch.setattr(parked_reads.search, "_where", where)
    monkeypatch.setattr(parked_reads, "collect_leg", collect)
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    request, read = _scoped(), ReadPlan(ORG)
    assert await parked_reads.written_since(request, read, LISTED) is True
    assert seen == [("recent", 1, LISTED, ((NS, "source:team-wiki"),))]
    assert "created_at >= {written:DateTime}" in statements[0]
    copies[0] = []
    assert await parked_reads.written_since(request, read, LISTED) is False
    read.failed = True
    with degradations.scoped() as notes:
        assert await parked_reads.written_since(request, read, LISTED) is None
    assert notes == ["search.query: set_changed_unread (mirror_unread)"]


def test_the_mirror_pass_reads_only_copies_written_after_the_listing() -> None:
    """Fails when the mirror pass's statement for the change check reads copies written
    before the listing."""
    sql, params = source_candidates.statement(
        ["org = {org:String}"],
        {"org": ORG},
        leg="recent",
        access_keys=None,
        list_all=True,
        written_after=LISTED,
    )
    prewhere = sql.split("PREWHERE", 1)[1].split("WHERE", 1)[0]
    assert prewhere.strip().startswith("created_at >= {written:DateTime}")
    assert params["written"] == LISTED


async def test_a_cut_listing_that_searched_no_documents_parks_a_version_4_list(
    monkeypatch: pytest.MonkeyPatch, blobs: list[dict[str, Any]]
) -> None:
    """A search by date over conversations alone, with an empty query, cut by its budget.
    Fails when the cut parks a version 3 list, which an older build reads by validating
    the first call, refusing its empty query, instead of answering it as expired; or when
    its page reads documents or says whether the listing changed, which it cannot tell."""
    call = SearchInput(
        org=ORG,
        namespace=NS,
        query="",
        contains="ERR_42",
        sections=["conversations"],
        reply_chars=900,
    )
    built = dataclasses.replace(plan_of(call), order="recent")
    note = await handler._listing(call, built, {"conversations": {"results": []}}, LISTED)
    assert (note.cursor, note.scope, note.listed_at) == (None, "", LISTED)
    turns = [{"ref": f"s1:{n}", "msg_id": f"m{n}", "namespace": NS} for n in (1, 2)]
    answer = SearchOutput.model_validate(
        {
            "memory": {"results": []},
            "knowledge": {"results": []},
            "conversations": {"results": turns},
        }
    )
    answer._recent = note
    with parked.ref_book(), bind_budget(ReplyBudget(900, "call")):
        next_call = await parked.parker("search.query")(answer, _auth(), call)([turns[1]], 1)
    assert next_call is not None
    [row] = blobs
    blob = row["blob"]
    assert (blob["v"], blob["cursor"], blob["scope"]) == (parked.PAGE_VERSION_RECENT, None, "")
    assert [ref["item"] for ref in blob["refs"]] == ["s1:2"]

    async def no_plan(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a page of a listing that searched no documents planned a search")

    async def serve(section: str, asked: Any, blob: Any, refs: Any) -> Any:
        assert section == "conversations"
        return [(i, {"ref": ref["item"], "said": "user"}) for i, ref in refs], 0, []

    monkeypatch.setattr(plan, "build_plan", no_plan)
    monkeypatch.setattr(parked, "_serve_section", serve)
    page = await parked.search_query_recent_page(_call(), ("page/x", 0, blob))
    assert page is not None and page.set_changed is None
    assert [t["ref"] for t in page.conversations["results"]] == ["s1:2"]
    assert "cut" not in page.knowledge and blobs == [row]


async def test_a_page_reads_in_the_order_its_first_call_was_served_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first call with no word and no filter, which an older build served by relevance.
    Fails when its memory page, its page of parked documents, or a later page of a listing
    runs the order rule again and refuses it midway, or reads in another order; when the
    memory page as its section's `next` sends it is refused under a setting lowered since
    its first call, or one that sends a `top_k` past the setting is served, since a memory
    page searches with its own call's fields; or when the memory page skips its memory
    section as a query with no word, so it serves no memory hit."""
    from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
    from server.settings import settings

    asked = SearchInput(org=ORG, namespace=NS, query="?", sections=["memory"], top_k=20)
    refs_page = parked._knowledge_input(asked, {"v": parked.PAGE_VERSION_REFS})
    assert refs_page.order == "relevance"
    listing = parked._knowledge_input(_call(), {"v": parked.PAGE_VERSION_RECENT})
    assert listing.order == "recent"

    async def read(op: str, org: str, namespace: str, handle: str) -> Any:
        return ("page/x", 0, {"v": PAGE_VERSION, "hits": []})

    async def fan_out(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        return [namespace], []

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return None

    hit = _MemorySearchHit(
        memory_key="rota",
        memory_type="semantic",
        content_excerpt="the rota",
        distance=0.2,
        similarity=0.8,
    )

    async def memory(inp: Any, *, repo_namespace: str) -> MemorySearchOutput:
        assert (inp.query, inp.page) == ("?", "page/x@0")
        return MemorySearchOutput(results=[hit], embedding_model="fake", term_leg="empty")

    monkeypatch.setattr(settings, "search_top_k_max", 10)
    monkeypatch.setattr(parked, "read_page", read)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", fan_out)
    monkeypatch.setattr(plan, "repo_namespace_in_scope", nothing)
    monkeypatch.setattr("server.observability.capture_consent.narrow_to", nothing)
    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory)
    monkeypatch.setattr(fanout, "drop_off_line_search_hits", nothing)
    with pytest.raises(LimitExceededError) as refused:
        await handler.handle_search(asked.model_copy(update={"page": "page/x@0"}))
    assert refused.value.to_detail()["field"] == "top_k"
    page = SearchInput(org=ORG, namespace=NS, query="?", sections=["memory"], page="page/x@0")
    out = await handler.handle_search(page)
    assert [h["memory_key"] for h in out.memory["results"]] == ["rota"]
    legs = {leg.leg: (leg.state, leg.reason) for leg in out.coverage.legs}
    assert legs["memory"] == ("searched", None) and out.applied == []


async def test_a_later_page_of_a_listing_is_not_refused_by_a_lowered_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both limits lowered between two pages of a listing. Fails when the page is refused
    naming fields its call never sent, refuses a source gone since, or is served in
    another order than by date; or when the same call as a first call is served."""
    from server.knowledge.app import knowledge_search
    from server.observability import capture_consent
    from server.settings import settings

    resolved: list[bool] = []

    async def fan_out(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        return [namespace], []

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return None

    async def resolve(input: Any, *, refuse: bool = True) -> knowledge_search.SearchScope:
        resolved.append(refuse)
        return knowledge_search.SearchScope((NS,), ())

    async def prepare(input: Any, _repo: str, _scope: Any) -> tuple[str, ReadPlan]:
        return "scope", ReadPlan(input.org)

    monkeypatch.setattr(settings, "search_top_k_max", 10)
    monkeypatch.setattr(settings, "search_sources_max", 1)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", fan_out)
    monkeypatch.setattr(plan, "repo_namespace_in_scope", lambda org: nothing())
    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve)
    monkeypatch.setattr(plan, "_prepare_knowledge", prepare)
    monkeypatch.setattr(capture_consent, "narrow_to", nothing)
    leg = SearchInput(
        org=ORG, namespace=NS, query="", top_k=50, kinds=["wiki", "drive"], sections=["knowledge"]
    )
    built = await plan.build_plan(leg, cursor=CURSOR, continued=True)
    assert (built.order, built.order_applied, resolved) == ("recent", None, [False])
    with pytest.raises(LimitExceededError):
        await handler.handle_search(leg)
