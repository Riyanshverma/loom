"""Corpus answers count, quote and abstain: a namespace whose sources declare facets
offers the facet query tool and lists the fields; a facet count is cited by the statement
its plan ran; a name an answer quotes from its own reads is not one it invented; and an
answer the indexed sources do not hold says what it searched and ends with the corpus
abstention, which reads as `none`."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.api.models import AskOptions
from server.assistant.app import catalogue, citations, evidence, tools
from server.assistant.app.tools import Receipt
from server.assistant.domain import context, corpus, corpus_context, instructions, names
from server.assistant.domain import support as rule
from server.assistant.domain.corrections import REASON_TEXT
from server.core.errors import AssistantUpstreamError
from server.core.read_envelope import Applied, Cut, LegCoverage, NextCall, present_coverage
from server.help.app import docs
from server.insights.domain.doc_sets import statement_of
from server.knowledge.api.models_query import (
    KnowledgeQueryInput,
    KnowledgeQueryOutput,
    QueryReceipt,
    QueryResultColumn,
)
from server.knowledge.app import facet_reads
from server.knowledge.domain.facet_counts import DeclaredField
from server.knowledge.domain.facet_query import resolve_facets
from server.knowledge.domain.query import param_text
from server.knowledge.store import facet_query as facet_query_store
from server.llm import agent as model
from server.memory.app.loom_search import fanout
from server.memory.domain import prompt_fence
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import ASSISTANT_FORCED_ARGS, ASSISTANT_OP_INPUTS
from server.settings import settings
from tests.unit._assistant_script import (
    NAMESPACE,
    ORG,
    ScriptedModel,
    Turn,
    citations_of,
    run_answer,
    tool_call,
    unlabelled,
)

SOURCE = {"type": "source", "namespace": NAMESPACE, "name": "handbook", "kind": "web"}
# The tools every corpus answer is offered; the facet query tool joins them.
ROSTER = {
    "search.query",
    "knowledge.get",
    "insights.catalog",
    "insights.query",
    "help.search",
    "help.get",
    "memory.get",
    "memory.history",
    "namespace.inventory",
    "namespace.worklist",
    "code.search",
    "code.symbol",
}


def _facet_plan(**plan: Any) -> dict[str, Any]:
    """`plan` as a model sends it, once the served input takes it: a plan shape the facet
    query refuses fails the tests."""
    KnowledgeQueryInput.model_validate({"org": ORG, "namespace": NAMESPACE, **plan})
    return plan


# A facet count: its plan, and its result with the statement the plan ran.
PLAN = _facet_plan(
    datasets=[{"alias": "d", "kind": "facets", "fields": ["priority"]}],
    group_by=[{"column": {"column": "priority"}}],
    aggregates=[{"fn": "count", "name": "n"}],
)


def _compiled(plan: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """`plan`'s statement and parameters as the facet query writes them into its receipt,
    over a count set of every visible chunk."""
    body = KnowledgeQueryInput.model_validate({"org": ORG, "namespace": NAMESPACE, **plan})
    fp = resolve_facets(
        body.model_dump(exclude={"org", "namespace"}),
        {"priority": DeclaredField(frozenset({"keyword"}))},
    )
    bound = {"org": ORG, "nss": [NAMESPACE]}
    sql, params = facet_query_store.compile_facet_plan(fp, ["hidden = 0"], bound, mirrors=False)
    return sql, {k: param_text(v) for k, v in params.items()}


# The statement the compiler writes: the field it groups by, like every value, is a
# parameter, so a count grouped by another field returns the same text.
PLAN_SQL, PLAN_PARAMS = _compiled({**PLAN, "limit": 50})
FACET_ROWS = KnowledgeQueryOutput(
    columns=[
        QueryResultColumn(name="priority", type="string"),
        QueryResultColumn(name="n", type="number"),
    ],
    rows=[["high", 4], ["low", 2]],
    complete=True,
    receipt=QueryReceipt(snapshots=[], plan=PLAN, sql=PLAN_SQL, params=PLAN_PARAMS),
).model_dump(mode="json")
DOC = "kb://acme/timeouts.md"
FETCHED = {
    "found": True,
    "source_uri": DOC,
    "revision": 3,
    "title": "Timeouts",
    "content": "The session timeout lives in context.go and is read from session.timeout_ms.",
}
ABSTAIN = "Searched: handbook, tickets. The indexed sources do not answer this."


class Declared:
    """What the declared facets reader answers (`answer`, or an error it raises) and the
    `(org, namespaces)` each read asked for."""

    def __init__(self) -> None:
        self.answer: Mapping[str, DeclaredField] | Exception = {
            "priority": DeclaredField(frozenset({"keyword"})),
            "component": DeclaredField(frozenset({"keyword"})),
        }
        self.asked: list[tuple[str, list[str]]] = []


@pytest.fixture
def declared(monkeypatch: pytest.MonkeyPatch) -> Declared:
    """The namespace's declared facets, read through `Declared`, with SQL allowed."""
    seam = Declared()

    async def read(org: str, namespaces: Sequence[str]) -> dict[str, DeclaredField]:
        seam.asked.append((org, list(namespaces)))
        if isinstance(seam.answer, Exception):
            raise seam.answer
        return dict(seam.answer)

    monkeypatch.setattr(facet_reads, "declared", read)
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    return seam


@pytest.fixture
def shipped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """A documentation tree of one page, so the name check knows this build's ops and
    variables and none of the identifiers the real tree documents."""
    (tmp_path / "features").mkdir()
    (tmp_path / "features" / "sharing.md").write_text("# Sharing\n\nGrant with `grants.create`.\n")
    monkeypatch.setattr(docs, "DOCS_DIR", tmp_path)
    docs.reset()
    yield tmp_path
    docs.reset()


class _Recording(ScriptedModel):
    """A scripted model that keeps the tools and the system block each turn was sent."""

    def __init__(self, turns: Sequence[Turn | str]) -> None:
        super().__init__(turns)
        self.offered: list[set[str]] = []
        self.system: list[str] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        self.offered.append({t["function"]["name"] for t in tools})
        self.system.append(messages[0]["content"])
        async for text in super().stream(messages, tools, max_tokens, turn):
            yield text


def _catalogue(op: str, _body: dict[str, Any]) -> dict[str, Any]:
    assert op == "knowledge.catalog"
    return {"sources": [SOURCE], "truncated": False}


# An answer whose name or citation fails its check keeps its one text: the model plays no
# correction turn.
NO_RETRY = AskOptions(citation_retry=False)


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    turns: Sequence[Turn | str],
    tools_answer: Any = lambda *_: {},
    **run: Any,
) -> tuple[Any, list[Any], _Recording]:
    """One corpus answer in `NAMESPACE`, whose catalogue lists `SOURCE`."""
    played = _Recording(turns)
    answer, events = run_answer(
        monkeypatch,
        "what is the timeout?",
        agent_model=played,
        tools_answer=tools_answer,
        reads=_catalogue,
        **run,
    )
    return answer, events, played


def _citations(events: list[Any]) -> dict[str, Any]:
    (event,) = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    return event


def _fenced(sql: str) -> str:
    return f"```sql\n{sql}\n```"


def _flat(text: str) -> str:
    return " ".join(text.split())


def _tools() -> tools.Tools:
    return tools.Tools(ORG, NAMESPACE, "answer-token", "run-1")


def _offered(ops: frozenset[str]) -> dict[str, dict[str, Any]]:
    return {d["function"]["name"]: d["function"]["parameters"] for d in _tools().descriptors(ops)}


# ---- the roster


def test_the_corpus_roster_counts_by_facet_only_when_its_sources_declare_facets() -> None:
    assert corpus.roster() == corpus.ROSTER == ROSTER
    assert corpus.roster(facets=True) == ROSTER | {"knowledge.query"}
    for roster in (corpus.roster(), corpus.roster(facets=True)):
        assert not roster & {"knowledge.search", "knowledge.list", "knowledge.grep"}
        assert "memory.search" not in roster
    assert "knowledge.query" not in context.ROSTER


@pytest.mark.parametrize("sql", [True, False])
def test_the_sql_tool_is_offered_only_with_a_user_per_statement(
    monkeypatch: pytest.MonkeyPatch, sql: bool
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: sql)
    offered = _offered(corpus.roster(facets=True))
    assert "loom_knowledge_query" in offered
    assert ("loom_insights_query" in offered) is sql


def test_each_counting_tool_offers_exactly_its_inputs(declared: Declared) -> None:
    offered = _offered(corpus.roster(facets=True))
    assert set(offered["loom_insights_query"]["properties"]) == {"sql", "limit", "doc_sets"}
    plan = set(offered["loom_knowledge_query"]["properties"])
    assert plan == ASSISTANT_OP_INPUTS["knowledge.query"]
    # The connection sends the row bound, so the model is not offered one.
    assert "limit" not in plan and ASSISTANT_FORCED_ARGS["knowledge.query"] == {"limit": 50}
    # The plan's fields are the facet tool's alone: the shared inputs hold none of them,
    # so an op without a row of its own, such as the memory aggregate, offers no grouping.
    assert not {"doc_sets", "datasets", "group_by", "aggregates"} & tools._INPUTS
    aggregate = OPERATIONS_BY_NAME["memory.aggregate"]
    native = tools.Tools("acme", "handbook", "t", "r")
    assert "group_by" not in native._offered(aggregate, aggregate.input_model.model_json_schema())


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("loom_memory_get", {"memory_key": "k"}),
        ("loom_knowledge_query", PLAN),
        ("loom_search", {"query": "q"}),
    ],
)
def test_a_call_naming_document_sets_outside_the_sql_tool_is_refused(
    declared: Declared, tool: str, args: dict[str, Any]
) -> None:
    with pytest.raises(AssistantUpstreamError, match="outside its bounded schema"):
        asyncio.run(tool_call(_tools(), tool, {**args, "doc_sets": {}}, origin="model_tool"))


def test_a_facet_query_is_sent_the_row_bound_whatever_the_model_names(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        return FACET_ROWS

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    call = {**PLAN, "limit": 1_000}
    asyncio.run(tool_call(_tools(), "loom_knowledge_query", call, origin="model_tool"))
    (args,) = sent
    assert (args["limit"], args["namespace"]) == (50, NAMESPACE)
    assert {k: args[k] for k in PLAN} == PLAN


def test_a_corpus_search_reads_the_answers_own_namespace_whatever_the_model_sends(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    wide = {"query": "timeout", "namespace_scope": "all", "namespaces": ["acme-other"]}
    answer, _, _ = _answer(monkeypatch, [Turn(calls=[("loom_search", wide)]), ABSTAIN])
    assert answer.state is not None
    searches = [r for r in answer.state.receipts if r.op == "search.query"]
    # The host's planned search and the model's.
    assert len(searches) == 2
    for receipt in searches:
        scope = (receipt.arguments["namespace_scope"], receipt.arguments["namespaces"])
        assert scope == ("this", [])
        # The connection, the answer token's, names the namespace.
        assert "namespace" not in receipt.arguments


def test_the_corpus_tools_with_facets_and_sql_fit_their_prompt_budget(
    declared: Declared,
) -> None:
    offered = _tools().descriptors(corpus.roster(facets=True))
    assert {"loom_knowledge_query", "loom_insights_query"} <= {
        d["function"]["name"] for d in offered
    }
    # Counted as test_mcp_listing_budget.py counts a listing: four characters a token.
    assert len(json.dumps(offered, separators=(",", ":"))) // 4 <= 6_000


# ---- facet fields


def test_declared_facets_offer_the_facet_tool_and_list_the_fields(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    _, _, played = _answer(monkeypatch, [ABSTAIN])
    assert "loom_knowledge_query" in played.offered[0]
    system = played.system[0]
    assert f"\n{corpus_context.FACETS_LEAD}component, priority." in system
    assert "break documents down by facet with loom_knowledge_query" in _flat(system)
    # The answer's own namespace alone.
    assert declared.asked == [(ORG, [NAMESPACE])]


def test_unread_facets_leave_the_facet_tool_out_and_say_so(
    monkeypatch: pytest.MonkeyPatch, declared: Declared, caplog: pytest.LogCaptureFixture
) -> None:
    declared.answer = RuntimeError("facet rules unreachable")
    with caplog.at_level(logging.WARNING, logger=catalogue.__name__):
        for _ in range(2):
            _, _, played = _answer(monkeypatch, [ABSTAIN])
            assert "loom_knowledge_query" not in played.offered[0]
            assert corpus_context.FACETS_UNREAD in played.system[0]
            assert "loom_knowledge_query" not in played.system[0]
    # A failed read is not kept: the second answer read again.
    assert len(declared.asked) == 2
    # Each failure is a warning naming the error's class, never its text.
    logged = [r for r in caplog.records if r.name == catalogue.__name__]
    assert [(r.levelno, r.getMessage()) for r in logged] == 2 * [
        (logging.WARNING, "assistant facet fields unread: RuntimeError")
    ]


def test_no_declared_field_offers_no_facet_tool_and_adds_no_line(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    declared.answer = {}
    _, _, played = _answer(monkeypatch, [ABSTAIN])
    assert "loom_knowledge_query" not in played.offered[0]
    assert "Facet fields" not in played.system[0]


def test_the_facet_fields_are_kept_for_the_next_answer(declared: Declared) -> None:
    for _ in range(2):
        assert asyncio.run(catalogue.facet_fields(ORG, [NAMESPACE])) == ("component", "priority")
    assert len(declared.asked) == 1


def _render(
    fields: Sequence[str] | None, limit: int, cards: Sequence[Mapping[str, Any]] = (SOURCE,)
) -> str:
    return corpus_context.render_catalogue(
        cards, limit, more=False, nonce_of=prompt_fence.new_nonce, facet_fields=fields
    )


def test_the_facet_line_ends_the_catalogue() -> None:
    plain = _render((), 2_000)
    assert plain == corpus_context.render_catalogue(
        [SOURCE], 2_000, more=False, nonce_of=prompt_fence.new_nonce
    )
    listed = _render(["component", "priority"], 2_000)
    assert listed == f"{plain}\n{corpus_context.FACETS_LEAD}component, priority."
    assert _render(None, 2_000) == f"{plain}\n{corpus_context.FACETS_UNREAD}"


def test_facet_fields_past_their_share_of_the_bound_are_counted() -> None:
    fields = [f"field_{n:03}" for n in range(400)]
    for limit in (1_000, 4_000, 12_000):
        rendered = _render(fields, limit, cards=[SOURCE] * 3)
        assert len(rendered) <= limit
        line = rendered.rsplit("\n", 1)[-1]
        assert line.startswith(corpus_context.FACETS_LEAD) and len(line) < limit // 4
        listed, more = line.removeprefix(corpus_context.FACETS_LEAD).split(" and ")
        shown = listed.split(", ")
        assert shown == fields[: len(shown)]
        assert more == f"{len(fields) - len(shown)} more."


# ---- a facet count's citation


def _facet_receipt(result: dict[str, Any] = FACET_ROWS) -> Receipt:
    return Receipt("knowledge.query", {**PLAN, "limit": 50}, result, "model_tool", 4)


def test_a_fenced_plan_statement_verifies_against_its_receipt() -> None:
    (cited,) = citations_of(_fenced(PLAN_SQL), [_facet_receipt()])
    assert cited.verified and cited.complete
    another = PLAN_SQL.replace("ORDER BY c0", "ORDER BY c1")
    (other,) = citations_of(_fenced(another), [_facet_receipt()])
    assert not other.verified and other.reason == REASON_TEXT["not_read"]


def _counted(field: str, *, complete: bool = True) -> Receipt:
    """A facet count of `PLAN`'s shape grouped by `field`."""
    params = {**PLAN_PARAMS, "fq0": field, "fq2": f'["{field}"]'}
    receipt = {**FACET_ROWS["receipt"], "params": params}
    return _facet_receipt({**FACET_ROWS, "complete": complete, "receipt": receipt})


def test_a_plan_statement_run_with_different_fields_binds_neither_run() -> None:
    """A facet statement writes its fields and values as parameters, so two counts
    grouped by different fields return the same text, which names neither of them."""
    runs = [_counted("priority"), _counted("component", complete=False)]
    (cited,) = citations_of(_fenced(PLAN_SQL), runs)
    assert not cited.verified and cited.reason == REASON_TEXT["params_ambiguous"]
    assert not cited.complete


def test_a_plan_statement_run_twice_with_the_same_values_verifies() -> None:
    runs = [_counted("priority"), _counted("priority")]
    (cited,) = citations_of(_fenced(PLAN_SQL), runs)
    assert cited.verified and cited.complete


def test_a_result_without_its_statement_binds_no_citation() -> None:
    unread = {**FACET_ROWS, "receipt": {"plan": PLAN}}
    for text in (_fenced(""), _fenced(PLAN_SQL)):
        (cited,) = citations_of(text, [_facet_receipt(unread)])
        assert not cited.verified


def test_an_answer_over_found_facet_rows_must_cite_the_plan_statement() -> None:
    receipts = [_facet_receipt()]
    uncited = "Four tickets are high priority."
    assert evidence.support(uncited, receipts, []) == rule.UNSUPPORTED
    cited = f"{uncited}\n\n{_fenced(PLAN_SQL)}"
    assert evidence.support(cited, receipts, citations_of(cited, receipts)) == rule.SUPPORTED


def test_a_corpus_answer_counts_by_facet_and_cites_the_plan_statement(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    def answer(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return FACET_ROWS if name == "loom_knowledge_query" else {}

    text = f"Four tickets are high priority and two low.\n\n{_fenced(PLAN_SQL)}"
    _, events, _ = _answer(
        monkeypatch, [Turn(calls=[("loom_knowledge_query", PLAN)]), text], tools_answer=answer
    )
    event = _citations(events)
    assert event["support"] == rule.SUPPORTED
    assert [c["verified"] for c in event["citations"]] == [True]
    (counted,) = [s for s in event["steps"] if s["op"] == "knowledge.query"]
    assert (counted["label"], counted["statement"]) == ("Counting documents", PLAN_SQL)


# ---- names quoted from the answer's reads


def _fetching(name: str, _args: dict[str, Any]) -> dict[str, Any]:
    return FETCHED if name == "loom_fetch" else {}


def _fetch_then(text: str) -> list[Turn | str]:
    return [Turn(calls=[("loom_fetch", {"source_uri": DOC})]), text]


def test_names_quoted_from_a_read_are_not_unknown(
    monkeypatch: pytest.MonkeyPatch, declared: Declared, shipped: Path
) -> None:
    text = f"It is `session.timeout_ms`, read in `context.go` [doc:{DOC}]."
    _, events, _ = _answer(monkeypatch, _fetch_then(text), tools_answer=_fetching)
    event = _citations(events)
    assert (event["unknown_names"], event["support"]) == ([], rule.SUPPORTED)


def test_an_invented_name_stays_unknown(
    monkeypatch: pytest.MonkeyPatch, declared: Declared, shipped: Path
) -> None:
    text = f"Call `knowledge.frobnicate` to change `session.timeout_ms` [doc:{DOC}]."
    _, events, _ = _answer(monkeypatch, _fetch_then(text), tools_answer=_fetching, options=NO_RETRY)
    event = _citations(events)
    assert event["unknown_names"] == ["knowledge.frobnicate"]
    assert event["support"] == rule.UNSUPPORTED


def _refused(name: str, _args: dict[str, Any]) -> dict[str, Any] | Response:
    if name != "loom_fetch":
        return {}
    body = {"code": "VALIDATION_FAILED", "category": "input", "message": "no context.go here"}
    result = {"isError": True, "content": [], "structuredContent": body}
    return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})


def _missing(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"found": False, "source_uri": args["source_uri"]} if name == "loom_fetch" else {}


def test_a_name_only_a_refusal_a_miss_or_the_history_holds_stays_unknown(
    monkeypatch: pytest.MonkeyPatch, declared: Declared, shipped: Path
) -> None:
    text = "The timeout is set in `context.go`."
    _, events, _ = _answer(monkeypatch, _fetch_then(text), tools_answer=_refused, options=NO_RETRY)
    assert _citations(events)["unknown_names"] == ["context.go"]
    # A fetch that found nothing echoes the identifier it was sent, and read nothing.
    guessed = "kb://acme/server/context.go"
    missed: list[Turn | str] = [Turn(calls=[("loom_fetch", {"source_uri": guessed})]), text]
    _, events, _ = _answer(monkeypatch, missed, tools_answer=_missing, options=NO_RETRY)
    assert _citations(events)["unknown_names"] == ["context.go"]
    items = [
        {"found": False, "source_uri": guessed},
        {"found": None, "source_uri": guessed, "deferred": True},
    ]
    several = {"found": True, "source_uri": "", "items": items}
    unread = Receipt("knowledge.get", {}, several, "model_tool", 1)
    assert asyncio.run(citations.unknown_names(text, [unread])) == ["context.go"]
    said = [
        {"role": "user", "content": "Is it in `context.go`?"},
        {"role": "assistant", "content": "Yes, `context.go` holds it."},
    ]
    _, events, _ = _answer(monkeypatch, [text], history=said, options=NO_RETRY)
    assert _citations(events)["unknown_names"] == ["context.go"]


def test_a_name_only_a_search_that_found_nothing_holds_stays_unknown(shipped: Path) -> None:
    said = "Set `LOOM_FOO_BAR` to 1."
    # A code search that finds no file names the identifier it was sent in its reason.
    why = "no indexed file mentions the identifier 'LOOM_FOO_BAR': it is not defined"
    missed = {"results": [], "abstain": True, "abstain_reason": why}
    searched = Receipt("code.search", {"query": "LOOM_FOO_BAR"}, missed, "model_tool", 1)
    assert asyncio.run(citations.unknown_names(said, [searched])) == ["LOOM_FOO_BAR"]
    hit = {"results": [{"path": "deploy/env.sh", "snippet": "export LOOM_FOO_BAR=1"}]}
    found = Receipt("code.search", {"query": "LOOM_FOO_BAR"}, hit, "model_tool", 1)
    assert asyncio.run(citations.unknown_names(said, [found])) == []


def test_a_name_is_quoted_only_whole_and_in_its_case(shipped: Path) -> None:
    assert names.quoted(["context.go"], ["see mycontext.go and context.go.bak"]) == frozenset()
    assert names.quoted(["context.go"], ["Context.Go"]) == frozenset()
    assert names.quoted(["context.go"], ["edit context.go."]) == {"context.go"}
    assert names.quoted(["context.go"], ["(context.go)", "x"]) == {"context.go"}
    longer = Receipt("knowledge.get", {}, {"content": "see mycontext.go"}, "model_tool", 1)
    assert asyncio.run(citations.unknown_names("`context.go`", [longer])) == ["context.go"]
    nested = Receipt("knowledge.get", {}, {"sections": [{"text": "in context.go"}]}, "m", 1)
    assert asyncio.run(citations.unknown_names("`context.go`", [nested])) == []


def test_a_name_the_call_wrote_stays_unknown_where_its_result_echoes_it(shipped: Path) -> None:
    said = "Set `LOOM_FOO_BAR` to 1."
    sent: dict[str, Any] = {
        "sql": "SELECT count() FROM docs_x",
        "doc_sets": {"x": {"contains": "LOOM_FOO_BAR"}},
    }
    ran = statement_of(sent["sql"], sent["doc_sets"])
    assert "LOOM_FOO_BAR" in ran
    # The statement, and a column ClickHouse names by its expression, echo the call.
    column = {"name": "countIf(like(body, '%LOOM_FOO_BAR%'))", "type": "UInt64"}
    counted = {"statement": ran, "columns": [column], "rows": [[0]]}
    where = [{"column": {"column": "priority"}, "op": "eq", "value": "LOOM_FOO_BAR"}]
    plan = _facet_plan(**PLAN, where=where)
    receipt = {**FACET_ROWS["receipt"], "plan": plan, "params": {"p0": "LOOM_FOO_BAR"}}
    later = {"cut": {"reason": "budget", "next": {"arguments": {"query": "LOOM_FOO_BAR"}}}}
    echoed = [
        Receipt("insights.query", sent, counted, "model_tool", 1),
        Receipt("knowledge.query", plan, {**FACET_ROWS, "receipt": receipt}, "model_tool", 1),
        Receipt("search.query", {"query": "LOOM_FOO_BAR"}, later, "model_tool", 1),
    ]
    assert asyncio.run(citations.unknown_names(said, echoed)) == ["LOOM_FOO_BAR"]
    # A row the statement read is what the read returned.
    found = Receipt("insights.query", sent, {**counted, "rows": [["LOOM_FOO_BAR"]]}, "m", 1)
    assert asyncio.run(citations.unknown_names(said, [found])) == []


def test_a_name_the_search_was_sent_stays_unknown_where_a_section_echoes_it(
    shipped: Path,
) -> None:
    said = "Set `LOOM_FOO_BAR` to 1."
    asked = "How do I set LOOM_FOO_BAR?"
    # The memory section's next page repeats the query, as does the next page of a
    # listing ordered by date, and an option served otherwise repeats what was sent.
    memory = fanout.memory_section({"results": [], "next_page": "p1"}, asked, NAMESPACE)
    assert memory["cut"]["next"]["arguments"]["query"] == asked
    narrowed = Applied(field="contains", requested="LOOM_FOO_BAR", served=None)
    memory["applied"] = [narrowed.model_dump(mode="json")]
    listing = NextCall(op="search.query", arguments={"query": asked, "order": "recent"})
    later = Cut(reason="limit", next=listing).model_dump(exclude_none=True)
    knowledge = {"results": [], "cut": later}
    result = {"memory": memory, "knowledge": knowledge}
    searched = Receipt("search.query", {"query": asked}, result, "model_tool", 1)
    assert asyncio.run(citations.unknown_names(said, [searched])) == ["LOOM_FOO_BAR"]
    # A hit of a section is what the search read.
    hit = {**knowledge, "results": [{"source_uri": DOC, "text": "LOOM_FOO_BAR=1"}]}
    found = Receipt("search.query", {"query": asked}, {**result, "knowledge": hit}, "m", 1)
    assert asyncio.run(citations.unknown_names(said, [found])) == []


# ---- the corpus abstention


def _searched(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
    leg = LegCoverage(leg="knowledge", state="searched", hits=0)
    coverage = present_coverage([leg], empty=True, view="summary").model_dump(mode="json")
    return {"memory": {"results": []}, "knowledge": {"results": []}, "coverage": coverage}


def test_a_corpus_abstention_reads_as_none_with_what_it_searched(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    search = {"query": "refund window", "sources": ["handbook", "tickets"]}
    answer, events, _ = _answer(
        monkeypatch, [Turn(calls=[("loom_search", search)]), ABSTAIN], tools_answer=_searched
    )
    event = _citations(events)
    assert (event["support"], event["citations"]) == (rule.NONE, [])
    assert "handbook, tickets" in event["searched"]
    assert [leg["leg"] for leg in event["coverage"]["legs"]] == ["knowledge"]
    assert (answer.support, answer.searched) == (event["support"], event["searched"])


@pytest.mark.parametrize(
    "text",
    [
        "Nothing stored in Loom answers this.",
        "The indexed sources do not answer this.",
        "Searched: handbook.\n\n**The indexed sources do not answer this**",
        "the  indexed sources do NOT answer\nthis",
    ],
)
def test_either_abstention_sentence_reads_as_none(text: str) -> None:
    assert rule.is_abstention(text)
    ran = frozenset({"search.query"})
    calls = rule.RunCalls(returned=frozenset(), ran=ran)
    support = rule.support_of([], text=text, calls=calls, citable=ran, no_data=frozenset())
    assert support == rule.NONE


# ---- the corpus block


def test_the_corpus_block_names_the_counting_tools_it_offers_and_no_statement() -> None:
    base = {"search.query": "loom_search", "knowledge.get": "loom_fetch"}
    counting = {"insights.query": "loom_insights_query", "knowledge.query": "loom_knowledge_query"}
    both = _flat(instructions.corpus_block({**base, **counting}))
    assert (
        "Count documents by what their text holds with loom_insights_query and doc_sets, and "
        "break documents down by facet with loom_knowledge_query, in one plan grouped by "
        "every field the question compares, never a plan per field or value; cite the "
        "statement each result returns in a fenced sql block. When a document set reports "
        'truncated, say the count is a lower bound ("at least N"). When a result reports '
        "truncated, say more rows matched than it lists."
    ) in both
    facets = _flat(instructions.corpus_block({**base, "knowledge.query": "kq"}))
    assert (
        "Break documents down by facet with kq, in one plan grouped by every field the "
        "question compares, never a plan per field or value; cite the statement each result "
        "returns in a fenced sql block. When a result reports truncated, say more rows "
        "matched than it lists."
    ) in facets
    # A facet count is exact whatever its result left out: only a document set's is a
    # lower bound.
    assert "doc_sets" not in facets and "lower bound" not in facets
    neither = _flat(instructions.corpus_block(base))
    assert "lower bound" not in neither and "fenced sql" not in neither
    for block in (both, facets, neither):
        assert block.endswith(
            "When the indexed sources do not answer, say which sources you searched and end "
            "with: The indexed sources do not answer this."
        )
        assert rule.CORPUS_ABSTENTION in block.casefold()
        # No statement: the model writes each one from what the catalogues hold.
        assert "select" not in block.casefold()
