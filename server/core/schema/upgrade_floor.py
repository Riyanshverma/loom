"""The release this build upgrades from in place (docs/operations/upgrades.md): the one
before it. A store whose ledger stops short of that release's newest migration is older,
and `loom migrate` refuses it with the release to upgrade to first.

A new deployment is not an upgrade. The run that finds a ledger empty puts its aim, the
last migration it applies, on its first file's row: in ClickHouse's `applied_by`
(`new_deployment`), in the Postgres ledger's `new_deployment_aim`. A ledger below its aim
is that run stopped short (a failed file, a killed boot) and, unless an older image
finished it (docs/architecture/deployment-moves.md), nothing has served it, so the next
run resumes it whatever the floor (`stopped_short`). At its aim the store may serve, or a
restore may load a backup into it, so the floor judges it as any other ledger. Each release
sets these to the release it follows."""

from __future__ import annotations

import re
from collections.abc import Iterable

from server.core.schema.journal import migration_number

UPGRADES_FROM = "1.4"
# The newest migration of each store that release line shipped: every 1.4 build ends at
# ClickHouse migration 119 (docs/operations/upgrades.md, "The full stop from 1.4").
CLICKHOUSE = 119
POSTGRES = 14
# The ClickHouse mark: no 1.4 build or older writes it, and a host name holds no space. No
# 1.4 build or older has the Postgres column.
_NEW_DEPLOYMENT = re.compile(r" \(new deployment to (\d+)\)\Z")


def _head(applied: Iterable[str]) -> int | None:
    return max((n for n in map(migration_number, applied) if n is not None), default=None)


def refusal(store: str, applied: Iterable[str], floor: int) -> str | None:
    """Why a migration of `store` refuses the ledger `applied` (its file names), or None."""
    head = _head(applied)
    if head is None or head >= floor:
        return None
    return (
        f"this deployment is older than Loom {UPGRADES_FROM}, the release this version "
        f"upgrades from: its {store} ledger stops at migration {head}, before {floor}. "
        f"Upgrade it to {UPGRADES_FROM} first and let it migrate, then to this version "
        "(docs/operations/upgrades.md)"
    )


def new_deployment(aim: int) -> str:
    """The suffix of a ClickHouse `applied_by` naming a new deployment's aim."""
    return f" (new deployment to {aim})"


def marked_aim(applied_by: str | None) -> int | None:
    """The aim a ClickHouse ledger row's `applied_by` names (`new_deployment`), or None."""
    mark = _NEW_DEPLOYMENT.search(applied_by or "")
    return None if mark is None else int(mark.group(1))


def stopped_short(aim: int | None, applied: Iterable[str]) -> bool:
    """Whether the ledger `applied`, whose first row carries a new deployment's `aim`, stops
    short of it."""
    return aim is not None and (_head(applied) or 0) < aim
