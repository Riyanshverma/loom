"""The result an answer's model reads leaves out the time its read took (a coverage leg's
`ms` and `tier`, a memory search's `fallback_elapsed_ms` and work ledger, a document set's
`resolve_ms`, a live call's `stats.elapsed_ms`, a composite part's `elapsed_ms`), on every
route, and keeps every other value; and those are the only read times the output models of
the assistant's roster declare."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.assistant.app import agent
from server.assistant.domain.timings import untimed
from server.llm import agent as model
from server.operations import content
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import MCP_ASSISTANT_OPS
from tests.unit._assistant_script import NAMESPACE, ScriptedModel, ToolAnswer, run_answer

QUESTION = "When do deploys happen?"
# A source card puts the answer in corpus mode, whose plan is one `search.query`.
SOURCE = {"type": "source", "namespace": NAMESPACE, "name": "handbook", "kind": "notion"}
HIT = {"memory_key": "deploy/day", "version": 3, "value": "Deploys happen on Tuesday."}
DOCUMENT = {"source_uri": "kb://acme/deploys.md", "title": "Deploys", "content": "On Tuesday."}


class _Recorded(model.FakeAgentModel):
    """The offline route, keeping the bytes of each request it is sent and the input it
    counts for it."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.counted: list[int] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        self.sent.append(json.dumps(messages).encode())
        async for text in super().stream(messages, tools, max_tokens, turn):
            yield text
        self.counted.append(turn.usage.input)


def _reads(took_s: float, documents: list[dict[str, Any]] | None = None) -> ToolAnswer:
    """Each read finds the same memory and `documents` (none by default), with the times a
    read that took `took_s` seconds reports, as `search.query`, `memory.search` and
    `knowledge.search` put them."""
    found = documents or []
    ms = int(took_s * 1000)
    legs = [
        {"leg": "memory", "state": "searched", "hits": 1, "ms": ms},
        {
            "leg": "knowledge",
            "state": "searched",
            "hits": len(found),
            "ms": ms // 3,
            # `cold` once a vector statement took `vector_cold_read_ms`
            "tier": "cold" if took_s >= 0.15 else "warm",
        },
    ]
    coverage = {"complete": True, "legs": legs, "summary": "Searched memory and documents."}
    memory = {
        "results": [HIT],
        "fallback_rounds_used": 0,
        "fallback_elapsed_ms": ms,
        "retrieval_work": {
            "embedding_calls": 1,
            "loop_lag_ms": round(took_s / 9, 2),
            "stage_ms": {"embed": round(took_s * 300, 1), "total": round(took_s * 1000, 1)},
        },
    }

    def answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "loom_search":
            return {"coverage": coverage, "memory": memory, "knowledge": {"results": found}}
        if name == "loom_memory_search":
            return {**memory, "coverage": coverage}
        return {"results": found, "coverage": coverage}

    return answer


def _catalogue(_op: str, _body: dict[str, Any]) -> dict[str, Any]:
    return {"sources": [SOURCE], "truncated": False}


@pytest.mark.parametrize("corpus", [True, False], ids=["corpus", "default"])
def test_a_slow_read_sends_the_offline_model_the_same_bytes(
    monkeypatch: pytest.MonkeyPatch, corpus: bool
) -> None:
    """Fails when an answer whose planned reads took longer sends the offline model other
    bytes, or counts another input, than the same answer over quick reads: the corpus
    plan's `search.query` and the default plan's `memory.search` and `knowledge.search`."""
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
    monkeypatch.setattr(agent, "utc_now", lambda: now)
    quick_s, slow_s = 0.008, 12.345
    played: dict[float, _Recorded] = {}
    answers: dict[float, Any] = {}
    planned = ["search.query"] if corpus else ["memory.search", "knowledge.search"]
    for took_s in (quick_s, slow_s):
        played[took_s] = _Recorded()
        answers[took_s], _ = run_answer(
            monkeypatch,
            QUESTION,
            agent_model=played[took_s],
            tools_answer=_reads(took_s),
            reads=_catalogue if corpus else None,
        )
        assert [r.op for r in answers[took_s].state.receipts] == planned
    quick, slow = played[quick_s], played[slow_s]
    assert len(quick.sent) == len(slow.sent) == 1
    assert quick.sent == slow.sent
    assert quick.counted == slow.counted == [len(quick.sent[0])]
    # The slow answer's receipt keeps the whole result, whose leg times the answer's
    # coverage reports.
    kept = answers[slow_s].state.receipts[0].result["coverage"]["legs"]
    assert kept[0]["ms"] == 12345
    assert kept[1]["tier"] == "cold"


def test_a_search_result_route_sends_documents_and_details_without_read_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, on a route that sends a document read's documents as search results,
    the tool message of an answer whose planned search took longer differs from the same
    answer's over a quick search: its documents, or the rest of its result (`details`),
    which would then hold the read's times."""
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
    monkeypatch.setattr(agent, "utc_now", lambda: now)
    sent: list[dict[str, Any]] = []
    for took_s in (0.008, 12.345):
        played = ScriptedModel(["Deploys happen on Tuesday."])
        run_answer(
            monkeypatch,
            QUESTION,
            agent_model=played,
            tools_answer=_reads(took_s, [DOCUMENT]),
            reads=_catalogue,
            search_results=True,
        )
        (message,) = [m for m in played.requests[0] if m["role"] == "tool"]
        sent.append(message)
    quick, slow = sent
    assert [r.source for r in quick["search_results"]] == [DOCUMENT["source_uri"]]
    assert quick == slow
    legs = json.loads(quick["details"])["coverage"]["legs"]
    assert legs == [
        {"leg": "memory", "state": "searched", "hits": 1},
        {"leg": "knowledge", "state": "searched", "hits": 1},
    ]


def test_a_result_loses_the_time_its_read_took_and_nothing_else() -> None:
    """Fails when the result a model reads keeps a time its read took, wherever the result
    holds it, or loses any other value: a recording's offsets, a live row's own `ms` and
    `tier` columns, a key named like a timing outside a coverage block or a document set,
    and JSON a writer shaped (a memory's value, a document's metadata), whatever its keys
    are named."""
    turn = {"speaker": "Ada", "offset_start_ms": 1200, "offset_end_ms": 3400, "text": "Tuesday"}
    # A memory and a document whose writers named their keys as Loom names a read's times.
    shaped = {
        "coverage": {"legs": [{"leg": "LHR-JFK", "ms": 410, "tier": "business"}]},
        "doc_sets": [{"name": "q3", "resolve_ms": 40}],
        "retrieval_work": {"stage_ms": {"total": 9}},
    }
    flight = {"memory_key": "trip/flight", "version": 1, "value": shaped}
    filed = {"source_uri": "kb://b", "metadata": shaped, "properties": {"fallback_elapsed_ms": 3}}
    result: dict[str, Any] = {
        "coverage": {
            "legs": [{"leg": "knowledge", "state": "searched", "ms": 41, "tier": "cold"}],
            "summary": "s",
        },
        "memory": {
            "results": [HIT, flight],
            "fallback_elapsed_ms": 230,
            "fallback_budget_exhausted": False,
            "retrieval_work": {"stage_ms": {"total": 41.2}, "loop_lag_ms": 0.05},
        },
        "knowledge": {
            "results": [{"source_uri": "kb://a", "discussion": {"turns": [turn]}}, filed]
        },
        "doc_sets": [{"name": "deploys", "documents": 4, "resolve_ms": 18}],
        "live": {"rows": [{"service": "api", "ms": 230, "tier": "gold", "resolve_ms": 9}]},
        "calls": [
            {
                "id": "c1",
                "rows": [{"elapsed_ms": 7}],
                "stats": {"elapsed_ms": 12, "upstream_calls": 1},
            },
            {
                "id": "c2",
                "coverage": {"legs": [{"leg": "part:p", "state": "searched", "ms": 30}]},
                "parts": [
                    {
                        "id": "p",
                        "kind": "live",
                        "coverage": {"legs": [{"leg": "part:p", "state": "searched", "ms": 30}]},
                        "elapsed_ms": 30,
                        "result": {"rows": [{"elapsed_ms": 5}], "stats": {"elapsed_ms": 28}},
                    },
                    {"id": "q", "kind": "query", "elapsed_ms": 9, "result": {"stats": {"n": 1}}},
                ],
            },
        ],
        "repeat_of": "call-1",
    }
    assert untimed(result) == {
        "coverage": {"legs": [{"leg": "knowledge", "state": "searched"}], "summary": "s"},
        "memory": {"results": [HIT, flight], "fallback_budget_exhausted": False},
        "knowledge": result["knowledge"],
        "doc_sets": [{"name": "deploys", "documents": 4}],
        "live": result["live"],
        # A live call's rows, a live part's too, keep a column of the same name, and only
        # a live part's result is read as a call.
        "calls": [
            {"id": "c1", "rows": [{"elapsed_ms": 7}], "stats": {"upstream_calls": 1}},
            {
                "id": "c2",
                "coverage": {"legs": [{"leg": "part:p", "state": "searched"}]},
                "parts": [
                    {
                        "id": "p",
                        "kind": "live",
                        "coverage": {"legs": [{"leg": "part:p", "state": "searched"}]},
                        "result": {"rows": [{"elapsed_ms": 5}], "stats": {}},
                    },
                    {"id": "q", "kind": "query", "result": {"stats": {"n": 1}}},
                ],
            },
        ],
        "repeat_of": "call-1",
    }
    # A repeat's result, which carries the earlier call's, is read the same way.
    assert untimed({"repeat_of": "call-1", "result": result}) == {
        "repeat_of": "call-1",
        "result": untimed(result),
    }
    # The result itself is left as it was: the receipt keeps it whole.
    assert result["coverage"]["legs"][0]["ms"] == 41


# Each read time an output model of the assistant's roster declares, by its path in the
# output with the shape of each step (`[]` a list's items, `{}` a mapping's values), the
# shapes `untimed` reads: what it drops (a coverage leg's `tier` goes with its `ms`), and
# where it drops nothing. A recording's offsets (`offset_ms`, `offset_start_ms`,
# `offset_end_ms`) are positions in what was said, not read times, and are left out.
_DROPPED = {
    ".coverage.legs[].ms",
    ".fallback_elapsed_ms",
    ".retrieval_work",
    ".doc_sets[].resolve_ms",
    ".calls[].stats.elapsed_ms",
    ".calls[].coverage.legs[].ms",
    ".calls[].parts[].coverage.legs[].ms",
    ".calls[].parts[].elapsed_ms",
}
# `knowledge.get`'s past-time block, which `server.core.past_time.build_coverage` builds
# with no legs.
_NEVER_SET = {".history_coverage.legs[].ms", ".items[].history_coverage.legs[].ms"}


def _read_times(record: type, path: str = "", seen: frozenset[type] = frozenset()) -> Iterator[str]:
    """The path of each field of `record`, a model, a TypedDict or a dataclass, and of the
    records its fields hold, at any depth (`content.record_fields`, `content.text_shape`),
    named `ms`, ending in `_ms` or holding a work ledger (`retrieval_work`), a recording's
    offsets aside."""
    within = seen | {record}
    for name, annotation in content.record_fields(record):
        here = f"{path}.{name}"
        if name in ("ms", "retrieval_work") or (
            name.endswith("_ms") and not name.startswith("offset")
        ):
            yield here
        for inner, suffix in content.text_shape(annotation)[1]:
            if inner not in within:
                yield from _read_times(inner, f"{here}{suffix}", within)


def test_every_read_time_a_roster_output_declares_is_one_the_model_does_not_read() -> None:
    """Fails when the output of an op the assistant reads declares a read time, in a model
    or a TypedDict section at any depth, that this file does not name: `untimed` would
    leave it in the tool message, and two answers over the same reads would send the model
    inputs of other sizes again. A section's untyped extra keys are out of its sight;
    `untimed` drops `_TIMED` by name wherever a result holds it."""
    declared = {
        path
        for name in MCP_ASSISTANT_OPS
        for path in _read_times(OPERATIONS_BY_NAME[name].output_model)
    }
    assert declared == _DROPPED | _NEVER_SET
