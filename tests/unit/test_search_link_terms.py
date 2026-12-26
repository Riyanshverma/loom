"""knowledge.search under a link filter: the documents it keeps or leaves out are terms
of every leg's scope over `loom.chunks`, each list bound in as many parameters as it
takes; a filter sent and not compiled keeps no document; a cursor holds to the filters
it was cut for."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import datetime
from typing import Any

import pytest

from server.core import ch_params
from server.core.errors import CursorFiltersChangedError, DateRangeEmptyError, ValidationError
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import knowledge_search
from server.knowledge.app.knowledge_search import SearchScope
from server.knowledge.app.link_filters import LinkFilterTerms
from server.knowledge.app.search import HybridSearchQuery, _common_where, filtered, hybrid_search
from server.knowledge.domain import search_cursor
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, COPIED_CHUNKS, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"
IN = "(namespace, source_uri) IN {lt_docs:Array(Tuple(String, String))}"
NOT_IN = "(namespace, source_uri) NOT IN {nl_docs:Array(Tuple(String, String))}"


def _q(**overrides: Any) -> HybridSearchQuery:
    base: dict[str, Any] = {
        "org": "o",
        "namespaces": ("ns", "team"),
        "embedding_model": MODEL,
        "query_vec": [0.1] * 3072,
        "top_k": 20,
    }
    return HybridSearchQuery(**(base | overrides))


def _chunk(uri: str, ns: str = "ns") -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, doc_version, "
        f"embedding_model, embedding_dim, embedding) VALUES ('o', '{ns}', '{uri}', 0, "
        f"'deploy window', 1, '{MODEL}', 3072, arrayWithConstant(3072, toBFloat16(0.1)))"
    )


SETUP = [
    "SET enable_quantized_codec = 1",
    ddl("chunks"),
    ddl("chunk_supersessions"),
    ddl("chunk_ivf"),
    _chunk("issues/1.md"),
    _chunk("issues/2.md"),
    _chunk("issues/1.md", ns="team"),
    COPIED_CHUNKS,
]


def _found(q: HybridSearchQuery) -> set[tuple[str, str]]:
    hits = asyncio.run(hybrid_search(q, ch=LocalCH(*SETUP)))
    return {(h.namespace, h.source_uri) for h in hits}


async def test_the_documents_are_terms_of_the_scope_and_mark_the_search_filtered() -> None:
    where, params = await _common_where(
        _q(linked_docs=(("ns", "issues/1.md"),), unlinked_docs=(("team", "issues/1.md"),))
    )
    assert IN in where and NOT_IN in where
    assert params["lt_docs"] == [("ns", "issues/1.md")]
    assert params["nl_docs"] == [("team", "issues/1.md")]
    assert filtered(_q(linked_docs=()))
    assert filtered(_q(unlinked_docs=(("ns", "issues/1.md"),)))
    where, params = await _common_where(_q())
    assert not any("_docs:" in term for term in where)
    assert not {"lt_docs", "nl_docs"} & set(params)
    assert not filtered(_q())


async def test_a_long_list_is_bound_in_several_parameters() -> None:
    docs = tuple(("ns", f"issues/{'x' * 200}/{i:05d}.md") for i in range(2_000))
    where, params = await _common_where(_q(unlinked_docs=docs))
    [term] = [t for t in where if "nl_docs" in t]
    assert term.startswith("(") and " AND " in term
    bound = [d for name in params if name.startswith("nl_docs") for d in params[name]]
    assert sorted(bound) == list(docs) and len([n for n in params if "nl_docs" in n]) > 1


async def test_a_requests_lists_are_rendered_once(monkeypatch: pytest.MonkeyPatch) -> None:
    rendered: list[str] = []

    def counting(render: Any) -> Any:
        def call(column: str, values: Any, name: str, **kw: Any) -> Any:
            rendered.append(name)
            return render(column, values, name, **kw)

        return call

    for name in ("one_of", "none_of"):
        monkeypatch.setattr(ch_params, name, counting(getattr(ch_params, name)))
    # Addresses no earlier call has bound: the first statement renders the lists and
    # `_document_terms`'s memo answers the next two.
    uri = f"issues/{uuid.uuid4().hex}.md"
    q = _q(linked_docs=(("ns", uri),), unlinked_docs=(("team", uri),))
    for each in (q, dataclasses.replace(q, top_k=40), q):
        where, params = await _common_where(each)
        assert IN in where and NOT_IN in where and "lt_docs" in params
    assert rendered == ["lt_docs", "nl_docs"]
    # whether a search is filtered renders no list
    assert filtered(_q(unlinked_docs=(("ns", "issues/3.md"),)))
    assert rendered == ["lt_docs", "nl_docs"]


@needs_clickhouse
def test_the_legs_keep_only_the_documents_the_filters_name() -> None:
    every = {("ns", "issues/1.md"), ("ns", "issues/2.md"), ("team", "issues/1.md")}
    assert _found(_q()) == every
    assert _found(_q(linked_docs=(("team", "issues/1.md"),))) == {("team", "issues/1.md")}
    assert _found(_q(linked_docs=())) == set()
    assert _found(_q(unlinked_docs=(("ns", "issues/1.md"),))) == every - {("ns", "issues/1.md")}
    many = tuple(("ns", f"issues/{'x' * 200}/{i:05d}.md") for i in range(2_000))
    assert _found(_q(unlinked_docs=(*many, ("ns", "issues/2.md")))) == every - {
        ("ns", "issues/2.md")
    }


def _input(**fields: Any) -> KnowledgeSearchInput:
    return KnowledgeSearchInput(org="o", namespace="ns", query="deploy window", **fields)


def test_a_filter_sent_and_not_compiled_keeps_no_document() -> None:
    assert knowledge_search._link_docs(_input()) == {}
    sent = _input(not_linked={"relations": ["fixes"], "direction": "in"})
    assert knowledge_search._link_docs(sent) == {"linked_docs": ()}
    sent._links = LinkFilterTerms(None, (("ns", "issues/1.md"),))
    assert knowledge_search._link_docs(sent) == {
        "linked_docs": None,
        "unlinked_docs": (("ns", "issues/1.md"),),
    }
    assert knowledge_search._link_docs(sent.model_copy())["unlinked_docs"] == (
        ("ns", "issues/1.md"),
    )
    # A deep copy of the input shares the compiled terms, which never change.
    assert sent.model_copy(deep=True)._links is sent._links


def test_a_cursor_holds_to_the_link_filters_it_was_cut_for() -> None:
    def digest(**fields: Any) -> str:
        return knowledge_search._cursor_digest(_input(order="recent", **fields))

    issue = {"address": "issues/1.md"}
    assert digest(linked_to=issue) == digest(linked_to={**issue, "direction": "both"})
    assert (
        len(
            {
                digest(),
                digest(linked_to=issue),
                digest(linked_to={**issue, "relations": ["fixes"]}),
                digest(not_linked={"relations": ["fixes"], "direction": "in"}),
                digest(not_linked={"relations": ["fixes"], "direction": "out"}),
            }
        )
        == 5
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("linked_to", {"address": "issues/1.md"}),
        ("not_linked", {"relations": ["fixes"], "direction": "in"}),
    ],
)
def test_a_link_filter_refuses_live_sources_and_its_miss_is_no_gap(
    monkeypatch: pytest.MonkeyPatch, field: str, value: dict[str, Any]
) -> None:
    live = [{"namespace": "ns", "name": "tracker"}]
    with pytest.raises(ValidationError) as refused:
        knowledge_search._check_live_request(_input(**{field: value}, live_sources=live))
    assert f"cannot be combined with {field}" in refused.value.message
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    assert knowledge_search._missed(_input(), [], skipped=False, dropped=False)
    assert not knowledge_search._missed(_input(**{field: value}), [], skipped=False, dropped=False)


@pytest.mark.parametrize(
    "field, value",
    [
        ("linked_to", {"address": "issues/1.md"}),
        ("not_linked", {"relations": ["fixes"], "direction": "in"}),
    ],
)
def test_a_link_filter_is_refused_at_a_record_time(field: str, value: dict[str, Any]) -> None:
    from datetime import UTC, datetime

    from server.core.errors import PastTimeUnsupportedError
    from server.knowledge.app import past_time

    at = datetime(2026, 1, 5, tzinfo=UTC)
    with pytest.raises(PastTimeUnsupportedError, match="linked_to or not_linked"):
        past_time.check_search(_input(known_as_of=at, **{field: value}))


async def test_the_repositorys_documents_do_not_join_a_link_filtered_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.knowledge.app import repo_docs

    asked: list[str] = []

    async def resolve_search(inp: KnowledgeSearchInput, **_: Any) -> Any:
        asked.append(inp.namespace)
        return SimpleNamespace(namespaces=(inp.namespace,))

    monkeypatch.setattr(knowledge_search, "resolve_search", resolve_search)
    await repo_docs.resolve_repo_search(_input(), repo_namespace="code-kj")
    assert asked == ["ns", "code-kj"]
    asked.clear()
    await repo_docs.resolve_repo_search(
        _input(linked_to={"address": "issues/1.md"}), repo_namespace="code-kj"
    )
    assert asked == ["ns"]


async def test_a_search_compiles_its_link_filters_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import link_filters

    compiled: list[list[str]] = []

    async def compile_link_filters(
        input: KnowledgeSearchInput, namespaces: list[str], selection: Any, **kw: Any
    ) -> LinkFilterTerms:
        compiled.append(list(namespaces))
        return LinkFilterTerms((("ns", "issues/1.md"),))

    async def resolve_scope(input: KnowledgeSearchInput, **_: Any) -> SearchScope:
        return SearchScope(("ns", "team"), ())

    monkeypatch.setattr(link_filters, "compile_link_filters", compile_link_filters)
    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    monkeypatch.setattr(knowledge_search, "_scoped_for_caller", lambda input: input)
    sent = _input(linked_to={"address": "issues/1.md"})
    await knowledge_search.compile_links(sent)
    request = await knowledge_search.resolve_search(sent)
    assert compiled == [["ns", "team"]]
    assert knowledge_search._link_docs(request.input)["linked_docs"] == (("ns", "issues/1.md"),)
    await knowledge_search.resolve_search(_input(linked_to={"address": "issues/1.md"}))
    assert compiled == [["ns", "team"]] * 2


# A cursor a search by date issued for other filters: a position, and the digest of a
# request this test's search is not.
_STALE_CURSOR = search_cursor.encode(
    (datetime(2026, 1, 5), "ns", "issues/1.md", 1), "digest-of-other-filters"
)


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        # Ordered by date, so `search_cursor.decode` refuses it, not `check_order`.
        ({"cursor": _STALE_CURSOR, "order": "recent"}, CursorFiltersChangedError),
        ({"since": "2026-02-01T00:00:00Z", "until": "2026-01-01T00:00:00Z"}, DateRangeEmptyError),
    ],
    ids=["cursor", "dates"],
)
async def test_a_refused_search_compiles_no_link_filter(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], refusal: type[ValidationError]
) -> None:
    """Fails when a link-filtered search resolves its scope or reads links before the
    refusals that come before any read: a cursor a search by date made for other filters,
    `until` earlier than `since`."""
    from server.knowledge.app import link_filters

    reads: list[str] = []

    async def compile_link_filters(*_: Any, **__: Any) -> LinkFilterTerms:
        reads.append("links")
        return LinkFilterTerms()

    async def resolve_scope(input: KnowledgeSearchInput, **_: Any) -> SearchScope:
        reads.append("scope")
        return SearchScope(("ns",), ())

    monkeypatch.setattr(link_filters, "compile_link_filters", compile_link_filters)
    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    monkeypatch.setattr(knowledge_search, "_scoped_for_caller", lambda input: input)
    sent = KnowledgeSearchInput(
        **{"org": "o", "namespace": "ns", "query": "deploy window", **fields},
        not_linked={"relations": ["fixes"], "direction": "in"},
    )
    with pytest.raises(refusal):
        await knowledge_search._ordinary_search(sent)
    assert reads == []


async def test_a_search_compiles_onto_its_input_for_the_glossarys_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.knowledge.app import link_filters

    compiled: list[list[str]] = []

    async def compile_link_filters(
        input: KnowledgeSearchInput, namespaces: list[str], selection: Any, **kw: Any
    ) -> LinkFilterTerms:
        compiled.append(list(namespaces))
        return LinkFilterTerms(None, (("ns", "issues/2.md"),))

    async def resolve_scope(input: KnowledgeSearchInput, **_: Any) -> SearchScope:
        return SearchScope(("ns",), ())

    async def checked(input: KnowledgeSearchInput, *, gaps: bool) -> Any:
        request = await knowledge_search.resolve_search(input)
        return SimpleNamespace(output=request.input, proofs=None, sources=None)

    monkeypatch.setattr(link_filters, "compile_link_filters", compile_link_filters)
    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    monkeypatch.setattr(knowledge_search, "_scoped_for_caller", lambda input: input)
    monkeypatch.setattr(knowledge_search, "checked_knowledge_search", checked)
    monkeypatch.setattr(knowledge_search.source_publication, "retain", lambda proofs: None)
    monkeypatch.setattr(knowledge_search, "_sourced", lambda output, sources: output)
    sent = _input(not_linked={"relations": ["fixes"], "direction": "in"}, glossary=True)

    searched = await knowledge_search._ordinary_search(sent)
    # the glossary's pass searches a copy of the request's input
    extra = sent.model_copy(update={"query": "release train", "glossary": False})
    request = await knowledge_search.resolve_search(extra)
    assert compiled == [["ns"]]
    for each in (searched, request.input):
        assert knowledge_search._link_docs(each)["unlinked_docs"] == (("ns", "issues/2.md"),)


def _parked(monkeypatch: pytest.MonkeyPatch) -> list[HybridSearchQuery]:
    """A parked page's reads over namespace `ns`: every chunk its refs name, at its
    version, readable; the statement scope of each read, returned."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from server.knowledge.app import parked_reads

    scopes: list[HybridSearchQuery] = []

    async def resolve_scope(input: KnowledgeSearchInput, **_: Any) -> SearchScope:
        return SearchScope(("ns",), ())

    async def readable(org: str, namespace: str, namespaces: list[str]) -> set[str]:
        return set(namespaces)

    async def where(q: HybridSearchQuery, ch: Any) -> Any:
        scopes.append(q)
        return ["1"], {}

    async def chunks_at(keys: Any, fields: Any, where: Any, params: Any, *, ch: Any) -> Any:
        return [
            {
                "namespace": ns,
                "source_uri": uri,
                "chunk_idx": chunk,
                "doc_version": version,
                "content": "deploy window",
                "context": "",
                "tags": [],
                "chunk_metadata": "{}",
                "ingested_at": datetime(2026, 11, 2, tzinfo=UTC),
            }
            for ns, uri, chunk, version in keys
        ]

    async def dressed(input: Any, hits: list[Any], **kw: Any) -> list[Any]:
        return hits

    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    monkeypatch.setattr(parked_reads, "resolve_scope", resolve_scope)
    monkeypatch.setattr(knowledge_search, "_scoped_for_caller", lambda input: input)
    monkeypatch.setattr(parked_reads, "readable_subset", readable)
    monkeypatch.setattr(parked_reads.search, "_where", where)
    monkeypatch.setattr(parked_reads.source_candidates, "chunks_at", chunks_at)
    monkeypatch.setattr(parked_reads, "dressed_hits", dressed)
    monkeypatch.setattr(parked_reads, "get_client", lambda: object())
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    return scopes


async def test_a_page_of_a_filtered_search_compiles_its_filters_and_serves_its_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import link_filters, parked_reads

    compiled: list[list[tuple[str, str]]] = []

    async def compile_link_filters(
        input: KnowledgeSearchInput, namespaces: list[str], selection: Any, *, among: Any
    ) -> LinkFilterTerms:
        compiled.append(sorted(among))
        return LinkFilterTerms(None, (("ns", "issues/2.md"),))

    monkeypatch.setattr(link_filters, "compile_link_filters", compile_link_filters)
    queries = _parked(monkeypatch)
    # A page rebuilds its search from the call's arguments: no compiled filters on it.
    asked = KnowledgeSearchInput.model_validate(
        _input(not_linked={"relations": ["fixes"], "direction": "in"}).model_dump()
    )
    refs: list[Any] = [(0, {"ns": "ns", "uri": "issues/1.md", "chunk": 0, "doc_version": 1})]

    served, failed, _ = await parked_reads.serve_parked_chunks(asked, refs)
    assert [(hit.namespace, hit.source_uri) for _, hit in served] == [("ns", "issues/1.md")]
    assert failed == 0
    assert [(q.linked_docs, q.unlinked_docs) for q in queries] == [(None, (("ns", "issues/2.md"),))]
    # `not_linked` reads the links of the page's own documents alone, and the page's
    # input stays uncompiled for the next window, which serves other refs.
    assert compiled == [[("ns", "issues/1.md")]] and asked._links is None

    # A page with no ref of a namespace's own documents the caller reads compiles nothing.
    async def none_readable(org: str, namespace: str, namespaces: list[str]) -> set[str]:
        return set()

    monkeypatch.setattr(parked_reads, "readable_subset", none_readable)
    served, failed, _ = await parked_reads.serve_parked_chunks(asked, refs)
    assert (served, failed, len(compiled)) == ([], 1, 1)


@pytest.mark.parametrize("model", ["search.query", "knowledge.search"])
def test_a_build_without_the_filters_names_them_ignored(model: str) -> None:
    """A build that predates the filters serves them as any field it does not know: named
    in `ignored_args`, which the SDKs raise as not applied, and searched unfiltered."""
    from pydantic import create_model

    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import ignored_block

    op = OPERATIONS_BY_NAME[model]
    filters = {"linked_to", "not_linked"}
    fields: dict[str, Any] = {
        name: (f.annotation, f)
        for name, f in op.input_model.model_fields.items()
        if name not in filters
    }
    before = create_model("Before", **fields)  # type: ignore[call-overload]
    args = {
        "org": "o",
        "namespace": "ns",
        "query": "q",
        "linked_to": {"address": "issues/1.md"},
        "not_linked": {"relations": ["fixes"], "direction": "in"},
    }

    assert ignored_block(dataclasses.replace(op, input_model=before), args)["ignored_args"] == [
        "linked_to",
        "not_linked",
    ]
    assert ignored_block(op, args) == {}


async def test_a_page_of_a_faceted_search_reads_its_refs_under_its_facet_conditions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a parked page reads its chunks without the search's facet conditions:
    an item whose facet values no longer pass would be served on it rather than counted
    changed since the first page. The page resolves the conditions alone, not the fields
    the first page counted, and leaves its input uncompiled for the next window."""
    from server.knowledge.app import facet_reads, parked_reads
    from server.knowledge.domain.docset import FacetPredicate

    condition = FacetPredicate("component", ("billing",))
    resolved: list[tuple[Any, Any]] = []

    async def resolve(
        org: str, namespaces: Any, facets: Any, fields: Any, values: Any, **_: Any
    ) -> Any:
        resolved.append((facets, fields))
        return facet_reads.FacetAsk(filters=(condition,))

    monkeypatch.setattr(facet_reads, "resolve", resolve)
    queries = _parked(monkeypatch)
    asked = KnowledgeSearchInput.model_validate(
        _input(facets={"component": "billing"}, facet_counts=["component"]).model_dump()
    )
    refs: list[Any] = [(0, {"ns": "ns", "uri": "issues/1.md", "chunk": 0, "doc_version": 1})]

    served, failed, _ = await parked_reads.serve_parked_chunks(asked, refs)
    assert [(hit.namespace, hit.source_uri) for _, hit in served] == [("ns", "issues/1.md")]
    assert failed == 0 and len(resolved) == 1
    (facets, fields), (q,) = resolved[0], queries
    assert list(facets) == ["component"] and fields is None
    assert q.docset is not None and q.docset.facets == (condition,)
    assert asked._facets is None


async def test_a_later_page_whose_facet_field_no_source_declares_lists_knowledge_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page served after the field's last source stopped declaring it reads
    its refs without the condition, or fails the whole page: its knowledge read refuses as
    a fresh search would (`unknown_facet`), and the page lists that section `unavailable`
    with the refusal's code, reading no chunk."""
    from server.knowledge.app import facet_reads
    from server.memory.app.loom_search import parked

    async def declared(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        return {}

    noted: list[tuple[str, Any]] = []

    def partial(op: str, reason: str, error: Exception, *_a: Any, **_k: Any) -> None:
        noted.append((reason, getattr(error, "extra", {}).get("reason")))

    monkeypatch.setattr(facet_reads, "declared", declared)
    monkeypatch.setattr(parked.degradations, "partial", partial)
    queries = _parked(monkeypatch)
    asked = KnowledgeSearchInput.model_validate(
        _input(facets={"component": "billing"}).model_dump()
    )
    ref = {"section": "knowledge", "ns": "ns", "uri": "issues/1.md", "chunk": 0, "doc_version": 1}
    answer = parked.PageAnswer("page/k", {}, 0)

    await parked._serve_window("knowledge.search", asked, {}, [(0, ref)], answer)

    leg = answer.unread["knowledge"]
    assert (leg.state, leg.reason) == ("unavailable", "VALIDATION_FAILED")
    assert answer.hits("knowledge") == [] and answer.failed == 0 and queries == []
    assert noted == [("page_section_unread", "unknown_facet")]
