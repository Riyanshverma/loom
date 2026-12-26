"""The fleet marks a decision writer reads (`server.memory.app.decision_gates`): the lineage
mark is the decision lineage migration, the people mark needs it and the person erasure's
decision migration, the revision mark is the revision migration, whose file the constant
names, and the maker backfill mark is the decision categories migration. Every other unit
test reads them unset (`conftest`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from server.core import instances
from server.core.paths import MIGRATIONS_DIR
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION
from server.memory.app import decision_gates
from server.memory.domain.decision_categories import DECISION_CATEGORIES_MIGRATION
from server.memory.domain.decision_schema import (
    DECISION_LINEAGE_MIGRATION,
    DECISION_REVISION_MIGRATION,
)

Gate = Callable[[], Awaitable[bool]]


@pytest.mark.parametrize(
    ("ran", "lineage", "people"),
    [
        (set(), False, False),
        ({DECISION_LINEAGE_MIGRATION}, True, False),
        ({PERSON_DECISION_MIGRATION}, False, False),
        ({DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION}, True, True),
    ],
    ids=["neither", "lineage", "person-erasure", "both"],
)
def test_each_mark_reads_its_migrations(
    _decision_marks_unset: tuple[Gate, ...],
    monkeypatch: pytest.MonkeyPatch,
    ran: set[int],
    lineage: bool,
    people: bool,
) -> None:
    """Fails when the lineage mark reads another migration than the lineage one, or the
    people mark holds without both: a decision write would then store a key an older
    build drops or leaves out of a person's erasure."""
    lineage_ready, people_ready, *_ = _decision_marks_unset
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration in ran

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "lineage_ready", lineage_ready)
    monkeypatch.setattr(decision_gates, "people_ready", people_ready)
    assert asyncio.run(decision_gates.lineage_ready()) is lineage
    assert asked == [DECISION_LINEAGE_MIGRATION]
    asked.clear()
    assert asyncio.run(decision_gates.people_ready()) is people
    read = [DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION]
    assert asked == (read if lineage else read[:1])


@pytest.mark.parametrize(
    "ran",
    [{DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION}, {DECISION_REVISION_MIGRATION}],
    ids=["lineage-and-person-erasure", "revision"],
)
def test_the_revision_mark_reads_its_own_migration(
    _decision_marks_unset: tuple[Gate, ...], monkeypatch: pytest.MonkeyPatch, ran: set[int]
) -> None:
    """Fails when the revision mark holds on a fleet that runs the lineage migration but
    not the revision one: a build there writes records that leave the key's revision
    where it was, so a stamp beside it repeats or skips a revision."""
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration in ran

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "revision_ready", _decision_marks_unset[2])
    ready = asyncio.run(decision_gates.revision_ready())
    assert (ready, asked) == (DECISION_REVISION_MIGRATION in ran, [DECISION_REVISION_MIGRATION])


def test_the_revision_mark_names_its_file() -> None:
    """Fails when the constant names another file than the revision gate's, so a renumber
    that misses it would open the gate on another build."""
    assert (MIGRATIONS_DIR / f"{DECISION_REVISION_MIGRATION}_decision_revision_gate.sql").is_file()


@pytest.mark.parametrize(
    "ran",
    [{DECISION_LINEAGE_MIGRATION, PERSON_DECISION_MIGRATION}, {DECISION_CATEGORIES_MIGRATION}],
    ids=["lineage-and-person-erasure", "categories"],
)
def test_the_maker_backfill_mark_reads_the_categories_migration(
    _decision_marks_unset: tuple[Gate, ...], monkeypatch: pytest.MonkeyPatch, ran: set[int]
) -> None:
    """Fails when the maker backfill mark holds on a fleet below the decision categories
    migration: a server there still stores the extractor as a mined decision's maker,
    behind the backfill's cursor."""
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration in ran

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(decision_gates, "maker_backfill_ready", _decision_marks_unset[3])
    ready = asyncio.run(decision_gates.maker_backfill_ready())
    assert (ready, asked) == (DECISION_CATEGORIES_MIGRATION in ran, [DECISION_CATEGORIES_MIGRATION])
