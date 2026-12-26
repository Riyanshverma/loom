"""Content shards of a test's own: databases of the test ClickHouse (LOOM_CH_*) registered
as shards in the content directory, with the content migrations applied, then closed and
dropped afterwards. `shards` registers them in the Postgres the process is configured with;
`own_shards` first gives the test a Postgres database of its own (LOOM_PG_DSN) as the
cell's."""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import asyncpg
import pytest

from server.core import (
    ch,
    content_directory,
    grant_cache,
    namespace_creation,
    pg,
    pg_mirrors,
    pg_registry,
)
from server.core.schema import content_migrate
from server.settings import settings
from tests.integration._pg_database import own_database


@dataclass(frozen=True)
class Shards:
    """The cell's Postgres, two pooled shards (one warehouse) and a dedicated shard of
    `dedicated_org` (a warehouse of its own)."""

    dsn: str
    member: str
    pooled: tuple[int, int]
    dedicated: int
    dedicated_org: str
    databases: tuple[str, ...]

    async def fetch(self, sql: str, *args: object) -> list[asyncpg.Record]:
        conn = await asyncpg.connect(self.dsn)
        try:
            return list(await conn.fetch(sql, *args))
        finally:
            await conn.close()


@contextlib.asynccontextmanager
async def shards(dsn: str) -> AsyncIterator[Shards]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    content_directory.clear()
    member = f"{settings.ch_host}:{settings.ch_port}"
    prefix = f"cd_{uuid.uuid4().hex[:8]}"
    databases = (f"{prefix}_a", f"{prefix}_b", f"{prefix}_c")
    dedicated_org = f"it-cd-dedicated-{uuid.uuid4().hex[:8]}"
    registered: list[int] = []
    found = None
    try:
        async with content_directory.writing() as w:
            await content_directory.register_warehouse(w, f"{prefix}-pooled", member)
            await content_directory.register_warehouse(w, f"{prefix}-dedicated", member)
            for kind, org, warehouse, database in (
                ("pooled", "", "pooled", databases[0]),
                ("pooled", "", "pooled", databases[1]),
                ("dedicated", dedicated_org, "dedicated", databases[2]),
            ):
                registered.append(
                    await content_directory.register_shard(
                        w, kind, org, f"{prefix}-{warehouse}", database, 1 << 40
                    )
                )
        for shard in registered:
            await content_migrate.apply_shard(shard)
        a, b, c = registered
        found = Shards(dsn, member, (a, b), c, dedicated_org, databases)
        yield found
    finally:
        if found is not None:
            # A shared database keeps the rows: closed, no later placement picks them.
            await found.fetch(
                "UPDATE loom.content_shards SET state = 'closed' WHERE shard = ANY($1::bigint[])",
                registered,
            )
        host, _, port = member.rpartition(":")
        admin = ch.ContentShardClient(host, int(port), "default")
        await admin.connect_once()
        try:
            for database in databases:
                await admin.execute(f"DROP DATABASE IF EXISTS {database} SYNC")
        finally:
            await admin.disconnect()
        await ch.disconnect_content_shard_clients()
        content_directory.clear()


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


@contextlib.asynccontextmanager
async def own_shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    async with own_database() as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: a registry write owes its delivery, unsent.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        grant_cache.clear()
        namespace_creation.clear()
        try:
            async with shards(dsn) as found:
                yield found
        finally:
            namespace_creation.clear()
            grant_cache.clear()
            await pg.close_pool()
