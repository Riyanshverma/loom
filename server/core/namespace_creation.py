"""The seam a namespace's creation runs under the Postgres authority: hooks called in the
transaction that registers a namespace, a registry row (`pg_registry.put`, `autoregister`)
or a mirror row (`pg_knowledge_mirrors.write`), each of which may hand back a step to run
once that transaction commits.

The content directory's placement (`server.core.content_placement.place_on_creation`) is the
hook a deployment with content shards registers. With none registered the seam runs no
statement, so ClickHouse-only and a Postgres deployment without content shards send nothing
new here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

# A step to run after the commit.
After = Callable[[], Awaitable[None]]
# hook(conn, org, namespaces): the namespaces a write may have created, in its transaction.
Hook = Callable[[Any, str, Sequence[str]], Awaitable[After | None]]

_hooks: list[Hook] = []


def register(hook: Hook) -> None:
    _hooks.append(hook)


def clear() -> None:
    """Forget every hook (tests)."""
    _hooks.clear()


async def created(conn: Any, org: str, namespaces: Sequence[str]) -> list[After]:
    """Run every hook for `namespaces` of `org` in the transaction `conn`; the steps they
    hand back, for `committed` once it commits."""
    if not _hooks or not namespaces:
        return []
    after: list[After] = []
    for hook in _hooks:
        step = await hook(conn, org, namespaces)
        if step is not None:
            after.append(step)
    return after


async def committed(after: Sequence[After]) -> None:
    """Run the steps `created` handed back, once their transaction committed."""
    for step in after:
        await step()
