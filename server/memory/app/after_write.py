"""Side effects of a committed write, written beside the response.

A point write's own rows (`loom.memory` + `loom.memory_embeddings`) are the read-your-write
contract and stay awaited, except the search document of an ordinary new memory, written
after the answer (`set_after_answer`). What the write *projects* — the entity graph rows of
`memory.set`, the BM25 statistics of a late row — is fail-open, repaired by a worker or a
reindex when it is lost, and read by nothing on the write's own path, so it runs after the
response: each is a few more inserts, seconds of them when the service's inserts are slow.

`schedule` runs such a coroutine as a task of the request (it keeps the request's context,
so its statements carry the request's `log_comment` with the step's name after it, unless it
is `detached`: a task that outlives the request starts with an empty one); the set holds the
live tasks of the running loop, and `drain()` at shutdown lets them land before the
ClickHouse client goes away. A task scheduled with a `scope` (org, namespace) can be waited
on by a read of that namespace in the same process (`settle`); the other processes see a
graph projection in flight through `server/memory/app/graph_write_marks.py`. A task that
keeps the request's context runs as a step of its own (`write_trace.timed_step`): its spans
stay out of the request's trace row, and when the request reached its durable write,
loom.write_trace records the step's run and lag. The age of each such step's oldest
unfinished task, from its queueing, is the gauge `loom.after_write.oldest_step_seconds`,
which `LoomAfterWriteStepBehind` reads.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Awaitable, Coroutine
from typing import Any

from server.core import lease_writes, pg
from server.core.background import register_deferred_task
from server.core.ch import set_query_tag, step_tag
from server.observability import metrics_gauges, write_trace

log = logging.getLogger("server.memory.app.after_write")

_TASKS: set[asyncio.Task[Any]] = set()
# The live tasks `drain` cancels once its wait ends (`cancel_at_drain`).
_CANCELLED_AT_DRAIN: set[asyncio.Task[Any]] = set()
# not a setting: what a task cancelled at shutdown has for its cleanup, an insert or two
_CLEANUP_S = 2.0
_SCOPES: dict[asyncio.Task[Any], tuple[str, str]] = {}


def schedule(
    coro: Coroutine[Any, Any, Any],
    *,
    name: str,
    scope: tuple[str, str] | None = None,
    detached: bool = False,
    cancel_at_drain: bool = False,
) -> asyncio.Task[Any] | None:
    """Run `coro` after the response; None (and the coroutine awaited by
    nobody is closed) when no loop is running. `scope` is the (org, namespace)
    the task writes, for `settle`. `detached` runs it with an empty context: a
    task that outlives its request and sends other requests' rows carries none
    of the request's tag, deadline or identity. Either way it waits for Postgres
    as background work does (`pg.leave_request`), and it is outside the memory refusal
    fence block it was scheduled in (`lease_writes.leave_refusal_block`): that block never
    waits for it. `cancel_at_drain` cancels it if it still runs once `drain` stops
    waiting."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return None
    # Only live tasks of this loop stay in the set (a task of a
    # closed loop can never complete or be discarded).
    for stale in [t for t in _TASKS if t.done() or t.get_loop() is not loop]:
        _TASKS.discard(stale)
        _CANCELLED_AT_DRAIN.discard(stale)
        _SCOPES.pop(stale, None)
        metrics_gauges.note_step_ended(stale)
    if detached:
        task = loop.create_task(coro, name=name, context=contextvars.Context())
    else:
        context = lease_writes.leave_refusal_block(pg.leave_request(contextvars.copy_context()))
        # Its statements carry its name after its caller's tag.
        context.run(set_query_tag, step_tag(name))
        task = loop.create_task(write_trace.timed_step(coro, step=name), name=name, context=context)
        # A step cancelled before it started never awaits `coro`; closing it then keeps it
        # from being collected unawaited, and does nothing to one that ran.
        task.add_done_callback(lambda _t: coro.close())
        # Not for a detached task: it drains a queue for as long as rows keep coming.
        metrics_gauges.note_step_queued(task, name)
        task.add_done_callback(metrics_gauges.note_step_ended)
    register_deferred_task(task)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    if cancel_at_drain:
        _CANCELLED_AT_DRAIN.add(task)
        task.add_done_callback(_CANCELLED_AT_DRAIN.discard)
    if scope is not None:
        _SCOPES[task] = scope
        task.add_done_callback(_forget_scope)
    task.add_done_callback(_note_failure)
    return task


def index_late_rows(rows: list[dict[str, Any]], *, ch: Any) -> asyncio.Task[Any] | None:
    """Fold a write's late embedding rows into the BM25 statistics after the response
    (`server/memory/store/bm25_stats.py`). A row is late when its write was slow (a long
    embed or judge, slow inserts), so the write does not also wait on these inserts; a
    miss only skews BM25 weights. No task for a write with no late row."""
    import server.memory.store as memory_repo

    late = memory_repo.late_rows(rows)
    if not late:
        return None
    return schedule(memory_repo.index_late_rows(late, ch=ch), name="loom-bm25-late-rows")


async def await_followups(followups: list[Awaitable[Any]]) -> list[Any]:
    """Run a committed row's awaited follow-ups together and return their results.

    The first failure is raised once all have ended, so one failed step does not abandon
    the others.
    """
    results = await asyncio.gather(*followups, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


def _forget_scope(task: asyncio.Task[Any]) -> None:
    _SCOPES.pop(task, None)


def _note_failure(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.warning("after-write task %s failed: %s", task.get_name(), task.exception())


def pending() -> int:
    return sum(1 for t in _TASKS if not t.done())


async def drain(timeout_s: float = 10.0) -> int:
    """Wait for the side effects still being written (at most `timeout_s`), then cancel
    those scheduled with `cancel_at_drain` that still run and give their cleanup
    `_CLEANUP_S`; returns how many were in flight. Shutdown calls it before the client
    disconnects, so a cancelled task can still write what it leaves to a worker (a
    memory.set step queues its row for the embedding worker); tests call it to observe the
    rows."""
    live = [t for t in _TASKS if not t.done()]
    if live:
        _, still_running = await asyncio.wait(live, timeout=timeout_s)
        late = [t for t in still_running if t in _CANCELLED_AT_DRAIN]
        for t in late:
            t.cancel()
        if late:
            await asyncio.wait(late, timeout=_CLEANUP_S)
    return len(live)


async def settle(org: str, namespace: str, *, timeout_s: float) -> int:
    """Wait (at most `timeout_s`) for this loop's live tasks scoped to
    (org, namespace); returns how many were in flight. Never raises: a task's
    own failure is its warning, and a timeout leaves the read to what landed."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return 0
    live = [
        t
        for t, sc in list(_SCOPES.items())
        if sc == (org, namespace) and not t.done() and t.get_loop() is loop
    ]
    if live and timeout_s > 0:
        await asyncio.wait(live, timeout=timeout_s)
    return len(live)


__all__ = [
    "await_followups",
    "drain",
    "index_late_rows",
    "pending",
    "schedule",
    "settle",
]
