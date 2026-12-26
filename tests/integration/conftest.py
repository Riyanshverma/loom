"""Integration-suite tiers, prerequisites, diagnostics and cleanup.

Tiers (markers): an unmarked test runs on every pull request. `slow` spends
seconds of wall clock on purpose (lease lapses, retry exhaustion, refresh
cycles); `destructive` stops merges, runs OPTIMIZE or deletes whole scopes;
`provider` needs a real embedder or LLM and skips on the fakes; `recovery`
drives a failure and the path back from it.

Under the Lite harness (`LOOM_IT_LITE=1`, set by `tests/integration/_lite_server.py`),
a test marked `lite_differs(reason)` skips with its reason: it needs what Loom Lite does
not have by design. A test marked `undeclared` skips there too: Lite boots with mirrored
sources on, which sets the mirror latch.

A file marked `oldest_clickhouse` asserts behaviour that depends on the ClickHouse
release. It runs in the ordinary parts, and CI's `integration-oldest` job runs it once
more (`-m oldest_clickhouse`) on the oldest release Loom runs on.

A test marked `replicated_ch` runs against two or three ClickHouse replicas
(`two_replica_shape`, `two_replica_shape_pg`, `three_replica_shape`) and skips while their
compose stack is not running.

Prerequisites: an unset LOOM_BASE_URL skips the suite; a set but unhealthy
one fails it, because a configured server that does not answer is a broken
environment, not a missing one. ClickHouse is reached only at an explicit
LOOM_CH_HOST: without one, every client construction (the `ch_client`
fixture, `_resources.ch_client_from_env`, and the server package's own client
when a test calls handlers in-process) skips the test, so nothing lands in
whatever store listens on localhost.

On failure, the report carries the last Loom requests the test made (method,
path, status, X-Request-Id, latency) with credentials redacted, so a server
log line can be found by its request id.

Every request a test sends to a Loom route declares session protection, as does a `loom`
command it starts: once a mirror exists the deployment refuses an undeclared
session-content call. A case or file marked `undeclared` declares nothing and needs a
deployment without the latch: `make test` and CI run those cases before any mirror is made
(`-m undeclared`), then the rest (`-m "not undeclared"`) (`_session_protection`).

At session end every org minted by `unique_org` is purged from ClickHouse and
the residue is counted; LOOM_IT_KEEP_ROWS=1 keeps the rows for debugging.
Without LOOM_CH_HOST there is no store to purge from, and the run warns.
A source registry row written for a source worker is deleted when its test
ends (`worker_source_org`): after a ClickHouse restore `loom reconcile` removes
one whose account Postgres does not hold and refuses one no account can vouch
for, and the restore drills run before the purge. Under the Postgres authority the
session also fails when system.query_log holds a server statement on a ClickHouse
table moved to Postgres after its copy (`_moved_tables`).

Every async test and fixture runs on one event loop (pyproject.toml). A test that
leaves this process's Postgres pool or ClickHouse client on another loop (one
`asyncio.run` opened) fails at its teardown, and that state is forgotten: a later
`pg.close_pool()` on the shared loop would refuse while it is held. The pool a test
leaves on the shared loop is closed at its teardown, for the same reason the other way
round: a later test's close on a loop of its own (`_in_process.run`) would refuse.
"""

from __future__ import annotations

import asyncio
import collections
import os
import time
import warnings
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests import _loop_state
from tests._per_item_scope import handlers_run_as_a_read  # noqa: F401 — a fixture
from tests.integration import _moved_tables, _session_protection
from tests.integration._bisect_links import bisect_world  # noqa: F401 — a fixture
from tests.integration._redact import redact
from tests.integration._replica_shapes import (  # noqa: F401 — fixtures
    three_replica_shape,
    two_replica_shape,
    two_replica_shape_pg,
)
from tests.integration._required_receipts import (  # noqa: F401 — fixtures
    receipts_required,
    refusing_receipts,
)
from tests.integration._resources import (
    NO_CH_TARGET,
    ch_client_from_env,
    ch_target,
    ch_target_configured,
    minted_orgs,
    purge,
    purge_pg,
    remove_worker_sources,
    require_mirrored_sources,
    unique_org,
)
from tests.integration._tracker_contract_db import tracker_contract_db  # noqa: F401 — a fixture
from tests.integration._tracker_loom_store import synced_issues_corpus  # noqa: F401 — a fixture
from tests.integration._tracker_store_binding import tracker_store_binding  # noqa: F401 — a fixture

_TIERS = {
    "slow": "spends seconds of wall clock on purpose (lapses, retries, refresh cycles)",
    "destructive": "stops merges, runs OPTIMIZE or deletes whole scopes",
    "provider": "needs a real embedder or LLM provider; skips on the fakes",
    "recovery": "drives a failure and the recovery path back from it",
}
_REQUEST_LOG_DEPTH = 25


# Fixtures whose use puts a test in a tier, so the tier cannot drift from the
# prerequisite that defines it.
_TIER_BY_FIXTURE = {
    "require_real_embedder": "provider",
    "require_real_llm": "provider",
    "pause_loom_memory_merges": "destructive",
}


def pytest_configure(config: pytest.Config) -> None:
    from server.settings import settings
    from tests.integration._pg_database import require_pg_dsn

    require_pg_dsn(settings.storage_authority, os.environ)
    for name, doc in _TIERS.items():
        config.addinivalue_line("markers", f"{name}: {doc}")
    config.addinivalue_line(
        "markers",
        "oldest_clickhouse: asserts behaviour that depends on the ClickHouse release; "
        "CI runs it once more on the oldest release Loom runs on",
    )
    config.addinivalue_line(
        "markers",
        "replicated_ch: runs against two or three ClickHouse replicas "
        "(dev/docker-compose.ch-replicas-2.yml, -3.yml); skips while that stack is not "
        "running (tests/integration/_replica_shapes.py)",
    )


_LITE_LATCHED = (
    "Loom Lite: boots with mirrored sources on, which sets the mirror latch an undeclared "
    "client needs absent"
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Under the Lite harness, a test that needs what Lite does not have by design
    # (another ClickHouse user, a second writer killed mid-insert) skips with its reason.
    lite = os.environ.get("LOOM_IT_LITE") == "1"
    for item in items:
        for fixture, tier in _TIER_BY_FIXTURE.items():
            if fixture in getattr(item, "fixturenames", ()):
                item.add_marker(tier)
        if lite and (differs := item.get_closest_marker("lite_differs")):
            item.add_marker(pytest.mark.skip(reason=f"Loom Lite: {differs.args[0]}"))
        elif lite and item.get_closest_marker("undeclared"):
            item.add_marker(pytest.mark.skip(reason=_LITE_LATCHED))


@pytest.fixture(scope="session")
def control_plane_url() -> str:
    """The Loom server under test (LOOM_BASE_URL). Skips when unset and fails
    when set but not answering /v1/health with 200."""
    url = os.environ.get("LOOM_BASE_URL")
    if not url:
        pytest.skip(
            "Set LOOM_BASE_URL to a running Loom server (e.g. http://localhost:7777) "
            "after `make migrate`; see tests/integration/README.md."
        )
    try:
        with httpx.Client(base_url=url, timeout=5.0) as c:
            status = c.get("/v1/health").status_code
    except httpx.HTTPError as e:
        pytest.fail(f"LOOM_BASE_URL={url} is set but /v1/health failed: {e!r}", pytrace=False)
    if status != 200:
        pytest.fail(f"LOOM_BASE_URL={url} is set but /v1/health returned {status}", pytrace=False)
    _server_used.append(url)
    return url


# Set once a test reached the server: an unpurgeable run then warns.
_server_used: list[str] = []


@pytest.fixture
def ch_target_required() -> None:
    """For tests whose subprocesses (dev/ CLIs) read LOOM_CH_* themselves."""
    ch_target()


@pytest_asyncio.fixture
async def erasure_history(ch_target_required: None) -> AsyncIterator[None]:
    """A user erasure under Postgres reads names from ClickHouse history too."""
    from tests.integration._in_process import stores

    async with stores():
        yield


@pytest.fixture
def require_real_llm(control_plane_url: str) -> None:
    """Skip unless the server under test runs a real LLM (its /v1/health says
    so; the test process's own environment says nothing about the server's)."""
    with httpx.Client(base_url=control_plane_url, timeout=5.0) as c:
        if c.get("/v1/health").json().get("fake_llm"):
            pytest.skip("needs a real LLM provider (the server runs the fake LLM)")


@pytest.fixture
def require_real_embedder(control_plane_url: str) -> None:
    """Skip unless the server under test runs a real embedder (its /v1/health says so):
    ranking thresholds cannot hold on the fake one."""
    with httpx.Client(base_url=control_plane_url, timeout=5.0) as c:
        health = c.get("/v1/health").json()
    if health.get("fake_embedding"):
        pytest.skip("search-quality test needs a real embedder (server is on the fake embedder)")


@pytest_asyncio.fixture
async def agent(control_plane_url: str):
    """A Loom Agent in a unique namespace of `test-org`, authenticated with the
    `LOOM_API_KEY` the root conftest seeds for every test (or the caller's own)."""
    from loom import Agent

    ns = f"test-{os.urandom(4).hex()}"
    async with Agent(
        org="test-org",
        namespace=ns,
        agent="test-agent",
        base_url=control_plane_url,
        api_key=os.environ["LOOM_API_KEY"],
    ) as a:
        yield a


@pytest.fixture
def require_fake_llm(control_plane_url: str) -> None:
    """Skip unless the server under test runs the fake LLM, for a test that asserts
    what the fake writes (its /v1/health says so)."""
    with httpx.Client(base_url=control_plane_url, timeout=5.0) as c:
        if not c.get("/v1/health").json().get("fake_llm"):
            pytest.skip("asserts the fake LLM's output (the server runs a real provider)")


@pytest.fixture
def reference_extractor(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The reference extractor in this process, as the only service of a
    knowledge_ingest job the test runs in this process."""
    from loom_extractor import service
    from server.knowledge.app import extractors
    from server.settings import settings

    token = "t" * 24
    app = service.create_app(service.Config(token=token))
    monkeypatch.setattr(extractors, "transport", httpx.ASGITransport(app=app))
    monkeypatch.setattr(settings, "document_extractor_url", "http://extractor:8790")
    monkeypatch.setattr(settings, "document_extractors_json", "{}")
    monkeypatch.setattr(settings, "document_extractor_token", token)
    monkeypatch.setattr(settings, "document_extractor_tokens_json", "{}")
    extractors._declared.clear()
    yield
    extractors._declared.clear()


@pytest.fixture
def ch_client() -> Iterator[Any]:
    """Sync client on the configured store. Synchronous inserts, and no block
    deduplication: two identical event rows are two events."""
    client = ch_client_from_env(
        settings={"async_insert": 0, "wait_for_async_insert": 1, "insert_deduplicate": 0}
    )
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def mirrored_sources(control_plane_url: str, mint_test_token: Any) -> None:
    """Skip unless the server takes new mirrored sources (`require_mirrored_sources`)."""
    token = mint_test_token(org=unique_org("capabilities"), roles=["viewer"])
    require_mirrored_sources(control_plane_url, token)


@pytest.fixture
def worker_source_org(ch_client: Any) -> Iterator[Callable[[str], str]]:
    """Call it with each org the test writes a worker-marked source row in, by an op or
    by an insert; it answers the org. The rows are deleted when the test ends, passed
    or failed, and a row that survives fails the test (`remove_worker_sources`)."""
    orgs: list[str] = []

    def hold(org: str) -> str:
        orgs.append(org)
        return org

    yield hold
    remove_worker_sources(ch_client, orgs)


@pytest.fixture(scope="session", autouse=True)
def _no_implicit_clickhouse() -> Iterator[None]:
    """Without LOOM_CH_HOST, building any ClickHouse client skips the test.
    The driver's constructors, and the server's builder of a client for
    another ClickHouse, are the choke point: the server package's
    settings default to localhost:8123. Session-scoped, so module fixtures
    that connect are covered too."""
    if ch_target_configured():
        yield
        return
    import clickhouse_connect

    from server.core import remote_ch

    def _refuse(*_: Any, **__: Any) -> Any:
        pytest.skip(NO_CH_TARGET)

    mp = pytest.MonkeyPatch()
    mp.setattr(clickhouse_connect, "get_client", _refuse)
    mp.setattr(clickhouse_connect, "get_async_client", _refuse)
    mp.setattr(remote_ch, "driver_client", _refuse)
    try:
        yield
    finally:
        mp.undo()


_requests: collections.deque[str] = collections.deque(maxlen=_REQUEST_LOG_DEPTH)


def _entry(request: httpx.Request, response: httpx.Response | None, started: float) -> str:
    ms = (time.monotonic() - started) * 1000
    status = response.status_code if response is not None else "error"
    rid = response.headers.get("x-request-id", "-") if response is not None else "-"
    return redact(f"{request.method} {request.url} -> {status} rid={rid} {ms:.0f}ms")


@pytest.fixture(scope="session", autouse=True)
def _record_loom_requests() -> Iterator[None]:
    """Wrap httpx's send so every request a test makes lands in a short ring, and a
    request to a Loom route declares session protection (`_session_protection`), as does
    a `loom` command a test starts."""
    sync_send, async_send = httpx.Client.send, httpx.AsyncClient.send

    def send(self: httpx.Client, request: httpx.Request, **kw: Any) -> httpx.Response:
        started, response = time.monotonic(), None
        _session_protection.declare(request)
        try:
            response = sync_send(self, request, **kw)
            return response
        finally:
            _requests.append(_entry(request, response, started))

    async def asend(self: httpx.AsyncClient, request: httpx.Request, **kw: Any) -> httpx.Response:
        started, response = time.monotonic(), None
        _session_protection.declare(request)
        try:
            response = await async_send(self, request, **kw)
            return response
        finally:
            _requests.append(_entry(request, response, started))

    mp = pytest.MonkeyPatch()
    mp.setattr(httpx.Client, "send", send)
    mp.setattr(httpx.AsyncClient, "send", asend)
    mp.setenv(_session_protection.ENV, "v1")
    try:
        yield
    finally:
        mp.undo()


@pytest.fixture(autouse=True)
def _undeclared_mark(request: pytest.FixtureRequest) -> Iterator[None]:
    """A case marked `undeclared` tests a client that declares no session protection: none
    of its requests declares but one that names the header itself, and a `loom` command it
    starts does not either.

    The mark reaches the case and its function-scoped fixtures alone: a module- or
    session-scoped fixture is set up before this one, so its own httpx requests and a
    command it starts with this process's environment declare. The marked files' module
    fixtures start the plugin under test with an environment they build, which holds no
    `LOOM_SESSION_PROTECTION`, and the plugin's requests leave from its own process, never
    through this one's httpx: what they send undeclared is the client under test, and
    what they send themselves is setup."""
    if request.node.get_closest_marker("undeclared") is None:
        yield
        return
    with _session_protection.undeclared(), pytest.MonkeyPatch.context() as mp:
        mp.delenv(_session_protection.ENV, raising=False)
        yield


@pytest.fixture(autouse=True)
def _writes_run_as_an_on_process() -> Iterator[None]:
    """A pass or a leader write a test runs in this process carries no workers election
    term, as in an `on` process (`server.core.election_fence`); a test of the fence binds
    its own. Each test starts with no workers lease set: a pass binds the lease's term over
    this one, and the `off` lease an in-process lifespan leaves set holds no term, so a
    later test's fenced writes would match nothing."""
    from server.core import election_fence
    from server.workers import leader

    election_fence.bind(election_fence.UNFENCED)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(leader, "_CURRENT", None)
        yield
    election_fence.bind(election_fence.NO_TERM)


@pytest.fixture(autouse=True)
def isolated_retirement_gate() -> Iterator[None]:
    """Each test owns a fresh process gate; shutdown stays permanent within it."""
    from server.core import retirement

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(retirement, "_gate", retirement.RetirementGate())
        yield


@pytest.fixture(scope="session", autouse=True)
def _ch_connected_on() -> Iterator[_loop_state.Connected]:
    with _loop_state.ch_connects_recorded() as connected:
        yield connected


@pytest.fixture(autouse=True)
async def _store_state_on_the_shared_loop(
    _shared_loop: asyncio.AbstractEventLoop, _ch_connected_on: _loop_state.Connected
) -> AsyncIterator[None]:
    """Fail a test that leaves this process's Postgres pool or ClickHouse client on an
    event loop of its own (`asyncio.run`, a private loop), and forget that state, so the
    tests after it do not fail on it instead (`tests/_loop_state.py`). Then close the pool
    the test left on the shared loop: while it is open, a close on any other loop refuses,
    `_in_process.run`'s among them. The close runs after the forgetting, since state on
    another loop makes it refuse too, and under the Postgres authority after the work the
    test left running, which would open the pool again. No autouse fixture takes
    `monkeypatch`, so what a test patched is put back before it reads."""
    from server.core import pg
    from tests.integration import _in_process

    yield
    forgotten = _loop_state.forget_state_off(_shared_loop, _ch_connected_on)
    if pg.enabled():
        await _in_process.drain()
    await pg.close_pool()
    if forgotten:
        pytest.fail(forgotten, pytrace=False)


@pytest.fixture(autouse=True)
def _no_dependency_held() -> Iterator[None]:
    """A dependency outage an in-process job or turn confirmed (`dependency_holds`) would
    hold every later pass this process runs: each test ends with none held."""
    from server.knowledge.app import dependency_holds

    yield
    dependency_holds._reset_for_tests()


@pytest.fixture(autouse=True)
def _code_registry_read() -> Iterator[None]:
    """In-process code ops answer only once the self-service registry has been read
    (`repos.configured_repos`); the server under test reads it at boot, these tests
    stand in for that read (`test_code_repo_row_kind` covers the unread state)."""
    from server.code.domain.index import repos

    before = repos._registry_loaded
    repos._registry_loaded = True
    yield
    repos._registry_loaded = before


@pytest.fixture(autouse=True, scope="session")
def _operations_imported() -> None:
    """The server imports every op at boot (`server.transport.http`); in-process calls
    import them first too, or the first `code.symbol` lead leg imports the registry for
    its policy gate inside the call, and the definition's bounded reads time out."""
    import server.operations.registry  # noqa: F401


@pytest.fixture(autouse=True)
def _fresh_request_log() -> None:
    _requests.clear()


@pytest.fixture(autouse=True)
def _quick_intent_marks() -> Iterator[None]:
    """In-process writes resolve their intents in a batched mark every 10 s; a test
    waiting for one would wait that long. The batching itself is what a test drains.
    Its own patch, so a test's `monkeypatch.undo()` keeps it."""
    from server.memory.app import intent_marks

    with pytest.MonkeyPatch.context() as m:
        m.setattr(intent_marks, "FLUSH_S", 0.2)
        yield


@pytest.fixture(scope="session", autouse=True)
def _no_usage_meter_loop() -> Iterator[None]:
    """No usage-meter flush loop starts in this process: one that an in-process request
    or worker pass starts outlives its test and takes the versions `test_usage_meter.py`
    asserts. Session-scoped, so module fixtures are covered too; the totals are dropped at
    the end, so the exit hook flushes nothing."""
    from server.observability import usage_meter

    mp = pytest.MonkeyPatch()
    mp.setattr(usage_meter, "_start_loop", lambda: None)
    try:
        yield
    finally:
        mp.undo()
        usage_meter.reset()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Any:
    report = yield
    if report.failed and _requests:
        report.sections.append(("loom requests (newest last)", "\n".join(_requests)))
    return report


@pytest.fixture(scope="session", autouse=True)
def _purge_minted_orgs() -> Iterator[None]:
    yield
    orgs = minted_orgs()
    # Tests that write to ClickHouse directly use no server, and leave rows too.
    wrote = _server_used or ch_target_configured()
    if not orgs or not wrote or os.environ.get("LOOM_IT_KEEP_ROWS") == "1":
        return
    if not ch_target_configured():
        # HTTP-only tests may run against a remote server without a store to
        # purge from; say so rather than fail a run that wrote nothing here.
        if _server_used:
            warnings.warn(
                f"{len(orgs)} minted test orgs were not purged from the server's store. "
                + NO_CH_TARGET,
                stacklevel=1,
            )
        return
    try:
        client = ch_client_from_env()
    except Exception as e:  # noqa: BLE001 — no store reachable means nothing this run can purge
        pytest.fail(f"cannot reach ClickHouse to purge {len(orgs)} test orgs: {e!r}")
    # The authority first, as an erasure runs: a delivery nobody has claimed cannot then
    # republish into ClickHouse after ClickHouse's purge (one already claimed can).
    left = (
        asyncio.run(purge_pg(os.environ["LOOM_PG_DSN"], orgs))
        if os.environ.get("LOOM_PG_DSN")
        else {}
    )
    try:
        left.update(purge(client, os.environ.get("LOOM_CH_DATABASE", "loom"), orgs))
    finally:
        client.close()
    assert not left, f"rows of test orgs survived the purge: {left}"


@pytest.fixture(scope="session", autouse=True)
def governance_bypass_none(_purge_minted_orgs: None) -> Iterator[None]:
    """No write the server made in the run reached a governance table outside
    `governance_journal.governed_write`, nor wrote a field its inventory does not classify:
    `ops.health`'s `governance_journal_bypass` check, which only a platform admin reads.
    It runs before the purge, which then takes what the check's request left."""
    yield
    if not _server_used:
        return
    from server.auth.jwt import mint_token

    org = unique_org("governance-check")
    token = mint_token(
        subject="test-suite", org=org, namespaces=["*"], roles=["platform_admin"], ttl_seconds=60
    )
    with httpx.Client(base_url=_server_used[0], timeout=60.0) as c:
        response = c.post(
            "/v1/ops.health", json={"org": org}, headers={"Authorization": f"Bearer {token}"}
        )
    check = next(
        (
            c
            for c in (response.json().get("checks") or [] if response.status_code == 200 else [])
            if c["name"] == "governance_journal_bypass"
        ),
        None,
    )
    # A server that refuses the suite's platform admin token, or answers without the check,
    # has not shown its bypasses: that fails the run as a bypass would.
    assert check is not None, (
        f"the server's governance bypasses were not read: ops.health {response.status_code}"
    )

    def line(s: dict[str, Any]) -> str:
        value = f" value {s['value']!r}" if s["value"] else ""
        return f"{s['kind']} {s['table']} {s['field']}{value} from {s['site']} ({s['count']}x)"

    assert check["status"] == "ok", "governance writes outside the journal:\n" + "\n".join(
        line(s) for s in check["data"]["sites"]
    )


@pytest.fixture(scope="session", autouse=True)
def _moved_tables_left_alone() -> Iterator[None]:
    """Under the Postgres authority, no server statement of the run named a ClickHouse table
    the release moved to Postgres once its copy was done (`_moved_tables`)."""
    yield
    from server.settings import settings

    dsn = os.environ.get("LOOM_PG_DSN")
    if settings.storage_authority != "postgres" or not dsn or not ch_target_configured():
        return
    done = asyncio.run(_moved_tables.copies_done(dsn))
    if not done:
        return
    client = ch_client_from_env()
    try:
        database = os.environ.get("LOOM_CH_DATABASE", "loom")
        found = _moved_tables.statements_after_copy(client, database, done)
    finally:
        client.close()
    assert not found, "server statements on ClickHouse tables moved to Postgres:\n" + "\n".join(
        found
    )
