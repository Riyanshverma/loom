"""Ask AI over a composite read on the test's own ClickHouse, in this process: the real
operations, gates and handlers serve the answer's tools and every other call, and a
scripted model asks and writes.

Over the linked corpus (`tests/fixtures/linked_corpus.py`), its `fixed_by` and `backport`
links stated strong, the first two issues of `eng` carry the facet `status: blocker`, and
`blocker_fixes` (`tests/fixtures/composite_decl.py`, with its part `ops_target`, a fetch
of the runbook of `ops`) is set by an admin of `eng` and approved by a person. The release
lead and the bot read `eng` and not `ops`. An answer plans no read before its model's, so
each read it cites is one the model asked for.

- An answer over `eng` calls the composite once and cites each blocker from the search
  part's hits, their fixes from the fetch part `fixes` and the fixes' backport lines from
  the graph of the fetch part `lines`, and the change counts by the query part's marker.
  Every citation verifies, the part outside the lead's reach answers `not_found` as it
  does to a direct call, and nothing of it is in the answer.
- The release lead's journey: before the approval the answer is offered no `loom_query`,
  and a fetch of a blocker with its links reads the blocker alone, so the changes it
  links to verify no citation; after it, the answer above. The bot, over MCP on the
  `context` listing, lists the blockers on the release board with an empty query, fetches
  them with their fixes and backports in one call, then gets both from one composite
  call.

Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence
from typing import Any

import httpx
import jsonschema
import pytest
import pytest_asyncio
from pydantic import BaseModel

from server.assistant.api.models import NO_OPTIONS
from server.assistant.app import runtime, tools
from server.assistant.domain import corpus as corpus_answers
from server.assistant.domain.answer_set import AnswerSet
from server.auth.jwt import AuthInfo, mint_token
from server.knowledge.api.models_composite import CompositeListOutput, CompositeSetOutput
from server.knowledge.api.models_knowledge import KnowledgeGetOutput
from server.knowledge.app import github_boards, item_links_write
from server.knowledge.app import source_profile as profiles
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    board_asserter,
)
from server.knowledge.domain.kinds import github_boards as boards
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.store import sources as sources_store
from server.live.api.models import CompositePart, LiveQueryOutput
from server.llm import agent as model
from server.memory.api.models_loom_search import SearchOutput
from server.operations.base import Role
from server.settings import settings
from server.transport.mcp_schemas import structured_output_schema
from tests.fixtures import linked_corpus as corpus
from tests.fixtures.composite_decl import composite_decl
from tests.integration import _in_process, _mirrored_copy
from tests.integration._resources import as_caller, unique_org
from tests.integration.test_link_target_checks import open_fleet as open_fleet  # the fixture
from tests.unit._assistant_script import ScriptedModel, Turn

pytestmark = pytest.mark.usefixtures("ch_target_required")

ENG, OPS = corpus.ENG, corpus.OPS
NAME = "blocker_fixes"
COMPOSITE = f"{ENG}/composite/{NAME}"
BLOCKERS = corpus.ISSUES[:2]
# Each blocker's fix, and the backport line the second fix carries on to.
FIXES = corpus.CHANGES[:2]
LINES = corpus.CHANGES[2:]
BOARD = boards.board_address(boards.BoardId("acme", 7))
QUESTION = "What blocks the release, and where are its fixes backported?"
# What the answer never names: the runbook of `ops`, its title and its text.
UNREAD = (corpus.OPS_TARGET, "Runbook", "The on-call runbook.")
# An empty topic lists the blockers newest first, as the board listing does.
PARAMS = {"topic": ""}
# The facets tracker_a declares: the change's target branch and the issue's status.
FACETS = SourceProfile.model_validate(
    {
        "facets": [
            {
                "id": field,
                "field": field,
                "type": "keyword",
                "rule": {"kind": "field", "path": field},
            }
            for field in ("target_branch", "status")
        ]
    }
)


class _Org:
    """The test's org over the server in this process: tokens, op calls and MCP calls."""

    def __init__(self, client: httpx.AsyncClient, org: str) -> None:
        self.client, self.org = client, org

    def token(self, subject: str, role: str, *, person: bool = True) -> str:
        """A token of `eng` alone for `role`, a person's or a service account's."""
        return mint_token(
            subject, self.org, [ENG], [role], is_service_account=not person, ttl_seconds=7200
        )

    async def op(self, bearer: str, name: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """`name`'s answer to `body`, which the server answered 200."""
        r = await self.client.post(
            f"/v1/{name}",
            json={"org": self.org, "namespace": ENG, **body},
            headers={"Authorization": f"Bearer {bearer}"},
            timeout=120.0,
        )
        assert r.status_code == 200, f"{name}: {r.text[:800]}"
        return dict(r.json())

    async def tool(
        self, bearer: str, name: str, arguments: Mapping[str, Any], output: type[BaseModel]
    ) -> dict[str, Any]:
        """The structured answer of the MCP tool `name` on the `context` listing, checked
        against the output schema MCP derives from `output`, its op's output model: a lean
        answer leaves out empty and default values, which the model itself requires."""
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"namespace": ENG, **arguments}},
        }
        headers = {
            "Authorization": f"Bearer {bearer}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        r = await self.client.post("/mcp?toolset=context", json=body, headers=headers, timeout=120)
        assert r.status_code == 200, r.text[:800]
        result = r.json()["result"]
        assert result["isError"] is False, str(result)[:800]
        structured = dict(result["structuredContent"])
        schema = jsonschema.Draft202012Validator(structured_output_schema(output))
        errors = [f"{list(e.absolute_path)}: {e.message}" for e in schema.iter_errors(structured)]
        assert errors == [], errors
        return structured


@pytest_asyncio.fixture
async def served(
    monkeypatch: pytest.MonkeyPatch, open_fleet: None, ch_client: Any
) -> AsyncIterator[_Org]:
    """The seeded org on the server in this process, whose app the answer's tools reach."""
    async with _in_process.application(monkeypatch) as app:
        monkeypatch.setattr(tools, "_app", app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            o = _Org(client, unique_org("composite-ask"))
            await _seed(o.org, ch_client)
            yield o


async def _seed(org: str, ch_client: Any) -> None:
    """The corpus with `fixed_by` and `backport` as `eng`'s relations, stated strong, the
    facets tracker_a declares, and each blocker's `status` facet value."""
    version = time.time_ns() - 3600 * 10**9
    c = await corpus.seed(org, ch_client, version=version)
    corpus.add_fix_lines(ch_client, c)
    corpus.strong_fix_links(ch_client, c)
    src = await sources_store.get_source(org, ENG, corpus.TRACKER_A)
    assert src is not None
    admin = AuthInfo(
        subject="ops@example.com",
        org=org,
        namespaces=(ENG,),
        roles=(Role.ADMIN,),
        is_service_account=True,
    )
    await as_caller(admin, lambda: profiles.apply(src, FACETS))
    blockers = [corpus.facet(org, uri, "status", "blocker", version) for uri in BLOCKERS]
    corpus.insert(ch_client, "loom.document_facets", blockers)


async def _declared(o: _Org) -> str:
    """`blocker_fixes` with `ops_target` set by an admin of `eng`, checked first: its
    digest, pending."""
    admin = o.token("ada@example.com", "admin", person=False)
    decl = composite_decl(cross_namespace=True)
    checked = CompositeSetOutput.model_validate(
        await o.op(admin, "knowledge.composite.set", {**decl, "dry_run": True})
    )
    assert not checked.stored and [p.id for p in checked.parts] == [p["id"] for p in decl["parts"]]
    assert all(p.valid for p in checked.parts), checked.parts
    stored = CompositeSetOutput.model_validate(await o.op(admin, "knowledge.composite.set", decl))
    assert (stored.stored, stored.state, stored.digest) == (True, "pending", checked.digest)
    listed = CompositeListOutput.model_validate(
        await o.op(admin, "knowledge.composite.list", {"name": NAME, "include_pending": True})
    )
    assert [(c.digest, c.state) for c in listed.composites] == [(stored.digest, "pending")]
    return stored.digest


async def _approved(o: _Org, digest: str) -> None:
    """`digest` approved by a person who administers `eng`."""
    person = o.token("pat@example.com", "admin")
    body = {"name": NAME, "digest": digest}
    assert (await o.op(person, "knowledge.composite.approve", body))["state"] == "approved"


class _Writer(ScriptedModel):
    """A scripted model that asks for `calls`, then writes its answer from the tool
    results it read (`write`), as a model writes from what it read, each correction turn
    the same text again."""

    def __init__(
        self,
        calls: Sequence[tuple[str, Mapping[str, Any]]],
        write: Callable[[list[dict[str, Any]]], str],
    ) -> None:
        super().__init__([Turn(calls=calls)])
        self.write = write

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        if len(self.turns) == len(self.requests):
            self.turns.append(Turn(text=self.write(_read(messages))))
        async for text in super().stream(messages, tools, max_tokens, turn):
            yield text


def _read(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The results of the tool messages of a request that are JSON objects."""
    found: list[dict[str, Any]] = []
    for message in messages:
        if message["role"] != "tool":
            continue
        try:
            result = json.loads(message["content"])
        except (TypeError, ValueError):
            continue
        if isinstance(result, dict):
            found.append(result)
    return found


async def _ask(
    o: _Org, monkeypatch: pytest.MonkeyPatch, bearer: str, played: _Writer
) -> tuple[runtime.Answer, list[Any]]:
    """One answer over `eng` under `bearer`, the release lead's token, streamed as the
    chat route streams it, `played` answering its model turns: the answer and the events
    a client reads."""
    for name, value in {
        "assistant_enabled": True,
        "assistant_provider": "fake",
        "assistant_model": "",
        "assistant_price_model": "",
        "assistant_max_context_bytes": 200_000,
        "assistant_max_tokens": 1_000_000,
        # Room in the composite's reply for each of its parts, a fetch's graph included.
        "assistant_max_tool_result_chars": 60_000,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(model, "model_for", lambda *_: played)
    # No read before the model's own, so each read the answer cites is one it asked for.
    monkeypatch.setattr(corpus_answers, "plan", lambda _question: [])

    async def affordable(*_: Any) -> None:
        return None

    monkeypatch.setattr(runtime, "_afford", affordable)
    ticket = runtime.Ticket(
        o.org, ENG, bearer, 1, "viewer", AnswerSet(ENG, (ENG,)), reader_digest=uuid.uuid4().hex
    )
    answer = runtime.Answer(ticket.answer_set)
    events: list[Any] = []
    async for chunk in runtime.stream(
        ticket, [{"role": "user", "content": QUESTION}], answer, options=NO_OPTIONS
    ):
        data = chunk.decode().removeprefix("data: ").strip()
        events.append(data if data == "[DONE]" else json.loads(data))
    return answer, events


def _citations(events: list[Any]) -> list[dict[str, Any]]:
    (done,) = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    return list(done["citations"])


def _parts(entry: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["id"]: p for p in entry["parts"]}


def _hits(result: Mapping[str, Any]) -> list[str]:
    """The addresses of a search result's document hits, in rank order."""
    return [h["source_uri"] for h in result["knowledge"]["results"]]


def _linked(result: Mapping[str, Any]) -> list[str]:
    """The addresses a fetch result's links reached past the items it read."""
    return [n["address"] for n in result["graph"]["nodes"] if n.get("hop", 0) >= 1]


def _cite_parts(results: list[dict[str, Any]]) -> str:
    """The answer a model writes from a composite call's parts: each blocker by its hit,
    each fix and each backport line by the fetch parts' linked items, and the change counts
    by the query part's marker."""
    (live,) = [r for r in results if "calls" in r]
    parts = _parts(live["calls"][0])
    blockers = " ".join(f"[doc:{uri}]" for uri in _hits(parts["blockers"]["result"]))
    fixes = " ".join(f"[doc:{uri}]" for uri in _linked(parts["fixes"]["result"]))
    lines = " ".join(f"[doc:{uri}]" for uri in _linked(parts["lines"]["result"]))
    return (
        f"The release is blocked by {blockers}. They are fixed by {fixes}, backported in "
        f"{lines}. Changes per branch: {parts['branches']['cite']}."
    )


async def _answered_from_parts(
    o: _Org, monkeypatch: pytest.MonkeyPatch, digest: str
) -> runtime.Answer:
    """The answer that cites the composite's parts (`_cite_parts`), checked: one call of
    the approved digest, every citation verified, and the part outside the lead's reach
    `not_found` as it is to a direct call, with nothing of it in the answer."""
    lead = o.token("lead@example.com", "viewer")
    call = {"calls": [{"id": "1", "op": COMPOSITE, "params": PARAMS}]}
    played = _Writer([("loom_query", call)], _cite_parts)
    answer, events = await _ask(o, monkeypatch, lead, played)
    assert "loom_query" in played.offered[0]
    assert answer.state is not None
    (receipt,) = [r for r in answer.state.receipts if r.op == "live.query"]
    (entry,) = receipt.result["calls"]
    assert entry["composite"]["digest"] == digest
    cited = _citations(events)
    assert [c["text"] for c in cited if not c["verified"]] == []
    refs = {c["ref"] for c in cited if c["kind"] == "doc"}
    assert refs == {*BLOCKERS, *FIXES, *LINES}, refs
    assert {c["operation"] for c in cited if c["kind"] == "live"} == {f"{COMPOSITE}#branches"}

    direct = LiveQueryOutput.model_validate(
        await o.op(lead, "live.query", {"calls": [{"op": COMPOSITE, "params": PARAMS}]})
    )
    (called,) = direct.calls
    assert called.parts is not None
    held = {p.id: p for p in called.parts}["ops_target"]
    read = CompositePart.model_validate(_parts(entry)["ops_target"])
    assert held.status == "not_found" and read == held
    shown = json.dumps(events)
    assert [text for text in UNREAD if text in shown] == []
    return answer


async def test_an_answer_cites_each_part_of_one_composite_call_and_nothing_out_of_reach(
    served: _Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = await _declared(served)
    await _approved(served, digest)
    await _answered_from_parts(served, monkeypatch, digest)


async def _board_links(org: str, ch_client: Any) -> None:
    """The release board, stored in `eng` with its lookup alias, as the board source
    stores its item, and its `member_of` link from each blocker, written as the board
    listing's sync writes them (`github_boards`), under the board's asserter."""
    await _mirrored_copy.document(org, ENG, BOARD, "The release board.", title="Release")
    alias = corpus.lookup(org, ENG, BOARD, time.time_ns() - 3600 * 10**9)
    corpus.insert(ch_client, "loom.address_aliases", [alias])
    asserter = board_asserter(f"{corpus.TRACKER_A}/acme/7")
    owned = [
        item_links_write.Asserted(
            ItemRef(org, ENG, uri, 1, corpus.TRACKER_A),
            [
                LinkAssertion(
                    boards.RELATION,
                    uri,
                    BOARD,
                    Basis.DECLARED,
                    Authority.STRONG,
                    asserter,
                    {boards.STATUS_ATTRIBUTE: "Blocked"},
                    authority_rule=boards.AUTHORITY_RULE,
                )
            ],
        )
        for uri in BLOCKERS
    ]
    counts = await item_links_write.assert_batch(
        owned, writer=github_boards.BOARD_WRITER, asserters=asserter
    )
    assert counts.written == len(BLOCKERS), counts


def _cite_links(results: list[dict[str, Any]]) -> str:
    """The answer a model writes from one fetch with links: the blocker it read, and the
    changes its links reached."""
    (fetched,) = [r for r in results if "graph" in r]
    linked = " ".join(f"[doc:{uri}]" for uri in _linked(fetched))
    return f"[doc:{fetched['source_uri']}] is fixed by, and backported in: {linked}."


async def test_a_release_lead_gets_open_blockers_with_fixes_and_backports_from_one_composite_call(
    served: _Org, monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    o = served
    await _board_links(o.org, ch_client)
    digest = await _declared(o)

    # 1b. Before the approval the catalogue holds no card of the composite, so the answer
    # is offered no `loom_query`. One fetch of a blocker with its links reads that blocker
    # alone: it verifies, and the changes the links reached, its fix and that fix's
    # backport, which it did not read, verify nothing.
    lead = o.token("lead@example.com", "viewer")
    links = {"depth": 2, "relations": [corpus.FIXED_BY, corpus.BACKPORT]}
    fetch = {"namespace": ENG, "source_uri": BLOCKERS[0], "links": links}
    played = _Writer([("loom_fetch", fetch)], _cite_links)
    answer, events = await _ask(o, monkeypatch, lead, played)
    assert "loom_query" not in played.offered[0]
    assert answer.state is not None
    assert [r.op for r in answer.state.receipts if r.origin == "model_tool"] == ["knowledge.get"]
    verified = {c["ref"]: c["verified"] for c in _citations(events)}
    assert verified == {BLOCKERS[0]: True, **dict.fromkeys(FIXES, False)}
    assert [text for text in UNREAD if text in json.dumps(events)] == []
    await _approved(o, digest)

    # 1. The same question once approved: one composite call, each part cited.
    asked = await _answered_from_parts(o, monkeypatch, digest)
    assert asked.state is not None
    ran = [r.op for r in asked.state.receipts if r.origin == "model_tool"]

    # 2. The bot lists the board's blockers with an empty query, newest first.
    bot = o.token("release-bot", "viewer", person=False)
    listed = await o.tool(
        bot,
        "loom_search",
        {
            "query": "",
            "linked_to": {"address": BOARD, "relations": [boards.RELATION]},
            "facets": {"status": "blocker"},
        },
        SearchOutput,
    )
    # The corpus dates the first blocker newest, so a listing oldest first, or one whose
    # date ties fell to its address order, reads them the other way round.
    on_board = _hits(listed)
    assert on_board == list(BLOCKERS)
    assert {a["field"]: a["served"] for a in listed["applied"]}.get("order") == "recent"

    # 3. One fetch of the listed blockers with their fixes and the fixes' backports.
    walked = await o.tool(
        bot,
        "loom_fetch",
        {
            "items": [{"source_uri": uri} for uri in on_board],
            "links": {"depth": 2, "relations": [corpus.FIXED_BY, corpus.BACKPORT]},
        },
        KnowledgeGetOutput,
    )
    edges = [(e["from"], e["relation"], e["to"]) for e in walked["graph"]["edges"]]
    assert len(edges) == len(set(edges))
    changes = set(_linked(walked))
    assert changes == {*FIXES, *LINES}

    # 4. One composite call answers both: the blockers listed, their fixes and backports.
    query = {"calls": [{"op": COMPOSITE, "params": PARAMS}]}
    queried = await o.tool(bot, "loom_query", query, LiveQueryOutput)
    (entry,) = queried["calls"]
    parts = _parts(entry)
    assert _hits(parts["blockers"]["result"]) == on_board
    reached = {*_linked(parts["fixes"]["result"]), *_linked(parts["lines"]["result"])}
    assert reached == changes
    assert parts["ops_target"]["status"] == "not_found"

    # The outcome: the open blockers with their fixes and backport lines came from one
    # composite call, in the answer as for the bot, where the listing and the fetch took
    # two.
    assert ran == ["live.query"]
