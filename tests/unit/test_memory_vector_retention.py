"""The retention window of `loom.memory_embeddings` reaches its vector copies in
`loom.memory_vectors` and in the staging table a build moves them in from.

A defect these fail on: a search document that leaves at its window while its vector
copy stays in the index, a namespace override applied to one table and not the other,
an index graph moved to the warm volume, a TTL on the copy under the Postgres
authority (where the source table has none), a retention target on the source table
with no twin on the index or on its staging table, and a part the build moves in that
no TTL merge reads.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core.vectors.index import staging
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.storage import retention_overrides
from tests.unit.clickhouse_local import CLICKHOUSE, VECTOR, ddl, run

_STAGING = MEMORY_INDEX.staging_table


class _Settings:
    """Every retention and tiering setting 0 but those given."""

    def __init__(self, **values: Any) -> None:
        self.values = {"tiering_warm_volume_name": "warm", **values}

    def __getattr__(self, name: str) -> Any:
        return self.values.get(name, 0)


def _alters(settings_obj: Any, overrides: list[dict[str, Any]]) -> dict[str, str]:
    out = retention_overrides.compute_alters(settings_obj, namespace_overrides=overrides)
    return {target.table: sql for target, sql, _ in out}


def _clause(sql: str) -> str:
    return sql.split(" MODIFY TTL ", 1)[1]


@pytest.fixture(autouse=True)
def _clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)


def test_the_copies_take_the_documents_window_and_overrides() -> None:
    override = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}
    alters = _alters(_Settings(retention_memory_embeddings_days=30), [override])
    assert alters["loom.memory_vectors"] == (
        "ALTER TABLE loom.memory_vectors MODIFY TTL multiIf(org = 'o' AND namespace = 'n', "
        "created_at + INTERVAL 7 DAY, created_at + INTERVAL 30 DAY) DELETE"
    )
    # The same instants as the source rows.
    assert "created_at + INTERVAL 7 DAY" in _clause(alters["loom.memory_embeddings"])
    assert "created_at + INTERVAL 30 DAY" in _clause(alters["loom.memory_embeddings"])
    assert _alters(_Settings(), []).get("loom.memory_vectors") is None
    # The staging table takes the index table's clause.
    staged = alters[_STAGING].replace(_STAGING, "loom.memory_vectors")
    assert staged == alters["loom.memory_vectors"]


def test_the_copies_are_never_tiered() -> None:
    warm = {"org": "o", "namespace": "n", "retention_days": 14, "warm_days": 7}
    alters = _alters(_Settings(tiering_memory_embeddings_warm_days=30), [warm])
    assert "TO VOLUME" not in alters["loom.memory_vectors"]
    assert "TO VOLUME" not in alters[_STAGING]
    assert "TO VOLUME" in alters["loom.memory_embeddings"]


def test_the_copies_get_no_ttl_under_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    override = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}
    alters = _alters(_Settings(retention_memory_embeddings_days=30), [override])
    assert "loom.memory_vectors" not in alters and "loom.memory_embeddings" not in alters
    assert _STAGING not in alters


def test_every_search_document_target_has_its_index_twin() -> None:
    """The index copies `created_at` from its source row, so the two targets read the
    same column under the same setting."""
    by_table = {t.table: t for t in retention_overrides.TARGETS}
    source = by_table["loom.memory_embeddings"]
    settings_obj = _Settings(retention_memory_embeddings_days=11)
    for twin in (by_table["loom.memory_vectors"], by_table[_STAGING]):
        assert source.ttl_column_expr == twin.ttl_column_expr == "created_at"
        assert source.retention_days(settings_obj) == twin.retention_days(settings_obj) == 11
        assert twin.warm_days(_Settings(tiering_memory_embeddings_warm_days=5)) == 0


_ROW = (
    "INSERT INTO loom.memory_vectors_staging (org, namespace, agent, user_id, session_id, "
    "scope, embedding_model, memory_key, version, created_at, embedding) "
    f"SELECT 'o', 'n', 'a', '-', '-', 'private', 'm', toString(number), 1, "
    f"now() - INTERVAL (number * 60) DAY, {VECTOR} FROM numbers(2)"
)
# A TTL merge takes a part by the earliest expiry its TTL facts hold: none is never.
_MOVED = (
    "SELECT sum(rows) AS n, countIf(delete_ttl_info_min > 0 AND delete_ttl_info_min <= now()) "
    "AS due FROM system.parts WHERE database = 'loom' AND table = 'memory_vectors' AND active"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_part_the_build_moves_in_keeps_the_ttl_it_was_written_under() -> None:
    """A part keeps the TTL facts it was written with when `REPLACE PARTITION` moves it,
    and a TTL merge selects a part by them: one written into a staging table with no TTL
    would hold an expired row until some other merge. One row is 60 days old, past the
    30-day window, so the moved part is due."""
    alters = _alters(_Settings(retention_memory_embeddings_days=30), [])
    ttl = [alters["loom.memory_vectors"], alters[_STAGING]]
    tables = [ddl("memory_vectors"), ddl("memory_vectors_staging")]
    codec = "SET enable_quantized_codec = 1"
    scope = {"org": "o", "ns": "n", "model": "m"}
    # Resolve the partition ID in a scratch table. Keep the expiring rows and the
    # move in one session so no TTL merge can consume the evidence before the read.
    (pid,) = run([codec, tables[1], _ROW], repo.PARTITION_IDS_STAGING, scope)
    (moved,) = run(
        [
            codec,
            *tables,
            *ttl,
            "SYSTEM STOP TTL MERGES loom.memory_vectors_staging",
            "SYSTEM STOP TTL MERGES loom.memory_vectors",
            _ROW,
            staging.replace_sql(MEMORY_INDEX),
        ],
        _MOVED,
        {"pid": pid["partition_id"]},
    )
    assert (int(moved["n"]), int(moved["due"])) == (2, 1)
