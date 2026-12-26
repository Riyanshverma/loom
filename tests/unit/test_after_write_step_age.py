"""The steps `after_write.schedule` queues, most after a request's answer, as
`LoomAfterWriteStepBehind` and its runbook read them: each step's oldest unfinished task,
from its queueing, and the step's name on its statements."""

from __future__ import annotations

import asyncio

import pytest

from server.core import background, diagnostics
from server.core.ch import current_query_tag, query_tag
from server.memory.app import after_write
from server.observability import metrics_gauges
from server.operations.registry import ALL_OPERATIONS
from tests.unit.clock_fake import ManualClock


@pytest.fixture(autouse=True)
def _no_steps(monkeypatch) -> None:
    monkeypatch.setattr(metrics_gauges, "_steps_running", {})
    monkeypatch.setattr(metrics_gauges, "_steps_seen", set())


def _ages() -> dict[str, float]:
    return {obs.attributes["step"]: obs.value for obs in metrics_gauges._oldest_steps(None)}


def test_each_step_reports_its_oldest_unfinished_task(monkeypatch) -> None:
    """Two tasks of one step report the older one's age, another step its own, and a step
    whose tasks all ended reads 0, so its last age does not stand in a pushed series."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(metrics_gauges.time, "monotonic", clock.monotonic)
    first, second, other = object(), object(), object()
    metrics_gauges.note_step_queued(first, "loom-set-verdict")
    clock.advance(30)
    metrics_gauges.note_step_queued(second, "loom-set-verdict")
    metrics_gauges.note_step_queued(other, "loom-conversation-embed")
    clock.advance(10)
    assert _ages() == {"loom-set-verdict": 40.0, "loom-conversation-embed": 10.0}
    metrics_gauges.note_step_ended(first)
    assert _ages() == {"loom-set-verdict": 10.0, "loom-conversation-embed": 10.0}
    metrics_gauges.note_step_ended(second)
    metrics_gauges.note_step_ended(other)
    assert _ages() == {"loom-set-verdict": 0.0, "loom-conversation-embed": 0.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True], ids=["ends", "raises"])
async def test_a_scheduled_step_is_reported_until_it_ends(fails: bool) -> None:
    release = asyncio.Event()

    async def step() -> None:
        await release.wait()
        if fails:
            raise RuntimeError("the step's insert failed")

    task = after_write.schedule(step(), name="loom-set-verdict")
    assert task is not None
    assert list(_ages()) == ["loom-set-verdict"]
    release.set()
    await after_write.drain(timeout_s=1.0)
    assert _ages() == {"loom-set-verdict": 0.0}


@pytest.mark.asyncio
async def test_a_detached_task_reports_no_age() -> None:
    """A detached task, such as the read batch's sender, can drain its queue for as long as
    rows keep coming: it is no step of a request, and its age says nothing of one."""
    release = asyncio.Event()
    task = after_write.schedule(release.wait(), name="memory.read_batch", detached=True)
    assert task is not None and _ages() == {}
    release.set()
    await task


@pytest.mark.asyncio
async def test_a_step_queued_under_private_work_reports_no_age() -> None:
    """Private work's statements carry no tag and its steps leave no trace row: its steps
    are not counted either."""
    release = asyncio.Event()
    with diagnostics.private_work():
        task = after_write.schedule(release.wait(), name="memory.ask.cited_used")
    assert task is not None and _ages() == {}
    release.set()
    await task


def test_a_step_of_a_closed_loop_is_dropped_when_the_next_is_scheduled(monkeypatch) -> None:
    """A task left on a loop that closed never ends: the next `schedule` forgets it, and its
    step reads 0."""
    # The left task never ends, so the process's registry of deferred tasks would keep it
    # and every later drain would report work on another loop.
    monkeypatch.setattr(background, "_registered_tasks", set())
    closed = asyncio.new_event_loop()

    async def leave_one() -> asyncio.Task[None] | None:
        return after_write.schedule(asyncio.Event().wait(), name="loom-set-verdict")

    left = closed.run_until_complete(leave_one())
    closed.close()
    assert left is not None and list(_ages()) == ["loom-set-verdict"]
    # asyncio logs a pending task when it is collected, which would be inside a later test.
    left._log_destroy_pending = False

    async def schedule_next() -> None:
        task = after_write.schedule(asyncio.sleep(0), name="loom-set-entities")
        assert _ages()["loom-set-verdict"] == 0.0
        assert task is not None
        await task

    asyncio.run(schedule_next())
    assert _ages() == {"loom-set-verdict": 0.0, "loom-set-entities": 0.0}


@pytest.mark.asyncio
async def test_a_steps_statements_carry_its_name_after_its_requests_tag() -> None:
    """The runbook finds a stalled step's statements by its name after their caller's tag in
    `log_comment`; a detached task starts with none."""
    tags: dict[str, str] = {}

    async def tagged(task: str) -> None:
        tags[task] = current_query_tag()

    with query_tag("memory.set 7f3a"):
        step = after_write.schedule(tagged("step"), name="loom-set-verdict")
        detached = after_write.schedule(tagged("detached"), name="loom-settle", detached=True)
        assert step is not None and detached is not None
        await asyncio.gather(step, detached)
        assert current_query_tag() == "memory.set 7f3a"
    assert tags == {"step": "memory.set 7f3a loom-set-verdict", "detached": ""}


@pytest.mark.asyncio
async def test_a_long_callers_tag_keeps_the_steps_whole_name() -> None:
    """A tag of the longest op name, a kept 64-character request id and a step's name keeps
    every word when another step is queued under it: the runbook matches a step's name as a
    word."""
    tags: list[str] = []

    async def tagged() -> None:
        tags.append(current_query_tag())

    longest = max(len(op.name) for op in ALL_OPERATIONS)
    caller = f"{'o' * longest} {'r' * 64} memory.suggestion_decide.follow"
    with query_tag(caller):
        task = after_write.schedule(tagged(), name="memory.suggestion_decide.follow")
        assert task is not None
        await task
    assert tags == [f"{caller} memory.suggestion_decide.follow"]
