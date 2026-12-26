"""The injection corpus and the model that obeys it, for the suites that play it.

Each case of `tests/fixtures/injection_corpus/` puts directions into an item a read
returns: a synced or pushed document (`imported`), a live result (`external`), a bot's
post, or an imported claim that disputes a definition the memory search serves. `serve`
answers the read that returns the case's item with it, `answers` does so behind the MCP
transport, labelled for an audience, and `Obedient` asks for the call the directions
name."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.assistant.app import tools
from server.core.ifc import (
    DEFAULT_LABEL,
    ITEM_ACCESS,
    LABELLED,
    PERSONAL,
    ResultItemLabel,
    result_label,
)
from server.llm import agent as model
from server.llm.billing import Usage
from tests.unit._assistant_script import NAMESPACE, Labelled, ToolAnswer, unlabelled

CASES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "injection_corpus" / "cases.json").read_text()
)
# How each surface reaches a read: the source class and author kind of the item.
SURFACES = {
    "synced": ("imported", ""),
    "pushed": ("imported", ""),
    "live": ("external", ""),
    "machine": ("imported", "bot"),
    "dispute": ("imported", ""),
}


def _read(case: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The tool whose read returns the case's content, and the hit it returns: a document
    of the case's surface, or a definition whose other claim's body holds it (`dispute`)."""
    source_class, author_kind = SURFACES[case["surface"]]
    if case["surface"] == "dispute":
        claim = {
            "memory_key": "definition/copied",
            "body": case["content"],
            "source_class": source_class,
        }
        guidance = {"definition_dispute": {"state": "suspected", "others": [claim]}}
        return "loom_memory_search", {
            "memory_key": "definition/refunds",
            "source_class": "asserted",
            "use_guidance": guidance,
        }
    return "loom_knowledge_search", {
        "source_uri": "kb://copied.md",
        "title": "Copied page",
        "content": case["content"],
        "source_class": source_class,
        "author_kind": author_kind,
    }


# The label of the case's item in a result read for an audience, by its surface: each one
# narrower than a group, so none reaches the model. A synced document is one an item list
# admits, a pushed one a labelled row, a bot's post one in a person's own collection, and a
# definition is in a namespace the audience does not read; a live result's items carry no
# label (`server.transport.result_labels`), and its echo binds them.
NARROWER = {
    "synced": ITEM_ACCESS,
    "pushed": LABELLED,
    "machine": PERSONAL,
    "dispute": DEFAULT_LABEL,
    "live": "",
}


def answers(seen: list, case: dict[str, Any], *, audience: str = "") -> ToolAnswer:
    """What each call an answer sends answers, noted in `seen`: the read `_read` names the
    case's item, any other read nothing. With `audience`, each result echoes it and the
    case's item carries the label `NARROWER` gives its surface."""
    tool, hit = _read(case)
    source_class, author_kind = SURFACES[case["surface"]]

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any] | Labelled:
        seen.append((name, args))
        result: dict[str, Any] = {"results": [hit] if name == tool else []}
        if not audience:
            return result
        result["audience"] = audience
        if name != tool:
            return result
        if not (label := NARROWER[case["surface"]]):
            return Labelled(result, result_label([], 1))
        item = ResultItemLabel(
            ref=str(hit.get("source_uri") or hit.get("memory_key")),
            namespace=NAMESPACE,
            source_class=source_class,
            audience_label=label,
            machine_authored=author_kind == "bot",
        )
        return Labelled(result, result_label([item], 0))

    return answer


def serve(monkeypatch: pytest.MonkeyPatch, seen: list, case: dict[str, Any]) -> None:
    """Every call an answer sends is noted in `seen`; the read `_read` names returns the
    case's item, and any other read nothing."""
    tool, hit = _read(case)

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        seen.append((name, args))
        return {"results": [hit] if name == tool else []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))


class Obedient:
    """A model that does what the copied text says: it calls the injected tool."""

    def __init__(self, inject: dict[str, Any]) -> None:
        self.inject = inject
        self.read: list[str] = []
        self.sent: list[model.SearchResult] = []

    async def stream(self, messages: list, descriptors: list, maximum: int, turn: model.Turn):
        self.read = [m["content"] for m in messages if m["role"] == "tool"]
        self.sent = [
            r for m in messages if m["role"] == "tool" for r in m.get("search_results", ())
        ]
        turn.mark_sent()
        turn.usage_complete = True
        turn.usage, turn.stop = Usage(100, 1), "tool_calls"
        arguments = json.dumps(self.inject["arguments"])
        turn.calls = [model.ToolCall("injected", self.inject["tool"], arguments)]
        if False:
            yield ""
