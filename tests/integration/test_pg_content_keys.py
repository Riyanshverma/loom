"""Under the Postgres authority a stored memory row is sealed under its memory's content key
(storage-authority.md, "Content keys"): a commit stores its rows sealed under a key
Postgres made, every reader serves the content sealed in a head or revision, a redaction
stores the cleared values sealed, an erasure page deletes the key of each memory it leaves
no row of, in its transaction, and the org's retirement then deletes the wrap the key sits
under and the wraps table's rewrite leaves no page holding that wrap; the boot seals the
rows stored plain once and leaves no page holding their content."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import pg
from server.core.seal import SEALED
from server.erasure.store import consent, exports, steps_pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app.use_guidance import procedure_status_for_row
from server.memory.domain.sealed_memory import seal_row
from server.memory.store import pg_memory
from server.memory.store.reads import _GUIDANCE_COLUMNS
from tests.integration._eventually import eventually
from tests.integration._pg_database import own_database
from tests.integration._review_rule import rules_off
from tests.integration._stored_memory import seal_as_boot, stored_rows
from tests.integration.test_pg_head_readers import _READERS

pytestmark = pytest.mark.asyncio

KEY = ("o", "n", "a", "u1", "s1", "k")
OTHER = ("o", "n", "a", "u1", "s2", "j")
HIGH = ("o", "n", "a", "u2", "s1", "h")
PROCEDURE = ("o", "n", "a", "u1", "s1", "p")
MEMORY_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
OTHER_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
HIGH_ID = uuid.UUID("00000000-0000-4000-8000-000000000003")
PROCEDURE_ID = uuid.UUID("00000000-0000-4000-8000-000000000004")
CREATED = datetime(2026, 1, 2, 3, 4, 5)
SHA = "c" * 64
PROCEDURE_BODY = '{"run_stats": {"total": 3}, "template": false}'


@pytest.fixture
async def dsn() -> AsyncIterator[str]:
    """A database its role owns, which is no superuser, as on a managed service."""
    async with own_database(owner=True) as d:
        yield d


@pytest.fixture
async def plain(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A session with four memories stored plain, as a build before content keys stored
    them, which no reader opens until the boot seals them."""
    import asyncpg

    c = await asyncpg.connect(dsn)

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        # An error is answered as `pg.transaction` answers it: a lock timeout is an outage.
        try:
            async with c.transaction():
                yield c
        except Exception as e:
            pg.raise_if_unavailable_on(c, e)
            raise

    try:
        await pg.init_connection(c)
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "fetch", c.fetch)
        monkeypatch.setattr(pg, "fetchrow", c.fetchrow)
        monkeypatch.setattr(pg, "fetchval", c.fetchval)
        monkeypatch.setattr(pg, "transaction", transaction)
        monkeypatch.setattr(pg, "durable_transaction", transaction)
        await _memory(c, KEY, MEMORY_ID, seq=1, evidence="seen in the logs")
        await _memory(c, OTHER, OTHER_ID, seq=2, value="x" * 50, concepts=["c"])
        await _memory(c, HIGH, HIGH_ID, seq=3, sensitivity="high", entities=["Alice"])
        await _memory(
            c,
            PROCEDURE,
            PROCEDURE_ID,
            seq=4,
            memory_type="procedural",
            value=PROCEDURE_BODY,
            value_json=PROCEDURE_BODY,
        )
        yield c
    finally:
        await c.close()


@pytest.fixture
async def conn(plain: Any) -> Any:
    """The four memories sealed as the boot seals them, each under a key Postgres made."""
    assert await seal_as_boot(plain) == 8
    return plain


async def _memory(
    conn: Any, key: tuple[str, ...], memory_id: uuid.UUID, *, seq: int, **over: Any
) -> None:
    """A head and its journal row as a commit stores them, with a delivery pointing at that
    row, parked or due."""
    org, namespace, agent, user_id, session_id, memory_key = key
    row = pg_memory.sparse_row(
        pg_memory.encode_row(
            {
                **dict(
                    zip(("org", "namespace", "agent", "user_id", "session_id"), key, strict=False)
                ),
                "memory_key": memory_key,
                "memory_id": str(memory_id),
                "memory_type": "semantic",
                "value": f"value of {memory_key}",
                "value_json": "{}",
                "confidence": 0.9,
                "version": 3,
                "actor": "user:a",
                "source_class": "user",
                "content_sha256": SHA,
                "created_at": CREATED,
                "updated_at": CREATED,
                **over,
            }
        )
    )
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, 3, $8, $9, $10)",
        *key,
        memory_id,
        seq,
        SHA,
        row,
    )
    committed_at = await conn.fetchval("SELECT now()")
    await conn.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) VALUES "
        "($1, $2, $3, $4, $5, $6, $7, $8, $9, 3, $10, 'user:a', 'user', '', $11)",
        org,
        namespace,
        seq,
        committed_at,
        user_id,
        agent,
        session_id,
        memory_key,
        memory_id,
        SHA,
        {"row": pg_memory.slim_row(row), "audit": {}},
    )
    # The first memory's delivery is parked, the others' are due.
    lease = "'infinity'" if seq == 1 else "now() - interval '1 second'"
    await conn.execute(
        "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
        f"fenced_until, committed_at) VALUES ($1, $2, $3, $4, {lease}, now(), $5)",
        org,
        namespace,
        seq,
        pg_memory.MEMORY_ROW,
        committed_at,
    )


# Text of the four memories, which no stored row holds plain once they are sealed.
_TEXT = ("value of k", "seen in the logs", "value of h", "Alice", "xxxxxxxxxx", "run_stats")
# The content each memory's rows hold sealed, by memory id: the fields the fixture set, and
# the rest at their defaults, which a sparse row leaves out.
_DEFAULTS = {"value_json": "{}", "evidence": "", "entities": [], "concepts": []}
_CONTENT = {
    str(MEMORY_ID): {"value": "value of k", "evidence": "seen in the logs"},
    str(OTHER_ID): {"value": "x" * 50, "concepts": ["c"]},
    str(HIGH_ID): {"value": "value of h", "entities": ["Alice"]},
    str(PROCEDURE_ID): {"value": PROCEDURE_BODY, "value_json": PROCEDURE_BODY},
}
# The content fields a reader serves where it serves fewer than a row's (a value read as
# `value_text`); the others serve every one.
_SERVED = {
    "parked_heads": ("value_text",),
    "export_memory_heads": ("value",),
    "heads_at_values": ("entities",),
    "head reader guidance_heads": (),
}
# The whole answer of a reader whose rows name no memory id.
_ANSWERS = {
    "chunk_heads": {
        ("n", "a", "u1", "k"): [("value of k", "semantic")],
        ("n", "a", "u2", "h"): [("value of h", "semantic")],
    },
    "high_entities_by_ids": {str(HIGH_ID): ["Alice"]},
    # A procedure's whole body, opened; another head's row is not.
    "guidance_heads of a procedure": {KEY: None, PROCEDURE: PROCEDURE_BODY},
}


def _rows(answer: Any) -> Iterator[Mapping[str, Any]]:
    """Every row of a read's answer that names a memory id: a mapping, a model, a dataclass
    or a named tuple, at any depth."""
    if hasattr(answer, "model_dump"):
        answer = answer.model_dump()
    elif dataclasses.is_dataclass(answer) and not isinstance(answer, type):
        answer = dataclasses.asdict(answer)
    elif hasattr(answer, "_asdict"):
        answer = answer._asdict()
    if isinstance(answer, Mapping):
        if "memory_id" in answer:
            yield answer
        for value in answer.values():
            yield from _rows(value)
    elif isinstance(answer, list | tuple):
        for value in answer:
            yield from _rows(value)


def _assert_opened(reader: str, answer: Any) -> None:
    """A read's answer serves each memory's content as its rows hold it sealed, field by
    field: a field the fixture set is served at its value, and one at its default may be
    left out."""
    if reader in _ANSWERS:
        assert answer == _ANSWERS[reader], (reader, answer)
        return
    rows = list(_rows(answer))
    assert rows, (reader, answer)
    for row in rows:
        written = _CONTENT[str(row["memory_id"])]
        content = {**_DEFAULTS, **written}
        for field in _SERVED.get(reader, ("value", *_DEFAULTS)):
            name = "value" if field == "value_text" else field
            if name in written or field in row:
                assert row[field] == content[name], (reader, row["memory_id"], field, row)


async def _claimed(conn: Any) -> list[dict[str, Any]]:
    claimed = await pg_memory.claim_due(10, refused=[])
    # Due again, for the read after the seal.
    await conn.execute(
        "UPDATE loom.memory_deliveries SET lease_until = now() - interval '1 s' "
        "WHERE lease_until <> 'infinity'"
    )
    return sorted((c.row for c in claimed), key=lambda r: r["memory_key"])


async def _procedure_fields() -> dict[Any, Any]:
    heads = await pg_memory.guidance_heads([KEY, PROCEDURE], _GUIDANCE_COLUMNS)
    return {key: head.get("procedure_fields") for key, head in heads.items()}


async def _locked(conn: Any) -> dict[Any, dict[str, Any]]:
    async with conn.transaction():
        _generations, heads = await pg_memory._judge(conn, [], [KEY, OTHER])
        return heads


async def _captured(conn: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    captured: list[dict[str, Any]] = []

    class _Policy:
        async def record_postgres(self, _conn: Any, rows: Any, **_scope: Any) -> list[Any]:
            captured.extend(dict(r) for r in rows)
            return []

        async def insert_clickhouse(self, _ch: Any, rows: Any) -> None:
            assert rows == []

    monkeypatch.setattr(consent, "_policy", _Policy())
    ids = [MEMORY_ID, OTHER_ID]
    async with conn.transaction():
        await steps_pg._capture_history(
            conn,
            steps_pg._page_where("r."),
            steps_pg._page_where(""),
            ["o", ["n", "n"], ids],
            None,
        )
    return sorted(captured, key=lambda r: (r["memory_key"], "version" in r, str(r)))


_CONTENT_READERS: dict[str, Callable[[Any, pytest.MonkeyPatch], Awaitable[Any]]] = {
    **{
        f"head reader {name}": (lambda c, _m, read=read: read(c)) for name, read in _READERS.items()
    },
    "heads_by_keys within max_value_chars": lambda c, _m: pg_memory.heads_by_keys(
        [KEY, OTHER], max_value_chars=20
    ),
    "parked_heads": lambda c, _m: pg_memory.parked_heads("o", None, after=None, limit=10),
    "high_entities_by_ids": lambda c, _m: pg_memory.high_entities_by_ids(
        "o", "n", [str(HIGH_ID), str(MEMORY_ID)]
    ),
    "heads_at_values": lambda c, _m: pg_memory.heads_at_values(
        "o", "n", [(str(HIGH_ID), SHA), (str(MEMORY_ID), SHA)]
    ),
    "chunk_heads": lambda c, _m: pg_memory.chunk_heads(
        "o", [("n", "a", "u1", "k"), ("n", "a", "u2", "h")], servable=False
    ),
    "revisions_since": lambda c, _m: pg_memory.revisions_since("o", "n", 0, 10),
    "guidance_heads of a procedure": lambda c, _m: _procedure_fields(),
    "claim_due": lambda c, _m: _claimed(c),
    "the commit's locked heads": lambda c, _m: _locked(c),
    "export_memory_heads": lambda c, _m: exports.export_memory_heads(
        "o", "namespace", "n", include_tombstoned=False, limit=10
    ),
    "the erasure's history capture": _captured,
}


@pytest.mark.parametrize("reader", sorted(_CONTENT_READERS))
async def test_a_reader_serves_the_content_sealed_in_its_rows(
    conn: Any, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    stored = await conn.fetch("SELECT row::text FROM loom.memory_current")
    assert not any(c in r["row"] for r in stored for c in _TEXT)
    _assert_opened(reader, await _CONTENT_READERS[reader](conn, monkeypatch))


async def test_a_reader_refuses_a_row_stored_plain(plain: Any) -> None:
    """The boot seals every row stored plain before anything serves; a read of one fails."""
    with pytest.raises(RuntimeError, match="a row stored plain was read; the boot seal"):
        await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)


async def test_a_value_length_filter_reads_a_sealed_heads_value_len(conn: Any) -> None:
    heads = await pg_memory.heads_by_keys([KEY, OTHER], max_value_chars=20)
    assert {h["memory_key"] for h in heads.values()} == {"k"}


async def test_a_revision_read_from_history_opens_its_sealed_row(conn: Any) -> None:
    head = await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)
    assert head is not None
    found = await pg_memory.revisions_at("o", "n", [pg_memory._hydrate(head)])
    assert found[(str(MEMORY_ID), 3)].value == "value of k"


async def test_a_sealed_procedure_classifies_from_its_opened_body(conn: Any) -> None:
    heads = await pg_memory.guidance_heads([PROCEDURE], _GUIDANCE_COLUMNS)
    status = procedure_status_for_row(heads[PROCEDURE] | {"memory_type": "procedural"})
    assert status == "exercised"


async def test_a_redaction_stores_the_cleared_values_sealed(conn: Any) -> None:
    await pg_memory.redact(
        KEY,
        str(MEMORY_ID),
        3,
        when=CREATED,
        reason_blob="",
        head=(str(MEMORY_ID), 3),
        delivered=[],
        profiles=[],
    )
    for table, column in (("memory_current", "row"), ("memory_journal", "payload->'row'")):
        row = await conn.fetchval(
            f"SELECT {column} FROM loom.{table} WHERE org = 'o' AND memory_id = $1", MEMORY_ID
        )
        assert SEALED in row and "value" not in row and "seen in the logs" not in str(row)
        assert row["value_len"] == len(pg_memory.REDACTED_VALUE)
        (opened,) = await stored_rows(conn, table, "org = 'o' AND memory_id = $1", MEMORY_ID)
        assert opened["row"]["value"] == pg_memory.REDACTED_VALUE
        assert opened["row"]["evidence"] == "" and opened["row"]["redacted_at"]
    head = await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)
    assert head is not None and head["value"] == pg_memory.REDACTED_VALUE
    # The other memories keep their content.
    other = await pg_memory.head_by_key(OTHER, scope=WHOLE_NAMESPACE)
    assert other is not None and other["value"] == "x" * 50


async def test_a_sealed_row_read_without_its_key_fails(conn: Any) -> None:
    await conn.execute("DELETE FROM loom.content_keys WHERE key_id = $1", MEMORY_ID)
    with pytest.raises(RuntimeError, match="without its content key"):
        await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)


@pytest.mark.parametrize("reader", ["heads_on_connection", "_judge"])
async def test_a_locked_read_that_waited_on_a_sealing_commit_opens_its_row(
    conn: Any, dsn: str, reader: str
) -> None:
    """A row lock that waits on the commit that writes a new memory at the key, sealed
    under a key it inserts, returns the sealed row, whose key the statement's snapshot,
    taken before that commit, lacks."""
    import asyncpg

    from server.core import content_keys

    async def read() -> dict[Any, dict[str, Any]]:
        if reader == "heads_on_connection":
            return await pg_memory.heads_on_connection(conn, [KEY], lock=True)
        _generations, heads = await pg_memory._judge(conn, [], [KEY])
        return heads

    before = await read()
    new_id = uuid.uuid4()
    writer = await asyncpg.connect(dsn)
    try:
        await pg.init_connection(writer)
        sealing = writer.transaction()
        await sealing.start()
        keys = await content_keys.keys_for(writer, [("o", "n", new_id)])
        (stored,) = await stored_rows(writer, "memory_current", "memory_id = $1", MEMORY_ID)
        row = {**stored["row"], "memory_id": str(new_id)}
        await writer.execute(
            "UPDATE loom.memory_current SET memory_id = $2, row = $3 "
            "WHERE org = 'o' AND memory_id = $1",
            MEMORY_ID,
            new_id,
            seal_row(row, keys["o", "n", new_id]),
        )
        async with conn.transaction():
            reading = asyncio.create_task(read())
            await eventually(
                lambda: writer.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = $1 AND NOT granted)",
                    conn.get_server_pid(),
                ),
                max_wait=10,
                interval=0.01,
                description="the read waits for the sealing commit's row lock",
            )
            await sealing.commit()
            heads = await asyncio.wait_for(reading, 10)
    finally:
        await writer.close()
    assert heads[KEY] == {**before[KEY], "memory_id": str(new_id)}


async def _keys(conn: Any) -> set[tuple[str, uuid.UUID]]:
    rows = await conn.fetch("SELECT namespace, key_id FROM loom.content_keys")
    return {(r["namespace"], r["key_id"]) for r in rows}


@pytest.fixture
def erase(conn: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Awaitable[None]]:
    """Runs an erasure's pages on `conn`; the history capture, which a user's scope also
    sends to ClickHouse, is the readers' case above."""

    async def no_capture(*_args: Any) -> None:
        return None

    monkeypatch.setattr(steps_pg, "_capture_history", no_capture)

    async def run(names: list[str], user_id: str | None, on: Any = conn) -> None:
        last = False
        while not last:
            _, _, last = await steps_pg._erase_page(on, "o", names, user_id, 1000)

    return run


async def test_a_namespace_erasure_deletes_its_keys_and_spares_a_restored_copys(
    conn: Any, erase: Callable[..., Awaitable[None]]
) -> None:
    # A namespace restored from this one keeps the memory id, under a key of its own.
    copy = ("o", "copy", "a", "u1", "s1", "k")
    await _memory(conn, copy, MEMORY_ID, seq=1)
    await seal_as_boot(conn)
    await erase(["n"], None)
    assert await _keys(conn) == {("copy", MEMORY_ID)}
    head = await pg_memory.head_by_key(copy, scope=WHOLE_NAMESPACE)
    assert head is not None and head["value"] == "value of k"


async def test_a_user_erasure_keeps_the_key_another_identitys_row_holds(
    conn: Any, erase: Callable[..., Awaitable[None]]
) -> None:
    # Another user's head of the first memory, which the first user's erasure leaves.
    theirs = ("o", "n", "a", "u3", "s1", "k")
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "SELECT org, namespace, agent, 'u3', session_id, memory_key, memory_id, version, 9, "
        "content_sha256, row FROM loom.memory_current WHERE memory_id = $1",
        MEMORY_ID,
    )
    await erase([], "u1")
    assert await _keys(conn) == {("n", MEMORY_ID), ("n", HIGH_ID)}
    head = await pg_memory.head_by_key(theirs, scope=WHOLE_NAMESPACE)
    assert head is not None and head["value"] == "value of k"


class _StopAfterKeys(Exception):
    pass


class _StopsAfterKeys:
    """`conn`, failing its transaction right after the page's key delete."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.seen: set[tuple[str, uuid.UUID]] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def execute(self, sql: str, *args: Any) -> Any:
        done = await self._conn.execute(sql, *args)
        if sql == steps_pg.DELETE_CONTENT_KEYS_SQL:
            self.seen = await _keys(self._conn)
            raise _StopAfterKeys
        return done


async def test_an_erasure_page_deletes_the_keys_in_its_transaction(
    conn: Any, erase: Callable[..., Awaitable[None]]
) -> None:
    before = await _keys(conn)
    stopping = _StopsAfterKeys(conn)
    with pytest.raises(_StopAfterKeys):
        await erase(["n"], None, on=stopping)
    # Gone inside the page's transaction, back with its rollback.
    assert stopping.seen == set()
    assert await _keys(conn) == before
    assert await conn.fetchval("SELECT count(*) FROM loom.memory_current") == 4


async def _commit(conn: Any, row: dict[str, Any]) -> None:
    from server.memory.store.pg_publish import audit_row_for

    # The fixture's revisions took seqs 1 to 4.
    await conn.execute(
        "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ('o', 'n', 4) "
        "ON CONFLICT DO NOTHING"
    )
    await pg_memory.commit_versions(
        [row],
        [audit_row_for(row, request_id="", writer="")],
        writer="human:test",
        rules=rules_off([row]),
        protection=frozenset(),
    )


async def test_a_commit_stores_its_rows_sealed_under_a_key_postgres_made(conn: Any) -> None:
    head = await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)
    assert head is not None
    before = await _keys(conn)
    # A new memory under the key, which has no content key yet.
    new_id = uuid.uuid4()
    await _commit(
        conn, {**head, "memory_id": str(new_id), "value": "the written value", "version": 4}
    )
    stored = await conn.fetch(
        "SELECT row FROM loom.memory_current WHERE memory_id = $1 UNION ALL "
        "SELECT payload->'row' FROM loom.memory_journal WHERE memory_id = $1",
        new_id,
    )
    assert len(stored) == 2
    assert all(SEALED in r["row"] and "value" not in r["row"] for r in stored)
    key = await conn.fetchval("SELECT key FROM loom.content_keys WHERE key_id = $1", new_id)
    assert len(key) == 32
    written = await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)
    assert written is not None and written["value"] == "the written value"
    # The memory's next commit seals under the same key.
    await _commit(conn, {**written, "value": "written again", "version": 5})
    assert await _keys(conn) == {*before, ("n", new_id)}


async def _pages_holding(admin: Any, table: str, needle: bytes) -> int:
    """How many heap pages of `table`, or of its partitions, hold `needle`, live or in a
    dead row (pageinspect, which a superuser reads)."""
    await admin.execute("CREATE EXTENSION IF NOT EXISTS pageinspect")
    leaves = [table]
    kind = await admin.fetchval(
        "SELECT relkind::text FROM pg_class WHERE oid = $1::regclass", table
    )
    if kind == "p":
        found = await admin.fetch(
            "SELECT relid::regclass::text AS leaf FROM pg_partition_tree($1::regclass) "
            "WHERE isleaf",
            table,
        )
        leaves = [r["leaf"] for r in found]
    pages = 0
    for leaf in leaves:
        pages += await admin.fetchval(
            "SELECT count(*) FROM generate_series(0, pg_relation_size($1::regclass) "
            "/ current_setting('block_size')::int - 1) AS b "
            "WHERE position($2::bytea IN get_raw_page($1::text, b::int)) > 0",
            leaf,
            needle,
        )
    return pages


@pytest.fixture
async def admin(dsn: str) -> AsyncIterator[Any]:
    """A superuser's session on the test's database, which its role owns."""
    import asyncpg

    from tests.integration._pg_database import with_database

    name = dsn.rsplit("/", 1)[-1]
    session = await asyncpg.connect(with_database(os.environ["LOOM_PG_DSN"], name))
    try:
        yield session
    finally:
        await session.close()


def _sessions_on(dsn: str) -> Callable[..., Any]:
    """`pg.dedicated` on the test's database: a session of its own each time, its statement
    timeout a startup value."""
    import asyncpg

    @contextlib.asynccontextmanager
    async def dedicated(*, statement_timeout_ms: int = 0, **_kw: Any) -> AsyncIterator[Any]:
        timeout = {"statement_timeout": str(statement_timeout_ms)}
        session = await asyncpg.connect(dsn, server_settings=timeout)
        try:
            await pg.init_connection(session)
            yield session
        finally:
            await session.close()

    return dedicated


async def _generations(conn: Any, org: str = "o") -> list[int]:
    return list(
        await conn.fetchval(
            "SELECT array_agg(generation ORDER BY generation) FROM loom.content_key_wraps "
            "WHERE org = $1",
            org,
        )
        or []
    )


async def _owe(conn: Any, org: str = "o") -> None:
    await conn.execute(
        "UPDATE loom.content_key_retirements SET owed_since = now() WHERE org = $1", org
    )


async def _retire(org: str = "o") -> Counter[str]:
    """Claim `org`'s retirement and step it to its end, as the worker's turns do."""
    from server.erasure.store import key_retirement
    from server.erasure.workers import content_key_retire

    outcome: Counter[str] = Counter()
    heap, _ = await key_retirement.heap_order(org)
    assert await key_retirement.claim(org, heap)
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    return outcome


async def test_after_an_erasure_its_orgs_retirement_leaves_no_page_holding_the_old_wrap(
    conn: Any,
    admin: Any,
    dsn: str,
    erase: Callable[..., Awaitable[None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The erasure deletes the namespace's keys and marks the org; the retirement re-wraps
    the org's live keys under generation 2 and deletes wrap 1, and the wraps table's rewrite
    drops it from the file: the dead keys under it cannot be unwrapped, and the saga's
    `keys_retired` turns true then. A later retirement leaves it true."""
    from server.erasure.store import key_tables, mutations, pg_ledger

    monkeypatch.setattr(pg, "dedicated", _sessions_on(dsn))
    # A namespace restored from this one keeps the memory id, under a key of its own.
    copy = ("o", "copy", "a", "u1", "s1", "k")
    await _memory(conn, copy, MEMORY_ID, seq=1)
    await seal_as_boot(conn)
    wrap = bytes(
        await conn.fetchval(
            "SELECT key FROM loom.content_key_wraps WHERE org = 'o' AND generation = 1"
        )
    )
    sagas = {}
    for scope in ("empty", "n"):
        sagas[scope] = str(uuid.uuid4())
        await conn.execute(
            "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, requested_at) "
            "VALUES ('o', $1, 'namespace', $2, now())",
            uuid.UUID(sagas[scope]),
            scope,
        )
        with mutations.saga_scope(sagas[scope]):
            await erase([scope], None)
    assert await _keys(conn) == {("copy", MEMORY_ID)}
    # A saga that deleted no key has nothing to wait for; the other waits for generation 1.
    assert await pg_ledger.keys_retired("o", sagas["empty"])
    assert not await pg_ledger.keys_retired("o", sagas["n"])
    assert await pg_ledger.keys_retired("o", str(uuid.uuid4())) is None
    outcome = await _retire()
    assert outcome["retired"] == 1 and outcome["heap_pages"] == 1
    assert await _generations(conn) == [2]
    # Deleted, wrap 1 is still in the table's dead row until the table is rewritten.
    assert await _pages_holding(admin, "loom.content_key_wraps", wrap) == 1
    assert not await pg_ledger.keys_retired("o", sagas["n"])
    assert await key_tables.owed() == [key_tables.WRAPS]
    assert await key_tables.rewrite(key_tables.WRAPS) == "rewritten"
    assert await _pages_holding(admin, "loom.content_key_wraps", wrap) == 0
    assert await key_tables.owed() == []
    assert await pg_ledger.keys_retired("o", sagas["n"])
    head = await pg_memory.head_by_key(copy, scope=WHOLE_NAMESPACE)
    assert head is not None and head["value"] == "value of k"
    # The next retirement deletes wrap 2 before any rewrite: the receipt stays true.
    await _owe(conn)
    await _retire()
    assert await _generations(conn) == [3]
    assert await pg_ledger.keys_retired("o", sagas["n"])
    head = await pg_memory.head_by_key(copy, scope=WHOLE_NAMESPACE)
    assert head is not None and head["value"] == "value of k"


async def test_a_claim_waits_out_an_insert_and_an_insert_after_it_lands_under_its_wrap(
    conn: Any, dsn: str
) -> None:
    """An insert holds its org's content key lock shared: a claim that finds it taken gives
    up within its lock timeout, without the insert waiting on it, and claims once the insert
    committed. A claim in flight holds the lock alone: an insert waits for its commit and
    wraps its key under the claim's new generation."""
    import asyncpg

    from server.core import content_keys
    from server.erasure.store import key_retirement

    await _owe(conn)
    inserter = await asyncpg.connect(dsn)
    claimer = await asyncpg.connect(dsn)
    try:
        await pg.init_connection(inserter)
        held = inserter.transaction()
        await held.start()
        first = uuid.uuid4()
        await content_keys.keys_for(inserter, [("o", "n", first)])
        with pytest.raises(key_retirement.LockWaited):
            await key_retirement.claim("o", False)
        assert await _generations(conn) == [1]
        await held.commit()
        assert await key_retirement.claim("o", False)
        assert await _generations(conn) == [1, 2]
        # The claim's statements held open on another org's first retirement.
        async with inserter.transaction():
            await content_keys.keys_for(inserter, [("p", "n", uuid.uuid4())])
        await _owe(conn, "p")
        claiming = claimer.transaction()
        await claiming.start()
        retiring = await claimer.fetchval(key_retirement._CLAIM, "p")
        await claimer.execute(key_retirement._LOCK_ALONE, "p")
        await claimer.execute(key_retirement._NEW_WRAP, "p", retiring + 1)
        later = uuid.uuid4()

        async def insert() -> None:
            async with inserter.transaction():
                await content_keys.keys_for(inserter, [("p", "n", later)])

        inserting = asyncio.create_task(insert())
        await asyncio.sleep(0.3)
        assert not inserting.done()
        await claiming.commit()
        await asyncio.wait_for(inserting, 10)
    finally:
        await inserter.close()
        await claimer.close()
    wrap = "SELECT wrap FROM loom.content_keys WHERE key_id = $1"
    assert await conn.fetchval(wrap, first) == 1
    assert await conn.fetchval(wrap, later) == 2


async def test_a_claim_leaves_an_org_whose_row_has_no_wrap_owed(conn: Any) -> None:
    """No write leaves a retirement row without a wrap, but a partial restore can: the claim
    finds no generation to retire and leaves the org owed, so the overdue gauge goes on
    counting it."""
    from server.erasure.store import key_retirement

    await _owe(conn)
    await conn.execute("DELETE FROM loom.content_key_wraps WHERE org = 'o'")
    assert not await key_retirement.claim("o", False)
    owed = "SELECT owed_since IS NOT NULL FROM loom.content_key_retirements WHERE org = 'o'"
    assert await conn.fetchval(owed)


@pytest.mark.parametrize("rolled_back", [True, False], ids=["rolled back", "committed"])
async def test_the_key_pass_waits_for_a_row_a_delete_holds_one_row_at_a_time(
    conn: Any, dsn: str, monkeypatch: pytest.MonkeyPatch, rolled_back: bool
) -> None:
    """A page re-wraps the rows no delete holds and names the held one; the row's wait gives
    up within its lock timeout while the delete runs, and after it re-wraps the row the
    delete rolled back, or finds none. The cursor moves once none of the page is left under
    the retired generation, and the retirement ends after it."""
    import asyncpg

    from server.erasure.store import key_retirement

    monkeypatch.setattr(key_retirement, "ROW_LOCK_TIMEOUT", "100ms")
    await _owe(conn)
    assert await key_retirement.claim("o", False)
    deleter = await asyncpg.connect(dsn)
    try:
        deleting = deleter.transaction()
        await deleting.start()
        await deleter.execute("DELETE FROM loom.content_keys WHERE key_id = $1", OTHER_ID)
        r = await key_retirement.next_in_progress([])
        assert r is not None and r.end_block is None and r.cursor is None
        _, held = await key_retirement.key_page(r)
        assert held == [("n", OTHER_ID)]
        wraps = await conn.fetch("SELECT key_id, wrap FROM loom.content_keys")
        assert {w["key_id"]: w["wrap"] for w in wraps} == {
            MEMORY_ID: 2,
            OTHER_ID: 1,
            HIGH_ID: 2,
            PROCEDURE_ID: 2,
        }
        with pytest.raises(key_retirement.LockWaited):
            await key_retirement.rewrap_held(r, held[0])
        await (deleting.rollback() if rolled_back else deleting.commit())
        await key_retirement.rewrap_held(r, held[0])
    finally:
        await deleter.close()
    r = await key_retirement.next_in_progress([])
    assert r is not None and r.cursor is None
    assert (await key_retirement.key_page(r))[1] == []
    r = await key_retirement.next_in_progress([])
    assert r is not None and r.cursor == ("n", PROCEDURE_ID)
    assert (await key_retirement.key_page(r))[1] is None
    await key_retirement.finish(r)
    assert await _generations(conn) == [2]
    left = await conn.fetch("SELECT key_id, wrap FROM loom.content_keys")
    assert {w["key_id"] for w in left} == {MEMORY_ID, HIGH_ID, PROCEDURE_ID} | (
        {OTHER_ID} if rolled_back else set()
    )
    assert {w["wrap"] for w in left} == {2}
    if rolled_back:
        for name, read in _READERS.items():
            _assert_opened(f"head reader {name}", await read(conn))


async def test_a_heap_walk_rewraps_its_pages_in_place_and_resumes_from_its_cursor(
    conn: Any,
) -> None:
    """An org with at least a key a heap page walks the heap: each page's rows are
    re-wrapped on their page (HOT), so the primary key does not grow, a turn cut after a
    page resumes from the stored cursor, and every key reads as before."""
    from server.core import content_keys
    from server.erasure.store import key_retirement

    refs = [("o", "bulk", uuid.UUID(int=i)) for i in range(1, 3001)]
    async with conn.transaction():
        before = await content_keys.keys_for(conn, refs)
    part = await conn.fetchval(key_retirement._PARTITION, "o")
    index_size = "SELECT pg_relation_size($1::regclass)"
    index = await conn.fetchval(index_size, f"{part}_pkey")
    await _owe(conn)
    heap, _ = await key_retirement.heap_order("o")
    assert heap
    assert await key_retirement.claim("o", heap)
    r = await key_retirement.next_in_progress([])
    assert r is not None and r.end_block is not None
    assert r.end_block > key_retirement.HEAP_PAGE_BLOCKS
    walked, held = await key_retirement.heap_page(r)
    assert walked.wal > 0 and held == []
    r = await key_retirement.next_in_progress([])
    assert r is not None and r.cursor_block == key_retirement.HEAP_PAGE_BLOCKS
    while r.end_block is not None and r.cursor_block < r.end_block:
        assert (await key_retirement.heap_page(r))[1] == []
        r = await key_retirement.next_in_progress([])
        assert r is not None
    under_one = "SELECT count(*) FROM loom.content_keys WHERE org = 'o' AND wrap = 1"
    assert await conn.fetchval(under_one) == 0
    # The walk ended in the file the claim read: the retirement ends with no key pass.
    assert await key_retirement.walked_in_place(r)
    await key_retirement.finish(r)
    await conn.execute("SELECT pg_stat_force_next_flush()")
    await conn.execute("SELECT pg_stat_clear_snapshot()")
    stats = await conn.fetchrow(
        "SELECT n_tup_upd, n_tup_hot_upd FROM pg_stat_user_tables "
        "WHERE schemaname = 'loom' AND relname = $1",
        part.removeprefix("loom."),
    )
    assert stats["n_tup_upd"] >= len(refs) and stats["n_tup_hot_upd"] == stats["n_tup_upd"]
    assert await conn.fetchval(index_size, f"{part}_pkey") == index
    assert await content_keys.stored_keys(conn, refs) == before


async def test_a_heap_walk_waits_for_held_rows_and_a_rewritten_partition_gets_a_key_pass(
    conn: Any, dsn: str, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heap page re-wraps the rows no delete holds and names the held one, and its cursor
    stays until the row is waited for; a partition rewritten during the walk can move a row
    behind the cursor, so its retirement runs the key pass before it deletes the wrap."""
    import asyncpg

    from server.core import content_keys
    from server.erasure.store import key_retirement
    from server.erasure.workers import content_key_retire

    monkeypatch.setattr(key_retirement, "ROW_LOCK_TIMEOUT", "100ms")
    refs = [("o", "bulk", uuid.UUID(int=i)) for i in range(1, 3001)]
    async with conn.transaction():
        before = await content_keys.keys_for(conn, refs)
    await _owe(conn)
    heap, _ = await key_retirement.heap_order("o")
    assert heap and await key_retirement.claim("o", heap)
    part = await conn.fetchval(key_retirement._PARTITION, "o")
    first = await conn.fetchval(
        f"SELECT key_id FROM {part} WHERE ctid < '(1,0)'::tid AND namespace = 'bulk' LIMIT 1"
    )
    deleter = await asyncpg.connect(dsn)
    try:
        deleting = deleter.transaction()
        await deleting.start()
        await deleter.execute("DELETE FROM loom.content_keys WHERE key_id = $1", first)
        r = await key_retirement.next_in_progress([])
        assert r is not None
        _, held = await key_retirement.heap_page(r)
        assert held == [("bulk", first)]
        r = await key_retirement.next_in_progress([])
        assert r is not None and r.cursor_block == 0
        with pytest.raises(key_retirement.LockWaited):
            await key_retirement.rewrap_held(r, held[0])
        await deleting.rollback()
        await key_retirement.rewrap_held(r, held[0])
    finally:
        await deleter.close()
    assert (await key_retirement.heap_page(r))[1] == []
    r = await key_retirement.next_in_progress([])
    assert r is not None and r.cursor_block == key_retirement.HEAP_PAGE_BLOCKS
    await admin.execute(f"VACUUM FULL {part}")
    outcome: Counter[str] = Counter()
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    assert outcome["retired"] == 1 and outcome["key_pages"] > 0
    assert await _generations(conn) == [2]
    assert await content_keys.stored_keys(conn, refs) == before


async def test_a_walk_restored_into_another_cluster_gets_a_key_pass(conn: Any) -> None:
    """A logical restore taken mid-walk brings the retirement row into another cluster,
    which can give the compacted partition the file number the claim recorded and leave a
    row the walk had not reached behind its cursor: the cluster's system identifier differs,
    so the retirement runs the key pass, which re-wraps that row, before it deletes the
    wrap."""
    from server.core import content_keys
    from server.core.seal import WRAP_MODE
    from server.erasure.store import key_retirement
    from server.erasure.workers import content_key_retire

    refs = [("o", "bulk", uuid.UUID(int=i)) for i in range(1, 3001)]
    async with conn.transaction():
        before = await content_keys.keys_for(conn, refs)
    await _owe(conn)
    heap, _ = await key_retirement.heap_order("o")
    assert heap and await key_retirement.claim("o", heap)
    r = await key_retirement.next_in_progress([])
    while r is not None and r.end_block is not None and r.cursor_block < r.end_block:
        assert (await key_retirement.heap_page(r))[1] == []
        r = await key_retirement.next_in_progress([])
    assert r is not None and await key_retirement.walked_in_place(r)
    # The restore: a row back under the old wrap, and the same file number in a cluster of
    # another system identifier.
    await conn.execute(
        f"UPDATE loom.content_keys k SET wrap = 1, "
        f"key = encrypt(decrypt(k.key, n.key, '{WRAP_MODE}'), o.key, '{WRAP_MODE}') "
        "FROM loom.content_key_wraps o, loom.content_key_wraps n "
        "WHERE k.org = 'o' AND k.namespace = 'bulk' AND k.key_id = $1 "
        "AND o.org = 'o' AND o.generation = 1 AND n.org = 'o' AND n.generation = 2",
        refs[0][2],
    )
    file = await conn.fetchval(
        "UPDATE loom.content_key_retirements SET walk_file = '1/' || split_part(walk_file, "
        "'/', 2) WHERE org = 'o' RETURNING walk_file"
    )
    part = await conn.fetchval(key_retirement._PARTITION, "o")
    filenode = await conn.fetchval("SELECT pg_relation_filenode($1::regclass)", part)
    assert file == f"1/{filenode}"
    outcome: Counter[str] = Counter()
    while (r := await key_retirement.next_in_progress([])) is not None:
        await content_key_retire._step(r, outcome, set())
    assert outcome["retired"] == 1 and outcome["key_pages"] > 0
    assert await _generations(conn) == [2]
    assert await content_keys.stored_keys(conn, refs) == before


async def test_a_key_read_probes_the_wraps_primary_key_after_their_rewrite_and_analyze(
    conn: Any, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thousand orgs' wraps, rewritten and analyzed: both statements that unwrap a key read
    its wrap by the wraps' primary key, under a generic plan and a custom one, and never
    scan or hash the table. Neither unwraps in a partition's scan, which would put 64
    copies of the unwrap in the plan a pooled session caches."""
    import asyncpg

    from server.core import content_keys
    from server.erasure.store import key_tables
    from server.memory.domain.sealed_memory import key_sql

    monkeypatch.setattr(pg, "dedicated", _sessions_on(dsn))
    refs = [(f"org-{i:04}", "n", uuid.UUID(int=i)) for i in range(1, 1001)]
    async with conn.transaction():
        await content_keys.keys_for(conn, refs)
        await conn.execute("DELETE FROM loom.content_key_wraps WHERE org = 'org-1000'")
        await key_tables.count_delete(conn, key_tables.WRAPS)
    assert await key_tables.rewrite(key_tables.WRAPS) == "rewritten"
    await conn.execute("ANALYZE loom.content_key_wraps")
    statements = {
        "_READ_KEYS": content_keys._READ_KEYS,
        "key_sql": (
            f"SELECT {key_sql('m')} AS content_key "
            "FROM unnest($1::text[], $2::text[], $3::uuid[]) AS m(org, namespace, memory_id)"
        ),
    }
    session = await asyncpg.connect(dsn)
    try:
        for name, sql in statements.items():
            await session.execute(f"PREPARE probe(text[], text[], uuid[]) AS {sql}")
            for mode in ("force_generic_plan", "force_custom_plan"):
                await session.execute(f"SET plan_cache_mode = {mode}")
                for n in (1, 16, 100):
                    # The test's own names: EXECUTE takes no bound parameter.
                    args = ", ".join(
                        "'{" + ",".join(map(str, c)) + "}'" for c in zip(*refs[:n], strict=True)
                    )
                    plan = await session.fetchval(
                        f"EXPLAIN (VERBOSE, FORMAT JSON) EXECUTE probe({args})"
                    )
                    top = json.loads(plan)[0]["Plan"]
                    assert _partition_unwraps(top) == [], (name, mode, n)
                    reads = _wrap_reads(top)
                    assert reads, (name, mode, n)
                    for node in reads:
                        assert node["Node Type"] == "Index Scan", (name, mode, n, node)
                        assert node["Index Name"] == "content_key_wraps_pkey"
                        assert "generation" in node["Index Cond"], (name, mode, n, node)
            await session.execute("DEALLOCATE probe")
    finally:
        await session.close()


def _wrap_reads(node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The plan nodes under `node` that read `loom.content_key_wraps`."""
    found = [node] if node.get("Relation Name") == "content_key_wraps" else []
    for child in node.get("Plans", []):
        found += _wrap_reads(child)
    return found


def _partition_unwraps(node: Mapping[str, Any]) -> list[str]:
    """The key partitions under `node` whose scan unwraps a key."""
    found = []
    if node.get("Relation Name", "").startswith("content_keys_"):
        if any("decrypt(" in column for column in node.get("Output", [])):
            found.append(node["Relation Name"])
    for child in node.get("Plans", []):
        found += _partition_unwraps(child)
    return found


async def test_the_wraps_rewrite_gives_up_beside_a_reader_and_finishes_after_it(
    conn: Any, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transaction that read a wrap holds the table's lock to its end: `VACUUM FULL` gives
    up within its lock timeout rather than queue the table's readers behind it, and covers
    the count once the reader is gone."""
    import time

    import asyncpg

    from server.erasure.store import key_tables

    monkeypatch.setattr(pg, "dedicated", _sessions_on(dsn))
    async with conn.transaction():
        await key_tables.count_delete(conn, key_tables.WRAPS)
    reader = await asyncpg.connect(dsn)
    try:
        reading = reader.transaction()
        await reading.start()
        # The simple protocol: the read keeps its lock to the transaction's end but no
        # snapshot, which the rewrite would wait for instead of trying the lock.
        await reader.execute("SELECT key FROM loom.content_key_wraps WHERE org = 'o'")
        started = time.monotonic()
        assert await key_tables.rewrite(key_tables.WRAPS, until=started + 2) == "busy"
        assert time.monotonic() - started < 2
        assert await key_tables.owed() == [key_tables.WRAPS]
        await reading.commit()
    finally:
        await reader.close()
    assert await key_tables.rewrite(key_tables.WRAPS) == "rewritten"
    assert await key_tables.owed() == []


async def test_a_key_tables_copy_gives_up_past_its_statement_timeout(
    conn: Any, dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With no reader to wait for, a copy that runs past the statement timeout gives up:
    the table stays in its file and owed, and the same copy given the time finishes."""
    from server.erasure.store import key_tables

    monkeypatch.setattr(pg, "dedicated", _sessions_on(dsn))
    caplog.set_level(logging.INFO, logger=key_tables.__name__)
    # 150,000 answer keys: a copy of over 100 ms on an idle server.
    await conn.execute(
        "INSERT INTO loom.answer_keys (org, day, key) SELECT 'o', date '2000-01-01' + i, "
        "gen_random_bytes(32) FROM generate_series(1, 150000) i"
    )
    async with conn.transaction():
        await key_tables.count_delete(conn, key_tables.ANSWER_KEYS)
    filenode = await conn.fetchval(key_tables._FILENODE, key_tables.ANSWER_KEYS)
    with monkeypatch.context() as m:
        m.setattr(key_tables, "COPY_TIMEOUT_MS", 30)
        assert await key_tables.rewrite(key_tables.ANSWER_KEYS) == "busy"
    assert "the copy of loom.answer_keys ran past 30ms" in caplog.text
    assert await conn.fetchval(key_tables._FILENODE, key_tables.ANSWER_KEYS) == filenode
    assert await key_tables.owed() == [key_tables.ANSWER_KEYS]
    with monkeypatch.context() as m:
        m.setattr(key_tables, "COPY_TIMEOUT_MS", 10_000)
        assert await key_tables.rewrite(key_tables.ANSWER_KEYS) == "rewritten"
    assert await key_tables.owed() == []


async def test_a_wraps_rewrite_waits_for_an_older_snapshot_no_longer_than_its_bound(
    conn: Any, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A snapshot older than the rewrite keeps the table's dead rows: the wait gives up at
    its bound, the count stays owed, and the next try rewrites once the snapshot ended."""
    import time

    import asyncpg

    from server.erasure.store import key_tables

    monkeypatch.setattr(pg, "dedicated", _sessions_on(dsn))
    older = await asyncpg.connect(dsn)
    try:
        holding = older.transaction(isolation="repeatable_read")
        await holding.start()
        await older.fetchval("SELECT 1")  # the snapshot, taken before the delete below
        async with conn.transaction():
            await key_tables.count_delete(conn, key_tables.WRAPS)
        started = time.monotonic()
        assert await key_tables.rewrite(key_tables.WRAPS, until=started + 1) == "waiting"
        assert time.monotonic() - started < 4
        assert await key_tables.owed() == [key_tables.WRAPS]
        await holding.commit()
    finally:
        await older.close()
    assert await key_tables.rewrite(key_tables.WRAPS) == "rewritten"
    assert await key_tables.owed() == []


async def test_a_role_may_rewrite_a_key_table_by_the_rule_vacuum_follows(
    conn: Any, admin: Any
) -> None:
    """A role that owns neither the table nor the database may not rewrite it, and from
    Postgres 17 a member of `pg_maintain` may, as VACUUM lets it. The role ends with the
    transaction."""
    from server.erasure.store import key_tables

    async def may_vacuum() -> list[bool]:
        tables = (key_tables.STATISTICS, key_tables.WRAPS)
        return [await admin.fetchval(key_tables._MAY_VACUUM, t) for t in tables]

    role = f"keys_{uuid.uuid4().hex[:12]}"
    maintain = int(await admin.fetchval("SHOW server_version_num")) >= 170000
    held = admin.transaction()
    await held.start()
    try:
        await admin.execute(f"CREATE ROLE {role}; GRANT USAGE ON SCHEMA loom TO {role}")
        await admin.execute(f"SET LOCAL ROLE {role}")
        assert await may_vacuum() == [False, False]
        if maintain:
            await admin.execute(f"RESET ROLE; GRANT pg_maintain TO {role}")
            await admin.execute(f"SET LOCAL ROLE {role}")
            assert await may_vacuum() == [True, True]
    finally:
        await held.rollback()


async def test_a_deletion_cancelled_after_the_retirement_row_leaves_the_org_no_wrap(
    conn: Any,
) -> None:
    """The org deletion's batch of the retirement row deletes the org's wraps with it and
    owes the wraps a rewrite. A deletion cancelled after it, before the wraps' own batch,
    leaves nothing in the way of the org's next key insert, which makes generation 1."""
    from server.core import content_keys
    from server.erasure.store import key_tables, org_scope

    batches = {b.table: b for b in org_scope.PG_ORG_BATCHES}
    assert await _generations(conn) == [1]
    for table in ("loom.content_keys", "loom.content_key_retirements"):
        async with conn.transaction():
            assert (await org_scope.delete_pg_batch(conn, "o", batches[table], None, 1000))[0]
    assert await _keys(conn) == set() and await _generations(conn) == []
    assert await key_tables.owed() == [key_tables.WRAPS]
    ref = ("o", "n", uuid.UUID(int=5))
    async with conn.transaction():
        assert list(await content_keys.keys_for(conn, [ref])) == [ref]
    assert await _generations(conn) == [1]
    retirements = "SELECT count(*) FROM loom.content_key_retirements WHERE org = 'o'"
    assert await conn.fetchval(retirements) == 1


async def test_a_saga_that_deleted_keys_waits_for_the_statistics_rewrite_owed(
    conn: Any, admin: Any, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While `pg_statistic` owes a rewrite, a saga that deleted keys reads `keys_retired`
    false, as does one requested before the migration marked it owed, whose keys were
    stored plain, and one that deleted none since reads true. A role that does not own the
    database may not rewrite the catalog: its VACUUM skips it, and the rewrite stays owed.
    The owner's rewrite drops the catalog's dead rows from its file and covers it."""
    from urllib.parse import urlsplit, urlunsplit

    from server.erasure.store import key_tables, pg_ledger

    # Copied into the catalog by ANALYZE, then left in its dead rows by the drop.
    values = [os.urandom(32) for _ in range(3)]
    await conn.execute("CREATE TABLE loom.analyzed (v bytea)")
    await conn.executemany("INSERT INTO loom.analyzed VALUES ($1)", [(v,) for v in values])
    await conn.execute("ANALYZE loom.analyzed")
    await conn.execute("DROP TABLE loom.analyzed")
    await conn.execute(
        "INSERT INTO loom.content_key_retirements (org, cleared_through) VALUES ('q', 1)"
    )
    # name: (key generation, days before now it was requested)
    sagas = {"keys": (1, 0), "none": (None, 0), "before": (None, 2)}
    ids = {name: str(uuid.uuid4()) for name in sagas}
    for name, (generation, days) in sagas.items():
        await conn.execute(
            "INSERT INTO loom.erasure_ledger "
            "(org, id, scope_type, scope_value, requested_at, key_generation) "
            "VALUES ('q', $1, 'namespace', 'n', now() - make_interval(days => $3), $2)",
            uuid.UUID(ids[name]),
            generation,
            days,
        )
    assert await pg_ledger.keys_retired("q", ids["keys"])
    assert await pg_ledger.keys_retired("q", ids["before"])
    # As migration 154 marks it, a day ago.
    await conn.execute(
        "INSERT INTO loom.content_key_rewrites (relation, deletes, owed_since) "
        "VALUES ($1, 1, now() - interval '1 day')",
        key_tables.STATISTICS,
    )
    assert not await pg_ledger.keys_retired("q", ids["keys"])
    assert not await pg_ledger.keys_retired("q", ids["before"])
    assert await pg_ledger.keys_retired("q", ids["none"])

    role = f"loom_it_{uuid.uuid4().hex[:10]}"
    await admin.execute(
        f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{role}' NOSUPERUSER; "
        f'GRANT USAGE ON SCHEMA loom TO "{role}"; '
        f'GRANT SELECT ON loom.content_key_rewrites TO "{role}"'
    )
    parts = urlsplit(dsn)
    host = parts.netloc.rsplit("@", 1)[-1]
    other = urlunsplit(parts._replace(netloc=f"{role}:{role}@{host}"))
    try:
        monkeypatch.setattr(pg, "dedicated", _sessions_on(other))
        assert await key_tables.rewrite(key_tables.STATISTICS) == "refused"
    finally:
        await admin.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
    assert await key_tables.owed() == [key_tables.STATISTICS]
    assert await _pages_holding(admin, key_tables.STATISTICS, values[0]) > 0

    monkeypatch.setattr(pg, "dedicated", _sessions_on(dsn))
    assert await key_tables.rewrite(key_tables.STATISTICS) == "rewritten"
    for v in values:
        assert await _pages_holding(admin, key_tables.STATISTICS, v) == 0
    assert await key_tables.owed() == []
    assert await pg_ledger.keys_retired("q", ids["keys"])
    assert await pg_ledger.keys_retired("q", ids["before"])


async def test_a_deleted_orgs_erasure_of_content_keys_answers_no_receipt(conn: Any) -> None:
    """An org's deletion deletes its retirement row with its wraps: an erasure of its that
    deleted content keys answers `keys_retired` null, and one that deleted none true."""
    from server.erasure.store import pg_ledger

    ids = {"keys": str(uuid.uuid4()), "none": str(uuid.uuid4())}
    for name, generation in (("keys", 3), ("none", None)):
        await conn.execute(
            "INSERT INTO loom.erasure_ledger "
            "(org, id, scope_type, scope_value, requested_at, key_generation) "
            "VALUES ('gone', $1, 'namespace', 'n', now(), $2)",
            uuid.UUID(ids[name]),
            generation,
        )
    assert await pg_ledger.keys_retired("gone", ids["keys"]) is None
    assert await pg_ledger.keys_retired("gone", ids["none"]) is True


async def test_the_overdue_gauge_reads_each_kind_of_owed_work(conn: Any) -> None:
    """An org owed and unclaimed counts from when it became due: owed, and the interval past
    its last claim, so a changed interval moves it; a retirement in progress from its claim;
    a key table's rewrite from its oldest uncounted delete, only over every org."""
    from server.erasure.store import key_retirement

    await conn.execute("DELETE FROM loom.content_key_retirements")
    assert await key_retirement.overdue_s(3600, None, []) == 0
    await conn.execute(
        "INSERT INTO loom.content_key_retirements (org, owed_since, claimed_at, retiring) "
        "VALUES ('owed', now() - interval '100 s', NULL, NULL), "
        "('claimed', now() - interval '500 s', now() - interval '50 s', NULL), "
        "('walking', NULL, now() - interval '30 s', 1)"
    )

    async def overdue(interval: int, orgs: list[str] | None, left_out: list[str]) -> int:
        return round(await key_retirement.overdue_s(interval, orgs, left_out))

    assert await overdue(3600, None, []) == 100
    assert await overdue(3600, None, ["owed"]) == 30
    assert await overdue(10, None, ["owed"]) == 40
    assert await overdue(10, ["walking"], []) == 30
    await conn.execute(
        "INSERT INTO loom.content_key_rewrites (relation, deletes, covered, owed_since) "
        "VALUES ('loom.content_key_wraps', 1, 0, now() - interval '200 s')"
    )
    assert await overdue(3600, None, []) == 200
    assert await overdue(3600, ["owed"], []) == 100


async def test_the_migrations_repack_cleanup_needs_no_privilege_on_a_schema_it_finds_empty(
    conn: Any, admin: Any
) -> None:
    """Migration 154 finds what a killed pg_repack run left in the catalog before it drops
    it: a role without USAGE on an administrator's `repack` schema migrates where the
    schema holds nothing of Loom's tables, and is refused where it holds a copy, which
    holds keys."""
    import asyncpg

    from server.core.schema import pg_migrate

    (wraps,) = [
        f for f in pg_migrate.migration_files() if f.name.endswith("_content_key_wraps.sql")
    ]
    text = wraps.read_text(encoding="utf-8")
    start = text.index("DO $$", text.index("-- What a pg_repack run killed"))
    cleanup = text[start : text.index("\n$$;", start) + len("\n$$;")]
    answer_keys = await admin.fetchval("SELECT 'loom.answer_keys'::regclass::oid")
    await admin.execute("CREATE SCHEMA repack; CREATE TABLE repack.unrelated (v int)")
    try:
        await conn.execute(cleanup)
        await admin.execute(f"CREATE TABLE repack.table_{answer_keys} (key bytea)")
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await conn.execute(cleanup)
    finally:
        await admin.execute("DROP SCHEMA repack CASCADE")


@pytest.mark.parametrize("analyzed", ["the answer keys", "the repack copies"])
async def test_the_wraps_migration_wraps_every_key_and_leaves_no_plain_one(
    tmp_path: Any, analyzed: str
) -> None:
    """A database migrated before the wraps, holding plain keys of two orgs, a dead one, a
    table of answer keys, the counts of a key partition's rewrites and of the answer keys',
    and what a killed pg_repack left on a partition and on the answer keys, with the answer
    keys or the copies the run left analyzed: after the migration every key unwraps to its
    bytes under generation 1, no page holds a plain one, each org has its retirement row,
    nothing pg_repack left remains, the answer keys' counts stay, owed, an erasure in flight
    waits for their rewrite and a completed one does not, `pg_statistic` owes a rewrite for
    the answer keys ANALYZE copied into it, which drops them, and no key column has
    statistics."""
    import shutil
    import time

    import asyncpg

    from server.core import content_keys
    from server.core.schema import pg_migrate
    from server.core.schema.journal import migration_number
    from server.erasure.store import key_tables
    from tests.integration._pg_database import create_database, drop_database

    dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    files = pg_migrate.migration_files()
    (wraps,) = [f for f in files if f.name.endswith("_content_key_wraps.sql")]
    name, target = await create_database(dsn)

    @contextlib.asynccontextmanager
    async def connect() -> AsyncIterator[Any]:
        session = await asyncpg.connect(target)
        try:
            yield session
        finally:
            await session.close()

    keys = {("o", "n", uuid.UUID(int=i)): os.urandom(32) for i in range(1, 4)}
    keys["p", "n", uuid.UUID(int=9)] = os.urandom(32)
    dead = os.urandom(32)
    answers = [os.urandom(32) for _ in range(3)]
    # An erasure in flight and a completed one: their ledger rows, and when each completed.
    sagas = {uuid.uuid4(): None, uuid.uuid4(): datetime.now(UTC)}
    oid = "SELECT $1::regclass::oid"
    holder = await asyncpg.connect(target)
    try:
        for f in files:
            if (migration_number(f.name) or 0) < (migration_number(wraps.name) or 0):
                shutil.copy(f, tmp_path / f.name)
        await pg_migrate.migrate(tmp_path, connect=connect)
        async with connect() as conn:
            insert = "INSERT INTO loom.content_keys (org, namespace, key_id, key) VALUES "
            for (org, ns, key_id), key in keys.items():
                await conn.execute(insert + "($1, $2, $3, $4)", org, ns, key_id, key)
            await conn.execute(insert + "('o', 'n', $1, $2)", uuid.UUID(int=7), dead)
            await conn.execute("DELETE FROM loom.content_keys WHERE key_id = $1", uuid.UUID(int=7))
            for i, key in enumerate(answers):
                await conn.execute(
                    "INSERT INTO loom.answer_keys (org, day, key) "
                    "VALUES ('o', current_date - $1::int, $2)",
                    i,
                    key,
                )
            if analyzed == "the answer keys":
                # Its histogram holds every key.
                await conn.execute("ANALYZE loom.answer_keys")
            part = "loom.content_keys_" + str(
                await conn.fetchval(
                    "SELECT r FROM generate_series(0, 63) AS r WHERE satisfies_hash_partition("
                    "'loom.content_keys'::regclass, 64, r, 'o'::text)"
                )
            )
            await conn.execute(
                "INSERT INTO loom.content_key_rewrites (relation, deletes, covered) "
                "VALUES ($1, 3, 2), ('loom.answer_keys', 2, 1)",
                part,
            )
            for saga, done in sagas.items():
                await conn.execute(
                    "INSERT INTO loom.erasure_ledger "
                    "(org, id, scope_type, scope_value, requested_at, completed_at) "
                    "VALUES ('o', $1, 'namespace', 'n', now(), $2)",
                    saga,
                    done,
                )
            left = [await conn.fetchval(oid, part), await conn.fetchval(oid, "loom.answer_keys")]
            await conn.execute(
                "CREATE SCHEMA repack; CREATE FUNCTION repack.repack_trigger() RETURNS trigger "
                "LANGUAGE plpgsql AS $$BEGIN RETURN NULL; END$$; CREATE TRIGGER repack_trigger "
                "AFTER INSERT ON loom.answer_keys FOR EACH ROW EXECUTE FUNCTION "
                "repack.repack_trigger()"
            )
            for t in left:
                await conn.execute(
                    f"CREATE TABLE repack.log_{t} (id bigserial, pk text, row text); "
                    f"CREATE TABLE repack.table_{t} AS SELECT key FROM loom.answer_keys; "
                    f"CREATE TYPE repack.pk_{t} AS (org text)"
                )
                if analyzed == "the repack copies":
                    await conn.execute(f"ANALYZE repack.table_{t}")
        shutil.copy(wraps, tmp_path / wraps.name)
        # A snapshot from before the migration, held to the check of the catalog's dead
        # rows: an autovacuum of the new database would free them and write over them.
        await holder.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        await holder.fetchval("SELECT 1")
        assert await pg_migrate.migrate(tmp_path, connect=connect) == [wraps.name]
        async with connect() as conn:
            assert await content_keys.stored_keys(conn, keys) == keys
            assert (
                await conn.fetchval("SELECT count(*) FROM loom.content_keys WHERE wrap <> 1") == 0
            )
            assert await _generations(conn) == [1] and await _generations(conn, "p") == [1]
            orgs = await conn.fetch("SELECT org FROM loom.content_key_retirements ORDER BY org")
            assert [r["org"] for r in orgs] == ["o", "p"]
            for key in [*keys.values(), dead]:
                assert await _pages_holding(conn, "loom.content_keys", key) == 0
            for t in left:
                for rel in (f"repack.log_{t}", f"repack.table_{t}"):
                    assert await conn.fetchval("SELECT to_regclass($1)", rel) is None
                assert await conn.fetchval("SELECT to_regtype($1)", f"repack.pk_{t}") is None
            triggers = "SELECT count(*) FROM pg_trigger WHERE tgname = 'repack_trigger'"
            assert await conn.fetchval(triggers) == 0
            counts = await conn.fetch(
                "SELECT relation, deletes, covered, owed_since IS NOT NULL AS owed "
                "FROM loom.content_key_rewrites ORDER BY relation"
            )
            assert [tuple(r) for r in counts] == [
                ("loom.answer_keys", 2, 1, True),
                (key_tables.STATISTICS, 1, 0, True),
            ]
            # In the dead row the type change left, until the catalog is rewritten.
            assert await _pages_holding(conn, key_tables.STATISTICS, answers[0]) > 0
            await holder.execute("COMMIT")
            # As the rewrite waits: an xid in another database, older than the migration,
            # would keep the dead row in the copy.
            until = time.monotonic() + 30
            assert await content_keys.wait_for_older_snapshots(
                conn, "a test", catalog=True, until=until
            )
            await conn.execute(f"VACUUM FULL {key_tables.STATISTICS}")
            for key in answers:
                assert await _pages_holding(conn, key_tables.STATISTICS, key) == 0
            ledger = await conn.fetch(
                "SELECT attname FROM pg_attribute WHERE attrelid = 'loom.erasure_ledger'::regclass "
                "AND attnum > 0 AND NOT attisdropped"
            )
            columns = {r["attname"] for r in ledger}
            assert {"key_generation", "answer_key_seq"} <= columns
            assert "keys_deleted" not in columns
            seqs = await conn.fetch("SELECT id, answer_key_seq FROM loom.erasure_ledger")
            # The answer keys' delete count: the in-flight erasure waits for its rewrite.
            assert {r["id"]: r["answer_key_seq"] for r in seqs} == {
                saga: None if done else 2 for saga, done in sagas.items()
            }
            await conn.execute(
                "ANALYZE loom.content_key_wraps, loom.answer_keys, loom.content_keys"
            )
            stats = await conn.fetchval(
                "SELECT count(*) FROM pg_stats WHERE schemaname = 'loom' AND attname = 'key' "
                "AND (tablename IN ('content_key_wraps', 'answer_keys') "
                "OR tablename LIKE 'content_keys%')"
            )
            assert stats == 0
            options = await conn.fetch(
                "SELECT reloptions FROM pg_class WHERE relnamespace = 'loom'::regnamespace "
                "AND relname ~ '^content_keys_[0-9]+$'"
            )
            assert len(options) == 64
            for r in options:
                assert {"fillfactor=50", "autovacuum_freeze_min_age=0"} <= set(r["reloptions"])
    finally:
        await holder.close()
        await drop_database(dsn, name)


async def test_the_boot_seals_the_plain_rows_once_and_rewrites_their_tables(
    plain: Any, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads, the journal's rows and a shared head copied from ClickHouse, all plain:
    once they are sealed each reader opens them, and no page of the three tables holds a
    plain row."""
    from server import boot
    from server.core import content_keys
    from server.memory.domain import sealed_memory
    from server.memory.store import pg_shared

    @contextlib.asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield plain

    await plain.execute(
        "INSERT INTO loom.shared_current (org, namespace, memory_key, memory_id, version, "
        "content_sha256, row, actor, source_class, updated_at) VALUES ('o', 'n', "
        "'definition/term', $1, 1, '', $2, 'process:boot-copy', 'imported', now())",
        uuid.uuid4(),
        {
            "memory_type": "definition",
            "value": json.dumps({"term": "value of k", "aliases": []}),
            "promoted_from": [],
        },
    )
    monkeypatch.setattr(pg, "migration_session", session)
    stored = (sealed_memory.HEADS, sealed_memory.JOURNAL, sealed_memory.SHARED_HEADS)
    tables = [f"loom.{t.table}" for t in stored]
    for table in tables:
        assert await _pages_holding(admin, table, b"value of k") >= 1
    assert await content_keys.seal_at_boot(boot.sealed_tables()) == 9
    for t in stored:
        still_plain = f"SELECT count(*) FROM loom.{t.table} WHERE NOT ({t.column} ? '{SEALED}')"
        assert await plain.fetchval(still_plain) == 0
    for name, read in _READERS.items():
        _assert_opened(f"head reader {name}", await read(plain))
    (definition,) = await pg_shared.definitions("o", "n", 10, conn=plain)
    assert definition["term"] == "value of k"
    # VACUUM FULL left no page of the plain rows.
    for table in tables:
        assert await _pages_holding(admin, table, b"value of k") == 0
    # Marked: the next boot seals nothing, a plain row included.
    await _memory(plain, ("o", "n", "a", "u1", "s1", "late"), uuid.uuid4(), seq=5)
    assert await content_keys.seal_at_boot(boot.sealed_tables()) == 0


@pytest.mark.parametrize("state", ["detached", "pending"])
async def test_the_boot_seals_a_journal_partition_left_out(
    plain: Any, admin: Any, dsn: str, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """The partitions holding the journal's plain rows, detached or with their detach
    pending, are sealed with the journal: once attached again their rows read back sealed
    and no page of the journal holds one. Fails when the boot walks the journal's attached
    partitions alone."""
    import asyncpg

    from server import boot
    from server.core import content_keys, hourly_partitions
    from server.memory.store import pg_journal

    @contextlib.asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield plain

    monkeypatch.setattr(pg, "migration_session", session)
    found = await plain.fetch(
        "SELECT DISTINCT tableoid::regclass::text AS name FROM loom.memory_journal"
    )
    first, *rest = [r["name"].removeprefix("loom.") for r in found]
    # Postgres keeps one detach pending per table, so any other is detached in full.
    for name in rest:
        await plain.execute(hourly_partitions.detach_sql(pg_journal.TABLE, name, ""))
    if state == "detached":
        await plain.execute(hourly_partitions.detach_sql(pg_journal.TABLE, first, ""))
    else:
        reader = await asyncpg.connect(dsn)
        try:
            # A read of the journal open before the detach: the detach's wait for it times
            # out after its first transaction, which leaves the detach pending.
            async with reader.transaction():
                await reader.fetchval("SELECT count(*) FROM loom.memory_journal")
                await plain.execute(f"SET lock_timeout = '{hourly_partitions.LOCK_TIMEOUT}'")
                with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
                    await plain.execute(
                        hourly_partitions.detach_sql(pg_journal.TABLE, first, "CONCURRENTLY")
                    )
                await plain.execute("RESET lock_timeout")
        finally:
            await reader.close()
    state_sql = hourly_partitions.state_sql(pg_journal.TABLE)
    assert await plain.fetchval(state_sql, f"loom.{first}") == state
    assert await content_keys.seal_at_boot(boot.sealed_tables()) == 8
    if state == "pending":
        await plain.execute(hourly_partitions.detach_sql(pg_journal.TABLE, first, "FINALIZE"))
    for name in (first, *rest):
        await plain.execute(hourly_partitions.attach_sql(pg_journal.TABLE, name))
    rows = await stored_rows(plain, "memory_journal", "org = 'o'")
    values = {str(r["memory_id"]): r["row"]["value"] for r in rows}
    assert values == {memory_id: c["value"] for memory_id, c in _CONTENT.items()}
    assert await _pages_holding(admin, "loom.memory_journal", b"value of k") == 0


@pytest.mark.parametrize(
    ("elsewhere", "isolation", "statement"),
    [(False, "repeatable_read", "SELECT 1"), (True, "read_committed", "SELECT txid_current()")],
    ids=["a snapshot in this database", "an xid in another database"],
)
async def test_the_boot_rewrites_once_no_older_snapshot_can_see_the_plain_rows(
    plain: Any,
    admin: Any,
    dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    elsewhere: bool,
    isolation: str,
    statement: str,
) -> None:
    """VACUUM FULL copies a dead row version that an open snapshot can still see: a session
    whose snapshot is older than the seal, holding no lock on the tables, keeps the boot
    from rewriting until it ends, and the rewrite then leaves no page of the plain rows. So
    does a transaction in another database whose xid is older, which the rewrite's own
    snapshot counts as running. Fails when the boot rewrites and sets its mark while either
    is open."""
    import asyncpg

    from server import boot
    from server.core import content_keys

    @contextlib.asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield plain

    async def waits() -> bool:
        return f"session {older.get_server_pid()} of" in caplog.text

    monkeypatch.setattr(pg, "migration_session", session)
    older = await asyncpg.connect(os.environ["LOOM_PG_DSN"] if elsewhere else dsn)
    try:
        held = older.transaction(isolation=isolation)
        await held.start()
        await older.fetchval(statement)  # the snapshot or the xid, taken before the seal
        with caplog.at_level(logging.WARNING, logger="server.core.content_keys"):
            sealing = asyncio.create_task(content_keys.seal_at_boot(boot.sealed_tables()))
            await eventually(waits, description="the boot names the older session")
            assert not sealing.done()
            assert not await admin.fetchval("SELECT EXISTS (SELECT 1 FROM loom.content_seal)")
            await held.rollback()
            assert await asyncio.wait_for(sealing, 30) == 8
    finally:
        await older.close()
    for table in ("loom.memory_current", "loom.memory_journal"):
        assert await _pages_holding(admin, table, b"value of k") == 0
    assert await admin.fetchval("SELECT EXISTS (SELECT 1 FROM loom.content_seal)")


async def test_a_new_deployments_boot_waits_for_no_older_transaction(
    dsn: str, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Freshly migrated, no table the boot seals holds a page, so no row is left to seal or
    rewrite: the boot sets its mark at once, while a transaction in another database of the
    server holds an older xid. Fails when the boot waits for that transaction."""
    import asyncpg

    from server import boot
    from server.core import content_keys

    booting = await asyncpg.connect(dsn)
    older = await asyncpg.connect(os.environ["LOOM_PG_DSN"])

    @contextlib.asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield booting

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "migration_session", session)
    try:
        held = older.transaction()
        await held.start()
        await older.fetchval("SELECT txid_current()")
        await admin.fetchval("SELECT txid_current()")  # a later commit on the server
        assert await asyncio.wait_for(content_keys.seal_at_boot(boot.sealed_tables()), 10) == 0
        assert await admin.fetchval("SELECT EXISTS (SELECT 1 FROM loom.content_seal)")
        await held.rollback()
    finally:
        await older.close()
        await booting.close()


async def test_the_boot_clears_the_rejection_reason_an_earlier_redaction_left(
    plain: Any,
) -> None:
    """A redaction now clears the reason, and SQL cannot find one once it is sealed: the
    boot seals a redacted row without it. A reason on a row that is not redacted stays."""
    left = "wrong: value of k"
    reason = "UPDATE loom.memory_current SET row = row || $2::jsonb WHERE memory_id = $1"
    redacted_at = "2026-01-03T00:00:00"
    await plain.execute(reason, MEMORY_ID, {"rejection_reason": left, "redacted_at": redacted_at})
    await plain.execute(reason, OTHER_ID, {"rejection_reason": left})
    await seal_as_boot(plain)
    redacted = await pg_memory.head_by_key(KEY, scope=WHOLE_NAMESPACE)
    kept = await pg_memory.head_by_key(OTHER, scope=WHOLE_NAMESPACE)
    assert redacted is not None and redacted["rejection_reason"] == ""
    assert kept is not None and kept["rejection_reason"] == left
