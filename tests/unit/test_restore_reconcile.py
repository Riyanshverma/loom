"""`loom reconcile` after a restore: what runs again, in which order, and what refuses."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest

from server.cli import restore as cli_restore
from server.core import jobs, leases, pg
from server.core.principals import personal_name
from server.core.vectors.index import domain as vi
from server.core.vectors.index import pg_state
from server.core.vectors.index import state as index_state
from server.erasure.app import replay, speaker_saga
from server.erasure.app.saga_steps import (
    CH_AUTHORITY_STEPS,
    NAMESPACE_STEPS,
    PG_AUTHORITY_STEPS,
    PG_ONLY_STEPS,
    USER_STEPS,
)
from server.erasure.domain.held_scope import DocFilter, HeldScope
from server.erasure.domain.scopes import PERSON_COLUMNS
from server.erasure.store import org_deletions
from server.erasure.store.ledger import abandoned_since as _abandoned_since
from server.erasure.store.ledger import trusted_row as _trusted_row
from server.erasure.store.pg_ledger import past_recovery as _past_recovery
from server.knowledge.app import (
    latch_boot,
    legal_holds_boot,
    source_states_boot,
    sources_boot,
    state_restore,
    thread_rebuild,
)
from server.knowledge.app import restore_reconcile as knowledge_reconcile
from server.knowledge.domain.restore import RestoreRefused
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import pg_documents
from server.memory.app import code_link_cursors, offload_restore
from server.memory.app import restore_reconcile as memory_reconcile
from server.memory.store import restore_backlog
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit._document_people_conn import HEADS, OWED, DocumentPeopleConn
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.usefixtures("no_mirrors")

# Taken before `_restored_reads` stands in for them, for the cases that run them.
_LATER_WRITES = replay.later_writes
_RESTORE_RESET = index_state.request_restore_reset
_BUILD_STATES = index_state.build_states
_RECORD_CARRIED = memory_reconcile.record_carried_removals


def _names(steps: Any) -> set[str]:
    return {name for name, _ in steps}


# A user's access steps: each Postgres step, and the ClickHouse step it runs ahead of. The
# grants' step and the invitations' both run ahead of `grants.revoke`.
_ACCESS = {
    "pg_grants.revoke": "grants.revoke",
    "pg_invites.forget_maker": "grants.revoke",
    "pg_groups.remove_member": "groups.remove_member",
    "pg_personal.retire": "personal.retire",
    "pg_collections.forget_owner": "collections.forget_owner",
}
# A user's email aliases: the head's step, and the ClickHouse step after it, both finding the
# rows by the user's spellings.
_ALIASES = {"pg_person_aliases.delete": "person_aliases.delete"}
# The user as the principal of an act on a memory: the Postgres step, and the ClickHouse
# step after it, both finding the memories of any writer by the user's spellings.
_PRINCIPALS = {"pg_memory_principals.scrub": "memory_principals.scrub"}


async def _zero_knowledge(*a: Any, **k: Any) -> int:
    return 0


async def _no_purged_head(*a: Any, **k: Any) -> knowledge_reconcile.PurgedHeads:
    return knowledge_reconcile.PurgedHeads(0, (), 0)


@pytest.fixture(autouse=True)
def _restored_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """No knowledge source held or dataset lost, no restored ClickHouse row and no write
    Postgres holds after an erasure it lost, unless a case says so."""
    from server.erasure.store import ledger, pg_ledger

    async def none(*a: Any, **k: Any) -> Any:
        return None

    async def no_sources() -> list[Any]:
        return []

    async def no_lost(after: datetime) -> list[Any]:
        return []

    async def no_rows(*a: Any, **k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(replay, "later_writes", no_lost)
    monkeypatch.setattr(ledger, "trusted_row", none)
    monkeypatch.setattr(ledger, "mirror_mark", none)
    monkeypatch.setattr(ledger, "promote_mirror_mark", none)
    monkeypatch.setattr(ledger, "abandoned_since", no_rows)
    # No Postgres ledger row for a requeue to reopen, or for a reconcile to name.
    monkeypatch.setattr(pg_ledger, "reopen", none)
    monkeypatch.setattr(pg_ledger, "past_recovery", no_rows)
    monkeypatch.setattr(knowledge_reconcile, "held_sources", no_sources)
    monkeypatch.setattr(knowledge_reconcile, "dataset_sources_lost", no_lost)
    # No head past the restore horizon, behind ClickHouse, or behind a newer row.
    monkeypatch.setattr(pg_documents, "head_page", no_rows)
    monkeypatch.setattr(knowledge_reconcile, "past_horizon", no_rows)
    monkeypatch.setattr(knowledge_reconcile, "documents_ahead", _zero_knowledge)
    # No document index state to reset.
    monkeypatch.setattr(index_state, "request_restore_reset", none)
    monkeypatch.setattr(index_state, "build_states", no_rows)

    # These cases isolate memory and erasure replay participants; their restored
    # store contains no connected accounts or crawl sources, and Postgres holds no
    # worker row.
    from server.knowledge.app import connected_restore, crawl_restore, worker_restore
    from server.knowledge.store import pg_mcp_worker_enrollment as worker_accounts
    from server.knowledge.store import pg_sources

    async def no_private_sources(*a: Any, **k: Any) -> None:
        pass

    async def no_owners(**k: Any) -> list[tuple[str, str]]:
        return []

    monkeypatch.setattr(worker_restore, "restore_all", no_private_sources)
    monkeypatch.setattr(connected_restore, "restore_all", no_private_sources)
    monkeypatch.setattr(crawl_restore, "restore_all", no_private_sources)
    monkeypatch.setattr(worker_accounts, "owner_identities", no_owners)
    monkeypatch.setattr(pg_sources, "worker_restore_inventory", no_rows)
    # Nor any document source sync row or registry row to copy, or source changed past
    # the point.
    monkeypatch.setattr(source_states_boot, "copy_at_boot", _zero_knowledge)
    monkeypatch.setattr(sources_boot, "copy_after_restore", _zero_knowledge)
    monkeypatch.setattr(knowledge_reconcile, "request_full_listings", _zero_knowledge)
    # Nor the head of any purged document.
    monkeypatch.setattr(knowledge_reconcile, "delete_purged_heads", _no_purged_head)

    # Nor any legal hold the restored store is behind on.
    async def no_holds(*a: Any, **k: Any) -> legal_holds_boot.Brought:
        return legal_holds_boot.Brought(0, [])

    monkeypatch.setattr(legal_holds_boot, "write_back", no_holds)
    monkeypatch.setattr(legal_holds_boot, "record_behind", no_holds)

    # Nor any record head or projection record written past the point.
    from server.memory.app import records_boot

    async def no_records(*a: Any, **k: Any) -> tuple[int, int]:
        return 0, 0

    monkeypatch.setattr(records_boot, "reconcile_after_restore", no_records)


@pytest.fixture(autouse=True)
def _no_journal_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """No governance journal to verify before the steps, unless a case says so: a case
    that turns Postgres on would otherwise read a Postgres journal it has no server for.
    The verification's own cases are in test_governance_journal_verify.py."""
    from server.core import governance_journal_store

    monkeypatch.setattr(governance_journal_store, "open_store", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _republication(monkeypatch: pytest.MonkeyPatch) -> None:
    """The journal covers the window, and the bulk republication sends nothing, unless a
    case says so."""
    from server.memory.app import restore_reconcile

    async def covers(after: datetime) -> bool:
        return True

    async def republish(after: datetime, ch: Any) -> restore_backlog.Republished:
        return restore_backlog.Republished(0, 0)

    async def no_removals(*, actor: str) -> int:
        return 0

    monkeypatch.setattr(restore_reconcile, "covers", covers)
    monkeypatch.setattr(restore_reconcile, "republish", republish)
    monkeypatch.setattr(restore_reconcile, "record_carried_removals", no_removals)


@pytest.fixture(autouse=True)
def _namespaces_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    """`reconcile` copies the namespace and repository registries, the grants, the groups and
    the tree to their heads if it must and rebuilds the registries' mirrors; no Postgres or
    ClickHouse here, and the namespace registry's mirror is owed no delivery."""
    from server.core import mode_steps, pg_code_repos, pg_mirrors, pg_registry

    async def nothing(*args: Any) -> int:
        return 0

    async def passed(steps: list[str]) -> list[str]:
        return []

    async def none_owed(table: str) -> pg_mirrors.Backlog:
        return pg_mirrors.Backlog(0, 0, None)

    monkeypatch.setattr(mode_steps, "run_once", nothing)
    monkeypatch.setattr(mode_steps, "open_steps", passed)
    monkeypatch.setattr(pg_registry, "rebuild_mirror", nothing)
    monkeypatch.setattr(pg_code_repos, "rebuild_mirror", nothing)
    monkeypatch.setattr(pg_mirrors, "backlog", none_owed)


@pytest.fixture(autouse=True)
def _audit_key(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An audit key `ak-1` that signs the restore record's note by appending its key id,
    with no audit key table or journal to read. Returns the real `audit_signing.sign`."""
    from server.insights.app import audit_signing

    real = audit_signing.sign

    async def sign(text: str, *, kid: str | None = None) -> tuple[str, str]:
        return f"{text}\n- ak-1\n", "ak-1"

    monkeypatch.setattr(audit_signing, "sign", sign)
    return real


@pytest.fixture(autouse=True)
def _registry_read(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """`reconcile` reads the code registry first; these cases read it."""
    from server.code.app.index import repo_registry

    answer = [True]

    async def read(ch: Any = None) -> bool:
        return answer[0]

    monkeypatch.setattr(repo_registry, "read_registry", read)
    return answer


@pytest.mark.parametrize(
    "scope_type, steps", [("user_id", USER_STEPS), ("namespace", NAMESPACE_STEPS)]
)
def test_a_clickhouse_restore_runs_every_step_but_each_authoritys_own(
    scope_type: str, steps: Any
) -> None:
    ran = _names(replay._replayed(scope_type, "clickhouse"))
    # Reconcile runs only under Postgres, where no pre-copy exists to reach.
    assert ran == _names(steps) - PG_AUTHORITY_STEPS - CH_AUTHORITY_STEPS
    # No census: Postgres holds the user's later writes, which a census would count.
    assert "verify.residue" not in ran
    # A user saga's rewrite of the name on other writers' documents is among the steps a
    # replay may run, before the restored checkpoint is applied to them.
    assert ("document_people.scrub" in ran) == (scope_type == "user_id")


@pytest.mark.parametrize(
    "scope_type, steps", [("user_id", USER_STEPS), ("namespace", NAMESPACE_STEPS)]
)
def test_a_postgres_restore_runs_only_the_postgres_steps(scope_type: str, steps: Any) -> None:
    ran = _names(replay._replayed(scope_type, "postgres"))
    # The replay answers' cache has a Postgres copy the restore brought back.
    assert ran == _names(steps) & replay.PG_STEPS
    # Every Postgres-only step of the scope: the namespace's own have no user axis (the
    # suites', the vector index state's, the unsent task events' and the allowlist's, each
    # of which names user '-': `steps_pg.PG_NAMESPACE_ONLY`, and the source registry's), and
    # a user's access heads, aliases and attestations no namespace axis.
    namespace_only = {
        "pg_suites.delete",
        "pg_vector_state.delete",
        "pg_task_outbox.delete",
        "pg_curation.delete",
        "pg_knowledge_sources.retire",
        "pg_source_push.delete",
        "pg_knowledge_mirrors.forget",
    }
    other = namespace_only if scope_type == "user_id" else {*_ACCESS, *_ALIASES, *_PRINCIPALS}
    assert PG_ONLY_STEPS - other <= ran and "idempotency.delete" in ran
    assert ("pg_vector_state.delete" in ran) == (scope_type == "namespace")
    # Not the capture of what the removed deliveries landed: ClickHouse holds what the
    # user wrote after the erasure, which would be refused.
    assert "memory.refusals.delivered" not in ran
    # The list holds the steps run whole. The rewrite of a user's name on other writers'
    # documents is not one of the Postgres authority's own steps: `replay.replay` adds
    # its Postgres side alone for a user erasure.
    assert "document_people.scrub" not in ran


@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_a_replay_never_asks_a_worker(restored: Any) -> None:
    # A worker's secret mount is not a restored store, and the account rows Postgres
    # holds now may name tokens stored after the erasure.
    assert "worker_credentials.revoke" in _names(NAMESPACE_STEPS)
    assert "worker_credentials.revoke" not in _names(replay._replayed("namespace", restored))
    assert "worker_credentials.revoke" not in PG_ONLY_STEPS


def test_each_restore_replays_its_own_half_of_the_suites_erasure() -> None:
    """The suites' ClickHouse rows and Postgres rows are two steps: a Postgres restore
    undoes only the Postgres deletes, and a ClickHouse restore's replay run over Postgres
    would delete suites written after the erasure."""
    from server.erasure.store import steps_pg

    names = [n for n, _ in NAMESPACE_STEPS]
    assert names.index("knowledge_suites.delete") < names.index("pg_suites.delete")
    assert "pg_suites.delete" in PG_ONLY_STEPS
    pg_tables = ("pg:loom.suite_revisions", "pg:loom.suite_result_sets", "pg:loom.suite_drafts")
    assert {steps_pg.PG_CENSUS[t] for t in pg_tables} == {"pg_suites.delete"}
    on_postgres = _names(replay._replayed("namespace", "postgres"))
    on_clickhouse = _names(replay._replayed("namespace", "clickhouse"))
    assert "pg_suites.delete" in on_postgres and "knowledge_suites.delete" not in on_postgres
    assert "knowledge_suites.delete" in on_clickhouse and "pg_suites.delete" not in on_clickhouse


@pytest.mark.parametrize(
    "scope_type, steps", [("user_id", USER_STEPS), ("namespace", NAMESPACE_STEPS)]
)
def test_each_restore_replays_its_own_half_of_the_working_memory_erasure(
    scope_type: str, steps: Any
) -> None:
    """The blocks' Postgres rows go by a Postgres step before the ClickHouse working-memory
    step: a Postgres restore runs it alone, and a ClickHouse restore runs the ClickHouse
    step alone, never deleting a block written after the erasure."""
    from server.erasure.store import steps_pg

    names = [n for n, _ in steps]
    at = names.index("pg_working_memory.delete")
    assert "pg_working_memory.delete" in PG_ONLY_STEPS
    assert names.index("working_memory.tombstone") > at
    assert steps_pg.PG_CENSUS["pg:loom.working_memory"] == "pg_working_memory.delete"
    assert "pg:loom.working_memory" in steps_pg.pg_census(scope_type)
    on_postgres = _names(replay._replayed(scope_type, "postgres"))
    on_clickhouse = _names(replay._replayed(scope_type, "clickhouse"))
    assert "pg_working_memory.delete" in on_postgres
    assert "working_memory.tombstone" not in on_postgres
    assert "working_memory.tombstone" in on_clickhouse
    assert "pg_working_memory.delete" not in on_clickhouse


def test_the_working_memory_step_deletes_in_pages_and_marks_its_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each page is its own transaction under the erasure's refusal locks, and only the
    page that found the scope's last blocks marks the step; a user's page holds the user's
    locks, a namespace's page each namespace's own."""
    from server.core import pg
    from server.erasure.store import consent, steps_pg

    events: list[tuple[Any, ...]] = []
    left = {"ns-a": 3, "ns-b": 1, "u1": 3}

    class _Conn:
        @contextlib.asynccontextmanager
        async def transaction(self) -> Any:
            events.append(("begin",))
            yield
            events.append(("commit",))

        async def fetchval(self, sql: str, org: str, arg: str, limit: int) -> int:
            assert "DELETE FROM loom.working_memory" in sql and org == "o"
            deleted = min(left[arg], limit)
            left[arg] -= deleted
            events.append(("delete", arg, deleted))
            return deleted

    @contextlib.asynccontextmanager
    async def dedicated(**k: Any) -> Any:
        assert k == {"session_class": "long"}
        yield _Conn()

    async def lock_erasure(conn: Any, org: str, user_id: str | None = None) -> None:
        events.append(("lock_erasure", user_id))

    async def lock_namespaces(conn: Any, org: str, names: Any) -> None:
        events.append(("lock_namespaces", list(names)))

    async def mark(conn: Any, org: str) -> None:
        events.append(("mark",))

    policy = type("Policy", (), {"lock_erasure": lock_erasure, "lock_namespaces": lock_namespaces})
    monkeypatch.setattr(consent, "current_policy", lambda: policy)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    monkeypatch.setattr(steps_pg.settings, "pg_erasure_page_rows", 2)

    removed = asyncio.run(steps_pg.delete_pg_working_memory_by_namespace("o", ["ns-b", "ns-a"]))
    assert removed == 4
    page_a = [("lock_erasure", None), ("lock_namespaces", ["ns-a"])]
    assert events == [
        ("begin",), *page_a, ("delete", "ns-a", 2), ("commit",),
        ("begin",), *page_a, ("delete", "ns-a", 1), ("commit",),
        ("begin",), ("lock_erasure", None), ("lock_namespaces", ["ns-b"]),
        ("delete", "ns-b", 1), ("mark",), ("commit",),
    ]  # fmt: skip
    events.clear()
    assert asyncio.run(steps_pg.delete_pg_working_memory_by_user("o", "u1")) == 3
    assert events == [
        ("begin",), ("lock_erasure", "u1"), ("delete", "u1", 2), ("commit",),
        ("begin",), ("lock_erasure", "u1"), ("delete", "u1", 1), ("mark",), ("commit",),
    ]  # fmt: skip
    events.clear()
    assert asyncio.run(steps_pg.delete_pg_working_memory_by_user("o", "u\x00")) == 0
    assert events == []


def test_the_label_state_step_marks_once_its_label_sets_are_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The removal entries and the label sets go first and mark nothing, the mirrors' item
    sets last: a copy restored between the tables holds no mark, so its replay deletes the
    rest too."""
    from server.core import pg
    from server.erasure.store import consent, steps_pg

    events: list[tuple[Any, ...]] = []

    class _Conn:
        @contextlib.asynccontextmanager
        async def transaction(self) -> Any:
            yield
            events.append(("commit",))

        async def fetchval(self, sql: str, org: str, namespace: str, limit: int) -> int:
            tables = {"label_removals": "removals", "label_item_sets": "items"}
            table = next((t for name, t in tables.items() if f"FROM loom.{name}" in sql), "sets")
            events.append(("delete", table, namespace))
            return 1

    @contextlib.asynccontextmanager
    async def dedicated(**k: Any) -> Any:
        yield _Conn()

    async def lock(*args: Any) -> None:
        return None

    async def mark(conn: Any, org: str) -> None:
        events.append(("mark",))

    policy = type("Policy", (), {"lock_erasure": lock, "lock_namespaces": lock})
    monkeypatch.setattr(consent, "current_policy", lambda: policy)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    monkeypatch.setattr(steps_pg.settings, "pg_erasure_page_rows", 2)

    assert asyncio.run(steps_pg.delete_pg_label_state_by_namespace("o", ["n~derived", "n"])) == 6
    assert events == [
        ("delete", "removals", "n"), ("commit",),
        ("delete", "removals", "n~derived"), ("commit",),
        ("delete", "sets", "n"), ("commit",),
        ("delete", "sets", "n~derived"), ("commit",),
        ("delete", "items", "n"), ("commit",),
        ("delete", "items", "n~derived"), ("mark",), ("commit",),
    ]  # fmt: skip


def test_each_restore_replays_its_own_half_of_the_allowlist_erasure() -> None:
    """The allowlist's Postgres rows go by a Postgres step of the namespace scope before
    every ClickHouse step: a Postgres restore runs it alone, and a ClickHouse restore runs
    `curation.tombstone` alone, never deleting a pair allowed after the erasure. A user
    scope has neither: the pairs have no user."""
    from server.erasure.store import steps_pg

    names = [n for n, _ in NAMESPACE_STEPS]
    at = names.index("pg_curation.delete")
    assert "pg_curation.delete" in PG_ONLY_STEPS
    assert at == names.index("pg_working_memory.delete") + 1
    assert names.index("curation.tombstone") > at
    assert "pg_curation.delete" not in _names(USER_STEPS)
    assert steps_pg.PG_CENSUS["pg:loom.conflict_allowlist"] == "pg_curation.delete"
    assert "pg:loom.conflict_allowlist" in steps_pg.pg_census("namespace")
    assert "pg:loom.conflict_allowlist" not in steps_pg.pg_census("user_id")
    on_postgres = _names(replay._replayed("namespace", "postgres"))
    on_clickhouse = _names(replay._replayed("namespace", "clickhouse"))
    assert "pg_curation.delete" in on_postgres and "curation.tombstone" not in on_postgres
    assert "curation.tombstone" in on_clickhouse and "pg_curation.delete" not in on_clickhouse


def test_the_allowlist_step_deletes_in_pages_and_marks_its_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each page is its own transaction under the erasure's locks and the namespace's own,
    and only the page that found the last pairs marks the step."""
    from server.core import pg
    from server.erasure.store import consent, steps_pg

    events: list[tuple[Any, ...]] = []
    left = {"ns-a": 3, "ns-b": 1}

    class _Conn:
        @contextlib.asynccontextmanager
        async def transaction(self) -> Any:
            events.append(("begin",))
            yield
            events.append(("commit",))

        async def fetchval(self, sql: str, org: str, arg: str, limit: int) -> int:
            assert "DELETE FROM loom.conflict_allowlist" in sql and org == "o"
            assert "namespace = $2" in sql
            deleted = min(left[arg], limit)
            left[arg] -= deleted
            events.append(("delete", arg, deleted))
            return deleted

    @contextlib.asynccontextmanager
    async def dedicated(**k: Any) -> Any:
        assert k == {"session_class": "long"}
        yield _Conn()

    async def lock_erasure(conn: Any, org: str, user_id: str | None = None) -> None:
        events.append(("lock_erasure", user_id))

    async def lock_namespaces(conn: Any, org: str, names: Any) -> None:
        events.append(("lock_namespaces", list(names)))

    async def mark(conn: Any, org: str) -> None:
        events.append(("mark",))

    policy = type("Policy", (), {"lock_erasure": lock_erasure, "lock_namespaces": lock_namespaces})
    monkeypatch.setattr(consent, "current_policy", lambda: policy)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    monkeypatch.setattr(steps_pg.settings, "pg_erasure_page_rows", 2)

    removed = asyncio.run(steps_pg.delete_pg_curation_by_namespace("o", ["ns-b", "ns-a", "x\x00"]))
    assert removed == 4
    page_a = [("lock_erasure", None), ("lock_namespaces", ["ns-a"])]
    assert events == [
        ("begin",), *page_a, ("delete", "ns-a", 2), ("commit",),
        ("begin",), *page_a, ("delete", "ns-a", 1), ("commit",),
        ("begin",), ("lock_erasure", None), ("lock_namespaces", ["ns-b"]),
        ("delete", "ns-b", 1), ("mark",), ("commit",),
    ]  # fmt: skip
    events.clear()
    assert asyncio.run(steps_pg.delete_pg_curation_by_namespace("o\x00", "ns-a")) == 0
    assert events == []


class _CH:
    def __init__(self, live: int = 0, worker_rows: list[dict[str, Any]] | None = None) -> None:
        # worker_rows: what the worker inventory answers, which leaves assignments out.
        self.live, self.worker_rows = live, worker_rows or []
        self.unread = False  # the inventory read fails
        self.params: Any = None

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        assert "FROM loom.knowledge_sources" in sql and "GROUP BY org, connection_id" in sql
        if self.unread:
            raise ConnectionError("clickhouse unreachable: secret-marker")
        return self.worker_rows

    async def query_one(self, sql: str, params: Any = None) -> dict[str, int] | None:
        assert "worker_status" in sql
        self.params = params
        return {"n": self.live}


def _now() -> datetime:
    return datetime.now(UTC)


def test_a_point_in_the_future_refuses() -> None:
    later = _now() + timedelta(hours=1)
    assert "later than now" in asyncio.run(
        cli_restore._refusal("clickhouse", later, live=True, ch=_CH())
    )


def test_both_stores_restored_refuses() -> None:
    why = asyncio.run(cli_restore._refusal("both", _now(), live=False, ch=_CH()))
    assert "audit export" in why


def test_a_journal_store_bounds_the_point_and_refuses_a_live_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Later changes are in the journal, outside either backup: when the run replays the
    journal, its own coverage bounds the point, not the ledger's age. Both stores restored
    are reconciled in turn, each run replaying the journal into its store. A worker that
    runs appends while the replay reads, so a live run is refused. A restore of the
    Postgres that holds the journal takes the journal back too: that run replays none, so
    the ledger's age bounds its point and a live run is as allowed as without a store."""
    monkeypatch.setattr(settings, "erasure_ledger_days", 7)
    old = _now() - timedelta(days=8)
    assert "audit export" in asyncio.run(
        cli_restore._refusal("both", _now(), live=False, ch=_CH(), store="postgres")
    )
    why = asyncio.run(cli_restore._refusal("both", old, live=False, ch=_CH(), store="bucket"))
    assert "reconcile each store in turn" in why and "audit export" not in why
    assert not asyncio.run(
        cli_restore._refusal("clickhouse", old, live=False, ch=_CH(), store="bucket")
    )
    assert not asyncio.run(
        cli_restore._refusal("clickhouse", old, live=False, ch=_CH(), store="postgres")
    )
    assert "a live drainer appends" in asyncio.run(
        cli_restore._refusal("postgres", _now(), live=True, ch=_CH(), store="bucket")
    )
    assert "a live drainer appends" in asyncio.run(
        cli_restore._refusal("clickhouse", _now(), live=True, ch=_CH(), store="postgres")
    )
    assert "older than the erasure ledger keeps" in asyncio.run(
        cli_restore._refusal("postgres", old, live=False, ch=_CH(), store="postgres")
    )
    assert (
        asyncio.run(
            cli_restore._refusal("postgres", _now(), live=True, ch=_CH(live=1), store="postgres")
        )
        == ""
    )
    later = _now() + timedelta(hours=1)
    assert "later than now" in asyncio.run(
        cli_restore._refusal("clickhouse", _now(), live=False, ch=_CH(), latest=later)
    )


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"point": ["memory=2026-03-01T10:00:00", "memory=2026-03-02T10:00:00"]}, "given twice"),
        ({"journal_read_only": True}, "no governance journal store is configured"),
        ({"report": "taken"}, "exists"),
        ({"report": "missing/report.json"}, "missing is not a writable directory"),
    ],
)
def test_reconcile_arguments_that_cannot_run_are_refused_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
    over: dict[str, Any],
    message: str,
) -> None:
    def never(*a: Any, **k: Any) -> int:
        raise AssertionError("connected")

    monkeypatch.setattr(cli_restore, "run_connected", never)
    (tmp_path / "taken").write_text("")
    if "report" in over:
        over = {**over, "report": str(tmp_path / over["report"])}
    args = argparse.Namespace(
        **{
            "restored": "clickhouse",
            "point": [_now().isoformat()],
            "dry_run": True,
            "allow_live": False,
            "json": False,
            "report": None,
            "journal_read_only": False,
            **over,
        }
    )
    assert cli_restore._cmd_reconcile(args) == 2
    assert message in capsys.readouterr().err


def _reconcile_args(report: Any, **over: Any) -> argparse.Namespace:
    return argparse.Namespace(
        **{
            "restored": "clickhouse",
            "point": [_now().isoformat()],
            "dry_run": True,
            "allow_live": False,
            "json": False,
            "report": str(report),
            "journal_read_only": False,
            **over,
        }
    )


def test_a_run_refused_or_cut_off_before_its_steps_writes_its_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    """A deployment that keeps nothing in Postgres refuses `--restored postgres` as such,
    store or none, `--journal-read-only` with no store is refused, and a ClickHouse that
    cannot be reached ends the run: each way the report says the recovery target is not
    met."""
    from server.core import governance_journal_store, pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(governance_journal_store, "configured", lambda: "")
    refused = tmp_path / "refused.json"
    assert cli_restore._cmd_reconcile(_reconcile_args(refused, restored="postgres")) == 2
    assert "this deployment keeps nothing in Postgres" in capsys.readouterr().err
    assert json.loads(refused.read_text())["recovery_target_met"] is False
    drill = tmp_path / "drill.json"
    assert cli_restore._cmd_reconcile(_reconcile_args(drill, journal_read_only=True)) == 2
    assert "no governance journal store is configured" in capsys.readouterr().err
    assert json.loads(drill.read_text())["recovery_target_met"] is False

    def unreachable(*a: Any, **k: Any) -> int:
        raise cli_restore.ClickHouseUnreachable("no ClickHouse at the configured address")

    monkeypatch.setattr(governance_journal_store, "configured", lambda: "bucket")
    monkeypatch.setattr(governance_journal_store, "open_store", lambda **_: None)
    monkeypatch.setattr(cli_restore, "run_connected", unreachable)
    cut = tmp_path / "cut.json"
    with pytest.raises(cli_restore.ClickHouseUnreachable):
        cli_restore._cmd_reconcile(_reconcile_args(cut))
    doc = json.loads(cut.read_text())
    assert doc["recovery_target_met"] is False
    assert doc["recovery_target_reasons"] == [cli_restore._UNMET[2]]


@pytest.mark.parametrize(
    ("apply", "fails", "ran", "code"),
    [
        (True, False, ["cleanup", "replay"], 0),
        (True, True, ["cleanup"], 1),
        (False, True, ["cleanup", "replay"], 1),
    ],
)
def test_a_clickhouse_only_reconcile_ends_the_restored_connection_authority_first(
    monkeypatch: pytest.MonkeyPatch, apply: bool, fails: bool, ran: list[str], code: int
) -> None:
    """With a journal store and no Postgres authority the reconcile is the whole run: it
    runs `loom restore-cleanup`'s cleanup, with no second store, before the journal's
    changes are made again, and a cleanup that fails stops an apply there."""
    from server.cli import journal_replay
    from server.core import pg
    from tests.fixtures.governance import MemoryJournalStore

    monkeypatch.setattr(pg, "enabled", lambda: False)
    order: list[str] = []

    async def cleanup(ch: Any, *, apply: bool, restored: Any, revoke: bool) -> None:
        assert restored is None and revoke
        order.append("cleanup")
        if fails:
            raise RuntimeError("provider unreachable")

    async def replayed(*a: Any, **k: Any) -> int:
        order.append("replay")
        return 0

    async def nothing(*a: Any, **k: Any) -> Any:
        return ""

    monkeypatch.setattr(cli_restore, "_restore_private_sources", cleanup)
    monkeypatch.setattr(cli_restore, "_journal_replay", replayed)
    monkeypatch.setattr(cli_restore, "_refusal", nothing)
    monkeypatch.setattr(cli_restore, "_journal_ready", AsyncMock(return_value=0))
    points = journal_replay.parse_points([_now().isoformat()])
    report = journal_replay.new_report("clickhouse", points, apply=apply, store="bucket")
    journal = journal_replay.JournalRun(points, report, MemoryJournalStore())
    run = cli_restore.reconcile(
        "clickhouse", _now(), apply=apply, ch=_CH(), steps=[], journal=journal
    )
    assert asyncio.run(run) == code
    assert order == ran


def test_an_applied_clickhouse_only_reconcile_leaves_its_restore_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no other store to list from, the record lists the journal's erasures and
    redactions, and counts the journal's records that did not complete."""
    from server.cli import journal_replay
    from server.core import pg
    from tests.fixtures.governance import MemoryJournalStore

    monkeypatch.setattr(pg, "enabled", lambda: False)
    rows = _outbox(monkeypatch)
    monkeypatch.setattr(cli_restore, "_restore_private_sources", AsyncMock(return_value=None))
    monkeypatch.setattr(cli_restore, "_journal_replay", AsyncMock(return_value=2))
    monkeypatch.setattr(cli_restore, "_refusal", AsyncMock(return_value=""))
    monkeypatch.setattr(cli_restore, "_journal_ready", AsyncMock(return_value=0))
    points = journal_replay.parse_points([_now().isoformat()])
    report = journal_replay.new_report("clickhouse", points, apply=True, store="bucket")
    journal = journal_replay.JournalRun(points, report, MemoryJournalStore())
    run = cli_restore.reconcile(
        "clickhouse", _now(), apply=True, ch=_CH(), steps=[], journal=journal
    )
    assert asyncio.run(run) == 1
    (body,) = _marks(rows)
    listed = {"erasures": 0, "open_erasures": 0, "redactions": 0}
    assert (body["listed"], body["failed"], body["completed"]) == (listed, 2, False)


@pytest.mark.parametrize(
    ("postgres", "timed"),
    [
        (False, ["journal_replay", "journal_census"]),
        # One store was restored: no census runs, and none is timed.
        (True, ["journal_replay"]),
    ],
)
def test_the_journal_census_is_timed_only_when_it_runs(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, timed: list[str]
) -> None:
    from server.cli import journal_replay
    from tests.fixtures.governance import MemoryJournalStore

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    points = journal_replay.parse_points([_now().isoformat()])
    report = journal_replay.new_report("clickhouse", points, apply=True, store="bucket")
    journal = journal_replay.JournalRun(points, report, MemoryJournalStore(), replays=True)

    async def replay(*a: Any, **k: Any) -> int:
        journal.erased.append({"id": "e-1"})
        return 0

    census = AsyncMock(return_value=0)
    monkeypatch.setattr(journal, "replay", replay)
    monkeypatch.setattr(journal, "census", census)
    steps: list[cli_restore.StepTime] = []
    run = cli_restore._journal_replay(journal, "clickhouse", apply=True, ch=None, steps=steps)
    assert asyncio.run(run) == 0
    assert [s.step for s in steps] == timed
    assert census.await_count == (not postgres)


@pytest.mark.parametrize("postgres", [False, True])
def test_a_journal_read_only_reconcile_leaves_no_outbox_row(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A drill appends nothing to the journal it reads, and its outbox, which a drainer of
    that journal would append, takes no row: not its restore record, nor under the
    Postgres authority the record of a redaction it runs again from the other store. The
    same run that is no drill leaves both."""
    from server.cli import journal_replay
    from server.core import governance_journal
    from server.memory.app import restore_reconcile
    from tests.fixtures.governance import MemoryJournalStore

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    rows = _outbox(monkeypatch, into="insert_pg" if postgres else "insert_ch")

    async def redacted(entry: dict[str, Any], store: str) -> str:
        body = {"ids": [entry["memory_id"]], "version": entry["version"]}
        async with governance_journal.removal("memory.redact", org="o", namespace="n", body=body):
            return "redacted"

    monkeypatch.setattr(restore_reconcile, "replay_redaction", redacted)
    monkeypatch.setattr(cli_restore, "_journal_replay", AsyncMock(return_value=0))
    monkeypatch.setattr(cli_restore, "_refusal", AsyncMock(return_value=""))
    monkeypatch.setattr(cli_restore, "_journal_ready", AsyncMock(return_value=0))
    points = journal_replay.parse_points([_now().isoformat()])
    left = ["memory.redact", "restore.reconciled"] if postgres else ["restore.reconciled"]
    for drill, kinds in ((False, left), (True, [])):
        rows.clear()
        report = journal_replay.new_report("clickhouse", points, apply=True, store="bucket")
        store = MemoryJournalStore(read_only=drill)
        journal = journal_replay.JournalRun(points, report, store, read_only=drill)
        run = cli_restore.reconcile(
            "clickhouse", _now(), apply=True, ch=_CH(), steps=[], journal=journal
        )
        assert asyncio.run(run) == 0
        assert [r["kind"] for r in rows] == kinds


def test_a_dry_run_lists_what_the_apply_does_over_a_hold_it_writes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority after a ClickHouse restore, the apply writes back the
    legal hold Postgres records before its journal replay, which then finds the hold
    placed after the point present: the erasure of its org after it runs. The dry run
    writes nothing back and reads the same hold as restored, so its list is the apply's,
    `would apply` for `applied`."""
    from server.cli import journal_replay
    from server.core import governance_journal, governance_replay
    from server.core import governance_journal_store as journal_store
    from tests.fixtures.governance import (
        MemoryJournalStore,
        genesis_pending,
        journal_env,
        outbox_row,
    )

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(journal_replay, "_missing_rows", AsyncMock(return_value=[]))
    point = _now() - timedelta(hours=1)
    placed = point + timedelta(minutes=30)
    key = {"org": "acme", "namespace": "team", "hold_no": 1}
    hold = outbox_row(
        placed, body={"rows": [{"key": key, "fields": {"row": {"set": True}}}]}, kind="legal_holds"
    )
    erasure_id = "e-after"
    erase = outbox_row(
        placed + timedelta(minutes=1),
        body={"erasure_id": erasure_id, "scope_type": "user_id", "scope_value": "ada"},
        kind="erasure.request",
        record_id=governance_journal.erasure_record_id(erasure_id),
    )
    st = MemoryJournalStore()
    genesis = genesis_pending(
        journal_env(monkeypatch), coverage_start="2026-01-01T00:00:00.000000Z"
    )
    pending = [journal_store.Pending.from_row(r) for r in (hold, {**erase, "namespace": ""})]
    asyncio.run(st.append([genesis, *pending]))

    recorded = {**key, "state": "active", "version": 7}
    restored: dict[tuple[Any, ...], dict[str, Any]] = {}

    async def write_back(ch: Any, *, apply: bool) -> legal_holds_boot.Brought:
        if apply:
            restored[governance_replay.key_of("loom.legal_holds", recorded)] = recorded
        behind = legal_holds_boot.Behind("acme", "team", 1, "active", legal_holds_boot.LACKS)
        return legal_holds_boot.Brought(1, [behind], (recorded,))

    async def heads(table: str, keys: Any, *, ch: Any) -> dict[tuple[Any, ...], Any]:
        wanted = {governance_replay.key_of(table, k) for k in keys}
        return {k: row for k, row in restored.items() if k in wanted}

    monkeypatch.setattr(legal_holds_boot, "write_back", write_back)
    monkeypatch.setattr(governance_replay, "heads", heads)
    monkeypatch.setattr(governance_replay, "column_types", AsyncMock(return_value={}))
    points = journal_replay.parse_points([point.isoformat()])

    def listed(apply: bool) -> list[tuple[str, str]]:
        report = journal_replay.new_report("clickhouse", points, apply=apply, store=st.kind)
        journal = journal_replay.JournalRun(points, report, st)
        run = cli_restore.reconcile(
            "clickhouse", point, apply=apply, ch=_CH(), steps=[], journal=journal
        )
        assert asyncio.run(run) == 0
        assert report.recovery_target_met
        return [(r.kind, r.status) for r in report.restrictive]

    dry = listed(apply=False)
    assert restored == {}
    assert dry == [("legal_holds", "held"), ("erasure.request", "would apply")]
    assert listed(apply=True) == [(k, "applied" if s == "would apply" else s) for k, s in dry]


def test_the_report_counts_the_document_indexes_an_apply_reset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(knowledge_reconcile, "count_document_indexes", AsyncMock(return_value=2))
    assert _reconcile_json(monkeypatch, apply=True) == 0
    assert "vector indexes to build again: loom.chunk_vectors 2" in capsys.readouterr().err
    assert _reconcile_json(monkeypatch, apply=False) == 0
    assert "vector indexes to build again: loom.chunk_vectors" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("code", "met"),
    [(0, True), (3, True), (1, False), (2, False), (4, False)],
)
def test_a_run_that_fails_or_is_refused_reports_its_recovery_target_not_met(
    capsys: pytest.CaptureFixture[str], code: int, met: bool
) -> None:
    from server.cli import journal_replay

    points = journal_replay.parse_points([_now().isoformat()])
    report = journal_replay.new_report("clickhouse", points, apply=True, store="bucket")
    cli_restore.end_report(report, None, [], code)
    assert report.recovery_target_met is met
    assert ("recovery target: met" in capsys.readouterr().out) is met


def test_a_point_older_than_the_ledger_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "erasure_ledger_days", 7)
    old = _now() - timedelta(days=8)
    assert "LOOM_ERASURE_LEDGER_DAYS" in asyncio.run(
        cli_restore._refusal("clickhouse", old, live=False, ch=_CH())
    )


def test_the_ledger_days_stop_inside_what_the_clickhouse_ledger_reads() -> None:
    """Its reads keep `LIVE_LEDGER`'s days: a point past them would miss erasures. The
    catalog cannot import the erasure plane, so its bound is pinned here, as is the table's
    TTL that `pg_ledger.sweep` follows."""
    from server.erasure.domain.ledger_sql import LEDGER_TTL_DAYS, LIVE_LEDGER_DAYS
    from server.erasure.store.ledger import LIVE_LEDGER
    from server.settings.catalog import ErasureSettings

    field = ErasureSettings.model_fields["erasure_ledger_days"]
    most = next(m.le for m in field.metadata if getattr(m, "le", None) is not None)
    assert most == LIVE_LEDGER_DAYS
    assert f"INTERVAL {most} DAY" in LIVE_LEDGER
    assert field.default <= most
    assert f"TTL requested_at + toIntervalDay({LEDGER_TTL_DAYS})," in clickhouse_local.ddl(
        "erasure_requests"
    )


def test_a_live_worker_refuses_unless_allowed() -> None:
    ch = _CH(live=1)
    assert "stop every server" in asyncio.run(
        cli_restore._refusal("postgres", _now(), live=False, ch=ch)
    )
    # A pass within two workers-lease terms counts as live.
    assert ch.params["s"] == 2 * settings.supervisor_lease_ttl_s
    assert asyncio.run(cli_restore._refusal("postgres", _now(), live=True, ch=_CH(live=1))) == ""


def test_a_write_after_a_lost_erasure_refuses_a_postgres_restore(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failover's promoted node holds what the deployment wrote on it before it stopped:
    running again an erasure it lost would delete a later write in its scope, so the
    reconcile refuses before it writes anything, and names the erasure."""

    async def later(point: datetime) -> list[Any]:
        return [
            ({"id": "e1", "scope_type": "user_id"}, 3),
            ({"id": "e2", "scope_type": "namespace"}, None),
        ]

    async def forbidden(*a: Any, **k: Any) -> Any:
        raise AssertionError("the reconcile went on past its refusal")

    monkeypatch.setattr(replay, "later_writes", later)
    monkeypatch.setattr(leases, "forget_rows_after_restore", forbidden)
    monkeypatch.setattr(replay, "completed_since", forbidden)
    rc = asyncio.run(
        cli_restore.reconcile("postgres", _now(), apply=True, live=True, ch=_CH(), steps=[])
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "e1 (user_id, 3 rows), e2 (namespace, writes the journal dropped)" in err
    assert "from a backup instead" in err
    # A ClickHouse restore loses no Postgres write (and refuses --allow-live on its own).
    assert asyncio.run(cli_restore._refusal("clickhouse", _now(), live=False, ch=_CH())) == ""


@pytest.mark.parametrize("scope_type", ["user_id", "namespace_list"])
def test_later_writes_counts_from_the_second_after_an_erasure_completed(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Only the steps the restored ledger row does not record run again, so only their
    tables count, in the erasure's scope and after its completion, which the ledger keeps in
    whole seconds; an erasure whose every step is recorded counts nothing."""
    from server.erasure.store import pg_ledger, steps_pg

    done = _now().replace(microsecond=0, tzinfo=None)  # as the ClickHouse ledger reads it
    value = "u1" if scope_type == "user_id" else '["ns-b","ns-a"]'
    entries = [
        {
            "id": "e1",
            "org": "o",
            "scope_type": scope_type,
            "scope_value": value,
            "completed_at": done,
        },
        {
            "id": "e2",
            "org": "o",
            "scope_type": "user_id",
            "scope_value": "u2",
            "completed_at": done,
        },
    ]
    marked = {"e1": {"pg_memory.delete"}, "e2": set(PG_ONLY_STEPS)}
    steps = USER_STEPS if scope_type == "user_id" else NAMESPACE_STEPS
    asked: list[Any] = []

    async def completed_since(restored: str, point: datetime) -> list[dict[str, Any]]:
        assert restored == "postgres"
        return entries

    async def pg_steps(org: str, erasure_id: str) -> set[str]:
        return marked[erasure_id]

    async def written_after(*args: Any, **kwargs: Any) -> int:
        asked.append((args, kwargs))
        return 4

    async def census_spellings(org: str, scope_type: str, value: str) -> list[str]:
        return [value, "u1@example.com"]

    monkeypatch.setattr(replay, "completed_since", completed_since)
    monkeypatch.setattr(replay, "census_spellings", census_spellings)
    monkeypatch.setattr(pg_ledger, "pg_steps", pg_steps)
    monkeypatch.setattr(steps_pg, "pg_written_after", written_after)
    found = asyncio.run(_LATER_WRITES(_now()))
    assert found == [(entries[0], 4)]
    # A namespace scope counts each namespace's derived shadow too.
    shadowed = ["ns-a", "ns-a~derived", "ns-b", "ns-b~derived"]
    kind, scope = ("user_id", "u1") if scope_type == "user_id" else ("namespace", shadowed)
    after = done.replace(tzinfo=UTC) + timedelta(seconds=1)
    left = (PG_ONLY_STEPS & _names(steps)) - {"pg_memory.delete"}
    # A user's schema checks are found by who wrote them, so the user scope passes the
    # user's spellings.
    by_actor = {"spellings": ["u1", "u1@example.com"]} if scope_type == "user_id" else {}
    assert asked == [(("o", kind, scope, after, left), by_actor)]

    # Writes the journal dropped, which cannot be counted, are found too.
    async def dropped(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(steps_pg, "pg_written_after", dropped)
    assert asyncio.run(_LATER_WRITES(_now())) == [(entries[0], None)]


def test_later_writes_counts_a_session_s_postgres_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session's erasure counts what its Postgres steps not yet recorded would delete
    from the second after it completed, and nothing once every one is recorded."""
    from server.erasure.store import pg_ledger, steps_pg

    done = _now().replace(microsecond=0, tzinfo=None)  # as the ClickHouse ledger reads it
    entry = {
        "id": "e1",
        "org": "o",
        "scope_type": "session",
        "scope_value": '{"namespace": "n", "session_id": "s"}',
        "completed_at": done,
    }
    marked: set[str] = set()
    asked: list[Any] = []

    async def completed_since(restored: str, point: datetime) -> list[dict[str, Any]]:
        return [entry]

    async def pg_steps(org: str, erasure_id: str) -> set[str]:
        return marked

    async def session_written_after(*args: Any) -> int:
        asked.append(args)
        return 4

    monkeypatch.setattr(replay, "completed_since", completed_since)
    monkeypatch.setattr(pg_ledger, "pg_steps", pg_steps)
    monkeypatch.setattr(steps_pg, "pg_session_written_after", session_written_after)
    steps = {
        "pg_cell_jobs.delete",
        "pg_threads.delete",
        "pg_conversation_states.delete",
        "pg_run_reads.delete",
        "pg_run_read_items.delete",
    }
    after = done.replace(tzinfo=UTC) + timedelta(seconds=1)
    assert asyncio.run(_LATER_WRITES(_now())) == [(entry, 4)]
    assert asked == [("o", "n", "s", after, steps)]
    marked.add("pg_cell_jobs.delete")
    asked.clear()
    assert asyncio.run(_LATER_WRITES(_now())) == [(entry, 4)]
    assert asked == [("o", "n", "s", after, steps - marked)]
    marked.update(steps)
    asked.clear()
    assert asyncio.run(_LATER_WRITES(_now())) == [] and asked == []


def test_pg_written_after_counts_only_the_tables_the_steps_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each step's tables, by when a row was written, a namespace's source worker and suite
    rows only in a namespace's scope, the offload heads by their last write, and the jobs by
    their enqueue. The learnings step counts a namespace's candidates by their proposal or
    decision and its supporters by their creation; in a user scope, the user's supporters
    and the org's curator drafts whose report is gone, whatever the user id. The memory
    steps' count is None when the journal dropped a row dated after the cut. A scope
    Postgres cannot store holds nothing, and no step left to run counts nothing, both
    without a connection."""
    import contextlib

    from server.core import pg
    from server.erasure.store import steps_pg

    asked: list[tuple[str, tuple[Any, ...]]] = []
    drafts = [
        {"namespace": "a", "candidate_id": "c1", "source_resource_id": "report:held"},
        {"namespace": "a", "candidate_id": "c2", "source_resource_id": "report:gone"},
    ]

    class _Conn:
        value: int | None = 2

        async def fetchval(self, sql: str, *args: Any) -> int | None:
            asked.append((sql, args))
            return self.value

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
            asked.append((sql, args))
            return drafts

    @contextlib.asynccontextmanager
    async def dedicated(**k: Any) -> Any:
        assert k == {"session_class": "long"}
        yield _Conn()

    async def held_reports(
        _conn: Any, org: str, pairs: list[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        assert org == "o" and pairs == [("a", "gone"), ("a", "held")]
        return {("a", "held")}

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_held_reports", held_reports)
    after = _now()
    count = steps_pg.pg_written_after
    assert asyncio.run(count("o", "user_id", "u1", after, {"pg_knowledge.delete"})) == 2
    sql, args = asked.pop()
    assert args == ("o", "u1", after)
    assert "user_id = $2" in sql and "loom.memory_journal" not in sql
    assert "loom.knowledge_heads t WHERE org = $1 AND user_id = $2 AND committed_at > $3" in sql
    assert "loom.knowledge_jobs t WHERE org = $1 AND user_id = $2 AND created_at > $3" in sql
    assert "loom.knowledge_uploads t WHERE org = $1 AND user_id = $2 AND created_at > $3" in sql
    assert "loom.knowledge_datasets t WHERE org = $1 AND user_id = $2" in sql
    assert "mcp_worker" not in sql and "loom.jobs" not in sql and "suite" not in sql
    assert "loom.working_memory" not in sql and "loom.conflict_allowlist" not in sql
    # A commit writes the journal alone; a copy of a revision with an older row is no write.
    assert asyncio.run(count("o", "user_id", "u1", after, {"pg_memory.delete"})) == 2
    sql, _ = asked.pop()
    journal = "loom.memory_journal t WHERE org = $1 AND user_id = $2 AND committed_at > $3"
    assert journal + steps_pg._NOT_A_COPY + ")" in sql
    assert sql.count(steps_pg._NOT_A_COPY) == 1
    # A memory row the journal dropped dated after the cut, in any namespace of the org for a
    # user, leaves the writes uncounted.
    dropped = (
        "SELECT CASE WHEN EXISTS (SELECT 1 FROM loom.memory_journal_floor "
        "WHERE org = $1 AND through_committed_at > $3{}) THEN NULL ELSE "
    )
    assert sql.startswith(dropped.format("")) and sql.endswith(" END")
    _Conn.value = None
    assert asyncio.run(count("o", "user_id", "u1", after, {"pg_memory.delete"})) is None
    asked.pop()
    _Conn.value = 2
    assert asyncio.run(count("o", "user_id", "u1", after, {"pg_working_memory.delete"})) == 2
    sql, _ = asked.pop()
    assert sql == (
        "SELECT (SELECT count(*) FROM loom.working_memory t "
        "WHERE org = $1 AND user_id = $2 AND updated_at > $3)"
    )
    assert asyncio.run(count("o", "namespace", ["a", "b\x00"], after, set(PG_ONLY_STEPS))) == 2
    sql, args = asked.pop()
    assert args == ("o", ["a"], after) and "namespace = ANY($2::text[])" in sql
    assert sql.startswith(dropped.format(" AND namespace = ANY($2::text[])"))
    namespace_rows = {
        "loom.memory_journal": "committed_at",
        "loom.mcp_worker_enrollment_challenges": "to_timestamp(issued_at)",
        "loom.mcp_worker_accounts": "updated_at",
        "loom.mcp_worker_source_readers": "updated_at",
        "loom.suite_revisions": "written_at",
        "loom.suite_result_sets": "recorded_at",
        "loom.suite_drafts": "drafted_at",
        "loom.learning_candidates": "greatest(proposed_at, decided_at)",
        "loom.learning_supporters": "created_at",
        "loom.working_memory": "updated_at",
        "loom.conflict_allowlist": "allowed_at",
    }
    for table, at in namespace_rows.items():
        assert f"{table} t WHERE org = $1 AND namespace = ANY($2::text[]) AND {at} > $3" in sql
    assert jobs.NAMESPACE_ENQUEUED_AFTER in sql
    offloads = {"pg_context_offloads.delete"}
    assert asyncio.run(count("o", "user_id", "u1", after, offloads)) == 2
    sql, _ = asked.pop()
    assert sql == (
        "SELECT (SELECT count(*) FROM loom.context_offloads t "
        "WHERE org = $1 AND user_id = $2 AND created_at > $3)"
    )
    assert asyncio.run(count("o", "user_id", "u1", after, {"pg_cell_jobs.delete"})) == 2
    sql, args = asked.pop()
    assert sql == f"SELECT ({jobs.USER_ENQUEUED_AFTER})" and args == ("o", "u1", after)
    # Two supporter rows and the one draft whose report is gone.
    assert asyncio.run(count("o", "user_id", "u1", after, {"pg_learnings.delete"})) == 3
    (sql, args), (drafts_sql, drafts_args) = asked
    asked.clear()
    assert sql == (
        "SELECT (SELECT count(*) FROM loom.learning_supporters t "
        "WHERE org = $1 AND user_id = $2 AND created_at > $3)"
    )
    assert args == ("o", "u1", after) and drafts_args == ("o", after)
    assert drafts_sql.startswith(steps_pg._REPORT_DRAFTS)
    assert " AND greatest(proposed_at, decided_at) > $2 ORDER BY " in drafts_sql
    # Postgres holds no supporter row of this user id, but the drafts are the org's.
    assert asyncio.run(count("o", "user_id", "u\x00", after, {"pg_learnings.delete"})) == 1
    assert [args for _, args in asked] == [("o", after)]
    asked.clear()
    assert asyncio.run(count("o", "namespace", ["b\x00"], after, set(PG_ONLY_STEPS))) == 0
    assert asyncio.run(count("o\x00", "user_id", "u1", after, set(PG_ONLY_STEPS))) == 0
    assert asyncio.run(count("o", "user_id", "u1", after, {"idempotency.delete"})) == 0
    every = set(PG_ONLY_STEPS)
    assert asyncio.run(steps_pg.pg_session_written_after("o", "n", "s\x00", after, every)) == 0
    assert not asked
    # A user's access steps: the grants naming the user as subject or issuer, by their
    # version, the invitations the user made, by when they were made, and the groups listing
    # the user, by their version, then the personal collection's row and the collections the
    # user made, in the registry by a write time in whole seconds, from the second `after`
    # names, and in the tree by their version.
    assert asyncio.run(count("o", "user_id", "u1", after, set(_ACCESS))) == 10
    grants, invitations, groups, personal, collections = asked
    asked.clear()
    assert grants == (steps_pg._ACCESS_WRITES["pg_grants.revoke"][0], ("o", "user:u1", after))
    assert "(subject = $2 OR granted_by = $2) AND to_timestamp(version / 1e9) > $3" in grants[0]
    assert invitations[1] == ("o", "user:u1", after)
    assert invitations[0].endswith(
        "FROM loom.namespace_invites WHERE org = $1 AND created_by = $2 AND created_at > $3"
    )
    assert groups[1] == ("o", "user:u1", after)
    assert "m.member = $2 AND NOT g.deleted AND to_timestamp(g.version / 1e9) > $3" in groups[0]
    assert personal[1] == ("o", personal_name("o", "user:u1"), after)
    assert "namespace = $2 AND active AND updated_at >= $3" in personal[0]
    assert collections[1] == ("o", "user:u1", after)
    assert "kind = 'collection' AND owner_email = $2 AND updated_at >= $3" in collections[0]
    assert "owner = $2 AND to_timestamp(version / 1e9) > $3" in collections[0]
    assert asyncio.run(count("o", "user_id", "u\x00", after, set(_ACCESS))) == 0
    assert not asked
    # The alias rows holding one of the user's spellings as their person, their address or
    # who entered them, by their version; a spelling Postgres cannot store is left out of the
    # statement. An entrant wider than ASCII, which `lower` cannot fold, and a row at an email
    # of the user no provider vouched for count as written: an over-count reruns the step.
    spellings = ["u1", "u1@example.com", "u\x00"]
    assert asyncio.run(count("o", "user_id", "u1", after, set(_ALIASES), spellings=spellings)) == 2
    ((aliases_sql, aliases_args),) = asked
    asked.clear()
    assert aliases_args == ("o", ["u1", "u1@example.com"], after)
    assert aliases_sql == (
        "SELECT count(*) FROM loom.person_aliases WHERE org = $1 AND"
        " (person = ANY($2::text[]) OR address = ANY($2::text[])"
        ' OR (lower(entered_by COLLATE "C") = ANY($2::text[])'
        " OR octet_length(entered_by) > length(entered_by)))"
        " AND to_timestamp(version / 1e9) > $3"
    )


def test_pg_written_after_counts_the_conversation_heads_written_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message head counts by its version, the commit's clock in microseconds, and in a
    user's scope by its saver or its releaser, whom a release names alone; a thread head
    counts by its last write. A session counts its own heads the same way, its run reads by
    their first read and their item entries by their newest read."""
    import contextlib

    from server.core import pg
    from server.erasure.store import steps_pg

    asked: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetchval(self, sql: str, *args: Any) -> int:
            asked.append((sql, args))
            return 1

    @contextlib.asynccontextmanager
    async def dedicated(**k: Any) -> Any:
        yield _Conn()

    async def fetchval(sql: str, *args: Any) -> int:
        asked.append((sql, args))
        return 2

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "fetchval", fetchval)
    after = _now()
    heads = {"pg_threads.delete", "pg_conversation_states.delete"}
    states = "loom.conversation_states t WHERE org = $1 AND {} AND to_timestamp(version / 1e6) > $3"
    threads = (
        "loom.conversation_threads t WHERE org = $1 AND {}"
        " AND updated_at + interval '1 second' > $3"
    )
    assert asyncio.run(steps_pg.pg_written_after("o", "user_id", "u1", after, heads)) == 1
    sql, args = asked.pop()
    assert args == ("o", "u1", after)
    assert states.format("(user_id = $2 OR released_by = $2)") in sql
    assert threads.format("user_id = $2") in sql
    assert asyncio.run(steps_pg.pg_written_after("o", "namespace", ["a"], after, heads)) == 1
    sql, _ = asked.pop()
    assert states.format("namespace = ANY($2::text[])") in sql
    assert threads.format("namespace = ANY($2::text[])") in sql
    count = steps_pg.pg_session_written_after
    assert asyncio.run(count("o", "n", "s", after, {"pg_conversation_states.delete"})) == 2
    sql, args = asked.pop()
    assert args == ("o", "n", "s", after)
    assert sql == (
        "SELECT (SELECT count(*) FROM loom.conversation_states WHERE org = $1 AND namespace = $2 "
        "AND thread_id = $3 AND to_timestamp(version / 1e6) > $4)"
    )
    assert asyncio.run(count("o", "n", "s", after, set(PG_ONLY_STEPS))) == 2
    sql, _ = asked.pop()
    assert sql.count("SELECT count(*)") == 5 and "loom.conversation_threads" in sql
    for table in ("loom.run_reads", "loom.run_read_items"):
        assert (
            f"{table} WHERE org = $1 AND session_namespace = $2 AND session_id = $3 "
            "AND first_read_at > $4"
        ) in sql
    assert asyncio.run(count("o", "n", "s", after, {"pg_memory.delete"})) == 0 and not asked


def test_pg_written_after_counts_a_user_s_run_reads_by_every_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's run reads count as the step deletes them: by any of the user's spellings,
    lower-cased, held in `subjects`, which the GIN index serves."""
    import contextlib

    from server.core import pg
    from server.erasure.store import steps_pg

    asked: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetchval(self, sql: str, *args: Any) -> int:
            asked.append((sql, args))
            return 3

    @contextlib.asynccontextmanager
    async def dedicated(**k: Any) -> Any:
        yield _Conn()

    monkeypatch.setattr(pg, "dedicated", dedicated)
    after = _now()
    steps = {"pg_run_reads.delete"}
    spellings = ["Ana@Example.com"]
    count = steps_pg.pg_written_after("o", "user_id", "ana", after, steps, spellings=spellings)
    assert asyncio.run(count) == 3
    [(sql, args)] = asked
    assert sql == (
        "SELECT count(*) FROM loom.run_reads WHERE org = $1 "
        "AND subjects && $2::text[] AND first_read_at > $3"
    )
    assert args == ("o", ["ana", "ana@example.com"], after)


def test_pg_written_after_counts_a_users_label_sets_under_every_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's label sets count by a person entry naming the user under any spelling, as
    the step deletes them, so one written since under the user's address counts; a spelling
    Postgres cannot store is left out. The rerun's check reads the spellings for the step."""
    from server.core import pg
    from server.erasure.store import steps_pg

    asked: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetchval(self, sql: str, *args: Any) -> int:
            asked.append((sql, args))
            return 1

    @contextlib.asynccontextmanager
    async def dedicated(**k: Any) -> Any:
        yield _Conn()

    monkeypatch.setattr(pg, "dedicated", dedicated)
    after = _now()
    step = {"pg_label_state.delete"}
    assert step <= steps_pg.SPELLING_STEPS
    spellings = ["u1@example.com", "u\x00"]
    count = steps_pg.pg_written_after("o", "user_id", "U1", after, step, spellings=spellings)
    assert asyncio.run(count) == 1
    assert asked == [
        (
            "SELECT count(*) FROM loom.label_sets WHERE org = $1 AND "
            f"{steps_pg._LABEL_SET_OF_SPELLINGS} AND first_at > $3",
            ("o", ["u1", "u1@example.com"], after),
        )
    ]


def test_allow_live_is_refused_on_a_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org stop wait covers the processes that check the registry per item, not a
    reconcile's publishes run beside live workers."""
    monkeypatch.setattr(settings, "cell", "eu-1")
    why = asyncio.run(cli_restore._refusal("postgres", _now(), live=True, ch=_CH(live=1)))
    assert "--allow-live on a cell" in why and "org stop wait" in why


@pytest.mark.parametrize("cell", ["", "eu-1"])
def test_allow_live_is_refused_after_a_clickhouse_restore(
    monkeypatch: pytest.MonkeyPatch, cell: str
) -> None:
    """The bulk republication holds no lease an erasure waits on: an erasure run beside
    it between its read and its insert would see its rows come back. Refused with or
    without a cell, a worker live or not, before anything is listed."""
    monkeypatch.setattr(settings, "cell", cell)
    for live in (0, 1):
        why = asyncio.run(cli_restore._refusal("clickhouse", _now(), live=True, ch=_CH(live)))
        assert why.startswith("--allow-live with --restored clickhouse")
        assert "holds no lease an erasure waits on" in why


def test_a_clickhouse_restore_erases_then_republishes_then_redacts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing republished lands before the erasures it predates run again (an erasure
    run after it would delete what the user wrote since), and the redactions scrub what
    was republished. Knowledge holds its heads first and publishes after them."""
    from server.memory.app import restore_reconcile

    order: list[str] = []

    async def completed_since(restored: str, after: datetime) -> list[dict[str, Any]]:
        return [{"id": "e1", "org": "o", "scope_type": "user_id", "scope_value": "u"}]

    async def still_open(restored: str, point: datetime) -> list[dict[str, Any]]:
        return [{"id": "e2", "scope_type": "user_id"}]

    async def requeue(entry: Any, restored: str, point: datetime) -> None:
        order.append(f"requeue:{restored}")

    async def documents_behind(ch: Any) -> knowledge_reconcile.Behind:
        order.append("documents_behind")
        return knowledge_reconcile.Behind(0, [])

    async def redactions(restored: str, after: datetime) -> list[dict[str, Any]]:
        return [{"memory_id": "m", "version": 1}]

    async def hold(after: datetime, ch: Any) -> int:
        order.append("knowledge_hold")
        return 1

    async def run(entry: Any, restored: str, point: datetime) -> str:
        order.append(f"erase:{restored}")
        return "completed"

    sent: list[datetime] = []

    async def republish(after: datetime, ch: Any) -> restore_backlog.Republished:
        order.append("republish")
        sent.append(after)
        return restore_backlog.Republished(1, 0)

    async def publish() -> int:
        order.append("knowledge_publish")
        return 1

    async def redact(entry: Any, restored: str) -> str:
        order.append("redact")
        return "redacted"

    async def reset(*a: Any, **k: Any) -> None:
        order.append("reset")

    monkeypatch.setattr(replay, "completed_since", completed_since)
    monkeypatch.setattr(replay, "still_open", still_open)
    monkeypatch.setattr(replay, "requeue", requeue)
    monkeypatch.setattr(index_state, "request_restore_reset", reset)
    monkeypatch.setattr(knowledge_reconcile, "hold_documents_behind", documents_behind)
    monkeypatch.setattr(replay, "replay", run)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", redactions)
    monkeypatch.setattr(restore_reconcile, "republish", republish)
    monkeypatch.setattr(knowledge_reconcile, "hold", hold)
    monkeypatch.setattr(knowledge_reconcile, "publish_held", publish)
    monkeypatch.setattr(restore_reconcile, "replay_redaction", redact)
    point = _now()
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=True, ch=_CH(), steps=[]))
    assert rc == 0
    assert order == [
        "knowledge_hold",
        "documents_behind",
        "erase:clickhouse",
        "requeue:clickhouse",
        "reset",
        "republish",
        "knowledge_publish",
        "redact",
    ]
    # From the margin before the point, as the redactions are.
    assert sent == [point - pg.write_margin()]


@pytest.mark.parametrize(("authority", "state"), [(True, "covered"), (False, "refused")])
def test_a_head_a_replayed_redaction_refuses_after_a_clickhouse_restore(
    monkeypatch: pytest.MonkeyPatch, authority: bool, state: str
) -> None:
    """Under the Postgres authority Postgres holds a refused head's version redacted
    ("covered"); with none the refused head is the restored copy's own, which `loom
    reconcile` lists for re-issue ("refused"). Fails when both answer one state."""
    from types import SimpleNamespace

    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryRedactOutput
    from server.memory.app import curation, restore_reconcile

    async def find(*_: Any) -> Any:
        return SimpleNamespace(namespace="team", user_id="ci", memory_key="k")

    async def refused_head(*_: Any, **__: Any) -> MemoryRedactOutput:
        return MemoryRedactOutput(redacted=False, refused_head=True)

    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(curation, "redact_version", refused_head)
    monkeypatch.setattr(pg, "enabled", lambda: authority)
    entry = {"org": "org-a", "memory_id": "m1", "version": 7, "redaction_reason": "leak|ci"}
    assert asyncio.run(restore_reconcile.replay_redaction(entry, "clickhouse")) == state


def test_a_redaction_run_again_on_a_restored_head_records_then_scrubs_inside_memory_redact(
    monkeypatch: pytest.MonkeyPatch, census_guard: Any
) -> None:
    """Fails when the scrub of a version that is the restored copy's live head runs
    outside `governance_journal.removal("memory.redact", ...)`: no record is written
    before the scrub, or the scrub's delete of the staged vectors and the scrub of the
    publishing correction's plan item read another path than `memory.redact` or make no
    quorum writes. Fails too when the read of the profile keys runs inside a path, or
    when the record's actor is not the writing principal. The scrub's store call is a
    stand-in that hands that delete to the guard as the pool's query logger hands it a
    pooled connection's statement."""
    from types import SimpleNamespace

    import server.memory.store as memory_repo
    from server.core import ch, governance_journal
    from server.knowledge.app import corrections
    from server.memory.app import curation, restore_reconcile
    from server.memory.domain.delete_marks import correction_trace

    target = SimpleNamespace(
        namespace="team",
        agent="a1",
        user_id="ci",
        session_id="s1",
        memory_key="k",
        source_trace=correction_trace("cor-1-01", "a"),
        content_sha256="h" * 64,
    )
    events: list[Any] = []

    def inside() -> tuple[frozenset[str], bool]:
        return governance_journal.scope_tables(), ch.quorum_writes_var.get()

    async def find(*_: Any) -> Any:
        return target

    async def refused_head(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(redacted=False)

    async def no_profiles(*_: Any) -> list[Any]:
        events.append(("read", inside()))
        return []

    async def record(changes: Any, **_: Any) -> list[str]:
        events.extend(changes)
        return []

    def writing_principal(*_: Any) -> str:
        # A value neither the target's user nor the entry's redactor holds.
        return "process:reconcile"

    async def redact_versions(*_: Any, **__: Any) -> list[int]:
        events.append(("scrub", inside()))
        governance_journal.observe_pg(
            "DELETE FROM loom.memory_vector_stage WHERE org = $1 AND namespace = $2"
        )
        return []

    async def redact_item(*_: Any) -> None:
        events.append(("item", inside()))

    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(curation, "redact_version", refused_head)
    monkeypatch.setattr(curation, "writer_actor", writing_principal)
    monkeypatch.setattr(memory_repo, "profile_keys_built_from", no_profiles)
    monkeypatch.setattr(memory_repo, "redact_versions", redact_versions)
    monkeypatch.setattr(corrections, "redact_item", redact_item)
    entry = {"org": "org-a", "memory_id": "m1", "version": 7, "redaction_reason": "leak|ci"}
    assert asyncio.run(restore_reconcile.replay_redaction(entry, "postgres")) == "redacted"
    read, change, scrub, item = events
    assert read == ("read", (frozenset(), False))
    assert (change.kind, change.effect) == ("memory.redact", "restrictive")
    assert change.actor == "process:reconcile"
    assert change.body == {"ids": ["m1"], "version": 7}
    identity = (change.org, change.namespace, change.agent, change.user_id, change.session_id)
    assert identity == ("org-a", "team", "a1", "ci", "s1")
    path = (governance_journal.REMOVAL_PATHS["memory.redact"].tables, True)
    assert scrub == ("scrub", path) and item == ("item", path)
    assert governance_journal.bypasses() == []


def _erasure_order(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    """One completed and one open user erasure, each step adding its name to `order`."""
    from server.memory.app import restore_reconcile

    completed = {"id": "e1", "org": "o", "scope_type": "user_id", "scope_value": "u"}
    still_open = {"id": "e2", "org": "o", "scope_type": "namespace", "scope_value": "n"}

    def adding(name: str, answer: Any) -> Any:
        async def step(*a: Any, **k: Any) -> Any:
            order.append(name)
            return answer

        return step

    async def copy(entries: list[dict[str, Any]], point: datetime) -> int:
        assert entries == [completed, still_open]
        order.append("copy")
        return 3

    monkeypatch.setattr(leases, "forget_rows_after_restore", adding("leases", None))
    monkeypatch.setattr(latch_boot, "reassert_after_restore", adding("latch", False))
    monkeypatch.setattr(code_link_cursors, "rewind_after_restore", adding("link_cursors", 0))
    monkeypatch.setattr(replay, "completed_since", adding("list", [completed]))
    monkeypatch.setattr(replay, "still_open", adding("list", [still_open]))
    monkeypatch.setattr(replay, "copy_refusals", copy)
    monkeypatch.setattr(replay, "replay", adding("erase", "completed"))
    monkeypatch.setattr(replay, "requeue", adding("requeue", None))
    monkeypatch.setattr(index_state, "request_restore_reset", adding("reset", None))
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", adding("list", []))
    republished = restore_backlog.Republished(0, 0)
    monkeypatch.setattr(restore_reconcile, "republish", adding("republish", republished))
    monkeypatch.setattr(knowledge_reconcile, "hold", _zero_knowledge)
    monkeypatch.setattr(knowledge_reconcile, "publish_held", adding("knowledge_publish", 0))

    async def not_followed() -> bool:
        return False

    # The shared copies' step reads its copy step's pass; it has tests of its own.
    monkeypatch.setattr(restore_reconcile, "shared_heads_follow", not_followed)


@pytest.mark.parametrize("restored", ["postgres", "clickhouse"])
def test_a_postgres_restore_copies_the_refusals_back_before_any_erasure_runs_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restored: str
) -> None:
    """Fails when a replayed or requeued erasure runs before the refusals the restore undid
    are back: a capture run again reads only what ClickHouse still holds, and a replay
    runs none. A ClickHouse restore leaves Postgres's refusals as they are."""
    order: list[str] = []
    _erasure_order(monkeypatch, order)
    rc = asyncio.run(cli_restore.reconcile(restored, _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 0
    ran = [name for name in order if name not in ("list", "republish", "knowledge_publish")]
    if restored == "postgres":
        assert ran == ["leases", "latch", "link_cursors", "copy", "erase", "requeue", "reset"]
        assert "refusal rows in ClickHouse's twin: 3" in capsys.readouterr().out
    else:
        assert ran == ["erase", "requeue", "reset"]


@pytest.mark.parametrize("unfinished", ["", "a replay", "a requeue", "the index reset"])
def test_a_clickhouse_reconcile_publishes_the_held_documents_only_when_every_erasure_completed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unfinished: str
) -> None:
    """After a ClickHouse restore the reconcile publishes the knowledge documents it held
    only when every erasure it ran again completed and every open one was requeued: an
    erasure run again at the next run reads which addresses ClickHouse lists. It says
    that it published none, republishes the memory rows either way, and exits 1. An
    index reset that did not complete holds no document back."""
    order: list[str] = []
    _erasure_order(monkeypatch, order)

    async def stopped(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the drill stops this step")

    target = {
        "a replay": (replay, "replay"),
        "a requeue": (replay, "requeue"),
        "the index reset": (index_state, "request_restore_reset"),
    }.get(unfinished)
    if target is not None:
        monkeypatch.setattr(*target, stopped)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == (1 if unfinished else 0)
    held_back = unfinished in ("a replay", "a requeue")
    assert ("knowledge_publish" in order) is not held_back
    assert "republish" in order
    said = "  published: no knowledge document, since an erasure did not complete\n"
    assert (said in capsys.readouterr().out) is held_back


def test_refusals_not_copied_back_run_no_erasure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the reconcile runs an erasure again, or ends as done, without the
    refusals the restore undid."""
    order: list[str] = []
    _erasure_order(monkeypatch, order)

    async def unreachable(entries: list[dict[str, Any]], point: datetime) -> int:
        raise ConnectionError("clickhouse unreachable")

    monkeypatch.setattr(replay, "copy_refusals", unreachable)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(
        cli_restore.reconcile("postgres", _now(), apply=True, live=True, ch=_CH(), steps=steps)
    )
    assert rc == 1
    assert "erase" not in order and "requeue" not in order and "reset" not in order
    assert [step.step for step in steps] == [
        "leases",
        "source_states",
        "source_registry",
        "mirror_latch",
        "link_cursors",
        "list",
        "code_repos_mirror",
        "namespaces_mirror",
        "access_heads",
        "source_cleanup",
        "source_requests",
        "purged_heads",
        "refusals",
    ]
    assert "refusals not copied back; run again" in capsys.readouterr().err


def _hold_directions(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    """Both directions of the legal holds step, each adding its name and whether it
    writes to `order`, and one hold behind in each."""
    behind = legal_holds_boot.Behind("o", "n", 2, "released", legal_holds_boot.RELEASED)

    async def write_back(ch: Any, *, apply: bool) -> legal_holds_boot.Brought:
        order.append(f"write_back apply={apply}")
        return legal_holds_boot.Brought(5, [behind])

    async def record_behind(ch: Any, past: Any, *, apply: bool) -> legal_holds_boot.Brought:
        # The orgs left out are the deletion ledger's: a row recorded for an org past its
        # batches would outlive the org's deletion.
        assert past is org_deletions.past_batches
        order.append(f"record_behind apply={apply}")
        return legal_holds_boot.Brought(5, [behind._replace(why="")])

    monkeypatch.setattr(legal_holds_boot, "write_back", write_back)
    monkeypatch.setattr(legal_holds_boot, "record_behind", record_behind)


@pytest.mark.parametrize(
    "restored, apply, ran, printed",
    [
        (
            "clickhouse",
            True,
            ["write_back apply=True", "erase", "requeue", "reset"],
            "  legal holds: 1 of 5 recorded written to ClickHouse "
            "(0 ClickHouse lacks, 1 released since, 0 changed since)\n"
            "    legal hold H-2: org o, namespace n, released, released since\n",
        ),
        (
            "postgres",
            True,
            ["copy", "record_behind apply=True", "erase", "requeue", "reset"],
            "  legal holds: 1 of 5 in ClickHouse recorded in Postgres\n"
            "    legal hold H-2: org o, namespace n, released\n",
        ),
        (
            "clickhouse",
            False,
            ["write_back apply=False"],
            "  legal holds: 1 of 5 recorded to write to ClickHouse "
            "(0 ClickHouse lacks, 1 released since, 0 changed since)\n"
            "    legal hold H-2: org o, namespace n, released, released since\n",
        ),
        (
            "postgres",
            False,
            ["record_behind apply=False"],
            "  legal holds: 1 of 5 in ClickHouse to record in Postgres\n"
            "    legal hold H-2: org o, namespace n, released\n",
        ),
    ],
)
def test_the_restored_store_gets_the_legal_holds_before_any_erasure_runs_again(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restored: str,
    apply: bool,
    ran: list[str],
    printed: str,
) -> None:
    """Fails when an erasure runs again before the restored store holds the other's newer
    row of each legal hold, when a run writes the store that was not restored, or when a
    dry run writes: a replay runs beside the holds the restored store holds."""
    order: list[str] = []
    _erasure_order(monkeypatch, order)
    _hold_directions(monkeypatch, order)
    rc = asyncio.run(cli_restore.reconcile(restored, _now(), apply=apply, ch=_CH(), steps=[]))
    assert rc == 0
    skipped = ("list", "republish", "knowledge_publish", "leases", "latch", "link_cursors")
    assert [name for name in order if name not in skipped] == ran
    assert printed in capsys.readouterr().out


@pytest.mark.parametrize("apply", [True, False])
@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_legal_holds_not_brought_forward_run_no_erasure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restored: str,
    apply: bool,
) -> None:
    """Fails when the reconcile, or its dry run, runs an erasure again, or ends as done,
    on legal holds it could not bring forward."""
    order: list[str] = []
    _erasure_order(monkeypatch, order)

    async def unreachable(*a: Any, **k: Any) -> legal_holds_boot.Brought:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(legal_holds_boot, "write_back", unreachable)
    monkeypatch.setattr(legal_holds_boot, "record_behind", unreachable)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile(restored, _now(), apply=apply, ch=_CH(), steps=steps))
    assert rc == 1
    assert "erase" not in order and "requeue" not in order and "reset" not in order
    assert steps[-1].step == "legal_holds"
    err = capsys.readouterr().err
    assert "the legal holds were not brought forward, and no erasure was run again" in err


@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_a_restore_asks_every_document_index_to_be_built_again_after_the_erasures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restored: str
) -> None:
    """Under the Postgres authority the document index's state is in Postgres and its
    partitions and centroids in ClickHouse, so a restore of either leaves `ready` rows that
    vouch for partitions, or a generation, they no longer describe. Fails unless one
    Postgres statement resets every `hnsw` and `ivf` index with the reason `restore` after
    the erasures, over a pending drop too: a Postgres restore can bring one back from an
    erasure ClickHouse records as done, and the build would wait on it for good. The
    listing counts those indexes."""
    from tests.unit.pg_state_fake import FakePg

    order: list[str] = []
    _erasure_order(monkeypatch, order)
    monkeypatch.setattr(index_state, "build_states", _BUILD_STATES)
    db = FakePg(clock=lambda: 1_800_000_000_000).install(monkeypatch)
    indexed = {"a": vi.HNSW, "b": vi.HNSW, "pending": vi.HNSW, "clustered": vi.IVF}
    for ns, method in indexed.items():
        db.put("o", ns, vi.METHOD, method, written_ms=1_700_000_000_000)
        db.put("o", ns, vi.RESET, detail={"reason": vi.RESET_SET}, written_ms=1_700_000_000_000)
    for ns in ("pending", "clustered"):
        db.put("o", ns, vi.RESET, detail=dict(vi.PENDING_DETAIL), written_ms=1_700_000_000_000)
    db.put("o", "scan", vi.METHOD, vi.BRUTE_FORCE)

    async def reset(*a: Any, **k: Any) -> None:
        order.append("reset")
        await _RESTORE_RESET(*a, **k)

    async def no_projection(*a: Any, **k: Any) -> int:
        return 0

    monkeypatch.setattr(index_state, "request_restore_reset", reset)
    # The conversation and offload steps work from the Postgres heads, the transfers step
    # from the jobs; they have tests of their own.
    monkeypatch.setattr(cli_restore, "_conversations", no_projection)
    monkeypatch.setattr(cli_restore, "_context_offloads", no_projection)
    monkeypatch.setattr(cli_restore, "_transfers", no_projection)
    rc = asyncio.run(cli_restore.reconcile(restored, _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 0
    assert [n for n in order if n in ("erase", "requeue", "reset")] == ["erase", "requeue", "reset"]
    assert db.statements() == [pg_state.BUILD_STATES, pg_state.WRITE_RESTORE_RESET]
    resets = {ns: row["detail"] for (_, ns, slot), row in db.rows.items() if slot == vi.RESET}
    assert resets == dict.fromkeys(indexed, {"reason": vi.RESET_RESTORE})
    actors = {db.rows[("o", ns, vi.RESET)]["actor"] for ns in resets}
    assert actors == {"process:cli:reconcile"}
    out = capsys.readouterr().out
    assert "document vector indexes to build again: 4, searches scanning" in out
    assert "document vector indexes: reset" in out


def test_a_failed_index_reset_is_run_again_and_the_rest_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The republication and the publication of the held knowledge deliveries run whatever
    the reset did, and the reconcile exits 1 so that it is run again."""
    order: list[str] = []
    _erasure_order(monkeypatch, order)

    async def unreachable(*a: Any, **k: Any) -> None:
        raise ConnectionError("postgres unreachable")

    monkeypatch.setattr(index_state, "request_restore_reset", unreachable)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 1
    assert order[-3:] == ["requeue", "republish", "knowledge_publish"]
    out, err = capsys.readouterr()
    assert "  document vector indexes: failed" in out
    assert "failed: ConnectionError" in err and "did not complete; run again" in err


def test_clickhouse_only_asks_no_index_to_be_built_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ClickHouse-only backup holds the index's state with its partitions, so a restore
    rewinds both together: `loom reconcile` refuses before it sends anything, `loom
    restore-cleanup` writes no reset, and the restore reset refuses a state ClickHouse
    holds."""
    from server.knowledge.domain.vector_index import DOCUMENT_INDEX

    async def refused(*a: Any, **k: Any) -> None:
        raise AssertionError("a reset of every index under the ClickHouse authority")

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    with pytest.raises(ValueError, match="only a state Postgres holds"):
        asyncio.run(_RESTORE_RESET(DOCUMENT_INDEX, actor="process:cli:reconcile"))
    monkeypatch.setattr(index_state, "request_restore_reset", refused)
    monkeypatch.setattr(cli_restore, "run_connected", lambda go, org_free: asyncio.run(go(_CH())))
    args = argparse.Namespace(
        restored="clickhouse",
        point=[_now().isoformat()],
        dry_run=False,
        allow_live=True,
        json=False,
        report=None,
        journal_read_only=False,
    )
    # Nothing records what the restore lost: the re-issue checklist, recovery target not met.
    assert cli_restore._cmd_reconcile(args) == 3
    assert cli_restore._cmd_restore_cleanup(argparse.Namespace(dry_run=False)) == 0


def test_each_erasure_copies_back_the_scopes_its_captures_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's scope, and each namespace of a namespace scope with its mirrors and its
    derived shadow, as the saga's captures ran over them; a session erasure captures nothing. An erasure abandoned
    since the point or left pending by a replay is copied too: this reconcile's erasure
    steps do not run it, and its captures may have recorded refusals after the point."""
    from server.erasure.store import ledger, refusals

    copied: list[tuple[str, str, str]] = []
    point = _now()

    async def copy_twin(org: str, scope_kind: str, value: str) -> int:
        copied.append((org, scope_kind, value))
        return 1

    async def mirrors_of(org: str, names: list[str], **_: Any) -> dict[str, str]:
        return {f"{ns}-mirror": ns for ns in names if ns == "b"}

    async def stopped_since(since: datetime) -> list[dict[str, Any]]:
        assert since == point
        return [{"org": "q", "scope_type": "user_id", "scope_value": "abandoned"}]

    monkeypatch.setattr(refusals, "copy_twin", copy_twin)
    monkeypatch.setattr(ledger, "stopped_since", stopped_since)
    monkeypatch.setattr("server.knowledge.app.mirrors.mirrors_of", mirrors_of)
    entries = [
        {"org": "o", "scope_type": "user_id", "scope_value": "u"},
        {"org": "o", "scope_type": "namespace", "scope_value": "n"},
        {"org": "p", "scope_type": "namespace_list", "scope_value": '["b", "a", "b"]'},
        {
            "org": "o",
            "scope_type": "session",
            "scope_value": '{"namespace": "n", "session_id": "s"}',
        },
    ]
    assert asyncio.run(replay.copy_refusals(entries, point)) == 9
    assert copied == [
        ("o", "user_id", "u"),
        ("o", "namespace", "n"),
        ("o", "namespace", "n~derived"),
        ("p", "namespace", "a"),
        ("p", "namespace", "a~derived"),
        ("p", "namespace", "b"),
        ("p", "namespace", "b-mirror"),
        ("p", "namespace", "b~derived"),
        ("q", "user_id", "abandoned"),
    ]


def test_a_dry_run_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It still names the sources to ingest again and each erasure it would run again with
    its scope, which the operator reads before `--apply`."""
    from server.memory.app import restore_reconcile

    async def lost(after: datetime) -> list[dict[str, Any]]:
        return [{"org": "o", "namespace": "docs", "source_uri": "kb://sales.xlsx"}]

    async def erasures(*a: Any) -> list[dict[str, Any]]:
        return [
            {"id": "e1", "org": "o", "scope_type": "namespace_list", "scope_value": '["a","b"]'},
            {"id": "e2", "org": "p", "scope_type": "namespace", "scope_value": "n"},
        ]

    async def none(*a: Any) -> list[Any]:
        return []

    async def forbidden(*a: Any, **k: Any) -> Any:
        raise AssertionError("a dry run wrote")

    monkeypatch.setattr(replay, "completed_since", erasures)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    monkeypatch.setattr(restore_reconcile, "republish", forbidden)
    monkeypatch.setattr(knowledge_reconcile, "hold", forbidden)
    monkeypatch.setattr(replay, "replay", forbidden)
    monkeypatch.setattr(knowledge_reconcile, "dataset_sources_lost", lost)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=False, ch=_CH(), steps=[]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "to ingest again (its datasets may miss rows): org o" in out
    assert '    erasure e1: org o, namespace_list ["a","b"]\n' in out
    assert "    erasure e2: org p, namespace n\n" in out
    assert "memory republication: the journal's rows committed after" in out
    assert "every head is republished too" not in out


@pytest.mark.parametrize("apply", [False, True])
def test_a_postgres_reconcile_lists_the_erasures_abandoned_since_the_point(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    """After a Postgres restore the plan and the applied run name each erasure abandoned
    since the point, oldest first, after the count of the open ones, with the command
    that runs one again. The reconcile's erasure steps run none of them; it counts them in
    its `list` step and exits 0."""
    from server.erasure.store import ledger

    point = _now()
    _timed_steps(monkeypatch, ManualClock(t=100.0))

    async def abandoned(since: datetime) -> list[dict[str, Any]]:
        assert since == point
        return [
            {"id": "e1", "org": "org-a", "scope_type": "user_id", "scope_value": "ci"},
            {"id": "e2", "org": "org-b", "scope_type": "namespace", "scope_value": "team"},
        ]

    async def none(*a: Any) -> list[Any]:
        return []

    async def forbidden(*a: Any, **k: Any) -> Any:
        raise AssertionError("the reconcile ran an erasure")

    monkeypatch.setattr(ledger, "abandoned_since", abandoned)
    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(replay, "replay", forbidden)
    monkeypatch.setattr(replay, "requeue", forbidden)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile("postgres", point, apply=apply, ch=_CH(), steps=steps))
    assert rc == 0
    assert (
        "  erasures still open: 0, left to the recovery worker unless the restored ledger "
        "shows them ended\n"
        "  erasures abandoned since: 2, each to run again with "
        "`loom erasure-re-verify --id <id> --resume` once the deployment runs\n"
        "    erasure e1: org org-a, user_id ci\n"
        "    erasure e2: org org-b, namespace team\n"
    ) in capsys.readouterr().out
    (listing,) = [step for step in steps if step.step == "list"]
    assert listing.rows == 3  # the two, beside the one redaction to run again


def test_a_clickhouse_reconcile_reads_the_erasures_to_request_again_from_the_postgres_ledger_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """After a ClickHouse restore ClickHouse's list of the erasures abandoned since the
    point is not read. The Postgres ledger names those requested before the days the
    recovery worker resumes, read with the point, and their line follows the open one
    with its two counts."""
    from server.erasure.store import ledger, pg_ledger

    point = _now()
    asked: list[datetime] = []

    async def unread(since: datetime) -> list[dict[str, Any]]:
        raise AssertionError("a ClickHouse restore read ClickHouse's abandoned erasures")

    async def past_recovery(since: datetime) -> list[dict[str, Any]]:
        asked.append(since)
        return []

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(ledger, "abandoned_since", unread)
    monkeypatch.setattr(pg_ledger, "past_recovery", past_recovery)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=True, ch=_CH(), steps=[]))
    assert rc == 0
    assert (
        "  erasures still open: 1, 0 of them abandoned since the point, left to the recovery "
        "worker unless the restored ledger shows them ended\n"
        "  erasures requested before the days the recovery worker resumes: 0, 0 of them "
        "abandoned since the point, each to request again\n"
        "  redactions to run again: 1\n"
    ) in capsys.readouterr().out
    assert asked == [point]


@pytest.mark.parametrize("apply", [False, True])
def test_a_clickhouse_reconcile_counts_the_erasures_abandoned_since_the_point_with_the_open_ones(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    """After a ClickHouse restore the open erasures are read with the point, and the open
    line counts those of them the ledger records as abandoned since it. An applied run
    leaves each to the recovery worker and counts them in its `open_erasures` step; a dry
    run requeues none."""
    point = _now()
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    asked: list[tuple[Any, ...]] = []
    requeued: list[str] = []

    async def still_open(*a: Any) -> list[dict[str, Any]]:
        asked.append(a)
        user = {"id": "e2", "org": "org-a", "scope_type": "user_id", "scope_value": "u1"}
        namespace = {"id": "e3", "org": "org-b", "scope_type": "namespace", "scope_value": "a"}
        return [{**user, "abandoned_at": point}, {**namespace, "abandoned_at": None}]

    async def requeue(entry: Any, restored: str, at: datetime) -> None:
        requeued.append(entry["id"])

    monkeypatch.setattr(replay, "still_open", still_open)
    monkeypatch.setattr(replay, "requeue", requeue)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=apply, ch=_CH(), steps=steps))
    assert rc == 0
    assert (
        "  erasures still open: 2, 1 of them abandoned since the point, left to the recovery "
        "worker unless the restored ledger shows them ended\n"
    ) in capsys.readouterr().out
    assert asked == [("clickhouse", point)]
    assert requeued == (["e2", "e3"] if apply else [])
    if apply:
        (open_step,) = [step for step in steps if step.step == "open_erasures"]
        assert open_step.rows == 2


@pytest.mark.parametrize("apply", [False, True])
def test_a_clickhouse_reconcile_names_the_erasures_the_worker_resumes_no_longer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    """Of the erasures a ClickHouse restore left unended, the open list holds the two
    requested within the days the recovery worker resumes, one of them abandoned since
    the point. The three requested before those days, one abandoned since the point and
    two with no terminal state, are in the ledger's other list: each is printed, in the
    list's order, under a line of their own that counts the three and the abandoned one,
    to request again. One of them is a namespace erasure whose reserved name is printed
    as `-`. An applied run requeues the open list alone and counts it in its
    `open_erasures` step; the `list` step counts both lists, and the run exits 0."""
    from server.erasure.store import pg_ledger

    point = _now()
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    session = json.dumps({"namespace": "a", "session_id": "s1"})
    store = "crs-0123456789abcdef01234567"  # a reserved name
    user = {"id": "e2", "org": "org-a", "scope_type": "user_id", "scope_value": "u1"}
    namespace = {"id": "e3", "org": "org-b", "scope_type": "namespace", "scope_value": "a"}
    older = {"id": "e4", "org": "org-a", "scope_type": "session", "scope_value": session}
    unended = {"id": "e5", "org": "org-b", "scope_type": "user_id", "scope_value": "u2"}
    reserved = {"id": "e6", "org": "org-a", "scope_type": "namespace", "scope_value": store}
    ledger_rows = {
        "open": [{**user, "abandoned_at": point}, {**namespace, "abandoned_at": None}],
        "past recovery": [
            {**older, "abandoned_at": point},
            {**unended, "abandoned_at": None},
            {**reserved, "abandoned_at": None},
        ],
    }
    asked: list[tuple[str, datetime]] = []
    requeued: list[str] = []

    def listing(name: str) -> Any:
        async def read(since: datetime) -> list[dict[str, Any]]:
            asked.append((name, since))
            return ledger_rows[name]

        return read

    async def still_open(restored: str, since: datetime) -> list[dict[str, Any]]:
        return await pg_ledger.still_open(since)

    async def requeue(entry: Any, restored: str, at: datetime) -> None:
        requeued.append(entry["id"])

    monkeypatch.setattr(pg_ledger, "still_open", listing("open"))
    monkeypatch.setattr(pg_ledger, "past_recovery", listing("past recovery"))
    monkeypatch.setattr(replay, "still_open", still_open)
    monkeypatch.setattr(replay, "requeue", requeue)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=apply, ch=_CH(), steps=steps))
    assert rc == 0
    out = capsys.readouterr().out
    assert (
        "  erasures still open: 2, 1 of them abandoned since the point, left to the recovery "
        "worker unless the restored ledger shows them ended\n"
        "  erasures requested before the days the recovery worker resumes: 3, 1 of them "
        "abandoned since the point, each to request again\n"
        f"    erasure e4: org org-a, session {session}\n"
        "    erasure e5: org org-b, user_id u2\n"
        "    erasure e6: org org-a, namespace -\n"
        "  redactions to run again: 1\n"
    ) in out
    assert store not in out
    assert asked == [("open", point), ("past recovery", point)]
    assert requeued == (["e2", "e3"] if apply else [])
    rows = {step.step: step.rows for step in steps}
    # One completed erasure, the two open ones, the three named and one redaction.
    assert rows["list"] == 7
    if apply:
        assert rows["open_erasures"] == 2


@pytest.mark.parametrize("apply", [False, True])
def test_an_erasure_both_lists_of_a_clickhouse_reconcile_answer_is_requeued_once_and_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    """An erasure whose request crosses a bound between the two reads of a ClickHouse
    reconcile is in the open list and in the ledger's other list. Each of the two lines
    counts it, and it is named under the second. An applied run requeues it once and
    counts it in its `open_erasures` step; a dry run requeues none, and the run exits 0."""
    from server.erasure.store import pg_ledger

    point = _now()
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    user = {"id": "e2", "org": "org-a", "scope_type": "user_id", "scope_value": "u1"}
    requeued: list[str] = []

    async def both(since: datetime) -> list[dict[str, Any]]:
        return [{**user, "abandoned_at": None}]

    async def still_open(restored: str, since: datetime) -> list[dict[str, Any]]:
        return await pg_ledger.still_open(since)

    async def requeue(entry: Any, restored: str, at: datetime) -> None:
        requeued.append(entry["id"])

    monkeypatch.setattr(pg_ledger, "still_open", both)
    monkeypatch.setattr(pg_ledger, "past_recovery", both)
    monkeypatch.setattr(replay, "still_open", still_open)
    monkeypatch.setattr(replay, "requeue", requeue)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=apply, ch=_CH(), steps=steps))
    assert rc == 0
    assert (
        "  erasures still open: 1, 0 of them abandoned since the point, left to the recovery "
        "worker unless the restored ledger shows them ended\n"
        "  erasures requested before the days the recovery worker resumes: 1, 0 of them "
        "abandoned since the point, each to request again\n"
        "    erasure e2: org org-a, user_id u1\n"
    ) in capsys.readouterr().out
    assert requeued == (["e2"] if apply else [])
    if apply:
        (open_step,) = [step for step in steps if step.step == "open_erasures"]
        assert open_step.rows == 1


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("abandoned", [True, False])
def test_the_journal_replay_skips_the_erasure_a_clickhouse_reconcile_names_for_a_new_request(
    monkeypatch: pytest.MonkeyPatch, apply: bool, abandoned: bool
) -> None:
    """Under the Postgres authority after a ClickHouse restore, the journal holds the
    request record, with no receipt, of an erasure the reconcile names for a new request:
    one the ledger records as abandoned since the point, or one with no abandonment.
    The journal's replay skips the record of either, in a dry run and an apply alike: the
    one requeue of the run is the open erasure's, and the recovery target is met."""
    from server.cli import journal_replay
    from server.core import governance_journal
    from server.core import governance_journal_store as journal_store
    from server.erasure.store import pg_ledger
    from tests.fixtures.governance import (
        MemoryJournalStore,
        genesis_pending,
        journal_env,
        outbox_row,
    )

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(journal_replay, "_missing_rows", AsyncMock(return_value=[]))
    point = _now() - timedelta(hours=1)
    request = outbox_row(
        point + timedelta(minutes=30),
        body={"erasure_id": "e4", "scope_type": "user_id", "scope_value": "u1"},
        kind="erasure.request",
        record_id=governance_journal.erasure_record_id("e4"),
    )
    st = MemoryJournalStore()
    genesis = genesis_pending(
        journal_env(monkeypatch), coverage_start="2026-01-01T00:00:00.000000Z"
    )
    asyncio.run(st.append([genesis, journal_store.Pending.from_row({**request, "namespace": ""})]))
    requeued: list[str] = []

    async def past_recovery(since: datetime) -> list[dict[str, Any]]:
        named = {"id": "e4", "org": "acme", "scope_type": "user_id", "scope_value": "u1"}
        return [{**named, "abandoned_at": since if abandoned else None}]

    async def requeue(entry: Any, restored: str, at: datetime) -> None:
        requeued.append(str(entry["id"]))

    monkeypatch.setattr(pg_ledger, "past_recovery", past_recovery)
    monkeypatch.setattr(replay, "requeue", requeue)
    points = journal_replay.parse_points([point.isoformat()])
    report = journal_replay.new_report("clickhouse", points, apply=apply, store=st.kind)
    journal = journal_replay.JournalRun(points, report, st)
    run = cli_restore.reconcile(
        "clickhouse", point, apply=apply, ch=_CH(), steps=[], journal=journal
    )
    assert asyncio.run(run) == 0
    assert [(r.kind, r.status, r.detail) for r in report.restrictive] == [
        ("erasure.request", "skipped", "named by the reconcile for a new request")
    ]
    assert requeued == (["e2"] if apply else [])
    assert report.recovery_target_met


def test_a_postgres_reconcile_hands_the_journal_replay_no_erasure_to_request_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a Postgres restore the erasures ClickHouse records as abandoned since the
    point are printed for the operator's resume and not handed to the journal's replay
    as ones to request again; after a ClickHouse restore the ones the Postgres ledger
    names are, by their ids, beside the ledger's completed and open ones."""
    from server.cli import journal_replay
    from server.erasure.store import ledger, pg_ledger
    from tests.fixtures.governance import MemoryJournalStore

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(pg, "enabled", lambda: True)

    async def abandoned(since: datetime) -> list[dict[str, Any]]:
        return [{"id": "e4", "org": "org-a", "scope_type": "user_id", "scope_value": "u1"}]

    monkeypatch.setattr(ledger, "abandoned_since", abandoned)
    monkeypatch.setattr(pg_ledger, "past_recovery", abandoned)
    monkeypatch.setattr(journal_replay, "_missing_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(cli_restore, "_journal_ready", AsyncMock(return_value=0))
    monkeypatch.setattr(cli_restore, "_refusal", AsyncMock(return_value=""))
    # No Postgres here to count the instance transfers a Postgres restore ends.
    monkeypatch.setattr(cli_restore, "_transfers", AsyncMock(return_value=0))

    def handed(store: Any) -> tuple[list[str], list[str]]:
        seen: dict[str, Any] = {}

        async def replayed(restored: str, **k: Any) -> int:
            seen.update(k)
            return 0

        points = journal_replay.parse_points([_now().isoformat()])
        report = journal_replay.new_report(store, points, apply=False, store="bucket")
        journal = journal_replay.JournalRun(points, report, MemoryJournalStore(), replays=True)
        monkeypatch.setattr(journal, "replay", replayed)
        run = cli_restore.reconcile(store, _now(), apply=False, ch=_CH(), steps=[], journal=journal)
        assert asyncio.run(run) == 0
        return list(seen["from_ledger"]), list(seen["to_request_again"])

    assert handed("clickhouse") == (["e1", "e2"], ["e4"])
    assert handed("postgres") == (["e1", "e2"], [])


def test_a_dry_run_says_when_every_head_is_republished(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A point whose window starts before what the journal holds takes the heads path,
    and the plan says so."""
    from server.memory.app import restore_reconcile

    async def none(*a: Any) -> list[Any]:
        return []

    async def lacking(after: datetime) -> bool:
        return False

    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    monkeypatch.setattr(restore_reconcile, "covers", lacking)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=False, ch=_CH(), steps=[]))
    assert rc == 0
    assert "every head is republished too" in capsys.readouterr().out


def _timed_steps(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> None:
    """One entry for every step, each stub moving the clock by its own seconds."""
    from server.memory.app import restore_reconcile

    def taking(seconds: float, answer: Any) -> Any:
        async def stub(*a: Any, **k: Any) -> Any:
            clock.advance(seconds)
            return answer

        return stub

    monkeypatch.setattr(cli_restore.time, "monotonic", clock.monotonic)
    erasure = {"id": "e1", "org": "o", "scope_type": "user_id", "scope_value": "u"}
    monkeypatch.setattr(replay, "completed_since", taking(1, [erasure]))
    monkeypatch.setattr(replay, "still_open", taking(0, [{"id": "e2", "scope_type": "user_id"}]))
    redaction = {"memory_id": "m", "version": 1}
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", taking(0, [redaction]))
    monkeypatch.setattr(knowledge_reconcile, "hold", taking(2, 1))
    monkeypatch.setattr(
        knowledge_reconcile, "hold_documents_behind", taking(0, knowledge_reconcile.Behind(0, []))
    )
    monkeypatch.setattr(cli_restore, "_restore_private_sources", taking(3, None))
    monkeypatch.setattr(replay, "copy_refusals", taking(8, 12))
    monkeypatch.setattr(replay, "replay", taking(4, "completed"))
    monkeypatch.setattr(replay, "requeue", taking(5, None))
    monkeypatch.setattr(index_state, "request_restore_reset", taking(9, None))
    monkeypatch.setattr(
        restore_reconcile, "republish", taking(6, restore_backlog.Republished(2, 0))
    )
    monkeypatch.setattr(knowledge_reconcile, "publish_held", taking(1, 1))
    monkeypatch.setattr(restore_reconcile, "replay_redaction", taking(7, "redacted"))
    monkeypatch.setattr(leases, "forget_rows_after_restore", taking(0, None))
    monkeypatch.setattr(latch_boot, "reassert_after_restore", taking(0, False))
    monkeypatch.setattr(code_link_cursors, "rewind_after_restore", taking(0, 0))
    rebuilt = thread_rebuild.Rebuilt(4, "loom.conversation_threads: rebuilt from 4 heads")
    monkeypatch.setattr(thread_rebuild, "rebuild", taking(2, rebuilt))
    monkeypatch.setattr(state_restore, "reconcile", taking(1, state_restore.Reconciled(sent=3)))
    monkeypatch.setattr(offload_restore, "reconcile", taking(0, offload_restore.Reconciled()))
    # The shared copies are not in Postgres yet: their step does not run.
    monkeypatch.setattr(restore_reconcile, "shared_heads_follow", taking(0, False))
    from server.memory.app import records_boot

    monkeypatch.setattr(records_boot, "reconcile_after_restore", taking(8, (2, 1)))


def test_a_reconcile_ends_with_each_steps_seconds_and_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A restore drill reads Loom's part of the recovery time from these lines."""
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=steps))
    assert rc == 0
    assert capsys.readouterr().out.split("step times:\n")[1].splitlines() == [
        "  list: 1.000 s, rows: 3",
        "  code_repos_mirror: 0.000 s, rows: 0",
        "  namespaces_mirror: 0.000 s, rows: 0",
        "  access_heads: 0.000 s",
        # No rows: one knowledge head can be held twice.
        "  hold: 2.000 s",
        "  source_cleanup: 3.000 s",
        "  legal_holds: 0.000 s, rows: 0",
        "  erasures: 4.000 s, rows: 1",
        "  open_erasures: 5.000 s, rows: 1",
        "  index_reset: 9.000 s",
        "  republish: 6.000 s, rows: 2",
        "  publish: 1.000 s, rows: 1",
        "  records: 8.000 s, rows: 3",
        "  redactions: 7.000 s, rows: 1",
    ]
    for step in steps:
        assert datetime.fromisoformat(step.started) <= datetime.fromisoformat(step.ended)


def _outbox(
    monkeypatch: pytest.MonkeyPatch, *, refuse: str = "", into: str = "insert_ch"
) -> list[dict[str, Any]]:
    """A bucket journal store over an outbox, ClickHouse's unless `into` names Postgres's
    (`insert_pg`), that keeps every row it takes and refuses the rows of kind `refuse`."""
    from server.core.store import governance_outbox

    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    rows: list[dict[str, Any]] = []

    async def insert(batch: list[dict[str, Any]], **_: Any) -> None:
        if any(r["kind"] == refuse for r in batch):
            raise RuntimeError("outbox down")
        rows.extend(batch)

    monkeypatch.setattr(governance_outbox, into, insert)
    return rows


def _marks(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [json.loads(r["body"]) for r in rows if r["kind"] == "restore.reconciled"]


LISTED = {"erasures": 1, "open_erasures": 1, "redactions": 1}


def test_an_applied_reconcile_leaves_one_restore_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """The journal then shows the restore before the checkpoints the audit verifier seals
    again after the point, under the audit key's note over the run, its point and its end.
    A dry run leaves none."""
    from server.core import governance_journal
    from server.core.datetimes import iso_utc_ms
    from server.insights.domain import audit_chain as chain

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    rows = _outbox(monkeypatch)
    point = _now()
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=False, ch=_CH(), steps=[]))
    assert rc == 0 and rows == []
    began = datetime.now(UTC).replace(microsecond=0)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=True, ch=_CH(), steps=[]))
    assert rc == 0
    (mark,) = [r for r in rows if r["kind"] == "restore.reconciled"]
    assert mark["kind"] in governance_journal.EVIDENCE_KINDS
    assert (mark["effect"], mark["filed_on"], mark["org"], mark["actor"]) == (
        "restrictive",
        "deployment",
        "",
        replay.REPLAY_ACTOR,
    )
    body = json.loads(mark["body"])
    ended = datetime.fromisoformat(body["reconciled_at"])
    text = chain.mark_text(body["run_id"], chain.epoch(point), chain.epoch(ended))
    assert body == {
        "run_id": body["run_id"],
        "points": [["clickhouse", iso_utc_ms(point)]],
        "listed": LISTED,
        "failed": 0,
        "completed": True,
        "journal_head": None,  # no journal was read
        "reconciled_at": body["reconciled_at"],
        "note": f"{text}\n- ak-1\n",
        "key_id": "ak-1",
    }
    assert began <= ended <= datetime.now(UTC)
    assert mark["record_id"] == governance_journal.stable_record_id(
        "restore.reconciled", body["run_id"]
    )


RUN_AGAIN = "Run `loom reconcile --apply` again before starting the deployment"
ROTATION_FIRST = "signs only once the drainer, a worker of the deployment, records a rotation"


# Fails when the line names the cause by its class alone, which is the same for a journal
# store that did not answer and a key history that does not list the key, or offers both
# remedies: the operator could not tell a store outage from a key that needs a rotation.
@pytest.mark.parametrize(
    ("down", "cause", "remedy", "not_offered"),
    [
        (True, "could not be read: its store did not answer", RUN_AGAIN, ROTATION_FIRST),
        (False, "does not list the audit key ak-2 yet", ROTATION_FIRST, RUN_AGAIN),
    ],
)
def test_a_restore_record_the_audit_key_does_not_sign_is_written_unsigned(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _audit_key: Any,
    down: bool,
    cause: str,
    remedy: str,
    not_offered: str,
) -> None:
    """The run still records the restore, and its line says that verify-chain takes no
    window sealed again after it as restored, and why. A journal store that did not answer
    asks for a run again before the deployment starts: a later run's signed record excuses
    only what is sealed after it. A key the journal's history does not list signs only
    after the drainer records a rotation, so the windows sealed again before then read
    `journal_rewrite`."""
    from server.core import governance_journal_store as journal_store
    from server.insights.app import audit_signing
    from tests.fixtures.governance import MemoryJournalStore, genesis_pending, journal_env

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    rows = _outbox(monkeypatch)
    ring = journal_env(monkeypatch)
    store = MemoryJournalStore()
    asyncio.run(store.append([genesis_pending(ring)]))
    ring.add("ak-2")  # active now, and made after the genesis, which names ak-1 alone
    store.down = down
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: store)
    monkeypatch.setattr(audit_signing, "sign", _audit_key)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 0
    (mark,) = _marks(rows)
    assert (mark["note"], mark["key_id"]) == ("", "")
    err = capsys.readouterr().err
    said = "did not sign the restore's record (the governance journal's key history "
    assert said + cause in err
    assert remedy in err and not_offered not in err


@pytest.mark.parametrize(
    ("apply", "cleanup_fails", "read_only"),
    [(True, False, False), (True, True, False), (False, False, False), (True, False, True)],
)
def test_a_clickhouse_only_reconcile_leaves_its_restore_record_with_the_journal_head(
    monkeypatch: pytest.MonkeyPatch, apply: bool, cleanup_fails: bool, read_only: bool
) -> None:
    """With no Postgres authority the journal alone is replayed, and an applied run ends
    with the same record as one under the authority: the journal's erasures and
    redactions counted, and the journal head the run verified. A dry run leaves none, and
    neither does a drill that reads the journal read-only, whose record a drainer would
    append to the deployment's journal."""
    from server.cli import journal_replay
    from server.core import pg
    from tests.fixtures.governance import MemoryJournalStore

    monkeypatch.setattr(pg, "enabled", lambda: False)
    rows = _outbox(monkeypatch)

    async def cleanup(ch: Any, *, apply: bool, restored: Any, revoke: bool) -> None:
        if cleanup_fails:
            raise RuntimeError("provider unreachable")

    points = journal_replay.parse_points([_now().isoformat()])
    report = journal_replay.new_report("clickhouse", points, apply=apply, store="bucket")
    journal = journal_replay.JournalRun(points, report, MemoryJournalStore(), read_only=read_only)
    report.journal.last_record_seq = 41

    async def replayed(run: Any, *a: Any, **k: Any) -> int:
        run.tallied.update({"erasures": 2, "open_erasures": 1})
        return 0

    monkeypatch.setattr(cli_restore, "_restore_private_sources", cleanup)
    monkeypatch.setattr(cli_restore, "_journal_replay", replayed)
    monkeypatch.setattr(cli_restore, "_refusal", AsyncMock(return_value=""))
    monkeypatch.setattr(cli_restore, "_journal_ready", AsyncMock(return_value=0))
    run = cli_restore.reconcile(
        "clickhouse", _now(), apply=apply, ch=_CH(), steps=[], journal=journal
    )
    assert asyncio.run(run) == (1 if cleanup_fails else 0)
    if not apply or read_only:
        assert _marks(rows) == []
        return
    (mark,) = _marks(rows)
    assert mark["points"][0][0] == "clickhouse" and mark["journal_head"] == 41
    if cleanup_fails:
        assert (mark["listed"], mark["failed"], mark["completed"]) == (None, 0, False)
    else:
        listed = {"erasures": 2, "open_erasures": 1, "redactions": 0}
        assert (mark["listed"], mark["failed"], mark["completed"]) == (listed, 0, True)


@pytest.mark.parametrize(
    ("stop", "rc", "listed", "failed"),
    [
        ("erasure", 1, LISTED, 1),  # a replayed erasure did not complete
        ("registry", 2, LISTED, 0),  # refused after the mirror steps wrote
        ("hold", None, LISTED, 0),  # a step raised
        ("list", None, None, 0),  # raised before the run listed anything
    ],
)
def test_a_reconcile_that_stops_still_leaves_its_restore_record(
    monkeypatch: pytest.MonkeyPatch,
    _registry_read: list[bool],
    stop: str,
    rc: int | None,
    listed: dict[str, int] | None,
    failed: int,
) -> None:
    """Whatever ends an applied run past its refusals, the steps before it may have changed
    a store: its record counts what it listed and what failed, with `completed` false."""
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    rows = _outbox(monkeypatch)
    down = AsyncMock(side_effect=RuntimeError("down"))
    if stop == "erasure":
        monkeypatch.setattr(replay, "replay", AsyncMock(return_value="failed"))
    elif stop == "registry":
        _registry_read[0] = False
    elif stop == "hold":
        monkeypatch.setattr(knowledge_reconcile, "hold", down)
    else:
        monkeypatch.setattr(replay, "completed_since", down)
    run = cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[])
    if rc is None:
        with pytest.raises(RuntimeError, match="down"):
            asyncio.run(run)
    else:
        assert asyncio.run(run) == rc
    (mark,) = _marks(rows)
    assert (mark["listed"], mark["failed"], mark["completed"]) == (listed, failed, False)


@pytest.mark.parametrize(
    ("stop", "listed", "failed"),
    [
        ("originals", None, 0),  # the relink raised once the refusal checks passed
        ("leases", None, 0),
        ("source_states", None, 0),
        ("mirror", LISTED, 1),  # raised after a replayed erasure did not complete
    ],
)
def test_a_postgres_reconcile_whose_step_raises_leaves_its_restore_record(
    monkeypatch: pytest.MonkeyPatch, stop: str, listed: dict[str, int] | None, failed: int
) -> None:
    """Under the Postgres authority, as `loom reconcile` runs, the record goes through
    Postgres's outbox. A Postgres restore's own steps run before the run lists anything,
    and an erasure that did not complete is counted before the mirror step after it."""
    from server.core import pg, pg_mirrors
    from server.knowledge.app import originals_restore

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    rows = _outbox(monkeypatch, into="insert_pg")
    down = AsyncMock(side_effect=RuntimeError("down"))
    if stop == "originals":
        monkeypatch.setattr(settings, "document_s3_bucket", "originals")
        monkeypatch.setattr(originals_restore, "unnamed_in_bucket", AsyncMock(return_value=0))
        monkeypatch.setattr(originals_restore, "relink", down)
    elif stop == "leases":
        monkeypatch.setattr(leases, "forget_rows_after_restore", down)
    elif stop == "source_states":
        monkeypatch.setattr(source_states_boot, "copy_at_boot", down)
    else:
        monkeypatch.setattr(replay, "replay", AsyncMock(return_value="failed"))
        monkeypatch.setattr(pg_mirrors, "backlog", down)
    run = cli_restore.reconcile("postgres", _now(), apply=True, live=True, ch=_CH(), steps=[])
    with pytest.raises(RuntimeError, match="down"):
        asyncio.run(run)
    (mark,) = _marks(rows)
    assert mark["points"][0][0] == "postgres"
    assert (mark["listed"], mark["failed"], mark["completed"]) == (listed, failed, False)


@pytest.mark.parametrize("refusal", ["point", "originals"])
def test_an_applied_reconcile_refused_before_it_changes_anything_leaves_no_restore_record(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], refusal: str
) -> None:
    """A run refused before its first step, by its arguments or because the bucket walk
    would lose an original, changed no store: it exits 2 and hands the outbox nothing."""
    from server.core import pg
    from server.knowledge.app import originals_restore

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    if refusal == "point":
        rows = _outbox(monkeypatch)
        restored, point = "clickhouse", _now() + timedelta(hours=1)
    else:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        rows = _outbox(monkeypatch, into="insert_pg")
        monkeypatch.setattr(settings, "document_s3_bucket", "originals")
        monkeypatch.setattr(originals_restore, "unnamed_in_bucket", AsyncMock(return_value=2))
        restored, point = "postgres", _now()
    run = cli_restore.reconcile(restored, point, apply=True, live=True, ch=_CH(), steps=[])
    assert asyncio.run(run) == 2
    assert "loom reconcile: refused:" in capsys.readouterr().err
    assert rows == []


def test_a_refused_restore_record_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every step completed: the exit status is the record's alone."""
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    rows = _outbox(monkeypatch, refuse="restore.reconciled")
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 1 and _marks(rows) == []
    assert "governance outbox refused the restore's record" in capsys.readouterr().err


def test_a_step_time_keeps_its_width_on_a_whole_second(monkeypatch: pytest.MonkeyPatch) -> None:
    class WholeSecond(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> WholeSecond:
            return cls.fromtimestamp(0, tz)

    monkeypatch.setattr(cli_restore, "datetime", WholeSecond)
    assert cli_restore._utc_now() == "1970-01-01T00:00:00.000+00:00"


@pytest.mark.parametrize(
    "restored, apply, names",
    [
        (
            "postgres",
            True,
            [
                "leases",
                "source_states",
                "source_registry",
                "mirror_latch",
                "link_cursors",
                "list",
                "code_repos_mirror",
                "namespaces_mirror",
                "access_heads",
                "source_cleanup",
                "source_requests",
                "purged_heads",
                "refusals",
                "legal_holds",
                "erasures",
                "open_erasures",
                "index_reset",
                "label_removals",
                "records",
                "redactions",
                "documents_ahead",
            ],
        ),
        ("clickhouse", False, ["list", "source_cleanup", "legal_holds", "records"]),
        (
            "postgres",
            False,
            [
                "list",
                "documents_ahead",
                "source_cleanup",
                "source_requests",
                "purged_heads",
                "legal_holds",
                "records",
            ],
        ),
    ],
)
def test_each_step_that_runs_is_timed(
    monkeypatch: pytest.MonkeyPatch, restored: str, apply: bool, names: list[str]
) -> None:
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile(restored, _now(), apply=apply, ch=_CH(), steps=steps))
    assert rc == 0
    assert [step.step for step in steps] == names


@pytest.mark.parametrize(
    "restored, apply, ran",
    [("postgres", True, True), ("postgres", False, False), ("clickhouse", True, False)],
)
def test_only_an_applied_postgres_reconcile_sets_the_mirror_latch_again(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restored: str,
    apply: bool,
    ran: bool,
) -> None:
    """Fails when a Postgres restore that took back the latch leaves it absent beside a live
    mirror, or when a dry run or a ClickHouse restore writes it."""
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    reassert = AsyncMock(return_value=True)
    monkeypatch.setattr(latch_boot, "reassert_after_restore", reassert)
    ch = _CH()
    rc = asyncio.run(cli_restore.reconcile(restored, _now(), apply=apply, ch=ch, steps=[]))
    assert rc == 0
    assert reassert.await_args_list == ([((ch,),)] if ran else [])
    out = capsys.readouterr().out
    assert ("knowledge mirror latch: set, since a mirror's documents may remain" in out) is ran


def test_a_step_that_stops_the_run_is_still_timed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _timed_steps(monkeypatch, ManualClock(t=100.0))

    async def failing(ch: Any, *, apply: bool, restored: str, revoke: bool) -> None:
        raise ValueError("a stored value")

    monkeypatch.setattr(cli_restore, "_restore_private_sources", failing)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(
        cli_restore.reconcile("postgres", _now(), apply=True, live=True, ch=_CH(), steps=steps)
    )
    assert rc == 1
    assert [step.step for step in steps] == [
        "leases",
        "source_states",
        "source_registry",
        "mirror_latch",
        "link_cursors",
        "list",
        "code_repos_mirror",
        "namespaces_mirror",
        "access_heads",
        "source_cleanup",
    ]
    assert "  source_cleanup: 0.000 s" in capsys.readouterr().out


@pytest.mark.parametrize(
    "restored, apply, calls",
    [
        ("postgres", True, ["copy", "registry", ("listings", True), "replay"]),
        ("postgres", False, [("listings", False)]),
        ("clickhouse", True, ["replay"]),
        ("clickhouse", False, []),
    ],
)
def test_a_postgres_restore_copies_the_sync_states_before_any_replay(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restored: str,
    apply: bool,
    calls: list[Any],
) -> None:
    """After a Postgres restore the sync states and the registry are copied before an
    erasure runs again, and the sources changed past the point get a full listing; the dry
    run counts them, and a ClickHouse restore runs neither."""
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    seen: list[Any] = []

    async def copy(ch: Any) -> int:
        seen.append("copy")
        return 2

    async def registry(ch: Any, past_batches: Any) -> int:
        seen.append("registry")
        return 3

    async def listings(after: datetime, *, apply: bool, ch: Any) -> int:
        seen.append(("listings", apply))
        return 1

    async def replayed(*a: Any, **k: Any) -> str:
        seen.append("replay")
        return "completed"

    monkeypatch.setattr(source_states_boot, "copy_at_boot", copy)
    monkeypatch.setattr(sources_boot, "copy_after_restore", registry)
    monkeypatch.setattr(knowledge_reconcile, "request_full_listings", listings)
    monkeypatch.setattr(replay, "replay", replayed)
    rc = asyncio.run(
        cli_restore.reconcile(restored, _now(), apply=apply, live=False, ch=_CH(), steps=[])
    )
    assert rc == 0 and seen == calls
    out = capsys.readouterr().out
    if restored == "postgres" and not apply:
        assert "full listings to request: 1" in out


# The steps themselves, which `_restored_reads` stubs for every other case.
_request_full_listings = knowledge_reconcile.request_full_listings
_delete_purged_heads = knowledge_reconcile.delete_purged_heads
_hold = knowledge_reconcile.hold


def _source(name: str, source_id: str = "", **kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name=name,
        kind="gdrive",
        source_id=source_id or f"id-{name}",
        **kw,
    )


@pytest.mark.parametrize("apply", [True, False])
def test_a_full_listing_goes_to_each_native_or_assigned_source_still_registered(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """A worker's own source lists from its worker, and a source removed and added again
    since ClickHouse wrote the row is another source: neither gets the request."""
    from server.knowledge.app import sources as source_ops
    from server.knowledge.store import sources as source_store

    native = _source("drive")
    assigned = _source("notes", credential_mode="worker", worker_subject="svc")
    owned = _source("mine", credential_mode="worker", access="mirrored")
    again = _source("wiki")
    current = {s.name: s for s in (native, assigned, owned)}
    current["wiki"] = _source("wiki", source_id="id-new")
    asked: list[str] = []
    point = _now()

    async def changed(after: datetime, *, ch: Any) -> list[KnowledgeSource]:
        assert after == point
        return [native, assigned, owned, again]

    async def get_source(org: str, namespace: str, name: str, *, ch: Any) -> Any:
        return current[name]

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, *, ch: Any) -> AsyncIterator[None]:
        yield

    async def request(src: KnowledgeSource) -> None:
        asked.append(src.name)

    monkeypatch.setattr(source_store, "sources_changed_since", changed)
    monkeypatch.setattr(source_store, "get_source", get_source)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "request_full_turn", request)
    found = asyncio.run(_request_full_listings(point, apply=apply, ch=None))
    assert found == (2 if apply else 3)
    assert asked == (["drive", "notes"] if apply else [])


def _reconcile_json(monkeypatch: pytest.MonkeyPatch, *, apply: bool) -> int:
    """`loom reconcile --json` after a ClickHouse restore, on the stub steps and a
    governance journal that holds its genesis alone, covering changes from before the
    point."""
    from server.cli import hygiene, journal_replay
    from server.core import governance_journal_store, pg
    from tests.fixtures.governance import MemoryJournalStore, genesis_pending, journal_env

    async def no_rows(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(journal_replay, "_missing_rows", no_rows)
    journal = MemoryJournalStore()
    genesis = genesis_pending(
        journal_env(monkeypatch), coverage_start="2026-01-01T00:00:00.000000Z"
    )
    asyncio.run(journal.append([genesis]))
    monkeypatch.setattr(governance_journal_store, "open_store", lambda **_: journal)
    monkeypatch.setattr(hygiene, "_bucket_client_installed", lambda: True)
    monkeypatch.setattr(cli_restore, "run_connected", lambda go, org_free: asyncio.run(go(_CH())))
    args = argparse.Namespace(
        restored="clickhouse",
        point=[_now().isoformat()],
        dry_run=not apply,
        allow_live=False,
        json=True,
        report=None,
        journal_read_only=False,
    )
    return cli_restore._cmd_reconcile(args)


def test_json_prints_the_step_times_alone_on_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    assert _reconcile_json(monkeypatch, apply=False) == 0
    captured = capsys.readouterr()
    steps = json.loads(captured.out)["steps"]
    assert [(s["step"], s["seconds"], s["rows"]) for s in steps] == [
        ("journal_verify", 0.0, 0),
        ("journal_drain", 0.0, 0),
        ("journal_heads", 0.0, 0),
        ("list", 1.0, 3),
        ("source_cleanup", 3.0, None),
        ("legal_holds", 0.0, 0),
        ("records", 8.0, 3),
        ("journal_replay", 0.0, 0),
    ]
    assert all(s["started"] <= s["ended"] for s in steps)
    # The report goes to stderr.
    assert "restored: clickhouse" in captured.err and "step times:" in captured.err


def test_json_prints_the_step_times_before_a_step_that_raises(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed drill still reads the times of the steps that ran."""
    from server.memory.app import restore_reconcile

    _timed_steps(monkeypatch, ManualClock(t=100.0))

    async def failing(after: datetime, ch: Any) -> restore_backlog.Republished:
        raise RuntimeError("republication failed")

    monkeypatch.setattr(restore_reconcile, "republish", failing)
    with pytest.raises(RuntimeError):
        _reconcile_json(monkeypatch, apply=True)
    steps = json.loads(capsys.readouterr().out)["steps"]
    assert [s["step"] for s in steps] == [
        "journal_verify",
        "journal_drain",
        "journal_heads",
        "list",
        "code_repos_mirror",
        "namespaces_mirror",
        "access_heads",
        "hold",
        "source_cleanup",
        "legal_holds",
        "journal_replay",
        "erasures",
        "open_erasures",
        "index_reset",
    ]


@pytest.mark.parametrize(
    ("kind", "timed"),
    [("postgres", []), ("bucket", ["journal_verify", "journal_drain", "journal_heads"])],
)
def test_only_a_run_that_reads_the_journal_times_its_journal_steps(
    monkeypatch: pytest.MonkeyPatch, kind: Literal["bucket", "postgres"], timed: list[str]
) -> None:
    """A Postgres restore takes back the journal that Postgres holds and reads none of it:
    its step times show no verify, drain or head read that did not run. A bucket journal is
    read."""
    from server.cli import journal_replay
    from server.core import governance_journal
    from tests.fixtures.governance import MemoryJournalStore

    monkeypatch.setattr(governance_journal, "outbox_store", lambda: None)
    store = MemoryJournalStore()
    store.kind = kind
    points = journal_replay.parse_points([_now().isoformat()])
    report = journal_replay.new_report("postgres", points, apply=True, store=kind)
    journal = journal_replay.JournalRun(points, report, store)
    steps: list[cli_restore.StepTime] = []
    assert asyncio.run(cli_restore._journal_ready(journal, "postgres", True, _CH(), steps)) == 0
    assert [step.step for step in steps] == timed


def test_the_thread_projection_is_rebuilt_once_the_erasures_redactions_and_index_reset_completed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The thread rebuild and the message states run last. A rebuild after a failed erasure
    would copy a head it left back into the projection, so a failed erasure, redaction or
    index reset leaves both to the run again, and says so."""
    _timed_steps(monkeypatch, ManualClock(t=100.0))
    assert _reconcile_json(monkeypatch, apply=True) == 0
    steps = json.loads(capsys.readouterr().out)["steps"]
    assert [s["step"] for s in steps][-4:] == [
        "redactions",
        "context_offloads",
        "thread_projection",
        "conversation_states",
    ]
    assert (steps[-2]["rows"], steps[-1]["rows"]) == (4, 3)

    monkeypatch.setattr(replay, "replay", AsyncMock(return_value="failed"))
    assert _reconcile_json(monkeypatch, apply=True) == 1
    out, err = capsys.readouterr()
    names = [s["step"] for s in json.loads(out)["steps"]]
    assert "thread_projection" not in names and "conversation_states" not in names
    assert cli_restore.STATES_SKIPPED in err


@pytest.mark.parametrize("postgres", [True, False])
def test_a_failed_step_before_the_state_step_names_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], postgres: bool
) -> None:
    """Under `--allow-live` the thread rebuild does not run, and after a failed erasure
    neither conversation step does; either way a line says the message states were not
    reconciled. ClickHouse-only has neither step."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(state_restore, "reconcile", AsyncMock(side_effect=AssertionError))
    since = _now()
    run = cli_restore._conversations
    rc = asyncio.run(run(_CH(), "postgres", since, failed=0, live=True, steps=[]))
    out, err = capsys.readouterr()
    assert rc == (1 if postgres else 0)
    assert (cli_restore.THREADS_NOT_REBUILT_LIVE in err) is postgres
    assert (cli_restore.STATES_SKIPPED in out) is postgres
    rc = asyncio.run(run(_CH(), "postgres", since, failed=1, live=False, steps=[]))
    assert rc == 1 and (cli_restore.STATES_SKIPPED in capsys.readouterr().out) is postgres


def test_a_failed_entry_prints_its_type_and_code_never_its_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from server.core.errors import ValidationError

    async def failing() -> None:
        raise ValidationError("a stored value: secret-marker", code="SOURCE_WORKER_OWNED")

    assert asyncio.run(cli_restore._run_entry(failing())) == "failed"
    err = capsys.readouterr().err
    assert "ValidationError" in err and "SOURCE_WORKER_OWNED" in err
    assert "secret-marker" not in err


# A worker row that names an owner and a connection no account row can match.
_UNVERIFIABLE = [{"org": "o", "connection_id": "secret-marker", "unreadable": 2}]


@pytest.mark.parametrize("history", ["unverifiable", "unread"])
@pytest.mark.parametrize("apply", [False, True])
def test_worker_source_history_refuses_before_anything_is_held(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    apply: bool,
    history: str,
) -> None:
    """After a ClickHouse restore a worker row no account can vouch for refuses, and so
    does an inventory read that fails, on one line that quotes no stored value."""
    from server.memory.app import restore_reconcile

    async def forbidden(*a: Any, **k: Any) -> Any:
        raise AssertionError("the reconcile went on past its refusal")

    monkeypatch.setattr(replay, "completed_since", forbidden)
    monkeypatch.setattr(restore_reconcile, "republish", forbidden)
    monkeypatch.setattr(cli_restore, "_restore_private_sources", forbidden)
    ch = _CH(worker_rows=_UNVERIFIABLE)
    ch.unread = history == "unread"
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=apply, ch=ch, steps=[]))
    assert rc == 2
    err = capsys.readouterr().err
    assert "secret-marker" not in err and len(err.splitlines()) == 1
    if history == "unread":
        assert "source worker history could not be verified" in err
    else:
        assert "2 source worker rows name no owner or no worker account" in err


def test_a_postgres_restore_does_not_read_the_registry_for_a_refusal() -> None:
    """The ClickHouse registry is live after a Postgres restore: a row that refuses a
    ClickHouse restore, and a registry that cannot be read, refuse nothing."""
    ch = _CH(worker_rows=_UNVERIFIABLE)
    ch.unread = True
    assert asyncio.run(cli_restore._refusal("postgres", _now(), live=True, ch=ch)) == ""


def test_a_deployment_whose_worker_rows_are_all_assignments_reconciles(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An assignment names no owner, so no owner's deletion can have removed it: the
    inventory leaves it out and the reconcile goes on to its listing."""
    from server.memory.app import restore_reconcile

    async def none(*a: Any) -> list[Any]:
        return []

    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=False, ch=_CH(), steps=[]))
    assert rc == 0
    assert "erasures completed since, to run again: 0" in capsys.readouterr().out


def test_an_unread_account_table_refuses_a_clickhouse_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres is the record of which accounts are gone: unread, nothing is verified."""
    from server.knowledge.store import pg_mcp_worker_enrollment as worker_accounts

    async def unread(org: str, connections: Any) -> list[str]:
        raise ConnectionError("postgres unreachable: secret-marker")

    monkeypatch.setattr(worker_accounts, "absent_accounts", unread)
    named = [{"org": "o", "connection_id": "8f14e45f-ceea-467f-a0e6-2b1f3c9d0a11", "unreadable": 0}]
    why = asyncio.run(
        cli_restore._refusal("clickhouse", _now(), live=False, ch=_CH(worker_rows=named))
    )
    assert why == "source worker history could not be verified"


def test_an_unread_account_table_refuses_a_postgres_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owners whose rows a deletion removed are read from Postgres: unread, nothing
    says whose rows to delete again, and the refusal carries no part of the failure."""
    from server.knowledge.store import pg_mcp_worker_enrollment as worker_accounts

    async def unread() -> list[tuple[str, str]]:
        raise ConnectionError("postgres unreachable: secret-marker")

    monkeypatch.setattr(worker_accounts, "owner_identities", unread)
    why = asyncio.run(cli_restore._refusal("postgres", _now(), live=True, ch=_CH()))
    assert why == "source worker history could not be verified"


@pytest.mark.parametrize("raised", ["refusal", "store", "unavailable"])
def test_a_dry_run_reports_a_private_source_failure_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raised: str
) -> None:
    from server.knowledge.app import connected_restore
    from server.memory.app import restore_reconcile

    async def none(*a: Any) -> list[Any]:
        return []

    async def failing(ch: Any, *, apply: bool, restored: str, revoke: bool) -> None:
        assert not apply and restored == "clickhouse"
        if raised == "refusal":
            # Connected restore's own refusal when a worker ran recently.
            raise RestoreRefused(await connected_restore.offline_refusal(_CH(live=1)))
        if raised == "unavailable":
            from server.knowledge.app.connected_accounts import unavailable

            raise unavailable()
        raise ValueError("a stored value: secret-marker")

    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    monkeypatch.setattr(knowledge_reconcile, "dataset_sources_lost", none)
    monkeypatch.setattr(cli_restore, "_restore_private_sources", failing)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=False, ch=_CH(), steps=[]))
    err = capsys.readouterr().err
    assert rc == 1
    if raised == "refusal":
        assert "check failed: a worker reported a recent pass" in err
    elif raised == "unavailable":
        assert "ValidationError" in err and "CONNECTION_UNAVAILABLE" in err
    else:
        # Any other error prints its type only: its message can quote a stored value.
        assert "ValueError" in err and "secret-marker" not in err


@pytest.mark.parametrize("raised", ["refusal", "store"])
def test_apply_reports_a_private_source_failure_and_holds_publication(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raised: str
) -> None:
    from server.knowledge.app import connected_restore
    from server.memory.app import restore_reconcile

    async def none(*a: Any, **k: Any) -> list[Any]:
        return []

    async def zero(*a: Any, **k: Any) -> int:
        return 0

    async def failing(ch: Any, *, apply: bool, restored: str, revoke: bool) -> None:
        assert apply and restored == "clickhouse"
        if raised == "refusal":
            raise RestoreRefused(await connected_restore.offline_refusal(_CH(live=1)))
        raise ValueError("a stored value: secret-marker")

    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    monkeypatch.setattr(knowledge_reconcile, "hold", zero)
    monkeypatch.setattr(cli_restore, "_restore_private_sources", failing)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    err = capsys.readouterr().err
    assert rc == 1 and "publication remains held" in err
    if raised == "refusal":
        assert "cleanup failed: a worker reported a recent pass" in err
    else:
        assert "cleanup failed: ValueError" in err and "secret-marker" not in err


def test_the_ledger_row_is_written_before_the_clickhouse_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from server.erasure.store import pg_ledger

    order: list[str] = []

    async def record(row: Any) -> None:
        order.append("ledger")

    async def checkpoint(**kw: Any) -> None:
        order.append("checkpoint")

    async def emit(**kw: Any) -> None:
        return None

    async def verify() -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "verify_deployment", verify)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(saga, "checkpoint", checkpoint)
    monkeypatch.setattr(saga.audit, "emit", emit)
    asyncio.run(
        saga.begin_erasure(
            ErasureRequestInput(org="o", scope_type="user_id", scope_value="u", requester="r")
        )
    )
    assert order == ["ledger", "checkpoint"]


def _open(steps: list[str]) -> dict[str, Any]:
    return {
        "org": "o",
        "id": "00000000-0000-0000-0000-000000000001",
        "scope_type": "user_id",
        "scope_value": "u",
        "requested_at": datetime(2026, 1, 1),
        "steps_completed": steps,
        "attempts": 2,
    }


@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_a_requeued_erasure_reopens_what_the_restore_undid(
    monkeypatch: pytest.MonkeyPatch, restored: str
) -> None:
    from server.erasure.store import pg_ledger

    written: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        written.append(kw)

    async def record(row: Any) -> None:
        return None

    async def marked(org: str, erasure_id: str) -> set[str]:
        return {"pg_memory.delete"}  # committed before the point: the copy has it

    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", marked)
    done = ["pg_memory.delete", "pg_knowledge.delete", "idempotency.delete", "memory.tombstone"]
    asyncio.run(replay.requeue(_open(done), restored, _now()))
    (ck,) = written
    assert ck["status"] == "in_progress"
    # The resumed saga's rows name the worker, which a later reconcile does not trust.
    assert ck["row"]["actor"] == "erasure-recovery-worker"
    if restored == "clickhouse":
        assert ck["steps_completed"] == []  # ClickHouse lost them all: every step again
    else:
        # The restore undid the Postgres steps that committed after the point and the
        # replay answers' Postgres copy; the one the restored copy records stays done.
        assert ck["steps_completed"] == ["memory.tombstone", "pg_memory.delete"]
        assert ck["row"]["attempts"] == 2


@pytest.mark.parametrize("kept", [set(), {"pg_memory.delete"}])
def test_a_postgres_restore_requeue_reruns_both_captures(
    monkeypatch: pytest.MonkeyPatch, kept: set[str]
) -> None:
    """The restore may have undone refusal rows a capture recorded after its point while
    ClickHouse's checkpoint still lists the capture, so both captures run again, whether
    or not `pg_memory.delete` does."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    written: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        written.append(kw)

    async def record(row: Any) -> None:
        return None

    async def marked(org: str, erasure_id: str) -> set[str]:
        return kept

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", marked)
    done = ["memory.refusals", "pg_memory.delete", "memory.refusals.delivered"]
    asyncio.run(replay.requeue(_open(done), "postgres", _now()))
    (ck,) = written
    assert ck["steps_completed"] == sorted(kept)


def test_each_restore_replays_its_own_half_of_a_users_access_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres a user's grants, groups and tree rows and the registry's personal and
    collection rows are heads and the invitations a Postgres table, each erased by a
    Postgres step that marks itself, then a ClickHouse step for the rows the heads' copies
    left frozen. A restore replays only its own store's half: run over the other store,
    which holds what the user was given or made after the erasure, a step would revoke,
    retire or close it. A requeue after a Postgres restore reopens the Postgres halves the
    restored ledger row does not mark."""
    from server.erasure.store import pg_ledger

    names = [n for n, _ in USER_STEPS]
    on_postgres = _names(replay._replayed("user_id", "postgres"))
    on_clickhouse = _names(replay._replayed("user_id", "clickhouse"))
    for postgres, clickhouse in {**_ACCESS, **_ALIASES, **_PRINCIPALS}.items():
        # Ahead of its ClickHouse step, with only Postgres steps between the two.
        ahead, behind = names.index(postgres), names.index(clickhouse)
        assert ahead < behind and set(names[ahead:behind]) <= PG_ONLY_STEPS
        assert postgres in PG_ONLY_STEPS
        assert postgres in on_postgres and clickhouse not in on_postgres
        assert clickhouse in on_clickhouse and postgres not in on_clickhouse
    # The maker's grants are revoked before the invitations are rewritten.
    assert names.index("pg_grants.revoke") + 1 == names.index("pg_invites.forget_maker")

    written: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        written.append(kw)

    async def record(row: Any) -> None:
        return None

    async def marked(org: str, erasure_id: str) -> set[str]:
        return {"pg_grants.revoke"}

    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", marked)
    done = ["memory.tombstone", *_ACCESS, *_ACCESS.values()]
    asyncio.run(replay.requeue(_open(done), "postgres", _now()))
    (ck,) = written
    # The marked step and the ClickHouse steps stay done; the invitations' step, which the
    # restored row does not mark, is left for the resume with the other three.
    assert ck["steps_completed"] == sorted(
        {"memory.tombstone", "pg_grants.revoke", *_ACCESS.values()}
    )


def test_a_postgres_restore_replays_the_opt_out_adder_step_of_a_user_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user erasure's `namespaces.forget_optout_adder` rewrites the registry row that
    holds a namespace's attribution opt-out list: under Postgres the head, which a Postgres
    restore puts back. The replay after one runs the step and a requeue reopens it. A saga
    of either authority runs the step and it marks nothing in the ledger row, so it is not
    one of the Postgres authority's own, and the replay after a ClickHouse restore runs it
    with every step but each authority's own."""
    from server.core import pg
    from server.erasure.app.saga_steps import authority_steps
    from server.erasure.store import pg_ledger

    step = "namespaces.forget_optout_adder"
    assert step in _names(USER_STEPS) and step not in _names(NAMESPACE_STEPS)
    assert step in _names(replay._replayed("user_id", "postgres"))
    on_clickhouse = _names(replay._replayed("user_id", "clickhouse"))
    assert on_clickhouse == _names(USER_STEPS) - PG_AUTHORITY_STEPS - CH_AUTHORITY_STEPS
    assert step in on_clickhouse
    assert step not in PG_AUTHORITY_STEPS
    for postgres in (False, True):
        monkeypatch.setattr(pg, "enabled", lambda postgres=postgres: postgres)
        assert step in _names(authority_steps(USER_STEPS))

    written: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        written.append(kw)

    async def record(row: Any) -> None:
        return None

    async def none_marked(org: str, erasure_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", none_marked)
    asyncio.run(replay.requeue(_open(["memory.tombstone", step]), "postgres", _now()))
    (ck,) = written
    assert ck["steps_completed"] == ["memory.tombstone"]


def _postgres_replay(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    """A Postgres replay of a user erasure over fake steps that record their names in
    `order`, with the ledger's writes recorded there too and no step marked. The name
    rewrite the replay ends with finds no name and records nothing."""
    from server.erasure.store import pg_ledger

    async def record(row: Any) -> None:
        order.append("record")

    async def complete(org: str, erasure_id: str, at: datetime) -> None:
        order.append("complete")

    async def none_marked(org: str, erasure_id: str) -> set[str]:
        return set()

    async def no_names(org: str, user_id: str, **bound: Any) -> int:
        return 0

    _steps(monkeypatch, order)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", none_marked)
    monkeypatch.setattr(pg_ledger, "complete", complete)
    monkeypatch.setattr(replay, "_scrub_restored_names", no_names)


def test_a_postgres_replay_does_not_fail_on_a_registry_row_no_sender_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opt-out adder step writes a registry row whole, a write that answers once a
    sender landed the row's mirror delivery. A reconcile of a stopped deployment runs
    beside no sender: the wait is left until every step ran, and one that runs out fails
    nothing, so the steps after the write run and the ledger row is completed."""
    from server.core import pg_lease, pg_mirrors, pg_registry
    from server.erasure.app import saga_steps

    order: list[str] = []
    step = "namespaces.forget_optout_adder"

    async def never_landed(org: str, seqs: Any) -> None:
        order.append(f"wait:{org}:{list(seqs)}")
        raise pg_lease.PublicationPending()

    async def rewrite(org: str, user_id: str) -> int:
        order.append(step)
        await pg_registry.land({org: [7]})
        return 1

    _postgres_replay(monkeypatch, order)
    steps = tuple((n, rewrite if n == step else run) for n, run in saga_steps.USER_STEPS)
    monkeypatch.setattr(saga_steps, "USER_STEPS", steps)
    monkeypatch.setattr(pg_mirrors, "landed", never_landed)
    assert asyncio.run(replay.replay(_completed(), "postgres", _now())) == "completed"
    ran = [n for n, _ in replay._replayed("user_id", "postgres")]
    assert order == ["record", "bump", *ran, "wait:o:[7]", "complete"]
    assert ran.index(step) < len(ran) - 1  # a later step shows the wait did not stop them


def test_a_postgres_replay_fails_on_a_pending_publication_a_step_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the wait for the mirror deliveries, after every step ran, may run out: the same
    error raised by a step fails the replay under the step's name, and the ledger row
    stays open."""
    from server.core import pg_lease
    from server.erasure.app import saga_steps

    order: list[str] = []
    step = "namespaces.forget_optout_adder"

    async def pending(org: str, user_id: str) -> int:
        raise pg_lease.PublicationPending()

    _postgres_replay(monkeypatch, order)
    steps = tuple((n, pending if n == step else run) for n, run in saga_steps.USER_STEPS)
    monkeypatch.setattr(saga_steps, "USER_STEPS", steps)
    with pytest.raises(saga_steps.ErasureStepError) as e:
        asyncio.run(replay.replay(_completed(), "postgres", _now()))
    assert e.value.step == step and "complete" not in order


@pytest.mark.parametrize("restored", ["postgres", "clickhouse"])
def test_a_replay_names_the_second_its_erasure_completed_in_to_its_steps(
    monkeypatch: pytest.MonkeyPatch, restored: Any
) -> None:
    """An erasure covers what its user wrote by its completion. A replay after either
    restore names that second to its steps, so the opt-out adder step leaves an entry the
    user added in a later second; outside a replay no completion is named."""
    from server.erasure.app import saga_steps
    from server.erasure.store import mutations

    order: list[str] = []
    step = "namespaces.forget_optout_adder"
    named: list[datetime | None] = []

    async def bounded(org: str, user_id: str) -> int:
        named.append(mutations.completed())
        return 0

    async def none(**kw: Any) -> None:
        return None

    _postgres_replay(monkeypatch, order)
    steps = tuple((n, bounded if n == step else run) for n, run in saga_steps.USER_STEPS)
    monkeypatch.setattr(saga_steps, "USER_STEPS", steps)
    monkeypatch.setattr(replay, "checkpoint", none)
    monkeypatch.setattr(replay.audit, "emit", none)
    entry = _completed(completed_at=datetime(2026, 1, 2, 3, 4, 5))
    assert asyncio.run(replay.replay(entry, restored, _now())) == "completed"
    assert named == [datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)]
    assert mutations.completed() is None


def test_a_clickhouse_replay_under_postgres_sends_postgres_nothing_for_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The access steps a ClickHouse restore replays send their statements to ClickHouse
    alone, which the restore rolled back: the frozen grant rows naming the user as subject
    or issuer, the frozen groups listing them and the frozen tree rows naming them are
    counted there, and no Postgres statement is sent, so no grant, invitation, group,
    personal collection or collection owner written after the erasure is touched."""
    from server.core import ch, pg
    from server.erasure.app import saga_steps
    from server.identity.app import invites

    real = dict(USER_STEPS)
    order: list[str] = []
    _steps(monkeypatch, order)
    monkeypatch.setattr(
        saga_steps,
        "USER_STEPS",
        tuple((n, real[n] if n in _ACCESS.values() else s) for n, s in saga_steps.USER_STEPS),
    )

    @contextlib.asynccontextmanager
    async def claim(*a: Any) -> AsyncIterator[None]:
        yield

    async def forget_maker(org: str, maker: str) -> int:
        raise AssertionError("a ClickHouse replay rewrote the invitations Postgres holds")

    def no_postgres(*a: Any, **k: Any) -> Any:
        raise AssertionError("a ClickHouse replay sent Postgres a statement")

    class _Restored:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def query_one(self, sql: str, params: Any = None) -> dict[str, int]:
            self.sent.append(" ".join(sql.split()))
            return {"n": 0}

        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            self.sent.append(" ".join(sql.split()))
            return []

    async def none(**kw: Any) -> None:
        return None

    restored = _Restored()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "connection", no_postgres)
    monkeypatch.setattr(pg, "dedicated", no_postgres)
    monkeypatch.setattr(ch, "get_client", lambda: restored)
    monkeypatch.setattr(saga_steps, "account_change", claim)
    monkeypatch.setattr(saga_steps, "collections_change", claim)
    monkeypatch.setattr(invites, "forget_maker", forget_maker)
    monkeypatch.setattr(replay, "checkpoint", none)
    monkeypatch.setattr(replay.audit, "emit", none)
    assert asyncio.run(replay.replay(_completed(), "clickhouse", _now())) == "completed"
    grants, groups, tree = restored.sent
    assert "FROM loom.namespace_grants" in grants
    assert grants.endswith("AND (subject = {p:String} OR granted_by = {p:String})")
    assert "FROM loom.principal_groups" in groups and groups.endswith("has(members, {p:String})")
    assert "FROM loom.collections" in tree and tree.endswith("AND owner = {p:String}")


def test_the_failover_check_counts_the_access_heads_left_to_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a promoted node an access step the ledger row does not mark would change the grant,
    invitation, group, registry and tree rows naming the user, those committed after the erasure among
    them, and the verifier step the attestations made since: the later-writes count asks for
    them."""
    from server.erasure.store import pg_ledger, steps_pg

    asked: list[set[str]] = []

    async def marked(org: str, erasure_id: str) -> set[str]:
        return set(PG_ONLY_STEPS) - {*_ACCESS, *_ALIASES, *_PRINCIPALS}

    async def written_after(*args: Any, **kw: Any) -> int:
        asked.append(args[-1])
        assert kw == {"spellings": ["u", "u@example.com"]}
        return 1

    async def census_spellings(org: str, scope_type: str, value: str) -> list[str]:
        return [value, f"{value}@example.com"]

    monkeypatch.setattr(pg_ledger, "pg_steps", marked)
    monkeypatch.setattr(steps_pg, "pg_written_after", written_after)
    # The alias step finds the rows by the user's spellings.
    monkeypatch.setattr(replay, "census_spellings", census_spellings)
    entry = {**_completed(), "completed_at": _now()}
    assert asyncio.run(replay._written_after(entry)) == 1
    assert asked == [{*_ACCESS, *_ALIASES, *_PRINCIPALS}]


def _steps(monkeypatch: pytest.MonkeyPatch, order: list[str], fail: bool = False) -> None:
    """Fake saga steps that record their name, or fail."""
    from server.core import namespace_write_marks
    from server.erasure.app import saga_steps

    def step(name: str) -> Any:
        # A replay bounds a user's name rewrite by a keyword.
        async def run(org: str, scope: Any, **bound: Any) -> int:
            order.append(name)
            if fail:
                raise RuntimeError("a mutation timed out")
            return 0

        return run

    async def bump(*a: Any) -> None:
        order.append("bump")

    for steps in ("USER_STEPS", "NAMESPACE_STEPS"):
        fakes = tuple((n, step(n)) for n, _ in getattr(saga_steps, steps))
        monkeypatch.setattr(saga_steps, steps, fakes)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)


def _completed(**kw: Any) -> dict[str, Any]:
    return {**_open([]), "completed_at": datetime(2026, 1, 2), **kw}


# The filter a Postgres replay's read of the user's held documents answers.
_HELD = DocFilter(
    mode="exclude", docs=(("legal", "doc://held"),), namespaces=("legal",), by_address=True
)


def _postgres_replay_of(
    monkeypatch: pytest.MonkeyPatch,
    *,
    marked: set[str] | None = None,
    fail: str = "",
    **entry: Any,
) -> tuple[list[str], list[tuple[Any, ...]], Any]:
    """A completed erasure replayed after a Postgres restore, over fake saga steps and a
    restored ledger row that marks `marked`: the order of what ran, each rewrite of the
    Postgres heads and owed rows it made (org, spellings, bound, saga and step,
    legal-hold filter), and the replay's status or the error it raised. `fail` names
    what fails: the `rewrite`, or the read of the `holds`. A name rewrite sent to
    ClickHouse fails the replay."""
    from server.erasure.app import saga_steps
    from server.erasure.app.saga_steps import ErasureStepError
    from server.erasure.store import mutations, pg_ledger, steps_living_documents, steps_pg
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    order: list[str] = []
    rewrites: list[tuple[Any, ...]] = []

    async def session_step(org: str, namespace: str, session_id: str) -> int:
        return 0

    async def speaker_steps(
        org: str, erasure_id: str, scope: str, row: Any, steps: Any, *, discover: bool
    ) -> None:
        order.extend(name for name, _ in steps)

    async def record(row: Any) -> None:
        order.append("record")

    async def complete(org: str, erasure_id: str, at: datetime) -> None:
        order.append(f"complete:{at.isoformat()}")

    async def no_checkpoint(**kw: Any) -> None:
        raise AssertionError("a Postgres replay wrote a ClickHouse checkpoint")

    async def no_audit(**kw: Any) -> None:
        raise AssertionError("ClickHouse's audit trail already holds the erasure")

    async def restored_marks(org: str, erasure_id: str) -> set[str]:
        return set(marked or ())

    async def spellings(org: str, user_id: str) -> list[str]:
        return [user_id, "u@x"]

    async def held(
        org: str,
        scope_type: str,
        scope: Any,
        *,
        erasure_id: str,
        spellings: Any = None,
        names_before: datetime | None = None,
    ) -> DocFilter:
        # The wait rows that name the heads to keep are this erasure's.
        assert erasure_id == _open([])["id"]
        if spellings is None:  # a document step's own read, before its statements
            # A delete step keeps the held documents the erasure waits on alone.
            assert names_before is None
            return _HELD
        # The name rewrite also keeps the held documents ClickHouse still names the
        # user on before its own bound, the second after the erasure completed.
        completed = _completed(**entry)["completed_at"].replace(microsecond=0)
        assert names_before == completed + timedelta(seconds=1)
        # Under the user id alone the read misses a held document that names the user
        # under another spelling, and the rewrite takes its name.
        assert list(spellings) == [scope, "u@x"]
        order.append("holds")
        if fail == "holds":
            raise HoldsUnreadable("ValueError")
        return _HELD

    async def rewrite(org: str, spellings: Any, *, before: datetime | None = None) -> Any:
        order.append("names")
        where = (mutations.current_saga(), mutations.current_doc_filter())
        rewrites.append((org, list(spellings), before, *where))
        if fail == "rewrite":
            raise RuntimeError("the heads could not be locked")
        return steps_pg.ScrubbedHeads(0, [])

    async def no_versions(*_a: Any, **_k: Any) -> int:
        raise AssertionError("a Postgres replay sent ClickHouse a name rewrite")

    _steps(monkeypatch, order)
    session = tuple((n, session_step) for n, _ in saga_steps.SESSION_STEPS)
    monkeypatch.setattr(saga_steps, "SESSION_STEPS", session)
    monkeypatch.setattr(replay.speaker_saga, "replay_steps", speaker_steps)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", restored_marks)
    monkeypatch.setattr(pg_ledger, "complete", complete)
    monkeypatch.setattr(replay, "checkpoint", no_checkpoint)
    monkeypatch.setattr(replay.audit, "emit", no_audit)
    monkeypatch.setattr(replay, "folded_spellings", spellings)
    monkeypatch.setattr(replay, "held_by_address", held)
    monkeypatch.setattr(steps_pg, "scrub_pg_document_people", rewrite)
    monkeypatch.setattr(steps_living_documents, "scrub_document_people", no_versions)
    try:
        outcome: Any = asyncio.run(replay.replay(_completed(**entry), "postgres", _now()))
    except ErasureStepError as e:
        outcome = e
    return order, rewrites, outcome


def test_a_postgres_replay_runs_the_postgres_steps_then_the_name_rewrite_then_completes_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user erasure's replay after a Postgres restore completes its row
    without the Postgres side of the name rewrite, runs it before a Postgres step or
    outside the erasure's saga and the step's name, bounds it by another time than the
    second after the one the erasure completed in (a ledger row copied from ClickHouse
    keeps whole seconds), reads the user's held documents more than once, or rewrites
    under another filter than the one that read answered."""
    completed_at = datetime(2026, 1, 2, 0, 0, 0, 700_000)
    order, rewrites, status = _postgres_replay_of(monkeypatch, completed_at=completed_at)
    assert status == "completed"
    # Recorded open, the steps, then completed at the time ClickHouse records.
    assert order[:2] == ["record", "bump"] and order[-1] == f"complete:{completed_at.isoformat()}"
    assert set(order[2:-3]) == replay.PG_STEPS & _names(USER_STEPS)
    assert order[-3:-1] == ["holds", "names"]
    saga = (_open([])["id"], "document_people.scrub")
    assert rewrites == [("o", ["u", "u@x"], datetime(2026, 1, 2, 0, 0, 1), saga, _HELD)]


@pytest.mark.parametrize(
    "scope_type, scope_value, steps",
    [
        ("namespace", "n", NAMESPACE_STEPS),
        ("session", '{"namespace":"n","session_id":"s"}', None),
        ("speaker", "", None),  # its stored scope is built below
    ],
)
def test_a_postgres_replay_of_no_user_runs_no_name_rewrite(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, steps: Any
) -> None:
    """A namespace's documents are erased whole, a session holds none and a speaker
    erasure rewrites a person's words, not a user's name: only a user erasure rewrites a
    name on other writers' documents, and only it reads the user's held documents."""
    if scope_type == "speaker":
        from tests.unit import speaker_world

        scope_value = speaker_world.stored(speaker_world.request(), org="o")
    order, rewrites, status = _postgres_replay_of(
        monkeypatch, scope_type=scope_type, scope_value=scope_value
    )
    assert status == "completed" and rewrites == []
    assert not {"holds", "names", "document_people.scrub"} & set(order)
    if steps is not None:
        assert set(order[1:-1]) == replay.PG_STEPS & _names(steps)
    if scope_type == "speaker":
        # The speaker saga's runner got the Postgres steps of that saga alone.
        assert order[1:-1] and set(order[1:-1]) <= speaker_saga.SPEAKER_PG_STEPS


def test_a_postgres_replay_runs_the_name_rewrite_whatever_the_restored_row_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a restored ledger row that marks every Postgres step keeps the name
    rewrite from running: the rewrite deletes nothing a later write made, and no mark
    records it."""
    order, rewrites, status = _postgres_replay_of(monkeypatch, marked=set(PG_ONLY_STEPS))
    assert status == "completed"
    ran = [n for n in order if n not in ("record", "bump")]
    # The opt-out adder's step and the replay answers' are mixed ones no mark records
    # either.
    assert ran == [
        "namespaces.forget_optout_adder",
        "idempotency.delete",
        "holds",
        "names",
        "complete:2026-01-02T00:00:00",
    ]
    assert len(rewrites) == 1


@pytest.mark.parametrize("fail", ["rewrite", "holds"])
def test_a_postgres_replay_whose_name_rewrite_fails_leaves_its_row_open_and_names_the_step(
    monkeypatch: pytest.MonkeyPatch, fail: str
) -> None:
    """Fails when a name rewrite that failed (holds that cannot be read, a statement
    that did not run) lets the replay complete the Postgres ledger row: the reconcile
    would report an erasure completed whose restored rows still name the user. Holds
    that cannot be read fail it before any statement of the rewrite."""
    order, rewrites, raised = _postgres_replay_of(monkeypatch, fail=fail)
    from server.erasure.app.saga_steps import ErasureStepError

    assert isinstance(raised, ErasureStepError) and raised.step == "document_people.scrub"
    assert len(rewrites) == (1 if fail == "rewrite" else 0)
    assert not any(n.startswith("complete") for n in order)


@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_a_replayed_namespace_erasure_erases_what_its_reach_plan_admits(
    monkeypatch: pytest.MonkeyPatch, restored: str
) -> None:
    """The label reach runs again after a restore of either store, with the plan its
    request row registered: run with no plan, or not at all after a Postgres restore, it
    would leave the rows labelled with the erased name that the restore brought back. Its
    wait rows take the reference of the entry the replay runs."""
    from server.erasure.app import label_reach, saga_steps
    from server.erasure.store import pg_ledger, steps_labels
    from server.memory.app import labels

    order: list[str] = []
    erased: list[tuple[str, Any, str]] = []
    _steps(monkeypatch, order)
    steps = tuple(
        (n, label_reach.erase_label_reached if n == label_reach.STEP else step)
        for n, step in saga_steps.NAMESPACE_STEPS
    )
    monkeypatch.setattr(saga_steps, "NAMESPACE_STEPS", steps)

    async def reached(org: str, names: Any, *, before: int) -> dict[str, labels.Reached]:
        assert names == ["r"]
        return {"other": labels.Reached((), ("r#5:everyone",))}

    async def erase(
        org: str, erasure_id: str, n: str, r: Any, admitted: Any, *, reference: str
    ) -> Any:
        erased.append((n, admitted, reference))
        return 1, {}

    async def counted(*a: Any, **k: Any) -> int:
        return 0

    async def none(*a: Any, **k: Any) -> Any:
        return None

    async def unmarked(org: str, erasure_id: str) -> set[str]:
        return set()

    monkeypatch.setattr(labels, "label_reached_rows", reached)
    monkeypatch.setattr(label_reach, "_erase", erase)
    monkeypatch.setattr(steps_labels, "count_outside", counted)
    monkeypatch.setattr(pg_ledger, "record", none)
    monkeypatch.setattr(pg_ledger, "pg_steps", unmarked)
    monkeypatch.setattr(pg_ledger, "complete", none)
    monkeypatch.setattr(replay, "checkpoint", none)
    monkeypatch.setattr(replay.audit, "emit", none)
    # After a ClickHouse restore the entry is Postgres's ledger row, which keeps the plan.
    entry = _completed(
        scope_type="namespace",
        scope_value="r",
        detail=json.dumps({"label_reach": "org"}),
        reference="req-made-up-1",
    )
    assert asyncio.run(replay.replay(entry, restored, _now())) == "completed"
    assert erased == [("other", None, "req-made-up-1")]


def test_the_postgres_ledger_row_keeps_the_detail_its_saga_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replay after a ClickHouse restore, and the saga the recovery worker resumes after
    one, read a namespace erasure's reach plan from Postgres's ledger row."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    plan = json.dumps({"label_reach": {"other": [0]}})
    stored: dict[str, Any] = {}

    async def execute(sql: str, *args: Any) -> str:
        assert "detail" in sql.split("VALUES")[0]
        stored["detail"] = args[9]
        return "INSERT 0 1"

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert " detail FROM loom.erasure_ledger" in sql
        return [{**_completed(), "pg_steps": [], "detail": stored["detail"]}]

    monkeypatch.setattr(pg, "execute", execute)
    monkeypatch.setattr(pg, "fetch", fetch)
    asyncio.run(pg_ledger.record({**_open([]), "scope_type": "namespace", "detail": plan}))
    (entry,) = asyncio.run(pg_ledger.completed_since(_now()))
    assert replay._request(entry)[1]["detail"] == plan


def test_a_ledger_row_copied_before_its_saga_recorded_it_keeps_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recovery pass can copy ClickHouse's row in before the saga records it: when the
    registration's failed checkpoint forgot the Postgres row and the recovery worker
    resumes the saga, or after a Postgres restore while workers run before `loom
    reconcile`. The copy carries a namespace erasure's plan, and a record fills a row
    copied with none, so a replay after a later ClickHouse restore runs the step by its
    plan. A speaker saga's detail, its run's progress, stays ClickHouse's alone."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    plan = json.dumps({"label_reach": {"other": [0]}})
    progress = json.dumps({"counts": {}})
    copied = {
        **_completed(completed_at=None, abandoned_at=None),
        "purge": False,
        "requester": "ops",
        "urgency": "normal",
        "mirror_marked": False,
    }
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _ClickHouse:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert " detail, " in sql
            return [
                {**copied, "scope_type": "namespace", "detail": plan},
                {**copied, "scope_type": "speaker", "detail": progress},
            ]

    async def execute(sql: str, *args: Any) -> str:
        sent.append((sql, args))
        return "INSERT 0 2"

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return []  # no row left open here

    monkeypatch.setattr(pg, "execute", execute)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_ledger, "_cursor", None)
    asyncio.run(pg_ledger.backfill(10, ch=_ClickHouse()))  # type: ignore[arg-type]
    ((_sql, args),) = sent
    assert args[11] == [plan, ""]
    asyncio.run(pg_ledger.record({**copied, "scope_type": "namespace", "detail": plan}))
    asyncio.run(pg_ledger.record({**copied, "scope_type": "speaker", "detail": progress}))
    assert [a[9] for _sql, a in sent[1:]] == [plan, ""]
    # Either write, meeting a stored row with no detail, fills it, and keeps one stored.
    fill = "detail = CASE WHEN l.detail = '' THEN EXCLUDED.detail ELSE l.detail END"
    when = "(l.detail = '' AND EXCLUDED.detail <> '')"
    assert all(fill in sql and when in sql for sql, _a in sent)


def test_a_user_erasure_s_pin_is_copied_with_its_ledger_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user saga whose Postgres row lacks its pin (a Postgres restore, or a lost commit,
    between the saga's record and its pin) holds the pin in ClickHouse's `detail` alone.
    The recovery pass's copy carries the pin into `person_hashes`, an empty one too, as a
    record does, so a replay after a later ClickHouse restore keys the hashes its saga
    pinned once the directory no longer ties the user's emails. Another scope's `detail`
    pins nothing. What a stored row keeps on a conflict:
    `tests/integration/test_erasure_ledger_fences_pg.py`."""
    from server.core import pg
    from server.erasure.domain.receipts import pin_detail
    from server.erasure.store import pg_ledger

    copied = {
        **_completed(completed_at=None, abandoned_at=None),
        "purge": True,
        "requester": "ops",
        "urgency": "normal",
        "mirror_marked": False,
    }
    pinned = {**copied, "detail": pin_detail(["h1", "h2"])}
    rows = [
        pinned,
        {**copied, "detail": pin_detail([])},
        {**copied, "detail": ""},
        {**pinned, "scope_type": "namespace"},
    ]
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _ClickHouse:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return rows

    async def execute(sql: str, *args: Any) -> str:
        sent.append((sql, args))
        return "INSERT 0 4"

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return []  # no row left open here

    monkeypatch.setattr(pg, "execute", execute)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_ledger, "_cursor", None)
    asyncio.run(pg_ledger.backfill(10, ch=_ClickHouse()))  # type: ignore[arg-type]
    ((_sql, args),) = sent
    assert [pin and json.loads(pin) for pin in args[12]] == [["h1", "h2"], [], None, None]
    # A user saga's detail is its run's progress; a namespace erasure's, its plan, is kept.
    assert args[11] == ["", "", "", pinned["detail"]]
    for row in rows:
        asyncio.run(pg_ledger.record(row))
    assert [a[10] for _sql, a in sent[1:]] == [["h1", "h2"], [], None, None]


def _clickhouse_replay(
    monkeypatch: pytest.MonkeyPatch, fail: bool, done: list[str] | None = None, **entry: Any
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    from server.erasure.store import ledger

    order: list[str] = []
    checkpoints: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        checkpoints.append(kw)
        order.append(f"checkpoint:{kw['status']}")

    async def emit(**kw: Any) -> None:
        audits.append(kw)

    async def restored(org: str, erasure_id: str, **kw: Any) -> dict[str, Any] | None:
        if not done:
            return None
        return {"status": "in_progress", "completed_at": None, "done": set(done)}

    _steps(monkeypatch, order, fail=fail)
    monkeypatch.setattr(ledger, "trusted_row", restored)
    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(replay.audit, "emit", emit)
    asyncio.run(replay.replay(_completed(**entry), "clickhouse", _now()))
    return order, checkpoints, audits


def test_a_clickhouse_replay_is_pending_until_every_step_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.domain.failure_reason import REPLAY_PENDING_REASON

    order, checkpoints, audits = _clickhouse_replay(monkeypatch, fail=False)
    pending, done = checkpoints
    assert pending["status"] == "failed" and pending["failure_reason"] == REPLAY_PENDING_REASON
    assert done["status"] == "completed" and done["current_step"] == 99
    assert done["completed_at"] == datetime(2026, 1, 2)
    assert order[0] == "checkpoint:failed" and order[-1] == "checkpoint:completed"
    ((audit,),) = [audits]
    assert audit["event_type"] == "erasure.completed" and audit["actor"] == "loom-reconcile"


def test_a_clickhouse_replay_runs_the_name_rewrite_its_restored_checkpoint_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replay leaves out a user's name rewrite because the restored
    checkpoint names it: no count of that checkpoint reopens the step, so a replay runs
    it whatever the checkpoint names, as a saga does, and its pending row does not list
    it. Another step the checkpoint names is left out."""
    done = ["documents.tombstone", "document_people.scrub"]
    order, checkpoints, _ = _clickhouse_replay(monkeypatch, fail=False, done=done)
    pending = checkpoints[0]
    assert pending["status"] == "failed"
    assert pending["steps_completed"] == ["documents.tombstone"]
    assert pending["current_step"] == 1
    assert "document_people.scrub" in order and "documents.tombstone" not in order
    assert "document_people.scrub" in checkpoints[-1]["steps_completed"]


def test_a_clickhouse_replay_bounds_the_name_rewrite_alone_by_the_second_after_the_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replay runs the name rewrite with no bound, with another bound than
    the second after the one the erasure it runs again completed in (a ledger row copied
    from ClickHouse keeps whole seconds), or bounds another step. The documents step
    takes its own keyword and no bound."""
    from server.core import namespace_write_marks
    from server.erasure.app import saga_steps

    bounds: dict[str, dict[str, Any]] = {}

    def step(name: str) -> Any:
        async def run(org: str, scope: Any, **kw: Any) -> int:
            bounds[name] = kw
            return 0

        return run

    async def none(*a: Any, **kw: Any) -> None:
        return None

    fakes = tuple((n, step(n)) for n, _ in saga_steps.USER_STEPS)
    monkeypatch.setattr(saga_steps, "USER_STEPS", fakes)
    monkeypatch.setattr(replay, "checkpoint", none)
    monkeypatch.setattr(replay.audit, "emit", none)
    monkeypatch.setattr(namespace_write_marks, "bump", none)
    completed = _completed(completed_at=datetime(2026, 1, 2, 0, 0, 0, 700_000))
    asyncio.run(replay.replay(completed, "clickhouse", _now()))
    assert bounds.pop("document_people.scrub") == {"before": datetime(2026, 1, 2, 0, 0, 1)}
    assert bounds.pop("documents.tombstone") == {"rows_only": True}
    assert bounds and not any(bounds.values())


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("column, set_at", PERSON_COLUMNS.items())
def test_a_clickhouse_replay_keeps_a_name_set_after_the_second_the_erasure_completed_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, column: str, set_at: str
) -> None:
    """Fails when a replay after a ClickHouse restore stands `<erased>` in for a name set
    after the second the erasure it runs again completed in, in a head or an owed row
    Postgres holds or on a ClickHouse version: that name is a write the erasure did not
    cover. A name set earlier is rewritten in both stores, and so is one set in that
    second, which the ledger's whole seconds cannot tell from one set before the
    completion. The step is the saga's own, over a kept local ClickHouse and the heads
    and owed rows of a `DocumentPeopleConn`; the restored checkpoint names every other
    step, so the replay runs the name rewrite alone."""
    from server.auth import aliases
    from server.erasure.app import saga_steps
    from server.erasure.store import ledger, steps_pg
    from server.knowledge.store import documents as documents_repo

    ana = "human:Ana@Example.com"
    completed_at = datetime(2026, 1, 2)
    stored = {
        "kb://earlier.md": datetime(2026, 1, 1, 12),
        "kb://same-second.md": completed_at + timedelta(milliseconds=300),
        "kb://later.md": completed_at + timedelta(seconds=1),
    }
    if set_at == "ingested_at":  # a version keeps the second of its text write
        stored = {uri: at.replace(microsecond=0) for uri, at in stored.items()}

    def version(uri: str, at: datetime) -> dict[str, Any]:
        row = documents_repo.DocumentRow(
            org="o",
            namespace="docs",
            source_uri=uri,
            doc_id=str(uuid.uuid5(uuid.NAMESPACE_URL, uri)),
            content="text",
            version=1,
            user_id="bo",
            # `set_at` is `ingested_at` for `published_by`: the later key wins.
            **{"ingested_at": datetime(2026, 1, 1), column: ana, set_at: at},
        )
        return documents_repo.build_document_row(row)

    def head(uri: str, at: datetime, **key: Any) -> dict[str, Any]:
        text = at.replace(microsecond=0).isoformat()  # whole seconds, as `encode_row` keeps a head
        return {"namespace": "docs", "source_uri": uri, **key, column: ana, set_at: text}

    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("documents"))
    asyncio.run(ch.insert("loom.documents", [version(uri, at) for uri, at in stored.items()]))
    heads = DocumentPeopleConn(
        {
            HEADS: [head(uri, at) for uri, at in stored.items()],
            OWED: [head(uri, at, version=1) for uri, at in stored.items()],
        }
    )

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[DocumentPeopleConn]:
        yield heads

    async def nothing(*a: Any, **kw: Any) -> None:
        return None

    async def no_alias(*a: Any, **kw: Any) -> list[Any]:
        return []

    async def restored(org: str, erasure_id: str, **kw: Any) -> dict[str, Any]:
        done = _names(USER_STEPS) - {"document_people.scrub"}
        return {"status": "in_progress", "completed_at": None, "done": done}

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_pg.pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg.pg, "wait_out", nothing)
    monkeypatch.setattr(aliases, "_rows", no_alias)  # the directory ties no other spelling
    # No document write holds a claim: a replay that runs the saga's loop reads them.
    monkeypatch.setattr(saga_steps.leases, "any_live", nothing)
    monkeypatch.setattr(ledger, "trusted_row", restored)
    for name in ("checkpoint", "_retain_mark"):
        monkeypatch.setattr(replay, name, nothing)
    monkeypatch.setattr(replay.audit, "emit", nothing)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", nothing)

    entry = _completed(scope_value="Ana@Example.com", completed_at=completed_at)
    assert asyncio.run(replay.replay(entry, "clickhouse", _now())) == "completed"

    versions = asyncio.run(ch.query_all(f"SELECT source_uri, {column} FROM loom.documents"))
    names = {"loom.documents": versions, **heads.rows}
    found = {t: {str(r["source_uri"]): str(r[column]) for r in names[t]} for t in names}
    erased = dict.fromkeys(("kb://earlier.md", "kb://same-second.md"), "<erased>")
    assert found == dict.fromkeys(names, erased | {"kb://later.md": ana})


def test_a_clickhouse_replay_whose_step_fails_stays_pending_and_names_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its row stays the pending one, which the recovery worker never resumes, and no
    census runs: the reconcile reports the step and is run again."""
    from server.erasure.app.saga_steps import USER_STEPS, ErasureStepError

    first = next(n for n, _ in USER_STEPS if n not in PG_AUTHORITY_STEPS)
    with pytest.raises(ErasureStepError) as e:
        _clickhouse_replay(monkeypatch, fail=True)
    assert e.value.step == first


@pytest.mark.parametrize(
    "scope_type, scope_value, scope",
    [
        ("user_id", "u", "u"),
        # A namespace scope names each namespace's derived shadow beside it.
        ("namespace", "n", ["n", "n~derived"]),
        ("namespace_list", '{"namespaces":["a","b"]}', ["a", "b", "a~derived", "b~derived"]),
    ],
)
def test_the_replay_runs_each_step_over_the_scope_its_saga_did(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, scope: Any
) -> None:
    from server.erasure.app import saga_steps
    from server.erasure.store import mutations

    seen: list[tuple[Any, str]] = []
    recorded: set[datetime] = set()

    def step(name: str) -> Any:
        async def run(org: str, s: Any, **bound: Any) -> int:
            seen.append((s, name))
            recorded.add(mutations.recorded())
            return 0

        return run

    async def none(**kw: Any) -> None:
        return None

    steps = saga_steps.USER_STEPS if scope_type == "user_id" else saga_steps.NAMESPACE_STEPS
    attr = "USER_STEPS" if scope_type == "user_id" else "NAMESPACE_STEPS"
    monkeypatch.setattr(saga_steps, attr, tuple((n, step(n)) for n, _ in steps))
    monkeypatch.setattr(replay, "checkpoint", none)

    async def nothing_done(org: str, erasure_id: str, **kw: Any) -> None:
        return None

    from server.erasure.store import ledger

    monkeypatch.setattr(ledger, "trusted_row", nothing_done)
    monkeypatch.setattr(replay.audit, "emit", none)

    async def bump(*a: Any) -> None:
        return None

    from server.core import namespace_write_marks

    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    entry = _completed(scope_type=scope_type, scope_value=scope_value)
    asyncio.run(replay.replay(entry, "clickhouse", _now()))
    assert seen and all(s == scope for s, _ in seen)
    # And at the time its saga did: the code-index purge refuses on work begun before it.
    assert recorded == {entry["requested_at"].replace(tzinfo=UTC)}


@pytest.mark.parametrize(
    "scope_type, scope_value",
    [("namespace", "n"), ("namespace_list", '{"namespaces":["a","b"]}')],
)
def test_a_clickhouse_replay_of_a_namespace_erasure_runs_the_documents_step_on_the_restored_rows(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when the replay of a namespace erasure after a ClickHouse restore runs the
    documents step without the keyword that keeps it to the restored ClickHouse rows
    (the bucket was not restored, and holds what was uploaded since), or gives another
    step a keyword."""
    from server.core import namespace_write_marks
    from server.erasure.app import saga_steps

    bound: dict[str, dict[str, Any]] = {}

    def step(name: str) -> Any:
        async def run(org: str, scope: Any, **kw: Any) -> int:
            bound[name] = kw
            return 0

        return run

    async def none(*a: Any, **kw: Any) -> None:
        return None

    fakes = tuple((n, step(n)) for n, _ in saga_steps.NAMESPACE_STEPS)
    monkeypatch.setattr(saga_steps, "NAMESPACE_STEPS", fakes)
    monkeypatch.setattr(replay, "checkpoint", none)
    monkeypatch.setattr(replay.audit, "emit", none)
    monkeypatch.setattr(namespace_write_marks, "bump", none)
    entry = _completed(scope_type=scope_type, scope_value=scope_value)
    asyncio.run(replay.replay(entry, "clickhouse", _now()))
    assert bound.pop("documents.tombstone") == {"rows_only": True}
    assert bound and not any(bound.values())


@pytest.mark.parametrize("bound, sent", [({"rows_only": True}, True), ({}, False)])
def test_the_documents_steps_hand_the_erasure_of_originals_the_keyword_they_run_with(
    monkeypatch: pytest.MonkeyPatch, bound: dict[str, bool], sent: bool
) -> None:
    """Fails when the documents step of a user erasure or of a namespace erasure runs
    the store's erasure of originals with another `rows_only` than the step runs with:
    the one a replay after a ClickHouse restore binds, and false with none bound."""
    from server.erasure.app import saga_steps

    got: dict[str, bool] = {}

    def originals(name: str) -> Any:
        async def run(org: str, scope: Any, *, rows_only: bool = False) -> int:
            got[name] = rows_only
            return 0

        return run

    async def nothing(org: str, scope: Any) -> int:
        return 0

    stores = saga_steps.memory_steps
    for name in ("erase_blobs_by_user", "delete_document_blobs_by_namespace"):
        monkeypatch.setattr(stores, name, originals(name))
    for name in (
        "delete_ingestions_by_user",
        "delete_documents_by_user",
        "stamp_blobs_erased",
        "delete_blob_uploads_by_namespace",
        "delete_ingestions_by_namespace",
        "delete_documents_by_namespace",
    ):
        monkeypatch.setattr(stores, name, nothing)
    asyncio.run(saga_steps._step_delete_documents_by_user("org-a", "u1", **bound))
    asyncio.run(saga_steps._step_delete_documents_by_ns("org-a", ["a", "b"], **bound))
    assert got == {"erase_blobs_by_user": sent, "delete_document_blobs_by_namespace": sent}


# The scope value of each scope type's erasure; a speaker's stored scope is built per case.
_PATH_SCOPES = {
    "user_id": "ci",
    "namespace": "team",
    "namespace_list": '{"namespaces":["team","docs"]}',
    "session": '{"namespace":"team","session_id":"s1"}',
    "speaker": "",
}


def _run_steps_of(monkeypatch: pytest.MonkeyPatch, scope_type: str, step: Any) -> None:
    """`replay._run_steps` over the one stand-in `step` of erasure `e1` of `scope_type`; a
    speaker erasure's goes through `speaker_saga.replay_steps`, under a claim and a run
    that read no store."""
    from types import SimpleNamespace

    from server.core import namespace_write_marks

    scope_value = _PATH_SCOPES[scope_type]
    if scope_type == "speaker":
        from tests.unit import speaker_world

        scope_value = speaker_world.stored(speaker_world.request(), org="org-a")

    @contextlib.asynccontextmanager
    async def claim(org: str, erasure_id: str) -> AsyncIterator[None]:
        yield

    async def start_run(*a: Any, **k: Any) -> Any:
        return SimpleNamespace(detail={})

    async def bump(*a: Any) -> None:
        return None

    monkeypatch.setattr(speaker_saga, "saga_claim", claim)
    monkeypatch.setattr(speaker_saga, "start_run", start_run)
    monkeypatch.setattr(namespace_write_marks, "bump", bump)
    entry = _completed(id="e1", org="org-a", scope_type=scope_type, scope_value=scope_value)
    input, row = replay._request(entry)
    asyncio.run(replay._run_steps(input, "e1", [("probe", step)], row))


@pytest.mark.parametrize("scope_type", sorted(_PATH_SCOPES))
def test_a_replayed_step_runs_inside_the_erasure_request_path_as_quorum_writes(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Fails when `replay._run_steps` runs a step of an erasure of the scope type outside
    `governance_journal.journalled_by("erasure.request")`: the step then reads no removal
    path, or its writes are no quorum writes, or the path entered has another id."""
    from server.core import ch, governance_journal

    seen: list[tuple[frozenset[str], bool]] = []
    entered: list[str] = []
    enter = governance_journal.journalled_by

    def journalled_by(path: str) -> Any:
        entered.append(path)
        return enter(path)

    async def step(*a: Any, **k: Any) -> int:
        seen.append((governance_journal.scope_tables(), ch.quorum_writes_var.get()))
        return 0

    monkeypatch.setattr(governance_journal, "journalled_by", journalled_by)
    _run_steps_of(monkeypatch, scope_type, step)
    assert seen == [(frozenset({governance_journal.ALL}), True)]
    assert entered == ["erasure.request"]


@pytest.mark.parametrize("scope_type", ["user_id", "speaker"])
def test_a_replayed_step_takes_a_protected_memory(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Fails when a step that passed in the saga is refused for a memory only a person may
    change when a reconcile runs it again."""
    from server.memory.domain import protection

    exempt: list[bool] = []

    async def step(*a: Any, **k: Any) -> int:
        exempt.append(protection.exempt_now())
        return 0

    _run_steps_of(monkeypatch, scope_type, step)
    assert exempt == [True]


class _Sent:
    """A ClickHouse client whose statements land nowhere; `census_guard` makes it hand
    each one to the governance guard first."""

    async def execute(self, sql: str, **kw: Any) -> None:
        return None


# One statement per table a replayed step writes: (how it reaches the guard, its text, or
# the table of an insert).
_REPLAYED_WRITES = [
    ("statement", "DELETE FROM loom.document_blobs WHERE org = {org:String}"),
    ("statement", "DELETE FROM loom.blob_uploads WHERE org = {org:String}"),
    ("statement", "ALTER TABLE loom.chunk_terms DELETE WHERE org = {org:String}"),
    ("statement", "ALTER TABLE loom.chunk_vectors DROP PARTITION {partition:String}"),
    ("statement", "ALTER TABLE loom.memory_vectors DROP PARTITION {partition:String}"),
    ("statement", "DELETE FROM loom.llm_response_cache WHERE org = {org:String}"),
    ("statement", "DELETE FROM loom.code_answers WHERE org = {org:String}"),
    ("postgres", "DELETE FROM loom.document_catalog WHERE org = $1"),
    ("postgres", "DELETE FROM loom.document_uploaders WHERE org = $1"),
    ("insert", "loom.knowledge_sources"),
]


@pytest.mark.parametrize(
    "scope_type, sent, text",
    [("user_id", *write) for write in _REPLAYED_WRITES] + [("speaker", *_REPLAYED_WRITES[0])],
)
def test_a_replayed_steps_write_is_inside_its_removal_path(
    monkeypatch: pytest.MonkeyPatch, census_guard: Any, scope_type: str, sent: str, text: str
) -> None:
    """Fails when a step `replay._run_steps` runs sends the statement outside a removal
    path that holds its table: a delete from a content table of the census in ClickHouse
    or on a pooled Postgres connection, a partition drop, or a write of a governance
    table. The strict guard then refuses the statement and the step fails."""
    from server.core import governance_journal

    client = _Sent()
    census_guard(client)
    ran: list[str] = []

    async def step(*a: Any, **k: Any) -> int:
        if sent == "statement":
            await client.execute(text)
        elif sent == "postgres":
            governance_journal.observe_pg(text)
        else:
            governance_journal.observe_insert(text, [{}])
        ran.append(text)
        return 0

    _run_steps_of(monkeypatch, scope_type, step)
    assert ran == [text]
    assert governance_journal.bypasses() == []


class _Stop(Exception):
    """Ends a case at the write it waits for."""


@pytest.mark.parametrize("run", ["replay", "requeue"])
@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_replay_and_requeue_write_an_erasures_record_before_their_first_write(
    monkeypatch: pytest.MonkeyPatch, run: str, restored: str
) -> None:
    """Fails when `replay` or `requeue` writes anything of an erasure before the erasure's
    record, whichever store was restored, or writes a record that is not the erasure's own:
    kind `erasure.request`, the record id of every run of the erasure, the body its saga
    writes, the reconcile as its actor."""
    from server.core import governance_journal

    events: list[Any] = []

    async def record(changes: Any, **_: Any) -> list[str]:
        events.append(changes)
        return []

    async def retain_mark(row: Any) -> None:
        events.append("retain_mark")
        raise _Stop

    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(replay, "_retain_mark", retain_mark)
    entry = _completed(id="e1", org="org-a", scope_value="ci")
    with pytest.raises(_Stop):
        asyncio.run(getattr(replay, run)(entry, restored, _now()))
    change, first_write = events
    assert first_write == "retain_mark"
    assert (change.kind, change.effect, change.org) == ("erasure.request", "restrictive", "org-a")
    assert change.record_id == governance_journal.stable_record_id("erasure", "e1")
    assert change.body == {
        "erasure_id": "e1",
        "scope_type": "user_id",
        "requester": "loom-reconcile",
        "urgency": "normal",
        "scope_value": "ci",
    }
    assert change.actor == "loom-reconcile"


@pytest.mark.parametrize("run", ["replay", "requeue"])
@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_a_record_that_cannot_be_written_ends_the_entry_before_any_write(
    monkeypatch: pytest.MonkeyPatch, run: str, restored: str
) -> None:
    """Fails when `replay` or `requeue` goes on to a write or a step of an erasure whose
    record the outbox refused: the entry ends with the refusal."""
    from server.core import governance_journal
    from server.core.errors import GovernanceOutboxUnavailable

    wrote: list[str] = []

    async def refused(changes: Any, **_: Any) -> list[str]:
        raise GovernanceOutboxUnavailable()

    def writing(name: str) -> Any:
        async def write(*a: Any, **k: Any) -> None:
            wrote.append(name)

        return write

    monkeypatch.setattr(governance_journal, "record", refused)
    monkeypatch.setattr(replay, "_retain_mark", writing("retain_mark"))
    monkeypatch.setattr(replay, "_run_steps", writing("steps"))
    monkeypatch.setattr(replay, "checkpoint", writing("checkpoint"))
    entry = _completed(id="e1", org="org-a", scope_value="ci")
    with pytest.raises(GovernanceOutboxUnavailable):
        asyncio.run(getattr(replay, run)(entry, restored, _now()))
    assert wrote == []


# ---- a replay beside legal holds ----

# One held document of an erasure's scope, as the hold reads answer it.
_HELD_DOCS = HeldScope(
    namespaces=("legal",),
    docs=(("legal", "doc://held", "plans"),),
    doc_keys=(11,),
    version_ids=(21,),
)
_RECORD = "erasure_hold_waits.record"
_HELD_SCOPES = [
    ("user_id", "u"),
    ("namespace", "legal"),
    ("namespace_list", '{"namespaces":["legal","b"]}'),
]
_CHANGED_TABLE = re.compile(r"(?:ALTER TABLE|DELETE FROM|INSERT INTO)\s+(loom\.\w+)")


def _holds(monkeypatch: pytest.MonkeyPatch, held: Any = _HELD_DOCS) -> list[dict[str, Any]]:
    """The hold reads of an erasure's steps answer `held`, or raise it when it is an
    error; hold 1 covers its documents. The read of the heads an erasure covered answers
    none. The record finds no stored row, as after a
    ClickHouse restore, and the read of the erasure's waits names every address asked, as
    after a Postgres restore, where no version ClickHouse stores still names the user.
    The wait rows written."""
    from server.erasure.app import saga_steps
    from server.erasure.store import hold_waits as wait_store
    from server.erasure.store import steps_held, steps_living_documents
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    written: list[dict[str, Any]] = []

    async def scope_holders(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        if isinstance(held, Exception):
            raise held
        return list(held.namespaces), {}

    async def held_scope(*_a: Any, **_k: Any) -> HeldScope:
        if isinstance(held, Exception):
            raise held
        return held

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    async def held_set(*_a: Any, **_k: Any) -> HeldSet:
        return HeldSet(sources={"plans": (1,)}, docs={})

    async def nothing_stored(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def write(rows: list[dict[str, Any]], **_k: Any) -> None:
        written.extend(rows)

    async def waited_on(_org: str, _erasure: str, addresses: Any, **_k: Any) -> set[Any]:
        return set(addresses)

    async def none_named(*_a: Any, **_k: Any) -> set[Any]:
        return set()

    async def none_covered(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(steps_living_documents, "held_documents_naming_before", none_named)
    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "covered_heads", none_covered)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)
    monkeypatch.setattr(steps_held, "exclusion", lambda h: h.exclusion(lambda v: [v]))
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(replay, "folded_spellings", spellings)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", nothing_stored)
    monkeypatch.setattr(wait_store, "stored_rows", nothing_stored)
    monkeypatch.setattr(wait_store, "waiting_addresses", waited_on)
    monkeypatch.setattr(wait_store, "write", write)
    return written


def _recorded_replay(
    monkeypatch: pytest.MonkeyPatch, restored: str, *, done: list[str] | None = None, **entry: Any
) -> tuple[Any, list[dict[str, Any]]]:
    """A completed erasure replayed after a restore of `restored`, whose restored
    checkpoint names `done`: the replay's status, or the error it raised, and the
    checkpoints it wrote. The Postgres ledger marks no step and records its calls in
    the returned list, as a checkpoint with a `ledger` key."""
    from server.core import namespace_write_marks
    from server.erasure.app.saga_steps import ErasureStepError
    from server.erasure.store import ledger, pg_ledger

    checkpoints: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        checkpoints.append(kw)

    async def none(*_a: Any, **_k: Any) -> None:
        return None

    async def restored_row(org: str, erasure_id: str, **kw: Any) -> dict[str, Any] | None:
        if done is None:
            return None
        return {"status": "in_progress", "completed_at": None, "done": set(done)}

    async def no_marks(org: str, erasure_id: str) -> set[str]:
        return set()

    async def complete(org: str, erasure_id: str, at: datetime) -> None:
        checkpoints.append({"ledger": "complete"})

    monkeypatch.setattr(ledger, "trusted_row", restored_row)
    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(replay.audit, "emit", none)
    monkeypatch.setattr(namespace_write_marks, "bump", none)
    monkeypatch.setattr(pg_ledger, "record", none)
    monkeypatch.setattr(pg_ledger, "pg_steps", no_marks)
    monkeypatch.setattr(pg_ledger, "complete", complete)
    try:
        outcome: Any = asyncio.run(replay.replay(_completed(**entry), restored, _now()))  # type: ignore[arg-type]
    except ErasureStepError as e:
        outcome = e
    return outcome, checkpoints


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES[:2])
def test_a_clickhouse_replay_sends_each_document_statement_under_the_hold_filter(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """A replay after a ClickHouse restore sends every statement of a document step that
    changes a document table's rows under the filter that leaves out the documents a
    legal hold covers, as the erasure's own run sends it."""
    from server.erasure.app import saga_steps
    from server.erasure.store import mutations
    from tests.unit.erasure_saga_stub import saga_runner

    _holds(monkeypatch)
    run = saga_runner(monkeypatch)
    sent: dict[str, list[str]] = {}
    execute = run.ch.execute

    async def recording(sql: str, params: Any = None, **kw: Any) -> int:
        # A rewrite of the saga's name rewrite runs under a name of its own, the step's
        # then `#` and the run: the statement is the step's.
        step = mutations.current_saga()[1].split("#")[0]
        sent.setdefault(step, []).append(sql)
        # The rows written: the entity pair scrub fails unless they are the rows it read.
        return await execute(sql, params, **kw)

    monkeypatch.setattr(run.ch, "execute", recording)

    def unfiltered(steps: set[str]) -> set[tuple[str, str]]:
        """The statements of `steps` on a filtered table's rows that carry no filter."""
        kinds = mutations.DOC_FILTER_KINDS
        return {
            (step, sql)
            for step in steps
            for sql in sent.get(step, [])
            if (m := _CHANGED_TABLE.search(sql))
            and kinds.get(m.group(1)) in ("doc", "version", "blob")
            and "{f_" not in sql
        }

    wrapped = saga_steps.DOCUMENT_STEPS - {"chunk_vectors.drop"}
    asyncio.run(run(scope_type, scope_value))
    in_saga = {step for step in wrapped if any("{f_" in sql for sql in sent.get(step, []))}
    # What the erasure's own run sends with no filter: rows that are not the document's
    # own, as another page's mark that rests on it.
    plain = unfiltered(wrapped)
    assert in_saga

    sent.clear()
    status, _ = _recorded_replay(
        monkeypatch, "clickhouse", scope_type=scope_type, scope_value=scope_value
    )
    assert status == "completed"
    replayed = {n for n, _ in replay._replayed(scope_type, "clickhouse")} & wrapped
    in_replay = {step for step in replayed if any("{f_" in sql for sql in sent.get(step, []))}
    assert unfiltered(replayed) <= plain
    assert in_replay == in_saga & replayed
    if scope_type == "user_id":  # the user's name on other writers' documents too
        assert "document_people.scrub" in in_replay
    # A step outside the document steps carries no filter.
    assert not any("{f_" in sql for step in set(sent) - wrapped for sql in sent[step])


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES)
@pytest.mark.parametrize("done", [None, [_RECORD]])
@pytest.mark.parametrize("reference", ["", "req-made-up-1"])
def test_a_clickhouse_replay_records_the_held_documents_again(
    monkeypatch: pytest.MonkeyPatch,
    scope_type: str,
    scope_value: str,
    done: list[str] | None,
    reference: str,
) -> None:
    """A replay after a ClickHouse restore, which restored `loom.erasure_hold_waits`
    too, writes one `waiting` row of the erasure for the held document, whatever the
    restored checkpoint names. The row carries the reference of the entry the replay
    runs. The pending row it writes first does not list the record among the steps
    done, and its completed row names it."""
    written = _holds(monkeypatch)
    order: list[str] = []
    _steps(monkeypatch, order)
    status, checkpoints = _recorded_replay(
        monkeypatch,
        "clickhouse",
        done=done,
        scope_type=scope_type,
        scope_value=scope_value,
        reference=reference,
    )
    assert status == "completed"
    (row,) = written
    assert (row["namespace"], row["source_uri"], row["state"]) == ("legal", "doc://held", "waiting")
    assert str(row["erasure_id"]) == _open([])["id"] and row["hold_ids"] == [1]
    assert row["scope_type"] == scope_type and row["source_name"] == "plans"
    assert row["user_id"] == ("u" if scope_type == "user_id" else "-")
    assert row["reference"] == reference
    assert checkpoints[0]["status"] == "failed"
    assert _RECORD not in checkpoints[0]["steps_completed"]
    assert checkpoints[-1]["status"] == "completed"
    assert _RECORD in checkpoints[-1]["steps_completed"]


def _filters_seen(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake saga steps, in the saga's tables and in the replay's, that each record the
    legal-hold filter they ran under, and so does the Postgres statement of a user's
    name rewrite, under that step's name."""
    from server.erasure.app import saga, saga_steps
    from server.erasure.store import mutations, steps_pg

    seen: dict[str, Any] = {}

    def step(name: str) -> Any:
        async def run(org: str, scope: Any, **bound: Any) -> int:
            seen[name] = mutations.current_doc_filter()
            return 0

        return name, run

    async def rewrite(org: str, spellings: Any, **bound: Any) -> Any:
        seen[saga_steps.DOCUMENT_PEOPLE_STEP] = mutations.current_doc_filter()
        return steps_pg.ScrubbedHeads(0, [])

    for table in ("USER_STEPS", "NAMESPACE_STEPS"):
        fakes = tuple(step(n) for n, _ in getattr(saga_steps, table))
        monkeypatch.setattr(saga_steps, table, fakes)
        monkeypatch.setattr(saga, table, fakes)
    monkeypatch.setattr(steps_pg, "scrub_pg_document_people", rewrite)
    return seen


async def _saga_steps_run(monkeypatch: pytest.MonkeyPatch, scope_type: str, scope: Any) -> None:
    """Every step of the erasure's own run over `scope`, under the storage authority
    set, with no backend, no census, no ledger and no owner notice."""
    from server.core import namespace_write_marks
    from server.erasure.app import backends, owner_notices, saga
    from server.erasure.store import ledger, pg_ledger

    async def none(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(saga, "_step_verify_residue", none)
    # The owner steps sit outside the step tables, which no replay runs.
    monkeypatch.setattr(owner_notices, "capture_namespace", none)
    monkeypatch.setattr(owner_notices, "notify_namespace", none)
    monkeypatch.setattr(backends, "all_backends", lambda: [])
    monkeypatch.setattr(ledger, "insert_request_checkpoint", none)
    monkeypatch.setattr(pg_ledger, "reopen", none)
    monkeypatch.setattr(namespace_write_marks, "bump", none)
    monkeypatch.setattr(saga, "pin_person_hashes", none)  # no directory to read
    row: Any = {"org": "o", "id": _open([])["id"], "scope_type": scope_type}
    if scope_type == "user_id":
        await saga._saga_user_id("o", scope, completed=set(), row=row, verify={})
    else:
        await saga._saga_namespace("o", scope, completed=set(), row=row, verify={}, external=False)


@pytest.mark.legal_holds
@pytest.mark.parametrize(
    "scope_type, scope_value, scope",
    [(t, v, v if t != "namespace_list" else ["legal", "b"]) for t, v in _HELD_SCOPES],
)
def test_a_replay_runs_beside_holds_the_steps_its_saga_runs_beside_them(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, scope: Any
) -> None:
    """Fails when a replay runs under the legal-hold filter another set of steps than
    the ones the erasure's own run does, among those it runs: after a ClickHouse
    restore under the filter the saga's step ran under, after a Postgres restore under
    the filter by address, which a Postgres statement takes however many documents are
    held, and with no record, since that restore left ClickHouse's wait rows alone."""
    written = _holds(monkeypatch)
    seen = _filters_seen(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    asyncio.run(_saga_steps_run(monkeypatch, scope_type, scope))
    in_saga = {name: f for name, f in seen.items() if f is not None}
    assert {"pg_knowledge.delete", "documents.tombstone"} <= set(in_saga)
    assert all(f.mode == "exclude" and f.doc_keys == ((11,),) for f in in_saga.values())
    assert len(written) == 1

    by_address = DocFilter(
        mode="exclude", docs=(("legal", "doc://held"),), namespaces=("legal",), by_address=True
    )
    for restored in ("clickhouse", "postgres"):
        seen.clear()
        written.clear()
        status, _ = _recorded_replay(
            monkeypatch, restored, scope_type=scope_type, scope_value=scope_value
        )
        assert status == "completed"
        ran = {n for n, _ in replay._replayed(scope_type, restored)}  # type: ignore[arg-type]
        if restored == "postgres" and scope_type == "user_id":
            ran.add("document_people.scrub")  # its Postgres side, which the replay adds
        assert set(seen) == ran
        beside = {name: f for name, f in seen.items() if f is not None}
        assert set(beside) == set(in_saga) & ran
        if restored == "clickhouse":
            assert beside == {name: in_saga[name] for name in beside}
            assert len(written) == 1
        else:
            assert all(f == by_address for f in beside.values())
            assert written == []


@pytest.mark.parametrize("scope_type", ["session", "speaker"])
def test_an_erasure_of_a_session_or_a_speaker_has_no_document_step(scope_type: str) -> None:
    """A replay runs a step beside legal holds by its name alone, as a document step of
    a user or namespace erasure: a session's and a speaker's step tables name none."""
    from server.erasure.app.saga_steps import DOCUMENT_STEPS, steps_for

    assert not DOCUMENT_STEPS & _names(steps_for(scope_type))


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES[:2])
@pytest.mark.parametrize(
    "restored, first", [("clickhouse", "chunks.supersede"), ("postgres", "pg_knowledge.delete")]
)
def test_a_replay_whose_holds_cannot_be_read_fails_its_first_document_step_before_it_runs(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, restored: str, first: str
) -> None:
    """A replay whose holds cannot be read fails its first document step before any of
    its statements and completes no row: the erasure stays pending, and a run again of
    the reconcile takes it up."""
    from server.core import pg
    from server.erasure.app.saga_steps import ErasureStepError
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    _holds(monkeypatch, HoldsUnreadable("TimeoutError"))
    order: list[str] = []
    _steps(monkeypatch, order)
    monkeypatch.setattr(pg, "enabled", lambda: restored == "postgres")
    raised, checkpoints = _recorded_replay(
        monkeypatch, restored, scope_type=scope_type, scope_value=scope_value
    )
    assert isinstance(raised, ErasureStepError) and raised.step == first
    assert isinstance(raised.cause, HoldsUnreadable) and str(raised) == f"{first}: HoldsUnreadable"
    ran = [n for n, _ in replay._replayed(scope_type, restored)]  # type: ignore[arg-type]
    assert order == ran[: ran.index(first)]
    # The pending row alone after a ClickHouse restore; no completed ledger row after a
    # Postgres one.
    assert [c.get("status") for c in checkpoints] == (
        ["failed"] if restored == "clickhouse" else []
    )


_LISTED = ("legal", "doc://held")  # held, and listed by ClickHouse
_OWED = ("legal", "doc://owed")  # held, and listed only by a head a delivery still owes
_REPLAYED = "00000000-0000-0000-0000-000000000001"  # the erasure `_completed` replays
_ANOTHER = "00000000-0000-0000-0000-000000000002"


def _two_held_addresses(
    monkeypatch: pytest.MonkeyPatch,
    waits: list[tuple[str, str, str, str]],
    named: tuple[tuple[str, str], ...] = (),
) -> list[dict[str, Any]]:
    """The erasure's own read of its held scope, over a ClickHouse that lists one held
    document of the scope (`_LISTED`) and a Postgres whose only other held head is one
    a delivery still owes (`_OWED`). `waits` are the stored wait rows: (erasure,
    namespace, address, state). `named` are the held addresses where a version
    ClickHouse stores still names the user before a name rewrite's bound. The
    parameters of each read of the wait rows, and for each read of the named versions
    its bound and the addresses it asks about."""
    from server.erasure.app import saga_steps
    from server.erasure.store import hold_waits as wait_store
    from server.erasure.store import steps_held, steps_living_documents, steps_pg

    reads: list[dict[str, Any]] = []

    async def still_named(
        org: str, spellings: Any, addresses: Any, *, before: datetime, ch: Any = None
    ) -> set[tuple[str, str]]:
        assert (org, list(spellings)) == ("o", ["u"])
        reads.append({"named before": before, "pairs": list(addresses)})
        return set(named)

    async def scope_holders(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        return ["legal"], {}

    async def read(sql: str, params: Any, **_k: Any) -> list[dict[str, Any]]:
        if "argMax(tags, version)" in sql:  # the held documents ClickHouse lists
            row = {"namespace": "legal", "source_uri": "doc://held", "k": 11}
            return [{**row, "stag": "source:plans"}]
        return [{"k": 12}] if "cityHash64(p.1, p.2)" in sql else []

    async def unpublished(*_a: Any, **_k: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([(*_OWED, "plans", "", "")], [])

    async def no_upload_record(*_a: Any, **_k: Any) -> list[tuple[str, str]]:
        return []

    async def no_original(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    class _Waits:
        async def query_all(self, sql: str, params: Any = None, **_k: Any) -> list[Any]:
            assert "FROM loom.erasure_hold_waits FINAL" in sql and "state = 'waiting'" in sql
            asked = [tuple(p) for p in params["pairs"]]
            reads.append({**params, "pairs": asked})
            return [
                {"namespace": ns, "source_uri": uri}
                for erasure, ns, uri, state in waits
                if erasure == str(params["eid"]) and state == "waiting" and (ns, uri) in asked
            ]

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "_read", read)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    # A user's held scope also reads the user's upload records in Postgres, and either
    # scope reads the originals the deliveries not yet settled at the owed head's
    # address name: none here.
    monkeypatch.setattr(steps_held, "_own_postgres_originals", no_upload_record)
    monkeypatch.setattr(steps_pg, "unsettled_originals_at", no_original)
    monkeypatch.setattr(wait_store, "_default_client", _Waits)
    monkeypatch.setattr(steps_living_documents, "held_documents_naming_before", still_named)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(replay, "folded_spellings", spellings)
    return reads


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES[:2])
@pytest.mark.parametrize(
    "waits, named, kept, rewrite_kept",
    [
        ([], (), (), ()),
        ([], (_LISTED,), (), (_LISTED,)),
        ([], (_OWED,), (), (_OWED,)),
        ([(_REPLAYED, *_LISTED, "waiting")], (), (_LISTED,), (_LISTED,)),
        ([(_ANOTHER, *_LISTED, "waiting"), (_ANOTHER, *_OWED, "waiting")], (), (), ()),
        ([(_REPLAYED, *_LISTED, "done"), (_REPLAYED, *_OWED, "waiting")], (), (_OWED,), (_OWED,)),
        (
            [(_REPLAYED, *_LISTED, "done"), (_REPLAYED, *_OWED, "waiting")],
            (_LISTED,),
            (_OWED,),
            (_LISTED, _OWED),
        ),
        (
            [(_REPLAYED, *_LISTED, "waiting"), (_REPLAYED, *_OWED, "waiting")],
            (),
            (_LISTED, _OWED),
            (_LISTED, _OWED),
        ),
    ],
    ids=[
        "no-row",
        "no-row-and-still-named",
        "no-row-and-the-owed-still-named",
        "the-listed",
        "of-another-erasure",
        "done-and-the-owed",
        "done-and-still-named-and-the-owed",
        "both",
    ],
)
def test_a_postgres_replay_leaves_out_a_held_head_its_erasure_waits_on_and_a_name_one_still_named(
    monkeypatch: pytest.MonkeyPatch,
    scope_type: str,
    scope_value: str,
    waits: list[tuple[str, str, str, str]],
    named: tuple[tuple[str, str], ...],
    kept: tuple[tuple[str, str], ...],
    rewrite_kept: tuple[tuple[str, str], ...],
) -> None:
    """A replay after a Postgres restore reads, under its erasure's id, the wait rows at
    every held address of the scope: the ones ClickHouse lists and the ones only a head
    a delivery still owes lists. Its two document steps leave a head out of their
    Postgres statements where a `waiting` row of that erasure names its address, and
    nowhere else: with no row, a `done` row or another erasure's row they delete the
    head, as with a document outside the holds. A user's name rewrite also leaves out
    a held head where a version ClickHouse stores still names the user before its bound,
    the second after the erasure completed, which it reads once, at the same addresses:
    the head of a document ClickHouse lists as held, and one only an owed head holds."""
    reads = _two_held_addresses(monkeypatch, waits, named)
    seen = _filters_seen(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    status, _ = _recorded_replay(
        monkeypatch, "postgres", scope_type=scope_type, scope_value=scope_value
    )
    assert status == "completed"

    def by_address(docs: tuple[tuple[str, str], ...]) -> DocFilter:
        return DocFilter(mode="exclude", docs=docs, namespaces=("legal",), by_address=True)

    beside = {name: f for name, f in seen.items() if f is not None}
    steps = dict.fromkeys(("pg_knowledge.delete", "pg_document_catalog.delete"), by_address(kept))
    if scope_type == "user_id":
        steps["document_people.scrub"] = by_address(rewrite_kept)
    assert beside == steps
    # One read a step, under the replayed erasure's id, of every held address; then the
    # name rewrite's one read of the named versions, at the same addresses.
    asked = {"org": "o", "eid": _REPLAYED, "pairs": [_LISTED, _OWED]}
    bound = _completed()["completed_at"] + timedelta(seconds=1)
    named_read = {"named before": bound, "pairs": [_LISTED, _OWED]}
    rewrite = [named_read] if scope_type == "user_id" else []
    assert reads == [asked] * len(steps) + rewrite


_THEIRS = ("legal", "doc://made-up/one")  # held, another writer's, listed by ClickHouse
_UPLOADED = ("legal", "a" * 64)  # the original it names, which an upload record of u names


@pytest.mark.legal_holds
def test_a_postgres_replay_leaves_out_a_held_document_its_erasure_waits_on_for_an_upload_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's replay after a Postgres restore reads the held scope with the held
    documents that name an original of the user's upload records: another writer's
    document is one of its addresses. Where a `waiting` row of the erasure names that
    address the filter by address keeps it and no other, and carries the original as one
    whose upload record stays. A Postgres statement on documents then leaves out that
    address alone, so the user's rows at every other address go, and the one on the
    user's upload records takes each but the record of that original."""
    from server.erasure.store import steps_held, steps_pg
    from server.knowledge.domain.legal_holds import originals_sql

    reads = _two_held_addresses(monkeypatch, [(_REPLAYED, *_THEIRS, "waiting")])
    listed = steps_held._read  # ClickHouse lists `_LISTED` among the scope's
    recorded: list[Any] = []

    async def read(sql: str, params: Any, **k: Any) -> list[dict[str, Any]]:
        if sql == originals_sql(held=True, stored=True):  # what the held documents name
            return [{"namespace": _UPLOADED[0], "sha": _UPLOADED[1]}]
        if "{recorded:Array(Tuple(String, String))}" in sql:
            recorded.append(params["recorded"])
            return [{"namespace": _THEIRS[0], "source_uri": _THEIRS[1], "stag": "source:plans"}]
        return await listed(sql, params, **k)

    async def upload_record(*_a: Any, **_k: Any) -> list[tuple[str, str]]:
        return [_UPLOADED]

    monkeypatch.setattr(steps_held, "_read", read)
    monkeypatch.setattr(steps_held, "_own_postgres_originals", upload_record)
    seen = _filters_seen(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    status, _ = _recorded_replay(monkeypatch, "postgres", scope_type="user_id", scope_value="u")
    assert status == "completed"

    kept = DocFilter(
        mode="exclude",
        docs=(_THEIRS,),
        namespaces=("legal",),
        held_blobs=(_UPLOADED,),
        by_address=True,
    )
    steps = ("pg_knowledge.delete", "pg_document_catalog.delete", "document_people.scrub")
    assert {name: f for name, f in seen.items() if f is not None} == dict.fromkeys(steps, kept)
    # Each step reads the scope: the records cut to the kept original, then the wait rows
    # at every held address, the other writer's among them.
    assert recorded == [[_UPLOADED]] * len(steps)
    held = [_LISTED, _OWED, _THEIRS]
    asked = {"org": "o", "eid": _REPLAYED, "pairs": held}
    bound = _completed()["completed_at"] + timedelta(seconds=1)
    assert reads == [asked] * len(steps) + [{"named before": bound, "pairs": held}]
    assert steps_pg._pg_doc_filter(kept) == (
        " AND NOT (namespace, source_uri) IN (SELECT * FROM unnest($3::text[], $4::text[]))",
        [[_THEIRS[0]], [_THEIRS[1]]],
    )
    assert steps_pg._pg_upload_filter(kept, 3) == (
        steps_pg._not_held_originals(3),
        [[_UPLOADED[0]], [_UPLOADED[1]]],
    )


def _owed_held_heads(
    monkeypatch: pytest.MonkeyPatch, committed: dict[str, datetime]
) -> list[dict[str, Any]]:
    """The erasure's own read of its held scope, over a restored ClickHouse that lists
    no held document of it and a Postgres whose held heads, each owed by a delivery,
    are `committed`: each one's address and the time of its one commit, which is also
    when its text was written and when its address first had a head. A read with a
    bound, its last argument, is answered by that time; which heads the statement takes
    by a head's other times is `tests/integration/test_restore_reconcile.py`'s. The
    wait rows written."""
    from server.core import pg
    from server.erasure.store import steps_held
    from server.knowledge.domain.legal_holds import HeldSet

    held_scope = steps_held.held_scope
    written = _holds(monkeypatch)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)  # the erasure's own read

    async def read(sql: str, params: Any, **_k: Any) -> list[dict[str, Any]]:
        # ClickHouse lists no held document of the scope; it hashes the addresses asked.
        return [{"k": 12}] * len(params["pairs"]) if "cityHash64(p.1, p.2)" in sql else []

    async def held_sets(*_a: Any, **_k: Any) -> dict[str, HeldSet]:
        return {"legal": HeldSet(sources={"plans": (1,)}, docs={})}

    async def heads(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM loom.document_uploaders" in sql:  # a user's upload records: none
            return []
        if "sha FROM loom.knowledge_deliveries" in sql:  # the heads name no original
            return []
        if "octet_length(v)" in sql:  # no name longer in bytes than in characters
            return []
        assert "FROM loom.knowledge_heads h " in sql
        before = args[-1] if "h.committed_at < " in sql else None
        head = {"namespace": "legal", "tags": ["source:plans"], "blob_path": ""}
        # Every held head is answered: the bound is in the column that says which are
        # the scope's, as the statement computes it.
        return [
            {
                **head,
                "source_uri": uri,
                "artifact_sha256": "",
                "mine": before is None or at < before,
                "theirs": False,
            }
            for uri, at in committed.items()
        ]

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(steps_held, "_read", read)
    monkeypatch.setattr(steps_held, "held_sets", held_sets)
    monkeypatch.setattr(pg, "fetch", heads)
    _steps(monkeypatch, [])
    return written


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES[:2])
def test_a_clickhouse_replay_passes_its_bound_to_the_read_of_the_owed_held_heads(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """After a ClickHouse restore every head committed since the point is owed to
    ClickHouse again. The replay's record passes the bound of its name rewrite, the
    second after the one its erasure completed in, to the read of the held heads a
    delivery still owes, and writes a `waiting` row for the heads that read takes: one
    written and committed in the erasure's second, and not one written and committed in
    the next. A run of the erasure gives no bound and records both."""
    from server.erasure.app import saga_steps

    completed = datetime(2026, 1, 2, 9, 30, 15, 250_000)
    committed = {
        "doc://same-second": datetime(2026, 1, 2, 9, 30, 15, 900_000, tzinfo=UTC),
        "doc://next-second": datetime(2026, 1, 2, 9, 30, 16, tzinfo=UTC),
    }
    written = _owed_held_heads(monkeypatch, committed)
    status, _ = _recorded_replay(
        monkeypatch,
        "clickhouse",
        scope_type=scope_type,
        scope_value=scope_value,
        completed_at=completed,
    )
    assert status == "completed"
    assert [row["source_uri"] for row in written] == ["doc://same-second"]

    written.clear()
    record = saga_steps.record_held_waits(
        "o", scope_type, scope_value, erasure_id=_REPLAYED, reference=""
    )
    assert asyncio.run(record) == 2
    assert sorted(row["source_uri"] for row in written) == [
        "doc://next-second",
        "doc://same-second",
    ]


_COVERED = ("legal", "doc://kept", "plans", "", "")  # a head the replayed erasure covered


def _covered_heads(
    monkeypatch: pytest.MonkeyPatch, answer: Any = (_COVERED,)
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A scope with no active hold, whose read of the heads its erasure covered answers
    `answer` under a bound and no head without one, as the read does, or raises `answer`
    when it is an error. The read of the held scope answers the heads it is handed as
    `covered` as the scope's held documents, and no hold covers them. The wait rows
    written, and the calls of the two reads: the scope kind and the two times the read
    of the covered heads is given, or the heads the held scope is handed."""
    from server.erasure.store import steps_held
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    written = _holds(monkeypatch)
    calls: list[dict[str, Any]] = []

    async def scope_holders(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        return [], {}

    async def covered_heads(
        _org: str,
        scope_type: str,
        _scope: Any,
        *,
        before: datetime | None,
        in_force_from: datetime | None,
    ) -> list[Any]:
        calls.append({"read": scope_type, "before": before, "in_force_from": in_force_from})
        if isinstance(answer, Exception):
            raise answer
        return [] if before is None else list(answer)

    async def held_scope(*_a: Any, covered: Any = (), **_k: Any) -> HeldScope:
        calls.append({"covered": tuple(covered)})
        return HeldScope(
            namespaces=tuple(sorted({head[0] for head in covered})),
            docs=tuple(head[:3] for head in covered),
            doc_keys=tuple(range(12, 12 + len(covered))),
        )

    async def no_hold(*_a: Any, **_k: Any) -> HeldSet:
        return HeldSet(sources={}, docs={})

    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "covered_heads", covered_heads)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)
    monkeypatch.setattr(legal_holds, "held_set", no_hold)
    return written, calls


def _beside_holds_in_a_clickhouse_replay(scope_type: str) -> set[str]:
    """The steps a replay of the scope runs beside holds after a ClickHouse restore."""
    from server.erasure.app.saga_steps import DOCUMENT_STEPS

    wrapped = DOCUMENT_STEPS - {"chunk_vectors.drop"}
    return {n for n, _ in replay._replayed(scope_type, "clickhouse")} & wrapped


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES)
def test_a_clickhouse_replay_keeps_and_records_a_head_its_erasure_covered_with_no_active_hold(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """After a ClickHouse restore, in a scope with no active hold, a replay whose read of
    the heads its erasure covered answers one head runs each document step it runs
    beside holds under the filter that leaves that head's address out, hands the head
    to the read of the held scope as `covered`, and its record writes one `waiting` row
    for the address with an empty hold list. Every other step runs under no filter."""
    written, calls = _covered_heads(monkeypatch)
    seen = _filters_seen(monkeypatch)
    status, _ = _recorded_replay(
        monkeypatch, "clickhouse", scope_type=scope_type, scope_value=scope_value
    )
    assert status == "completed"
    assert set(seen) == {n for n, _ in replay._replayed(scope_type, "clickhouse")}
    beside = {name: f for name, f in seen.items() if f is not None}
    assert set(beside) == _beside_holds_in_a_clickhouse_replay(scope_type)
    for f in beside.values():
        assert (f.mode, f.doc_keys) == ("exclude", ((12,),))
        assert (f.docs, f.namespaces) == ((("legal", "doc://kept"),), ("legal",))
    # One read of the held scope a step, and the record's.
    handed = [c["covered"] for c in calls if "covered" in c]
    assert handed == [(_COVERED,)] * (len(beside) + 1)
    (row,) = written
    assert (row["namespace"], row["source_uri"], row["state"]) == ("legal", "doc://kept", "waiting")
    assert str(row["erasure_id"]) == _open([])["id"] and row["hold_ids"] == []
    assert row["scope_type"] == scope_type and row["source_name"] == "plans"
    assert row["user_id"] == ("u" if scope_type == "user_id" else "-")


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES[:2])
def test_a_clickhouse_replay_whose_covered_heads_cannot_be_read_fails_its_first_document_step(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """A replay after a ClickHouse restore whose read of the heads its erasure covered
    fails ends at its first document step, before any of that step's statements: the
    steps before it ran, no document step did, no wait row is written, and the pending
    row is the one checkpoint, so a run again of the reconcile takes the erasure up."""
    from server.erasure.app.saga_steps import ErasureStepError
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    written, _ = _covered_heads(monkeypatch, HoldsUnreadable("TimeoutError"))
    order: list[str] = []
    _steps(monkeypatch, order)
    raised, checkpoints = _recorded_replay(
        monkeypatch, "clickhouse", scope_type=scope_type, scope_value=scope_value
    )
    first = "chunks.supersede"
    assert isinstance(raised, ErasureStepError) and raised.step == first
    assert isinstance(raised.cause, HoldsUnreadable) and str(raised) == f"{first}: HoldsUnreadable"
    ran = [n for n, _ in replay._replayed(scope_type, "clickhouse")]
    assert order == ran[: ran.index(first)]
    assert [c.get("status") for c in checkpoints] == ["failed"]
    assert written == []


@pytest.mark.legal_holds
@pytest.mark.parametrize("scope_type, scope_value", _HELD_SCOPES[:2])
def test_a_clickhouse_replay_gives_its_bound_to_each_read_of_the_heads_its_erasure_covered(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Each document step a replay after a ClickHouse restore runs beside holds, and its
    record, give the read of the heads the erasure covered the replay's bound, the
    second after the one the erasure completed in, and the time its holds count from,
    the second before the erasure was requested. The record of an erasure's own run
    gives neither and writes no row, and a replay after a Postgres restore never calls
    the read."""
    from server.erasure.app import saga_steps

    _, calls = _covered_heads(monkeypatch)
    _filters_seen(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    times = {
        "requested_at": datetime(2026, 1, 2, 9, 30, 10, 500_000),
        "completed_at": datetime(2026, 1, 2, 9, 30, 15, 250_000),
    }
    entry = {"scope_type": scope_type, "scope_value": scope_value, **times}
    status, _ = _recorded_replay(monkeypatch, "clickhouse", **entry)
    assert status == "completed"
    kind = "user_id" if scope_type == "user_id" else "namespace"
    asked = {
        "read": kind,
        "before": datetime(2026, 1, 2, 9, 30, 16),
        "in_force_from": datetime(2026, 1, 2, 9, 30, 9, 500_000),
    }
    steps = _beside_holds_in_a_clickhouse_replay(scope_type)
    assert [c for c in calls if "read" in c] == [asked] * (len(steps) + 1)

    calls.clear()
    record = saga_steps.record_held_waits(
        "o", scope_type, scope_value, erasure_id=_REPLAYED, reference=""
    )
    assert asyncio.run(record) == 0
    assert calls == [{"read": kind, "before": None, "in_force_from": None}]

    calls.clear()
    status, _ = _recorded_replay(monkeypatch, "postgres", **entry)
    assert status == "completed"
    assert calls == []


def test_a_scope_read_by_its_caller_takes_no_bound_of_covered_heads() -> None:
    """`beside_holds` reads the heads an erasure covered with the scope it reads itself:
    a caller that hands in a held scope and a bound is refused before the step runs."""
    from server.erasure.app import saga_steps

    async def run() -> int:
        raise AssertionError("the step ran")

    step = saga_steps.beside_holds(
        "o", "namespace", "legal", run, held=_HELD_DOCS, spellings=[], covered_before=_now()
    )
    with pytest.raises(TypeError, match="takes no bound"):
        asyncio.run(step)


@pytest.mark.legal_holds  # the erasure's own read of the covered heads, not the suite's stand-in
@pytest.mark.parametrize("scope_type, scope", [("user_id", "u"), ("namespace", "legal")])
def test_covered_heads_the_store_cannot_read_are_unreadable_holds(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope: str
) -> None:
    """Under a bound, a read of the heads an erasure covered that fails in the store is
    `HoldsUnreadable` naming the failure's type, never an answer of no head: an unread
    head may be a document the erasure waits on. With no bound the store is not read
    and no head is answered, and a bound with no time for its holds to count from is
    refused before the read."""
    from server.erasure.store import steps_held, steps_pg
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    async def unreachable(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("no route to the store")

    def read(before: datetime | None, in_force_from: datetime | None) -> list[Any]:
        return asyncio.run(
            steps_held.covered_heads(
                "o", scope_type, scope, before=before, in_force_from=in_force_from
            )
        )

    monkeypatch.setattr(steps_pg, "covered_heads", unreachable)
    with pytest.raises(HoldsUnreadable) as e:
        read(_now(), _now())
    assert str(e.value) == "ConnectionError"
    assert read(None, None) == []
    with pytest.raises(TypeError, match="comes with the time its holds count from"):
        read(_now(), None)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_no_ledger_read_that_resumes_or_requeues_returns_a_pending_replay() -> None:
    """Of a pending replay, an ordinary failed saga and an abandoned one, the recovery
    worker's reads and `still_open` return the ones they act on, never the pending one."""
    from server.erasure.domain.failure_reason import (
        ABANDONED_REASON_PREFIX,
        REPLAY_PENDING_REASON,
        caller_reason,
    )
    from server.erasure.store import ledger

    rows = {
        "00000000-0000-0000-0000-00000000000a": (REPLAY_PENDING_REASON, 1),
        "00000000-0000-0000-0000-00000000000b": ("memory.tombstone: TIMEOUT", 1),
        "00000000-0000-0000-0000-00000000000c": (f"{ABANDONED_REASON_PREFIX}5) exceeded", 5),
    }
    values = ", ".join(
        f"('{id}', 'o', 'user_id', 'u', 'failed', '{reason}', {attempts}, 1, "
        "now() - INTERVAL 1 HOUR)"
        for id, (reason, attempts) in rows.items()
    )
    setup = [
        clickhouse_local.ddl("erasure_requests"),
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, "
        f"failure_reason, attempts, version, last_checkpoint_at) VALUES {values}",
    ]

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            return clickhouse_local.run(setup, sql, params)

    def ids(found: list[Any]) -> list[str]:
        return sorted(str(r["id"])[-1] for r in found)

    reads = {"st": 60, "ma": 5, "bs": 10}
    stuck = ledger.list_stuck_in_progress(
        stale_threshold_seconds=reads["st"],
        max_attempts=reads["ma"],
        batch_size=reads["bs"],
        ch=_CH(),
    )
    exhausted = ledger.list_unabandoned_exhausted(
        stale_threshold_seconds=reads["st"], max_attempts=1, batch_size=reads["bs"], ch=_CH()
    )
    assert ids(asyncio.run(stuck)) == ["b"]
    assert ids(asyncio.run(exhausted)) == ["b"]  # the abandoned one is already terminal
    assert ids(asyncio.run(ledger.still_open(ch=_CH()))) == ["b"]
    # A requester reads the reason whole.
    assert caller_reason(REPLAY_PENDING_REASON) == REPLAY_PENDING_REASON


def test_re_verify_neither_counts_nor_resumes_a_pending_replay(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its census would count the user's writes made after the erasure, and a resume
    would delete them: `loom reconcile` owns it."""
    import argparse

    from server.cli import hygiene
    from server.erasure.app import saga
    from server.erasure.domain.failure_reason import REPLAY_PENDING_REASON
    from server.erasure.store import census, ledger
    from server.erasure.store import health as erasure_health

    row = {**_open([]), "failure_reason": REPLAY_PENDING_REASON, "actor": "loom-reconcile"}

    async def failed(**kw: Any) -> list[Any]:
        return [row]

    async def never(*a: Any, **k: Any) -> Any:
        raise AssertionError("re-verify counted or resumed a pending replay")

    monkeypatch.setattr(ledger, "list_failed_requests", failed)
    monkeypatch.setattr(census, "evidence_census", never)
    monkeypatch.setattr(saga, "run_saga", never)

    async def gauges(**kw: Any) -> dict[str, int]:
        return {"orphan_entity_vectors": 0, "orphan_graph_namespaces": 0}

    monkeypatch.setattr(erasure_health, "integrity_counts", gauges)
    args = argparse.Namespace(
        purge=False,
        completed_since=None,
        org="",
        id=[],
        orphan_graph=False,
        resume=True,
        skip_external=False,
    )
    assert asyncio.run(hygiene._re_verify_run(object(), args)) == 1
    assert REPLAY_PENDING_REASON in capsys.readouterr().out


def test_a_replay_skips_the_steps_the_restored_copy_shows_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saga was still running at the point: a step done before it has its effect in
    the restored copy, and run again it would delete what the user wrote after it."""
    from server.erasure.app.saga_steps import USER_STEPS

    ran = [n for n, _ in USER_STEPS if n not in PG_AUTHORITY_STEPS | CH_AUTHORITY_STEPS]
    done = ran[:3]
    order, checkpoints, _ = _clickhouse_replay(monkeypatch, fail=False, done=done)
    assert checkpoints[0]["steps_completed"] == sorted(done)  # kept for a run again
    assert [n for n in order if n in ran] == ran[3:]

    order, _, status = _postgres_replay_of(monkeypatch, marked={"pg_memory.delete"})
    assert status == "completed"
    # Between the open row and the name rewrite, which reads the holds first: every
    # Postgres step but the marked one.
    assert order[-3:-1] == ["holds", "names"]
    assert set(order[2:-3]) == (replay.PG_STEPS & _names(USER_STEPS)) - {"pg_memory.delete"}


def test_a_postgres_step_is_marked_in_the_transaction_it_commits() -> None:
    """`_mark_step` writes on the step's own connection, under the running saga and
    step; outside a saga it writes nothing."""
    from server.erasure.store import mutations, steps_pg

    class _Conn:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple[Any, ...]]] = []

        async def execute(self, sql: str, *args: Any) -> str:
            self.calls.append((sql, args))
            return "UPDATE 1"

    conn = _Conn()
    asyncio.run(steps_pg._mark_step(conn, "o"))
    assert conn.calls == []
    saga = "00000000-0000-0000-0000-000000000001"
    with mutations.saga_scope(saga), mutations.step_scope("pg_memory.delete"):
        asyncio.run(steps_pg._mark_step(conn, "o"))
    ((sql, args),) = conn.calls
    assert "array_append(pg_steps" in sql
    assert args[0] == "o" and str(args[1]) == saga and args[2] == "pg_memory.delete"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_erasure_completed_in_the_points_second_is_replayed() -> None:
    """`completed_at` keeps whole seconds: one stored at the point's second completed at
    or after it as often as before."""
    from server.erasure.store import ledger

    setup = [
        clickhouse_local.ddl("erasure_requests"),
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, "
        "completed_at, version) VALUES ('00000000-0000-0000-0000-00000000000a', 'o', "
        "'user_id', 'u', 'completed', '2026-01-02 12:00:00', 1), "
        "('00000000-0000-0000-0000-00000000000b', 'o', 'user_id', 'u', 'completed', "
        "'2026-01-02 11:59:59', 1)",
    ]

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            return clickhouse_local.run(setup, sql, params)

    point = datetime(2026, 1, 2, 12, 0, 0, 500_000, tzinfo=UTC)
    rows = asyncio.run(ledger.completed_since(point, ch=_CH()))
    assert [str(r["id"])[-1] for r in rows] == ["a"]


@pytest.mark.parametrize("restored", ["clickhouse", "postgres"])
def test_a_requeue_keeps_the_postgres_steps_the_authority_records(
    monkeypatch: pytest.MonkeyPatch, restored: str
) -> None:
    """After a ClickHouse restore the live Postgres holds what its committed steps did;
    after a Postgres restore the copy's marks say which committed before the point, a
    mark landing before ClickHouse's checkpoint names its step."""
    from server.erasure.store import pg_ledger

    written: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        written.append(kw)

    async def record(row: Any) -> None:
        return None

    async def marked(org: str, erasure_id: str) -> set[str]:
        return {"pg_memory.delete", "pg_knowledge.delete"}

    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", marked)
    entry = {**_open(["pg_memory.delete"]), "pg_steps": ["pg_memory.delete"]}
    asyncio.run(replay.requeue(entry, restored, _now()))  # type: ignore[arg-type]
    (ck,) = written
    if restored == "clickhouse":
        assert ck["steps_completed"] == ["pg_memory.delete"]
    else:  # marked in the copy, though ClickHouse's checkpoint had not named it yet
        assert ck["steps_completed"] == ["pg_knowledge.delete", "pg_memory.delete"]


def test_the_postgres_ledger_splits_the_erasures_a_clickhouse_restore_left_unended_at_the_days_the_worker_resumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The erasures a ClickHouse restored to `point` left unended are those with no
    terminal state and those abandoned from the point's whole second on. The open ones
    are those of them requested within the days the recovery worker resumes, less a day:
    one statement, bound to the point. The ledger's other list is the rest of them, in
    one statement too."""
    from server.erasure.store import pg_ledger
    from server.erasure.store.ledger import LIVE_LEDGER

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    point = _now()
    # The recovery worker's reads take 89 days of requests, six of a session erasure's.
    assert LIVE_LEDGER == (
        "requested_at > now() - INTERVAL 89 DAY "
        "AND (scope_type != 'session' OR requested_at > now() - INTERVAL 6 DAY)"
    )
    # 88 days and five, as elapsed hours: a day inside each bound of the worker's read.
    resumed = (
        "requested_at > now() - interval '2112 hours' "
        "AND (scope_type <> 'session' OR requested_at > now() - interval '120 hours')"
    )
    since = "abandoned_at >= date_trunc('second', $1::timestamptz)"
    assert asyncio.run(pg_ledger.still_open(point)) == []
    assert asyncio.run(_past_recovery(point)) == []
    assert [sql.split(" FROM ")[1] for sql, _args in sent] == [
        f"loom.erasure_ledger WHERE completed_at IS NULL AND (abandoned_at IS NULL OR {since}) "
        f"AND {resumed} ORDER BY requested_at, org, id",
        f"loom.erasure_ledger WHERE completed_at IS NULL AND (abandoned_at IS NULL OR {since}) "
        f"AND NOT ({resumed}) ORDER BY requested_at, org, id",
    ]
    assert [args for _sql, args in sent] == [(point,), (point,)]


def test_the_open_erasures_after_a_clickhouse_restore_are_read_with_the_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a ClickHouse restore the open erasures are the Postgres ledger's, read with
    the point; after a Postgres restore they are ClickHouse's, and the Postgres ledger is
    not read."""
    from server.erasure.store import ledger, pg_ledger

    asked: list[tuple[Any, ...]] = []

    async def of_postgres(point: datetime) -> list[dict[str, Any]]:
        asked.append(("postgres ledger", point))
        return [{"id": "e1"}]

    async def of_clickhouse() -> list[dict[str, Any]]:
        asked.append(("clickhouse ledger",))
        return [{"id": "e2"}]

    monkeypatch.setattr(pg_ledger, "still_open", of_postgres)
    monkeypatch.setattr(ledger, "still_open", of_clickhouse)
    point = _now()
    assert asyncio.run(replay.still_open("clickhouse", point)) == [{"id": "e1"}]
    assert asyncio.run(replay.still_open("postgres", point)) == [{"id": "e2"}]
    assert asked == [("postgres ledger", point), ("clickhouse ledger",)]


def test_the_erasures_a_reconcile_leaves_to_the_operator_are_read_from_the_other_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a ClickHouse restore the erasures a reconcile leaves to the operator are the
    Postgres ledger's, those requested before the days the recovery worker resumes; after
    a Postgres restore they are those ClickHouse records as abandoned since the point.
    Neither reads the restored store's list."""
    from server.erasure.store import ledger, pg_ledger

    asked: list[tuple[str, datetime]] = []

    async def of_postgres(point: datetime) -> list[dict[str, Any]]:
        asked.append(("postgres ledger", point))
        return [{"id": "e1"}]

    async def of_clickhouse(point: datetime) -> list[dict[str, Any]]:
        asked.append(("clickhouse ledger", point))
        return [{"id": "e2"}]

    monkeypatch.setattr(pg_ledger, "past_recovery", of_postgres)
    monkeypatch.setattr(ledger, "abandoned_since", of_clickhouse)
    point = _now()
    assert asyncio.run(replay.left_to_the_operator("clickhouse", point)) == [{"id": "e1"}]
    assert asyncio.run(replay.left_to_the_operator("postgres", point)) == [{"id": "e2"}]
    assert asked == [("postgres ledger", point), ("clickhouse ledger", point)]


@pytest.mark.parametrize(
    ("restored", "authority"), [("clickhouse", True), ("postgres", True), ("clickhouse", False)]
)
def test_a_requeue_clears_the_abandonment_of_the_ledger_row_after_its_checkpoint(
    monkeypatch: pytest.MonkeyPatch, restored: str, authority: bool
) -> None:
    """Under the Postgres authority a requeue clears an abandonment of the erasure's
    ledger row after its `in_progress` checkpoint, after a restore of either store: the
    row of an erasure left to the recovery worker reads open. After a ClickHouse restore
    the checkpoint names the Postgres steps the ledger row records, with its attempts
    counted from one. An entry from the governance journal, with no Postgres authority,
    has no ledger row."""
    from server.erasure.store import pg_ledger

    calls: list[tuple[Any, ...]] = []

    async def checkpoint(**kw: Any) -> None:
        calls.append(("checkpoint", kw["status"], kw["steps_completed"], kw["row"]["attempts"]))

    async def reopen(org: str, erasure_id: str) -> None:
        calls.append(("reopen", org, erasure_id))

    async def record(row: Any) -> None:
        calls.append(("record",))

    async def marked(org: str, erasure_id: str) -> set[str]:
        return {"pg_memory.delete"}

    monkeypatch.setattr(pg, "enabled", lambda: authority)
    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(pg_ledger, "reopen", reopen)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "pg_steps", marked)
    entry = {**_open([]), "abandoned_at": _now(), "pg_steps": ["pg_memory.delete"]}
    asyncio.run(replay.requeue(entry, restored, _now()))  # type: ignore[arg-type]
    attempts = 1 if restored == "clickhouse" else entry["attempts"]
    running = ("checkpoint", "in_progress", ["pg_memory.delete"], attempts)
    ended = [running, ("reopen", "o", entry["id"])] if authority else [running]
    assert calls[-len(ended) :] == ended
    assert [c for c in calls if c[0] == "reopen"] == ended[1:]


def _ledger_around_a_point() -> tuple[list[str], datetime]:
    """`loom.erasure_requests` with six rows of org `o`, each scope named for its state
    and whether its last checkpoint is an hour before or after the point; and the point."""
    from server.erasure.domain.failure_reason import (
        ABANDONED_REASON_PREFIX,
        REPLAY_PENDING_REASON,
    )

    before, after = "2026-01-02 11:00:00", "2026-01-02 13:00:00"
    abandoned = f"{ABANDONED_REASON_PREFIX}5) exceeded"
    rows = {
        "abandoned after": ("failed", abandoned, after),
        "abandoned before": ("failed", abandoned, before),
        "pending before": ("failed", REPLAY_PENDING_REASON, before),
        "failed after": ("failed", "a step failed", after),
        "completed after": ("completed", "", after),
        "running after": ("in_progress", "", after),
    }
    setup = [
        clickhouse_local.ddl("erasure_requests"),
        *(
            "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, "
            f"failure_reason, last_checkpoint_at, version) VALUES (generateUUIDv4(), 'o', "
            f"'namespace', '{value}', '{status}', '{reason}', '{at}', 1)"
            for value, (status, reason, at) in rows.items()
        ),
    ]
    return setup, datetime(2026, 1, 2, 12, 0, 0, 500_000, tzinfo=UTC)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_erasures_stopped_since_the_point_are_those_abandoned_since_and_any_pending() -> None:
    """Fails when the copy after a Postgres restore leaves out an erasure no reconcile
    runs whose captures may have run after the point: one abandoned since the point, or
    one a replay left pending, whose row is written before the steps it runs. One
    abandoned before the point captured before it; a completed, failed or running one is
    listed with the erasures run again or requeued."""
    from server.erasure.store import ledger

    setup, point = _ledger_around_a_point()
    stopped = asyncio.run(ledger.stopped_since(point, ch=clickhouse_local.LocalCH(*setup)))
    assert sorted(r["scope_value"] for r in stopped) == ["abandoned after", "pending before"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_erasures_abandoned_since_the_point_are_those_out_of_attempts_after_it() -> None:
    """The list a Postgres restore's reconcile prints: the rows abandoned (out of attempts)
    since the point, from the point's whole second, oldest request first, with the fields
    a line names. One abandoned before the point, one a replay left pending and a
    completed, failed or running one are not in it."""
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX

    setup, point = _ledger_around_a_point()
    # Two more abandoned rows, requested before the six, written as one part: a part keeps
    # its rows in the order of their ids, and the older request holds the higher id.
    more = (
        (1, "abandoned later", "2026-01-02 14:00:00", "1 HOUR"),
        (2, "abandoned in the second of the point", "2026-01-02 12:00:00", "1 DAY"),
    )
    setup.append(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, "
        "failure_reason, requested_at, last_checkpoint_at, version) VALUES "
        + ", ".join(
            f"('00000000-0000-0000-0000-00000000000{n}', 'o', 'namespace', '{value}', "
            f"'failed', '{ABANDONED_REASON_PREFIX}5) exceeded', now() - INTERVAL {age}, "
            f"'{at}', 1)"
            for n, value, at, age in more
        )
    )
    # The real read: the autouse fixture stubs `ledger.abandoned_since`.
    rows = asyncio.run(_abandoned_since(point, ch=clickhouse_local.LocalCH(*setup)))
    assert [r["scope_value"] for r in rows] == [
        "abandoned in the second of the point",
        "abandoned later",
        "abandoned after",
    ]
    assert {(r["org"], r["scope_type"]) for r in rows} == {("o", "namespace")}
    assert all(r["id"] for r in rows)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_restored_ledger_is_trusted_only_before_the_point_or_from_the_reconcile() -> None:
    """A `BACKUP` copies its tables one after another from its start: a row checkpointed
    after it may be restored without its deletes in a table copied earlier. A step a
    census reopened is not done."""
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX

    def row(
        k: str,
        version: int,
        status: str,
        at: str,
        *,
        actor: str = "human:r",
        reason: str = "",
        steps: str = "[]",
        residue: str = "",
    ) -> str:
        return (
            f"('00000000-0000-0000-0000-00000000000{k}', 'o', 'user_id', 'u', '{status}', "
            f"'{reason}', '{at}', {steps}, '{residue}', '{actor}', {version}, '{at}')"
        )  # fmt: skip

    before, after = "2026-01-02 11:00:00", "2026-01-02 13:00:00"
    rows = [
        # a: running before the point, completed after it by the saga: not trusted.
        row("a", 1, "in_progress", before, steps="['memory.retire', 'agent_events.scrub']",
            residue='{"loom.memory": 2}'),
        row("a", 2, "completed", after),
        # b: completed by a run of the reconcile, after the point: trusted.
        row("b", 1, "completed", after, actor="loom-reconcile"),
        # c: abandoned before the point.
        row("c", 1, "failed", before, reason=f"{ABANDONED_REASON_PREFIX}5) exceeded"),
        # d: only after the point.
        row("d", 1, "completed", after),
        # e: a saga a reconcile requeued, which the recovery worker completed after the
        # point: its rows name the worker, and are not trusted.
        row("e", 1, "completed", after, actor="erasure-recovery-worker"),
    ]  # fmt: skip
    # One insert per row, merges stopped: each checkpoint is its own row, as the saga
    # writes them, until a merge keeps only the latest.
    setup = [
        clickhouse_local.ddl("erasure_requests"),
        "SYSTEM STOP MERGES loom.erasure_requests",
        *(
            "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, "
            "failure_reason, completed_at, steps_completed, residue, actor, version, "
            f"last_checkpoint_at) VALUES {r}"
            for r in rows
        ),
    ]

    class _CH:
        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            got = clickhouse_local.run(setup, sql, params)
            return got[0] if got else None

    def trusted(k: str) -> Any:
        # The real read: the autouse fixture stubs `ledger.trusted_row`.
        return asyncio.run(
            _trusted_row(
                "o",
                f"00000000-0000-0000-0000-00000000000{k}",
                before=datetime(2026, 1, 2, 12, 0, 0, 500_000),
                actor="loom-reconcile",
                ch=_CH(),
            )
        )

    a = trusted("a")
    assert a["status"] == "in_progress"
    assert a["done"] == {"agent_events.scrub"}  # the residue's owner runs again
    assert trusted("b")["status"] == "completed"
    assert trusted("c")["status"] == "abandoned"
    assert trusted("d") is None
    assert trusted("e") is None


def test_a_resumed_saga_registers_its_ledger_row_and_unmarks_what_its_census_reopens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from server.core import pg
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from server.erasure.store import pg_ledger

    calls: list[Any] = []

    async def noop(*a: Any, **k: Any) -> None:
        return None

    async def record(row: Any) -> None:
        calls.append(("record", str(row["id"])))

    async def unmark(org: str, erasure_id: str, steps: Any) -> None:
        calls.append(("unmark", list(steps)))

    async def user_saga(
        org: str, user_id: str, *, completed: Any, row: Any, verify: Any
    ) -> list[Any]:
        calls.append(("steps", completed & {"pg_memory.delete", "memory.refusals.delivered"}))
        verify.update({"per_table": {}, "count": 0, "verified_at": datetime(2026, 1, 1)})
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "verify_deployment", noop)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "unmark_steps", unmark)
    monkeypatch.setattr(pg_ledger, "complete", noop)
    monkeypatch.setattr(saga, "_saga_user_id", user_saga)
    monkeypatch.setattr(saga, "checkpoint", noop)
    monkeypatch.setattr(saga.audit, "emit", noop)
    erasure_id = "00000000-0000-0000-0000-000000000001"
    asyncio.run(
        saga.run_saga(
            input=ErasureRequestInput(
                org="o", scope_type="user_id", scope_value="u", requester="r"
            ),
            row={"id": erasure_id, "org": "o", "actor": "human:r"},  # type: ignore[typeddict-item]
            erasure_id=erasure_id,
            requested_at=datetime(2026, 1, 1),
            previously_completed={"pg_memory.delete", "memory.refusals.delivered"},
            residue=json.dumps({"pg:loom.memory_current": 1}),
        )
    )
    # The capture after `pg_memory.delete`'s wait runs again with it.
    assert calls == [("record", erasure_id), ("unmark", ["pg_memory.delete"]), ("steps", set())]


@pytest.mark.parametrize("ended", ["completed", "abandoned"])
def test_a_requeue_marks_the_ledger_row_of_an_erasure_the_restored_row_ended(
    monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """The Postgres ledger missed how the erasure ended (`saga._complete_ledger_row`,
    `recovery._abandon`): the restored ClickHouse row says so, and it is not run again.
    With no Postgres authority (an entry from the governance journal) there is no ledger
    row to mark."""
    from server.core import pg
    from server.erasure.store import ledger, pg_ledger

    marked: list[Any] = []

    async def restored(org: str, erasure_id: str, **kw: Any) -> dict[str, Any]:
        return {"status": ended, "completed_at": datetime(2026, 1, 2), "done": set()}

    def mark(name: str) -> Any:
        async def run(org: str, erasure_id: str, at: datetime) -> None:
            marked.append((name, at))

        return run

    async def no_checkpoint(**kw: Any) -> None:
        raise AssertionError("requeued an erasure that ended")

    async def no_reopen(org: str, erasure_id: str) -> None:
        raise AssertionError("reopened the ledger row of an erasure that ended")

    monkeypatch.setattr(ledger, "trusted_row", restored)
    monkeypatch.setattr(pg_ledger, "complete", mark("completed"))
    monkeypatch.setattr(pg_ledger, "abandon", mark("abandoned"))
    monkeypatch.setattr(pg_ledger, "reopen", no_reopen)
    monkeypatch.setattr(replay, "checkpoint", no_checkpoint)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    asyncio.run(replay.requeue(_open([]), "clickhouse", _now()))  # type: ignore[arg-type]
    assert marked == []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    asyncio.run(replay.requeue(_open([]), "clickhouse", _now()))  # type: ignore[arg-type]
    assert marked == [(ended, datetime(2026, 1, 2))]


def _held(namespace: str, uri: str, uploaded: str = "") -> dict[str, Any]:
    """A held head as `held_sources` reads it; `uploaded` names an uploaded file."""
    return {
        "org": "o",
        "namespace": namespace,
        "source_uri": uri,
        "uploaded": bool(uploaded),
        "original_filename": uploaded,
    }


def test_a_clickhouse_restore_names_each_knowledge_namespace_to_rechunk(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A document's chunks live in ClickHouse alone, so those of a held head are gone. An
    uploaded file, which `loom rechunk` skips, is named to ingest again instead."""
    from server.memory.app import restore_reconcile

    async def none(*a: Any) -> list[Any]:
        return []

    async def zero(*a: Any) -> int:
        return 0

    async def sources() -> list[dict[str, Any]]:
        many = [_held("big", f"kb://{i}") for i in range(21)]
        odd = _held("docs", "https://h/d?id=1&rev=2 x")
        upload = _held("docs", "kb://deck.pdf", uploaded="Deck.pdf")
        return [_held("docs", "kb://a"), odd, upload, *many]

    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    monkeypatch.setattr(knowledge_reconcile, "hold", _zero_knowledge)
    monkeypatch.setattr(knowledge_reconcile, "publish_held", _zero_knowledge)
    monkeypatch.setattr(knowledge_reconcile, "held_sources", sources)
    since: list[datetime] = []

    async def lost(after: datetime) -> list[dict[str, Any]]:
        since.append(after)
        return [{"org": "o", "namespace": "docs", "source_uri": "kb://sales.xlsx"}]

    monkeypatch.setattr(knowledge_reconcile, "dataset_sources_lost", lost)
    point = _now()
    rc = asyncio.run(cli_restore.reconcile("clickhouse", point, apply=True, ch=_CH(), steps=[]))
    assert rc == 0
    out = capsys.readouterr().out
    # A dataset whose catalog row was written after the point may miss rows until an ingest.
    assert since == [point - pg.write_margin()]
    assert "to ingest again (its datasets may miss rows): org o, namespace docs" in out
    assert "source_uri kb://sales.xlsx" in out
    # A few sources one by one; a namespace with many, whole, saying so.
    assert "loom rechunk --org o --namespace docs --source-uri kb://a --apply" in out
    # Quoted for the shell the operator pastes it into.
    assert "--source-uri 'https://h/d?id=1&rev=2 x' --apply" in out
    assert "loom rechunk --org o --namespace big --apply  (21 sources;" in out
    # An uploaded file is cut from its original: named to ingest again, never to re-chunk.
    assert (
        "to ingest again (an uploaded file, its chunks lost): org o, namespace docs, "
        "source_uri kb://deck.pdf, file Deck.pdf"
    ) in out
    assert "kb://deck.pdf --apply" not in out


def test_an_unread_code_registry_refuses_before_any_write(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], _registry_read: list[bool]
) -> None:
    from server.code.app.index.repo_registry import REGISTRY_UNREAD_MESSAGE
    from server.memory.app import restore_reconcile

    async def none(*a: Any) -> list[Any]:
        return []

    async def no_write(*a: Any, **k: Any) -> Any:
        raise AssertionError("wrote before the registry was read")

    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    monkeypatch.setattr(restore_reconcile, "republish", no_write)
    monkeypatch.setattr(knowledge_reconcile, "hold", no_write)
    _registry_read[0] = False
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 2
    assert capsys.readouterr().err == f"loom reconcile: refused: {REGISTRY_UNREAD_MESSAGE}\n"


@pytest.mark.parametrize("copied", [False, True])
def test_the_repository_mirror_is_rebuilt_once_before_the_registry_read(
    monkeypatch: pytest.MonkeyPatch, copied: bool
) -> None:
    """The registry is read from the head, and a refused read stops the run. A Postgres
    restored to before the head's copy runs the copy whole, so its pass is recorded only
    after its own rebuild of the mirror; once copied, the mirror is rebuilt once from the
    head. Either way the mirror holds no sealed token before the read can stop the run."""
    from server.code.app.index import repo_registry
    from server.core import mode_steps, pg_code_repos
    from server.memory.app import restore_reconcile

    order: list[str] = []

    async def none(*a: Any) -> list[Any]:
        return []

    async def open_steps(steps: list[str]) -> list[str]:
        return [] if copied else list(steps)

    async def run_once(name: str, step: Any) -> int:
        order.append(name)
        if step.clear is not None:
            await step.clear()
        order.append("passed")
        return 0

    async def refused(ch: Any = None) -> bool:
        order.append("read")
        return False

    async def rebuild(ch: Any) -> int:
        order.append("rebuild")
        return 0

    monkeypatch.setattr(replay, "completed_since", none)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", none)
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    monkeypatch.setattr(mode_steps, "run_once", run_once)
    monkeypatch.setattr(repo_registry, "read_registry", refused)
    monkeypatch.setattr(pg_code_repos, "rebuild_mirror", rebuild)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 2
    if copied:
        assert order == ["rebuild", "read"]
    else:
        assert order == [pg_code_repos.STEP, "rebuild", "passed", "read"]


@pytest.mark.parametrize(
    ("restored", "apply", "owed", "parked", "replayed", "rebuilds"),
    [
        ("postgres", True, 1, 0, "completed", 2),
        ("postgres", True, 0, 1, "completed", 2),  # a parked delivery is owed too
        ("postgres", True, 1, 0, "failed", 2),  # whatever the replay did
        ("postgres", True, 0, 0, "completed", 1),
        ("postgres", False, 1, 0, "completed", 0),
        ("clickhouse", True, 1, 0, "completed", 1),
    ],
)
def test_a_postgres_restore_rebuilds_the_registry_mirror_again_once_the_erasures_ran(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restored: str,
    apply: bool,
    owed: int,
    parked: int,
    replayed: str,
    rebuilds: int,
) -> None:
    """A replayed user erasure rewrites registry rows, whose mirror rows only a sender
    lands, and none runs. Fails when an applied Postgres reconcile that ran its erasures
    leaves the mirror owed a delivery, parked or not, or rebuilds it when none is owed, on
    a dry run or after a ClickHouse restore; the second rebuild comes after the erasures
    and before the index reset, and adds its own step time."""
    from server.core import pg_mirrors, pg_registry

    order: list[str] = []
    _erasure_order(monkeypatch, order)
    asked: list[str] = []

    async def rebuild(ch: Any) -> int:
        order.append("rebuild")
        return 4

    async def backlog(table: str) -> pg_mirrors.Backlog:
        asked.append(table)
        return pg_mirrors.Backlog(owed, parked, None)

    async def erase(*a: Any, **k: Any) -> str:
        order.append("erase")
        return replayed

    monkeypatch.setattr(pg_registry, "rebuild_mirror", rebuild)
    monkeypatch.setattr(pg_mirrors, "backlog", backlog)
    monkeypatch.setattr(replay, "replay", erase)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore.reconcile(restored, _now(), apply=apply, ch=_CH(), steps=steps))
    assert rc == (0 if replayed == "completed" else 1)
    ran = [name for name in order if name in ("rebuild", "erase", "requeue", "reset")]
    after = (
        ["erase", "requeue", "rebuild", "reset"] if rebuilds == 2 else ["erase", "requeue", "reset"]
    )
    assert ran == ["rebuild"] * min(rebuilds, 1) + (after if apply else [])
    assert [s.step for s in steps].count("namespaces_mirror") == rebuilds
    line = "namespaces mirror: rebuilt from the Postgres head (4 rows)"
    assert capsys.readouterr().out.count(line) == rebuilds
    assert asked == ([pg_registry.TABLE] if apply and restored == "postgres" else [])


def test_erasures_are_read_from_the_point_and_revisions_from_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure completed before the point is in the restored store: running it again
    would delete what the user wrote after it. Revisions and redactions are read from a
    margin earlier."""
    from server.memory.app import restore_reconcile

    seen: dict[str, datetime] = {}

    async def erasures(restored: str, after: datetime) -> list[Any]:
        seen["erasures"] = after
        return []

    async def redactions(restored: str, after: datetime) -> list[Any]:
        seen["redactions"] = after
        return []

    async def none(*a: Any) -> list[Any]:
        return []

    monkeypatch.setattr(replay, "completed_since", erasures)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", redactions)
    point = _now()
    assert (
        asyncio.run(cli_restore.reconcile("postgres", point, apply=False, ch=_CH(), steps=[])) == 0
    )
    assert seen["erasures"] == point
    assert seen["redactions"] == point - pg.write_margin()


def test_a_failed_entry_does_not_stop_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    """The republication and the redactions run whatever an erasure did."""
    from server.memory.app import restore_reconcile

    order: list[str] = []

    async def completed_since(restored: str, after: datetime) -> list[dict[str, Any]]:
        return [{"id": "e1", "org": "o", "scope_type": "user_id", "scope_value": "u"}]

    async def none(*a: Any) -> list[Any]:
        return []

    async def boom(entry: Any, restored: str, point: datetime) -> str:
        raise RuntimeError("the erasure failed")

    async def zero(ch: Any) -> int:
        return 0

    async def republish(after: datetime, ch: Any) -> restore_backlog.Republished:
        order.append("republish")
        return restore_backlog.Republished(0, 0)

    async def redactions(restored: str, after: datetime) -> list[dict[str, Any]]:
        return [{"memory_id": "m", "version": 1}]

    async def redact(entry: Any, restored: str) -> str:
        order.append("redact")
        return "redacted"

    monkeypatch.setattr(replay, "completed_since", completed_since)
    monkeypatch.setattr(replay, "still_open", none)
    monkeypatch.setattr(replay, "replay", boom)
    monkeypatch.setattr(restore_reconcile, "republish", republish)
    monkeypatch.setattr(knowledge_reconcile, "hold", _zero_knowledge)
    monkeypatch.setattr(knowledge_reconcile, "publish_held", _zero_knowledge)
    monkeypatch.setattr(restore_reconcile, "redactions_lost_by", redactions)
    monkeypatch.setattr(restore_reconcile, "replay_redaction", redact)
    rc = asyncio.run(cli_restore.reconcile("clickhouse", _now(), apply=True, ch=_CH(), steps=[]))
    assert rc == 1
    assert order == ["republish", "redact"]


def test_the_recovery_pass_keeps_the_postgres_ledger_and_marks_an_abandonment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each pass copies ClickHouse's ledger in and sweeps old rows, counting both, and a
    failure there is noted without stopping the pass; an abandoned saga's row is marked
    abandoned, so no reconcile runs it, and one of ClickHouse restored to before the
    abandonment leaves it to the recovery worker or names it for a new request."""
    from server.core import pg
    from server.erasure.app import saga
    from server.erasure.store import pg_ledger
    from server.erasure.workers import recovery

    calls: list[Any] = []

    async def copied(limit: int) -> int:
        return 3

    async def swept(limit: int) -> int:
        return 1

    async def noop(*a: Any, **k: Any) -> None:
        return None

    async def abandon(org: str, erasure_id: str, at: datetime) -> None:
        calls.append(("abandon", org, erasure_id))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "backfill", copied)
    monkeypatch.setattr(pg_ledger, "sweep", swept)
    monkeypatch.setattr(pg_ledger, "abandon", abandon)
    monkeypatch.setattr(recovery.audit, "emit", noop)
    monkeypatch.setattr(saga, "checkpoint", noop)
    result, cfg = recovery.RecoveryResult(), recovery.RecoveryConfig()
    asyncio.run(recovery._keep_pg_ledger(result, cfg))
    assert (result.ledger_copied, result.ledger_swept) == (3, 1)

    async def down(limit: int) -> int:
        raise ConnectionError("the authority is unreachable")

    noted: list[str] = []
    monkeypatch.setattr(pg_ledger, "backfill", down)
    monkeypatch.setattr(recovery.pass_context, "note_failure", lambda e, what: noted.append(what))
    asyncio.run(recovery._keep_pg_ledger(recovery.RecoveryResult(), cfg))
    assert noted == ["erasure.ledger"]

    row = {
        **_open(["memory.tombstone"]),
        "actor": "human:r",
        "requester": "r",
        "urgency": "normal",
        "failure_reason": "",
    }
    asyncio.run(
        recovery._abandon(
            row=row,  # type: ignore[arg-type]
            cfg=cfg,
            result=result,
            attempts=5,
            last_error="",
            completed={"memory.tombstone"},
            verify={},
        )
    )
    assert calls == [("abandon", "o", row["id"])]

    async def ledger_down(*a: Any) -> None:
        raise ConnectionError("the authority is unreachable")

    noted.clear()
    monkeypatch.setattr(pg_ledger, "abandon", ledger_down)
    asyncio.run(
        recovery._abandon(
            row=row,  # type: ignore[arg-type]
            cfg=cfg,
            result=result,
            attempts=5,
            last_error="",
            completed={"memory.tombstone"},
            verify={},
        )
    )
    assert noted == ["erasure.ledger"]  # noted; the next pass's `backfill` copies it


def test_a_request_whose_first_checkpoint_fails_closes_its_ledger_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its caller is told it failed: left open, a reconcile after a ClickHouse restore
    would find it and run it; marked ended, a saga that resumes it could never close it."""
    from server.core import pg
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from server.erasure.store import pg_ledger

    calls: list[str] = []

    async def record(row: Any) -> None:
        calls.append("record")

    async def forget(org: str, erasure_id: str) -> None:
        calls.append("forget")

    async def checkpoint(**kw: Any) -> None:
        raise ConnectionError("ClickHouse refused the insert")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "forget", forget)
    monkeypatch.setattr(saga, "checkpoint", checkpoint)
    with pytest.raises(ConnectionError):
        asyncio.run(
            saga.begin_erasure(
                ErasureRequestInput(org="o", scope_type="user_id", scope_value="u", requester="r")
            )
        )
    # Deleted, not ended: the insert may have landed, and a resumed saga records the row
    # again (`run_saga`), which its completion then closes.
    assert calls == ["record", "forget"]


def test_a_request_whose_ledger_write_raises_closes_its_ledger_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One statement sent alone reports a commit whose answer was lost as not committed,
    so the registration deletes the row whichever of its two writes raised."""
    from server.core import pg
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from tests.unit.pg_pool_fake import LostAnswers, pooled

    class _Kept(LostAnswers):
        """Each `execute`'s statement with its first two arguments, and the error each
        raised, in the order sent."""

        def __init__(self) -> None:
            super().__init__()
            self.sent: list[tuple[str, Any, Any]] = []
            self.lost: list[TimeoutError] = []

        async def execute(self, sql: str, *args: Any) -> str:
            self.sent.append((sql, args[0], args[1]))
            try:
                return await super().execute(sql, *args)
            except TimeoutError as lost:
                self.lost.append(lost)
                raise

    checkpoints: list[dict[str, Any]] = []

    async def checkpoint(**kw: Any) -> None:
        checkpoints.append(kw)

    conn = _Kept()
    pooled(monkeypatch, conn)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(saga, "checkpoint", checkpoint)
    with (
        caplog.at_level("WARNING", logger=saga.log.name),
        pytest.raises(pg.PostgresUnavailableError) as raised,
    ):
        asyncio.run(
            saga.begin_erasure(
                ErasureRequestInput(
                    org="org-a", scope_type="user_id", scope_value="u", requester="r"
                )
            )
        )
    assert raised.value.extra["outcome_unknown"] is False
    # The error raised is the ledger write's own, not the delete's.
    assert raised.value.__cause__ is conn.lost[0]
    assert [sql.partition(" loom.erasure_ledger ")[0] for sql, _, _ in conn.sent] == [
        "INSERT INTO",
        "DELETE FROM",
    ]
    assert conn.landed == [sql for sql, _, _ in conn.sent]
    (_, org, erasure_id), (_, deleted_org, deleted_id) = conn.sent
    assert org == "org-a" and (deleted_org, deleted_id) == (org, erasure_id)
    assert checkpoints == []
    # The delete's answer is lost on this connection too: one line with the erasure's id
    # and the error's summary, which holds nothing of the statement or its arguments.
    (warning,) = [r for r in caplog.records if r.name == saga.log.name]
    assert warning.levelname == "WARNING"
    assert warning.getMessage() == (
        f"erasure {erasure_id}: ledger row of a failed request not closed: "
        "PostgresUnavailableError status 503"
    )


def test_a_request_that_fails_before_its_ledger_write_sends_no_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record of the removal is written before the ledger row: a request that fails
    there has written no row of its own, so it sends no delete."""
    from server.core import governance_journal, pg
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import saga
    from tests.unit.pg_pool_fake import LostAnswers, pooled

    async def record(change: Any) -> None:
        raise RuntimeError("no record")

    conn = LostAnswers()
    pooled(monkeypatch, conn)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(governance_journal, "record", record)
    with pytest.raises(RuntimeError, match="no record"):
        asyncio.run(
            saga.begin_erasure(
                ErasureRequestInput(
                    org="org-a", scope_type="user_id", scope_value="u", requester="r"
                )
            )
        )
    assert conn.landed == []


def test_a_replay_runs_nothing_for_an_erasure_the_restored_row_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every step ran before the point, or an earlier run of the reconcile replayed it:
    no pending row, no steps, no second audit row."""
    from server.erasure.store import ledger

    async def restored(org: str, erasure_id: str, **kw: Any) -> dict[str, Any]:
        return {"status": "completed", "completed_at": datetime(2026, 1, 2), "done": set()}

    async def nothing(**kw: Any) -> None:
        raise AssertionError("replayed an erasure the restored row completed")

    monkeypatch.setattr(ledger, "trusted_row", restored)
    monkeypatch.setattr(replay, "checkpoint", nothing)
    monkeypatch.setattr(replay.audit, "emit", nothing)
    assert asyncio.run(replay.replay(_completed(), "clickhouse", _now())) == "completed"  # type: ignore[arg-type]


def test_the_ledger_sweep_runs_after_a_copy_that_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg
    from server.erasure.store import pg_ledger
    from server.erasure.workers import recovery

    async def down(limit: int) -> int:
        raise ConnectionError("ClickHouse is unreachable")

    async def swept(limit: int) -> int:
        return 4

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "backfill", down)
    monkeypatch.setattr(pg_ledger, "sweep", swept)
    monkeypatch.setattr(recovery.pass_context, "note_failure", lambda e, what: None)
    result = recovery.RecoveryResult()
    asyncio.run(recovery._keep_pg_ledger(result, recovery.RecoveryConfig()))
    assert result.ledger_swept == 4


def test_the_documents_clickhouse_lacks_or_holds_older_are_held_page_by_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document head ClickHouse holds at an older version, or not at all, is held; one
    it holds at the same version is not, and neither is the head of a document whose
    privacy removal record reads `purged`: one that carries the document id the record
    names, and one the record does not name that was committed before the record entered
    that state. A head a record matches that was written above the version the record
    holds is held as any other. Of those held it lists the ones no hold covers. The next
    page starts after the last key of the one before."""
    from server.knowledge.app.removal_audit import address_sha256
    from server.knowledge.store import pg_documents

    def head(uri: str, version: int) -> dict[str, Any]:
        return {"org": "o", "namespace": "n", "source_uri": uri, "version": version}

    docs = [[head("kb://a", 2), head("kb://b", 3)], [head("kb://c", 1), head("kb://d", 4)], []]
    doc_afters: list[Any] = []

    async def doc_page(after: Any, limit: int) -> list[dict[str, Any]]:
        doc_afters.append(after)
        return docs[len(doc_afters) - 1]

    held_docs: list[Any] = []

    async def hold_heads(keys: Any) -> int:
        held_docs.extend(keys)
        return len(keys)

    asked: list[Any] = []
    at = _now()

    async def purged_heads(org: str, ns: str, found: Any) -> dict[str, tuple[int, bool, bool]]:
        asked.append((org, ns, sorted(found)))
        # The record names the head at kb://c; the one at kb://d carries another id. Each
        # was committed before its record, which holds no version, entered `purged`. The
        # head at kb://b stands above the version its record holds.
        matched = {
            "kb://b": (3, False, False),
            "kb://c": (1, True, True),
            "kb://d": (4, False, True),
        }
        return {uri: matched[uri] for uri, _, _, _ in found}

    below = {"kb://b": 2, "kb://c": 0, "kb://d": 0}
    hashes = {address_sha256(u): u for u in below}
    newest_of: list[Any] = []

    class _Documents:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "loom.document_removals" not in sql:
                newest_of.append(sorted(k[2] for k in params["keys"]))
                return [{"org": "o", "namespace": "n", "source_uri": "kb://a", "v": 2}]
            return [
                {
                    "org": o,
                    "namespace": n,
                    "address_sha256": a,
                    "doc_id": "d-1",
                    "below": below[hashes[a]],
                    "purged_at": at,
                }
                for o, n, a in params["at"]
                if a in hashes
            ]

    uncovered_asked: list[Any] = []

    async def uncovered_of(keys: Any) -> list[Any]:
        uncovered_asked.extend(keys)
        return []

    monkeypatch.setattr(pg_documents, "head_page", doc_page)
    monkeypatch.setattr(pg_documents, "hold_heads", hold_heads)
    monkeypatch.setattr(pg_documents, "purged_heads", purged_heads)
    monkeypatch.setattr(pg_documents, "uncovered_of", uncovered_of)
    behind = asyncio.run(knowledge_reconcile.hold_documents_behind(_Documents(), page=2))
    assert behind == knowledge_reconcile.Behind(1, [])
    assert uncovered_asked == [("o", "n", "kb://b")]
    assert held_docs == [("o", "n", "kb://b")]
    assert asked == [
        ("o", "n", [("kb://b", "d-1", 2, at)]),
        ("o", "n", [("kb://c", "d-1", 0, at), ("kb://d", "d-1", 0, at)]),
    ]
    # Each page's heads, then the newest version of the one head that is `timed` and not
    # `named`: ClickHouse is not asked about the head at kb://b.
    assert newest_of == [["kb://a", "kb://b"], ["kb://c", "kb://d"], ["kb://d"]]
    assert doc_afters == [None, ("o", "n", "kb://b"), ("o", "n", "kb://d")]


def test_the_hold_of_the_heads_committed_since_leaves_out_those_of_purged_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads committed after the point are read a page at a time, and the one
    statement that holds them leaves out each head of a document whose privacy removal
    record reads `purged`."""
    from server.knowledge.store import pg_documents

    since = _now()
    pages = [
        [{"org": "o", "namespace": "n", "source_uri": u, "version": 1} for u in ("kb://a", "kb://b")],
        [{"org": "o", "namespace": "n", "source_uri": "kb://c", "version": 1}],
        [],
    ]  # fmt: skip
    read: list[Any] = []

    async def page(after: Any, limit: int, *, committed_after: datetime) -> list[dict[str, Any]]:
        read.append((after, committed_after))
        return pages[len(read) - 1]

    async def purged(ch: Any, keys: Any) -> set[Any]:
        return {k for k in keys if k[2] != "kb://b"}

    held: list[Any] = []

    async def hold_for_republish(after: datetime, leave_out: Any) -> int:
        held.append((after, list(leave_out)))
        return 1

    monkeypatch.setattr(pg_documents, "head_page", page)
    monkeypatch.setattr(pg_documents, "hold_for_republish", hold_for_republish)
    monkeypatch.setattr(knowledge_reconcile, "purged_heads", purged)
    assert asyncio.run(_hold(since, object(), page=2)) == 1
    assert read == [(None, since), (("o", "n", "kb://b"), since), (("o", "n", "kb://c"), since)]
    assert held == [(since, [("o", "n", "kb://a"), ("o", "n", "kb://c")])]


@pytest.mark.parametrize("which", ["committed since", "behind"])
def test_a_hold_holds_nothing_when_the_removal_records_are_not_read(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """Neither hold of the reconcile sends a hold when the read of the privacy removal
    records fails: the error leaves the function. `which` is the hold of the heads
    committed since the point, or the one of the heads ClickHouse is behind."""
    from server.knowledge.store import document_removals, pg_documents

    class _Unread(Exception):
        pass

    async def head_page(after: Any, limit: int, **_: Any) -> list[dict[str, Any]]:
        # One page, so a hold that went on past the failed read would end, not loop.
        return (
            [] if after else [{"org": "o", "namespace": "n", "source_uri": "kb://a", "version": 2}]
        )

    async def purges(keys: Any, *, ch: Any) -> list[Any]:
        raise _Unread

    sent: list[str] = []

    async def hold_heads(keys: Any) -> int:
        sent.append("hold_heads")
        return len(keys)

    async def hold_for_republish(after: datetime, leave_out: Any) -> int:
        sent.append("hold_for_republish")
        return 1

    class _NoRows:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return []  # ClickHouse holds no row of the head, so the head is behind

    monkeypatch.setattr(pg_documents, "head_page", head_page)
    monkeypatch.setattr(pg_documents, "hold_heads", hold_heads)
    monkeypatch.setattr(pg_documents, "hold_for_republish", hold_for_republish)
    monkeypatch.setattr(document_removals, "purges", purges)
    with pytest.raises(_Unread):
        if which == "committed since":
            asyncio.run(_hold(_now(), _NoRows(), page=2))
        else:
            asyncio.run(knowledge_reconcile.hold_documents_behind(_NoRows(), page=2))
    assert sent == []


def _purged_heads_world(monkeypatch: pytest.MonkeyPatch, calls: list[Any]) -> Any:
    """Stores for `delete_purged_heads`: heads at kb://a to kb://f, each at version 7, in
    three pages, a purged record at each address but kb://b, the one at kb://f holding
    the version 5 and the others none, and ClickHouse holding kb://d alone, at its head's
    version. Every Postgres call is appended to `calls`, and the addresses of every read
    of the newest versions to the client's `newest_of`. Answers the ClickHouse client and
    a function that starts the heads' pages again."""
    from server.knowledge.app.removal_audit import address_sha256
    from server.knowledge.store import pg_documents

    at = _now()
    uris = {address_sha256(f"kb://{c}"): f"kb://{c}" for c in "abcdef"}
    pages = [
        [{"org": "o", "namespace": "n", "source_uri": u, "version": 7} for u in ("kb://a", "kb://b")],
        [{"org": "o", "namespace": "n", "source_uri": u, "version": 7} for u in ("kb://c", "kb://d")],
        [{"org": "o", "namespace": "n", "source_uri": u, "version": 7} for u in ("kb://e", "kb://f")],
        [],
    ]  # fmt: skip

    def paged() -> None:
        afters: list[Any] = []

        async def page(after: Any, limit: int) -> list[dict[str, Any]]:
            afters.append(after)
            return pages[len(afters) - 1]

        monkeypatch.setattr(pg_documents, "head_page", page)

    class _Stores:
        def __init__(self) -> None:
            self.newest_of: list[str] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "loom.document_removals" not in sql:
                self.newest_of += sorted(k[2] for k in params["keys"])
                held = [k for k in params["keys"] if k[2] == "kb://d"]
                return [{"org": o, "namespace": n, "source_uri": u, "v": 7} for o, n, u in held]
            assert "state = 'purged'" in sql and "kind = 'privacy'" in sql
            return [
                {
                    "org": o,
                    "namespace": n,
                    "address_sha256": a,
                    "doc_id": f"d-{uris[a][-1]}",
                    "below": 5 if uris[a] == "kb://f" else 0,
                    "purged_at": at,
                }
                for o, n, a in params["at"]
                if uris[a] != "kb://b"
            ]

    async def found(org: str, ns: str, purged: Any) -> dict[str, tuple[int, bool, bool]]:
        calls.append(("found", org, ns, [(uri, doc_id, below) for uri, doc_id, below, _ in purged]))
        # The record names the heads at kb://a and kb://c; those at kb://d and kb://e
        # carry another id. All four were committed before their record, which holds no
        # version, entered `purged`; the one at kb://f, another id too, stands above the
        # version its record holds.
        named = ("kb://a", "kb://c")
        return {uri: (7, uri in named, below == 0) for uri, _, below, _ in purged}

    async def dropped(org: str, ns: str, floors: Any) -> int:
        calls.append(("dropped", org, ns, list(floors)))
        return sum(floor == 8 for _, floor in floors)

    monkeypatch.setattr(pg_documents, "purged_heads", found)
    monkeypatch.setattr(pg_documents, "drop_purged", dropped)
    return _Stores(), paged


def test_the_heads_of_purged_documents_are_counted_or_deleted_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a Postgres restore, a head that carries the document id a purged privacy
    removal record names at its address, and one the record does not name that was
    committed before the record, which holds no version, entered that state and that
    ClickHouse holds no row at or above, is counted, and with `apply` deleted with every
    delivery of its address: its floor is one past its version. A head committed before
    the record that ClickHouse holds stays, and only the deliveries below its version go.
    So does a head above the version its record holds: it is not counted, not listed, and
    ClickHouse is not asked about it. Fails when such a head is judged by its commit
    time."""
    calls: list[Any] = []
    stores, paged = _purged_heads_world(monkeypatch, calls)
    paged()
    found = knowledge_reconcile.PurgedHeads(3, (("o", "n", "kb://e"),), 0)
    assert asyncio.run(_delete_purged_heads(stores, apply=False, page=2)) == found
    assert calls == [
        ("found", "o", "n", [("kb://a", "d-a", 0)]),
        ("found", "o", "n", [("kb://c", "d-c", 0), ("kb://d", "d-d", 0)]),
        ("found", "o", "n", [("kb://e", "d-e", 0), ("kb://f", "d-f", 5)]),
    ]
    assert stores.newest_of == ["kb://d", "kb://e"]
    calls.clear()
    paged()
    assert asyncio.run(_delete_purged_heads(stores, apply=True, page=2)) == found
    assert calls == [
        ("found", "o", "n", [("kb://a", "d-a", 0)]),
        ("dropped", "o", "n", [("kb://a", 8)]),
        ("found", "o", "n", [("kb://c", "d-c", 0), ("kb://d", "d-d", 0)]),
        ("dropped", "o", "n", [("kb://c", 8), ("kb://d", 7)]),
        ("found", "o", "n", [("kb://e", "d-e", 0), ("kb://f", "d-f", 5)]),
        ("dropped", "o", "n", [("kb://e", 8), ("kb://f", 7)]),
    ]
    assert stores.newest_of == ["kb://d", "kb://e"] * 2


@pytest.mark.parametrize("apply, left", [(False, "not counted"), (True, "not all deleted")])
def test_a_purged_heads_step_that_fails_says_what_the_run_may_have_left(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool, left: str
) -> None:
    """An applied step that fails may have deleted the heads of the pages before the
    failure, so its failure line says the heads were not all deleted. The dry run deletes
    nothing and says the heads were not counted. The error's text, which could quote a
    stored value, is not printed."""

    async def failing(ch: Any, *, apply: bool) -> knowledge_reconcile.PurgedHeads:
        raise RuntimeError("the head of kb://a was not read")

    monkeypatch.setattr(knowledge_reconcile, "delete_purged_heads", failing)
    steps: list[cli_restore.StepTime] = []
    assert asyncio.run(cli_restore._purged_heads(_CH(), apply=apply, steps=steps)) is False
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.splitlines() == [
        "  failed: RuntimeError",
        f"loom reconcile: the heads of purged documents were {left}; run again",
    ]
    assert [(step.step, step.rows) for step in steps] == [("purged_heads", None)]


@pytest.mark.parametrize("apply, verb", [(False, "to delete"), (True, "deleted")])
def test_the_purged_heads_step_names_the_first_heads_its_commit_time_alone_matched_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool, verb: str
) -> None:
    """After its count line the step prints one line for each of the first heads of a
    purged document that no record names by the document id it carries, with its org, its
    namespace and its source address, then one line with how many more there are, in the
    dry run and in the applied run alike. The step's rows are the heads."""
    one = "doc://made-up/one"

    async def found(ch: Any, *, apply: bool) -> knowledge_reconcile.PurgedHeads:
        return knowledge_reconcile.PurgedHeads(25, (("org-a", "a", one), ("org-b", "b", one)), 3)

    monkeypatch.setattr(knowledge_reconcile, "delete_purged_heads", found)
    steps: list[cli_restore.StepTime] = []
    assert asyncio.run(cli_restore._purged_heads(_CH(), apply=apply, steps=steps)) is True
    printed = capsys.readouterr()
    assert printed.err == "" and printed.out.splitlines() == [
        f"  heads of documents whose privacy removal is purged, {verb}: 25",
        f"    matched by its commit time alone: org org-a, namespace a, source_uri {one}",
        f"    matched by its commit time alone: org org-b, namespace b, source_uri {one}",
        "    and 3 more matched by their commit time alone",
    ]
    assert [(step.step, step.rows) for step in steps] == [("purged_heads", 25)]


def test_the_heads_matched_by_commit_time_alone_past_the_bound_are_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`delete_purged_heads` answers the heads their commit time alone matched up to
    `BY_TIME_NAMED`, and counts the rest: with a bound of none, the head at kb://e, which
    carries another id than its record names and of which ClickHouse holds no row, is
    counted and not answered. A head a record names by id, and one ClickHouse holds, is
    neither."""
    stores, paged = _purged_heads_world(monkeypatch, [])
    monkeypatch.setattr(knowledge_reconcile, "BY_TIME_NAMED", 0)
    paged()
    found = asyncio.run(_delete_purged_heads(stores, apply=False, page=2))
    assert found == knowledge_reconcile.PurgedHeads(3, (), 1)


def test_a_replay_s_audit_row_names_no_mirror_of_its_list_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mirror = "acl-0123456789abcdef01234567"
    scope = json.dumps({"namespaces": ["A", mirror]})
    _, _, audits = _clickhouse_replay(
        monkeypatch, fail=False, scope_type="namespace_list", scope_value=scope
    )
    [audit] = audits
    assert json.loads(audit["subject"]["scope_value"])["namespaces"] == ["A"]


@pytest.mark.parametrize("source", ["entry", "current", "trusted"])
@pytest.mark.parametrize("action", ["replay", "requeue"])
def test_a_restore_preserves_privacy_even_when_it_returns_before_running_steps(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    action: str,
) -> None:
    from server.core import pg
    from server.erasure.store import ledger, pg_ledger

    order: list[str] = []

    async def current(*a: Any, **kw: Any) -> bool:
        return source == "current"

    async def trusted(*a: Any, **kw: Any) -> Any:
        return {
            "status": "completed",
            "completed_at": _now(),
            "done": set(),
            "mirror_marked": source == "trusted",
        }

    async def promote(*a: Any, **kw: Any) -> None:
        order.append("ch-mark")

    async def record(row: Any) -> None:
        assert row["mirror_marked"]
        order.append("pg-mark")

    async def complete(*a: Any, **kw: Any) -> None:
        order.append("ended")

    async def no_checkpoint(**kw: Any) -> None:
        raise AssertionError("a completed receipt was replaced")

    monkeypatch.setattr(ledger, "mirror_mark", current)
    monkeypatch.setattr(ledger, "trusted_row", trusted)
    monkeypatch.setattr(ledger, "promote_mirror_mark", promote)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(pg_ledger, "complete", complete)
    monkeypatch.setattr(replay, "checkpoint", no_checkpoint)
    entry = _completed(mirror_marked=source == "entry")
    asyncio.run(getattr(replay, action)(entry, "clickhouse", _now()))
    assert order[:2] == ["pg-mark", "ch-mark"]
    assert order == ["pg-mark", "ch-mark"] + (["ended"] if action == "requeue" else [])


def test_a_replay_discovering_a_mirror_keeps_its_pending_fence_until_it_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.erasure.domain.failure_reason import REPLAY_PENDING_REASON
    from server.erasure.store import ledger, pg_ledger
    from server.knowledge.app import mirrors

    order, checkpoints, _ = _clickhouse_replay(monkeypatch, fail=False)
    order.clear()
    checkpoints.clear()
    marks: list[str] = []

    async def found(*a: Any, **kw: Any) -> dict[str, str]:
        return {"acl-" + "a" * 24: "team"}

    async def record(row: Any) -> None:
        assert row["mirror_marked"]
        marks.append("pg")

    async def promote(*a: Any, **kw: Any) -> None:
        assert len(checkpoints) == 1
        assert checkpoints[0]["failure_reason"] == REPLAY_PENDING_REASON
        marks.append("ch")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "record", record)
    monkeypatch.setattr(ledger, "promote_mirror_mark", promote)
    monkeypatch.setattr(mirrors, "mirrors_of", found)
    entry = _completed(scope_type="namespace", scope_value="team")
    asyncio.run(replay.replay(entry, "clickhouse", _now()))
    assert marks == ["pg", "ch"]
    assert checkpoints[-1]["row"]["mirror_marked"]
    assert order[-1] == "checkpoint:completed"


_SESSION = json.dumps({"namespace": "n", "session_id": "s1"}, sort_keys=True)


def test_session_saga_replayed_after_clickhouse_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ClickHouse restore replays a session delete: each of its steps over the session but
    the Postgres authority's own, and the completed row names them all."""
    from server.erasure.app import saga_steps
    from server.erasure.app.saga_steps import SESSION_STEPS
    from server.erasure.store import ledger

    pg_steps = (
        "pg_cell_jobs.delete",
        "pg_threads.delete",
        "pg_conversation_states.delete",
        "pg_run_reads.delete",
        "pg_run_read_items.delete",
    )
    replayed = [s for s in SESSION_STEPS if s[0] not in pg_steps]
    assert replay._replayed("session", "clickhouse") == replayed
    seen: list[tuple[str, tuple[str, ...]]] = []
    checkpoints: list[dict[str, Any]] = []

    def step(name: str) -> Any:
        async def run(*args: str) -> int:
            seen.append((name, args))
            return 0

        return run

    async def checkpoint(**kw: Any) -> None:
        checkpoints.append(kw)

    async def none(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(saga_steps, "SESSION_STEPS", tuple((n, step(n)) for n, _ in SESSION_STEPS))
    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(ledger, "trusted_row", none)
    monkeypatch.setattr(replay.audit, "emit", none)
    entry = _completed(scope_type="session", scope_value=_SESSION, purge=True)
    assert asyncio.run(replay.replay(entry, "clickhouse", _now())) == "completed"
    names = [n for n, _ in SESSION_STEPS]
    assert seen == [(n, ("o", "n", "s1")) for n, _ in replayed]
    assert checkpoints[-1]["steps_completed"] == sorted(names)


def test_a_postgres_restore_replays_the_session_postgres_steps_alone() -> None:
    """A session's raw turns are ClickHouse's, which a Postgres restore leaves, but for its
    extraction jobs; those, its thread head, its message heads, its run reads and their
    item entries are in Postgres, and the restore can bring them back."""
    replayed = [n for n, _ in replay._replayed("session", "postgres")]
    assert replayed == [
        "pg_cell_jobs.delete",
        "pg_threads.delete",
        "pg_conversation_states.delete",
        "pg_run_reads.delete",
        "pg_run_read_items.delete",
    ]


# -- the shared copies' projection follows their heads -------------------------------------


class _SharedCH:
    """loom.shared of one namespace ("o", "ns") at `projected` versions by key, with a
    partition key when `partitioned`: records each statement, and counts one row for every
    delete it is asked to count."""

    def __init__(self, projected: dict[str, int], *, partitioned: bool = False) -> None:
        self.projected, self.partitioned = projected, partitioned
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, dict(params or {})))
        if "SELECT DISTINCT org, namespace FROM loom.shared" in sql:
            return [{"org": "o", "namespace": "ns"}] if self.projected else []
        if "FROM loom.shared FINAL" in sql:
            keys = sorted(k for k in self.projected if k > params["after"])[: params["n"]]
            return [{"memory_key": k, "version": self.projected[k]} for k in keys]
        if "system.parts" in sql:
            return [] if params["after"] else [{"partition_id": "p1"}, {"partition_id": "p2"}]
        if "system.columns" in sql:
            return [
                {"name": name, "type": "String", "default_kind": kind}
                | {"default_expression": "", "compression_codec": ""}
                for name, kind in (("org", ""), ("memory_key", ""), ("digest", "MATERIALIZED"))
            ]
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.sent.append((sql, dict(params or {})))
        if "partition_key" in sql:
            return {"partition_key": "(org, namespace)" if self.partitioned else ""}
        if "SHOW CREATE TABLE" in sql:
            return {
                "statement": "CREATE TABLE loom.shared\n(\n    `org` String\n)\n"
                "ENGINE = ReplacingMergeTree(version)\nPARTITION BY (org, namespace)\n"
                "ORDER BY (org, namespace, memory_key)"
            }
        if "dependencies_table" in sql:
            return {"dependencies_table": ["shared_versions_mv"]}
        return {"n": 1}

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.sent.append((sql, dict(params or {})))

    def deletes(self) -> list[tuple[str, dict[str, Any]]]:
        return [(sql.split()[2], p) for sql, p in self.sent if sql.startswith("DELETE FROM")]


@pytest.fixture
def shared_heads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The heads of ("o", "ns") a case sets (`heads`, the version-only ones also in
    `version_only`), and the keys whose jobs the step enqueued (`enqueued`), each enqueue in
    a transaction of its own."""
    from server.core import pg
    from server.memory.store import pg_shared

    state: dict[str, Any] = {"heads": {}, "version_only": set(), "enqueued": [], "order": []}

    async def head_namespaces() -> set[tuple[str, str]]:
        state["order"].append("heads read")
        return {("o", "ns")} if state["heads"] else set()

    async def head_page(org: str, ns: str, after: str, limit: int) -> list[pg_shared.Head]:
        keys = sorted(k for k in state["heads"] if k > after)[:limit]
        return [pg_shared.Head(k, state["heads"][k], k in state["version_only"]) for k in keys]

    async def enqueue_head_jobs(conn: Any, org: str, keys: list[tuple[str, str]]) -> int:
        assert conn == "conn"
        state["enqueued"].append(list(keys))
        return len(keys)

    @contextlib.asynccontextmanager
    async def transaction(*a: Any, **k: Any) -> AsyncIterator[str]:
        yield "conn"

    monkeypatch.setattr(pg_shared, "head_namespaces", head_namespaces)
    monkeypatch.setattr(pg_shared, "head_page", head_page)
    monkeypatch.setattr(pg_shared, "enqueue_head_jobs", enqueue_head_jobs)
    monkeypatch.setattr(pg, "transaction", transaction)
    return state


def _follow(ch: _SharedCH, restored: str = "clickhouse", **kw: Any) -> tuple[int, int]:
    from server.memory.app import restore_reconcile

    return asyncio.run(restore_reconcile.shared_follow_heads(ch, restored, **kw))  # type: ignore[arg-type]


def test_a_head_clickhouse_lacks_is_republished_and_a_headless_copy_deleted(
    shared_heads: dict[str, Any],
) -> None:
    """After a ClickHouse restore: `a` lost its commit, `b` is current, `c` is a copy an
    erasure removed after the point, which the backup brought back."""
    shared_heads["heads"] = {"a": 5, "b": 3}
    ch = _SharedCH({"a": 4, "b": 3, "c": 2})
    assert _follow(ch) == (1, 2)
    assert shared_heads["enqueued"] == [[("ns", "a")]]
    deletes = ch.deletes()
    assert [table for table, _ in deletes] == ["loom.shared", "loom.memory_embeddings"]
    for _, params in deletes:
        assert (params["above_keys"], params["above_versions"]) == (["a"], [5])
        assert params["gone"] == ["c"]


def test_after_a_postgres_restore_rows_above_the_head_are_deleted_and_it_republished(
    shared_heads: dict[str, Any],
) -> None:
    shared_heads["heads"] = {"a": 5}
    ch = _SharedCH({"a": 9})
    _follow(ch, "postgres")
    assert shared_heads["enqueued"] == [[("ns", "a")]]
    (_, params), _ = ch.deletes()
    assert (params["above_keys"], params["above_versions"], params["gone"]) == (["a"], [5], [])
    # A Postgres restore leaves loom.shared's layout alone.
    assert not any("system.tables" in sql for sql, _ in ch.sent)


def test_a_page_of_many_differing_keys_sends_one_delete_a_table(
    shared_heads: dict[str, Any],
) -> None:
    keys = [f"k{i:04}" for i in range(1000)]
    shared_heads["heads"] = dict.fromkeys(keys, 7)
    ch = _SharedCH(dict.fromkeys(keys, 6))
    assert _follow(ch, page=1000) == (1000, 2)
    deletes = ch.deletes()
    assert [table for table, _ in deletes] == ["loom.shared", "loom.memory_embeddings"]
    assert all(len(p["above_keys"]) == 1000 and p["gone"] == [] for _, p in deletes)
    assert [len(keys) for keys in shared_heads["enqueued"]] == [1000]


def test_a_page_of_long_keys_deletes_in_statements_each_within_one_bound_field(
    shared_heads: dict[str, Any],
) -> None:
    """ClickHouse refuses a bound field past `http_max_field_value_size`: a page whose keys
    do not fit one is cut, each key in one statement a table, with its version."""
    from clickhouse_connect.driver.binding import format_bind_value

    from server.core.ch_params import FIELD_BYTES

    keys = [f"k{i:04}-" + "x" * 200 for i in range(1000)]
    shared_heads["heads"] = dict.fromkeys(keys[:500], 7)
    ch = _SharedCH(dict.fromkeys(keys, 6))
    enqueued, deleted = _follow(ch, page=1000)
    assert enqueued == 500 and deleted == len(ch.deletes())
    shared = [p for table, p in ch.deletes() if table == "loom.shared"]
    assert len(shared) > 1
    assert sorted(k for p in shared for k in p["above_keys"]) == keys[:500]
    assert sorted(k for p in shared for k in p["gone"]) == keys[500:]
    for p in shared:
        assert p["above_versions"] == [7] * len(p["above_keys"])
        for values in (p["gone"], p["above_keys"], p["above_versions"]):
            assert len(format_bind_value(values).encode()) <= FIELD_BYTES


def test_a_version_only_head_with_no_projection_row_matches_it(
    shared_heads: dict[str, Any],
) -> None:
    """A no-publish demote leaves no loom.shared row: its head is not published again on
    every run. A projection row below it still is, so the job deletes it."""
    shared_heads["heads"] = {"demoted": 9, "below": 9}
    shared_heads["version_only"] = {"demoted", "below"}
    ch = _SharedCH({"below": 8})
    enqueued, _ = _follow(ch)
    assert enqueued == 1 and shared_heads["enqueued"] == [[("ns", "below")]]
    assert all(p["above_keys"] == ["below"] and p["gone"] == [] for _, p in ch.deletes())


def test_a_page_with_nothing_to_delete_sends_no_delete(shared_heads: dict[str, Any]) -> None:
    shared_heads["heads"] = {"a": 5, "b": 3}
    ch = _SharedCH({"a": 5, "b": 3})
    assert _follow(ch) == (0, 0)
    assert ch.deletes() == [] and not any("count()" in sql for sql, _ in ch.sent)
    assert shared_heads["enqueued"] == []


def test_pages_end_where_the_first_full_read_ends(shared_heads: dict[str, Any]) -> None:
    """A key past the shorter read's last may be on the other read's next page: no page
    judges it before both reads reached it."""
    shared_heads["heads"] = {"a": 1, "b": 1, "d": 1}
    ch = _SharedCH({"a": 1, "c": 1, "d": 1})
    _follow(ch, page=2)
    # `c` has no head, `b` no projection; `d` is current on both sides.
    assert shared_heads["enqueued"] == [[("ns", "b")]]
    pages = [(p["above_keys"], p["gone"]) for t, p in ch.deletes() if t == "loom.shared"]
    assert pages == [(["b"], []), ([], ["c"])]


def test_a_partitioned_loom_shared_is_rebuilt_before_any_key_is_read(
    shared_heads: dict[str, Any],
) -> None:
    shared_heads["heads"] = {"a": 5}
    ch = _SharedCH({"a": 5}, partitioned=True)
    _follow(ch)
    statements = [sql for sql, _ in ch.sent]
    create = next(sql for sql in statements if sql.startswith("CREATE TABLE loom.shared_rebuild"))
    assert "PARTITION BY" not in create
    copies = [(sql, p) for sql, p in ch.sent if sql.startswith("INSERT INTO loom.shared_rebuild")]
    assert [p for _, p in copies] == [{"ids": ["p1", "p2"]}]
    # Every column an insert may name, by name: a materialized one is computed again.
    assert all(
        sql.startswith("INSERT INTO loom.shared_rebuild (`org`, `memory_key`) SELECT")
        for sql, _ in copies
    )
    exchange = statements.index("EXCHANGE TABLES loom.shared AND loom.shared_rebuild")
    first_read = next(i for i, sql in enumerate(statements) if "FROM loom.shared FINAL" in sql)
    assert exchange < first_read
    assert statements[exchange + 2] == "DROP TABLE IF EXISTS loom.shared_rebuild SYNC"


def test_the_step_runs_only_once_the_boot_copy_has_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import mode_steps, pg
    from server.memory.app import restore_reconcile

    open_steps: list[list[str]] = [["shared_copy"]]

    async def opened(steps: list[str]) -> list[str]:
        assert steps == ["shared_copy"]
        return open_steps[0]

    monkeypatch.setattr(mode_steps, "open_steps", opened)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert not asyncio.run(restore_reconcile.shared_heads_follow())
    open_steps[0] = []
    assert asyncio.run(restore_reconcile.shared_heads_follow())
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert not asyncio.run(restore_reconcile.shared_heads_follow())


@pytest.mark.parametrize("follows", [False, True])
def test_a_reconcile_runs_the_shared_step_after_the_redactions_once_it_follows(
    monkeypatch: pytest.MonkeyPatch, follows: bool
) -> None:
    """A head queued after a failed erasure or redaction would publish what that replay
    left, so a run with either failed leaves the step to the run again."""
    from server.memory.app import restore_reconcile

    _timed_steps(monkeypatch, ManualClock(t=100.0))

    async def shared_heads_follow() -> bool:
        return follows

    async def shared_follow_heads(ch: Any, restored: str) -> tuple[int, int]:
        return 2, 3

    monkeypatch.setattr(restore_reconcile, "shared_heads_follow", shared_heads_follow)
    monkeypatch.setattr(restore_reconcile, "shared_follow_heads", shared_follow_heads)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(
        cli_restore.reconcile("clickhouse", _now(), apply=True, live=False, ch=_CH(), steps=steps)
    )
    assert rc == 0
    names = [step.step for step in steps]
    assert ("shared_heads" in names) is follows
    if follows:
        shared = names.index("shared_heads")
        assert steps[shared].rows == 5 and names.index("redactions") < shared
    for module, replayed in ((replay, "replay"), (restore_reconcile, "replay_redaction")):
        with monkeypatch.context() as m:
            m.setattr(module, replayed, AsyncMock(return_value="failed"))
            steps.clear()
            rc = asyncio.run(
                cli_restore.reconcile(
                    "clickhouse", _now(), apply=True, live=False, ch=_CH(), steps=steps
                )
            )
        assert rc == 1
        assert [step.step for step in steps][-1] == "redactions"


def test_allow_live_leaves_the_shared_step_out_and_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A serving deployment changes the heads and loom.shared under the comparison: the
    replays before the step still run, and the run exits 1 for one without the flag."""
    from server.memory.app import restore_reconcile

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    follow = AsyncMock(return_value=(2, 3))
    monkeypatch.setattr(restore_reconcile, "shared_heads_follow", AsyncMock(return_value=True))
    monkeypatch.setattr(restore_reconcile, "shared_follow_heads", follow)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(
        cli_restore.reconcile("postgres", _now(), apply=True, live=True, ch=_CH(), steps=steps)
    )
    assert rc == 1
    names = [step.step for step in steps]
    assert names[-1] == "documents_ahead" and "erasures" in names
    follow.assert_not_awaited()
    assert cli_restore.SHARED_NOT_FOLLOWED_LIVE in capsys.readouterr().err


@pytest.mark.parametrize("postgres", [True, False])
def test_allow_live_leaves_the_offload_step_out_and_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], postgres: bool
) -> None:
    """An offload written between the bucket listing and the read of the heads would lose
    its head, so a live reconcile leaves the step out and exits 1. ClickHouse-only has no
    offload step."""
    from server.core import pg

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(offload_restore, "reconcile", AsyncMock(side_effect=AssertionError))
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(
        cli_restore.reconcile("postgres", _now(), apply=True, live=True, ch=_CH(), steps=steps)
    )
    err = capsys.readouterr().err
    names = [step.step for step in steps]
    assert "context_offloads" not in names and "redactions" in names
    assert (cli_restore.OFFLOADS_NOT_RECONCILED_LIVE in err) is postgres
    assert rc == (1 if postgres else 0)


def _transfers_found(monkeypatch: pytest.MonkeyPatch, found: Any) -> AsyncMock:
    """Under the Postgres authority, the transfers pass finding `found` (an exception: its
    read fails); the stand-in for the ending of one slice of them."""
    from server.core import pg
    from server.erasure.store import steps_ledgers
    from server.identity.app import transfers_restore

    failing = isinstance(found, Exception)
    find = AsyncMock(side_effect=found) if failing else AsyncMock(return_value=found)
    ended = AsyncMock()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(transfers_restore, "unindexed", find)
    monkeypatch.setattr(steps_ledgers, "end_instance_transfers", ended)
    return ended


@pytest.mark.parametrize("apply", [False, True])
def test_a_postgres_reconcile_ends_the_transfers_the_org_index_does_not_name_for_an_org(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool
) -> None:
    """The step is timed as `transfers` with how many it found. A dry run prints the count
    and ends none; one with a map that does not parse is listed by its id alone."""
    from server.identity.app.transfers_restore import Unindexed

    ended = _transfers_found(monkeypatch, Unindexed(ids=["t-1", "t-2"], unparsed=["t-2"]))
    ch = _CH()
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore._transfers(ch, "postgres", apply=apply, live=False, steps=steps))
    assert rc == 0
    assert [(step.step, step.rows) for step in steps] == [("transfers", 2)]
    verb = "ended" if apply else "to end"
    assert capsys.readouterr().out.splitlines() == [
        f"  instance transfers the org index does not name for each of their orgs, {verb}: 2",
        "    among them, with a map that does not parse: t-2",
    ]
    assert ended.await_args_list == ([((["t-1", "t-2"],), {"ch": ch})] if apply else [])


@pytest.mark.parametrize("apply", [False, True])
def test_a_reconcile_runs_the_transfers_step_last(
    monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    from server.identity.app.transfers_restore import Unindexed

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    _transfers_found(monkeypatch, Unindexed())
    steps: list[cli_restore.StepTime] = []
    if apply:
        run = cli_restore._reconcile(
            "postgres",
            _now(),
            live=False,
            revoke=True,
            ch=_CH(),
            steps=steps,
            tally=cli_restore._Tally(),
        )
    else:
        run = cli_restore._reconcile_dry_run("postgres", _now(), live=False, ch=_CH(), steps=steps)
    rc = asyncio.run(run)
    assert rc == 0
    assert [step.step for step in steps][-1] == "transfers"


def test_a_clickhouse_restore_ends_no_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org index is ClickHouse's own: a restore of it takes the index back with it."""
    ended = _transfers_found(monkeypatch, AssertionError("the jobs were read"))
    steps: list[cli_restore.StepTime] = []
    for apply in (False, True):
        coro = cli_restore._transfers(_CH(), "clickhouse", apply=apply, live=False, steps=steps)
        assert asyncio.run(coro) == 0
    assert steps == [] and ended.await_args_list == []


@pytest.mark.parametrize("postgres", [True, False])
def test_allow_live_leaves_the_transfers_step_out_and_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], postgres: bool
) -> None:
    """A transfer queued under the comparison has its job before its index rows, so an
    applied live reconcile leaves the step out and exits 1, and the step alone answers 1
    whatever the other steps answer. Under the ClickHouse authority a transfer is no job
    and there is no step."""
    from server.core import pg

    _timed_steps(monkeypatch, ManualClock(t=100.0))
    ended = _transfers_found(monkeypatch, AssertionError("the jobs were read"))
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(
        cli_restore.reconcile("postgres", _now(), apply=True, live=True, ch=_CH(), steps=steps)
    )
    err = capsys.readouterr().err
    names = [step.step for step in steps]
    assert "transfers" not in names and "redactions" in names
    assert (cli_restore.TRANSFERS_NOT_ENDED_LIVE in err) is postgres
    assert "run again with every server and worker stopped" in cli_restore.TRANSFERS_NOT_ENDED_LIVE
    assert rc == (1 if postgres else 0) and ended.await_args_list == []
    alone = cli_restore._transfers(_CH(), "postgres", apply=True, live=True, steps=[])
    assert asyncio.run(alone) == (1 if postgres else 0)
    assert capsys.readouterr().err.splitlines() == (
        [cli_restore.TRANSFERS_NOT_ENDED_LIVE] if postgres else []
    )


@pytest.mark.parametrize("apply, state", [(False, "counted"), (True, "ended")])
def test_a_transfers_step_whose_read_fails_fails_the_run_with_the_errors_type_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool, state: str
) -> None:
    """Two lines: the error's type, then what to do. The error's text, which could quote a
    stored value, is not printed."""
    ended = _transfers_found(monkeypatch, RuntimeError("the read failed"))
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(
        cli_restore._transfers(_CH(), "postgres", apply=apply, live=False, steps=steps)
    )
    assert rc == 1 and ended.await_args_list == []
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.splitlines() == [
        "  failed: RuntimeError",
        f"loom reconcile: instance transfers not {state}; run again",
    ]


def test_a_transfers_step_whose_ending_fails_fails_the_run_with_the_errors_type_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ending of a later slice raises: the step answers 1 and says to run again. The
    error's text, which could quote a stored value, is not printed, and no count is."""
    from server.identity.app.transfers_restore import Unindexed

    ids = [f"{i:05d}-" + "x" * 40 for i in range(3000)]  # more than one slice
    ended = _transfers_found(monkeypatch, Unindexed(ids=ids))
    ended.side_effect = [None, RuntimeError("the map names u1@example.com")]
    steps: list[cli_restore.StepTime] = []
    rc = asyncio.run(cli_restore._transfers(_CH(), "postgres", apply=True, live=False, steps=steps))
    assert rc == 1 and ended.await_count == 2
    sent = [i for call in ended.await_args_list for i in call.args[0]]
    assert sent == ids[: len(sent)]
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.splitlines() == [
        "  failed: RuntimeError",
        "loom reconcile: instance transfers not ended; run again",
    ]
    assert [(step.step, step.rows) for step in steps] == [("transfers", None)]


def test_the_republication_names_no_shared_table() -> None:
    """No shared commit is a memory revision, so the bulk republication and the delivery
    claim never name one."""
    import inspect

    from server.memory.store import pg_memory

    assert "shared" not in inspect.getsource(restore_backlog)
    assert "shared" not in inspect.getsource(pg_memory.claim_due)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_restore_delete_takes_rows_above_a_head_and_every_row_of_a_headless_key() -> None:
    from server.memory.store import pg_shared

    rows = [("a", 4), ("a", 5), ("a", 6), ("c", 2), ("c", 3), ("d", 1), ("e", 9)]
    # One part holding every version, as before a merge: by default an insert keeps a key's
    # newest, and a merge of two parts would.
    values = [*(f"('o', 'ns', '{k}', {v})" for k, v in rows), "('o', 'other', 'a', 9)"]
    setup = [
        clickhouse_local.ddl("shared"),
        "INSERT INTO loom.shared (org, namespace, memory_key, version) "
        f"SETTINGS optimize_on_insert = 0 VALUES {', '.join(values)}",
    ]
    params = {"org": "o", "ns": "ns", "gone": ["c"], "above_keys": ["a"], "above_versions": [5]}
    found = clickhouse_local.run(
        setup,
        f"SELECT memory_key, version FROM loom.shared WHERE {pg_shared._OFF_HEADS} "
        "ORDER BY memory_key, version",
        params,
    )
    # A headless key's rows above the version read go too: the embedding worker writes a
    # repaired vector one version above the stub it repairs.
    assert [(r["memory_key"], int(r["version"])) for r in found] == [("a", 6), ("c", 2), ("c", 3)]
    # With one arm empty, as a page with nothing above its heads binds it.
    params = {"org": "o", "ns": "ns", "gone": ["c"], "above_keys": [], "above_versions": []}
    found = clickhouse_local.run(
        setup,
        f"SELECT memory_key, version FROM loom.shared WHERE {pg_shared._OFF_HEADS} "
        "ORDER BY memory_key, version",
        params,
    )
    assert [(r["memory_key"], int(r["version"])) for r in found] == [("c", 2), ("c", 3)]


def test_a_reconcile_whose_cleanup_meets_an_open_upgrade_step_names_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refusal whose text is its remedy prints that text; any other error only its
    type, which holds no credential."""
    from server.core.mode_steps import StepOpen

    def cleanup(*, apply: bool) -> int:
        return asyncio.run(
            cli_restore._private_sources(None, apply=apply, restored="postgres", revoke=True)
        )

    async def step_open(*_a: Any, **_k: Any) -> None:
        raise StepOpen("table_copied:oauth_signin_state")

    monkeypatch.setattr(cli_restore, "_restore_private_sources", step_open)
    assert cleanup(apply=True) == 1
    err = capsys.readouterr().err
    assert "cleanup failed: the upgrade's one-time step table_copied:" in err
    assert "run `loom migrate`" in err and "publication remains held" in err
    assert "start a server" not in err  # a restore keeps every server stopped

    from server.core.pg import AuthorityMismatch

    async def mismatched(*_a: Any, **_k: Any) -> None:
        raise AuthorityMismatch("set LOOM_STORAGE_AUTHORITY to match")

    monkeypatch.setattr(cli_restore, "_restore_private_sources", mismatched)
    assert cleanup(apply=True) == 1
    assert "cleanup failed: set LOOM_STORAGE_AUTHORITY to match" in capsys.readouterr().err

    async def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("postgres://loom:secret@db/loom refused")

    monkeypatch.setattr(cli_restore, "_restore_private_sources", broken)
    assert cleanup(apply=False) == 1
    err = capsys.readouterr().err
    assert "check failed: RuntimeError" in err and "secret" not in err


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_applied_reconcile_connects_under_the_bulk_deadline(dry_run: bool) -> None:
    """Fails when an applied reconcile, after a Postgres restore too, connects under the
    read timeout: its read of the removal entries the rows of every carrying table hold
    (`label_sets.carried_removals`) scans the whole store. A dry run keeps the timeout."""
    from server.core.ch import statement_timeout_var

    with cli_restore.bulk_deadline(dry_run=dry_run):
        bound = statement_timeout_var.get()
    assert bound == (0.0 if dry_run else restore_backlog.STATEMENT_TIMEOUT_S)


async def test_a_postgres_restore_stores_the_removals_clickhouse_rows_carry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row ClickHouse kept past a Postgres restore carries a removal entry the
    restored summary lacks: every reader its removal leaves out would read it. A shadow
    row's entry is its target's."""
    from server.memory.app import labels
    from server.memory.store import label_sets

    stored: list[tuple[str, str, tuple[str, ...], str]] = []

    async def carried() -> list[tuple[str, str, str]]:
        return [
            ("acme", "team", "hr#2:everyone"),
            ("acme", "team~derived", "ops#5:public"),
            ("acme", "team~derived", "hr#2:everyone"),
            ("beta", "docs", "ops#1:public"),
        ]

    async def record_write(org: str, target: str, label: Any, *, actor: str) -> None:
        assert not label.entries
        stored.append((org, target, label.reach_removed, actor))

    monkeypatch.setattr(label_sets, "carried_removals", carried)
    monkeypatch.setattr(labels, "record_write", record_write)
    found = await _RECORD_CARRIED(actor="process:cli:x")
    assert found == 3
    assert stored == [
        ("acme", "team", ("hr#2:everyone", "ops#5:public"), "process:cli:x"),
        ("beta", "docs", ("ops#1:public",), "process:cli:x"),
    ]
