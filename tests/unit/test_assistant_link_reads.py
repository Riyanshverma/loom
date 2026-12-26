"""The assistant's fetch tool reads links: it offers `links` without the nested options
the MCP listing hides; a call with `links` is sent with them, its receipt keeps them, and
its graph, the answer's events and its completion hold nothing the asker may not read and
no lead link; the `next` of a cut graph or of a hub is accepted as the server built it,
`fields` included; and neither a graph node nor a read of the graph alone verifies a
citation of a document the answer did not read."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.assistant.api.models import AskOptions
from server.assistant.app import runtime, tools
from server.assistant.domain.answer_set import AnswerSet
from server.core.errors import AssistantUpstreamError
from server.core.read_envelope import ReplyBudget, bind_budget
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import document_reads, source_access
from server.knowledge.store import documents
from server.settings import settings
from server.transport.next_render import continuation_places, mcp_listing, render_nexts
from tests.fixtures.links.link_world import ORG, LinkWorld
from tests.unit._assistant_script import Turn, citations_of, run_answer, tool_call, unlabelled

NS = "pub"
ISSUE, FIX = "issues/101.md", "changes/7.md"
BACKPORTS = ("changes/8.md", "changes/9.md")
# A backport in a namespace the asker does not read, and one in theirs they may not read.
ELSEWHERE, WITHHELD = "changes/10.md", "changes/11.md"
# An item the issue links to by a lead, which a walk under the default authority leaves out.
LEAD = "notes/maybe-related.md"
# What the answer never names: each unread item's address and title.
UNREAD = (
    ELSEWHERE,
    "Backport to the private line",
    WITHHELD,
    "Backport held back",
    LEAD,
    "Possibly related note",
)
BUDGET = settings.assistant_max_tool_result_chars - tools.RESULT_HEADROOM_CHARS


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    """An issue, the change that fixes it and four backports of that change, two of which
    the asker cannot read, and a lead from the issue, read whole as `knowledge.get` reads
    a live document."""
    w = LinkWorld()
    w.install(monkeypatch)
    for uri in (ISSUE, FIX, *BACKPORTS):
        w.doc(uri)
    w.doc(ELSEWHERE, ns="restricted", title=UNREAD[1])
    w.doc(WITHHELD, title=UNREAD[3])
    w.doc(LEAD, title=UNREAD[5])
    w.withheld.add((NS, WITHHELD))
    w.link(FIX, FIX, ISSUE, relation="fixes")
    for b in BACKPORTS:
        w.link(b, b, FIX, relation="backports")
    w.link(ELSEWHERE, ELSEWHERE, FIX, ns="restricted", relation="backports")
    w.link(WITHHELD, WITHHELD, FIX, relation="backports")
    w.link(ISSUE, ISSUE, LEAD, authority="lead")

    async def own(org: str, namespace: str, uri: str, **_: Any) -> Any:
        return w.seed_row(uri, ns=namespace) if (namespace, uri) in w.heads else None

    async def prepare(org: str, namespaces: list[str], **kw: Any) -> Any:
        plan = await w.prepare(org, namespaces, **kw)
        plan.marked = False
        return plan

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", own)
    return w


async def served(arguments: dict[str, Any]) -> dict[str, Any]:
    """What the assistant connection's `loom_fetch` answers `arguments`: the op's answer
    within the call's reply budget, each `next` named as that connection calls it."""
    with bind_budget(ReplyBudget(arguments.get("reply_chars"), "call")):
        out = await document_reads.handle_knowledge_get(KnowledgeGetInput(**arguments))
    listing = mcp_listing("assistant", None)
    rendered: dict[str, Any] = render_nexts(
        out.model_dump(mode="json"), continuation_places("knowledge.get"), lambda: listing
    )
    return rendered


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, world: LinkWorld) -> list[dict[str, Any]]:
    """The arguments of each call the answer's tools send, answered by `served`."""
    calls: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        assert name == "loom_fetch"
        calls.append(args)
        return await served(args)

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    return calls


def addresses(graph: dict[str, Any]) -> set[str]:
    return {n["address"] for n in graph["nodes"]}


def node(graph: dict[str, Any], address: str) -> dict[str, Any]:
    return next(n for n in graph["nodes"] if n["address"] == address)


def test_the_fetch_tool_offers_links_without_the_options_the_listing_hides() -> None:
    (fetch,) = tools.Tools(ORG, NS, "t", "r").descriptors({"knowledge.get"})
    schema = fetch["function"]["parameters"]
    assert set(schema["properties"]) == {"source_uri", "chars", "lines", "revision", "links"}
    assert set(schema["$defs"]["LinksRequest"]["properties"]) == {
        "relations",
        "direction",
        "depth",
        "limit",
        "cursor",
    }
    assert "x-mcp-hidden" not in json.dumps(fetch)


async def test_a_links_read_keeps_links_in_its_receipt_and_serves_only_what_the_asker_reads(
    sent: list[dict[str, Any]],
) -> None:
    answer = tools.Tools(ORG, NS, "answer-token", "run-1")

    record = await tool_call(
        answer, "loom_fetch", {"source_uri": ISSUE, "links": {"depth": 2}}, origin="model_tool"
    )

    assert sent == [
        {
            "source_uri": ISSUE,
            "links": {"depth": 2},
            "reply_chars": BUDGET,
            "org": ORG,
            "namespace": NS,
        }
    ]
    assert record.outcome == "ok" and record.receipt is not None
    assert record.receipt.arguments["links"] == {"depth": 2}
    graph = record.receipt.result["graph"]
    assert addresses(graph) == {ISSUE, FIX, *BACKPORTS}
    # The fix's links are counted as the asker reads them: the issue and two backports.
    assert node(graph, FIX)["degree"] == 3
    held = json.dumps([record.arguments, record.result, record.receipt.result])
    assert [u for u in UNREAD if u in held] == []


def test_an_answer_that_walks_links_names_nothing_the_asker_cannot_read(
    monkeypatch: pytest.MonkeyPatch, world: LinkWorld
) -> None:
    """The answer cites the issue it read, and neither its events nor its completion name
    an unread item; a graph node it did not read verifies no citation."""
    call = {"source_uri": ISSUE, "links": {"depth": 2}}
    expected = {**call, "reply_chars": BUDGET, "org": ORG, "namespace": NS}
    walked = asyncio.run(served(expected))
    assert addresses(walked["graph"]) == {ISSUE, FIX, *BACKPORTS}

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name != "loom_fetch":
            return {"results": []}
        assert args == expected
        return walked

    text = f"The fix is {FIX}, backported twice. [doc:{ISSUE}] [doc:{FIX}]"
    done, events = run_answer(
        monkeypatch,
        "Which change fixes the issue, and where was it backported?",
        turns=[Turn(calls=[("loom_fetch", call)]), text],
        tools_answer=answer,
        ticket=runtime.Ticket(
            ORG, NS, "answer-token", 1, "viewer", AnswerSet(NS, (NS,)), reader_digest="reader"
        ),
        # The unread citation stays in the one text the model writes.
        options=AskOptions(citation_retry=False),
    )

    assert done.state is not None
    [receipt] = [r for r in done.state.receipts if r.op == "knowledge.get"]
    assert receipt.arguments["links"] == {"depth": 2}
    assert any(e.get("object") == "loom.done" for e in events if isinstance(e, dict))
    held = json.dumps([events, [r.result for r in done.state.receipts]])
    assert [u for u in UNREAD if u in held] == []
    cited = {c.ref: c.verified for c in done.citations}
    assert cited == {ISSUE: True, FIX: False}


@pytest.mark.parametrize(
    ("setting", "value"),
    [("knowledge_links_traverse_max_nodes", 2), ("knowledge_links_hub_degree", 2)],
)
async def test_the_next_of_a_cut_graph_or_hub_is_sent_as_the_server_built_it(
    sent: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, setting: str, value: int
) -> None:
    """A graph cut at the node cap, and a hub, the fix past two links, each name a `next`
    that asks for the graph alone: the call is sent with its `fields`, and walks on to a
    backport the first answer did not reach. A call that names `fields` no reply named is
    refused."""
    monkeypatch.setattr(settings, setting, value)
    answer = tools.Tools(ORG, NS, "answer-token", "run-1")
    first = await tool_call(
        answer, "loom_fetch", {"source_uri": ISSUE, "links": {"depth": 2}}, origin="model_tool"
    )
    graph = first.result["graph"]
    cut = graph.get("cut") or node(graph, FIX)["cut"]
    assert cut["next"]["tool"] == "loom_fetch"
    handed = cut["next"]["arguments"]
    assert handed["fields"] == ["source_uri"]

    rest = await tool_call(answer, "loom_fetch", handed, origin="model_tool")

    assert rest.outcome == "ok" and sent[-1]["fields"] == ["source_uri"]
    assert set(BACKPORTS) & (addresses(rest.result["graph"]) - addresses(graph))
    assert "content" not in rest.result
    unhanded = {"source_uri": FIX, "links": {"depth": 1}, "fields": ["source_uri"]}
    with pytest.raises(AssistantUpstreamError, match="outside its bounded schema"):
        await tool_call(answer, "loom_fetch", unhanded, origin="model_tool")


def test_neither_a_graph_node_nor_a_read_of_the_graph_alone_verifies_a_citation() -> None:
    graph = {"nodes": [{"address": FIX, "title": FIX, "kind": "document", "hop": 1}]}
    links = {"depth": 1}
    read = {"source_uri": ISSUE, "namespace": NS, "links": links}
    whole = {"found": True, "source_uri": ISSUE, "content": "text", "graph": graph}
    alone = {**read, "source_uri": FIX, "fields": ["source_uri"]}
    receipts = [
        tools.Receipt("knowledge.get", read, whole, "model_tool", 1),
        tools.Receipt("knowledge.get", alone, {"found": True, "source_uri": FIX}, "model_tool", 1),
    ]

    cited = citations_of(f"[doc:{ISSUE}] [doc:{FIX}]", receipts)

    assert [(c.ref, c.verified) for c in cited] == [(ISSUE, True), (FIX, False)]
