"""The assistant's wire shape, pinned in `tests/unit/snapshots/assistant_contract.json`:
`assistant.ask`'s input and output schemas, the chat route's request, response headers,
event order and whole-answer keys, the error fields of each outcome row, one example
stream per outcome and one of a correction turn. A change to any of them fails here until
the snapshot is regenerated on purpose, with the changed contract named in the commit:

    LOOM_UPDATE_ASSISTANT_SNAPSHOT=1 .venv/bin/python -m pytest tests/unit/test_assistant_contract.py

The chat app's fake Loom replays the streams from its own copies, which
`tests/unit/test_chat_app_stream_fixtures.py` holds to the snapshot; write them again after
the snapshot:

    LOOM_UPDATE_CHAT_FIXTURES=1 .venv/bin/python -m pytest tests/unit/test_chat_app_stream_fixtures.py

The streams are played offline (`run_answer`), with run ids, times and request ids
masked. An SDK reader skips a `loom.*` event it does not know, so a server may add an
event without breaking an older client."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from loom.assistant import _read, _Reading
from starlette.responses import JSONResponse, Response

from server.assistant.api.models import AskOptions
from server.assistant.api.models_chat import (
    CHAT_EVENTS,
    ChatCompletionAnswer,
    ChatCompletionsRequest,
)
from server.assistant.app import routes, runtime, turn_keys
from server.assistant.domain import outcomes
from server.auth.jwt import AuthInfo
from server.core import idempotency, leases
from server.core.errors import AnswerAlreadyStartedError, AuthInsufficientError
from server.core.read_envelope import LegCoverage, SourceCoverage, present_coverage
from server.llm import agent as model
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.stable_contracts import flatten_schema
from server.settings import settings
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer, whole_response
from tests.unit.clock_fake import ManualClock
from tests.unit.test_assistant_authorization import ROUTE, _caller
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

SNAPSHOT = Path(__file__).resolve().parent / "snapshots" / "assistant_contract.json"
STABLE = SNAPSHOT.with_name("stable_op_contracts.json")
UPDATE = os.environ.get("LOOM_UPDATE_ASSISTANT_SNAPSHOT") == "1"

# The phases of a stream, in order: each event belongs to one, an event's phase never
# comes before the phase of the event ahead of it, and a phase may be absent or repeat.
# Progress events, the text chunks and `loom.text_retry`, which voids the text before it,
# share a phase: a model turn's own event follows its text. An error event may end the
# stream in any phase.
EVENT_ORDER = [
    ["mirrored"],
    [
        "loom.step",
        "loom.context",
        "loom.tool",
        "loom.wrap_up",
        "loom.model",
        "chat.completion.chunk",
        "loom.text_retry",
    ],
    ["loom.text_done"],
    ["loom.chart"],
    ["loom.citations"],
    ["loom.done"],
    ["[DONE]"],
]
REQUEST = {
    "body": ["loom", "messages", "stream"],
    "headers": ["Authorization", "X-Loom-Namespace", "X-Loom-On-Behalf-Of", "X-Request-Id"],
}

CITED = "[doc:handbook/deploys.md § Deploys > Freeze]"
HIT = {
    "source_uri": "handbook/deploys.md",
    "chunk_idx": 2,
    "content": "Deploys freeze from Friday noon until Monday morning.",
    "tags": ["deploys"],
    "namespace": "",
    "section": "Deploys > Freeze",
    "title": "Deploy handbook",
    "source_link": "https://wiki.example.com/handbook/deploys",
    "source_modified_at": "2026-03-02T09:30:00+00:00",
    "synced_from": {"name": "team-wiki", "kind": "wiki", "synced_at": "2026-03-04T06:00:00+00:00"},
}
WIKI = SourceCoverage(name="team-wiki", kind="wiki", state="current")
# The cited section quoted with words the hit does not hold, and with words it does.
MISQUOTED = CITED[:-1] + ' | "Deploys freeze from Friday noon until Sunday night"]'
QUOTED = CITED[:-1] + ' | "Deploys freeze from Friday noon until Monday morning"]'


def _covered(leg: LegCoverage, *sources: SourceCoverage) -> dict[str, Any]:
    empty = not leg.hits
    return present_coverage([leg], sources=sources, empty=empty, view="summary").model_dump(
        mode="json"
    )


def _answering(knowledge: LegCoverage) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Tool answers: a document search finds `HIT` when its leg reports a hit, a memory
    search finds nothing, each with its coverage block."""

    def answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "loom_knowledge_search":
            return {
                "results": [HIT] if knowledge.hits else [],
                "coverage": _covered(knowledge, WIKI),
            }
        if name == "loom_memory_search":
            return {
                "results": [],
                "coverage": _covered(LegCoverage(leg="memory", state="searched", hits=0)),
            }
        return {"results": []}

    return answer


def _refused_tool(_name: str, _arguments: dict[str, Any]) -> Response:
    result = {"isError": True, "content": [], "structuredContent": {"code": "INTERNAL_ERROR"}}
    return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})


QUESTION = "When do deploys freeze?"
FOUND = LegCoverage(leg="knowledge", state="searched", hits=1)
OUTCOMES = ("ok", "ok_partial", "no_answer", "too_broad", "timeout", "error", "needs_choice")
# The streams played offline: one per outcome, a supported answer with a chart, and an
# `ok` answer written again in its correction turn.
STREAMS = (*OUTCOMES, "chart", "corrected")
CHOICES = {
    "question": "Which deploys do you mean?",
    "choices": [
        {"label": "Production", "value": "When do production deploys freeze?"},
        {"label": "Staging", "value": "When do staging deploys freeze?"},
    ],
    "recommended": 0,
}
FREEZES = "SELECT weekday, count() AS n FROM docs_freezes GROUP BY weekday ORDER BY weekday"
FREEZES_RESULT = {
    "columns": [{"name": "weekday", "type": "String"}, {"name": "n", "type": "UInt64"}],
    "rows": [["Friday", 3], ["Monday", 1]],
    "row_count": 2,
    "sql_digest": "sha256:" + "5e" * 32 + f"/{len(FREEZES)}",
    "statement": FREEZES,
    "doc_sets": [],
}


def _counted(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return FREEZES_RESULT if name == "loom_insights_query" else {"results": []}


def _outcome(name: str) -> dict[str, Any]:
    """`run_answer`'s arguments for the stream `name` (`STREAMS`), built for each run: the
    stalled one runs on a clock of its own."""
    return {
        # A supported answer citing a document a search of one source found.
        "ok": {
            "turns": [
                Turn(
                    calls=[("loom_knowledge_search", {"query": "freeze", "sources": ["team-wiki"]})]
                ),
                f"Deploys freeze from Friday noon {CITED}.",
            ],
            "tools_answer": _answering(FOUND),
        },
        # A supported answer that wrapped up: the host's two searches and the model's
        # first call take three of four tool calls, so its second call is refused and the
        # model is asked to answer from what it holds.
        "ok_partial": {
            "turns": [
                Turn(
                    calls=[
                        ("loom_knowledge_search", {"query": "freeze", "sources": ["team-wiki"]}),
                        ("loom_memory_search", {"query": "freeze"}),
                    ]
                ),
                f"Deploys freeze from Friday noon {CITED}.",
            ],
            "tools_answer": _answering(FOUND),
            "assistant_max_tool_calls": 4,
        },
        # An abstention: what it searched, and a documents leg cut by the fan-out's limit.
        "no_answer": {
            "turns": ["Nothing stored in Loom answers this."],
            "tools_answer": _answering(
                LegCoverage(
                    leg="knowledge",
                    state="partial",
                    reason="fanout_limit",
                    hits=0,
                    namespaces=["acme-archive"],
                )
            ),
        },
        "too_broad": {
            "turns": [
                Turn(calls=[("loom_knowledge_search", {"query": "freeze", "kinds": ["wiki"]})])
            ],
            "tools_answer": _answering(FOUND),
            "assistant_max_steps": 1,
        },
        "timeout": {
            "turns": [Turn(text="ok", stall=30)],
            "tools_answer": _answering(FOUND),
            "assistant_answer_ttl_s": 0.05,
            "clock": ManualClock(t=1000.0),
        },
        "error": {"turns": ["ok"], "tools_answer": _refused_tool},
        # A question with two readings: the answer asks which one, in place of answering.
        "needs_choice": {
            "turns": [Turn(calls=[("loom_clarify", CHOICES)])],
            "tools_answer": _answering(FOUND),
            "options": AskOptions(clarify=True),
        },
        # A supported answer that counts with SQL, cites the statement and charts its rows.
        "chart": {
            "turns": [
                Turn(calls=[("loom_insights_query", {"sql": FREEZES})]),
                Turn(
                    calls=[
                        (
                            "loom_chart",
                            {
                                "receipt": FREEZES_RESULT["sql_digest"],
                                "mark": "bar",
                                "x": "weekday",
                                "y": "n",
                                "title": "Freezes per weekday",
                            },
                        )
                    ]
                ),
                f"Most freezes fall on a Friday.\n\n```sql\n{FREEZES}\n```",
            ],
            "tools_answer": _counted,
        },
        # A first text whose quote the hit does not hold, voided by `loom.text_retry`, then
        # the correction turn's text, which quotes the hit.
        "corrected": {
            "turns": [
                Turn(
                    calls=[("loom_knowledge_search", {"query": "freeze", "sources": ["team-wiki"]})]
                ),
                f"Deploys freeze from Friday noon {MISQUOTED}.",
                f"Deploys freeze from Friday noon {QUOTED}.",
            ],
            "tools_answer": _answering(FOUND),
        },
    }[name]


def _masked(value: Any, key: str = "") -> Any:
    """`value` with what differs between runs masked: run ids, times and durations."""
    if isinstance(value, dict):
        return {k: _masked(v, k) for k, v in value.items() if k != "created"}
    if isinstance(value, list):
        return [_masked(v) for v in value]
    if key in ("id", "run_id") and isinstance(value, str) and value:
        return "<run_id>"
    if key == "request_id" and isinstance(value, str) and value:
        return "<request_id>"
    if key == "ms" or key.endswith("_ms"):
        return 0
    if key.endswith("synced_at") and value:
        return "<time>"
    return value


def _stream(name: str) -> list[Any]:
    with pytest.MonkeyPatch.context() as mp:
        _, events = run_answer(mp, QUESTION, progress=True, **_outcome(name))
    return [_masked(e) for e in events]


def _misconfigured() -> dict[str, Any]:
    """The chat route's refusal of a caller who cannot read the namespace, before any
    event: the route's own authorization and the body it answers."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "assistant_enabled", True)

        async def denied(*_: Any) -> None:
            raise PermissionError("denied")

        mp.setattr(runtime, "check_authorized", denied)
        caller = AuthInfo(
            subject="alice",
            org="acme",
            namespaces=("acme-handbook",),
            roles=(),
            is_service_account=False,
            token_id="t-1",
        )
        with pytest.raises(AuthInsufficientError) as refused:
            asyncio.run(runtime.authorize(caller, "acme", "acme-handbook"))
    answered = routes._answered(refused.value, "<request_id>")
    return {"status": answered.status_code, "headers": answered.headers, "detail": answered.detail}


def _duplicate() -> dict[str, Any]:
    """The chat route's refusal of a request whose turn key's answer is running, before
    any event: the claim meets the running answer's lease and names its run."""
    with pytest.MonkeyPatch.context() as mp:

        async def busy(name: str, **_: Any) -> None:
            raise leases.LeaseBusy(name, "host:1:ab#assistant-" + "0" * 32)

        async def none(_owner: Any) -> None:
            return None

        mp.setattr(leases, "take", busy)
        mp.setattr(idempotency, "read_marker", none)
        with pytest.raises(AnswerAlreadyStartedError) as refused:
            asyncio.run(turn_keys.claim(_caller(), "acme", turn_key="turn-1", run_id=""))
    answered = routes._answered(refused.value, "<request_id>")
    return {
        "status": answered.status_code,
        "headers": answered.headers,
        "detail": _masked(answered.detail),
    }


def _whole() -> tuple[list[str], list[str]]:
    """The keys of a whole chat answer and the headers it answers with."""
    with pytest.MonkeyPatch.context() as mp:
        answer, _ = run_answer(mp, QUESTION, **_outcome("ok"))
    response = whole_response(answer)
    headers = [h for h in response.headers if h.lower() not in ("content-length", "content-type")]
    return sorted(json.loads(response.body)), headers


def _outcome_rows() -> list[dict[str, Any]]:
    """Each row of the outcome table with the (code, reason) pairs `outcome_row` answers
    with it, None standing for any code or any reason; a row it reaches only as the last
    resort (`other`) has none."""
    when: dict[str, list[tuple[str | None, str | None]]] = {key: [] for key in outcomes.ROWS}
    for (code, reason), key in outcomes._BY_REASON.items():
        when[key].append((code, reason))
    for reason, key in outcomes._ANY_CODE.items():
        when[key].append((None, reason))
    for code, key in outcomes._BY_CODE.items():
        when[key].append((code, None))
    return [
        {
            "row": key,
            "outcome": row.outcome,
            "next_step": row.next_step,
            "retryable": row.retry_helps,
            "category": row.category,
            "when": sorted(map(list, when[key]), key=lambda pair: [p or "" for p in pair]),
        }
        for key, row in outcomes.ROWS.items()
    ]


def _contract() -> dict[str, Any]:
    op = OPERATIONS_BY_NAME[runtime.ASSISTANT_OP]
    whole_keys, response_headers = _whole()
    return {
        "op": {
            "name": op.name,
            "maturity": op.maturity,
            "idempotent": op.idempotent,
            "required_role": op.required_role.name,
            "input": op.input_model.model_json_schema(),
            "output": op.output_model.model_json_schema(),
        },
        "chat": {
            "path": next(r.path for r in routes.router.routes),  # type: ignore[attr-defined]
            "request": REQUEST,
            "response_headers": [h.title() for h in response_headers],
            "event_order": EVENT_ORDER,
            "whole_keys": whole_keys,
        },
        "outcomes": _outcome_rows(),
        "streams": {
            **{name: _stream(name) for name in STREAMS},
            "misconfigured": _misconfigured(),
            "duplicate": _duplicate(),
        },
    }


def _snapshot() -> dict[str, Any]:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def test_the_wire_matches_the_snapshot() -> None:
    contract = json.loads(json.dumps(_contract(), sort_keys=True))
    if UPDATE:
        SNAPSHOT.write_text(json.dumps(contract, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert contract == _snapshot(), (
        "the assistant's wire shape changed: if that was intended, run "
        "LOOM_UPDATE_ASSISTANT_SNAPSHOT=1 .venv/bin/python -m pytest "
        "tests/unit/test_assistant_contract.py, then LOOM_UPDATE_CHAT_FIXTURES=1 "
        ".venv/bin/python -m pytest tests/unit/test_chat_app_stream_fixtures.py, and name "
        "the change in the commit"
    )


def test_the_route_reads_each_request_name(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each header and body field the snapshot lists changes what the chat route does:
    the credential it verifies, the namespace it answers in, the subject it acts for, the
    request id it echoes, the question the model reads and whether the answer streams."""
    http, rows = client
    verified = AsyncMock(side_effect=lambda *_a, **_k: _caller())
    monkeypatch.setattr(routes, "verify_bearer_header", verified)
    monkeypatch.setattr(settings, "trusted_callers", "alice")

    async def unread(*_: Any) -> str:
        raise AssertionError("the default namespace was read")

    monkeypatch.setattr(routes, "default_namespace", unread)
    headers = {
        "Authorization": "Bearer acme-token",
        "X-Loom-Namespace": "acme-runbooks",
        "X-Loom-On-Behalf-Of": "bob",
        "X-Request-Id": "req-contract-1",
    }
    asked: list[ScriptedModel] = []

    def answered(stream: bool) -> Any:
        asked.append(ScriptedModel(["Deploys freeze on Fridays."]))
        monkeypatch.setattr(model, "model_for", lambda *_: asked[-1])
        body = {
            "messages": [{"role": "user", "content": QUESTION}],
            "stream": stream,
            "loom": {"answer_chars": 400},
        }
        return http.post(ROUTE, headers=headers, json=body)

    streamed, whole = answered(True), answered(False)
    assert streamed.status_code == whole.status_code == 200
    row = rows[0]
    read = {
        "Authorization": [c.args[0] for c in verified.await_args_list] == ["Bearer acme-token"] * 2,
        "X-Loom-Namespace": row["identity"]["namespace"] == "acme-runbooks",
        "X-Loom-On-Behalf-Of": (row["subject"], row["impersonated_by"]) == ("bob", "alice"),
        "X-Request-Id": streamed.headers["X-Request-Id"] == row["request_id"] == "req-contract-1",
        "messages": QUESTION in json.dumps(asked[0].requests[0]),
        "loom": "\n\nWrite about 400 characters.\n\nCurrent time: "
        in [m for m in asked[0].requests[0] if m["role"] == "user"][-1]["content"],
        "stream": streamed.headers["content-type"].startswith("text/event-stream")
        and whole.json()["object"] == "chat.completion",
    }
    assert set(read) == {*REQUEST["headers"], *REQUEST["body"]}
    assert [name for name, held in read.items() if not held] == []


def _kind(event: Any) -> str:
    if event == "[DONE]":
        return event
    if "error" in event:
        return "error"
    return "mirrored" if event.get("mirrored") is True else str(event["object"])


def test_event_order_holds_in_every_stream() -> None:
    phase = {
        name: i for i, names in enumerate(_snapshot()["chat"]["event_order"]) for name in names
    }
    streams = _snapshot()["streams"]
    for name in STREAMS:
        kinds = [_kind(e) for e in streams[name]]
        failed = kinds[-1] == "error"
        assert ("error" in kinds) is failed and kinds.count("error") <= 1, name
        order = [phase[k] for k in (kinds[:-1] if failed else kinds)]
        assert order == sorted(order), (name, kinds)
        if not failed:
            assert kinds[-3:] == ["loom.citations", "loom.done", "[DONE]"], name
        # A failed answer sends no completion: its error event ends the stream.
        assert ("loom.done" in kinds) is not failed, name


def test_sdk_readers_skip_unknown_events() -> None:
    """The Python SDK's reader over the `ok` stream with an event it does not know put in
    at each place reads the same answer as without it."""
    events = [e for e in _snapshot()["streams"]["ok"] if e != "[DONE]"]
    future = {"object": "loom.future", "id": "x", "choices": [], "usage": {"prompt_tokens": 999}}

    def answer(stream: list[Any]) -> Any:
        reading = _Reading()
        text = [_read(event, reading) for event in stream]
        return reading.answer(), "".join(text)

    plain = answer(events)
    assert plain[0].searched and plain[0].coverage
    for at in range(len(events) + 1):
        assert answer([*events[:at], future, *events[at:]]) == plain, at


def test_a_chart_event_anywhere_adds_its_chart_and_leaves_the_rest_as_it_was() -> None:
    """The `chart` stream's `loom.chart` event put in at each place of the `ok` stream
    adds its chart to the answer the Python SDK reads, and changes nothing else: a reader
    that predates charts skips it as any `loom.*` event it does not know."""
    events = [e for e in _snapshot()["streams"]["ok"] if e != "[DONE]"]
    streams = _snapshot()["streams"]
    (chart,) = [e for e in streams["chart"] if isinstance(e, dict) and _kind(e) == "loom.chart"]

    def answer(stream: list[Any]) -> Any:
        reading = _Reading()
        text = [_read(event, reading) for event in stream]
        return reading.answer(), "".join(text)

    plain, text = answer(events)
    for at in range(len(events) + 1):
        read, read_text = answer([*events[:at], chart, *events[at:]])
        assert read_text == text, at
        assert [c.receipt for c in read.charts] == [chart["chart"]["receipt"]], at
        assert dataclasses.replace(read, charts=()) == plain, at


def test_an_answer_from_an_older_server_reads_no_searches_and_no_coverage() -> None:
    events = [e for e in _snapshot()["streams"]["ok"] if e != "[DONE]"]
    older = [
        {k: v for k, v in e.items() if k not in ("searched", "coverage")}
        if isinstance(e, dict)
        else e
        for e in events
    ]
    reading = _Reading()
    for event in older:
        _read(event, reading)
    assert (reading.answer().searched, reading.answer().coverage) == ((), None)


def test_outcomes_match_the_table() -> None:
    """Every row of the outcome table is in the snapshot once, and each (code, reason)
    the snapshot gives a row answers with that row."""
    rows = _snapshot()["outcomes"]
    assert [r["row"] for r in rows] == list(outcomes.ROWS)
    for entry in rows:
        row = outcomes.ROWS[entry["row"]]
        assert (row.outcome, row.next_step, row.retry_helps, row.category) == (
            entry["outcome"],
            entry["next_step"],
            entry["retryable"],
            entry["category"],
        )
        for code, reason in entry["when"]:
            got = outcomes.outcome_row(
                code or "ANY_CODE", "any_reason" if reason is None else reason
            )
            assert got is row, (entry["row"], code, reason)


def test_schemas_agree_with_the_stable_snapshot() -> None:
    """This snapshot and the stable contracts pin the same `assistant.ask`, and the same
    chat route: a change updates both or fails."""
    pinned, snap = json.loads(STABLE.read_text(encoding="utf-8")), _snapshot()
    op, ask = snap["op"], pinned["ops"]["assistant.ask"]
    assert (op["maturity"], ask["maturity"], ask["contract"]) == ("stable", "stable", 1)
    assert flatten_schema(op["input"], side="input") == ask["input"]
    assert flatten_schema(op["output"], side="output") == ask["output"]
    chat = snap["chat"]
    assert chat["path"] in pinned["routes"]
    assert chat["request"]["body"] == sorted(ChatCompletionsRequest.model_fields)
    # The `ok` answer sets none of the keys sent only when set.
    fields = ChatCompletionAnswer.model_fields
    sometimes = {name for name, f in fields.items() if f.exclude_if is not None}
    assert chat["whole_keys"] == sorted(fields.keys() - sometimes)


def test_each_stream_event_holds_to_its_pinned_model() -> None:
    """Every pinned event of every example stream validates against the route's model of
    it, which refuses a key it does not declare; the `ok` stream sends each of them but
    the head frame, which only a private answer sends, `loom.chart`, which the `chart`
    stream sends, and `loom.text_retry`, which the `corrected` stream sends."""
    sent: dict[str, set[str]] = {}
    for name, events in _snapshot()["streams"].items():
        if not isinstance(events, list):
            continue  # a refusal, answered before any event
        for event in events:
            if (kind := _kind(event)) in CHAT_EVENTS:
                CHAT_EVENTS[kind].model_validate(event)
                sent.setdefault(name, set()).add(kind)
    assert sent["ok"] == CHAT_EVENTS.keys() - {"mirrored", "loom.chart", "loom.text_retry"}
    assert "loom.chart" in sent["chart"]
    assert "loom.text_retry" in sent["corrected"]
