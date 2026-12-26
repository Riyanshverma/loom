"""Live ClickHouse targets on the test's own ClickHouse, and the live source operations
through the real HTTP router in this process.

`LiveTargets` makes a database of the run's own with one table, and users of it, each
configured as a test asks: by default a user that passes every read-only item of the
checklist. Every user, profile, quota and role carries the run's suffix and is dropped by
its exact name afterwards.

In this process, since the private host list is read at startup: the registration host is
the test's ClickHouse on a loopback address, listed for the test alone."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._resources import ch_target


def host() -> str:
    """The test ClickHouse's host as the event-loop resolver reads it: no /etc/hosts."""
    name = str(ch_target()["host"])
    return "127.0.0.1" if name == "localhost" else name


def readonly_one(version: str) -> dict[str, str | None]:
    """A `readonly = 1` profile that passes items 4 to 9 on a server of `version`, one
    clause per setting: every setting the checklist sends there is changeable."""
    from server.live.domain import checks

    clauses: dict[str, str | None] = {
        "readonly": "readonly = 1",
        "allow_ddl": "allow_ddl = 0",
        "max_execution_time": "max_execution_time = 60 MAX 60 CHANGEABLE_IN_READONLY",
        "max_memory_usage": "max_memory_usage = 10000000000",
        "max_result_rows": "max_result_rows = 100000",
        "max_rows_to_read": "max_rows_to_read = 1000000000",
        "result_overflow_mode": "result_overflow_mode = 'throw'",
        # read_overflow_mode is left at its default, `throw`: the test server's default
        # profile marks it readonly, so a profile that sets it refuses every login.
        "timeout_overflow_mode": "timeout_overflow_mode = 'throw'",
        "cancel_http_readonly_queries_on_client_close": (
            "cancel_http_readonly_queries_on_client_close = 1"
        ),
    }
    for name in checks.sent_settings_for(version):
        clauses.setdefault(name, f"{name} CHANGEABLE_IN_READONLY")
    return clauses


def readonly_two() -> dict[str, str | None]:
    """A `readonly = 2` profile that passes items 4 to 9: the user may set any setting, so
    each limit is pinned by a constraint."""
    return {
        "readonly": "readonly = 2",
        "allow_ddl": "allow_ddl = 0 CONST",
        "max_execution_time": "max_execution_time = 60 MAX 60",
        "max_memory_usage": "max_memory_usage = 10000000000 CONST",
        "max_result_rows": "max_result_rows = 100000 CONST",
        "max_rows_to_read": "max_rows_to_read = 1000000000 CONST",
        "result_overflow_mode": "result_overflow_mode = 'throw' CONST",
        "read_overflow_mode": "read_overflow_mode = 'throw' CONST",
        "timeout_overflow_mode": "timeout_overflow_mode = 'throw' CONST",
        "cancel_http_readonly_queries_on_client_close": (
            "cancel_http_readonly_queries_on_client_close = 1 CONST"
        ),
    }


@dataclass
class LiveTargets:
    ch: Any
    suffix: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    # Teardown statements, run last first.
    drops: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.version = str(self.ch.command("SELECT version()"))
        self.database = f"live_remote_{self.suffix}"
        self.run(
            f"CREATE DATABASE {self.database}", f"DROP DATABASE IF EXISTS {self.database} SYNC"
        )
        self.ch.command(
            f"CREATE TABLE {self.database}.events (day Date COMMENT 'the day', "
            "n UInt64 COMMENT 'events that day') ENGINE = MergeTree ORDER BY day "
            "COMMENT 'events by day'"
        )

    def run(self, statement: str, undo: str) -> None:
        self.drops.append(undo)
        self.ch.command(statement)

    def drop(self) -> None:
        for undo in reversed(self.drops):
            self.ch.command(undo)
        self.drops.clear()

    def role(self, label: str) -> str:
        name = f"{label}_{self.suffix}"
        self.run(f"CREATE ROLE {name}", f"DROP ROLE IF EXISTS {name}")
        return name

    def user(
        self,
        label: str,
        *,
        profile: dict[str, str | None] | None = None,
        quota: bool = True,
        grants: Sequence[str] = (),
    ) -> dict[str, Any]:
        """A user of the run's database, as a live source body names it. `profile`: the
        settings clauses (a None clause is left out), by default `readonly_one`; `grants`:
        statements run after `GRANT SELECT` on the table, with `{user}` and `{db}`."""
        name, password = f"{label}_{self.suffix}", uuid.uuid4().hex
        clauses = readonly_one(self.version) if profile is None else profile
        settings = ", ".join(c for c in clauses.values() if c)
        self.run(
            f"CREATE SETTINGS PROFILE {name}_p SETTINGS {settings}",
            f"DROP SETTINGS PROFILE IF EXISTS {name}_p",
        )
        self.run(
            f"CREATE USER {name} IDENTIFIED BY '{password}' SETTINGS PROFILE {name}_p",
            f"DROP USER IF EXISTS {name}",
        )
        if quota:
            self.run(
                f"CREATE QUOTA {name}_q KEYED BY client_key, user_name FOR INTERVAL 1 minute "
                f"MAX queries = 600, read_rows = 10000000000 TO {name}",
                f"DROP QUOTA IF EXISTS {name}_q",
            )
        for statement in ("GRANT SELECT ON {db}.events TO {user}", *grants):
            self.ch.command(statement.format(user=name, db=self.database))
        target = ch_target()
        return {
            "host": host(),
            "port": int(target["port"]),
            "secure": bool(target["secure"]),
            "database": self.database,
            "login": name,
            "credential": password,
            "objects": [f"{self.database}.events"],
        }


@pytest.fixture
def live_targets(ch_client: Any) -> Iterator[LiveTargets]:
    targets = LiveTargets(ch_client)
    try:
        yield targets
    finally:
        targets.drop()


@pytest.fixture
def live_user(live_targets: LiveTargets) -> dict[str, Any]:
    """A user that passes every read-only item."""
    return live_targets.user("live_reader")


@pytest_asyncio.fixture
async def store() -> AsyncIterator[Any]:
    async with _in_process.stores() as ch:
        yield ch


@pytest_asyncio.fixture
async def served(store: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real operations, gates and handlers on a server that requires a token, in this
    process, with the test ClickHouse's host listed for live sources."""
    import httpx

    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "live_private_hosts", host())
    await revocation.refresh()  # what every process loads before it verifies a token
    # The server's application class: it binds a request's session-protection declaration,
    # which a session-content read needs once the deployment holds a mirror.
    app = HTTPApplication()
    app.include_router(http_transport.build_router())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    set_current_auth(None)


def token(mint: Any, org: str, ns: str, role: str) -> str:
    return mint(org=org, namespaces=[ns], roles=[role], subject=f"{role}-{ns}@example.com")


async def post(client: Any, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


async def head(org: str, ns: str, name: str) -> dict[str, Any] | None:
    from server.core.ch import own_write_reads
    from server.live.store import sources

    with own_write_reads():
        return await sources.head(org, ns, name)
