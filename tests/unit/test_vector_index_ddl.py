"""The vector index of loom.chunk_vectors is rendered for the width a deployment stores.

A defect these fail on: an index left at the migration's 3,072 on a deployment that
stores another width (ClickHouse then refuses every insert), a quantization that does
not follow the width, a runner that edits the migration file (its checksum is recorded),
or a flag sent with the statement that no supported ClickHouse needs. CH-free.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.core.schema import migrate
from server.core.schema import vector_index_ddl as vid
from server.core.schema.journal import split_statements
from server.core.schema.vector_codec_ddl import CODED_TABLES

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def _migration() -> Path:
    """The migration that creates `loom.chunk_vectors`: `NNN_chunk_vectors.sql`, not the
    memory chunk index's `NNN_memory_chunk_vectors.sql`."""
    (path,) = MIGRATIONS.glob("[0-9][0-9][0-9]_chunk_vectors.sql")
    return path


def _create() -> str:
    (stmt,) = split_statements(_migration().read_text())
    return stmt


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, int] | None]] = []

    def command(self, sql: str, settings: dict[str, int] | None = None) -> None:
        self.sent.append((sql, settings))


def _applied(**kw: Any) -> tuple[str, dict[str, int] | None]:
    ch = _Recorder()
    migrate._apply_file(ch, _migration(), dry=False, **kw)  # type: ignore[arg-type]
    ((sql, settings),) = ch.sent
    return sql, settings


def _declared(sql: str) -> str:
    (clause,) = re.findall(r"vector_similarity\([^)]*\)", sql)
    return clause


def test_the_migration_declares_the_index_the_module_renders() -> None:
    """The file is written for a 3,072-wide vector: the module renders the same text."""
    assert _declared(_create()) == vid.index_type(3072)
    assert vid.rewrite_statement(_create(), 3072) == _create()
    assert f"GRANULARITY {vid.GRANULARITY}" in _create()
    assert not set(vid.INDEX_TABLES) & set(CODED_TABLES)  # the codec rewrite leaves them alone


@pytest.mark.parametrize("width", [256, 1024, 1536, 3072, 4096])
def test_the_index_takes_the_stored_width(width: int) -> None:
    """A coded deployment's index takes the width of its codec."""
    sql, _ = _applied(coded=True, codec_dim=width)
    assert _declared(sql) == vid.index_type(width)
    assert f"'cosineDistance', {width}," in sql
    # nothing but the dimension and the quantization changed
    assert vid.rewrite_statement(sql, 3072) == _create()


def test_each_staging_table_takes_the_stored_width() -> None:
    """A build moves a staging partition into its index table with `REPLACE PARTITION`,
    which ClickHouse refuses unless both tables declare the same index: the runner
    renders each staging table's index at the deployment's width and its quantization,
    as it renders the index table's."""
    (path,) = MIGRATIONS.glob("*_vector_staging_tables.sql")
    creates = split_statements(path.read_text())
    assert len(creates) == 2 and all(vid.declares_index(stmt) for stmt in creates)
    for stmt in creates:
        assert _declared(vid.rewrite_statement(stmt, 1024)) == vid.index_type(1024)
    ch = _Recorder()
    migrate._apply_file(ch, path, dry=False, coded=True, codec_dim=1024)  # type: ignore[arg-type]
    sent = [sql for sql, _ in ch.sent]
    assert [_declared(sql) for sql in sent] == [vid.index_type(1024)] * 2
    assert all("'cosineDistance', 1024, 'i8'," in sql for sql in sent)


def test_a_plain_deployment_takes_the_configured_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """With plain vector tables the runner resolves no codec width: the index takes
    LOOM_EMBEDDING_DIM, the width such a deployment's vectors have."""
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_dim", 768)
    sql, _ = _applied()
    assert _declared(sql) == vid.index_type(768)


def test_the_quantization_follows_the_width_table() -> None:
    assert vid.QUANTIZATION_BY_WIDTH == ((3072, "b1"), (1, "i8"))
    assert [vid.quantization(w) for w in (1, 384, 1024, 3071)] == ["i8"] * 4
    assert [vid.quantization(w) for w in (3072, 4096, 65528)] == ["b1"] * 3
    # ClickHouse refuses `b1` over a width that is not a multiple of 8
    assert [vid.quantization(w) for w in (3073, 4100, 65535)] == ["i8"] * 3
    for bad in (0, -8, 65536, True, 3072.0, "3072"):
        with pytest.raises(ValueError, match="dimensions"):
            vid.quantization(bad)  # type: ignore[arg-type]


def test_a_named_quantization_replaces_the_widths_alone() -> None:
    """The loaded-bytes bench measures a width at another quantization than the one the
    width takes; the rest of the expression is the tables'."""
    assert vid.index_type(64, "b1") == vid.index_type(64).replace("'i8'", "'b1'")
    assert vid.index_type(3072, "") == vid.index_type(3072)


def test_the_migration_file_is_not_rewritten_on_disk() -> None:
    """The ledger records the file's checksum: rendering changes the statement sent,
    never the file."""
    before = sha256_text(_migration().read_text())
    sql, _ = _applied(coded=True, codec_dim=1024)
    assert sql != _create()
    assert sha256_text(_migration().read_text()) == before
    assert "3072, 'b1'" in _migration().read_text()


def test_the_statement_is_sent_with_no_setting() -> None:
    """ClickHouse 26.4 and later create the index with no flag, so none is sent: a
    server that holds a setting read-only refuses a statement that carries it."""
    _, settings = _applied(coded=True, codec_dim=3072)
    assert not settings


def test_only_the_index_tables_create_is_rewritten() -> None:
    other = _create().replace("loom.chunk_vectors", "loom.other_vectors")
    assert not vid.declares_index(other)
    assert vid.rewrite_statement(other, 8) == other
    alter = "ALTER TABLE loom.chunk_vectors ADD COLUMN IF NOT EXISTS x UInt8"
    assert vid.rewrite_statement(alter, 8) == alter


def test_the_index_is_declared_again_by_two_idempotent_statements() -> None:
    drop, add = vid.redeclare_statements("chunk_vectors", 1024)
    assert drop == "ALTER TABLE loom.chunk_vectors DROP INDEX IF EXISTS embedding_hnsw"
    assert add == (
        "ALTER TABLE loom.chunk_vectors ADD INDEX IF NOT EXISTS embedding_hnsw embedding "
        "TYPE vector_similarity('hnsw', 'cosineDistance', 1024, 'i8', 32, 128) "
        "GRANULARITY 100000000"
    )
    # the line ClickHouse prints for it is the one the dump keeps
    assert vid.is_declared_index("chunk_vectors", "    INDEX " + add.split(" EXISTS ", 1)[1])
    assert not vid.is_declared_index("chunks", "    INDEX " + add.split(" EXISTS ", 1)[1])
    with pytest.raises(ValueError):
        vid.redeclare_statements("chunks", 1024)  # a table that holds no index
