"""The readers' erasure fences read the ledger of the mode: under the Postgres authority
`loom.erasure_ledger`, sending ClickHouse no statement, and under the ClickHouse
authority `loom.erasure_requests`, sending Postgres none; the recovery pass's copy into
Postgres's ledger reads ClickHouse with sequential consistency. The fences' predicates run
against a real Postgres in tests/integration/test_erasure_ledger_fences_pg.py."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.index import erasing
from server.core import pg
from server.core.ch import sequential_reads_active
from server.core.errors import ErasureRunningError
from server.erasure.api.erasure import _check_user_scope
from server.erasure.app import ledger_reads
from server.erasure.store import pg_ledger
from server.knowledge.app import sources
from tests.unit.ch_fake import RecordingCH

ORG, NS = "o", "team"
# The real check, which the unit conftest replaces for every test.
BEING_ERASED = erasing.being_erased


class _Postgres:
    """`pg.fetch` answering a read of `loom.erasure_ledger` with `rows`, each recorded."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.reads: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "FROM loom.erasure_ledger" in sql, sql
        self.reads.append((sql, args))
        return self.rows


def _postgres(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> _Postgres:
    store = _Postgres(rows)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", store.fetch)
    return store


def _no_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(sql: str, *args: Any) -> list[Any]:
        raise AssertionError(f"a ClickHouse-authority fence read Postgres: {sql}")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg, "fetch", fetch)


async def test_a_code_writer_skips_a_namespace_an_open_postgres_row_erases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _postgres(monkeypatch, [{"scope_type": "namespace", "scope_value": NS}])
    ch = RecordingCH().install(monkeypatch)
    assert await BEING_ERASED(ORG, NS)
    store.rows = []  # and with no open row, the read answered: not an unreadable ledger
    assert not await BEING_ERASED(ORG, NS)
    assert ch.calls == []
    sql, args = store.reads[0]
    assert "abandoned_at IS NOT NULL" in sql
    assert args[0] == ORG and args[2:] == (True, NS, "")


async def test_a_reaching_fence_reads_postgres_from_the_start_less_the_margin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"scope_type": "user_id", "scope_value": "u1"}
    store = _postgres(monkeypatch, [row])
    ch = RecordingCH().install(monkeypatch)
    rows = await ledger_reads.unfinished_reaching(ORG, NS, None, 1_000_000, 60)
    assert rows == [row]
    assert ch.calls == []
    ((_, args),) = store.reads
    assert args == (ORG, datetime.fromtimestamp(999_940, UTC), False, NS, None)


async def test_a_fence_that_counts_no_user_names_a_user_no_user_scope_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read with `users=False` still takes a user's scopes: it names a user an
    erasure request is refused for, so no user scope matches it, in either ledger."""
    store = _postgres(monkeypatch, [])
    assert await ledger_reads.unfinished_reaching(ORG, NS, "u1", 1_000_000, 60, users=False) == []
    ((_, args),) = store.reads
    with pytest.raises(ValueError, match="names no user"):
        _check_user_scope("user_id", args[-1])
    _no_postgres(monkeypatch)
    ch = RecordingCH().on("FROM loom.erasure_requests FINAL", []).install(monkeypatch)
    await ledger_reads.unfinished_reaching(ORG, NS, None, 1_000_000, 60, users=False)
    (read,) = ch.statements("FROM loom.erasure_requests FINAL")
    assert (read.params["any_user"], read.params["uid"]) == (False, args[-1])


async def test_an_org_fence_reads_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"erasure_id": "e", "scope_type": "namespace", "scope_value": NS, "state": "failed"}
    store = _postgres(monkeypatch, [row])
    ch = RecordingCH().install(monkeypatch)
    assert await ledger_reads.unfinished_since(ORG, 1_000_000, 60, limit=1) == [row]
    assert ch.calls == []
    ((_, args),) = store.reads
    assert args == (ORG, datetime.fromtimestamp(999_940, UTC), 1)


async def test_a_source_add_waits_for_an_open_postgres_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _postgres(
        monkeypatch, [{"scope_type": "namespace_list", "scope_value": '{"namespaces":["team"]}'}]
    )
    ch = RecordingCH().install(monkeypatch)
    with pytest.raises(ErasureRunningError):
        await sources._require_no_erasure(ORG, NS)
    assert ch.calls == []


async def test_under_clickhouse_the_fences_read_its_ledger_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_postgres(monkeypatch)
    ch = RecordingCH().on("FROM loom.erasure_requests FINAL", []).install(monkeypatch)
    assert not await BEING_ERASED(ORG, NS)
    assert await ledger_reads.unfinished_since(ORG, 1_000_000, 60) == []
    await sources._require_no_erasure(ORG, NS)
    assert len(ch.statements("FROM loom.erasure_requests FINAL")) == 3


async def test_the_recovery_pass_copies_from_clickhouse_with_sequential_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lagging replica's abandoned row, copied over a reopened one, would hide a running
    saga from the fences until its next checkpoint."""
    sequential: list[bool] = []

    class _ClickHouse:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sequential.append(sequential_reads_active())
            return []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return [{"id": uuid.uuid4()}]  # a row still open here, checked against ClickHouse

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_ledger, "_cursor", None)
    assert await pg_ledger.backfill(10, ch=_ClickHouse()) == 0  # type: ignore[arg-type]
    assert sequential == [True, True]
