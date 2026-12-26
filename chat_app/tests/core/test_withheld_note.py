"""When Loom leaves out sources the asker may read because the conversation's audience
may not, the asker alone is told beside the answer, with no count and no source named;
an answer sent to the asker carries the note in its direct conversation, and a direct
conversation never gets it. An answer Loom's outbound screen withheld posts nothing for
the audience: the asker alone is told why, in words that name nothing found."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest
from fake_loom import FakeLoom
from loom_chat_app.adapters.base import Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.turns import DM, QUESTION, both_passes, in_channel, mention, placed, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

THREAD = Target("channel-1", "m1")
SKIPPED = {"leg": "live:payroll", "state": "skipped", "reason": "audience"}
# A source fed by a namespace the audience cut, searched only in part.
PARTIAL = {"leg": "knowledge", "state": "partial", "reason": "audience", "hits": 3}


@pytest.mark.parametrize(
    "coverage",
    [
        {"complete": True, "legs": [], "withheld": {"audience": 2}},
        {"withheld": {"label": 1}},
        {"legs": [SKIPPED]},
        {"complete": False, "legs": [PARTIAL]},
    ],
    ids=["audience", "label", "skipped_source", "partly_searched_source"],
)
async def test_what_the_audience_left_out_is_told_to_the_asker_beside_the_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
    coverage: dict[str, Any],
) -> None:
    in_channel(platform, "public")
    fake_loom.coverage = coverage
    done = await mention(store, platform, make_runner())
    assert done.state == "posted"
    assert placed(platform) == [
        ("answer", THREAD, ""),
        ("withheld_for_audience", THREAD, "member-1"),
    ]
    # Neither how much was left out nor what: no count, and no post names the source.
    note = platform.posts[1]
    assert not re.search(r"\d", note.text)
    assert not any("payroll" in p.text for p in platform.posts)
    assert counted["WITHHELD_NOTES"] == 1


async def test_an_answer_with_nothing_left_out_for_the_audience_gets_no_note(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
) -> None:
    in_channel(platform, "public")
    timed_out = {"leg": "live:wiki", "state": "skipped", "reason": "timeout"}
    fake_loom.coverage = {"complete": False, "legs": [timed_out], "withheld": {"audience": 0}}
    await mention(store, platform, make_runner())
    assert placed(platform) == [("answer", THREAD, "")]
    assert counted["WITHHELD_NOTES"] == 0


async def test_an_answer_sent_to_the_asker_carries_the_note_in_its_thread(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "private")
    fake_loom.coverage = {"withheld": {"label": 1}}
    await mention(store, platform, make_runner())
    answer, note, pointer = platform.posts
    assert answer.target == DM
    beside = Target(answer.posted.conversation, answer.posted.key)
    assert (note.payload.entry, note.target, note.private_to) == (
        "withheld_for_audience",
        beside,
        "",
    )
    assert (pointer.payload.entry, pointer.target) == ("delivered_pointer", THREAD)


async def test_a_direct_conversation_gets_no_note_of_what_was_left_out(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.coverage = {"complete": True, "legs": [], "withheld": {"audience": 2}}
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    assert (await turn(store, tid)).delivery == "thread"
    assert [p.payload.entry for p in platform.posts] == ["answer"]
    assert "audience" not in fake_loom.options[-1]


@pytest.mark.parametrize(
    ("withheld", "entry"),
    [
        ("block", "withheld_by_screen_block"),
        ("unavailable", "withheld_by_screen"),
        ("newer", "withheld_by_screen"),
    ],
)
async def test_an_answer_the_outbound_screen_withheld_is_told_to_the_asker_alone(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    counted: Counter[str],
    withheld: str,
    entry: str,
) -> None:
    in_channel(platform, "public")
    fake_loom.answers[QUESTION] = ""
    fake_loom.coverage = {"complete": True, "legs": [], "withheld": {"screen": 1}}
    fake_loom.done = {"screen_withheld": withheld}
    done = await mention(store, platform, make_runner())
    assert (done.state, done.reason) == ("failed", "screen_withheld")
    assert placed(platform) == [(entry, THREAD, "member-1")]
    assert not re.search(r"\d", platform.posts[0].text)
    assert counted["WITHHELD_NOTES"] == 0


async def test_an_empty_answer_the_screen_did_not_withhold_is_still_empty(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public")
    fake_loom.answers[QUESTION] = ""
    fake_loom.done = {"screen_withheld": "block"}
    done = await mention(store, platform, make_runner())
    assert (done.state, done.reason) == ("failed", "empty_answer")
    assert [p.payload.entry for p in platform.posts] == ["empty_answer"]
