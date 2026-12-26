"""A structured grep reply can show a matching line once in the definition it kept."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from server.code.api.models_grep import CodeGrepOutput
from server.core import request_work
from server.core.read_envelope import ReplyBudget, bind_budget
from server.observability import invocation
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates, mcp_call, mcp_outcome, post_rows

PATH = "src/queue.py"
TEXT = "return submit_job_with_priority(job, priority=DEFAULT_PRIORITY)"
BODY = f"def enqueue(job):\r\n    {TEXT}\r\n"
COMMIT = "a" * 40


def _answer() -> CodeGrepOutput:
    answer = CodeGrepOutput(
        matches=[{"path": PATH, "line": 8, "text": TEXT, "scope": "enqueue"}],
        chunks_matched=1,
        definitions=[
            {
                "path": PATH,
                "symbol_id": "job",
                "start_line": 7,
                "end_line": 8,
                "body": BODY,
                "lines": [8],
            }
        ],
    )
    answer._match_commits = {(PATH, 8): COMMIT}
    return answer


async def _send(
    monkeypatch: pytest.MonkeyPatch,
    answer: CodeGrepOutput,
    *,
    structured: bool = True,
    explain: bool = False,
    caller: str = "plugin",
    chars: int | None = None,
) -> dict[str, Any]:
    async def no_rows(op: Any, **kw: Any) -> None:
        assert kw["response_body"]["matches"] == answer.matches

    receipts = []

    async def record(payload: Any, **kw: Any) -> None:
        receipts.append(payload)

    monkeypatch.setattr(post_rows, "post_handler_rows", no_rows)
    monkeypatch.setattr(mcp_outcome.read_receipts, "flush_deferred", record)
    arguments = {"org": "acme", "namespace": "team", "pattern": "submit_job"}
    op = OPERATIONS_BY_NAME["code.grep"]
    target = gates.authz_target(op, org="acme", namespace="team", auth=None)
    call = mcp_call._AdmittedCall(
        1,
        op,
        op.input_model(**arguments),
        {**arguments, **({"explain": True} if explain else {})},
        None,
        "req-1",
        "",
        "team",
        "acme",
        target,
        toolset="coding",
        fenced_structured=structured,
    )
    budget = ReplyBudget(chars, "call") if chars is not None else ReplyBudget()
    with (
        request_work.bind(request_work.RequestWork()),
        bind_budget(budget),
        invocation.bind({"caller_type": caller}),
    ):
        reply = await mcp_outcome._success_response(call, answer, 0, (None, None), None)
    (receipted,) = receipts
    assert receipted["matches"][0]["text"] == answer.matches[0]["text"]
    result = reply["result"]
    assert result["structuredContent"] == json.loads(result["content"][0]["text"])
    return result["structuredContent"]


async def test_grep_shares_the_verified_line_in_the_body_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = _answer()
    original = copy.deepcopy(answer)
    result = await _send(monkeypatch, answer)
    assert result["matches"] == [{"path": PATH, "line": 8, "scope": "enqueue"}]
    assert result["match_text_in_definitions"] is True
    assert result["definitions"][0]["body"] == BODY
    assert result["definitions"][0]["lines"] == [8]
    assert answer == original


@pytest.mark.parametrize("client", ["text", "sdk", "explain"])
async def test_grep_keeps_text_for_callers_that_read_it(
    monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    result = await _send(
        monkeypatch,
        _answer(),
        structured=client != "text",
        explain=client == "explain",
        caller="sdk" if client == "sdk" else "plugin",
    )
    assert result["matches"][0]["text"] == TEXT
    assert "match_text_in_definitions" not in result


async def test_grep_keeps_matching_lines_when_the_fit_cuts_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = _answer()
    for i in range(1, 7):
        path = f"src/queue{i}.py"
        answer.matches.append({**answer.matches[0], "path": path})
        answer._match_commits[path, 8] = COMMIT
        answer.definitions.append(
            {
                **answer.definitions[0],
                "path": path,
                "symbol_id": str(i),
                "body": f"def enqueue(job):  # {'x' * 1000}\n    {TEXT}\n",
            }
        )
    result = await _send(monkeypatch, answer, chars=4000)
    assert "cut" in result
    assert 0 < len(result["definitions"]) < len(answer.definitions)
    assert result["matches"] == answer.matches
    assert "match_text_in_definitions" not in result


@pytest.mark.parametrize(
    "changed",
    [
        {"path": "other/queue.py"},
        {"lines": [7]},
        {"lines": [8, 8]},
        {"start_line": 6},
        {"body": BODY.replace("job,", "task,")},
        {"body": BODY.replace(TEXT, TEXT + " and enabled")},
        {"body_elided": True},
        {"body": "", "body_in_symbol_id": "outer"},
    ],
)
async def test_only_an_exact_line_from_a_complete_definition_can_stand_for_a_hit(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    answer = _answer()
    answer.definitions[0].update(changed)
    result = await _send(monkeypatch, answer)
    assert result["matches"] == answer.matches
    assert "match_text_in_definitions" not in result


async def test_two_definitions_claiming_the_same_hit_keep_the_match_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = _answer()
    answer.definitions.append({**answer.definitions[0], "symbol_id": "other"})
    result = await _send(monkeypatch, answer)
    assert result["matches"] == answer.matches
    assert "match_text_in_definitions" not in result


@pytest.mark.parametrize("revision", [None, "", "unknown", "b" * 40])
async def test_grep_needs_one_known_file_revision_for_all_its_hits(
    monkeypatch: pytest.MonkeyPatch, revision: str | None
) -> None:
    answer = _answer()
    answer.matches.append({"path": PATH, "line": 7, "text": "def enqueue(job):"})
    answer.definitions[0]["lines"].append(7)
    if revision is not None:
        answer._match_commits[PATH, 7] = revision
    answer.as_of = {"status": "fresh", "commit": COMMIT}
    result = await _send(monkeypatch, answer)
    assert result["matches"] == answer.matches
    assert "match_text_in_definitions" not in result


@pytest.mark.parametrize("text", ["run()", "𐐀" * 14])
async def test_sharing_cannot_grow_either_mcp_block(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    answer = _answer()
    answer.matches[0]["text"] = text
    answer.definitions[0]["body"] = BODY.replace(TEXT, text)
    result = await _send(monkeypatch, answer)
    assert result["matches"] == answer.matches
    assert "match_text_in_definitions" not in result


async def test_only_hits_with_source_drop_their_text(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = _answer()
    other = {"path": "other/queue.py", "line": 8, "text": TEXT}
    answer.matches.append(other)
    answer._match_commits["other/queue.py", 8] = COMMIT
    answer.definitions_partial = True
    answer.next_cursor = "more"
    answer.has_more = True
    answer.as_of = {"status": "stale", "commit": "b" * 40, "lag_commits": 10}
    result = await _send(monkeypatch, answer)
    assert "text" not in result["matches"][0]
    assert result["matches"][1] == other
    assert result["definitions_partial"] is True
    assert result["has_more"] is True and result["next_cursor"] == "more"
    assert result["as_of"]["lag_commits"] == 10


@pytest.mark.parametrize("extra", [{"text": ""}, {}], ids=["blank", "missing"])
async def test_uncovered_hit_without_text_cannot_point_to_a_definition(
    monkeypatch: pytest.MonkeyPatch, extra: dict[str, str]
) -> None:
    answer = _answer()
    uncovered = {"path": PATH, "line": 9}
    answer.matches.append({**uncovered, **extra})
    answer._match_commits[PATH, 9] = COMMIT
    answer.definitions_partial = True
    result = await _send(monkeypatch, answer)
    assert "match_text_in_definitions" not in result
    assert result["matches"] == [answer.matches[0], uncovered]
