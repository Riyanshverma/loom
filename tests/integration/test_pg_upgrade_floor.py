"""The upgrade floor on a new deployment's Postgres ledger: a first run that stopped short of
its aim resumes on the next run, at the shipped floor and at this build's newest file, the
floor the next release sets; a store at its aim, or a ledger without the mark, below the
floor is refused (server/core/schema/pg_migrate.py, upgrade_floor.py)."""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.core.schema import pg_migrate, upgrade_floor
from server.core.schema.journal import migration_number
from server.settings import settings
from tests.integration._pg_database import create_database, drop_database

FILES = pg_migrate.migration_files()
NEWEST = migration_number(FILES[-1].name)


class _FailsAt:
    """The migration session, with the ledger row of `filename` failing as a statement
    would (a missing privilege, a typo)."""

    def __init__(self, conn: Any, filename: str) -> None:
        self._conn, self._filename = conn, filename

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def execute(self, sql: str, *args: Any) -> Any:
        if args and args[0] == self._filename:
            return await self._conn.execute("SELECT 1/0")
        return await self._conn.execute(sql, *args)


@contextlib.asynccontextmanager
async def _database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    name, target = await create_database(admin)
    monkeypatch.setattr(settings, "pg_dsn", target)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    try:
        yield target
    finally:
        await pg.close_pool()
        await drop_database(admin, name)


async def _ledger(target: str, sql: str) -> Any:
    import asyncpg

    conn = await asyncpg.connect(target)
    try:
        return await conn.fetchval(sql)
    finally:
        await conn.close()


async def test_a_first_file_that_fails_leaves_an_empty_ledger_without_the_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    @contextlib.asynccontextmanager
    async def failing_session() -> AsyncIterator[Any]:
        async with pg.migration_session() as conn:
            yield _FailsAt(conn, FILES[0].name)

    async with _database(monkeypatch) as target:
        with pytest.raises(asyncpg.DivisionByZeroError):
            await pg_migrate.migrate(connect=failing_session)
        assert await _ledger(target, "SELECT count(*) FROM loom.pg_migrations") == 0
        assert not await _ledger(
            target,
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'loom' "
            "AND table_name = 'pg_migrations' AND column_name = 'new_deployment_aim'",
        )
        # the ledger table is there and empty: the next run adds the column and migrates
        assert await pg_migrate.migrate() == [f.name for f in FILES]
        assert await pg_migrate.pending() == []


@pytest.mark.parametrize("floor", [upgrade_floor.POSTGRES, NEWEST], ids=["shipped", "newest"])
async def test_a_new_deployment_whose_first_run_stopped_short_resumes(
    monkeypatch: pytest.MonkeyPatch, floor: int
) -> None:
    import asyncpg

    monkeypatch.setattr(upgrade_floor, "POSTGRES", floor)
    failing = next(f.name for f in FILES if migration_number(f.name) == floor)

    @contextlib.asynccontextmanager
    async def failing_session() -> AsyncIterator[Any]:
        async with pg.migration_session() as conn:
            yield _FailsAt(conn, failing)

    async with _database(monkeypatch) as target:
        with pytest.raises(asyncpg.DivisionByZeroError):
            await pg_migrate.migrate(connect=failing_session)
        below = [f.name for f in FILES if (migration_number(f.name) or 0) < floor]
        assert await _ledger(target, "SELECT count(*) FROM loom.pg_migrations") == len(below)
        assert (
            await _ledger(
                target,
                "SELECT new_deployment_aim FROM loom.pg_migrations WHERE filename = "
                f"'{FILES[0].name}'",
            )
            == NEWEST
        )
        assert await pg_migrate.migrate() == [f.name for f in FILES if f.name not in below]
        assert await pg_migrate.pending() == []


async def test_a_store_at_its_aim_or_unmarked_below_the_floor_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database(monkeypatch) as target:
        await pg_migrate.migrate()
        # a release whose floor is past this build's newest file: the store reached its aim
        monkeypatch.setattr(upgrade_floor, "POSTGRES", NEWEST + 1)
        with pytest.raises(SystemExit, match="older than Loom"):
            await pg_migrate.migrate()
        # stopped short, as a build older than the mark leaves a ledger: no aim column
        monkeypatch.setattr(upgrade_floor, "POSTGRES", NEWEST)
        await _ledger(target, f"DELETE FROM loom.pg_migrations WHERE filename = '{FILES[-1].name}'")
        await _ledger(target, "ALTER TABLE loom.pg_migrations DROP COLUMN new_deployment_aim")
        with pytest.raises(SystemExit, match="older than Loom"):
            await pg_migrate.migrate()
