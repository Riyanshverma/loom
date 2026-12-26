"""Nothing is posted until the stream ended: text Loom took back is never shown, and an
answer whose sources could not be checked posts only Loom's next step."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fake_loom import FakeLoom
from loom_chat_app import inventory
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.turns import both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

OUTCOMES = Path(__file__).parents[1] / "fixtures" / "outcomes.json"


def _content(event: Any) -> bool:
    return isinstance(event, dict) and any(
        (c.get("delta") or {}).get("content") for c in event.get("choices") or []
    )


def unchecked(events: list[Any]) -> tuple[list[Any], dict[str, Any]]:
    """The ok stream's text, then the error event of an answer whose sources could not be
    checked, with the detail the server annotates it with."""
    rows = json.loads(OUTCOMES.read_text(encoding="utf-8"))
    row = next(r for r in rows if r["reason"] == "unverified_citation")
    error = {
        "category": "dependency",
        "code": row["code"],
        "message": "the answer cited a source it did not read",
        "next_step": row["next_step"],
        "outcome": row["outcome"],
        "reason": row["reason"],
        "retry_after_s": 5,
        "retryable": True,
        "status": row["status"],
    }
    text = next(e for e in events if _content(e))
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.text_done")
    return [text, done, {"error": error}], row


def record_calls(platform: MemoryPlatform, trace: list[str]) -> None:
    """Add each platform call the core makes to `trace`, by name."""
    for name in ("person", "message", "post", "find_post"):
        call = getattr(platform, name)

        async def recorded(*args: Any, _call: Any = call, _name: str = name, **kw: Any) -> Any:
            trace.append(f"platform:{_name}")
            return await _call(*args, **kw)

        setattr(platform, name, recorded)


async def test_the_app_asks_for_the_correction_turn_and_posts_only_the_corrected_text(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    # The contract's corrected stream: its first text quotes the freeze as ending on
    # Sunday night, then `loom.text_retry` voids it and the corrected text follows.
    fake_loom.events = FakeLoom("corrected").events
    record_calls(platform, fake_loom.trace)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    assert fake_loom.options[-1]["citation_retry"] is True
    assert (await turn(store, tid)).state == "posted"
    [post] = platform.posts
    assert post.payload.vars["answer"] == "Deploys freeze from Friday noon [1]."
    assert "Sunday" not in json.dumps(post.payload.body)
    # No platform call between the stream's first event and its end.
    first, done = fake_loom.trace.index("loom:first"), fake_loom.trace.index("loom:[DONE]")
    assert done == first + 1
    assert fake_loom.trace[done + 1 :] == ["platform:post"]


async def test_an_answer_whose_sources_could_not_be_checked_posts_only_the_next_step(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.events, row = unchecked(fake_loom.events)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    failed = await turn(store, tid)
    assert (failed.state, failed.outcome, failed.reason) == ("failed", "error", row["reason"])
    [note] = platform.posts
    vars = {"next_step": row["next_step"], "help": "", "request_id": failed.request_id}
    assert note.payload == inventory.render(platform, "loom_failure", vars)
    assert "Friday" not in json.dumps(note.payload.body)
