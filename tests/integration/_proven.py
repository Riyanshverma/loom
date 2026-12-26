"""Shared proven-query records written in this process as an answer's deferred task writes
them (`server.live.app.proven.keep`), as the person who asked it, against the server's
stores.

No live source is registered: `held_sources` answers the registration a record names, a
ClickHouse source over `db.events` and `db.items`, and takes every replica as running the
migration the records wait for. `records` reads what ClickHouse holds of them.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.fixtures.live.clickhouse import clickhouse_registration, source_row

NAME = "events"
EVENTS, ITEMS = "db.events", "db.items"
Sources = dict[tuple[str, str, str], Any]


def source(org: str, namespace: str, name: str = NAME) -> Any:
    """A ready ClickHouse live source of `org` over `db.events` and `db.items`."""
    return source_row(
        clickhouse_registration(name, org=org, namespace=namespace), objects=[EVENTS, ITEMS]
    )


@pytest.fixture
def held_sources(monkeypatch: pytest.MonkeyPatch) -> Sources:
    """The live sources a record may name, by (org, namespace, name): a test adds them."""
    from server.live.app import proven

    held: Sources = {}

    async def row(org: str, namespace: str, name: str, **_: Any) -> Any:
        return held.get((org, namespace, name))

    async def upgraded(migration: int) -> bool:
        return True  # this process is no replica of a fleet

    monkeypatch.setattr(proven.registrations, "row", row)
    monkeypatch.setattr(proven.instances, "fleet_at_cached", upgraded)
    return held


@contextlib.contextmanager
def signed_in(org: str, subject: str, namespaces: Sequence[str]) -> Iterator[None]:
    """Calls in the block are the person `subject`'s, a writer of `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=tuple(namespaces),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


def key(sql: str, run_id: str, name: str = NAME) -> str:
    """The key of the record `sql` keeps when the answer `run_id` cites it."""
    from server.live.domain.proven import record_key
    from server.live.domain.sqltext import parameterize

    shape = parameterize(sql)
    assert shape is not None, sql
    return record_key(name, shape.shape, run_id)


def cited(namespace: str, sql: str, name: str = NAME) -> Any:
    """An ad hoc call on `namespace/name` an answer cited."""
    from server.live.domain.digests import statement_digest
    from server.live.domain.proven import CitedStatement

    return CitedStatement(
        namespace=namespace,
        source_name=name,
        sql=sql,
        statement_digest=statement_digest(sql),
        columns=(("n", "UInt64"),),
        as_of=datetime.now(UTC),
    )


async def keep(
    org: str,
    subject: str,
    namespace: str,
    statements: Sequence[str],
    *,
    name: str = NAME,
    run_id: str = "",
) -> str:
    """Keep `statements`, cited by one answer of `subject` in `namespace` (`run_id`, a new
    one by default) that read the live source `name` alone: the answer's run id."""
    from server.live.app import proven

    run_id = run_id or f"run-{uuid.uuid4().hex}"
    with signed_in(org, subject, [namespace]):
        await proven.keep(
            org, run_id, [cited(namespace, s, name) for s in statements], {f"{namespace}/{name}"}
        )
    return run_id


async def records(ch: Any, org: str) -> list[dict[str, Any]]:
    """The org's live proven-query rows in ClickHouse, each value parsed."""
    rows = await ch.query_all(
        "SELECT namespace, memory_key, toString(memory_id) AS memory_id, actor, source_class,"
        " source_trace, agent, user_id, session_id, value FROM loom.memory FINAL"
        " WHERE org = {org:String} AND memory_type = 'proven_query' AND tombstoned_at IS NULL"
        " ORDER BY namespace, memory_key SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    return [{**r, "value": json.loads(r["value"])} for r in rows]
