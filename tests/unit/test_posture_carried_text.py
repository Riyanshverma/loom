"""A model call that sends text another namespace stores is judged by that namespace too
(`endpoint_posture.carrying`): a restricted namespace's text never reaches a keyless
plain-HTTP endpoint, and an ordinary namespace's call still goes. Each path degrades on a
hold as it does for any other failure of that call."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.assistant.app.tools import Tools
from server.core.errors import ModelEndpointInsecure
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.llm import customer
from server.observability import degradations
from server.settings import settings

# the app, imported at collection: its wiring installs the directory `sent` replaces
from tests.unit import mcp_probe as mcp_probe
from tests.unit._assistant_script import passing_check, tool_call, unlabelled
from tests.unit.bisect_world import (
    SRC,
    STATS,
    BisectRepo,
    BisectSource,
    WindowSource,
    issue_record,
    scan_prs,
    window_row,
)
from tests.unit.code_search_world import ISSUE, ChunkRepo, Embedder, PickModel
from tests.unit.posture_world import (
    EMBED_URL,
    LLM_URL,
    ORG,
    WireLLM,
    code_unit,
    memory_hit,
    wire_client,
)
from tests.unit.posture_world import assistant as assistant  # the fixture
from tests.unit.posture_world import reranker as reranker  # the fixture
from tests.unit.posture_world import sent as sent  # the fixture
from tests.unit.tracker_ask_world import wired as wired  # the fixture

_TOOL_REQUEST = Tools._request  # the in-process MCP request a tool call makes


class _WireEmbedder:
    """An embedder reached keyless over plain HTTP: each call posts its texts to EMBED_URL
    through the model client, whose wire keeps what reached it."""

    model_name = "m"
    dim = 3

    def __init__(self, seen: list[httpx.Request]) -> None:
        self.seen = seen

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([text]))[0]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        async with wire_client(self.seen) as client:
            await client.post(EMBED_URL, json={"input": list(texts)})
        return [[1.0, 0.0, 0.0] for _ in texts]


def _held_note(effect: str) -> bool:
    """Whether the request's only degradation is `effect`, for a call held unsent."""
    (note,) = degradations.current()
    return note.startswith(f"{effect} (MODEL_ENDPOINT_INSECURE: ")


def _texts(seen: list[httpx.Request]) -> list[str]:
    """Every text an embedding request took to the wire."""
    return [text for r in seen for text in json.loads(r.content).get("input", [])]


@pytest.fixture
def embedder(sent, monkeypatch: pytest.MonkeyPatch) -> _WireEmbedder:
    """The deployment's embedder, on the wire."""
    wire = _WireEmbedder(sent)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: wire)
    return wire


def _section(namespace: str, label: str, value: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": label,
        "value": f'"{value}"',
        "created_at": "2026-09-01 00:00:00",
        "text_hash": hash((namespace, label)),
    }


class _ProfileStore:
    """The profile leg's three statements over `rows`, none of which has a vector yet."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list:
        if "SELECT DISTINCT" in sql:
            keys = ("namespace", "agent", "user_id", "session_id", "memory_key")
            return [{k: r[k] for k in keys} for r in self.rows]
        return [] if "loom.memory_embeddings" in sql else self.rows


async def test_a_profile_section_is_embedded_judged_by_its_own_namespace(sent, monkeypatch) -> None:
    """search.query's profile section embeds the sections with no current vector, read
    from every namespace an `all_mine` search fans out to; held, it answers by words."""
    from server.memory.app import profile_search as ps
    from server.memory.app.loom_search.fanout import profile_hit_matches

    monkeypatch.setattr(settings, "mcp_loom_search_profile_min_similarity", 0.38)
    monkeypatch.setattr(ps, "_queue_detached", lambda org, rows, embedder: None)
    rows = [_section("open", "drinks", "tea"), _section("secret", "salary", "a number")]

    async def search(namespaces: list[str]) -> list[dict[str, Any]]:
        return await ps.search_profile(
            ORG,
            namespaces,
            "what are my drinks?",
            top_k=5,
            lexical=profile_hit_matches,
            scope=WHOLE_NAMESPACE,
            ch=_ProfileStore([r for r in rows if r["namespace"] in namespaces]),
            embedder=_WireEmbedder(sent),
        )

    with customer.for_org(ORG, namespace="open"), degradations.unit():
        hits = await search(["open", "secret"])
        assert [h["label"] for h in hits] == ["drinks"]  # the word rule answers
        assert _held_note("embedder: profile_vector_dropped")
    # the query is the caller's own text; no section's text went
    assert not [t for t in _texts(sent) if t.startswith(("drinks", "salary"))]
    with customer.for_org(ORG, namespace="open"):
        await search(["open"])
    assert 'drinks\n"tea"' in _texts(sent)


class _Changed:
    """A tracker with one issue changed since the embed pass's cursor."""

    async def embed_items(self, org: str, ns: str, *, kind: str, **_: object) -> list:
        if kind != "issue":
            return []
        return [
            {
                "kind": "issue",
                "number": 7,
                "source_id": "i7",
                "title": f"crash in {ns}",
                "body": "the trace",
                "component": "",
                "created_at": datetime(2026, 8, 1),
                "updated_at": datetime(2026, 9, 1),
                "closed_at": None,
            }
        ]


class _Index:
    """The tracker's vector table: nothing stored."""

    async def stored_digests(self, org: str, ns: str, kind: str, numbers: list[int]) -> dict:
        return {}

    async def insert_rows(self, rows: list[dict[str, Any]]) -> None:
        pass

    async def stored_vector(self, org: str, ns: str, kind: str, number: int) -> None:
        return None


class _Table(_Index):
    """The vector table of a tracker the embed pass has not filled."""

    async def namespace_stats(self, org: str, ns: str) -> dict[str, int]:
        return {"live": 0}


class _NoCursor:
    """The embed pass never ran: no catch-up."""

    async def get(self, org: str, ns: str, kind: str) -> None:
        return None


class _Tracker:
    """Pull request 7 of a tracker, its title naming the tracker, and the one issue its
    lexical leg finds; its vector table holds no row."""

    on_loom = False  # an external database's source

    async def reads_loom(self) -> bool:
        return False

    async def admitted_on_loom(self) -> bool:
        return await self.reads_loom()

    async def similar_item(self, org: str, ns: str, number: int) -> dict[str, Any]:
        return {"kind": "pr", "number": number, "title": f"crash in {ns}", "body": "the trace"}

    async def token_stats(self, org: str, ns: str) -> dict[str, Any]:
        return {}

    async def similar_lexical(self, org: str, ns: str, *, kind: str, **_: Any) -> list[dict]:
        if kind != "issue":
            return []
        title = f"a crash in {ns}"
        return [{"kind": "issue", "number": 3, "source_id": f"{ns}#3", "title": title, "bm25": 1.0}]

    async def similar_vector_local(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []


def _wire_trackers(monkeypatch: pytest.MonkeyPatch, linked: dict[str, list[str]]) -> None:
    """tracker.similar through its legs over `_Tracker` sources, nothing stored in the
    vector table and no catch-up: a search of a code namespace in `linked` reads its
    trackers, the first one bound to it."""
    from server.tracker.app import binding, embed_index, similar
    from server.tracker.app import source as tsource

    async def bound(org: str, ns: str, *, hides_answer: bool = True) -> str:
        return linked[ns][0] if linked.get(ns) else ""

    async def readable(org: str, ns: str, *, hides_answer: bool = True) -> list[str]:
        return list(linked.get(ns, []))

    monkeypatch.setattr(binding, "authorized_tracker_namespace", bound)
    monkeypatch.setattr(binding, "authorized_tracker_namespaces", readable)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: _Tracker())
    monkeypatch.setattr(similar, "_embed_repo", lambda: _Table())
    monkeypatch.setattr(embed_index, "cursor_state", lambda: _NoCursor())


def _vector_dropped(notes: list[str]) -> bool:
    """Whether the notes name the vector leg left out for a call held unsent."""
    return any(
        n.startswith("tracker: vector_leg_dropped (MODEL_ENDPOINT_INSECURE: ") for n in notes
    )


async def test_the_tracker_catch_up_is_judged_by_the_tracker_it_embeds(
    embedder, sent, monkeypatch, caplog
) -> None:
    """tracker.similar's and the duplicate check's vector leg embeds the items changed
    since the pass, which a code namespace's binding makes another tracker than the
    request's namespace; held, the table's answer stands, with no log line of its own."""
    from server.tracker.app import embed_index, similar

    class _Cursor:
        async def get(self, org: str, ns: str, kind: str) -> datetime:
            return datetime(2026, 8, 15)

    monkeypatch.setattr(embed_index, "cursor_state", lambda: _Cursor())
    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        with caplog.at_level(logging.INFO, logger=similar.logger.name):
            held = await similar._vector_catch_up(
                _Changed(), _Index(), ORG, "secret", kinds=["issue"]
            )
        assert (held.status, held.embedded, sent) == ("tracker_unavailable", 0, [])
        assert _held_note("tracker: vector_fresh_dropped")
        assert [r for r in caplog.records if r.name == similar.logger.name] == []
        went = await similar._vector_catch_up(_Changed(), _Index(), ORG, "qa-open", kinds=["issue"])
    assert (went.status, went.embedded) == ("served", 1)
    assert _texts(sent) == ["crash in qa-open\nthe trace"]


async def test_a_tracker_items_text_is_judged_by_its_tracker(embedder, sent) -> None:
    """The vector leg's query is the item's own text when the table holds no vector for
    it; a pasted text is the caller's. A held query raises to the leg, which is left out
    (the searches below)."""
    from server.tracker.app import similar

    item = {"kind": "issue", "title": "crash", "body": "the trace"}
    known = SimpleNamespace(number=7, title="crash")
    pasted = SimpleNamespace(number=0, title="")

    def target(namespace: str, text: str = "") -> SimpleNamespace:
        return SimpleNamespace(org=ORG, namespace=namespace, text=text)

    with customer.for_org(ORG, namespace="code-open"):
        with pytest.raises(ModelEndpointInsecure):
            await similar._vector_query(_Index(), target("secret"), known, item)
        assert sent == []
        await similar._vector_query(_Index(), target("secret", "my report"), pasted, None)
        await similar._vector_query(_Index(), target("qa-open"), known, item)
    assert _texts(sent) == ["\nmy report", "crash\nthe trace"]


async def test_linked_trackers_are_searched_judged_by_the_first_trackers_item(
    embedder, sent, monkeypatch
) -> None:
    """A search of a repository's linked trackers by issue number searches the others by
    the first tracker's item text. A restricted first tracker holds every tracker's
    vector leg, which is left out: each tracker answers by its lexical leg."""
    from server.tracker.api.models import TrackerSimilarInput
    from server.tracker.app import similar

    linked: dict[str, list[str]] = {}
    _wire_trackers(monkeypatch, linked)
    asked = TrackerSimilarInput(
        org=ORG, namespace="code-open", issue_number=7, legs=["lexical", "vector"]
    )
    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        linked["code-open"] = ["secret", "qa-open"]
        held = await similar.handle_tracker_similar(asked)
        assert sent == [] and _vector_dropped(degradations.current())
    assert (held.namespaces, held.legs["vector"]) == (["secret", "qa-open"], "tracker_unavailable")
    assert {it["title"] for it in held.items} == {"a crash in secret", "a crash in qa-open"}
    with customer.for_org(ORG, namespace="code-open"):
        linked["code-open"] = ["qa-first", "qa-open"]
        await similar.handle_tracker_similar(asked)
    # the item once, a document under the first tracker's posture, for both trackers
    assert _texts(sent) == ["crash in qa-first\nthe trace"]


async def test_the_shared_item_vector_is_judged_by_its_tracker(embedder, sent, monkeypatch) -> None:
    """The item's vector the linked trackers share is judged by the first tracker whichever
    leg embeds it: the first tracker's own, whose table holds no row of the item, or the
    next one's, when the first leg's own read of the item found none. That leg searches by
    the caller's text."""
    from server.tracker.api.models import TrackerSimilarInput, TrackerSimilarOutput
    from server.tracker.app import common, similar
    from server.tracker.app import source as tsource

    trackers: list[str] = []
    found: list[bool] = []  # whether the first leg's own read of the item finds it

    def item_of(ns: str) -> dict[str, Any]:
        return {"kind": "issue", "title": f"crash in {ns}", "body": "the trace"}

    async def linked(org: str, namespace: str) -> list[str]:
        return trackers

    class _First:
        async def similar_item(self, org: str, ns: str, number: int) -> dict[str, Any]:
            return item_of(ns)

    # Its vector query alone, outside the leg that leaves a held one out: a hold is raised.
    async def one(input: Any, item_vector: Any = None) -> TrackerSimilarOutput:
        number = int(input.issue_number)
        own = item_of(input.namespace) if number > 0 and found[0] else None
        q = SimpleNamespace(number=number, title=own["title"] if own else "")
        await similar._vector_query(_Index(), input, q, own, item_vector=item_vector)
        return TrackerSimilarOutput()

    monkeypatch.setattr(common, "linked_trackers", linked)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: _First())
    monkeypatch.setattr(similar, "_similar_one", one)
    asked = TrackerSimilarInput(org=ORG, namespace="code-open", issue_number=7)
    with customer.for_org(ORG, namespace="code-open"):
        trackers[:] = ["secret", "qa-open"]
        for hit in (True, False):
            found[:] = [hit]
            with pytest.raises(ModelEndpointInsecure):
                await similar.handle_tracker_similar(asked)
            assert sent == []
        trackers[:], found[:] = ["qa-first", "qa-open"], [True]
        await similar.handle_tracker_similar(asked)
        found[:] = [False]  # the first leg searches by the caller's text
        await similar.handle_tracker_similar(asked.model_copy(update={"text": "my report"}))
    item = "crash in qa-first\nthe trace"
    assert _texts(sent) == [item, "\nmy report", item]  # the item once for both trackers


async def test_a_bisect_embeds_the_trackers_issue_text_judged_by_the_tracker(
    embedder, sent, monkeypatch
) -> None:
    """code.bisect_candidates given only an issue number ranks the window by the issue's
    text, read from the bound tracker; text the caller sends is the caller's. Held, the
    window is read and ranks without its vector leg."""
    from server.code.app import bisect

    class _Window:
        async def window_prs(self, *args: object, **kwargs: object) -> list[dict[str, Any]]:
            return [{"pr_number": 1, "title": "a change"}]

    async def nearest(*args: object, **kwargs: object) -> list:
        return []

    monkeypatch.setattr("server.tracker.app.source.nearest_items", nearest)

    async def prefetch(tracker: str, text: str = "") -> object:
        facts = SimpleNamespace(
            opened_at=datetime(2026, 9, 1), qa_ok=True, caused=[], text=f"the issue of {tracker}"
        )
        report, scope = bisect._report(SimpleNamespace(text=text), facts, ORG, tracker)
        _, task = await bisect._named_or_prefetch(
            SimpleNamespace(rescan=False),
            _Window(),
            ORG,
            tracker,
            facts,
            early=SimpleNamespace(versions=["26.8"], before=None),
            introduced="",
            before=None,
            report_text=report,
            report_scope=scope,
        )
        return await task

    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        assert await prefetch("secret") == ({1: {"pr_number": 1, "title": "a change"}}, [], "")
        assert sent == []
        assert _held_note("embedder: fusion_vector_leg_dropped")
        await prefetch("secret", "my report")
        await prefetch("qa-open")
    assert _texts(sent) == ["my report", "the issue of qa-open"]


async def test_a_bisect_rerank_is_judged_by_the_tracker_and_keeps_the_fused_order(
    sent, monkeypatch, caplog
) -> None:
    """The rerank's prompt holds the tracker's PRs; held, the fused order stands, with no
    log line of its own."""
    import server.llm.client as llm_client
    from server.code.app import bisect, bisect_fusion
    from server.tracker.domain import bisect as bi

    monkeypatch.setattr(
        llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, '{"ranking": []}')
    )
    pool = [bi.Candidate(pr_number=1, title="t", author="a", merged_at="", minor_version="")]

    async def second(tracker: str) -> tuple[list[object], dict[str, Any]]:
        return await bisect._second_reading(
            SimpleNamespace(rerank=True, paths=[]),
            None,
            ORG,
            tracker,
            list(pool),
            {},
            {},
            facts=SimpleNamespace(),
            plan=SimpleNamespace(versions=[]),
            report_text="my report",
            report_scope=[],  # the caller's text: the tracker's PRs alone carry it
            report_at=None,
            pool_scope=[(ORG, tracker)],
        )

    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        with caplog.at_level(logging.INFO, logger=bisect_fusion.logger.name):
            assert await second("secret") == (pool, {"status": "failed", "trigger": "asked"})
        assert sent == []
        assert _held_note("llm: bisect_rerank_skipped")
        assert [r for r in caplog.records if r.name == bisect_fusion.logger.name] == []
        await second("qa-open")
    assert len(sent) == 1


async def test_a_bisect_rerank_is_judged_by_each_linked_tracker_whose_prs_it_ranks(
    sent, monkeypatch
) -> None:
    """The scan reads the repository's other linked trackers under the caller's grant, and
    their PRs join the pool whose titles the rerank's prompt holds: it carries each."""
    import server.llm.client as llm_client
    from server.code.app import bisect, bisect_scan
    from server.tracker.domain import bisect as bi

    monkeypatch.setattr(
        llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, '{"ranking": []}')
    )
    linked: list[str] = []

    async def scan(source: object, org: str, tracker: str, plan: object, **_: object) -> Any:
        number = 1 if tracker == "qa-open" else 2
        row = {"pr_number": number, "title": f"a change in {tracker}", "author": "a"}
        return [{**row, "merged_at": "", "affected_file_paths": ["src/a.cpp"]}], True

    async def readable(org: str, ns: str, *, hides_answer: bool = True) -> list[str]:
        return ["qa-open", *linked]

    monkeypatch.setattr(bisect_scan, "_scan", scan)
    monkeypatch.setattr("server.tracker.app.binding.authorized_tracker_namespaces", readable)
    monkeypatch.setattr("server.tracker.app.source.tracker_source", lambda org, t: object())

    async def reranked(other: str) -> dict[str, Any]:
        linked[:] = [other]
        plan = bisect_scan.ScanPlan(paths=["src/a.cpp"])
        rows, _, _ = await bisect_scan._candidate_rows(
            object(),
            ORG,
            "code-x",
            "qa-open",
            plan,
            SimpleNamespace(qa_ok=True),
            scan=True,
            frames=[],
            patterns=[],
            weights={},
            limit=5,
        )
        pool = bi.rank_candidates(
            rows, frames=[], paths=plan.paths, limit=5, patterns=[], pattern_weights={}
        )
        assert {c.title for c in pool} == {"a change in qa-open", f"a change in {other}"}
        _, rerank = await bisect._second_reading(
            SimpleNamespace(rerank=True, paths=[]),
            None,
            ORG,
            "qa-open",
            pool,
            {},
            {},
            facts=SimpleNamespace(),
            plan=SimpleNamespace(versions=[]),
            report_text="my report",
            report_scope=[],
            report_at=None,
            pool_scope=bisect_scan.rows_scope(ORG, "qa-open", rows),
        )
        return rerank

    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        held = await reranked("secret")
        assert sent == [] and held.get("status") == "failed"
        await reranked("qa-two")
    assert len(sent) == 1


@pytest.fixture
def bisect_op(embedder, sent, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """code.bisect_candidates on `code-open` through its handler, for issue 106262 on one
    file: `bound` is the repository's tracker, which holds the issue, and `linked` its other
    linked trackers; each holds one merged PR on the file, titled by its tracker. The
    embedder and the rerank's model are on the wire."""
    import server.llm.client as llm_client
    import server.tracker.store.source as store_source
    from server.code.api.models_history import CodeBisectCandidatesInput
    from server.code.app import bisect
    from server.tracker.app import binding

    world = SimpleNamespace(bound="qa-open", linked=[])

    async def bound(org: str, code_ns: str, *, hides_answer: bool = True) -> str:
        return str(world.bound)

    async def readable(org: str, code_ns: str, *, hides_answer: bool = True) -> list[str]:
        return [world.bound, *world.linked]

    async def no_fix(org: str, tracker_ns: str, number: int, *, repo: Any = None) -> None:
        return None

    class _Tracker(BisectSource):
        async def window_prs(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return []  # an empty first window: the scan's pool stands

    def tracker(org: str, ns: str) -> Any:
        number = 700 if ns == world.bound else 800
        pr = {**scan_prs()[0], "pr_number": number, "title": f"a change in {ns}"}
        return _Tracker(issue_record(), prs=[{**pr, "matched_paths": [SRC]}], stats=STATS)

    monkeypatch.setattr(bisect, "CodeRepo", lambda: BisectRepo())
    monkeypatch.setattr(bisect, "require_code_intel", lambda: None)
    monkeypatch.setattr(bisect, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(bisect.lk, "fix_candidate", no_fix)
    monkeypatch.setattr(binding, "authorized_tracker_namespace", bound)
    monkeypatch.setattr(binding, "authorized_tracker_namespaces", readable)
    monkeypatch.setattr(store_source, "TrackerSource", tracker)
    monkeypatch.setattr(
        llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, '{"ranking": []}')
    )

    async def run(**kw: Any) -> Any:
        asked = {"issue_number": 106262, "paths": [SRC], "marks": False, "limit": 5, **kw}
        inp = CodeBisectCandidatesInput(org=ORG, namespace="code-open", **asked)
        with customer.for_org(ORG, namespace="code-open"), degradations.unit():
            return await bisect.handle_code_bisect_candidates(inp)

    world.run = run
    return world


def _prompts(seen: list[httpx.Request]) -> list[httpx.Request]:
    """The answering model's requests among what reached the wire."""
    return [r for r in seen if str(r.url) == LLM_URL]


async def test_a_bisect_holds_its_rerank_over_a_restricted_linked_trackers_prs(
    bisect_op, sent
) -> None:
    """Through the handler: the scan reads each linked tracker the caller's grant admits,
    and the rerank's prompt holds the titles of the PRs it kept. A restricted one holds the
    rerank, the fused order stands and the request answers; an ordinary one is sent."""
    bisect_op.linked = ["secret"]
    held = await bisect_op.run(text="my report", rerank=True)
    assert {c["pr_number"] for c in held.candidates} == {700, 800}
    assert _prompts(sent) == [] and held.fusion["rerank"]["status"] == "failed"
    bisect_op.linked = ["qa-two"]
    await bisect_op.run(text="my report", rerank=True)
    assert len(_prompts(sent)) == 1


async def test_a_bisect_of_a_restricted_trackers_issue_with_no_text_ranks_without_its_vector(
    bisect_op, sent
) -> None:
    """Through the handler: given an issue number and no text, the report the fusion embeds
    is the bound tracker's issue text. A restricted tracker holds the embedding with
    nothing sent, and the request answers from the scan (the window here is empty),
    naming the vector leg it left out; the caller's own text, or an ordinary tracker's
    issue, is embedded."""
    bisect_op.bound = "secret"
    degradations.begin()
    held = await bisect_op.run()
    assert [c["pr_number"] for c in held.candidates] == [700]
    assert sent == []
    dropped = "embedder: fusion_vector_leg_dropped (MODEL_ENDPOINT_INSECURE: "
    assert any(note.startswith(dropped) for note in degradations.current())
    await bisect_op.run(text="my report")
    bisect_op.bound = "qa-open"
    await bisect_op.run()
    texts = _texts(sent)
    assert len(texts) == 2 and texts[0] == "my report" and "KeyCondition" in texts[1]


async def test_a_bisects_ranking_stages_are_passed_the_reports_namespaces(
    bisect_op, monkeypatch
) -> None:
    """What `_run_bisect` passes the ranking stages: the report's namespaces, which judge the
    wider window's embedding of it, and the pool's trackers, which judge the rerank. The
    wider window embeds the report only after the first window embedded it under the same
    namespaces, so no request on the wire shows a wrong report scope there."""
    from server.code.app import bisect

    passed: list[tuple[list[tuple[str, str]], list[tuple[str, str]]]] = []
    rank_pool = bisect._rank_pool

    async def spied(*args: Any, **kw: Any) -> Any:
        passed.append((list(kw["report_scope"]), list(kw["pool_scope"])))
        return await rank_pool(*args, **kw)

    monkeypatch.setattr(bisect, "_rank_pool", spied)
    bisect_op.linked = ["qa-two"]
    await bisect_op.run()
    await bisect_op.run(text="my report")
    pool = [(ORG, "qa-open"), (ORG, "qa-two")]
    assert passed == [([(ORG, "qa-open")], pool), ([], pool)]


async def test_a_bisects_wider_window_embeds_the_issue_text_judged_by_the_tracker(
    embedder, sent, monkeypatch
) -> None:
    """A weak fused top reads a wider window and embeds the report again: the tracker's
    issue text there too when the caller sent none. Held, the wider window joins without
    its vector leg."""
    import server.llm.client as llm_client
    from server.code.app import bisect
    from server.tracker.domain import bisect as bi

    async def nearest(*args: object, **kwargs: object) -> list:
        return []

    monkeypatch.setattr("server.tracker.app.source.nearest_items", nearest)
    monkeypatch.setattr(
        llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, '{"ranking": []}')
    )
    pool = [bi.Candidate(pr_number=1, title="t", author="a", merged_at="", minor_version="")]

    async def second(tracker: str, text: str = "") -> object:
        facts = SimpleNamespace(good="", bad="", master=False, text=f"the issue of {tracker}")
        report, scope = bisect._report(SimpleNamespace(text=text), facts, ORG, tracker)
        return await bisect._second_reading(
            SimpleNamespace(rerank=False, paths=[]),
            WindowSource([window_row(2, "an older change", ["src/a.cpp"])]),
            ORG,
            tracker,
            list(pool),
            {"weak": True},
            {},
            facts=facts,
            plan=SimpleNamespace(versions=[]),
            report_text=report,
            report_scope=scope,
            report_at=datetime(2026, 9, 1),
            pool_scope=[(ORG, tracker)],
        )

    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        ranked, rerank = await second("secret")
        assert sent == [] and rerank["status"] == "failed"  # the rerank is held as well
        assert [c.pr_number for c in ranked] == [1, 2]
        assert {note.split(" (")[0] for note in degradations.current()} == {
            "embedder: fusion_vector_leg_dropped",
            "llm: bisect_rerank_skipped",
        }
    with customer.for_org(ORG, namespace="code-open"):
        await second("secret", "my report")  # its rerank is held and keeps the fused order
        await second("qa-open")
    assert _texts(sent) == ["my report", "the issue of qa-open"]


async def test_a_code_search_for_another_namespace_is_judged_by_it(reranker, monkeypatch) -> None:
    """A search over several namespaces or of a bound index searches each namespace in
    turn for a request addressed elsewhere; its units name no namespace. Held, the rerank
    keeps the fused order."""
    from server.code.app import search as cs

    for name, value in {
        "code_fusion_signals": False,
        "code_search_card_leg": False,
        "code_search_concept_expand_model": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def search(ns: str) -> object:
        return await cs.search(
            ChunkRepo(),
            ORG,
            ns,
            query="how does the server sort data that does not fit in memory",
            top_k=5,
            embedder=Embedder(),
            rerank_endpoint="lab",
        )

    with customer.for_org(ORG, namespace="code-open"):
        held = await search("secret")
        assert held.units and reranker == []
        await search("code-other")
    assert len(reranker) == 1


async def test_a_code_searchs_pick_and_cause_are_judged_by_the_namespace_searched(
    sent, monkeypatch
) -> None:
    """The listwise pick and the cause sentence after its `high` send the units' text,
    judged by the namespace searched as the cross-encoder is. Held, the pick keeps the
    ranking and the cause goes unsaid, as for a call refused for the caller."""
    from server.code.app import search as cs
    from server.code.app.search import rerank

    class _WirePicker(PickModel):
        """The pick model, reached keyless over plain HTTP by the call `wired` names: the
        other call is answered off the wire."""

        def __init__(self, wired: str) -> None:
            super().__init__(json.dumps({"picks": [2, 1], "confidence": "high"}))
            self.wired = wired

        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            if (system == rerank._PICK_SYSTEM) == (self.wired == "pick"):
                async with wire_client(sent) as client:
                    await client.post(LLM_URL, json={"system": system, "user": user})
            return await super().complete(system, user, **kw)

    for name, value in {
        "code_fusion_signals": False,
        "code_search_pr_leg": "off",
        "code_search_pick_model": "pick-model",
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def search(ns: str, wired: str) -> tuple[tuple[int, int], list[str]]:
        """(the pick and cause calls the model answered, the search's notes)."""
        picker = _WirePicker(wired)
        monkeypatch.setattr(
            "server.llm.client.get_llm_client_without_fallback", lambda name, **_: picker
        )
        with degradations.unit():
            await cs.search(
                ChunkRepo(),
                ORG,
                ns,
                query=ISSUE,
                top_k=4,
                embedder=Embedder(),
                bodies="none",
                rerank_endpoint="builtin:pick",
            )
            notes = [n.split(" (MODEL_ENDPOINT_INSECURE: ")[0] for n in degradations.current()]
        return (len(picker.calls), len(picker.cause_calls)), notes

    with customer.for_org(ORG, namespace="code-open"):
        assert await search("secret", "pick") == ((0, 0), ["llm: pick_skipped"])
        assert await search("secret", "cause") == ((1, 0), ["llm: cause_skipped"])
        assert sent == []
        assert await search("code-other", "pick") == ((1, 1), [])
        assert await search("code-other", "cause") == ((1, 1), [])
    assert len(sent) == 2


@pytest.fixture
def bare_code_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """code.search with no fusion signals and no history, card or concept leg: its lexical
    and vector legs alone rank."""
    for name, value in {
        "code_fusion_signals": False,
        "code_search_pr_leg": "off",
        "code_search_card_leg": False,
        "code_search_concept_expand_model": "",
    }.items():
        monkeypatch.setattr(settings, name, value)


@pytest.mark.usefixtures("bare_code_search")
async def test_a_code_search_whose_query_embedding_is_held_answers_from_its_lexical_leg(
    sent, caplog
) -> None:
    """code.search embeds its query under the namespace the request is for: a restricted
    one holds the embedding with nothing sent, and the search answers from its lexical
    leg, partial, `degraded` naming the vector leg left out, with no log line of the leg's
    own. An ordinary namespace's query is embedded."""
    from server.code.app import search as cs
    from server.code.app.search import vector

    async def search(ns: str) -> Any:
        with customer.for_org(ORG, namespace=ns):
            return await cs.search(
                ChunkRepo(), ORG, ns, query=ISSUE, top_k=4, embedder=_WireEmbedder(sent)
            )

    with degradations.unit(), caplog.at_level(logging.INFO, logger=vector.logger.name):
        held = await search("secret")
        assert _held_note("code_index: vector_leg_dropped")
    assert sent == [] and {u.unit_id for u in held.units} == {"a1", "a2", "a3", "b1"}
    assert held.retrieval_work["vector_leg_failed"] == 1 and held.epistemic == "partial"
    assert [r for r in caplog.records if r.name == vector.logger.name] == []
    went = await search("code-open")
    assert "vector_leg_failed" not in went.retrieval_work
    assert _texts(sent) == [ISSUE]


@pytest.mark.usefixtures("bare_code_search")
async def test_a_code_answer_whose_question_embedding_is_held_answers_from_lexical_evidence(
    sent, caplog
) -> None:
    """code.ask embeds the question under the namespace the request is for: a restricted
    one holds the embedding with nothing sent, and the answer cites what the lexical leg
    found, partial and with no cache read, `degraded` naming the question's vector, with
    no log line of code.ask's own."""
    from server.code.app import answers

    with (
        customer.for_org(ORG, namespace="secret"),
        degradations.unit(),
        caplog.at_level(logging.INFO, logger=answers.logger.name),
    ):
        held = await answers.ask(
            ChunkRepo(),
            ORG,
            "secret",
            question=ISSUE,
            embedder=_WireEmbedder(sent),
            llm=None,
            search_kwargs={"top_k": 4},
        )
        assert _held_note("embedder: question_vector_dropped")
    assert sent == [] and held.cache == "bypassed" and held.partial
    assert {c["path"] for c in held.citations} == {"src/a.py", "src/b.py"}
    assert [r for r in caplog.records if r.name == answers.logger.name] == []


async def test_a_code_answer_is_judged_by_the_tracker_its_history_quotes(sent, monkeypatch) -> None:
    """code.ask's history lines carry the bound tracker's record of each numbered item,
    judged by the tracker namespace the search read them from. Held, the answer is the
    cited evidence's abstain, as for a failed synthesis."""
    from server.code.app import answers

    async def no_memory(question: str, asking_org: str) -> answers.MemoryContext:
        return answers.MemoryContext()

    monkeypatch.setattr(answers, "_inject_memory_context", no_memory)

    async def answer(fact: dict[str, Any], read_from: str) -> Any:
        ctx = SimpleNamespace(repo=None, org=ORG, ns="code-open", question="q", model="m")
        items = [{"number": 7, "kind": "issue", "tracker": fact}]
        retrieval = SimpleNamespace(
            units=[code_unit("a")],
            history={"intent": "number", "items": items},
            history_tracker=read_from,
            history_as_caller=True,
        )
        return await answers._grounded_answer(ctx, WireLLM(sent), retrieval, ["#7 is an issue"])

    def held(answered: Any) -> bool:
        return (answered.abstain, answered.abstain_reason) == (True, "synthesis_unavailable")

    with customer.for_org(ORG, namespace="code-open"):
        with degradations.unit():
            assert held(await answer({"verdict": "a bisected cause"}, "secret"))
            assert _held_note("llm: synthesis_skipped")
        with degradations.unit():  # records with no namespace named
            assert held(await answer({"verdict": "a bisected cause"}, ""))
            assert _held_note("llm: synthesis_skipped")
        assert sent == []
        assert not held(await answer({}, "secret"))  # the history holds no tracker record
        assert not held(await answer({"verdict": "a bisected cause"}, "qa-open"))
    assert len(sent) == 2


class _NumberedItems:
    """A code index's items and PRs by number: issue 117585 is an open crash no PR fixed."""

    async def items_by_number(self, org: str, ns: str, nums: list[int]) -> dict:
        return {
            117585: {
                "is_pr": False,
                "title": "a crash",
                "state": "open",
                "opened_at": datetime(2026, 9, 1),
            }
        }

    async def prs_by_number(self, org: str, ns: str, nums: list[int], **_: object) -> dict:
        return {}

    async def prs_among(self, org: str, ns: str, nums: list[int], **_: object) -> list:
        return []


async def test_a_code_answer_quotes_records_judged_by_the_tracker_read_not_the_binding_now(
    sent, monkeypatch
) -> None:
    """The binding may change between the search's history read and the synthesis (an
    override refresh, a rebind): the records stay those of the tracker they were read
    from. Held, the answer is the cited evidence's abstain."""
    from server.code.app import answers
    from server.code.app import search as cs
    from server.tracker.app import binding, facts

    class _Numbered(_NumberedItems, ChunkRepo):
        pass

    bound = {"code-x": "secret"}

    async def authorized(org: str, code_ns: str, *, hides_answer: bool = True) -> str:
        return bound.get(code_ns, "")

    async def records(org: str, tracker_ns: str, nums: list[int]) -> dict:
        return {117585: {"kind": "issue", "verdict": f"bisected in {tracker_ns}"}}

    async def no_memory(question: str, asking_org: str) -> answers.MemoryContext:
        return answers.MemoryContext()

    monkeypatch.setattr(binding, "authorized_tracker_namespace", authorized)
    monkeypatch.setattr(binding, "tracker_namespace_for", lambda org, ns: bound.get(ns, ""))
    monkeypatch.setattr(facts, "tracker_facts_for_numbers", records)
    monkeypatch.setattr(answers, "_inject_memory_context", no_memory)
    for name, value in {
        "code_search_card_leg": False,
        "code_search_concept_expand_model": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def ask(read_from: str, rebound_to: str) -> Any:
        bound["code-x"] = read_from
        retrieval = await cs.search(
            _Numbered(),
            ORG,
            "code-x",
            query="what fixed issue 117585",
            top_k=5,
            embedder=Embedder(),
        )
        assert retrieval.history["items"][0]["tracker"]
        bound["code-x"] = rebound_to  # between the read and the synthesis
        ctx = SimpleNamespace(repo=None, org=ORG, ns="code-x", question="q", model="m")
        history = answers.history_lines(retrieval.history)
        return await answers._grounded_answer(ctx, WireLLM(sent), retrieval, history)

    with customer.for_org(ORG, namespace="code-x"):
        with degradations.unit():
            held = await ask("secret", rebound_to="qa-open")
            assert _held_note("llm: synthesis_skipped")
        assert (held.abstain_reason, sent) == ("synthesis_unavailable", [])
        assert (await ask("qa-open", rebound_to="secret")).abstain_reason == ""
    assert len(sent) == 1


async def test_a_draft_docs_purpose_is_judged_by_the_trunk_whose_facts_it_sends(sent) -> None:
    """code.draft_doc writes to the caller's namespace and sends the trunk's index facts;
    held, the purpose is left unstated."""
    from server.code.app import draft_doc
    from server.code.domain import draft_doc as dd

    cut = dd.cut((dd.Fact("public", "`handle`: takes one upload", "svc/a.py", 10, 20),))
    degraded: list[str] = []

    def call(trunk: str) -> Any:
        return SimpleNamespace(
            org=ORG,
            trunk=trunk,
            model=WireLLM(sent, "Unanswered."),
            repo_label="acme/shop",
            elapsed=lambda: 0.0,
            degrade=degraded.append,
        )

    scope = dd.Scope("svc", is_dir=True)
    with customer.for_org(ORG, namespace="docs-open"), degradations.unit():
        held = await draft_doc._model_purpose(call("secret"), scope, cut)
        assert held.failed and sent == [] and degraded == ["purpose_model_skipped"]
        assert _held_note("llm: purpose_model_failed")
        assert not (await draft_doc._model_purpose(call("code-open"), scope, cut)).failed
    assert len(sent) == 1


async def test_a_memory_search_rerank_is_judged_in_the_searched_org(reranker) -> None:
    """A search of a bound memory index (code.ask's enrichment) may be another org's than
    the call's: its hits are judged in the searched org."""
    from server.memory.app.search import ranking

    def ctx(namespace: str) -> SimpleNamespace:
        return SimpleNamespace(
            input=SimpleNamespace(org=ORG, query="q", namespace=namespace, search_mode="semantic"),
            endpoint="lab",
            prompt_template="",
            all_hits=[memory_hit("k0"), memory_hit("k1")],
            chronological_intent=None,
            actual_work={},
        )

    held = ctx("secret")
    order = list(held.all_hits)
    with customer.for_org("beta", namespace="open"):  # `secret` is restricted in acme only
        await ranking._run_external_rerank(held)
        assert reranker == [] and held.all_hits == order
        await ranking._run_external_rerank(ctx("open"))
    assert len(reranker) == 1


async def test_a_memory_search_judge_is_judged_in_the_searched_org(sent, monkeypatch) -> None:
    """The judge's excerpts of a single-namespace search name no namespace of their own:
    they are the searched namespace's, in the searched org."""
    import server.llm.client as llm_client
    from server.memory.app.search import fallbacks

    class _Budget:
        def fallback_affordable(self, **kwargs: object) -> bool:
            return True

        def try_spend_llm(self, n: int) -> bool:
            return True

        def note_llm_call(self, n: int) -> None:
            pass

        def try_spend_fallback(self, **kwargs: object) -> bool:
            return False

    def ctx(namespace: str) -> SimpleNamespace:
        return SimpleNamespace(
            input=SimpleNamespace(
                org=ORG, recipe="quality", query="q", namespace=namespace, _pass_depth=0
            ),
            final_hits=[memory_hit("k0", distance=0.5)],
            chronological_intent=None,
            llm_free=False,
            search_budget=_Budget(),
            namespaces=[namespace],
            actual_work={},
        )

    monkeypatch.setattr(llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, "{}"))
    with customer.for_org("beta", namespace="open"):
        await fallbacks._maybe_iterative_retry(ctx("secret"))
        assert sent == []  # a held judge counts as answered: the hits stand
        await fallbacks._maybe_iterative_retry(ctx("open"))
    assert len(sent) == 1


async def test_a_code_link_judge_is_judged_by_the_code_namespace_it_reads(
    sent, monkeypatch
) -> None:
    """The `revise` policy sends a memory's claim with its code's old and new text; a hold
    leaves the link due (`code_link_policy`)."""
    import server.llm.client as llm_client
    from server.memory.app import code_link_judge

    monkeypatch.setattr(
        llm_client,
        "get_llm_client_for_model",
        lambda m: WireLLM(sent, '{"verdict": "unsure"}'),
    )

    async def judge(code_namespace: str) -> object:
        link = {"org": ORG, "namespace": "open", "code_namespace": code_namespace}
        return await code_link_judge.judge(
            "it retries", link, "def f(): ...", "def f(): pass", SimpleNamespace(), "head"
        )

    with pytest.raises(ModelEndpointInsecure):
        await judge("secret")
    assert sent == []
    assert await judge("code-open") is None
    assert len(sent) == 1


async def test_carried_text_is_noted_for_the_caller_watching_the_request() -> None:
    """What a request's model calls carry and the records it puts in its answer are noted
    for a caller that hands its answer to a model later (`endpoint_posture.watch_quotes`),
    a blank org as the call's own; nothing outside a watch, and nothing a watch inside it
    keeps."""
    from server.llm import endpoint_posture

    with customer.for_org(ORG, namespace="open"):
        with endpoint_posture.carrying(["secret"]):
            pass
        endpoint_posture.note_quoted(ORG, "qa-x", records="tracker")
        with endpoint_posture.watch_quotes() as quoted:
            with endpoint_posture.carrying(["secret", ("other", "code-y"), ""]):
                pass
            endpoint_posture.note_quoted(ORG, "qa-x", records="tracker")
            endpoint_posture.note_quoted(ORG, "", records="code")
            with endpoint_posture.watch_quotes() as inner:
                endpoint_posture.note_quoted(ORG, "qa-inner", records=None)
    assert quoted.scopes == {
        (ORG, "secret"),
        ("other", "code-y"),
        (ORG, "qa-x"),
        (ORG, endpoint_posture.UNNAMED),
    }
    assert quoted.records == {"tracker", "code"}
    assert (inner.scopes, inner.records) == ({(ORG, "qa-inner")}, set())


async def test_a_record_answer_notes_the_namespaces_whose_records_it_quotes(
    wired, monkeypatch
) -> None:
    """memory.ask's record answers quote the tracker's records of a test, a release or a
    component, and the code namespace's items by number with the tracker's beside them;
    an answer with none of them notes nothing."""
    from server.code.app import reads
    from server.llm import endpoint_posture
    from server.memory.app.ask import records
    from server.tracker.app import ask_route, binding, facts
    from tests.unit.tracker_ask_world import CODE_NS, QA, RouteSource, ask_input
    from tests.unit.tracker_ask_world import ORG as CODE_ORG

    async def linked(org: str, code_ns: str, *, hides_answer: bool = True) -> list[str]:
        return [QA, "qa-linked"]

    said = {"component": "Keeper"}

    async def records_of(org: str, tracker_ns: str, nums: list[int]) -> dict:
        return {117585: {"kind": "issue", **said}}

    monkeypatch.setattr(binding, "authorized_tracker_namespaces", linked)
    monkeypatch.setattr(facts, "tracker_facts_for_numbers", records_of)
    monkeypatch.setattr(reads, "code_index", _NumberedItems)
    issue = {"number": 9, "title": "t", "state": "open", "opened_at": datetime(2026, 9, 3)}
    blocker = {"item_kind": "blocker", "item_ref": "r#5", "status": "Blockers"}
    risk = {"snapshot_date": datetime(2026, 9, 15).date(), "total_bugs": 4, "open_bugs": 1}
    wired(RouteSource(flaky=[issue], release=[blocker], risk={"Keeper": risk}))

    async def quoted(question: str) -> tuple[set[tuple[str, str]], set[str]]:
        with endpoint_posture.watch_quotes() as seen:
            answer = await records._gh_items_fallback_answer(
                question, ask_input(), settings, [], "m", None
            )
        assert answer is not None and answer.source == "record"
        return seen.scopes, seen.records

    tracker = ({(CODE_ORG, QA)}, {"tracker"})
    assert await quoted("is 02345_keeper_session flaky?") == tracker
    assert await quoted("is 26.3 ready to ship? blockers?") == tracker
    # a component is searched in every tracker linked to the repository
    linked_trackers = {(CODE_ORG, QA), (CODE_ORG, "qa-linked")}
    assert await quoted("how risky is Keeper") == (linked_trackers, {"tracker"})
    numbered = {(CODE_ORG, CODE_NS), (CODE_ORG, QA)}
    assert await quoted("what is #117585?") == (numbered, {"code", "tracker"})
    said.clear()  # a record with nothing to say puts no line in the answer
    assert await quoted("what is #117585?") == ({(CODE_ORG, CODE_NS)}, {"code"})
    wired(RouteSource())
    with endpoint_posture.watch_quotes() as seen:
        assert (
            await ask_route.qa_route_answer(
                "is 02345_keeper_session flaky?", ask_input(), settings, [], "m"
            )
            is None
        )
    assert (seen.scopes, seen.records) == (set(), set())


async def test_a_code_reads_lessons_note_the_namespaces_they_are_read_from(monkeypatch) -> None:
    """A code read's lessons are the memories of the namespaces it names (with no caller,
    the deployment's default) and of the repository's trunk, each the caller may read."""
    from server.code.app import memory_links
    from server.llm import endpoint_posture
    from server.memory.app import code_link_reads, code_plane_reads

    async def readable(org: str, names: set[str]) -> set[str]:
        return names - {"hidden"}

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: "code-trunk")
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(settings, "default_namespace", "open")
    with customer.for_org(ORG, namespace="open"), endpoint_posture.watch_quotes() as quoted:
        shown = await code_plane_reads.lesson_namespaces(ORG, "code-branch", ["hidden"])
    assert shown == ["open", "code-trunk"]
    assert quoted.scopes == {(ORG, "open"), (ORG, "code-trunk")}
    assert quoted.records == set()  # text of no kind an answer is checked for


class _CodeIndex(_NumberedItems):
    """A code index whose search legs rank four units of two files, whose items by number
    are `_NumberedItems`', whose merged pull requests match no phrase and whose search memo
    is a dict."""

    memo: dict[tuple[str, str, str], dict[str, Any]] = {}

    def __init__(self) -> None:
        self.legs = ChunkRepo()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.legs, name)

    async def search_memo_row(self, org: str, ns: str, key: str, *, ttl_s: int) -> dict | None:
        return self.memo.get((org, ns, key))

    async def insert_search_memo_row(self, row: dict[str, Any]) -> None:
        self.memo[(row["org"], row["namespace"], row["key"])] = row

    async def pr_corpus_stats(self, org: str, ns: str, tokens: list[str], **_: Any) -> Any:
        return [1 for _ in tokens], 50

    async def pr_history_search(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []


@pytest.fixture
def code_search(sent, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The registered code.search op over `_CodeIndex` in ORG's code namespace `code-x`, its
    memo on, with the tracker `bound["code-x"]` read only by the subjects in `granted`;
    `rows` counts the tracker reads. `call(token)` runs it as an assistant tool call
    through the in-process MCP transport, as the token's subject (`alice`, `bob`)."""
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    from server.assistant.app import tools
    from server.auth.context import current_auth
    from server.code.app import memory_links, result_lessons
    from server.code.app.search import handler
    from server.code.domain.index import repos
    from server.embedding import embedder as embedding
    from server.memory.app import code_link_reads, path_lessons
    from server.tracker.app import binding, facts
    from server.transport import mcp
    from tests.unit.mcp_probe import serve_probe

    probe = serve_probe(monkeypatch)
    world = SimpleNamespace(bound={"code-x": "secret"}, granted={"alice"}, rows=[])
    monkeypatch.setattr(_CodeIndex, "memo", {})
    for name, value in {
        "code_intel_enabled": True,
        "code_org": ORG,
        "code_namespace": "code-x",
        "code_trace_log_enabled": False,
        "code_risk_annotations": False,
        "code_search_cursor_enabled": False,
        "code_fusion_signals": False,
        "code_search_pr_leg": "off",
        "code_search_card_leg": False,
        "code_search_concept_expand_model": "",
        "code_search_memo_enabled": True,
        "code_result_lessons": True,
        "mcp_auth_mode": "required",
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(repos, "_registry_loaded", True)

    async def authorized(org: str, code_ns: str, *, hides_answer: bool = True) -> str:
        auth = current_auth()
        subject = auth.subject if auth is not None else ""  # "": a read with no caller
        return world.bound.get(code_ns, "") if subject in world.granted else ""

    async def tracker_rows(org: str, tracker_ns: str, nums: list[int]) -> dict:
        world.rows.append(tracker_ns)
        return {117585: {"kind": "issue", "verdict": f"bisected in {tracker_ns}"}}

    async def as_of(repo: Any, org: str, ns: str) -> dict[str, Any]:
        return {"commit": "c" * 40}

    async def thresholds(org: str, ns: str) -> tuple[float, float, float]:
        return 0.30, 0.22, 0.62

    async def nothing(*args: Any, **kwargs: Any) -> Any:
        return None

    async def no_dirs(org: str, user_id: str) -> list[str]:
        return []

    async def no_note(repo: Any, org: str, ns: str) -> str:
        return ""

    async def readable(org: str, names: set[str]) -> set[str]:
        return set(names)

    async def no_lessons(*args: Any, **kwargs: Any) -> path_lessons.Lessons:
        return path_lessons.Lessons([])

    monkeypatch.setattr(binding, "authorized_tracker_namespace", authorized)
    monkeypatch.setattr(facts, "tracker_facts_for_numbers", tracker_rows)
    monkeypatch.setattr("server.code.store.index.CodeRepo", _CodeIndex)
    monkeypatch.setattr(handler, "CodeRepo", _CodeIndex)
    monkeypatch.setattr(handler, "index_as_of", as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", as_of)
    monkeypatch.setattr(handler, "resolve_code_thresholds", thresholds)
    monkeypatch.setattr(handler, "embedding_coverage_note", no_note)
    monkeypatch.setattr(handler, "_user_recent_dirs", no_dirs)
    monkeypatch.setattr(handler, "_escalate_top_to_file", nothing)  # no whole-file read
    monkeypatch.setattr("server.observability.budget.namespace_over_cap", nothing)
    monkeypatch.setattr(embedding, "get_embedder", lambda: Embedder())
    # the lessons read names the trunk, as on every answer with files (`lesson_namespaces`)
    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(path_lessons, "lessons_for_paths", no_lessons)
    assert result_lessons.lessons_read  # the registered op reads lessons after the search

    principals = {
        name: replace(
            probe["tokens"]["alice"], subject=name, consumer="loom-assistant", token_id=name
        )
        for name in ("alice", "bob")
    }
    app = FastAPI()
    mcp.attach(app)
    monkeypatch.setattr(tools, "_app", app)
    monkeypatch.setattr(tools.Tools, "_request", _TOOL_REQUEST)
    monkeypatch.setattr(
        "server.auth.jwt.authenticate_token", AsyncMock(side_effect=lambda t: principals[t])
    )

    async def may_read(auth: object, org: str, ns: str) -> tuple[bool, bool]:
        return (org, ns) in {(ORG, "n"), (ORG, "code-x")}, False

    async def reads(auth: object, org: str, ns: str) -> bool:
        return (await may_read(auth, org, ns))[0]

    monkeypatch.setattr("server.transport.mcp_auth._may_read", may_read)
    # A search from a client that names no repository also asks whether its caller reads the
    # deployment's default, `code-x`.
    monkeypatch.setattr("server.code.app.source.reads_for_wording", reads)

    async def call(token: str, query: str = "Which code fixed issue 117585?") -> Any:
        native = tools.Tools(ORG, "n", token, f"answer-{token}")
        arguments = {"query": query, "top_k": 3}
        record = await tool_call(native, "loom_code_search", arguments, origin="model_tool")
        for _ in range(5):  # the memo's write runs after the answer
            await asyncio.sleep(0)
        return record.receipt

    world.call = call
    return world


def _tracker_items(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [it for it in (result.get("history") or {}).get("items") or [] if it.get("tracker")]


async def test_an_assistant_answer_after_a_code_search_of_tracker_records_is_held_each_time(
    assistant, code_search, sent
) -> None:
    """A code search's history items carry the tracker's records, read under the caller's
    grant: the answer's turns are judged by that tracker, noted as the records go into the
    tool's answer, and the same search asked again is searched again, never replayed from
    the memo without its note. (`assistant` first: `code_search` restores the tool request
    it replaces.)"""
    from server.assistant.app import agent

    async def answer(token: str) -> agent.State:
        state = agent.State()
        asked = [{"role": "user", "content": "Which code fixed issue 117585?"}]
        with customer.for_org(ORG, namespace="n"):
            async for _ in agent.run(
                ORG, "n", token, "viewer", asked, state, reader_digest="reader", check=passing_check
            ):
                pass
        return state

    for _ in range(2):
        with pytest.raises(ModelEndpointInsecure):
            await answer("alice")
    assert code_search.rows == ["secret", "secret"] and _CodeIndex.memo == {}
    assert sent == []
    code_search.bound["code-x"] = "qa-open"
    state = await answer("alice")
    assert (ORG, "qa-open") in state.carried and len(sent) == 1


async def test_a_code_search_memo_never_serves_one_callers_tracker_records_to_another(
    code_search,
) -> None:
    """The memo is keyed by the namespace and the request, not by who may read the bound
    tracker: each caller gets the history their own grant reads, the tracker's records or
    none, whoever searched the same before."""

    async def search(token: str) -> Any:
        receipt = await code_search.call(token)
        assert receipt.result["history"]["items"]
        return receipt

    first = await search("bob")  # reads the code namespace, not the tracker
    assert not _tracker_items(first.result) and first.quoted_records == frozenset()
    second = await search("alice")
    assert _tracker_items(second.result) and second.quoted_records == {"tracker"}
    assert (ORG, "secret") in second.quoted
    third = await search("bob")
    assert not _tracker_items(third.result) and (ORG, "secret") not in third.quoted
    assert _CodeIndex.memo == {} and code_search.rows == ["secret"]


async def test_a_code_search_that_looked_up_no_number_is_stored_and_replayed(
    code_search, monkeypatch
) -> None:
    """The rule for numbered lookups leaves the memo to every other search: a question
    about a change by phrase reads merged pull requests, no tracker, and is stored, and
    the same search asked by another caller is replayed."""
    monkeypatch.setattr(settings, "code_search_history_route", "on")  # phrases too
    query = "which change touched the upload retry"
    first = await code_search.call("bob", query)
    assert first.result["history"]["intent"] == "phrase" and len(_CodeIndex.memo) == 1
    assert "memo_hit" not in first.result["retrieval_work"]
    replayed = await code_search.call("alice", query)
    assert replayed.result["retrieval_work"]["memo_hit"] == 1
    assert str(replayed.result["route"]).endswith("+memo") and code_search.rows == []


async def test_a_phrase_search_whose_closure_a_sources_link_adds_to_is_not_replayed(
    code_search, monkeypatch
) -> None:
    """A phrase's section lists merged pull requests with the issues they close: the code
    plane's own links, the same for every reader, and a source's `fixes` link where the
    caller reads it. A search a source's link added an issue to is not stored, and
    another caller gets the closure their own reach reads, which is stored."""
    from server.auth.context import current_auth
    from server.code.app import closing
    from server.code.domain import pr_links
    from server.knowledge.app import item_links_read

    monkeypatch.setattr(settings, "code_search_history_route", "on")  # phrases too

    async def matched(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "pr_number": 11,
                "title": "Retry the upload",
                "author": "dana",
                "merged_at": "2026-11-02 10:00:00",
                "files": ["src/upload.py"],
                "pr_score": 2.0,
            }
        ]

    async def no_own_links(org: str, ns: str, ends: list[str], **_: Any) -> dict[str, Any]:
        return {}

    async def readable(org: str, ns: str, ends: Any, direction: str, scopes: Any) -> dict:
        # the link a source states in a namespace alice reads and bob does not
        auth = current_auth()
        if auth is None or auth.subject != "alice":
            return {}
        return {e: [pr_links.issue_address("acme/uploads", 12)] for e in ends}

    monkeypatch.setattr(_CodeIndex, "pr_history_search", matched)
    entry = SimpleNamespace(repo="acme/uploads")
    monkeypatch.setattr(closing, "repo_for_namespace", lambda org, ns: entry)
    monkeypatch.setattr(item_links_read, "owned_ends", no_own_links)
    monkeypatch.setattr(closing, "_readable", readable)
    query = "which change touched the upload retry"
    first = await code_search.call("alice", query)
    [pr] = first.result["history"]["prs"]
    assert pr["linked_issues"] == [12] and _CodeIndex.memo == {}
    second = await code_search.call("bob", query)
    [pr] = second.result["history"]["prs"]
    assert "linked_issues" not in pr and "memo_hit" not in second.result["retrieval_work"]
    assert len(_CodeIndex.memo) == 1


async def test_a_search_memo_row_of_the_previous_version_is_not_served(
    code_search, monkeypatch
) -> None:
    """A build of memo version 2 stored a search whose history holds the tracker's records,
    read under its caller's grant; the memo key carries the build only when it is stamped,
    so this version must not read that row for a caller without the grant."""
    from server.code.app import search_memo
    from server.code.app.search import handler

    finish = handler._finish_search

    async def stored_whole(*args: Any, **kwargs: Any) -> Any:
        args[4].history_as_caller = False  # that build stored a history read for its caller
        return await finish(*args, **kwargs)

    with monkeypatch.context() as previous:
        previous.setattr(search_memo, "MEMO_VERSION", 2)
        previous.setattr(handler, "_finish_search", stored_whole)
        stored = await code_search.call("alice")
    assert _tracker_items(stored.result) and len(_CodeIndex.memo) == 1
    replayed = await code_search.call("bob")
    assert not _tracker_items(replayed.result)
    assert "memo_hit" not in replayed.result.get("retrieval_work", {})


async def test_a_memory_asks_code_grounding_is_not_judged_by_the_tracker_its_search_read(
    code_search,
) -> None:
    """memory.ask's code grounding renders the search's units alone: its tool result holds
    none of the history's tracker records, so the answer is not judged by that tracker."""
    from server.llm import endpoint_posture
    from server.memory.app import code_grounding

    query = "which change to retry_upload fixed issue 117585"
    code_search.granted.add("")  # read in process, with no caller bound
    with customer.for_org(ORG, namespace="n"), endpoint_posture.watch_quotes() as quoted:
        hits = await code_grounding._inject_code_context(
            query, SimpleNamespace(), settings, [], code_target=(ORG, "code-x")
        )
    assert hits and code_search.rows == ["secret"]  # the search read the tracker
    assert (ORG, "secret") not in quoted.scopes and "tracker" not in quoted.records


async def test_a_result_holding_records_of_a_kind_no_call_noted_is_held(monkeypatch) -> None:
    """A code search's tracker records and a record answer's code items and tracker
    records, by its keys: the turns after them carry what the call noted, and records of
    a kind it noted no namespace for are of no single namespace, whatever else it noted."""
    from server.assistant.app import agent, runtime, tools
    from server.code.domain.index import repos
    from server.llm import endpoint_posture

    async def affordable(*args: object) -> None:
        return None

    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(settings, "code_namespace", "code-main")  # what `code_scope` names
    monkeypatch.setattr(repos, "_registry_loaded", True)
    unnamed = (ORG, endpoint_posture.UNNAMED)

    async def carried(
        tool: str, result: dict[str, Any], *noted: tuple[str, Any]
    ) -> set[tuple[str, str]]:
        async def request(self: object, name: str, args: object) -> dict[str, Any]:
            for namespace, records in noted:
                endpoint_posture.note_quoted(ORG, namespace, records=records)
            return result

        monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
        state = agent.State()
        native = tools.Tools(ORG, "open", "t", "r")
        checked = native.prepare("c1", tool, {"query": "q"}, origin="model_tool", wrapped=False)
        await agent._send_checked(native, state, [checked])
        return state.carried - {native.code_scope()}

    items = [{"number": 117585, "kind": "issue", "tracker": {"verdict": "bisected"}}]
    search = {"results": [], "history": {"items": items}}
    lessons = ("code-x", None)
    assert await carried("loom_code_search", search, lessons) == {(ORG, "code-x"), unnamed}
    noted = {(ORG, "code-x"), (ORG, "qa-x")}
    assert await carried("loom_code_search", search, lessons, ("qa-x", "tracker")) == noted
    assert await carried("loom_code_search", {"results": []}) == set()
    # a search's tracker section, which a later page serves with no note
    found = {"memory": {"results": []}, "tracker": {"mode": "search", "results": items}}
    assert await carried("loom_search", found) == {unnamed}
    assert await carried("loom_search", found, ("qa-x", "tracker")) == {(ORG, "qa-x")}
    assert await carried("loom_search", {"memory": {"results": []}}) == set()

    keys = ["gh_item:code-x:117585", "tracker_item:qa-x:117585"]
    record = {"answer": "#117585 is an issue", "source": "record", "memory_keys": keys}
    code = ("code-x", "code")
    assert await carried("loom_memory_ask", record, code) == {(ORG, "code-x"), unnamed}
    assert await carried("loom_memory_ask", record, code, ("qa-x", "tracker")) == noted
    unknown = {**record, "memory_keys": ["elsewhere:1"]}
    assert await carried("loom_memory_ask", unknown, code, ("qa-x", "tracker")) == {
        *noted,
        unnamed,
    }
    # the tracker route's answers (`ask_route`): a test, a release, a component, an intent
    for key in (
        "tracker_flaky:qa-x:02345_keeper_session",
        "tracker_release:qa-x:26.3",
        "tracker_component:qa-x:Keeper",
        "qa_release_readiness:qa-x",
    ):
        answered = {**record, "memory_keys": [key]}
        assert await carried("loom_memory_ask", answered, ("qa-x", "tracker")) == {(ORG, "qa-x")}
        assert await carried("loom_memory_ask", answered, code) == {(ORG, "code-x"), unnamed}
    for key in ("qa_:qa-x", "tracker_other:qa-x:1"):  # of no form a route writes
        answered = {**record, "memory_keys": [key]}
        assert await carried("loom_memory_ask", answered, ("qa-x", "tracker")) == {
            (ORG, "qa-x"),
            unnamed,
        }
    assert await carried("loom_memory_ask", {**record, "memory_keys": []}, code) == {
        (ORG, "code-x"),
        unnamed,
    }
    synthesized = {"answer": "An answer.", "source": "synthesized"}
    assert await carried("loom_memory_ask", synthesized) == set()


async def test_a_searchs_tracker_section_notes_each_tracker_its_plan_read(monkeypatch) -> None:
    """The tracker section of `search.query` reads trackers whatever namespace the
    search addresses: a section with records notes each tracker the plan read for the
    caller watching, and a search that found none notes nothing."""
    from server.llm import endpoint_posture
    from server.memory.app.loom_search import tracker_leg

    record = {"namespace": "qa-x", "kind": "issue", "number": 7, "title": "export crash"}
    sections: list[dict[str, Any] | None] = [{"mode": "search", "results": [record]}, None]

    async def similar(plan: Any, query: str, top_k: int) -> dict[str, Any] | None:
        return sections.pop(0)

    monkeypatch.setattr(tracker_leg, "_similar_section", similar)
    deadline = asyncio.get_running_loop().time() + 30
    plan = tracker_leg.TrackerSearchPlan(ORG, ("qa-x", "qa-y"), deadline, 8)
    for scopes in ({(ORG, "qa-x"), (ORG, "qa-y")}, set()):
        with endpoint_posture.watch_quotes() as quoted:
            await tracker_leg.tracker_leg("export crash", plan=plan)
        assert quoted.scopes == scopes
        assert quoted.records == ({"tracker"} if scopes else set())


async def test_two_tool_calls_at_once_keep_their_notes_apart(monkeypatch) -> None:
    """Each tool call watches its own request: two run side by side note each its own."""
    from server.assistant.app import tools
    from server.llm import endpoint_posture

    async def request(self: object, name: str, args: dict[str, Any]) -> dict[str, Any]:
        namespace = args["memory_key"]
        endpoint_posture.note_quoted(ORG, namespace, records="tracker")
        await asyncio.sleep(0)  # the other call notes meanwhile
        with endpoint_posture.carrying([f"{namespace}-carried"]):
            await asyncio.sleep(0)
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    native = tools.Tools(ORG, "open", "t", "r")
    with customer.for_org(ORG, namespace="open"):
        one, two = await asyncio.gather(
            tool_call(native, "loom_memory_get", {"memory_key": "qa-one"}, origin="model_tool"),
            tool_call(native, "loom_memory_get", {"memory_key": "qa-two"}, origin="model_tool"),
        )
    assert one.receipt and one.receipt.quoted == {(ORG, "qa-one"), (ORG, "qa-one-carried")}
    assert two.receipt and two.receipt.quoted == {(ORG, "qa-two"), (ORG, "qa-two-carried")}


async def test_what_a_tool_request_notes_reaches_its_receipt_through_the_mcp_transport(
    monkeypatch,
) -> None:
    """The tool call runs as its own request through the MCP transport, inside the
    answer's: what its handler notes reaches the receipt, and only that call's."""
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    from server.assistant.app import tools
    from server.llm import endpoint_posture
    from server.operations.base import Role
    from server.transport import mcp, mcp_call
    from tests.unit.mcp_probe import _Out, serve_probe

    probe = serve_probe(monkeypatch)
    principal = replace(
        probe["tokens"]["alice"], consumer="loom-assistant", token_id="assistant-answer-notes"
    )
    noting = [True]

    async def handler(inp: Any) -> _Out:
        if noting[0]:
            endpoint_posture.note_quoted(inp.org, "qa-x", records="tracker")
            with endpoint_posture.carrying(["code-x"]):
                pass
        return _Out()

    op = replace(
        mcp_call.TOOLS_BY_NAME["loom_test_refusal_probe"],
        name="memory.get",
        handler=handler,
        idempotent=True,
        required_role=Role.VIEWER,
    )
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, "loom_memory_get", op)
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    app = FastAPI()
    mcp.attach(app)
    monkeypatch.setattr(tools, "_app", app)
    monkeypatch.setattr(tools.Tools, "_request", _TOOL_REQUEST)
    monkeypatch.setattr(
        "server.auth.jwt.authenticate_token", AsyncMock(side_effect=lambda token: principal)
    )

    async def readable(auth: object, org: str, ns: str) -> tuple[bool, bool]:
        return (org, ns) == ("acme", "n"), False

    monkeypatch.setattr("server.transport.mcp_auth._may_read", readable)
    native = tools.Tools("acme", "n", "alice", "answer-notes")
    first = (
        await tool_call(native, "loom_memory_get", {"memory_key": "one"}, origin="model_tool")
    ).receipt
    assert first and first.quoted == {("acme", "qa-x"), ("acme", "code-x")}
    assert first.quoted_records == {"tracker"}
    noting[0] = False
    second = (
        await tool_call(native, "loom_memory_get", {"memory_key": "two"}, origin="model_tool")
    ).receipt
    assert second and (second.quoted, second.quoted_records) == (frozenset(), frozenset())


def _similar_over_http(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], Any]:
    """tracker.similar on the HTTP transport, posted by `alice` of ORG."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.tracker.api.ops import tracker_similar
    from server.transport import http as http_mod
    from tests.unit.mcp_probe import serve_probe

    serve_probe(monkeypatch)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [tracker_similar])
    app = FastAPI()
    app.include_router(http_mod.build_router())

    def post(body: dict[str, Any]) -> httpx.Response:
        auth = {"Authorization": "Bearer alice"}
        return TestClient(app).post("/v1/tracker.similar", json=body, headers=auth)

    return post


def test_a_linked_trackers_search_held_answers_without_its_vector_leg_over_http(
    embedder, sent, monkeypatch
) -> None:
    """Over the HTTP transport, tracker.similar of a repository's linked trackers by issue
    number, the first tracker restricted: each tracker's vector leg is held with nothing
    sent, and the request answers 200 from the trackers' lexical legs, `degraded` naming
    the vector leg left out and `legs` reading it `tracker_unavailable`."""
    linked = {"n": ["secret", "qa-open"]}
    _wire_trackers(monkeypatch, linked)
    post = _similar_over_http(monkeypatch)
    asked = {"namespace": "n", "issue_number": 7, "legs": ["lexical", "vector"]}
    held = post(asked)
    assert held.status_code == 200, held.text
    assert sent == [] and _vector_dropped(held.json()["degraded"])
    assert held.json()["legs"]["vector"] == "tracker_unavailable"
    titles = {it["title"] for it in held.json()["items"]}
    assert titles == {"a crash in secret", "a crash in qa-open"}
    linked["n"] = ["qa-first", "qa-open"]
    assert post(asked).status_code == 200
    assert _texts(sent) == ["crash in qa-first\nthe trace"]  # the item once for both


def test_a_single_trackers_held_vector_leg_is_left_out_over_http(
    embedder, sent, monkeypatch
) -> None:
    """tracker.similar of a repository bound to one tracker, through the real op and its
    legs: the query is the item's own text, the tracker's, so a restricted tracker holds
    the embedding inside the vector leg with nothing sent. The leg reads
    `tracker_unavailable`, `degraded` names it, and the lexical leg answers; asked for the
    vector leg alone, it answers no items and `tracker_unavailable`. An ordinary tracker's
    item is embedded."""
    linked = {"n": ["secret"]}
    _wire_trackers(monkeypatch, linked)
    post = _similar_over_http(monkeypatch)
    asked = {"namespace": "n", "issue_number": 7, "legs": ["lexical", "vector"]}
    held = post(asked)
    assert held.status_code == 200, held.text
    out = held.json()
    assert sent == [] and _vector_dropped(out["degraded"])
    assert (out["legs"]["lexical"], out["legs"]["vector"]) == ("served", "tracker_unavailable")
    assert [it["title"] for it in out["items"]] == ["a crash in secret"]
    assert not out["tracker_unavailable"]
    alone = post({**asked, "legs": ["vector"]})
    assert alone.status_code == 200, alone.text
    assert sent == [] and _vector_dropped(alone.json()["degraded"])
    assert (alone.json()["items"], alone.json()["tracker_unavailable"]) == ([], True)
    linked["n"] = ["qa-open"]
    went = post(asked)
    assert went.status_code == 200, went.text
    assert went.json()["legs"]["vector"] == "not_computed"
    assert _texts(sent) == ["crash in qa-open\nthe trace"]
