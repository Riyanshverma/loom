"""The content shards' schema: the numbered files of `schemas/content_migrations/`, applied
to each shard's database on its warehouse's inserting member, against that database's own
`_migrations` ledger (docs/architecture/content-directory.md).

The rules are the journal's (docs/development/migrations.md): additive only, and an applied
file never edited; a ledger row whose checksum no longer matches its file refuses.
"""

from __future__ import annotations

from pathlib import Path

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch, content_directory
from server.core.hashing import sha256_text
from server.core.paths import CONTENT_MIGRATIONS_DIR
from server.core.schema.journal import sorted_migrations, split_statements

_LEDGER = (
    "CREATE TABLE IF NOT EXISTS _migrations (filename String, checksum String, "
    "applied_at DateTime64(3) DEFAULT now64(3)) "
    "ENGINE = ReplacingMergeTree(applied_at) ORDER BY filename "
    "SETTINGS non_replicated_deduplication_window = 1000"
)


class ContentMigrationDrift(RuntimeError):
    """A content migration applied to a shard was edited since."""


def migration_files(mig_dir: Path = CONTENT_MIGRATIONS_DIR) -> list[Path]:
    return sorted_migrations(mig_dir.glob("*.sql"))


def plan(applied: dict[str, str], files: list[Path]) -> list[Path]:
    """The files still to apply; raises ContentMigrationDrift on an edited one."""
    for f in files:
        digest = applied.get(f.name)
        if digest is not None and digest != sha256_text(f.read_text()):
            raise ContentMigrationDrift(f"applied content migration {f.name} was edited")
    return [f for f in files if f.name not in applied]


async def apply(host: str, port: int, database: str, files: list[Path] | None = None) -> list[str]:
    """Create `database` on the member at `host:port` and apply the files it lacks. The
    names applied."""
    # The `default` database only for this statement: its client is closed after it.
    admin = ch.ContentShardClient(host, port, "default")
    await admin.connect_once()
    try:
        await admin.execute(f"CREATE DATABASE IF NOT EXISTS {quote_identifier(database)}")
    finally:
        await admin.disconnect()
    c = await ch.content_shard_client(host, port, database)
    await c.execute(_LEDGER)
    rows = await c.query_all(
        "SELECT filename, checksum FROM _migrations FINAL",
        settings=content_directory.statement_settings(),
    )
    todo = plan({str(r["filename"]): str(r["checksum"]) for r in rows}, files or migration_files())
    for f in todo:
        text = f.read_text()
        for statement in split_statements(text):
            await c.execute(statement)
        await c.insert("_migrations", [{"filename": f.name, "checksum": sha256_text(text)}])
    return [f.name for f in todo]


async def apply_shard(shard_id: int) -> list[str]:
    """Apply the content migrations to registered shard `shard_id`."""
    shard = await content_directory.get_shard(shard_id)
    warehouse = await content_directory.get_warehouse(shard.warehouse)
    return await apply(*content_directory.route(shard, warehouse))
