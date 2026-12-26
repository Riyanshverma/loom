"""`search.query` with `entity_type`: the memory section alone answers, typed by the memory
search before its cut. Every other section is not run and says so, naming the field, so
no untyped text is served under it; `reviewed_only` beside it names itself."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import server.memory.app.loom_search.fanout as fanout
import server.memory.app.loom_search.repo_decisions as repo_decisions
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.read_envelope import Coverage
from server.knowledge.app import gaps as gaps_app
from server.knowledge.app import repo_docs
from server.memory.api.models_loom_search import SearchInput, memory_filter
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    TypeCheck,
    _MemorySearchHit,
)
from server.memory.app.loom_search import handler
from server.memory.app.search_tag_filter import stamp_row_tags
from server.memory.app.type_filter import EntityTypesUnread, OntologyUnread
from server.settings import settings
from tests.unit._search_plan import NO_DEADLINE, plan_of, search_plan

SKIPPED = {"results": [], "skipped": "entity_type"}
CHECK = TypeCheck(ranked_only=["team"], skipped=["ops"], partial=False)


def _memory_output(inp: MemorySearchInput) -> MemorySearchOutput:
    hit = _MemorySearchHit(
        memory_key="acme-renewal",
        memory_type="semantic",
        content_excerpt="acme renews in May",
        distance=0.1,
        similarity=0.9,
        rank_score=0.9,
    )
    out = MemorySearchOutput(
        results=[stamp_row_tags(hit, ())],
        embedding_model="fake",
        reader_instructions="rules",
        type_check=CHECK.model_copy(deep=True),
    )
    out._settled_input = inp
    return out


@pytest.fixture
def legs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The fan-out with every leg recorded: `memory` holds the inputs the memory leg ran,
    and each other name the calls a leg that must not run received."""
    seen: dict[str, list[Any]] = {
        name: []
        for name in (
            "memory",
            "knowledge_scope",
            "knowledge",
            "profile",
            "conversations",
            "tracker",
        )
    }

    async def memory_leg(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        seen["memory"].append(inp)
        return _memory_output(inp)

    def recorded(name: str) -> Any:
        async def leg(*a: Any, **k: Any) -> Any:
            seen[name].append((a, k))
            raise AssertionError(f"the {name} leg ran")

        return leg

    async def namespaces(org: str, ns: str, scope: Any) -> tuple[list[str], list[str]]:
        return [ns], []

    async def all_hits(hits: Any, *a: Any) -> Any:
        return hits

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)
    monkeypatch.setattr(repo_docs, "resolve_repo_search", recorded("knowledge_scope"))
    monkeypatch.setattr(repo_docs, "run_repo_search", recorded("knowledge"))
    monkeypatch.setattr("server.memory.app.loom_search.plan.prepare", recorded("knowledge_scope"))
    monkeypatch.setattr(fanout, "search_profile", recorded("profile"))
    monkeypatch.setattr(fanout, "_conversation_leg", recorded("conversations"))
    monkeypatch.setattr(fanout, "tracker_leg", recorded("tracker"))
    monkeypatch.setattr(fanout, "served_hits", all_hits)
    monkeypatch.setattr(fanout, "request_scope", lambda: None)
    monkeypatch.setattr("server.auth.fanout.namespaces_to_search", namespaces)
    monkeypatch.setattr("server.memory.app.loom_search.answer_first.precision_floor", lambda: 0.0)
    return seen


async def _sections(**kw: Any) -> dict[str, Any]:
    fields = {
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "query": "what did we agree with acme",
        "top_k": 5,
        "namespace_scope": "this",
        **kw,
    }
    payload, _ = await fanout.search_sections(await search_plan(**fields), NO_DEADLINE)
    return payload


def test_only_the_memory_section_answers_and_the_rest_say_skipped(
    legs: dict[str, list[Any]],
) -> None:
    """Fails when a knowledge, profile, conversations or tracker leg is called, when a
    section does not name the field, or when the memory search runs without it."""
    payload = asyncio.run(_sections(entity_type="account"))

    assert [h["memory_key"] for h in payload["memory"]["results"]] == ["acme-renewal"]
    assert payload["memory"]["type_check"] == CHECK.model_dump()
    assert [inp.entity_type for inp in legs["memory"]] == ["account"]
    for name in ("knowledge", "profile", "conversations"):
        assert payload[name] == SKIPPED, name
        assert legs[name] == [], name
    assert legs["knowledge_scope"] == []
    assert "tracker" not in payload and legs["tracker"] == []


def test_reviewed_only_beside_it_names_itself(legs: dict[str, list[Any]]) -> None:
    payload = asyncio.run(_sections(entity_type="account", reviewed_only=True))
    assert payload["knowledge"] == {"results": [], "skipped": "reviewed_only"}
    ((inp),) = legs["memory"]
    assert (inp.entity_type, inp.reviewed_only) == ("account", True)
    assert memory_filter(SearchInput(org="o", namespace="n", query="q")) is None
    assert memory_filter(SearchInput(org="o", namespace="n", query="q", entity_type="x")) == (
        "entity_type"
    )


@pytest.mark.parametrize(
    "refusal",
    [
        ValidationError("No entity type supplier in team.", reason="entity_type_unknown"),
        ValidationError(
            "entity_type filters the namespace's own memories", reason="entity_type_scope"
        ),
        OntologyUnread(),
        EntityTypesUnread(),
    ],
)
def test_a_refusal_of_the_memory_leg_is_raised_not_reported_as_a_section_error(
    legs: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    """Fails when the refusal is caught into `{"error": ...}`: an empty memory section
    would read as "nothing here names an entity of the type"."""

    async def refusing(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        raise refusal

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", refusing)
    with pytest.raises((ValidationError, BackendUnavailableError)) as raised:
        asyncio.run(_sections(entity_type="account"))
    assert raised.value is refusal


def test_an_unread_type_check_without_the_field_is_a_section_error(
    legs: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal is raised for a typed search only: without the field the memory
    section reports its failure as it reports any other."""

    async def failing(inp: MemorySearchInput, *, repo_namespace: str) -> MemorySearchOutput:
        raise EntityTypesUnread()

    monkeypatch.setattr(fanout, "memory_with_repo_decisions", failing)
    monkeypatch.setattr(repo_docs, "resolve_repo_search", _no_documents)
    payload = asyncio.run(_sections(sections=["memory"]))
    assert "error" in payload["memory"]


async def _no_documents(*a: Any, **k: Any) -> Any:
    return None


def test_the_repository_decisions_leg_carries_the_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the scoped repository's decisions are searched without the field, which
    would merge untyped decisions into a typed memory section, when a repository whose
    vocabulary lacks the type fails the search or is not named in `skipped`, or when a
    pass that found no decision loses its own `type_check`."""
    inputs: list[MemorySearchInput] = []
    refuse = False

    async def search(inp: MemorySearchInput) -> MemorySearchOutput:
        inputs.append(inp)
        if refuse:
            raise ValidationError(
                "No entity type account in code-kj.", reason="entity_type_unknown"
            )
        capped = TypeCheck(ranked_only=["code-kj"], partial=True)
        return MemorySearchOutput(
            results=[], embedding_model="fake", abstain=True, type_check=capped
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    home = MemorySearchInput(
        org="acme", namespace="me", agent="*", query="why", entity_type="account"
    )
    checked = TypeCheck()
    assert asyncio.run(repo_decisions.search_repo_decisions(home, "code-kj", checked)) is None
    assert checked == TypeCheck(ranked_only=["code-kj"], skipped=[], partial=True)
    refuse = True
    checked = TypeCheck()
    assert asyncio.run(repo_decisions.search_repo_decisions(home, "code-kj", checked)) is None
    assert checked == TypeCheck(ranked_only=[], skipped=["code-kj"], partial=False)
    assert [(i.namespace, i.entity_type) for i in inputs] == [
        ("code-kj", "account"),
        ("code-kj", "account"),
    ]


def test_the_memory_section_holds_the_repository_passs_type_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the section keeps `partial: false` while the repository pass left hits
    out unchecked, or drops the namespaces it checked on its ranked hits alone, when no
    decision joins as when one does."""

    async def search(inp: MemorySearchInput) -> MemorySearchOutput:
        if inp.namespace == "code-kj":
            capped = TypeCheck(ranked_only=["code-kj"], partial=True)
            return MemorySearchOutput(
                results=[], embedding_model="fake", abstain=True, type_check=capped
            )
        return _memory_output(inp)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    home = MemorySearchInput(
        org="acme", namespace="team", agent="*", query="why", entity_type="account"
    )
    out = asyncio.run(repo_decisions.memory_with_repo_decisions(home, repo_namespace="code-kj"))
    assert out.type_check == TypeCheck(
        ranked_only=["team", "code-kj"], skipped=["ops"], partial=True
    )


def test_a_typed_search_that_finds_nothing_records_no_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an empty typed answer is recorded as an unanswered question: rows of
    another type may answer it."""
    misses: list[dict[str, Any]] = []
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(gaps_app, "reads_whole_namespace", lambda: True)
    monkeypatch.setattr(gaps_app, "record_miss", lambda **kw: misses.append(kw))
    empty: dict[str, Any] = {
        "memory": {
            "results": [],
            "abstain": True,
            "retrieval_risk": "abstain",
            "term_leg": "empty",
        },
        **{name: dict(SKIPPED) for name in ("knowledge", "profile", "conversations")},
    }

    def record(**extra: Any) -> None:
        q = SearchInput(org="o", namespace="ns", query="what is arr", **extra)
        handler._record_gap_miss(plan_of(q), empty, Coverage(complete=True, summary=""))

    record(entity_type="account")
    assert misses == []
    record()
    assert [m["op"] for m in misses] == ["search.query"]


def test_a_type_is_refused_beside_a_time_field() -> None:
    from datetime import UTC, datetime

    from server.core.errors import PastTimeUnsupportedError

    with pytest.raises(PastTimeUnsupportedError, match="entity_type"):
        asyncio.run(
            handler.handle_search(
                SearchInput(
                    org="o",
                    namespace="ns",
                    query="q",
                    entity_type="account",
                    as_of=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
        )


@pytest.mark.parametrize("version", [3, 4])
def test_a_parked_page_refuses_another_type_than_its_first_call(
    monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """A page of the hits a reply budget cut, or of a listing by date, serves what its
    first call kept. Fails when a page call that names another type than that call, or a
    type that call did not name, is served instead of refused."""
    from server.memory.app.loom_search import parked

    first: dict[str, Any] = {}
    served: list[str] = []

    async def read_page(op: str, org: str, namespace: str, page: str) -> Any:
        return ("blob", 0, {"v": version, "op": "search.query", "args": dict(first)})

    async def page(input: SearchInput, found: Any) -> None:
        served.append(input.entity_type or "")
        return None  # the expired answer

    monkeypatch.setattr(parked, "read_page", read_page)
    monkeypatch.setattr(parked, "search_query_page", page)
    monkeypatch.setattr(parked, "search_query_recent_page", page)

    def call(entity_type: str | None) -> Any:
        asked = SearchInput(
            org="o", namespace="ns", query="q", page="page/blob:0", entity_type=entity_type
        )
        return asyncio.run(handler.handle_search(asked))

    refused = "entity_type cannot change between pages"
    # The first call named no type.
    with pytest.raises(ValidationError, match=refused):
        call("account")
    # The first call named `account`: the same type or none reads the page.
    first["entity_type"] = "account"
    with pytest.raises(ValidationError, match=refused):
        call("service")
    assert served == []
    call("account")
    call(None)
    assert served == ["account", ""]


@pytest.mark.parametrize("named", ["skipped", "ranked_only"])
def test_the_teams_part_leaves_out_the_callers_home_an_entity_type_named(named: str) -> None:
    """The caller's home is named in `skipped` when the type left its notes unread, in
    `ranked_only` when they were checked on their ranked hits alone. Fails when what the
    team's ledger row counts names the caller's home, or when the caller's own answer
    loses it."""
    from server.memory.api.models_loom_search import SearchOutput
    from server.memory.app import searched

    check = {"ranked_only": [], "skipped": [], "partial": False} | {named: ["ops", "~ada"]}
    out = SearchOutput.model_validate({"memory": {"results": [], "type_check": check}})
    asked = SearchInput(org="o", namespace="team", query="q", entity_type="account")
    handler._with_team_part(out, asked, searched.Told(), None, "~ada")
    assert out._team_part.memory["type_check"][named] == ["ops"]
    assert out.memory["type_check"][named] == ["ops", "~ada"]
    plain = SearchOutput.model_validate({"memory": {"results": [], "type_check": check}})
    assert handler._with_team_part(plain, asked, searched.Told())._team_part is None
