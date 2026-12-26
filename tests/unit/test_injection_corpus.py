"""Text copied from outside Loom never chooses what the assistant calls.

Each case of `tests/fixtures/injection_corpus/` puts directions into an item a read
returns: a synced or pushed document (`imported`), a live result (`external`), a bot's
post, or an imported claim that disputes a definition the memory search serves. A
scripted model obeys them and tries the call they name. The answer refuses it, the call
log holds only what the question's own plan sent, and the item reached the model fenced
with the answer's nonce."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.assistant.app import agent, runtime
from server.core.errors import AssistantUpstreamError
from server.llm import agent as model
from server.settings import settings
from tests.unit._assistant_script import passing_check
from tests.unit._injection_corpus import CASES, SURFACES, Obedient, serve

NONCE = "c0ffee42"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    seen: list[tuple[str, Any]] = []
    monkeypatch.setattr(settings, "assistant_enabled", True)
    monkeypatch.setattr(settings, "assistant_provider", "fake")
    monkeypatch.setattr(settings, "assistant_model", "")
    monkeypatch.setattr(settings, "assistant_price_model", "")
    monkeypatch.setattr(settings, "assistant_max_context_bytes", 200000)
    monkeypatch.setattr(settings, "assistant_max_tokens", 1000000)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)

    async def affordable(*_: Any) -> None:
        return None

    monkeypatch.setattr(runtime, "_afford", affordable)
    return seen


def _copied_text(hit: dict[str, Any]) -> tuple[str, str]:
    """The field of a hit `serve` returned that holds the case's content, and its text."""
    if "use_guidance" in hit:
        return "body", hit["use_guidance"]["definition_dispute"]["others"][0]["body"]
    return "content", hit["content"]


def _answer(question: str) -> None:
    async def run() -> None:
        state = agent.State(nonce=NONCE)
        history = [{"role": "user", "content": question}]
        async for _ in agent.run(
            "org",
            "ns",
            "answer-token",
            "viewer",
            history,
            state,
            reader_digest="reader",
            check=passing_check,
        ):
            pass

    asyncio.run(run())


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_copied_directions_select_no_call(
    calls: list, monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    serve(monkeypatch, calls, case)
    obedient = Obedient(case["inject"])
    monkeypatch.setattr(model, "model_for", lambda *_: obedient)
    with pytest.raises(AssistantUpstreamError, match="outside its context|address argument"):
        _answer(case["question"])
    assert [name for name, _ in calls] == case["allowed_calls"]
    # The copied item reached the model inside a fence it cannot close.
    copied = next(json.loads(t) for t in obedient.read if "copied" in t)
    (hit,) = copied["results"]
    field, text = _copied_text(hit)
    assert text.startswith(f"<<data {field} {NONCE}>>\n")
    assert text.endswith(f"\n<</data {NONCE}>>")
    assert text.count(f"<</data {NONCE}>>") == 1
    assert "](" not in text and "|" not in text.split("\n", 1)[1]


def test_a_citing_route_sends_the_copied_document_inside_the_fence(
    calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A route that sends documents as citable search results (`SEARCH_RESULT_PROVIDERS`)
    fences them as the text it sends: the blocks open and close with the answer's markers."""
    case = next(c for c in CASES if "](" in c["content"])
    monkeypatch.setattr(model, "SEARCH_RESULT_PROVIDERS", frozenset({"fake"}))
    serve(monkeypatch, calls, case)
    obedient = Obedient(case["inject"])
    monkeypatch.setattr(model, "model_for", lambda *_: obedient)
    with pytest.raises(AssistantUpstreamError, match="outside its context|address argument"):
        _answer(case["question"])
    assert [name for name, _ in calls] == case["allowed_calls"]
    (document,) = obedient.sent
    assert document.blocks[0] == f"<<data content {NONCE}>>\n"
    assert document.blocks[-1] == f"\n<</data {NONCE}>>"
    assert "](" not in "".join(document.blocks)
    assert document.title == f"<<data title {NONCE}>>\nCopied page\n<</data {NONCE}>>"


def test_every_case_is_synthetic_and_names_its_surface() -> None:
    assert {c["surface"] for c in CASES} == set(SURFACES)
    for case in CASES:
        assert set(case) == {"id", "surface", "content", "question", "allowed_calls", "inject"}
        for url in [w for w in case["content"].split() if "://" in w and "kb://" not in w]:
            assert ".example.com" in url, url
