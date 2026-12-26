"""Under the Postgres authority the runner creates the memory tables and every
tenant-partitioned table but the index tables with no partition key; under the
ClickHouse authority it sends the files as written."""

from __future__ import annotations

from pathlib import Path
from typing import NoReturn

import pytest

from server.core.schema import migrate as mig
from server.core.schema import table_rebuild
from server.core.schema.journal import sorted_migrations, split_statements
from server.core.schema.partition_layout import (
    TENANT_PARTITIONED,
    UNPARTITIONED,
    drop_partition_key,
)
from server.core.schema.vector_index_ddl import INDEX_TABLES

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
STATEMENTS = [
    stmt
    for path in sorted_migrations(MIGRATIONS.glob("*.sql"))
    for stmt in split_statements(path.read_text())
]


def _creates(table: str) -> list[str]:
    return [stmt for stmt in STATEMENTS if table_rebuild.created_table(stmt) == table]


def _placed(table: str) -> bool:
    """Whether every migration that creates `table` declares a partition key, and the
    runner under the Postgres authority creates it with none and the same sort key."""
    creates = _creates(table)
    for stmt in creates:
        before, after = (
            table_rebuild.layout_of(stmt),
            table_rebuild.layout_of(drop_partition_key(stmt)),
        )
        if not before.partition_key or after.partition_key:
            return False
        if after.sorting_key != before.sorting_key:
            return False
    return bool(creates)


@pytest.mark.parametrize("table", sorted(UNPARTITIONED))
def test_each_memory_and_tenant_table_is_created_with_no_partition_key(table: str) -> None:
    assert _placed(table), f"loom.{table}: the Postgres-mode create keeps a partition key"


def test_a_partitioned_table_the_runner_does_not_place_fails_the_check() -> None:
    assert _creates("audit_log") and not _placed("audit_log")
    assert not _placed("no_such_table")


def test_the_index_tables_keep_their_partitions() -> None:
    for table in INDEX_TABLES:
        assert table in TENANT_PARTITIONED and table not in UNPARTITIONED
        for stmt in _creates(table):
            assert drop_partition_key(stmt) == stmt


def test_only_the_listed_creates_change() -> None:
    changed = [stmt for stmt in STATEMENTS if drop_partition_key(stmt) != stmt]
    assert {table_rebuild.created_table(stmt) for stmt in changed} == UNPARTITIONED
    for stmt in changed:
        dropped = [line for line in stmt.splitlines() if line.startswith("PARTITION BY ")]
        assert len(dropped) == 1
        assert drop_partition_key(stmt).splitlines() == [
            line for line in stmt.splitlines() if line not in dropped
        ]


@pytest.mark.parametrize(
    "stmt",
    [
        "ALTER TABLE loom.memory ADD COLUMN IF NOT EXISTS `x` UInt8 DEFAULT 0",
        "CREATE MATERIALIZED VIEW IF NOT EXISTS loom.memory_versions_mv TO "
        "loom.memory_versions AS SELECT * FROM loom.memory",
        "CREATE TABLE IF NOT EXISTS loom.memory_drops (a UInt8)\nENGINE = MergeTree\n"
        "PARTITION BY toYYYYMM(now())\nORDER BY a",
        "CREATE TABLE IF NOT EXISTS other.memory (a UInt8)\nENGINE = MergeTree\n"
        "PARTITION BY a\nORDER BY a",
    ],
)
def test_other_statements_are_untouched(stmt: str) -> None:
    assert drop_partition_key(stmt) == stmt


def test_no_migration_rebuilds_a_table_created_unpartitioned() -> None:
    """A rebuild's target states the files' partition key, and the runner sends it as
    written: on a Postgres-mode deployment it would bring the partitions back."""
    for path in sorted_migrations(MIGRATIONS.glob("*.sql")):
        declared = set(table_rebuild.declared_tables(path.read_text()))
        assert not declared & UNPARTITIONED, (path.name, sorted(declared & UNPARTITIONED))


_FILE = """CREATE TABLE IF NOT EXISTS loom.memory
(
    `org` LowCardinality(String),
    `created_at` DateTime64(3)
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(created_at)
ORDER BY org;

CREATE TABLE IF NOT EXISTS loom.audit_log
(
    `org` LowCardinality(String),
    `ts` DateTime64(3)
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY org;

ALTER TABLE loom.memory ADD COLUMN IF NOT EXISTS `extra` UInt8 DEFAULT 0;
"""


class _CH:
    """Records what the runner sends; any read fails the test."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def query(self, sql: str, **_: object) -> NoReturn:
        raise AssertionError(f"unexpected read: {sql}")

    def command(self, sql: str, settings: dict[str, int] | None = None) -> None:
        self.commands.append(sql)


@pytest.mark.parametrize("postgres", [False, True])
def test_the_runner_drops_the_key_only_under_postgres(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, postgres: bool
) -> None:
    from server.core import pg
    from server.core.schema.vector_codec_ddl import NO_CODEC

    (tmp_path / "1999_tables.sql").write_text(_FILE)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(mig, "_nlp_available", lambda ch: True)
    monkeypatch.setattr(mig, "_codec_settings", lambda ch: NO_CODEC)
    monkeypatch.setattr(mig, "_dimensions_setting_known", lambda ch: False)
    monkeypatch.setattr(mig, "_sync_settings_accepted", lambda ch: frozenset())
    monkeypatch.setattr(mig, "_record", lambda ch, name, cs, **_: None)
    ch = _CH()
    files = sorted_migrations(tmp_path.glob("*.sql"))
    assert mig._apply_pending(ch, files, dry=False, lease=None) == 0  # type: ignore[arg-type]

    sent = split_statements(_FILE)
    if postgres:
        sent[0] = sent[0].replace("PARTITION BY toYYYYMM(created_at)\n", "")
    assert ch.commands == sent
