"""Restore drills: a store restored to an earlier point, then `loom reconcile`.

Each drill writes, takes a copy of one org's rows of the store it restores (the backup),
writes more (a redaction and a user's erasure among it), puts the copy back in place of
the org's rows (the restore), and reconciles. Then search serves what it served before
the restore, and nothing erased or redacted after the copy is back.

The Postgres authority job runs this file with no background workers, so the reconcile is
the only publisher; it runs in this process. After a Postgres restore it runs with
`--allow-live` (the server under test is up), which leaves out and fails the steps that need
every server stopped: the context offload step, the conversation thread projection's rebuild,
the `transfers` step and, once the shared copies are in Postgres, the `shared_heads` step
(`reconciled_live`).
After a ClickHouse restore, which refuses it, it runs as with every worker stopped, then one
embedding pass gives the search documents it sent their vectors, as the embedding worker
does once the deployment starts.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._authority_reports import (
    REPORTS,
    answered,
    differing,
    sets_ledgered,
    timeless,
)
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org, worker_history_orgs

pytestmark = pytest.mark.asyncio

_SEQUENTIAL = {"select_sequential_consistency": 1}
# The ClickHouse tables one org's memory lives in, the copy a drill restores.
_CH_TABLES = ("memory", "memory_versions", "memory_embeddings", "erasure_requests")
# The Postgres tables that hold an org's rows. The journal holds the revisions, and the
# content keys, their wraps and the org's retirement row open the sealed rows the restore
# brings back.
_PG_TABLES = (
    "content_key_retirements",
    "content_key_wraps",
    "content_keys",
    "scope_generations",
    "memory_current",
    "memory_deliveries",
    "memory_journal",
    "memory_journal_floor",
    "memory_redactions",
    "idempotency",
    "erased_memories",
    "audit_outbox",
    "knowledge_heads",
    "knowledge_deliveries",
    "erased_documents",
    "erasure_ledger",
    "memory_refusals",
    "corrections",
)
_SECRET = "the vault code is 4417"
# The source a drill's legal hold covers.
_MATTER = "matter-docs"


@pytest.fixture
async def stores(control_plane_url: str) -> Any:
    """This process's ClickHouse client and Postgres pool, under the Postgres authority."""
    from server.core import pg
    from server.core.ch import get_client

    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        if (await c.get("/v1/health")).json().get("storage_authority") != "postgres":
            pytest.skip("the server under test is not of the Postgres authority")
    assert pg.enabled(), "the pytest process needs LOOM_STORAGE_AUTHORITY=postgres too"
    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        await ch.disconnect()
        await pg.close_pool()


class _Org:
    def __init__(self, url: str, mint: Any) -> None:
        self.org, self.ns = unique_org("restore"), f"rs-{uuid.uuid4().hex[:8]}"
        self.url = url
        self.headers = {
            "Authorization": "Bearer "
            + mint(org=self.org, namespaces=["*"], roles=["writer", "admin", "org_admin"])
        }

    async def post(self, op: str, body: dict[str, Any]) -> httpx.Response:
        # An erasure's mutations run as long as ClickHouse takes.
        async with httpx.AsyncClient(base_url=self.url, timeout=600) as c:
            return await c.post(f"/v1/{op}", json={"org": self.org, **body}, headers=self.headers)

    async def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(op, body)
        assert r.status_code == 200, (op, r.text)
        return r.json()

    async def set(self, user: str, key: str, value: str) -> dict[str, Any]:
        return await self.call(
            "memory.set",
            {
                "namespace": self.ns,
                "agent": "a",
                "user_id": user,
                "memory_key": key,
                "memory_type": "semantic",
                "value": value,
            },
        )

    async def search(self, query: str) -> list[tuple[str, float]]:
        out = await self.call(
            "memory.search",
            {"namespace": self.ns, "agent": "*", "user_id": "*", "query": query, "top_k": 10},
        )
        return [(h["memory_key"], round(float(h.get("score") or 0), 4)) for h in out["results"]]


async def _settled(org: str) -> None:
    """Every memory row and search document of the org published, and no sender left that
    can land an insert. A delivery a lane claimed again stays, settled, until the retention
    worker sweeps it once the sender it replaced is waited out, which this waits out too;
    its audit row may wait in the outbox. This job runs no background workers."""
    from server.core import pg

    async def none_owed() -> bool:
        n = await pg.fetchval(
            "SELECT count(*) FROM loom.memory_deliveries WHERE org = $1 AND NOT settled", org
        )
        return int(n) == 0

    await eventually(none_owed, description="the org's deliveries published")
    left = await pg.fetchval(
        f"SELECT max({pg.LEASE_LEFT_S}) FROM loom.memory_deliveries d"
        " WHERE d.org = $1 AND d.settled",
        org,
    )
    if left is not None:
        await pg.wait_out([float(left)])


async def _reconcile_clickhouse(point: datetime, ch: Any, org: str) -> int:
    """`loom reconcile --restored clickhouse` without `--allow-live`, then the embedding
    pass that fills the org's stub search documents."""
    from server.cli import restore as cli_restore
    from server.memory.workers.embedding import EmbeddingWorkerConfig, run_pass

    rc = await cli_restore.reconcile("clickhouse", point, apply=True, ch=ch, steps=[])
    if rc == 0:
        await run_pass(EmbeddingWorkerConfig(org_filter=org))
    return rc


def _ch_text(ch_sync: Any, org: str, text: str) -> int:
    """Rows of the org's memory tables in ClickHouse whose value holds `text`."""
    n = 0
    for table, col in (("memory", "value"), ("memory_versions", "value")):
        n += int(
            ch_sync.query(
                f"SELECT count() FROM loom.{table} WHERE org = {{o:String}} "
                f"AND position({col}, {{t:String}}) > 0",
                settings=_SEQUENTIAL,
                parameters={"o": org, "t": text},
            ).result_rows[0][0]
        )
    return n


async def _writes_after_the_backup(o: _Org) -> None:
    """A new memory, an update then a redaction of the first version of k2, and the
    erasure of user u1 (whose memory holds the secret)."""
    await o.set("u2", "k3", "the gamma ray burst was detected at dawn")
    first = await o.set("u2", "k2", f"beta note: {_SECRET}")
    await o.set("u2", "k2", "beta note, the code removed")
    await o.call(
        "memory.redact",
        {"memory_id": first["memory_id"], "version": str(first["version"]), "reason": "leak"},
    )
    await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )


async def _copy_authority_rows(org: str, *, tables: tuple[str, ...] = _PG_TABLES) -> str:
    """The backup of a Postgres drill: a copy of the org's rows of every authority
    table, or of `tables`. Returns the tag `_put_back` finds the copy by."""
    from server.core import pg

    tag = uuid.uuid4().hex[:8]
    async with pg.dedicated() as conn:
        for t in tables:
            await conn.execute(
                f"CREATE TABLE public.drill_{tag}_{t} AS SELECT * FROM loom.{t} WHERE org = $1",
                org,
            )
    return tag


async def _put_back(org: str, tag: str, *, tables: tuple[str, ...] = _PG_TABLES) -> None:
    """The point-in-time restore of a Postgres drill: the org's rows of every authority
    table, or of the `tables` the copy `tag` took, as it holds them, in one transaction;
    the copy is then dropped."""
    from server.core import pg

    async with pg.dedicated() as conn, conn.transaction():
        for t in reversed(tables):
            await conn.execute(f"DELETE FROM loom.{t} WHERE org = $1", org)
        for t in tables:
            cols = ", ".join(
                r["column_name"]
                for r in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                    "'loom' AND table_name = $1 AND is_generated = 'NEVER' ORDER BY ordinal_position",
                    t,
                )
            )
            await conn.execute(
                f"INSERT INTO loom.{t} ({cols}) SELECT {cols} FROM public.drill_{tag}_{t}"
            )
    async with pg.dedicated() as conn:
        for t in tables:
            await conn.execute(f"DROP TABLE public.drill_{tag}_{t}")


async def reconciled_live(restored: str, point: datetime, *, apply: bool, ch: Any) -> int:
    """`loom reconcile --allow-live` in this process: its exit code, as 0 when its only
    failures are the steps the flag leaves out under the Postgres authority. Its error
    lines still reach the caller's capture."""
    from server.cli import restore as cli_restore

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = await cli_restore.reconcile(restored, point, apply=apply, live=True, ch=ch, steps=[])
    sys.stderr.write(err.getvalue())
    failures = [line for line in err.getvalue().splitlines() if line.startswith("loom reconcile:")]
    left_out = {
        cli_restore.THREADS_NOT_REBUILT_LIVE,
        cli_restore.SHARED_NOT_FOLLOWED_LIVE,
        cli_restore.TRANSFERS_NOT_ENDED_LIVE,
        cli_restore.OFFLOADS_NOT_RECONCILED_LIVE,
    }
    if failures and set(failures) <= left_out:
        assert rc == 1
        return 0
    return rc


async def test_a_clickhouse_restore_is_reconciled(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "k1", f"alpha: {_SECRET}")
    await o.set("u2", "k2", "beta note")
    await _settled(o.org)
    backup = {
        t: ch_client.query(
            f"SELECT * FROM loom.{t} WHERE org = {{o:String}}",
            settings=_SEQUENTIAL,
            parameters={"o": o.org},
        )
        for t in _CH_TABLES
    }
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before everything below, at a second's grain
    await _writes_after_the_backup(o)
    await o.set("u1", "k4", "the delta observatory opens at nine")  # after the erasure
    await _settled(o.org)
    queries = ["gamma ray burst", "beta note", "vault code", "alpha"]
    control = {q: await o.search(q) for q in queries}
    assert _ch_text(ch_client, o.org, _SECRET) == 0

    # The restore: the org's rows as the backup held them.
    for t, rows in backup.items():
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": o.org})
        if rows.result_rows:
            ch_client.insert(f"loom.{t}", rows.result_rows, column_names=rows.column_names)
    assert _ch_text(ch_client, o.org, _SECRET) > 0  # the erased memory came back

    rc = await _reconcile_clickhouse(point, stores, o.org)
    # After a ClickHouse restore `loom reconcile` refuses a worker row that names no
    # owner or no worker account, and removes a registration whose account Postgres
    # does not hold: the orgs name the test that left a worker row.
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _ch_text(ch_client, o.org, _SECRET) == 0
    # The replayed erasure reads completed in the restored ledger: nothing for the
    # recovery worker to resume.
    states = ch_client.query(
        "SELECT status FROM loom.erasure_requests FINAL WHERE org = {o:String}",
        settings=_SEQUENTIAL,
        parameters={"o": o.org},
    ).result_rows
    assert states and {s for (s,) in states} == {"completed"}, states
    assert {q: await o.search(q) for q in queries} == control
    # What the erased user wrote after the erasure stays: the replay deletes no later
    # write, and the republish brings its row and search document back.
    for table in ("memory", "memory_embeddings"):
        rows = ch_client.query(
            f"SELECT count() FROM loom.{table} FINAL WHERE org = {{o:String}} "
            "AND memory_key = 'k4' AND tombstoned_at IS NULL",
            settings=_SEQUENTIAL,
            parameters={"o": o.org},
        ).result_rows
        assert rows[0][0] == 1, table


def _ch_rows(ch_sync: Any, sql: str, org: str) -> set[tuple[Any, ...]]:
    return set(
        ch_sync.query(sql, settings=_SEQUENTIAL, parameters={"o": org}).result_rows  # type: ignore[arg-type]
    )


async def test_a_clickhouse_restore_gets_the_journals_window_back_in_one_copy_and_bulk_inserts(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse holds none of the org's memory rows, as after a restore to a point
    before them: the reconcile reads the journal's window in one `COPY` and sends each
    table one insert, the search documents three (the copies of a document ClickHouse holds
    at an older version, the stubs, the tombstones under a head that serves none). Every
    revision committed after the point is back in `loom.memory_versions`, each head in
    `loom.memory` with its search document, and each revision's audit row once; a revision
    committed before the point and stamped delivered after it is back by its stamp, and one
    committed before it with no stamp is not sent. The margin and LATE_DELIVERY_S are none
    here, so the window starts at the point."""
    from datetime import timedelta

    from server.cli import restore as cli_restore
    from server.core import pg
    from server.memory.store import pg_memory, restore_backlog

    monkeypatch.setattr(pg, "write_margin", lambda: timedelta(0))
    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "kept", "the restored copy holds this one")
    await o.set("u1", "late", "delivered after the point")
    await _settled(o.org)
    await asyncio.sleep(1)  # the point is after the two above, at a second's grain
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # and before everything below
    await o.set("u1", "k1", "the first words")
    await o.set("u1", "k1", "the second words")
    await o.set("u2", "k2", "a note the user then deletes")
    await o.call(
        "memory.delete", {"namespace": o.ns, "agent": "a", "user_id": "u2", "memory_key": "k2"}
    )
    await _settled(o.org)
    # As a delivery after LATE_DELIVERY_S stamps it.
    await pg.execute(
        "UPDATE loom.memory_journal SET delivered_at = now() "
        "WHERE org = $1 AND memory_key = 'late'",
        o.org,
    )
    journal = {
        (r["memory_key"], int(r["version"]), r["payload"]["audit"]["row_hash"])
        for r in await pg.fetch(
            "SELECT memory_key, version, payload FROM loom.memory_journal WHERE org = $1 "
            "AND memory_key <> 'kept'",
            o.org,
        )
    }
    assert {k for k, _, _ in journal} == {"late", "k1", "k2"} and len(journal) == 5
    heads = {
        (r["memory_key"], int(r["version"]))
        for r in await pg.fetch(
            "SELECT memory_key, version FROM loom.memory_current WHERE org = $1", o.org
        )
    }

    # The restore: none of the org's memory rows.
    for t in ("memory", "memory_versions", "memory_embeddings"):
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": o.org})
    ch_client.command(
        "ALTER TABLE loom.audit_log DELETE WHERE org = {o:String} "
        "AND event_type = 'memory.revision' SETTINGS mutations_sync = 2",
        parameters={"o": o.org},
    )

    copies: list[str] = []
    stream = restore_backlog._stream

    async def counted(sql: str, args: Any, insert: Any) -> int:
        copies.append(sql)
        return await stream(sql, args, insert)

    inserts: list[str] = []
    execute = type(stores).execute

    async def seen(self: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql.startswith("INSERT INTO loom.") and restore_backlog.TABLE in sql:
            inserts.append(sql.split(" ", 3)[2])
        return await execute(self, sql, *args, **kwargs)

    monkeypatch.setattr(restore_backlog, "_stream", counted)
    monkeypatch.setattr(type(stores), "execute", seen)
    # With the server under test serving: --allow-live is refused before anything is sent.
    refused = await cli_restore.reconcile(
        "clickhouse", point, apply=True, live=True, ch=stores, steps=[]
    )
    assert refused == 2 and copies == inserts == []
    assert await _reconcile_clickhouse(point, stores, o.org) == 0
    monkeypatch.undo()

    assert copies == [restore_backlog._WINDOW]
    documents = ["loom.memory_embeddings"] * 3
    assert sorted(inserts) == sorted(
        [restore_backlog.TABLE, "loom.memory", *documents, "loom.audit_log"]
    )
    versions = _ch_rows(
        ch_client,
        "SELECT memory_key, version FROM loom.memory_versions WHERE org = {o:String}",
        o.org,
    )
    assert versions == {(k, v) for k, v, _ in journal}  # `kept` is not sent
    assert _ch_rows(
        ch_client,
        "SELECT memory_key, version FROM loom.memory FINAL WHERE org = {o:String}",
        o.org,
    ) == heads - {h for h in heads if h[0] == "kept"}
    # The live heads' documents, embedded by the pass after the reconcile (which writes each
    # above its stub's version).
    assert _ch_rows(
        ch_client,
        "SELECT memory_key FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND tombstoned_at IS NULL AND embedding_dim > 0",
        o.org,
    ) == {("late",), ("k1",)}
    audit = ch_client.query(
        "SELECT toString(row_hash), count() FROM loom.audit_log WHERE org = {o:String} "
        "AND event_type = 'memory.revision' GROUP BY row_hash",
        settings=_SEQUENTIAL,
        parameters={"o": o.org},
    ).result_rows
    assert dict(audit) == {h: 1 for _, _, h in journal}


async def test_a_republished_row_holds_every_column_its_delivery_wrote(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revision republished from the journal's window is the row its delivery wrote,
    column for column, in `loom.memory` and `loom.memory_versions`: those the stored row
    leaves at their defaults too, of which `run_id`, `evidence_count` and
    `reinforcement_count` differ from their type's zero."""
    from server.embedding import get_embedder
    from server.memory.store import pg_memory, restore_backlog

    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    o = _Org(control_plane_url, mint_test_token)
    point = datetime.now(UTC)
    await o.set("u1", "k1", "a row left at its defaults")
    await _settled(o.org)

    def rows(table: str) -> list[dict[str, Any]]:
        return list(
            ch_client.query(
                f"SELECT * FROM loom.{table} FINAL WHERE org = {{o:String}} ORDER BY version",
                settings=_SEQUENTIAL,
                parameters={"o": o.org},
            ).named_results()
        )

    tables = ("memory", "memory_versions")
    delivered = {t: rows(t) for t in tables}
    [head] = delivered["memory"]
    assert (head["run_id"], head["evidence_count"], head["reinforcement_count"]) == ("-", 1, 1)
    for t in tables:
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": o.org})
    assert not any(rows(t) for t in tables)

    model = get_embedder().model_name
    await restore_backlog.republish(stores, point, every_head=False, model=model)
    assert {t: rows(t) for t in tables} == delivered


async def test_a_point_the_journal_does_not_cover_republishes_every_head(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the journal may lack part of the window (a point older than its horizon), the
    reconcile streams every head after the window: each is back in `loom.memory`, a
    deleted one included, and a stub is written only where ClickHouse holds no live
    search document of the head's content, so a restored embedded one keeps its vector."""
    from datetime import timedelta

    from server.cli import restore as cli_restore
    from server.core import pg
    from server.memory.app import restore_reconcile
    from server.memory.store import pg_memory, restore_backlog

    async def lacking(after: datetime) -> bool:
        return False

    monkeypatch.setattr(pg, "write_margin", lambda: timedelta(0))
    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    monkeypatch.setattr(restore_reconcile, "covers", lacking)
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "kept", "the restored copy holds this one")
    await o.set("u1", "lost", "the restored copy lost this one")
    await o.set("u2", "gone", "a note the user then deletes")
    await o.call(
        "memory.delete", {"namespace": o.ns, "agent": "a", "user_id": "u2", "memory_key": "gone"}
    )
    await _settled(o.org)
    heads = {
        (r["memory_key"], int(r["version"]))
        for r in await pg.fetch(
            "SELECT memory_key, version FROM loom.memory_current WHERE org = $1", o.org
        )
    }
    documents = (
        "SELECT memory_key, embedding_dim > 0 FROM loom.memory_embeddings FINAL "
        "WHERE org = {o:String} AND tombstoned_at IS NULL"
    )
    assert _ch_rows(ch_client, documents, o.org) == {("kept", True), ("lost", True)}
    # The restore lost one key's rows, and the point is after every write above.
    for t in ("memory", "memory_versions", "memory_embeddings"):
        ch_client.command(
            f"DELETE FROM loom.{t} WHERE org = {{o:String}} AND memory_key = 'lost'",
            parameters={"o": o.org},
        )
    await asyncio.sleep(1)
    point = datetime.now(UTC)

    copies: list[str] = []
    stream = restore_backlog._stream

    async def counted(sql: str, args: Any, insert: Any) -> int:
        copies.append(sql)
        return await stream(sql, args, insert)

    monkeypatch.setattr(restore_backlog, "_stream", counted)
    rc = await cli_restore.reconcile("clickhouse", point, apply=True, ch=stores, steps=[])
    monkeypatch.undo()

    assert rc == 0
    assert copies == [restore_backlog._WINDOW, restore_backlog._HEADS]
    assert (
        _ch_rows(
            ch_client,
            "SELECT memory_key, version FROM loom.memory FINAL WHERE org = {o:String}",
            o.org,
        )
        == heads
    )
    # The lost key's stub waits for the embedding worker; the restored document stays.
    assert _ch_rows(ch_client, documents, o.org) == {("kept", True), ("lost", False)}


async def test_every_head_copies_the_document_of_its_content_and_leaves_a_parked_one_out(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write after the point that keeps the content (a touch, which sets the expiry)
    owes its search document, and ClickHouse restored to before it holds the document at
    the older version: every head republished copies that document at the head's version
    with the head's expiry and keeps its vector, so nothing is embedded again. A revision
    whose delivery is parked owing its memory row, which ClickHouse refused, is not sent:
    it stays parked for `loom deliveries release`."""
    from datetime import timedelta

    from server.cli import restore as cli_restore
    from server.core import pg
    from server.memory.app import restore_reconcile
    from server.memory.store import pg_memory

    async def lacking(after: datetime) -> bool:
        return False

    monkeypatch.setattr(pg, "write_margin", lambda: timedelta(0))
    monkeypatch.setattr(pg_memory, "LATE_DELIVERY_S", 0)
    monkeypatch.setattr(restore_reconcile, "covers", lacking)
    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "touched", "a note the user touches after the point")
    await o.set("u1", "parked", "a note ClickHouse refused")
    await _settled(o.org)
    document = (
        "SELECT * FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
        "AND memory_key = 'touched' AND tombstoned_at IS NULL"
    )
    restored = ch_client.query(document, settings=_SEQUENTIAL, parameters={"o": o.org})
    [old] = restored.named_results()
    assert old["embedding_dim"] > 0
    await o.call(
        "memory.touch",
        {
            "namespace": o.ns,
            "agent": "a",
            "user_id": "u1",
            "memory_key": "touched",
            "ttl_seconds": 3600,
        },
    )
    await _settled(o.org)
    head = await pg.fetchrow(
        "SELECT version, row->>'expires_at' AS expires_at FROM loom.memory_current "
        "WHERE org = $1 AND memory_key = 'touched'",
        o.org,
    )
    assert head["version"] > old["version"] and head["expires_at"] is not None
    seq = await pg.fetchval(
        "SELECT seq FROM loom.memory_current WHERE org = $1 AND memory_key = 'parked'", o.org
    )
    # The restore: the touched key's document as it was before the touch, and none of the
    # parked key's rows, whose delivery ClickHouse kept refusing.
    ch_client.command(
        "DELETE FROM loom.memory_embeddings WHERE org = {o:String} AND memory_key = 'touched'",
        parameters={"o": o.org},
    )
    ch_client.insert(
        "loom.memory_embeddings", restored.result_rows, column_names=restored.column_names
    )
    for t in ("memory", "memory_versions", "memory_embeddings"):
        ch_client.command(
            f"DELETE FROM loom.{t} WHERE org = {{o:String}} AND memory_key = 'parked'",
            parameters={"o": o.org},
        )
    await pg.execute(
        "INSERT INTO loom.memory_deliveries AS d (org, namespace, seq, targets, lease_until, "
        "fenced_until, attempts, last_error, committed_at) "
        "SELECT org, namespace, seq, $4, 'infinity', now(), 9, 'ClickHouse refused', "
        "committed_at FROM loom.memory_journal WHERE org = $1 AND namespace = $2 AND seq = $3 "
        "ORDER BY committed_at DESC LIMIT 1 "
        # Over its own delivery, which stays settled when a lane claimed it again: a token
        # past every holder's, as a claim takes, so no earlier holder's completion clears it.
        "ON CONFLICT (org, namespace, seq) DO UPDATE SET targets = EXCLUDED.targets, "
        "lease_token = d.lease_token + 1, lease_until = EXCLUDED.lease_until, "
        "fenced_until = GREATEST(d.fenced_until, EXCLUDED.fenced_until), "
        "attempts = EXCLUDED.attempts, last_error = EXCLUDED.last_error, held = false",
        o.org,
        o.ns,
        seq,
        pg_memory.MEMORY_ROW,
    )
    await asyncio.sleep(1)
    point = datetime.now(UTC)
    try:
        rc = await cli_restore.reconcile("clickhouse", point, apply=True, ch=stores, steps=[])
        assert rc == 0
        [copied] = ch_client.query(
            document, settings=_SEQUENTIAL, parameters={"o": o.org}
        ).named_results()
        assert copied["version"] == head["version"]
        assert copied["expires_at"] is not None and copied["expires_at"] != old["expires_at"]
        assert copied["embedding_dim"] == old["embedding_dim"]
        assert copied["embedding"] == old["embedding"]
        keys = _ch_rows(
            ch_client, "SELECT memory_key FROM loom.memory FINAL WHERE org = {o:String}", o.org
        )
        assert keys == {("touched",)}
        assert await pg.fetchval(
            "SELECT lease_until = 'infinity' FROM loom.memory_deliveries "
            "WHERE org = $1 AND namespace = $2 AND seq = $3",
            o.org,
            o.ns,
            seq,
        )
    finally:
        await pg.execute(
            "DELETE FROM loom.memory_deliveries WHERE org = $1 AND namespace = $2 AND seq = $3",
            o.org,
            o.ns,
            seq,
        )


async def _published(o: _Org, mint: Any, value: str) -> tuple[dict[str, Any], str]:
    """A fact at k3 that a correction revised to `value`: the version the accept published,
    as memory.get serves it, and the correction's id. Ana writes the fact, files a report
    on it and opens and closes the correction; Rita, another person, accepts the plan."""
    scope = {"namespace": o.ns, "agent": "a", "user_id": "-", "memory_key": "k3"}

    def person(subject: str) -> dict[str, str]:
        token = mint(
            org=o.org,
            namespaces=["*"],
            roles=["writer", "admin"],
            subject=subject,
            is_service_account=False,
        )
        return {"Authorization": f"Bearer {token}"}

    async def call(headers: dict[str, str], op: str, body: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=o.url, timeout=60) as c:
            r = await c.post(f"/v1/{op}", json={"org": o.org, **body}, headers=headers)
        assert r.status_code == 200, (op, r.text)
        return dict(r.json())

    ana, rita = person("ana"), person("rita")
    await call(ana, "memory.set", {**scope, "memory_type": "semantic", "value": "gamma note"})
    fact = await call(ana, "memory.get", scope)
    filed = await call(
        ana,
        "knowledge.reports.submit",
        {
            "namespace": o.ns,
            "agent": "a",
            "kind": "incorrect",
            "target_kind": "memory",
            "target_key": "k3",
            "problem": "The note is out of date.",
        },
    )
    report = f"report:{filed['report_id']}"
    opened = await call(
        ana,
        "knowledge.corrections.open",
        {"namespace": o.ns, "agent": "a", "inputs": [f"memory:{fact['memory_id']}", report]},
    )
    cid = opened["correction"]["correction_id"]
    target = {
        "memory_id": fact["memory_id"],
        "version": fact["version_text"],
        "content_sha256": fact["content_sha256"],
    }
    item = {"item": "note", "action": "revise", "target": target, "value": value}
    closed = await call(
        ana,
        "knowledge.corrections.close",
        {
            "namespace": o.ns,
            "correction_id": cid,
            "result": "awaiting_review",
            "reason": "The note changed.",
            "plan": [{**item, "supports": [report]}],
        },
    )
    sha = closed["correction"]["plan_sha256"]
    await call(
        rita,
        "knowledge.corrections.apply",
        {"namespace": o.ns, "correction_id": cid, "approved_sha256": sha},
    )
    return await call(ana, "memory.get", scope), cid


async def test_a_postgres_restore_is_reconciled(
    control_plane_url: str, mint_test_token: Any, stores: Any
) -> None:
    from server.core import pg
    from server.knowledge.domain import correction_plan as plan_rules
    from server.knowledge.store import pg_corrections
    from server.memory.domain.sealed_memory import key_sql

    o = _Org(control_plane_url, mint_test_token)
    erased = await o.set("u1", "k1", f"alpha: {_SECRET}")
    leaked = await o.set("u2", "k2", f"beta note: {_SECRET}")
    published, cid = await _published(o, mint_test_token, f"gamma note: {_SECRET}")
    await _settled(o.org)
    tag = await _copy_authority_rows(o.org)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    # After the point: k2 rewritten and its leaked version redacted, u1 erased. The
    # restore loses the rewrite, so the redacted version is the restored copy's head.
    await o.set("u2", "k2", "beta note, the code removed")
    await o.set("-", "k3", "gamma note, the code removed")
    for version in (leaked, published):
        await o.call(
            "memory.redact",
            {
                "memory_id": version["memory_id"],
                "version": str(version["version"]),
                "reason": "leak",
            },
        )
    await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )
    later = "the delta observatory opens at nine"
    await o.set("u1", "k4", later)  # after the erasure, so the restore loses its head
    await _settled(o.org)
    # Each Postgres step is recorded in the ledger row in the transaction it committed
    # in, which the restore below undoes with the rest.
    marked = await pg.fetchval("SELECT pg_steps FROM loom.erasure_ledger WHERE org = $1", o.org)
    steps = {"pg_memory.delete", "pg_knowledge.delete", "pg_reports.delete"}
    assert {*steps, "pg_corrections.delete"} <= set(marked)

    await _put_back(o.org, tag)
    heads = await pg.fetchval(
        "SELECT count(*) FROM loom.memory_current WHERE org = $1 AND user_id = 'u1'", o.org
    )
    assert heads == 1  # the erased memory is a live head again
    # The head has the key it is sealed under, which the replay's reads select beside it.
    keyless = await pg.fetchval(
        "SELECT count(*) FROM loom.memory_current c WHERE c.org = $1 AND c.user_id = 'u1' "
        f"AND {key_sql('c')} IS NULL",
        o.org,
    )
    assert keyless == 0
    # The restored correction's plan quotes the published version again.
    restored = await pg_corrections.latest(o.org, o.ns, cid)
    assert restored is not None and _SECRET in restored["plan"]

    rc = await reconciled_live("postgres", point, apply=True, ch=stores)
    assert rc == 0
    assert not await pg.fetchval(
        "SELECT count(*) FROM loom.memory_current WHERE org = $1 AND user_id = 'u1'", o.org
    )
    # The replay deletes the erased memory's key with its rows.
    assert not await pg.fetchval(
        "SELECT count(*) FROM loom.content_keys WHERE org = $1 AND key_id = $2",
        o.org,
        uuid.UUID(erased["memory_id"]),
    )
    # The search finds neither the erased memory nor the redacted text, and the head the
    # restore brought back serves no secret.
    for q in ("vault code", "alpha"):
        assert all(key != "k1" for key, _ in await o.search(q))
    got = await o.call(
        "memory.get",
        {"namespace": o.ns, "agent": "a", "user_id": "u2", "memory_key": "k2"},
    )
    assert _SECRET not in str(got)
    # The replay of the published version's redaction scrubbed the plan item of the
    # correction that published it, which the restore brought back.
    scrubbed = await pg_corrections.latest(o.org, o.ns, cid)
    assert scrubbed is not None and _SECRET not in json.dumps(scrubbed, default=str)
    note = plan_rules.item_named(scrubbed["plan"], "note")
    assert note is not None and (note["value"], note["redacted"]) == (None, True)
    # The replay refused nothing the erased user wrote after the erasure: ClickHouse,
    # which was not restored, still holds it, and it can be written again.
    assert (await o.set("u1", "k4", later))["memory_id"]


async def _protectors(org: str, table: str) -> dict[str, str]:
    """Who protected each document of the org, as its row of `table` (the Postgres
    authority's heads, or its owed rows) names them."""
    from server.core import pg

    rows = await pg.fetch(
        f"SELECT source_uri, row->>'protected_by' AS by FROM loom.{table} WHERE org = $1", org
    )
    return {str(r["source_uri"]): str(r["by"]) for r in rows}


async def _stored_protectors(org: str) -> tuple[dict[str, str], dict[str, str]]:
    """Who protected each document of the org, by its head and by its owed rows."""
    return (
        await _protectors(org, "knowledge_heads"),
        await _protectors(org, "knowledge_deliveries"),
    )


async def _document_rows(org: str) -> list[tuple[str, str, int, str]]:
    """The org's heads and owed rows whole: (table, address, version, the row's text)."""
    from server.core import pg

    found: list[tuple[str, str, int, str]] = []
    for table in ("knowledge_heads", "knowledge_deliveries"):
        rows = await pg.fetch(
            f"SELECT source_uri, version, row::text AS row FROM loom.{table} WHERE org = $1", org
        )
        found += [(table, str(r["source_uri"]), int(r["version"]), str(r["row"])) for r in rows]
    return sorted(found)


def _ch_protector(ch_sync: Any, org: str, ns: str, uri: str) -> list[tuple[str]]:
    """Who protected the document, as ClickHouse's newest row of it names them."""
    return ch_sync.query(
        "SELECT protected_by FROM loom.documents FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND source_uri = {u:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org, "n": ns, "u": uri},
    ).result_rows


async def _protected_with_an_owed_row(
    control_plane_url: str, mint_test_token: Any, stores: Any, monkeypatch: Any, prefix: str
) -> tuple[Any, str, str, str, str]:
    """(admin, namespace, user, plain, owed): two documents the admin wrote and the user
    protected, the second with an owed row that names the user too. The owed row is
    parked, so no delivery worker takes it before the drill makes it due
    (`_publish_owed`)."""
    from server.core import pg
    from tests.integration.test_erasure_legal_holds import _admin, _protect

    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, user = f"rn-{tag}", f"u-{tag}@acme.com"
    plain, owed = f"doc://plain-{tag}.md", f"doc://owed-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(plain)
    api.add(owed)
    await _protect(org, ns, user, [plain, owed], monkeypatch)
    await stores.connect()  # `_protect` left this process's stores closed
    # The head holds no text: the row is the head's, with the text its publication kept.
    await pg.execute(
        "INSERT INTO loom.knowledge_deliveries AS d (org, namespace, source_uri, version, "
        "user_id, row, targets, lease_until, fenced_until) "
        "SELECT h.org, h.namespace, h.source_uri, h.version, h.user_id, c.row || h.row, 1, "
        "'infinity', now() FROM loom.knowledge_heads h JOIN LATERAL (SELECT c.row "
        "FROM loom.knowledge_published c WHERE (c.org, c.namespace, c.source_uri, c.version) "
        "= (h.org, h.namespace, h.source_uri, h.version) ORDER BY c.published_at DESC LIMIT 1) "
        "c ON true WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = $3 "
        "ON CONFLICT (org, namespace, source_uri, version) DO UPDATE SET row = EXCLUDED.row, "
        "settled = false, attempts = 0, lease_until = 'infinity', fenced_until = now()",
        org,
        ns,
        owed,
    )
    return api, ns, user, plain, owed


async def _publish_owed(org: str) -> None:
    """The org's parked owed rows made due and published: by this process's pass, or by
    the server's worker."""
    from server.core import pg
    from server.knowledge.app import pg_delivery

    await pg.execute(
        "UPDATE loom.knowledge_deliveries SET lease_until = now() "
        "WHERE org = $1 AND lease_until = 'infinity'",
        org,
    )

    async def none_owed() -> bool:
        await pg_delivery.publish_due(100)
        left = await pg.fetchval(
            "SELECT count(*) FROM loom.knowledge_deliveries WHERE org = $1 AND NOT settled", org
        )
        return int(left) == 0

    await eventually(none_owed, max_wait=30, description="the org's owed document row published")


def _name_rewrites(monkeypatch: pytest.MonkeyPatch, org: str) -> list[int]:
    """The values each rewrite of a user's name in the org's Postgres heads and owed rows
    replaced, in the order this process ran them."""
    from server.erasure.store import steps_pg

    rewrite, values = steps_pg.scrub_pg_document_people, []

    async def counted(of: str, spellings: Any, **bound: Any) -> Any:
        done = await rewrite(of, spellings, **bound)
        if of == org:
            values.append(done.rewritten)
        return done

    monkeypatch.setattr(steps_pg, "scrub_pg_document_people", counted)
    return values


async def test_a_postgres_restore_replays_a_users_name_rewrite_on_the_heads_and_owed_rows(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay of a user erasure after a Postgres restore puts `<erased>` in place of
    the user as the protector of other writers' documents, in the restored heads and
    owed rows, before it reports the erasure completed: the delivery of such an owed row
    then publishes `<erased>`, which ClickHouse and `knowledge.get` answer. A second run
    of the reconcile takes the erasure again, and its rewrite finds no name. The owed row
    is parked until the replay ran, so no delivery worker takes it before."""
    api, ns, user, plain, owed = await _protected_with_an_owed_row(
        control_plane_url, mint_test_token, stores, monkeypatch, "restorenames"
    )
    org = api.org
    name, erased = f"human:{user}", "<erased>"
    named = ({plain: name, owed: name}, {owed: name})
    copy = await _copy_authority_rows(org)
    point = datetime.now(UTC)
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    rewritten = ({plain: erased, owed: erased}, {owed: erased})
    assert await _stored_protectors(org) == rewritten

    await _put_back(org, copy)
    assert await _stored_protectors(org) == named  # the restore brought the name back

    values = _name_rewrites(monkeypatch, org)
    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert await _stored_protectors(org) == rewritten
    assert values == [3]  # the two heads and the owed row

    # A second run takes the erasure again: its rewrite finds no name, and no row moves.
    rows = await _document_rows(org)
    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert values == [3, 0]
    assert await _document_rows(org) == rows

    await _publish_owed(org)
    assert _ch_protector(ch_client, org, ns, owed) == [(erased,)]
    assert api.ok("knowledge.get", source_uri=owed)["protected_by"] == erased


async def test_a_re_verify_since_before_the_restore_point_rewrites_a_users_name_on_restored_rows(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`loom erasure-re-verify --completed-since` over the heads and owed rows a Postgres
    restore put back: it counts the ones that name the erased user, and with `--resume`
    puts `<erased>` in the user's place. It takes an erasure by the time of its census:
    a time after that second takes none, the census second itself takes it, and so does
    a time before the restore point."""
    import argparse
    from datetime import timedelta

    from server.cli import hygiene

    api, _ns, user, plain, owed = await _protected_with_an_owed_row(
        control_plane_url, mint_test_token, stores, monkeypatch, "restorereverify"
    )
    org = api.org
    name, erased = f"human:{user}", "<erased>"
    named = ({plain: name, owed: name}, {owed: name})
    copy = await _copy_authority_rows(org)
    point = datetime.now(UTC)
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    await _put_back(org, copy)
    assert await _stored_protectors(org) == named  # the restore brought the name back

    ((verified,),) = ch_client.query(
        "SELECT toUnixTimestamp(verified_at) FROM loom.erasure_requests FINAL"
        " WHERE org = {o:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org},
    ).result_rows
    census = datetime.fromtimestamp(int(verified), UTC).replace(tzinfo=None)
    args = argparse.Namespace(
        org=org,
        id=None,
        resume=True,
        skip_external=False,
        orphan_graph=False,
        erase=False,
        batch=200,
        show=20,
        requester="drill",
        purge=False,
        completed_since=census + timedelta(seconds=1),
    )
    capsys.readouterr()
    assert await hygiene._re_verify_run(stores, args) == 0
    assert "0 saga(s) completed since" in capsys.readouterr().out
    assert await _stored_protectors(org) == named

    args.completed_since, args.resume = census, False
    assert await hygiene._re_verify_run(stores, args) == 1
    assert "documents naming the user before the census: 3\n" in capsys.readouterr().out
    assert await _stored_protectors(org) == named

    args.completed_since = (point - timedelta(minutes=1)).replace(tzinfo=None)
    args.resume = True
    assert await hygiene._re_verify_run(stores, args) == 0
    assert "documents naming the user before the census: rewrote 3; left 0" in (
        capsys.readouterr().out
    )
    assert await _stored_protectors(org) == ({plain: erased, owed: erased}, {owed: erased})
    await _publish_owed(org)  # no parked row stays


@pytest.mark.parametrize("one_filter", [True, False])
async def test_a_postgres_restore_replay_keeps_a_users_name_on_a_held_document_alone(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    one_filter: bool,
) -> None:
    """The replay of a user erasure after a Postgres restore keeps the user's name on a
    head a legal hold keeps and puts `<erased>` in its place on the head of another
    document of the held namespace; the held head keeps the name until the release leg
    ran for it. ClickHouse is sent no rewrite: its copy of the held document names the
    user after the replay. Without `one_filter` the held documents do not fit one
    ClickHouse filter: the Postgres rewrite leaves them out by address all the same."""
    from server.erasure.store import steps_held
    from tests.integration.test_erasure_legal_holds import _leg, _protected_docs, _release

    api, ns, user, held, free = await _protected_docs(
        control_plane_url, mint_test_token, monkeypatch, "restoreheld"
    )
    await stores.connect()  # `_protected_docs` left this process's stores closed
    name, erased = f"human:{user}", "<erased>"
    copy = await _copy_authority_rows(api.org)
    point = datetime.now(UTC)
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    assert await _protectors(api.org, "knowledge_heads") == {held: name, free: erased}

    await _put_back(api.org, copy)
    assert await _protectors(api.org, "knowledge_heads") == {held: name, free: name}

    with monkeypatch.context() as patched:
        if not one_filter:
            patched.setattr(steps_held, "exclusion", lambda _held: None)
        assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert await _protectors(api.org, "knowledge_heads") == {held: name, free: erased}
    assert _ch_protector(ch_client, api.org, ns, held) == [(name,)]

    _release(api, "H-1")
    assert await _leg(api.org, ns) == 1
    await stores.connect()  # `_leg` left this process's stores closed
    assert await _protectors(api.org, "knowledge_heads") == {held: erased, free: erased}


async def test_a_postgres_restore_replay_rewrites_a_users_name_on_a_head_its_erasure_does_not_wait_on(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay of a user erasure after a Postgres restore puts `<erased>` in the
    user's place in the restored head and owed row of a held document the erasure does
    not wait on, as in those of a document no hold covers: the erasure holds no
    `waiting` row at its address, and ClickHouse holds no row of it that names the user.
    The delivery of the owed row then publishes `<erased>`. The owed row is parked until
    the replay ran, so no delivery worker takes it before."""
    from tests.integration.test_erasure_legal_holds import _place, _release

    api, ns, user, plain, owed = await _protected_with_an_owed_row(
        control_plane_url, mint_test_token, stores, monkeypatch, "restoreheldlater"
    )
    org = api.org
    name, erased = f"human:{user}", "<erased>"
    copy = await _copy_authority_rows(org)
    point = datetime.now(UTC)
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    rewritten = ({plain: erased, owed: erased}, {owed: erased})
    assert await _stored_protectors(org) == rewritten
    assert _ch_protector(ch_client, org, ns, owed) == [(erased,)]

    assert _place(api, owed) == "H-1"
    assert _waits(ch_client, org) == set()  # the completed erasure waits on no document
    await _put_back(org, copy)
    # The restore brought the name back, with an owed row no delivery settled.
    assert await _stored_protectors(org) == ({plain: name, owed: name}, {owed: name})

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert await _stored_protectors(org) == rewritten
    assert _waits(ch_client, org) == set()

    await _publish_owed(org)
    assert _ch_protector(ch_client, org, ns, owed) == [(erased,)]
    assert api.ok("knowledge.get", source_uri=owed)["protected_by"] == erased
    _release(api, "H-1")


def _census_time(ch_sync: Any, org: str) -> datetime:
    """When the census of the org's one erasure ran, to the second."""
    ((verified,),) = ch_sync.query(
        "SELECT toUnixTimestamp(verified_at) FROM loom.erasure_requests FINAL"
        " WHERE org = {o:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org},
    ).result_rows
    return datetime.fromtimestamp(int(verified), UTC).replace(tzinfo=None)


async def test_a_name_rewrite_keeps_the_name_on_a_held_document_clickhouse_still_names_the_user_on(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`loom erasure-re-verify --completed-since --resume` and the replay of a user
    erasure after a Postgres restore keep the user's name on a held document of another
    writer that ClickHouse still names the user on, in the head, the owed row and
    ClickHouse, where the completed erasure holds no `waiting` row at its address: both
    stores name the same person on a document a hold in force covers. Each puts
    `<erased>` in the user's place on the document no hold covers. Once the hold is
    released the re-verify counts the document in both stores and rewrites it. Both
    stores are put back to before the erasure, so each names the user with a name set
    before its census, and the owed row is parked until the last rewrite ran, so no
    delivery worker takes it before."""
    import argparse

    from server.cli import hygiene
    from tests.integration.test_erasure_legal_holds import _place, _release

    api, ns, user, plain, owed = await _protected_with_an_owed_row(
        control_plane_url, mint_test_token, stores, monkeypatch, "heldnamed"
    )
    org = api.org
    name, erased = f"human:{user}", "<erased>"
    versions = _ch_copy(ch_client, org, ("documents",))
    copy, again = await _copy_authority_rows(org), await _copy_authority_rows(org)
    point = datetime.now(UTC)
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    assert _ch_protector(ch_client, org, ns, owed) == [(erased,)]
    _ch_put_back(ch_client, org, versions)
    await _put_back(org, copy)
    named = ({plain: name, owed: name}, {owed: name})
    assert await _stored_protectors(org) == named
    assert _ch_protector(ch_client, org, ns, owed) == [(name,)]
    assert _place(api, owed) == "H-1"
    assert _waits(ch_client, org) == set()  # the completed erasure waits on no document

    kept = ({plain: erased, owed: name}, {owed: name})
    args = argparse.Namespace(
        org=org,
        id=None,
        resume=True,
        skip_external=False,
        orphan_graph=False,
        erase=False,
        batch=200,
        show=20,
        requester="drill",
        purge=False,
        completed_since=_census_time(ch_client, org),
    )
    capsys.readouterr()
    assert await hygiene._re_verify_run(stores, args) == 0
    assert "; left 0\n" in capsys.readouterr().out
    assert await _stored_protectors(org) == kept
    assert _ch_protector(ch_client, org, ns, plain) == [(erased,)]
    assert _ch_protector(ch_client, org, ns, owed) == [(name,)]

    await _put_back(org, again)
    assert await _stored_protectors(org) == named  # the restore brought the names back
    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert await _stored_protectors(org) == kept
    assert _ch_protector(ch_client, org, ns, owed) == [(name,)]
    assert _waits(ch_client, org) == set()

    _release(api, "H-1")
    assert await hygiene._re_verify_run(stores, args) == 0
    assert await _stored_protectors(org) == ({plain: erased, owed: erased}, {owed: erased})
    assert _ch_protector(ch_client, org, ns, owed) == [(erased,)]
    await _publish_owed(org)  # no parked row stays


def _ch_document_tables() -> tuple[str, ...]:
    """The ClickHouse tables one org's documents, legal holds and wait rows live in:
    every table that lists a document's address, as a restore puts them all back."""
    from server.erasure.store.steps_held import ADDRESS_TABLES

    listed = tuple(t.removeprefix("loom.") for t in ADDRESS_TABLES)
    return (*listed, "legal_holds", "erasure_hold_waits")


def _author(control_plane_url: str, mint_test_token: Any, org: str, ns: str, user: str) -> Any:
    """`user` as a writer of the namespace."""
    from tests.integration.test_erasure_legal_holds import _Api

    writer = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject=user,
        read_user_id=user,
        is_service_account=False,
    )
    return _Api(control_plane_url, writer, org, ns)


def _versions(ch_sync: Any, org: str, ns: str, *uris: str) -> set[tuple[str, int]]:
    """Every version ClickHouse holds at the addresses: (document id, version)."""
    rows = ch_sync.query(
        "SELECT DISTINCT toString(doc_id), version FROM loom.documents WHERE org = {o:String}"
        " AND namespace = {n:String} AND source_uri IN {u:Array(String)}",
        settings=_SEQUENTIAL,
        parameters={"o": org, "n": ns, "u": list(uris)},
    ).result_rows
    return {(str(doc_id), int(version)) for doc_id, version in rows}


def _newest(versions: set[tuple[str, int]]) -> tuple[str, int]:
    """The newest of `versions`: a merge drops the older ones of an address in its own
    time."""
    return max(versions, key=lambda v: v[1])


def _newer(now: set[tuple[str, int]], before: set[tuple[str, int]]) -> bool:
    """Whether `now` holds a version above every one of `before`."""
    return _newest(now)[1] > _newest(before)[1]


async def _evidence(org: str) -> set[str]:
    """The document ids the org's deletion evidence names."""
    from server.core import pg

    rows = await pg.fetch("SELECT doc_id FROM loom.erased_documents WHERE org = $1", org)
    return {str(r["doc_id"]) for r in rows}


async def _held_and_free(
    control_plane_url: str, mint_test_token: Any, stores: Any, monkeypatch: Any, prefix: str
) -> tuple[Any, str, str, str, str, str]:
    """(admin, namespace, user, own, kept, free): the user's documents `own` and `free`,
    and the admin's document `kept` that the user protected. Hold H-1 covers `own` and
    `kept`."""
    from tests.integration.test_erasure_legal_holds import _admin, _place, _protect

    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, user = f"rh-{tag}", f"u-{tag}@acme.com"
    own, kept, free = (f"doc://{name}-{tag}.md" for name in ("own", "kept", "free"))
    author = _author(control_plane_url, mint_test_token, org, ns, user)
    author.add(own)
    author.add(free)
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(kept)
    await _protect(org, ns, user, [kept], monkeypatch)
    await stores.connect()  # `_protect` left this process's stores closed
    assert _place(api, own, kept) == "H-1"
    return api, ns, user, own, kept, free


def _waits(ch_sync: Any, org: str) -> set[tuple[str, str]]:
    """The org's wait rows: (address, state)."""
    return _ch_rows(
        ch_sync,
        "SELECT source_uri, state FROM loom.erasure_hold_waits FINAL WHERE org = {o:String}",
        org,
    )


async def test_a_clickhouse_restore_replay_keeps_the_held_documents_and_records_them_again(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay of a user erasure after a ClickHouse restore keeps the documents a legal
    hold covers, the user's own and the one the user protected, with the user's name on
    the second in both stores. It erases the user's other document again, writes the
    erasure's wait rows again, and `erasure.status` counts the two held documents. After
    the release the leg erases the user's held document and the name on the other. A
    held document the user wrote in a later second than the one the erasure completed
    in gets no wait row, and the release of its hold leaves it stored."""
    from tests.integration.test_erasure_legal_holds import _leg, _place, _release, _rows

    api, ns, user, own, kept, free = await _held_and_free(
        control_plane_url, mint_test_token, stores, monkeypatch, "restorechheld"
    )
    org, name, erased = api.org, f"human:{user}", "<erased>"
    assert _rows(ch_client, "loom.documents", org, ns, free) > 0
    # Another writer's document under a hold of its own, which the backup holds.
    later = own.replace("own", "later")
    api.add(later)
    assert _place(api, later) == "H-2"
    backed_up = _versions(ch_client, org, ns, later)
    backup = {
        t: ch_client.query(
            f"SELECT * FROM loom.{t} WHERE org = {{o:String}}",
            settings=_SEQUENTIAL,
            parameters={"o": org},
        )
        for t in (*_CH_TABLES, *_ch_document_tables())
    }
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the erasure, at a second's grain
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    waiting = {(own, "waiting"), (kept, "waiting")}
    assert _waits(ch_client, org) == waiting
    assert _rows(ch_client, "loom.documents", org, ns, free) == 0
    # The user writes that document a second after the erasure completed: a head of the
    # user's that the erasure did not cover, and that the reconcile owes ClickHouse again.
    await asyncio.sleep(1.1)
    author = _author(control_plane_url, mint_test_token, org, ns, user)
    author.ok(
        "knowledge.upsert",
        source_uri=later,
        title=later,
        content="Notes written after the erasure.\n\nThey name the next launch date.",
    )
    from server.core import pg

    written_by = await pg.fetchval(
        "SELECT user_id FROM loom.knowledge_heads WHERE org = $1 AND source_uri = $2", org, later
    )
    assert written_by == user

    # The restore: the org's rows as the backup held them.
    for t, rows in backup.items():
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": org})
        if rows.result_rows:
            ch_client.insert(f"loom.{t}", rows.result_rows, column_names=rows.column_names)
    assert _rows(ch_client, "loom.documents", org, ns, free) > 0  # the document came back
    assert _waits(ch_client, org) == set()  # and the restored copy holds no wait row

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    for uri in (own, kept):
        assert _rows(ch_client, "loom.chunks", org, ns, uri) > 0, uri
    assert _rows(ch_client, "loom.documents", org, ns, free) == 0
    assert _ch_protector(ch_client, org, ns, kept) == [(name,)]
    assert (await _protectors(org, "knowledge_heads"))[kept] == name
    assert _waits(ch_client, org) == waiting  # and none for the document written later
    assert api.ok("erasure.status", erasure_id=out["erasure_id"])["held_skipped"] == 2
    written_later = _versions(ch_client, org, ns, later)
    assert _newer(written_later, backed_up)  # the reconcile published the user's version

    _release(api, "H-1")
    assert await _leg(org, ns) == 2
    assert _rows(ch_client, "loom.documents", org, ns, own) == 0
    assert _ch_protector(ch_client, org, ns, kept) == [(erased,)]
    assert _waits(ch_client, org) == {(own, "done"), (kept, "done")}
    _release(api, "H-2")
    assert await _leg(org, ns) == 0
    assert _newest(_versions(ch_client, org, ns, later)) == _newest(written_later)


async def test_a_reconcile_run_again_after_a_replay_failed_records_no_held_document_written_since(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A reconcile after a ClickHouse restore in which the replay of an erasure did not
    complete exits 1 and publishes no knowledge document it held, so ClickHouse lists at
    the next run what it listed at this one. Run again whole, the replay records the
    documents the erasure kept and none for a held document the user wrote after the
    erasure completed, the reconcile publishes that document, and the release of its
    hold leaves it stored."""
    from server.erasure.app import replay
    from tests.integration.test_erasure_legal_holds import _leg, _place, _release

    api, ns, user, own, kept, _free = await _held_and_free(
        control_plane_url, mint_test_token, stores, monkeypatch, "restorechagain"
    )
    org = api.org
    # Another writer's document under a hold of its own, which the backup holds.
    later = own.replace("own", "later")
    api.add(later)
    assert _place(api, later) == "H-2"
    backed_up = _versions(ch_client, org, ns, later)
    backup = _ch_copy(ch_client, org, (*_CH_TABLES, *_ch_document_tables()))
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the erasure, at a second's grain
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    waiting = {(own, "waiting"), (kept, "waiting")}
    assert _waits(ch_client, org) == waiting
    # The user writes that document a second after the erasure completed.
    await asyncio.sleep(1.1)
    author = _author(control_plane_url, mint_test_token, org, ns, user)
    author.ok(
        "knowledge.upsert",
        source_uri=later,
        title=later,
        content="Notes written after the erasure.\n\nThey name the next launch date.",
    )
    _ch_put_back(ch_client, org, backup)
    assert _waits(ch_client, org) == set()  # the restored copy holds no wait row

    record, stopped = replay.record_held_waits, []

    async def cut(of: str, *args: Any, **bound: Any) -> int:
        if of == org and not stopped:
            stopped.append(True)
            raise RuntimeError("the drill stops the record once")
        return await record(of, *args, **bound)

    monkeypatch.setattr(replay, "record_held_waits", cut)
    capsys.readouterr()
    assert await _reconcile_clickhouse(point, stores, org) == 1
    said = capsys.readouterr()
    assert f"erasure {out['erasure_id']} (user_id): failed" in said.out
    after_the_failed_run = _versions(ch_client, org, ns, later)

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _waits(ch_client, org) == waiting  # and none for the document written later
    # The run that failed published no held document; the run that completed did.
    assert "  published: no knowledge document, since an erasure did not complete" in said.out
    assert after_the_failed_run == backed_up
    written_later = _versions(ch_client, org, ns, later)
    assert _newer(written_later, backed_up)

    _release(api, "H-2")
    assert await _leg(org, ns) == 0
    assert _newest(_versions(ch_client, org, ns, later)) == _newest(written_later)
    _release(api, "H-1")
    assert await _leg(org, ns) == 2


def _owed_head(
    org: str,
    ns: str,
    uri: str,
    writer: str,
    *,
    ingested: datetime,
    committed: datetime,
    first: datetime,
    **named: Any,
) -> tuple[Any, ...]:
    """A head a delivery still owes, tagged with the held source `_MATTER`: who wrote it,
    when its text was written, its last and its first commit, and the person columns of
    `named` with their times."""
    row = {
        "source_uri": uri,
        "tags": [f"source:{_MATTER}"],
        "user_id": writer,
        "ingested_at": ingested.replace(tzinfo=None).isoformat(),
        **{
            k: v.replace(tzinfo=None).isoformat() if isinstance(v, datetime) else v
            for k, v in named.items()
        },
    }
    return (org, ns, uri, writer, row, committed, first)


async def test_the_replays_read_takes_the_owed_held_heads_its_erasure_covered(stores: Any) -> None:
    """The read of the held heads a delivery still owes, with a replay's bound, on
    Postgres. A user's scope takes a head the user wrote whose text is older than the
    bound, whenever it was last committed, and another writer's head that names the user
    since before the bound, whenever its text was written; the name of who published a
    revision is as old as its text. It takes no text the user wrote from the bound on,
    whatever name of the user its head keeps from before or whoever first committed its
    address; no head that names the user only from the bound on, and no head of another
    writer that names nobody. A namespace's scope
    takes a head first committed before the bound whose text is older than it,
    whenever it was last committed, and a head last committed before the bound whatever
    its first commit reads; it takes no text written from the bound on and no head first
    committed in the namespace from the bound on with an older text. With no bound a
    user's scope takes every head the user wrote or that names them, and a namespace's
    every head. The column that says which heads another writer wrote that name nobody
    of the user's reads the same under the bound and without it: true of those heads
    whatever their times, false of every head the user wrote or that names the user,
    covered or not, and false of every head for a namespace's scope."""
    from datetime import timedelta

    from server.core import pg
    from server.erasure.store import steps_pg

    org, ns = unique_org("replayread"), f"rr-{uuid.uuid4().hex[:8]}"
    user, other = f"u-{uuid.uuid4().hex[:6]}@acme.com", "ana@acme.com"
    name = f"human:{user}"
    bound = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    early, late = bound - timedelta(hours=1), bound + timedelta(hours=1)
    old = {"ingested": early, "committed": early, "first": early}
    edited = {"ingested": early, "committed": late, "first": early}
    rewritten = {"ingested": late, "committed": late, "first": early}
    protected_early = {"protected_by": name, "protected_at": early}
    # address: the head, then whether a user's and a namespace's bounded read take it.
    heads = {
        "kept": (_owed_head(org, ns, "kept", user, **old), True, True),
        "kept-edited": (_owed_head(org, ns, "kept-edited", user, **edited), True, True),
        "named-edited": (
            _owed_head(org, ns, "named-edited", other, **edited, **protected_early),
            True,
            True,
        ),
        "written-after": (
            _owed_head(org, ns, "written-after", user, ingested=late, committed=late, first=late),
            False,
            False,
        ),
        "own-rewritten-named": (
            _owed_head(org, ns, "own-rewritten-named", user, **rewritten, **protected_early),
            False,
            False,
        ),
        "others-rewritten-named": (
            _owed_head(
                org,
                ns,
                "others-rewritten-named",
                other,
                **rewritten,
                hidden_visible_by=name,
                hidden_visible_at=early,
            ),
            True,
            False,
        ),
        "written-over": (_owed_head(org, ns, "written-over", user, **rewritten), False, False),
        # The name of who published a revision is set at its text's time.
        "published-edited": (
            _owed_head(org, ns, "published-edited", other, **edited, published_by=name),
            True,
            True,
        ),
        "published-rewritten": (
            _owed_head(org, ns, "published-rewritten", other, **rewritten, published_by=name),
            False,
            False,
        ),
        "named-after": (
            _owed_head(
                org, ns, "named-after", other, **edited, protected_by=name, protected_at=late
            ),
            False,
            True,
        ),
        "names-nobody": (_owed_head(org, ns, "names-nobody", other, **old), False, True),
        "moved-in": (
            _owed_head(org, ns, "moved-in", other, ingested=early, committed=late, first=late),
            False,
            False,
        ),
        # The shape of a head stored before the column: its first commit reads later
        # than its last.
        "older-than-the-column": (
            _owed_head(
                org, ns, "older-than-the-column", other, ingested=early, committed=early, first=late
            ),
            False,
            True,
        ),
    }
    try:
        async with pg.transaction() as conn:
            for head, _, _ in heads.values():
                await conn.execute(
                    "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, "
                    "revision, deleted, user_id, row, committed_at, first_committed_at) "
                    "VALUES ($1, $2, $3, 1, 1, false, $4, $5::jsonb, $6, $7)",
                    *head,
                )
                await conn.execute(
                    "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, "
                    "version, user_id, row, targets, lease_until) "
                    "VALUES ($1, $2, $3, 1, $4, $5::jsonb, 1, now() + interval '1 hour')",
                    *head[:5],
                )

        async def mine(**scope: Any) -> dict[str, bool]:
            rows = await steps_pg.held_unpublished_heads(
                org, [ns], [f"source:{_MATTER}"], [], [], **scope
            )
            return {str(r["source_uri"]): bool(r["mine"]) for r in rows}

        assert await mine(spellings=[user], before=bound) == {
            uri: of_user for uri, (_, of_user, _) in heads.items()
        }
        assert await mine(before=bound) == {
            uri: of_namespace for uri, (_, _, of_namespace) in heads.items()
        }
        named = {
            "named-edited",
            "own-rewritten-named",
            "others-rewritten-named",
            "published-edited",
            "published-rewritten",
            "named-after",
        }
        assert await mine(spellings=[user]) == {
            uri: head[3] == user or uri in named for uri, (head, _, _) in heads.items()
        }
        assert await mine() == dict.fromkeys(heads, True)

        async def theirs(**scope: Any) -> dict[str, bool]:
            rows = await steps_pg.held_unpublished_heads(
                org, [ns], [f"source:{_MATTER}"], [], [], **scope
            )
            return {str(r["source_uri"]): bool(r["theirs"]) for r in rows}

        nobodys = {uri: head[3] != user and uri not in named for uri, (head, _, _) in heads.items()}
        assert {uri for uri, of_others in nobodys.items() if of_others} == {
            "names-nobody",
            "moved-in",
            "older-than-the-column",
        }
        assert await theirs(spellings=[user], before=bound) == nobodys
        assert await theirs(spellings=[user]) == nobodys
        assert await theirs(before=bound) == dict.fromkeys(heads, False)
        assert await theirs() == dict.fromkeys(heads, False)
    finally:
        # A reconcile republishes every owed row of the database: none of these stays.
        async with pg.transaction() as conn:
            for table in ("knowledge_deliveries", "knowledge_heads"):
                await conn.execute(f"DELETE FROM loom.{table} WHERE org = $1", org)


_RECORDED_HOLD = (
    "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, placed_at, updated_at, "
    "released_at, version) VALUES ($1, $2, 1, $3, $4, $4, $5, 1)"
)


async def test_the_replays_read_takes_the_heads_of_its_scope_that_its_erasure_covered(
    stores: Any,
) -> None:
    """The read of the heads an erasure covered, with a replay's bound, on Postgres. No
    head needs a delivery or an active hold, and a deleted head is taken as any other.
    A user's scope takes the heads the user
    wrote, in any namespace, that were last committed before the bound, a head whose
    row holds no time of its text among them, or whose text
    was written before it; it takes no head whose text was written from the bound on,
    no other writer's head and no head of the same user id in another org. A
    namespace's scope takes its heads last committed before the bound, whatever their
    first commit reads, and those first committed before it whose text was written
    before it; it takes no head first committed from the bound on that was committed
    since, no text written from the bound on and no head of another namespace. Each
    scope's read answers a head only where the org's record of the holds has a hold
    placed before the bound and not released before the second before the erasure was
    requested, of any namespace: one still active, one released from that second on
    and one released after the bound. With no hold of
    the org in the record, with one placed at the bound, with one released before that
    second, and with another org's placed before the bound, it answers none."""
    from server.core import pg
    from server.erasure.store import steps_pg

    org, other_org = unique_org("coveredheads"), unique_org("coveredother")
    tag = uuid.uuid4().hex[:6]
    ns, elsewhere, user, other = f"team-{tag}", f"side-{tag}", f"ana-{tag}", "bo"
    bound = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    early, late = bound - timedelta(hours=1), bound + timedelta(hours=1)
    # The second before the erasure was requested: the holds in force from it on count.
    in_force_from = bound - timedelta(minutes=5)
    old = {"ingested": early, "committed": early, "first": early}
    edited = {"ingested": early, "committed": late, "first": early}
    rewritten = {"ingested": late, "committed": late, "first": early}
    moved_in = {"ingested": early, "committed": late, "first": late}
    at_the_bound = {"ingested": bound, "committed": bound, "first": early}
    names = {"blob_path": "a" * 64, "artifact_sha256": "b" * 64}
    # A head whose row holds no time of its text: its last commit alone can cover it.
    no_text_time = _owed_head(org, ns, "no-text-time", user, **old)
    del no_text_time[4]["ingested_at"]
    # (namespace, address): the head, then whether a user's and a namespace's read take it.
    heads = {
        (ns, "kept"): (_owed_head(org, ns, "kept", user, **old, **names), True, True),
        (ns, "kept-edited"): (_owed_head(org, ns, "kept-edited", user, **edited), True, True),
        (ns, "written-after"): (
            _owed_head(org, ns, "written-after", user, ingested=late, committed=late, first=late),
            False,
            False,
        ),
        (ns, "written-over"): (
            _owed_head(org, ns, "written-over", user, **rewritten),
            False,
            False,
        ),
        (ns, "written-at-the-bound"): (
            _owed_head(org, ns, "written-at-the-bound", user, **at_the_bound),
            False,
            False,
        ),
        (ns, "moved-in"): (_owed_head(org, ns, "moved-in", user, **moved_in), True, False),
        (ns, "others"): (_owed_head(org, ns, "others", other, **old), False, True),
        # The shape of a head stored before the column: its first commit reads later
        # than its last.
        (ns, "older-than-the-column"): (
            _owed_head(
                org, ns, "older-than-the-column", other, ingested=early, committed=early, first=late
            ),
            False,
            True,
        ),
        (elsewhere, "kept"): (_owed_head(org, elsewhere, "kept", user, **old), True, False),
        (ns, "no-text-time"): (no_text_time, True, True),
    }
    # A deleted head of each scope alone, and one of both.
    deleted = {(ns, "others"), (elsewhere, "kept"), (ns, "kept-edited")}
    # At an address of its own, so a read that answers another org's head shows it.
    in_the_other_org = _owed_head(other_org, ns, "in-the-other-org", user, **old)
    orgs = [org, other_org]
    try:
        async with pg.transaction() as conn:
            for head in (*(h for h, _, _ in heads.values()), in_the_other_org):
                await conn.execute(
                    "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, "
                    "revision, deleted, user_id, row, committed_at, first_committed_at) "
                    "VALUES ($1, $2, $3, 1, 1, $8, $4, $5::jsonb, $6, $7)",
                    *head,
                    head[0] == org and head[1:3] in deleted,
                )

        async def read(**scope: Any) -> set[tuple[str, str]]:
            rows = await steps_pg.covered_heads(
                org, before=bound, in_force_from=in_force_from, **scope
            )
            return {(str(r["namespace"]), str(r["source_uri"])) for r in rows}

        async def both() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
            return await read(user_id=user, namespaces=None), await read(
                user_id=None, namespaces=[ns]
            )

        async def with_hold(
            namespace: str, state: str, placed: datetime, released: datetime | None
        ) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
            """Both reads with that hold as the only one the org's record holds."""
            await pg.execute("DELETE FROM loom.legal_holds WHERE org = $1", org)
            await pg.execute(_RECORDED_HOLD, org, namespace, state, placed, released)
            return await both()

        none: tuple[set[tuple[str, str]], set[tuple[str, str]]] = (set(), set())
        covered = (
            {at for at, (_, of_user, _) in heads.items() if of_user},
            {at for at, (_, _, of_namespace) in heads.items() if of_namespace},
        )
        assert await both() == none  # the record holds no hold of the org
        await pg.execute(_RECORDED_HOLD, other_org, ns, "active", early, None)
        assert await both() == none  # another org's hold
        assert await with_hold(ns, "active", bound, None) == none  # placed from the bound on
        just_before = in_force_from - timedelta(milliseconds=1)
        # Released before the erasure was requested: it kept no head of the erasure.
        assert await with_hold(elsewhere, "released", early, just_before) == none
        assert await with_hold(elsewhere, "released", early, in_force_from) == covered
        assert await with_hold(elsewhere, "released", early, late) == covered
        assert await with_hold(elsewhere, "active", early, None) == covered
        rows = await steps_pg.covered_heads(
            org, user_id=None, namespaces=[ns], before=bound, in_force_from=in_force_from
        )
        (kept,) = [dict(r) for r in rows if r["source_uri"] == "kept"]
        assert kept == {
            "namespace": ns,
            "source_uri": "kept",
            "tags": [f"source:{_MATTER}"],
            **names,
        }
    finally:
        # A reconcile republishes every owed row of the database and copies every
        # recorded hold: none of these stays.
        async with pg.transaction() as conn:
            for table in ("knowledge_heads", "legal_holds"):
                await conn.execute(f"DELETE FROM loom.{table} WHERE org = ANY($1::text[])", orgs)


def _hold_the_source(ch_sync: Any, org: str, ns: str) -> None:
    """Hold H-1 of the namespace over the source `_MATTER`, written into loom.legal_holds
    as `test_legal_holds._seed` writes one: it covers documents written after it, which a
    placement's document target cannot name."""
    from tests.integration.test_legal_holds import COLUMNS

    now, by = datetime.now(UTC).replace(tzinfo=None), "human:ana@acme.com"
    hold = [org, ns, 1, "active", "Matter 2026-14", [("source", _MATTER, "")], by, now, by, now]
    ch_sync.insert("loom.legal_holds", [[*hold, time.time_ns()]], column_names=COLUMNS)


async def _head_times(org: str, uri: str) -> tuple[str, str, datetime]:
    """A head's writer, the time its text was written and its last commit."""
    from server.core import pg

    head = await pg.fetchrow(
        "SELECT user_id, row->>'ingested_at' AS ingested_at, committed_at "
        "FROM loom.knowledge_heads WHERE org = $1 AND source_uri = $2",
        org,
        uri,
    )
    return str(head["user_id"]), str(head["ingested_at"]), head["committed_at"]


async def test_a_clickhouse_restore_replay_records_a_kept_document_committed_again_since(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One reconcile after a ClickHouse restore, over a user's erasure in one org and a
    namespace's in another. In each a hold over a source is older than the restore point
    and the documents it keeps from the erasure are first written after the point, so the
    restored ClickHouse lists none of them. After the erasure completed an admin commits
    three kept documents again, each by its own write: a metadata edit, a metadata edit
    with `reindex`, and an unguarded `knowledge.upsert` of the document's own title, text
    and tags. Each head keeps its writer and the time its text was written. The replay
    records those documents with the one left as it was, and in the user's org another
    writer's document the user protected, edited by its metadata; it records no document
    first written after the erasure completed.
    `erasure.status` counts the recorded documents under the hold, the release's preview
    names the erasure with them, and the release leg erases the user's and the
    namespace's documents from both stores, stands `<erased>` in for the user's name on
    the other writer's, and leaves the document written after the erasure served."""
    from server.core import pg
    from server.memory.workers.embedding import EmbeddingWorkerConfig, run_pass
    from tests.integration.test_erasure_legal_holds import (
        _admin,
        _leg,
        _protect,
        _release,
        _rows,
    )

    tag = uuid.uuid4().hex[:6]
    user, tags = f"u-{tag}@acme.com", [f"source:{_MATTER}"]
    before, kept, edited, named, after, reindexed, resaved = (
        f"doc://{n}-{tag}.md"
        for n in ("before", "kept", "edited", "named", "after", "reindexed", "resaved")
    )

    def text_of(uri: str) -> str:
        return f"Planning notes of {uri}.\n\nThey name the launch date and its owner."

    def write(api: Any, uri: str, *, held: bool = True) -> None:
        api.ok(
            "knowledge.add",
            source_uri=uri,
            title=uri,
            content=text_of(uri),
            tags=tags if held else [],
        )

    def commit_again(api: Any, uri: str) -> None:
        """The admin's write of a kept document that stores no new text."""
        if uri == reindexed:
            api.ok("knowledge.update_metadata", source_uri=uri, reindex=True)
        elif uri == resaved:
            api.ok("knowledge.upsert", source_uri=uri, title=uri, content=text_of(uri), tags=tags)
        else:
            api.ok("knowledge.update_metadata", source_uri=uri, tags=[*tags, "team"])

    # Before the point: the hold, and one document it does not cover.
    drills: dict[str, tuple[Any, Any, dict[str, Any]]] = {}
    for scope_type in ("user_id", "namespace"):
        org, ns = unique_org(f"restorekept{scope_type[:4]}"), f"rk-{scope_type[:4]}-{tag}"
        api = _admin(control_plane_url, mint_test_token, org, ns)
        writer = (
            _author(control_plane_url, mint_test_token, org, ns, user)
            if scope_type == "user_id"
            else api
        )
        write(writer, before, held=False)
        _hold_the_source(ch_client, org, ns)
        backup = {
            t: ch_client.query(
                f"SELECT * FROM loom.{t} WHERE org = {{o:String}}",
                settings=_SEQUENTIAL,
                parameters={"o": org},
            )
            for t in (*_CH_TABLES, *_ch_document_tables())
        }
        drills[scope_type] = (api, writer, backup)
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the erasures, at a second's grain

    erasures: dict[str, tuple[str, set[str]]] = {}
    for scope_type, (api, writer, _) in drills.items():
        org, ns = api.org, api.ns
        held = {kept, edited, reindexed, resaved}
        for uri in sorted(held):
            write(writer, uri)
        if scope_type == "user_id":
            write(api, named)
            await _protect(org, ns, user, [named], monkeypatch)
            await stores.connect()  # `_protect` left this process's stores closed
            held.add(named)
        out = api.ok(
            "erasure.request",
            scope_type=scope_type,
            scope_value=user if scope_type == "user_id" else ns,
            requester="drill",
        )
        assert out["status"] == "completed", out
        assert out["held_skipped"] == len(held), out
        assert _waits(ch_client, org) == {(uri, "waiting") for uri in held}
        assert _rows(ch_client, "loom.documents", org, ns, before) == 0
        erasures[scope_type] = (out["erasure_id"], held)
    await asyncio.sleep(1.1)  # the commits below are in a later second than the erasures

    for scope_type, (api, writer, _) in drills.items():
        org = api.org
        for uri in sorted(erasures[scope_type][1] - {kept}):
            written = await _head_times(org, uri)
            commit_again(api, uri)
            committed_again = await _head_times(org, uri)
            # The write stored no new text: the same writer and ingest time, a later commit.
            assert committed_again[:2] == written[:2], uri
            assert committed_again[2] > written[2], uri
        write(writer, after)

    # The restore: each org's rows as its backup held them, with no document of the hold.
    for api, _, backup in drills.values():
        org, ns = api.org, api.ns
        for t, rows in backup.items():
            ch_client.command(
                f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": org}
            )
            if rows.result_rows:
                ch_client.insert(f"loom.{t}", rows.result_rows, column_names=rows.column_names)
        assert _rows(ch_client, "loom.documents", org, ns, before) > 0
        assert _rows(ch_client, "loom.documents", org, ns, kept) == 0
        assert _waits(ch_client, org) == set()

    orgs = [api.org for api, _, _ in drills.values()]
    rc = await _reconcile_clickhouse(point, stores, orgs[0])
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    await run_pass(EmbeddingWorkerConfig(org_filter=orgs[1]))

    for scope_type, (api, _, _) in drills.items():
        org, ns = api.org, api.ns
        erasure_id, held = erasures[scope_type]
        assert _rows(ch_client, "loom.documents", org, ns, before) == 0
        # The kept documents, those committed again among them, and not the later one.
        assert _waits(ch_client, org) == {(uri, "waiting") for uri in held}
        status = api.ok("erasure.status", erasure_id=erasure_id)
        assert status["held_skipped"] == len(held)
        assert status["waiting_on_holds"] == [
            {"hold_id": "H-1", "namespace": ns, "documents": len(held), "turns": 0}
        ]
        preview = api.ok("knowledge.legal_hold.release", hold_id="H-1", dry_run=True)
        assert [(e["erasure_id"], e["documents"]) for e in preview["would_run"]["erasures"]] == [
            (erasure_id, len(held))
        ]

        _release(api, "H-1")
        assert await _leg(org, ns) == len(held)
        await stores.connect()  # `_leg` left this process's stores closed
        assert _waits(ch_client, org) == {(uri, "done") for uri in held}
        heads = await _protectors(org, "knowledge_heads")
        for uri in (kept, edited, reindexed, resaved):
            assert _rows(ch_client, "loom.documents", org, ns, uri) == 0, uri
            assert uri not in heads, uri
        if scope_type == "user_id":
            assert heads[named] == "<erased>"
            assert _ch_protector(ch_client, org, ns, named) == [("<erased>",)]
        assert api.live(after)
        assert _rows(ch_client, "loom.documents", org, ns, after) > 0
        assert (
            await pg.fetchval(
                "SELECT count(*) FROM loom.knowledge_heads WHERE org = $1 AND source_uri = $2 "
                "AND NOT deleted",
                org,
                after,
            )
            == 1
        )


def _chunks_of(ch_sync: Any, org: str, ns: str, uri: str, user: str) -> int:
    """The chunks ClickHouse stores at the address that `user` wrote."""
    rows = ch_sync.query(
        "SELECT count() FROM loom.chunks WHERE org = {o:String} AND namespace = {n:String}"
        " AND source_uri = {u:String} AND user_id = {w:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org, "n": ns, "u": uri, "w": user},
    ).result_rows
    return int(rows[0][0])


async def test_a_clickhouse_restore_replay_keeps_a_users_rows_at_another_writers_held_head(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A user writes a document under no source before the restore point. After it
    another writer writes the document's next version under a held source, which names
    nobody, and the user's erasure completes. The restored ClickHouse stores the user's
    version alone, under no hold, and the head that holds the document is owed again.
    The replay keeps the user's chunks at the address and records the document as
    waiting on the hold; `erasure.status` counts it, and the reconcile publishes the
    other writer's version. After the release the leg erases the user's rows there and
    leaves that version served, with its head as the other writer committed it."""
    from server.core import pg
    from tests.integration.test_erasure_legal_holds import _admin, _leg, _release

    tag = uuid.uuid4().hex[:6]
    org, ns = unique_org("restoretheirs"), f"rt-{tag}"
    user, shared = f"u-{tag}@acme.com", f"doc://shared-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    author = _author(control_plane_url, mint_test_token, org, ns, user)
    # Before the point: the user's version, under no source, and the hold over the source.
    author.ok(
        "knowledge.add",
        source_uri=shared,
        title=shared,
        content="Planning notes of the launch.\n\nThey name the launch date and its owner.",
    )
    _hold_the_source(ch_client, org, ns)
    first = _versions(ch_client, org, ns, shared)
    assert _chunks_of(ch_client, org, ns, shared, user) > 0
    backup = {
        t: ch_client.query(
            f"SELECT * FROM loom.{t} WHERE org = {{o:String}}",
            settings=_SEQUENTIAL,
            parameters={"o": org},
        )
        for t in (*_CH_TABLES, *_ch_document_tables())
    }
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the next version, at a second's grain

    api.ok(
        "knowledge.upsert",
        source_uri=shared,
        title=shared,
        content="The plan as revised.\n\nIt names a later launch date and a new owner.",
        tags=[f"source:{_MATTER}"],
    )
    head = await pg.fetchrow(
        "SELECT user_id, row->'tags' AS tags FROM loom.knowledge_heads "
        "WHERE org = $1 AND source_uri = $2",
        org,
        shared,
    )
    assert head["user_id"] != user and f"source:{_MATTER}" in str(head["tags"])
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    assert out["held_skipped"] == 1, out

    # The restore: the org's rows as the backup held them, the user's version alone.
    for t, rows in backup.items():
        ch_client.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": org})
        if rows.result_rows:
            ch_client.insert(f"loom.{t}", rows.result_rows, column_names=rows.column_names)
    assert _versions(ch_client, org, ns, shared) == first
    assert _chunks_of(ch_client, org, ns, shared, user) > 0
    assert _waits(ch_client, org) == set()

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _chunks_of(ch_client, org, ns, shared, user) > 0
    assert _waits(ch_client, org) == {(shared, "waiting")}
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert status["held_skipped"] == 1
    assert status["waiting_on_holds"] == [
        {"hold_id": "H-1", "namespace": ns, "documents": 1, "turns": 0}
    ]
    assert _newer(_versions(ch_client, org, ns, shared), first)  # the next version is published

    _release(api, "H-1")
    assert await _leg(org, ns) == 1
    await stores.connect()  # `_leg` left this process's stores closed
    assert _waits(ch_client, org) == {(shared, "done")}
    assert _chunks_of(ch_client, org, ns, shared, user) == 0
    assert api.live(shared)
    kept = await pg.fetchrow(
        "SELECT user_id FROM loom.knowledge_heads WHERE org = $1 AND source_uri = $2 "
        "AND NOT deleted",
        org,
        shared,
    )
    assert kept is not None and kept["user_id"] == head["user_id"]


async def test_a_postgres_restore_replay_keeps_the_head_of_a_held_document(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay of a user erasure after a Postgres restore keeps the heads of the
    documents a legal hold covers, the user's own and the one the user protected, and
    deletes the head of the user's other document again; the release leg then deletes the
    head of the user's held document. The deletion evidence names no version of a
    document the replay keeps, so a write built from one is stored. An address the
    erasure erased that the user wrote again under a hold has no wait row of the
    erasure: its restored head is deleted, ClickHouse's rows of the later document stay
    as they are, and no wait row is written."""
    from tests.integration.test_erasure_legal_holds import _leg, _place, _release

    api, ns, user, own, kept, free = await _held_and_free(
        control_plane_url, mint_test_token, stores, monkeypatch, "restorepgheld"
    )
    org, name = api.org, f"human:{user}"
    copy = await _copy_authority_rows(org)
    point = datetime.now(UTC)
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    assert set(await _protectors(org, "knowledge_heads")) == {own, kept}
    waiting = {(own, "waiting"), (kept, "waiting")}
    assert _waits(ch_client, org) == waiting
    assert _versions(ch_client, org, ns, free) == set()
    # The user writes a document at the erased address, and a hold covers it.
    author = _author(control_plane_url, mint_test_token, org, ns, user)
    author.add(free)
    assert _place(api, free) == "H-2"
    written_again = _versions(ch_client, org, ns, free)
    assert len(written_again) == 1

    await _put_back(org, copy)
    assert set(await _protectors(org, "knowledge_heads")) == {own, kept, free}

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    heads = await _protectors(org, "knowledge_heads")
    assert set(heads) == {own, kept}  # the restored head of the erased document is gone
    assert heads[kept] == name
    assert _versions(ch_client, org, ns, free) == written_again
    assert _waits(ch_client, org) == waiting
    kept_own = _versions(ch_client, org, ns, own)
    held_ids = {doc_id for doc_id, _ in kept_own | _versions(ch_client, org, ns, kept)}
    assert len(held_ids) == 2 and not held_ids & await _evidence(org)
    # A write built from the user's held document: its commit names that document's id.
    author.ok(
        "knowledge.upsert",
        source_uri=own,
        title=own,
        content=f"Planning notes of {own}, revised.\n\nThey name a later launch date.",
    )
    assert _newer(_versions(ch_client, org, ns, own), kept_own)

    _release(api, "H-1")
    assert await _leg(org, ns) == 2
    await stores.connect()  # `_leg` left this process's stores closed
    heads = await _protectors(org, "knowledge_heads")
    assert set(heads) == {kept}
    assert heads[kept] == "<erased>"
    _release(api, "H-2")
    assert await _leg(org, ns) == 0
    assert _versions(ch_client, org, ns, free) == written_again


# The Postgres tables of the originals: a restore puts them back with the heads.
_ORIGINAL_TABLES = ("document_catalog", "document_uploaders")


async def _originals(ch_sync: Any, org: str) -> dict[str, set[tuple[str, ...]]]:
    """Where the org's originals are: the (namespace, hash) ClickHouse holds bytes of
    and those Postgres holds a catalog row of, the upload records (user, namespace,
    hash), and the addresses of the documents stamped as having no original left."""
    from server.core import pg

    held = _ch_rows(
        ch_sync,
        "SELECT DISTINCT namespace, toString(sha256) FROM loom.document_blobs "
        "WHERE org = {o:String}",
        org,
    )
    stamped = _ch_rows(
        ch_sync,
        "SELECT DISTINCT source_uri FROM loom.documents FINAL "
        "WHERE org = {o:String} AND blob_erased_at IS NOT NULL",
        org,
    )
    catalog = await pg.fetch(
        "SELECT namespace, sha256 FROM loom.document_catalog WHERE org = $1", org
    )
    records = await pg.fetch(
        "SELECT user_id, namespace, sha256 FROM loom.document_uploaders WHERE org = $1", org
    )
    return {
        "bytes": held,
        "catalog": {(str(r["namespace"]), str(r["sha256"])) for r in catalog},
        "records": {(str(r["user_id"]), str(r["namespace"]), str(r["sha256"])) for r in records},
        "stamped": stamped,
    }


async def test_a_postgres_restore_replay_beside_a_hold_erases_no_bytes_and_keeps_the_held_originals(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """The replay of a user erasure after a Postgres restore, beside a legal hold, sends
    ClickHouse no erasure of an original: the bytes of what the user wrote after the
    erasure stay, in a namespace with no hold and at an erased address of the held one,
    and no document is stamped as having no original left. It keeps the catalog row
    and the user's upload record of each original a held document names: the one of
    the user's own held document, and the one another writer's held document and a
    document of the user's both name. It keeps the held document with its waiting
    row, deletes again the restored heads of the user's other documents, and deletes
    the restored upload record of an original no held document names. The release leg
    then erases the user's held document with its original, the bytes, the catalog row
    and the user's upload record, and the original the other writer's document names
    stays whole."""
    from tests.integration.test_erasure_legal_holds import (
        _admin,
        _bytes_of,
        _leg,
        _place,
        _release,
        _sha,
        _uploader,
    )

    org, tag = unique_org("restorepgorig"), uuid.uuid4().hex[:6]
    ns, unheld, user, other = f"ro-{tag}", f"rf-{tag}", f"u-{tag}", f"o-{tag}"
    own, twin, free, kept, later = (
        f"doc://{name}-{tag}.md" for name in ("own", "twin", "free", "kept", "later")
    )
    shared = _bytes_of(kept)  # the bytes the other writer's held document and `twin` name
    author = _uploader(control_plane_url, mint_test_token, org, ns, user)
    author.add(own, original=_bytes_of(own))
    author.add(twin, original=shared)
    author.add(free, original=_bytes_of(free))
    _uploader(control_plane_url, mint_test_token, org, ns, other).add(kept, original=shared)
    api = _admin(control_plane_url, mint_test_token, org, ns)
    assert _place(api, own, kept) == "H-1"
    held = {(ns, _sha(_bytes_of(own))), (ns, _sha(shared))}
    tables = (*_PG_TABLES, *_ORIGINAL_TABLES)
    copy = await _copy_authority_rows(org, tables=tables)
    point = datetime.now(UTC)

    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    waiting = {(own, "waiting")}
    assert _waits(ch_client, org) == waiting
    kept_records = {(user, *pair) for pair in held} | {(other, ns, _sha(shared))}
    assert await _originals(ch_client, org) == {
        "bytes": held,
        "catalog": held,
        "records": kept_records,
        "stamped": set(),
    }
    # The user writes again after the erasure: at an erased address of the held
    # namespace, with the bytes it had, and a document in a namespace with no hold.
    author.add(free, original=_bytes_of(free))
    _uploader(control_plane_url, mint_test_token, org, unheld, user).add(
        later, original=_bytes_of(later)
    )
    written = {(ns, _sha(_bytes_of(free))), (unheld, _sha(_bytes_of(later)))}
    assert (await _originals(ch_client, org))["bytes"] == held | written

    await _put_back(org, copy, tables=tables)
    assert set(await _protectors(org, "knowledge_heads")) == {own, twin, free, kept}

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert set(await _protectors(org, "knowledge_heads")) == {own, kept}
    assert _waits(ch_client, org) == waiting
    assert await _originals(ch_client, org) == {
        "bytes": held | written,
        # The restored catalog rows, the one at the erased address among them.
        "catalog": held | {(ns, _sha(_bytes_of(free)))},
        "records": kept_records,
        "stamped": set(),
    }

    _release(api, "H-1")
    assert await _leg(org, ns) == 1
    await stores.connect()  # `_leg` left this process's stores closed
    after = await _originals(ch_client, org)
    mine, theirs = (ns, _sha(_bytes_of(own))), (ns, _sha(shared))
    # The user's held original is in none of the three tables, the other writer's in each.
    assert mine not in after["bytes"] | after["catalog"]
    assert (user, *mine) not in after["records"]
    assert theirs in after["bytes"] & after["catalog"]
    assert (other, *theirs) in after["records"]
    assert _waits(ch_client, org) == {(own, "done")}
    assert set(await _protectors(org, "knowledge_heads")) == {kept}


async def test_a_postgres_restore_replay_of_a_namespace_erasure_beside_a_hold_deletes_the_rows_of_the_originals_it_erased(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """The replay of a namespace erasure after a Postgres restore, beside a legal hold,
    deletes the restored catalog row and upload record of the original the erasure
    erased, whose bytes ClickHouse does not hold, with the restored head of its
    document. The held document keeps its head, and its original keeps its bytes, its
    catalog row and the upload record."""
    from tests.integration.test_erasure_legal_holds import _HeldAndFree

    w = _HeldAndFree(control_plane_url, mint_test_token, "restorepgns")
    org = w.org
    tables = (*_PG_TABLES, *_ORIGINAL_TABLES)
    copy = await _copy_authority_rows(org, tables=tables)
    point = datetime.now(UTC)
    w.erase()
    assert (await _originals(ch_client, org))["bytes"] == {w.kept}

    await _put_back(org, copy, tables=tables)
    restored = await _originals(ch_client, org)
    assert restored["catalog"] == {w.kept, w.erased}
    assert restored["records"] == {(w.user, *w.kept), (w.user, *w.erased)}
    assert set(await _protectors(org, "knowledge_heads")) == {w.held, w.free}

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    after = await _originals(ch_client, org)
    assert after["bytes"] == {w.kept}
    assert after["catalog"] == {w.kept}
    assert after["records"] == {(w.user, *w.kept)}
    assert set(await _protectors(org, "knowledge_heads")) == {w.held}


def _ch_copy(ch_sync: Any, org: str, tables: tuple[str, ...]) -> dict[str, Any]:
    """The backup of a ClickHouse drill: the org's rows of `tables`."""
    return {
        t: ch_sync.query(
            f"SELECT * FROM loom.{t} WHERE org = {{o:String}}",
            settings=_SEQUENTIAL,
            parameters={"o": org},
        )
        for t in tables
    }


def _ch_put_back(ch_sync: Any, org: str, backup: dict[str, Any]) -> None:
    """The restore of a ClickHouse drill: the org's rows as `backup` holds them."""
    for t, rows in backup.items():
        ch_sync.command(f"DELETE FROM loom.{t} WHERE org = {{o:String}}", parameters={"o": org})
        if rows.result_rows:
            ch_sync.insert(f"loom.{t}", rows.result_rows, column_names=rows.column_names)


async def _head_and_count(org: str, ns: str, uri: str) -> tuple[Any, int]:
    """The source's head (version, revision, deleted), None without one, and the org's
    document count."""
    from server.core import org_quota, pg

    head = await pg.fetchrow(
        "SELECT version, revision, deleted FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2 AND source_uri = $3",
        org,
        ns,
        uri,
    )
    counted = await pg.fetchval(org_quota.COUNT_SQL, org, org_quota.DOCUMENTS)
    return (None if head is None else tuple(head.values())), int(counted)


@dataclass(frozen=True)
class _Unpublished:
    """A document written after the point ClickHouse was restored to: its head owes
    nothing and ClickHouse holds no row of it."""

    api: Any
    org: str
    ns: str
    early: str  # written before the point
    late: str  # written after it
    point: datetime
    written: dict[str, Any]  # `knowledge.get` of `late` before the restore
    published: Any  # the version of `late` ClickHouse held before the restore
    before: tuple[Any, int]  # the head of `late` and the org's document count

    async def unchanged(self) -> bool:
        return await _head_and_count(self.org, self.ns, self.late) == self.before


async def _restored_before_a_write(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    prefix: str,
    *,
    row_before: str = "",
) -> _Unpublished:
    """A ClickHouse restore drill of one org: a document written before the point, one
    written after it and published, then the org's ClickHouse rows put back as the
    backup holds them. With `row_before`, the second address held a document before the
    point too, `live` or `deleted` there, whose row the backup holds."""
    from server.core import pg
    from tests.integration.test_erasure_legal_holds import _admin, _rows

    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, early, late = f"rr-{tag}", f"doc://early-{tag}.md", f"doc://late-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(early)
    if row_before:
        api.add(late)
    if row_before == "deleted":
        assert api.ok("knowledge.delete", source_uri=late)["deleted"]
    held = _versions(ch_client, org, ns, late)
    backup = _ch_copy(ch_client, org, (*_CH_TABLES, *_ch_document_tables()))
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the write below, at a second's grain
    if row_before == "live":
        text = "A later text of it.\n\nIt names another owner."
        assert api.ok("knowledge.upsert", source_uri=late, title=late, content=text)["written"]
    else:
        api.add(late)
    written = api.ok("knowledge.get", source_uri=late)
    assert written["found"] and written["content"]
    owed = await pg.fetchval(
        "SELECT count(*) FROM loom.knowledge_deliveries WHERE org = $1 AND NOT settled", org
    )
    assert int(owed) == 0  # the write's own publication finished: the head owes nothing
    before = await _head_and_count(org, ns, late)
    assert before[0] is not None and before[1] == 2
    published = _newest(_versions(ch_client, org, ns, late) - held)

    _ch_put_back(ch_client, org, backup)
    restored = _versions(ch_client, org, ns, late)
    assert restored <= held and bool(restored) == bool(row_before)  # no row of the head
    assert _rows(ch_client, "loom.documents", org, ns, early) > 0
    return _Unpublished(api, org, ns, early, late, point, written, published, before)


async def test_a_read_before_the_reconcile_leaves_the_head_a_restored_clickhouse_lacks(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A document written after the point ClickHouse is restored to: its head owes
    nothing and ClickHouse holds no row of it. Before the reconcile a full read of it
    answers as for a missing document and leaves the head and the org's document count,
    a write of the source answers 409, and a write that names a revision, 0 or the
    head's, answers `conflict`; each leaves the head and the count. The reconcile
    publishes the head, and the document reads at its version with its text. Fails when
    the read deletes the head: the reconcile then has nothing to publish and the last
    read finds no document."""
    d = await _restored_before_a_write(
        control_plane_url, mint_test_token, ch_client, "restorechread"
    )
    api, late = d.api, d.late

    assert not api.ok("knowledge.get", source_uri=late)["found"]
    assert await d.unchanged()
    text = {"source_uri": late, "title": late, "content": "A text written before it."}
    refused = api.call("knowledge.upsert", **text)
    assert refused.status_code == 409, refused.text[:400]
    detail = refused.json()["detail"]
    assert detail["reason"] == "head_unpublished" and repr(late) in detail["message"], detail
    assert await d.unchanged()
    for named in (0, int(d.written["revision"])):
        guarded = api.ok("knowledge.upsert", **text, expected_revision=named)
        assert guarded["outcome"] == "conflict" and not guarded["written"], guarded
        if named == 0:  # the revision a read serves: its note says a fresh read changes nothing
            assert guarded["note"].startswith(f"Not written: {late} has a newer version"), guarded
        assert await d.unchanged()

    rc = await _reconcile_clickhouse(d.point, stores, d.org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    got = api.ok("knowledge.get", source_uri=late)
    assert got["found"] and not got.get("superseded")
    assert {k: got[k] for k in ("doc_id", "revision", "title", "content")} == {
        k: d.written[k] for k in ("doc_id", "revision", "title", "content")
    }
    assert _newest(_versions(ch_client, d.org, d.ns, late)) == d.published
    assert await d.unchanged()
    assert api.live(d.early)


@pytest.mark.parametrize("op", ["knowledge.delete", "knowledge.bulk_delete"])
async def test_a_delete_before_the_reconcile_is_refused_and_leaves_the_head_a_restored_clickhouse_lacks(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any, op: str
) -> None:
    """A document written after the point ClickHouse is restored to, before the
    reconcile: a delete of its source, alone or in a list, answers 409, writes no
    removal record and leaves the head and the org's document count; a delete that names
    the head's revision answers `conflict`. The reconcile then publishes the head, and
    the document reads with its text. Fails when the delete answers that nothing was
    there to delete."""
    from tests.integration.test_erasure_legal_holds import _rows

    d = await _restored_before_a_write(
        control_plane_url, mint_test_token, ch_client, "restorechdel"
    )
    api, late = d.api, d.late
    named = {"source_uri": late} if op == "knowledge.delete" else {"source_uris": [late, d.early]}

    refused = api.call(op, **named)
    assert refused.status_code == 409, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "head_unpublished", refused.text[:400]
    assert await d.unchanged()
    if op == "knowledge.delete":
        guarded = api.ok(op, **named, expected_revision=int(d.written["revision"]))
        assert guarded["outcome"] == "conflict" and not guarded["deleted"], guarded
        assert await d.unchanged()
    assert _rows(ch_client, "loom.document_removals", d.org, d.ns, late) == 0
    assert _rows(ch_client, "loom.document_removals", d.org, d.ns, d.early) == 0
    assert api.live(d.early)  # a list refused whole deletes none of its sources

    rc = await _reconcile_clickhouse(d.point, stores, d.org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    got = api.ok("knowledge.get", source_uri=late)
    assert got["found"] and got["content"] == d.written["content"]
    assert await d.unchanged()


@pytest.mark.parametrize("op", ["knowledge.delete", "knowledge.bulk_delete"])
@pytest.mark.parametrize("row", ["deleted", "live"])
async def test_a_delete_before_the_reconcile_is_refused_over_the_older_row_a_restored_clickhouse_holds(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any, row: str, op: str
) -> None:
    """A document written again after the point ClickHouse is restored to, over one that
    was live or deleted at the point: ClickHouse holds the older row, and the head is
    live at a version ClickHouse lacks. Before the reconcile the source reads at the
    older row, and a delete of it, alone or in a list, answers 409, writes no removal
    record and leaves the head and the org's document count; a delete that names the
    head's revision answers `conflict`. The reconcile then publishes the head, and the
    document reads with its text. Fails when the delete of a source whose older row is
    deleted answers that nothing is there to delete."""
    from tests.integration.test_erasure_legal_holds import _rows

    d = await _restored_before_a_write(
        control_plane_url, mint_test_token, ch_client, "restorechover", row_before=row
    )
    api, late = d.api, d.late
    named = {"source_uri": late} if op == "knowledge.delete" else {"source_uris": [late, d.early]}
    records = _rows(ch_client, "loom.document_removals", d.org, d.ns, late)

    assert api.live(late) == (row == "live")
    refused = api.call(op, **named)
    assert refused.status_code == 409, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "head_unpublished", refused.text[:400]
    assert await d.unchanged()
    if op == "knowledge.delete":
        guarded = api.ok(op, **named, expected_revision=int(d.written["revision"]))
        assert guarded["outcome"] == "conflict" and not guarded["deleted"], guarded
        assert await d.unchanged()
    assert _rows(ch_client, "loom.document_removals", d.org, d.ns, late) == records
    assert _rows(ch_client, "loom.document_removals", d.org, d.ns, d.early) == 0
    assert api.live(d.early)  # a list refused whole deletes none of its sources

    rc = await _reconcile_clickhouse(d.point, stores, d.org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    got = api.ok("knowledge.get", source_uri=late)
    assert got["found"] and got["content"] == d.written["content"]
    assert await d.unchanged()


@pytest.mark.parametrize("row", ["", "deleted", "live"])
async def test_a_privacy_removal_before_the_reconcile_is_refused_and_records_nothing_over_a_head_a_restored_clickhouse_lacks(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any, row: str
) -> None:
    """A document written after the point ClickHouse is restored to, at an address
    ClickHouse holds no row of, a deleted row of or a live row of: the head is live at a
    version ClickHouse lacks. Before the reconcile a privacy removal of a list that names
    the address raises `HeadMoved` (409), writes no removal record at any address of the
    list, tombstones none of them and leaves the head and the org's document count. The
    reconcile then publishes the head, and the same removal removes both documents under
    a record that names the document the head holds. Fails when the removal writes a
    record, or answers, before it asks whether an address it was given has such a
    head."""
    from server.knowledge.app import document_removals
    from server.knowledge.domain.removals import Decided, NoHolds
    from server.knowledge.store import pg_documents
    from tests.integration.test_erasure_legal_holds import _rows

    d = await _restored_before_a_write(
        control_plane_url, mint_test_token, ch_client, "restorechpriv", row_before=row
    )
    api, late = d.api, d.late
    records = _rows(ch_client, "loom.document_removals", d.org, d.ns, late)

    async def remove() -> document_removals.RemoveResult:
        return await document_removals.privacy_remove(
            d.org,
            d.ns,
            [late, d.early],
            cause="retention",
            source=None,
            pass_id=f"p_{d.ns}",
            actor="worker:knowledge-retention",
            held=NoHolds(),
            decided=Decided("retention"),
        )

    with pytest.raises(pg_documents.HeadMoved) as refused:
        await remove()
    assert (refused.value.status_code, refused.value.source_uri) == (409, late)
    assert _rows(ch_client, "loom.document_removals", d.org, d.ns, late) == records
    assert _rows(ch_client, "loom.document_removals", d.org, d.ns, d.early) == 0
    assert api.live(late) == (row == "live")
    assert api.live(d.early)  # a list refused whole removes none of its documents
    assert await d.unchanged()

    rc = await _reconcile_clickhouse(d.point, stores, d.org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    result = await remove()
    assert (sorted(result.removed), result.deferred, result.moved) == (
        sorted([late, d.early]),
        [],
        [],
    )
    assert not api.live(late) and not api.live(d.early)
    found = await document_removals.removed_records_of(d.org, d.ns, [late])
    (record,) = [r for r in found[late] if r.kind == "privacy"]
    assert (record.cause, record.state, record.doc_id) == (
        "retention",
        "removed",
        d.written["doc_id"],
    )


@pytest.mark.parametrize(
    ("row", "closed"),
    [("", "removed"), ("deleted", "removed"), ("live", "cancelled")],
    ids=["no row, removed", "a deleted row, removed", "a live row, cancelled"],
)
async def test_a_hold_release_before_the_reconcile_is_refused_and_leaves_its_record_deferred_over_a_head_a_restored_clickhouse_lacks(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    row: str,
    closed: str,
) -> None:
    """A document written after the point ClickHouse is restored to, at an address
    ClickHouse holds no row of, a deleted row of or a live row of, under a `deferred`
    privacy record: the head is live at a version ClickHouse lacks. Before the reconcile
    the release step that closes the record by the record alone, marking it removed where
    the address answers no live document or cancelling it, raises `HeadMoved` (409),
    leaves the record `deferred`, counts nothing and leaves the head and the org's
    document count. The reconcile then publishes the head and the same step goes on: the
    removal removes the document under the record, which names the document the head
    holds, and the cancel leaves the document live. Fails when the release closes the
    record before it asks whether its address has such a head."""
    from server.knowledge.app import document_removals, hold_release
    from server.knowledge.domain.legal_holds import HeldSet
    from server.knowledge.domain.removals import Decided, Removal
    from server.knowledge.store import pg_documents

    d = await _restored_before_a_write(
        control_plane_url, mint_test_token, ch_client, "restorechrel", row_before=row
    )
    api, late, pass_id = d.api, d.late, f"p_{d.ns}"

    async def records(state: str) -> list[Removal]:
        return await document_removals.removals_where(
            d.org, d.ns, state=state, cause="retention", limit=10
        )

    written = await document_removals.record_candidates(
        d.org,
        d.ns,
        [late],
        cause="retention",
        source=None,
        change_id=f"c_{d.ns}",
        deletes_at=None,
        decided=Decided("retention"),
    )
    assert written == 1
    await document_removals.set_state(
        d.org, d.ns, await records("candidate"), "deferred", hold_ids=[1]
    )
    result = hold_release.LegResult()

    async def release() -> None:
        (record,) = await records("deferred")
        assert record.source_uri == late
        if closed == "cancelled":
            await hold_release._cancel(d.org, d.ns, [record], pass_id, result)
        else:
            await hold_release._remove_for_privacy(
                d.org, d.ns, [record], {}, HeldSet({}, {}), pass_id, result
            )

    with pytest.raises(pg_documents.HeadMoved) as refused:
        await release()
    assert (refused.value.status_code, refused.value.source_uri) == (409, late)
    assert [r.source_uri for r in await records("deferred")] == [late]
    assert (result.released, result.cancelled) == (0, 0)
    assert api.live(late) == (row == "live")
    assert await d.unchanged()

    rc = await _reconcile_clickhouse(d.point, stores, d.org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    await release()
    assert await records("deferred") == []
    if closed == "cancelled":
        assert [r.source_uri for r in await records("cancelled")] == [late]
        assert api.live(late)
    else:
        found = await document_removals.removed_records_of(d.org, d.ns, [late])
        (record,) = [r for r in found[late] if r.kind == "privacy"]
        assert (record.cause, record.state, record.doc_id) == (
            "retention",
            "removed",
            d.written["doc_id"],
        )
        assert not api.live(late)
    assert api.live(d.early)


def _chunks_without_a_document(ch_sync: Any, org: str, ns: str, of: str, uri: str) -> int:
    """Chunks stored at `uri`, which holds no document: those of the source `of`, under a
    version old enough for a delete to retire them. How many."""
    stored = ch_sync.query(
        "SELECT * FROM loom.chunks WHERE org = {o:String} AND namespace = {n:String} "
        "AND source_uri = {u:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org, "n": ns, "u": of},
    )
    names = list(stored.column_names)
    at, version = names.index("source_uri"), names.index("doc_version")
    old = time.time_ns() - 30 * 86_400 * 1_000_000_000
    copies = [
        [uri if i == at else old if i == version else value for i, value in enumerate(row)]
        for row in stored.result_rows
    ]
    ch_sync.insert("loom.chunks", copies, column_names=names)
    return len(copies)


async def test_a_list_delete_before_the_reconcile_retires_no_chunk_beside_a_head_over_an_older_live_row(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A document written again after the point ClickHouse is restored to, over one that
    was live at the point, named in a list with a source that holds chunks and no
    document. Before the reconcile the list delete answers 409, retires no chunk of the
    other source, writes no removal record, which is a governance outbox row under the
    call's request id, and leaves the head and the org's document count. Fails when the
    delete reads the heads of the sources it found no live document of alone: the chunks
    are then retired and a record written before the commit of the tombstones is
    refused."""
    from server.knowledge.store import chunks
    from tests.integration.test_governance_outbox import _rows as _outbox_rows

    d = await _restored_before_a_write(
        control_plane_url, mint_test_token, ch_client, "restorechlist", row_before="live"
    )
    api, late = d.api, d.late
    bare = f"doc://bare-{uuid.uuid4().hex[:6]}.md"
    stored = _chunks_without_a_document(ch_client, d.org, d.ns, d.early, bare)
    assert stored > 0 and api.live(late)

    async def live_chunks() -> int:
        counted = await chunks.count_active_by_uri(d.org, d.ns, [bare], ch=stores)
        return counted.get(bare, 0)

    assert await live_chunks() == stored
    refused = api.call("knowledge.bulk_delete", source_uris=[late, bare])
    assert refused.status_code == 409, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "head_unpublished", refused.text[:400]
    recorded = _outbox_rows(ch_client, refused.headers["X-Request-Id"])
    assert (await live_chunks(), recorded) == (stored, [])
    assert await d.unchanged()


async def _purged(org: str, ns: str, uri: str, tag: str, *, then: Any = None) -> None:
    """The document at `uri` removed for privacy and purged: no head, no row in
    ClickHouse, and its removal record `purged`. `then` runs between the removal and the
    purge: a document it writes at the address is one the purge keeps."""
    from server.knowledge.app import document_removals
    from tests.integration import _lineage

    await _lineage.privacy_remove(org, ns, uri)
    if then is not None:
        then()
    removed = await document_removals.removals_where(org, ns, state="removed", limit=10)
    batch = await document_removals.purge_batch(org, ns, removed, f"p_{tag}")
    assert await document_removals.record_purged(batch, f"p_{tag}") == (1, 0, 0)


async def _purged_then_restored(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    prefix: str,
    *,
    text_written_again: bool = False,
    written_since_the_purge: str = "",
    before_the_restore: Any = None,
    published_copies: bool = False,
) -> tuple[Any, str, str, str, datetime, tuple[Any, int]]:
    """(admin, org, namespace, address, point, head and count): a Postgres restore drill
    of one org, to a point before its one document was removed for privacy and purged.
    The restore brings the settled live head and the org's document count back;
    ClickHouse holds no row of the document, and its removal record reads `purged`. With
    `text_written_again` the document's text was written again after the point and
    before the removal: the record names the id of that later text, and the head the
    restore brings back carries the earlier one. With `written_since_the_purge`, a
    document of that text was written at the address after the purge: ClickHouse holds
    its row, above the head the restore brings back. `before_the_restore` is awaited with
    the point once the purge and that write are done, before the rows are put back. With
    `published_copies` the restore brings the published copy of the head's version back
    too, which holds its text."""
    from server.core import pg
    from tests.integration.test_erasure_legal_holds import _admin, _rows

    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, uri = f"rr-{tag}", f"doc://removed-{tag}.md"
    # The restore puts the org's document count back with its heads.
    tables = (*_PG_TABLES, "org_usage_counts")
    if published_copies:
        tables = (*tables, "knowledge_published")
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    owed = await pg.fetchval(
        "SELECT count(*) FROM loom.knowledge_deliveries WHERE org = $1 AND NOT settled", org
    )
    assert int(owed) == 0  # the write's own publication finished: the head owes nothing
    before = await _head_and_count(org, ns, uri)
    assert before[0] is not None and before[1] == 1
    copy = await _copy_authority_rows(org, tables=tables)
    point = datetime.now(UTC)

    restored = api.ok("knowledge.get", source_uri=uri)["doc_id"]
    if text_written_again:
        text = "A later text of it.\n\nIt names another owner."
        assert api.ok("knowledge.upsert", source_uri=uri, title=uri, content=text)["written"]
        assert api.ok("knowledge.get", source_uri=uri)["doc_id"] != restored
    await _purged(org, ns, uri, tag)
    assert await _head_and_count(org, ns, uri) == (None, 0)
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    if written_since_the_purge:
        written = api.ok(
            "knowledge.upsert", source_uri=uri, title=uri, content=written_since_the_purge
        )
        assert written["written"]
        assert _rows(ch_client, "loom.documents", org, ns, uri) > 0

    if before_the_restore is not None:
        await before_the_restore(point)
    await _put_back(org, copy, tables=tables)
    assert await _head_and_count(org, ns, uri) == before
    return api, org, ns, uri, point, before


async def _source_rows(org: str, ns: str, uri: str) -> dict[str, int]:
    """How many rows Postgres holds of the source, its head and its deliveries, and how
    many content keys of its namespace."""
    from server.core import pg

    at = "WHERE org = $1 AND namespace = $2"
    counts = {
        t: int(
            await pg.fetchval(
                f"SELECT count(*) FROM loom.{t} {at} AND source_uri = $3", org, ns, uri
            )
        )
        for t in ("knowledge_heads", "knowledge_deliveries")
    }
    keys = await pg.fetchval(f"SELECT count(*) FROM loom.content_keys {at}", org, ns)
    return counts | {"content_keys": int(keys)}


def _purged_heads_said(out: str, verb: str) -> int:
    """How many heads of purged documents a reconcile printed that it found, `verb` being
    `to delete` for a dry run and `deleted` for an applied one: those of every org."""
    start = f"  heads of documents whose privacy removal is purged, {verb}: "
    (line,) = [line for line in out.splitlines() if line.startswith(start)]
    return int(line.removeprefix(start))


def _heads_to_move_said(out: str) -> int:
    """How many document heads behind ClickHouse's row a dry run printed that it would
    move onto it: those of every org."""
    start = "  document heads behind ClickHouse's row, to move onto it: "
    (line,) = [line for line in out.splitlines() if line.startswith(start)]
    return int(line.removeprefix(start))


def _by_time_line(org: str, ns: str, uri: str) -> str:
    """The line a reconcile prints for a head its commit time alone matched."""
    return f"    matched by its commit time alone: org {org}, namespace {ns}, source_uri {uri}"


@pytest.mark.parametrize("text_written_again", [False, True])
async def test_the_postgres_reconcile_deletes_the_head_of_a_document_whose_removal_reads_purged(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    capsys: pytest.CaptureFixture[str],
    text_written_again: bool,
) -> None:
    """A document removed for privacy and purged after the point Postgres is restored to,
    with its text as the point held it or written again between the point and the
    removal. A full read answers as for a missing document and leaves the head and the
    org's document count, and so does the reconcile without `--apply`, which prints how
    many such heads it would delete and names neither head on a line of its own: the
    record holds the version of the head its removal read, and the head the restore
    brings back stands at or below it. With `--apply` the
    reconcile deletes the head, its deliveries and the source's content key, takes the
    document from the count and keeps its id as deletion evidence; the record still
    reads `purged`. Fails when the reconcile leaves the head: one that carries the id of
    an earlier text than the record names is such a head."""
    from server.core import pg
    from server.knowledge.app import document_removals

    api, org, ns, uri, point, before = await _purged_then_restored(
        control_plane_url,
        mint_test_token,
        ch_client,
        "restorepgpurged",
        text_written_again=text_written_again,
    )
    doc_id = await pg.fetchval(
        "SELECT row->>'doc_id' FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2 "
        "AND source_uri = $3",
        org,
        ns,
        uri,
    )
    held = await _source_rows(org, ns, uri)
    assert held["knowledge_heads"] == 1 and held["content_keys"] == 1

    assert not api.ok("knowledge.get", source_uri=uri)["found"]
    assert await _head_and_count(org, ns, uri) == before
    capsys.readouterr()
    assert await reconciled_live("postgres", point, apply=False, ch=stores) == 0
    said = capsys.readouterr().out
    assert _purged_heads_said(said, "to delete") >= 1
    assert _by_time_line(org, ns, uri) not in said.splitlines()
    assert await _head_and_count(org, ns, uri) == before
    assert await _source_rows(org, ns, uri) == held

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert _by_time_line(org, ns, uri) not in capsys.readouterr().out.splitlines()
    assert await _head_and_count(org, ns, uri) == (None, 0)
    assert await _source_rows(org, ns, uri) == {
        "knowledge_heads": 0,
        "knowledge_deliveries": 0,
        "content_keys": held["content_keys"] - 1,
    }
    evidence = await pg.fetchval(
        "SELECT count(*) FROM loom.erased_documents WHERE org = $1 AND namespace = $2 "
        "AND doc_id = $3",
        org,
        ns,
        doc_id,
    )
    assert int(evidence) == 1
    assert not api.ok("knowledge.get", source_uri=uri)["found"]
    (record,) = await document_removals.removals_where(org, ns, state="purged", limit=10)
    assert (record.source_uri, record.kind) == (uri, "privacy")


@pytest.mark.parametrize("text_written_again", [False, True])
async def test_the_clickhouse_reconcile_publishes_no_head_of_a_document_whose_removal_reads_purged(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    text_written_again: bool,
) -> None:
    """A document removed for privacy and purged after the point Postgres is restored to,
    with its text as the point held it or written again between the point and the
    removal, and the reconcile of a ClickHouse restore run over it: the head ClickHouse
    holds no row of is not owed again, nothing of the document is published, and a full
    read still answers as for a missing document. Fails when that reconcile publishes the
    head: the last read then finds the document, with its earlier text when the record
    names the id of a later one."""
    from server.core import pg
    from tests.integration.test_erasure_legal_holds import _rows

    api, org, ns, uri, point, before = await _purged_then_restored(
        control_plane_url,
        mint_test_token,
        ch_client,
        "restorechpurged",
        text_written_again=text_written_again,
    )
    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    owed = await pg.fetchval(
        "SELECT count(*) FROM loom.knowledge_deliveries WHERE org = $1 AND NOT settled", org
    )
    assert int(owed) == 0
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    assert not api.ok("knowledge.get", source_uri=uri)["found"]
    assert await _head_and_count(org, ns, uri) == before


_NOT_TAKEN = "after the purge, its delivery ClickHouse has not taken"
_BEFORE_NOT_TAKEN = "before the purge, its delivery ClickHouse has not taken"


@pytest.mark.parametrize(
    "written_again", ["after the purge", "before the purge", _NOT_TAKEN, _BEFORE_NOT_TAKEN]
)
async def test_the_reconciles_keep_the_head_of_a_document_written_again_after_its_purge(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    capsys: pytest.CaptureFixture[str],
    written_again: str,
) -> None:
    """A document removed for privacy and purged, and another written at its address,
    after the purge or between the removal and the purge, which keeps it: the new
    document carries another id than the `purged` record names. Written after the purge,
    its head is committed after the record entered that state; written before it, its
    head is committed earlier and ClickHouse holds its row. The reconcile of a Postgres
    restore, with `--apply`, leaves its head, its content key and the org's document
    count, the hold of a ClickHouse restore does not leave it out, and it reads with its
    text. Fails when the record is matched by its address alone, or by its address and
    the time it entered `purged`.

    In the third arm the document written after the purge has a delivery ClickHouse has
    not taken: its head is owed and held, and ClickHouse holds no row of the address. The
    commit time of the head, after the record entered `purged`, is all that tells it from
    the head of the purged document, and the reconcile leaves its head, its delivery, its
    content key and the count. Fails when a head at the address of a `purged` record is
    matched whatever its commit time.

    In the fourth arm the document written between the removal and the purge has a
    delivery ClickHouse has not taken: its head was committed before the record entered
    `purged` and ClickHouse holds no row of the address. Its version, above the version
    of the head the removal read, which the record holds, is all that tells it from an
    earlier text of the purged document, and the reconcile leaves its head, its
    delivery, its content key and the count and prints no line for it. Fails when a head
    above the version a record holds is matched by its commit time."""
    from server.knowledge.app import restore_reconcile
    from server.knowledge.store import pg_documents
    from tests.integration.test_erasure_legal_holds import _admin, _rows

    org, tag = unique_org("restorepgagain"), uuid.uuid4().hex[:6]
    ns, uri = f"rr-{tag}", f"doc://again-{tag}.md"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    first = api.ok("knowledge.get", source_uri=uri)["doc_id"]
    if written_again in ("before the purge", _BEFORE_NOT_TAKEN):
        await _purged(org, ns, uri, tag, then=lambda: api.add(uri))
        point = datetime.now(UTC)
    else:
        await _purged(org, ns, uri, tag)
        assert await _head_and_count(org, ns, uri) == (None, 0)
        point = datetime.now(UTC)
        api.add(uri)
    written = api.ok("knowledge.get", source_uri=uri)
    assert written["found"] and written["doc_id"] != first
    not_taken = written_again in (_NOT_TAKEN, _BEFORE_NOT_TAKEN)
    if not_taken:
        # The delivery of the second document as ClickHouse has not taken it: owed and
        # held, and no row of the address in ClickHouse.
        assert await pg_documents.hold_heads([(org, ns, uri)]) == 1
        ch_client.command(
            "DELETE FROM loom.documents WHERE org = {o:String} AND namespace = {n:String} "
            "AND source_uri = {u:String}",
            parameters={"o": org, "n": ns, "u": uri},
        )
        assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    before = await _head_and_count(org, ns, uri)
    held = await _source_rows(org, ns, uri)
    assert before[0] is not None and before[1] == 1 and held["content_keys"] == 1
    if not_taken:
        assert held["knowledge_deliveries"] >= 1

    capsys.readouterr()
    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    assert _by_time_line(org, ns, uri) not in capsys.readouterr().out.splitlines()
    assert await _head_and_count(org, ns, uri) == before
    assert await _source_rows(org, ns, uri) == held
    assert await restore_reconcile.purged_heads(stores, [(org, ns, uri)]) == set()
    if not_taken:
        return  # ClickHouse holds no row of the address to read
    got = api.ok("knowledge.get", source_uri=uri)
    assert got["found"] and got["content"] == written["content"]


async def _holds_no_version(org: str, ns: str) -> None:
    """The namespace's one `purged` record written again with no version of the head its
    removal read, as a record a build without the column wrote."""
    from server.knowledge.app import document_removals
    from server.knowledge.store import document_removals as removal_store

    (record,) = await document_removals.removals_where(org, ns, state="purged", limit=10)
    key = (record.address_sha256, record.removal_id)
    row = (await removal_store.stored(org, ns, [key]))[key]
    assert int(row["removed_version"]) > 0
    await removal_store.insert([removal_store.rewritten(row, removed_version=0)])
    row = (await removal_store.stored(org, ns, [key]))[key]
    assert (row["state"], int(row["removed_version"])) == ("purged", 0)


async def test_the_postgres_reconcile_deletes_the_head_written_before_the_purge_of_a_record_that_holds_no_version(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A document written at an address after the privacy removal of the document there
    and before its purge, with a delivery ClickHouse has not taken, at the address of a
    `purged` record that holds no version of the head its removal read: its head carries
    another id than the record names, it was committed before the record
    entered that state, and ClickHouse holds no row of the address. The reconcile of a
    Postgres restore matches it by its commit time alone and names it on a line of its
    own. Without `--apply` it leaves the head, the delivery, the source's content key
    and the org's document count; with `--apply` it deletes the head, the delivery and
    the key, takes the document from the count and prints the same line. Fails when a
    record that holds no version is skipped, or judged by a version."""
    from server.knowledge.store import pg_documents
    from tests.integration.test_erasure_legal_holds import _admin, _rows

    org, tag = unique_org("restorepgbetween"), uuid.uuid4().hex[:6]
    ns, uri = f"rr-{tag}", "doc://made-up/one"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    first = api.ok("knowledge.get", source_uri=uri)["doc_id"]
    await _purged(org, ns, uri, tag, then=lambda: api.add(uri))
    await _holds_no_version(org, ns)
    point = datetime.now(UTC)
    written = api.ok("knowledge.get", source_uri=uri)
    assert written["found"] and written["doc_id"] != first
    # The delivery of the second document as ClickHouse has not taken it: owed and held,
    # and no row of the address in ClickHouse.
    assert await pg_documents.hold_heads([(org, ns, uri)]) == 1
    ch_client.command(
        "DELETE FROM loom.documents WHERE org = {o:String} AND namespace = {n:String} "
        "AND source_uri = {u:String}",
        parameters={"o": org, "n": ns, "u": uri},
    )
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    before = await _head_and_count(org, ns, uri)
    held = await _source_rows(org, ns, uri)
    assert before[0] is not None and before[1] == 1
    assert held["knowledge_deliveries"] >= 1 and held["content_keys"] == 1
    line = _by_time_line(org, ns, uri)

    capsys.readouterr()
    assert await reconciled_live("postgres", point, apply=False, ch=stores) == 0
    said = capsys.readouterr().out
    assert _purged_heads_said(said, "to delete") >= 1 and line in said.splitlines()
    assert await _head_and_count(org, ns, uri) == before
    assert await _source_rows(org, ns, uri) == held

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    said = capsys.readouterr().out
    assert _purged_heads_said(said, "deleted") >= 1 and line in said.splitlines()
    assert await _head_and_count(org, ns, uri) == (None, 0)
    assert await _source_rows(org, ns, uri) == {
        "knowledge_heads": 0,
        "knowledge_deliveries": 0,
        "content_keys": 0,
    }


async def test_the_clickhouse_reconcile_publishes_a_document_written_between_a_removal_and_its_purge(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A document written at an address after the privacy removal of the document there
    and before its purge, and ClickHouse restored to a point before that write: it holds
    no row of the address. The head carries another id than the `purged` record names
    and was committed before the record entered that state, above the version of the
    head the removal read. The reconcile of a ClickHouse restore holds the head and
    publishes it: ClickHouse holds its row, a read answers its text, and a write of the
    address commits. Fails when a hold leaves the head out, or the publication parks its
    delivery, by the time the record entered `purged`."""
    from tests.integration.test_erasure_legal_holds import _admin, _rows

    org, tag = unique_org("restorechbetween"), uuid.uuid4().hex[:6]
    ns, uri = f"rr-{tag}", "doc://made-up/one"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    api.add(uri)
    first = api.ok("knowledge.get", source_uri=uri)["doc_id"]
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the write below, at a second's grain
    await _purged(org, ns, uri, tag, then=lambda: api.add(uri))
    written = api.ok("knowledge.get", source_uri=uri)
    assert written["found"] and written["content"] and written["doc_id"] != first
    before = await _head_and_count(org, ns, uri)
    ch_client.command(
        "DELETE FROM loom.documents WHERE org = {o:String} AND namespace = {n:String} "
        "AND source_uri = {u:String}",
        parameters={"o": org, "n": ns, "u": uri},
    )
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _rows(ch_client, "loom.documents", org, ns, uri) >= 1
    assert all(settled for settled, _, _ in await _deliveries(org, ns, uri))
    got = api.ok("knowledge.get", source_uri=uri)
    assert got["found"] and got["content"] == written["content"]
    assert await _head_and_count(org, ns, uri) == before
    text = "A later text of it.\n\nIt names another owner."
    assert api.ok("knowledge.upsert", source_uri=uri, title=uri, content=text)["written"]
    assert api.ok("knowledge.get", source_uri=uri)["content"] != written["content"]


async def test_the_postgres_reconcile_deletes_the_head_of_an_earlier_text_under_a_newer_clickhouse_row(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A document whose text was written again after the point Postgres is restored to,
    then removed for privacy and purged, and a document written at its address after the
    purge. The head the restore brings back carries the id of the earlier text, another
    id than the `purged` record names, at a version below the one the record holds, and
    ClickHouse holds the later document's row above it. The dry run counts that head
    among the heads of purged documents to delete and not among the heads to move onto
    ClickHouse's row: each count of every org is read before the restore brings the head
    back and after. With `--apply` the reconcile deletes that head with its deliveries,
    takes it from the org's document count and names it on no line; a read answers the
    text written last. Fails when a head at or below the version a record holds is kept
    because ClickHouse holds a newer row, or when the dry run counts a head the
    purged-heads step deletes as one to move."""
    last = "A document written at the address after the purge."
    dry_runs: list[str] = []

    async def dry_run(point: datetime) -> None:
        capsys.readouterr()
        assert await reconciled_live("postgres", point, apply=False, ch=stores) == 0
        dry_runs.append(capsys.readouterr().out)

    api, org, ns, uri, point, _ = await _purged_then_restored(
        control_plane_url,
        mint_test_token,
        ch_client,
        "restorepgearlier",
        text_written_again=True,
        written_since_the_purge=last,
        before_the_restore=dry_run,
    )
    held = await _source_rows(org, ns, uri)
    assert held["knowledge_heads"] == 1
    await dry_run(point)
    before, restored = dry_runs
    assert _heads_to_move_said(restored) == _heads_to_move_said(before)
    purged_before = _purged_heads_said(before, "to delete")
    assert _purged_heads_said(restored, "to delete") == purged_before + 1
    assert await _source_rows(org, ns, uri) == held

    capsys.readouterr()
    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    said = capsys.readouterr().out
    assert _purged_heads_said(said, "deleted") >= 1
    assert _by_time_line(org, ns, uri) not in said.splitlines()
    left = await _source_rows(org, ns, uri)
    assert (left["knowledge_heads"], left["knowledge_deliveries"]) == (0, 0)
    assert await _head_and_count(org, ns, uri) == (None, 0)
    got = api.ok("knowledge.get", source_uri=uri)
    assert got["found"] and got["content"] == last


async def _owed_and_due(org: str, ns: str, *uris: str) -> None:
    """A due delivery of the head of each address, under a lease that ran out. A delivery
    of the head's version keeps its own row; a new one carries the head's row with the
    text of that version's newest published copy, as a hold builds it
    (`pg_documents._hold`), or the head's row alone, which holds no text, where that
    version has no copy."""
    from server.core import pg
    from server.knowledge.domain.document_heads import TEXT_KEYS

    await pg.execute(
        "INSERT INTO loom.knowledge_deliveries AS d (org, namespace, source_uri, version, "
        "user_id, row, targets, lease_until) "
        "SELECT h.org, h.namespace, h.source_uri, h.version, h.user_id, "
        "COALESCE(c.row || (h.row - $4::text[]), h.row), 1, now() "
        "FROM loom.knowledge_heads h "
        "LEFT JOIN LATERAL (SELECT c.row FROM loom.knowledge_published c "
        "WHERE (c.org, c.namespace, c.source_uri, c.version) "
        "= (h.org, h.namespace, h.source_uri, h.version) AND c.published_at >= h.committed_at "
        "ORDER BY c.published_at DESC LIMIT 1) c ON true "
        "WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = ANY($3) "
        "ON CONFLICT (org, namespace, source_uri, version) DO UPDATE SET "
        "settled = false, attempts = 0, lease_until = now(), last_error = ''",
        org,
        ns,
        list(uris),
        list(TEXT_KEYS),
    )


async def _numbered_now(org: str, ns: str, uri: str) -> None:
    """The head of the address at a version drawn from the clock now, as a write of this
    moment numbers one; the row keeps its document id."""
    from server.core import pg

    await pg.execute(
        "UPDATE loom.knowledge_heads h SET version = c.ns, "
        "row = jsonb_set(h.row, '{version}', to_jsonb(c.ns)) "
        "FROM (SELECT (extract(epoch FROM clock_timestamp()) * 1e9)::bigint AS ns) c "
        "WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = $3",
        org,
        ns,
        uri,
    )


async def _deliveries(org: str, ns: str, uri: str) -> list[tuple[bool, bool, str]]:
    """The deliveries of the address: (settled, parked, last_error) of each."""
    from server.core import pg

    rows = await pg.fetch(
        "SELECT settled, lease_until = 'infinity' AS parked, last_error "
        "FROM loom.knowledge_deliveries WHERE org = $1 AND namespace = $2 AND source_uri = $3",
        org,
        ns,
        uri,
    )
    return [(bool(r["settled"]), bool(r["parked"]), str(r["last_error"])) for r in rows]


_THE_PASS, _THE_RECONCILE = "the delivery pass", "the reconcile of a ClickHouse restore"
# The head whose delivery is due, by what its row carries.
_NAMED, _EARLIER_TEXT = "the id the record names", "the id of an earlier text"
_NAMED_SINCE = "the id the record names, at a version since the purge"


@pytest.mark.parametrize("publisher", [_THE_PASS, _THE_RECONCILE])
@pytest.mark.parametrize("head", [_NAMED, _EARLIER_TEXT, _NAMED_SINCE])
async def test_a_publication_parks_the_delivery_of_a_document_whose_removal_reads_purged(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    head: str,
    publisher: str,
) -> None:
    """A due delivery of the head of a document whose privacy removal record reads
    `purged`, beside a due delivery of a live document of the namespace. The head
    carries the id the record names or the id of an earlier text, at a version older
    than the moment the record entered the state; or it carries the id the record names
    at a version drawn after that moment, which the id alone tells. The delivery pass,
    and the publication of a ClickHouse restore's reconcile, publish the live document
    and send nothing of the other: ClickHouse holds no row at its address, and its
    delivery is parked with the text an operator reads. The reconcile of a Postgres
    restore, with `--apply`, then deletes that head and delivery, and the live document
    reads as written. Fails when a publication does not park that delivery with that
    text; the delivery holds no text, so no row of it can reach ClickHouse."""
    from server.core import pg
    from server.knowledge.app import pg_delivery
    from server.knowledge.store import pg_documents
    from tests.integration.test_erasure_legal_holds import _rows

    api, org, ns, uri, point, _ = await _purged_then_restored(
        control_plane_url,
        mint_test_token,
        ch_client,
        "restorepurgedowed",
        text_written_again=head == _EARLIER_TEXT,
    )
    if head == _NAMED_SINCE:
        await _numbered_now(org, ns, uri)
    live = "doc://made-up/two"
    api.add(live)
    written = api.ok("knowledge.get", source_uri=live)
    assert written["found"]
    ch_client.command(
        "DELETE FROM loom.documents WHERE org = {o:String} AND namespace = {n:String} "
        "AND source_uri = {u:String}",
        parameters={"o": org, "n": ns, "u": live},
    )
    assert _rows(ch_client, "loom.documents", org, ns, live) == 0
    await _owed_and_due(org, ns, uri, live)

    if publisher == _THE_RECONCILE:
        rc = await _reconcile_clickhouse(point, stores, org)
        assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"

    async def none_due() -> bool:
        """No delivery of the org is left to claim: each is settled or parked."""
        if publisher == _THE_PASS:
            await pg_delivery.publish_due(100)
        left = await pg.fetchval(
            "SELECT count(*) FROM loom.knowledge_deliveries WHERE org = $1 AND NOT settled "
            "AND lease_until <> 'infinity'",
            org,
        )
        return int(left) == 0

    await eventually(none_due, max_wait=30, description="the org's due deliveries taken")
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    assert await _deliveries(org, ns, uri) == [(False, True, pg_documents.PURGED_NOT_PUBLISHED)]
    assert _rows(ch_client, "loom.documents", org, ns, live) >= 1
    assert all(settled for settled, _, _ in await _deliveries(org, ns, live))

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    held = await _source_rows(org, ns, uri)
    assert (held["knowledge_heads"], held["knowledge_deliveries"]) == (0, 0)
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    got = api.ok("knowledge.get", source_uri=live)
    assert got["found"] and got["content"] == written["content"]


@pytest.mark.parametrize("head", [_NAMED, _EARLIER_TEXT])
async def test_a_read_serves_no_owed_head_of_a_document_whose_removal_reads_purged(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    head: str,
) -> None:
    """The head of a document whose privacy removal record reads `purged`, still owed to
    ClickHouse, which holds no row of its address, beside a live document of the
    namespace. The head carries the id the record names or the id of an earlier text,
    and its delivery holds its text. `knowledge.get` of the address answers no document,
    a metadata edit 404, and a delete, a delete of both addresses and a text write 409;
    a delete or a text write that names a revision answers `conflict`. After each,
    ClickHouse holds no row of the address, Postgres holds the head, its delivery, its
    content key and the org's document count as they were, and the live document reads
    as written. The reconcile of a Postgres restore, with `--apply`, then deletes the
    head and its delivery, and a text write of the address is stored. Fails when a read
    serves the head, or a request stores a row built from it."""
    from tests.integration.test_erasure_legal_holds import _rows

    api, org, ns, uri, point, _ = await _purged_then_restored(
        control_plane_url,
        mint_test_token,
        ch_client,
        "restorepurgedread",
        text_written_again=head == _EARLIER_TEXT,
        published_copies=True,
    )
    live = "doc://made-up/two"
    api.add(live)
    written = api.ok("knowledge.get", source_uri=live)
    assert written["found"]
    await _owed_and_due(org, ns, uri)
    before = await _head_and_count(org, ns, uri)
    held = await _source_rows(org, ns, uri)
    assert before[0] is not None and before[1] == 2
    assert (held["knowledge_heads"], held["knowledge_deliveries"]) == (1, 1)
    (delivery,) = await _deliveries(org, ns, uri)
    assert not delivery[0]  # owed: due, or parked by a publication

    text = {"source_uri": uri, "title": uri, "content": "A text written over it."}
    revision = int(before[0][1])
    # Each call, and the fields of its answer the case reads.
    calls: list[tuple[str, dict[str, Any], tuple[str, ...]]] = [
        ("knowledge.get", {"source_uri": uri}, ("found",)),
        ("knowledge.update_metadata", {"source_uri": uri, "description": "edited"}, ()),
        ("knowledge.delete", {"source_uri": uri}, ()),
        (
            "knowledge.delete",
            {"source_uri": uri, "expected_revision": revision},
            ("outcome", "deleted"),
        ),
        ("knowledge.bulk_delete", {"source_uris": [uri, live]}, ()),
        ("knowledge.upsert", text, ()),
        ("knowledge.upsert", {**text, "expected_revision": 0}, ("outcome", "written")),
    ]
    answered = []
    for op, body, fields in calls:
        got = api.call(op, **body)
        answered.append(
            (
                op,
                got.status_code,
                {f: got.json().get(f) for f in fields},
                _rows(ch_client, "loom.documents", org, ns, uri),
                await _head_and_count(org, ns, uri) == before,
                await _source_rows(org, ns, uri) == held,
                api.live(live),
            )
        )
    # No row of the address in ClickHouse; the head, the count, the delivery and the
    # key as they were; the document beside it live.
    unchanged = (0, True, True, True)
    assert answered == [
        ("knowledge.get", 200, {"found": False}, *unchanged),
        ("knowledge.update_metadata", 404, {}, *unchanged),
        ("knowledge.delete", 409, {}, *unchanged),
        ("knowledge.delete", 200, {"outcome": "conflict", "deleted": False}, *unchanged),
        ("knowledge.bulk_delete", 409, {}, *unchanged),
        ("knowledge.upsert", 409, {}, *unchanged),
        ("knowledge.upsert", 200, {"outcome": "conflict", "written": False}, *unchanged),
    ]
    assert _rows(ch_client, "loom.document_removals", org, ns, live) == 0
    got = api.ok("knowledge.get", source_uri=live)
    assert got["found"] and got["content"] == written["content"]

    assert await reconciled_live("postgres", point, apply=True, ch=stores) == 0
    left = await _source_rows(org, ns, uri)
    assert (left["knowledge_heads"], left["knowledge_deliveries"]) == (0, 0)
    assert api.ok("knowledge.upsert", **text)["written"]
    got = api.ok("knowledge.get", source_uri=uri)
    assert got["found"] and got["content"] == text["content"]


_THE_RETRY = "the retry statement of the Postgres page"


@pytest.mark.parametrize("made_due_by", [_THE_RETRY, _THE_RECONCILE])
@pytest.mark.parametrize("head", [_NAMED, _EARLIER_TEXT])
async def test_a_delivery_parked_for_a_purged_removal_stays_parked_once_its_record_is_deleted(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    head: str,
    made_due_by: str,
) -> None:
    """A delivery a publication parked for a `purged` privacy removal record, whose head
    carries the id the record names or the id of an earlier text, with no removal record
    left at its address. The retry statement of the Postgres page makes it due and a
    delivery pass claims it, or the reconcile of a ClickHouse restore runs its holds and
    its publication over it: the delivery is parked with the text an operator reads, by
    what its own row carries, and ClickHouse holds no row at its address. Fails when a
    publication does not park the delivery with that text; the delivery holds no text,
    so no row of it can reach ClickHouse."""
    from server.core import pg
    from server.knowledge.app import document_removals as removal_ops
    from server.knowledge.app import pg_delivery
    from server.knowledge.app.removal_audit import address_sha256
    from server.knowledge.store import document_removals, pg_documents
    from tests.integration.test_erasure_legal_holds import _rows

    _, org, ns, uri, point, _ = await _purged_then_restored(
        control_plane_url,
        mint_test_token,
        ch_client,
        "restoreparkedkept",
        text_written_again=head == _EARLIER_TEXT,
    )
    await _owed_and_due(org, ns, uri)

    async def none_due() -> bool:
        """No delivery of the org is left to claim: each is settled or parked."""
        await pg_delivery.publish_due(100)
        left = await pg.fetchval(
            "SELECT count(*) FROM loom.knowledge_deliveries WHERE org = $1 AND NOT settled "
            "AND lease_until <> 'infinity'",
            org,
        )
        return int(left) == 0

    await eventually(none_due, max_wait=30, description="the org's due deliveries taken")
    parked = [(False, True, pg_documents.PURGED_NOT_PUBLISHED)]
    assert await _deliveries(org, ns, uri) == parked

    records = await removal_ops.removals_where(org, ns, state="purged", limit=10)
    keys = [(r.address_sha256, r.removal_id) for r in records]
    assert keys
    cut = datetime.now(UTC) + timedelta(minutes=1)
    assert await document_removals.delete_finished(org, ns, keys, cut=cut) == len(keys)

    async def no_record() -> bool:
        return not await document_removals.purges([(org, ns, address_sha256(uri))])

    # The delete is not waited for.
    await eventually(no_record, max_wait=30, description="the address's records deleted")

    if made_due_by == _THE_RECONCILE:
        rc = await _reconcile_clickhouse(point, stores, org)
        assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    else:
        await pg.execute(
            "UPDATE loom.knowledge_deliveries SET attempts = 0, lease_until = now() "
            "WHERE org = $1 AND namespace = $2 AND source_uri = $3",
            org,
            ns,
            uri,
        )
    await eventually(none_due, max_wait=30, description="the org's due deliveries taken")
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    assert await _deliveries(org, ns, uri) == parked


def _bucket(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A document bucket for this process alone, where the reconcile runs: the server
    under test keeps its originals in ClickHouse, whose bytes rows a ClickHouse restore
    puts back, and what this process stores from here on is an object of the bucket, a
    Postgres catalog row and a Postgres upload record, none of which that restore
    touches."""
    from server.core import object_store
    from server.settings import settings
    from tests.unit.s3_fake import BUCKET, FakeS3

    fake = FakeS3()
    monkeypatch.setattr(object_store, "_client", lambda: fake)
    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "document_s3_bucket", BUCKET)
    monkeypatch.setattr(settings, "document_s3_prefix", "loom/originals")
    return fake


async def _uploaded_first(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, prefix: str
) -> tuple[Any, str, str, dict[str, Any]]:
    """(admin, user, address, backup): a namespace where the end user uploaded one
    document through the server, with an original of its own (`_bytes_of`), and the
    backup of the org's ClickHouse rows taken once the document was in."""
    from tests.integration.test_erasure_legal_holds import _admin, _bytes_of, _sha, _uploader

    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, user, first = f"rc-{tag}", f"u-{tag}", f"doc://first-{tag}.md"
    _uploader(control_plane_url, mint_test_token, org, ns, user).add(
        first, original=_bytes_of(first)
    )
    assert (await _originals(ch_client, org))["bytes"] == {(ns, _sha(_bytes_of(first)))}
    tables = (*_CH_TABLES, *_ch_document_tables(), "document_blobs", "blob_uploads")
    backup = _ch_copy(ch_client, org, tables)
    return _admin(control_plane_url, mint_test_token, org, ns), user, first, backup


async def _stored(org: str, ns: str, data: bytes, ch: Any) -> bytes | None:
    """The bytes the store reads back for the original `data` hashes to."""
    from server.knowledge.store import blobs
    from tests.integration.test_erasure_legal_holds import _sha

    found = await blobs.locate(org, ns, _sha(data), ch=ch)
    return None if found is None else await blobs.read(org, ns, _sha(data), stored=found, ch=ch)


async def test_a_clickhouse_restore_replay_of_a_user_erasure_keeps_the_originals_uploaded_since(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay of a user erasure after a ClickHouse restore erases the user's
    originals in the restored ClickHouse rows alone. The user uploaded twice after the
    erasure completed, other bytes and the bytes of the erased original again: each
    keeps its object, its Postgres catalog row and its upload record, and reads back
    whole. The restored bytes row and document of the erased upload are deleted."""
    from server.knowledge.store import blobs
    from tests.integration.test_erasure_legal_holds import _bytes_of, _rows, _sha

    api, user, uri, backup = await _uploaded_first(
        control_plane_url, mint_test_token, ch_client, "restorechorig"
    )
    org, ns, first = api.org, api.ns, _bytes_of(uri)
    original = (ns, _sha(first))
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the erasure, at a second's grain
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    assert await _originals(ch_client, org) == dict.fromkeys(
        ("bytes", "catalog", "records", "stamped"), set()
    )

    bucket = _bucket(monkeypatch)
    other = f"Bytes the user uploaded after the erasure of {user}".encode()
    for data in (other, first):
        await blobs.put(org, ns, data, uploader=user, ch=stores)
    since = {(ns, _sha(other)), original}
    objects = bucket.keys()
    assert len(objects) == 2

    _ch_put_back(ch_client, org, backup)
    assert (await _originals(ch_client, org))["bytes"] == {original}  # the bytes row came back

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert bucket.keys() == objects
    assert await _originals(ch_client, org) == {
        "bytes": set(),
        "catalog": since,
        "records": {(user, *pair) for pair in since},
        "stamped": set(),
    }
    assert _rows(ch_client, "loom.documents", org, ns, uri) == 0
    for data in (other, first):
        assert await _stored(org, ns, data, stores) == data


async def test_a_clickhouse_restore_replay_of_a_namespace_erasure_keeps_the_object_uploaded_since(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay of a namespace erasure after a ClickHouse restore deletes the
    namespace's restored bytes rows and no object of the bucket: an original uploaded
    into the namespace after the erasure completed keeps its object, its Postgres
    catalog row and its upload record, and reads back whole."""
    from server.knowledge.store import blobs
    from tests.integration.test_erasure_legal_holds import _bytes_of, _sha

    api, user, uri, backup = await _uploaded_first(
        control_plane_url, mint_test_token, ch_client, "restorechnsorig"
    )
    org, ns = api.org, api.ns
    original = (ns, _sha(_bytes_of(uri)))
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the erasure, at a second's grain
    out = api.ok("erasure.request", scope_type="namespace", scope_value=ns, requester="drill")
    assert out["status"] == "completed", out

    bucket = _bucket(monkeypatch)
    other = f"Bytes uploaded into {ns} after its erasure".encode()
    await blobs.put(org, ns, other, uploader=user, ch=stores)
    objects = bucket.keys()
    assert len(objects) == 1

    _ch_put_back(ch_client, org, backup)
    assert (await _originals(ch_client, org))["bytes"] == {original}  # the bytes row came back

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert bucket.keys() == objects
    assert await _originals(ch_client, org) == {
        "bytes": set(),
        "catalog": {(ns, _sha(other))},
        "records": {(user, ns, _sha(other))},
        "stamped": set(),
    }
    assert await _stored(org, ns, other, stores) == other


def _holds(api: Any) -> dict[str, tuple[str, list[str]]]:
    """The namespace's holds, released ones too: hold id -> (state, its targets)."""
    listed = api.ok("knowledge.legal_hold.list", include_released=True)
    return {h["hold_id"]: (h["state"], [t["value"] for t in h["targets"]]) for h in listed["holds"]}


def _hold_versions(ch_sync: Any, org: str) -> set[tuple[Any, ...]]:
    """Every stored version of the org's holds in ClickHouse: (hold number, state, version)."""
    return _ch_rows(
        ch_sync, "SELECT hold_no, state, version FROM loom.legal_holds WHERE org = {o:String}", org
    )


async def _hold_lines(
    restored: str, point: datetime, *, apply: bool, ch: Any, ch_sync: Any, org: str
) -> set[str]:
    """What a reconcile prints about the holds of `org`, each line stripped. The reconcile
    acts on every org of the database, so its totals count other tests' holds."""
    from server.cli import restore as cli_restore

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        if restored == "postgres":
            rc = await reconciled_live(restored, point, apply=apply, ch=ch)
        else:
            rc = await cli_restore.reconcile(restored, point, apply=apply, ch=ch, steps=[])
    sys.stdout.write(out.getvalue())
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_sync)}"
    return {
        line.strip()
        for line in out.getvalue().splitlines()
        if "legal hold H-" in line and f"org {org}," in line
    }


async def _placed_before_and_after(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, prefix: str
) -> tuple[Any, str, str, str, datetime, dict[str, Any]]:
    """(admin, user, a, b, point, backup): the user's documents `a` and `b`. Hold H-1 on
    `a` is placed before the point; after it hold H-2 is placed on `b` and H-1 released.
    The backup holds the org's ClickHouse rows at the point."""
    from tests.integration.test_erasure_legal_holds import _admin, _Api, _place, _release

    org, tag = unique_org(prefix), uuid.uuid4().hex[:6]
    ns, user = f"rr-{tag}", f"u-{tag}@acme.com"
    a, b = f"doc://a-{tag}.md", f"doc://b-{tag}.md"
    writer = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject=user,
        read_user_id=user,
        is_service_account=False,
    )
    author = _Api(control_plane_url, writer, org, ns)
    author.add(a)
    author.add(b)
    api = _admin(control_plane_url, mint_test_token, org, ns)
    assert _place(api, a) == "H-1"
    backup = _ch_copy(ch_client, org, (*_CH_TABLES, *_ch_document_tables()))
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before everything below, at a second's grain
    assert _place(api, b) == "H-2"
    assert _release(api, "H-1")["released"] is True
    return api, user, a, b, point, backup


async def test_a_clickhouse_restore_gets_the_holds_written_since_from_their_record(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """After a ClickHouse restore the reconcile writes into ClickHouse the recorded row of
    each hold ClickHouse lacks or holds at an older version, every field as recorded: the
    hold placed after the point is active with its target and the one released after it
    is released, so a delete of the first's document is refused and of the second's runs.
    The dry run names both holds and writes nothing, and the record is not written."""
    from tests.integration.test_erasure_legal_holds import hold_rows, recorded_holds

    api, _user, a, b, point, backup = await _placed_before_and_after(
        control_plane_url, mint_test_token, ch_client, "restorechholds"
    )
    org = api.org
    in_force = {"H-2": ("active", [b]), "H-1": ("released", [a])}
    assert _holds(api) == in_force
    record = await recorded_holds(org)
    assert record == hold_rows(ch_client, org) and len(record) == 2

    _ch_put_back(ch_client, org, backup)
    restored = _hold_versions(ch_client, org)
    assert {(no, state) for no, state, _ in restored} == {(1, "active")}

    lines = await _hold_lines(
        "clickhouse", point, apply=False, ch=stores, ch_sync=ch_client, org=org
    )
    assert lines == {
        f"legal hold H-2: org {org}, namespace {api.ns}, active, ClickHouse lacks",
        f"legal hold H-1: org {org}, namespace {api.ns}, released, released since",
    }
    assert _hold_versions(ch_client, org) == restored  # a dry run writes nothing

    lines = await _hold_lines(
        "clickhouse", point, apply=True, ch=stores, ch_sync=ch_client, org=org
    )
    assert len(lines) == 2, lines
    assert _holds(api) == in_force
    # ClickHouse holds every field of each hold as recorded, and the record is not written.
    assert hold_rows(ch_client, org) == record
    assert await recorded_holds(org) == record
    refused = api.call("knowledge.delete", source_uri=b)
    assert refused.status_code == 423, refused.text[:400]
    assert refused.json()["detail"]["hold_ids"] == ["H-2"]
    assert api.ok("knowledge.delete", source_uri=a)["deleted"] is True
    # A second run finds ClickHouse level with the record.
    assert (
        await _hold_lines("clickhouse", point, apply=False, ch=stores, ch_sync=ch_client, org=org)
        == set()
    )


async def test_a_clickhouse_restore_replay_runs_beside_the_holds_written_since(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """The replay of a user erasure after a ClickHouse restore runs beside the holds as
    their record holds them: it keeps the user's document under the hold placed after the
    point, with its wait row, and erases the one whose hold was released after the
    point."""
    from tests.integration.test_erasure_legal_holds import _rows

    api, user, a, b, point, backup = await _placed_before_and_after(
        control_plane_url, mint_test_token, ch_client, "restorechreplay"
    )
    org, ns = api.org, api.ns
    out = api.ok("erasure.request", scope_type="user_id", scope_value=user, requester="drill")
    assert out["status"] == "completed", out
    assert _waits(ch_client, org) == {(b, "waiting")}
    assert _rows(ch_client, "loom.documents", org, ns, a) == 0

    _ch_put_back(ch_client, org, backup)
    assert _rows(ch_client, "loom.documents", org, ns, a) > 0  # the document came back
    assert _waits(ch_client, org) == set()

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _rows(ch_client, "loom.chunks", org, ns, b) > 0
    assert _rows(ch_client, "loom.documents", org, ns, a) == 0
    assert _waits(ch_client, org) == {(b, "waiting")}
    status = api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert status["held_skipped"] == 1
    assert [w["hold_id"] for w in status["waiting_on_holds"]] == ["H-2"]


async def _held_document(ch_sync: Any, case: Any) -> dict[str, Any]:
    """What the stores hold of the document the hold of `case` (`_HeldAndFree`) kept: its
    head in Postgres, whether ClickHouse stores rows and chunks at its address, the rows
    stored at the other document's address, where the org's originals are, and the
    org's wait rows."""
    from server.core import pg
    from tests.integration.test_erasure_legal_holds import _rows

    org, ns = case.org, case.ns
    head = await pg.fetchval(
        "SELECT count(*) FROM loom.knowledge_heads WHERE org = $1 AND source_uri = $2",
        org,
        case.held,
    )
    return {
        "head": int(head),
        "documents": _rows(ch_sync, "loom.documents", org, ns, case.held) > 0,
        "chunks": _rows(ch_sync, "loom.chunks", org, ns, case.held) > 0,
        "free": _rows(ch_sync, "loom.documents", org, ns, case.free),
        "originals": await _originals(ch_sync, org),
        "waits": _waits(ch_sync, org),
    }


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
async def test_a_clickhouse_restore_replay_keeps_and_records_the_documents_its_erasure_covered(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any, scope_type: str
) -> None:
    """An erasure, a user's or a namespace's, completes beside a hold that keeps one
    document, and the hold is released. After a ClickHouse restore to a point before the
    erasure, the replay reads the head Postgres holds of that document as one its
    erasure covered, with no hold active: it keeps the document's restored rows, chunks
    and original, erases the scope's other document again, and writes the document's
    `waiting` row, which `erasure.status` lists under no hold. The originals sweep takes
    nothing of the namespace. One pass of the release leg then erases the head, the
    rows, the original, its catalog row and its upload record together and writes the
    row `done`, and a second reconcile changes nothing."""
    from server.knowledge.workers import blob_gc
    from tests.integration.test_erasure_legal_holds import _HeldAndFree, _leg, _release, _rows

    case = _HeldAndFree(control_plane_url, mint_test_token, "restorechcovered")
    org, ns = case.org, case.ns
    tables = (*_CH_TABLES, *_ch_document_tables(), "document_blobs", "blob_uploads")
    backup = _ch_copy(ch_client, org, tables)
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the erasure, at a second's grain
    out = case.erase(scope_type, case.user if scope_type == "user_id" else ns)
    assert _waits(ch_client, org) == {(case.held, "waiting")}
    assert _release(case.api, "H-1")["released"] is True  # and no pass of the release leg

    _ch_put_back(ch_client, org, backup)
    assert _waits(ch_client, org) == set()  # the restored copy holds no wait row
    assert _rows(ch_client, "loom.documents", org, ns, case.free) > 0  # the document came back

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _waits(ch_client, org) == {(case.held, "waiting")}
    kept = {
        "head": 1,
        "documents": True,
        "chunks": True,
        "free": 0,
        "originals": {
            "bytes": {case.kept},
            "catalog": {case.kept},
            "records": {(case.user, *case.kept)},
            "stamped": set(),
        },
        "waits": {(case.held, "waiting")},
    }
    assert await _held_document(ch_client, case) == kept
    status = case.api.ok("erasure.status", erasure_id=out["erasure_id"])
    assert status["held_skipped"] == 1
    assert [w["hold_id"] for w in status["waiting_on_holds"]] == [None]
    assert await blob_gc.sweep_namespace(org, ns, 0) == 0

    assert await _leg(org, ns) == 1
    await stores.connect()  # `_leg` left this process's stores closed
    gone = {
        "head": 0,
        "documents": False,
        "chunks": False,
        "free": 0,
        "originals": dict.fromkeys(("bytes", "catalog", "records", "stamped"), set()),
        "waits": {(case.held, "done")},
    }
    assert await _held_document(ch_client, case) == gone
    # A second run finds the erasure completed and runs nothing.
    assert await _reconcile_clickhouse(point, stores, org) == 0
    assert await _held_document(ch_client, case) == gone


async def test_a_clickhouse_restore_replay_records_no_document_its_user_wrote_again_since(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A user's erasure completes beside a hold that keeps one of the user's documents.
    A second after the one the erasure completed in the user writes that address again,
    and the hold is released. After a ClickHouse restore the head's text is no older
    than the replay's bound, so the head is none its erasure covered: the replay writes
    no wait row, the reconcile publishes the later version, and a pass of the release
    leg finds nothing to run and leaves it stored."""
    from tests.integration.test_erasure_legal_holds import _HeldAndFree, _leg, _release

    case = _HeldAndFree(control_plane_url, mint_test_token, "restorechrewritten")
    org, ns = case.org, case.ns
    backed_up = _versions(ch_client, org, ns, case.held)
    tables = (*_CH_TABLES, *_ch_document_tables(), "document_blobs", "blob_uploads")
    backup = _ch_copy(ch_client, org, tables)
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the erasure, at a second's grain
    case.erase("user_id", case.user)
    assert _waits(ch_client, org) == {(case.held, "waiting")}
    await asyncio.sleep(1.1)  # the write is in a later second than the completion's
    case.author.ok(
        "knowledge.upsert",
        source_uri=case.held,
        title=case.held,
        content="Notes written after the erasure.\n\nThey name the next launch date.",
    )
    assert _release(case.api, "H-1")["released"] is True

    _ch_put_back(ch_client, org, backup)
    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _waits(ch_client, org) == set()
    written_later = _versions(ch_client, org, ns, case.held)
    assert _newer(written_later, backed_up)  # the reconcile published the later version
    assert await _leg(org, ns) == 0
    assert _newest(_versions(ch_client, org, ns, case.held)) == _newest(written_later)


async def test_a_clickhouse_restore_release_erases_a_covered_document_committed_after_the_restore_point(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """After the restore point a user uploads a new file to an address a hold keeps, the
    user's erasure completes beside the hold, and the hold is released. After the
    ClickHouse restore the replay reads the head as one its erasure covered and writes
    its `waiting` row, and the reconcile publishes the head's version again. The
    restored copy holds no bytes of the later file, whose catalog row and upload record
    are Postgres rows. One pass of the release leg then erases the head, the rows and
    the later file's catalog row and upload record together and writes the row `done`.
    The first file is named by the address's older version alone, so what the stores
    hold of it follows the merges of `loom.documents`, and the case reads none of it."""
    from tests.integration.test_erasure_legal_holds import (
        _HeldAndFree,
        _leg,
        _release,
        _sha,
        _write_again,
    )

    case = _HeldAndFree(control_plane_url, mint_test_token, "restorechlater")
    org, ns = case.org, case.ns
    backed_up = _versions(ch_client, org, ns, case.held)
    tables = (*_CH_TABLES, *_ch_document_tables(), "document_blobs", "blob_uploads")
    backup = _ch_copy(ch_client, org, tables)
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before the upload, at a second's grain
    later = f"A later file of {case.held}".encode()
    _write_again(case.author, case.held, later)
    uploaded = (ns, _sha(later))
    case.erase("user_id", case.user)
    assert _waits(ch_client, org) == {(case.held, "waiting")}
    assert _release(case.api, "H-1")["released"] is True  # and no pass of the release leg

    _ch_put_back(ch_client, org, backup)
    assert _waits(ch_client, org) == set()  # the restored copy holds no wait row
    assert _versions(ch_client, org, ns, case.held) == backed_up

    rc = await _reconcile_clickhouse(point, stores, org)
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert _waits(ch_client, org) == {(case.held, "waiting")}
    assert _newer(_versions(ch_client, org, ns, case.held), backed_up)  # published again
    kept = await _held_document(ch_client, case)
    assert (kept["head"], kept["documents"], kept["free"]) == (1, True, 0)
    originals = kept["originals"]
    assert uploaded not in originals["bytes"] and originals["stamped"] == set()
    assert uploaded in originals["catalog"]
    assert (case.user, *uploaded) in originals["records"]

    assert await _leg(org, ns) == 1
    await stores.connect()  # `_leg` left this process's stores closed
    gone = await _held_document(ch_client, case)
    assert (gone["head"], gone["documents"], gone["chunks"], gone["free"]) == (0, False, False, 0)
    assert gone["waits"] == {(case.held, "done")}
    assert uploaded not in gone["originals"]["catalog"]
    assert (case.user, *uploaded) not in gone["originals"]["records"]


async def _recorded(org: str) -> set[tuple[Any, ...]]:
    """The org's hold record in Postgres: (hold number, state, version)."""
    from server.core import pg

    rows = await pg.fetch(
        "SELECT hold_no, state, version FROM loom.legal_holds WHERE org = $1", org
    )
    return {(int(r["hold_no"]), str(r["state"]), int(r["version"])) for r in rows}


async def test_a_postgres_restore_gets_the_holds_it_lacks_recorded_from_clickhouse(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a Postgres restore the reconcile records each hold the record lacks or holds
    at an older version, at its ClickHouse version, and writes no ClickHouse row. The walk
    pages inside the namespace, between two of its hold numbers; the dry run names the
    holds and writes nothing."""
    from server.core import boot_copies, pg
    from server.knowledge.store import pg_legal_holds
    from tests.integration.test_erasure_legal_holds import (
        _admin,
        _place,
        _release,
        hold_rows,
        recorded_holds,
    )

    org, tag = unique_org("restorepgholds"), uuid.uuid4().hex[:6]
    ns = f"rp-{tag}"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    uris = [f"doc://{n}-{tag}.md" for n in ("a", "b", "c")]
    for uri in uris:
        api.add(uri)
        _place(api, uri)
    point = datetime.now(UTC)
    assert _release(api, "H-2")["released"] is True
    stored = _hold_versions(ch_client, org)
    newest = {
        (no, state, version)
        for no, state, version in stored
        if version == max(v for n, _, v in stored if n == no)
    }
    assert await _recorded(org) == newest
    assert {(no, state) for no, state, _ in newest} == {
        (1, "active"),
        (2, "released"),
        (3, "active"),
    }

    # The restore: H-1 as it was, H-2 before its release, H-3 not placed yet.
    older = min(v for n, _, v in stored if n == 2)
    await pg.execute(
        "UPDATE loom.legal_holds SET state = 'active', version = $2 WHERE org = $1 AND hold_no = 2",
        org,
        older,
    )
    await pg.execute("DELETE FROM loom.legal_holds WHERE org = $1 AND hold_no = 3", org)
    restored = await _recorded(org)
    monkeypatch.setattr(boot_copies, "PAGE", 2)

    lines = await _hold_lines("postgres", point, apply=False, ch=stores, ch_sync=ch_client, org=org)
    assert lines == {
        f"legal hold H-2: org {org}, namespace {ns}, released",
        f"legal hold H-3: org {org}, namespace {ns}, active",
    }
    assert await _recorded(org) == restored  # a dry run writes nothing

    lines = await _hold_lines("postgres", point, apply=True, ch=stores, ch_sync=ch_client, org=org)
    assert len(lines) == 2, lines
    assert await _recorded(org) == newest
    assert _hold_versions(ch_client, org) == stored
    # Every field of each hold is recorded as ClickHouse holds it, its targets as a hold
    # write records them.
    level = await recorded_holds(org)
    assert level == hold_rows(ch_client, org)
    assert [row["targets"] for _, row in sorted(level.items())] == [
        [("document", uri, "")] for uri in uris
    ]
    # An older version offered to the record replaces nothing.
    (released,) = await pg_legal_holds.page((org, ns, 1), 1)
    assert released["hold_no"] == 2 and released["state"] == "released"
    assert await pg_legal_holds.record([released | {"state": "active", "version": older}]) == 0
    assert await _recorded(org) == newest
    assert (
        await _hold_lines("postgres", point, apply=False, ch=stores, ch_sync=ch_client, org=org)
        == set()
    )


def _made_up_hold(org: str, ns: str, no: int) -> dict[str, Any]:
    """A whole loom.legal_holds row, as a handler writes it."""
    at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    return {
        "org": org,
        "namespace": ns,
        "hold_no": no,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "state": "active",
        "reason": f"Matter 2026-{no}",
        "targets": [("document", f"doc://held-{no}.md", ""), ("source", "weekly-planning", "id-1")],
        "placed_by": "human:ana@acme.com",
        "placed_at": at,
        "updated_by": "human:ana@acme.com",
        "updated_at": at,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 1_000 + no,
    }


@pytest.mark.parametrize("through", ["the levelling", "the boot step"])
async def test_a_walk_records_each_hold_of_a_namespace_once_across_its_pages(
    stores: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch, through: str
) -> None:
    """Twelve holds of one namespace are in ClickHouse and not in the record. The walk
    reads them three a page, so one page ends at hold 9 and the next starts at hold 10,
    where a number compared as text would sort 10 before 9. The levelling, and the
    registered step of the first boot, each record every hold once, every field as
    ClickHouse holds it."""
    from server import boot
    from server.core import boot_copies, mode_steps, pg
    from server.erasure.store import org_deletions
    from server.knowledge.app import legal_holds_boot
    from server.knowledge.store import legal_holds as store
    from tests.integration.test_erasure_legal_holds import hold_rows, recorded_holds

    org, ns = unique_org("holdwalk"), f"hw-{uuid.uuid4().hex[:6]}"
    await stores.insert("loom.legal_holds", [_made_up_hold(org, ns, no) for no in range(1, 13)])
    try:
        stored = hold_rows(ch_client, org)
        assert sorted(stored) == [(ns, no) for no in range(1, 13)]
        assert await recorded_holds(org) == {}
        monkeypatch.setattr(boot_copies, "PAGE", 3)
        page, _ = await store.copy_page(json.dumps([org, ns, 9]), ch=stores)
        assert [(r["org"], r["hold_no"]) for r in page][:3] == [(org, 10), (org, 11), (org, 12)]
        if through == "the levelling":
            found = await legal_holds_boot.record_behind(
                stores, org_deletions.past_batches, apply=True
            )
            assert sorted(b.hold_no for b in found.behind if b.org == org) == list(range(1, 13))
        else:
            name = f"heads_copied:legal_holds:{uuid.uuid4().hex[:8]}"  # this run's own pass
            try:
                step = boot.MODE_STEPS["heads_copied:legal_holds"](stores, None)  # type: ignore[arg-type]
                assert await mode_steps.run_once(name, step) >= 12
            finally:
                await pg.execute("DELETE FROM loom.mode_step_passes WHERE step = $1", name)
        assert await recorded_holds(org) == stored
    finally:
        ch_client.command(
            "DELETE FROM loom.legal_holds WHERE org = {o:String}", parameters={"o": org}
        )
        await pg.execute("DELETE FROM loom.legal_holds WHERE org = $1", org)


@contextlib.asynccontextmanager
async def _record_writes_fail(org: str) -> AsyncIterator[None]:
    """While inside, every write of the org's rows of the hold record fails: a trigger of
    this test's own on Postgres loom.legal_holds, dropped on leaving."""
    from server.core import pg

    name = f"fail_hold_record_{uuid.uuid4().hex[:8]}"
    quoted = org.replace("'", "''")
    await pg.execute(
        f"CREATE FUNCTION loom.{name}() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'the hold record refuses this write'; END $$"
    )
    try:
        await pg.execute(
            f"CREATE TRIGGER {name} BEFORE INSERT OR UPDATE ON loom.legal_holds "
            f"FOR EACH ROW WHEN (NEW.org = '{quoted}') EXECUTE FUNCTION loom.{name}()"
        )
        yield
    finally:
        await pg.execute(f"DROP TRIGGER IF EXISTS {name} ON loom.legal_holds")
        await pg.execute(f"DROP FUNCTION loom.{name}()")


async def test_a_pass_of_the_release_leg_records_the_hold_of_a_write_whose_record_write_failed(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A hold write whose record write fails fails its call and keeps its ClickHouse
    row: a place, an update that removes a target, a release, and the release of a hold
    marked erased as its namespace's erasure marks it. One pass of the release leg then
    records every field of each hold as ClickHouse holds it, the scrubbed release with
    no matter name, target or subject."""
    from server.knowledge.app import hold_release, legal_holds
    from server.workers import pass_context
    from tests.integration.test_erasure_legal_holds import (
        _admin,
        _place,
        hold_rows,
        recorded_holds,
    )

    org, tag = unique_org("holdlevel"), uuid.uuid4().hex[:6]
    ns, erased = f"hl-{tag}", f"hl-erased-{tag}"
    api = _admin(control_plane_url, mint_test_token, org, ns)
    other = _admin(control_plane_url, mint_test_token, org, erased)
    a, b, c, d = (f"doc://{n}-{tag}.md" for n in "abcd")
    for uri in (a, b, c):
        api.add(uri)
    other.add(d)
    assert _place(api, a, b) == "H-1"
    assert _place(api, c) == "H-2"
    assert _place(other, d) == "H-1"
    far = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)
    assert await legal_holds.mark_erased(org, [erased], placed_before=far) == 1
    level = await recorded_holds(org)
    assert level == hold_rows(ch_client, org) and len(level) == 3

    def release(of: Any) -> httpx.Response:
        preview = of.ok("knowledge.legal_hold.release", hold_id=hold, dry_run=True)
        digest = preview["would_run"]["preview_sha256"]
        return of.call(
            "knowledge.legal_hold.release", hold_id=hold, confirm=hold, preview_sha256=digest
        )

    async with _record_writes_fail(org):
        failed = [
            api.call(
                "knowledge.legal_hold.place",
                reason="Matter 2026-15",
                targets=[{"kind": "document", "value": c}],
            ),
            api.call(
                "knowledge.legal_hold.update",
                hold_id="H-1",
                remove_targets=[{"kind": "document", "value": b}],
            ),
        ]
        hold = "H-2"
        failed.append(release(api))
        hold = "H-1"
        failed.append(release(other))
    for answer in failed:
        assert answer.status_code >= 500, answer.text[:300]
    stored = hold_rows(ch_client, org)
    assert {key: (row["state"], row["targets"]) for key, row in stored.items()} == {
        (ns, 1): ("active", [("document", a, "")]),
        (ns, 2): ("released", [("document", c, "")]),
        (ns, 3): ("active", [("document", c, "")]),
        (erased, 1): ("released", []),
    }
    assert await recorded_holds(org) == level  # the record took none of the four writes

    ctx = pass_context.begin(hold_release.WORKER)
    try:
        await hold_release.run_pass(stop_at=0.0)  # no namespace starts: the levelling runs
    finally:
        pass_context.clear()
    assert [what for what, _, _ in ctx.failures] == []
    recorded = await recorded_holds(org)
    assert recorded == hold_rows(ch_client, org) == stored
    scrubbed = recorded[(erased, 1)]
    assert (scrubbed["reason"], scrubbed["targets"]) == ("", [])
    assert scrubbed["placed_by"] == scrubbed["updated_by"] == scrubbed["released_by"] == ""
    assert scrubbed["erased_at"] is not None and scrubbed["released_at"] is not None


async def test_the_record_takes_no_hold_of_an_org_whose_deletion_left_its_stop_wait(
    stores: Any,
) -> None:
    """The upsert reads the org's deletion in the statement that writes: it records a
    hold while the deletion waits or is cancelled, and nothing at any later step, whose
    Postgres batches would not delete the row."""
    from server.core import pg
    from server.erasure.store import org_deletions
    from server.knowledge.store import pg_legal_holds

    org, ns = unique_org("holdgone"), f"hg-{uuid.uuid4().hex[:6]}"
    free = unique_org("holdfree")
    await pg.execute(
        "INSERT INTO loom.org_deletions (org, stop_from, d_s, step) VALUES ($1, now(), 1, $2)",
        org,
        org_deletions.WAIT,
    )
    try:
        written = {}
        steps = (
            org_deletions.WAIT,
            org_deletions.PG_BATCHES,
            org_deletions.ERASE,
            org_deletions.DELETE,
            org_deletions.COUNT,
            org_deletions.CLOSE,
            org_deletions.STUCK,
            org_deletions.DONE,
            org_deletions.CANCELLED,
        )
        for no, step in enumerate(steps, 1):
            await pg.execute("UPDATE loom.org_deletions SET step = $2 WHERE org = $1", org, step)
            rows = [_made_up_hold(org, ns, no), _made_up_hold(free, ns, no)]
            written[step] = await pg_legal_holds.record(rows)
        # Beside each, the hold of an org with no deletion is recorded.
        assert written == {step: 2 if step in ("wait", "cancelled") else 1 for step in steps}
        kept = await pg.fetch("SELECT hold_no FROM loom.legal_holds WHERE org = $1", org)
        assert sorted(int(r["hold_no"]) for r in kept) == [1, 9]
    finally:
        await pg.execute("DELETE FROM loom.org_deletions WHERE org = $1", org)
        await pg.execute("DELETE FROM loom.legal_holds WHERE org = ANY($1::text[])", [org, free])


@pytest.mark.parametrize("step", ["pg", "stuck"])
async def test_the_levelling_counts_no_hold_of_an_org_whose_deletion_left_its_stop_wait(
    stores: Any, ch_client: Any, step: str
) -> None:
    """A hold ClickHouse holds for an org whose deletion is at its Postgres batches, or
    stuck, is not behind: the upsert records nothing for that org, so the levelling, the
    legal holds step of a reconcile after a Postgres restore and its dry run neither
    count nor name the hold. While the deletion waits the same hold is behind, the dry
    run names it and the levelling records it."""
    from server.core import pg
    from server.erasure.store import org_deletions
    from server.knowledge.app import legal_holds_boot
    from tests.integration.test_erasure_legal_holds import hold_rows, recorded_holds

    assert step in (org_deletions.PG_BATCHES, org_deletions.STUCK)
    org, ns = unique_org("holdlate"), f"hl-{uuid.uuid4().hex[:6]}"

    async def behind(*, apply: bool) -> list[int]:
        found = await legal_holds_boot.record_behind(
            stores, org_deletions.past_batches, apply=apply
        )
        return [b.hold_no for b in found.behind if b.org == org]

    await stores.insert("loom.legal_holds", [_made_up_hold(org, ns, 1)])
    await pg.execute(
        "INSERT INTO loom.org_deletions (org, stop_from, d_s, step) VALUES ($1, now(), 1, $2)",
        org,
        step,
    )
    try:
        assert await behind(apply=False) == []
        assert await behind(apply=True) == []
        assert await recorded_holds(org) == {}
        await pg.execute(
            "UPDATE loom.org_deletions SET step = $2 WHERE org = $1", org, org_deletions.WAIT
        )
        assert await behind(apply=False) == [1]
        assert await behind(apply=True) == [1]
        assert await recorded_holds(org) == hold_rows(ch_client, org)
        assert await behind(apply=True) == []
    finally:
        ch_client.command(
            "DELETE FROM loom.legal_holds WHERE org = {o:String}", parameters={"o": org}
        )
        await pg.execute("DELETE FROM loom.org_deletions WHERE org = $1", org)
        await pg.execute("DELETE FROM loom.legal_holds WHERE org = $1", org)


def _twin_rows(ch_sync: Any, org: str) -> set[tuple[Any, ...]]:
    """The org's refusal rows in ClickHouse's twin, each by its Postgres key."""
    rows = ch_sync.query(
        "SELECT scope_kind, scope_value, user_id, kind, units, toString(digest) "
        "FROM loom.memory_refusals WHERE org = {o:String}",
        settings=_SEQUENTIAL,
        parameters={"o": org},
    ).result_rows
    return {tuple(r) for r in rows}


async def _pg_refusals(org: str) -> set[tuple[Any, ...]]:
    from server.core import pg

    rows = await pg.fetch(
        "SELECT scope_kind, scope_value, user_id, kind, units, digest "
        "FROM loom.memory_refusals WHERE org = $1 AND kind <> 'unmarked'",
        org,
    )
    return {tuple(r.values()) for r in rows}


@pytest.mark.parametrize("delivered", [True, False])
async def test_a_postgres_restore_takes_an_erasures_refusals_back_from_the_twin(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any, delivered: bool
) -> None:
    """After a user erasure ClickHouse's `loom.memory_refusals` holds the refusal rows its
    captures recorded in Postgres. A Postgres restore to a point before the erasure loses
    them with the memory written after the point, and no step run again can record them:
    the erasure removed their sources. The reconcile copies them back before it runs the
    erasure again, so the erased value written again is refused. A memory whose delivery
    was not sent when the erasure ran is in no ClickHouse table, so only
    `pg_memory.delete` records its refusals, and its page writes them to the twin."""

    o = _Org(control_plane_url, mint_test_token)
    await o.set("u2", "k0", "the harbour office opens at nine")
    await _settled(o.org)
    tag = await _copy_authority_rows(o.org)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    erased = f"alpha: {_SECRET}"
    await o.set("u1", "k1", erased)  # after the point: the restore loses it
    await _settled(o.org)
    if not delivered:
        for table in _CH_TABLES[:3]:
            ch_client.command(
                f"ALTER TABLE loom.{table} DELETE WHERE org = {{o:String}} AND user_id = 'u1'",
                parameters={"o": o.org},
                settings={"mutations_sync": 2},
            )
        assert _ch_text(ch_client, o.org, _SECRET) == 0
    done = await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )
    assert done["status"] == "completed", done
    twin = _twin_rows(ch_client, o.org)
    assert ("user_id", "u1") in {(kind, value) for kind, value, *_ in twin}
    assert twin <= await _pg_refusals(o.org)

    await _put_back(o.org, tag)
    assert not await _pg_refusals(o.org)

    rc = await reconciled_live("postgres", point, apply=True, ch=stores)
    assert rc == 0
    assert twin <= await _pg_refusals(o.org)
    again = await o.post(
        "memory.set",
        {
            "namespace": o.ns,
            "agent": "a",
            "user_id": "u1",
            "memory_key": "k1",
            "memory_type": "semantic",
            "value": erased,
        },
    )
    assert again.status_code == 422, again.text
    assert again.json()["detail"]["reason"] == "forgotten"


async def _transfer(kind: str, status: str, index: list[str], **fields: Any) -> str:
    """An instance transfer as its handler and its run leave it: the job, then the index
    rows of the orgs it names. A stored bundle or a finished import is a job that ended an
    hour ago, so no erasure waits out a run of it; any other is due in an hour."""
    from server.core import pg
    from server.identity.domain import transfer_jobs
    from server.identity.store import instance_transfers, pg_transfers

    row = instance_transfers.new_row(kind, status, "user:drill-admin", 24, **fields)
    job = await pg_transfers.add(row, delay_s=3600)
    if status in ("ready", "done"):
        await pg.execute(
            "UPDATE loom.jobs SET state = 'done', lease_until = now() - interval '1 hour', "
            "finished_at = now() - interval '1 hour' WHERE org = $1 AND kind = $2 AND id = $3",
            transfer_jobs.ORG,
            transfer_jobs.KIND,
            uuid.UUID(job["id"]),
        )
    if index:
        await instance_transfers.index_orgs(job["id"], index, job["expires_at"])
    return str(job["id"])


def _indexed(ch_sync: Any, transfer_id: str) -> set[str]:
    """The orgs the org index names for the transfer."""
    rows = ch_sync.query(
        "SELECT DISTINCT org FROM loom.instance_transfer_orgs WHERE transfer_id = {t:String}",
        settings=_SEQUENTIAL,
        parameters={"t": transfer_id},
    ).result_rows
    return {r[0] for r in rows}


async def _copy_transfer_jobs(ids: list[str]) -> str:
    """The backup of the transfer jobs `ids`. A transfer's job is under no org, so the copy
    of an org's rows leaves it out: these are copied by id. Returns the copy's tag."""
    from server.core import pg
    from server.identity.domain import transfer_jobs

    tag = uuid.uuid4().hex[:8]
    async with pg.dedicated() as conn:
        await conn.execute(
            f"CREATE TABLE public.drill_{tag}_jobs AS SELECT * FROM loom.jobs "
            "WHERE org = $1 AND kind = $2 AND id = ANY($3::uuid[])",
            transfer_jobs.ORG,
            transfer_jobs.KIND,
            [uuid.UUID(i) for i in ids],
        )
    return tag


async def _put_transfer_jobs_back(tag: str, ids: list[str]) -> None:
    """The restore of the transfer jobs `ids`: each as the copy `tag` holds it, and none
    where the copy holds none; the copy is then dropped."""
    from server.core import pg
    from server.identity.domain import transfer_jobs

    async with pg.dedicated() as conn, conn.transaction():
        await conn.execute(
            "DELETE FROM loom.jobs WHERE org = $1 AND kind = $2 AND id = ANY($3::uuid[])",
            transfer_jobs.ORG,
            transfer_jobs.KIND,
            [uuid.UUID(i) for i in ids],
        )
        await conn.execute(f"INSERT INTO loom.jobs SELECT * FROM public.drill_{tag}_jobs")
    async with pg.dedicated() as conn:
        await conn.execute(f"DROP TABLE public.drill_{tag}_jobs")


async def test_a_postgres_reconcile_ends_each_transfer_the_org_index_does_not_name_for_an_org(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """Under the Postgres authority an instance transfer is a job, which an erasure finds
    through ClickHouse's org index: it ends each transfer the index names for its org and
    deletes that org's index rows. After a Postgres restore the reconcile ends each job that
    names an org the index holds no row of it for: a finished import whose map names the
    erased user's org, and an export of two orgs, whose other org keeps its index row. A
    stored bundle that names an org and has no index row is ended with the part it holds. A
    transfer the index names for each of its orgs and an upload that names no org yet are
    left as they are. `--allow-live` leaves the step out, so the drill runs it as a run
    with every server and worker stopped does: no transfer is queued while it runs."""
    from server.cli import restore as cli_restore
    from server.core import jobs
    from server.core.ch import get_client
    from server.identity.domain import transfer_jobs
    from server.identity.store import instance_transfers, pg_transfers

    o = _Org(control_plane_url, mint_test_token)
    source, other = unique_org("restore-source"), unique_org("restore-other")
    await o.set("u1", "k1", "the harbour office opens at nine")
    await _settled(o.org)
    mapped = json.dumps({"orgs": {source: o.org}, "subjects": {f"{source}/u1@example.com": "keep"}})
    plan = json.dumps({"plan": ["subject u1@example.com: keep"], "digest": "d1" * 8})
    imported = await _transfer(
        "import",
        "done",
        sorted({source, o.org}),
        orgs=[source],
        bundle_id=str(uuid.uuid4()),
        map_yaml=mapped,
        result=plan,
    )
    both = sorted({o.org, other})
    exported = await _transfer("export", "ready", both, orgs=both, result='{"orgs": 2}')
    elsewhere = await _transfer("export", "ready", [other], orgs=[other])
    receiving = await _transfer("upload", "receiving", [])
    # A stored bundle of an org the index holds no row of it for, with one part: no erasure
    # finds it, so the reconcile's own ending deletes the part.
    unnamed = await _transfer("export", "ready", [], orgs=[other], parts=1)
    stored = await pg_transfers.get(unnamed)
    assert stored is not None
    made = [imported, exported, elsewhere, receiving, unnamed]
    try:
        await instance_transfers.put_part(unnamed, 0, b"one stored part", stored["expires_at"])
        tag = await _copy_authority_rows(o.org)
        jobs_tag = await _copy_transfer_jobs(made)
        point = datetime.now(UTC)
        await asyncio.sleep(1)
        done = await o.call(
            "erasure.request",
            {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
        )
        assert done["status"] == "completed", done
        # The erasure ended the two transfers that name its org, and left the other org's
        # index row of the export.
        assert await pg_transfers.get(imported) is None
        assert await pg_transfers.get(exported) is None
        assert _indexed(ch_client, imported) == {source}
        assert _indexed(ch_client, exported) == {other}

        await _put_back(o.org, tag)
        await _put_transfer_jobs_back(jobs_tag, made)
        back = await pg_transfers.get(imported)
        assert back is not None and (back["map_yaml"], back["result"]) == (mapped, plan)
        assert await pg_transfers.get(exported) is not None

        rc = await reconciled_live("postgres", point, apply=True, ch=stores)
        assert rc == 0
        # A dry run counts the three and ends none.
        steps: list[Any] = []
        assert (
            await cli_restore._transfers(stores, "postgres", apply=False, live=True, steps=steps)
            == 0
        )
        assert steps[0].rows >= 3
        assert await pg_transfers.get(imported) is not None
        assert await pg_transfers.get(exported) is not None
        assert await pg_transfers.get(unnamed) is not None
        assert await instance_transfers.held_parts(unnamed) == [0]
        assert (
            await cli_restore._transfers(stores, "postgres", apply=True, live=False, steps=steps)
            == 0
        )
        assert [step.step for step in steps] == ["transfers", "transfers"] and steps[1].rows >= 3
        assert await pg_transfers.get(imported) is None
        assert await pg_transfers.get(exported) is None
        # The stored part is deleted, then the job.
        assert await instance_transfers.held_parts(unnamed) == []
        assert await pg_transfers.get(unnamed) is None
        # No index row is deleted: the other org's erasure finds nothing to end twice.
        assert _indexed(ch_client, imported) == {source}
        assert _indexed(ch_client, exported) == {other}
        kept = await pg_transfers.get(elsewhere)
        assert kept is not None and kept["status"] == "ready" and kept["orgs"] == [other]
        upload = await pg_transfers.get(receiving)
        assert upload is not None and upload["status"] == "receiving"
        assert _indexed(ch_client, elsewhere) == {other}
    finally:
        await jobs.delete_ids(transfer_jobs.ORG, transfer_jobs.KIND, [uuid.UUID(i) for i in made])
        await instance_transfers.drop_parts(unnamed)
        await get_client().execute(
            "DELETE FROM loom.instance_transfer_orgs WHERE transfer_id IN {ids:Array(String)}",
            params={"ids": made},
        )


@dataclass(frozen=True)
class _Loss:
    """A drill org whose authority is about to lose two revisions ClickHouse holds: a
    rewrite of `kept` (at version `lost`, over `first`) and the proposal `gone` (at
    version `born`), each with `nonce` in its value."""

    o: _Org
    tag: str
    point: datetime
    nonce: str
    kept: str
    gone: str
    first: int
    lost: int
    born: int

    def named_in(self, answer: Any, at: str = "") -> list[str]:
        """Where `answer` names a lost revision: the path of each field that holds the
        nonce, the lost key or a lost version number, as a name or as a value."""
        marks = (self.nonce, self.gone, str(self.lost), str(self.born))
        if isinstance(answer, dict):
            found = [f"{at}.{k}" for k in answer if any(m in str(k) for m in marks)]
            return found + [p for k, v in answer.items() for p in self.named_in(v, f"{at}.{k}")]
        if isinstance(answer, list):
            return [p for i, v in enumerate(answer) for p in self.named_in(v, f"{at}[{i}]")]
        return [at] if any(m in str(answer) for m in marks) else []

    async def lose(self) -> None:
        """The failover that lost the commits after the copy: the org's authority rows
        as the copy held them. ClickHouse keeps both lost revisions."""
        from server.core import pg

        await _put_back(self.o.org, self.tag)
        heads = await pg.fetch(
            "SELECT memory_key, version FROM loom.memory_current WHERE org = $1", self.o.org
        )
        assert [(h["memory_key"], int(h["version"])) for h in heads] == [(self.kept, self.first)]


async def _revisions_to_lose(url: str, mint: Any, ch_sync: Any) -> _Loss:
    """Write `kept`, copy the org's authority rows, then write what the put-back loses:
    `kept` again as a JSON object (the audit's double-encoded finding cites it) and the
    proposal `gone`. Returns once ClickHouse holds both and the event ledger holds the
    three writes, so no later report counts one it had not counted before."""
    o = _Org(url, mint)
    nonce = f"nonce{uuid.uuid4().hex[:12]}"
    kept, gone = f"drill/kept-{uuid.uuid4().hex[:8]}", f"drill/gone-{uuid.uuid4().hex[:8]}"
    first = await o.set("-", kept, "the harbour office opens at nine")
    await _settled(o.org)
    tag = await _copy_authority_rows(o.org)
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before everything below, at a second's grain
    blob = json.dumps({"office": "harbour", "opens": f"at ten {nonce}"})
    lost = await o.set("-", kept, blob)
    born = await o.call(
        "memory.set",
        {
            "namespace": o.ns,
            "agent": "a",
            "memory_key": gone,
            "memory_type": "semantic",
            "value": f"the harbour office closes at four {nonce}",
            "proposed": True,
        },
    )
    await _settled(o.org)
    await sets_ledgered(ch_sync, o.org, 3)
    return _Loss(
        o=o,
        tag=tag,
        point=point,
        nonce=nonce,
        kept=kept,
        gone=gone,
        first=int(first["version"]),
        lost=int(lost["version"]),
        born=int(born["version"]),
    )


async def _reports(loss: _Loss) -> dict[str, dict[str, Any]]:
    """Each report's answer without its clock fields, none naming a lost revision, in a
    sample of the audit or anywhere else."""
    out = {op: await answered(loss.o.post, op, loss.o.ns) for op in REPORTS}
    named = {op: loss.named_in(answer) for op, answer in out.items()}
    assert not any(named.values()), {op: paths for op, paths in named.items() if paths}
    out = {op: timeless(op, answer) for op, answer in out.items()}
    finding = _double_encoded(out["namespace.audit"])
    assert finding["evidence"] == [], finding["evidence"]
    # The version history is ClickHouse's, so the count keeps the three versions it
    # holds; the sample of the key the authority no longer holds is left out, and the
    # finding says its samples do not list every match.
    churn = _finding(out["namespace.audit"], "version_churn")
    assert churn["count"] == 3, churn
    assert [s["memory_key"] for s in churn["samples"]] == [loss.kept], churn["samples"]
    assert churn["samples_complete"] is False, churn
    return out


def _finding(audit: dict[str, Any], code: str) -> dict[str, Any]:
    return next(f for f in audit["findings"] if f["code"] == code)


def _double_encoded(audit: dict[str, Any]) -> dict[str, Any]:
    return _finding(audit, "double_encoded_values")


async def test_no_report_names_a_revision_the_authority_lost_before_or_after_the_reconcile(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """After a failover lost commits ClickHouse holds, no report holds their text or
    their version numbers in any field, lists the proposal, cites the rewrite or names
    the lost key, before the reconcile or after it, and the reconcile changes no
    report."""

    loss = await _revisions_to_lose(control_plane_url, mint_test_token, ch_client)
    o = loss.o
    # The control, while the authority holds both: the audit cites the rewrite and
    # samples both keys' version history, and the worklist lists the proposal. Without
    # it an empty answer below would prove nothing.
    audit = await answered(o.post, "namespace.audit", o.ns)
    assert [e["version"] for e in _double_encoded(audit)["evidence"]] == [loss.lost]
    churn = _finding(audit, "version_churn")
    assert {s["memory_key"] for s in churn["samples"]} == {loss.kept, loss.gone}, churn
    assert (churn["count"], churn["samples_complete"]) == (3, True), churn
    worklist = await answered(o.post, "namespace.worklist", o.ns)
    assert [(i["kind"], i["memory_key"]) for i in worklist["items"]] == [("proposal", loss.gone)]

    await loss.lose()
    before = await _reports(loss)
    rc = await reconciled_live("postgres", loss.point, apply=True, ch=stores)
    assert rc == 0
    after = await _reports(loss)
    for op in REPORTS:
        assert after[op] == before[op], (op, differing(after[op], before[op]))


async def _citable_reads(loss: _Loss) -> dict[str, Any]:
    """The answers of the reads an assistant's answer can cite a memory from, over both
    keys: every agent's rows, proposals included."""
    o = loss.o
    row = {"namespace": o.ns, "agent": "a", "user_id": "-"}
    search = {
        "namespace": o.ns,
        "agent": "*",
        "query": f"when does the harbour office open {loss.nonce}",
        "top_k": 10,
        "include_proposed": True,
    }
    return {
        "memory.get kept": await o.call("memory.get", {**row, "memory_key": loss.kept}),
        "memory.get gone": await o.call("memory.get", {**row, "memory_key": loss.gone}),
        "memory.search": await o.call("memory.search", search),
        "memory.search_trace": await o.call("memory.search_trace", search),
        "memory.list": await o.call("memory.list", {**row, "include_proposed": True}),
        "memory.inspect": await o.call(
            "memory.inspect", {"namespace": o.ns, "subject": "agent", "id": "a"}
        ),
        "memory.history kept": await o.call("memory.history", {**row, "memory_key": loss.kept}),
        "memory.history gone": await o.call("memory.history", {**row, "memory_key": loss.gone}),
    }


async def test_a_point_read_a_search_a_listing_a_history_and_an_inspection_return_no_revision_the_authority_lost(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """After a failover lost commits ClickHouse holds, before the reconcile and after
    it: `memory.get` serves the head the authority holds and finds nothing under the
    lost key, `memory.list` and `memory.inspect` return no row of a lost revision,
    `memory.history` lists the one version the authority holds of the kept key, as its
    newest, and none of the lost key, and `memory.search` and `memory.search_trace`
    return no hit of the key the authority no longer holds and none showing the lost
    rewrite of the key it still holds: ClickHouse's document of that rewrite does not
    hold the head's text, so the hit is dropped and counted."""

    loss = await _revisions_to_lose(control_plane_url, mint_test_token, ch_client)
    # The control, while the authority holds both: each read returns a lost revision.
    control = await _citable_reads(loss)
    assert control["memory.get kept"]["version"] == loss.lost
    assert control["memory.get gone"]["version"] == loss.born
    for op in ("memory.search", "memory.search_trace"):
        assert {h["memory_key"] for h in control[op]["results"]} == {loss.kept, loss.gone}, op
    history = [int(r["version"]) for r in control["memory.history kept"]["rows"]]
    assert history == [loss.lost, loss.first], history
    # The first version's period ended at the rewrite.
    assert control["memory.history kept"]["rows"][1]["held_for"]["end"] is not None
    unnamed = [read for read, answer in control.items() if not loss.named_in(answer)]
    assert not unnamed, f"reads that returned neither revision before the loss: {unnamed}"

    await loss.lose()

    async def served() -> None:
        reads = await _citable_reads(loss)
        got = reads["memory.get kept"]
        assert (got["found"], got["version"]) == (True, loss.first), got
        assert reads["memory.get gone"]["found"] is False, reads["memory.get gone"]
        # The namespace's change marker is ClickHouse's newest version, a row's or not.
        listed = {k: v for k, v in reads["memory.list"].items() if k != "namespace_version"}
        whole = (
            "memory.get kept",
            "memory.get gone",
            "memory.inspect",
            "memory.history kept",
            "memory.history gone",
        )
        named = {read: loss.named_in(reads[read]) for read in whole}
        named["memory.list"] = loss.named_in(listed)
        assert not any(named.values()), {r: n for r, n in named.items() if n}
        for op in ("memory.search", "memory.search_trace"):
            found = reads[op]
            assert not loss.named_in(found["results"]), (op, found["results"])
            # ClickHouse holds one document of the kept key, the lost rewrite's.
            assert loss.kept not in [h["memory_key"] for h in found["results"]], (op, found)
            assert found["stale_dropped"] >= 2, (op, found)  # the lost key's hit and the kept key's
        # The history is read around the lost rewrite: the version the authority holds
        # is the newest, and nothing ended its period.
        (row,) = reads["memory.history kept"]["rows"]
        assert (int(row["version"]), row["held_for"]["end"]) == (loss.first, None), row
        assert reads["memory.history kept"]["next_cursor"] is None
        assert reads["memory.history gone"]["rows"] == [], reads["memory.history gone"]

    await served()
    rc = await reconciled_live("postgres", loss.point, apply=True, ch=stores)
    assert rc == 0
    await served()


async def _page(o: _Org, search: dict[str, Any], handle: str) -> dict[str, Any]:
    """The page of `search` that `handle` names, read once the insert that parked it
    has landed."""

    async def read() -> dict[str, Any] | None:
        page = await o.call("memory.search", {**search, "page": handle})
        return None if page.get("abstain_code") == "page_expired" else page

    return await eventually(read, description=f"the page {handle} to be readable")


async def test_a_later_page_of_a_search_serves_no_document_of_a_rewrite_the_authority_lost(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A later page of `memory.search` drops ClickHouse's document of a rewrite the
    authority lost and counts it, as the first page does: a page parked while the
    authority held the rewrite and read after the failover, and, before the reconcile
    and after it, a page parked after the failover from the ranked rows the first page
    did not check."""

    loss = await _revisions_to_lose(control_plane_url, mint_test_token, ch_client)
    o = loss.o
    scope = {"namespace": o.ns, "agent": "*", "top_k": 1, "include_proposed": True}
    # The lost proposal's own text ranks it first, so the rewrite is the page's tail.
    early = {**scope, "query": f"the harbour office closes at four {loss.nonce}"}
    first = await o.call("memory.search", {**early, "paging": True})
    assert [h["memory_key"] for h in first["results"]] == [loss.gone], first
    # The control, while the authority holds the rewrite: the later page serves it.
    held = await _page(o, early, first["next_page"])
    assert [h["memory_key"] for h in held["results"]] == [loss.kept], held
    assert loss.named_in(held["results"]), held

    await loss.lose()
    after = await _page(o, early, first["next_page"])
    assert (after["results"], after["stale_dropped"]) == ([], 1), after

    # Two memories written after the failover hold the query's text, so they are the two
    # rows a first page of one hit checks. The deep pool of five rows holds both lost
    # documents behind them, unchecked.
    late = {**scope, "query": "the tide table of the harbour office", "retrieval_budget": "deep"}
    notes = {f"drill/note-{i}": f"{late['query']}, sheet {i}" for i in (1, 2)}
    for key, value in notes.items():
        await o.set("-", key, value)
    await _settled(o.org)

    async def walked() -> None:
        page = await o.call("memory.search", {**late, "paging": True})
        assert (len(page["results"]), page["stale_dropped"]) == (1, 0), page
        served = [h["memory_key"] for h in page["results"]]
        dropped = 0
        while page["next_page"]:
            page = await _page(o, late, page["next_page"])
            assert not loss.named_in(page["results"]), page
            served += [h["memory_key"] for h in page["results"]]
            dropped += page["stale_dropped"]
        # The lost key has no head, so no page holds its hit; the rewrite's is dropped.
        assert (sorted(served), dropped) == (sorted(notes), 1), (served, dropped)

    await walked()
    rc = await reconciled_live("postgres", loss.point, apply=True, ch=stores)
    assert rc == 0
    await walked()


async def test_the_ledger_copy_fills_in_what_postgres_missed_and_keeps_what_it_ended(
    stores: Any,
) -> None:
    """`pg_ledger.backfill` against this Postgres, from a ClickHouse ledger it is handed:
    a row only ClickHouse records is copied in, a completion this ledger missed is copied
    over its open row, a row it already ended is left alone, and the walk pages on to the
    end of ClickHouse's rows and starts over; `sweep` removes a row past the ledger's days."""
    from datetime import timedelta

    from server.core import pg
    from server.erasure.store import pg_ledger
    from server.settings import settings

    org = unique_org("ledger")
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    old = now - timedelta(hours=1)  # past the open-row check's wait
    ids = {k: str(uuid.uuid4()) for k in ("only_ch", "missed", "ended", "swept")}

    def ch_row(
        key: str, *, at: datetime, completed: datetime | None, abandoned: datetime | None
    ) -> dict[str, Any]:
        return {
            "org": org, "id": ids[key], "scope_type": "user_id", "scope_value": key, "purge": True,
            "requester": "drill", "urgency": "normal", "requested_at": at,
            "completed_at": completed, "abandoned_at": abandoned, "mirror_marked": False,
        }  # fmt: skip

    ch_rows = [
        ch_row("only_ch", at=old, completed=old + timedelta(minutes=1), abandoned=None),
        ch_row("missed", at=old + timedelta(seconds=1), completed=old + timedelta(minutes=2), abandoned=None),
        ch_row("ended", at=old + timedelta(seconds=2), completed=None, abandoned=old + timedelta(minutes=3)),
    ]  # fmt: skip
    for key, completed in (("missed", None), ("ended", old + timedelta(minutes=4))):
        row = next(r for r in ch_rows if r["id"] == ids[key])
        await pg_ledger.record(row)
        if completed:
            await pg_ledger.complete(org, ids[key], completed)

    class _Ledger:
        """ClickHouse's ledger as `backfill` reads it: this org's rows, by its cursor."""

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "id IN" in sql:
                wanted = {str(i) for i in params["ids"]}
                return [
                    r
                    for r in ch_rows
                    if r["id"] in wanted and (r["completed_at"] or r["abandoned_at"])
                ]
            # The walk has passed the missed row: only the open-row check finds it.
            after = (params["at"], params["id"])
            walked = [r for r in ch_rows if r["id"] != ids["missed"]]
            page = [r for r in walked if (r["requested_at"], r["id"]) > after]
            return page[: params["limit"]]  # fmt: skip

    pg_ledger._cursor = None
    await pg_ledger.backfill(2, ch=_Ledger())  # type: ignore[arg-type]
    assert pg_ledger._cursor is not None  # a full page: the walk goes on from its last row
    await pg_ledger.backfill(2, ch=_Ledger())  # type: ignore[arg-type]
    assert pg_ledger._cursor is None  # a short page: the next walk starts over

    got = {
        str(r["id"]): r
        for r in await pg.fetch(
            "SELECT id, completed_at, abandoned_at FROM loom.erasure_ledger WHERE org = $1", org
        )
    }
    assert got[ids["only_ch"]]["completed_at"] is not None  # copied in
    # Open here past `_OPEN_CHECK_AFTER`: its completion copied over by the check.
    assert got[ids["missed"]]["completed_at"] is not None
    # Already ended here: ClickHouse's abandonment does not replace the completion.
    assert got[ids["ended"]]["completed_at"] is not None
    assert got[ids["ended"]]["abandoned_at"] is None

    gone = now - timedelta(days=settings.erasure_ledger_days + 1)
    await pg_ledger.record(ch_row("swept", at=gone, completed=None, abandoned=None))
    while await pg_ledger.sweep(1000):
        pass
    assert not await pg.fetchval(
        "SELECT count(*) FROM loom.erasure_ledger WHERE org = $1 AND id = $2",
        org,
        uuid.UUID(ids["swept"]),
    )
    await pg.execute("DELETE FROM loom.erasure_ledger WHERE org = $1", org)


async def test_held_knowledge_deliveries_count_their_attempts_from_none(
    control_plane_url: str, mint_test_token: Any, stores: Any
) -> None:
    """A knowledge delivery parked out of attempts before the restore would be parked
    again at its claim: held, its attempts count from none."""
    from datetime import timedelta

    from server.core import pg, pg_lease
    from server.knowledge.store import pg_documents

    o = _Org(control_plane_url, mint_test_token)
    await o.call(
        "knowledge.add",
        {"namespace": o.ns, "source_uri": "kb://parked", "content": "a parked document"},
    )
    head = await pg.fetchrow(
        "SELECT version, committed_at FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2 AND source_uri = 'kb://parked'",
        o.org,
        o.ns,
    )

    async def park() -> None:
        # The head's delivery, parked out of attempts (written again if it was published).
        await pg.execute(
            "INSERT INTO loom.knowledge_deliveries AS d (org, namespace, source_uri, version, "
            "user_id, row, targets, lease_until, fenced_until, attempts, last_error) "
            "SELECT org, namespace, source_uri, version, user_id, row, 1, 'infinity', now(), 99, "
            "'ClickHouse refused' FROM loom.knowledge_heads "
            "WHERE org = $1 AND namespace = $2 AND source_uri = 'kb://parked' "
            "ON CONFLICT (org, namespace, source_uri, version) DO UPDATE SET attempts = 99, "
            "lease_until = 'infinity', fenced_until = now(), last_error = 'ClickHouse refused'",
            o.org,
            o.ns,
        )

    async def read() -> Any:
        return await pg.fetchrow(
            "SELECT attempts, last_error, lease_until = 'infinity' AS parked "
            "FROM loom.knowledge_deliveries WHERE org = $1 AND namespace = $2 "
            "AND source_uri = 'kb://parked' AND version = $3",
            o.org,
            o.ns,
            head["version"],
        )

    try:
        for hold in (
            lambda: pg_documents.hold_for_republish(head["committed_at"] - timedelta(seconds=1)),
            lambda: pg_documents.hold_heads([(o.org, o.ns, "kb://parked")]),
        ):
            await park()
            await hold()
            got = await read()
            assert got["attempts"] == 0
            assert got["last_error"] == pg_lease.HELD_BY_RECONCILE and got["parked"]
            # A text document: re-chunked, not ingested again.
            assert [
                (h["source_uri"], h["uploaded"], h["original_filename"])
                for h in await pg_documents.held_sources()
                if (h["org"], h["namespace"]) == (o.org, o.ns)
            ] == [("kb://parked", False, "")]
    finally:
        await pg_documents.release_held()


async def test_a_hold_leaves_a_delivery_parked_for_a_purged_removal_as_it_is(
    control_plane_url: str, mint_test_token: Any, stores: Any
) -> None:
    """The delivery of a head, parked with the text a publication withholds it with and
    one attempt counted: the hold of the heads committed since a point and the hold of
    named heads each leave it parked with that text and that attempt, the hold of named
    heads answers none held, no held source of the org is listed, and the release of
    what the holds held leaves it parked. Fails when a hold marks it held or counts its
    attempts from none, or when the release makes it due."""
    from datetime import timedelta

    from server.core import pg
    from server.knowledge.store import pg_documents

    o = _Org(control_plane_url, mint_test_token)
    uri = "doc://made-up/one"
    await o.call(
        "knowledge.add", {"namespace": o.ns, "source_uri": uri, "content": "a parked document"}
    )
    head = await pg.fetchrow(
        "SELECT version, committed_at FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2 AND source_uri = $3",
        o.org,
        o.ns,
        uri,
    )

    async def park() -> None:
        # The head's delivery, parked with the withheld text (written again if published).
        await pg.execute(
            "INSERT INTO loom.knowledge_deliveries AS d (org, namespace, source_uri, version, "
            "user_id, row, targets, lease_until, fenced_until, attempts, last_error) "
            "SELECT org, namespace, source_uri, version, user_id, row, 1, 'infinity', now(), 1, "
            "$4 FROM loom.knowledge_heads "
            "WHERE org = $1 AND namespace = $2 AND source_uri = $3 "
            "ON CONFLICT (org, namespace, source_uri, version) DO UPDATE SET attempts = 1, "
            "lease_until = 'infinity', fenced_until = now(), last_error = EXCLUDED.last_error, "
            "settled = false",
            o.org,
            o.ns,
            uri,
            pg_documents.PURGED_NOT_PUBLISHED,
        )

    async def read() -> tuple[int, str, bool]:
        got = await pg.fetchrow(
            "SELECT attempts, last_error, lease_until = 'infinity' AS parked "
            "FROM loom.knowledge_deliveries WHERE org = $1 AND namespace = $2 "
            "AND source_uri = $3 AND version = $4",
            o.org,
            o.ns,
            uri,
            head["version"],
        )
        return int(got["attempts"]), str(got["last_error"]), bool(got["parked"])

    async def held_of_the_org() -> list[str]:
        return [
            h["source_uri"]
            for h in await pg_documents.held_sources()
            if (h["org"], h["namespace"]) == (o.org, o.ns)
        ]

    as_parked = (1, pg_documents.PURGED_NOT_PUBLISHED, True)
    try:
        await park()
        await pg_documents.hold_for_republish(head["committed_at"] - timedelta(seconds=1))
        assert await read() == as_parked
        assert await held_of_the_org() == []

        await park()
        assert await pg_documents.hold_heads([(o.org, o.ns, uri)]) == 0
        assert await read() == as_parked
        assert await held_of_the_org() == []
    finally:
        await pg_documents.release_held()
    assert await read() == as_parked


async def test_forget_deletes_only_an_open_ledger_row(stores: Any) -> None:
    """A request whose first checkpoint failed leaves no open row; one that ended is kept."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    org = unique_org("forget")
    now = datetime.now(UTC).replace(tzinfo=None)
    ids = [str(uuid.uuid4()) for _ in range(2)]
    for i in ids:
        await pg_ledger.record(
            {"org": org, "id": i, "scope_type": "user_id", "scope_value": "u", "requested_at": now}
        )
    await pg_ledger.complete(org, ids[1], now)
    for i in ids:
        await pg_ledger.forget(org, i)
    left = {
        str(r["id"])
        for r in await pg.fetch("SELECT id FROM loom.erasure_ledger WHERE org = $1", org)
    }
    assert left == {ids[1]}
    await pg.execute("DELETE FROM loom.erasure_ledger WHERE org = $1", org)


async def test_a_postgres_restore_takes_an_erased_user_off_their_invitations_again(
    control_plane_url: str, mint_test_token: Any, stores: Any
) -> None:
    """Under the Postgres authority a user erasure takes the user off the invitations they
    made in a Postgres step that marks itself in the ledger row. A Postgres restore to a
    point before the erasure brings the invitations back as they were, with no mark, and
    the reconcile runs the step again: the open one is closed and names no maker, the
    accepted one keeps its state and names no maker, another maker's is as it was, and a
    second run changes nothing."""
    import time
    from datetime import timedelta

    from server.core import pg
    from server.identity.domain.invites import Invite
    from server.identity.store import invites

    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "k1", "the harbour office opens at nine")
    await _settled(o.org)

    def invitation(invite_id: str, maker: str) -> Invite:
        return Invite(
            org=o.org,
            namespace=o.ns,
            invite_id=invite_id,
            email="m@example.com",
            role="writer",
            created_by=maker,
            created_at=datetime.now(UTC).replace(microsecond=123000) - timedelta(days=1),
            expires_at=int(time.time()) + 86400,
        )

    opened = invitation("a" * 64, "user:u1")
    accepted = invitation("b" * 64, "user:u1").accepted("user:lee")
    other = invitation("c" * 64, "user:bea")
    for invite in (opened, accepted, other):
        await invites.put(invite)

    async def stored() -> list[Invite | None]:
        return [await invites.get(o.org, o.ns, i.invite_id) for i in (opened, accepted, other)]

    tables = (*_PG_TABLES, "namespace_invites")
    tag = await _copy_authority_rows(o.org, tables=tables)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    done = await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": "u1", "purge": True, "requester": "drill"},
    )
    assert done["status"] == "completed", done
    marked = await pg.fetchval("SELECT pg_steps FROM loom.erasure_ledger WHERE org = $1", o.org)
    assert "pg_invites.forget_maker" in set(marked)
    erased = [opened.forgotten(), accepted.forgotten(), other]
    assert await stored() == erased

    await _put_back(o.org, tag, tables=tables)
    assert await stored() == [opened, accepted, other]  # the user's name is back on two

    for _ in range(2):
        rc = await reconciled_live("postgres", point, apply=True, ch=stores)
        assert rc == 0
        assert await stored() == erased


# -- The admin who added an attribution opt-out entry ------------------------------------


async def _opt_out(o: _Org, mint: Any, admin: str, person: str) -> None:
    """`person` added to the namespace's attribution opt-out list by the person `admin`:
    the dry run, then the confirm with its hash."""
    token = mint(
        org=o.org, namespaces=[o.ns], roles=["admin"], subject=admin, is_service_account=False
    )
    headers = {"Authorization": f"Bearer {token}"}
    change = {
        "org": o.org,
        "namespace": o.ns,
        "owner_email": "owner@example.com",
        "attribution_opt_out_add": [person],
    }
    async with httpx.AsyncClient(base_url=o.url, timeout=90, headers=headers) as c:
        dry = await c.post("/v1/namespace.register", json={**change, "dry_run": True})
        assert dry.status_code == 200, dry.text
        sha = dry.json()["attribution_preview"]["preview_sha256"]
        done = await c.post("/v1/namespace.register", json={**change, "preview_sha256": sha})
        assert done.status_code == 200, done.text


def _adders(stored: object) -> list[tuple[str, str]]:
    """Each entry of a stored attribution opt-out list: its person's hash and its adder."""
    from server.knowledge.domain.attribution_optout import decode

    return [(e.sha256, e.added_by) for e in decode(stored)]


@contextlib.asynccontextmanager
async def _no_registry_sender(monkeypatch: pytest.MonkeyPatch, org: str) -> AsyncIterator[None]:
    """Inside the block no sender lands `org`'s registry mirror rows. A reconcile runs with
    every process stopped, and the server under test runs a sender: each registry delivery
    this process owes for the org is parked in the transaction that owes it, which a
    mirror read counts as owed and no sender claims. A parked delivery stays, so the org's
    are deleted when the block ends."""
    from server.core import pg, pg_mirrors, pg_registry

    owe = pg_mirrors.owe

    async def parked(conn: Any, owing: str, table: str, key: Any) -> int:
        seq = await owe(conn, owing, table, key)
        if owing == org and table == pg_registry.TABLE:
            await conn.execute(
                "UPDATE loom.mirror_deliveries SET lease_until = 'infinity', fenced_until = now()"
                " WHERE org = $1 AND seq = $2",
                owing,
                seq,
            )
        return seq

    monkeypatch.setattr(pg_mirrors, "owe", parked)
    try:
        yield
    finally:
        await pg.execute("DELETE FROM loom.mirror_deliveries WHERE org = $1", org)


async def test_a_postgres_restore_takes_an_erased_user_off_the_opt_out_entries_they_added_again(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a namespace's attribution opt-out list is a column of
    its registry head. A user erasure blanks the user as the admin who added an entry and
    keeps the entry. A Postgres restore to a point before the erasure puts the head back
    as it was, and the reconcile runs the step again: the head and its mirror row name no
    adder on the user's entry, every entry stays, another admin's keeps its adder, no
    registry delivery of the org is owed, and a second run changes nothing. An entry the
    same user adds in a second after the erasure completed is a new write: it keeps its
    adder through both runs. The reconcile runs beside no sender of the org's registry
    mirror, as with every process stopped (`_no_registry_sender`)."""
    from datetime import timedelta

    from server.core import pg

    o = _Org(control_plane_url, mint_test_token)
    user, other = f"ada-{uuid.uuid4().hex[:8]}", f"bea-{uuid.uuid4().hex[:8]}"
    await o.set(user, "k1", "the harbour office opens at nine")
    await _opt_out(o, mint_test_token, user, "Cy Moss <cy.moss@example.com>")
    await _opt_out(o, mint_test_token, other, "Di Vale <di.vale@example.com>")

    async def head() -> list[tuple[str, str]]:
        return _adders(
            await pg.fetchval(
                "SELECT attribution_opt_out FROM loom.namespaces WHERE org = $1 AND namespace = $2",
                o.org,
                o.ns,
            )
        )

    def mirror() -> list[tuple[str, str]]:
        [(stored,)] = ch_client.query(
            "SELECT attribution_opt_out FROM loom.namespaces FINAL"
            " WHERE org = {o:String} AND namespace = {n:String}",
            settings=_SEQUENTIAL,
            parameters={"o": o.org, "n": o.ns},
        ).result_rows
        return _adders(stored)

    await _settled(o.org)
    await _registry_landed(o.org)
    added = await head()
    assert [adder for _, adder in added] == [f"human:{user}", f"human:{other}"]
    assert mirror() == added
    tables = (*_PG_TABLES, "namespaces")
    tag = await _copy_authority_rows(o.org, tables=tables)
    point = datetime.now(UTC)
    done = await o.call(
        "erasure.request",
        {"scope_type": "user_id", "scope_value": user, "purge": True, "requester": "drill"},
    )
    assert done["status"] == "completed", done
    erased = [(added[0][0], ""), added[1]]
    assert await head() == erased
    await _settled(o.org)
    await _registry_landed(o.org)
    assert mirror() == erased

    await _put_back(o.org, tag, tables=tables)
    assert await head() == added  # the user is the adder of the first entry again

    # The ledger keeps the completion's whole second: an entry of a later second is a
    # write made after the erasure.
    completed = datetime.fromisoformat(done["completed_at"]).replace(tzinfo=UTC)

    async def a_later_second() -> bool:
        return datetime.now(UTC) >= completed.replace(microsecond=0) + timedelta(seconds=1)

    await eventually(a_later_second, description="the second after the erasure completed")
    await _opt_out(o, mint_test_token, user, "Eli Park <eli.park@example.com>")
    await _registry_landed(o.org)
    [*_, later] = await head()
    assert await head() == [*added, later] and later[1] == f"human:{user}"

    async with _no_registry_sender(monkeypatch, o.org):
        for _ in range(2):
            rc = await reconciled_live("postgres", point, apply=True, ch=stores)
            assert rc == 0
            assert await head() == [*erased, later]
            assert mirror() == [*erased, later]
            owed = await pg.fetchval(
                "SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1", o.org
            )
            assert owed == 0


# What a user erasure's access steps rewrite, beside the tables a memory drill restores; a
# group before its members (the put-back deletes in reverse order and inserts in order).
_ACCESS_TABLES = (
    *_PG_TABLES,
    "namespaces",
    "namespace_grants",
    "principal_groups",
    "principal_group_members",
    "collections",
)
_USERS = ("u1", "u2")
_PRINCIPALS = [f"user:{u}" for u in _USERS]
# The rows of an org's access heads that name one of `$2`, as an owner, a member, a
# grantee, a granter or the admin who added an attribution opt-out entry, or are the live
# personal collection `$3` names.
_NAMED = """
SELECT (SELECT count(*) FROM loom.namespaces WHERE org = $1
          AND (owner_email = ANY($2::text[]) OR (namespace = ANY($3::text[]) AND active)))
     + (SELECT count(*) FROM loom.namespaces n WHERE org = $1 AND EXISTS (
          SELECT 1 FROM jsonb_array_elements(NULLIF(n.attribution_opt_out, '')::jsonb) e
          WHERE e->>'added_by' = ANY($2::text[])))
     + (SELECT count(*) FROM loom.collections WHERE org = $1 AND owner = ANY($2::text[]))
     + (SELECT count(*) FROM loom.principal_group_members
          WHERE org = $1 AND member = ANY($2::text[]))
     + (SELECT count(*) FROM loom.namespace_grants WHERE org = $1
          AND (subject = ANY($2::text[]) OR granted_by = ANY($2::text[])))
"""


@dataclass
class _Erased:
    """Two users of one org erased after `point`, and Postgres put back to it; `ids` holds
    each user's erasure and `completed` when it completed."""

    o: _Org
    point: datetime
    ids: dict[str, str]
    completed: dict[str, datetime]

    async def named(self) -> int:
        """The registry, tree, group and grant rows of the org that name either user."""
        from server.core import pg
        from server.core.principals import personal_name

        personal = [personal_name(self.o.org, p) for p in _PRINCIPALS]
        return int(await pg.fetchval(_NAMED, self.o.org, _PRINCIPALS, personal))


async def _registry_landed(org: str) -> None:
    """No mirror delivery of the org is owed: the server's sender landed each."""
    from server.core import pg

    async def none_owed() -> bool:
        n = await pg.fetchval("SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1", org)
        return int(n) == 0

    await eventually(none_owed, description="the org's mirror deliveries landed")


async def _two_erased_users(url: str, mint: Any) -> _Erased:
    """Two users of one org, each with a memory, a personal collection, a collection they
    made and a grant, one group listing both, a grant the first gave the second and an
    attribution opt-out entry the first added to the collection the second made; both
    erased after the copy; then the org's rows put back as the copy holds them."""
    from server.core import pg_grants, pg_groups, pg_registry
    from server.core.principals import personal_name
    from server.knowledge.domain.attribution_optout import COLUMN, encode, entry_of

    o = _Org(url, mint)
    listed = [entry_of(o.org, "cy.moss@example.com", actor=_PRINCIPALS[0], at=datetime.now(UTC))]
    for user, principal in zip(_USERS, _PRINCIPALS, strict=True):
        await o.set(user, f"k-{user}", f"{user} keeps the tide tables")
        made = f"col-{user}-{o.ns}"
        registry = [
            {"org": o.org, "namespace": name, "kind": "collection", "owner_email": principal}
            for name in (personal_name(o.org, principal), made)
        ]
        if user == _USERS[1]:
            registry[1][COLUMN] = encode(listed)
        await pg_registry.write(registry)
        await pg_groups.write_collections([{"org": o.org, "namespace": made, "owner": principal}])
    await pg_groups.write_group({"org": o.org, "group_id": "crew", "members": _PRINCIPALS})
    grant = {"org": o.org, "namespace": o.ns, "role": "viewer", "expires_at": None, "reason": ""}
    await pg_grants.write(
        [
            {**grant, "subject": "user:u1", "granted_by": "drill-admin"},
            {**grant, "subject": "user:u2", "granted_by": "user:u1"},
        ]
    )
    await _settled(o.org)
    await _registry_landed(o.org)
    tag = await _copy_authority_rows(o.org, tables=_ACCESS_TABLES)
    point = datetime.now(UTC)
    await asyncio.sleep(1)
    ids, completed = {}, {}
    for user in _USERS:
        done = await o.call(
            "erasure.request",
            {"scope_type": "user_id", "scope_value": user, "purge": True, "requester": "drill"},
        )
        assert done["status"] == "completed", done
        ids[user] = str(done["erasure_id"])
        completed[user] = datetime.fromisoformat(done["completed_at"]).replace(tzinfo=UTC)
    drill = _Erased(o, point, ids, completed)
    assert await drill.named() == 0
    await _settled(o.org)
    await _registry_landed(o.org)
    await _put_back(o.org, tag, tables=_ACCESS_TABLES)
    assert await drill.named() == 11  # both users' names are back
    return drill


@pytest.fixture
async def erased(
    control_plane_url: str, mint_test_token: Any, stores: Any, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """`_two_erased_users`, with no sender for the org's registry mirror
    (`_no_registry_sender`), as with every process stopped."""
    drill = await _two_erased_users(control_plane_url, mint_test_token)
    async with _no_registry_sender(monkeypatch, drill.o.org):
        yield drill


async def _ran(point: datetime, ch: Any, *, apply: bool = True) -> tuple[int, str]:
    """`reconciled_live` after a Postgres restore: its exit code and what it printed, which
    a failed test still shows."""
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            rc = await reconciled_live("postgres", point, apply=apply, ch=ch)
    finally:
        sys.stdout.write(said.getvalue())
    return rc, said.getvalue()


def _completed(drill: _Erased, said: str) -> bool:
    """Whether the run printed each of the drill's erasures as completed."""
    return all(f"erasure {i} (user_id): completed" in said for i in drill.ids.values())


def _stops_once(
    monkeypatch: pytest.MonkeyPatch, module: Any, name: str, user: str, at: int
) -> None:
    """`module.name` raises the first time its argument `at` names `user`: a step cut off
    before its mark."""
    step = getattr(module, name)
    stopped: list[bool] = []

    async def cut(*args: Any, **kwargs: Any) -> Any:
        if not stopped and args[at] == f"user:{user}":
            stopped.append(True)
            raise RuntimeError("the drill stops this step once")
        return await step(*args, **kwargs)

    monkeypatch.setattr(module, name, cut)


async def test_a_postgres_restore_runs_two_user_erasures_of_one_org_again_in_one_run(
    erased: _Erased, stores: Any, ch_client: Any
) -> None:
    """Each replayed user erasure rewrites registry rows, whose mirror rows only a sender
    lands, and reads the user's spellings. One `--apply` run completes both, and ends with
    no registry delivery of the org owed and no mirror row naming either user; a dry run
    and a second `--apply` run after it complete too."""
    from server.core import pg

    o = erased.o
    rc, said = await _ran(erased.point, stores)
    assert rc == 0 and _completed(erased, said)
    assert await erased.named() == 0
    owed = await pg.fetchval(
        "SELECT count(*) FROM loom.mirror_deliveries WHERE org = $1 AND tbl = 'loom.namespaces'",
        o.org,
    )
    assert owed == 0
    mirrored = ch_client.query(
        "SELECT count() FROM loom.namespaces FINAL WHERE org = {o:String}"
        " AND owner_email IN {p:Array(String)}",
        settings=_SEQUENTIAL,
        parameters={"o": o.org, "p": _PRINCIPALS},
    ).result_rows[0][0]
    assert mirrored == 0
    for apply in (False, True):
        rc, said = await _ran(erased.point, stores, apply=apply)
        assert rc == 0
    assert _completed(erased, said)


async def test_a_postgres_restore_lists_an_erasure_abandoned_since_the_point_and_its_run_again_completes_it(
    control_plane_url: str,
    mint_test_token: Any,
    stores: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two users of one org are erased after the copy and Postgres is put back; the second
    user's ClickHouse ledger row is written again as abandoned (out of attempts), its
    checkpoint naming every step but the census. The reconcile, with no sender for the
    org's registry mirror, runs the first user's erasure again and lists the second's,
    whose row it leaves abandoned. With the deployment's sender running, the run again of
    the listed erasure (`loom erasure-re-verify --resume`, in this process) runs the
    Postgres steps the restored ledger row does not record: the row reads completed and
    no registry, tree, group or grant row names either user."""
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
    from tests.integration.test_pg_authority import _resume_erasure

    drill = await _two_erased_users(control_plane_url, mint_test_token)
    o, listed = drill.o, drill.ids["u2"]
    # `attempts` at the budget, as an abandonment writes it: a recovery pass leaves the
    # row to the operator.
    ch_client.command(
        "INSERT INTO loom.erasure_requests SELECT * REPLACE ('failed' AS status, "
        "concat({prefix:String}, '5) reached') AS failure_reason, "
        "arrayFilter(s -> s != 'verify.residue', steps_completed) AS steps_completed, "
        "toUInt16(5) AS attempts, version + 1 AS version) "
        "FROM (SELECT * FROM loom.erasure_requests FINAL "
        "WHERE org = {o:String} AND id = {id:UUID})",
        parameters={"prefix": ABANDONED_REASON_PREFIX, "o": o.org, "id": listed},
        settings=_SEQUENTIAL,
    )

    def ledger_row() -> tuple[str, str]:
        return ch_client.query(
            "SELECT toString(status), failure_reason FROM loom.erasure_requests FINAL "
            "WHERE org = {o:String} AND id = {id:UUID}",
            settings=_SEQUENTIAL,
            parameters={"o": o.org, "id": listed},
        ).result_rows[0]

    def abandoned() -> bool:
        status, reason = ledger_row()
        return status == "failed" and reason.startswith(ABANDONED_REASON_PREFIX)

    assert abandoned()
    # The sender is held off for the reconcile alone: the run again belongs to a
    # deployment that runs.
    with monkeypatch.context() as stopped:
        async with _no_registry_sender(stopped, o.org):
            rc, said = await _ran(drill.point, stores)
    assert rc == 0 and f"erasure {drill.ids['u1']} (user_id): completed" in said
    assert "  erasures abandoned since: " in said
    assert f"    erasure {listed}: org {o.org}, user_id u2\n" in said
    assert f"erasure {listed} (user_id)" not in said  # no step of the reconcile ran it
    assert abandoned()
    assert await drill.named() > 0
    assert await _resume_erasure(o.org, listed) == 0
    assert ledger_row()[0] == "completed"
    assert await drill.named() == 0


async def test_the_postgres_ledger_lists_the_unended_erasures_the_worker_resumes_and_the_older_ones_apart(
    stores: Any,
) -> None:
    """Of twelve erasures of one org, the open ones of a ClickHouse restored to a point
    half a second past a whole second are those with no terminal state and those
    abandoned from that whole second on that were requested within the days the recovery
    worker resumes, less a day, oldest request first: a user's requested two hours inside
    88 days with no terminal state, a user's requested seven days before the run and
    abandoned after the point, a session's requested two hours inside five days with no
    terminal state. The ledger's other list answers the rest of them, oldest request
    first: a user's requested two hours past 88 days and a session's two hours past five,
    each with no terminal state, and a session's requested seven days before the run and
    abandoned after the point. A completed one and one abandoned before that second are
    in neither, and `completed_since` answers the one completed after."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    org = unique_org("open")
    second = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    point = second + timedelta(milliseconds=500)
    marks: dict[str, tuple[Any, timedelta]] = {
        "abandoned after the point": (pg_ledger.abandon, timedelta(seconds=5)),
        "abandoned in the second of the point": (pg_ledger.abandon, timedelta(0)),
        "abandoned before the point": (pg_ledger.abandon, -timedelta(seconds=1)),
        "open": (None, timedelta(0)),
        "completed after the point": (pg_ledger.complete, timedelta(seconds=5)),
        "completed before the point": (pg_ledger.complete, -timedelta(seconds=1)),
    }
    names: dict[str, str] = {}
    try:
        for n, (name, (mark, after)) in enumerate(marks.items()):
            erasure_id = str(uuid.uuid4())
            names[erasure_id] = name
            await pg_ledger.record(
                {
                    "org": org,
                    "id": erasure_id,
                    "scope_type": "user_id",
                    "scope_value": "u1",
                    # Requested in the order listed, a minute apart, before the point.
                    "requested_at": second - timedelta(minutes=len(marks) - n),
                }
            )
            if mark is not None:
                await mark(org, erasure_id, second + after)
        # Two requested seven days before the run and abandoned after the point: the
        # recovery worker resumes a user's for 89 days and a session's for six.
        session = json.dumps({"namespace": "a", "session_id": "s1"})
        week_old = {"a user's": ("user_id", "u2"), "a session's": ("session", session)}
        for name, (scope_type, scope_value) in week_old.items():
            erasure_id = str(uuid.uuid4())
            names[erasure_id] = f"{name}, requested a week ago, abandoned after the point"
            await pg_ledger.record(
                {
                    "org": org,
                    "id": erasure_id,
                    "scope_type": scope_type,
                    "scope_value": scope_value,
                    "requested_at": datetime.now(UTC) - timedelta(days=7),
                }
            )
            await pg_ledger.abandon(org, erasure_id, second + timedelta(seconds=5))
        # Four with no terminal state, two hours either side of each bound of the open list.
        margin = timedelta(hours=2)
        bounds = {"a user's": ("user_id", "u2", 88), "a session's": ("session", session, 5)}
        for whose, (scope_type, scope_value, days) in bounds.items():
            for side, past in (("inside", -margin), ("past", margin)):
                erasure_id = str(uuid.uuid4())
                names[erasure_id] = f"{whose}, requested {side} {days} days, no terminal state"
                await pg_ledger.record(
                    {
                        "org": org,
                        "id": erasure_id,
                        "scope_type": scope_type,
                        "scope_value": scope_value,
                        "requested_at": datetime.now(UTC) - timedelta(days=days) - past,
                    }
                )

        def named(entries: list[dict[str, Any]]) -> list[str]:
            return [names[str(e["id"])] for e in entries if e["org"] == org]

        assert named(await pg_ledger.still_open(point)) == [
            "a user's, requested inside 88 days, no terminal state",
            "a user's, requested a week ago, abandoned after the point",
            "a session's, requested inside 5 days, no terminal state",
            "abandoned after the point",
            "abandoned in the second of the point",
            "open",
        ]
        assert named(await pg_ledger.past_recovery(point)) == [
            "a user's, requested past 88 days, no terminal state",
            "a session's, requested a week ago, abandoned after the point",
            "a session's, requested past 5 days, no terminal state",
        ]
        assert named(await pg_ledger.completed_since(point)) == ["completed after the point"]
    finally:
        await pg.execute("DELETE FROM loom.erasure_ledger WHERE org = $1", org)


async def test_a_clickhouse_restore_requeues_an_erasure_abandoned_since_the_point_and_a_recovery_pass_completes_it(
    control_plane_url: str, mint_test_token: Any, stores: Any, ch_client: Any
) -> None:
    """A user's erasure is registered after the copy and its Postgres ledger row is marked
    abandoned (out of attempts); ClickHouse is put back and holds no ledger row of it. The
    reconcile leaves the erasure to the recovery worker: ClickHouse's row reads
    `in_progress` under the worker's actor and the Postgres row reads open. The worker's
    pass on that row completes it: no row of the org holds the user's text and the
    Postgres row reads completed. A session erasure of the org abandoned after the point
    and requested seven days before the run is not requeued: ClickHouse holds no row of
    it and its Postgres row reads abandoned. Nor is a second session erasure of the org
    with no terminal state, requested six days and two hours before the run: ClickHouse
    holds no row of it and its Postgres row reads neither abandoned nor completed. The
    run names both under its line of the erasures requested before the days the recovery
    worker resumes."""
    from server.core import pg
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app.saga import RECOVERY_WORKER_ACTOR, begin_erasure
    from server.erasure.store import ledger as erasure_ledger
    from server.erasure.store import pg_ledger
    from server.erasure.workers import recovery

    o = _Org(control_plane_url, mint_test_token)
    await o.set("u1", "k1", f"alpha: {_SECRET}")
    await _settled(o.org)
    backup = _ch_copy(ch_client, o.org, _CH_TABLES)
    point = datetime.now(UTC)
    await asyncio.sleep(1)  # the point is before everything below, at a second's grain
    # Registered in this process, no step run: the row an abandonment leaves in Postgres.
    request = ErasureRequestInput(
        org=o.org, scope_type="user_id", scope_value="u1", requester="drill"
    )
    _input, _row, erasure_id, _now = await begin_erasure(request)
    await pg_ledger.abandon(o.org, erasure_id, datetime.now(UTC))
    # A session erasure the recovery worker resumes no longer: its ledger row alone,
    # requested seven days before the run and abandoned after the point.
    older = str(uuid.uuid4())
    await pg_ledger.record(
        {
            "org": o.org,
            "id": older,
            "scope_type": "session",
            "scope_value": json.dumps({"namespace": "a", "session_id": "s1"}),
            "requested_at": datetime.now(UTC) - timedelta(days=7),
        }
    )
    await pg_ledger.abandon(o.org, older, datetime.now(UTC))
    # A second one with no terminal state, its ledger row alone: requested past the days
    # the worker resumes a session erasure, and inside the seven after which ClickHouse's
    # TTL drops a session's row.
    unended = str(uuid.uuid4())
    await pg_ledger.record(
        {
            "org": o.org,
            "id": unended,
            "scope_type": "session",
            "scope_value": json.dumps({"namespace": "a", "session_id": "s2"}),
            "requested_at": datetime.now(UTC) - timedelta(days=6, hours=2),
        }
    )

    async def marks(of: str = erasure_id) -> tuple[bool, bool]:
        """Whether the Postgres ledger row reads abandoned, and completed."""
        row = await pg.fetchrow(
            "SELECT abandoned_at, completed_at FROM loom.erasure_ledger WHERE org = $1 AND id = $2",
            o.org,
            uuid.UUID(of),
        )
        return row["abandoned_at"] is not None, row["completed_at"] is not None

    def ledger_rows(of: str = erasure_id) -> list[tuple[str, str]]:
        return ch_client.query(
            "SELECT toString(status), actor FROM loom.erasure_requests FINAL "
            "WHERE org = {o:String} AND id = {id:UUID}",
            settings=_SEQUENTIAL,
            parameters={"o": o.org, "id": of},
        ).result_rows

    assert await marks() == await marks(older) == (True, False)
    assert await marks(unended) == (False, False)
    _ch_put_back(ch_client, o.org, backup)
    assert ledger_rows() == [] and _ch_text(ch_client, o.org, _SECRET) > 0

    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            rc = await _reconcile_clickhouse(point, stores, o.org)
    finally:
        sys.stdout.write(said.getvalue())
    assert rc == 0, f"orgs that hold source worker rows: {worker_history_orgs(ch_client)}"
    assert ledger_rows() == [("in_progress", RECOVERY_WORKER_ACTOR)]
    assert await marks() == (False, False)
    assert ledger_rows(older) == [] and await marks(older) == (True, False)
    assert ledger_rows(unended) == [] and await marks(unended) == (False, False)
    # The listing is the whole database's: the two are named after its line, in the
    # block the next line of the listing ends.
    _before, line, after = said.getvalue().partition(
        "  erasures requested before the days the recovery worker resumes: "
    )
    assert line, said.getvalue()
    named = after.partition("  redactions to run again: ")[0]
    for erasure, session_id in ((older, "s1"), (unended, "s2")):
        scope = json.dumps({"namespace": "a", "session_id": session_id})
        assert f"    erasure {erasure}: org {o.org}, session {scope}\n" in named
    await pg.execute(
        "DELETE FROM loom.erasure_ledger WHERE org = $1 AND id = ANY($2::uuid[])",
        o.org,
        [uuid.UUID(older), uuid.UUID(unended)],
    )

    # The worker resumes a row whose last checkpoint is older than its threshold.
    async def stuck() -> list[Any]:
        rows = await erasure_ledger.list_stuck_in_progress(
            stale_threshold_seconds=0, max_attempts=5, batch_size=100_000, ch=stores
        )
        return [r for r in rows if str(r["id"]) == erasure_id]

    (row,) = await eventually(stuck, description="the requeued erasure's row past the threshold")
    result = recovery.RecoveryResult()
    assert await recovery._recover_one(row=row, cfg=recovery.RecoveryConfig(), result=result)
    assert (result.completed, result.errors) == (1, [])
    assert _ch_text(ch_client, o.org, _SECRET) == 0
    assert await marks() == (False, True)


async def test_a_reconcile_cut_off_at_a_group_removal_is_run_again(
    erased: _Erased, stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first user's erasure takes them out of the group both users are in and off the
    opt-out entry they added to the collection the second user made, and the second user's
    group removal is cut off, before the step that takes them off that collection. The
    group's version and the collection's registry row keep the date of their last writer,
    so the next runs count no write after the second erasure and complete it."""
    from server.core import pg_groups

    _stops_once(monkeypatch, pg_groups, "remove_member", "u2", at=2)
    rc, said = await _ran(erased.point, stores)
    assert rc == 1 and f"erasure {erased.ids['u1']} (user_id): completed" in said
    assert f"erasure {erased.ids['u2']} (user_id): failed" in said
    rc, said = await _ran(erased.point, stores, apply=False)
    assert rc == 0, said
    rc, said = await _ran(erased.point, stores)
    assert rc == 0 and _completed(erased, said)
    assert await erased.named() == 0


async def test_a_reconcile_cut_off_between_a_users_revokes_and_their_given_grants_is_run_again(
    erased: _Erased, stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first user's grant step revokes their grant and is cut off before it reaches the
    grants they gave, so the revoked row still names them and its step has no mark. A
    revoke by an erasure keeps the row's date, so the next runs count no write after that
    erasure and complete it."""
    from server.identity.app import grants

    _stops_once(monkeypatch, grants, "forget_granter", "u1", at=1)
    rc, said = await _ran(erased.point, stores)
    assert rc == 1 and f"erasure {erased.ids['u1']} (user_id): failed" in said
    assert f"erasure {erased.ids['u2']} (user_id): completed" in said
    rc, said = await _ran(erased.point, stores, apply=False)
    assert rc == 0, said
    rc, said = await _ran(erased.point, stores)
    assert rc == 0 and _completed(erased, said)
    assert await erased.named() == 0


@pytest.mark.parametrize("rewritten", [False, True])
async def test_a_writers_group_and_grant_after_an_erasure_still_refuse_the_reconcile(
    erased: _Erased, stores: Any, monkeypatch: pytest.MonkeyPatch, rewritten: bool
) -> None:
    """A writer adds the second user to a group and gives them a grant after their erasure
    completed: running that erasure again would undo both, so the reconcile refuses and
    names it, and not the first user's, on a dry run and on an `--apply` run, which
    changes no row naming either user. With `rewritten`, a first run already took the
    first user out of the group both were in and was cut off at the second user's
    removal: the writer's group still counts."""
    from datetime import timedelta

    from server.core import pg, pg_grants, pg_groups

    o = erased.o
    if rewritten:
        _stops_once(monkeypatch, pg_groups, "remove_member", "u2", at=2)
        rc, _ = await _ran(erased.point, stores)
        assert rc == 1
    # The check counts a write from the second after the erasure's completion, as the
    # ledger keeps whole seconds: the writer writes once Postgres's clock is past it.
    bound = erased.completed["u2"] + timedelta(seconds=1)

    async def past_the_bound() -> bool:
        return bool(await pg.fetchval("SELECT clock_timestamp() > $1::timestamptz", bound))

    await eventually(past_the_bound, description="the second after the erasure completed")
    await pg_groups.write_group({"org": o.org, "group_id": "late", "members": ["user:u2"]})
    await pg_grants.write(
        [
            {
                "org": o.org,
                "namespace": f"late-{o.ns}",
                "subject": "user:u2",
                "role": "viewer",
                "granted_by": "drill-admin",
                "expires_at": None,
                "reason": "",
            }
        ]
    )
    rc, said = await _ran(erased.point, stores, apply=False)
    assert rc == 2
    assert f"{erased.ids['u2']} (user_id, " in said
    assert f"{erased.ids['u1']} (user_id, " not in said
    if not rewritten:
        # The writer's group and grant; the rows the restore put back are dated before it.
        assert f"{erased.ids['u2']} (user_id, 2 rows)" in said
    # An `--apply` run refuses the same way, before it writes.
    named = await erased.named()
    rc, said = await _ran(erased.point, stores)
    assert rc == 2 and f"{erased.ids['u2']} (user_id, " in said
    assert await erased.named() == named
