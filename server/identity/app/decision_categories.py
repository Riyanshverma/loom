"""A namespace's decision categories (docs/features/knowledge.md, Mining decisions): the
list `namespace.register` and `collection.settings_set` set in its registry row,
`namespace.get` and `collection.list` serve, and mining reads, the neutral defaults while
it stores none.

An older build's `namespace.register` builds the registry row field by field and writes
it without the column, which resets it, so a write that sets the list waits for every
live replica to run its migration (`admit`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel

from server.auth import machines
from server.identity.store import namespaces as namespaces_repo
from server.memory.domain.decision_categories import DECISION_CATEGORIES_MIGRATION, categories_of

FIELD: Final = "decision_categories"


def patch_of(request: BaseModel) -> dict[str, Any]:
    """The registry column `request` sets: its list, each category once with its runs of
    spaces collapsed, when sent; a list sent null keeps the stored one, so it is no
    change."""
    sent = getattr(request, FIELD, None)
    if sent is None:
        return {}
    return {FIELD: list(dict.fromkeys(" ".join(c.split()) for c in sent))}


async def admit(patch: Mapping[str, Any], ch: Any) -> None:
    """Refuse a write of the list with 503 `rollout_incomplete` until every live replica
    runs its migration (an unread fleet refuses); nothing is read for a write that sets
    none."""
    if FIELD in patch:
        await machines.require_fleet(ch, DECISION_CATEGORIES_MIGRATION)


def stored(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """A registry row's list as a write carries it forward."""
    return {FIELD: list((row or {}).get(FIELD) or [])}


async def of(org: str, namespace: str) -> tuple[str, ...]:
    """The categories decisions mined into `namespace` take: its stored list, else the
    defaults."""
    rows = await namespaces_repo.directory_columns(org, [namespace], ("namespace", FIELD))
    return categories_of(stored(rows.get(namespace))[FIELD])
