"""Unit-suite fixtures: process state a test changes is state it puts back.

The unit job runs under pytest-randomly, so every test must
be able to run after any other. Two kinds of process-global state leaked
under file order and only showed up once the order moved: attributes set
directly on `server.settings.settings`, and the auth principal left in
`current_auth_var` by a sync test. The fixtures here make the rule
mechanical: change settings through `settings_override` (or
`monkeypatch.setattr(settings, ...)`), and the autouse guards fail the test
that leaves either behind, naming what drifted.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest.mock
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

import dns.asyncresolver
import pytest
import pytest_asyncio

# A run from a git hook exports GIT_DIR; drop it so every test's git uses the
# repository the test made.
for _name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
    os.environ.pop(_name, None)

# The unit suite runs as CI does: no dotenv, no LOOM_* or provider keys from
# the developer's shell, none of the libpq variables a Postgres address is read with
# (PGHOST, PGPORT, PGDATABASE, PGUSER, PGSERVICE), and no PYTHON_DOTENV_DISABLED,
# which turns the CLI's dotenv copy off. Set before `server.settings` builds its
# singleton.
# LOOM_UPDATE_* are the snapshot tests' regenerate switches and LOOM_TEST_* other
# test switches (LOOM_TEST_REQUIRE_SANDBOX), not settings.
_TEST_SWITCH_PREFIX = ("LOOM_UPDATE_", "LOOM_TEST_")
for _name in [
    n for n in os.environ if n.startswith("LOOM_") and not n.startswith(_TEST_SWITCH_PREFIX)
] + [
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "PGHOST",
    "PGPORT",
    "PGDATABASE",
    "PGUSER",
    "PGSERVICE",
    "PYTHON_DOTENV_DISABLED",
]:
    os.environ.pop(_name, None)
os.environ["LOOM_ENV_FILE"] = ""
# Stored credentials are sealed under the sealing root alone: every test holds one, apart
# from the signing root, and a test of none sets it empty.
os.environ["LOOM_SEALING_SECRET"] = "unit-test-sealing-root-" + "0" * 16

from server.auth.context import current_auth_var  # noqa: E402
from server.code.app import common as code_common  # noqa: E402
from server.settings import settings  # noqa: E402
from tests import _loop_state  # noqa: E402
from tests._per_item_scope import handlers_run_as_a_read  # noqa: E402, F401 — a fixture

if TYPE_CHECKING:
    from server.clients.upstream_draw import DrawScope
    from tests.unit.claims_fake import FakeLockTable
    from tests.unit.clock_fake import ManualClock
    from tests.unit.upstream_budget_fake import FakeBudgets

_REPO = Path(__file__).resolve().parents[2]
_BUDGETS: pytest.StashKey[FakeBudgets] = pytest.StashKey()
_WAITS: pytest.StashKey[list[float]] = pytest.StashKey()


@pytest.fixture
def no_blacklisted_values(monkeypatch):
    """Lifecycle field/ordering cases have no refusal policy. The guard's real cache,
    encoded values and commit generations are covered in test_blacklist_restore_paths."""
    from server.memory.app import blacklist_guard

    async def allow(rows, *, policy=None, refused=None):
        return {}

    async def capture(org):
        return {}

    monkeypatch.setattr(blacklist_guard, "capture_policy", capture)
    monkeypatch.setattr(blacklist_guard, "enforce_rows", allow)
    monkeypatch.setattr(blacklist_guard, "find_match", unittest.mock.AsyncMock(return_value=None))

    async def no_refusal(ch, rows):
        return None

    monkeypatch.setattr("server.memory.store.refusals.check_clickhouse", no_refusal)


@pytest.fixture(autouse=True)
def auth_account_lifecycle(monkeypatch):
    """Direct auth unit calls receive the same mandatory implementation as HTTP/CLI."""
    from server.auth import account_lifecycle
    from server.knowledge.app.connected_accounts import stop_subjects

    monkeypatch.setattr(account_lifecycle, "_stopper", stop_subjects)


@pytest.fixture(autouse=True)
def _no_search_scope_state() -> Iterator[None]:
    """The scope-size flag keeps each namespace's vector count per process, and a write
    starts a count beside its answer; the vector-scan slots are counted per org. Each test
    starts with none."""
    from server.core import tenant_slots
    from server.memory.app import scan_ceiling

    scan_ceiling.reset()
    tenant_slots._VECTOR_SCANS.clear()
    yield
    scan_ceiling.reset()
    tenant_slots._VECTOR_SCANS.clear()


@pytest.fixture(autouse=True)
def _no_live_broker_state() -> Iterator[None]:
    """The live broker keeps a breaker per registration, each org's and registration's
    legs in flight, a result cache and a bound on the result bytes it holds, both of
    which follow the process's memory share, and the upstream calls identical legs share
    per process, and writes audit rows; the ClickHouse runner keeps its clients and the
    Postgres one its pools. Each test starts with none, and the rows go nowhere unless the
    test captures `broker._emit` itself. A shared call runs on after the legs that waited
    for it end, and the tests share one event loop: one left running is cancelled, so a
    later test neither joins it nor finds its result in the cache. Set by hand, not
    through `monkeypatch`, which would then undo the test's settings after their check."""
    from server.live.app import broker
    from server.live.app.engines import clickhouse, postgres

    async def no_rows(*args: Any, **kwargs: Any) -> None:
        return None

    def reset() -> None:
        broker._BREAKERS.clear()
        broker._CAPS = broker._Caps()
        broker._CACHE.clear()
        broker._CACHE.maxweight = 0
        broker.memory_share.cache_clear()
        broker.result_bytes_per_process.cache_clear()
        broker._RESULTS = broker._ResultBytes()
        clickhouse._CLIENTS = clickhouse._Clients()
        postgres._POOLS = postgres._Pools()
        for call in broker._FLIGHTS._running.values():
            call.cancel()
        broker._FLIGHTS._running.clear()
        broker._FLIGHTS._began.clear()

    emit = broker._emit
    reset()
    broker._emit = no_rows  # type: ignore[assignment]
    yield
    broker._emit = emit  # type: ignore[method-assign]
    reset()


@pytest.fixture(autouse=True)
def _no_usage_meter_state() -> Iterator[None]:
    """A metered request or model call adds to this process's usage meter, which would
    start a flush loop on the session's event loop and flush at exit to whatever
    ClickHouse answers: no loop starts, and each test starts and ends with no totals.
    (Not `monkeypatch`: an autouse fixture that takes it makes every test's monkeypatch
    outlive the process-state check.)"""
    from server.observability import usage_meter

    start_loop = usage_meter._start_loop
    usage_meter._start_loop = lambda: None  # type: ignore[assignment]
    usage_meter.reset()
    yield
    usage_meter.reset()
    usage_meter._start_loop = start_loop  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_audit_key_history_kept() -> Iterator[None]:
    """The governance journal's audit key history a process keeps (`audit_signing`)
    starts and ends each test empty, so no test signs under another's journal."""
    from server.insights.app import audit_signing

    audit_signing._reset_for_tests()
    yield
    audit_signing._reset_for_tests()


@pytest.fixture(autouse=True)
def _no_client_config_file(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """An SDK command reads the client config file `loom init` writes after a stored
    session (`loom.credentials.CONFIG_FILE`); no test reads the machine's. A test that
    writes one points the SDK at it. (Not `monkeypatch`, as `_no_usage_meter_state`
    says.)"""
    from loom import credentials

    real = credentials.CONFIG_FILE
    credentials.CONFIG_FILE = tmp_path_factory.getbasetemp() / "no-home" / "config.json"
    yield
    credentials.CONFIG_FILE = real


@pytest.fixture(autouse=True)
def _decision_links_closed() -> Iterator[None]:
    """The decision links gate reads closed, with no fleet read and nothing cached
    between tests; a test that links decisions opens it with
    `monkeypatch.setattr(decision_gate, "links_open", ...)`. (Not `monkeypatch`, as
    `_no_usage_meter_state` says.)"""
    from server.knowledge.app import decision_gate

    async def closed() -> bool:
        return False

    real = decision_gate.links_open
    decision_gate.links_open = closed  # type: ignore[assignment]
    yield
    decision_gate.links_open = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _link_writers_closed() -> Iterator[None]:
    """The link writers' gate reads closed and no link row may exist, with no fleet
    read: a document write stores no link, alias or derivation record, and a deletion,
    a source's removal or a move reads no link table. A test of the link writers opens
    them with `monkeypatch.setattr(item_links_write, "links_open" | "may_hold_rows",
    ...)`. (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.knowledge.app import item_links_write

    async def closed() -> bool:
        return False

    real = item_links_write.links_open, item_links_write.may_hold_rows
    item_links_write.links_open = closed  # type: ignore[assignment]
    item_links_write.may_hold_rows = closed  # type: ignore[assignment]
    yield
    item_links_write.links_open, item_links_write.may_hold_rows = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _served_text_closed() -> Iterator[None]:
    """The served-text gate reads closed, with no fleet read: a derive still stamps the
    `text` part, but no record reads behind for lacking one. A test of the re-derive it
    starts opens it with `monkeypatch.setattr(item_links_write, "served_open", ...)`.
    (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.knowledge.app import item_links_write

    async def closed() -> bool:
        return False

    real = item_links_write.served_open
    item_links_write.served_open = closed  # type: ignore[assignment]
    yield
    item_links_write.served_open = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _vectors_kept_in_chunks() -> Iterator[None]:
    """A chunk write asks whether every replica of every deployment stores no chunk vector
    (`chunk_writes.vectors_dropped`), reading the heartbeats: a unit test has none, so here
    the answer is no, with no read. A test of the gate replaces
    `chunk_writes.vectors_dropped`. (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.knowledge.app import chunk_writes

    async def kept() -> bool:
        return False

    real = chunk_writes.vectors_dropped
    chunk_writes.vectors_dropped = kept  # type: ignore[assignment]
    yield
    chunk_writes.vectors_dropped = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _copy_rows_need_a_client(request: pytest.FixtureRequest) -> Iterator[None]:
    """Every chunk write inserts its copy rows first (`chunk_writes.insert_chunks`), on the
    store's default client. A unit test has no ClickHouse there, so here that insert is
    dropped, with no statement, unless the test is marked `copy_rows` and installs the
    client it reads them from. An insert on a client its caller passes always runs. A test
    of the insert itself replaces `vector_copy.insert_copy_rows`. (Not `monkeypatch`, as
    `_no_usage_meter_state` says.)"""
    from server.knowledge.store import vector_copy

    real = vector_copy.insert_copy_rows
    if not request.node.get_closest_marker("copy_rows"):

        async def insert(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
            if ch is not None:
                await real(rows, ch=ch)

        vector_copy.insert_copy_rows = insert  # type: ignore[assignment]
    yield
    vector_copy.insert_copy_rows = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _copy_count_not_due() -> Iterator[None]:
    """The index worker's pass counts the live chunk rows of every namespace whose vectors
    are in the copy once a day, the first time in a process's first pass
    (`vector_copy_state.run_once`): here it is never due, so no test's statements depend
    on which test of the process ran a pass first. A test of the count calls
    `vector_copy_state.reset()`. (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.knowledge.app import vector_copy_state

    due = vector_copy_state._due
    vector_copy_state._due = math.inf
    yield
    vector_copy_state._due = due


@pytest.fixture(autouse=True)
def _run_reads_gate_never_opened() -> Iterator[None]:
    """No process of the deployment has found the run record's gate open: its key reads
    absent and takes no write, with no statement, and no test carries this process's
    answer to the next; a test of the gate replaces `run_reads.store.gate_opened` and
    `note_gate_opened`. (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.memory.app import run_reads
    from server.memory.store import run_reads as store

    async def absent() -> bool:
        return False

    async def no_write() -> None:
        return None

    real = store.gate_opened, store.note_gate_opened
    store.gate_opened, store.note_gate_opened = absent, no_write  # type: ignore[assignment]
    yield
    store.gate_opened, store.note_gate_opened = real  # type: ignore[assignment]
    run_reads._reset_for_tests()


@pytest.fixture(autouse=True)
def _person_identities_closed() -> Iterator[None]:
    """The person identities' gate reads closed, with no fleet read: a turn-map write
    stamps no participant's keys. A test of identification opens it with
    `monkeypatch.setattr(person_identity, "identities_open", ...)`. (Not `monkeypatch`, as
    `_no_usage_meter_state` says.)"""
    from server.memory.app import person_identity

    async def closed() -> bool:
        return False

    real = person_identity.identities_open
    person_identity.identities_open = closed  # type: ignore[assignment]
    yield
    person_identity.identities_open = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _decision_marks_unset() -> Iterator[tuple[Callable[[], Awaitable[bool]], ...]]:
    """The decision lineage, people, revision, maker backfill and versions marks read
    unset, with no fleet read; a test of a write after them sets them with
    `monkeypatch.setattr(decision_gates, ...)`. Yields the real `lineage_ready`,
    `people_ready`, `revision_ready`, `maker_backfill_ready` and `versions_ready`, for the
    test of the gates themselves. (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.memory.app import decision_gates

    async def unset() -> bool:
        return False

    names = (
        "lineage_ready",
        "people_ready",
        "revision_ready",
        "maker_backfill_ready",
        "versions_ready",
    )
    real = tuple(getattr(decision_gates, name) for name in names)
    for name in names:
        setattr(decision_gates, name, unset)
    yield real
    for name, gate in zip(names, real, strict=True):
        setattr(decision_gates, name, gate)


@pytest.fixture(autouse=True)
def _no_speaker_suppressions() -> Iterator[None]:
    """Every write reads its namespace's speaker suppressions; here a namespace has none,
    with no read. A test of suppression replaces them with
    `monkeypatch.setattr(speaker_entries, "active_entries", ...)` (and `entry_ids`, or
    `erased_whole_at` and `erased_whole_among` for a write that reads only the entries that
    erased its document). (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.erasure.app import speaker_entries

    async def no_entries(org: str, namespace: str) -> tuple[Any, ...]:
        return ()

    async def no_ids(org: str, namespace: str) -> frozenset[str]:
        return frozenset()

    async def none_erased(org: str, namespace: str, address_sha256: str) -> tuple[Any, ...]:
        return ()

    async def none_erased_among(org: str, namespace: str, ats: Any) -> tuple[Any, ...]:
        return ()

    real = (
        speaker_entries.active_entries,
        speaker_entries.entry_ids,
        speaker_entries.erased_whole_at,
        speaker_entries.erased_whole_among,
    )
    speaker_entries.active_entries = no_entries  # type: ignore[assignment]
    speaker_entries.entry_ids = no_ids  # type: ignore[assignment]
    speaker_entries.erased_whole_at = none_erased  # type: ignore[assignment]
    speaker_entries.erased_whole_among = none_erased_among  # type: ignore[assignment]
    yield
    (
        speaker_entries.active_entries,
        speaker_entries.entry_ids,
        speaker_entries.erased_whole_at,
        speaker_entries.erased_whole_among,
    ) = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_attribution_opt_outs() -> Iterator[None]:
    """A meeting write and the sync gate read their namespace's attribution opt-out list,
    and the governance worker the namespaces that hold one; here none holds one, with no
    read. A test of the list replaces `attribution_optout.read`, or these two reads.
    (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.knowledge.store import attribution_optout

    async def no_row(org: str, namespace: str, **_: Any) -> str | None:
        return None

    async def none_listed(**_: Any) -> list[Any]:
        return []

    real = (attribution_optout.read_list, attribution_optout.namespaces_with_lists)
    attribution_optout.read_list = no_row  # type: ignore[assignment]
    attribution_optout.namespaces_with_lists = none_listed  # type: ignore[assignment]
    yield
    attribution_optout.read_list, attribution_optout.namespaces_with_lists = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_lifecycle_read() -> Iterator[None]:
    """A search reads no archive of its hits' sources and namespaces, so they stay
    unlabelled, with no read and no note; a test of archives replaces the read with
    `monkeypatch.setattr(lifecycle, "read", ...)`. (Not `monkeypatch`, as
    `_no_usage_meter_state` says.)"""
    from server.knowledge.app import lifecycle

    async def unread(org: str, hits: Any, reach: Any) -> None:
        return None

    real = lifecycle.read
    lifecycle.read = unread  # type: ignore[assignment]
    yield
    lifecycle.read = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_stored_advice() -> Iterator[Any]:
    """context.pack's advice is stored nowhere: the process that asks computes it, with no
    lease. A test of the store asks for this fixture, whose value is the real `read` and
    `write`. (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.memory.store import stored_advice as store

    async def unread(key: Any) -> None:
        return None

    async def unwritten(key: Any, computed_at: Any, body: Any) -> None:
        return None

    real = (store.read, store.write)
    store.read, store.write = unread, unwritten  # type: ignore[assignment]
    yield real
    store.read, store.write = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_field_classes() -> Iterator[Any]:
    """No org declares a field class, so no read masks anything and none reads the
    declarations; a test of masking replaces them with
    `monkeypatch.setattr(field_masking, "org_classes", ...)`, and a test of the
    declarations cache asks for this fixture, whose value is the real lookup. (Not
    `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.core.field_classes import OrgClasses
    from server.knowledge.app import field_masking

    async def none(org: str) -> OrgClasses:
        return OrgClasses()

    real = field_masking.org_classes
    field_masking.org_classes = none  # type: ignore[assignment]
    yield real
    field_masking.org_classes = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_namespace_soft_deleted() -> Iterator[None]:
    """An op addressed by a memory id reads the org's soft-deleted namespaces, which hold
    no id, and answers as for a missing id when the directory cannot be read. A unit
    test has no connected client: here none is soft-deleted, with no read; a test of a
    deleted holder replaces the read with
    `monkeypatch.setattr(id_namespace, "soft_deleted", ...)`. (Not `monkeypatch`, as
    `_no_usage_meter_state` says.)"""
    from server.memory.app import id_namespace

    async def none_deleted(org: str) -> frozenset[str]:
        return frozenset()

    real = id_namespace.soft_deleted
    id_namespace.soft_deleted = none_deleted  # type: ignore[assignment]
    yield
    id_namespace.soft_deleted = real  # type: ignore[assignment]


@pytest.fixture
def seed_relations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every namespace's relation registry is the seed vocabulary, with no read: for a
    test whose tracker reads pass the real source gate, which reads the registry before
    an edge statement."""
    from server.identity.app import namespace_ontology
    from server.identity.domain import relations

    async def seed(org: str, namespace: str) -> relations.RelationIndex:
        return relations.index(())

    monkeypatch.setattr(namespace_ontology, "load_relations", seed)


@pytest.fixture(autouse=True)
def _no_vector_index_state() -> Iterator[None]:
    """A knowledge write asks which namespaces have a vector index, and the answer is
    kept per org for a cache period: without this a test would be served the state
    another test's fake answered, and only the first write of an org would read it."""
    from server.core.vectors.index import state as index_state

    index_state.reset_cache()
    yield
    index_state.reset_cache()


@pytest.fixture(autouse=True)
def _no_retry_share() -> Iterator[None]:
    """A provider call counts its first attempt and its retries in the process's retry
    share for a minute: each test starts with none, so one test's retries never use up
    another's."""
    from server.clients import _retry

    _retry.reset()
    yield
    _retry.reset()


@pytest.fixture
def no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A provider call's backoff between retries waits no time; returns the waits it
    asked for."""
    from server.clients import _retry

    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_retry, "_sleep", wait)
    return waits


@pytest.fixture(autouse=True)
def mirror_latch_world(monkeypatch):
    """A fresh control-plane store, separate from a test's business-domain client.

    Admission uses its real store algorithm; this models the CH boundary and the Postgres
    latch row, and makes no claim about native Keeper ordering, real checked HTTP sessions
    or Postgres's own statements.
    """
    from server.knowledge.store import mirror_latch
    from tests.unit.mirror_latch_fake import KeeperWorld

    world = KeeperWorld()
    monkeypatch.setattr(mirror_latch, "get_client", lambda: world)
    # Under a patched Postgres authority the proofs read the same latch. The real module
    # stays as it is: a test of its statements hands it back (`pg_latch_fake.installed`).
    fake = types.SimpleNamespace(read=world.pg_read, ensure=world.pg_ensure)
    monkeypatch.setattr(mirror_latch, "pg_mirror_latch", fake)
    yield world


@pytest.fixture(autouse=True)
def first_mirror_waits() -> Iterator[None]:
    """A namespace's first mirror is registered once the latch's keep window has passed
    (`mirrors.ensure_mirror`): here that wait takes no time. A test of the window replaces
    `mirrors._sleep` with a clock's. (Not `monkeypatch`, as `_no_usage_meter_state` says.)"""
    from server.knowledge.app import mirrors

    async def wait(seconds: float) -> None:
        return None

    real = mirrors._sleep
    mirrors._sleep = wait  # type: ignore[assignment]
    yield
    mirrors._sleep = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_retention_stamp_reads() -> Iterator[None]:
    """`ch.insert` stamps each row bound for a table under namespace retention from the
    namespace directory (`server/identity/app/retention_stamp.py`). The unit fakes of the
    driver hold no directory, so here an insert leaves the rows as the test built them;
    the stamper's own tests call it directly."""
    from server.core import retention_stamps

    async def _unread(ch: Any, table: str, rows: list[dict[str, Any]]) -> float:
        import time

        return time.monotonic()  # read just now

    before = retention_stamps._stamper
    retention_stamps.set_row_stamper(_unread)
    yield
    retention_stamps._stamper = before


@pytest.fixture(autouse=True)
def _no_governance_outbox() -> Iterator[None]:
    """A removal writes its governance record to the outbox
    (`server/core/store/governance_outbox.py`) when the deployment has a journal store. The
    unit fakes hold no outbox, so here a record's write lands nowhere; a test that checks
    records replaces the two writes itself."""
    from server.core.store import governance_outbox

    async def _nowhere(rows: list[dict[str, Any]], **_: Any) -> None:
        return None

    before = (governance_outbox.insert_ch, governance_outbox.insert_pg)
    governance_outbox.insert_ch = _nowhere  # type: ignore[assignment]
    governance_outbox.insert_pg = _nowhere  # type: ignore[assignment]
    yield
    governance_outbox.insert_ch, governance_outbox.insert_pg = before


@pytest.fixture(autouse=True)
def _no_governance_reads() -> Iterator[None]:
    """A governance table's write reads the stored rows of the keys it writes
    (`governance_journal._held`) when the deployment has a journal store. The unit fakes
    answer no such read, so here each key reads as the rows its caller passed, else as new;
    a test of the comparison puts the read back (`tests/unit/test_governed_write.py`). A
    write that passes no `stored` refuses where the table's own read would
    (`governance_journal.refuse_keyed_apart`)."""
    from server.core import governance_journal

    async def _passed(table: str, _keyed: Any, _conn: Any, stored: Any) -> Any:
        if stored is None:
            governance_journal.refuse_keyed_apart(table)
        return stored if stored is not None and not callable(stored) else []

    before = governance_journal._held
    governance_journal._held = _passed  # type: ignore[assignment]
    yield
    governance_journal._held = before  # type: ignore[assignment]


@pytest.fixture
def strict_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The governance guard refuses (`governance_journal.STRICT`): a bypass raises
    GovernanceBypass, an unclassified field KeyError; the counts start and end empty."""
    from server.core import governance_journal

    monkeypatch.setattr(governance_journal, "STRICT", True)
    governance_journal._BYPASS.clear()
    yield
    governance_journal._BYPASS.clear()


@pytest.fixture
def census_guard(strict_guard: None, monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], None]:
    """The strict guard over every content table of the census: a delete from one outside
    its caller's journal path raises. The helper it returns makes a client's `execute` hand
    each statement to the guard first, as `CHClient.execute` does."""
    from server.core import governance_journal
    from server.erasure.store import census

    monkeypatch.setattr(governance_journal, "_census", census.content_tables())

    def observed(client: Any) -> None:
        send = client.execute

        async def execute(sql: str, *args: Any, **kw: Any) -> Any:
            governance_journal.observe_statement(sql)
            return await send(sql, *args, **kw)

        monkeypatch.setattr(client, "execute", execute)

    return observed


@pytest.fixture
def pooled_guard(
    census_guard: Callable[[Any], None], monkeypatch: pytest.MonkeyPatch
) -> Callable[[Any], Any]:
    """The helper it returns makes a stand-in for pooled Postgres hand each statement to
    the governance guard first, as the pool's query logger does, and answers the stand-in:
    a function that takes the statement first, or an object, whose `fetch`, `fetchrow`,
    `fetchval` and `execute` it wraps, with the three that commit in a transaction
    (`fetchrow_in_transaction` and the like). A stand-in for a dedicated connection takes no
    helper: the guard is not shown that connection's statements. It takes the strict guard
    over the census with it: without the census the guard checks no delete from a Postgres
    content table."""
    import inspect

    from server.core import governance_journal

    def shown(send: Callable[..., Any]) -> Callable[..., Any]:
        async def statement(sql: str, *args: Any, **kw: Any) -> Any:
            governance_journal.observe_pg(sql)
            return await send(sql, *args, **kw)

        return statement

    def observed(stand_in: Any) -> Any:
        if inspect.isroutine(stand_in):
            return shown(stand_in)
        for name in (
            "fetch",
            "fetchrow",
            "fetchval",
            "execute",
            "fetchrow_in_transaction",
            "fetchval_in_transaction",
            "execute_in_transaction",
        ):
            if hasattr(stand_in, name):
                monkeypatch.setattr(stand_in, name, shown(getattr(stand_in, name)))
        return stand_in

    return observed


@pytest.fixture
def journal_path(monkeypatch: pytest.MonkeyPatch) -> Callable[[], str]:
    """A function answering the path of the innermost `governance_journal.not_journalled`
    block its caller runs inside ('' outside one): what a fake of a delete call records
    where two paths hold the same tables, so `scope_tables` cannot tell them apart."""
    from server.core import governance_journal

    inside: ContextVar[str] = ContextVar("journal_path", default="")
    enter = governance_journal.not_journalled

    @contextmanager
    def not_journalled(path: str) -> Iterator[None]:
        token = inside.set(path)
        try:
            with enter(path):
                yield
        finally:
            inside.reset(token)

    monkeypatch.setattr(governance_journal, "not_journalled", not_journalled)
    return inside.get


@pytest.fixture(autouse=True)
def _retention_clauses_name_namespaces(request: pytest.FixtureRequest) -> Iterator[None]:
    """Until a table's retention backfill finishes, its TTL names each namespace
    (`server/storage/retention_overrides.py`). The unit fakes hold no backfill markers
    and no system tables, so here every table is in that state, no org sets a default
    and no table default is recorded, unless a test is marked `stamp_clauses`."""
    from server.storage import retention_overrides, retention_state

    if request.node.get_closest_marker("stamp_clauses"):
        yield
        return

    async def _none(*_args: Any, **_kwargs: Any) -> dict[str, frozenset[str]]:
        return {}

    async def _unrecorded(*_args: Any, **_kwargs: Any) -> None:
        return None

    before = (
        retention_overrides.backfilled_stamps,
        retention_overrides.fetch_org_defaults,
        retention_state.note_defaults,
    )
    retention_overrides.backfilled_stamps = _none  # type: ignore[assignment]
    retention_overrides.fetch_org_defaults = _none  # type: ignore[assignment]
    retention_state.note_defaults = _unrecorded  # type: ignore[assignment]
    yield
    (
        retention_overrides.backfilled_stamps,
        retention_overrides.fetch_org_defaults,
        retention_state.note_defaults,
    ) = before


@pytest.fixture(autouse=True)
def _no_page_documents(request: pytest.FixtureRequest) -> Iterator[None]:
    """A `knowledge.search` page reads its hits' documents for their title, link and
    date (`hit_documents`). The unit fakes rank chunks and hold no document rows, so
    the read finds none unless a test is marked `page_documents` and answers it. No
    `monkeypatch`: requesting it would set it up ahead of the settings guard."""
    from server.knowledge.store import documents

    before = documents.page_documents
    if not request.node.get_closest_marker("page_documents"):

        async def _none(org: str, addresses: Any, **_: Any) -> list[Any]:
            return []

        documents.page_documents = _none  # type: ignore[assignment]
    yield
    documents.page_documents = before


@pytest.fixture(autouse=True)
def _no_repo_audience_rows() -> Iterator[None]:
    """`code.repos` and every read under an audience read the org's stored repository
    audience grants; here no repository names an audience, with no read. A test of the
    grants replaces `repo_audience.stored_rows` with `monkeypatch`. No `monkeypatch`, as
    `_no_page_documents`."""
    from server.code.app import repo_audience

    async def none(org: str) -> dict[str, Any]:
        return {}

    before = repo_audience.stored_rows
    repo_audience.stored_rows = none  # type: ignore[assignment]
    yield
    repo_audience.stored_rows = before  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _upstream_budgets_in_memory(request: pytest.FixtureRequest) -> Iterator[None]:
    """Every upstream call a client makes draws from its budget (`upstream_draw.draw`):
    here the budgets live in an in-memory store whose clock starts at the wall clock, and
    a draw's wait moves that clock, and the monotonic clock a draw reads its deadline on,
    instead of sleeping. A test reads the store through the `upstream_budgets` fixture and
    the waits through `budget_waits`; one marked `budget_store` keeps the module's own
    choice of store. No `monkeypatch`, as `_no_page_documents`."""
    from server.clients import upstream_draw
    from server.core import upstream_budget
    from tests.unit.upstream_budget_fake import FakeBudgets

    store, sleep, clock = upstream_budget._store, upstream_draw._sleep, upstream_draw._monotonic
    budgets = FakeBudgets(now=time.time())
    waits: list[float] = []
    waited = 0.0

    async def wait(seconds: float) -> None:
        nonlocal waited
        waits.append(seconds)
        budgets.advance(seconds)
        waited += seconds

    if not request.node.get_closest_marker("budget_store"):
        upstream_budget._store = lambda: budgets  # type: ignore[assignment]
    upstream_draw._sleep = wait
    upstream_draw._monotonic = lambda: clock() + waited
    upstream_draw._reported.clear()
    request.node.stash[_BUDGETS] = budgets
    request.node.stash[_WAITS] = waits
    yield
    upstream_budget._store = store  # type: ignore[assignment]
    upstream_draw._sleep, upstream_draw._monotonic = sleep, clock
    upstream_draw._reported.clear()


@pytest.fixture
def upstream_budgets(request: pytest.FixtureRequest) -> FakeBudgets:
    """The in-memory upstream budget store this test's draws use."""
    return request.node.stash[_BUDGETS]


@pytest.fixture
def budget_waits(request: pytest.FixtureRequest) -> list[float]:
    """Each wait a draw of this test took for the budget, in seconds."""
    return request.node.stash[_WAITS]


@pytest.fixture
def draw_scope() -> Iterator[DrawScope]:
    """An upstream draw scope for a test that calls a client module directly: the sync
    class, no deadline, on a budget no other test shares."""
    from server.clients import upstream_draw

    with upstream_draw.scope(
        "acme", "sync", credential_id="source:test", upstream="test", principal="sync"
    ) as s:
        yield s


@pytest.fixture(autouse=True)
def _no_address_history(request: pytest.FixtureRequest) -> Iterator[None]:
    """A provisioning write records each address it drops from its user row in
    `loom.person_address_history` (`person_addresses.record`), and a mail source's guard
    reads it (`held`). The unit fakes hold no history: each record is dropped and each read
    finds none, unless a test is marked `address_history`. No `monkeypatch`, as above."""
    from server.knowledge.store import person_addresses

    before = (person_addresses.record, person_addresses.held)
    if not request.node.get_closest_marker("address_history"):

        async def _dropped(*_args: Any, **_kwargs: Any) -> int:
            return 0

        async def _none(*_args: Any, **_kwargs: Any) -> set[Any]:
            return set()

        person_addresses.record = _dropped  # type: ignore[assignment]
        person_addresses.held = _none  # type: ignore[assignment]
    yield
    person_addresses.record, person_addresses.held = before


@pytest.fixture(autouse=True)
def _no_removal_requests() -> Iterator[None]:
    """A document removal record that changes state and a speaker erasure that finishes
    look for the removal requests waiting on them (`removal_requests.after_removals`,
    `after_saga`, `after_waits_done`). The unit fakes hold none: each read finds none
    unless a test answers it, so neither reads the erasure's hold counts. No
    `monkeypatch`, as above."""
    from server.knowledge.store import reports

    before = (reports.taken_by_document, reports.taken_by_erasure, reports.completed_taking)

    async def _none(*_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def _no_erasure(*_args: Any, **_kwargs: Any) -> set[str]:
        return set()

    reports.taken_by_document = _none  # type: ignore[assignment]
    reports.taken_by_erasure = _none  # type: ignore[assignment]
    reports.completed_taking = _no_erasure  # type: ignore[assignment]
    yield
    reports.taken_by_document, reports.taken_by_erasure, reports.completed_taking = before


@pytest.fixture(autouse=True)
def _no_removals_for_good() -> Iterator[None]:
    """A removed source's retirement, in a sync pass and in the retirement queue, first
    reads whether it was removed for good (`source_retirements.removal_change_of`). The
    unit fakes hold no such removal, so each read finds none and the retirement is
    restorable unless a test answers it. No `monkeypatch`, as above."""
    from server.knowledge.app import source_retirements

    before = source_retirements.removal_change_of

    async def _none(*_args: Any, **_kwargs: Any) -> None:
        return None

    source_retirements.removal_change_of = _none  # type: ignore[assignment]
    yield
    source_retirements.removal_change_of = before  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_retirement_records(request: pytest.FixtureRequest) -> Iterator[None]:
    """A source's retirement records each page it retires before the deletes and settles
    the records after (`document_removals.record_retiring`, `settle_retiring`). The unit
    fakes keep no records: the page is every distinct address and nothing is written,
    unless the test is marked `retirement_records` or replaces them. No `monkeypatch`,
    as above."""
    from server.knowledge.app import document_removals

    before = (document_removals.record_retiring, document_removals.settle_retiring)
    if not request.node.get_closest_marker("retirement_records"):

        async def _page(_org: str, _ns: str, uris: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            return [{"source_uri": uri} for uri in dict.fromkeys(uris)]

        async def _settled(*_args: Any, **_kwargs: Any) -> None:
            return None

        document_removals.record_retiring = _page  # type: ignore[assignment]
        document_removals.settle_retiring = _settled  # type: ignore[assignment]
    yield
    document_removals.record_retiring, document_removals.settle_retiring = before


@pytest.fixture(autouse=True)
def _no_legal_holds(request: pytest.FixtureRequest) -> Iterator[None]:
    """A delete, move, exclusion, retag, source retirement, a turn of namespace
    retention on and an admin's document or source read read the active legal holds
    (`server.knowledge.app.legal_holds`), and so does the funnel's backstop; an admin's
    source read and a source removal also read what waits on them, and a sync turn's
    retirement reads what of its source already waits, and the repository document leg the
    version of the holds. An erasure's document steps and
    its census read the held namespaces of their scope, its status and list the
    documents it skipped, and a hold's reads the erasures waiting on it. A replay after
    a ClickHouse restore also reads the heads of its scope that its erasure covered
    (`steps_held.covered_heads`). The unit fakes
    hold no hold and no such head, so each read finds none unless a test is marked
    `legal_holds` and answers it. No `monkeypatch`, as above."""
    from server.erasure.store import hold_waits, steps_held
    from server.knowledge.app import document_removals
    from server.knowledge.store import legal_holds

    names = (
        "active_rows",
        "active_rows_in",
        "active_count",
        "active_namespaces",
        "deferred_counts",
        "held_count_of_source",
        "waiting_erasure_counts",
        "waiting_erasure_of",
        "would_run_erasures",
        "still_held_wait_addresses",
        "holds_versions",
    )
    before = {name: getattr(legal_holds, name) for name in names}
    waiting_before = document_removals.deferred_uris
    erasure_before = (
        steps_held.scope_holders,
        steps_held.covered_heads,
        hold_waits.hold_counts,
        hold_waits.waiting_versions,
    )
    if not request.node.get_closest_marker("legal_holds"):

        async def _none(*_args: Any, **_kwargs: Any) -> list[Any]:
            return []

        async def _zero(*_args: Any, **_kwargs: Any) -> int:
            return 0

        async def _empty_set(*_args: Any, **_kwargs: Any) -> set[str]:
            return set()

        async def _no_counts(*_args: Any, **_kwargs: Any) -> dict[Any, int]:
            return {}

        async def _no_holders(*_args: Any, **_kwargs: Any) -> tuple[list[str], dict[str, str]]:
            return [], {}

        legal_holds.active_rows = _none  # type: ignore[assignment]
        legal_holds.active_rows_in = _none  # type: ignore[assignment]
        legal_holds.active_count = _zero  # type: ignore[assignment]
        legal_holds.active_namespaces = _empty_set  # type: ignore[assignment]
        legal_holds.deferred_counts = _no_counts  # type: ignore[assignment]
        legal_holds.held_count_of_source = _zero  # type: ignore[assignment]
        legal_holds.waiting_erasure_counts = _none  # type: ignore[assignment]
        legal_holds.waiting_erasure_of = _no_counts  # type: ignore[assignment]
        legal_holds.would_run_erasures = _none  # type: ignore[assignment]
        legal_holds.still_held_wait_addresses = _none  # type: ignore[assignment]
        legal_holds.holds_versions = _no_counts  # type: ignore[assignment]
        document_removals.deferred_uris = _empty_set  # type: ignore[assignment]
        steps_held.scope_holders = _no_holders  # type: ignore[assignment]
        steps_held.covered_heads = _none  # type: ignore[assignment]
        hold_waits.hold_counts = _none  # type: ignore[assignment]
        hold_waits.waiting_versions = _no_counts  # type: ignore[assignment]
    yield
    for name, read in before.items():
        setattr(legal_holds, name, read)
    document_removals.deferred_uris = waiting_before
    (
        steps_held.scope_holders,
        steps_held.covered_heads,
        hold_waits.hold_counts,
        hold_waits.waiting_versions,
    ) = erasure_before


@pytest.fixture(autouse=True)
def _no_source_controls(request: pytest.FixtureRequest) -> Iterator[None]:
    """A sync turn reads its source's retention, its acting changes and its exclusion
    rules, a derive and an inspect read its link profile, and a source's add,
    list, inspect and removal read or write its controls, changes, rules, governance row,
    card and unread sample (`server.knowledge.store.source_controls`, `source_rules`,
    `source_governance`, `catalog`, `source_unread`), a write and a turn read its card and
    its card tags' state, and list and inspect read the namespace's documents retention
    beside it. The unit fakes hold none of them: each read
    finds no row and no namespace retention and each write is dropped, unless a test is
    marked `source_controls` or patches the statement it runs. No `monkeypatch`, as
    above."""
    from server.knowledge.app import source_controls as controls_app
    from server.knowledge.store import catalog as cards
    from server.knowledge.store import source_controls as controls
    from server.knowledge.store import source_governance as governance
    from server.knowledge.store import source_rules as rules
    from server.knowledge.store import source_unread as unread

    async def _none(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _no_rows(*_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def _no_map(*_args: Any, **_kwargs: Any) -> dict[Any, Any]:
        return {}

    async def _no_keys(*_args: Any, **_kwargs: Any) -> set[Any]:
        return set()

    async def _zero(*_args: Any, **_kwargs: Any) -> int:
        return 0

    async def _first(*_args: Any, **_kwargs: Any) -> int:
        return 1

    async def _nothing_counted(*_args: Any, **_kwargs: Any) -> Any:
        return governance.Counts(0, 0, 0)

    async def _nothing_planned(*_args: Any, **_kwargs: Any) -> tuple[list[Any], int]:
        return [], 0

    async def _no_namespace_retention(*_args: Any, **_kwargs: Any) -> tuple[int, str]:
        return 0, ""

    stubs: dict[Any, dict[str, Any]] = {
        controls: {
            "read_controls": _no_map,
            "read_controls_across": _no_map,
            "read_changes": _no_rows,
            "read_kept_items": _no_map,
            "controls_in_force": _no_keys,
            "due_changes": _no_keys,
            "controls_version": _zero,
            "controls_next_version": _first,
            "change_next_version": _first,
            "next_change_no": _first,
            "insert_controls": _none,
            "insert_changes": _none,
            "insert_kept_items": _none,
            "delete_namespaces": _none,
        },
        governance: {
            "read_states": _no_map,
            "read_states_across": _no_map,
            "update_state": _no_map,
            "update_states": _no_map,
            "plan_items": _nothing_planned,
            "plan_threads": _no_rows,
            "retention_page": _no_rows,
            "thread_page": _no_rows,
            "counts": _nothing_counted,
            "pass_order": _no_map,
            "stored_items": _no_rows,
            "stored_copies": _no_map,
            "turn_headers": _no_map,
            "deferred_rule_removals": _no_map,
        },
        rules: {
            "read_active": _no_rows,
            "profile_rows": _no_rows,
            "active_rule_ids": _no_keys,
            "rules_version": _zero,
            "ruled_sources": _no_keys,
            "document_notes": _no_rows,
            "write_notes": _none,
            "next_rule_no": _first,
            "rules_next_version": _first,
            "insert": _none,
            "delete_namespaces": _none,
        },
        cards: {
            "read_cards": _no_map,
            "read_card_tags": _no_map,
            "read_shown_cards": _no_map,
            "card_authority": _none,
            "read_owner_states": _no_map,
            "write_owner_state": _none,
            "repository_cards": _no_rows,
            "copy_page": _no_rows,
            "card_next_version": _first,
            "write_card": _none,
            "delete_namespaces": _none,
            "source_link_hosts": _no_rows,
            "read_mail": _no_map,
        },
        unread: {
            "insert": _none,
            "read_listing": _no_rows,
            "delete_namespaces": _none,
        },
        controls_app: {"namespace_retention": _no_namespace_retention},
    }
    before = {(m, n): getattr(m, n) for m, names in stubs.items() for n in names}
    if not request.node.get_closest_marker("source_controls"):
        for module, names in stubs.items():
            for name, stub in names.items():
                setattr(module, name, stub)
    yield
    for (module, name), real in before.items():
        setattr(module, name, real)


@pytest.fixture(autouse=True)
def _nothing_replaced(request: pytest.FixtureRequest) -> Iterator[None]:
    """memory.get and memory.get_by_id look the words of the row they serve up in the
    namespace's list of replaced decisions (`server.memory.app.names_replaced`), which a
    build behind the read fills. The unit fakes hold no history to list, so each list is
    empty and no build starts unless a test is marked `names_replaced`. No `monkeypatch`,
    as above."""
    from server.memory.app import names_replaced

    before = names_replaced.prepare
    if not request.node.get_closest_marker("names_replaced"):

        def _empty(_org: str, _namespace: str) -> names_replaced.Listed:
            return names_replaced.Listed({}, float("inf"), 0.0)

        names_replaced.prepare = _empty
    yield
    names_replaced.prepare = before


@pytest.fixture(autouse=True)
def _no_upstream_edges(request: pytest.FixtureRequest) -> Iterator[None]:
    """A read that serves memory rows reads the watched edges out of their keys for
    upstream notes (`server.memory.app.upstream`), and the worklist, `memory.health` and
    `memory.backlinks` read the namespace's or a key's (`upstream_worklist`). The unit
    fakes hold no edges, so each read finds none unless a test is marked `upstream_edges`
    and answers it. No `monkeypatch`, as above."""
    from server.memory.store import operator_edges

    names = ("counted_edges", "edges_into", "counted_edge_window", "window_end", "any_counted_edge")
    before = {name: getattr(operator_edges, name) for name in names}
    if not request.node.get_closest_marker("upstream_edges"):

        async def _none(*_args: Any, **_kwargs: Any) -> list[Any]:
            return []

        async def _no_window(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def _no_edge(*_args: Any, **_kwargs: Any) -> bool:
            return False

        operator_edges.counted_edges = _none  # type: ignore[assignment]
        operator_edges.edges_into = _none  # type: ignore[assignment]
        operator_edges.counted_edge_window = _none  # type: ignore[assignment]
        operator_edges.window_end = _no_window  # type: ignore[assignment]
        operator_edges.any_counted_edge = _no_edge  # type: ignore[assignment]
    yield
    for name, read in before.items():
        setattr(operator_edges, name, read)


@pytest.fixture(autouse=True)
def _no_review_rules(request: pytest.FixtureRequest) -> Iterator[None]:
    """An agent's document act reads its namespace's review rules, its `replaces` the
    protection of the documents it names, and a setting change the protected documents
    of its scope (`document_rules`). The unit fakes hold none of them, so every namespace
    reads as holding no rules and no protected document, unless a test is marked
    `review_rules`. No `monkeypatch`, as `_no_page_documents`."""
    from server.knowledge.app import document_rules
    from server.knowledge.domain.document_review import NO_RULES
    from server.knowledge.store import documents

    before = (
        document_rules.rules_for_many,
        documents.protected_in,
        documents.holds_protected,
        documents.protections,
    )
    if not request.node.get_closest_marker("review_rules"):

        async def _no_rules(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
            return dict.fromkeys(namespaces, NO_RULES)

        async def _none(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def _held(*_args: Any, **_kwargs: Any) -> bool:
            return False

        async def _unprotected(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {}

        document_rules.rules_for_many = _no_rules  # type: ignore[assignment]
        documents.protected_in = _none  # type: ignore[assignment]
        documents.holds_protected = _held  # type: ignore[assignment]
        documents.protections = _unprotected  # type: ignore[assignment]
    yield
    (
        document_rules.rules_for_many,
        documents.protected_in,
        documents.holds_protected,
        documents.protections,
    ) = before


@pytest.fixture(autouse=True)
def _no_pinned_holders(request: pytest.FixtureRequest) -> Iterator[None]:
    """A memory write that does not pin reads the pinned row that holds its key and scope
    under any identity (`conflict_candidates.pinned_key_holders`). The unit fakes hold none,
    unless a test is marked `pinned_holders`. No `monkeypatch`, as `_no_page_documents`."""
    from server.memory.store import conflict_candidates

    before = conflict_candidates.pinned_key_holders
    if not request.node.get_closest_marker("pinned_holders"):

        async def _none(*_args: Any, **_kwargs: Any) -> dict[Any, Any]:
            return {}

        conflict_candidates.pinned_key_holders = _none  # type: ignore[assignment]
    yield
    conflict_candidates.pinned_key_holders = before  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_document_drafts(request: pytest.FixtureRequest) -> Iterator[None]:
    """A document read, and the drafts effect of a document write, read the document's
    drafts (`document_drafts`). The unit fakes hold none, so every document reads as
    having no draft, unless a test is marked `document_drafts`. No `monkeypatch`, as
    `_no_page_documents`."""
    from server.knowledge.store import document_drafts

    names = ("get", "of_document", "of_documents", "full_rows", "open_of_documents", "open_counts")
    before = {name: getattr(document_drafts, name) for name in names}
    if not request.node.get_closest_marker("document_drafts"):

        async def _none(*_args: Any, **_kwargs: Any) -> None:
            return None

        async def _no_rows(*_args: Any, **_kwargs: Any) -> list[Any]:
            return []

        async def _no_counts(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {}

        document_drafts.get = _none  # type: ignore[assignment]
        document_drafts.of_document = _no_rows  # type: ignore[assignment]
        document_drafts.of_documents = _no_rows  # type: ignore[assignment]
        document_drafts.full_rows = _no_rows  # type: ignore[assignment]
        document_drafts.open_of_documents = _no_rows  # type: ignore[assignment]
        document_drafts.open_counts = _no_counts  # type: ignore[assignment]
    yield
    for name, fn in before.items():
        setattr(document_drafts, name, fn)


class RequestMarkers:
    """The request markers of document sources, in memory: the latest value per (org,
    namespace, source name), with every read and write in order."""

    def __init__(self) -> None:
        self.pending: dict[tuple[str, str, str], bool] = {}
        self.reads: list[tuple[str, str, str]] = []
        self.writes: list[tuple[str, str, str, bool]] = []
        self.scans: list[tuple[str, str, str]] = []

    async def read(self, org: str, namespace: str, name: str, **_: Any) -> bool:
        self.reads.append((org, namespace, name))
        return self.pending.get((org, namespace, name), False)

    async def write(self, org: str, namespace: str, name: str, *, pending: bool, **_: Any) -> None:
        self.writes.append((org, namespace, name, pending))
        self.pending[(org, namespace, name)] = pending

    async def page(self, after: tuple[str, str, str], **_: Any) -> list[tuple[str, str, str]]:
        from server.knowledge.store import source_requests

        self.scans.append(after)
        waiting = sorted(k for k, pending in self.pending.items() if pending and k > after)
        return waiting[: source_requests.PAGE_SIZE]


@pytest.fixture(autouse=True)
def _no_authority_copy(request: pytest.FixtureRequest) -> Iterator[None]:
    """An erasure, a redaction, a privacy purge and an org's deletion ask ClickHouse whether
    a `loom authority migrate` pre-copy exists (`server.core.authority_copy.marker`): none
    does unless a test is marked `authority_copy` and answers it. No `monkeypatch`, as
    above."""
    from server.core import authority_copy

    if request.node.get_closest_marker("authority_copy"):
        yield
        return
    real = authority_copy.marker

    async def none(ch: object = None) -> None:
        return None

    authority_copy.marker = none  # type: ignore[assignment]
    try:
        yield
    finally:
        authority_copy.marker = real  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def request_markers(monkeypatch):
    """A sync request and a sync turn read and write the source's request marker
    (`server.knowledge.store.source_requests`) beside the registry and the sync state a
    test's own fake holds: in memory here, so no test reaches a ClickHouse listening on
    this host. A test of the statements calls the functions it imported itself."""
    from server.knowledge.store import source_requests

    markers = RequestMarkers()
    for name in ("read", "write", "page"):
        monkeypatch.setattr(source_requests, name, getattr(markers, name))
    yield markers


class ExclusionRows:
    """The exclusion lists of document sources, in memory: the latest row per (org,
    namespace, source name) as `(source id, detail)`, with every read and write in
    order."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], tuple[str, str]] = {}
        self.reads: list[tuple[str, str, tuple[str, ...]]] = []
        self.writes: list[tuple[str, str, str, str, str]] = []

    async def read(self, org: str, namespace: str, names: list[str], **_: Any) -> dict[str, Any]:
        from server.knowledge.store.source_exclusions import StoredList

        self.reads.append((org, namespace, tuple(names)))
        return {
            name: StoredList(*self.rows[(org, namespace, name)])
            for name in names
            if (org, namespace, name) in self.rows
        }

    async def write(
        self, org: str, namespace: str, name: str, *, source_id: str, detail: str, **_: Any
    ) -> None:
        self.writes.append((org, namespace, name, source_id, detail))
        self.rows[(org, namespace, name)] = (source_id, detail)


@pytest.fixture(autouse=True)
def exclusion_rows(monkeypatch):
    """The list, inspect, remove and turn handlers of document sources read a source's
    exclusion list (`server.knowledge.store.source_exclusions`) beside the registry a
    test's own fake holds: in memory here, empty unless the test writes one, so no test
    reaches a ClickHouse listening on this host. A test of the statements calls the
    functions it imported itself."""
    from server.knowledge.store import source_exclusions

    rows = ExclusionRows()
    for name in ("read", "write"):
        monkeypatch.setattr(source_exclusions, name, getattr(rows, name))
    yield rows


class AuditRetirements:
    """The extractor audits retired, in memory, in order: the sources a removal or a
    retirement retired as `(org, namespace, names)`, and the versions a profile apply
    stopped running as `(org, namespace, source, versions)`."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []
        self.versions: list[tuple[str, str, str, tuple[tuple[str, int], ...]]] = []

    async def retire_sources(self, org: str, namespace: str, names: Any, **_: Any) -> None:
        self.calls.append((org, namespace, tuple(names)))

    async def retire_versions(
        self, org: str, namespace: str, source: str, versions: Any, **_: Any
    ) -> None:
        self.versions.append((org, namespace, source, tuple(versions)))


@pytest.fixture(autouse=True)
def audit_retirements(monkeypatch):
    """A source's removal, and its retirement with its namespace or for its owner, retire
    its extractor audits, and a profile apply those of the inline versions it stops
    running (`server.knowledge.store.link_audits.retire_sources`, `retire_versions`):
    recorded in memory here, so no test reaches a ClickHouse listening on this host. A
    test of the statements calls the functions it imported itself."""
    from server.knowledge.store import link_audits

    rows = AuditRetirements()
    monkeypatch.setattr(link_audits, "retire_sources", rows.retire_sources)
    monkeypatch.setattr(link_audits, "retire_versions", rows.retire_versions)
    yield rows


@pytest.fixture
def stub_model_command(monkeypatch):
    """Isolate native CLI business/connection tests from provider policy/CH.

    The real admission lifecycle is tested separately in test_provider_command, the
    authority check in test_cli_run_connected. These tests deliberately supply clients
    without configuration tables.
    """
    from server.core import pg_profile
    from server.insights.app import provider_command

    @asynccontextmanager
    async def command():
        yield

    async def checked(_ch):
        return None

    monkeypatch.setattr(provider_command, "model_command", command)
    monkeypatch.setattr(provider_command, "participant_command", command)
    monkeypatch.setattr(pg_profile, "check_configured", checked)


class FakeAuthAttempts:
    """loom.auth_attempts in memory on a server whose clock reads `now`: `insert` appends a
    row stamped `now` unless it names its `at`, and `query_all` answers the count's one row,
    the server's time and the counted pairs within the window."""

    def __init__(self) -> None:
        self.now = time.time()
        self.rows: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        assert table == "loom.auth_attempts"
        self.settings = settings
        # A row's own `at` (on the fake clock) when it names one, else `now`.
        self.rows += [{**r, "at": _epoch(r["at"]) if "at" in r else self.now} for r in rows]

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        assert "FROM loom.auth_attempts" in sql
        p = params or {}
        return {"n": self._count(p["kind"], p["key"], p["window"])}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        from datetime import UTC, datetime

        assert "FROM loom.auth_attempts" in sql and "GROUP BY kind, key_sha256" in sql
        p = params or {}
        counted = [
            (kind, key, self._count(kind, key, p["window"])) for kind, key in set(p["pairs"])
        ]
        now = datetime.fromtimestamp(self.now, UTC).replace(tzinfo=None)
        # bytes, as the driver returns the FixedString column
        return [{"now": now, "tallies": [(k, key.encode(), n) for k, key, n in counted if n]}]

    def _count(self, kind: str, key: str, window: int) -> int:
        return sum(
            r["kind"] == kind and r["key_sha256"] == key and r["at"] > self.now - window
            for r in self.rows
        )


def _epoch(at: Any) -> float:
    """A naive UTC datetime (what the server stores) as epoch seconds."""
    from datetime import UTC

    return float(at.replace(tzinfo=UTC).timestamp())


@pytest.fixture
def auth_attempts(monkeypatch: pytest.MonkeyPatch) -> FakeAuthAttempts:
    """Every `server.auth.attempts.Attempts` counts in one fresh in-memory table."""
    from datetime import UTC, datetime

    from server.auth import attempts, keyring

    fake = FakeAuthAttempts()
    monkeypatch.setattr(attempts, "_default_client", lambda: fake)
    monkeypatch.setattr(attempts, "_clock", lambda: fake.now)
    monkeypatch.setattr(
        keyring, "_now", lambda: datetime.fromtimestamp(fake.now, UTC).replace(tzinfo=None)
    )
    attempts._known_over.clear()
    return fake


@pytest.fixture(scope="session", autouse=True)
def _load_repo_dotenv() -> None:
    """Shadows the integration suite's fixture of the same name: a unit test
    never reads the repo's `.env`."""


@pytest.fixture(scope="session", autouse=True)
def _seed_test_api_key() -> None:
    """Shadows the integration suite's fixture of the same name: no unit test
    runs with a minted wildcard-org `LOOM_API_KEY` in its environment."""


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    """A short directory for unix sockets: an AF_UNIX path is capped near 104 bytes
    on macOS, and pytest's `tmp_path` there is longer."""
    short = Path(tempfile.mkdtemp(prefix="sock-", dir="/tmp"))
    yield short
    shutil.rmtree(short, ignore_errors=True)


@pytest.fixture
def mirror_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every configured mirror counts as present on this host: for tests whose git
    is a fake (`gitrepo` patched) and whose git_dir does not exist."""
    from server.code.app.index import mirrors

    monkeypatch.setattr(mirrors, "_present", lambda cfg: True)


@pytest.fixture
def settings_override() -> Iterator[Callable[..., None]]:
    """Set `settings.<field> = value` for one test and restore on teardown.

        def test_x(settings_override):
            settings_override(memory_search_min_similarity=0.3)

    Unknown field names are refused so a renamed setting fails loudly here
    rather than silently testing nothing.
    """
    saved: dict[str, Any] = {}

    def _override(**values: Any) -> None:
        for name, value in values.items():
            if name not in type(settings).model_fields:
                raise AttributeError(f"settings has no field {name!r}")
            if name not in saved:
                saved[name] = getattr(settings, name)
            setattr(settings, name, value)

    yield _override
    for name, value in saved.items():
        setattr(settings, name, value)


@pytest.fixture
def fastembed_installed(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Set whether the local embedder's `fastembed` package is installed, as
    `catalog.fastembed_installed` reports it to the local embedder and the `builtin:local`
    reranker alike, whatever this host has installed: CI's unit job runs without the
    local-embedder extra.

        def test_x(fastembed_installed):
            fastembed_installed(False)
    """
    from server.settings import catalog

    def _installed(installed: bool) -> None:
        monkeypatch.setattr(catalog, "fastembed_installed", lambda: installed)

    return _installed


@pytest.fixture
def apply_saved_configuration(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Apply a configuration saved in Settings → Models & keys to this process as a server
    loads it (`provider_runtime.apply_configuration`): the `embedding` and `keys` the save
    holds, with an LLM unless `llm` is False, as the dashboard saves an embedding-only
    configuration. The settings and sources an apply sets, this one's or a load's the test
    runs (`load_active_configuration`), the runtime's state, the installed keys and the
    cached clients come back after the test.

        def test_x(apply_saved_configuration):
            apply_saved_configuration(
                {"provider": "openai", "model": "text-embedding-3-large", "dimensions": 3072},
                {"openai": ""},
                llm=False,
            )
    """
    from server.core.provider_keys import install_provider_keys
    from server.embedding import embedder
    from server.insights.api.models_provider_setup import ProviderSetupInput
    from server.insights.app import provider_runtime
    from server.llm import client as llm_client

    for name, value in (
        ("_environment_settings", None),
        ("_refused", None),
        ("_refusal_logged", ""),
        ("_applied_version", ""),
        ("_maintenance_config_id", None),
        ("_sealed_held", False),
        ("_held_unopened", False),
    ):
        monkeypatch.setattr(provider_runtime, name, value)
    # The fields the environment's capture names are the ones an apply sets. The capture
    # is taken again at the first apply, from the settings the test has set by then.
    for name in provider_runtime.environment_settings():
        if not name.startswith("_"):
            monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(provider_runtime, "_environment_settings", None)
    private = settings.__pydantic_private__
    assert private is not None
    for name in (
        "_llm_provider_source",
        "_dashboard_embedding",
        "_dashboard_local_llm_root",
        "_dashboard_llm_fields",
    ):
        monkeypatch.setitem(private, name, private[name])

    def _apply(embedding: dict[str, Any], keys: dict[str, str], *, llm: bool = True) -> None:
        setup: dict[str, Any] = {"embedding": embedding, "keys": keys}
        if llm:
            setup["llm"] = {"provider": "openai", "model": "gpt-6-luna"}
        provider_runtime.apply_configuration(ProviderSetupInput.model_validate(setup))

    yield _apply
    install_provider_keys({})
    llm_client.reset()
    embedder.reset()


@pytest_asyncio.fixture(loop_scope="function")
async def pg_clock(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ManualClock]:
    """Postgres cleanup deadlines and the test's loop on one manual clock that moves only
    while every task waits, so a paused process cannot spend a deadline before the close or
    drain it bounds has started. `pg`, `pg_migrate`, `cell_control` and `provider_barrier`
    read it.

    It drives the test's own loop, so a test that uses it runs on a function loop
    (`pytest.mark.asyncio(loop_scope="function")`): on the session loop those clocks would
    never move. A task the test leaves on that loop is cancelled and fails the test."""
    marker = request.node.get_closest_marker("asyncio")
    if marker is None or marker.kwargs.get("loop_scope") != "function":
        pytest.fail("pg_clock needs pytest.mark.asyncio(loop_scope='function')")
    from server.cli import cell_control
    from server.core import pg
    from server.core.schema import pg_migrate
    from server.insights.app import provider_barrier

    # Not imported at module level: the import-binding guard's tests import it first.
    from tests.unit.clock_fake import ManualClock, idle_time

    # Not 0: a deadline read before any wait must not be falsy (`end or default`).
    clock = ManualClock(t=1000.0)
    for module in (pg, pg_migrate, cell_control):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(provider_barrier, "monotonic", clock.monotonic)
    before = asyncio.all_tasks()
    with idle_time(asyncio.get_running_loop(), clock):
        yield clock
        leaked = asyncio.all_tasks() - before - {asyncio.current_task()}
        for task in leaked:
            task.cancel()
        await asyncio.gather(*leaked, return_exceptions=True)
    assert not leaked, f"the test left tasks on its loop: {leaked}"


@pytest.fixture
def lease_table(monkeypatch: pytest.MonkeyPatch, pg_clock: ManualClock) -> FakeLockTable:
    """The lock table, `leases` and the send deadlines of `rmt_carry` on the clock the
    test's loop runs on (`pg_clock`), which moves only while every task waits: a claim's
    bound is no race with a loaded host."""
    from server.core import leases, rmt_carry
    from tests.unit.claims_fake import FakeLockTable

    for module in (leases, rmt_carry):
        monkeypatch.setattr(module, "time", types.SimpleNamespace(monotonic=pg_clock.monotonic))
    return FakeLockTable(pg_clock.monotonic)


@pytest.fixture(autouse=True)
def _settings_left_as_found() -> Iterator[None]:
    """Fail a test that leaves a settings field changed.

    Snapshot + compare is ~0.04 ms per test (841 fields). Fixture teardown
    runs after `monkeypatch` and `settings_override` have restored theirs, so
    only a bare `settings.x = ...` with no restore trips it. The drift is put
    back before failing so one leak does not cascade into the tests after it.
    """
    before = dict(settings.__dict__)
    yield
    after = settings.__dict__
    drifted = sorted(k for k in before if k in after and after[k] != before[k])
    for k in drifted:
        setattr(settings, k, before[k])
    if drifted:
        pytest.fail(
            "test left settings changed: "
            + ", ".join(drifted)
            + " — use the settings_override fixture or monkeypatch.setattr(settings, ...)"
        )


# Test files whose own code leaks process state today. Their leak is still put
# back after each test, but the test does not fail. Delete a line once the
# file restores what it changes.
_KNOWN_PROCESS_STATE_LEAKS: frozenset[str] = frozenset()
# pytest rewrites this for every phase; it is not a test's state.
_PYTEST_ENV = frozenset({"PYTEST_CURRENT_TEST"})
# The session loop's default executor threads and the process-wide pools (the document
# bucket's, the blacklist matchers', the overlay's parses and bindings, the mail's sends,
# the export reader's steps, a local embedder's loads and a budgeted or large one's
# inferences) outlive every test by design.
_SHARED_THREAD_PREFIXES = (
    "asyncio_",
    "loom-object-store",
    "loom-blacklist",
    "loom-sweep",
    "loom-archive",
    "loom-overlay-parse",
    "loom-overlay-bind",
    "loom-rename-parse",
    "loom-rename-pass",
    "loom-mail",
    "loom-embed-inference",
    "loom-embed-load",
)
_THREAD_JOIN_SECONDS = 2.0


def _restore_env(before: dict[str, str]) -> list[str]:
    changed = sorted(
        k
        for k in (before.keys() | os.environ.keys()) - _PYTEST_ENV
        if before.get(k) != os.environ.get(k)
    )
    for k in changed:
        if k in before:
            os.environ[k] = before[k]
        else:
            os.environ.pop(k, None)
    return changed


def _reset_root_logger(level: int, handlers: list[logging.Handler], latch: bool) -> None:
    """Put back the root logger and the CLI's logging latch.

    `server.cli.code_run._setup_cli_logging` configures the root logger once per
    process (a stderr handler, level INFO) behind a latch. That is product
    behaviour a CLI test triggers, not a leak to fail, but a configured root
    logger would follow every later test. The reset lets the next CLI test
    configure logging against its own stderr."""
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level)
    cli = sys.modules.get("server.cli.code_run")
    if cli is not None:
        cli._LOGGING_CONFIGURED = latch


def _leaked_threads(before: set[threading.Thread]) -> list[str]:
    """Non-daemon threads the test started that are still running after a
    bounded join. Daemon threads die with the process; the session loop's
    executor threads and the bucket pool are shared by design."""
    leaked = [
        t
        for t in threading.enumerate()
        if t not in before and not t.daemon and not t.name.startswith(_SHARED_THREAD_PREFIXES)
    ]
    deadline = time.monotonic() + _THREAD_JOIN_SECONDS
    for t in leaked:
        t.join(timeout=max(0.0, deadline - time.monotonic()))
    return [t.name for t in leaked if t.is_alive()]


# Unit tests never reach the network. A connect or a datagram to a non-loopback address,
# a getaddrinfo lookup of anything but a local name, and any dnspython lookup at the
# system's nameservers (which may be a loopback stub that forwards) are refused and
# recorded, and the test fails at teardown naming the host: the code under test may
# swallow the refusal (as "tracker unavailable", say), so the raise alone proves nothing.
_LOCAL_NAMES = frozenset({"", "localhost", "localhost.localdomain", "testserver", "test"})
_network_attempts: list[str] = []
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_sendto = socket.socket.sendto
_real_getaddrinfo = socket.getaddrinfo
_real_dns_resolve = dns.asyncresolver.Resolver.resolve


def _is_local(host: object) -> bool:
    if not isinstance(host, str) or host in _LOCAL_NAMES:
        return True
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return addr.is_loopback or addr.is_unspecified


def _refuse_remote(sock: socket.socket, address: Any) -> None:
    if sock.family == getattr(socket, "AF_UNIX", None):
        return
    host = address[0] if isinstance(address, tuple) else address
    if not _is_local(host):
        _network_attempts.append(f"connect {host}")
        raise OSError(f"unit tests may not reach the network (connect {host})")


def _guarded_connect(self: socket.socket, address: Any) -> None:
    _refuse_remote(self, address)
    _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    _refuse_remote(self, address)
    return _real_connect_ex(self, address)


def _guarded_sendto(self: socket.socket, data: Any, *args: Any) -> int:
    _refuse_remote(self, args[-1])  # (data, address) or (data, flags, address)
    return _real_sendto(self, data, *args)


def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    name = host.decode() if isinstance(host, bytes) else host
    if not _is_local(name):
        _network_attempts.append(f"resolve {name}")
        raise socket.gaierror(socket.EAI_NONAME, f"unit tests may not resolve {name}")
    return _real_getaddrinfo(host, *args, **kwargs)


async def _guarded_dns_resolve(
    self: dns.asyncresolver.Resolver, qname: Any, *a: Any, **kw: Any
) -> Any:
    # Any name, `localhost` too: dnspython reads no /etc/hosts and would ask the system's
    # nameserver. A test's own nameserver is on another port.
    if self.port == 53:
        name = str(qname).rstrip(".")
        _network_attempts.append(f"resolve {name}")
        raise OSError(f"unit tests may not resolve {name}")
    return await _real_dns_resolve(self, qname, *a, **kw)


socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
socket.socket.sendto = _guarded_sendto  # type: ignore[method-assign,assignment]
socket.getaddrinfo = _guarded_getaddrinfo
dns.asyncresolver.Resolver.resolve = _guarded_dns_resolve  # type: ignore[method-assign]


@pytest.fixture(autouse=True)
def _no_repo_job_sandbox() -> Iterator[None]:
    """Repository jobs run as plain children in unit tests, whether or not this
    host can run bubblewrap: the tests fake the child process. The tests of the
    real sandbox (test_repo_job_sandbox_hostile.py) switch it back on."""
    from server.code.app.index import sandbox

    before = sandbox._available
    sandbox._available = False
    sandbox._choom.cache_clear()  # _choom caches what a test's stubbed shutil.which returned
    yield
    sandbox._available = before
    sandbox._choom.cache_clear()


@pytest.fixture(autouse=True)
def org_registry_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests start as a CLI does: the process holds no org registry map and reads the
    one row it needs, here an empty registry that is not required, as a cell has before
    anything writes `loom.orgs`; with no router, the deployment's own directory suspends
    no org. The registry's own tests set its state themselves."""
    from server.core import cell, org_registry

    async def _no_row(org: str) -> org_registry.RegistryAnswer:
        return org_registry.RegistryAnswer(None, required=False)

    async def _none_suspended() -> dict[str, str]:
        return {}

    org_registry._reset_for_tests()
    # The directory copy's first read is due on any clock: a manual clock a test installs
    # as `time.monotonic` reads lower than the process clock did here.
    org_registry._local._reset_for_tests(None, read_age_s=None, due_in_s=-math.inf)
    cell._reset_for_tests()
    monkeypatch.setattr(org_registry, "_read_row", _no_row)
    monkeypatch.setattr(org_registry._local, "_read", _none_suspended)


@pytest.fixture(autouse=True)
def _code_registry_read() -> Iterator[None]:
    """Every reader of the configured repositories refuses until the self-service
    registry has been read; unit tests fake that read. A test of an unread registry
    sets `repos._registry_loaded` itself. A gate's refusal of the default namespace
    is one request's, and an entry index the entries another test served; no test
    inherits another's."""
    from server.code.app import common
    from server.code.domain.index import repos

    before = repos._registry_loaded
    repos._registry_loaded = True
    repos._index = None
    token = common._GATE_DEFAULT_REFUSED.set(None)
    yield
    common._GATE_DEFAULT_REFUSED.reset(token)
    repos._registry_loaded = before


@pytest.fixture(autouse=True)
def _one_clickhouse_server() -> Iterator[None]:
    """Each test starts as a process on one ClickHouse server, whose listing is read: no
    confirm and no unconfirmed marker. A test of a replicated one sets the listing."""
    from server.core import unconfirmed

    unconfirmed._listing = None
    yield
    unconfirmed._listing = None


@pytest.fixture(autouse=True)
def _tier_health_unheld() -> Iterator[None]:
    """A process remembers the tier records it holds and the fleet counts it read; each
    test starts as a fresh process, so a record one test wrote is not skipped in the
    next test's store."""
    from server.code.app.index import tier_health

    tier_health.reset_for_tests()
    yield
    tier_health.reset_for_tests()


@pytest.fixture(autouse=True)
def _no_coverage_gaps_read() -> Iterator[None]:
    """Each test starts as a process that has not read the out-of-date coverage gaps, so
    a refresh one test ran never adds problems to the next test's list."""
    from server.memory.app import event_coverage_gaps

    event_coverage_gaps.reset_for_tests()
    yield
    event_coverage_gaps.reset_for_tests()


@pytest.fixture(autouse=True)
def _no_copy_head_check(request: pytest.FixtureRequest) -> Iterator[None]:
    """A vector copy re-reads its keys' heads after its insert
    (`retire_copies_under_unembedded_heads`); unit fakes answer statements by
    count and shape, so that read (and `fence_high`'s re-check of the keys' live
    vectors, and the embed worker's pre-embed head read) is off unless a test is
    marked `copy_head_check`."""
    if request.node.get_closest_marker("copy_head_check"):
        yield
        return
    import server.memory.store as memory_repo
    from server.memory.app import high_fence
    from server.memory.store import embeddings, entities
    from server.memory.workers import embedding as embedding_worker

    async def _skip(*_a: object, **_k: object) -> int:
        return 0

    async def _skip_recheck(*_a: object, **_k: object) -> None:
        return None

    async def _all_served(rows: list[object], *_a: object) -> tuple[list[object], list[object]]:
        return rows, []

    async def _no_heads(_rows: list[object]) -> dict[object, object]:
        return {}

    targets = [
        (embeddings, "retire_copies_under_unembedded_heads", _skip),
        (entities, "retire_copies_under_unembedded_heads", _skip),
        (memory_repo, "retire_copies_under_unembedded_heads", _skip),
        (high_fence, "recheck_live_vectors", _skip_recheck),
        (embedding_worker, "_stub_heads", _no_heads),
        (embedding_worker, "_stubs_still_served", _all_served),
    ]
    before = [(mod, name, getattr(mod, name)) for mod, name, _ in targets]
    for mod, name, stub in targets:
        setattr(mod, name, stub)
    yield
    for mod, name, original in before:
        setattr(mod, name, original)


@pytest.fixture(autouse=True)
def _no_deleted_value_read(request: pytest.FixtureRequest) -> Iterator[None]:
    """An extraction write, an instance import, a namespace restore and a namespace
    rollback read the refusal policy for the values they are about to write
    (`refusals.without_forgotten`). Their unit tests stub the writer and hold no policy,
    so the read finds nothing deleted unless a test is marked `deleted_value_check`. No
    `monkeypatch`: requesting it would set it up ahead of the settings guard."""
    if request.node.get_closest_marker("deleted_value_check"):
        yield
        return
    from server.memory.store import refusals

    async def _none_deleted(_ch: object, items: Any, _rows: object) -> tuple[list[Any], list[Any]]:
        return list(items), []

    before = refusals.without_forgotten
    refusals.without_forgotten = _none_deleted
    yield
    refusals.without_forgotten = before


@pytest.fixture(autouse=True)
def _no_suite_read(request: pytest.FixtureRequest) -> Iterator[None]:
    """Every memory commit reads the required regression suites for the rows it would
    serve (`suite_gate.read`). A unit test's client holds no suite, so the read answers
    every pair as covered by none unless a test is marked `suite_gate`. The cover a
    consolidation reads before it asks the model (`suite_holds.required_cover`) is
    empty under the same rule, and so is what a document write reads
    (`suite_checks.for_documents`, through `document_gate.admit`). No `monkeypatch`:
    requesting it would set it up ahead of the settings guard."""
    if request.node.get_closest_marker("suite_gate"):
        yield
        return
    from server.knowledge.app import suite_checks
    from server.memory.app import suite_holds
    from server.memory.domain.suite_gate import SuiteAnswer
    from server.memory.store import suite_gate

    async def _none_covered(org: str, namespace: str, pairs: Any, _ch: Any) -> SuiteAnswer:
        return SuiteAnswer(answered=frozenset((org, namespace, k, sha) for k, sha in pairs))

    async def _no_cover(_org: str, _namespace: str, *, ch: Any) -> suite_holds.Cover:
        return suite_holds.Cover()

    async def _no_document_covered(*_args: Any, **_kwargs: Any) -> dict[Any, Any]:
        return {}

    before, cover = suite_gate._reader, suite_holds.required_cover
    documents = suite_checks.for_documents
    suite_gate.use_reader(_none_covered)
    suite_holds.required_cover = _no_cover  # type: ignore[assignment]
    suite_checks.for_documents = _no_document_covered  # type: ignore[assignment]
    yield
    suite_gate.use_reader(before)
    suite_holds.required_cover = cover  # type: ignore[assignment]
    suite_checks.for_documents = documents  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_review_rule_read(request: pytest.FixtureRequest) -> Iterator[None]:
    """A memory commit by a writer who is not a person reads the review rule and the
    memory protection of its namespaces (`review_gate.read`). A unit test's client holds
    no namespace row, so the read answers both as off unless a test is marked
    `review_gate`."""
    if request.node.get_closest_marker("review_gate"):
        yield
        return
    from server.memory.domain.review_policy import NamespaceRules
    from server.memory.store import review_gate

    async def _all_off(
        _ch: object, _org: str, namespaces: Any, *, current: bool = True
    ) -> dict[str, NamespaceRules]:
        return dict.fromkeys(namespaces, NamespaceRules())

    before = review_gate.read
    review_gate.read = _all_off  # type: ignore[assignment]
    yield
    review_gate.read = before  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_code_lead(request: pytest.FixtureRequest) -> Iterator[None]:
    """code.symbol and code.grep lead with three op reads per definition, each run
    in-process through its own handler and repository (`server.code.app.lead`). A unit
    fake stands in for one handler's repository, so those reads would reach a ClickHouse
    listening on this host: the block is empty unless a test is marked `code_lead`."""
    if request.node.get_closest_marker("code_lead"):
        yield
        return
    from server.code.app import lead

    async def _none(*_a: object, **_k: object) -> Any:
        return lead.Block([], ran=False)

    original = lead.definition_leads
    lead.definition_leads = _none  # type: ignore[assignment]
    yield
    lead.definition_leads = original


@pytest.fixture(autouse=True)
def _no_doctor_tier_read(request: pytest.FixtureRequest) -> Iterator[None]:
    """`loom doctor` reads the failing code-index tiers from ClickHouse with the server's
    client (`_doctor_tier_failures`): off in unit tests, which would otherwise reach a
    ClickHouse listening on this host and refresh process-wide snapshots from it, unless
    a test is marked `doctor_tier_read`."""
    if request.node.get_closest_marker("doctor_tier_read"):
        yield
        return
    from server.cli import doctor

    original = doctor._doctor_tier_failures
    doctor._doctor_tier_failures = lambda: None  # type: ignore[assignment]
    yield
    doctor._doctor_tier_failures = original


@pytest.fixture(autouse=True)
def _no_doctor_overrides_read(request: pytest.FixtureRequest) -> Iterator[None]:
    """`loom doctor` adopts the deployment's runtime setting overrides, read from its
    stores with the server's client (`_doctor_overrides`): off in unit tests, which would
    otherwise reach a ClickHouse listening on this host and refresh the process-wide
    override snapshot from it, unless a test is marked `doctor_overrides_read`. The read
    is cached per process, so a marked test starts and leaves it unread."""
    from server.cli import doctor

    if request.node.get_closest_marker("doctor_overrides_read"):
        doctor._doctor_overrides.cache_clear()
        yield
        doctor._doctor_overrides.cache_clear()
        return
    original = doctor._doctor_overrides
    doctor._doctor_overrides = lambda: None  # type: ignore[assignment]
    yield
    doctor._doctor_overrides = original


# Why `_no_doctor_models_read`'s stub says the saved model configurations are not read.
DOCTOR_MODELS_UNREAD = "not read in unit tests"


@pytest.fixture(autouse=True)
def _no_doctor_models_read(request: pytest.FixtureRequest) -> Iterator[None]:
    """`loom doctor` reads the saved model configurations (`_doctor_saved_configurations`)
    from the deployment's stores: in unit tests that read answers "not read", with the
    reason `DOCTOR_MODELS_UNREAD`, so a ClickHouse or Postgres listening on this host
    decides nothing, unless a test is marked `doctor_models_read`.
    `_doctor_models_served`, which grades what the read answers, runs as in production.
    Its answer is cached per process, so each test starts and leaves it unread. Set by
    hand: a `monkeypatch` taken here would be undone after `_settings_left_as_found`
    looks."""
    from server.cli import doctor

    served = doctor._doctor_models_served  # held: a test may monkeypatch the name
    read = doctor._doctor_saved_configurations
    served.cache_clear()
    if not request.node.get_closest_marker("doctor_models_read"):
        doctor._doctor_saved_configurations = lambda: DOCTOR_MODELS_UNREAD
    yield
    doctor._doctor_saved_configurations = read
    served.cache_clear()


@pytest.fixture(autouse=True)
def _no_extractor_ontology_read(request: pytest.FixtureRequest) -> Iterator[None]:
    """The entity extractor reads each namespace's ontology snapshot before its calls
    (`entity_extractor._snapshot`) with the server's client: in unit tests no namespace has
    one, with no read, so the calls stay untyped and a ClickHouse listening on this host
    decides nothing, unless a test is marked `extractor_ontology` and answers
    `namespace_ontology.load_snapshot` itself. Set by hand, as `_no_doctor_models_read`."""
    from server.memory.workers import entity_extractor

    read = entity_extractor._snapshot
    if not request.node.get_closest_marker("extractor_ontology"):

        async def _unread(org: str, namespace: str) -> None:
            return None

        entity_extractor._snapshot = _unread  # type: ignore[assignment]
    yield
    entity_extractor._snapshot = read  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_grant_rows(request: pytest.FixtureRequest) -> Iterator[None]:
    """The namespace gate caps a token's claim at the grant its subject holds
    there (`authz.claim_cap`), read through the grant cache. Unit fakes answer
    statements by shape, so the cache reads no grant rows (every claim stands)
    unless a test is marked `claim_cap`, and no tree or group rows unless it is
    marked `sharing_loads`."""
    from server.auth import sharing
    from server.core import grant_cache

    grant_cache.clear()
    before = grant_cache._read
    loads = ("load_tree", "_load_groups", "_member_groups", "_live_groups")
    before_loads = {name: getattr(sharing, name) for name in loads}
    if not request.node.get_closest_marker("claim_cap"):

        async def _none(org: str, subject: str) -> grant_cache.GrantMap:
            return grant_cache.GrantMap(ranks={})

        grant_cache._read = _none  # type: ignore[assignment]

    # Likewise an org has no collections and no groups unless a test says so.
    async def _no_tree(org: str) -> sharing.Tree:
        return sharing.Tree()

    async def _no_groups(org: str) -> dict[str, list[str]]:
        return {}

    async def _no_member_groups(org: str, principal: str) -> list[str]:
        return []

    async def _no_live_groups(org: str) -> frozenset[str]:
        return frozenset()

    if not request.node.get_closest_marker("sharing_loads"):
        sharing.load_tree = _no_tree  # type: ignore[assignment]
        sharing._load_groups = _no_groups  # type: ignore[assignment]
        sharing._member_groups = _no_member_groups  # type: ignore[assignment]
        sharing._live_groups = _no_live_groups  # type: ignore[assignment]
    yield
    grant_cache._read = before  # type: ignore[assignment]
    for name, load in before_loads.items():
        setattr(sharing, name, load)
    grant_cache.clear()


@pytest.fixture(autouse=True)
def _no_label_state(request: pytest.FixtureRequest) -> Iterator[None]:
    """Every gate check reads its org's namespace label settings (`namespace_labels`)
    through the grant cache, a labelled read its org's removal entries, and a keyed call
    whether its org holds a label set. Unit fakes answer statements by shape, so no
    namespace has a label setting and no org a removal entry or a label set, with no read,
    unless a test is marked `label_state`."""
    from server.auth import namespace_labels
    from server.core import label_scope

    before = namespace_labels._load
    removals = namespace_labels._load_removals
    any_set = namespace_labels._load_any_set
    if not request.node.get_closest_marker("label_state"):

        async def _none(org: str) -> namespace_labels._OrgState:
            return namespace_labels._state_of(())

        async def _no_removals(org: str) -> tuple[label_scope.Removal, ...]:
            return ()

        async def _no_set(org: str) -> bool:
            return False

        namespace_labels._load = _none  # type: ignore[assignment]
        namespace_labels._load_removals = _no_removals  # type: ignore[assignment]
        namespace_labels._load_any_set = _no_set  # type: ignore[assignment]
    # A test that boots the token state installs the label scope loader and its bot
    # resolver; the next one starts without them.
    loader, bot_of = label_scope._loader, namespace_labels._bot_of
    yield
    namespace_labels._load = before  # type: ignore[assignment]
    namespace_labels._load_removals = removals  # type: ignore[assignment]
    namespace_labels._load_any_set = any_set  # type: ignore[assignment]
    namespace_labels._unread_at.clear()
    namespace_labels._sets_unread_at.clear()
    label_scope._loader, namespace_labels._bot_of = loader, bot_of


@pytest.fixture(autouse=True)
def _no_registry_rows(request: pytest.FixtureRequest) -> Iterator[None]:
    """Platform authority covers a check at writer or above (an org admin's at viewer
    too) only where the repository registry holds no active row for the namespace that
    is not a maintainer's access row (`repo_registry.registered`, read at the check, or
    `registered_namespaces` once per org for a rollup). Unit fakes answer statements by
    shape, so the registry holds no row beyond the configured entries unless a test is
    marked `registry_rows`."""
    from server.code.app.index import repo_registry

    before = repo_registry.registered, repo_registry.registered_namespaces
    if not request.node.get_closest_marker("registry_rows"):

        async def _none(org: str, namespace: str, **_: bool) -> bool:
            return False

        async def _no_namespaces(org: str, **_: bool) -> frozenset[str]:
            return frozenset()

        repo_registry.registered = _none  # type: ignore[assignment]
        repo_registry.registered_namespaces = _no_namespaces  # type: ignore[assignment]
    yield
    repo_registry.registered, repo_registry.registered_namespaces = before  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_assigned_sources(request: pytest.FixtureRequest) -> Iterator[None]:
    """A statement that reads documents or chunks first reads its namespaces' assigned
    sources, their stamps and the switches still retiring copies there
    (`copy_freshness.stamps`), and the cards of its native sources set to withhold
    (`copy_freshness._native`), which a process keeps. Unit fakes answer statements by
    shape, so the stamps read answers no source unless a test is marked `copy_stamps`,
    the card read answers no card unless a test is marked `withhold_cards`, and no test
    sees what another kept."""
    from server.knowledge.app import copy_freshness

    before = copy_freshness.store.assigned_in, copy_freshness.retirements.switched_in
    cards = copy_freshness.catalog_store.withholding_cards
    if not request.node.get_closest_marker("copy_stamps"):

        async def _none(org: str, namespaces: list[str], **_k: object) -> list[object]:
            return []

        async def _no_switch(org: str, namespaces: list[str], **_k: object) -> set[object]:
            return set()

        copy_freshness.store.assigned_in = _none  # type: ignore[assignment]
        copy_freshness.retirements.switched_in = _no_switch  # type: ignore[assignment]
    if not request.node.get_closest_marker("withhold_cards"):

        async def _no_cards(org: str, namespaces: list[str], **_k: object) -> list[object]:
            return []

        copy_freshness.catalog_store.withholding_cards = _no_cards  # type: ignore[assignment]
    copy_freshness.reset()
    yield
    copy_freshness.reset()
    copy_freshness.store.assigned_in, copy_freshness.retirements.switched_in = before
    copy_freshness.catalog_store.withholding_cards = cards


@pytest.fixture(autouse=True)
def _no_overtaken_check(request: pytest.FixtureRequest) -> Iterator[None]:
    """A document write reads its sources' versions once its row is in, and retires its
    own chunks at a source a delete took meanwhile (`writes._retire_overtaken`); a
    delete reads its sources' live chunks once its row is in, and retires the ones such
    a write stored meanwhile (`writes._retire_late_chunks`). Unit fakes of the document
    store hold no such read, so both checks are off unless a test is marked
    `overtaken_check`."""
    if request.node.get_closest_marker("overtaken_check"):
        yield
        return
    from server.knowledge.app import writes

    async def _none_overtaken(*_a: object, **_k: object) -> None:
        return None

    async def _none_late(*_a: object, **_k: object) -> dict[str, int]:
        return {}

    original = writes._retire_overtaken, writes._retire_late_chunks
    writes._retire_overtaken, writes._retire_late_chunks = _none_overtaken, _none_late
    yield
    writes._retire_overtaken, writes._retire_late_chunks = original


@pytest.fixture(autouse=True)
def _no_document_anchors(request: pytest.FixtureRequest) -> Iterator[None]:
    """A document write records its sections and anchors once its row is in
    (`document_effects.after_publish_many`; a move and a restore first carry them,
    `anchoring.carry_code_state`, `anchoring.revive`), and `knowledge.outline` and
    `knowledge.list` read them back (`anchor_views.read`, the outline's marks,
    `document_parses.page_parses`), a list row or a get of a deleted address its
    replacer (`links_read.replacers`), and a search's head the replaces links naming
    its documents (`links_read.replaces_naming`). Unit fakes of the document store hold
    none of them, so writes record nothing and reads find none unless a test is marked
    `document_anchors`."""
    if request.node.get_closest_marker("document_anchors"):
        yield
        return
    from server.knowledge.app import (
        anchor_views,
        anchoring,
        document_effects,
        document_reads,
        links_read,
    )
    from server.knowledge.app.anchoring import AnchorOutcome
    from server.knowledge.store import document_parses

    async def _recorded(ctxs: Any) -> list[AnchorOutcome]:
        return [AnchorOutcome() for _ in ctxs]

    async def _none(*_a: object, **_k: object) -> anchor_views.DocumentAnchors:
        return anchor_views.DocumentAnchors()

    async def _no_parses(*_a: object, **_k: object) -> document_parses.PageParses:
        return document_parses.PageParses()

    async def _carried(*_a: object, **_k: object) -> None:
        return None

    async def _unmarked(*_a: object, **_k: object) -> list[object]:
        return []

    async def _unreplaced(*_a: object, **_k: object) -> dict[tuple[str, str], object]:
        return {}

    async def _unnamed(*_a: object, **_k: object) -> list[object]:
        return []

    original = (
        document_effects.after_publish_many,
        anchor_views.read,
        document_reads._outline_marks,
        document_parses.page_parses,
        anchoring.carry_code_state,
        anchoring.revive,
        links_read.replacers,
        links_read.replaces_naming,
    )
    document_effects.after_publish_many = _recorded  # type: ignore[assignment]
    anchor_views.read = _none  # type: ignore[assignment]
    document_reads._outline_marks = _unmarked  # type: ignore[assignment]
    document_parses.page_parses = _no_parses  # type: ignore[assignment]
    anchoring.carry_code_state = _carried  # type: ignore[assignment]
    anchoring.revive = _carried  # type: ignore[assignment]
    links_read.replacers = _unreplaced  # type: ignore[assignment]
    links_read.replaces_naming = _unnamed  # type: ignore[assignment]
    yield
    (
        document_effects.after_publish_many,
        anchor_views.read,
        document_reads._outline_marks,
        document_parses.page_parses,
        anchoring.carry_code_state,
        anchoring.revive,
        links_read.replacers,
        links_read.replaces_naming,
    ) = original  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_relink_cursor(request: pytest.FixtureRequest) -> Iterator[None]:
    """A graph read (`facts.list`, `facts.related`, a walk, a path over pairs) reads the
    relink worker's cursor to learn whether a sweep that keys links has gone past its
    namespace (`server/memory/app/graph_support.py`), and fails when the read does. The
    unit fakes hold no status row, so here no sweep has gone past any namespace and the
    read serves every open pair and relation, unless a test is marked `relink_cursor`
    and answers the read."""
    from server.memory.app import graph_support

    if request.node.get_closest_marker("relink_cursor"):
        graph_support.forget()
        yield
        graph_support.forget()
        return

    async def _before_the_sweep(org: str, namespace: str) -> bool:
        return False

    original = graph_support.applies
    graph_support.applies = _before_the_sweep  # type: ignore[assignment]
    yield
    graph_support.applies = original  # type: ignore[assignment]


@pytest.fixture
def subjects_not_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Token-minting paths read the subject's revocations from ClickHouse;
    none is revoked here."""
    import server.auth.revocation as revocation

    async def _not_revoked(subjects: list[str], *, issued_at: int, org: str = "") -> bool:
        return False

    monkeypatch.setattr(revocation, "subjects_revoked", _not_revoked)


@pytest.fixture(autouse=True)
def _grant_claims_in_memory() -> Iterator[None]:
    """Grant changes claim in process memory: the unit fakes have no lease table.
    A test that drives the real claim patches `grant_claims.take` itself. No
    `monkeypatch` here: requesting it would set it up ahead of the settings guard."""
    from server.auth import grant_claims
    from tests.unit.claims_fake import MemoryClaims

    before = grant_claims.take
    grant_claims.take = MemoryClaims().take  # type: ignore[assignment]
    yield
    grant_claims.take = before


@pytest.fixture(autouse=True)
def _dependents_claimed_in_memory() -> Iterator[None]:
    """The writers of the dependents record claim it in process memory: the unit fakes
    have no lease table. No `monkeypatch`, as above."""
    from server.code.app.index import dependents

    locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    @asynccontextmanager
    async def claim(org: str, ns: str, key: str) -> AsyncIterator[None]:
        async with locks.setdefault((org, ns, key), asyncio.Lock()):
            yield

    before = dependents._record_claim
    dependents._record_claim = claim  # type: ignore[assignment]
    yield
    dependents._record_claim = before


@pytest.fixture(autouse=True)
def _no_parent_revoked_in_the_store() -> Iterator[None]:
    """A mint reads the parent's revocations from ClickHouse; unit fakes have no
    such table. test_delegation.py drives the real read. No `monkeypatch`, as above."""
    from server.auth import delegation

    async def not_revoked(*_a: Any, **_k: Any) -> None:
        return None

    before = delegation._refuse_a_revoked_parent
    delegation._refuse_a_revoked_parent = not_revoked  # type: ignore[assignment]
    yield
    delegation._refuse_a_revoked_parent = before


@pytest.fixture(autouse=True)
def _nobody_deactivated_over_scim() -> Iterator[None]:
    """An SSO sign-in reads whether SCIM deactivated the email; unit fakes have
    no such table. test_scim.py drives the real read. No `monkeypatch`, as above."""
    from server.auth import scim

    async def not_deactivated(email: str, *, org: str = "") -> bool:
        return False

    from server.auth import authz

    before = scim.deactivated
    scim.deactivated = not_deactivated  # type: ignore[assignment]
    authz._READING.clear()  # the acted-for check's reads in flight, which a closed loop may leave
    yield
    scim.deactivated = before
    authz._READING.clear()


@pytest.fixture(autouse=True)
def _no_memory_webhooks() -> Iterator[None]:
    """A memory write reads the webhook registry once per refresh interval, and
    the unit fakes have no such table: every test starts with an empty copy that
    is never read again. test_memory_webhooks.py sets the copy itself. No
    `monkeypatch`: requesting it would set it up ahead of the settings guard."""
    from server.memory.app import webhooks

    webhooks._registry._reset_for_tests({}, read_age_s=0.0, due_in_s=float("inf"))
    yield
    webhooks._registry._reset_for_tests({}, read_age_s=None, due_in_s=0.0)


@pytest.fixture(autouse=True)
def _not_draining() -> Iterator[None]:
    """A test that ran an app's lifespan leaves the process marked draining,
    which the workers lease reads: every test starts serving."""
    from server.core import readiness

    readiness._draining = False
    yield
    readiness._draining = False


@pytest.fixture(autouse=True)
def _no_session_tool_observations() -> Iterator[None]:
    """A session capture reads its session's tool observations before it is extracted
    (`fix_records.session_steps`), and the unit fakes hold none: every test starts with
    a session that made no tool call. test_fix_record.py sets the steps itself. No
    `monkeypatch`: requesting it would set it up ahead of the settings guard."""
    from server.memory.app import fix_records

    async def _none(state: object) -> list[dict[str, Any]]:
        return []

    before = fix_records.session_steps
    fix_records.session_steps = _none
    yield
    fix_records.session_steps = before


@pytest.fixture(autouse=True)
def _no_quota_key() -> Iterator[None]:
    """A test that verifies a bearer sets the ClickHouse quota key in this
    context; clear it so the next test's queries carry none."""
    from server.core import ch

    ch.quota_key_var.set("")
    yield
    ch.quota_key_var.set("")


@pytest.fixture(autouse=True)
def _network_left_untouched() -> Iterator[None]:
    """Fail a test that tried to connect to or resolve a remote host."""
    _network_attempts.clear()
    yield
    if _network_attempts:
        tried = sorted(set(_network_attempts))
        _network_attempts.clear()
        pytest.fail("test tried to reach the network: " + ", ".join(tried))


@pytest.fixture(autouse=True)
def _process_state_left_as_found(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail a test that leaves the environment, the working directory,
    `logging.disable` or a running non-daemon thread behind. Use
    `monkeypatch.setenv/delenv/chdir` and join what you start. The drift is put
    back first, so one leak does not cascade into later tests. The root logger
    is reset without failing (see `_reset_root_logger`).

    `sys.path` is not checked: bench modules insert their directory when first
    imported, which would blame whichever test imported them first.
    """
    env = dict(os.environ)
    cwd = os.getcwd()
    root = logging.getLogger()
    cli = sys.modules.get("server.cli.code_run")
    log_state = (root.level, list(root.handlers), bool(cli and cli._LOGGING_CONFIGURED))
    disabled = logging.root.manager.disable
    threads = set(threading.enumerate())
    yield
    _reset_root_logger(*log_state)
    drift = []
    changed_env = _restore_env(env)
    if changed_env:
        drift.append("environment " + ", ".join(changed_env))
    if os.getcwd() != cwd:
        drift.append(f"working directory {os.getcwd()}")
        os.chdir(cwd)
    if logging.root.manager.disable != disabled:
        drift.append(f"logging.disable({logging.root.manager.disable})")
        logging.disable(disabled)
    alive = _leaked_threads(threads)
    if alive:
        drift.append("running threads " + ", ".join(alive))
    if drift and request.node.path.relative_to(_REPO).as_posix() not in _KNOWN_PROCESS_STATE_LEAKS:
        pytest.fail("test left process state changed: " + "; ".join(drift))


def _is_test_double(obj: object) -> bool:
    """A mock (an autospec'd function included), an instance of a class defined under
    tests/, or a function or class defined under tests/ (a lambda included). An
    instance's `__module__` is its class's."""
    if isinstance(obj, types.FunctionType) and isinstance(
        obj.__dict__.get("mock"), unittest.mock.NonCallableMock
    ):
        return True  # create_autospec(fn) returns a plain function carrying its mock
    module = getattr(obj, "__module__", None)
    return isinstance(module, str) and module.startswith(("tests.", "test_", "unittest.mock"))


@pytest.fixture(autouse=True)
def _provider_clients_left_as_found() -> Iterator[None]:
    """Put back the LLM and embedder singletons, and empty the embedding cache,
    after every test. Fail a test that left its own fake cached.

    `get_llm_client()` and `get_embedder()` cache one client per process. A test
    that assigns a fake to the cache instead of patching the getter serves that
    fake to every later test, and the embedding LRU would answer a later test's
    texts with vectors an earlier test's embedder produced. A client the
    getter built is product state and is dropped quietly; a test double left
    behind fails the test that left it.
    """
    from server.embedding import _cache as embed_cache
    from server.embedding import embedder
    from server.llm import client as llm_client

    llm_before = (
        llm_client._cached,
        dict(llm_client._override_cache),
        dict(llm_client._wrapped_cache),
    )
    emb_before = (embedder._cached, dict(embedder._secondary))
    yield
    left = [
        name
        for name, now, before in (
            ("server.llm.client._cached", llm_client._cached, llm_before[0]),
            ("server.embedding.embedder._cached", embedder._cached, emb_before[0]),
        )
        if now is not before and _is_test_double(now)
    ]
    llm_client._cached = llm_before[0]
    llm_client._override_cache = llm_before[1]
    llm_client._wrapped_cache = llm_before[2]
    embedder._cached = emb_before[0]
    embedder._secondary.clear()
    embedder._secondary.update(emb_before[1])
    embed_cache._cache.clear()
    embed_cache._INFLIGHT.clear()
    if left:
        pytest.fail(
            "test left a test double in a provider cache: "
            + ", ".join(left)
            + " — patch get_llm_client / get_embedder with monkeypatch instead"
        )


@pytest.fixture(autouse=True)
def _provider_keys_left_empty() -> Iterator[None]:
    """Start and end every test with no saved provider keys installed.

    Loading a model configuration (`provider_runtime.load_active_configuration`)
    installs the keys saved with it, and `provider_key` answers from the installed
    keys before it reads the environment, so keys a test leaves installed are the
    keys of every later test in the process. The process starts with none, so there
    is nothing to save and put back. Installed keys are product state, so they are
    dropped here rather than failing the test that installed them.
    """
    from server.core.provider_keys import install_provider_keys

    install_provider_keys({})
    yield
    install_provider_keys({})


def _is_repo_file(path: str, *, tests: bool) -> bool:
    """Whether `path` is a repository file outside a dot directory such as .venv, and,
    unless `tests`, outside tests/ (whose fakes are the doubles)."""
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(_REPO):
        return False
    top = resolved.relative_to(_REPO).parts[0]
    return not top.startswith(".") and (tests or top != "tests")


def _source_modules_since(modules_before: set[str], *, tests: bool = False) -> list[str]:
    """The repository modules (tests/ helpers too when `tests`) imported since
    `modules_before`, skipping entries without a file: blocked imports (`None`), builtins
    and namespace packages."""
    return [
        name
        for name in sys.modules.keys() - modules_before
        if (path := getattr(sys.modules.get(name), "__file__", None))
        and _is_repo_file(path, tests=tests)
    ]


def _double_bound_at_import(modules_before: set[str]) -> bool:
    """Whether a source module imported since `modules_before` holds a test double.

    A module that runs `from pkg import Name` binds whatever `pkg.Name` is at that
    moment. When its first import in the process happens while a test patches
    `pkg.Name`, the module keeps the double after the patch ends, and every later
    test that uses it sees the double (an `isinstance(x, Name)` raises TypeError).
    """
    return any(
        _is_test_double(value)
        for name in _source_modules_since(modules_before)
        for value in vars(sys.modules[name]).values()
    )


@pytest.fixture(autouse=True)
def _test_double_bound_at_import_dropped() -> Iterator[None]:
    """After a test that left a test double bound in a source module it first imported, drop
    every repository module first imported during the test, tests/ helpers included (one may
    have bound a name from the poisoned module), from `sys.modules` and from its package, so
    the next import binds the real names. Teardown runs after the test's own patches are
    undone. A module first imported in a module-, class- or session-scoped fixture is
    outside the window.
    """
    before = set(sys.modules)
    yield
    if not _double_bound_at_import(before):
        return
    for name in _source_modules_since(before, tests=True):
        module = sys.modules.pop(name)
        # `from package import leaf` returns the package attribute when it is set,
        # without importing again.
        package, _, leaf = name.rpartition(".")
        parent = sys.modules.get(package)
        if parent is not None and getattr(parent, leaf, None) is module:
            delattr(parent, leaf)


@pytest.fixture(autouse=True)
def _process_caches_cold() -> Iterator[None]:
    """Every process cache (`server.core.ttl_cache.TtlCache`) empty before and after
    each test: a cache a test filled from one fake would answer the next test's reads
    (a person's spellings, a SCIM decision, a namespace's probe verdicts, a repository
    map), an order-dependent failure."""
    from server.core.ttl_cache import clear_all

    clear_all()
    yield
    clear_all()


@pytest.fixture(autouse=True)
def _corpus_stats_cache_left_empty() -> Iterator[None]:
    """The code-search corpus-statistics cache is module state behind a TTL
    (`code_index.corpus_stats`, keyed by org/namespace/term). Eighteen unit
    files count the `code_corpus_stats` reads their fake repos serve; a
    cache warmed by one would answer the next test's tokens without a read.
    Empty before and after every test."""
    from server.code.app.index import corpus_stats

    corpus_stats.reset_for_tests()
    yield
    corpus_stats.reset_for_tests()


@pytest.fixture(autouse=True)
def _auth_context_left_as_found() -> Iterator[None]:
    """Fail a test that leaves a principal in `current_auth_var`.

    A sync test calling `set_current_auth(...)` writes the main thread's
    context, which every later test inherits: `_actor()` in the lock handler
    then reports that principal instead of the requested one. The value is
    reset before failing so the leak stops at the test that caused it.
    """
    token = current_auth_var.set(None)
    yield
    leaked = current_auth_var.get()
    current_auth_var.reset(token)
    if leaked is not None:
        pytest.fail(
            f"test left current_auth_var set to {leaked.subject!r}@{leaked.org!r}: "
            "reset it with set_current_auth(None) in a finally or a fixture"
        )


@pytest.fixture(autouse=True)
def _request_repo_left_as_found() -> Iterator[None]:
    """Start every test with no request repository, client, lineage or branch, and put
    back what was there: a sync test that publishes one writes the main thread's context,
    and every later test's search, context.pack and for_file would then leave out what
    that repository's instruction file carries, or serve another line's scoped rows."""
    from server.memory.domain import request_repo

    tokens = [
        (var, var.set(""))
        for var in (
            request_repo._REQUEST_REPO,
            request_repo._REQUEST_CLIENT,
            request_repo._REQUEST_LINEAGE,
            request_repo._REQUEST_BRANCH,
        )
    ]
    yield
    for var, token in reversed(tokens):
        var.reset(token)


@pytest.fixture(autouse=True)
def _unmapped_person_left_as_found() -> Iterator[None]:
    """Start every test with no unmapped person and no ignored header, and put back what
    was there: a sync test that calls `unmapped_person.bind` writes the main thread's
    context, and every later ledger row and read receipt of a request that binds nothing
    would name that person."""
    from server.auth import unmapped_person

    named, ignored = unmapped_person._named.set(""), unmapped_person._ignored.set(False)
    yield
    unmapped_person._ignored.reset(ignored)
    unmapped_person._named.reset(named)


@pytest.fixture(autouse=True)
def _query_tag_left_as_found() -> Iterator[None]:
    """Restore `ch.query_tag_var` after every test.

    A sync test that runs a worker pass calls `set_worker_identity`, which tags
    the main thread's context `worker.<name>`; every later test inherits it, and
    the CLI-dispatch test that checks the tag it restores sees the leak (seen
    under random order in CI). A tag is attribution only, so it is reset here
    rather than failing the leaking test.
    """
    from server.core.ch import query_tag_var

    token = query_tag_var.set("")
    yield
    query_tag_var.reset(token)


@pytest.fixture(autouse=True)
def _genai_identity_left_as_found() -> Iterator[None]:
    """Start every test with no request identity and restore the previous one: a
    test that calls an MCP outcome helper outside a call would otherwise leave its
    capture level for the next test."""
    from server.observability import genai

    with genai.cleared_identity():
        yield


@pytest.fixture(autouse=True)
def _cost_accumulator_left_as_found() -> Iterator[None]:
    """Start every test with no cost accumulator, and put back what was there.

    `cost_accumulator.begin_op()` binds the op's tally to the current context, and a
    sync test that calls it binds the main thread's: every later test in the process
    then prices its rows into that tally, so a path that runs only inside a request
    ran (and was covered) only after such a test. A tally is accounting only, so it
    is reset here rather than failing the test that bound it.
    """
    from server.observability.cost_accumulator import _current

    token = _current.set(None)
    yield
    _current.reset(token)


@pytest.fixture(autouse=True)
def _degradation_notes_left_as_found() -> Iterator[None]:
    """Start every test with no degradation note list, and put back what was there:
    a sync test that calls `degradations.begin()` or `note()` binds the main thread's
    list, and every later test's responses would then carry its notes."""
    from server.observability.degradations import _notes

    token = _notes.set(None)
    yield
    _notes.reset(token)


@pytest.fixture(autouse=True)
def _request_work_left_as_found() -> Iterator[None]:
    """Start every test with no request work bag, and put back what was there: a sync
    test that binds one (`request_work.begin()`, an assistant answer's row) binds the
    main thread's, and every later test's `request_work.age_s()` then counts from that
    bag, so a `context.pack` deadline is spent before its test starts."""
    from server.core.request_work import _current

    token = _current.set(None)
    yield
    _current.reset(token)


@pytest.fixture(autouse=True)
def _election_term_left_as_found() -> Iterator[None]:
    """Start every test in no workers term, and put back what was there: a sync test that
    begins a pass under a held or `on` lease binds its term in the main thread's context,
    and every later test's leader-only write would then carry its token or none."""
    from server.core.election_fence import NO_TERM, _term

    token = _term.set(NO_TERM)
    yield
    _term.reset(token)


@pytest.fixture(autouse=True)
def _pass_context_left_as_found() -> Iterator[None]:
    """Start every test with no worker pass bound in pass_context or the org registry, put
    back what was there, and fail a test that leaves one bound.

    `pass_context.begin` binds a pass, and the org registry's pass with it, to the current
    context. A sync test or sync fixture that calls it binds the main thread's context,
    which every later test inherits: `ensure_pass` then hands a later test the leaked pass
    with the failures noted on it, and the registry charges that test's warnings to the
    leaked worker. pytest-asyncio runs an async test in a copy of the context and puts
    back what an async fixture bound, so this sees only what sync code left; that is the
    leak it is for. `_election_term_left_as_found` puts back the election term `begin`
    also binds.
    """
    from server.core.org_registry import _pass
    from server.workers.pass_context import _current

    pass_token, registry_token = _current.set(None), _pass.set(None)
    yield
    bound, registry_bound = _current.get(), _pass.get()
    _pass.reset(registry_token)
    _current.reset(pass_token)
    leaked: list[str] = []
    if bound is not None:
        leaked.append(f"a pass of {bound.worker!r} in pass_context")
    if registry_bound is not None:
        leaked.append(f"a pass of {registry_bound[0]!r} in org_registry")
    if leaked:
        pytest.fail(
            f"test left {' and '.join(leaked)} bound: clear it with pass_context.clear() "
            "in a finally or a fixture's teardown"
        )


@pytest.fixture(autouse=True)
def _budget_shape_left_as_found() -> Iterator[None]:
    """Start every test with no budget shape noted, put back what was there, and fail a
    test that leaves one noted.

    A handler notes its request's shape in the context it runs in (`note_budget_shape`),
    and `decision_trust.row_trust` notes it when called, not when awaited. A sync test
    that calls such a function outside a coroutine notes the main thread's shape, which
    every later test inherits: a later test that checks the shape its call noted reads
    the leaked one. Async tests run in a copy of the context, so this sees only what
    sync code left.
    """
    from server.observability.budget_shape import budget_shape_var

    token = budget_shape_var.set("")
    yield
    left = budget_shape_var.get()
    budget_shape_var.reset(token)
    if left:
        pytest.fail(
            f"test left the budget shape {left!r} noted: make the call that notes it "
            "inside a coroutine, as a handler does"
        )


@pytest.fixture(autouse=True)
def _hint_code_left_as_found() -> Iterator[None]:
    """Start every test with no mentor hint code published, put back what was there, and
    fail a test that leaves one published.

    The transports' mentor helpers publish the code of the hint a call is told in the
    context they run in (`ledger.set_hint_context`). A sync test that calls one, or sets
    the code itself, publishes it in the main thread's context, which every later test
    inherits: every ledger row a later test builds then carries it as `out_hint_code`.
    Async tests and `asyncio.run` run in a copy of the context, so this sees only what
    sync code left.
    """
    from server.observability.ledger import _hint_code_var

    token = _hint_code_var.set("")
    yield
    left = _hint_code_var.get()
    _hint_code_var.reset(token)
    if left:
        pytest.fail(
            f"test left the mentor hint code {left!r} published: call the helper in a "
            "copy of the context, or clear it with ledger.set_hint_context('')"
        )


@pytest.fixture(autouse=True)
def _postgres_wiring_left_as_found() -> Iterator[None]:
    """Put back the registered security mirrors and ClickHouse statement guards after
    every test.

    `server.wiring.wire` registers both in Postgres mode only, and every in-process CLI
    command runs it (`server.cli.dispatch.run_parsed`), as does the first import of
    `server.main`. A test that runs one under a patched `pg.enabled` would leave the
    session's ClickHouse-mode wiring in Postgres mode: every later test's publication
    lanes would start mirror senders that open a Postgres pool with no DSN, and the
    mirrors' statement guard would make a read of `loom.namespaces` or `loom.code_repos`
    wait on its barrier, which reads the owed deliveries from Postgres, and refuse a
    write to either with `MirrorWriteRefused`. Wiring is product behaviour, not the
    test's own change, so it is put back here rather than failing the test that ran it.
    """
    from server.core import ch, pg_mirrors

    mirrors, guards = pg_mirrors._mirrors, ch._STATEMENT_GUARDS
    mirrors_before, guards_before = dict(mirrors), list(guards)
    yield
    mirrors.clear()
    mirrors.update(mirrors_before)
    guards[:] = guards_before


@pytest.fixture(autouse=True)
def _trace_tasks_left_as_found() -> Iterator[None]:
    """Drain `code_common._TRACE_TASKS` after every test.

    The set holds the fire-and-forget `code_search_trace` writes of the
    running loop. A test that schedules one inside `asyncio.run()` and does
    not await it leaves a task bound to a loop that is now closed; the next
    test to `gather(*_TRACE_TASKS)` on its own loop then fails with "The future
    belongs to a different loop" — seen under pytest-randomly seed
    349018290131. `schedule_code_trace` prunes such tasks itself; this keeps a
    test that only reads the set from inheriting another test's leftovers.
    """
    yield
    code_common._TRACE_TASKS.clear()


@pytest.fixture(autouse=True)
def _pg_state_on_the_shared_loop(_shared_loop: asyncio.AbstractEventLoop) -> Iterator[None]:
    """Fail a test that leaves a Postgres pool, its close or its opening registered for an
    event loop other than the session's (one `asyncio.run` opened, or the test's own
    function loop, closed by now), and forget it: `pg.close_pool()` on another loop
    refuses while it is held (`tests/_loop_state.py`). Its name sorts before every
    autouse fixture that takes `monkeypatch`, so a registry a test patched in is put back
    before it reads them."""
    yield
    if forgotten := _loop_state.forget_state_off(_shared_loop):
        pytest.fail(forgotten, pytrace=False)


@pytest.fixture(autouse=True)
def _worker_cursors_left_empty() -> Iterator[None]:
    """A worker's next page must not depend on a previous test's pass."""
    if module := sys.modules.get("server.memory.workers.projection_repair"):
        module._after = None
    yield
    if module := sys.modules.get("server.memory.workers.projection_repair"):
        module._after = None


@pytest.fixture(autouse=True)
def _model_call_holds_left_empty() -> Iterator[None]:
    """Leave no job's held work, and no gateway hold, to the next test.

    A job that met a held identity (`server.workers.holds`) leaves that work out of
    its next selections, and the gateway holds an identity's job calls
    (`server.llm.gateway`): either, kept, would make a later test's selection or call
    depend on what an earlier test refused. A dependency outage a pass confirmed
    (`dependency_holds`) would hold a later test's pass, and its backoff would double.
    """
    yield
    from server.knowledge.app import dependency_holds
    from server.llm import gateway
    from server.workers import holds

    holds._reset_for_tests()
    dependency_holds._reset_for_tests()
    gateway._held.clear()
    from server.llm import customer

    customer._logged_at.clear()
    from server.core import errors

    errors._logged_at.clear()  # each test sees its own tokenless failures logged


@pytest.fixture(autouse=True)
def _cell_router_fresh() -> Iterator[None]:
    """`server.core.cell_router` keeps the directory's answer, a sticky `serving` and whether
    a background reader runs for the process's life: every test starts with none read."""
    from server.core import cell_router

    cell_router._reset_for_tests()
    yield
    cell_router._reset_for_tests()


@pytest.fixture(autouse=True)
def _repair_walks_fresh() -> Iterator[None]:
    """The embedding worker and the entity extractor keep their walk's exact position and
    the entity backlog as module state: every test starts with none. The walk's org read
    answers an empty table, and its reads within an agent no key, unless a test fakes
    them, so a pass that a test drives with fakes of the other reads sends no statement
    to the default client."""
    from server.memory import store as memory_repo
    from server.memory.workers import embedding, entity_extractor, repair_walk
    from server.observability import metrics_gauges

    async def no_org(after: str, **_: Any) -> None:
        return None

    async def no_keys(*_: Any, **__: Any) -> int:
        return 0

    async def no_key(*_: Any, **__: Any) -> None:
        return None

    reads = (memory_repo.next_memory_org, memory_repo.agent_keys_through, memory_repo.agent_key_at)
    memory_repo.next_memory_org = no_org  # type: ignore[assignment]
    memory_repo.agent_keys_through = no_keys  # type: ignore[assignment]
    memory_repo.agent_key_at = no_key  # type: ignore[assignment]
    walks = (embedding._walk, entity_extractor._walk)
    embedding._walk = repair_walk.Walk("embedding_worker")
    entity_extractor._walk = repair_walk.Walk("entity_extractor")
    entity_extractor._backlog_keys.clear()
    entity_extractor._queued = None
    yield
    (
        memory_repo.next_memory_org,
        memory_repo.agent_keys_through,
        memory_repo.agent_key_at,
    ) = reads  # type: ignore[assignment]
    embedding._walk, entity_extractor._walk = walks
    entity_extractor._backlog_keys.clear()
    entity_extractor._queued = None
    metrics_gauges._repair_walk_started.clear()


def _reset_deferred_ledgers() -> None:
    from server.core import namespace_write_marks
    from server.memory.app import drops, graph_write_marks, read_batch
    from server.memory.store import usage as memory_repo_usage

    memory_repo_usage._reset_for_tests()
    drops._reset_for_tests()
    namespace_write_marks._reset_for_tests()
    graph_write_marks._reset_for_tests()
    read_batch._reset_for_tests()


@pytest.fixture(autouse=True)
async def _tasks_left_as_found() -> Any:
    """Cancel the tasks a test started on the session loop and left pending.

    The unit suite runs every async test on one session loop, so a task a
    test creates and never awaits keeps running into the tests after it —
    and resolves `server.core.ch.get_client()` at that moment, which is then the
    NEXT test's fake client. `memory.ask` starts its knowledge lookup as a
    task at the top of the call and awaits it only on the synthesis path;
    an ask that abstains could leave the lookup pending, and its knowledge-chunk
    SELECT would land in a later test's statement-counting fake. The ask
    cancels the task on its early returns; this guard is the general rule:
    whatever a test leaves pending is cancelled and drained before the next
    test, so a leak stops at the test that caused it instead of failing a
    bystander. Tasks that existed before the test (session fixtures'
    servers, the loop's own) are left alone.

    Each pass first empties the deferred ledgers (usage, drops, namespace and
    graph write marks, the read batch) and stops their timers and flusher: a
    flush left armed would write into a later test's client and leave a
    deferred task that `drain_task_sets` counts.
    """
    before = set(asyncio.all_tasks())
    yield
    current = asyncio.current_task()

    def pending() -> list[asyncio.Task[Any]]:
        return [t for t in asyncio.all_tasks() - before if t is not current and not t.done()]

    # A cancelled task's done callback can re-arm a timer or spawn a graph-marks
    # end task, so the reset and the sweep repeat. A task still pending after
    # three passes is cancelled too, and fails the test unless something (the
    # ledger reset, for the usage flusher) was already cancelling it.
    unstopped: list[asyncio.Task[Any]] = []
    for last in (False, False, False, True):
        _reset_deferred_ledgers()
        leaked = pending()
        if not leaked:
            return
        if last:
            unstopped = [t for t in leaked if not t.cancelling()]
        for t in leaked:
            t.cancel()
        await asyncio.gather(*leaked, return_exceptions=True)
    _reset_deferred_ledgers()
    if unstopped:
        pytest.fail(f"cancelling the tasks a test left kept starting new ones: {unstopped}")


@pytest.fixture(autouse=True)
def _tracker_contract_not_enforced() -> Iterator[None]:
    """Before the first tracker read of a process the source's
    schema is compared with the record contract through the source's own
    credential. Unit tests fake the upstream one statement at a time, so the
    gate is off here unless a test turns it on (with monkeypatch); its cache
    is empty before and after every test."""
    from server.tracker.app import contract
    from server.tracker.store.source import contract_reports as reports

    contract._enforce = False
    reports.reset_for_tests()
    yield
    contract._enforce = True
    reports.reset_for_tests()


@pytest.fixture(autouse=True)
def _vector_read_state_not_probed() -> Iterator[None]:
    """`CHClient.connect()` probes the vector read state
    (coded columns, patch parts) and the replicas' versions for
    the condition cache. Unit clients are fakes, so both connect probes are
    replaced by no-ops here and the module state starts
    and ends empty — a test that wants a reading sets it
    (`vector_codes_state.set_coded`, `patch_parts.set_reading`). Set by hand
    for the reason given above."""
    from server.core import ch as ch_mod
    from server.core.vectors import codes_state as vector_codes_state
    from server.core.vectors import patch_parts

    async def _not_probed(_client: Any) -> None:
        return None

    before = ch_mod._probe_vector_state
    guard = ch_mod._turn_off_unsafe_condition_cache
    ch_mod._probe_vector_state = _not_probed  # type: ignore[assignment]
    ch_mod._turn_off_unsafe_condition_cache = _not_probed  # type: ignore[assignment]
    vector_codes_state.reset()
    patch_parts.reset()
    yield
    ch_mod._probe_vector_state = before  # type: ignore[assignment]
    ch_mod._turn_off_unsafe_condition_cache = guard  # type: ignore[assignment]
    vector_codes_state.reset()
    patch_parts.reset()


@pytest.fixture(autouse=True)
def _coverage_sources_not_read() -> Iterator[None]:
    """A search's coverage reads its namespaces' sources and their sync states beside
    the search (`coverage_sources`). Unit clients are fakes, so that read answers that
    no namespace holds a source; a test of the read itself puts back the `_read` the
    module held when the test file was imported. Set by hand, as
    `_vector_read_state_not_probed` is: a `monkeypatch` taken here would be undone after
    `_settings_left_as_found` looks. A read still in flight belongs to the test's loop,
    so the next test starts with none."""
    from server.knowledge.app import coverage_sources

    async def no_sources(_org: str, namespaces: list[str]) -> dict[str, tuple[()]]:
        return {namespace: () for namespace in namespaces}

    before = coverage_sources._read
    coverage_sources._read = no_sources  # type: ignore[assignment]
    yield
    coverage_sources._read = before  # type: ignore[assignment]
    coverage_sources.reset()


@pytest.fixture
def codes_first_reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A deployment with the codes switch on, so a read of a coded table is codes first.
    The table readings start empty (`_vector_read_state_not_probed`); a test that wants a
    patch part or a plain column sets that reading."""
    from server.settings import settings

    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    yield


@pytest.fixture(autouse=True)
def _revocation_snapshot_loaded() -> Iterator[None]:
    """A unit test models a booted process: the revocation snapshot, the
    signing keyring, the model-call switch and the extraction policies have
    been read just now (all empty), and no creator's account state or
    service-account row is cached yet. Tests of the not-yet-loaded state set
    them back to not loaded. Saved and restored by hand, not through
    `monkeypatch`: requesting it here would set it up before
    `_settings_left_as_found` and so tear it down after that check."""
    import server.auth.delegation as delegation
    import server.auth.keyring as keyring
    import server.auth.revocation as rev
    import server.auth.service_accounts as service_accounts
    from tests.unit.switch_state import (
        policies_read_now,
        policies_unread,
        switch_off,
        switch_unread,
    )

    saved = rev._loaded, rev._loaded_at, keyring._view
    rev._loaded, rev._loaded_at = True, rev.time.monotonic()
    keyring._view = keyring._View(read_at=keyring.time.monotonic(), loaded=True)
    switch_off()
    policies_read_now({})
    delegation._account_active.clear()
    service_accounts._creators.clear()
    yield
    rev._loaded, rev._loaded_at, keyring._view = saved
    switch_unread()
    policies_unread()


# The scalar repository the code-plane fixtures model, with its repository-shaped
# settings (prefixes, release-branch globs, positive controls). The settings configure
# none by default, so a test that reads the scalar entry, the default code namespace or
# the repository's own prefixes and controls requests `scalar_code_repo`.
SCALAR_CODE_REPO: dict[str, Any] = {
    "code_org": "clickhouse",
    "code_namespace": "code-clickhouse",
    "code_repo": "ClickHouse/ClickHouse",
    "code_git_dir": "var/code_repos/clickhouse.git",
    "code_git_remote": "https://github.com/ClickHouse/ClickHouse.git",
    "code_git_branch": "master",
    "code_path_prefixes": "src/,base/,programs/,tests/,ci/",
    "code_git_extra_branches": "2[5-9].*",
    "code_summary_churn_prefixes": "src/",
    "code_summary_churn_exclude": "base/,contrib/",
    "code_search_pr_leg_path_prefixes": "src/",
    "code_coverage_control_symbol": "arrayJoin",
    "code_setting_control": "max_threads",
}


@pytest.fixture
def scalar_code_repo(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Configure `SCALAR_CODE_REPO` as the deployment's scalar code entry for one
    test; returns the values set."""
    for name, value in SCALAR_CODE_REPO.items():
        monkeypatch.setattr(settings, name, value)
    return dict(SCALAR_CODE_REPO)


@pytest.fixture(autouse=True)
def _clickhouse_preflight_passes() -> Iterator[None]:
    """Boot and `loom migrate` check a real ClickHouse before they connect
    (`server.core.schema.preflight`), and the doctor reads its version. Unit tests
    run against fakes, so the check answers ready on an admitted version;
    tests/unit/test_ch_preflight.py covers both. Set by
    hand, like the vector probe above, so it is undone after the settings
    guard has looked."""
    from server.core.schema import preflight

    ready = preflight.Server(version="26.9.1.882", keeper=True, lightweight_updates=True)
    before = preflight.require_ready, preflight.read_oldest_version
    preflight.require_ready = lambda **_: ready  # type: ignore[assignment]
    preflight.read_oldest_version = lambda: ready.version  # type: ignore[assignment]
    yield
    preflight.require_ready, preflight.read_oldest_version = before  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _no_revocations_left_behind() -> Iterator[None]:
    """A test's revocations stay in it: the process snapshot, a new Postgres-mode snapshot
    for each test (a write changes it in place), installed as a full read installs it so the
    checks read it, and the recent local writes a later refresh would lay over its read.
    `_revocation_snapshot_loaded` puts `_loaded` back."""
    from server.auth import revocation

    saved = (
        revocation._revoked_jtis,
        revocation._revoked_folded,
        revocation._revoked_before,
        revocation._cut_off,
        revocation._pg,
    )
    revocation._install(revocation._Snapshot())
    revocation._recent.clear()
    yield
    (
        revocation._revoked_jtis,
        revocation._revoked_folded,
        revocation._revoked_before,
        revocation._cut_off,
        revocation._pg,
    ) = saved
    revocation._recent.clear()


@pytest.fixture
def no_directory_ties(monkeypatch: pytest.MonkeyPatch) -> None:
    """A revoke reads the spellings the directory ties to its subject (none here),
    whether a verified account holds it (when another spelling is tied), and the
    rows stored under them (each as given, and none revoked). A tie an earlier test
    left in the alias cache is not read."""

    async def _alone(org: str, subject: str, ch: Any) -> list[str]:
        return [subject]

    async def _as_given(
        org: str, ns: str, spellings: list[str], *, rows: str = "live", **_: Any
    ) -> list[str]:
        return [] if rows == "all" else list(dict.fromkeys(spellings))  # no revoked rows

    async def _tie(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
        # Through whatever `read_aliases` a test sets: held when it ties another
        # spelling, so a handle that is itself the address is not represented here
        # (test_aliases_verified_email_sql.py runs that case on the real rows).
        from server.auth import aliases

        spellings = await aliases.read_aliases(org, subject, None)
        return spellings, len(spellings) > 1

    from server.auth import aliases

    aliases._CACHE.clear()
    monkeypatch.setattr("server.auth.aliases.read_aliases", _alone)
    monkeypatch.setattr("server.auth.aliases.verified_tie", _tie)
    monkeypatch.setattr("server.identity.store.grants.stored_spellings", _as_given)


@pytest.fixture
def off_code_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin revoke reads neither the self-service registry nor a directory
    row to learn whether its namespace is a code index: it is not one."""

    async def _no_repo(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr("server.code.app.index.maintainers.read_repo", _no_repo)


@pytest.fixture
def no_mirrors(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespaces an erasure covers have no mirror, for a saga or census run without
    a ClickHouse."""

    async def _none(org: str, namespaces: list[str], **_: object) -> dict[str, str]:
        return {}

    monkeypatch.setattr("server.knowledge.app.mirrors.mirrors_of", _none)


@pytest.fixture(autouse=True)
def _no_code_erasure_running() -> Iterator[None]:
    """No erasure reaches a code namespace and no work holds one, for every test that
    does not say otherwise: unit fakes answer statements by shape, so the ledger read and
    the purge's in-use check would read rows nobody wrote. Not through `monkeypatch`, so a
    test's own monkeypatch is undone before the settings check."""
    from server.code.app.index import erasing

    async def _not_erased(org: str, namespace: str) -> bool:
        return False

    async def _free(*_a: object, **_k: object) -> str:
        return ""

    before = erasing.being_erased, erasing._holder
    erasing.being_erased, erasing._holder = _not_erased, _free  # type: ignore[assignment]
    yield
    erasing.being_erased, erasing._holder = before  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def isolated_retirement_gate(monkeypatch):
    """Each test models a fresh process; permanent shutdown cannot leak between them."""
    from server.core import retirement

    monkeypatch.setattr(retirement, "_gate", retirement.RetirementGate())


@pytest.fixture(autouse=True)
def lease_row_table(monkeypatch):
    """Under Postgres a lease is a row of `loom.leases`: a test that switches to Postgres
    mode takes its leases in this table, as `memory_insert_keeper` plays the KeeperMap."""
    from tests.unit.claims_fake import install_lease_rows

    return install_lease_rows(monkeypatch)


@pytest.fixture(autouse=True)
def memory_insert_keeper(monkeypatch):
    """Memory inserts use real lease logic against a private control-plane fake.

    Business-domain ClickHouse fakes need no Keeper SQL implementation. Tests of
    contention and failure can change this store or replace the fence explicitly.
    """
    from server.memory.app import working_memory
    from server.memory.store import refusals, write_fence
    from tests.unit.claims_fake import FakeLockTable

    keeper = FakeLockTable()
    monkeypatch.setattr(write_fence, "_lease_client", lambda ch: keeper)
    monkeypatch.setattr(refusals, "_lease_client", lambda ch: keeper)
    monkeypatch.setattr(refusals, "_admission_wait_s", lambda: 0.0)
    monkeypatch.setattr(working_memory, "_lease_client", lambda ch: keeper)
    monkeypatch.setattr(working_memory, "_admission_wait_s", lambda: 0.0)
    # Domain tests fail fast on deliberate contention; waiting has explicit coverage.
    monkeypatch.setattr(write_fence, "_admission_wait_s", lambda: 0.0)
    # A forget's ordered take refuses a zero wait; uncontended it never waits.
    monkeypatch.setattr(write_fence, "_deletion_wait_s", lambda: 1.0)
    return keeper


@pytest.fixture
def ts_compiler(monkeypatch: pytest.MonkeyPatch) -> str:
    """The TypeScript compiler `tsconfig_files.mjs` reads project file lists with.

    The TypeScript tier's harness stops without it, as it has no index to build,
    so the tests that discover, plan or merge projects run it for real. A tree
    without node or the `typescript` package skips them.
    """
    if not shutil.which("node"):
        pytest.skip("node is absent")
    for candidate in (
        os.environ.get("SCIP_TS_ORACLE_TYPESCRIPT"),
        _REPO / "frontend" / "node_modules",
        _REPO / "sdk" / "typescript" / "node_modules",
    ):
        if candidate and (Path(candidate) / "typescript" / "package.json").is_file():
            monkeypatch.setenv("SCIP_TS_ORACLE_TYPESCRIPT", str(candidate))
            return str(candidate)
    pytest.skip("the typescript package is absent")
